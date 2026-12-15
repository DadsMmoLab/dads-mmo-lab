"""Focused tests for Docker Rootless migration, macOS OrbStack support, and instance management."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import get_args

import pytest

from yulon import (
    docker_advice,
    docker_instances,
    engine,
    forgetting,
    platform,
    single_controller,
    stack_controller,
    state,
    ui_settings,
)
from yulon.catalog import composegen, native
from yulon.catalog.catalog import CatalogEntry, load_catalog
from yulon.catalog.installer import InstallEngine, InstallOptions, installer_for
from yulon.ui.catalog_view import CatalogView
from yulon.ui.controller_view import ControllerServices, EngineMismatch
from yulon.ui.runtime_view import RuntimeManagementPanel
from yulon.ui.tray_settings import SettingsView
from yulon.ui.widgets.docker_banner import (
    OPEN_ORBSTACK,
    START_DOCKER_ROOTLESS,
    DockerBanner,
)
from yulon.ui.widgets.log_panel import LogPanel

# -- Type invariants, ExecutionTarget, live runtime switching, and WSL isolation -


def test_engine_and_runtime_preference_literals_match_valid_tuples() -> None:
    """`Engine` and `RuntimePreference` stay two-way equal to their runtime sets."""
    assert set(get_args(engine.Engine)) == set(engine.KNOWN_ENGINES)
    assert set(get_args(engine.RuntimePreference)) == set(engine.VALID_CONTAINER_RUNTIMES)
    assert set(get_args(ui_settings.RuntimePreference)) == set(ui_settings.VALID_CONTAINER_RUNTIMES)


def test_live_switch_after_startup_apply_docker_host_cleans_up_managed_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`apply_docker_host()` must never poison `os.environ` across a live runtime switch."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        engine, "orbstack_app_paths", lambda _home=None: (tmp_path / "OrbStack.app",)
    )
    engine.set_runtime_preference("orbstack", persist=False)

    engine.apply_docker_host()
    assert os.environ.get("DOCKER_HOST") == f"unix://{tmp_path}/.orbstack/run/docker.sock"

    # Live switch to Docker Desktop clears Yu'lon's managed DOCKER_HOST and targets Desktop.
    dd_sock = tmp_path / ".docker" / "run" / "docker.sock"
    dd_sock.parent.mkdir(parents=True)
    dd_sock.touch()
    engine.set_runtime_preference("docker-desktop", persist=False)

    assert "DOCKER_HOST" not in os.environ
    assert engine.resolve() == "docker"
    target = engine.current_target(sys_platform="darwin")
    assert target.docker_host == f"unix://{dd_sock}"
    assert target.clear_context is True


def test_execution_target_strips_docker_context_and_prepends_bin_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`DOCKER_CONTEXT` outranks `DOCKER_HOST` in Docker CLI, so explicit targets strip it."""
    xbin = tmp_path / "OrbStack.app" / "Contents" / "MacOS" / "xbin"
    xbin.mkdir(parents=True)
    monkeypatch.setenv("DOCKER_CONTEXT", "desktop-linux")
    monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")
    monkeypatch.setenv("DOCKER_CERT_PATH", "/tmp/certs")
    monkeypatch.setenv("YULON_KEEP_ME", "yes")

    target = engine.ExecutionTarget(
        engine="orbstack",
        docker_host=f"unix://{tmp_path}/.orbstack/run/docker.sock",
        bin_dir=xbin,
        clear_context=True,
    )
    built = target.apply_to_env({"EXTRA_VAR": "42"})
    assert built is not None
    assert built["DOCKER_HOST"] == f"unix://{tmp_path}/.orbstack/run/docker.sock"
    assert "DOCKER_CONTEXT" not in built
    assert "DOCKER_TLS_VERIFY" not in built
    assert "DOCKER_CERT_PATH" not in built
    assert built["YULON_KEEP_ME"] == "yes"
    assert built["EXTRA_VAR"] == "42"
    assert built["PATH"].split(os.pathsep)[0] == str(xbin)


