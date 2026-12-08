"""The sandbox runtime, the module CPython IMPORTS.

The host does not interpolate the runtime into a string and execute it. It puts
this directory on ``sys.path`` and imports, which is what an interpreter with a
real filesystem and a real import system is for: compilation is cached in
``__pycache__``, a traceback names a file and a line, and a session that only
needs part of the runtime pays for that part.

``install`` is the per-SESSION step. Starting the interpreter happens once per
process; a session is a namespace, and every session calls ``install`` on its
own globals to receive the runtime's public names.

The runtime body is ``resources/vis-python/async_runtime.py`` in this package
and reaches the interpreter as a source root.
"""

import ast
import builtins
import contextlib
import dataclasses
import functools
import gc
import importlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import _thread
import threading
import time
import types
import warnings

import vis_code
import vis_error_hint

#: Module that carries the sandbox runtime. Overridable so a port can point at
#: the module in its new home without a code change.
SANDBOX_MODULE = os.environ.get("VIS_PYTHON_SANDBOX_MODULE", "async_runtime")

#: Module that staples the stdlib conveniences a block may use without importing
#: them (`json.dumps`, `Path`, `re`). It installs itself onto builtins when
#: executed, so importing it once per PROCESS equips every session.
AUTO_IMPORTS_MODULE = "auto_imports"

_MODULE_CODE = {}
_OWNED_MODULES = {}
_MODULE_LOADS = {}
_MODULE_LOCK = threading.RLock()

#: Name of the `builtins` module in the sandbox runtime. Its `__vis_` prefix
#: also makes `__vis_pin_runtime__` keep it in `builtins`.
_BUILTINS_ALIAS = "__vis_builtins__"

#: Builtins that the compiler treats by name: zero-argument `super()` needs it.
_COMPILER_NAMES = frozenset({"super"})

_CALLABLE_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_SCOPES = (*_CALLABLE_SCOPES, ast.ClassDef, *_COMPREHENSIONS)


def _inner_nodes(node):
    """The children of scope `node` that run in its own scope."""
    if isinstance(node, ast.Lambda):
        return [node.body]
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return list(node.body)
    first, *rest = node.generators
    tail = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
    return [first.target, *first.ifs, *rest, *tail]


def _outer_nodes(node):
    """The children of scope `node` that run in the enclosing scope."""
    if isinstance(node, _COMPREHENSIONS):
        return [node.generators[0].iter]
    inner = {id(child) for child in _inner_nodes(node)}
    outer = [c for c in ast.iter_child_nodes(node) if id(c) not in inner]
    if isinstance(node, _CALLABLE_SCOPES):
        args = node.args
        params = [
            *args.posonlyargs,
            *args.args,
            *args.kwonlyargs,
            args.vararg,
            args.kwarg,
        ]
        outer = [c for c in outer if c is not args]
        outer += [d for d in (*args.defaults, *args.kw_defaults) if d is not None]
        outer += [
            p.annotation for p in params if p is not None and p.annotation is not None
        ]
    return outer


def _bindings(nodes):
    """The names that `nodes` bind in their own scope, without nested scopes."""
    names = set()
    stack = list(nodes)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            names.add(node.id)
        elif isinstance(node, ast.alias):
            names.add((node.asname or node.name).split(".")[0])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
            names.update([node.name] if node.name else [])
        elif isinstance(node, ast.MatchMapping):
            names.update([node.rest] if node.rest else [])
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
        stack.extend(
            _outer_nodes(node)
            if isinstance(node, _SCOPES)
            else ast.iter_child_nodes(node)
        )
    return names


def _own_bindings(node):
    """The names that scope `node` binds, its parameters included."""
    names = _bindings(_inner_nodes(node))
    if isinstance(node, _CALLABLE_SCOPES):
        args = node.args
        params = [
            *args.posonlyargs,
            *args.args,
            *args.kwonlyargs,
            args.vararg,
            args.kwarg,
        ]
        names.update(p.arg for p in params if p is not None)
    return names


def _pin_builtin_reads(tree):
    """Make the runtime read each builtin that it never binds from `builtins`.

    The runtime runs INSIDE the session globals. A block global `set = Path(...)`
    therefore replaced `set` in every runtime function, and each later block and
    host call failed with "'PosixPath' object is not callable". After this
    rewrite, a session variable can have any builtin name, and the runtime still
    gets the real builtin. A name that a visible scope binds keeps its plain read.
    Answers how many reads the rewrite changed.
    """
    real = {
        name
        for name, value in vars(builtins).items()
        if not name.startswith("_")
        and name not in _COMPILER_NAMES
        and getattr(value, "__module__", None) == "builtins"
    }
    module = _bindings(tree.body)
    # A `global` statement or a walrus target can bind a module name from anywhere.
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            module.update(node.names)
        elif isinstance(node, ast.NamedExpr):
            module.add(node.target.id)
    count = 0

    def visit(node, chain):
        nonlocal count
        if isinstance(node, ast.Name):
            if (
                isinstance(node.ctx, ast.Load)
                and node.id in real
                and not any(node.id in names for _, names in chain)
            ):
                count += 1
                alias = ast.Name(id=_BUILTINS_ALIAS, ctx=ast.Load())
                return ast.copy_location(
                    ast.Attribute(
                        value=ast.copy_location(alias, node),
                        attr=node.id,
                        ctx=ast.Load(),
                    ),
                    node,
                )
            return node
        inner = set()
        nested = chain
        if isinstance(node, _SCOPES):
            inner = {id(child) for child in _inner_nodes(node)}
            # Class names are visible only to the class body itself.
            kind = "class" if isinstance(node, ast.ClassDef) else "function"
            nested = [s for s in chain if s[0] != "class"] + [
                (kind, _own_bindings(node))
            ]
            if isinstance(node, _COMPREHENSIONS):
                first = node.generators[0]
                first.iter = visit(first.iter, chain)
                first.target = visit(first.target, nested)
                first.ifs = [visit(c, nested) for c in first.ifs]
                inner.discard(id(first.target))
                inner -= {id(c) for c in first.ifs}
        for field, value in ast.iter_fields(node):
            if isinstance(node, _COMPREHENSIONS) and field == "generators":
                node.generators[1:] = [visit(c, nested) for c in node.generators[1:]]
            elif isinstance(value, list):
                setattr(
                    node,
                    field,
                    [
                        visit(c, nested if id(c) in inner else chain)
                        if isinstance(c, ast.AST)
                        else c
                        for c in value
                    ],
                )
            elif isinstance(value, ast.AST):
                setattr(
                    node, field, visit(value, nested if id(value) in inner else chain)
                )
        return node

    tree.body = [visit(statement, [("module", module)]) for statement in tree.body]
    head = 0
    if (
        tree.body
        and isinstance(tree.body[0], ast.Expr)
        and isinstance(getattr(tree.body[0], "value", None), ast.Constant)
    ):
        head = 1
    while (
        head < len(tree.body)
        and isinstance(tree.body[head], ast.ImportFrom)
        and tree.body[head].module == "__future__"
    ):
        head += 1
    alias = ast.Import(names=[ast.alias(name="builtins", asname=_BUILTINS_ALIAS)])
    tree.body.insert(head, alias)
    ast.fix_missing_locations(tree)
    return count


