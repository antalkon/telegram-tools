"""Photo analysis through the external classification service: settings, queue and worker.

The service receives an avatar already downloaded to data/avatars and answers with a JSON
verdict — gender today, more kinds later (age, etc.). Verdicts are stored one per
(task, photo_id) in `photo_analyses`. The panel enqueues peers; the worker drains the queue
in batches of `batch_size` so a mass run doesn't hammer the service.

Adding a new analysis kind later only needs a new TASK_* constant here plus a label map —
the queue, the worker and the client are kind-agnostic.
"""

import asyncio
import base64
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from sqlalchemy import func, select, update

from app.config import get_settings
from app.db import SessionLocal
from app.models import JobParticipant, PhotoAnalysis, Setting, TgPeer, iso, utcnow
from app.security import decrypt, encrypt
from app.telegram.peers import avatar_path

log = logging.getLogger(__name__)
KEY = "photo_analysis"
TASK_GENDER = "gender"

# What the service answers for the gender task; the panel shows label_ru to the user.
GENDER_LABELS: dict[str, str] = {
    "girl": "девушка",
    "man": "мужчина",
    "undeterminable": "неопределимо",
    "not_human": "нет лица",
}
# The service may add new kinds; unknown verdicts fall back to the raw label.
TASK_LABELS: dict[str, dict[str, str]] = {TASK_GENDER: GENDER_LABELS}

DEFAULTS: dict[str, Any] = {
    "api_url": None,  # e.g. http://127.0.0.1:8000
    "api_token_enc": None,
    "batch_size": 50,  # images sent per batch when draining the queue
    "concurrency": 4,  # parallel requests inside one batch
    "batch_pause": 2.0,  # seconds between batches
    "auto_new_sources": "off",  # classify the avatars collected for a new source
}

HTTP_TIMEOUT = httpx.Timeout(30.0, connect=10.0)

# 1x1 PNG: a real image the service must decode (answer "нет лица"), which proves the URL,
# the token and the whole pipeline without sending anyone's photo.
_PNG_1X1 = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


