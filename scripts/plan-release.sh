#!/usr/bin/env bash
# Find the release that main needs and prepare it. Each run reads the state of
# main, the tags, the GitHub Releases and CI again, so a lost or failed run does
# not lose a release. One run starts at most one release:
#  1. A release workflow runs: stop. The next run checks its result.
#  2. Product files changed after the last tag and CI passed on the tip of main:
#     release the tip. When VIS_PYTHON_VERSION already has a tag, a bot commit sets
#     the next patch version above the highest tag.
#  3. Otherwise, build again the oldest tag on main that has no complete
#     release. release.yml records each failed build in refs/notes/release-attempts.
#     After three failed builds of one tag, a person must run release.yml.
# Output: "tag=vX.Y.Z" on GITHUB_OUTPUT (or stdout), or nothing.
# Needs: git with push access, and gh with GH_TOKEN and GH_REPO.
# Usage: scripts/plan-release.sh [REMOTE]
set -euo pipefail

remote="${1:-origin}"
out="${GITHUB_OUTPUT:-/dev/stdout}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Releases before this version have a different asset set.
floor="${RELEASE_FLOOR:-0.5.32}"
attempts_ref=refs/notes/release-attempts
max_attempts=3
# Paths that do not change a release artifact. The release recipe
# (release.yml, .github/actions) and doc/ are inputs of the release.
product=(. ':!AGENTS.md' ':!PLAN.md' ':!/README.md' ':!native/README.md' ':!bench' ':!test'
  ':!resources/tla' ':!scripts/check-tla' ':!.github/workflows/tla.yml'
  ':!.github/workflows/ci.yml' ':!.github/workflows/auto-release.yml'
  ':!scripts/plan-release.sh' ':!scripts/test-plan-release.sh' ':!scripts/release-complete.sh'
  ':!.bubblewrap-version' ':!.clj-kondo' ':!.zprint.edn' ':!ruff.toml' ':!.gitignore')
# At most nine digits per part, so that Bash arithmetic cannot overflow.
semver='^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})$'

emit() { echo "tag=$1" >> "$out"; echo "release $1" >&2; exit 0; }
# newest A B: print the later of two versions.
newest() { printf '%s\n' "$1" "$2" | sort -V | tail -n1; }
# Print the canonical v* tags that the given git tag options select, oldest first.
tags() { git tag --list 'v*' --sort=v:refname "$@" | { grep -E "^v${semver:1}" || true; }; }
# Report an error of the tip release. Fail, unless a repair can still run.
stop() { echo "::error::$*" >&2; [[ -n "$repair" ]] || exit 1; }
# Push the refs atomically. A rejected push skips when main moved; else it stops.
publish() {
  if git push --quiet --atomic "$remote" "$@"; then return; fi
  git fetch --quiet "$remote" "+refs/heads/main:refs/remotes/$remote/main"
  if [[ "$(git rev-parse "$remote/main")" != "$head" ]]; then
    echo "main moved during the plan; the next run plans the new tip." >&2
    exit 0
  fi
  stop "Push of $* failed."
  return 1
}

active="$(gh run list --workflow release.yml --limit 20 --json status \
  --jq '[.[] | select(.status != "completed")] | length')"
if (( active > 0 )); then
  echo "A release workflow runs; the next run checks its result." >&2
  exit 0
fi

git fetch --quiet --prune "$remote" "+refs/heads/main:refs/remotes/$remote/main" "+refs/tags/*:refs/tags/*" \
  "+refs/notes/*:refs/notes/*"
head="$(git rev-parse "$remote/main")"

# One paginated call lists the uploaded assets of all published releases.
assets="$(mktemp)"
trap 'rm -f "$assets"' EXIT
# shellcheck disable=SC2016 # $t is a jq variable.
gh api --paginate "repos/${GH_REPO:?}/releases?per_page=100" \
  --jq '.[] | select(.draft | not) | .tag_name as $t | .assets[] | select(.state == "uploaded" and .size > 0) | "\($t) \(.name)"' \
  > "$assets"
complete() {
  local name
  while read -r name; do
    grep -qxF "$1 $name" "$assets" || return 1
  done < <("$here/release-complete.sh" --expected "$1")
}

last=""
repair=""
while read -r tag; do
  [[ -n "$tag" ]] || continue
  v="${tag#v}"
  [[ "$(newest "$v" "$floor")" == "$v" ]] || continue
  if [[ "$(git show "$tag:VIS_PYTHON_VERSION" 2>/dev/null | tr -d '\r\n')" != "$v" ]]; then
    echo "::warning::$tag does not match its VIS_PYTHON_VERSION; skipped." >&2
    continue
  fi
  last="$tag"
  [[ -z "$repair" ]] || continue
  complete "$tag" && continue
  tried="$(git notes --ref="$attempts_ref" show "$tag^{commit}" 2>/dev/null | grep -c "^$tag " || true)"
  if (( tried < max_attempts )); then
    repair="$tag"
  else
    echo "::warning::$tag has no complete release after $tried failed builds. Run release.yml for it." >&2
  fi
done < <(tags --merged "$head")

plan_tip() {
  if [[ -n "$last" ]] && git diff --quiet "$last" "$head" -- "${product[@]}"; then
    echo "No product change after $last." >&2
    return
  fi
  local ci
  ci="$(gh run list --workflow ci.yml --commit "$head" --event push --limit 1 \
    --json status,conclusion --jq '.[0] | "\(.status)/\(.conclusion)"')"
  if [[ "$ci" != "completed/success" ]]; then
    echo "CI on $head is '${ci:-missing}'; release after it passes." >&2
    return
  fi
  local version highest
  version="$(git show "$head:VIS_PYTHON_VERSION" | tr -d '\r\n')"
  [[ "$version" =~ $semver ]] || { stop "Bad VIS_PYTHON_VERSION: $version"; return; }
  highest="$(tags | tail -n1)"
  highest="${highest#v}"
  if ! git rev-parse -q --verify "refs/tags/v$version" >/dev/null; then
    if [[ -n "$highest" && "$(newest "$highest" "$version")" != "$version" ]]; then
      stop "VIS_PYTHON_VERSION $version is not after v$highest. Set a later version."
      return
    fi
    # If main moved since the fetch, this still tags a tested commit on main.
    # The next run releases the new tip with the next patch version.
    git tag "v$version" "$head"
    git push --quiet "$remote" "refs/tags/v$version" || { stop "Push of v$version failed."; return; }
    emit "v$version"
  fi
  [[ "$(newest "${highest:-0.0.0}" "$version")" =~ $semver ]]
  version="${BASH_REMATCH[1]}.${BASH_REMATCH[2]}.$((BASH_REMATCH[3] + 1))"
  if [[ ! "$version" =~ $semver ]]; then
    stop "The next patch version $version has more than nine digits. Set a later minor version."
    return
  fi
  git checkout --quiet --detach "$head"
  printf '%s\n' "$version" > VIS_PYTHON_VERSION
  git add VIS_PYTHON_VERSION
  git -c user.name="github-actions[bot]" -c user.email="41898282+github-actions[bot]@users.noreply.github.com" \
    commit --quiet -m "chore(release): bump runtime to $version" \
    -m "Product changes after ${last:-the first commit} need a release."
  git tag "v$version" HEAD
  publish "HEAD:refs/heads/main" "refs/tags/v$version" || return 0
  emit "v$version"
}
plan_tip

if [[ -n "$repair" ]]; then
  echo "$repair has no complete release." >&2
  emit "$repair"
fi
