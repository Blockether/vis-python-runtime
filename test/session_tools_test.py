"""Exercise the session's tool wrappers against the reverse RPC protocol."""

import subprocess
import sys
from pathlib import Path

GUEST = Path(__file__).resolve().parents[1] / "resources" / "vis-python"


def test_bound_tools_await_gather_cancel_and_report_missing_await():
    program = r"""
import asyncio
import json
from inspect import isawaitable

import vis_runtime
import vis_session

calls = []
replies = {}

def host_call(operation, payload):
    calls.append(operation)
    if operation == "__vis_rpc_start__":
        request = json.loads(payload)
        args = json.loads(request["payload"])
        ident = str(len(calls))
        if request["tool"] == "session.grep":
            value = {"op": "grep", "items": [args["query"]]}
            replies[ident] = {"value": value}
        else:
            assert request["tool"] == "example.echo"
            if args["text"] == "refuse":
                replies[ident] = {"error": {"code": "refused", "message": "Fixture refusal"}}
            else:
                value = {"__vis_object__": "Echo", "__vis_attrs__": {"text": args["text"]}}
                replies[ident] = {"value": value}
        return ident
    reply = replies.pop(payload)
    if operation == "__vis_rpc_cancel__":
        return ""
    assert operation == "__vis_rpc_take__"
    return json.dumps(reply)

vis_session.host_call = host_call
namespace = {"isawaitable": isawaitable}
vis_runtime.install(namespace)
namespace["__vis_loop_factory__"] = asyncio.new_event_loop
rows = [
    {"tool": "example.echo", "summary": "Echo.", "contract": {
        "path": ["example", "echo"], "parameters": [{"name": "text"}],
    }},
    {"tool": "session.grep", "summary": "Find.", "contract": {"parameters": [{"name": "query"}]}},
]
vis_session.bind_tools(namespace, json.dumps([rows, []]))
run = namespace["__vis_run_async__"]
run('''import asyncio
first = grep(query="one")
assert isawaitable(first)
a, b = await asyncio.gather(first, example.echo("two"))
assert ((await a)["items"][0], b.text) == ("one", "two")
try:
    await example.echo("refuse")
except RuntimeError as err:
    assert type(err).__name__ == "VisToolError" and err.vis_data["code"] == "refused"
else:
    raise AssertionError("Expected a tool error")
task = asyncio.create_task(example.echo("cancel"))
assert task.cancel()
try:
    await task
except asyncio.CancelledError:
    pass
else:
    raise AssertionError("Expected cancellation")
''')
assert calls == [
    "__vis_rpc_start__", "__vis_rpc_start__", "__vis_rpc_take__", "__vis_rpc_take__",
    "__vis_rpc_start__", "__vis_rpc_take__", "__vis_rpc_start__", "__vis_rpc_cancel__",
], calls
try:
    run('requests = []\n\nrequests.append(grep(query="lost"))')
except RuntimeError as err:
    assert str(err) == "grep(...) at line 3 was not awaited; write await grep(...)"
else:
    raise AssertionError("Expected missing-await error")
assert not replies and calls[-1] == "__vis_rpc_cancel__"
try:
    run('value = grep(query="inline")["items"]')
except RuntimeError as err:
    assert str(err) == "grep(...) at line 1 was not awaited; write await grep(...)"
else:
    raise AssertionError("Expected missing-await error on inline use")
assert not replies and calls[-1] == "__vis_rpc_cancel__"
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]);\n" + program, str(GUEST)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_shipped_code_relocates_and_falls_back(tmp_path):
    program = r"""
import importlib.util
import marshal
import os
import pathlib
import subprocess
import sys
import types

os.environ.pop("VIS_CODE_PYTHONS", None)
os.environ.pop("VIS_PYTHON_SANDBOX_MODULE", None)
root = pathlib.Path(sys.argv[1])
package = pathlib.Path(sys.argv[2]) / "package"
sources = package / "vis-python"
subprocess.run([sys.executable, "-I", "-B", root / "scripts/stage-session-data.py",
                "--guest-sources", package], check=True)
sys.path.insert(0, str(sources))
spec = importlib.util.spec_from_file_location("build_package", root / "build-package.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)
build.ship_guest_code(package)

import vis_runtime

origin = sources / "async_runtime.py"
cache, = (sources / vis_runtime.SHIPPED_CODE).glob("*.bin")
pyc = pathlib.Path(importlib.util.cache_from_source(str(sources / "vis_runtime.py")))
assert int.from_bytes(pyc.read_bytes()[4:8], "little") == 3  # Checked hash.
compile_module = vis_runtime._compile_module
compiles = []
def track(*args):
    compiles.append(args[0])
    return compile_module(*args)
vis_runtime._compile_module = track

def check_filenames(code):
    assert code.co_filename == str(origin), code.co_filename
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            check_filenames(const)

check_filenames(vis_runtime.sandbox_code())
assert not compiles
vis_runtime._MODULE_CODE.clear()
for count, body in enumerate((b"not bytecode", marshal.dumps(None)), 1):
    cache.write_bytes(body)
    check_filenames(vis_runtime.sandbox_code())
    assert compiles == ["async_runtime"] * count
    vis_runtime._MODULE_CODE.clear()
pyc.write_bytes(pyc.read_bytes()[:16])
build.ship_guest_code(package)
with origin.open("ab") as file:
    file.write(b"\n# source changed\n")
check_filenames(vis_runtime.sandbox_code())
assert compiles == ["async_runtime"] * 3

# The extension peer also imports the shipped Python caches.
for source, body in [(sources / "tls_policy.py", b""),
                     (package / "sdk/blockether/vis/__init__.py", marshal.dumps(None))]:
    cached = pathlib.Path(importlib.util.cache_from_source(str(source)))
    cached.write_bytes(cached.read_bytes()[:16] + body)
subprocess.run([sys.executable, "-I", "-B", "-c", '''
import runpy
import sys
from pathlib import Path
root = Path(sys.argv[1])
peer = runpy.run_path(str(root / 'vis_extension_peer.py'))
peer['configure_tls']({})
sys.path.insert(0, str(root / 'sdk'))
from blockether import vis
assert vis.__file__ == str(root / 'sdk/blockether/vis/__init__.py')
''', package], check=True)
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", program, str(GUEST.parents[1]), str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_shipping_skips_interpreters_below_312(tmp_path, monkeypatch, capsys):
    """An old packaging Python, such as Xcode's 3.9, gets no bytecode and no failure."""
    if sys.platform == "win32":
        import pytest

        pytest.skip("The fake interpreter is a POSIX shell script.")
    import importlib.util

    old = tmp_path / "python3.9"
    old.write_text('#!/bin/sh\ncase "$*" in *version_info*) echo "3 9";; *) exit 3;; esac\n')
    old.chmod(0o755)
    spec = importlib.util.spec_from_file_location("build_package", GUEST.parents[1] / "build-package.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    monkeypatch.setattr(sys, "executable", str(old))
    monkeypatch.setenv("VIS_CODE_PYTHONS", str(old))
    build.ship_guest_code(tmp_path)
    assert "3.9" in capsys.readouterr().err
