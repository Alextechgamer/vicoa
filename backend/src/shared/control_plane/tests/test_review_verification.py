"""Verification regressions from the 2026-12-12 code review (R063, R221, R222)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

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


def _git_repo(path: Path) -> Path:
    path.mkdir()
    for argv in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "review@example.invalid"],
        ["git", "config", "user.name", "Review"],
    ):
        subprocess.run(argv, cwd=path, check=True, capture_output=True)
    (path / "README").write_text("base\n")
    subprocess.run(["git", "add", "README"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=path, check=True)
    return path


def _counts(cp: ControlPlane) -> tuple[int, int, int]:
    with cp._conn() as db:
        return (
            int(db.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"]),
            int(db.execute("SELECT COUNT(*) AS n FROM task_dependencies").fetchone()["n"]),
            int(db.execute("SELECT COUNT(*) AS n FROM verifications").fetchone()["n"]),
        )


def test_verification_needs_a_completed_attempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # R063
    cp = _plane(tmp_path)
    server_cwd = tmp_path / "server-cwd"
    server_cwd.mkdir()
    (server_cwd / "marker.txt").write_text("unrelated\n")
    monkeypatch.chdir(server_cwd)
    job = cp.create_job(project=str(tmp_path), goal="no premature pass")
    upstream = cp.add_task(job["id"], title="upstream", plan_key="up")
    downstream = cp.add_task(job["id"], title="downstream", plan_key="down")
    cp.add_dependency(downstream["id"], upstream["id"])
    before = _counts(cp)

    with pytest.raises(ControlPlaneError) as queued:
        cp.retry_verification(upstream["id"], [{"type": "file_exists", "path": "marker.txt"}])
    assert queued.value.code == "state"
    with pytest.raises(ControlPlaneError) as output_only:
        cp.verify_task(upstream["id"], [{"type": "worker_output", "contains": "anything"}])
    assert output_only.value.code == "state"
    assert _counts(cp) == before
    assert cp.task(upstream["id"])["verification_status"] == "not_started"
    with pytest.raises(ControlPlaneError) as blocked:
        cp.start_task(downstream["id"], account_id="vicoa-agy-1", session_id="down")
    assert blocked.value.code == "dependency"
    assert cp.job(job["id"])["status"] == "planned"

    # Completed with no worktree: file checks still do not fall back to the cwd.
    cp.start_task(upstream["id"], account_id="vicoa-agy-1", session_id="up")
    cp.complete_worker(upstream["id"], output="finished")
    with pytest.raises(ControlPlaneError) as no_tree:
        cp.verify_task(upstream["id"], [{"type": "file_exists", "path": "marker.txt"}])
    assert no_tree.value.code == "worktree"
    with pytest.raises(ControlPlaneError) as relative:
        cp.verify_task(upstream["id"], [{"type": "file_exists", "path": "marker.txt"}], worktree=".")
    assert relative.value.code == "worktree"
    assert cp.task(upstream["id"])["verification_status"] == "pending"


@pytest.mark.parametrize(
    "check",
    [
        {"type": "file_contains", "path": "marker.txt"},
        {"type": "file_contains", "path": "marker.txt", "text": ""},
        {"type": "output_contains"},
        {"type": "output_contains", "contains": ""},
        {"type": "worker_output", "contains": None},
        {"type": "not_a_check"},
    ],
)
def test_substring_checks_need_expected_text(tmp_path: Path, check: dict) -> None:  # R221
    cp = _plane(tmp_path)
    root = tmp_path / "work"
    root.mkdir()
    (root / "marker.txt").write_text("anything\n")
    job = cp.create_job(project=str(root), goal="validate")
    task = cp.add_task(job["id"], title="validate", plan_key="validate")
    cp.start_task(task["id"], account_id="vicoa-agy-1", session_id="v")
    cp.complete_worker(task["id"], worktree_path=str(root), output="worker answer")
    with pytest.raises(ControlPlaneError) as rejected:
        cp.verify_task(task["id"], [check])
    assert rejected.value.code == "rejected"
    assert cp.task(task["id"])["evidence"] == []
    assert cp.task(task["id"])["verification_status"] == "pending"
    assert cp.job(job["id"])["status"] == "planned"


def test_committed_change_passes_git_checks_with_recorded_base(tmp_path: Path) -> None:  # R222
    cp = _plane(tmp_path)
    root = _git_repo(tmp_path / "repo")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    job = cp.create_job(project=str(root), goal="commit")
    task = cp.add_task(job["id"], title="commit", plan_key="commit")
    cp.start_task(task["id"], account_id="vicoa-agy-1", session_id="c", base_ref=base)
    (root / "feature.txt").write_text("done\n")
    subprocess.run(["git", "add", "feature.txt"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "feature"], cwd=root, check=True)
    cp.complete_worker(task["id"], worktree_path=str(root), output="committed")
    assert cp.task(task["id"])["base_ref"] == base
    result = cp.verify_task(
        task["id"],
        [{"type": "git_changed_path", "path": "feature.txt"}, {"type": "git_diff_nonempty"}],
    )
    assert result["verification_status"] == "passed"


def test_unknown_base_is_reported_not_treated_as_clean(tmp_path: Path) -> None:  # R222
    cp = _plane(tmp_path)
    root = _git_repo(tmp_path / "repo")
    job = cp.create_job(project=str(root), goal="no base")
    task = cp.add_task(job["id"], title="no base", plan_key="nobase")
    cp.start_task(task["id"], account_id="vicoa-agy-1", session_id="n")
    cp.complete_worker(task["id"], worktree_path=str(root), output="done")
    result = cp.verify_task(task["id"], [{"type": "git_diff_nonempty"}])
    assert result["verification_status"] == "revision_required"
    assert result["evidence"]["checks"][0]["summary"] == "base commit unknown"
