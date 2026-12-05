"""Run offline package operations and the extension role of vis-runtime/1."""

import ast
import asyncio
import inspect
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import tomllib
from importlib.util import module_from_spec, spec_from_file_location
from itertools import count
from pathlib import Path
from threading import get_ident

MAX_SOURCE = 1024 * 1024
MAX_FRAME = 48 * 1024 * 1024
LOCK = "requirements.lock"
WHEELS = "wheelhouse"
SITE = "deps"
LOCK_ROW = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_.-]*==[A-Za-z0-9][A-Za-z0-9._+!-]*"
    r"(?:[ \t]+--hash=sha256:[a-f0-9]{64})+",
    re.ASCII,
)


class Fault(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def entry_file(root, implementation):
    root = Path(root).resolve(strict=True)
    locator = Path(implementation)
    if "#" in implementation or locator.suffix != ".py":
        raise Fault("invalid-entry", "Select a .py entry without a fragment.")
    if locator.is_absolute() or ".." in locator.parts:
        raise Fault("invalid-entry", "Select a file inside the extension package.")
    path = (root / locator).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise Fault("invalid-entry", "Add the entry file inside the extension package.")
    return path


def source(path):
    with path.open("rb") as stream:
        code = stream.read(MAX_SOURCE + 1)
    if len(code) > MAX_SOURCE:
        raise Fault("invalid-entry", "Reduce the entry file to 1 MiB or less.")
    return code


def declared_tools(declaration):
    return {tool["id"]: tool for tool in declaration.get("tools", [])}


def check_source(path, declaration):
    # Imports can supply an SDK declaration or a factory. Only check the simple
    # function case here; bind checks every actual handler before publication.
    tree = ast.parse(source(path), filename=str(path))
    if any(isinstance(node, (ast.Import, ast.ImportFrom)) for node in ast.walk(tree)):
        return []
    names = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    return [
        f"Define the declared tool {name} as a top-level function."
        for name in declared_tools(declaration)
        if name not in names
    ][:256]


def source_paths(root):
    project = root / "pyproject.toml"
    if not os.path.lexists(project):
        return []
    if project.is_symlink() or not project.is_file():
        raise Fault(
            "invalid-entry",
            "Use a regular pyproject.toml inside the extension package.",
        )
    metadata = tomllib.loads(source(project).decode("utf-8"))
    tool = metadata.get("tool", {})
    vis = tool.get("vis", {}) if isinstance(tool, dict) else None
    if not isinstance(vis, dict):
        raise Fault("invalid-entry", "Use a table for tool.vis in pyproject.toml.")
    paths = vis.get("source_paths", [])
    if not isinstance(paths, list) or len(paths) > 16:
        raise Fault(
            "invalid-entry", "Give at most 16 directories in tool.vis.source_paths."
        )
    for value in paths:
        if not isinstance(value, str):
            raise Fault(
                "invalid-entry", "Give relative directories in tool.vis.source_paths."
            )
        path = Path(value)
        resolved = (root / path).resolve()
        if (
            path.is_absolute()
            or ".." in path.parts
            or resolved == root
            or not resolved.is_relative_to(root)
            or not resolved.is_dir()
        ):
            raise Fault(
                "invalid-entry", "Use source directories inside the extension package."
            )
    return paths


async def await_result(value):
    return await value


def settle(value):
    if inspect.isawaitable(value):
        return asyncio.run(await_result(value))
    return value


def dependency_inputs(root):
    root = Path(root).resolve(strict=True)
    lock = root / LOCK
    wheels = root / WHEELS
    if not os.path.lexists(lock) and not os.path.lexists(wheels):
        return [], []
    if lock.is_symlink() or not lock.is_file() or wheels.is_symlink() or not wheels.is_dir():
        raise Fault("invalid-lock", f"Supply {LOCK} and {WHEELS}/ without links.")
    with lock.open("rb") as stream:
        data = stream.read(MAX_SOURCE + 1)
    if len(data) > MAX_SOURCE:
        raise Fault("invalid-lock", f"Reduce {LOCK} to 1 MiB or less.")
    try:
        text = data.decode("utf-8").replace("\r\n", "\n").replace("\\\n", "")
    except UnicodeError as error:
        raise Fault("invalid-lock", f"Save {LOCK} as UTF-8.") from error
    rows = [line.strip() for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")]
    if not rows or any(not LOCK_ROW.fullmatch(row) for row in rows):
        raise Fault("invalid-lock", f"Use only name==version and SHA-256 hashes in {LOCK}.")
    # Admit only flat wheel inputs; the host checks their size and copies them.
    paths = [LOCK]
    for wheel in wheels.iterdir():
        if len(paths) >= 4095:
            raise Fault("invalid-lock", f"Use at most 4094 wheels in {WHEELS}/.")
        if wheel.is_symlink() or not wheel.is_file() or wheel.suffix != ".whl":
            raise Fault("invalid-lock", f"Add only regular .whl files to {WHEELS}/.")
        paths.append(f"{WHEELS}/{wheel.name}")
    if len(paths) == 1:
        raise Fault("invalid-lock", f"Add the locked wheels to {WHEELS}/.")
    return sorted(paths), rows


def prepare_dependencies(request):
    snapshot = Path(request["snapshot"]).resolve(strict=True)
    _, rows = dependency_inputs(snapshot)
    if not rows:
        return {"prepared": {}, "artifacts": []}
    target = Path(request["out_dir"]).resolve(strict=True) / SITE
    cache = Path(request["cache_dir"]).resolve(strict=True)
    interpreter = Path(sys.executable)
    uv = interpreter.with_name("uv") if os.name != "nt" else interpreter.parent / "Scripts/uv.exe"
    with tempfile.TemporaryDirectory(dir=cache) as work:
        # Do not read user configuration, inherited uv options or a shared cache.
        environment = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR")
                       if key in os.environ}
        environment.update(TMPDIR=work, TEMP=work, TMP=work, HOME=work, USERPROFILE=work)
        lock = Path(work) / LOCK
        lock.write_text("\n".join(rows) + "\n", encoding="utf-8")
        target.mkdir()
        try:
            subprocess.run(
                [str(uv), "pip", "install", "--python", str(interpreter),
                 "--offline", "--no-index", "--no-config", "--no-python-downloads",
                 "--no-cache", "--no-build", "--link-mode", "copy", "--require-hashes",
                 "--no-deps", "--find-links", str(snapshot / WHEELS),
                 "--requirements", str(lock), "--target", str(target)],
                env=environment, cwd=work, stdin=subprocess.DEVNULL, stdout=sys.stderr,
                check=True, timeout=90)
            # uv can generate command wrappers with the install interpreter path.
            # This artifact supplies imports, not executables or site hooks.
            for name in ("bin", "Scripts"):
                scripts = target / name
                if scripts.is_dir() and not scripts.is_symlink():
                    shutil.rmtree(scripts)
            for path in target.rglob("*"):
                if path.is_symlink() or path.suffix.lower() in {".pth", ".egg-link"}:
                    raise Fault("invalid-wheel", "Use wheels without links or site path hooks.")
        except (OSError, subprocess.SubprocessError) as error:
            raise Fault("wheel-install", "Supply compatible wheels with the hashes in requirements.lock.") from error
    return {"prepared": {"site": SITE}, "artifacts": [SITE]}


def activate_dependencies(request):
    prepared = request.get("prepared", {})
    root = Path(request["package_dir"]).resolve(strict=True)
    if prepared == {} and not (root / LOCK).exists():
        return
    if prepared != {"site": SITE}:
        raise Fault("invalid-artifact", "Prepare the extension package again.")
    site = root / SITE
    if site.is_symlink() or not site.is_dir():
        raise Fault("invalid-artifact", "Restore the prepared dependency artifact.")
    # This process binds once. Imports remain private to this worker.
    sys.path.insert(0, str(site))


def package_operation(operation, request):
    implementation = request["implementation"]
    if operation == "inspect":
        try:
            path = entry_file(request["root"], implementation)
            problems = check_source(path, request["declaration"])
            source_paths(Path(request["root"]).resolve(strict=True))
            dependency_inputs(request["root"])
        except (Fault, OSError, SyntaxError, ValueError) as error:
            problems = [error_message(error)]
        return {"problems": problems}
    if operation == "files":
        entry_file(request["root"], implementation)
        paths = source_paths(Path(request["root"]).resolve(strict=True))
        files = (
            [implementation, "pyproject.toml", *paths] if paths else [implementation]
        )
        dependencies, _ = dependency_inputs(request["root"])
        return {"paths": list(dict.fromkeys([*files, *dependencies]))}
    if operation == "prepare":
        entry_file(request["snapshot"], implementation)
        return prepare_dependencies(request)
    raise Fault("unknown-operation", "Select inspect, files, or prepare.")


def error_message(error):
    return (str(error).strip() or type(error).__name__)[:4096]


def error_reply(error):
    return {
        "code": getattr(error, "code", "extension-error"),
        "message": error_message(error),
    }


class Extension:
    def __init__(self):
        self.ready = False
        self.bind_started = False
        self.backend = None
        self.owner = None
        self.tools = None
        self.callbacks = {}
        self.package = None

    def bind(self, request):
        path = entry_file(request["package_dir"], request["implementation"])
        declaration = request["declaration"]
        self.owner = declaration.get("name")
        problems = check_source(path, declaration)
        if problems:
            raise Fault("missing-tool", problems[0])
        root = Path(request["package_dir"]).resolve(strict=True)
        paths = source_paths(root)
        activate_dependencies(request)
        sys.path.insert(0, str(Path(__file__).resolve().with_name("sdk")))
        from blockether.vis._backend._extension_services import ServiceBackend
        from blockether.vis._declare import discover
        from blockether.vis._extension_bindings import PackageBindings, current
        from blockether.vis._logging import install as install_logging
        from blockether.vis.errors import ExtensionNotFound

        self.backend = ServiceBackend()
        install_logging()

        # Keep the bundled SDK ahead of admitted package import roots.
        sys.path[1:1] = [str(path.parent), *(str(root / name) for name in paths)]
        spec = spec_from_file_location("__vis_extension__", path)
        module = module_from_spec(spec)
        sys.modules[spec.name] = module
        package = (
            PackageBindings(declaration)
            if declaration.get("contract_version") == 2
            else None
        )
        token = current.set(package)
        try:
            exec(compile(source(path), str(path), "exec"), vars(module))
            try:
                sdk_extension = discover(module)
            except ExtensionNotFound:
                sdk_extension = None
        finally:
            current.reset(token)
        if sdk_extension is not None:
            if package is None or sdk_extension._package is not package:
                raise Fault(
                    "missing-tool", "Bind the declared package with Extension()."
                )
            _, handlers = sdk_extension._declaration()
            reply = sdk_extension._bind_reply()
            tools = dict.fromkeys(package.tool_targets())
            callbacks = {
                target: handlers[cid]
                for cid, target in package.targets.items()
                if cid in handlers and target not in tools
            }
            self.backend.bind_view_actions(callbacks)
            self.package, self.tools, self.callbacks = package, tools, callbacks
            return reply
        if declaration.get("groups"):
            raise Fault(
                "missing-tool", "Expose the declared tool groups with Extension()."
            )
        tools = {}
        for name, tool in declared_tools(declaration).items():
            handler = vars(module).get(name)
            if not callable(handler):
                raise Fault(
                    "missing-tool", f"Bind the declared tool {name} to a callable."
                )
            tools[name] = (handler, tool.get("parameters", []))
        self.tools = tools
        return {"bound": list(tools)}

    def call(self, request, host_call):
        name = request["target"]
        if request["kind"] == "callback":
            if name not in self.callbacks:
                raise Fault("unknown-target", "Select a bound callback.")
            if name.startswith("app_actions/"):
                settle(self.backend.view_action(name, request["arguments"]))
                return None
            return invoke_callback(self.callbacks[name], request, host_call)
        if request["kind"] != "tool" or name not in self.tools:
            raise Fault("unknown-target", "Select a bound tool.")
        from blockether.vis._extension_bindings import tool_arguments
        from blockether.vis._records import encode_plain

        arguments = request["arguments"]
        if self.package is not None:
            return encode_plain(settle(self.package.invoke_tool(name, arguments)))
        handler, parameters = self.tools[name]
        args, kwargs = tool_arguments(name, parameters, arguments)
        return settle(handler(*args, **kwargs))

    def dispatch(self, request, host_call):
        operation = request["op"]
        if operation == "hello":
            if (
                self.ready
                or request["protocol_version"] != 1
                or request["role"] != "extension"
            ):
                raise Fault(
                    "protocol-mismatch", "Use vis-runtime/1 with the extension role."
                )
            self.ready = True
            return {"protocol_version": 1, "capabilities": []}
        if operation in {"cancel", "stop"}:
            return None
        if self.ready and operation == "bind" and not self.bind_started:
            self.bind_started = True
            return self.bind(request)
        if self.tools is not None and operation == "call":
            with self.backend.activate(self.owner, request, host_call):
                return self.call(request, host_call)
        raise Fault(
            "unsupported", "This operation is not available in this worker state."
        )


def invoke_callback(handler, request, host_call):
    """Adapt a declared callback's object payload to the SDK signature."""
    from blockether.vis._records import encode_plain
    from blockether.vis._symbols import _call_arguments

    target = request["target"]
    payload = request["arguments"]
    section, _, tail = target.partition("/")
    slot = tail.rsplit("/", 1)[-1]
    active = True
    owner = get_ident()

    def printer(message):
        if not active or get_ident() != owner:
            raise Fault("inactive-call", "Provider output needs an active sign-in call.")
        return host_call(request["call"], "provider-auth-print", str(message))

    if section == "providers":
        args = [printer] if slot == "auth_fn" else payload["args"]
    elif section == "settings":
        fields = {
            "read": ("root",),
            "write": ("root", "value"),
            "on_change": ("old", "new", "scope"),
        }[slot]
        args = [payload[key] for key in fields]
    else:
        args = [payload]
    try:
        positional, named = _call_arguments(handler, args, {})
        return encode_plain(settle(handler(*positional, **named)))
    finally:
        active = False


def encode(value):
    frame = json.dumps(value, allow_nan=False).encode("utf-8") + b"\n"
    if len(frame) > MAX_FRAME:
        raise Fault("frame-limit", "Reduce the result size.")
    return frame


def read_frame(stream):
    line = stream.readline(MAX_FRAME + 1)
    if len(line) > MAX_FRAME or not line.endswith(b"\n"):
        return None
    return json.loads(line)


def serve(address):
    sys.path.insert(0, str(Path(__file__).resolve().with_name("sdk")))
    try:
        from blockether.vis._backend._runtime_extension_calls import Cancelled, service_reply
    finally:
        sys.path.pop(0)

    extension = Extension()
    active = []
    with socket.socket(socket.AF_UNIX) as control:
        control.connect(address)
        with control.makefile("rb") as stream:
            ids = count(1)

            def read():
                return read_frame(stream)

            def send(frame):
                control.sendall(encode(frame))

            def host_call(call, service, payload):
                frame_id = next(ids)
                send({
                    "id": frame_id,
                    "op": "host_call",
                    "call": call,
                    "service": service,
                    "payload": payload,
                })
                return service_reply(frame_id, read, send, dispatch, active, Fault)

            def dispatch(request):
                frame_id = request["id"]
                calling = request["op"] == "call"
                call = request.get("call")
                if calling:
                    active.append(call)
                try:
                    send({"id": frame_id, "value": extension.dispatch(request, host_call)})
                except Cancelled as error:
                    if error.call != call:
                        raise
                    send({
                        "id": frame_id,
                        "error": {"code": "cancelled", "message": "The host cancelled this call."},
                    })
                except Exception as error:
                    send({"id": frame_id, "error": error_reply(error)})
                finally:
                    if calling:
                        active.pop()

            while (request := read()) is not None:
                dispatch(request)
                if request["op"] == "stop":
                    return


def main():
    operation = sys.argv[1]
    if operation == "worker":
        serve(sys.argv[2])
        return
    try:
        reply = encode(
            {"ok": True, **package_operation(operation, json.load(sys.stdin))}
        )
    except Exception as error:
        reply = encode({"ok": False, "error": error_reply(error)})
    sys.stdout.buffer.write(reply)


if __name__ == "__main__":
    main()
