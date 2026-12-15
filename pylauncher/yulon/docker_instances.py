"""Passive container runtime discovery, safe engine lifecycle, and instance inventory.

Owns the backend logic for Yu'lon's Container Runtime & Instances panel in
Settings:

* **Passive discovery (`inspect_snapshot`)**: lists the container runtimes relevant
  to this OS (OrbStack and Docker Desktop on macOS; Docker Rootless, Docker Engine
  and Podman on Linux; Docker Desktop and WSL2 distros on Windows) without waking
  stopped WSL distros or launching stopped GUI apps.
* **Coordinated engine lifecycle (`start_runtime`, `stop_runtime`, `restart_runtime`)**:
  refuses engine stop/restart while a build, import, restore or backup runs, stops
  running Yu'lon servers through their staged save-first stop first, and on OrbStack
  targets `orbctl docker stop` / `orbctl docker restart` so unrelated Linux VMs stay up.
* **Three-tier container inventory (`list_containers`)**: separates managed Yu'lon
  servers, unregistered on-disk `yulon-*` projects, confirmed exited orphans whose
  server folder is gone, and read-only foreign containers.

No Qt imports live here (style-guide §3). Every user-facing string is plain words
with no raw CLI commands on player lines (`test_player_lines_name_no_commands`).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from yulon import docker, docker_space, engine, platform, runner, state, wsl
from yulon.catalog import composegen
from yulon.engine import RuntimePreference
from yulon.log import get_logger
from yulon.said import SaidByYulon

logger = get_logger(__name__)

PROBE_TIMEOUT_S = 4.0
ACTION_TIMEOUT_S = 45.0
DESKTOP_QUIT_TIMEOUT_S = 15.0

RuntimeStatus = Literal["running", "stopped", "missing", "permission", "unreachable"]
ContainerCategory = Literal["managed", "unregistered", "orphaned", "foreign"]


class TargetRunner(Protocol):
    """Typed subprocess runner protocol for bounded runtime probes and actions."""

    def __call__(
        self,
        command: list[str],
        cwd: Path | None = None,
        *,
        timeout: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]: ...


class RuntimeActionError(RuntimeError, SaidByYulon):
    """Raised when a runtime lifecycle or cleanup action is refused; message is player-safe."""

    def __init__(self, message: str, *, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail


@dataclass(frozen=True)
class RuntimeInstance:
    """One container runtime option on this host and its passively observed state."""

    id: RuntimePreference
    label: str
    status: RuntimeStatus
    active: bool
    installed: bool
    engine_version: str = ""
    compose_version: str = ""
    cpus: int | None = None
    memory_bytes: int | None = None
    data_root: Path | None = None
    free_bytes: int | None = None
    rootless: bool = False
    can_start: bool = False
    can_stop: bool = False
    can_restart: bool = False

    def summary_line(self) -> str:
        """One plain-English status line for the Settings runtime selector."""
        if self.status == "missing":
            return "Not installed on this computer"
        if self.status == "stopped":
            return "Installed, stopped"
        if self.status == "permission":
            return "Running, but this account does not have permission to connect"
        if self.status == "unreachable":
            return "Installed, not answering right now"
        parts: list[str] = ["Running"]
        if self.engine_version:
            ver = f"Engine {self.engine_version}"
            if self.compose_version:
                ver += f", Compose {self.compose_version}"
            parts.append(ver)
        if self.cpus is not None and self.memory_bytes is not None and self.memory_bytes > 0:
            parts.append(f"{self.cpus} CPUs, {docker_space.gb_text(self.memory_bytes)} RAM")
        if self.free_bytes is not None:
            parts.append(f"{docker_space.gb_text(self.free_bytes)} disk free")
        return " · ".join(parts)


@dataclass(frozen=True)
class WslDistroRuntime:
    """Passive summary of a Windows WSL2 distro (stopped distros are never woken)."""

    distro: str
    running: bool
    docker_ready: bool | None = None


@dataclass(frozen=True)
class ContainerEntry:
    """One container on the active runtime, classified by ownership safety tier."""

    container_id: str
    name: str
    state: str
    status_text: str
    project: str
    service: str
    working_dir: Path | None
    ports: str
    category: ContainerCategory
    game_id: str = ""
    folder_exists: bool = False


@dataclass(frozen=True)
class InstanceSnapshot:
    """Complete off-GUI-thread reading of available runtimes and active containers."""

    preference: RuntimePreference
    resolved_engine: engine.Engine
    generation: int
    runtimes: tuple[RuntimeInstance, ...]
    wsl_distros: tuple[WslDistroRuntime, ...]
    containers: tuple[ContainerEntry, ...]
    cache_bytes: int | None = None
    old_build_bytes: int = 0
    old_build_count: int = 0


def _free_disk_bytes(path: Path | None) -> int | None:
    """Free bytes on the volume holding `path` (walking to an existing ancestor), or None."""
    if path is None:
        return None
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return shutil.disk_usage(probe).free
    except OSError:
        return None


def _run_target_probe(
    argv: list[str],
    target: engine.ExecutionTarget,
    *,
    run: TargetRunner = runner.run,
    timeout: float = PROBE_TIMEOUT_S,
) -> subprocess.CompletedProcess[str] | None:
    """Run one bounded probe against `target` without changing process-global state."""
    env = target.apply_to_env()
    try:
        if env is not None:
            return run(argv, timeout=timeout, env=env)
        return run(argv, timeout=timeout)
    except OSError:
        return None


def _probe_socket_daemon(
    cli: str,
    target: engine.ExecutionTarget,
    *,
    data_root_override: Path | None = None,
    run: TargetRunner = runner.run,
) -> tuple[RuntimeStatus, str, str, int | None, int | None, Path | None, bool]:
    """Probe `docker info` + `docker compose version` on a target known to have a socket/daemon."""
    proc = _run_target_probe([cli, "info", "--format", "{{json .}}"], target, run=run)
    if proc is None:
        return ("missing", "", "", None, None, data_root_override, target.rootless_uid_map)
    if proc.returncode != 0:
        said = (proc.stderr or proc.stdout).lower()
        if "permission denied" in said or "access is denied" in said:
            return ("permission", "", "", None, None, data_root_override, target.rootless_uid_map)
        if any(
            phrase in said
            for phrase in (
                "cannot connect",
                "error during connect",
                "no such file",
                "connection refused",
                "502 bad gateway",
                "internal server error",
            )
        ):
            return ("stopped", "", "", None, None, data_root_override, target.rootless_uid_map)
        return ("unreachable", "", "", None, None, data_root_override, target.rootless_uid_map)
    try:
        info = json.loads(proc.stdout)
    except ValueError:
        return ("unreachable", "", "", None, None, data_root_override, target.rootless_uid_map)
    if not isinstance(info, dict):
        return ("unreachable", "", "", None, None, data_root_override, target.rootless_uid_map)
    server_ver = str(info.get("ServerVersion") or "")
    cpus_raw = info.get("NCPU")
    mem_raw = info.get("MemTotal")
    cpus = cpus_raw if isinstance(cpus_raw, int) and cpus_raw > 0 else None
    mem = mem_raw if isinstance(mem_raw, int) and mem_raw > 0 else None
    sec_opts = info.get("SecurityOptions")
    is_rootless = target.rootless_uid_map or (
        isinstance(sec_opts, list)
        and any(isinstance(item, str) and "name=rootless" in item for item in sec_opts)
    )
    root_dir = data_root_override
    if root_dir is None:
        raw_root = info.get("DockerRootDir")
        if isinstance(raw_root, str) and raw_root.strip():
            root_dir = Path(raw_root.strip())
    comp_proc = _run_target_probe([cli, "compose", "version"], target, run=run)
    comp_ver = ""
    if comp_proc is not None and comp_proc.returncode == 0:
        parsed_ver = platform.parse_compose_version(comp_proc.stdout)
        if parsed_ver is not None:
            comp_ver = ".".join(str(part) for part in parsed_ver)
    return ("running", server_ver, comp_ver, cpus, mem, root_dir, is_rootless)


def choices_for_platform(
    here: platform.PlatformId | None = None,
) -> tuple[tuple[RuntimePreference, str], ...]:
    """The `(RuntimePreference, label)` options Settings offers on `here`."""
    os_id = here if here is not None else platform.detect()
    if os_id == "macos":
        return (
            ("auto", "Automatic (prefer OrbStack when installed)"),
            ("orbstack", "OrbStack (Recommended)"),
            ("docker-desktop", "Docker Desktop"),
        )
    if os_id == "linux":
        if platform.in_wsl():
            return (
                ("auto", "Automatic"),
                ("docker-engine", "Docker Engine"),
            )
        return (
            ("auto", "Automatic (Docker Rootless for new setups)"),
            ("docker-rootless", "Docker Rootless (Recommended)"),
            ("docker-engine", "Docker Engine (System)"),
            ("podman", "Podman (Rootless)"),
        )
    return (
        ("auto", "Automatic (Docker Desktop)"),
        ("docker-desktop", "Docker Desktop"),
    )


def _passive_line(label: str, active: bool, status_words: str) -> str:
    dot = "●" if active else "○"
    tag = " (active)" if active else ""
    return f"{dot} {label}{tag}: {status_words}"


def passive_summary_lines(here: platform.PlatformId | None = None) -> tuple[str, ...]:
    """Zero-subprocess filesystem summary of local runtimes, safe for immediate UI display."""
    os_id = here if here is not None else platform.detect()
    resolved = engine.resolve()
    pref = engine.configured_preference()
    if os_id == "macos":
        orb_app = platform.find_orbstack() is not None
        orb_sock = engine.orbstack_socket().exists()
        desk_app = Path("/Applications/Docker.app").exists()
        desk_sock = engine.docker_desktop_macos_socket().exists()
        orb_active = resolved == "orbstack"
        desk_active = resolved == "docker" and (pref == "docker-desktop" or not orb_active)
        orb_state = (
            "Socket present" if orb_sock else ("Installed, stopped" if orb_app else "Not installed")
        )
        desk_state = (
            "Socket present"
            if desk_sock
            else ("Installed, stopped" if desk_app else "Not installed")
        )
        return (
            _passive_line("OrbStack", orb_active, orb_state),
            _passive_line("Docker Desktop", desk_active, desk_state),
        )
    if os_id == "linux":
        rl_sock = engine.rootless_docker_socket().exists()
        rl_inst = rl_sock or platform.user_rootless_configured()
        sys_sock = Path("/var/run/docker.sock").exists()
        sys_inst = sys_sock or platform.docker_service_installed()
        rl_active = resolved == "docker-rootless"
        sys_active = resolved == "docker" and pref != "podman"
        rl_state = (
            "Socket present" if rl_sock else ("Installed, stopped" if rl_inst else "Not installed")
        )
        sys_state = (
            "Socket present"
            if sys_sock
            else ("Installed, stopped" if sys_inst else "Not installed")
        )
        out = [
            _passive_line("Docker Rootless", rl_active, rl_state),
            _passive_line("Docker Engine (System)", sys_active, sys_state),
        ]
        if resolved == "podman" or engine.podman_socket().exists():
            pod_sock = engine.podman_socket().exists()
            out.append(
                _passive_line(
                    "Podman (Rootless)",
                    resolved == "podman",
                    "Socket present" if pod_sock else "Stopped",
                )
            )
        return tuple(out)
    known = any(p.is_file() for p in platform.docker_desktop_known_paths())
    words = (
        "Installed — press Refresh to check engine and containers"
        if known
        else "Press Refresh to check engine and containers"
    )
    return (_passive_line("Docker Desktop (WSL2)", True, words),)


def _discover_macos(
    resolved: engine.Engine,
    pref: RuntimePreference,
    *,
    run: TargetRunner = runner.run,
) -> tuple[RuntimeInstance, ...]:
    """Passively inspect OrbStack and Docker Desktop on macOS without launching either."""
    orb_app = platform.find_orbstack()
    orb_sock = engine.orbstack_socket()
    orb_xbin = engine.orbstack_xbin()
    orb_orbctl = platform.find_orbctl()
    orb_installed = orb_app is not None or orb_sock.exists()
    orb_cli = (
        str(orb_xbin / "docker")
        if orb_xbin is not None and (orb_xbin / "docker").is_file()
        else (platform.docker_program() or "docker")
    )
    orb_data = platform.macos_orbstack_data_root() if orb_installed else None
    if not orb_installed:
        orb_state: tuple[RuntimeStatus, str, str, int | None, int | None, Path | None, bool] = (
            "missing",
            "",
            "",
            None,
            None,
            None,
            False,
        )
    elif not orb_sock.exists():
        orb_state = ("stopped", "", "", None, None, orb_data, False)
    else:
        orb_target = engine.ExecutionTarget(
            engine="orbstack",
            docker_host=f"unix://{orb_sock}",
            bin_dir=orb_xbin,
            clear_context=True,
        )
        orb_state = _probe_socket_daemon(orb_cli, orb_target, data_root_override=orb_data, run=run)

    desk_app = Path("/Applications/Docker.app")
    desk_sock = engine.docker_desktop_macos_socket()
    desk_bin = desk_app / "Contents" / "Resources" / "bin"
    desk_installed = desk_app.exists() or desk_sock.exists()
    desk_cli = (
        str(desk_bin / "docker")
        if (desk_bin / "docker").is_file()
        else (platform.docker_program() or "docker")
    )
    desk_data = platform.macos_docker_desktop_data_root() if desk_installed else None
    if not desk_installed:
        desk_state: tuple[RuntimeStatus, str, str, int | None, int | None, Path | None, bool] = (
            "missing",
            "",
            "",
            None,
            None,
            None,
            False,
        )
    elif not desk_sock.exists():
        desk_state = ("stopped", "", "", None, None, desk_data, False)
    else:
        desk_target = engine.ExecutionTarget(
            engine="docker",
            docker_host=f"unix://{desk_sock}",
            bin_dir=desk_bin if desk_bin.is_dir() else None,
            clear_context=True,
        )
        desk_state = _probe_socket_daemon(
            desk_cli, desk_target, data_root_override=desk_data, run=run
        )

    orb_status, orb_ev, orb_cv, orb_cpu, orb_mem, orb_root, _ = orb_state
    desk_status, desk_ev, desk_cv, desk_cpu, desk_mem, desk_root, _ = desk_state
    orb_active = resolved == "orbstack"
    desk_active = resolved == "docker" and (pref == "docker-desktop" or not orb_active)
    return (
        RuntimeInstance(
            id="orbstack",
            label="OrbStack",
            status=orb_status,
            active=orb_active,
            installed=orb_installed,
            engine_version=orb_ev,
            compose_version=orb_cv,
            cpus=orb_cpu,
            memory_bytes=orb_mem,
            data_root=orb_root,
            free_bytes=_free_disk_bytes(orb_root),
            rootless=False,
            can_start=orb_installed and orb_status != "running",
            can_stop=orb_status == "running" and orb_orbctl is not None,
            can_restart=orb_status == "running" and orb_orbctl is not None,
        ),
        RuntimeInstance(
            id="docker-desktop",
            label="Docker Desktop",
            status=desk_status,
            active=desk_active,
            installed=desk_installed,
            engine_version=desk_ev,
            compose_version=desk_cv,
            cpus=desk_cpu,
            memory_bytes=desk_mem,
            data_root=desk_root,
            free_bytes=_free_disk_bytes(desk_root),
            rootless=False,
            can_start=desk_installed and desk_status != "running",
            can_stop=desk_status == "running",
            can_restart=desk_status == "running",
        ),
    )


def _discover_linux(
    resolved: engine.Engine,
    pref: RuntimePreference,
    *,
    run: TargetRunner = runner.run,
) -> tuple[RuntimeInstance, ...]:
    """Passively inspect Docker Rootless, System Docker Engine, and Podman on Linux."""
    cli = platform.docker_program() or "docker"
    rl_sock = engine.rootless_docker_socket()
    rl_units = platform.user_rootless_configured() or any(
        p.exists() for p in platform.docker_rootless_unit_paths()
    )
    rl_installed = (
        rl_units
        or rl_sock.exists()
        or shutil.which("dockerd-rootless.sh") is not None
        or shutil.which("dockerd-rootless-setuptool.sh") is not None
    )
    if not rl_installed:
        rl_state: tuple[RuntimeStatus, str, str, int | None, int | None, Path | None, bool] = (
            "missing",
            "",
            "",
            None,
            None,
            None,
            True,
        )
    elif not rl_sock.exists():
        rl_state = (
            "stopped",
            "",
            "",
            None,
            None,
            Path.home() / ".local" / "share" / "docker",
            True,
        )
    else:
        rl_target = engine.ExecutionTarget(
            engine="docker-rootless",
            docker_host=f"unix://{rl_sock}",
            clear_context=True,
        )
        rl_state = _probe_socket_daemon(cli, rl_target, run=run)

    sys_sock = Path("/var/run/docker.sock")
    sys_installed = (
        platform.docker_service_installed()
        or any(p.exists() for p in platform.docker_snap_paths())
        or sys_sock.exists()
    )
    if not sys_installed:
        sys_state: tuple[RuntimeStatus, str, str, int | None, int | None, Path | None, bool] = (
            "missing",
            "",
            "",
            None,
            None,
            None,
            False,
        )
    elif not sys_sock.exists():
        sys_state = ("stopped", "", "", None, None, None, False)
    else:
        sys_target = engine.ExecutionTarget(
            engine="docker",
            docker_host=f"unix://{sys_sock}",
            clear_context=True,
        )
        sys_state = _probe_socket_daemon(cli, sys_target, run=run)

    rl_status, rl_ev, rl_cv, rl_cpu, rl_mem, rl_root, _ = rl_state
    sys_status, sys_ev, sys_cv, sys_cpu, sys_mem, sys_root, sys_is_rl = sys_state
    items: list[RuntimeInstance] = [
        RuntimeInstance(
            id="docker-rootless",
            label="Docker Rootless",
            status=rl_status,
            active=resolved == "docker-rootless",
            installed=rl_installed,
            engine_version=rl_ev,
            compose_version=rl_cv,
            cpus=rl_cpu,
            memory_bytes=rl_mem,
            data_root=rl_root,
            free_bytes=_free_disk_bytes(rl_root),
            rootless=True,
            can_start=rl_installed and rl_status != "running",
            can_stop=rl_status == "running",
            can_restart=rl_status == "running",
        ),
        RuntimeInstance(
            id="docker-engine",
            label="Docker Engine (System)",
            status=sys_status,
            active=resolved == "docker" and pref != "podman",
            installed=sys_installed,
            engine_version=sys_ev,
            compose_version=sys_cv,
            cpus=sys_cpu,
            memory_bytes=sys_mem,
            data_root=sys_root,
            free_bytes=_free_disk_bytes(sys_root),
            rootless=sys_is_rl,
            can_start=False,
            can_stop=False,
            can_restart=False,
        ),
    ]

    pod_sock = engine.podman_socket()
    pod_installed = pod_sock.exists() or shutil.which("podman") is not None or resolved == "podman"
    if pod_installed:
        pod_bin = engine.client_dir()
        pod_cli = str(pod_bin / "docker") if (pod_bin / "docker").is_file() else cli
        if not pod_sock.exists():
            pod_state: tuple[RuntimeStatus, str, str, int | None, int | None, Path | None, bool] = (
                "stopped",
                "",
                "",
                None,
                None,
                None,
                True,
            )
        else:
            pod_target = engine.ExecutionTarget(
                engine="podman",
                docker_host=f"unix://{pod_sock}",
                bin_dir=pod_bin if (pod_bin / "docker").is_file() else None,
                clear_context=True,
            )
            pod_state = _probe_socket_daemon(pod_cli, pod_target, run=run)
        p_status, p_ev, p_cv, p_cpu, p_mem, p_root, _ = pod_state
        items.append(
            RuntimeInstance(
                id="podman",
                label="Podman (Rootless)",
                status=p_status,
                active=resolved == "podman",
                installed=True,
                engine_version=p_ev,
                compose_version=p_cv,
                cpus=p_cpu,
                memory_bytes=p_mem,
                data_root=p_root,
                free_bytes=_free_disk_bytes(p_root),
                rootless=True,
                can_start=p_status != "running",
                can_stop=p_status == "running",
                can_restart=p_status == "running",
            )
        )
    return tuple(items)


def _discover_windows(
    *,
    run: TargetRunner = runner.run,
    list_distros: Callable[[], tuple[wsl.Distro, ...]] = wsl.distro_states,
    distro_ready: Callable[[str], bool] | None = None,
) -> tuple[tuple[RuntimeInstance, ...], tuple[WslDistroRuntime, ...]]:
    """Passively inspect Docker Desktop and WSL2 distros on Windows (never waking stopped ones)."""
    cli = platform.docker_program()
    known_installed = cli is not None or any(
        p.is_file() for p in platform.docker_desktop_known_paths()
    )
    data_root = platform.docker_desktop_data_root()
    if cli is None:
        desk_state: tuple[RuntimeStatus, str, str, int | None, int | None, Path | None, bool] = (
            "stopped" if known_installed else "missing",
            "",
            "",
            None,
            None,
            data_root,
            False,
        )
    else:
        desk_target = engine.ExecutionTarget(engine="docker")
        desk_state = _probe_socket_daemon(cli, desk_target, data_root_override=data_root, run=run)
    d_status, d_ev, d_cv, d_cpu, d_mem, d_root, _ = desk_state
    desktop = RuntimeInstance(
        id="docker-desktop",
        label="Docker Desktop (WSL2)",
        status=d_status,
        active=True,
        installed=known_installed or d_status == "running",
        engine_version=d_ev,
        compose_version=d_cv,
        cpus=d_cpu,
        memory_bytes=d_mem,
        data_root=d_root,
        free_bytes=_free_disk_bytes(d_root),
        rootless=False,
        can_start=(known_installed or cli is not None) and d_status != "running",
        can_stop=False,
        can_restart=False,
    )
    ask_distro = (
        distro_ready
        if distro_ready is not None
        else (lambda name: docker.daemon_ready(wsl_distro=name, timeout=PROBE_TIMEOUT_S))
    )
    distros: list[WslDistroRuntime] = []
    for item in list_distros():
        if item.name.lower().startswith("docker-desktop"):
            continue
        ready = ask_distro(item.name) if item.running else None
        distros.append(WslDistroRuntime(distro=item.name, running=item.running, docker_ready=ready))
    return (desktop,), tuple(distros)


def _format_inspect_ports(network_settings: object) -> str:
    """Format published host port bindings from `docker inspect`'s `NetworkSettings.Ports`."""
    if not isinstance(network_settings, dict):
        return ""
    ports_map = network_settings.get("Ports")
    if not isinstance(ports_map, dict):
        return ""
    shown: list[str] = []
    for c_port, bindings in sorted(ports_map.items()):
        if not isinstance(c_port, str):
            continue
        if isinstance(bindings, list) and bindings:
            for item in bindings:
                if isinstance(item, dict):
                    host_ip = str(item.get("HostIp") or "0.0.0.0")
                    host_port = str(item.get("HostPort") or "")
                    if host_port:
                        shown.append(f"{host_ip}:{host_port}->{c_port}")
        else:
            shown.append(c_port)
    return ", ".join(shown)