def _preinit_mimetypes():
    """Give `mimetypes` its built-in table, so nothing goes looking for /etc.

    `guess_type` initializes lazily by READING `mimetypes.knownfiles` -
    `/etc/mime.types`, `/etc/apache2/mime.types` and their siblings - and those
    lie outside every session's roots: a block asking for the type of a name it
    chose itself would be refused for a path it never mentioned. Emptying
    `knownfiles` first is what makes the initialization file-free, because
    `init(files)` READS the known files as well as the ones it is handed. The
    built-in table costs one dict, touches the filesystem not at all, and
    answers the same on every machine.
    """
    import mimetypes

    mimetypes.knownfiles = []
    if not mimetypes.inited:
        mimetypes.init([])


_preinit_mimetypes()


#: Longest stretch `time.sleep` stays in C before it returns to Python. The host
#: stops a timed-out block with an asynchronous KeyboardInterrupt, which CPython
#: raises only between bytecodes, and retires the interpreter when the block has
#: not unwound within the host's interrupt window.
SLEEP_SLICE_SECONDS = 0.1

#: `time.sleep` counts nanoseconds in a signed 64-bit integer; a longer request is
#: its own OverflowError rather than a sleep.
_LONGEST_SLEEP_SECONDS = (2**63 - 1) / 1e9

_native_sleep = getattr(time.sleep, "__vis_native_sleep__", time.sleep)
_monotonic = time.monotonic


def interruptible_sleep(seconds, /):
    """`time.sleep` that the host's interrupt can unwind.

    One native `time.sleep(420)` runs no bytecode until it returns, so the
    interrupt waits for the whole sleep and the host retires the interpreter
    instead. Short slices keep the total delay and return to Python in time.
    Any other argument, including an invalid one, goes to the native sleep, so
    its errors stay CPython's.
    """
    if not (
        isinstance(seconds, (int, float))
        and SLEEP_SLICE_SECONDS < seconds < _LONGEST_SLEEP_SECONDS
    ):
        return _native_sleep(seconds)
    deadline = _monotonic() + seconds
    while True:
        remaining = deadline - _monotonic()
        if remaining <= 0:
            return None
        _native_sleep(min(remaining, SLEEP_SLICE_SECONDS))


interruptible_sleep.__vis_native_sleep__ = _native_sleep
# One interpreter serves every session, so this is process state like the
# `mimetypes` table above. The host imports this module before any block runs,
# which makes `from time import sleep` in a block bind this function as well.
time.sleep = interruptible_sleep


def _take(lock, held, blocking, wait=-1):
    # One native acquire whose success lands in `held` inside the same C call.
    # The interrupt is raised only between bytecodes, so it can land after the
    # lock is taken, but never before `held` records it.
    held.extend(filter(None, map(lock.acquire, (blocking,), (wait,))))
    return bool(held)


def sliced_acquire(lock, timeout=None, held=None):
    """`lock.acquire(True, timeout)` in slices, so the host's interrupt can land.

    Answers True when the lock was taken. A caller that must know whether an
    interrupt left the lock taken passes `held`, a list that is not empty once
    the lock is taken.
    """
    held = [] if held is None else held
    if timeout is not None and timeout <= 0:
        return _take(lock, held, False)
    deadline = None if timeout is None else _monotonic() + timeout
    while True:
        wait = SLEEP_SLICE_SECONDS
        if deadline is not None:
            wait = min(wait, deadline - _monotonic())
        if wait <= 0:
            return _take(lock, held, False)
        if _take(lock, held, True, wait):
            return True


def sliced_condition_wait(self, timeout=None):
    """`threading.Condition.wait` with its waits sliced.

    CPython's own body with only the waiter's acquire sliced. The lock comes
    back in one native call that records it in `held`. An interrupt that lands
    before that call is held back and raised once the lock is held, so the
    caller always owns the lock after the wait, as CPython promises.
    """
    if not self._is_owned():
        raise RuntimeError("cannot wait on un-acquired lock")
    waiter = _thread.allocate_lock()
    waiter.acquire()
    self._waiters.append(waiter)
    saved_state = self._release_save()
    gotit = False
    try:
        if timeout is None:
            gotit = sliced_acquire(waiter)
        elif timeout > 0:
            gotit = sliced_acquire(waiter, timeout)
        else:
            gotit = waiter.acquire(False)
        return gotit
    finally:
        try:
            _restore(self, saved_state)
        finally:
            if not gotit:
                try:
                    self._waiters.remove(waiter)
                except ValueError:
                    pass


def _restore(cond, saved_state):
    # Take the condition's lock back. A plain lock is acquired directly, because
    # Condition's own `_acquire_restore` for it is Python code that an interrupt
    # can leave with the lock taken but not recorded. `held.extend(map(...))`
    # takes and records in one C call, with no bytecode boundary between them.
    # Any other lock is restored once by CPython's own call: its Python code
    # cannot record the acquire, and a retry could deadlock on it.
    if type(cond._lock) is _thread.LockType:
        take, args = cond._lock.acquire, True
    elif type(cond._lock) is _thread.RLock:
        take, args = cond._lock._acquire_restore, saved_state
    else:
        cond._acquire_restore(saved_state)
        return
    held = []
    pending = None
    while not held:
        try:
            held.extend(map(take, (args,)))
        except BaseException as e:
            pending = pending or e
    if pending is not None:
        raise pending


