import ast as __vis_ast__
import builtins as __vis_builtins__
import collections as __vis_collections__
import errno as __vis_errno__
import io as __vis_io__
import json as __vis_json__
import linecache as __vis_linecache__
import _thread as __vis_thread__
import sys as __vis_sys__
import time as __vis_time__
import weakref as __vis_weakref__

from vis_runtime import _ToolHandle as __vis_ToolHandle__
from vis_runtime import interruptible_sleep as __vis_interruptible_sleep__
from vis_records import (
    is_record as __vis_is_record__,
    make_record as __vis_record__,
    materialize as __vis_materialize__,
    shape_text as __vis_shape_text__,
)


# ── deterministic flush for handles the block still HOLDS. CPython closes and
# flushes a handle the moment its last reference drops, so `open(p, "w").write(t)`
# is on disk before the next statement and a dropped reader gives its descriptor
# straight back - measured on the vendored interpreter: 500 dropped `open()`s cost
# zero descriptors, and 200 held ones are all returned the instant the list goes.
# What refcounting does NOT reach is a handle the block keeps in a variable:
# `f = open(p, "w"); f.write(text)` leaves the bytes in the buffer, and the very
# next tool (`git commit -F <file>`) reads an empty file. So every WRITABLE handle
# is tracked WEAKLY - no lifetime extended, no descriptor held - and flushed before
# each tool call and at the end of the block. That is the whole job here.
def __vis_survivor__(__vis_name__, __vis_make__):
    # Runtime state that must OUTLIVE a reinstall. `ensure-async-runtime!` re-evals
    # this whole preamble in the SAME globals whenever a block loses
    # `__vis_run_async__` (`globals().clear()` is legal Python), and a plain
    # `x = {}` here would silently drop every pending write.
    # `__vis_pin_runtime__` mirrors each `__vis_*` global into builtins, so the
    # FIRST value is still reachable there: re-adopt it.
    __vis_v__ = getattr(__vis_builtins__, __vis_name__, None)
    return __vis_make__() if __vis_v__ is None else __vis_v__


__vis_open_writes__ = __vis_survivor__("__vis_open_writes__", __vis_weakref__.WeakSet)
# The REAL opener, captured ONCE. By the time a reinstall re-runs this line, the
# name `open` - module global AND `builtins.open` - is already the shim, so a
# fresh capture would make `__vis_open__` call ITSELF forever: exactly the
# self-recursion `ensure-async-runtime!` already unwraps for `print`, one door
# further down.
__vis_real_open__ = __vis_survivor__("__vis_real_open__", lambda: __vis_builtins__.open)


# ── the CEILING on what the block HOLDS. Reclamation is not our job any more,
# but occupancy still is: the descriptor table is shared with the whole JVM
# (classpath jars, the HTTP server, SQLite, git spawns, the provider auth
# sockets), and the first casualty of exhausting it is not Python — with no
# descriptor left `ProcessBuilder` cannot fork, every later `bash` dies on the
# JDK's misleading "spawn helper / JDK version mismatch" text, and the session is
# wedged for good (vis session 7d3f9026). So an `open` that would take the
# process past the ceiling is refused HERE instead, as an ordinary `OSError` that
# names the fix, in the block that caused it.
#
# `os.dup(0)` answers the LOWEST FREE descriptor number, which is the process's
# own occupancy — sockets, subprocess pipes and JVM handles included, none of
# which a registry of the handles WE opened would ever have seen. Two syscalls
# per open, no bookkeeping, and nothing to keep in sync with the interpreter.
def __vis_fd_ceiling__():
    # The env var wins whenever it names a sane number, because a host that knows
    # its workload is a better judge than this default. Otherwise: the real soft
    # limit less a cushion for everything else in the process. `bin/vis-agent`
    # raises that limit at launch, so the cushion is generous where it matters.
    # `os` is imported HERE, not held as a module-level alias: the runtime is
    # exec'd into the session's own globals, so a host statement that ends with
    # `del __vis_os__` unbinds it for every later block (vis did exactly that
    # while seeding the environment). A name on the hot path must not be one
    # anybody outside this file can take away.
    import os as __vis_os__

    try:
        __vis_n__ = int(__vis_os__.environ.get("VIS_PY_MAX_OPEN_FILES") or 0)
    except Exception:
        __vis_n__ = 0
    if __vis_n__ >= 8:
        return __vis_n__
    try:
        import resource as __vis_resource__

        __vis_soft__ = __vis_resource__.getrlimit(__vis_resource__.RLIMIT_NOFILE)[0]
    except Exception:
        __vis_soft__ = 0
    if __vis_soft__ <= 0:  # RLIM_INFINITY, or a platform that will not say
        return 65536
    return max(256, __vis_soft__ - 1024)


def __vis_fd_admit__():
    import os as __vis_os__

    try:
        __vis_probe__ = __vis_os__.dup(0)
        __vis_os__.close(__vis_probe__)
    except OSError:
        return  # no descriptor 0 to probe with: nothing to measure, nothing to refuse
    __vis_max__ = __vis_fd_ceiling__()
    if __vis_probe__ < __vis_max__:
        return
    raise OSError(
        __vis_errno__.EMFILE,
        "too many open files in this process: "
        + str(__vis_probe__)
        + " descriptors are in use and the sandbox ceiling is "
        + str(__vis_max__)
        + ". A file or socket you DROP is closed for you, so what fills the table"
        " is what is still held — a list of open handles, an HTTP response whose"
        " body is never read, a process left running. Close what you keep (`with"
        " open(p) as f:`), and `sh.cancel()` the processes you are done with."
        " VIS_PY_MAX_OPEN_FILES raises the ceiling.",
    )


def __vis_open__(*__vis_a__, **__vis_kw__):
    __vis_fd_admit__()
    __vis_h__ = __vis_real_open__(*__vis_a__, **__vis_kw__)
    try:
        if __vis_h__.writable():
            __vis_open_writes__.add(__vis_h__)
    except Exception:
        pass  # unweakrefable / no writable(): not ours to track, hand it back as-is
    return __vis_h__


def __vis_flush_writes__():
    for __vis_h__ in list(__vis_open_writes__):
        try:
            if not __vis_h__.closed:
                __vis_h__.flush()
        except Exception:
            pass  # best-effort: one broken handle must never break the block


# BOTH doors, because they are different objects: `pathlib.Path.open` and
# `tempfile.*` go through `io.open`, while a stdlib module calling bare `open()`
# reaches `builtins.open`. `__vis_real_open__` is the pre-shim `builtins.open`,
# which does NOT delegate to `io.open` (measured), so no door leads back in.
open = __vis_open__
__vis_builtins__.open = __vis_open__
__vis_io__.open = __vis_open__


# ── the FILE of a class that a block defines. `inspect.getfile` finds a class's file
# through `sys.modules[cls.__module__].__file__`, and the session module has none: a
# block is not a module, and each block compiles under its own `<prog:N>`, so one
# module file cannot name them all. `inspect.getsource(cls)` therefore raised
# "is a built-in class" while the methods of that class read back (Blockether/vis#437).
# The block is known exactly when the class is BUILT: its body is a code object
# compiled under that block's name. So `__build_class__` records it, weakly, and
# `inspect.getfile` answers it when its own lookup fails; `__firstlineno__` gives
# the line. A session class without a known block raises CPython's `__main__`
# error, never the false "built-in" one. Each wrapper carries the original and the
# record map, so a reinstall wraps the same originals and keeps every record.
def __vis_install_class_files__():
    import functools
    import inspect
    import sys

    current = __vis_builtins__.__build_class__
    real_build = getattr(current, "__vis_real__", current)
    real_getfile = getattr(inspect.getfile, "__vis_real__", inspect.getfile)
    files = getattr(current, "__vis_files__", None)
    if files is None:
        files = __vis_weakref__.WeakKeyDictionary()

    def is_block(f):
        return isinstance(f, str) and (
            f == "<prog>" or (f[:6] == "<prog:" and f[-1:] == ">")
        )

    # Closures, not globals: this runs for EVERY class statement in the process,
    # imports included, and a block can clear its own globals.
    def build_class(func, name, /, *bases, **kwds):
        cls = real_build(func, name, *bases, **kwds)
        try:
            f = func.__code__.co_filename
            if is_block(f):
                files[cls] = f
        except Exception:
            pass  # a metaclass can return an object that has no weak reference
        return cls

    def body_block(cls):
        # A decorator that REBUILDS the class with `type(...)`, like
        # `@dataclass(slots=True)`, returns a class that `build_class` never saw.
        # The functions of its body still name the block: each is qualified under
        # the class and starts after `__firstlineno__`. A function that another
        # block assigned to the class fails one of these tests. If the remaining
        # functions name more than one block, the answer is unknown.
        prefix = cls.__qualname__ + "."
        first = vars(cls).get("__firstlineno__")
        if not isinstance(first, int):
            return None
        found = set()
        for v in vars(cls).values():
            for fn in (
                v,
                getattr(v, "__func__", None),
                getattr(v, "fget", None),
                getattr(v, "fset", None),
                getattr(v, "fdel", None),
            ):
                code = getattr(fn, "__code__", None)
                if (
                    code is not None
                    and is_block(code.co_filename)
                    and str(getattr(fn, "__qualname__", "")).startswith(prefix)
                    and code.co_firstlineno >= first
                ):
                    found.add(code.co_filename)
        return found.pop() if len(found) == 1 else None

    @functools.wraps(real_getfile)
    def getfile(obj):
        try:
            return real_getfile(obj)
        except (TypeError, OSError):
            if not isinstance(obj, type):
                raise
            try:
                f = files.get(obj)
                if f is None:
                    f = body_block(obj)
                module = sys.modules.get(obj.__module__)
                # `builtins` holds a copy of every `__vis_*` name (`__vis_pin_runtime__`).
                in_session = module is not __vis_builtins__ and (
                    "__vis_block_names__" in getattr(module, "__dict__", {})
                )
            except Exception:
                f, in_session = None, False
            if f is not None:
                return f
            if in_session:
                # The same answer that CPython gives for a class of `__main__`: the
                # class is not built-in, its source is not known.
                raise OSError("source code not available") from None
            raise

    build_class.__vis_real__ = real_build
    build_class.__vis_files__ = files
    getfile.__vis_real__ = real_getfile
    __vis_builtins__.__build_class__ = build_class
    inspect.getfile = getfile


__vis_install_class_files__()


def __vis_count_forms__(src):
    # What the DRIVER would run, not what was typed: the sandbox rewrites the
    # protected imports away, so a block whose only statement is `from asyncio
    # import gather` executes NOTHING. The host reads this count to tell an
    # empty block from a real one, and a stripped-to-nothing block is empty.
    tree, _ = __vis_fix_asyncio_imports__(__vis_ast__.parse(src))
    return sum(1 for node in tree.body if not getattr(node, "vis_dropped", False))


class __vis_Raise__:
    # Driver -> awaitable signal that the tool/gather call the driver just ran
    # RAISED. The await point re-`raise`s the captured exception INSIDE the
    # coroutine (at the user's own `await`), so an in-block `try/except` around
    # `await tool(...)` CATCHES a tool failure like any other error; left
    # uncaught it escapes the driver exactly as before.
    __slots__ = ("exc",)

    def __init__(self, exc):
        self.exc = exc


class __vis_ToolError__(Exception):
    # A tool/gather failure normalized to a REAL Python exception. Host tool
    # callables raise a foreign exception that derives from BaseException but NOT
    # from Exception, so a plain `except Exception:` would MISS it. Wrapping gives
    # the model the ordinary contract (`except Exception` / `except BaseException`
    # both catch it) with a clean message, while `__vis_orig__` keeps the original
    # host exception so an UNCAUGHT failure still maps to the same host
    # tool-failure error (message + :data) at the sandbox boundary.
    def __init__(self, orig, msg):
        self.__vis_orig__ = orig
        super().__init__(msg)


def __vis_clean_msg__(exc):
    # Keep the host's bare message when an embedding exposes one; otherwise strip
    # the conventional qualified-class prefix from its string representation.
    try:
        m = exc.getMessage()
        if m:
            return str(m)
    except BaseException:
        pass
    s = str(exc)
    i = s.find(": ")
    if i > 0:
        head = s[:i]
        if "." in head and " " not in head:
            return s[i + 2 :]
    return s


def __vis_is_interrupt__(exc):
    # An interrupt stops the block instead of reporting a failure: the host's
    # KeyboardInterrupt, SystemExit and cancellation. Every settle path lets it
    # through as itself, so an `except Exception:` cannot swallow it.
    return isinstance(exc, (KeyboardInterrupt, SystemExit)) or (
        type(exc).__name__ == "CancelledError" and isinstance(exc, __vis_cancelled_type__())
    )


def __vis_wrap_tool_exc__(exc):
    # A native Python exception passes through untouched (its own type/message are
    # the contract), and so does an interrupt. A host exception outside that
    # hierarchy is wrapped so `except Exception` catches it; the original remains
    # available for mapping.
    if isinstance(exc, Exception) or __vis_is_interrupt__(exc):
        return exc
    return __vis_ToolError__(exc, __vis_clean_msg__(exc))


class __vis_Call__:
    __slots__ = ("fn", "a", "k", "nm", "ran", "failed", "res", "resolve_host_task")

    def __init__(self, fn, a, k, nm="tool", *, resolve_host_task=False):
        self.resolve_host_task = resolve_host_task
        self.fn = fn
        self.a = a
        self.k = k
        self.nm = nm
        self.ran = False
        self.failed = False
        self.res = None

    def __await__(self):
        __vis_r__ = yield self
        if type(__vis_r__) is __vis_Raise__:
            raise __vis_r__.exc
        return __vis_r__

    def __repr__(self):
        return "<unawaited async tool call: write `await " + self.nm + "(...)`>"

    # TEXT auto-settle. `str(cat(p))` and `f"{cat(p)}"` use ONE result as text, like
    # `print` does, so they settle here. Without this, the block parsed the repr hint
    # (`view = str(cat(p))`) and failed far from the missing `await`. `repr` stays loud.
    def __str__(self):
        return str(__vis_settle__(self))

    def __format__(self, spec):
        return format(__vis_settle__(self), spec)

    # INLINE-USE auto-settle. Subscripting / `len(...)` / `in` a deferred call is
    # ALWAYS a single-expression use of that ONE call's result — there is no
    # concurrency to forfeit (unlike a batchable set of calls), so we settle it
    # synchronously right here instead of raising 'not subscriptable'. This kills
    # the `bash(...)["out"]` / `run_tests(...)["output"]` papercut. We deliberately
    # do NOT add `__iter__`: iteration is exactly the batch-me-instead case the
    # loud repr must keep nudging toward `await gather(...)`.
    def __getitem__(self, k):
        return __vis_settle__(self)[k]

    def __len__(self):
        return len(__vis_settle__(self))

    def __contains__(self, k):
        return k in __vis_settle__(self)

    # Binary + consumes one call result immediately; preserve the settled value's
    # Python operator behavior instead of exposing the deferred placeholder.
    def __add__(self, other):
        return __vis_settle__(self) + other

    def __radd__(self, other):
        return other + __vis_settle__(self)

    # ATTRIBUTE auto-settle, same reasoning as `__getitem__` above: `r.get(...)`
    # or `r.items()` on a still-deferred call is a single-expression use of that
    # ONE result, and an unresolved `__vis_Call__` reaching user space is exactly
    # the wedge issue #97 reported (a bare AttributeError naming an object the
    # caller never created). The names the engine's own plumbing PROBES with
    # `hasattr` stay ABSENT (`send`/`throw`/`close` for coroutines, `keys` for
    # pyify's mapping test) so a probe never silently RUNS the call, and dunders
    # keep normal python semantics — `repr` stays loud, iteration stays refused.
    __vis_never_settle__ = frozenset(("send", "throw", "close", "keys"))

    def __getattr__(self, name):
        if name.startswith("_") or name in __vis_Call__.__vis_never_settle__:
            raise AttributeError(name)
        return getattr(__vis_settle__(self), name)


class __vis_Gather__:
    __slots__ = ("aws", "return_exceptions")

    def __init__(self, aws, return_exceptions=False):
        self.aws = aws
        self.return_exceptions = bool(return_exceptions)

    def __await__(self):
        __vis_r__ = yield self
        if type(__vis_r__) is __vis_Raise__:
            raise __vis_r__.exc
        return __vis_r__


def gather(*aws, return_exceptions=False):
    if len(aws) == 1 and isinstance(aws[0], (list, tuple)):
        aws = list(aws[0])
    return __vis_Gather__(list(aws), return_exceptions)


class __vis_Already__:
    # A trivially-ready awaitable: `await __vis_Already__(v)` immediately yields
    # `v` (the `if False: yield` makes this `__await__` a generator, so the
    # object is awaitable, but it never suspends). Used to make `await` on an
    # already-resolved value a no-op that returns the value.
    __slots__ = ("v",)

    def __init__(self, v):
        self.v = v

    def __await__(self):
        if False:
            yield
        return self.v


def __vis_awaitable__(v):
    # Real awaitables pass through; awaiting a plain value returns it unchanged.
    if isinstance(v, (__vis_Call__, __vis_Gather__)):
        return v
    if __vis_is_awaitable__(v):
        return v
    return __vis_Already__(v)


def __vis_exec_call__(c):
    if c.ran:
        if c.failed:
            # Disposed before it ever ran (a sibling in the same `await gather(...)`
            # failed, or the block abandoned it). Issue #97: the bare "has already
            # failed" text read like a mystery, so say what happened and how to
            # recover instead of leaving the caller to retry the same dead object.
            raise RuntimeError(
                c.nm
                + "(...) never ran: this deferred call was disposed when a sibling"
                + " in the same `await gather(...)` failed, so it holds no result."
                + " Issue the call again in a fresh `await` — do not reuse this object."
            )
        return c.res
    try:
        # Preserve Python argument binding; only the host adapts options-map tools.
        # Flush what the block wrote through a handle it still holds: a tool that
        # reads a just-written file (`git commit -F /tmp/msg`) must not see the
        # buffer instead of the bytes.
        __vis_flush_writes__()
        c.res = c.fn(*c.a, **c.k)
        # COLLAPSE a call that answered with ANOTHER deferred call. Handing a TOOL
        # ITSELF to the pool — `asyncio.to_thread(grep, q)`,
        # `loop.run_in_executor(None, grep, q)`, `create_task(to_thread(grep, q))` —
        # only BUILDS grep's own thunk inside the worker, so the value that came back
        # was an unrun `__vis_Call__`. Binding it hid that (every statement
        # auto-settles), but a `gather` LIST does not settle its slots, so
        # `json.dumps(results[0])` refused an object the caller never created.
        # Collapse HERE: every settle path already funnels through this one call
        # (`__vis_drive__` for `await`, gather children, statements, `r[k]`,
        # `print`), and `__vis_settle__` re-enters this frame for the inner call, so
        # a longer chain unwinds by recursion and a callable that answers with
        # ITSELF dies on Python's own RecursionError instead of a hand-rolled cap.
        if type(c.res) is __vis_Call__ or type(c.res) is __vis_Gather__:
            c.res = __vis_settle__(c.res)
        return c.res
    except BaseException as __vis_exc__:
        # A failed thunk is one-shot too. Do not cache the exception here: a Python
        # traceback points back through this frame to `c`, which would make a retained
        # failed call retain itself plus the callable and payload graph.
        c.failed = True
        # CATCHABILITY is uniform across EVERY settle path. A host tool refusal
        # arrives as a foreign `ExceptionInfo`: a BaseException that is NOT an
        # Exception, so `except Exception:` could not catch it and a refusal blew
        # past the handler written for it and killed the whole block. `__vis_drive__`
        # already wrapped it for the `await` path; wrapping HERE covers the inline
        # ones too (statement settle, `r[k]`, `len(r)`, `print(r)`). It is a no-op
        # for a native Python exception, which keeps its own type and message.
        __vis_wrapped__ = __vis_wrap_tool_exc__(__vis_exc__)
        if __vis_wrapped__ is __vis_exc__:
            raise
        raise __vis_wrapped__ from None
    finally:
        c.ran = True
        # Success, failure, and cancellation all release host callable + arguments.
        c.fn = None
        c.a = ()
        c.k = {}


def __vis_result_who__(__vis_d__):
    # Only a STRING names the tool: a nested schema map may hold an 'op' key of any
    # shape, and its repr is not a tool name.
    __vis_op__ = __vis_d__.get("op")
    if isinstance(__vis_op__, str) and __vis_op__:
        return repr(__vis_op__) + " result"
    return "this result map"


def __vis_key_hint__(__vis_d__, __vis_k__):
    # A missing key: the plain error and the shape of the map, so one look ends
    # the guessing.
    __vis_who__ = __vis_result_who__(__vis_d__)
    if not isinstance(__vis_k__, str):
        return (
            "cannot index " + __vis_who__ + " with " + repr(__vis_k__)
            + ": use a string key. " + __vis_shape_text__(__vis_d__)
        )
    return repr(__vis_k__) + " is not a key of " + __vis_who__ + ". " + __vis_shape_text__(__vis_d__)


class __VisDict__(dict):
    # EVERY map rebuilt from the host boundary: a tool result, each nested map inside
    # it, and `session`. Still a real dict (json / mutation / isinstance / {**d} all
    # work), with two differences that make a shape readable where it is read: a
    # missing key raises the self-describing KeyError above instead of a bare one,
    # and every field the map carries answers by DOT as well as by key. Result shapes
    # are per-tool by design; both halves end a wrong reach at the first guess
    # instead of costing a re-run.
    def __missing__(self, __vis_k__):
        raise KeyError(__vis_key_hint__(self, __vis_k__))

    def __vis_attr_subject__(self):
        # What the attribute hint calls this map: a result names the tool that
        # answered it, a live handle names what it IS.
        return __vis_result_who__(self)

    def __vis_attr_hint__(self, __vis_name__):
        # The ATTRIBUTE twin of `__vis_key_hint__`: the plain error and the shape.
        return (
            self.__vis_attr_subject__() + " has no attribute " + repr(__vis_name__)
            + ". " + __vis_shape_text__(self)
        )

    def __getattr__(self, __vis_name__):
        # The DOT is the other half of the same reach: `r.transcript` is what gets
        # written right after `r['transcript']` answered, and an AttributeError there
        # reads as "this result does not carry it" — so the field is fetched a second
        # time, or the whole tool re-run, for data already in hand. The MAP stays
        # canonical: nothing is added to it, `'out' in r` is still the key test, and
        # dict names (`r.get`, `r.keys`, `r.items`) keep their dict meaning.
        if __vis_name__.startswith("_"):
            # Private and dunder lookups are PROTOCOL probes — copy, pickle, the
            # inspectors — and must stay absent rather than be answered from
            # whatever key happens to share the name.
            raise AttributeError(__vis_name__)
        if __vis_name__ in self:
            return dict.__getitem__(self, __vis_name__)
        raise AttributeError(self.__vis_attr_hint__(__vis_name__))


class __VisResult__(__VisDict__):
    # A __VisDict__ that is a TOOL RESULT. `isinstance(x, __VisResult__)` is the
    # robust, UNFORGEABLE origin marker: a model can only build PLAIN dicts (even
    # one with an 'op' key is a plain dict, never a __VisResult__), so capture never
    # relies on the 'op' key alone. 'op' stays a normal key (the origin, for render).
    # It IS a dict, so it's invisible to the model — json/mutation/isinstance work.
    pass


class __VisShellLogs__:
    __slots__ = ("__vis_shell__",)

    def __init__(self, __vis_shell__):
        self.__vis_shell__ = __vis_shell__

    def __call__(self, offset=None, lines=None, limit=None, **aliases):
        """Use await sh.logs(...) to read a log page."""
        return self.__vis_shell__.__vis_logs__(offset, lines, limit, **aliases)

    def __getitem__(self, key):
        raise TypeError("Read a log page first: page = await sh.logs(...).")


class __VisShell__(__VisResult__):
    # Result and log pages are data. This optional function keeps paging on the
    # same process generation without placing private transport keys in the map.
    __vis_shell_ops__ = frozenset(("shell", "_shell_logs", "_shell_type"))
    __vis_shell_route__ = None

    def __vis_op__(self, name, args):
        route = self.__vis_shell_route__
        if route is not None:
            return route(name, args)
        fn = globals().get(name)
        if fn is None:
            raise RuntimeError(globals()["__vis_process_surface__"]["off"])
        return fn(args)

    @property
    def stdout(self):
        # Quiet compatibility aliases for the guesses Python process APIs invite.
        # Keep them out of the result map and docs: `out` remains canonical.
        return self["out"]

    stderr = stdout
    # A terminal joins stderr to stdout, so `out` holds both; `err` is the same text.
    err = stdout

    # A short foreground call gives a result rather than a handle. A finished
    # result still answers the handle methods that older prompts use.
    __hash__ = object.__hash__

    def done(self):
        return self.get("status") != "running"

    def result(self):
        if not self.done():
            raise InvalidStateError("Result is not ready.")
        return self

    @property
    def logs(self):
        return __VisShellLogs__(self)

    __vis_logs_aliases__ = {
        "n": "lines",
        "tail": "lines",
        "start": "offset",
        "bytes": "limit",
    }
    __vis_log_text_reads__ = frozenset(
        (
            "count",
            "endswith",
            "find",
            "index",
            "lower",
            "lstrip",
            "partition",
            "removeprefix",
            "removesuffix",
            "replace",
            "rfind",
            "rindex",
            "rpartition",
            "rsplit",
            "rstrip",
            "split",
            "splitlines",
            "startswith",
            "strip",
            "upper",
        )
    )

    def __getitem__(self, __vis_key__):
        # A LOG PAGE is the map that carries status and cursors, but its payload is
        # text. Tail-clipping that text is common at the print boundary, so a slice
        # addresses `out` directly while every string key and ordinary dict operation
        # keeps mapping semantics. Other shell stages stay nonsliceable result maps.
        if isinstance(__vis_key__, slice) and dict.get(self, "op") == "_shell_logs":
            return dict.__getitem__(self, "out")[__vis_key__]
        return super().__getitem__(__vis_key__)

    def __vis_log_text_concat__(self, other, reverse):
        # A heading + log page is the unsliced twin of heading + page[-n:]. Preserve
        # the status map everywhere else; only string concatenation reads its payload.
        if dict.get(self, "op") != "_shell_logs" or not isinstance(other, str):
            return NotImplemented
        out = dict.__getitem__(self, "out")
        return other + out if reverse else out + other

    def __add__(self, other):
        return self.__vis_log_text_concat__(other, False)

    def __radd__(self, other):
        return self.__vis_log_text_concat__(other, True)

    def __vis_attr_subject__(self):
        # Every stage of the shell family answers the same map, so the op that
        # produced this one does not narrow the shape the hint describes.
        return "'shell' result"

    def __getattr__(self, __vis_name__):
        # A LOG PAGE carries its payload as text, so the read-only string methods
        # a reader reaches for next — `page.find("@@ -325")`, `page.splitlines()`
        # — answer from `out`, the payload the slice and the concatenations above
        # already read. Only that allowlist is delegated here; every other name is a
        # FIELD of the map, answered by `__VisDict__` above (`sh.wait(30).out` reads
        # what `sh.wait(30)["out"]` does), and mapping names keep their dict meaning.
        if (
            __vis_name__ in self.__vis_log_text_reads__
            and dict.get(self, "op") == "_shell_logs"
        ):
            __vis_out__ = dict.get(self, "out")
            if isinstance(__vis_out__, str):
                return getattr(__vis_out__, __vis_name__)
        return super().__getattr__(__vis_name__)

    def __vis_log_page__(self, args):
        return self.__vis_op__("_shell_logs", args)

    def __vis_log_spec__(self):
        if "_vis_page" not in self.__dict__:
            raise RuntimeError("Shell log paging starts on a log page; use await sh.logs(0, lines=100) first.")
        return self._vis_page

    def __vis_logs__(self, offset=None, lines=None, limit=None, **aliases):
        # Read the log and return NOW — nothing blocks on the caller's behalf.
        # A NEGATIVE offset is the last n LINES (`sh.logs(-50)`), the same
        # reading `cat(path, -50)` has; a positive one is a byte cursor.
        # `lines=10` is the LINE window: the last ten with no offset, the NEXT
        # ten from one (`sh.logs(next_offset, 10)`), and `lines=-10` the ten
        # ABOVE that offset — the window scrolls a long log both ways instead
        # of only forward. Every answer captures this whole read, so `await anext(page, None)`
        # continues it without retyping a cursor and `async for p in page.pages()` walks lazily.
        # A near-miss keyword folds onto the one it means rather than costing the read.
        named = {"offset": offset, "lines": lines, "limit": limit}
        for key, value in aliases.items():
            canonical = self.__vis_logs_aliases__.get(key)
            if canonical is None:
                raise TypeError(
                    "logs: no keyword '%s'. Keywords: offset, lines, limit "
                    "(n/tail mean lines, start means offset)." % key
                )
            if named[canonical] is not None:
                raise TypeError("logs: %s named twice, as '%s' too." % (canonical, key))
            named[canonical] = value
        args = {"id": self["id"]}
        for key in ("offset", "lines", "limit"):
            if named[key] is not None:
                args[key] = int(named[key])
        return self.__vis_log_page__(args)

    def __next__(self):
        raise TypeError("Use await anext(page, None).")

    def __anext__(self):
        return __vis_page_next__(self.__vis_log_spec__())

    def all(self, *args, **kwargs):
        return __vis_page_all__(self.__vis_log_spec__(), *args, **kwargs)

    def pages(self, max_pages=None):
        self.__vis_log_spec__()
        return __vis_page_sequence__(self, max_pages)


class __VisResultList__(list):
    # A host call result whose TOP-LEVEL shape is a LIST (a tool that answers
    # one row per hit). It stays a
    # REAL list — index / iterate / len / json.dumps / {**_}-free code all behave —
    # but ALSO answers the dict probes (.get/.keys/.items/.values) so a uniform
    # `res.get('op')` probe NEVER trips on it. A list has no top-level 'op', so .get
    # returns the default and each row stays reachable by index (res[0]['op']).
    def get(self, __k__, __d__=None):
        return __d__

    def keys(self):
        return []

    def items(self):
        return []

    def values(self):
        return []


