"""Бот: ссылка YouTube → скачать → залить на Google Drive → ссылка для бота-переводчика."""
from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import shutil
import time
from pathlib import Path

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from . import config, drive, youtube
from .store import Store

log = logging.getLogger(__name__)
router = Router()
store: Store            # задаётся в __main__
TICK = 8                # не чаще раза в столько секунд правим сообщение о ходе
_login_task: asyncio.Task | None = None

HELP = ("Пришлите ссылку на ролик YouTube (можно несколько в одном сообщении) — "
        "скачаю его и положу на Google Drive, в папку «{folder}». В ответ придёт ссылка "
        "на файл: её можно сразу отправить боту-переводчику.\n\n"
        "/drive — подключить Google Drive (или сменить аккаунт)\n"
        "/status — место на Drive и очередь")


class AdminOnly(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if user and user.id in config.ADMIN_IDS:
            return await handler(event, data)
        if isinstance(event, Message):
            await event.answer(f"Бот закрытый. Ваш ID: <code>{user.id if user else '?'}</code>")
        elif isinstance(event, CallbackQuery):
            await event.answer()


def gb(n: int) -> str:
    return f"{n / 2**30:.1f} ГБ" if n >= 2**30 else f"{n / 2**20:.0f} МБ"


def bar(frac: float, n: int = 12) -> str:
    k = int(max(0.0, min(1.0, frac)) * n)
    return "▓" * k + "░" * (n - k)


def cancel_kb(job_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✖️ Отменить", callback_data=f"cancel:{job_id}")]])


def retry_kb(job_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔁 Повторить", callback_data=f"retry:{job_id}")]])


def head(job: dict) -> str:
    return f"🎬 <b>{html.escape(job['title'] or job['url'])}</b>\n"


def cleanup_downloads() -> None:
    """Удаляет осиротевшие временные папки, которые уже не нужны активным заданиям."""
    if not config.DOWNLOAD_DIR.exists():
        return
    keep = store.keep_job_ids()
    for p in config.DOWNLOAD_DIR.iterdir():
        if not p.is_dir() or not p.name.startswith("job"):
            continue
        suffix = p.name[3:]
        if not suffix.isdigit() or int(suffix) not in keep:
            shutil.rmtree(p, ignore_errors=True)


async def edit(bot: Bot, job: dict, text: str, kb: InlineKeyboardMarkup | None = None,
               final: bool = False) -> float:
    """Правит сообщение о ходе. Сбой связи с Telegram не должен ронять скачивание/заливку.
    Возвращает паузу (в секундах), если Telegram попросил притормозить.
    final — итог: повторяем до победы, а если сообщение не правится — шлём новое."""
    for attempt in range(8 if final else 1):
        try:
            if job["msg"]:
                await bot.edit_message_text(text, chat_id=job["chat"], message_id=job["msg"],
                                            reply_markup=kb, disable_web_page_preview=True)
            else:
                sent = await bot.send_message(job["chat"], text, reply_markup=kb,
                                              disable_web_page_preview=True)
                job["msg"] = sent.message_id
                store.save()
            return 0.0
        except TelegramRetryAfter as e:
            wait = float(e.retry_after) + 1.0
            log.warning("Telegram просит подождать %s с (задание %s)", e.retry_after, job["id"])
            if not final:
                return wait
            await asyncio.sleep(wait)
        except TelegramBadRequest as e:
            if "not modified" in str(e) or not final:
                return 0.0
            job["msg"] = 0          # сообщение удалено/устарело — пришлём итог новым
        except Exception as e:
            log.warning("не обновил сообщение задания %s: %s", job["id"], e)
            if final:
                await asyncio.sleep(min(5 * 2 ** attempt, 300))
    return 0.0


# ---------- команды ----------

@router.message(CommandStart())
@router.message(Command("help"))
async def cmd_start(msg: Message):
    text = HELP.format(folder=html.escape(config.DRIVE_FOLDER))
    if not drive.connected():
        text = "⚠️ Google Drive ещё не подключён — начните с /drive.\n\n" + text
    await msg.answer(text)


@router.message(Command("drive"))
async def cmd_drive(msg: Message):
    global _login_task
    if _login_task and not _login_task.done():
        _login_task.cancel()
    try:
        code = await drive.start_login()
    except drive.DriveError as e:
        return await msg.answer(f"Не получилось начать вход в Google: {html.escape(str(e))}")
    await msg.answer(
        "Подключаю Google Drive:\n\n"
        f"1. Откройте {code.url}\n"
        f"2. Введите код <code>{code.user_code}</code>\n"
        "3. Войдите в Google-аккаунт, на чей Drive складывать ролики, и нажмите «Разрешить».\n\n"
        "Бот увидит только свою папку — остальные файлы на Drive ему недоступны. "
        "Код действует 30 минут.", disable_web_page_preview=True)

    async def wait():
        try:
            await drive.finish_login(code)
            async with drive.Drive() as d:
                free, total = await d.space()
                await d.folder(config.DRIVE_FOLDER)
            room = f"свободно {gb(free)} из {gb(total)}" if total else "место без ограничения"
            await msg.answer(f"✅ Google Drive подключён, {room}. Присылайте ссылки YouTube.")
        except asyncio.CancelledError:
            pass
        except drive.DriveError as e:
            await msg.answer(f"❌ Google Drive не подключён: {html.escape(str(e))}")

    _login_task = asyncio.create_task(wait())


@router.message(Command("status"))
async def cmd_status(msg: Message):
    lines = []
    if drive.connected():
        try:
            async with drive.Drive() as d:
                free, total = await d.space()
            lines.append("Google Drive: " + (f"свободно {gb(free)} из {gb(total)}" if total
                                             else "место без ограничения"))
        except drive.DriveError as e:
            lines.append(f"Google Drive: ошибка — {html.escape(str(e))}")
    else:
        lines.append("Google Drive не подключён — /drive")
    act = store.active()
    lines.append(f"В очереди: {len(act)}" if act else "Очередь пуста")
    for j in act[:10]:
        mark = "⏳" if j["status"] == "running" else "🕓"
        lines.append(f"{mark} {html.escape(j['title'] or j['url'])}")
    await msg.answer("\n".join(lines), disable_web_page_preview=True)


@router.message(Command("update"))
async def cmd_update(msg: Message):
    note = await msg.answer("Обновляю скачивалку…")
    try:
        ver = await youtube.update()
        await note.edit_text(f"Версия yt-dlp: {html.escape(ver)}")
    except Exception as e:
        await note.edit_text(f"Не получилось обновить yt-dlp: {html.escape(str(e) or type(e).__name__)}")


@router.message(Command("cookies"))
async def cmd_cookies(msg: Message):
    have = "Куки загружены." if (config.DATA_DIR / "cookies.txt").exists() else "Куки не загружены."
    await msg.answer(
        f"{have} Они нужны, только если YouTube просит войти.\n\n"
        "Выгрузите куки youtube.com из браузера расширением вроде «Get cookies.txt LOCALLY» "
        "и пришлите сюда файл cookies.txt. Лучше взять отдельный Google-аккаунт: файл даёт "
        "доступ к нему, а YouTube может его ограничить.")


@router.message(F.document)
async def on_document(msg: Message):
    doc = msg.document
    if not (doc.file_name or "").lower().endswith(".txt") or (doc.file_size or 0) > 2**20:
        return await msg.answer("Из файлов принимаю только cookies.txt — подробнее: /cookies")
    try:
        buf = await msg.bot.download(doc)
        youtube.save_cookies(buf.read())
    except ValueError as e:
        return await msg.answer(f"Не подошло: {html.escape(str(e))}. Подробнее: /cookies")
    note = "✅ Куки сохранены, следующие ролики качаю с ними."
    try:
        await msg.delete()      # куки — это вход в аккаунт, в переписке им не место
    except TelegramBadRequest:
        note += " Удалите файл из переписки — он даёт доступ к аккаунту."
    await msg.answer(note)


@router.message(F.text)
async def on_text(msg: Message):
    urls = youtube.find_urls(msg.text)
    if not urls:
        return await msg.answer("Не вижу ссылки на YouTube. " + HELP.format(
            folder=html.escape(config.DRIVE_FOLDER)), disable_web_page_preview=True)
    if not drive.connected():
        return await msg.answer("Сначала подключите Google Drive: /drive")
    for url in urls:
        existing = store.find_active_url(msg.chat.id, url)
        if existing:
            await msg.answer(head(existing) + "⏳ Этот ролик уже в очереди.",
                             disable_web_page_preview=True)
            continue
        job = store.add(msg.chat.id, url)
        pos = len(store.active()) - 1
        sent = await msg.answer(head(job) + (f"🕓 В очереди, перед ним: {pos}" if pos
                                             else "⏳ Начинаю…"),
                                reply_markup=cancel_kb(job["id"]), disable_web_page_preview=True)
        job["msg"] = sent.message_id
        store.save()


@router.callback_query(F.data.startswith("cancel:"))
async def on_cancel(cb: CallbackQuery):
    try:
        job_id = int(cb.data.split(":", 1)[1])
    except (ValueError, IndexError):
        return await cb.answer("Неверный запрос")
    job = store.get(job_id)
    if not job or job["status"] not in ("queued", "running"):
        return await cb.answer("Уже не идёт")
    await cb.answer("Отменяю")
    if job["status"] == "queued":
        job["status"] = "cancelled"
        store.save()
        shutil.rmtree(config.DOWNLOAD_DIR / f"job{job['id']}", ignore_errors=True)
        await edit(cb.bot, job, head(job) + "✖️ Отменено", final=True)
    else:
        Worker.cancel_current(job["id"])


@router.callback_query(F.data.startswith("retry:"))
async def on_retry(cb: CallbackQuery):
    try:
        job_id = int(cb.data.split(":", 1)[1])
    except (ValueError, IndexError):
        return await cb.answer("Неверный запрос")
    job = store.get(job_id)
    if not job or job["status"] not in ("failed", "cancelled"):
        return await cb.answer("Уже не нужно")
    await cb.answer()
    if job.get("file") and not Path(job["file"]).exists():
        job["file"] = ""
    job.update(status="queued", error="", crashes=0)
    store.save()
    await edit(cb.bot, job, head(job) + "🕓 Снова в очереди", cancel_kb(job["id"]))


# ---------- работа ----------

class Worker:
    current: dict | None = None
    task: asyncio.Task | None = None
    procs: list = []
    cancelled = 0        # id задания, которое отменил человек (не остановка бота)

    @classmethod
    def cancel_current(cls, job_id: int) -> None:
        if cls.current and cls.current["id"] == job_id and cls.task:
            cls.cancelled = job_id
            for p in list(cls.procs):
                with contextlib.suppress(ProcessLookupError):
                    p.kill()
            cls.task.cancel()


async def worker(bot: Bot) -> None:
    while True:
        job = store.next_queued()
        if not job:
            await asyncio.sleep(2)
            continue
        Worker.current, Worker.procs, Worker.cancelled = job, [], 0
        Worker.task = asyncio.create_task(process(bot, job))
        try:
            await Worker.task
        except asyncio.CancelledError:
            if Worker.cancelled != job["id"]:   # останавливают сам бот — задание доделаем потом
                if Worker.task and not Worker.task.done():
                    Worker.task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await Worker.task
                if job["status"] == "running":
                    job["status"] = "queued"
                    store.save()
                raise
            job["status"] = "cancelled"
            job["file"] = ""
            store.save()
            shutil.rmtree(config.DOWNLOAD_DIR / f"job{job['id']}", ignore_errors=True)
            await edit(bot, job, head(job) + "✖️ Отменено", final=True)
        except Exception as e:
            log.exception("задание %s упало", job["id"])
            err_text = str(e) or type(e).__name__
            job.update(status="failed", error=err_text)
            # Если файл ещё не скачался целиком, чистим обрывки чтобы не забивать диск
            file_ready = bool(job.get("file")) and Path(job["file"]).exists()
            if not file_ready:
                job["file"] = ""
                shutil.rmtree(config.DOWNLOAD_DIR / f"job{job['id']}", ignore_errors=True)
            store.save()
            await edit(bot, job, head(job) + f"❌ Не получилось: {html.escape(err_text)}",
                       retry_kb(job["id"]), final=True)
        finally:
            Worker.current = None
            Worker.task = None
            Worker.procs = []
            Worker.cancelled = 0


async def process(bot: Bot, job: dict) -> None:
    job["status"] = "running"
    store.save()
    folder = config.DOWNLOAD_DIR / f"job{job['id']}"
    next_allowed = [0.0]

    async def show(text: str, force: bool = False):
        now = time.monotonic()
        if force or now >= next_allowed[0]:
            wait = await edit(bot, job, head(job) + text, cancel_kb(job["id"]))
            next_allowed[0] = time.monotonic() + (wait if wait > 0 else TICK)

    # 1. скачать (если прошлый раз упала заливка — файл уже есть)
    path = Path(job["file"]) if job.get("file") else None
    if not path or not path.exists() or path.stat().st_size <= 0:
        job["file"] = ""
        shutil.rmtree(folder, ignore_errors=True)
        await show("⬇️ Скачиваю с YouTube…", force=True)
        phase = [""]
        t0 = [time.monotonic()]

        async def dl(got: int, total: int, what: str):
            if what != phase[0]:
                phase[0] = what
                t0[0] = time.monotonic()
            frac = min(got / total, 1.0) if total else 0.0
            pct = f" {frac:.0%}" if total else ""
            speed = got / max(time.monotonic() - t0[0], 1.0)
            await show(f"⬇️ Скачиваю {what}{pct}\n{bar(frac)} "
                       f"{gb(got)}{' из ' + gb(total) if total else ''}, {gb(int(speed))}/с")

        def titled(title: str):
            job["title"] = title
            store.save()

        async def stage(text: str):
            await show(text, force=True)

        res = await youtube.download(job["url"], folder, dl, Worker.procs, titled, stage)
        path = res.path
        job.update(title=res.title, file=str(path))
        store.save()
    size = path.stat().st_size

    # 2. залить на Drive
    async with drive.Drive() as d:
        free, total = await d.space()
        if total and free < size:
            raise drive.DriveError(f"на Google Drive свободно {gb(free)}, а ролик весит "
                                   f"{gb(size)} — освободите место и нажмите «Повторить»")
        await show(f"⬆️ Заливаю на Google Drive ({gb(size)})…", force=True)
        folder_id = await d.folder(config.DRIVE_FOLDER)

        async def up(sent: int, total_: int):
            frac = min(sent / total_, 1.0) if total_ else 0.0
            await show(f"⬆️ Заливаю на Google Drive {frac:.0%}\n{bar(frac)} "
                       f"{gb(sent)} из {gb(total_)}")

        result = await d.upload(path, folder_id, progress=up)

    job.update(status="done", link=result.link, file="")
    store.save()
    shutil.rmtree(folder, ignore_errors=True)
    note = ("Отправьте эту ссылку боту-переводчику." if result.shared
            else "⚠️ Не удалось автоматически открыть доступ по ссылке — откройте его вручную в Google Drive.")
    await edit(bot, job, head(job) + f"✅ Готово, {gb(size)}.\n\n{result.link}\n\n{note}",
               final=True)


async def ytdlp_updater() -> None:
    """Раз в сутки обновляет yt-dlp, не мешая текущему скачиванию."""
    await asyncio.sleep(60)
    while True:
        while Worker.current is not None:
            await asyncio.sleep(30)
        try:
            log.info("yt-dlp: %s", await youtube.update())
        except Exception as e:
            log.warning("yt-dlp не обновился: %s", e)
        await asyncio.sleep(24 * 3600)


def setup(r: Router) -> None:
    r.message.outer_middleware(AdminOnly())
    r.callback_query.outer_middleware(AdminOnly())
