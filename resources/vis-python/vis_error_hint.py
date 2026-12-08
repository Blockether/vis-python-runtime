"""Show where a block failed: its line, with carets under the failing part.

The model reads only the error text, so the text names the line. A block can
call the same tool many times, and without a line the model cannot tell which
call failed. The format is the one the Vis host used before the runtime owned it:

    ValueError: substring not found

    2: j = src.index("missing")
           ^^^^^^^^^^^^^^^^^^^^

A failure inside a helper that an earlier block defined also lists the helper
frames under that line, outermost first. Their lines count from the `def`, the
way `defs(name)` shows the helper.
"""

EXCERPT_WIDTH = 80
HINT_CHARS = 4096


def char_column(text, column):
    """A UTF-8 byte `column` of `text` as a character column, or None.

    CPython gives code positions as byte offsets. The carets count characters,
    so a multi-byte character before the failing part would move them right.
    """
    if column is None:
        return None
    seen = 0
    for index, char in enumerate(text):
        if seen >= column:
            return index
        seen += len(char.encode("utf-8"))
    return len(text)


def excerpt(label, text, col=None, end_col=None):
    """`label: text` and a caret run under `col`..`end_col` (character columns, 0-based).

    A line longer than `EXCERPT_WIDTH` shows only that many characters around
    the caret, with `…` where it was cut.
    """
    text = text.replace("\t", " ").rstrip("\r\n")
    n = len(text)
    start = col if col is not None and 0 <= col <= n else None
    if start is None:
        # No column: point at the code of the line, not at its indentation.
        start = n - len(text.lstrip())
        end = n
    else:
        end = end_col if end_col is not None and end_col > start else start + 1
    # Start the carets on code, not on the spaces before it.
    code = start + len(text[start:]) - len(text[start:].lstrip())
    if code < n and code > start:
        end = max(end, code + 1)
        start = code
    cut = 0
    if n > EXCERPT_WIDTH:
        cut = max(0, min(start - EXCERPT_WIDTH // 2, n - EXCERPT_WIDTH))
    stop = min(n, cut + EXCERPT_WIDTH)
    prefix = f"{label}: "
    shown = ("…" if cut else "") + text[cut:stop] + ("…" if stop < n else "")
    pad = len(prefix) + (1 if cut else 0) + (start - cut)
    carets = max(1, min(end, stop) - start)
    return f"{prefix}{shown}\n{' ' * pad}{'^' * carets}"


def source_line(source, line):
    """Line `line` (1-based) of `source`, or None."""
    if not isinstance(line, int) or line < 1:
        return None
    lines = source.splitlines()
    return lines[line - 1] if line <= len(lines) else None


def helper_frames(helpers):
    """The helper frames, outermost first, or None without one."""
    rows = []
    for frame in helpers or ():
        if not isinstance(frame, dict):
            continue
        if "omitted" in frame:
            rows.append(f"… {frame['omitted']} more helper frames …")
            continue
        text = str(frame.get("text") or "")
        body = text.lstrip()
        shift = len(text) - len(body)
        label = f"{frame.get('name')}, line {frame.get('line')}"
        if (frame.get("repeats") or 1) > 1:
            label += f" ({frame['repeats']} times)"
        if not body.strip():
            rows.append(label)
            continue

        def at(column):
            column = char_column(text, column)
            return None if column is None else max(0, column - shift)

        rows.append(excerpt(label, body, at(frame.get("col")), at(frame.get("end_col"))))
    if not rows:
        return None
    return "\n".join(["Helper frames from earlier blocks, outermost first:", *rows])


def render(source, line, col=None, end_col=None, helpers=None):
    """The hint for a failure at `line` of `source`, or None.

    `col` and `end_col` are character columns, 0-based.
    """
    parts = []
    text = source_line(source, line)
    if text is not None and text.strip():
        parts.append(excerpt(str(line), text, col, end_col))
    frames = helper_frames(helpers)
    if frames:
        parts.append(frames)
    hint = "\n".join(parts)
    return hint[:HINT_CHARS] or None


def for_position(source, position):
    """The hint for a `__vis_err_pos_now__()` answer: `(line, col, end_col, helpers)`
    with UTF-8 byte columns, or None."""
    if not isinstance(position, (list, tuple)) or len(position) != 4:
        return None
    line, col, end_col, helpers = position
    text = source_line(source, line) or ""
    return render(source, line, char_column(text, col), char_column(text, end_col), helpers)


def for_syntax(source, error):
    """The hint for a SyntaxError of `source` itself, or None.

    Its offsets are 1-based characters. An end on another line is dropped.
    """
    line = getattr(error, "lineno", None)
    offset = getattr(error, "offset", None)
    end = getattr(error, "end_offset", None)
    col = offset - 1 if isinstance(offset, int) and offset > 0 else None
    end_col = None
    if (
        col is not None
        and isinstance(end, int)
        and getattr(error, "end_lineno", line) == line
        and end - 1 > col
    ):
        end_col = end - 1
    return render(source, line, col, end_col)