class __VisResultStr__(str):
    # A host call result that is a bare STRING (a verb returning plain text). Still a
    # real str, but answers the same dict probes, so `.get('op')` yields None instead of
    # blowing up with a `'str' object has no attribute 'get'` when a probe hits it.
    # .keys()/.items()/.values() are empty — a string has no fields.
    def get(self, __k__, __d__=None):
        return __d__

    def keys(self):
        return []

    def items(self):
        return []

    def values(self):
        return []


def __vis_page_rpc__(request, name):
    route = globals().get("__vis_page_call__")
    if route is not None:
        return route(request)._named(name)

    def checked(reply):
        if isinstance(reply, dict) and (fault := reply.get("__vis_file_error__")):
            cls = ValueError if fault["kind"] == "ValueError" else RuntimeError
            raise cls(fault["message"])
        return reply

    return __vis_task_rpc__("__vis_page_call__", request)._named(name).map(checked)


async def __vis_page_end__():
    raise StopAsyncIteration


def __vis_page_next__(row):
    request = row["next"]
    if request is None:
        return __vis_page_end__()
    return __vis_page_rpc__(request, "anext").map(__vis_as_result__)


__vis_page_default__ = object()


def __vis_page_all__(row, max_pages=__vis_page_default__):
    request = row["all"]
    if request is None:
        raise RuntimeError("The host did not supply a window for this page.")
    if max_pages is not __vis_page_default__:
        request = {**request, "max_pages": max_pages}
    return __vis_page_rpc__(request, "page.all").map(__vis_as_result__)


class __VisTextPage__(__VisResultStr__):
    # Iteration still yields characters. Only the explicit page methods make RPCs.

    def __next__(self):
        raise TypeError("Use await anext(page, None).")

    def __anext__(self):
        return __vis_page_next__(self._vis_page)

    def pages(self, max_pages=None):
        return __vis_page_sequence__(self, max_pages)

    def all(self, max_pages=__vis_page_default__):
        return __vis_page_all__(self._vis_page, max_pages)

    def __reduce__(self):
        return str, (str(self),)


async def __vis_page_sequence__(first, max_pages):
    row = first._vis_page
    request = {**row["all"], "door": "page_pages", "max_pages": max_pages}
    rest = await __vis_page_rpc__(request, "page.pages")
    if max_pages != 0:
        yield first
    for page in rest:
        yield __vis_as_result__(page)


def __vis_page_result__(row):
    data = row.get("data") or {}
    if data.get("op") == "_shell_logs":
        result = __vis_typed_result__(data)
        display = row.get("display")
        if display is not None:
            result._vis_display = display
    else:
        result = __VisTextPage__(row["text"])
        result.next_offset = row["next_offset"]
        result.is_capped = row["next"] is not None
    result._vis_page = row
    return result


def __vis_typed_result__(__vis_d__):
    # Trusted extension objects live in another process. Rebuild only their
    # public data, never their methods, class imports or interpreter references.
    if isinstance(__vis_d__, __VisDict__) or __vis_is_record__(__vis_d__):
        return __vis_d__
    if isinstance(__vis_d__.get("__vis_object__"), str) and isinstance(
        __vis_d__.get("__vis_attrs__"), dict
    ):
        # `vis_records` checks the sequence field, and keeps a model's own
        # `__str__` text, sent by the extension, as the record's `str`.
        return __vis_materialize__(__vis_d__, __vis_typed_value__)
    __vis_t__ = {
        __k__: __vis_typed_value__(__v__) for __k__, __v__ in __vis_d__.items()
    }
    # A tool names its operation with a STRING. A nested map may carry an `op` key
    # of ANY shape — a JSON Schema describes a patch operation as
    # `properties.op = {"const": "replace"}` — and hashing that map against the
    # shell ops raised `cannot use '__VisDict__' as a set element`, killing the
    # WHOLE result before the model saw it. Only a string can name a shell stage
    # or mark a tool result; anything else is just a map.
    __vis_op__ = __vis_t__.get("op")
    if isinstance(__vis_op__, str):
        if __vis_op__ in __VisShell__.__vis_shell_ops__ and "id" in __vis_t__:
            return __VisShell__(__vis_t__)
        return __VisResult__(__vis_t__)
    return __VisDict__(__vis_t__)


def __vis_typed_value__(__vis_v__):
    # ONE value inside a result. Containers are rebuilt so the maps they carry
    # describe themselves too; anything else is handed back untouched, because a
    # result may carry values only the tool knows how to build.
    if isinstance(__vis_v__, dict):
        return __vis_typed_result__(__vis_v__)
    if isinstance(__vis_v__, list):
        return [__vis_typed_value__(__vis_e__) for __vis_e__ in __vis_v__]
    if isinstance(__vis_v__, tuple):
        return tuple(__vis_typed_value__(__vis_e__) for __vis_e__ in __vis_v__)
    return __vis_v__


def __vis_as_result__(__vis_v__, _legacy_paging=None):
    # Normalize a tool result so EVERY value answers the dict probes
    # (.get/.keys/.items/.values) — the shape the model reaches for when it iterates the
    # store. A dict is typed HERE, at the one seam a host answer arrives through: the
    # embedded CPython hands back a plain dict, indistinguishable from one the model
    # built, so the CALL is what makes it a result. A top-level list/tuple/str is
    # re-typed to a probeable subclass that KEEPS its native list/str behavior, so
    # `res.get('op')` is safe on the whole set without an isinstance guard, and a list
    # of results (what `par` answers) carries typed elements. Rare scalars
    # (int/float/None/bytes) pass through.
    if isinstance(__vis_v__, dict):
        page = __vis_v__.get("__vis_page__")
        if isinstance(page, dict):
            return __vis_page_result__(page)
        children = __vis_v__.get("__vis_subagent_tasks__")
        if isinstance(children, list):
            return [__vis_task_handle__(row) for row in children]
        task = __vis_v__.get("__vis_host_task__", __vis_v__.get("__vis_shell_task__"))
        if isinstance(task, dict):
            return __vis_task_handle__(task)
        return __vis_typed_result__(__vis_v__)
    if isinstance(__vis_v__, (__VisResultList__, __VisResultStr__)):
        return __vis_v__
    if isinstance(__vis_v__, (list, tuple)):
        return __VisResultList__(
            [
                __vis_typed_result__(__vis_e__)
                if isinstance(__vis_e__, dict)
                else __vis_e__
                for __vis_e__ in __vis_v__
            ]
        )
    if isinstance(__vis_v__, str):
        return __VisResultStr__(__vis_v__)
    return __vis_v__


def __vis_settle_call__(__vis_c__):
    result = __vis_exec_call__(__vis_c__)
    if __vis_c__.resolve_host_task and isinstance(result, HostTask):
        result = __vis_drive__(__vis_wait_thread_task__(result))
    return __vis_as_result__(__vis_pyify__(result))


async def __vis_wait_thread_task__(task):
    try:
        return await task._await_owned()
    except __vis_cancelled_type__():
        if not await __vis_awaitable__(task.done()):
            await __vis_awaitable__(task.cancel())
        raise


async def __vis_settle_call_async__(call):
    if not call.resolve_host_task:
        return __vis_settle_call__(call)
    result = __vis_exec_call__(call)
    if isinstance(result, HostTask):
        result = await __vis_wait_thread_task__(result)
    return __vis_as_result__(__vis_pyify__(result))


def __vis_pyify__(x):
    # CPython receives host answers already decoded from JSON. They are native
    # Python values, so no language-interop proxy conversion exists or is needed.
    return x


def __vis_slot_thunk__(index, aw, failures):
    # ONE gather slot, wrapped so its failure names the slot it came from.
    # `gather` is all-or-nothing: without this the block sees a bare
    # "ValueError: boom" and no way to tell which of three members raised it.
    # The exception TYPE and traceback are left alone - only the message gains a
    # `[i]` prefix, which is what every transport down to the block's error text
    # carries. `failures` collects the text of every slot that failed, so the
    # one failure the pool raises can name the others.
    # The child runs on a pool thread, inside the `asyncio.timeout` scopes that
    # were open where the gather was written.
    scopes = list(getattr(__vis_scopes__, "stack", None) or ())

    def __vis_slot__():
        outer = getattr(__vis_scopes__, "stack", None)
        __vis_scopes__.stack = list(scopes)
        try:
            return __vis_settle_child__(aw)
        except BaseException as exc:
            # An interrupt is the block's, not this slot's failure: it stays as
            # it came, without `[i]` and outside the failures.
            if not __vis_is_interrupt__(exc):
                __vis_mark_slot__(exc, index)
                failures.append((index, __vis_failure_text__(exc)))
            raise
        finally:
            __vis_scopes__.stack = outer

    return __vis_slot__


def __vis_mark_slot__(exc, index):
    marker = "[" + str(index) + "]"
    try:
        text = str(exc)
    except BaseException:
        return
    if text.startswith(marker):
        # A nested gather already attributed it; the INNER slot is the precise one.
        return
    try:
        exc.args = (marker + " " + text,) + tuple(exc.args[1:])
    except BaseException:
        pass


def __vis_failure_text__(exc):
    # `Type: message`, the way the last line of a traceback reads.
    try:
        text = str(exc)
    except BaseException:
        text = "<unprintable " + type(exc).__name__ + ">"
    return type(exc).__name__ + (": " + text if text else "")


def __vis_name_failures__(exc, failures):
    # The pool raises the FIRST failure by position only once every slot has
    # settled, so that error can name the rest: a write that failed beside it
    # must not pass for one that landed. Only its message grows, by one
    # `also failed:` line per other slot, the way it already carries `[i]`.
    others = sorted(failures)[1:]
    if not others:
        return
    try:
        text = str(exc)
    except BaseException:
        return
    lines = [text] + ["also failed: " + other for _, other in others]
    try:
        exc.args = ("\n".join(lines),) + tuple(exc.args[1:])
    except BaseException:
        pass


def __vis_settle_gather__(v):
    # Normal gather uses the host's bounded worker pool and aggregated failure
    # contract. `return_exceptions=True` settles each slot in guest Python so a
    # native exception keeps its exact Python type instead of crossing the host
    # boundary. This uncommon diagnostic mode is
    # intentionally serial; ordinary gather remains concurrent.
    try:
        if v.return_exceptions:
            out = []
            for aw in v.aws:
                failure = None
                fired = __vis_scopes_fired__()
                try:
                    out.append(__vis_settle_child__(aw))
                except (KeyboardInterrupt, SystemExit):
                    # The block's interrupt is no slot's result: it stops the
                    # gather here, as it would stop asyncio's.
                    raise
                except __vis_cancelled_type__() as exc:
                    # An `asyncio.timeout` deadline cancels the whole gather,
                    # not one slot, as asyncio cancels the task that awaits it.
                    if __vis_scopes_fired__() > fired:
                        raise
                    failure = exc
                except BaseException as exc:
                    failure = exc
                if failure is not None:
                    # Cleared OUTSIDE the handler on purpose: while an exception is
                    # still being handled the interpreter re-attaches its traceback,
                    # so a returned failure would pin this settle frame (and every
                    # awaitable reachable from it) for the caller's whole lifetime.
                    out.append(__vis_clean_exception__(failure))
                    failure = None
            return out
        failures = []
        thunks = [__vis_slot_thunk__(i, a, failures) for i, a in enumerate(v.aws)]
        try:
            return __vis_pyify__(__vis_par__(thunks))
        except Exception as exc:
            __vis_name_failures__(exc, failures)
            raise
    except BaseException:
        # The pool has settled every slot it started before it raises, but
        # user-retained guest Tasks would otherwise keep coroutine frames after a
        # sibling fails. Dispose every guest awaitable before dropping gather's own
        # references; this also clears deferred calls an interrupt left unstarted,
        # including their host callable and payload graph.
        for aw in v.aws:
            try:
                __vis_dispose_awaitable__(aw)
            except BaseException:
                pass
        raise
    finally:
        # A completed gather must not retain coroutine frames/tool arguments.
        v.aws.clear()


# A plain generator is NOT a coroutine: `rows = (r for r in data)` must stay a
# lazy generator, exactly like real python. It only LOOKS awaitable because it
# has `.send`, and auto-settling used to DRIVE it to exhaustion and bind None.
__vis_gen_type__ = __import__("types").GeneratorType
__vis_coro_type__ = __import__("types").CoroutineType


def __vis_is_awaitable__(v):
    # Probe the TYPE, never the instance. An object with a catch-all
    # `__getattr__` answers `hasattr(v, "send")` with a value that is not a
    # method at all: bs4's `Tag.__getattr__` maps ANY missing non-dunder
    # attribute to `self.find(name)`, so `soup.send` is None and the old
    # instance probe dragged every top-level `soup = BeautifulSoup(html, ...)`
    # into `__vis_drive__`, where `it.send(None)` died with
    # "TypeError: 'NoneType' object is not callable".
    # A real awaitable defines `__await__` on its class; a raw coroutine-like
    # driven by hand needs BOTH `send` and `throw` (that pair excludes
    # ordinary objects with an unrelated `.send`, e.g. sockets), and plain
    # generators are lazy values, not awaitables.
    t = type(v)
    if hasattr(t, "__await__"):
        return True
    return (
        hasattr(t, "send")
        and hasattr(t, "throw")
        and not isinstance(v, __vis_gen_type__)
    )


def __vis_settle__(v):
    if isinstance(v, HostTask) or __vis_std_future__(v):
        return v
    if isinstance(v, __vis_Call__):
        # TOP-LEVEL tool result: re-type a list/str payload to the probeable
        # subclass. Without this a
        # LIST-shaped tool return was a PLAIN list, so the documented
        # uniform `res.get('op')` probe blew up with `'list' object has no attribute
        # 'get'` and the print-capture below could not recognise it as a result.
        return __vis_settle_call__(v)
    if isinstance(v, __vis_Gather__):
        return __vis_settle_gather__(v)
    if isinstance(v, __vis_Future__):
        # A Future is a PLACEHOLDER, not work. Every other awaitable a top-level
        # statement binds is something to RUN where it was written, but driving
        # `f = asyncio.Future()` would block the block itself on a value only a
        # sibling thread can set - and nothing else can run while it waits.
        # `await f` and a Future handed to `gather` still wait (see
        # `__vis_settle_child__`).
        return v
    if __vis_is_awaitable__(v):
        return __vis_pyify__(__vis_drive__(v))
    return __vis_pyify__(v)


def __vis_settle_child__(v):
    # GATHER-child settle. A `gather` slot is work by definition, so the one
    # awaitable the top-level settle refuses to drive - a Future - is exactly the
    # thing a sibling slot is expected to complete here.
    if isinstance(v, (__vis_Future__, HostTask)) or __vis_std_future__(v):
        return __vis_pyify__(__vis_drive__(v))
    return __vis_settle__(v)


def __vis_settle_stmt__(v):
    # NESTED-statement settle: run OUR OWN deferred thunk right where the model
    # wrote the statement, and hand every other value straight back. Two identity
    # checks and no `__vis_pyify__` walk — a `for`/`while` body is hot code, and a
    # value that is not a thunk cannot become one. TOP-LEVEL statements keep the
    # full `__vis_settle__`, which also rebuilds foreign proxies into real dicts.
    if type(v) is __vis_Call__ or type(v) is __vis_Gather__:
        return __vis_settle__(v)
    return v


__vis_return_scan_max__ = 1024


def __vis_has_thunk__(v, __vis_d__=0):
    # Is there a deferred call anywhere in this value? EXACT plain containers only,
    # two levels of them, and a bounded element budget: `return rows` in a loop body
    # stays a scan of types with no allocation, so the rebuild below runs only when
    # there is something to settle.
    if type(v) is __vis_Call__ or type(v) is __vis_Gather__:
        return True
    if __vis_d__ > 1:
        return False
    __vis_t__ = type(v)
    if __vis_t__ is dict:
        __vis_seq__ = v.values()
    elif __vis_t__ is tuple or __vis_t__ is list or __vis_t__ is set:
        __vis_seq__ = v
    else:
        return False
    if len(v) > __vis_return_scan_max__:
        return False
    for __e__ in __vis_seq__:
        if __vis_has_thunk__(__e__, __vis_d__ + 1):
            return True
    return False


def __vis_settle_return__(v, __vis_d__=0):
    # RETURN-boundary settle: `return` hands the value to the CALLER, so a thunk
    # riding out in it has left the only scope that could still `await` it. Settle
    # the value AND the thunks inside a plain container the helper built to answer
    # with: `async def m(): g = grep(...); return sess, g` handed back a tuple whose
    # second slot was a raw `__vis_Call__`, and the model only found out blocks
    # later, when `json.dumps` refused an object it never created.
    #
    # This is the ONE settle that also fires inside an `async def`. A coroutine may
    # HOLD an awaitable (`t = asyncio.to_thread(f, x)` ... `await gather(t, u)`) —
    # that is what the nested-statement skip protects — but what it RETURNS is its
    # answer, and `await` on an already-settled value is a no-op
    # (`__vis_AwaitFix__`), so a caller that awaits the returned value still reads
    # the same thing. The cost is that a helper BUILDING a batch for its caller runs
    # it serially at the `return` instead of through the caller's `gather`.
    if type(v) is __vis_Call__ or type(v) is __vis_Gather__:
        return __vis_settle__(v)
    if __vis_d__ > 1 or not __vis_has_thunk__(v, __vis_d__):
        return v
    __vis_t__ = type(v)
    if __vis_t__ is dict:
        return {
            __k__: __vis_settle_return__(__e__, __vis_d__ + 1)
            for __k__, __e__ in v.items()
        }
    if __vis_t__ is list:
        return [__vis_settle_return__(__e__, __vis_d__ + 1) for __e__ in v]
    if __vis_t__ is tuple:
        return tuple(__vis_settle_return__(__e__, __vis_d__ + 1) for __e__ in v)
    if __vis_t__ is set:
        return {__vis_settle_return__(__e__, __vis_d__ + 1) for __e__ in v}
    return v


def __vis_settle_binding__(name):
    g = globals()
    g[name] = __vis_settle__(g[name])
    return g[name]


def __vis_library_awaitable__(aw):
    # Sandbox coroutines and synchronization primitives use the bounded worker
    # pool. Imported awaitables instead belong to their caller's selector loop;
    # moving them to a worker closes shared HTTP transports before client exit.
    if isinstance(aw, HostTask):
        return True
    if isinstance(aw, __vis_Call__):
        return aw.resolve_host_task
    if isinstance(aw, LocalTask):
        return __vis_library_awaitable__(aw.get_coro())
    if isinstance(aw, __vis_Gather__):
        return any(__vis_library_awaitable__(child) for child in aw.aws)
    if not __vis_is_awaitable__(aw):
        return False
    # Only native coroutines own cr_code; deferred instance lookup runs the tool.
    code = aw.cr_code if isinstance(aw, __vis_coro_type__) else None
    if code is None:
        code = getattr(getattr(type(aw), "__await__", None), "__code__", None)
    return code is None or (
        not __vis_is_user_file__(code.co_filename)
        and code.co_filename != __vis_drive__.__code__.co_filename
    )


async def __vis_gather_async__(v):
    import asyncio as std_asyncio

    if globals().get("__vis_package_tools__"):
        library = set(range(len(v.aws)))
    else:
        library = {i for i, aw in enumerate(v.aws) if __vis_library_awaitable__(aw)}
    if not library:
        return __vis_settle_gather__(v)

    async def library_slot(index, aw):
        try:
            if isinstance(aw, __vis_Gather__):
                return await __vis_gather_async__(aw)
            return await __vis_drive_async__(__vis_awaitable__(aw))
        except BaseException as exc:
            if not v.return_exceptions:
                __vis_mark_slot__(exc, index)
            raise

    async def pool_slots():
        if len(library) == len(v.aws):
            return [None] * len(v.aws)
        # Keep original slot numbers and the host pool's failure/cancellation
        # contract. Library slots are values here, never dispatched to workers.
        return __vis_settle_gather__(
            __vis_Gather__(
                [None if i in library else aw for i, aw in enumerate(v.aws)],
                v.return_exceptions,
            )
        )

    slots = sorted(library)
    tasks = []
    try:
        for i in slots:
            tasks.append(std_asyncio.create_task(library_slot(i, v.aws[i])))
        tasks.append(std_asyncio.create_task(pool_slots()))
        completed = await std_asyncio.gather(
            *tasks, return_exceptions=v.return_exceptions
        )
        results = completed[-1]
        if isinstance(results, BaseException):
            raise results
        for i, result in zip(slots, completed[:-1]):
            results[i] = (
                __vis_clean_exception__(result)
                if isinstance(result, BaseException)
                else __vis_pyify__(result)
            )
        return results
    finally:
        # Unlike asyncio.gather's default, Vis settles or cancels every sibling
        # before propagating a failure. Drain before closing coroutine frames.
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await std_asyncio.gather(*tasks, return_exceptions=True)
        for aw in v.aws:
            __vis_dispose_awaitable__(aw)
        v.aws.clear()


async def __vis_drive_async__(coro):
    # Keep Vis' yielded host calls on its bounded pool, but hand library futures
    # back to a real asyncio Task. Libraries (AnyIO, HTTPX) need both that Task's
    # cancellation context and the selector loop, not a manually stepped coroutine.
    import asyncio as std_asyncio

    it = coro.__await__() if hasattr(type(coro), "__await__") else coro
    send = None
    pending_error = None
    try:
        while True:
            try:
                if pending_error is None:
                    yielded = it.send(send)
                else:
                    error, pending_error = pending_error, None
                    yielded = it.throw(error)
            except StopIteration as done:
                return done.value
            try:
                if isinstance(yielded, __vis_Call__):
                    send = await __vis_settle_call_async__(yielded)
                elif isinstance(yielded, __vis_Gather__):
                    send = await __vis_gather_async__(yielded)
                elif yielded is None:
                    await std_asyncio.sleep(0)
                    send = None
                else:
                    if std_asyncio.isfuture(yielded):
                        # Its original __await__ marked it as being awaited. This
                        # adapter is now the Task awaiting it on the same loop.
                        yielded._asyncio_future_blocking = False
                    send = await yielded
            except BaseException as error:
                if isinstance(yielded, (__vis_Call__, __vis_Gather__)):
                    send = __vis_Raise__(__vis_wrap_tool_exc__(error))
                else:
                    pending_error = error
    finally:
        close = getattr(it, "close", None)
        if close is not None:
            close()


def __vis_quiet_interrupts__(loop):
    # The interrupt that stopped a block is that block's error already. The task it
    # left unretrieved is not a second fault, and its log would land in the output.
    def handle(loop, context):
        if not isinstance(context.get("exception"), KeyboardInterrupt):
            loop.default_exception_handler(context)

    loop.set_exception_handler(handle)
    return loop


def __vis_loop_factory__():
    # A POSIX pipe wakes the selector without creating any socket. Network-off
    # sessions still need timers and thread-safe callbacks; the network policy
    # remains unchanged, including its refusal of anonymous Unix sockets.
    import asyncio as std_asyncio
    import os

    class WakeupPipe:
        def __init__(self, fd):
            self.fd = fd

        def fileno(self):
            return self.fd

        def recv(self, size):
            return os.read(self.fd, size)

        def send(self, data):
            return os.write(self.fd, data)

        def close(self):
            fd, self.fd = self.fd, -1
            if fd >= 0:
                os.close(fd)

    if os.name == "nt":
        from asyncio.windows_events import IocpProactor
        from asyncio.windows_utils import PipeHandle
        from _vis_host import wakeup_pipe

        class WindowsLoop(std_asyncio.ProactorEventLoop):
            def __init__(self):
                # The host owns signals. CPython's Proactor constructor installs a
                # socket as its signal wakeup fd; network-off loops must not do so.
                std_asyncio.BaseEventLoop.__init__(self)
                self._proactor = self._selector = IocpProactor()
                self._self_reading_future = None
                self._accept_futures = {}
                self._proactor.set_loop(self)
                try:
                    self._make_self_pipe()
                except BaseException:
                    self._proactor.close()
                    std_asyncio.BaseEventLoop.close(self)
                    raise

            def _make_self_pipe(self):
                reader, writer = wakeup_pipe()
                self._ssock = PipeHandle(reader)
                self._csock = WakeupPipe(writer)
                self._internal_fds += 1

        return __vis_quiet_interrupts__(WindowsLoop())

    import io

    class PosixWakeupPipe(io.FileIO):
        def fileno(self):
            return -1 if self.closed else super().fileno()

        recv = io.FileIO.read
        send = io.FileIO.write

    class Loop(std_asyncio.SelectorEventLoop):
        def _close_self_pipe(self):
            reader = self._ssock
            if reader is not None:
                fd = reader.fileno()
                if fd >= 0:
                    self._remove_reader(fd)
                reader.close()
                self._ssock = None
            writer = self._csock
            if writer is not None:
                writer.close()
                self._csock = None
            self._internal_fds = 0

        def close(self):
            try:
                super().close()
            except (KeyboardInterrupt, std_asyncio.CancelledError):
                if not self.is_running():
                    # SelectorEventLoop.close marks the loop closed before it
                    # closes the selector. Finish that step even if a retry
                    # skips the already closed loop.
                    super().close()
                    if self._selector is not None:
                        self._selector.close()
                        self._selector = None
                raise

        def _make_self_pipe(self):
            reader, writer = os.pipe()
            try:
                os.set_blocking(reader, False)
                os.set_blocking(writer, False)
            except BaseException:
                os.close(reader)
                os.close(writer)
                raise
            self._ssock = PosixWakeupPipe(reader, "rb")
            self._csock = PosixWakeupPipe(writer, "wb")
            self._internal_fds += 1
            self._add_reader(reader, self._read_from_self)

    return __vis_quiet_interrupts__(Loop())


__vis_runners__ = __vis_weakref__.WeakSet()


async def __vis_run_block_coro__(coro):
    import asyncio as std_asyncio

    task = std_asyncio.current_task()
    __vis_runners__.add(task)
    try:
        return await __vis_drive_async__(coro)
    finally:
        __vis_runners__.discard(task)


def __vis_drive__(coro):
    import asyncio as std_asyncio

    # A synchronous auto-settle or the sandbox's asyncio.run can be nested inside
    # the synthetic block coroutine. Its work owns a separate, short-lived loop;
    # restore the suspended caller's loop even on cancellation or failure.
    class BlockRunner(std_asyncio.Runner):
        def close(self):
            # Runner cancels pending Python awaits to close the loop. That is
            # block cleanup, not a request to cancel the host work they awaited.
            self.get_loop()._vis_closing = True
            super().close()

    previous = std_asyncio.events._get_running_loop()
    previous_task = std_asyncio.current_task(previous) if previous is not None else None
    if previous_task is not None:
        std_asyncio.tasks._leave_task(previous, previous_task)
    try:
        std_asyncio.events._set_running_loop(None)
        with BlockRunner(loop_factory=__vis_loop_factory__) as runner:
            host = __vis_sys__.modules.get("_vis_host")
            set_loop = getattr(host, "set_loop", None)
            if set_loop is not None:
                set_loop(runner.get_loop())
            try:
                return runner.run(__vis_run_block_coro__(coro))
            finally:
                if set_loop is not None:
                    set_loop(previous)
    finally:
        std_asyncio.events._set_running_loop(previous)
        if previous_task is not None:
            std_asyncio.tasks._enter_task(previous, previous_task)


def __vis_is_user_file__(name):
    # Every co_filename this runtime compiles a MODEL BLOCK under: the bare
    # `<prog>` the test runner execs under, and the per-block `<prog:N>` names
    # `__vis_register_source__` mints (see there for why they are unique).
    return name == "<prog>" or (name[:6] == "<prog:" and name[-1:] == ">")


__vis_helper_frames_kept__ = 8


