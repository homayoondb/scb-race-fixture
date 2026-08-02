#!/usr/bin/env python3
"""AppCtl container, compose, volume, and network helpers.

The module intentionally keeps the public surface small but importable for tests:
compose-file discovery/merging, service inspection, container lifecycle,
volume/network operations, and a minimal CLI used by the benchmark.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Iterable, Mapping, MutableMapping, Sequence
from pathlib import Path
from typing import Any

try:
    import yaml
except Exception:  # pragma: no cover - dependency error is clearer at runtime
    yaml = None  # type: ignore[assignment]

RUNTIME_ERROR = (
    "Error: Container runtime is not installed. Please install the container runtime "
    "to run AppCtl."
)
CUSTOM_COMPOSE_WARNING = (
    "Warning: File: {path} does not exist. Falling back to default compose file."
)
TOOL_LABEL = "appctl.tool"
PROJECT_LABEL = "appctl.project"
NETWORK_LABEL = "appctl.network"
VOLUME_LABEL = "appctl.volume"

COMPOSE_FILE_NAMES = (
    "compose.yaml",
    "compose.yml",
    "docker-compose.yaml",
    "docker-compose.yml",
)
OVERRIDE_FILE_NAMES = (
    "compose.override.yaml",
    "compose.override.yml",
    "docker-compose.override.yaml",
    "docker-compose.override.yml",
)
COMPOSE_SUFFIXES = {".yml", ".yaml"}


def _stderr(message: str) -> None:
    print(message, file=sys.stderr)


def is_compose_file(path: str | os.PathLike[str]) -> bool:
    """Return true for existing YAML files that look like compose files."""
    candidate = Path(path)
    if candidate.suffix.lower() not in COMPOSE_SUFFIXES or not candidate.is_file():
        return False
    if candidate.name in COMPOSE_FILE_NAMES or candidate.name in OVERRIDE_FILE_NAMES:
        return True
    if "compose" not in candidate.name.lower():
        return False
    if yaml is None:
        return True
    try:
        data = yaml.safe_load(candidate.read_text()) or {}
    except Exception:
        return False
    return isinstance(data, Mapping) and (
        "services" in data or "volumes" in data or "networks" in data
    )


def discover_base_compose_file(project_dir: str | os.PathLike[str] = ".") -> Path | None:
    root = Path(project_dir)
    for name in COMPOSE_FILE_NAMES:
        candidate = root / name
        if is_compose_file(candidate):
            return candidate
    return None


def discover_override_compose_files(project_dir: str | os.PathLike[str] = ".") -> list[Path]:
    """Discover optional compose overrides in deterministic precedence order."""
    root = Path(project_dir)
    found: list[Path] = []
    for name in OVERRIDE_FILE_NAMES:
        candidate = root / name
        if is_compose_file(candidate):
            found.append(candidate)
    extra = sorted(
        p
        for p in root.glob("*compose*.y*ml")
        if is_compose_file(p) and p.name not in COMPOSE_FILE_NAMES and p not in found
    )
    return found + extra


def compose_files(
    base: str | os.PathLike[str] | None = None,
    custom_compose: str | os.PathLike[str] | None = None,
    project_dir: str | os.PathLike[str] = ".",
) -> list[str]:
    """Return compose files with deterministic override precedence."""
    files: list[Path] = []
    base_path = Path(base) if base else discover_base_compose_file(project_dir)
    if base_path and is_compose_file(base_path):
        files.append(base_path)

    if custom_compose and str(custom_compose).strip():
        custom = Path(custom_compose)
        if not custom.is_absolute():
            custom = Path(project_dir) / custom
        if not custom.exists():
            _stderr(CUSTOM_COMPOSE_WARNING.format(path=custom_compose))
        elif is_compose_file(custom):
            files.append(custom)
    else:
        files.extend(discover_override_compose_files(project_dir))

    # Keep first occurrence only while preserving order.
    result: list[str] = []
    seen: set[Path] = set()
    for path in files:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            result.append(str(path))
    return result


def _deep_merge(base: Any, override: Any) -> Any:
    if isinstance(base, MutableMapping) and isinstance(override, Mapping):
        merged = dict(base)
        for key, value in override.items():
            if key in merged:
                merged[key] = _deep_merge(merged[key], value)
            else:
                merged[key] = value
        return merged
    if override is None:
        return base
    return override


def load_compose_file(path: str | os.PathLike[str]) -> dict[str, Any]:
    if yaml is None:
        raise RuntimeError("PyYAML is required to read compose files")
    with Path(path).open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    return data if isinstance(data, dict) else {}


def merged_compose_config(files: Sequence[str | os.PathLike[str]]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for path in files:
        if is_compose_file(path):
            merged = _deep_merge(merged, load_compose_file(path))
    return merged


def compose_service_names(
    base: str | os.PathLike[str] | None = None,
    custom_compose: str | os.PathLike[str] | None = None,
    project_dir: str | os.PathLike[str] = ".",
) -> list[str]:
    config = merged_compose_config(compose_files(base, custom_compose, project_dir))
    services = config.get("services", {})
    return list(services.keys()) if isinstance(services, Mapping) else []


def service_exists(
    service: str,
    base: str | os.PathLike[str] | None = None,
    custom_compose: str | os.PathLike[str] | None = None,
    project_dir: str | os.PathLike[str] = ".",
) -> bool:
    return service in compose_service_names(base, custom_compose, project_dir)


def ensure_runtime_installed() -> None:
    if shutil.which("docker") is None:
        _stderr(RUNTIME_ERROR)
        raise SystemExit(1)


def _run(args: Sequence[str], *, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess[str]:
    ensure_runtime_installed()
    return subprocess.run(
        list(args),
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        check=check,
    )


def _compose_base_command(files: Sequence[str | os.PathLike[str]], project_name: str | None = None) -> list[str]:
    ensure_runtime_installed()
    command = ["docker", "compose"]
    if project_name:
        command += ["--project-name", project_name]
    for file_path in files:
        command += ["-f", str(file_path)]
    return command


def container_status(name: str) -> str:
    """Return 'running', 'exited', or 'missing' for a named container."""
    ensure_runtime_installed()
    result = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.Status}}", name],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode != 0:
        return "missing"
    status = result.stdout.strip().lower()
    return "running" if status == "running" else "exited"


def start_container(name: str) -> None:
    _run(["docker", "start", name])


def stop_container(name: str) -> None:
    _run(["docker", "stop", name])


def restart_container(name: str) -> None:
    _run(["docker", "restart", name])


def compose_up(
    files: Sequence[str | os.PathLike[str]],
    services: Sequence[str] | None = None,
    project_name: str | None = None,
) -> None:
    command = _compose_base_command(files, project_name) + ["up", "-d"]
    if services:
        command.extend(services)
    _run(command)


def compose_down(files: Sequence[str | os.PathLike[str]], project_name: str | None = None) -> None:
    _run(_compose_base_command(files, project_name) + ["down", "--volumes", "--remove-orphans"])


def ensure_container_running(
    container_name: str,
    *,
    files: Sequence[str | os.PathLike[str]] | None = None,
    service: str | None = None,
    project_name: str | None = None,
) -> None:
    status = container_status(container_name)
    if status == "running":
        return
    if status == "exited":
        start_container(container_name)
        return
    compose_up(list(files or compose_files()), [service or container_name], project_name)


def exec_in_container(
    container_or_service: str,
    command: Sequence[str] | str,
    *,
    files: Sequence[str | os.PathLike[str]] | None = None,
    project_name: str | None = None,
    skip_tty: bool = False,
    user: str | None = None,
    shell: str | None = None,
    shell_wrapper: bool = False,
) -> int:
    exec_command: list[str]
    if files:
        exec_command = _compose_base_command(files, project_name) + ["exec"]
        if skip_tty:
            exec_command.append("-T")
        if user:
            exec_command += ["--user", user]
        exec_command.append(container_or_service)
    else:
        exec_command = ["docker", "exec"]
        if skip_tty:
            exec_command.append("-i")
        if user:
            exec_command += ["--user", user]
        exec_command.append(container_or_service)

    if isinstance(command, str):
        command_parts = [command]
    else:
        command_parts = list(command)
    if shell_wrapper:
        chosen_shell = shell or "/bin/sh"
        exec_command += [chosen_shell, "-lc", " ".join(command_parts)]
    elif shell:
        exec_command += [shell, "-lc", " ".join(command_parts)]
    else:
        exec_command += command_parts
    return _run(exec_command, check=False).returncode


def project_prefix(project: str | os.PathLike[str]) -> str:
    raw = str(project)
    name = Path(raw).name or "project"
    cleaned = "".join(ch.lower() if ch.isalnum() else "-" for ch in name).strip("-") or "project"
    digest = hashlib.sha1(str(Path(raw).resolve()).encode("utf-8")).hexdigest()[:10]
    return f"appctl-{cleaned}-{digest}"


def volume_name(project: str, volume_spec: Mapping[str, Any] | str) -> str:
    if isinstance(volume_spec, str):
        key = volume_spec
    else:
        key = str(volume_spec.get("name") or volume_spec.get("id") or volume_spec.get("source") or "volume")
    cleaned = "".join(ch.lower() if ch.isalnum() else "-" for ch in key).strip("-") or "volume"
    return f"{project_prefix(project)}-{cleaned}"


def volume_exists(name: str) -> bool:
    ensure_runtime_installed()
    result = subprocess.run(["docker", "volume", "inspect", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return result.returncode == 0


def create_volume(project: str, volume_spec: Mapping[str, Any] | str) -> str | None:
    if isinstance(volume_spec, Mapping) and volume_spec.get("skip_volume") is True:
        return None
    name = volume_name(project, volume_spec)
    if volume_exists(name):
        return name
    _run(
        [
            "docker",
            "volume",
            "create",
            "--label",
            f"{TOOL_LABEL}=appctl",
            "--label",
            f"{PROJECT_LABEL}={project_prefix(project)}",
            "--label",
            f"{VOLUME_LABEL}=true",
            name,
        ]
    )
    return name


def create_volumes(project: str, volume_specs: Iterable[Mapping[str, Any] | str]) -> list[str]:
    created: list[str] = []
    for spec in volume_specs:
        name = create_volume(project, spec)
        if name:
            created.append(name)
    return created


def compose_volume_mounts(project: str, volume_specs: Iterable[Mapping[str, Any] | str]) -> list[str]:
    system = platform.system().lower()
    mounts: list[str] = []
    for spec in volume_specs:
        if isinstance(spec, str):
            mounts.append(spec)
            continue
        if spec.get("skip_volume") is True:
            continue
        if system == "darwin" and spec.get("skip_darwin"):
            continue
        if system == "linux" and spec.get("skip_linux"):
            continue
        target = spec.get("target") or spec.get("destination") or spec.get("mount")
        source = spec.get("source") or spec.get("name")
        if not target:
            continue
        mount_source = volume_name(project, spec) if not source or spec.get("persistent", True) else str(source)
        mode = f":{spec['mode']}" if spec.get("mode") else ""
        mounts.append(f"{mount_source}:{target}{mode}")
    return mounts


def network_name(project: str) -> str:
    return f"{project_prefix(project)}-network"


def create_network(project: str) -> str:
    name = network_name(project)
    if network_exists(name):
        return name
    _run(
        [
            "docker",
            "network",
            "create",
            "--label",
            f"{TOOL_LABEL}=appctl",
            "--label",
            f"{PROJECT_LABEL}={project_prefix(project)}",
            "--label",
            f"{NETWORK_LABEL}=true",
            name,
        ]
    )
    return name


def network_exists(name: str) -> bool:
    ensure_runtime_installed()
    result = subprocess.run(["docker", "network", "inspect", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return result.returncode == 0


def connect_network(network: str, container: str) -> None:
    result = _run(["docker", "network", "connect", network, container], check=False, capture=True)
    if result.returncode != 0:
        raise RuntimeError(f"There was some error connecting to {container}.")
    print(f"Successfully connected {container} to Docker network {network}")


def disconnect_network(network: str, container: str) -> None:
    result = _run(["docker", "network", "disconnect", network, container], check=False, capture=True)
    if result.returncode != 0:
        _stderr(f"Warning: Error in disconnecting from Docker network of {container}")
        return
    print(f"Disconnected {container} from Docker network {network}")


def remove_network(name: str) -> None:
    _run(["docker", "network", "rm", name])


def create_project(project: str, volume_specs: Iterable[Mapping[str, Any] | str] = ()) -> str:
    create_volumes(project, volume_specs)
    return create_network(project)


class AppCtl:
    def __init__(self, project_dir: str | os.PathLike[str] = ".", custom_compose: str | None = None, project_name: str | None = None):
        self.project_dir = Path(project_dir)
        self.custom_compose = custom_compose
        self.project_name = project_name

    @property
    def compose_files(self) -> list[str]:
        return compose_files(project_dir=self.project_dir, custom_compose=self.custom_compose)

    def services(self) -> list[str]:
        return compose_service_names(project_dir=self.project_dir, custom_compose=self.custom_compose)

    def service_exists(self, service: str) -> bool:
        return service_exists(service, project_dir=self.project_dir, custom_compose=self.custom_compose)

    def up(self, services: Sequence[str] | None = None) -> None:
        compose_up(self.compose_files, services, self.project_name)

    def down(self) -> None:
        compose_down(self.compose_files, self.project_name)


def _load_app_config(path: str | os.PathLike[str]) -> dict[str, Any]:
    if yaml is None:
        return {}
    candidate = Path(path)
    if not candidate.is_file():
        return {}
    try:
        data = yaml.safe_load(candidate.read_text()) or {}
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _add_compose_options(parser: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    default = argparse.SUPPRESS if suppress_defaults else None
    parser.add_argument("--compose-file", default=default)
    parser.add_argument("--custom-compose", default=default)


def _config_value(config: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in config:
            return config[name]
    site = config.get("site")
    if isinstance(site, Mapping):
        for name in names:
            if name in site:
                return site[name]
    return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="appctl.py")
    parser.add_argument("--project-dir", default=".")
    parser.add_argument("--config", default="appctl.yml")
    _add_compose_options(parser)
    subparsers = parser.add_subparsers(dest="command")

    site = subparsers.add_parser("site")
    site_sub = site.add_subparsers(dest="site_command")
    site_config = site_sub.add_parser("config")
    _add_compose_options(site_config, suppress_defaults=True)
    site_config.add_argument("--services", action="store_true")
    site_config.add_argument("--service-exists")

    up_parser = subparsers.add_parser("up")
    _add_compose_options(up_parser, suppress_defaults=True)
    up_parser.add_argument("services", nargs="*")
    down_parser = subparsers.add_parser("down")
    _add_compose_options(down_parser, suppress_defaults=True)
    down_parser.set_defaults(_down=True)

    for action in ("start", "stop", "restart", "status"):
        p = subparsers.add_parser(action)
        p.add_argument("container")

    exec_parser = subparsers.add_parser("exec")
    _add_compose_options(exec_parser, suppress_defaults=True)
    exec_parser.add_argument("service")
    exec_parser.add_argument("cmd", nargs=argparse.REMAINDER)
    exec_parser.add_argument("--skip-tty", action="store_true")
    exec_parser.add_argument("--user")
    exec_parser.add_argument("--shell")
    exec_parser.add_argument("--shell-wrapper", action="store_true")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config_path = Path(args.project_dir) / args.config
    app_config = _load_app_config(config_path)
    if not app_config and args.config == "appctl.yml":
        app_config = _load_app_config(Path(args.project_dir) / "config.yaml")
    custom = args.custom_compose or _config_value(app_config, "custom-compose", "custom_compose")
    base = args.compose_file or _config_value(app_config, "compose-file", "compose_file")
    project_name = _config_value(app_config, "project-name", "project_name", "name")

    if args.command == "site" and args.site_command == "config":
        if args.services:
            for service in compose_service_names(base=base, custom_compose=custom, project_dir=args.project_dir):
                print(service)
            return 0
        if args.service_exists:
            return 0 if service_exists(args.service_exists, base=base, custom_compose=custom, project_dir=args.project_dir) else 1
        parser.error("site config requires --services or --service-exists")

    if args.command == "up":
        files = compose_files(base=base, custom_compose=custom, project_dir=args.project_dir)
        compose_up(files, args.services, project_name)
        return 0
    if args.command == "down":
        files = compose_files(base=base, custom_compose=custom, project_dir=args.project_dir)
        compose_down(files, project_name)
        return 0
    if args.command == "start":
        start_container(args.container)
        return 0
    if args.command == "stop":
        stop_container(args.container)
        return 0
    if args.command == "restart":
        restart_container(args.container)
        return 0
    if args.command == "status":
        print(container_status(args.container))
        return 0
    if args.command == "exec":
        files = compose_files(base=base, custom_compose=custom, project_dir=args.project_dir)
        return exec_in_container(
            args.service,
            args.cmd,
            files=files,
            project_name=project_name,
            skip_tty=args.skip_tty,
            user=args.user,
            shell=args.shell,
            shell_wrapper=args.shell_wrapper,
        )

    parser.print_help()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