def test_wsl_env_never_leaks_host_unix_docker_socket_or_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A WSL-resident server talks to its distro's daemon, never the host's Unix socket."""
    monkeypatch.setenv("DOCKER_HOST", "unix:///Users/dad/.orbstack/run/docker.sock")
    monkeypatch.setenv("DOCKER_CONTEXT", "orbstack")
    monkeypatch.setenv("WSLENV", "DOCKER_HOST:DOCKER_CONTEXT:EXISTING")

    built = platform.wsl_env({"MYSQL_PWD": "secret"})
    assert "DOCKER_HOST" not in built
    assert "DOCKER_CONTEXT" not in built
    assert built["WSLENV"] == "EXISTING:MYSQL_PWD"


# -- Linux Docker Rootless provisioning & UID/store rules ----------------------


def test_subid_allocation_preserves_valid_refuses_partial_and_aligns_new(
    tmp_path: Path,
) -> None:
    """Existing >=65536 subids stay untouched; partial ones refuse; missing ones align safely."""
    subuid = tmp_path / "subuid"
    subgid = tmp_path / "subgid"
    subuid.write_text("alice:100000:65536\n", encoding="utf-8")
    subgid.write_text("alice:100000:65536\n", encoding="utf-8")

    already = platform.subid_allocation("alice", subuid_path=subuid, subgid_path=subgid)
    assert already.satisfied and already.command is None and already.ambiguous_reason == ""

    fresh = platform.subid_allocation("bob", subuid_path=subuid, subgid_path=subgid)
    assert not fresh.satisfied and fresh.ambiguous_reason == ""
    assert fresh.command == [
        "usermod",
        "--add-subuids",
        "196608-262143",
        "--add-subgids",
        "196608-262143",
        "bob",
    ]

    subuid.write_text("deck:100000:1000\n", encoding="utf-8")
    subgid.write_text("deck:100000:1000\n", encoding="utf-8")
    partial = platform.subid_allocation("deck", subuid_path=subuid, subgid_path=subgid)
    assert not partial.satisfied and partial.command is None
    assert "partial or undersized" in partial.ambiguous_reason


def test_clean_linux_auto_provisions_docker_rootless_without_docker_group(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """New Linux setups default to Docker Rootless: user systemd unit, zero docker-group join."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "config_dir", lambda: tmp_path / "cfg")
    monkeypatch.setattr(platform, "is_steamos", lambda: False)
    monkeypatch.setattr(engine, "_on_supported_platform", lambda *_a, **_k: True)
    monkeypatch.setattr(engine, "_ambient_system_docker_installed", lambda: False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))

    # A packaged `/usr/lib/systemd/user/docker.service` from `docker-ce-rootless-extras`
    # alone must NOT count as active user rootless before the user enables it.
    pkg_user_unit = tmp_path / "usr-systemd-user" / "docker.service"
    pkg_user_unit.parent.mkdir(parents=True)
    pkg_user_unit.write_text(
        "[Service]\nExecStart=/usr/bin/dockerd-rootless.sh\n", encoding="utf-8"
    )
    assert platform.user_rootless_configured(home=tmp_path) is False

    # Clean Linux host (no system Docker installed) selects Docker Rootless on install.
    chosen = engine.select_default_linux_install_runtime(persist=True)
    assert chosen == "docker-rootless"
    assert engine.resolve() == "docker-rootless"

    subuid = tmp_path / "subuid"
    subgid = tmp_path / "subgid"
    subuid.write_text("dad:100000:65536\n", encoding="utf-8")
    subgid.write_text("dad:100000:65536\n", encoding="utf-8")
    orig_subid = platform.subid_allocation
    monkeypatch.setattr(
        platform,
        "subid_allocation",
        lambda user, **_kw: orig_subid(user, subuid_path=subuid, subgid_path=subgid),
    )

    calls: list[list[str]] = []
    ready = {"up": False}

    def fake_run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if argv[:2] == ["docker", "info"]:
            return subprocess.CompletedProcess(argv, 0 if ready["up"] else 1, "", "")
        if argv == ["systemctl", "--user", "enable", "--now", "docker.service"]:
            ready["up"] = True
        return subprocess.CompletedProcess(argv, 0, "", "")

    asked: list[str] = []

    def say_yes(question: str) -> str:
        asked.append(question)
        return "y"

    def which(name: str) -> str | None:
        if name in ("pacman", "dockerd-rootless.sh"):
            return f"/usr/bin/{name}"
        return None

    report = platform.ensure_docker(
        run=fake_run, which=which, user="dad", wait_seconds=5.0, ask=say_yes
    )
    assert report.ok and report.docker_ready
    assert report.docker_group == "not-applicable"
    assert len(asked) == 1 and "Docker Rootless" in asked[0]
    assert not any("usermod" in c and "docker" in c for c in calls), calls
    assert ["systemctl", "--user", "enable", "--now", "docker.service"] in calls
    unit = tmp_path / ".config" / "systemd" / "user" / "docker.service"
    assert unit.is_file() and "/usr/bin/dockerd-rootless.sh" in unit.read_text(encoding="utf-8")
    assert platform.user_rootless_configured(home=tmp_path) is True
    assert engine.resolve() == "docker-rootless"


