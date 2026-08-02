#!/usr/bin/env python3
"""AppCtl: lightweight project/container orchestration CLI."""
from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
from collections import OrderedDict
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

try:
    import yaml
except ImportError:  # pragma: no cover - exercised only without dependency
    yaml = None

APP_LABEL = "appctl"
LABEL_TOOL = "appctl.tool"
LABEL_PROJECT = "appctl.project"
LABEL_MANAGED = "appctl.managed"
RUNTIME_ERROR = (
    "Error: Container runtime is not installed. Please install the container "
    "runtime to run AppCtl."
)
MISSING_CUSTOM_WARNING = "Warning: File: {path} does not exist. Falling back to default compose file."

COMPOSE_FILENAMES = (
    "compose.yaml",
    "compose.yml",
    "docker-compose.yaml",
    "docker-compose.yml",
)
OVERRIDE_FILENAMES = (
    "compose.override.yaml",
    "compose.override.yml",
    "docker-compose.override.yaml",
    "docker-compose.override.yml",
)


def eprint(message: str) -> None:
    print(message, file=sys.stderr)


def truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def load_yaml(path: Path) -> dict[str, Any]:
    if yaml is None:
        raise SystemExit("PyYAML is required. Install dependencies from requirements.txt.")
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        return {}
    return data


def is_compose_file(path: Path) -> bool:
    if not path.is_file():
        return False
    name = path.name.lower()
    return name.endswith((".yml", ".yaml")) and ("compose" in name or name in COMPOSE_FILENAMES)


def find_project_config(start: Path | None = None) -> Path | None:
    root = (start or Path.cwd()).resolve()
    names = (
        "appctl.yaml",
        "appctl.yml",
        ".appctl.yaml",
        ".appctl.yml",
        "site.yaml",
        "site.yml",
        "project.yaml",
        "project.yml",
    )
    for directory in (root, *root.parents):
        for name in names:
            candidate = directory / name
            if candidate.is_file():
                return candidate
    return None


def load_project_config(config_path: str | None = None) -> tuple[dict[str, Any], Path]:
    if config_path:
        path = Path(config_path).expanduser().resolve()
        return load_yaml(path), path.parent
    discovered = find_project_config()
    if discovered:
        return load_yaml(discovered), discovered.parent
    return {}, Path.cwd().resolve()


