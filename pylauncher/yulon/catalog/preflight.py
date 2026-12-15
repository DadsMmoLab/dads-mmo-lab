"""Preflight for the native install engine: refuse, don't warn (roadmap 6.2).

Two halves, deliberately separated. `gather()` collects facts about THIS
machine through seams (`platform.py` for the OS, `docker.py` for the daemon);
`evaluate()` is a pure function from those facts plus the entry's floors to a
typed report. The split is what makes every threshold testable without a
daemon, and it keeps the rule the layers already have: `platform.py` knows no
games, `catalog.json` holds the numbers, and neither knows the other's half.

**The tri-state discipline is the point.** Every check answers refuse, warn,
*unchecked* or pass, and `unchecked` is never rounded to either neighbour. A
stopped Docker Desktop prints well-formed zeroes, so a check that reads a
number without confirming the engine spoke refuses a perfectly good machine
with "0 GB of RAM" (`pyplan/rust-prior-art.md` §3). An unreadable measurement
is reported as "unchecked — that is not a pass".

**Every numeric floor is inherited, none is measured by this project.** They
come from the earlier Rust launcher's incidents, are carried as data in
`catalog.json` (`install.native`), and the first live gates exist to replace
them with measurements — see `catalog.NativeInstall`.

The free-space floors in particular are still UNVERIFIED, and this module is
not where they could be changed. The 40/60 GB pair is `rust-prior-art.md` §3
verbatim, with no measurement recorded behind it; the CMaNGOS entries' 20/30
pair came from the 7.3 plan, and on a one-drive box the two halves add to the
same 40/60. What the gate boxes DID measure, on 2026-09-02, is the half a `du`
can attribute to one install: `du -sh` on a finished server folder answered
2.3 GB for `~/wow-server` and 2.8 GB for `~/vanilla-server` on yulon-ubuntu,
and 3.9 GB for `~/tbc-server` on m910q — folders named by hand during the
gates, so which game each holds is read off the name rather than off an install
record. The Docker side could not be attributed at all: both boxes hold several
installs' images and one shared build cache. So nothing here proposes a better
number, and the installs that warned at 51 GB free went on to succeed.
"""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from yulon import docker, git, platform
from yulon.catalog import composegen
from yulon.catalog.catalog import CatalogEntry, ClientSpec, NativeInstall
from yulon.log import get_logger

logger = get_logger(__name__)

Verdict = Literal["pass", "warn", "unchecked", "refuse"]

GIB = 1024**3

PROBE_IMAGE = git.CONTAINER_GIT_IMAGE
"""What the bind-mount probe runs: the exact reference the clone stages pull.

Imported rather than spelled, because a tag and a digest are two different
image references. Writing `alpine/git` here made the probe pull a SECOND,
unpinned image and hand it a bind mount of the user's chosen directory, while
`git.ContainerGit` pulled the pinned one — two pulls, and the 30 s
`BIND_PROBE_TIMEOUT_SECONDS` budget had been reasoned about as covering the one
the clone needed anyway (review, 2026-08-23).
"""


@dataclass(frozen=True)
class Check:
    """One question, its answer, and what the user can do about it."""

    name: str
    verdict: Verdict
    detail: str
    remedy: str = ""

    def line(self) -> str:
        """One line for the log panel: the verdict, the question, the answer."""
        said = f"[{self.verdict}] {self.name}: {self.detail}"
        return f"{said} {self.remedy}".rstrip()

    def sentence(self) -> str:
        """The paragraph a player reads in a refusal or warning dialog (T431).

        `name: detail. remedy`: the name capitalised, and a full stop kept between the
        detail and the remedy, so the two are two plain sentences and not one run-on.
        """
        head = f"{self.name[:1].upper()}{self.name[1:]}: {self.detail.rstrip()}"
        if self.remedy and head[-1] not in ".!?":
            head += "."
        return f"{head} {self.remedy}".rstrip()


ClientValidate = Callable[[Path | None, ClientSpec], tuple[Check, ...]]
"""The client-folder seam: `clientdir.validate` with preflight's free-space reader bound in.

Declared here rather than beside `Verdict` so it can name `Check` without a
forward reference. `Path | None` is the first argument on purpose: "no folder
was chosen" is one of the rules, not a case for the caller to special-case
before asking.
"""


@dataclass(frozen=True)
class PortBlock:
    """A host port the install publishes that the OS would not let us bind (T574)."""

    port: int
    what: str
    kind: Literal["reserved", "in_use", "invalid"]
    text: str = ""
    """For `invalid`: the whole sentence, since there is no port to build one around."""


@dataclass(frozen=True)
class Facts:
    """What could be established about this machine. `None` means "not established".

    Every field is optional for the same reason: the absence of a fact is a
    fact of its own, and it must not arrive here as a zero.
    """

    platform_id: str
    docker_ready: bool
    in_wsl: bool = False
    """Is this "linux" a WSL distro rather than a Linux machine? (T40)

    `platform.detect()` answers "linux" for both — its own docstring says so —
    and a WSL distro is sized by Windows (`%UserProfile%\\.wslconfig`) whoever
    runs the daemon inside it, while a Linux machine is sized by itself. Every
    remedy below that names a place to click reads THIS rather than
    `platform_id`, because naming the other one is advice the user cannot carry
    out — which is the whole of T40.

    **It answers "which Linux is this", not "whose daemon is this."** A distro's
    `docker` may be Docker Desktop's through WSL integration or a Docker Engine
    installed inside the distro, and nothing here separates those two — see
    `Flavour` and `_WSL_IS_TWO_SHAPES`, which is why the `wsl` arms name both
    routes rather than picking one.

    Defaults to False, the plain Linux box, so a fact nobody established can
    never invent a Docker Desktop on a machine that has none.
    """
    steamos_docker_gone: bool = False
    """SteamOS, and no `docker` command: a Deck a SteamOS update took Docker from (T160).

    `platform.steamos_docker_removed()`, the same question that shows the
    Server tab's reinstall button, so the dead-daemon remedy names that button
    only when it is on screen. Asked only on Linux; False is "no" or "unasked".
    """
    compose_ready: bool | None = None
    """Whether `docker compose` works. `None` = not asked, because with no
    daemon there is nothing to ask (T56)."""
    compose_version: tuple[int, int, int] | None = None
    """What `docker compose version` says (T658), read only when it answered and only for an
    entry with a compose import service: its import and its Start need what Compose 2.5-2.9
    get wrong (`platform.COMPOSE_OLDEST_WORKING`). CMaNGOS and TrinityCore start only services
    whose dependencies start with them, and run on those versions.

    None is "not read", which refuses nothing."""
    compose_offer: bool = False
    """Whether `platform.update_compose()` can put a current Compose in place here (T658)."""
    vm: platform.VmResources | None = None
    data_root: Path | None = None
    data_root_free: int | None = None
    containerd_root: Path | None = None
    """Where Docker 29's containerd image store writes, when the daemon named it.

    A second disk, not a second spelling of `data_root`: `data-root` moves
    `/var/lib/docker`, while the containerd store stays in
    `/var/lib/containerd` on the root disk (measured on yulon-ubuntu2,
    2026-10-28). None when the daemon has no containerd store, is Docker
    Desktop's (measured on its own VM disk), or did not answer.
    """
    containerd_free: int | None = None
    """Free space where `containerd_root` writes; None is "not measured", not 0."""
    server_dir_free: int | None = None
    same_volume: bool | None = None
    dir_problem: str | None = None
    bind_mount: bool | None = None
    port_conflicts: tuple[str, ...] = ()
    ports_in_use: tuple[int, ...] = ()
    port_blocks: tuple[PortBlock, ...] = ()
    """Ports a BIND was refused on, a definite fact (T574); `ports_in_use` is only a connect."""
    selinux_enforcing: bool | None = None
    server_fs_type: str | None = None
    client_checks: tuple[Check, ...] = ()
    client_bind: bool | None = None
    """Could a container read the CLIENT folder? `None` is "nobody asked".

    Kept apart from `bind_mount`, which is the server folder's answer: they are
    routinely two different drives, and Docker Desktop shares them one tree at
    a time. `None` here is no daemon, or a folder the rules already refused —
    never a probe that ran and came back empty-handed, which is `False`.
    """
    runtime_engine: str = "docker"
    """Which container engine is active (`docker`, `docker-rootless`, `orbstack`, `podman`)."""


@dataclass(frozen=True)
class Spent:
    """What an earlier run of THIS install already put on disk, for the free-space rows (T112).

    Not a machine fact, so not a field of `Facts`: it is a fact about one
    folder's install record read against the daemon, and only the engine can
    establish it (`StagedInstaller._spent()`). The default is "nothing", which
    is a fresh install's floor — the safe direction for any caller that does not
    know.

    Found by the T95 gate on m910q (2026-09-24): installing WoW TBC into the
    folder that already held a finished, built TBC install was refused after one
    second, "21 GB free, and the install needs 40 GB". The floor on one drive is
    the data-root pair plus the server-folder pair, and the data-root pair is the
    BUILD's share (`NativeInstall.min_data_root_gb`: images and build cache) — a
    share that press was never going to spend again.
    """

    build: bool = False
    """The build is recorded AND the daemon holds every image it makes.

    `StagedInstaller.build_would_be_skipped()`'s rule, the one `stage_build`
    follows, so the floor is lowered on exactly the presses that skip the
    compile. A recorded build whose images are gone, or a daemon that will not
    say, compiles again and is asked for the whole floor.

    **The only thing spent that lowers a floor.** A first cut also had an
    `everything` flag (every recorded stage done) that turned any shortfall
    into a warning, 0 GB included. The record is a hint: each stage re-checks
    its own evidence and writes maps, mmaps or client data again when it finds
    them gone -- AzerothCore's client-data runs on every press -- so a full
    drive is refused whatever the record says (Codex review, 2026-09-24).
    """

    build_cache_bytes: int = 0
    """Docker's build cache, when this press will run the build again (T203).

    Found by the T179 live check (2026-10-03): a Centurion install whose
    compile had finished failed after it, and the next press was refused, "30
    GB free, and the install needs 40 GB", with 12.91 GB of build cache from
    that compile on the same disk. The resumed build reuses it rather than
    writing it again, so it counts toward the build's share of the floor --
    which never drops below what a FINISHED build is asked for (`evaluate()`).

    Only the cache THIS install's build added: `StagedInstaller._spent()` sets
    it to what Docker holds now less what it held when this folder's build last
    started (`native.BUILD_CACHE_FILE`), only when every stage before `build` is
    recorded and the build is not spent. 0 otherwise -- no record of the start,
    a cache now smaller than it, or Docker would not say. The whole machine's
    cache is never credited: most of it can be another server's or another Docker
    project's (Yu'lon removes the cache only when the player ticks it in Free Docker
    space…, T864; the credit then reads 0, because the cache is smaller than the recorded start),
    and the disk it would be credited against holds that server's
    database (review, 2026-10-04). Ignored when `build` is True.
    """

    server_dir_bytes: int = 0
    """What the server folder already holds, when this press will run the build again (T203).

    Found by the m910q live test of PR 294 (2026-10-04): a WotLK install on one
    drive lost its builder mid-compile, and the next press was refused, "46 GB
    free, and the install needs 46 GB" (45.58 against 45.73 GiB), because the 8
    GB server-folder share -- which sizes the checkout -- was asked for in full
    with the 2.20 GiB checkout already in the folder.

    `StagedInstaller._spent()` sets it on the cache credit's proof: every stage
    before `build` recorded, and the folder measured (`native.folder_bytes()`).
    `evaluate()` credits it up to the server-folder share and no further, only
    where that share adds to Docker's (one drive), and never below what a
    finished build is asked for. Ignored when `build` is True.
    """


