#!/usr/bin/env python3
"""appctl: hierarchical command dispatch and argument validation."""

from __future__ import annotations

import difflib
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Sequence

try:
    import yaml
except Exception:  # pragma: no cover - exercised only when PyYAML is absent
    yaml = None

APP_NAME = "appctl"
VERSION = "1.0.0"
GLOBAL_FLAGS = {"verbose", "config", "profile"}
DB_FILENAME = "appctl.sqlite3"
RUNTIME_NOT_INSTALLED = "Error: Container runtime is not installed. Please install the container runtime to run AppCtl."
TOOL_LABEL = "appctl.managed"
PROJECT_LABEL = "appctl.project"
DEFAULT_COMPOSE_FILES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")
DEFAULT_OVERRIDE_FILES = ("compose.override.yaml", "compose.override.yml", "docker-compose.override.yaml", "docker-compose.override.yml")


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


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def appctl_root_dir() -> Path:
    return Path(os.environ.get("APPCTL_ROOT_DIR", os.getcwd()))


def database_path() -> Path:
    return appctl_root_dir() / "db" / DB_FILENAME


class AppctlStateDatabase:
    def __init__(self, path: Path | None = None):
        self.path = path or database_path()
        self.connection = self._connect()
        self._initialize_schema()

    def _connect(self) -> sqlite3.Connection:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(str(self.path))
            connection.row_factory = sqlite3.Row
            return connection
        except (OSError, sqlite3.Error) as exc:
            print(f"Error: Unable to initialize connection to appctl sqlite database: {exc}", file=sys.stderr)
            raise SystemExit(1)

    def _initialize_schema(self) -> None:
        try:
            with self.connection:
                self.connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS appctl_options (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        modified_on TEXT NOT NULL
                    )
                    """
                )
                self.connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS appctl_migrations (
                        migration_id TEXT NOT NULL,
                        category TEXT NOT NULL,
                        applied_on TEXT NOT NULL,
                        PRIMARY KEY (migration_id, category)
                    )
                    """
                )
                self._require_table_columns("appctl_options", {"key", "value", "modified_on"})
                self._require_table_columns("appctl_migrations", {"migration_id", "category", "applied_on"})
        except sqlite3.Error as exc:
            print(f"Error: Encountered Error while creating table: {exc}", file=sys.stderr)
            raise SystemExit(1)

    def _require_table_columns(self, table_name: str, required_columns: set[str]) -> None:
        row = self.connection.execute(
            "SELECT type FROM sqlite_master WHERE name = ?",
            (table_name,),
        ).fetchone()
        if row is None:
            raise sqlite3.OperationalError(f"missing required table {table_name}")
        if row["type"] != "table":
            raise sqlite3.OperationalError(f"{table_name} exists but is not a table")
        columns = {
            str(column["name"])
            for column in self.connection.execute(f"PRAGMA table_info({table_name})").fetchall()
        }
        missing = sorted(required_columns - columns)
        if missing:
            raise sqlite3.OperationalError(f"{table_name} is missing columns: {', '.join(missing)}")

    def close(self) -> None:
        self.connection.close()

    def get_option(self, key: object) -> str | bool:
        row = self.connection.execute(
            "SELECT value FROM appctl_options WHERE key = ?",
            (str(key),),
        ).fetchone()
        if row is None:
            return False
        return str(row["value"])

    def set_option(self, key: object, value: object) -> str:
        string_value = str(value)
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO appctl_options (key, value, modified_on)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    modified_on = excluded.modified_on
                """,
                (str(key), string_value, utc_timestamp()),
            )
        return string_value

    def list_options(self) -> list[dict[str, str]]:
        rows = self.connection.execute(
            "SELECT key, value, modified_on FROM appctl_options ORDER BY key COLLATE BINARY"
        ).fetchall()
        return [{"key": str(row["key"]), "value": str(row["value"]), "modified_on": str(row["modified_on"])} for row in rows]

    def has_migration(self, migration_id: object, category: object) -> bool:
        row = self.connection.execute(
            "SELECT 1 FROM appctl_migrations WHERE migration_id = ? AND category = ?",
            (str(migration_id), str(category)),
        ).fetchone()
        return row is not None

    def record_migration(self, migration_id: object, category: object) -> None:
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO appctl_migrations (migration_id, category, applied_on)
                VALUES (?, ?, ?)
                ON CONFLICT(migration_id, category) DO NOTHING
                """,
                (str(migration_id), str(category), utc_timestamp()),
            )

    def remove_migration(self, migration_id: object, category: object) -> None:
        with self.connection:
            self.connection.execute(
                "DELETE FROM appctl_migrations WHERE migration_id = ? AND category = ?",
                (str(migration_id), str(category)),
            )

    def list_migrations(self) -> list[dict[str, str]]:
        rows = self.connection.execute(
            """
            SELECT migration_id, category, applied_on
            FROM appctl_migrations
            ORDER BY category COLLATE BINARY, migration_id COLLATE BINARY
            """
        ).fetchall()
        return [
            {
                "migration_id": str(row["migration_id"]),
                "category": str(row["category"]),
                "applied_on": str(row["applied_on"]),
            }
            for row in rows
        ]