def __vis_frame_columns__(code, lasti):
    # 0-based byte columns `(col, end_col)` of instruction `lasti`, or Nones.
    try:
        p = list(code.co_positions())[lasti // 2]
        if p[2] is not None:
            return p[2], p[3]
    except Exception:
        pass
    return None, None


def __vis_helper_frame__(code, line, lasti, repeats):
    # One helper frame for the host to render. `line` counts from the `def`
    # line, the way `defs(name)` shows the helper: the block that defined it
    # is not on screen.
    col, end_col = __vis_frame_columns__(code, lasti)
    return {
        "name": code.co_qualname,
        "line": line - code.co_firstlineno + 1,
        "col": col,
        "end_col": end_col,
        "text": __vis_linecache__.getline(code.co_filename, line).rstrip("\r\n"),
        "repeats": repeats,
    }


def __vis_helper_frames__(frames):
    # The helper frames under the failing block's own, outermost first. A
    # recursion collapses into one frame with its `repeats`. A longer chain
    # keeps its two outermost and its innermost frames around one
    # `{"omitted": n}`, so a deep stack stays a short error.
    runs = []
    for code, line, lasti in frames:
        if runs and runs[-1][0] is code and runs[-1][1:3] == [line, lasti]:
            runs[-1][3] += 1
        else:
            runs.append([code, line, lasti, 1])
    keep = __vis_helper_frames_kept__
    head, tail, omitted = runs, [], 0
    if len(runs) > keep:
        head, tail = runs[:2], runs[2 - keep :]
        omitted = sum(run[3] for run in runs[2 : len(runs) - keep + 2])
    out = [__vis_helper_frame__(*run) for run in head]
    if omitted:
        out.append({"omitted": omitted})
    out.extend(__vis_helper_frame__(*run) for run in tail)
    return out


def __vis_error_pos__(e, block=None):
    # Where `e` failed, as `(line, col, end_col, helpers)`, or None without a
    # user-code frame. The position is the deepest frame of `block`, the
    # `<prog:N>` that raised, because the host renders it against THAT
    # block's source. A helper that an earlier block defined numbers another
    # source, so its frames under that position come back as `helpers`.
    # Without `block`, the outermost user frame names the block.
    frames = []
    tb = getattr(e, "__traceback__", None)
    while tb is not None:
        f = tb.tb_frame
        if __vis_is_user_file__(f.f_code.co_filename):
            frames.append((f.f_code, tb.tb_lineno, f.f_lasti))
        tb = tb.tb_next
    if not frames:
        return None
    if block is None:
        block = frames[0][0].co_filename
    own = [i for i, frame in enumerate(frames) if frame[0].co_filename == block]
    line = col = end_col = None
    if own:
        code, line, lasti = frames[own[-1]]
        col, end_col = __vis_frame_columns__(code, lasti)
    helpers = __vis_helper_frames__(frames[own[-1] + 1 :] if own else frames)
    return (line, col, end_col, helpers)


def __vis_block_stop__(e, block):
    # The StopIteration that left the top level of `block`, or None. A block runs
    # as the coroutine `__vis_main__`, so Python turns that StopIteration into
    # `RuntimeError: coroutine raised StopIteration` and raises it outside every
    # frame of the block. The block wrote no coroutine: it is owed the error that
    # the same lines raise in a script, with the traceback that names the line.
    # A coroutine that the block wrote keeps its RuntimeError: Python raises that
    # one at the `await`, inside the block.
    cause = e.__cause__
    if type(e) is not RuntimeError or not isinstance(cause, StopIteration):
        return None
    tb = cause.__traceback__
    frame = tb.tb_frame if tb is not None else None
    if not __vis_is_block_frame__(frame) or frame.f_code.co_filename != block:
        return None
    return cause


def __vis_err_pos_now__():
    # Compute the failed block's source position, then release its traceback.
    g = globals()
    e = g.get("__vis_err_obj__")
    g["__vis_err_obj__"] = None
    if e is None:
        return g.get("__vis_err_pos__")
    # The runtime reads the position as soon as the block fails, so keep the
    # host data that lives on the exception for a later `__vis_err_host_data__`.
    g["__vis_err_data__"] = getattr(e, "vis_data", None)
    pos = __vis_error_pos__(e, g.get("__vis_err_block__"))
    g["__vis_err_pos__"] = pos
    return pos


def __vis_err_host_data__():
    # HOST-CALLED beside `__vis_err_pos_now__`: whatever the host attached to
    # the tool failure the block died of (`VisToolError.vis_data`), or None
    # when the block died of its own Python. It does NOT release the stashed
    # exception — the position lookup owns that, and keeps this data — so the
    # two reads are order-free.
    g = globals()
    e = g.get("__vis_err_obj__")
    return getattr(e, "vis_data", None) if e is not None else g.get("__vis_err_data__")


def __vis_cancelled_type__():
    from asyncio import CancelledError

    return CancelledError


def __vis_cancelled__(msg=None):
    kind = __vis_cancelled_type__()
    return kind() if msg is None else kind(msg)


def __vis_std_future__(value):
    # Do not import asyncio or ssl in a context that has not used its event loop.
    module = __vis_sys__.modules.get("asyncio")
    future = getattr(module, "Future", None)
    return future is not None and isinstance(value, future)


class InvalidStateError(Exception):
    pass


class __vis_Sleep__:
    # A real blocking sleep wrapped as an awaitable. There is deliberately no
    # selector/event-loop thread. Under gather it runs on the host's bounded,
    # self-reclaiming PLATFORM pool, so blocking work cannot grow an unbounded
    # thread scheduler.
    __slots__ = ("delay", "result")

    def __init__(self, delay, result=None):
        self.delay = float(delay)
        self.result = result

    def _bounded(self, timeout):
        # `wait_for(sleep(10), 0.5)` must give up after 0.5 s, not sleep for ten
        # seconds and then report that it took too long.
        delay = max(0.0, self.delay)
        result = self.result
        self.delay = 0.0
        self.result = None
        if timeout is not None and float(timeout) < delay:
            __vis_interruptible_sleep__(max(0.0, float(timeout)))
            raise TimeoutError()
        __vis_interruptible_sleep__(delay)
        return result

    def __vis_bounded__(self, timeout):
        return __vis_Blocking__(self._bounded, timeout)

    def __await__(self):
        delay, cut = __vis_scope_bound__(max(0.0, self.delay))
        __vis_interruptible_sleep__(delay)
        result = self.result
        # Like a completed coroutine frame, a retained sleep awaitable must not keep
        # an arbitrary result payload alive after handing it to its caller.
        self.delay = 0.0
        self.result = None
        if cut is not None:
            __vis_scope_cancel__(cut)
        if False:
            yield
        return result


def __vis_clean_exception__(exc):
    # Keep stored failures semantic and detached from completed coroutine frames.
    clean = __vis_clone_exception__(__vis_wrap_tool_exc__(exc))
    for attr in ("__traceback__", "__context__", "__cause__"):
        try:
            setattr(clean, attr, None)
        except BaseException:
            pass
    return clean


def __vis_clone_exception__(exc):
    # Raising the object stored on a Task would attach a fresh traceback to that same
    # retained object. Raise a semantic copy while `_exception` remains frame-free.
    if isinstance(exc, __vis_ToolError__):
        return __vis_ToolError__(exc.__vis_orig__, str(exc))
    from vis_runtime import VisToolError

    if isinstance(exc, VisToolError):
        return VisToolError(str(exc), exc.vis_data)
    try:
        return type(exc)(*getattr(exc, "args", (str(exc),)))
    except BaseException:
        return RuntimeError(str(exc))


def __vis_task_payload__(args, fields):
    from vis_runtime import _tool_arg, _tool_records

    payload = {"session": globals().get("__vis_session__"), "args": args, **fields}
    typed = bool(globals().get("__vis_typed_handles__"))
    return __vis_json__.dumps(
        _tool_records(payload), default=lambda value: _tool_arg(value, typed_handles=typed)
    )


def __vis_task_value__(raw):
    from vis_runtime import VisToolError

    reply = __vis_json__.loads(raw)
    if "error" in reply:
        raise VisToolError(reply["error"], reply.get("error_data"))
    return reply.get("value")


def __vis_task_rpc__(op, *args, **fields):
    if callable(registry := globals().get("__vis_task_registry__")):
        if (result := registry(op, args)) is not NotImplemented:
            return result
    from vis_runtime import host_call

    return __vis_start_bound_call__(op, __vis_task_payload__(args, fields), op, __vis_task_value__, host_call)


__vis_host_tasks__ = __import__("weakref").WeakValueDictionary()
__vis_task_callbacks__ = {}
__vis_wait_serial__ = __import__("itertools").count(1)


class _HostWaits:
    """Read the host registry once per loop tick, independent of waiter count."""

    def __init__(self, loop):
        self._loop = loop
        self._active = {}
        self._leaves = []
        self._scheduled = False

    def _schedule(self, *, delay=False):
        if not self._scheduled:
            self._scheduled = True
            if delay:
                self._loop.call_later(0.02, self._poll)
            else:
                self._loop.call_soon(self._poll)

    def enter(self, task, observe):
        token = next(__vis_wait_serial__)
        waiter = self._loop.create_future()
        self._active[token] = (task, waiter, {"token": token, "observation": observe})
        self._schedule()
        return token, waiter

    async def leave(self, task, token):
        self._active.pop(token, None)
        if getattr(self._loop, "_vis_closing", False):
            return
        cleared = self._loop.create_future()
        self._leaves.append((task, {"token": token, "leave": True}, cleared))
        self._schedule()
        await cleared

    def _poll(self):
        self._loop.create_task(self._poll_async())

    async def _poll_async(self):
        active = [(token, task, waiter, options) for token, (task, waiter, options)
                  in self._active.items() if not waiter.done()]
        leaves, self._leaves = self._leaves, []
        requests = [(task._id, options) for _, task, _, options in active]
        requests.extend((task._id, options) for task, options, _ in leaves)
        try:
            if not requests:
                return
            outcomes = await __vis_task_rpc__("_task_await_batch", requests)
            for (token, task, waiter, _), outcome in zip(active, outcomes[:len(active)], strict=True):
                observed = await task._observe(outcome, read=False)
                if observed["state"] != "running":
                    self._active.pop(token, None)
                    if not waiter.done():
                        waiter.set_result(observed["state"])
        except Exception as error:
            for token, _, waiter, _ in active:
                self._active.pop(token, None)
                if not waiter.done():
                    waiter.set_exception(error)
        finally:
            for _, _, cleared in leaves:
                if not cleared.done():
                    cleared.set_result(None)
            self._scheduled = False
            if self._active or self._leaves:
                self._schedule(delay=True)


class HostTask(__vis_ToolHandle__):
    __slots__ = ()

    def _wire_reference(self):
        if self._outcome is None or self._outcome["state"] != "missing":
            return {"__vis_handle__": {"kind": "task", "id": self._id}}
        return None

    def __init__(self, ident, name):
        self._id = ident
        self._host_name = name
        self._view_watch = False
        self._cancel_on_await = False
        self._outcome = None
        self._restore_key = None
        self._host_callbacks = []
        self._fired = False

    def _checkpoint_ref(self):
        return self._id, self._restore_key, self._host_name

    def __repr__(self):
        return "<Task " + self._host_name + ">"

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        raise AttributeError(self._host_name + " is a Task: await it for the tool result")

    def __await__(self):
        return self._await_owned().__await__()

    async def _await_owned(self):
        try:
            return await self._wait(read=True)
        except __vis_cancelled_type__():
            import asyncio as std_asyncio

            loop = std_asyncio.get_running_loop()
            if (self._cancel_on_await and self._outcome is None
                    and not getattr(loop, "_vis_closing", False)):
                await __vis_awaitable__(self.cancel())
            raise

    async def _wait(self, *, read, observe=False):
        import asyncio as std_asyncio

        if self._outcome is not None:
            return self._value() if read else self._outcome["state"]
        loop = std_asyncio.get_running_loop()
        waits = getattr(loop, "_vis_host_waits", None)
        if waits is None:
            waits = loop._vis_host_waits = _HostWaits(loop)
        token, watcher = waits.enter(self, observe)
        try:
            state = await watcher
            if not observe and state == "detached":
                return self
            return await self.result() if read else state
        finally:
            await waits.leave(self, token)

    def _request(self, name, **options):
        return __vis_task_rpc__("_task_await", self._id, options)._named(name)

    async def _observe(self, outcome, *, read):
        if self._outcome is not None:
            return self._outcome
        if outcome["state"] not in ("running", "detached"):
            # The view must apply close state even when its caller only waits.
            if self._view_watch and not read:
                return await self._observe(await self._request("task.result", read=True), read=True)
            if self._view_watch and "value" not in outcome:
                __vis_view_ready__(self._id, None)
            if read:
                if "value" in outcome:
                    outcome["value"] = self._decode(outcome["value"])
                if "snapshot" in outcome:
                    outcome["snapshot"] = self._decode(outcome["snapshot"])
                self._outcome = outcome
                await __vis_task_rpc__("_task_ack", self._id)
            self._notify()
        return outcome

    def _decode(self, value):
        if self._view_watch:
            return __vis_view_ready__(self._id, value)
        if isinstance(value, dict) and isinstance(value.get("__vis_shell_task__"), dict):
            return __vis_task_handle__(value["__vis_shell_task__"])
        return __vis_typed_value__(value)

    def _notify(self):
        if self._fired:
            return
        self._fired = True
        callbacks, self._host_callbacks = self._host_callbacks, []
        __vis_task_callbacks__.pop(self._id, None)
        for fn, context in callbacks:
            self._schedule(fn, context)

    def _schedule(self, fn, context):
        import asyncio as std_asyncio

        std_asyncio.get_running_loop().call_soon(fn, self, context=context)

    def _value(self):
        exc = self._error()
        if exc is not None:
            raise exc
        return self._outcome.get("value")

    def _error(self):
        from vis_runtime import VisToolError

        outcome = self._outcome
        if outcome["state"] == "cancelled":
            raise __vis_cancelled__(outcome.get("message"))
        if outcome["state"] == "failed":
            return VisToolError(outcome["error"], outcome.get("error_data"))
        if outcome["state"] == "missing":
            return LookupError("This Task no longer belongs to the session")
        return None

    def _inspect(self, name, check, *, read=False):
        if self._outcome is not None:
            return __vis_Already__(check(self._outcome))

        async def inspect(outcome):
            return check(await self._observe(outcome, read=read))

        return self._request("task." + name, read=read).then(inspect)

    def done(self):
        return self._inspect("done", lambda outcome: outcome["state"] != "running")

    def cancelled(self):
        return self._inspect("cancelled", lambda outcome: outcome["state"] == "cancelled")

    def result(self):
        def read(outcome):
            if outcome["state"] in ("running", "detached"):
                raise InvalidStateError("Result is not ready.")
            return self._value()

        return self._inspect("result", read, read=True)

    def exception(self):
        def read(outcome):
            if outcome["state"] in ("running", "detached"):
                raise InvalidStateError("Exception is not set.")
            return self._error()

        return self._inspect("exception", read, read=True)

    def cancel(self, msg=None):
        if self._outcome is not None and self._outcome["state"] == "missing":
            return __vis_Already__(False)
        return __vis_task_rpc__("_task_cancel", self._id, msg)._named("task.cancel")

    def cancelling(self):
        if self._outcome is not None:
            return __vis_Already__(self._outcome.get("cancelling", 0))
        return __vis_task_rpc__("_task_cancelling", self._id)._named("task.cancelling")

    def uncancel(self):
        if self._outcome is not None:
            count = max(0, self._outcome.get("cancelling", 0) - 1)
            self._outcome["cancelling"] = count
            return __vis_Already__(count)
        return __vis_task_rpc__("_task_uncancel", self._id)._named("task.uncancel")

    def get_name(self):
        return self._host_name

    def set_name(self, name):
        self._host_name = str(name)
        if self._outcome is None or self._outcome["state"] != "missing":
            return __vis_task_rpc__("_task_rename", self._id, self._host_name)._named("task.set_name")
        return __vis_Already__(None)

    def add_done_callback(self, fn, *, context=None):
        if self._outcome is not None:
            self._schedule(fn, context)
        else:
            if context is None:
                import contextvars

                context = contextvars.copy_context()
            self._host_callbacks.append((fn, context))
            __vis_task_callbacks__[self._id] = self

    def remove_done_callback(self, fn):
        before = len(self._host_callbacks)
        self._host_callbacks = [(cb, ctx) for cb, ctx in self._host_callbacks if cb != fn]
        if not self._host_callbacks:
            __vis_task_callbacks__.pop(self._id, None)
        return before - len(self._host_callbacks)

    def get_coro(self):
        return None

    def get_loop(self):
        import asyncio as std_asyncio

        return std_asyncio.get_running_loop()

    def get_stack(self, *, limit=None):
        return []

    def print_stack(self, *, limit=None, file=None):
        pass


def __vis_host_exception_state__(state):
    return state in ("failed", "missing")


def __vis_install_concurrent_wait__():
    import concurrent.futures as futures

    current = futures.wait
    if getattr(current, "__vis_host_task_type__", None) is HostTask:
        return
    original = getattr(current, "__vis_original_wait__", current)

    def wait(fs, timeout=None, return_when=futures.ALL_COMPLETED):
        tasks = set(fs)
        if any(isinstance(task, HostTask) for task in tasks):
            raise TypeError("For Vis tasks use await asyncio.wait(tasks, timeout=seconds).")
        return original(tasks, timeout, return_when)

    wait.__vis_host_task_type__ = HostTask
    wait.__vis_original_wait__ = original
    futures.wait = wait


class SubagentTask(HostTask):
    __slots__ = ()

    def __init__(self, row):
        super().__init__(row["id"], row["name"])
        self._child_id = row["child_id"]
        self._child_session_id = row["child_session_id"]

    @property
    def id(self):
        return self._child_id

    @property
    def session_id(self):
        return self._child_session_id

    @property
    def task_id(self):
        return self._id

    def _legacy_wire_reference(self):
        return self._child_session_id

    def record(self):
        """Use await task.record() to read the record without consuming the result."""
        if self._outcome is not None and "value" in self._outcome:
            return __vis_Already__(self._outcome["value"])

        def record(fields):
            if fields is None:
                raise LookupError("This subagent Task no longer belongs to the session")
            return __vis_record__("SubagentRecord", fields)

        return __vis_task_rpc__("_task_snapshot", self._id)._named("task.record").map(record)

    def __getattr__(self, name):
        if name == "wait":
            raise AttributeError(
                "Use await asyncio.wait([task], timeout=seconds), then await task.record()."
            )
        return super().__getattr__(name)


class ShellTask(HostTask):
    __slots__ = ()

    def __init__(self, row):
        super().__init__(row["id"], row["name"])
        self._generation = row.get("token", row.get("generation"))
        self._set_snapshot(row["snapshot"])

    def _snapshot_result(self, value, *, preserve_running=False):
        display = None
        if isinstance(value.get("__vis_display__"), str) and isinstance(value.get("value"), dict):
            display, value = value["__vis_display__"], value["value"]
        if preserve_running and value.get("status") == "running" and self._snapshot.get("already_running"):
            value = {**value, "already_running": True}
        result = __VisShell__({"op": "shell", **value})
        result.__vis_shell_route__ = self._shell_op
        with_display = globals().get("__vis_with_display__")
        if display is not None and with_display is not None:
            with_display(result, display)
        return result

    def _set_snapshot(self, value):
        self._snapshot = self._snapshot_result(value)

    def _decode(self, value):
        self._set_snapshot(value)
        return self._snapshot

    async def _observe(self, outcome, *, read):
        observed = await super()._observe(outcome, read=read)
        if self._outcome is None and observed["state"] in ("done", "failed", "cancelled"):
            # A wait sees the end without reading the result. The fields must show it too.
            value = observed.get("snapshot")
            if not isinstance(value, dict):
                value = await self._shell_op("__vis_shell_snapshot__", {"task_id": self._id})
            self._set_snapshot(value)
        return observed

    def _shell_op(self, name, args):
        request = __vis_task_rpc__(name, {**args, "id": self._snapshot["id"], "token": self._generation})
        return request.map(__vis_as_result__) if name != "__vis_shell_snapshot__" else request

    @property
    def task_id(self):
        return self._id

    @property
    def id(self):
        return self._snapshot["id"]

    @property
    def logs(self):
        return self._snapshot.logs

    def type(self, text, is_enter=True):
        if not isinstance(text, str):
            raise TypeError("bash `text` must be a string.")
        if not isinstance(is_enter, bool):
            raise TypeError("bash `is_enter` must be a bool.")
        return self._shell_op("_shell_type", {"text": text, "is_enter": is_enter}).map(lambda _: self)

    def snapshot(self):
        """Use await sh.snapshot() to read process state without waiting for exit."""
        if self._outcome is not None:
            return __vis_Already__(self._snapshot)
        return self._shell_op("__vis_shell_snapshot__", {"task_id": self._id}).map(
            lambda value: self._snapshot_result(value, preserve_running=True)
        )

    def __await__(self):
        # An unbounded wait on a process that never exits stops the whole turn.
        raise TypeError(
            "A shell handle is not awaitable. Use await wait(sh, timeout=seconds), then read sh.exit and sh.out."
        )

    def __getattr__(self, name):
        if name == "wait":
            raise AttributeError(
                "Use await wait(sh, timeout=seconds), then read the fields of sh."
            )
        if name.startswith("_"):
            return super().__getattr__(name)
        return getattr(self._snapshot, name)

    def __getitem__(self, key):
        return self._snapshot[key]

    def get(self, key, default=None):
        return self._snapshot.get(key, default)


__vis_host_task_types__ = {}


def __vis_host_task_type__(base):
    import asyncio as std_asyncio

    cls = __vis_host_task_types__.get(base)
    if cls is None:
        cls = type(base.__name__, (base, std_asyncio.Task), {})
        __vis_host_task_types__[base] = cls
    return cls


def __vis_task_handle__(row):
    ident = row["id"]
    task = __vis_host_tasks__.get(ident)
    if task is None:
        base = {"shell": ShellTask, "subagent": SubagentTask}.get(row.get("kind"), HostTask)
        cls = __vis_host_task_type__(base)
        task = cls(ident, row["name"]) if base is HostTask else cls(row)
        task._restore_key = row.get("restore_key")
        task._cancel_on_await = row.get("cancel_on_await", True)
        if isinstance(task, ShellTask) and task._snapshot.get("already_running"):
            task._cancel_on_await = False
        task._view_watch = row.get("readiness") == "view"
        __vis_host_tasks__[ident] = task
    elif isinstance(task, ShellTask) and "token" in row and task._outcome is None:
        task._set_snapshot(row["snapshot"])
    return task


def __vis_restore_host_task__(ident, key, name):
    # The pickle loader is synchronous. Give its request a loop before the block starts.
    row = __vis_drive__(__vis_task_rpc__("_task_list", ident, key)) if key else None
    if row is not None:
        return __vis_task_handle__(row)
    task = __vis_host_task_type__(HostTask)(ident, name)
    task._outcome = {"state": "missing"}
    return task


def __vis_start_bound_call__(tool, payload, name, decode, transport):
    __vis_flush_writes__()
    ident = transport("__vis_rpc_start__", __vis_json__.dumps({"tool": tool, "payload": payload}))
    task = _RpcTask(ident, name, decode, transport)
    pending = globals().get("__vis_unawaited_calls__")
    if pending is not None:
        frame = __import__("sys")._getframe(1)
        while frame is not None and not __vis_is_user_file__(frame.f_code.co_filename):
            frame = frame.f_back
        task._pending = pending
        pending[task] = (name, None if frame is None else frame.f_lineno)
    return task


class __vis_After__:
    """Apply async postprocessing without delaying the first host request."""

    def __init__(self, request, finish):
        self.request = request
        self.finish = finish

    def __await__(self):
        return self._run().__await__()

    async def _run(self):
        return await self.finish(await self.request)

    def close(self):
        self.request._cancel()


class _RpcTask(HostTask):
    # The interpreter owns the transport future. Observe it locally; on the wire
    # there is one outstanding request and then its reply (or a cancel event).
    def __init__(self, ident, name, decode, transport):
        super().__init__(ident, name)
        self._transport = transport
        self._decode_reply = decode
        self._reply_error = None
        self._pending = None
        self._cancel_on_await = True

    def map(self, fn):
        decode = self._decode_reply
        self._decode_reply = lambda raw: fn(decode(raw))
        return self

    def then(self, finish):
        return __vis_After__(self, finish)

    def _named(self, name):
        self._host_name = name
        if self._pending is not None and (call := self._pending.get(self)) is not None:
            self._pending[self] = (name, call[1])
        return self

    def _observed(self):
        if self._pending is not None:
            if self._outcome is None:
                self._pending[self] = None
            else:
                self._release()

    def _release(self):
        if self._pending is not None and self._pending.get(self) is None:
            self._pending.pop(self, None)
            self._pending = None

    def _error(self):
        return __vis_clone_exception__(self._reply_error) if self._reply_error is not None else super()._error()

    def _wire_reference(self):
        return None  # Not an explicit background handle for the gateway wait tool.

    def _settle_reply(self, raw):
        decode, self._decode_reply = self._decode_reply, None
        try:
            self._outcome = {"state": "completed", "value": decode(raw)}
        except Exception as error:
            self._reply_error = __vis_clean_exception__(error)
            self._outcome = {"state": "failed"}
        self._notify()

    def _poll_reply(self):
        if self._outcome is None:
            try:
                raw = self._transport("__vis_rpc_take__", self._id)
            except RuntimeError as error:
                self._outcome = {"state": "failed", "error": str(error)}
                self._notify()
            else:
                if raw:
                    self._settle_reply(raw)
            if self._outcome is not None:
                self._release()
        return self._outcome or {"state": "running"}

    async def _wait(self, *, read, observe=False):
        import asyncio as std_asyncio

        import sys

        wait = getattr(sys.modules.get("_vis_host"), "wait_rpc", None)
        self._observed()
        if wait is None:
            # Older hosts have only the polling transport.
            while self._poll_reply()["state"] == "running":
                await std_asyncio.sleep(0.01)
        else:
            await wait(self._id, lambda: self._poll_reply()["state"] != "running")
            self._poll_reply()
        return self._value() if read else self._outcome["state"]

    def done(self):
        return self._outcome is not None

    def cancelled(self):
        return (self._outcome or {}).get("state") == "cancelled"

    def result(self):
        if self._outcome is None:
            raise InvalidStateError("Result is not ready.")
        return self._value()

    def exception(self):
        if self._outcome is None:
            raise InvalidStateError("Exception is not set.")
        return self._error()

    async def cancel(self, msg=None):
        return self._cancel(msg)

    def _cancel(self, msg=None):
        self._observed()
        if self._outcome is not None:
            return False
        raw = self._transport("__vis_rpc_cancel__", self._id)
        if raw:
            self._settle_reply(raw)
            self._release()
            return False
        self._outcome = {"state": "cancelled", "message": msg, "cancelling": 1}
        self._release()
        self._notify()
        import sys

        wake = getattr(sys.modules.get("_vis_host"), "wake_rpc", None)
        if wake is not None:
            wake(self._id)
        return True

    def cancelling(self):
        return (self._outcome or {}).get("cancelling", 0)

    def set_name(self, name):
        self._host_name = str(name)

    def uncancel(self):
        if self._outcome is not None:
            self._outcome["cancelling"] = 0
        return 0


def __vis_start_host_task__(name, args, kwargs):
    __vis_flush_writes__()
    import reprlib

    display = [reprlib.repr(value) for value in args]
    display.extend(f"{key}={reprlib.repr(value)}" for key, value in kwargs.items())
    fields = {"tool_args": args, "kwargs": kwargs,
              "call_display": "(" + ", ".join(display) + ")"}
    if globals()["__vis_task_tools__"].get(name) == "rpc":
        def result(raw):
            outcome = __vis_task_value__(raw)
            if outcome["state"] == "completed":
                return __vis_as_result__(outcome.get("value"))
            if outcome["state"] == "cancelled":
                raise __vis_cancelled__(outcome.get("message"))
            from vis_runtime import VisToolError

            raise VisToolError(outcome.get("error", "Task did not complete"), outcome.get("error_data"))

        from vis_runtime import host_call

        return __vis_start_bound_call__("_task_invoke", __vis_task_payload__((name,), fields), name, result, host_call)
    return __vis_task_rpc__("_task_start", name, **fields)._named(name).map(__vis_task_handle__)


class LocalTask:
    # A lazy Task-compatible awaitable. It intentionally has NO global task
    # registry or scheduler thread. Completion/cancellation clears the coroutine
    # reference, preventing finished frames and tool arguments from accumulating
    # in a long-lived sandbox Context.
    __slots__ = ("_aw", "_done", "_cancelled", "_result", "_exception", "_name", "_cancel_message")

    def __init__(self, aw, name=None):
        self._aw = aw
        self._done = False
        self._cancelled = False
        self._result = None
        self._exception = None
        self._name = name
        self._cancel_message = None

    def __await__(self):
        if self._cancelled:
            raise __vis_cancelled__(self._cancel_message)
        if not self._done:
            try:
                self._result = yield from __vis_awaitable__(self._aw).__await__()
            except BaseException as exc:
                self._exception = exc
            finally:
                self._done = True
                self._aw = None
            if self._exception is not None:
                # Cleaned only AFTER the handler has exited: inside `except` the
                # interpreter re-attaches `__traceback__` on unwind, which would keep
                # the finished coroutine/driver frames alive on a retained Task.
                self._exception = __vis_clean_exception__(self._exception)
        if self._cancelled:
            raise __vis_cancelled__(self._cancel_message)
        if self._exception is not None:
            raise __vis_clone_exception__(self._exception) from None
        return self._result

    def cancel(self, msg=None):
        if self._done:
            return False
        self._cancel_message = msg
        self._cancelled = True
        self._done = True
        aw = self._aw
        self._aw = None
        if aw is not self:
            __vis_dispose_awaitable__(aw)
        return True

    def cancelled(self):
        return self._cancelled

    def done(self):
        return self._done

    def result(self):
        if not self._done:
            raise InvalidStateError("Result is not ready.")
        if self._cancelled:
            raise __vis_cancelled__(self._cancel_message)
        if self._exception is not None:
            raise __vis_clone_exception__(self._exception) from None
        return self._result

    def exception(self):
        if not self._done:
            raise InvalidStateError("Exception is not set.")
        if self._cancelled:
            raise __vis_cancelled__(self._cancel_message)
        return self._exception

    def get_name(self):
        return self._name or "Task"

    def set_name(self, name):
        self._name = str(name)

    def get_coro(self):
        return self._aw


def __vis_dispose_awaitable__(aw):
    # Idempotent, recursive disposal for work abandoned before settlement. There is
    # deliberately no registry: ownership follows only explicit Task/Gather links.
    if aw is None:
        return
    if isinstance(aw, HostTask):
        return
    if isinstance(aw, LocalTask):
        aw.cancel()
        return
    if isinstance(aw, __vis_Call__):
        if not aw.ran:
            aw.failed = True
            aw.ran = True
            aw.res = None
            aw.fn = None
            aw.a = ()
            aw.k = {}
        return
    if isinstance(aw, __vis_Gather__):
        for child in list(aw.aws):
            __vis_dispose_awaitable__(child)
        aw.aws.clear()
        return
    try:
        if hasattr(aw, "close"):
            aw.close()
    except BaseException:
        pass


class __vis_FutureMeta__(type):
    def __instancecheck__(cls, value):
        import asyncio as std_asyncio

        return isinstance(value, (__vis_Future__, HostTask, LocalTask, std_asyncio.Future))


class __vis_FutureType__(metaclass=__vis_FutureMeta__):
    # The public type accepts Tasks. Only the private Future is a placeholder.
    def __new__(cls, *, loop=None):
        return __vis_Future__(loop=loop)


class __vis_TaskMeta__(__vis_FutureMeta__):
    def __instancecheck__(cls, value):
        import asyncio as std_asyncio

        return isinstance(value, (HostTask, LocalTask, std_asyncio.Task))


class __vis_TaskType__(__vis_FutureType__, metaclass=__vis_TaskMeta__):
    def __new__(cls, coro, *, loop=None, name=None, context=None):
        return __vis_create_task__(coro, name=name, context=context)


def __vis_create_task__(coro, *, name=None, context=None):
    import asyncio as std_asyncio

    if isinstance(coro, (HostTask, LocalTask, std_asyncio.Future)):
        return coro
    return LocalTask(coro, name)


class __vis_TaskGroup__:
    async def __aenter__(self):
        import asyncio as std_asyncio

        self.group = std_asyncio.TaskGroup()
        await self.group.__aenter__()
        return self

    def create_task(self, coro, *, name=None, context=None):
        task = __vis_create_task__(coro, name=name, context=context)
        self.group.create_task(
            task._await_owned() if isinstance(task, HostTask) else __vis_drive_async__(task),
            name=name, context=context,
        )
        return task

    async def __aexit__(self, typ, val, tb):
        return await self.group.__aexit__(typ, val, tb)


async def __vis_wait_for__(aw, timeout):
    import asyncio as std_asyncio

    bounded = getattr(aw, "__vis_bounded__", None)
    if timeout is not None and bounded is not None:
        return await __vis_drive_async__(bounded(float(timeout)))
    if not isinstance(aw, HostTask):
        task = __vis_create_task__(aw)
        if isinstance(task, LocalTask) and timeout is not None and timeout <= 0:
            task.cancel()
            raise TimeoutError()
        return await std_asyncio.wait_for(__vis_drive_async__(task), timeout)
    if isinstance(aw, _RpcTask):
        aw._observed()
    if await __vis_awaitable__(aw.done()):
        return await __vis_awaitable__(aw.result())
    if timeout is not None and timeout <= 0 and not aw._cancel_on_await:
        raise TimeoutError()
    deadline = std_asyncio.timeout(timeout)
    try:
        async with deadline:
            return await aw._wait(read=True, observe=True)
    except TimeoutError as timeout_error:
        if not deadline.expired() or not aw._cancel_on_await:
            raise
        await __vis_awaitable__(aw.cancel())
        try:
            return await aw._wait(read=True, observe=True)
        except __vis_cancelled_type__() as cancelled:
            raise timeout_error from cancelled


async def __vis_wait__(aws, *, timeout=None, return_when="ALL_COMPLETED"):
    import asyncio as std_asyncio

    if return_when not in ("FIRST_COMPLETED", "FIRST_EXCEPTION", "ALL_COMPLETED"):
        raise ValueError("Invalid return_when value")
    tasks = {__vis_create_task__(aw) for aw in aws}
    if not tasks:
        raise ValueError("Set of Tasks is empty.")
    watchers = {
        std_asyncio.create_task(t._wait(read=False, observe=True)): t
        for t in tasks if isinstance(t, HostTask)
    }
    local = {
        std_asyncio.create_task(__vis_drive_async__(t)): t
        for t in tasks if isinstance(t, LocalTask)
    }
    watchers.update(local)
    pending = (tasks - set(watchers.values())) | set(watchers)
    completed = set()
    deadline = None if timeout is None else __vis_time__.monotonic() + float(timeout)
    try:
        while pending:
            left = None if deadline is None else max(0, deadline - __vis_time__.monotonic())
            done, pending = await std_asyncio.wait(
                pending, timeout=left, return_when=std_asyncio.FIRST_COMPLETED
            )
            if not done:
                break
            failed = False
            for slot in done:
                if slot in watchers and slot not in local:
                    failed |= __vis_host_exception_state__(slot.result())
                    completed.add(watchers[slot])
                else:
                    completed.add(local.get(slot, slot))
                    if return_when == "FIRST_EXCEPTION" and not slot.cancelled():
                        failed |= slot.exception() is not None
            if return_when == "FIRST_COMPLETED" or (failed and return_when == "FIRST_EXCEPTION"):
                break
        return completed, tasks - completed
    finally:
        for watcher in watchers:
            if watcher not in local and not watcher.done():
                watcher.cancel()
        observers = set(watchers) - set(local)
        if observers:
            await std_asyncio.gather(*observers, return_exceptions=True)


def __vis_shield__(aw):
    import asyncio as std_asyncio

    if not isinstance(aw, HostTask):
        return std_asyncio.shield(__vis_drive_async__(__vis_create_task__(aw)))

    outer = std_asyncio.get_running_loop().create_future()
    observer = std_asyncio.create_task(aw._wait(read=True, observe=True))

    def deliver(done):
        if outer.done():
            return
        if done.cancelled():
            outer.cancel()
        elif done.exception() is not None:
            outer.set_exception(done.exception())
        else:
            outer.set_result(done.result())

    def release(done):
        if done.cancelled():
            observer.cancel()

    observer.add_done_callback(deliver)
    outer.add_done_callback(release)
    return outer


def __vis_all_tasks__(loop=None):
    import asyncio as std_asyncio

    result = {t for t in std_asyncio.all_tasks(loop) if t not in __vis_runners__}
    if globals().get("__vis_task_registry__"):
        return __vis_task_rpc__("_task_list")._named("asyncio.all_tasks").map(
            lambda rows: result | {__vis_task_handle__(row) for row in rows}
        )
    return result


def __vis_to_thread__(func, /, *args, **kwargs):
    # The deferred call is dispatched by gather on the same bounded platform
    # executor as tools; it never creates a guest thread or a per-call executor.
    name = getattr(func, "__name__", "to_thread")
    # Only a Task tool starts work that this call owns. A plain function can
    # return an existing Task as a value, and must return it unchanged.
    resolve_host_task = (
        type(func) is type(__vis_to_thread__)
        and getattr(func, "__vis_is_tool__", False)
        and bool((globals().get("__vis_task_tools__") or {}).get(name))
    )
    return __vis_Call__(func, args, kwargs, name, resolve_host_task=resolve_host_task)


class QueueEmpty(Exception):
    pass


class QueueFull(Exception):
    pass


class BrokenBarrierError(RuntimeError):
    pass


__vis_sync_cache__ = {}


def __vis_sync_mod__():
    # LAZY on purpose: this runtime source is eval'd into EVERY sandbox context
    # and `import threading` costs ~13 ms there, so a block that never builds a
    # lock, queue or future must not pay for one that does. After the first build
    # it is a dict hit.
    ns = __vis_sync_cache__.get("ns")
    if ns is None:
        ns = __vis_sync_cache__["ns"] = __vis_sliced_sync__()
    return ns


def __vis_sliced_sync__():
    # threading's primitives with every wait SLICED. The host stops a timed-out
    # block with an asynchronous KeyboardInterrupt, which CPython raises only
    # between bytecodes. A waiter parked in ONE native acquire runs none, so an
    # `await` on a future that nothing completes could not be stopped, and the
    # host retired the whole interpreter instead. `vis_runtime` slices the
    # `threading` waits for the whole process, so these are threading's own.
    import threading
    import types

    from vis_runtime import sliced_acquire

    return types.SimpleNamespace(
        acquire=sliced_acquire,
        Lock=threading.Lock,
        get_ident=threading.get_ident,
        BrokenBarrierError=threading.BrokenBarrierError,
        Condition=threading.Condition,
        Event=threading.Event,
        Semaphore=threading.Semaphore,
        BoundedSemaphore=threading.BoundedSemaphore,
        Barrier=threading.Barrier,
    )


class __vis_Blocking__:
    # An awaitable whose wait is a REAL blocking wait, exactly like
    # `__vis_Sleep__`: there is no event loop to hand control to, so a primitive
    # that must WAIT blocks the carrier thread it was awaited on. That is what
    # makes these primitives mean anything here - `gather` settles its children
    # on the host's bounded PLATFORM pool, so the awaitable that blocks and the
    # one that will release it really do run on two threads.
    #
    # `fn(timeout)` returns the result or raises TimeoutError when the deadline
    # expires. `__vis_bounded__` is the seam `__vis_wait_for__` pushes a real
    # deadline through, so `wait_for(q.get(), 0.5)` bounds the WAIT instead of
    # noticing afterwards that it already took too long.
    __slots__ = ("fn", "timeout")

    def __init__(self, fn, timeout=None):
        self.fn = fn
        self.timeout = timeout

    def __vis_bounded__(self, timeout):
        return __vis_Blocking__(self.fn, timeout)

    def __await__(self):
        fn = self.fn
        # Like a completed coroutine frame, a settled wait must not keep the
        # primitive - or a payload bound into the callable - alive.
        self.fn = None
        if fn is None:
            raise RuntimeError("this wait was already awaited")
        timeout, cut = __vis_scope_bound__(self.timeout)
        if cut is None:
            result = fn(timeout)
        else:
            expired = False
            try:
                result = fn(timeout)
            except TimeoutError:
                # Before the deadline, the TimeoutError is the wait's own result.
                if __vis_time__.monotonic() < cut._when - 0.001:
                    raise
                expired = True
            if expired:
                __vis_scope_cancel__(cut)
        if False:
            yield
        return result


def __vis_ident__():
    # WHICH gather child is calling. Ownership of a guest lock or condition is
    # per THREAD here, because `gather` settles its children on the host's real
    # platform pool - there is no single loop thread that could stand in for it.
    return __vis_sync_mod__().get_ident()


class __vis_Lock__:
    # asyncio.Lock over one guest lock: an uncontended acquire returns at once, a
    # contended one blocks until the holding sibling releases it. The OWNER is
    # tracked here, by thread ident: a guest lock is not owner-aware, so without
    # this a child could release a lock a SIBLING holds (issue #155).
    __slots__ = ("_lock", "_owner")

    def __init__(self):
        self._lock = __vis_sync_mod__().Lock()
        self._owner = None

    def locked(self):
        return self._lock.locked()

    def _is_owner(self):
        # Only the owner ever writes `_owner`, and it writes None before it
        # releases, so a sibling reading it can never see a stale ident.
        owner = self._owner
        return owner is not None and owner == __vis_ident__()

    def _acquire(self, timeout=None):
        timeout = None if timeout is None else float(timeout)
        held = []
        try:
            if not __vis_sync_mod__().acquire(self._lock, timeout, held):
                raise TimeoutError()
            self._owner = __vis_ident__()
            return True
        except BaseException:
            # An interrupt after the lock was taken fails the acquire, so the
            # lock must not stay taken with no owner to release it.
            if held:
                self._owner = None
                self._lock.release()
            raise

    def acquire(self):
        return __vis_Blocking__(self._acquire)

    def release(self):
        # A guest lock refuses an unowned release exactly as asyncio's does - but
        # the guest lock underneath refuses only a FULLY unlocked one, so the
        # cross-child case is refused here.
        if not self._is_owner():
            raise RuntimeError(
                "cannot release un-acquired lock: this gather child does not hold it"
            )
        self._owner = None
        self._lock.release()

    async def __aenter__(self):
        await self.acquire()
        return None

    async def __aexit__(self, typ, val, tb):
        # A condition wait interrupted while it took the lock back does not hold it.
        if typ is None or self._is_owner():
            self.release()
        return False


class __vis_Event__:
    __slots__ = ("_event",)

    def __init__(self):
        self._event = __vis_sync_mod__().Event()

    def is_set(self):
        return self._event.is_set()

    def set(self):
        self._event.set()

    def clear(self):
        self._event.clear()

    def _wait(self, timeout=None):
        if self._event.wait(timeout):
            return True
        raise TimeoutError()

    def wait(self):
        return __vis_Blocking__(self._wait)


class __vis_Semaphore__:
    __slots__ = ("_sem",)
    _factory = "Semaphore"

    def __init__(self, value=1):
        self._sem = getattr(__vis_sync_mod__(), type(self)._factory)(value)

    def locked(self):
        # A take-and-give-back probe: threading's semaphore reports its count
        # only through a private attribute, and this answer is exactly as racy as
        # asyncio's own (the value can change the moment it is returned).
        if self._sem.acquire(False):
            self._sem.release()
            return False
        return True

    def _acquire(self, timeout=None):
        if self._sem.acquire(True, timeout):
            return True
        raise TimeoutError()

    def acquire(self):
        return __vis_Blocking__(self._acquire)

    def release(self):
        self._sem.release()

    async def __aenter__(self):
        await self.acquire()
        return None

    async def __aexit__(self, typ, val, tb):
        self._sem.release()
        return False


class __vis_BoundedSemaphore__(__vis_Semaphore__):
    __slots__ = ()
    _factory = "BoundedSemaphore"


class __vis_Condition__:
    # Built on a plain guest lock, never threading's default RLock: asyncio's
    # condition is NOT reentrant, and a reentrant one would answer `locked()`
    # with False on the very thread that holds it.
    #
    # Ownership is tracked by `__vis_Lock__`, never left to
    # `threading.Condition._is_owned()`. That one is an acquire-PROBE - it
    # answers "is this lock held by ANYONE" - which means nothing once `gather`
    # settles children on real threads: a non-owner's `notify()` passed the
    # probe while a SIBLING held the lock, and a non-owner's `wait()` passed it
    # too and then released that sibling's lock, after which the true owner's
    # own `notify()` died with threading's internal "cannot notify on
    # un-acquired lock" while the waiting child blocked forever. Owner-checked,
    # each of those is one clean refusal, raised in the child that made the call.
    __slots__ = ("_lock", "_cond")

    def __init__(self, lock=None):
        self._lock = lock if isinstance(lock, __vis_Lock__) else __vis_Lock__()
        self._cond = __vis_sync_mod__().Condition(self._lock._lock)

    def locked(self):
        return self._lock.locked()

    def _acquire(self, timeout=None):
        return self._lock._acquire(timeout)

    def acquire(self):
        return __vis_Blocking__(self._acquire)

    def release(self):
        self._lock.release()

    def _require_owner(self, verb):
        if not self._lock._is_owner():
            raise RuntimeError(
                "cannot "
                + verb
                + " on un-acquired lock: this gather child must hold the condition"
                + " (`async with cond:`) around the call"
            )

    def _wait_raw(self, timeout=None):
        self._require_owner("wait")
        # The wait RELEASES the lock and re-acquires it before returning, on the
        # error path too - so ownership is dropped and restored around it.
        self._lock._owner = None
        lost = False
        try:
            return self._cond.wait(timeout)
        except BaseException as e:
            lost = getattr(e, "vis_lock_lost", None) is self._lock._lock
            raise
        finally:
            if not lost:
                self._lock._owner = __vis_ident__()

    def _wait(self, timeout=None):
        if self._wait_raw(timeout):
            return True
        raise TimeoutError()

    def wait(self):
        return __vis_Blocking__(self._wait)

    def _wait_for(self, predicate, timeout=None):
        # threading's own `wait_for` loop, re-expressed on `_wait_raw` so every
        # slice keeps the ownership bookkeeping above.
        endtime = None
        waittime = timeout
        result = predicate()
        while not result:
            if waittime is not None:
                if endtime is None:
                    endtime = __vis_time__.monotonic() + waittime
                else:
                    waittime = endtime - __vis_time__.monotonic()
                    if waittime <= 0:
                        break
            self._wait_raw(waittime)
            result = predicate()
        if not result:
            raise TimeoutError()
        return result

    def wait_for(self, predicate):
        return __vis_Blocking__(lambda timeout, p=predicate: self._wait_for(p, timeout))

    def notify(self, n=1):
        self._require_owner("notify")
        self._cond.notify(n)

    def notify_all(self):
        self._require_owner("notify")
        self._cond.notify_all()

    async def __aenter__(self):
        await self.acquire()
        return None

    async def __aexit__(self, typ, val, tb):
        # A wait interrupted while it took the lock back does not hold it.
        if typ is None or self._lock._is_owner():
            self._lock.release()
        return False


class __vis_Barrier__:
    __slots__ = ("_barrier",)

    def __init__(self, parties):
        self._barrier = __vis_sync_mod__().Barrier(parties)

    @property
    def parties(self):
        return self._barrier.parties

    @property
    def n_waiting(self):
        return self._barrier.n_waiting

    @property
    def broken(self):
        return self._barrier.broken

    def _wait(self, timeout=None):
        try:
            return self._barrier.wait(timeout)
        except __vis_sync_mod__().BrokenBarrierError as exc:
            raise BrokenBarrierError(*exc.args) from None

    def wait(self):
        return __vis_Blocking__(self._wait)

    def abort(self):
        self._barrier.abort()

    def reset(self):
        self._barrier.reset()


class __vis_Queue__:
    # asyncio.Queue over ONE guest condition. It deliberately does not wrap
    # `queue.Queue`: that one cannot bound `join()`, and an unbounded wait is the
    # single worst failure mode here - it hangs the whole turn, because no loop
    # can cancel the waiter from outside.
    __slots__ = ("_items", "_maxsize", "_cond", "_unfinished")

    def __init__(self, maxsize=0):
        mod = __vis_sync_mod__()
        self._maxsize = int(maxsize)
        self._unfinished = 0
        self._cond = mod.Condition(mod.Lock())
        self._init()

    def _init(self):
        import collections

        self._items = collections.deque()

    def _push(self, item):
        self._items.append(item)

    def _pop(self):
        return self._items.popleft()

    @property
    def maxsize(self):
        return self._maxsize

    def qsize(self):
        with self._cond:
            return len(self._items)

    def empty(self):
        with self._cond:
            return not self._items

    def _is_full(self):
        return 0 < self._maxsize <= len(self._items)

    def full(self):
        with self._cond:
            return self._is_full()

    def put_nowait(self, item):
        with self._cond:
            if self._is_full():
                raise QueueFull()
            self._push(item)
            self._unfinished += 1
            self._cond.notify_all()

    def _put(self, item, timeout=None):
        with self._cond:
            if not self._cond.wait_for(lambda: not self._is_full(), timeout):
                raise TimeoutError()
            self._push(item)
            self._unfinished += 1
            self._cond.notify_all()

    def put(self, item):
        return __vis_Blocking__(lambda timeout, v=item: self._put(v, timeout))

    def get_nowait(self):
        with self._cond:
            if not self._items:
                raise QueueEmpty()
            item = self._pop()
            self._cond.notify_all()
            return item

    def _get(self, timeout=None):
        with self._cond:
            if not self._cond.wait_for(lambda: bool(self._items), timeout):
                raise TimeoutError()
            item = self._pop()
            self._cond.notify_all()
            return item

    def get(self):
        return __vis_Blocking__(self._get)

    def task_done(self):
        with self._cond:
            if self._unfinished <= 0:
                raise ValueError("task_done() called too many times")
            self._unfinished -= 1
            self._cond.notify_all()

    def _join(self, timeout=None):
        with self._cond:
            if not self._cond.wait_for(lambda: self._unfinished == 0, timeout):
                raise TimeoutError()

    def join(self):
        return __vis_Blocking__(self._join)


class __vis_LifoQueue__(__vis_Queue__):
    __slots__ = ()

    def _init(self):
        self._items = []

    def _pop(self):
        return self._items.pop()


class __vis_PriorityQueue__(__vis_Queue__):
    __slots__ = ()

    def _init(self):
        self._items = []

    def _push(self, item):
        import heapq

        heapq.heappush(self._items, item)

    def _pop(self):
        import heapq

        return heapq.heappop(self._items)


class __vis_Future__:
    # The one primitive that exists so two THREADS can hand a value to each
    # other: a `gather` child completes it, a sibling awaits it. Callbacks run on
    # the completing thread - there is no loop to schedule them onto.
    __slots__ = ("_event", "_lock", "_result", "_exception", "_cancelled", "_callbacks")

    def __init__(self, *, loop=None):
        mod = __vis_sync_mod__()
        self._event = mod.Event()
        self._lock = mod.Lock()
        self._result = None
        self._exception = None
        self._cancelled = False
        self._callbacks = []

    def get_loop(self):
        return __vis_asyncio__

    def done(self):
        return self._event.is_set()

    def cancelled(self):
        return self._cancelled

    def _settle(self, cancelled=False, result=None, exception=None):
        with self._lock:
            if self._event.is_set():
                raise InvalidStateError("Future is already done.")
            self._cancelled = cancelled
            self._result = result
            self._exception = exception
            callbacks = self._callbacks
            self._callbacks = []
        self._event.set()
        for callback in callbacks:
            callback(self)

    def set_result(self, result):
        self._settle(result=result)

    def set_exception(self, exception):
        self._settle(exception=__vis_clean_exception__(exception))

    def cancel(self, msg=None):
        if self._event.is_set():
            return False
        self._settle(cancelled=True)
        return True

    def add_done_callback(self, callback, *, context=None):
        with self._lock:
            if not self._event.is_set():
                self._callbacks.append(callback)
                return None
        callback(self)
        return None

    def remove_done_callback(self, callback):
        with self._lock:
            kept = [c for c in self._callbacks if c != callback]
            removed = len(self._callbacks) - len(kept)
            self._callbacks = kept
        return removed

    def _wait(self, timeout=None):
        if not self._event.wait(timeout):
            raise TimeoutError()
        if self._cancelled:
            raise __vis_cancelled__()
        if self._exception is not None:
            raise __vis_clone_exception__(self._exception) from None
        return self._result

    def result(self, timeout=None):
        # asyncio's `Future.result()` refuses a pending future; the
        # `concurrent.futures` one blocks with a timeout, and
        # `run_coroutine_threadsafe` hands callers that shape. Both are honoured.
        if timeout is None and not self._event.is_set():
            raise InvalidStateError("Result is not set.")
        return self._wait(timeout)

    def exception(self, timeout=None):
        if timeout is None and not self._event.is_set():
            raise InvalidStateError("Exception is not set.")
        if not self._event.wait(timeout):
            raise TimeoutError()
        if self._cancelled:
            raise __vis_cancelled__()
        return self._exception

    def __vis_bounded__(self, timeout):
        return __vis_Blocking__(self._wait, timeout)

    def __await__(self):
        return __vis_Blocking__(self._wait).__await__()


class __vis_Settled__:
    # One finished slot of `as_completed`, handed back as an awaitable so the
    # `for aw in as_completed(...): await aw` idiom keeps working.
    __slots__ = ("ok", "value")

    def __init__(self, ok, value):
        self.ok = ok
        self.value = value

    def __await__(self):
        value = self.value
        self.value = None
        if False:
            yield
        if not self.ok:
            raise __vis_clone_exception__(value) from None
        return value


class __vis_Slot__:
    # Wraps ONE `as_completed` child so a failure is RECORDED instead of raised:
    # concurrent gather aborts every sibling on the first exception, and
    # `as_completed` owes the caller the other results.
    __slots__ = ("aw", "sink", "lock")

    def __init__(self, aw, sink, lock):
        self.aw = aw
        self.sink = sink
        self.lock = lock

    def __await__(self):
        ok = True
        try:
            value = yield from __vis_awaitable__(self.aw).__await__()
        except BaseException as exc:
            value = exc
            ok = False
        self.aw = None
        if not ok:
            value = __vis_clean_exception__(value)
        with self.lock:
            self.sink.append(__vis_Settled__(ok, value))
        return None


def __vis_as_completed__(aws, *, timeout=None):
    aws = tuple(aws)
    if any(isinstance(aw, HostTask) for aw in aws):
        import asyncio as std_asyncio

        async def observe(aw):
            if isinstance(aw, HostTask):
                await aw._wait(read=False, observe=True)
                return aw
            return await __vis_drive_async__(aw)

        async def read(slot):
            result = await slot
            if isinstance(result, HostTask) and result.done():
                return result.result()
            return result

        for slot in std_asyncio.as_completed(map(observe, aws), timeout=timeout):
            yield read(slot)
        return
    # Real asyncio STREAMS completions; this cannot - the driver is one thread
    # and `gather` is where concurrency lives - so the whole batch is settled
    # CONCURRENTLY first and handed back in COMPLETION order, which is the part
    # callers actually depend on. An early `break` therefore saves no work.
    mod = __vis_sync_mod__()
    lock = mod.Lock()
    done = []
    started = __vis_time__.monotonic()
    __vis_settle__(__vis_Gather__([__vis_Slot__(aw, done, lock) for aw in aws], False))
    if timeout is not None and __vis_time__.monotonic() - started > float(timeout):
        raise TimeoutError()
    yield from done


__vis_scopes__ = __vis_thread__._local()


def __vis_scope_bound__(timeout):
    # A wait's `timeout` cut to the nearest `asyncio.timeout` deadline of this
    # thread, and the scope that cuts it, or None when the wait ends first. The
    # thread that entered a scope sees its deadline once, like asyncio's one
    # cancel; a gather child sees it on every wait.
    stack = getattr(__vis_scopes__, "stack", None)
    if not stack:
        return timeout, None
    me = __vis_thread__.get_ident()
    cut = None
    for scope in stack:
        if scope._when is None or (scope._fired and scope._owner == me):
            continue
        if cut is None or scope._when < cut._when:
            cut = scope
    if cut is None:
        return timeout, None
    left = max(0.0, cut._when - __vis_time__.monotonic())
    if timeout is not None and timeout <= left:
        return timeout, None
    return left, cut


def __vis_scopes_fired__():
    # How many `asyncio.timeout` scopes this thread entered have fired.
    me = __vis_thread__.get_ident()
    stack = getattr(__vis_scopes__, "stack", None) or ()
    return sum(1 for scope in stack if scope._fired and scope._owner == me)


def __vis_scope_cancel__(scope):
    # The deadline of `scope` ended a wait: cancel, as asyncio cancels the task.
    if scope._owner == __vis_thread__.get_ident():
        scope._fired = True
    raise __vis_cancelled__()


class __vis_Timeout__:
    # `async with asyncio.timeout(s)` with no event loop to cancel the task. The
    # deadline goes into every wait of the runtime's own primitives, and a wait
    # that it ends raises CancelledError, which the exit turns into TimeoutError.
    # A blocking call that is not one of these waits (a host tool, plain Python)
    # cannot be stopped from outside, so the deadline is also checked on exit.
    __slots__ = ("_when", "_expired", "_fired", "_owner")

    def __init__(self, when):
        self._when = when
        self._expired = False
        self._fired = False
        self._owner = None

    def when(self):
        return self._when

    def reschedule(self, when):
        self._when = when
        self._fired = False

    def expired(self):
        return self._expired

    async def __aenter__(self):
        self._owner = __vis_thread__.get_ident()
        stack = getattr(__vis_scopes__, "stack", None)
        if stack is None:
            stack = __vis_scopes__.stack = []
        stack.append(self)
        return self

    async def __aexit__(self, typ, val, tb):
        stack = getattr(__vis_scopes__, "stack", None) or []
        for i in range(len(stack) - 1, -1, -1):
            if stack[i] is self:
                del stack[i]
                break
        if self._fired or (
            self._when is not None and __vis_time__.monotonic() >= self._when
        ):
            self._expired = True
            if typ is None or issubclass(typ, __vis_cancelled_type__()):
                raise TimeoutError()
        return False


class __vis_Runner__:
    # `asyncio.Runner` is a context manager around `run`; there is no loop to own
    # or close, so it is exactly that and nothing more.
    __slots__ = ()

    def __init__(self, *, debug=None, loop_factory=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, typ, val, tb):
        return False

    def run(self, coro, *, context=None):
        return __vis_drive__(coro)

    def get_loop(self):
        return __vis_asyncio__

    def close(self):
        return None


class __vis_AsyncioMeta__(type):
    @property
    def CancelledError(cls):
        return __vis_cancelled_type__()

    # Every name real asyncio has that this runtime deliberately does NOT. The
    # answer stays an AttributeError - feature probes must keep getting False
    # from `hasattr` - but one that says WHY and what to reach for instead of
    # "type object '__vis_asyncio__' has no attribute 'open_connection'".
    __vis_absent__ = {
        "open_connection": "no selector loop owns sockets here - use `requests`/`httpx`",
        "open_unix_connection": "no selector loop owns sockets here",
        "start_server": "the sandbox does not serve asyncio sockets",
        "start_unix_server": "the sandbox does not serve asyncio sockets",
        "StreamReader": "streams need a selector loop",
        "StreamWriter": "streams need a selector loop",
        "create_subprocess_exec": "guest processes are never spawned - use `bash(...)`",
        "create_subprocess_shell": "guest processes are never spawned - use `bash(...)`",
        "run_forever": "nothing runs a loop - drive a coroutine with `asyncio.run(...)`",
        "call_soon": "no loop schedules callbacks - call it, or `await` a coroutine",
        "call_soon_threadsafe": "no loop schedules callbacks - complete an `asyncio.Future`",
        "call_later": "no loop schedules callbacks - `await asyncio.sleep(...)` first",
        "call_at": "no loop schedules callbacks - `await asyncio.sleep(...)` first",
        "add_reader": "there is no selector to register a descriptor with",
        "add_writer": "there is no selector to register a descriptor with",
        "add_signal_handler": "the sandbox does not deliver signals to guest code",
        "get_event_loop_policy": "there is no loop object to configure",
        "set_event_loop_policy": "there is no loop object to configure",
    }

    def __getattr__(cls, name):
        if name.startswith("__"):
            raise AttributeError(name)
        why = __vis_AsyncioMeta__.__vis_absent__.get(
            name,
            "this shim covers coroutines, tasks, queues, synchronization and"
            " `to_thread`; concurrency itself is `gather` on the host's bounded"
            " platform pool",
        )
        raise AttributeError("asyncio." + name + " is unavailable in vis: " + why)


__vis_deferred_annotations__ = __import__("__future__").annotations.compiler_flag


def __vis_annotation_vocabulary__():
    # The names a host-declared annotation may resolve to — builtin classes,
    # typing's forms, the abstract collections and the few stdlib protocols a
    # tool signature names — keyed bare and dotted. Built once per session, on
    # first use, so a session that never stamps a tool never imports `typing`.
    g = globals()
    vocab = g.get("__vis_annotation_vocab__")
    if vocab is None:
        vocab = {}
        for nm, value in list(__vis_real_vars__(__vis_builtins_mod__).items()):
            if isinstance(value, type) and not nm.startswith("_"):
                vocab[nm] = value
        for modname, names in (
            ("typing", None),
            ("collections.abc", None),
            (
                "collections",
                ("deque", "defaultdict", "OrderedDict", "Counter", "ChainMap"),
            ),
            ("os", ("PathLike",)),
            ("re", ("Pattern", "Match")),
        ):
            mod = __import__(modname, None, None, ("__all__",))
            for nm in names or getattr(mod, "__all__", ()):
                value = getattr(mod, nm, None)
                if value is not None:
                    vocab[nm] = value
                    vocab[modname + "." + nm] = value
        g["__vis_annotation_vocab__"] = vocab
    return vocab


def __vis_annotation_value__(node, vocab):
    # One annotation AST node as the object it names, from `vocab` alone: no
    # session name is looked up and nothing is called. A node outside that
    # grammar raises LookupError, and the caller keeps the text instead.
    ast = __vis_ast__
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, (ast.Name, ast.Attribute)):
        parts = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if not isinstance(node, ast.Name):
            raise LookupError("attribute base")
        parts.append(node.id)
        key = ".".join(reversed(parts))
        if key not in vocab:
            raise LookupError(key)
        return vocab[key]
    if isinstance(node, ast.Tuple):
        return tuple(__vis_annotation_value__(e, vocab) for e in node.elts)
    if isinstance(node, ast.List):
        return [__vis_annotation_value__(e, vocab) for e in node.elts]
    if isinstance(node, ast.Subscript):
        origin = __vis_annotation_value__(node.value, vocab)
        return origin[__vis_annotation_value__(node.slice, vocab)]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        left = __vis_annotation_value__(node.left, vocab)
        right = __vis_annotation_value__(node.right, vocab)
        return vocab["typing.Union"][left, right]
    raise LookupError(type(node).__name__)


