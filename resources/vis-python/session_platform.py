"""Session descriptors, session-context checks and the network-off asyncio wakeup."""

import io
import os
import re
import sys

from session_policy import Policy

MODES = {"read-only": "read", "read-write": "write"}
DOMAINS = frozenset(
    {
        "session",
        "scope",
        "agent",
        "environment",
        "project",
        "filesystem",
        "access",
        "budget",
        "shells",
        "apps",
        "council",
        "goal",
        "extensions",
        "symbols",
        "cwd",
        "omitted_images",
    }
)
SOURCES = frozenset({"built-in", "declared", "project", "session"})
SESSION_FIELDS = frozenset({"id", "root", "runtime"})
SCOPE_FIELDS = frozenset({"turn", "iter", "form"})
ROOT_FIELDS = frozenset({"path", "description", "source"})
ACCESS_FIELDS = frozenset(
    {"jailed", "changes_require", "deny", "network", "filesystem"}
)
ENVIRONMENT_FIELDS = frozenset({"os", "shell", "clock"})
PROJECT_FIELDS = frozenset({"kind", "language", "vc"})
GOAL_FIELDS = frozenset({"status", "objective"})
BUDGET_FIELDS = frozenset({"input", "limit", "compress_at"})
COUNCIL_FIELDS = frozenset({"group", "pending"})
SHELL_FIELDS = frozenset(
    {
        "command",
        "shell",
        "started_at",
        "uptime_s",
        "idle_s",
        "next_offset",
        "new_bytes",
        "is_tty",
    }
)
SHELL_MORE_FIELDS = frozenset({"count", "items"})
SHELL_ID = re.compile(r"t[0-9]+\Z")
ABSOLUTE = re.compile(r"(?:/|[A-Za-z]:[\\/]|\\\\)")


class WakeupPipe(io.FileIO):
    recv = io.FileIO.read
    send = io.FileIO.write

    def fileno(self):
        return -1 if self.closed else super().fileno()


def _object(value, what):
    """Return one JSON object; refuse null, arrays and scalars."""
    if type(value) is not dict:
        raise ValueError(f"Supply an object for {what}.")
    return value


def _closed(value, fields, what):
    """Refuse a field this runtime does not know, wherever the field sits."""
    unknown = sorted(set(value) - fields)
    if unknown:
        raise ValueError(f"Unknown {what} field: {unknown[0]!r}.")


def _text(value, what, *, allow_blank=False):
    if type(value) is not str or (not allow_blank and not value.strip()):
        raise ValueError(f"Supply a non-empty {what} string.")
    return value


def _int(value, what, *, least=None):
    if type(value) is not int or (least is not None and value < least):
        raise ValueError(f"Supply an integer {what}.")
    return value


def _path(value, what):
    if type(value) is not str or not value.strip() or not ABSOLUTE.match(value):
        raise ValueError(f"Supply an absolute {what} path.")
    return value


def _strings(value, fields, what):
    row = _object(value, what)
    _closed(row, fields, what)
    for key, item in row.items():
        _text(item, f"{what} {key}")


def _counts(value, fields, what):
    row = _object(value, what)
    _closed(row, fields, what)
    for key, item in row.items():
        _int(item, f"{what} {key}")


def _scope(value):
    row = _object(value, "scope")
    _closed(row, SCOPE_FIELDS, "scope")
    for key in ("turn", "iter"):
        if key in row:
            _int(row[key], f"scope {key}")
    if "form" in row:
        _int(row["form"], "scope form", least=1)


def _council(value):
    row = _object(value, "council")
    _closed(row, COUNCIL_FIELDS, "council")
    if "group" in row:
        _text(row["group"], "council group")
    if "pending" in row and type(row["pending"]) is not list:
        raise ValueError("Supply a council pending array.")


def _shells(value):
    rows = _object(value, "shells")
    for key, row in rows.items():
        if key == "_more":
            more = _object(row, "shells _more")
            _closed(more, SHELL_MORE_FIELDS, "shells _more")
            if "count" in more:
                _int(more["count"], "shells count")
            if "items" in more:
                if type(more["items"]) is not list:
                    raise ValueError("Supply a shells items array.")
                for item in more["items"]:
                    item = _object(item, "shells item")
                    _closed(item, {"id"}, "shells item")
                    if "id" in item:
                        _text(item["id"], "shells item ID")
            continue
        if not SHELL_ID.match(key):
            raise ValueError(f"Not a shell task ID: {key!r}.")
        row = _object(row, "shell")
        _closed(row, SHELL_FIELDS, "shell")
        for name in ("command", "shell"):
            if name in row:
                _text(row[name], f"shell {name}", allow_blank=True)
        for name in ("started_at", "uptime_s", "idle_s", "next_offset", "new_bytes"):
            if name in row:
                _int(row[name], f"shell {name}")
        if "is_tty" in row and type(row["is_tty"]) is not bool:
            raise ValueError("Supply a boolean shell is_tty.")


