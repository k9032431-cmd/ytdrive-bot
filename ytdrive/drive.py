"""Google Drive: вход по коду (device flow) и заливка больших файлов кусками.

Доступ drive.file: бот видит только то, что сам создал (папку и файлы в ней) —
чужие файлы на Drive клиента ему недоступны. Токен входа лежит в data/google.json.

Заливка — resumable upload кусками по 8 МБ: обрыв сети не начинает файл заново,
продолжаем с того байта, который Google уже принял.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

import httpx

from . import config

log = logging.getLogger(__name__)

SCOPE = "https://www.googleapis.com/auth/drive.file"
CHUNK = 8 * 1024 * 1024           # кратно 256 КБ, меньше нагрузка на RAM и таймауты
FOLDER_MIME = "application/vnd.google-apps.folder"
MAX_SESSION_RESTARTS = 1


class DriveError(RuntimeError):
    pass


class NotConnected(DriveError):
    pass


class _SessionLost(DriveError):
    pass


@dataclass
class DeviceCode:
    device_code: str
    user_code: str
    url: str
    interval: int
    expires_at: float


@dataclass
class Uploaded:
    id: str
    link: str
    shared: bool = True


def _json_safe(r: httpx.Response) -> dict:
    try:
        data = r.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _parse_range(header: str | None) -> int | None:
    if not header:
        return None
    m = re.search(r"bytes=\d+-(\d+)", header)
    return int(m.group(1)) if m else None


def _token_file() -> Path:
    return config.DATA_DIR / "google.json"


def connected() -> bool:
    return _token_file().exists()


def _load() -> dict:
    try:
        return json.loads(_token_file().read_text("utf-8"))
    except FileNotFoundError:
        raise NotConnected("Google Drive не подключён — команда /drive") from None
    except ValueError:
        raise NotConnected("файл входа Google повреждён — выполните /drive заново") from None


def _save(data: dict) -> None:
    path = _token_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), "utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def disconnect() -> None:
    _token_file().unlink(missing_ok=True)


# ---------- вход ----------

async def start_login() -> DeviceCode:
    if not config.GOOGLE_CLIENT_ID:
        raise DriveError("в .env нет GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET")
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"{config.GOOGLE_OAUTH}/device/code",
                             data={"client_id": config.GOOGLE_CLIENT_ID, "scope": SCOPE})
    except httpx.TransportError as e:
        raise DriveError(f"не удалось связаться с Google: {e}") from None
    if r.status_code != 200:
        raise DriveError(f"Google не выдал код входа: {r.status_code} {r.text[:300]}")
    d = _json_safe(r)
    url = d.get("verification_url") or d.get("verification_uri")
    if not d.get("device_code") or not d.get("user_code") or not url:
        raise DriveError("Google вернул неполный ответ при запросе кода входа")
    return DeviceCode(d["device_code"], d["user_code"], url,
                      int(d.get("interval", 5)), time.time() + int(d.get("expires_in", 1800)))


async def finish_login(code: DeviceCode) -> None:
    """Ждёт, пока человек подтвердит вход на google.com/device. Ошибка — если отказал или истекло."""
    interval = max(code.interval, 5)
    async with httpx.AsyncClient(timeout=30) as c:
        while time.time() < code.expires_at:
            await asyncio.sleep(interval)
            try:
                r = await c.post(f"{config.GOOGLE_OAUTH}/token", data={
                    "client_id": config.GOOGLE_CLIENT_ID,
                    "client_secret": config.GOOGLE_CLIENT_SECRET,
                    "device_code": code.device_code,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
            except httpx.TransportError as e:
                log.warning("вход в Google: временный сбой сети: %s", e)
                continue
            d = _json_safe(r)
            if r.status_code == 200 and d.get("refresh_token") and d.get("access_token"):
                _save({"refresh_token": d["refresh_token"], "access_token": d["access_token"],
                       "expires_at": time.time() + int(d.get("expires_in", 3600)) - 60})
                return
            if r.status_code >= 500:
                continue
            err = d.get("error")
            if err == "authorization_pending":
                continue
            if err == "slow_down":
                interval += 5
                continue
            if err == "access_denied":
                raise DriveError("вход в Google отклонён")
            raise DriveError(f"Google: {err or r.status_code} {d.get('error_description', '')}")
    raise DriveError("код входа истёк — попробуйте /drive ещё раз")


async def _access_token(c: httpx.AsyncClient, force: bool = False) -> str:
    data = _load()
    if not force and data.get("access_token") and data.get("expires_at", 0) > time.time():
        return data["access_token"]
    if not data.get("refresh_token"):
        raise NotConnected("нет токена обновления Google — выполните /drive заново")
    last = ""
    for attempt in range(4):
        try:
            r = await c.post(f"{config.GOOGLE_OAUTH}/token", data={
                "client_id": config.GOOGLE_CLIENT_ID,
                "client_secret": config.GOOGLE_CLIENT_SECRET,
                "refresh_token": data["refresh_token"],
                "grant_type": "refresh_token"})
        except httpx.TransportError as e:
            last = f"сеть: {e}"
            await asyncio.sleep(2 ** attempt)
            continue
        d = _json_safe(r)
        if r.status_code == 200 and d.get("access_token"):
            data["access_token"] = d["access_token"]
            data["expires_at"] = time.time() + int(d.get("expires_in", 3600)) - 60
            if d.get("refresh_token"):
                data["refresh_token"] = d["refresh_token"]
            _save(data)
            return data["access_token"]
        if d.get("error") == "invalid_grant":
            raise NotConnected("Google отозвал вход (пароль сменили или доступ сняли) — /drive заново")
        last = f"{r.status_code} {r.text[:200]}"
        if r.status_code in (429, 500, 502, 503, 504):
            await asyncio.sleep(2 ** attempt)
            continue
        break
    raise DriveError(f"Google не обновил вход: {last}")


class Drive:
    """Сессия работы с Drive: сама обновляет токен и повторяет временные сбои."""

    def __init__(self):
        self.c = httpx.AsyncClient(timeout=httpx.Timeout(connect=30, read=180, write=300, pool=60))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.c.aclose()

    async def _call(self, method: str, url: str, *, ok=(200,), headers: dict | None = None,
                    **kw) -> httpx.Response:
        last = ""
        force = False      # 401 — токен протух раньше срока, берём новый
        for attempt in range(6):
            h = dict(headers or {})
            h["Authorization"] = "Bearer " + await _access_token(self.c, force)
            force = False
            try:
                r = await self.c.request(method, url, headers=h, **kw)
            except httpx.TransportError as e:
                last = f"сеть: {e}"
                await asyncio.sleep(2 ** attempt)
                continue
            if r.status_code in ok:
                return r
            last = f"{r.status_code} {r.text[:300]}"
            if r.status_code == 403 and "storageQuotaExceeded" in r.text:
                raise DriveError("на Google Drive закончилось место")
            force = r.status_code == 401
            if r.status_code in (401, 429, 500, 502, 503, 504) or (
                    r.status_code == 403 and ("rateLimitExceeded" in r.text
                                              or "userRateLimitExceeded" in r.text)):
                await asyncio.sleep(2 ** attempt)
                continue
            break
        raise DriveError(f"Google Drive: {last}")

    async def space(self) -> tuple[int, int]:
        """(свободно, всего) байт; всего 0 — без ограничения."""
        r = await self._call("GET", f"{config.DRIVE_API}/drive/v3/about",
                             params={"fields": "storageQuota"})
        q = _json_safe(r).get("storageQuota", {})
        limit = int(q.get("limit") or 0)
        return (limit - int(q.get("usage") or 0) if limit else -1), limit

    async def folder(self, name: str) -> str:
        safe = name.replace("\\", "\\\\").replace("'", "\\'")
        q = f"mimeType='{FOLDER_MIME}' and name='{safe}' and trashed=false"
        r = await self._call("GET", f"{config.DRIVE_API}/drive/v3/files",
                             params={"q": q, "fields": "files(id)", "spaces": "drive"})
        files = _json_safe(r).get("files") or []
        if files:
            return files[0]["id"]
        r = await self._call("POST", f"{config.DRIVE_API}/drive/v3/files",
                             params={"fields": "id"}, json={"name": name, "mimeType": FOLDER_MIME})
        return r.json()["id"]

    async def _upload_session(self, path: Path, size: int, folder_id: str, mime: str,
                              progress: Callable[[int, int], Awaitable[None] | None] | None
                              ) -> dict:
        r = await self._call(
            "POST", f"{config.DRIVE_API}/upload/drive/v3/files",
            params={"uploadType": "resumable", "fields": "id,webViewLink"},
            headers={"X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(size)},
            json={"name": path.name, "parents": [folder_id]})
        session = r.headers.get("Location")
        if not session:
            raise DriveError("Google Drive не вернул адрес сессии заливки")
        sent = 0
        fails = 0
        force_refresh = False
        meta: dict | None = None

        with open(path, "rb") as f:
            while True:
                token = await _access_token(self.c, force=force_refresh)
                force_refresh = False
                if sent >= size:
                    chunk = b""
                    headers = {
                        "Authorization": f"Bearer {token}",
                        "Content-Range": f"bytes */{size}",
                        "Content-Length": "0",
                    }
                else:
                    f.seek(sent)
                    chunk = f.read(CHUNK)
                    end = sent + len(chunk) - 1
                    headers = {
                        "Authorization": f"Bearer {token}",
                        "Content-Range": f"bytes {sent}-{end}/{size}",
                        "Content-Length": str(len(chunk)),
                    }
                try:
                    r = await self.c.put(session, content=chunk, headers=headers)
                except httpx.TransportError as e:
                    r = None
                    log.warning("заливка: обрыв на %d/%d байте: %s", sent, size, e)

                if r is not None and r.status_code in (200, 201):
                    parsed = _json_safe(r)
                    if parsed.get("id"):
                        meta = parsed
                        break
                    log.warning("заливка: ответ %d без id файла: %s", r.status_code, r.text[:200])

                elif r is not None and r.status_code == 308:
                    last_byte = _parse_range(r.headers.get("Range"))
                    new_sent = (last_byte + 1) if last_byte is not None else 0
                    if new_sent > sent and new_sent <= size:
                        sent = new_sent
                        fails = 0
                        if progress:
                            res = progress(sent, size)
                            if asyncio.iscoroutine(res):
                                await res
                        continue
                    log.warning("заливка: 308 без прогресса (было %d, стало %d из %d, Range=%r)",
                                sent, new_sent, size, r.headers.get("Range"))

                elif r is not None and r.status_code == 401:
                    force_refresh = True
                    fails += 1
                    if fails > 8:
                        raise DriveError("Google отклонил токен во время заливки — выполните /drive")
                    await asyncio.sleep(min(2 ** fails, 30))
                    continue

                elif r is not None and r.status_code in (404, 410):
                    raise _SessionLost("Google закрыл сессию заливки")

                elif r is not None and r.status_code == 403:
                    if "storageQuotaExceeded" in r.text:
                        raise DriveError("на Google Drive закончилось место")
                    if "rateLimitExceeded" not in r.text and "userRateLimitExceeded" not in r.text:
                        raise DriveError(f"Google Drive отказал в доступе (403): {r.text[:200]}")

                elif r is not None and r.status_code in (400, 412):
                    raise DriveError(f"Google Drive отклонил загрузку ({r.status_code}): {r.text[:200]}")

                fails += 1
                if fails > 8:
                    detail = f"{r.status_code} {r.text[:200]}" if r is not None else "обрыв сети"
                    raise DriveError(f"заливка не идёт: {detail}")
                await asyncio.sleep(min(2 ** fails, 60))

                # спросить, сколько уже принято, и продолжить с того места
                try:
                    token = await _access_token(self.c)
                    st = await self.c.put(
                        session,
                        content=b"",
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Content-Range": f"bytes */{size}",
                            "Content-Length": "0",
                        },
                    )
                    if st.status_code in (200, 201):
                        parsed = _json_safe(st)
                        if parsed.get("id"):
                            meta = parsed
                            break
                    elif st.status_code == 308:
                        last_byte = _parse_range(st.headers.get("Range"))
                        if last_byte is not None:
                            probed = min(last_byte + 1, size)
                            if probed > sent:
                                sent = probed
                                fails = 0
                                if progress:
                                    res = progress(sent, size)
                                    if asyncio.iscoroutine(res):
                                        await res
                            elif probed < sent:
                                sent = probed
                    elif st.status_code in (404, 410):
                        raise _SessionLost("Google потерял сессию заливки")
                    elif st.status_code == 401:
                        force_refresh = True
                except httpx.TransportError as e:
                    log.warning("заливка: ошибка проверки статуса на %d/%d байте: %s", sent, size, e)

        if not meta:
            raise DriveError("Google Drive не подтвердил завершение заливки")
        return meta

    async def upload(self, path: Path, folder_id: str, mime: str = "video/mp4",
                     progress: Callable[[int, int], Awaitable[None] | None] | None = None
                     ) -> Uploaded:
        size = path.stat().st_size
        if size <= 0:
            raise DriveError("скачанный файл пустой (0 байт)")

        meta: dict | None = None
        for attempt in range(1 + MAX_SESSION_RESTARTS):
            try:
                meta = await self._upload_session(path, size, folder_id, mime, progress)
                break
            except _SessionLost as e:
                if attempt >= MAX_SESSION_RESTARTS:
                    raise DriveError(f"{e} — попробуйте повторить") from None
                log.warning("%s — создаю новую сессию заливки (%d/%d)",
                            e, attempt + 1, MAX_SESSION_RESTARTS)

        assert meta is not None
        if progress:
            res = progress(size, size)
            if asyncio.iscoroutine(res):
                await res

        # открыть по ссылке — бот-переводчик качает без входа в Google
        shared = True
        try:
            await self._call("POST", f"{config.DRIVE_API}/drive/v3/files/{meta['id']}/permissions",
                             json={"role": "reader", "type": "anyone"})
        except DriveError as e:
            log.warning("файл %s залит, но не удалось открыть доступ по ссылке: %s", meta["id"], e)
            shared = False

        link = meta.get("webViewLink") or f"https://drive.google.com/file/d/{meta['id']}/view"
        return Uploaded(meta["id"], link, shared=shared)
