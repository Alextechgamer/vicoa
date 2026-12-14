"""Worker adapter regressions from the 2026-12-12 code review.

Stub sessions only: no Antigravity process, no network, no live profiles.
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any, ClassVar

import pytest

from shared.control_plane.antigravity_worker import AntigravityTaskWorker
from shared.control_plane.store import ControlPlane

ACCOUNT = "vicoa-agy-1"


class StubSession:
    """Records what a worker would have sent and answers each turn."""

    counter = 0
    starts: ClassVar[list[StubSession]] = []
    fail_deliveries = 0
    on_start: ClassVar[Any] = None

    def __init__(self, **kwargs: Any) -> None:
        self.client = kwargs["vicoa_client"]
        self.cwd = Path(kwargs["cwd"])
        self.system_prompt = kwargs.get("system_prompt")
        self.conversation_id: str | None = None
        self.context_used_tokens: int | None = None
        self.delivered: list[str] = []
        self.close_calls = 0

    async def start(self) -> None:
        await asyncio.sleep(0)
        type(self).counter += 1
        self.conversation_id = f"stub-session-{type(self).counter}"
        type(self).starts.append(self)
        if type(self).on_start is not None:
            type(self).on_start()

    async def deliver_user_message(self, text: str) -> None:
        await asyncio.sleep(0)
        if type(self).fail_deliveries:
            type(self).fail_deliveries -= 1
            raise ConnectionError("transport refused the turn")
        self.delivered.append(text)
        if "COMMIT" in text:
            (self.cwd / "feature.txt").write_text("feature\n")
            subprocess.run(["git", "add", "feature.txt"], cwd=self.cwd, check=True)
            subprocess.run(["git", "commit", "-qm", "worker change"], cwd=self.cwd, check=True)
        await self.client.send_message(content=f"WORKER-ANSWER<{text}>")

    async def aclose(self) -> None:
        self.close_calls += 1


@pytest.fixture(autouse=True)
def reset_stub() -> None:
    StubSession.counter = 0
    StubSession.starts = []
    StubSession.fail_deliveries = 0
    StubSession.on_start = None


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


def _plane(tmp_path: Path, *, max_workers: int = 2, git: bool = False) -> tuple[ControlPlane, Path]:
    cp = ControlPlane(tmp_path / "plane.db")
    home = tmp_path / "home"
    home.mkdir()
    cp.create_account(account_id=ACCOUNT, provider="antigravity", runtime_home=str(home), max_workers=max_workers)
    repo = _git_repo(tmp_path / "repo") if git else tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return cp, repo


def _task(cp: ControlPlane, repo: Path, key: str, *, prompt: str = "") -> int:
    job = cp.create_job(project=str(repo), goal=key)
    return int(cp.add_task(int(job["id"]), title=key, plan_key=key, prompt=prompt)["id"])


def _worker(cp: ControlPlane, task_id: int, repo: Path) -> AntigravityTaskWorker:
    return AntigravityTaskWorker(cp, task_id, cwd=repo, session_factory=StubSession)


def _active(cp: ControlPlane) -> int:
    return int(cp.account(ACCOUNT)["active_workers"])


def test_failed_transport_retries_the_same_message_first(tmp_path: Path) -> None:  # R060
    async def run() -> None:
        cp, repo = _plane(tmp_path)
        task_id = _task(cp, repo, "steer")
        runner = _worker(cp, task_id, repo)
        await runner.start(account_id=ACCOUNT)
        cp.enqueue_message(task_id, "first", idempotency_key="m1")
        cp.enqueue_message(task_id, "second", idempotency_key="m2")
        StubSession.fail_deliveries = 1
        with pytest.raises(ConnectionError):
            await runner.deliver_queued()
        assert [row["state"] for row in cp.messages(task_id)] == ["queued", "queued"]
        assert await runner.deliver_queued() == ["first", "second"]
        session = StubSession.starts[0]
        assert session.delivered == ["first", "second"]
        rows = cp.messages(task_id)
        assert [row["state"] for row in rows] == ["acknowledged", "acknowledged"]
        assert [row["attempt"] for row in rows] == [2, 1]

    asyncio.run(run())
