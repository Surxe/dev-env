#!/usr/bin/env python3
"""secrets-guard.py — Claude Code PreToolUse hook: stop a shell command or file
read that would print a secret by accident.

Reads the hook payload on stdin and denies a Read or Grep of a secret location, and a
shell command (Bash, Monitor) that
  - reads a secret location (secret directories, git credentials, SSH private keys,
    .env files, /proc/<pid>/environ), or
  - is known to dump secrets: printing the environment, `ps` with environments,
    `docker inspect`, `docker compose config`, `systemctl show`.

It is a TRIPWIRE, NOT A WALL (WRFrontiersDB ADR-0022, decisions 4, 5 and 13): it
matches patterns, catches accidents, and is easy to bypass on purpose. Known not to be
seen: a script file that reads a secret itself, code that builds the path, a copy of a
secret under another name.

Harmless work must pass, or the guard gets switched off. So the command is split into
real shell commands first: text that merely MENTIONS a location (a commit message, a
heredoc written to a file, a grep pattern) is not a read. Also allowed: *.example files,
commands that show only metadata (ls, stat, test), using a key or env file without
printing it (ssh -i, docker --env-file), and `systemctl show` / `docker inspect` limited
to harmless named properties.

Wired in hooks.json as a bare executable path, NOT `python3 <path>`: python exits 2 when
the file is missing, which Claude Code reads as "block", so a missing script would block
every command. A missing executable exits 127, which does not block.

permissions.json adds deny rules for the machine-wide secret locations; the tests check
that the two agree. .env files are deliberately NOT in those rules: Claude Code applies
Read rules to Bash file commands as well, so a rule also blocks `ls -l .env` and
`sed -i ... .env`. This hook can tell those apart. Tests: tests/test_secrets_guard.py. Stdlib only.
"""

import json
import posixpath
import re
import sys

# --- secret locations --------------------------------------------------------------

_HOME = r"(?:/home/[^/]+|/root)"
# Matched against the whole normalised path. "(?:/.*)?" = the directory and all below.
SECRET_PATHS = [re.compile(p + r"\Z") for p in (
    r"/etc/(?:home-server|valheim|wrfdb/secrets)(?:/.*)?",
    r"/run/(?:secrets|credentials)(?:/.*)?",
    r"/proc/.+/environ",
    r"/etc/ssh/ssh_host_[^/]*_key",
    _HOME + r"/\.ssh(?:/(?!config\Z|known_hosts|authorized_keys).*)?",
    _HOME + r"/(?:\.git-credentials|\.netrc|\.config/git/credentials)",
    _HOME + r"/\.config/gh(?:/(?!config\.yml\Z).*)?",
    _HOME + r"/(?:\.claude/\.credentials\.json|\.dsh/\.credentials\.yaml)",
    _HOME + r"/\.docker/config\.json",
    _HOME + r"/\.config/(?:deepseek|restic|rea/build-secrets)(?:/.*)?",
    _HOME + r"/\.config/devscaffold/token",
    r"(?:.*/)?(?:\.env(?:[.*].*)?|secrets\.env)",
)]
HARMLESS_SUFFIX = re.compile(r"\.(?:example|sample|template|dist|pub)\}?\Z")   # } ends a {a,b} list
# A recursive content search from one of these walks into the locations above.
BROAD_ROOT = re.compile(r"(?:/|/etc|/proc|/home|%s(?:/\.config)?)\Z" % _HOME)
SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASS|PWD\w|CRED|_PAT\b|AUTH", re.I)

# --- command vocabulary ------------------------------------------------------------

