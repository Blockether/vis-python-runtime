"""Check session blocks without running user statements."""

import ast
import io
import tokenize

import vis_error_hint
from vis_session import binding_names


_CLOSERS = {"(": ")", "[": "]", "{": "}"}


def _close_delimiters(source, error):
    # Repair only a missing closer at end of input. Do not repair strings,
    # mismatched pairs, or a token that could change the block's meaning.
    if not any(error.msg == f"'{op}' was never closed" for op in _CLOSERS):
        return None
    stack = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.OP:
                if token.string in _CLOSERS:
                    stack.append(_CLOSERS[token.string])
                elif token.string in _CLOSERS.values():
                    if not stack or stack.pop() != token.string:
                        return None
            elif token.type == tokenize.ERRORTOKEN:
                return None
    except tokenize.TokenError as exc:
        if not exc.args[0].endswith("EOF in multi-line statement"):
            return None
    if stack:
        return source + "\n" + "".join(reversed(stack))
    return None


def _problem(code, message, error=None, source=None):
    message = message[:4096]
    hint = vis_error_hint.for_syntax(source, error) if source and error else None
    fault = {"code": code, "message": f"{message}\n\n{hint}" if hint else message}
    if error is not None and error.lineno:
        fault["data"] = {"line": error.lineno}
        if error.offset and error.offset > 0:
            fault["data"]["column"] = error.offset
    return {"problems": [fault]}


def _check(namespace, source):
    tree = ast.parse(source, filename="<block>")
    if not tree.body:
        return _problem("empty_source", "Add an executable statement to the block.")
    if len(tree.body) == 1 and isinstance(tree.body[0], ast.Expr):
        value = tree.body[0].value
        if isinstance(value, ast.JoinedStr) or (
            isinstance(value, ast.Constant) and isinstance(value.value, str)
        ):
            return _problem("string_source", "Use a reply for plain text, not a block.")

    names = binding_names()
    assigned = set(namespace["__vis_assigned_names__"](tree.body))
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            assigned.update(node.names)
    protected = {name for name in assigned if name in names or name.startswith("__vis_")}
    if protected:
        name = min(protected)
        return _problem("protected_name", f"The name {name!r} is protected. Use a different name.")

    namespace["__vis_compile_block__"](source, "<block>", tree)
    return {"problems": []}


def check(namespace, source, max_repair_bytes=1048576):
    """Return source problems, or the repaired source if it passes the same check."""
    try:
        return _check(namespace, source)
    except SyntaxError as error:
        repaired = _close_delimiters(source, error)
        if repaired is not None and len(repaired.encode("utf-8")) <= max_repair_bytes:
            try:
                result = _check(namespace, repaired)
                if not result["problems"]:
                    result["source"] = repaired
                return result
            except SyntaxError:
                pass
        return _problem("syntax_error", error.msg, error, source)