def __vis_annotation_object__(text, vocab):
    # The object one annotation TEXT names, or the text itself — the forward
    # reference it already is — when it names anything outside the vocabulary.
    try:
        node = __vis_ast__.parse(text, mode="eval").body
        return __vis_annotation_value__(node, vocab)
    except Exception:
        return text


class __vis_SignatureSource__(str):
    """Inert annotation text for inspection, without extra quotes."""

    __slots__ = ()

    def __repr__(self):
        return str.__str__(self)


def __vis_annotation_has_forward_ref__(annotation, vocab):
    if isinstance(annotation, vocab["typing.ForwardRef"]):
        return True
    args = (
        annotation
        if isinstance(annotation, (list, tuple))
        else vocab["typing.get_args"](annotation)
    )
    return any(__vis_annotation_has_forward_ref__(arg, vocab) for arg in args)


def __vis_tool_proto__(nm, sig):
    # A signature-only stub lets inspection show the host's declared signature —
    # parameters, annotations and return — while the real callable remains
    # permissive. It has no source because its implementation lives in the host.
    # The text compiles with its annotations DEFERRED, so none of them runs; each
    # is then read statically against the fixed vocabulary, and one naming
    # anything else stays the string a forward reference is.
    ns = {}
    try:
        code = __vis_builtins_mod__.compile(
            "def __vis_proto__" + sig + ": pass",
            "<vis-proto>",
            "exec",
            __vis_deferred_annotations__,
            True,
        )
        __vis_real_exec__(code, ns)
    except Exception:
        return None
    proto = ns["__vis_proto__"]
    proto.__name__ = nm
    proto.__qualname__ = nm
    vocab = __vis_annotation_vocabulary__()
    annotation_text = proto.__annotations__
    proto.__annotations__ = {
        k: __vis_annotation_object__(v, vocab) for k, v in annotation_text.items()
    }
    # Keep the declared names in inspection. Keep real forward references in
    # __annotations__ so get_type_hints can still resolve them.
    display = {
        name: __vis_SignatureSource__(text)
        for name, text in annotation_text.items()
        if __vis_annotation_has_forward_ref__(proto.__annotations__[name], vocab)
    }
    if display:
        signature = __import__("inspect").signature(proto)
        proto.__signature__ = signature.replace(
            parameters=[
                p.replace(annotation=display.get(p.name, p.annotation))
                for p in signature.parameters.values()
            ],
            return_annotation=display.get("return", signature.return_annotation),
        )
    return proto


