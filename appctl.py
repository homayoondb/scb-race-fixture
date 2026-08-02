#!/usr/bin/env python3
"""appctl -- hierarchical command dispatch with synopsis-driven argument validation.

The tool resolves a command path from the leading positional tokens, validates the
remaining arguments against that command's synopsis, and only then runs a handler.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

PROG = "appctl"
VERSION = "1.0.0"

# ---------------------------------------------------------------------------
# Synopsis tokens
# ---------------------------------------------------------------------------

POSITIONAL = "positional"
KEYED = "keyed"
FLAG = "flag"
GENERIC = "generic"


class SynopsisError(ValueError):
    """Raised when a synopsis token cannot be classified."""


@dataclass
class SynToken:
    raw: str
    kind: str
    name: str
    optional: bool = False
    repeating: bool = False
    negatable: bool = False

    @property
    def required(self) -> bool:
        return not self.optional


def _split_synopsis(synopsis: str) -> List[str]:
    """Split a synopsis into tokens, keeping bracketed groups intact."""
    tokens: List[str] = []
    depth = 0
    current: List[str] = []
    for ch in synopsis:
        if ch.isspace() and depth == 0:
            if current:
                tokens.append("".join(current))
                current = []
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth = max(0, depth - 1)
        current.append(ch)
    if current:
        tokens.append("".join(current))
    return tokens


def classify_token(raw: str) -> SynToken:
    """Classify one synopsis token.

    Malformed tokens raise :class:`SynopsisError`.
    """
    text = raw.strip()
    if not text:
        raise SynopsisError("empty synopsis token")

    optional = False
    # A token is optional when the *whole* token is wrapped in brackets. The
    # `--[no-]name` form also uses brackets, so only strip a wrapper that opens
    # at position 0 and closes at the very end.
    while len(text) > 1 and text.startswith("[") and text.endswith("]"):
        inner = text[1:-1]
        if _brackets_balanced(inner):
            optional = True
            text = inner.strip()
        else:
            break

    repeating = False
    while text.endswith("..."):
        repeating = True
        text = text[:-3].strip()
        # `[<path>]...` -- brackets inside a repeating token still mark optional.
        while len(text) > 1 and text.startswith("[") and text.endswith("]"):
            inner = text[1:-1]
            if _brackets_balanced(inner):
                optional = True
                text = inner.strip()
            else:
                break

    if not text:
        raise SynopsisError("malformed synopsis token: %r" % raw)

    if text.startswith("<") and text.endswith(">") and len(text) > 2:
        name = text[1:-1].strip()
        if not name or "<" in name or ">" in name:
            raise SynopsisError("malformed synopsis token: %r" % raw)
        return SynToken(raw, POSITIONAL, name, optional, repeating)

    if text.startswith("--"):
        body = text[2:]
        if not body:
            raise SynopsisError("malformed synopsis token: %r" % raw)

        # Generic keyed field: --<field>=<value>
        if body.startswith("<") and "=" in body:
            key_part, _, value_part = body.partition("=")
            if (
                key_part.startswith("<")
                and key_part.endswith(">")
                and value_part.startswith("<")
                and value_part.endswith(">")
            ):
                return SynToken(raw, GENERIC, key_part[1:-1].strip(), optional, repeating)
            raise SynopsisError("malformed synopsis token: %r" % raw)

        # Negatable boolean flag: --[no-]name
        if body.startswith("[no-]"):
            name = body[len("[no-]"):]
            if not name or not _is_param_name(name):
                raise SynopsisError("malformed synopsis token: %r" % raw)
            return SynToken(raw, FLAG, name, optional, repeating, negatable=True)

        # Keyed parameter: --name=<value>
        if "=" in body:
            name, _, value_part = body.partition("=")
            if not _is_param_name(name):
                raise SynopsisError("malformed synopsis token: %r" % raw)
            if not (value_part.startswith("<") and value_part.endswith(">") and len(value_part) > 2):
                raise SynopsisError("malformed synopsis token: %r" % raw)
            return SynToken(raw, KEYED, name, optional, repeating)

        # Boolean flag: --name
        if _is_param_name(body):
            return SynToken(raw, FLAG, body, optional, repeating)
        raise SynopsisError("malformed synopsis token: %r" % raw)

    raise SynopsisError("malformed synopsis token: %r" % raw)


def _brackets_balanced(text: str) -> bool:
    depth = 0
    for ch in text:
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _is_param_name(name: str) -> bool:
    if not name:
        return False
    if not (name[0].isalnum()):
        return False
    return all(ch.isalnum() or ch in "-_." for ch in name)


@dataclass
class Synopsis:
    text: str
    tokens: List[SynToken] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    @classmethod
    def parse(cls, text: str) -> "Synopsis":
        syn = cls(text=text or "")
        for raw in _split_synopsis(syn.text):
            try:
                syn.tokens.append(classify_token(raw))
            except SynopsisError as exc:
                syn.errors.append(str(exc))
        return syn

    @property
    def positionals(self) -> List[SynToken]:
        return [t for t in self.tokens if t.kind == POSITIONAL]

    @property
    def params(self) -> List[SynToken]:
        return [t for t in self.tokens if t.kind in (KEYED, FLAG)]

    @property
    def accepts_generic(self) -> bool:
        return any(t.kind == GENERIC for t in self.tokens)

    @property
    def repeating_positional(self) -> bool:
        return any(t.kind == POSITIONAL and t.repeating for t in self.tokens)

    def param(self, name: str) -> Optional[SynToken]:
        for token in self.params:
            if token.name == name:
                return token
        return None

    @property
    def param_names(self) -> List[str]:
        return [t.name for t in self.params]


# ---------------------------------------------------------------------------
# Deterministic suggestions
# ---------------------------------------------------------------------------


def edit_distance(a: str, b: str) -> int:
    """Levenshtein distance."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        current = [i]
        for j, cb in enumerate(b, start=1):
            current.append(
                min(
                    previous[j] + 1,
                    current[j - 1] + 1,
                    previous[j - 1] + (ca != cb),
                )
            )
        previous = current
    return previous[-1]


def _suggestion_score(word: str, candidate: str) -> Optional[Tuple[int, int, str]]:
    """Return a sort key when *candidate* is a close match for *word*."""
    lo_word = word.lower()
    lo_cand = candidate.lower()
    if not lo_word or not lo_cand:
        return None

    distance = edit_distance(lo_word, lo_cand)
    if distance == 0:
        return (0, 0, lo_cand)

    # A short prefix of a longer command is a strong, obvious match.
    if len(lo_word) >= 2 and lo_cand.startswith(lo_word):
        return (0, distance, lo_cand)

    # Otherwise require a small edit distance relative to the input length.
    limit = 1 if len(lo_word) <= 3 else 2
    if len(lo_word) >= 8:
        limit = 3
    if distance <= limit and distance < len(lo_word):
        return (1, distance, lo_cand)
    return None


def closest(word: str, candidates: Iterable[str]) -> Optional[str]:
    """Pick the single closest candidate deterministically, or ``None``."""
    best: Optional[Tuple[Tuple[int, int, str], str]] = None
    for candidate in sorted(set(candidates), key=lambda c: (c.lower(), c)):
        score = _suggestion_score(word, candidate)
        if score is None:
            continue
        if best is None or score < best[0]:
            best = (score, candidate)
    return best[1] if best else None


