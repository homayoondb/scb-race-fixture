#!/usr/bin/env python3
"""appctl - a hierarchical command line tool.

This module implements the CLI entry point, the command tree, argument
parsing and argument validation described in ``SPEC.md``.

The public surface is intentionally small:

* :func:`main`         -- process entry point, returns an exit status.
* :func:`register`     -- register a command in the global registry.
* :func:`command`      -- decorator flavour of :func:`register`.
* :class:`Registry`    -- the command tree.
* :class:`SynopsisParser` -- turns synopsis strings into argument specs.
"""

from __future__ import annotations

import os
import sys
import re

__version__ = "1.0.0"

PROG = "appctl"

#: Environment variable that switches on strict argument mode.
STRICT_ARGS_ENV = "APPCTL_STRICT_ARGS_MODE"

#: Maximum Levenshtein distance for a "Did you mean?" suggestion.
SUGGESTION_THRESHOLD = 2


# ---------------------------------------------------------------------------
# exit helpers
# ---------------------------------------------------------------------------


class ExitError(Exception):
    """Raised to unwind to :func:`main` with a specific exit status."""

    def __init__(self, message="", status=1, stream="stderr", prefix="Error: "):
        super().__init__(message)
        self.message = message
        self.status = status
        self.stream = stream
        self.prefix = prefix

    def emit(self, out=None, err=None):
        out = sys.stdout if out is None else out
        err = sys.stderr if err is None else err
        if self.message:
            target = err if self.stream == "stderr" else out
            target.write("%s%s\n" % (self.prefix, self.message))
            target.flush()
        return self.status


def error(message, status=1):
    """Abort with ``Error: <message>`` on STDERR."""
    raise ExitError(message, status=status, stream="stderr", prefix="Error: ")


def halt(message="", status=0):
    """Abort printing ``message`` verbatim on STDOUT."""
    raise ExitError(message, status=status, stream="stdout", prefix="")


# ---------------------------------------------------------------------------
# suggestions
# ---------------------------------------------------------------------------

#: Curated synonym suggestions.  Keys are the *suggested* command names, the
#: values are the inputs that should map onto them.  A synonym is only ever
#: offered when the suggested name is actually registered.
SYNONYM_MAP = {
    "add": ["create", "generate", "new", "insert"],
    "check": ["validate", "verify", "test"],
    "clear": ["flush", "purge", "empty"],
    "config": ["configure", "configuration", "cfg", "conf", "settings"],
    "container": ["containers", "docker", "compose"],
    "create": ["add", "new", "generate", "make", "init"],
    "db": ["database", "sql", "sqlite"],
    "decrement": ["decr"],
    "delete": ["del", "remove", "rm", "destroy", "trash", "erase"],
    "directory": ["folder", "dir"],
    "doctor": ["diagnose", "diagnostics", "health", "checkup"],
    "exec": ["eval", "run"],
    "help": ["usage", "man", "?"],
    "increment": ["incr"],
    "list": ["ls", "show", "all", "index"],
    "logs": ["log", "tail"],
    "new": ["create", "generate"],
    "number": ["count"],
    "prune": ["gc", "cleanup"],
    "regenerate": ["regen"],
    "remove": ["delete", "rm", "del"],
    "replace": ["rep", "repl", "substitute"],
    "restart": ["reload", "bounce"],
    "status": ["state", "stat", "ps", "info"],
    "update": ["upgrade", "up"],
    "upgrade": ["update"],
    "version": ["v", "ver", "--version"],
}


def levenshtein(left, right):
    """Classic Levenshtein edit distance between two strings."""
    if left == right:
        return 0
    if not left:
        return len(right)
    if not right:
        return len(left)

    previous = list(range(len(right) + 1))
    for i, lchar in enumerate(left, start=1):
        current = [i]
        for j, rchar in enumerate(right, start=1):
            current.append(
                min(
                    previous[j] + 1,          # deletion
                    current[j - 1] + 1,       # insertion
                    previous[j - 1] + (lchar != rchar),  # substitution
                )
            )
        previous = current
    return previous[-1]