def __vis_stamp_tool__(fn, nm):
    # Give ONE tool wrapper the two facts only the host knows: the contract
    # `doc(nm)` answers (as `__doc__`, so `help(tool)` and `inspect.getdoc`
    # answer it too) and the declared signature (through `__wrapped__`, so
    # `inspect.signature` stops reporting the trampoline's own `(*a, **k)`, and
    # as `__annotations__`, so `typing.get_type_hints` reads the same types).
    # The host doc WINS every time: re-stamping is how a doc seeded AFTER the
    # binding still lands — an aliased extension binds per turn and seeds its
    # doc one step later.
    g = globals()
    doc = (g.get("__vis_docs__") or {}).get(nm)
    if doc:
        try:
            fn.__doc__ = doc
        except Exception:
            pass
    sig = (g.get("__vis_sigs__") or {}).get(nm)
    if sig is not None and getattr(fn, "__wrapped__", None) is None:
        proto = __vis_tool_proto__(nm, sig)
        if proto is not None:
            fn.__wrapped__ = proto
            fn.__annotations__ = dict(proto.__annotations__)
    return fn


def __vis_resolve_tool__(nm):
    obj = globals().get(str(nm).split(".", 1)[0])
    for part in str(nm).split(".")[1:]:
        try:
            obj = getattr(obj, part)
        except (AttributeError, TypeError):
            return None
    return obj


class __vis_ToolNamespace__:
    # A capability object, not the extension's raw object: only methods explicitly
    # published by the host can cross this boundary.
    __slots__ = ("__vis_members__", "__vis_name__")

    def __init__(self, name):
        object.__setattr__(self, "__vis_members__", {})
        object.__setattr__(self, "__vis_name__", str(name))

    def __getattribute__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        members = object.__getattribute__(self, "__vis_members__")
        try:
            return members[name]
        except KeyError:
            raise AttributeError(name) from None

    def __dir__(self):
        return sorted(object.__getattribute__(self, "__vis_members__"))

    def __repr__(self):
        name = object.__getattribute__(self, "__vis_name__")
        members = ", ".join(sorted(object.__getattribute__(self, "__vis_members__")))
        return "<vis namespace " + repr(name) + ": " + members + ">"


def __vis_tool_path__(nm):
    parts = str(nm).split(".")
    if len(parts) < 2 or any(
        not part.isidentifier() or part.startswith("_") for part in parts
    ):
        raise ValueError("invalid extension tool namespace: " + str(nm))
    return parts


def __vis_set_dotted_tool__(nm, realfn):
    parts = __vis_tool_path__(nm)
    root = parts[0]
    g = globals()
    namespace = g.get(root)
    if not isinstance(namespace, __vis_ToolNamespace__):
        # The namespace OWNS its root name. Anything else sitting there is an
        # ordinary global - a block's own variable, or one restored from a saved
        # session file - that predates this bind, and refusing left the session
        # unusable: every later block failed to bind ANY tool, and the engine
        # reported it as a provider outage. Flat tools already overwrite their
        # name, so take the root over the same way; install_tool then protects
        # it from being shadowed again.
        namespace = __vis_ToolNamespace__(root)
        g[root] = namespace
    for index, part in enumerate(parts[1:-1], 1):
        members = object.__getattribute__(namespace, "__vis_members__")
        child = members.get(part)
        path = ".".join(parts[: index + 1])
        if child is None:
            child = __vis_ToolNamespace__(path)
            members[part] = child
        elif not isinstance(child, __vis_ToolNamespace__):
            raise ValueError("extension tool path collides with callable: " + path)
        namespace = child
    members = object.__getattribute__(namespace, "__vis_members__")
    leaf = parts[-1]
    if isinstance(members.get(leaf), __vis_ToolNamespace__):
        raise ValueError("extension tool path collides with namespace: " + str(nm))
    members[leaf] = __vis_publish_tool__(realfn, str(nm))


def __vis_remove_dotted_tool__(nm):
    parts = __vis_tool_path__(nm)
    g = globals()
    namespace = g.get(parts[0])
    if not isinstance(namespace, __vis_ToolNamespace__):
        return
    lineage = []
    for part in parts[1:-1]:
        members = object.__getattribute__(namespace, "__vis_members__")
        child = members.get(part)
        if not isinstance(child, __vis_ToolNamespace__):
            return
        lineage.append((namespace, part))
        namespace = child
    members = object.__getattribute__(namespace, "__vis_members__")
    members.pop(parts[-1], None)
    for parent, part in reversed(lineage):
        if object.__getattribute__(namespace, "__vis_members__"):
            break
        object.__getattribute__(parent, "__vis_members__").pop(part, None)
        namespace = parent
    if not object.__getattribute__(namespace, "__vis_members__"):
        g.pop(parts[0], None)
    names = globals().get("__vis_tool_names__") or []
    if nm in names:
        names.remove(nm)


def __vis_stamp_tools__(names=None):
    # HOST-CALLED once docs/signatures are seeded, and again after a late
    # binding: (re)stamp every deferred tool, or only the ones named. A name the
    # model has since shadowed with its own function is skipped — the marker is
    # set by `__vis_deferred__` and by nothing else.
    g = globals()
    for nm in list(g.get("__vis_tool_names__") or [] if names is None else names):
        fn = __vis_resolve_tool__(nm)
        if callable(fn) and getattr(fn, "__vis_is_tool__", False):
            __vis_stamp_tool__(fn, nm)


def __vis_publish_tool__(fn, nm):
    # Name, MARK, stamp and register one wrapper as a sandbox tool — the single
    # place a callable becomes a name the model can introspect. The mark is what
    # `__vis_stamp_tools__` re-stamps and what keeps it off a name the model has
    # since shadowed with a function of its own.
    fn.__name__ = nm
    fn.__qualname__ = nm
    fn.__vis_is_tool__ = True
    __vis_stamp_tool__(fn, nm)
    g = globals()
    names = g.get("__vis_tool_names__")
    if names is None:
        names = []
        g["__vis_tool_names__"] = names
    if nm not in names:
        names.append(nm)
    return fn


def __vis_deferred__(realfn, nm="tool"):
    def __vis_tool__(*a, **k):
        if (globals().get("__vis_task_tools__") or {}).get(nm):
            if nm in ("bash", "powershell", "shell") and (len(a) > 1 or (a and not isinstance(a[0], str))):
                raise TypeError("bash takes one string command and keyword options.")
            if nm in ("bash", "powershell", "shell") and isinstance(k.get("stdin"), (bytes, bytearray, memoryview)):
                import base64

                # JSON carries text only, so stdin bytes go as base64.
                k = {**k, "stdin": {"base64": base64.b64encode(bytes(k["stdin"])).decode("ascii")}}
            return __vis_start_host_task__(nm, a, k)
        immediate = globals().get("__vis_immediate_tools__")
        # Older hosts do not advertise that the watch already returns its task.
        if immediate.get(nm) if immediate is not None else nm == "council.changed":
            return __vis_as_result__(realfn(*a, **k))
        c = __vis_Call__(realfn, a, k, nm)
        # An EAGER tool changes state, so it runs where it is called. Deferred, a call
        # that a holder only stored (`results.append(patch(p, edits, v))`) ran nothing,
        # and the block went on as if it had. The host marks these tools True in the
        # `__vis_eager__` map; `await` and `gather` hand the settled result straight back.
        if (globals().get("__vis_eager__") or {}).get(nm):
            return __vis_settle__(c)
        return c

    return __vis_publish_tool__(__vis_tool__, nm)


class __vis_asyncio__(metaclass=__vis_AsyncioMeta__):
    # Practical asyncio compatibility for Vis' coroutine trampoline. This is NOT
    # CPython's socket/select event loop: it owns no loop thread, timer thread,
    # task registry, or executor. Concurrent work is delegated only to the host's
    # bounded, self-reclaiming platform pool.
    InvalidStateError = InvalidStateError
    TimeoutError = TimeoutError
    Task = __vis_TaskType__
    TaskGroup = __vis_TaskGroup__
    ALL_COMPLETED = "ALL_COMPLETED"
    FIRST_COMPLETED = "FIRST_COMPLETED"
    FIRST_EXCEPTION = "FIRST_EXCEPTION"
    Future = __vis_FutureType__
    Lock = __vis_Lock__
    Event = __vis_Event__
    Condition = __vis_Condition__
    Semaphore = __vis_Semaphore__
    BoundedSemaphore = __vis_BoundedSemaphore__
    Barrier = __vis_Barrier__
    BrokenBarrierError = BrokenBarrierError
    Queue = __vis_Queue__
    LifoQueue = __vis_LifoQueue__
    PriorityQueue = __vis_PriorityQueue__
    QueueEmpty = QueueEmpty
    QueueFull = QueueFull
    Runner = __vis_Runner__
    Timeout = __vis_Timeout__

    @staticmethod
    def run(coro, *, debug=None):
        return __vis_drive__(coro)

    @staticmethod
    def run_until_complete(coro):
        return __vis_drive__(coro)

    @staticmethod
    def gather(*aws, return_exceptions=False):
        return gather(*aws, return_exceptions=return_exceptions)

    @staticmethod
    def create_task(coro, *, name=None, context=None):
        return __vis_create_task__(coro, name=name, context=context)

    @staticmethod
    def ensure_future(coro, *, loop=None):
        return __vis_create_task__(coro)

    @staticmethod
    def get_event_loop():
        return __vis_asyncio__

    @staticmethod
    def get_running_loop():
        return __vis_asyncio__

    @staticmethod
    def new_event_loop():
        return __vis_asyncio__

    @staticmethod
    def set_event_loop(*a, **k):
        return None

    @staticmethod
    def sleep(delay, result=None):
        return __vis_Sleep__(delay, result)

    @staticmethod
    def iscoroutine(v):
        return __vis_is_awaitable__(v)

    @staticmethod
    def isfuture(v):
        return isinstance(v, __vis_FutureType__)

    @staticmethod
    def current_task(loop=None):
        import asyncio as std_asyncio

        return std_asyncio.current_task(loop)

    @staticmethod
    def all_tasks(loop=None):
        return __vis_all_tasks__(loop)

    @staticmethod
    def shield(aw):
        return __vis_shield__(aw)

    @staticmethod
    def wait_for(aw, timeout):
        return __vis_wait_for__(aw, timeout)

    @staticmethod
    def wait(aws, *, timeout=None, return_when="ALL_COMPLETED"):
        return __vis_wait__(aws, timeout=timeout, return_when=return_when)

    @staticmethod
    def to_thread(func, /, *args, **kwargs):
        return __vis_to_thread__(func, *args, **kwargs)

    @staticmethod
    def as_completed(aws, *, timeout=None):
        return __vis_as_completed__(aws, timeout=timeout)

    @staticmethod
    def timeout(delay):
        when = None if delay is None else __vis_time__.monotonic() + float(delay)
        return __vis_Timeout__(when)

    @staticmethod
    def timeout_at(when):
        return __vis_Timeout__(when)

    @staticmethod
    def create_future():
        return __vis_Future__()

    @staticmethod
    def run_coroutine_threadsafe(coro, loop=None):
        # There is no loop thread to hand the coroutine to, so it runs HERE, on
        # the calling thread, and the future comes back already settled - which
        # is exactly what the caller's `.result()` asks for.
        future = __vis_Future__()
        try:
            future.set_result(__vis_drive__(coro))
        except BaseException as exc:
            future.set_exception(exc)
        return future

    @staticmethod
    def run_in_executor(executor, func, *args):
        # `loop.run_in_executor(None, fn, ...)` is `to_thread`; the executor
        # argument is meaningless when the host owns the only pool.
        return __vis_to_thread__(func, *args)

    @staticmethod
    def time():
        return __vis_time__.monotonic()

    @staticmethod
    def is_running():
        return True

    @staticmethod
    def is_closed():
        return False

    @staticmethod
    def close():
        return None

    @staticmethod
    def stop():
        return None

    @staticmethod
    def iscoroutinefunction(fn):
        return bool(getattr(getattr(fn, "__code__", None), "co_flags", 0) & 0x80)


asyncio = __vis_asyncio__

__vis_try_stmts__ = tuple(
    __vis_t__
    for __vis_t__ in (
        getattr(__vis_ast__, "Try", None),
        getattr(__vis_ast__, "TryStar", None),
    )
    if __vis_t__ is not None
)
__vis_match_stmt__ = getattr(__vis_ast__, "Match", None)

__vis_scope_nodes__ = tuple(
    __vis_t__
    for __vis_t__ in (
        getattr(__vis_ast__, "FunctionDef", None),
        getattr(__vis_ast__, "AsyncFunctionDef", None),
        getattr(__vis_ast__, "ClassDef", None),
        getattr(__vis_ast__, "Lambda", None),
    )
    if __vis_t__ is not None
)
__vis_type_alias__ = getattr(__vis_ast__, "TypeAlias", None)
__vis_named_expr__ = getattr(__vis_ast__, "NamedExpr", None)


def __vis_assigned_names__(body):
    names = []
    seen = set()

    def add(n):
        # `from x import *` yields the pseudo-name `*`; a `global *` would be a
        # compile error, so only real identifiers ever reach the global list.
        if isinstance(n, str) and n.isidentifier() and n not in seen:
            seen.add(n)
            names.append(n)

    def add_target(t):
        if t is None:
            return
        for nn in __vis_ast__.walk(t):
            if isinstance(nn, __vis_ast__.Name):
                add(nn.id)

    def add_pattern(p):
        # `case [a, *rest]` / `case {...., **rest}` / `case X() as hit` all BIND,
        # exactly like an assignment target.
        if p is None:
            return
        for nn in __vis_ast__.walk(p):
            add(getattr(nn, "name", None))
            add(getattr(nn, "rest", None))

    def add_walrus(node):
        # `(m := ...)` binds in the ENCLOSING scope wherever it appears: an
        # `if`/`while` test, a call argument, a comprehension element. Nested
        # def/lambda/class bodies are separate scopes and are never entered.
        stack = [node]
        while stack:
            nn = stack.pop()
            if __vis_named_expr__ is not None and isinstance(nn, __vis_named_expr__):
                add_target(nn.target)
            for ch in __vis_ast__.iter_child_nodes(nn):
                if not isinstance(ch, __vis_scope_nodes__):
                    stack.append(ch)

    def walk_stmts(stmts):
        # MODULE SCOPE is NOT just the top-level statement list: `if` / `while` /
        # `for` / `with` / `try` / `match` bodies execute in the SAME scope, so a
        # name bound inside one (`async with httpx.AsyncClient() as c:` then
        # `hk = json.loads(t)`) is a module global in real Python and must be
        # declared `global` here too. Otherwise it dies with this block's
        # `__vis_main__` frame and the NEXT block greets it with a NameError.
        for node in stmts:
            add_walrus(node)
            if isinstance(node, __vis_ast__.Assign):
                for t in node.targets:
                    add_target(t)
            elif isinstance(node, (__vis_ast__.AnnAssign, __vis_ast__.AugAssign)):
                add_target(node.target)
            elif isinstance(node, __vis_ast__.Delete):
                # `del x` on a module global must delete the GLOBAL; without this
                # the wrapper treats x as a frame local and raises
                # UnboundLocalError on a name that is plainly there.
                for t in node.targets:
                    if isinstance(t, __vis_ast__.Name):
                        add(t.id)
            elif isinstance(
                node,
                (
                    __vis_ast__.FunctionDef,
                    __vis_ast__.AsyncFunctionDef,
                    __vis_ast__.ClassDef,
                ),
            ):
                # A def/class binds its NAME in this scope; its BODY is another
                # scope entirely, so we never descend into it.
                add(node.name)
            elif __vis_type_alias__ is not None and isinstance(
                node, __vis_type_alias__
            ):
                add_target(node.name)
            elif isinstance(node, (__vis_ast__.Import, __vis_ast__.ImportFrom)):
                for al in node.names:
                    add((al.asname or al.name).split(".")[0])
            elif isinstance(node, __vis_ast__.Global):
                for __vis_gn__ in node.names:
                    add(__vis_gn__)
            elif isinstance(node, (__vis_ast__.If, __vis_ast__.While)):
                walk_stmts(node.body)
                walk_stmts(node.orelse)
            elif isinstance(node, (__vis_ast__.For, __vis_ast__.AsyncFor)):
                add_target(node.target)
                walk_stmts(node.body)
                walk_stmts(node.orelse)
            elif isinstance(node, (__vis_ast__.With, __vis_ast__.AsyncWith)):
                for __vis_it__ in node.items:
                    add_target(__vis_it__.optional_vars)
                walk_stmts(node.body)
            elif __vis_try_stmts__ and isinstance(node, __vis_try_stmts__):
                walk_stmts(node.body)
                walk_stmts(node.orelse)
                walk_stmts(node.finalbody)
                for __vis_h__ in node.handlers:
                    add(__vis_h__.name)
                    walk_stmts(__vis_h__.body)
            elif __vis_match_stmt__ is not None and isinstance(
                node, __vis_match_stmt__
            ):
                for __vis_c__ in node.cases:
                    add_pattern(__vis_c__.pattern)
                    walk_stmts(__vis_c__.body)

    # `for` / `with` / `except` / `case` TARGETS are bindings too: real module
    # scope keeps `for line in ...` and `with open(p) as fh` alive after the
    # statement, so they are declared global as well. Clobbering a TOOL is still
    # impossible: a protected name lands in `__vis_shadow__` below and stays
    # block-local, so `with open(p) as grep:` shadows `grep` only for this
    # block.
    walk_stmts(body)
    return names


def __vis_star_import__(module, level=0):
    # Blocks run inside `async def __vis_main__`, where star imports are invalid.
    # Rewrite one to module-scope behavior without overwriting protected names.
    g = globals()
    mod = __import__(module or "", g, g, ["*"], level)
    prot = set(g.get("__vis_protected_names__") or [])
    exported = getattr(mod, "__all__", None)
    if exported is None:
        exported = [k for k in dir(mod) if not k.startswith("_")]
    for k in exported:
        if k in prot:
            continue
        try:
            g[k] = getattr(mod, k)
        except AttributeError:
            pass
    return None


class __vis_StarImportFix__(__vis_ast__.NodeTransformer):
    # Replace every `from mod import *` (top level or nested in an if/try) with
    # `__vis_star_import__('mod', level)`.
    def visit_ImportFrom(self, node):
        if any(al.name == "*" for al in node.names):
            call = __vis_ast__.Call(
                func=__vis_ast__.Name(id="__vis_star_import__", ctx=__vis_ast__.Load()),
                args=[
                    __vis_ast__.Constant(value=node.module or ""),
                    __vis_ast__.Constant(value=node.level or 0),
                ],
                keywords=[],
            )
            return __vis_ast__.Expr(value=call)
        return node


class __vis_AsyncioImportFix__(__vis_ast__.NodeTransformer):
    # Every `import asyncio` binds the runtime's own shim, at every depth and in
    # eval and exec text too. Real asyncio cannot settle a tool call ("Task got
    # bad yield"), and one `exec('import asyncio')` replaced the session's shim.
    #   `import asyncio` / `import asyncio.x`   ->  `asyncio = __vis_asyncio__`
    #   `import asyncio as aio`                 ->  `aio = __vis_asyncio__`
    #   `from asyncio import run, sleep as s`   ->  `run = __vis_asyncio_name__("run")`
    #   `from asyncio import *`                 ->  each name of `asyncio.__all__`
    # A submodule (`from asyncio.events import x`, `import asyncio.x as y`)
    # stays a real import. At the top level a protected name (`gather`) binds
    # nothing, so the sandbox's own shows through; inside a `def` or a class a
    # name cannot replace it, so every name binds. A statement that binds
    # nothing becomes `pass` with the attribute `vis_dropped`. Each new
    # statement keeps the import's position.
    def __init__(self, prot):
        self.prot = prot
        self.changed = False
        self.depth = 0

    def _nested(self, node):
        self.depth += 1
        try:
            return self.generic_visit(node)
        finally:
            self.depth -= 1

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _nested

    def _binds(self, name):
        return self.depth > 0 or name not in self.prot

    def _bind(self, node, name, attr):
        val = __vis_ast__.Name(id="__vis_asyncio__", ctx=__vis_ast__.Load())
        if attr is not None:
            val = __vis_ast__.Call(
                func=__vis_ast__.Name(
                    id="__vis_asyncio_name__", ctx=__vis_ast__.Load()
                ),
                args=[__vis_ast__.Constant(value=attr)],
                keywords=[],
            )
        stmt = __vis_ast__.Assign(
            targets=[__vis_ast__.Name(id=name, ctx=__vis_ast__.Store())], value=val
        )
        return __vis_ast__.fix_missing_locations(__vis_ast__.copy_location(stmt, node))

    def _out(self, node, stmts):
        self.changed = True
        if stmts:
            return stmts
        stmt = __vis_ast__.copy_location(__vis_ast__.Pass(), node)
        stmt.vis_dropped = True
        return stmt

    def visit_Import(self, node):
        keep, stmts = [], []
        for a in node.names:
            if a.name == "asyncio" or (
                a.asname is None and a.name.startswith("asyncio.")
            ):
                stmts.append(self._bind(node, a.asname or "asyncio", None))
            else:
                keep.append(a)
        if not stmts:
            return node
        if keep:
            node.names = keep
            stmts.insert(0, node)
        return self._out(node, stmts)

    def visit_ImportFrom(self, node):
        if node.level or node.module != "asyncio":
            return node
        stmts = []
        for a in node.names:
            if a.name == "*":
                stmts.extend(
                    self._bind(node, k, k)
                    for k in __vis_asyncio_exports__()
                    if self._binds(k)
                )
            elif self._binds(a.asname or a.name):
                stmts.append(self._bind(node, a.asname or a.name, a.name))
        return self._out(node, stmts)


def __vis_asyncio_exports__():
    # The names `from asyncio import *` binds: real asyncio's `__all__`.
    return [k for k in __import__("asyncio").__all__ if isinstance(k, str)]


def __vis_asyncio_name__(name):
    # `from asyncio import name`: the shim's own name, else real asyncio's (a
    # type such as `AbstractEventLoop` for a hint or an isinstance check). A
    # name neither has is an ImportError, as in CPython.
    try:
        return getattr(__vis_asyncio__, name)
    except AttributeError:
        pass
    try:
        return getattr(__import__("asyncio"), name)
    except AttributeError:
        raise ImportError(
            "cannot import name '" + name + "' from 'asyncio'", name="asyncio"
        ) from None


def __vis_fix_asyncio_imports__(tree, g=None):
    # `tree` with every asyncio import rewritten, and whether one was.
    g = globals() if g is None else g
    fix = __vis_AsyncioImportFix__(set(g.get("__vis_protected_names__") or []))
    tree = fix.visit(tree)
    return tree, fix.changed


__vis_future_mod__ = __import__("__future__")


def __vis_future_flags__(tree):
    # `from __future__ import annotations` is a MODULE-level compile directive and
    # must be the first statement of a FILE. Every block is wrapped in
    # `async def __vis_main__`, where the very same line is a hard SyntaxError
    # ("from __future__ imports must occur at the beginning of the file") — even
    # though the block IS the top of its module. So the future imports are lifted
    # out of the body and their compiler flags handed to `compile()` instead,
    # which is exactly what the directive means.
    flags = 0
    kept = []
    for node in tree.body:
        if (
            isinstance(node, __vis_ast__.ImportFrom)
            and node.module == "__future__"
            and not node.level
            and not any(al.name == "*" for al in node.names)
        ):
            for al in node.names:
                feat = getattr(__vis_future_mod__, al.name, None)
                if getattr(feat, "compiler_flag", None) is None:
                    raise SyntaxError(
                        "future feature " + str(al.name) + " is not defined"
                    )
                flags |= feat.compiler_flag
            continue
        kept.append(node)
    tree.body = kept
    return flags


def __vis_syntax_error__(msg, node, src):
    # A SyntaxError the HOST can actually RENDER. The boundary reads lineno/offset/
    # text off the exception object, so a raise from this preamble without them
    # reports a line number in code the user never wrote (`<prog>, line 1070`).
    ln = getattr(node, "lineno", None)
    col = getattr(node, "col_offset", None)
    txt = None
    if isinstance(ln, int) and ln >= 1:
        lines = src.splitlines()
        if ln <= len(lines):
            txt = lines[ln - 1]
    return SyntaxError(
        msg, ("<prog>", ln, (col + 1) if isinstance(col, int) else None, txt)
    )


def __vis_check_module_scope__(tree, src):
    # The `async def __vis_main__` wrapper would silently ACCEPT two statements a
    # real module rejects: a top-level `return` would just stop the block halfway
    # (the rest of the code never runs, no error), and a top-level `yield` would
    # turn the wrapper into an async generator whose body never executes at all —
    # reported, if at all, as a baffling "'return' with value in async generator".
    # Report what Python reports.
    # A `def`/`class`/`lambda` body is a scope of its own: its `return`/`yield` are
    # perfectly legal and are never inspected here.
    stack = [
        __vis_n__
        for __vis_n__ in tree.body
        if not isinstance(__vis_n__, __vis_scope_nodes__)
    ]
    while stack:
        node = stack.pop()
        if isinstance(node, __vis_ast__.Return):
            raise __vis_syntax_error__("'return' outside function", node, src)
        if isinstance(node, (__vis_ast__.Yield, __vis_ast__.YieldFrom)):
            raise __vis_syntax_error__("'yield' outside function", node, src)
        if isinstance(node, __vis_ast__.Nonlocal):
            raise __vis_syntax_error__(
                "nonlocal declaration not allowed at module level", node, src
            )
        for ch in __vis_ast__.iter_child_nodes(node):
            if not isinstance(ch, __vis_scope_nodes__):
                stack.append(ch)


def __vis_check_tool_shadow__(tree, src):
    # A top-level `def cat(...)` or `class grep:` named after a BOUND TOOL used to
    # be accepted in silence and then quietly dropped: the name is left out of the
    # `global` list in `__vis_run_async__`, so the definition lived and died inside
    # THAT block while the next one silently got the tool back — and the helper was
    # never persisted either, because the snapshot skips protected names. A helper
    # the session cannot keep is not a helper. Refuse it where it is written, with
    # the one fix: give it its own name.
    # Only TOP-LEVEL defs are the trap. A nested `def doc(...)` inside another
    # function is an ordinary local and never touches the sandbox namespace, and a
    # plain `search = re.search(...)` stays a block-local shadow on purpose.
    prot = set(globals().get("__vis_protected_names__") or [])
    if not prot:
        return
    heads = (
        __vis_ast__.FunctionDef,
        __vis_ast__.AsyncFunctionDef,
        __vis_ast__.ClassDef,
    )
    for node in tree.body:
        if isinstance(node, heads) and node.name in prot:
            raise __vis_syntax_error__(
                "`"
                + node.name
                + "` is a bound tool: defining it here would shadow it for THIS"
                + " block only, would not persist, and the next block gets the"
                + " tool back. Name the helper something else (`"
                + node.name
                + "_mine`) and call the tool by its own name.",
                node,
                src,
            )
    # `global echo` made the block's own `echo = 1` a session global, and the
    # tool was gone for every later block. Refuse it where it is written.
    g = globals()
    for node in __vis_ast__.walk(tree):
        if isinstance(node, __vis_ast__.Global):
            for name in node.names:
                if name in prot and name in g:
                    raise __vis_syntax_error__(
                        "`"
                        + name
                        + "` is a protected sandbox name (a tool, a sandbox helper"
                        + " or a prebound value): `global "
                        + name
                        + "` would replace it for every later block. Use your own"
                        + " name, for example `"
                        + name
                        + "_mine`.",
                        node,
                        src,
                    )


def __vis_annotate__(name, value):
    # Module scope records `x: int = 1` in the module's `__annotations__` (created
    # on first use); the binding itself is a plain assignment.
    g = globals()
    ann = g.get("__annotations__")
    if not isinstance(ann, dict):
        ann = {}
        g["__annotations__"] = ann
    ann[name] = value
    return None