def list_containers(
    known_installs: Sequence[state.KnownInstall] | None = None,
    *,
    here: platform.PlatformId | None = None,
    run: TargetRunner | None = None,
) -> tuple[ContainerEntry, ...]:
    """List every container on the active local runtime, classified into safety tiers.

    Uses `docker ps -a -q` followed by `docker inspect --format '{{json .}}'` so
    `Config.Labels` arrives as a real JSON mapping (unaffected by commas or spaces
    in server folder paths).
    """
    os_id = here if here is not None else platform.detect()
    installs = (
        list(known_installs)
        if known_installs is not None
        else [i for i in state.load_state().installs if i.wsl_distro is None]
    )
    by_dir: dict[Path, str] = {}
    by_project: dict[str, tuple[str, Path]] = {}
    for inst in installs:
        if inst.wsl_distro is not None:
            continue
        try:
            resolved_dir = inst.server_dir.resolve(strict=False)
        except OSError:
            resolved_dir = inst.server_dir
        by_dir[resolved_dir] = inst.game
        proj = composegen.project_name(inst.game, inst.server_dir)
        by_project[proj] = (inst.game, inst.server_dir)

    cli = platform.docker_program()
    if cli is None:
        return ()
    target = engine.current_target()
    runner_fn: TargetRunner = run if run is not None else runner.run
    ids_proc = _run_target_probe(
        [cli, "ps", "-a", "-q", "--no-trunc"],
        target,
        run=runner_fn,
        timeout=PROBE_TIMEOUT_S,
    )
    if ids_proc is None or ids_proc.returncode != 0:
        return ()
    container_ids = [line.strip() for line in ids_proc.stdout.splitlines() if line.strip()]
    if not container_ids:
        return ()

    inspect_proc = _run_target_probe(
        [cli, "inspect", "--format", "{{json .}}", *container_ids],
        target,
        run=runner_fn,
        timeout=PROBE_TIMEOUT_S,
    )
    if inspect_proc is None or inspect_proc.returncode != 0:
        return ()

    entries: list[ContainerEntry] = []
    for raw_line in inspect_proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        cid = str(row.get("Id") or "").strip()
        name = str(row.get("Name") or "").strip().lstrip("/")
        state_obj = row.get("State")
        c_state = (
            str(state_obj.get("Status") or "").strip().lower()
            if isinstance(state_obj, dict)
            else ""
        )
        health_obj = state_obj.get("Health") if isinstance(state_obj, dict) else None
        health_status = (
            str(health_obj.get("Status") or "").strip() if isinstance(health_obj, dict) else ""
        )
        status_text = f"{c_state} ({health_status})" if health_status else c_state
        ports = _format_inspect_ports(row.get("NetworkSettings"))
        cfg = row.get("Config")
        raw_labels = cfg.get("Labels") if isinstance(cfg, dict) else None
        labels: dict[str, str] = (
            {str(k): str(v) for k, v in raw_labels.items() if isinstance(k, str) and v is not None}
            if isinstance(raw_labels, dict)
            else {}
        )
        project = labels.get("com.docker.compose.project", "")
        service = labels.get("com.docker.compose.service", "")
        raw_wdir = labels.get("com.docker.compose.project.working_dir", "")
        posix_on_windows = os_id == "windows" and raw_wdir.startswith("/")
        working_dir = Path(raw_wdir) if (raw_wdir and not posix_on_windows) else None
        if not cid or not name:
            continue

        category: ContainerCategory = "foreign"
        game_id = ""
        resolved_wdir: Path | None = None
        if working_dir is not None:
            try:
                resolved_wdir = working_dir.resolve(strict=False)
            except OSError:
                resolved_wdir = working_dir

        if project in by_project:
            category = "managed"
            game_id, matched_dir = by_project[project]
            if working_dir is None:
                working_dir = matched_dir
        elif resolved_wdir is not None and resolved_wdir in by_dir:
            category = "managed"
            game_id = by_dir[resolved_wdir]
        elif (
            project.startswith(composegen.PROJECT_PREFIX)
            or name.startswith("yulon-extract-")
            or name.startswith("yulon-git-")
            or name.startswith("yulon-claim-")
        ):
            is_ephemeral_helper = name.startswith(("yulon-extract-", "yulon-git-"))
            stopped = c_state in ("exited", "dead", "created")
            folder_confirmed_gone = working_dir is not None and platform.folder_is_gone(working_dir)
            if stopped and (is_ephemeral_helper or folder_confirmed_gone):
                category = "orphaned"
            else:
                category = "unregistered"

        folder_exists = working_dir is not None and not platform.folder_is_gone(working_dir)
        entries.append(
            ContainerEntry(
                container_id=cid,
                name=name,
                state=c_state,
                status_text=status_text,
                project=project,
                service=service,
                working_dir=working_dir,
                ports=ports,
                category=category,
                game_id=game_id,
                folder_exists=folder_exists,
            )
        )
    return tuple(entries)