NOTHING_SPENT = Spent()

BUILD_SPENT_NOTE = (
    " (this folder's build is already done and its images exist, so the build's share "
    "is not asked for again)"
)
"""Said on every free-space row a spent build lowered, so the smaller number explains itself."""


def build_cache_note(reused_bytes: int) -> str:
    """Said on every free-space row the reused build cache lowered (T203).

    Both figures: this module's GB (GiB, like every free-space number here, so
    the arithmetic on the line adds up) and Docker's own decimal one, so the
    player can find it again in `docker system df` or `docker buildx du`.
    """
    return (
        f" (this install's build added {reused_bytes / GIB:.1f} GB of build cache since it "
        f"started -- Docker counts it as {reused_bytes / 10**9:.2f} GB -- which the resumed build "
        "reuses instead of writing again, so that much is not asked for twice)"
    )


def folder_held_note(held_bytes: int) -> str:
    """Said on every free-space row the server folder's contents lowered (T203 fix round 3)."""
    return (
        f" ({held_bytes / GIB:.1f} GB of the server folder's share is already in the folder, "
        "from the stages this install finished, so that much is not asked for twice)"
    )


def _short_of(have_gb: float, need_gb: float) -> tuple[str, str]:
    """Two GB figures, the first below the second, spelled so they never read as equal.

    Whole numbers, unless both round to the same one: then one decimal, then
    two. Found by the m910q live test of PR 294 (2026-10-04): 45.58 free
    against 45.73 needed was refused as "46 GB free, and the install needs 46
    GB". Below a hundredth of a GB apart the first figure says it is less.
    """
    for places in (0, 1, 2):
        have, need = f"{have_gb:.{places}f}", f"{need_gb:.{places}f}"
        if have != need:
            return have, need
    return f"just under {need_gb:.2f}", f"{need_gb:.2f}"


@dataclass(frozen=True)
class Report:
    """Every check, and the shortcuts a caller needs to act on them."""

    checks: tuple[Check, ...] = field(default_factory=tuple)

    def refusals(self) -> tuple[Check, ...]:
        return tuple(check for check in self.checks if check.verdict == "refuse")

    def warnings(self) -> tuple[Check, ...]:
        return tuple(check for check in self.checks if check.verdict == "warn")

    def unchecked(self) -> tuple[Check, ...]:
        return tuple(check for check in self.checks if check.verdict == "unchecked")

    def ok(self) -> bool:
        """True when nothing refused. Warnings and unchecked items do not block."""
        return not self.refusals()

    def message(self) -> str:
        """Why the install was refused, as the paragraph a user reads.

        Only the refusals: a dialog that also recites the warnings buries the
        one sentence that says what to change.
        """
        return "\n".join(check.sentence() for check in self.refusals())


def gather(
    entry: CatalogEntry,
    server_dir: Path,
    *,
    client_dir: Path | None = None,
    client_validate: ClientValidate | None = None,
    platform_id: Callable[[], str] = platform.detect,
    docker_ready: Callable[[], bool] = platform.docker_ready,
    compose_ready: Callable[[], bool] = platform.compose_ready,
    compose_version: Callable[[], tuple[int, int, int] | None] = platform.compose_version,
    compose_offer: Callable[[], bool] = platform.compose_update_offered,
    vm_resources: Callable[[], platform.VmResources | None] = platform.vm_resources,
    data_root: Callable[[], Path | None] = platform.docker_desktop_data_root,
    containerd_root: Callable[[], Path | None] | None = None,
    disk_free: Callable[[Path], int | None] | None = None,
    dir_problem: Callable[[Path], str | None] = platform.server_dir_problem,
    bind_mount_ok: Callable[[Path], bool | None] | None = None,
    port_conflicts: Callable[[], list[str]] | None = None,
    probe_port: Callable[[str, int], platform.PortProbe] = platform.probe_tcp,
    bind_port: Callable[[str, int], platform.PortBind] | None = None,
    port_holders: Callable[[tuple[int, ...]], docker.PortHolders] | None = None,
    selinux: Callable[[], bool | None] | None = None,
    fs_type: Callable[[Path], str | None] | None = None,
    in_wsl: Callable[[], bool] | None = None,
) -> Facts:
    """Ask the machine everything `evaluate()` needs, refusing to invent an answer.

    Nothing here decides anything. Facts that cannot be established come back
    `None`, and the daemon is asked exactly once: with no Docker there is no VM
    size, no data root and no bind-mount probe, and asking anyway would produce
    the fabricated zeroes this module exists to keep out.

    `platform_id` is threaded into every question that has a per-OS answer,
    including the volume comparison. Reading the real platform inside one of
    them is how this suite once went red on every Python 3.12+ Linux box while
    CI stayed green.

    SELinux, the server folder's filesystem and "is this a WSL distro" are
    asked only on Linux, where they exist.

    `client_dir` arrived from the spine in 7.1 (A9) and is read here from 7.3
    on: entries whose family block carries a `ClientSpec` get the folder rules
    of `families/clientdir.py` plus a bind probe of their own. Entries without
    one — AzerothCore extracts nothing from a client — are not asked anything
    about a client, and `client_validate` is not called for them at all.
    """
    here = platform_id()
    ready = docker_ready()
    # Asked only when the daemon answered, like every other Docker fact here:
    # with no Docker the plugin question has no meaning and its probe would
    # just be a second wait for the same absence.
    compose = compose_ready() if ready else None
    # T658: the version only of a Compose that answered, and only for an entry whose import
    # and Start select a service with a dependency outside the selection.
    version = compose_version() if compose and entry.container_spec().import_service else None
    free = disk_free if disk_free is not None else free_bytes
    facts_vm = vm_resources() if ready else None
    root = data_root() if ready else None
    root_free = free(root) if root is not None else None
    # Docker 29's containerd image store writes a second disk, and `data-root`
    # does not move it. Asked only where there is a data root to compare with
    # (Linux, daemon answered): with no data root the row is already unchecked,
    # and a containerd reading alone would be a different answer, not today's.
    from yulon import engine as engine_seam

    ask_containerd = (
        containerd_root if containerd_root is not None else platform.docker_containerd_root
    )
    # Rootless engines (Podman, Docker Rootless) keep image layers in the user's
    # own store, never `/var/lib/containerd`; T884's check must not fire.
    ctr_root = (
        ask_containerd()
        if ready and here == "linux" and root is not None and not engine_seam.is_rootless_engine()
        else None
    )
    ctr_free = free(ctr_root) if ctr_root is not None else None
    dir_free = free(server_dir)
    probe = bind_mount_ok if bind_mount_ok is not None else _default_bind_probe
    conflicts = (
        port_conflicts
        if port_conflicts is not None
        else _default_conflicts(entry, server_dir, platform_id)
    )
    listening: list[int] = []
    for port in (entry.ports.auth, entry.ports.world):
        # Only a completed connection counts. `probe_tcp()` reports a refusal,
        # a timeout and a permission error alike as `unknown`, and treating any
        # of those as "in use" is precisely the hard refusal of a server that
        # would have started that `rust-prior-art.md` §4 warns about.
        if probe_port("127.0.0.1", port).status == "open":
            listening.append(port)
    targets, port_problems = bind_targets(entry, server_dir)
    holders = docker.PortHolders()
    if ready:
        ask_holders = (
            port_holders
            if port_holders is not None
            else _default_holders(entry, server_dir, platform_id)
        )
        holders = ask_holders(tuple(port for _host, port, _what in targets))
    blocks = _bind_blocks(targets, holders, bind_port, here == "windows") if ready else ()
    blocks += tuple(PortBlock(0, "port setting", "invalid", text) for text in port_problems)
    # SELinux is a Linux fact. Off Linux the questions are not asked, so the
    # check below can tell "not applicable" from "could not read it".
    #
    # BOTH Linux seams are resolved against `platform` here, at call time, the
    # way `_default_bind_probe()` -> `docker.bind_mount_ok()` has since
    # 2026-09-04. Both defaults used to be the module functions themselves, so
    # one patch of `platform.*` was not seen here at all. Asked of the
    # interpreter on m910q, `selinux` on 2026-09-04 and `fs_type` on 2026-09-05
    # (it was the one this pass found still bound):
    #
    #     signature(gather).parameters["selinux"].default
    #         is platform.selinux_enforcing        -> True   (2026-09-04)
    #     signature(gather).parameters["fs_type"].default
    #         is platform.filesystem_type          -> True   (2026-09-05)
    #
    # `fs_type` was the sharper of the two, because `ContainerGit` had already
    # been moved to a late lookup: one patch of `platform.filesystem_type` on
    # m910q, 2026-09-05, gave `ContainerGit()._ask_filesystem(Path("/tmp"))
    # -> 'btrfs'` while this line handed back the real host's 'ext2/ext3' and
    # the fake counted no call at all — one call chain answering one platform
    # question two ways, which is the defect bug-checklist §27 names.
    # `test_gather_asks_both_linux_seams_the_module_holds_at_call_time` failed
    # against that file (`asked == ['selinux']`, one entry short) and pins both
    # late lookups now.
    ask_selinux = selinux if selinux is not None else platform.selinux_enforcing
    ask_fs = fs_type if fs_type is not None else platform.filesystem_type
    enforcing = ask_selinux() if here == "linux" else None
    server_fs = ask_fs(server_dir) if here == "linux" else None
    # A third Linux-only question, asked and resolved the same way (T40). Off
    # Linux it is False rather than unasked: `detect()` already answered
    # "windows" or "macos", and a Windows box IS the host a WSL distro would be
    # inside — asking /proc/version there would answer about nothing.
    ask_wsl = in_wsl if in_wsl is not None else platform.in_wsl
    wsl = ask_wsl() if here == "linux" else False
    # T160, resolved late like the three above so one patch of `platform` is seen here.
    docker_gone = platform.steamos_docker_removed() if here == "linux" else False
    # The server folder is probed here rather than inside the `Facts(...)` call
    # below, so that the two bind probes run in the order they are reported.
    # Left inline it would be the client that goes first: the client block sits
    # above a `return` whose arguments are evaluated after it.
    #
    # An earlier draft of this comment also claimed the order mattered because
    # `_preflight_lines()` wraps its `DockerCommandError` handler around the
    # first Docker call. A review checked, and it does not: `bind_mount_ok()`
    # and `images_built()` both go through `_docker()`, which hands back a
    # `CompletedProcess` and never raises that error. The only call here that
    # can is `port_conflicts()`, and it runs last either way. The hoist is right
    # for the order it produces; it was never right for that reason.
    bind = probe(server_dir) if ready else None
    spec = client_spec_for(entry)
    client_checks: tuple[Check, ...] = ()
    client_bind: bool | None = None
    if spec is not None:
        # The folder rules need no daemon and run regardless; the bind probe is
        # a question to Docker and is asked only when Docker answered, like the
        # server folder's. It is also skipped once the rules have refused the
        # folder: `evaluate()` drops the row in that case, so the probe would
        # spend up to 30 s on a container to produce a fact nobody reads — and
        # asking the filesystem a second time here is how the two answers get
        # to disagree. No ancestor walk is needed for the client: it is
        # populated by definition, so `bind_mount_ok()` probes it directly.
        validate = (
            client_validate if client_validate is not None else _default_client_validate(free)
        )
        client_checks = validate(client_dir, spec)
        refused = any(check.verdict == "refuse" for check in client_checks)
        if not refused and client_dir is not None:
            # T594: the build is read after the folder rules (they say a missing exe) and
            # before anything is compiled or extracted. A wrong one refuses like any other.
            from yulon.catalog.families import clientdir

            wrong_build = clientdir.build_check(client_dir, entry.client, entry.client.exe_names)
            if wrong_build is not None:
                client_checks = (*client_checks, wrong_build)
                refused = wrong_build.verdict == "refuse"
        if not refused and client_dir is not None:
            # T836: a map carved out of an archive the client may keep under either name
            # (CoA's 936: `patch-WB1.MPQ` in the launcher's client, `.DISABLED` in older
            # copies). Under neither, the extraction cannot make it: refused here, before
            # anything is built or extracted, rather than by a tool hours later.
            from yulon.catalog.families import surgical

            archive_rows = surgical.archive_checks(entry, client_dir)
            client_checks = (*client_checks, *archive_rows)
            refused = any(row.verdict == "refuse" for row in archive_rows)
        if ready and client_dir is not None and not refused:
            client_bind = probe(client_dir)
    return Facts(
        platform_id=here,
        docker_ready=ready,
        in_wsl=wsl,
        steamos_docker_gone=docker_gone,
        compose_ready=compose,
        compose_version=version,
        compose_offer=compose_offer() if platform.compose_too_old(version) else False,
        vm=facts_vm,
        data_root=root,
        data_root_free=root_free,
        containerd_root=ctr_root,
        containerd_free=ctr_free,
        server_dir_free=dir_free,
        same_volume=_same_volume(root, server_dir, here),
        dir_problem=dir_problem(server_dir),
        bind_mount=bind,
        port_conflicts=_with_foreign_holders(conflicts() if ready else (), holders),
        ports_in_use=tuple(listening),
        port_blocks=blocks,
        selinux_enforcing=enforcing,
        server_fs_type=server_fs,
        client_checks=client_checks,
        client_bind=client_bind,
        runtime_engine=engine_seam.resolve(),
    )


