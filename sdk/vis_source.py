"""Read the source revision of the Vis contract and SDK test inputs."""

import argparse
import re
import subprocess
from pathlib import Path

LOCK = Path(__file__).with_name("vis.lock")
CONTRACT = "packages/vis-contract/resources/vis-contract"


def checkout(target: Path, *, contracts_only: bool = False) -> Path:
    """Check out exactly the revision in the lock file."""
    url, revision = LOCK.read_text(encoding="utf-8").split()
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("vis.lock must name a full Git commit")

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(target), *args], check=True)

    target.mkdir(parents=True, exist_ok=True)
    git("init", "--quiet")
    if contracts_only:
        git("sparse-checkout", "set", CONTRACT)
    git("fetch", "--quiet", "--depth=1", url, revision)
    git("checkout", "--quiet", "--detach", revision)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    checkout(parser.parse_args().destination)