def open_state_database() -> AppctlStateDatabase:
    return AppctlStateDatabase()


def get_option(key: object) -> str | bool:
    database = open_state_database()
    try:
        return database.get_option(key)
    finally:
        database.close()


def set_option(key: object, value: object) -> str:
    database = open_state_database()
    try:
        return database.set_option(key, value)
    finally:
        database.close()


def get_setting(key: object) -> str | bool:
    return get_option(key)


def set_setting(key: object, value: object) -> str:
    return set_option(key, value)


def list_options() -> list[dict[str, str]]:
    database = open_state_database()
    try:
        return database.list_options()
    finally:
        database.close()


def get_existing_option(key: object) -> str | bool:
    if not database_path().exists():
        return False
    return get_option(key)


def migration_applied(migration_id: object, category: object) -> bool:
    database = open_state_database()
    try:
        return database.has_migration(migration_id, category)
    finally:
        database.close()


def record_migration(migration_id: object, category: object) -> None:
    database = open_state_database()
    try:
        database.record_migration(migration_id, category)
    finally:
        database.close()


def remove_migration(migration_id: object, category: object) -> None:
    database = open_state_database()
    try:
        database.remove_migration(migration_id, category)
    finally:
        database.close()


def list_migrations() -> list[dict[str, str]]:
    database = open_state_database()
    try:
        return database.list_migrations()
    finally:
        database.close()


def mark_migration_applied(migration_id: object, category: object) -> None:
    record_migration(migration_id, category)


def rollback_migration(migration_id: object, category: object) -> None:
    remove_migration(migration_id, category)


