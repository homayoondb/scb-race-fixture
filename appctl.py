#!/usr/bin/env python3
"""appctl: hierarchical command dispatch and argument validation."""

from __future__ import annotations

import difflib
import os
import sys
from dataclasses import dataclass, field
from typing import Callable, Iterable

APP_NAME = "appctl"
VERSION = "1.0.0"
GLOBAL_FLAGS = {"verbose", "config", "profile"}


@dataclass
class SynopsisToken:
    raw: str
    kind: str
    name: str
    required: bool = True
    repeating: bool = False
    default: object = None
    boolean_no: bool = False
    value_name: str | None = None

    @property
    def display(self) -> str:
        return self.raw


@dataclass
class Command:
    path: tuple[str, ...]
    description: str
    synopsis: str = ""
    handler: Callable[["Command", dict[str, object]], int] | None = None
    aliases: tuple[str, ...] = ()
    defaults: dict[str, object] = field(default_factory=dict)
    parent: "Command | None" = None
    children: dict[str, "Command"] = field(default_factory=dict)
    child_aliases: dict[str, str] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.path[-1] if self.path else ""

    @property
    def full_name(self) -> str:
        return " ".join(self.path)

    def usage(self) -> str:
        suffix = f" {self.synopsis}" if self.synopsis else ""
        path = f" {self.full_name}" if self.full_name else ""
        return f"usage: {APP_NAME}{path}{suffix}"


class ValidationError(Exception):
    def __init__(self, message: str, *, stream: str = "stderr", code: int = 1):
        super().__init__(message)
        self.message = message
        self.stream = stream
        self.code = code


class ParameterValidationError(ValidationError):
    def __init__(self, errors: list[str]):
        unique_errors = list(dict.fromkeys(errors))
        super().__init__("Error: Parameter errors:\n" + "\n".join(unique_errors), stream="stderr", code=1)
        self.errors = unique_errors


ROOT = Command((), "")
COMMANDS: dict[tuple[str, ...], Command] = {(): ROOT}
SYNONYMS = {
    "sites": "site",
    "website": "site",
    "websites": "site",
    "new": "create",
    "add": "create",
    "remove": "delete",
    "rm": "delete",
    "ls": "list",
    "commands": "help",
    "--help": "help",
    "version": "cli",
}


def parse_synopsis(synopsis: str, defaults: dict[str, object] | None = None) -> list[SynopsisToken]:
    defaults = defaults or {}
    parsed: list[SynopsisToken] = []
    for original in synopsis.split():
        token = original
        required = True
        repeating = False
        if token.startswith("[") and token.endswith("]"):
            required = False
            token = token[1:-1]
        if token.endswith("..."):
            repeating = True
            token = token[:-3]

        kind = "malformed"
        name = token
        boolean_no = False
        value_name: str | None = None
        if token.startswith("--"):
            body = token[2:]
            if body == "<field>=<value>":
                kind = "generic_keyed"
                name = "field"
                value_name = "value"
            elif "=" in body:
                key, value = body.split("=", 1)
                if key and value.startswith("<") and value.endswith(">") and len(value) > 2:
                    kind = "keyed"
                    name = key
                    value_name = value[1:-1]
            elif body.startswith("[no-]") and len(body) > 5:
                kind = "boolean"
                name = body[5:]
                boolean_no = True
            elif body and "<" not in body and ">" not in body and "=" not in body:
                kind = "boolean"
                name = body
        elif token.startswith("<") and token.endswith(">") and len(token) > 2:
            kind = "positional"
            name = token[1:-1]

        parsed.append(
            SynopsisToken(
                raw=original,
                kind=kind,
                name=name,
                required=required,
                repeating=repeating,
                default=defaults.get(name),
                boolean_no=boolean_no,
                value_name=value_name,
            )
        )
    return parsed


