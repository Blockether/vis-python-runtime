#!/usr/bin/env python3
"""Build a v1 or v2 Vis runtime package.

Usage: build-package.py [--archive] [--session-v2 | --session-v2-only] PLATFORM OUTPUT

This file has the build logic for each host. `build-package` runs it on macOS and
Linux. On Windows, run it with a native Python: no POSIX shell is necessary, so an
arm64 host does not run an emulated x64 shell. The build Python supplies its own
bytecode; VIS_CODE_PYTHONS adds interpreters separated by os.pathsep.
"""

import argparse
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PLATFORMS = {
    "macos-arm64": "aarch64-apple-darwin",
    "linux-arm64": "aarch64-unknown-linux-gnu",
    "linux-x64": "x86_64-unknown-linux-gnu",
    "windows-x64": "x86_64-pc-windows-msvc",
    "windows-arm64": "aarch64-pc-windows-msvc",
}


class Failure(Exception):
    pass


def cargo_environment():
    env = dict(os.environ)
    if os.name == "nt":
        # The link.exe of Git for Windows hides the MSVC linker. Cargo needs no shell tools.
        keep = [
            part
            for part in env.get("PATH", "").split(os.pathsep)
            if not (
                Path(part, "link.exe").is_file()
                and Path(part, "msys-2.0.dll").is_file()
            )
        ]
        env["PATH"] = os.pathsep.join(keep)
    return env


def special_entry(package):
    for current, dirs, files in os.walk(package):
        for name in dirs + files:
            path = Path(current) / name
            mode = path.lstat().st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                return path
    return None


# The guest code needs Python 3.12 or newer. An older one gets no cache entry:
# a cache miss compiles from source.
GUEST_PYTHON = (3, 12)


def python_version(python):
    """The (major, minor) version of an interpreter."""
    found = subprocess.run(
        [python, "-I", "-c", "import sys; print(*sys.version_info[:2])"],
        capture_output=True,
        text=True,
        check=True,
    )
    return tuple(int(part) for part in found.stdout.split()[:2])


def ship_guest_code(package):
    """Build cache entries for the packaging Python and any other supplied Pythons."""
    interpreters = [sys.executable]
    interpreters.extend(filter(None, os.environ.get("VIS_CODE_PYTHONS", "").split(os.pathsep)))
    for python in dict.fromkeys(interpreters):
        version = python_version(python)
        if version < GUEST_PYTHON:
            found = ".".join(map(str, version))
            print(f"build-package: no bytecode for {python}: Python {found} is older than 3.12.", file=sys.stderr)
            continue
        subprocess.run(
            [python, "-I", "-B", ROOT / "scripts/ship-session-code.py", package],
            check=True,
        )


def build(platform, output, archive, mode="v1"):
    if platform not in PLATFORMS:
        raise Failure(f"Unknown platform: {platform}")
    rust_target = PLATFORMS[platform]
    windows = platform.startswith("windows-")
    if windows and mode == "--session-v2-only":
        raise Failure("Session v2 is not qualified on Windows.")
    worker = "vis-python-session" + (".exe" if windows else "")
    output = Path(output)
    output = output.parent.resolve() / output.name
    if output.exists() or output.is_symlink():
        raise Failure(f"Output already exists: {output}")
    os.umask(0o022)
    scratch = Path(tempfile.mkdtemp(prefix=".vis-package.", dir=output.parent))
    try:
        package = scratch / "package"
        package.mkdir()
        shutil.copyfile(ROOT / "LICENSE", package / "LICENSE")
        if mode == "v1":
            build_v1(package, rust_target, worker)
        else:
            subprocess.run(
                [sys.executable, "-I", "-B", ROOT / "scripts/stage-session-data.py", package, mode],
                check=True,
            )
        bad = special_entry(package)
        if bad:
            raise Failure(f"The package contains a link or a special file: {bad}")

        if archive:
            built = scratch / "package.tar.gz"
            with tarfile.open(built, "w:gz") as tar:
                tar.add(package, arcname=".")
            os.rename(built, output)
        else:
            os.rename(package, output)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def build_v1(package, rust_target, worker):
    build_dir = ROOT / "native/session-worker/target"
    subprocess.run(
        [
            "cargo",
            "build",
            "--manifest-path",
            "native/session-worker/Cargo.toml",
            "--locked",
            "--release",
            "-j2",
            "--target",
            rust_target,
            "--target-dir",
            str(build_dir),
        ],
        cwd=ROOT,
        env=cargo_environment(),
        check=True,
    )
    shutil.copy2(build_dir / rust_target / "release" / worker, package)
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "scripts/stage-session-data.py",
            "--guest-sources",
            str(package),
        ],
        cwd=ROOT,
        check=True,
    )
    ship_guest_code(package)
    if not os.access(package / worker, os.X_OK):
        raise Failure("The package has no session worker")


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--archive", action="store_true")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--session-v2", dest="mode", action="store_const", const="--session-v2")
    modes.add_argument("--session-v2-only", dest="mode", action="store_const", const="--session-v2-only")
    parser.set_defaults(mode="v1")
    parser.add_argument("platform")
    parser.add_argument("output")
    args = parser.parse_args(argv)
    try:
        build(args.platform, args.output, args.archive, args.mode)
    except (Failure, subprocess.CalledProcessError, OSError) as error:
        print(f"build-package: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
