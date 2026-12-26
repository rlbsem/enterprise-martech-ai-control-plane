"""Exercise the actual worker, PostgreSQL permits and independent HTTP receiver."""

from concurrent.futures import ThreadPoolExecutor
import os
import time

import pytest


from conftest import job, plan, effects
from test_capacity import configure, proposal
from controlplane import capacity, db, service, worker
from controlplane.policy import digest


def next_window():
    with db.connect() as c:
        now = float(c.execute("SELECT extract(epoch FROM clock_timestamp()) AS t").fetchone()["t"])
    time.sleep(1.04 - now % 1)


@pytest.mark.parametrize("fault", ["timeout_before", "timeout_after"])
def test_minimum_rate(evidence, fault):
    configure(limit=2, concurrency=1)
    key = service.propose("agent", proposal())["id"]
    plan(key, [fault])
    assert worker.once()
    initial = job(key)
    assert (
        initial["uncertain"]
        and initial["status"] == "retry"
        and effects(key) == int(fault == "timeout_after")
    )
    with db.connect() as c:
        wait = c.execute(
            """SELECT extract(epoch FROM greatest(available_at,next_probe)-clock_timestamp()) AS t
            FROM cp.jobs CROSS JOIN cp.capacity_state WHERE id=%s""",
            (key,),
        ).fetchone()["t"]
    time.sleep(max(0, float(wait)))
    for _ in range(4):
        next_window()
        assert worker.once()
        if job(key)["status"] == "succeeded":
            break
    with db.connect() as c:
        calls = c.execute("SELECT window_id,kind FROM cp.capacity_requests ORDER BY issued_at").fetchall()
    final = job(key)
    summary = dict(
        calls=calls,
        status=final["status"],
        attempts=final["attempts"],
        uncertain=final["uncertain"],
        effects=effects(key),
        reason=final["reason"],
    )
    evidence(fault.replace("_", "-"), summary)
    assert final["status"] == "succeeded" and effects(key) == 1, summary

    assert not final["uncertain"] and final["attempts"] == 2
    if fault == "timeout_after":
        assert [c["kind"] for c in calls] == ["dispatch", "receipt"]
        assert final["reason"] == "reconciled_committed_effect"
    else:
        assert [c["kind"] for c in calls] == ["dispatch", "receipt", "dispatch"]
        assert final["reason"] == "remote_committed"


def interrupted(count):
    # Stop at the real commit-before-send boundary, then release the leases for retry.
    keys = [service.propose("agent", proposal())["id"] for _ in range(count)]
    claimed = [worker.claim() for _ in keys]
    for row in claimed:
        mutation, reason = worker.prepare(row)
        assert mutation and not reason
        assert worker.finish(row, "retry", "interrupted_before_send", delay=0)
    assert all(job(key)["uncertain"] and effects(key) == 0 for key in keys)
    return keys


@pytest.mark.parametrize("rate", [2, 3, 5, 10])
def test_competing_recovery(rate, evidence):
    count = 5
    configure(limit=rate, concurrency=count, backlog=count)
    keys = interrupted(count)
    progress = []
    with ThreadPoolExecutor(max_workers=count) as workers:
        for _ in range(count):
            next_window()
            list(workers.map(lambda _: worker.once(), keys))
            done = sum(job(key)["status"] == "succeeded" for key in keys)
            assert done > (progress[-1] if progress else 0), progress
            progress.append(done)
            if done == count:
                break
    with db.connect() as c:
        windows = c.execute("""SELECT window_id, count(*) AS permits,
            count(*) FILTER (WHERE kind='dispatch') AS posts,
            count(*) FILTER (WHERE kind='receipt') AS lookups, count(f.token) AS completed
            FROM cp.capacity_requests r LEFT JOIN cp.capacity_completions f USING(token)
            GROUP BY window_id ORDER BY window_id""").fetchall()
        assert not c.execute("SELECT 1 FROM cp.request_permits").fetchone()
    assert all(w["completed"] == w["permits"] <= rate and w["posts"] < rate for w in windows)
    assert sum(w["posts"] for w in windows) == count
    assert sum(w["lookups"] for w in windows) >= count
    with db.connect(os.environ["REMOTE_DSN"]) as c:
        receipts = {str(r["key"]): r for r in c.execute("SELECT * FROM remote.effects")}
    assert set(receipts) == set(keys)
    for key in keys:
        final = job(key)
        assert final["status"] == "succeeded" and not final["uncertain"]
        assert final["attempts"] == 2
        assert receipts[key]["hash"] == digest(final["mutation"]) == final["remote_result"]["hash"]
        assert str(receipts[key]["receipt"]) == final["remote_result"]["receipt"]
    evidence(
        f"competing-{rate}",
        dict(rate=rate, jobs=count, completed_by_round=progress, windows=windows, effects=len(receipts)),
    )


def test_authority_changes_during_lookup(monkeypatch):
    configure(limit=2, concurrency=1)
    (key,) = interrupted(1)
    get = capacity.Client.get

    def revoke_after_lookup(client, *args, **kwargs):
        response = get(client, *args, **kwargs)
        assert response.status_code == 404
        with db.connect(os.environ["TEST_ADMIN_DSN"]) as c:
            c.execute("UPDATE cp.customers SET revision=revision+1")
        return response

    monkeypatch.setattr(capacity.Client, "get", revoke_after_lookup)
    assert worker.once()
    assert job(key)["status"] == "blocked" and effects(key) == 0
    with db.connect() as c:
        assert not c.execute("SELECT 1 FROM cp.request_permits").fetchone()
        assert not c.execute("SELECT 1 FROM cp.capacity_requests WHERE kind='dispatch'").fetchone()