def register(
    path: str,
    description: str,
    synopsis: str = "",
    handler: Callable[[Command, dict[str, object]], int] | None = None,
    aliases: Iterable[str] = (),
    defaults: dict[str, object] | None = None,
) -> Command:
    parts = tuple(path.split())
    if not parts:
        raise ValueError("cannot register empty command path")
    parent = ROOT
    built: list[str] = []
    for part in parts[:-1]:
        built.append(part)
        child_path = tuple(built)
        child = parent.children.get(part)
        if child is None:
            child = Command(child_path, "", parent=parent)
            parent.children[part] = child
            COMMANDS[child_path] = child
        parent = child
    command = Command(
        parts,
        description,
        synopsis,
        handler,
        tuple(aliases),
        defaults or {},
        parent=parent,
    )
    parent.children[parts[-1]] = command
    for alias in command.aliases:
        parent.child_aliases[alias] = parts[-1]
    COMMANDS[parts] = command
    return command


def sorted_commands(commands: Iterable[Command]) -> list[Command]:
    return sorted(commands, key=lambda command: (command.full_name.casefold(), command.full_name))


def render_command_listing(commands: Iterable[Command]) -> str:
    visible = sorted_commands(commands)
    if not visible:
        return ""
    width = max(len(command.name) for command in visible) + 2
    return "\n".join(f"  {command.name:<{width}}{command.description}" for command in visible)


def render_help(command: Command | None = None) -> str:
    if command is None or command is ROOT:
        lines = ["usage: appctl <command> [<subcommand>] [<args>] [--<flags>]", "", "Commands:"]
        lines.append(render_command_listing(ROOT.children.values()))
        return "\n".join(line for line in lines if line != "") + "\n"

    lines = [command.usage(), ""]
    if command.description:
        lines.extend([command.description, ""])
    if command.children:
        lines.append("Subcommands:")
        lines.append(render_command_listing(command.children.values()))
    return "\n".join(line for line in lines if line != "") + "\n"


def close_suggestion(name: str, candidates: Iterable[str]) -> str | None:
    ordered = sorted(set(candidates), key=lambda item: (item.casefold(), item))
    matches = difflib.get_close_matches(name, ordered, n=1, cutoff=0.6)
    return matches[0] if matches else None


def synonym_suggestion(name: str, parent: Command) -> str | None:
    suggestion = SYNONYMS.get(name.casefold())
    if suggestion and suggestion in parent.children:
        return suggestion
    return None


def command_suggestion(name: str, parent: Command) -> str | None:
    return close_suggestion(name, parent.children) or synonym_suggestion(name, parent)


def split_global_flags(argv: list[str]) -> tuple[list[str], dict[str, object]]:
    if os.environ.get("APPCTL_STRICT_ARGS_MODE"):
        before_command: list[str] = []
        rest_index = 0
        for index, arg in enumerate(argv):
            if not arg.startswith("-"):
                rest_index = index
                break
            before_command.append(arg)
        else:
            rest_index = len(argv)
        globals_, _ = consume_global_flags(before_command)
        return argv[rest_index:], globals_
    return consume_global_flags(argv)


def consume_global_flags(argv: list[str]) -> tuple[list[str], dict[str, object]]:
    remaining: list[str] = []
    globals_: dict[str, object] = {}
    for arg in argv:
        if not arg.startswith("--") or arg == "--":
            remaining.append(arg)
            continue
        name_value = arg[2:]
        name = name_value.split("=", 1)[0]
        normalized = name[3:] if name.startswith("no-") else name
        if normalized not in GLOBAL_FLAGS:
            remaining.append(arg)
            continue
        if "=" in name_value:
            _, value = name_value.split("=", 1)
            globals_[normalized] = value
        elif name.startswith("no-"):
            globals_[normalized] = False
        else:
            globals_[normalized] = True
    return remaining, globals_


def apply_rewrites(argv: list[str]) -> list[str]:
    if argv == ["--version"]:
        return ["cli", "version"]
    if len(argv) >= 2 and argv[-1] == "--help" and argv[0] != "help":
        return ["help", *argv[:-1]]
    return argv


def resolve_child(parent: Command, token: str) -> Command | None:
    canonical = parent.child_aliases.get(token, token)
    return parent.children.get(canonical)


def resolve_command(argv: list[str]) -> tuple[Command, list[str]]:
    if not argv:
        return ROOT, []
    parent = ROOT
    index = 0
    while index < len(argv):
        token = argv[index]
        if token.startswith("--"):
            break
        child = resolve_child(parent, token)
        if child is None:
            if parent is ROOT:
                message = f"Error: '{token}' is not a registered appctl command. See 'appctl help' for available commands."
            else:
                message = (
                    f"Error: '{token}' is not a registered subcommand of '{parent.full_name}'. "
                    f"See 'appctl help {parent.full_name}' for available subcommands."
                )
            suggestion = command_suggestion(token, parent)
            if suggestion:
                message += f"\nDid you mean '{suggestion}'?"
            raise ValidationError(message, stream="stderr", code=1)
        parent = child
        index += 1
        if not parent.children:
            break
    return parent, argv[index:]


