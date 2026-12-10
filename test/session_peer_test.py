"""Run the direct interpreter against the shared Vis wire fixtures."""

import hashlib
import json
import os
import select
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = Path(
    os.environ.get("VIS_CONTRACT_DIR", ROOT / "target/runtime-upstream/contract")
)
FIXTURES = CONTRACT / "fixtures/runtime-session"
CODEC = {"id": "vis-python-data", "version": 1}
SOCKET_TMP = None if os.name == "nt" else "/tmp"


def fixtures(kind):
    return {
        name: case["frame"]
        for name, case in json.loads(
            (FIXTURES / f"{kind}.json").read_text(encoding="utf-8")
        ).items()
    }


REPLY_DEFS = {
    "hello": "hello_reply",
    "configure": "ack",
    "eval": "eval_reply",
    "interrupt": "cancel_reply",
    "capture": "capture_reply",
    "restore": "ack",
    "shutdown": "ack",
}


def schema_validator():
    from jsonschema import Draft202012Validator, ValidationError, validators
    from referencing import Registry, Resource

    def max_bytes(_validator, size, value, _schema):
        if isinstance(value, str) and len(value.encode("utf-8")) > size:
            yield ValidationError(f"Use at most {size} UTF-8 bytes.")

    schemas = [
        json.loads((CONTRACT / "schema" / name).read_text(encoding="utf-8"))
        for name in ("runtime-session.json", "runtime-package.json", "common.json")
    ]
    registry = Registry().with_resources(
        (schema["$id"], Resource.from_contents(schema)) for schema in schemas
    )
    validator = validators.extend(Draft202012Validator, {"x-vis-max-bytes": max_bytes})

    def check(frame, definition=None):
        uri = schemas[0]["$id"] + (f"#/$defs/{definition}" if definition else "")
        validator({"$ref": uri}, registry=registry).validate(frame)

    return check


class Transport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / "resources/vis-python"))
        try:
            import session_platform
        finally:
            sys.path.pop(0)
        cls.platform = session_platform

    def test_selects_python_unix_socket_when_available(self):
        api = Mock(AF_UNIX=42, SOCK_STREAM=1)
        with patch.object(self.platform, "socket", api):
            sock = self.platform.connect("control")
        api.socket.assert_called_once_with(42, 1)
        sock.settimeout.assert_called_once_with(4)
        sock.connect.assert_called_once_with("control")

    def test_selects_winsock_when_python_lacks_unix_socket(self):
        api = Mock(spec=["socket", "SOCK_STREAM"], SOCK_STREAM=1)
        with (
            patch.object(self.platform, "socket", api),
            patch.object(self.platform, "WINDOWS", True),
            patch.object(self.platform, "_connect_windows") as fallback,
        ):
            sock = self.platform.connect("control")
        api.socket.assert_called_once_with(1, 1)
        fallback.assert_called_once_with(sock, "control")
        sock.connect.assert_not_called()

    def test_control_reset_from_closing_host_is_eof(self):
        sock = Mock()
        sock.recv_into.side_effect = ConnectionResetError(10054, "Connection reset")
        self.assertEqual(self.platform.ControlInput(sock).readinto(bytearray(8)), 0)

    def test_only_fixed_winsock_calls_are_allowed_during_bulk_connect(self):
        platform = object.__new__(self.platform.Platform)
        platform.path = "control"
        platform.policy = Mock()
        platform.policy.local = Mock(bulk=False)
        event = "ctypes.call_function"
        socket_handle = Mock()

        def connect(_path):
            platform.audit(event, (123, ()))
            platform.policy.audit.assert_not_called()
            platform.audit(event, (456, ()))
            platform.policy.audit.assert_called_once_with(event, (456, ()))
            return socket_handle

        with (
            patch.object(self.platform, "_WINSOCK_CALLS", (123,)),
            patch.object(self.platform, "connect", connect),
        ):
            self.assertIs(platform.open_bulk("token"), socket_handle)
            platform.audit(event, (123, ()))
        self.assertEqual(platform.policy.audit.call_count, 2)

    def test_descriptor_enables_session_on_windows(self):
        manifest = ROOT / "package/session/vis-runtime.json"
        descriptor = json.loads(manifest.read_text(encoding="utf-8"))
        for platform in ("windows-x64", "windows-arm64"):
            with self.subTest(platform=platform):
                override = descriptor.get("platforms", {}).get(platform, {})
                self.assertNotIn("session", override.get("unavailable", []))


