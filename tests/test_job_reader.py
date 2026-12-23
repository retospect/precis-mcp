"""Portal worker and job projections on the same clone as the queue writer."""

from datetime import timedelta

import pytest
from mcp_dispatch_pg import Holder
from psycopg.types.json import Jsonb

from precis import jobrun
from precis.content import bind, gate
from precis.content.job_reader import attempts, read_jobs, read_workers
from precis.content.reader import open_reader
from precis.testing import jobrun as fixtures
from precis.testing.content import ACTOR
from precis.users import hash_password
from precis.workers.fleet import snapshot

pytestmark = pytest.mark.db
job_store_connection = fixtures.job_store_connection


@pytest.fixture
def login(store, monkeypatch):
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,alert")
    store.create_web_user(login="reader", abbrev="rdr", password=hash_password("test"))
    monkeypatch.setattr("precis.content._configured_embedder", lambda _: None)
    return "reader"


def test_services_keep_stale_rows_and_withdraw_offers(
    store, login, job_store_connection
):
    conn = job_store_connection
    for host in (
        "maple",
        "ash",
        "elm",
        "oak",
        "pine",
        "birch",
        "fir",
        "test-client",
        "retired",
    ):
        meta: dict[str, object] = {
            "worker_assignment": ["llm_task"],
            "llm_task_model": "tiny",
            "worker_version": "1",
        }
        if host == "test-client":
            meta = {}
        if host == "retired":
            meta["retired"] = True
        if host == "birch":
            meta["worker_assignment"] = []
        conn.execute(
            "INSERT INTO host_heartbeat(host, meta) VALUES (%s,%s)", (host, Jsonb(meta))
        )
        cap = int(host != "pine")
        conn.execute(
            "INSERT INTO resource_slots(host,resource,capacity,free) VALUES (%s,'llm_task',%s,%s)",
            (host, cap, cap if host != "ash" else 0),
        )
    conn.execute(
        "UPDATE host_heartbeat SET ts=now()-interval '11 minutes' WHERE host='elm'"
    )
    conn.execute("""INSERT INTO service_config(host,service,prio) VALUES
        ('*','llm_task',0),('maple','llm_task',5),('ash','llm_task',1),('pine','llm_task',1),('fir','llm_task',1)""")
    conn.execute(
        "INSERT INTO service_config(host,service,prio,expires_at) VALUES('fir','reserve',1,now()+interval '1 hour')"
    )
    conn.commit()
    workers = read_workers(store, login)
    assert {w.host: w.status for w in workers} == {
        "maple": "Ready",
        "ash": "Busy",
        "elm": "Stale",
        "oak": "Paused",
        "birch": "Heartbeat only",
        "pine": "Model unavailable",
        "fir": "Paused",
    }
    assert sorted(w.host for w in workers if w.offered) == ["ash", "maple"]
    assert snapshot(conn)[0].free == 0
    with gate.credential(lambda k, n: True), pytest.raises(LookupError):
        read_workers(store, login)
    assert store.set_web_user_disabled(login, disabled=True)
    with pytest.raises(LookupError):
        read_workers(store, login)


def test_job_and_todo_separate_checks_and_result(
    store, login, job_store_connection, monkeypatch
):
    conn = job_store_connection
    parent = bind(conn, actor=ACTOR).put("todo", title="Small task", text="Work").id
    number, _ = jobrun.put(
        conn,
        "llm_task",
        "job_inproc",
        ACTOR,
        thing=True,
        parent=parent,
        params={"prompt": "private prompt"},
    )
    jobrun.put(conn, "llm_task", "job_inproc", ACTOR, parent=parent)
    conn.commit()
    handle = f"jo{number}"
    todo = f"td{parent}"
    [job] = read_jobs(store, login, state="active", todo=todo)
    assert job.handle == handle and job.todo == todo and job.title == "Small task"
    assert "private prompt" not in repr(job)
    holder = Holder("maple", "worker", "one")
    assert jobrun.take(conn, number, holder, timedelta(minutes=2))
    jobrun.result(
        conn, number, holder, "job_result", ACTOR, title="Model answer", text="62"
    )
    assert jobrun.finish(conn, number, holder, "succeeded")
    conn.commit()
    [job] = read_jobs(store, login, state="succeeded")
    assert job.answer == "" and job.host == "maple"
    assert read_jobs(store, login, handle=handle, state="active")[0].answer == "62"
    assert not read_jobs(store, login, state="failed")
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    assert not read_jobs(store, login, handle=handle)[0].todo
    for args in ({"todo": todo}, {"handle": "jo0"}, {"handle": "jo1"}, {"todo": "../"}):
        with pytest.raises(LookupError):
            read_jobs(store, login, **args)
    with gate.credential(lambda k, n: False), pytest.raises(LookupError):
        read_jobs(store, login)
    with pytest.raises(LookupError):
        read_jobs(store, "someoneelse")


