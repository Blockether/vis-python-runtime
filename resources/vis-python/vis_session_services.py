"""Local session shims. The host checks paths, stores artifacts and owns page cursors."""

import base64
import builtins
import io
from os import fspath
from types import SimpleNamespace

import vis_session_discovery
import vis_session_shell


def _wire(value):
    if isinstance(value, (tuple, list)):
        return [_wire(item) for item in value]
    if isinstance(value, dict):
        return {key: _wire(item) for key, item in value.items()}
    if hasattr(type(value), "__fspath__"):
        return fspath(value)
    return value


def _edit_value(value):
    if type(value) in (tuple, list):
        return [_edit_value(item) for item in value]
    if type(value) in (str, int, bool) or value is None:
        return value
    return False


def _attachment_row(row):
    return {key.replace("-", "_"): value for key, value in row.items()}


def _attachment_value(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"base64": base64.b64encode(value).decode("ascii")}
    if hasattr(value, "savefig"):
        out = io.BytesIO()
        value.savefig(out, format="png")
        return {"base64": base64.b64encode(out.getvalue()).decode("ascii"), "filename": "figure.png"}
    if all(hasattr(value, name) for name in ("save", "mode", "size")):
        out = io.BytesIO()
        value.save(out, format="PNG")
        return {"base64": base64.b64encode(out.getvalue()).decode("ascii"), "filename": "image.png"}
    path = fspath(value)
    if not isinstance(path, str):
        raise TypeError("attach: give a file path or bytes.")
    return path


