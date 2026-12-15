"""Which container engine this process talks to: Docker, Docker Rootless, OrbStack, or Podman.

Resolves the active `Engine` and constructs an immutable `ExecutionTarget` for
local container CLI calls. An explicit `YULON_ENGINE` environment variable wins
for developers and headless gates; otherwise the user's saved runtime preference
in `ui.json` (`UiSettings.container_runtime`) decides, with passive auto-detection
when set to `"auto"`.

When switching runtimes from Settings while idle, `set_runtime_preference()`
advances `generation()` and clears cached CLI/target state so subsequent calls
address the new daemon cleanly without mutating global `DOCKER_HOST` across
switches. WSL-resident servers (`wsl_distro` set) route inside their distro and
never consult the host's `ExecutionTarget`.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_args

from yulon.log import get_logger

logger = get_logger(__name__)

Engine = Literal["docker", "docker-rootless", "orbstack", "podman"]
"""Which local container runtime answers this process's `docker` commands."""

RuntimePreference = Literal[
    "auto",
    "docker-rootless",
    "docker-engine",
    "docker-desktop",
    "orbstack",
    "podman",
]
"""Saved container runtime preference in `ui.json`."""

KNOWN_ENGINES: frozenset[str] = frozenset(get_args(Engine))
"""Every valid `Engine` token recorded in `.yulon-install.json`."""

VALID_CONTAINER_RUNTIMES: tuple[RuntimePreference, ...] = get_args(RuntimePreference)
"""Every valid `RuntimePreference` value, derived directly from the `Literal` union."""

ENGINE_ENV_VAR = "YULON_ENGINE"
"""Developer/CLI environment override naming the engine."""

PODMAN_SWITCH_VALUE = "podman"
ROOTLESS_SWITCH_VALUE = "docker-rootless"
ORBSTACK_SWITCH_VALUE = "orbstack"
DOCKER_SWITCH_VALUES: frozenset[str] = frozenset({"docker", "docker-engine", "docker-desktop"})

ENGINE_DISPLAY_NAMES: dict[str, str] = {
    "docker": "Docker",
    "docker-engine": "Docker Engine",
    "docker-desktop": "Docker Desktop",
    "docker-rootless": "Docker Rootless",
    "orbstack": "OrbStack",
    "podman": "Podman",
}

_resolved: Engine | None = None
"""Cached active engine; cleared on runtime switch or `_reset_for_tests()`."""

_preference_override: RuntimePreference | None = None
"""In-memory runtime preference when changed before or without disk persistence."""

_managed_docker_host: str | None = None
"""`DOCKER_HOST` value written into `os.environ` by `apply_docker_host()`, if any."""

_generation: int = 0
"""Monotonic counter bumped whenever the active runtime target changes."""


def _is_foreign_ambient_host(host: str | None) -> bool:
    """True when `host` is a user-supplied `DOCKER_HOST` (not empty and not Yu'lon's own)."""
    return bool(host) and host != _managed_docker_host


@dataclass(frozen=True)
class ExecutionTarget:
    """Immutable subprocess routing for the active local container engine.

    `clear_context` strips `DOCKER_CONTEXT` and TLS env vars when an explicit
    local Unix socket is bound, because `DOCKER_CONTEXT` outranks `DOCKER_HOST`
    in the Docker CLI and would otherwise redirect commands to another instance.
    """

    engine: Engine
    docker_host: str | None = None
    bin_dir: Path | None = None
    clear_context: bool = False

    @property
    def rootless_uid_map(self) -> bool:
        """True when container `0:0` maps to the invoking host user (`$UID:$GID`)."""
        return self.engine in ("docker-rootless", "podman")

    def apply_to_env(self, extra: Mapping[str, str] | None = None) -> dict[str, str] | None:
        """Build `os.environ` + `extra` + this target's routing, or None when unchanged."""
        if self.docker_host is None and self.bin_dir is None and not self.clear_context:
            return {**os.environ, **extra} if extra is not None else None
        env = {**os.environ, **extra} if extra is not None else dict(os.environ)
        if self.clear_context:
            env.pop("DOCKER_CONTEXT", None)
            env.pop("DOCKER_TLS_VERIFY", None)
            env.pop("DOCKER_CERT_PATH", None)
        if self.docker_host is not None:
            ambient = env.get("DOCKER_HOST")
            if not _is_foreign_ambient_host(ambient):
                env["DOCKER_HOST"] = self.docker_host
        if self.bin_dir is not None:
            directory = str(self.bin_dir)
            entries = [part for part in env.get("PATH", "").split(os.pathsep) if part]
            env["PATH"] = os.pathsep.join([directory, *(p for p in entries if p != directory)])
        return env