def test_rootless_engine_maps_compose_user_to_root_and_skips_containerd_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Docker Rootless omits `--user uid:gid`, sets compose `user: '0:0'`, and skips containerd."""
    monkeypatch.setenv("YULON_ENGINE", "docker-rootless")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setattr(engine, "_on_supported_platform", lambda *_a, **_k: True)
    engine._reset_for_tests()

    assert engine.is_docker_rootless() and engine.is_rootless_engine()
    assert platform.container_user_args(platform_id=lambda: "linux") == []
    assert composegen.container_user(platform_id=lambda: "linux") == 'user: "0:0"'
    assert platform.docker_containerd_root() is None


def test_daemon_reporting_rootless_security_option_skips_containerd_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A daemon reporting `name=rootless` never checks `/var/lib/containerd`."""
    ctr_dir = tmp_path / "containerd"
    ctr_dir.mkdir()
    monkeypatch.setattr(platform, "_CONTAINERD_ROOT", ctr_dir)
    monkeypatch.setattr(
        platform,
        "docker_info",
        lambda _run=None: {
            "OperatingSystem": "Arch Linux",
            "DockerRootDir": "/home/dad/.local/share/docker",
            "Driver": "overlayfs",
            "SecurityOptions": ["name=seccomp,profile=builtin", "name=rootless"],
        },
    )
    assert platform.docker_containerd_root() is None


# -- macOS OrbStack discovery, provisioning, firewall, and install prompt ------


