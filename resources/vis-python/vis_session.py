"""Local names and call rules for session-package bindings."""

import json
import keyword
import re
from types import MappingProxyType

from vis_runtime import VisToolError, host_call


_tools = {}
_slots = set()
_surface_names = None


def binding_names():
    """The globals that the host binds again when it starts a package worker."""
    return _slots | {call.__name__ for call in _tools.values()}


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


def _wrapper(row):
    tool_id = row["tool"]
    parameters = row["contract"].get("parameters", [])
    names = {p["name"] for p in parameters if p.get("kind") not in ("var_keyword", "var_positional")}
    required = tuple(p["name"] for p in parameters if p.get("required"))
    optional = names.difference(required)
    variadic = any(p.get("kind") == "var_keyword" for p in parameters)

    def call(*args, **kwargs):
        if _tools.get(tool_id) is not call:
            raise VisToolError("tool_not_bound: The tool is no longer bound.", {"code": "tool_not_bound"})
        if len(args) != len(required):
            raise TypeError(f"{call.__name__} needs {len(required)} positional arguments.")
        if set(kwargs).intersection(required) or (not variadic and set(kwargs).difference(optional)):
            raise TypeError(f"Invalid named arguments for {call.__name__}.")
        payload = dict(zip(required, args), **kwargs)
        reply = json.loads(host_call(tool_id, json.dumps(payload, allow_nan=False)))
        if "error" in reply:
            fault = reply["error"]
            raise VisToolError(f"{fault['code']}: {fault['message']}", fault)
        return reply["value"]

    call.__name__ = _local_name(tool_id)
    call.__doc__ = row["summary"]
    return call


def bind_tools(namespace, text):
    add, remove = json.loads(text)
    staged = {tool_id: call for tool_id, call in _tools.items() if tool_id not in remove}
    staged.update((row["tool"], _wrapper(row)) for row in add)
    names = {call.__name__: call for call in staged.values()}
    if len(names) != len(staged) or _slots.intersection(names):
        raise ValueError("The tools need distinct local names.")
    for call in _tools.values():
        if call.__name__ not in names and namespace.get(call.__name__) is call:
            del namespace[call.__name__]
    namespace.update(names)
    _tools.clear()
    _tools.update(staged)
    _protect_bindings(namespace)


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def bind_data(namespace, text):
    slots = json.loads(text)
    values = {_local_name(slot): _freeze(value) for slot, value in slots.items()}
    if len(values) != len(slots) or any(call.__name__ in values for call in _tools.values()):
        raise ValueError("The data slots need distinct local names.")
    namespace.update(values)
    _slots.update(values)
    _protect_bindings(namespace)