def _default_bind_probe(server_dir: Path) -> bool | None:
    return docker.bind_mount_ok(server_dir, PROBE_IMAGE)


def client_spec_for(entry: CatalogEntry) -> ClientSpec | None:
    """The entry's client rules, if its family block has any.

    The one place that decides whether this install reads a client at all, so
    `gather()` and `evaluate()` cannot come to different conclusions about it.
    Public (T36) so a caller outside a fresh install — the Server tab's
    "Set/Change client folder…" — can validate a folder against the same
    rules without re-deriving them.

    The block is `composegen.built_here()`'s: a CMaNGOS game extracts from the
    client, and a TrinityCore one makes its temporary extraction client from it
    (T179 Task 3), so both read the player's folder and both carry the rules.
    """
    native = entry.install.native
    built = None if native is None else composegen.built_here(native)
    if built is not None:
        return built.client
    return client_spec_of(native)


def client_spec_of(native: NativeInstall | None) -> ClientSpec | None:
    """The client rules of an AzerothCore `client_extract` block, or None (T812 C4a).

    `client_spec_for()`'s answer for the family `built_here()` does not
    cover: an AzerothCore entry with `client_extract` extracts from the
    player's client under its own block's rules. A CMaNGOS or TrinityCore
    entry never reaches here with a block (its `built.client` answered
    above), and neither does an AzerothCore entry without `client_extract`.
    """
    block = native.azerothcore if native is not None else None
    if block is not None and block.client_extract is not None:
        return block.client_extract.client
    return None


def _default_client_validate(free: Callable[[Path], int | None]) -> ClientValidate:
    """`clientdir.validate` with this module's free-space reader bound in.

    Imported inside the function rather than at the top because `families/`
    imports this module for `Check`, and a module-level import back would be a
    cycle. The seam exists so `gather()`'s tests never touch a real client
    folder — and `free` is `gather()`'s own `disk_free` seam, not `shutil`, so
    the client's drive is measured through the same injection as every other
    number this function reports.
    """
    from yulon.catalog.families import clientdir

    return lambda client_dir, spec: clientdir.validate(client_dir, spec, free_bytes=free)


def _default_conflicts(
    entry: CatalogEntry, server_dir: Path, platform_id: Callable[[], str]
) -> Callable[[], list[str]]:
    """Publishers of this entry's ports that are NOT this install's own containers.

    The unfiltered scan is a global one and refuses the install it belongs to:
    preflight re-runs on every resume, so once `up` had started the three
    containers — which carry `restart: unless-stopped` — the next attempt was
    refused and told to remove the containers of the install it was trying to
    finish (review, 2026-08-23). The compose project is the same ownership
    proof the install guard uses, so the two cannot disagree about whose
    containers these are.
    """
    spec = entry.container_spec()
    project = composegen.project_name(entry.id, server_dir, platform_id=platform_id)
    return lambda: docker.foreign_port_conflicts(spec, project)


_LOOPBACK = "127.0.0.1"
LOOPBACK = _LOOPBACK
"""The address `bind_targets()` gives a loopback-only publish (the database, SOAP)."""
_ALL_INTERFACES = "0.0.0.0"
_PORT_OVERRIDES = {
    "auth port": "DOCKER_AUTH_EXTERNAL_PORT",
    "world port": "DOCKER_WORLD_EXTERNAL_PORT",
    "database port": "DOCKER_DB_EXTERNAL_PORT",
}


def _dotenv_literal(raw: str) -> str | None:
    """What compose reads from the right-hand side of a `.env` line; None when it cannot be known.

    A quoted value is what is inside the quotes (anything after them is a
    comment); an unquoted one ends at the first space-then-`#` (a tab does not
    count: compose-go cuts only at a space). A `$` anywhere means compose will
    interpolate it (`${DB_PORT:-13306}`), which only compose can resolve, so the
    answer is "unknown" and the caller probes and refuses nothing for that port
    (T574).
    """
    text = raw.strip()
    if text[:1] in ("'", '"'):
        end = text.find(text[0], 1)
        text = text[1:] if end == -1 else text[1:end]
    else:
        match = re.search(r"(?:^| )#", text)
        if match is not None:
            text = text[: match.start()]
    return None if "$" in text else text.strip()


def _port_setting(
    server_dir: Path, var: str, *, own_environment: bool
) -> tuple[str | None, str, bool]:
    """`(value, where it came from, known)` for a port variable, the way compose resolves it (T574).

    Compose gives the process environment precedence over `.env`, and an
    environment variable that is present but EMPTY still counts as set: it
    stops `.env` from filling the key, and `${VAR:-default}` then takes the
    default. So an empty value returns no override at all. Yu'lon's own
    environment is what its `docker compose` runs inherit, except for a server
    inside a WSL distro (`own_environment` False): `wsl.exe` does not forward
    it, so only that distro's `.env` counts. `known` is False for a `.env`
    value only compose can resolve.
    """
    if own_environment and var in os.environ:
        given = os.environ[var].strip()
        return (given or None), f"the environment variable {var}", True
    where = f"{var} in {server_dir / composegen.DOTENV_FILE}"
    raw = composegen.dotenv_value(server_dir, var)
    if raw is None:
        return None, where, True
    literal = _dotenv_literal(raw)
    return (literal or None), where, literal is not None


def _not_a_port(where: str, given: str) -> str:
    return (
        f"{where} is {given!r}, which is not a port number (1 to 65535), so the server cannot "
        "publish it. Correct it or remove it, then try again."
    )


def bind_targets(
    entry: CatalogEntry, server_dir: Path
) -> tuple[list[tuple[str, int, str]], list[str]]:
    """`([(address, port, what)], [problems])` for every host port compose will publish (T574).

    The set is `CatalogEntry.published_host_ports()`, the one T552's collision
    rule uses, so the database port counts when the entry omits it. The address
    is the one the base file gives each mapping: the game's own auth and world
    ports on every interface, the database and the SOAP/command channel on
    loopback. A setting that overrides a port moves the bind with it (the
    port-conflict remedy writes `DOCKER_DB_EXTERNAL_PORT` to `.env`; the
    process environment beats it, as in compose), and a released channel
    (`127.0.0.1:0`) publishes nothing. A setting that is not a port number is
    a problem to refuse with, not a number to bind; one that compose has to
    interpolate is left alone (`_dotenv_literal()`).
    """
    found: list[tuple[str, int, str]] = []
    problems: list[str] = []
    for number, what in entry.published_host_ports().items():
        host = _ALL_INTERFACES if what in ("auth port", "world port") else _LOOPBACK
        var = _PORT_OVERRIDES.get(what)
        channel = what in ("SOAP port", "command-channel port")
        if var is not None or channel:
            given, where, known = _port_setting(
                server_dir,
                var or composegen.CHANNEL_PORT_VAR,
                own_environment=platform.wsl_location(server_dir) is None,
            )
            if not known:
                logger.info(f"preflight: {where} is for compose to resolve; not probing {what}")
                continue
            if given is not None:
                port_text = given
                if channel:
                    address, _, port_text = given.rpartition(":")
                    host = address or host
                if port_text.isascii() and port_text.isdigit() and int(port_text) <= 65535:
                    number = int(port_text)
                else:
                    problems.append(_not_a_port(where, given))
                    continue
        if number > 0 and not any(port == number and at == host for at, port, _ in found):
            found.append((host, number, what))
    return found, problems


def _bind_blocks(
    targets: Sequence[tuple[str, int, str]],
    holders: docker.PortHolders,
    bind_port: Callable[[str, int], platform.PortBind] | None,
    windows: bool,
) -> tuple[PortBlock, ...]:
    """Bind each target no container holds; a definite refusal becomes a `PortBlock`.

    Ports a container publishes are skipped: ours would answer "in use" to our
    own resume, and a stranger's is reported as a conflict by name instead.
    `unknown` (any other error) is dropped, like a refused connect. `windows`
    is the platform seam `gather()` was given, not a fresh `platform.detect()`.
    """
    bind = (
        bind_port
        if bind_port is not None
        else lambda host, port: platform.bind_tcp(host, port, windows=windows)
    )
    skip = holders.ours | holders.foreign.keys()
    blocks: list[PortBlock] = []
    for host, port, what in targets:
        if port in skip:
            continue
        got = bind(host, port)
        if got.status in ("reserved", "in_use"):
            blocks.append(PortBlock(port, what, got.status))
            logger.info(f"preflight: binding {host}:{port} ({what}) answered {got.status}")
        else:
            logger.debug(f"preflight: binding {host}:{port} answered {got.status}")
    return tuple(blocks)


def _default_holders(
    entry: CatalogEntry, server_dir: Path, platform_id: Callable[[], str]
) -> Callable[[tuple[int, ...]], docker.PortHolders]:
    """`docker.port_holders` for this install's compose project (the ownership proof)."""
    project = composegen.project_name(entry.id, server_dir, platform_id=platform_id)
    return lambda ports: docker.port_holders(ports, project)