def test_focused_attempts_bind_answers_to_claims_and_mask_text(
    store, login, job_store_connection, monkeypatch
):
    from precis.content import job_reader

    batch = job_reader.body
    requested: list[list[int]] = []

    def pieces(*args, **kwargs):
        requested.append(kwargs["roots"])
        return batch(*args, **kwargs)

    monkeypatch.setattr(job_reader, "body", pieces)
    conn = job_store_connection
    content = bind(conn, actor=ACTOR)
    parent = content.put("todo", title="Review", text="Work").id
    second = content.put("todo", title="Another", text="Work").id
    token = "gh" + "p_" + "aB3dE5fG7hJ9kL1mN3pQ" + "5rS7tU9vW1xY3zA5"
    prompt = f"Read {token}\n" + "question " * 500 + "end of prompt"
    first, _ = jobrun.put(
        conn,
        "llm_task",
        "job_inproc",
        ACTOR,
        thing=True,
        parent=parent,
        params={"prompt": prompt, "unrelated": "never return params"},
    )
    holder = Holder("maple", "local-model", "one")
    current = first
    for model in ("tiny", "small"):
        assert jobrun.take(conn, current, holder, timedelta(minutes=2))
        assert jobrun.result(
            conn,
            current,
            holder,
            "job_result",
            ACTOR,
            title="Model answer",
            text=f"{model} {token}\n" + "answer " * 800 + "final line",
            data={"model": model, "host": "maple"},
        )
        assert jobrun.finish(conn, current, holder, "succeeded")
        current = jobrun.retry(conn, current, ACTOR)
    assert jobrun.take(conn, current, holder, timedelta(minutes=2))
    assert jobrun.finish(conn, current, holder, "failed", error="hidden failure")
    jobrun.put(
        conn,
        "llm_task",
        "job_inproc",
        ACTOR,
        thing=True,
        parent=second,
        params={"prompt": "another task"},
    )
    conn.commit()
    with open_reader(store, login) as (reader, snapshot_conn):
        assert attempts(reader, snapshot_conn, [], detail=True) == []
        for parents, detail in (([parent], False), ([parent, second], True)):
            listing = attempts(reader, snapshot_conn, parents, detail=detail)
            assert listing and all(
                not (a.prompt or a.answer or a.model) for _, a in listing
            )
        assert not requested
        history = attempts(reader, snapshot_conn, [parent], detail=True)
        assert requested == [[first]]
    assert all(pid == parent for pid, _ in history)
    failed, retry, original = [entry for _, entry in history]
    assert original.job == f"jo{first}" and failed.job == f"jo{current}"
    assert failed.actor == "maple/local-model" and "failed" in failed.action
    assert "attempt 2" in retry.action and "llm_task" in retry.action
    assert not failed.answer and not failed.model
    for entry in (original, retry, failed):
        assert entry.prompt.endswith("end of prompt") and "<redacted:" in entry.prompt
    for entry, model in ((original, "tiny"), (retry, "small")):
        assert entry.model == model and entry.answer.startswith(model + " <redacted:")
        assert entry.answer.endswith("final line")
    for hidden in (token, "never return params", "hidden failure", "another task"):
        assert hidden not in repr(history)
    assert read_jobs(store, login, handle=original.job)[0].answer == original.answer
    assert not read_jobs(store, login, handle=failed.job)[0].answer
    assert "end of prompt" not in repr(read_jobs(store, login))


def test_attempts_withhold_other_jobs_and_ambiguous_or_private_answers(
    store, login, job_store_connection
):
    conn = job_store_connection
    content = bind(conn, actor=ACTOR)
    parent = content.put("todo", text="Issue", tags=["gripe"]).id

    def enqueue(kind="llm_task", *, thing=True):
        return jobrun.put(
            conn,
            kind,
            "job_inproc",
            ACTOR,
            thing=thing,
            parent=parent,
            params={"prompt": "submitted", "opaque": "private"},
            target_host="maple",
        )[0]

    queued = enqueue("compute")
    enqueue(thing=False)
    content.retire(enqueue())
    foreign = content.put("job", text="private", owner="user:other")
    fixtures.seed_run_fields(conn, enqueue(thing=False), record=foreign.id)
    holder = Holder("maple", "local-model", "one")
    for owner in ("user:other", None):
        number = enqueue()
        assert jobrun.take(conn, number, holder, timedelta(minutes=2))
        for _ in range(1 if owner else 2):
            content.put(
                "job_result",
                under=number,
                owner=owner,
                title="Model answer",
                text="private answer",
                data={"model": "private model"},
            )
        assert jobrun.finish(conn, number, holder, "succeeded")
    conn.commit()
    with open_reader(store, login) as (reader, snapshot_conn):
        history = attempts(reader, snapshot_conn, [parent], detail=True)
        with gate.credential(lambda k, n: True):
            assert attempts(reader, snapshot_conn, [parent], detail=True) == []
    assert len(history) == 3 and "private" not in repr(history)
    [other] = [a for _, a in history if a.job == f"jo{queued}"]
    assert other.actor == ACTOR and not other.prompt and "queued" in other.action
    assert all(not a.answer and not a.model for _, a in history)
