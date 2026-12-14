"""Task claim and release regressions from the 2026-12-12 code review (R061, R215, R223)."""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path

import pytest

from shared.control_plane.store import ControlPlane, ControlPlaneError
from shared.control_plane.worker import LocalWorker


def _active(cp: ControlPlane, account_id: str) -> int:
    return int(cp.account(account_id)["active_workers"])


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


def test_second_session_cannot_claim_a_running_task(tmp_path: Path) -> None:  # R061
    cp = _plane(tmp_path)
    job = cp.create_job(project=str(tmp_path), goal="claim once")
    task = cp.add_task(job["id"], title="once", plan_key="once")
    cp.start_task(task["id"], account_id="vicoa-agy-1", session_id="first")
    with pytest.raises(ControlPlaneError) as second:
        cp.start_task(task["id"], account_id="vicoa-agy-1", session_id="second")
    assert second.value.code == "claimed"
    assert cp.task(task["id"])["session_id"] == "first"
    assert _active(cp, "vicoa-agy-1") == 1
    # Repeating the same claim stays idempotent.
    cp.start_task(task["id"], account_id="vicoa-agy-1", session_id="first")
    assert _active(cp, "vicoa-agy-1") == 1


def test_concurrent_claims_from_separate_connections(tmp_path: Path) -> None:  # R061
    cp = _plane(tmp_path, max_workers=4)
    job = cp.create_job(project=str(tmp_path), goal="race")
    task = cp.add_task(job["id"], title="race", plan_key="race")
    barrier = threading.Barrier(4)
    outcomes: list[str] = []
    lock = threading.Lock()

    def claim(index: int) -> None:
        mine = ControlPlane(cp.path)
        barrier.wait()
        try:
            mine.start_task(task["id"], account_id="vicoa-agy-1", session_id=f"racer-{index}")
            result = "won"
        except ControlPlaneError as exc:
            result = exc.code
        with lock:
            outcomes.append(result)

    threads = [threading.Thread(target=claim, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["claimed", "claimed", "claimed", "won"]
    assert _active(cp, "vicoa-agy-1") == 1


def test_claim_respects_capacity_atomically(tmp_path: Path) -> None:  # R061
    cp = _plane(tmp_path, max_workers=1)
    job = cp.create_job(project=str(tmp_path), goal="capacity")
    first = cp.add_task(job["id"], title="a", plan_key="a")
    second = cp.add_task(job["id"], title="b", plan_key="b")
    cp.start_task(first["id"], account_id="vicoa-agy-1", session_id="a")
    with pytest.raises(ControlPlaneError) as full:
        cp.start_task(second["id"], account_id="vicoa-agy-1", session_id="b")
    assert full.value.code == "capacity"
    assert cp.task(second["id"])["worker_status"] == "queued"
    assert _active(cp, "vicoa-agy-1") == 1


def test_release_start_returns_the_slot_exactly_once(tmp_path: Path) -> None:  # R215 / R223
    cp = _plane(tmp_path)
    job = cp.create_job(project=str(tmp_path), goal="release")
    task = cp.add_task(job["id"], title="release", plan_key="release")
    cp.start_task(task["id"], account_id="vicoa-agy-1", session_id="claim-x")
    cp.release_start(task["id"], session_id="claim-x", worker_status="queued")
    cp.release_start(task["id"], session_id="claim-x", worker_status="queued")
    assert cp.task(task["id"])["worker_status"] == "queued"
    assert _active(cp, "vicoa-agy-1") == 0
    # A release for a session that no longer owns the task changes nothing.
    cp.start_task(task["id"], account_id="vicoa-agy-1", session_id="claim-y")
    cp.release_start(task["id"], session_id="claim-x", worker_status="queued")
    assert cp.task(task["id"])["worker_status"] == "running"
    assert _active(cp, "vicoa-agy-1") == 1


def test_missing_executable_releases_the_local_claim(tmp_path: Path) -> None:  # R223
    cp = ControlPlane(tmp_path / "local.db")
    cp.create_account(account_id="local-1", provider="antigravity", runtime_home=str(tmp_path / "home"))
    root = _git_repo(tmp_path / "repo")
    job = cp.create_job(project=str(root), goal="launch")
    broken = cp.add_task(job["id"], title="broken", plan_key="broken")
    later = cp.add_task(job["id"], title="later", plan_key="later")
    worker = LocalWorker(cp, tmp_path / "worktrees")
    with pytest.raises(ControlPlaneError) as failed:
        worker.launch(broken["id"], repo=root, argv=[str(tmp_path / "no-such-binary")])
    assert failed.value.code == "launch_failed"
    assert cp.task(broken["id"])["worker_status"] == "queued"
    assert _active(cp, "local-1") == 0
    done = worker.launch(later["id"], repo=root, argv=["python3", "-c", "print('ok')"])
    assert done["worker_status"] == "candidate_complete"
    assert _active(cp, "local-1") == 0