def sliced_condition_enter(self):
    """`threading.Condition.__enter__` that never leaves the lock taken on an interrupt.

    An interrupt that is pending while the lock is contended lands right after
    the native acquire, before `with` registers its exit. The lock is then
    released again, so the interrupt leaves no lock taken.
    """
    lock = self._lock
    held = []
    try:
        held.extend(map(type(lock).__enter__, (lock,)))
    except BaseException:
        if held:
            lock.release()
        raise
    return held[0]


_native_join = getattr(
    threading.Thread.join, "__vis_native_join__", threading.Thread.join
)


def sliced_join(self, timeout=None):
    """`threading.Thread.join` in slices, so the host's interrupt can land."""
    if timeout is not None:
        timeout = max(timeout, 0)
        if timeout <= SLEEP_SLICE_SECONDS:
            return _native_join(self, timeout)
    deadline = None if timeout is None else _monotonic() + timeout
    while True:
        wait = SLEEP_SLICE_SECONDS
        if deadline is not None:
            wait = max(0, min(wait, deadline - _monotonic()))
        _native_join(self, wait)
        if not self.is_alive() or (deadline is not None and _monotonic() >= deadline):
            return None


sliced_condition_wait.__doc__ = threading.Condition.wait.__doc__
sliced_join.__doc__ = _native_join.__doc__
sliced_join.__vis_native_join__ = _native_join
# Process state like `time.sleep` above: a block that waits on a real
# `threading` Event, Queue, Condition, Semaphore, Barrier or Thread could not be
# stopped, and the host retired the whole interpreter instead.
threading.Condition.__enter__ = sliced_condition_enter
threading.Condition.wait = sliced_condition_wait
threading.Thread.join = sliced_join


def _transform_stamp():
    """This module's own source: the rewrite lives here, so a change to it makes new keys."""
    try:
        with open(__file__, "rb") as handle:
            return handle.read()
    except (NameError, OSError):
        return None


# The package build keeps the compiled sandbox modules here, beside their sources.
SHIPPED_CODE = "__vis_code__"


def _code_name(module, source):
    """The file name of compiled `module`. It does not depend on the install path."""
    stamp = _transform_stamp()
    if stamp is None:
        return None
    key = importlib.util.source_hash(source + b"\0" + stamp).hex()
    tag = (sys.implementation.cache_tag or "python") + f"-opt{sys.flags.optimize}"
    return f"{module}.{tag}.{key}.bin"


def _shipped_code(module, origin, source):
    """The compiled `module` that the package build made, or None.

    A new worker has a new scratch directory, so the cache under it is always
    empty: without this file each worker compiled the runtime again (about
    100 ms). The package store checks the file with the rest of the package.
    """
    name = _code_name(module, source)
    if name is None:
        return None
    code = vis_code._load(os.path.join(os.path.dirname(origin), SHIPPED_CODE, name))
    if code is not None:
        import _imp

        # The build compiled the file at another path. Tracebacks name this one.
        _imp._fix_co_filename(code, origin)
    return code


def _compile_module(module, origin, source):
    tree = ast.parse(source.decode("utf-8"), origin)
    if module == SANDBOX_MODULE:
        _pin_builtin_reads(tree)
    return compile(tree, origin, "exec")


def ship_code(directory):
    """Compile each module in `directory` into its shipped code folder. For the package build."""
    folder = os.path.join(directory, SHIPPED_CODE)
    os.makedirs(folder, exist_ok=True)
    for entry in sorted(os.listdir(directory)):
        if not entry.endswith(".py"):
            continue
        module, origin = entry[:-3], os.path.join(directory, entry)
        with open(origin, "rb") as handle:
            source = handle.read()
        name = _code_name(module, source)
        if name is not None:
            with open(os.path.join(folder, name), "wb") as handle:
                handle.write(__import__("marshal").dumps(_compile_module(module, origin, source)))


def _code_cache_path(module, origin, source):
    """Where the compiled `module` from `source` at `origin` is kept, or None.

    Each sandbox and extension process is new, so a cache in `_MODULE_CODE` alone
    pays the parse, the rewrite and the compile in every process. The file lives
    under the interpreter's bytecode cache, which confinement keeps writable. Its
    key covers the source, this module and the interpreter's magic number. Each
    source path has its own file, because the sandbox and the extension worker read
    the runtime from different paths and a write prunes only its own path's files.
    """
    prefix = sys.pycache_prefix
    stamp = _transform_stamp()
    if not prefix or stamp is None:
        return None
    place = importlib.util.source_hash(os.fsencode(origin)).hex()
    key = importlib.util.source_hash(source + b"\0" + stamp).hex()
    tag = (sys.implementation.cache_tag or "python") + f"-opt{sys.flags.optimize}"
    return os.path.join(prefix, "vis-sandbox", f"{module}.{tag}.{place}.{key}.bin")


def _write_cached_code(path, code):
    """Keep `code` at `path` and drop older versions of the same module. Best effort."""
    folder, name = os.path.split(path)
    stem = name.rsplit(".", 2)[0] + "."
    if not vis_code._store(path, code):
        return
    try:
        for other in os.listdir(folder):
            if other.startswith(stem) and other != name:
                with contextlib.suppress(OSError):
                    os.remove(os.path.join(folder, other))
    except OSError:
        pass


def module_code(module):
    """The compiled source of one sandbox module, located through the import system.

    The host never carries this source as a string: the import machinery finds
    the file on the source roots, and the compiled result is kept because every
    session pays for it: in this process, and on disk for the next process. The module is NOT imported — a sandbox module is meant
    to be executed INTO a session's globals, not to become a module of its own.
    """
    code = _MODULE_CODE.get(module)
    if code is None:
        spec = importlib.util.find_spec(module)
        origin = None if spec is None else spec.origin
        if not origin or not os.path.isfile(origin):
            raise ImportError(
                f"sandbox module {module!r} not on {sys_path_snapshot()!r}"
            )
        with open(origin, "rb") as handle:
            source = handle.read()
        code = _shipped_code(module, origin, source)
        path = None if code is not None else _code_cache_path(module, origin, source)
        if code is None and path is not None:
            code = vis_code._load(path)
        if code is None:
            code = _compile_module(module, origin, source)
            if path is not None:
                _write_cached_code(path, code)
        _MODULE_CODE[module] = code
    return code


