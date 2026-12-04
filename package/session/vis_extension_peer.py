"""Run offline package operations and the extension role of vis-runtime/1."""

import ast
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

MAX_SOURCE = 1024 * 1024
MAX_FRAME = 48 * 1024 * 1024
LOCK = "requirements.lock"
WHEELS = "wheelhouse"
SITE = "deps"
LOCK_ROW = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*==[A-Za-z0-9][A-Za-z0-9._+!-]*"
                      r"(?:[ \t]+--hash=sha256:[a-f0-9]{64})+", re.ASCII)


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
            dependency_inputs(request["root"])
        except (Fault, OSError, SyntaxError, ValueError) as error:
            problems = [error_message(error)]
        return {"problems": problems}
    if operation == "files":
        entry_file(request["root"], implementation)
        paths, _ = dependency_inputs(request["root"])
        return {"paths": [implementation, *paths]}
    if operation == "prepare":
        entry_file(request["snapshot"], implementation)
        return prepare_dependencies(request)
    raise Fault("unknown-operation", "Select inspect, files, or prepare.")


def error_message(error):
    return (str(error).strip() or type(error).__name__)[:4096]


def error_reply(error):
    return {"code": getattr(error, "code", "extension-error"), "message": error_message(error)}


class Extension:
    def __init__(self):
        self.ready = False
        self.bind_started = False
        self.tools = None

    def bind(self, request):
        path = entry_file(request["package_dir"], request["implementation"])
        declaration = request["declaration"]
        problems = check_source(path, declaration)
        if problems:
            raise Fault("missing-tool", problems[0])
        activate_dependencies(request)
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
        if self.ready and operation == "bind" and not self.bind_started:
            self.bind_started = True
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