def test_orbstack_resolves_socket_xbin_and_provisions_without_sudo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """OrbStack on macOS routes to `~/.orbstack/run/docker.sock` and installs `OrbStack.app`."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(platform, "config_dir", lambda: tmp_path / "cfg")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        engine, "orbstack_app_paths", lambda _home=None: (tmp_path / "OrbStack.app",)
    )
    monkeypatch.setattr(platform, "find_orbstack", lambda *_a, **_k: None)
    engine.set_runtime_preference("orbstack", persist=False)

    assert engine.is_orbstack()
    target = engine.current_target(sys_platform="darwin")
    assert target.docker_host == f"unix://{tmp_path}/.orbstack/run/docker.sock"
    assert target.clear_context is True

    calls: list[list[str]] = []

    def fake_run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if len(argv) >= 2 and Path(argv[0]).name == "docker" and argv[1] == "info":
            return subprocess.CompletedProcess(argv, 1, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    report = platform.ensure_docker(
        run=fake_run,
        which=lambda _n: None,
        download=lambda _url, dest: dest,
        wait_seconds=0.0,
    )
    assert report.platform == "macos"
    joined = [" ".join(c) for c in calls]
    assert not any(c.startswith("sudo") for c in joined)
    assert any("/Volumes/YulonOrbStack/OrbStack.app" in c for c in joined)
    assert any("OrbStack" in c for c in joined)


def _stub_installer_factory(entry: CatalogEntry) -> InstallEngine:
    """Build a real `InstallEngine` whose `run()` writes a stub compose file inline."""
    inst = installer_for(entry)

    def fake_run(
        options: InstallOptions | None = None,
        *,
        cancel: threading.Event | None = None,
        ask: Callable[[str], str | None] | None = None,
    ) -> Iterator[str]:
        del cancel, ask
        if options is not None and options.server_dir is not None:
            options.server_dir.mkdir(parents=True, exist_ok=True)
            (options.server_dir / "docker-compose.yml").write_text(
                "services: {}\n", encoding="utf-8"
            )
        yield "stub install finished"

    object.__setattr__(inst, "run", fake_run)
    return inst


def test_macos_catalog_install_prompts_after_folder_and_skips_off_macos(
    qapp: object, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`CatalogView.start_install` prompts for runtime AFTER folder selection on macOS only."""
    monkeypatch.setattr("yulon.ui.catalog_view._pin_compose_project", lambda _d: None)
    catalog = load_catalog()
    wotlk = catalog.get("wow-wotlk")
    prompted: list[str] = []
    emitted: list[str] = []

    def ask_orbstack(_parent: object, name: str) -> str:
        prompted.append(name)
        return "orbstack"

    def ask_cancel(_parent: object, name: str) -> None:
        prompted.append(name)
        return None

    linux_prompted: list[str] = []

    def ask_linux(_parent: object, name: str) -> str:
        linux_prompted.append(name)
        return "orbstack"

    log_panel = LogPanel()
    try:
        # Cancelling at folder selection must NOT prompt or mutate ui.json!
        cancel_folder_view = CatalogView(
            catalog,
            _stub_installer_factory,
            log_panel,
            home=tmp_path,
            platform_id=lambda: "macos",
            ask_suggestion=lambda _p, _n, _d: None,
            ask_macos_runtime=ask_orbstack,
        )
        assert cancel_folder_view.start_install(wotlk) is False
        assert prompted == []
        assert engine.configured_preference() == "auto"

        # Accepting folder selection prompts on macOS; cancelling runtime prompt aborts cleanly.
        cancel_runtime_view = CatalogView(
            catalog,
            _stub_installer_factory,
            log_panel,
            home=tmp_path,
            platform_id=lambda: "macos",
            ask_suggestion=lambda _p, _n, _d: True,
            ask_macos_runtime=ask_cancel,
        )
        assert cancel_runtime_view.start_install(wotlk) is False
        assert prompted == [wotlk.name]
        assert engine.configured_preference() == "auto"

        # Selecting OrbStack persists preference, emits `runtime_selected`, and starts install.
        mac_view = CatalogView(
            catalog,
            _stub_installer_factory,
            log_panel,
            home=tmp_path,
            platform_id=lambda: "macos",
            ask_suggestion=lambda _p, _n, _d: True,
            ask_macos_runtime=ask_orbstack,
        )
        mac_view.runtime_selected.connect(emitted.append)
        assert mac_view.start_install(wotlk) is True
        log_panel.wait(5000)
        assert emitted == ["orbstack"]
        assert engine.configured_preference() == "orbstack"
        assert ui_settings.load_ui_settings().container_runtime == "orbstack"

        # Linux never triggers the macOS runtime prompt.
        linux_view = CatalogView(
            catalog,
            _stub_installer_factory,
            log_panel,
            home=tmp_path,
            platform_id=lambda: "linux",
            ask_suggestion=lambda _p, _n, _d: None,
            ask_macos_runtime=ask_linux,
        )
        assert linux_view.start_install(wotlk) is False
        assert linux_prompted == []
    finally:
        log_panel.stop()
        log_panel.wait(5000)


