"""Task-graph submission regressions from the 2026-12-12 code review (R218)."""

from __future__ import annotations

from pathlib import Path

import pytest

from shared.control_plane.mcp_surface import dispatch
from shared.control_plane.store import ControlPlane, ControlPlaneError


def _plane(tmp_path: Path, *, max_workers: int = 2) -> ControlPlane:
    cp = ControlPlane(tmp_path / "plane.db")
    cp.create_account(
        account_id="vicoa-agy-1",
        provider="antigravity",
        runtime_home=str(tmp_path / "home-1"),
        max_workers=max_workers,
    )
    return cp


def _counts(cp: ControlPlane) -> tuple[int, int, int]:
    with cp._conn() as db:
        return (
            int(db.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"]),
            int(db.execute("SELECT COUNT(*) AS n FROM task_dependencies").fetchone()["n"]),
            int(db.execute("SELECT COUNT(*) AS n FROM verifications").fetchone()["n"]),
        )


@pytest.mark.parametrize(
    "tasks",
    [
        [{"key": "a", "title": "A"}, {"key": "b", "title": "B", "depends_on": ["missing"]}],
        [{"key": "a", "title": "A", "depends_on": ["b"]}, {"key": "b", "title": "B", "depends_on": ["a"]}],
        [{"key": "a", "title": "A"}, {"key": "a", "title": "again"}],
    ],
    ids=["missing-dependency", "cycle", "duplicate-key"],
)
def test_invalid_plan_leaves_no_partial_graph(tmp_path: Path, tasks: list[dict]) -> None:  # R218
    cp = _plane(tmp_path)
    job = cp.create_job(project=str(tmp_path), goal="plan")
    before = _counts(cp)
    with pytest.raises(ControlPlaneError) as rejected:
        cp.add_plan(job["id"], tasks)
    assert rejected.value.code in {"plan_invalid", "cycle"}
    assert _counts(cp) == before

    jobs_before = len(cp.jobs())
    with pytest.raises(ControlPlaneError):
        dispatch(cp, "submit_dag", {"project": str(tmp_path), "goal": "dag", "tasks": tasks})
    assert len(cp.jobs()) == jobs_before
    assert _counts(cp) == before


def test_valid_plan_is_written_with_its_edges(tmp_path: Path) -> None:  # R218
    cp = _plane(tmp_path)
    job = cp.create_job(project=str(tmp_path), goal="plan")
    created = cp.add_plan(
        job["id"],
        [
            {"key": "a", "title": "A"},
            {"key": "b", "title": "B", "depends_on": ["a"]},
            {"key": "c", "title": "C", "depends_on": ["a", "b"]},
        ],
    )
    assert set(created) == {"a", "b", "c"}
    assert cp.task(created["c"])["depends_on"] == sorted([created["a"], created["b"]])
    with pytest.raises(ControlPlaneError) as clash:
        cp.add_plan(job["id"], [{"key": "a", "title": "again"}])
    assert clash.value.code == "plan_invalid"
