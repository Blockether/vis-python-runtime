#!/usr/bin/env bash
# Check that the GitHub Release of TAG is published and has all runtime assets
# uploaded and not empty. Prints each missing asset name on stdout.
# Exit 0: complete. 1: not complete. 2: other error.
# Needs gh with GH_TOKEN and GH_REPO. Usage: scripts/release-complete.sh vX.Y.Z
# With --expected, print the asset names of the tag and stop.
set -uo pipefail
# Earlier tags shipped a different product; leave those releases alone.
floor="${RELEASE_FLOOR:-0.5.92}"
expected() {
  [[ "$(printf '%s\n' "$floor" "$1" | sort -V | tail -n1)" == "$1" ]] || return 0
  printf 'vis-python-session-%s-%s.tar.gz\n' \
    linux-x64 "$1" linux-arm64 "$1" macos-arm64 "$1" windows-x64 "$1" windows-arm64 "$1"
}
if [[ "${1:-}" == --expected ]]; then
  expected "${2#v}"
  exit 0
fi
tag="${1:?usage: release-complete.sh [--expected] vX.Y.Z}"
wanted="$(expected "${tag#v}")"
[[ -n "$wanted" ]] || exit 0
err="$(mktemp)"
trap 'rm -f "$err"' EXIT
# The tags endpoint does not return a draft release.
if ! names="$(gh api "repos/${GH_REPO:?}/releases/tags/$tag" \
  --jq 'select(.draft | not) | .assets[] | select(.state == "uploaded" and .size > 0) | .name' 2>"$err")"; then
  if ! grep -q 'HTTP 404' "$err"; then
    cat "$err" >&2
    exit 2
  fi
  echo "$tag has no published release." >&2
  names=""
fi
rc=0
while read -r name; do
  if ! grep -qxF "$name" <<<"$names"; then
    echo "$name"
    rc=1
  fi
done <<<"$wanted"
exit "$rc"
