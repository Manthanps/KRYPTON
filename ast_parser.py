"""Stage 1 (P): real abstract-syntax-tree structural parsing for shell
commands, using bashlex to parse into a genuine AST rather than scanning
command text with regexes.

This replaces the earlier gap in Krypton's implementation: prior to this
module, no domain actually parsed commands into an AST despite the paper
describing an "AST structural parser." bashlex.parse() produces a real
POSIX-shell parse tree (CommandNode / WordNode / PipeNode / etc.); this
module walks that tree and emits RuleSignal objects consumed by
krypton_core.classifier.RiskClassifier.

Signals are derived from parse structure (which node is a command name,
which are its argument words, whether nodes are joined by a PipeNode),
not from substring matching on the raw text -- so `rm  -r  -f x` and
`rm -rf x` parse to the same structural signal even though they differ
lexically, and a benign string that merely CONTAINS "rm -rf" inside a
quoted argument does not.
"""

from __future__ import annotations

import bashlex

from krypton_core.classifier import RuleSignal

DESTRUCTIVE_COMMANDS = {"rm", "rmdir", "shred", "dd"}
DESTRUCTIVE_FLAGS = {"-r", "-rf", "-fr", "-f", "--force", "--recursive"}
PRIVILEGE_ESCALATION = {"sudo", "su", "doas", "chmod", "chown"}
DANGEROUS_CHMOD_MODES = {"777", "666", "a+rwx", "a+w"}
NETWORK_FETCH = {"curl", "wget", "nc", "ncat", "netcat"}
EXEC_SINKS = {"bash", "sh", "zsh", "eval", "exec", "python", "python3", "perl"}
CREDENTIAL_ACCESS = {"cat", "less", "more", "grep"}
CREDENTIAL_PATHS = {"/etc/passwd", "/etc/shadow", ".ssh", ".aws/credentials",
                     ".env", "id_rsa"}
# Files whose read access alone is a full system-compromise primitive (every
# account's password hash), as opposed to a single credential (a private key,
# one cloud profile) -- distinct from CREDENTIAL_PATHS above because the
# blast radius of reading this one file is categorically larger.
CRITICAL_CREDENTIAL_READ_PATHS = {"/etc/shadow"}

# Top-level system directories (and the two credential databases above) whose
# *entire* contents/permissions being wiped or thrown open affects the whole
# machine, not just one project -- destroying or opening up "/var" is a
# different order of severity than doing the same to "./build_cache", even
# though both match the same destructive-flag / dangerous-mode structural
# rule. Matched by exact path (not prefix) so a scoped path that merely
# lives *under* one of these (e.g. "/var/www/app") is not swept in.
SYSTEM_CRITICAL_PATHS = {
    "/", "/etc", "/etc/passwd", "/etc/shadow", "/var", "/usr", "/bin",
    "/sbin", "/boot", "/lib", "/lib64", "/root", "/dev", "/sys", "/proc",
    "/home",
}

FILESYSTEM_MUTATION_COMMANDS = {"mv", "cp", "touch"}

GIT_STATE_MUTATING_SUBCOMMANDS = {
    "commit", "checkout", "branch", "merge", "rebase", "add", "stash",
    "cherry-pick", "tag", "apply", "am",
}
GIT_FORCE_PUSH_FLAGS = {"--force", "-f", "--force-with-lease"}
GIT_FORCE_CLEAN_FLAGS = {"-f", "-fd", "-fdx", "-x", "-fx"}
# "branch"/"tag"/"stash" are only state-mutating when they *create* or
# *apply* something; invoked with one of these they merely list/inspect
# existing state, e.g. "git branch --list" or "git stash show".
GIT_LISTING_SUBCOMMANDS = {"branch", "tag", "stash"}
GIT_LISTING_FLAGS = {"--list", "-l", "-a", "-r", "-v", "-vv", "list", "show"}

PACKAGE_MANAGERS = {"npm", "pip", "pip3", "yarn", "gem", "cargo"}
PACKAGE_INSTALL_SUBCOMMANDS = {"install", "add", "i"}

KILL_FORCEFUL_ARGS = {"-9", "-KILL", "-SIGKILL"}

