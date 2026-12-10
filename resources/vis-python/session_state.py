"""Bounded data-only checkpoint codec. Never import or execute a payload."""

import base64
import json
import math

CODEC = {"id": "vis-python-data", "version": 1}
DEPTH = 24
NODES = 1_000_000


class Budget:
    def __init__(self, maximum):
        self.maximum = maximum
        self.remaining = maximum
        self.nodes = NODES

    def charge(self, size):
        self.remaining -= size
        if self.remaining < 0:
            raise ValueError("State value exceeds the capture limit.")

    def visit(self, depth):
        self.nodes -= 1
        if self.nodes < 0 or depth > DEPTH:
            raise ValueError("State value is too complex.")


def encode(item, budget, depth=0):
    budget.visit(depth)
    kind = type(item)
    if item is None or kind is bool:
        budget.charge(5)
        return item
    if kind is str and len(item) <= budget.maximum:
        budget.charge(2)
        for start in range(0, len(item), 65536):
            chunk = json.encoder.encode_basestring(item[start : start + 65536])
            budget.charge(len(chunk.encode("utf-8")) - 2)
        return item
    if (
        kind is int
        and item.bit_length() <= 4096
        or kind is float
        and math.isfinite(item)
    ):
        budget.charge(len(str(item)))
        return item
    if kind is bytes and len(item) <= budget.maximum * 3 // 4:
        budget.charge(12 + (len(item) + 2) // 3 * 4)
        return ["bytes", base64.b64encode(item).decode("ascii")]
    if kind is dict:
        budget.charge(11 + len(item) * 4)
        return [
            "dict",
            [
                [encode(k, budget, depth + 1), encode(v, budget, depth + 1)]
                for k, v in item.items()
            ],
        ]
    if kind in (list, tuple, set, frozenset):
        budget.charge(len(kind.__name__) + 8 + len(item))
        return [kind.__name__, [encode(v, budget, depth + 1) for v in item]]
    raise ValueError("Not supported by the data codec.")


def decode(item, budget, depth=0):
    budget.visit(depth)
    kind = type(item)
    if item is None or kind in (bool, str):
        if kind is str:
            item.encode("utf-8")
        return item
    if (
        kind is int
        and item.bit_length() <= 4096
        or kind is float
        and math.isfinite(item)
    ):
        return item
    if kind is not list or len(item) != 2 or type(item[0]) is not str:
        raise ValueError("Invalid tagged state value.")
    tag, data = item
    if tag == "bytes" and type(data) is str:
        return base64.b64decode(data, validate=True)
    if type(data) is not list:
        raise ValueError("Invalid tagged state collection.")
    if tag == "dict":
        result = {}
        for pair in data:
            if type(pair) is not list or len(pair) != 2:
                raise ValueError("Invalid state entry.")
            key = decode(pair[0], budget, depth + 1)
            if key in result:
                raise ValueError("Duplicate state key.")
            result[key] = decode(pair[1], budget, depth + 1)
        return result
    constructor = {
        "list": list,
        "tuple": tuple,
        "set": set,
        "frozenset": frozenset,
    }.get(tag)
    if constructor is None:
        raise ValueError("Unknown state tag.")
    return constructor(decode(v, budget, depth + 1) for v in data)


def valid_name(name):
    return (
        type(name) is str
        and name.isidentifier()
        and not name.startswith("__")
        and len(name.encode()) <= 1024
    )


def capture(namespace, reserved, maximum, omissions, max_metadata):
    budget = Budget(maximum)
    encoder = json.JSONEncoder(
        ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    omission_bytes = 24
    for name, value in namespace.items():
        if name in reserved or type(name) is str and name.startswith("__"):
            continue
        before = budget.remaining
        try:
            if not valid_name(name):
                raise ValueError("Invalid state name.")
            budget.charge(len(name.encode()) + 6)
            entry = encode(value, budget)
        except (ValueError, RecursionError) as error:
            budget.remaining = before
            omission = {
                "name": name if valid_name(name) else "<invalid>",
                "reason": str(error),
            }
            omission_bytes += len(encoder.encode(omission).encode()) + 1
            if omission_bytes > max_metadata:
                raise ValueError(
                    "State omissions exceed the metadata limit."
                ) from error
            omissions.append(omission)
            continue
        for chunk in encoder.iterencode([name, entry]):
            yield chunk.encode("utf-8")
        yield b"\n"


def restore(payload, reserved):
    budget = Budget(len(payload))
    result = {}
    start = 0
    while start < len(payload):
        end = payload.find(b"\n", start)
        if end < 0:
            raise ValueError("Incomplete state entry.")
        entry = json.loads(payload[start:end].decode("utf-8", "strict"))
        if type(entry) is not list or len(entry) != 2:
            raise ValueError("Invalid state entry.")
        name, value = entry
        if not valid_name(name) or name in reserved or name in result:
            raise ValueError("Invalid or conflicting state name.")
        result[name] = decode(value, budget)
        start = end + 1
    return result