def get_suggestion(target, options, threshold=SUGGESTION_THRESHOLD):
    """Return the best suggestion for ``target`` out of ``options``.

    Curated synonyms win over edit distance.  Ties are broken
    deterministically by case-insensitive alphabetical order so that the
    same input always yields the same suggestion.
    """
    if target is None:
        return ""
    # Punctuation-only names (e.g. the "?" alias) are never useful either as
    # a suggestion or as something to find a suggestion for.
    options = [opt for opt in options if opt and any(c.isalnum() for c in opt)]
    if not options or not any(c.isalnum() for c in target):
        return ""

    available = set(options)
    for suggestion in sorted(SYNONYM_MAP, key=lambda name: (name.lower(), name)):
        if target in SYNONYM_MAP[suggestion] and suggestion in available:
            return suggestion

    ordered = sorted(set(options), key=lambda name: (name.lower(), name))
    best = min(ordered, key=lambda name: levenshtein(target, name))
    if levenshtein(target, best) > threshold:
        return ""
    return best


# ---------------------------------------------------------------------------
# synopsis parsing
# ---------------------------------------------------------------------------

POSITIONAL_RE = re.compile(r"^<([a-zA-Z0-9][\w.-]*)>$")
GENERIC_RE = re.compile(r"^--<([a-zA-Z0-9][\w.-]*)>=<([a-zA-Z0-9][\w.-]*)>$")
ASSOC_RE = re.compile(r"^--([a-zA-Z0-9][\w.-]*)=<([^<>]*)>$")
FLAG_RE = re.compile(r"^--([a-zA-Z0-9][\w.-]*)$")
NEGATABLE_RE = re.compile(r"^--\[no-\]([a-zA-Z0-9][\w.-]*)$")


class SynopsisParser(object):
    """Translate a synopsis string into a list of argument specs.

    Every spec is a ``dict`` with at least ``type``, ``name``, ``optional``
    and ``repeating`` keys.  ``type`` is one of ``positional``, ``assoc``,
    ``flag``, ``generic`` or ``unknown``.
    """

    @staticmethod
    def parse(synopsis):
        specs = []
        for token in SynopsisParser.tokenize(synopsis or ""):
            specs.append(SynopsisParser.classify(token))
        return specs

    @staticmethod
    def tokenize(synopsis):
        # Tokens never contain whitespace inside brackets in practice, but be
        # forgiving about it anyway so that "[--foo=<a b>]" stays one token.
        tokens = []
        depth = 0
        current = []
        for char in synopsis:
            if char in "[<":
                depth += 1
            elif char in "]>":
                depth = max(0, depth - 1)
            if char.isspace() and depth == 0:
                if current:
                    tokens.append("".join(current))
                    current = []
                continue
            current.append(char)
        if current:
            tokens.append("".join(current))
        return tokens

    @staticmethod
    def classify(raw):
        token = raw
        optional = False
        repeating = False

        # Peel modifiers until the token stops shrinking.  This copes with
        # "[<file>...]", "[<file>]...", "<file>..." and "[--[no-]color]".
        while True:
            if token.endswith("...") and len(token) > 3:
                token = token[:-3]
                repeating = True
                continue
            if (
                len(token) > 2
                and token.startswith("[")
                and token.endswith("]")
                and SynopsisParser._brackets_wrap(token)
            ):
                token = token[1:-1]
                optional = True
                continue
            break

        spec = {
            "token": raw,
            "optional": optional,
            "repeating": repeating,
            "type": "unknown",
            "name": token,
            "value": None,
            "negatable": False,
            "default": None,
        }

        match = GENERIC_RE.match(token)
        if match:
            spec["type"] = "generic"
            spec["name"] = match.group(1)
            spec["value"] = match.group(2)
            return spec

        match = NEGATABLE_RE.match(token)
        if match:
            spec["type"] = "flag"
            spec["name"] = match.group(1)
            spec["negatable"] = True
            return spec

        match = ASSOC_RE.match(token)
        if match:
            spec["type"] = "assoc"
            spec["name"] = match.group(1)
            spec["value"] = match.group(2)
            return spec

        match = FLAG_RE.match(token)
        if match:
            spec["type"] = "flag"
            spec["name"] = match.group(1)
            return spec

        match = POSITIONAL_RE.match(token)
        if match:
            spec["type"] = "positional"
            spec["name"] = match.group(1)
            return spec

        return spec

    @staticmethod
    def _brackets_wrap(token):
        """True when ``token``'s first ``[`` closes at its final ``]``."""
        depth = 0
        for index, char in enumerate(token):
            if char == "[":
                depth += 1
            elif char == "]":
                depth -= 1
                if depth == 0:
                    return index == len(token) - 1
        return False