class __vis_AnnFix__(__vis_ast__.NodeTransformer):
    # `x: int = 1` at module scope is a STORE plus an `__annotations__` entry. In
    # the wrapper it collides with the `global x` the block needs: CPython refuses
    # "annotated name 'x' can't be global", so a single `nums: list[int] = []`
    # killed the whole block. Rewrite module-scope annotated assignments to the
    # plain assignment plus the annotations bookkeeping; a valueless `x: int`
    # binds NOTHING, exactly like a real module. `def`/`class` bodies are other
    # scopes with their own annotation rules and are left completely alone.
    def __init__(self, lazy):
        self.lazy = lazy

    def visit_FunctionDef(self, node):
        return node

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef
    visit_Lambda = visit_FunctionDef

    def visit_AnnAssign(self, node):
        self.generic_visit(node)
        if not isinstance(node.target, __vis_ast__.Name):
            return node
        # Under `from __future__ import annotations` the annotation is never
        # evaluated — it is stored as its own source text.
        ann = (
            __vis_ast__.Constant(value=__vis_ast__.unparse(node.annotation))
            if self.lazy
            else node.annotation
        )
        record = __vis_ast__.Expr(
            value=__vis_ast__.Call(
                func=__vis_ast__.Name(id="__vis_annotate__", ctx=__vis_ast__.Load()),
                args=[__vis_ast__.Constant(value=node.target.id), ann],
                keywords=[],
            )
        )
        if node.value is None:
            return record
        return [__vis_ast__.Assign(targets=[node.target], value=node.value), record]


__vis_builtins_mod__ = __import__("builtins")
__vis_sysmod__ = __import__("sys")
__vis_real_exec__ = __vis_builtins_mod__.exec
__vis_real_eval__ = __vis_builtins_mod__.eval
__vis_real_compile__ = __vis_builtins_mod__.compile
__vis_real_vars__ = __vis_builtins_mod__.vars
# Frame-relative when called from a preamble function — whose globals ARE the
# session globals `g`, so this hands back exactly that dict.
__vis_globals__ = __vis_builtins_mod__.globals
# What `f_locals` answers for a function frame (PEP 667). The builtins copy it
# into a plain dict; a module or class frame answers its own namespace instead.
__vis_frame_locals_proxy__ = type((lambda: __vis_sysmod__._getframe().f_locals)())
# `inspect.CO_COROUTINE`: the code awaits at its top level.
__vis_co_coroutine__ = 0x80


def __vis_compute_future_mask__():
    # CPython's PyCF_MASK: the `__future__` flags that eval and exec inherit from
    # the code that calls them. `nested_scopes` is an obsolete no-op flag.
    fut = __import__("__future__")
    mask = 0
    for name in fut.all_feature_names:
        if name != "nested_scopes":
            mask |= getattr(fut, name).compiler_flag
    return mask


__vis_future_mask__ = __vis_compute_future_mask__()
# What CPython 3.14 says when it refuses text ONLY because the text awaits
# outside a coroutine. Other refusals skip the second compile.
__vis_await_refusals__ = frozenset(
    (
        "'await' outside function",
        "'async for' outside async function",
        "'async with' outside async function",
        "asynchronous comprehension outside of an asynchronous function",
    )
)


def __vis_caller_frame__(depth):
    # The frame `depth` levels above the shim, or None when no such frame exists.
    try:
        return __vis_sysmod__._getframe(depth + 1)
    except Exception:
        return None


def __vis_is_block_frame__(frame):
    return frame is not None and frame.f_code.co_name == "__vis_main__"


def __vis_namespaces__(name, frame, globals, locals):
    # The namespaces that builtin eval or exec picks when `frame` calls it, and
    # the block's live locals when a block body is the caller, else None. A
    # shim that called the builtin with None ran the code against the SHIM's own
    # frame: a helper's `exec('print(x)')` could not see the helper's `x`.
    if globals is not None:
        return globals, locals, None
    if frame is None:
        raise TypeError(
            name + " must be given globals and locals when called without a frame"
        )
    globals = frame.f_globals
    if locals is None:
        locals = frame.f_locals
        if __vis_is_block_frame__(frame):
            # MODULE SCOPE: at real module level `eval('(w := 1)')` and
            # `exec('x = 1')` bind in the module globals. Every block runs
            # inside `async def __vis_main__`, where the implicit target was a
            # frame-locals copy that is thrown away, so the name vanished.
            return globals, globals, locals
        if type(locals) is __vis_frame_locals_proxy__:
            locals = dict(locals)
    return globals, locals, None


__vis_unset__ = object()
__vis_code_type__ = type(compile("0", "<string>", "eval"))
# Names through which code reaches other names by string, so `co_names` does
# not list what it touches: `eval('eval("i_")')` names only `eval`.
__vis_dynamic_names__ = frozenset(
    ("eval", "exec", "locals", "vars", "globals", "dir", "breakpoint")
)


def __vis_code_names__(code):
    # Every global or module name that `code` and the functions in it can read,
    # bind or delete.
    names, stack = set(), [code]
    while stack:
        co = stack.pop()
        names.update(co.co_names)
        stack.extend(c for c in co.co_consts if isinstance(c, __vis_code_type__))
    return names


def __vis_in_block__(g, live, code, run):
    # Run eval or exec `code` from a block body against the plain session
    # globals, as module-level text runs, and answer `run()`. The block's own
    # locals are the names it shadows (`echo = 1`) and a running comprehension's
    # variables. Each one that the code names shows in the globals for the call
    # only, so the text reads it and a `def` in the text sees it too. A
    # protected name the code names never outlives the call (`exec('print = 1')`
    # replaced `print` for every later block); a new value for a name the block
    # shadows goes back to the block. Code that names none of these runs with
    # the globals untouched, so a helper it calls still sees the tool. Code
    # that can reach names by string counts as naming all of them.
    if not isinstance(code, __vis_code_type__):
        return run()
    used = __vis_code_names__(code)
    prot = g.get("__vis_protected_names__") or ()
    if used & __vis_dynamic_names__:
        used = set(live) | set(prot)
    shadow = {n: v for n, v in live.items() if n in used}
    names = {n for n in prot if n in used} | set(shadow)
    if not names:
        return run()
    saved = {n: g.get(n, __vis_unset__) for n in names}
    g.update(shadow)
    placed = {n: g.get(n, __vis_unset__) for n in names}
    try:
        return run()
    finally:
        for n in names:
            now = g.get(n, __vis_unset__)
            if n in shadow and n in prot and now is not placed[n]:
                if now is not __vis_unset__:
                    live[n] = now
            old = saved[n]
            if old is __vis_unset__:
                g.pop(n, None)
            else:
                g[n] = old


def __vis_sees_shim__(g):
    # Can code run against globals `g` name `__vis_asyncio__`? Runtime names
    # are mirrored into builtins, and exec adds the real builtins when `g` has
    # none.
    if not isinstance(g, dict) or "__vis_asyncio__" in g:
        return isinstance(g, dict)
    b = g.get("__builtins__", __vis_builtins__)
    names = b if isinstance(b, dict) else getattr(b, "__dict__", {})
    return "__vis_asyncio__" in names and "__vis_asyncio_name__" in names


def __vis_text_imports__(source, mode, flags, g):
    # exec text with its asyncio imports rewritten, as a tree; any other text
    # unchanged. Text that does not parse stays text, so it raises its own error.
    # Text whose globals cannot see the shim (`{'__builtins__': {}}`) keeps
    # its own import and the error it raises there.
    marker = "asyncio" if isinstance(source, str) else b"asyncio"
    if mode != "exec" or marker not in source or not __vis_sees_shim__(g):
        return source
    try:
        tree = __vis_real_compile__(
            source, "<string>", "exec", flags | __vis_ast__.PyCF_ONLY_AST, True
        )
    except Exception:
        return source
    tree, changed = __vis_fix_asyncio_imports__(tree, g)
    return tree if changed else source


def __vis_source_code__(source, mode, frame, probe, g, loc):
    # Compile eval/exec TEXT the way the builtin does: under the caller's
    # `__future__` flags, as "<string>". Python refuses top-level `await` in that
    # text even inside a coroutine, but the block itself runs as one. Only text
    # that the plain compile refuses FOR its top-level await gets a second
    # compile that allows it, so text that compiles today gets the same code
    # object. Any other refusal raises the ORIGINAL error.
    flags = frame.f_code.co_flags & __vis_future_mask__ if frame is not None else 0
    source = __vis_text_imports__(source, mode, flags, g)
    try:
        return __vis_real_compile__(source, "<string>", mode, flags, True)
    except Exception as e:
        refused = e
    code = None
    if isinstance(refused, SyntaxError) and refused.msg in __vis_await_refusals__:
        try:
            code = __vis_real_compile__(
                source,
                "<string>",
                mode,
                flags | __vis_ast__.PyCF_ALLOW_TOP_LEVEL_AWAIT,
                True,
            )
        except Exception:
            code = None
    # The builtin checks its namespaces BEFORE it reads the text: a bad namespace
    # raises THAT builtin's TypeError first, and a missing `__builtins__` is added
    # first. Awaiting code runs through eval, so exec text needs exec's check.
    probe(g, loc)
    if code is not None and code.co_flags & __vis_co_coroutine__:
        return code
    raise refused


async def __vis_await_code__(coro):
    # Await `coro` from a real coroutine frame. A StopIteration that the text
    # raises then becomes CPython's RuntimeError; a bare send() would read it
    # as the text's return value.
    return await coro


def __vis_run_awaiting__(code, g, loc):
    # Run code that awaits at its top level to the end, on the sandbox's own
    # driver, and answer its value. A driver failure must not leave the coroutine
    # unawaited (that warning would name an object the caller never saw).
    coro = __vis_real_eval__(code, g, loc)
    outer = __vis_await_code__(coro)
    try:
        return __vis_drive__(outer)
    except BaseException:
        outer.close()
        coro.close()
        raise


def __vis_eval_probe__(g, loc):
    __vis_real_eval__("0", g, loc)


def __vis_exec_probe__(g, loc):
    __vis_real_exec__("pass", g, loc)


def __vis_call_args__(args, kwargs):
    # `(source, globals, locals)` for a call shape the builtin accepts, else
    # None. A rejected shape goes to the builtin, which raises its own TypeError.
    if not 1 <= len(args) <= 3:
        return None
    named = list(args[1:]) + [None] * (3 - len(args))
    for key, value in kwargs.items():
        if key == "globals" and len(args) < 2:
            named[0] = value
        elif key == "locals" and len(args) < 3:
            named[1] = value
        else:
            return None
    return args[0], named[0], named[1]


def __vis_eval__(_shim, /, *args, **kwargs):
    # Builtin `eval`, and text with top-level `await` answers the awaited value:
    # `eval("await cat(p)")` reads the file, like `await cat(p)` in the block.
    call = __vis_call_args__(args, kwargs)
    if call is None:
        return __vis_real_eval__(*args, **kwargs)
    source, globals, locals = call
    frame = __vis_caller_frame__(1)
    g, loc, live = __vis_namespaces__("eval", frame, globals, locals)
    if isinstance(source, str):
        source = str.lstrip(source, " \t")
    elif isinstance(source, (bytes, bytearray)):
        source = bytes(source).lstrip(b" \t")
    text = isinstance(source, (str, bytes))
    if text:
        code = __vis_source_code__(source, "eval", frame, __vis_eval_probe__, g, loc)
    else:
        code = source

    def run():
        if text and code.co_flags & __vis_co_coroutine__:
            return __vis_run_awaiting__(code, g, loc)
        return __vis_real_eval__(code, g, loc)

    return run() if live is None else __vis_in_block__(g, live, code, run)


def __vis_exec__(_shim, /, *args, **kwargs):
    # Builtin `exec`, with module scope in a block body (see `__vis_namespaces__`),
    # and text with top-level `await` runs to the end before exec returns.
    rest = dict(kwargs)
    closure = rest.pop("closure", None)
    call = __vis_call_args__(args, rest)
    if call is None:
        return __vis_real_exec__(*args, **kwargs)
    source, globals, locals = call
    frame = __vis_caller_frame__(1)
    g, loc, live = __vis_namespaces__("exec", frame, globals, locals)
    if closure is not None or not isinstance(source, (str, bytes, bytearray)):
        code = source

        def run():
            return __vis_real_exec__(source, g, loc, closure=closure)

    else:
        code = __vis_source_code__(source, "exec", frame, __vis_exec_probe__, g, loc)

        def run():
            if code.co_flags & __vis_co_coroutine__:
                __vis_run_awaiting__(code, g, loc)
                return None
            return __vis_real_exec__(code, g, loc)

    return run() if live is None else __vis_in_block__(g, live, code, run)


def __vis_builtin_shim__(real, call):
    # A callable that stands in for the builtin `real` and reads as that builtin
    # to isinstance, inspect and help(). Like the builtin it is no descriptor,
    # so `class K: f = eval` keeps `K().f("1")` a plain call, and it has no
    # `__dict__`. `call` IS its `__call__`, so a call adds one Python frame, as a
    # function would. It copies as itself and pickles as the builtin, by name.
    name = real.__name__

    def shim_new(cls, *args, **kwargs):
        raise TypeError("cannot create 'builtin_function_or_method' instances")

    def shim_getattr(self, attr):
        # `__qualname__` cannot sit in a class namespace as a plain value.
        if attr == "__qualname__":
            return name
        raise AttributeError(
            "'builtin_function_or_method' object has no attribute '" + attr + "'"
        )

    def shim_repr(self):
        return "<built-in function " + name + ">"

    def shim_reduce(self):
        return (__vis_real_eval__, ("__import__('builtins')." + name,))

    def shim_copy(self):
        return self

    def shim_deepcopy(self, memo):
        return self

    def shim_signature(self):
        return __import__("inspect").signature(real)

    cls = type(
        "builtin_function_or_method",
        (),
        {
            "__slots__": ("__weakref__",),
            "__new__": shim_new,
            "__call__": call,
            "__getattr__": shim_getattr,
            "__repr__": shim_repr,
            "__reduce__": shim_reduce,
            "__copy__": shim_copy,
            "__deepcopy__": shim_deepcopy,
            "__class__": property(lambda self: type(real)),
            "__signature__": property(shim_signature),
            "__text_signature__": real.__text_signature__,
            "__self__": real.__self__,
            "__name__": name,
            # A property: pydoc drops a docstring that equals the class's own.
            "__doc__": property(lambda self: real.__doc__),
            "__module__": "builtins",
        },
    )
    return __vis_builtins_mod__.object.__new__(cls)


eval = __vis_builtin_shim__(__vis_real_eval__, __vis_eval__)
exec = __vis_builtin_shim__(__vis_real_exec__, __vis_exec__)


__vis_anext_missing__ = object()


def anext(iterator, default=__vis_anext_missing__):
    """Return an awaitable for the next item of an async iterator, or default at its end."""
    # The builtin with a default calls __await__ of the step again on each
    # resume, so a host read that needs more than one take never finishes.
    # The step starts now, as the builtin does, so gathered reads overlap.
    try:
        step = type(iterator).__anext__
    except AttributeError:
        raise TypeError("'%s' object is not an async iterator" % type(iterator).__name__) from None
    pending = step(iterator)
    if default is __vis_anext_missing__:
        return pending

    async def settle():
        try:
            return await pending
        except StopAsyncIteration:
            return default

    return settle()


def locals():
    # At module level `locals() is globals()` — `'{x}'.format(**locals())` and
    # `locals()['x']` are module idioms. In a block body report globals; inside a
    # real function report that function's own frame.
    frame = __vis_caller_frame__(1)
    if __vis_is_block_frame__(frame):
        return __vis_globals__()
    return frame.f_locals if frame is not None else __vis_globals__()


def vars(*obj):
    if obj:
        return __vis_real_vars__(*obj)
    frame = __vis_caller_frame__(1)
    if __vis_is_block_frame__(frame):
        return __vis_globals__()
    return frame.f_locals if frame is not None else __vis_globals__()


def __vis_body_awaits__(fn):
    # Does THIS function's own body await? Walks the body but stops at every
    # nested function scope (`def`, `async def`, `lambda`), whose awaits belong to
    # that scope, not this one. A comprehension is NOT a stop: `[await f(x) for x
    # in xs]` is exactly what makes the enclosing function async.
    stack = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(
            node,
            (
                __vis_ast__.FunctionDef,
                __vis_ast__.AsyncFunctionDef,
                __vis_ast__.Lambda,
            ),
        ):
            continue
        if isinstance(
            node,
            (__vis_ast__.Await, __vis_ast__.AsyncFor, __vis_ast__.AsyncWith),
        ):
            return True
        stack.extend(__vis_ast__.iter_child_nodes(node))
    return False


class __vis_AsyncDefFix__(__vis_ast__.NodeTransformer):
    # PROMOTE a plain `def` that awaits to `async def`. The block itself already
    # runs as a coroutine (top-level `await` is the normal way to call a tool), so
    # a model factoring those same lines into the helper the system prompt asks
    # for hit a bare `SyntaxError: 'await' outside async function` — the ONE
    # keyword the sandbox exists to make ordinary, refused the moment it moved
    # inside a function. Promotion is the same answer the top level already gets:
    # the helper is awaited at its call site, like any coroutine.
    #
    # `visit` is depth-first, so a nested `def` is promoted before its parent is
    # judged, and an await that belongs to the inner helper never drags the outer
    # one along.
    def visit_FunctionDef(self, node):
        self.generic_visit(node)
        if not __vis_body_awaits__(node):
            return node
        promoted = __vis_ast__.AsyncFunctionDef(
            name=node.name,
            args=node.args,
            body=node.body,
            decorator_list=node.decorator_list,
            returns=node.returns,
            type_comment=getattr(node, "type_comment", None),
        )
        type_params = getattr(node, "type_params", None)
        if type_params is not None:
            promoted.type_params = type_params
        return __vis_ast__.copy_location(promoted, node)


class __vis_AwaitFix__(__vis_ast__.NodeTransformer):
    # Wrap the operand of every `await EXPR` as `await __vis_awaitable__(EXPR)`
    # so awaiting a value that is NOT a real awaitable (a tool result that
    # already settled — `x = grep(...); await x`) returns the value instead of
    # raising. Visits the WHOLE tree so a nested `await` (inside `print(...)`,
    # an arg, a comprehension) is fixed too; real awaitables are untouched.
    def visit_Await(self, node):
        self.generic_visit(node)
        node.value = __vis_ast__.Call(
            func=__vis_ast__.Name(id="__vis_awaitable__", ctx=__vis_ast__.Load()),
            args=[node.value],
            keywords=[],
        )
        return node


def __vis_normalize_module__(tree, flags):
    # THE block rewrite, and the ONLY one: every source this runtime runs is
    # normalized here — the block the model just wrote (`__vis_run_async__`) AND the
    # helpers a fresh process replays from the session snapshot
    # (`__vis_restore_defs__`). Replaying RAW source made a restored helper a
    # different language from the one the session had written: `await` on an
    # already-settled value RAISED instead of passing through (`__vis_AwaitFix__`),
    # a plain `def` whose body awaits did not compile at all and was dropped from the
    # toolbox (`__vis_AsyncDefFix__`), and a tool call inside it stayed a deferred
    # thunk (the settle wrap below). A helper must behave after a gateway restart
    # exactly as it did in the block that defined it.
    tree = __vis_AsyncDefFix__().visit(tree)
    tree = __vis_AwaitFix__().visit(tree)
    tree, _ = __vis_fix_asyncio_imports__(tree)
    tree = __vis_StarImportFix__().visit(tree)
    tree = __vis_AnnFix__(
        bool(flags & __vis_future_mod__.annotations.compiler_flag)
    ).visit(tree)

    # Package tools return already-started RPCs. Leave their awaitables where
    # Python puts them; the block tracks any calls it never awaits.
    if globals().get("__vis_package_tools__"):
        return __vis_ast__.fix_missing_locations(tree)

    # Legacy embedder auto-settle, exactly like the sync per-form path: wrap the value of
    # every assignment / bare expression in `__vis_settle__(...)` so a bare
    # deferred tool call (`res = grep(...)`, or a lone `grep(...)`) RUNS in place
    # — later statements (and `print(res)`) then see the real value, not a
    # `__vis_Call__` thunk. settle is identity for plain values and idempotent for
    # thunks already consumed by `await`/`gather`, so wrapping is always safe.
    #
    # EVERY statement, at EVERY depth — not only `tree.body`. A statement nested
    # in `try:` / `if:` / `for:` / `with:` or inside a `def` used to keep its
    # thunk instead: `for p in paths: patch(p, edits)` built N thunks and ran
    # NONE of them, and `try: r = cat(p)` bound a thunk whose refusal then
    # surfaced OUTSIDE the very handler written for it. A tool call now runs
    # where it is written. Nested statements use the cheap `__vis_settle_stmt__`
    # (thunks only, no `__vis_pyify__` walk) because a loop body is hot code;
    # TOP-LEVEL keeps full `__vis_settle__`, which also rebuilds foreign proxies.
    # A call in EXPRESSION position still defers — that is the seam `gather`
    # needs, so `hs = [bash(c) for c in cmds]` still batches — and so does every
    # statement inside an `async def`: a coroutine is where HOLDING an awaitable
    # (`t = asyncio.to_thread(f, x)` ... `await gather(t, u)`) is the idiom, and
    # `await` is right there to spend it. The ONE statement that settles ANYWAY is
    # `return`: the value a function hands its CALLER has left the scope that could
    # await it, so it goes through `__vis_settle_return__` instead.
    def __vis_wrap__(v, __vis_fn__="__vis_settle__"):
        return __vis_ast__.Call(
            func=__vis_ast__.Name(id=__vis_fn__, ctx=__vis_ast__.Load()),
            args=[v],
            keywords=[],
        )

    __vis_nodes__ = list(__vis_ast__.walk(tree))
    __vis_top__ = {__vis_builtins__.id(__vis_node__) for __vis_node__ in tree.body}
    __vis_coro__ = set()
    for __vis_node__ in __vis_nodes__:
        if isinstance(__vis_node__, __vis_ast__.AsyncFunctionDef):
            for __vis_sub__ in __vis_ast__.walk(__vis_node__):
                __vis_coro__.add(__vis_builtins__.id(__vis_sub__))
    for __vis_node__ in __vis_nodes__:
        if not isinstance(
            __vis_node__,
            (
                __vis_ast__.Assign,
                __vis_ast__.AnnAssign,
                __vis_ast__.Expr,
                # `return cat(p)` in a helper is a STATEMENT too: without this the
                # caller got a thunk back and `'x' + helper(...)` died with a
                # TypeError naming `__vis_Call__` instead of doing the read.
                __vis_ast__.Return,
            ),
        ):
            continue
        __vis_v__ = __vis_node__.value
        if __vis_v__ is None:  # a bare `x: int` annotation has no value
            continue
        if __vis_builtins__.id(__vis_node__) in __vis_top__:
            __vis_node__.value = __vis_wrap__(__vis_v__)
        elif isinstance(__vis_v__, __vis_ast__.Constant):
            # A bare string statement is a DOCSTRING: wrapping it in a call would
            # strip `__doc__` off the def or class it opens. A constant can never be
            # a thunk, so nothing is lost by leaving every one of them alone.
            continue
        elif isinstance(__vis_node__, __vis_ast__.Return):
            # A `return` LEAVES the scope that could still `await`, so it settles at
            # every helper kind, `async def` included, and reaches into the container
            # the helper answers with. See `__vis_settle_return__`.
            __vis_node__.value = __vis_wrap__(__vis_v__, "__vis_settle_return__")
        elif __vis_builtins__.id(__vis_node__) in __vis_coro__:
            continue
        else:
            __vis_node__.value = __vis_wrap__(__vis_v__, "__vis_settle_stmt__")

    # The ONE expression position that settles is an ELEMENT a call consumes. A
    # comprehension or a literal list / tuple / set / dict written straight into a
    # call's arguments hands that call its elements, and a C consumer such as
    # `str.join` or `json.dumps` type-checks them without touching one dunder, so a
    # thunk there could never settle itself: `'\n'.join(cat(p, a, b) for a, b in
    # spans)` died with "expected str instance, __vis_Call__ found". An element
    # that holds a call now settles where it is written, at every depth of such a
    # literal. The calls that BATCH or only STORE their elements keep the thunks,
    # as `hs = [bash(c) for c in cmds]` does, so `gather(*(bash(c) for c in
    # cmds))`, `hs.extend(...)` and `jobs.append((k, bash(c)))` still batch.
    # Settling early anywhere else costs concurrency at most: `gather` hands a
    # plain value straight back.
    __vis_keep__ = {
        "gather",
        "wait",
        "as_completed",
        "list",
        "tuple",
        "set",
        "frozenset",
        "dict",
        "append",
        "extend",
        "insert",
        "add",
        "update",
    }
    __vis_lits__ = (
        __vis_ast__.List,
        __vis_ast__.Tuple,
        __vis_ast__.Set,
        __vis_ast__.Dict,
        __vis_ast__.ListComp,
        __vis_ast__.SetComp,
        __vis_ast__.GeneratorExp,
        __vis_ast__.DictComp,
    )

    def __vis_consume__(v):
        if isinstance(v, __vis_ast__.Starred):
            v.value = __vis_consume__(v.value)
        elif isinstance(v, (__vis_ast__.List, __vis_ast__.Tuple, __vis_ast__.Set)):
            v.elts = [__vis_consume__(e) for e in v.elts]
        elif isinstance(v, __vis_ast__.Dict):
            v.keys = [k if k is None else __vis_consume__(k) for k in v.keys]
            v.values = [__vis_consume__(e) for e in v.values]
        elif isinstance(v, __vis_ast__.DictComp):
            v.key = __vis_consume__(v.key)
            v.value = __vis_consume__(v.value)
        elif isinstance(v, __vis_lits__):  # the list / set / generator comprehensions
            v.elt = __vis_consume__(v.elt)
        elif any(isinstance(n, __vis_ast__.Call) for n in __vis_ast__.walk(v)):
            return __vis_wrap__(v, "__vis_settle_stmt__")
        return v

    for __vis_node__ in __vis_nodes__:
        if not isinstance(__vis_node__, __vis_ast__.Call):
            continue
        __vis_f__ = __vis_node__.func
        __vis_name__ = getattr(__vis_f__, "id", None) or getattr(__vis_f__, "attr", "")
        if __vis_name__ in __vis_keep__ or __vis_name__.startswith("__vis_"):
            continue
        for __vis_a__ in __vis_node__.args + [k.value for k in __vis_node__.keywords]:
            if isinstance(__vis_a__, __vis_ast__.Starred):
                __vis_a__ = __vis_a__.value
            if isinstance(__vis_a__, __vis_lits__):
                __vis_consume__(__vis_a__)
    # Every wrap above is a NEW node with no position: `compile()` refuses an AST
    # whose expr is missing `lineno` (the whole snapshot replay silently restored
    # nothing), so locations are filled in once the tree is final.
    __vis_ast__.fix_missing_locations(tree)
    return tree


def __vis_pin_runtime__(g):
    # PIN the engine's own names into `builtins`.
    #
    # `globals().clear()`, `del __vis_settle__`, `for k in list(globals()): del
    # globals()[k]` — all legal Python, and CPython keeps the RUNNING block alive
    # through them: a frame captures its builtins at creation, so `print(...)`
    # still resolves after the module dict is emptied. Our rewritten block body
    # calls engine helpers by bare name (`__vis_settle__`, `__vis_Call__` around
    # every deferred tool call), and those lived ONLY in globals — so the very
    # statement that cleared them made the REST OF THE SAME BLOCK die with a
    # nonsense __vis_Call__-not-defined, extension-is-inactive
    # NameError, pointing the model at a tool that was never involved.
    # (Between blocks `ensure-async-runtime!` reinstalls the runtime; this is the
    # mid-block half of the same story.) Mirroring into builtins costs one dict
    # scan per block and gives the helpers exactly `print`'s survival rule.
    import builtins as __vis_b__

    for __n__ in list(g):
        if __n__.startswith("__vis_") or __n__.startswith("__Vis"):
            try:
                setattr(__vis_b__, __n__, g[__n__])
            except Exception:
                pass


__vis_blocks_kept__ = 128


def __vis_source_is_live__(name):
    # Does a definition the model can still CALL come from this block? A `def`
    # persists for the WHOLE SESSION, across turns — so dropping its source made a
    # helper unreadable while it was still callable: `inspect.getsource(helper)`
    # raised OSError and the only way to change it was to re-paste it from memory.
    # Best effort, and deliberately cheap: a function bound to a global NAME, or a
    # CLASS whose body that block holds — a `@dataclass` has no method the session
    # wrote, so a class is pinned by its own `class <Name>` line instead.
    # Engine names are skipped — `__vis_main__` is THIS runtime's wrapper for the
    # block that ran last, so counting it would pin one dead block forever.
    for __n__, __v__ in list(globals().items()):
        if __n__.startswith("__vis_") or __n__.startswith("__Vis"):
            continue
        try:
            __c__ = __vis_def_code__(__v__)
            if __c__ is not None and __c__.co_filename == name:
                return True
            if isinstance(__v__, type):
                __e__ = __vis_linecache__.cache.get(name)
                if __e__ and ("class " + __v__.__name__) in "".join(__e__[2]):
                    return True
        except Exception:
            pass
    return False


def __vis_evict_sources__(kept):
    # Oldest-first, but a block that still backs a live definition is PINNED and
    # skipped instead of dropped: the cap bounds DEAD blocks, not live ones. A
    # redefinition unbinds the old function, so the block that held it stops being
    # live and evicts on the next pass — this cannot grow without a live referent.
    # `len(kept) - 1` because the NEWEST entry is the block about to RUN: nothing is
    # bound from it yet, so a liveness test would call it dead and drop the source
    # its own traceback and assert introspection are about to read.
    over = len(kept) - __vis_blocks_kept__
    i = 0
    while over > 0 and i < len(kept) - 1:
        if __vis_source_is_live__(kept[i]):
            i += 1
        else:
            __vis_linecache__.cache.pop(kept.pop(i), None)
            over -= 1