def display_name(engine_or_pref: str) -> str:
    """Human-facing name for an engine or runtime preference identifier."""
    return ENGINE_DISPLAY_NAMES.get(engine_or_pref, engine_or_pref or "Docker")


def generation() -> int:
    """Current runtime target generation for discarding stale worker poll results."""
    return _generation


def _switch_says_podman(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the developer switch names Podman."""
    env = environ if environ is not None else os.environ
    return env.get(ENGINE_ENV_VAR) == PODMAN_SWITCH_VALUE


def _on_supported_platform(sys_platform: str | None = None, *, wsl: bool | None = None) -> bool:
    """Whether Linux rootless engines (Docker Rootless, Podman) run here: real Linux, not WSL."""
    from yulon import platform

    current = sys_platform if sys_platform is not None else sys.platform
    if current != "linux":
        return False
    return not (wsl if wsl is not None else platform.in_wsl())


def _on_macos(sys_platform: str | None = None) -> bool:
    """Whether OrbStack may run on this machine: macOS (`darwin`) only."""
    current = sys_platform if sys_platform is not None else sys.platform
    return current == "darwin"


def orbstack_app_paths(home: Path | None = None) -> tuple[Path, ...]:
    """Where `OrbStack.app` may be installed on macOS (system Applications or per-user)."""
    user_home = home if home is not None else Path.home()
    return (Path("/Applications/OrbStack.app"), user_home / "Applications" / "OrbStack.app")


def orbstack_xbin(home: Path | None = None) -> Path | None:
    """OrbStack's bundled CLI directory (`Contents/MacOS/xbin`) if present on disk."""
    for app in orbstack_app_paths(home):
        xbin = app / "Contents" / "MacOS" / "xbin"
        if xbin.is_dir():
            return xbin
    return None


def orbstack_socket(home: Path | None = None) -> Path:
    """Where OrbStack's Docker API socket lives (`~/.orbstack/run/docker.sock`, expanded)."""
    user_home = home if home is not None else Path.home()
    return user_home / ".orbstack" / "run" / "docker.sock"


def docker_desktop_macos_socket(home: Path | None = None) -> Path:
    """Where Docker Desktop's API socket lives on macOS (`~/.docker/run/docker.sock`)."""
    user_home = home if home is not None else Path.home()
    return user_home / ".docker" / "run" / "docker.sock"


def rootless_docker_socket(uid: int | None = None, runtime_dir: str | None = None) -> Path:
    """Where Docker Rootless keeps its API socket (`$XDG_RUNTIME_DIR/docker.sock`).

    Falls back to `/run/user/<uid>/docker.sock` when `XDG_RUNTIME_DIR` is unset.
    """
    directory = runtime_dir if runtime_dir is not None else os.environ.get("XDG_RUNTIME_DIR")
    if directory:
        return Path(directory) / "docker.sock"
    if uid is not None:
        who = uid
    elif sys.platform != "win32":
        who = os.getuid()
    else:
        who = 0
    return Path(f"/run/user/{who}/docker.sock")


def _ambient_orbstack_installed() -> bool:
    """Passive filesystem check for OrbStack on macOS (stubbed False in unit tests)."""
    return any(app.exists() for app in orbstack_app_paths()) or orbstack_socket().exists()


def _ambient_rootless_installed() -> bool:
    """Passive check whether Docker Rootless is configured for this Linux user."""
    from yulon import platform

    return platform.user_rootless_configured()


def _ambient_system_docker_installed() -> bool:
    """Passive check whether a system, desktop, or snap Docker install exists on Linux."""
    from yulon import platform

    return platform.linux_docker_on_board() not in ("none", "rootless")


def _read_saved_preference(settings_path: Path | None = None) -> RuntimePreference:
    """Read saved `container_runtime` from `ui.json` (lazy import keeps `--provision` fast)."""
    from yulon import ui_settings

    return ui_settings.load_ui_settings(settings_path).container_runtime


def configured_preference(settings_path: Path | None = None) -> RuntimePreference:
    """The configured runtime preference (`ui.json`, or in-memory override)."""
    if settings_path is None and _preference_override is not None:
        return _preference_override
    return _read_saved_preference(settings_path)


def _foreign_docker_host(env: Mapping[str, str], expected_socket: Path) -> str | None:
    """Non-None when the user exported a `DOCKER_HOST` pointing somewhere else."""
    host = env.get("DOCKER_HOST")
    if not host or host == _managed_docker_host or host == f"unix://{expected_socket}":
        return None
    return host


def _resolve_candidate(
    candidate: RuntimePreference,
    env: Mapping[str, str],
    sys_platform: str | None,
    *,
    wsl: bool | None,
) -> Engine:
    """Turn a requested `RuntimePreference` into a concrete `Engine` for this platform."""
    if candidate == "podman":
        if _on_supported_platform(sys_platform, wsl=wsl):
            foreign = _foreign_docker_host(env, podman_socket())
            if foreign is None:
                return "podman"
            logger.info(f"DOCKER_HOST names {foreign}, not the Podman socket; using Docker")
        return "docker"

    if candidate == "docker-rootless":
        if _on_supported_platform(sys_platform, wsl=wsl):
            foreign = _foreign_docker_host(env, rootless_docker_socket())
            if foreign is None:
                return "docker-rootless"
            logger.info(
                f"DOCKER_HOST names {foreign}, not the rootless Docker socket; using Docker"
            )
        return "docker"

    if candidate == "orbstack":
        if _on_macos(sys_platform):
            foreign = _foreign_docker_host(env, orbstack_socket())
            if foreign is None:
                return "orbstack"
            logger.info(f"DOCKER_HOST names {foreign}, not the OrbStack socket; using Docker")
        return "docker"

    if candidate in ("docker-engine", "docker-desktop"):
        return "docker"

    # `auto`: passive detection without waking stopped VMs or distros.
    if _on_macos(sys_platform):
        if _ambient_orbstack_installed():
            foreign = _foreign_docker_host(env, orbstack_socket())
            if foreign is None:
                return "orbstack"
        return "docker"

    if _on_supported_platform(sys_platform, wsl=wsl):
        if _ambient_rootless_installed():
            foreign = _foreign_docker_host(env, rootless_docker_socket())
            if foreign is None:
                return "docker-rootless"
    return "docker"


def resolve(
    environ: dict[str, str] | None = None,
    sys_platform: str | None = None,
    *,
    wsl: bool | None = None,
    preference: RuntimePreference | None = None,
) -> Engine:
    """Which local container engine this process talks to, cached until switched.

    Precedence:
    1. `YULON_ENGINE` env var (`podman`, `docker-rootless`, `orbstack`, `docker` /
       `docker-engine` / `docker-desktop`); unrecognized values fall back to `"docker"`
       so typos never activate an unintended engine.
    2. Explicit `preference` or saved `UiSettings.container_runtime`.
    3. Passive `"auto"` detection (OrbStack when installed on macOS; Docker Rootless
       when configured on real Linux; `"docker"` otherwise).
    """
    global _resolved
    if _resolved is not None:
        return _resolved
    env: Mapping[str, str] = environ if environ is not None else os.environ
    raw_switch = env.get(ENGINE_ENV_VAR)
    if raw_switch is not None:
        if raw_switch == PODMAN_SWITCH_VALUE:
            engine = _resolve_candidate("podman", env, sys_platform, wsl=wsl)
        elif raw_switch == ROOTLESS_SWITCH_VALUE:
            engine = _resolve_candidate("docker-rootless", env, sys_platform, wsl=wsl)
        elif raw_switch == ORBSTACK_SWITCH_VALUE:
            engine = _resolve_candidate("orbstack", env, sys_platform, wsl=wsl)
        elif raw_switch in DOCKER_SWITCH_VALUES:
            engine = "docker"
        else:
            engine = "docker"
    else:
        chosen = preference if preference is not None else configured_preference()
        engine = _resolve_candidate(chosen, env, sys_platform, wsl=wsl)
    _resolved = engine
    return engine


def _clear_managed_docker_host() -> None:
    """Remove any `DOCKER_HOST` Yu'lon itself exported at startup before switching targets."""
    global _managed_docker_host
    if _managed_docker_host is not None and os.environ.get("DOCKER_HOST") == _managed_docker_host:
        os.environ.pop("DOCKER_HOST", None)
    _managed_docker_host = None


def set_runtime_preference(
    preference: str,
    *,
    persist: bool = True,
    settings_path: Path | None = None,
) -> bool:
    """Switch the active container runtime preference and invalidate cached CLI state.

    Advances `generation()` so in-flight background polls from before the switch
    are ignored by views. Returns True when persisted (or when `persist=False`).
    """
    global _resolved, _preference_override, _generation
    from yulon import platform, ui_settings

    cleaned = ui_settings.clean_container_runtime(preference)
    _clear_managed_docker_host()
    _preference_override = cleaned
    _resolved = None
    _generation += 1
    platform.clear_docker_program_cache()
    if not persist:
        return True
    return ui_settings.remember_container_runtime(cleaned, settings_path)


def select_default_linux_install_runtime(*, persist: bool = True) -> RuntimePreference:
    """Default new clean Linux setups (`auto` with no system Docker) to Docker Rootless."""
    current = configured_preference()
    if not _on_supported_platform():
        return current
    if os.environ.get(ENGINE_ENV_VAR) is not None:
        return current
    if current != "auto":
        return current
    if not _ambient_system_docker_installed():
        set_runtime_preference("docker-rootless", persist=persist)
        return "docker-rootless"
    return current


def _reset_for_tests() -> None:
    """Forget cached resolution and overrides. Tests only."""
    global _resolved, _preference_override, _generation
    _clear_managed_docker_host()
    _resolved = None
    _preference_override = None
    _generation += 1


def is_podman() -> bool:
    """Whether this process talks to rootless Podman rather than Docker."""
    return resolve() == "podman"


def is_docker_rootless() -> bool:
    """Whether this process talks to Linux Docker Rootless."""
    return resolve() == "docker-rootless"


def is_rootless_engine(chosen: Engine | None = None) -> bool:
    """Whether container `0:0` maps to the host user (`docker-rootless` or `podman`)."""
    active = chosen if chosen is not None else resolve()
    return active in ("docker-rootless", "podman")


def is_orbstack() -> bool:
    """Whether this process talks to OrbStack on macOS."""
    return resolve() == "orbstack"


def podman_socket(uid: int | None = None, runtime_dir: str | None = None) -> Path:
    """Where rootless Podman's API socket lives for this user.

    `$XDG_RUNTIME_DIR/podman/podman.sock`, falling back to
    `/run/user/<uid>/podman/podman.sock`. The seams (both default to this
    process's own answer) exist so a test pins the fallback without becoming
    another user.
    """
    directory = runtime_dir if runtime_dir is not None else os.environ.get("XDG_RUNTIME_DIR")
    if directory:
        return Path(directory) / "podman" / "podman.sock"
    if uid is not None:
        who = uid
    elif sys.platform != "win32":  # Podman is Linux-only; Windows has no uid
        who = os.getuid()
    else:
        who = 0
    return Path(f"/run/user/{who}/podman/podman.sock")


def current_target(
    *,
    environ: Mapping[str, str] | None = None,
    sys_platform: str | None = None,
) -> ExecutionTarget:
    """The immutable `ExecutionTarget` for the currently resolved local runtime."""
    env = environ if environ is not None else os.environ
    active = resolve()
    if active == "podman":
        client = client_dir()
        return ExecutionTarget(
            engine="podman",
            docker_host=f"unix://{podman_socket()}",
            bin_dir=client if (client / "docker").is_file() else None,
            clear_context=True,
        )
    if active == "docker-rootless":
        return ExecutionTarget(
            engine="docker-rootless",
            docker_host=f"unix://{rootless_docker_socket()}",
            clear_context=True,
        )
    if active == "orbstack":
        return ExecutionTarget(
            engine="orbstack",
            docker_host=f"unix://{orbstack_socket()}",
            bin_dir=orbstack_xbin(),
            clear_context=True,
        )
    # `active == "docker"`: when the user explicitly chose `docker-desktop` on macOS
    # or `docker-engine` on Linux, pin the target socket unconditionally (even while
    # stopped) so `currentContext` cannot silently route to a rival running engine.
    pref = configured_preference()
    current_os = sys_platform if sys_platform is not None else sys.platform
    if not _is_foreign_ambient_host(env.get("DOCKER_HOST")):
        if current_os == "darwin" and pref == "docker-desktop":
            sock = docker_desktop_macos_socket()
            desktop_bin = Path("/Applications/Docker.app/Contents/Resources/bin")
            return ExecutionTarget(
                engine="docker",
                docker_host=f"unix://{sock}",
                bin_dir=desktop_bin if desktop_bin.is_dir() else None,
                clear_context=True,
            )
        if current_os == "linux" and pref == "docker-engine":
            return ExecutionTarget(
                engine="docker",
                docker_host="unix:///var/run/docker.sock",
                clear_context=True,
            )
    return ExecutionTarget(engine="docker")


def apply_docker_host(environ: dict[str, str] | None = None) -> None:
    """Point `environ` (`os.environ` by default) at the active engine's socket when needed.

    Preserves T887's contract for CLI/headless callers while extending to
    `docker-rootless` and `orbstack`. Tracks Yu'lon's own `os.environ` write in
    `_managed_docker_host` so live runtime switching can clear it cleanly.
    """
    global _managed_docker_host
    env = environ if environ is not None else os.environ
    active = resolve()
    if active == "docker":
        return
    existing = env.get("DOCKER_HOST")
    if existing and existing != _managed_docker_host:
        logger.info("DOCKER_HOST is already set; leaving it alone")
        return
    url = ""
    if active == "podman":
        url = f"unix://{podman_socket()}"
    elif active == "docker-rootless":
        url = f"unix://{rootless_docker_socket()}"
    elif active == "orbstack":
        url = f"unix://{orbstack_socket()}"
    if url:
        env["DOCKER_HOST"] = url
        if environ is None or environ is os.environ:
            _managed_docker_host = url


def client_dir(home: Path | None = None) -> Path:
    """Where Yu'lon keeps the Docker CLI it downloads for Podman hosts.

    `~/.local/share/yulon/bin` (phase 2 downloads the `docker` binary there).
    The seam is the home directory, so a test does not touch the real one.
    """
    root = home if home is not None else Path.home()
    return root / ".local" / "share" / "yulon" / "bin"
