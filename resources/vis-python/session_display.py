"""The summary a language tool result prints as.

A language tool answers a large mapping: counters, every finding, and the tail
of the runner's own log. Printed, that mapping spends a page of the model's
context on two facts. The four Python tools therefore answer a mapping that
PRINTS as a few lines. The mapping itself is untouched: `print` reads the
summary, while keys, `json.dumps`, comparison and iteration still see every
field, so code must be written against the fields and not against a print.
"""

SEPARATOR = " · "
MAX_LINES = 20
MAX_LINE = 200


class Printed(dict):
    # ONE tool result whose printed form is its summary. It IS the whole mapping,
    # so `r["passed"]`, `json.dumps(r)` and `r == {...}` behave as before; only a
    # print reads differently. A copy or a checkpoint keeps the mapping, and the
    # summary with it, because the value rebuilds from the same two parts.
    __slots__ = ("_text",)

    def __init__(self, mapping, text):
        super().__init__(mapping)
        self._text = text

    def __repr__(self):
        return self._text

    __str__ = __repr__

    def __reduce__(self):
        return Printed, (dict(self), self._text)


def result(tool, value):
    """`value` with a printed summary when `tool` is a language tool."""
    if not isinstance(value, dict) or isinstance(value, Printed):
        return value
    render = RENDERERS.get(tool.rsplit(".", 1)[-1])
    if render is None:
        return value
    text = render(value)
    return value if text is None else Printed(value, text)


def count(value):
    return value if type(value) is int and value >= 0 else None


def text_of(value):
    return value if isinstance(value, str) else ""


def one_line(value):
    # A message may carry the runner's whole traceback. The summary keeps its
    # first line, bounded, because the field still holds all of it.
    lines = text_of(value).strip().splitlines()
    line = lines[0].strip() if lines else ""
    return line if len(line) <= MAX_LINE else line[: MAX_LINE - 1] + "…"


def duration(value):
    milliseconds = count(value)
    if milliseconds is None:
        return ""
    return f"{milliseconds}ms" if milliseconds < 1000 else f"{milliseconds / 1000:.2f}s"


def noun(total, one, many):
    return f"{total} {one if total == 1 else many}"


def site(path, line, column=None):
    # A finding the tool could not place has line 0 and an empty path: show what
    # is known instead of a meaningless `:0`.
    where = text_of(path)
    number = count(line)
    if number:
        where = f"{where}:{number}" if where else str(number)
        if count(column):
            where = f"{where}:{column}"
    return where


def bounded(lines, field):
    if len(lines) <= MAX_LINES:
        return lines
    return lines[:MAX_LINES] + [f'… {len(lines) - MAX_LINES} more in result["{field}"]']


def places(row, with_column):
    """Every place one finding was reported, the first one included."""
    found = [
        site(
            row.get("path"), row.get("line"), row.get("column") if with_column else None
        )
    ]
    also = row.get("also")
    for extra in also if isinstance(also, list) else ():
        if isinstance(extra, dict):
            found.append(
                site(
                    extra.get("path"),
                    extra.get("line"),
                    extra.get("column") if with_column else None,
                )
            )
    return [place for place in found if place]


def repeated(head, row, found):
    times = count(row.get("count")) or len(found)
    return f"{head} ×{times}" if times > 1 else head


def finding(row):
    head = (
        " ".join(
            part
            for part in (
                text_of(row.get("level")),
                text_of(row.get("rule")),
                one_line(row.get("message")),
            )
            if part
        )
        or "finding"
    )
    found = places(row, with_column=True)
    head = repeated(head, row, found)
    return f"{head}: {', '.join(found)}" if found else head


def findings(rows):
    return (
        [finding(row) for row in rows if isinstance(row, dict)]
        if isinstance(rows, list)
        else []
    )


def reported(rows):
    total = 0
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict):
            total += count(row.get("count")) or 1
    return total


