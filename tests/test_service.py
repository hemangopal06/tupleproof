"""The HTTP API and the queue behind it."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text, update

from tupleproof.errors import InvalidInput
from tupleproof.gallery import EXAMPLES
from tupleproof.isolate import Task, WorkerPool
from tupleproof.service.app import create_app
from tupleproof.service.guard import RateLimit, Streams
from tupleproof.service.settings import Settings
from tupleproof.service.store import MAX_ATTEMPTS, Store, checks, driver_url, metadata, now

from .conftest import SHOP

BODY = {
    "schema": SHOP,
    "a": "SELECT COUNT(*) FROM orders",
    "b": "SELECT COUNT(amount) FROM orders",
    "seconds": 5,
    "max_rows": 2,
}


def settings(tmp_path: Path, **changes: object) -> Settings:
    base = {"database_url": f"sqlite:///{tmp_path / 'queue.sqlite3'}", "workers": 1, "requests_per_minute": 6_000}
    return Settings(_env_file=None, **{**base, **changes})  # type: ignore[arg-type]


@pytest.fixture(scope="module")
def client(tmp_path_factory: pytest.TempPathFactory) -> Iterator[TestClient]:
    with TestClient(create_app(settings(tmp_path_factory.mktemp("api")))) as c:
        yield c


@pytest.fixture
def idle(tmp_path: Path) -> Iterator[TestClient]:
    """An API-only node: it queues checks and never runs them."""
    with TestClient(create_app(settings(tmp_path, workers=0, max_queued=2))) as c:
        yield c


def finished(client: TestClient, id_: str) -> dict[str, object]:
    for _ in range(300):
        check = client.get(f"/api/v1/checks/{id_}").json()
        if check["status"] in ("done", "failed"):
            return check  # type: ignore[no-any-return]
        time.sleep(0.1)
    raise AssertionError("the check never finished")


# ------------------------------------------------------------------------- API


def test_a_check_from_submission_to_result(client: TestClient) -> None:
    sent = client.post("/api/v1/checks", json=BODY)
    assert sent.status_code == 202 and sent.headers["location"].endswith(sent.json()["id"])
    check = finished(client, sent.json()["id"])
    assert check["report"]["verdict"] == "different"  # type: ignore[index]
    again = client.post("/api/v1/checks", json=BODY)
    assert again.status_code == 200 and again.json()["report"] == check["report"]


def test_events_stream_progress_and_end_with_the_result(client: TestClient) -> None:
    body = {**BODY, "b": "SELECT COUNT(id) FROM orders"}
    id_ = client.post("/api/v1/checks", json=body).json()["id"]
    with client.stream("GET", f"/api/v1/checks/{id_}/events") as r:
        assert r.headers["content-type"].startswith("text/event-stream")
        events = [e for e in "".join(r.iter_text()).split("\n\n") if e]
    assert events[-1].startswith("event: result")
    assert json.loads(events[-1].split("data: ", 1)[1])["report"]["verdict"] == "proven"


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"a": "SELEC 1"}, "first query could not be parsed"),
        ({"b": "DROP TABLE orders"}, "must be a SELECT"),
        ({"b": "SELECT pg_sleep(9)"}, "not allowed"),
        ({"schema": "nonsense"}, "no CREATE TABLE"),
        ({"schema": "-" * 100_001}, "at most 100,000 characters. Leave out the tables that the queries do not read."),
        ({"dialect": "oracle"}, "dialect"),
        ({"max_rows": 99}, "max_rows"),
        ({"surprise": 1}, "surprise"),
        ({"a": ""}, "a:"),
    ],
)
def test_bad_requests_say_what_is_wrong(client: TestClient, change: dict[str, object], says: str) -> None:
    r = client.post("/api/v1/checks", json={**BODY, **change})
    assert r.status_code == 422 and says in r.json()["detail"]
    assert r.headers["content-type"] == "application/problem+json"


def test_unknown_and_malformed_ids(client: TestClient) -> None:
    assert client.get("/api/v1/checks/00000000-0000-0000-0000-000000000000").status_code == 404
    assert client.get("/api/v1/checks/nope").status_code == 422


def test_large_and_unsized_bodies_are_refused(client: TestClient) -> None:
    assert client.post("/api/v1/checks", json={**BODY, "schema": "x" * 300_000}).status_code == 413

    def chunks() -> Iterator[bytes]:
        yield b"{}"

    assert client.post("/api/v1/checks", content=chunks()).status_code in (411, 413)


def test_security_headers_and_operations_endpoints(client: TestClient) -> None:
    r = client.get("/healthz")
    assert r.json()["status"] == "ok" and r.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"] and r.headers["x-request-id"]
    assert client.get("/readyz").json() == {"ready": True, "problems": []}
    assert "tupleproof_checks_total" in client.get("/metrics").text
    assert {d["name"] for d in client.get("/api/v1/dialects").json()} >= {"postgres", "mysql"}
    assert len(client.get("/api/v1/examples").json()) == len(EXAMPLES)


def test_queue_limit(idle: TestClient) -> None:
    codes = [idle.post("/api/v1/checks", json={**BODY, "a": f"SELECT {n} FROM orders"}).status_code for n in range(3)]
    assert codes == [202, 202, 503]


def test_waiting_duplicates_share_one_job(idle: TestClient) -> None:
    ids = {idle.post("/api/v1/checks", json=BODY).json()["id"] for _ in range(3)}
    assert len(ids) == 1


def test_api_keys(tmp_path: Path) -> None:
    hashes = hashlib.sha256(b"secret").hexdigest()
    with TestClient(create_app(settings(tmp_path, workers=0, api_key_hashes=hashes))) as c:
        assert c.post("/api/v1/checks", json=BODY).status_code == 401
        assert c.post("/api/v1/checks", json=BODY, headers={"X-API-Key": "wrong"}).status_code == 401
        sent = c.post("/api/v1/checks", json=BODY, headers={"Authorization": "Bearer secret"})
        assert sent.status_code == 202
        assert c.get(sent.headers["location"]).status_code == 401
        assert c.get(sent.headers["location"], headers={"X-API-Key": "secret"}).status_code == 200


def test_one_key_cannot_read_what_another_asked(tmp_path: Path) -> None:
    hashes = ",".join(hashlib.sha256(k).hexdigest() for k in (b"alice", b"bob"))
    alice, bob = {"X-API-Key": "alice"}, {"X-API-Key": "bob"}
    with TestClient(create_app(settings(tmp_path, workers=0, api_key_hashes=hashes))) as c:
        hers = c.post("/api/v1/checks", json=BODY, headers=alice).headers["location"]
        assert c.get(hers, headers=alice).status_code == 200
        assert c.get(hers, headers=bob).status_code == 404
        assert c.get(f"{hers}/events", headers=bob).status_code == 404
        # The same question from someone else is a check of their own, not a pointer to hers.
        his = c.post("/api/v1/checks", json=BODY, headers=bob).headers["location"]
        assert his != hers and c.get(his, headers=bob).status_code == 200


def test_the_callers_address_comes_only_from_the_header_the_proxy_sets(tmp_path: Path) -> None:
    def codes(app_settings: Settings, header: str) -> list[int]:
        with TestClient(create_app(app_settings)) as c:
            tries = [{header: f"10.0.0.{n}"} for n in range(5)]
            return [c.post("/api/v1/checks", json=BODY, headers=h).status_code for h in tries]

    direct = settings(tmp_path, workers=0, requests_per_minute=6)
    assert codes(direct, "X-Forwarded-For")[-1] == 429  # a forged address changes nothing
    behind = settings(tmp_path, workers=0, requests_per_minute=6, client_ip_header="X-Real-IP")
    assert codes(behind, "X-Forwarded-For")[-1] == 429
    assert 429 not in codes(behind, "X-Real-IP")


def test_streams_are_counted_and_given_back() -> None:
    streams = Streams(per_client=2)
    assert streams.enter("a") and streams.enter("a") and not streams.enter("a") and streams.enter("b")
    streams.leave("a")
    assert streams.enter("a")


def test_a_text_that_takes_too_long_to_read_is_stopped() -> None:
    """Reading happens in a process of its own, so that one large text cannot hold up everyone else."""
    task = Task("CREATE TABLE t (x INT)", "SELECT 1", "SELECT 1")
    with WorkerPool(1) as pool:
        with pytest.raises(InvalidInput, match="takes too long to read"):
            pool.validate(task, seconds=0)
        assert pool.killed == 1
        pool.validate(task, seconds=1)  # which the new process would spend on starting, if that counted


def test_rate_limit_over_http(tmp_path: Path) -> None:
    with TestClient(create_app(settings(tmp_path, workers=0, requests_per_minute=6))) as c:
        answers = [c.post("/api/v1/checks", json=BODY) for _ in range(4)]
    assert [r.status_code for r in answers[-2:]] == [429, 429]
    assert int(answers[-1].headers["retry-after"]) >= 1


def test_rate_limit_refills_and_keeps_clients_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    limit = RateLimit(per_minute=6)
    assert [limit.take("a") for _ in range(2)] == [0.0, 0.0] and limit.take("a") > 0
    assert limit.take("b") == 0.0
    clock[0] += 10
    assert limit.take("a") == 0.0


def test_the_web_page_is_served_and_nothing_above_it(tmp_path: Path) -> None:
    web = tmp_path / "web"
    (web / "assets").mkdir(parents=True)
    (web / "index.html").write_text("<h1>page</h1>")
    (tmp_path / "secret.txt").write_text("secret")
    with TestClient(create_app(settings(tmp_path, workers=0, web_dir=web))) as c:
        for path in ("/", "/how", "/../secret.txt", "/..%2fsecret.txt", "/%2e%2e/secret.txt"):
            assert "secret" not in c.get(path).text
        assert c.get("/").text == "<h1>page</h1>"
        assert c.get("/api/nothing").status_code == 404


# ------------------------------------------------------------------ deployment

ROOT = Path(__file__).parent.parent


def migrations(url: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.cmd_opts = argparse.Namespace(x=[f"url={url}"])
    return config


def test_migrations_build_the_tables_the_code_expects(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'migrated.sqlite3'}"
    command.upgrade(migrations(url), "head")
    with create_engine(url).connect() as c:
        assert compare_metadata(MigrationContext.configure(c), metadata) == []
    command.downgrade(migrations(url), "base")
    assert "checks" not in inspect(create_engine(url)).get_table_names()


def test_provider_urls_get_a_driver() -> None:
    assert driver_url("postgres://u:p@h/db") == driver_url("postgresql://u:p@h/db") == "postgresql+psycopg://u:p@h/db"
    assert driver_url("postgresql+psycopg://h/db") == "postgresql+psycopg://h/db"
    assert driver_url("sqlite:///x.sqlite3") == "sqlite:///x.sqlite3"


# ----------------------------------------------------------------------- queue


@pytest.fixture(params=["sqlite", "postgres"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Store]:
    if request.param == "sqlite":
        s = Store(f"sqlite:///{tmp_path / 'q.sqlite3'}")
        s.create_tables()
        yield s
        s.engine.dispose()
        return
    url = os.environ.get("TUPLEPROOF_TEST_POSTGRES")
    if not url:
        pytest.skip("TUPLEPROOF_TEST_POSTGRES is not set")
    space = f"queue_{uuid.uuid4().hex[:8]}"  # tests run side by side
    admin = create_engine(driver_url(url), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f"CREATE SCHEMA {space}"))
    s = Store(f"{url}{'&' if '?' in url else '?'}options=-csearch_path%3D{space}")
    s.create_tables()
    yield s
    s.engine.dispose()
    with admin.connect() as c:
        c.execute(text(f"DROP SCHEMA {space} CASCADE"))
    admin.dispose()


def test_many_workers_never_take_the_same_job(store: Store) -> None:
    ids = {store.submit({"n": n}, "c")[0] for n in range(40)}
    taken: list[str] = []
    lock = threading.Lock()

    def work() -> None:
        while (job := store.claim(60)) is not None:
            with lock:
                taken.append(job.id)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(taken) == sorted(ids)


def test_jobs_come_out_in_order_and_results_go_in(store: Store) -> None:
    first, second = (store.submit({"n": n}, "c")[0] for n in range(2))
    job = store.claim(60)
    assert job is not None and job.id == first and store.waiting() == 1
    store.note(first, {"stage": "prove"})
    store.finish(first, {"verdict": "proven"})
    row = store.get(first)
    assert row is not None and row["status"] == "done" and row["report"] == {"verdict": "proven"}
    assert store.submit({"n": 0}, "c") == (first, True)
    store.fail(second, "broken")
    assert store.submit({"n": 1}, "c")[0] != second, "a failed check must be tried again when asked again"


def test_a_dead_workers_job_is_picked_up_and_finally_given_up_on(store: Store) -> None:
    id_, _ = store.submit({"n": 1}, "c")
    for attempt in range(1, MAX_ATTEMPTS + 1):
        job = store.claim(lease_seconds=0)
        assert job is not None and job.attempts == attempt
        time.sleep(0.01)
    assert store.claim(0) is None
    row = store.get(id_)
    assert row is not None and row["status"] == "failed" and "given up" in row["error"]


def test_a_live_lease_is_respected(store: Store) -> None:
    store.submit({"n": 1}, "c")
    assert store.claim(60) is not None
    assert store.claim(60) is None


def test_the_same_question_at_the_same_moment_is_one_job(store: Store) -> None:
    gate = threading.Barrier(8)
    ids: list[str] = []

    def ask() -> None:
        gate.wait()
        ids.append(store.submit({"a": "same"}, "someone")[0])

    threads = [threading.Thread(target=ask) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(ids) == 8 and len(set(ids)) == 1


def test_old_results_are_deleted_and_waiting_jobs_are_not(store: Store) -> None:
    import datetime as dt

    done, waiting = (store.submit({"n": n}, "c")[0] for n in range(2))
    store.finish(done, {})
    with store.engine.begin() as c:
        if store.sqlite:
            c.execute(text("BEGIN"))
        c.execute(update(checks).values(created_at=now() - dt.timedelta(days=99)))
        if store.sqlite:
            c.execute(text("COMMIT"))
    assert store.purge(30) == 1
    assert store.get(done) is None and store.get(waiting) is not None