def __vis_register_source__(src):
    # Make a block READABLE BACK. Every `def`/`class` the model writes lands in
    # a code object whose co_filename is synthetic, and nothing on disk backs
    # it: `inspect.getsource`, `inspect.getsourcelines`, `traceback`'s source
    # echo and the pytest shim's assert introspection all read through
    # `linecache`, so without this entry each of them failed with
    # `OSError: could not get source code` — the sandbox could RUN code it
    # could not SHOW.
    #
    # The name is UNIQUE PER BLOCK. Two blocks share no line numbering, so one
    # shared `<prog>` would hand a LATER block's text back for an EARLIER
    # block's function — wrong source, silently, which is worse than the error.
    # Only the newest `__vis_blocks_kept__` sources stay resident, EXCEPT the
    # ones that still back a live definition — see `__vis_evict_sources__`.
    g = globals()
    # The namespace as the HOST handed it over — everything auto-imported or bound
    # before the session's first block. Captured here because this runs before that
    # block (and before a restore), and it is what keeps `__vis_defs_snapshot__`
    # from re-emitting shims and tools as if the session had defined them.
    if "__vis_boot_names__" not in g:
        g["__vis_boot_names__"] = set(g.keys())
    n = int(g.get("__vis_block_no__") or 0) + 1
    g["__vis_block_no__"] = n
    name = "<prog:" + str(n) + ">"
    # THIS block's source, for the pytest shim's inline assert introspection.
    g["__vis_src__"] = src
    # mtime None means "no file behind it", which is exactly what
    # `linecache.checkcache` needs to leave the entry alone instead of
    # dropping it on the next lookup.
    __vis_linecache__.cache[name] = (len(src), None, src.splitlines(True), name)
    kept = g.get("__vis_block_names__")
    if kept is None:
        kept = []
        g["__vis_block_names__"] = kept
    kept.append(name)
    __vis_evict_sources__(kept)
    return name


def __vis_def_code__(v):
    # The code object behind a callable, THROUGH a decorator: `functools.wraps` and
    # `lru_cache` hand back a wrapper with no `__code__` of its own, and a helper
    # that vanished from `defs()` the moment it was cached is a helper the session
    # cannot read back or restore.
    code = getattr(v, "__code__", None)
    if code is None:
        wrapped = getattr(v, "__wrapped__", None)
        if wrapped is not None:
            code = getattr(wrapped, "__code__", None)
    return code


def __vis_user_defs__():
    # Every FUNCTION this session's own blocks defined, sorted by name. A `def`
    # is recognized by its code object's SYNTHETIC filename — the `<prog:N>`
    # `__vis_register_source__` minted for the block — so an imported function
    # (backed by a real file) and every engine internal are out.
    __vis_out__ = []
    __vis_prot__ = set(globals().get("__vis_protected_names__") or [])
    for __n__, __v__ in list(globals().items()):
        if __n__.startswith("_") or __n__ in __vis_prot__:
            continue
        __c__ = __vis_def_code__(__v__)
        __f__ = getattr(__c__, "co_filename", "") if __c__ is not None else ""
        if isinstance(__f__, str) and __f__.startswith("<prog:"):
            __vis_out__.append((__n__, __v__))
    __vis_out__.sort()
    return __vis_out__


class __vis_AproposItem__(
    __vis_collections__.namedtuple("AproposItem", ["type", "name", "body"])
):
    """One regex match: its type, the exact name accepted by `doc`, and opening text."""

    __slots__ = ()


def __vis_def_gist__(text, limit=72):
    # The one line a LISTING can afford: the docstring's first non-blank line,
    # whitespace collapsed and bounded. The whole of it stays one `doc(name)`
    # away — the same push/pull a tool's page gets.
    for line in str(text or "").splitlines():
        line = " ".join(line.split())
        if line:
            return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"
    return ""


def __vis_def_docs__():
    # The DOCSTRING of every helper this session defined, keyed by name, and ""
    # when it has none. The host reads this back as that helper's document: a
    # documented helper owns a `doc(name)` page. Session-local helpers are found
    # with `defs(pattern=...)`, not the host's `apropos` catalogue.
    import inspect

    out = {}
    for n, fn in __vis_user_defs__():
        try:
            out[n] = (inspect.getdoc(fn) or "").strip()
        except Exception:
            out[n] = ""
    return out


def __vis_def_type__(value):
    # Read the type name without invoking the value's repr or a metaclass hook.
    return __vis_def_gist__(type.__dict__["__name__"].__get__(type(value)), 40)


def __vis_def_call__(name, fn):
    """A bounded call hint; defaults show types, never values or annotations."""
    import inspect

    try:
        parameters = list(inspect.signature(fn, eval_str=False).parameters.values())
        parts = []
        keyword_separator = True
        for i, p in enumerate(parameters):
            if p.kind == p.KEYWORD_ONLY and keyword_separator:
                parts.append("*")
                keyword_separator = False
            prefix = ""
            if p.kind == p.VAR_POSITIONAL:
                prefix = "*"
                keyword_separator = False
            elif p.kind == p.VAR_KEYWORD:
                prefix = "**"
            part = prefix + p.name
            if p.default is not p.empty:
                part += "=<" + __vis_def_type__(p.default) + ">"
            parts.append(part)
            if p.kind == p.POSITIONAL_ONLY and (
                i + 1 == len(parameters) or parameters[i + 1].kind != p.POSITIONAL_ONLY
            ):
                parts.append("/")
        call = name + "(" + ", ".join(parts) + ")"
    except Exception:
        call = name + "(...)"
    return __vis_def_gist__(call, 120)


def __vis_def_calls__():
    # Helper doc pages share the index's safe hints, not expanded default values.
    return {n: __vis_def_call__(n, fn) for n, fn in __vis_user_defs__()}


def __vis_dotted_doc__(target):
    # ONE MEMBER of a sandbox module, read LIVE: `doc("pandas.read_csv")`. The
    # capability index the host ships names what a module LENDS; the prose of a
    # single member lives ON that member, so it is read off the object itself and
    # can never drift from it. Only the head module is imported — the same cost
    # the block that calls the member would pay anyway.
    import importlib
    import inspect

    # Python spells attribute access with a DOT. A reader arriving from a pytest
    # node id or an entry point writes `pandas::read_csv` or `pandas:read_csv` — it
    # is the same member, so a colon is read as the dot it meant, never refused.
    dotted = "".join(str(target or "").split()).replace("::", ".").replace(":", ".")
    parts = [p for p in dotted.split(".") if p]
    if not parts:
        return ""

    obj = None
    used = 0
    # The LONGEST importable prefix wins: `mpl_toolkits.mplot3d` is itself a
    # module, while `pandas.read_csv` stops at `pandas`. A BARE name imports
    # itself, which is how a shim the generated index never saw still has a page.
    for i in range(len(parts), 0, -1):
        try:
            obj = importlib.import_module(".".join(parts[:i]))
            used = i
            break
        except Exception:
            obj = None
    if obj is None:
        # A shim GLOBAL (`attach`, `ls`) is a name in this namespace, not a module.
        obj = globals().get(parts[0], getattr(__vis_builtins_mod__, parts[0], None))
        used = 1
        if obj is None:
            return ""
    # module, while `pandas.read_csv` stops at `pandas`.
    for i in range(len(parts) - 1, 0, -1):
        try:
            obj = importlib.import_module(".".join(parts[:i]))
            used = i
            break
        except Exception:
            obj = None
    if obj is None:
        # A shim GLOBAL (`attach`, `ls`) is a name in this namespace, not a module.
        obj = globals().get(parts[0], getattr(__vis_builtins_mod__, parts[0], None))
        used = 1
        if obj is None:
            return ""

    for name in parts[used:]:
        obj = getattr(obj, name, None)
        if obj is None:
            return ""

    if inspect.ismodule(obj):
        kind = "module"
    elif inspect.isclass(obj):
        kind = "class"
    elif callable(obj):
        kind = "callable"
    else:
        kind = "data"

    out = ["# " + dotted + "  ·  " + kind]
    if kind in ("class", "callable"):
        try:
            out.append(parts[-1] + str(inspect.signature(obj)))
        except Exception:
            pass
    own = getattr(obj, "__doc__", None)
    text = inspect.cleandoc(own) if isinstance(own, str) and own.strip() else ""
    if text:
        out.append(text)
    elif len(parts) < 2:
        # A BARE name with no prose has nothing to add — the caller already holds
        # whatever page the capability index knows.
        return ""
    else:
        out.append(
            'No prose on this member. `doc("'
            + parts[0]
            + '")` names every name '
            + parts[0]
            + " lends and what it refuses."
        )
    return "\n".join(out)


def __vis_def_origin__(fn):
    import inspect

    where = getattr(__vis_def_code__(fn), "co_filename", "?")
    label = __vis_def_gist__(where, 48)
    if where == globals().get("__vis_restored_block__"):
        label += " (restored)"
    try:
        return label + " | " + str(len(inspect.getsourcelines(fn)[0])) + " lines"
    except Exception:
        return label + " | source unavailable"


def __vis_def_details__(name, fn):
    """Source identity and advisory dependency names; no state values are printed."""
    import hashlib
    import inspect
    import symtable
    import textwrap

    rows = [__vis_def_call__(name, fn), __vis_def_origin__(fn)]
    try:
        fn = inspect.unwrap(fn)
        source = inspect.getsource(fn)
    except Exception:
        return "\n".join(rows + ["Source and dependencies unavailable."])
    rows.append("Source SHA-256: " + hashlib.sha256(source.encode()).hexdigest())
    try:
        table = symtable.symtable(textwrap.dedent(source), "<defs>", "exec")
        pending = [t for t in table.get_children() if t.get_name() == fn.__name__]
        if not pending:
            raise ValueError("no function scope")
        names = set()
        while pending:
            scope = pending.pop()
            names.update(
                s.get_name()
                for s in scope.get_symbols()
                if s.is_referenced() and s.is_global()
            )
            pending.extend(scope.get_children())
        captured = dict(zip(fn.__code__.co_freevars, fn.__closure__ or ()))
        bindings = fn.__globals__
        names.update(captured)
        names = sorted(
            n
            for n in names
            if not n.startswith("__vis_")
            and (n in captured or n in bindings or n not in fn.__builtins__)
        )
        rows.append(f"Source dependencies: {min(len(names), 20)} shown of {len(names)}")
        for n in names[:20]:
            if n in captured:
                try:
                    state = __vis_def_type__(captured[n].cell_contents) + ", captured"
                except ValueError:
                    state = "missing captured value"
            elif n in bindings:
                state = __vis_def_type__(bindings[n]) + ", present"
            else:
                state = "missing"
            rows.append("  " + __vis_def_gist__(n, 80) + " [" + state + "]")
    except Exception:
        rows.append("Source dependencies unavailable; not a self-contained guarantee.")
    rows.append(
        "Advisory: source-derived names, liveness unknown; dynamic lookups are not "
        "verified. Default/decorator expressions are not analyzed. The source "
        "fingerprint does not cover global, default or captured state."
    )
    return "\n".join(rows)


def __vis_defs__(name=None, *, pattern=None, limit=20, offset=0, details=False):
    """Find and refine the helpers and variables this session defined.

    `defs()` lists up to 20 entries: helpers sorted by name, then variables.
    A helper row is its call hint and first docstring line; a variable row is
    its type and size, never its value. Rows mark only exceptions: a restored
    helper and a value that is not saved, with the reason. Match counts appear
    only when a pattern or a page hides rows.
    `pattern` is a case-sensitive regex over names, a helper's first docstring
    line (the 72-character gist) and a variable's type. `limit` is an integer
    from 1 to 100; `offset` is a nonnegative integer into the matches.
    Call hints are capped at 120 characters, omit annotations and show only
    default types (`=<str>`), never values. They are hints, not executable code.

    `defs("name")` returns a helper's exact source, or a variable's row.
    `defs["name"]` is the same lookup.
    `defs("name", details=True)` instead returns a helper's origin, source
    SHA-256 and up to 20 source-derived dependency names with types and
    presence, including captured names. No state values appear.
    This advisory view cannot prove dynamic dependencies or handle liveness;
    default/decorator expressions are not analyzed. The fingerprint identifies
    source, not the current global, default or captured state.
    Named lookups cannot be combined with listing controls.

    Read source before refining a stable name. At phase boundaries review your
    helpers and variables and explicitly `del` obsolete names after checking
    callers, aliases and captured defaults; `del` also frees the value.
    Nothing is automatically deleted or promoted.
    Helpers, imports and saved variables persist across turns and are
    re-created after a sandbox restart, marked `(restored)`. A value over 1 MiB
    (4 MiB for all values) or one that cannot be pickled — an open file, a
    handle, a generator — is not saved; external resources need reinitializing.
    """
    import inspect
    import re

    if name is not None and not isinstance(name, str):
        raise TypeError("defs: name must be a string")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("defs: limit must be an integer from 1 to 100")
    if type(offset) is not int or offset < 0:
        raise ValueError("defs: offset must be a nonnegative integer")
    if name is not None and (pattern is not None or limit != 20 or offset != 0):
        raise ValueError("defs: named lookups cannot use pattern, limit or offset")
    if details and name is None:
        raise ValueError("defs: details requires an exact name")
    if pattern is not None and not isinstance(pattern, str):
        raise TypeError("defs: pattern must be a regex string")
    try:
        matcher = re.compile(pattern) if pattern is not None else None
    except re.error as exc:
        raise ValueError("defs: invalid regex pattern") from exc
    g = globals()
    live = __vis_user_defs__()
    lost = (g.get("__vis_restore_report__") or {}).get("lost", {})
    if name is not None:
        fn = dict(live).get(name)
        if fn is None:
            entry = __vis_snapshot__()[1].get(name)
            if entry and entry[0] in ("variable", "class") and name in g:
                return __vis_var_row__(name, g[name], entry[1])
            if name in lost and name not in g:
                return __vis_def_gist__(name, 80) + " | lost on restart: " + lost[name]
            raise NameError(
                "defs: this session defined no function or variable named "
                + repr(name[:80])
                + ' — search with defs(pattern="...").'
            )
        if details:
            return __vis_def_details__(name, fn)
        try:
            return inspect.getsource(fn)
        except Exception:
            return "# source unavailable for " + __vis_def_gist__(name, 80)
    docs = __vis_def_docs__()
    entries = __vis_snapshot__()[1]
    variables = [
        (n, g[n], status)
        for n, (kind, status) in sorted(entries.items())
        if kind in ("variable", "class") and not n.startswith("_") and n in g
    ]
    matches = []
    for n, fn in live:
        gist = __vis_def_gist__(docs.get(n))
        if matcher is None or matcher.search(n) or matcher.search(gist):
            matches.append((n, fn, gist, None))
    for n, value, status in variables:
        if (
            matcher is None
            or matcher.search(n)
            or matcher.search(__vis_var_kind__(value))
        ):
            matches.append((n, value, "", status))
    for n, reason in sorted(lost.items()):
        if n not in g and (matcher is None or matcher.search(n)):
            matches.append((n, None, reason, "lost on restart"))
    page = matches[offset : offset + limit]
    head = (
        f"{len(live)} function{'s' if len(live) != 1 else ''} and"
        f" {len(variables)} variable{'s' if len(variables) != 1 else ''}"
    )
    # Every row costs tokens on each later request, so rows state only the
    # exceptions (restored, not saved), and counts appear only when hidden.
    if matcher is not None or offset or len(page) < len(matches):
        head += f" | {len(matches)} matches | {len(page)} shown (offset={offset})"
    rows = [head]
    if not live and not variables and not matches:
        rows.append(
            "nothing defined by this session yet — define a helper or keep a result"
            " in a variable to reuse it."
        )
    restored = g.get("__vis_restored_block__")
    for n, value, gist, status in page:
        if status == "lost on restart":
            rows.append("  " + __vis_def_gist__(n, 80) + " | lost on restart: " + gist)
            continue
        if status is not None:
            row = "  " + __vis_def_gist__(n, 80) + ": " + __vis_var_kind__(value)
        else:
            row = "  " + __vis_def_call__(n, value)
            where = getattr(__vis_def_code__(value), "co_filename", None)
            if restored is not None and where == restored:
                row += " (restored)"
            status = entries.get(n, ("function", "saved"))[1]
        if status != "saved":
            row += " | not saved: " + status
        rows.append(row + (" | " + gist if gist else ""))
    if offset + len(page) < len(matches):
        rows.append(f"More: offset={offset + len(page)}.")
    return "\n".join(rows)


class __vis_Defs__:
    # A function cannot take a subscript, so `defs` is this callable:
    # `defs["name"]` reads like the mapping it lists. `__wrapped__` keeps the
    # signature and the docstring that `inspect` and `doc` read.

    def __init__(self, fn):
        self.__wrapped__ = fn
        self.__doc__ = fn.__doc__
        self.__name__ = self.__qualname__ = "defs"

    def __call__(self, *args, **kwargs):
        return self.__wrapped__(*args, **kwargs)

    def __getitem__(self, name):
        return self.__wrapped__(name)

    def __repr__(self):
        return "<function defs>"


defs = __vis_Defs__(__vis_defs__)


def __vis_var_kind__(value):
    # A variable's TYPE and size, never its value: a listing must not print
    # state, and `len` runs only on the builtin types whose length is free.
    t = type(value)
    if isinstance(value, type):
        return "class"
    kind = __vis_def_type__(value)
    if t in (str, bytes, bytearray):
        return kind + ", " + str(len(value)) + (" chars" if t is str else " bytes")
    if t in (list, tuple, dict, set, frozenset):
        return (
            kind + ", " + str(len(value)) + (" item" if len(value) == 1 else " items")
        )
    return kind


def __vis_var_row__(name, value, status):
    return (
        __vis_def_gist__(name, 80)
        + ": "
        + __vis_var_kind__(value)
        + " | "
        + ("saved" if status == "saved" else "not saved: " + status)
    )


def __vis_bound_name__(src):
    # The module-level NAME a chunk actually binds — which is NOT always the global
    # it is stored under. `twice = outer()` reads back as the INNER `def inner`,
    # and `alias = public` reads back as `public`'s own source; emitting either
    # under its own name silently lost the name the session calls it by.
    try:
        mod = __vis_ast__.parse(src)
    except Exception:
        return None
    if not mod.body:
        return None
    st = mod.body[-1]
    if isinstance(
        st,
        (__vis_ast__.FunctionDef, __vis_ast__.AsyncFunctionDef, __vis_ast__.ClassDef),
    ):
        return st.name
    if (
        isinstance(st, __vis_ast__.Assign)
        and len(st.targets) == 1
        and isinstance(st.targets[0], __vis_ast__.Name)
    ):
        return st.targets[0].id
    return None


def __vis_chunk__(text, name):
    # ONE independently valid statement group for the snapshot. Every chunk is
    # DEDENTED and PARSE-CHECKED before it is written, because a helper defined
    # inside `if:`/`try:`/another `def` reads back INDENTED: one such line made the
    # whole file unparseable, and an unparseable file cost the session EVERY
    # helper, not just that one. A chunk that still will not parse is dropped here,
    # where dropping it is free.
    import textwrap

    try:
        src = textwrap.dedent(text).rstrip()
    except Exception:
        return None
    bound = __vis_bound_name__(src)
    if bound is None:
        return None
    if bound != name:
        src += "\n" + name + " = " + bound
    return (src + "\n", bound)


def __vis_class_source__(cls, blocks):
    # `inspect.getsource` cannot read a SANDBOX class: it resolves the file through
    # `cls.__module__`, and a block is not a module. The class body is in linecache
    # under the block that defined it, so find it THERE — a helper that returns a
    # session class is a NameError after a restart if the class does not come back
    # with it. Searched newest block first (a redefinition wins) and by NAME, not
    # through a method: a `@dataclass` has no method the session wrote, and reading
    # it through one dropped the whole class. The decorator lines are part of the
    # class — `@dataclass` is what gives it its `__init__`.
    #
    # `blocks` caches each block's text and class bodies: a block name is unique
    # and its text never changes, and parsing every kept block again after every
    # block was most of a class's snapshot cost.
    name = getattr(cls, "__name__", "")
    if not name:
        return None
    needle = "class " + name
    for block_name in reversed(list(globals().get("__vis_block_names__") or [])):
        entry = __vis_linecache__.cache.get(block_name)
        if not entry:
            continue
        known = blocks.get(block_name)
        if known is None or known[0] is not entry:
            block = "".join(entry[2])
            bodies = {}
            try:
                tree = __vis_ast__.parse(block)
            except Exception:
                tree = None
            if tree is not None:
                lines = block.splitlines()
                for node in __vis_ast__.walk(tree):
                    if (
                        isinstance(node, __vis_ast__.ClassDef)
                        and node.name not in bodies
                    ):
                        start = min(
                            [node.lineno] + [d.lineno for d in node.decorator_list]
                        )
                        bodies[node.name] = "\n".join(
                            lines[start - 1 : node.end_lineno]
                        )
            known = blocks[block_name] = (entry, block, bodies)
        if needle not in known[1]:
            continue
        body = known[2].get(name)
        if body is not None:
            return body
    return None


def __vis_literal_ok__(rep):
    # Does this repr read back as a LITERAL? `float('nan')` reprs as bare `nan`,
    # which is a NameError at restore — and before the chunk check that single
    # statement failed the whole file.
    try:
        __vis_ast__.literal_eval(rep)
        return True
    except Exception:
        return False


__vis_plain_leaves__ = frozenset((type(None), bool, int, float, complex, str, bytes))
__vis_plain_boxes__ = frozenset((dict, list, tuple, set, frozenset))


def __vis_plain__(v, seen=None):
    # Does the literal of `v` restore the SAME value? Only for exact builtin types:
    # a subclass reprs as its base, so a small `__VisDict__`, `__VisResultList__`
    # or `__VisResultStr__` came back plain and lost its `.field` reads. A mutable
    # container met twice is shared, which a literal cannot say: a list that holds
    # itself reprs as `[[...]]`, and that reads back as `[[Ellipsis]]`.
    t = type(v)
    if t in __vis_plain_leaves__:
        return True
    if t not in __vis_plain_boxes__:
        return False
    if seen is None:
        seen = set()
    if t is dict or t is list or t is set:
        key = __vis_builtins__.id(v)
        if key in seen:
            return False
        seen.add(key)
    if t is dict:
        return all(
            __vis_plain__(k, seen) and __vis_plain__(x, seen) for k, x in v.items()
        )
    return all(__vis_plain__(x, seen) for x in v)


def __vis_block_order__(filename, code):
    # Definition order: block number, then line. A decorator that is itself a
    # session helper has to be defined before the helper it decorates.
    try:
        return (int(filename[6:-1]), int(getattr(code, "co_firstlineno", 0)))
    except Exception:
        return (0, 0)


# A session VARIABLE survives a restart as a pickle inside the snapshot. One
# value may take `__vis_value_limit__` bytes and all of them together
# `__vis_values_budget__`; a value past either is reported as NOT SAVED with its
# reason, never cut short. The values bound last fill the budget first. The
# snapshot is the session's own file, written by the host beside it, and it
# already holds source the restore executes: a pickle in it adds no new trust
# boundary.
__vis_value_limit__ = 1 << 20
__vis_values_budget__ = 4 << 20

# A saved value of this many pickle bytes or more counts as large when it goes.
__vis_heavy_bytes__ = 256 << 10


class __vis_ValueTooLarge__(Exception):
    pass


class __vis_CappedSink__:
    # The pickle's output stream, refusing to grow past `limit` bytes. Protocol 5
    # flushes frame by frame and hands a large buffer over in ONE write, so a
    # value far too large to save costs about one limit's worth of work.
    def __init__(self, limit):
        self.limit = limit
        self.size = 0
        self.parts = []

    def write(self, data):
        size = memoryview(data).nbytes
        self.size += size
        if self.size > self.limit:
            raise __vis_ValueTooLarge__()
        self.parts.append(bytes(data))
        return size


def __vis_rough_size__(value, limit):
    # A LOWER bound from builtin sizes. Count each level before expanding it.
    # A wide container can exceed the budget without reading its children.
    # A `str` counts its length, which its literal and its UTF-8 pickle reach at
    # least. `sys.getsizeof` doubles a text that has one wide character, and grows
    # once pickling caches a UTF-8 copy, so a saved value could stop fitting.
    import sys

    total = 0
    pending = [value]
    seen = set()
    steps = 0
    while pending:
        containers = []
        for v in pending:
            if steps >= 100000:
                return total
            steps += 1
            key = __vis_builtins__.id(v)
            if key in seen:
                continue
            seen.add(key)
            t = type(v)
            if t is str:
                total += len(v)
            else:
                try:
                    total += sys.getsizeof(v)
                except Exception:
                    pass
            if total > limit:
                return total
            if t in (dict, list, tuple, set, frozenset):
                containers.append(v)
        pending = []
        for v in containers:
            if type(v) is dict:
                pending.extend(v.keys())
                pending.extend(v.values())
            else:
                pending.extend(v)
    return total


def __vis_frozen__(v):
    # Is `v` a deeply immutable exact builtin? The same object then always gives
    # the same literal and the same pickle, so the snapshot can reuse both.
    t = type(v)
    if t in __vis_plain_leaves__:
        return True
    if t is tuple or t is frozenset:
        return all(__vis_frozen__(x) for x in v)
    return False


class __vis_NotPlain__(Exception):
    pass


def __vis_plain_pickle__(value, limit):
    # The pickle of a value made only of builtins, written by the C pickler alone.
    # It calls `reducer_override` only for an object outside its own fast paths,
    # so a session object or an `re.Match` raises `__vis_NotPlain__`, and the
    # caller uses `__vis_pickle_value__`. Without hooks, nothing runs in Python for
    # each element, and the bytes are the same as with them.
    import pickle

    class Pickler(pickle.Pickler):
        def reducer_override(self, obj):
            if type(obj) in __vis_plain_leaves__:
                return NotImplemented
            raise __vis_NotPlain__()

    sink = __vis_CappedSink__(limit)
    Pickler(sink, protocol=5).dump(value)
    return b"".join(sink.parts)


def __vis_match_reduce__(m):
    # The pickle reduction of a `re.Match`: a bound method of its pattern and the
    # arguments that answer the same match. A Match cannot be built directly, but
    # the same call on the same string is deterministic. `search` from `pos` keeps
    # `pos` too; `match`/`fullmatch` from the start cover a later `finditer` hit.
    pat, s = m.re, m.string
    for method, start in (
        ("search", m.pos),
        ("match", m.pos),
        ("fullmatch", m.pos),
        ("match", m.start()),
        ("fullmatch", m.start()),
    ):
        again = getattr(pat, method)(s, start, m.endpos)
        if again is not None and again.regs == m.regs:
            return (getattr(pat, method), (s, start, m.endpos))
    raise TypeError("cannot pickle 're.Match' object: no call answers the same groups")


def __vis_pickle_value__(value, refs, limit):
    # A session helper, class or import INSIDE a value travels by NAME: the
    # restore re-creates it from source first and the value points at that one.
    # Without this an instance of a session class could never be saved.
    import pickle
    import re

    class Pickler(pickle.Pickler):
        def persistent_id(self, obj):
            if isinstance(obj, HostTask) and not isinstance(obj, _RpcTask):
                return ("host-task", *obj._checkpoint_ref())
            return refs.get(__vis_builtins__.id(obj))

        def reducer_override(self, obj):
            # `re.Match` has no pickle support, so `m = re.search(...)` was lost at
            # every restart. Save the bound call that answers the same groups again:
            # the pattern, the string and the bounds are plain picklable values.
            if type(obj) is not re.Match:
                return NotImplemented
            return __vis_match_reduce__(obj)

    sink = __vis_CappedSink__(limit)
    Pickler(sink, protocol=5).dump(value)
    return b"".join(sink.parts)


def __vis_unpickle_value__(blob):
    import io
    import pickle

    g = globals()

    class Unpickler(pickle.Unpickler):
        def persistent_load(self, pid):
            if isinstance(pid, tuple) and len(pid) == 4 and pid[0] == "host-task":
                return __vis_restore_host_task__(*pid[1:])
            if not isinstance(pid, str) or pid not in g:
                raise pickle.UnpicklingError(
                    "needs " + repr(pid) + ", which is not defined"
                )
            return g[pid]

    return Unpickler(io.BytesIO(blob)).load()


def __vis_note_dotted_imports__(tree):
    # `import a.b.c` binds only `a`. The snapshot wrote `import a` back, so a
    # fresh process did not load `a.b.c`, and `a.b.c.f()` failed there with an
    # AttributeError. Keep each dotted path that a block or a restore imports;
    # `__vis_snapshot__` writes it back with its root. The set is created on
    # first use, so a runtime reinstall between blocks does not reset it.
    g = globals()
    paths = g.get("__vis_dotted_imports__")
    if not isinstance(paths, set):
        paths = g["__vis_dotted_imports__"] = set()
    for node in __vis_ast__.walk(tree):
        if isinstance(node, __vis_ast__.Import):
            for al in node.names:
                if al.asname is None and "." in al.name:
                    paths.add(al.name)


# The host uses this ceiling for the UTF-8 snapshot, before storage or replay.
__vis_snapshot_max_bytes__ = 8 * 1024 * 1024