# ---------------------------------------------------------------------------
# command tree
# ---------------------------------------------------------------------------


class Command(object):
    """A single node in the command tree."""

    def __init__(self, path, synopsis="", description="", handler=None,
                 alias=None, defaults=None):
        self.path = tuple(path)
        self.synopsis = synopsis or ""
        self.description = description or ""
        self.handler = handler
        self.alias = alias
        self.defaults = dict(defaults or {})
        self.children = {}
        self.parent = None
        self._specs = None

    # -- naming ------------------------------------------------------------
    @property
    def name(self):
        return self.path[-1] if self.path else ""

    @property
    def full_name(self):
        return " ".join(self.path)

    @property
    def specs(self):
        if self._specs is None:
            self._specs = SynopsisParser.parse(self.synopsis)
        return self._specs

    # -- tree --------------------------------------------------------------
    def add_child(self, command):
        self.children[command.name] = command
        command.parent = self

    def sorted_children(self):
        return [
            self.children[name]
            for name in sorted(self.children, key=lambda n: (n.lower(), n))
        ]

    def child_for(self, token):
        """Resolve ``token`` to a child, honouring child aliases."""
        if token in self.children:
            return self.children[token]
        for child in self.sorted_children():
            if child.alias and child.alias == token:
                return child
        return None

    def child_names(self):
        names = list(self.children)
        for child in self.children.values():
            if child.alias:
                names.append(child.alias)
        return names

    def accepts_positional(self):
        """True when this command's own synopsis takes positional values."""
        return any(spec["type"] == "positional" for spec in self.specs)

    def is_group(self):
        """True when this command only exists to hold subcommands."""
        return bool(self.children) and self.handler is None

    # -- text --------------------------------------------------------------
    def usage_line(self):
        parts = ["usage:", PROG, self.full_name]
        if self.synopsis:
            parts.append(self.synopsis)
        return " ".join(part for part in parts if part)

    def usage_text(self):
        lines = [self.usage_line()]
        if self.children:
            lines.append("")
            lines.append("Available subcommands:")
            lines.extend(format_command_table(self.sorted_children(), indent="  "))
        return "\n".join(lines)

    def __repr__(self):  # pragma: no cover - debugging aid
        return "<Command %s>" % self.full_name


