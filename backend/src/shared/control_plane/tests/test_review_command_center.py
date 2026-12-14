"""Command Center read-model regressions from the 2026-12-12 code review."""

from __future__ import annotations

from pathlib import Path

from shared.control_plane.command_center import EVENT_LIMIT, events_since, snapshot
from shared.control_plane.knowledge import emit
from shared.control_plane.store import ControlPlane

SERVICES = [{"name": "agent-control", "state": "active", "role": "legacy caretaker"}]


def _plane(tmp_path: Path) -> ControlPlane:
    cp = ControlPlane(tmp_path / "cp.db")
    cp.create_account(account_id="vicoa-agy-1", provider="antigravity", runtime_home=str(tmp_path / "a"))
    return cp


def _seed(cp: ControlPlane, *, plane: int, legacy: int, label: str) -> None:
    with cp._conn() as db:
        for index in range(plane):
            emit(db, cp, task_id=None, job_id=None, session_id="", event_type="burst", message=f"{label}-plane-{index}")
        for index in range(legacy):
            cp._event(db, None, f"{label}-legacy-{index}")


def _ids(cp: ControlPlane) -> set[str]:
    with cp._conn() as db:
        plane = {f"plane:{row['id']}" for row in db.execute("SELECT id FROM plane_events").fetchall()}
        legacy = {f"legacy:{row['id']}" for row in db.execute("SELECT id FROM events").fetchall()}
    return plane | legacy


def test_cursor_delivers_every_event_after_a_burst(tmp_path: Path) -> None:  # R220
    cp = _plane(tmp_path)
    start = events_since(cp, 0)
    seen = [item["id"] for item in start["events"]]
    cursor = start["cursor"]
    _seed(cp, plane=EVENT_LIMIT + 1, legacy=2 * EVENT_LIMIT + 1, label="burst")

    pages = 0
    inserted_mid_read = False
    while True:
        page = events_since(cp, cursor)
        pages += 1
        seen.extend(item["id"] for item in page["events"])
        cursor = page["cursor"]
        if not inserted_mid_read:
            _seed(cp, plane=1, legacy=1, label="late")
            inserted_mid_read = True
        if not page["events"]:
            assert page["backlog"] is False
            break
        assert pages < 20
    assert len(seen) == len(set(seen))
    assert set(seen) == _ids(cp)
    assert events_since(cp, cursor)["events"] == []


def test_empty_source_keeps_its_cursor(tmp_path: Path) -> None:  # R220
    cp = _plane(tmp_path)
    _seed(cp, plane=3, legacy=0, label="one")
    first = events_since(cp, "plane=0&legacy=0")
    assert first["cursor"].endswith("&legacy=0")
    assert first["backlog"] is False


def test_active_session_count_covers_the_whole_table(tmp_path: Path) -> None:  # R277
    cp = _plane(tmp_path)
    job = cp.create_job(project=str(tmp_path), goal="sessions")
    task = cp.add_task(job["id"], title="sessions", plan_key="sessions")
    cp.knowledge.open_session(task["id"], "old-active", account_id="vicoa-agy-1", provider="antigravity")
    for index in range(40):
        session_id = f"done-{index}"
        cp.knowledge.open_session(task["id"], session_id, account_id="vicoa-agy-1", provider="antigravity")
        cp.knowledge.close_session(session_id, status="completed")
    view = snapshot(cp, services=SERVICES)
    assert view["summary"]["active_sessions"] == 1
    assert len(view["sessions"]) == 40
    assert all(row["session_id"] != "old-active" for row in view["sessions"])