# ---------------------------------------------------------------------------
# Command tree
# ---------------------------------------------------------------------------


@dataclass
class Command:
    path: Tuple[str, ...]
    synopsis_text: str = ""
    description: str = ""
    alias: Optional[str] = None
    handler: Optional[Any] = None
    defaults: Dict[str, Any] = field(default_factory=dict)
    children: Dict[str, "Command"] = field(default_factory=dict)
    parent: Optional["Command"] = None

    @property
    def name(self) -> str:
        return self.path[-1] if self.path else PROG

    @property
    def full_name(self) -> str:
        return " ".join(self.path)

    @property
    def synopsis(self) -> Synopsis:
        cached = getattr(self, "_syn_cache", None)
        if cached is None or cached.text != self.synopsis_text:
            cached = Synopsis.parse(self.synopsis_text)
            object.__setattr__(self, "_syn_cache", cached)
        return cached

    @property
    def registered(self) -> bool:
        """True once the command has been declared (not just implied by a child)."""
        return self.handler is not None or bool(self.description) or bool(self.children)

    @property
    def usage(self) -> str:
        parts = [f"usage: {PROG}", self.full_name] if self.path else [f"usage: {PROG}"]
        line = " ".join(p for p in parts if p)
        if self.synopsis_text:
            line = f"{line} {self.synopsis_text}"
        return line

    def sorted_children(self) -> List["Command"]:
        return sorted(self.children.values(), key=lambda c: (c.full_name.lower(), c.full_name))


class Registry:
    def __init__(self) -> None:
        self.root = Command(path=())
        self.aliases: Dict[str, Tuple[str, ...]] = {}
        self.synonyms: Dict[str, str] = {}

    # -- registration -------------------------------------------------
    def register(
        self,
        name: str,
        synopsis: str = "",
        description: str = "",
        alias: Optional[str] = None,
        handler: Optional[Any] = None,
        defaults: Optional[Dict[str, Any]] = None,
    ) -> Command:
        path = tuple(name.split())
        node = self.root
        for index, part in enumerate(path):
            child = node.children.get(part)
            if child is None:
                child = Command(path=path[: index + 1], parent=node)
                node.children[part] = child
            node = child
        node.synopsis_text = synopsis
        node.description = description
        node.handler = handler
        node.defaults = dict(defaults or {})
        if alias:
            node.alias = alias
            self.aliases[alias] = path
        return node

    def add_synonyms(self, mapping: Dict[str, str]) -> None:
        self.synonyms.update(mapping)

    # -- lookup -------------------------------------------------------
    def top_level_names(self) -> List[str]:
        return [c.name for c in self.root.children.values()]

    def top_level_lookup_names(self) -> List[str]:
        """Names plus aliases that may appear as the first token."""
        names = list(self.top_level_names())
        for alias, path in self.aliases.items():
            if len(path) == 1:
                names.append(alias)
        return names

    def resolve_alias(self, token: str) -> Optional[Tuple[str, ...]]:
        return self.aliases.get(token)

    def synonym_for(self, token: str) -> Optional[str]:
        """Curated synonym, only when the target command is registered."""
        target = self.synonyms.get(token.lower())
        if not target:
            return None
        node = self.root
        for part in target.split():
            node = node.children.get(part)
            if node is None:
                return None
        return target if node.registered else None

    def sorted_top_level(self) -> List[Command]:
        return self.root.sorted_children()

    def all_commands(self) -> List[Command]:
        out: List[Command] = []

        def walk(node: Command) -> None:
            for child in node.sorted_children():
                out.append(child)
                walk(child)

        walk(self.root)
        return out


# ---------------------------------------------------------------------------
# Raw argv splitting
# ---------------------------------------------------------------------------

# Global runtime configuration flags. These may appear before the first
# positional token; in strict-args mode they are *only* honoured there.
GLOBAL_PARAMS: Dict[str, str] = {
    "config": KEYED,
    "profile": KEYED,
    "output": KEYED,
    "format": KEYED,
    "log-level": KEYED,
    "verbose": FLAG,
    "quiet": FLAG,
    "debug": FLAG,
    "color": FLAG,
    "no-color": FLAG,
    "dry-run": FLAG,
}


def strict_args_mode() -> bool:
    return bool(os.environ.get("APPCTL_STRICT_ARGS_MODE"))


def is_option(token: str) -> bool:
    return token.startswith("--") and token != "--"


def split_option(token: str) -> Tuple[str, Optional[str]]:
    """Split ``--key=value`` into ``("key", "value")``; ``--flag`` into ``("flag", None)``."""
    body = token[2:]
    if "=" in body:
        key, _, value = body.partition("=")
        return key, value
    return body, None


@dataclass
class ParsedArgs:
    positionals: List[str] = field(default_factory=list)
    params: Dict[str, Any] = field(default_factory=dict)
    globals_: Dict[str, Any] = field(default_factory=dict)
    order: List[str] = field(default_factory=list)
    raw_command_options: List[str] = field(default_factory=list)


def partition_argv(argv: Sequence[str]) -> ParsedArgs:
    """Split argv into positionals, global flags, and command options.

    Options before the first positional token are candidates for global runtime
    configuration.  In strict-args mode, options *after* the first positional are
    always command-specific even when their name matches a global parameter.
    """
    result = ParsedArgs()
    strict = strict_args_mode()
    seen_positional = False
    passthrough = False

    for token in argv:
        if passthrough:
            result.positionals.append(token)
            seen_positional = True
            continue
        if token == "--":
            passthrough = True
            continue
        if is_option(token):
            key, value = split_option(token)
            before_positional = not seen_positional
            base = key[3:] if key.startswith("no-") else key
            is_global_name = key in GLOBAL_PARAMS or base in GLOBAL_PARAMS
            if is_global_name and (before_positional or not strict):
                _store_option(result.globals_, key, value)
                continue
            result.raw_command_options.append(token)
            continue
        result.positionals.append(token)
        seen_positional = True

    return result


def _store_option(bucket: Dict[str, Any], key: str, value: Optional[str]) -> None:
    if value is None:
        if key.startswith("no-"):
            bucket[key[3:]] = False
        else:
            bucket[key] = True
    else:
        bucket[key] = value


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


class UsageExit(Exception):
    """Print a usage line on STDOUT and exit 1."""

    def __init__(self, usage: str) -> None:
        super().__init__(usage)
        self.usage = usage


class ErrorExit(Exception):
    """Print ``Error: ...`` lines on STDERR and exit with *code*."""

    def __init__(self, lines: Sequence[str], code: int = 1) -> None:
        super().__init__("\n".join(lines))
        self.lines = list(lines)
        self.code = code


@dataclass
class Bound:
    """The result of validating supplied arguments against a synopsis."""

    positionals: Dict[str, Any] = field(default_factory=dict)
    params: Dict[str, Any] = field(default_factory=dict)
    extras: Dict[str, Any] = field(default_factory=dict)
    globals_: Dict[str, Any] = field(default_factory=dict)

    def get(self, name: str, default: Any = None) -> Any:
        if name in self.positionals:
            return self.positionals[name]
        if name in self.params:
            return self.params[name]
        return self.extras.get(name, default)