def inspect_snapshot(
    *,
    here: platform.PlatformId | None = None,
    known_installs: Sequence[state.KnownInstall] | None = None,
    run: TargetRunner = runner.run,
) -> InstanceSnapshot:
    """Gather the full runtime and container snapshot on a worker thread."""
    gen = engine.generation()
    pref = engine.configured_preference()
    resolved = engine.resolve()
    os_id = here if here is not None else platform.detect()
    wsl_distros: tuple[WslDistroRuntime, ...] = ()
    if os_id == "macos":
        runtimes = _discover_macos(resolved, pref, run=run)
    elif os_id == "windows":
        runtimes, wsl_distros = _discover_windows(run=run)
    else:
        runtimes = _discover_linux(resolved, pref, run=run)

    active_running = any(r.active and r.status == "running" for r in runtimes)
    containers = list_containers(known_installs, here=os_id, run=run) if active_running else ()
    cache_bytes: int | None = None
    old_bytes = 0
    old_count = 0
    if active_running and run is runner.run:
        space = docker_space.read_space(kept_build=None, wsl_distro=None)
        cache_bytes = space.cache_bytes
        if space.old_builds:
            old_count = len(space.old_builds)
            old_bytes = sum(item.size for item in space.old_builds)
    return InstanceSnapshot(
        preference=pref,
        resolved_engine=resolved,
        generation=gen,
        runtimes=runtimes,
        wsl_distros=wsl_distros,
        containers=containers,
        cache_bytes=cache_bytes,
        old_build_bytes=old_bytes,
        old_build_count=old_count,
    )


