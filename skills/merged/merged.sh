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
#      On a linked worktree the cleanup removes that worktree instead of switching
#      it (its base is usually open in the main checkout, and git refuses to open a
#      branch twice): see remove_worktree. It STOPs, removing nothing, if the
#      worktree holds work. Only the worktree the script was run on, never others.
#      Ignored files that are not known build output get a CHECK instead: they are
#      listed with a key, and the caller looks at them and runs again with that key.
#   2. cross-box sync: ALWAYS run sync-box.sh (sibling of this file) after a
#      successful cleanup, including the already-on-default case. It deploys the
#      other box's default branch, whatever the PR's base was. Whether a repo
#      is a box repo is decided only by sync-box.sh, never by the caller.
#
# Usage:  merged.sh [--ignored-ok <key>]... [<repo-dir>...]
#   --ignored-ok  the key of a CHECK: "I looked at these ignored files; they can go".
#                 It stops matching when any of the files changes.
# Prints per-repo RESULT:/STOP:/CHECK: lines and a final SUMMARY line. Exits
# non-zero if any repo hit a STOP or a CHECK.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SYNC="$HERE/sync-box.sh"

ignored_ok=" "
while [ $# -gt 0 ]; do
  case "$1" in
    --ignored-ok) [ $# -ge 2 ] || { echo "STOP: --ignored-ok needs a key"; exit 2; }
      ignored_ok+="$2 "; shift 2 ;;
    -*) echo "STOP: unknown option $1"; exit 2 ;;
    *) break ;;
  esac
done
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

leftover() { # <dir> <status code> <path>: may this path go with its worktree?
  case "$2" in '??'|'!!') ;; *) return 1 ;; esac
  # Links to what other checkouts share. A link to a directory shows up as
  # untracked, because an ignore rule like "node_modules/" only matches directories.
  if [ -L "$1/$3" ]; then
    case "$(basename "$3")" in node_modules|WRFrontiersDB-Data) return 0 ;; esac
  fi
  [ "$2" = '!!' ] || return 1
  # Rebuildable output, so common that nobody has to look at it. The trailing
  # slash limits these to directories.
  case "/$3" in
    */.venv/*|*.egg-info/*) return 0 ;;
    */.astro/*|*/__pycache__/*|*/.pytest_cache/*|*/.ruff_cache/*|*/public/slug_map.json) return 0 ;;
  esac
  return 1
}

held_work() { # <checkout>: print whatever would be lost with it; no output = nothing
  local dir="$1" out line path recorded
  # Ignored files count too: `git worktree remove` deletes them without asking.
  # A failing status looks like a clean one, so its exit code decides.
  if ! out=$(git -C "$dir" -c core.quotePath=false status --porcelain --untracked-files=all --ignored=matching \
      --no-renames --ignore-submodules=none 2>&1); then
    echo "git status failed in $dir: $out"
    return
  fi
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    leftover "$dir" "${line:0:2}" "${line:3}" || echo "$line"
  done <<<"$out"
  # Checkouts inside this one: its own submodules are searched the same way, and
  # must have no commits of their own; anything else is somebody's work.
  while IFS= read -r path; do
    path="${path%/.git}"
    recorded=$(git -C "$dir" ls-files -s -- "$path" | awk '$1 == 160000 { print $2 }')
    if [ -z "$recorded" ]; then
      echo "nested checkout: $path"
      continue
    fi
    held_work "$dir/$path" | sed "s#^#in submodule $path: #"
    if [ -n "$(git -C "$dir/$path" rev-list --max-count=1 HEAD --branches \
         --not --remotes "$recorded" 2>&1)" ] \
      || git -C "$dir/$path" rev-parse -q --verify refs/stash >/dev/null; then
      echo "in submodule $path: commits or stashes that are on no remote"
    fi
  done < <(cd "$dir" && find . -mindepth 2 -name .git -prune -printf '%P\n')
}

ignored_path() { # <held_work "!!" line>: its path in the worktree
  local line="$1" dir=""
  while [[ "$line" == "in submodule "* ]]; do
    line="${line#in submodule }"
    dir+="${line%%: *}/"
    line="${line#*: }"
  done
  line="${line#'!! '}"
  # git puts a name with a space in quotes. One it also escapes stays as it is.
  case "$line" in *\\*) ;; \"*\") line="${line#\"}"; line="${line%\"}" ;; esac
  printf '%s' "$dir$line"
}

check_ignored() { # <worktree> <ignored lines>: 0 if the caller approved exactly these
  local wt="$1" line path key files
  while IFS= read -r line; do
    path="$wt/$(ignored_path "$line")"
    # Not found: a name with quotes or control characters, which git escapes.
    [ -e "$path" ] || [ -L "$path" ] \
      || { echo "STOP: cannot check the ignored file $line in $wt. Nothing removed."; return 1; }
  done <<<"$2"
  key=$(while IFS= read -r line; do
      find "$wt/$(ignored_path "$line")" -printf '%p %y %s %T@ %l\n' 2>&1
    done <<<"$2" | LC_ALL=C sort | sha256sum | cut -c1-12)
  [[ "$ignored_ok" != *" $key "* ]] || return 0
  echo "CHECK: removing worktree $wt also deletes these ignored files. Nothing removed yet:"
  while IFS= read -r line; do
    path="$wt/$(ignored_path "$line")"
    files=$(find "$path" ! -type d 2>/dev/null | wc -l)
    echo "  ${line/'!! '/} ($files file(s), $(du -sh "$path" 2>/dev/null | cut -f1))"
  done <<<"$2"
  echo "CHECK: look at them. If they can all go, run again with: --ignored-ok $key $wt"
  return 1
}