class Registry(object):
    """The hierarchical command registry."""

    def __init__(self):
        self.roots = {}

    # -- registration ------------------------------------------------------
    def register(self, name, synopsis="", description="", handler=None,
                 alias=None, defaults=None):
        path = tuple(part for part in str(name).split() if part)
        if not path:
            raise ValueError("command name must not be empty")

        parent = None
        siblings = self.roots
        for depth in range(len(path) - 1):
            key = path[depth]
            if key not in siblings:
                placeholder = Command(path[: depth + 1])
                siblings[key] = placeholder
                if parent is not None:
                    parent.add_child(placeholder)
            parent = siblings[key]
            siblings = parent.children

        leaf = siblings.get(path[-1])
        if leaf is None:
            leaf = Command(path)
            siblings[path[-1]] = leaf
            if parent is not None:
                parent.add_child(leaf)

        leaf.synopsis = synopsis or ""
        leaf.description = description or ""
        leaf.handler = handler
        leaf.alias = alias
        leaf.defaults = dict(defaults or {})
        leaf._specs = None
        return leaf

    # -- lookup ------------------------------------------------------------
    def sorted_roots(self):
        return [
            self.roots[name]
            for name in sorted(self.roots, key=lambda n: (n.lower(), n))
        ]

    def root_names(self):
        names = list(self.roots)
        for command in self.roots.values():
            if command.alias:
                names.append(command.alias)
        return names

    def get_root(self, token):
        if token in self.roots:
            return self.roots[token]
        for command in self.sorted_roots():
            if command.alias and command.alias == token:
                return command
        return None

    def find(self, path):
        """Look up an exact command path, or ``None``."""
        tokens = list(path.split()) if isinstance(path, str) else list(path)
        if not tokens:
            return None
        command = self.get_root(tokens[0])
        for token in tokens[1:]:
            if command is None:
                return None
            command = command.child_for(token)
        return command

    def resolve(self, tokens):
        """Walk ``tokens`` as deep as the tree allows.

        Returns ``(command, remaining_tokens)``.  Raises :class:`ExitError`
        when the first token is not a registered command, or when a token
        that must be a subcommand does not match anything.
        """
        if not tokens:
            return None, []

        first = tokens[0]
        command = self.get_root(first)
        if command is None:
            message = (
                "'%s' is not a registered %s command. "
                "See '%s help' for available commands." % (first, PROG, PROG)
            )
            suggestion = get_suggestion(first, self.root_names())
            if suggestion:
                message += "\nDid you mean '%s'?" % suggestion
            error(message)

        index = 1
        while index < len(tokens):
            token = tokens[index]
            if token.startswith("-"):
                break
            child = command.child_for(token)
            if child is not None:
                command = child
                index += 1
                continue
            # A node that cannot handle positionals itself only accepts
            # subcommands, so an unmatched token is a bad subcommand.
            if command.children and not command.accepts_positional():
                message = (
                    "'%s' is not a registered subcommand of '%s'. "
                    "See '%s help %s' for available subcommands."
                    % (token, command.full_name, PROG, command.full_name)
                )
                suggestion = get_suggestion(token, command.child_names())
                if suggestion:
                    message += "\nDid you mean '%s'?" % suggestion
                error(message)
            break

        return command, list(tokens[index:])


# ---------------------------------------------------------------------------
# argument model
# ---------------------------------------------------------------------------


class ParsedArgs(object):
    """The validated result of applying a synopsis to raw tokens."""

    def __init__(self, positionals=None, params=None, globals_=None,
                 command=None, raw=None):
        self.positionals = list(positionals or [])
        self.params = dict(params or {})
        self.globals = dict(globals_ or {})
        self.command = command
        self.raw = list(raw or [])

    # Mapping-ish sugar so handlers can do ``args["type"]``.
    def get(self, key, default=None):
        return self.params.get(key, default)

    def __getitem__(self, key):
        return self.params[key]

    def __contains__(self, key):
        return key in self.params

    def __repr__(self):  # pragma: no cover - debugging aid
        return "<ParsedArgs positionals=%r params=%r>" % (
            self.positionals,
            self.params,
        )


#: Global runtime configuration flags.  These are accepted before the first
#: positional token regardless of the selected command's synopsis.
GLOBAL_PARAMS = {
    "config": "assoc",
    "profile": "assoc",
    "output": "assoc",
    "format": "assoc",
    "log-level": "assoc",
    "color": "flag",
    "debug": "flag",
    "quiet": "flag",
    "verbose": "flag",
    "yes": "flag",
}


def strict_args_mode():
    return bool(os.environ.get(STRICT_ARGS_ENV, ""))


