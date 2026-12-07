#!/usr/bin/env bash
# Check that the GitHub Release of TAG is published and has all runtime assets
# uploaded and not empty. Prints each missing asset name on stdout.
# Exit 0: complete. 1: not complete. 2: other error.
# Needs gh with GH_TOKEN and GH_REPO. Usage: scripts/release-complete.sh vX.Y.Z
# With --expected, print the asset names of the tag and stop.
set -uo pipefail
# The first release with each Windows archive. Older tags do not have one.
windows_arm64=0.5.65
windows_x64=0.5.67
# The last release with a darwin-x64 archive. Vis dropped Intel macOS.
darwin_x64_last=0.5.67
since() { [[ "$(printf '%s\n' "$1" "$2" | sort -V | tail -n1)" == "$2" ]]; }
expected() {
  local platforms=(linux-x64 linux-arm64 darwin-arm64)
  if since "$1" "$darwin_x64_last"; then platforms+=(darwin-x64); fi
  if since "$windows_arm64" "$1"; then platforms+=(windows-arm64); fi
  if since "$windows_x64" "$1"; then platforms+=(windows-x64); fi
  printf 'vis-python-runtime-%s-'"$1"'.tar.gz\n' "${platforms[@]}"
  printf '%s\n' vis-python-runtime.jar vis-python-runtime-api-docs-"$1".zip vis-python-runtime-"$1"-javadoc.jar
}
if [[ "${1:-}" == --expected ]]; then
  expected "${2#v}"
  exit 0
fi
tag="${1:?usage: release-complete.sh [--expected] vX.Y.Z}"
v="${tag#v}"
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
done < <(expected "$v")
exit "$rc"