def lookup_path(path_parts: Iterable[str]) -> Command | None:
    parent = ROOT
    command: Command | None = ROOT
    for part in path_parts:
        command = resolve_child(parent, part)
        if command is None:
            return None
        parent = command
    return command


def parameter_name_from_arg(arg: str) -> str:
    body = arg[2:] if arg.startswith("--") else arg
    key = body.split("=", 1)[0]
    return key[3:] if key.startswith("no-") else key


def format_unknown_parameter(name: str, valid_names: Iterable[str]) -> str:
    message = f"unknown --{name} parameter"
    suggestion = close_suggestion(name, valid_names)
    if suggestion:
        message += f". Did you mean --{suggestion}?"
    return message


def validate_args(command: Command, args: list[str]) -> dict[str, object]:
    tokens = parse_synopsis(command.synopsis, command.defaults)
    malformed = [token.raw for token in tokens if token.kind == "malformed"]
    if malformed:
        raise ParameterValidationError([f"malformed synopsis token {token}" for token in malformed])

    positional_specs = [token for token in tokens if token.kind == "positional"]
    keyed_specs = {token.name: token for token in tokens if token.kind == "keyed"}
    boolean_specs = {token.name: token for token in tokens if token.kind == "boolean"}
    generic_specs = [token for token in tokens if token.kind == "generic_keyed"]
    valid_parameter_names = sorted([*keyed_specs, *boolean_specs])

    values: dict[str, object] = {}
    for token in tokens:
        if token.kind == "boolean":
            values[token.name] = token.default if token.default is not None else False
        elif token.kind in {"keyed", "generic_keyed", "positional"} and token.default is not None:
            values[token.name] = token.default

    positionals: list[str] = []
    parameter_errors: list[str] = []

    for arg in args:
        if arg.startswith("--"):
            name = parameter_name_from_arg(arg)
            body = arg[2:]
            if "=" in body:
                key, value = body.split("=", 1)
                if key in keyed_specs:
                    if value == "":
                        parameter_errors.append(f"missing --{key} parameter")
                    else:
                        values[key] = value
                elif generic_specs and key:
                    fields = values.setdefault("field", {})
                    if not isinstance(fields, dict):
                        fields = {}
                        values["field"] = fields
                    if value == "":
                        parameter_errors.append(f"missing --{key} parameter")
                    else:
                        fields[key] = value
                elif key in boolean_specs:
                    parameter_errors.append(format_unknown_parameter(key, valid_parameter_names))
                else:
                    parameter_errors.append(format_unknown_parameter(name, valid_parameter_names))
            else:
                if body.startswith("no-"):
                    key = body[3:]
                    spec = boolean_specs.get(key)
                    if spec and spec.boolean_no:
                        values[key] = False
                    else:
                        parameter_errors.append(format_unknown_parameter(key, valid_parameter_names))
                elif body in boolean_specs:
                    values[body] = True
                elif body in keyed_specs:
                    parameter_errors.append(f"missing --{body} parameter")
                else:
                    parameter_errors.append(format_unknown_parameter(name, valid_parameter_names))
        elif arg.startswith("-"):
            parameter_errors.append(f"malformed argument {arg}")
        else:
            positionals.append(arg)

    if parameter_errors:
        missing_keys = [
            f"missing --{name} parameter"
            for name, token in keyed_specs.items()
            if token.required and (name not in values or values.get(name) in {None, ""})
        ]
        raise ParameterValidationError([*parameter_errors, *missing_keys])

    consumed = 0
    for spec in positional_specs:
        if spec.repeating:
            remaining = positionals[consumed:]
            if remaining:
                values[spec.name] = remaining
                consumed = len(positionals)
            elif spec.required:
                print(command.usage())
                raise SystemExit(1)
            else:
                values.setdefault(spec.name, spec.default if spec.default is not None else [])
            break
        if consumed < len(positionals):
            values[spec.name] = positionals[consumed]
            consumed += 1
        elif spec.required:
            print(command.usage())
            raise SystemExit(1)
        else:
            values.setdefault(spec.name, spec.default)

    if consumed < len(positionals):
        extras = " ".join(positionals[consumed:])
        raise ValidationError(f"Error: Too many positional arguments: {extras}", stream="stderr", code=1)

    missing = [
        f"missing --{name} parameter"
        for name, token in keyed_specs.items()
        if token.required and (name not in values or values.get(name) in {None, ""})
    ]
    if missing:
        raise ParameterValidationError(missing)

    values["_positionals"] = positionals
    values["_command"] = command.full_name
    return values


