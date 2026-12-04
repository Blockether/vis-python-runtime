"""Run offline package operations and the extension role of vis-runtime/1."""

import ast
import json
from pathlib import Path
import socket
import sys


MAX_SOURCE = 1024 * 1024
MAX_FRAME = 48 * 1024 * 1024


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
    if declaration.get("groups"):
        raise Fault("unsupported", "This peer binds top-level tools only.")
    return {tool["id"]: tool for tool in declaration.get("tools", [])}


def check_source(path, declaration):
    # Inspect declarations without executing module code or evaluating annotations.
    tree = ast.parse(source(path), filename=str(path))
    names = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    return [f"Define the declared tool {name} as a top-level function."
            for name in declared_tools(declaration) if name not in names][:256]


def package_operation(operation, request):
    implementation = request["implementation"]
    if operation == "inspect":
        try:
            path = entry_file(request["root"], implementation)
            problems = check_source(path, request["declaration"])
        except (Fault, OSError, SyntaxError, ValueError) as error:
            problems = [error_message(error)]
        return {"problems": problems}
    if operation == "files":
        entry_file(request["root"], implementation)
        return {"paths": [implementation]}
    if operation == "prepare":
        entry_file(request["snapshot"], implementation)
        return {"prepared": {}, "artifacts": []}
    raise Fault("unknown-operation", "Select inspect, files, or prepare.")


def error_message(error):
    return (str(error).strip() or type(error).__name__)[:4096]


def error_reply(error):
    return {"code": getattr(error, "code", "extension-error"), "message": error_message(error)}


class Extension:
    def __init__(self):
        self.ready = False
        self.tools = None

    def bind(self, request):
        path = entry_file(request["package_dir"], request["implementation"])
        declaration = request["declaration"]
        problems = check_source(path, declaration)
        if problems:
            raise Fault("missing-tool", problems[0])
        namespace = {"__name__": "__vis_extension__", "__file__": str(path)}
        exec(compile(source(path), str(path), "exec"), namespace)
        tools = {}
        for name, tool in declared_tools(declaration).items():
            handler = namespace.get(name)
            if not callable(handler):
                raise Fault("missing-tool", f"Bind the declared tool {name} to a callable.")
            tools[name] = (handler, tool.get("parameters", []))
        self.tools = tools
        return {"bound": list(tools)}

    def call(self, request):
        name = request["target"]
        if request["kind"] != "tool" or name not in self.tools:
            raise Fault("unknown-target", "Select a bound tool.")
        handler, parameters = self.tools[name]
        arguments = request["arguments"]
        positional = []
        optional = {}
        for parameter in parameters:
            key = parameter["name"]
            if parameter.get("required"):
                positional.append(arguments[key])
            elif key in arguments:
                optional[key] = arguments[key]
        return handler(*positional, **optional)

    def dispatch(self, request):
        operation = request["op"]
        if operation == "hello":
            if self.ready or request["protocol_version"] != 1 or request["role"] != "extension":
                raise Fault("protocol-mismatch", "Use vis-runtime/1 with the extension role.")
            self.ready = True
            return {"protocol_version": 1, "capabilities": []}
        if operation == "stop":
            return None
        if self.ready and operation == "bind" and self.tools is None:
            return self.bind(request)
        if self.tools is not None and operation == "call":
            return self.call(request)
        raise Fault("unsupported", "This operation is not available in this worker state.")


def encode(value):
    frame = json.dumps(value, allow_nan=False).encode("utf-8") + b"\n"
    if len(frame) > MAX_FRAME:
        raise Fault("frame-limit", "Reduce the result size.")
    return frame


def serve(address):
    extension = Extension()
    with socket.socket(socket.AF_UNIX) as control:
        control.connect(address)
        with control.makefile("rb") as stream:
            while line := stream.readline(MAX_FRAME + 1):
                if len(line) > MAX_FRAME or not line.endswith(b"\n"):
                    return
                request = json.loads(line)
                frame_id = request["id"]
                try:
                    reply = encode({"id": frame_id, "value": extension.dispatch(request)})
                except Exception as error:
                    reply = encode({"id": frame_id, "error": error_reply(error)})
                control.sendall(reply)
                if request["op"] == "stop":
                    return


def main():
    operation = sys.argv[1]
    if operation == "worker":
        serve(sys.argv[2])
        return
    try:
        reply = encode({"ok": True, **package_operation(operation, json.load(sys.stdin))})
    except Exception as error:
        reply = encode({"ok": False, "error": error_reply(error)})
    sys.stdout.buffer.write(reply)


if __name__ == "__main__":
    main()