def wrap(namespace, row, invoke):
    """Use a local shim for an admitted service; leave ordinary bindings alone."""
    if (task_binding := __import__("vis_session_council").wrap(namespace, row, invoke)) is not None:
        return task_binding
    coordination = __import__("vis_session_coordination").wrap(row, invoke)
    if coordination is not None:
        return coordination
    service = row["tool"].removeprefix("session.")
    if row["tool"] == service:
        return invoke

    def check(value):
        fault = value.get("__vis_file_error__") if isinstance(value, dict) else None
        if fault:
            raise getattr(builtins, fault["kind"], ValueError)(fault["message"])
        return value

    def reply(*args, **kwargs):
        return invoke(*_wire(args), **_wire(kwargs)).map(check)

    def sync(*args, **kwargs):
        return check(invoke._vis_sync(*_wire(args), **_wire(kwargs)))

    reply._vis_sync = sync
    if (shell := vis_session_shell.wrap(namespace, service, reply)) is not None:
        return shell

    def page(*args, **kwargs):
        return reply(*args, **kwargs).map(namespace["__vis_as_result__"])

    def read_session(session_id=None, **options):
        if isinstance(session_id, dict):
            return page(**session_id, **options)
        if session_id is not None:
            options["session_id"] = session_id
        return page(**options)

    def ls(paths=None, *args, **kwargs):
        if len(args) > 2:
            raise TypeError("ls takes at most three positional arguments.")
        for key, val in zip(("depth", "is_hidden"), args):
            if key in kwargs:
                raise TypeError(f"ls got multiple values for {key}.")
            kwargs[key] = val
        return reply(paths=paths, options=kwargs).map(
            lambda result: result if isinstance(result, list) else namespace["__vis_as_result__"](result)
        )

    def show(path, start=1, end=None, *, limit=250):
        return page(fspath(path), start=_edit_value(start), end=_edit_value(end), limit=_edit_value(limit))

    def edit(path, old, new=None):
        return reply(fspath(path), _edit_value(old), new=_edit_value(new)).map(
            lambda result: namespace["__VisResultStr__"](result["value"])
        )

    def grep(*args, **kwargs):
        if len(args) > 1 or (args and not isinstance(args[0], dict)):
            raise TypeError("grep takes named options or one options dict.")
        return page(**{**(args[0] if args else {}), **kwargs})

    def attach(source=None, filename=None, kind=None, media_type=None, label=None, audience="both", **aliases):
        options = dict(filename=filename, kind=kind, media_type=media_type, label=label, audience=audience)
        for alias in ("path", "file", "src"):
            if alias in aliases:
                if source is not None:
                    raise TypeError("attach: source named twice - pass one.")
                source = aliases.pop(alias)
        if source is None:
            raise TypeError("attach: give a file path or bytes.")
        if "audience" in aliases:
            raise TypeError("attach: audience named twice - pass one.")
        sdk = namespace.get("__vis_package_sdk__")
        if sdk is not None and sdk.is_app(source):
            return sdk.attach(source, {**options, **aliases}, invoke=reply)
        encoded = _attachment_value(source)
        if isinstance(encoded, dict) and len(encoded["base64"]) > 1_048_576:
            raise ValueError("attach: the package wire limit was exceeded. Attach a file under the session root by path.")
        def attached(result):
            if result["__vis_print__"] is not None:
                print(result["__vis_print__"])
            return result["value"]

        return reply(encoded, options={**options, **aliases}).map(attached)

    def list_attachments(name=None):
        return reply(filename=name).map(lambda rows: [_attachment_row(row) for row in rows])

    def attachment(target, version=None):
        if isinstance(target, dict):
            target = {key: target[key] for key in ("id", "filename") if key in target}
        return reply(target, version=version)

    def get_attachment(target, version=None):
        return attachment(target, version).map(_attachment_row)

    def read_attachment(target, version=None):
        return attachment(target, version).map(lambda data: base64.b64decode(data, validate=True))

    def show_attachment(target, version=None):
        return attachment(target, version).map(
            lambda row: dict(zip(("id", "filename", "media_type", "size"), row, strict=True))
        )

    def doc(facts, target, live=None):
        return reply(facts, target, live=live)

    if service == "doc":
        return vis_session_discovery.bindings(namespace, doc, None)["doc"]
    if service == "apropos":
        return vis_session_discovery.bindings(namespace, None, reply)["apropos"]

    wrappers = {
        "read_session": read_session, "ls": ls, "show": show, "edit": edit, "grep": grep, "page": reply,
        "attach": attach, "list_attachments": list_attachments, "get_attachment": get_attachment,
        "read_attachment": read_attachment, "show_attachment": show_attachment,
    }
    wrapper = wrappers.get(service)
    if wrapper is None:
        return invoke
    wrapper.__name__ = "__vis_page_call__" if service == "page" else service
    wrapper.__doc__ = row["summary"]
    return wrapper


def _public_names(tools):
    names, groups = {}, {}
    for call in tools.values():
        head, *tail = call._vis_path
        members, name = (groups.setdefault(head, {}), tail[0]) if tail else (names, head)
        if name in members:
            raise ValueError("The tools need distinct local names.")
        members[name] = call._vis_public
    if names.keys() & groups.keys():
        raise ValueError("A tool and a group need distinct local names.")
    names.update((name, SimpleNamespace(**members)) for name, members in groups.items())
    return names


def bind_tools(namespace, changes, tools, slots, make_tool, binding_path):
    """Publish the local forms of the admitted tools as one update."""
    add, remove = changes
    staged = {tool_id: call for tool_id, call in tools.items() if tool_id not in remove}
    for row in add:
        invoke = make_tool(row)
        public = wrap(namespace, row, invoke)
        invoke.__name__ = public.__name__
        invoke._vis_public = public
        path = binding_path(row)
        invoke._vis_path = path if len(path) > 1 else (public.__name__,)
        staged[row["tool"]] = invoke
    names = _public_names(staged)
    if slots.intersection(names):
        raise ValueError("The tools need distinct local names.")
    for call in tools.values():
        head, *tail = call._vis_path
        current = namespace.get(head)
        if head not in names and (
            current is call._vis_public
            or (tail and type(current) is SimpleNamespace and vars(current).get(tail[0]) is call._vis_public)
        ):
            del namespace[head]
    namespace.update(names)
    tools.clear()
    tools.update(staged)
