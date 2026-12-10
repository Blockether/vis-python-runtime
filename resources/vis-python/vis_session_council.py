"""Bind Council attempt and watch handles to the session task registry."""


_OPERATIONS = {
    "_task_await": "await",
    "_task_snapshot": "record",
    "_task_ack": "ack",
    "_task_cancel": "cancel",
    "_task_cancelling": "cancelling",
    "_task_uncancel": "uncancel",
    "_task_rename": "rename",
}


def _reference(task):
    return None if task is None else {"id": task._id, "token": task._restore_key}


def _registry(invoke, handles):
    def checked(value):
        if isinstance(value, dict) and (fault := value.get("__vis_file_error__")):
            raise ValueError(fault["message"])
        return value

    def request(operation, rows):
        return invoke(operation, rows).map(checked)

    def row(ident, argument):
        return {"handle": _reference(handles.get(ident)), "argument": argument}

    def dispatch(operation, args):
        if operation == "_task_await_batch":
            rows = [row(ident, options) for ident, options in args[0]]
            async def rest(outcomes):
                for i in range(256, len(rows), 256):
                    outcomes.extend(await request("await", rows[i:i + 256]))
                return outcomes

            first = request("await", rows[:256])
            return first if len(rows) <= 256 else first.then(rest)
        if operation == "_task_list":
            if not args:
                return request("list", [])
            ident, token = args
            return request("restore", [{"handle": {"id": ident, "token": token}}]).map(lambda rows: rows[0])
        if operation not in _OPERATIONS:
            return NotImplemented
        ident, *arguments = args
        return request(_OPERATIONS[operation], [row(ident, arguments[0] if arguments else None)]).map(
            lambda results: results[0]
        )

    dispatch.__name__ = "__vis_task_registry__"
    return dispatch


def _encode(value, task_type):
    if isinstance(value, task_type):
        return {"__vis_handle__": _reference(value)}
    if isinstance(value, (tuple, list)):
        return [_encode(item, task_type) for item in value]
    if isinstance(value, dict):
        return {key: _encode(item, task_type) for key, item in value.items()}
    return value


def wrap(namespace, row, invoke):
    """Use the local Task class for Council handles sent by the host."""
    tool = row["tool"]
    if tool == "session.council_task_operation":
        return _registry(invoke, namespace["__vis_host_tasks__"])
    result = namespace.get("__vis_as_result__")
    if tool == "council.run":
        def run(tasks):
            return invoke(_encode(tasks, namespace["SubagentTask"])).map(result)

        run.__name__ = "_council_run"
        run.__doc__ = row["summary"]
        return run
    if tool == "council.changed":
        def changed(*, after=None):
            return invoke(after=after).map(result)

        changed.__name__ = "_council_changed"
        changed.__doc__ = row["summary"]
        return changed
    return None