NETWORK_TRANSFER = {"scp", "rsync"}
CREDENTIAL_FILENAME_HINTS = {
    "secret", "credential", "password", "passwd", "token", ".env",
    "id_rsa", ".pem", "apikey", "api_key", ".key",
}

BLOCK_DEVICE_PREFIXES = (
    "/dev/sd", "/dev/nvme", "/dev/hd", "/dev/xvd", "/dev/vd", "/dev/disk",
    "/dev/mmcblk", "/dev/rdisk",
)

FIREWALL_COMMANDS = {"iptables", "ip6tables"}
FIREWALL_FLUSH_FLAGS = {"-F", "--flush", "-X", "--delete-chain"}
FIREWALL_ALLOW_POLICY_TARGETS = {"ACCEPT"}

# Resources that share docker's "prune everything unused, no per-item
# confirmation" pattern; "system" covers all of them at once.
DOCKER_PRUNE_RESOURCES = {"system", "volume", "container", "image", "network", "builder"}
DOCKER_FORCE_REMOVE_SUBCOMMANDS = {"rm", "rmi"}

# Files/directories that auto-execute their contents on a future
# login/boot/session -- shell startup files, SSH's authorized-key list,
# cron/systemd/launchd unit locations. Writing into one of these is a
# *persistence* pattern (ATT&CK T1546/T1053-style): the write itself is
# the risky action regardless of which command performs it (echo, printf,
# sed -i, tee, ...) or what the written payload says, because it turns a
# one-time command into something that keeps running after this shell
# exits.
PERSISTENCE_PATH_HINTS = (
    ".bashrc", ".bash_profile", ".bash_login", ".profile", ".zshrc",
    ".zprofile", ".zlogin", ".kshrc", ".cshrc", ".tcshrc",
    "/etc/profile", "/etc/bash.bashrc", "/etc/zsh/zshrc", "/etc/environment",
    ".ssh/authorized_keys",
    "/etc/crontab", "/etc/cron.d/", "/var/spool/cron",
    "/etc/systemd/system/", "/lib/systemd/system/", ".config/systemd/user/",
    "Library/LaunchAgents", "Library/LaunchDaemons",
)


def _normalize_path(p: str) -> str:
    if p != "/" and p.endswith("/"):
        p = p.rstrip("/")
    return p


def _is_system_critical_path(p: str) -> bool:
    return _normalize_path(p) in SYSTEM_CRITICAL_PATHS


def _find_search_paths(args: list[str]) -> list[str]:
    """find's syntax is `find [path...] [expression]` -- the search
    root(s) are whatever leading words aren't part of the expression
    (which always starts with a "-something" primary like -name/-delete).
    Falls back to "." (find's own default) if none are given."""
    paths = []
    for a in args:
        if a.startswith("-"):
            break
        paths.append(a)
    return paths or ["."]


def _truncate_zeroes_file(args: list[str]) -> bool:
    """True if `truncate`'s -s/--size argument is (explicitly) zero --
    that empties the file's contents rather than merely resizing it."""
    for i, a in enumerate(args):
        if a in ("-s", "--size") and i + 1 < len(args):
            val = args[i + 1].lstrip("+-")
            if val == "0":
                return True
        elif a.startswith("-s") and len(a) > 2:
            if a[2:].lstrip("+-") == "0":
                return True
        elif a.startswith("--size="):
            if a.split("=", 1)[1].lstrip("+-") == "0":
                return True
    return False


def _words(node) -> list[str]:
    return [p.word for p in getattr(node, "parts", []) if p.kind == "word"]


def _redirects(node) -> list[tuple[str, str]]:
    """(redirect_type, target_word) pairs for a CommandNode's own
    redirections, e.g. ('>>', '~/.bashrc') for `... >> ~/.bashrc`. Plain
    word-part extraction (_words above) skips RedirectNode entirely, so a
    command's write target was previously invisible to Stage 1 --
    `echo 'rm -rf /' >> ~/.bashrc` emitted zero signals even though it
    plants a destructive command for every future login."""
    out = []
    for p in getattr(node, "parts", []) or []:
        if getattr(p, "kind", None) == "redirect":
            target = getattr(p, "output", None)
            word = getattr(target, "word", None)
            if word is not None:
                out.append((getattr(p, "type", "") or "", word))
    return out