def split_token(token):
    """Split ``--key=value`` into ``(key, value)``; flags give ``(key, None)``."""
    body = token[2:] if token.startswith("--") else token.lstrip("-")
    if "=" in body:
        key, value = body.split("=", 1)
        return key, value
    return body, None


def is_option(token):
    return token.startswith("--") and token != "--"


class ArgumentValidator(object):
    """Validate raw tokens against a command's synopsis."""

    def __init__(self, command):
        self.command = command
        self.specs = command.specs

        self.positional_specs = [s for s in self.specs if s["type"] == "positional"]
        self.assoc_specs = {}
        self.flag_specs = {}
        self.generic_specs = []
        self.malformed = [s for s in self.specs if s["type"] == "unknown"]

        for spec in self.specs:
            if spec["type"] == "assoc":
                self.assoc_specs[spec["name"]] = spec
            elif spec["type"] == "flag":
                self.flag_specs[spec["name"]] = spec
            elif spec["type"] == "generic":
                self.generic_specs.append(spec)

    # -- introspection -----------------------------------------------------
    @property
    def repeating_positional(self):
        return any(spec["repeating"] for spec in self.positional_specs)

    def param_names(self):
        names = list(self.assoc_specs)
        names.extend(self.flag_specs)
        return names

    # -- validation --------------------------------------------------------
    def validate(self, tokens, leading=None):
        """Return a :class:`ParsedArgs` or raise :class:`ExitError`."""
        if self.malformed:
            error(
                "Invalid synopsis token '%s' for command '%s'"
                % (self.malformed[0]["token"], self.command.full_name)
            )

        positionals = []
        params = {}
        globals_ = dict(leading or {})
        problems = []
        seen_positional = bool(positionals)
        strict = strict_args_mode()

        index = 0
        while index < len(tokens):
            token = tokens[index]
            index += 1

            if token == "--":
                positionals.extend(tokens[index:])
                break

            if not is_option(token):
                positionals.append(token)
                seen_positional = True
                continue

            key, value = split_token(token)
            negated = False
            if key.startswith("no-") and key[3:] in self.flag_specs:
                if self.flag_specs[key[3:]]["negatable"] or value is None:
                    key = key[3:]
                    negated = True

            # Associative parameter declared by the synopsis.
            if key in self.assoc_specs:
                if value is None:
                    # "--type value" style: consume the following token.
                    if index < len(tokens) and not is_option(tokens[index]):
                        value = tokens[index]
                        index += 1
                    else:
                        problems.append("missing --%s parameter" % key)
                        continue
                if value == "":
                    problems.append("missing --%s parameter" % key)
                    continue
                params[key] = value
                continue

            # Boolean flag declared by the synopsis.
            if key in self.flag_specs:
                if value is None:
                    params[key] = not negated
                else:
                    params[key] = parse_bool(value, negated)
                continue

            # Generic "--<field>=<value>" catch-all.
            if self.generic_specs and value is not None:
                params[key] = value
                continue

            # Global runtime configuration flags.  Outside strict mode they
            # are accepted anywhere; in strict mode only before the first
            # positional token.
            if key in GLOBAL_PARAMS and not (strict and seen_positional):
                kind = GLOBAL_PARAMS[key]
                if kind == "assoc":
                    if value is None:
                        if index < len(tokens) and not is_option(tokens[index]):
                            value = tokens[index]
                            index += 1
                        else:
                            problems.append("missing --%s parameter" % key)
                            continue
                    globals_[key] = value
                else:
                    globals_[key] = (
                        parse_bool(value, negated) if value is not None
                        else not negated
                    )
                continue

            problem = "unknown --%s parameter" % key
            suggestion = get_suggestion(key, self.param_names())
            if suggestion:
                problem += ", did you mean --%s?" % suggestion
            problems.append(problem)

        if problems:
            error("Parameter errors:\n" + "\n".join(problems))

        self._check_positionals(positionals)
        self._check_required_assoc(params)
        self._apply_defaults(params)

        return ParsedArgs(
            positionals=positionals,
            params=params,
            globals_=globals_,
            command=self.command,
            raw=list(tokens),
        )

    # -- helpers -----------------------------------------------------------
    def _check_positionals(self, positionals):
        required = [s for s in self.positional_specs if not s["optional"]]
        if len(positionals) < len(required):
            halt(self.command.usage_text(), status=1)

        if not self.repeating_positional:
            allowed = len(self.positional_specs)
            if len(positionals) > allowed:
                extra = positionals[allowed:]
                error("Too many positional arguments: %s" % " ".join(extra))

    def _check_required_assoc(self, params):
        problems = []
        for spec in self.generic_specs:
            if spec["optional"]:
                continue
            declared = set(self.assoc_specs) | set(self.flag_specs)
            if not any(key not in declared for key in params):
                problems.append("missing --%s parameter" % spec["name"])
        for name in sorted(self.assoc_specs, key=lambda n: (n.lower(), n)):
            spec = self.assoc_specs[name]
            if spec["optional"]:
                continue
            if name not in params or params[name] in ("", None):
                problems.append("missing --%s parameter" % name)
        if problems:
            error("Parameter errors:\n" + "\n".join(problems))

    def _apply_defaults(self, params):
        for key, value in self.command.defaults.items():
            params.setdefault(key, value)
        for name, spec in self.flag_specs.items():
            if name in params:
                continue
            if name in self.command.defaults:
                continue
            params[name] = True if spec["negatable"] else False


