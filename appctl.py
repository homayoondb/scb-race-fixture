#!/usr/bin/env python3
"""appctl: hierarchical command dispatcher and argument validator."""

from __future__ import annotations

import difflib
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

APP_NAME = "appctl"
VERSION = "1.0.0"
GLOBAL_FLAGS = {"verbose", "quiet", "profile", "config"}


@dataclass(frozen=True)
class ArgSpec:
    raw: str
    kind: str
    name: str
    required: bool = True
    repeating: bool = False
    default: object = None
    allow_no: bool = False
    generic: bool = False


@dataclass
class Command:
    name: str
    description: str
    synopsis: str = ""
    alias: Optional[str] = None
    handler: Optional[Callable[["Command", Dict[str, object]], int]] = None
    parent: Optional["Command"] = None
    children: Dict[str, "Command"] = field(default_factory=dict)
    aliases: Dict[str, str] = field(default_factory=dict)
    specs: List[ArgSpec] = field(default_factory=list)

    @property
    def path_parts(self) -> List[str]:
        parts: List[str] = []
        node: Optional[Command] = self
        while node and node.name:
            parts.append(node.name)
            node = node.parent
        return list(reversed(parts))

    @property
    def full_path(self) -> str:
        return " ".join(self.path_parts)

    def usage(self) -> str:
        suffix = f" {self.synopsis}" if self.synopsis else ""
        return f"usage: {APP_NAME} {self.full_path}{suffix}".rstrip()


ROOT = Command("", "")
SYNONYMS = {
    "commands": "help",
    "manual": "help",
    "sites": "site",
    "website": "site",
    "websites": "site",
    "ver": "version",
    "versions": "version",
    "new": "create",
    "add": "create",
    "remove": "delete",
    "rm": "delete",
    "ls": "list",
}


def parse_synopsis(synopsis: str) -> List[ArgSpec]:
    if not synopsis:
        return []
    return [parse_spec_token(token) for token in synopsis.split()]


def parse_spec_token(token: str) -> ArgSpec:
    raw = token
    required = True
    default: object = None
    if token.startswith("[") and token.endswith("]"):
        required = False
        token = token[1:-1]
    repeating = token.endswith("...")
    if repeating:
        token = token[:-3]
    token, default = split_default(token)
    if re.fullmatch(r"<[A-Za-z0-9_.-]+>", token):
        return ArgSpec(raw, "positional", token[1:-1], required, repeating, default)
    match = re.fullmatch(r"--([A-Za-z0-9][A-Za-z0-9_-]*)=<([A-Za-z0-9_.-]+)>", token)
    if match:
        return ArgSpec(raw, "keyed", match.group(1), required, repeating, default)
    if re.fullmatch(r"--<([A-Za-z0-9_.-]+)>=<([A-Za-z0-9_.-]+)>", token):
        return ArgSpec(raw, "keyed", "*", required, repeating, default, generic=True)
    match = re.fullmatch(r"--\[no-\]([A-Za-z0-9][A-Za-z0-9_-]*)", token)
    if match:
        return ArgSpec(raw, "flag", match.group(1), required, repeating, default if default is not None else True, allow_no=True)
    match = re.fullmatch(r"--([A-Za-z0-9][A-Za-z0-9_-]*)", token)
    if match:
        return ArgSpec(raw, "flag", match.group(1), required, repeating, default if default is not None else False)
    raise ValueError(f"Malformed synopsis token: {raw}")


def split_default(token: str) -> Tuple[str, object]:
    positional = re.fullmatch(r"(<[A-Za-z0-9_.-]+>)=(.+)", token)
    if positional:
        return positional.group(1), coerce_default(positional.group(2))
    no_flag = re.fullmatch(r"(--\[no-\][A-Za-z0-9][A-Za-z0-9_-]*)=(.+)", token)
    if no_flag:
        return no_flag.group(1), coerce_default(no_flag.group(2))
    keyed = re.fullmatch(r"(--[A-Za-z0-9][A-Za-z0-9_-]*=<[A-Za-z0-9_.-]+>)=(.+)", token)
    if keyed:
        return keyed.group(1), coerce_default(keyed.group(2))
    flag = re.fullmatch(r"(--[A-Za-z0-9][A-Za-z0-9_-]*)=(true|false|none|[^=]+)", token)
    if flag and not flag.group(2).startswith("<"):
        return flag.group(1), coerce_default(flag.group(2))
    return token, None


def coerce_default(value: str) -> object:
    lowered = value.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if lowered == "none":
        return None
    return value


def add_command(path: str, description: str, synopsis: str = "", alias: Optional[str] = None,
                handler: Optional[Callable[[Command, Dict[str, object]], int]] = None) -> Command:
    node = ROOT
    parts = path.split()
    for part in parts:
        if part not in node.children:
            child = Command(part, description="", parent=node)
            node.children[part] = child
        node = node.children[part]
    node.description = description
    node.synopsis = synopsis
    node.alias = alias
    node.handler = handler
    node.specs = parse_synopsis(synopsis)
    if alias:
        if node.parent is None:
            raise ValueError("aliases require a parent")
        node.parent.aliases[alias] = node.name
    return node


