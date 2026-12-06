"""Stage the descriptor and the Python sources in a new package directory."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = "packages/vis-contract/resources/vis-contract/schema"


def copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)


def contract_source():
    repo, pin = (ROOT / "sdk/vis.lock").read_text().split()
    checkout = ROOT / "target" / ("sdk-contract-" + pin)
    schemas = checkout / CONTRACT
    if not (schemas / "gateway.json").is_file():
        checkout.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=checkout.parent) as scratch:
            source = Path(scratch) / "contract"
            source.mkdir()
            for args in (
                ("init", "--quiet"),
                ("sparse-checkout", "set", CONTRACT),
                ("fetch", "--quiet", "--depth=1", repo, pin),
                ("checkout", "--quiet", "--detach", pin),
            ):
                subprocess.run(("git", "-C", source, *args), check=True)
            try:
                source.rename(checkout)
            except OSError:
                if not (schemas / "gateway.json").is_file():
                    raise
    return schemas


def stage(target, guest_sources):
    session = ROOT / "package/session"
    target.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((session / "vis-runtime.json").read_text(encoding="utf-8"))
    manifest["version"] = (ROOT / "VIS_PYTHON_VERSION").read_text().strip()
    (target / "vis-runtime.json").write_text(
        json.dumps(manifest, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    for source in sorted(session.glob("*.py")):
        copy(source, target / source.name)

    # The extension role also uses this policy in the JVM test resource tree.
    copy(ROOT / "resources/vis-python/tls_policy.py", target / "vis-python/tls_policy.py")

    sdk = ROOT / "sdk/src/blockether/vis"
    files = {
        Path("sdk/blockether/vis") / source.relative_to(sdk): source
        for source in sdk.rglob("*")
        if source.is_file() and (source.suffix == ".py" or source.name == "_extension_services.json")
    }
    schemas = contract_source()
    files.update({
        Path("sdk/blockether/vis/_data/schema") / source.relative_to(schemas): source
        for source in schemas.rglob("*.json")
    })
    if (target / "sdk").exists():
        shutil.rmtree(target / "sdk")
    for name in sorted(files):
        copy(files[name], target / name)
    (target / "sdk-files.txt").write_text(
        "".join(name.as_posix() + "\n" for name in sorted(files)), encoding="utf-8"
    )
    if guest_sources:
        stage_guest_sources(target)


def stage_guest_sources(target):
    manifest = Path("vis-python-runtime/SOURCES")
    resources = ROOT / "resources"
    entries = (resources / manifest).read_text().splitlines()
    digests = {}
    for entry in filter(None, entries):
        root = entry.split("/", 1)[0]
        if root not in digests:
            digests[root] = hashlib.sha256()
        digests[root].update(entry.encode() + b"\0" + (resources / entry).read_bytes() + b"\0")
        copy(resources / entry, target / entry)
    (target / manifest).parent.mkdir(parents=True, exist_ok=True)
    (target / manifest).write_bytes((
        "".join(entry + "\n" for entry in filter(None, entries))
        + "".join(f"sha256 {root} {digest.hexdigest()}\n" for root, digest in sorted(digests.items()))
    ).encode())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    parser.add_argument("--guest-sources", action="store_true")
    args = parser.parse_args()
    stage(args.target, args.guest_sources)