def config_get(config: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in config:
            return config[key]
    return default


def project_name(config: Mapping[str, Any], root: Path | None = None) -> str:
    raw = config_get(config, "project", "project_name", "project-name", "name", default=None)
    if isinstance(raw, Mapping):
        raw = config_get(raw, "name", "project", default=None)
    if not raw:
        raw = (root or Path.cwd()).resolve().name
    text = str(raw).strip().lower()
    chars = [c if c.isalnum() else "-" for c in text]
    normalized = "-".join("".join(chars).split("-"))
    return normalized or "appctl-project"


def resource_prefix(config: Mapping[str, Any], root: Path | None = None) -> str:
    explicit = config_get(config, "prefix", "project-prefix", "project_prefix", default=None)
    return str(explicit).strip() if explicit else f"appctl-{project_name(config, root)}"


def resolve_path(path: str | Path, root: Path) -> Path:
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    return candidate.resolve()


def discover_base_compose(config: Mapping[str, Any], root: Path) -> Path | None:
    base = config_get(config, "compose", "compose-file", "compose_file", "docker-compose", default=None)
    if isinstance(base, Mapping):
        base = config_get(base, "file", "path", "base", default=None)
    if base:
        candidate = resolve_path(str(base), root)
        return candidate if is_compose_file(candidate) else None
    for name in COMPOSE_FILENAMES:
        candidate = root / name
        if is_compose_file(candidate):
            return candidate.resolve()
    return None


def custom_compose_path(config: Mapping[str, Any]) -> str | None:
    value = config_get(config, "custom-compose", "custom_compose", "customCompose", default=None)
    if isinstance(value, Mapping):
        value = config_get(value, "file", "path", default=None)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def discover_optional_overrides(root: Path, base: Path | None) -> list[Path]:
    candidates: list[Path] = []
    for name in OVERRIDE_FILENAMES:
        candidate = root / name
        if is_compose_file(candidate):
            candidates.append(candidate.resolve())
    overrides_dir = root / "compose.d"
    if overrides_dir.is_dir():
        for candidate in sorted(overrides_dir.iterdir(), key=lambda p: p.name):
            if is_compose_file(candidate):
                candidates.append(candidate.resolve())
    seen: set[Path] = set()
    result: list[Path] = []
    for candidate in candidates:
        if base and candidate == base.resolve():
            continue
        if candidate not in seen:
            seen.add(candidate)
            result.append(candidate)
    return result


def compose_files(config: Mapping[str, Any] | None = None, root: Path | None = None) -> list[Path]:
    cfg = config or {}
    project_root = root or Path.cwd().resolve()
    files: list[Path] = []
    base = discover_base_compose(cfg, project_root)
    if base:
        files.append(base)
    custom = custom_compose_path(cfg)
    if custom:
        custom_path = resolve_path(custom, project_root)
        if is_compose_file(custom_path):
            files.append(custom_path)
        elif custom_path.exists():
            pass
        else:
            eprint(MISSING_CUSTOM_WARNING.format(path=custom))
    else:
        files.extend(discover_optional_overrides(project_root, base))
    return files


def deep_merge(base: Any, override: Any) -> Any:
    if isinstance(base, Mapping) and isinstance(override, Mapping):
        merged: OrderedDict[str, Any] = OrderedDict()
        for key, value in base.items():
            merged[key] = value
        for key, value in override.items():
            if key in merged:
                merged[key] = deep_merge(merged[key], value)
            else:
                merged[key] = value
        return merged
    return override


def merged_compose_config(config: Mapping[str, Any] | None = None, root: Path | None = None) -> dict[str, Any]:
    merged: Any = OrderedDict()
    for path in compose_files(config, root):
        data = load_yaml(path)
        merged = deep_merge(merged, data)
    return dict(merged or {})


def service_names(config: Mapping[str, Any] | None = None, root: Path | None = None) -> list[str]:
    services = merged_compose_config(config, root).get("services", {})
    if not isinstance(services, Mapping):
        return []
    return [str(name) for name in services.keys()]


def service_exists(name: str, config: Mapping[str, Any] | None = None, root: Path | None = None) -> bool:
    return name in service_names(config, root)


def docker_cmd() -> str:
    docker = shutil.which("docker")
    if not docker:
        eprint(RUNTIME_ERROR)
        raise SystemExit(1)
    return docker


def run_command(args: Sequence[str], *, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(args),
            text=True,
            check=check,
            capture_output=capture,
        )
    except FileNotFoundError:
        eprint(RUNTIME_ERROR)
        raise SystemExit(1)


def docker(args: Sequence[str], *, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess[str]:
    return run_command([docker_cmd(), *args], check=check, capture=capture)


def compose_args(config: Mapping[str, Any], root: Path, extra: Sequence[str]) -> list[str]:
    args: list[str] = [docker_cmd(), "compose"]
    for path in compose_files(config, root):
        args.extend(["-f", str(path)])
    args.extend(["-p", project_name(config, root)])
    args.extend(extra)
    return args


def run_compose(config: Mapping[str, Any], root: Path, extra: Sequence[str], *, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess[str]:
    return run_command(compose_args(config, root, extra), check=check, capture=capture)


def container_status(name: str) -> str:
    result = docker(["inspect", "-f", "{{.State.Status}}", name], check=False, capture=True)
    if result.returncode != 0:
        return "missing"
    status = (result.stdout or "").strip().lower()
    return "running" if status == "running" else "exited"


def create_project_container(name: str, config: Mapping[str, Any], root: Path) -> None:
    services = service_names(config, root)
    if name in services:
        run_compose(config, root, ["up", "-d", name])
    elif services:
        run_compose(config, root, ["up", "-d", services[0]])
    else:
        image = str(config_get(config, "image", "container-image", "container_image", default="busybox"))
        docker(["create", "--name", name, image, "sh"])
        docker(["start", name])


def ensure_container_running(name: str, config: Mapping[str, Any], root: Path) -> None:
    status = container_status(name)
    if status == "running":
        return
    if status == "exited":
        docker(["start", name])
        return
    create_project_container(name, config, root)


def start_container(name: str) -> None:
    if container_status(name) != "running":
        docker(["start", name])


def stop_container(name: str) -> None:
    if container_status(name) == "running":
        docker(["stop", name])


def restart_container(name: str) -> None:
    docker(["restart", name])


def compose_up(config: Mapping[str, Any], root: Path, services: Sequence[str] = ()) -> None:
    run_compose(config, root, ["up", "-d", *services])


def compose_down(config: Mapping[str, Any], root: Path) -> None:
    run_compose(config, root, ["down", "--volumes", "--remove-orphans"])


def exec_in_container(
    service: str,
    command: Sequence[str],
    *,
    config: Mapping[str, Any],
    root: Path,
    skip_tty: bool = False,
    user: str | None = None,
    shell: str | None = None,
    shell_wrapper: bool = False,
) -> int:
    args: list[str] = ["exec"]
    if skip_tty:
        args.append("-T")
    if user:
        args.extend(["--user", user])
    args.append(service)
    if shell_wrapper:
        chosen_shell = shell or "/bin/sh"
        args.extend([chosen_shell, "-lc", " ".join(command)])
    elif shell:
        args.extend([shell, *command])
    else:
        args.extend(command)
    return run_compose(config, root, args, check=False).returncode


def volume_specs(config: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = config_get(config, "volumes", "persistent-volumes", "persistent_volumes", default=[])
    if isinstance(raw, Mapping):
        return [dict({"key": key}, **(value if isinstance(value, Mapping) else {"path": value})) for key, value in raw.items()]
    if isinstance(raw, list):
        return [dict(item) if isinstance(item, Mapping) else {"name": str(item)} for item in raw]
    return []


def platform_key() -> str:
    system = platform.system().lower()
    if system == "darwin":
        return "darwin"
    if system == "linux":
        return "linux"
    return system


def volume_skipped_for_platform(spec: Mapping[str, Any]) -> bool:
    current = platform_key()
    return (current == "darwin" and truthy(spec.get("skip_darwin"))) or (
        current == "linux" and truthy(spec.get("skip_linux"))
    )


def computed_volume_name(spec: Mapping[str, Any], config: Mapping[str, Any], root: Path | None = None) -> str:
    explicit = spec.get("volume_name") or spec.get("volume-name")
    if explicit:
        return str(explicit)
    suffix = spec.get("name") or spec.get("key") or spec.get("id") or spec.get("target") or "data"
    suffix_text = str(suffix).strip().strip("/").replace("/", "-").replace("_", "-")
    suffix_text = "-".join("".join(c if c.isalnum() else "-" for c in suffix_text.lower()).split("-"))
    return f"{resource_prefix(config, root)}-{suffix_text or 'data'}"


def volume_exists(name: str) -> bool:
    return docker(["volume", "inspect", name], check=False, capture=True).returncode == 0


def create_project_volumes(config: Mapping[str, Any], root: Path | None = None) -> None:
    project_root = root or Path.cwd().resolve()
    project = project_name(config, project_root)
    for spec in volume_specs(config):
        if truthy(spec.get("skip_volume")) or volume_skipped_for_platform(spec):
            continue
        prepare_volume_path(spec, project_root)
        name = computed_volume_name(spec, config, project_root)
        if volume_exists(name):
            continue
        docker(
            [
                "volume",
                "create",
                "--label",
                f"{LABEL_TOOL}={APP_LABEL}",
                "--label",
                f"{LABEL_PROJECT}={project}",
                "--label",
                f"{LABEL_MANAGED}=true",
                name,
            ]
        )


def prepare_volume_path(spec: Mapping[str, Any], root: Path) -> None:
    host_path = spec.get("host_path") or spec.get("host-path") or spec.get("host")
    link_path = spec.get("symlink") or spec.get("link") or spec.get("link_path") or spec.get("link-path")
    if not host_path:
        return
    host = resolve_path(str(host_path), root)
    if truthy(spec.get("create_host_path", True)):
        host.mkdir(parents=True, exist_ok=True)
    if not link_path:
        return
    link = resolve_path(str(link_path), root)
    if link.exists() or link.is_symlink():
        return
    link.parent.mkdir(parents=True, exist_ok=True)
    if platform_key() in {"darwin", "linux"}:
        try:
            link.symlink_to(host, target_is_directory=True)
        except OSError:
            link.mkdir(parents=True, exist_ok=True)
    else:
        link.mkdir(parents=True, exist_ok=True)


def compose_volume_mounts(config: Mapping[str, Any], root: Path | None = None) -> list[str]:
    project_root = root or Path.cwd().resolve()
    mounts: list[str] = []
    for spec in volume_specs(config):
        if truthy(spec.get("skip_volume")) or volume_skipped_for_platform(spec):
            continue
        target = spec.get("target") or spec.get("container") or spec.get("path") or spec.get("mount")
        if not target:
            continue
        source = spec.get("source") or spec.get("host") or computed_volume_name(spec, config, project_root)
        mode = spec.get("mode") or spec.get("access")
        mount = f"{source}:{target}"
        if mode:
            mount += f":{mode}"
        mounts.append(mount)
    return mounts


def network_name(config: Mapping[str, Any], root: Path | None = None) -> str:
    explicit = config_get(config, "network", "network-name", "network_name", default=None)
    if isinstance(explicit, Mapping):
        explicit = config_get(explicit, "name", default=None)
    return str(explicit).strip() if explicit else f"{resource_prefix(config, root)}-network"


def network_exists(name: str) -> bool:
    return docker(["network", "inspect", name], check=False, capture=True).returncode == 0


def create_project_network(config: Mapping[str, Any], root: Path | None = None) -> None:
    project_root = root or Path.cwd().resolve()
    name = network_name(config, project_root)
    if network_exists(name):
        return
    docker(
        [
            "network",
            "create",
            "--label",
            f"{LABEL_TOOL}={APP_LABEL}",
            "--label",
            f"{LABEL_PROJECT}={project_name(config, project_root)}",
            "--label",
            f"{LABEL_MANAGED}=true",
            name,
        ]
    )


def connect_network(container: str, config: Mapping[str, Any], root: Path | None = None) -> None:
    name = network_name(config, root)
    result = docker(["network", "connect", name, container], check=False, capture=True)
    if result.returncode == 0:
        print(f"Connected {container} to network {name}.")
        return
    raise RuntimeError(f"There was some error connecting to {container}.")


def disconnect_network(container: str, config: Mapping[str, Any], root: Path | None = None) -> None:
    name = network_name(config, root)
    result = docker(["network", "disconnect", name, container], check=False, capture=True)
    if result.returncode == 0:
        print(f"Disconnected {container} from network {name}.")
    else:
        eprint(f"Warning: Error in disconnecting from Docker network of {container}")


def remove_network(name: str) -> None:
    docker(["network", "rm", name])


def create_project(config: Mapping[str, Any], root: Path | None = None) -> None:
    create_project_volumes(config, root)
    create_project_network(config, root)


def add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", help="Path to AppCtl project configuration")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="appctl.py")
    add_common(parser)
    sub = parser.add_subparsers(dest="command")

    site = sub.add_parser("site")
    site_sub = site.add_subparsers(dest="site_command")
    site_config = site_sub.add_parser("config")
    site_config.add_argument("--services", action="store_true")
    site_config.add_argument("--service-exists")

    project = sub.add_parser("project")
    project_sub = project.add_subparsers(dest="project_command")
    project_sub.add_parser("create")

    container = sub.add_parser("container")
    container_sub = container.add_subparsers(dest="container_command")
    for name in ("ensure", "status", "start", "stop", "restart"):
        p = container_sub.add_parser(name)
        p.add_argument("name")

    compose = sub.add_parser("compose")
    compose_sub = compose.add_subparsers(dest="compose_command")
    up = compose_sub.add_parser("up")
    up.add_argument("services", nargs="*")
    compose_sub.add_parser("down")
    ex = compose_sub.add_parser("exec")
    ex.add_argument("--skip-tty", action="store_true")
    ex.add_argument("--user")
    ex.add_argument("--shell")
    ex.add_argument("--shell-wrapper", action="store_true")
    ex.add_argument("service")
    ex.add_argument("cmd", nargs=argparse.REMAINDER)

    network = sub.add_parser("network")
    network_sub = network.add_subparsers(dest="network_command")
    network_sub.add_parser("create")
    exists = network_sub.add_parser("exists")
    exists.add_argument("name", nargs="?")
    rm = network_sub.add_parser("remove")
    rm.add_argument("name")
    con = network_sub.add_parser("connect")
    con.add_argument("container")
    dis = network_sub.add_parser("disconnect")
    dis.add_argument("container")

    volumes = sub.add_parser("volumes")
    volumes_sub = volumes.add_subparsers(dest="volumes_command")
    volumes_sub.add_parser("create")
    volumes_sub.add_parser("mounts")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config, root = load_project_config(args.config)

    try:
        if args.command == "site" and args.site_command == "config":
            if args.services:
                for name in service_names(config, root):
                    print(name)
                return 0
            if args.service_exists:
                print("true" if service_exists(args.service_exists, config, root) else "false")
                return 0
            parser.error("site config requires --services or --service-exists")

        if args.command == "project" and args.project_command == "create":
            create_project(config, root)
            return 0

        if args.command == "container":
            if args.container_command == "ensure":
                ensure_container_running(args.name, config, root)
            elif args.container_command == "status":
                print(container_status(args.name))
            elif args.container_command == "start":
                start_container(args.name)
            elif args.container_command == "stop":
                stop_container(args.name)
            elif args.container_command == "restart":
                restart_container(args.name)
            else:
                parser.error("container subcommand required")
            return 0

        if args.command == "compose":
            if args.compose_command == "up":
                compose_up(config, root, args.services)
                return 0
            if args.compose_command == "down":
                compose_down(config, root)
                return 0
            if args.compose_command == "exec":
                cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
                if not cmd:
                    parser.error("compose exec requires a command")
                return exec_in_container(
                    args.service,
                    cmd,
                    config=config,
                    root=root,
                    skip_tty=args.skip_tty,
                    user=args.user,
                    shell=args.shell,
                    shell_wrapper=args.shell_wrapper,
                )
            parser.error("compose subcommand required")

        if args.command == "network":
            if args.network_command == "create":
                create_project_network(config, root)
            elif args.network_command == "exists":
                print("true" if network_exists(args.name or network_name(config, root)) else "false")
            elif args.network_command == "remove":
                remove_network(args.name)
            elif args.network_command == "connect":
                connect_network(args.container, config, root)
            elif args.network_command == "disconnect":
                disconnect_network(args.container, config, root)
            else:
                parser.error("network subcommand required")
            return 0

        if args.command == "volumes":
            if args.volumes_command == "create":
                create_project_volumes(config, root)
            elif args.volumes_command == "mounts":
                for mount in compose_volume_mounts(config, root):
                    print(mount)
            else:
                parser.error("volumes subcommand required")
            return 0

        parser.print_help()
        return 0
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
