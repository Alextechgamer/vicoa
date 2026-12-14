"""Steer delivery regressions from the 2026-12-12 code review (R060)."""

from __future__ import annotations

from pathlib import Path

from shared.control_plane.store import ControlPlane


def _plane(tmp_path: Path, *, max_workers: int = 2) -> ControlPlane:
    cp = ControlPlane(tmp_path / "plane.db")
    cp.create_account(
        account_id="vicoa-agy-1",
        provider="antigravity",
        runtime_home=str(tmp_path / "home-1"),
        max_workers=max_workers,
    )
    return cp


def test_failed_send_returns_message_to_the_head_of_the_queue(tmp_path: Path) -> None:  # R060
    cp = _plane(tmp_path)
    job = cp.create_job(project=str(tmp_path), goal="messages")
    task = cp.add_task(job["id"], title="messages", plan_key="messages")
    cp.start_task(task["id"], account_id="vicoa-agy-1", session_id="live")
    first = cp.enqueue_message(task["id"], "first", idempotency_key="m1")
    second = cp.enqueue_message(task["id"], "second", idempotency_key="m2")

    leased = cp.deliver_next(task["id"], worker_accepting=True)
    assert leased["id"] == first["id"] and leased["delivered"] is True
    # While the first is in flight nothing overtakes it.
    blocked = cp.deliver_next(task["id"], worker_accepting=True)
    assert blocked["delivered"] is False and blocked["reason"] == "in_flight"
    assert cp.message_row(second["id"])["state"] == "queued"

    failed = cp.fail_delivery(first["id"], error="ConnectionError")
    assert failed["state"] == "queued"
    again = cp.deliver_next(task["id"], worker_accepting=True)
    assert again["id"] == first["id"] and again["attempt"] == 2
    cp.acknowledge_message(first["id"])
    after = cp.deliver_next(task["id"], worker_accepting=True)
    assert after["id"] == second["id"]


def test_expired_lease_offers_the_same_message_again(tmp_path: Path) -> None:  # R060
    cp = _plane(tmp_path)
    job = cp.create_job(project=str(tmp_path), goal="lease")
    task = cp.add_task(job["id"], title="lease", plan_key="lease")
    cp.start_task(task["id"], account_id="vicoa-agy-1", session_id="live")
    first = cp.enqueue_message(task["id"], "first", idempotency_key="m1")
    cp.enqueue_message(task["id"], "second", idempotency_key="m2")
    cp.deliver_next(task["id"], worker_accepting=True)
    with cp._conn() as db:
        db.execute(
            "UPDATE steer_messages SET updated_at='2000-01-01T00:00:00Z' WHERE id=?",
            (first["id"],),
        )
    retried = cp.deliver_next(task["id"], worker_accepting=True)
    assert retried["id"] == first["id"]
    assert retried["delivered"] is True
    assert len(cp.messages(task["id"])) == 2


def test_restart_requeues_unconfirmed_messages(tmp_path: Path) -> None:  # R060
    cp = _plane(tmp_path)
    job = cp.create_job(project=str(tmp_path), goal="restart")
    task = cp.add_task(job["id"], title="restart", plan_key="restart")
    cp.start_task(task["id"], account_id="vicoa-agy-1", session_id="live")
    sent = cp.enqueue_message(task["id"], "in flight", idempotency_key="m1")
    cp.deliver_next(task["id"], worker_accepting=True)
    cp.recover_after_restart()
    assert cp.message_row(sent["id"])["state"] == "queued"