def validate(command: Command, parsed: ParsedArgs) -> Bound:
    syn = command.synopsis
    bound = Bound(globals_=dict(parsed.globals_))

    if syn.errors:
        raise ErrorExit([f"Error: invalid synopsis for '{command.full_name}'"])

    _bind_positionals(command, syn, parsed.positionals, bound)
    _bind_params(command, syn, parsed.raw_command_options, bound)
    _apply_defaults(command, syn, bound)
    return bound


def _bind_positionals(
    command: Command, syn: Synopsis, supplied: List[str], bound: Bound
) -> None:
    slots = syn.positionals
    values = list(supplied)
    index = 0

    for slot_i, slot in enumerate(slots):
        if slot.repeating:
            # A repeating slot consumes everything left over after reserving the
            # required slots that follow it.
            reserved = sum(1 for s in slots[slot_i + 1:] if s.required)
            take = max(0, len(values) - index - reserved)
            chunk = values[index: index + take]
            index += take
            if slot.required and not chunk:
                raise UsageExit(command.usage)
            bound.positionals[slot.name] = chunk
            continue
        if index < len(values):
            bound.positionals[slot.name] = values[index]
            index += 1
        elif slot.required:
            raise UsageExit(command.usage)

    leftover = values[index:]
    if leftover and not syn.repeating_positional:
        raise ErrorExit([f"Error: Too many positional arguments: {' '.join(leftover)}"])


def _bind_params(
    command: Command, syn: Synopsis, options: List[str], bound: Bound
) -> None:
    errors: List[str] = []
    known = syn.param_names

    for token in options:
        key, value = split_option(token)
        if not key:
            errors.append(f"unknown {token} parameter")
            continue

        negated = False
        lookup = key
        if key.startswith("no-") and syn.param(key) is None:
            candidate = syn.param(key[3:])
            if candidate is not None and candidate.kind == FLAG:
                negated = True
                lookup = key[3:]

        token_def = syn.param(lookup)
        if token_def is None:
            if syn.accepts_generic and value is not None:
                bound.extras[key] = value
                continue
            message = f"unknown --{key} parameter"
            suggestion = closest(key, known)
            if suggestion:
                message = f"{message}. Did you mean '--{suggestion}'?"
            errors.append(message)
            continue

        if token_def.kind == FLAG:
            if value is None:
                bound.params[token_def.name] = not negated
            elif value.lower() in ("true", "1", "yes", "on"):
                bound.params[token_def.name] = not negated
            elif value.lower() in ("false", "0", "no", "off"):
                bound.params[token_def.name] = negated
            else:
                errors.append(f"invalid --{key} parameter value: {value}")
            continue

        # Keyed parameter
        if value is None or value == "":
            errors.append(f"missing --{token_def.name} parameter")
            continue
        if token_def.repeating:
            bound.params.setdefault(token_def.name, []).append(value)
        else:
            bound.params[token_def.name] = value

    for token_def in syn.params:
        if token_def.kind != KEYED or not token_def.required:
            continue
        if token_def.name in command.defaults:
            continue
        current = bound.params.get(token_def.name)
        if current is None or current == "" or current == []:
            errors.append(f"missing --{token_def.name} parameter")

    if errors:
        raise ErrorExit(["Error: Parameter errors:"] + _dedupe(errors))


def _dedupe(items: Sequence[str]) -> List[str]:
    seen = set()
    out = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def _apply_defaults(command: Command, syn: Synopsis, bound: Bound) -> None:
    for name, value in command.defaults.items():
        if name in bound.positionals and bound.positionals[name] not in (None, [], ""):
            continue
        if name in bound.params and bound.params[name] not in (None, [], ""):
            continue
        slot = next((t for t in syn.positionals if t.name == name), None)
        if slot is not None:
            bound.positionals[name] = value
        else:
            bound.params[name] = value

    # Optional boolean flags default to False unless a default says otherwise.
    for token_def in syn.params:
        if token_def.kind == FLAG and token_def.name not in bound.params:
            bound.params[token_def.name] = command.defaults.get(token_def.name, False)
        if token_def.kind == KEYED and token_def.name not in bound.params:
            if token_def.name in command.defaults:
                bound.params[token_def.name] = command.defaults[token_def.name]
            elif token_def.repeating:
                bound.params[token_def.name] = []
            else:
                bound.params[token_def.name] = None

    for slot in syn.positionals:
        if slot.name not in bound.positionals:
            if slot.name in command.defaults:
                bound.positionals[slot.name] = command.defaults[slot.name]
            elif slot.repeating:
                bound.positionals[slot.name] = []
            else:
                bound.positionals[slot.name] = None


# ---------------------------------------------------------------------------
# Global parameters
# ---------------------------------------------------------------------------


@dataclass
class GlobalParam:
    """A recognized global parameter.

    ``runtime`` marks a parameter that may be supplied as a ``--name=value`` flag;
    ``file`` marks one that may be supplied by a config file.  Deprecated
    parameters keep working but warn when used as a runtime flag, and hidden ones
    keep working but stay out of help output.
    """

    name: str
    runtime: bool = False
    file: bool = False
    default: Any = None
    kind: str = KEYED
    deprecated: bool = False
    hidden: bool = False
    description: str = ""


GLOBAL_PARAM_SPECS: List[GlobalParam] = [
    GlobalParam("disabled_commands", runtime=False, file=True, default=[],
                description="Commands that are not allowed to run."),
    GlobalParam("projects_path", runtime=False, file=True, default=None,
                description="Where projects are stored."),
    GlobalParam("locale", runtime=False, file=True, default="en_US",
                description="Locale used for messages."),
    GlobalParam("cert-email", runtime=False, file=True, default=None,
                description="Contact address for certificates."),
    GlobalParam("env", runtime=False, file=True, default=None,
                description="Default environment name."),
    GlobalParam("admin-email", runtime=False, file=True, default=None,
                description="Administrator contact address."),
    GlobalParam("sysctl", runtime=False, file=True, default=None,
                description="Kernel parameters to apply."),
    GlobalParam("skip-tty", runtime=False, file=True, default=False, kind=FLAG,
                description="Do not allocate a TTY."),
    GlobalParam("custom-compose", runtime=False, file=True, default=None,
                description="Path to an extra compose file."),
    GlobalParam("installer_version", runtime=False, file=True, default="stable",
                description="Installer channel to track."),
    GlobalParam("color", runtime=True, file=True, default="auto",
                description="Colorize output: auto, always or never."),
    GlobalParam("debug", runtime=True, file=False, default=False, kind=FLAG,
                description="Print debugging information."),
    GlobalParam("quiet", runtime=True, file=False, default=False, kind=FLAG,
                description="Suppress non-essential output."),
]

GLOBAL_PARAM_INDEX: Dict[str, GlobalParam] = {p.name: p for p in GLOBAL_PARAM_SPECS}