def sandbox_code():
    """The compiled sandbox runtime — `module_code` for the runtime module."""
    return module_code(SANDBOX_MODULE)


def install_module(namespace, module):
    """Execute a named sandbox module INTO an already equipped session.

    Configured modules run in the namespace carrying their host-provided values.
    Answers the source file the code came from.
    """
    code = module_code(module)
    exec(code, namespace)
    return code.co_filename


def exec_source(namespace, source, filename, *, flags=0):
    """Execute host source in an existing namespace with the runtime code cache."""
    exec(vis_code.code(source, filename, flags), namespace)


def exec_module(namespace, slot, source, filename, *, flags=0, attributes=None):
    """Run source in a separate module owned by the calling session.

    The module stays importable until the session closes. Replacing a slot is
    atomic on failure: the previous module stays registered if execution fails.
    Host attributes may supply metadata, not the module name or its builtins.
    A concurrent or recursive load of the same slot is refused. Closing the
    session during execution removes the module; completion does not register it
    again, but the caller can still use the returned module.
    """
    owner = namespace["__name__"]
    session = sys.modules.get(owner)
    if session is None or session.__dict__ is not namespace:
        raise ValueError("exec_module requires a live session namespace")
    if not isinstance(slot, str) or not slot.isidentifier():
        raise ValueError("exec_module slot must be an identifier")
    name = owner + "__" + slot
    module = types.ModuleType(name)
    module.__dict__.update(attributes or {})
    module.__name__ = name
    module.__file__ = filename
    module.__cached__ = None
    module.__dict__["__builtins__"] = builtins.__dict__
    code = vis_code.code(source, filename, flags)
    with _MODULE_LOCK:
        if sys.modules.get(owner) is not session:
            raise ValueError("exec_module requires a live session namespace")
        if name in _MODULE_LOADS:
            raise RuntimeError(f"module {name!r} is already executing")
        owned = _OWNED_MODULES.setdefault(owner, {})
        previous = owned.get(name)
        if name in sys.modules and sys.modules[name] is not previous:
            raise ValueError(f"module {name!r} belongs to another owner")
        _MODULE_LOADS[name] = module
        owned[name] = module
        sys.modules[name] = module
    try:
        exec(code, module.__dict__)
    except BaseException:
        with _MODULE_LOCK:
            if sys.modules.get(owner) is session and _MODULE_LOADS.get(name) is module:
                if previous is None:
                    owned.pop(name, None)
                    sys.modules.pop(name, None)
                else:
                    owned[name] = previous
                    sys.modules[name] = previous
        raise
    finally:
        with _MODULE_LOCK:
            if _MODULE_LOADS.get(name) is module:
                del _MODULE_LOADS[name]
    return module


def par(thunks):
    """Run `thunks` at the same time, answering their values IN ORDER.

    `gather` hands the runtime a list of zero-argument thunks and expects a list
    back; how they RUN is the embedder's, and the embedder is the C boundary.
    `_vis_host.par` dispatches on ONE pool of worker threads owned by the
    PROCESS, whose size, per-call quota and the hard cap on live threads are
    policy the host sets and no block can raise. A pool here would be a module
    global a session could resize or walk past, and a pool per session would
    multiply threads by sessions for nothing, because one interpreter has one
    GIL however many sessions share it.

    Threads are still the whole mechanism: a thunk waiting on a socket, a
    subprocess or a host call has released the GIL, which is what a sandbox
    block's concurrency is made of. A gather INSIDE a gather child runs
    sequentially, because the outer children are holding the pool.

    A failing thunk does not stop its siblings: every thunk runs, and only once
    all of them have settled is the FIRST failure by position raised, so nothing
    a call started is still running when it raises. An interrupt - a
    BaseException that is not an Exception - is the exception: thunks that have
    not started never do, the running ones are waited for, and it is raised
    ahead of any ordinary failure. The host's interrupt of the block waiting
    here also raises in every thunk still running, so they unwind with it
    instead of finishing first, and `par` raises it once.
    """
    import _vis_host

    output = getattr(_output, "call", None)
    if output is None:
        return _vis_host.par(list(thunks))

    def with_output(thunk):
        def run_thunk():
            previous = getattr(_output, "call", None)
            _output.call = output
            try:
                return thunk()
            finally:
                _output.call = previous

        return run_thunk

    return _vis_host.par([with_output(thunk) for thunk in thunks])


#: Prefix of the User-Agent that urllib sends when a request sets none.
_STOCK_USER_AGENT = "Python-urllib/"
_URLLIB_REQUEST = "urllib.request"


def _default_user_agent(version):
    """Send `vis-python/<version>` where urllib would send `Python-urllib/3.x`.

    Cloudflare's browser integrity check refuses the stock urllib signature with
    403 (error 1010), so a block that read a public page without its own header
    failed where a browser succeeds. A request that sets `User-Agent` keeps it:
    urllib adds an opener header only when the request has none. The change is
    process-wide, like urllib, and a second install only refreshes it.

    The change waits for the import of `urllib.request`. That module brings
    `http.client`, `ssl` and `email`: 35 modules and 2 MiB that a session
    without a request must not pay for at install.
    """
    _user_agent.agent = "vis-python/" + version if version else "vis-python"
    if _user_agent not in sys.meta_path:
        sys.meta_path.insert(0, _user_agent)
    if _URLLIB_REQUEST in sys.modules:
        _user_agent.name(importlib.import_module(_URLLIB_REQUEST))


class _NamingLoader:
    """Run the loader of `urllib.request`, then name the runtime in the module."""

    def __init__(self, loader, name):
        self.loader = loader
        self.name = name

    def create_module(self, spec):
        return self.loader.create_module(spec)

    def exec_module(self, module):
        # The module keeps its own loader: `inspect` and `linecache` read it.
        module.__spec__.loader = module.__loader__ = self.loader
        self.loader.exec_module(module)
        self.name(module)