def _with_foreign_holders(conflicts: Sequence[str], holders: docker.PortHolders) -> tuple[str, ...]:
    """The auth/world conflicts, plus any stranger on the database or SOAP port."""
    names = list(conflicts)
    for held in holders.foreign.values():
        names += [name for name in held if name not in names]
    return tuple(names)


def free_bytes(path: Path) -> int | None:
    """Free space on the volume holding `path`, or None if it cannot be asked.

    Walks up to the first directory that exists, because the folder being
    installed into is routinely one the user has not created yet — asking about
    a path that is not there answers "unchecked" for a machine with 900 GB free.

    Public (T36) so a caller outside `gather()` — the Server tab's client-folder
    press — can hand `families/clientdir.py`'s `validate()` the same free-space
    reading rather than a second implementation of this walk.
    """
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return shutil.disk_usage(probe).free
    except OSError as exc:
        logger.info(f"could not measure the free space at {probe}: {exc}")
        return None


def world_data_gb(entry: CatalogEntry, platform_id: str) -> float:
    """What a Windows TrinityCore or AzerothCore world's map-data volume adds to Docker's disk;
    0 elsewhere.

    `composegen.world_data_dirs()` decides where the volume exists (T219), so the floor
    grows exactly where a render declares it.
    """
    block = composegen.world_data_block(entry)
    if block is None or not composegen.world_data_dirs(entry, lambda: platform_id):
        return 0.0
    return block.world_data_gb or 0.0


def _same_volume(data_root: Path | None, server_dir: Path, platform_id: str) -> bool | None:
    """Do the images and the checkout share one pool of free space? None = unknown.

    It matters because the floors then ADD rather than each being met on its
    own: both grow, at the same time, out of the same free space.

    `platform_id` is passed in rather than detected here so the Windows branch
    below is reachable from a test that injects a platform — the module's whole
    claim is that every threshold is testable without a daemon, a disk or a Mac.
    """
    if data_root is None:
        return None
    try:
        return _volume_of(data_root, platform_id) == _volume_of(server_dir, platform_id)
    except OSError as exc:
        logger.info(f"could not tell whether {data_root} and {server_dir} share a volume: {exc}")
        return None


def _volume_of(path: Path, platform_id: str) -> object:
    """A value equal for two paths on the same volume, on Windows and POSIX alike."""
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if platform_id == "windows":
        # `st_dev` is not a volume id on Windows before the file is opened;
        # the drive letter is what actually answers the question there.
        return str(probe.resolve().drive).lower()
    return probe.stat().st_dev


CANNOT_INSTALL_YET = "This machine cannot install the server yet:"
"""The first words of the refusal preflight raises when a row refuses (T702).

`CatalogView` titles a message that starts with this "Cannot install yet" rather than
"Install failed", since nothing was started; the engine's raise and the view's test both
use this constant, so they cannot drift apart.
"""


def cheap_data_root(platform_id: str) -> Path | None:
    """Where Docker keeps its images, told without asking Docker. None = unknown.

    The early check runs on the window's thread, before any folder is picked, so it must not
    wait on a daemon. Windows and macOS name theirs in Docker Desktop's settings file. On
    Linux nothing cheap is true: `/var/lib/docker` can be a leftover beside Docker Desktop,
    a rootless engine, or a data-root moved by `daemon.json`, so it is unknown there and the
    full preflight, which asks the daemon, keeps the one-drive sum.
    """
    if platform_id in ("windows", "macos"):
        return platform.docker_desktop_data_root()
    return None


def early_space_refusal(
    entry: CatalogEntry,
    server_dir: Path,
    *,
    platform_id: str,
    data_root: Path | None,
    free: Callable[[Path], int | None] = free_bytes,
) -> str | None:
    """One plain sentence when `server_dir`'s drive cannot hold this install, else None (T702).

    Asked as soon as the server folder is known, before the client folder is picked and
    before any daemon is. It refuses on exactly the floor `evaluate()` refuses on and on
    nothing softer, from the two numbers the answer needs: the free space where the server
    will go and, when the images share that drive, the added need. Anything it cannot
    measure is not a refusal; the full preflight still has the last word.
    """
    native = entry.install.native
    if native is None:
        return None
    available = free(server_dir)
    if available is None:
        return None
    shared = _same_volume(data_root, server_dir, platform_id) is True
    if shared:
        need = native.floors_gb(same_volume=True)[0] + world_data_gb(entry, platform_id)
    else:
        need = native.min_server_dir_gb
    have = available / GIB
    if have >= need:
        return None
    short, wanted = _short_of(have, need)
    drive = "that drive, which also holds Docker's disk" if shared else "that drive"
    return (
        f"{short} GB is free on {drive}, and {entry.name} needs {wanted} GB. "
        "Pick a folder on a drive with more room, or free some space there."
    )


def evaluate(
    entry: CatalogEntry, server_dir: Path, facts: Facts, spent: Spent = NOTHING_SPENT
) -> Report:
    """Turn machine facts plus this entry's floors into refusals, warnings and unknowns.

    Pure: every threshold in the table below is testable without a daemon, a
    disk or a Mac. The order is the order a user should read them in — the
    cheapest fix first, and the daemon check first of all because every number
    below it is fabricated without one.

    `spent` is what this install already did (T112). With the build spent, the
    free-space rows are judged against the server-folder pair alone: the
    data-root pair is documented as the build's (images and build cache), and
    no catalog number sizes the stages after it on their own, so the smaller,
    remaining half of the same unmeasured floor stands in for them. That is a
    stand-in, not a measurement, and it still refuses: nothing spent turns a
    shortfall into a warning.
    """
    native = entry.install.native
    if native is None:
        return Report(
            (
                Check(
                    "native install",
                    "refuse",
                    f"{entry.name} has no native install data in catalog.json",
                    "This is a bug in the app, not something to fix on this machine.",
                ),
            )
        )
    checks: list[Check] = [_docker_check(facts), _compose_check(facts)]
    checks.append(_ram_check(facts, native.min_ram_gb, native.warn_ram_gb))
    checks.append(_cpu_check(native, facts))
    refuse_root, warn_root = native.min_data_root_gb, native.warn_data_root_gb
    refuse_dir, warn_dir = native.min_server_dir_gb, native.warn_server_dir_gb
    if spent.build:
        # The build's share is spent, so it neither stands alone on Docker's
        # disk nor adds on one drive; what is left is judged against the
        # server-folder pair everywhere (see the docstring for why that pair).
        refuse_root, warn_root = refuse_dir, warn_dir
    elif facts.same_volume:
        # One pool, so each floor is not enough on its own — they add.
        refuse_root, warn_root = native.floors_gb(same_volume=True)
        refuse_dir, warn_dir = refuse_root, warn_root
    reused_bytes = 0 if spent.build else spent.build_cache_bytes
    reused = reused_bytes / GIB
    # T203 fix round 3: what the folder already holds counts toward the
    # server-folder share, never past it, and only where that share adds to
    # Docker's. On two drives the folder's row stays at its pair: that is also
    # what a finished build is asked there, and a resume is never asked less.
    held_bytes = 0
    if facts.same_volume and not spent.build:
        held_bytes = min(spent.server_dir_bytes, round(native.min_server_dir_gb * GIB))
    held = held_bytes / GIB
    if reused > 0 or held > 0:
        # T203: the cache the resumed build reuses is part of the build's
        # share already on the disk. Never below the server-folder pair, the
        # floor a finished build is asked for: a cached build is not done.
        refuse_root = max(native.min_server_dir_gb, refuse_root - reused - held)
        warn_root = max(native.warn_server_dir_gb, warn_root - reused - held)
        if facts.same_volume:
            refuse_dir, warn_dir = refuse_root, warn_root
    mirror = world_data_gb(entry, facts.platform_id)
    if mirror:
        # T219: on Windows a Centurion or CoA world server's map data is copied into a volume
        # on Docker's disk at its first start, after the build, so it is owed whatever the
        # build already spent; on one drive it comes out of the same pool.
        refuse_root += mirror
        warn_root += mirror
        if facts.same_volume:
            refuse_dir, warn_dir = refuse_root, warn_root
    if facts.same_volume and facts.platform_id != "macos":
        checks.append(
            _one_volume_space_check(facts, refuse_root, warn_root, spent, reused_bytes, held_bytes)
        )
    else:
        disk_free, disk_named, disk_containerd = _docker_disk_reading(facts)
        checks.append(
            _space_check(
                "Docker's disk",
                disk_free,
                refuse_root,
                warn_root,
                facts,
                spent,
                reused_bytes,
                held_bytes,
                named=disk_named,
                short_containerd=disk_containerd,
            )
        )
        checks.append(
            _space_check(
                "the server folder",
                facts.server_dir_free,
                refuse_dir,
                warn_dir,
                facts,
                spent,
                reused_bytes if facts.same_volume else 0,
                held_bytes,
            )
        )
    checks.append(_folder_check(facts, server_dir))
    checks.append(_bind_check(facts, server_dir))
    checks.append(_selinux_check(facts))
    checks.append(_port_check(facts))
    # The client's rows come last: they are about a second folder, and the ones
    # above are about the machine. `clientdir`'s verdicts are carried through
    # unchanged — its `unchecked` rows stay `unchecked`, the way every
    # measurement this module could not take does.
    checks.extend(facts.client_checks)
    if client_spec_for(entry) is not None and not any(
        check.verdict == "refuse" for check in facts.client_checks
    ):
        # Only when the folder itself survived: a mount test on something that
        # is not a client answers a question nobody asked, and its `unchecked`
        # line would read as a second problem beside the one that matters.
        checks.append(_client_bind_check(facts))
    return Report(tuple(checks))


Flavour = Literal["engine", "desktop", "wsl"]
"""Which Docker a remedy has to be written for. NOT the platform (T40).

Three cases, and `platform_id` names only two of them. `desktop` is Windows and
macOS, where Docker Desktop is the only supported engine. `engine` is a Linux
machine, where the daemon is a service. `wsl` is a WSL distro — and it is a
PLACE, not an engine.

**`wsl` is deliberately the ambiguous one, and naming it after the place rather
than the engine is the point.** A distro's `docker` may be Docker Desktop's
through WSL integration, or a Docker Engine installed inside the distro with
`apt install docker.io`. Nothing in `Facts` separates those two, so every `wsl`
arm below either names BOTH routes or says something true of both. A `wsl` arm
that names only Docker Desktop is the T40 defect pointed at a new audience: the
first draft of this fix did exactly that on three rows, and a distro running its
own engine has no Desktop to start, no integration tick and no disk image.

What is true of both: WSL's memory and CPU count come from Windows'
`%UserProfile%\\.wslconfig` whoever runs the daemon inside, because Windows
sizes the distro. Those arms name one action and are right.
"""


