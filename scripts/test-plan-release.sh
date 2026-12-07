#!/usr/bin/env bash
# Test scripts/plan-release.sh against throwaway Git repositories and a fake gh.
set -euo pipefail
script="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/plan-release.sh"
scratch="$(mktemp -d "${TMPDIR:-/tmp}/plan-release.XXXXXX")"
trap 'rm -rf "$scratch"' EXIT
fail() { echo "FAIL: $*" >&2; [[ -s "$scratch/err" ]] && sed 's/^/  stderr: /' "$scratch/err" >&2; exit 1; }
g() { git -c user.name=t -c user.email=t@example.com "$@"; }

# The fake gh prints the values that the real gh prints after --jq. A file in
# $FAKE_RELEASES names the uploaded assets of a published release.
mkdir -p "$scratch/bin" "$scratch/releases"
cat > "$scratch/bin/gh" <<'EOF'
#!/usr/bin/env bash
case "$1 $2" in
  "run list")
    case "$4" in
      release.yml) echo "${FAKE_ACTIVE:-0}" ;;
      ci.yml) echo "${FAKE_CI-completed/success}" ;;
      *) exit 2 ;;
    esac ;;
  "api --paginate")
    [[ -z "${FAKE_API_ERROR:-}" ]] || { echo "HTTP 502: Bad Gateway" >&2; exit 1; }
    for f in "$FAKE_RELEASES"/v*; do [[ -e "$f" ]] && sed "s|^|${f##*/} |" "$f"; done; true ;;
  "api repos/test/repo/releases/tags/"*)
    [[ -z "${FAKE_API_ERROR:-}" ]] || { echo "HTTP 502: Bad Gateway" >&2; exit 1; }
    cat "$FAKE_RELEASES/${2##*/}" 2>/dev/null || { echo "gh: Not Found (HTTP 404)" >&2; exit 1; } ;;
  *) echo "fake gh: unexpected: $*" >&2; exit 2 ;;
esac
EOF
chmod +x "$scratch/bin/gh"
export PATH="$scratch/bin:$PATH" FAKE_RELEASES="$scratch/releases" GH_REPO=test/repo RELEASE_FLOOR=0.0.0