def handler_help(_command: Command, values: dict[str, object]) -> int:
    path = values.get("command-path") or []
    if isinstance(path, str):
        parts = [path]
    else:
        parts = list(path)
    target = lookup_path(parts) if parts else ROOT
    if target is None:
        if not parts:
            print(render_help(ROOT), end="")
            return 0
        parent = lookup_path(parts[:-1]) if len(parts) > 1 else ROOT
        missing = parts[-1]
        if parent is None:
            parent = ROOT
        if parent is ROOT:
            message = f"Error: '{missing}' is not a registered appctl command. See 'appctl help' for available commands."
        else:
            message = (
                f"Error: '{missing}' is not a registered subcommand of '{parent.full_name}'. "
                f"See 'appctl help {parent.full_name}' for available subcommands."
            )
        suggestion = command_suggestion(missing, parent)
        if suggestion:
            message += f"\nDid you mean '{suggestion}'?"
        print(message, file=sys.stderr)
        return 1
    print(render_help(target), end="")
    return 0


def handler_version(_command: Command, _values: dict[str, object]) -> int:
    print(f"appctl {VERSION}")
    return 0


def echo_handler(command: Command, values: dict[str, object]) -> int:
    printable = {
        key: value
        for key, value in values.items()
        if not key.startswith("_") and value is not None and value != [] and value != {}
    }
    if printable:
        rendered = " ".join(f"{key}={value}" for key, value in sorted(printable.items()))
        print(f"{command.full_name}: {rendered}")
    else:
        print(command.full_name)
    return 0


def register_commands() -> None:
    register("cli", "Manage the appctl command-line tool")
    register("cli version", "Show the appctl version", handler=handler_version)
    register("help", "Show help for commands", "[<command-path>...]", handler=handler_help, aliases=("h",))
    register("site", "Manage sites")
    register(
        "site create",
        "Create a site",
        "<site-name> --type=<type> [--owner=<owner>] [--force] [--[no-]color]",
        handler=echo_handler,
        aliases=("new",),
        defaults={"owner": "default", "color": True},
    )
    register("site delete", "Delete a site", "<site-name> [--force]", handler=echo_handler, aliases=("remove", "rm"))
    register("site list", "List sites", "[--format=<format>] [--[no-]color]", handler=echo_handler, aliases=("ls",), defaults={"format": "table", "color": True})
    register("cache", "Manage local cache")
    register("cache clear", "Clear cached files", "[--force]", handler=echo_handler)
    register("config", "Inspect runtime configuration")
    register("config get", "Read a configuration value", "<key>", handler=echo_handler)
    register("config set", "Set a configuration value", "<key> <value>", handler=echo_handler)


register_commands()


def run(argv: list[str]) -> int:
    argv = apply_rewrites(argv)
    argv, global_values = split_global_flags(argv)
    if not argv:
        print(render_help(ROOT), end="")
        return 0
    command, remaining = resolve_command(argv)
    if command is ROOT:
        print(render_help(ROOT), end="")
        return 0
    if command.children and command.handler is None:
        print(render_help(command), end="")
        return 1
    values = validate_args(command, remaining)
    values["_globals"] = global_values
    if command.handler is None:
        print(render_help(command), end="")
        return 1
    return command.handler(command, values)


def main() -> None:
    try:
        raise SystemExit(run(sys.argv[1:]))
    except ValidationError as exc:
        target = sys.stderr if exc.stream == "stderr" else sys.stdout
        print(exc.message, file=target)
        raise SystemExit(exc.code)


if __name__ == "__main__":
    main()
