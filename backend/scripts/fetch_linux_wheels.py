"""Pre-populate the Linux Codex binary from the previous release's PyPI wheel.

Used by the Linux fast path in .github/workflows/backend-release.yml when the
codex submodule pin has not moved since the previous tag. Only the native
Codex binary and the auditwheel-bundled shared libraries it links against are
taken from the old wheel. They are written to src/vicoa/_bin/codex/linux-x64/,
where cibw_before_build.sh finds them and skips the Rust build, so cibuildwheel
still builds the Python wheel (modules and metadata) from the current checkout.

Repacking the old wheel wholesale used to ship the previous release's Python
code under the new version number; reusing only the binary avoids that.

Exits non-zero on any failure so the workflow falls back to the npm reuse path
(and, failing that, a full Rust build).
"""

import json
import os
import stat
import sys
import urllib.request
import zipfile
from pathlib import Path

ARCH_TAG = "linux-x64"
CODEX_MEMBER = f"vicoa/_bin/codex/{ARCH_TAG}/codex"
LIBS_PREFIX = "vicoa.libs/"


def pick_wheel(files: list[dict]) -> dict | None:
    """Choose one Linux x86_64 wheel from a PyPI release's file list.

    Any wheel will do, because only its native files are used. A
    py3-none wheel is preferred because it is what setup.py emits now.
    """
    wheels = [
        f
        for f in files
        if f.get("packagetype") == "bdist_wheel"
        and "linux" in f.get("filename", "")
        and "x86_64" in f.get("filename", "")
    ]
    if not wheels:
        return None
    wheels.sort(key=lambda f: "-py3-none-" not in f["filename"])
    return wheels[0]


def extract_native(wheel_path: Path, dest_dir: Path) -> list[Path]:
    """Copy the Codex binary and its bundled libs out of a wheel.

    Python modules, metadata and anything else in the wheel are ignored.
    Raises ValueError if the wheel has no Codex binary.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[Path] = []
    with zipfile.ZipFile(wheel_path) as z:
        names = z.namelist()
        if CODEX_MEMBER not in names:
            raise ValueError(f"{wheel_path.name} has no {CODEX_MEMBER}")
        for name in names:
            if name == CODEX_MEMBER:
                dest = dest_dir / "codex"
            elif name.startswith(LIBS_PREFIX) and not name.endswith("/"):
                # Flatten into the codex dir; auditwheel re-bundles them into
                # vicoa.libs/ when cibuildwheel repairs the fresh wheel.
                leaf = Path(name).name
                if not leaf or leaf in {".", ".."}:
                    continue
                dest = dest_dir / leaf
            else:
                continue
            dest.write_bytes(z.read(name))
            dest.chmod(dest.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            extracted.append(dest)
    return extracted


def main() -> int:
    prev_version = os.environ["PREV_VERSION"]
    dest_dir = Path(os.environ.get("CODEX_DEST", f"src/vicoa/_bin/codex/{ARCH_TAG}"))
    url = f"https://pypi.org/pypi/vicoa/{prev_version}/json"
    try:
        with urllib.request.urlopen(url) as r:
            data = json.load(r)
    except Exception as e:
        print(f"Failed to fetch PyPI metadata: {e}", file=sys.stderr)
        return 1

    wheel = pick_wheel(data.get("urls", []))
    if wheel is None:
        print("No Linux x86_64 wheel found on PyPI for this version", file=sys.stderr)
        return 1

    tmp_dir = Path("wheelhouse-prev")
    tmp_dir.mkdir(exist_ok=True)
    tmp_path = tmp_dir / wheel["filename"]
    try:
        print(f"Downloading {wheel['filename']}")
        urllib.request.urlretrieve(wheel["url"], tmp_path)
        extracted = extract_native(tmp_path, dest_dir)
    except Exception as e:
        print(f"Could not reuse the Codex binary: {e}", file=sys.stderr)
        return 1
    finally:
        tmp_path.unlink(missing_ok=True)

    for dest in extracted:
        print(f"Extracted {dest}")
    print(f"Done: Codex binary from v{prev_version} ready in {dest_dir}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