def _flavour(facts: Facts) -> Flavour:
    """The one place that decides which words a machine's remedies are written in.

    Named rather than re-derived at each remedy, because the rule T40 is about
    is a single rule applied in nine places, and nine copies of
    `platform_id != "linux"` are nine chances for one of them to drift back to
    naming a pane the user does not have.

    Windows and macOS are folded together on purpose: Docker Desktop is the only
    engine either of them is supported on (see `platform.ensure_docker`), and
    where their wording genuinely differs — the free-space rows' macOS cap — the
    caller branches on `platform_id` itself rather than asking here.

    `in_wsl` answers "which Linux is this", not "whose daemon is this": see
    `Flavour`, and `_WSL_IS_TWO_SHAPES` for why no arm resolves it.
    """
    if facts.platform_id != "linux":
        return "desktop"
    return "wsl" if facts.in_wsl else "engine"


_WSL_IS_TWO_SHAPES = """Why no `wsl` arm picks one of the two daemons (T40, review round 1).

`docker info` would tell them apart — it prints `OperatingSystem: Docker
Desktop` for the integration and the distro's own name for an engine installed
inside it — but there is no seam in this codebase that surfaces that string
today. `platform.vm_resources()` is the only caller that parses that JSON and it
keeps `MemTotal` and `NCPU` only.

Building one was weighed and refused for this ticket. It cannot help the row
that needs it most: the dead-daemon row refuses precisely because `docker info`
did not answer, so that arm must name both routes whatever else exists. Adding
a mechanism that fixes two of the three rows would leave the file carrying two
ways of answering one question — which is the shape T40 exists to remove — and
the discriminator itself would be an unverified claim about output this project
has never captured from a Docker Desktop box.

So all three hedge, Desktop first because it is the commoner of the two, and the
fact stays unestablished rather than guessed at. If a live capture of `docker
info` on Desktop ever lands, this is the note to come back to."""


def _docker_check(facts: Facts) -> Check:
    if facts.docker_ready:
        return Check("Docker", "pass", "the daemon answered")
    return Check(
        "Docker",
        "refuse",
        "Docker did not answer, and it could not be started automatically",
        _daemon_remedy(facts),
    )


def _daemon_remedy(facts: Facts) -> str:
    """How to start the daemon this machine actually has (T40).

    "Open Docker Desktop, wait for the whale icon" was printed on every
    platform, and on a Linux machine there is no Docker Desktop to open and no
    whale to watch: the daemon is a service, and the commonest reason it
    "did not answer" there is not that it is stopped at all but that the user is
    not in the `docker` group — the socket is there and refuses them. Both are
    on the line because this check cannot tell them apart: it knows only that
    nothing answered.

    **This is the row that can never resolve the WSL ambiguity**, and it is the
    reason `_WSL_IS_TWO_SHAPES` applies to the whole file rather than to two
    rows. Whatever probe might separate Docker Desktop from an engine installed
    inside the distro, it would have to ask the daemon — and this row exists
    because Docker did not answer. So the `wsl` arm names both, Desktop
    first, and `service` rather than `systemctl` in the second: a WSL distro
    usually boots without systemd, where `systemctl` answers "System has not
    been booted with systemd as init system" and reads as a broken machine
    rather than as the wrong command.

    The Linux arm hedges its own first clause for the same class of reason. Not
    every Linux Docker is a system service: rootless Docker runs under
    `systemctl --user`, and Fedora's `podman-docker` provides the `docker`
    command with no daemon and no `docker` group at all. "If Docker runs as a
    service here" costs five words and stops the sentence asserting a shape of
    install the user may not have.
    """
    flavour = _flavour(facts)
    if facts.runtime_engine == "orbstack":
        return "Open OrbStack, wait until Docker is running, then try again."
    if facts.runtime_engine == "docker-rootless":
        return (
            "Docker Rootless is not answering yet. Start it in Yu'lon's Settings "
            "(or restart your session), then try again."
        )
    if flavour == "desktop":
        return "Open Docker Desktop, wait for the whale icon to stop animating, then try again."
    if flavour == "wsl":
        return (
            "A WSL distro's Docker comes from one of two places and this check cannot tell "
            "which, because Docker did not answer. If Docker Desktop provides it: start "
            "Docker Desktop on Windows, wait for the whale icon to stop animating, and check "
            "that this distro is ticked under Settings → Resources → WSL integration. Or, if "
            "this distro runs its own Docker Engine, start it with this (most WSL distros run "
            "no service manager of the usual kind):\n"
            "sudo service docker start\n"
            "Then try again."
        )
    engine = (
        "Start the Docker service, if Docker runs as a service here, and try again:\n"
        "sudo systemctl start docker\n"
        "If it is already running, your user may not be allowed to talk to it. Run this, then "
        "log out and back in:\n"
        "sudo usermod -aG docker $USER"
    )
    if facts.steamos_docker_gone:
        # T160. After a SteamOS update there is no service to start: the update
        # took the package, and the tab of any server already installed here
        # shows the button that puts it back.
        return (
            "This Steam Deck has no docker command: a SteamOS update removes Docker. Press "
            f'"{platform.STEAMOS_DOCKER_REPAIR_LABEL}" on a server\'s tab to put it back.'
        )
    return engine


def _compose_check(facts: Facts) -> Check:
    """`docker compose` is how every build and every start is run (T56).

    Its own row rather than a clause inside `_docker_check()`, because the two
    fail independently and the remedies share nothing: a dead daemon is started,
    a missing plugin is installed. A Steam Deck user installed the engine by
    hand, passed the Docker row, and was failed on step 4 of 9 by
    `unknown shorthand flag: 'f' in -f` -- which names neither Compose nor the
    fix, because at that point `docker` is printing its own top-level usage.

    `unchecked` rather than `refuse` when the daemon never answered: the Docker
    row above has already refused, and a second refusal about a plugin nobody
    could ask about adds noise to a screen that is already telling the user the
    one thing that matters.
    """
    if facts.compose_ready is None:
        return Check(
            COMPOSE_CHECK,
            "unchecked",
            "not asked, because Docker did not answer",
        )
    if facts.compose_ready and platform.compose_too_old(facts.compose_version):
        # T658: a Compose that answers, but stops the import and every Start with "no such
        # service". Refused here, before the clone and the compile, not at the import.
        version = facts.compose_version or platform.COMPOSE_OLDEST_WORKING
        return Check(
            COMPOSE_CHECK,
            "refuse",
            f"Docker Compose {'.'.join(str(part) for part in version)} is too old",
            platform.compose_too_old_sentence(
                version,
                linux=facts.platform_id == "linux",
                offer=facts.compose_offer,
                asked_at_install=True,
            ),
        )
    if facts.compose_ready:
        return Check(COMPOSE_CHECK, "pass", "Docker Compose answered")
    return Check(
        COMPOSE_CHECK,
        "refuse",
        "Docker is running, but the Docker Compose plugin is missing",
        _compose_remedy(facts),
    )


def _compose_remedy(facts: Facts) -> str:
    """What to install, in the words of THIS machine's package manager.

    Named per engine because "install the compose plugin" is not an instruction
    anyone can follow, and because pointing a Steam Deck at Docker Desktop is
    the mistake T40 is about.

    A WSL distro gets BOTH sentences, and getting that wrong in each direction
    is the whole history of this row. `platform_id` is "linux" inside WSL, so a
    distro fed by Docker Desktop through WSL integration was told to `apt
    install docker-compose-v2` — a plugin for a distro CLI that is not the one
    running, leaving `docker compose` exactly as missing. The first T40 draft
    corrected that by giving WSL the Desktop sentence alone, which is the same
    error facing the other way: `apt install docker.io` inside a distro is a
    supported install with no Docker Desktop anywhere near it, and "update
    Docker Desktop" is nothing that user can do. Neither route is the one to
    drop; see `_WSL_IS_TWO_SHAPES` for why the fact is not established instead.
    """
    flavour = _flavour(facts)
    if flavour == "engine":
        return f"Install Docker Compose v2 and try again. {_COMPOSE_IN_THE_DISTRO} {_COMPOSE_SPACE}"
    if flavour == "wsl":
        return (
            f"{_COMPOSE_FROM_DESKTOP} If instead this distro runs its own Docker Engine "
            f"(the docker.io package installed inside it, no WSL integration), install the "
            f"plugin in the "
            f"distro. {_COMPOSE_IN_THE_DISTRO} {_COMPOSE_SPACE}"
        )
    return (
        f"{_COMPOSE_FROM_DESKTOP} Then check it with this, and try again:\ndocker compose version"
    )


_COMPOSE_FROM_DESKTOP = "Docker Desktop ships Compose, so update it to a current version."
"""The Desktop half of the Compose remedy, spelled once for its two callers."""

_COMPOSE_IN_THE_DISTRO = (
    "On Arch or SteamOS:\n"
    "sudo pacman -S docker-compose\n"
    "On Debian or Ubuntu, the package Yu'lon's own installer uses there:\n"
    "sudo apt install docker-compose-v2\n"
    "If your Docker came from Docker's own apt repository instead, that package is called "
    "docker-compose-plugin."
)
"""The package half, which is right on a Linux machine AND inside a WSL distro
whose Docker is its own. Its Debian package must stay the one
`platform._ensure_docker_linux()` installs, or the refusal and the provisioning
name different packages -- see the test that reads it out of `platform.py`."""

_COMPOSE_SPACE = (
    "Check it with this, and note the space: docker-compose with a hyphen is the old v1, which "
    "Yu'lon does not run.\n"
    "docker compose version"
)
"""The v1/v2 warning, which belongs to every route that ends in a check."""


def _ram_check(facts: Facts, refuse_gb: float, warn_gb: float) -> Check:
    """RAM the container ENGINE reports — the VM's, not the host's.

    A hard refusal below the floor, and that was the open question this design
    closed: yes. Below it the OOM killer SIGKILLs a compiler and the symptom is
    "dies at the same low percentage every retry" with a bare `Killed`, which
    is three hours to learn. A false refusal costs one settings change.
    """
    if facts.vm is None:
        return Check(
            "memory",
            "unchecked",
            "Docker would not say how much memory its VM has — that is not a pass",
            _memory_headroom_remedy(facts, warn_gb),
        )
    gigabytes = facts.vm.memory_bytes / GIB
    if gigabytes < refuse_gb:
        return Check(
            "memory",
            "refuse",
            f"Docker has {gigabytes:.1f} GB of memory, and the build needs {refuse_gb:.0f} GB",
            _memory_floor_remedy(facts),
        )
    if gigabytes < warn_gb:
        return Check(
            "memory",
            "warn",
            f"Docker has {gigabytes:.1f} GB of memory, which is enough but not comfortable",
            f"{warn_gb:.0f} GB makes the build markedly less likely to be killed.",
        )
    return Check("memory", "pass", f"Docker has {gigabytes:.1f} GB of memory")


WSLCONFIG = "%UserProfile%\\.wslconfig"
"""Where a WSL2 Docker Desktop's memory really comes from.

Spelled once because both memory remedies name it, and because the Resources →
Advanced memory slider a user would otherwise be sent to is greyed out on the
WSL2 backend: it is Windows that sizes the distro, and Docker Desktop that
lives inside it.
"""


