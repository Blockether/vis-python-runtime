"""Exercise the session's tool wrappers against the reverse RPC protocol."""

import subprocess
import sys
from pathlib import Path

GUEST = Path(__file__).resolve().parents[1] / "resources" / "vis-python"


def _run_guest(program):
    """Run isolated guest code with no package worker or real host."""
    result = subprocess.run(
        [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]);\n" + program, str(GUEST)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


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
assert await task.cancel()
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
assert "requests" not in namespace
try:
    run('value = grep(query="inline")["items"]')
except RuntimeError as err:
    assert str(err) == "grep(...) at line 1 was not awaited; write await grep(...)"
else:
    raise AssertionError("Expected missing-await error on inline use")
assert not replies and calls[-1] == "__vis_rpc_cancel__"
try:
    run('lost = grep(query="assigned")\nalias = lost')
except RuntimeError as err:
    assert str(err) == "grep(...) at line 1 was not awaited; write await grep(...)"
else:
    raise AssertionError("Expected missing-await error on assignment")
assert "lost" not in namespace and "alias" not in namespace
assert not replies and calls[-1] == "__vis_rpc_cancel__"
"""
    _run_guest(program)


def test_page_shell_and_council_handles_use_async_transport():
    _run_guest(r"""
import asyncio
import json
from inspect import isawaitable

import vis_runtime
import vis_session

calls = []
replies = {}

def page(text, more=False, *, shell=False):
    return {"__vis_page__": {
        "text": text, "next_offset": 1,
        "next": {"door": "page_next", "token": "test"} if more else None,
        "all": {"door": "page_all", "token": "test"},
        "data": {"op": "_shell_logs", "id": "shell", "out": text} if shell else {},
    }}

running = {"id": "shell", "status": "running", "out": "", "exit": None}
finished = {**running, "status": "exited", "out": "hello", "exit": 0}

def row(snapshot):
    return {"id": "shell", "name": "fixture", "token": "unique", "display": "", "snapshot": snapshot}

def host_call(operation, payload):
    if operation != "__vis_rpc_start__":
        assert operation in ("__vis_rpc_take__", "__vis_rpc_cancel__"), operation
        calls.append((operation, payload))
        reply = replies.pop(payload)
        return json.dumps(reply) if operation == "__vis_rpc_take__" else ""
    request = json.loads(payload)
    tool = request["tool"]
    args = json.loads(request["payload"])
    calls.append(("start", tool))
    ident = str(len(calls))
    if tool == "session.show":
        value = page("one", True)
    elif tool == "session.page":
        request = args["request"]
        door = request["door"]
        if door == "page_next":
            value = page("two")
        elif door == "page_all":
            assert request["max_pages"] == 2
            value = page("both")
        else:
            assert door == "page_pages" and request["max_pages"] == 2
            value = [page("two")]
    elif tool == "session.shell":
        value = row(running)
    elif tool == "session.shell_operation":
        verb = args["operation"]
        value = {"logs": page("hello", shell=True), "snapshot": row(finished),
                 "cancel": True, "send": None}[verb]
    elif tool == "session.shell_wait":
        assert args["timeout"] == 2
        value = {"done": [0], "pending": [], "finished": [row(finished)]}
    else:
        assert tool == "session.council_task_operation", tool
        assert args["requests"][0]["handle"] == {"id": "attempt", "token": "unique"}
        verb = args["operation"]
        if verb == "restore":
            value = [attempt_row]
        elif verb == "await":
            value = [{"state": "succeeded", "value": "answer"} for request in args["requests"]]
        else:
            value = [{"status": "running"} if verb == "record" else True]
    replies[ident] = {"value": value}
    return ident

vis_session.host_call = host_call
namespace = {"isawaitable": isawaitable}
vis_runtime.install(namespace)
namespace["__vis_loop_factory__"] = asyncio.new_event_loop
contracts = {
    "show": ("path",), "page": ("request",), "shell": ("options",),
    "shell_operation": ("handle", "operation", "options"), "shell_wait": ("handles", "timeout"),
    "council_task_operation": ("operation", "requests"),
}
rows = [{"tool": "session." + name, "summary": name, "contract": {"parameters": [
    *({"name": field, "required": True} for field in params), {"name": "kw", "kind": "var_keyword"},
]}} for name, params in contracts.items()]
vis_session.bind_tools(namespace, json.dumps([rows, []]))
attempt_row = {"kind": "subagent", "id": "attempt", "name": "fixture", "child_id": "child",
               "child_session_id": "child-session", "restore_key": "unique"}
