"""Запуск: python -m ytdrive"""
import asyncio
import contextlib
import html
import logging
import shutil

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter, TelegramUnauthorizedError
from aiogram.types import BotCommand

from . import bot as handlers
from . import config
from .store import Store


async def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if not config.BOT_TOKEN or not config.ADMIN_IDS:
        raise SystemExit("В .env нужны BOT_TOKEN и ADMIN_IDS")
    config.DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    handlers.store = Store(config.DATA_DIR / "queue.json")
    requeued, aborted = handlers.store.requeue_running(max_crashes=2)
    if requeued:
        logging.info("вернул в очередь прерванных заданий: %d", requeued)
    if aborted:
        logging.warning("остановил зациклившихся заданий: %d", len(aborted))
    handlers.cleanup_downloads()

    bot = Bot(config.BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    handlers.setup(handlers.router)
    dp.include_router(handlers.router)
    # «Слишком часто» при запуске не должно ронять бота: перезапуски каждые 10 с
    # только продлевали бы ограничение Telegram
    pause = 0
    while True:
        try:
            await bot.get_me()
            break
        except TelegramRetryAfter as e:
            pause = min(max(e.retry_after * 2, pause * 2), 900)
            logging.warning("Telegram просит подождать %s с, жду %s с", e.retry_after, pause)
            await asyncio.sleep(pause)
        except TelegramUnauthorizedError:
            logging.error("Telegram не принял BOT_TOKEN — впишите новый в .env и перезапустите")
            await asyncio.sleep(3600)

    for job in aborted:
        shutil.rmtree(config.DOWNLOAD_DIR / f"job{job['id']}", ignore_errors=True)
        await handlers.edit(
            bot, job,
            handlers.head(job) + f"❌ Не получилось: {html.escape(job['error'])}",
            handlers.retry_kb(job["id"]), final=True)

    try:
        commands = [BotCommand(command="start", description="Как пользоваться"),
                    BotCommand(command="drive", description="Подключить Google Drive"),
                    BotCommand(command="status", description="Место на Drive и очередь")]
        if await bot.get_my_commands() != commands:
            await bot.set_my_commands(commands)
    except TelegramAPIError as e:
        logging.warning("команды меню не обновлены: %s", e)

    bg_tasks = [
        asyncio.create_task(handlers.worker(bot)),
        asyncio.create_task(handlers.ytdlp_updater()),
    ]
    try:
        await dp.start_polling(bot)
    finally:
        for t in bg_tasks:
            t.cancel()
        with contextlib.suppress(Exception):
            await asyncio.gather(*bg_tasks, return_exceptions=True)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
