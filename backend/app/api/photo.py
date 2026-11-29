"""Photo analysis endpoints: settings, connection test, the queue and bulk enqueueing."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from app import photo
from app.db import get_db
from app.insights.common import active_jobs, cards
from app.models import PhotoAnalysis, TgPeer
from app.security import require_admin

router = APIRouter(tags=["photo"], dependencies=[Depends(require_admin)])


# ---------- settings ----------

@router.get("/photo/settings")
async def get_photo_settings():
    s = await photo.get_settings()
    return photo.public_settings(s) | {
        "queue": await photo.queue_stats(),
        "worker": {k: photo.worker.state.get(k) for k in ("last_error", "last_batch", "last_run_at")},
    }


class PhotoSettingsIn(BaseModel):
    api_url: str | None = Field(None, max_length=256)
    api_token: str | None = Field(None, max_length=256, description="Empty string clears the stored token")
    batch_size: int | None = Field(None, ge=1, le=10_000)
    concurrency: int | None = Field(None, ge=1, le=32)
    batch_pause: float | None = Field(None, ge=0, le=600)
    auto_new_sources: Literal["off", "queue", "now"] | None = None


@router.put("/photo/settings")
async def put_photo_settings(body: PhotoSettingsIn):
    patch = body.model_dump(exclude_unset=True)
    if "api_url" in patch:
        try:
            patch["api_url"] = photo.normalize_url(patch["api_url"])
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
    s = await photo.save_settings(patch)
    return photo.public_settings(s)


@router.post("/photo/settings/test")
async def test_photo_service():
    """Health check plus a real /predict with a tiny built-in image (nothing of ours is sent)."""
    s = await photo.get_settings()
    try:
        return await photo.test_connection(s)
    except photo.ServiceError as e:
        raise HTTPException(400, str(e)) from e


# ---------- enqueueing ----------

class AnalyzeMode(BaseModel):
    mode: Literal["queue", "now"] = "queue"
    force: bool = False  # re-judge even if this photo already has a verdict


class AnalyzeIn(AnalyzeMode):
    peer_ids: list[int] = Field(..., min_length=1, max_length=10_000)


@router.post("/photo/analyze")
async def analyze_peers(body: AnalyzeIn, db=Depends(get_db)):
    """Queue the avatars of these peers (people, channels, chats — anything with a photo)."""
    if not (await photo.get_settings()).get("api_url"):
        raise HTTPException(400, "Сервис анализа фото не настроен — задайте адрес и токен в «Настройках»")
    stats = await photo.enqueue_peers(db, body.peer_ids, priority=5 if body.mode == "now" else 0, force=body.force)
    return stats | body.model_dump(exclude={"peer_ids"})


@router.post("/photo/analyze-source/{source_id}")
async def analyze_source(source_id: int, body: AnalyzeMode | None = None, db=Depends(get_db)):
    """Queue the avatars of everyone collected for this source and of the source itself."""
    body = body or AnalyzeMode()
    job_id = (await active_jobs(db, include_hidden=True)).get(source_id)
    stats = await photo.enqueue_for_job(db, job_ids=[job_id] if job_id else [], extra_ids=[source_id],
                                        priority=5 if body.mode == "now" else 0, force=body.force)
    return stats | body.model_dump()


# ---------- the queue itself ----------

@router.get("/photo/queue")
async def photo_queue(status: Literal["queued", "running", "done", "failed", "all"] = "all",
                      offset: int = 0, limit: int = 100, db=Depends(get_db)):
    """Queue rows with the peer cards, newest first — for the settings page."""
    q = select(PhotoAnalysis).order_by(PhotoAnalysis.created_at.desc())
    if status != "all":
        q = q.where(PhotoAnalysis.status == status)
    rows = (await db.execute(q.offset(offset).limit(min(limit, 500)))).scalars().all()
    found = await cards(db, [r.peer_id for r in rows])
    return [{"id": f"{r.task}:{r.photo_id}", **(photo.row_out(r) or {}), "peer": found.get(r.peer_id)} for r in rows]


@router.post("/photo/queue/retry-failed")
async def retry_failed(db=Depends(get_db)):
    rows = (await db.execute(select(PhotoAnalysis).where(PhotoAnalysis.status == "failed"))).scalars().all()
    for r in rows:
        r.status, r.error, r.result, r.finished_at = "queued", None, {}, None
    await db.commit()
    if rows:
        photo.worker.kick()
    return {"requeued": len(rows)}


@router.post("/photo/queue/clear")
async def clear_queue(db=Depends(get_db)):
    """Drop everything not processed yet (queued only — running and finished rows stay)."""
    res = await db.execute(delete(PhotoAnalysis).where(PhotoAnalysis.status == "queued"))
    await db.commit()
    return {"cleared": res.rowcount or 0}


@router.get("/photo/peers/{peer_id}")
async def peer_photo_task(peer_id: int, db=Depends(get_db)):
    """The current photo verdict of one peer (its profile page polls this)."""
    peer = await db.get(TgPeer, peer_id)
    if peer is None or not peer.photo_id:
        return {"task": "gender", "status": "no_avatar", "photo_id": None, "peer_id": peer_id}
    return (photo.row_out(await db.get(PhotoAnalysis, ("gender", peer.photo_id))) or {}) | {"peer_id": peer_id}