namespace["attempt"] = namespace["__vis_restore_host_task__"]("attempt", "unique", "fixture")
assert not replies and calls[0] == ("start", "session.council_task_operation")
calls.clear()
run = namespace["__vis_run_async__"]
run('''import asyncio
page = await show("a.txt")
try:
    next(page)
except TypeError as error:
    assert "await anext(page, None)" in str(error)
else:
    raise AssertionError("next(page) must not read the host")
all_pages = page.all(max_pages=2)
next_page = anext(page, None)
assert isawaitable(all_pages) and isawaitable(next_page)
combined, following = await gather(all_pages, next_page)
assert combined == "both" and following == "two" and await anext(following, None) is None
assert [p async for p in page.pages(2)] == ["one", "two"]
shell = globals().get("bash") or globals()["powershell"]
sh = await shell("echo hello", background=True)
assert await sh.type("abc") is sh
logs, record = await gather(sh.logs(), attempt.record())
assert logs.out == "hello" and record.status == "running"
assert await anext(logs, None) is None
assert await attempt.cancel()
assert await asyncio.wait([attempt], timeout=2) == ({attempt}, set())
assert await attempt.result() == "answer"
assert await sh.cancel()
assert (await sh.snapshot()).out == "hello"
assert await sh.done()
assert (await sh.result()).exit == 0
assert await wait(sh, timeout=2) == ({sh}, set())

''')
assert not replies
pages = [("start", "session.page")] * 2
assert calls[2:4] == pages and all(op == "__vis_rpc_take__" for op, _ in calls[4:6]), calls
last = len(calls)
try:
    run('lost = sh.logs()')
except RuntimeError as err:
    assert str(err) == "sh.logs(...) at line 1 was not awaited; write await sh.logs(...)"
else:
    raise AssertionError("Expected missing-await error on a handle method")
assert "lost" not in namespace
assert not replies and calls[last][0] == "start" and calls[-1][0] == "__vis_rpc_cancel__"
""")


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


def test_anext_with_default_starts_one_host_read_while_the_reply_is_pending():
    _run_guest(r"""
import asyncio
import json

import vis_runtime
import vis_session

starts = []
waits = {}

def page(text, more):
    return {"__vis_page__": {
        "text": text, "next_offset": 1,
        "next": {"door": "page_next", "token": "test"} if more else None,
        "all": {"door": "page_all", "token": "test"}, "data": {},
    }}

def host_call(operation, payload):
    if operation == "__vis_rpc_start__":
        request = json.loads(payload)
        starts.append(request["tool"])
        ident = str(len(starts))
        first = request["tool"] == "session.show"
        # A live host answers a page read only after a few takes.
        waits[ident] = [None, None, {"value": page("one" if first else "two", first)}]
        return ident
    if operation == "__vis_rpc_cancel__":
        return ""
    reply = waits[payload].pop(0)
    return "" if reply is None else json.dumps(reply)

vis_session.host_call = host_call
namespace = {}
vis_runtime.install(namespace)
namespace["__vis_loop_factory__"] = asyncio.new_event_loop
rows = [{"tool": "session." + name, "summary": name, "contract": {"parameters": [
    {"name": field, "required": True}, {"name": "kw", "kind": "var_keyword"},
]}} for name, field in (("show", "path"), ("page", "request"))]
vis_session.bind_tools(namespace, json.dumps([rows, []]))
namespace["__vis_run_async__"]('''
page = await show("a.txt")
following = await anext(page, None)
assert following == "two", following
assert await anext(following, None) is None
assert await anext(following, "end") == "end"
try:
    await anext(following)
except StopAsyncIteration:
    pass
else:
    raise AssertionError("anext without a default must raise at the end")
''')
assert starts == ["session.show", "session.page"], starts
""")
