"""Photo analysis: settings (with the encrypted token), the queue, the worker and gender filters."""

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient, MockTransport
from sqlalchemy import delete, select

from app import photo
from app.main import app
from app.models import Job, JobParticipant, PhotoAnalysis, Setting, TgPeer
from app.telegram.peers import avatar_path
from tests.test_insights import db  # noqa: F401  (seeded demo base)

SERVICE_URL = "http://fake-photo:8000"
TOKEN = "sekret-token"


def fake_service(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/health":
        return httpx.Response(200, json={"status": "ok"})
    if request.headers.get("x-api-token") != TOKEN:
        return httpx.Response(401, json={"detail": "bad token"})
    body = request.read()
    if b"broken" in body:
        return httpx.Response(422, json={"detail": "not an image"})
    if b"girl" in body:
        return httpx.Response(200, json={"result": "girl", "label_ru": "девушка", "confidence": 0.9,
                                         "faces_detected": 2, "faces": [{"result": "girl", "confidence": 0.9}]})
    return httpx.Response(200, json={"result": "man", "label_ru": "мужчина", "confidence": 0.8,
                                     "faces_detected": 1, "faces": []})


@pytest.fixture(autouse=True)
def mock_service(monkeypatch):
    """Every photo httpx client in this module talks to the in-memory fake service."""
    real = photo.make_client
    monkeypatch.setattr(photo, "make_client",
                        lambda: AsyncClient(transport=MockTransport(fake_service), timeout=10))
    yield
    real  # keep the reference alive for the loop


@pytest_asyncio.fixture(autouse=True)
async def clean(db):  # noqa: F811
    for model in (PhotoAnalysis, Job, TgPeer, JobParticipant):
        await db.execute(delete(model))
    await db.execute(delete(Setting).where(Setting.key == photo.KEY))
    await db.commit()
    photo.worker.state["last_error"] = None
    yield
    for model in (PhotoAnalysis, Job, TgPeer, JobParticipant):
        await db.execute(delete(model))
    await db.commit()
    for f in avatar_path(1001).parent.glob("*.jpg"):
        f.unlink()


async def seed_person(db, peer_id: int, photo_id: int | None, *, content: bytes = b"girl") -> None:
    if await db.get(Job, 1) is None:
        db.add(Job(id=1, tool="comment-collector", status="done", source_id=-1007771, input={"channel": "t.me/x"}))
        await db.commit()
    db.add(TgPeer(id=peer_id, kind="user", first_name=f"p{peer_id}", photo_id=photo_id))
    if photo_id:
        avatar_path(photo_id).write_bytes(content)
    db.add(JobParticipant(job_id=1, peer_id=peer_id, comments=1))
    await db.commit()


async def configure(api_url: str = SERVICE_URL, token: str | None = TOKEN) -> None:
    await photo.save_settings({"api_url": api_url} | ({"api_token": token} if token else {}))


async def login(client: AsyncClient) -> None:
    assert (await client.post("/api/auth/login", json={"password": "admin"})).status_code == 200


@pytest.mark.asyncio
async def test_settings_roundtrip_and_secrets(db):  # noqa: F811
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        await login(c)
        assert (await c.get("/api/photo/settings")).json()["api_token_set"] is False
        r = await c.put("/api/photo/settings", json={"api_url": " http://x.example:8000/ ", "api_token": TOKEN,
                                                     "batch_size": 7, "auto_new_sources": "queue"})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["api_url"] == "http://x.example:8000" and data["api_token_set"] and data["batch_size"] == 7
        assert "api_token" not in data
        # the stored token is encrypted and never echoed back
        s = await photo.get_settings()
        assert photo.decrypt(s["api_token_enc"]) == TOKEN
        bad = await c.put("/api/photo/settings", json={"api_url": "ftp://nope"})
        assert bad.status_code == 422
        # re-saving without the token field keeps it; an empty string clears it
        await c.put("/api/photo/settings", json={"batch_size": 9})
        assert (await photo.get_settings())["api_token_enc"]
        await c.put("/api/photo/settings", json={"api_token": ""})
        assert (await photo.get_settings())["api_token_enc"] is None


@pytest.mark.asyncio
async def test_enqueue_counters_and_dedupe(db):  # noqa: F811
    await configure()
    for pid, ph, body in ((777001, 1001, b"girl"), (777002, 1002, b"man"), (777003, None, b"x")):
        await seed_person(db, pid, ph, content=body)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        await login(c)
        # not configured → 400
        await photo.save_settings({"api_url": None})
        r = await c.post("/api/photo/analyze", json={"peer_ids": [777001]})
        assert r.status_code == 400
        await configure()
        r = await c.post("/api/photo/analyze", json={"peer_ids": [777001, 777002, 777003, 777004]})
        assert r.status_code == 200, r.text
        assert r.json() == {"queued": 2, "pending": 0, "done": 0, "no_avatar": 2, "total": 4,
                            "mode": "queue", "force": False}
        # a second call: still queued → pending, nothing re-queued
        r = (await c.post("/api/photo/analyze", json={"peer_ids": [777001, 777002]})).json()
        assert (r["queued"], r["pending"]) == (0, 2)
        n = await photo.worker.process_batch()
        assert n == 2
        # done now → "done"; force re-queues
        r = (await c.post("/api/photo/analyze", json={"peer_ids": [777001]})).json()
        assert (r["queued"], r["done"]) == (0, 1)
        r = (await c.post("/api/photo/analyze", json={"peer_ids": [777001], "force": True})).json()
        assert r["queued"] == 1
        n = await photo.worker.process_batch()
        assert n == 1
        # errors are retryable from the settings card
        failed = (await c.get("/api/photo/queue", params={"status": "failed"})).json()
        assert failed == []


@pytest.mark.asyncio
async def test_worker_verdicts_and_gender_filters(db):  # noqa: F811
    await configure()
    await seed_person(db, 777001, 1001, content=b"girl")
    await seed_person(db, 777002, 1002, content=b"man")
    await seed_person(db, 777003, 1003, content=b"broken")
    stats = await photo.enqueue_peers(db, [777001, 777002, 777003])
    assert stats["queued"] == 3
    assert await photo.worker.process_batch() == 3
    rows = (await db.execute(select(PhotoAnalysis))).scalars().all()
    by_photo = {r.photo_id: r for r in rows}
    assert by_photo[1001].status == "done" and by_photo[1001].result["result"] == "girl"
    assert by_photo[1002].result["result"] == "man"
    assert by_photo[1003].status == "failed" and "422" in by_photo[1003].error

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        await login(c)
        users = (await c.get("/api/users", params={"min_sources": 1, "limit": 100})).json()["items"]
        gender = {u["peer_id"]: u["gender"] for u in users if u["peer_id"] in (777001, 777002, 777003)}
        assert gender[777001] == {"status": "done", "result": "girl", "confidence": 0.9}
        assert gender[777002]["result"] == "man"
        assert gender[777003]["status"] == "failed"
        for value, expected in (("girl", {777001}), ("man", {777002}), ("unknown", {777003})):
            found = (await c.get("/api/users", params={"gender": value, "limit": 100})).json()["items"]
            assert {u["peer_id"] for u in found} == expected
        # the verdict reaches the profile and the export
        prof = (await c.get("/api/users/777001")).json()["photo_analysis"]
        assert prof["result"] == "girl" and prof["faces_detected"] == 2
        csv = (await c.get("/api/users", params={"format": "csv", "gender": "girl"})).text
        assert "девушка" in csv.splitlines()[0].split(",")[0] or "Пол (по фото)" in csv.splitlines()[0]
        assert any("девушка" in line for line in csv.splitlines()[1:])
        # retry-failed requeues the broken one
        r = (await c.post("/api/photo/queue/retry-failed")).json()
        assert r["requeued"] == 1
        assert (await c.post("/api/photo/queue/clear")).json()["cleared"] == 1
        assert (await photo.queue_stats())["queued"] == 0


@pytest.mark.asyncio
async def test_unreachable_service_keeps_queue(db, monkeypatch):  # noqa: F811
    """The service being down is transient: rows stay queued, the worker state shows why."""

    def dead_service(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setattr(photo, "make_client",
                        lambda: AsyncClient(transport=MockTransport(dead_service), timeout=5))
    await configure()
    await seed_person(db, 777001, 1001)
    await seed_person(db, 777002, 1002)
    await photo.enqueue_peers(db, [777001, 777002])
    with pytest.raises(photo.ServiceError) as e:
        await photo.worker.process_batch()
    assert e.value.retryable
    rows = (await db.execute(select(PhotoAnalysis))).scalars().all()
    assert all(r.status == "queued" for r in rows)  # nothing failed, just waiting for the service
    assert "недоступен" in photo.worker.state["last_error"]


@pytest.mark.asyncio
async def test_after_collection_respects_mode(db):  # noqa: F811
    await seed_person(db, 777001, 1001)
    await seed_person(db, 777002, 1002)
    # global default off, per-run option wins
    assert await photo.after_collection(tool_mode=None, data_job_id=1, source_id=-1007771) is None
    stats = await photo.after_collection(tool_mode="queue", data_job_id=1, source_id=-1007771)
    assert stats["queued"] == 2  # both participants
    for row in (await db.execute(select(PhotoAnalysis))).scalars():
        assert row.priority == 0
    await db.execute(delete(PhotoAnalysis))
    await db.commit()
    # global default queue, "now" raises the priority; download_avatars=False disables it
    await photo.save_settings({"auto_new_sources": "queue"})
    stats = await photo.after_collection(tool_mode=None, data_job_id=1, source_id=-1007771)
    assert stats["queued"] == 2
    await db.execute(delete(PhotoAnalysis))
    await db.commit()
    stats = await photo.after_collection(tool_mode="now", data_job_id=1, source_id=-1007771)
    assert stats["queued"] == 2
    assert all(r.priority == 5 for r in (await db.execute(select(PhotoAnalysis))).scalars())
    await db.execute(delete(PhotoAnalysis))
    await db.commit()
    assert await photo.after_collection(tool_mode=None, data_job_id=1, source_id=-1007771,
                                        download_avatars=False) is None


@pytest.mark.asyncio
async def test_connection_test_endpoint(db):  # noqa: F811
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        await login(c)
        r = await c.post("/api/photo/settings/test")
        assert r.status_code == 400  # nothing configured yet
        await configure()
        r = await c.post("/api/photo/settings/test")
        assert r.status_code == 200 and r.json()["health"] == "ok"
        assert r.json()["sample"]["result"] == "man"  # the built-in 1x1 png has no face
        await configure(token="wrong")
        r = await c.post("/api/photo/settings/test")
        assert r.status_code == 400 and "токен" in r.json()["detail"]