remove_worktree() { # <worktree> <main checkout> <branch> <base> <PR head>
  local wt="$1" main="$2" branch="$3" base="$4" head="$5" held ignored open
  # Squash merges leave the branch out of the base's history, so compare with the
  # commit the PR was merged at. Being behind it is fine.
  if [ "$(git rev-parse HEAD)" != "$head" ]; then
    git cat-file -e "$head^{commit}" 2>/dev/null || git fetch -q origin "$head" 2>/dev/null
    if ! git merge-base --is-ancestor HEAD "$head" 2>/dev/null; then
      echo "STOP: '$branch' has commits that were not in the merged PR (its head: ${head:-unknown}). Nothing removed."
      return 1
    fi
  fi
  held=$(held_work "$wt")
  ignored=$(grep -E '^(in submodule [^:]+: )*!! ' <<<"$held")
  held=$(grep -vE '^(in submodule [^:]+: )*!! ' <<<"$held")
  if [ -n "$held" ]; then
    echo "STOP: worktree $wt holds work that removing it would lose. Nothing removed:"
    head -20 <<<"$held" | sed 's/^/  /'
    [ "$(wc -l <<<"$held")" -le 20 ] || echo "  ... $(wc -l <<<"$held") in total"
    return 1
  fi

  [ -z "$ignored" ] || check_ignored "$wt" "$ignored" || return 1

  cd "$main" || { echo "STOP: cannot enter the main checkout $main"; return 1; }
  # --force: git otherwise refuses over the leftovers and over submodules, both
  # checked above. It still refuses a locked worktree. Links go as links.
  git worktree remove --force "$wt" \
    || { echo "STOP: could not remove the worktree $wt"; return 1; }
  git branch -D "$branch" >/dev/null \
    || { echo "STOP: worktree removed, but could not delete '$branch'"; return 1; }

  if git show-ref --verify --quiet "refs/heads/$base"; then
    open=$(git for-each-ref --format='%(worktreepath)' "refs/heads/$base")
    if [ -n "$open" ]; then
      echo "note: $base is checked out in $open; not updated there"
    elif ! git fetch -q origin "$base:$base"; then
      echo "note: local $base could not be fast-forwarded; left as is"
    fi
  fi
  echo "RESULT: merged '$branch' cleaned; its worktree $wt is removed"
  echo "note: continue in the main checkout: $main"
}

cleanup() { # <main checkout>, run in the repo dir; prints RESULT:/STOP:, returns 1 on STOP
  local default current state base head pr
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
  pr=$(gh pr view "$current" --json state,baseRefName,headRefOid \
    -q '.state + " " + .baseRefName + " " + .headRefOid' 2>/dev/null) || pr=NONE
  read -r state base head <<<"$pr"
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
  # From the main checkout: fetching inside a worktree with a broken submodule fails.
  git -C "$1" fetch --prune -q || { echo "STOP: fetch failed"; return 1; }
  if ! git show-ref --verify --quiet "refs/remotes/origin/$base"; then
    echo "note: the PR's base '$base' is no longer on origin; using $default"
    base="$default"
  fi
  if [ "$(pwd)" != "$1" ]; then
    remove_worktree "$(pwd)" "$1" "$current" "$base" "$head"; return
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
  # The main checkout is the dir itself, unless the dir is a linked worktree.
  main="$dir"
  if [ "$(git -C "$dir" rev-parse --path-format=absolute --git-dir)" \
    != "$(git -C "$dir" rev-parse --path-format=absolute --git-common-dir)" ]; then
    main="$(git -C "$dir" worktree list --porcelain | sed -n '1s/^worktree //p')"
  fi
  if ! (cd "$dir" && cleanup "$main"); then
    echo "(cross-box sync skipped: cleanup stopped)"
    stops=$((stops+1))
    continue
  fi
  # A removed worktree may have been our working folder: sync from the main checkout.
  removed=0
  [ -d "$dir" ] || { removed=1; dir="$main"; }
  if ! (cd "$dir" && "$SYNC" "$dir"); then
    stops=$((stops+1))
    [ "$removed" = 0 ] || echo "note: the worktree is already gone; to retry only the sync: $SYNC $dir"
  fi
done

if [ "$stops" -gt 0 ]; then
  echo "SUMMARY: $stops of $# repo(s) not finished; see the STOP/CHECK lines above."
  exit 1
fi
echo "SUMMARY: all $# repo(s) cleaned and synced."