def test_docker_banner_and_advice_adapt_to_orbstack_and_rootless(
    qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`docker_advice` and `DockerBanner` show OrbStack and Docker Rootless actions."""
    monkeypatch.setattr(sys, "platform", "darwin")
    engine.set_runtime_preference("orbstack", persist=False)
    orb_advice = docker_advice.advise("not-running", "macos")
    assert orb_advice.action == "open-orbstack" and "OrbStack" in orb_advice.body

    banner = DockerBanner()
    banner.set_runtime_settings_enabled(True)
    banner.show_advice(orb_advice)
    assert not banner.open_button.isHidden() and banner.open_button.text() == OPEN_ORBSTACK
    assert not banner.settings_button.isHidden()

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(engine, "_on_supported_platform", lambda *_a, **_k: True)
    engine.set_runtime_preference("docker-rootless", persist=False)
    rl_advice = docker_advice.advise("not-running", "linux")
    assert rl_advice.action == "start-rootless" and "Docker Rootless" in rl_advice.body
    banner.show_advice(rl_advice)
    assert not banner.open_button.isHidden() and banner.open_button.text() == START_DOCKER_ROOTLESS


# -- InstallState record persistence & fail-closed unknown engine --------------


def test_install_state_round_trips_new_engines_and_fails_closed_on_future_engine(
    tmp_path: Path,
) -> None:
    """`docker-rootless` and `orbstack` round-trip; unknown future engines fail closed."""
    for kind in ("docker-rootless", "orbstack"):
        folder = tmp_path / kind
        folder.mkdir()
        native.write_state(
            folder,
            native.InstallState(
                game_id="wow-wotlk", install_id="12345678", family="azerothcore", engine=kind
            ),
        )
        raw = json.loads((folder / native.STATE_FILE).read_text(encoding="utf-8"))
        assert raw["engine"] == kind
        parsed = native.read_state(folder, valid=())
        assert parsed is not None and parsed.engine == kind

    future = tmp_path / "future"
    future.mkdir()
    (future / native.STATE_FILE).write_text(
        json.dumps(
            {
                "version": 1,
                "game_id": "wow-wotlk",
                "family": "azerothcore",
                "install_id": composegen.install_id(future),
                "engine": "hyper-container-2030",
                "completed": [],
            }
        ),
        encoding="utf-8",
    )
    parsed_future = native.read_state(future, valid=())
    assert parsed_future is not None and parsed_future.engine == "hyper-container-2030"
    services = ControllerServices.for_entry(load_catalog().get("wow-wotlk"), future)
    with pytest.raises(EngineMismatch, match="does not recognise.*hyper-container-2030"):
        services.controller.status()
    assert "hyper-container-2030" in forgetting.engine_unrecognised_refusal("hyper-container-2030")

    # SingleController and StackController also refuse start/stop on engine mismatch!
    cat = load_catalog()
    single_entry = next(s for s in cat.single if s.install.native is not None)
    single_dir = tmp_path / "single-orbstack"
    single_dir.mkdir()
    native.write_state(
        single_dir,
        native.InstallState(
            game_id=single_entry.id,
            install_id="11223344",
            family="single",
            engine="orbstack",
        ),
    )
    sctrl = single_controller.SingleController(single_entry, single_dir)
    with pytest.raises(single_controller.SingleServerError, match="OrbStack"):
        sctrl.start()

    stack_entries = [s for s in cat.single if s.install.stack is not None]
    if stack_entries:
        stack_entry = stack_entries[0]
        stack_dir = tmp_path / "stack-orbstack"
        stack_dir.mkdir()
        native.write_state(
            stack_dir,
            native.InstallState(
                game_id=stack_entry.id,
                install_id="55667788",
                family="stack",
                engine="orbstack",
            ),
        )
        st_ctrl = stack_controller.StackController(stack_entry, stack_dir)
        with pytest.raises(single_controller.SingleServerError, match="OrbStack"):
            st_ctrl.start()


# -- Instance inventory tiers, safe engine stop, and RuntimeManagementPanel ----


def test_list_containers_classifies_tiers_and_handles_commas_in_working_dir(
    tmp_path: Path,
) -> None:
    """`docker inspect` JSON labels preserve commas in paths and never orphan existing dirs."""
    managed_dir = tmp_path / "managed-wotlk"
    managed_dir.mkdir()
    comma_unreg_dir = tmp_path / "Games, Servers" / "existing-tbc-on-disk"
    comma_unreg_dir.mkdir(parents=True)
    gone_dir = tmp_path / "deleted-vanilla"  # parent `tmp_path` exists, leaf does not -> gone

    known = [state.KnownInstall(game="wow-wotlk", server_dir=managed_dir)]
    managed_proj = composegen.project_name("wow-wotlk", managed_dir)
    inspected = [
        {
            "Id": "cid-111111111111",
            "Name": "/ac-worldserver",
            "State": {"Status": "running", "ExitCode": 0},
            "Config": {
                "Labels": {
                    "com.docker.compose.project": managed_proj,
                    "com.docker.compose.service": "ac-worldserver",
                    "com.docker.compose.project.working_dir": str(managed_dir),
                }
            },
            "NetworkSettings": {"Ports": {"8085/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8085"}]}},
        },
        {
            "Id": "cid-222222222222",
            "Name": "/tbc-mangosd",
            "State": {"Status": "exited", "ExitCode": 0},
            "Config": {
                "Labels": {
                    "com.docker.compose.project": "yulon-wow-tbc-deadbeef",
                    "com.docker.compose.project.working_dir": str(comma_unreg_dir),
                }
            },
            "NetworkSettings": {"Ports": {}},
        },
        {
            "Id": "cid-333333333333",
            "Name": "/vanilla-mangosd",
            "State": {"Status": "exited", "ExitCode": 0},
            "Config": {
                "Labels": {
                    "com.docker.compose.project": "yulon-wow-vanilla-cafe1234",
                    "com.docker.compose.project.working_dir": str(gone_dir),
                }
            },
            "NetworkSettings": {"Ports": {}},
        },
        {
            "Id": "cid-444444444444",
            "Name": "/postgres-dev",
            "State": {"Status": "running", "ExitCode": 0},
            "Config": {"Labels": {"com.docker.compose.project": "work-app"}},
            "NetworkSettings": {"Ports": {"5432/tcp": None}},
        },
    ]
    inspect_stdout = "\n".join(json.dumps(r) for r in inspected) + "\n"

    def fake_run(
        command: list[str],
        cwd: Path | None = None,
        *,
        timeout: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        del cwd, timeout, env
        if command[:2] == ["docker", "ps"]:
            ids = "\n".join(str(r["Id"])[:12] for r in inspected) + "\n"
            return subprocess.CompletedProcess(command, 0, ids, "")
        return subprocess.CompletedProcess(command, 0, inspect_stdout, "")

    entries = docker_instances.list_containers(known, run=fake_run)
    by_name = {e.name: e for e in entries}
    assert {k: v.category for k, v in by_name.items()} == {
        "ac-worldserver": "managed",
        "tbc-mangosd": "unregistered",
        "vanilla-mangosd": "orphaned",
        "postgres-dev": "foreign",
    }
    assert by_name["tbc-mangosd"].working_dir == comma_unreg_dir
    assert by_name["tbc-mangosd"].folder_exists is True
    assert by_name["vanilla-mangosd"].folder_exists is False


def test_stop_runtime_coordinates_managed_server_saves_and_uses_orbctl_docker_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`stop_runtime('orbstack')` drains managed servers first and calls `orbctl docker stop`."""
    monkeypatch.setattr(platform, "find_orbctl", lambda *_a, **_k: "/usr/local/bin/orbctl")
    events: list[str] = []

    def stop_servers() -> str | None:
        events.append("saved-and-stopped-servers")
        return None

    def fake_run(
        command: list[str],
        cwd: Path | None = None,
        *,
        timeout: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        del cwd, timeout, env
        events.append(" ".join(command))
        return subprocess.CompletedProcess(command, 0, "", "")

    msg = docker_instances.stop_runtime(
        "orbstack",
        busy_reason=lambda: None,
        stop_managed_servers=stop_servers,
        run=fake_run,
    )
    assert "stopped" in msg.lower()
    assert events == ["saved-and-stopped-servers", "/usr/local/bin/orbctl docker stop"]

    # Refuses before touching servers when a background job is running.
    with pytest.raises(docker_instances.RuntimeActionError, match="restore is writing"):
        docker_instances.stop_runtime(
            "orbstack",
            busy_reason=lambda: "A restore is writing into this server's databases.",
            stop_managed_servers=lambda: pytest.fail("must not stop servers when busy"),
            run=fake_run,
        )


def test_runtime_management_panel_switches_when_idle_and_blocks_when_busy(
    qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`RuntimeManagementPanel` switches preferences when idle, prepares stop on GUI thread."""
    from yulon.ui.widgets.job import run_inline

    shown_warnings: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "yulon.ui.runtime_view.show_warning",
        lambda _parent, title, text: shown_warnings.append((title, text)),
    )
    monkeypatch.setattr(
        docker_instances,
        "inspect_snapshot",
        lambda **_kw: docker_instances.InstanceSnapshot(
            preference=engine.configured_preference(),
            resolved_engine=engine.resolve(),
            generation=engine.generation(),
            runtimes=(
                docker_instances.RuntimeInstance(
                    id="orbstack",
                    label="OrbStack",
                    status="running",
                    active=True,
                    installed=True,
                    engine_version="28.1.0",
                    compose_version="5.5.1",
                    can_stop=True,
                    can_restart=True,
                ),
            ),
            wsl_distros=(),
            containers=(),
            cache_bytes=2 * 1024**3,
        ),
    )

    busy = {"reason": ""}
    prepared_events: list[str] = []

    def drain_worker() -> str | None:
        prepared_events.append("drained-on-worker")
        return None

    def prepare_stop() -> Callable[[], str | None]:
        prepared_events.append("prepared-on-gui-thread")
        return drain_worker

    panel = RuntimeManagementPanel(
        run_job=run_inline,
        busy_reason=lambda: busy["reason"] or None,
        prepare_engine_stop=prepare_stop,
        here=lambda: "macos",
    )
    switched: list[str] = []
    panel.runtime_switched.connect(switched.append)
    try:
        orb_idx = panel.runtime_combo.findData("orbstack")
        assert orb_idx >= 0
        panel.runtime_combo.setCurrentIndex(orb_idx)
        assert switched == ["orbstack"]
        assert "28.1.0" in panel.runtimes_summary.text()

        # Stop click confirms, calls `prepare_engine_stop` on GUI thread, then runs worker.
        monkeypatch.setattr(panel, "_confirm", lambda _t, _b: True)
        monkeypatch.setattr(
            docker_instances,
            "stop_runtime",
            lambda _id, *, stop_managed_servers=None, **_kw: (
                (stop_managed_servers() if stop_managed_servers else None) or "OrbStack stopped."
            ),
        )
        panel._stop_clicked()
        assert prepared_events == ["prepared-on-gui-thread", "drained-on-worker"]

        # Now mark busy and try switching to docker-desktop: must refuse and revert combo.
        busy["reason"] = "An install is compiling right now."
        desk_idx = panel.runtime_combo.findData("docker-desktop")
        panel.runtime_combo.setCurrentIndex(desk_idx)
        assert shown_warnings and "compiling" in shown_warnings[-1][1]
        assert panel.runtime_combo.currentData() == "orbstack"
        assert switched == ["orbstack"]
    finally:
        panel.shutdown()

    settings = SettingsView("arthas")
    try:
        assert settings.busy_reason() is None
    finally:
        settings.shutdown()
