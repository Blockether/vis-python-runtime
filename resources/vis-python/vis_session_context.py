"""Bind the host session view and its root paths in this worker."""

import builtins
import json
from pathlib import Path

from vis_session import _local_name, _slots


_names = set()


def bind(namespace, text):
    data = json.loads(text)
    paths = {row["name"]: Path(row["path"]) for row in data["filesystem_roots"]}
    for name in paths:
        if _local_name(name) != name or name == "session":
            raise ValueError("Invalid root name.")
    paths["session"] = namespace["__vis_typed_result__"](data["session"])
    names = set(paths)
    protected = set(namespace.get("__vis_protected_names__", ()))
    if (names - _names) & (namespace.keys() | protected | set(vars(builtins))):
        raise ValueError("The context and root names must be distinct.")
    for name in _names - names:
        namespace.pop(name, None)
    namespace.update(paths)
    namespace["__vis_protected_names__"] = sorted((protected - _names) | names)
    _slots.difference_update(_names)
    _slots.update(names)
    _names.clear()
    _names.update(names)