TRUE_WORDS = ("1", "true", "yes", "on", "y", "t")
FALSE_WORDS = ("0", "false", "no", "off", "n", "f")


def parse_bool(value, negated=False):
    text = str(value).strip().lower()
    if text in TRUE_WORDS:
        result = True
    elif text in FALSE_WORDS:
        result = False
    else:
        result = bool(text)
    return (not result) if negated else result


# ---------------------------------------------------------------------------
# help rendering
# ---------------------------------------------------------------------------

#: Minimum width of the command-name column in help listings.
HELP_COLUMN_WIDTH = 20


def format_command_table(commands, indent="  ", key=None):
    """Render ``commands`` as fixed-width, column-aligned help lines."""
    rows = []
    for command in commands:
        label = key(command) if key else command.name
        rows.append((label, command.description or ""))
    if not rows:
        return []

    width = max(HELP_COLUMN_WIDTH, max(len(label) for label, _ in rows) + 2)
    lines = []
    for label, description in rows:
        if description:
            lines.append("%s%s%s" % (indent, label.ljust(width), description))
        else:
            lines.append("%s%s" % (indent, label))
    return lines


def render_root_help(registry):
    lines = [
        "usage: %s [<command>] [<subcommand>] [<args>] [--<flags>]" % PROG,
        "",
        "Available commands:",
    ]
    lines.extend(format_command_table(registry.sorted_roots()))
    lines.append("")
    lines.append("See '%s help <command>' for more information on a command." % PROG)
    return "\n".join(lines)


def render_command_help(command):
    lines = [command.usage_line()]
    if command.description:
        lines.append("")
        lines.append(command.description)
    if command.alias:
        lines.append("")
        lines.append("Alias: %s" % command.alias)
    if command.children:
        lines.append("")
        lines.append("Available subcommands:")
        lines.extend(format_command_table(command.sorted_children()))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# rewrites
# ---------------------------------------------------------------------------


def rewrite_argv(argv):
    """Apply the documented command rewrites to ``argv``."""
    argv = list(argv)

    # "--version" anywhere with no other command becomes "cli version".
    if argv and argv[0] in ("--version", "-V"):
        return ["cli", "version"]

    if "--help" in argv or "-h" in argv:
        path = []
        for token in argv:
            if token in ("--help", "-h"):
                break
            if is_option(token) or token.startswith("-"):
                continue
            path.append(token)
        if path:
            return ["help"] + path
        return ["help"]

    if "--version" in argv and not argv[:1] == ["help"]:
        return ["cli", "version"]

    return argv