def _memory_floor_remedy(facts: Facts) -> str:
    """What to do about a build that will be OOM-killed, on the engine the user has (T40).

    "Raise the memory limit in Docker Desktop's Resources settings" was printed
    on every platform. On a Linux machine there is no limit and no pane: the
    containers get the machine's own memory, so the lever is the machine —
    closing what is running, or giving it swap the compiler can fall back on.
    Telling that user to raise a limit sends them looking for a setting that
    does not exist while the build is still failing.

    The consequence sentence is kept on all three, because it is what makes the
    refusal read as a floor rather than a preference.
    """
    killed = "Below this the compiler is killed part-way through, every time."
    flavour = _flavour(facts)
    if facts.runtime_engine == "orbstack":
        return f"Raise the memory limit in OrbStack's Settings → System and try again. {killed}"
    if flavour == "desktop":
        return (
            f"Raise the memory limit in Docker Desktop's Resources settings and try again. {killed}"
        )
    if flavour == "wsl":
        return (
            "Docker Desktop's WSL2 backend takes its memory from Windows, not from its own "
            f"Resources pane. Set the memory= line in {WSLCONFIG}, run this, start Docker "
            f"Desktop again, then try again:\nwsl --shutdown\n{killed}"
        )
    return (
        "Docker Engine has no memory limit to raise — a container gets this machine's own "
        "memory — so the lever is the machine: close what else is running, or give it swap the "
        f"compiler can fall back on, then try again. {killed}"
    )


def _memory_headroom_remedy(facts: Facts, warn_gb: float) -> str:
    """The same rule for the row that could not measure anything (T40).

    `unchecked` is not a pass, so it still carries advice — and "give Docker at
    least N GB in its settings" named the same absent pane the refusal above
    did. On a Linux machine the number is a fact about the box, not a field to
    fill in.
    """
    flavour = _flavour(facts)
    if flavour == "desktop":
        return f"Give Docker at least {warn_gb:.0f} GB in its settings before a long build."
    if flavour == "wsl":
        return (
            f"Give the distro at least {warn_gb:.0f} GB with the memory= line in {WSLCONFIG} "
            "before a long build."
        )
    return (
        f"Make sure this machine has at least {warn_gb:.0f} GB of memory, or swap to fall back "
        "on, before a long build."
    )


COMPOSE_CHECK = "Docker Compose"
"""What the Compose row is called (T56).

Named rather than spelled at each of its four uses, so the row and the tests
that assert on it cannot come to disagree about what it is called.
"""


JOBS_CHECK = "compiler jobs vs memory"
"""What the parallelism row is called.

It was "CPU vs memory" until 2026-09-02, and the rename is the finding rather
than a tidy-up: on every CMaNGOS entry the CPU count is not one of the two
things being compared. See `_build_jobs()`.
"""


def _build_jobs(native: NativeInstall, cpus: int) -> tuple[int, bool]:
    """How many compilers this entry's build runs, and whether the CPU count decides it.

    Two families, two answers, and reading only the first is what made this
    check speak about a build that was not running. AzerothCore's upstream
    Dockerfile hardcodes `-j $(nproc+1)` INSIDE the RUN, so there the job count
    does follow the CPU count and no build argument can change it. Every
    CMaNGOS entry builds from a `Dockerfile.tmpl` this repo ships, whose `-j` is
    the `{{MAKE_JOBS}}` token `composegen` fills from
    `cmangos.dockerfile.make_jobs` — data, and the same number on a 4-core box
    and a 64-core one.

    `composegen.built_here()` is the key rather than `family` or
    `dockerfile_dir`, because it is the choice `composegen` itself makes to fill
    that token: the two cannot come to different conclusions about which build
    this is. A TrinityCore entry (T179) builds from this repo's template too,
    and `composegen.entry_tokens()` fills its `{{MAKE_JOBS}}` from
    `trinitycore.dockerfile.make_jobs` the same way.
    """
    built = composegen.built_here(native)
    if built is not None:
        return built.dockerfile.make_jobs, False
    return cpus + 1, True