def start_runtime(
    runtime_id: RuntimePreference,
    *,
    run: TargetRunner = runner.run,
) -> str:
    """Start `runtime_id` on a worker thread and return a player-safe status sentence."""
    if runtime_id == "orbstack":
        problem = platform.open_orbstack(lambda argv: run(argv, timeout=ACTION_TIMEOUT_S))
        if problem is not None:
            raise RuntimeActionError(problem)
        return "OrbStack was started."
    if runtime_id == "docker-rootless":
        problem = platform.start_rootless_docker(lambda argv: run(argv, timeout=ACTION_TIMEOUT_S))
        if problem is not None:
            raise RuntimeActionError(problem)
        return "Docker Rootless was started."
    if runtime_id == "podman":
        proc = run(list(platform.PODMAN_SOCKET_START_COMMAND), timeout=ACTION_TIMEOUT_S)
        if proc.returncode != 0:
            raise RuntimeActionError(
                platform.PODMAN_NOT_READY_SENTENCE,
                detail=(proc.stderr or proc.stdout).strip(),
            )
        return "Podman's user socket was started."
    if runtime_id == "docker-desktop":
        problem = platform.open_docker_desktop(lambda argv: run(argv, timeout=ACTION_TIMEOUT_S))
        if problem is not None:
            raise RuntimeActionError(problem)
        return "Docker Desktop is starting."
    raise RuntimeActionError("This runtime cannot be started automatically from here.")


