"""Store lifecycle regressions from the 2026-12-12 code review.

Temporary SQLite databases only. PostgreSQL rejects SQLite's two-argument
scalar ``MAX(x, 0)``; the tests below reproduce that refusal on SQLite by
overriding the two-argument ``MAX`` so any remaining use fails loudly.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from shared.control_plane import knowledge as knowledge_module
from shared.control_plane import store as store_module
from shared.control_plane.store import ControlPlane, ControlPlaneError


def _postgres_like_plane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ControlPlane:
    cp = ControlPlane(tmp_path / "cp.db")
    original = ControlPlane._conn

    def strict_conn(self: ControlPlane):
        db = original(self)
        if isinstance(db, sqlite3.Connection):

            def refuse(*_args: object) -> None:
                raise sqlite3.OperationalError("two-argument MAX is not portable")

            db.create_function("MAX", 2, refuse)
        return db

    monkeypatch.setattr(ControlPlane, "_conn", strict_conn)
    cp.create_account(account_id="slot-a", provider="antigravity", runtime_home=str(tmp_path / "a"), max_workers=2)
    cp.create_account(account_id="slot-b", provider="antigravity", runtime_home=str(tmp_path / "b"), max_workers=2)
    return cp


def _active(cp: ControlPlane, account_id: str) -> int:
    return int(cp.account(account_id)["active_workers"])


def test_sql_has_no_two_argument_max() -> None:  # R062
    pattern = re.compile(r"\bMAX\(\s*[^()]*\([^()]*\)[^()]*,|\bMAX\(\s*[^(),]+,")
    for module in (store_module, knowledge_module):
        source = Path(module.__file__).read_text()
        assert pattern.search(source) is None, module.__name__


def test_worker_lifecycle_releases_slots_portably(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # R062
    cp = _postgres_like_plane(tmp_path, monkeypatch)
    job = cp.create_job(project=str(tmp_path), goal="lifecycle")
    done = cp.add_task(job["id"], title="complete", plan_key="complete")
    crashed = cp.add_task(job["id"], title="crash", plan_key="crash")
    moved = cp.add_task(job["id"], title="continue", plan_key="continue")

    cp.start_task(done["id"], account_id="slot-a", session_id="complete-1")
    cp.start_task(crashed["id"], account_id="slot-a", session_id="crash-1")
    assert _active(cp, "slot-a") == 2
    completed = cp.complete_worker(done["id"], output="finished")
    assert completed["worker_status"] == "candidate_complete"
    assert _active(cp, "slot-a") == 1
    assert cp.crash_worker(crashed["id"])["worker_status"] == "interrupted"
    assert _active(cp, "slot-a") == 0

    cp.start_task(moved["id"], account_id="slot-a", session_id="move-1")
    cp.continue_task(moved["id"], account_id="slot-b", session_id="move-2")
    assert (_active(cp, "slot-a"), _active(cp, "slot-b")) == (0, 1)

    # Rolling over releases the slot and the clamp holds at zero.
    with cp._conn() as db:
        db.execute("UPDATE accounts SET active_workers=0 WHERE id='slot-b'")
    cp.knowledge.open_session(moved["id"], "move-2", account_id="slot-b", provider="antigravity")
    packet = cp.knowledge.prepare_handoff(moved["id"], reason="manual")
    rolled = cp.suspend_for_rollover(moved["id"], packet_id=int(packet["id"]), session_id="move-2")
    assert rolled["worker_status"] == "interrupted"
    assert _active(cp, "slot-b") == 0


def test_two_argument_max_override_would_have_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # R062
    cp = _postgres_like_plane(tmp_path, monkeypatch)
    with pytest.raises(sqlite3.OperationalError), cp._conn() as db:
        db.execute("UPDATE accounts SET active_workers=MAX(active_workers-1, 0) WHERE id='slot-a'")