def __vis_snapshot__(max_bytes=__vis_snapshot_max_bytes__, exclude=()):
    # Source text that RE-CREATES this session's helpers, imports and variables
    # in a FRESH process, and for every session name it considered `(kind,
    # status)`: kind is import/function/class/variable, status is "saved" or why
    # it is not. `defs()` reads the same answer, so the listing never claims more
    # than the file holds.
    #
    # The sandbox dies with its process — an idle timeout, a settings change, a
    # gateway restart — while the TRANSCRIPT still shows every helper and every
    # variable the session built; the next call was a NameError. The host writes
    # this snapshot beside the session after each block and feeds it back
    # through `__vis_restore_defs__`.
    #
    # Only names the SESSION created are considered: `__vis_boot_names__` is the
    # global namespace as the host handed it over, so auto-imported shims and
    # bound tools are never re-emitted. Every source chunk is validated on its
    # own and every value pickled on its own, so a name that cannot be re-created
    # costs ONLY itself — and is named in the file, so the restore can say so.
    import base64
    import inspect
    import keyword
    import sys
    import weakref

    g = globals()
    prot = set(g.get("__vis_protected_names__") or []).union(exclude)
    boot = set(g.get("__vis_boot_names__") or [])
    module_type = type(inspect)
    function_type = type(__vis_snapshot__)
    module_name = g.get("__name__")
    imports = []
    consts = []
    classes = []
    funcs = []
    aliases = []
    seen = {}
    bound_names = set()
    refs = {}
    pending = []
    entries = {}
    dotted = {}
    # Work kept from the last snapshot, by name: most names are unchanged after a
    # block, and their source, literal or pickle came out the same again. Each
    # entry holds the object it was made from and is reused only for that object.
    memo = g.get("__vis_snapshot_memo__")
    if not isinstance(memo, dict) or memo.get("format") != 3:
        memo = g["__vis_snapshot_memo__"] = {
            "format": 3,
            "functions": {},
            "blocks": {},
            "consts": {},
            "literals": {},
            "values": {},
            # name -> (weak reference or id of its value, snapshot that first saw it)
            "bound": {},
            "count": 0,
        }
    fmemo = memo["functions"]
    kmemo = memo["consts"]
    lmemo = memo["literals"]
    vmemo = memo["values"]
    noted = g.get("__vis_dotted_imports__")
    for path in sorted(noted) if isinstance(noted, set) else ():
        dotted.setdefault(path.partition(".")[0], []).append(path)
    names = sorted((n, v) for n, v in g.items() if type(n) is str)

    def size(text):
        return len(text) if text.isascii() else len(text.encode("utf-8"))

    # Set aside a bounded row for every name. A large definition must not use
    # the space needed for a later name's omission record.
    row_overhead = 160
    space = (
        max_bytes
        - 256
        - sum(
            size(repr(n)) + row_overhead
            for n, _ in names
            if not n.startswith("__") and n not in prot and n not in boot
        )
    )
    size_reason = "does not fit: reached the snapshot size limit"
    forms = 0

    def identifier(text):
        return text.isidentifier() and not keyword.iskeyword(text)

    def module_name_ok(text):
        return isinstance(text, str) and all(identifier(p) for p in text.split("."))

    def fits(text, extra=0, count=1):
        nonlocal space, forms
        needed = size(text) + extra + 1
        if needed > space or forms + count > 10000:
            return False
        space -= needed
        forms += count
        return True

    for n, v in names:
        if n.startswith("__") or n in prot or n in boot:
            # A runtime class or function INSIDE a value travels by NAME too. Pickle
            # would name this session's module, and a restored sandbox runs under
            # another name, so the value could never load (Blockether/vis#317).
            try:
                if isinstance(v, (type, function_type)) and v.__module__ == module_name:
                    refs.setdefault(__vis_builtins__.id(v), n)
            except Exception:
                pass
            continue
        # One name's failure — a metaclass hook that raises, a `__module__` that
        # is not a string — costs that name alone, named with its reason.
        try:
            if not identifier(n):
                entries[n] = ("variable", "is not a Python identifier")
                continue
            if isinstance(v, module_type):
                mod = getattr(v, "__name__", "")
                if not module_name_ok(mod) or sys.modules.get(mod) is not v:
                    entries[n] = ("import", "module cannot be imported")
                    continue
                source = "import " + mod + ("" if mod == n else " as " + n)
                if not fits(source):
                    entries[n] = ("import", size_reason)
                    continue
                imports.append(source)
                # `import a.b.c` bound `a`: load `a.b.c` again with it.
                if mod == n:
                    for path in dotted.get(n, ()):
                        source = "import " + path
                        if isinstance(sys.modules.get(path), module_type) and fits(
                            source
                        ):
                            imports.append(source)
                refs.setdefault(__vis_builtins__.id(v), n)
                entries[n] = ("import", "saved")
                continue
            code = __vis_def_code__(v)
            f = getattr(code, "co_filename", "") if code is not None else ""
            if isinstance(f, str) and f.startswith("<prog:"):
                key = __vis_builtins__.id(code)
                if key in seen:
                    # Two names, ONE function: emit the source once. A name the chunk
                    # already binds needs no alias line at all.
                    if n not in bound_names:
                        alias = n + " = " + seen[key] + "\n"
                        if not fits(alias):
                            entries[n] = ("function", size_reason)
                            continue
                        aliases.append(alias)
                    refs.setdefault(__vis_builtins__.id(v), n)
                    entries[n] = ("function", "saved")
                    continue
                known = fmemo.get(n)
                if known is not None and known[0] is v and known[1] is code:
                    chunk, order = known[2], known[3]
                else:
                    try:
                        raw = inspect.getsource(v)
                    except Exception:
                        raw = None
                    chunk = __vis_chunk__(raw, n) if raw else None
                    order = __vis_block_order__(f, code)
                    fmemo[n] = (v, code, chunk, order)
                if chunk:
                    extra = size("del " + chunk[1] + "\n") if chunk[1] not in g else 0
                    if not fits(chunk[0], extra, 1 + (chunk[1] != n) + bool(extra)):
                        entries[n] = ("function", size_reason)
                        continue
                    seen[key] = n
                    bound_names.add(chunk[1])
                    funcs.append((order, chunk[0]))
                    refs.setdefault(__vis_builtins__.id(v), n)
                    entries[n] = ("function", "saved")
                else:
                    entries[n] = ("function", "its source cannot be read back")
                continue
            if isinstance(v, type):
                body = __vis_class_source__(v, memo["blocks"])
                chunk = __vis_chunk__(body, n) if body else None
                if chunk:
                    extra = size("del " + chunk[1] + "\n") if chunk[1] not in g else 0
                    if not fits(chunk[0], extra, 1 + (chunk[1] != n) + bool(extra)):
                        entries[n] = ("class", size_reason)
                        continue
                    classes.append(chunk[0])
                    bound_names.add(chunk[1])
                    refs.setdefault(__vis_builtins__.id(v), n)
                    entries[n] = ("class", "saved")
                    continue
            if callable(v):
                # A callable this session IMPORTED from a real module — `from pathlib
                # import Path`. The helper that calls it needs the NAME at call time.
                mod = getattr(v, "__module__", "") or ""
                qual = getattr(v, "__qualname__", "") or ""
                owner = sys.modules.get(mod)
                if (
                    owner is not None
                    and identifier(qual)
                    and module_name_ok(mod)
                    and getattr(owner, "__file__", None)
                    and getattr(owner, qual, None) is v
                ):
                    source = (
                        "from "
                        + mod
                        + " import "
                        + qual
                        + ("" if qual == n else " as " + n)
                    )
                    if not fits(source):
                        entries[n] = ("import", size_reason)
                        continue
                    imports.append(source)
                    refs.setdefault(__vis_builtins__.id(v), n)
                    entries[n] = ("import", "saved")
                    continue
            # A small plain constant stays readable source — `root` as a string is the
            # usual closed-over path, and a small dict the usual config a helper takes
            # as a DEFAULT ARGUMENT (`def run(p, cfg=CFG)`), which resolves at def
            # time. SIZE FIRST: `repr` of a multi-megabyte blob costs more than the
            # whole snapshot. Only a repr that reads back as a LITERAL of the same
            # value (`__vis_plain__`) is kept; every other value is pickled below.
            known = kmemo.get(n)
            if known is not None and known[0] is v:
                if known[1] is not None:
                    if fits(known[1]):
                        consts.append(known[1])
                        entries[n] = ("variable", "saved")
                    else:
                        entries[n] = ("variable", size_reason)
                    continue
                pending.append((n, v))
                continue
            if (
                v is None
                or isinstance(v, (int, float, bool))
                or (isinstance(v, str) and len(v) <= 500)
                or (
                    isinstance(v, (dict, list, tuple, set, frozenset))
                    and len(v) <= 100
                    and __vis_rough_size__(v, 16384) <= 16384
                )
            ):
                rep = repr(v)
                ok = False
                if len(rep) <= 500:
                    known = lmemo.get(n)
                    if known is not None and known[0] == rep:
                        ok = known[1]
                    else:
                        ok = __vis_literal_ok__(rep)
                        lmemo[n] = (rep, ok)
                if ok and __vis_plain__(v):
                    source = n + " = " + rep
                    if fits(source):
                        consts.append(source)
                        entries[n] = ("variable", "saved")
                    else:
                        entries[n] = ("variable", size_reason)
                    if __vis_frozen__(v):
                        kmemo[n] = (v, source)
                    continue
            if __vis_frozen__(v):
                kmemo[n] = (v, None)
            pending.append((n, v))
        except (Exception, SystemExit) as exc:
            entries[n] = (
                "variable",
                "cannot be saved ("
                + __vis_def_gist__(__vis_failure_text__(exc), 120)
                + ")",
            )
    # The budget keeps the values bound LAST: the next block most likely reads a
    # result the session just made. Session 19081dce lost its newest results to
    # older values whose names sort first. `bound` keeps, for each name, the
    # snapshot that first saw its value. It holds a weak reference, or the id of a
    # value without one, so it never keeps a value alive. A reused id can only
    # cost a value its place in this order.
    count = memo["count"] = memo["count"] + 1
    old = memo["bound"]
    bound = memo["bound"] = {}
    for n, v in pending:
        held = __vis_builtins__.id(v)
        try:
            if type(v).__weakrefoffset__:
                held = weakref.ref(v)
        except Exception:
            pass
        known = old.get(n)
        if known is not None and (
            known[0]() is v if type(known[0]) is weakref.ref else known[0] == held
        ):
            bound[n] = known
        else:
            bound[n] = (held, count)
    # A stable sort: the values of one snapshot keep their name order.
    pending.sort(key=lambda item: -bound[item[0]][1])
    values = {}
    # Names whose value is large or of unknown size; see `__vis_defs_snapshot__`.
    heavy = set()
    memo["heavy"] = heavy
    budget = __vis_values_budget__
    for n, v in pending:
        kind = "class" if isinstance(v, type) else "variable"
        what = __vis_def_type__(v)
        overhead = size(repr(n)) + 6  # colon, quotes and separator
        text_limit = max(0, (space - overhead) // 4 * 3)
        limit = min(__vis_value_limit__, budget, text_limit)
        try:
            known = vmemo.get(n)
            if known is None or known[0] is not v:
                known = None
            if known is not None and known[3]:
                # The same deeply immutable object always pickles the same.
                blob = known[1]
            elif type(v) in (str, bytes) and len(v) > limit:
                raise __vis_ValueTooLarge__()
            else:
                try:
                    blob = __vis_plain_pickle__(v, limit)
                except __vis_NotPlain__:
                    blob = __vis_pickle_value__(v, refs, limit)
            if len(blob) > limit:
                raise __vis_ValueTooLarge__()
            frozen = known[3] if known is not None else __vis_frozen__(v)
        except __vis_ValueTooLarge__:
            entries[n] = (
                kind,
                what + " is over the 1 MiB limit for one saved value"
                if limit == __vis_value_limit__
                else size_reason
                if limit == text_limit
                else what + " does not fit: saved values reached their 4 MiB budget",
            )
            heavy.add(n)
            continue
        except (Exception, SystemExit) as exc:
            entries[n] = (
                kind,
                what
                + " cannot be pickled ("
                + __vis_def_gist__(__vis_failure_text__(exc), 120)
                + ")",
            )
            heavy.add(n)
            continue
        budget -= len(blob)
        space -= 4 * ((len(blob) + 2) // 3) + overhead
        # A changed list or dict is pickled again, but the same bytes keep their text.
        if known is not None and known[1] == blob:
            values[n] = known[2]
        else:
            values[n] = base64.b64encode(blob).decode("ascii")
        entries[n] = (kind, "saved")
        vmemo[n] = (v, blob, values[n], frozen)
        if len(blob) >= __vis_heavy_bytes__:
            heavy.add(n)
    # Drop the entries of names that are gone or bound to another object, so the
    # memo never keeps a deleted value alive.
    for table in (fmemo, kmemo, vmemo):
        for n in [n for n, known in table.items() if g.get(n, table) is not known[0]]:
            del table[n]
    for n in [n for n in lmemo if n not in g]:
        del lmemo[n]
    live = set(g.get("__vis_block_names__") or ())
    for b in [b for b in memo["blocks"] if b not in live]:
        del memo["blocks"][b]
    # The values come in budget order, newest first, so the host spills the newest
    # large values first too.
    unsaved = {
        n: status if size(repr(status)) <= row_overhead - 4 else "could not be saved"
        for n, (_kind, status) in entries.items()
        if status != "saved"
    }
    # With enough names, even their omission rows do not fit. Keep as many
    # names as possible, and say how many more rows the cap left out.
    if space < 0 and not (imports or consts or classes or funcs or aliases or values):
        room = max_bytes - 384
        kept = {}
        for n, status in unsaved.items():
            needed = size(repr(n)) + size(repr(status)) + 4
            if needed <= room:
                kept[n] = status
                room -= needed
        if len(kept) != len(unsaved):
            kept["<snapshot>"] = f"{len(unsaved) - len(kept)} more names did not fit"
        unsaved = kept
    if not (imports or consts or classes or funcs or aliases or values or unsaved):
        return ("", entries)
    parts = [
        "# Session helpers and variables, re-created automatically in a fresh sandbox.\n"
    ]
    if imports:
        parts.append("\n".join(sorted(set(imports))) + "\n")
    if consts:
        parts.append("\n".join(consts) + "\n")
    parts.extend(classes)
    parts.extend(chunk for _key, chunk in sorted(funcs, key=lambda t: t[0]))
    parts.extend(aliases)
    # A closure is stored under a name its own source never binds (`twice =
    # outer()` reads back as `def inner`), so the chunk had to define that name to
    # rebind it. Drop it again unless the session has one too: a restored sandbox
    # should list the helpers the session HAS, not the private names inside them.
    strays = sorted(b for b in bound_names if b and b not in g)
    if strays:
        parts.append("\n".join("del " + s for s in strays) + "\n")
    if values or unsaved:
        # LAST, and read back with `literal_eval`, never executed.
        parts.append(
            "# Saved variables (base64 pickles) and the names that could not be saved.\n"
            + "__vis_values__ = "
            # `repr(values)`, without its scan of each character: base64 text has
            # no quote or backslash, so its repr is the text in single quotes.
            + "{"
            # Name order, not budget order: the other values keep their place in
            # the text, so the host's delta sends only what changed.
            + ", ".join([repr(n) + ": '" + b + "'" for n, b in sorted(values.items())])
            + "}"
            + "\n__vis_unsaved__ = "
            + repr(unsaved)
            + "\n"
        )
    return ("\n".join(parts), entries)


def __vis_defs_snapshot__(max_bytes=__vis_snapshot_max_bytes__):
    # The snapshot text the host writes after every block ("" = nothing to keep,
    # so the host drops a stale file). A name that disappeared since the last
    # snapshot was `del`eted: CPython frees it at once unless a reference cycle
    # holds it, so collect those too. A full collection walks the whole heap and
    # costs tens of milliseconds in a large session, so it runs only when a gone
    # value can still be alive: its weak reference still answers, or it has none
    # and was large or of unknown size.
    import gc
    import weakref

    text, entries = __vis_snapshot__(max_bytes)
    g = globals()
    memo = g.get("__vis_snapshot_memo__")
    heavy = memo.get("heavy") or () if isinstance(memo, dict) else ()
    watch = {}
    for n in entries:
        v = g.get(n)
        if type(v).__weakrefoffset__:
            try:
                watch[n] = weakref.ref(v)
                continue
            except TypeError:
                pass
        watch[n] = n in heavy
    last = g.get("__vis_snapshot_watch__")
    g["__vis_snapshot_watch__"] = watch
    if isinstance(last, dict):
        for n, held in last.items():
            if n not in entries and (held is True or (held and held() is not None)):
                gc.collect()
                break
    return text


def __vis_split_snapshot__(src):
    # (saved values, unsaved reasons, source part) of a snapshot. The two metadata
    # assignments close the file; they are read with `literal_eval`, never run,
    # and only the text above them becomes the restored block — megabytes of
    # base64 have no place in `defs("name")` or a traceback.
    values = {}
    unsaved = {}
    try:
        tree = __vis_ast__.parse(src)
    except Exception:
        return (values, unsaved, src)
    cut = None
    for stmt in tree.body:
        if (
            isinstance(stmt, __vis_ast__.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], __vis_ast__.Name)
            and stmt.targets[0].id in ("__vis_values__", "__vis_unsaved__")
        ):
            if cut is None:
                cut = stmt.lineno
            try:
                data = __vis_ast__.literal_eval(stmt.value)
            except Exception:
                data = None
            if isinstance(data, dict):
                into = values if stmt.targets[0].id == "__vis_values__" else unsaved
                into.update(
                    (k, v)
                    for k, v in data.items()
                    if isinstance(k, str) and isinstance(v, str)
                )
    if cut is None:
        return (values, unsaved, src)
    return (values, unsaved, "\n".join(src.split("\n", cut - 1)[: cut - 1]) + "\n")


def __vis_restore_defs__(src, raw_values=None):
    # Re-create a previous process's helpers, imports and variables. Registering
    # the source FIRST gives the helpers a real `<prog:N>` entry, so
    # `defs("name")` and `inspect.getsource` read a restored helper back exactly
    # like one defined in this process. Answers how many helpers are live; what
    # came back and what did not is left in `__vis_restore_report__`, which the
    # host turns into the restart notice the next block prints.
    import base64
    import inspect

    g = globals()
    before = set(g)
    values, unsaved, head = __vis_split_snapshot__(src)
    if raw_values is not None:
        values = raw_values
    name = __vis_register_source__(head)
    g["__vis_restored_block__"] = name
    # A name that is a BOUND TOOL *now* is never restored, whatever it was when the
    # snapshot was written. `def patch(...)` was an ordinary session helper before
    # the tool existed; exec'ing that file into a process that HAS the tool wrote
    # straight over it, for the whole process, and the count below never noticed
    # because it skips protected names. Statements are dropped by the names they
    # BIND, so an alias line or a constant goes the same way, and the next snapshot
    # no longer carries them — the file heals itself.
    prot = set(g.get("__vis_protected_names__") or [])
    try:
        # The SAME rewrite a locally-defined helper gets (`__vis_normalize_module__`):
        # a restored helper is the one the session wrote, not a raw re-exec of its text.
        tree = __vis_ast__.parse(head)
        __vis_note_dotted_imports__(tree)
        body = __vis_normalize_module__(tree, __vis_future_flags__(tree)).body
    except Exception:
        # A source part that will not PARSE cannot be replayed at all — never let
        # that escape as a failure of the whole restore.
        body = []
    dropped = [n for n in values if n in prot]
    kept = []
    for stmt in body:
        clash = [n for n in __vis_assigned_names__([stmt]) if n in prot]
        if clash:
            dropped.extend(clash)
        else:
            kept.append(stmt)
    g["__vis_restore_dropped__"] = sorted(set(dropped))
    blobs = {n: b for n, b in values.items() if n not in prot}
    errors = {}

    def run(stmts):
        exec(compile(__vis_ast__.Module(body=stmts, type_ignores=[]), name, "exec"), g)

    def load_values():
        loaded = False
        for n in sorted(blobs):
            try:
                raw = blobs[n] if raw_values is not None else base64.b64decode(blobs[n])
                g[n] = __vis_unpickle_value__(raw)
            except Exception as exc:
                errors[n] = __vis_failure_text__(exc)
                continue
            del blobs[n]
            loaded = True
        return loaded

    # Values first: a helper's DEFAULT argument resolves at def time. A value
    # that holds a session class or helper waits for the definitions below.
    load_values()
    pending = []
    try:
        run(kept)
    except Exception:
        pending = list(kept)
    # One bad statement must not cost the whole toolbox — a shim this build no
    # longer ships, a helper whose default argument no longer resolves. Replay
    # statement by statement, and values with them, until nothing more loads;
    # each statement keeps its own line numbers, so its source reads back.
    while pending or blobs:
        progress = False
        for stmt in list(pending):
            try:
                run([stmt])
            except Exception as exc:
                for n in __vis_assigned_names__([stmt]):
                    errors[n] = __vis_failure_text__(exc)
                continue
            pending.remove(stmt)
            progress = True
        if load_values():
            progress = True
        if not progress:
            break
    deleted = {
        t.id
        for stmt in kept
        if isinstance(stmt, __vis_ast__.Delete)
        for t in stmt.targets
        if isinstance(t, __vis_ast__.Name)
    }
    lost = {}
    for n, why in sorted(unsaved.items()):
        if n not in g and n not in prot:
            lost[n] = "not saved before the restart: " + why
    for n in sorted(blobs):
        lost[n] = "could not be restored: " + errors.get(n, "unknown error")
    for stmt in pending:
        for n in __vis_assigned_names__([stmt]):
            if n not in g and n not in prot and n not in deleted:
                lost[n] = "could not be re-created: " + errors.get(n, "unknown error")
    module_type = type(inspect)
    class_names = {s.name for s in kept if isinstance(s, __vis_ast__.ClassDef)}
    import_names = set(
        __vis_assigned_names__(
            [
                s
                for s in kept
                if isinstance(s, (__vis_ast__.Import, __vis_ast__.ImportFrom))
            ]
        )
    )
    report = {
        "functions": [],
        "classes": [],
        "variables": [],
        "imports": [],
        "lost": lost,
        "dropped": g["__vis_restore_dropped__"],
    }
    for n in sorted(set(g) - before):
        if n.startswith("__"):
            continue
        v = g[n]
        code = __vis_def_code__(v)
        f = getattr(code, "co_filename", "") if code is not None else ""
        if isinstance(v, module_type) or n in import_names:
            report["imports"].append(n)
        elif isinstance(f, str) and f.startswith("<prog:"):
            report["functions"].append(n)
        elif n in class_names:
            report["classes"].append(n)
        else:
            report["variables"].append(n)
    g["__vis_restore_report__"] = report
    return len(__vis_user_defs__())


def __vis_compile_block__(src, __vis_file__, tree, *, record_imports=False):
    g = globals()
    __vis_flags__ = __vis_future_flags__(tree)
    __vis_check_module_scope__(tree, src)
    __vis_check_tool_shadow__(tree, src)
    if record_imports:
        __vis_note_dotted_imports__(tree)
    tree = __vis_normalize_module__(tree, __vis_flags__)
    assigned = __vis_assigned_names__(tree.body)
    # SHADOWING a bound tool / sandbox name is ALLOWED — but only for THIS block.
    # A protected name assigned here is LEFT OUT of the `global` list, so it
    # becomes a plain `__vis_main__` local (exactly like a `for`/`with` target):
    # `search = re.search(...)` reads naturally inside the block and the
    # persistent callable is still there for the next one. Each shadowed name is
    # pre-seeded from globals, so a READ that precedes the shadowing assignment
    # still sees the tool instead of raising UnboundLocalError. A top-level `def`
    # of a tool name is the one exception and never reaches here — a helper that
    # cannot outlive its own block is refused above, by name.
    __vis_prot__ = set(g.get("__vis_protected_names__") or [])
    __vis_shadow__ = [n for n in assigned if n in __vis_prot__ and n in g]
    assigned = [n for n in assigned if n not in __vis_shadow__]
    # Only the package runner has a JSON value channel. Other callers still
    # discard the value of the last expression and get the text from print.
    body = list(tree.body)
    if g.get("__vis_package_sdk__") is not None and body:
        tail = body[-1]
        if isinstance(tail, __vis_ast__.Expr):
            body[-1] = __vis_ast__.copy_location(__vis_ast__.Return(tail.value), tail)
    seed = [
        __vis_ast__.parse(n + " = globals()[" + repr(n) + "]").body[0]
        for n in __vis_shadow__
    ]
    inner = ([__vis_ast__.Global(names=assigned)] if assigned else []) + seed + body
    fn = __vis_ast__.AsyncFunctionDef(
        name="__vis_main__",
        args=__vis_ast__.arguments(
            posonlyargs=[],
            args=[],
            vararg=None,
            kwonlyargs=[],
            kw_defaults=[],
            kwarg=None,
            defaults=[],
        ),
        body=inner,
        decorator_list=[],
        returns=None,
        type_params=[],
    )
    mod = __vis_ast__.Module(body=[fn], type_ignores=[])
    __vis_ast__.fix_missing_locations(mod)
    try:
        __vis_code__ = compile(mod, __vis_file__, "exec", __vis_flags__)
    except SyntaxError as __vis_se__:
        # A compile error on the SYNTHESIZED module has no source text, and the
        # host cannot render such a guest exception at all (it dies with a bare
        # UnsupportedOperationException). Re-raise the same message from THIS
        # source so the boundary reports a normal Python error.
        # Keep the ORIGINAL position: the synthesized module keeps every user node's
        # lineno, so `__vis_se__.lineno` is the user's line — dropping it made the
        # boundary report this preamble's line instead.
        __vis_msg__ = getattr(__vis_se__, "msg", None) or str(__vis_se__)
        __vis_ln__ = getattr(__vis_se__, "lineno", None)
        __vis_txt__ = getattr(__vis_se__, "text", None)
        if __vis_txt__ is None and isinstance(__vis_ln__, int) and __vis_ln__ >= 1:
            __vis_lines__ = src.splitlines()
            if __vis_ln__ <= len(__vis_lines__):
                __vis_txt__ = __vis_lines__[__vis_ln__ - 1]
        raise SyntaxError(
            __vis_msg__,
            (
                __vis_file__,
                __vis_ln__,
                getattr(__vis_se__, "offset", None),
                __vis_txt__,
            ),
        ) from None
    return __vis_code__, assigned, __vis_prot__


def __vis_unawaited_note__(pending):
    for call in pending.values():
        if call is not None:
            name, line = call
            location = "" if line is None else f" at line {line}"
            return f"{name}(...){location} was not awaited; write await {name}(...)"
    return None


def __vis_drop_unawaited_globals__(namespace, pending):
    b = __vis_builtins__
    missed = {b.id(task) for task, location in pending.items() if location is not None}
    if not missed:
        return

    def contains_request(value):
        seen = b.set()
        stack = [value]
        while stack:
            item = stack.pop()
            ident = b.id(item)
            if ident in missed:
                return True
            if ident in seen:
                continue
            seen.add(ident)
            kind = b.type(item)
            if kind is __vis_After__:
                stack.append(item.request)
            elif kind in (b.list, b.tuple, b.set, b.frozenset):
                stack.extend(item)
            elif kind is b.dict:
                stack.extend(item)
                stack.extend(item.values())
        return False

    for name, value in b.tuple(namespace.items()):
        if b.isinstance(name, b.str) and not name.startswith("__") and contains_request(value):
            del namespace[name]


def __vis_run_async__(src):
    g = globals()
    __vis_pin_runtime__(g)
    g["__vis_err_pos__"] = (
        None  # deepest <prog> failing position, computed by __vis_err_pos_now__
    )
    g["__vis_err_obj__"] = (
        None  # the raised exception, stashed for that host-driven lookup
    )
    g["__vis_err_data__"] = None  # its host data, kept when the lookup drops it
    __vis_file__ = __vis_register_source__(src)
    __vis_code__, assigned, __vis_prot__ = __vis_compile_block__(
        src, __vis_file__, __vis_ast__.parse(src), record_imports=True
    )
    exec(__vis_code__, g)
    __vis_kept__ = {n: g[n] for n in __vis_prot__ if n in g}
    pending = g["__vis_unawaited_calls__"] = {}
    try:
        async def run_block():
            __vis_install_concurrent_wait__()
            if __vis_task_callbacks__:
                import asyncio as std_asyncio

                for task in tuple(__vis_task_callbacks__.values()):
                    await __vis_awaitable__(task.done())
                await std_asyncio.sleep(0)
            return await g["__vis_main__"]()

        try:
            __vis_package_value__ = __vis_drive__(run_block())
        except Exception as failure:
            if note := __vis_unawaited_note__(pending):
                raise RuntimeError(note) from failure
            raise
        if note := __vis_unawaited_note__(pending):
            raise RuntimeError(note)
    except BaseException as __vis_err__:
        # Keep the original failure, and the block it failed in, for the host's
        # separate position lookup.
        __vis_stop__ = __vis_block_stop__(__vis_err__, __vis_file__)
        g["__vis_err_obj__"] = __vis_stop__ or __vis_err__
        g["__vis_err_block__"] = __vis_file__
        if __vis_stop__ is not None:
            raise __vis_stop__ from None
        raise
    finally:
        g.pop("__vis_unawaited_calls__", None)
        __vis_drop_unawaited_globals__(g, pending)
        for task in tuple(pending):
            try:
                task._cancel()
            except Exception:
                task._pending = None
        # The block is over: everything it wrote through a handle it still holds
        # is on disk now, success or failure alike.
        __vis_flush_writes__()
        __vis_keep_protected__(g, __vis_kept__)
    return assigned if g.get("__vis_package_sdk__") is None else __vis_package_value__


def __vis_keep_protected__(g, kept):
    # Put back each protected name that the block replaced or deleted. A write
    # by string (`globals()['echo'] = 1`) or a helper's `global echo` changed the
    # tool for every later block; the block itself saw its own value.
    for n, v in kept.items():
        if g.get(n, __vis_unset__) is not v:
            g[n] = v


def __vis_defer_tools__():
    g = globals()
    for __vis_n__ in list(__vis_defer_names__):
        if __vis_n__ in g and callable(g[__vis_n__]):
            g[__vis_n__] = __vis_deferred__(g[__vis_n__], __vis_n__)


def __vis_direct_kwargs__(realfn, nm="verb"):
    # Direct host verbs preserve keywords just like deferred calls.
    def __vis_verb__(*a, **k):
        return realfn(*a, **k)

    return __vis_publish_tool__(__vis_verb__, nm)


def __vis_kwargs_direct_tools__():
    g = globals()
    for __vis_n__ in list(__vis_direct_names__):
        if __vis_n__ in g and callable(g[__vis_n__]):
            g[__vis_n__] = __vis_direct_kwargs__(g[__vis_n__], __vis_n__)


# ── print delegates to the REAL print: a printed tool-result proxy is pyified into
# a __VisResult__ so it prints as a clean real dict, and a deferred call handed to
# print WITHOUT `await` is settled first. Nothing is captured on the side — the
# block's stdout IS its one result.
# The REAL print, captured ONCE. A reinstall re-runs this line with the module
# global `print` ALREADY bound to `__vis_print__`, so a fresh capture would make
# the wrapper call itself forever (`RecursionError` on the first `print` of the
# next block). Same rule as `__vis_real_open__`: re-adopt the first value.
__vis_real_print__ = __vis_survivor__(
    "__vis_real_print__", lambda: __vis_builtins__.print
)


def __vis_print__(*__vis_a__, **__vis_kw__):
    # Auto-SETTLE a deferred call/gather handed to print WITHOUT `await` (e.g.
    # `print(rg(...))`): run it and show the real result instead of the loud
    # '<unawaited async tool call …>' repr. Only OUR OWN deferred thunks are
    # settled (never a stray generator/coroutine the model meant to print); every
    # other arg pyifies exactly as before.
    __vis_a__ = tuple(
        __vis_settle__(__a__)
        if not globals().get("__vis_package_tools__") and isinstance(__a__, (__vis_Call__, __vis_Gather__))
        else __vis_pyify__(__a__)
        for __a__ in __vis_a__
    )
    return __vis_real_print__(*__vis_a__, **__vis_kw__)


print = __vis_print__