class _UserAgentFinder:
    """Find `urllib.request` with the later finders and wrap its loader."""

    agent = "vis-python"

    def find_spec(self, fullname, path=None, target=None):
        if fullname != _URLLIB_REQUEST:
            return None
        finders = tuple(sys.meta_path)
        for finder in finders[finders.index(self) + 1 :]:
            spec = finder.find_spec(fullname, path, target)
            if spec is not None:
                spec.loader = _NamingLoader(spec.loader, self.name)
                return spec
        return None

    def name(self, request):
        """Replace the stock agent in `request`, the `urllib.request` module."""
        agent = self.agent

        def replace(headers):
            return [
                (name, agent)
                if name.lower() == "user-agent"
                and str(value).startswith(_STOCK_USER_AGENT)
                else (name, value)
                for name, value in headers
            ]

        director = request.OpenerDirector
        init = getattr(director.__init__, "__wrapped__", director.__init__)

        @functools.wraps(init)
        def __init__(self):
            init(self)
            self.addheaders = replace(self.addheaders)

        director.__init__ = __init__
        opener = getattr(request, "_opener", None)
        if opener is not None:
            opener.addheaders = replace(opener.addheaders)


_user_agent = _UserAgentFinder()


def install(namespace, session=None):
    """Equip `namespace` with the sandbox runtime, IN its own globals.

    The runtime is EXECUTED here rather than copied in, because that is what it
    is written for: `__vis_run_async__` and every reaper read `globals()`, so a
    block must run against the SESSION's names, not against some module's. The
    state that has to outlive an install — pending writes, the descriptor table,
    the handle registry — is adopted from builtins by the runtime itself
    (`__vis_survivor__`), so a second session shares those process-wide tables
    instead of quietly resetting them.

    Also imports the auto-imports module, because a block writes
    `json.dumps(...)` without importing json, and names this runtime in
    urllib's default User-Agent (`_default_user_agent`).
    Two names the runtime READS but does not define arrive here, and only when
    the host has not bound its own: `__vis_par__`, the pool `gather` dispatches
    on, and `__vis_protected_names__`, the surface a block may not silently
    shadow — a `from asyncio import gather` rebinds nothing, and a top-level
    `def cat(...)` is refused, because those names are the sandbox's.

    `session` is the name the host knows this namespace by, kept as
    `__vis_session__` so every host call made from it can say WHOSE it is: one
    interpreter holds many sessions, and a tool bound in two of them is two
    different host functions.

    Returns how many names the session ended up with, so the host can assert it
    is equipped instead of guessing.
    """
    importlib.import_module(AUTO_IMPORTS_MODULE)
    _default_user_agent(namespace.get("VIS_PYTHON_RUNTIME_VERSION"))
    exec(sandbox_code(), namespace)
    namespace["__vis_session__"] = session
    namespace.setdefault("__vis_par__", par)
    namespace.setdefault(
        "__vis_protected_names__",
        sorted(name for name in namespace if not name.startswith("_")),
    )
    return len(namespace)


class VisToolError(RuntimeError):
    """What a HOST tool raised, as the guest sees it.

    The failure belongs to the host, not to the block: the message is the
    host's own, verbatim, and `vis_data` carries whatever the host attached to
    it. A host that reads its data back off this exception maps the failure to
    its own error shape instead of parsing a string it printed itself.
    """

    __slots__ = ("vis_data",)

    def __init__(self, message, data=None):
        super().__init__(message)
        self.vis_data = data


def host_call(name, payload):
    """Call the host callable `name` with `payload`, answering its reply text.

    The one door back out of the sandbox. Text crosses in both directions
    because the C ABI carries bytes and nothing else; what the text MEANS is
    agreed between this module and the host, never by the boundary. A host that
    failed arrives as `RuntimeError` carrying the host's own message.
    """
    import _vis_host

    return _vis_host.call(name, payload)


class _ToolHandle:
    """Base for local objects that represent a host registry entry."""

    __slots__ = ()

    def _wire_reference(self):
        raise NotImplementedError

    def _legacy_wire_reference(self):
        return str(self)


def _tool_arg(value, *, typed_handles=True):
    """One argument JSON cannot carry, as data or text the host can use.

    A record crosses as its DATA: a dataclass instance that the model built
    reaches the host as ``{"__vis_object__": name, "__vis_attrs__": fields}``,
    the shape a tool answers a record in. A record that a tool answered is a
    dict, which JSON never asks about: `_tool_records` gives it the same shape
    before the encoding. Its fields
    are the public, set ones, and the name is its class name. The host reads the
    fields as the record and keeps the name as a hint: a receiving extension
    picks the one of its declared record classes that the name selects
    (Blockether/vis#427). Its repr crossed before, and the receiving tool got a
    string where it declared the record (Blockether/vis#289). A
    ``types.SimpleNamespace`` is a record without a class: it crosses as a plain
    dict of its public attributes. Field values take the same rule at any depth:
    JSON encoding asks again for each value it cannot carry. A dataclass CLASS
    is not a record, and a dataclass that is also path-like stays a path.

    A path the model spelled as an OBJECT is still a path: every `os.PathLike`
    crosses as its FILESYSTEM string, not as a repr — `cat(root / "q.clj")` used
    to refuse with `File not found: PosixPath('/…/q.clj')`. `pathlib.Path` is
    only the common case; the duck-type is `__fspath__`. Anything else — and a
    path-like whose `__fspath__` raises, which is not a path — crosses as its
    `str`, the honest limit of a text boundary.
    """
    if isinstance(value, _ToolHandle):
        return value._wire_reference() if typed_handles else value._legacy_wire_reference()
    if isinstance(value, (bytes, bytearray)):
        return str(value)
    if (
        dataclasses.is_dataclass(value)
        and not isinstance(value, type)
        and not hasattr(value, "__fspath__")
    ):
        return {
            "__vis_object__": type(value).__name__,
            "__vis_attrs__": {
                f.name: _tool_records(getattr(value, f.name))
                for f in dataclasses.fields(value)
                if not f.name.startswith("_") and hasattr(value, f.name)
            },
        }
    if isinstance(value, types.SimpleNamespace):
        return {
            name: _tool_records(item)
            for name, item in vars(value).items()
            if not name.startswith("_")
        }
    try:
        text = os.fspath(value)
    except Exception:
        return str(value)
    return text if isinstance(text, str) else str(value)


