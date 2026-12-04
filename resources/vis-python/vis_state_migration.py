"""Convert the old split state format without loading any saved values."""

import ast
import base64
import hashlib
import json
import re
import zipfile

_MIB = 1 << 20
_BUDGET = 248 * _MIB
_SECTIONS = {"pickles": 4 * _MIB, "literals": 8 * _MIB, "spills": 128 * _MIB}


class UnknownArtifact(ValueError):
    """The bundle contains a file or a declaration that we do not recognize."""


def _index(archive):
    entries = archive.infolist()
    if len(entries) > 20000 or sum(item.file_size for item in entries) > _BUDGET:
        raise ValueError("The state bundle is too large.")
    index = {item.filename: item for item in entries}
    if len(index) != len(entries):
        raise UnknownArtifact("The state bundle repeats a file.")
    return index


def _read(archive, index, name, limit):
    item = index[name]
    if item.file_size > limit:
        raise ValueError("The state file is too large.")
    with archive.open(item) as stream:
        return stream.read(limit + 1)


def _object(raw):
    def pairs(rows):
        result = dict(rows)
        if len(result) != len(rows):
            raise UnknownArtifact("The manifest repeats a key.")
        return result

    result = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs)
    if not isinstance(result, dict):
        raise ValueError("The manifest must be an object.")
    return result


def _verified(archive, index, used, name, item, cap):
    size, digest = item["size"], item["digest"]
    if type(size) is not int or not 0 <= size <= cap or not re.fullmatch(r"[0-9a-f]{32}|[0-9a-f]{64}", digest):
        raise ValueError("The state file descriptor is not valid.")
    raw = _read(archive, index, name, size)
    actual = hashlib.blake2b(raw, digest_size=16) if len(digest) == 32 else hashlib.sha256(raw)
    if len(raw) != size or actual.hexdigest() != digest:
        raise ValueError("The state file failed verification.")
    used.add(name)
    return raw


def _digest_name(row):
    if not isinstance(row["digest"], str) or not re.fullmatch(r"[0-9a-f]{32}|[0-9a-f]{64}", row["digest"]):
        raise ValueError("The state digest is not valid.")
    return row["digest"] + ".bin"


def _known(row, keys):
    if not isinstance(row, dict) or set(row) != set(keys.split()):
        raise UnknownArtifact("The state manifest names an unknown artifact.")


def _name(value):
    if not value.isidentifier():
        raise ValueError("The state value name is not valid.")
    return value


def _convert(source, target):
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(target, "w") as new:
        index = _index(old)
        used = {"manifest.json"}
        manifest = _object(_read(old, index, "manifest.json", 16 * _MIB))
        _known(manifest, "runtime_id format_id format_version revision source pickles literals spills inventory omissions")
        if (manifest["runtime_id"], manifest["format_id"], manifest["format_version"]) != ("python", "vis-python", 1):
            raise ValueError("The manifest does not match the state format.")
        source = manifest["source"]
        _known(source, "path encoding size digest")
        if (source["path"], source["encoding"]) != ("helpers.py", "utf-8"):
            raise UnknownArtifact("The source artifact is not recognized.")
        lines = _verified(old, index, used, "helpers.py", source, 8 * _MIB).decode("utf-8").split("\n")
        names = set()
        for section, remaining in _SECTIONS.items():
            for name, row in manifest[section].items():
                if _name(name) in names:
                    raise UnknownArtifact("The manifest repeats a value.")
                names.add(name)
                if section == "literals":
                    _known(row, "digest size line end_line")
                    cap = 8 * _MIB
                elif section == "pickles":
                    _known(row, "digest size")
                    cap = _MIB
                else:
                    _known(row, "digest size kind transport_digest")
                    if row["kind"] not in ("str", "bytes"):
                        raise UnknownArtifact("The spill kind is not recognized.")
                    cap = 32 * _MIB
                raw = _verified(old, index, used, _digest_name(row), row, min(remaining, cap))
                remaining -= len(raw)
                if section == "literals":
                    start, end = row["line"], row["end_line"]
                    fragment = raw.decode("utf-8").split("\n")
                    if not (type(start) is type(end) is int and 1 <= start <= end <= len(lines)
                            and len(fragment) == end - start + 1 and not any(lines[start - 1:end])):
                        raise ValueError("The literal source range is not valid.")
                    lines[start - 1:end] = fragment
                elif section == "pickles":
                    new.writestr("p/" + name, raw)
                else:
                    tag = "s" if row["kind"] == "str" else "b"
                    if tag == "s":
                        raw.decode("utf-8", "surrogatepass")
                    new.writestr(tag + "/" + name, raw)
        if used != index.keys():
            raise UnknownArtifact("The state contains an unlisted file.")
        source = "\n".join(lines)
        ast.parse(source)
        new.writestr("source", source.encode("utf-8"))
        new.writestr("omissions", json.dumps(manifest["omissions"]).encode("utf-8"))


def convert(source, target):
    """Verify every old file and write a normalized package state bundle."""
    try:
        _convert(source, target)
        return {}
    except UnknownArtifact:
        return {"error": "unknown_state_artifact"}
    except (AttributeError, KeyError, TypeError, ValueError, SyntaxError, zipfile.BadZipFile):
        return {"error": "invalid_state_artifact"}


def restore(namespace, source):
    """Replay a normalized state bundle inside the session jail."""
    with zipfile.ZipFile(source) as bundle:
        index = _index(bundle)
        text = _read(bundle, index, "source", 16 * _MIB).decode("utf-8")
        ast.parse(text)
        omissions = _object(_read(bundle, index, "omissions", 16 * _MIB))
        protected = set(namespace.get("__vis_protected_names__") or [])
        values, spills = {}, {}
        for entry in index.keys() - {"source", "omissions"}:
            tag, name = entry.split("/", 1)
            if _name(name) in values or name in spills or tag not in ("p", "b", "s"):
                raise UnknownArtifact("The package state value is not recognized.")
            raw = _read(bundle, index, entry, _MIB if tag == "p" else 32 * _MIB)
            if tag == "p":
                values[name] = base64.b64encode(raw).decode("ascii")
            elif name not in protected:
                spills[name] = raw.decode("utf-8", "surrogatepass") if tag == "s" else raw
    namespace.setdefault("__vis_boot_names__", set(namespace))
    namespace.update(spills)
    namespace["__vis_restore_defs__"](
        text + "\n__vis_values__ = " + repr(values) + "\n__vis_unsaved__ = " + repr(omissions)
    )
    return {}
