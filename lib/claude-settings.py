#!/usr/bin/env python3
"""claude-settings.py — merge-only, idempotent edits to a Claude Code settings.json.

Shared by dev-env's deploy engine (lib/deploy-claude.sh) and the machine repos'
installers, so every step that wires a key or hook into settings.json goes through
one load/modify/write path instead of its own inline copy.

A missing file starts from {}. A file that does not parse as a JSON object is an
ERROR and is left untouched — never silently replaced with just the one key. The
write is atomic (temp file in the same dir + os.replace) and keeps the file mode.

Dependency-free (Python stdlib only).

Hooks are normally DECLARED rather than added one by one: a repo that owns hooks
keeps a hooks.json listing them and its installer runs `apply-hooks` on it. Format:

    {"hooks": [
        {"event": "SessionStart", "command": "...", "why": "free text, ignored"},
        {"event": "PreToolUse", "matcher": "Bash", "command": "..."}
    ]}

`apply-hooks` is additive like `add-hook` (a hook already wired with that exact
command is left alone; nothing is pruned), and validates the whole list before
touching the file.

Permission rules are declared the same way, in a permissions.json applied with
`apply-permissions`. LIST is one of allow, ask, deny:

    {"permissions": [
        {"list": "deny", "rule": "Read(~/.netrc)", "why": "free text, ignored"}
    ]}

Also additive: a rule already in its list is left alone, rules and other keys under
"permissions" that are not declared here are kept, and nothing is pruned (so a rule
removed from the declaration must be removed from settings.json by hand).

Usage:
    claude-settings.py --file PATH set KEY JSON_VALUE
    claude-settings.py --file PATH add-hook EVENT COMMAND [--matcher M]
    claude-settings.py --file PATH apply-hooks HOOKS_JSON
    claude-settings.py --file PATH apply-permissions PERMISSIONS_JSON
    claude-settings.py --selftest
"""

import argparse
import json
import os
import sys
import tempfile


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(text)
    except ValueError as e:
        sys.exit("claude-settings: %s is not valid JSON (%s) — not modifying" % (path, e))
    if not isinstance(data, dict):
        sys.exit("claude-settings: %s is not a JSON object — not modifying" % path)
    return data


def save(path, data):
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".settings.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2) + "\n")
        try:
            os.chmod(tmp, os.stat(path).st_mode & 0o7777)
        except FileNotFoundError:
            os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def set_key(data, key, value):
    data[key] = value


def add_hook(data, event, cmd, matcher=None):
    """Append a command hook to EVENT unless that exact command is already wired
    (under any matcher). MATCHER, when given, scopes the new group (tool events)."""
    groups = data.setdefault("hooks", {}).setdefault(event, [])
    present = any(
        isinstance(g, dict) and any(
            isinstance(h, dict) and h.get("command") == cmd for h in g.get("hooks", [])
        )
        for g in groups
    )
    if not present:
        group = {"hooks": [{"type": "command", "command": cmd}]}
        if matcher is not None:
            group = {"matcher": matcher, **group}
        groups.append(group)


def _load_declared(path, key, required, optional, what):
    """Parse a declared {KEY: [entry, ...]} file and check every entry: REQUIRED keys are
    non-empty strings, OPTIONAL ones strings, no others. Exits (settings untouched) on error."""
    try:
        with open(path, encoding="utf-8") as f:
            decl = json.load(f)
    except (OSError, ValueError) as e:
        sys.exit("claude-settings: cannot read %s list %s (%s)" % (what, path, e))
    entries = decl.get(key) if isinstance(decl, dict) else None
    if not isinstance(entries, list):
        sys.exit("claude-settings: %s must be an object with a \"%s\" list" % (path, key))
    for i, e in enumerate(entries):
        ok = (isinstance(e, dict)
              and all(isinstance(e.get(k), str) and e[k] for k in required)
              and all(isinstance(e.get(k, ""), str) for k in optional)
              and set(e) <= set(required) | set(optional))
        if not ok:
            sys.exit("claude-settings: %s %s[%d] needs string %s (optional %s; no other keys)"
                     % (path, key, i, "+".join(required), ", ".join(optional)))
    return entries


def load_hook_list(path):
    return _load_declared(path, "hooks", ("event", "command"), ("matcher", "why"), "hook")


def load_permission_list(path):
    rules = _load_declared(path, "permissions", ("list", "rule"), ("why",), "permission")
    for i, r in enumerate(rules):
        if r["list"] not in ("allow", "ask", "deny"):
            sys.exit("claude-settings: %s permissions[%d] list must be allow, ask or deny"
                     % (path, i))
    return rules


def apply_hooks(data, hooks):
    for h in hooks:
        add_hook(data, h["event"], h["command"], h.get("matcher"))


