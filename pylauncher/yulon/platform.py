"""OS detection + per-OS config dir + silent Docker/WSL2 provisioning stubs.

Platform-specific "ensure a Linux container environment exists" logic lives
here while keeping the rest of the app 100% shared. See pyplan/README.md §3
(the kernel constraint) and §11 (config dir locations).
"""

from __future__ import annotations

import base64
import errno
import functools
import hashlib
import importlib
import json
import os
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path, PureWindowsPath
from typing import Any, Literal, NamedTuple, Protocol, TypeVar

from yulon import runner
from yulon.log import get_logger

logger = get_logger(__name__)

# The app/data directory name, lowercase everywhere (style-guide §6a; matches
# the `yulon` package, `yulon.log`, and the PyInstaller binary name).
APP_DIR_NAME = "yulon"

# A normalized platform id.
PlatformId = Literal["linux", "windows", "macos"]


def detect() -> PlatformId:
    """Return a normalized platform identifier.

    Collapses `sys.platform` down to one of `linux` / `windows` / `macos`, the
    only granularity the rest of the app cares about (README §3's three
    provisioning paths).

    `win32` and `cygwin` both map to `windows` (Cygwin Python still runs on a
    real Windows machine and needs the Windows config-dir/provisioning path,
    not the Linux one). Anything else that isn't `darwin` — real Linux
    (including WSL, where `sys.platform` is also `"linux"`), and any BSD/other
    POSIX variant not explicitly supported yet — is treated as `linux` as a
    best-effort default, and logged so an unrecognized platform doesn't fail
    silently.
    """
    current = sys.platform
    if current in ("win32", "cygwin"):
        return "windows"
    if current == "darwin":
        return "macos"
    if current not in ("linux", "linux2"):
        logger.warning(f"Unrecognized sys.platform={current!r}; treating as linux")
    return "linux"


def config_dir() -> Path:
    """Return the per-OS directory for app state (README §11).

    This is app state (remembered server paths, cached manifests, the log file),
    **not** server data — server files stay wherever the user chose at install
    time. Uses the platform's conventional per-user data directory, each with a
    documented fallback if the expected environment variable is unset:

    - Linux:   `~/.local/share/yulon/` — honors `XDG_DATA_HOME` if set
      (non-empty), else falls back to `~/.local/share`.
    - Windows: `%APPDATA%\\yulon\\` — honors `APPDATA` if set, else falls back
      to `~/AppData/Roaming` (the common default; not guaranteed correct for
      every profile/folder-redirection configuration, but `APPDATA` is set in
      essentially every real Windows user session).
    - macOS:   `~/Library/Application Support/yulon/` — no environment
      override; this is the fixed Apple convention for a non-sandboxed app.
    """
    platform = detect()
    logger.debug(f"config_dir() resolving for platform={platform!r}")

    if platform == "windows":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return base / APP_DIR_NAME

    if platform == "macos":
        return Path.home() / "Library" / "Application Support" / APP_DIR_NAME

    xdg_data_home = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data_home) if xdg_data_home else Path.home() / ".local" / "share"
    return base / APP_DIR_NAME


# ---------------------------------------------------------------- networking
# README §13 / roadmap 3.4: the per-OS firewall commands, LAN/public IP
# detection and the WSL2 port proxy live HERE, once, as shared behavior; the
# port numbers come from catalog.json (data), never from this module.

FirewallBackend = Literal["ufw", "firewalld", "netsh", "alf", "none"]
"""Which firewall tool a host uses. `alf` is macOS's Application Firewall.

A closed Literal on purpose: adding a member makes mypy point at every site
that does not handle it, which is how a Mac stopped silently falling into
`none` and being told about ufw and firewalld.
"""

_PUBLIC_IP_SERVICES: tuple[str, ...] = ("https://icanhazip.com", "https://api.ipify.org")
_CGNAT = IPv4Network("100.64.0.0/10")
_PRIVATE = (
    IPv4Network("10.0.0.0/8"),
    IPv4Network("172.16.0.0/12"),
    IPv4Network("192.168.0.0/16"),
)


def folder_is_gone(path: Path) -> bool:
    """True only on CONFIRMED absence — never "cannot tell" (T34 round 2).

    `Path.is_dir()` conflates three different facts as one False: an existing
    plain file, a broken symlink, and `os.stat()` raising anything at all — a
    permission refusal, a stalled UNC path. Only `FileNotFoundError` is a
    confirmed absence here; a broken symlink counts too, since it points
    nowhere. Every other `OSError` answers False, so a caller that cannot tell
    is left to behave as it did before this existed.
    """
    try:
        os.stat(path)
    except FileNotFoundError:
        pass
    except OSError:
        return False
    else:
        return False
    # The leaf is absent. That is NOT yet an answer: `os.stat()` raises the same
    # FileNotFoundError for `E:\Games\Yulon Wotlk` when the folder was deleted
    # and when the whole of `E:` is unplugged, asleep, or a disconnected share.
    # Telling those apart needs the PARENT: if the folder's container is there,
    # the folder really is gone; if it is not, the volume is what is missing and
    # this function must say "cannot tell" (review, 2026-09-13).
    #
    # It mattered the moment T54 revealed the Forget control while Docker is
    # unreachable -- an offline drive takes Docker with it often enough -- and
    # the button drops the only record of what may be a LIVE install.
    parent = path.parent
    if parent == path:
        return True  # the anchor itself; nothing above it to corroborate with
    try:
        os.stat(parent)
    except OSError:
        return False
    return True


def in_wsl() -> bool:
    """True when running inside WSL (Linux kernel built by Microsoft)."""
    try:
        with open("/proc/version", encoding="utf-8") as fh:
            return "microsoft" in fh.read().lower()
    except OSError:
        return False


OSTREE_BOOTED_PATH = "/run/ostree-booted"
"""Exists on a system booted from an ostree image (Bazzite, Silverblue, Kinoite).

A test points it elsewhere."""


def is_image_based() -> bool:
    """True on an image-based Fedora system (rpm-ostree), where dnf cannot install Docker."""
    return Path(OSTREE_BOOTED_PATH).exists()


def is_steamos() -> bool:
    """True on SteamOS (whose root filesystem is read-only until unlocked)."""
    try:
        with open("/etc/os-release", encoding="utf-8") as fh:
            return any(line.strip() == "ID=steamos" for line in fh)
    except OSError:
        return False


def detect_firewall(which: Callable[[str], str | None] | None = None) -> FirewallBackend:
    """Which firewall tool this host uses: netsh (Windows), alf (macOS), ufw, firewalld, or none.

    `alf` is in that list because leaving it out of this sentence is the same
    mistake as leaving it out of the code: answering "none" for a Mac is what
    told a Mac user about ufw. A one-line summary that enumerates the answers
    has to enumerate all of them.
    """
    if detect() == "windows":
        return "netsh"
    if detect() == "macos":
        # It ships with macOS, so the question is never "is a tool present"
        # but "what is it set to" — which is `detect_alf_state()`'s job,
        # not this one's. Answering "none" here is what told a Mac user about
        # ufw.
        return "alf"
    find = which if which is not None else _which
    if find("ufw"):
        return "ufw"
    if find("firewall-cmd"):
        return "firewalld"
    return "none"


# ------------------------------------------------------- the macOS firewall
# macOS's firewall is a different KIND of thing, and the difference decides the
# whole design: the Application Firewall is per-APPLICATION, not per-port. Its
# configuration profile schema has no port or protocol key at all, so "open TCP
# 3724" cannot be expressed. The layer that could express it is `pf`, which
# Apple documents as not-API (TN3165) and which no third-party app should be
# editing. And every mutation of either needs root, which the macOS install
# path deliberately does not have.
#
# Then the part that settles it: the binary the firewall evaluates for a
# published container port is **Docker Desktop's**, not ours. The server
# listens inside Docker's Linux VM; what accepts a LAN player's connection on
# the host is `com.docker.backend`. Allow-listing Yu'lon would be theatre.
#
# So `firewall_commands("alf", ...)` returning `[]` is the correct answer, not
# a gap, and what macOS needs instead is an honest read of the state. Every
# claim in this section is inherited from documentation rather than measured —
# nobody on this project has a Mac — and `pyplan/checklist.md` carries the list
# of checks that settle each one.

_SOCKETFILTERFW = Path("/usr/libexec/ApplicationFirewall/socketfilterfw")
"""The Application Firewall's CLI. A fixed system path, never on PATH."""

_DOCKER_BACKEND = Path("/Applications/Docker.app/Contents/MacOS/com.docker.backend")
"""The binary that actually receives a player's connection on a Mac.

Docker Desktop's host-side listener: the container publishes into the VM, and
this process holds the socket on the host. Which is why the firewall question
for a Mac is "is Docker allowed", never "is Yu'lon allowed". The path is a
claim to check — see the macOS checks in `pyplan/checklist.md`.
"""

AlfAppStatus = Literal["allowed", "blocked", "unlisted"]


@dataclass(frozen=True)
class AlfState:
    """What the macOS Application Firewall reports. `None` always means "unreadable".

    Three independent reads, so one failing does not poison the others, and
    `None` is never rounded to either neighbour — the same tri-state rule
    `preflight.py` holds itself to. Apple exposes no supported API for
    observing this state; the `socketfilterfw` getters are the only channel,
    and each can fail on its own.
    """

    enabled: bool | None = None
    block_all: bool | None = None
    docker_backend: AlfAppStatus | None = None
    runtime_label: str = "Docker Desktop (com.docker.backend)"
    short_label: str = "Docker Desktop"

    def describe(self) -> str:
        """One status line for the Networking tab. Lives here: it is a platform fact.

        Not in `ui/` (no business logic in a view) and not in `networking.py`
        (which names no OS-specific tooling). Every unread field says so out
        loud rather than reading as a pass.
        """
        if self.enabled is None:
            return (
                "macOS firewall: unchecked — could not read the firewall state. "
                "Unchecked is not a pass."
            )
        if not self.enabled:
            return "macOS firewall: off — nothing is being blocked, no rule is needed."
        if self.block_all:
            return (
                "macOS firewall: on and set to block ALL incoming connections — the per-app "
                "allow list is ignored."
            )
        unread = "" if self.block_all is not None else ' (could not read the "block all" setting)'
        if self.docker_backend == "allowed":
            return (
                f"macOS firewall: on — {self.runtime_label} is allowed to receive "
                "incoming connections." + unread
            )
        if self.docker_backend == "blocked":
            return (
                f"macOS firewall: on — {self.runtime_label} is BLOCKED from "
                "receiving incoming connections." + unread
            )
        if self.docker_backend == "unlisted":
            return (
                f"macOS firewall: on — {self.short_label} is not in the allow list yet; macOS will "
                "decide the first time the server listens." + unread
            )
        return (
            f"macOS firewall: on — could not read whether {self.short_label} is allowed "
            "(unchecked — not a pass)." + unread
        )


def _alf_read(do: RunCmd, *args: str) -> str | None:
    """One `socketfilterfw` getter's stdout, lowercased, or None if it could not be read.

    The getters need no privilege and never prompt, which is what makes probing
    safe on a path that has no sudo. Anything unexpected — a non-zero exit, an
    `OSError`, a binary that is not there — is `None` rather than a guess.
    """
    try:
        proc = do([str(_SOCKETFILTERFW), *args])
    except OSError as exc:
        logger.info(f"could not run socketfilterfw {' '.join(args)}: {exc}")
        return None
    if proc.returncode != 0:
        logger.info(f"socketfilterfw {' '.join(args)} exited {proc.returncode}")
        return None
    return proc.stdout.strip().lower()


def _alf_flag(said: str | None, *, yes: tuple[str, ...], no: tuple[str, ...]) -> bool | None:
    """Three answers from one getter: True, False, or "that is not a reading".

    The negative patterns are tested FIRST, because macOS's wordings nest —
    "disabled" is a substring of nothing here, but "blocked" is a substring of
    "not blocked" one function down, and the same class of trap is one wording
    change away in either of these. Anything matching neither is `None`.
    """
    if said is None:
        return None
    if any(pattern in said for pattern in no):
        return False
    if any(pattern in said for pattern in yes):
        return True
    logger.info(f"socketfilterfw said something unrecognised: {said!r}")
    return None


def detect_alf_state(run: RunCmd | None = None, docker_backend: Path | None = None) -> AlfState:
    """Read the macOS firewall, unprivileged and without prompting for anything.

    Read-only on purpose. Every setter needs root; this path has no sudo, and a
    GUI-launched process has no cached sudo timestamp, so `sudo -n` would fail
    every single time and a password prompt is forbidden here. Where a root
    action genuinely helps, `alf_unblock_commands()` produces the command for
    the user to run.

    Off macOS — and on a Mac with no `socketfilterfw` — this answers all-`None`
    without spawning anything, which is also what makes it safe to call from
    the test box.
    """
    # Bounded, like every other probe in this module. `runner.run()`'s own
    # docstring says the callers that need a timeout are the ones running on a
    # GUI thread, and this is a public function anyone can call synchronously —
    # today's only caller happens to be on a worker thread, which is the
    # caller's property, not this function's (review, 2026-08-24).
    do: RunCmd = run if run is not None else (lambda argv: runner.run(argv, timeout=5.0))
    from yulon import engine as engine_seam

    using_orbstack = docker_backend is None and engine_seam.is_orbstack()
    if docker_backend is not None:
        app = docker_backend
    elif using_orbstack:
        app = find_orbstack() or Path("/Applications/OrbStack.app")
    else:
        app = _DOCKER_BACKEND
    runtime_label = (
        "OrbStack (OrbStack.app)" if using_orbstack else "Docker Desktop (com.docker.backend)"
    )
    short_label = "OrbStack" if using_orbstack else "Docker Desktop"
    if not _SOCKETFILTERFW.is_file():
        return AlfState(runtime_label=runtime_label, short_label=short_label)

    # Each field is matched three ways, not two. "The command succeeded" is not
    # the same as "the output was recognised", and collapsing them is how a
    # firewall that is ON reads as OFF: `enabled` used to be
    # `"state = 1" in said or "state = 2" in said`, so ANY unrecognised wording
    # — a future macOS phrasing, an unanticipated locale — answered False, and
    # `describe()` then said "off, nothing is being blocked, no rule is needed"
    # about a machine that may be blocking every player. That is the worst
    # outcome this design has, and it contradicted `AlfState`'s own docstring
    # two lines above it (review of this commit, 2026-08-24).
    enabled = _alf_flag(
        _alf_read(do, "--getglobalstate"), yes=("state = 1", "state = 2"), no=("state = 0",)
    )
    blocked_all = _alf_flag(
        _alf_read(do, "--getblockall"),
        yes=("enabled", "block all non-essential"),
        no=("disabled",),
    )

    status: AlfAppStatus | None = None
    app_said = _alf_read(do, "--getappblocked", str(app))
    if app_said is not None:
        # Order matters: "not blocked" contains "blocked", so the negative
        # readings are tested first or every allowed app reads as blocked.
        if "not part of the firewall" in app_said:
            status = "unlisted"
        elif "not blocked" in app_said or "permitted" in app_said:
            status = "allowed"
        elif "blocked" in app_said:
            status = "blocked"
    return AlfState(
        enabled=enabled,
        block_all=blocked_all,
        docker_backend=status,
        runtime_label=runtime_label,
        short_label=short_label,
    )


def alf_unblock_commands(app: Path | None = None) -> list[list[str]]:
    """The root-only argv that lets `app` through the macOS firewall — to SHOW, not to run.

    `networking.apply()` never executes this. Mutating the Application Firewall
    needs a password this path will not ask for, and `socketfilterfw`'s writes
    have their own history of being ignored under management policy — so even a
    zero exit could not honestly be reported as done. The user runs it.
    """
    if app is None:
        from yulon import engine as engine_seam

        target_app = (
            (find_orbstack() or Path("/Applications/OrbStack.app"))
            if engine_seam.is_orbstack()
            else _DOCKER_BACKEND
        )
    else:
        target_app = app
    return [[str(_SOCKETFILTERFW), "--unblockapp", str(target_app)]]


@dataclass(frozen=True)
class ElevationPolicy:
    """How `networking.apply()` elevates one backend's commands, and what to say if it cannot."""

    prefix: tuple[str, ...] = ()
    retry_hint: str = ""


def elevation_policy(backend: FirewallBackend) -> ElevationPolicy:
    """Per-backend elevation, so a new backend cannot inherit the wrong advice.

    This replaced a two-branch `linux` boolean whose else-branch told everyone
    who was not on ufw/firewalld to "run it in an Administrator PowerShell" —
    which a Mac user would have been told the moment `alf` existed. `alf` and
    `none` emit no commands at all, so an empty hint is the honest one.
    """
    if backend in ("ufw", "firewalld"):
        return ElevationPolicy(("sudo", "-n"), " with sudo")
    if backend in ("netsh", "none"):
        # `none` belongs HERE, not with `alf`. It emits no firewall commands,
        # but it is the backend a WSL2 distro with no ufw/firewall-cmd gets —
        # and the loopback path still queues `netsh` portproxy commands for it.
        # Grouping it with `alf` dropped the privilege hint from exactly those,
        # which the old `linux`-boolean got right by accident (review of this
        # commit, 2026-08-24).
        return ElevationPolicy((), " in an Administrator PowerShell")
    return ElevationPolicy()


def _which(name: str, path: str | None = None) -> str | None:
    """`shutil.which`, as one seam.

    `path` searches a search-path this process is not running with, which is the
    whole of `docker_programs()`'s Windows case. `None` means "the PATH we
    started with", exactly as `shutil.which` already defines it, so every
    existing caller keeps its shape and its `Callable[[str], str | None]` type.
    """
    return shutil.which(name, path=path)


def firewall_commands(
    backend: FirewallBackend, ports: Iterable[int], *, rule_prefix: str, steamos: bool = False
) -> list[list[str]]:
    """The exact commands that open `ports` (TCP, inbound) on `backend`, as argv lists.

    Mirrors the guide's per-OS blocks. Linux commands are returned WITHOUT
    `sudo`; the caller decides how to elevate (and what to show the user if it
    cannot). On SteamOS the read-only root is unlocked around installing ufw
    and relocked after, exactly like the guide.
    """
    ports = list(ports)
    if backend == "alf":
        # No port vocabulary exists in the macOS Application Firewall, the
        # binary it evaluates is Docker Desktop's rather than ours, and every
        # mutation needs a root this path will not ask for. `[]` is the
        # honest answer; `networking.plan()` reports the firewall's STATE
        # instead.
        return []
    if backend == "netsh":
        return [
            [
                "netsh",
                "advfirewall",
                "firewall",
                "add",
                "rule",
                f"name={rule_prefix} {port}",
                "protocol=TCP",
                "dir=in",
                f"localport={port}",
                "action=allow",
            ]
            for port in ports
        ]
    if backend == "ufw":
        cmds: list[list[str]] = []
        if steamos:
            cmds += [["steamos-readonly", "disable"], ["pacman", "-Sy", "--noconfirm", "ufw"]]
        cmds += [["ufw", "allow", f"{port}/tcp"] for port in ports]
        cmds += [["ufw", "--force", "enable"]]
        if steamos:
            cmds += [["systemctl", "enable", "ufw"], ["steamos-readonly", "enable"]]
        return cmds
    if backend == "firewalld":
        return (
            [["systemctl", "enable", "--now", "firewalld"]]
            + [["firewall-cmd", "--permanent", f"--add-port={port}/tcp"] for port in ports]
            + [["firewall-cmd", "--reload"]]
        )
    return []


_KEY_VALUE = re.compile(r"[A-Za-z]+=")


def command_text(argv: Iterable[str]) -> str:
    """`argv` as one line a player can paste, quoted the way the tool reading it wants (T644).

    `" ".join` printed `netsh ... name=Yulon 3724 ...`, which netsh reads as a `name` of
    "Yulon" and a stray `3724` ("A specified value is not valid"). A netsh argument with a
    space is shown as `key="value with space"`, which both cmd and PowerShell hand to netsh
    as one value. Every other command is unchanged.
    """
    parts = list(argv)
    if not parts or parts[0] not in ("netsh", "netsh.exe"):
        return " ".join(parts)
    shown = []
    for part in parts:
        if " " not in part:
            shown.append(part)
        elif _KEY_VALUE.match(part):
            key, _, value = part.partition("=")
            shown.append(f'{key}="{value}"')
        else:
            shown.append(f'"{part}"')
    return " ".join(shown)


def windows_is_admin() -> bool:
    """Whether this process is elevated on Windows; False anywhere else or when it cannot tell."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined,unused-ignore]
    except (AttributeError, OSError):
        return False


UAC_DECLINED = 1223
"""Windows' ERROR_CANCELLED: what the elevated batch exits with when the player says No to UAC."""

UAC_DECLINED_TEXT = (
    "You said No to the Windows administrator prompt, so the firewall rules were not added. "
    "Press Apply again and choose Yes."
)


def elevated_batch(
    backend: FirewallBackend, cmds: Iterable[Iterable[str]], *, is_admin: bool | None = None
) -> tuple[list[str], Path] | None:
    """One argv that runs every netsh command in `cmds` behind a single UAC prompt (T644).

    An unelevated `netsh advfirewall ...` answers "The requested operation requires elevation".
    The returned PowerShell starts ONE elevated PowerShell (`-Verb RunAs`, one prompt) that runs
    each `& netsh ...` in order and writes `[{"rc": n, "out": "..."}]` for them to the returned
    path, which `read_batch_results()` reads back so each command keeps its own verdict and
    netsh's own words. If the player says No, `Start-Process` throws; under
    `$ErrorActionPreference = 'Stop'` the `catch` exits `UAC_DECLINED` with the reason on
    stderr instead of falling through to `exit $null` (= 0, "done"). None when nothing needs
    wrapping: not the `netsh` backend, not Windows, already admin, or no commands.
    """
    commands = [list(c) for c in cmds]
    if backend != "netsh" or not commands or any(c[:1] != ["netsh"] for c in commands):
        return None
    if (windows_is_admin() if is_admin is None else is_admin) or detect() != "windows":
        return None
    return _elevated_script(commands, "yulon-netsh-")


ADMIN_BATCH_PROGRAMS: tuple[str, ...] = ("icacls", "certutil", "powershell.exe")
"""The programs `elevated_admin_batch()` will run behind its one prompt, and no others.

`icacls` grants a folder to the player; `certutil -addstore Root` trusts a WoW Forever
install's own name-constrained CA and `-delstore` takes it out again (`forever_trust.py`);
`powershell.exe` makes a missing client folder and edits the hosts file, both by
`-LiteralPath` (T888). A short list on purpose: an elevated batch is a place where a wrong
argv does the most harm.

`cmd` is deliberately NOT in it. It was, "for `cmd /c mkdir` and the hosts line", and a
bare entry means ANY `cmd /c …` runs elevated: a client folder named `C:\\a&b` became
`mkdir C:\\a & b`, with `b` run as Administrator. The one exact form Yu'lon itself still
writes is matched whole instead (`_cmd_form_allowed()`), and `powershell.exe`'s forms are
too: a folder is made from a single-quoted literal by .NET `CreateDirectory`, which
`cmd.exe` never sees.
"""

SHELL_METACHARACTERS = '&|<>^%!()"'
"""The characters `cmd.exe` reads as more than themselves: `&` splits commands, `>` writes files."""


def shell_metacharacter(text: str) -> str | None:
    """The first character of `text` that `cmd.exe` would reparse, or None.

    A path or a host name that holds one is not one argument to `cmd.exe`, whatever
    quoting was used above it: `cmd /c` joins its arguments back into a command line and
    parses that again. Nothing Yu'lon builds for an elevated prompt goes through `cmd`
    any more (T888), so this is read only by the tests that pin that.
    """
    for char in SHELL_METACHARACTERS:
        if char in text:
            return char
    return None


POWERSHELL_QUOTES = ("'", "\u2018", "\u2019", "\u201a", "\u201b")
"""Every character PowerShell's tokenizer reads as a single quote: ASCII and the four curly ones."""

_PS_LITERAL = (
    r"'(?:[^'\u2018\u2019\u201a\u201b]|''|\u2018\u2018|\u2019\u2019|\u201a\u201a|\u201b\u201b)*'"
)
"""`powershell_literal()`'s output: one single-quoted string, each inner quote doubled.

The four curly single quotes (U+2018, U+2019, U+201A, U+201B) count as quotes to
PowerShell, so a lone one inside the literal ends it and is refused here.
"""

_PS_NEW_FOLDER = re.compile(
    r"^\[System\.IO\.Directory\]::CreateDirectory\(" + _PS_LITERAL + r"\) \| Out-Null$"
)
r"""`single_client.grant_commands()`'s folder: one literal path, `''` spelling a quote."""

_PS_HOSTS_ADD = re.compile(
    r"^\$p=" + _PS_LITERAL + r"; \$l=@\(Get-Content -LiteralPath \$p -ErrorAction "
    r"SilentlyContinue\); Set-Content -LiteralPath \$p -Value \(\$l \+ " + _PS_LITERAL + r"\)$"
)
r"""`forever_trust.append_command()`: the tagged line added, one literal path each side."""

_PS_HOSTS_STRIP = re.compile(
    r"^\$p=" + _PS_LITERAL + r"; \$k=@\(Get-Content -LiteralPath \$p -ErrorAction "
    r"SilentlyContinue \| Where-Object \{ \$_ -notlike " + _PS_LITERAL + r" \}\); "
    r"Set-Content -LiteralPath \$p -Value \(\$k -join \[Environment\]::NewLine\)$"
)
r"""`forever_trust.strip_command()`: every tagged line gone, the file kept."""

_CMD_FLUSH_DNS: tuple[str, ...] = ("ipconfig", "/flushdns")
"""The one `cmd` form left: Windows' own resolver flush after a hosts edit."""


def _cmd_form_allowed(argv: Sequence[str]) -> bool:
    """Whether this `cmd` or `powershell.exe` argv is one of the exact forms Yu'lon writes.

    Matched in full rather than by program, so the elevated prompt cannot be handed a
    command line somebody else composed (`cmd /c whoami`, a path that closes the literal
    and appends a second command):

    * `cmd /c ipconfig /flushdns` — the resolver flush after a hosts edit;
    * `powershell.exe -NoProfile -Command [System.IO.Directory]::CreateDirectory('<one path>')
      | Out-Null` (Windows PowerShell 5.1's `New-Item` has no `-LiteralPath`) —
      `single_client.grant_commands()`, the folder a
      Program Files grant finds missing (T888);
    * `powershell.exe -NoProfile -Command` with `forever_trust.append_command()`'s or
      `strip_command()`'s text exactly: `-LiteralPath` only, one host name and one path
      (T888);

    A `powershell.exe` argv of any other shape, or a `cmd` argv that is not one of the
    forms above, is refused.
    """
    if argv[:1] == ["cmd"]:
        return len(argv) == 4 and argv[1:2] == ["/c"] and tuple(argv[2:]) == _CMD_FLUSH_DNS
    if argv[:1] != ["powershell.exe"]:
        return False
    if len(argv) != 4 or list(argv[1:3]) != ["-NoProfile", "-Command"]:
        return False
    return bool(
        _PS_NEW_FOLDER.match(argv[3])
        or _PS_HOSTS_ADD.match(argv[3])
        or _PS_HOSTS_STRIP.match(argv[3])
    )


def elevated_admin_batch(
    cmds: Iterable[Iterable[str]], *, is_admin: bool | None = None
) -> tuple[list[str], Path] | None:
    """`elevated_batch()` for commands other than netsh: one UAC prompt, every verdict read back.

    The same script and the same `read_batch_results()` contract, for the folder
    grant a client under Program Files needs (`single_client.grant_commands()`) and for
    WoW Forever's trust (`forever_trust.py`). None when nothing needs wrapping (not
    Windows, already admin, or no commands). Refused (`ValueError`) for a program
    outside `ADMIN_BATCH_PROGRAMS`, and for a `cmd` or `powershell.exe` argv that is not
    one of the exact forms `_cmd_form_allowed()` names.
    """
    commands = [list(c) for c in cmds]
    for cmd in commands:
        if cmd[:1] in (["cmd"], ["powershell.exe"]):
            if not _cmd_form_allowed(cmd):
                raise ValueError(
                    f"an elevated batch runs cmd and powershell.exe only in their exact "
                    f"forms, got {cmd}"
                )
        elif cmd[:1] not in ([p] for p in ADMIN_BATCH_PROGRAMS):
            raise ValueError(f"an elevated batch runs only {ADMIN_BATCH_PROGRAMS}, got {cmd[:1]}")
    if not commands:
        return None
    if (windows_is_admin() if is_admin is None else is_admin) or detect() != "windows":
        return None
    return _elevated_script(commands, "yulon-admin-")


def _elevated_script(commands: list[list[str]], prefix: str) -> tuple[list[str], Path]:
    """The PowerShell argv and results path of `elevated_batch()` and `elevated_admin_batch()`."""
    handle, name = tempfile.mkstemp(prefix=prefix, suffix=".json")
    os.close(handle)
    results = Path(name)
    lines = ["$ErrorActionPreference = 'Continue'", "$r = @()"]
    for cmd in commands:
        args = ",".join(_ps_quote(a) for a in cmd[1:])
        lines += [
            f"$o = (& {cmd[0]} @({args}) 2>&1 | Out-String).Trim()",
            "$r += [pscustomobject]@{ rc = $LASTEXITCODE; out = $o }",
        ]
    lines.append(
        f"[IO.File]::WriteAllText({_ps_quote(results)}, (ConvertTo-Json -InputObject @($r)), "
        "(New-Object Text.UTF8Encoding $false))"
    )
    encoded = base64.b64encode("\n".join(lines).encode("utf-16-le")).decode("ascii")
    outer = (
        "$ErrorActionPreference = 'Stop'; "
        "try { "
        "$p = Start-Process -FilePath 'powershell.exe' -Verb RunAs -Wait -PassThru "
        "-WindowStyle Hidden -ArgumentList '-NoProfile','-EncodedCommand',"
        f"{_ps_quote(encoded)}; exit $p.ExitCode "
        "} catch { [Console]::Error.WriteLine($_.Exception.Message); "
        f"exit {UAC_DECLINED} }}"
    )
    return ["powershell.exe", "-NoProfile", "-Command", outer], results


def read_batch_results(path: Path, count: int) -> list[tuple[int, str]] | None:
    """What `elevated_batch()` wrote: one `(returncode, output)` per command, or None.

    None when the file is missing, unreadable, not JSON, or holds a different number of
    results than commands: a batch that did not say how each command went is not "done".
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        found = [(int(item["rc"]), str(item["out"])) for item in data]
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return found if len(found) == count else None


def portproxy_commands(listen_address: str, ports: Iterable[int]) -> list[list[str]]:
    """WSL2 `netsh interface portproxy` rules forwarding `listen_address:port` → 127.0.0.1:port."""
    return [
        [
            "netsh",
            "interface",
            "portproxy",
            "add",
            "v4tov4",
            f"listenaddress={listen_address}",
            f"listenport={port}",
            "connectaddress=127.0.0.1",
            f"connectport={port}",
        ]
        for port in ports
    ]


_DEFAULT_ROUTE_WINDOWS_QUERY = (
    "Get-NetIPConfiguration | Where-Object { $_.IPv4DefaultGateway -ne $null } | "
    "ForEach-Object { $_.InterfaceAlias + '|' + $_.IPv4Address.IPAddress }"
)
"""The (interface|address) pairs of every adapter Windows gives a default gateway (T800).

One PowerShell read, and a read only. A full-tunnel VPN (WireGuard's, Tailscale's)
holds a default gateway too, so the pairs are filtered for VPN/virtual names before
any of them is preferred; see `_detect_excluded()`."""


def _parse_ip_route_default(text: str) -> tuple[str, ...]:
    """The `dev` interface of every default route line of `ip -4 route show default`."""
    names: list[str] = []
    for line in text.splitlines():
        parts = line.split()
        for i, part in enumerate(parts[:-1]):
            if part == "dev":
                names.append(parts[i + 1])
                break
    return tuple(names)


def _parse_route_get_default(text: str) -> str | None:
    """macOS `route -n get default`'s `interface:` value, or None."""
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() == "interface":
            return value.strip() or None
    return None


def _route_pairs(do: RunCmd, where: PlatformId) -> tuple[tuple[str, str], ...]:
    """(interface, address) for the adapter(s) holding the default route (T800).

    An empty answer means the OS would not say (the command could not run, or there is no
    default route) — never that the routes were read and hold nothing.
    """
    if where == "windows":
        pairs = _listing(
            do,
            ["powershell.exe", "-NoProfile", "-Command", _DEFAULT_ROUTE_WINDOWS_QUERY],
            _parse_powershell_addresses,
        )
        return pairs or ()
    if where == "macos":
        name = _route_get_default_macos(do)
        if not name:
            return ()
        pairs = _listing(do, ["ifconfig"], _parse_ifconfig)
        return () if pairs is None else tuple(p for p in pairs if p[0] == name)
    devs = _listing(do, ["ip", "-4", "route", "show", "default"], _parse_ip_route_default)
    if not devs:
        return ()
    pairs = _listing(do, ["ip", "-4", "-o", "addr", "show"], _parse_ip_addr)
    if pairs is None:
        return ()
    return tuple((interface, address) for interface, address in pairs if interface in devs)


def _route_get_default_macos(do: RunCmd) -> str | None:
    """The interface macOS's routing table sends the default route to, or None."""
    try:
        proc = do(["route", "-n", "get", "default"])
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return _parse_route_get_default(proc.stdout)


def _socket_lan_ip() -> str | None:
    """The address a connected UDP socket to a public address answers (no packet is sent).

    The routing table's own choice, with no adapter name attached — so a VPN that is the
    default route cannot be told apart from the wired one. `detect_lan_ip()` keeps this as
    its last answer, exactly as it answered before T800; a test stands in for it.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("1.1.1.1", 53))
            ip = str(sock.getsockname()[0])
    except OSError as exc:
        logger.debug(f"detect_lan_ip() failed: {exc}")
        return None
    return None if ip.startswith("127.") else ip


def _real_route_candidates(do: RunCmd, where: PlatformId) -> tuple[tuple[str, str], ...]:
    """The default-route pairs that a LAN player could dial (`_plain_lan_address`)."""
    return tuple(
        (interface, address)
        for interface, address in _route_pairs(do, where)
        if _plain_lan_address(interface, address)
    )


def _one_address(pairs: Iterable[tuple[str, str]]) -> str | None:
    """The one address the pairs share, or None when they hold none, two or more."""
    addresses = {address for _, address in pairs}
    return addresses.pop() if len(addresses) == 1 else None


def detect_lan_ip(
    run: RunCmd | None = None, *, system: PlatformId | None = None, wsl: bool | None = None
) -> str | None:
    """The host's LAN IPv4 — the address other players on the same network use (T800).

    Three answers, best first. The adapter that holds the default route, when it is not a
    VPN's or a virtual one (a full-tunnel VPN holds the default route too, and a connected
    UDP socket cannot tell its address from the wired one — that is how a Tailscale or
    WireGuard 10.x/100.x address was advertised to a LAN that could not reach it). Then the
    one address left once every VPN/virtual, loopback and link-local one is set aside, when
    it is exactly one. Then the routing table's own choice, as always: a connected UDP
    socket to a public address, no packet sent.

    Inside WSL that socket answers with the 172.x guest address, which the guide says never
    to use, so WSL asks the Windows side instead. The `system`/`wsl` keywords pin what
    `detect()`/`in_wsl()` would answer, so a test reads no host of its own.
    """
    where = detect() if system is None else system
    if in_wsl() if wsl is None else wsl:
        return _windows_lan_ip_from_wsl(run)
    do: RunCmd = run if run is not None else (lambda argv: runner.run(argv, timeout=8.0))
    found = _one_address(_real_route_candidates(do, where))
    if found is not None:
        return found
    listing = local_ipv4_listing(do, system=where, wsl=False)
    found = _one_address(
        tuple(
            (a.interface, a.address)
            for a in listing.addresses
            if not a.vpn and not _detect_excluded(a.interface)
        )
    )
    if found is not None:
        return found
    return _socket_lan_ip()


def _windows_lan_ip_from_wsl(run: RunCmd | None = None) -> str | None:
    """Ask Windows (via powershell.exe) for the IPv4 of the adapter with a default gateway.

    Every default-gateway adapter's (interface|address) is read in one go, and a VPN's or a
    virtual one is passed over when that leaves exactly one real address (T800). When it
    does not — no real one, or two real ones — the FIRST default-gateway adapter's address
    wins, which is what this asked before T800; under WSL the UDP socket is no fallback
    (it answers the VM's 172.x guest address, which the guide says never to use).
    """
    do: RunCmd = run if run is not None else (lambda argv: runner.run(argv, timeout=8.0))
    pairs = _listing(
        do,
        ["powershell.exe", "-NoProfile", "-Command", _DEFAULT_ROUTE_WINDOWS_QUERY],
        _parse_powershell_addresses,
    )
    if not pairs:
        return None
    found = _one_address(
        (interface, address)
        for interface, address in pairs
        if _plain_lan_address(interface, address)
    )
    return found if found is not None else pairs[0][1]


ADDRESS_LISTING_QUERY = (
    "Get-NetIPAddress -AddressFamily IPv4 | ForEach-Object "
    "{ $_.InterfaceAlias + '|' + $_.IPAddress }"
)
"""Every IPv4 address Windows holds, one `interface|address` line each. A read, and a read only."""


LocalSide = Literal["here", "windows", "wsl"]
"""Which side an address is on (T674).

`here` is every machine that is not WSL, the computer itself. Under WSL, `windows` is the Windows
host, whose adapters a server running in WSL is reached on through the Windows forwarder, and
`wsl` is a VPN interface inside the VM (a Tailscale or WireGuard installed in the distro, the VM's
own tailnet node). The VM's NAT eth0 is never listed (lead ruling, round 3).
"""


@dataclass(frozen=True)
class LocalAddress:
    """An IPv4 address this computer holds, and the interface that holds it (T674).

    `vpn` is a label for the person choosing, not a rule. It is True for a Tailscale address
    (100.64.0.0/10, the block every tailnet draws from) and for an interface a VPN names
    (WireGuard, OpenVPN, ZeroTier, Tailscale's own). Nothing refuses a VPN address. `side` says
    which side of a WSL machine the address is on; see `LocalSide`.
    """

    interface: str
    address: str
    vpn: bool
    side: LocalSide = "here"


_VPN_NAME_PARTS = ("tailscale", "wireguard", "zerotier", "openvpn", "nordlynx", "vpn")
_VPN_NAME_PREFIXES = ("wg", "tun", "tap", "zt", "utun", "ipsec", "ppp")
_CONTAINER_BRIDGE_PREFIXES = ("docker", "br-", "veth")
"""Docker's interfaces and bridges. Their addresses are no use to a friend, so no listing offers
them."""


def _vpn_like(interface: str, address: IPv4Address) -> bool:
    name = interface.casefold()
    return (
        address in _CGNAT
        or any(part in name for part in _VPN_NAME_PARTS)
        or name.startswith(_VPN_NAME_PREFIXES)
    )


_LAN_EXCLUDED_NAME_PARTS = _VPN_NAME_PARTS + (
    "wintun",
    "hyper-v",
    "hyperv",
    "vmware",
    "vmnet",
    "virtualbox",
    "wsl",
)
_LAN_EXCLUDED_NAME_PREFIXES = _VPN_NAME_PREFIXES + _CONTAINER_BRIDGE_PREFIXES
"""Names LAN detection may not prefer (T800): the VPN adapters' names, plus the
virtual ones — Wintun, Hyper-V, VMware (and its VMnet adapters), VirtualBox,
Docker's bridges, WSL's switch. Deliberately NOT the tag `_vpn_like()` puts on
the player's choice list, which keeps a Hyper-V EXTERNAL switch
(`vEthernet (External)`) as the real LAN it measured to be (T674 round 3): an
exclusion that broad would only push those machines to the same UDP-socket
answer they get today, so it would fix nothing and relabel a working choice."""


def _detect_excluded(interface: str) -> bool:
    """Whether `interface`'s name is a VPN's or a virtual adapter's, so no LAN player reaches it."""
    name = interface.casefold()
    return name.startswith(_LAN_EXCLUDED_NAME_PREFIXES) or any(
        part in name for part in _LAN_EXCLUDED_NAME_PARTS
    )


def _plain_lan_address(interface: str, address: str) -> bool:
    """Whether (interface, address) is a candidate a LAN player could dial: real IPv4, no
    loopback, no link-local (169.254/16, T800), no VPN or virtual adapter."""
    try:
        ip = IPv4Address(address)
    except ValueError:
        return False
    if ip.is_loopback or ip.is_link_local or ip.is_unspecified:
        return False
    return not _detect_excluded(interface)


def _parse_ip_addr(text: str) -> tuple[tuple[str, str], ...]:
    """(interface, address) for each IPv4 line of `ip -4 -o addr show`, bridges left out."""
    pairs: list[tuple[str, str]] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[2] != "inet":
            continue
        name = parts[1].split("@", 1)[0]
        if name.startswith(_CONTAINER_BRIDGE_PREFIXES):
            continue
        pairs.append((name, parts[3].split("/", 1)[0]))
    return tuple(pairs)


_VM_VPN_PREFIXES = ("tailscale", "wg")


def _parse_vm_vpn_addresses(text: str) -> tuple[tuple[str, str], ...]:
    """The VPN-like pairs of the WSL VM's `ip` listing: a `tailscale*` or `wg*` interface, or an
    address in 100.64.0.0/10 (lead ruling, T674 round 3). Anything else in the VM, its NAT eth0
    first of all, is not an address a friend reaches."""
    pairs: list[tuple[str, str]] = []
    for name, text_address in _parse_ip_addr(text):
        try:
            on_tailnet = IPv4Address(text_address) in _CGNAT
        except ValueError:
            continue
        if name.startswith(_VM_VPN_PREFIXES) or on_tailnet:
            pairs.append((name, text_address))
    return tuple(pairs)


def _parse_ifconfig(text: str) -> tuple[tuple[str, str], ...]:
    """(interface, address) for each `inet` line under an interface header of `ifconfig`."""
    pairs: list[tuple[str, str]] = []
    name = ""
    for line in text.splitlines():
        if line and not line[0].isspace():
            name = line.split(":", 1)[0]
            continue
        parts = line.split()
        if name and len(parts) >= 2 and parts[0] == "inet":
            pairs.append((name, parts[1]))
    return tuple(pairs)


_HOST_ONLY_ADAPTER_PREFIXES = (
    "vEthernet (WSL",
    "vEthernet (Default Switch)",
    "VMware Network Adapter",
    "VirtualBox Host-Only Network",
)
"""Windows adapters that only reach this computer's own VMs (WSL's, Hyper-V's Default Switch,
VMware's and VirtualBox's host-only and NAT ones), so no friend reaches their addresses (T674
round 3). A Hyper-V external switch (`vEthernet (<name>)`) is the real LAN and stays."""


def _parse_powershell_addresses(text: str) -> tuple[tuple[str, str], ...]:
    """(interface, address) for each `interface|address` line of `ADDRESS_LISTING_QUERY`,
    host-only adapters left out."""
    pairs: list[tuple[str, str]] = []
    for line in text.splitlines():
        name, sep, address = line.rpartition("|")
        if name.strip().startswith(_HOST_ONLY_ADAPTER_PREFIXES):
            continue
        if sep and name.strip() and address.strip():
            pairs.append((name.strip(), address.strip()))
    return tuple(pairs)


_PairParser = Callable[[str], tuple[tuple[str, str], ...]]
_T = TypeVar("_T")


def _listing(do: RunCmd, argv: list[str], parse: Callable[[str], _T]) -> _T | None:
    """What one listing command says, or None if it cannot be run or exits non-zero.

    None and () are different answers (T674 round 3): an empty listing was read and holds
    nothing, while an unreadable one says nothing about what this computer holds.
    """
    try:
        proc = do(argv)
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return parse(proc.stdout)


class LocalListing(NamedTuple):
    """What `local_ipv4_listing()` read (T674 round 3).

    `addresses` is the offer list. `listing_unreadable` is True when the PowerShell listing could
    not be run or exited non-zero (interop off, a timeout, a failure): natively that is the whole
    listing, under WSL the Windows side. An address missing from an unreadable listing may still be
    this computer's, and nobody has asked the Windows side.
    """

    addresses: tuple[LocalAddress, ...]
    listing_unreadable: bool = False


def local_ipv4_addresses(
    run: RunCmd | None = None,
    *,
    system: PlatformId | None = None,
    wsl: bool | None = None,
) -> tuple[LocalAddress, ...]:
    """Every usable IPv4 address this computer holds, with the interface that holds it (T674).

    Not what `detect_lan_ip()` answers. That is the address of the adapter holding the default
    route — a full-tunnel VPN holds that route too (T800), which is why `detect_lan_ip()` now
    reads the adapters' names — so the address a friend on that network has to type exists only
    in this listing. Under WSL it is the Windows adapters, which a server in
    WSL is reached on through the Windows forwarder, plus the VM's VPN interfaces (`LocalSide`);
    the VM's NAT eth0 is left out. The choice list and `networking.holds_here()` both read this
    listing under WSL, so the guard accepts what is offered, and refuses the VM's eth0. Loopback and
    link-local (169.254/16) addresses are dropped, and Docker's bridges are left out. One entry per
    address: the Windows side's when the same address is on both sides (mirrored WSL). A listing
    that cannot be read answers nothing, and nothing is guessed in its place; `local_ipv4_listing()`
    says whether the PowerShell listing could be read at all.
    """
    return local_ipv4_listing(run, system=system, wsl=wsl).addresses


def local_ipv4_listing(
    run: RunCmd | None = None,
    *,
    system: PlatformId | None = None,
    wsl: bool | None = None,
) -> LocalListing:
    """The listing `local_ipv4_addresses()` answers, and whether its Windows side was readable."""
    do: RunCmd = run if run is not None else (lambda argv: runner.run(argv, timeout=8.0))
    where = detect() if system is None else system
    under_wsl = in_wsl() if wsl is None else wsl
    powershell = ["powershell.exe", "-NoProfile", "-Command", ADDRESS_LISTING_QUERY]
    ip_listing = ["ip", "-4", "-o", "addr", "show"]
    sources: list[tuple[LocalSide, list[str], _PairParser]]
    if under_wsl:
        # The Windows side, which a server in WSL is reached on through the Windows forwarder,
        # plus the VM's VPN interfaces only (`_parse_vm_vpn_addresses`): a Tailscale inside the
        # distro is a tailnet node peers reach directly. The VM's NAT eth0 is no use to a friend.
        sources = [
            ("windows", powershell, _parse_powershell_addresses),
            ("wsl", ip_listing, _parse_vm_vpn_addresses),
        ]
    elif where == "windows":
        sources = [("here", powershell, _parse_powershell_addresses)]
    elif where == "macos":
        sources = [("here", ["ifconfig"], _parse_ifconfig)]
    else:
        sources = [("here", ip_listing, _parse_ip_addr)]
    found: dict[str, LocalAddress] = {}
    listing_unreadable = False
    for side, argv, parse in sources:
        pairs = _listing(do, argv, parse)
        if pairs is None:
            if argv == powershell:
                listing_unreadable = True
            continue
        for interface, text in pairs:
            try:
                ip = IPv4Address(text)
            except ValueError:
                continue
            if ip.is_loopback or ip.is_link_local or ip.is_unspecified:
                continue
            # One entry per address (T674 round 3). Mirrored WSL can show an address on both
            # sides; the Windows side's entry is the one kept, whichever side was read first.
            kept = found.get(text)
            if kept is None or (side == "windows" and kept.side != "windows"):
                found[text] = LocalAddress(interface, text, _vpn_like(interface, ip), side)
    return LocalListing(tuple(found.values()), listing_unreadable)


DOCKER_BLOCK_QUERY = (
    "Get-NetFirewallRule -Direction Inbound -Action Block -Enabled True -ErrorAction "
    "SilentlyContinue | Where-Object { $_.DisplayName -like '*Docker Desktop*' } | "
    "Select-Object -ExpandProperty DisplayName"
)
"""One read, and a read only. Every setter here needs an elevated token, and
this path has none -- the sentence the plan produces is for the user to act on."""


def detect_blocked_docker_rules(run: RunCmd | None = None) -> tuple[str, ...]:
    """Windows Firewall rules that BLOCK inbound traffic to Docker Desktop, by name.

    Measured on `yulon-win11-gate`, 2026-09-07, and the reason this exists: the
    ports were published on `0.0.0.0`, the guest had an explicit Allow for both,
    the network profile was already Private -- and no other machine could reach
    either one. Two enabled inbound rules named `Docker Desktop Backend` with
    `Action = Block`, one per profile, which Windows writes when the first "allow
    this app on the network" prompt is dismissed. **A block rule beats every
    allow rule**, so the server was reachable from that box and nowhere else.

    Off Windows this spawns nothing and answers `()`, which is also what makes
    it safe to call from a test box. An unreadable firewall answers `()` too: it
    is not an open one, but it is not evidence of a blocked one either, and a
    plan that guessed would tell working machines they are broken.

    The answer is deduplicated. Windows writes one rule per profile and repeats
    the name; what a person needs is the name to look for, once.
    """
    if detect() != "windows":
        return ()
    do: RunCmd = run if run is not None else (lambda argv: runner.run(argv, timeout=8.0))
    try:
        proc = do(["powershell.exe", "-NoProfile", "-Command", DOCKER_BLOCK_QUERY])
    except OSError:
        return ()
    if proc.returncode != 0:
        return ()
    seen: list[str] = []
    for line in proc.stdout.splitlines():
        name = line.strip()
        if name and name not in seen:
            seen.append(name)
    return tuple(seen)


@dataclass(frozen=True)
class PublicIpResult:
    """The public-IP probe's answer, plus whether it was TLS and not the network that failed.

    This used to be a bare `str | None`, and `networking.plan()` renders a None
    as "could not determine the public IP (offline?)". That is the one diagnosis
    this probe must never guess at: on the fresh Windows 11 box the downloads
    block below was written for, OpenSSL could not build a certificate chain
    while the machine was perfectly online, so the report sent the user to look
    at their router when the fix was Windows Update. The flag is what lets the
    report tell those two apart.
    """

    address: str | None
    verification_failed: bool = False


def detect_public_ip(
    http_get: Callable[[str], str] | None = None, services: Iterable[str] = _PUBLIC_IP_SERVICES
) -> PublicIpResult:
    """The public IPv4 as seen from the internet (icanhazip/ipify), and why it failed.

    `verification_failed` is set when at least one service was reached and its
    certificate could not be verified, and none of them answered — i.e. the
    probe found a server and refused to trust it, which is a machine problem
    with a different fix than having no route out at all.
    """
    get = http_get if http_get is not None else _http_get_text
    verification_failed = False
    for url in services:
        try:
            text = get(url).strip()
            IPv4Address(text)
            return PublicIpResult(text)
        except (OSError, ValueError) as exc:
            verification_failed = verification_failed or (
                isinstance(exc, OSError) and _is_verification_failure(exc)
            )
            logger.debug(f"detect_public_ip() via {url} failed: {exc}")
    return PublicIpResult(None, verification_failed)


def _http_get_text(url: str) -> str:
    """A small GET as text, over the same verified TLS the installer download uses.

    The context is not optional here even though nothing executable is fetched:
    without it this call inherits OpenSSL's snapshot of the Windows root store
    and fails on exactly the hosts `verify_context()` exists to cover — and
    `detect_public_ip()` would report that as "offline".
    """
    request = urllib.request.Request(url, headers={"User-Agent": "yulon"})
    with urllib.request.urlopen(request, timeout=5.0, context=verify_context()) as resp:
        return str(resp.read().decode("utf-8", errors="replace"))


def is_cgnat(public_ip: str) -> bool:
    """True if the 'public' address is carrier-grade NAT (100.64/10) or a private range.

    Either means the ISP does not give this connection a real public address,
    so router port forwarding cannot work (the guide's CGNAT warning).
    """
    addr = IPv4Address(public_ip)
    return addr in _CGNAT or any(addr in net for net in _PRIVATE)


@dataclass(frozen=True)
class PortProbe:
    """Result of trying to reach `host:port` over TCP from this machine."""

    host: str
    port: int
    status: Literal["open", "closed", "unknown"]
    detail: str


def probe_tcp(host: str, port: int, timeout: float = 3.0) -> PortProbe:
    """Try a TCP connect. `unknown` = refused/timeout from INSIDE the LAN, which most
    home routers do for their own public IP (no hairpin NAT) — not proof the
    forward is missing; the report says so instead of claiming failure."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return PortProbe(host, port, "open", "connection accepted")
    except (TimeoutError, ConnectionRefusedError, OSError) as exc:
        return PortProbe(host, port, "unknown", f"{type(exc).__name__}: {exc}")


BindStatus = Literal["free", "reserved", "in_use", "unknown"]

_WSAEADDRINUSE = 10048
_WSAEACCES = 10013


@dataclass(frozen=True)
class PortBind:
    """What binding `host:port` for listening answered (T574).

    `free` = the bind worked. `reserved` = Windows refused it for permission
    (WSAEACCES: the port sits in an excluded range, or a process holds it
    exclusively). `in_use` = another socket holds it. `unknown` = anything else,
    which is never a reason to refuse.
    """

    host: str
    port: int
    status: BindStatus
    detail: str


def classify_bind_error(exc: OSError, *, windows: bool) -> BindStatus:
    """Which of the three bind failures this is; `unknown` for the rest.

    A permission error is `reserved` ONLY on Windows. Docker publishes a port
    from the daemon's own process; on Windows that is the same host whose
    excluded ranges this user process just hit, but a Linux or macOS user bind
    being denied says nothing about what a root daemon may do.
    """
    code = getattr(exc, "winerror", None) or exc.errno
    if windows:
        if code in (_WSAEADDRINUSE, errno.EADDRINUSE):
            return "in_use"
        if code in (_WSAEACCES, errno.EACCES):
            return "reserved"
        return "unknown"
    return "in_use" if exc.errno == errno.EADDRINUSE else "unknown"


def bind_tcp(
    host: str,
    port: int,
    *,
    make_socket: Callable[..., Any] = socket.socket,
    windows: bool | None = None,
) -> PortBind:
    """Bind `host:port` and let go at once: the question a connect cannot answer (T574).

    A port inside a Windows excluded range has no listener, so `probe_tcp()`
    sees only a refusal, the same refusal an idle port gives. Only a bind meets
    the reservation. Windows gets no `SO_REUSEADDR`, which there means "share it
    with the current owner" and would hide a taken port; elsewhere it is set, as
    Docker sets it, so a socket in TIME_WAIT is not called taken.
    """
    here = detect() == "windows" if windows is None else windows
    sock = None
    try:
        sock = make_socket(socket.AF_INET, socket.SOCK_STREAM)
        if not here:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
    except OSError as exc:
        return PortBind(host, port, classify_bind_error(exc, windows=here), f"{exc}")
    finally:
        if sock is not None:
            sock.close()
    return PortBind(host, port, "free", "bound and released")


def listening_program(
    port: int,
    *,
    here: str | None = None,
    run: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    proc_root: Path = Path("/proc"),
) -> str | None:
    """The name of the program listening on TCP `port` here, or None when the OS will not say.

    For the sentence Start says when a port is taken (T671), so best effort and never
    a reason to refuse. Linux reads `/proc`: a socket of another user's process (a
    root `docker-proxy`, a system MySQL) is not readable, and is None. Windows asks
    `netstat -ano` for the PID of the socket listening there (its foreign address is
    `0.0.0.0:0`, whatever language the state column is in) and `tasklist` for its
    name; macOS asks `lsof`, which sees this user's processes only.
    """
    where = here if here is not None else detect()
    ask = run if run is not None else (lambda argv: runner.run(argv, timeout=5.0))
    try:
        if where == "linux":
            return _proc_listener(port, proc_root)
        if where == "windows":
            return _netstat_listener(port, ask)
        if where == "macos":
            proc = ask(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fc"])
            names = [ln[1:] for ln in proc.stdout.splitlines() if ln.startswith("c") and ln[1:]]
            return names[0] if proc.returncode == 0 and names else None
    except (OSError, ValueError, IndexError) as exc:
        logger.info(f"could not name the program on port {port}: {exc}")
    return None


def _proc_listener(port: int, proc_root: Path) -> str | None:
    """`/proc/net/tcp{,6}`'s listening socket on `port` -> the process holding it, if readable."""
    inodes: set[str] = set()
    for table in ("tcp", "tcp6"):
        path = proc_root / "net" / table
        if not path.is_file():
            continue
        for row in path.read_text(encoding="ascii", errors="replace").splitlines()[1:]:
            cols = row.split()
            # local_address is HEXADDR:HEXPORT; state 0A is LISTEN; column 9 is the inode.
            if len(cols) > 9 and cols[3] == "0A" and int(cols[1].rsplit(":", 1)[1], 16) == port:
                inodes.add(cols[9])
    if not inodes:
        return None
    wanted = {f"socket:[{inode}]" for inode in inodes}
    for pid in proc_root.iterdir():
        if not pid.name.isdigit():
            continue
        try:
            for fd in (pid / "fd").iterdir():
                if os.readlink(fd) in wanted:
                    return (pid / "comm").read_text(encoding="utf-8").strip() or None
        except OSError:
            continue  # another user's process, or one that ended while it was read
    return None


def _netstat_listener(
    port: int, ask: Callable[[list[str]], subprocess.CompletedProcess[str]]
) -> str | None:
    """`netstat -ano`'s listening socket on `port` -> `tasklist`'s name for its PID."""
    proc = ask(["netstat", "-ano", "-p", "TCP"])
    pid = None
    for row in proc.stdout.splitlines():
        cols = row.split()
        if len(cols) >= 5 and cols[0].upper() == "TCP" and cols[2] in ("0.0.0.0:0", "[::]:0"):
            if cols[1].rsplit(":", 1)[-1] == str(port) and cols[-1].isdigit():
                pid = cols[-1]
                break
    if pid is None:
        return None
    found = ask(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"])
    first = found.stdout.strip().splitlines()[0] if found.stdout.strip() else ""
    name = first.split('","', 1)[0].strip('"') if first.startswith('"') else ""
    return name or None


# --------------------------------------------------------------- provisioning
# Roadmap 5.1 / README §3b: "the app installs everything" — Docker Engine on
# Linux (distro package manager; SteamOS unlocks/relocks the read-only root),
# Docker Desktop + WSL2 on Windows, Docker Desktop on macOS. Everything that
# reaches outside the process is a seam so the plans are unit-testable and a
# `dry_run` shows the user exactly what will happen. Nothing here pretends:
# every step that could not run is named in `ProvisionReport`, and a reboot
# or re-login the platform genuinely needs is reported, not hidden.

PackageManager = Literal["pacman", "apt", "dnf", "zypper"]

SINGLE_QUOTE = chr(39)
DOCKER_DESKTOP_WINDOWS_URL = (
    "https://desktop.docker.com/win/main/amd64/Docker%20Desktop%20Installer.exe"
)
DOCKER_DESKTOP_MAC_URLS: dict[str, str] = {
    "arm64": "https://desktop.docker.com/mac/main/arm64/Docker.dmg",
    "x86_64": "https://desktop.docker.com/mac/main/amd64/Docker.dmg",
}
ORBSTACK_MAC_URLS: dict[str, str] = {
    "arm64": "https://orbstack.dev/download/stable/latest/arm64",
    "x86_64": "https://orbstack.dev/download/stable/latest/amd64",
}
_MANUAL_ORBSTACK = "Download and install OrbStack by hand: https://orbstack.dev/download"
MACOS_RUNTIME_QUESTION = (
    "Yu'lon can run your server's containers on OrbStack (recommended — lighter and faster on "
    "macOS) or on Docker Desktop.\n"
    "\n"
    "Use OrbStack for this server? Answer y for OrbStack, or n for Docker Desktop (y/n): "
)
_DOCKER_READY_TIMEOUT_SECONDS = 180.0
_DOCKER_READY_POLL_SECONDS = 3.0
# How long one `docker info` may take before it is treated as no answer. Ten
# seconds is generous for a question the daemon answers in milliseconds and
# short compared with the 180-second poll it sits inside, so a Docker CLI that
# has wedged costs a couple of poll rounds rather than the whole budget.
_DOCKER_PROBE_SECONDS = 10.0
_MANUAL_DOCKER_DESKTOP = (
    "Download and install Docker Desktop by hand: https://www.docker.com/products/docker-desktop/"
)
# The sentence that is true wherever a TLS check fails on a box like the one in
# the downloads block below: the root store, not the network, is what broke, and
# Windows Update is what fixes it. Shared (style-guide §4) so the installer's
# manual step and the networking report cannot drift into two different answers.
CERT_VERIFY_FIX = (
    "This machine could not verify the server's certificate, usually because it is missing a "
    "root certificate. On Windows, run Windows Update (it installs the current roots) and "
    "try again."
)
_MANUAL_ROOT_CERTS = f"{CERT_VERIFY_FIX} Yu'lon will not install software it could not verify."
_MANUAL_WSL = (
    "Open an Administrator PowerShell, run this, then restart Windows:\n"
    "wsl --install --no-distribution"
)
_MANUAL_START_DOCKER_DESKTOP = (
    "Yu'lon could not find Docker Desktop on this PC. Open the Start menu, type "
    "\"Docker Desktop\", start it, and wait until it says 'Engine running' — then try again. "
    "If it is not in the Start menu it is not installed: get it from "
    "https://www.docker.com/products/docker-desktop/"
)


class ProvisionError(RuntimeError):
    """Provisioning hit something it cannot work around (message is user-readable)."""


DockerGroupOutcome = Literal[
    "granted", "join-failed", "declined", "not-asked", "already-member", "not-applicable"
]
"""What happened to the docker-group question on this run.

Six values rather than a bool because the five ways of *not* joining are not
the same event and must not read as one: the user said no, nobody was there to
ask, they were already a member, this platform has no such group at all — or
they said yes and the `usermod` that followed did not run. Only `granted` and
`already-member` mean the user can drive Docker afterwards, and only those two
may print the log-out-and-back-in line.

`join-failed` was the sixth, added late. The field used to carry the CONSENT
answer, so a yes whose `usermod` was refused for want of a sudo ticket was
recorded as `granted` — a support JSON saying the user is in the docker group
when they are not, which is precisely the "a way of not joining reads as
joining" failure the five values existed to prevent, reintroduced one layer up.
The manual steps had always drawn the distinction; only the machine-readable
field did not (review residual, 2026-08-24).

This field is the artifact roadmap 6.2's definition of done means by "the
preflight records explicit consent" — it rides `--provision`'s support JSON,
so what was asked, answered and then actually done is legible from a bug report.
"""


@dataclass(frozen=True)
class ProvisionReport:
    """What a provisioning run did, and what is still needed.

    Made by `ensure_docker()`, `ensure_wsl2()` and, since T160,
    `repair_docker_after_steamos_update()`.
    """

    platform: PlatformId
    done: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    manual_steps: tuple[str, ...] = ()
    reboot_required: bool = False
    docker_ready: bool = False
    docker_group: DockerGroupOutcome = "not-applicable"

    @property
    def ok(self) -> bool:
        """True when a daemon answers and nothing is left for the user to do first."""
        return self.docker_ready and not self.reboot_required


RunCmd = Callable[[list[str]], subprocess.CompletedProcess[str]]
Downloader = Callable[[str, Path], Path]


class _DefaultRunner:
    """This module's own `RunCmd`, which can also hand out a bounded copy of itself.

    Provisioning needs both kinds of patience from one runner. An
    `apt-get install docker-ce` takes as long as it takes, so the step runner
    must stay unbounded; a `docker info` is a probe, and every probe in this
    module is bounded (`detect_alf_state()` says so in a comment). Handing the
    step runner's patience to the probe is how the stated timeout was lost —
    measured against a `docker` stub running `ping -n 999`, a five-second budget
    was still inside the first call thirty-two seconds later.

    So the default runner is a small object rather than a lambda: `_bounded()`
    can recognise it and ask for the same command with a deadline attached. An
    *injected* runner is left alone — that one is the caller's own subprocess
    policy, which `ensure_docker()` already promises not to touch.
    """

    def __init__(self, env: dict[str, str] | None = None, *, follow_target: bool = False) -> None:
        self._env = env
        self._follow_target = follow_target

    def _effective_env(self) -> dict[str, str] | None:
        if not self._follow_target:
            return self._env
        return docker_env(self._env)

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        return runner.run(argv, env=self._effective_env())

    def bounded(self, seconds: float) -> RunCmd:
        """The same runner, with `seconds` as the child's deadline."""
        return lambda argv: runner.run(argv, env=self._effective_env(), timeout=seconds)


def _bounded(do: RunCmd, seconds: float) -> RunCmd:
    """`do` with a per-call bound, where `do` is one of ours to bound."""
    return do.bounded(seconds) if isinstance(do, _DefaultRunner) else do


# ------------------------------------------------------ finding the docker CLI
# Windows hands a process its environment once, when it is created, and never
# revises it. Docker Desktop's installer adds its own `resources\bin` to the
# PATH held in the REGISTRY — so the launcher that just ran that installer is
# the one process on the machine guaranteed not to see it. These two keys are
# where that PATH actually lives.
_MACHINE_ENVIRONMENT_KEY = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
_USER_ENVIRONMENT_KEY = "Environment"


def _registry_search_path() -> str:
    """The machine + user PATH as they stand on disk right now (Windows only).

    Both are read, in that order, because the user half is not optional:
    measured on Windows 11 Pro 26200 (2026-08-23), Docker Desktop had installed
    itself to `%LOCALAPPDATA%\\Programs\\DockerDesktop\\resources\\bin` and written
    that directory to the **user** PATH, while the machine PATH named no docker
    directory at all. A fix that read only
    `HKLM\\...\\Session Manager\\Environment` — the key everyone reaches for —
    would have found nothing on the very machine the defect was reproduced on.

    The values are `REG_EXPAND_SZ` (type 2), which means the stored string keeps
    `%USERPROFILE%` and friends literal; the same box had four such entries
    (`%USERPROFILE%\\AppData\\Local\\Microsoft\\WindowsApps`,
    `%USERPROFILE%\\.dotnet\\tools`, `%NVM_HOME%`, `%NVM_SYMLINK%`). Handing those
    to `which` unexpanded searches directories that do not exist, so they are
    expanded here — against this process's environment, which is what Windows
    does with them too. An unset variable stays literal and simply matches no
    directory, which is harmless.

    `winreg` is imported dynamically for the reason `runner.open_pty` fetches
    `os.openpty` dynamically: the module does not exist off Windows, and mypy
    type-checks this file for those platforms too.

    Raises:
        ImportError: not running on Windows (no `winreg`). Callers guard on
            `detect()`; this is the belt to that braces.
    """
    winreg = importlib.import_module("winreg")
    parts: list[str] = []
    for hive, subkey in (
        (winreg.HKEY_LOCAL_MACHINE, _MACHINE_ENVIRONMENT_KEY),
        (winreg.HKEY_CURRENT_USER, _USER_ENVIRONMENT_KEY),
    ):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                value = winreg.QueryValueEx(key, "Path")[0]
        except OSError as exc:
            # A user with no `Path` value of their own is normal, not a fault.
            logger.debug(f"no readable PATH under {subkey}: {exc}")
            continue
        if isinstance(value, str) and value:
            parts.append(value)
    return os.path.expandvars(os.pathsep.join(parts))


def _windows_docker_bins() -> tuple[Path, ...]:
    """The `resources\\bin` layouts Docker Desktop is known to use, best first.

    A last resort, for a box whose registry cannot be read at all. The first
    entry is the one actually observed (see `_registry_search_path()`); the
    second is the historical per-machine layout that every "add Docker to your
    PATH" answer still names, and which was measured ABSENT on that same box —
    so it is a guess kept for older installs, not evidence.
    """
    roots: tuple[tuple[str | None, tuple[str, ...]], ...] = (
        (os.environ.get("LOCALAPPDATA"), ("Programs", "DockerDesktop")),
        (os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles"), ("Docker", "Docker")),
    )
    return tuple(Path(root).joinpath(*parts, "resources", "bin") for root, parts in roots if root)


def _windows_docker_programs() -> tuple[str, ...]:
    """Absolute `docker.exe` paths to try when the live PATH holds none.

    Returns `()` the moment plain `docker` resolves, so a healthy machine never
    reads the registry, never stats a directory, and never pays for a second
    process spawn — the cost of this whole mechanism falls only on the run that
    is actually broken.
    """
    if _which("docker") is not None:
        return ()
    found: list[str] = []
    try:
        on_disk = _which("docker", _registry_search_path())
    except (ImportError, OSError) as exc:
        logger.debug(f"could not re-read the Windows PATH from the registry: {exc}")
        on_disk = None
    if on_disk:
        found.append(on_disk)
    for directory in _windows_docker_bins():
        candidate = str(directory / "docker.exe")
        if candidate not in found and Path(candidate).is_file():
            found.append(candidate)
    if found:
        logger.info(f"docker is not on this process's PATH; found it at {found[0]}")
    return tuple(found)


def _macos_docker_bins() -> tuple[Path, ...]:
    """Where Docker Desktop's CLI lives on a Mac, whatever PATH this process got.

    The symlink Docker Desktop writes on first run, the Homebrew prefix on
    Apple silicon, and the binary inside the bundle itself - the one that is
    there the moment `Docker.app` has been copied into /Applications, before
    it has ever been opened.
    """
    return (
        Path("/usr/local/bin"),
        Path("/opt/homebrew/bin"),
        Path("/Applications/Docker.app/Contents/Resources/bin"),
    )


def _macos_orbstack_bins() -> tuple[Path, ...]:
    """Where OrbStack's bundled CLI (`docker`, `orbctl`) lives on macOS."""
    from yulon import engine as engine_seam

    return tuple(app / "Contents" / "MacOS" / "xbin" for app in engine_seam.orbstack_app_paths())


def _macos_docker_programs() -> tuple[str, ...]:
    """Absolute `docker` paths to try when the live PATH holds none or switches runtimes."""
    from yulon import engine as engine_seam

    pref = engine_seam.configured_preference()
    explicit_macos = engine_seam.is_orbstack() or pref == "docker-desktop"
    if not explicit_macos and _which("docker") is not None:
        return ()
    desktop_bins = _macos_docker_bins()
    orb_bins = _macos_orbstack_bins()
    ordered = (
        (*orb_bins, *desktop_bins) if engine_seam.is_orbstack() else (*desktop_bins, *orb_bins)
    )
    found: list[str] = []
    for directory in ordered:
        candidate = str(directory / "docker")
        if candidate not in found and Path(candidate).is_file():
            found.append(candidate)
    if found and _which("docker") is None:
        logger.info(f"docker is not on this process's PATH; found it at {found[0]}")
    return tuple(found)


def docker_programs() -> tuple[str, ...]:
    """Every way of naming the `docker` CLI worth trying on this host, best first.

    On Linux this is exactly `("docker",)` and nothing else runs: PATH means
    the same thing to a running process as it does to the shell that started it,
    so `shutil.which` is correct and sufficient there.

    macOS is the Windows case with a different mechanism. A `.app` opened from
    Finder is a child of launchd, not of any shell, and launchd's PATH is
    `/usr/bin:/bin:/usr/sbin:/sbin` - `/usr/local/bin`, where Docker Desktop
    symlinks its CLI, is not on it. The first Mac to run a release (2026-08-25)
    had Docker Desktop installed and running, and the install still spent 180
    seconds polling a `docker` that raised `FileNotFoundError` on every try,
    then failed with "Docker isn't available". `_macos_docker_programs()`.

    On Windows it is not, and the gap is structural rather than unlucky. A
    process inherits its environment at creation and Windows never updates a
    live process's copy, so the launcher that just ran Docker Desktop's silent
    installer cannot see the PATH entry that installer wrote. Reproduced in one
    process (2026-08-23): with the engine fully up, stripping the docker
    directory out of `os.environ["PATH"]` makes `shutil.which("docker")` return
    None; resolving against the registry's PATH in the same breath still returns
    `...\\DockerDesktop\\resources\\bin\\docker.EXE`.

    What that cost the user: `ensure_docker()` would install Docker Desktop,
    start it, watch it come up, poll `docker info` for the full 180 seconds
    without ever finding the binary, and finish with "Docker Desktop was
    installed but its engine has not answered yet — open Docker Desktop, wait
    for 'Engine running', then try again". The engine WAS running. Restarting
    the launcher was the only way through, so a first run could not finish
    unattended no matter what else was fixed.

    The registry is asked before the hardcoded install directories, inverting
    the obvious order, because the registry is what the installer actually
    wrote: it is right for a custom `--installdir` and right for whatever
    layout the next Docker Desktop ships, while the hardcoded list was measured
    wrong on the only real machine available (see `_windows_docker_bins()`).
    Both cost microseconds next to the process spawn they precede.

    Nothing is cached. The value is meant to change underneath us — that is the
    entire point — so `_wait_docker_ready()`'s poll re-asks every few seconds and
    picks up the PATH entry the installer writes mid-wait.

    Under Podman (T887, developer switch only) the downloaded client in
    `engine.client_dir()` comes first when it is there, because a Podman host
    has no system `docker` and the CLI Yu'lon fetched is the one that must be
    found. PATH's own `docker` stays behind it as the fallback.
    """
    here = detect()
    if here == "macos":
        from yulon import engine as engine_seam

        if engine_seam.is_orbstack():
            xbin = engine_seam.orbstack_xbin()
            if xbin is not None and (xbin / "docker").is_file():
                rest = [p for p in _macos_docker_programs() if p != str(xbin / "docker")]
                return (str(xbin / "docker"), "docker", *rest)
        if engine_seam.configured_preference() == "docker-desktop":
            desk = Path("/Applications/Docker.app/Contents/Resources/bin/docker")
            if desk.is_file():
                rest = [p for p in _macos_docker_programs() if p != str(desk)]
                return (str(desk), "docker", *rest)
        return ("docker", *_macos_docker_programs())
    if here != "windows":
        from yulon import engine as engine_seam

        if engine_seam.is_podman():
            client = engine_seam.client_dir() / "docker"
            if client.is_file():
                return (str(client), "docker")
        return ("docker",)
    return ("docker", *_windows_docker_programs())


_DOCKER_NOT_FOUND = "Docker could not be found on this machine."
_DESKTOP_INSTALL_ADVICE = (
    "Install Docker Desktop and try again — and if it is already installed, open Docker "
    "Desktop once, wait for 'Engine running', and try again then."
)
_ENGINE_INSTALL_ADVICE = "Install Docker Engine and try again."
DOCKER_MISSING_ON_DESKTOP = f"{_DOCKER_NOT_FOUND} {_DESKTOP_INSTALL_ADVICE}"
"""No docker CLI, told to a Windows or macOS player (the Server tab's Docker banner, T194)."""
DOCKER_MISSING_ON_LINUX = f"{_DOCKER_NOT_FOUND} {_ENGINE_INSTALL_ADVICE}"
"""No docker CLI, told to a Linux player: no Docker Desktop in it (T194)."""

DOCKER_CLI_MISSING_HELP = (
    f"{_DOCKER_NOT_FOUND} On Windows or macOS: {_DESKTOP_INSTALL_ADVICE} "
    f"On Linux: {_ENGINE_INSTALL_ADVICE}"
)
"""What to tell the user when `docker_program()` comes back empty.

One sentence, one home. Each module that has to say it raises its own error
type, so the wording is the only part they can share (style-guide §4).

Modules that raise it: `apply`, `console`, `docker`, `git`, `maintenance`.

That line is checked, not trusted. It read "Four modules … `docker`, `console`,
`git` and `apply`" for as long as it took `maintenance` to start raising this
and nobody to notice, and `console.py` carried a matching "the fourth module
that has to say this" comment that went wrong with it (audit, 2026-08-24). A
comment that enumerates code goes stale in silence, so `test_platform.py` asks
the package which modules reference this constant and compares the two as
sets — a module that joins and a module that leaves both fail it. The count
word is gone on purpose: a number is one more thing to keep true. Saying it at all is the point: a
launcher that cannot find the CLI used to fail with `FileNotFoundError:
[WinError 2] The system cannot find the file specified`, which names neither
docker nor anything the user can act on.
"""

_resolved_docker_cli: str | None = None
"""The candidate `docker_program()` settled on, or None while it has not.

Assigned at most once per process, possibly from a worker thread while the GUI
thread reads it. Two threads racing here compute the same answer from the same
registry and the same disk, so the loser's write is the winner's value; a lock
would serialize a 15ms function to buy nothing.
"""


def docker_program() -> str | None:
    """The one name to put at argv[0] of a `docker` command, or None if there is none.

    `docker_programs()` answers "everything worth trying"; a command line needs
    exactly one, so this picks the first candidate `shutil.which` can resolve.
    That is the same evidence `_windows_docker_programs()` already trusts — it
    only ever offers a path it found through `_which` or confirmed with
    `is_file()` — so nothing new is being believed here, and for the bare name
    `docker` it is the only test available short of spawning a process.

    `None` is a real answer, not a failure to compute one: this host has no
    docker CLI. Callers turn it into their own error carrying
    `DOCKER_CLI_MISSING_HELP`, which is the whole reason the return type is
    optional rather than a hopeful `"docker"` that guarantees a
    `FileNotFoundError` two lines later.

    **A hit is cached; a miss never is**, and that asymmetry is the design.
    Measured on this Windows 11 box (2026-08-23, 200 iterations each):
    `docker_programs()` costs 7.5ms when docker is on the live PATH — a full
    PATHEXT walk of a 988-character PATH — and 14.7ms when it is not, because
    that is the run that reads both registry hives and stats the fallback
    directories, and it logs an INFO line every single time. One `docker
    inspect` costs 308ms, so the resolution is 2-5% of a command; but
    `wait_ready()` issues five docker commands per poll, polls every 2s, and
    runs for up to 480s — 1200 commands, i.e. ~18s of pure PATH scanning and
    1200 identical log lines for one server start. Resolving once removes both.

    Not caching the miss is what keeps the caching honest, because "no docker
    yet" is precisely the state `ensure_docker()` exists to end. A launcher
    started on a bare Windows box resolves nothing, caches nothing, and pays
    14.7ms per call for as long as that is true; the first call after the
    silent installer writes its PATH entry finds `docker.exe` in a hive this
    process never re-read at startup and pins it for the rest of the run. That
    is the exact sequence this whole mechanism was built for, and a cached
    `None` would have broken it.

    The case the cache does not follow is the reverse one — Docker uninstalled
    while the launcher is open — where a pinned absolute path stops resolving.
    `docker._docker()` turns the resulting `OSError` into the same "Docker
    could not be found" answer, so the user is told the truth; they are just
    told it via a path that used to work.
    """
    global _resolved_docker_cli
    if _resolved_docker_cli is not None:
        return _resolved_docker_cli
    for candidate in docker_programs():
        if _which(candidate) is not None:
            _adopt_cli_directory(candidate)
            _resolved_docker_cli = candidate
            return candidate
    return None


def clear_docker_program_cache() -> None:
    """Forget the cached CLI path when switching container runtimes."""
    global _resolved_docker_cli
    _resolved_docker_cli = None


def _wsl_needs_sanitized_env() -> bool:
    """True when host `DOCKER_HOST` or `DOCKER_CONTEXT` must be kept out of WSL."""
    if os.environ.get("DOCKER_HOST") or os.environ.get("DOCKER_CONTEXT"):
        return True
    wslenv = os.environ.get("WSLENV", "")
    return any(
        part.split("/", 1)[0] in ("DOCKER_HOST", "DOCKER_CONTEXT")
        for part in wslenv.split(":")
        if part
    )


def docker_env(
    extra: Mapping[str, str] | None = None,
    *,
    wsl_distro: str | None = None,
) -> dict[str, str] | None:
    """Subprocess-local environment for `docker` invocations, or None when unchanged.

    For `wsl_distro` installs, delegates to `wsl_env()` whenever `extra` is given
    or host `DOCKER_HOST` / `DOCKER_CONTEXT` must be stripped so host endpoints
    never leak into the WSL distro. For local installs, applies
    `engine.current_target()`. Returns `None` when no env override is needed.
    """
    if wsl_distro is not None:
        if extra is None and not _wsl_needs_sanitized_env():
            return None
        return wsl_env(dict(extra) if extra is not None else None)
    from yulon import engine as engine_seam

    return engine_seam.current_target().apply_to_env(extra)


def _adopt_cli_directory(program: str) -> None:
    """Put the directory an off-PATH `docker` was found in onto this process's PATH.

    Naming the binary is only half of the fix, and the missing half cost a Mac
    tester an evening (2026-08-26). `docker` is not one program: it resolves
    `docker-credential-<store>` and its `cli-plugins` **by name, through the
    PATH of the process that started it**. A `.app` opened from Finder is a
    child of launchd, whose PATH is `/usr/bin:/bin:/usr/sbin:/sbin`, so
    `/usr/local/bin/docker-credential-desktop` is exactly as invisible as the
    `docker` symlink beside it. Every command that touched a registry died:

        docker: error getting credentials - err: exec:
        "docker-credential-desktop": executable file not found in $PATH

    and because the first such command is the bind-mount probe's image pull,
    preflight reported it as "a container could not see <your folder>" and
    refused an install on a machine where the identical command worked in
    Terminal. Prepending the directory here fixes every docker invocation at
    once — `os.environ` is what `subprocess` hands a child — instead of
    threading an environment through the nine call sites that spell a docker
    command, one of which a tenth would forget.

    Prepended, not appended, for the same reason the candidate was preferred
    over the bare name: this directory is the one Docker Desktop actually
    installed. The rest of the inherited PATH is kept, because git, the shell
    and everything else a child may want still live on it.

    A bare `docker` has no directory to adopt (`dirname` is empty) and needs
    none — it resolved on the PATH we already have. Windows gets the same
    treatment for the same reason: `docker-credential-desktop.exe` sits next to
    the `docker.exe` the registry lookup found, and neither is on the PATH the
    running process inherited.
    """
    parent = Path(program).parent
    if parent == Path("."):
        # A bare `docker`, or anything else with no directory part. `Path` is
        # the house rule for paths (style-guide §2) and `os.pathsep` is the
        # exception it cannot cover: PATH is a string of them, not one path.
        return
    directory = str(parent)
    entries = [entry for entry in os.environ.get("PATH", "").split(os.pathsep) if entry]
    if directory in entries:
        return
    os.environ["PATH"] = os.pathsep.join([directory, *entries])
    logger.info(f"added {directory} to this process's PATH so docker's own helpers resolve too")


# ------------------------------------------------------------ WSL-resident servers
#
# A server can live INSIDE a WSL2 distro, with its own Docker CE, rather than on
# the Windows side through Docker Desktop - that is what the DML Launcher builds,
# and Yu'lon is replacing it, so those servers have to be manageable rather than
# merely refused. See `pyplan/wsl-resident-servers.md` for the spike this rests
# on; everything below was measured against a real one on 2026-08-26.

WSL_PROGRAM = "wsl"
"""`wsl.exe`, resolved through `_which` like every other program this module runs."""


def docker_prefix(
    wsl_distro: str | None = None, *, inside: str | None = None
) -> tuple[str, ...] | None:
    """The argv that reaches a docker daemon, or None if none can be reached.

    A prefix rather than a program name, because the daemon is not always on
    this machine's own PATH:

        docker_prefix(None)       -> ("docker",)
        docker_prefix("dml-arch") -> ("wsl", "-d", "dml-arch", "--exec", "docker")

    Callers splice it in front of their arguments, which is why the 21 lifecycle
    call sites behind `docker._docker()` need no change: they never named the
    program in the first place.

    **The local CLI is not consulted for a distro**, deliberately. The machine
    that prompted this has no Docker Desktop at all - the daemon lives inside
    the distro - so resolving `docker.exe` first would refuse a working server
    for the absence of something it never uses.

    None is the same answer `docker_program()` gives, so callers turn it into
    the same error carrying `DOCKER_CLI_MISSING_HELP` rather than learning a new
    failure channel.
    """
    if wsl_distro is None:
        program = docker_program()
        return (program,) if program is not None else None
    prefix = wsl_prefix(wsl_distro, inside=inside)
    if prefix is None:
        return None
    # `docker` unqualified on purpose: `--exec` looks it up on the distro's own
    # PATH, where this process's PATH means nothing.
    return (*prefix, "docker")


def wsl_prefix(wsl_distro: str, *, inside: str | None = None) -> tuple[str, ...] | None:
    """The argv that runs ANY command inside `wsl_distro`, or None without wsl.exe.

        wsl_prefix("dml-arch") -> ("wsl", "-d", "dml-arch", "--exec")

    Split out of `docker_prefix()` because docker is no longer the only thing
    the app runs in there. The worldserver console needs a pseudo-terminal that
    Windows cannot provide, and the distro can: `script(1)` opens one INSIDE it
    (`console.distro_attach_argv()`). That command is not `docker <args>`, so it
    cannot use a prefix ending in `docker`.

    `--exec`, not `--` (T744): after `--` wsl.exe hands the command line to the
    distro's shell, which expands `$1`, `$f` and `$(...)` and strips backslashes
    before the command starts. Measured 2026-10-12 through the real wsl.exe: the
    Tortoise update listing reached its container as `[ -e "" ]`, the DBC copy as
    `cat > ".yulon-part"`, and My Party's `$(grep ...)` ran on the distro, not in
    the container. `--exec` starts the program with the argv as given, the way
    the `wsl.py` holds and `git.distro_owner()` already did.

    `--cd` is an argument to wsl.exe and MUST precede the separator: a `--cd`
    placed after it arrives at the command itself. Measured against a real
    distro with `--`, which is the only reason this is right - the first
    version put it after the separator, and the unit test, which asserted only
    that `--cd` was present, passed a command that could not run.
    """
    launcher = _which(WSL_PROGRAM)
    if launcher is None:
        logger.debug(f"no {WSL_PROGRAM} on this host; cannot reach {wsl_distro!r}")
        return None
    location = ("--cd", inside) if inside else ()
    return (launcher, "-d", wsl_distro, *location, "--exec")


def wsl_env(extra: dict[str, str] | None = None, *, paths: Collection[str] = ()) -> dict[str, str]:
    """This process's environment, plus `extra`, with `WSLENV` naming what must cross.

    A variable does NOT reach a process inside a distro just because it is set
    out here. Measured 2026-08-26:

        without WSLENV : '[]'
        with WSLENV    : '[from-windows]'

    Empty, not absent - so forgetting this surfaces as an authentication failure
    rather than as a missing setting, which is why it is built here once instead
    of at each call site. `apply.py` depends on it: it runs `docker exec -e
    MYSQL_PWD` with no `=value` precisely so the password never appears in an
    argv that `ps` can read, and that property only survives the crossing if
    `WSLENV` names the variable.

    A name in `paths` crosses as `NAME/p`, which has WSL translate the Windows
    path it holds into the distro's spelling (`C:\\x` -> `/mnt/c/x`); T376 sends
    the build's `BUILDX_CONFIG` folder that way. Any other spelling of that
    name already in `WSLENV` is replaced, because WSL would honour the first.

    An existing `WSLENV` is extended rather than replaced - it may be carrying
    somebody else's flags, and the separator is `:` even on Windows because
    `WSLENV` is read by the Linux side. Host-side `DOCKER_HOST` / `DOCKER_CONTEXT`
    values are never exported into WSL unless explicitly passed in `extra`.
    """
    env = dict(os.environ)
    names = list(extra or ())
    if "DOCKER_HOST" not in names:
        env.pop("DOCKER_HOST", None)
    if "DOCKER_CONTEXT" not in names:
        env.pop("DOCKER_CONTEXT", None)
    env.update(extra or {})
    existing = [
        part
        for part in env.get("WSLENV", "").split(":")
        if part and part.split("/", 1)[0] not in ("DOCKER_HOST", "DOCKER_CONTEXT")
    ]
    if not names:
        if "WSLENV" in env:
            if existing:
                env["WSLENV"] = ":".join(existing)
            else:
                env.pop("WSLENV", None)
        return env
    for name in names:
        if name in paths:
            existing = [part for part in existing if part.split("/", 1)[0] != name]
            existing.append(f"{name}/p")
        elif name not in existing and f"{name}/p" not in existing:
            existing.append(name)
    env["WSLENV"] = ":".join(existing)
    return env


def _wsl_list_bytes() -> bytes | None:
    """Raw `wsl -l -q` output, or None if there is no WSL here.

    Bytes rather than text, because the decoding is the whole problem - see
    `wsl_distros()`.
    """
    launcher = _which(WSL_PROGRAM)
    if launcher is None:
        return None
    try:
        proc = subprocess.run(
            [launcher, "-l", "-q"],
            capture_output=True,
            timeout=_WSL_LIST_TIMEOUT,
            creationflags=runner.creationflags(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug(f"could not list WSL distros: {exc}")
        return None
    return proc.stdout if proc.returncode == 0 else None


_WSL_LIST_TIMEOUT = 30


_WSL_SHARE_PREFIXES = ("\\\\wsl.localhost\\", "\\\\wsl$\\")


def wsl_linux_path(path: Path) -> str | None:
    """The distro's own spelling of a `\\\\wsl.localhost\\<distro>\\...` path, or None.

    A WSL install's `server_dir` is kept in its Windows UNC form: that is what
    the folder picker returns, and it is what `compose_file()` and every other
    Windows-side read needs. Docker inside the distro knows nothing about it, so
    the argv needs the Linux spelling instead.

    None for anything that is not a WSL share - an ordinary drive letter, or a
    real file server. Guessing a Linux path for those would invent one.
    """
    text = str(path).replace("/", "\\")
    for prefix in _WSL_SHARE_PREFIXES:
        if not text.lower().startswith(prefix.lower()):
            continue
        rest = text[len(prefix) :]
        # The first component is the distro name; everything after it is the
        # path inside that distro, and nothing after it is the distro root.
        _, _, inside = rest.partition("\\")
        return "/" + inside.replace("\\", "/").strip("/")
    return None


def wsl_location(path: Path) -> tuple[str, str] | None:
    """`(distro, linux path)` of a `\\\\wsl.localhost\\<distro>\\...` path, or None.

    `wsl_linux_path()` with the distro KEPT (T125): that one drops the distro
    component, so a server remembered with a stale or wrong distro name would
    have its folder's Linux path run in the wrong distro -- the same path
    exists in a cloned distro, and in any two Ubuntus. Every docker and git
    call that translates a WSL folder goes through `wsl_linux_path_in()`,
    which compares the two.
    """
    text = str(path).replace("/", "\\")
    for prefix in _WSL_SHARE_PREFIXES:
        if not text.lower().startswith(prefix.lower()):
            continue
        distro, _, inside = text[len(prefix) :].partition("\\")
        if not distro:
            return None
        return distro, "/" + inside.replace("\\", "/").strip("/")
    return None


class WslDistroMismatch(ValueError):
    """A WSL folder named one distro and the install another; nothing may run on either."""


def wsl_linux_path_in(path: Path, distro: str) -> str | None:
    """The Linux path of `path` inside `distro`; None if `path` is not a WSL folder at all.

    Raises `WslDistroMismatch` when `path` lives in ANOTHER distro (compared
    case-insensitively, as wsl.exe does). Checked before anything runs, so a
    mismatch reads no file and starts no command.
    """
    found = wsl_location(path)
    if found is None:
        return None
    named, inside = found
    if named.lower() != distro.lower():
        raise WslDistroMismatch(
            f"{path} is inside the WSL distro {named}, but this server is remembered as living "
            f"in {distro}. Nothing was run in either. Adopt the server again from the distro "
            f"it is in."
        )
    return inside


def wsl_unc_path(distro: str, inside: str) -> Path | None:
    """The Windows spelling of `inside` within `distro`, or None if it is not absolute.

    The inverse of `wsl_linux_path()`. Discovery gets paths from docker in the
    distro's own terms and everything Windows-side needs the UNC form, so the
    conversion belongs beside its opposite rather than in the caller.

    The `wsl.localhost` share rather than the older `wsl$`: both work on a
    current Windows, and `wslpath -w` answers with the former, so this matches
    what the system itself would say.
    """
    if not distro or not inside.startswith("/"):
        return None
    parts = [part for part in inside.split("/") if part]
    return Path("\\\\wsl.localhost\\" + "\\".join([distro, *parts]))


def wsl_distros() -> tuple[str, ...]:
    """The names of this machine's WSL distros, in `wsl -l -q` order.

    **`wsl.exe` writes UTF-16LE**, and reading it as UTF-8 does not raise - it
    returns NUL-riddled garbage that looks like a distro called
    `d\x00m\x00l\x00-\x00a\x00r\x00c\x00h`. That has cost this project time
    twice in one day, so the decoding lives in one function with a test carrying
    the real captured bytes.

    An empty tuple covers every "there is no WSL here" case - not Windows, no
    WSL installed, `wsl.exe` present but failing - because none of them is an
    error worth raising at a caller that is only asking what is available.
    """
    raw = _wsl_list_bytes()
    if not raw:
        return ()
    text = raw.decode("utf-16le", errors="ignore")
    return tuple(name for name in (line.strip() for line in text.splitlines()) if name)


def docker_ready(run: RunCmd | None = None, *, timeout: float = _DOCKER_PROBE_SECONDS) -> bool:
    """True if `docker info` succeeds (daemon reachable); False if binary/daemon is missing.

    Tries each of `docker_programs()` in turn, which is one plain `docker` off
    Windows and one plain `docker` plus any off-PATH `docker.exe` on it — see
    there for why the second is not optional in the run that installs Docker.

    A candidate that cannot be started at all is a `FileNotFoundError` from
    `subprocess`, not an answer, so it is logged and the next one is tried;
    swallowing it silently is how the plain-`docker` failure went unexplained
    for a full 180-second poll.

    Bounded, and bounded here rather than at the call sites: `timeout` is the
    whole probe's budget, shared across the candidates, so two of them cost one
    wait and not two. The bound belongs in this function because the callers
    that matter — `catalog/installer.py`, `catalog/native.py` and
    `catalog/preflight.py`, which is the real GUI install path — all reach it
    through its bare no-argument form, and a caller who forgets to ask for a
    deadline is exactly the caller who needs one.
    """
    do = run if run is not None else _DefaultRunner(follow_target=True)
    deadline = time.monotonic() + timeout
    for program in docker_programs():
        left = deadline - time.monotonic()
        if left <= 0.0:
            logger.debug(f"{timeout}s of docker probe spent before {program} was tried")
            return False
        try:
            if _bounded(do, left)([program, "info"]).returncode == 0:
                return True
        except OSError as exc:
            logger.debug(f"could not start {program}: {exc}")
    return False


COMPOSE_OLDEST_WORKING: tuple[int, int, int] = (2, 10, 0)
"""The oldest Docker Compose Yu'lon runs (T658).

Measured on m910q, 2026-10-10, with the official release binaries against a copy of
a generated WoW WotLK compose file: Compose 2.5.0 through 2.9.0 refuse
`compose up --no-deps <service>` whenever that service has a `depends_on` outside the
selection, with `no such service: <the dependency>`. That is the database import
(`up --no-deps ac-db-import` -> `no such service: ac-database`, a Steam Deck player's
exact words) AND every Start (`up -d --no-deps <db> <auth> <world>` -> `no such service:
ac-db-import`), so nothing Yu'lon does past the build can work on them. 2.10.0 and every
later release measured (to 5.6.0) run both. 2.0-2.2 reject the generated files'
top-level `name:` outright; 2.3 and 2.4 ran the import but are older than the broken
range and were not measured for the rest, so the floor is the first release after it.
"""

_COMPOSE_VERSION = re.compile(r"^Docker Compose version v?(\d+)\.(\d+)\.(\d+)", re.MULTILINE)
"""Docker Compose's own answer only: `podman-compose version 1.0.6` is another program."""


def parse_compose_version(said: str) -> tuple[int, int, int] | None:
    """The version in Docker Compose's `docker compose version` answer, or None.

    Spelled `Docker Compose version v2.6.1` by Docker's own builds and
    `Docker Compose version 5.5.0` by Arch's (no `v`); a Desktop build adds a
    suffix (`v2.39.1-desktop.1`). Anything else -- podman-compose's
    `podman-compose version 1.0.6`, a wrapper's banner -- is not a Docker Compose
    version and reads as None, which refuses nothing.
    """
    found = _COMPOSE_VERSION.search(said or "")
    if found is None:
        return None
    major, minor, patch = (int(part) for part in found.groups())
    return (major, minor, patch)


def compose_too_old(version: tuple[int, int, int] | None) -> bool:
    """True for a Compose known to be older than `COMPOSE_OLDEST_WORKING`; unknown is not."""
    return version is not None and version < COMPOSE_OLDEST_WORKING


def compose_version(
    run: RunCmd | None = None, *, timeout: float = _DOCKER_PROBE_SECONDS
) -> tuple[int, int, int] | None:
    """The version `docker compose version` reports, or None if it cannot be read (T658).

    Asked the way `compose_ready()` asks, through the same candidate list and one
    shared, bounded budget. None is "not established", never "too old": a Compose
    whose answer this cannot read is left to say for itself what is wrong.
    """
    do = run if run is not None else _DefaultRunner(follow_target=True)
    deadline = time.monotonic() + timeout
    for program in docker_programs():
        left = deadline - time.monotonic()
        if left <= 0.0:
            return None
        try:
            done = _bounded(do, left)([program, "compose", "version"])
        except OSError as exc:
            logger.debug(f"could not start {program}: {exc}")
            continue
        if done.returncode == 0:
            return parse_compose_version(done.stdout or "")
    return None


def users_compose_plugin_path(
    home: Path | None = None, env: Mapping[str, str] | None = None
) -> Path:
    """Where Docker looks first for this user's `docker compose` plugin (T658).

    `$DOCKER_CONFIG/cli-plugins/docker-compose`, by default
    `~/.docker/cli-plugins/docker-compose`. The Docker CLI searches it BEFORE the
    system's folders; it needs no root, and on a Steam Deck it is the one place
    a SteamOS update (which rewrites the read-only system image) leaves alone.
    """
    environ = os.environ if env is None else env
    config = environ.get("DOCKER_CONFIG") or ""
    base = Path(config) if config else (home if home is not None else Path.home()) / ".docker"
    return base / "cli-plugins" / "docker-compose"


COMPOSE_DOWNLOAD_VERSION = "5.5.1"
"""The Docker Compose `Update Docker Compose` puts in place (T658).

Released 2026-09-03 and the line Yu'lon is gated on (m910q runs 5.5.0); a static
binary from Docker's own GitHub releases, so it runs on SteamOS without a package."""

COMPOSE_DOWNLOADS: dict[str, tuple[str, str]] = {
    "x86_64": (
        "https://github.com/docker/compose/releases/download/v5.5.1/docker-compose-linux-x86_64",
        "db1889184726840f75c4f9c001048430d4f25b3be3cb084d3ddd762bc0aed576",
    ),
    "aarch64": (
        "https://github.com/docker/compose/releases/download/v5.5.1/docker-compose-linux-aarch64",
        "732e3a84c1a0f67256ce80bc2598a24546b10ca05f9faa97efceb1171ece2ef7",
    ),
}
"""Machine -> (URL, sha256), copied from the release's own `.sha256` files (2026-10-10)."""

UPDATE_COMPOSE_LABEL = "Update Docker Compose"

UPDATE_COMPOSE_QUESTION = (
    "This computer's Docker Compose is {have}, too old for Yu'lon. Download Docker Compose "
    "{new} from Docker's own releases on GitHub (about 30 MB), check it against its published "
    "checksum, and put it at {path}? Docker uses that copy first, it needs no administrator "
    "password, and a SteamOS update leaves it in place. Nothing else is changed."
)


def compose_update_offered(
    *, wsl_distro: str | None = None, system: str | None = None, machine: str | None = None
) -> bool:
    """Whether `update_compose()` can put a Compose in place here (T658).

    Linux only, run where the server runs (not across into a WSL distro from
    Windows), and only for a machine Docker publishes a static binary for.
    """
    here = system if system is not None else sys.platform
    arch = machine if machine is not None else _machine()
    return here.startswith("linux") and wsl_distro is None and arch in COMPOSE_DOWNLOADS


def _machine() -> str:
    """This computer's machine name as Linux spells it (`x86_64`, `aarch64`)."""
    import platform as stdlib_platform  # this module's own name shadows it only as `yulon.platform`

    return stdlib_platform.machine()


class ComposeUpdateError(RuntimeError):
    """`update_compose()` could not put a working Compose in place; nothing was replaced."""


COMPOSE_DOWNLOAD_CAP_BYTES = 200 * 1024 * 1024
"""The most `update_compose()` reads: the 5.5.1 binary is 31 MB; anything past this is not it."""


def _download_capped(
    url: str,
    dest: Path,
    *,
    cap: int = COMPOSE_DOWNLOAD_CAP_BYTES,
    open_url: UrlOpener | None = None,
) -> Path:
    """Stream `url` into `dest` over a verified HTTPS connection, stopping past `cap` bytes (T658).

    No resume: a partial file is deleted by the caller, never continued. A
    redirect off HTTPS, a body longer than `cap` (said or sent) and a body
    shorter than the server said are each a `DownloadError`.
    """
    request = urllib.request.Request(url, headers={"User-Agent": "yulon"})
    with closing((open_url if open_url is not None else _open_url)(request)) as resp:
        final = resp.geturl()
        if not final.startswith("https://"):
            raise DownloadError(f"{url} redirected to {final}, which is not HTTPS")
        expected = _expected_total(resp)
        if expected is not None and expected > cap:
            raise DownloadError(f"{url} is {expected} bytes, more than the {cap} allowed")
        written = 0
        with dest.open("wb") as out:
            while chunk := resp.read(_DOWNLOAD_CHUNK_BYTES):
                written += len(chunk)
                if written > cap:
                    raise DownloadError(f"{url} sent more than the {cap} bytes allowed")
                out.write(chunk)
    if expected is not None and written != expected:
        raise DownloadError(f"{url}: transfer ended at {written} of {expected} bytes")
    return dest


def update_compose(
    *,
    dest: Path | None = None,
    machine: str | None = None,
    download: Callable[[str, Path], Path] | None = None,
    version: Callable[[], tuple[int, int, int] | None] | None = None,
) -> Iterator[str]:
    """Put Docker's static Compose `COMPOSE_DOWNLOAD_VERSION` at the user's plugin path (T658).

    Downloaded beside the destination (at most `COMPOSE_DOWNLOAD_CAP_BYTES`),
    checked against the pinned sha256, made executable, and renamed over the old
    plugin, which is first renamed aside. If `docker compose version` then does
    not answer a version Yu'lon can run, the old plugin is put back. Every
    failure -- the network, the checksum, a folder that refuses a write -- is a
    `ComposeUpdateError` with a plain sentence, and leaves the old plugin as it was.
    """
    arch = machine if machine is not None else _machine()
    if arch not in COMPOSE_DOWNLOADS:
        raise ComposeUpdateError(
            f"Docker publishes no Compose for this kind of computer ({arch}), so nothing was "
            "downloaded."
        )
    url, sha256 = COMPOSE_DOWNLOADS[arch]
    target = dest if dest is not None else users_compose_plugin_path()
    fresh = target.with_name(".docker-compose.yulon-download")
    aside = target.with_name(".docker-compose.yulon-old")
    folder = target.parent

    def unwritable(exc: OSError) -> ComposeUpdateError:
        return ComposeUpdateError(
            f"Yu'lon could not write Docker Compose into {folder} ({exc.strerror or exc}), so "
            "nothing was replaced. That folder needs to be writable by you."
        )

    try:
        folder.mkdir(parents=True, exist_ok=True)
        fresh.unlink(missing_ok=True)
    except OSError as exc:
        raise unwritable(exc) from exc
    yield f"Downloading Docker Compose {COMPOSE_DOWNLOAD_VERSION} from {url}"
    try:
        (download if download is not None else _download_capped)(url, fresh)
        got = hashlib.sha256(fresh.read_bytes()).hexdigest()
    except OSError as exc:
        fresh.unlink(missing_ok=True)
        raise ComposeUpdateError(
            f"Docker Compose could not be downloaded, so nothing was replaced: {exc}"
        ) from exc
    if got != sha256:
        fresh.unlink(missing_ok=True)
        raise ComposeUpdateError(
            "The downloaded Docker Compose did not match its published checksum, so it was "
            "deleted and nothing was replaced."
        )
    yield "It matches its published checksum."
    had_one = target.exists()
    try:
        fresh.chmod(0o755)
        if had_one:
            os.replace(target, aside)
        os.replace(fresh, target)
    except OSError as exc:
        fresh.unlink(missing_ok=True)
        _put_back(aside, target, had_one)
        raise unwritable(exc) from exc
    yield f"Put it at {target}."
    now = (version if version is not None else compose_version)()
    if now is None or compose_too_old(now):
        said = ".".join(str(part) for part in now) if now else "nothing Yu'lon can read"
        _put_back(aside, target, had_one)
        raise ComposeUpdateError(
            f"Docker Compose still answered {said} with the new one in place, so Docker is not "
            f"using {target} (its DOCKER_CONFIG may point somewhere else). The old one was put "
            "back."
        )
    if had_one:
        aside.unlink(missing_ok=True)
    yield f"Docker Compose now answers {'.'.join(str(part) for part in now)}."


def _put_back(aside: Path, target: Path, had_one: bool) -> None:
    """Undo `update_compose()`'s rename: the old plugin back, or no plugin where there was none."""
    try:
        if had_one and aside.exists():
            os.replace(aside, target)
        elif not had_one:
            target.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning(f"could not put the old Docker Compose back at {target}: {exc}")


def compose_too_old_sentence(
    version: tuple[int, int, int], *, linux: bool, offer: bool, asked_at_install: bool = False
) -> str:
    """What a player reads when this machine's Compose is older than Yu'lon can run (T658).

    One sentence for the preflight row, the Start refusal and Repair. Where
    `update_compose()` can run (`offer`) it points at that, and never at
    `pacman`: on a Steam Deck the system image is read-only and a copy in the
    user's own plugin folder would stay in front of anything a package put there.
    """
    have = ".".join(str(part) for part in version)
    need = ".".join(str(part) for part in COMPOSE_OLDEST_WORKING)
    said = (
        f"This computer's Docker Compose is {have}, and Yu'lon needs {need} or newer: older "
        "ones stop with “no such service” when one part of a server is started on its "
        "own, so this server's database import and Start cannot work. Nothing was started. "
    )
    if not linux:
        return said + "Update Docker Desktop, which brings a current Docker Compose, and try again."
    if offer:
        how = "Install asks whether to" if asked_at_install else f"Press **{UPDATE_COMPOSE_LABEL}**"
        return said + (
            f"{how}: Yu'lon downloads Docker Compose {COMPOSE_DOWNLOAD_VERSION} from Docker's own "
            "releases, checks it, and puts it where Docker looks first."
        )
    return said + (
        "Install a newer Docker Compose. On Arch:\nsudo pacman -S docker-compose\n"
        "On Debian or Ubuntu:\nsudo apt install docker-compose-v2\n"
        f"Then check it, and try again; it must say {need} or newer:\ndocker compose version"
    )


def compose_ready(run: RunCmd | None = None, *, timeout: float = _DOCKER_PROBE_SECONDS) -> bool:
    """True if `docker compose version` succeeds — the PLUGIN, not the daemon.

    A separate question from `docker_ready()`, and it has to be, because
    `docker info` answers happily on a machine that cannot run a single one of
    this app's builds. Yu'lon drives every build and every start through
    `docker compose`; without the v2 plugin that word is not a command, the
    `-f` after it falls through to `docker` itself, and the user is shown
    Docker's top-level usage text (T56, from a Steam Deck whose owner installed
    the engine by hand):

        the build failed (exit 125). Its last words were:
        unknown shorthand flag: 'f' in -f / Usage: docker [OPTIONS] COMMAND

    `docker-compose` with a hyphen is NOT what is asked for. That is Compose v1,
    a different program, and this app does not invoke it.

    Bounded and shaped exactly like `docker_ready()` above — same candidate
    list, same shared budget, same "cannot start it at all is not an answer".
    """
    # `_DefaultRunner()`, not `runner.run`: `_bounded()` only bounds a runner of
    # ours (`do.bounded(seconds) if isinstance(do, _DefaultRunner) else do`), so
    # the plain function passes through UNBOUNDED and the advertised deadline
    # never reaches the subprocess. This probe claimed to be "shaped exactly like
    # docker_ready()" while differing in the one line that made it safe, and a
    # hung Docker CLI would have stalled the whole preflight (review, 2026-09-13).
    do = run if run is not None else _DefaultRunner(follow_target=True)
    deadline = time.monotonic() + timeout
    for program in docker_programs():
        left = deadline - time.monotonic()
        if left <= 0.0:
            logger.debug(f"{timeout}s of compose probe spent before {program} was tried")
            return False
        try:
            if _bounded(do, left)([program, "compose", "version"]).returncode == 0:
                return True
        except OSError as exc:
            logger.debug(f"could not start {program}: {exc}")
    return False


# ------------------------------------------------------- the docker group ask
# Joining the `docker` group is the one thing provisioning does that changes
# what the machine can be made to do: membership is root-equivalent, because
# `docker run -v /:/mnt --rm -it alpine chroot /mnt sh` edits any file on the
# host. The roadmap's Phase 6 preamble makes it a consented step on every
# install path. It was not one here until 2026-08-24: `_ensure_docker_linux()`
# ran it under `sudo -n` among the package steps, so on any passwordless-sudo
# box — which is both of this project's own Linux test VMs — the launcher
# granted itself root before the installer script got as far as its own polite
# question, and that question then found the user already a member and never
# asked. Proven in a throwaway ubuntu:24.04 container: `dad` went from groups
# `['dad']` to `['dad', 'docker']` with nobody asked.

DOCKER_GROUP_QUESTION = (
    "Yu'lon can add '{user}' to the docker group, so it can use Docker without asking "
    "for your password every time.\n"
    "\n"
    "Heads up: membership in the docker group is effectively full root access on this "
    "machine. A docker user can, for example, mount your entire disk inside a container "
    "and change any file.\n"
    "\n"
    "If you say yes: you'll need to log out and back in once before it takes effect, "
    "then click Install again.\n"
    "If you say no: Docker Engine is still set up as you agreed, but Yu'lon runs docker "
    "directly (never through sudo), so it cannot install or manage a server here until you join "
    "the group yourself: sudo usermod -aG docker {user}, then log out and back in.\n"
    "\n"
    "Yu'lon never creates passwordless sudo rules and never changes the docker socket's "
    "permissions.\n"
    "\n"
    "Add '{user}' to the docker group (grants root-equivalent access)? (y/n): "
)
"""The consent question, whose last line matches the six bash scripts' wording.

The `(y/n)` is load-bearing twice over. `ui.widgets.prompt.is_secret()` reads
it to leave the answer field unmasked — without it the consent answer arrives
as a password box — and it is the same token the installers' own
`docker_group_consent()` prints, so a user who meets both questions meets one
question asked the same way. `test_prompt.py` pins the first of those.
"""

DOCKER_START_QUESTION = (
    "Docker Engine is installed on this computer but is not answering (it is stopped, or "
    "this account may not use it yet), and your servers need it.\n"
    "\n"
    "Yu'lon can start it now. This runs as root (administrator) and does only this:\n"
    "\n"
    "{commands}\n"
    "\n"
    "It installs and removes nothing.\n"
    "\n"
    "Start Docker Engine now? (y/n): "
)
"""Asked before the first root command, on passwordless sudo too (T700)."""

DOCKER_USER_START_QUESTION = (
    "{label} is installed on this computer but is not running, and your servers need it.\n"
    "\n"
    "Yu'lon can start it now with this command, which runs as you and installs nothing:\n"
    "\n"
    "{commands}\n"
    "\n"
    "Start {label} now? (y/n): "
)

DOCKER_INSTALL_QUESTION = (
    "Docker Engine is not installed on this computer, and your servers run on it.\n"
    "\n"
    "Yu'lon can install it now. This runs as root (administrator), installs {packages}, and "
    "starts the Docker service. These are the commands:\n"
    "\n"
    "{commands}\n"
    "\n"
    "Install Docker Engine now? (y/n): "
)
"""Asked once, before any privileged command, naming exactly what will run (T700).

Only ever put to a machine with no Docker on it at all: an installed but stopped
engine gets `DOCKER_START_QUESTION`, and another engine is never installed over it.
The `(y/n)` ending is what `ui.widgets.prompt.is_secret()` reads to leave the answer
unmasked.
"""

DOCKER_OTHER_ENGINE_STEP = (
    "Docker is installed on this computer but is not answering. Yu'lon does not install "
    "another copy over it. Start Docker (or fix it), then press Install again."
)

DOCKER_IMAGE_BASED_STEP = (
    "This is an image-based system (rpm-ostree, such as Bazzite) and it has no Docker. It has "
    "Podman, which Yu'lon does not use, and the usual Docker setup does not apply here, so "
    "nothing was run. Bazzite-DX ships Docker already (switch to it with ujust). Otherwise "
    "layer Docker with rpm-ostree, reboot, then start Yu'lon again and press Install."
)

DOCKER_NO_ASKER_STEP = (
    "Yu'lon needs your yes before it runs anything as root, and there was nobody to ask. "
    "To do it yourself, run these in a terminal, then press Install again:\n{commands}"
)

DOCKER_DECLINED_STEP = (
    "You said no, so nothing was run. To do it yourself, run these in a terminal, then press "
    "Install again:\n{commands}"
)

DOCKER_GROUP_DECLINED_STEP = (
    "You said no to joining the docker group, so Yu'lon cannot use Docker on this machine "
    "yet. To change your mind later: sudo usermod -aG docker {user}, then log out and back in."
)
"""What declining costs. It used to add "Docker Engine is installed" — unconditionally.

That is a claim about a command that may not have run: on a box where `sudo -n`
has no ticket, every package step lands in `skipped` and the report then
contradicted itself inside one tuple, promising an installed engine two lines
under "Some steps needed a password". The engine's fate is reported by the
steps themselves, which is the only place that knows it (review, 2026-08-24).
"""

DOCKER_GROUP_JOIN_FAILED_STEP = (
    "You said yes, but adding {user} to the docker group did not work — see the step above for "
    "why. Until it does, Yu'lon cannot use Docker here. To do it yourself: "
    "sudo usermod -aG docker {user}, then log out and back in."
)
"""Consent is not the same event as the join succeeding, and the report must not merge them.

`usermod` runs under `sudo -n` exactly like the package steps, and fails for
the same reasons: no cached ticket by the time it runs, a sudoers rule scoped
to `apt-get` but not `usermod`, or no `docker` group because the engine install
itself failed. The old code printed "log out and back in, then click Install
again" on the strength of the ANSWER, so a user whose join had failed was told
to log out, log back in, click Install, and meet the identical failure with no
explanation (review, 2026-08-24).
"""

DOCKER_GROUP_JOIN_BLOCKED_STEP = (
    "You said yes, but there is no docker group to add {user} to yet: an earlier step failed "
    "and the group is created by the package it never installed. This is the same problem, not "
    "a second one — fix the first failure above and the join goes with it."
)
"""The join failed as a CONSEQUENCE, so it is reported as one and gives no instruction.

`DOCKER_GROUP_JOIN_FAILED_STEP` ends in "To do it yourself: sudo usermod -aG
docker {user}" — which is the right advice when `usermod` is the only thing
that failed, and is advice that cannot possibly work when it is not. A Steam
Deck whose keyring was never initialised installed no package, so it had no
`docker.service` and no `docker` group, and the one actionable line we printed
was `sudo usermod -aG docker deck`: it fails again, identically, for the same
root cause (T57, from a 0.8.65-Public report, 2026-09-13). Which of the two
sentences is used is decided by `_ensure_docker_linux()` from the position of
the `usermod` skip in the list, not from the fact that it failed.
"""

DOCKER_GROUP_UNASKED_STEP = (
    "Skipped joining the docker group: it grants root-equivalent access, and with nobody to "
    "ask Yu'lon never makes that change. To do it yourself: sudo usermod -aG docker {user}, "
    "then log out and back in."
)

DOCKER_GROUP_RELOGIN_STEP = (
    "Restart Yu'lon so {user} can use Docker without sudo, then click Install again. "
    "Log out and back in if a restart is not enough."
)
"""Shown only where it is true: after a join that ran, or for an existing member.

It used to be unconditional, which made it advice on the two paths where no
group change had happened at all. The second half of the sentence is not
padding either: `usermod` does not change a running process's supplementary
groups, so `docker_ready()` stays false for the rest of this run even when the
answer was yes. Saying otherwise would promise an install that cannot start.
"""


DOCKER_SETUP_FIRST_FAILURE_STEP = "Start here, with the first step that failed — {cause}"
"""The remedy belongs to the FIRST failure in a chain, never to the last.

The general form of T57, and it is not SteamOS-specific: when provisioning
reports "Some steps did not run" with three entries, the second and third
usually failed BECAUSE of the first, and advice aimed at the last one sends the
user to a command that fails again for the cause nobody named. `usermod` cannot
add anybody to a group that the package which was never installed would have
created.
"""

_PACMAN_KEYRING_CAUSE = (
    "this machine's package keyring was never set up, so pacman refuses every signed package "
    "and nothing after it had a docker service or a docker group to work with."
)
"""The Steam Deck case from T57's report, and the only remedy here that is not generic.

Sourced from this repo's own SteamOS scripts rather than from a guess:
`archive/guides/Steam-Update-Fix/fix-after-update.sh` and
`archive/guides/Maplestory/install-maplestory.sh` both rebuild the keyring with
`pacman-key --init` followed by `--populate archlinux` and `--populate holo`.
Nothing beyond those two commands is claimed: reinstalling the keyring by
deleting `/etc/pacman.d/gnupg`, which both scripts also do, is destructive and
is not advice to hand a user who told us they are "terrible with linux".

The read-only root filesystem is a SteamOS fact, not an Arch one, so the
sentence that mentions it is added only when `is_steamos()` said yes —
`steamos-readonly` is not a command on the other pacman distros, and naming it
there would be the same defect in a new place.
"""

_STEAMOS_READONLY_CAUSE = (
    " On SteamOS the system files are read-only until you unlock them (SteamOS re-locks "
    "itself on the next update), so this comes first:\n"
    "sudo steamos-readonly disable"
)

_PACMAN_KEYRING_FIX = (
    "\nThen run these two, in order, and press Install again:\n"
    "sudo pacman-key --init\n"
    "sudo pacman-key --populate archlinux holo"
)

_KEYRING_WORDS = ("keyring", "pacman-key", "required key", "signature from")
"""What pacman says when the keyring is the cause; `_run_steps()` keeps its stderr verbatim."""


def _step_command(step: str) -> str:
    """The command a `skipped` entry is about, without its reason."""
    return step.split(":", 1)[0].strip()


def docker_setup_remedy(steps: str | Sequence[str], *, steamos: bool) -> str:
    """Plain words for why the failed steps stopped, and what to run.

    `steps` is one or more entries of `ProvisionReport.skipped`, which `_run_steps()`
    writes as `"<command>: <why>"`. Everything before the first colon is the
    command as it was shown; commands here are argv lists of package managers
    and never contain one.

    Only the pacman keyring gets a named cause, because it is the only one this
    project has a real capture of (T57) and a source for. Every other failure
    is reported as itself with its own command to run in a terminal, which is
    honest and is still an enormous improvement on advice for a step three
    links further down the chain. When several steps failed, every one is
    named in order, so running just the first no longer leaves the chain
    broken (follow-up to T799: the first command ran clean and the next one
    failed the same way, which read as the fix not working).
    """
    first = steps if isinstance(steps, str) else steps[0]
    command = _step_command(first)
    if command.startswith("pacman ") and any(w in first.lower() for w in _KEYRING_WORDS):
        cause = (
            _PACMAN_KEYRING_CAUSE
            + (_STEAMOS_READONLY_CAUSE if steamos else "")
            + _PACMAN_KEYRING_FIX
        )
        return DOCKER_SETUP_FIRST_FAILURE_STEP.format(cause=cause)
    if isinstance(steps, str):
        steps = [steps]
    commands = [_step_command(s) for s in steps]
    if len(commands) == 1:
        cause = (
            f"{commands[0]} did not run, and the steps after it needed what it would have "
            "installed. Run it in a terminal and it will say what stopped it, "
            "then press Install again:\n"
            f"sudo {commands[0]}"
        )
        return DOCKER_SETUP_FIRST_FAILURE_STEP.format(cause=cause)
    run = "\n".join(f"sudo {command}" for command in commands)
    cause = (
        f"{commands[0]} did not run, and the steps after it needed what it would have "
        "installed. Run these in a terminal, in order — each one says what stopped it — "
        "then press Install again:\n"
        f"{run}"
    )
    return DOCKER_SETUP_FIRST_FAILURE_STEP.format(cause=cause)


def explicit_yes(reply: str | None) -> bool:
    """`_explicit_yes()` for a question asked outside this module (T658)."""
    return _explicit_yes(reply)


def _explicit_yes(reply: str | None) -> bool:
    """Only a deliberate yes is consent. A dismissed dialog is not.

    The same reading the bash engine's rule table applied to the installers'
    version of this question, deliberately written the same way here and kept
    after 7.2 deleted that table: silence, an empty string and a closed dialog
    all mean no, because refusing a privilege change is recoverable and visible
    while granting one by accident is neither.
    """
    return reply is not None and reply.strip().lower() in ("y", "yes")


def _docker_group_member(do: RunCmd, user: str) -> bool:
    """Is `user` already in the `docker` group? False when it cannot be asked.

    Exact token match, not a substring: a machine with a `dockerd` or
    `docker-users` group must not read as a member and skip the question.

    Unreadable answers False, so an unaskable machine is asked rather than
    assumed — the safe direction, since the cost of a redundant question is a
    click and the cost of a wrong skip is a silent escalation. `id` needs no
    privilege, so this never goes through sudo.
    """
    try:
        proc = do(["id", "-nG", user])
    except OSError as exc:
        logger.info(f"could not read {user}'s groups: {exc}")
        return False
    if proc.returncode != 0:
        return False
    return "docker" in proc.stdout.split()


REGROUP_ENV = "YULON_REGROUP"
"""Set on a process that is already the product of a docker-group re-exec.

Read by `docker_group_reexec()` before anything else, and the only thing between
a machine where `sg` runs but does not deliver the group and an unbounded exec
loop. A marker rather than a counter, because one re-exec either works or is
never going to.
"""


def _process_group_names(gids: Iterable[int]) -> set[str]:
    """Names for the gids THIS PROCESS carries; a gid with no group row is skipped.

    Imported dynamically for the reason `_linux_user()` spells out at length:
    `grp` is POSIX-only and this file is type-checked for Windows as well.

    A gid with no `/etc/group` entry is not an error and must not raise. A group
    deleted while a session was open leaves exactly that, and this runs on every
    start, so the one machine in that state would fail to launch at all.
    """
    grp = importlib.import_module("grp")
    names: set[str] = set()
    for gid in gids:
        try:
            names.add(str(grp.getgrgid(gid).gr_name))
        except KeyError:
            continue
    return names


def docker_group_reexec(
    *,
    run: RunCmd | None = None,
    which: Callable[[str], str | None] | None = None,
    orig_argv: list[str] | None = None,
    environ: Mapping[str, str] | None = None,
    getgroups: Callable[[], list[int]] | None = None,
    platform_id: Callable[[], PlatformId] = detect,
) -> list[str] | None:
    """The argv that restarts this process holding the docker group, or None.

    A user just added to the `docker` group cannot use Docker from the session
    that was already open, because supplementary groups are process
    CREDENTIALS: set once, by PAM at login, and nothing propagates a later
    `usermod` into a process that is already running. Every message in this
    module answered that with "log out and back in".

    It does not need a logout. `sg` is setgid-root and calls `setgroups()`, so a
    process it starts is built from the group DATABASE rather than from
    inherited credentials -- and the database is current the moment `usermod`
    returns.

    Measured on `yulon-ubuntu`, 2026-09-02, sampling both facts once a second
    from a single process across a `usermod` that ran at t=5: `os.getgroups()`
    did not contain the new group in ANY of the eighteen samples after the join,
    while `id -nG <user>` contained it from t=6 onward. That gap is this
    function's predicate, and it is why the two sides are read from two
    different places instead of from one convenient one.

    Returns None -- "nothing to regain, carry on" -- on every path but the one
    it exists for, cheapest test first:

    * **not Linux.** Windows needs a REBOOT, not a re-exec: `wsl --install`
      turns on optional features that load at boot, which
      `_ensure_docker_windows()` already reports as `reboot_required`. macOS has
      no docker group at all.
    * **already re-executed**, per `REGROUP_ENV`.
    * **no `sg` on PATH.** It ships in `passwd`/`shadow-utils` on every distro
      this project targets, but a stripped container image can be without it.
    * **this process already HAS the group** -- the common case by a wide
      margin, and the reason the whole check is cheap enough to run every start.
    * **the database does not have it either**, so no join has happened and a
      re-exec would gain nothing. `ensure_docker()` owns that case.

    `sys.orig_argv` rather than a reconstruction from `sys.argv`: it is the
    literal command line this interpreter was started with, so `-m yulon.x`
    comes back as `-m yulon.x` rather than as a path to a file inside a package,
    and a frozen build comes back as the app binary. It can hold a RELATIVE
    interpreter path (measured: `['.venv/bin/python', '-c', ...]`), which is
    correct here only because `sg` does not change directory -- if that ever
    stops being true this must resolve argv[0] first.

    `sg` takes ONE command string, so the argv is joined with `shlex.join`. That
    is the single quoting site in this design, and it is the reason the design
    is a re-exec at all: the alternative considered was wrapping every docker
    subcommand in `sg` instead, which would have routed argv carrying the
    database password through a shell on every call rather than once through a
    command line that carries no secret.
    """
    if platform_id() != "linux":
        return None
    env = os.environ if environ is None else environ
    if env.get(REGROUP_ENV):
        return None
    # Root already reaches the docker socket; there is nothing to regain, and
    # asking would compare two different accounts. `_linux_user(None)` returns
    # `$SUDO_USER` when euid is 0, so under `sudo` the database half of the
    # predicate is about the invoking user while `os.getgroups()` is about root
    # -- both answer yes, the predicate is permanently true, and a GUI that
    # gates on it offers a pointless restart for every unrelated install
    # failure (review, 2026-09-02).
    geteuid = getattr(os, "geteuid", None)
    if geteuid is not None and geteuid() == 0:
        return None
    find = _which if which is None else which
    sg = find("sg")
    if sg is None:
        logger.info("no `sg` on PATH; the docker group cannot be picked up without a logout")
        return None
    if getgroups is not None:
        gids = list(getgroups())
    else:
        # `getattr`, the same shape `container_user_args()` uses for `os.getuid`:
        # `os.getgroups` is POSIX-only and this file is type-checked for Windows
        # too, where the direct call is `Module has no attribute "getgroups"`.
        # Caught by CI's `mypy --platform win32` pass and by nothing else -- the
        # Linux run, the test suite and `ruff` were all green on it.
        #
        # Reachable only on a host that says it is Linux and has no
        # `os.getgroups`, which is the same impossible-but-checked case the
        # `--user` builder guards. Refusing is the safe direction: without the
        # gids there is no way to tell "already has the group" from "does not",
        # and guessing the second restarts a launcher that had nothing to gain.
        read = getattr(os, "getgroups", None)
        if read is None:
            logger.warning("this host says it is linux but has no os.getgroups; not restarting")
            return None
        gids = list(read())
    if "docker" in _process_group_names(gids):
        return None
    do: RunCmd = run if run is not None else (lambda argv: runner.run(argv, timeout=5.0))
    if not _docker_group_member(do, _linux_user(None)):
        return None
    command = list(sys.orig_argv) if orig_argv is None else list(orig_argv)
    if not command:
        # `sys.orig_argv` is never empty on a real interpreter; an injected one
        # can be, and `sg docker -c ""` would exit 0 having started nothing,
        # which reads from the outside exactly like a launcher that vanished.
        return None
    return [sg, "docker", "-c", shlex.join(command)]


def restart_under_docker_group(reexec: Callable[[], list[str] | None] | None = None) -> bool:
    """Replace this process with one holding the docker group. Does not return on success.

    False means nothing was done and the caller carries on: either there was
    nothing to regain (`docker_group_reexec()` said None) or the exec itself
    failed. Neither is fatal — without the group the install refuses with a
    sentence that says what to do, which is exactly where this user stood before
    any of this existed.

    The marker goes in BEFORE `os.execv`, not after. `execv` does not return, so
    a marker set afterwards is a marker never set at all, and the machine where
    `sg` runs without delivering the group gets a process that replaces itself
    forever and never draws a window. It is removed again if the exec raises, so
    nothing downstream reads a re-exec that did not happen.
    """
    argv = (docker_group_reexec if reexec is None else reexec)()
    if argv is None:
        return False
    logger.info("restarting under `sg docker` to pick up the docker group")
    os.environ[REGROUP_ENV] = "1"
    try:
        os.execv(argv[0], argv)
    except OSError as exc:
        os.environ.pop(REGROUP_ENV, None)
        logger.warning(f"could not restart under `sg docker`: {exc}")
    return False


def linux_package_manager(
    which: Callable[[str], str | None] | None = None,
) -> PackageManager | None:
    """Which package manager this Linux has (pacman → Arch/SteamOS, apt, dnf, zypper)."""
    find = which if which is not None else _which
    if find("pacman"):
        return "pacman"
    if find("apt-get"):
        return "apt"
    if find("dnf"):
        return "dnf"
    if find("zypper"):
        return "zypper"
    return None


def docker_engine_commands(pm: PackageManager, *, steamos: bool) -> list[list[str]]:
    """The (sudo-less) commands that install + enable Docker Engine via `pm`.

    **The docker-group join is deliberately not in this list**, and putting it
    back is not a one-line append: it would need `user` again, which is why the
    parameter is gone. The argv that grants root-equivalent access is built in
    exactly one place — inside `_ensure_docker_linux()`'s consent branch — so
    there is no second construction site that a gate could be added to and then
    forgotten. It lived here, ungated, from 5.1 until 2026-08-24.
    """
    install: list[list[str]]
    if pm == "pacman":
        # docker-buildx too: the Arch script that passed the gate installed it by
        # hand, and `compose build` needs BuildKit same as every other manager here.
        install = [["pacman", "-Sy", "--noconfirm", "docker", "docker-compose", "docker-buildx"]]
        if steamos:
            install = [["steamos-readonly", "disable"], *install, ["steamos-readonly", "enable"]]
    elif pm == "apt":
        install = [
            ["apt-get", "update"],
            # docker-buildx too: `docker.io` ships no BuildKit plugin and the server
            # images are built with `compose up --build` (live gate, Ubuntu 24.04).
            ["apt-get", "install", "-y", "docker.io", "docker-compose-v2", "docker-buildx"],
        ]
    elif pm == "dnf":
        # docker-buildx, and the reason is which REPO the other two packages
        # come from, not which distro this is. `moby-engine` and
        # `docker-compose` above are Fedora's own builds, so the BuildKit
        # plugin beside them is Fedora's too, and Fedora names it
        # `docker-buildx`. Measured on Fedora 44 (repos: fedora, updates),
        # 2026-08-31:
        #     dnf repoquery docker-buildx        -> 0.31.1, 0.36.1
        #     dnf repoquery docker-buildx-plugin -> nothing
        #     dnf provides */docker-buildx-plugin -> No matches found
        # `docker-buildx-plugin` IS the right name in the other package
        # world: Docker's own repo, where the engine is `docker-ce`. BOTH of
        # install-wow-wotlk-fedora.sh's branches install it — Bazzite by
        # layering it with rpm-ostree (:870) and plain Fedora with dnf (:879)
        # — and both work because the script ADDS Docker's CE repo first.
        # So it is not dnf-versus-rpm-ostree that decides the name; it is
        # which repo the engine came from. This command takes `moby-engine`
        # from Fedora's own repos and must stay in that world: against them,
        # `dnf install docker-buildx-plugin` fails outright and takes the
        # whole provision with it.
        install = [["dnf", "-y", "install", "moby-engine", "docker-compose", "docker-buildx"]]
    else:
        install = [["zypper", "--non-interactive", "install", "docker", "docker-compose"]]
    return [*install, ["systemctl", "enable", "--now", "docker"]]


def docker_rootless_commands(pm: PackageManager, *, steamos: bool) -> list[list[str]]:
    """The (sudo-less) package commands that install Docker Rootless prerequisites via `pm`.

    Never enables the rootful system `docker.service` and never joins the
    `docker` group: the daemon runs per-user via `dockerd-rootless.sh` under
    `systemctl --user`. On Debian/Ubuntu (`apt`), `docker.io`'s package script
    auto-starts the system service on first install, so `systemctl disable --now`
    stops that idle root daemon immediately afterwards when setting up a clean
    machine. Every package name stays inside each distro's own repository world
    (Fedora `moby-engine` + `slirp4netns` + `fuse-overlayfs` + `shadow-utils`;
    Arch/SteamOS `docker` + `rootlesskit` + `slirp4netns` + `fuse-overlayfs`).
    """
    install: list[list[str]]
    if pm == "pacman":
        install = [
            [
                "pacman",
                "-Sy",
                "--noconfirm",
                "docker",
                "docker-compose",
                "docker-buildx",
                "rootlesskit",
                "slirp4netns",
                "fuse-overlayfs",
            ]
        ]
        if steamos:
            install = [["steamos-readonly", "disable"], *install, ["steamos-readonly", "enable"]]
        return install
    if pm == "apt":
        return [
            ["apt-get", "update"],
            [
                "apt-get",
                "install",
                "-y",
                "docker.io",
                "docker-compose-v2",
                "docker-buildx",
                "uidmap",
                "slirp4netns",
                "dbus-user-session",
                "fuse-overlayfs",
            ],
            ["systemctl", "disable", "--now", "docker.service", "docker.socket"],
        ]
    if pm == "dnf":
        return [
            [
                "dnf",
                "-y",
                "install",
                "moby-engine",
                "docker-compose",
                "docker-buildx",
                "slirp4netns",
                "fuse-overlayfs",
                "shadow-utils",
            ]
        ]
    return [
        [
            "zypper",
            "--non-interactive",
            "install",
            "docker",
            "docker-compose",
            "slirp4netns",
            "fuse-overlayfs",
            "shadow",
        ]
    ]


MIN_SUBID_COUNT = 65536
"""Minimum subordinate UID/GID span Docker Rootless requires (`newuidmap`/`newgidmap`)."""

SUBID_DEFAULT_START = 100000


@dataclass(frozen=True)
class SubidAllocation:
    """Result of inspecting `/etc/subuid` and `/etc/subgid` for `user`.

    `satisfied`: True when both files already grant `user` >= 65536 subordinate IDs.
    `ambiguous_reason`: Non-empty when an existing partial/small mapping is present;
      Yu'lon never overwrites or shifts an existing mapping because rootless storage
      layers depend on the original subordinate range.
    `command`: The `usermod` argv to allocate a fresh non-overlapping range when
      neither file has an entry for `user` yet.
    """

    satisfied: bool
    command: list[str] | None = None
    ambiguous_reason: str = ""


def _parse_subid_file(path: Path) -> tuple[list[tuple[str, int, int]], bool]:
    """Return `(rows, readable)` for `/etc/subuid` or `/etc/subgid` (missing is empty+readable)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [], True
    except OSError as exc:
        logger.info(f"could not read {path}: {exc}")
        return [], False
    rows: list[tuple[str, int, int]] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split(":")
        if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
            continue
        rows.append((parts[0].strip(), int(parts[1]), int(parts[2])))
    return rows, True


def subid_allocation(
    user: str,
    *,
    uid: int | None = None,
    subuid_path: Path = Path("/etc/subuid"),
    subgid_path: Path = Path("/etc/subgid"),
) -> SubidAllocation:
    """Inspect `/etc/subuid` and `/etc/subgid` for `user` without mutating existing ranges."""
    identities = {user}
    if uid is not None:
        identities.add(str(uid))
    subuids, uid_ok = _parse_subid_file(subuid_path)
    subgids, gid_ok = _parse_subid_file(subgid_path)
    if not uid_ok or not gid_ok:
        return SubidAllocation(
            satisfied=False,
            ambiguous_reason=(
                "Yu'lon could not read /etc/subuid or /etc/subgid to check subordinate IDs, "
                "so it left them untouched."
            ),
        )
    user_uids = [(start, count) for who, start, count in subuids if who in identities]
    user_gids = [(start, count) for who, start, count in subgids if who in identities]
    has_uid = any(count >= MIN_SUBID_COUNT for _, count in user_uids)
    has_gid = any(count >= MIN_SUBID_COUNT for _, count in user_gids)
    if has_uid and has_gid:
        return SubidAllocation(satisfied=True)
    if user_uids or user_gids:
        return SubidAllocation(
            satisfied=False,
            ambiguous_reason=(
                f"Account '{user}' has a partial or undersized subordinate UID/GID mapping in "
                "/etc/subuid or /etc/subgid (Docker Rootless needs at least 65,536 IDs). "
                "Yu'lon left the existing mapping untouched so no container files lose their "
                "ownership."
            ),
        )
    highest_end = SUBID_DEFAULT_START
    for _who, start, count in (*subuids, *subgids):
        end = start + count
        if end > highest_end:
            # Align up to a 65536 boundary above every existing allocation.
            rem = end % MIN_SUBID_COUNT
            highest_end = end if rem == 0 else end + (MIN_SUBID_COUNT - rem)
    span = f"{highest_end}-{highest_end + MIN_SUBID_COUNT - 1}"
    return SubidAllocation(
        satisfied=False,
        command=["usermod", "--add-subuids", span, "--add-subgids", span, user],
    )


_APPARMOR_USERNS_SYSCTL = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
_APPARMOR_ROOTLESSKIT_PROFILES = (
    Path("/etc/apparmor.d/usr.bin.rootlesskit"),
    Path("/etc/apparmor.d/rootlesskit"),
)


def apparmor_restricts_rootlesskit(
    *,
    sysctl_path: Path = _APPARMOR_USERNS_SYSCTL,
    profiles: Sequence[Path] = _APPARMOR_ROOTLESSKIT_PROFILES,
) -> bool:
    """True on Ubuntu 24.04+ when AppArmor blocks userns and rootlesskit lacks a profile."""
    try:
        if not sysctl_path.is_file() or sysctl_path.read_text(encoding="utf-8").strip() != "1":
            return False
    except OSError:
        return False
    return not any(profile.is_file() for profile in profiles)


DOCKER_ROOTLESS_INSTALL_QUESTION = (
    "Docker Rootless is not installed on this computer, and your servers run on it.\n"
    "\n"
    "Yu'lon can install Docker Rootless now. Package installation runs once as root "
    "(administrator) to install {packages}, and the Docker daemon itself then runs under your "
    "own user account without root-equivalent docker-group access:\n"
    "\n"
    "{commands}\n"
    "\n"
    "Install Docker Rootless now? (y/n): "
)

_ROOTLESS_UNIT_TEMPLATE = """[Unit]
Description=Docker Application Container Engine (Rootless)
Documentation=https://docs.docker.com/go/rootless/

[Service]
Environment=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStart={daemon_script}
ExecReload=/bin/kill -s HUP $MAINPID
TimeoutSec=0
RestartSec=2
Restart=always
StartLimitBurst=3
StartLimitInterval=60s
LimitNOFILE=infinity
LimitNPROC=infinity
LimitCORE=infinity
TasksMax=infinity
Delegate=yes
Type=notify
NotifyAccess=all
KillMode=mixed

[Install]
WantedBy=default.target
"""


def write_rootless_user_unit(
    unit_path: Path,
    *,
    daemon_script: str = "/usr/bin/dockerd-rootless.sh",
) -> None:
    """Write the per-user systemd `docker.service` unit for distros without the setup script.

    Arch Linux and SteamOS ship `/usr/bin/dockerd-rootless.sh` in `extra/docker`
    without `dockerd-rootless-setuptool.sh`. Written only when `unit_path` is
    neither an existing file nor a symlink so user overrides are preserved and
    dangling symlinks are never followed.
    """
    if unit_path.exists() or unit_path.is_symlink():
        return
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    quoted_script = shlex.quote(daemon_script)
    unit_path.write_text(
        _ROOTLESS_UNIT_TEMPLATE.format(daemon_script=quoted_script),
        encoding="utf-8",
        newline="\n",
    )


DockerOnBoard = Literal["service", "snap", "rootless", "desktop", "other", "none"]
"""Which Docker, if any, is already on this Linux machine (T700).

`service` is an engine with a systemd unit (docker-ce, docker.io, moby): starting it
is a root `systemctl start`. `snap` is the snap package (root `snap start docker`).
`rootless` is a per-user engine and `desktop` is Docker Desktop for Linux: both start
as the user, with no root. `other` is a `docker` or `dockerd` program that Yu'lon does
not know how to start (a static install, a bare client). `none` is nothing at all, and
is the ONLY answer on which a package install may be offered: a second engine on top of
an installed one is how `apt-get install docker.io` came to be tried over docker-ce.
"""

_SYSTEMD_UNIT_DIRS = (
    "/etc/systemd/system",
    "/run/systemd/system",
    "/usr/lib/systemd/system",
    "/lib/systemd/system",
)
_DOCKER_UNITS = ("docker.service", "docker.socket")
_SNAP_UNIT = "snap.docker.dockerd.service"


def _docker_service_installed() -> bool:
    """Is a Docker Engine unit (`docker.service` or `docker.socket`) on this machine?

    A filesystem look, so asking costs no command and cannot be fooled by a
    daemon that happens to be stopped, which is the whole case this exists for.
    """
    return any(Path(d, unit).exists() for d in _SYSTEMD_UNIT_DIRS for unit in _DOCKER_UNITS)


def _docker_snap_paths() -> tuple[Path, ...]:
    """What the snap package of Docker leaves: its program and its system unit."""
    return (Path("/snap/bin/docker"), *(Path(d, _SNAP_UNIT) for d in _SYSTEMD_UNIT_DIRS))


def _docker_rootless_paths() -> tuple[Path, ...]:
    """A per-user Docker engine's unit (`dockerd-rootless-setuptool.sh install` writes it)."""
    return (
        Path.home() / ".config" / "systemd" / "user" / "docker.service",
        Path("/usr/lib/systemd/user/docker.service"),
    )


def _docker_desktop_paths() -> tuple[Path, ...]:
    """Where Docker Desktop for Linux's package leaves its program and its per-user unit."""
    return (
        Path("/opt/docker-desktop"),
        Path("/usr/lib/systemd/user/docker-desktop.service"),
        Path.home() / ".config" / "systemd" / "user" / "docker-desktop.service",
    )


def _docker_cli_context() -> str | None:
    """The docker CLI's current context (`desktop-linux` once Docker Desktop is the engine)."""
    try:
        text = (Path.home() / ".docker" / "config.json").read_text(encoding="utf-8")
        found = json.loads(text).get("currentContext")
    except (OSError, ValueError, AttributeError):
        return None
    return found if isinstance(found, str) else None


def _docker_desktop_installed(find: Callable[[str], str | None]) -> bool:
    """Is Docker Desktop for Linux installed?"""
    return bool(find("docker-desktop")) or any(p.exists() for p in _docker_desktop_paths())


def docker_service_installed() -> bool:
    """Whether a system Docker Engine unit (`docker.service` or `docker.socket`) is on disk."""
    return _docker_service_installed()


def docker_snap_paths() -> tuple[Path, ...]:
    """Paths left by the Snap package of Docker on Linux."""
    return _docker_snap_paths()


def docker_rootless_unit_paths() -> tuple[Path, ...]:
    """Per-user and vendor systemd user unit paths for Docker Rootless."""
    return _docker_rootless_paths()


def docker_cli_context() -> str | None:
    """Current context recorded in `~/.docker/config.json`, or None."""
    return _docker_cli_context()


def _user_rootless_unit_paths(home: Path | None = None) -> tuple[Path, ...]:
    """Per-user systemd unit/enablement files written when Docker Rootless is configured."""
    user_home = home if home is not None else Path.home()
    return (
        user_home / ".config" / "systemd" / "user" / "docker.service",
        user_home / ".config" / "systemd" / "user" / "default.target.wants" / "docker.service",
    )


def _rootless_socket_without_system_socket() -> bool:
    """True when a live user rootless socket exists and `/var/run/docker.sock` does not."""
    from yulon import engine as engine_seam

    return (
        engine_seam.rootless_docker_socket().exists() and not Path("/var/run/docker.sock").exists()
    )


def user_rootless_configured(home: Path | None = None) -> bool:
    """True when the user has explicitly configured/enabled Docker Rootless.

    Checks user-level state (`~/.config/systemd/user/docker.service`,
    `default.target.wants/docker.service`, `"rootless"` CLI context, or a live
    user socket without a running system `/var/run/docker.sock`) — never the
    vendor package file `/usr/lib/systemd/user/docker.service` alone, which
    distro packages install even on rootful system-Docker setups.
    """
    paths = (
        (
            home / ".config" / "systemd" / "user" / "docker.service",
            home / ".config" / "systemd" / "user" / "default.target.wants" / "docker.service",
        )
        if home is not None
        else _user_rootless_unit_paths()
    )
    if any(p.exists() for p in paths):
        return True
    if _docker_cli_context() == "rootless":
        return True
    if home is None and _rootless_socket_without_system_socket():
        return True
    return False


def linux_docker_on_board(which: Callable[[str], str | None] | None = None) -> DockerOnBoard:
    """What Docker is already installed here, whether or not it is running (T700).

    Docker Desktop beside a system engine: the CLI's current context says which one the
    user means, and `desktop-linux` means Desktop, so that is the one offered to start.
    Per-user rootless configuration (`user_rootless_configured()`) is checked before
    the vendor `_docker_service_installed()` file because distro packages install both.
    """
    find = which if which is not None else _which
    desktop = _docker_desktop_installed(find)
    if desktop and _docker_cli_context() == "desktop-linux":
        return "desktop"
    if user_rootless_configured():
        return "rootless"
    if _docker_service_installed():
        return "service"
    if any(p.exists() for p in _docker_snap_paths()):
        return "snap"
    if any(p.exists() for p in _docker_rootless_paths()):
        return "rootless"
    if desktop:
        return "desktop"
    if find("dockerd") or find("docker"):
        return "other"
    return "none"


DOCKER_START_COMMANDS: list[list[str]] = [["systemctl", "start", "docker"]]
"""Starting an installed engine: only the service, no install, no `enable`."""

DOCKER_SNAP_START_COMMANDS: list[list[str]] = [["snap", "start", "docker"]]
DOCKER_DESKTOP_START_COMMAND = ["systemctl", "--user", "start", "docker-desktop"]
DOCKER_ROOTLESS_START_COMMAND = ["systemctl", "--user", "start", "docker"]
PODMAN_SOCKET_START_COMMAND = ["systemctl", "--user", "start", "podman.socket"]
"""Waking rootless Podman's API socket: per-user, no root, installs nothing (T887)."""
PODMAN_NOT_READY_SENTENCE = (
    "Podman is not answering on this computer. Yu'lon tried to start it and could not. "
    "Details says why."
)
"""The player line when the socket start leaves no answering daemon (T887)."""


def _packages_in(commands: list[list[str]]) -> list[str]:
    """The package names a plan installs, read off its own argv so the question cannot drift."""
    names: list[str] = []
    for argv in commands:
        if argv[0] not in ("pacman", "apt-get", "dnf", "zypper") or argv[1:2] == ["update"]:
            continue
        names.extend(a for a in argv[1:] if not a.startswith("-") and a != "install")
    return names


# -------------------------------------------------------------------- SELinux
# Fedora and its family run SELinux enforcing, and a bind mount without a label
# is unreadable to the container. The WotLK bash installer's answer — `:z` on
# every host bind, and `chcon -Rt container_file_t` on the bind roots, skipped
# on filesystems that cannot carry a label — passed the 2026-08-25 Fedora gate.
# These are the same facts, as functions, so composegen's `BIND_LABEL` token and
# preflight's SELinux line read one source.
#
# Each probe answers yes, no, or COULD NOT ASK, and the three are kept apart on
# purpose. The shell version of this code had "the tool was not there" (exit
# 127) and "the answer is no" (exit 1) arriving as the same value, which is how
# a Fedora install once ran the relabel path and relabelled nothing while its
# test asserted the empty result and passed. `None` here means only "unknown";
# it never means "not enforcing" and never means "this filesystem cannot hold
# labels".

SELINUX_NOLABEL_FS: frozenset[str] = frozenset(
    {"exfat", "ntfs", "ntfs3", "fuseblk", "msdos", "vfat", "cifs", "smb2", "nfs", "nfs4", "9p"}
)
"""Filesystems that cannot hold an SELinux label; `:z` on them makes the daemon refuse the mount."""

_SELINUX_ENFORCE_PATH = Path("/sys/fs/selinux/enforce")

_GETENFORCE_ANSWERS = {"enforcing": True, "permissive": False, "disabled": False}
"""The three words `getenforce` prints. Anything else is unknown, not a "no"."""


def selinux_enforcing(
    *,
    enforce_path: Path = _SELINUX_ENFORCE_PATH,
    run: RunCmd | None = None,
    which: Callable[[str], str | None] | None = None,
) -> bool | None:
    """Is SELinux enforcing here? `None` = could not tell (or not Linux at all).

    The kernel's own file first, then `getenforce`: the file exists whenever
    SELinux is loaded, while the tool lives in the optional `libselinux-utils`,
    so gating on the tool alone fails open on a minimal Fedora — enforcing, no
    `getenforce`, no `:z`, and a container that cannot read its config.

    A box with neither is a definite "not enforcing" rather than an unknown:
    Ubuntu and Arch must not get an "unchecked" preflight line for a subsystem
    they do not have. But a `getenforce` that IS there and then fails, cannot be
    started, or says something these three words do not cover is `None` — the
    question went unanswered, and the caller has to be able to see that.
    """
    if detect() != "linux":
        return None
    try:
        if enforce_path.exists():
            return enforce_path.read_text(encoding="utf-8").strip() == "1"
    except OSError as exc:
        logger.info(f"could not read {enforce_path}: {exc}")
    find = which if which is not None else _which
    if find("getenforce") is None:
        return False
    do: RunCmd = run if run is not None else (lambda argv: runner.run(argv, timeout=5.0))
    try:
        proc = do(["getenforce"])
    except OSError as exc:
        logger.info(f"getenforce could not be started: {exc}")
        return None
    if proc.returncode != 0:
        logger.info(f"getenforce exited {proc.returncode}; SELinux state unknown")
        return None
    said = proc.stdout.strip().lower()
    if said not in _GETENFORCE_ANSWERS:
        logger.info(f"getenforce said something unrecognised: {proc.stdout.strip()!r}")
        return None
    return _GETENFORCE_ANSWERS[said]


def filesystem_type(path: Path, *, run: RunCmd | None = None) -> str | None:
    """`stat -f -c %T` of the first existing ancestor of `path`; Linux only, `None` if unknown.

    The ancestor walk is `preflight.free_bytes()`'s, for the same reason: the
    server folder is routinely one the user has not created yet.

    Never `""`. An empty answer would pass `selinux_labels_supported()` as a
    filesystem that merely is not on the deny-list, which turns a `stat` that
    failed into a `:z` on a mount that cannot take one.
    """
    if detect() != "linux":
        return None
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    do: RunCmd = run if run is not None else (lambda argv: runner.run(argv, timeout=5.0))
    try:
        proc = do(["stat", "-f", "-c", "%T", str(probe)])
    except OSError as exc:
        logger.info(f"stat could not be started: {exc}")
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        logger.info(f"stat -f -c %T {probe} exited {proc.returncode} with {proc.stdout.strip()!r}")
        return None
    return proc.stdout.strip().lower()


def selinux_labels_supported(fs_type: str | None) -> bool:
    """Deny-list: an unknown filesystem is assumed to hold labels, because most do."""
    return fs_type is None or fs_type.lower() not in SELINUX_NOLABEL_FS


def bind_label(*, enforcing: bool | None, fs_type: str | None) -> str:
    """The compose bind-mount suffix: `:z` under enforcing SELinux on a labelable filesystem.

    Only ever `":z"` or `""` — `composegen.render()` refuses any other value,
    and it refuses it mid-install rather than here.

    Empty off SELinux so every template renders byte-identical there, which
    `test_composegen.py`'s byte assertions and the compose-config fixture prove.
    An `enforcing` of `None` (nobody could tell) renders nothing too: a `:z` the
    daemon rejects breaks an install that otherwise works, while a missing one
    on an enforcing box shows up as the permission error preflight warns about.
    """
    return ":z" if enforcing is True and selinux_labels_supported(fs_type) else ""


def label_disable_args(*, enforcing: bool | None) -> list[str]:
    """`--security-opt label:disable` for a container that must READ an unlabelled folder.

    `bind_label()`'s counterpart, and deliberately its neighbour: they are the
    two halves of one decision — how a container reaches a host directory on an
    enforcing box — and a project that spelled them in two modules would be one
    edit away from disagreeing with itself about SELinux.

    **The difference between them is whether the container writes.** `:z` asks
    the daemon to RECURSIVELY relabel the mount source to `container_file_t`,
    which is exactly right for a folder this app created and is about to fill,
    and exactly wrong for a folder it is only asking a question about — a read
    that relabels its own subject has changed the thing the answer said not to
    touch. `label:disable` runs that one container unconfined instead, and
    leaves the host label as it found it. Measured on Fedora 44, Enforcing
    (2026-08-30), on an unlabelled checkout:

        $ ls -Zd /home/user/ownco2
        unconfined_u:object_r:user_home_t:s0 /home/user/ownco2
        $ docker run --rm -v /home/user/ownco2:/git ... remote get-url origin
        fatal: not a git repository (or any parent up to mount point /)
        $ docker run --rm --security-opt label:disable -v ... remote get-url origin
        https://github.com/mod-playerbots/azerothcore-wotlk.git
        $ ls -Zd /home/user/ownco2
        unconfined_u:object_r:user_home_t:s0 /home/user/ownco2

    Note what the denial LOOKS like, because it is why this was missed: the
    container cannot see `.git` at all, so git does not say "permission denied",
    it says the directory is not a repository. Every caller then gets the answer
    it uses for "there is nothing here".

    Three answers, not two, the same as everywhere else in this section.
    `enforcing is None` is "could not ask", and it adds nothing: turning a
    container's confinement off is a security decision, and taking one on no
    evidence is what `selinux_enforcing()`'s docstring exists to prevent.

    What it gives up, stated plainly: one short-lived container, running a
    pinned image digest, runs unconfined by SELinux for the length of a read.
    Concretely its process type becomes `spc_t` rather than `container_t` — no
    MCS separation, no `container_file_t`-only file access, the container
    booleans stop applying — and since `container_user_args()` passes
    `--user $(id -u):$(id -g)` on Linux, what is left is exactly the invoking
    user's own authority. DAC, seccomp and AppArmor are untouched.

    **The blast radius is the mount list, so every caller owes its own `:ro`.**
    That sentence is here because this docstring once carried a safety argument
    instead: pinned digest, `:ro` mount, `--entrypoint ls`, nothing that writes.
    That argument is `docker.bind_mount_ok()`'s, where all three clauses are
    true. `git.ContainerGit`'s read satisfied only the first — its mount string
    had no `:ro` on it at all — so the second caller inherited a justification
    it did not meet (adversarial review, 2026-08-31). This function knows only
    `enforcing`: it cannot see the mount or the entrypoint, so it cannot make
    that argument on a caller's behalf, and a new caller must make it for
    itself. `git._READ_ONLY_CONTAINER_ARGS` is what that looks like.

    The alternatives, correctly priced, because an overstated version of this
    paragraph is what bought the trade. For `bind_mount_ok()` the alternative is
    refusing every install on every enforcing box, and `:z` is not available
    there — the mount is an ANCESTOR of the chosen folder, routinely `$HOME`.
    For the git read the alternative is NOT an answer that is wrong in the
    dangerous direction: `remote_url()` answering `None` reaches
    `native.refuse_unowned_checkout()`, which refuses on a `.git` the HOST can
    see. It is a loud but WRONG refusal — an enforcing user told to move aside a
    checkout the machine could have read perfectly well. Worth this flag; not
    data loss, and not to be described as any.

    A note for whoever bumps `git.CONTAINER_GIT_IMAGE`: that digest is the code
    that runs unconfined here.
    """
    return ["--security-opt", "label:disable"] if enforcing is True else []


def relabel_for_containers(
    path: Path,
    *,
    run: RunCmd | None = None,
    which: Callable[[str], str | None] | None = None,
) -> bool:
    """`chcon -Rt container_file_t <path>` — label our own files so a container may read them.

    No sudo, no `chown`, no `pkexec`: the server directory is the user's, so the
    user may relabel it, and an install must never reach for privilege it was
    not granted through the consent path.

    A failure is a warning and `False`, never an error — the `:z` on the bind
    lines is the mechanism that carries the install; this is belt and braces for
    the files that already exist before compose runs.

    The single `False` is NOT the collapsed "could not ask" the probes above
    exist to avoid. This function reports what it DID, and "the files are not
    labelled" is equally true whether `chcon` is missing, would not start, or
    exited non-zero. The three still say different things in the log, because
    they send a reader to different places.
    """
    find = which if which is not None else _which
    if find("chcon") is None:
        logger.warning(f"could not relabel {path}: chcon is not installed")
        return False
    do: RunCmd = run if run is not None else (lambda argv: runner.run(argv, timeout=600.0))
    try:
        proc = do(["chcon", "-Rt", "container_file_t", str(path)])
    except OSError as exc:
        logger.warning(f"could not relabel {path}: chcon could not be started: {exc}")
        return False
    if proc.returncode != 0:
        logger.warning(
            f"could not relabel {path}: chcon exited {proc.returncode}: {proc.stderr.strip()}"
        )
        return False
    return True


def container_user_args(*, platform_id: Callable[[], PlatformId] = detect) -> list[str]:
    """`["--user", "uid:gid"]` for `docker run` on Linux; `[]` on Docker Desktop.

    The one home for this policy (phase7-decisions, Extraction): on Linux a bind
    mount written by the image's root is owned by root on the host and the user
    cannot delete their own install; Docker Desktop maps ownership to the
    logged-in user, so there the image's user is right and `--user` would only
    break images that expect to be root. `git.ContainerGit` and 7.3's
    `docker.run_container()` both ask here rather than deciding for themselves.

    A Linux without `os.getuid` cannot happen on CPython, and that is exactly
    why it is logged rather than passed over: the empty list it produces is the
    same empty list Docker Desktop gets for the opposite reason, so without the
    warning the two are indistinguishable afterwards.

    Note for callers: `platform_id`'s default is bound at import, so a test that
    replaces `platform.detect` is NOT seen here. Pass the seam through
    explicitly if you need one — `git.ContainerGit._user_args()` does.

    Under Podman (T887, developer switch only) this is `[]`: the image runs as
    root there and `--user uid:gid` would map the bind writer into a subuid the
    player cannot delete, the same trap `composegen.container_user()` avoids.
    """
    from yulon import engine as engine_seam

    if engine_seam.is_rootless_engine():
        return []
    if platform_id() != "linux":
        return []
    getuid = getattr(os, "getuid", None)
    getgid = getattr(os, "getgid", None)
    if getuid is None or getgid is None:
        logger.warning("this host says it is linux but has no os.getuid; passing no --user")
        return []
    return ["--user", f"{getuid()}:{getgid()}"]


# ------------------------------------------------------------------ downloads
# The Windows/macOS provisioning paths fetch a Docker Desktop installer — 629 MB
# (659,189,680 bytes, measured 2026-08-23) — and then run it ELEVATED. So the
# transfer has to be certificate-verified, and on the box this was measured on
# the obvious way to do that does not work.
#
# Measured by hand on a fresh Windows 11 install (2026-08-22, Python 3.12.10 /
# OpenSSL 3.0.16): `urllib.request.urlopen` aborted after 0.4 s with
# `[SSL: CERTIFICATE_VERIFY_FAILED] unable to get local issuer certificate`, and
# the user was handed the "go download Docker Desktop yourself" step this product
# exists to remove. On the same box github.com, raw.githubusercontent.com and
# pypi.org all verified fine; only desktop.docker.com did not, and
# `ssl.get_default_verify_paths().cafile` was None with 18 CA certs in the store.
#
# Why one host and not the others: Windows ships a small root set and pulls the
# rest ON DEMAND, through the CryptoAPI automatic root update, while schannel is
# building a chain. OpenSSL — which Python's `ssl` uses — reads a SNAPSHOT of the
# same store and never triggers that fetch, so it only ever sees roots that
# already happen to be materialized. desktop.docker.com chains to Amazon RSA
# 2048 M01 -> Amazon Root CA 1, which was not among the 18; github.com chains to
# Sectigo/USERTrust, which was. (Chains re-checked from a healthy Windows box,
# 2026-08-23: 58 CA certs there, and both hosts verify.)
#
# So the fix is to give the transfer a root set that is actually complete, in
# this order:
#   1. The OS-shipped `curl` (System32 on Windows 10 1803+, /usr/bin/curl on
#      macOS/Linux), pinned by absolute path. It is built against schannel /
#      Secure Transport, i.e. the OS trust engine WITH the on-demand root fetch,
#      so it sees the roots OpenSSL cannot — and it sees an enterprise root
#      installed by a TLS-intercepting proxy, which a bundled CA file
#      structurally cannot. It also brings resume and retry for the 629 MB.
#   2. `urllib` against the OS root store WITH certifi's Mozilla bundle added on
#      top (`requirements.txt` ships certifi); the OS store alone when certifi is
#      not importable or its bundle cannot be read. In-process, portable, and the
#      backstop for a box with no curl (Windows before 1803) or a curl that will
#      not run. Keeping the OS roots in the set is what preserves the
#      enterprise-root case in step 1 for this transport too — see
#      `verify_context()`.
#
# There is no third step. Verification is never turned off here: an unverified
# download of an executable that is about to be run with elevation is a
# supply-chain hole, not a fallback. If both transports fail, the caller gets
# both errors and a manual step (`_MANUAL_ROOT_CERTS`).

_DOWNLOAD_CHUNK_BYTES = 1 << 20

# curl exit codes worth telling apart. 33 = "HTTP server doesn't seem to support
# byte ranges", i.e. a resume that can never finish; 60/77 are peer-certificate
# and CA-store failures, the ones that mean "could not verify" rather than "the
# network is down" — a distinction the user's next step depends on.
_CURL_NO_RANGE_EXIT = 33
_CURL_VERIFY_EXITS = frozenset({60, 77})

# How far `_is_verification_failure()` follows `.reason`. urllib wraps once; the
# rest of the budget is for an injected opener that wraps again, and the bound
# itself is what makes a self-referential chain terminate.
_REASON_UNWRAP_LIMIT = 4

_CURL_ARGS: tuple[str, ...] = (
    "--fail",
    "--location",
    "--silent",
    "--show-error",
    # A redirect must not be able to downgrade an executable download to plain
    # HTTP; that is an unverified fetch wearing a different hat.
    "--proto",
    "=https",
    "--proto-redir",
    "=https",
    "--connect-timeout",
    "30",
    # Give up on a STALLED transfer (under 1 KB/s for a minute), not on a merely
    # slow one: 629 MB over a bad link is not a failure, and a wall-clock
    # `--max-time` would call it one.
    "--speed-limit",
    "1024",
    "--speed-time",
    "60",
    "--retry",
    "3",
    "--retry-delay",
    "2",
    "--retry-connrefused",
    # Continue where the last attempt stopped. Measured against the real
    # installer (2026-08-23): an attempt cut off at 104,574,603 bytes resumed and
    # asked the CDN for the remaining 554,615,077 of 659,189,680. A missing or
    # empty output file resumes from 0, and an already-complete one exits 0
    # having transferred nothing.
    "--continue-at",
    "-",
)


class DownloadError(OSError):
    """A download failed and was NOT retried over an unverified connection.

    An `OSError` so the provisioning paths that already turn a failed download
    into a reported manual step keep working unchanged. `verification` is True
    when the failure was the certificate rather than the network, because the
    user's next step differs: a missing root is theirs to fix (Windows Update),
    a dead link is not.
    """

    def __init__(self, message: str, *, verification: bool = False) -> None:
        super().__init__(message)
        self.verification = verification


class HttpResponse(Protocol):
    """The slice of an `urlopen` result the downloader touches.

    A Protocol, not the concrete `http.client.HTTPResponse`, so tests can hand
    `_download_urllib` a fake with no socket behind it — and so the `Any` that
    typeshed gives `urlopen` is narrowed right at that boundary (style-guide §2).
    """

    def geturl(self) -> str: ...

    def getheader(self, name: str, default: str | None = None) -> str | None: ...

    def read(self, amt: int = ...) -> bytes: ...

    def close(self) -> None: ...


UrlOpener = Callable[[urllib.request.Request], HttpResponse]


def _os_curl() -> Path | None:
    """The OS-shipped curl, by absolute path — never whatever `curl` PATH answers with.

    Windows 10 1803+ ships `%SystemRoot%\\System32\\curl.exe` built against
    schannel; macOS ships `/usr/bin/curl` against the system trust store. Both
    use the OS trust engine, which is the whole point (see the block above).
    Resolving through PATH instead would let any curl earlier in it decide how an
    about-to-be-elevated installer gets verified, and would happily pick a build
    against a stale vendored CA file — on the dev box this was written on, PATH
    answers with Git's mingw curl before System32's.
    """
    if detect() == "windows":
        system_root = os.environ.get("SystemRoot") or "C:\\Windows"
        candidate = Path(system_root) / "System32" / "curl.exe"
    else:
        candidate = Path("/usr/bin/curl")
    return candidate if candidate.exists() else None


@functools.lru_cache(maxsize=1)
def verify_context() -> ssl.SSLContext:
    """A verifying TLS context trusting the OS root store AND certifi's — the union, not one.

    `ssl.create_default_context()` already means verify + check hostname, and on
    its own it loads the OS roots. What it cannot fix is that OpenSSL only ever
    reads a SNAPSHOT of the Windows store while Windows materializes most roots
    on demand through CryptoAPI: the fresh Windows 11 box the block above was
    written for had 18 of them and could not chain desktop.docker.com to Amazon
    Root CA 1. certifi (Mozilla's bundle) carries the ones that are missing.

    Correcting the first version of this function (review finding, 2026-08-23):
    it built the context as `create_default_context(cafile=certifi.where())`,
    which does not WIDEN the OS store — given a `cafile`, `create_default_context()`
    takes that arm and never calls `load_default_certs()`, so the result trusted
    certifi's roots and nothing else. Measured here: the OS store holds 58 CA
    certs, certifi 2026.07.22 holds 121, and 33 of the 58 are absent from certifi
    (DigiCert Global Root CA and Baltimore CyberTrust Root among them) — as is,
    by construction, every root an administrator installed, which is how a
    corporate TLS-inspecting proxy or an internal CA is trusted at all. Loading
    the OS store first and calling `load_verify_locations()` afterwards ADDS to
    it instead of replacing it: 154 CA certs, with both sets contained in the
    result.

    An unreadable certifi bundle degrades to the OS store rather than raising.
    Raising would turn a packaging fault — `cacert.pem` not collected into the
    PyInstaller build — into "could not determine the public IP (offline?)", the
    exact misdiagnosis the rest of this section exists to remove. The OS store
    alone still verifies every connection; it is the narrower failure, and the
    log line says which one happened.

    Nothing here relaxes verification, and there is no branch that can: every
    path returns a `create_default_context()` result with roots added to it and
    no other setting touched.

    Public, and imported by `manifest_store` and `update`, because the root-store
    gap is a fact about the OS this process runs on — the same thing `detect()`
    and `config_dir()` are about — and every HTTPS call in the app has it. Both
    of those modules already sit above this one in the import graph (this one
    imports only `runner` and `log`), so there is no cycle to create; giving the
    context its own module would only move the measurements above away from the
    `download_verified()` code they were taken for.

    Cached because assembling it is not free: measured on this dev box, 14 ms for
    the OS store alone, 193 ms for certifi alone and 211 ms for the union of the
    two. One `urlopen` per manifest file means a full refresh of the WotLK tree
    is 45 GETs, so building a context per call would have put ~9.5 s of
    certificate parsing into it. Sharing one context across connections is the
    normal way to use `ssl` — a context holds no per-connection state — and the
    root set it reads cannot change inside one run of the app.
    """
    context = ssl.create_default_context()
    try:
        import certifi
    except ImportError:
        logger.debug("certifi is not importable; using the OS root store alone")
        return context
    try:
        context.load_verify_locations(cafile=certifi.where())
    except Exception as exc:
        # Deliberately broader than OSError, and `where()` is inside the try for
        # the same reason: locating the bundle can fail in ways that are not
        # OSError. A frozen build whose certifi module spec is broken makes
        # `importlib.resources.files("certifi")` raise AttributeError (measured).
        # The caller that matters here is `detect_public_ip`, which catches only
        # (OSError, ValueError) -- so anything else does not become a wrong
        # diagnosis, it becomes an unhandled traceback out of `networking.plan()`,
        # which is worse than the "offline?" lie this function exists to prevent.
        # Degrading to the OS store is correct for every one of these failures:
        # the context still verifies, it just knows fewer roots
        # (review finding, 2026-08-23).
        logger.warning(
            "certifi's bundle could not be used (%s); continuing with the OS root store alone. "
            "Connections are still fully verified, but a host whose root this machine has not "
            "materialized will fail to verify.",
            exc,
        )
    return context


def _open_url(request: urllib.request.Request) -> HttpResponse:
    """`urlopen` with the verifying context from `verify_context()`."""
    resp: HttpResponse = urllib.request.urlopen(request, timeout=60.0, context=verify_context())
    return resp


def _expected_total(resp: HttpResponse) -> int | None:
    """How many bytes the finished file should have, or None if the server won't say.

    On a resumed request `Content-Length` counts only the remaining range, so the
    authoritative total is the tail of `Content-Range: bytes 1-2/TOTAL`.
    """
    content_range = resp.getheader("Content-Range")
    if content_range:
        total = content_range.rsplit("/", 1)[-1].strip()
        return int(total) if total.isdigit() else None
    length = resp.getheader("Content-Length")
    return int(length) if length and length.strip().isdigit() else None


def _download_curl(url: str, part: Path, curl: Path, do: RunCmd) -> None:
    """Fetch `url` into `part` with the OS curl, resuming whatever is already there."""
    argv = [str(curl), *_CURL_ARGS, "--output", str(part), url]
    try:
        proc = do(argv)
        if proc.returncode == _CURL_NO_RANGE_EXIT and part.exists():
            # The CDN answered the resume request with "no ranges here". Keeping
            # the partial would make every future attempt fail the same way, so
            # drop it and take the whole file again.
            logger.info(f"{url}: server refuses byte ranges; restarting the download")
            part.unlink()
            proc = do(argv)
    except OSError as exc:
        raise DownloadError(f"{curl.name} could not run: {exc}") from exc
    if proc.returncode != 0:
        raise DownloadError(
            f"{curl.name} exited {proc.returncode}: {proc.stderr.strip() or url}",
            verification=proc.returncode in _CURL_VERIFY_EXITS,
        )


def _download_urllib(url: str, part: Path, open_url: UrlOpener) -> None:
    """Fetch `url` into `part` in-process, resuming with a `Range` request if it can.

    A server that ignores the `Range` header answers 200 with the whole body and
    no `Content-Range`; that restarts the file rather than appending a second
    copy of it onto the first. The finished size is checked against what the
    server said, so a connection cut mid-body leaves a `.part` to resume from and
    never a short file that gets renamed into place and run.
    """
    start = part.stat().st_size if part.exists() else 0
    headers = {"User-Agent": "yulon"}
    if start:
        headers["Range"] = f"bytes={start}-"
    with closing(open_url(urllib.request.Request(url, headers=headers))) as resp:
        final = resp.geturl()
        if not final.startswith("https://"):
            raise DownloadError(f"{url} redirected to {final}, which is not HTTPS")
        resumed = resp.getheader("Content-Range") is not None
        expected = _expected_total(resp)
        written = start if resumed else 0
        with part.open("ab" if resumed else "wb") as out:
            while chunk := resp.read(_DOWNLOAD_CHUNK_BYTES):
                out.write(chunk)
                written += len(chunk)
    if expected is not None and written != expected:
        raise DownloadError(f"{url}: transfer ended at {written} of {expected} bytes")


def _is_verification_failure(exc: OSError) -> bool:
    """True when `exc` means 'could not verify the certificate', not 'could not connect'.

    The `.reason` walk is the whole function, not padding (review finding,
    2026-08-23): `urllib.request.urlopen` NEVER lets an
    `ssl.SSLCertVerificationError` escape. `AbstractHTTPHandler.do_open` catches
    the `OSError` the handshake raises and re-raises it as
    `urllib.error.URLError(err)`, keeping the original in `.reason`. So the bare
    `isinstance` check this shipped with answered False for every exception
    `_http_get_text()` or `_download_urllib()` can raise, which left the
    certificate branch of `networking.plan()` unreachable — it went on printing
    "could not determine the public IP (offline?)" — and left `_MANUAL_ROOT_CERTS`
    reachable only through `_download_curl`'s exit code, i.e. silent on a box
    with no OS curl. Measured against a self-signed server on 127.0.0.1:
    `URLError(SSLCertVerificationError(...))`, one level deep.

    That `raise URLError(err)` is the only site in `urllib` that wraps an
    arbitrary `OSError`, so the stdlib never nests deeper than one; the loop
    rather than a single unwrap is for the `open_url`/`http_get` seams, which a
    caller may wrap again, and it is bounded so a self-referential `.reason`
    cannot spin.
    """
    current: BaseException = exc
    # +1 because the limit counts HOPS, and the exception handed in has been
    # followed zero times: without it a certificate error at the limit's own
    # depth answers False and the constant overstates the code by one.
    for _ in range(_REASON_UNWRAP_LIMIT + 1):
        if isinstance(current, ssl.SSLCertVerificationError):
            return True
        if isinstance(current, DownloadError) and current.verification:
            return True
        # `HTTPError.reason` is a str, and a plain OSError has no `.reason` at
        # all; either way there is nothing further to unwrap.
        reason = getattr(current, "reason", None)
        if not isinstance(reason, BaseException):
            return False
        current = reason
    return False


def download_verified(
    url: str,
    dest: Path,
    *,
    run: RunCmd | None = None,
    find_curl: Callable[[], Path | None] | None = None,
    open_url: UrlOpener | None = None,
) -> Path:
    """Download `url` to `dest` over a verified connection, or fail loudly.

    Tries the OS-shipped curl first and `urllib` (OS roots + certifi) second; the
    long comment above this function says why that order, and why there is no
    third attempt. Raises `DownloadError` — an `OSError`, so existing callers
    keep reporting it as a skipped step — with both transports' messages and
    `verification` set when the certificate, not the network, was the problem.

    Re-downloading is avoided at two granularities, because the file in question
    is 629 MB and the old code fetched all of it again on every attempt:
    a completed `dest` is reused as-is, and an interrupted attempt leaves a
    `<dest>.part` that the next run resumes from. The trade-off of the first is
    staleness — the installer URL is "latest", so a cached file can be an older
    Docker Desktop than the one currently published. That is the cheap side of
    the trade: Docker Desktop updates itself on first run, and deleting the file
    forces a fresh download. The alternative, revalidating the size against the
    server on every run, costs a request over the very TLS path that is broken on
    the box this was written for.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        logger.info(f"reusing the file already downloaded at {dest}")
        return dest
    part = dest.with_name(dest.name + ".part")
    do: RunCmd = run if run is not None else (lambda argv: runner.run(argv))
    failures: list[str] = []
    verification: list[bool] = []

    curl = (find_curl if find_curl is not None else _os_curl)()
    if curl is not None:
        try:
            _download_curl(url, part, curl, do)
            part.replace(dest)
            return dest
        except OSError as exc:
            logger.warning(f"{curl.name} could not fetch {url}: {exc}")
            failures.append(f"{curl.name}: {exc}")
            verification.append(_is_verification_failure(exc))

    try:
        _download_urllib(url, part, open_url if open_url is not None else _open_url)
        part.replace(dest)
        return dest
    except OSError as exc:
        logger.warning(f"urllib could not fetch {url}: {exc}")
        failures.append(f"urllib: {exc}")
        verification.append(_is_verification_failure(exc))

    raise DownloadError(
        f"{url} could not be downloaded over a verified connection "
        f"({'; '.join(failures)}). Nothing was fetched unverified.",
        verification=any(verification),
    )


def _download_manual_steps(exc: OSError) -> tuple[str, ...]:
    """What to tell the user after a failed installer download."""
    if _is_verification_failure(exc):
        return (_MANUAL_ROOT_CERTS, _MANUAL_DOCKER_DESKTOP)
    return (_MANUAL_DOCKER_DESKTOP,)


def _probe_seconds(remaining: float) -> float:
    """How long one `docker info` may take, given what is left of a poll's budget."""
    return _DOCKER_PROBE_SECONDS if remaining <= 0.0 else min(_DOCKER_PROBE_SECONDS, remaining)


def _wait_docker_ready(
    run: RunCmd | None, timeout: float, poll: float, cancel: threading.Event | None = None
) -> bool:
    """Poll `docker_ready(run)` until it answers, the timeout passes, or `cancel` is set.

    `cancel` lets a caller interrupt the up-to-`timeout` poll (the installer
    passes its stop event through), so a UI "Stop" during Docker provisioning
    does not leave a worker thread sleeping for minutes while the window tears
    down (review finding, 2026-08-20: a QThread destroyed while its worker is
    still in this poll aborts the process).

    `timeout` bounds the calls, not merely the gaps between them. The old shape
    tested the deadline before each probe and `cancel` after one returned, so
    neither bounded the call in progress and the budget was only ever honoured
    by a `docker info` that came back: a hung one carried the poll past its
    deadline by however long it felt like hanging. Each probe now gets whatever
    is left of the budget, and the poll stops rather than asking again after it
    is spent. The very first probe always runs whatever the budget says —
    `_ensure_docker_windows()` passes 0.0 to mean "ask once".
    """
    deadline = time.monotonic() + timeout
    if docker_ready(run, timeout=_probe_seconds(timeout)):
        return True
    while True:
        if cancel is not None and cancel.is_set():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return False
        time.sleep(min(poll, remaining))
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return False
        if docker_ready(run, timeout=_probe_seconds(remaining)):
            return True


def _c_locale_env() -> dict[str, str]:
    """This process's environment with the messages locale pinned to C.

    Provisioning classifies a skipped step by reading `sudo`'s own stderr for
    "a password is required", and `sudo` is gettext-translated: on a Danish
    desktop it says "adgangskode", on a German one "Passwort". Without this the
    password case falls into the generic bucket for everyone outside an English
    locale, and they are handed a raw exit code instead of the one instruction
    that would fix it.

    This codebase already knew: `ui/widgets/prompt.py`'s `_NOT_SECRET` regex was
    rewritten into a deny-list for exactly this reason, and its comment lists
    the same translations. Pinning the child's locale is the other half of that
    lesson — read a machine's answer in a language you chose, not the one it
    happens to be set to (review, 2026-08-24).

    `LC_ALL` rather than `LANG`, because `LC_ALL` overrides every category and
    a user with `LC_MESSAGES` set would otherwise still get translated text.
    """
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env["LANGUAGE"] = ""
    return env


# ------------------------------------------- the sudo password, asked once (7.1)

RunWithInput = Callable[[list[str], str], subprocess.CompletedProcess[str]]
"""Run argv to completion with `text` on its stdin. The seam `SudoSession` feeds through.

A separate alias from `RunCmd` rather than an optional argument on it, because
the two carry different things: `RunCmd` runs a command, this one hands a
command a SECRET. Keeping them apart means a fake for one cannot be handed
the other by accident, and the argv-level tests can record them separately.
"""


def sudo_password_question(purpose: str) -> str:
    """The sudo password question for one errand, in a player's words (T194 C29).

    `SudoSession` runs `sudo -S -p ""`, so sudo prints no prompt of its own:
    this sentence is the whole of what the player reads. It says whose password
    (this computer's login one), what it is for, that it goes to sudo and is not
    kept, and what an empty answer does.
    """
    return (
        f"Yu'lon needs this computer's password (the one you log in with) to {purpose}. "
        "It goes to sudo and is never saved. Leave it empty to skip the steps that need it."
    )


SUDO_PASSWORD_QUESTION = sudo_password_question("set up Docker for the install")
"""The install's sudo question. Asked at most once per provisioning run.

No `path`/`folder`/`(y/n)` wording on purpose: `ui/widgets/prompt.py`'s
`is_secret()` masks everything that is not recognisably harmless, so this text
is echoed as dots without the widget knowing anything about sudo. That is a
claim about another module's regex, so it is asserted rather than assumed —
`test_the_sudo_question_is_masked_by_the_prompt_widget`.
"""

SUDO_REPAIR_PASSWORD_QUESTION = sudo_password_question("reinstall Docker")
"""The Steam Deck Docker repair's sudo question (T160), asked by its own `SudoSession`."""

SudoOutcome = Literal["unasked", "verified", "declined", "refused", "unavailable"]
"""Where a `SudoSession` stands. One yes, one no, and three kinds of no-answer.

`verify()` has to be a `bool` (the contract says so, and every caller wants a
yes/no), and a bool is exactly where this project has lost the third outcome
before: `docker_group` needed six names for the same reason, because "the user
said no", "nobody was there to ask" and "the machine could not tell us" are
different events that a single False makes indistinguishable.

- `unasked` — nothing has been probed yet. Not an answer of any kind.
- `verified` — a password was accepted by `sudo -v`. The only yes.
- `declined` — the person was asked and gave nothing (dismissed, or empty).
- `refused` — they answered and `sudo` rejected every attempt. The machine's no.
- `unavailable` — `sudo` itself could not be run, so the question was never
  actually put to anyone. Telling this user their password was wrong sends
  them to fix something that is not broken.

Only `refused` may be reported as a bad password; only `verified` may be
reported as working sudo. The rest are "we do not know", and 7.1's provisioning
report is what turns that into the right sentence for the user.
"""


def _run_with_input(argv: list[str], text: str) -> subprocess.CompletedProcess[str]:
    """The default `RunWithInput`: `subprocess.run` with `text` on stdin, locale pinned to C.

    `runner.run()` has no stdin parameter and this is the one caller that needs
    one, so it calls `subprocess.run` directly — the same §3 deviation
    `apply.DockerSql._mysql()` documents. Output is captured, never streamed:
    a package install under `sudo -S` is a fire-and-collect call whose exit
    code is the answer. `_c_locale_env()` for the same reason `ensure_docker()`
    uses it: sudo's own stderr is read by `_needs_password()`.

    `check=False` is deliberate and load-bearing, not a default written out for
    tidiness: `check=True` raises `CalledProcessError`, whose `repr()` renders
    the arguments it was built with, and a raise from here travels through a
    traceback into a log. The exit code is the answer; nothing needs to throw.
    """
    return subprocess.run(
        argv, input=text, text=True, capture_output=True, env=_c_locale_env(), check=False
    )


class SudoSession:
    """Asked once. `sudo -S -p ''` reads the password from stdin; every step gets it that way.

    Provisioning runs each package step as its own `sudo -n <cmd>`, and sudo's
    per-tty timestamp does not carry between them from a GUI process — so on a
    password-sudo box (clean Fedora, Arch) every step used to fail the same way.
    The bash path asked exactly once (`sudo -v` on one pty). This is that, without
    the pty: on the first "a password is required" the password is asked for
    through `ask`, checked with `sudo -S -p '' -v`, and then fed on stdin to every
    remaining privileged step. It never touches argv (`/proc/<pid>/cmdline` is
    world-readable), is never logged, and lives only as long as this object.

    Deliberately NOT a dataclass, it spells its own `__repr__`, and it does not
    hold the password in an attribute at all — see `_authorise()`. A
    `@dataclass` renders every field it has, so the generated `repr()` of this
    object would print the password into any log line, assertion or traceback
    that happens to render it.

    `asked` counts calls to `ask` and is a test seam: the promise "at most one
    dialog per `ensure_docker()`" is asserted on it, not inferred. `outcome`
    carries WHY there is no password, which a `bool` cannot (see `SudoOutcome`).
    """

    def __init__(
        self,
        ask: runner.Prompter,
        run_input: RunWithInput,
        *,
        attempts: int = 3,
        question: str = SUDO_PASSWORD_QUESTION,
    ) -> None:
        """`question` is what `ask` is handed: the install's, unless the caller has its own."""
        self._ask = ask
        self._question = question
        self._run_input = run_input
        self._attempts = attempts
        self._authorised: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None
        self.asked = 0
        self.outcome: SudoOutcome = "unasked"

    def __repr__(self) -> str:
        """Everything about this session except the one thing that must never be shown."""
        return f"SudoSession(asked={self.asked}, outcome={self.outcome!r})"

    def _authorise(self, password: str) -> None:
        """Keep the accepted password in a closure cell rather than in an attribute.

        `__repr__` closes the repr channel; this closes every channel that walks
        the instance dictionary instead — `vars(obj)`, `obj.__dict__`, a
        debugger's variable pane, any generic "dump this object" helper. The
        first version of this class stored it as `self._password`, and the
        canary test found it in `vars(session)` on the first run (2026-08-31).
        What is left there afterwards is a function object whose repr is a name
        and an address.
        """

        def feed(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            return self._run_input(self.argv(cmd), password + "\n")

        self._authorised = feed

    def argv(self, cmd: list[str]) -> list[str]:
        """`["sudo", "-S", "-p", "", *cmd]`: stdin password, empty prompt, no tty."""
        return ["sudo", "-S", "-p", "", *cmd]

    def run(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        """Run `cmd` under sudo, verified password on stdin (plus the newline sudo reads to).

        Raises rather than returning a failed `CompletedProcess` when there is
        no verified password: a caller that reads an exit code would record
        "this step failed" for a session that was never able to try, which is
        the same collapse `SudoOutcome` exists to prevent one level up. The
        message names the outcome, never the password.
        """
        if self._authorised is None:
            raise ProvisionError(f"sudo session has no verified password ({self.outcome})")
        return self._authorised(cmd)

    def verify(self) -> bool:
        """Ask for the password (up to `attempts` times) and prove it with `sudo -v`.

        True once a password has been accepted — repeat calls neither ask nor
        run anything. False when the user dismissed the dialog or left it empty,
        when every attempt was refused, or when `sudo` itself cannot run; that
        answer is remembered so the next privileged step does not re-open the
        dialog — that would ask more than once, which is the promise this class
        exists to keep. `outcome` says which of the four it was.
        """
        if self.outcome != "unasked":
            return self.outcome == "verified"
        for attempt in range(1, self._attempts + 1):
            self.asked += 1
            reply = self._ask(self._question)
            if not reply:
                logger.info("sudo password: declined by the user")
                self.outcome = "declined"
                return False
            try:
                proc = self._run_input(self.argv(["-v"]), reply + "\n")
            except OSError as exc:
                # Safe to interpolate: the password is on stdin, so nothing sudo
                # was called with — and therefore nothing this error names — is it.
                logger.warning(f"sudo could not be run: {exc}")
                self.outcome = "unavailable"
                return False
            if proc.returncode == 0:
                logger.info(f"sudo password accepted (attempt {attempt})")
                self._authorise(reply)
                self.outcome = "verified"
                return True
            logger.info(f"sudo password refused (attempt {attempt} of {self._attempts})")
        # `asked == 0` means the loop never ran (`attempts=0`): nobody was asked,
        # so this is a could-not-ask, not the machine refusing a password.
        self.outcome = "refused" if self.asked else "unavailable"
        return False

    def adopt(self, password: str) -> bool:
        """Take a password this run has just SET, proved with `sudo -v` like a typed one (T160).

        The Steam Deck case: `deck` has no password until one is set, and the
        repair sets it in the app (`set_own_password()`). Asking the user to type
        it a third time, straight after typing it twice, would be the dialog
        this class exists to ask only once — so the new password is handed in
        here instead of through `ask`, and `asked` stays 0.

        Proved rather than trusted: a password `passwd` accepted is not yet a
        password sudo accepts (a sudoers file that does not list the user, a
        PAM stack that refuses it), and a session that claimed `verified`
        without asking sudo would feed every later step a password nothing had
        checked. The same outcomes as `verify()`, and an outcome already
        settled is kept exactly as `verify()` keeps it.
        """
        if self.outcome != "unasked":
            return self.outcome == "verified"
        try:
            proc = self._run_input(self.argv(["-v"]), password + "\n")
        except OSError as exc:
            logger.warning(f"sudo could not be run: {exc}")
            self.outcome = "unavailable"
            return False
        if proc.returncode == 0:
            logger.info("sudo accepted the password this run set")
            self._authorise(password)
            self.outcome = "verified"
            return True
        logger.info("sudo refused the password this run set")
        self.outcome = "refused"
        return False


def _may_open_a_dialog(dry_run: bool, cancel: threading.Event | None) -> bool:
    """Whether this run is allowed to put a question to the user at all.

    Two runs are not. A `dry_run` exists to show a plan, and a plan that
    interrogates the user is not one. A cancelled run is over — and asking
    someone for their ROOT PASSWORD after they pressed Cancel is the worst
    version of asking too late, which is the failure this whole consent path
    was written to prevent.

    One predicate rather than the same two clauses written out twice: the
    docker-group question has refused a cancelled run since 2026-08-24, and
    when the sudo-password question was added beside it (7.1, D.2) its guard
    was spelled `not dry_run` alone. A cancelled run then asked no group
    question and demanded a password anyway (review, 2026-08-31). Both
    dialogs now consult this, so the next one added cannot drift the same way.
    """
    return not dry_run and not (cancel is not None and cancel.is_set())


_SUDO_NEEDS_PASSWORD_WORDS = ("password is required", "interactive authentication is required")
"""How `sudo -n` says it would have had to prompt, lower-cased, in the C locale.

Classic sudo says "sudo: a password is required". sudo-rs, the default sudo on
Ubuntu 25.10 and later (Kubuntu included), says "sudo: interactive
authentication is required" for the same case; a player on Kubuntu got no
password dialog and a list of failed steps until this read both.
"""


def _needs_password(stderr: str) -> bool:
    """`sudo -n`'s own verdict, read in the C locale `_c_locale_env()` pins.

    True when sudo (or sudo-rs) says it would have had to prompt; see
    `_SUDO_NEEDS_PASSWORD_WORDS`. Read from sudo rather than guessed from the
    exit code, because a package step can exit non-zero for a hundred reasons
    and only this one is worth opening a dialog for.
    """
    said = stderr.lower()
    return any(words in said for words in _SUDO_NEEDS_PASSWORD_WORDS)


def _sudo_skip_reason(outcome: SudoOutcome) -> str:
    """Why a privileged step did not run, in the words of the outcome that stopped it.

    Three answers, not two, all the way out to the report: the person gave no
    password, `sudo` rejected the one they gave, or `sudo` could never be asked
    at all. `_ensure_docker_linux()` files a skip under "needed a password"
    when its text says password — so the third one deliberately does NOT,
    because "run them in a terminal with sudo" is useless advice on a box whose
    `sudo` is what failed to run.
    """
    if outcome == "declined":
        return "needed a password and none was given"
    if outcome == "refused":
        return "the sudo password was refused"
    if outcome == "unavailable":
        return "sudo could not be run, so nothing was elevated"
    # `verify()` has just answered False, and every False path sets one of the
    # three above — so this is unreachable today. Spelled out rather than
    # asserted so a sixth `SudoOutcome` degrades to the old wording instead of
    # crashing a provisioning run.
    return "needed a password"


def _run_steps(
    do: RunCmd,
    commands: list[list[str]],
    *,
    sudo: bool,
    dry_run: bool,
    session: SudoSession | None = None,
) -> tuple[list[str], list[str]]:
    """Run `commands` in order; `done` and `skipped` carry the shown text (and why, for a skip).

    With `sudo`, each step is `sudo -n <cmd>` until one answers "a password is
    required" and a `session` is present: then the session asks once (its own
    promise), and that step and every later one run as `sudo -S -p '' <cmd>`
    with the password on stdin. No session keeps the old shape exactly — a skip
    whose text is sudo's own stderr. A session that could not get a password
    keeps the shape and replaces the text with which of the three it was.

    `elevated` is per call rather than read off the session, so a caller with
    `sudo=False` (the Windows and macOS installers) can be handed a verified
    session and still never take the privileged branch. The gate is the
    parameter, not the stderr: an unprivileged installer whose own error text
    happens to mention a password must not open a sudo dialog.
    """
    done: list[str] = []
    skipped: list[str] = []
    elevated = False
    for cmd in commands:
        shown = " ".join(cmd)
        if dry_run:
            skipped.append(f"(dry run) {shown}")
            continue
        unelevated = ""
        try:
            if sudo and elevated and session is not None:
                proc = session.run(cmd)
            else:
                proc = do(["sudo", "-n", *cmd] if sudo else cmd)
                if (
                    sudo
                    and proc.returncode != 0
                    and session is not None
                    and _needs_password(proc.stderr)
                ):
                    if session.verify():
                        elevated = True
                        proc = session.run(cmd)
                    else:
                        unelevated = _sudo_skip_reason(session.outcome)
        except OSError as exc:
            skipped.append(f"{shown}: {exc}")
            continue
        if proc.returncode == 0:
            done.append(shown)
        elif unelevated:
            skipped.append(f"{shown}: {unelevated}")
        else:
            skipped.append(f"{shown}: exit {proc.returncode} {proc.stderr.strip()}")
    return done, skipped


def ensure_docker(
    *,
    run: RunCmd | None = None,
    which: Callable[[str], str | None] | None = None,
    download: Downloader = download_verified,
    dry_run: bool = False,
    user: str | None = None,
    wait_seconds: float = _DOCKER_READY_TIMEOUT_SECONDS,
    cancel: threading.Event | None = None,
    ask: runner.Prompter | None = None,
    run_input: RunWithInput | None = None,
) -> ProvisionReport:
    """Make sure a Docker daemon is reachable, installing what the OS needs (README §3b).

    Linux: Docker Engine through the distro package manager (under `sudo -n`;
    when that needs a password and `ask` is given, the password is asked for
    ONCE and fed on stdin to every remaining step — `SudoSession`; without
    `ask` the skip is reported with the commands to paste). `run_input` is the
    stdin-feeding seam, defaulting to `_run_with_input()`. The
    docker-group join is asked for through `ask` BEFORE anything privileged
    runs, and declined whenever there is nobody to ask; the answer is on the
    report as `docker_group`. Windows and macOS ignore `ask` — Docker Desktop
    manages its own access there and neither path touches a Unix group. Windows:
    WSL2 (`ensure_wsl2()`) then Docker Desktop (download + silent install,
    elevated), then start it at wherever `find_docker_desktop()` says it is.
    macOS: Docker Desktop (download .dmg, copy Docker.app, open it).
    Returns a `ProvisionReport`; with `dry_run=True` nothing runs and the report
    lists every step as skipped so the UI can show the plan. `cancel`, when set,
    interrupts the ready-poll early (the poll still returns the latest check).
    """
    # The default runner pins the messages locale — see `_c_locale_env()` — and
    # is a `_DefaultRunner` so the `docker info` probes along the way can be
    # bounded without bounding the package install they share it with. An
    # injected `run` is the caller's business and is left alone, bound included.
    do: RunCmd = run if run is not None else _DefaultRunner(_c_locale_env(), follow_target=True)
    current = detect()
    if docker_ready(do):
        logger.info("ensure_docker(): daemon already reachable")
        return ProvisionReport(current, done=("docker already running",), docker_ready=True)
    from yulon import engine as engine_seam

    if current == "linux" and engine_seam.is_podman():
        return _ensure_podman(do, wait_seconds, cancel)
    if current == "linux" and engine_seam.is_docker_rootless():
        return _ensure_docker_rootless_linux(
            do,
            which,
            dry_run,
            _linux_user(user),
            wait_seconds,
            cancel,
            ask,
            run_input,
            explicit_user=user is not None,
        )
    if current == "linux":
        return _ensure_docker_linux(
            do, which, dry_run, _linux_user(user), wait_seconds, cancel, ask, run_input
        )
    if current == "windows":
        return _ensure_docker_windows(do, which, download, dry_run, wait_seconds, cancel)
    if engine_seam.is_orbstack():
        return _ensure_orbstack_macos(do, which, download, dry_run, wait_seconds, cancel)
    if (
        ask is not None
        and _may_open_a_dialog(dry_run, cancel)
        and engine_seam.configured_preference() == "auto"
    ):
        reply = ask(MACOS_RUNTIME_QUESTION)
        if reply is None:
            return ProvisionReport(
                "macos",
                manual_steps=("Container runtime selection was cancelled; nothing was installed.",),
            )
        normalized = reply.strip().lower()
        if normalized in ("", "y", "yes"):
            choose_orbstack = True
        elif normalized in ("n", "no"):
            choose_orbstack = False
        else:
            return ProvisionReport(
                "macos",
                manual_steps=("Container runtime selection was cancelled; nothing was installed.",),
            )
        chosen = "orbstack" if choose_orbstack else "docker-desktop"
        engine_seam.set_runtime_preference(chosen, persist=False)
        if docker_ready(do):
            return ProvisionReport("macos", done=("docker already running",), docker_ready=True)
        if choose_orbstack:
            return _ensure_orbstack_macos(do, which, download, dry_run, wait_seconds, cancel)
    return _ensure_docker_macos(do, download, dry_run, wait_seconds, cancel)


def _linux_user(explicit: str | None) -> str:
    """Whose name goes in the consent dialog, and whose account gets the group.

    `SUDO_USER` names the INVOKER, and that is only the right answer when this
    process is actually running as root — which is the `sudo yulon` case it was
    added for. Under `sudo -u alice yulon` the process runs as **alice** while
    `SUDO_USER` says **bob**: the old chain offered bob root-equivalent access
    he never asked for, joined an account that is not the one making the docker
    calls, and left alice still unable to use Docker. Group membership is
    evaluated against the calling process's own credentials, so that join was
    both wrong and useless.

    So `SUDO_USER` is trusted only behind an effective-uid check, and the
    process's real identity is preferred over any environment variable — the
    environment is what an escalation tool rewrites, `geteuid()` is not.
    `DOAS_USER` is read in the same breath because `doas` exports it and
    otherwise a `doas yulon` lands on "root" the same way (unverified from
    this side — no `doas` box here; a claim to check).

    Found by a review that held it after the author had held it as too narrow:
    the `doas` half needs a tool this audience does not use, the `sudo -u` half
    needs nothing at all (2026-08-24).
    """
    if explicit:
        return explicit
    geteuid = getattr(os, "geteuid", None)
    euid = geteuid() if geteuid is not None else None
    if euid == 0:
        for named_by in ("SUDO_USER", "DOAS_USER"):
            invoker = os.environ.get(named_by)
            if invoker:
                return invoker
    if euid is not None:
        try:
            # Imported dynamically for the same reason `_registry_search_path()`
            # imports `winreg` that way, and the reason `runner.open_pty()`
            # fetches `os.openpty` that way: the module is POSIX-only and this
            # file is type-checked for BOTH platforms.
            #
            # THE TWO OBVIOUS SPELLINGS ARE EACH RED WHERE THE OTHER IS GREEN.
            # `import pwd` + a direct call is `Module has no attribute
            # "getpwuid"` on Windows, where the stub does not resolve. Adding
            # `# type: ignore[attr-defined]` fixes that and is then an
            # `unused-ignore` error on Linux, where it does — `pyproject.toml`
            # sets `warn_unused_ignores = true`. This project is developed on
            # Windows and its CI runs Linux, so each spelling passes for its
            # author and fails for everyone else; both have now shipped and
            # both have been reverted (2026-08-24). A dynamic import is `Any`,
            # so neither checker has anything to say, and `str()` is what keeps
            # the promise this signature makes.
            pwd = importlib.import_module("pwd")
            return str(pwd.getpwuid(euid).pw_name)
        except (ImportError, KeyError):
            logger.info(f"no passwd entry for uid {euid}; falling back to the environment")
    # `deck` last: it is the SteamOS default this project targets, and a wrong
    # guess here is a name in a question rather than an action.
    return os.environ.get("USER") or os.environ.get("USERNAME") or "deck"


def _ensure_podman(
    do: RunCmd,
    wait_seconds: float,
    cancel: threading.Event | None = None,
) -> ProvisionReport:
    """Wake rootless Podman's socket and wait for the daemon, installing nothing (T887).

    Only under the `YULON_ENGINE=podman` switch: `ensure_docker()` answers
    early when a daemon is already reachable, and this is what a Linux run
    reaches otherwise. It never installs a package, joins a group, or runs
    anything as root — waking the per-user socket is the whole of it — so a
    box without Podman is refused in words rather than given Docker beside it.
    """
    from yulon import docker as docker_seam

    started = do(list(PODMAN_SOCKET_START_COMMAND))
    ready = _wait_docker_ready(do, min(wait_seconds, 30.0), 2.0, cancel)
    if ready:
        return ProvisionReport("linux", done=("podman socket started",), docker_ready=True)
    detail = (started.stdout.strip() + "\n" + started.stderr.strip()).strip()
    raise docker_seam.DockerRefusal(PODMAN_NOT_READY_SENTENCE, detail=detail)


def _ensure_docker_rootless_linux(
    do: RunCmd,
    which: Callable[[str], str | None] | None,
    dry_run: bool,
    user: str,
    wait_seconds: float,
    cancel: threading.Event | None = None,
    ask: runner.Prompter | None = None,
    run_input: RunWithInput | None = None,
    *,
    explicit_user: bool = False,
    home: Path | None = None,
    subuid_path: Path = Path("/etc/subuid"),
    subgid_path: Path = Path("/etc/subgid"),
) -> ProvisionReport:
    """Provision or start Docker Rootless on Linux without `docker`-group escalation.

    Package installation (when `on_board == "none"`) runs once under consented
    `sudo`; daemon registration and `systemctl --user` run strictly as the
    unprivileged user so nothing is written into `/root` and no root-equivalent
    group membership is granted.
    """
    from yulon import engine as engine_seam

    find = which if which is not None else _which
    user_home = home if home is not None else Path.home()
    unit_file = user_home / ".config" / "systemd" / "user" / "docker.service"
    on_board = linux_docker_on_board(find)
    if unit_file.exists() or on_board == "rootless":
        if not dry_run:
            engine_seam.set_runtime_preference("docker-rootless", persist=False)
        return _start_user_service(
            do,
            DOCKER_ROOTLESS_START_COMMAND,
            "Docker Engine (rootless)",
            dry_run,
            wait_seconds,
            cancel,
            ask,
        )
    if on_board != "none":
        setuptool = find("dockerd-rootless-setuptool.sh")
        daemon_sh = find("dockerd-rootless.sh")
        if not setuptool and not daemon_sh:
            return ProvisionReport("linux", manual_steps=(DOCKER_OTHER_ENGINE_STEP,))
        commands: list[list[str]] = []
    else:
        if is_image_based():
            return ProvisionReport("linux", manual_steps=(DOCKER_IMAGE_BASED_STEP,))
        pm = linux_package_manager(find)
        if pm is None:
            return ProvisionReport(
                "linux",
                manual_steps=(
                    "No supported package manager (pacman/apt/dnf/zypper) found. Install Docker "
                    "Engine (rootless) by hand: https://docs.docker.com/engine/security/rootless/",
                ),
            )
        commands = docker_rootless_commands(pm, steamos=is_steamos())

    geteuid = getattr(os, "geteuid", None)
    uid = geteuid() if (not explicit_user and geteuid is not None and geteuid() != 0) else None
    subids = subid_allocation(user, uid=uid, subuid_path=subuid_path, subgid_path=subgid_path)
    if subids.ambiguous_reason:
        return ProvisionReport("linux", manual_steps=(subids.ambiguous_reason,))
    if not subids.satisfied and subids.command is not None:
        commands = [*commands, subids.command]

    if commands and not dry_run:
        refusal = _root_consent(commands, DOCKER_ROOTLESS_INSTALL_QUESTION, ask, cancel)
        if refusal is not None:
            return refusal

    session: SudoSession | None = None
    if commands and ask is not None and _may_open_a_dialog(dry_run, cancel):
        session = SudoSession(ask, run_input if run_input is not None else _run_with_input)

    done, skipped = (
        _run_steps(do, commands, sudo=True, dry_run=dry_run, session=session)
        if commands
        else ([], [])
    )

    if dry_run:
        skipped.append("(dry run) systemctl --user enable --now docker.service")
        return ProvisionReport("linux", tuple(done), tuple(skipped))

    if skipped:
        password = [s for s in skipped if "password" in s.lower() or _needs_password(s)]
        failed = [s for s in skipped if s not in password]
        manual: list[str] = []
        if failed:
            manual.append(docker_setup_remedy(failed, steamos=is_steamos()))
            manual.append("Some steps did not run: " + "; ".join(failed))
        if password:
            unrun = "; ".join(_step_command(s) for s in password)
            lead = "Some steps needed a password"
            if session is not None and session.outcome == "refused":
                lead = "Some steps needed a password and sudo refused the one given"
            manual.insert(0, f"{lead}; run them in a terminal with sudo: {unrun}")
        return ProvisionReport("linux", tuple(done), tuple(skipped), tuple(manual))

    engine_seam.set_runtime_preference("docker-rootless", persist=False)

    setuptool = find("dockerd-rootless-setuptool.sh")
    user_steps: list[list[str]]
    if setuptool is not None and not unit_file.exists():
        user_steps = [
            [setuptool, "install", "--skip-iptables"],
            ["systemctl", "--user", "enable", "--now", "docker.service"],
        ]
    else:
        daemon_script = find("dockerd-rootless.sh") or "/usr/bin/dockerd-rootless.sh"
        try:
            write_rootless_user_unit(unit_file, daemon_script=daemon_script)
        except OSError as exc:
            skipped.append(f"write {unit_file}: {exc}")
            return ProvisionReport(
                "linux",
                tuple(done),
                tuple(skipped),
                (f"Yu'lon could not write the user service file {unit_file}: {exc}",),
            )
        user_steps = [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", "docker.service"],
        ]

    u_done, u_skipped = _run_steps(do, user_steps, sudo=False, dry_run=False)
    done.extend(u_done)
    skipped.extend(u_skipped)
    ready = _wait_docker_ready(do, min(wait_seconds, 30.0), 2.0, cancel)
    manual_out: list[str] = []
    if not ready:
        if apparmor_restricts_rootlesskit():
            manual_out.append(
                "Ubuntu's AppArmor user-namespace restriction blocked rootlesskit from starting "
                "Docker Rootless. Allow /usr/bin/rootlesskit in AppArmor (or switch to Docker "
                "Engine in Yu'lon's Settings), then press Install again."
            )
        else:
            manual_out.append(
                "Docker Rootless was set up, but its per-user service is not answering yet. "
                "Log out and back in once so your user session picks up the new subuid mapping "
                "and user service, or start Docker Rootless in Yu'lon's Settings."
            )
    return ProvisionReport("linux", tuple(done), tuple(skipped), tuple(manual_out), False, ready)


def _ensure_docker_linux(
    do: RunCmd,
    which: Callable[[str], str | None] | None,
    dry_run: bool,
    user: str,
    wait_seconds: float,
    cancel: threading.Event | None = None,
    ask: runner.Prompter | None = None,
    run_input: RunWithInput | None = None,
) -> ProvisionReport:
    """Install Docker Engine, and join the docker group only if asked and told yes.

    The order matters and is the whole fix. Consent is settled BEFORE the first
    privileged command, not after the package install: the roadmap requires the
    question "before any docker-group join or privileged provisioning step",
    and asking first also puts the dialog in front of someone who just clicked
    Install rather than several minutes into an `apt-get`.

    Declining the group is not declining Docker. The engine is installed either
    way — that is the disclosed part of "the app installs everything" — and
    what the user keeps is the choice about their own machine's security.

    The sudo password is the second and last question on this path, and it is
    asked only after the group question — the consent dialog must not be
    preceded by a password prompt for steps the user has not yet heard about.
    A dry run builds no session: it runs nothing, so it may ask nothing.
    """
    on_board = linux_docker_on_board(which)
    if on_board == "other":
        # A docker program with nothing Yu'lon knows how to start: a snap, a static
        # install, a bare client. Installing another engine beside it is how
        # `docker.io` came to be tried over docker-ce (T700), so nothing is offered.
        return ProvisionReport("linux", manual_steps=(DOCKER_OTHER_ENGINE_STEP,))
    if on_board == "desktop":
        return _start_user_service(
            do, DOCKER_DESKTOP_START_COMMAND, "Docker Desktop", dry_run, wait_seconds, cancel, ask
        )
    if on_board == "rootless":
        return _start_user_service(
            do,
            DOCKER_ROOTLESS_START_COMMAND,
            "Docker Engine (rootless)",
            dry_run,
            wait_seconds,
            cancel,
            ask,
        )

    if on_board == "none" and is_image_based():
        # No dnf install and no usermod here (T796): the root filesystem is an image, and
        # the advice for a Docker service on a normal Fedora is wrong. Say so, run nothing.
        return ProvisionReport("linux", manual_steps=(DOCKER_IMAGE_BASED_STEP,))

    steamos = is_steamos()
    pm = linux_package_manager(which)
    if on_board in ("service", "snap"):
        starts = DOCKER_START_COMMANDS if on_board == "service" else DOCKER_SNAP_START_COMMANDS
        commands = [list(argv) for argv in starts]
        question = DOCKER_START_QUESTION
    elif pm is None:
        return ProvisionReport(
            "linux",
            manual_steps=(
                "No supported package manager (pacman/apt/dnf/zypper) found. Install Docker "
                "Engine by hand: https://docs.docker.com/engine/install/",
            ),
        )
    else:
        commands = docker_engine_commands(pm, steamos=steamos)
        question = DOCKER_INSTALL_QUESTION

    # The first question, and the only one before anything runs as root: what is
    # about to run is named, and a sudo that needs no password does not stand in
    # for the answer (T700). Nobody to ask, a no, a dismissed dialog and a
    # cancelled run all run nothing.
    if on_board == "service" and not dry_run and _docker_service_active(do):
        # The engine IS running, so starting it is not the cure and no root command is
        # asked about: what keeps this account out is the docker group, which is the
        # question that follows (T700 review).
        commands = []
    elif not dry_run:
        refusal = _root_consent(commands, question, ask, cancel)
        if refusal is not None:
            return refusal

    consent = _settle_docker_group(do, user, dry_run, cancel, ask)

    # One session for the whole run, built after the consent question and only
    # by a run that may open a dialog at all — the same gate `_settle_docker_group()`
    # puts on the group question, not a second spelling of half of it. It is
    # what keeps the promise of a single dialog: both `_run_steps()` calls
    # below share it, so the `usermod` reuses the password the package steps
    # already established rather than opening a second one.
    session: SudoSession | None = None
    if ask is not None and _may_open_a_dialog(dry_run, cancel):
        session = SudoSession(ask, run_input if run_input is not None else _run_with_input)

    done, skipped = _run_steps(do, commands, sudo=True, dry_run=dry_run, session=session)
    joined_ok = False
    if consent == "granted":
        # The one place this argv is built. `docker_engine_commands()` no
        # longer contains it, so there is no ungated path to it at all.
        joined, refused = _run_steps(
            do,
            [["usermod", "-aG", "docker", user]],
            sudo=True,
            dry_run=dry_run,
            session=session,
        )
        joined_ok = bool(joined) and not refused
        done, skipped = [*done, *joined], [*skipped, *refused]
    elif dry_run:
        skipped.append(f"(dry run) usermod -aG docker {user} (asks first)")

    ready = False if dry_run else _wait_docker_ready(do, min(wait_seconds, 30.0), 2.0, cancel)

    # What HAPPENED, not what was agreed to. `consent` answers the question;
    # whether the command that follows it worked is a separate fact, and telling
    # a user to log out and back in because they said yes — when the join failed
    # — sends them round a loop that ends in the same failure. The report now
    # carries this rather than `consent`, so the support JSON cannot claim a
    # membership the machine does not have.
    outcome: DockerGroupOutcome = (
        "join-failed" if consent == "granted" and not joined_ok else consent
    )

    # A skip is reported by its real cause, not by the likeliest one. `sudo -n`
    # announces the password case itself ("a password is required"), and
    # `_run_steps` keeps that stderr in the record — so the two have always been
    # distinguishable and the guess was never needed. Measured in a container on
    # yulon-ubuntu (2026-08-24): `systemctl` was simply absent, and the user was
    # told to re-run it in a terminal with sudo, which fails identically.
    #
    # Split before the manual steps are worded, not after, because WHICH step
    # failed first decides what the docker-group sentence may say: `skipped` is
    # in execution order (package steps, then `usermod`), so `failed[0]` is the
    # first link of the chain and everything after it is a consequence (T57).
    password = (
        [] if dry_run else [s for s in skipped if "password" in s.lower() or _needs_password(s)]
    )
    failed = [] if dry_run else [s for s in skipped if s not in password]
    group_blocked = bool(failed) and not _step_command(failed[0]).startswith("usermod ")

    manual: list[str] = []
    if outcome == "granted":
        # `already-member` deliberately does NOT append this, though
        # `DockerGroupOutcome` says it may. It was added here for one phase and
        # the result was that a member read the instruction twice: once inside
        # `installer.docker_unavailable()`'s sentence for that outcome, and once
        # as this step appended after it — with the clause written for the user
        # who has ALREADY logged out sitting between the two, so the message
        # answered its own escape hatch by repeating the advice it had just
        # ruled out (review, 2026-08-31). Nothing is lost by leaving it out: an
        # `already-member` report is only produced when no daemon answered, and
        # that report always reaches the sentence, which says it once.
        manual.append(DOCKER_GROUP_RELOGIN_STEP.format(user=user))
    elif outcome == "join-failed":
        blocked = DOCKER_GROUP_JOIN_BLOCKED_STEP if group_blocked else DOCKER_GROUP_JOIN_FAILED_STEP
        manual.append(blocked.format(user=user))
    elif outcome == "declined":
        manual.append(DOCKER_GROUP_DECLINED_STEP.format(user=user))
    elif outcome == "not-asked":
        manual.append(DOCKER_GROUP_UNASKED_STEP.format(user=user))
    if skipped and not dry_run:
        if failed:
            # The remedy goes in front of the enumeration it is drawn from, so
            # the first thing read is the thing to do. The list stays because a
            # support log needs every exit code; it is evidence, not the advice.
            manual.insert(0, "Some steps did not run: " + "; ".join(failed))
            if group_blocked or outcome != "join-failed":
                # A run where the group join is the FIRST failure needs no
                # second sentence: `DOCKER_GROUP_JOIN_FAILED_STEP` already names
                # that step and gives the command, and it is the right advice
                # there. Adding the generic remedy too would print the same
                # `usermod` twice in one message.
                manual.insert(0, docker_setup_remedy(failed, steamos=steamos))
        if password:
            # Not `failed`, which is now the list of real failures above: this
            # is the other half of the split, and reusing that name would make
            # the remedy line's source a string of command names.
            unrun = "; ".join(_step_command(s) for s in password)
            # The reason, not just the command list. `_run_steps()` writes three
            # different sentences into `skipped` (`_sudo_skip_reason()`) and this
            # line used to keep only the part BEFORE the colon — so a dismissed
            # dialog and three wrong passwords, which the type keeps apart all
            # the way to `SudoOutcome`, arrived at the user as the same
            # sentence, and the one whose remedy is "type it correctly" read as
            # the one whose remedy is "go and type it in a terminal". The
            # distinction was carried the whole way and then dropped in the last
            # line that renders it (merge review, 2026-08-31).
            lead = "Some steps needed a password"
            if session is not None and session.outcome == "refused":
                lead = "Some steps needed a password and sudo refused the one given"
            manual.insert(0, f"{lead}; run them in a terminal with sudo: {unrun}")
    return ProvisionReport(
        "linux", tuple(done), tuple(skipped), tuple(manual), False, ready, outcome
    )


def _sudo_lines(commands: list[list[str]]) -> str:
    """The plan as it would be typed: one `sudo ...` per line, for a question."""
    return "\n".join("  sudo " + " ".join(argv) for argv in commands)


def _root_consent(
    commands: list[list[str]],
    question: str,
    ask: runner.Prompter | None,
    cancel: threading.Event | None,
) -> ProvisionReport | None:
    """Put the root question; None means a deliberate yes, anything else is the report to return.

    Nothing has run when this returns a report, so `done` is empty and the manual
    step says how to do it by hand. `docker_group` stays `not-asked`: the group
    question is not put to someone who has just refused the engine.
    """
    by_hand = "\n".join("sudo " + " ".join(argv) for argv in commands)
    if not _may_open_a_dialog(False, cancel):
        # A cancelled run is over; the caller reads the cancel, not this report.
        return ProvisionReport("linux", docker_group="not-asked")
    if ask is None:
        return ProvisionReport(
            "linux",
            manual_steps=(DOCKER_NO_ASKER_STEP.format(commands=by_hand),),
            docker_group="not-asked",
        )
    text = question.format(
        commands=_sudo_lines(commands), packages=", ".join(_packages_in(commands))
    )
    answer = _explicit_yes(ask(text))
    logger.info(f"root provisioning consent: {'granted' if answer else 'declined'}")
    if answer:
        return None
    return ProvisionReport(
        "linux",
        manual_steps=(DOCKER_DECLINED_STEP.format(commands=by_hand),),
        docker_group="not-asked",
    )


def _start_user_service(
    do: RunCmd,
    command: list[str],
    label: str,
    dry_run: bool,
    wait_seconds: float,
    cancel: threading.Event | None,
    ask: runner.Prompter | None,
) -> ProvisionReport:
    """Start a per-user Docker service (Desktop, rootless) after a yes; no root, no install."""
    shown = " ".join(command)
    if dry_run:
        return ProvisionReport("linux", skipped=(f"(dry run) {shown}",))
    if not _may_open_a_dialog(dry_run, cancel):
        return ProvisionReport("linux")
    by_hand = f"Start {label}, or run:\n{shown}"
    if ask is None:
        return ProvisionReport("linux", manual_steps=(by_hand,))
    question = DOCKER_USER_START_QUESTION.format(label=label, commands="  " + shown)
    if not _explicit_yes(ask(question)):
        return ProvisionReport("linux", manual_steps=(f"{label} was left stopped. {by_hand}",))
    done, skipped = _run_steps(do, [list(command)], sudo=False, dry_run=False)
    ready = _wait_docker_ready(do, min(wait_seconds, 30.0), 2.0, cancel)
    manual = () if ready else (f"{label} did not answer yet. {by_hand}",)
    return ProvisionReport("linux", tuple(done), tuple(skipped), manual, False, ready)


def _settle_docker_group(
    do: RunCmd,
    user: str,
    dry_run: bool,
    cancel: threading.Event | None,
    ask: runner.Prompter | None,
) -> DockerGroupOutcome:
    """Decide the docker-group question without running anything privileged.

    Every branch that is not a deliberate yes is a no. Four events, and
    deliberately THREE names for them: `already-member`, `declined`, and
    `not-asked` — which covers a cancelled run, a dry run and a run with nobody
    to ask alike, because all three mean the same thing to someone reading a
    report: the question was never put. (This docstring claimed four names for
    four events until an audit read the branches, 2026-08-24. `granted` and
    `join-failed` are the two yes-shaped outcomes and belong to the caller, not
    to this function.)

    A cancelled run never opens a dialog. A `dry_run` never opens one either —
    it exists to show a plan, and a plan that interrogates the user is not one.
    """
    if not _may_open_a_dialog(dry_run, cancel):
        # `dry_run` shows a plan, so it runs nothing at all — not even the
        # harmless `id`. A cancelled run does not open a dialog either. The
        # same predicate gates the sudo-password dialog in the caller.
        return "not-asked"
    if _docker_group_member(do, user):
        return "already-member"
    if ask is None:
        return "not-asked"
    answer = _explicit_yes(ask(DOCKER_GROUP_QUESTION.format(user=user)))
    logger.info(f"docker group consent for {user}: {'granted' if answer else 'declined'}")
    return "granted" if answer else "declined"


# ------------------------------------------- Docker after a SteamOS update (T160)
#
# A SteamOS update writes a fresh system image, and every package pacman put on
# the old one -- Docker included -- is gone with it. The server folders and the
# app's own records survive, so the Server tab is left with an install it knows
# about and no `docker` to ask. Dad's MMO Lab answered that with a script,
# `archive/guides/Steam-Update-Fix/fix-after-update.sh`, run by hand in Konsole.
# This is the same repair, in the script's order, run through the app's own
# elevation and asked through its own dialogs.

STEAMOS_DOCKER_REPAIR_LABEL = "Reinstall Docker after a SteamOS update…"
"""The Server tab's button, named here because the report's sentences name it too."""

STEAMOS_DOCKER_REPAIR_QUESTION = (
    "A SteamOS update puts this Deck's system files back the way Valve ships them, and that "
    "removes Docker, which your servers run on. Yu'lon can put it back the way the Dad's MMO "
    "Lab fix script does:\n"
    "\n"
    "  • switch off SteamOS's read-only lock on the system files. It stays off afterwards; the "
    "next SteamOS update switches it back on.\n"
    "  • reset the package keyring, then reinstall Docker and start it.\n"
    "\n"
    "About the keyring reset: it deletes /etc/pacman.d/gnupg, where this Deck keeps the keys "
    "that packages are checked against, and rebuilds it with the standard Arch Linux and "
    "SteamOS keys. Any keys you added yourself are removed, and you will need to add them "
    "again. On a normal Steam Deck nothing else changes.\n"
    "\n"
    "Nothing here touches your server folders.\n"
    "\n"
    "Reinstall Docker now? (y/n): "
)
"""The one question the repair asks before anything runs, and it carries the keyring warning.

Owner's decision (2026-09-27): the keyring is reset on EVERY repair, as the
upstream script does, so the warning belongs in the question that consents to
the repair rather than in a second question asked half way through it. The
script's own warning box, in plain words: what is deleted, what it is rebuilt
with, what is lost, and that a normal Deck loses nothing.

The `(y/n)` is what `ui.widgets.prompt.is_secret()` reads to leave the answer
unmasked, exactly as it does for `DOCKER_GROUP_QUESTION`.
"""

STEAMOS_DOCKER_GONE_HELP = (
    "Docker is not on this Steam Deck any more: a SteamOS update removes it. Press "
    f'"{STEAMOS_DOCKER_REPAIR_LABEL}" to put it back; your server folder is not touched.'
)
"""What a Start that found no `docker` says on a Deck, in place of `DOCKER_CLI_MISSING_HELP`."""

STEAMOS_DOCKER_REPAIR_NOT_STEAMOS = (
    "Nothing was changed: this machine is not running SteamOS, and this repair is only for a "
    "Steam Deck whose Docker a SteamOS update removed."
)

STEAMOS_DOCKER_REPAIR_DOCKER_PRESENT = (
    "Nothing was changed: the docker command is on this Deck, so there is no Docker for this "
    "repair to put back. Press Refresh, then Start."
)

STEAMOS_DOCKER_REPAIR_BUSY = (
    "Nothing was changed: Docker is already being reinstalled from another server's tab. "
    "Wait for that to finish, then press Refresh."
)

STEAMOS_DOCKER_REPAIR_STOPPED_EARLY = (
    "You stopped the reinstall before anything ran, so nothing was changed."
)

STEAMOS_DOCKER_REPAIR_STOPPED_AT = (
    'You stopped the reinstall. It stopped before "{step}"; nothing from there on ran, and '
    "Docker is not back yet."
)

STEAMOS_DOCKER_REPAIR_DECLINED_STEP = (
    "You said no, so nothing was changed. Docker is still missing, and the server cannot start "
    f'until it is back: press "{STEAMOS_DOCKER_REPAIR_LABEL}" when you are ready.'
)

STEAMOS_SET_PASSWORD_QUESTION = (
    "Reinstalling Docker needs administrator rights, which on a Steam Deck means a sudo "
    "password — and '{user}' has none yet, so sudo cannot be used at all.\n"
    "\n"
    "Yu'lon can set one for '{user}' now. It becomes this Deck's administrator password: "
    "whatever asks for administrator rights later (sudo in Konsole, for one) wants it, so "
    "choose one you will remember.\n"
    "\n"
    "Set a password for '{user}' now? (y/n): "
)
"""Asked only when sudo needs a password AND `passwd -S` says the account has none (`NP`).

Owner's decision (2026-09-27): offer to set it in the app. The `(y/n)` keeps
the answer unmasked; the two questions after it carry no such token, so
`is_secret()` masks them.
"""

STEAMOS_NEW_PASSWORD_QUESTION = (
    "Choose the new password for {user}. A very short one may be refused by this Deck:"
)
STEAMOS_NEW_PASSWORD_AGAIN = "Type the new password for {user} again:"
STEAMOS_PASSWORDS_DIFFER = "The two passwords were not the same. "
"""Put in front of the first question again when the two answers differ."""

_NEW_PASSWORD_ATTEMPTS = 3
"""How many times the pair is asked before the in-app route gives way to Konsole."""

STEAMOS_SET_PASSWORD_BY_HAND_STEP = (
    "Nothing was changed: reinstalling Docker needs a sudo password, and {user} has none yet. "
    "To set one yourself: switch to Desktop Mode, open Konsole, type this, press Enter and "
    "choose a password:\n"
    "passwd\n"
    f'Then press "{STEAMOS_DOCKER_REPAIR_LABEL}" again and give it that password.'
)

STEAMOS_DOCKER_BACK_STEP = "Docker is back and running. Press Start to bring the server up again."
"""The script ended on `cd ~/wow-server && docker compose up -d`, which is not how Yu'lon starts
a server and names a folder a Yu'lon install need not be in (T160)."""

STEAMOS_READONLY_LEFT_OFF_STEP = (
    "SteamOS's read-only lock on the system files was switched off for this and has been left "
    "off, as the Dad's MMO Lab fix script leaves it; the next SteamOS update switches it back "
    "on. To switch it on now: sudo steamos-readonly enable."
)
"""Said on every run that switched the lock off: T57's rule that touching it has to be visible."""

STEAMOS_DOCKER_NOT_STARTED_STEP = (
    "Docker was reinstalled but it did not start. Restart the Steam Deck, then press "
    f'"{STEAMOS_DOCKER_REPAIR_LABEL}" again.'
)

STEAMOS_DOCKER_SESSION_STEP = (
    "Docker is running, but this Yu'lon was started before your account could use it. Restart "
    "Yu'lon (log out and back in if that is not enough), then press Start."
)
"""The daemon is `active` but `docker info` does not answer: the socket refuses this process."""

STEAMOS_DOCKER_NEEDS_PASSWORD_STEP = (
    "Nothing was reinstalled, because sudo did not run the first step: {why}. Press "
    f'"{STEAMOS_DOCKER_REPAIR_LABEL}" again and give this Deck\'s sudo password.'
)

STEAMOS_DOCKER_STOPPED_STEP = (
    'Stopped at "{step}", so Docker was not reinstalled. Nothing after it ran. Check that the '
    f'Deck is online and press "{STEAMOS_DOCKER_REPAIR_LABEL}" again; if it stops at the same '
    "step twice, restart the Deck first."
)


def steamos_docker_removed(which: Callable[[str], str | None] | None = None) -> bool:
    """SteamOS, and no `docker` command at all: what a SteamOS update leaves behind (T160).

    Stateless on purpose. The package lives on the system image, so an update
    takes the command with it, and nothing else on a Deck removes it — a
    stopped service or a missing group still leaves `docker` on PATH, and gets
    the ordinary advice rather than a reinstall and a keyring reset. Asking the
    tab it is shown on is what supplies "Docker worked here once": the tab
    exists because an install was made or adopted.

    Two local reads, no subprocess, so it can be asked on the GUI thread.
    """
    find = which if which is not None else _which
    return is_steamos() and find("docker") is None


def steamos_docker_repair_commands(*, devmode: bool) -> list[tuple[list[str], bool]]:
    """The repair's (sudo-less) commands, each with whether a failure is carried past.

    The upstream script's order, with its three tolerated steps tolerated and
    everything else stopping the run the way its `set -e` did:

    1. `steamos-readonly disable`.
    2. The keyring reset, EVERY time (owner, 2026-09-27): `rm -rf
       /etc/pacman.d/gnupg`, `pacman-key --init`, `pacman-key --populate
       archlinux holo` — the script's two `--populate` calls as one, which is
       the spelling T57's advice already uses.
    3. `steamos-devmode enable` when the Deck has it; a failure is carried past,
       as the script's `|| print_warning` does. Owner's choice to keep it.
    4. `pacman -Sy archlinux-keyring`, carried past on failure (the script warns).
    5. Docker itself, with `docker-buildx`: `compose build` needs BuildKit, and
       `docker_engine_commands()` installs it for the same reason.
    6. `systemctl daemon-reload`, then `systemctl enable --now docker`.

    **No `steamos-readonly enable` at the end, and that is deliberate.** The
    owner chose to match the upstream script, which leaves the lock off
    (2026-09-27). The other two SteamOS paths — `firewall_commands()`' ufw
    install and `docker_engine_commands()` — still relock, and are not changed
    by this. The report says the lock was left off (`STEAMOS_READONLY_LEFT_OFF_STEP`).
    """
    commands: list[tuple[list[str], bool]] = [
        (["steamos-readonly", "disable"], False),
        (["rm", "-rf", "/etc/pacman.d/gnupg"], False),
        (["pacman-key", "--init"], False),
        (["pacman-key", "--populate", "archlinux", "holo"], False),
    ]
    if devmode:
        commands.append((["steamos-devmode", "enable"], True))
    commands += [
        (["pacman", "-Sy", "--noconfirm", "archlinux-keyring"], True),
        (["pacman", "-Sy", "--noconfirm", "docker", "docker-compose", "docker-buildx"], False),
        (["systemctl", "daemon-reload"], False),
        (["systemctl", "enable", "--now", "docker"], False),
    ]
    return commands


@dataclass(frozen=True)
class PasswordChange:
    """What `passwd` said when it was asked to set a password. Never the password itself."""

    ok: bool
    said: tuple[str, ...] = ()
    interrupted: bool = False
    """`passwd` was stopped part way — its time ran out, or the repair was stopped.

    Which is the one case where `ok` cannot say whether the password changed:
    `passwd` may have written it just before it was stopped. The caller asks
    `passwd -S` rather than guessing (T160 review).
    """


PasswordSetter = Callable[[str], PasswordChange]

_PASSWD_CURRENT = re.compile(r"^(?:\(current\)\s+|current\s+|old\s+)(?:\S+\s+)?password:$")
"""`Current password:`, `Current UNIX password:`, `(current) UNIX password:`, `Old password:`.

Linux-PAM's own prompts (`libpam/pam_get_authtok.c`: "Current password: ",
"Current %s password: "), an older PAM's, and shadow's own when it is built
without PAM. Anchored at both ends and matched on the whole stripped line, so a
remark such as `BAD PASSWORD: it is too short` never reads as a prompt.
"""

_PASSWD_RETYPE = re.compile(
    r"^(?:retype|re-enter|reenter|repeat)\s+(?:new\s+)?(?:\S+\s+)?password:$"
)
"""`Retype new password:`, `Retype new UNIX password:`, `Re-enter new password:`."""

_PASSWD_NEW = re.compile(r"^(?:enter\s+)?new\s+(?:\S+\s+)?password:$")
"""`New password:`, `New UNIX password:`, `Enter new UNIX password:`."""

_PASSWD_SECONDS = 60.0
"""How long `passwd` may take. It answers in under a second; this bounds a prompt nobody reads."""


def set_own_password(
    new_password: str,
    *,
    command: Iterable[str] = ("passwd",),
    timeout: float = _PASSWD_SECONDS,
    cancel: threading.Event | None = None,
) -> PasswordChange:
    """Set this account's password with `passwd`, on a terminal, answering its prompts (T160).

    `passwd` reads from the controlling terminal, not from stdin, so it is run
    through `runner.interact(terminal=True)` — the transport the installer
    built for sudo — with echo off, so nothing typed comes back as output.

    Which prompts come is a property of the PAM stack, so both shapes are
    answered. Linux-PAM's `pam_unix` does not ask for the current password of
    an account whose password is empty: its chauthtok turns `nullok` on ("This
    is not an AUTH module!") and returns early when `_unix_blankpasswd()` says
    blank (`modules/pam_unix/pam_unix_passwd.c`, main, read 2026-09-27). A stack
    that asks anyway is answered with the empty line that IS the current
    password of an account `passwd -S` reported as `NP`, once. Then the new
    password twice.

    A prompt that comes back — `New password:` after both were answered, which
    is what a quality check that refused the password does — is not answered
    again: the run is stopped and reported, with `passwd`'s own words, rather
    than typing the same refused password into it until it gives up. A prompt
    nobody recognises is left alone and the run ends at `timeout`, or sooner
    when `cancel` is set (the Server tab's Stop): both are `interrupted`.

    The password is never logged and never kept: it reaches `passwd` on the
    terminal and nowhere else, and any output line that should somehow carry
    it is dropped from `said`.
    """
    stop = threading.Event()
    asked = {"current": 0, "new": 0}

    def respond(text: str) -> str | None:
        prompt = text.strip().lower()
        if _PASSWD_CURRENT.match(prompt):
            asked["current"] += 1
            if asked["current"] > 1:
                stop.set()
                return None
            return ""
        if _PASSWD_RETYPE.match(prompt):
            return new_password
        if _PASSWD_NEW.match(prompt):
            asked["new"] += 1
            if asked["new"] > 1:
                stop.set()
                return None
            return new_password
        return None

    said: list[str] = []
    ok = False
    interrupted = threading.Event()
    finished = threading.Event()

    def watch() -> None:
        # One stop for `interact()` to read, fed by three causes: a prompt this
        # function refused to answer again (`respond`), the deadline, and the
        # caller's own cancel. Only the last two are `interrupted`.
        deadline = time.monotonic() + timeout
        while not finished.wait(0.05):
            if (cancel is not None and cancel.is_set()) or time.monotonic() >= deadline:
                interrupted.set()
                stop.set()
                return

    watchdog = threading.Thread(target=watch, daemon=True)
    watchdog.start()
    try:
        for line in runner.interact(
            list(command), respond=respond, env=_c_locale_env(), terminal=True, cancel=stop
        ):
            clean = runner.strip_ansi(line).strip()
            if clean and new_password not in clean:
                said.append(clean)
        # `interact()` returns normally on a cancel, so a clean return is only a
        # success when nothing stopped it.
        ok = not stop.is_set()
    except subprocess.CalledProcessError as exc:
        logger.info(f"passwd exited {exc.returncode}")
    except OSError as exc:
        logger.info(f"passwd could not be run: {exc}")
        said.append(f"passwd could not be run: {exc}")
    finally:
        finished.set()
        watchdog.join(timeout=1.0)
    logger.info(f"setting the account password: {'done' if ok else 'failed'}")
    return PasswordChange(ok, tuple(said), interrupted.is_set())


def _sudo_needs_password(do: RunCmd) -> bool:
    """Would a privileged step stop for a password (`_needs_password()`)? `sudo -n true` asks."""
    try:
        proc = do(["sudo", "-n", "true"])
    except OSError as exc:
        logger.info(f"sudo could not be asked: {exc}")
        return False
    return proc.returncode != 0 and _needs_password(proc.stderr)


def _password_status(do: RunCmd) -> str | None:
    """The status field of `passwd -S` for this account (`P`, `NP`, `L`), or None."""
    try:
        proc = do(["passwd", "-S"])
    except OSError as exc:
        logger.info(f"passwd -S could not be run: {exc}")
        return None
    fields = proc.stdout.split()
    return fields[1] if proc.returncode == 0 and len(fields) >= 2 else None


def _has_no_password(do: RunCmd) -> bool:
    """`passwd -S` says this account's password is empty (`NP`). False when it cannot tell.

    `-S` on one's own account needs no privilege — shadow's `passwd.c`: "-S now
    ok for normal users (check status of my own account)" — and prints
    `<name> <status> <date> …`, status `P`, `NP` or `L`. Measured on Ubuntu
    24.04 as uid 1000, 2026-09-27: `perzi L 2026-09-10 0 99999 7 -1`, rc 0.
    Only `NP` answers yes. A locked account (`L`) cannot set its own password
    either — `passwd` refuses it ("The password for %s cannot be changed") —
    so offering to would promise a change that fails.
    """
    return _password_status(do) == "NP"


def _new_password_from(ask: runner.Prompter, user: str) -> str | None:
    """The new password, typed twice and the same both times, or None."""
    lead = ""
    for _ in range(_NEW_PASSWORD_ATTEMPTS):
        first = ask(lead + STEAMOS_NEW_PASSWORD_QUESTION.format(user=user))
        if not first:
            return None
        second = ask(STEAMOS_NEW_PASSWORD_AGAIN.format(user=user))
        if second is None:
            return None
        if first == second:
            return first
        lead = STEAMOS_PASSWORDS_DIFFER
    return None


def _set_a_password_first(
    ask: runner.Prompter,
    session: SudoSession,
    user: str,
    set_password: PasswordSetter,
    do: RunCmd,
) -> tuple[bool, tuple[str, ...]]:
    """Offer to set the missing sudo password, set it, and hand it to `session`.

    Returns whether the session now holds a verified password, and what to tell
    the user when it does not. The password lives in this frame and in the
    session's closure only: it is not returned, logged or stored.

    A `passwd` that was stopped part way may still have written the password,
    so the account is asked (`passwd -S`) rather than told it has none: `P`
    means it was set, and the repair goes on with it exactly as after a clean
    run; anything else is reported as not set.
    """
    if not _explicit_yes(ask(STEAMOS_SET_PASSWORD_QUESTION.format(user=user))):
        return False, ()
    password = _new_password_from(ask, user)
    if password is None:
        return False, ()
    change = set_password(password)
    if not change.ok and change.interrupted and _password_status(do) == "P":
        logger.info("passwd was stopped part way, and the account now has a password")
    elif not change.ok and change.interrupted:
        return False, (
            "Setting the password was stopped before passwd finished, and the Deck does not show "
            "a password set for this account.",
        )
    elif not change.ok:
        said = "; ".join(change.said) or "passwd gave no reason"
        return False, (f"Setting the password did not work — passwd said: {said}",)
    if not session.adopt(password):
        return False, (
            "The password was set, but sudo would not accept it, so nothing else was run. "
            "Try the password with sudo in Konsole.",
        )
    return True, ()


_STEAMOS_REPAIR_LOCK = threading.Lock()
"""One repair at a time in this process, whichever tab pressed it (T160 review).

Two servers on one Deck are two tabs, each with its own button. Two repairs
at once would delete and rebuild the keyring under a pacman the other one is
running, so the second press is refused before it asks anything.
"""


def steamos_docker_repair_running() -> bool:
    """Is a repair running in this process? What the other tabs read to refuse their press."""
    return _STEAMOS_REPAIR_LOCK.locked()


def _steamos_repair_refusal(find: Callable[[str], str | None]) -> str | None:
    """Why this machine is not one to repair, or None: SteamOS, and no `docker` command.

    The repair deletes the keyring, so it re-checks the machine itself rather
    than trusting the button that started it. Asked before the first question
    and again just before the keyring is deleted: Docker that appeared in
    between (installed by hand in Konsole while the dialogs were open) means
    there is nothing to put back, and the destructive step must not run.
    """
    if not is_steamos():
        return STEAMOS_DOCKER_REPAIR_NOT_STEAMOS
    if find("docker") is not None:
        return STEAMOS_DOCKER_REPAIR_DOCKER_PRESENT
    return None


_KEYRING_DELETION = ["rm", "-rf", "/etc/pacman.d/gnupg"]


def repair_docker_after_steamos_update(
    *,
    ask: runner.Prompter,
    run: RunCmd | None = None,
    which: Callable[[str], str | None] | None = None,
    run_input: RunWithInput | None = None,
    set_password: PasswordSetter | None = None,
    user: str | None = None,
    wait_seconds: float = 30.0,
    cancel: threading.Event | None = None,
) -> ProvisionReport:
    """Put Docker back on a Steam Deck after a SteamOS update removed it (T160).

    The questions come first and in this order, before anything privileged:
    the repair itself, with the keyring warning in it; the docker group, only
    when `user` is not already a member (`_settle_docker_group()`, the same
    question an install asks); and then — only when sudo needs a password and
    the account has none — the offer to set one. A Deck that has a password is
    asked for it by `SudoSession` at the first step, once.

    Then `steamos_docker_repair_commands()`, in order, stopping at the first
    failure that is not a tolerated one; the `usermod` if it was agreed to; and
    the verification: `docker info` for up to `wait_seconds`, and when that
    does not answer, `systemctl is-active docker` to tell a daemon that did not
    start from one this process may not reach. Nothing starts the server; the
    report says to press Start.

    `ask` is required: this is only ever run from the Server tab's button, and
    headless `--provision` never reaches it, so the password is never offered
    to a run with nobody there.

    Refused without running anything when another repair holds
    `_STEAMOS_REPAIR_LOCK`, and when `_steamos_repair_refusal()` says this is
    not a Deck whose Docker is gone — checked before the first question and
    again just before the keyring is deleted.
    """
    if not _STEAMOS_REPAIR_LOCK.acquire(blocking=False):
        logger.info("steamos docker repair: refused, another one is running")
        return ProvisionReport(
            "linux", manual_steps=(STEAMOS_DOCKER_REPAIR_BUSY,), docker_group="not-asked"
        )
    try:
        return _repair_docker_after_steamos_update(
            ask, run, which, run_input, set_password, user, wait_seconds, cancel
        )
    finally:
        _STEAMOS_REPAIR_LOCK.release()


def _repair_docker_after_steamos_update(
    ask: runner.Prompter,
    run: RunCmd | None,
    which: Callable[[str], str | None] | None,
    run_input: RunWithInput | None,
    set_password: PasswordSetter | None,
    user: str | None,
    wait_seconds: float,
    cancel: threading.Event | None,
) -> ProvisionReport:
    """`repair_docker_after_steamos_update()`'s body, run while it holds the lock."""
    do: RunCmd = run if run is not None else _DefaultRunner(_c_locale_env(), follow_target=True)
    find = which if which is not None else _which
    who = _linux_user(user)
    refusal = _steamos_repair_refusal(find)
    if refusal is not None:
        logger.info(f"steamos docker repair: refused before asking: {refusal}")
        return ProvisionReport("linux", manual_steps=(refusal,), docker_group="not-asked")
    if not _may_open_a_dialog(False, cancel):
        return ProvisionReport("linux", docker_group="not-asked")
    if not _explicit_yes(ask(STEAMOS_DOCKER_REPAIR_QUESTION)):
        stopped_early = cancel is not None and cancel.is_set()
        logger.info(f"steamos docker repair: {'stopped' if stopped_early else 'declined'}")
        said = (
            STEAMOS_DOCKER_REPAIR_STOPPED_EARLY
            if stopped_early
            else (STEAMOS_DOCKER_REPAIR_DECLINED_STEP)
        )
        return ProvisionReport("linux", manual_steps=(said,), docker_group="not-asked")
    consent = _settle_docker_group(do, who, False, cancel, ask)
    session = SudoSession(
        ask,
        run_input if run_input is not None else _run_with_input,
        question=SUDO_REPAIR_PASSWORD_QUESTION,
    )
    # What HAPPENED to the group, as `_ensure_docker_linux()` reports it: a yes
    # whose `usermod` never ran or did not work is `join-failed`, not `granted`.
    outcome: DockerGroupOutcome = "join-failed" if consent == "granted" else consent

    if _sudo_needs_password(do) and _has_no_password(do):
        setter: PasswordSetter = (
            set_password
            if set_password is not None
            else (lambda password: set_own_password(password, cancel=cancel))
        )
        elevated, why = _set_a_password_first(ask, session, who, setter, do)
        if not elevated:
            return ProvisionReport(
                "linux",
                manual_steps=(*why, STEAMOS_SET_PASSWORD_BY_HAND_STEP.format(user=who)),
                docker_group=outcome,
            )

    done: list[str] = []
    skipped: list[str] = []
    stopped: str | None = None
    commands = steamos_docker_repair_commands(devmode=find("steamos-devmode") is not None)
    refused_late: str | None = None
    for cmd, tolerated in commands:
        if cancel is not None and cancel.is_set():
            stopped = f"{' '.join(cmd)}: stopped before it ran"
            break
        if cmd == _KEYRING_DELETION:
            refused_late = _steamos_repair_refusal(find)
            if refused_late is not None:
                logger.info(f"steamos docker repair: refused before the keyring: {refused_late}")
                break
        ran, failed = _run_steps(do, [cmd], sudo=True, dry_run=False, session=session)
        done += ran
        skipped += failed
        if failed and not tolerated:
            stopped = failed[0]
            break

    if stopped is None and refused_late is None and consent == "granted":
        joined, refused = _run_steps(
            do, [["usermod", "-aG", "docker", who]], sudo=True, dry_run=False, session=session
        )
        done += joined
        skipped += refused
        if joined and not refused:
            outcome = "granted"

    manual: list[str] = []
    ready = False
    if refused_late is not None:
        manual.append(refused_late)
    elif stopped is not None and stopped.endswith(": stopped before it ran"):
        manual.append(STEAMOS_DOCKER_REPAIR_STOPPED_AT.format(step=_step_command(stopped)))
    elif stopped is not None and session.outcome in ("declined", "refused", "unavailable"):
        # Stopped by sudo, not by the step: "check that the Deck is online" is
        # the wrong advice for a password that was left empty or mistyped.
        manual.append(
            STEAMOS_DOCKER_NEEDS_PASSWORD_STEP.format(why=_sudo_skip_reason(session.outcome))
        )
    elif stopped is not None:
        manual.append(STEAMOS_DOCKER_STOPPED_STEP.format(step=_step_command(stopped)))
        manual.append(f"What it said: {stopped}")
    else:
        ready = _wait_docker_ready(do, wait_seconds, 2.0, cancel)
        if ready:
            manual.append(STEAMOS_DOCKER_BACK_STEP)
        elif _docker_service_active(do):
            if outcome == "declined":
                manual.append(DOCKER_GROUP_DECLINED_STEP.format(user=who))
            else:
                manual.append(STEAMOS_DOCKER_SESSION_STEP)
        else:
            manual.append(STEAMOS_DOCKER_NOT_STARTED_STEP)
    if outcome == "join-failed" and stopped is None and refused_late is None:
        manual.append(DOCKER_GROUP_JOIN_FAILED_STEP.format(user=who))
    if "steamos-readonly disable" in done:
        manual.append(STEAMOS_READONLY_LEFT_OFF_STEP)
    logger.info(f"steamos docker repair: ready={ready} stopped={stopped is not None}")
    return ProvisionReport(
        "linux", tuple(done), tuple(skipped), tuple(manual), False, ready, outcome
    )


def _docker_service_active(do: RunCmd) -> bool:
    """`systemctl is-active docker` answers `active`. Needs no privilege."""
    try:
        proc = do(["systemctl", "is-active", "docker"])
    except OSError:
        return False
    return proc.stdout.strip() == "active"


def powershell_literal(value: object) -> str:
    """`value` as a PowerShell single-quoted literal: nothing inside it is parsed (T888).

    A single-quoted PowerShell string holds every character as itself, `&`, `;` and `(`
    included, and `''` spells one `'`. So a path can go into a command whole, where
    `cmd.exe` would have reparsed it. PowerShell also reads U+2018, U+2019, U+201A and
    U+201B as single quotes, so each of those is doubled too (the same character
    repeated, as PowerShell's own `EscapeSingleQuotedStringContent` does).
    """
    text = str(value)
    for quote in POWERSHELL_QUOTES:
        text = text.replace(quote, quote * 2)
    return SINGLE_QUOTE + text + SINGLE_QUOTE


def _ps_quote(value: object) -> str:
    """`powershell_literal()`, under the name the elevated script's builders use."""
    return powershell_literal(value)


# ------------------------------------------------------- finding Docker Desktop

DOCKER_DESKTOP_EXE = "Docker Desktop.exe"
_DOCKER_DESKTOP_SHORTCUT = "Docker Desktop.lnk"

# The install layouts to fall back on when the probe below cannot run at all —
# the same role, and the same standing, as `_windows_docker_bins()`: a guess
# kept for a box whose PowerShell is locked down, not evidence.
#
# Both `ProgramW6432` and `ProgramFiles` are listed because they disagree inside
# a 32-bit process: there `%ProgramFiles%` is the x86 folder, where a
# 64-bit-only app never is, while `%ProgramW6432%` is always the real one.
_DOCKER_DESKTOP_ROOT_VARS = ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")

# `<root>\Docker\Docker\Docker Desktop.exe` is the machine-wide layout that
# every "where is Docker Desktop" answer names. `Programs\DockerDesktop` is the
# per-user one, and is the one that was actually there: a Windows 11 PC running
# Docker Desktop 4.83.0 had the app at
# `%LOCALAPPDATA%\Programs\DockerDesktop\Docker Desktop.exe` and nothing under
# Program Files at all (2026-08-23) — the same box, and the same lesson, as
# `_windows_docker_bins()`. Every shape is tried under every root; a dozen
# `is_file()` calls cost nothing next to the process spawn they follow.
_DOCKER_DESKTOP_SUBDIRS = (("Docker", "Docker"), ("Programs", "DockerDesktop"), ("Docker",))

# Registry paths worth reading, under BOTH hives. The first two are Docker
# Desktop's own (`AppPath` under `1.0` is the install folder); `App Paths` is
# the Windows mechanism that makes `Start-Process <bare name>` work for the apps
# that DO register one, and is the only thing that could ever have rescued the
# old command; `Uninstall` carries `InstallLocation`.
#
# Both hives, because on the 4.83.0 machine above a per-user install had written
# NOTHING to HKLM — no `Docker Inc.` key, no `App Paths` entry, nothing on
# PATH — and the single registry value naming the install was
# `HKCU:\...\Uninstall\Docker Desktop`'s `InstallLocation`. Reading only HKLM,
# the obvious hive for an installed program, would have found nothing at all.
_DOCKER_DESKTOP_REGISTRY_PATHS = (
    r"SOFTWARE\Docker Inc.\Docker",
    r"SOFTWARE\Docker Inc.\Docker\1.0",
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\Docker Desktop.exe",
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Docker Desktop",
)
_REGISTRY_HIVES = ("HKLM", "HKCU")

# All-users and per-user Start menus. Expanded by PowerShell, not by us: this
# process's `%APPDATA%` is the right one, but writing the expansion here would
# hard-code a folder Windows is free to redirect.
_START_MENU_DIRS = (
    r"$env:ProgramData\Microsoft\Windows\Start Menu\Programs",
    r"$env:APPDATA\Microsoft\Windows\Start Menu\Programs",
)


def docker_desktop_known_paths() -> list[Path]:
    """Known Windows `Docker Desktop.exe` install paths, best first."""
    return _docker_desktop_known_paths()


def _docker_desktop_known_paths() -> list[Path]:
    """Every place a known install layout could have put the exe, best first."""
    paths: list[Path] = []
    for var in _DOCKER_DESKTOP_ROOT_VARS:
        root = os.environ.get(var)
        if not root:
            continue
        for subdir in _DOCKER_DESKTOP_SUBDIRS:
            candidate = Path(root, *subdir, DOCKER_DESKTOP_EXE)
            if candidate not in paths:
                paths.append(candidate)
    return paths


def _docker_desktop_probe_command() -> list[str]:
    """PowerShell that prints every path Windows itself associates with Docker Desktop.

    It prints candidates, not an answer: every string value under the registry
    keys above, whatever `Get-Command` resolves, and the target of the Start
    menu shortcut. `find_docker_desktop()` keeps the first line that turns out
    to be a real file, so this never has to be RIGHT about which value means
    what — only complete. That is deliberate: pinning `AppPath` by name is the
    same brittleness as pinning an install path, one level up.

    Read-only by construction (`Get-ItemProperty`, `Get-Command`,
    `Get-ChildItem`, `CreateShortcut`), and `SilentlyContinue` keeps a key that
    does not exist on this machine from taking the rest of the probe with it.
    """
    keys = ", ".join(
        _ps_quote(f"{hive}:\\{path}")
        for hive in _REGISTRY_HIVES
        for path in _DOCKER_DESKTOP_REGISTRY_PATHS
    )
    menus = ", ".join(f'"{folder}"' for folder in _START_MENU_DIRS)
    script = "; ".join(
        (
            "$ErrorActionPreference = 'SilentlyContinue'",
            "foreach ($key in @(" + keys + ")) { $item = Get-ItemProperty -Path $key; "
            "if ($item) { $item.PSObject.Properties | ForEach-Object "
            "{ if ($_.Value -is [string]) { $_.Value } } } }",
            "(Get-Command " + _ps_quote(DOCKER_DESKTOP_EXE) + ").Source",
            "Get-ChildItem -Path "
            + menus
            + " -Filter "
            + _ps_quote(_DOCKER_DESKTOP_SHORTCUT)
            + " -Recurse | ForEach-Object { (New-Object -ComObject WScript.Shell)"
            ".CreateShortcut($_.FullName).TargetPath }",
        )
    )
    return ["powershell.exe", "-NoProfile", "-Command", script]


def _docker_desktop_exe_at(text: str) -> Path | None:
    """One probe line as a real exe — the exe itself or the folder holding it — or None.

    The probe prints whatever the registry holds, which is sometimes the install
    FOLDER (`AppPath`), sometimes the exe (`App Paths`, the shortcut target),
    and often neither (`PSPath`, a version string, an uninstall command line).
    Both shapes are accepted and only a path that is genuinely a file on disk
    survives, so a value name changing between Docker Desktop releases costs
    nothing.
    """
    cleaned = text.strip().strip('"')
    if not cleaned:
        return None
    candidate = Path(cleaned)
    if candidate.name.casefold() == DOCKER_DESKTOP_EXE.casefold():
        return candidate if candidate.is_file() else None
    exe = candidate / DOCKER_DESKTOP_EXE
    return exe if exe.is_file() else None


def find_docker_desktop(run: RunCmd | None = None) -> Path | None:
    r"""Where Docker Desktop actually is on this PC, or None if it is not installed.

    The start step used to be `Start-Process 'Docker Desktop'`. That string is
    neither a path nor a command: ShellExecute resolves a bare name through PATH
    and the App Paths registry, and Docker Desktop's installer registers
    neither — it only adds `...\Docker\resources\bin`, which holds the `docker`
    CLI, not the app. Measured by hand on a clean Windows 11 VM (2026-08-22):
    the step exits 1 with "The system cannot find the file specified" on ANY
    machine, installed or not. So provisioning downloaded Docker Desktop,
    installed it silently, and then never started it — the user watched a
    3-minute poll and was told "the engine has not answered yet" with a
    perfectly good install sitting on disk, and the one thing that would have
    fixed it (open Docker Desktop) was the thing the app claimed to have done.

    Hard-coding `C:\Program Files\Docker\Docker\Docker Desktop.exe` in its place
    fixes one machine. It would not have fixed the machine this was written on:
    Docker Desktop 4.83.0 there is a per-user install under
    `%LOCALAPPDATA%\Programs\DockerDesktop`, with nothing under Program Files,
    no `HKLM:\SOFTWARE\Docker Inc.` key, no `App Paths` entry in either hive and
    nothing named `Docker Desktop.exe` on PATH. The single source that answered
    was the Start menu shortcut (2026-08-23).

    So Windows is asked first and the known layouts are only the fallback —
    the same order, for the same measured reason, as `docker_programs()`: what
    the machine reports is right for a custom `--installation-dir` and right for
    whatever layout the next release ships, while a hardcoded list is a guess
    that was already wrong once here. Measured cost of asking: 0.60 s, once per
    provisioning run, immediately before starting a program that then takes
    tens of seconds to bring its engine up. The list survives underneath, for
    the box whose PowerShell is locked down or missing.

    `winreg` — used a few functions up by `_registry_search_path()` — would read
    the registry in-process and is deliberately not used: the answer that
    actually worked came from a Start menu `.lnk`, which needs a `WScript.Shell`
    COM call, and PATH, which needs `Get-Command`. One PowerShell probe answers
    all three in one spawn and goes through the `run` seam every test here
    already fakes; `winreg` would answer the one source that was empty.
    """
    do: RunCmd = run if run is not None else (lambda argv: runner.run(argv))
    try:
        proc = do(_docker_desktop_probe_command())
    except OSError as exc:
        logger.debug(f"could not ask Windows where Docker Desktop is: {exc}")
    else:
        for line in proc.stdout.splitlines():
            exe = _docker_desktop_exe_at(line)
            if exe is not None:
                logger.info(f"Docker Desktop found by asking Windows: {exe}")
                return exe
    for candidate in _docker_desktop_known_paths():
        if candidate.is_file():
            logger.info(f"Docker Desktop found at a known install location: {candidate}")
            return candidate
    logger.info("Docker Desktop is not installed anywhere this machine knows about")
    return None


def _start_docker_desktop_command(exe: Path) -> list[str]:
    """`Start-Process <exe>`, with the path quoted (Program Files has a space in it)."""
    return ["powershell.exe", "-NoProfile", "-Command", f"Start-Process {_ps_quote(exe)}"]


_MANUAL_START_DOCKER_DESKTOP_MAC = (
    "Yu'lon could not open Docker Desktop on this Mac. Open it from Applications and wait "
    "until it says 'Engine running' — then try again. If it is not in Applications it is not "
    "installed: get it from https://www.docker.com/products/docker-desktop/"
)


_OPEN_DOCKER_DESKTOP_SECONDS = 30.0
"""Each child `open_docker_desktop()` runs is given up on after this: the press comes back."""

_NO_DOCKER_DESKTOP_ON_LINUX = (
    'There is no Docker Desktop to open on Linux: run "sudo systemctl start docker" in a '
    "terminal, then press Try again."
)


_MANUAL_START_ORBSTACK_MAC = (
    "Yu'lon could not open OrbStack on this Mac. Open OrbStack from Applications and wait "
    "until Docker is running — then try again. If it is not in Applications, get it from "
    "https://orbstack.dev/download"
)
_MANUAL_START_ROOTLESS_LINUX = (
    "Yu'lon could not start Docker Rootless automatically. Open Yu'lon's Settings (or log out "
    "and back in once so your user session is active), then press Try again."
)


def find_orbstack(home: Path | None = None) -> Path | None:
    """Where `OrbStack.app` is installed on macOS, or None."""
    from yulon import engine as engine_seam

    for candidate in engine_seam.orbstack_app_paths(home):
        if candidate.exists():
            return candidate
    return None


def find_orbctl(
    which: Callable[[str], str | None] | None = None,
    *,
    home: Path | None = None,
) -> str | None:
    """Path to `orbctl` on macOS (PATH or inside `OrbStack.app/Contents/MacOS/xbin`), or None."""
    find = which if which is not None else _which
    on_path = find("orbctl")
    if on_path is not None:
        return on_path
    from yulon import engine as engine_seam

    xbin = engine_seam.orbstack_xbin(home)
    if xbin is not None and (xbin / "orbctl").is_file():
        return str(xbin / "orbctl")
    for prefix in (Path("/opt/homebrew/bin/orbctl"), Path("/usr/local/bin/orbctl")):
        if prefix.is_file():
            return str(prefix)
    return None


def open_orbstack(run: RunCmd | None = None) -> str | None:
    """Start OrbStack on macOS (`orbctl start` or `open -a OrbStack`); None on success."""
    if detect() != "macos":
        return _NO_DOCKER_DESKTOP_ON_LINUX
    do: RunCmd = run if run is not None else _DefaultRunner().bounded(_OPEN_DOCKER_DESKTOP_SECONDS)
    orbctl = find_orbctl()
    if orbctl is not None:
        try:
            proc = do([orbctl, "start"])
            if proc.returncode == 0:
                return None
        except OSError as exc:
            logger.debug(f"orbctl start could not run: {exc}")
    app = find_orbstack()
    target = str(app) if app is not None else "OrbStack"
    try:
        proc = do(["open", "-a", target])
    except OSError as exc:
        logger.warning(f"could not open OrbStack: {exc}")
        return _MANUAL_START_ORBSTACK_MAC
    if proc.returncode != 0:
        logger.warning(f"open -a {target} exited {proc.returncode}: {proc.stderr.strip()}")
        return _MANUAL_START_ORBSTACK_MAC
    return None


def start_rootless_docker(run: RunCmd | None = None) -> str | None:
    """Start the per-user Docker Rootless systemd service on Linux; None once started."""
    if detect() != "linux":
        return None
    do: RunCmd = run if run is not None else _DefaultRunner().bounded(_OPEN_DOCKER_DESKTOP_SECONDS)
    try:
        proc = do(list(DOCKER_ROOTLESS_START_COMMAND))
    except OSError as exc:
        logger.warning(f"could not start Docker Rootless: {exc}")
        return _MANUAL_START_ROOTLESS_LINUX
    if proc.returncode != 0:
        logger.warning(
            f"systemctl --user start docker exited {proc.returncode}: {proc.stderr.strip()}"
        )
        return _MANUAL_START_ROOTLESS_LINUX
    return None


def open_container_runtime(run: RunCmd | None = None) -> str | None:
    """Start or open whichever local container runtime Yu'lon is currently targeting."""
    from yulon import engine as engine_seam

    active = engine_seam.resolve()
    if detect() == "macos" and active == "orbstack":
        return open_orbstack(run)
    if detect() == "linux" and active == "docker-rootless":
        return start_rootless_docker(run)
    return open_docker_desktop(run)


def open_docker_desktop(run: RunCmd | None = None) -> str | None:
    """Start Docker Desktop for the Server tab's banner (T194); None once it is starting.

    Otherwise the sentence that tells the player to start it themselves: it
    is not installed, or Windows or macOS would not start it. Never raises,
    and runs off the GUI thread: on Windows, finding the app is a PowerShell
    probe (`find_docker_desktop()`). It does not wait for the engine; the
    tab's own poll notices when it answers. Every child it runs is bounded,
    so a PowerShell that never answers cannot hold the press grey for good.
    """
    here = detect()
    if here == "linux":
        return _NO_DOCKER_DESKTOP_ON_LINUX
    do: RunCmd = run if run is not None else _DefaultRunner().bounded(_OPEN_DOCKER_DESKTOP_SECONDS)
    if here == "macos":
        try:
            proc = do(["open", "-a", "Docker"])
        except OSError as exc:
            logger.warning(f"could not open Docker Desktop: {exc}")
            return _MANUAL_START_DOCKER_DESKTOP_MAC
        if proc.returncode != 0:
            logger.warning(f"open -a Docker exited {proc.returncode}: {proc.stderr.strip()}")
            return _MANUAL_START_DOCKER_DESKTOP_MAC
        return None
    exe = find_docker_desktop(do)
    if exe is None:
        return _MANUAL_START_DOCKER_DESKTOP
    try:
        proc = do(_start_docker_desktop_command(exe))
    except OSError as exc:
        logger.warning(f"could not start {exe}: {exc}")
        return _MANUAL_START_DOCKER_DESKTOP
    if proc.returncode != 0:
        logger.warning(f"starting {exe} exited {proc.returncode}: {proc.stderr.strip()}")
        return _MANUAL_START_DOCKER_DESKTOP
    return None


def ensure_wsl2(*, run: RunCmd | None = None, dry_run: bool = False) -> ProvisionReport:
    """Ensure WSL2 exists on Windows (`wsl --status`; else `wsl --install --no-distribution`).

    Installing WSL needs elevation and a reboot; that is reported as
    `reboot_required`, and `docker_ready` stays False until the next run.
    """
    # A `_DefaultRunner` rather than a lambda, so the `docker_ready()` probes
    # below are bounded on the path that injects nothing — see there.
    do: RunCmd = run if run is not None else _DefaultRunner()
    current = detect()
    if current != "windows":
        return ProvisionReport(
            current, done=("WSL2 not needed on this OS",), docker_ready=docker_ready(do)
        )
    try:
        status = do(["wsl.exe", "--status"])
    except OSError:
        status = None
    if status is not None and status.returncode == 0:
        return ProvisionReport("windows", done=("WSL2 present",), docker_ready=docker_ready(do))
    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-Command",
        "Start-Process wsl.exe -Verb RunAs -Wait -ArgumentList '--install','--no-distribution'",
    ]
    if dry_run:
        return ProvisionReport(
            "windows", skipped=(f"(dry run) {' '.join(cmd)}",), reboot_required=True
        )
    try:
        proc = do(cmd)
    except OSError as exc:
        return ProvisionReport(
            "windows", skipped=(f"wsl --install: {exc}",), manual_steps=(_MANUAL_WSL,)
        )
    if proc.returncode != 0:
        return ProvisionReport(
            "windows",
            skipped=(f"wsl --install: exit {proc.returncode} {proc.stderr.strip()}",),
            manual_steps=(_MANUAL_WSL,),
        )
    return ProvisionReport(
        "windows",
        done=("wsl --install --no-distribution",),
        manual_steps=("Reboot Windows to finish enabling WSL2, then start Yu'lon again.",),
        reboot_required=True,
    )


def _ensure_docker_windows(
    do: RunCmd,
    which: Callable[[str], str | None] | None,
    download: Downloader,
    dry_run: bool,
    wait_seconds: float,
    cancel: threading.Event | None = None,
) -> ProvisionReport:
    wsl = ensure_wsl2(run=do, dry_run=dry_run)
    if wsl.reboot_required or (wsl.skipped and not dry_run and not wsl.done):
        return wsl
    find = which if which is not None else _which
    done = list(wsl.done)
    skipped = list(wsl.skipped)
    if not find("docker"):
        installer = config_dir() / "downloads" / "Docker Desktop Installer.exe"
        install_cmd = [
            "powershell.exe",
            "-NoProfile",
            "-Command",
            # A quote inside a PowerShell '...' literal is escaped by doubling it:
            # an apostrophe in the profile path must not end the string, in a
            # command that runs elevated (review finding, 2026-08-21).
            f"Start-Process {_ps_quote(installer)} -Verb RunAs -Wait -ArgumentList "
            "'install','--quiet','--accept-license','--backend=wsl-2'",
        ]
        if dry_run:
            skipped += [
                f"(dry run) download {DOCKER_DESKTOP_WINDOWS_URL}",
                f"(dry run) {' '.join(install_cmd)}",
            ]
            return ProvisionReport("windows", tuple(done), tuple(skipped))
        try:
            download(DOCKER_DESKTOP_WINDOWS_URL, installer)
            done.append(f"downloaded Docker Desktop installer → {installer}")
        except OSError as exc:
            return ProvisionReport(
                "windows",
                tuple(done),
                (*skipped, f"download Docker Desktop: {exc}"),
                _download_manual_steps(exc),
            )
        d2, s2 = _run_steps(do, [install_cmd], sudo=False, dry_run=False)
        done += d2
        skipped += s2
        if s2:
            return ProvisionReport(
                "windows",
                tuple(done),
                tuple(skipped),
                ("Docker Desktop's installer did not finish; run the downloaded installer.",),
            )
    if dry_run:
        # The probe is read-only, but `dry_run` means "no child processes", and
        # the exe cannot be named here without running it.
        skipped.append(f"(dry run) find {DOCKER_DESKTOP_EXE} and start it")
        return ProvisionReport("windows", tuple(done), tuple(skipped))
    exe = find_docker_desktop(do)
    if exe is None:
        skipped.append(
            f"start Docker Desktop: no {DOCKER_DESKTOP_EXE} in Program Files, the registry, "
            "the Start menu or PATH"
        )
        return ProvisionReport(
            "windows",
            tuple(done),
            tuple(skipped),
            (_MANUAL_START_DOCKER_DESKTOP,),
            False,
            # Nothing was started, so nothing is about to start answering. Ask
            # once (a daemon could have come up while the installer ran) instead
            # of holding the user on a poll that cannot succeed — the old code
            # spent the full 180 s here on every failed start.
            _wait_docker_ready(do, 0.0, _DOCKER_READY_POLL_SECONDS, cancel),
        )
    d3, s3 = _run_steps(do, [_start_docker_desktop_command(exe)], sudo=False, dry_run=False)
    done += d3
    skipped += s3
    ready = _wait_docker_ready(do, wait_seconds, _DOCKER_READY_POLL_SECONDS, cancel)
    manual: tuple[str, ...] = ()
    if not ready:
        manual = (
            f"Docker Desktop is installed ({exe}) but its engine has not answered yet — open "
            "Docker Desktop, wait for 'Engine running', then try again.",
        )
    return ProvisionReport("windows", tuple(done), tuple(skipped), manual, False, ready)


def _ensure_docker_macos(
    do: RunCmd,
    download: Downloader,
    dry_run: bool,
    wait_seconds: float,
    cancel: threading.Event | None = None,
) -> ProvisionReport:
    import platform as _py_platform

    arch = "arm64" if _py_platform.machine().lower() in ("arm64", "aarch64") else "x86_64"
    url = DOCKER_DESKTOP_MAC_URLS[arch]
    dmg = config_dir() / "downloads" / "Docker.dmg"
    mount = "/Volumes/YulonDocker"
    commands = [
        ["hdiutil", "attach", str(dmg), "-nobrowse", "-mountpoint", mount],
        ["cp", "-R", f"{mount}/Docker.app", "/Applications/"],
        ["hdiutil", "detach", mount],
        ["open", "-a", "Docker"],
    ]
    done: list[str] = []
    skipped: list[str] = []
    if Path("/Applications/Docker.app").exists():
        done.append("Docker.app already in /Applications")
        commands = commands[-1:]
    elif dry_run:
        skipped.append(f"(dry run) download {url}")
    else:
        try:
            download(url, dmg)
            done.append(f"downloaded Docker Desktop → {dmg}")
        except OSError as exc:
            return ProvisionReport(
                "macos",
                tuple(done),
                (f"download Docker Desktop: {exc}",),
                _download_manual_steps(exc),
            )
    d, s = _run_steps(do, commands, sudo=False, dry_run=dry_run)
    done += d
    skipped += s
    ready = (
        False
        if dry_run
        else _wait_docker_ready(do, wait_seconds, _DOCKER_READY_POLL_SECONDS, cancel)
    )
    manual: tuple[str, ...] = ()
    if not ready and not dry_run:
        manual = (
            "Docker Desktop is installed; open it once, accept its prompts, wait for the whale "
            "icon, then try again.",
        )
    return ProvisionReport("macos", tuple(done), tuple(skipped), manual, False, ready)


def _orbstack_download_manual_steps(exc: OSError) -> tuple[str, ...]:
    """What to tell the user after a failed OrbStack download."""
    if _is_verification_failure(exc):
        return (_MANUAL_ROOT_CERTS, _MANUAL_ORBSTACK)
    return (_MANUAL_ORBSTACK,)


def _ensure_orbstack_macos(
    do: RunCmd,
    which: Callable[[str], str | None] | None,
    download: Downloader,
    dry_run: bool,
    wait_seconds: float,
    cancel: threading.Event | None = None,
) -> ProvisionReport:
    """Ensure OrbStack is installed and answering on macOS (no sudo, verified HTTPS)."""
    import platform as _py_platform

    arch = "arm64" if _py_platform.machine().lower() in ("arm64", "aarch64") else "x86_64"
    url = ORBSTACK_MAC_URLS[arch]
    dmg = config_dir() / "downloads" / "OrbStack.dmg"
    mount = Path("/Volumes/YulonOrbStack")
    mounted_app = mount / "OrbStack.app"
    done: list[str] = []
    skipped: list[str] = []
    existing_app = find_orbstack()
    if existing_app is not None:
        done.append(f"OrbStack.app already at {existing_app}")
        orbctl = find_orbctl(which)
        start_cmd = [orbctl, "start"] if orbctl is not None else ["open", "-a", str(existing_app)]
        d, s = _run_steps(do, [start_cmd], sudo=False, dry_run=dry_run)
        done += d
        skipped += s
    elif dry_run:
        skipped.append(f"(dry run) download {url}")
        d, s = _run_steps(
            do,
            [
                ["hdiutil", "attach", str(dmg), "-nobrowse", "-mountpoint", str(mount)],
                ["cp", "-R", str(mounted_app), "/Applications/"],
                ["hdiutil", "detach", str(mount)],
                ["open", "-a", "OrbStack"],
            ],
            sudo=False,
            dry_run=True,
        )
        done += d
        skipped += s
        return ProvisionReport("macos", tuple(done), tuple(skipped))
    else:
        try:
            download(url, dmg)
            done.append(f"downloaded OrbStack → {dmg}")
        except OSError as exc:
            return ProvisionReport(
                "macos",
                tuple(done),
                (f"download OrbStack: {exc}",),
                _orbstack_download_manual_steps(exc),
            )
        copy_steps = [
            ["hdiutil", "attach", str(dmg), "-nobrowse", "-mountpoint", str(mount)],
            ["cp", "-R", str(mounted_app), "/Applications/"],
            ["hdiutil", "detach", str(mount)],
        ]
        d_copy, s_copy = _run_steps(do, copy_steps, sudo=False, dry_run=False)
        done += d_copy
        skipped += s_copy
        if s_copy:
            return ProvisionReport(
                "macos",
                tuple(done),
                tuple(skipped),
                (
                    "Yu'lon downloaded OrbStack, but could not copy OrbStack.app into "
                    f"/Applications ({s_copy[0]}). Open {dmg} and drag OrbStack to Applications.",
                ),
            )
        orbctl = find_orbctl(which)
        start_cmd = [orbctl, "start"] if orbctl is not None else ["open", "-a", "OrbStack"]
        d_start, s_start = _run_steps(do, [start_cmd], sudo=False, dry_run=False)
        done += d_start
        skipped += s_start
    if skipped:
        return ProvisionReport("macos", tuple(done), tuple(skipped), (_MANUAL_START_ORBSTACK_MAC,))
    ready = (
        False
        if dry_run
        else _wait_docker_ready(do, wait_seconds, _DOCKER_READY_POLL_SECONDS, cancel)
    )
    manual: tuple[str, ...] = ()
    if not ready and not dry_run:
        manual = (
            "OrbStack is installed; open OrbStack once, finish its initial setup, wait until "
            "Docker is running, then try again.",
        )
    return ProvisionReport("macos", tuple(done), tuple(skipped), manual, False, ready)


# ------------------------------------------------- machine facts (roadmap 6.2)
# What the native install engine's preflight needs to know about THIS machine,
# and nothing about any game (style-guide §3). Every function here answers
# `None` for "could not be established", which `catalog/preflight.py` renders as
# *unchecked* — never as a pass and never as a refusal. A stopped Docker Desktop
# prints zeroes, so a fact that is merely absent must not arrive as a number
# (`rust-prior-art.md` §3).


@dataclass(frozen=True)
class VmResources:
    """What the Linux VM the containers run in actually has.

    On Windows and macOS this is the VM's allowance, NOT the host's hardware —
    a 32 GB Mac whose Docker Desktop is set to 4 GB compiles AzerothCore into
    the OOM killer, and asking the host would have called that fine. On Linux
    the engine is the host, so the two coincide.
    """

    memory_bytes: int
    cpus: int


def docker_info(run: RunCmd | None = None) -> dict[str, object] | None:
    """Everything `docker info` reports, as a dict. None = the daemon did not answer.

    The one function in this module that asks the daemon about itself, so the
    two questions below it — how big the VM is, and where the images land —
    parse one shape rather than two.

    It is NOT one probe. `preflight.gather()` calls `vm_resources()` and then
    `data_root()`, and each calls this, so a real preflight runs `docker info`
    twice and the two answers can still disagree if the daemon stops in
    between. Threading one dict through `gather()` would fix that and belongs
    to whoever owns `catalog/preflight.py`.

    Bounded like every other probe here: a CLI that never returns has to arrive
    at the caller as "unknown", which each caller already knows how to say,
    rather than as a preflight that never finishes.
    """
    do = run if run is not None else _DefaultRunner(follow_target=True)
    program = docker_program()
    if program is None:
        return None
    try:
        proc = _bounded(do, _DOCKER_PROBE_SECONDS)([program, "info", "--format", "{{json .}}"])
    except OSError as exc:
        logger.debug(f"could not start {program}: {exc}")
        return None
    if proc.returncode != 0:
        logger.info(f"docker info would not answer: {proc.stderr}")
        return None
    try:
        parsed = json.loads(proc.stdout)
    except ValueError:
        logger.info("docker info did not return JSON")
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def vm_resources(run: RunCmd | None = None) -> VmResources | None:
    """Memory and CPU count the container engine reports, or None if it did not answer.

    `docker info` rather than `psutil`/`os.cpu_count()` for the reason above:
    the number that decides whether a build survives is the engine's, and only
    the engine knows it.

    Zeroes are treated as no answer. A stopped Docker Desktop still prints a
    well-formed JSON document with `MemTotal: 0`, and a preflight that believed
    it would refuse every install on the machine with "0 GB of RAM" — the exact
    fabricated refusal the tri-state discipline exists to prevent.
    """
    parsed = docker_info(run)
    if parsed is None:
        return None
    memory = parsed.get("MemTotal")
    cpus = parsed.get("NCPU")
    if not isinstance(memory, int) or not isinstance(cpus, int) or memory <= 0 or cpus <= 0:
        logger.info(f"docker info reported MemTotal={memory!r} NCPU={cpus!r}; treating as unknown")
        return None
    return VmResources(memory, cpus)


_DOCKER_DESKTOP_SETTINGS_KEYS = (
    "dataFolder",
    "DataFolder",
    "diskPath",
    "DiskPath",
    "virtualDiskPath",
    "VirtualDiskPath",
)
"""Keys Docker Desktop is believed to store its data root under.

Six spellings — three names, each in two casings — because the file has been
through several: `rust-prior-art.md` §3 names `DataFolder`/`dataFolder`/
`diskPath`, and the casing differs between Docker Desktop versions. All six are
read in this order and the first non-empty one wins; absent means the platform
default. On Windows (and under Desktop's WSL integration) `_WINDOWS_CUSTOM_DISK_KEY`
is read before any of them and the winner must also be found, or the answer is
unchecked (`_configured_data_root()`); it is deliberately not in this tuple,
which macOS reads too, unvalidated.
"""

_WINDOWS_CUSTOM_DISK_KEY = "CustomWslDistroDir"
"""Where Docker Desktop on Windows records a disk moved with "Disk image location".

Settings → Resources → Advanced → Disk image location, the move the "Docker's
disk" refusal tells the player to make. Seen on the Windows gate box (Docker
Desktop 29.7.2, 2026-10-03) after that move to `E:\\DockerDesktopWSL`: the key
held that folder, the data disk was `<folder>\\disk\\docker_data.vhdx` and the
distro's own disk `<folder>\\main\\ext4.vhdx`. Windows only: there is no
evidence of an equivalent on macOS.
"""


def docker_desktop_settings_file() -> Path | None:
    """Where Docker Desktop keeps the settings JSON that names its data root.

    Windows: `%APPDATA%\\Docker\\settings-store.json`, with `settings.json` as
    the older name. The first was measured on the Windows gate box (Docker
    Desktop 29.7.2, 2026-10-03), holding `CustomWslDistroDir` after a disk move;
    it is still read defensively, and a miss falls through to the default.

    macOS: `~/Library/Group Containers/group.com.docker/settings-store.json` is
    what the design believes, and believing is not knowing (phase6-decisions,
    "Baerthe's list" item 1). It is now *the* input to `docker_desktop_data_root()`'s
    macOS branch (read defensively, falling back to the default `Docker.raw`
    when the file or its keys say nothing) — so the "returns None rather than
    guessed" state is gone, replaced by "resolves, but owes the gate a
    measurement of what 'free space' means against a sparse image".

    Linux: None. There is no Docker Desktop settings store on the path this
    project supports there — the engine is the host's own.
    """
    here = detect()
    if here == "windows":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        store = base / "Docker" / "settings-store.json"
        return store if store.is_file() else base / "Docker" / "settings.json"
    if here == "macos":
        base = Path.home() / "Library" / "Group Containers" / "group.com.docker"
        store = base / "settings-store.json"
        return store if store.is_file() else base / "settings.json"
    return None


_MACOS_DOCKER_RAW = (
    "Library",
    "Containers",
    "com.docker.docker",
    "Data",
    "vms",
    "0",
    "data",
    "Docker.raw",
)
"""macOS's default Docker Desktop data file: the sparse disk backing the Linux VM.

Named in `rust-prior-art.md` §4 as one of the three macOS facts the earlier
Rust launcher never implemented ("written fresh"). Believed, not measured by
this project: there is no Mac with Docker Desktop on this side. It is read
only as a fallback target for `preflight`'s free-space measurement, and a miss
is reported as *unchecked*, never as a refusal.
"""


def _macos_default_data_root() -> Path:
    """Docker Desktop's default sparse VM disk on macOS, whether or not it exists yet."""
    return Path.home().joinpath(*_MACOS_DOCKER_RAW)


_DOCKER_DESKTOP_OPERATING_SYSTEM = "Docker Desktop"
"""What `docker info` calls its `OperatingSystem` when Docker Desktop is the daemon.

Measured on a Windows 11 gate box (Docker Desktop 29.7.2, 2026-09-16) from
inside a WSL distro on Desktop's WSL integration: `OperatingSystem=Docker
Desktop`, `Name=docker-desktop`. The same distro with a native `docker.io`
engine answered `OperatingSystem=Ubuntu 26.04.1 LTS` and its own hostname.
`OperatingSystem` is the field that separates them; `DockerRootDir` does NOT —
both said `/var/lib/docker` (see `_desktop_wsl_vhdx()`).
"""

_DESKTOP_WSL_VHDX = ("AppData", "Local", "Docker", "wsl", "disk", "docker_data.vhdx")
"""Docker Desktop's WSL2 data disk, relative to a Windows user profile.

Measured at `/mnt/c/Users/<user>/AppData/Local/Docker/wsl/disk/docker_data.vhdx`
on the same box, 2026-09-16: pulling 3.3 GB of images through Desktop's WSL
integration grew that file 23,048,749,056 -> 24,803,016,704 bytes and dropped
C:'s free space by 1,766,502,400, while the distro's own `/` moved 8 MB. Read
with the VHDX still open it does not move at all — the directory entry is stale
until `wsl --shutdown` — which is why the drive's free space is what preflight
measures, not the file's length.
"""


_WSL_MOUNT_ROOT = Path("/mnt")
"""Where a WSL distro mounts the Windows drives. A constant so a test can move it."""


def _windows_drive_mounts() -> list[Path]:
    """Every `/mnt/<letter>` that is a mounted Windows drive, as seen from a WSL distro.

    Single-letter names only, so the distro's own `/mnt/wsl` and Desktop's
    `/mnt/host` are not mistaken for drives.
    """
    try:
        entries = sorted(_WSL_MOUNT_ROOT.iterdir())
    except OSError as exc:
        logger.debug(f"could not list {_WSL_MOUNT_ROOT}: {exc}")
        return []
    return [entry for entry in entries if len(entry.name) == 1 and entry.name.isalpha()]


def _desktop_wsl_vhdx() -> Path | None:
    """Docker Desktop's data VHDX on the Windows drive, or None if it cannot be pinned down.

    Reached over the WSL interop mount, because the path `docker info` reports
    is no use here: under Desktop's WSL integration the daemon answers
    `DockerRootDir=/var/lib/docker`, and that is a path inside Desktop's OWN
    utility VM. The distro the launcher runs in has no `/var/lib/docker` at all
    — `df` on it fails outright — so the old answer sent `free_bytes()` walking
    up to `/var/lib` and reporting the distro's 954 GiB for a Docker whose real
    budget was 32 GiB of room on C: (measured on the gate box, 2026-09-16).

    Exactly one match is an answer. None, or several Windows profiles each with
    their own Desktop install, is "could not be established" — the caller
    renders that *unchecked*, which is the honest reading. Guessing which
    profile owns the running daemon would put a number under a refusal that
    nothing measured. Each profile offers at most one candidate, found by
    `_wsl_profile_disk()` through the same settings chain as Windows itself
    (T199); a profile whose settings name a location that cannot be found, or
    cannot be read at all, may be the daemon's, so it makes the answer None too.

    Unbounded, and the only unbounded reach `preflight.gather()` makes: every
    `docker` probe in this module goes through `_bounded()`, but `iterdir()`
    and `is_file()` here cross drvfs into Windows, and a mapped network drive
    whose server is gone can sit there for tens of seconds per letter. Not
    measured — the gate box had two local drives and the whole search was
    instant — so it is recorded rather than fixed behind a number nobody took.
    """
    found: list[Path] = []
    unresolved = 0
    for mount in _windows_drive_mounts():
        try:
            profiles = sorted((mount / "Users").iterdir())
        except OSError:
            # Not every drive has a Users directory, and an unreadable one is
            # not an error worth a log line per drive per preflight.
            continue
        for profile in profiles:
            known, candidate = _wsl_profile_disk(profile)
            if not known:
                unresolved += 1
            elif candidate is not None:
                found.append(candidate)
    if unresolved == 0 and len(found) == 1:
        return found[0]
    logger.info(
        f"Docker Desktop provides the daemon, but its data disk could not be pinned down "
        f"on a Windows drive ({len(found)} candidates, {unresolved} profiles whose settings "
        f"could not be resolved); its free space stays unchecked"
    )
    return None


_DESKTOP_WSL_SETTINGS = ("AppData", "Roaming", "Docker")
"""Where Docker Desktop keeps its settings, relative to a Windows user profile (`%APPDATA%`)."""


def _wsl_profile_disk(profile: Path) -> tuple[bool, Path | None]:
    """(known, candidate) for one Windows profile, as the distro sees it.

    The Windows chain (`_read_settings_chain()` then `_configured_data_root()`),
    each Windows drive path translated by `_through_wsl_mount()`:
    `E:\\DockerDesktopWSL` is `/mnt/e/DockerDesktopWSL`.

    * `(True, path)`: the location the settings name, found; or, when they name
      none, the profile's default `docker_data.vhdx`.
    * `(True, None)`: nothing of Docker Desktop's here — no settings file (a
      definite "not there") and no default disk.
    * `(False, None)`: the settings name a location that cannot be found from
      here (a stale default may sit beside it), or any error finding or reading
      the settings file — a profile this distro cannot look into included. Not
      knowable, so the caller answers None.
    """
    settings, store = _read_settings_chain(profile.joinpath(*_DESKTOP_WSL_SETTINGS))
    if settings is None:
        return False, None
    configured, location = _configured_data_root(settings, _through_wsl_mount, store)
    if configured:
        return location is not None, location
    default = profile.joinpath(*_DESKTOP_WSL_VHDX)
    return True, (default if _is_file(default) else None)


def _through_wsl_mount(location: PureWindowsPath) -> Path | None:
    """An absolute Windows path as this WSL distro reaches it; None for a UNC share.

    `E:\\X` is `<_WSL_MOUNT_ROOT>/e/X`. A share has no `/mnt/<letter>` to stand
    for it, so a location on one cannot be measured from here.
    """
    drive = location.drive
    if len(drive) == 2 and drive[1] == ":" and drive[0].isalpha():
        return _WSL_MOUNT_ROOT.joinpath(drive[0].lower(), *location.parts[1:])
    return None


_CONTAINERD_ROOT = Path("/var/lib/containerd")
"""Where a Linux daemon's containerd image store writes.

Docker 29 with the containerd image store keeps its layers and build cache
here, NOT under `DockerRootDir`: `data-root` moves `/var/lib/docker`, and the
containerd store stays on the root disk. Measured on yulon-ubuntu2 on
2026-10-28 — `DockerRootDir` was `/mnt/coa/docker` on a 135 GB disk, this
directory was on the root disk with 0 B free, and the first build died with
"no space left on device" while preflight reported 135 GB free.

`docker info` does not report containerd's own configured `root`
(`/etc/containerd/config.toml` may move it), so this is the path used, and a
daemon that keeps it elsewhere is not something this can tell. A path that is
not a directory here is "could not tell", and the caller keeps the data-root
answer.
"""

_CONTAINERD_SNAPSHOTTER = "io.containerd.snapshotter.v1"
"""The snapshotter name that says the image store is containerd's."""


def _containerd_image_store(info: dict[str, object]) -> bool:
    """Did this daemon say it uses the containerd image store?

    Docker 29's containerd store reports `Driver=overlayfs` (the classic
    overlay2 store reports `overlay2`) and/or a `DriverStatus` pair
    `["driver-type", "io.containerd.snapshotter.v1"]`. Either is enough; a
    daemon whose answer says neither is read exactly as it was before this
    existed.
    """
    driver = info.get("Driver")
    if isinstance(driver, str) and driver.strip() in ("overlayfs", _CONTAINERD_SNAPSHOTTER):
        return True
    status = info.get("DriverStatus")
    if not isinstance(status, list):
        return False
    for entry in status:
        if isinstance(entry, (list, tuple)) and len(entry) >= 2:
            key, value = entry[0], entry[1]
        elif isinstance(entry, str):
            key, _, value = entry.partition(":")
        else:
            continue
        if (
            isinstance(key, str)
            and key.strip().lower() in ("driver-type", "driver type")
            and isinstance(value, str)
            and _CONTAINERD_SNAPSHOTTER in value
        ):
            return True
    return False


def _daemon_is_rootless(info: Mapping[str, object]) -> bool:
    """Whether `docker info` says this daemon runs in rootless mode (`name=rootless`)."""
    options = info.get("SecurityOptions")
    if not isinstance(options, list):
        return False
    return any(isinstance(item, str) and "name=rootless" in item for item in options)


def docker_containerd_root(run: RunCmd | None = None) -> Path | None:
    """The disk the containerd image store writes, or None when this daemon has none.

    Linux only: the caller asks it only when `detect()` answered "linux". On
    Docker Desktop (including its WSL integration) the store is inside the
    VM's own disk, which `_windows_data_root()`/`_desktop_wsl_vhdx()` already
    measure, so this answers None there.

    None is also the answer for overlay2 (no containerd store), for a daemon
    that did not answer, and for a containerd root that is not a readable
    directory — every one of those keeps today's answer, which is the data
    root's free space. It never falls back to `DockerRootDir` with a *number*
    for containerd: a path that cannot be read is not a zero.

    Under rootless engines (`docker-rootless`, `podman`, or a daemon reporting
    `name=rootless` in `SecurityOptions`) this is None: image layers live under
    the user's own rootless data dir (`~/.local/share/docker`), never
    `/var/lib/containerd`.
    """
    from yulon import engine as engine_seam

    if engine_seam.is_rootless_engine():
        return None
    info = docker_info(run)
    if info is None:
        return None
    if _daemon_is_rootless(info):
        return None
    operating_system = info.get("OperatingSystem")
    if (
        isinstance(operating_system, str)
        and operating_system.strip() == _DOCKER_DESKTOP_OPERATING_SYSTEM
    ):
        return None
    root = info.get("DockerRootDir")
    if not isinstance(root, str) or not root.strip():
        logger.info(f"docker info reported DockerRootDir={root!r}; no data root to fall back on")
        return None
    if not _containerd_image_store(info):
        return None
    try:
        if not _CONTAINERD_ROOT.is_dir():
            logger.info(f"{_CONTAINERD_ROOT} is not a directory; keeping the data-root answer")
            return None
    except OSError as exc:
        logger.info(f"could not look at {_CONTAINERD_ROOT}: {exc}")
        return None
    return _CONTAINERD_ROOT


def _linux_data_root(run: RunCmd | None) -> Path | None:
    """Where a daemon reached from a Linux (or WSL) launcher actually keeps its images.

    Asked of the daemon rather than assumed, because `detect()` answers "linux"
    inside WSL too and two very different daemons arrive here: a Docker Engine
    installed in this filesystem, and Docker Desktop's, reached through WSL
    integration. The old constant `/var/lib/docker` was right for the first and
    measured the wrong filesystem for the second.
    """
    info = docker_info(run)
    if info is None:
        return None
    operating_system = info.get("OperatingSystem")
    if not isinstance(operating_system, str) or not operating_system.strip():
        logger.info(
            f"docker info reported OperatingSystem={operating_system!r}; treating as unknown"
        )
        return None
    if operating_system.strip() == _DOCKER_DESKTOP_OPERATING_SYSTEM:
        return _desktop_wsl_vhdx()
    root = info.get("DockerRootDir")
    if not isinstance(root, str) or not root.strip():
        logger.info(f"docker info reported DockerRootDir={root!r}; treating as unknown")
        return None
    return Path(root)


_ORBSTACK_DATA_GROUP = ("Library", "Group Containers", "HUAQ24HBR6.dev.orbstack")
"""Where OrbStack keeps its sparse container data on macOS host APFS storage."""


def macos_orbstack_data_root(home: Path | None = None) -> Path:
    """The macOS host path whose APFS volume backs OrbStack's container storage."""
    user_home = home if home is not None else Path.home()
    group_dir = user_home.joinpath(*_ORBSTACK_DATA_GROUP)
    return group_dir if group_dir.exists() else user_home


def macos_docker_desktop_data_root() -> Path:
    """Docker Desktop's configured or default VM disk path on macOS."""
    store = docker_desktop_settings_file()
    configured = _settings_data_folder(store) if store is not None else None
    return configured if configured is not None else _macos_default_data_root()


def docker_desktop_data_root(run: RunCmd | None = None) -> Path | None:
    """The path whose free space decides whether the build fits. None = unknown.

    This is NOT the server directory. On Windows and macOS the images and the
    build cache live inside the Linux VM's disk, so measuring the folder the
    user picked answers for the wrong drive entirely (`rust-prior-art.md` §3) —
    what has to be measured is the host file that backs the VM.

    * Linux: whatever the daemon says, via `_linux_data_root()`. It used to be
      the constant `/var/lib/docker`, which is only true of an engine installed
      in this filesystem; under Docker Desktop's WSL integration it named a
      directory that does not exist in the distro at all (T39).
    * Windows: see `_windows_data_root()`. The first location Docker Desktop's
      settings name — the folder a disk moved with "Disk image location" sits
      in (`CustomWslDistroDir`, T199), else `dataFolder`/`diskPath` — if it is
      found, and None (unchecked) if it is not or the file cannot be read;
      with nothing named, `%LOCALAPPDATA%\\Docker\\wsl` — the WSL2 backend's default
      home for `docker_data`. The fallback stopped being merely believed on
      2026-09-16: on a Windows 11 box with Docker Desktop 29.7.2 and no
      `dataFolder` key set at all, the disk was
      `%LOCALAPPDATA%\\Docker\\wsl\\disk\\docker_data.vhdx`. That is one level
      below what this returns, which does not matter to the caller — free space
      is a property of the volume, and both are on it — but the directory is
      the one that exists whether or not Desktop has created the disk yet.
    * macOS: the settings store's `diskPath`/`DataFolder`, falling back to
      Docker Desktop's default sparse disk (`Docker.raw`). `preflight` measures
      HOST free space on the volume holding that file — the answer to "can the
      sparse image keep growing", which is the failure a long build actually
      hits. The VM's own *allocation* (the virtual-disk cap that can fill with
      host room to spare) is a different number this app cannot read yet, and
      remains the open question behind the `unchecked` marker until the first
      Mac gate measures it. Both the path and its keys are documented rather
      than observed by this project, so they are read defensively and a miss
      falls through to the default instead of refusing a Mac with plenty of
      room.
    """
    here = detect()
    if here == "linux":
        return _linux_data_root(run)
    if here == "macos":
        from yulon import engine as engine_seam

        if engine_seam.is_orbstack():
            return macos_orbstack_data_root()
        return macos_docker_desktop_data_root()
    return _windows_data_root()


def _windows_host_path(location: PureWindowsPath) -> Path:
    """A validated absolute Windows path as a path on this host: as it stands, on Windows.

    The one call between the settings chain and the filesystem on the Windows
    branch, so a POSIX test host can point it at a folder standing in for the
    drives.
    """
    return Path(str(location))


def _windows_data_root() -> Path | None:
    """Windows' answer for `docker_desktop_data_root()`. None = *unchecked*.

    * No settings file, or one that names no location: `%LOCALAPPDATA%\\Docker\\wsl`,
      unconditionally, exactly as before T199 — it is where Desktop will create
      its disk.
    * Settings that name a location (`_configured_data_root()`): that location
      if it is found, else None. Never the default then: the settings say the
      disk is elsewhere, and the default may be the stale copy a move left
      behind — its drive's free space under a refusal would be a guess. Before
      T199 `CustomWslDistroDir` was not read at all, so a player who followed
      the "Docker's disk" refusal's advice was refused again for the drive they
      had moved the disk off.
    * A settings file that is there but cannot be read (a sharing violation
      while Desktop rewrites it, bad JSON, a BOM): None. It may name a move.

    Only the folder is taken from `docker_desktop_settings_file()`: which file
    in it is read is `_read_settings_chain()`'s, because that function's own
    choice rests on `is_file()`, which answers False for a current store that
    is there but cannot be looked at — and the older file would then speak
    for a store that may name a move.
    """
    named = docker_desktop_settings_file()
    local = os.environ.get("LOCALAPPDATA")
    default = (Path(local) / "Docker" / "wsl") if local else None
    if named is None:
        return default
    settings, store = _read_settings_chain(named.parent)
    if settings is None:
        return None
    configured, location = _configured_data_root(settings, _windows_host_path, store)
    return location if configured else default


def _configured_data_root(
    settings: Mapping[str, object],
    to_host: Callable[[PureWindowsPath], Path | None],
    store: str,
) -> tuple[bool, Path | None]:
    """(configured, location): what Docker Desktop's settings name, and whether it was found.

    The first key that names anything decides — `_WINDOWS_CUSTOM_DISK_KEY`,
    then `_DOCKER_DESKTOP_SETTINGS_KEYS` in order — and a later key is never a
    fallback for an earlier one that cannot be found: it is no better a guess
    than the default. A key names nothing when it is absent, null or an empty
    string; that is how Docker Desktop reads an empty `customWslDistroDir`
    ("customWslDistroDir is empty, setting it to the default value", seen in
    com.docker.backend.exe on the Windows gate box, 2026-10-03).

    Found means: an absolute Windows path (`PureWindowsPath`, so the rule is the
    same on any host — `E:X`, `\\X` and `E:` are not absolute, a UNC share is),
    that `to_host` can place, and then for the moved disk
    `<dir>\\disk\\docker_data.vhdx` is a file — `<dir>\\disk` is returned, a
    folder, because `disk_usage` reads a folder reliably on every Windows
    Python — and for a legacy key `_legacy_disk_folder()` finds a disk image
    there. Anything else is `(True, None)`, with one log line naming the key
    and the value.
    """
    keys = (_WINDOWS_CUSTOM_DISK_KEY, *_DOCKER_DESKTOP_SETTINGS_KEYS)
    for key in keys:
        value = settings.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        location = _absolute_windows_path(value)
        host = to_host(location) if location is not None else None
        if host is not None:
            if key == _WINDOWS_CUSTOM_DISK_KEY:
                if _is_file(host / "disk" / "docker_data.vhdx"):
                    return True, host / "disk"
            else:
                folder = _legacy_disk_folder(host)
                if folder is not None:
                    return True, folder
        logger.info(
            f"{store} names {key}={value!r}, which cannot be found as an absolute folder "
            f"holding Docker Desktop's disk; its free space stays unchecked"
        )
        return True, None
    return False, None


def _absolute_windows_path(value: object) -> PureWindowsPath | None:
    """`value` as an absolute Windows path (drive and root, or a UNC share), else None."""
    if not isinstance(value, str):
        return None
    location = PureWindowsPath(value)
    return location if location.is_absolute() else None


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError as exc:
        logger.debug(f"could not look at {path}: {exc}")
        return False


_DISK_IMAGE_SUFFIXES = (".vhdx", ".raw")
"""What a Docker Desktop disk image is called at the end: WSL2's and Hyper-V's
`.vhdx` (`docker_data.vhdx` measured on the Windows gate box), and the `.raw`
sparse image macOS's settings keys share their names with."""


def _legacy_disk_folder(host: Path) -> Path | None:
    """The folder holding the disk image a legacy key names, or None without that proof.

    `dataFolder`/`diskPath`/`virtualDiskPath` predate anything this project
    measured, so a path that merely exists is no evidence that Docker's disk
    lives there (round 3 of T199). It must BE a disk image (`.vhdx`, `.raw`,
    any case), returned as its folder like the moved disk, or be a folder
    holding one directly. One level only: an image further down is a layout
    nothing on record says a legacy key points at. No older file name such as
    a Hyper-V `DockerDesktop.vhdx` is spelled out — nothing in this repository
    or the Rust launcher records one — and the suffix rule covers it anyway.
    """
    if host.suffix.lower() in _DISK_IMAGE_SUFFIXES and _is_file(host):
        return host.parent
    try:
        children = sorted(host.iterdir())
    except OSError as exc:
        logger.debug(f"could not list {host}: {exc}")
        return None
    for child in children:
        if child.suffix.lower() in _DISK_IMAGE_SUFFIXES and _is_file(child):
            return host
    return None


_SETTINGS_NAMES = ("settings-store.json", "settings.json")
"""Docker Desktop's settings files, current first; the older one only stands in when
the current one is definitely not there."""


def _read_settings_chain(folder: Path) -> tuple[Mapping[str, object] | None, str]:
    """(settings, where): Docker Desktop's settings in `folder`, strictly.

    `settings-store.json`, else `settings.json` — but only on a definite
    `FileNotFoundError` for the first, never on an `is_file()` that said False:
    that call swallows errors (every `OSError` on Python 3.14, and a directory
    is never a file), so it cannot tell "not there" from "cannot look". Neither
    there is `{}`: a fresh install names nothing. Anything else that stops a
    read — a sharing violation, a permission refusal, a folder where a file
    should be, bad JSON, a JSON value that is not an object — is None, which
    the Windows and WSL branches answer *unchecked*: the file may name a move
    this code cannot see. Strict UTF-8, not `utf-8-sig`: Docker Desktop itself
    refuses a store that starts with a BOM (measured on the Windows gate box,
    2026-09-16).
    """
    for name in _SETTINGS_NAMES:
        store = folder / name
        try:
            with store.open(encoding="utf-8") as fh:
                parsed = json.load(fh)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            logger.info(f"could not read {store}: {exc}; Docker's disk stays unchecked")
            return None, str(store)
        if not isinstance(parsed, dict):
            logger.info(f"{store} is not a JSON object; Docker's disk stays unchecked")
            return None, str(store)
        return parsed, str(store)
    return {}, str(folder / _SETTINGS_NAMES[0])


def _read_settings(store: Path) -> dict[str, object] | None:
    """Docker Desktop's settings store as a JSON object, or None if it cannot be read as one.

    macOS's reader, unchanged by T199: there an unreadable file falls through
    to the default.
    """
    try:
        with store.open(encoding="utf-8") as fh:
            parsed = json.load(fh)
    except (OSError, ValueError) as exc:
        logger.debug(f"could not read {store}: {exc}")
        return None
    return parsed if isinstance(parsed, dict) else None


def _settings_data_folder(store: Path) -> Path | None:
    """The data root Docker Desktop's settings name, if that file can be read at all."""
    settings = _read_settings(store)
    return _legacy_data_folder(settings) if settings is not None else None


def _legacy_data_folder(settings: Mapping[str, object]) -> Path | None:
    """The first non-empty `_DOCKER_DESKTOP_SETTINGS_KEYS` value, in tuple order."""
    for key in _DOCKER_DESKTOP_SETTINGS_KEYS:
        value = settings.get(key)
        if isinstance(value, str) and value.strip():
            return Path(value)
    return None


# Folder-name fragments that mean a cloud sync client owns this directory. A
# 2.4 GB checkout of build artefacts inside one is not a slow install, it is a
# sync client rewriting files under a compiler and a user's quota exhausted
# overnight. Matched case-insensitively against the path's PARTS, so a folder
# genuinely called "OneDrive" anywhere above the install is enough.
_SYNCED_DIR_NAMES = ("onedrive", "dropbox", "google drive", "googledrive", "icloud drive")
# The install scripts refuse these outright (e.g. install-wow-wotlk-fedora.sh's
# `case "$SERVER_DIR" in /|"$HOME"|/root|/tmp|...`). Mirrored here so the GUI
# refuses them at the picker instead of after the user has typed a sudo
# password and waited through Docker discovery, which is where the script's
# refusal actually lands (live gate on clean Fedora 44, 2026-08-25).
_RESERVED_SERVER_DIRS = (
    "/home",
    "/media",
    "/mnt",
    "/opt",
    "/root",
    "/srv",
    "/tmp",
    "/var",
    "/etc",
    "/usr",
    "/boot",
    "/proc",
    "/sys",
    "/dev",
    "/private",
    "/private/tmp",
    "/private/var",
    "/private/etc",
)
# Windows has no shell installer to mirror, so this list answers to nothing but
# the same rule: a reinstall removes the folder it was given, and these are
# folders nobody may hand it. Matched case-insensitively because NTFS is.
_RESERVED_WINDOWS_DIRS = (
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "users",
)
_ICLOUD_MARKER = "com~apple~clouddocs"
"""How iCloud Drive spells itself on disk (`~/Library/Mobile Documents/com~apple~CloudDocs`)."""


def _canonical(path: Path) -> Path:
    """`realpath -m --` in Python: resolve symlinks, tolerate a missing tail.

    The install scripts canonicalise with `realpath -m -- "$SERVER_DIR"` BEFORE
    their `case`, so a purely lexical `os.path.normpath` here cannot deliver the
    one guarantee this mirror exists for. On Fedora Atomic `/home` is a symlink
    to `/var/home`: a picker that returns `/home/user` and a script that sees
    `/var/home/user` disagree about whether the path is `$HOME`, and the user pays
    for the disagreement with a sudo password and a wait.

    `strict=False` never raises for a path that does not exist; the guard is for
    the ones that do raise - a symlink loop, or a mount present in the tree but
    not answering.
    """
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError):
        return Path(os.path.normpath(str(path)))


def _home_readable() -> bool:
    """Whether `Path.home()` answers at all. It raises when HOME is unset."""
    try:
        Path.home()
    except (RuntimeError, OSError):
        return False
    return True


def _reserved_dir_reason(server_dir: Path) -> str | None:
    """Why this is a place no server may be installed, or None.

    Three shapes, all of which the scripts already refuse and the GUI did not:
    a filesystem root, the user's home itself, and the well-known system trees.
    Installing into any of them means a later `rm -rf` of that path during a
    reinstall, which is why the scripts treat it as fatal rather than a warning.

    The home directory is the one that actually bites: the picker opens there,
    and `server_dir_problem()` used to pass it, so a click-through reached the
    script and died with "Cannot use '/home/user' as the install location" only
    after the sudo password had been entered.
    """
    lexical = Path(os.path.normpath(str(server_dir)))
    resolved = _canonical(server_dir)
    spellings = (lexical, resolved)
    if any(one.parent == one for one in spellings):
        return (
            f"{server_dir} is the root of a filesystem. Pick a dedicated subfolder inside it, "
            "not the drive itself."
        )
    if _home_readable():
        home = Path.home()
        if any(one in (Path(os.path.normpath(str(home))), _canonical(home)) for one in spellings):
            return (
                f"{server_dir} is your home folder itself. A server install owns the folder it "
                "is given - a reinstall removes it - so pick a dedicated subfolder inside your "
                "home folder instead."
            )
    if any(one.as_posix() in _RESERVED_SERVER_DIRS for one in spellings):
        return (
            f"{server_dir} is a system directory. Pick a folder under your home directory instead."
        )
    if any(
        len(one.parts) == 2 and one.parts[1].lower() in _RESERVED_WINDOWS_DIRS for one in spellings
    ):
        return (
            f"{server_dir} is a Windows system folder. Pick a folder under your user folder "
            "instead."
        )
    return None


def server_dir_problem(server_dir: Path) -> str | None:
    """Why this folder is a bad place for a server install, in the user's words.

    None means "no known problem", which is not the same as "proved good" —
    `docker.bind_mount_ok()` is the check that cannot be wrong, and this one
    exists to explain *why* a mount would fail, or to catch the failures that
    only show up hours later:

    * a cloud-synced folder (OneDrive, Dropbox, Google Drive, iCloud Drive):
      the sync client rewrites files while the build reads them and uploads a
      multi-gigabyte checkout the user never meant to store;
    * a UNC path (`\\\\server\\share`): Docker Desktop cannot bind-mount one,
      and the failure arrives as an empty directory rather than an error;
    * a mapped network drive: the same, wearing a local drive letter.

    All three are refusals in preflight rather than warnings, because each of
    them fails AFTER the two-to-four-hour build rather than before it.
    """
    text = str(server_dir)
    if text.startswith("\\\\") or text.startswith("//"):
        # A WSL path is a network path to Windows and emphatically not one to
        # the user - it is their own machine, one virtualisation layer over.
        # Telling them to "pick a folder on this machine's own disk" answers a
        # question they did not ask, so this case gets its own words (tester
        # report, 2026-08-26). Docker Desktop refuses it either way: measured on
        # Windows 11, `docker run -v \\\\wsl.localhost\\...:/probe` fails with
        # "is not a valid Windows path".
        head = text.replace("/", "\\").lower()
        if head.startswith("\\\\wsl.localhost\\") or head.startswith("\\\\wsl$\\"):
            return (
                f"{server_dir} is inside WSL. Docker Desktop cannot bind-mount a WSL path from "
                "Windows, so the containers would see an empty folder. If that server was "
                "installed by the DML Launcher it already has its own Docker inside that "
                "distro - manage it from there, or install a separate server here with a "
                "folder on the Windows side."
            )
        return (
            f"{server_dir} is a network path. Docker Desktop cannot share one with its Linux "
            "VM, so the install would appear to work and the containers would see an empty "
            "folder. Pick a folder on this machine's own disk."
        )
    lowered = [part.lower() for part in Path(text).parts]
    if any(_ICLOUD_MARKER in part for part in lowered):
        return (
            f"{server_dir} is inside iCloud Drive, which syncs and evicts files while the "
            "server is running. Pick a folder outside it."
        )
    for part in lowered:
        for name in _SYNCED_DIR_NAMES:
            if part == name or part.startswith(f"{name} -"):
                return (
                    f"{server_dir} is inside a cloud-synced folder ({part}). The sync client "
                    "would rewrite files under the compiler and upload the whole checkout. "
                    "Pick a folder outside it."
                )
    mapped = _mapped_network_drive(server_dir)
    if mapped is not None:
        return (
            f"{server_dir} is on {mapped}, a mapped network drive. Docker Desktop cannot share "
            "one with its Linux VM. Pick a folder on this machine's own disk."
        )
    # Last, so a path that is BOTH a drive root and a mapped network drive is
    # refused with the network reason. A bare mapped drive used to be answered
    # "pick a subfolder inside it", which walks the user into a second refusal.
    return _reserved_dir_reason(server_dir)


def _mapped_network_drive(path: Path) -> str | None:
    """The drive letter, if `path` sits on a Windows network drive. None otherwise.

    `GetDriveTypeW` is asked rather than a heuristic about drive letters,
    because a mapped drive is indistinguishable from a local one by name. Off
    Windows there is nothing to ask and the answer is None.
    """
    if detect() != "windows":
        return None
    drive = os.path.splitdrive(str(path))[0]
    if not drive:
        return None
    try:
        import ctypes

        # `getattr`, not `ctypes.windll`: the attribute only exists on Windows,
        # and CI type-checks on Linux, where naming it directly is an error —
        # while a `type: ignore` for that is itself an error when the same
        # checker runs on a developer's Windows box. Same reason
        # `_registry_search_path()` imports `winreg` dynamically.
        kernel32 = getattr(ctypes, "windll").kernel32  # noqa: B009 - Windows-only attribute
        drive_type = kernel32.GetDriveTypeW(f"{drive}\\")
    except (AttributeError, OSError) as exc:  # pragma: no cover - non-Windows or no ctypes
        logger.debug(f"could not ask Windows what kind of drive {drive} is: {exc}")
        return None
    return drive if drive_type == _DRIVE_REMOTE else None


_DRIVE_REMOTE = 4
"""`DRIVE_REMOTE` from winbase.h — what `GetDriveTypeW` returns for a network drive."""


class KeepAwake(Protocol):
    """A held assertion that the machine must not doze off. Released on exit."""

    def __enter__(self) -> None: ...

    def __exit__(self, *exc: object) -> None: ...


_gui_thread: threading.Thread | None = None
"""The thread running the window's event loop, once the GUI has named it.

`None` in a process that never started a window: the headless harness
(`yulon.install_wiring`), `--provision`, a test. That is not a missing fact —
it is the fact that there is no GUI thread here, which is what
`keep_awake()`'s Windows refusal reads.
"""


def declare_gui_thread() -> None:
    """Record THIS thread as the one that runs the window's event loop.

    `main.py`, beside `QApplication(sys.argv)`, is the only production caller;
    the two tests in `test_platform.py` that declare a GUI thread call it too —
    one to see that thread refused, one to see a worker beside it held —
    because the refusal reads what this records. It is a declaration
    rather than a detection because detecting it
    means asking Qt, and this module may not import Qt (style-guide §3) — and
    because a test suite that keeps one session-wide `QApplication` on its own
    main thread would otherwise be indistinguishable from a running launcher.

    What holds `main.py` to making the call is
    `test_the_launcher_declares_which_thread_is_its_gui_thread`, which starts
    the real entry point in a child process and fails if the declaration did
    not arrive.
    """
    global _gui_thread
    _gui_thread = threading.current_thread()


def gui_thread() -> threading.Thread | None:
    """The declared GUI thread, or `None` in a process that never started a window."""
    return _gui_thread


@contextmanager
def keep_awake(
    *,
    platform_id: Callable[[], PlatformId] = detect,
    spawn: Callable[[list[str]], subprocess.Popen[bytes]] | None = None,
    gui_thread: Callable[[], threading.Thread | None] = gui_thread,
) -> Iterator[None]:
    """Hold the machine awake for the duration of the block. Best effort, and it says so.

    **What this promises, exactly.** An *idle* machine will not go to sleep
    mid-compile. That is the case that actually eats a four-hour build: nobody
    touches the keyboard for three hours because the build is the whole point.

    **What it cannot promise, and the roadmap's wording overpromises here.**
    Closing the laptop lid still suspends the machine, on both platforms.
    `caffeinate` does not override the lid action without an external display
    and power, and `SetThreadExecutionState` does not either — the lid is a
    power *setting*, and rewriting a user's power settings is not something an
    installer may do behind their back. The lid case is UI copy shown before
    the build starts, not an assertion. This docstring is the flag.

    macOS: `caffeinate -dims -w <our pid>` — a child that dies when we do, so
    there is no cleanup path to forget. Unverified: `caffeinate` ships with the
    OS and `-dims` is believed to be the right assertion set for a Docker
    Desktop VM, and neither claim has been executed on a Mac by this project.

    Windows: `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)`,
    which is a THREAD-scoped assertion — it must be set and cleared on the same
    thread, and it only holds while that thread lives. The only correct caller
    is therefore the thread that runs the install for its whole length, and the
    refusal below names the one thread that provably is not that: the GUI's
    event-loop thread, which hands every install to a `QThread`
    (`ui/widgets/log_panel.py`) and would be claiming a guarantee the install
    does not have.

    WHICH thread that is comes from `declare_gui_thread()`, not from
    `threading.main_thread()`. Until 2026-09-05 the test was main-thread
    identity, and it was wrong for the entry point that needs the assertion
    most: `install_wiring`'s headless harness iterates the engine's generator
    on its own main thread, so that thread IS the one doing the install and
    lives exactly as long. Measured on `yulon-win11-gate`, 2026-09-05 05:12:16
    box-local, the TBC second press at `745307ad` logged `not holding this
    machine awake: keep_awake() must run on the worker thread doing the
    install` and ran the whole install unheld (bug-checklist §43). A process
    that never started a window declares nothing, so nothing refuses it.

    Linux: `systemd-inhibit --what=idle:sleep ... sleep infinity`, detached,
    terminated on exit — the `caffeinate` shape. Unlike `caffeinate -w` it
    does not die with us on its own, so the `finally` matters here. A box
    without systemd gets the same warning as a Mac without `caffeinate`.
    """
    here = platform_id()
    if here == "macos":
        with _held_by(["caffeinate", "-dims", "-w", str(os.getpid())], "this Mac", spawn):
            yield
        return
    if here == "linux":
        argv = [
            "systemd-inhibit",
            "--what=idle:sleep",
            "--who=Yu'lon",
            "--why=installing a server",
            "sleep",
            "infinity",
        ]
        with _held_by(argv, "this machine", spawn):
            yield
        return
    if here == "windows":
        if gui_thread() is threading.current_thread():
            raise RuntimeError(
                "keep_awake() must run on the thread doing the install, and this is the GUI "
                "thread: Windows scopes the assertion to the thread that set it, and the GUI "
                "thread hands the install to a worker, so holding it here would claim a "
                "guarantee the install does not have."
            )
        with _keep_awake_windows():
            yield
        return
    logger.debug(f"keep_awake() is a no-op on {here}")
    yield


@contextmanager
def _held_by(
    argv: list[str],
    what: str,
    spawn: Callable[[list[str]], subprocess.Popen[bytes]] | None,
) -> Iterator[None]:
    """Spawn a keep-awake helper for the block; a helper that will not start is a warning."""
    start = spawn if spawn is not None else _spawn_detached
    try:
        child = start(argv)
    except OSError as exc:
        logger.warning(f"could not hold {what} awake ({exc}); the build may be interrupted")
        yield
        return
    logger.info(f"holding {what} awake for the build: {' '.join(argv)}")
    try:
        yield
    finally:
        try:
            child.terminate()
        except OSError:
            pass


def _spawn_detached(argv: list[str]) -> subprocess.Popen[bytes]:
    """Start a helper process we do not read from and will terminate ourselves."""
    return subprocess.Popen(
        argv,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        # Sanitised like every other spawn: this one starts `systemd-inhibit`
        # or `caffeinate`, and a frozen launcher that hands them its own
        # libraries gets a keep-awake that silently never starts. Missed on the
        # first pass of the library-path fix precisely because it is the one
        # spawn site not in `runner` and not named in `creationflags()`'s list.
        env=runner.child_env(),
        creationflags=runner.creationflags(),
    )


_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
"""`SetThreadExecutionState` flags: keep the assertion until cleared; no sleep.

`ES_DISPLAY_REQUIRED` is deliberately NOT among them. Keeping a laptop's screen
lit for four hours to compile a server is a battery cost with no benefit — the
build does not need the display, only the CPU.
"""


def _windows_execution_state(flags: int) -> int:
    """`SetThreadExecutionState(flags)`, as its own function so a test can stand in for it.

    A seam rather than a `ctypes` patch: no box this suite runs on has a
    Windows power API, so replacing this one call is the only way a test can
    assert WHICH flags were asserted and that they were cleared again. Every
    other check of the Windows branch could only ever watch it fail to find
    `ctypes.windll`. `getattr` for the reason `_mapped_network_drive()` gives.
    """
    import ctypes

    set_state = getattr(ctypes, "windll").kernel32.SetThreadExecutionState  # noqa: B009
    return int(set_state(flags))


@contextmanager
def _keep_awake_windows() -> Iterator[None]:
    """Assert `ES_SYSTEM_REQUIRED` on THIS thread, and clear it on the way out.

    Executed against a real `SetThreadExecutionState` for the first time on
    2026-09-05: a headless `install_wiring` press on `yulon-win11-gate` logged
    `holding this machine awake for the build: SetThreadExecutionState(
    ES_CONTINUOUS | ES_SYSTEM_REQUIRED)` at 13:30:21 box-local, so the call
    resolved and Windows answered non-zero
    (`.notes/gates/bug43-keepawake-win11-2026-09-05/`). What the OS then DOES
    with the assertion — that an idle machine really stays awake for hours —
    is still unmeasured; roadmap 6.3's gate owns that half.

    A failure to set it is logged and the block still runs: an install that
    would have completed must not be refused because a power API said no.

    The success is logged too, at INFO. It is the only positive evidence a gate
    box can read afterwards — absence of the warning proves nothing about a
    line that might simply never have been reached — and bug-checklist §43's
    gate is a `yulon.log` read for exactly this pair.
    """
    try:
        held = _windows_execution_state(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)
    except (AttributeError, OSError) as exc:  # no `ctypes.windll` off Windows
        logger.warning(f"could not hold this machine awake ({exc}); the build may be interrupted")
        yield
        return
    if held:
        logger.info(
            "holding this machine awake for the build: "
            "SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)"
        )
    else:
        logger.warning("Windows refused the keep-awake assertion; the build may be interrupted")
    try:
        yield
    finally:
        _windows_execution_state(_ES_CONTINUOUS)


PRIVATE_MODE = 0o600
"""Owner read/write: the most a file holding a password may be (`.env`)."""


def write_private_atomically(path: Path, data: bytes) -> None:
    """Replace `path` with `data` atomically, never leaving it readable by anyone else (T127).

    `.env` holds the database root password and the bot dashboard's session
    secret. The two writers of it wrote a temp file with `write_text()`, which
    takes the umask (0644 or 0664), and renamed it over the file -- so every
    write WIDENED a 0600 `.env` to world-readable. Measured on yulon-ubuntu:
    `~/t120`'s `.env` was 0664.

    The temp file is created 0600 by `tempfile.mkstemp()`, so it is private from
    the first byte. It then takes the old file's mode only where
    that is at least as strict (`old & 0o600`): a 0400 file stays 0400, and a
    0664 one comes back 0600. On Windows the mode is not enforced (see
    `families.conf._write`), so this is a POSIX guarantee.

    The bytes are synced before the rename and the folder after it (T790), so a
    power cut leaves the new file or the old one, never an empty file where the
    old one was. The folder sync is `fsync_folder()`, best effort, as the compose
    writer's is.

    The temp is this call's own (T791): a name `tempfile.mkstemp` makes beside
    `path`, never a fixed `<name>.yulon-new` that a second writer of the same file
    would share. Any failure removes it, not only an `OSError`, because it holds
    the file's bytes -- the database password -- and must not stay beside `path`.
    """
    try:
        old = path.stat().st_mode & 0o777
    except FileNotFoundError:
        old = None
    mode = PRIVATE_MODE if old is None else old & PRIVATE_MODE
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.yulon-tmp-")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)  # atomic on POSIX and on Windows
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    fsync_folder(path.parent)


def fsync_folder(folder: Path) -> None:
    """Make a rename into `folder` survive a power cut, where POSIX lets this app ask.

    A rename is an entry in its folder, and after a power cut the old file can come
    back until the folder itself is synced. Windows cannot open a folder and is not
    asked. This runs after the rename, so a refusal is a warning: the new file is
    already in place, and reporting the write as failed would be untrue. The one
    folder sync for the private-file writer, the conf writer and the compose writer
    (T791).
    """
    if os.name == "nt":
        return
    try:
        fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        logger.warning(f"could not fsync {folder} after a rename into it: {exc}")
