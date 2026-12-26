"""Скачивание с YouTube через yt-dlp (отдельным процессом).

Отдельный процесс, а не библиотека: yt-dlp часто обновляется под изменения YouTube,
и свежая версия (yt-dlp -U) начинает работать со следующего ролика без
перезапуска бота. И отмена — просто остановка процесса.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from . import config

log = logging.getLogger(__name__)

URL_RE = re.compile(r"https?://(?:www\.|m\.|music\.)?(?:youtube\.com/(?:watch\?\S*v=|shorts/|live/|embed/)"
                    r"|youtu\.be/)[\w-]{6,}\S*", re.I)

_SKIP_EXTS = {".part", ".ytdl", ".tmp"}


class YouTubeError(RuntimeError):
    pass


@dataclass
class Result:
    path: Path
    title: str


def find_urls(text: str) -> list[str]:
    seen, out = set(), []
    for m in URL_RE.finditer(text or ""):
        url = m.group().rstrip(").,>]")
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


def _human(err: str) -> str:
    low = err.lower()
    if "no space left" in low:
        return "на сервере не хватило места на диске — ролик слишком большой"
    if "sign in to confirm" in low or "not a bot" in low:
        return "YouTube просит войти (защита от ботов) — пришлите боту файл cookies.txt (/cookies)"
    if "private video" in low:
        return "видео закрытое"
    if "removed" in low or "unavailable" in low or "not available" in low:
        return "видео недоступно (удалено или закрыто в этой стране)"
    if "members-only" in low or "join this channel" in low:
        return "видео только для спонсоров канала"
    if "premiere" in low or "live event will begin" in low:
        return "трансляция ещё не началась"
    if "http error 403" in low or "403: forbidden" in low:
        return "YouTube вернул ошибку 403 — попробуйте /update и повторите"
    if "timed out" in low or "connection reset" in low:
        return "обрыв связи с YouTube — попробуйте повторить"
    lines = [ln.strip() for ln in err.splitlines() if ln.strip()]
    return lines[-1][:300] if lines else "yt-dlp завершился с ошибкой"


def save_cookies(data: bytes) -> None:
    """Сохраняет cookies.txt (формат Netscape). ValueError — если это не куки YouTube."""
    text = data.decode("utf-8-sig", "replace").replace("\r\n", "\n")
    rows = [ln.removeprefix("#HttpOnly_").split("\t") for ln in text.splitlines()]
    if not any(len(r) == 7 and r[0].lstrip(".").endswith("youtube.com") for r in rows):
        raise ValueError("в файле нет куки YouTube в формате Netscape (cookies.txt)")
    if not text.startswith(("# Netscape HTTP Cookie File", "# HTTP Cookie File")):
        text = "# Netscape HTTP Cookie File\n" + text
    path = config.DATA_DIR / "cookies.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.write(text)
    tmp.replace(path)


def _find_downloaded_file(folder: Path) -> Path | None:
    candidates = [
        p for p in folder.iterdir()
        if p.is_file() and p.name != "cookies.txt"
        and p.suffix.lower() not in _SKIP_EXTS
        and not p.name.endswith(".part")
        and p.stat().st_size > 0
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_size)


async def download(url: str, folder: Path,
                   progress: Callable[[int, int, str], Awaitable[None] | None] | None = None,
                   procs: list | None = None,
                   on_title: Callable[[str], None] | None = None,
                   on_stage: Callable[[str], Awaitable[None] | None] | None = None) -> Result:
    """Качает ролик в folder. progress(скачано, всего, что_качаем). procs — куда положить
    процесс, чтобы его можно было остановить снаружи."""
    folder.mkdir(parents=True, exist_ok=True)
    # --print включает тихий режим и прячет ход скачивания — --progress возвращает его
    cmd = [
        config.YTDLP, url, "--no-playlist", "--newline", "--no-colors", "--no-simulate",
        "--progress", "--extractor-args", f"youtube:player_client={config.YT_CLIENTS}",
        "-P", str(folder), "-o", "%(title).150B [%(id)s].%(ext)s",
        "-S", f"res:{config.MAX_HEIGHT},ext:mp4:m4a", "--merge-output-format", "mp4",
        "-N", "4", "--retries", "10", "--fragment-retries", "10",
        "--file-access-retries", "5", "--socket-timeout", "30",
        "--print", "video:TITLE %(title)s",
        "--print", "after_move:FILE %(filepath)s",
        "--progress-template",
        "download:PROG %(progress.downloaded_bytes)s %(progress.total_bytes)s "
        "%(progress.total_bytes_estimate)s %(info.vcodec)s",
        "--progress-template",
        "postprocess:POST %(progress.status)s %(progress.postprocessor)s",
    ]
    master = config.DATA_DIR / "cookies.txt"
    if master.exists():
        # yt-dlp дописывает обновлённые куки в файл — работаем с копией
        copy = folder / "cookies.txt"
        shutil.copyfile(master, copy)
        cmd += ["--cookies", str(copy)]

    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        limit=1024 * 1024)
    if procs is not None:
        procs.append(proc)

    title, path, errors = "", None, []
    tail: deque[str] = deque(maxlen=20)
    merged_shown = False

    try:
        assert proc.stdout is not None
        async for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").rstrip()
            if line.startswith("PROG "):
                parts = line.split()
                try:
                    got = int(float(parts[1]))
                    total_raw = parts[2] if parts[2] != "NA" else parts[3]
                    total = int(float(total_raw)) if total_raw != "NA" else 0
                except (ValueError, IndexError):
                    continue
                what = "звук" if len(parts) > 4 and parts[4] == "none" else "видео"
                if progress:
                    res = progress(got, total, what)
                    if asyncio.iscoroutine(res):
                        await res
            elif line.startswith("POST "):
                if on_stage and not merged_shown and "started" in line:
                    merged_shown = True
                    res = on_stage("🔧 Склеиваю видео и звук…")
                    if asyncio.iscoroutine(res):
                        await res
            elif line.startswith("TITLE "):
                title = line[6:]
                if on_title:
                    on_title(title)
            elif line.startswith("FILE "):
                path = Path(line[5:])
            elif line.startswith("ERROR"):
                msg = line.removeprefix("ERROR:").strip()
                errors.append(msg)
                tail.append(line)
            elif line:
                tail.append(line)
                log.debug("yt-dlp: %s", line)
        rc = await proc.wait()
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
        if procs is not None and proc in procs:
            procs.remove(proc)

    if rc == 0 and (not path or not path.exists()):
        path = _find_downloaded_file(folder)

    if rc != 0 or not path or not path.exists() or path.stat().st_size <= 0:
        if rc < 0:
            raise asyncio.CancelledError()
        raw_err = "\n".join(errors) if errors else "\n".join(tail)
        if tail:
            log.warning("yt-dlp завершился с кодом %s; хвост вывода:\n%s", rc, "\n".join(tail))
        raise YouTubeError(_human(raw_err))

    return Result(path, title or path.stem)


async def update() -> str:
    """yt-dlp -U — YouTube регулярно ломает старые версии."""
    proc = await asyncio.create_subprocess_exec(
        config.YTDLP, "-U", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=120)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise RuntimeError("таймаут обновления yt-dlp") from None
    ver = await asyncio.create_subprocess_exec(config.YTDLP, "--version",
                                               stdout=asyncio.subprocess.PIPE)
    v, _ = await asyncio.wait_for(ver.communicate(), timeout=30)
    return v.decode("utf-8", "replace").strip() or out.decode("utf-8", "replace")[-200:]
