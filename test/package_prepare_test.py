"""Exercise the staged peer with the bundled interpreter and uv."""

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path

ARGV = [sys.executable, "-I", "-B", sys.argv.pop(1)]
ENTRY = {"implementation": "entry.py", "declaration": {"tools": [{"id": "version"}]}}


def tool(operation, *, env=None, **request):
    reply = subprocess.run([*ARGV, operation], capture_output=True, check=True, timeout=30,
                           text=True, input=json.dumps({**ENTRY, **request}), env=env)
    return json.loads(reply.stdout)


def fixture(root, version, extra=None):
    wheel = root / "wheelhouse" / f"vis_wheel_fixture-{version}-py3-none-any.whl"
    wheel.parent.mkdir(parents=True, exist_ok=True)
    meta = f"vis_wheel_fixture-{version}.dist-info"
    files = {
        "vis_wheel_fixture.py": f"VERSION = {version!r}\n",
        f"{meta}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{meta}/METADATA": f"Metadata-Version: 2.1\nName: vis-wheel-fixture\nVersion: {version}\n",
        f"{meta}/entry_points.txt": "[console_scripts]\nnot-shipped = vis_wheel_fixture:main\n",
    }
    files.update(extra or {})
    with zipfile.ZipFile(wheel, "w") as archive:
        for path, data in files.items():
            archive.writestr(path, data)
        archive.writestr(f"{meta}/RECORD", "".join(f"{name},,\n" for name in [*files, f"{meta}/RECORD"]))
    (root / "requirements.lock").write_text(
        f"# Local fixture\nvis-wheel-fixture=={version} \\\n"
        f"    --hash=sha256:{hashlib.sha256(wheel.read_bytes()).hexdigest()}\n")
    (root / "entry.py").write_text(
        "import vis_wheel_fixture\ndef version(): return vis_wheel_fixture.VERSION\n")
    return wheel


def prepare(root, stage, *, env=None):
    out = stage / "out"
    cache = stage / "cache"
    out.mkdir(parents=True)
    cache.mkdir()
    return tool("prepare", snapshot=str(root), out_dir=str(out), cache_dir=str(cache), env=env)


def contents(root):
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


@contextmanager
def worker(root, prepared, address, *, package=None, stderr=None):
    with socket.socket(socket.AF_UNIX) as server:
        server.settimeout(10)
        server.bind(str(address))
        server.listen(1)
        with subprocess.Popen([*ARGV, "worker", str(address)], stderr=stderr) as process:
            try:
                connection, _ = server.accept()
                with connection, connection.makefile("rb") as stream:
                    connection.settimeout(10)

                    def send(operation, **request):
                        connection.sendall(json.dumps({"id": 1, "op": operation, **request}).encode() + b"\n")
                        return json.loads(stream.readline())

                    assert send("hello", role="extension", protocol_version=1) == {
                        "id": 1, "value": {"protocol_version": 1, "capabilities": [
                            "call_owned_input", "call_owned_bus", "discover", "input_validators", "view_events", "packages"]}}
                    ownership = {"package": package} if package is not None else {}
                    bound = send("bind", package_dir=str(root), prepared=prepared, **ENTRY, **ownership)
                    assert bound == {"id": 1, "value": {"bound": ["version"]}}, bound
                    yield lambda: send("call", kind="tool", target="version", call="fixture-call", arguments={}, **ownership)
                    assert send("stop") == {"id": 1, "value": None}
                assert process.wait(timeout=10) == 0
            finally:
                if process.poll() is None:
                    process.kill()