AUTO_CREATED_DEFAULTS: Tuple[Tuple[str, Any], ...] = (
    ("locale", "en_US"),
    ("installer_version", "stable"),
)


def global_param(name: str) -> Optional[GlobalParam]:
    return GLOBAL_PARAM_INDEX.get(name)


def runtime_global_params() -> List[GlobalParam]:
    return [p for p in GLOBAL_PARAM_SPECS if p.runtime]


def file_global_params() -> List[GlobalParam]:
    return [p for p in GLOBAL_PARAM_SPECS if p.file]


def visible_global_params() -> List[GlobalParam]:
    """Global parameters that may appear in help output."""
    return [p for p in GLOBAL_PARAM_SPECS if not p.hidden]


def global_param_defaults() -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for spec in GLOBAL_PARAM_SPECS:
        default = spec.default
        out[spec.name] = list(default) if isinstance(default, list) else default
    return out


def coerce_global_value(spec: GlobalParam, value: Any) -> Any:
    """Normalize a raw config/flag value for *spec*."""
    if spec.kind == FLAG:
        return coerce_bool(value)
    if isinstance(spec.default, list) and isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return value


def coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off", ""):
        return False
    return bool(text)


# ---------------------------------------------------------------------------
# Paths and environment
# ---------------------------------------------------------------------------

ENV_ROOT_DIR = "APPCTL_ROOT_DIR"
ENV_CONFIG_PATH = "APPCTL_CONFIG_PATH"
ENV_PACKAGES_DIR = "APPCTL_PACKAGES_DIR"
ENV_RUNTIME_ALIAS = "APPCTL_RUNTIME_ALIAS"
ENV_SSH_PRE_CMD = "APPCTL_SSH_PRE_CMD"

PROJECT_CONFIG_NAMES: Tuple[str, ...] = ("appctl.local.yml", "appctl.yml")

ALIAS_NAME_RE = None  # populated lazily by :func:`is_valid_alias_name`


def root_dir() -> str:
    """Base directory for bundled resources."""
    value = os.environ.get(ENV_ROOT_DIR)
    if value:
        return os.path.abspath(os.path.expanduser(value))
    return os.path.dirname(os.path.abspath(__file__))


def global_config_path() -> str:
    """Path of the global config file."""
    value = os.environ.get(ENV_CONFIG_PATH)
    if value:
        return os.path.abspath(os.path.expanduser(value))
    return os.path.join(root_dir(), "config", "config.yml")


def packages_dir() -> str:
    """Path of the packages directory."""
    value = os.environ.get(ENV_PACKAGES_DIR)
    if value:
        return os.path.abspath(os.path.expanduser(value))
    return os.path.join(root_dir(), "packages")


def find_project_config(start: Optional[str] = None) -> Optional[str]:
    """Search upward from *start* for a project config file.

    ``appctl.local.yml`` wins over ``appctl.yml`` inside a directory, and the walk
    stops at the first directory that holds either name.
    """
    current = os.path.abspath(start or os.getcwd())
    while True:
        for name in PROJECT_CONFIG_NAMES:
            candidate = os.path.join(current, name)
            if os.path.isfile(candidate):
                return candidate
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


# ---------------------------------------------------------------------------
# YAML loading with inheritance
# ---------------------------------------------------------------------------

INHERIT_KEY = "_"


def _load_yaml_file(path: str) -> Dict[str, Any]:
    try:
        import yaml
    except ImportError:  # pragma: no cover - PyYAML is a declared dependency
        raise ErrorExit([f"Error: PyYAML is required to read '{path}'."])

    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except OSError as exc:
        raise ErrorExit([f"Error: Cannot read config file '{path}': {exc.strerror or exc}."])
    except Exception as exc:  # yaml.YAMLError and friends
        raise ErrorExit([f"Error: Cannot parse config file '{path}': {exc}."])
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ErrorExit([f"Error: Config file '{path}' must contain a mapping."])
    return data


def _merge_mappings(base: Dict[str, Any], override: Dict[str, Any], merge_arrays: bool) -> Dict[str, Any]:
    """Overlay *override* onto *base*; the more-derived mapping wins."""
    result = dict(base)
    for key, value in override.items():
        if key not in result:
            result[key] = value
            continue
        current = result[key]
        if isinstance(current, dict) and isinstance(value, dict):
            result[key] = _merge_mappings(current, value, merge_arrays)
        elif merge_arrays and isinstance(current, list) and isinstance(value, list):
            result[key] = list(current) + list(value)
        else:
            result[key] = value
    return result


def load_config_file(path: str, _seen: Optional[Tuple[str, ...]] = None) -> Dict[str, Any]:
    """Load *path*, resolving ``_: {inherit: ...}`` and ``_: {merge: true}``."""
    real = os.path.abspath(path)
    chain = _seen or ()
    if real in chain:
        raise ErrorExit([f"Error: Config file '{path}' inherits from itself."])

    data = _load_yaml_file(real)
    directive = data.get(INHERIT_KEY)
    body = {k: v for k, v in data.items() if k != INHERIT_KEY}

    if not isinstance(directive, dict):
        return body

    merge_arrays = coerce_bool(directive.get("merge", False))
    inherit = directive.get("inherit")
    if not inherit:
        return body

    parents = inherit if isinstance(inherit, list) else [inherit]
    merged: Dict[str, Any] = {}
    base_dir = os.path.dirname(real)
    for parent in parents:
        if not isinstance(parent, str) or not parent.strip():
            continue
        parent_path = os.path.expanduser(parent)
        if not os.path.isabs(parent_path):
            parent_path = os.path.join(base_dir, parent_path)
        parent_path = os.path.abspath(parent_path)
        if not os.path.isfile(parent_path):
            raise ErrorExit(
                [f"Error: Cannot read config file '{parent}' inherited by '{path}'."]
            )
        parent_data = load_config_file(parent_path, chain + (real,))
        merged = _merge_mappings(merged, parent_data, merge_arrays)

    return _merge_mappings(merged, body, merge_arrays)


# ---------------------------------------------------------------------------
# Aliases
# ---------------------------------------------------------------------------

ALL_ALIAS = "@all"


def is_valid_alias_name(name: str) -> bool:
    """True when *name* matches ``^@[A-Za-z0-9_.\\-]+$``."""
    global ALIAS_NAME_RE
    if ALIAS_NAME_RE is None:
        import re

        ALIAS_NAME_RE = re.compile(r"^@[A-Za-z0-9_.\-]+$")
    return bool(isinstance(name, str) and ALIAS_NAME_RE.match(name))


def looks_like_alias(token: str) -> bool:
    return isinstance(token, str) and token.startswith("@")


@dataclass
class Alias:
    """A connection target parsed from a config file or the runtime env var."""

    name: str
    data: Dict[str, Any] = field(default_factory=dict)
    members: Optional[List[str]] = None
    source_dir: Optional[str] = None

    @property
    def is_group(self) -> bool:
        return self.members is not None

    @property
    def is_remote(self) -> bool:
        return bool(self.ssh)

    @property
    def ssh(self) -> Optional[str]:
        for key in ("ssh", "host", "hostname"):
            value = self.data.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    @property
    def path(self) -> Optional[str]:
        value = self.data.get("path")
        return value if isinstance(value, str) and value.strip() else None