def _ensure_safe_to_stop_engine(
    *,
    busy_reason: Callable[[], str | None] | None,
    stop_managed_servers: Callable[[], str | None] | None,
) -> None:
    """Refuse stopping/restarting an engine during jobs, and save+stop running Yu'lon servers."""
    refused = docker_space.build_press_refusal()
    if refused is not None:
        raise RuntimeActionError(refused)
    if busy_reason is not None:
        reason = busy_reason()
        if reason:
            raise RuntimeActionError(reason)
    if stop_managed_servers is not None:
        stop_problem = stop_managed_servers()
        if stop_problem:
            raise RuntimeActionError(stop_problem)


def stop_runtime(
    runtime_id: RuntimePreference,
    *,
    busy_reason: Callable[[], str | None] | None = None,
    stop_managed_servers: Callable[[], str | None] | None = None,
    run: TargetRunner = runner.run,
) -> str:
    """Safely stop `runtime_id` after draining and stopping any running Yu'lon servers."""
    _ensure_safe_to_stop_engine(busy_reason=busy_reason, stop_managed_servers=stop_managed_servers)
    if runtime_id == "orbstack":
        orbctl = platform.find_orbctl()
        if orbctl is None:
            raise RuntimeActionError("OrbStack's control tool was not found on this Mac.")
        proc = run([orbctl, "docker", "stop"], timeout=ACTION_TIMEOUT_S)
        if proc.returncode != 0:
            raise RuntimeActionError(
                "OrbStack's Docker engine could not be stopped. Details has what it said.",
                detail=(proc.stderr or proc.stdout).strip(),
            )
        return "OrbStack's Docker engine is stopped."
    if runtime_id == "docker-rootless":
        proc = run(["systemctl", "--user", "stop", "docker"], timeout=ACTION_TIMEOUT_S)
        if proc.returncode != 0:
            raise RuntimeActionError(
                "Docker Rootless could not be stopped. Details has what it said.",
                detail=(proc.stderr or proc.stdout).strip(),
            )
        return "Docker Rootless is stopped."
    if runtime_id == "podman":
        proc = run(
            ["systemctl", "--user", "stop", "podman.socket", "podman.service"],
            timeout=ACTION_TIMEOUT_S,
        )
        if proc.returncode != 0:
            raise RuntimeActionError(
                "Podman could not be stopped. Details has what it said.",
                detail=(proc.stderr or proc.stdout).strip(),
            )
        return "Podman is stopped."
    if runtime_id == "docker-desktop" and platform.detect() == "macos":
        proc = run(["osascript", "-e", 'quit app "Docker"'], timeout=ACTION_TIMEOUT_S)
        if proc.returncode != 0:
            raise RuntimeActionError(
                "Docker Desktop could not be closed automatically. Quit it from the menu bar.",
                detail=(proc.stderr or proc.stdout).strip(),
            )
        return "Docker Desktop was asked to quit."
    raise RuntimeActionError("This runtime cannot be stopped from here.")