def _roots(context):
    """Return the absolute path of every filesystem ID, one path per ID."""
    roots = {}
    if "filesystem" not in context:
        return roots
    rows = _object(context["filesystem"], "filesystem")
    seen = {}
    for name, row in rows.items():
        _text(name, "filesystem ID")
        row = _object(row, "filesystem root")
        _closed(row, ROOT_FIELDS, "filesystem root")
        if "path" not in row:
            raise ValueError(f"The filesystem root {name!r} needs a path.")
        path = _path(row["path"], f"filesystem root {name!r}")
        if "description" in row:
            _text(row["description"], "filesystem description", allow_blank=True)
        if "source" in row and row["source"] not in SOURCES:
            raise ValueError(f"Unknown filesystem source: {row['source']!r}.")
        shared = os.path.normpath(path)
        if shared in seen:
            raise ValueError(
                f"The filesystem roots {seen[shared]!r} and {name!r} share a path."
            )
        seen[shared] = name
        roots[name] = path
    return roots


def _grants(context, roots):
    """Return the mode of every granted filesystem ID; an entry alone grants nothing."""
    if "access" not in context:
        return {}
    access = _object(context["access"], "access")
    _closed(access, ACCESS_FIELDS, "access")
    if "jailed" in access and type(access["jailed"]) is not bool:
        raise ValueError("Supply a boolean access jailed.")
    if "changes_require" in access and access["changes_require"] != "reload":
        raise ValueError("The access map changes only on reload.")
    if "deny" in access:
        deny = _object(access["deny"], "access deny")
        for name, patterns in deny.items():
            _text(name, "access deny ID")
            if type(patterns) is not list or not all(
                type(pattern) is str for pattern in patterns
            ):
                raise ValueError("Supply a list of denied paths.")
    if "network" in access:
        _object(access["network"], "access network")
    if "filesystem" not in access:
        return {}
    modes = _object(access["filesystem"], "access filesystem")
    for name, mode in modes.items():
        _text(name, "filesystem ID")
        if mode not in MODES:
            raise ValueError(f"Unknown filesystem grant mode: {mode!r}.")
        if name not in roots:
            raise ValueError(f"The access map names no filesystem root {name!r}.")
    return dict(modes)


def _session(context, roots):
    if "session" not in context:
        return
    session = _object(context["session"], "session")
    _closed(session, SESSION_FIELDS, "session")
    if "id" not in session:
        raise ValueError("The session needs an ID.")
    _text(session["id"], "session ID")
    if "runtime" in session:
        _text(session["runtime"], "session runtime")
    if "root" in session:
        if session["root"] != "project":
            raise ValueError("The session root names the project filesystem ID.")
        if "project" not in roots:
            raise ValueError("The session root names no filesystem entry.")


def check(context):
    """Check one whole context and return its filesystem paths and grant modes.

    The checks follow the context schema: closed objects, stable IDs, absolute
    paths, one path per ID and grants that name a root. An entry alone grants
    nothing, so a missing filesystem or access map grants nothing either.
    """
    _object(context, "session context")
    _closed(context, DOMAINS, "session context")
    roots = _roots(context)
    modes = _grants(context, roots)
    _session(context, roots)
    if "scope" in context:
        _scope(context["scope"])
    if "agent" in context:
        _object(context["agent"], "agent")
    if "environment" in context:
        _strings(context["environment"], ENVIRONMENT_FIELDS, "environment")
    if "project" in context:
        _strings(context["project"], PROJECT_FIELDS, "project")
    if "goal" in context:
        _strings(context["goal"], GOAL_FIELDS, "goal")
    if "budget" in context:
        _counts(context["budget"], BUDGET_FIELDS, "budget")
    if "council" in context:
        _council(context["council"])
    if "shells" in context:
        _shells(context["shells"])
    if "apps" in context:
        _object(context["apps"], "apps")
        for row in context["apps"].values():
            _object(row, "app")
    if "extensions" in context:
        _object(context["extensions"], "extensions")
        for row in context["extensions"].values():
            _object(row, "extension")
    if "symbols" in context:
        _object(context["symbols"], "symbols")
    if "omitted_images" in context:
        _object(context["omitted_images"], "omitted_images")
    if "cwd" in context:
        _text(context["cwd"], "cwd", allow_blank=True)
    return roots, modes


class Platform:
    def __init__(self, scratch, root):
        self.scratch = scratch
        self.root = root
        self.policy = Policy(root, scratch, {})
        self.policy.install_home_expansion()
        self.policy.install_thread_cap()
        self.policy.install_scan_budget()
        sys.addaudithook(self.policy.audit)

    def grants(self, context):
        """Grant the roots the access map names, and no others.

        The whole context is checked first, so an unknown field, a dangling
        grant or a relative path refuses the configure and keeps the old
        grants. A root the access map never names stays ungranted.
        """
        roots, modes = check(context)
        grants = {"read": [], "write": []}
        for name, mode in modes.items():
            grants[MODES[mode]].append(roots[name])
        checked = Policy(self.root, self.scratch, grants)
        return checked.read, checked.write
