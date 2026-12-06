"""Run install-time package operations and the extension role of vis-runtime/1."""

import ast
import asyncio
import inspect
import json
import os
import runpy
import socket
import sys
import tomllib
from importlib.util import module_from_spec, spec_from_file_location
from itertools import count
from pathlib import Path
from threading import get_ident

# Isolated mode excludes the script directory. Import only from the verified runtime.
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from vis_extension_access import AccessRequests, active_access
    from vis_extension_dependencies import (
        Fault,
        activate_dependencies,
        dependency_inputs,
        prepare_dependencies,
    )
    from vis_extension_discovery import discover_loose, loose_entry
finally:
    sys.path.pop(0)


def configure_tls(request):
    guest = Path(__file__).resolve().parent / "vis-python"
    sys.path.insert(0, str(guest))
    try:
        import tls_policy
    finally:
        sys.path.pop(0)
    tls_policy.configure(request.get("limits", {}).get("settings", {}).get("tls_strict") is not False)


MAX_SOURCE = 1024 * 1024
MAX_FRAME = 48 * 1024 * 1024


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
        dependencies, _, _ = dependency_inputs(request["root"])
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


def _loose_build_globals():
    host = json.loads(os.environ.get("VIS_HOST_BUILD", "{}"))
    descriptor = Path(__file__).with_name("vis-runtime.json")
    runtime = json.loads(descriptor.read_bytes())
    return {
        "VIS_VERSION": host.get("version"),
        "VIS_SHA_RELEASE": host.get("revision"),
        "VIS_PYTHON_SDK_VERSION": host.get("sdk_version"),
        "VIS_PYTHON_RUNTIME_VERSION": runtime["version"],
    }


def load_module(path, display_path=None):
    filename = display_path or path
    spec = spec_from_file_location("__vis_extension__", filename)
    module = module_from_spec(spec)
    if display_path is not None:
        vars(module).update(_loose_build_globals())
    sys.modules[spec.name] = module
    exec(compile(source(path), str(filename), "exec"), vars(module))
    return module


class Extension:
    def __init__(self):
        self.ready = False
        self.bind_started = False
        self.backend = None
        self.owner = None
        self.tools = None
        self.callbacks = {}
        self.package = None
        self.discovered = None
        self.access_requests = None

    def bind(self, request):
        declaration = request["declaration"]
        if request.get("origin") == "discovered":
            if request.get("access_requests") is True:
                self.access_requests = AccessRequests()
            path = loose_entry(request["package_dir"], request["implementation"], entry_file)
            source_dir = request.get("source_dir")
            loose = self.discovered or discover_loose(path, load_module, source_dir)
            if (
                loose.path != path
                or loose.source_dir != source_dir
                or loose.declaration != declaration
            ):
                raise Fault("discovery-changed", "Rediscover the extension before binding it.")
            return loose.bind(self)
        if self.discovered is not None:
            raise Fault("invalid-entry", "Bind a discovered extension with its discovery origin.")
        path = entry_file(request["package_dir"], request["implementation"])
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
        package = (
            PackageBindings(declaration)
            if declaration.get("contract_version") == 2
            else None
        )
        token = current.set(package)
        try:
            module = load_module(path)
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
            if name == "view_event":
                settle(self.backend.view_action(name, request["arguments"]))
                return None
            if name not in self.callbacks:
                raise Fault("unknown-target", "Select a bound callback.")
            if name.startswith("app_actions/"):
                settle(self.backend.view_action(name, request["arguments"]))
                return None
            return invoke_callback(self.callbacks[name], request, host_call)
        if request["kind"] != "tool" or name not in self.tools:
            raise Fault("unknown-target", "Select a bound tool.")
        from blockether.vis._extension_bindings import tool_arguments
        from blockether.vis._records import encode, encode_plain

        arguments = request["arguments"]
        if self.discovered is not None:
            return encode(settle(self.discovered.call(name, arguments)))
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
            configure_tls(request)
            self.ready = True
            return {
                "protocol_version": 1,
                "capabilities": [
                    "call_owned_input", "call_owned_bus", "discover",
                    "input_validators", "view_events",
                ],
            }
        if operation in {"cancel", "stop"}:
            return None
        if (
            self.ready
            and operation == "discover"
            and not self.bind_started
            and self.discovered is None
        ):
            path = loose_entry(request["package_dir"], request["entry"], entry_file)
            self.discovered = discover_loose(path, load_module, request.get("source_dir"))
            return {"declaration": self.discovered.declaration}
        if self.ready and operation == "bind" and not self.bind_started:
            self.bind_started = True
            return self.bind(request)
        if self.tools is not None and operation == "call":
            with (
                self.backend.activate(self.owner, request, host_call),
                active_access(self.access_requests, self.owner, request.get("call"), host_call),
            ):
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
        from blockether.vis._backend._runtime_extension_calls import (
            Cancelled,
            service_reply,
        )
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
    if operation == "cli":
        run_cli = runpy.run_path(str(Path(__file__).with_name("vis_standalone_cli.py")))["run"]
        raise SystemExit(run_cli(sys.argv[2:]))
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
