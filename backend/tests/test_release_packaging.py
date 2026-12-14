"""Regression tests for the CLI release packaging (R212, R213, R214).

Nothing here talks to npm, PyPI or GitHub: npm is a stub runner over an
in-memory registry, wheels are built in a temp dir, and the workflows are
only parsed.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
REPO = BACKEND.parent
SCRIPTS = BACKEND / "scripts"
WORKFLOWS = REPO / ".github" / "workflows"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_release_{name}", SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


npm_pkg = _load("build_npm_package")
linux_wheels = _load("fetch_linux_wheels")


class FakeRegistry:
    """A stand-in for `npm` that records publishes and dist-tags."""

    def __init__(self, tags: dict[str, str] | None = None) -> None:
        self.versions: set[str] = set()
        self.tags = dict(tags or {})
        self.calls: list[list[str]] = []

    def __call__(self, cmd, check=False, capture_output=False, text=False):
        self.calls.append(list(cmd))
        assert cmd[0] == "npm"
        if cmd[1] == "publish":
            import json

            pkg = json.loads((Path(cmd[2]) / "package.json").read_text())
            tag = cmd[cmd.index("--tag") + 1]
            self.versions.add(pkg["version"])
            self.tags[tag] = pkg["version"]
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[1] == "view":
            version = cmd[2].rsplit("@", 1)[1]
            if version in self.versions:
                return subprocess.CompletedProcess(cmd, 0, version + "\n", "")
            return subprocess.CompletedProcess(cmd, 1, "", "E404")
        raise AssertionError(f"unexpected npm call {cmd}")


def _platform_dir(tmp_path: Path, platform: str) -> Path:
    dist = tmp_path / f"dist-{platform}"
    dist.mkdir()
    binary = npm_pkg.PLATFORMS[platform]["binary"]
    (dist / binary).write_text("#!/bin/sh\n")
    return dist


# R213 -----------------------------------------------------------------------


def test_platform_publish_never_moves_latest(tmp_path):
    registry = FakeRegistry(tags={"latest": "1.0.0"})
    registry.versions.add("1.0.0")
    out = tmp_path / "out"

    # The release stops after publishing the first platform package.
    first = next(iter(npm_pkg.PLATFORMS))
    pkg_dir = npm_pkg.build_platform_package(
        first, _platform_dir(tmp_path, first), "1.1.0", out
    )
    npm_pkg.publish(pkg_dir, npm_pkg.STAGING_TAG, run=registry)

    assert registry.tags["latest"] == "1.0.0"
    assert registry.tags[npm_pkg.STAGING_TAG] == f"1.1.0-{first}"


def test_main_shim_waits_for_every_platform(tmp_path, monkeypatch):
    registry = FakeRegistry(tags={"latest": "1.0.0"})
    out = tmp_path / "out"
    monkeypatch.setattr(npm_pkg, "REPO_ROOT", tmp_path / "repo")
    shim = tmp_path / "repo" / "npm" / "cli"
    shim.mkdir(parents=True)
    (shim / "package.json").write_text('{"name": "@vicoa/cli", "version": "0.0.0"}')

    platforms = list(npm_pkg.PLATFORMS)
    for platform in platforms[:-1]:
        pkg_dir = npm_pkg.build_platform_package(
            platform, _platform_dir(tmp_path, platform), "1.1.0", out
        )
        npm_pkg.publish(pkg_dir, npm_pkg.STAGING_TAG, run=registry)

    main_dir = npm_pkg.build_main_package("1.1.0", out)
    with pytest.raises(SystemExit):
        npm_pkg.publish_main(main_dir, "1.1.0", run=registry)
    assert registry.tags["latest"] == "1.0.0"
    assert "1.1.0" not in registry.versions

    last = platforms[-1]
    pkg_dir = npm_pkg.build_platform_package(
        last, _platform_dir(tmp_path, last), "1.1.0", out
    )
    npm_pkg.publish(pkg_dir, npm_pkg.STAGING_TAG, run=registry)
    npm_pkg.publish_main(main_dir, "1.1.0", run=registry)
    assert registry.tags["latest"] == "1.1.0"


def test_cli_publishes_platform_with_staging_tag(tmp_path, monkeypatch):
    registry = FakeRegistry()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build_npm_package.py",
            "--platform",
            "linux-x64",
            "--dist-dir",
            str(_platform_dir(tmp_path, "linux-x64")),
            "--version",
            "2.0.0",
            "--output",
            str(tmp_path / "out"),
            "--publish",
        ],
    )
    # Route main()'s publish through the fake registry.
    calls: list[str] = []
    original = npm_pkg.publish

    def publish(pkg_dir, tag, run=None):
        calls.append(tag)
        original(pkg_dir, tag, run=registry)

    monkeypatch.setattr(npm_pkg, "publish", publish)
    npm_pkg.main()
    assert calls == [npm_pkg.STAGING_TAG]
    assert "latest" not in registry.tags


# R214 -----------------------------------------------------------------------


def _wheel(path: Path, *, with_codex: bool = True) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("vicoa/__init__.py", "OLD_PYTHON = True\n")
        z.writestr("vicoa/cli.py", "def main():\n    return 'old'\n")
        z.writestr("vicoa-1.0.0.dist-info/METADATA", "Name: vicoa\nVersion: 1.0.0\n")
        z.writestr("vicoa-1.0.0.dist-info/RECORD", "")
        if with_codex:
            z.writestr(linux_wheels.CODEX_MEMBER, b"\x7fELFcodex")
            z.writestr("vicoa.libs/libssl-abc123.so.3", b"\x7fELFssl")
            z.writestr("vicoa.libs/", b"")
    return path


def test_linux_reuse_takes_only_the_native_binary(tmp_path):
    wheel = _wheel(tmp_path / "vicoa-1.0.0-py3-none-manylinux_2_28_x86_64.whl")
    dest = tmp_path / "src" / "vicoa" / "_bin" / "codex" / "linux-x64"

    extracted = linux_wheels.extract_native(wheel, dest)

    assert sorted(p.name for p in extracted) == ["codex", "libssl-abc123.so.3"]
    assert (dest / "codex").read_bytes() == b"\x7fELFcodex"
    assert (dest / "codex").stat().st_mode & 0o111
    # No Python code or metadata from the old release is copied anywhere.
    files = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()}
    assert files == {
        wheel.name,
        "src/vicoa/_bin/codex/linux-x64/codex",
        "src/vicoa/_bin/codex/linux-x64/libssl-abc123.so.3",
    }
    assert not list(tmp_path.glob("wheelhouse*"))


def test_linux_reuse_fails_without_codex(tmp_path):
    wheel = _wheel(tmp_path / "vicoa-1.0.0-py3-none-manylinux_2_28_x86_64.whl", with_codex=False)
    with pytest.raises(ValueError):
        linux_wheels.extract_native(wheel, tmp_path / "dest")


def test_pick_wheel_prefers_py3_none():
    files = [
        {"packagetype": "sdist", "filename": "vicoa-1.0.0.tar.gz"},
        {"packagetype": "bdist_wheel", "filename": "vicoa-1.0.0-cp312-cp312-manylinux_x86_64.whl"},
        {"packagetype": "bdist_wheel", "filename": "vicoa-1.0.0-py3-none-macosx_11_0_arm64.whl"},
        {"packagetype": "bdist_wheel", "filename": "vicoa-1.0.0-py3-none-manylinux_x86_64.whl"},
    ]
    assert linux_wheels.pick_wheel(files)["filename"] == "vicoa-1.0.0-py3-none-manylinux_x86_64.whl"
    assert linux_wheels.pick_wheel(files[:1]) is None


# Workflows (R212, R214) -----------------------------------------------------


def _workflow(name: str) -> dict:
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load((WORKFLOWS / name).read_text())


def test_build_binaries_checks_out_the_resolved_commit():
    wf = _workflow("backend-build-binaries.yml")
    assert "sha" in wf["jobs"]["resolve-context"]["outputs"]
    checked = 0
    for name, job in wf["jobs"].items():
        if name == "resolve-context":
            continue
        for step in job.get("steps", []):
            uses = step.get("uses", "")
            if uses.startswith("actions/checkout"):
                assert step["with"]["ref"] == "${{ needs.resolve-context.outputs.sha }}", name
                assert "resolve-context" in job["needs"], name
                checked += 1
            if uses.startswith("dawidd6/action-download-artifact"):
                assert step["with"]["run_id"] == "${{ needs.resolve-context.outputs.release_run_id }}", name
    assert checked == 5


def test_release_always_builds_the_python_wheel_from_source():
    wf = _workflow("backend-release.yml")
    steps = wf["jobs"]["codex_wheels"]["steps"]
    cibw = next(s for s in steps if s.get("name", "").startswith("Build wheels with cibuildwheel"))
    assert "pypi_reuse" not in cibw["if"]
    reuse = next(s for s in steps if s.get("id") == "pypi_reuse")
    assert "NEW_VERSION" not in reuse["run"]