def truthy(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().casefold() in {"1", "true", "yes", "y", "on"}


def project_slug(project: object | None = None) -> str:
    raw = str(project or os.environ.get("APPCTL_PROJECT") or get_existing_option("project-name") or get_existing_option("site-name") or appctl_root_dir().name)
    slug = re.sub(r"[^a-zA-Z0-9_.-]+", "-", raw.strip()).strip("-_.").lower()
    return slug or "appctl"


def project_resource_name(project: object | None, resource: object) -> str:
    resource_slug = re.sub(r"[^a-zA-Z0-9_.-]+", "-", str(resource).strip()).strip("-_.").lower()
    return f"{project_slug(project)}-{resource_slug or 'resource'}"


def volume_name(volume: object, project: object | None = None) -> str:
    if isinstance(volume, dict):
        explicit = volume.get("name") or volume.get("volume_name")
        if explicit:
            return str(explicit)
        volume = volume.get("key") or volume.get("source") or volume.get("target") or volume.get("path") or "volume"
    return project_resource_name(project, volume)


def network_name(project: object | None = None, network: object = "network") -> str:
    return project_resource_name(project, network)


def is_compose_file(path: Path) -> bool:
    if path.suffix.lower() not in {".yml", ".yaml"} or not path.is_file():
        return False
    lowered = path.name.lower()
    if "compose" in lowered or lowered in {"docker-compose.yml", "docker-compose.yaml"}:
        return True
    data = load_yaml_mapping(path)
    return any(key in data for key in ("services", "networks", "volumes"))


def configured_custom_compose() -> str:
    value = get_existing_option("custom-compose")
    if value is False:
        value = os.environ.get("APPCTL_CUSTOM_COMPOSE", "")
    return str(value).strip() if value else ""


def resolve_path(path: str | Path) -> Path:
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = appctl_root_dir() / candidate
    return candidate


def dedupe_paths(paths: Iterable[Path]) -> list[Path]:
    seen: set[Path] = set()
    result: list[Path] = []
    for path in paths:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            result.append(path)
    return result


def compose_files(custom_compose: str | None = None) -> list[Path]:
    root = appctl_root_dir()
    available: list[Path] = []
    for name in DEFAULT_COMPOSE_FILES:
        path = root / name
        if is_compose_file(path):
            available.append(path)
            break

    custom = configured_custom_compose() if custom_compose is None else str(custom_compose).strip()
    if custom:
        custom_path = resolve_path(custom)
        if is_compose_file(custom_path):
            available.append(custom_path)
        elif not custom_path.exists():
            print(f"Warning: File: {custom} does not exist. Falling back to default compose file.", file=sys.stderr)
        return dedupe_paths(available)

    discovered: list[Path] = []
    for name in DEFAULT_OVERRIDE_FILES:
        path = root / name
        if is_compose_file(path):
            discovered.append(path)
    extra_dir = root / "compose"
    if extra_dir.is_dir():
        discovered.extend(sorted((path for path in extra_dir.iterdir() if is_compose_file(path)), key=lambda item: item.name))
    return dedupe_paths([*available, *discovered])


def simple_compose_parse(path: Path) -> dict[str, object]:
    result: dict[str, object] = {}
    current_section: str | None = None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return result
    for line in lines:
        stripped = line.split("#", 1)[0].rstrip()
        if not stripped:
            continue
        if not line.startswith((" ", "\t")) and stripped.endswith(":"):
            current_section = stripped[:-1].strip()
            result.setdefault(current_section, {})
        elif current_section and line.startswith((" ", "\t")):
            match = re.match(r"\s+([A-Za-z0-9_.-]+)\s*:", line)
            if match and isinstance(result.get(current_section), dict):
                result[current_section][match.group(1)] = {}
    return result


def load_yaml_mapping(path: Path) -> dict[str, object]:
    if yaml is None:
        return simple_compose_parse(path)
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
    except OSError:
        return {}
    return data if isinstance(data, dict) else {}


def merge_compose_dicts(base: dict[str, object], override: dict[str, object]) -> dict[str, object]:
    merged = dict(base)
    for key, value in override.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = merge_compose_dicts(current, value)
        else:
            merged[key] = value
    return merged


def merged_compose_config(files: Sequence[Path] | None = None) -> dict[str, object]:
    merged: dict[str, object] = {}
    for path in files or compose_files():
        merged = merge_compose_dicts(merged, load_yaml_mapping(path))
    return merged


def compose_service_names(files: Sequence[Path] | None = None) -> list[str]:
    services = merged_compose_config(files).get("services", {})
    if not isinstance(services, dict):
        return []
    return [str(name) for name in services.keys()]


def compose_service_exists(service: object, files: Sequence[Path] | None = None) -> bool:
    return str(service) in compose_service_names(files)


def runtime_binary() -> str | None:
    configured = os.environ.get("APPCTL_CONTAINER_RUNTIME", "docker")
    return shutil.which(configured)


def require_container_runtime() -> str:
    binary = runtime_binary()
    if not binary:
        print(RUNTIME_NOT_INSTALLED, file=sys.stderr)
        raise SystemExit(1)
    return binary


def run_runtime(args: Sequence[object], *, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess[str]:
    binary = require_container_runtime()
    completed = subprocess.run(
        [binary, *[str(arg) for arg in args]],
        check=False,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )
    if check and completed.returncode != 0:
        raise subprocess.CalledProcessError(completed.returncode, completed.args, completed.stdout, completed.stderr)
    return completed


def compose_command_args(files: Sequence[Path] | None = None, project: object | None = None) -> list[str]:
    args = ["compose", "-p", project_slug(project)]
    for path in files or compose_files():
        args.extend(["-f", str(path)])
    return args


def run_compose(args: Sequence[object], *, files: Sequence[Path] | None = None, project: object | None = None, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess[str]:
    return run_runtime([*compose_command_args(files, project), *args], check=check, capture=capture)


def container_status(container: object) -> str | None:
    completed = run_runtime(["inspect", "-f", "{{.State.Status}}", container], check=False, capture=True)
    if completed.returncode != 0:
        return None
    status = (completed.stdout or "").strip().splitlines()[0] if completed.stdout else ""
    return "running" if status == "running" else "exited"


def start_container(container: object) -> None:
    run_runtime(["start", container])


def stop_container(container: object) -> None:
    run_runtime(["stop", container])


def restart_container(container: object) -> None:
    run_runtime(["restart", container])


def ensure_container_running(container: object, service: object | None = None, project: object | None = None) -> None:
    status = container_status(container)
    if status == "running":
        return
    if status == "exited":
        start_container(container)
        return
    up_services(project=project, services=[service or container])


def up_services(project: object | None = None, services: Sequence[object] | None = None) -> None:
    args: list[object] = ["up", "-d"]
    if services:
        args.extend(services)
    run_compose(args, project=project)


def down_services(project: object | None = None) -> None:
    run_compose(["down", "--volumes", "--remove-orphans"], project=project)


def exec_in_container(container: object, command: Sequence[object] | str, *, skip_tty: object = False, user: object | None = None, shell: object | None = None, shell_wrapper: object = False) -> int:
    args: list[object] = ["exec"]
    if truthy(skip_tty):
        args.append("-T")
    if user:
        args.extend(["--user", user])
    args.append(container)
    command_parts = [command] if isinstance(command, str) else [str(part) for part in command]
    if shell or truthy(shell_wrapper):
        args.extend([str(shell or "/bin/sh"), "-lc", " ".join(str(part) for part in command_parts)])
    else:
        args.extend(command_parts)
    return run_runtime(args, check=False).returncode


def volume_exists(name: object) -> bool:
    return run_runtime(["volume", "inspect", name], check=False, capture=True).returncode == 0


def create_volume(name: object, project: object | None = None) -> None:
    if volume_exists(name):
        return
    run_runtime(["volume", "create", "--label", f"{TOOL_LABEL}=true", "--label", f"{PROJECT_LABEL}={project_slug(project)}", name])


def create_project_volumes(volumes: Iterable[object], project: object | None = None) -> list[str]:
    created_or_existing: list[str] = []
    for spec in volumes:
        if isinstance(spec, dict) and truthy(spec.get("skip_volume")):
            continue
        name = volume_name(spec, project)
        if not volume_exists(name):
            create_volume(name, project)
        created_or_existing.append(name)
    return created_or_existing


def platform_name() -> str:
    system = platform.system().casefold()
    if system == "darwin":
        return "darwin"
    if system == "linux":
        return "linux"
    return system


def volume_mount_entry(spec: object, project: object | None = None) -> str | None:
    if isinstance(spec, str):
        return spec
    if not isinstance(spec, dict):
        return None
    current = platform_name()
    if (current == "darwin" and truthy(spec.get("skip_darwin"))) or (current == "linux" and truthy(spec.get("skip_linux"))):
        return None
    if truthy(spec.get("skip_volume")):
        return None
    target = spec.get("target") or spec.get("destination") or spec.get("path")
    source = spec.get("source") or spec.get("name") or spec.get("key")
    if not target:
        return None
    source_name = volume_name(source or target, project)
    suffix = f":{spec.get('mode')}" if spec.get("mode") else ""
    return f"{source_name}:{target}{suffix}"


def compose_volume_mounts(volumes: Iterable[object], project: object | None = None) -> list[str]:
    mounts: list[str] = []
    for spec in volumes:
        entry = volume_mount_entry(spec, project)
        if entry is not None:
            mounts.append(entry)
    return mounts


def network_exists(name: object) -> bool:
    return run_runtime(["network", "inspect", name], check=False, capture=True).returncode == 0


def create_network(name: object, project: object | None = None) -> None:
    if network_exists(name):
        return
    run_runtime(["network", "create", "--label", f"{TOOL_LABEL}=true", "--label", f"{PROJECT_LABEL}={project_slug(project)}", name])


def create_project_network(project: object | None = None, network: object = "network") -> str:
    name = network_name(project, network)
    create_network(name, project)
    return name


def connect_network(network: object, container: object) -> None:
    completed = run_runtime(["network", "connect", network, container], check=False, capture=True)
    if completed.returncode == 0:
        print(f"Connected {container} to Docker network {network}")
        return
    raise RuntimeError(f"There was some error connecting to {container}.")


def disconnect_network(network: object, container: object) -> None:
    completed = run_runtime(["network", "disconnect", network, container], check=False, capture=True)
    if completed.returncode == 0:
        print(f"Disconnected {container} from Docker network {network}")
        return
    print(f"Warning: Error in disconnecting from Docker network of {container}", file=sys.stderr)


def remove_network(name: object) -> None:
    run_runtime(["network", "rm", name])


def create_project(project: object | None = None, volumes: Iterable[object] = ()) -> str:
    create_project_volumes(volumes, project)
    return create_project_network(project)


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


def handler_config_get(_command: Command, values: dict[str, object]) -> int:
    result = get_option(values["key"])
    print("false" if result is False else result)
    return 0


def handler_config_set(command: Command, values: dict[str, object]) -> int:
    set_option(values["key"], values["value"])
    return echo_handler(command, values)


def handler_site_config(_command: Command, values: dict[str, object]) -> int:
    if truthy(values.get("services")):
        for service in compose_service_names():
            print(service)
        return 0
    service = values.get("service-exists")
    if service:
        print("true" if compose_service_exists(service) else "false")
        return 0 if compose_service_exists(service) else 1
    print(render_help(_command), end="")
    return 1


def handler_site_up(_command: Command, values: dict[str, object]) -> int:
    services = values.get("service") or []
    if isinstance(services, str):
        services = [services]
    up_services(services=list(services))
    return 0


def handler_site_down(_command: Command, _values: dict[str, object]) -> int:
    down_services()
    return 0


def handler_container_status(_command: Command, values: dict[str, object]) -> int:
    status = container_status(values["container"])
    print("missing" if status is None else status)
    return 0 if status is not None else 1


def handler_container_start(_command: Command, values: dict[str, object]) -> int:
    start_container(values["container"])
    return 0


def handler_container_stop(_command: Command, values: dict[str, object]) -> int:
    stop_container(values["container"])
    return 0


def handler_container_restart(_command: Command, values: dict[str, object]) -> int:
    restart_container(values["container"])
    return 0


def handler_container_boot(_command: Command, values: dict[str, object]) -> int:
    ensure_container_running(values["container"], values.get("service"))
    return 0


def handler_container_exec(_command: Command, values: dict[str, object]) -> int:
    command = values.get("command") or []
    if isinstance(command, str):
        command = [command]
    return exec_in_container(
        values["container"],
        list(command),
        skip_tty=values.get("skip-tty"),
        user=values.get("user"),
        shell=values.get("shell"),
        shell_wrapper=values.get("shell-wrapper"),
    )


def handler_network_exists(_command: Command, values: dict[str, object]) -> int:
    exists = network_exists(values["network"])
    print("true" if exists else "false")
    return 0 if exists else 1


def handler_network_create(_command: Command, values: dict[str, object]) -> int:
    create_network(values["network"])
    return 0


def handler_network_remove(_command: Command, values: dict[str, object]) -> int:
    remove_network(values["network"])
    return 0


def handler_network_connect(_command: Command, values: dict[str, object]) -> int:
    connect_network(values["network"], values["container"])
    return 0


def handler_network_disconnect(_command: Command, values: dict[str, object]) -> int:
    disconnect_network(values["network"], values["container"])
    return 0


def handler_volume_create(_command: Command, values: dict[str, object]) -> int:
    create_volume(values["volume"])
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
    register("site config", "Inspect site compose configuration", "[--services] [--service-exists=<service>]", handler=handler_site_config)
    register("site up", "Bring compose services up", "[<service>...]", handler=handler_site_up)
    register("site down", "Tear compose services down", handler=handler_site_down)
    register("container", "Manage containers")
    register("container status", "Show container status", "<container>", handler=handler_container_status)
    register("container start", "Start a container", "<container>", handler=handler_container_start)
    register("container stop", "Stop a container", "<container>", handler=handler_container_stop)
    register("container restart", "Restart a container", "<container>", handler=handler_container_restart)
    register("container boot", "Ensure a container is running", "<container> [--service=<service>]", handler=handler_container_boot)
    register(
        "container exec",
        "Run a command in a container",
        "<container> <command>... [--skip-tty] [--user=<user>] [--shell=<shell>] [--shell-wrapper]",
        handler=handler_container_exec,
    )
    register("network", "Manage networks")
    register("network exists", "Check whether a network exists", "<network>", handler=handler_network_exists)
    register("network create", "Create a network", "<network>", handler=handler_network_create)
    register("network remove", "Remove a network", "<network>", handler=handler_network_remove, aliases=("rm", "delete"))
    register("network connect", "Connect a container to a network", "<network> <container>", handler=handler_network_connect)
    register("network disconnect", "Disconnect a container from a network", "<network> <container>", handler=handler_network_disconnect)
    register("volume", "Manage volumes")
    register("volume create", "Create a volume", "<volume>", handler=handler_volume_create)
    register("cache", "Manage local cache")
    register("cache clear", "Clear cached files", "[--force]", handler=echo_handler)
    register("config", "Inspect runtime configuration")
    register("config get", "Read a configuration value", "<key>", handler=handler_config_get)
    register("config set", "Set a configuration value", "<key> <value>", handler=handler_config_set)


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
