"""Очередь роликов в data/queue.json — переживает перезапуск бота."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

KEEP = 100   # сколько завершённых заданий помнить


class Store:
    def __init__(self, path: Path):
        self.path = path
        try:
            data = json.loads(path.read_text("utf-8"))
        except (FileNotFoundError, ValueError):
            data = {}
        self.next_id: int = data.get("next_id", 1)
        self.jobs: list[dict] = data.get("jobs", [])

    def save(self) -> None:
        done = [j for j in self.jobs if j["status"] in ("done", "failed", "cancelled")]
        drop = {id(j) for j in done[:-KEEP]} if len(done) > KEEP else set()
        self.jobs = [j for j in self.jobs if id(j) not in drop]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"next_id": self.next_id, "jobs": self.jobs},
                                  ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, self.path)

    def add(self, chat: int, url: str) -> dict:
        job = {"id": self.next_id, "chat": chat, "url": url, "status": "queued", "msg": 0,
               "title": "", "file": "", "link": "", "error": "", "crashes": 0,
               "created": int(time.time())}
        self.next_id += 1
        self.jobs.append(job)
        self.save()
        return job

    def get(self, job_id: int) -> dict | None:
        return next((j for j in self.jobs if j["id"] == job_id), None)

    def find_active_url(self, chat: int, url: str) -> dict | None:
        return next((j for j in self.jobs
                     if j["chat"] == chat and j["url"] == url
                     and j["status"] in ("queued", "running")), None)

    def next_queued(self) -> dict | None:
        return next((j for j in self.jobs if j["status"] == "queued"), None)

    def active(self) -> list[dict]:
        return [j for j in self.jobs if j["status"] in ("queued", "running")]

    def requeue_running(self, max_crashes: int = 2) -> tuple[int, list[dict]]:
        """Возвращает прерванные задания в очередь, но обрывает бесконечный цикл падений."""
        requeued = 0
        aborted: list[dict] = []
        for j in self.jobs:
            if j["status"] == "running":
                crashes = int(j.get("crashes") or 0) + 1
                j["crashes"] = crashes
                if crashes <= max_crashes:
                    j["status"] = "queued"
                    requeued += 1
                else:
                    j["status"] = "failed"
                    j["error"] = ("задание несколько раз прерывалось при перезапуске бота "
                                  "(вероятно, на сервере не хватило памяти RAM или места на диске)")
                    aborted.append(j)
        if requeued or aborted:
            self.save()
        return requeued, aborted

    def keep_job_ids(self, max_failed_age: int = 86400) -> set[int]:
        """ID заданий, чьи временные файлы ещё могут понадобиться."""
        now = int(time.time())
        keep: set[int] = set()
        for j in self.jobs:
            if j["status"] in ("queued", "running"):
                keep.add(j["id"])
            elif (j["status"] == "failed" and j.get("file")
                  and (now - int(j.get("created") or 0)) < max_failed_age):
                keep.add(j["id"])
        return keep