def _cpu_check(native: NativeInstall, facts: Facts) -> Check:
    """Warn when the build's parallel compilers outrun the memory. Never a refusal.

    Three things were wrong with the sentence this used to print, and the
    verdict was not one of them.

    It stays a WARN because it was measured non-predictive rather than wrong:
    the Ubuntu gate (2026-08-31, defect D4) ran 16 parallel compilers against
    19.5 GB — a box this check warns about — and the AzerothCore build finished
    with nothing OOM-killed. The 2 GB-per-job figure is AzerothCore's own,
    carried in `catalog.py`, and one roomy box completing does not refute it for
    a 6 GB one, so the warning stayed and the certainty in its wording went.

    That same gate recorded the second fault: it advised "set Docker Desktop to
    8 CPUs" on a box running Docker Engine, which has no such pane and no CPU
    setting at all. The remedy is now written for the engine the user has, the
    way `_bind_remedy()` already was.

    The third is why this function now takes an entry. It read only `facts`, so
    it printed the identical CPU-derived sentence for every game; on the box
    that warned on 2026-09-02 (15 CPUs, 19.5 GB) the Vanilla entry it also
    installed compiles with `make -j2` fixed in `catalog.json`, so the "16
    parallel compilers" it named were nobody's build.
    """
    if facts.vm is None:
        return Check(JOBS_CHECK, "unchecked", "Docker would not say what its VM has")
    affordable = int(facts.vm.memory_bytes / GIB // 2)
    gigabytes = facts.vm.memory_bytes / GIB
    jobs, from_cpus = _build_jobs(native, facts.vm.cpus)
    if jobs > affordable and affordable >= 1:
        return Check(
            JOBS_CHECK,
            "warn",
            f"this build compiles with {jobs} parallel jobs at about 2 GB each, and "
            f"{gigabytes:.1f} GB affords about {affordable}",
            _jobs_remedy(facts, affordable, from_cpus=from_cpus),
        )
    return Check(
        JOBS_CHECK, "pass", f"{jobs} parallel jobs against about {affordable} the memory affords"
    )


def _jobs_remedy(facts: Facts, affordable: int, *, from_cpus: bool) -> str:
    """What to actually do about it, on the engine and the build the user has.

    Only one of the four cases can offer the CPU number: a build whose `-j`
    follows the CPU count, on an engine with a pane that sets it. A CMaNGOS
    build's job count is data and lowering the CPU count would not change it,
    and Docker Engine has no CPU setting to lower — it hands the container every
    host CPU. Naming a number to set in either case is the D4 shape: advice that
    cannot be carried out reads as the app being confused about the machine it
    is standing on.

    The measured counter-example is deliberately in the sentence. A user who
    reads "this may be killed" and is then told there is nothing to set needs to
    know it is a caution and not a forecast, or the only remaining move looks
    like abandoning the install.
    """
    outran = "A build this far ahead of its memory has finished before, so this is a caution."
    flavour = _flavour(facts)
    if not from_cpus:
        # "Give Docker more memory" is itself a pane on two of the three (T40):
        # on a Linux machine the memory is the box's and there is nothing to
        # give. Only the lever changes; the diagnosis above it is the same.
        lever = {
            "desktop": "give Docker more memory in its Resources settings",
            "wsl": f"give the distro more memory with the memory= line in {WSLCONFIG}",
            "engine": "free memory on this machine, or give it swap to fall back on",
        }[flavour]
        return (
            f"This game's Dockerfile fixes the job count, so the CPU count is not the lever: "
            f"{lever} before a long build. {outran}"
        )
    if flavour == "engine":
        return (
            "Docker Engine has no CPU setting to lower — the build sees every CPU on this "
            "machine — so more memory, or swap it can fall back on, is the lever here. "
            f"{outran}"
        )
    if flavour == "wsl":
        # The Resources pane's CPU slider is greyed out on the WSL2 backend for
        # the same reason its memory slider is: Windows sizes the distro.
        return (
            f"Either raise the memory, or give the distro {max(affordable - 1, 1)} CPUs with "
            f"the processors= line in {WSLCONFIG} and run this (this build takes its job "
            f"count from the CPU count and it cannot be set any other way):\n"
            f"wsl --shutdown\n{outran}"
        )
    return (
        f"Either raise the memory, or set Docker Desktop to {max(affordable - 1, 1)} CPUs — this "
        f"build takes its job count from the CPU count and it cannot be set any other way. "
        f"{outran}"
    )


ONE_VOLUME_SPACE = "Docker's disk and the server folder"
"""The `what` of the single row a one-drive machine gets, instead of two identical ones.

Spelled so the row is still named "free space on Docker's disk …": that phrase
is what a caller looking for the data-root row matches on.
"""


def _containerd_disk_phrase(root: Path) -> str:
    """The short disk, in words: a path and what fills it, never a command to run."""
    return f"the disk at {root} (Docker's containerd image store lives there)"


def _docker_disk_reading(facts: Facts) -> tuple[int | None, str | None, bool]:
    """The free space that can stop the build, the disk to name, and whose it is.

    Docker 29 with the containerd image store writes TWO disks: `data-root`
    holds the classic image store, while containerd's layers and build cache
    stay in `/var/lib/containerd` on the root disk. Measuring only the data
    root reported 135 GB free on yulon-ubuntu2 (2026-10-28) while the root disk
    had 0 B and the first build died with "no space left on device".

    The smaller reading wins, because that is the one that can refuse. The
    path is named ONLY when a containerd reading was actually taken: with no
    containerd store (or an unreadable root) the row keeps today's sentence,
    byte for byte. A tie stays with the data root, so a machine where both
    answers were taken at the same moment does not rename its row.
    """
    containerd_known = facts.containerd_root is not None and facts.containerd_free is not None
    readings: list[tuple[int, str | None, bool]] = []
    if facts.data_root_free is not None:
        named = (
            f"the disk at {facts.data_root}"
            if containerd_known and facts.data_root is not None
            else None
        )
        readings.append((facts.data_root_free, named, False))
    if facts.containerd_root is not None and facts.containerd_free is not None:
        readings.append(
            (facts.containerd_free, _containerd_disk_phrase(facts.containerd_root), True)
        )
    if not readings:
        return None, None, False
    free, named, is_containerd = min(readings, key=lambda reading: (reading[0], reading[2]))
    return free, named, is_containerd


def _one_volume_space_check(
    facts: Facts,
    refuse_gb: float,
    warn_gb: float,
    spent: Spent = NOTHING_SPENT,
    reused_bytes: int = 0,
    held_bytes: int = 0,
) -> Check:
    """The one-drive case: one pool, one measurement, one row.

    Two rows here were two spellings of a single fact. Both readings come off
    the same filesystem, both floors have already been replaced by the added
    pair (`NativeInstall.floors_gb`), so the pair printed the same free space
    against the same figure, word for word — and a log that says a thing twice
    reads as two things to go and fix. Measured on both gate boxes on
    2026-09-02: yulon-ubuntu carries `/var/lib/docker` and `/home` on one
    `/dev/sda2`, m910q on one `/dev/nvme0n1p3`, so this is the ordinary shape of
    a Linux test box rather than an edge case.

    The SMALLER of the two readings, not the first one. On one volume they
    should be equal; they are two `statvfs` calls at two moments, and if they
    disagree the smaller is the one that can refuse. `None` from one of them is
    a reading that was not taken, not a zero — only both missing makes the row
    unchecked.

    The containerd image store is a third reading when the daemon named one:
    it can sit on a disk of its own even when the data root and the folder
    share a volume, and a build that fills it stops just as dead. The same
    rule applies — the smallest reading is the one reported.

    macOS never gets here (`evaluate()` sends it down the two-row path) because
    there the two rows are not duplicates: "Docker's disk" is the host volume
    holding a sparse VM image behind its own cap, so an ample reading there is
    `unchecked` while the same number for the server folder is a genuine pass.
    Collapsing them would quietly promote the first to the second.
    """
    containerd_known = facts.containerd_root is not None and facts.containerd_free is not None
    # On one volume the folder's reading is the same drive as the data root's,
    # so the data root's path names whichever of the two is the smaller one.
    shared_named = (
        f"the disk at {facts.data_root}"
        if containerd_known and facts.data_root is not None
        else None
    )
    readings: list[tuple[int, str | None, bool]] = []
    for free in (facts.data_root_free, facts.server_dir_free):
        if free is not None:
            readings.append((free, shared_named, False))
    if facts.containerd_root is not None and facts.containerd_free is not None:
        readings.append(
            (facts.containerd_free, _containerd_disk_phrase(facts.containerd_root), True)
        )
    if readings:
        free_, named, short_containerd = min(readings, key=lambda reading: (reading[0], reading[2]))
    else:
        free_, named, short_containerd = None, None, False
    return _space_check(
        ONE_VOLUME_SPACE,
        free_,
        refuse_gb,
        warn_gb,
        facts,
        spent,
        reused_bytes,
        held_bytes,
        named=named,
        short_containerd=short_containerd,
    )


def _space_check(
    what: str,
    free: int | None,
    refuse_gb: float,
    warn_gb: float,
    facts: Facts,
    spent: Spent = NOTHING_SPENT,
    reused_bytes: int = 0,
    held_bytes: int = 0,
    named: str | None = None,
    short_containerd: bool = False,
) -> Check:
    """One free-space row. `reused_bytes` and `held_bytes` are what lowered its floor (T203).

    The build cache the resumed build reuses, and what the server folder
    already holds of the folder's share.

    `named` is the disk to name in the sentence when two were measured and one
    is short; `short_containerd` says the named one is Docker's containerd
    image store, which moves by a different setting than the data root. Both
    default to the old single-disk sentence, so a machine without a containerd
    store reads exactly as it did.
    """
    # On macOS, "Docker's disk" is the HOST volume holding the sparse VM image,
    # and host free space is an upper bound on what the VM can still grow into —
    # the VM can fill at its own cap while the host has room to spare. So a low
    # reading is a safe refusal (the VM certainly has no more than the host
    # does), but an ample reading proves nothing about the cap and must never
    # become a pass. See `_space_check_macos_bounded()`.
    if what == "Docker's disk" and facts.platform_id == "macos":
        return _space_check_macos_bounded(
            free, refuse_gb, warn_gb, facts, spent, reused_bytes, held_bytes
        )
    if free is None:
        return Check(
            f"free space on {what}",
            "unchecked",
            f"the free space on {what} could not be measured — that is not a pass",
            f"Make sure there is at least {warn_gb:.0f} GB free before starting a long build.",
        )
    gigabytes = free / GIB
    where = f" on {named}" if named else ""
    if spent.build:
        note = BUILD_SPENT_NOTE
    elif facts.same_volume:
        note = " (the server folder and Docker's disk share one drive, so both needs add up)"
    else:
        note = ""
    if reused_bytes > 0:
        note += build_cache_note(reused_bytes)
    if held_bytes > 0:
        note += folder_held_note(held_bytes)
    if gigabytes < refuse_gb:
        have, need = _short_of(gigabytes, refuse_gb)
        return Check(
            f"free space on {what}",
            "refuse",
            f"{have} GB free{where}, and the install needs {need} GB{note}",
            _space_remedy(what, facts, short_containerd),
        )
    if gigabytes < warn_gb:
        have, want = _short_of(gigabytes, warn_gb)
        return Check(
            f"free space on {what}",
            "warn",
            f"{have} GB free{where}; {want} GB is the comfortable figure{note}",
        )
    return Check(f"free space on {what}", "pass", f"{gigabytes:.0f} GB free{where}")


FOLDER_SPACE_REMEDY = "Free some space, or install to a drive that has room, then try again."
"""What to do about a server folder with no room. Moving the install fixes it.

Kept apart from `_docker_disk_remedy()` because the two rows that used to share
this sentence are fixed by opposite actions, and saying this one under the
Docker row is what sent a user in a circle (2026-09-12, see
`test_a_full_docker_disk_is_not_answered_with_move_the_install`).
"""


def _docker_disk_remedy(facts: Facts) -> str:
    """What to do about a full Docker disk: move DOCKER, not the install.

    The images, layers and build cache live wherever the daemon keeps them, and
    the folder the user picks for the server has no bearing on that at all --- a
    user with 1336 GB free on `E:` was refused over 16 GB free on `C:` and told
    to install to a drive with room, which is what he had already done.

    Where the bytes actually move is per-engine, so the sentence names the real
    setting rather than "free some space somewhere": Docker Desktop's "Disk
    image location" on Windows and macOS, `data-root` on a Linux daemon.

    T37 named BOTH routes on `platform_id == "linux"` because `detect()` answers
    "linux" inside WSL too and it could not tell the two daemons apart. T40's
    first draft read that as a hedge to be resolved and gave WSL the Disk image
    location alone — but `in_wsl` separates a bare Linux box from a WSL distro,
    NOT Docker Desktop's integration from a `docker.io` installed inside the
    distro, and that second shape reads `/etc/docker/daemon.json` like any other
    Linux daemon. So T37's hedge was right and is restored, Desktop first as the
    commoner case; what T40 legitimately gains here is that a bare Linux box no
    longer sees the Docker Desktop menu path at all. See `_WSL_IS_TWO_SHAPES`.
    """
    flavour = _flavour(facts)
    if flavour == "engine":
        return (
            "This is Docker's own disk, not the install folder — moving the install will not "
            "help. Free space on the drive Docker stores on; that drive is set by "
            '"data-root" in /etc/docker/daemon.json. Then try again.'
        )
    if flavour == "wsl":
        return (
            "This is Docker's own disk, not the install folder — moving the install will not "
            "help. Free space on the drive Docker stores on. If Docker Desktop provides "
            "Docker here (WSL integration) that drive is set in Docker Desktop → Settings → "
            "Resources → Advanced → Disk image location; if this distro runs its own Docker "
            'Engine it is "data-root" in /etc/docker/daemon.json. Then try again.'
        )
    return (
        "This is Docker's own disk, not the install folder — moving the install will not "
        "help. Free space on that drive, or move Docker's disk itself in Docker Desktop → "
        "Settings → Resources → Advanced → Disk image location, then try again."
    )


def _containerd_disk_remedy(facts: Facts) -> str:
    """What to do when containerd's store is the short disk, not the data root.

    `data-root` does not move it (Docker 29 keeps `data-root`'s classic store
    and the containerd store apart), so the data-root sentence would send a
    user round the same circle the 2026-09-12 remedy did. Containerd's own
    config names its root, and no command is needed to free space on it.
    """
    where = f" in {facts.containerd_root}" if facts.containerd_root is not None else ""
    return (
        "This is Docker's own disk, not the install folder — moving the install will not "
        f"help. Docker's containerd image store keeps its layers{where} on a disk that "
        '"data-root" does not move; free space there, or move containerd\'s root to '
        "another drive in its own config, then try again."
    )


def _space_remedy(what: str, facts: Facts, short_containerd: bool = False) -> str:
    """The remedy for one free-space row. Which drive is short decides which advice is true."""
    if short_containerd:
        if what == ONE_VOLUME_SPACE:
            return (
                "Free space on it, install to a drive that has room, or move Docker's "
                "containerd images off it, then try again."
            )
        return _containerd_disk_remedy(facts)
    if what == "the server folder":
        return FOLDER_SPACE_REMEDY
    if what == "Docker's disk":
        return _docker_disk_remedy(facts)
    if what == ONE_VOLUME_SPACE:
        # One drive holds both, so either action frees the same pool and the
        # user should be told they have the choice.
        # The same-drive point is made once, by the line this answers (T702): its note says
        # the folder and Docker's disk share one drive, so "it" here is that drive.
        return (
            "Free space on it, install to a drive that has room, or move Docker's disk off it, "
            "then try again."
        )
    # A row this function has not been taught. Matched explicitly above rather
    # than falling through, because the one-volume sentence asserts that two
    # paths share a drive — a claim about the machine, and a false one under any
    # row that is not `ONE_VOLUME_SPACE` (review, 2026-09-12). A remedy that
    # says less is the only safe default; `Check.line()` already rstrips it.
    logger.info(f"no remedy is written for the free-space row {what!r}")
    return "Free some space on the drive this is measuring, then try again."


def _space_check_macos_bounded(
    free: int | None,
    refuse_gb: float,
    warn_gb: float,
    facts: Facts,
    spent: Spent = NOTHING_SPENT,
    reused_bytes: int = 0,
    held_bytes: int = 0,
) -> Check:
    """The macOS-host case of `_space_check`: refuse-when-low, but never a pass.

    What is measured here is free space on the volume holding Docker Desktop's
    sparse `Docker.raw`, not the room *inside* the Linux VM. The VM's own disk
    is capped near 64 GB by default and can fill up while the host has hundreds
    of gigabytes free, so an ample host reading is evidence of nothing. The
    tri-state discipline that governs this whole module forbids rounding that
    to a pass, and the alternative — inventing "the VM is full" from a host
    number — is the fabricated refusal it was written to prevent.

    So below the refuse floor is a real refusal, below the warn floor a real
    warning, and anything more comfortable is `unchecked`: the build may fit,
    and it may hit the VM's cap, and only a Mac gate measuring the actual
    virtual-disk state can say which.
    """
    if free is None:
        return Check(
            "free space on Docker's disk",
            "unchecked",
            "on macOS the free space of the volume holding Docker's disk image could not be "
            "measured — that is not a pass",
            f"Make sure the drive has at least {warn_gb:.0f} GB free, and that Docker's "
            "virtual disk is not near its size cap, before a long build.",
        )
    gigabytes = free / GIB
    note = BUILD_SPENT_NOTE if spent.build else ""
    if reused_bytes > 0:
        note += build_cache_note(reused_bytes)
    if held_bytes > 0:
        note += folder_held_note(held_bytes)
    if gigabytes < refuse_gb:
        have, need = _short_of(gigabytes, refuse_gb)
        return Check(
            "free space on Docker's disk",
            "refuse",
            f"{have} GB free on the drive, and the install needs {need} GB{note}",
            _docker_disk_remedy(facts),
        )
    if gigabytes < warn_gb:
        have, want = _short_of(gigabytes, warn_gb)
        return Check(
            "free space on Docker's disk",
            "warn",
            f"{have} GB free on the drive; {want} GB is the comfortable figure",
        )
    return Check(
        "free space on Docker's disk",
        "unchecked",
        f"{gigabytes:.0f} GB free on the host drive, but Docker's virtual disk has its own size "
        "cap (about 64 GB by default) and can fill first, so this is not a pass",
        "If the build runs out of space, raise Docker's virtual-disk size in Docker Desktop "
        "before restarting.",
    )


def _folder_check(facts: Facts, server_dir: Path) -> Check:
    if facts.dir_problem is None:
        return Check("the server folder", "pass", f"{server_dir} looks usable")
    return Check(
        "the server folder",
        "refuse",
        facts.dir_problem,
        "Pick a different folder and try again. Nothing was written.",
    )


def _bind_check(facts: Facts, server_dir: Path) -> Check:
    """Does a container actually see what the host sees in that folder?

    Docker Desktop mounts a folder outside its file-sharing list as an EMPTY
    directory instead of failing, so the clone "succeeds", the build context is
    empty and the first report of the problem is a compile error hours later.
    `_folder_check()` explains *why* a mount would fail; this reports whether it
    does — see `docker.bind_mount_ok()`, which compares the container's listing
    against the host's rather than trusting an exit code, since `ls` on an empty
    directory exits 0 and the chosen folder is empty at preflight time.

    The remedy is written for the engine the user actually has — see
    `_bind_remedy()`. Sending a Fedora user to "Settings → Resources → File
    sharing" is the D4 defect the Ubuntu gate recorded ("set Docker Desktop to
    8 CPUs" on a box running Docker Engine): unactionable advice reads as the
    app being confused about the machine it is standing on.
    """
    if facts.bind_mount is None:
        return Check(
            "sharing the folder with Docker",
            "unchecked",
            "the folder could not be tested inside a container — that is not a pass",
            f"If the install fails immediately, {_bind_remedy(facts, server_dir)}",
        )
    if facts.bind_mount:
        return Check("sharing the folder with Docker", "pass", f"a container can read {server_dir}")
    return Check(
        "sharing the folder with Docker",
        "refuse",
        f"a container could not see {server_dir}, so it cannot read the server files",
        _sentence(_bind_remedy(facts, server_dir)),
    )


def _client_bind_check(facts: Facts) -> Check:
    """The client folder's twin of `_bind_check`: refused before a two-hour build, not after it.

    A client outside Docker Desktop's file-sharing list mounts as an EMPTY
    directory, and the first thing that would report it is an extractor finding
    no archives — after the image was built. The client is routinely on a
    second drive the server folder's own probe says nothing about.

    Three answers, and the middle one is the point: `None` is "nobody ran the
    probe" (no daemon, or the folder rules already refused), `False` is "a
    container looked and could not see it". A bool holds two of the three, and
    folding `None` into `False` refuses a machine that would have installed.
    """
    if facts.client_bind is None:
        return Check(
            "sharing the client with Docker",
            "unchecked",
            "the client folder could not be tested inside a container — that is not a pass",
            f"If extraction finds no archives, {_client_bind_remedy(facts)}",
        )
    if facts.client_bind:
        return Check(
            "sharing the client with Docker", "pass", "a container can read the client folder"
        )
    return Check(
        "sharing the client with Docker",
        "refuse",
        "a container could not see the client folder, so it cannot read the client archives",
        _sentence(_client_bind_remedy(facts)),
    )


def _sentence(remedy: str) -> str:
    """The remedy as its own sentence. NOT `str.capitalize()`, which lowercases the rest.

    `"...Docker Desktop's Settings → Resources → File sharing...".capitalize()`
    is `"...docker desktop's settings..."`, and the same call would turn
    `SELinux` and `chcon` into `selinux` and `chcon` in a command the user is
    meant to paste.
    """
    return remedy[:1].upper() + remedy[1:]


def _bind_remedy(facts: Facts, server_dir: Path) -> str:
    """What to actually do about a folder a container cannot see, per platform.

    Docker Desktop is the whole story on Windows and macOS: it shares only the
    directories its file-sharing list names, and a folder outside them is the
    one thing this check exists to catch.

    Docker Engine on Linux has no such list and no such settings pane, so that
    sentence is unactionable there — and after the probe stopped being defeated
    by SELinux confinement (`docker._probe_selinux_argv()`), a Linux failure
    here is no longer SELinux either. What is left is the folder: a directory on
    the way down that the daemon's user cannot traverse, or a mount (autofs, a
    fuse home, a network share) the daemon cannot follow.

    So while SELinux is enforcing the appendix RULES IT OUT rather than handing
    over a command. It used to say "run `chcon -Rt container_file_t
    {server_dir}`", and that was wrong twice over. The path usually does not
    exist yet — the probe walks up to the nearest *populated* ancestor precisely
    because the chosen folder is routinely absent or empty at preflight time, so
    the pasted command answers `chcon: cannot access ...: No such file or
    directory`. And it could not have changed the outcome anyway: the probe
    container runs `--security-opt label:disable`, so relabelling the host
    directory cannot alter what it saw. The sentence diagnosed correctly and
    then offered a remedy for a different diagnosis. A user on an enforcing box
    needs to be told to stop looking there, and where to look instead.

    `is True`, not truthiness, for the reason the whole diff spells the three
    answers out: `None` is "nobody could ask". It happens to read the same here
    — `None` is falsy — and it stops reading the same the moment this becomes
    "say something when we could not tell".
    """
    return _share_remedy(facts, desktop="this folder", engine=str(server_dir))


def _client_bind_remedy(facts: Facts) -> str:
    """The client folder's twin, and the second half of T40.

    Both of `_client_bind_check()`'s sentences named Docker Desktop's file
    sharing on every platform, while the server folder's twin directly above
    them had been picking per engine since the Fedora 44 report. The client is
    the folder a CMaNGOS install reads its archives out of, and on a Linux box
    it fails for the same reasons the server folder does: a directory the
    daemon's user cannot traverse, or a mount it cannot follow.

    The client's path is not in `Facts` — only the probe's answer is — so the
    sentence names the folder rather than spelling it. That is a real loss
    against the server row, which can print the path, and it is the honest one:
    inventing a path here would be a sentence about a folder this function
    cannot see.
    """
    return _share_remedy(facts, desktop="the client folder", engine="the client folder")


def _share_remedy(facts: Facts, *, desktop: str, engine: str) -> str:
    """One folder-not-visible remedy, per engine, for both bind rows (T40).

    The two callers differ only in how they name the folder, so they share the
    rule and not the sentence: the whole defect class this closes is one rule
    copied into N places and drifting in one of them.
    """
    flavour = _flavour(facts)
    if flavour == "desktop":
        return (
            f"add {desktop} (or its parent) to Docker Desktop's Settings → Resources → File "
            "sharing, or pick a folder under your home directory, then try again."
        )
    if flavour == "wsl":
        # Two routes, named rather than chosen between, for the reason in
        # `_WSL_IS_TWO_SHAPES`: a distro running its OWN Docker Engine has no
        # integration to tick and no file-sharing list, and fails here for the
        # ordinary Linux reasons instead. The /mnt clause is inside the Desktop
        # half because that is where it belongs — a Windows folder reached
        # through /mnt is Docker Desktop's to share.
        return (
            f"check whether Docker Desktop provides this distro's Docker. If it does: that this "
            f"distro is ticked under Settings → Resources → WSL integration, and — if {desktop} "
            "is a Windows folder reached through /mnt — that it is in Settings → Resources → "
            f"File sharing. If this distro runs its own Docker Engine instead: that {engine} and "
            "every folder above it can be read by the user the daemon runs as. Then try again."
        )
    label = (
        " SELinux is enforcing here, but it is not what refused this: the check runs unconfined "
        "and the install labels its own folder, so it is the folder itself to look at."
        if facts.selinux_enforcing is True
        else ""
    )
    return (
        f"check that {engine} and every folder above it can be read by the user the Docker "
        "daemon runs as, and that it is not on a mount the daemon cannot follow (a network "
        f"share, or an automounted home).{label}"
    )


def _selinux_check(facts: Facts) -> Check:
    """Will the containers be allowed to read the server folder under SELinux?

    `composegen` puts `:z` on every host bind when SELinux is enforcing and the
    filesystem can carry a label. On a drive that cannot (`SELINUX_NOLABEL_FS`
    — NTFS, exFAT, network shares) the label is omitted, and the daemon may
    then refuse to create the containers at all. That is a warning, not a
    refusal: the WotLK bash installer shipped with exactly this behaviour and
    its Fedora gate passed, and a hard refusal here would refuse a machine
    whose daemon might well have coped.

    Three answers, not two. `selinux_enforcing is None` means the question went
    unanswered — a broken or absent `getenforce` on a box that IS enforcing —
    and it is reported as `unchecked`, never folded into "not enforcing". The
    shell lineage collapsed those two and relabelled nothing on an enforcing
    Fedora while its test asserted the empty result and passed.
    """
    if facts.platform_id != "linux":
        return Check("SELinux", "pass", "not a Linux host, so it does not apply")
    if facts.selinux_enforcing is None:
        return Check(
            "SELinux",
            "unchecked",
            "whether SELinux is enforcing could not be read — that is not a pass",
            "If the containers cannot read the server folder, run this on it and try again:\n"
            "chcon -Rt container_file_t <server folder>",
        )
    if not facts.selinux_enforcing:
        return Check("SELinux", "pass", "not enforcing")
    if platform.selinux_labels_supported(facts.server_fs_type):
        return Check("SELinux", "pass", "enforcing; the server folder can carry container labels")
    return Check(
        "SELinux",
        "warn",
        f"enforcing, and the server folder is on {facts.server_fs_type}, which cannot hold "
        "SELinux labels, so the :z bind option is omitted; Docker may refuse to create "
        "containers on this drive",
        "If the server fails to start, pick a folder on the system drive (ext4, xfs or btrfs).",
    )


def _port_check(facts: Facts) -> Check:
    """Refuse a port conflict BEFORE the build, not after it.

    Two sources, and only one of them refuses. A FOREIGN container already
    publishing the port is proof — `gather()` drops this install's own
    containers by compose project before the list gets here, or a resume would
    be refused because its own half-started server is still up. A raw socket
    probe is not proof: Hyper-V and WSL reserve ranges, and a permission error
    looks exactly like a listener — so a refused or timed-out CONNECT only ever
    warns, because hard-refusing on it would refuse a server that would have
    started (`rust-prior-art.md` §4).

    A BIND is different (T574) and does refuse: a player lost a 3 h build to
    exactly the reserved range that note feared, found only by `up`. A bind that
    is refused for permission or because the address is in use is a definite
    fact about the very address compose will publish, so that report overrides
    the old note for this half. Any other bind error stays `unknown` and refuses
    nothing.
    """
    if facts.port_conflicts or facts.port_blocks:
        windows = facts.platform_id == "windows"
        said = [
            " ".join(
                (
                    block.text
                    if block.kind == "invalid"
                    else docker.blocked_port_sentence(
                        block.port, block.kind, windows=windows, what=block.what
                    )
                )
                for block in facts.port_blocks
            )
        ]
        if facts.port_conflicts:
            said.insert(
                0,
                f"{', '.join(facts.port_conflicts)} already publish the ports this server needs",
            )
        return Check(
            "the server's ports",
            "refuse",
            ". ".join(part for part in said if part) if facts.port_conflicts else said[0],
            (
                "Stop that server first (or remove its containers), then try again."
                if facts.port_conflicts
                else ""
            ),
        )
    if facts.ports_in_use:
        ports = ", ".join(str(port) for port in facts.ports_in_use)
        return Check(
            "the server's ports",
            "warn",
            f"something on this machine is already listening on {ports}",
            "If the server cannot start, that is the first thing to look at.",
        )
    return Check("the server's ports", "pass", "nothing else is using them")


def lines(report: Report) -> Sequence[str]:
    """Every check as one line each, for the install log."""
    return [check.line() for check in report.checks]
