#!/usr/bin/env python3
"""Build a Vis runtime package. Published builds use the archive in native.lock.

Usage: build-package.py [--archive] PLATFORM OUTPUT

This file has the build logic for each host. `build-package` runs it on macOS and
Linux. On Windows, run it with a native Python: no POSIX shell is necessary, so an
arm64 host does not run an emulated x64 shell.
"""
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOCK = ROOT / "package/session/native.lock"
RELEASES = "https://github.com/Blockether/vis-python-runtime/releases/download"
PLATFORMS = {
    "macos-arm64": ("darwin-arm64", "libvispython.dylib", "aarch64-apple-darwin"),
    "linux-arm64": ("linux-arm64", "libvispython.so", "aarch64-unknown-linux-gnu"),
    "linux-x64": ("linux-x64", "libvispython.so", "x86_64-unknown-linux-gnu"),
    "windows-x64": ("windows-x64", "vispython.dll", "x86_64-pc-windows-msvc"),
    "windows-arm64": ("windows-arm64", "vispython.dll", "aarch64-pc-windows-msvc"),
}


class Failure(Exception):
    pass


def lock_pin(native):
    """The archive version and SHA-256 for one native platform."""
    version, digest, pinned = None, None, None
    for row in LOCK.read_text().splitlines():
        fields = row.split()
        if not fields or row.startswith("#"):
            continue
        if len(fields) == 1 and version is None:
            version = fields[0]
        elif fields[0] == native and digest is None:
            digest = fields[1] if len(fields) > 1 else None
            # A third field names a later archive version for one platform.
            pinned = fields[2] if len(fields) > 2 else None
    version = pinned or version
    if not (version and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
            and digest and re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise Failure(f"No archive pin for {native}")
    return version, digest


def download(url, path):
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=120) as reply, open(path, "wb") as out:
                shutil.copyfileobj(reply, out, 1 << 20)
            return
        except OSError:
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for block in iter(lambda: source.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def extract(archive, destination):
    with tarfile.open(archive, "r:gz") as tar:
        if hasattr(tarfile, "tar_filter"):
            tar.extractall(destination, filter="tar")
        else:
            tar.extractall(destination)


def check_links(directory, entry):
    """Allow only relative links to regular files inside the same tree."""
    root = directory.resolve()
    for current, dirs, files in os.walk(directory):
        for name in dirs + files:
            link = Path(current) / name
            if not link.is_symlink():
                continue
            target = os.readlink(link)
            if os.path.isabs(target):
                raise Failure(f"Absolute link in {entry}: {link}")
            resolved = (link.parent / target).resolve()
            if (root not in resolved.parents or not resolved.is_file()
                    or resolved.is_symlink()):
                raise Failure(f"Link is not to a regular file in {entry}: {link}")


def cargo_environment():
    env = dict(os.environ)
    if os.name == "nt":
        # The link.exe of Git for Windows hides the MSVC linker. Cargo needs no shell tools.
        keep = [part for part in env.get("PATH", "").split(os.pathsep)
                if not (Path(part, "link.exe").is_file() and Path(part, "msys-2.0.dll").is_file())]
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


def compile_bytecode(package, windows):
    """Compile the package sources once, so that each new session worker can skip it.

    The worker scratch is new for each session, and a cold compile of the startup
    imports took about 290 ms of a 330 ms hello. Unchecked hash bytecode does not
    depend on file times, and the package store checks the package digest. Skip
    the parts that a session does not import, such as pip, to keep the digest small.
    """
    python = package / ("native/python/python.exe" if windows else "native/python/bin/python3.14")
    subprocess.run([str(python), "-I", "-m", "compileall", "-q", "-j", "0",
                    "--invalidation-mode", "unchecked-hash",
                    "-x", r"[/\\](test|tests|idlelib|turtledemo|tkinter|ensurepip|pydoc_data|site-packages|__phello__)[/\\]",
                    str(package)], check=True)
    # The sandbox modules run through a source rewrite, so the import bytecode does not
    # cover them. Keep their compiled code beside them (vis_runtime.ship_code).
    sources = package / "vis-python"
    subprocess.run([str(python), "-I", "-c",
                    "import sys; sys.path.insert(0, sys.argv[1]); import vis_runtime; "
                    "vis_runtime.ship_code(sys.argv[1])", str(sources)], check=True)


def build(platform, output, archive):
    if platform not in PLATFORMS:
        raise Failure(f"Unknown platform: {platform}")
    native, library, rust_target = PLATFORMS[platform]
    windows = platform.startswith("windows-")
    worker = "vis-python-session" + (".exe" if windows else "")
    output = Path(output)
    output = output.parent.resolve() / output.name
    if output.exists() or output.is_symlink():
        raise Failure(f"Output already exists: {output}")
    os.umask(0o022)
    scratch = Path(tempfile.mkdtemp(prefix=".vis-package.", dir=output.parent))
    try:
        package = scratch / "package"
        (package / "native").mkdir(parents=True)
        tree = os.environ.get("VIS_PYTHON_PACKAGE_NATIVE_TREE")
        if tree:
            # Tests can stage a native build before a release publishes its archive.
            native_tree = Path(tree).resolve()
        else:
            version, digest = lock_pin(native)
            asset = f"vis-python-runtime-{native}-{version}.tar.gz"
            download(f"{RELEASES}/v{version}/{asset}", scratch / asset)
            if sha256(scratch / asset) != digest:
                raise Failure(f"Checksum does not match: {asset}")
            native_tree = scratch / "native"
            native_tree.mkdir()
            extract(scratch / asset, native_tree)
        # Copy the library and interpreter, not the old release worker. Resolve the
        # archive's local links before transport. The package store does not allow links.
        for entry in ("python", "licenses"):
            directory = native_tree / entry
            check_links(directory, entry)
            shutil.copytree(directory, package / "native" / entry, symlinks=False)
        source = native_tree / library
        if not source.is_file() or source.is_symlink():
            raise Failure(f"Missing library: {library}")
        shutil.copy2(source, package / "native")
        shutil.copyfile(ROOT / "LICENSE", package / "LICENSE")

        subprocess.run(["cargo", "build", "--manifest-path", "native/session-worker/Cargo.toml", "--locked",
                        "--release", "--target", rust_target, "--target-dir", "native/session-worker/target"],
                       cwd=ROOT, env=cargo_environment(), check=True)
        shutil.copy2(ROOT / "native/session-worker/target" / rust_target / "release" / worker, package)
        # Stage with the package interpreter on Windows, as Vis runs it there.
        python = os.environ.get("PYTHON") or (
            str(package / "native/python/python.exe") if windows else sys.executable)
        subprocess.run([python, "-I", "scripts/stage-session-data.py", "--guest-sources", str(package)],
                       cwd=ROOT, check=True)
        compile_bytecode(package, windows)
        if not os.access(package / worker, os.X_OK):
            raise Failure("The package has no session worker")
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


def main(argv):
    archive = bool(argv) and argv[0] == "--archive"
    if archive:
        argv = argv[1:]
    if len(argv) != 2:
        print("Usage: build-package [--archive] PLATFORM OUTPUT", file=sys.stderr)
        return 2
    try:
        build(argv[0], argv[1], archive)
    except (Failure, subprocess.CalledProcessError, OSError) as error:
        print(f"build-package: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