def sorted_commands(commands: Iterable[Command]) -> List[Command]:
    return sorted(commands, key=lambda command: command.full_path.casefold())


def render_listing(commands: Iterable[Command]) -> str:
    rows = [(command.name, command.description) for command in sorted_commands(commands)]
    if not rows:
        return ""
    width = max(len(name) for name, _ in rows) + 2
    return "\n".join(f"{name:<{width}}{description}" for name, description in rows)


def print_root_help() -> int:
    print("usage: appctl <command> [<subcommand>] [<args>] [--<flags>]")
    print()
    print("Available commands:")
    listing = render_listing(ROOT.children.values())
    if listing:
        print(listing)
    return 0


def print_command_help(command: Command) -> int:
    print(command.usage())
    if command.description:
        print(command.description)
    if command.children:
        print()
        print("Available subcommands:")
        listing = render_listing(command.children.values())
        if listing:
            print(listing)
    return 0


def help_handler(command: Command, values: Dict[str, object]) -> int:
    target_parts = values.get("command") or []
    if isinstance(target_parts, str):
        target_parts = [target_parts]
    if not target_parts:
        return print_root_help()
    target, remainder, error = resolve_path(list(target_parts), for_help=True)
    if error:
        print(error, file=sys.stderr)
        return 1
    if remainder:
        parent = target.full_path if target else APP_NAME
        print(f"Error: '{remainder[0]}' is not a registered subcommand of '{parent}'. See 'appctl help {parent}' for available subcommands.", file=sys.stderr)
        return 1
    return print_command_help(target)


def version_handler(command: Command, values: Dict[str, object]) -> int:
    print(f"appctl {VERSION}")
    return 0


def default_handler(command: Command, values: Dict[str, object]) -> int:
    if values:
        rendered = " ".join(f"{key}={values[key]!r}" for key in sorted(values))
        print(f"{command.full_path}: {rendered}")
    else:
        print(f"{command.full_path}: ok")
    return 0


def build_registry() -> None:
    add_command("help", "Show help for commands", "[<command>...]", alias="h", handler=help_handler)
    add_command("cli", "CLI metadata and runtime commands")
    add_command("cli version", "Show appctl version", alias="v", handler=version_handler)
    add_command("site", "Manage sites")
    add_command("site create", "Create a site", "<site-name> --type=<type> [--force] [--[no-]color=false]", alias="new", handler=default_handler)
    add_command("site configure", "Configure site fields", "<site-name> [--<field>=<value>]", alias="config", handler=default_handler)
    add_command("site delete", "Delete a site", "<site-name> [--force]", alias="rm", handler=default_handler)
    add_command("site list", "List sites", "[--format=<format>=table] [--[no-]color=true]", alias="ls", handler=default_handler)
    add_command("user", "Manage users")
    add_command("user create", "Create a user", "<username> --role=<role> [--email=<email>]", alias="new", handler=default_handler)
    add_command("user delete", "Delete a user", "<username> [--force]", alias="rm", handler=default_handler)


@dataclass
class Resolution:
    command: Optional[Command]
    args: List[str]
    error: Optional[str] = None


def lookup_child(parent: Command, token: str) -> Optional[Command]:
    if token in parent.children:
        return parent.children[token]
    alias_target = parent.aliases.get(token)
    if alias_target:
        return parent.children[alias_target]
    return None


def suggestion(token: str, choices: Iterable[str]) -> Optional[str]:
    ordered = sorted(set(choices), key=lambda choice: choice.casefold())
    synonym = SYNONYMS.get(token)
    if synonym in ordered:
        return synonym
    matches = difflib.get_close_matches(token, ordered, n=1, cutoff=0.6)
    return matches[0] if matches else None


def resolve_path(tokens: List[str], for_help: bool = False) -> Tuple[Optional[Command], List[str], Optional[str]]:
    if not tokens:
        return None, [], None
    top = lookup_child(ROOT, tokens[0])
    if top is None:
        message = f"Error: '{tokens[0]}' is not a registered appctl command. See 'appctl help' for available commands."
        guessed = suggestion(tokens[0], ROOT.children.keys())
        if guessed:
            message += f"\nDid you mean '{guessed}'?"
        return None, [], message
    node = top
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token.startswith("-") or not node.children:
            break
        child = lookup_child(node, token)
        if child is None:
            if for_help:
                break
            message = f"Error: '{token}' is not a registered subcommand of '{node.full_path}'. See 'appctl help {node.full_path}' for available subcommands."
            guessed = suggestion(token, node.children.keys())
            if guessed:
                message += f"\nDid you mean '{guessed}'?"
            return node, [], message
        node = child
        index += 1
    return node, tokens[index:], None


def rewrite_args(argv: List[str]) -> List[str]:
    if argv == ["--version"]:
        return ["cli", "version"]
    if len(argv) >= 2 and argv[-1] == "--help" and argv[0] != "help":
        return ["help"] + argv[:-1]
    return argv


