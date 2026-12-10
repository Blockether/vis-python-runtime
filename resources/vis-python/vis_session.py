"""Local names and call rules for session-package bindings."""

import inspect
import json
import keyword
import re
from types import MappingProxyType, SimpleNamespace

from vis_runtime import VisToolError, _tool_records, host_call


_tools = {}
_slots = set()
_surface_names = None


def binding_names():
    """The globals that the host binds again when it starts a package worker."""
    return _slots | {call._vis_path[0] for call in _tools.values()}


def declared_bindings(namespace):
    """The public callables still bound at their admitted paths."""
    for call in _tools.values():
        path = call._vis_path
        if any(part.startswith("_") for part in path):
            continue
        head, *tail = path
        current = namespace.get(head)
        if tail:
            current = vars(current).get(tail[0]) if type(current) is SimpleNamespace else None
        if current is call._vis_public:
            yield ".".join(path), current


def _protect_bindings(namespace):
    global _surface_names
    if _surface_names is None:
        _surface_names = set(namespace["__vis_protected_names__"])
    namespace["__vis_protected_names__"] = sorted(_surface_names | binding_names())


def _local_name(tool_id):
    name = re.sub(r"[^a-zA-Z0-9_]", "_", tool_id)
    if not name or not name.isidentifier() or keyword.iskeyword(name) or name.startswith("__"):
        raise ValueError("Invalid binding name.")
    return name


def _namespace_path(contract):
    """The `[namespace, member]` path that the host gives a namespaced tool, or None."""
    path = contract.get("path")
    if type(path) is list and len(path) == 2 and all(type(part) is str for part in path):
        return path
    return None


def _binding_path(row):
    tool_id = row["tool"]
    contract = row["contract"]
    if contract.get("declared_signature"):
        parts = tool_id.split("/", 1)
    elif tool_id.startswith("council."):
        parts = tool_id.split(".", 1)
    else:
        parts = _namespace_path(contract) or [tool_id]
    return tuple(_local_name(part) for part in parts)


def _shown_signature(parameters):
    """The signature that doc() shows for a namespaced tool. The host checks the arguments."""
    shown, keyword_only = [], False
    for row in parameters:
        name = row.get("name")
        if not isinstance(name, str) or not name.isidentifier() or keyword.iskeyword(name):
            continue
        if any(parameter.name == name for parameter in shown):
            continue
        default = inspect.Parameter.empty
        if not row.get("required"):
            default = row.get("default")
        elif shown and shown[-1].default is not inspect.Parameter.empty:
            keyword_only = True
        kind = inspect.Parameter.KEYWORD_ONLY if keyword_only else inspect.Parameter.POSITIONAL_OR_KEYWORD
        shown.append(inspect.Parameter(name, kind, default=default))
    return inspect.Signature(shown)


def _namespaced_payload(parameters, args, kwargs, name):
    """Name the positional arguments in declared order. The host checks names, aliases and types."""
    order = [p["name"] for p in parameters if p.get("kind") not in ("var_keyword", "var_positional")]
    if len(args) > len(order):
        raise TypeError(f"{name} takes at most {len(order)} positional arguments.")
    payload = dict(zip(order, args))
    twice = payload.keys() & kwargs.keys()
    if twice:
        raise TypeError(f"{name} got multiple values for {sorted(twice)[0]}.")
    payload.update(kwargs)
    return payload


def _signature(contract):
    parameters = []
    for row in contract.get("parameters", ()):
        kind = getattr(inspect.Parameter, row["kind"].upper())
        default = inspect.Parameter.empty
        if row.get("has_default"):
            default = None if row.get("default_is_none") else Ellipsis
        parameters.append(inspect.Parameter(row["name"], kind, default=default))
    return inspect.Signature(parameters)


def _wrapper(row, namespace):
    tool_id = row["tool"]
    public = row.get("public_contract")
    contract = row["contract"]
    signature = _signature(contract) if contract.get("declared_signature") else None
    parameters = contract.get("parameters", [])
    namespaced = signature is None and _namespace_path(contract) is not None
    names = {p["name"] for p in parameters if p.get("kind") not in ("var_keyword", "var_positional")}
    required = tuple(p["name"] for p in parameters if p.get("required"))
    optional = names.difference(required)
    variadic = any(p.get("kind") == "var_keyword" for p in parameters)

    def encode(*args, **kwargs):
        if _tools.get(tool_id) is not call:
            raise VisToolError("tool_not_bound: The tool is no longer bound.", {"code": "tool_not_bound"})
        if signature is not None:
            payload = dict(signature.bind(*args, **kwargs).arguments)
        elif namespaced:
            payload = _namespaced_payload(parameters, args, kwargs, call.__name__)
        else:
            if len(args) != len(required):
                raise TypeError(f"{call.__name__} needs {len(required)} positional arguments.")
            if set(kwargs).intersection(required) or (not variadic and set(kwargs).difference(optional)):
                raise TypeError(f"Invalid named arguments for {call.__name__}.")
            payload = dict(zip(required, args), **kwargs)
        if not tool_id.startswith("session."):
            payload = _tool_records(payload)
        return json.dumps(payload, allow_nan=False)

    def decode(raw):
        reply = json.loads(raw)
        if "error" in reply:
            fault = reply["error"]
            raise VisToolError(f"{fault['code']}: {fault['message']}", fault)
        value = reply["value"]
        if signature is not None or not tool_id.startswith("session."):
            from vis_records import materialize

            return materialize(value)
        return value

    def call(*args, **kwargs):
        return namespace["__vis_start_bound_call__"](
            tool_id, encode(*args, **kwargs), ".".join(path) if len(path) > 1 else call.__name__, decode, host_call,
        )

    def sync(*args, **kwargs):
        # The Python iterator and SDK protocols still require synchronous hooks.
        return decode(host_call(tool_id, encode(*args, **kwargs)))

    call._vis_sync = sync
    path = _binding_path(row)
    call.__name__ = path[-1]
    if signature is not None:
        call.__signature__ = signature
    elif namespaced:
        call.__signature__ = _shown_signature(parameters)
    if public:
        call.contract = {**public, "name": ".".join(path)}
        if signature is not None:
            call.contract["signature"] = f"{call.contract['name']}{signature}"
    call.__doc__ = row["summary"]
    sequence = public.get("returns", {}).get("sequence_field") if public else None
    if sequence:
        call.__doc__ += (
            f"\n\nSequence over {sequence}: iteration, len(), truth testing, "
            "integer indexing and slicing; string keys read fields."
        )
    return call


def bind_tools(namespace, text):
    __import__("vis_session_services").bind_tools(
        namespace, json.loads(text), _tools, _slots, lambda row: _wrapper(row, namespace), _binding_path,
    )
    namespace["__vis_package_tools__"] = True
    _protect_bindings(namespace)


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def bind_data(namespace, text):
    slots = json.loads(text)
    if "session_mcp_catalogs" in slots:
        __import__("vis_session_coordination").bind_mcp(namespace, _slots, slots.pop("session_mcp_catalogs"))
    values = {_local_name(slot): _freeze(value) for slot, value in slots.items()}
    if len(values) != len(slots) or any(call._vis_path[0] in values for call in _tools.values()):
        raise ValueError("The data slots need distinct local names.")
    namespace.update(values)
    _slots.update(values)
    _protect_bindings(namespace)