def failure(row):
    name = one_line(row.get("test")) or "test"
    found = places(row, with_column=False)
    head = repeated(f"✗ {name}", row, found)
    if found:
        head = f"{head} {', '.join(found)}"
    message = one_line(row.get("message"))
    return f"{head}: {message}" if message else head


def coverage(value):
    covered = count(value.get("covered")) or 0
    total = count(value.get("total")) or 0
    unit = text_of(value.get("unit")) or "lines"
    parts = [f"{round(covered * 100 / total)}% of {total} {unit}"] if total else []
    gaps = 0
    files = value.get("files")
    for row in files if isinstance(files, list) else ():
        if isinstance(row, dict) and isinstance(row.get("gaps"), list):
            gaps += len(row["gaps"])
    line = "coverage " + SEPARATOR.join(parts) if parts else "coverage"
    return f"{line} · {noun(gaps, 'gap', 'gaps')}" if gaps else line


def tests(value):
    total, passed = count(value.get("total")), count(value.get("passed"))
    if total is None or passed is None:
        return None
    failed, skipped = count(value.get("failed")) or 0, count(value.get("skipped")) or 0
    parts = [f"{passed} passed"]
    if failed:
        parts.append(f"{failed} failed")
    if skipped:
        parts.append(f"{skipped} skipped")
    clock = duration(value.get("duration_ms"))
    if clock:
        parts.append(clock)
    lines = [SEPARATOR.join(parts)]
    failures = value.get("failures")
    if isinstance(failures, list) and failures:
        lines.extend(
            bounded(
                [failure(row) for row in failures if isinstance(row, dict)], "failures"
            )
        )
    covered = value.get("coverage")
    if isinstance(covered, dict):
        lines.append(coverage(covered))
    return "\n".join(lines)


def lint(value):
    files = count(value.get("files"))
    if files is None:
        return None
    errors, warnings = (
        count(value.get("errors")) or 0,
        count(value.get("warnings")) or 0,
    )
    parts = [noun(files, "file", "files")]
    if errors:
        parts.append(noun(errors, "error", "errors"))
    if warnings:
        parts.append(noun(warnings, "warning", "warnings"))
    if not errors and not warnings:
        parts.append("clean")
    lines = findings(value.get("diagnostics"))
    return "\n".join([SEPARATOR.join(parts), *bounded(lines, "diagnostics")])


def syntax(value):
    files = count(value.get("files"))
    if files is None:
        return None
    total = reported(value.get("diagnostics"))
    parts = [noun(files, "file", "files")]
    parts.append(noun(total, "error", "errors") if total else "clean")
    lines = findings(value.get("diagnostics"))
    return "\n".join([SEPARATOR.join(parts), *bounded(lines, "diagnostics")])


def formatted(value):
    changed, unchanged = value.get("changed"), value.get("unchanged")
    source = value.get("source")
    listed = isinstance(changed, list) and isinstance(unchanged, list)
    given = isinstance(source, str) and bool(source)
    if not listed and not given:
        return None
    parts = []
    if listed and (changed or unchanged):
        parts.append(f"{len(changed)} changed")
        parts.append(f"{len(unchanged)} unchanged")
    if given:
        parts.append(noun(len(source.splitlines()), "line", "lines") + " formatted")
    if value.get("is_written") is True:
        parts.append("written")
    added, removed = (
        count(value.get("lines_added")) or 0,
        count(value.get("lines_removed")) or 0,
    )
    if added or removed:
        parts.append(f"+{added} -{removed} lines")
    if not parts:
        return None
    lines = [SEPARATOR.join(parts)]
    if listed and changed:
        names = [text_of(name) for name in changed if text_of(name)]
        if names:
            lines.append("changed: " + ", ".join(names))
    return "\n".join(lines)


RENDERERS = {
    "run_tests": tests,
    "lint_code": lint,
    "check_syntax": syntax,
    "format_code": formatted,
}
