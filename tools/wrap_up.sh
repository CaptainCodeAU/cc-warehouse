#!/usr/bin/env bash
# The mechanical half of /wrap-up, so a close is 3 calls and not 20 (#9217).
#   tools/wrap_up.sh facts        the last sessions, what this one touched, release, plugin
#   tools/wrap_up.sh gates REF    ruff, pyright and the 4 shards, side by side
#   tools/wrap_up.sh scan REF     the leak scans of everything since REF, each control first
# It changes nothing in the repo. Why each check is as it is: docs/wrap-up-notes.md.
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
SID="${CLAUDE_SESSION_ID:-${CLAUDE_CODE_SESSION_ID:-}}"
MAIN=$(git worktree list --porcelain 2>/dev/null | sed -n '1s/^worktree //p'); MAIN=${MAIN:-$PWD}

last() {
  local slug f n id short
  slug=$(printf '%s' "$MAIN" | sed 's/[^a-zA-Z0-9]/-/g')
  [ -n "$SID" ] || echo "no session id: this session's own transcript is not skipped"
  find "$HOME/.claude/projects" -maxdepth 2 -name '*.jsonl' \
    \( -path "*/$slug/*" -o -path "*/$slug--worktree-*/*" \) 2>/dev/null |
  while IFS= read -r f; do printf '%s %s\n' "$(date -r "$f" +%s)" "$f"; done |
  sort -rn | cut -d' ' -f2- | while IFS= read -r f; do
    [ -n "$SID" ] && case "$f" in *"$SID"*) continue;; esac
    n=$(wc -l < "$f" | tr -d ' '); [ "$n" -lt 50 ] && continue   # stubs
    id=$(basename "$f" .jsonl); short=$(printf '%s' "$id" | cut -c1-8)
    printf '%s  lines=%-6s wrap-up=%s session-end=%s entry=%s  %s\n' "$short" "$n" \
      "$(grep -cE '"content":"<command-(message|name)>/?wrap-up</command-' "$f")" \
      "$(grep -cE '"content":"<command-(message|name)>/?session-end</command-' "$f")" \
      "$(ls "$MAIN-isolinear"/captains-log/*/*-"$short".md >/dev/null 2>&1 && echo yes || echo no)" \
      "$(date -r "$f" '+%F %R')"
  done | sed -n 1,3p
}

start() {
  local t="" d r ref="NOT MEASURED"
  [ -n "$SID" ] && t=$(find "$HOME/.claude/projects" -maxdepth 2 -name "$SID.jsonl" \
    -exec grep -o -m1 '"timestamp":"[^"]*"' {} + 2>/dev/null |
    sed -n '1{s/.*"timestamp":"//;s/"$//;p;}')
  if [ -n "$t" ]; then
    for d in "$PWD" "$MAIN"; do   # a worktree made after the session began has a shorter reflog
      r=$(git -C "$d" rev-parse --verify "HEAD@{$t}" 2>&1) || continue   # never -q: see the notes
      case "$r" in *"only goes back"*) continue;; esac
      ref=$r; break
    done
  fi
  echo "session ${SID:-(no id)} began ${t:-(no transcript found)}; SESSION_START_REF=$ref"
}

touched() {
  local ref=$1 up='@{u}'
  git rev-parse -q --verify '@{u}' >/dev/null || up=origin/master
  echo "-- not committed (a change you do not know is a STOP):"; git status --short
  echo "-- not pushed:"; git log --oneline "$up..HEAD"
  [ "$ref" = "NOT MEASURED" ] && { echo "-- start NOT MEASURED: use $up, and call it a guess"; return; }
  echo "-- since this session began, other sessions' commits too:"
  git log --format='%h %s [%(trailers:key=C-Sess-Id,valueonly,separator=%x2C)]' "$ref..HEAD"
  echo "-- files:"; git diff --name-only "$ref...HEAD"
}

release() {
  local version tag floor newest
  version=$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml)
  tag=$(git ls-remote --tags origin "refs/tags/v$version" 2>/dev/null)
  echo "version $version: ${tag:+its tag is pushed}${tag:-NO PUSHED TAG v$version}" | sed 's/pushed[0-9a-f].*/pushed/'
  newest=$(git tag -l 'v*' --sort=-v:refname | sed -n 1p)
  floor=$(sed -n 's/^CCW_MIN_VERSION="\(.*\)".*/\1/p' "${CCW_INSTALLER:-$HOME/CODE/Scaffoldings/fifty-shades-of-dotfiles/install.sh}" 2>/dev/null)
  echo "roll-out: the installer pins ${floor:-NOT MEASURED}, newest release ${newest:-none}"
  uv run python3 "$HERE/live_plugin_check.py"
}

facts() {
  local began
  echo "== the last sessions"; last
  echo "== this session"; began=$(start); echo "$began"; touched "${began##*SESSION_START_REF=}"
  echo "== release"; release
}

gates() {
  local ref=$1 out i bad=0
  if [ -z "$(git status --porcelain)" ] && [ "$(git rev-list --count "$ref..HEAD")" = 0 ]; then
    echo "gates: NOT APPLICABLE, nothing changed since $ref"; return 0
  fi
  out=$(mktemp -d "${TMPDIR:-/tmp}/wrap-up.XXXXXX")
  tr-run -- uv run ruff check --also uv run pyright > "$out/checks" 2>&1 & echo $! > "$out/pids"
  for i in 1 2 3 4; do
    tr-run -- uv run pytest -q tests/ --shard "$i/4" > "$out/shard-$i" 2>&1 & echo $! >> "$out/pids"
  done
  while IFS= read -r i; do wait "$i" || bad=1; done < "$out/pids"
  for i in checks shard-1 shard-2 shard-3 shard-4; do
    echo "$i: $(grep -E 'suite [0-9]+ of|[0-9]+ (passed|failed)|refused|not now' "$out/$i" | cut -c1-160)"
  done
  if [ $bad = 0 ]; then echo "gates: green, all 4 shards and both checks"
  else echo "gates: NOT green; read $out"; fi
  return $bad
}

scan() {
  local ref=$1 count token rc bad=0
  git-leak-scan --control || bad=1
  count=$(git rev-list --count "$ref..HEAD") || return 1
  if [ "$count" = 0 ]; then echo "scan: NOT APPLICABLE, 0 commits since $ref"; return $bad; fi
  git-leak-scan --since "$ref" || bad=1
  # Commit messages are in no diff. The token must be RANDOM: a typed one never fires.
  token="ghp_$(uv run --no-project python3 -c 'import secrets,string;print("".join(secrets.choice(string.ascii_letters+string.digits) for _ in range(36)))')"
  printf 'token %s\n' "$token" | gitleaks stdin --no-banner >/dev/null 2>&1; rc=$?; echo "control rc=$rc (must be 1)"
  [ $rc = 1 ] || bad=1
  git log --format=%B "$ref..HEAD" | gitleaks stdin --no-banner
  [ $? = 0 ] || bad=1
  if [ $bad = 0 ]; then echo "scan: clean, $count commit(s) since $ref"
  else echo "scan: NOT CLEAN or not proved; do not push"; fi
  return $bad
}

case "${1:-}" in
  last|start|facts) "$1" ;;
  gates|scan) [ -n "${2:-}" ] || { echo "$1 needs the ref that facts printed" >&2; exit 2; }; "$1" "$2" ;;
  *) sed -n '2,6s/^# \{0,1\}//p' "$0"; exit 2 ;;
esac