def _tool_records(value, path=()):
    """`value` with each result record inside it in the shape of the wire.

    A record that a tool answered is a dict subclass. JSON writes it as a plain
    object and never asks `default`, so its class name would not cross. The class
    carries that name as `__vis_object__`; the record crosses as
    ``{"__vis_object__": name, "__vis_attrs__": fields}``, at any depth
    (Blockether/vis#427). `path` holds the containers around `value`: one that
    holds itself is refused with the text of `json`, which meets it only after
    this walk.
    """
    if not isinstance(value, (dict, list, tuple)):
        return value
    if any(value is held for held in path):
        raise ValueError("Circular reference detected")
    path = (*path, value)
    if isinstance(value, dict):
        fields = {key: _tool_records(item, path) for key, item in value.items()}
        name = getattr(type(value), "__vis_object__", None)
        if isinstance(name, str):
            return {"__vis_object__": name, "__vis_attrs__": fields}
        return fields
    return [_tool_records(item, path) for item in value]


def _host_tool(name, session=None, *, namespace=None):
    """The guest half of the host tool `name`: JSON out, JSON back.

    Arguments travel separately as `{"args": [...], "kwargs": {...}}`; the reply
    is `{"value": ...}` or `{"error": "..."}`. The host owns any options-map
    adaptation. A value JSON cannot carry crosses through `_tool_arg`: a record as
    its class name and public fields, a path as its filesystem string, anything else as its `str`.

    The envelope also carries `session`, because the host binds a tool per
    session — the same name in two sessions is two functions, and the boundary
    is one.
    """

    def call(*args, **kwargs):
        payload = json.dumps(
            {
                "session": session,
                "args": _tool_records(args),
                "kwargs": _tool_records(kwargs),
            },
            default=functools.partial(
                _tool_arg,
                typed_handles=namespace is None or bool(namespace.get("__vis_typed_handles__")),
            ),
        )
        reply = json.loads(host_call(name, payload))
        if "error" in reply:
            raise VisToolError(reply["error"], reply.get("error_data"))
        return reply.get("value")

    call.__name__ = name
    return call


def install_tool(namespace, name):
    """Bind the host tool `name` into `namespace`, answering the name bound.

    A dotted name publishes one method through a guarded capability namespace;
    the raw host function never becomes an ordinary session global. Flat and
    dotted tools are deferred alike, and their protected name is the root a block
    would otherwise shadow.
    """
    deferred = namespace.get("__vis_deferred__")
    if deferred is None:
        raise RuntimeError("install(namespace) has to run before a tool is bound")
    call = _host_tool(name, namespace.get("__vis_session__"), namespace=namespace)
    if "." in name:
        namespace["__vis_set_dotted_tool__"](name, call)
        protected = name.split(".", 1)[0]
    else:
        namespace[name] = deferred(call, name)
        protected = name
    namespace["__vis_protected_names__"] = sorted(
        set(namespace.get("__vis_protected_names__") or ()) | {protected}
    )
    return name


def install_sync_tool(namespace, name):
    """Bind the host tool `name` into `namespace` as an ORDINARY function.

    The sandbox's tools are deferred thunks: a block awaits them, gathers them
    and settles whatever it left lying around. Trusted host-side Python has no
    such runner — it calls a tool the way it calls any function and expects the
    ANSWER, not a thunk — so this is the same boundary without the deferral.
    """
    if "__vis_session__" not in namespace:
        raise RuntimeError("install(namespace) has to run before a tool is bound")
    namespace[name] = _host_tool(name, namespace.get("__vis_session__"), namespace=namespace)
    return name


def set_stdin(text):
    """Point the interpreter's ``sys.stdin`` at `text`, or restore the real one.

    A guest that calls ``input()`` reads descriptor 0, and in an embedded
    interpreter that descriptor belongs to the HOST — a terminal nobody is
    typing into, or a pipe nobody writes. The read never returns, and because
    every session's Python runs on the one runtime thread, one such block
    freezes the whole process. Measured, not theorised.

    So the host states what the guest's stdin IS. `text` is what it reads
    before EOF: ``""`` is a stream that is simply empty, which turns a stray
    ``input()`` into ``EOFError`` instead of a hang. ``None`` restores the
    process's own stdin, for the one caller that genuinely owns it — the
    human running the CLI. The stream is a real ``TextIOWrapper``, so
    ``sys.stdin.buffer`` reads bytes exactly as it does in ``python3``.
    """
    if text is None:
        sys.stdin = sys.__stdin__
    else:
        sys.stdin = io.TextIOWrapper(io.BytesIO(text.encode("utf-8")), encoding="utf-8")
    return True


def run(source, namespace):
    """Execute `source` in `namespace`, answering the trailing expression's value.

    This is the sandbox's execution semantics, and it belongs in Python because
    it is `ast` work: statements execute, and if the last statement is an
    expression its value comes back instead of `None`. The host hands the source
    over as a string object, so nothing is interpolated into code here.

    The answer is SETTLED when the namespace carries `__vis_settle__`: a tool
    bound as a deferred thunk answers a thunk, a block's runner settles whatever
    the block left lying around, and one expression evaluated here is that same
    shape — so the caller gets the tool's answer, never its deferral.
    """
    settle = namespace.get("__vis_settle__")
    tree = ast.parse(source)
    if tree.body and isinstance(tree.body[-1], ast.Expr):
        tail = ast.Expression(tree.body.pop().value)
        if tree.body:
            exec(compile(tree, "<vis>", "exec"), namespace)
        value = eval(compile(tail, "<vis>", "eval"), namespace)
        return settle(value) if settle is not None else value
    exec(compile(tree, "<vis>", "exec"), namespace)
    return None


def _json_default(value):
    """What JSON has no shape for: a sequence is an array, everything else text."""
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def to_json(value):
    """Render a Python value as JSON — the one data wire back to the host.

    The C ABI carries strings and the boundary already speaks JSON the other
    way (`host_call`), so ONE dialect crosses in both directions and the host
    reads it with the JSON reader it already has. `None`/booleans/numbers/
    strings, arrays for sequences and sets, objects for dicts. Anything JSON
    cannot carry — an object, a function, a raster handle, a NaN — crosses as
    its `str`, because a test asserting on one asserts on what a human sees.
    """
    try:
        return json.dumps(value, default=_json_default, allow_nan=False)
    except (TypeError, ValueError):
        return json.dumps(str(value))