def _alias_from_value(name: str, value: Any, source_dir: Optional[str]) -> Alias:
    """Build an :class:`Alias` from a raw config value."""
    if isinstance(value, list):
        members = [str(item) for item in value]
        return Alias(name=name, members=members, source_dir=source_dir)
    if isinstance(value, dict):
        data = dict(value)
    elif isinstance(value, str):
        # A bare string is shorthand for an ssh endpoint.
        data = {"ssh": value}
    elif value is None:
        data = {}
    else:
        data = {"ssh": str(value)}

    alias = Alias(name=name, data=data, source_dir=source_dir)
    _absolutize_local_path(alias)
    return alias


def _absolutize_local_path(alias: Alias) -> None:
    """Resolve a local alias ``path`` against the directory of its config file."""
    if "path" not in alias.data or "ssh" in alias.data:
        return
    raw = alias.data.get("path")
    if not isinstance(raw, str) or not raw.strip():
        return
    expanded = os.path.expanduser(raw)
    if os.path.isabs(expanded):
        alias.data["path"] = os.path.normpath(expanded)
        return
    base = alias.source_dir or os.getcwd()
    alias.data["path"] = os.path.normpath(os.path.join(base, expanded))


def parse_runtime_aliases() -> Dict[str, Any]:
    """Read ``APPCTL_RUNTIME_ALIAS`` as a JSON object of alias definitions."""
    raw = os.environ.get(ENV_RUNTIME_ALIAS)
    if not raw or not raw.strip():
        return {}
    import json

    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ErrorExit([f"Error: Cannot parse {ENV_RUNTIME_ALIAS}: {exc}."])
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ErrorExit([f"Error: {ENV_RUNTIME_ALIAS} must be a JSON object."])
    return data


# ---------------------------------------------------------------------------
# Resolved configuration
# ---------------------------------------------------------------------------


@dataclass
class Config:
    """Global parameters and aliases resolved from every source."""

    values: Dict[str, Any] = field(default_factory=global_param_defaults)
    aliases: Dict[str, Alias] = field(default_factory=dict)
    global_path: Optional[str] = None
    project_path: Optional[str] = None
    warnings: List[str] = field(default_factory=list)

    def get(self, name: str, default: Any = None) -> Any:
        if name in self.values:
            return self.values[name]
        return default

    @property
    def disabled_commands(self) -> List[str]:
        value = self.values.get("disabled_commands") or []
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        if isinstance(value, list):
            return [str(item) for item in value]
        return []

    @property
    def debug(self) -> bool:
        return coerce_bool(self.values.get("debug"))

    @property
    def quiet(self) -> bool:
        return coerce_bool(self.values.get("quiet"))

    def alias_names(self) -> List[str]:
        """Registered alias names, ``@all`` excluded, case-insensitively sorted."""
        names = [n for n in self.aliases if n != ALL_ALIAS]
        return sorted(names, key=lambda n: (n.lower(), n))

    def target_alias_names(self) -> List[str]:
        """Concrete (non-group) alias names, case-insensitively sorted.

        Groups are excluded because they are indirections onto these names, so a
        broadcast would otherwise visit a member out of alphabetical order.
        """
        return [n for n in self.alias_names() if not self.aliases[n].is_group]

    def has_real_aliases(self) -> bool:
        return bool(self.alias_names())


def _apply_file_values(config: Config, data: Dict[str, Any]) -> None:
    """Overlay recognized file-settable parameters from one config mapping."""
    for key, value in data.items():
        if looks_like_alias(key):
            continue
        spec = global_param(key)
        if spec is None or not spec.file:
            continue
        config.values[spec.name] = coerce_global_value(spec, value)


def _apply_file_aliases(config: Config, data: Dict[str, Any], source_dir: Optional[str]) -> None:
    """Register aliases declared as ``@name`` keys in one config mapping."""
    for key, value in data.items():
        if not looks_like_alias(key):
            continue
        config.aliases[key] = _alias_from_value(key, value, source_dir)


def ensure_global_config(path: str) -> Dict[str, Any]:
    """Load the global config, creating auto-defaults on first run.

    ``locale`` and ``installer_version`` are written with their defaults when the
    file does not already carry them.
    """
    data: Dict[str, Any] = {}
    exists = os.path.isfile(path)
    if exists:
        data = load_config_file(path)

    raw = _load_yaml_file(path) if exists else {}
    missing = [(k, v) for k, v in AUTO_CREATED_DEFAULTS if k not in raw]
    if not missing:
        return data

    for key, value in missing:
        raw[key] = value
        data.setdefault(key, value)
    _write_global_config(path, raw)
    return data