class ServiceError(Exception):
    """The photo service refused or failed; the message is user-facing.
    `retryable` means the service itself is down or stalled — the queue rows stay queued
    and the worker retries later, instead of failing every image in the batch."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


# ---------- settings ----------

def normalize_url(value: str | None) -> str | None:
    if value is None:
        return None
    url = value.strip().rstrip("/")
    if not url:
        return None
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"Некорректный адрес сервиса: {url}")
    return url


async def get_settings() -> dict[str, Any]:
    async with SessionLocal() as db:
        row = await db.get(Setting, KEY)
    return DEFAULTS | (row.value if row else {})


def public_settings(s: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in s.items() if k != "api_token_enc"}
    out["api_token_set"] = bool(s.get("api_token_enc"))
    return out


async def save_settings(patch: dict[str, Any]) -> dict[str, Any]:
    cur = await get_settings()
    if "api_token" in patch:
        token = (patch.pop("api_token") or "").strip()
        cur["api_token_enc"] = encrypt(token) if token else None
    cur |= {k: v for k, v in patch.items() if k in DEFAULTS}
    async with SessionLocal() as db:
        row = await db.get(Setting, KEY) or Setting(key=KEY)
        row.value = cur
        db.add(row)
        await db.commit()
    return cur


# ---------- client ----------

def make_client() -> httpx.AsyncClient:
    """Single place to build the HTTP client; tests swap the transport here."""
    return httpx.AsyncClient(timeout=HTTP_TIMEOUT)


async def _headers(s: dict[str, Any]) -> dict[str, str]:
    if not s.get("api_token_enc"):
        raise ServiceError("Токен сервиса не задан — укажите его в «Настройки → Анализ фото»")
    return {"X-API-Token": decrypt(s["api_token_enc"])}


async def predict(s: dict[str, Any], image: Path | bytes, *, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """POST /predict with one image. Raises ServiceError with a readable message on any failure."""
    if not s.get("api_url"):
        raise ServiceError("Адрес сервиса не задан — укажите его в «Настройки → Анализ фото»")
    headers = await _headers(s)
    url = f"{s['api_url']}/predict"
    own = client is None
    if client is None:
        client = make_client()
    try:
        if isinstance(image, bytes):
            files, name = {"file": ("avatar.png", image, "image/png")}, "bytes"
        else:
            files, name = {"file": (image.name, image.read_bytes(), "image/jpeg")}, image.name
        r = await client.post(url, headers=headers, files=files)
        if r.status_code == 401:
            raise ServiceError("Сервис отклонил токен (401) — проверьте токен в настройках")
        if r.status_code == 413:
            raise ServiceError(f"Фото «{name}» больше лимита сервиса (413)")
        if r.status_code == 422:
            raise ServiceError(f"Сервис не смог прочитать «{name}» как изображение (422)")
        if r.status_code >= 400:
            raise ServiceError(f"Сервис ответил ошибкой {r.status_code}")
        data = r.json()
        if not isinstance(data, dict) or "result" not in data:
            raise ServiceError(f"Неожиданный ответ сервиса: {r.text[:200]}")
        return data
    except httpx.TimeoutException as e:
        raise ServiceError("Сервис не ответил вовремя (таймаут)", retryable=True) from e
    except httpx.HTTPError as e:
        raise ServiceError(f"Сервис недоступен: {type(e).__name__}", retryable=True) from e
    finally:
        if own:
            await client.aclose()


async def test_connection(s: dict[str, Any]) -> dict[str, Any]:
    """Health check plus a real /predict with a tiny built-in image: proves URL, token and pipeline."""
    if not s.get("api_url"):
        raise ServiceError("Адрес сервиса не задан")
    headers = await _headers(s) if s.get("api_token_enc") else {}
    async with make_client() as client:
        try:
            r = await client.get(f"{s['api_url']}/health", headers=headers)
        except httpx.HTTPError as e:
            raise ServiceError(f"Сервис недоступен: {type(e).__name__}") from e
        if r.status_code != 200:
            raise ServiceError(f"/health ответил {r.status_code} — это не сервис анализа фото?")
        sample = await predict(s, _PNG_1X1, client=client)
    return {"health": "ok", "predict": "ok", "sample": sample}


# ---------- queue ----------

def label_of(task: str, verdict: str | None) -> str | None:
    labels = TASK_LABELS.get(task, GENDER_LABELS)
    return labels.get(verdict or "", verdict)


def row_out(row: PhotoAnalysis | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out: dict[str, Any] = {
        "task": row.task, "photo_id": str(row.photo_id), "peer_id": row.peer_id,
        "status": row.status, "error": row.error, "created_at": iso(row.created_at),
        "finished_at": iso(row.finished_at),
    }
    if row.status == "done" and row.result:
        res = row.result
        out |= {"result": res.get("result"), "label_ru": res.get("label_ru") or label_of(row.task, res.get("result")),
                "confidence": res.get("confidence"), "faces_detected": res.get("faces_detected"), "faces": res.get("faces")}
    return out


async def enqueue_peers(
    db, peer_ids, *, task: str = TASK_GENDER, priority: int = 0, force: bool = False,
) -> dict[str, int]:
    """Queue the current avatars of these peers. Returns counters:
    queued (new or re-queued), pending (already in the queue), done (same photo already judged),
    no_avatar (no photo or the file isn't on disk)."""
    ids = list(dict.fromkeys(peer_ids))
    stats = {"queued": 0, "pending": 0, "done": 0, "no_avatar": 0, "total": len(ids)}
    peers: dict[int, TgPeer] = {}
    for i in range(0, len(ids), 900):
        for p in (await db.execute(select(TgPeer).where(TgPeer.id.in_(ids[i:i + 900])))).scalars():
            peers[p.id] = p
    now = utcnow()
    for pid in ids:
        peer = peers.get(pid)
        photo_id = peer.photo_id if peer else None
        if not photo_id or not avatar_path(photo_id).exists():
            stats["no_avatar"] += 1
            continue
        row = await db.get(PhotoAnalysis, (task, photo_id))
        if row is None:
            db.add(PhotoAnalysis(task=task, photo_id=photo_id, peer_id=pid, status="queued",
                                 priority=priority, created_at=now))
            stats["queued"] += 1
        elif row.status == "done" and not force:
            stats["done"] += 1
        elif row.status in ("queued", "running"):
            stats["pending"] += 1
        else:  # failed → try again
            row.status, row.error, row.result = "queued", None, {}
            row.priority, row.created_at, row.finished_at = priority, now, None
            stats["queued"] += 1
    await db.commit()
    if stats["queued"]:
        worker.kick()
    return stats


async def enqueue_for_job(
    db, *, job_ids, extra_ids=(), task: str = TASK_GENDER, priority: int = 0, force: bool = False,
) -> dict[str, int]:
    """Everyone found by a collection (its participants) plus the source itself."""
    ids = set(extra_ids)
    for job_id in job_ids:
        rows = (await db.execute(select(JobParticipant.peer_id).where(JobParticipant.job_id == job_id))).scalars()
        ids |= set(rows)
    return await enqueue_peers(db, ids, task=task, priority=priority, force=force)


async def after_collection(
    *, tool_mode: str | None, data_job_id: int, source_id: int | None,
    download_avatars: bool = True, task: str = TASK_GENDER,
) -> dict[str, int] | None:
    """Called at the end of a collection run. Honors the per-run option first
    («сразу» / «в очередь» / «нет»), then the global default from the settings.
    Returns the enqueue stats for the job result, or None when disabled."""
    mode = tool_mode
    if mode is None:
        mode = (await get_settings())["auto_new_sources"]
    if mode == "off" or not download_avatars or source_id is None:
        return None
    async with SessionLocal() as db:
        return await enqueue_for_job(db, job_ids=[data_job_id], extra_ids=[source_id],
                                     task=task, priority=5 if mode == "now" else 0)


# ---------- worker ----------

class PhotoWorker:
    """Drains the queue in batches: takes up to `batch_size` queued rows, judges them with
    limited concurrency, sleeps `batch_pause` and repeats. Kicked on enqueue, otherwise polls."""

    POLL_SECONDS = 5.0
    UNAVAILABLE_BACKOFF = 30.0  # service down: leave rows queued, retry later

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._kick = asyncio.Event()
        self.state: dict[str, Any] = {"last_error": None, "last_batch": None, "last_run_at": None}

    def kick(self) -> None:
        self._kick.set()

    def start(self) -> None:
        if self._task is None:
            self._kick.clear()
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def recover(self) -> None:
        """Rows left "running" by a restart are queued again, like the job runner does."""
        async with SessionLocal() as db:
            await db.execute(update(PhotoAnalysis).where(PhotoAnalysis.status == "running").values(status="queued"))
            await db.commit()

    async def _loop(self) -> None:
        while True:
            try:
                n = await self.process_batch()
                if n:
                    continue  # drain immediately: the queue may hold several batches
            except ServiceError as e:
                self.state["last_error"] = str(e)
                log.info("photo worker: %s", e)
                await asyncio.sleep(self.UNAVAILABLE_BACKOFF)
                continue
            except Exception:
                log.exception("photo worker batch failed")
                self.state["last_error"] = "Ошибка при обработке пакета — см. журнал"
                await asyncio.sleep(10)
                continue
            self.state["last_error"] = None
            self._kick.clear()
            try:
                await asyncio.wait_for(self._kick.wait(), timeout=self.POLL_SECONDS)
            except TimeoutError:
                pass

    async def process_batch(self) -> int:
        """One batch: claim queued rows (priority first), call the service, store verdicts.
        Returns how many rows were processed."""
        from app.jobs.runner import runner

        if runner.blocked:  # data import or wipe in progress
            return 0
        s = await get_settings()
        if not s.get("api_url") or not s.get("api_token_enc"):
            return 0
        batch_size = max(1, int(s["batch_size"] or 1))
        async with SessionLocal() as db:
            rows = (await db.execute(
                select(PhotoAnalysis).where(PhotoAnalysis.status == "queued")
                .order_by(PhotoAnalysis.priority.desc(), PhotoAnalysis.created_at.asc())
                .limit(batch_size))).scalars().all()
            if not rows:
                return 0
            await db.execute(update(PhotoAnalysis)
                             .where(PhotoAnalysis.task.in_([r.task for r in rows]),
                                    PhotoAnalysis.photo_id.in_([r.photo_id for r in rows]))
                             .values(status="running"))
            await db.commit()
        try:
            await self._judge(s, rows)
        except ServiceError as e:
            # service down/stalled: put the claimed rows back into the queue
            self.state["last_error"] = str(e)
            async with SessionLocal() as db:
                await db.execute(update(PhotoAnalysis)
                                 .where(PhotoAnalysis.task.in_([r.task for r in rows]),
                                        PhotoAnalysis.photo_id.in_([r.photo_id for r in rows]))
                                 .values(status="queued"))
                await db.commit()
            raise
        self.state |= {"last_batch": len(rows), "last_run_at": iso(utcnow())}
        pause = float(s.get("batch_pause") or 0)
        if pause > 0:
            await asyncio.sleep(pause)
        return len(rows)

    async def _judge(self, s: dict[str, Any], rows: list[PhotoAnalysis]) -> None:
        """Call the service for each claimed row. A retryable failure (service down or stalled)
        aborts the batch: unprocessed rows stay queued and the loop backs off for a while."""
        sem = asyncio.Semaphore(max(1, int(s.get("concurrency") or 1)))
        results: dict[tuple[str, int], dict[str, Any]] = {}
        abort: ServiceError | None = None

        async def one(row: PhotoAnalysis) -> None:
            nonlocal abort
            async with sem:
                if abort:  # the service is down: don't send the rest of the batch
                    return
                key = (row.task, row.photo_id)
                try:
                    verdict = await predict(s, avatar_path(row.photo_id))
                    results[key] = {"status": "done", "result": verdict, "error": None}
                except ServiceError as e:
                    if e.retryable:
                        abort = e
                    else:
                        results[key] = {"status": "failed", "result": {}, "error": str(e)}
                except Exception as e:  # unexpected: fail just this row, keep the batch going
                    log.exception("photo predict crashed")
                    results[key] = {"status": "failed", "result": {}, "error": str(e) or type(e).__name__}

        await asyncio.gather(*(one(r) for r in rows))
        if abort:
            raise abort
        async with SessionLocal() as db:
            for (task, photo_id), patch in results.items():
                await db.execute(update(PhotoAnalysis)
                                 .where(PhotoAnalysis.task == task, PhotoAnalysis.photo_id == photo_id)
                                 .values(status=patch["status"], result=patch["result"], error=patch["error"],
                                         finished_at=utcnow()))
            await db.commit()


worker = PhotoWorker()


# ---------- stats ----------

async def peer_analysis(db, peer_id: int, *, task: str = TASK_GENDER) -> dict[str, Any] | None:
    """The verdict on a peer's current photo, for the profile page (None = no photo or none yet)."""
    peer = await db.get(TgPeer, peer_id)
    if peer is None or not peer.photo_id:
        return None
    return row_out(await db.get(PhotoAnalysis, (task, peer.photo_id)))


async def queue_stats() -> dict[str, Any]:
    async with SessionLocal() as db:
        counts = dict((await db.execute(
            select(PhotoAnalysis.status, func.count()).group_by(PhotoAnalysis.status))).all())
        last = (await db.execute(
            select(PhotoAnalysis).where(PhotoAnalysis.status.in_(("done", "failed")))
            .order_by(PhotoAnalysis.finished_at.desc()).limit(1))).scalar()
    return {
        "queued": counts.get("queued", 0), "running": counts.get("running", 0),
        "done": counts.get("done", 0), "failed": counts.get("failed", 0),
        "last_finished_at": iso(last.finished_at) if last else None,
    }
