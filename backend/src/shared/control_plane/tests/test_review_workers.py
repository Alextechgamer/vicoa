"""Worker adapter regressions from the 2026-12-12 code review.

Stub sessions only: no Antigravity process, no network, no live profiles.
"""

from __future__ import annotations

import asyncio
import functools
import shutil
import subprocess
from pathlib import Path
from typing import Any, ClassVar

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from shared.control_plane import chatgpt_mcp
from shared.control_plane.antigravity_worker import AntigravityTaskWorker
from shared.control_plane.chatgpt_mcp import VicoaMcp
from shared.control_plane.knowledge import Knowledge
from shared.control_plane.store import ControlPlane, ControlPlaneError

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


def _adapter(cp: ControlPlane, monkeypatch: pytest.MonkeyPatch) -> VicoaMcp:
    monkeypatch.setattr(
        chatgpt_mcp,
        "AntigravityTaskWorker",
        functools.partial(AntigravityTaskWorker, session_factory=StubSession),
    )
    return VicoaMcp(cp)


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


def test_concurrent_starts_launch_one_worker(tmp_path: Path) -> None:  # R061
    async def run() -> None:
        cp, repo = _plane(tmp_path, max_workers=2)
        task_id = _task(cp, repo, "race")
        first, second = _worker(cp, task_id, repo), _worker(cp, task_id, repo)
        results = await asyncio.gather(
            first.start(account_id=ACCOUNT),
            second.start(account_id=ACCOUNT),
            return_exceptions=True,
        )
        errors = [item for item in results if isinstance(item, BaseException)]
        assert len(errors) == 1
        assert isinstance(errors[0], ControlPlaneError)
        assert len(StubSession.starts) == 1
        assert _active(cp) == 1
        assert len(cp.knowledge.sessions(task_id)) == 1

    asyncio.run(run())


def test_concurrent_mcp_starts_deliver_the_prompt_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # R061
    async def run() -> None:
        cp, repo = _plane(tmp_path, max_workers=2)
        task_id = _task(cp, repo, "mcp-race", prompt="do the work")
        adapter = _adapter(cp, monkeypatch)
        results = await asyncio.gather(
            adapter.start_worker(task_id),
            adapter.start_worker(task_id),
            return_exceptions=True,
        )
        errors = [item for item in results if isinstance(item, BaseException)]
        assert len(errors) == 1 and isinstance(errors[0], ToolError)
        assert len(StubSession.starts) == 1
        assert StubSession.starts[0].delivered == ["do the work"]
        assert _active(cp) == 1
        assert list(adapter.workers) == [task_id]

    asyncio.run(run())


