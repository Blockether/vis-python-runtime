"""Configure thin Python stubs; the host owns dispatch and schemas."""

import asyncio
import builtins
import inspect
import keyword
import unicodedata
from types import SimpleNamespace

_MISSING = object()
RESERVED = {"gather", "vis_context", "__builtins__", "__name__"}
KINDS = {
    key: getattr(inspect.Parameter, key.upper())
    for key in (
        "positional_only",
        "positional_or_keyword",
        "var_positional",
        "keyword_only",
        "var_keyword",
    )
}


class InvokeFuture(asyncio.Future):
    def __init__(self, loop):
        super().__init__(loop=loop)
        self.drained = loop.create_future()


async def gather(*awaitables):
    """Await work in argument order; on failure cancel and drain siblings."""
    tasks = []
    try:
        for item in awaitables:
            tasks.append(asyncio.ensure_future(item))
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(
            *(
                asyncio.shield(task.drained)
                for task in tasks
                if isinstance(task, InvokeFuture)
            )
        )
        raise


def name(part):
    part = unicodedata.normalize("NFKC", part.replace("-", "_"))
    if not part.isidentifier() or keyword.iskeyword(part) or part.startswith("__"):
        raise ValueError(f"Not a Python binding name: {part!r}.")
    return part


def stub(tool, revision, invoke):
    params = []
    wire_names = {}
    for spec in tool["params"]:
        python_name = name(spec["name"])
        kind = KINDS[spec["kind"]]
        default = inspect.Parameter.empty
        if not spec["required"] and kind not in (kind.VAR_POSITIONAL, kind.VAR_KEYWORD):
            default = _MISSING
        params.append(inspect.Parameter(python_name, kind, default=default))
        wire_names[python_name] = spec["name"]
    signature = inspect.Signature(params)

    def call(*args, **kwargs):
        bound = signature.bind_partial(*args, **kwargs)
        return invoke(
            revision, tool["id"], {wire_names[k]: v for k, v in bound.arguments.items()}
        )

    call.__signature__ = signature
    call.__name__ = name(tool["path"][-1])
    call.__doc__ = tool.get("doc", "")
    return call


def build(tools, revision, invoke, existing):
    """Build the whole tree before touching the namespace."""
    roots = {}
    ids = set()
    for tool in tools:
        path = [name(part) for part in tool["path"]]
        if path[0] in RESERVED or path[0] in existing or hasattr(builtins, path[0]):
            raise ValueError(f"Binding collides with {path[0]!r}.")
        if tool["id"] in ids:
            raise ValueError(f"Duplicate tool ID: {tool['id']!r}.")
        ids.add(tool["id"])
        scope = roots
        for part in path[:-1]:
            space = scope.setdefault(part, SimpleNamespace())
            if type(space) is not SimpleNamespace:
                raise ValueError(f"Binding collides with {part!r}.")
            scope = vars(space)
        if path[-1] in scope:
            raise ValueError(f"Binding collides with {path[-1]!r}.")
        scope[path[-1]] = stub(tool, revision, invoke)
    return roots