class _BlockCapture(io.StringIO):
    """In-memory stdout that also hands each write to an optional host sink."""

    def __init__(self, sink):
        super().__init__()
        self._sink = sink

    def write(self, text):
        written = super().write(text)
        if self._sink is not None and text:
            try:
                self._sink(text)
            except Exception:
                # A sink failure must not abort the block. Let interrupts through.
                pass
        return written


class _PackageOutput:
    """Send writes to the package worker in few frames without keeping a second copy.

    Writes join until a chunk is full or 50 ms passed since the last send, so a loop
    of small prints uses few frames, and the first write after a pause goes at once.
    """

    _CHUNK = 16384
    _DELAY = 0.05

    def __init__(self):
        self.block = json.loads(host_call("__vis_package_output__", ""))
        self.enabled = self.block is not None
        self._lock = threading.RLock()
        self._stream = "stdout"
        self._parts = []
        self._size = 0
        self._sent = 0.0

    def write(self, text, stream="stdout"):
        if not text:
            return 0
        with self._lock:
            if not self.enabled:
                return len(text)
            if stream != self._stream:
                self._send()
                self._stream = stream
            self._parts.append(text)
            self._size += len(text)
            late = time.monotonic() - self._sent >= self._DELAY
            if late or self._size >= self._CHUNK:
                self._send()
        return len(text)

    def _send(self):
        text = "".join(self._parts)
        self._parts = []
        self._size = 0
        self._sent = time.monotonic()
        for start in range(0, len(text), self._CHUNK):
            if not self.enabled:
                break
            data = text[start : start + self._CHUNK]
            payload = to_json([self.block, self._stream, data])
            reply = host_call("__vis_package_output__", payload)
            if reply == "false":
                self.enabled = False

    def getvalue(self):
        with self._lock:
            self._send()
        return ""


# Only the package worker switches on live output.
_PACKAGE_OUTPUT = False
_LATE_LIMIT = 65536
_output = threading.local()
_late_session = None
_late = []
_late_size = 0
_late_dropped = 0
_late_lock = threading.Lock()


class _CallOutput:
    """Output of one call, shared with its child threads until the call exits."""

    def __init__(self, session, stream=None, keep_stderr=False):
        self.session = session
        self.stream = stream
        self.keep_stderr = keep_stderr


_thread_start = threading.Thread.start
_thread_bootstrap = threading.Thread._bootstrap_inner


@functools.wraps(_thread_start)
def _start_with_output(thread):
    # Transfer only the output route; Python still owns the thread's context.
    thread._vis_output = getattr(_output, "call", None)
    return _thread_start(thread)


@functools.wraps(_thread_bootstrap)
def _bootstrap_with_output(thread):
    _output.call = thread._vis_output
    del thread._vis_output
    return _thread_bootstrap(thread)


threading.Thread.start = _start_with_output
threading.Thread._bootstrap_inner = _bootstrap_with_output


class _BlockStream(io.TextIOBase):
    """`sys.stdout` and `sys.stderr` of the process: each write goes to the running block.

    One object for the whole process, so a stream that an earlier block kept (a
    logger, a console) still reaches the block that runs now. Errors, warnings and
    logging write to stderr and come back with the block's output, in write order.
    A thread that a block started and that writes after the block ended waits
    for the next block of that session, which shows it with a note. The
    interpreter's own writes between blocks (cleanup, collection) go to the
    process stream as before.
    """

    def __init__(self, name, fallback):
        super().__init__()
        self._name = name
        self._fallback = fallback

    @property
    def name(self):
        return self._name

    @property
    def encoding(self):
        return "utf-8"

    def writable(self):
        return True

    def _uses_fallback(self, output):
        return output is None or (self is _STDERR and output.keep_stderr)

    def isatty(self):
        return bool(
            self._fallback
            and self._uses_fallback(getattr(_output, "call", None))
            and self._fallback.isatty()
        )

    def fileno(self):
        if self._fallback is not None and self._uses_fallback(getattr(_output, "call", None)):
            return self._fallback.fileno()
        return super().fileno()

    @property
    def buffer(self):
        if self._uses_fallback(getattr(_output, "call", None)):
            return self._fallback.buffer
        raise AttributeError("buffer")

    def flush(self):
        if self._fallback is not None and self._uses_fallback(getattr(_output, "call", None)):
            self._fallback.flush()

    def close(self):
        # Code that closes `sys.stdout` must not end the output of later blocks.
        pass

    def write(self, text):
        global _late_size, _late_dropped, _late_session
        if not isinstance(text, str):
            raise TypeError(f"write() argument must be str, not {type(text).__name__}")
        output = getattr(_output, "call", None)
        stream = output.stream if output is not None else None
        if self._uses_fallback(output):
            if self._fallback is not None:
                self._fallback.write(text)
        elif isinstance(stream, _PackageOutput):
            stream.write(text, "stderr" if self is _STDERR else "stdout")
        elif stream is not None:
            stream.write(text)
        elif text and output.session is not None:
            with _late_lock:
                if _late_session != output.session:
                    _late.clear()
                    _late_size = _late_dropped = 0
                    _late_session = output.session
                room = _LATE_LIMIT - _late_size
                if room > 0:
                    _late.append(text[:room])
                    _late_size += min(room, len(text))
                _late_dropped += max(0, len(text) - max(room, 0))
        return len(text)


_STDOUT = _BlockStream("<stdout>", sys.stdout)
_STDERR = _BlockStream("<stderr>", sys.stderr)

# An interrupt that lands while `asyncio.Runner` closes leaves its own cleanup
# coroutine unawaited; `loop.close()` still shuts the executor down. The warning
# is the runtime's, not the block's, so it stays out of the block output. A
# coroutine that a block forgot to await still warns.
warnings.filterwarnings(
    "ignore",
    message=r"coroutine 'BaseEventLoop\.shutdown_(default_executor|asyncgens)' was never awaited",
    category=RuntimeWarning,
)