def test_context_failure_after_claim_leaves_no_phantom(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # R215
    async def run() -> None:
        cp, repo = _plane(tmp_path)
        task_id = _task(cp, repo, "phantom")

        def broken(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("context builder failed")

        monkeypatch.setattr(Knowledge, "build_context", broken)
        with pytest.raises(RuntimeError):
            await _worker(cp, task_id, repo).start(account_id=ACCOUNT)
        assert StubSession.starts[0].close_calls == 1
        task = cp.task(task_id)
        assert task["worker_status"] == "queued"
        assert task["startable"] is True
        assert _active(cp) == 0
        assert [row["status"] for row in cp.knowledge.sessions(task_id)] == ["failed"]

    asyncio.run(run())


def test_failed_continuation_keeps_its_handoff(tmp_path: Path) -> None:  # R216
    async def run() -> None:
        cp, repo = _plane(tmp_path, max_workers=1)
        task_id = _task(cp, repo, "handoff")
        blocker = _task(cp, repo, "blocker")
        runner = _worker(cp, task_id, repo)
        session_a = (await runner.start(account_id=ACCOUNT))["session_id"]
        prepared = await runner.prepare_rollover(used_tokens=100, budget_tokens=120)
        packet_id = int(prepared["packet_id"])
        assert _active(cp) == 0

        # Another worker takes the only slot while Session B is launching.
        StubSession.on_start = lambda: cp.start_task(blocker, account_id=ACCOUNT, session_id="blocker")
        with pytest.raises(ControlPlaneError) as full:
            await runner.resume_pending(preferred_account=ACCOUNT)
        assert full.value.code == "capacity"
        StubSession.on_start = None
        assert cp.knowledge.handoff(packet_id)["status"] == "validated"
        assert cp.knowledge.pending_handoff(task_id)["id"] == packet_id

        cp.complete_worker(blocker, output="blocker done")
        assert _active(cp) == 0
        resumed = await runner.resume_pending(preferred_account=ACCOUNT)
        packet = cp.knowledge.handoff(packet_id)
        assert packet["status"] == "resumed"
        assert packet["to_session_id"] == resumed["session_id"]
        lineage = cp.knowledge.sessions(task_id)
        assert [row["handoff_id"] for row in lineage].count(packet_id) == 1
        assert lineage[0]["session_id"] == session_a
        assert _active(cp) == 1

    asyncio.run(run())


def test_rejected_finish_keeps_the_worker_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # R217
    async def run() -> None:
        cp, repo = _plane(tmp_path)
        task_id = _task(cp, repo, "finish", prompt="answer please")
        adapter = _adapter(cp, monkeypatch)
        await adapter.start_worker(task_id)
        session = StubSession.starts[0]
        with pytest.raises(ToolError, match="rejected"):
            await adapter.finish_worker(task_id, [{"type": "file_contains", "path": "x.txt"}])
        assert task_id in adapter.workers
        assert cp.task(task_id)["worker_status"] == "running"
        assert session.close_calls == 0
        assert _active(cp) == 1

        result = await adapter.finish_worker(task_id, [{"type": "output_contains", "contains": "answer please"}])
        assert result["verification"]["verification_status"] == "passed"
        assert session.close_calls == 1
        assert task_id not in adapter.workers
        assert _active(cp) == 0

    asyncio.run(run())


def test_verification_error_after_completion_closes_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # R217
    async def run() -> None:
        cp, repo = _plane(tmp_path)
        task_id = _task(cp, repo, "vanished")
        adapter = _adapter(cp, monkeypatch)
        await adapter.start_worker(task_id)
        session = StubSession.starts[0]
        shutil.rmtree(repo)
        with pytest.raises(ToolError, match="worktree"):
            await adapter.finish_worker(task_id, [{"type": "file_exists", "path": "x.txt"}])
        assert session.close_calls == 1
        assert [row["status"] for row in cp.knowledge.sessions(task_id)] == ["completed"]
        task = cp.task(task_id)
        assert (task["worker_status"], task["verification_status"]) == ("candidate_complete", "pending")
        assert _active(cp) == 0
        assert task_id not in adapter.workers

    asyncio.run(run())


def test_output_checks_use_the_workers_own_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # R219
    async def run() -> None:
        cp, repo = _plane(tmp_path)
        adapter = _adapter(cp, monkeypatch)
        real = _task(cp, repo, "real", prompt="unique-4711")
        await adapter.start_worker(real)
        passed = await adapter.finish_worker(real, [{"type": "output_contains", "contains": "unique-4711"}])
        assert passed["verification"]["verification_status"] == "passed"
        assert "WORKER-ANSWER<unique-4711>" in cp.task(real)["worker_output"]

        label = _task(cp, repo, "label", prompt="something else")
        await adapter.start_worker(label)
        failed = await adapter.finish_worker(
            label, [{"type": "output_contains", "contains": "completed through ChatGPT Vicoa MCP"}]
        )
        assert failed["verification"]["verification_status"] == "revision_required"

    asyncio.run(run())


def test_no_output_makes_output_checks_unsupported(tmp_path: Path) -> None:  # R219
    async def run() -> None:
        cp, repo = _plane(tmp_path)
        task_id = _task(cp, repo, "silent")
        runner = _worker(cp, task_id, repo)
        await runner.start(account_id=ACCOUNT)
        with pytest.raises(ControlPlaneError) as unsupported:
            await runner.finish([{"type": "output_contains", "contains": "anything"}])
        assert unsupported.value.code == "unsupported_check"
        assert cp.task(task_id)["worker_status"] == "running"

    asyncio.run(run())


def test_committed_worker_change_passes_git_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # R222
    async def run() -> None:
        cp, repo = _plane(tmp_path, git=True)
        base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        task_id = _task(cp, repo, "commit", prompt="COMMIT the feature")
        adapter = _adapter(cp, monkeypatch)
        await adapter.start_worker(task_id)
        assert cp.task(task_id)["base_ref"] == base
        status = subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True)
        assert status == ""
        result = await adapter.finish_worker(
            task_id,
            [{"type": "git_changed_path", "path": "feature.txt"}, {"type": "git_diff_nonempty"}],
        )
        assert result["verification"]["verification_status"] == "passed"

    asyncio.run(run())