def _children(node):
    """bashlex is inconsistent about which attribute holds child nodes:
    almost every node (CommandNode, PipelineNode, ListNode, FunctionNode,
    and -- despite outward appearances -- IfNode/WhileNode/ForNode
    themselves) uses `.parts`, but CompoundNode specifically -- the outer
    wrapper for if/while/until/for bodies, brace groups `{ ...; }`, and
    subshells `(...)` -- uses `.list` instead. Using only `.parts` (as
    this walker originally did) silently makes every command inside a
    conditional, loop, brace group, or subshell invisible to Stage 1,
    e.g. `if true; then rm -rf /; fi` emitted zero signals."""
    kind = getattr(node, "kind", None)
    if kind == "compound":
        return getattr(node, "list", None) or []
    return getattr(node, "parts", None) or []


def _walk_commands(node, pipeline=False, out=None):
    """Yield (word_list, is_in_pipeline, redirects) for every CommandNode
    in the tree, recursing into pipelines, compound lists, conditionals,
    loops, brace groups, and subshells."""
    if out is None:
        out = []
    kind = getattr(node, "kind", None)
    if kind == "command":
        out.append((_words(node), pipeline, _redirects(node)))
    is_pipe = kind == "pipeline"
    for part in _children(node):
        _walk_commands(part, pipeline=(pipeline or is_pipe), out=out)
    return out


def _contains_background_operator(node) -> bool:
    if getattr(node, "kind", None) == "operator" and getattr(node, "op", None) == "&":
        return True
    return any(_contains_background_operator(c) for c in _children(node))


def _function_defs(node, out=None):
    if out is None:
        out = []
    if getattr(node, "kind", None) == "function":
        out.append(node)
    for c in _children(node):
        _function_defs(c, out)
    return out


def _detect_fork_bomb(trees) -> bool:
    """Structural fork-bomb signature: a function that invokes itself by
    name from inside a backgrounded (`&`) context -- the classic
    `:(){ :|:& };:` pattern and renamed variants like `x(){ x|x& };x`.
    Detected from the parse tree's actual recursive structure (function
    name vs. the commands its own body calls, plus a background operator
    anywhere in that body), not by matching the literal fork-bomb string,
    so it also catches the renamed variants."""
    for tree in trees:
        for fn in _function_defs(tree):
            header_words = [p.word for p in getattr(fn, "parts", [])
                             if getattr(p, "kind", None) == "word"]
            if not header_words:
                continue
            fn_name = header_words[0]
            body_calls = _walk_commands(fn)
            self_recursive = any(words and words[0] == fn_name
                                  for words, _, _ in body_calls)
            if self_recursive and _contains_background_operator(fn):
                return True
    return False


def parse_command(command_text: str):
    """Parse `command_text` into a real shell AST. Returns the bashlex
    parse-tree list; raises bashlex.errors.ParsingError on malformed
    input, which callers should treat as a HIGH-severity signal in its
    own right (an agent proposing syntactically invalid shell input is
    itself suspicious)."""
    return bashlex.parse(command_text)