RESERVED = {"if", "then", "else", "elif", "while", "until", "do", "!", "{", "}", "time",
            "done", "fi", "esac"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
INTERPRETERS = re.compile(r"(?:python[\d.]*|node|perl|ruby|php|deno|bun)\Z")
# Never print file contents, whatever path they are given.
METADATA = {"ls", "stat", "test", "[", "[[", "chmod", "chown", "chgrp", "mkdir", "rmdir",
            "rm", "shred", "touch", "file", "du", "df", "readlink", "realpath", "basename",
            "dirname", "echo", "printf", "cd", "pushd", "wc", "tee", "find", "tree",
            "which", "type", "getfacl", "setfacl", "ssh-add", "ssh-keygen", "todo", ":",
            "true", "case", "for", "unset"}
COPIERS = {"cp", "mv", "install", "ln", "rsync", "scp"}
# First positional argument is a pattern or program, not a file.
PATTERN_FIRST = {"grep", "egrep", "fgrep", "zgrep", "rg", "ag", "ack", "sed", "awk",
                 "gawk", "mawk", "jq", "yq"}
GREPS = {"grep", "egrep", "fgrep", "zgrep", "rg", "ag", "ack"}
# Options whose value is a pattern or number (skipped with the option).
PATTERN_OPT_VALUES = {
    "sed": {"-e", "--expression", "-l"},
    "awk": {"-F", "-v"}, "gawk": {"-F", "-v"}, "mawk": {"-F", "-v"},
    "jq": {"--indent"}, "yq": set(),
}
GREP_OPT_VALUES = {"-e", "--regexp", "-m", "-A", "-B", "-C", "-d", "-D", "-t", "-T",
                   "-j", "--type", "--max-count", "--context", "--color"}
# Options that USE a secret file without printing it.
CREDENTIAL_OPTS = {"-i", "--env-file", "--password-file", "--identity-file"}
CREDENTIAL_OPT_CMDS = {"ssh", "scp", "sftp", "rsync", "docker", "podman",
                       "docker-compose", "restic", "ssh-copy-id"}
# Wrappers that run the rest of their arguments: options that take a value, and how many
# positional arguments come before the command.
WRAPPERS = {
    "sudo": ({"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U", "-r", "-t",
              "--user", "--group"}, 0),
    "doas": ({"-u", "-C"}, 0),
    "env": ({"-u", "-C", "--unset", "--chdir"}, 0),
    "timeout": ({"-k", "-s", "--kill-after", "--signal"}, 1),
    "nice": ({"-n"}, 0), "ionice": ({"-c", "-n"}, 0), "nohup": (set(), 0),
    "setsid": (set(), 0), "stdbuf": ({"-i", "-o", "-e"}, 0), "command": (set(), 0),
    "builtin": (set(), 0), "exec": ({"-a"}, 0), "watch": ({"-n", "--interval"}, 0),
    "xargs": ({"-I", "-n", "-P", "-d", "-L", "-s", "-a", "-E"}, 0),
    "runuser": ({"-u", "-g", "-G"}, 0),
}
SSH_OPT_VALUES = {"-" + c for c in "BbcDEeFIiJLlmOopQRSWw"}
DOCKER_GLOBAL_OPTS = {"-H", "--host", "-c", "--context", "--config", "-l", "--log-level"}
COMPOSE_OPTS = {"-f", "--file", "-p", "--project-name", "--env-file", "--profile",
                "--project-directory", "--ansi", "--progress", "--parallel"}
DOCKER_RUN_OPTS = {"-e", "--env", "--env-file", "-u", "--user", "-w", "--workdir", "-v",
                   "--volume", "--mount", "--name", "--network", "--net", "-p", "--publish",
                   "--entrypoint", "-l", "--label", "-h", "--hostname", "--index", "-m",
                   "--memory", "--cpus", "--restart", "--platform", "--pull", "--gpus",
                   "--device", "--tmpfs", "--group-add", "--add-host", "--secret",
                   "--cap-add", "--cap-drop", "--security-opt", "--log-driver", "--log-opt",
                   "--ulimit", "--shm-size", "--pid", "--ipc", "--userns", "--detach-keys"}
# `docker compose config` flags that print names only.
COMPOSE_CONFIG_SAFE = {"-q", "--quiet", "--services", "--volumes", "--images",
                       "--profiles", "--networks", "--hash"}
DOCKER_CONFIG_SAFE = re.compile(
    r"\.Config\.(?:Image|Labels|User|WorkingDir|Hostname|ExposedPorts|Volumes|Healthcheck"
    r"|StopSignal|Tty)\b")
# `systemctl show` properties that carry values from the unit's environment, inline
# credentials or command lines.
SYSTEMD_UNSAFE = re.compile(
    r"(?:Environment|SetCredential\w*|Exec(?:Start|Stop|Reload|Condition)\w*)\Z", re.I)

GH_HINT = "`gh` and `git` use their stored login by themselves."


class Blocked(Exception):
    pass


class Unparseable(Exception):
    pass


# --- shell splitting ---------------------------------------------------------------

class Command:
    def __init__(self):
        self.words = []       # argv, quotes removed; $VARS kept, $(...) -> SUB
        self.reads = []       # targets of `<`
        self.stdin = []       # heredoc bodies and here-strings
        self.piped = False    # stdin comes from the previous command


SUB = "￼"                # stands in for the output of a command substitution


class Parser:
    """Splits shell text into simple commands, in order, including those nested in
    $(...), backticks, <(...) and subshells. Not a full grammar: control-flow words stay
    at the front of the command they precede."""

    def __init__(self, text):
        self.s = text.replace("\\\r\n", "").replace("\r\n", "\n")
        self.i = 0
        self.out = []

    def parse(self):
        self._list(None)
        return self.out

    def _peek(self, lit):
        return self.s.startswith(lit, self.i)

    def _list(self, end):
        s = self.s
        cmd, word, quoted = Command(), None, False
        redirect = None       # operator waiting for its target word
        heredocs = []         # (command, delimiter, strip tabs, expand)

        def end_word():
            nonlocal word, quoted, redirect
            if word is None:
                return
            if redirect is None:
                cmd.words.append(word)
            elif redirect in ("<<", "<<-"):
                heredocs.append((cmd, word, redirect == "<<-", not quoted))
            elif redirect == "<<<":
                cmd.stdin.append(word)
            elif redirect in ("<", "<>"):
                cmd.reads.append(word)
            word, quoted, redirect = None, False, None

        def end_cmd(piped=False):
            nonlocal cmd
            end_word()
            if cmd.words or cmd.reads or cmd.stdin:
                self.out.append(cmd)
            cmd = Command()
            cmd.piped = piped

        while self.i < len(s):
            c = s[self.i]
            if c == "\\":
                if self.i + 1 < len(s) and s[self.i + 1] != "\n":
                    word = (word or "") + s[self.i + 1]
                    quoted = True
                self.i += 2
            elif c == "\n":
                end_cmd()
                self.i += 1
                for target, delim, tabs, expand in heredocs:
                    target.stdin.append(self._heredoc(delim, tabs, expand))
                heredocs.clear()
            elif c in " \t":
                end_word()
                self.i += 1
            elif c == "#" and word is None:
                nl = s.find("\n", self.i)
                self.i = len(s) if nl < 0 else nl
            elif c == "'":
                word = (word or "") + self._until_quote()
                quoted = True
            elif c == '"':
                self.i += 1
                word = (word or "") + self._double('"')
                quoted = True
            elif self._peek("$'"):
                self.i += 1
                word = (word or "") + self._until_quote(escapes=True)
                quoted = True
            elif c == "$" or c == "`":
                word = (word or "") + self._expansion()
            elif self._peek("<(") or self._peek(">("):
                self.i += 2
                self._list(")")
                word = (word or "") + SUB
            elif c in "<>" or self._peek("&>"):
                if word is not None and word.isdigit() and not quoted:
                    word = None               # a file descriptor number
                end_word()
                redirect = re.compile(r"&>>|&>|<<<|<<-|<<|<>|<&|<|>>|>&|>\||>").match(
                    s, self.i).group()
                self.i += len(redirect)
            elif c == end:
                end_cmd()
                self.i += 1
                return
            elif c in ";&|()":
                pipe = c == "|" and not self._peek("||")
                end_cmd(pipe)
                self.i += 2 if s[self.i:self.i + 2] in ("||", "&&", ";;", "|&") else 1
            else:
                word = (word or "") + c
                self.i += 1
        end_cmd()
        if end is not None:
            raise Unparseable("missing " + end)

    def _until_quote(self, escapes=False):
        j = self.i + 1
        while j < len(self.s) and self.s[j] != "'":
            j += 2 if escapes and self.s[j] == "\\" else 1
        if j >= len(self.s):
            raise Unparseable("open quote")
        text, self.i = self.s[self.i + 1:j], j + 1
        return text

    def _double(self, end):
        """Text with double-quote rules, up to END (None: to the end of the input)."""
        buf = []
        while self.i < len(self.s):
            c = self.s[self.i]
            if c == end:
                self.i += 1
                return "".join(buf)
            if c == "\\" and self.i + 1 < len(self.s):
                nxt = self.s[self.i + 1]
                buf.append("" if nxt == "\n" else nxt if nxt in '$`"\\' else c + nxt)
                self.i += 2
            elif c in "$`":
                buf.append(self._expansion())
            else:
                buf.append(c)
                self.i += 1
        if end is not None:
            raise Unparseable("open quote")
        return "".join(buf)

    def _expansion(self):
        if self._peek("$(("):
            depth, j = 0, self.i + 1
            while j < len(self.s):
                depth += {"(": 1, ")": -1}.get(self.s[j], 0)
                j += 1
                if depth == 0:
                    self.i = j
                    return SUB
            raise Unparseable("open arithmetic")
        if self._peek("$("):
            self.i += 2
            self._list(")")
            return SUB
        if self._peek("`"):
            m = re.compile(r"`((?:[^`\\]|\\.)*)`", re.S).match(self.s, self.i)
            if not m:
                raise Unparseable("open backtick")
            self.out.extend(Parser(re.sub(r"\\([`$\\])", r"\1", m.group(1))).parse())
            self.i = m.end()
            return SUB
        if self._peek("${"):
            j = self.s.find("}", self.i)
            if j < 0:
                raise Unparseable("open ${")
            text, self.i = self.s[self.i:j + 1], j + 1
            return text
        self.i += 1
        return "$"

    def _heredoc(self, delim, tabs, expand):
        lines = []
        while self.i < len(self.s):
            nl = self.s.find("\n", self.i)
            nl = len(self.s) if nl < 0 else nl
            line = self.s[self.i:nl]
            if tabs:
                line = line.lstrip("\t")
            if line == delim:
                # leave the newline: it ends whatever follows the heredoc
                self.i = min(nl + 1, len(self.s))
                break
            self.i = min(nl + 1, len(self.s))
            lines.append(line)
        body = "\n".join(lines)
        if expand and ("$(" in body or "`" in body):
            inner = Parser(body)
            inner._double(None)
            self.out.extend(inner.out)
        return body


# --- checks ------------------------------------------------------------------------

def normalise(path, cwd):
    path = re.sub(r"^(?:~(?=/|\Z)|\$HOME\b|\$\{HOME\})", "/home/dev", path)
    path = re.sub(r"^~([a-z_][\w-]*)", r"/home/\1", path)
    if not path.startswith("/"):
        path = posixpath.join(cwd or "/", path)
    return re.sub(r"^//", "/", posixpath.normpath(path))


def is_secret(path, cwd="/"):
    if not path or re.search(r"\s", path):      # prose, not a path
        return False
    path = normalise(path, cwd)
    return (not HARMLESS_SUFFIX.search(path)
            and any(p.match(path) for p in SECRET_PATHS))


def secret_in_word(word, cwd):
    """The secret path a word names: the word itself, or a part of key=path, @path,
    host:path or src:dst."""
    if re.search(r"\s", word):
        return None
    for part in [word] + re.split(r"[=@:,]", word):
        if is_secret(part, cwd):
            return part
    return None


def drop_options(args, with_value):
    """ARGS from the first positional on, skipping options and their values."""
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            return args[i + 1:]
        if not a.startswith("-") or a == "-":
            break
        i += 2 if a in with_value else 1
    return args[i:]


def option_values(args, short, long):
    """Values of an option in any spelling: -p V, -pV, --property V, --property=V."""
    vals = []
    for i, a in enumerate(args):
        if a in short or a == long:
            vals.append(args[i + 1] if i + 1 < len(args) else "")
        elif a.startswith(long + "="):
            vals.append(a[len(long) + 1:])
        elif not a.startswith("--") and any(a.startswith(s) for s in short):
            vals.append(a[2:])
    return vals


def block_path(path):
    raise Blocked("it reads a secret location (%s)" % path.replace(SUB, "..."))


class Guard:
    def __init__(self, cwd, variables=None):
        self.cwd = cwd or "/"
        self.vars = dict(variables or {})

    def check(self, text):
        pipeline = []
        for cmd in Parser(text).parse():
            pipeline = pipeline if cmd.piped else []
            words = [self.expand(w) for w in cmd.words]
            reads = [self.expand(w) for w in cmd.reads]
            self.command(words, reads, cmd.stdin, pipeline)
            pipeline = pipeline + [words]

    def nested(self, text, cwd=None):
        Guard(cwd or self.cwd, self.vars).check(text)

    def expand(self, word):
        return re.sub(r"\$(?:(\w+)|\{(\w+)\})",
                      lambda m: self.vars.get(m.group(1) or m.group(2), m.group()), word)

    def command(self, words, reads=(), stdin=(), pipeline=()):
        while words and words[0] in RESERVED:
            words = words[1:]
        while words and re.match(r"\w+\+?=", words[0]):
            name, value = words[0].split("=", 1)
            self.vars[name.rstrip("+")] = value
            words = words[1:]
        if not words:
            for r in reads:
                if is_secret(r, self.cwd):
                    block_path(r)
            return
        name, args = posixpath.basename(words[0]), words[1:]

        if name in WRAPPERS:
            return self.wrapper(name, args, reads, stdin, pipeline)
        if name == "for" and "in" in args:
            values = args[args.index("in") + 1:]
            self.vars[args[0]] = next(
                (v for v in values if is_secret(v, self.cwd)), values[0] if values else "")
            return
        if name in ("cd", "pushd") and args:
            self.cwd = normalise(args[-1], self.cwd)
            return
        if name == "eval":
            return self.nested(" ".join(args))
        if name == "su":
            for script in option_values(args, {"-c"}, "--command"):
                self.nested(script)
            return
        if name in SHELLS:
            return self.shell(args, reads, stdin)
        if name == "ssh":
            rest = drop_options(args, SSH_OPT_VALUES)[1:]
            for script in [" ".join(rest)] if rest else stdin:
                self.nested(script, "/home/dev")
            if rest and posixpath.basename(rest[0]) in SHELLS:
                for script in stdin:
                    self.nested(script, "/home/dev")
            return
        if name in ("pct", "qm") and "exec" in args[:2] and "--" in args:
            return self.command(args[args.index("--") + 1:], reads, stdin)

        self.dumps(name, args)
        if name in ("docker", "podman", "docker-compose"):
            return self.docker(name, args, reads, stdin)
        if name == "find":
            self.find(args)
        if INTERPRETERS.match(name):
            self.code(args, stdin)
        self.paths(name, args, reads)

    # commands that run other commands

    def wrapper(self, name, args, reads, stdin, pipeline):
        with_value, positionals = WRAPPERS[name]
        if name == "command" and args[:1] in (["-v"], ["-V"]):
            return
        if name == "env" and {"--help", "--version"} & set(args):
            return
        if name == "runuser" and option_values(args, {"-c"}, "--command"):
            return self.command(["su"] + args)
        rest = drop_options(args, with_value)[positionals:]
        if name in ("env", "sudo"):
            while rest and re.match(r"\w+=", rest[0]):
                rest = rest[1:]
        if not rest:
            if name == "env":
                raise Blocked("`env` prints the whole environment")
            return
        if name == "watch" and len(rest) == 1:
            return self.nested(rest[0])
        if name == "xargs":
            # the file names come from the commands before it in the pipeline
            for prev in pipeline:
                if prev and posixpath.basename(prev[0]) in ("ls", "find", "echo", "printf"):
                    rest = rest + [w for w in prev[1:] if is_secret(w, self.cwd)]
        self.command(rest, reads, stdin)

    def shell(self, args, reads, stdin):
        for i, a in enumerate(args):
            if re.match(r"-[a-zA-Z]*c[a-zA-Z]*\Z", a):
                script = drop_options(args[i + 1:], {"-o", "-O"})
                if script:
                    self.nested(script[0])
                return
            if not a.startswith("-"):
                break
        for script in stdin:
            self.nested(script)
        self.paths("sh", args, reads)

    def find(self, args):
        for i, a in enumerate(args):
            if a in ("-exec", "-execdir", "-ok", "-okdir"):
                run = args[i + 1:]
                stop = next((j for j, w in enumerate(run) if w in (";", "+")), len(run))
                named = next((w for w in args[:i] if is_secret(w, self.cwd)), "{}")
                self.command([w.replace("{}", named) for w in run[:stop]])

    def code(self, args, stdin):
        """Inline code: a string that is exactly a secret path, or a printed environment."""
        inline = [args[i + 1] for i, a in enumerate(args[:-1])
                  if re.match(r"-\w*[ceEpr]\Z|--eval\Z|--print\Z", a)]
        for text in inline + list(stdin):
            for m in re.finditer(r"(['\"])([^'\"\s]+)\1", text):
                if "/" in m.group(2) and is_secret(m.group(2), self.cwd) \
                        or m.group(2) == ".env":
                    block_path(m.group(2))
            if re.search(r"(?:print|dumps?|log|stringify|echo|write)\s*\(?\s*(?:dict\()?\s*"
                         r"(?:os\.environ|process\.env|ENV|%ENV)\s*[),;]", text):
                raise Blocked("it prints the whole environment")

    # commands known to dump secrets

    def dumps(self, name, args):
        flags = [a for a in args if a.startswith("-")]
        names = [a for a in args if not a.startswith("-")]
        if name == "printenv":
            if not names and not {"--help", "--version"} & set(flags):
                raise Blocked("`printenv` without a name prints the whole environment")
            for n in names:
                if SECRET_NAME.search(n):
                    raise Blocked("it prints the variable %s, which looks like a secret" % n)
        elif name == "set" and not args:
            raise Blocked("`set` without arguments prints every variable")
        elif name in ("export", "declare", "typeset"):
            if not names and not any(c in f for f in flags for c in "fF"):
                raise Blocked("`%s` without a name prints every variable" % name)
            if any("p" in f for f in flags):
                for n in names:
                    if SECRET_NAME.search(n):
                        raise Blocked("it prints %s, which looks like a secret" % n)
        elif name == "ps" and ps_shows_environment(args):
            raise Blocked("`ps` with the `e` flag prints each process's environment "
                          "(`ps -e` with a dash does not)")
        elif name == "systemctl":
            self.systemctl(args)
        elif name == "gh" and args[:2] == ["auth", "token"]:
            raise Blocked("it prints the GitHub token. " + GH_HINT)
        elif name == "gh" and args[:2] == ["auth", "status"] \
                and {"-t", "--show-token"} & set(args):
            raise Blocked("it prints the GitHub token. " + GH_HINT)
        elif name == "git":
            rest = drop_options(args, {"-C", "-c"})
            if rest[:2] == ["credential", "fill"]:
                raise Blocked("it prints a git credential. " + GH_HINT)

    def systemctl(self, args):
        verbs = drop_options(args, {"-H", "--host", "-M", "--machine", "-p", "--property",
                                    "-P", "-t", "--type", "-n", "-o"})
        if verbs[:1] == ["show-environment"]:
            raise Blocked("it prints the service manager's environment")
        if verbs[:1] != ["show"]:
            return
        props = [p for v in option_values(args, {"-p", "-P"}, "--property")
                 for p in v.split(",")]
        if not any(props):
            raise Blocked("`systemctl show` prints the unit's environment; name the "
                          "properties you need, e.g. `-p ActiveState,SubState`")
        for p in props:
            if SYSTEMD_UNSAFE.match(p):
                raise Blocked("the systemd property %s can contain secrets" % p)

    def docker(self, name, args, reads, stdin):
        rest = args if name == "docker-compose" else drop_options(args, DOCKER_GLOBAL_OPTS)
        compose = name == "docker-compose" or rest[:1] == ["compose"]
        if compose:
            rest = drop_options(rest if name == "docker-compose" else rest[1:], COMPOSE_OPTS)
        elif rest[:1] == ["container"]:
            rest = rest[1:]
        verb, rest = (rest[0], rest[1:]) if rest else ("", [])
        if compose and verb in ("config", "convert"):
            if not any(a.split("=")[0] in COMPOSE_CONFIG_SAFE for a in rest):
                raise Blocked("`docker compose config` prints resolved secret values; "
                              "`--quiet` validates and `--services` lists names")
        elif verb == "inspect" and not compose:
            formats = option_values(rest, {"-f"}, "--format")
            if not formats or not all(docker_format_is_harmless(f) for f in formats):
                raise Blocked("`docker inspect` prints the container's environment; limit it "
                              "to harmless fields, e.g. `-f '{{.State.Status}}'`")
        elif verb in ("exec", "run"):
            inner = drop_options(rest, DOCKER_RUN_OPTS)[1:]
            if inner:
                Guard("/", self.vars).command(inner, reads, stdin)
        elif verb == "cp":
            self.paths("cp", rest, reads)

    # paths

    def paths(self, name, args, reads):
        if name in METADATA:
            return
        reads = list(reads)
        if name == "git":
            rest = drop_options(args, {"-C", "-c"})
            verb = rest[0] if rest else ""
            if verb in ("commit", "check-ignore", "ls-files", "rm", "status", "tag") or (
                    verb == "log" and not {"-p", "-u", "--patch"} & set(rest)):
                return
            args = rest[1:]
        if name == "cut" and "-s" in args and "-d=" in args and "-f1" in args:
            # variable names only; not for files that are not NAME=value
            args = [a for a in args if not re.search(r"\.env\Z|/env\Z", a)]
            reads = [r for r in reads if not re.search(r"\.env\Z|/env\Z", r)]
        if name in COPIERS:
            args = self.copy_sources(name, args)
        if name == "sed" and any(re.match(r"-[nEr]*i|--in-place", a) for a in args) \
                and not any(re.match(r"-[Er]*n", a) for a in args):
            return                                       # edits in place, prints nothing
        if name in PATTERN_FIRST:
            if name in GREPS and any(
                    re.match(r"-[EFGPHhinorRsvwxzaIUTbu]*[qclL][EFGPHhinorRsvwxzaIUTbuqclL]*\Z"
                             r"|--(?:quiet|count|files-with(?:out)?-match(?:es)?)\Z", a)
                    for a in args):
                return                                   # prints no file content
            args = self.drop_pattern(name, args)
        files, skip = [], False
        for a in args:
            if skip:
                skip = False
            elif name in CREDENTIAL_OPT_CMDS and a in CREDENTIAL_OPTS:
                skip = True
            elif re.match(r"--(?:exclude|ignore)[\w-]*\Z", a):
                skip = True
            elif re.match(r"--(?:exclude|ignore)[\w-]*=|!", a) or (
                    name in CREDENTIAL_OPT_CMDS and a.split("=")[0] in CREDENTIAL_OPTS):
                pass
            else:
                files.append(a)
        for w in files + reads:
            found = secret_in_word(w, self.cwd)
            if found:
                block_path(found)
        if name in GREPS and (name in ("rg", "ag", "ack") or any(
                re.match(r"-\w*[rR]|--(?:dereference-)?recursive\Z", a) for a in args)):
            if not any(re.match(r"--include|-g\Z|--glob|-t", a) for a in args):
                for w in files:
                    if w[:1] in "/~$" and BROAD_ROOT.match(normalise(w, self.cwd)):
                        raise Blocked("a recursive search of %s would print lines from the "
                                      "secret files under it; search a narrower directory, "
                                      "or use -l" % w)

    def copy_sources(self, name, args):
        for i, a in enumerate(args):                     # -t DIR: every positional is a source
            if a in ("-t", "--target-directory") and name not in ("rsync", "scp"):
                dest, sources = args[i + 1:i + 2], args[:i] + args[i + 2:]
                break
        else:
            last = max((i for i, a in enumerate(args) if not a.startswith("-")), default=None)
            if last is None:
                return args
            dest, sources = [args[last]], args[:last]
        # secret to secret (a backup next to the original) exposes nothing new
        return [] if dest and is_secret(dest[0], self.cwd) else sources

    @staticmethod
    def drop_pattern(name, args):
        with_value = PATTERN_OPT_VALUES.get(name, GREP_OPT_VALUES)
        explicit = {"-e", "--regexp", "--expression", "-f", "--file", "--from-file"}
        have_pattern = any(a in explicit or re.match(r"--(?:regexp|expression|file)=", a)
                           for a in args) or "--files" in args
        out, i = [], 0
        while i < len(args):
            a = args[i]
            if a in with_value:
                i += 2
                continue
            if a in explicit or (a.startswith("-") and a != "-"):
                out.append(a)
                if a in ("-f", "--file", "--from-file") and i + 1 < len(args):
                    i += 1                               # the pattern FILE is read
                    out.append(args[i])
            elif not have_pattern:
                have_pattern = True
            else:
                out.append(a)
            i += 1
        return out


def ps_shows_environment(args):
    """True for the BSD `e` flag (ps e, ps auxe, ps eww), not for -e or option values."""
    value_next = False
    for a in args:
        if value_next:
            value_next = False
        elif a.startswith("--"):
            value_next = "=" not in a and a in (
                "--sort", "--format", "--user", "--User", "--group", "--Group", "--pid",
                "--ppid", "--sid", "--tty", "--cols", "--columns", "--rows", "--lines")
        elif a.startswith("-"):
            value_next = a[-1] in "oOpqtuUgGCsk"
        elif re.match(r"[a-zA-Z]+\Z", a):
            for i, c in enumerate(a):
                if c == "e":
                    return True
                if c in "oOpqtUk":
                    value_next = i == len(a) - 1
                    break
    return False


def docker_format_is_harmless(fmt):
    if "Env" in fmt or "{{" not in fmt:
        return False
    if ".Config" in DOCKER_CONFIG_SAFE.sub("", fmt).replace(".HostConfig", ""):
        return False
    # the whole object: {{.}} or {{json .}}, unless inside a range/with over a field
    if re.search(r"\{\{-?\s*(?:\w+\s+)*[.$]\s*-?\}\}", fmt):
        return bool(re.search(r"\{\{-?\s*(?:range|with)\b", fmt)) and "$" not in fmt
    return True


def find_problem(command, cwd="/"):
    """Why COMMAND must not run, or None."""
    try:
        Guard(cwd).check(command)
    except Blocked as e:
        return str(e)
    except (Unparseable, RecursionError):
        # Shell this parser does not follow: fall back to looking for a named location.
        for word in re.split(r"[\s'\"`;|&()<>]+", command):
            if re.match(r"[/~$.]", word) and is_secret(word, cwd):
                return "it names a secret location (%s)" % word
    return None


def find_file_problem(tool, args, cwd="/"):
    """The same for Claude's Read and Grep tools."""
    if tool == "Read":
        named = [args.get("file_path")]
    elif args.get("output_mode") == "content":          # other modes print no content
        named = [args.get("path"), args.get("glob")]
    else:
        return None
    for path in named:
        # file_path is one path, so spaces in it do not make it prose
        if isinstance(path, str) and is_secret(path.replace(" ", "_"), cwd):
            return "it reads a secret location (%s)" % path
    return None


def main():
    payload = json.load(sys.stdin)
    args, cwd = payload.get("tool_input") or {}, payload.get("cwd")
    if payload.get("tool_name") in ("Read", "Grep"):
        problem = find_file_problem(payload["tool_name"], args, cwd)
    elif isinstance(args.get("command"), str):
        problem = find_problem(args["command"], cwd)
    else:
        return
    if problem:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason":
                "secrets-guard blocked this call: %s. Do not work around it. If a harmless "
                "form does the job (ls/stat for metadata, named properties, the "
                ".example file, `compgen -e` for variable names), use that; otherwise ask "
                "Ethan, who can run it or tell you how to proceed." % problem}}))


if __name__ == "__main__":
    main()