def bind_listener(path):
    family = getattr(socket, "AF_UNIX", None)
    listener = socket.socket(1 if family is None else family, socket.SOCK_STREAM)
    try:
        listener.settimeout(4)
        if family is None:
            # Python 3.12 on Windows may not expose AF_UNIX address handling.
            import ctypes

            address = struct.pack("=H", 1) + os.fsencode(path) + b"\0"
            winsock = ctypes.WinDLL("ws2_32.dll")
            bind = winsock.bind
            bind.argtypes = (ctypes.c_size_t, ctypes.c_char_p, ctypes.c_int)
            bind.restype = ctypes.c_int
            if bind(listener.fileno(), address, len(address)) != 0:
                raise ctypes.WinError(winsock.WSAGetLastError())
        else:
            listener.bind(str(path))
        listener.listen()
    except BaseException:
        listener.close()
        raise
    return listener


def accept_peer(listener):
    if hasattr(socket, "AF_UNIX"):
        sock, _ = listener.accept()
        return sock

    # Older CPython does not recognize this listener's sockaddr family in accept.
    import ctypes

    if not select.select([listener], [], [], 4)[0]:
        raise TimeoutError("Peer did not connect.")
    winsock = ctypes.WinDLL("ws2_32.dll")
    accept = winsock.accept
    accept.argtypes = (ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p)
    accept.restype = ctypes.c_size_t
    handle = accept(listener.fileno(), None, None)
    if handle == ctypes.c_size_t(-1).value:
        raise ctypes.WinError(winsock.WSAGetLastError())
    try:
        sock = socket.socket(1, socket.SOCK_STREAM, 0, fileno=handle)
    except BaseException:
        socket.close(handle)
        raise
    sock.set_inheritable(False)
    return sock