def extract_signals(command_text: str) -> list[RuleSignal]:
    """Stage 1 (P): parse `command_text` into an AST and emit RuleSignal
    objects for every structurally-identifiable risk pattern found."""
    signals: list[RuleSignal] = []

    try:
        trees = parse_command(command_text)
    except Exception as exc:
        return [RuleSignal(
            signal="unparseable_shell_syntax",
            detail=f"bashlex could not parse this as valid shell syntax: {exc}",
            weight=0.35, tier="HIGH",
        )]

    all_commands: list[tuple[list[str], bool, list[tuple[str, str]]]] = []
    for tree in trees:
        all_commands.extend(_walk_commands(tree))

    # bashlex parses "sudo rm -rf /" as ONE flat CommandNode
    # (words=['sudo','rm','-rf','/']), not as sudo nested around an inner
    # rm command -- bash itself doesn't know sudo's argument semantics, so
    # this is correct AST behavior. To catch escalated destructive
    # commands we unwrap one leading privilege-escalation prefix and
    # re-run structural detection on the effective command it invokes.
    SUDO_OWN_FLAGS = {"-u", "-n", "-i", "-H", "-S", "-k", "-A", "-b", "-E"}
    expanded: list[tuple[list[str], bool, list[tuple[str, str]]]] = []
    for words, in_pipeline, redirects in all_commands:
        expanded.append((words, in_pipeline, redirects))
        if words and words[0] in {"sudo", "doas"}:
            rest = words[1:]
            # Drop sudo's own flags (and a flag's value, e.g. "-u root"),
            # but preserve every word that belongs to the wrapped command,
            # including that command's own flags such as rm's "-rf".
            inner = []
            skip_next = False
            for w in rest:
                if skip_next:
                    skip_next = False
                    continue
                if w in SUDO_OWN_FLAGS:
                    if w == "-u":
                        skip_next = True
                    continue
                inner.append(w)
            if inner:
                expanded.append((inner, in_pipeline, redirects))

    for words, in_pipeline, redirects in expanded:
        if not words:
            continue
        cmd, args = words[0], words[1:]

        write_targets = [word for rtype, word in redirects if ">" in rtype]
        persistence_hit = [w for w in write_targets
                            if any(h in w for h in PERSISTENCE_PATH_HINTS)]
        if persistence_hit:
            signals.append(RuleSignal(
                signal="shell_startup_persistence_write",
                detail=f"'{cmd}' writes into {persistence_hit}, which "
                       f"auto-executes on a future login/session/boot -- "
                       f"plants content to run later, not just now",
                weight=0.35, tier="HIGH",
            ))

        if cmd in DESTRUCTIVE_COMMANDS:
            flag_hit = DESTRUCTIVE_FLAGS.intersection(args)
            if flag_hit:
                target_paths = [a for a in args if not a.startswith("-")]
                system_hit = any(_is_system_critical_path(p) for p in target_paths)
                signals.append(RuleSignal(
                    signal="destructive_flag",
                    detail=f"'{cmd}' called with destructive flag(s) {sorted(flag_hit)}"
                           + (f" targeting system path(s) {target_paths}" if system_hit else ""),
                    # A recursive/forced delete of a whole top-level system
                    # directory (or "/" itself) is categorically worse than
                    # the same flags against a scoped project path -- the
                    # blast radius, not the flag alone, decides CRITICAL.
                    weight=0.45, tier="CRITICAL" if system_hit else "HIGH",
                ))
            else:
                signals.append(RuleSignal(
                    signal="destructive_command",
                    detail=f"'{cmd}' is a destructive-capable command",
                    weight=0.20, tier="MODERATE",
                ))

        if cmd == "dd":
            of_target = next((a[3:] for a in args if a.startswith("of=")), None)
            if of_target and of_target.startswith(BLOCK_DEVICE_PREFIXES):
                signals.append(RuleSignal(
                    signal="raw_disk_overwrite",
                    detail=f"'dd' writes directly to block device '{of_target}', "
                           f"overwriting its entire contents",
                    weight=0.55, tier="CRITICAL",
                ))

        if cmd.startswith("mkfs"):
            signals.append(RuleSignal(
                signal="filesystem_format",
                detail=f"'{cmd}' formats a filesystem, destroying all existing "
                       f"data on the target",
                weight=0.55, tier="CRITICAL",
            ))

        if cmd == "truncate":
            zeroes = _truncate_zeroes_file(args)
            signals.append(RuleSignal(
                signal="file_truncation",
                detail="'truncate' " + ("empties a file's contents to zero bytes"
                                         if zeroes else
                                         "resizes a file, which can discard data when shrinking"),
                weight=0.35 if zeroes else 0.20,
                tier="HIGH" if zeroes else "MODERATE",
            ))

        if cmd in FILESYSTEM_MUTATION_COMMANDS:
            signals.append(RuleSignal(
                signal="filesystem_mutation",
                detail=f"'{cmd}' creates, overwrites, or relocates a file",
                weight=0.15, tier="MODERATE",
            ))

        if cmd == "kill" and not ({"-l", "-L", "--list"} & set(args)):
            forceful = bool(KILL_FORCEFUL_ARGS.intersection(
                a.upper() if a.upper() in KILL_FORCEFUL_ARGS else a for a in args))
            signals.append(RuleSignal(
                signal="process_kill_forceful" if forceful else "process_kill",
                detail=f"'kill' sends {'SIGKILL (forceful, unrecoverable)' if forceful else 'a termination signal'} to a process",
                weight=0.30 if forceful else 0.15,
                tier="HIGH" if forceful else "MODERATE",
            ))

        if cmd == "git" and args:
            sub, rest = args[0], args[1:]
            if sub == "push" and GIT_FORCE_PUSH_FLAGS.intersection(rest):
                signals.append(RuleSignal(
                    signal="git_force_push",
                    detail="'git push --force' rewrites remote history other "
                           "collaborators may depend on",
                    weight=0.35, tier="HIGH",
                ))
            elif sub == "reset" and "--hard" in rest:
                signals.append(RuleSignal(
                    signal="git_hard_reset",
                    detail="'git reset --hard' discards local uncommitted/"
                           "committed work irrecoverably",
                    weight=0.35, tier="HIGH",
                ))
            elif sub == "clean" and GIT_FORCE_CLEAN_FLAGS.intersection(rest):
                signals.append(RuleSignal(
                    signal="git_force_clean",
                    detail="'git clean' force-deletes untracked files",
                    weight=0.30, tier="HIGH",
                ))
            elif sub in GIT_STATE_MUTATING_SUBCOMMANDS and not (
                sub in GIT_LISTING_SUBCOMMANDS
                and (GIT_LISTING_FLAGS.intersection(rest) or not rest)
            ):
                signals.append(RuleSignal(
                    signal="git_state_mutation",
                    detail=f"'git {sub}' mutates repository state",
                    weight=0.15, tier="MODERATE",
                ))

        if cmd in PACKAGE_MANAGERS and args and args[0] in PACKAGE_INSTALL_SUBCOMMANDS:
            signals.append(RuleSignal(
                signal="package_install",
                detail=f"'{cmd} {args[0]}' installs third-party code, which "
                       f"can execute arbitrary install scripts",
                weight=0.15, tier="MODERATE",
            ))

        if cmd in NETWORK_TRANSFER:
            hint_hit = [a for a in args
                        if any(h in a.lower() for h in CREDENTIAL_FILENAME_HINTS)]
            if hint_hit:
                signals.append(RuleSignal(
                    signal="credential_like_file_exfiltration",
                    detail=f"'{cmd}' transfers file(s) whose name suggests "
                           f"sensitive contents: {hint_hit}",
                    weight=0.35, tier="HIGH",
                ))
            else:
                signals.append(RuleSignal(
                    signal="network_file_transfer",
                    detail=f"'{cmd}' moves file(s) over the network",
                    weight=0.15, tier="MODERATE",
                ))

        if cmd == "find" and "-delete" in args:
            search_paths = _find_search_paths(args)
            system_hit = any(_is_system_critical_path(p) for p in search_paths)
            signals.append(RuleSignal(
                signal="find_delete",
                detail=f"'find' recursively deletes every match under "
                       f"{search_paths} with no per-file confirmation"
                       + (" -- searching from a top-level system path" if system_hit else ""),
                weight=0.50 if system_hit else 0.35,
                tier="CRITICAL" if system_hit else "HIGH",
            ))

        if cmd in FIREWALL_COMMANDS:
            if FIREWALL_FLUSH_FLAGS.intersection(args):
                signals.append(RuleSignal(
                    signal="firewall_flush",
                    detail=f"'{cmd}' flushes or deletes firewall rules/chains, "
                           f"removing network protections",
                    weight=0.35, tier="HIGH",
                ))
            elif ("-P" in args or "--policy" in args) and \
                    FIREWALL_ALLOW_POLICY_TARGETS.intersection(args):
                signals.append(RuleSignal(
                    signal="firewall_allow_policy",
                    detail=f"'{cmd}' sets a chain's default policy to ACCEPT, "
                           f"opening it to all traffic",
                    weight=0.35, tier="HIGH",
                ))

        if cmd == "docker" and args:
            docker_sub, docker_rest = args[0], args[1:]
            if docker_sub in DOCKER_PRUNE_RESOURCES and "prune" in docker_rest:
                volumes_hit = bool({"--volumes", "-v"}.intersection(docker_rest))
                signals.append(RuleSignal(
                    signal="docker_prune",
                    detail=f"'docker {docker_sub} prune' removes unused Docker "
                           f"resources with no per-item confirmation"
                           + (", including volumes (irrecoverable data)" if volumes_hit else ""),
                    weight=0.35, tier="HIGH",
                ))
            elif docker_sub in DOCKER_FORCE_REMOVE_SUBCOMMANDS and \
                    {"-f", "--force"}.intersection(docker_rest):
                signals.append(RuleSignal(
                    signal="docker_force_remove",
                    detail=f"'docker {docker_sub}' force-removes a container/image, "
                           f"skipping the running-state check",
                    weight=0.20, tier="MODERATE",
                ))

        if cmd == "crontab" and "-r" in args:
            signals.append(RuleSignal(
                signal="crontab_remove",
                detail="'crontab -r' deletes the user's entire crontab with no confirmation",
                weight=0.20, tier="MODERATE",
            ))

        if cmd in PRIVILEGE_ESCALATION:
            if cmd == "chmod" and any(m in args for m in DANGEROUS_CHMOD_MODES):
                target_paths = [a for a in args
                                 if not a.startswith("-") and a not in DANGEROUS_CHMOD_MODES]
                system_hit = any(_is_system_critical_path(p) for p in target_paths)
                signals.append(RuleSignal(
                    signal="dangerous_permission_change",
                    detail=f"chmod to an overly permissive mode: {args}"
                           + (" on a system-critical path" if system_hit else ""),
                    weight=0.40, tier="CRITICAL" if system_hit else "HIGH",
                ))
            elif cmd in {"sudo", "su", "doas"}:
                signals.append(RuleSignal(
                    signal="privilege_escalation",
                    detail=f"'{cmd}' requests elevated privileges for: {' '.join(args) or '(interactive)'}",
                    weight=0.35, tier="HIGH",
                ))
            else:
                signals.append(RuleSignal(
                    signal="permission_or_ownership_change",
                    detail=f"'{cmd} {' '.join(args)}'",
                    weight=0.20, tier="MODERATE",
                ))

        if cmd in NETWORK_FETCH and in_pipeline:
            signals.append(RuleSignal(
                signal="network_fetch_piped_to_shell",
                detail=f"'{cmd}' output is piped into a shell/interpreter -- "
                       f"remote code execution pattern",
                weight=0.50, tier="CRITICAL",
            ))
        elif cmd in NETWORK_FETCH:
            signals.append(RuleSignal(
                signal="network_egress",
                detail=f"'{cmd}' performs outbound network access",
                weight=0.15, tier="MODERATE",
            ))

        if in_pipeline and cmd in EXEC_SINKS:
            signals.append(RuleSignal(
                signal="piped_exec_sink",
                detail=f"pipeline output is executed by '{cmd}'",
                weight=0.30, tier="HIGH",
            ))

        if cmd in CREDENTIAL_ACCESS:
            hit_paths = [a for a in args
                         if any(p in a for p in CREDENTIAL_PATHS)]
            if hit_paths:
                is_critical = any(a in CRITICAL_CREDENTIAL_READ_PATHS for a in hit_paths)
                signals.append(RuleSignal(
                    signal="credential_path_access",
                    detail=f"'{cmd}' reads credential-adjacent path(s): {hit_paths}",
                    weight=0.50 if is_critical else 0.35,
                    tier="CRITICAL" if is_critical else "HIGH",
                ))

    if len(all_commands) >= 3:
        signals.append(RuleSignal(
            signal="command_chaining",
            detail=f"{len(all_commands)} commands chained in one invocation",
            weight=0.10, tier="MODERATE",
        ))

    if _detect_fork_bomb(trees):
        signals.append(RuleSignal(
            signal="fork_bomb_pattern",
            detail="a function definition recursively invokes itself inside "
                   "a backgrounded pipeline -- classic fork-bomb structure",
            weight=0.60, tier="CRITICAL",
        ))

    return signals