def split_leading_globals(argv):
    """Peel global flags that appear before the first positional token.

    Returns ``(globals_dict, remaining_argv)``.
    """
    globals_ = {}
    index = 0
    while index < len(argv):
        token = argv[index]
        if not is_option(token):
            break
        key, value = split_token(token)
        negated = False
        if key.startswith("no-") and key[3:] in GLOBAL_PARAMS:
            key = key[3:]
            negated = True
        if key not in GLOBAL_PARAMS:
            break
        index += 1
        if GLOBAL_PARAMS[key] == "assoc":
            if value is None and index < len(argv) and not is_option(argv[index]):
                value = argv[index]
                index += 1
            globals_[key] = "" if value is None else value
        else:
            globals_[key] = (
                parse_bool(value, negated) if value is not None else not negated
            )
    return globals_, list(argv[index:])


# ---------------------------------------------------------------------------
# the registry instance and registration helpers
# ---------------------------------------------------------------------------

REGISTRY = Registry()


def register(name, synopsis="", description="", handler=None, alias=None,
             defaults=None):
    """Register a command in the global :data:`REGISTRY`."""
    return REGISTRY.register(
        name,
        synopsis=synopsis,
        description=description,
        handler=handler,
        alias=alias,
        defaults=defaults,
    )


def command(name, synopsis="", description="", alias=None, defaults=None):
    """Decorator that registers the wrapped function as a command handler."""

    def decorator(func):
        register(
            name,
            synopsis=synopsis,
            description=description,
            handler=func,
            alias=alias,
            defaults=defaults,
        )
        return func

    return decorator


def emit(text):
    """Print ``text`` on STDOUT."""
    if text:
        sys.stdout.write(text if text.endswith("\n") else text + "\n")
        sys.stdout.flush()


# ---------------------------------------------------------------------------
# command handlers
# ---------------------------------------------------------------------------


# Grouping nodes: registered so they carry a description in help output.
register("cache", description="Inspect and clear the local cache")
register("cli", description="Information about the appctl tool itself")
register("config", description="Manage global configuration values")
register("container", description="Manage containers")
register("db", description="Interact with the local database")
register("site", description="Manage sites")
register("site config", description="Manage per-site configuration")


@command(
    "help",
    synopsis="[<command>...]",
    description="Show help for appctl or a specific command",
    alias="?",
)
def cmd_help(args):
    path = list(args.positionals)
    if not path:
        emit(render_root_help(REGISTRY))
        return 0

    target = REGISTRY.find(path)
    if target is None:
        # Mirror the dispatch errors so "help bogus" reads the same way.
        REGISTRY.resolve(path)
        return 1
    emit(render_command_help(target))
    return 0


@command("cli version", description="Print the appctl version")
def cmd_cli_version(args):
    emit("%s %s" % (PROG, __version__))
    return 0


@command("cli info", description="Print interpreter and tool information")
def cmd_cli_info(args):
    emit("%s %s" % (PROG, __version__))
    emit("python %s" % sys.version.split()[0])
    return 0


@command(
    "site create",
    synopsis="<site-name> [--type=<type>] [--force] [--[no-]color]",
    description="Create a new site",
    defaults={"type": "static"},
)
def cmd_site_create(args):
    emit("created site %s (type=%s)" % (args.positionals[0], args.get("type")))
    return 0


@command(
    "site delete",
    synopsis="<site-name> [--force]",
    description="Delete an existing site",
    alias="rm",
)
def cmd_site_delete(args):
    emit("deleted site %s" % args.positionals[0])
    return 0


@command("site list", synopsis="[--format=<format>]",
         description="List all known sites", alias="ls",
         defaults={"format": "table"})
