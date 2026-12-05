"""Read and write the package codec in a streamed checkpoint bundle."""

import ast
import base64
import hashlib
import json
from zipfile import ZIP_DEFLATED, ZipFile

from vis_session import binding_names
from vis_snapshot import KINDS, _data, _package_entries

_SOURCE_BYTES = 4 << 20
_VALUE_BYTES = 16 << 20
_TOTAL_BYTES = 128 << 20
_MANIFEST_BYTES = 8 << 20
_ROWS = 1024


def _digest(raw, tag=b""):
    digest = hashlib.sha256(tag)
    digest.update(raw)
    return digest.hexdigest()


def _row(raw, tag=b""):
    return {"size": len(raw) + len(tag), "digest": _digest(raw, tag)}


def capture(namespace, file):
    """Keep the old tagged value bytes and write one archive on disk."""
    text, entries = namespace["__vis_snapshot__"](_SOURCE_BYTES, binding_names())
    pickles, _unsaved, source = namespace["__vis_split_snapshot__"](text)
    raw_source = source.encode("utf-8")
    if len(raw_source) > _SOURCE_BYTES:
        raise ValueError("The checkpoint source is too large.")
    source_row = dict(_row(raw_source), path="helpers.txt", encoding="utf-8")
    entries, unlisted = _package_entries(entries)
    inventory = {}
    omissions = {}
    values = {}
    tags = {}
    room = _TOTAL_BYTES
    for name, (kind, status) in entries.items():
        if name in pickles:
            tag, raw = b"p", base64.b64decode(pickles[name])
        elif status == "saved":
            inventory[name] = kind
            continue
        elif type(namespace.get(name)) in KINDS:
            value = namespace[name]
            if len(value) >= _VALUE_BYTES:
                omissions[name] = "does not fit in the package checkpoint"
                continue
            tag = b"s" if type(value) is str else b"b"
            raw = _data(value)
        else:
            omissions[name] = status
            continue
        size = len(raw) + 1
        if size > _VALUE_BYTES or size > room:
            omissions[name] = "does not fit in the package checkpoint"
            continue
        values[name] = _row(raw, tag)
        inventory[name] = kind
        tags[name] = tag
        room -= size
    if unlisted:
        omissions["<inventory>"] = f"The checkpoint did not list {unlisted} names."
    manifest = json.dumps(
        {
            "source": source_row,
            "values": values,
            "inventory": inventory,
            "omissions": omissions,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    if len(manifest) > _MANIFEST_BYTES:
        raise ValueError("The checkpoint manifest is too large.")
    written = set()
    with ZipFile(file, "w", compression=ZIP_DEFLATED, compresslevel=1) as archive:
        archive.writestr("manifest.json", manifest)
        archive.writestr("helpers.txt", raw_source)
        for name, row in values.items():
            digest = row["digest"]
            if digest not in written:
                written.add(digest)
                tag = tags[name]
                raw = (
                    base64.b64decode(pickles[name])
                    if tag == b"p"
                    else _data(namespace[name])
                )
                # A session thread can change a binding during capture. Do not write a mixed revision.
                if row != _row(raw, tag):
                    raise ValueError("The checkpoint changed during capture.")
                with archive.open(digest + ".bin", "w") as blob:
                    blob.write(tag)
                    blob.write(raw)


def _read(archive, name, limit, row=None):
    entry = archive.getinfo(name)
    size = entry.file_size
    if size > limit or (row is not None and row["size"] != size):
        raise ValueError("The checkpoint artifact has an invalid size.")
    with archive.open(entry) as stream:
        raw = stream.read(size + 1)
    if len(raw) != size:
        raise ValueError("The checkpoint artifact has an invalid size.")
    if row is not None:
        digest = row["digest"]
        actual = (
            hashlib.blake2b(raw, digest_size=16).hexdigest()
            if len(digest) == 32
            else _digest(raw)
        )
        if digest != actual:
            raise ValueError("The checkpoint artifact has an invalid digest.")
    return raw


def restore(namespace, file):
    """Verify the complete bundle before replaying its source and values."""
    with ZipFile(file, "r") as archive:
        names = archive.namelist()
        if len(names) != len(set(names)) or len(names) > _ROWS + 2:
            raise ValueError("The checkpoint has invalid entries.")
        manifest = json.loads(_read(archive, "manifest.json", _MANIFEST_BYTES))
        source_row, values = manifest["source"], manifest["values"]
        source_name = source_row["path"]
        if (
            source_row["encoding"] != "utf-8"
            or not source_name.startswith("helpers.")
            or set(names)
            != {"manifest.json", source_name}
            | {row["digest"] + ".bin" for row in values.values()}
        ):
            raise ValueError("The checkpoint has invalid entries.")
        if (
            len(values) > _ROWS
            or sum(row["size"] for row in values.values()) > _TOTAL_BYTES
        ):
            raise ValueError("The checkpoint has too many values.")
        source = _read(archive, source_name, _SOURCE_BYTES, source_row).decode("utf-8")
        ast.parse(source)
        pickles = {}
        spills = {}
        protected = set(namespace.get("__vis_protected_names__") or [])
        for name, row in values.items():
            if (
                not name.isidentifier()
                or name.startswith("__")
                or len(name.encode("utf-8")) > 256
            ):
                raise ValueError("The checkpoint has an invalid name.")
            raw = _read(archive, row["digest"] + ".bin", _VALUE_BYTES, row)
            tag = raw[:1]
            if tag not in (b"p", b"b", b"s"):
                raise ValueError("The checkpoint has an invalid value tag.")
            if name in protected:
                continue
            if tag == b"p":
                pickles[name] = raw[1:]
            elif tag == b"b":
                spills[name] = raw[1:]
            else:
                spills[name] = raw[1:].decode("utf-8", "surrogatepass")
    namespace.update(spills)
    namespace["__vis_restore_defs__"](source, pickles)


def restore_transfer(namespace, file):
    """Restore either supported bundle format without changing its bytes."""
    with ZipFile(file) as archive:
        try:
            archive.getinfo("manifest.json")
        except KeyError:
            current = False
        else:
            current = True
    if current:
        return restore(namespace, file)
    from vis_state_migration import restore as restore_migration

    return restore_migration(namespace, file)