class Host:
    def __init__(
        self, path, python=sys.executable, entry=None, check=None, prelude=None
    ):
        self.check = check
        self.requests = {}
        self.listener = bind_listener(path / "s")
        package = os.environ.get("VIS_PYTHON_SESSION_PACKAGE")
        root = Path(package).resolve() if package else ROOT / "resources"
        entry = entry or root / "vis-python/session_peer.py"
        command = [python, "-I", "-S", "-B"]
        if prelude:
            command += [
                "-c",
                prelude
                + "\nimport runpy, sys\nsys.argv.pop(0)\nrunpy.run_path(sys.argv[0], run_name='__main__')",
            ]
        self.process = subprocess.Popen(
            [*command, entry, str(path / "s"), str(path)], cwd=path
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
        sock = accept_peer(self.listener)
        sock.settimeout(4)
        return sock

    def send(self, frame):
        if "op" in frame:
            self.requests[frame["id"]] = frame["op"]
        self.control.sendall(json.dumps(frame).encode() + b"\n")

    def read(self):
        while (end := self.buffer.find(b"\n")) < 0:
            try:
                chunk = self.control.recv(65536)
            except ConnectionResetError:
                # Winsock AF_UNIX can reset when the peer process exits.
                chunk = b""
            if not chunk:
                if self.buffer:
                    raise EOFError("Peer closed with an incomplete frame.")
                return None
            self.buffer.extend(chunk)
        line = self.buffer[:end]
        del self.buffer[: end + 1]
        frame = json.loads(line)
        if self.check:
            definition = None
            if "value" in frame or "error" in frame:
                request = self.requests.pop(frame["id"])
                definition = "error_reply" if "error" in frame else REPLY_DEFS[request]
            self.check(frame, definition)
        return frame

    def close(self):
        self.control.close()
        self.listener.close()
        try:
            self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


class SessionPeer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.valid = fixtures("valid")
        cls.invalid = fixtures("invalid")
        cls.check = staticmethod(schema_validator())

    def test_shared_valid_frames_match_the_schema(self):
        cases = json.loads((FIXTURES / "valid.json").read_text(encoding="utf-8"))
        for name, case in cases.items():
            with self.subTest(name=name):
                self.check(case["frame"], case.get("definition"))

    def host(self, *, hello=True, prelude=None):
        temp = tempfile.TemporaryDirectory(prefix="vis-peer-", dir=SOCKET_TMP)
        self.addCleanup(temp.cleanup)
        host = Host(Path(temp.name), check=self.check, prelude=prelude)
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

    @unittest.skipUnless(os.name == "nt", "Windows LPAC startup")
    def test_windows_await_without_network_sockets(self):
        prelude = """
import sys

def deny_network(event, args):
    if event == 'import' and args[0] == '_overlapped':
        raise PermissionError('LPAC does not allow the Winsock probe')
    if event == 'socket.__new__' and args[1] != 1:
        raise PermissionError('LPAC does not allow network sockets')

sys.addaudithook(deny_network)
"""
        host = self.host(prelude=prelude)
        self.evaluate(
            host,
            3,
            """
import asyncio
from threading import Thread
await asyncio.sleep(0.01)
result = []
thread = Thread(target=lambda: result.append(asyncio.run(asyncio.sleep(0, result=42))))
thread.start()
thread.join()
print(*result)
""",
        )
        term, output = self.terminal(host, 3)
        self.assertEqual(term["status"], "ok", term)
        self.assertEqual(output, "42\n")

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

    def test_package_has_only_peer_sources_and_relocatable_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            package = Path(temp) / "package"
            subprocess.run(
                [sys.executable, ROOT / "build-package.py", "macos-arm64", package],
                check=True,
            )
            descriptor = json.loads((package / "vis-runtime.json").read_text())
            self.assertEqual(
                descriptor["version"], (ROOT / "VIS_PYTHON_VERSION").read_text().strip()
            )
            self.assertEqual(descriptor["protocols"], {"session": 2, "extension": 1})
            self.assertEqual(
                descriptor["session"]["state"],
                {
                    "format_id": CODEC["id"],
                    "format_version": CODEC["version"],
                },
            )
            self.assertEqual(
                {entry.name for entry in package.iterdir()},
                {
                    "LICENSE",
                    "extension",
                    "vis-runtime.json",
                    "vis-python",
                },
            )
            self.assertEqual(
                {entry.name for entry in (package / "vis-python").iterdir()},
                {
                    "__pycache__",
                    "session_peer.py",
                    "session_bindings.py",
                    "session_contract.py",
                    "session_eval.py",
                    "session_platform.py",
                    "session_policy.py",
                    "session_processes.py",
                    "session_state.py",
                    "vis_bytecode.py",
                },
            )
            self.assertTrue((package / "extension/sdk-files.txt").is_file())
            package = package.rename(Path(temp) / "relocated")
            sources = package / "vis-python"
            (cache,) = (sources / "__pycache__").glob("session_eval.*.pyc")
            # Keep the checked header intact but make the body unreadable.
            cache.write_bytes(cache.read_bytes()[:16] + b"invalid")
            with tempfile.TemporaryDirectory(
                dir=SOCKET_TMP, prefix="vis-peer-"
            ) as scratch:
                host = Host(
                    Path(scratch), entry=sources / "session_peer.py", check=self.check
                )
                try:
                    host.send(self.valid["hello"])
                    self.assertEqual(host.read()["value"]["codec"], CODEC)
                    host.send(self.valid["configure"])
                    self.assertEqual(host.read(), self.valid["configure ack"])
                    self.evaluate(host, 3, "print('relocated')")
                    self.assertEqual(self.terminal(host, 3)[1], "relocated\n")
                    host.send({"id": 4, "op": "shutdown"})
                    self.assertEqual(host.read(), {"id": 4, "value": {}})
                    self.assertIsNone(host.read())
                finally:
                    host.close()

    def test_sync_loops_interrupt_and_keep_mutations(self):
        for loop in (
            "while True: pass",
            "while True: time.sleep(0.01)",
            "exec('while True: pass')",
        ):
            with self.subTest(loop=loop):
                host = self.host()
                self.evaluate(host, 3, "saved = 7")
                self.assertEqual(self.terminal(host, 3)[0]["status"], "ok")
                self.evaluate(
                    host,
                    4,
                    "import sys, time\nsaved = 9\nsys.stdout.write('entered')\n"
                    f"try:\n    {loop}\nexcept Exception:\n    saved = 0",
                )
                self.assertEqual(host.read()["text"], "entered")
                host.control.settimeout(0.25)
                host.send(self.valid["interrupt"])
                self.assertEqual(host.read(), self.valid["interrupt reply"])
                result = host.read()["value"]
                self.assertEqual(
                    (result["status"], result["reusable"]), ("interrupted", True)
                )
                self.assertEqual(result["last_seq"], 1)
                host.control.settimeout(4)
                self.evaluate(host, 6, "print(saved)")
                self.assertEqual(self.terminal(host, 6)[1], "9\n")

    def test_native_stall_acks_interrupt_without_claiming_reuse(self):
        host = self.host()
        self.evaluate(
            host, 4, "import sys, time; sys.stdout.write('entered'); time.sleep(10)"
        )
        self.assertEqual(host.read()["text"], "entered")
        host.send(self.valid["interrupt"])
        self.assertEqual(host.read(), self.valid["interrupt reply"])
        host.control.settimeout(0.1)
        with self.assertRaises(TimeoutError):
            host.read()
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
            host.control.recv(1)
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
        self.assertIn("shell commands are off", result["fault"]["message"])
        native = (
            'import os; os.startfile("missing.txt")'
            if os.name == "nt"
            else "import os; os.fork()"
        )
        self.evaluate(host, 5, native)
        result, _ = self.terminal(host, 5)
        self.assertIn("starting a process is refused", result["fault"]["message"])
        self.evaluate(
            host, 6, 'import asyncio; await asyncio.create_subprocess_shell("true")'
        )
        result, _ = self.terminal(host, 6)
        self.assertIn("shell commands are off", result["fault"]["message"])

    def shell_host(self):
        host = self.host()

        def param(name):
            return {"name": name, "kind": "positional_or_keyword", "required": True}

        shell = [
            {
                "id": "session.shell",
                "path": ["session", "shell"],
                "params": [param("options")],
            },
            {
                "id": "session.shell_wait",
                "path": ["session", "shell_wait"],
                "params": [param("handles"), param("timeout")],
            },
            {
                "id": "session.shell_operation",
                "path": ["session", "shell_operation"],
                "params": [param("handle"), param("operation"), param("options")],
            },
        ]
        configure = self.valid["configure"]
        host.send(dict(configure, id=4, revision=2, tools=configure["tools"] + shell))
        self.assertEqual(host.read(), {"id": 4, "value": {}})
        return host

    def test_subprocess_runs_as_a_session_shell_task(self):
        host = self.shell_host()
        handle = {"id": "t1", "token": "k"}
        done = {
            "status": "exited",
            "exit": 3,
            "pid": 123,
            "out": "hello\nerror\n",
            "stdout": "hello\n",
            "stderr": "error\n",
            "is_eof": True,
        }
        self.evaluate(
            host,
            5,
            "import subprocess\n"
            "r = subprocess.run(['echo', 'it s'], input='in', capture_output=True, text=True, cwd='w')\n"
            "print(r.returncode, repr(r.stdout), repr(r.stderr))",
            revision=2,
        )
        start = host.read()
        self.assertEqual(start["tool"], "session.shell")
        command = "& 'echo' 'it s'" if os.name == "nt" else "echo 'it s'"
        self.assertEqual(
            start["args"],
            {"options": {"command": command, "cwd": "w", "is_stdin_open": True}},
        )
        host.send(
            {"id": start["id"], "value": dict(handle, snapshot={"status": "running"})}
        )
        send = host.read()
        self.assertEqual(send["tool"], "session.shell_operation")
        self.assertEqual(
            send["args"],
            {
                "handle": handle,
                "operation": "send",
                "options": {"text": "in", "is_enter": False, "is_last": True},
            },
        )
        host.send({"id": send["id"], "value": {}})
        wait = host.read()
        self.assertEqual(wait["tool"], "session.shell_wait")
        self.assertEqual(wait["args"]["handles"], [handle])
        host.send(
            {"id": wait["id"], "value": {"done": [0], "finished": [{"snapshot": done}]}}
        )
        result, output = self.terminal(host, 5)
        self.assertEqual(output, "3 'hello\\n' 'error\\n'\n", result)
        self.evaluate(host, 6, "import os; print(os.system('true'))", revision=2)
        start = host.read()
        self.assertEqual(start["args"], {"options": {"command": "true"}})
        host.send(
            {
                "id": start["id"],
                "value": dict(
                    handle,
                    snapshot=dict(done, exit=0, out="hi\n", stdout="hi\n", stderr=""),
                ),
            }
        )
        result, output = self.terminal(host, 6)
        self.assertEqual(output, "hi\n0\n", result)
        self.evaluate(
            host,
            7,
            "import subprocess; subprocess.call('sleep 9', shell=True)",
            revision=2,
        )
        start = host.read()
        host.send(
            {"id": start["id"], "value": dict(handle, snapshot={"status": "running"})}
        )
        wait = host.read()
        self.assertEqual(wait["tool"], "session.shell_wait")
        host.send(dict(self.valid["interrupt"], id=8, eval=7))
        self.assertEqual(host.read(), {"id": 8, "value": "accepted"})
        stop = host.read()
        self.assertEqual(stop["tool"], "session.shell_operation")
        self.assertEqual(stop["args"]["operation"], "cancel")
        host.send({"id": stop["id"], "value": {}})
        cancel = host.read()
        self.assertEqual((cancel["op"], cancel["call"]), ("invoke_cancel", wait["id"]))
        host.send({"id": cancel["id"], "value": "accepted"})
        host.send(
            {"id": wait["id"], "error": {"code": "cancelled", "message": "Cancelled."}}
        )
        result, _ = self.terminal(host, 7)
        self.assertEqual(result["status"], "interrupted")

    def test_subprocess_live_input_pid_and_logs(self):
        host = self.shell_host()
        handle = {"id": "t1", "token": "k"}
        self.evaluate(
            host,
            5,
            "import subprocess\n"
            "p = subprocess.Popen('command', shell=True, stdin=subprocess.PIPE,\n"
            "                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n"
            "assert p.pid == 123 and p.poll() is None\n"
            "assert p.stdin.write(b'first') == 5\n"
            "p.stdin.close()\n"
            "print(p.stdout.readline(), p.stderr.read(), p.wait())\n",
            revision=2,
        )
        start = host.read()
        self.assertEqual(
            start["args"], {"options": {"command": "command", "is_stdin_open": True}}
        )
        host.send(
            {
                "id": start["id"],
                "value": dict(handle, snapshot={"status": "running", "pid": 123}),
            }
        )
        poll = host.read()
        self.assertEqual(poll["args"], {"handles": [handle], "timeout": 0})
        host.send({"id": poll["id"], "value": {"done": [], "finished": []}})
        for text, last in [("first", False), ("", True)]:
            send = host.read()
            self.assertEqual(
                send["args"],
                {
                    "handle": handle,
                    "operation": "send",
                    "options": {"text": text, "is_enter": False, "is_last": last},
                },
            )
            host.send({"id": send["id"], "value": {}})
        wait = host.read()
        self.assertEqual(wait["tool"], "session.shell_wait")
        done = {
            "status": "exited",
            "exit": 0,
            "pid": 123,
            "stdout": "prev",
            "stderr": "prev",
            "stdout_omitted_chars": 8,
            "stderr_omitted_chars": 8,
        }
        host.send({"id": wait["id"], "value": {"finished": [{"snapshot": done}]}})
        for stream, text in [("stdout", "output\nsecond\n"), ("stderr", "error\n")]:
            logs = host.read()
            self.assertEqual(
                logs["args"],
                {
                    "handle": handle,
                    "operation": "logs",
                    "options": {"stream": stream, "offset": 0, "max_pages": 1_000_000},
                },
            )
            host.send({"id": logs["id"], "value": text})
        result, output = self.terminal(host, 5)
        self.assertEqual(output, "b'output\\n' b'error\\n' 0\n", result)

    def test_subprocess_sinks_and_os_popen(self):
        host = self.shell_host()
        handle = {"id": "t1", "token": "k"}
        self.evaluate(
            host,
            5,
            "import io, os, subprocess as s, sys\n"
            "out, err = io.BytesIO(), io.StringIO()\n"
            "assert s.call('redirect', stdout=out, stderr=err) == 0\n"
            "assert out.getvalue() == b'output\\n' and err.getvalue() == 'error\\n'\n"
            "inherited_out, inherited_err = sys.stdout, sys.stderr\n"
            "sys.stdout, sys.stderr = io.StringIO(), io.StringIO()\n"
            "try:\n"
            "    s.call('inherit')\n"
            "    assert sys.stdout.getvalue() == 'output\\n'\n"
            "    assert sys.stderr.getvalue() == 'error\\n'\n"
            "finally:\n"
            "    sys.stdout, sys.stderr = inherited_out, inherited_err\n"
            "p = s.run('merge', stdout=s.PIPE, stderr=s.STDOUT)\n"
            "assert p.stdout == b'error\\noutput\\n' and p.stderr is None\n"
            "s.run('discard', stdout=s.DEVNULL, stderr=s.DEVNULL)\n"
            "with os.popen('read') as pipe:\n"
            "    assert pipe.read() == 'output\\n'\n"
            "with os.popen('write', 'w') as pipe:\n"
            "    pipe.write('text')\n"
            "print('ok')\n",
            revision=2,
        )
        done = {
            "status": "exited",
            "exit": 0,
            "pid": 123,
            "out": "error\noutput\n",
            "stdout": "output\n",
            "stderr": "error\n",
            "is_eof": True,
        }
        for command in ["redirect", "inherit", "merge", "discard", "read", "write"]:
            start = host.read()
            options = {"command": command}
            if command == "write":
                options["is_stdin_open"] = True
            self.assertEqual(start["args"], {"options": options})
            snap = done
            if command == "read":
                snap = dict(done, stderr="")
            if command == "write":
                snap = {"status": "running", "pid": 123}
            host.send({"id": start["id"], "value": dict(handle, snapshot=snap)})
        for text, last in [("text", False), ("", True)]:
            send = host.read()
            self.assertEqual(
                send["args"]["options"],
                {
                    "text": text,
                    "is_enter": False,
                    "is_last": last,
                },
            )
            host.send({"id": send["id"], "value": {}})
        wait = host.read()
        host.send(
            {
                "id": wait["id"],
                "value": {"finished": [{"snapshot": dict(done, stdout="", stderr="")}]},
            }
        )
        result, output = self.terminal(host, 5)
        self.assertEqual(output, "ok\n", result)

    def test_async_subprocess_streams_and_cancellation(self):
        host = self.shell_host()
        handle = {"id": "t1", "token": "k"}
        self.evaluate(
            host,
            5,
            "import asyncio as a\n"
            "p = await a.create_subprocess_exec('echo', 'it s', stdin=a.subprocess.PIPE,\n"
            "    stdout=a.subprocess.PIPE, stderr=a.subprocess.PIPE)\n"
            "assert p.pid == 123 and p.returncode is None\n"
            "p.stdin.write(b'part')\n"
            "await p.stdin.drain()\n"
            "assert await p.communicate(b'end') == (b'output\\n', b'error\\n')\n"
            "assert p.returncode == await p.wait() == 0\n"
            "p = await a.subprocess.create_subprocess_shell('kill me', stdout=a.subprocess.PIPE)\n"
            "p.terminate()\n"
            "assert await p.stdout.readline() == b'partial\\n'\n"
            "assert await p.wait() == -9\n"
            "print('async ok')\n",
            revision=2,
        )
        for command in [
            "& 'echo' 'it s'" if os.name == "nt" else "echo 'it s'",
            "kill me",
        ]:
            start = host.read()
            self.assertEqual(start["tool"], "session.shell")
            self.assertEqual(start["args"]["options"]["command"], command)
            host.send(
                {
                    "id": start["id"],
                    "value": dict(handle, snapshot={"status": "running", "pid": 123}),
                }
            )
            wait = host.read()
            self.assertEqual(wait["tool"], "session.shell_wait")
            if command == "kill me":
                stop = host.read()
                self.assertEqual(
                    stop["args"],
                    {"handle": handle, "operation": "cancel", "options": {}},
                )
                host.send({"id": stop["id"], "value": True})
                done = {
                    "status": "stopped",
                    "exit": None,
                    "stdout": "partial\n",
                    "stderr": "",
                }
            else:
                for text, last in [("part", False), ("end", True)]:
                    send = host.read()
                    self.assertEqual(
                        send["args"],
                        {
                            "handle": handle,
                            "operation": "send",
                            "options": {
                                "text": text,
                                "is_enter": False,
                                "is_last": last,
                            },
                        },
                    )
                    host.send({"id": send["id"], "value": {}})
                done = {
                    "status": "exited",
                    "exit": 0,
                    "stdout": "output\n",
                    "stderr": "error\n",
                }
            host.send({"id": wait["id"], "value": {"finished": [{"snapshot": done}]}})
        result, output = self.terminal(host, 5)
        self.assertEqual(output, "async ok\n", result)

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