publish() {
  local v="${1#v}"
  printf '%s\n' vis-python-runtime-{linux-x64,linux-arm64,darwin-arm64,darwin-x64}-"$v".tar.gz \
    vis-python-runtime.jar vis-python-runtime-api-docs-"$v".zip vis-python-runtime-"$v"-javadoc.jar > "$scratch/releases/$1"
}
setup() {
  rm -rf "$scratch/remote.git" "$scratch/work" "$scratch/releases"/*
  git init --quiet --bare -b main "$scratch/remote.git"
  g clone --quiet "$scratch/remote.git" "$scratch/work" 2>/dev/null
  cd "$scratch/work"
  echo 0.1.0 > VIS_PYTHON_VERSION; mkdir -p src test native .github/actions
  echo a > src/a; echo t > test/t; echo r > README.md; echo n > native/README.md
  g add -A; g commit --quiet -m init; g tag v0.1.0; g push --quiet origin main v0.1.0
  publish v0.1.0
}
# plan EXPECTED_EXIT EXPECTED_OUTPUT MESSAGE
plan() {
  local rc=0
  (cd "$scratch/work" && GITHUB_OUTPUT="$scratch/out" "$script" origin) 2>"$scratch/err" >/dev/null || rc=$?
  local got; got="$(cat "$scratch/out" 2>/dev/null || true)"; rm -f "$scratch/out"
  [[ "$rc" == "$1" ]] || fail "$3: exit $rc, expected $1"
  [[ "$got" == "$2" ]] || fail "$3: output '$got', expected '$2'"
}
push() { echo "$2" > "$1"; g add -A; g commit --quiet -m "$1"; g push --quiet origin HEAD:main; }
sync() { git checkout --quiet main; g fetch --quiet --prune origin "+refs/tags/*:refs/tags/*"; g reset --quiet --hard origin/main; }
remote() { git -C "$scratch/remote.git" "$@"; }
# Record a failed build of a tag, as release.yml does.
failed_build() { g -C "$scratch/remote.git" notes --ref=release-attempts append -m "$1 2026-01-01T00:00:00Z" "$1^{commit}"; }
side_tag() { git checkout --quiet --detach; echo "$1" > "src/side$1"; g add -A; g commit --quiet -m side
  g tag "$1"; g push --quiet origin "$1"; git checkout --quiet main; }

setup
plan 0 "" "no change"
rm "$scratch/releases/v0.1.0"; plan 0 "tag=v0.1.0" "a missing release must be built again"
publish v0.1.0; sed -i.bak '$d' "$scratch/releases/v0.1.0"; plan 0 "tag=v0.1.0" "a missing asset must build the release again"
[[ "$("${script%/*}/release-complete.sh" v0.1.0)" == vis-python-runtime-0.1.0-javadoc.jar ]] || fail "the check must name the missing asset"
expected_names() { "${script%/*}/release-complete.sh" --expected "$1" | tr '\n' ' '; }
[[ "$(expected_names v0.5.64)" != *windows-arm64* ]] || fail "a release before 0.5.65 must not need a windows-arm64 archive"
[[ "$(expected_names v0.5.65)" == *vis-python-runtime-windows-arm64-0.5.65.tar.gz* ]] || fail "0.5.65 must need a windows-arm64 archive"
[[ "$(expected_names v0.5.100)" == *vis-python-runtime-windows-arm64-0.5.100.tar.gz* ]] || fail "versions compare by number"
[[ "$(expected_names v0.5.66)" != *windows-x64* ]] || fail "a release before 0.5.67 must not need a windows-x64 archive"
[[ "$(expected_names v0.5.67)" == *vis-python-runtime-windows-x64-0.5.67.tar.gz* ]] || fail "0.5.67 must need a windows-x64 archive"
[[ "$(expected_names v0.5.67)" == *vis-python-runtime-darwin-x64-0.5.67.tar.gz* ]] || fail "0.5.67 must need a darwin-x64 archive"
[[ "$(expected_names v0.5.68)" != *darwin-x64* ]] || fail "a release after 0.5.67 must not need a darwin-x64 archive"
failed_build v0.1.0; failed_build v0.1.0
plan 0 "tag=v0.1.0" "two failed builds must allow another attempt"
failed_build v0.1.0
plan 0 "" "after three failed builds a person must run the release"
FAKE_ACTIVE=1 plan 0 "" "a running release workflow must stop the plan"
FAKE_API_ERROR=1 plan 1 "" "a GitHub API error must fail"
publish v0.1.0

push test/t t2; plan 0 "" "a test change must not release"
push README.md r2; plan 0 "" "a root README change must not release"
push native/README.md n2; plan 0 "" "a native README change must not release"
mkdir -p scripts; push scripts/release-complete.sh x; plan 0 "" "a change to the completion check must not release"
mkdir -p resources/tla/runtime .github/workflows
push resources/tla/runtime/Example.tla x; plan 0 "" "a model change must not release"
push scripts/check-tla x; plan 0 "" "a model runner change must not release"
push .github/workflows/tla.yml x; plan 0 "" "a model workflow change must not release"

push src/a b
FAKE_CI=completed/failure plan 0 "" "failed CI must not release"
FAKE_CI=in_progress/ plan 0 "" "running CI must not release"
FAKE_CI="" plan 0 "" "missing CI must not release"
plan 0 "tag=v0.1.1" "a product change must release the next patch"
[[ "$(remote show main:VIS_PYTHON_VERSION)" == 0.1.1 ]] || fail "the bump commit must reach main"
[[ "$(remote rev-parse 'v0.1.1^{commit}')" == "$(remote rev-parse main)" ]] || fail "the tag must point at the bump commit"
plan 0 "tag=v0.1.1" "a tag without a release must be built again"
publish v0.1.1; plan 0 "" "a complete release needs nothing"

sync; push .github/actions/a x; plan 0 "tag=v0.1.2" "a change to the build actions must release"
publish v0.1.2

sync; echo 0.2.0 > VIS_PYTHON_VERSION; push src/a c
plan 0 "tag=v0.2.0" "a person-set version must release as is"
[[ "$(remote rev-parse 'v0.2.0^{commit}')" == "$(remote rev-parse main)" ]] || fail "a person-set version must not get a bump commit"
publish v0.2.0
rm "$scratch/releases/v0.1.2"; plan 0 "tag=v0.1.2" "a newer complete release must not hide an older incomplete one"
sync; push src/a c2; plan 0 "tag=v0.2.1" "a new change must release before a repair"
publish v0.2.1
plan 0 "tag=v0.1.2" "the repair must follow"
publish v0.1.2

sync; echo 0.1.9 > VIS_PYTHON_VERSION; push src/a d
plan 1 "" "a version before the highest tag must fail"
echo 0.01.0 > VIS_PYTHON_VERSION; push src/a d2
plan 1 "" "a version with a leading zero must fail"
echo 0.3.9223372036854775807 > VIS_PYTHON_VERSION; push src/a d3
plan 1 "" "a version part with more than nine digits must fail"
echo 0.2.999999999 > VIS_PYTHON_VERSION; push src/a d4
g tag v0.2.999999999 HEAD; g push --quiet origin v0.2.999999999; publish v0.2.999999999
echo 0.2.999999999 > VIS_PYTHON_VERSION; push src/a d5
plan 1 "" "a bump past nine digits must fail before a push"
remote rev-parse -q --verify refs/tags/v0.2.1000000000 >/dev/null && fail "a bump past nine digits must push no tag"
rm "$scratch/releases/v0.2.999999999"
plan 0 "tag=v0.2.999999999" "a version error of the tip must not block a repair"
g push --quiet origin :refs/tags/v0.2.999999999
echo 0.1.0 > VIS_PYTHON_VERSION; push src/a e
plan 0 "tag=v0.2.2" "a reset to an old tagged version must release after the highest tag"
publish v0.2.2

sync; side_tag v0.2.3; push src/a f
plan 0 "tag=v0.2.4" "the bump must skip a tag outside main"
publish v0.2.4

sync; g tag v0.2.9 HEAD; g push --quiet origin v0.2.9; push src/a g
plan 0 "tag=v0.2.10" "a tag that does not match its version file must not block releases"
publish v0.2.10

# A remote that refuses the push: no tag may stay behind.
sync; push src/a h
printf '#!/bin/sh\nexit 1\n' > "$scratch/remote.git/hooks/pre-receive"; chmod +x "$scratch/remote.git/hooks/pre-receive"
plan 1 "" "a refused push must fail"
rm "$scratch/releases/v0.2.10"
plan 0 "tag=v0.2.10" "a refused push must not block a repair"
publish v0.2.10
remote rev-parse -q --verify refs/tags/v0.2.11 >/dev/null && fail "an atomic push must not leave the tag"
rm "$scratch/remote.git/hooks/pre-receive"

# main moves while the plan runs: the newer commit gets its own release.
git checkout --quiet --detach; echo i > src/other; g add -A; g commit --quiet -m other
g push --quiet origin HEAD:refs/heads/other; git checkout --quiet main
cat > "$scratch/remote.git/hooks/pre-receive" <<'EOF'
#!/bin/sh
env -u GIT_QUARANTINE_PATH git update-ref refs/heads/main refs/heads/other
exit 1
EOF
chmod +x "$scratch/remote.git/hooks/pre-receive"
plan 0 "" "a moved main must skip"
remote rev-parse -q --verify refs/tags/v0.2.11 >/dev/null && fail "a moved main must not get the tag"

echo "plan-release: all checks passed"
