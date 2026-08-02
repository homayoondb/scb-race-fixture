#!/usr/bin/env python3
"""appctl: hierarchical command dispatcher and argument validator."""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union

APP_NAME = "appctl"
VERSION = "1.0.0"
GLOBAL_FLAGS = {"verbose", "quiet", "profile", "config"}
LOGGER = logging.getLogger(APP_NAME)
APPCTL_ROOT_DIR = Path(os.environ.get("APPCTL_ROOT_DIR", Path(__file__).resolve().parent))
CACHE_TTL_SECONDS = 60 * 60 * 24 * 365
CACHE_MAX_SIZE_BYTES = 50 * 1024 * 1024
CURRENT_RUNTIME_FLAGS: List[str] = []
APPCTL_DB_FILENAME = "appctl.sqlite3"


@dataclass(frozen=True)
class ExecutionResult:
    stdout: str
    stderr: str
    returncode: int
    elapsed: float


CommandArg = Union[str, os.PathLike[str]]
CommandLine = Union[str, Sequence[CommandArg]]


def obfuscate_text(value: str, obfuscate: Optional[Sequence[str]] = None) -> str:
    rendered = value
    for secret in obfuscate or []:
        if secret:
            rendered = rendered.replace(secret, "******")
    return rendered


def render_command(command: CommandLine) -> str:
    if isinstance(command, str):
        return command
    return shlex.join(str(part) for part in command)


def execute_command(command: CommandLine, obfuscate: Optional[Sequence[str]] = None,
                    cwd: Optional[Union[str, os.PathLike[str]]] = None,
                    env: Optional[Dict[str, str]] = None) -> ExecutionResult:
    LOGGER.debug("Executing command: %s", obfuscate_text(render_command(command), obfuscate))
    started = time.monotonic()
    completed = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        shell=isinstance(command, str),
    )
    elapsed = time.monotonic() - started
    if completed.stdout:
        LOGGER.debug("stdout: %s", obfuscate_text(completed.stdout.rstrip("\n"), obfuscate))
    if completed.stderr:
        LOGGER.debug("stderr: %s", obfuscate_text(completed.stderr.rstrip("\n"), obfuscate))
    LOGGER.debug("return code: %s", completed.returncode)
    if completed.returncode == -1:
        print("Warning: Process exited with code -1; check signal handling configuration.", file=sys.stderr)
    return ExecutionResult(completed.stdout, completed.stderr, completed.returncode, elapsed)


def command_succeeded(command: CommandLine, obfuscate: Optional[Sequence[str]] = None,
                      cwd: Optional[Union[str, os.PathLike[str]]] = None,
                      env: Optional[Dict[str, str]] = None) -> bool:
    return execute_command(command, obfuscate=obfuscate, cwd=cwd, env=env).returncode == 0


run_external_command = execute_command
execute_detailed = execute_command
execute_success = command_succeeded


def appctl_root_dir() -> Path:
    return Path(os.environ.get("APPCTL_ROOT_DIR", str(APPCTL_ROOT_DIR)))


