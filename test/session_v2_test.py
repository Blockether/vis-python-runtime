"""Run the direct interpreter against the shared Vis wire fixtures."""

import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = Path(os.environ.get("VIS_CONTRACT_DIR", Path.home() / "vis/contract"))
FIXTURES = CONTRACT / "fixtures/runtime-session-v2"
CODEC = {"id": "vis-python-data", "version": 1}


def fixtures(kind):
    return {
        name: case["frame"]
        for name, case in json.loads(
            (FIXTURES / f"{kind}.json").read_text(encoding="utf-8")
        ).items()
    }


class Host:
    def __init__(self, path, python=sys.executable, entry=None):
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.settimeout(4)
        self.listener.bind(str(path / "s"))
        self.listener.listen()
        entry = entry or ROOT / "resources/vis-python/session_peer.py"
        self.process = subprocess.Popen(
            [python, "-I", "-S", "-B", entry, str(path / "s"), str(path)], cwd=path
        )
        try:
            self.control = self.accept()
            self.buffer = bytearray()
        except BaseException:
            self.process.kill()
            self.process.wait()
            self.listener.close()
            raise

    def accept(self):
        sock, _ = self.listener.accept()
        sock.settimeout(4)
        return sock

    def send(self, frame):
        self.control.sendall(json.dumps(frame).encode() + b"\n")

    def read(self):
        while (end := self.buffer.find(b"\n")) < 0:
            chunk = self.control.recv(65536)
            if not chunk:
                return None
            self.buffer.extend(chunk)
        line = self.buffer[:end]
        del self.buffer[: end + 1]
        return json.loads(line)

    def close(self):
        self.control.close()
        self.listener.close()
        try:
            self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


