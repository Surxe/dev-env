#!/usr/bin/env bash
#
# merged.sh — post-merge cleanup for the /merged skill, one or more repos.
#
# For each repo (default: git toplevel of cwd):
#   1. cleanup: switch to the branch the PR merged into (its base, which may be
#      a long-lived project branch; the default branch if the base is gone from
#      origin), fetch --prune, pull --ff-only, and delete the merged feature
#      branch. A branch is only deleted when GitHub reports its PR MERGED;
#      otherwise STOP for that repo (nothing deleted).
#      Already on the default branch, or on a branch without a PR of its own
#      that PRs have merged into -> just fetch + pull. Either way, then
#      re-checkout the repo's vendored submodules (sync-box.sh --list-submodules)
#      at the commits the pulled HEAD records, so a stale submodule checkout
#      doesn't show up as a tracked change later.
#   2. cross-box sync: ALWAYS run sync-box.sh (sibling of this file) after a
#      successful cleanup, including the already-on-default case. It deploys the
#      other box's default branch, whatever the PR's base was. Whether a repo
#      is a box repo is decided only by sync-box.sh, never by the caller.
#
# Usage:  merged.sh [<repo-dir>...]
# Prints per-repo RESULT:/STOP: lines and a final SUMMARY line. Exits non-zero if
# any repo hit a STOP.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SYNC="$HERE/sync-box.sh"

[ $# -gt 0 ] || set -- "$(git rev-parse --show-toplevel 2>/dev/null || pwd)"

sync_submodules() { # run in the repo dir after a pull; prints "note:" lines, never fails
  local p sd
  for p in $("$SYNC" --list-submodules "$(pwd)"); do
    sd="$p"
    if [ -n "$(git -C "$sd" status --porcelain --untracked-files=no 2>/dev/null)" ]; then
      echo "note: $p has uncommitted changes inside the submodule; left as is"
    elif [ -e "$sd/.git" ] && [ -z "$(git -C "$sd" branch -r --contains HEAD 2>/dev/null)" ]; then
      echo "note: $p is at $(git -C "$sd" rev-parse --short HEAD), on no remote branch (local submodule work?); left as is"
    elif git submodule update --init -q -- "$p"; then
      echo "note: $p at recorded commit $(git -C "$sd" rev-parse --short HEAD)"
    else
      echo "note: submodule update failed for $p"
    fi
  done
}

pull_only() { # nothing to clean: update the current branch
  git fetch --prune -q && git pull --ff-only -q \
    || { echo "STOP: fetch/pull on $1 failed"; return 1; }
  sync_submodules
  echo "RESULT: already on $1, pulled; nothing to clean"
}

cleanup() { # run in the repo dir; prints RESULT:/STOP:, returns 1 on STOP
  local default current state base pr
  default=$(git symbolic-ref --quiet refs/remotes/origin/HEAD 2>/dev/null \
    | sed 's#^refs/remotes/origin/##')
  [ -n "${default:-}" ] || default=$(gh repo view --json defaultBranchRef \
    -q .defaultBranchRef.name 2>/dev/null)
  [ -n "${default:-}" ] || { echo "STOP: cannot determine the default branch"; return 1; }
  current=$(git branch --show-current)

  if [ "$current" = "$default" ]; then
    pull_only "$current"; return
  fi

  # Merge gate — never delete unmerged local work.
  pr=$(gh pr view "$current" --json state,baseRefName \
    -q '.state + " " + .baseRefName' 2>/dev/null) || pr=NONE
  read -r state base <<<"$pr"
  # A re-run after landing on a non-default base: it has no PR of its own, but
  # PRs have merged into it.
  if [ "$state" = "NONE" ] && [ -n "$current" ] \
    && [ -n "$(gh pr list --base "$current" --state merged --limit 1 \
         --json number -q '.[].number' 2>/dev/null)" ]; then
    pull_only "$current"; return
  fi
  if [ "$state" != "MERGED" ]; then
    echo "STOP: PR for '$current' is '$state' (need MERGED). Not deleting."
    return 1
  fi

  # -D (not -d): the merge is gated via GitHub above, and -d would wrongly
  # refuse after a squash merge. --prune drops the auto-deleted remote ref.
  git fetch --prune -q || { echo "STOP: fetch failed"; return 1; }
  if ! git show-ref --verify --quiet "refs/remotes/origin/$base"; then
    echo "note: the PR's base '$base' is no longer on origin; using $default"
    base="$default"
  fi
  git switch -q "$base" && git pull --ff-only -q origin "$base" \
    || { echo "STOP: could not switch to / pull $base"; return 1; }
  sync_submodules
  git branch -D "$current" >/dev/null || { echo "STOP: could not delete '$current'"; return 1; }
  echo "RESULT: merged '$current' cleaned; now on $base, up to date"
}

stops=0
for repo in "$@"; do
  dir="$(cd "$repo" 2>/dev/null && git rev-parse --show-toplevel 2>/dev/null)" \
    || { echo "== $repo"; echo "STOP: not a git repo"; stops=$((stops+1)); continue; }
  echo "== $(basename "$dir")"
  if ! (cd "$dir" && cleanup); then
    echo "(cross-box sync skipped: cleanup stopped)"
    stops=$((stops+1))
    continue
  fi
  "$SYNC" "$dir" || stops=$((stops+1))
done

if [ "$stops" -gt 0 ]; then
  echo "SUMMARY: $stops STOP(s) across $# repo(s); see the STOP lines above."
  exit 1
fi
echo "SUMMARY: all $# repo(s) cleaned and synced."