class PrepareTest(unittest.TestCase):
    def test_failing_call_logs_frame_locations_without_exception_data(self):
        for package in (None, "fixture"):
            with self.subTest(package=package), tempfile.TemporaryDirectory(dir="/tmp") as work:
                root = Path(work)
                (root / "entry.py").write_text(
                    "def nested():\n    raise ValueError('private-test-value')\n"
                    "def version():\n    return nested()\n"
                )
                with tempfile.TemporaryFile(mode="w+") as log:
                    with worker(root, {}, root / "peer.sock", package=package, stderr=log) as call:
                        self.assertEqual(call()["error"]["message"], "private-test-value")
                    log.seek(0)
                    trace = log.read()
                self.assertIn("entry.py:4 in version", trace)
                self.assertIn("entry.py:2 in nested", trace)
                self.assertNotIn("private-test-value", trace)
                self.assertNotIn(work, trace)

    def test_locked_artifact_is_repeatable_and_does_not_change_source(self):
        with tempfile.TemporaryDirectory() as work:
            base = Path(work)
            root = base / "source"
            wheel = fixture(root, "1.0.0")
            before = contents(root)
            self.assertEqual(tool("inspect", root=str(root)), {"ok": True, "problems": []})
            self.assertEqual(tool("files", root=str(root)), {
                "ok": True, "paths": ["entry.py", "requirements.lock", f"wheelhouse/{wheel.name}"]})
            expected = {"ok": True, "prepared": {"site": "deps"}, "artifacts": ["deps"]}
            self.assertEqual(prepare(root, base / "a"), expected)
            self.assertEqual(prepare(root, base / "b"), expected)
            self.assertEqual(contents(root), before)
            install = contents(base / "a/out/deps")
            self.assertEqual(install, contents(base / "b/out/deps"))
            self.assertIn(Path("vis_wheel_fixture.py"), install)
            for path, data in install.items():
                self.assertNotIn(path.parts[0], {"bin", "Scripts"})
                self.assertNotIn(str(base).encode(), data)

    def test_refuses_unlocked_and_unsafe_inputs(self):
        with tempfile.TemporaryDirectory() as work:
            base = Path(work)
            root = base / "source"
            wheel = fixture(root, "1.0.0")
            lock = root / "requirements.lock"
            valid = lock.read_text()
            for line in ("vis-wheel-fixture>=1", "-r /tmp/other.lock", "--find-links https://example.org/",
                         "vis-wheel-fixture @ file:///tmp/fake.whl"):
                with self.subTest(line=line):
                    lock.write_text(valid + line + "\n")
                    self.assertTrue(tool("inspect", root=str(root))["problems"])
                    self.assertEqual(tool("files", root=str(root))["error"]["code"], "invalid-lock")
            lock.write_text(valid)
            wheel.write_bytes(wheel.read_bytes() + b"tampered")
            self.assertEqual(prepare(root, base / "bad-hash")["error"]["code"], "wheel-install")
            wheel.unlink()
            fixture(root, "2.0.0")
            lock.write_text(valid)
            self.assertEqual(prepare(root, base / "missing-version")["error"]["code"], "wheel-install")
            (root / "wheelhouse/source.tar.gz").touch()
            self.assertEqual(tool("files", root=str(root))["error"]["code"], "invalid-lock")

    def test_path_hooks_are_dropped_without_execution(self):
        with tempfile.TemporaryDirectory() as work:
            base = Path(work)
            root = base / "source"
            marker = base / "hook-ran"
            hook = f"import pathlib; pathlib.Path({str(marker)!r}).touch()\n"
            fixture(root, "1.0.0", {"external.pth": hook, "nested/.PTH": hook})
            result = prepare(root, base / "stage")
            self.assertEqual(result, {
                "ok": True, "prepared": {"site": "deps"}, "artifacts": ["deps"],
                "dropped_files": ["deps/external.pth", "deps/nested/.PTH"],
            })
            files = contents(base / "stage/out/deps")
            self.assertIn(Path("vis_wheel_fixture.py"), files)
            self.assertNotIn(Path("external.pth"), files)
            self.assertNotIn(Path("nested/.PTH"), files)
            self.assertFalse(marker.exists())

    def test_remote_index_needs_readonly_lock_and_host_proxy(self):
        with tempfile.TemporaryDirectory() as work:
            base = Path(work)
            root = base / "source"
            fixture(root, "1.0.0")
            index = root / "wheel-index"
            index.write_text("https://example.org/simple/\n", encoding="utf-8")
            self.assertEqual(tool("files", root=str(root))["error"]["code"], "invalid-lock")
            shutil.rmtree(root / "wheelhouse")
            for url in ("http://example.org/simple/", "https://user:pass@example.org/simple/",
                        "https://example.org/simple/?token=sample", "https:///simple/"):
                with self.subTest(url=url):
                    index.write_text(url, encoding="utf-8")
                    self.assertEqual(tool("files", root=str(root))["error"]["code"], "invalid-index")
            index.write_text("https://example.org/simple/\n", encoding="utf-8")
            self.assertEqual(tool("inspect", root=str(root)), {"ok": True, "problems": []})
            self.assertEqual(tool("files", root=str(root))["paths"], ["entry.py", "requirements.lock", "wheel-index"])
            before = contents(root)
            env = {key: value for key, value in os.environ.items()
                   if key not in {"HTTPS_PROXY", "SSL_CERT_FILE"}}
            reply = prepare(root, base / "denied", env=env)
            self.assertEqual(reply["error"]["code"], "wheel-network")
            self.assertIn("install policy", reply["error"]["message"])
            self.assertEqual(contents(root), before)
            self.assertEqual(list((base / "denied/out").iterdir()), [])

    @unittest.skipIf(sys.platform == "win32", "Windows has no extension worker command.")
    def test_relocated_snapshots_restart_and_workers_do_not_share_imports(self):
        # Short Unix socket paths also work under macOS.
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="vis-wheel-") as work:
            base = Path(work)
            prepared = []
            for version in ("1.0.0", "2.0.0"):
                root = base / f"source-{version}"
                stage = base / f"stage-{version}"
                fixture(root, version, {"never.pth": "import missing_hook_module\n"})
                result = prepare(root, stage)
                self.assertTrue(result["ok"], result)
                for artifact in result["artifacts"]:
                    shutil.copytree(stage / "out" / artifact, root / artifact)
                shutil.rmtree(stage)
                shutil.rmtree(root / "wheelhouse")
                relocated = root.rename(base / version)
                prepared.append((relocated, result["prepared"]))
            with worker(*prepared[0], base / "a.sock") as v1:
                with worker(*prepared[1], base / "b.sock") as v2:
                    self.assertEqual((v1()["value"], v2()["value"], v1()["value"]), ("1.0.0", "2.0.0", "1.0.0"))
            with worker(*prepared[0], base / "restart.sock") as v1:
                self.assertEqual(v1()["value"], "1.0.0")


if __name__ == "__main__":
    unittest.main()