def utc_modified_on() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class AppctlDatabase:
    def __init__(self, root_dir: Optional[Union[str, os.PathLike[str]]] = None) -> None:
        self.root_dir = Path(root_dir) if root_dir is not None else appctl_root_dir()
        self.db_dir = self.root_dir / "db"
        self.path = self.db_dir / APPCTL_DB_FILENAME
        self.connection = self._connect()
        self._initialize_schema()

    def _connect(self) -> sqlite3.Connection:
        try:
            self.db_dir.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(str(self.path))
            connection.row_factory = sqlite3.Row
            return connection
        except (OSError, sqlite3.Error) as exc:
            print(f"Error: Unable to initialize connection to appctl sqlite database: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc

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
                        modified_on TEXT NOT NULL,
                        PRIMARY KEY (category, migration_id)
                    )
                    """
                )
        except sqlite3.Error as exc:
            print(f"Error: Encountered Error while creating table: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc

    def close(self) -> None:
        self.connection.close()

    def get_option(self, key: str) -> Union[str, bool]:
        row = self.connection.execute(
            "SELECT value FROM appctl_options WHERE key = ?",
            (str(key),),
        ).fetchone()
        if row is None:
            return False
        return str(row["value"])

    def set_option(self, key: str, value: object) -> str:
        stored_value = str(value)
        self.connection.execute(
            """
            INSERT INTO appctl_options (key, value, modified_on)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                modified_on = excluded.modified_on
            """,
            (str(key), stored_value, utc_modified_on()),
        )
        self.connection.commit()
        return stored_value

    def list_options(self) -> List[Dict[str, str]]:
        rows = self.connection.execute(
            "SELECT key, value, modified_on FROM appctl_options ORDER BY key COLLATE BINARY"
        ).fetchall()
        return [dict(row) for row in rows]

    def migration_applied(self, category: str, migration_id: str) -> bool:
        row = self.connection.execute(
            """
            SELECT 1 FROM appctl_migrations
            WHERE category = ? AND migration_id = ?
            """,
            (str(category), str(migration_id)),
        ).fetchone()
        return row is not None

    def record_migration(self, category: str, migration_id: str) -> None:
        self.connection.execute(
            """
            INSERT INTO appctl_migrations (category, migration_id, modified_on)
            VALUES (?, ?, ?)
            ON CONFLICT(category, migration_id) DO NOTHING
            """,
            (str(category), str(migration_id), utc_modified_on()),
        )
        self.connection.commit()

    def remove_migration(self, category: str, migration_id: str) -> None:
        self.connection.execute(
            """
            DELETE FROM appctl_migrations
            WHERE category = ? AND migration_id = ?
            """,
            (str(category), str(migration_id)),
        )
        self.connection.commit()

    def list_migrations(self) -> List[Dict[str, str]]:
        rows = self.connection.execute(
            """
            SELECT category, migration_id, modified_on
            FROM appctl_migrations
            ORDER BY category COLLATE BINARY, migration_id COLLATE BINARY
            """
        ).fetchall()
        return [dict(row) for row in rows]

    def __enter__(self) -> "AppctlDatabase":
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()


def appctl_database(root_dir: Optional[Union[str, os.PathLike[str]]] = None) -> AppctlDatabase:
    return AppctlDatabase(root_dir)


def get_setting(key: str) -> Union[str, bool]:
    with appctl_database() as database:
        return database.get_option(key)


def set_setting(key: str, value: object) -> str:
    with appctl_database() as database:
        return database.set_option(key, value)


read_setting = get_setting
read_option = get_setting
get_option = get_setting
write_setting = set_setting
write_option = set_setting
set_option = set_setting


def migration_was_applied(category: str, migration_id: str) -> bool:
    with appctl_database() as database:
        return database.migration_applied(category, migration_id)


def mark_migration_applied(category: str, migration_id: str) -> None:
    with appctl_database() as database:
        database.record_migration(category, migration_id)


def mark_migration_rolled_back(category: str, migration_id: str) -> None:
    with appctl_database() as database:
        database.remove_migration(category, migration_id)


record_migration = mark_migration_applied
remove_migration = mark_migration_rolled_back
rollback_migration = mark_migration_rolled_back


def redispatch_appctl(args: Sequence[str], json_parse: bool = False,
                      obfuscate: Optional[Sequence[str]] = None) -> object:
    command = [sys.executable, str(Path(__file__).resolve()), *CURRENT_RUNTIME_FLAGS, *args]
    result = execute_command(command, obfuscate=obfuscate)
    if json_parse:
        return json.loads(result.stdout)
    return result


def cache_directory() -> Optional[Path]:
    configured = os.environ.get("APPCTL_CACHE_DIR")
    root = Path(os.environ.get("APPCTL_ROOT_DIR", str(APPCTL_ROOT_DIR)))
    directory = Path(configured) if configured else root / ".cache"
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Warning: Failed to create directory '{directory}': {exc}.", file=sys.stderr)
        return None
    return directory


def sanitize_cache_key(key: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", key).strip("._-")
    safe = safe[:80] or "cache"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return f"{safe}-{digest}"


def cache_path(key: str) -> Optional[Path]:
    directory = cache_directory()
    if directory is None:
        return None
    return directory / sanitize_cache_key(key)


def cache_read(key: str, ttl: int = CACHE_TTL_SECONDS) -> Union[bytes, bool]:
    path = cache_path(key)
    if path is None or not path.exists() or not path.is_file():
        return False
    now = time.time()
    if now - path.stat().st_mtime > ttl:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return False
    os.utime(path, (now, now))
    return path.read_bytes()


def cache_write(key: str, content: Union[str, bytes], ttl: int = CACHE_TTL_SECONDS,
                max_size: int = CACHE_MAX_SIZE_BYTES) -> bool:
    path = cache_path(key)
    if path is None:
        return False
    data = content.encode("utf-8") if isinstance(content, str) else content
    path.write_bytes(data)
    now = time.time()
    os.utime(path, (now, now))
    cache_cleanup(ttl, max_size)
    return True


def cache_cleanup(ttl: int = CACHE_TTL_SECONDS, max_size: int = CACHE_MAX_SIZE_BYTES) -> None:
    directory = cache_directory()
    if directory is None:
        return
    now = time.time()
    entries: List[Tuple[float, str, Path, int]] = []
    for path in sorted(directory.iterdir(), key=lambda item: item.name):
        if not path.is_file():
            continue
        stat_result = path.stat()
        if now - stat_result.st_mtime > ttl:
            path.unlink(missing_ok=True)
            continue
        entries.append((stat_result.st_mtime, path.name, path, stat_result.st_size))
    total = sum(size for _, _, _, size in entries)
    for _, _, path, size in sorted(entries, key=lambda item: (item[0], item[1])):
        if total <= max_size:
            break
        try:
            path.unlink()
            total -= size
        except FileNotFoundError:
            pass


class FileCache:
    def __init__(self, ttl: int = CACHE_TTL_SECONDS, max_size: int = CACHE_MAX_SIZE_BYTES) -> None:
        self.ttl = ttl
        self.max_size = max_size
        self.directory = cache_directory()
        self.enabled = self.directory is not None

    def sanitize_key(self, key: str) -> str:
        return sanitize_cache_key(key)

    def read(self, key: str) -> Union[bytes, bool]:
        return cache_read(key, self.ttl) if self.enabled else False

    def write(self, key: str, content: Union[str, bytes]) -> bool:
        if not self.enabled:
            return False
        return cache_write(key, content, self.ttl, self.max_size)

    def cleanup(self) -> None:
        if self.enabled:
            cache_cleanup(self.ttl, self.max_size)


def is_writable_existing(path: Path) -> bool:
    if not path.exists():
        return True
    mode = path.stat().st_mode
    return bool(mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)) and os.access(path, os.W_OK)


def safe_member_name(name: str) -> Optional[str]:
    pure_name = name.replace("\\", "/")
    if pure_name.startswith("/") or pure_name in {"", "."}:
        return None
    parts = [part for part in pure_name.split("/") if part and part != "."]
    if any(part == ".." for part in parts):
        return None
    return "/".join(parts)


def archive_kind(archive: Union[str, os.PathLike[str]]) -> Optional[str]:
    name = str(archive).lower()
    if name.endswith(".tar.gz"):
        return "tar.gz"
    if name.endswith(".zip"):
        return "zip"
    return None


def validate_archive_path(archive: Union[str, os.PathLike[str]]) -> Tuple[Optional[Path], Optional[str]]:
    kind = archive_kind(archive)
    if kind is None:
        print("Error: Extraction only supported for '.zip' and '.tar.gz' file types.", file=sys.stderr)
        return None, None
    path = Path(archive)
    if not path.is_file():
        print(f"Error: Archive '{archive}' does not exist.", file=sys.stderr)
        return None, kind
    return path, kind


def extract_archive(archive: Union[str, os.PathLike[str]], destination: Union[str, os.PathLike[str]] = ".") -> int:
    archive_path, kind = validate_archive_path(archive)
    if archive_path is None or kind is None:
        return 1
    destination_path = Path(destination)
    destination_path.mkdir(parents=True, exist_ok=True)
    failed: List[str] = []
    if kind == "zip":
        with zipfile.ZipFile(archive_path) as archive_file:
            for info in archive_file.infolist():
                relative = safe_member_name(info.filename)
                if relative is None or info.is_dir():
                    continue
                target = destination_path / relative
                if not is_writable_existing(target):
                    print(f"Warning: Unable to copy '{relative}' to current directory.", file=sys.stderr)
                    failed.append(relative)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive_file.open(info) as source, open(target, "wb") as sink:
                    shutil.copyfileobj(source, sink)
    else:
        try:
            extract_tar_gz(archive_path, destination_path, failed)
        except (tarfile.TarError, OSError) as exc:
            print(f"Warning: Failed to extract tar.gz archive '{archive_path}': {exc}.", file=sys.stderr)
            raise
    if failed:
        print("Error: Some files could not be overwritten.", file=sys.stderr)
        return 1
    return 0


def extract_tar_gz(archive_path: Path, destination_path: Path, failed: List[str]) -> None:
    with tarfile.open(archive_path, "r:gz") as archive_file:
        for member in archive_file.getmembers():
            relative = safe_member_name(member.name)
            if relative is None or not member.isfile():
                continue
            target = destination_path / relative
            if not is_writable_existing(target):
                print(f"Warning: Unable to copy '{relative}' to current directory.", file=sys.stderr)
                failed.append(relative)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            source = archive_file.extractfile(member)
            if source is None:
                continue
            with source, open(target, "wb") as sink:
                shutil.copyfileobj(source, sink)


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


def update_handler(command: Command, values: Dict[str, object]) -> int:
    archive = values.get("archive")
    destination = values.get("path", ".")
    if not isinstance(archive, str):
        print(command.usage())
        return 1
    if not isinstance(destination, str):
        destination = "."
    try:
        return extract_archive(archive, destination)
    except (tarfile.TarError, OSError):
        return 1


def state_option_get_handler(command: Command, values: Dict[str, object]) -> int:
    key = values.get("key")
    if not isinstance(key, str):
        print(command.usage())
        return 1
    result = get_setting(key)
    print(result if result is not False else "false")
    return 0


def state_option_set_handler(command: Command, values: Dict[str, object]) -> int:
    key = values.get("key")
    value = values.get("value")
    if not isinstance(key, str) or not isinstance(value, str):
        print(command.usage())
        return 1
    set_setting(key, value)
    return 0


def state_option_list_handler(command: Command, values: Dict[str, object]) -> int:
    with appctl_database() as database:
        print(json.dumps(database.list_options(), sort_keys=True, separators=(",", ":")))
    return 0


def state_migration_applied_handler(command: Command, values: Dict[str, object]) -> int:
    category = values.get("category")
    migration_id = values.get("migration-id")
    if not isinstance(category, str) or not isinstance(migration_id, str):
        print(command.usage())
        return 1
    print("true" if migration_was_applied(category, migration_id) else "false")
    return 0


def state_migration_record_handler(command: Command, values: Dict[str, object]) -> int:
    category = values.get("category")
    migration_id = values.get("migration-id")
    if not isinstance(category, str) or not isinstance(migration_id, str):
        print(command.usage())
        return 1
    mark_migration_applied(category, migration_id)
    return 0


def state_migration_rollback_handler(command: Command, values: Dict[str, object]) -> int:
    category = values.get("category")
    migration_id = values.get("migration-id")
    if not isinstance(category, str) or not isinstance(migration_id, str):
        print(command.usage())
        return 1
    mark_migration_rolled_back(category, migration_id)
    return 0


def state_migration_list_handler(command: Command, values: Dict[str, object]) -> int:
    with appctl_database() as database:
        print(json.dumps(database.list_migrations(), sort_keys=True, separators=(",", ":")))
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
    add_command("cli update", "Extract an update archive", "--archive=<archive> [--path=<destination>=.]", handler=update_handler)
    add_command("state", "Manage persistent state")
    add_command("state option", "Manage persistent key-value options")
    add_command("state option get", "Read a persistent option", "<key>", handler=state_option_get_handler)
    add_command("state option set", "Write a persistent option", "<key> <value>", handler=state_option_set_handler)
    add_command("state option list", "List persistent options", handler=state_option_list_handler)
    add_command("state migration", "Manage applied migration history")
    add_command("state migration applied", "Check whether a migration was applied", "<category> <migration-id>", handler=state_migration_applied_handler)
    add_command("state migration record", "Record a successfully applied migration", "<category> <migration-id>", handler=state_migration_record_handler)
    add_command("state migration rollback", "Remove a rolled back migration record", "<category> <migration-id>", handler=state_migration_rollback_handler)
    add_command("state migration list", "List applied migration history", handler=state_migration_list_handler)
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
    global CURRENT_RUNTIME_FLAGS
    CURRENT_RUNTIME_FLAGS = []
    strict = bool(os.environ.get("APPCTL_STRICT_ARGS_MODE"))
    if strict:
        first_pos = next((index for index, token in enumerate(argv) if not token.startswith("-")), len(argv))
        kept, removed = split_global_flag_tokens(argv[:first_pos])
        CURRENT_RUNTIME_FLAGS.extend(removed)
        return kept + argv[first_pos:]
    kept, removed = split_global_flag_tokens(argv)
    CURRENT_RUNTIME_FLAGS.extend(removed)
    return kept


def split_global_flag_tokens(tokens: Sequence[str]) -> Tuple[List[str], List[str]]:
    kept: List[str] = []
    removed: List[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        flag_name = flag_token_name(token)
        if flag_name in GLOBAL_FLAGS:
            removed.append(token)
            if "=" not in token and flag_name in {"config", "profile"} and index + 1 < len(tokens) and not tokens[index + 1].startswith("-"):
                removed.append(tokens[index + 1])
                index += 1
        else:
            kept.append(token)
        index += 1
    return kept, removed


def flag_token_name(token: str) -> Optional[str]:
    if token.startswith("--no-"):
        return token[5:]
    if token.startswith("--"):
        body = token[2:]
        return body.split("=", 1)[0]
    return None


def configure_logging() -> None:
    if any(token == "--quiet" or token.startswith("--quiet=") for token in CURRENT_RUNTIME_FLAGS):
        LOGGER.setLevel(logging.CRITICAL)
        return
    if any(token == "--verbose" or token.startswith("--verbose=") for token in CURRENT_RUNTIME_FLAGS):
        logging.basicConfig(level=logging.DEBUG, format="%(levelname)s:%(name)s:%(message)s")
    else:
        logging.basicConfig(level=logging.WARNING, format="%(levelname)s:%(name)s:%(message)s")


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
    configure_logging()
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
