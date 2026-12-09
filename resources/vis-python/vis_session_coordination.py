"""Session, Council, and MCP names built from admitted tools and block facts."""

import builtins
import inspect
from types import SimpleNamespace


# Optional positional arguments of the session readers.
_READERS = {"read-session": "target", "get-session": "target", "list-sessions": "search"}


def wrap(row, invoke):
    """Use the local async calling rule for the session SDK and Council."""
    tool = row["tool"]
    if tool == "session.fold_session":
        def fold_session(key, gist=None):
            return invoke(key, gist=gist)

        fold_session.__doc__ = row["summary"]
        return fold_session
    if tool == "session.mcp_call":
        invoke.__name__ = "__vis_mcp_call__"
        return invoke
    if tool not in _READERS and tool != "main-agent-instructions" and not tool.startswith("council."):
        return None

    required = tuple(p["name"] for p in row["contract"]["parameters"] if p["required"])
    positions = (_READERS[tool],) if tool in _READERS else required

    async def call(*args, **kwargs):
        if len(args) > len(positions) or set(positions[:len(args)]).intersection(kwargs):
            raise TypeError(f"Invalid positional arguments for {tool}.")
        kwargs = dict(zip(positions, args), **kwargs)
        missing = [key for key in required if key not in kwargs]
        if missing:
            raise TypeError(f"Missing arguments for {tool}: {', '.join(missing)}.")
        positional = tuple(kwargs.pop(key) for key in required)
        return invoke(*positional, **kwargs)

    call.__name__ = "_" + invoke.__name__ if tool.startswith("council.") else invoke.__name__
    call.__doc__ = row["summary"]
    if tool.startswith("council."):
        call.__signature__ = inspect.Signature([
            inspect.Parameter(
                p["name"],
                inspect.Parameter.POSITIONAL_OR_KEYWORD if p["required"] else inspect.Parameter.KEYWORD_ONLY,
                default=inspect.Parameter.empty if p["required"] else p.get("default"),
            )
            for p in row["contract"]["parameters"]
        ])
    return call


_council = None


def bind_council(namespace, tools, slots):
    members = {id.split(".", 1)[1]: call._vis_public for id, call in tools.items() if id.startswith("council.")}
    for name, public in members.items():
        tools["council." + name].__signature__ = inspect.signature(public)
    global _council
    if members:
        _council = SimpleNamespace(**members)
        namespace["council"] = _council
        slots.add("council")
    elif _council is not None:
        if namespace.get("council") is _council:
            namespace.pop("council", None)
        slots.discard("council")
        _council = None


class _Member:
    def __init__(self, door, server, name, kind, exact=None):
        self._door = door
        self._server = server
        self._name = name
        self._kind = kind
        self._exact = exact

    def __vis_doc_name__(self):
        return self._name

    async def __call__(self, *args, **kwargs):
        if len(args) > 1 or (args and not isinstance(args[0], dict)):
            raise TypeError(f"{self._name} takes keyword arguments or one dict of arguments.")
        arguments = {**(args[0] if args else {}), **kwargs}
        if self._exact is not None:
            target = ["prompt", self._exact] if self._kind == "prompt" else self._exact
            return self._door(self._server, tool=target, arguments=arguments, exact=True)
        if arguments:
            raise TypeError(f"{self._name} takes no arguments.")
        return self._door(self._server, tool="prompts/list" if self._kind == "prompt" else None)


class _Catalog(_Member):
    def __init__(self, door, server, name, kind, catalogs):
        super().__init__(door, server, name, kind)
        self._catalogs = catalogs

    def _catalog(self):
        return self._catalogs.get(self._kind, {})

    def _member(self, key, *, exact):
        catalog = self._catalog()
        if "error" in catalog:
            raise RuntimeError(catalog["error"])
        if exact:
            if not isinstance(key, str):
                raise TypeError("An MCP name must be a string.")
            found = key if key in catalog.get("signatures", {}) else None
        else:
            found = catalog.get("attributes", {}).get(key)
        if found is None:
            raise (KeyError if exact else AttributeError)(key)
        return _Member(self._door, self._server, f"{self._name}.{key}", self._kind, found)

    def __getitem__(self, key):
        return self._member(key, exact=True)

    def __getattr__(self, key):
        if key.startswith("_"):
            raise AttributeError(key)
        if self._kind == "tool" and key == "prompts":
            return _Catalog(self._door, self._server, self._name + ".prompts", "prompt", self._catalogs)
        return self._member(key, exact=False)

    def __dir__(self):
        return [*(["prompts"] if self._kind == "tool" else []), *self._catalog().get("attributes", {})]

    __iter__ = None


_mcp_names = {}


def bind_mcp(namespace, slots, servers):
    """Replace the previous block's MCP handles without replacing other bindings."""
    door = namespace.get("__vis_mcp_call__")
    names = {}
    if callable(door):
        reserved = (slots - _mcp_names.keys()) | vars(builtins).keys()
        for server, row in servers.items():
            alias = row["python_name"]
            if alias in reserved or alias in names:
                continue
            if alias in namespace and namespace[alias] is not _mcp_names.get(alias):
                continue
            names[alias] = _Catalog(door, server, alias, "tool", row["catalog"])
    for alias, handle in _mcp_names.items():
        if alias not in names and namespace.get(alias) is handle:
            del namespace[alias]
    namespace.update(names)
    slots.difference_update(_mcp_names)
    slots.update(names)
    _mcp_names.clear()
    _mcp_names.update(names)