@unittest.skipIf(os.name == "nt", "direct v2 launch is not qualified on Windows")
class SessionV2(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.valid = fixtures("valid")
        cls.invalid = fixtures("invalid")

    def host(self, *, hello=True):
        temp = tempfile.TemporaryDirectory(prefix="vp2-", dir="/tmp")
        self.addCleanup(temp.cleanup)
        host = Host(Path(temp.name))
        self.addCleanup(host.close)
        if hello:
            host.send(self.valid["hello"])
            result = host.read()["value"]
            self.assertEqual(result["protocol_version"], 2)
            self.assertEqual(result["role"], "session")
            self.assertEqual(result["codec"], CODEC)
            self.assertEqual(result["features"], [])
            host.send(self.valid["configure"])
            self.assertEqual(host.read(), self.valid["configure ack"])
        return host

    def evaluate(self, host, ident, text, revision=1):
        host.send(
            dict(
                self.valid["inline eval"],
                id=ident,
                source={"text": text},
                revision=revision,
            )
        )

    def terminal(self, host, ident):
        outputs = []
        while (frame := host.read()).get("event") == "output":
            self.assertEqual(frame["eval"], ident)
            self.assertEqual(frame["seq"], len(outputs) + 1)
            outputs.append(frame["text"])
        self.assertEqual(frame["id"], ident)
        self.assertEqual(frame["value"]["last_seq"], len(outputs))
        return frame["value"], "".join(outputs)

    def test_namespace_stdout_and_utf8_fault(self):
        host = self.host()
        self.evaluate(host, 3, 'x = "hé"; print(x)')
        term, output = self.terminal(host, 3)
        self.assertEqual(output, "hé\n")
        self.assertEqual(term["status"], "ok")
        self.assertNotIn("value", term)
        self.evaluate(host, 4, "x")
        self.assertEqual(self.terminal(host, 4)[1], "")
        self.evaluate(host, 5, '"é"; x[99]')
        result, _ = self.terminal(host, 5)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["fault"]["span"], {"start": 6, "end": 11})
        self.evaluate(host, 6, '"é"\r\n"é"; x + )')
        result, _ = self.terminal(host, 6)
        self.assertEqual(result["fault"]["code"], "syntax")
        self.assertEqual(result["fault"]["span"], {"start": 16, "end": 16})

    def test_eager_gather_order_and_interrupt_reuse(self):
        host = self.host()
        self.evaluate(
            host,
            3,
            'a = demo.say("first"); b = demo.say("second"); print(await gather(a, b))',
        )
        first, second = host.read(), host.read()
        self.assertEqual(first, dict(self.valid["invoke"], args={"value": "first"}))
        host.send({"id": second["id"], "value": "two"})
        host.send({"id": first["id"], "value": "one"})
        self.assertEqual(self.terminal(host, 3)[1], "['one', 'two']\n")
        self.evaluate(host, 4, 'saved = 42; await demo.say("park")')
        invoke = host.read()
        host.send(self.valid["interrupt"])
        self.assertEqual(host.read(), self.valid["interrupt reply"])
        cancel = host.read()
        self.assertEqual(cancel["call"], invoke["id"])
        host.send({"id": cancel["id"], "value": "accepted"})
        host.send(
            {
                "id": invoke["id"],
                "error": {"code": "cancelled", "message": "Cancelled."},
            }
        )
        result, _ = self.terminal(host, 4)
        self.assertEqual((result["status"], result["reusable"]), ("interrupted", True))
        self.evaluate(host, 6, "print(saved)")
        self.assertEqual(self.terminal(host, 6)[1], "42\n")

    def test_restore_sealed_data_and_omit_code(self):
        host = self.host()
        self.evaluate(host, 3, 'saved = (b"hi", {3: "é"}); fun = lambda: None')
        self.terminal(host, 3)
        token = "a" * 64
        host.send(
            {"id": 4, "op": "capture", "sink": {"token": token, "max_bytes": 1024}}
        )
        with host.accept() as bulk, bulk.makefile("rb") as reader:
            self.assertEqual(reader.readline(), token.encode() + b"\n")
            data = reader.read()
        omissions = host.read()["value"]["omissions"]
        self.assertEqual([x["name"] for x in omissions], ["fun"])
        host = self.host()
        seal = {
            "token": token,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        host.send({"id": 3, "op": "restore", "source": seal, "codec": CODEC})
        with host.accept() as bulk, bulk.makefile("rb") as reader:
            self.assertEqual(reader.readline(), token.encode() + b"\n")
            bulk.sendall(data)
            bulk.shutdown(socket.SHUT_WR)
        self.assertEqual(host.read(), {"id": 3, "value": {}})
        self.evaluate(host, 4, "print(saved)")
        self.assertEqual(self.terminal(host, 4)[1], "(b'hi', {3: 'é'})\n")

    def test_rejects_malformed_and_duplicate_frames(self):
        for name in (
            "wrong role",
            "unknown request",
            "unknown hello feature key",
            "unsafe id",
        ):
            with self.subTest(name=name):
                host = self.host(hello=False)
                host.send(self.invalid[name])
                self.assertIsNone(host.read())
        host = self.host()
        host.control.sendall(b'{"id":3,"id":4,"op":"shutdown"}\n')
        self.assertIsNone(host.read())

    def test_v2_package_selection(self):
        for option in ("--session-v2", "--session-v2-only"):
            with self.subTest(option=option), tempfile.TemporaryDirectory() as temp:
                package = Path(temp) / "package"
                subprocess.run(
                    [
                        sys.executable,
                        ROOT / "build-package.py",
                        option,
                        "macos-arm64",
                        package,
                    ],
                    check=True,
                )
                descriptor = json.loads((package / "vis-runtime.json").read_text())
                self.assertEqual(descriptor["descriptor_version"], 3)
                self.assertEqual(descriptor["protocols"]["session"], 2)
                self.assertEqual(
                    descriptor["session"]["state"],
                    {
                        "format_id": CODEC["id"],
                        "format_version": CODEC["version"],
                    },
                )
                self.assertFalse((package / "vis-python-session").exists())
                self.assertFalse((package / "sdk").exists())
                self.assertFalse((package / "vis-python/async_runtime.py").exists())
                entry = package / "vis-python/session_peer.py"
                self.assertTrue(entry.is_file())
                self.assertEqual(
                    descriptor["commands"]["session"][:4],
                    ["${python}", "-I", "-S", "-B"],
                )
                if option == "--session-v2":
                    self.assertEqual(descriptor["protocols"]["extension"], 1)
                    self.assertTrue((package / "extension/sdk-files.txt").is_file())
                    command = descriptor["commands"]["package"]
                    self.assertEqual(command[:3], ["${python}", "-I", "-B"])
                    program = command[3].replace("${runtime_dir}", str(package))
                    result = subprocess.run(
                        [
                            sys.executable,
                            *command[1:3],
                            program,
                            "cli",
                            "-c",
                            "import sys; print(sys.executable)",
                        ],
                        capture_output=True,
                        check=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(Path(result.stdout.strip()), Path(sys.executable))
                else:
                    self.assertFalse((package / "extension").exists())
                    self.assertNotIn("extension", descriptor["protocols"])
                with tempfile.TemporaryDirectory(dir="/tmp", prefix="vp2-") as scratch:
                    host = Host(Path(scratch), entry=entry)
                    try:
                        host.send(self.valid["hello"])
                        self.assertEqual(host.read()["value"]["codec"], CODEC)
                        host.send({"id": 2, "op": "shutdown"})
                        self.assertEqual(host.read(), {"id": 2, "value": {}})
                        self.assertIsNone(host.read())
                    finally:
                        host.close()

    def test_cpu_stall_acks_interrupt_but_cannot_claim_reuse(self):
        host = self.host()
        self.evaluate(
            host, 3, 'import sys; sys.stdout.write("entered"); exec("while True: pass")'
        )
        self.assertEqual(host.read()["event"], "output")
        host.send({"id": 4, "op": "interrupt", "eval": 3, "reason": "deadline"})
        self.assertEqual(host.read(), {"id": 4, "value": "accepted"})
        host.process.kill()
        self.assertIsNone(host.read())

    def test_gather_waits_for_both_sibling_terminals_on_failure(self):
        host = self.host()
        self.evaluate(
            host,
            3,
            """
try:
    await gather(demo.say('fail'), demo.say('park'))
except RuntimeError:
    print('caught')
""",
        )
        first, second = host.read(), host.read()
        host.send({"id": first["id"], "error": {"code": "tool", "message": "Failed."}})
        cancel = host.read()
        self.assertEqual(cancel["call"], second["id"])
        self.assertFalse(host.buffer)
        host.control.settimeout(0.1)
        with self.assertRaises(TimeoutError):
            host.control.recv(1, socket.MSG_PEEK)
        host.control.settimeout(4)
        host.send({"id": cancel["id"], "value": "accepted"})
        host.send(
            {
                "id": second["id"],
                "error": {"code": "cancelled", "message": "Cancelled."},
            }
        )
        result, output = self.terminal(host, 3)
        self.assertEqual(output, "caught\n", result)

    def test_socket_and_subprocess_audit(self):
        host = self.host()
        self.evaluate(host, 3, "import socket; socket.socket()")
        result, _ = self.terminal(host, 3)
        self.assertIn("no network access", result["fault"]["message"])
        self.evaluate(host, 4, 'import os; os.system("true")')
        result, _ = self.terminal(host, 4)
        self.assertIn("starting a process is refused", result["fault"]["message"])

    def test_revision_collision_is_atomic_and_aliases_expire(self):
        host = self.host()
        self.evaluate(host, 3, "alias = demo.say; test_name = 7")
        self.terminal(host, 3)
        host.send(
            dict(
                self.valid["configure"],
                id=4,
                revision=2,
                tools=[
                    {
                        "path": ["test_name"],
                        "id": "collision",
                        "params": [],
                    }
                ],
            )
        )
        self.assertEqual(host.read()["error"]["code"], "configure")
        self.evaluate(host, 5, "print(test_name)")
        self.assertEqual(self.terminal(host, 5)[1], "7\n")
        host.send(dict(self.valid["configure"], id=6, revision=2))
        self.assertEqual(host.read(), {"id": 6, "value": {}})
        self.evaluate(host, 7, 'await alias("late")', revision=2)
        self.assertEqual(self.terminal(host, 7)[0]["fault"]["code"], "revision")

    def test_output_is_utf8_bounded_and_terminal_fences_both_streams(self):
        host = self.host(hello=False)
        hello = self.valid["hello"]
        host.send(
            dict(
                hello,
                limits=dict(hello["limits"], output_bytes=10, output_event_bytes=5),
            )
        )
        host.read()
        host.send(self.valid["configure"])
        host.read()
        self.evaluate(
            host, 3, 'import sys; sys.stdout.write("ééé"); sys.stderr.write("hello!")'
        )
        frames = [host.read() for _ in range(4)]
        self.assertEqual(
            [(x["stream"], x["text"]) for x in frames[:3]],
            [
                ("stdout", "éé"),
                ("stdout", "é"),
                ("stderr", "hell"),
            ],
        )
        self.assertEqual(frames[3]["value"]["last_seq"], 3)
        self.assertTrue(frames[3]["value"]["truncated"])

    def test_bad_restore_seal_poisons_generation(self):
        host = self.host()
        token = "0" * 64
        host.send(
            {
                "id": 3,
                "op": "restore",
                "source": {
                    "token": token,
                    "bytes": 1,
                    "sha256": "a" * 64,
                },
                "codec": CODEC,
            }
        )
        with host.accept() as bulk, bulk.makefile("rb") as reader:
            self.assertEqual(reader.readline(), token.encode() + b"\n")
            bulk.sendall(b"x")
            bulk.shutdown(socket.SHUT_WR)
        self.assertEqual(host.read()["error"]["code"], "codec")
        self.assertIsNone(host.read())

    def test_blob_eval_validates_before_running(self):
        host = self.host()
        token = "1" * 64
        source = b'print("bulk")'
        frame = dict(
            self.valid["blob eval"],
            id=3,
            source={
                "blob": {
                    "token": token,
                    "bytes": len(source),
                    "sha256": hashlib.sha256(source).hexdigest(),
                }
            },
        )
        host.send(frame)
        with host.accept() as bulk, bulk.makefile("rb") as reader:
            self.assertEqual(reader.readline(), token.encode() + b"\n")
            bulk.sendall(source)
            bulk.shutdown(socket.SHUT_WR)
        self.assertEqual(self.terminal(host, 3)[1], "bulk\n")

    def test_running_native_thread_does_not_get_reusable_proof(self):
        host = self.host()
        self.evaluate(
            host,
            3,
            "import threading; threading.Thread(target=threading.Event().wait, daemon=True).start()",
        )
        result, _ = self.terminal(host, 3)
        self.assertFalse(result["reusable"])
        self.assertIsNone(host.read())

    def test_loop_close_discards_late_callbacks(self):
        host = self.host()
        self.evaluate(
            host,
            3,
            "import asyncio; asyncio.get_running_loop().call_later(0.03, lambda: print('late'))",
        )
        self.assertTrue(self.terminal(host, 3)[0]["reusable"])
        self.evaluate(host, 4, "await asyncio.sleep(0.05); print('next')")
        self.assertEqual(self.terminal(host, 4)[1], "next\n")
