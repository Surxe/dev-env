---
name: merged
description: >-
  Post-merge cleanup after a /pr is merged on GitHub. Run once Ethan has merged
  the PR: closes the initiating todo, switches the local checkout to the
  branch the PR merged into, fetches and pulls, deletes the now-merged local feature
  branch (run on a linked worktree, it removes that worktree instead of
  switching it), and syncs a merged box repo to the other box (pull over SSH; run
  install.sh on the server only). Merge-gated and idempotent. Use whenever the
  user runs /merged or asks to clean up after a PR merged.
model: sonnet
---

# Post-merge cleanup

The companion to `/pr`. `/pr` opens the PR and leaves the merge to Ethan; this
skill does the local cleanup afterward. It is the same-session follow-up: the PR
is opened and merged within one session, so the initiating todo id (if any) is
known from conversation — no persisted linkage.

**Safe to re-run.** Every step is idempotent, and no branch is deleted unless
GitHub confirms its PR is merged.

This skill is pinned to `sonnet` via frontmatter. Nearly all of it is script-driven
plumbing, but a `CHECK:` (Step 2) asks for a judgment about files that cannot be
brought back, so it is not on the smallest model.

## Cross-box sync

Some repos under `/srv/dev/repos` are "box repos": a merge to them must land on
every box they deploy to. `sync-box.sh` (a sibling of this file) does that — on
each *other* box it checks the clone is safe to deploy into (on its default
branch, no tracked changes, no WRF pipeline run active for pipeline repos),
pulls it, re-checks out its vendored design submodule at the recorded commit
(a submodule that is merely stale doesn't count as a tracked change), syncs its
`.venv` from `requirements.txt` when it has one, and on the
server runs its installer if it has one (workstation installs are left to
Ethan). Repos that aren't box repos, or that deploy only to the box you're on,
are a no-op.

The full policy — which repos, which boxes, which install command — lives
**entirely in the script**, and `merged.sh` runs it for every repo it cleans.
**Never decide yourself whether a repo is a box repo or needs syncing**, and
never report one as synced or skipped except by reading the script's output.

## Auth — same as `/pr`

`gh` is persistently authenticated for `dev` as `Surxe-dev` (via
`~/.config/gh/hosts.yml`), so call `gh` directly — no `GH_TOKEN`. If a `gh` call
fails with an auth error, it is re-persisted from the git credential store:

```
tok=$(sed -n 's#.*://[^:]*:\([^@]*\)@.*#\1#p' ~/.git-credentials)
printf '%s' "$tok" | gh auth login --with-token
```

The secrets guard (`hooks/secrets-guard.py` in dev-env) blocks agents from reading that
file, so do not run this yourself: give Ethan the command to run with the `!` prefix.

If the token is empty or login still fails, stop and tell Ethan.

## Step 1 — Close the initiating todo

If this session's work maps to a todo item, run it done **immediately, no
confirmation**. That mapping can arise several ways:

- the session was initiated with `!todo show <id>`;
- Ethan added the todo item at the start of the session and said to implement it;
- a todo id was referenced along the way as the thing this feature addresses.

Then:

```
todo done <id>
```

If no todo id is in play, skip this step silently. (House rule
`todo-command-no-action` says todo calls are normally Ethan's own logging and not
requests to act — this skill is the explicit exception, because closing the
initiating todo is part of what Ethan asked `/merged` to do.)

## Step 2 — Run `merged.sh` (one turn)

Cleanup and cross-box sync run as **one script call** covering every repo the
user named, so the whole skill is a single tool turn and the sync cannot be
skipped. Do not break it into separate `git`/`gh`/`sync-box.sh` calls. Only a `CHECK:` (below)
takes a second call.

```bash
~/.agents/skills/merged/merged.sh /srv/dev/repos/<repo> [/srv/dev/repos/<repo2> ...]
```

Per repo it switches to the PR's base branch (often the default branch, but it
can be a project branch such as `movement-v1`), fetches/pulls, and deletes the
feature branch only when GitHub reports its PR `MERGED` (`-D`, so squash merges
work); a repo already on its default branch, or on a base that PRs have merged
into, is just pulled.

On a **linked worktree** it removes that worktree and its branch instead of
switching, and leaves the main checkout as it is. Pass the worktree's path, not
the main checkout's. It refuses with a `STOP:` if the worktree holds anything
that would be lost: edits, untracked files, commits that were not in the merged PR,
a nested checkout. Never clear that by removing the files or the worktree yourself.
Common build output (`.venv/`, `*.egg-info/`, `__pycache__/` and the like) goes with
the worktree without a word.

**`CHECK:` — other ignored files.** Nothing was removed yet; the script lists them and
prints a key. Verify them yourself, without asking Ethan:

1. Look at every entry: `ls -la` the folders, and open files whose name doesn't settle
   it. Never open one that may hold a secret (`.env`, keys, tokens).
2. An entry can go if you know that a tool or this session made it and it can be made
   again: caches, logs, build and test output, empty folders.
3. If every entry can go, run the script again for that worktree with the printed
   `--ignored-ok <key>`. The key only fits what was listed: if a file changed since,
   you get a new `CHECK:`.
4. If one entry can't — notes, a `.env` or other local config, data, anything a person
   may have written or that you can't place — stop and ask Ethan about that entry.

Never pass a key without having looked, and say in the report what was deleted.

Then it **always** runs `sync-box.sh` for that repo —
including the already-on-default case; the other box always gets its default
branch, whatever the PR's base. Each repo prints its own `RESULT:`/`STOP:`/`CHECK:`
lines, and the run ends with a `SUMMARY:` line; the exit code is non-zero if
any repo hit a `STOP:` or a `CHECK:`.

On any `STOP:` line, **halt and tell Ethan** what it says — don't delete
anything, retry, or improvise around it (e.g. a server clone on a feature branch
or with local edits is reported, not fixed).

## Step 3 — Report

Briefly state what happened per repo, reading off `merged.sh`'s `RESULT:`/`STOP:`
lines (quote the sync line as printed):
todo closed (with id) if any, now on which branch (the PR's base), feature branch deleted,
tree up to date (or the worktree removed, with the main checkout's path that the
script prints: work continues there, since the old folder is gone; and which ignored
files you let go after a `CHECK:`), and any
cross-box sync done or skipped. If a `STOP:` appeared at any step, report it and
halt. No emojis.