def split_runtime_flags(argv: List[str]) -> List[str]:
    strict = bool(os.environ.get("APPCTL_STRICT_ARGS_MODE"))
    if strict:
        first_pos = next((index for index, token in enumerate(argv) if not token.startswith("-")), len(argv))
        leading = [token for token in argv[:first_pos] if flag_token_name(token) not in GLOBAL_FLAGS]
        return leading + argv[first_pos:]
    result: List[str] = []
    for token in argv:
        flag_name = flag_token_name(token)
        if flag_name in GLOBAL_FLAGS:
            continue
        result.append(token)
    return result


def flag_token_name(token: str) -> Optional[str]:
    if token.startswith("--no-"):
        return token[5:]
    if token.startswith("--"):
        body = token[2:]
        return body.split("=", 1)[0]
    return None


def validate(command: Command, args: Sequence[str]) -> Tuple[Optional[Dict[str, object]], int]:
    positional_specs = [spec for spec in command.specs if spec.kind == "positional"]
    keyed_specs = {spec.name: spec for spec in command.specs if spec.kind == "keyed" and not spec.generic}
    flag_specs = {spec.name: spec for spec in command.specs if spec.kind == "flag"}
    generic_spec = next((spec for spec in command.specs if spec.generic), None)

    values: Dict[str, object] = {}
    for spec in command.specs:
        if not spec.required and spec.default is not None and spec.name != "*":
            values[spec.name] = spec.default
        elif spec.kind == "flag" and not spec.required:
            values.setdefault(spec.name, spec.default)

    positionals: List[str] = []
    errors: List[str] = []
    seen_keyed: set[str] = set()

    for token in args:
        if token.startswith("--"):
            error = consume_parameter(token, keyed_specs, flag_specs, generic_spec, values, seen_keyed)
            if error:
                errors.append(error)
        elif token.startswith("-"):
            errors.append(f"malformed {token} argument")
        else:
            positionals.append(token)

    repeating_spec = next((spec for spec in positional_specs if spec.repeating), None)
    fixed_specs = [spec for spec in positional_specs if not spec.repeating]
    pos_index = 0
    for spec in fixed_specs:
        if pos_index < len(positionals):
            values[spec.name] = positionals[pos_index]
            pos_index += 1
        elif spec.required:
            print(command.usage())
            return None, 1
        elif spec.default is not None:
            values[spec.name] = spec.default
    if repeating_spec:
        rest = positionals[pos_index:]
        if rest or repeating_spec.required:
            values[repeating_spec.name] = rest
    elif pos_index < len(positionals):
        print(f"Error: Too many positional arguments: {' '.join(positionals[pos_index:])}", file=sys.stderr)
        return None, 1

    for spec in keyed_specs.values():
        if spec.required and spec.name not in seen_keyed:
            errors.append(f"missing --{spec.name} parameter")
    for spec in flag_specs.values():
        if spec.required and spec.name not in values:
            errors.append(f"missing --{spec.name} parameter")

    if errors:
        print("Error: Parameter errors:", file=sys.stderr)
        for error in errors:
            print(error, file=sys.stderr)
        return None, 1
    return values, 0


def consume_parameter(token: str, keyed_specs: Dict[str, ArgSpec], flag_specs: Dict[str, ArgSpec],
                      generic_spec: Optional[ArgSpec], values: Dict[str, object], seen_keyed: set[str]) -> Optional[str]:
    if token.startswith("--no-"):
        name = token[5:]
        spec = flag_specs.get(name)
        if spec and spec.allow_no:
            values[name] = False
            return None
        return unknown_parameter(name, keyed_specs, flag_specs)

    body = token[2:]
    if "=" in body:
        name, value = body.split("=", 1)
        if not name or value == "":
            if name in keyed_specs:
                seen_keyed.add(name)
            return f"missing --{name or '<empty>'} parameter"
        spec = keyed_specs.get(name)
        if spec:
            values[name] = value
            seen_keyed.add(name)
            return None
        if generic_spec and name:
            fields = values.setdefault(generic_spec.name, {})
            if isinstance(fields, dict):
                fields[name] = value
            return None
        return unknown_parameter(name, keyed_specs, flag_specs)

    name = body
    spec = flag_specs.get(name)
    if spec:
        values[name] = True
        return None
    keyed = keyed_specs.get(name)
    if keyed:
        return f"missing --{name} parameter"
    return unknown_parameter(name, keyed_specs, flag_specs)


def unknown_parameter(name: str, keyed_specs: Dict[str, ArgSpec], flag_specs: Dict[str, ArgSpec]) -> str:
    choices = list(keyed_specs) + list(flag_specs)
    guessed = suggestion(name, choices)
    suffix = f" Did you mean --{guessed}?" if guessed else ""
    return f"unknown --{name} parameter{suffix}"


def run(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    argv = rewrite_args(argv)
    argv = split_runtime_flags(argv)
    if not argv:
        return print_root_help()

    command, remaining, error = resolve_path(argv)
    if error:
        print(error, file=sys.stderr)
        return 1
    if command is None:
        return print_root_help()
    if command.handler is None:
        print_command_help(command)
        return 0
    values, code = validate(command, remaining)
    if code:
        return code
    assert values is not None
    return command.handler(command, values)


build_registry()


if __name__ == "__main__":
    raise SystemExit(run())