def _write_global_config(path: str, data: Dict[str, Any]) -> None:
    try:
        import yaml
    except ImportError:  # pragma: no cover - PyYAML is a declared dependency
        raise ErrorExit([f"Error: PyYAML is required to write '{path}'."])

    directory = os.path.dirname(path) or "."
    try:
        os.makedirs(directory, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            yaml.safe_dump(data, handle, default_flow_style=False, sort_keys=False)
    except OSError as exc:
        raise ErrorExit(
            [f"Error: Cannot write config file '{path}': {exc.strerror or exc}."]
        )


def load_config(runtime_values: Optional[Dict[str, Any]] = None) -> Config:
    """Resolve global parameters and aliases from every source.

    Precedence, highest first: runtime flags, project config, global config,
    built-in defaults.
    """
    config = Config()

    global_path = global_config_path()
    config.global_path = global_path
    global_data = ensure_global_config(global_path)
    _apply_file_values(config, global_data)
    _apply_file_aliases(config, global_data, os.path.dirname(global_path))

    project_path = find_project_config()
    if project_path:
        config.project_path = project_path
        project_data = load_config_file(project_path)
        _apply_file_values(config, project_data)
        _apply_file_aliases(config, project_data, os.path.dirname(project_path))

    for name, value in parse_runtime_aliases().items():
        key = name if looks_like_alias(name) else "@" + str(name)
        config.aliases[key] = _alias_from_value(key, value, os.getcwd())

    for name, value in (runtime_values or {}).items():
        spec = global_param(name)
        if spec is None or not spec.runtime:
            continue
        config.values[spec.name] = coerce_global_value(spec, value)

    _auto_register_all(config)
    return config


def _auto_register_all(config: Config) -> None:
    """Register ``@all`` implicitly when aliases exist and it was not declared."""
    if not config.has_real_aliases():
        return
    if ALL_ALIAS in config.aliases:
        return
    config.aliases[ALL_ALIAS] = Alias(
        name=ALL_ALIAS, members=config.target_alias_names()
    )


# ---------------------------------------------------------------------------
# Help rendering
# ---------------------------------------------------------------------------

HELP_COLUMN_MIN = 12


def _column_width(names: Sequence[str]) -> int:
    widest = max((len(n) for n in names), default=0)
    return max(HELP_COLUMN_MIN, widest + 2)


def format_command_list(commands: Sequence[Command]) -> List[str]:
    names = [c.name for c in commands]
    width = _column_width(names)
    lines = []
    for command in commands:
        if command.description:
            lines.append(f"  {command.name.ljust(width)}{command.description}")
        else:
            lines.append(f"  {command.name}")
    return lines


def format_global_params() -> List[str]:
    """Render the runtime global parameters, omitting hidden ones."""
    specs = [p for p in visible_global_params() if p.runtime]
    if not specs:
        return []
    labels = {
        p.name: f"--{p.name}" if p.kind == FLAG else f"--{p.name}=<{p.name}>"
        for p in specs
    }
    width = _column_width(list(labels.values()))
    lines = ["", "Global parameters:"]
    for spec in specs:
        label = labels[spec.name].ljust(width)
        lines.append(f"  {label}{spec.description}".rstrip())
    return lines


def render_root_help(registry: Registry) -> List[str]:
    lines = [
        f"usage: {PROG} [<command>] [<subcommand>] [<args>] [--<flags>]",
        "",
        "Commands:",
    ]
    lines.extend(format_command_list(registry.sorted_top_level()))
    lines.extend(format_global_params())
    lines.extend(["", f"See '{PROG} help <command>' for more information on a command."])
    return lines


def render_command_help(command: Command) -> List[str]:
    lines = [command.usage]
    if command.description:
        lines.extend(["", command.description])
    if command.children:
        children = command.sorted_children()
        lines.extend(["", "Subcommands:"])
        lines.extend(format_command_list(children))
    if command.alias:
        lines.extend(["", f"Alias: {command.alias}"])
    return lines


def print_lines(lines: Sequence[str], stream=None) -> None:
    out = stream or sys.stdout
    for line in lines:
        print(line, file=out)


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


def _emit(bound: Bound, *lines: str) -> int:
    for line in lines:
        print(line)
    return 0


def handle_help(registry: Registry, command: Command, bound: Bound) -> int:
    topic = bound.positionals.get("command") or []
    if isinstance(topic, str):
        topic = [topic]
    topic = [t for t in topic if t]
    if not topic:
        print_lines(render_root_help(registry))
        return 0

    node, remaining, error = walk_path(registry, topic)
    if error is not None:
        raise error
    if remaining:
        raise ErrorExit(unknown_subcommand_lines(registry, node, remaining[0]))
    print_lines(render_command_help(node))
    return 0


def handle_version(registry: Registry, command: Command, bound: Bound) -> int:
    print(f"{PROG} version {VERSION}")
    return 0


def make_stub(template: str):
    """Build a handler that renders *template* with the bound arguments."""

    def handler(registry: Registry, command: Command, bound: Bound) -> int:
        values: Dict[str, Any] = {}
        values.update({k: v for k, v in bound.positionals.items()})
        values.update({k: v for k, v in bound.params.items()})
        rendered = template
        for key, value in values.items():
            placeholder = "{" + key + "}"
            if placeholder in rendered:
                if isinstance(value, list):
                    value = " ".join(str(v) for v in value)
                rendered = rendered.replace(placeholder, "" if value is None else str(value))
        print(rendered)
        return 0

    return handler


def build_registry() -> Registry:
    reg = Registry()

    reg.register(
        "cli",
        description="Inspect the appctl CLI itself.",
    )
    reg.register(
        "cli version",
        description="Print the appctl version.",
        handler=handle_version,
    )
    reg.register(
        "cli info",
        synopsis="[--verbose]",
        description="Show CLI build information.",
        handler=make_stub(f"{PROG} {VERSION}"),
    )

    reg.register(
        "help",
        synopsis="[<command>...]",
        description="Show help for a command.",
        handler=handle_help,
    )

    reg.register(
        "site",
        description="Manage sites.",
        alias="sites",
    )
    reg.register(
        "site create",
        synopsis="<site-name> [--type=<type>] [--region=<region>] [--force] [--[no-]color]",
        description="Create a new site.",
        handler=make_stub("created site {site-name}"),
        defaults={"type": "static", "region": "us-east-1"},
    )
    reg.register(
        "site delete",
        synopsis="<site-name> [--force]",
        description="Delete a site.",
        handler=make_stub("deleted site {site-name}"),
    )
    reg.register(
        "site list",
        synopsis="[--format=<format>]",
        description="List all sites.",
        handler=make_stub("sites"),
        defaults={"format": "table"},
    )
    reg.register(
        "site show",
        synopsis="<site-name>",
        description="Show details for a site.",
        handler=make_stub("site {site-name}"),
    )

    reg.register(
        "config",
        description="Manage configuration values.",
        alias="cfg",
    )
    reg.register(
        "config get",
        synopsis="<key>",
        description="Read a configuration value.",
        handler=make_stub("{key}"),
    )
    reg.register(
        "config set",
        synopsis="<key> <value>",
        description="Write a configuration value.",
        handler=make_stub("{key}={value}"),
    )
    reg.register(
        "config list",
        synopsis="[--format=<format>]",
        description="List configuration values.",
        handler=make_stub("config"),
        defaults={"format": "table"},
    )
    reg.register(
        "config unset",
        synopsis="<key>",
        description="Remove a configuration value.",
        handler=make_stub("unset {key}"),
    )

    reg.register(
        "deploy",
        synopsis="<site-name> [--env=<env>] [--force] [--dry-run]",
        description="Deploy a site.",
        alias="publish",
        handler=make_stub("deploying {site-name}"),
        defaults={"env": "production"},
    )

    reg.register(
        "status",
        synopsis="[<site-name>]",
        description="Show current status.",
        handler=make_stub("status"),
    )

    reg.register(
        "login",
        synopsis="[--token=<token>]",
        description="Authenticate with the service.",
        handler=make_stub("logged in"),
    )
    reg.register(
        "logout",
        description="Sign out of the service.",
        handler=make_stub("logged out"),
    )

    reg.register(
        "db",
        description="Manage the local database.",
    )
    reg.register(
        "db migrate",
        synopsis="[--to=<revision>] [--dry-run]",
        description="Apply database migrations.",
        handler=make_stub("migrated"),
    )
    reg.register(
        "db backup",
        synopsis="<destination>",
        description="Back up the database.",
        handler=make_stub("backed up to {destination}"),
    )

    reg.register(
        "container",
        description="Manage containers.",
        alias="ctr",
    )
    reg.register(
        "container run",
        synopsis="<image> [<command>...] [--name=<name>] [--<field>=<value>]",
        description="Run a container.",
        handler=make_stub("running {image}"),
    )
    reg.register(
        "container stop",
        synopsis="<name>...",
        description="Stop one or more containers.",
        handler=make_stub("stopped {name}"),
    )
    reg.register(
        "container list",
        synopsis="[--all]",
        description="List containers.",
        handler=make_stub("containers"),
    )

    reg.register(
        "upgrade",
        synopsis="[--to=<version>] [--check]",
        description="Upgrade appctl to a newer version.",
        handler=make_stub("upgraded"),
    )

    reg.register(
        "doctor",
        synopsis="[--verbose]",
        description="Check system requirements.",
        handler=make_stub("ok"),
    )

    reg.add_synonyms(
        {
            "remove": "site delete",
            "rm": "site delete",
            "del": "site delete",
            "ls": "site list",
            "new": "site create",
            "add": "site create",
            "info": "status",
            "ps": "container list",
            "signin": "login",
            "signout": "logout",
            "configure": "config",
            "settings": "config",
            "publish": "deploy",
            "release": "deploy",
            "update": "upgrade",
            "check": "doctor",
            "version": "cli version",
        }
    )
    return reg


# ---------------------------------------------------------------------------
# Alias resolution and execution
# ---------------------------------------------------------------------------

ALIAS_SUGGESTION_DISTANCE = 2


def alias_suggestion(config: Config, name: str) -> Optional[str]:
    """Closest registered alias within Levenshtein distance 2, if any."""
    target = name.lstrip("@").lower()
    best: Optional[Tuple[int, str]] = None
    for candidate in config.alias_names():
        distance = edit_distance(target, candidate.lstrip("@").lower())
        if distance > ALIAS_SUGGESTION_DISTANCE:
            continue
        if best is None or distance < best[0]:
            best = (distance, candidate)
    return best[1] if best else None


def unknown_alias_error(config: Config, name: str) -> ErrorExit:
    lines = [f"Error: Alias '{name}' not found."]
    suggestion = alias_suggestion(config, name)
    if suggestion:
        lines.append(f"Did you mean '{suggestion}'?")
    return ErrorExit(lines)


def resolve_alias_targets(config: Config, name: str) -> List[Alias]:
    """Expand *name* into the ordered list of concrete aliases to run against.

    Groups expand to their members in order of first appearance with later
    duplicates dropped; ``@all`` covers every registered alias.
    """
    if name == ALL_ALIAS and not config.has_real_aliases():
        raise ErrorExit([f"Error: Cannot use '{ALL_ALIAS}' when no aliases are registered."])

    alias = config.aliases.get(name)
    if alias is None:
        raise unknown_alias_error(config, name)

    if not alias.is_group:
        return [alias]

    members = alias.members or []
    ordered: List[str] = []
    for member in members:
        key = member if looks_like_alias(member) else "@" + str(member)
        if key not in ordered:
            ordered.append(key)

    invalid = [
        key
        for key in ordered
        if not is_valid_alias_name(key)
        or key == name
        or (key != ALL_ALIAS and key not in config.aliases)
    ]
    if invalid:
        joined = ", ".join(invalid)
        raise ErrorExit(
            [f"Error: Group '{name}' contains one or more invalid aliases: {joined}."]
        )

    targets: List[Alias] = []
    seen: set = {name}
    for key in ordered:
        for target in _expand_member(config, key, seen):
            if target.name not in [t.name for t in targets]:
                targets.append(target)
    return targets


def _expand_member(config: Config, key: str, seen: set) -> List[Alias]:
    if key in seen:
        return []
    seen.add(key)
    alias = config.aliases.get(key)
    if alias is None:
        return []
    if not alias.is_group:
        return [alias]
    out: List[Alias] = []
    for member in alias.members or []:
        child = member if looks_like_alias(member) else "@" + str(member)
        out.extend(_expand_member(config, child, seen))
    return out


SSH_CONNECT_FAILURE = 255


def build_remote_command(alias: Alias, argv: Sequence[str]) -> List[str]:
    """Build the transport argv that runs *argv* on the alias endpoint."""
    import shlex

    endpoint = alias.ssh or ""
    user_host = endpoint
    port: Optional[str] = None
    if "://" in user_host:
        _, _, user_host = user_host.partition("://")
    user_host = user_host.rstrip("/")
    if ":" in user_host:
        user_host, _, maybe_port = user_host.rpartition(":")
        if maybe_port.isdigit():
            port = maybe_port
        else:
            user_host = f"{user_host}:{maybe_port}"

    remote_parts: List[str] = []
    pre_cmd = os.environ.get(ENV_SSH_PRE_CMD)
    if pre_cmd and pre_cmd.strip():
        remote_parts.append(pre_cmd.strip())

    path = alias.data.get("path")
    if isinstance(path, str) and path.strip():
        remote_parts.append("cd %s" % shlex.quote(path.strip()))

    binary = alias.data.get("bin") or alias.data.get("command") or f"{PROG}.py"
    invocation = " ".join([_remote_binary(binary)] + [shlex.quote(a) for a in argv])
    remote_parts.append(invocation)

    command = ["ssh"]
    identity = alias.data.get("identity") or alias.data.get("key")
    if isinstance(identity, str) and identity.strip():
        command.extend(["-i", identity.strip()])
    if port:
        command.extend(["-p", port])
    if coerce_bool(alias.data.get("skip-tty")):
        command.append("-T")
    command.append(user_host)
    command.append(" && ".join(remote_parts))
    return command


def _remote_binary(binary: Any) -> str:
    text = str(binary).strip()
    if not text:
        text = f"{PROG}.py"
    if text.endswith(".py"):
        return f"python {text}"
    return text


def run_remote(alias: Alias, argv: Sequence[str]) -> int:
    """Execute *argv* on a remote endpoint, reporting connection failures."""
    import subprocess

    command = build_remote_command(alias, argv)
    try:
        completed = subprocess.run(command)
    except FileNotFoundError:
        print(
            "Error: Cannot connect over SSH using provided configuration.",
            file=sys.stderr,
        )
        return SSH_CONNECT_FAILURE
    code = completed.returncode
    if code == SSH_CONNECT_FAILURE:
        print(
            "Error: Cannot connect over SSH using provided configuration.",
            file=sys.stderr,
        )
    return code


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def unknown_top_level_lines(registry: Registry, name: str) -> List[str]:
    lines = [
        f"Error: '{name}' is not a registered {PROG} command. "
        f"See '{PROG} help' for available commands."
    ]
    suggestion = closest(name, registry.top_level_lookup_names())
    if suggestion is None:
        suggestion = registry.synonym_for(name)
    if suggestion:
        lines.append(f"Did you mean '{suggestion}'?")
    return lines


def unknown_subcommand_lines(registry: Registry, parent: Command, name: str) -> List[str]:
    parent_path = parent.full_name
    lines = [
        f"Error: '{name}' is not a registered subcommand of '{parent_path}'. "
        f"See '{PROG} help {parent_path}' for available subcommands."
    ]
    candidates = list(parent.children.keys())
    for child in parent.children.values():
        if child.alias:
            candidates.append(child.alias)
    suggestion = closest(name, candidates)
    if suggestion:
        lines.append(f"Did you mean '{suggestion}'?")
    return lines


def walk_path(
    registry: Registry, tokens: Sequence[str]
) -> Tuple[Command, List[str], Optional[Exception]]:
    """Resolve the deepest matching command from *tokens*.

    Returns ``(command, remaining_tokens, error)``. ``error`` is set when the very
    first token is unregistered, or when a token cannot continue a valid parent.
    """
    if not tokens:
        return registry.root, [], None

    first = tokens[0]
    node = registry.root.children.get(first)
    if node is None:
        alias_path = registry.resolve_alias(first)
        if alias_path is not None:
            node = registry.root
            for part in alias_path:
                node = node.children[part]
        else:
            return registry.root, list(tokens), ErrorExit(
                unknown_top_level_lines(registry, first)
            )

    index = 1
    while index < len(tokens):
        token = tokens[index]
        child = node.children.get(token)
        if child is None:
            alias_path = registry.resolve_alias(token)
            if alias_path is not None and len(alias_path) == len(node.path) + 1:
                candidate = registry.root
                ok = True
                for part in alias_path:
                    candidate = candidate.children.get(part)
                    if candidate is None:
                        ok = False
                        break
                if ok and candidate.parent is node:
                    node = candidate
                    index += 1
                    continue
            break
        node = child
        index += 1

    return node, list(tokens[index:]), None


def apply_rewrites(argv: Sequence[str]) -> List[str]:
    """Rewrite `<command> --help` to `help <command>` and `--version` to `cli version`."""
    args = list(argv)
    if not args:
        return args

    if args[0] == "--version":
        return ["cli", "version"] + args[1:]

    if "--help" in args or "-h" in args:
        leading: List[str] = []
        rest: List[str] = []
        removed = False
        for token in args:
            if not removed and token in ("--help", "-h"):
                removed = True
                continue
            if removed:
                rest.append(token)
            else:
                leading.append(token)
        if removed:
            path = [t for t in leading if not is_option(t)]
            if leading and leading[0] == "help":
                return leading + rest
            return ["help"] + path

    return args


def extract_global_flags(
    argv: Sequence[str], reserved: Optional[Iterable[str]] = None
) -> Tuple[List[str], Dict[str, Any], List[str]]:
    """Pull recognized runtime global flags out of *argv*.

    Names in *reserved* are declared by the target command's synopsis and stay in
    the argv so the command binds them itself.  Returns the remaining argv, the
    collected values, and any deprecation warnings triggered by the flags used.
    """
    remaining: List[str] = []
    values: Dict[str, Any] = {}
    warnings: List[str] = []
    passthrough = False
    reserved_names = set(reserved or ())

    for token in argv:
        if passthrough:
            remaining.append(token)
            continue
        if token == "--":
            passthrough = True
            remaining.append(token)
            continue
        if not is_option(token):
            remaining.append(token)
            continue

        key, value = split_option(token)
        negated = False
        spec = global_param(key)
        if spec is None and key.startswith("no-"):
            candidate = global_param(key[3:])
            if candidate is not None and candidate.kind == FLAG:
                spec = candidate
                negated = True
        if spec is None or not spec.runtime or spec.name in reserved_names:
            remaining.append(token)
            continue

        if spec.kind == FLAG:
            values[spec.name] = (not negated) if value is None else (
                coerce_bool(value) != negated
            )
        else:
            values[spec.name] = True if value is None else value

        if spec.deprecated:
            warning = f"Warning: The --{key} global parameter is deprecated."
            if warning not in warnings:
                warnings.append(warning)

    return remaining, values, warnings


def find_disabled(config: Config, node: Command) -> Optional[str]:
    """Return the disabled entry that blocks *node*, if any.

    Both a full command path and any ancestor path count as a match, so
    disabling ``site`` also disables ``site list``.
    """
    disabled = config.disabled_commands
    if not disabled:
        return None

    normalized = {}
    for entry in disabled:
        text = str(entry).strip()
        if text:
            normalized[" ".join(text.split())] = text

    path = list(node.path)
    for depth in range(len(path), 0, -1):
        candidate = " ".join(path[:depth])
        if candidate in normalized:
            return normalized[candidate]
    return None


def disabled_command_error(name: str) -> ErrorExit:
    return ErrorExit([f"Error: The '{name}' command has been disabled."])


def dispatch(
    registry: Registry,
    argv: Sequence[str],
    config: Optional[Config] = None,
) -> int:
    args = apply_rewrites(argv)
    if not args:
        print_lines(render_root_help(registry))
        return 0

    if config is not None:
        node_check = _peek_command(registry, args)
        if node_check is not None:
            blocked = find_disabled(config, node_check)
            if blocked:
                raise disabled_command_error(blocked)

    parsed_all = partition_argv(args)
    if not parsed_all.positionals:
        print_lines(render_root_help(registry))
        return 0

    node, remaining, error = walk_path(registry, parsed_all.positionals)
    if error is not None:
        raise error

    if remaining and node.children and node.handler is None:
        raise ErrorExit(unknown_subcommand_lines(registry, node, remaining[0]))

    if node.handler is None:
        if node.children:
            print_lines(render_command_help(node))
            return 0
        raise ErrorExit(unknown_top_level_lines(registry, node.name))

    if remaining and node.children:
        # The node has a handler but the token isn't one of its subcommands; only
        # treat it as an error when the node accepts no positional arguments.
        if not node.synopsis.positionals:
            raise ErrorExit(unknown_subcommand_lines(registry, node, remaining[0]))

    command_parsed = ParsedArgs(
        positionals=list(remaining),
        globals_=dict(parsed_all.globals_),
        raw_command_options=list(parsed_all.raw_command_options),
    )
    bound = validate(node, command_parsed)
    result = node.handler(registry, node, bound)
    return int(result or 0)


def _peek_command(registry: Registry, args: Sequence[str]) -> Optional[Command]:
    """Resolve the command *args* would run, without validating arguments."""
    positionals = [t for t in args if not is_option(t) and t != "--"]
    if not positionals:
        return None
    node, _, error = walk_path(registry, positionals)
    if error is not None or node is registry.root:
        return None
    return node


def command_param_names(registry: Registry, args: Sequence[str]) -> List[str]:
    """Parameter names declared by the command *args* targets.

    A command that declares its own ``--color`` keeps it, so global extraction
    does not swallow a command-scoped parameter of the same name.
    """
    tokens = [t for t in args if not is_option(t) and t != "--"]
    if tokens and looks_like_alias(tokens[0]):
        tokens = tokens[1:]
    if not tokens:
        return []
    node, _, error = walk_path(registry, tokens)
    if error is not None or node is registry.root:
        return []
    return node.synopsis.param_names


def run_once(
    registry: Registry,
    args: Sequence[str],
    config: Config,
    alias: Optional[Alias] = None,
) -> int:
    """Run one command invocation, locally or through an alias endpoint."""
    if alias is not None and alias.is_remote:
        return run_remote(alias, args)
    return dispatch(registry, args, config)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    registry = build_registry()
    try:
        rest, runtime_values, warnings = extract_global_flags(
            args, command_param_names(registry, args)
        )
        for warning in warnings:
            print(warning, file=sys.stderr)

        config = load_config(runtime_values)

        alias_token: Optional[str] = None
        if rest and looks_like_alias(rest[0]):
            alias_token = rest[0]
            rest = rest[1:]

        if alias_token is None:
            return dispatch(registry, rest, config)

        if not is_valid_alias_name(alias_token):
            raise unknown_alias_error(config, alias_token)

        targets = resolve_alias_targets(config, alias_token)
        if not rest:
            print_lines(render_root_help(registry))
            return 0

        status = 0
        for target in targets:
            code = run_once(registry, rest, config, target)
            if code:
                status = code
        return status
    except UsageExit as exc:
        print(exc.usage)
        return 1
    except ErrorExit as exc:
        print_lines(exc.lines, stream=sys.stderr)
        return exc.code
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