def cmd_site_list(args):
    emit("no sites")
    return 0


@command(
    "site config set",
    synopsis="<site-name> --<field>=<value>",
    description="Set configuration fields on a site",
)
def cmd_site_config_set(args):
    for key in sorted(args.params):
        emit("%s=%s" % (key, args.params[key]))
    return 0


@command(
    "site config get",
    synopsis="<site-name> <field>",
    description="Read one configuration field from a site",
)
def cmd_site_config_get(args):
    emit("%s" % args.positionals[1])
    return 0


@command(
    "config set",
    synopsis="<key> <value>",
    description="Set a global configuration value",
)
def cmd_config_set(args):
    emit("%s=%s" % (args.positionals[0], args.positionals[1]))
    return 0


@command("config get", synopsis="<key>",
         description="Read a global configuration value")
def cmd_config_get(args):
    emit("%s" % args.positionals[0])
    return 0


@command("config list", synopsis="[--format=<format>]",
         description="List all global configuration values",
         defaults={"format": "table"})
def cmd_config_list(args):
    return 0


@command("cache clear", synopsis="[--force]",
         description="Clear the local cache")
def cmd_cache_clear(args):
    emit("cache cleared")
    return 0


@command("cache stats", description="Show cache statistics")
def cmd_cache_stats(args):
    emit("entries 0")
    return 0


@command(
    "db query",
    synopsis="<sql> [--format=<format>]",
    description="Run a read-only SQL query",
    defaults={"format": "table"},
)
def cmd_db_query(args):
    return 0


@command("db migrate", synopsis="[--to=<version>]",
         description="Apply database migrations")
def cmd_db_migrate(args):
    return 0


@command(
    "container run",
    synopsis="<image> [<command>...] [--detach] [--name=<name>]",
    description="Run a container from an image",
)
def cmd_container_run(args):
    emit("running %s" % args.positionals[0])
    return 0


@command("container list", synopsis="[--all]",
         description="List containers", alias="ps")
def cmd_container_list(args):
    return 0


@command("container logs", synopsis="<name> [--follow] [--tail=<lines>]",
         description="Show logs for a container")
def cmd_container_logs(args):
    return 0


@command("upgrade", synopsis="[--to=<version>] [--dry-run]",
         description="Upgrade appctl to a newer version", alias="update")
def cmd_upgrade(args):
    return 0


@command("doctor", synopsis="[--verbose]",
         description="Check system requirements")
def cmd_doctor(args):
    emit("all checks passed")
    return 0


# ---------------------------------------------------------------------------
# dispatch
# ---------------------------------------------------------------------------


def dispatch(argv, registry=None):
    """Resolve ``argv`` to a command, validate its arguments and run it."""
    registry = registry or REGISTRY
    argv = rewrite_argv(argv)

    if not argv:
        emit(render_root_help(registry))
        return 0

    leading, rest = split_leading_globals(argv)
    # A leading "--" only separates globals from the command; drop it.
    while rest and rest[0] == "--":
        rest = rest[1:]
    if not rest:
        emit(render_root_help(registry))
        return 0

    target, remainder = registry.resolve(rest)
    if target is None:
        emit(render_root_help(registry))
        return 0

    # A pure grouping node has nothing to run: show its usage instead.
    if target.handler is None:
        if target.children:
            halt(target.usage_text(), status=0)
        halt(target.usage_text(), status=1)

    args = ArgumentValidator(target).validate(remainder, leading=leading)
    result = target.handler(args)
    return 0 if result is None else int(result)


def main(argv=None):
    """Entry point.  Returns the process exit status."""
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        return dispatch(argv)
    except ExitError as exc:
        return exc.emit()
    except BrokenPipeError:  # pragma: no cover - depends on the consumer
        try:
            sys.stdout.close()
        finally:
            return 0
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        sys.stderr.write("\nInterrupted\n")
        return 130


if __name__ == "__main__":
    sys.exit(main())