def _wait_macos_desktop_stopped(
    *,
    run: TargetRunner = runner.run,
    timeout: float = DESKTOP_QUIT_TIMEOUT_S,
) -> None:
    """Wait until macOS Docker Desktop's socket disappears or stops answering before restart."""
    sock = engine.docker_desktop_macos_socket()
    cli = platform.docker_program() or "docker"
    target = engine.ExecutionTarget(
        engine="docker",
        docker_host=f"unix://{sock}",
        clear_context=True,
    )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not sock.exists():
            return
        probe = _run_target_probe([cli, "info"], target, run=run, timeout=2.0)
        if probe is None or probe.returncode != 0:
            return
        time.sleep(0.5)


def restart_runtime(
    runtime_id: RuntimePreference,
    *,
    busy_reason: Callable[[], str | None] | None = None,
    stop_managed_servers: Callable[[], str | None] | None = None,
    run: TargetRunner = runner.run,
) -> str:
    """Safely restart `runtime_id` after draining and stopping any running Yu'lon servers."""
    _ensure_safe_to_stop_engine(busy_reason=busy_reason, stop_managed_servers=stop_managed_servers)
    if runtime_id == "orbstack":
        orbctl = platform.find_orbctl()
        if orbctl is None:
            raise RuntimeActionError("OrbStack's control tool was not found on this Mac.")
        proc = run([orbctl, "docker", "restart"], timeout=ACTION_TIMEOUT_S)
        if proc.returncode != 0:
            raise RuntimeActionError(
                "OrbStack's Docker engine could not be restarted. Details has what it said.",
                detail=(proc.stderr or proc.stdout).strip(),
            )
        return "OrbStack's Docker engine was restarted."
    if runtime_id == "docker-rootless":
        proc = run(["systemctl", "--user", "restart", "docker"], timeout=ACTION_TIMEOUT_S)
        if proc.returncode != 0:
            raise RuntimeActionError(
                "Docker Rootless could not be restarted. Details has what it said.",
                detail=(proc.stderr or proc.stdout).strip(),
            )
        return "Docker Rootless was restarted."
    if runtime_id == "podman":
        proc = run(["systemctl", "--user", "restart", "podman.socket"], timeout=ACTION_TIMEOUT_S)
        if proc.returncode != 0:
            raise RuntimeActionError(
                "Podman could not be restarted. Details has what it said.",
                detail=(proc.stderr or proc.stdout).strip(),
            )
        return "Podman's user socket was restarted."
    if runtime_id == "docker-desktop" and platform.detect() == "macos":
        stop_runtime("docker-desktop", run=run)
        _wait_macos_desktop_stopped(run=run)
        return start_runtime("docker-desktop", run=run)
    raise RuntimeActionError("This runtime cannot be restarted from here.")


def remove_orphaned_containers(
    *,
    known_installs: Sequence[state.KnownInstall] | None = None,
    run: TargetRunner = runner.run,
    remove_container: Callable[[str], str] = docker.remove_finished_container,
) -> str:
    """Remove confirmed exited orphaned Yu'lon containers (never volumes or active folders)."""
    refused = docker_space.build_press_refusal()
    if refused is not None:
        raise RuntimeActionError(refused)
    with docker_space.global_space_lock(
        lambda: RuntimeActionError("Docker cleanup is already running. Wait for it to finish.")
    ):
        entries = list_containers(known_installs, run=run)
        orphans = [
            item
            for item in entries
            if item.category == "orphaned" and item.state in ("exited", "dead", "created")
        ]
        if not orphans:
            return "No leftover stopped containers needed removing."
        removed = 0
        failed = 0
        for item in orphans:
            said = remove_container(item.container_id)
            if not said:
                removed += 1
            else:
                failed += 1
                logger.warning(f"could not remove orphaned container {item.name}: {said}")
        noun = "container" if removed == 1 else "containers"
        sentence = f"Removed {removed} leftover stopped {noun}."
        if failed:
            sentence += f" {failed} could not be removed; the log says why."
        return sentence