def _drain_late(stream, session):
    """Write what `session` printed between blocks into `stream`, once, with a note.

    Late output of another session is dropped: it never reaches a stranger.
    """
    global _late_size, _late_dropped
    with _late_lock:
        text, dropped = "".join(_late), _late_dropped
        if _late_session != session:
            text, dropped = "", 0
        _late.clear()
        _late_size = _late_dropped = 0
    if text or dropped:
        if text and not text.endswith("\n"):
            text += "\n"
        if dropped:
            text += f"[Vis] {dropped} more characters were dropped.\n"
        stream.write("[Vis] Printed after its block ended:\n" + text)


def _capture_block(source, namespace, runner, is_sandbox=True):
    """Capture either block runner without changing its execution context.

    A sandbox block owns both process streams. A module run as a program keeps
    the caller's stderr and gets only its stdout captured. A session that sets
    `__vis_keep_stderr__` (the `vis-agent python` terminal) keeps the process
    stderr, so its errors go to the terminal and `fileno()` stays 2.
    """
    stream = (
        _PackageOutput()
        if _PACKAGE_OUTPUT
        else _BlockCapture(namespace.get("__vis_capture_stdout__"))
    )
    session = namespace.get("__name__")
    output = _CallOutput(
        session, stream, not is_sandbox or namespace.get("__vis_keep_stderr__")
    )
    error = hint = syntax = None
    hinted = False
    previous = getattr(_output, "call", None)
    _output.call = output
    try:
        sys.stdout = _STDOUT
        if is_sandbox:
            sys.stderr = _STDERR
            _drain_late(stream, session)
        sdk = namespace.get("__vis_package_sdk__") if is_sandbox else None
        if sdk is None:
            runner(source)
            result = {}
        else:
            result = sdk.run(runner, source)
    except BaseException as exc:
        result = {}
        error = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        syntax = exc if isinstance(exc, SyntaxError) else None
        # A cancel or an interrupt is not the block's own fault: no hint.
        hinted = isinstance(exc, Exception)
    finally:
        output.stream = None
        _output.call = previous
    if error is not None and is_sandbox and hinted:
        # Outside the `except`: the position walk reads the stashed exception.
        hint = _error_hint(source, namespace, syntax)
    reply = {"stdout": stream.getvalue(), "error": error, **result}
    if hint:
        reply["error_hint"] = hint
    return reply


def _error_hint(source, namespace, syntax):
    """The source line where a failed block stopped, with carets, or None.

    A broken walk costs the hint, never the error.
    """
    try:
        position = namespace["__vis_err_pos_now__"]()
        if position is not None:
            return vis_error_hint.for_position(source, position)
        if syntax is not None:
            # No block frame: the runtime's own compile of this block refused it.
            return vis_error_hint.for_syntax(source, syntax)
    except Exception:
        pass
    return None


def run_block(source, namespace):
    """Run `source` the way `py3` runs a BLOCK.

    A block has ONE success channel — what it PRINTED — so what comes back is
    the captured stdout, plus the error text when it raised. The optional host
    sink receives the same writes while the block runs, preserving output when
    the host must kill code parked inside C before this function can return.
    The boundary is real: the reapers run after it, which is where the handle
    registry earns its keep, and a block that leaves a handle unreachable pays
    for it HERE and not in whichever unrelated block allocates next.
    """
    runner = namespace.get("__vis_run_async__")
    if runner is None:
        # `globals().clear()` is legal Python and a block is allowed to run it,
        # so a session can arrive here stripped of the runtime it was equipped
        # with. Re-install rather than refuse: the state that matters — pending
        # writes, the descriptor table, the handle registry — is adopted back
        # off builtins, so the session keeps what it was still holding.
        install(namespace)
        runner = namespace.get("__vis_run_async__")
    if runner is None:
        raise RuntimeError("session is not equipped: install(namespace) first")
    return _capture_block(source, namespace, runner)


def run_sync_block(source, namespace):
    """Run module-style source with the same stdout/error capture as `run_block`.

    Call through the synchronous `run` transport, not inside an async block.
    Execution stays on the calling interpreter thread, so module code can own
    an asyncio event loop. Unlike an async block, imports and module statements
    are not rewritten and a trailing expression is discarded. Process policy,
    host callbacks and write flushing remain in force.
    """
    if namespace.get("__vis_run_async__") is None:
        install(namespace)
    flush = namespace["__vis_flush_writes__"]

    def execute(source):
        try:
            exec(compile(source, "<vis>", "exec"), namespace)
        finally:
            flush()

    return _capture_block(source, namespace, execute, is_sandbox=False)


def close_session(name):
    """Drop the session `name`, freeing what only it still held.

    A session is a module in `sys.modules` — that is where it has to be while
    the host is using it, and where it must NOT stay afterwards. CPython frees a
    file, a socket or a host handle when the last reference to it dies, and the
    last reference is usually the session's own globals: a process that never
    drops a finished session holds every descriptor every block ever leaked.

    The namespace is NOT cleared. Every function a block defined holds it as
    `__globals__`, so a finished session is a reference CYCLE — which is what the
    collector is for, and CPython's runs here. Clearing was the answer to an
    interpreter that did not refcount, and it is WRONG here: a session installs
    doors the whole PROCESS uses (`builtins.open`, the socket guard), and a
    function whose globals were cleared answers `NameError` for every session
    after it — measured. What is still referenced stays alive because something is
    still using it; the rest is freed. Answers whether there was such a session.
    """
    with _MODULE_LOCK:
        for child, owned in _OWNED_MODULES.pop(name, {}).items():
            if sys.modules.get(child) is owned:
                del sys.modules[child]
            if _MODULE_LOADS.get(child) is owned:
                del _MODULE_LOADS[child]
        module = sys.modules.pop(name, None)
    if module is None:
        return False
    del module
    gc.collect()
    reclaim = getattr(builtins, "__vis_reclaim_fds__", None)
    if reclaim is not None:
        reclaim(True)
    return True


def run_block_json(source, namespace):
    """`run_block` rendered as JSON. What the C ABI calls."""
    return to_json(run_block(source, namespace))


def run_json(source, namespace):
    """`run` the source and render the value as JSON. What the C ABI calls."""
    # Plain run returns a value, not an output envelope. Its writes use the
    # process streams even when it runs inside a block's host callback.
    previous = getattr(_output, "call", None)
    _output.call = None
    try:
        return to_json(run(source, namespace))
    finally:
        _output.call = previous


def sys_path_snapshot():
    """The interpreter's current import roots, for error messages."""
    import sys

    return list(sys.path)