def apply_permissions(data, rules):
    for r in rules:
        current = data.setdefault("permissions", {}).setdefault(r["list"], [])
        if r["rule"] not in current:
            current.append(r["rule"])


def selftest():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "settings.json")
        # fresh file, then idempotent re-runs
        for _ in range(2):
            data = load(p)
            set_key(data, "cleanupPeriodDays", 180)
            add_hook(data, "Stop", "x hook")
            save(p, data)
        data = load(p)
        assert data["cleanupPeriodDays"] == 180
        assert len(data["hooks"]["Stop"]) == 1
        # existing keys survive
        data["model"] = "keep"
        save(p, data)
        data = load(p)
        set_key(data, "statusLine", {"type": "command"})
        save(p, data)
        assert load(p)["model"] == "keep"
        # a declared list applies idempotently, with matchers, alongside add-hook
        lst = os.path.join(d, "hooks.json")
        with open(lst, "w") as f:
            json.dump({"hooks": [
                {"event": "Stop", "command": "x hook", "why": "already wired"},
                {"event": "PreToolUse", "matcher": "Bash", "command": "y hook"},
            ]}, f)
        for _ in range(2):
            data = load(p)
            apply_hooks(data, load_hook_list(lst))
            save(p, data)
        data = load(p)
        assert len(data["hooks"]["Stop"]) == 1
        assert data["hooks"]["PreToolUse"] == [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": "y hook"}]}]
        # permission rules merge into existing lists idempotently; other keys survive
        perms = os.path.join(d, "permissions.json")
        with open(perms, "w") as f:
            json.dump({"permissions": [
                {"list": "deny", "rule": "Read(~/.a)", "why": "already there"},
                {"list": "deny", "rule": "Read(~/.b)"},
            ]}, f)
        data["permissions"] = {"defaultMode": "auto", "allow": ["Bash(ls)"],
                               "deny": ["Read(~/.mine)", "Read(~/.a)"]}
        save(p, data)
        for _ in range(2):
            data = load(p)
            apply_permissions(data, load_permission_list(perms))
            save(p, data)
        assert load(p)["permissions"] == {
            "defaultMode": "auto", "allow": ["Bash(ls)"],
            "deny": ["Read(~/.mine)", "Read(~/.a)", "Read(~/.b)"]}
        for bad in ({"list": "block", "rule": "Read(x)"}, {"list": "deny"}):
            with open(perms, "w") as f:
                json.dump({"permissions": [bad]}, f)
            try:
                load_permission_list(perms)
            except SystemExit:
                pass
            else:
                raise AssertionError("malformed permission list was accepted")
        # a malformed list is refused before the settings file is touched
        with open(lst, "w") as f:
            json.dump({"hooks": [{"event": "Stop"}]}, f)
        try:
            load_hook_list(lst)
        except SystemExit:
            pass
        else:
            raise AssertionError("malformed hook list was accepted")
        # a broken file is refused and left as-is
        with open(p, "w") as f:
            f.write("{bad")
        try:
            load(p)
        except SystemExit:
            pass
        else:
            raise AssertionError("broken file was accepted")
        with open(p) as f:
            assert f.read() == "{bad"
    print("claude-settings: self-test passed")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--file")
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="op")
    s = sub.add_parser("set")
    s.add_argument("key")
    s.add_argument("value", help="a JSON value, e.g. 180 or '{\"type\":\"command\"}'")
    h = sub.add_parser("add-hook")
    h.add_argument("event")
    h.add_argument("command")
    h.add_argument("--matcher")
    a = sub.add_parser("apply-hooks")
    a.add_argument("hooks_json", help="a declared hook list (see module docstring)")
    r = sub.add_parser("apply-permissions")
    r.add_argument("permissions_json", help="a declared rule list (see module docstring)")
    args = ap.parse_args()

    if args.selftest:
        return selftest()
    if not args.file or not args.op:
        ap.error("--file and an operation are required")
    # read the declared list first: a malformed one exits before the settings are loaded
    if args.op == "apply-hooks":
        hooks = load_hook_list(args.hooks_json)
    elif args.op == "apply-permissions":
        rules = load_permission_list(args.permissions_json)
    data = load(args.file)
    if args.op == "set":
        try:
            value = json.loads(args.value)
        except ValueError as e:
            ap.error("value is not valid JSON: %s" % e)
        set_key(data, args.key, value)
    elif args.op == "add-hook":
        add_hook(data, args.event, args.command, args.matcher)
    elif args.op == "apply-hooks":
        apply_hooks(data, hooks)
    else:
        apply_permissions(data, rules)
    save(args.file, data)


if __name__ == "__main__":
    main()
