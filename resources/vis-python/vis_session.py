"""Local names and call rules for session-package bindings."""

import inspect
import json
import keyword
import re
from types import MappingProxyType, SimpleNamespace

from vis_runtime import VisToolError, host_call


_tools = {}
_slots = set()
_surface_names = None


def binding_names():
    """The globals that the host binds again when it starts a package worker."""
    return _slots | {call._vis_path[0] for call in _tools.values()}


def declared_bindings(namespace):
    """The admitted callables with a declared Python signature that a block can reach."""
    for call in _tools.values():
        if not hasattr(call, "__signature__"):
            continue
        head, *tail = call._vis_path
        current = namespace.get(head)
        if tail:
            current = vars(current).get(tail[0]) if type(current) is SimpleNamespace else None
        if current is call._vis_public:
            yield ".".join(call._vis_path), call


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


def _binding_path(row):
    tool_id = row["tool"]
    parts = tool_id.split("/", 1) if row["contract"].get("declared_signature") else [tool_id]
    return tuple(_local_name(part) for part in parts)


def _signature(contract):
    parameters = []
    for row in contract.get("parameters", ()):
        kind = getattr(inspect.Parameter, row["kind"].upper())
        default = inspect.Parameter.empty
        if row.get("has_default"):
            default = None if row.get("default_is_none") else Ellipsis
        parameters.append(inspect.Parameter(row["name"], kind, default=default))
    return inspect.Signature(parameters)


def _wrapper(row):
    tool_id = row["tool"]
    public = row.get("public_contract")
    contract = row["contract"]
    signature = _signature(contract) if contract.get("declared_signature") else None
    parameters = contract.get("parameters", [])
    names = {p["name"] for p in parameters if p.get("kind") not in ("var_keyword", "var_positional")}
    required = tuple(p["name"] for p in parameters if p.get("required"))
    optional = names.difference(required)
    variadic = any(p.get("kind") == "var_keyword" for p in parameters)

    def call(*args, **kwargs):
        if _tools.get(tool_id) is not call:
            raise VisToolError("tool_not_bound: The tool is no longer bound.", {"code": "tool_not_bound"})
        if signature is not None:
            payload = dict(signature.bind(*args, **kwargs).arguments)
        else:
            if len(args) != len(required):
                raise TypeError(f"{call.__name__} needs {len(required)} positional arguments.")
            if set(kwargs).intersection(required) or (not variadic and set(kwargs).difference(optional)):
                raise TypeError(f"Invalid named arguments for {call.__name__}.")
            payload = dict(zip(required, args), **kwargs)
        reply = json.loads(host_call(tool_id, json.dumps(payload, allow_nan=False)))
        if "error" in reply:
            fault = reply["error"]
            raise VisToolError(f"{fault['code']}: {fault['message']}", fault)
        value = reply["value"]
        if signature is not None:
            from vis_records import materialize

            return materialize(value)
        return value

    path = _binding_path(row)
    call.__name__ = path[-1]
    if signature is not None:
        call.__signature__ = signature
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
    __import__("vis_session_services").bind_tools(namespace, json.loads(text), _tools, _slots, _wrapper, _binding_path)
    __import__("vis_session_coordination").bind_council(namespace, _tools, _slots)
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
