"""The declarative apply engine: turn a `Manifest` into install/configure/remove steps.

This is the one place the manifest primitives (`source`, `deploy`, `patches`,
`sql`, `conf`, `client`, `server_dbc`) acquire behavior (roadmap 2.3). It is
game-agnostic and shared by every `controller_<acronym>/modules.py`
(style-guide §4); all per-item knowledge comes from the manifest, never from
a conditional here. Everything that reaches outside the process goes through
a small seam (`Git`, `SqlRunner`, `DbcCopier`) so the engine is unit-testable
without git, Docker or a network, and so the real implementations live next
to the other subprocess code.

Nothing is ever skipped silently, and nothing is ever CLAIMED silently either:
every step a run could not perform (no SQL runner, no client dir, no DBC copier)
is named in `ApplyReport.skipped`; SQL left to AzerothCore's own importer is
named in `ApplyReport.pending_sql` rather than in `done`, with the glob resolved
so the file count is one this run took (`PendingSql` records what that cost);
and `rebuild_required` says whether the worldserver must be rebuilt before the
change is live. The engine does not restart, rebuild, or touch Docker itself —
that is the controller's call (call down / signal up, §5).
"""

from __future__ import annotations

import decimal
import errno
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence, Set
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import date
from enum import Enum
from pathlib import Path, PurePosixPath
from string import Formatter
from typing import IO, Any, Literal, Protocol

from yulon import (
    character_pick,
    client_names,
    docker,
    folder_swap,
    forgetting,
    links,
    module_answers,
    module_deploys,
    module_moves,
    party,
    platform,
    play_client,
    rmtree,
    runner,
    server_build_presses,
    tuning,
)
from yulon.catalog import composegen, upstream
from yulon.catalog.catalog import CatalogEntry
from yulon.catalog.installer import InstallerError
from yulon.dbreads import SqlReader
from yulon.git import (
    CLONE_MARKER,
    Behind,
    BehindCount,
    BehindReader,
    CloneSpec,
    ContainerGit,
    Counted,
    CountedReader,
    Git,
    GitError,
    HeadReader,
    HistoryReader,
    ReflogEntry,
    ReflogReader,
    RefreshGit,
    RemoteReader,
    RevRestorer,
    RunnerGit,
    TreeReader,
    git_available,
    is_behind,
    same_repo,
)
from yulon.log import get_logger
from yulon.manifest import (
    ClientFile,
    ConfFile,
    Db,
    Deploy,
    ExistsCheck,
    Manifest,
    ManifestType,
    Patch,
    Prompt,
    SqlStep,
    When,
    id_for_folder,
)
from yulon.ownership import Ownership
from yulon.said import SaidByYulon

logger = get_logger(__name__)

# Where each family's clone lives under the server dir (mirrors wow-manage.sh).
CLONE_DIRS: dict[ManifestType, str] = {
    "module": "modules",
    "ale": "ale_scripts",
    "keg": "ale_scripts",
    "mod": "sql_scripts/clones",
}


def clone_folder(manifest: Manifest) -> str:
    """The exact folder this item's clone lives in: the author's name, or the id (T861).

    A core finds a module by its folder (`Add<folder>Scripts` on AzerothCore and
    Tortoise), so `Manifest.folder` keeps the repository's own spelling and this is
    the ONE place a clone path takes it from. Every other reader of a clone path
    asks this rather than `manifest.id`.
    """
    return manifest.folder or manifest.id


def clone_ids(manifests: Iterable[Manifest]) -> dict[tuple[str, str], str]:
    """`(family, clone folder)` → id, for the manifests that name a folder of their own.

    Built by the caller that holds the store, so a directory listing can turn
    `mod-twow-QOL-followers/` back into `mod-twow-qol-followers`. Case-sensitive on
    purpose: a Windows folder ignores case, `clone_folder` does not.
    """
    return {
        (str(manifest.type), manifest.folder): manifest.id
        for manifest in manifests
        if manifest.folder is not None
    }


def folders_as_ids(
    found: Mapping[str, frozenset[str]], manifests: Iterable[Manifest], server_dir: Path
) -> dict[str, frozenset[str]]:
    """A per-family folder listing with each clone folder turned back into its item's id.

    A manifest that names a `folder` says which id that folder belongs to (`clone_ids`).
    A folder NO manifest names is still one this app may have put there: an install
    that stopped before its record was saved leaves the clone and its claim and no
    manifest at all (T861, review round 2). Such a folder is read through its claim,
    which was written with `id_for_folder(folder)` — the one derivation — so the
    installed answer and `unfinished_clones()` name the same id and the row offers
    Install again. Without it `MobStats/` read as a folder here and `mobstats` there:
    two rows for one install, neither of them pressable.
    """
    known = clone_ids(manifests)
    return {
        family: frozenset(
            known.get((family, folder), _claimed_id(server_dir, family, folder))
            for folder in folders
        )
        for family, folders in found.items()
    }


def _claimed_id(server_dir: Path, family: str, folder: str) -> str:
    """`folder`'s item id when THIS app's claim is in it, else the folder's own name.

    Only a claim of ours renames a folder, and only a folder whose name is not already
    its own id needs renaming: a folder somebody else cloned keeps its name, so a row
    for it is never offered a press `_require_own_clone()` would refuse. The claim is
    the same evidence `unfinished_clones()` reads, asked the same way, so the two
    answers cannot name different items.
    """
    item_id = id_for_folder(folder)
    if not item_id or item_id == folder:
        return folder
    sub = next((name for kind, name in CLONE_DIRS.items() if kind == family), None)
    if sub is None:
        return folder
    if read_clone_claim(server_dir / sub / folder, item_id=item_id) is Ownership.OWNED:
        return item_id
    return folder


def clone_folder_twin(clone_dir: Path, folder: str) -> str | None:
    """The folder already in `clone_dir` that is `folder` but for its capitals, or None (T861).

    One directory on Windows holds one spelling, so `Mod-X` and `mod-x` are one folder
    there and two here. Installing the second spelling beside the first would put two
    clone folders for what the game sees as one name, so the press is refused before
    anything is cloned. The listing is `docker.clone_names()`'s -- the same read
    `installed_clones()` makes, and an unreadable directory answers None there: the
    applier's own guards still stand over the path itself.
    """
    wanted = folder.casefold()
    names = docker.clone_names(clone_dir)
    return next(
        (name for name in sorted(names) if name != folder and name.casefold() == wanted), None
    )


def is_server_source(manifest: Manifest, folders: Set[PurePosixPath]) -> bool:
    """Whether this manifest's clone folder is one the server install itself clones into (T554).

    `folders` is `native.server_source_folders(entry)`. The test is the folder and not the
    game: WotLK's sources are `modules/mod-playerbots` alone, so for WotLK this is `True`
    for `mod-playerbots` and `False` for `mod-ale`, and for Unbound `mod-ale` is `True`.

    **Compared case-insensitively (T861).** A folder that differs only in capitals is the
    same folder on Windows, and on Linux the clone would sit BESIDE the server's own source
    instead of over it — both wrong. `MOD-ALE` on Unbound and `Mod-Playerbots` on WotLK are
    therefore the server's own module, refused with the same sentence as the exact spelling.
    """
    wanted = f"{CLONE_DIRS[manifest.type]}/{clone_folder(manifest)}".casefold()
    return any(str(folder).casefold() == wanted for folder in folders)


def _distro_git(server_dir: Path) -> ContainerGit | None:
    """The git of the WSL distro `server_dir` lives in; None for a folder outside WSL (T772).

    A server inside a distro is kept as its `\\\\wsl.localhost\\<distro>\\...` path, and Git
    for Windows refused a checkout reached that way. Measured on yulon-win11
    (2026-10-12) from the desktop session, on mod-arac's clone in the adopted Unbound
    server: `remote get-url origin` and `rev-parse HEAD` both exited 128 with "detected
    dubious ownership in repository at '//wsl.localhost/Ubuntu/...' ... may refer to a
    non-local directory". So the second Install of a module refused as a checkout git
    "would not say" the repository of. The same checkout answered through the distro's
    own docker, which is how the server install clones (`ContainerGit(wsl_distro=)`), so
    every Modules-tab git question about such a server goes there. The distro is the one
    the folder names, which is the one `ContainerGit._in_distro()` checks it against.

    Not by adding the folder to `safe.directory` in the player's global git config: that
    is the player's file, and it would trust a checkout another user owns.
    """
    found = platform.wsl_location(server_dir)
    return None if found is None else ContainerGit(wsl_distro=found[0])


def module_git(server_dir: Path) -> RunnerGit | ContainerGit:
    """The git that reads the module checkouts under `server_dir`: the distro's for a server
    inside WSL (`_distro_git()`), host git otherwise (T772)."""
    inside = _distro_git(server_dir)
    return inside if inside is not None else RunnerGit()


def _default_git(server_dir: Path) -> Git:
    """The distro's git for a server inside WSL; host git where it can actually run,
    containerised git otherwise (T58, T772).

    The SERVER install has always cloned through `ContainerGit`, so Docker alone
    is enough to get a running server and a user never finds out whether they
    have git. The applier then defaulted to `RunnerGit()`, which meant the
    Modules tab -- and only the Modules tab -- required a tool the rest of the
    app had carefully avoided needing. Two users reported the same thing on the
    same day: a working server, 500 bots, and not one module installable, with

        install mod-aoe-loot FAILED: [WinError 2] The system cannot find the file specified

    `git_available()` is the right question and is careful in a way
    `shutil.which("git")` is not: on a Mac with no Command Line Tools,
    `/usr/bin/git` exists as a stub whose only behaviour is to open a modal
    installer and block a launcher forever.

    Host git is still PREFERRED where it works: it needs no daemon, no image
    pull and no bind mount, and `ContainerGit` already falls back to it for the
    same reason. It does not work on a folder inside WSL (`_distro_git()`), which is
    asked first. Until T772 a WSL server with no host git was refused here instead,
    because the containerised git of that day bind-mounted the `\\\\wsl.localhost`
    path and Docker Desktop refuses that mount source; the distro's own docker mounts
    the distro's spelling of the folder, so that refusal has nothing left to refuse.
    """
    inside = _distro_git(server_dir)
    if inside is not None:
        return inside
    if git_available():
        return RunnerGit()
    return ContainerGit()


def installed_clones(server_dir: Path) -> dict[str, frozenset[str]]:
    """What is on disk per family, read from each family's own clone directory (T41).

    `CLONE_DIRS` is the whole point: a module lands in `modules/`, an ale and a
    keg in `ale_scripts/`, a mod in `sql_scripts/clones/`. Marking every family
    against `modules/` said an ale was installed because a module of the same
    id was, and never marked a real ale at all.

    `ale` and `keg` share one folder, so they share its answer. Nothing here can
    tell which of the two a directory belongs to without opening it, and this
    function is the cheap read that runs on every reload — the row it might
    over-mark is one whose manifest the user can still read.
    """
    return {
        str(kind): docker.clone_names(server_dir / folder) for kind, folder in CLONE_DIRS.items()
    }


def _by_family(keys: frozenset[str]) -> dict[str, frozenset[str]]:
    """`<type>/<id>` keys (the answers file's) as ids per family, known families only."""
    found: dict[str, set[str]] = {}
    for key in keys:
        family, _, item_id = key.partition("/")
        if family in CLONE_DIRS and item_id:
            found.setdefault(family, set()).add(item_id)
    return {family: frozenset(ids) for family, ids in found.items()}


PENDING_DOUBT = "a press on it stopped while its SQL was being sent"
"""Why a mod with a `pending` mark may or may not be in the database (T115's mark, T121)."""


def unreadable_record(detail: str) -> str:
    """The sentence for an answers file that cannot be read, naming the file (T121 fix wave)."""
    return (
        f"Yu'lon cannot read {module_answers.ANSWERS_FILE} in the server folder ({detail}). "
        "That file is where it records which mob multiplier is applied, so it cannot tell "
        "whether this one or one of its alternatives is already in the database, and running "
        "it could stack on top. Fix that file, or move it aside if the creature values are at "
        "their normal values."
    )


@dataclass(frozen=True)
class Doubt:
    """Why nobody can say whether a record-backed mod is in the database (T121).

    `pending`: a press stopped between marking its statement and recording the
    result (T115). `unreadable`: the answers file itself cannot be read, so every
    mod whose state lives in it is in doubt (fix wave, Codex high).
    """

    kind: Literal["pending", "unreadable"]
    detail: str = ""

    def lock_reason(self, name: str) -> str:
        """The sentence behind a SIBLING's locked Install, in the applier's own words."""
        if self.kind == "unreadable":
            return unreadable_record(self.detail)
        return (
            f"{name} may be in this server's database: {PENDING_DOUBT}. The catalog records the "
            f"two as alternatives that cannot both be installed. Remove {name} first."
        )


def relative_keys(manifests: Iterable[Manifest]) -> frozenset[str]:
    """`<type>/<id>` of every manifest whose installed state is the answers-file record (T121).

    The relative ones (`reapplies_on_top()`): the four mob multipliers. They
    leave no folder, so an unreadable record puts exactly these in doubt.
    """
    return frozenset(f"{m.type}/{m.id}" for m in manifests if reapplies_on_top(m))


def recorded_modules(
    server_dir: Path, relative: frozenset[str] = frozenset()
) -> dict[str, frozenset[str]]:
    """The sourceless mods whose record says they are, or may be, in the database (T121).

    Baby, Nerf, Buff and Extreme Buff Mobs install one inline statement and
    leave no folder, so `installed_clones()` never lists them: their rows read
    Not installed for ever and `conflicts_with`, which the four declare against
    each other, never saw one -- Baby Mobs at x0.25 then Buff Mobs at x2 left
    creatures at x0.5 (measured through the real `Applier`, 2026-09-25). Since
    T115 their install writes an `applied` record and marks a statement in
    flight as `pending`; both mean "this may be in the database", so both are
    listed -- and when the file cannot be read, every key in `relative` is
    (fix wave: unreadable is not "nothing recorded"). `unknown_modules()` says
    which are only in doubt.
    """
    read = module_answers.recorded_keys(server_dir)
    doubtful = relative if read.unreadable else frozenset()
    return _by_family(read.applied | read.pending | doubtful)


def unknown_modules(
    server_dir: Path, relative: frozenset[str] = frozenset()
) -> dict[str, dict[str, Doubt]]:
    """The record-backed mods nobody can say are in the database or not, and why (T121).

    A `pending` mark left behind (`module_answers.record_pending()`), or -- for
    every key in `relative` -- an answers file that cannot be read. The row reads
    "State unknown"; its alternatives stay locked.
    """
    read = module_answers.recorded_keys(server_dir)
    doubts: dict[str, Doubt] = {key: Doubt("pending") for key in read.pending}
    if read.unreadable:
        doubts.update({key: Doubt("unreadable", read.unreadable) for key in relative})
    found: dict[str, dict[str, Doubt]] = {}
    for family, ids in _by_family(frozenset(doubts)).items():
        found[family] = {item_id: doubts[f"{family}/{item_id}"] for item_id in ids}
    return found


def installed_modules(
    server_dir: Path,
    relative: frozenset[str] = frozenset(),
    manifests: Iterable[Manifest] = (),
) -> dict[str, frozenset[str]]:
    """What is installed per family: the clone folders, the recorded sourceless mods (T121),
    and the settings-only mods (T380).

    The Modules tab's reading and the applier's conflict and requirement
    guards, so the tab and the refusal agree (T55's rule). `installed_clones()`
    keeps meaning "the folder is there" for the readers that need a folder.
    One directory listing per family and one small JSON read, on every reload.

    A settings-only mod counts with a receipt (`module_answers.SETTINGS`), and
    without one when it is among `manifests` and its conf still reads what an
    install made before the receipt wrote (`settings_installed()`): one read of
    each conf file those name, and the answers file for the removed marks (T392).
    """
    found = {family: set(ids) for family, ids in installed_clones(server_dir).items()}
    for family, ids in recorded_modules(server_dir, relative).items():
        found.setdefault(family, set()).update(ids)
    for family, ids in _by_family(module_answers.settings_keys(server_dir)).items():
        found.setdefault(family, set()).update(ids)
    texts: dict[str, str | None] = {}
    for manifest in manifests:
        if manifest.id in found.get(str(manifest.type), set()) or not settings_only(manifest):
            continue
        if _settings_still_written(server_dir, manifest, texts):
            found.setdefault(str(manifest.type), set()).add(manifest.id)
    return {family: frozenset(ids) for family, ids in found.items()}


def settings_only(manifest: Manifest) -> bool:
    """Whether `manifest` is a mod that only changes settings: no repository, conf keys only (T380).

    No source and no folder of its own, no SQL, no files deployed, nothing for the
    client or the server's DBCs, no NPCs, and no patch inside a clone; at least one
    conf key with a value to write into a `.conf`. Its install leaves no folder, so
    a receipt is what says it is installed. The shipped ones are Experience Rates,
    Message of the Day, Cross-Faction Play, All Flight Paths Known and Performance
    Stats.
    """
    return (
        manifest.source is None
        and manifest.origin is None
        and not manifest.sql
        and not manifest.deploy
        and not manifest.client
        and not manifest.server_dbc
        and not manifest.npcs
        and not any(patch.in_clone for patch in manifest.patches)
        and any(
            key.default is not None for conf in _key_written_confs(manifest) for key in conf.keys
        )
    )


def database_receipt(manifest: Manifest) -> bool:
    """Whether `manifest`'s install writes the `applied` record, nothing else saying it ran (T385).

    No source and no folder of its own, install-time SQL sent straight to the
    database (`direct`; a `db-import` file is only staged, so the database does
    not hold it yet), and not relative: a relative one (`reapplies_on_top()`)
    keeps that record through `_run_relative()` already. Its install leaves no
    folder under `sql_scripts/clones/`, so the record is the one thing that says
    it is installed, and being in `applied` it is dropped with the database's
    other records when a database is imported fresh
    (`module_answers.forget_database_records()`). The shipped ones are Bigger
    Stacks on TBC, Vanilla and Tortoise.
    """
    return (
        manifest.source is None
        and manifest.origin is None
        and any(step.when == "install" for step in manifest.sql)
        and all(step.applied_by == "direct" for step in manifest.sql)
        and not reapplies_on_top(manifest)
    )


def _key_written_confs(manifest: Manifest) -> tuple[ConfFile, ...]:
    """The conf files whose keys `Applier._conf()` writes, in the manifest's order."""
    return tuple(
        conf
        for conf in manifest.conf
        if not _is_glob(conf.file) and conf.file.endswith(_CONF_KEY_WRITE_SUFFIXES)
    )


def settings_written(manifest: Manifest, vals: Mapping[str, str]) -> dict[str, dict[str, str]]:
    """Conf file -> key -> the value an install with `vals` writes there (T380).

    `Applier._conf()`'s own rendering. A value that cannot be rendered raises
    `ApplyError`, as the install does.
    """
    return {
        conf.file: {
            key.key: _render(key.default, vals, f"conf {key.key}")
            for key in conf.keys
            if key.default is not None
        }
        for conf in _key_written_confs(manifest)
        if any(key.default is not None for key in conf.keys)
    }


def settings_installed(server_dir: Path, manifest: Manifest) -> bool:
    """Whether the settings-only mod `manifest` is installed on the install at `server_dir`.

    The Modules tab's reading for one mod, and the Server rates card's question
    "is Experience Rates installed" (T302). True with a receipt; without one, when
    the conf still reads what an install from before the receipt wrote
    (`_settings_still_written()`). False for any other manifest.
    """
    if not settings_only(manifest):
        return False
    if f"{manifest.type}/{manifest.id}" in module_answers.settings_keys(server_dir):
        return True
    return _settings_still_written(server_dir, manifest, {})


def _settings_still_written(
    server_dir: Path, manifest: Manifest, texts: dict[str, str | None]
) -> bool:
    """An install from before the receipt: its keys still read what it wrote, and Remove has
    something to undo.

    Four things, all of them needed:

    0. A Remove has not marked it removed (`module_answers.SETTINGS_REMOVED`, T392).
    1. Every question a key's value is built from has an answer saved for this
       install. An install saves the answers it was given (T104) and nothing
       else does, so a value set by hand or on the Server rates card that
       happens to equal the mod's default is not taken for an install on a
       server where the mod was never installed. The answers outlive a Remove
       (T104), which is why item 0 exists.
    2. Every key reads exactly the value the install writes with those answers.
    3. The remove patches would change one of those keys' values: a conf already
       at what Remove leaves has nothing to remove, whatever was installed once.

    `texts` caches each conf file's text across the manifests of one reload.
    """
    if module_answers.settings_removed(server_dir, manifest):
        return False
    remembered = module_answers.read_answers(server_dir, manifest)
    confs = _key_written_confs(manifest)
    needed = {
        field
        for conf in confs
        for key in conf.keys
        if key.default
        for field in _fields(key.default)
    }
    if any(field not in remembered for field in needed):
        return False
    vals = {p.key: p.default for p in manifest.prompts if p.default is not None}
    vals.update(remembered)
    try:
        written = settings_written(manifest, vals)
    except ApplyError:
        return False
    for file, keys in written.items():
        text = _conf_text(server_dir, file, texts)
        if text is None:
            return False
        for key, value in keys.items():
            if tuning.conf_value(text, key) != value.replace('"', "").strip():
                return False
    try:
        return bool(_removal_changes(server_dir, manifest, vals, texts))
    except ApplyError:
        return False


@dataclass(frozen=True)
class SettingChange:
    """One conf key a settings-only mod's Remove changes, as the server reads it (T380)."""

    file: str
    key: str
    label: str | None
    """The key's name on the Tuning tab, or `None` where the catalog gives it none."""
    now: str | None
    after: str | None


def settings_removal(server_dir: Path, manifest: Manifest) -> tuple[SettingChange, ...]:
    """What Remove of the settings-only `manifest` would change in its conf, key by key.

    The manifest's own remove patches, run over the conf as it is now, in memory;
    each key the install writes whose value differs afterwards is listed, in the
    manifest's order. What the Remove question says (T380 cold review), so a rate
    changed since the install is named as going back too. Empty for any other
    manifest, for a conf that cannot be read, and for a patch that cannot render.
    """
    if not settings_only(manifest):
        return ()
    vals = {p.key: p.default for p in manifest.prompts if p.default is not None}
    vals.update(module_answers.read_answers(server_dir, manifest))
    try:
        return _removal_changes(server_dir, manifest, vals, {})
    except ApplyError:
        return ()


def settings_removal_unreadable(server_dir: Path, manifest: Manifest) -> tuple[str, ...]:
    """The conf files Remove of the settings-only `manifest` would patch that cannot be read (T393).

    Missing, no permission, or not UTF-8: `settings_removal()` can say nothing about
    them and answers no changes, which is not the same as "nothing changes". Remove
    itself stops on such a file with nothing changed (`Applier._patches()`).
    """
    if not settings_only(manifest):
        return ()
    files = {conf.file for conf in _key_written_confs(manifest)}
    texts: dict[str, str | None] = {}
    found: list[str] = []
    for patch in manifest.patches:
        if patch.when == "remove" and patch.file in files and patch.file not in found:
            if _conf_text(server_dir, patch.file, texts) is None:
                found.append(patch.file)
    return tuple(found)


def _removal_changes(
    server_dir: Path,
    manifest: Manifest,
    vals: Mapping[str, str],
    texts: dict[str, str | None],
) -> tuple[SettingChange, ...]:
    """The keys the remove patches change, compared as the server reads them.

    Key by key and not as text: TBC's remove writes `Rate.XP.Kill    = 1` where
    the install wrote `Rate.XP.Kill = 1`, the same value. Raises `ApplyError`
    for a patch that cannot be rendered with `vals`.
    """
    confs = _key_written_confs(manifest)
    files = {conf.file for conf in confs}
    after: dict[str, str] = {}
    for patch in manifest.patches:
        if patch.when != "remove" or patch.file not in files:
            continue
        text = after.get(patch.file, _conf_text(server_dir, patch.file, texts))
        if text is None:
            continue
        replacement = _render(patch.replace, vals, f"patch {patch.file}")
        if patch.regex:
            after[patch.file] = re.sub(patch.find, replacement, text, flags=re.MULTILINE)
        else:
            after[patch.file] = text.replace(patch.find, replacement)
    changes: list[SettingChange] = []
    for conf in confs:
        if conf.file not in after:
            continue
        before_text = _conf_text(server_dir, conf.file, texts) or ""
        for key in conf.keys:
            if key.default is None:
                continue
            now = tuning.conf_value(before_text, key.key)
            then = tuning.conf_value(after[conf.file], key.key)
            if now != then:
                changes.append(SettingChange(conf.file, key.key, key.label, now, then))
    return tuple(changes)


def _conf_text(server_dir: Path, file: str, texts: dict[str, str | None]) -> str | None:
    """`file`'s text under `server_dir`, read once per reload; `None` when it cannot be read."""
    if file not in texts:
        try:
            texts[file] = (server_dir / file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            logger.debug(
                f"could not read {file} to tell whether a settings mod is installed: {exc}"
            )
            texts[file] = None
    return texts[file]


def conflicting_installed(
    manifest: Manifest, installed: Mapping[str, frozenset[str]]
) -> tuple[tuple[str, ManifestType], ...]:
    """Every `(id, family)` listed as installed that `manifest` cannot sit beside, in order.

    One reading, two readers: the Modules tab greys a row on the first answer,
    and `Applier._conflict_refusal()` refuses an install on the first answer
    whose folder holds anything. They were nearly written twice, which is how a
    tab comes to offer what the applier will refuse (T55).

    **The two can still differ, in one direction only, and on purpose.** An
    EMPTY leftover folder is listed here -- `installed_clones()` counts every
    non-hidden directory -- so the tab greys the row, while the applier looks
    inside and lets the install through (T59). The tab is then stricter than
    the applier, never looser, and the row it points at shows as installed with
    a Remove that clears the empty folder. The other direction is the bug this
    exists to prevent. Opening every folder on each reload to close the gap
    would change what "installed" means for every badge in the tab.

    Asked of what is INSTALLED, never of the declaration. Four of the mods name
    each other (buff/xbuff/nerf/baby-mobs), so refusing on the presence of a
    conflict rather than of the conflicting CLONE would make all four
    permanently uninstallable.

    Every family is searched, not the manifest's own: ids are unique across the
    catalog, and a conflict that reaches across families is exactly the one a
    same-family check would miss.
    """
    return tuple(
        (other, kind)
        for other in manifest.conflicts_with
        for kind in CLONE_DIRS
        if other in installed.get(str(kind), frozenset())
    )


def missing_requirements(
    manifest: Manifest, installed: Mapping[str, frozenset[str]]
) -> tuple[str, ...]:
    """Every id in `manifest.requires` with no clone directory here, in declared order.

    `conflicting_installed()`'s mirror, and written beside it for the same
    reason: one reading, two readers. The Modules tab locks a row's Install on
    the first answer and `Applier._requires_refusal()` refuses the install on
    it, so the tab cannot offer a press whose only outcome is a refusal (T69,
    the T55 shape).

    **A target that is not a catalog item is answered the same way, and that is
    the whole reason this asks the DISK rather than the catalog.**
    `mod-playerbots` is cloned by the SERVER install -- `catalog.json` lists it
    among wow-wotlk's emulator sources with `dest: modules/mod-playerbots` --
    and has no manifest of its own. Looking `requires` up as a catalog id would
    refuse `mod-city-bots` forever on the installs where its requirement is in
    fact present. A folder under `modules/` is the same evidence for a
    server-cloned module as for one this tab cloned.

    Every family folder is searched, not the manifest's own: `Manifest.requires`
    names an id and never a family, and an ale script requiring a module
    (`mod-ale`, nine of the eleven shipped `requires`) is the ordinary case
    rather than the exotic one.

    **Deliberately WITHOUT `_conflict_refusal()`'s empty-folder reading.** There,
    opening the folder makes the applier kinder than the tab, which is the safe
    direction. Here the test is inverted -- a folder means the requirement is
    MET -- so calling an empty one absent would make the applier refuse what the
    tab offers, which is exactly the disagreement this function exists to
    prevent. An empty leftover `modules/mod-ale` lets the install through, and
    the row above it says installed.
    """
    return tuple(
        needed
        for needed in manifest.requires
        if not any(needed in installed.get(str(kind), frozenset()) for kind in CLONE_DIRS)
    )


def requirement_refusal(item_id: str, needed: str) -> str:
    """Why `item_id` cannot be installed without `needed` — one spelling, two readers (T69).

    The applier raises it and the Modules tab writes it into the row's tooltip
    and its report line. `needed` is the target's NAME where the catalog knows
    one and its id otherwise, which is why the caller passes it in rather than
    this looking it up: the applier has ids and the tab has names, and neither
    should be made to guess the other's.
    """
    return (
        f"{item_id} needs {needed}, which is not installed here, and {item_id} does nothing "
        f"without it. Install {needed} first."
    )


def built_stamp(server_dir: Path) -> str | None:
    """Which finished build the server folder's build record is, or None for no record (T750).

    The record (`native.BUILT_FROM_FILE`) is written anew, through a rename, each time a
    compile finishes and becomes the server's build, and forgotten when a Rebuild starts.
    Its file identity, time and size tell one writing from the next even when the commits
    it names are the same ones.
    """
    from yulon.catalog import native  # noqa: PLC0415 - the install engine; apply must not need it

    # The inode is in the stamp: a server folder restored or moved reads as a new build and
    # settles every entry, which is the same answer as before this record existed.
    try:
        stat_result = (server_dir / native.BUILT_FROM_FILE).stat()
    except OSError:
        return None
    return f"{stat_result.st_ino}:{stat_result.st_mtime_ns}:{stat_result.st_size}"


def unbuilt_requirements(manifest: Manifest, server_dir: Path) -> tuple[str, ...]:
    """Every id in `manifest.requires` this app installed and no build has compiled yet (T750).

    `missing_requirements()` asks the disk, and mod-ale's folder is there from its Install
    on, while the world has no Lua engine until the Rebuild. The answer is read from the
    server folder's record (`module_answers.REBUILD_OWED`), so it holds across an app
    restart. A module this app has no record of installing (the server's own, or one from
    before the record) is not named: nothing here can say it is missing from the build.
    """
    owed = rebuilds_owed_now(server_dir)
    if not manifest.requires:
        return ()
    never_built = {key.split("/", 1)[1] for key, first in owed.items() if first and "/" in key}
    return tuple(needed for needed in manifest.requires if needed in never_built)


def rebuilds_owed_now(server_dir: Path) -> dict[str, bool]:
    """`<type>/<id>` -> never built, for the modules no build has compiled since (T750).

    THE reader: it first drops what a finished build has settled
    (`module_answers.settle_rebuilds()`), so a Rebuild that later stops part-way cannot bring
    an entry back. A view seeding its "Rebuild pending" chip should read this.
    """
    stamp = built_stamp(server_dir)
    problem = module_answers.settle_rebuilds(server_dir, stamp)
    if problem:
        logger.warning(f"could not drop the rebuilds a build settled: {problem}")
    return module_answers.rebuilds_owed(server_dir, stamp)


def rebuild_first(item_name: str, needed: str) -> str:
    """The report line for an item installed over `needed` before its first build (T750)."""
    return (
        f"{item_name} does not run yet: {needed} is installed, but no worldserver build has "
        f"finished since, so the server does not have it. Build the server first: press "
        f"{server_build_presses.under_server_build(server_build_presses.REBUILD)}. A Stop and "
        "a Start alone do not load it"
    )


# Manifest `db` → MySQL schema name (AzerothCore defaults; acore_ale is Paragon's).
DB_NAMES: dict[Db, str] = {
    "auth": "acore_auth",
    "characters": "acore_characters",
    "world": "acore_world",
    "playerbots": "acore_playerbots",
    "ale": "acore_ale",
}

WORLD_HELD_DBS: frozenset[Db] = frozenset({"characters", "world", "playerbots"})
"""The databases a running worldserver holds in memory and writes back over.

The set `_refuse_direct_sql_into_a_running_world()` refuses into, enumerated
once so the guard and any reader of it cannot disagree. It is the union of what
the pages name, and no more: owner answer 7 says `characters` and `world`
(`phase8-parity-decisions.md:44`), `checklist.md:2501` says *the character or
world database*, and `phase8-designs/c-operators-risk.md:90` adds `playerbots`.

`auth` is deliberately outside it. Its writes are account rows, which the
worldserver does not cache and write back, and every page that names this rule
names it as a database the guard does not cover.

**`ale` is outside it because no page names it, not because a page allows it.**
It is the ALE Lua engine's own schema, which lives inside the worldserver
process, so the reason the other three are here plausibly applies to it too;
one shipped step targets it (`manifests/wow-wotlk/ale/paragon.json`,
`sql/0[2-9]_*.sql`, install-time). Owner answer 7, checklist 8.7a and the two
design pages are all silent on it, so it is left running rather than quietly
decided for here — an owner question, recorded in `pyplan/write-ledger.md`.
"""

_CLIENT_PROBE_TIMEOUT_SECONDS = 30.0
"""Bounded, because this runs before any SQL and a wedged daemon must not turn
one statement into an indefinite wait — but not tightly. 10s was the first
value and it was too short: `docker exec` against a remote context has to bring
up its transport first, so the probe timed out, fell back to the classic name,
and every statement then failed against a container that does not have it. The
answer is cached, so this is paid once per container per run."""

_CONF_KEY_WRITE_SUFFIXES = (".conf",)


class ApplyError(RuntimeError):
    """A step failed in a way that must stop the run (missing template value, git failure, ...).

    A plain one carries what broke -- a program's output, the system's, a
    bug's -- and the view puts it under Details. Yu'lon's own refusals are
    `ApplyRefusal` (T214).
    """


class ApplyRefusal(ApplyError, SaidByYulon):
    """An `ApplyError` whose message is Yu'lon's own sentence, shown as written (T214)."""


DEFERRED_EXISTS_NOTE = (
    "not checked against the database, and nothing checks it later: on a move to this "
    "computer the modules go in before the old server's characters. It is the answer the old "
    "server used; after the move, make sure the character it names is on the Characters tab, "
    "or the module will do nothing"
)
"""What a move-in's module install says in place of the does-it-exist check (T679).

No step re-asks the question once the data is in, so the note promises no later check:
it says what was skipped and what the player looks at after the move."""

_STARTED_DB_LINE = "started the database alone; the world server was left stopped"

DATABASE_LEFT_UP = (
    "Yu'lon started the database to check your answers, and it is still running; "
    "press Stop if you do not need it."
)
"""What a stopped install adds when its exists check had to start the database (T476)."""


def _kept(cause: BaseException, message: str) -> ApplyError:
    """`message`, around `cause`'s text, as Yu'lon's sentence only if `cause` was one (T214).

    Wrapping a refusal ("ac-database did not report healthy within 120s") must
    not turn it into something that broke, and wrapping Docker's own words must
    not make them Yu'lon's.
    """
    if not isinstance(cause, SaidByYulon):
        return ApplyError(message)
    refusal = ApplyRefusal(message)
    # T248: what goes under Details travels with the sentence it explains.
    refusal.detail = cause.detail
    return refusal


class CompletionRefused(ApplyRefusal):
    """A `Completer` will not finish this manifest from what landed (T596).

    Its sentence says why and nothing more: what became of the folder is the
    applier's to add, because only the applier knows whether there was one
    before this press. On a first install the folder is taken back and the
    sentence ends "Nothing was changed."; over a folder that was already there,
    it says the folder now holds what was fetched.
    """


class PutBackRefused(ApplyRefusal):
    """`Applier.put_back()` refused before it changed anything (T557).

    `edited` is the one refusal the Rebuild's own sentence names: files in the
    module's folder were changed after the update (§4 of the T557 design).
    """

    def __init__(self, message: str, *, edited: bool) -> None:
        super().__init__(message)
        self.edited = edited


_REBUILD = f"“{server_build_presses.REBUILD}”"
"""The press a put-back's sentences send the player to, as its menu spells it (T155)."""

PUT_BACK_KEPT_SQL = "The database changes that update made were kept."
"""D5's sentence: a put-back runs no SQL, and an update that ran some says so."""


@dataclass(frozen=True)
class LastUpdate:
    """Where a module's clone was before its last update, and where it is now (T557).

    `source` is "ledger" for an update this app recorded and nobody has built
    since, which a failed build may put back by itself, and "reflog" for one
    read off git's reflog, which is only ever offered (D4).
    """

    item_id: str
    from_sha: str
    to_sha: str
    source: Literal["ledger", "reflog"]
    from_release: str = ""
    sql: bool = False


_UPDATE_SUBJECTS = (
    # An unpinned module's Update: `git reset --hard FETCH_HEAD`.
    re.compile(r"reset: moving to FETCH_HEAD"),
    # A pinned or release-following module's Update: `checkout --detach --force <sha>`
    # from a HEAD that was already detached. A checkout from a BRANCH is the
    # first install's pin, which is no update at all.
    re.compile(r"checkout: moving from [0-9a-f]{40} to [0-9a-f]{40}"),
)


def _an_update(subject: str) -> bool:
    return any(pattern.fullmatch(subject) for pattern in _UPDATE_SUBJECTS)


def failed_build_put_back(
    applier: Applier, load: Callable[[ManifestType, str], Manifest]
) -> Callable[[tuple[str, ...]], str]:
    """The Rebuild's put-back (`install_wiring.rebuild_for_app(put_back=)`), over the tab's applier.

    The SAME applier the Modules tab updates with, so the put-back runs through
    the same git seam (`ContainerGit` where there is no git) and the same
    server folder. `load` is the tab's manifest store's `load`; a module it
    cannot load is not put back.
    """

    def manifest(item_id: str) -> Manifest | None:
        try:
            return load("module", item_id)
        except Exception as exc:  # noqa: BLE001 - a module with no manifest is just not put back
            logger.info(f"no manifest for {item_id} to put it back with: {exc}")
            return None

    return lambda named: applier.after_failed_build(named, manifest)


def reflog_update(entries: Sequence[ReflogEntry], head: str) -> str | None:
    """The commit HEAD was on before the update that moved it to `head`, from git's reflog.

    Newest first: every entry still at `head` must be an update's own move (a
    second Update with nothing new leaves one more of them), and the first entry
    at another commit is where HEAD was before. Anything else in between -- a
    hand `reset HEAD@{1}`, a commit, a pull, a rebase -- or no such entry at
    all (an empty or expired reflog, a clone never updated) is None: Yu'lon
    cannot tell what that move was, so it offers nothing.
    """
    walked = False
    for entry in entries:
        if entry.sha == head:
            if not _an_update(entry.subject):
                return None
            walked = True
            continue
        return entry.sha if walked else None
    return None


@dataclass(frozen=True)
class UncheckedApproval:
    """The person's yes to ONE unchecked update: from this commit, to this release (T150).

    A yes to a sentence naming a release and a folder, so it is kept as exactly
    those two and nothing wider. `Applier.update()` honours it only while the
    newest release is still `release` and the checkout is still on `head`;
    either one moved, and the yes was about something else -- the check runs
    again and, if it still cannot tell, asks again about what is there now.
    """

    head: str
    release: upstream.Release


class ReleaseDirectionUnknown(ApplyError, SaidByYulon):
    """An update to a release that nobody could show is not a step back (T150).

    Raised by `Applier.update()` before anything is changed, when the clone's
    own graph cannot place HEAD against the release (`Behind.UNPLACED`) and
    GitHub's compare did not answer either. Only the person can decide that,
    and the engine cannot open a dialog, so the view asks `question` and, on a
    yes, presses Update again with `approved=approval` -- the HEAD and the
    release the question was about. An `ApplyError`, so a caller that does not
    know it still reports a refusal that changed nothing.
    """

    def __init__(self, message: str, question: str, approval: UncheckedApproval) -> None:
        super().__init__(message)
        self.question = question
        self.approval = approval


class SqlNotSent(ApplyError, SaidByYulon):
    """A SQL runner failed before anything could reach the server: no process ever ran (T115).

    The ONE failure a caller may read as "the database was not changed".
    Anything else out of `run_statement()` -- a non-zero `mysql` exit, ERROR 2013,
    a transport error -- can come after the server ran COMMIT (Codex, T115), so
    it proves nothing either way. `DockerSql` raises this where there is no
    docker CLI to start; it is an `ApplyError`, so every existing handler still
    catches it.
    """


CLAIM_FILE = CLONE_MARKER
"""What this app writes INSIDE a clone it made, so it can recognise it later.

The evidence half of `Ownership`. It is written after a clone succeeds and read
before the next one starts, and it is the only thing that separates "this app's
own `modules/mod-x`" from "a `modules/mod-x` the user put there by hand" — the
convention every AzerothCore user follows, at a path this app picks from a
catalog id it did not ask the user about.

Inside the clone rather than beside it for three reasons: `modules/` is scanned
by AzerothCore's CMake and a sibling of the module directories would be a new
kind of entry there; `git reset --hard` does not remove untracked files, so the
claim survives the very update path it authorises; and `remove()` deleting the
clone deletes the claim with it, with no second place to forget about. It joins
`include.sh` as the second file this engine writes into a clone.

The name itself is `git.CLONE_MARKER`, because `is_unmodified()` has to know it
too (T66) and `apply` imports `git`, not the other way round. This is the name
every OTHER use in the tree reads.
"""

_NOT_FOR_THE_CLIENT = shutil.ignore_patterns(".git", CLAIM_FILE)
"""What a `client` copy leaves in the clone: git's own directory, and the claim.

T65, and `Applier._client()` carries the measurement. Both names are this app's
or git's bookkeeping, neither is ever read by the game, and `.git`'s 0444 pack
files are what made the second install of a `src: "."` addon die.

A pattern list rather than a top-level name check, so a nested repository
inside somebody's addon is left behind too — it has the same read-only packs
and the same nothing to offer a WoW client.
"""

CLAIM_VERSION = 1
"""Bumped only for a change this version could not read. A reader that does not
recognise the version answers `UNKNOWN`, which refuses — never `UNCLAIMED`,
which would let a newer app's clone be treated as a stranger's.

NOT bumped for `client_files` (T67): the key is additive and every reader of an
older claim, which simply has no such key, gets the empty tuple and the
"no record" arm — which leaves the file alone. A bump would have made every
clone installed by an earlier build read `UNKNOWN`, i.e. unremovable."""


@dataclass(frozen=True)
class ClientCopy:
    """One file this app copied into the game client's `Data/`, and the bytes it copied.

    The receipt `remove()` needs in order to be allowed to delete anything from a
    folder full of the user's own game (T67). `path` is the destination as it was
    written, absolute and in the OS's own spelling; `sha256` is of the bytes that
    landed there, taken from the DESTINATION after the copy rather than from the
    source, so a copy that truncated is recorded as what is really on disk.

    `step` is the manifest step's `src`, and `_unclient()` DOES match on it: a
    step's receipts have to be found per step, because "this step has no record"
    is the sentence a user gets about a step whose files must be left alone, and
    it cannot be said by a lookup keyed on path alone. What identifies the FILE
    is still `path`; `step` only groups.
    """

    step: str
    path: str
    sha256: str
    aside: str = ""
    """Where the player's own file of that name was set aside, absolute; empty: none was.

    The owner's decision on the cold review of T262 ("set aside, put back"): a
    module's file that lands on a file of the player's with other bytes moves that
    file to `<name>` + `ASIDE_SUFFIX` first, and Remove puts it back. Written to
    the claim only when set, so a receipt without one reads as it always did.
    """

    kept: tuple[str, ...] = ()
    """The player's changed copies of this file kept aside by a later install, absolute.

    A reinstall over a file the player changed since keeps it under another aside
    name (`Applier._set_aside()`); `aside` stays their original, and Remove names
    each of these, never deletes one.
    """
    aside_unknown: bool = False
    """The claim held an `aside` this build cannot read: one may exist, nobody knows where.

    Kept as a receipt rather than dropped (the module's own file is still known),
    and Remove names the gap and looks beside the file for an aside of its name.
    """
    addon: str = ""
    """The add-on folder this file was copied into, for an OUTSIDE add-on (T613 PR-2).

    Empty for a `Data/` file. Set, the file is taken back by
    `Applier._take_back_addon_files()`'s rule and only inside
    `Interface/AddOns/<addon>/`. Written to the claim only when set; a claim
    entry whose `addon` is not one folder name is no receipt at all
    (`read_client_copies()`), so it is never read as a `Data/` file.
    """

    shipped: bool = False
    """A SHIPPED add-on's file (T613 review round 1): recorded so no other item takes it for
    its own, and never taken back, by Remove, Update or Uninstall."""
    folder: bool = False
    """Not a file: the player's own add-on folder of this name, set aside whole at `aside`
    when they said to replace it (T613 review round 1); put back when the name is free."""

    def as_json(self) -> dict[str, object]:
        out: dict[str, object] = {"step": self.step, "path": self.path, "sha256": self.sha256}
        if self.shipped:
            out["shipped"] = True
        if self.folder:
            out["folder"] = True
        if self.aside:
            out["aside"] = self.aside
        if self.kept:
            out["kept"] = list(self.kept)
        if self.aside_unknown:
            out["aside_unknown"] = True
        if self.addon:
            out["addon"] = self.addon
        return out


EARLIER_CONF_SUFFIX = ".yulon-earlier"
"""Appended to a module `.conf` a FIRST install found already there (T689): AzerothCore loads
module confs by their exact names, so the world never reads it, and its settings stay readable."""

ASIDE_SUFFIX = ".yulon-module-old"
"""Appended to the name of a player's file a module's client file takes the place of.

Not an `.MPQ` any more, so the game loads no archive under it, and a name of
Yu'lon's own, as `client_packs`' `.yulon-pack-old` is. `.1`, `.2`, ... follow when
that name is taken already.
"""


def sha256_of(path: Path) -> str:
    """The file's SHA-256, read in chunks. An MPQ is hundreds of megabytes."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_client_copies(clone: Path, *, item_id: str) -> tuple[ClientCopy, ...]:
    """The client-file receipts this app wrote into `clone`'s claim, or `()`.

    `()` for every doubt: no claim, a claim that will not parse, a claim of
    ANOTHER item, a `client_files` that is not a list, an entry that is not an
    object of three strings. Every one of those means "this app cannot show that
    it put that file there", and `remove()`'s rule is that it deletes nothing
    from the user's game client it cannot show it put there.

    Note what is NOT checked: `clone_id`. A claim written before the server
    folder was moved names the old location and reads `UNKNOWN` for ownership —
    but the client path inside it is still a path this app wrote, with the hash
    of the bytes it wrote, and the hash is what authorises the delete. Ownership
    of the clone is a separate question, asked separately, before this runs.
    """
    parsed = _parse_clone_claim(clone)
    if parsed is None or parsed.get("item_id") != item_id:
        return ()
    raw = parsed.get("client_files")
    if not isinstance(raw, list):
        return ()
    out: list[ClientCopy] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        step, path, digest = entry.get("step"), entry.get("path"), entry.get("sha256")
        if not (isinstance(step, str) and isinstance(path, str) and isinstance(digest, str)):
            continue
        # An `aside` or `kept` this build cannot read keeps the receipt: the module's
        # file is still known, and the gap is named at Remove (cold review of T262).
        aside, kept = entry.get("aside", ""), entry.get("kept", [])
        unknown = entry.get("aside_unknown") is True
        if not isinstance(aside, str):
            aside, unknown = "", True
        if not isinstance(kept, list) or not all(isinstance(k, str) for k in kept):
            kept, unknown = [], True
        addon = entry.get("addon", "")
        if "addon" in entry and not _one_folder_name(addon):
            # T613 PR-2: read as a `Data/` receipt it would be taken back by that
            # rule, wherever it points; an add-on receipt nobody can place is none.
            continue
        out.append(
            ClientCopy(
                step=step,
                path=path,
                sha256=digest,
                aside=aside,
                kept=tuple(kept),
                aside_unknown=unknown,
                addon=addon,
                shipped=entry.get("shipped") is True,
                folder=entry.get("folder") is True and bool(addon),
            )
        )
    return tuple(out)


def data_receipts(server_dir: Path) -> tuple[ClientCopy, ...]:
    """`client_receipts()` without the add-on ones: the files in the client's `Data/` (T613).

    What Make…'s "Also remove them from your original client" may offer: an add-on's
    files are not carried into a ready-to-play client by being removed from the original.
    """
    return tuple(copy for copy in client_receipts(server_dir) if not copy.addon)


FOLDER_ASIDE_SUFFIX = ".yulon-addon-old"
"""Appended to the player's own add-on folder an outside add-on of that name replaced.

No `.toc` inside it carries that name, so the game loads nothing from it.
"""


ADDON_ASIDES_FILE = ".yulon-addon-asides.json"
"""`<server>/` + this: every player's add-on folder an outside add-on set aside (re-review).

The clone's claim holds the same receipt, and Remove deletes the clone; a folder that
could not be put back then (its name taken, no client folder, other servers unreadable)
would have no record left. This file outlives the clone: a later Remove of the item puts
it back or names it again. A list of `{"item", "addon", "target", "aside"}`, atomic.
"""


PUT_FOLDERS_BACK_PRESS = "Put your add-on folders back"
"""The press another Yu'lon's refusal names while this one writes the asides note (T568)."""

_ADDON_ASIDES_LOCK = threading.RLock()
"""Serialises every read-change-write of `ADDON_ASIDES_FILE` in this process (round 3).

Two presses of one server in two processes are not covered here: that is T568's
server hold, which this branch does not carry yet (T613 ticket, combined-branch
follow-up)."""


def read_addon_asides(server_dir: Path) -> list[dict[str, str]]:
    """The noted asides of `server_dir`; `[]` for no file or one that will not read."""
    return _read_addon_asides_checked(server_dir)[0]


def _read_addon_asides_checked(server_dir: Path) -> tuple[list[dict[str, str]], list[str]]:
    """The noted asides, and one sentence per entry left out because it is not Yu'lon's shape.

    An entry's `addon` must be one folder name (`_one_folder_name`): the put-back
    renames onto `Interface/AddOns/<addon>`, and `/elsewhere/pfUI` or `../../pfUI`
    there is a path out of the client (round 3).
    """
    try:
        raw = json.loads((server_dir / ADDON_ASIDES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], []
    keys = ("item", "addon", "target", "aside")
    if not isinstance(raw, list):
        return [], []
    good: list[dict[str, str]] = []
    bad: list[str] = []
    for entry in raw:
        if not (isinstance(entry, dict) and all(isinstance(entry.get(k), str) for k in keys)):
            continue
        if not _one_folder_name(entry["addon"]):
            bad.append(
                f"{entry['aside']} (Yu'lon's note beside the server names the add-on folder "
                f"{entry['addon']!r} for it, which is not one folder in Interface/AddOns, so "
                "Yu'lon left it alone)"
            )
            continue
        good.append({k: entry[k] for k in keys})
    return good, bad


def unchecked_addon_aside_paths(server_dir: Path) -> list[str]:
    """Aside paths the note lists in entries the checked reader leaves out (round 4).

    For Uninstall's last words before the note is deleted with the server folder: a
    damaged entry's folder is still the player's. Only a path Yu'lon could have made
    is returned -- absolute and plain, in an `Interface/AddOns` folder, with Yu'lon's
    aside name -- so a damaged note cannot make the warning point anywhere else.
    """
    try:
        raw = json.loads((server_dir / ADDON_ASIDES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    checked = {_path_key(Path(e["aside"])) for e in read_addon_asides(server_dir)}
    found: list[str] = []
    for entry in raw:
        aside = entry.get("aside") if isinstance(entry, dict) else None
        if (
            isinstance(aside, str)
            and aside_path_could_be_ours(aside)
            and _path_key(Path(aside)) not in checked
            and aside not in found
        ):
            found.append(aside)
    return found


def aside_path_could_be_ours(aside: str) -> bool:
    """Whether `aside` is a place Yu'lon puts a player's folder: `<...>/Interface/AddOns/
    <name>.yulon-addon-old[.n]`, absolute and plain. What a warning may name (round 4)."""
    if not _plain_absolute(aside):
        return False
    path = Path(aside)
    return (
        path.parent.name.casefold() == "addons"
        and path.parent.parent.name.casefold() == "interface"
        and FOLDER_ASIDE_SUFFIX in path.name.casefold()
    )


def _add_addon_aside(server_dir: Path, entry: Mapping[str, str]) -> list[dict[str, str]]:
    """Note one more aside, under the lock; the entries as they were before, to undo with."""
    with _ADDON_ASIDES_LOCK:
        noted = read_addon_asides(server_dir)
        _write_addon_asides(server_dir, [*noted, dict(entry)])
        return noted


def _write_addon_asides(server_dir: Path, entries: Sequence[Mapping[str, str]]) -> None:
    """Write the noted asides whole, beside the real name and renamed over it; none: no file."""
    target = server_dir / ADDON_ASIDES_FILE
    if not entries:
        target.unlink(missing_ok=True)
        return
    fd, name = tempfile.mkstemp(dir=server_dir, prefix=ADDON_ASIDES_FILE + ".", suffix=".tmp")
    os.close(fd)
    tmp = Path(name)
    try:
        tmp.write_text(json.dumps(list(entries), indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def addon_only_problems(manifest: Manifest) -> list[str]:
    """What `manifest` carries besides client add-ons, in the player's words; empty: nothing."""
    carried: list[str] = []
    if manifest.type != "mod":
        carried.append(f"a {manifest.type} for the server")
    if manifest.sql:
        carried.append("database changes")
    if manifest.conf:
        carried.append("settings files")
    if manifest.deploy:
        carried.append("files for the server")
    if manifest.patches:
        carried.append("patches")
    if manifest.server_dbc:
        carried.append("server DBC files")
    if manifest.build.rebuild:
        carried.append("a rebuild")
    if manifest.folders:
        carried.append("server folders")
    if any(step.dest != "addons" for step in manifest.client):
        carried.append("game client files outside Interface/AddOns")
    return carried


def addon_only_refusal(manifest: Manifest) -> str:
    """Why the add-on route will not apply `manifest`, as a closed refusal; empty: it may."""
    carried = addon_only_problems(manifest)
    if not carried:
        return ""
    return (
        f"{manifest.name} is not only a client add-on: it carries {', '.join(carried)}, and "
        "Yu'lon's add-on route installs add-ons alone. Nothing was changed."
    )


def is_route_item(manifest: Manifest) -> bool:
    """Whether the add-on route made `manifest` (`Origin.addon`, T613 review round 1)."""
    return manifest.origin is not None and manifest.origin.addon


_NOT_IN_A_FOLDER_NAME = frozenset('<>:"/\\|?*')
"""What Windows refuses in a file or folder name; `:` also makes `D:x` drive-relative."""


def _one_folder_name(value: object) -> bool:
    """Whether `value` is one folder's name a game client on Windows can hold (T613 round 4).

    Non-empty, not `.`/`..`, no separator, no character Windows refuses (`D:pfUI` is a
    path relative to drive D, outside Interface/AddOns), no control character, not
    ending in a dot or a space, and no device name (`CON`, `COM1.x`).
    """
    from yulon.addon_layout import is_windows_device

    return (
        isinstance(value, str)
        and value not in ("", ".", "..")
        and not any(ch in _NOT_IN_A_FOLDER_NAME or ord(ch) < 0x20 for ch in value)
        and not value.endswith((".", " "))
        and not is_windows_device(value)
    )


def rebased(path: Path, client_dir: Path, origins: Sequence[Path]) -> Path:
    """A receipt's path moved from an original client folder onto `client_dir` (T181).

    Receipts are absolute: the file as it was written. One written into the
    player's own client before this server had a ready-to-play client names the
    original, and the ready-to-play client holds the same name (a hard link to
    the same file, or a copy of it). From then on the original is never written
    to for this server, so the receipt is acted on in `client_dir` instead. A
    path already in `client_dir`, or in none of `origins`, comes back unchanged.
    """
    if path.is_relative_to(client_dir):
        return path
    for origin in origins:
        if path.is_relative_to(origin):
            return client_dir / path.relative_to(origin)
    return path


def client_receipts(server_dir: Path) -> tuple[ClientCopy, ...]:
    """Every client-file receipt in the claims of this server's clones, every family (T181).

    A claim is written with the item's id (`write_clone_claim`), while the folder can keep
    the author's name (`Manifest.folder`), so the folder is turned back into its id through
    the one derivation (`id_for_folder()`, T861) rather than compared as itself.
    """
    found: list[ClientCopy] = []
    for folder in sorted(set(CLONE_DIRS.values())):
        for name in sorted(docker.clone_names(server_dir / folder)):
            found.extend(
                read_client_copies(server_dir / folder / name, item_id=id_for_folder(name))
            )
    return tuple(found)


def _copy_unshared(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> object:
    """`shutil.copy2`, except onto a hard-linked file, which gets a file of its own (T181).

    A ready-to-play client shares its `*.MPQ` files with the player's own client
    by hard link, and `copy2` opens an existing destination and writes into it:
    through a link that is a write into the original. So a linked destination is
    replaced instead, by a copy made beside it and renamed over the name.

    Raises:
        ApplyError: `dst` is a symlink or junction (`yulon.links`), which `copy2`
            would write through into the file it points to (T300). The install
            refuses one before copying (`Applier._refuse_links()`) and the client
            copy asks again per file (`Applier._link_on_the_way()`); this is the
            last look at the file itself, for any other caller.
    """
    try:
        st = os.lstat(dst)
    except FileNotFoundError:
        return shutil.copy2(src, dst)
    if links.stat_is_link(st):
        raise ApplyError(
            f"{dst} is a link to another file, so the module's file was not copied onto it: "
            "that would have changed the file it points to."
        )
    if not stat.S_ISREG(st.st_mode) or st.st_nlink < 2:
        return shutil.copy2(src, dst)
    target = Path(dst)
    tmp = target.with_name(target.name + ".yulon-new")
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dst


def _plan_onto(src: Path, target: Path) -> list[tuple[Path, Path]]:
    """`(source file, destination)` for every file a copy of `src` into `target` writes.

    Reads only: the names each destination folder already holds, so every folder
    and file lands on the name the client has in any case (`client_names.match()`,
    exact spelling first) and takes the source's spelling only when nothing is
    there (T262). Every name planned joins its folder's listing, so two source
    names that differ only in case land on one name. A destination folder that
    is not there yet holds nothing. `_NOT_FOR_THE_CLIENT` stays in the clone, as
    `copytree`'s `ignore` left it; the source is walked in name order.

    **Never through a link in the source** (T530, `links.walk()`): a link in the
    module's checkout, a folder or a file, plans nothing, neither itself nor what
    is behind it, so a repository's `home -> /home/<user>` or `up -> ..` hands the
    client nothing from outside and no loop. An install refuses such a link before
    this plans the copy (`Applier._refuse_checkout_links()`); a remove plans its
    asides from this and so never reads through one either.

    Raises:
        OSError: a destination folder that is there could not be listed.
    """
    pairs: list[tuple[Path, Path]] = []
    into = {src: target}
    for folder, dirs, files, _linked in links.walk(src):
        here = Path(folder)
        dest = into.pop(here)
        names = os.listdir(dest) if dest.is_dir() else []
        ignored = _NOT_FOR_THE_CLIENT(folder, [*dirs, *files])
        dirs[:] = sorted(name for name in dirs if name not in ignored)
        for name in dirs:
            onto = client_names.match(names, name) or name
            names.append(onto)  # a twin later in the source lands on it too
            into[here / name] = dest / onto
        for name in sorted(name for name in files if name not in ignored):
            onto = client_names.match(names, name) or name
            names.append(onto)
            pairs.append((here / name, dest / onto))
    return pairs


_GLOB_OR_FIELD = frozenset("*?[{")


def _checkout_paths(
    manifest: Manifest, action: When, vals: Mapping[str, str]
) -> list[tuple[str, bool, bool]]:
    """`(path, client copy?, whole tree?)` for everything `action` reads or writes in the checkout.

    `install` runs every copy and the install- and configure-time SQL and
    patches (`_whens`); `configure` its own SQL, patches and conf templates;
    `remove` its own SQL and patches. Not `remove`'s deploy sources: `_undeploy()`
    lists only a source folder's own names, and one that is a link it reports and
    leaves (cold review MUST 1: refusing them here left a module that an Update
    had given a link neither installable nor removable).

    A SQL path is rendered with `vals` first, as `_sql()` renders it, so a
    `{key}` is looked at as the name it becomes (`Hearthstone_{cooldown}.sql`,
    cold review SHOULD 2; a value holding a folder or a glob, Codex review of
    05abfc0f). One that cannot be rendered is cut at its first `{`. A glob is cut
    to the fixed folder in front of it; a glob only in the file name (`*.sql`)
    matches only that folder's own entries, and only they are looked at (`False`),
    while a glob folder (`**`) has everything under the fixed folder looked at,
    `.git` too, as `Path.glob()` reaches it. `True` in the second place marks a
    client source, whose copy leaves `.git` and the claim behind
    (`_NOT_FOR_THE_CLIENT`).
    """

    def rendered(template: str) -> str:
        try:
            return _render(template, vals, "sql path")
        except (ApplyError, ValueError, IndexError):
            return template

    whens = _whens(action)
    named: list[tuple[str, bool]] = []
    if action == "install":
        named += [(step.src, False) for step in manifest.deploy]
        named += [(step.src, True) for step in manifest.client]
        named += [(step.src, False) for step in manifest.server_dbc]
    if action in ("install", "configure"):
        named += [(conf.template, False) for conf in manifest.conf if conf.template is not None]
    for sql in manifest.sql:
        if sql.when in whens:
            named += [(rendered(name), False) for name in (sql.path, *sql.then) if name]
    named += [(p.file, False) for p in manifest.patches if p.in_clone and p.when in whens]
    out: list[tuple[str, bool, bool]] = []
    for rel, client in named:
        parts = PurePosixPath(rel.replace("\\", "/")).parts
        fixed: list[str] = []
        for part in parts:
            if _GLOB_OR_FIELD & set(part):
                break
            fixed.append(part)
        only_its_folder = len(fixed) == len(parts) - 1 and "{" not in parts[-1]
        out.append(("/".join(fixed) or ".", client, not only_its_folder))
    return out


def _checkout_link(
    clone: Path, rel: str, *, whole_tree: bool, ignore: bool = False, top: bool = False
) -> Path | None:
    """The first link met on the way from `clone` to `clone/rel`, or under it; `None` if none.

    Never follows one (`links.is_link()`, which knows a Windows junction). With
    `whole_tree`, a folder at `rel` is walked to the bottom (`links.walk()`), in
    name order, outermost first; with `top` too, only its own entries are looked
    at. `ignore` leaves out what a client copy leaves (`_NOT_FOR_THE_CLIENT`) at
    every level. A path that is not there has no link.
    """
    here = clone
    for part in PurePosixPath(rel.replace("\\", "/")).parts:
        if part in ("", "."):
            continue
        here = here / part
        if links.is_link(here):
            return here
    if not whole_tree or not here.is_dir():
        return None
    for folder, dirs, files, linked in links.walk(here):
        left = _NOT_FOR_THE_CLIENT(folder, [*dirs, *files, *linked]) if ignore else set()
        dirs[:] = [] if top else [name for name in dirs if name not in left]
        found = sorted(name for name in linked if name not in left)
        if found:
            return Path(folder) / found[0]
    return None


def _stop_at_links(manifest: Manifest, clone: Path) -> Callable[[str, list[str]], set[str]]:
    """A `copytree` `ignore` that raises at the first link in a folder it copies (T530)."""

    def ignore(folder: str, names: list[str]) -> set[str]:
        # The folder itself too: `copytree` lists a child folder by its path after
        # the parent's look, so one swapped for a link in between is caught here,
        # before anything listed in it is copied.
        if links.is_link(folder):
            raise ApplyError(_checkout_link_said(manifest.id, clone, Path(folder), None))
        for name in sorted(names):
            path = Path(folder) / name
            if links.is_link(path):
                raise ApplyError(_checkout_link_said(manifest.id, clone, path, None))
        return set()

    return ignore


def _look_again(clone: Path, rel: str, *, whole_tree: bool = False) -> None:
    """Stop a step about to use `clone/rel` if a link is on the way to it now, or under it (T530).

    The belt to `Applier._refuse_checkout_links()`, asked by each step right before
    it reads or writes in the checkout: a link made after that look, while a
    database was started or a deploy ran, is not gone through either. The
    checkout's folder is named after the module (`clone_dir()`).

    Raises:
        ApplyError: naming the link; the steps before this one stay done.
    """
    link = _checkout_link(clone, rel, whole_tree=whole_tree)
    if link is not None:
        raise ApplyError(_checkout_link_said(clone.name, clone, link, None))


def _checkout_link_said(item: str, clone: Path, link: Path, action: When | None) -> str:
    """The refusal for a link in `item`'s checkout: which, where it points, what was kept.

    `action` `None` is a step that found the link after others ran (`_look_again()`).
    """
    rel = link.relative_to(clone).as_posix() if link.is_relative_to(clone) else str(link)
    try:
        target = os.readlink(link)
    except (OSError, ValueError):
        where = "somewhere Yu'lon could not read"
    else:
        # Only for the sentence, never for the decision: a link is refused either way.
        # A junction's target reads `\\?\C:\...` on Windows; another drive is outside.
        lands = os.path.normpath(
            os.path.join(os.path.dirname(link), target.removeprefix("\\\\?\\"))
        )
        root = os.path.normpath(clone)
        try:
            inside = os.path.commonpath([lands, root]) == root
        except ValueError:
            inside = False
        place = "inside" if inside else "outside"
        where = f"{target}, {place} the module's own files"
    done = {
        "install": f"Nothing of {item} was deployed, run or put into your game client.",
        "configure": f"Nothing of {item} was changed.",
        "remove": f"Nothing of {item} was removed.",
        None: "It became a link after the install began; the steps before this one stay done.",
    }[action]
    return (
        f"{item}: {rel} in the module's files is a link to {where}. Yu'lon does not read "
        f"or copy anything of a module through a link, so it stopped before using it. "
        f"{done} The module's author can replace the link with the file or folder it "
        f"points to."
    )


def _copy_onto(
    src: Path,
    target: Path,
    place: Callable[[Path, Path], object] = _copy_unshared,
    check: Callable[[Path, bool], None] | None = None,
) -> list[Path]:
    """Copy the tree at `src` into `target` as `_plan_onto()` plans it; the names written.

    `shutil.copytree(dirs_exist_ok=True)` made every folder and file under the
    source's spelling, so on a disk that tells cases apart a keg's `enUS/` landed
    beside the client's `enus/` and its `patch-4.MPQ` beside `PATCH-4.MPQ`: two
    archives of one name to the game, which runs under Wine and ignores case, and
    a receipt for the new one only (T262).

    Copies go through `place`, `_copy_unshared()` unless the caller sets a file of
    the player's aside first (`Applier._placer()`), so a hard-linked archive is
    replaced, never written through. One name per file, of what is there last.
    `check(path, is_file)`, when given, is asked before the target folder and each
    file's folder are made and before the file is written, and raises to stop the
    copy (`Applier._link_on_the_way()`, T300).

    Raises:
        OSError: a folder could not be made or listed, or a file not copied. What
            was written before it stays, as with `copytree`.
    """
    if check is not None:
        check(target, False)
    target.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for source, dest in _plan_onto(src, target):
        if check is not None:
            check(dest, True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        place(source, dest)
        if dest not in written:
            written.append(dest)
    return written


def _aside_names(dest: Path) -> list[Path]:
    """The aside files of `dest` beside it: `<name>.yulon-module-old` and its numbered ones.

    Matched whatever the case of `<name>`, the exact suffix first. A folder that
    cannot be listed has none.
    """
    try:
        names = os.listdir(dest.parent)
    except OSError:
        return []
    stem = (dest.name + ASIDE_SUFFIX).casefold()
    found = [
        name
        for name in names
        if name.casefold() == stem
        or (name.casefold().startswith(stem + ".") and name[len(stem) + 1 :].isdigit())
    ]
    return [dest.parent / name for name in sorted(found, key=lambda n: (len(n), n))]


COMPLETED_KEY = "install_completed"
"""The claim's key for "every step of `install()` ran", written by `install()` twice.

`False` when the claim goes in, right after the clone or the copy; `True` from
the LAST thing `install()` does. Between those two writes the folder exists and
the install has not finished, which is the state T68 is about: the T7 direct-SQL
guard refuses while the world runs, the clone is already at `modules/<id>`, and
the row read `Remove` with no Install left to press.

**Additive, and deliberately NOT a `CLAIM_VERSION` bump.** A bump makes every
older claim unreadable, which answers `UNKNOWN`, which refuses both install and
remove — a permanent lockout on every clone an older build made, for a key that
says nothing about ownership. So the version stays 1 and this key is read as a
three-state: `False` is this build saying the install stopped, `True` is this
build saying it finished, and ABSENT is a claim written before this key existed.

Absent counts as finished (`clone_install_unfinished()` answers False), and that
is the only reading that cannot make things worse. Older builds wrote the claim
in the same place this one does — immediately after the clone and before
`_deploy`/`_sql`/`_conf`/`_client`/`_dbc` — so an older half-install and an
older whole install leave byte-identical claims and nothing on disk tells them
apart. Reading absent as UNFINISHED would therefore flip every module installed
by every previous build back to an Install button; reading it as finished leaves
those rows exactly as they are today.
"""


def read_clone_claim(clone: Path, *, item_id: str) -> Ownership:
    """Did THIS app clone THIS item into THIS folder? The three-answer version.

    Deliberately a copy of `catalog.native.read_claim()`'s SHAPE and none of its
    contents, because the two claims prove different things. There, one record
    covers a whole server install and the clone stages corroborate it against
    `git remote get-url origin`, since the record says nothing about any
    particular sub-checkout. Here the record is per-clone: it is inside the very
    directory in question and names the item whose catalog id chose the path, so
    it is the corroboration rather than something needing it.

    `UNKNOWN` for a file that will not open, will not parse, is not an object,
    carries a version this code does not know, or names another folder or
    another item. All of those are "there is something here and this app cannot
    read it as its own", and the native engine paid for treating that as absent:
    a corrupt state file made it MORE confident than a missing one, and
    `git reset --hard` ran over a user's checkout. Not repeated here.

    The identity is `composegen.install_id()` over the clone's own path — the
    same normalisation (absolute, forward slashes, case-folded on Windows) the
    install engine uses on a server dir — so a COPIED server folder carries
    claims that describe directories somewhere else, and answers `UNKNOWN`
    rather than authorising a reset inside the copy.
    """
    if not (clone / CLAIM_FILE).is_file():
        return Ownership.UNCLAIMED
    parsed = _parse_clone_claim(clone)
    if parsed is None:
        return Ownership.UNKNOWN
    if parsed.get("item_id") != item_id or parsed.get("clone_id") != composegen.install_id(clone):
        return Ownership.UNKNOWN
    return Ownership.OWNED


def _parse_clone_claim(clone: Path) -> dict[str, object] | None:
    """The claim file's object, or `None` if there is nothing usable at that name.

    Split out of `read_clone_claim()` because two questions are asked of the same
    file and only one of them is ownership. The other is
    `claim_written_by_this_app()`'s: not "is this folder mine?" but "is this a
    record THIS app wrote, that has stopped matching the folder it is in?"

    The absent/unreadable distinction stays with the CALLER, which is where it
    has to be: `read_clone_claim()` answers `UNCLAIMED` for a missing file and
    `UNKNOWN` for an unreadable one, and collapsing those two is the native
    engine's 2026-08-31 bug (`native.read_claim()`).
    """
    path = clone / CLAIM_FILE
    if not path.is_file():
        return None
    try:
        with path.open(encoding="utf-8") as fh:
            parsed = json.load(fh)
    except (OSError, ValueError) as exc:
        logger.warning(f"{path} could not be read, so this folder is not treated as ours: {exc}")
        return None
    if not isinstance(parsed, dict) or parsed.get("version") != CLAIM_VERSION:
        return None
    return parsed


def claim_written_by_this_app(clone: Path, *, item_id: str) -> bool:
    """A claim that parses, is this version's, names THIS item — and another folder.

    Strictly weaker than `Ownership.OWNED`: everything matches except the one
    field that says WHERE the clone was when it was written. Only `remove()`
    acts on it, and `Applier._require_own_clone()` argues why.

    `clone_id` must be a string that simply differs. A record with the key
    missing or of the wrong type is malformed, not relocated, and stays
    `UNKNOWN` — the point of this predicate is that it recognises this app's own
    handwriting, not that it is lenient.
    """
    parsed = _parse_clone_claim(clone)
    if parsed is None:
        return False
    return (
        parsed.get("item_id") == item_id
        and isinstance(parsed.get("clone_id"), str)
        and parsed.get("clone_id") != composegen.install_id(clone)
    )


def clone_install_completed(clone: Path, *, item_id: str) -> bool | None:
    """Did THIS app's install of `item_id` into `clone` finish? Three answers (T68).

    `None` is "this app has no claim of its own here" — no file, an unreadable
    one, another app's, another item's, another folder's — and it is neither of
    the other two: there is no install of ours to have finished or not.

    `True` for a claim of ours whose `COMPLETED_KEY` is anything but the boolean
    `False`, which deliberately includes ABSENT (an older build's claim, see
    `COMPLETED_KEY`) and anything malformed. `False` only for the exact boolean
    this app writes. The asymmetry is the direction that cannot make things
    worse: `False` is what puts an Install button back on a row whose folder is
    on disk, so only this app's own handwriting may produce it.
    """
    if read_clone_claim(clone, item_id=item_id) is not Ownership.OWNED:
        return None
    parsed = _parse_clone_claim(clone)
    if parsed is None:
        return None
    return parsed.get(COMPLETED_KEY) is not False


RELEASE_KEY = "release"
"""The claim key naming the release tag an install checked out (T126)."""


def clone_release(clone: Path, *, item_id: str) -> str:
    """The release tag THIS app's install of `item_id` checked out, or `""` (T126).

    `""` for everything that is not our own claim naming one: no claim, somebody
    else's, a module that follows its branch, a claim written before T126.
    """
    if read_clone_claim(clone, item_id=item_id) is not Ownership.OWNED:
        return ""
    parsed = _parse_clone_claim(clone)
    said = parsed.get(RELEASE_KEY) if parsed is not None else None
    return said if isinstance(said, str) else ""


def clone_install_unfinished(clone: Path, *, item_id: str) -> bool:
    """Does THIS app's claim in `clone` say the install stopped before it finished? (T68)

    The one state `clone_install_completed()` answers `False` for, under the
    name the Modules tab asks the question in. `None` — no claim of ours — is
    not unfinished: a row offering Install for a folder this app did not make
    is a press `_require_own_clone()` refuses, and the tab must not offer it.
    """
    return clone_install_completed(clone, item_id=item_id) is False


def unfinished_clones(server_dir: Path) -> dict[str, frozenset[str]]:
    """Which clones per family have a claim saying their install never finished (T68).

    Shaped like `installed_clones()` and read the same way, one folder per
    family, so the Modules tab can ask the two questions side by side and key
    both answers by `(family, id)`. A name here is always a name there: this
    walks the same directories, and every id it returns is one `installed_clones
    ()` listed.

    **The answer is IDS, not folder names (T861).** A clone folder can keep the
    author's spelling (`mod-twow-QOL-followers/`) while the item's id is the
    lower-case slug, and the caller keys both questions by `(family, id)`; so the
    folder is read as `id_for_folder(name)`, which is the claim's own `item_id` and
    the id the panel asks with. Without that the claim of every capitals item read
    as another item's, and the row offered Remove for an install that never
    finished.

    A claim that names a different item is still a folder some other install put
    here under a name this one uses, and it answers False rather than offering a
    press.

    Costs one small JSON read per clone on top of the directory listing, paid on
    every reload beside `installed_clones()`. That is the same order of work as
    the listing itself and nothing like `module_updates()`' fetch per checkout,
    which is why it rides with the cheap half.
    """
    return {
        str(kind): frozenset(
            id_for_folder(name)
            for name in docker.clone_names(server_dir / folder)
            if clone_install_unfinished(server_dir / folder / name, item_id=id_for_folder(name))
        )
        for kind, folder in CLONE_DIRS.items()
    }


def server_dir_claim(server_dir: Path) -> Ownership:
    """Did THIS app create THIS server directory? The install engine's own record.

    Evidence from OUTSIDE any module clone, which is what makes it worth asking
    at all: `.yulon-install.json` sits at the server dir, is written only by
    `catalog.native`'s staged installer, and records the `install_id()` of the
    directory it was written in. A user hand-installing a module into their own
    AzerothCore tree cannot produce one, and a COPIED server folder carries one
    that names the original's path — so this answers `UNKNOWN` there for the same
    reason `read_clone_claim()` does.

    The `install_id` comparison is done here rather than left to
    `native.read_claim()`, which only says whether the file parsed:
    `StagedInstaller.claimed_this_folder()` checks the identity against the state
    the guard already validated, and this caller has no such state to check
    against — only the folder.

    `valid=()` because the stage names are the install engine's business and the
    only field read here is the identity; an unknown stage name being dropped
    from `completed` cannot change that answer.

    `catalog.native` is imported INSIDE this function, and it is the only thing
    in this module that wants it. Naming it at module scope would make the
    game-agnostic apply engine — imported by `networking`, `accounts`,
    `maintenance`, `repair` and the UI — drag the whole native install engine
    (docker, the staged installer, threads and queues) in behind it, for one
    JSON file at the server dir. It is not a cycle today; it is a dependency
    nobody asking `Applier` to run some SQL should have to load. `Applier`
    takes this as a seam, so the production default is the only caller.
    """
    from yulon.catalog import native

    claim = native.read_claim(server_dir, valid=())
    state = claim.state
    if state is None:
        return claim.ownership
    if state.install_id != composegen.install_id(server_dir):
        return Ownership.UNKNOWN
    return Ownership.OWNED


_SERVER_DIR_CLAIM: Callable[[Path], Ownership] = server_dir_claim
"""`server_dir_claim()` under a name that `Applier.__init__`'s parameter cannot shadow.

The seam is called `server_dir_claim` because that is the question it answers,
and inside that signature the name is the parameter. This is how the default
still reaches the function."""


def _cannot_write(exc: OSError, fallback: Path) -> str:
    """A refused write in a plain sentence: the folder, and what to do (U-7).

    The raw `[Errno 13] Permission denied: '<file>'` named a file, not a remedy.
    Anything that is not a refusal keeps its own text, so a full disk is not
    called a permission problem.
    """
    if not isinstance(exc, PermissionError):
        return f"({exc})"
    where = Path(str(exc.filename)).parent if exc.filename else fallback
    return (
        f"(Yu'lon cannot write to {where}; give your user write access to that folder, "
        "then install again)"
    )


def write_clone_claim(
    clone: Path,
    *,
    item_id: str,
    url: str,
    completed: bool = False,
    client_files: Sequence[ClientCopy] = (),
    release: str = "",
) -> None:
    """Record that this app put `item_id`'s clone here. Raises `OSError` if it cannot.

    `url` is written for a human reading the file; it is never what ownership is
    decided on, because a URL is what everybody with the same catalog entry has.

    `completed` is `COMPLETED_KEY`'s value and defaults to the honest answer at
    the moment a claim is first written for a NEW clone: the folder is filled and
    none of the install's remaining steps has run. `install()` writes it again
    with `True` once they all have.

    **EVERY call writes the WHOLE record, so a key this call does not carry is a
    key the claim loses.** That is the atomic-rename argument below — a
    read-modify-write would give a torn claim a second chance to exist — and it
    is the one thing a caller adding a field here has to know. It is why
    `install()` reads the claim's current `completed` BEFORE the clone and hands
    it back to the first write (a re-install that fails mid-way must not demote
    a module that was finished), and why the SECOND write is a single call in
    `_finish_claim()` rather than one call per fact: two writes, each carrying
    its own key and defaulting the other's, would leave whichever ran first
    erased. A new fact belongs in this signature as another keyword with a
    default, and in `_finish_claim()`'s one call — not in a write of its own.

    **Written somewhere else in the same directory and then renamed over the
    real name, never straight into it.** A plain write opens `CLAIM_FILE` for
    truncation and then fills it, so a full disk, a killed process or a lost
    power cable at the wrong instant leaves a HALF file at that name — and a
    half file is the worst of the three possible states. It does not parse; a
    claim that does not parse reads `UNKNOWN`; `UNKNOWN` refuses every caller;
    and `remove()`'s relocation licence needs a claim that PARSES, so it refuses
    too. The user is then left with a module this app installed, that this app
    will not uninstall, and no route back that does not involve finding and
    deleting a dotfile by hand. That is a permanent lockout caused entirely by
    metadata this app alone writes and reads.

    `os.replace()` of a fully written file is atomic on POSIX and on Windows, so
    a reader sees the old claim or the new one and never a fraction of either.
    The temporary file has to be in the SAME directory — a rename across
    filesystems is a copy, which is exactly the tearing being avoided — and the
    clone directory is where it goes. It is cleaned up on failure so a refusal
    never leaves debris inside a checkout `git status` will report on.

    `client_files` are T67's receipts for what went into the user's game client.
    They are written by a SECOND call, after the client copy has happened, over
    the claim the install already wrote — the claim has to exist from the moment
    the clone does (a killed install leaves a folder this app must still
    recognise), and the receipts cannot exist until the bytes have landed. The
    two orders of failure both fail safe: a claim with no receipts leaves the
    client file alone, and there is no state in which a receipt exists for a copy
    that did not happen.
    """
    payload: dict[str, object] = {
        "version": CLAIM_VERSION,
        "item_id": item_id,
        "clone_id": composegen.install_id(clone),
        "url": url,
        COMPLETED_KEY: completed,
    }
    if client_files:
        payload["client_files"] = [copy.as_json() for copy in client_files]
    if release:
        # T126: the release tag an install of a `follow: releases` source
        # checked out. Only when there is one, so every other claim is byte
        # for byte what it was.
        payload[RELEASE_KEY] = release
    fd, name = tempfile.mkstemp(dir=clone, prefix=CLAIM_FILE + ".", suffix=".tmp")
    os.close(fd)
    tmp = Path(name)
    try:
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        # On disk before the rename, and the rename on disk after it: since T262 this
        # record is written BEFORE a player's file is moved, and a power cut must not
        # leave the file moved and the record still in the page cache.
        _fsync_file(tmp)
        os.replace(tmp, clone / CLAIM_FILE)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    _fsync_folder(clone)


def _fsync_file(path: Path) -> None:
    """Flush a file Yu'lon just wrote to disk. Raises OSError, as the write would have."""
    fd = os.open(path, os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_folder(folder: Path) -> None:
    """Flush a folder's entries (a rename into it) to disk; POSIX only, best effort.

    Windows has no folder handle to flush this way, and NTFS journals the rename.
    """
    if os.name == "nt":
        return
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


_CLIENT_NAMES: dict[str, tuple[str, ...]] = {
    "mysql": ("mysql", "mariadb"),
    "mysqldump": ("mysqldump", "mariadb-dump"),
}
"""Every name each tool may have inside the database container, AzerothCore's first.

The order is the order the container is asked in, and it is only a guess. A
caller that knows which client this game's image ships passes it, and
`_candidates()` moves that spelling to the front — see `_DECLARED_SPELLINGS`."""

_DECLARED_SPELLINGS: dict[str, dict[str, str]] = {
    "mysql": {"mysql": "mysql", "mariadb": "mariadb"},
    "mysqldump": {"mysql": "mysqldump", "mariadb": "mariadb-dump"},
}
"""How each declared `install.native.db.client` spells each tool.

The catalog's `DbFacts.client` is one of `mysql` / `mariadb` and names the
FAMILY, not a binary: the dump tool of the `mariadb` family is `mariadb-dump`,
not `mariadb`. This table is where that translation lives, so no caller has to
know that `mysqldump` and `mariadb-dump` are the pair.

A `tool` or a `client` this table does not know leaves `_CLIENT_NAMES`' order
untouched rather than inventing a name."""

_client_cache: dict[tuple[str, str, str], str] = {}
"""Resolved names, keyed by container, tool AND declared client.

The client is in the key because it decides the ORDER the container is asked
in, and the order decides the answer for an image that ships both spellings
(`command -v a || command -v b` short-circuits on the first that exists)."""


def _candidates(tool: str, client: str | None) -> tuple[str, ...]:
    """Every spelling of `tool`, with the one this game's entry declares first.

    The declared spelling is put in FRONT of the others rather than used
    instead of them, which is the whole difference between reading the catalog
    and trusting it: an image that has been rebuilt, or an entry whose `client`
    was written from the image tag rather than from the image, still resolves
    to the binary that is actually in the container. What the declaration buys
    is the case where nobody can be asked — see `mysql_client()`'s fallback.
    """
    names = _CLIENT_NAMES.get(tool, (tool,))
    declared = _DECLARED_SPELLINGS.get(tool, {}).get(client or "")
    if declared is None or declared not in names:
        return names
    return (declared, *(name for name in names if name != declared))


def mysql_client(db_container: str, tool: str = "mysql", *, client: str | None = None) -> str:
    """The name `db_container` actually answers to for `tool`.

    `client` is the catalog's `install.native.db.client` for this game, or None
    from a caller that does not hold an entry. It changes two things and
    nothing else: which spelling is tried first, and — the reason 7.9 asks for
    it — which one is used when the container cannot be asked at all. Left to
    the guess, that fallback is `mysql`, and a CMaNGOS install on `mariadb:11`
    has no such binary, so every statement afterwards died with `executable
    file not found` rather than with a database error.

    **`mariadb:11` ships neither `mysql` nor `mysqldump`.** MariaDB deprecated
    the `mysql*` symlinks and removed them in 11, leaving only `mariadb` and
    `mariadb-dump`. wow-tbc and wow-vanilla run `mariadb:11`, so every statement
    this app sent them died before it reached a database; wow-tortoise pins
    `mariadb:10.6`, which still has the symlinks, which is why it worked and
    hid this (measured on a live TBC server, 2026-08-26).

    Asked of the container rather than derived from the image tag: the tag is
    not visible from here, images get rebuilt, and `command -v` is the same
    question the shell would ask. The answer is cached per container because it
    cannot change without the container being replaced.

    Falls back to the first candidate when the probe cannot run at all, so a
    daemon hiccup produces the same failure it always did rather than a new one.
    """
    key = (db_container, tool, client or "")
    cached = _client_cache.get(key)
    if cached is not None:
        return cached
    candidates = _candidates(tool, client)
    resolved = _probe_client(db_container, candidates)
    if resolved is None:
        return candidates[0]
    if resolved != candidates[0]:
        logger.info(f"{db_container} has no `{tool}`; using `{resolved}`")
    _client_cache[key] = resolved
    return resolved


def _probe_client(db_container: str, candidates: tuple[str, ...]) -> str | None:
    """Ask the container which of `candidates` it has, or None if it cannot say.

    Its own function so tests can answer for it without also intercepting the
    statements under test — every caller here runs `docker exec`, and a probe
    sharing that seam would show up in argv assertions that are about SQL.
    """
    program = platform.docker_program()
    if program is None:
        return None
    probe = " || ".join(f"command -v {name}" for name in candidates)
    try:
        proc = subprocess.run(
            [program, "exec", db_container, "sh", "-c", probe],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            # `os.environ`, not a bare `child_env()`: the calls this probe is
            # resolving for run with the process environment, so DOCKER_HOST and
            # friends must reach the probe too. Without it the probe talks to a
            # different daemon than the statements do, silently answers "no
            # mariadb here", and every statement then names a binary the real
            # container does not have.
            env=runner.child_env(platform.docker_env() or dict(os.environ)),
            creationflags=runner.creationflags(),
            timeout=_CLIENT_PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        # WARNING, not DEBUG: falling back is a guess, and when the guess is
        # wrong every statement afterwards fails with "executable file not
        # found" — a failure that reads like a broken database rather than an
        # unanswered question.
        logger.warning(f"could not ask {db_container} which client it has: {exc}")
        return None
    found = proc.stdout.strip().splitlines()
    if proc.returncode != 0 or not found:
        return None
    return found[0].rsplit("/", 1)[-1]


RootPassword = str | Callable[[], str]
"""A database root password, or how to read it the first time it is needed (T133).

The callable is a server inside a WSL distro whose password is GENERATED into
its folder (`.db_password`): reading that file while the distro is stopped
starts it, and a tab is built for every remembered install when the app opens.
Nothing needs the password until something talks to the database, which starts
the distro anyway -- so it is read then. `mysql_env()` is where it is revealed.
"""


def mysql_env(root_password: RootPassword, wsl_distro: str | None = None) -> dict[str, str]:
    """This process's environment plus `MYSQL_PWD`, so the password never enters argv.

    `docker exec -e MYSQL_PWD` (no `=value`) forwards the variable from OUR
    environment into the container, where the client reads it instead of
    prompting. `-p<password>` would put the secret in a command line every local
    process can read (`ps`, Task Manager, `/proc/<pid>/cmdline`).

    Module-level rather than a `DockerSql` method because `maintenance.py` runs
    `mysqldump`, not `mysql`, and so cannot reuse `DockerSql` itself — but the
    one rule that must never be re-derived is how the password is handed over
    (style-guide §4). `wsl_distro` is part of that rule now: a variable set here
    does NOT reach a process inside a distro unless `WSLENV` names it, so both
    callers get the crossing right by using this rather than by remembering.
    A `RootPassword` that is a reader is read here, at the first use (T133).
    """
    if callable(root_password):
        root_password = root_password()
    if wsl_distro is not None:
        # Crossing into a distro, the variable does not follow just because it
        # is set here - measured, it arrives EMPTY, and mysql then reports an
        # authentication failure against a perfectly healthy database.
        # `wsl_env()` names it in WSLENV, which is what carries it across.
        return platform.wsl_env({"MYSQL_PWD": root_password})
    return platform.docker_env({"MYSQL_PWD": root_password}) or {
        **os.environ,
        "MYSQL_PWD": root_password,
    }


# ------------------------------------------------------------------- seams


class SqlRunner(Protocol):
    """Run SQL against one of the server's databases."""

    def run_file(self, db: Db, path: Path) -> None: ...

    def run_statement(self, db: Db, statement: str) -> None: ...


class SqlBackup(Protocol):
    """A backup taken before an item's database changes, and its name afterwards (T596, E2).

    `before()` is asked once per press, after the database is up and before the
    first statement, with the databases the press will write. It returns the
    report's line naming what it wrote, or None when this item takes no backup
    (a shipped mod with an undo of its own). Raising refuses the press with
    nothing sent.

    `named()` is asked by Remove, which keeps an item's database changes: the
    sentence naming the backup taken before them, or None.
    """

    def before(self, manifest: Manifest, dbs: tuple[Db, ...]) -> str | None: ...

    def named(self, manifest: Manifest) -> str | None: ...


class DbcCopier(Protocol):
    """Copy DBC files from a host directory into the server's `data/dbc/` volume."""

    def copy_dbc_dir(self, src: Path) -> None: ...


class FolderCopier(Protocol):
    """Put the folder at `src` at `dest`, replacing whatever is at `dest`.

    The second way to fill `modules/<id>`, beside `Git.clone`, and a seam for
    the reason `Git` is one: what it does reaches outside the process, and the
    engine's own tests must be able to state what it was handed without a real
    tree on disk. It is deliberately NOT a `Git` variant — a path is not a clone
    URL, and routing a copy through `CloneSpec` would drag the HTTP/1.1 and
    `core.autocrlf` pins, the container mount logic and a `file://` URL into a
    job that is a directory copy.

    Two obligations the implementation carries and this engine does not check:
    the destination is REPLACED rather than merged into (a copy is a snapshot of
    the folder, not a union with an older one), and no `.git` is carried across
    (a copy has no upstream, and a half-copied one would answer `remote_url()`
    with a repository this install has nothing to do with). Raising `OSError` is
    how it reports failure; `Applier._copy_folder()` turns that into the
    applier's own vocabulary.
    """

    def __call__(self, src: Path, dest: Path) -> None: ...


@dataclass(frozen=True)
class FolderSource:
    """A folder to copy in, and the copier that will do it.

    The two travel together because neither is usable alone: a path with no
    copier is an install that silently puts nothing anywhere, and the engine
    must not be able to be handed one. `install(folder=...)` is therefore all or
    nothing, and the dataclass is what makes that true at the call site rather
    than in a runtime check.
    """

    path: Path
    copier: FolderCopier


Completer = Callable[[Manifest, Path], Manifest]
"""Finish a manifest from the content that is now at its clone path.

A manifest DERIVED from a link or a folder — rather than shipped — knows its
id, its name and its type, and cannot know one thing more until the content is
on disk: which `conf/*.conf.dist` to activate, which `data/sql/<db>/` to report.
So the derivation is completed here, inside the install that fetched the
content, rather than by a second clone into a scratch directory followed by a
second install. Handed the clone AFTER it is filled and before any step reads
the manifest; whatever it returns is what every later step reads.

`None` is the shipped case — a manifest whose author wrote every field — and
then nothing is called and nothing changes.
"""


@dataclass(frozen=True)
class DockerSql:
    """`SqlRunner` over `docker exec <db_container> mysql`, like wow-manage.sh does."""

    db_container: str
    root_password: RootPassword = field(repr=False)
    """Kept out of the repr, like `maintenance.DockerMysql.root_password`.

    A frozen dataclass reprs every field by default, and this object is handed
    to worker threads and closed over by the seams the tabs call: a pytest
    assertion diff, a logged object or a traceback frame dump in a UI error
    handler would each print the database password. Its `DockerMysql` sibling
    closed this channel on 2026-08-23 and this one was missed, because the two
    are built side by side at every call site (2026-08-30).
    """
    wsl_distro: str | None = None
    """The WSL2 distro this server's docker lives in, if it is not local."""
    schemas: Mapping[Db, str] = field(default_factory=lambda: DB_NAMES)
    """This server's `manifest db key → schema name` map.

    Defaults to `DB_NAMES` so every AzerothCore caller reads as it did, and is
    overridden from `CatalogEntry.schema_map()` for a game whose schemas are
    named anything else. It is per-instance rather than a module constant
    because one process can hold two installs of different cores at once.
    """
    client: str | None = None
    """Which client family this server's database image ships: `install.native.db.client`.

    The sibling of `schemas` and carried for the same reason — a per-install
    fact that used to be a literal in this file. `schemas` says which database
    to connect to; this says which BINARY does the connecting, and on a CMaNGOS
    install both were AzerothCore's.

    None means "nothing was declared", and the resolver then keeps the order it
    always had, so every caller that passes nothing behaves exactly as it did.
    It is a hint and not an instruction either way: `mysql_client()` still asks
    the container, and this only decides the order and the answer when the
    container cannot be asked.
    """

    def run_file(self, db: Db, path: Path) -> None:
        with path.open("rb") as fh:
            proc = self._mysql(db, stdin=fh)
        _check_sql(proc, f"{path.name} → {self._schema(db)}")

    def run_statement(self, db: Db, statement: str) -> None:
        # Over stdin, never `-e <sql>`: argv is world-readable (`ps`, Task
        # Manager, /proc/<pid>/cmdline) and a statement can carry a password.
        #
        # UTF-8 and told to the client (T596 review, 2026-10-09). The script goes
        # as BYTES (see `_mysql()`), so it reaches mysql as written on every
        # platform, and `--default-character-set=utf8mb4` makes the client read
        # those bytes as what they are: `run_file()` passes no flag and trusts the
        # client's default, which a MariaDB client in a container with no locale
        # does not make UTF-8.
        proc = self._mysql(db, statement=statement, extra=_STATEMENT_CHARSET)
        _check_sql(proc, f"inline → {self._schema(db)}")

    def query(self, db: Db, statement: str) -> str:
        """Run one SELECT and return its rows, tab-separated, one per line.

        `run_statement()` discards stdout, which is right for the applier — it
        only ever asserts a step succeeded. Account creation genuinely has to
        read (does this username exist, and what id did it get), so this is the
        read half of the same seam rather than a second one beside it.

        `--skip-column-names` because every caller wants values, not a header,
        and `--batch` so the separator is a tab whether or not the client
        decided it was talking to a terminal.

        The exit code is checked for the same reason `run_statement()` checks
        it, and one more: a reader cannot tell "no rows" from "the query never
        ran". `accounts._account_id()` reads no rows as "this username is free"
        and inserts, so a `query()` that returned "" on failure would turn an
        unreachable database into a green light to write.

        Raises:
            ApplyError: no docker CLI (from `_mysql()`), or `mysql` exited
                non-zero.
        """
        proc = self._mysql(db, statement=statement, extra=("--batch", "--skip-column-names"))
        _check_sql(proc, f"query → {self._schema(db)}")
        return proc.stdout

    def _mysql(
        self,
        db: Db,
        *,
        stdin: IO[bytes] | None = None,
        statement: str | None = None,
        extra: tuple[str, ...] = (),
    ) -> subprocess.CompletedProcess[str]:
        """Run one `docker exec ... mysql`, with the missing-CLI guards in one place.

        Exactly one of `stdin` (a file to pipe in) and `statement` (a string to
        pipe in) is given; both arrive as the child's stdin, and neither is ever
        put in argv — see `run_statement()`.

        `subprocess.run` is called here rather than `yulon.runner`, which is a
        style-guide §3 deviation the file already carried: `run_file()` needs
        `stdin=<open file>` and `runner.run()` has no way to express it. Left as
        it was found, and not widened — the point of this method is that the two
        callers stop repeating the call, not that a third gets added.

        Raises:
            ApplyError: There is no docker CLI to run. Both roads to that, since
                the resolution cache remembers a hit: never resolved at all
                (`_argv()`), and resolved earlier to a `docker.exe` that has
                since been uninstalled or moved by a Docker Desktop update
                (the `OSError` here). The second used to surface as a bare
                `[WinError 2]` (review, 2026-08-23).
        """
        argv = self._argv(db, extra=extra)
        try:
            # BYTES in and out, never `text=True` (T596 review, 2026-10-09). Text mode
            # encodes stdin with the LOCALE codec and turns `\n` into `\r\n` on
            # Windows: an accent arrived as a cp1252 byte, a line break inside a
            # string literal was stored as CRLF, a letter outside cp1252 raised
            # `UnicodeEncodeError` -- and a migrations ledger row recorded the SHA1 of
            # the file's own bytes over content that was different. `run_file()` has
            # always sent bytes; this is the same road for a string.
            script = None if statement is None else statement.encode("utf-8")
        except UnicodeEncodeError as exc:
            # Raised before any process exists, so it IS proof nothing was sent.
            raise SqlNotSent(
                f"the SQL cannot be written as UTF-8 ({exc.reason} at character {exc.start}), "
                "so none of it was sent"
            ) from exc
        try:
            raw = subprocess.run(
                argv,
                stdin=stdin,
                input=script,
                capture_output=True,
                check=False,
                env=runner.child_env(self._env()),
                creationflags=runner.creationflags(),
            )
            # Decoded here, as UTF-8 and not strictly. Text mode raised
            # UnicodeDecodeError out of this method on any byte mysql emits that is
            # not UTF-8 -- a binary column selected as text, or a latin1 error
            # message -- and that type is neither `ApplyError` nor the `AccountError`
            # that `accounts.create_account` documents as the only one a caller has
            # to handle (found live, 2026-08-23). Universal newlines are kept, as
            # text mode gave them: one `\n` per line whatever the platform wrote.
            return subprocess.CompletedProcess(
                raw.args,
                raw.returncode,
                _decoded(raw.stdout),
                _decoded(raw.stderr),
            )
        except OSError as exc:
            # Logged with the real errno first, the way `docker._docker()` does, so a
            # docker.exe blocked by an ACL or by AV leaves evidence instead of being
            # reported to the user as "install Docker Desktop" with nothing in the log
            # to contradict it (review finding, 2026-08-23).
            logger.warning(f"{argv[0]} could not be started: {exc}")
            raise SqlNotSent(platform.DOCKER_CLI_MISSING_HELP) from exc

    def _env(self) -> dict[str, str]:
        # The distro goes with the password. Without it `mysql_env()` builds an
        # environment with no WSLENV, so `docker exec -e MYSQL_PWD` forwards a
        # variable that arrives EMPTY inside the distro and mysql reports an
        # authentication failure against a healthy database. The unit test for
        # WSLENV called `mysql_env()` directly and so never saw this.
        return mysql_env(self.root_password, self.wsl_distro)

    def _argv(self, db: Db, *, extra: tuple[str, ...] = ()) -> list[str]:
        """`docker exec ... mysql <db>`, with the CLI name this host can start.

        `extra` carries client flags that only one caller wants (`query()`'s
        output formatting). It defaults to empty so the write path's argv is
        byte-identical to what it was before the read path existed.

        Raises:
            ApplyError: no docker CLI here. A manifest apply runs straight
                after an install, on the same process that may still be blind
                to the PATH Docker Desktop's installer wrote — see
                `platform.docker_program()`.
        """
        prefix = platform.docker_prefix(self.wsl_distro)
        if prefix is None:
            raise SqlNotSent(platform.DOCKER_CLI_MISSING_HELP)
        return [
            *prefix,
            "exec",
            "-i",
            "-e",
            "MYSQL_PWD",  # value taken from OUR env by `docker exec`, not written here
            self.db_container,
            mysql_client(self.db_container, client=self.client),
            "-uroot",
            *extra,
            self._schema(db),
        ]

    def _schema(self, db: Db) -> str:
        """The schema name for `db` on THIS server, or a refusal naming it.

        A missing key is a database this core does not have, and there is no
        safe fallback: connecting to the AzerothCore name instead is what
        produced `Unknown database 'acore_auth'` on every CMaNGOS install, and
        connecting to some other schema of this server's would be worse.
        Raised before the argv is built, so nothing runs.
        """
        try:
            return self.schemas[db]
        except KeyError:
            raise ApplyRefusal(
                f"this server has no {db} database; it has {', '.join(sorted(self.schemas))}"
            ) from None


_DBC_WRITE = 'cat > "$1.yulon-part" && mv -f "$1.yulon-part" "$1"'
"""The shell each DBC file is written with, the destination passed as `$1`.

A positional argument rather than a name spliced into the script, so a file
name is never parsed as shell. Written beside and then renamed over, so a copy
that dies part-way leaves the server's own file whole rather than truncated —
a half-written `CharBaseInfo.dbc` is a worldserver that will not start. No
`mkdir -p`: a data volume with no `dbc/` folder holds no server data at all, and
creating one to put three files in would report a copy into a server that
cannot run."""


@dataclass(frozen=True)
class ComposeDbc:
    """`DbcCopier` over the compose service that owns the server's data volume (T62).

    Until this existed nothing implemented `DbcCopier`, so every `server_dbc`
    step — `mod-arac`'s three race/class DBCs and the Season of Discovery keg's
    — was reported skipped and never reached the server: new race/class
    combinations started with no gear and the worldserver deleted their skills
    (`heyitsbench/mod-arac#49`, `#50`).

    The worldserver mounts that volume `:ro`, so the copy goes through the
    one-shot service that mounts it read-write and filled it in the first place
    (`ac-client-data-init` for AzerothCore). That service runs as the user that
    wrote the files already there, so the new ones are owned alike. How the
    bytes travel is `docker.compose_run_stdin()`'s docstring: over stdin, one
    short-lived container per file, which is the bash launcher's own shape
    (`copy_server_dbc`, `wow-manage.sh` on `upstream/main`) without its bind
    mount or its `alpine` pull.

    The DBCs are read at worldserver start only, so a copy changes nothing
    until a restart; `ApplyReport.restart_recommended` already says so for any
    manifest with a `server_dbc` step.
    """

    server_dir: Path
    service: str
    """The compose SERVICE that mounts the data volume read-write."""
    data_dir: str
    """Where that service mounts the volume; the DBCs go in `<data_dir>/dbc/`."""
    wsl_distro: str | None = None
    """The WSL2 distro this server's docker lives in, if it is not local."""

    def copy_dbc_dir(self, src: Path) -> None:
        if not src.is_dir():
            raise ApplyError(f"server DBC folder missing in clone: {src}")
        files = sorted(p for p in src.iterdir() if p.is_file() and p.suffix == ".dbc")
        if not files:
            # Refused, not passed over: `_dbc()` writes a done line after this
            # returns, and "copied" over a folder holding nothing is the claim
            # this seam was built to stop the report making.
            raise ApplyRefusal(f"no .dbc files in {src}, so there was nothing to copy")
        for path in files:
            dest = f"{self.data_dir.rstrip('/')}/dbc/{path.name}"
            try:
                with path.open("rb") as fh:
                    proc = docker.compose_run_stdin(
                        self.server_dir,
                        self.service,
                        "sh",
                        ["-c", _DBC_WRITE, "sh", dest],
                        fh,
                        wsl_distro=self.wsl_distro,
                    )
            except (docker.DockerCommandError, docker.SourceUnreadableError) as exc:
                raise _kept(exc, str(exc)) from exc
            if proc.returncode != 0:
                reason = proc.stderr.strip() or proc.stdout.strip()
                raise ApplyError(
                    f"could not copy {path.name} into the server's data volume through "
                    f"{self.service}: {reason}"
                )


_STATEMENT_CHARSET = ("--default-character-set=utf8mb4",)
"""The client flag a script sent over stdin carries: its bytes are UTF-8, so say so."""


def _decoded(output: bytes | str | None) -> str:
    """What a `docker exec` wrote, as text: UTF-8, undecodable bytes replaced, `\\n` newlines.

    Accepts a `str` as well because a caller that stubs `subprocess.run` (the tests of
    this seam do) hands back what a text-mode run would have.
    """
    if output is None:
        return ""
    if isinstance(output, str):
        return output
    return output.decode("utf-8", errors="replace").replace("\r\n", "\n")


def _check_sql(proc: subprocess.CompletedProcess[str], what: str) -> None:
    """Raise with the reason, wherever the reason happens to be.

    `docker exec` reports its OWN failures on STDOUT, not stderr — a container
    missing the client binary answers

        OCI runtime exec failed: ... exec: "mysql": executable file not found

    on stdout with stderr empty. Reading only stderr turned that into
    `SQL failed (query -> realmd):` with nothing after the colon, which is the
    least useful message this app can produce; it cost an hour of looking in the
    wrong place (2026-08-26). mysql's own errors still arrive on stderr, so
    stderr stays first and stdout is the fallback.
    """
    if proc.returncode == 0:
        return
    reason = proc.stderr.strip() or proc.stdout.strip()
    raise ApplyError(f"SQL failed ({what}): {reason}")


# ------------------------------------------------------------------ report


@dataclass(frozen=True)
class PendingSql:
    """SQL this run put on disk for AzerothCore's importer and did NOT apply.

    `applied_by="db-import"` hands a module's `data/sql/**` to upstream's own
    `UpdateFetcher`, which is right — applying those files by hand leaves the
    `updates` ledger without their hashes and a later real import re-runs them.
    But "right to defer" was written down as `done`: until 2026-09-07 `_sql()`
    appended `sql <glob> → <db>: left to ac-db-import on next start` to the done
    list having run nothing and checked nothing, not even that the glob matched
    a file, and `controller_view._format_report()` ticks every done entry. The
    live applier on yulon-ubuntu therefore reported

        DONE: sql data/sql/db-world/*.sql -> world: left to ac-db-import on next start

    over an install where nothing whatever had been applied and nothing was
    going to be: `docker.start_staged()` names the three long-running services
    so a Start never reaches the importer, and `docker.repair_import()` refuses
    a database that is already complete.

    So the deferral is a value now, and it is a value rather than a sentence
    because the caller that has to tell "applied" from "not applied yet" must
    not do it by grepping English — that would be this same defect one layer up.

    `files` is the glob RESOLVED against the clone, so the count a reader is
    shown is one this run actually took:

    * a tuple of clone-relative paths — what is on disk waiting,
    * `()` — the glob matched nothing, which is not an error and is NOT "this
      module has no SQL". Measured on the real clones, yulon-ubuntu 2026-09-07:
      `mod-aoe-loot` keeps its one file in `data/sql/db-world/base/`, one
      directory below the `data/sql/db-world/*.sql` its manifest names, while
      `mod-solocraft` (1 file) and `mod-transmog` (3, plus an `updates/` folder)
      put theirs exactly there. The layout is per-repository and this pattern is
      Yu'lon's own bookkeeping — `UpdateFetcher.cpp:159-186` joins the module's
      `data/sql` path and walks it itself, so upstream applies what this misses.
      An empty answer therefore means "this app cannot count", and the caller
      must not draw it as "nothing to do",
    * `None` — the path carries a `{key}` and this run could not resolve it.
      A third answer for the same reason `docker.importer_sees_modules()` keeps
      one: globbing the raw `{key}` would match nothing and report a confident
      "no files". No shipped manifest has such a path today (all 20 db-import
      steps across 15 manifests are literal `data/sql/db-*/*.sql`), and
      `_action_templates()` deliberately leaves db-import paths out of
      `required_prompts()`, so there is no value to render one with.
    """

    db: Db
    path: str
    files: tuple[str, ...] | None


@dataclass(frozen=True)
class ApplyReport:
    """What one install/configure/remove run did, did not do, and still needs.

    Four lists, because a run has four outcomes and only the first two were ever
    written down: `done` is what happened, `skipped` is what could not happen,
    `pending_sql` is what was deliberately left to another program to do (see
    `PendingSql`), and `rebuild_required` is what no program in this app can do
    at all. A caller can answer "is this module's SQL in the database?" from
    `pending_sql` alone, without reading a word of the report.
    """

    action: When
    item_id: str
    family: ManifestType = field(kw_only=True)
    """Which family `item_id` belongs to (T48). Required, and by keyword.

    An id alone does not name a row: two families can ship the same id, and
    since T42 round 2 the view keys its manifests, chips and banner by
    `(family, id)`. The report was the one thing that still forgot. No default,
    because a default would be a guess at the family -- and a chip on the wrong
    family's row is a lie, where a chip missing is only a gap.
    """
    done: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    rebuild_required: bool = False
    restart_recommended: bool = False
    pending_sql: tuple[PendingSql, ...] = ()
    left_behind: tuple[str, ...] = ()
    """What a REMOVE did not take back, one entry per step, each a plain phrase (T62).

    `remove()` deletes the clone and what `deploy` put elsewhere, and runs any
    remove-time SQL. It never touches the server's data volume, and it does not
    undo install-time SQL a manifest gave no remove-time counterpart. A report of
    `rm -r modules/mod-arac` and nothing else reads as a clean uninstall of a
    module whose DBCs, client patch and database rows are all still in place — so
    those are named here. Empty for every other action.

    Since T67 the client half of this list is a fact about THIS RUN rather than a
    reading of the manifest. A `Data/` patch this app can show it copied and
    that nobody has edited since IS taken back, and says so in `done`; what is
    named here is what was left and WHY — changed since install, no record of the
    copy, no game client folder to reach, or an addon folder, which is never
    deleted because the game can be told to ignore it instead.
    """
    world_stopped: bool = False
    """This run read the world and was told explicitly "not running" (T130; T397).

    Read by the SQL guard, or, for a conf-only run that sent no SQL, once by the report.

    Only ever set from a reading, never from the manifest. `False` covers three
    things that are not the same: "running" and "could not ask" (both refuse,
    so no report exists) and "never asked" -- no seam, no SQL runner, or no
    direct step into `WORLD_HELD_DBS` -- which says nothing about the world.

    It is what lets the report's closing line name the one press still owed.
    `bug-checklist §46`'s compliant sequence is *Stop, Install selected, Start*,
    and after the Install the report said *"Press Stop and then Start"* to a
    player whose world this run had just read as stopped.
    """
    rebuild_first: tuple[str, ...] = ()
    """The `requires` ids this install went in over before their first build (T750).

    Each also has its line in `skipped` (`rebuild_first()`), which is what the report box
    shows today. The closing line still says Stop and then Start beside it, and only the
    Modules tab's view can say this in its place (BLOCKED on the redesign).
    """


@dataclass
class _Log:
    done: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    pending_sql: list[PendingSql] = field(default_factory=list)
    # Set by `_conf()` the moment it actually writes a byte to a deployed conf
    # file — a template copied in, or a key set — never by a conf step that
    # found nothing to do (the file already there, or no keyed value to write).
    # See `_report()`: this is the fourth thing `restart_recommended` can now see.
    conf_restart: bool = False
    # T67. Filled by `_client()` on an install (the receipts that go into the
    # claim) and by `_unclient()` on a remove (the client lines of `left_behind`,
    # which on a remove replace the ones `_left_behind()` reads off the manifest).
    client_copies: list[ClientCopy] = field(default_factory=list)
    previous_copies: tuple[ClientCopy, ...] = ()
    """The receipts this item's claim held before this install: its own files in the client."""
    current_copies: dict[str, ClientCopy] = field(default_factory=dict)
    """This install's receipts so far, by path: a file landed, or a player's file set aside."""
    new_asides: dict[str, str] = field(default_factory=dict)
    """The paths whose player's file THIS install set aside: what a failure puts back."""
    persist: Callable[[Sequence[ClientCopy]], None] | None = None
    """Writes the claim with the receipts handed to it; None when this item has no claim."""
    client_ran: bool = False
    """`_client()` reached a client folder: its receipts replace the claim's."""
    client_left_behind: list[str] = field(default_factory=list)
    kept_folders: list[str] = field(default_factory=list)
    players_addons: set[str] = field(default_factory=set)
    """The player's own add-on folders (keys) they said to replace: set aside before the copy."""
    """A Remove's lines for the `folders` it left because they hold the player's files (T587)."""
    kept_database: list[str] = field(default_factory=list)
    """A Remove's line naming the backup taken before the database changes it kept (T596)."""
    uninstall_sql: list[str] = field(default_factory=list)
    """A Remove's lines for the module's own uninstall SQL, read before the clone went (T751)."""
    rebuild_first: list[str] = field(default_factory=list)
    """The `requires` ids no build has compiled yet, read before this install (T750)."""
    # T130. Set by `_sql()` when the running-world guard's own reading was an
    # explicit "not running"; see `ApplyReport.world_stopped`.
    world_stopped: bool = False
    # T385. The SQL steps `_sql()` has sent, of any action: whether the database
    # was reached at all, which `_record_database()` needs and the `done` lines
    # cannot be counted for (a skipped step is not a line there either).
    sql_sent: int = 0
    # T476. Set by `_check_exists()` when IT had to start the database alone:
    # `Applier._says_the_database_is_up()` then names it if the install stops early.
    database_started: bool = False
    # T596. Set by `_sql()` just before it hands anything to the SQL runner:
    # from then on a failed first install keeps its folder (and its record),
    # because the database may hold part of what it sent.
    sql_attempted: bool = False
    # T684 review round 2. Set by `_deploy()` once the deploy record names this press's
    # files: a first install refused before its SQL takes them back by that record.
    deployed: bool = False


TakenBack = Literal["taken", "gone", "kept"]
"""What `take_back_file()` did with the file: deleted it, found it gone, or left it."""


def take_back_file(
    path: Path,
    sha256: str,
    log: _Log,
    aside: Path | None = None,
    *,
    kept: Sequence[Path] = (),
    aside_unknown: bool = False,
    label: str | None = None,
    where: str = "your game client's Data folder",
    quiet: bool = False,
) -> TakenBack:
    """Delete `path` if it still holds the bytes a receipt recorded; else say why not (T67).

    The one place a client file this app copied is deleted, for a module's
    Remove (`Applier._take_back()`) and for the ready-to-play client's "Also
    remove them from your original client" (`take_back_files()`, T181).

    `aside` is the player's own file that was at `path` before (`ClientCopy.aside`):
    once `path` is free it is renamed back, which keeps its bytes, date and
    read-only flag. While `path` holds a file that is not deleted, or when the
    rename fails, it stays where it is and is named; it is never deleted. `kept`
    (a changed copy kept by a reinstall) is named, never moved; `aside_unknown`
    (a record of an aside that could not be read) looks beside `path` for one.

    `label` and `where` name the file in a kept line (T613 PR-2: an add-on's file by
    its path in the add-on's folder); `quiet` leaves out the per-file "took back" and
    "already gone" lines, which the caller then counts. Answers what it did.
    """
    for other in kept:
        if os.path.lexists(other):
            log.client_left_behind.append(
                f"your changed {path.name}, which Yu'lon kept as {other} when it installed "
                f"this again; rename it back to {path.name} when you want it again"
            )
    if aside is None and aside_unknown:
        log.client_left_behind.append(
            f"Yu'lon's record of where it set your own {path.name} aside could not be read; "
            f"look beside it in {path.parent} for {path.name}{ASIDE_SUFFIX}"
        )
    named = f"{label or path.name} in {where}"
    if not os.path.lexists(path):
        if not quiet:
            log.skipped.append(f"client {path.name}: already gone from {path.parent}")
        _put_back(aside, path, log)
        return "gone"
    try:
        same = sha256_of(path) == sha256
    except OSError as exc:
        log.client_left_behind.append(
            f"{named} (Yu'lon could not read it to "
            f"check whether it is still the file it copied: {exc})"
        )
        _aside_kept(aside, path, "that name still holds the file above", log)
        return "kept"
    if not same:
        log.client_left_behind.append(
            f"{named} (it has changed since Yu'lon copied it, so it left it alone)"
        )
        _aside_kept(aside, path, "that name still holds the changed file above", log)
        return "kept"
    try:
        path.unlink()
    except OSError as exc:
        log.client_left_behind.append(
            f"{named} (Yu'lon could not delete it: {exc} — close the game and delete it by hand)"
        )
        _aside_kept(aside, path, "that name still holds the file above", log)
        return "kept"
    if not quiet:
        log.done.append(f"took back {path.name} from {path.parent}")
    _put_back(aside, path, log)
    return "taken"


def _holds_these_bytes(dest: Path, sha256: str) -> bool:
    """Whether `dest` is a plain file, not a link, already holding the bytes `sha256` names."""
    try:
        st = os.lstat(dest)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and not links.stat_is_link(st) and _same_hash(dest, sha256)


def _path_key(path: Path) -> str:
    """A path as two receipts naming the same file agree on it: normalised, case as the OS does."""
    return os.path.normcase(os.path.normpath(str(path)))


def _strictly_inside(path: Path, folder: Path) -> bool:
    """Whether `path`, `..` collapsed, is somewhere under `folder` and not `folder` itself."""
    inner, outer = Path(_path_key(path)), Path(_path_key(folder))
    return inner != outer and inner.is_relative_to(outer)


def _plain_absolute(raw: str) -> bool:
    """A receipt's path as Yu'lon writes one: absolute, no `..`, already in its plain form."""
    return os.path.isabs(raw) and ".." not in Path(raw).parts and os.path.normpath(raw) == raw


def _really_inside(path: Path, folder: Path) -> bool:
    """Whether `path`'s real place (links on the way followed) is under `folder`'s real one.

    The file itself is not followed: removing a link removes the link.
    """
    top = Path(os.path.realpath(folder))
    real = Path(os.path.realpath(path.parent)) / path.name
    return real != top and real.is_relative_to(top)


def _beside(other: str, path: Path, suffix: str) -> bool:
    """Whether a recorded aside or kept copy is where Yu'lon puts one: next to `path`, its name.

    `<name><suffix>` or a numbered one, in the same folder; anything else is not
    Yu'lon's aside, and a put-back would rename it, from wherever, into the client.
    """
    if not _plain_absolute(other):
        return False
    there = Path(other)
    return _path_key(there.parent) == _path_key(path.parent) and there.name.casefold().startswith(
        (path.name + suffix).casefold()
    )


def _remove_emptied_folders(folder: Path, taken: Sequence[Path]) -> None:
    """Remove each folder `taken` left empty, deepest first, up to and including `folder`.

    Only folders a taken-back file was in, and their parents inside `folder`; a
    folder holding anything stays (`os.rmdir` refuses it), and a link is never one.
    """
    top = Path(os.path.normpath(folder))
    places: set[Path] = set()
    for path in taken:
        here = Path(os.path.normpath(path)).parent
        while here.is_relative_to(top):
            places.add(here)
            if here == top:
                break
            here = here.parent
    for place in sorted(places, key=lambda p: len(p.parts), reverse=True):
        if links.is_link(place):
            continue
        try:
            os.rmdir(place)
        except OSError:
            continue


def _holds_more_than(folder: Path, named: set[str]) -> bool:
    """Whether `folder` holds a file (or a link) other than the ones `named` already said."""
    for here, _dirs, files, linked in links.walk(folder):
        for name in (*files, *linked):
            if _path_key(Path(here) / name) not in named:
                return True
    return False


def _same_hash(path: Path, sha256: str) -> bool:
    """Does `path` hold the bytes `sha256` names? False when it cannot be read."""
    try:
        return sha256_of(path) == sha256
    except OSError:
        return False


def _put_back(aside: Path | None, path: Path, log: _Log) -> None:
    """Rename the player's file set aside at install back to `path`, which is free."""
    if aside is None:
        return
    if not os.path.lexists(aside):
        log.client_left_behind.append(
            f"your own {path.name}, which Yu'lon set aside as {aside} when it installed this, "
            "is no longer there, so it could not be put back"
        )
        return
    try:
        os.rename(aside, path)
    except OSError as exc:
        _aside_kept(aside, path, f"it could not be put back: {exc}", log)
        return
    log.done.append(f"put your own {path.name} back in {path.parent}")


def _aside_kept(aside: Path | None, path: Path, why: str, log: _Log) -> None:
    if aside is not None and os.path.lexists(aside):
        log.client_left_behind.append(
            f"your own {path.name}, which Yu'lon set aside as {aside} when it installed this "
            f"({why}); rename it back to {path.name} when you want it again"
        )


def _record_taken_back(play_dir: Path, rel: Path, *, game: str, server_dir: Path) -> None:
    """Best-effort: a record that cannot be written costs a sentence at Play, not the Remove."""
    try:
        play_client.record_taken_back(play_dir, (rel,), game=game, server_dir=server_dir)
    except (OSError, play_client.PlayClientError) as exc:
        logger.warning(f"could not record {rel} as taken back in {play_dir}: {exc}")


def take_back_files(copies: Iterable[ClientCopy]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Each receipted file where its receipt says it is, by `take_back_file()`'s rule (T181).

    For the ready-to-play client's creation dialog: the module patches Yu'lon
    put into the player's own client for this server, removed from it once the
    ready-to-play client holds them. Never rebased, so a receipt names exactly
    the file it deletes. Answers what was removed, and what was left and why.
    """
    log = _Log()
    for copy in copies:
        take_back_file(
            Path(copy.path),
            copy.sha256,
            log,
            Path(copy.aside) if copy.aside else None,
            kept=[Path(k) for k in copy.kept],
            aside_unknown=copy.aside_unknown,
        )
    return tuple(log.done), (*log.skipped, *log.client_left_behind)


class _NoAdoption(Enum):
    """Why an existing checkout was not adopted — one value per fact, per answer.

    `Applier._adoption_refusal()` asks three questions of a checkout whose
    `origin` already matches, and each of the last two has THREE answers, not
    two. Carrying only "adopted / not adopted" out of that made one sentence do
    the work of five, and one of the five was a lie: fact 4 fetches, so a user
    with no internet connection reaches it having passed facts 2 and 3 — the
    folder is provably one this app installed and provably has nothing
    uncommitted in it — and was then told there was no record of it and that
    continuing would throw away their changes. Both halves untrue, to the one
    user who had done nothing at all.

    So the answer that leaves the guard is the fact that stopped it, and
    `_no_adoption_message()` turns each into its own sentence. Collapsing states
    into one answer is the fault this whole guard exists to undo (`Ownership`
    counts the three times it has bitten this codebase); it would be a poor joke
    to re-commit it in the message that reports it.

    Fact 2 is the one place two answers still share a value, and it is on
    purpose: a server dir with no `.yulon-install.json` and one whose file will
    not parse both arrive as `NO_RECORD`. Neither says this app installed the
    folder, so the user's situation and their remedy are the same either way —
    unlike facts 3 and 4, where "no" and "could not ask" describe two different
    people. Written down rather than left to be discovered.
    """

    NO_RECORD = "no-record"
    EDITED = "edited"
    TREE_UNSEEN = "tree-unseen"
    COMMITTED = "committed"
    HISTORY_UNSEEN = "history-unseen"


def _no_adoption_message(refusal: _NoAdoption, rel: str, retry: str) -> str:
    """The sentence each refusal gets: what was found, and what to do about it.

    Written out one by one rather than assembled from clauses, because the whole
    point is that they differ — a template with a hole in it is how they became
    the same sentence in the first place. What they share is the remedy, and the
    remedy is shared because it really is the same: move the folder aside and
    press the button again. Except when nobody could look, where the remedy is
    to make looking possible.
    """
    aside = (
        "Move that folder aside — a module clone holds nothing but the module, so re-cloning "
        f"it costs only the download — and then {retry}."
    )
    messages = {
        _NoAdoption.NO_RECORD: (
            f"{rel} is already a git checkout and there is no record here of one this app "
            f"made. Continuing would reset it to a fresh copy of the module's repository, which "
            f"throws away anything you have changed there, so nothing was touched. {aside}"
        ),
        _NoAdoption.EDITED: (
            f"{rel} is a checkout of the repository this module comes from, but it has "
            f"changes in it that were never committed. Continuing would reset it to a fresh copy "
            f"of the module's repository, which throws those changes away, so nothing was "
            f"touched. {aside}"
        ),
        _NoAdoption.TREE_UNSEEN: (
            f"{rel} is a checkout of the repository this module comes from, but git would "
            f"not say whether anything in it has been changed. Adopting it would mean "
            f"resetting a folder this app could not look inside first, so nothing was "
            f"touched. {aside}"
        ),
        _NoAdoption.COMMITTED: (
            f"{rel} is a checkout of the repository this module comes from with nothing "
            f"uncommitted in it, but it carries commits of your own. Continuing would reset "
            f"it to the module's repository, which moves those commits off the branch and "
            f"leaves them reachable only through git's reflog, so nothing was touched. {aside}"
        ),
        _NoAdoption.HISTORY_UNSEEN: (
            f"{rel} is a checkout of the repository this module comes from and nothing in it "
            f"has been changed, but this app could not reach that repository to check whether "
            f"the checkout also carries commits of its own. It will not reset a folder it "
            f"could not finish checking, so nothing was "
            f"touched. That check needs the internet: get back online and {retry}. If the "
            f"checkout is your own work rather than an older install, move that folder aside "
            f"and {retry} instead."
        ),
    }
    return messages[refusal]


class _Destroys(Enum):
    """What a `git fetch` + `git reset --hard` over an existing clone would cost.

    The three questions T44 gave `update()`, lifted out of it so `install()` can
    ask exactly the same ones over exactly the same folder (T47). One value per
    fact per answer, for `_NoAdoption`'s reasons — `None` out of a seam is "git
    could not be asked", which is a different person from "no".

    They are the questions a RESET must answer, not questions about updating, so
    nothing here names a button: `_destroys_message()` takes the word for what
    the user pressed and is the only place either route's vocabulary appears.
    """

    REPO_UNSEEN = "repo-unseen"
    OTHER_REPO = "other-repo"
    EDITED = "edited"
    TREE_UNSEEN = "tree-unseen"
    COMMITTED = "committed"
    HISTORY_UNSEEN = "history-unseen"


@dataclass(frozen=True)
class _Reset:
    """A `_Destroys` and the `origin` that was read while finding it.

    `remote` travels with the fact because two of the six sentences name it and
    re-reading it to write one would be a second `git remote get-url` whose
    answer could differ from the one the guard actually decided on.
    `""` where the fact was found without asking (the tree and HEAD questions
    are reached only once the repository question has passed, so those carry a
    real one; `REPO_UNSEEN` is the case where git would not say).
    """

    fact: _Destroys
    remote: str


def _destroys_message(found: _Reset, rel: str, item_id: str, url: str, doing: str) -> str:
    """The sentence for one refused reset, in the words of the button that was pressed.

    `doing` is "Updating" or "Installing" — the ONE thing that differs between
    the two callers, and a parameter rather than two copies of six sentences.
    T44 wrote these for `update()`; T47 found `install()` reaching the same
    `reset --hard` over the same folder with none of them, and a copy would have
    been the third place this vocabulary lives.

    Every one ends "Nothing was changed.", which is true of both routes: the
    guard runs before the clone seam, before the folder copy, and before this
    app writes anything into the checkout.
    """
    lower = doing.lower()
    messages = {
        _Destroys.REPO_UNSEEN: (
            f"{rel} is a git checkout, but git would not say what it is a checkout of, so "
            f"{item_id} was not {'updated' if doing == 'Updating' else 'installed'} and "
            f"nothing was changed."
        ),
        _Destroys.OTHER_REPO: (
            f"{rel} is a checkout of {found.remote}, not of {url}. {doing} {item_id} would "
            f"reset that folder to {url} and then deploy this module over it. Nothing was "
            f"changed."
        ),
        _Destroys.EDITED: (
            f"{rel} has changes in it that are not committed. {doing} {item_id} "
            f"resets that folder to the module's repository, which would delete them. Commit "
            f"them, stash them, or copy them somewhere else first. Nothing was changed."
        ),
        _Destroys.TREE_UNSEEN: (
            f"git could not say whether {rel} has uncommitted changes in it, and {lower} "
            f"{item_id} would reset whatever is there to the module's repository. Nothing "
            f"was changed."
        ),
        _Destroys.COMMITTED: (
            f"{rel} carries commits of its own that {url} does not have. {doing} "
            f"{item_id} resets that folder to {url}, which would move off them and "
            f"leave them reachable only through git's reflog. Nothing was changed."
        ),
        _Destroys.HISTORY_UNSEEN: (
            f"Yu'lon could not reach {url} to see what {lower} {item_id} would bring "
            f"in, so it did not touch {rel}. Check this machine's connection and try "
            f"again. Nothing was changed."
        ),
    }
    return messages[found.fact]


# --------------------------------------------------- the answers to prompts

_INT = re.compile(r"-?[0-9]+")
"""An `int` answer's spelling: ASCII digits and a leading minus, the one AzerothCore's
`std::from_chars` reads (see `tuning.WHOLE_NUMBER`). No `\\d`, which in Python
also matches other scripts' digits, and no `+`, which `from_chars` refuses."""

_STORED_INT = re.compile(r"\s*(?:\+?([0-9]+)|(-[0-9]+))\s*")
"""An `int` answer as a build before the digits rule stored it: spaces round it, or a `+`."""


_STORED_FLOAT = re.compile(r"\s*\+?(-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,2})?)\s*")
"""A `float` answer as a build before the decimal rule stored it: spaces, a `+`, an exponent."""


def stored_answer(prompt: Prompt, value: str) -> str:
    """A remembered or applied answer, in the spelling `check_answer()` takes today.

    For STORED values only; typed input stays strict. A build before the digits
    rule accepted ` 5` and `+5` for an `int` question and recorded them as typed,
    and the SQL it sent read them as 5, so they are read back as `5` rather than
    dropped from the dialog or called an unusable record by Remove. Anything else
    -- other scripts' digits, `1_0` -- is returned unchanged for `check_answer()`
    to refuse, because no server ever read it as the number Python does.
    """
    if prompt.kind == "float":
        # A build before T395 took `float()`'s spellings and the SQL it sent read
        # spaces, a `+` and `2e0` as the number they say.
        found = _STORED_FLOAT.fullmatch(value)
        if found is None:
            return value
        try:
            return format(decimal.Decimal(found.group(1)), "f")
        except decimal.InvalidOperation:
            return value
    old = _STORED_INT.fullmatch(value) if prompt.kind in ("int", "character") else None
    return value if old is None else (old.group(1) or old.group(2))


_BOOL_WORDS = frozenset({"0", "1", "true", "false", "yes", "no", "on", "off"})
_TRUE_WORDS = frozenset({"1", "true", "yes", "on"})


def _lua_spelling(manifest: Manifest, vals: Mapping[str, str]) -> dict[str, str]:
    """`vals`, with every `bool` prompt's answer spelled `true`/`false` for a Lua file.

    The dialog answers a `bool` as `"1"`/`"0"` because that is what a
    worldserver conf holds (`manifest_prompt._BOOL_CHOICES`), and `check_answer`
    takes either spelling. A `.lua` target reads `ENABLED = 0` as TRUE -- only
    `nil` and `false` are false in Lua -- so a "no" written in conf spelling
    turns a feature ON, and the manifest's `(true|false)` regex then never
    matches that line again.
    """
    kinds = {prompt.key: prompt.kind for prompt in manifest.prompts}
    out = dict(vals)
    for key, value in vals.items():
        if kinds.get(key) == "bool":
            out[key] = "true" if value.strip().lower() in _TRUE_WORDS else "false"
    return out


_SAFE_IN_QUERY = re.compile(r"^[A-Za-z0-9_.-]+$")
"""What an answer may contain before it is pasted into an `ExistsCheck.query`.

Not an escape: a refusal, exactly as `dbreads._SAFE_PREFIX` is one and for the
same reason. Every answer that reaches a check today is a character GUID, and
the set of characters a GUID needs does not include a quote, a semicolon or a
backslash — so the answer to anything else is "I will not use this", rather than
an escaping rule that has to be right on four cores and two SQL modes.
"""


def _fields(template: str) -> set[str]:
    """The `{key}` names a `_render()` of this template would look up."""
    return {
        name.split(".")[0].split("[")[0] for _, name, _, _ in Formatter().parse(template) if name
    }


def _whens(action: When) -> tuple[When, ...]:
    """Which `when` labels an action runs.

    Install runs the configure-time steps too, as the item's FIRST configure
    (T92). Every value-bearing step in the shipped catalog is `when:
    configure` -- the six ALE scripts' Lua keys, `mod-ale`'s conf, `xp-rates`'
    worldserver.conf lines, `battlepass`'s enable row -- and nothing in the
    app calls `configure()`, so until this an install deployed the upstream
    defaults, asked no question (`required_prompts` counted install-time
    templates only, and there were none) and, for `xp-rates`, did nothing at
    all. Measured on yulon-ubuntu 2026-09-22: `sitmeanrest` installed with
    DELAY 10 / RATE 60 answered still read 30 / 5.0 on disk.
    """
    return ("install", "configure") if action == "install" else (action,)


def _action_templates(manifest: Manifest, action: When) -> list[str]:
    """Every string this action would put through `_render()`, in the engine's own order.

    Read off the `Applier` methods below rather than guessed: `_patches` and
    `_sql` filter on `when`, `_sql` returns before rendering for a `db-import`
    step (which is why `mod-ah-bot`'s SQL glob is absent here), and `_conf` runs
    for install and configure only and skips a glob or a non-`.conf` file. A
    template this misses is a value the user is never asked for; a template it
    invents is a question nobody needs to answer — so the two must be kept in
    step, and `test_required_prompts_are_only_the_ones_the_action_actually_renders`
    is what says they are.
    """
    whens = _whens(action)
    out = [patch.replace for patch in manifest.patches if patch.when in whens]
    for step in manifest.sql:
        if step.when not in whens or step.applied_by != "direct":
            continue
        out.append(step.statement if step.statement is not None else step.path or "")
        out += list(step.then)
    if action in ("install", "configure"):
        for conf in manifest.conf:
            if _is_glob(conf.file) or not conf.file.endswith(_CONF_KEY_WRITE_SUFFIXES):
                continue
            out += [key.default for key in conf.keys if key.default is not None]
    return out


def required_prompts(manifest: Manifest, action: When) -> tuple[Prompt, ...]:
    """The manifest's prompts whose value this action would actually render.

    The question the Modules tab has to answer before it can ask a human
    anything, and the reason it is per-ACTION rather than per-manifest: removing
    `mod-ah-bot` renders nothing at all, and a dialog asking for the AH bot's
    GUID before deleting it would be a question about nothing.

    Order is the manifest's own, so a check that reads an earlier answer (
    `mod-ah-bot`'s `bot_account`, whose `ExistsCheck` also names `{bot_guid}`)
    is run after the answer it depends on has been validated.
    """
    wanted: set[str] = set()
    for template in _action_templates(manifest, action):
        wanted |= _fields(template)
    return tuple(prompt for prompt in manifest.prompts if prompt.key in wanted)


def must_ask(
    prompt: Prompt, action: When = "install", remembered: Mapping[str, str] | None = None
) -> bool:
    """Whether a press of `action` puts this required prompt to a person before it runs.

    **Every question, on install** (the owner, 2026-09-24, T104: "ask all,
    remember answers"). The dialog is handed each prompt pre-filled -- with the
    answer this install remembers for it, else the manifest's default -- so
    accepting is one click. Until T104 only a prompt with no default (and, from
    T100, a `choice`) was asked, and every other answer was the default whether
    the player wanted it or not: Stackables on Tortoise/Vanilla/TBC was always
    200, the mob multipliers always theirs.

    **On remove, only what this install has no usable record of.** A remove
    that renders an answer renders the one install USED: the mob multipliers
    divide by the same `{hp}` install multiplied by. With a record
    (`remembered`, from `Applier.remembered_answers()`) the applier fills it in
    and nothing is asked. Without one -- an install made before T104, or a
    damaged file -- the default would be a GUESS, and dividing by it in silence
    leaves every creature multiplied whenever the player picked another value
    (cold review + Codex, fix wave). So it is asked, pre-filled with the default
    and with a note saying why. A prompt with no default is asked either way.

    It is asked only of a prompt `required_prompts()` returned: a question a
    manifest declares but no template renders is never put to anyone
    (`test_module_answers.py::test_no_shipped_manifest_declares_a_question_
    nothing_uses` holds the shipped catalog to having none).

    One function because two places answer "will Install ask me something?" --
    the dialog gate in `ControllerView._module_values()` and the Modules row's
    "asks a question" chip -- and they must not disagree.
    """
    if action == "remove":
        return prompt.default is None or prompt.key not in (remembered or {})
    return True


def reapplies_on_top(manifest: Manifest) -> bool:
    """Whether running this install again applies its answers on top of the last run.

    Read off the manifest's own shape: a REMOVE that renders install's answers
    undoes them relative to what is there (`HealthModifier/{hp}` after
    `HealthModifier*{hp}`), so the install is relative too, and a second one --
    an Update, or Install over it -- would compound. The four mob multipliers,
    pinned by `test_module_answers.py`.

    Since T115 such a re-run does not compound: the applier keeps a record of
    the values it applied (`module_answers.record_applied()`) and runs the
    manifest's own remove statements with them, then the install statements
    with the new ones, in one transaction (`Applier._run_relative()`). Measured
    before that: Install at x2 then again at x3 left creatures at x6.
    """
    install = {prompt.key for prompt in required_prompts(manifest, "install")}
    return any(prompt.key in install for prompt in required_prompts(manifest, "remove"))


def reapply_steps_problem(manifest: Manifest) -> str:
    """Why this relative manifest's re-run cannot be ONE text, or `""` if it can (T115).

    The undo-then-apply is sent as one `START TRANSACTION; ... COMMIT;` text, so
    every install and remove step it covers must be an inline `direct`
    statement on one database with no precondition and no verify: a file or a
    `db-import` step is not text this run holds, and a per-step check has no
    place inside one transaction. The four mob multipliers qualify
    (`test_mob_multiplier_rerun.py`); a future manifest that does not is refused
    a re-run rather than compounded.
    """
    steps = [s for s in manifest.sql if s.when in ("install", "remove")]
    dbs = {s.db for s in steps}
    for step in steps:
        if step.statement is None or step.applied_by != "direct":
            return f"its {step.when} SQL is not an inline statement"
        if step.precondition is not None or step.verify:
            return f"its {step.when} SQL carries a check that cannot run inside one transaction"
    if len(dbs) > 1:
        return "its SQL writes to more than one database"
    return ""


def check_answer(prompt: Prompt, value: str) -> str:
    """Why this answer cannot be used, or `""` if it can. Never raises.

    A returned sentence, not an exception, because both callers want to say it
    rather than to unwind: the dialog puts it under the box the user is still
    typing in, and the applier wraps it in a refusal that names the module.
    """
    text = value.strip()
    if not text:
        return "this cannot be left empty"
    if "\n" in value or "\r" in value:
        return "this must be typed on one line"
    if prompt.kind == "character":
        # T637: a GUID (or an account id) is a uint32, and a list is those joined by commas,
        # typed as the server reads them. Every piece is held to the `int` rule.
        one = prompt.model_copy(update={"kind": "int", "unsigned": True, "multi": False})
        if not prompt.multi:
            return check_answer(one, value)
        for piece in value.split(","):
            problem = check_answer(one, piece)
            if problem:
                return problem
        return ""
    if prompt.kind == "int":
        # The answer is written as given, so its spaces are checked too.
        if not _INT.fullmatch(value):
            spaces = ", with no spaces" if any(ch.isspace() for ch in value) else ""
            return f"this must be a whole number, typed with the digits 0 to 9 only{spaces}"
        smallest, largest = tuning.int_range(prompt.unsigned)
        if not smallest <= int(value) <= largest:
            return f"this must be a number from {smallest} to {largest}"
        return prompt.range_problem(text)
    if prompt.kind == "float":
        # The answer is written as given, so it is held to the Tuning tab's decimal
        # spelling (T395): `float("1_0")` is 10.0 here and 1 to the server.
        fault = tuning.decimal_fault(value)
        if fault == "spelling":
            spaces = ", with no spaces" if any(ch.isspace() for ch in value) else ""
            return (
                f"this must be a number, typed with the digits 0 to 9 and one point at most{spaces}"
            )
        if fault == "decimals":
            return f"this may have at most {tuning.DECIMAL_PLACES} digits after the point"
        # T122: the question's own range, finite; see `Prompt.range_problem()`.
        # Before the C `float` ceiling, so a question with a range names its range.
        problem = prompt.range_problem(text)
        if problem:
            return problem
        return "this is too large to be a number" if fault == "large" else ""
    if prompt.kind == "bool":
        return "" if text.lower() in _BOOL_WORDS else "this must be yes or no"
    if prompt.kind == "choice":
        return "" if text in prompt.choices else "choose one of: " + ", ".join(prompt.choices)
    return ""


# ------------------------------------------------------------------- engine


class Applier:
    """Apply manifests to one server install rooted at `server_dir`.

    Optional seams default to "absent": without a `SqlRunner` every direct SQL
    step is reported as skipped (never run half a migration), without a
    `client_dir` client files are skipped, without a `DbcCopier` DBCs are.
    """

    def __init__(
        self,
        server_dir: Path,
        *,
        git: Git | None = None,
        sql: SqlRunner | None = None,
        client_dir: Path | None = None,
        dbc: DbcCopier | None = None,
        remote_url: Callable[[Path], str | None] | None = None,
        unmodified: Callable[[Path, str], bool | None] | None = None,
        no_local_commits: Callable[[Path, str | None], bool | None] | None = None,
        server_dir_claim: Callable[[Path], Ownership] | None = None,
        world_running: Callable[[], bool | None] | None = None,
        start_database: Callable[[], bool] | None = None,
        hold_server: Callable[[str], AbstractContextManager[object]] | None = None,
        newest_release: Callable[[str], upstream.Release | None] | None = None,
        compare_commits: Callable[[str, str, str], upstream.Comparison | None] | None = None,
        client_origins: Sequence[Path] = (),
        sql_backup: SqlBackup | None = None,
        before_direct_sql: Callable[[Manifest], None] | None = None,
    ) -> None:
        self.server_dir = server_dir
        # T787: a question one game's factory asks of the database before a manifest's
        # direct SQL is sent (City Bots: no real account on a bot's account number), on an
        # Install or a Configure and never on a Remove (T788). Called with the database up
        # and nothing written; it raises `ApplyRefusal` to stop the press. Absent, nothing
        # is asked: this module never knows which game it serves.
        self._before_direct_sql = before_direct_sql
        # T596 (E2): the backup an outside item's SQL is preceded by. Absent, no
        # press takes one, which is every applier but Tortoise's.
        self.sql_backup = sql_backup
        # T181: the player's own client folder(s) when `client_dir` is a
        # ready-to-play client built from one. A receipt that names a file in
        # one of them is taken back from `client_dir` instead (`rebased()`).
        # Empty for every applier without a ready-to-play client.
        self.client_origins: tuple[Path, ...] = tuple(client_origins)
        # T181a: the game id a ready-to-play client's marker must name, beside
        # `server_dir`, before a Remove keeps a record in it. Set with
        # `client_origins` by `ControllerServices.for_entry()`; empty, nothing
        # is recorded.
        self.client_game = ""
        # T554: the folders (server-dir relative) this entry's emulator sources clone into,
        # and the entry's name. A manifest whose clone folder is one is part of the server
        # build, so install, update and remove refuse it (`_refuse_a_server_source`). Set by
        # `ControllerServices.for_entry()` from the catalog entry; empty, nothing is refused.
        self.server_sources: frozenset[PurePosixPath] = frozenset()
        self.server_name = ""
        # T861: a clone's folder can differ from its id, so a path built from an ID ALONE
        # (a conflict's other item, a build ledger's key) has to ask the store which folder
        # that id's manifest names. Absent, the id IS the folder, as it is for every shipped
        # manifest.
        self.manifest_by_id: Callable[[ManifestType, str], Manifest | None] | None = None
        # T613 PR-2: the server folders of every OTHER install on this host, for a
        # set game client two servers share: a file another server's receipt names
        # is left for that server on an outside add-on's Remove. Bound by `main.py`
        # beside `ControllerServices.other_server_dirs`; None, no other is known.
        self.other_server_dirs: Callable[[], Sequence[Path]] | None = None
        # T596 (Tortoise) and T613 PR-2 (every game): reads an outside item's clone
        # again when an Install or Update puts it on new code, handed no completion
        # of its own (`update()` reinstalls with none). Set by `modules.applier()` on
        # Tortoise and by `for_entry()` from the add-on route elsewhere; None, no item
        # is read again. Asked only for an item with an `origin` and a `source`.
        self.recomplete: Completer | None = None
        # T613 review round 1: the add-on route's own completion, for its items alone
        # (`Origin.addon`). Never `recomplete`: Tortoise's reads a package's SQL,
        # settings and server code, which a route item must never become.
        self.addon_recomplete: Completer | None = None
        # T150: "how does this release stand to this commit?", asked of GitHub
        # by `update()` only when the clone's own shallow graph cannot say. A
        # seam for `_newest_release`'s reason: it is the network, and a test
        # that could not make it fail could not show the question it leads to.
        self._compare_commits: Callable[[str, str, str], upstream.Comparison | None] = (
            compare_commits if compare_commits is not None else _github_compare
        )
        # T126: "which published release is newest, and which commit is it?" for
        # a manifest whose source says `follow: releases`. A seam because it is
        # the network, and a test that could not make it fail could not show an
        # Install refusing rather than falling back to the branch tip.
        self._newest_release: Callable[[str], upstream.Release | None] = (
            newest_release if newest_release is not None else _github_newest_release
        )
        # Not resolved here: `_default_git()` probes for git, and an Applier is
        # built on UI paths that never clone. Three controller tests that assert
        # exactly which commands a tab runs went red on the extra
        # `git --version` (2026-09-14). Resolved on first use instead, once.
        self._git: Git | None = git
        self.sql = sql
        # "Is this install's worldserver up?" — a seam, because the answer lives
        # in Docker and this module does not touch Docker (module docstring,
        # style-guide §3/§5). Three-valued for the reason every other reader
        # here is: `None` is "could not ask", which is not "no". Default absent,
        # and absent means the behaviour every caller has today — no guard —
        # which is `phase8-designs/c-operators-risk.md:345`'s own requirement
        # and the reason wiring it is a separate, later change.
        #
        # PRIVATE, and named the way `party.py:996` names the same seam, because
        # a public `self.world_running` here would collide with
        # `controller_wow_tortoise.autoupdate.GuardedApplier`, which already
        # carries one (`autoupdate.py:461`) for its own updater guard and
        # assigns it AFTER `super().__init__`. Sharing the name would have wired
        # this guard live on Tortoise alone, by accident, with a `bool` seam
        # where this one is `bool | None` — one game guarded, three not, and no
        # page saying so. That subclass is nonetheless the one caller in the
        # tree that ALREADY holds the fact this guard needs.
        self._world_running = world_running
        # "Put this install's database back, alone." The other half of the
        # refusal above, and a seam for the same reason: the primitive is
        # `docker.start_database()` and this module never touches Docker.
        #
        # It exists because the refusal's own instruction could not be followed.
        # T2 pressed *"Press Stop, then install again"* through the app's own
        # Stop on 2026-09-09 and the retry died on `container ... is not
        # running`: `stop_staged()` takes the database down with the world, and
        # `DockerSql` is a `docker exec` into a container that is no longer
        # there. `docker.start_database()` put it back alone in 6.6 s with the
        # world still down, which is exactly the state the guard permits. So the
        # route was missing a caller, not a primitive
        # (`8.7a-direct-sql-yulon-ubuntu2-2026-09-09/README.md`, *The dead end*).
        #
        # Returns whether it HAD to start it, so the report can say so only when
        # something happened: a `done` line for a start that did not take place
        # is `PendingSql`'s closed bug wearing a different hat. Absent means the
        # behaviour every caller had before this landed, byte for byte.
        self._start_database = start_database
        # T568: "reserve this server across processes while I send SQL" -- a seam for the
        # same reason as the two above: the primitive is a Docker container
        # (`docker.server_claim()`) and this module never touches Docker. Called with the
        # press's name; the context it returns is held from the first running-world reading
        # to the last statement and its check, so two Yu'lons on one server cannot both send
        # one package's file (T599: the read-then-send of a ledger entry is inside it too).
        # Absent means the behaviour every caller had before: no cross-process hold.
        self._hold_server = hold_server
        # The `lost` event of the hold this press holds, while it holds one (T568).
        self._hold_lost: threading.Event | None = None
        self._held_depth = 0
        self.client_dir = client_dir
        self.dbc = dbc
        # Whose checkout is already at the clone path? Asked through the SAME
        # git the clones go through whenever that git can answer (`RunnerGit`
        # and the containerized one both can), because a machine with no host
        # git must not get a `None` here — `None` is a refusal, and a refusal
        # for the wrong reason is still a wrong answer. A `Git` that only
        # clones falls back to the host CLI, which is what a fake wants.
        # Through a lambda, not resolved here: reading `self.git` in `__init__`
        # would resolve the lazy seam and spawn `git --version` on every Applier
        # built, including the UI ones that never clone (review, 2026-09-14).
        self.remote_url: Callable[[Path], str | None] = (
            remote_url if remote_url is not None else self._reader("remote_url", RemoteReader)
        )
        # "Is this path exactly what the checkout's HEAD committed?", narrowed
        # the same way and for the same reasons. Two guards need it: the
        # adoption rule in `_require_own_clone()`, which will not adopt a
        # checkout somebody has edited, and the one defence against an upstream
        # repository that tracks a file at `CLAIM_FILE`'s name.
        # Through a lambda, not resolved here: reading `self.git` in `__init__`
        # would resolve the lazy seam and spawn `git --version` on every Applier
        # built, including the UI ones that never clone (review, 2026-09-14).
        self.unmodified: Callable[[Path, str], bool | None] = (
            unmodified if unmodified is not None else self._reader("is_unmodified", TreeReader)
        )
        # "Does HEAD carry commits the update would throw away?", narrowed the
        # same way again. The third question and not a rephrasing of the second:
        # `unmodified` compares the tree and the index against HEAD, so it
        # answers "clean" for a checkout somebody has committed their own work
        # into. Only `_adoption_refusal()` asks this, and it is the fact that
        # keeps adoption from meaning "clean tree, therefore nothing of yours
        # here".
        # Through a lambda, not resolved here: reading `self.git` in `__init__`
        # would resolve the lazy seam and spawn `git --version` on every Applier
        # built, including the UI ones that never clone (review, 2026-09-14).
        self.no_local_commits: Callable[[Path, str | None], bool | None] = (
            no_local_commits
            if no_local_commits is not None
            else self._reader("no_local_commits", HistoryReader)
        )
        # "Did this app create the server directory this clone is under?" — a
        # seam rather than a module-level call, for the reason the two above are
        # seams: it reaches outside the process, and a test of the guard should
        # not need a real native-engine state file on disk to state its answer.
        # The default is this module's own `server_dir_claim()`, which is where
        # the `catalog.native` import lives and why it lives inside a function.
        self.server_dir_claim: Callable[[Path], Ownership] = (
            server_dir_claim if server_dir_claim is not None else _SERVER_DIR_CLAIM
        )

    # -- public ------------------------------------------------------------

    def _reader(self, member: str, protocol: type) -> Any:
        """One of git's read-only questions, bound at CALL time.

        The seam is chosen lazily, so its type is not known while `__init__`
        runs — and asking would defeat the laziness. This returns a callable
        that decides on first use: the configured seam if it answers that
        question, and host git if it does not (a `Git` that only clones still
        has to be askable about a checkout).
        """

        def ask(*args: object, **kwargs: object) -> Any:
            seam = self.git
            bound = (
                getattr(seam, member)
                if isinstance(seam, protocol)
                else getattr(RunnerGit(), member)
            )
            return bound(*args, **kwargs)

        return ask

    @property
    def git(self) -> Git:
        """The git seam, chosen once, on the first clone that actually needs one."""
        if self._git is None:
            self._git = _default_git(self.server_dir)
        return self._git

    @git.setter
    def git(self, value: Git) -> None:
        self._git = value

    def _refuse_a_server_source(self, manifest: Manifest) -> None:
        """Refuse a manifest whose clone folder is one the server install itself cloned (T554).

        WoW Unbound builds `modules/mod-ale` into its worldserver, and WotLK's `mod-ale`
        manifest clones into the same folder; installing, updating or removing it here would
        reset or delete a source the compile needs. Asked before anything is touched.
        """
        if is_server_source(manifest, self.server_sources):
            raise ApplyRefusal(
                f"{manifest.name} is part of the {self.server_name or 'this'} server: it is "
                "built into the world server, so it is not added, updated or removed from the "
                "Modules tab. Nothing was changed."
            )

    def _refuse_a_case_twin(self, manifest: Manifest) -> None:
        """Refuse a new clone whose folder is another folder's spelling but for capitals (T861).

        Asked on the Install press only: an Update re-uses the folder the item already has,
        and Remove takes one away. Two clone folders whose names differ only in case are
        one folder to Windows and two to Linux, so the second spelling would either land on
        the first or sit beside it where the game reads one of them at random.
        """
        folder = clone_folder(manifest)
        clone_dir = self.server_dir / CLONE_DIRS[manifest.type]
        twin = clone_folder_twin(clone_dir, folder)
        if twin is None:
            return
        raise ApplyRefusal(
            f"{manifest.name} would be installed as {CLONE_DIRS[manifest.type]}/{folder}, and "
            f"{CLONE_DIRS[manifest.type]}/{twin} is already in this server: the two names "
            "differ only in capitals, and Windows treats them as one folder. Rename or remove "
            f"that folder first, then install again. Nothing was changed."
        )

    def _recompleter_for(self, manifest: Manifest) -> Completer | None:
        """The hook that reads an outside item's clone again; None for any other item.

        A route item (`Origin.addon`) is read by `addon_recomplete` only, whatever
        else this applier carries; any other item from a link by `recomplete`.
        """
        if is_route_item(manifest):
            return self.addon_recomplete
        if manifest.origin is not None and manifest.source is not None:
            return self.recomplete
        return None

    def players_addons(self, manifest: Manifest) -> list[str]:
        """The add-on folders `manifest` would write that are the PLAYER's (T613 review round 1).

        A folder at the name that no receipt names a file in -- not this item's,
        not another item's of this server, not another server's -- is one the
        player put there. An outside add-on replaces it only on their yes
        (`install(replace_addons=True)`), which sets it aside whole. A shipped
        item is not asked about: it never was. Other servers that cannot be read
        count as no proof, so the folder is the player's.
        """
        if self.client_dir is None or manifest.origin is None:
            return []
        known = [_path_key(self._here(c.path)) for c in self._own_receipts(manifest)]
        others = self._other_receipts(manifest.id)
        known.extend(others or {})
        found: list[str] = []
        for step in manifest.client:
            if step.dest != "addons":
                continue
            target = self._client_target(step, Path(step.src))
            if not os.path.lexists(target):
                continue
            inside = _path_key(target) + os.sep
            if not any(key.startswith(inside) for key in known):
                found.append(target.name)
        return found

    def _own_receipts(self, manifest: Manifest) -> tuple[ClientCopy, ...]:
        clone = self.clone_dir(manifest)
        return read_client_copies(clone, item_id=manifest.id) if clone.is_dir() else ()

    def clone_dir(self, manifest: Manifest) -> Path:
        """Where this item's clone lives (`modules/<folder>`, `ale_scripts/<id>`, ...)."""
        return self.server_dir / CLONE_DIRS[manifest.type] / clone_folder(manifest)

    def _release_for(self, manifest: Manifest) -> upstream.Release | None:
        """The release an Install or Update of `manifest` checks out, or None to follow its branch.

        Raises `ApplyError` for a manifest that follows its releases when GitHub
        cannot say which is newest: the branch tip is exactly the in-between
        commit such a manifest is marked to avoid, so it is not a fallback.
        Asked BEFORE anything touches the folder, so the refusal is true when it
        says nothing was changed.
        """
        source = manifest.source
        if source is None or source.follow != "releases":
            return None
        slug = upstream.github_slug(source.repo)
        release = self._newest_release(slug) if slug is not None else None
        if release is None:
            raise ApplyRefusal(
                f"{manifest.id} follows the releases {source.repo} publishes, and Yu'lon could "
                f"not ask GitHub which release is the newest. Nothing was changed; try again "
                f"when GitHub can be reached."
            )
        return release

    def newest_release_and_head(self, manifest: Manifest) -> tuple[upstream.Release, str | None]:
        """The newest release of `manifest` and the commit its clone is on now (T814).

        A read: GitHub is asked which release is newest, and the clone is asked
        where HEAD is. Raises `ApplyRefusal` when GitHub cannot say, and
        `ApplyError` for a manifest that follows no releases. Off the GUI
        thread: both answers may run git or reach the network.
        """
        source = manifest.source
        if source is None or source.follow != "releases":
            raise ApplyError(f"{manifest.id} follows no releases, so it has no newest release.")
        release = self._release_for(manifest)
        assert release is not None
        head: str | None = self._reader("head_sha", HeadReader)(self.clone_dir(manifest))
        return release, head

    def install(
        self,
        manifest: Manifest,
        values: Mapping[str, str] | None = None,
        *,
        folder: FolderSource | None = None,
        complete: Completer | None = None,
        replacing: bool = False,
        first_configure_sql: bool = True,
        release: upstream.Release | None = None,
        expect_head: str | None = None,
        record_move: bool = False,
        replace_addons: bool = False,
        defer_exists: bool = False,
    ) -> ApplyReport:
        """`_install()`, saying so when it stops with a database it started still up (T476).

        An install that stops early -- a refused answer, a conflict, a missing
        requirement, or a failure further on -- after `_check_exists()` started
        the database alone says the database is still running
        (`_says_the_database_is_up()`). A finished install says it in its
        report's "started the database alone" line instead.

        `replace_addons` is the player's yes to replacing an add-on folder of theirs
        at an outside add-on's name (`players_addons()`, T613 review round 1).

        `defer_exists` is True from a move-in only (T679): the module goes in before the
        old server's characters are loaded, so a question like "is there a character with
        this GUID" would read an empty database and refuse a good answer. Each such
        check is reported as not made (`skipped`) instead; every other check, and every
        install that does not pass it, is unchanged.
        """
        self._refuse_a_server_source(manifest)
        self._refuse_a_case_twin(manifest)
        self._refuse_a_route_item_that_is_more(manifest)
        self._put_back_a_bridge(f"Install {manifest.name}")
        log = _Log()
        if complete is None:
            complete = self._recompleter_for(manifest)
        with self._held(f"Install {manifest.name}"), self._says_the_database_is_up(log):
            return self._install(
                manifest,
                values,
                log,
                folder=folder,
                complete=complete,
                replacing=replacing,
                first_configure_sql=first_configure_sql,
                release=release,
                expect_head=expect_head,
                record_move=record_move,
                replace_addons=replace_addons,
                defer_exists=defer_exists,
            )

    def _refuse_a_route_item_that_is_more(self, manifest: Manifest) -> None:
        """A route item that carries anything but add-ons is refused before anything is touched."""
        if is_route_item(manifest):
            said = addon_only_refusal(manifest)
            if said:
                raise ApplyRefusal(said)

    def _refuse_a_players_addon(self, manifest: Manifest, consent: bool, log: _Log) -> None:
        """Refuse to write over the player's own add-on folder unless they said so (T613 r1).

        With their yes, the folders are noted and `_client()` sets each aside whole
        before it copies, recording where, so Remove puts it back.
        """
        names = self.players_addons(manifest)
        if not names:
            return
        if not consent:
            raise ApplyRefusal(
                f"An add-on named {' and '.join(names)} is already in this game client, and "
                "Yu'lon did not put it there, so it did not replace it. Move or rename your own "
                f"{' and '.join(names)} folder in Interface/AddOns first, then install again. "
                "Nothing was changed."
            )
        log.players_addons.update(_path_key(self._addons_dir() / name) for name in names)

    def _install(
        self,
        manifest: Manifest,
        values: Mapping[str, str] | None,
        log: _Log,
        *,
        folder: FolderSource | None = None,
        complete: Completer | None = None,
        replacing: bool = False,
        first_configure_sql: bool = True,
        release: upstream.Release | None = None,
        expect_head: str | None = None,
        record_move: bool = False,
        restore: LastUpdate | None = None,
        replace_addons: bool = False,
        defer_exists: bool = False,
    ) -> ApplyReport:
        """Clone or copy, deploy, patch, run install-time SQL, activate conf, copy client/DBC.

        `restore` is `put_back()`'s (T557): the clone step is `restore_rev()` onto
        `restore.from_sha` -- no fetch, so it works offline -- and no SQL step of
        either pass runs (D5). Every other step is Update's own.

        `record_move` is True from `update()` only (T557): a compiled module's
        clone is about to move onto a commit nobody has built yet, so the commit
        it leaves is written down first (`_record_move_start()`), and where it
        landed right after the clone step, whether that step returned or raised.

        `first_configure_sql` is False from `update()` only: a fresh deploy
        just replaced the script, so its configure-time PATCHES are re-run,
        but the configure-time SQL writes rows the person may have changed by
        hand since (`battlepass_config`), and an update is not a reason to
        put those back to the prompt defaults.

        `folder` is the second way to fill `modules/<id>`: the bytes come from a
        directory on the user's own disk through `FolderSource.copier` instead
        of from a repository through `Git.clone`. It is the ONLY thing that
        changes — the claim, `include.sh` and every step after them are the
        same statements, over whatever is now at the clone path. A manifest that
        also carries a `source` is a caller contradiction and is refused before
        either route runs.

        `complete` finishes a DERIVED manifest from the content that has just
        landed; see `Completer`. It runs after the clone or the copy, and
        everything from `_deploy()` onwards reads what it returned.

        `replacing` is the user's answer to `replacement_question()`, and it is
        the ONLY thing that lets this install reset a clean app-owned checkout
        of a different repository (T47). Everything else `_costly_reset()`
        finds is a refusal in the same sentences `update()` uses, over the same
        folder — `update()` asks its own copy of those questions first and the
        second pass here is deliberate: this is the method that reaches the
        clone seam, and a guard that only one of two callers runs is how the
        asymmetry T47 closes came about.

        `_check_values()` is NOT re-run against the completed manifest: it is
        the caller's answers that are being checked, and the fields a completer
        fills (conf files to activate, SQL to report) carry no prompts to
        answer. Named here because it is the one step the completed manifest
        does not reach.
        """
        vals = self._values(manifest, values)
        self._check_values(manifest, "install", vals, log, defer_exists=defer_exists)
        # T115, before anything is written: a relative install run again over
        # values nobody can read would compound them, so it is refused here.
        undo = self._undo_values(manifest)
        clash = self._conflict_refusal(manifest)
        if clash:
            raise ApplyRefusal(clash)
        # After the conflict and before anything is written. The two guards are
        # independent -- one is about what is here that must not be, the other
        # about what is not here and must be -- and a row can only be told one
        # thing at a time, so the conflict keeps the order it had.
        missing = self._requires_refusal(manifest)
        if missing:
            raise ApplyRefusal(missing)
        # T750: read before this install writes anything, so the module it needs is told
        # as it was found.
        log.rebuild_first = list(unbuilt_requirements(manifest, self.server_dir))
        # T613 review round 1: before the clone, for the add-ons the manifest already
        # names; once more after a completion that named them only then.
        self._refuse_a_players_addon(manifest, replace_addons, log)
        clone = self.clone_dir(manifest)
        self._settle_a_stopped_swap(clone)
        # Whether a claim of OURS is at `clone`, so the completion mark at the
        # end knows whether there is a record to update. False for the two
        # routes that write no claim (a sourceless manifest, a claim whose write
        # failed), and neither of those may be handed one late: the first never
        # had this app's handwriting on the folder, and for the second the
        # report has already said the folder will not be recognised next time.
        claimed = False
        # T557: whether this run wrote where the clone was before it moved.
        moving = False
        url = ""
        # T126: the release this run checked out, for the claim to carry. Empty
        # for a module that follows its branch, and for a folder or no source.
        release_tag = ""
        # Read BEFORE the clone or the copy touches that folder, because
        # `update()` runs this whole method again over a module that is already
        # installed and finished. The first claim write below carries this value
        # back, so a re-install or an update that dies half-way leaves the module
        # as finished as it was — the folder's contents may now be half a version
        # newer, but the INSTALL it had is not undone by a failed attempt at a
        # second one, and demoting it would take Remove off a working module's
        # row. A clone this app has no claim on (`None`) is a fresh install and
        # starts unfinished.
        was_completed = clone_install_completed(clone, item_id=manifest.id) is True
        # Read BEFORE the clone or the copy fills that folder, because `update()`
        # runs this whole method again and the claim write below would otherwise
        # drop the receipts of the files ALREADY in the user's client — leaving
        # them "no record", i.e. never taken back, if any later step raised
        # before `_record_client_copies()` wrote the new ones (round 1 review).
        previous_copies = read_client_copies(clone, item_id=manifest.id)
        log.previous_copies = previous_copies
        # T596: nothing at the path before this press, so a completion refused
        # below can take the folder back and "Nothing was changed" stays true.
        first = not os.path.lexists(clone)
        if first:
            # T867-D D1: a fresh clone is upstream's text by definition, so a
            # mod-ale bridge record left by an earlier compile protects nothing
            # here and must not survive into the new folder.
            self._forget_a_bridge_record(manifest)
        self._check_hold()
        if folder is not None and manifest.source is not None:
            raise ApplyRefusal(
                f"{manifest.id}: one source, not two — this manifest is cloned from "
                f"{manifest.source.url} and was also handed the folder {folder.path} to copy. "
                f"Nothing was changed."
            )
        if folder is not None:
            self._require_own_clone(manifest, clone, "install")
            self._costly_reset(manifest, clone, replacing)
            self._copy_folder(folder, clone, log)
        elif manifest.source is None:
            # A manifest with no source never clones, so the guard used to sit
            # entirely inside the branch below — and that left `install()` with
            # the hole `configure()` was given a guard for. An install-time
            # `in_clone` patch rewrites a line in a file at `modules/<id>`, and
            # for a SOURCELESS manifest every file there was put there by
            # somebody else BY DEFINITION: this app never cloned it. So it is
            # the case that needs the question asked most, not least. Gated on
            # such a patch actually existing, like `configure()`, so a refusal
            # is never about a folder this run would not have touched.
            if clone.exists() and any(
                p.in_clone and p.when in _whens("install") for p in manifest.patches
            ):
                self._require_own_clone(manifest, clone, "install")
        else:
            # `update()` hands over the release it has just proved is not a
            # step back (T150), so the reset goes to THAT commit and not to
            # whichever one GitHub names a second later. A put-back asks GitHub
            # nothing: it goes back to a commit the clone already holds.
            if restore is None:
                release = release if release is not None else self._release_for(manifest)
            self._require_own_clone(manifest, clone, "install")
            if restore is None:
                # A put-back asked its own questions without the fetch
                # (`put_back()`): `no_local_commits()` fetches.
                self._costly_reset(manifest, clone, replacing)
            self._refuse_a_moved_head(manifest, clone, expect_head)
            # After every guard, so a refused Update writes nothing, and right
            # before the one call that moves HEAD.
            moving = record_move and self._record_move_start(manifest, clone, log)
            try:
                if restore is not None:
                    self._reader("restore_rev", RevRestorer)(clone, restore.from_sha)
                else:
                    self.git.clone(
                        CloneSpec(
                            url=manifest.source.url,
                            dest=clone,
                            branch=manifest.source.branch,
                            sparse_path=manifest.source.sparse_path,
                            rev=release.sha if release is not None else manifest.source.rev,
                        )
                    )
            except FileNotFoundError as exc:
                # ONLY a missing executable, and only this exception type. The
                # first version caught every OSError around the whole clone --
                # but both seams `rmtree()` and `mkdir()` the destination BEFORE
                # spawning git, so a permission error mid-delete would have been
                # reported as "git could not be started ... Nothing was changed"
                # with part of the destination already gone. That sentence would
                # have been false about data loss (review, 2026-09-14).
                raise ApplyRefusal(
                    f"{manifest.id} could not be installed because git could not be started "
                    f"({exc}). Yu'lon clones modules with git, and runs it inside a container "
                    f"when the machine has none -- so this means neither was available. "
                    f"Install Git, or start Docker, and try again. Nothing was changed."
                ) from exc
            except GitError as exc:  # one failure vocabulary for the whole applier
                raise ApplyError(str(exc)) from exc
            finally:
                # Returned or raised: a clone step that failed before it moved
                # HEAD must not leave `{from, to: null}` behind, which a later
                # hand reset would turn into a move nobody made.
                if moving:
                    self._record_move_end(manifest, clone, release, log)
            if restore is not None:
                log.done.append(
                    f"put {_rel(self.server_dir, clone)} back on {restore.from_sha[:7]}"
                    + (f" (release {restore.from_release})" if restore.from_release else "")
                )
                release_tag = restore.from_release
            else:
                log.done.append(
                    f"clone {manifest.source.url} → {_rel(self.server_dir, clone)}"
                    + (f" at release {release.tag}" if release is not None else "")
                )
                release_tag = release.tag if release is not None else ""
        if folder is not None or manifest.source is not None:
            # This app filled the folder, by either route, so both of the files
            # it writes INTO a checkout go in — and they are written here rather
            # than in a helper each branch calls, because the ledger row
            # `apply.py::install::touch` names this function and a walker that
            # stopped finding it would report a write site that had gone.
            url = manifest.source.url if manifest.source is not None else ""
            try:
                # `completed` is `False` for a new clone -- the folder is filled
                # and not one of the steps below has run -- and whatever it
                # already was for a clone this app has installed before. The
                # matching `True` is the last thing this function does, in
                # `_finish_claim()`, and between the two writes the claim is what
                # tells the Modules tab to keep offering Install (T68).
                # `client_files` carries T67's receipts for the copies ALREADY in
                # the user's client forward, because every write replaces the
                # whole record.
                write_clone_claim(
                    clone,
                    item_id=manifest.id,
                    url=url,
                    completed=was_completed,
                    client_files=previous_copies,
                    release=release_tag,
                )
                claimed = True

                def persist(files: Sequence[ClientCopy]) -> None:
                    # The same whole record, with the receipts as they stand: a
                    # player's file is never moved before this write (T262).
                    write_clone_claim(
                        clone,
                        item_id=manifest.id,
                        url=url,
                        completed=was_completed,
                        client_files=files,
                        release=release_tag,
                    )

                log.persist = persist
            except OSError as exc:
                # Never fatal — the clone is on disk and the rest of the install
                # is what the user asked for — but never silent either: without
                # the claim the NEXT install of this item is refused, and the
                # report is the only place that can say so in advance.
                why = _cannot_write(exc, clone)
                log.skipped.append(
                    f"{CLAIM_FILE}: could not be written {why}, so this app will not "
                    f"recognise {_rel(self.server_dir, clone)} as its own next time"
                )
            if manifest.type == "module":
                # CMake's CollectSourceFiles() silently skips a module without include.sh.
                include = clone / "include.sh"
                # `lexists`, not `exists`: a repository's `include.sh` that is a
                # link to nothing was "not there", and `touch()` follows a link
                # and made the file it points to, wherever that is (T530).
                if not os.path.lexists(include):
                    try:
                        include.touch()
                    except OSError as exc:
                        log.skipped.append(
                            f"include.sh: could not be made {_cannot_write(exc, clone)}, so the "
                            f"server build will leave {manifest.name} out"
                        )
                    else:
                        log.done.append("touch include.sh")
        if complete is not None:
            try:
                manifest = self._completed(manifest, clone, complete)
            except BaseException as exc:
                self._take_back_a_first_install(clone, first, exc, completing=True)
                raise
        sent = log.sql_sent
        try:
            self._refuse_checkout_links(manifest, clone, "install", vals)
            self._refuse_a_clash(manifest, clone)
            self._refuse_a_deploy_clash(manifest, clone)
            if complete is not None:
                self._refuse_a_players_addon(manifest, replace_addons, log)
            self._refuse_links(manifest, clone)
            self._check_hold()
            self._deploy(manifest, clone, log, first=first)
            self._check_hold()
            self._folders(manifest, log)
            self._lay_party_bridge(manifest, log)
            self._check_hold()
            self._patches(manifest, clone, vals, "install", log)
            self._rehash_deployed(manifest)
            # Both SQL passes are refused as one, BEFORE either runs: the guard's
            # own sentence says no rows were written, and after the install-time
            # pass that would be false of the configure-time one.
            if first_configure_sql:
                self._refuse_direct_sql_into_a_running_world(manifest, "configure")
            if restore is None:
                self._sql(manifest, clone, vals, "install", log, undo=undo)
            elif restore.sql:
                # D5: nothing is undone in the database, and the report says so.
                log.skipped.append(PUT_BACK_KEPT_SQL)
        except BaseException as exc:
            # Review round 2 of T684: a FIRST install refused after its deploy and before
            # any SQL (the running-world guard, mostly) takes its deployed files back and
            # puts the player's set-aside files back, with the record entry.
            if first and not log.sql_attempted and log.deployed:
                self._take_back_a_refused_deploy(manifest, exc)
            # T596 (Codex review): a FIRST install from a link or a folder that is
            # refused before any SQL was sent -- a link in the checkout, a clash,
            # the running-world guard, an unreadable ledger, a failed backup --
            # takes its new folder back, so the next press starts clean.
            if first and complete is not None and not log.sql_attempted:
                self._take_back_a_first_install(clone, first, exc, completing=False)
            raise
        if log.sql_sent > sent:
            self._record_database(manifest, vals, "install", log)
            if moving:
                # D5: a put-back runs no SQL, and its report says these were kept.
                module_moves.mark_sql(self.server_dir, module_moves.key(manifest.type, manifest.id))
        self._check_hold()
        self._conf(manifest, clone, vals, log, first=first)
        # Then the configure-time steps, as this item's first configure
        # (`_whens`): a value the person answered is written now, not left for
        # a `configure()` nothing calls. After `_conf()`, because a configure
        # patch may target the conf that step activates (`mod-ale`'s does),
        # which is the state a later `configure()` always finds.
        self._check_hold()
        self._patches(manifest, clone, vals, "configure", log)
        self._rehash_deployed(manifest)
        if first_configure_sql and restore is None:
            self._sql(manifest, clone, vals, "configure", log)
        try:
            self._check_hold()
            self._client(manifest, clone, log)
            self._dbc(manifest, clone, log)
        except BaseException as failure:
            # The player's files this run set aside go back before the failure is
            # told (cold review of T262); what could not is in the claim and named.
            left = self._put_asides_back(log)
            told = " ".join(left)
            if left and isinstance(failure, ApplyError):
                failure.args = (f"{failure} {told}",)
            elif left and isinstance(failure, OSError):
                # Its own type and number kept, so whatever reads them still can, and
                # the player's file named in the words the person reads.
                raise type(failure)(
                    failure.errno, f"{failure.strerror or failure}. {told}", failure.filename
                ) from failure
            elif left:
                logger.warning(f"after a failed install of {manifest.id}: {told}")
            raise
        if log.client_ran:
            # An update that no longer ships a file takes it back, with the player's
            # own file put back, before its receipts replace the old ones.
            now = {self._here(copy.path) for copy in log.client_copies}
            dropped = [
                copy
                for copy in previous_copies
                if self._here(copy.path) not in now and not copy.folder
            ]
            for copy in dropped:
                if not copy.addon:
                    self._take_back(copy, log)
            if any(copy.addon for copy in dropped):
                self._take_back_addon_files([c for c in dropped if c.addon], log, manifest.id)
            # Re-review: a player's folder whose add-on this item no longer writes goes back
            # now (by add-on name); one it still writes stays aside, recorded.
            writing = {c.addon for c in log.client_copies if c.addon and not c.folder}
            asides = [c for c in previous_copies if c.folder and c.addon not in writing]
            if asides:
                self._put_players_folders_back(asides, log, item_id=manifest.id, keep=writing)
                log.client_copies = [
                    c for c in log.client_copies if not (c.folder and c.addon not in writing)
                ]
            log.skipped.extend(log.client_left_behind)  # an install's report has no left_behind
            log.client_left_behind.clear()
        # No check here: every file is written by now, and stopping would only leave a complete
        # install marked unfinished.
        self._finish_claim(
            manifest,
            clone,
            url,
            claimed,
            log,
            log.client_copies if log.client_ran else previous_copies,
            release=release_tag,
        )
        if folder is None:
            self._record_settings(manifest, vals, log)
        self._remember(manifest, values, log)
        self._record_rebuild_owed(manifest, never_built=not was_completed, log=log)
        log.skipped.extend(rebuild_first(manifest.name, needed) for needed in log.rebuild_first)
        return self._report("install", manifest, log)

    def _record_rebuild_owed(self, manifest: Manifest, *, never_built: bool, log: _Log) -> None:
        """Record a C++ module's install as owing a build, in the server folder (T750).

        Last, after every step that can raise, like `_remember()`: an install that stopped
        records nothing. `never_built` is whether the install found no finished one of its
        own here, so its code is in no build yet.
        """
        if not manifest.build.rebuild:
            return
        problem = module_answers.record_rebuild_owed(
            self.server_dir, manifest, built_stamp(self.server_dir), never_built=never_built
        )
        if problem:
            log.skipped.append(
                f"{module_answers.ANSWERS_FILE}: the note that {manifest.name} waits for a "
                f"rebuild could not be saved ({problem}), so after a restart Yu'lon will not "
                "know it is not built yet"
            )

    def _record_settings(self, manifest: Manifest, vals: Mapping[str, str], log: _Log) -> None:
        """Write a settings-only mod's receipt, the one thing that says it is installed (T380).

        Last, after every step that can raise, like `_finish_claim()`: a receipt
        says the keys were written. Only the conf files that are there, because
        `_conf()` writes nothing into a missing one and has said so. Never fatal:
        the keys are written and the player is owed the report of it.
        """
        if not settings_only(manifest):
            return
        written = {
            file: keys
            for file, keys in settings_written(manifest, vals).items()
            if (self.server_dir / file).is_file()
        }
        if not written:
            return
        problem = module_answers.record_settings(self.server_dir, manifest, written)
        if problem:
            log.skipped.append(
                f"{module_answers.ANSWERS_FILE}: the settings were written, but the note that "
                f"{manifest.name} is installed could not be saved ({problem}), so its row will "
                "keep reading Not installed"
            )

    def _record_database(
        self, manifest: Manifest, vals: Mapping[str, str], when: When, log: _Log
    ) -> None:
        """Record a `database_receipt()` mod as in the database after an install, or not after
        a remove, once its SQL was sent and returned (T385).

        Right after the SQL, as `_run_relative()` records, and only when `_sql()`
        returned: a statement that raised leaves the record as it was. After a
        failed install that means none, and Install again is safe over whatever
        it left (the statements are re-runnable; the backup keeps the original
        values). After a failed restore the record stays, so Remove stays on
        offer. Never fatal: the SQL ran and the player is owed the report of it.
        """
        if not database_receipt(manifest):
            return
        values = (
            {prompt.key: vals[prompt.key] for prompt in manifest.prompts if prompt.key in vals}
            if when == "install"
            else None
        )
        problem = module_answers.record_applied(self.server_dir, manifest, values)
        if problem:
            state = "Not installed" if when == "install" else "Installed"
            log.skipped.append(
                f"{module_answers.ANSWERS_FILE}: the SQL ran, but Yu'lon's note that "
                f"{manifest.name} is {'in' if when == 'install' else 'out of'} the database "
                f"could not be saved ({problem}), so its row will keep reading {state}"
            )

    def _finish_claim(
        self,
        manifest: Manifest,
        clone: Path,
        url: str,
        claimed: bool,
        log: _Log,
        client_files: Sequence[ClientCopy] = (),
        *,
        release: str = "",
    ) -> None:
        """The ONE claim write that happens after the steps: this install finished (T68).

        LAST, after every step that can raise. `_sql()` is the one T68 was
        reported for -- the T7 direct-SQL guard refuses while the world runs --
        but deploy, patches, conf, client files and DBCs all leave through the
        same exception, and each of them leaves the clone on disk with its
        install unfinished. This is the one point reached only when all of them
        returned, so what the claim says is "every step ran" and not "the last
        step I thought of ran".

        **One call, not one call per fact, and that is the whole reason this is a
        method.** `write_clone_claim()` writes the WHOLE record, so a second
        after-the-steps write carrying its own key and defaulting this one's
        would erase whichever ran first. Anything else a step learns and the
        claim must carry goes into THIS call as another keyword -- never into a
        write of its own. T67's `client_files` receipts are the first such fact
        and they come in here: the copies this run landed if it landed any, and
        otherwise the ones the claim already carried, because a run that copied
        nothing into the client (no client folder set) has not taken back what
        an earlier run put there.

        `claimed` is False for a manifest this app never wrote a claim for (no
        source, no folder) and for one whose first write failed. Neither may be
        handed a record late: the first never had this app's handwriting on the
        folder, and for the second the report has already told the user the
        folder will not be recognised next time.
        """
        if not claimed:
            return
        try:
            write_clone_claim(
                clone,
                item_id=manifest.id,
                url=url,
                completed=True,
                client_files=client_files,
                release=release,
            )
        except OSError as exc:
            # Not fatal for the same reason the first write is not: the install
            # DID happen and the user is owed the report of it. The cost is one
            # row that keeps offering Install for an install that finished, and
            # pressing it re-runs steps this applier already re-runs from the
            # menu -- so the failure is visible and harmless, where raising here
            # would report a finished install as a failure. One write carries
            # both facts, so one failure loses both and says so twice.
            why = _cannot_write(exc, clone)
            if client_files:
                log.skipped.append(
                    f"{CLAIM_FILE}: the record of what went into your game client could not be "
                    f"written {why}, so removing {manifest.id} will leave those files in place"
                )
            log.skipped.append(
                f"{CLAIM_FILE}: the finished mark could not be written {why}, so "
                f"{_rel(self.server_dir, clone)} will keep offering Install"
            )

    def _record_move_start(self, manifest: Manifest, clone: Path, log: _Log) -> bool:
        """Write where a compiled module's clone is BEFORE an Update moves it (T557).

        Only `module`: the other families' clones are never compiled, so no
        build can fail on them and nothing may ever put them back. False, with
        the reason in the report, when HEAD cannot be read or the record cannot
        be written: the Update goes ahead, and a build that fails on it can only
        be put back by hand.
        """
        if manifest.type != "module":
            return False
        head: str | None = self._reader("head_sha", HeadReader)(clone)
        problem = (
            module_moves.record_start(
                self.server_dir,
                module_moves.key(manifest.type, manifest.id),
                head=head,
                release=clone_release(clone, item_id=manifest.id),
            )
            if head is not None
            else "git could not say which commit it is on"
        )
        if problem:
            log.skipped.append(
                f"{module_moves.MOVES_FILE}: Yu'lon could not note which version {manifest.id} "
                f"was on before this update ({problem}), so a build that fails on it will not "
                f"be put back by itself"
            )
            return False
        return True

    def _record_move_end(
        self,
        manifest: Manifest,
        clone: Path,
        release: upstream.Release | None,
        log: _Log,
    ) -> None:
        """Write where the clone landed, or drop the entry when it did not move (T557).

        A HEAD git cannot read leaves the entry as the write-ahead left it:
        `Move.unbuilt_at()` reads `to` as "wherever HEAD is, if not `from`".
        """
        head: str | None = self._reader("head_sha", HeadReader)(clone)
        if head is None:
            return
        problem = module_moves.record_end(
            self.server_dir,
            module_moves.key(manifest.type, manifest.id),
            head=head,
            release=release.tag if release is not None else "",
        )
        if problem:
            log.skipped.append(
                f"{module_moves.MOVES_FILE}: Yu'lon could not note where {manifest.id}'s update "
                f"landed ({problem})"
            )

    def update(
        self,
        manifest: Manifest,
        values: Mapping[str, str] | None = None,
        *,
        approved: UncheckedApproval | None = None,
    ) -> ApplyReport:
        """Fast-forward this module's clone and re-apply it — refusing anything a reset destroys.

        `install()` over a folder that is already a checkout IS the pull: the
        clone seam runs `git fetch` then `git reset --hard FETCH_HEAD` and
        re-applies the pin, and everything after it — deploy, patches, SQL,
        conf, client files — is what has to be redone once the source has
        moved. So this runs `install()` and does not reimplement any of it.

        **What it adds is the three questions `install()` does not ask, and it
        adds them here rather than inside `_require_own_clone()` on purpose.**
        That guard returns the moment this app's own claim reads `OWNED` —
        before `origin`, before `is_unmodified()` and before
        `no_local_commits()` — and for a FIRST install into a folder this app
        made that is right: there is nothing there to lose, and asking would
        cost a network round trip on every install. For an update the same
        silence is a `reset --hard` over work nobody looked at, which is the
        one thing T44's ticket says must not happen: "a dirty clone is not
        fast-forwarded".

        The three, in the order of what costs least and is most certain:

        1. **The repository.** The update never consults `CloneSpec.url`: the
           clone seam fetches whatever `origin` the checkout already has. So an
           app claim — a JSON file under a path this app can write — would
           otherwise authorise resetting a folder that is a DIFFERENT
           repository and then deploying this manifest's files, patching them
           and running its SQL over the result. A local read (`git remote
           get-url`), so it is asked first and both names go in the refusal.
        2. **The working tree.** `reset --hard` destroys precisely what `git
           status` reports, minus the two files this app itself put in the
           checkout: its own `CLAIM_FILE` (T66 — see `git._status_pathspec()`;
           until it was fixed that one untracked file refused an update on
           every clone this app had ever made) and an untracked, EMPTY
           `include.sh` it touched into a C++ module whose upstream ships none
           (T47 — `git._without_the_generated_include()`, which reads the
           status CODE so that a tracked `include.sh` somebody changed is still
           their work). Also a local read.
        3. **HEAD.** `status` compares the tree and the index against HEAD and
           says nothing about what HEAD itself carries, so a user who
           COMMITTED their work passes 1 and 2. `no_local_commits()` counts
           `FETCH_HEAD..HEAD` after running the update's own fetch, which is
           why it is asked LAST — it is the one that costs a round trip — and
           why it also refuses a remote that has REWOUND and a detached HEAD
           with commits of its own: all three are "HEAD carries something the
           new tip does not", counted the same way whoever put it there.

        `is True` throughout and never truthiness: `None` is "git could not be
        asked", which fails closed and says so in its own words. Telling an
        offline user that they have uncommitted changes is telling them
        something nobody established (`Ownership`'s three outcomes).

        A folder that is not there at all is refused rather than quietly
        installed: the press the user made was Update, and an Update that
        silently installs is a different action wearing the same button.

        **A fourth question for a module that follows its releases (T150):
        would this move it BACK?** Its update resets to the newest release's
        commit, and question 3 asks against the branch -- so a clone newer than
        the release passes all three and is reset backwards.
        `_refuse_a_step_back()` asks it, after the three and before anything is
        changed, and the commit it checked is handed to `install()`, which will
        not reset a checkout that has moved off it since. `approved` is the
        person's own yes to going ahead when neither the clone nor GitHub could
        answer (`ReleaseDirectionUnknown`), and holds for that HEAD and that
        release only (`UncheckedApproval`).
        """
        self._refuse_a_server_source(manifest)
        self._put_back_a_bridge(f"Update {manifest.name}")
        refusal = self._update_refusal(manifest)
        if refusal is not None:
            raise ApplyRefusal(refusal)
        release = self._release_for(manifest)
        checked = (
            self._refuse_a_step_back(manifest, release, approved=approved)
            if release is not None
            else None
        )
        with self._held(f"Update {manifest.name}"):
            return self.install(
                manifest,
                values,
                first_configure_sql=False,
                release=release,
                expect_head=checked,
                record_move=True,
            )

    def last_update(self, manifest: Manifest) -> LastUpdate | None:
        """The commit `manifest`'s clone was on before its last update, or None (T557).

        Two sources, in this order:

        1. **This app's record** (`module_moves`), while the clone's HEAD is
           still the update's recorded `to`: an update nobody has built since.
           A record with no `to` (the app died between the reset and the second
           write, or the write was lost) is NOT this: without a destination
           "any HEAD but `from`" would take a commit the player made by hand for
           the update, and a failed build would put the clone back over it. It
           falls through to the reflog, which refuses a hand commit.
        2. **git's reflog** (D4), for an update this app made before it kept the
           record: `reflog_update()`. Offered, never acted on by itself -- the
           record of whether that update was ever built is not there. Not when
           the commit it names is the tip a put-back left (`skipped`): after a
           put-back, the reflog's newest move is the put-back itself.

        Only `module`: no other family is compiled, so no build fails on it and
        a put-back would mean nothing. None when git cannot say where HEAD is.
        Reads git (`docker run` on a `ContainerGit` machine), so never on the
        GUI thread.
        """
        if manifest.type != "module":
            return None
        clone = self.clone_dir(manifest)
        head: str | None = self._reader("head_sha", HeadReader)(clone)
        if head is None:
            return None
        item = module_moves.key(manifest.type, manifest.id)
        ledger = module_moves.read(self.server_dir)
        move = ledger.moves.get(item) if ledger is not None else None
        if move is not None and move.to_sha is not None and move.to_sha == head:
            return LastUpdate(
                item_id=manifest.id,
                from_sha=move.from_sha,
                to_sha=head,
                source="ledger",
                from_release=move.from_release,
                sql=move.sql,
            )
        entries: tuple[ReflogEntry, ...] | None = self._reader("reflog", ReflogReader)(clone)
        old = reflog_update(entries or (), head)
        if old is None:
            return None
        skipped = ledger.skipped.get(item) if ledger is not None else None
        if skipped is not None and skipped.tip == old:
            return None
        return LastUpdate(item_id=manifest.id, from_sha=old, to_sha=head, source="reflog")

    def put_back(
        self,
        manifest: Manifest,
        values: Mapping[str, str] | None = None,
        *,
        last: LastUpdate,
        automatic: bool = False,
        complete: Completer | None = None,
    ) -> ApplyReport:
        """Put `manifest`'s clone back on `last.from_sha` and re-apply it there (T557).

        `complete` is the same hook `install()` takes (T596): an outside item whose
        update changed what its clone holds is read again at the older commit, so the
        manifest applied is the one that commit's files fit.

        `automatic` is the put-back a failed Rebuild makes by itself, as against the
        press on the row. Nothing here differs; a subclass's guard may (the Tortoise
        updater guard is for a press, and the next Rebuild restarts the world anyway).

        Update's own install over the folder (`_install(restore=...)`), with two
        differences: the clone step is `restore_rev()` -- `checkout --detach
        --force`, NO fetch, so a network fault that may be why the player is here
        cannot stop it -- and no SQL runs (D5). Deploy, patches, conf, client
        files and the claim (with `last.from_release` as its release) are the
        same steps.

        Refused, before anything changes, in this order:

        - HEAD is not `last.to_sha`: the clone moved since the update;
        - Update's own questions without the fetch (`_reset_cost(history=False)`):
          a different repository, or files changed in the folder. `--force`
          would throw such changes away, and there is no override: Remove is the
          way out (`PutBackRefused`).

        Once HEAD is on `from`, the update's tip is recorded as put back
        (`module_moves.skip()`): Check for updates does not offer it again
        (D2), and the record has no unbuilt move for this module any more.
        """
        clone = self.clone_dir(manifest)
        rel = _rel(self.server_dir, clone)
        if manifest.source is None or not (clone / ".git").is_dir():
            raise PutBackRefused(
                f"{manifest.id} is not installed here as a git checkout ({rel}), so there is "
                f"nothing to put back. Nothing was changed.",
                edited=False,
            )
        head: str | None = self._reader("head_sha", HeadReader)(clone)
        if head != last.to_sha:
            raise PutBackRefused(
                f"{manifest.id} moved since its last update (it is on "
                f"{head[:7] if head else 'a commit git could not read'}, not "
                f"{last.to_sha[:7]}), so Yu'lon did not put it back. Nothing was changed.",
                edited=False,
            )
        # `last` may have been read before the player committed on top, or from a
        # record that never knew where the update landed. HEAD is the update's
        # `to` only if the clone's own answer says so now: the record's `to`, or a
        # reflog whose every move at HEAD is an update's (a hand commit is not).
        # This is the local-commits question `Update` asks of a fetched tip, put
        # to the history git already has, because there is no fetch here.
        now = self.last_update(manifest)
        if now is None or (now.from_sha, now.to_sha) != (last.from_sha, last.to_sha):
            raise PutBackRefused(
                f"{manifest.id} has been changed since its last update (git no longer shows "
                f"that update as the latest thing that happened to it), so Yu'lon did not put "
                f"it back: that could throw away work done in the folder. Nothing was changed.",
                edited=False,
            )
        found = self._reset_cost(manifest, clone, history=False)
        if found is not None:
            raise PutBackRefused(
                _destroys_message(found, rel, manifest.id, manifest.source.url, "Putting back"),
                edited=found.fact is _Destroys.EDITED,
            )
        log = _Log()
        try:
            with self._held(f"Put back {manifest.name}"), self._says_the_database_is_up(log):
                return self._install(
                    manifest,
                    values,
                    log,
                    first_configure_sql=False,
                    expect_head=last.to_sha,
                    restore=last,
                    complete=complete,
                )
        finally:
            if self._reader("head_sha", HeadReader)(clone) == last.from_sha:
                problem = module_moves.skip(
                    self.server_dir,
                    module_moves.key(manifest.type, manifest.id),
                    tip=last.to_sha,
                )
                if problem:
                    logger.warning(f"{manifest.id} was put back, but not recorded: {problem}")

    def allow_put_back_tip(self, manifest: Manifest) -> str:
        """Offer `manifest`'s put-back version again: the player said update to it anyway (D2).

        "" when done, else why not. A record that cannot be written leaves the
        tip hidden; the Update that follows still runs.
        """
        return module_moves.clear_skip(
            self.server_dir, module_moves.key(manifest.type, manifest.id)
        )

    def unbuilt_updates(self) -> tuple[str, ...]:
        """The modules whose recorded update nobody has built yet, in the record's order (T557).

        Each read against its clone's HEAD (`Move.unbuilt_at()`), so a stale
        entry is not one. An unreadable record has none: fail closed.
        """
        ledger = module_moves.read(self.server_dir)
        if ledger is None:
            return ()
        waiting = []
        reader = self._reader("head_sha", HeadReader)
        for item, move in ledger.moves.items():
            family, _slash, item_id = item.partition("/")
            if family != "module" or not item_id:
                continue
            folder = self._folder_of("module", item_id)
            if move.unbuilt_at(reader(self.server_dir / CLONE_DIRS["module"] / folder)):
                waiting.append(item_id)
        return tuple(waiting)

    def _folder_of(self, kind: ManifestType, item_id: str) -> str:
        """The clone folder of an item known only by id (T861), or the id when nobody says."""
        if self.manifest_by_id is None:
            return item_id
        try:
            manifest = self.manifest_by_id(kind, item_id)
        except Exception as exc:  # boundary: an unreadable manifest is not a wrong path
            logger.info(f"no description of {kind}/{item_id} for its clone folder: {exc}")
            return item_id
        return item_id if manifest is None else clone_folder(manifest)

    def after_failed_build(
        self, named: Sequence[str], load: Callable[[str], Manifest | None]
    ) -> str:
        """Put back each module a failed build's errors name, and say what was done (T557 §1.3).

        Only the modules `named` (D6), and of those only one whose update this
        app recorded and nobody has built (`last_update()`'s "ledger"): an
        update known only from git's reflog is offered, never put back by itself
        (D4). Nothing is rebuilt (D1): the sentences end by naming the press.
        `load` gives the module's manifest by id, or None. Never raises: what it
        returns is added to a failure that is already being reported.
        """
        put: list[str] = []
        other: list[str] = []
        moved: set[str] = set()
        handled: set[str] = set()  # modules `other` already says something about
        owed = rebuilds_owed_now(self.server_dir)  # `<type>/<id>` -> in no build yet
        for item_id in named:
            manifest = load(item_id)
            last = self.last_update(manifest) if manifest is not None else None
            if manifest is None:
                # No manifest: a folder put into modules/ by hand, with no Modules-tab
                # row to press Remove on (review round 2).
                other.append(
                    f"The build stopped on an error in {item_id}. Yu'lon did not install "
                    f"{item_id}, so it did not change it. Your server is still running the "
                    f"build it had. To build without it, move the folder modules/{item_id} out "
                    f"of your server folder, then press {_REBUILD}."
                )
                continue
            if last is None and owed.get(f"{manifest.type}/{item_id}") is True:
                # T795: installed after the last build and never built. Nothing was put back
                # because there was nothing to put back; the server never had this module.
                other.append(
                    f"The build stopped on an error in {item_id}, which is new since your last "
                    f"build. Nothing was put back, because the build you have never had "
                    f"{item_id}: your server is still running that build. To build without "
                    f"{item_id}, press Remove on its row, then press {_REBUILD}."
                )
                continue
            if last is None:
                # Not "was not updated since your last build that worked": a module
                # installed since that build was never built at all (T689, City Bots).
                # What is true either way: there is no update of it to put back, and
                # Remove is the press that builds without it.
                other.append(
                    f"The build stopped on an error in {item_id}. Yu'lon has no update of "
                    f"{item_id} to put back, so it did not change it. Your server is still "
                    f"running the build it had. To build without {item_id}, press Remove on its "
                    f"row, then press {_REBUILD}."
                )
                continue
            if last.source != "ledger":
                handled.add(item_id)
                other.append(
                    f"The build stopped on an error in {item_id}. Its last update was made before "
                    f"Yu'lon kept track of updates, so Yu'lon did not put it back by itself. To "
                    f"build without that update, right-click {item_id} on the Modules tab, choose "
                    f"Put back the last update, then press {_REBUILD}."
                )
                continue
            try:
                self.put_back(manifest, last=last, automatic=True)
            except PutBackRefused as exc:
                handled.add(item_id)
                other.append(
                    f"The build stopped on an error in {item_id}. Yu'lon did not put it back, "
                    f"because files in its folder were changed after the update and putting it "
                    f"back would throw those changes away. Undo your changes, or press Remove on "
                    f"its row, then press {_REBUILD}."
                    if exc.edited
                    else f"The build stopped on an error in {item_id}. Yu'lon did not put it "
                    f"back: {exc}"
                )
                continue
            except Exception as exc:  # noqa: BLE001 - every failure here is one sentence
                logger.warning(f"could not put {item_id} back after a failed build: {exc}")
                handled.add(item_id)
                if self._reader("head_sha", HeadReader)(self.clone_dir(manifest)) == last.from_sha:
                    # git did move: the checkout is on the old version and a later step
                    # of putting it back (deploy, config, client files) failed.
                    other.append(
                        f"The build stopped on an error in {item_id}. {item_id} is back on "
                        f"{last.from_sha[:7]}, but the steps after that failed ({exc}), so its "
                        f"installed files may not match that version. To build without it, press "
                        f"Remove on its row, then press {_REBUILD}."
                    )
                else:
                    other.append(
                        f"The build stopped on an error in {item_id}. Yu'lon tried to put it back "
                        f"on {last.from_sha[:7]} and could not ({exc}). To build without it, press "
                        f"Remove on its row, then press {_REBUILD}."
                    )
                continue
            moved.add(item_id)
            put.append(
                f"The build stopped on an error in {item_id}, which was updated after your last "
                f"build that worked. Yu'lon put {item_id} back on the version it had before that "
                f"update ({last.from_sha[:7]})." + (f" {PUT_BACK_KEPT_SQL}" if last.sql else "")
            )
        waiting = [
            item_id
            for item_id in self.unbuilt_updates()
            if item_id not in moved and item_id not in handled
        ]
        said = list(put)
        if put and waiting:
            said.append(
                f"Your server is still running the build it had. Press {_REBUILD} to build your "
                f"other updates without {'it' if len(put) == 1 else 'them'}."
            )
        elif put:
            said.append(
                "Your server is still running the build it had, and nothing else is waiting to "
                "be built."
            )
        said.extend(other)
        if not put and waiting:
            # Nothing was put back, so the player is told which updates are still
            # waiting and how to take one out: when the error names no module at all,
            # and also when it names only modules that were not updated (the broken
            # one may be an update whose path the stream did not carry).
            lead = (
                "The build stopped, and the error does not say which module caused it."
                if not named
                else "Other modules are waiting to be built."
            )
            said.append(
                f"{lead} These modules were updated since your last build that worked: "
                f"{', '.join(waiting)}. To build without one of them, right-click it on the "
                f"Modules tab, choose Put back the last update, then press {_REBUILD}."
            )
        return " ".join(said)

    def _refuse_a_moved_head(self, manifest: Manifest, clone: Path, expected: str | None) -> None:
        """No reset of a checkout that moved after `update()` checked it (T150).

        Read right before the clone seam resets, because the check -- and a
        person's yes -- was about the commit the checkout was on THEN. A move
        in between is refused, not re-judged here: pressing Update again runs
        the whole check against where it is now, and asks again if it must.
        """
        if expected is None:
            return
        now = self._reader("head_sha", HeadReader)(clone)
        if now != expected:
            raise ApplyRefusal(
                f"{manifest.id}: this checkout moved from {expected[:7]} to "
                f"{now[:7] if now else 'a commit git could not read'} while Update was checking "
                f"it, so it was not reset. Nothing was changed; press Update to check it again."
            )

    def _refuse_a_step_back(
        self,
        manifest: Manifest,
        release: upstream.Release,
        *,
        approved: UncheckedApproval | None,
    ) -> str:
        """The HEAD a reset to `release` was checked from; raises unless it is no step back (T150).

        The clone answers first, with the very question "Check for updates"
        asked (`commits_behind(..., release=True)`), so the row and the press
        cannot disagree: under the release -- counted, uncounted or 0 -- goes
        ahead, and ahead of it, off its line or not contained in it is refused
        in the row's own sentence. `Behind.UNPLACED` is the shallow shape the
        clone cannot place, and there GitHub's compare is asked, base HEAD and
        head the release: nothing of HEAD's missing from the release goes
        ahead, anything missing is refused as ahead or off its line. A compare
        that does not answer -- offline, rate-limited, a HEAD GitHub has never
        seen -- is `ReleaseDirectionUnknown`, unless the person already said
        go ahead to this very HEAD and release. "Could not ask git" is refused:
        nothing was checked.
        """
        clone = self.clone_dir(manifest)
        reader = self._reader("commits_behind", BehindReader)
        placed: BehindCount = reader(clone, release.sha, release=True)
        head: str | None = self._reader("head_sha", HeadReader)(clone)
        if placed is None or head is None:
            raise ApplyRefusal(
                f"{manifest.id}: Yu'lon could not ask git whether release {release.tag} is newer "
                f"than this checkout, so it did not update it. Nothing was changed; try again."
            )
        if placed is Behind.UNPLACED:
            placed = self._placed_by_github(manifest, head, release, approved=approved)
        sentence = _NOT_UNDER_RELEASE.get(placed) if isinstance(placed, Behind) else None
        if sentence is not None:
            raise ApplyRefusal(
                f"{manifest.id}: {sentence.format(release=release.tag)}. Nothing was changed."
            )
        return head

    def _placed_by_github(
        self,
        manifest: Manifest,
        head: str,
        release: upstream.Release,
        *,
        approved: UncheckedApproval | None,
    ) -> BehindCount:
        """GitHub's answer for a clone its own graph could not place, spelled as git's.

        A count stands for "under it" (it is only compared with the refusals),
        and `AHEAD_OF_RELEASE` / `OFF_RELEASE` for the two refusals -- the one
        spelling the Check's row uses too (`_github_placed()`, T148), so the
        row and the press cannot place the same clone differently. No answer
        raises `ReleaseDirectionUnknown`, or is `0` when the person already said
        yes to this HEAD and this release -- a yes about any other pair is not
        one, and they are asked again about this one.
        """
        source = manifest.source
        slug = upstream.github_slug(source.repo) if source is not None else None
        said = self._compare_commits(slug, head, release.sha) if slug is not None else None
        if said is None:
            asking = UncheckedApproval(head=head, release=release)
            if approved == asking:
                logger.info(f"updating {manifest.id} to {release.tag} unchecked, on the user's yes")
                return 0
            short = head[:7]
            raise ReleaseDirectionUnknown(
                f"{manifest.id}: Yu'lon could not check whether release {release.tag} is newer "
                f"than this checkout. Nothing was changed.",
                f"Yu'lon could not check whether updating {manifest.id} to release "
                f"{release.tag} would move it backwards. This shallow checkout cannot show "
                f"whether its commit ({short}) is older than the release, and GitHub did not "
                f"answer. If the folder is newer than the release, Update resets it back to "
                f"{release.tag}.\n\nUpdate anyway?",
                asking,
            )
        return _github_placed(said, release=True)

    def _update_refusal(self, manifest: Manifest) -> str | None:
        """Why this clone must not be fast-forwarded, in the user's words, or `None`.

        A sentence rather than an enum, unlike `_adoption_refusal()`: every one
        of these is raised by exactly one caller and read by exactly one
        person, where an adoption refusal is a fact three branches of
        `_require_own_clone()` share.
        """
        clone = self.clone_dir(manifest)
        rel = _rel(self.server_dir, clone)
        if manifest.source is None:
            return (
                f"{manifest.id} is not cloned from anywhere, so there is nothing to update. "
                f"Nothing was changed."
            )
        if not (clone / ".git").is_dir():
            return (
                f"{manifest.id} is not installed here as a git checkout ({rel}), so there is "
                f"nothing to update. Install it first. Nothing was changed."
            )
        found = self._reset_cost(manifest, clone)
        if found is None:
            return None
        return _destroys_message(found, rel, manifest.id, manifest.source.url, "Updating")

    def _reset_cost(
        self, manifest: Manifest, clone: Path, *, repository: bool = True, history: bool = True
    ) -> _Reset | None:
        """What a `git reset --hard` over `clone` would cost, or `None` for nothing.

        The three questions, in one place, for the two callers that run that
        reset: `update()` through `_update_refusal()`, and `install()` through
        `_costly_reset()` (T47 — until then only one of them asked, over the
        very same folder). The order is the order of what costs least and is
        most certain, and it is argued in `update()`'s docstring.

        `is True` / `is not True` throughout and never truthiness: `None` out of
        a seam is "git could not be asked", which fails closed under its own
        name rather than telling an offline user they have uncommitted changes.

        Two questions can be switched off, and both switches belong to
        `install()`:

        - `repository=False` is "the user has already been shown the two
          repository names and said replace it anyway". Only that question is
          dropped; the tree and HEAD are still asked, so an agreement to replace
          a DIFFERENT repository is never also an agreement to throw away
          uncommitted work in it.
        - `history=False` is `replacement_question()`, which runs on the GUI
          thread before any job is queued and so may not fetch. Dropping the
          HEAD question there can only make the question ASKED where the
          install would then refuse — a refusal after a Yes, which changes
          nothing on disk — never the reverse.

        A manifest with no `source` has no repository to be a checkout of, so
        the first question and `no_local_commits()`'s branch have nothing to
        compare against and the folder is judged on its working tree alone.
        """
        source = manifest.source
        url = source.url if source is not None else ""
        remote = self.remote_url(clone) if url else ""
        if url and repository:
            if remote is None:
                return _Reset(_Destroys.REPO_UNSEEN, "")
            if not same_repo(remote, url):
                return _Reset(_Destroys.OTHER_REPO, remote)
        known = remote or ""
        clean = self.unmodified(clone, ".")
        if clean is not True:
            return _Reset(_Destroys.EDITED if clean is False else _Destroys.TREE_UNSEEN, known)
        if source is None or not history:
            return None
        nothing_of_theirs = self.no_local_commits(clone, source.branch)
        if nothing_of_theirs is not True:
            return _Reset(
                _Destroys.COMMITTED if nothing_of_theirs is False else _Destroys.HISTORY_UNSEEN,
                known,
            )
        return None

    def _costly_reset(self, manifest: Manifest, clone: Path, replacing: bool) -> None:
        """Refuse an install that would `reset --hard` over a checkout worth keeping (T47).

        `_require_own_clone()` answers *whose folder is this*; it returns the
        moment this app's own claim reads `OWNED` and never asks whether there
        is anything in it worth keeping. For a FIRST install that is right —
        case 0 has nothing to lose, and this method returns at its first line
        for it, so the ordinary install grows no question and no round trip.
        For an install over a checkout that is already there it was a silent
        `git reset --hard` over somebody's work, which is the one thing T44's
        ticket says must not happen — and the same folder, one button over,
        already refused it.

        Reachable and reached: "Install Selected Module" on the Modules tab's
        context menu is offered for a row whose clone exists (the row BUTTON is
        not, which is why T44 recorded this as unreachable from there), and both
        custom-module routes derive an id that may already name a clone.

        `replacing` is the user's own answer to `replacement_question()`, and it
        buys exactly one of the three questions: the two repository names were
        put to them and they said go ahead. It never buys the other two —
        `_reset_cost()` still asks them — so a Yes to "replace this checkout of
        another repository" is not a Yes to deleting uncommitted work in it.
        """
        if not (clone / ".git").is_dir():
            return
        found = self._reset_cost(manifest, clone)
        if replacing and found is not None and found.fact is _Destroys.OTHER_REPO:
            # **`is OTHER_REPO` is load-bearing, and my first reading of it was
            # wrong** (review, round 1). The repository question has TWO
            # refusals, not one: `REPO_UNSEEN` is git declining to say what the
            # folder is a checkout of, and `repository=False` drops both. So
            # without this line an agreement to replace a NAMED repository
            # would also wave through the folder whose name nobody could read —
            # the fail-closed answer being spent on a question the user was
            # never shown. Only the fact they were actually asked about is
            # re-asked without.
            found = self._reset_cost(manifest, clone, repository=False)
        if found is None:
            return
        url = manifest.source.url if manifest.source is not None else ""
        raise ApplyRefusal(
            _destroys_message(found, _rel(self.server_dir, clone), manifest.id, url, "Installing")
        )

    def replacement_question(self, manifest: Manifest) -> str | None:
        """What a user must agree to before installing over the clone already at this path.

        `None` means there is nothing to ask about: no clone, a clone this app
        did not make (which `_require_own_clone()` refuses outright, and a
        refusal is not a question — T41/T142 are not weakened by anything here),
        a clone of the repository this manifest names, or one the install is
        going to refuse anyway.

        A sentence rather than a raised error, because the only honest answer
        comes from the person: `modules/<id>` is named for an id, two different
        repositories can carry the same module name, and a clean checkout of
        another one at that path is either a fork the user has finished with or
        the one they meant to keep. This app cannot tell, and resetting it
        unasked is T47.

        **It asks git nothing that leaves this machine.** `history=False`: the
        caller is a view, on the GUI thread, before any job is queued, and a
        `git fetch` there would freeze the window for as long as the network
        takes. The HEAD question is asked by `_costly_reset()` inside the run,
        so a clone that also carries commits of its own is refused after a Yes
        rather than replaced — a refusal that changes nothing on disk.
        """
        clone = self.clone_dir(manifest)
        if manifest.source is None or not (clone / ".git").is_dir():
            return None
        if read_clone_claim(clone, item_id=manifest.id) is not Ownership.OWNED:
            return None
        found = self._reset_cost(manifest, clone, history=False)
        if found is None or found.fact is not _Destroys.OTHER_REPO:
            return None
        if self._reset_cost(manifest, clone, repository=False, history=False) is not None:
            # The repository is not the only thing wrong with this folder, and a
            # question whose Yes leads straight to a refusal is worse than the
            # refusal: it reads as though answering it were enough. The install
            # says which of the other questions stopped it, in its own words.
            return None
        rel = _rel(self.server_dir, clone)
        return (
            f"{rel} is a checkout of {found.remote}, not of {manifest.source.url}.\n\n"
            f"Installing {manifest.id} here resets that folder to a fresh copy of "
            f"{manifest.source.url}. Anything in it that "
            f"{found.remote} does not have is lost.\n\nReplace it?"
        )

    def configure(self, manifest: Manifest, values: Mapping[str, str] | None = None) -> ApplyReport:
        """Re-apply the value-bearing steps: configure-time patches/SQL and conf keys.

        **Nothing in the shipped app calls this yet** — every `.configure(` in
        the tree is in a test (grepped, 2026-09-01). The ownership guard below
        is correct and it is not live protection for anything a user can press:
        the Modules tab binds Install and Remove only. Kept because the manifest
        primitive it applies is real and its UI is a roadmap item, but do not
        count it when reasoning about what actually guards a user today.
        """
        with self._held(f"Configure {manifest.name}"):
            return self._configure(manifest, values)

    def _configure(self, manifest: Manifest, values: Mapping[str, str] | None) -> ApplyReport:
        vals = self._values(manifest, values)
        log = _Log()
        self._check_values(manifest, "configure", vals, log)
        clone = self.clone_dir(manifest)
        if clone.exists() and any(p.in_clone and p.when == "configure" for p in manifest.patches):
            # The third writer through `clone_dir()`, and the smallest: an
            # `in_clone` patch edits a file INSIDE the checkout. It cannot
            # delete anything, but it is still this app rewriting a line in a
            # file it did not put there, so it asks the same question. Gated on
            # the manifest actually having such a patch: a refusal about a
            # folder this run would never touch would be a refusal about
            # nothing.
            self._require_own_clone(manifest, clone, "configure")
        self._refuse_checkout_links(manifest, clone, "configure", vals)
        self._check_hold()
        self._patches(manifest, clone, vals, "configure", log)
        self._rehash_deployed(manifest)
        self._sql(manifest, clone, vals, "configure", log)
        self._check_hold()
        self._conf(manifest, clone, vals, log)
        self._remember(manifest, values, log)
        return self._report("configure", manifest, log)

    def remove(self, manifest: Manifest, values: Mapping[str, str] | None = None) -> ApplyReport:
        """Run remove-time patches/SQL, delete deployed files and the clone. DB rows are kept.

        A relative manifest (`reapplies_on_top()`) divides by the values its
        applied record holds (T115) -- what the database was multiplied by --
        ahead of the remembered answers, which T104 keeps after a Remove and so
        cannot say that. Values the caller hands in still win: the Modules tab
        asks only when there is no usable record, and then a person answered.
        """
        self._refuse_a_server_source(manifest)
        self._refuse_a_route_item_that_is_more(manifest)
        with self._held(f"Remove {manifest.name}"):
            return self._remove(manifest, values)

    def _remove(self, manifest: Manifest, values: Mapping[str, str] | None) -> ApplyReport:
        vals = self._values(manifest, values)
        relative = reapplies_on_top(manifest)
        applied, _why = self.applied_record(manifest) if relative else (None, "")
        vals.update(applied or {})
        vals.update(values or {})
        log = _Log()
        self._check_values(manifest, "remove", vals, log)
        clone = self.clone_dir(manifest)
        self._settle_a_stopped_swap(clone)
        if clone.exists():
            # Before the SQL, not next to the `rmtree` below: a refusal must
            # leave the install exactly as it was, and remove-time SQL is not
            # undoable. The same guard as `install()`, because the exposure is
            # the same one and worse — that `rmtree` needs no git seam to
            # destroy a directory whose only crime is matching a catalog id.
            self._require_own_clone(manifest, clone, "remove")
        self._refuse_checkout_links(manifest, clone, "remove", vals)
        self._check_hold()
        self._patches(manifest, clone, vals, "remove", log)
        rebuilds_owed_now(self.server_dir)  # T750 round 2: every load settles what a build did
        sent = log.sql_sent
        self._sql(manifest, clone, vals, "remove", log)
        if log.sql_sent > sent:
            self._record_database(manifest, vals, "remove", log)
        # T753 round 2: after the SQL, so a remove step that fails leaves the conf as the
        # install wrote it; the record goes only once the whole Remove went through (below).
        self._restore_conf(manifest, log)
        if self.sql_backup is not None and any(
            step.when == "install" and step.applied_by == "direct" for step in manifest.sql
        ):
            # T596 (owner, 2026-10-08): Remove keeps an outside item's database
            # changes and names the backup taken before them; there is no undo.
            named = self.sql_backup.named(manifest)
            if named:
                log.kept_database.append(named)
        if settings_only(manifest):
            # T380: the settings are back, so the receipt that said they were
            # changed goes, and a removed mark (T392) is left in its place so
            # values set back by hand do not read as the install again. A legacy
            # install has no receipt and gets the mark too.
            problem = module_answers.record_settings(self.server_dir, manifest, None)
            if problem:
                log.skipped.append(
                    f"{module_answers.ANSWERS_FILE}: the settings were put back, but the note "
                    f"that {manifest.name} is installed could not be cleared ({problem}), so its "
                    "row will keep reading Installed"
                )
        self._check_hold()
        if not self._undeploy_recorded(manifest, log):
            for step in manifest.deploy:
                self._check_hold()
                self._undeploy(step, clone, log)
        self._check_hold()
        self._take_back_party_bridge(manifest, log)
        self._unfolders(manifest, log)
        # T67, and BEFORE the `rmtree` below: the receipts that say which client
        # files are this app's own live in the clone's claim file.
        self._check_hold()
        self._unclient(manifest, clone, log)
        if clone.exists():
            # T751, before the `rmtree` below: the module's own uninstall SQL is in the clone.
            log.uninstall_sql.extend(_uninstall_scripts(manifest, clone))
            # T49: not `shutil.rmtree`. Git writes packs read-only on Windows and
            # a bare rmtree stops at the first one, having already deleted an
            # unknown part of the checkout. Reported from a real install:
            # `remove sod FAILED: [WinError 5] Access is denied: ...\\pack-2623....idx`.
            self._check_hold()
            rmtree.remove_tree(clone)
            log.done.append(f"rm -r {_rel(self.server_dir, clone)}")
        # T867-D D1: after the clone is gone, so the way out every kept bridge
        # row names -- Remove and add mod-ale again -- actually clears it.
        self._forget_a_bridge_record(manifest)
        if manifest.build.rebuild:
            # T750: a module that is gone owes no build of its own, and nothing that
            # requires it can be installed until it is back.
            problem = module_answers.forget_rebuild_owed(
                self.server_dir, manifest, built_stamp(self.server_dir)
            )
            if problem:
                log.skipped.append(
                    f"{module_answers.ANSWERS_FILE}: Yu'lon could not forget that "
                    f"{manifest.name} waited for a rebuild ({problem})"
                )
        # T753 round 2: last, so a Remove stopped by a later step keeps what to put back.
        problem = module_answers.forget_conf_before(self.server_dir, manifest)
        if problem:
            log.skipped.append(
                f"{module_answers.ANSWERS_FILE}: Yu'lon could not forget the values from before "
                f"{manifest.name} ({problem})"
            )
        # T557, after the remove: an update or a skipped version of a module
        # that is gone says nothing about the next install of it.
        problem = module_moves.drop(self.server_dir, module_moves.key(manifest.type, manifest.id))
        if problem:
            log.skipped.append(
                f"{module_moves.MOVES_FILE}: Yu'lon could not forget {manifest.id}'s last update "
                f"({problem})"
            )
        return self._report("remove", manifest, log)

    # -- filling the clone from somewhere that is not git ------------------

    def _settle_a_stopped_swap(self, clone: Path) -> None:
        """Put back a module copy a stopped "Install from folder" left aside (T538 cold review).

        Before anything reads `clone`'s claim: read from an empty `modules/<id>`, it
        has no receipts, so an Install would rewrite the claim without them and a
        Remove would leave in the player's client every file the module put there.

        Raises:
            ApplyError: the old copy could not be put back; it is still aside, whole.
        """
        try:
            folder_swap.settle(clone)
        except OSError as exc:
            raise ApplyError(
                f"{_rel(self.server_dir, clone)} was left aside by a copy that stopped, and "
                f"could not be put back ({exc}). It is kept whole in "
                f"{_rel(self.server_dir, folder_swap.places(clone)[1])}. Nothing else was changed."
            ) from exc

    def _copy_folder(self, folder: FolderSource, clone: Path, log: _Log) -> None:
        """Run the copier, and refuse anything short of a folder at the clone path.

        Two failures, one vocabulary. `OSError` — an unreadable source, a full
        disk, a permission — becomes `ApplyError`, exactly as `GitError` does
        for a clone: every caller of `install()` handles that one type, and a
        bare `PermissionError` reaching the Modules tab arrives as an unhandled
        worker exception rather than as a report line.

        And a copier that returned having put NOTHING at `clone` is refused
        too, rather than believed. It is the failure that costs most if it is
        not caught here: the very next statements write this app's claim into
        that path and touch `include.sh` in it, so the run would go on to
        manufacture the evidence that the folder is a module this app
        installed — and report a rebuild for content that is not there. The
        check is `is_dir()` on the destination, which is the one thing every
        implementation of this seam must have produced.
        """
        was_there = clone.is_dir()
        try:
            folder.copier(folder.path, clone)
        except OSError as exc:
            if was_there and not clone.is_dir():
                # T538: a copier that set the module aside and could not put it back
                # says where it is; "Nothing was changed" would be false here.
                raise ApplyError(
                    f"{folder.path} could not be copied into "
                    f"{_rel(self.server_dir, clone)}, and the module is not there now: {exc}."
                ) from exc
            raise ApplyError(
                f"{folder.path} could not be copied into "
                f"{_rel(self.server_dir, clone)}: {exc}. Nothing was changed."
            ) from exc
        if not clone.is_dir():
            raise ApplyRefusal(
                f"copying {folder.path} left nothing at {_rel(self.server_dir, clone)}, so there "
                f"is no module there to install. Nothing was changed."
            )
        log.done.append(f"copy {folder.path} → {_rel(self.server_dir, clone)}")

    def _completed(self, manifest: Manifest, clone: Path, complete: Completer) -> Manifest:
        """The completer's manifest, once it is still a manifest for the SAME item.

        `id`, `type` and `game` are the three fields everything already done
        depends on: `clone_dir()` is built from `type` and `id`, so they name
        the folder that has just been filled and the claim written inside it,
        and `game` is which install this manifest belongs to at all. A completer
        that changed one of them would have this run report an install of an
        item nothing installed, over another item's clone — so the difference is
        raised rather than relabelled.

        Only those three. A completer's whole job is to add conf files, SQL
        steps and the rest from what it found on disk, and checking those would
        be checking that it did nothing.

        Exceptions out of `complete` itself are NOT wrapped: this seam is the
        caller's own derivation code rather than a subprocess or a filesystem,
        and its failures are its own to name. `_copy_folder()` wraps `OSError`
        because a copier IS the filesystem.
        """
        finished = complete(manifest, clone)
        changed = [
            f"{field} ({getattr(manifest, field)!r} → {getattr(finished, field)!r})"
            for field in ("id", "type", "game")
            if getattr(finished, field) != getattr(manifest, field)
        ]
        if changed:
            raise ApplyRefusal(
                f"{manifest.id}: finishing this manifest from what is at "
                f"{_rel(self.server_dir, clone)} changed {', '.join(changed)}, so it is no longer "
                f"the item that was installed there. Nothing further was changed."
            )
        if is_route_item(manifest):
            # T613 review round 1: whichever completer ran, on Install, Update or a
            # put-back, a route item comes out of it holding add-ons alone.
            carried = addon_only_problems(finished)
            if not is_route_item(finished):
                carried.append("no mark of the add-on route")
            if carried:
                raise CompletionRefused(
                    f"{manifest.name} is not only a client add-on now: it carries "
                    f"{', '.join(carried)}, and Yu'lon's add-on route installs add-ons alone."
                )
        return finished

    def _take_back_a_refused_deploy(self, manifest: Manifest, exc: BaseException) -> None:
        """Undo a refused first install's deploy by its record, and say so (review round 2).

        Never raises: the refusal being raised is what the player must read. A hold lost
        meanwhile stops the take-back at its first step, and then nothing is claimed.
        """
        try:
            took = self._undeploy_recorded(manifest, _Log())
        except Exception as failed:  # noqa: BLE001 - the refusal is what is reported
            logger.warning(f"could not take back {manifest.id}'s deployed files: {failed}")
            return
        if took and isinstance(exc, ApplyError):
            exc.args = (
                f"{exc} The files {manifest.name} had copied into your server folder were "
                "taken back, and any of yours it had set aside are in place again.",
                *exc.args[1:],
            )

    def _take_back_a_first_install(
        self, clone: Path, first: bool, exc: BaseException, *, completing: bool
    ) -> None:
        """Take a first install's folder back, and say so in the refusal (T596).

        Only a FIRST install's: a folder that was there before this press held
        the player's earlier install of the same item, and deleting it would be a
        Remove nobody pressed. Its claim and receipts went with the folder, so
        nothing else of this press is left behind. A `CompletionRefused` sentence
        is finished here ("Nothing was changed."); any other refusal gets a
        clause saying the folder went back.
        """
        rel = _rel(self.server_dir, clone)
        ending = f"{rel} now holds what was just fetched; nothing else was changed."
        if not completing:
            ending = f"{rel}, which this press had just made, was taken back."
        if first and os.path.lexists(clone):
            try:
                rmtree.remove_tree(clone)
                if completing:
                    ending = "Nothing was changed."
            except OSError as gone:
                ending = (
                    f"{rel}, which this press made, could not be removed ({gone}); delete it "
                    "before trying again."
                )
                logger.warning(f"could not take back {clone} after a refused completion: {gone}")
        elif first and completing:
            ending = "Nothing was changed."
        if isinstance(exc, CompletionRefused) or (not completing and isinstance(exc, ApplyError)):
            exc.args = (f"{exc} {ending}", *exc.args[1:])

    # -- the answers -------------------------------------------------------

    @contextmanager
    def _says_the_database_is_up(self, log: _Log) -> Iterator[None]:
        """Say so when an install stops after its exists check started the database (T476).

        T396 starts a stopped database alone so the answer is really checked.
        An install refused after that said "Nothing was changed" and left the
        database running, with only the header to show it. So an `ApplyError`
        raised in this block, after `_check_exists()` had to start it
        (`log.database_started`), ends with `DATABASE_LEFT_UP`; one that was
        already up adds nothing. The same exception is raised again, its type
        and detail kept, so `_module_failed()` reads it as before.

        Said, not stopped (cold review): stopping it here took no hold, so it
        could take the database from under a Start or a Backup pressed while
        the check ran -- neither waits for a module job. Any other exception
        passes through untouched.
        """
        try:
            yield
        except ApplyError as exc:
            if log.database_started:
                exc.args = (f"{exc} {DATABASE_LEFT_UP}", *exc.args[1:])
            raise

    def _check_values(
        self,
        manifest: Manifest,
        action: When,
        vals: Mapping[str, str],
        log: _Log,
        *,
        defer_exists: bool = False,
    ) -> None:
        """Refuse an answer this action cannot use, BEFORE anything is written.

        This used to happen at the end. `install()` cloned the repository, wrote
        `include.sh`, ran the deploy and the patches, and only reached the
        missing value inside `_conf()` — so a `mod-ah-bot-plus` install with no
        GUID left a full checkout at `modules/mod-ah-bot-plus` on disk and
        reported `conf AuctionHouseBot.GUIDs: no value for {bot_guid}`. Half an
        install is worse than none of one: the next attempt then meets the
        ownership guard over a folder this app itself abandoned.

        Nothing here writes, and the two things it reads are the answers it was
        handed and (through `_check_exists`) the server's own database.
        """
        db_asked = [False]  # the database is started for the checks at most once
        for prompt in required_prompts(manifest, action):
            value = vals.get(prompt.key)
            if value is None:
                raise ApplyRefusal(
                    f"{manifest.id}: {prompt.question} — no value for {{{prompt.key}}}. "
                    f"Nothing was changed."
                )
            problem = check_answer(prompt, value)
            if problem:
                raise ApplyRefusal(
                    f"{manifest.id}: {prompt.question} — {problem}, and {value!r} is not. "
                    f"Nothing was changed."
                )
            self._check_exists(manifest, prompt, vals, log, db_asked, defer_exists=defer_exists)

    def _check_exists(
        self,
        manifest: Manifest,
        prompt: Prompt,
        vals: Mapping[str, str],
        log: _Log,
        db_asked: list[bool] | None = None,
        *,
        defer_exists: bool = False,
    ) -> None:
        """Ask the database whether the thing this answer names is really there.

        Three outcomes, and the difference between the last two is the whole
        point of writing it this way:

        * a row came back — nothing is said, the install goes on;
        * **no row came back** — the answer is refused by name, because a GUID
          that matches no character is not an error inside the AH bot module,
          it is a module that silently posts nothing;
        * **the question could not be put** — no reader on this seam, or the
          query itself failed — which is reported in `skipped` and does NOT
          refuse. A database is legitimately stopped while a module is being
          installed, and an install that a stopped server can veto would be a
          worse defect than the one this check is here for.

        T396: where the caller handed over a way to start the database, it is
        started alone first (once, before the first question), so a stopped
        database is no longer a reason to skip the check. If it will not start
        the install is refused before anything is written: a check that cannot
        be made, over a module whose answer a wrong value silently breaks, is
        not one to wave through and then run again on the next press.
        """
        check = prompt.exists
        if check is None:
            return
        if prompt.kind == "character" and prompt.multi:
            # A list is asked one GUID at a time, so a comma never reaches a query and the
            # refusal names the GUID that is missing, not the list.
            for guid in vals[prompt.key].split(","):
                self._check_exists(
                    manifest,
                    prompt.model_copy(update={"multi": False}),
                    {**vals, prompt.key: guid},
                    log,
                    db_asked,
                    defer_exists=defer_exists,
                )
            return
        unsafe = sorted(
            key
            for key in _fields(check.query) | _fields(check.missing)
            if not _SAFE_IN_QUERY.fullmatch(vals.get(key, ""))
        )
        if unsafe:
            raise ApplyRefusal(
                f"{manifest.id}: {', '.join(unsafe)} cannot be used in a database question "
                f"(letters, digits, dot, dash and underscore only). Nothing was changed."
            )
        if defer_exists:
            # T679: a move-in installs its modules BEFORE the old server's characters are
            # loaded, so the question would read an empty database and refuse the answer.
            # The answer is the old server's own, carried in its answers file, and is not
            # proved here. Said (DEFERRED_EXISTS_NOTE), not asked, and the database is not
            # even started for it.
            log.skipped.append(f"{prompt.key}={vals[prompt.key]}: {DEFERRED_EXISTS_NOTE}")
            return
        if not isinstance(self.sql, SqlReader):
            log.skipped.append(
                f"{prompt.key}={vals[prompt.key]}: NOT checked against the database "
                f"(this install has no database reader), so a wrong answer here will look "
                f"like a module that does nothing"
            )
            return
        if db_asked is not None and not db_asked[0] and self._start_database is not None:
            db_asked[0] = True
            try:
                started = self._start_database()
            except Exception as exc:  # noqa: BLE001 - any failure to start is one answer here
                raise _kept(
                    exc,
                    f"{manifest.id}: the database could not be started to check "
                    f"{prompt.question!r}. {exc} Nothing was changed.",
                ) from exc
            if started:
                log.database_started = True
                if _STARTED_DB_LINE not in log.done:
                    log.done.append(_STARTED_DB_LINE)
        statement = _render(check.query, vals, f"prompt {prompt.key}")
        try:
            rows = self.sql.query(check.db, statement)
        except Exception as exc:  # noqa: BLE001 - every seam failure is one answer here
            logger.warning(f"could not check {prompt.key} against {check.db}: {exc}")
            why = _cannot_write(exc, self.server_dir) if isinstance(exc, OSError) else f"({exc})"
            log.skipped.append(
                f"{prompt.key}={vals[prompt.key]}: NOT checked against the database "
                f"{why}, so a wrong answer here will look like a module that does nothing"
            )
            return
        if not rows.strip():
            raise ApplyRefusal(
                f"{manifest.id}: {_render(check.missing, vals, f'prompt {prompt.key}')}. "
                f"Nothing was changed."
            )

    def character_roster(self, entry: CatalogEntry) -> character_pick.Roster:
        """This server's characters for a `character` question, read through this applier's seams.

        Starts the database alone first where this applier can (T396's seam), as the
        does-it-exist check does, under the server's cross-process hold as an install is
        (T568). It is not stopped again: `Roster.database_started` lets the caller say it is
        still running (`DATABASE_LEFT_UP`, as T476 does). Run on a worker: it is a docker exec.
        """
        try:
            with self._held(f"List the characters of {entry.name}"):
                return character_pick.read_roster(
                    self.sql, entry, self.server_dir, start_database=self._start_database
                )
        except ApplyError as exc:
            return character_pick.Roster(problem=str(exc))

    # -- the guard ---------------------------------------------------------

    def _conflict_refusal(self, manifest: Manifest) -> str | None:
        """Why this cannot be installed beside what is already here, or `None`.

        `conflicts_with` had been in the schema, in the catalog and in a test
        that asserts it round-trips, and NOTHING read it (T53). Yu'lon installed
        `mod-ah-bot` and `mod-ah-bot-plus` together and the user discovered it
        when the linker stopped 21 minutes into a rebuild with `multiple
        definition of Addmod_ah_botScripts()`. A declaration nothing acts on is
        worse than no declaration: it reads, to anyone auditing the catalog, as
        a guarantee that was being kept.

        Asked of the DISK, never of the declaration. Four of the mods name each
        other (buff/xbuff/nerf/baby-mobs), so a check that refused on the
        presence of a conflict rather than of the conflicting CLONE would make
        all four uninstallable. Those four leave no clone, so for them the disk
        is the answers file's record (`installed_modules()`, T121): until that,
        this never saw one, and Baby Mobs then Buff Mobs stacked.

        Every family folder is searched rather than this manifest's own. Ids are
        unique across the catalog, the two known pairs are same-family, and a
        conflict that reaches across families -- an ale script against the
        module it shadows -- is exactly the one a same-family check would miss.
        """
        # An answers file that cannot be read is refused before this, for a mod
        # whose state IS that file: `install()` asks `_undo_values()` first, and
        # `reapply_refusal()` says so (T121 fix wave, Codex high).
        read = module_answers.recorded_keys(self.server_dir)
        if not manifest.conflicts_with:
            return None
        # T121: the four mob multipliers leave no folder, so the record is what
        # says one of them is in the database. Asked first: it has no seat to open.
        applied, pending = read.applied, read.pending
        for other, kind in conflicting_installed(manifest, installed_modules(self.server_dir)):
            if f"{kind}/{other}" in applied | pending:
                where = (
                    f"may be in this server's database: {PENDING_DOUBT}"
                    if f"{kind}/{other}" in pending
                    else f"is applied to this server's database (Yu'lon's record of it is in "
                    f"{module_answers.ANSWERS_FILE})"
                )
                return (
                    f"{manifest.id} and {other} cannot both be installed: they are alternatives "
                    f"to each other, and the catalog records the conflict. {other} {where}. "
                    f"Remove it first, or keep it and leave {manifest.id} out. Nothing was changed."
                )
            # An EMPTY directory is not an installed module. `clone_names()`
            # counts every non-hidden directory name -- no `.git`, no claim,
            # no content -- so a leftover from a failed install, or a folder
            # made by hand, blocked the alternative forever with a refusal
            # naming something that is not really there (review, 2026-09-13).
            # CONTENT, not `.git`: a module copied in from a folder has
            # neither and is exactly as present to the linker as a clone.
            seat = self.server_dir / CLONE_DIRS[kind] / self._folder_of(kind, other)
            try:
                if not any(seat.iterdir()):
                    continue
            except OSError:
                pass  # cannot tell: treat as occupied, a false pass costs an hour
            where = _rel(self.server_dir, seat)
            return (
                f"{manifest.id} and {other} cannot both be installed: they are alternatives "
                f"to each other, and the catalog records the conflict. {other} is already "
                f"here, at {where}. Remove it first, or keep it and leave {manifest.id} "
                f"out. Nothing was changed."
            )
        return None

    def _requires_refusal(self, manifest: Manifest) -> str | None:
        """Why this cannot be installed without something that is not here, or `None`.

        `requires` was `conflicts_with`'s twin in the worst way (T69): in the
        schema, in the JSON Schema, in eleven shipped manifests and read by
        NOTHING. Loot Pet and SitMeansRest declare `mod-ale` and installed
        cleanly without it, which puts a Lua script into a server that has no
        Lua engine -- an install that reports success and then does nothing at
        all, with no line anywhere saying why.

        The UI locks the same row for the same reason, and this is the half that
        is a guarantee: the tab's Install is one route to `install()` and a
        custom-folder or link install is another, so a lock alone would be a
        suggestion. `missing_requirements()` is the single reading both use.

        Asked of the DISK and not of the catalog, so a module the SERVER install
        cloned counts as present; `missing_requirements()` says why that matters.
        Through `installed_modules()` since T121, the tab's own reading, so a
        recorded sourceless mod counts too (none is named in a `requires` today).
        """
        if not manifest.requires:
            return None
        for needed in missing_requirements(manifest, installed_modules(self.server_dir)):
            return requirement_refusal(manifest.id, needed) + " Nothing was changed."
        return None

    def _require_own_clone(self, manifest: Manifest, clone: Path, action: When) -> None:
        """Refuse `modules/<id>` unless this app can show the folder is its own.

        Both destructive paths go through here, and neither had anything before
        (three reviewers, 2026-08-31). `install()` handed the path straight to
        the clone seam, which `shutil.rmtree`s a destination that is not a git
        checkout and runs `git fetch` + `git reset --hard FETCH_HEAD` on one
        that is, without ever comparing its origin; `remove()` deleted it
        outright. The path is not obscure: it is `modules/<id>` under the
        server dir, which is exactly where an AzerothCore user installs a
        module by hand, and the id comes from a catalog this app chose. The
        shipped Modules tab binds "Install selected" to `install()` directly,
        so one press over a hand-made `modules/mod-x` was enough.

        The order is the order of the evidence, cheapest and most certain
        first, and nothing is written before all of it is in:

        0. Nothing at the path: the ordinary first install, and the only case
           with nothing to lose. Allowed without asking git anything.
        1. Not a directory — a FILE at the clone path is somebody's,
           and neither `rmtree` nor a clone may decide what it was.
        2. A directory with no `.git`: hand-installed content, or a tarball
           unpacked there. Refused if it holds anything, allowed if it is an
           empty folder somebody made — there is nothing there to lose.
        3. A checkout this app's own claim vouches for: allowed, and this is
           the ONLY way through. `read_clone_claim()` says why the claim is
           enough on its own here, where `catalog.native` needs its record
           corroborated by `origin`.
        4. A checkout of the right repository with no claim, in a server
           directory this app installed, with nothing modified in it and no
           commits of its own: adopted. `_adoption_refusal()` has the four
           facts, why three of them were not enough, and — when one of them
           says no — which one the user is told about.
        5. Everything else is a checkout this app did not make. `origin` is
           asked only to say WHICH refusal — a different repository, this
           repository, or a git that would not answer — because every branch
           of it refuses. That is the divergence from
           `native.refuse_unowned_checkout()`, which can be reached with the
           question already answered by its caller.

        `UNKNOWN` is refused with its own sentence, per `Ownership`: a damaged
        claim means this app knows LESS than an absent one, so it must not act
        more freely.

        **`action` is here because a refusal's REMEDY is not the same for the
        three callers, and one wrong remedy causes the harm it prevents.** The
        first version said "move the folder aside" everywhere. For `install()`
        that is right and cheap. For `remove()` it is advice to strand yourself:
        moving the clone aside makes `clone.exists()` false, and then this run's
        remove-time SQL and `_undeploy()` either fail outright (an `in_clone`
        patch or an SQL file that is no longer there) or quietly leave the
        deployed files behind — so the module stays half-installed in the
        database with no route back through the app. Every `remove()` refusal
        therefore keeps the user pointed at removing, and says why the folder
        must not simply be made to disappear.

        **Does `remove()` accept weaker proof than `install()`? Yes — one
        specific piece of it, and no more.** The asymmetry is in what a refusal
        COSTS. Refusing `install()` costs the user nothing they had: their
        folder is untouched, and the remedy (move it aside, install again) is a
        download. Refusing `remove()` costs them the only in-app route to a
        clean database, and there is no second one — the rows and the deployed
        files stay, forever, and the folder they were told to move aside is not
        the problem. The relocation case makes that a real lockout rather than a
        theoretical one: `install_id()` is a hash of the ABSOLUTE path, so
        moving or renaming a server folder makes EVERY claim in it read
        `UNKNOWN` at once.

        So `remove()` — and only `remove()` — also accepts
        `claim_written_by_this_app()`: a claim that parses, carries this
        version, names THIS item, and differs from `OWNED` in exactly one field,
        the folder it was written in. That is this app's own handwriting; a
        hand-installing user does not produce it, and a stranger's checkout has
        no claim file at all. What it cannot distinguish is a MOVED install from
        a COPIED one — nothing on disk can — and that is the whole of what is
        given up: in a copy, `remove()` deletes a clone that this app made a copy
        of, for an item the user has just asked to remove. `install()` is not
        given the same licence, because there the same input would authorise
        `git reset --hard` inside a copy somebody may be keeping precisely
        because it is not the original.

        **Be exact about what that weaker path proves, because it returns before
        `remote_url()` is ever reached.** It never asks git anything: its whole
        evidence is a `.git` directory plus a file at `CLAIM_FILE`'s name whose
        JSON has this version, this item id, and some other folder's
        `install_id()`. It does NOT establish that the checkout is a checkout of
        the manifest's repository. Writing such a file needs local write access
        to this exact path under a server directory, which is inside the trust
        boundary already, and it is not a new asymmetry — the `OWNED` path is
        origin-blind for the same reason and by the same design (the claim is
        its own corroboration). Recorded so the next reader does not mistake
        "this app's own handwriting" for "this is the right repository".
        """
        if not clone.exists():
            return
        rel = _rel(self.server_dir, clone)
        retry = f"{action} {manifest.id} again"
        if not clone.is_dir():
            raise ApplyRefusal(
                f"{rel} is a file, not this app's clone of {manifest.id}. Nothing was changed. "
                f"Move it aside and {retry}."
            )
        url = manifest.source.url if manifest.source is not None else ""
        if not (clone / ".git").is_dir():
            # A folder with no `.git` used to be somebody else's by definition,
            # and the claim was never even read here. It is not any more: a
            # module installed from a FOLDER is a copy, a copy carries no `.git`
            # (see `FolderCopier`), and the only thing separating this app's own
            # copy from a tarball somebody unpacked at this path is the claim
            # inside it — the same evidence, in the same file, that authorises
            # re-cloning and removing a checkout. Without this the app could
            # install a module from a folder and then never uninstall it.
            #
            # It is the claim and nothing else. `origin` and the adoption facts
            # below all need a repository, and a copy has none: git would either
            # refuse to answer or answer about whatever checkout the folder was
            # copied FROM, which is a repository this install has nothing to do
            # with. So an unrecognised folder still falls through to the
            # leftovers refusal exactly as it always did — and a damaged claim
            # is itself one of the leftovers, which is why UNKNOWN needs no
            # separate sentence here.
            owned = read_clone_claim(clone, item_id=manifest.id)
            if owned is Ownership.OWNED:
                return
            if owned is Ownership.UNKNOWN and self._relocation_licence(
                manifest, clone, rel, action
            ):
                return
            leftovers = sorted(item.name for item in clone.iterdir())
            if leftovers:
                raise ApplyRefusal(
                    f"{rel} already has files in it and was not put there by this app "
                    f"({', '.join(leftovers[:5])}). Nothing was changed. Move that folder "
                    f"aside — or delete it yourself if you no longer want it — and then "
                    f"{retry}.{self._removal_note(action, manifest)}"
                )
            return
        owned = read_clone_claim(clone, item_id=manifest.id)
        if owned is Ownership.OWNED:
            return
        if owned is Ownership.UNKNOWN and self.unmodified(clone, CLAIM_FILE) is True:
            # The one thing that stops an upstream repository which TRACKS a
            # file at this name from locking a module out for good. After
            # `git reset --hard FETCH_HEAD` the repository's own copy is back at
            # that path, it reads `UNKNOWN`, and every later install, configure
            # and remove of that module refuses — permanently, with a message
            # about a file the user cannot delete without dirtying their
            # checkout. Git can tell the two apart with certainty: a claim THIS
            # app wrote is never committed to a module's repository, so a file
            # here that `status` reports as unchanged from HEAD is the
            # repository's content and not a claim at all. Treated as if the
            # name were free, so the folder is judged on its origin and on the
            # adoption evidence below, exactly as an unclaimed one is.
            #
            # `is True` and not truthiness: `None` is "git could not be asked",
            # which must keep refusing.
            logger.warning(
                f"{clone / CLAIM_FILE} is committed content of that repository, not a claim "
                f"this app wrote; judging {rel} on its origin instead"
            )
            owned = Ownership.UNCLAIMED
        if owned is Ownership.UNKNOWN:
            if self._relocation_licence(manifest, clone, rel, action):
                return
            # "Move the folder aside" is offered to the two callers it is a
            # remedy for and withheld from `remove()`, for which it is the
            # opposite of one — see this method's docstring.
            put_back = "Put this server folder back where it was installed"
            if action != "remove":
                put_back += f", or move {rel} aside,"
            raise ApplyRefusal(
                f"{rel} holds a {CLAIM_FILE} this app cannot read as its own, so it cannot tell "
                f"whether that checkout is its own {manifest.id} or your own work. Nothing was "
                f"changed. The likeliest cause is an install folder that was moved, renamed or "
                f"copied since {manifest.id} was installed: that file records the folder's own "
                f"path, so it stops matching. {put_back} and then "
                f"{retry}.{self._removal_note(action, manifest)}"
            )
        remote = self.remote_url(clone)
        if remote is None:
            raise ApplyRefusal(
                f"{rel} is a git checkout, but git would not say what it is a checkout of, so "
                f"nothing was changed. Move that folder aside and then "
                f"{retry}.{self._removal_note(action, manifest)}"
            )
        if url and not same_repo(remote, url):
            raise ApplyRefusal(
                f"{rel} is a checkout of {remote}, not of {url}. Nothing was changed. Move that "
                f"folder aside and then {retry}.{self._removal_note(action, manifest)}"
            )
        branch = manifest.source.branch if manifest.source is not None else None
        # A manifest with no source never clones, so there is no repository to
        # be a checkout OF and nothing to adopt: the folder is somebody else's
        # by definition, which is what `NO_RECORD` says.
        refusal = (
            self._adoption_refusal(clone, remote, url, branch) if url else _NoAdoption.NO_RECORD
        )
        if refusal is None:
            return
        raise ApplyRefusal(
            _no_adoption_message(refusal, rel, retry) + self._removal_note(action, manifest)
        )

    def _relocation_licence(self, manifest: Manifest, clone: Path, rel: str, action: When) -> bool:
        """May a `remove()` proceed over this app's own claim naming another folder?

        The weaker proof `remove()` — and only `remove()` — accepts, argued in
        `_require_own_clone()`'s docstring. One function rather than a paragraph
        repeated in two branches: the checkout case and the copied-folder case
        reach `UNKNOWN` by different routes and the licence is the same one, so
        a rule stated twice would be a rule that can diverge (style-guide §4).

        Never for `install()` or `configure()`, whatever the folder holds.
        """
        if action != "remove" or not claim_written_by_this_app(clone, item_id=manifest.id):
            return False
        logger.warning(
            f"{rel} holds this app's own claim for {manifest.id} naming a different "
            f"folder (this install was moved, renamed or copied); removing anyway, "
            f"because refusing would leave {manifest.id} in the database with no way out"
        )
        return True

    def _removal_note(self, action: When, manifest: Manifest) -> str:
        """The sentence a `remove()` refusal must carry, and the other two must not.

        Every remedy above ends in "and then remove <id> again", and that "then"
        is the whole point: a user who moves the folder aside and stops has not
        removed anything, they have hidden the files and kept the database rows.
        Only this app knows which rows and which deployed files those are.
        """
        if action != "remove":
            return ""
        return (
            f" Removing {manifest.id} also undoes the database changes it made and deletes the "
            f"files it deployed elsewhere in this server, and only this app can do that — so "
            f"moving or deleting this folder is not by itself an uninstall."
        )

    def _adoption_refusal(
        self, clone: Path, remote: str, url: str, branch: str | None
    ) -> _NoAdoption | None:
        """Adopt an existing checkout of the RIGHT repository — on four facts, not one.

        `None` is the adoption; anything else is the fact that stopped it, which
        the caller turns into that fact's own sentence. Which fact, and which of
        its answers, is the whole of what a refused user needs to hear — see
        `_NoAdoption`.

        The gap this narrows: a module installed by a build older than the claim
        file has no claim, so the first Install after that change is refused. A
        migration on `origin` alone would have undone the guard exactly — a
        matching `origin` is what EVERYBODY with this catalog entry has, and
        "the user's own checkout of the right repository" is the case the guard
        was written for.

        **It does not close that gap for every existing user, and the commit
        that introduced it said it did.** A module whose upstream ships no
        `include.sh` gets one written by `install()` itself; that file is
        untracked; fact 3 asks about the whole tree; so exactly those modules
        fail adoption and their users still get the refusal and its remedy. The
        behaviour is right — see the paragraph on untracked files below — but
        the claim was overbroad, and this is where a reader will look for it.

        Four independent facts, and a hand-installed module fails one of them:

        1. `origin` names the repository the manifest does (established by the
           caller, and passed in so this reads as one rule rather than half of
           one).
        2. `server_dir_claim()` is `OWNED`: `.yulon-install.json`, OUTSIDE this
           folder, at the server dir, says this app CREATED this server
           directory. A user who cloned a module into their own AzerothCore tree
           cannot produce that file, and it is not something a module repository
           can carry — it is not in the folder being adopted at all. This is the
           fact that does the work.
        3. The checkout is unmodified. `git reset --hard FETCH_HEAD` destroys
           exactly the tracked changes `status` reports, so an empty answer is a
           proof that adopting costs nothing, and `None` — git could not be
           asked — is not that proof and refuses. It refuses under its own
           name (`TREE_UNSEEN`, not `EDITED`): nobody established that this
           checkout has anything uncommitted in it.
        4. HEAD carries no commit the update would not. **`status` is not this
           question and cannot be made into it.** It compares the working tree
           and the index against HEAD; it says nothing at all about what HEAD
           itself is. A user who cloned this catalog's own repository into a
           directory this app created and then COMMITTED their customisations
           has a perfectly clean tree, passes facts 1-3, and the update that
           adoption authorises — `fetch` + `reset --hard FETCH_HEAD` — moves
           HEAD off those commits and leaves them reachable only through the
           reflog. So the fourth fact asks git the question the third one only
           looks like: `rev-list FETCH_HEAD..HEAD` is empty, after
           `no_local_commits()` has run the update's own fetch to put a truthful
           commit behind `FETCH_HEAD`. `None` — git could not be asked, or the
           fetch could not reach the remote — refuses, per `Ownership`'s three
           outcomes: "nothing to compare against" is not "nothing to lose". It
           refuses as `HISTORY_UNSEEN` rather than `COMMITTED`, because the
           commonest way to reach it is a machine that is offline, and telling
           somebody who has committed nothing that their commits are in the way
           would be the collapse this fact was added to end. `branch` is the
           manifest's, because the manifest's is what the update will fetch.

           **This fact costs a network round trip, and that is why it is asked
           last.** It runs only once facts 2 and 3 have both said yes, moments
           before the install fetches the same refs anyway; an offline machine
           gets a refusal for an install that could not have proceeded. Its
           first version compared against `refs/remotes/origin/<branch>` and
           `refs/remotes/origin/HEAD`, and the second of those is never
           refreshed by the branchless `fetch origin HEAD` this app runs — so
           one legitimate update made every already-updated module look like the
           user's own work and refused exactly the population the fact exists to
           let through. `git.RunnerGit.no_local_commits()` carries the
           measurement.

           This is the third time in this codebase that a question with more
           states than the answer being carried has produced a bug (see
           `native.read_claim()`'s absent-vs-unreadable collapse and
           `read_clone_claim()`'s note about it). "Clean" and "has nothing of
           the user's in it" are different facts, and only one of them is what
           `status` returns.

        The whole tree, `"."`, not one path, for fact 3: there is no file in a
        module clone this app can point at as the one that matters. That also
        means an UNTRACKED file blocks adoption, which is stricter than the harm
        requires — a hard reset does not delete untracked files — and it is the
        `include.sh` case above.

        **Two names `unmodified()` does not count, and the argument this
        paragraph used to make against the second one.** `CLAIM_FILE` is the
        first (T66, `git._status_pathspec()`), and it changes nothing here:
        this method is reached only for `UNCLAIMED`, and the two ways to be
        `UNCLAIMED` are no such file at all and one the REPOSITORY tracks —
        which `status` already reports as unchanged. A claim this app wrote but
        cannot read as its own is `UNKNOWN`, and `_require_own_clone()` raises
        on that before ever getting here.

        The second is an untracked, EMPTY `include.sh` (T47,
        `git._without_the_generated_include()`). This paragraph refused it for
        years on the grounds that "an exact-name allowlist would have to become
        a content check to be safe, and a content check is the first step of
        deciding which of somebody's untracked files are innocent" — and the
        first half was right, which is why it IS a content check and not a
        name. Two conditions, both read from the checkout: `?? ` in the status
        line, so the repository does not track the file, and zero bytes, so
        there is nothing in it to lose. Nothing decides that somebody's file is
        innocent; a file with anything at all in it is counted, and so is one
        the repository tracks, however small. What it buys is the case that
        made the rule wrong: the app touches that file itself, into a folder it
        created, and then refused to update it because of what it had done.
        """
        if self.server_dir_claim(self.server_dir) is not Ownership.OWNED:
            return _NoAdoption.NO_RECORD
        # `is False` / `is not True` throughout, never truthiness: the whole
        # point is that these seams answer three things, and which of the two
        # refusals it is decides what the user is told.
        clean = self.unmodified(clone, ".")
        if clean is not True:
            if clean is False:
                return _NoAdoption.EDITED
            return _NoAdoption.TREE_UNSEEN
        nothing_of_theirs = self.no_local_commits(clone, branch)
        if nothing_of_theirs is not True:
            if nothing_of_theirs is False:
                return _NoAdoption.COMMITTED
            return _NoAdoption.HISTORY_UNSEEN
        logger.info(
            f"adopting the existing checkout at {_rel(self.server_dir, clone)}: it is a clean "
            f"checkout of {remote} (the manifest's {url}) with no commits of its own, inside a "
            f"server directory this app installed"
        )
        return None

    # -- steps -------------------------------------------------------------

    def _deploy(self, manifest: Manifest, clone: Path, log: _Log, *, first: bool = False) -> None:
        """Copy each `deploy` step's source in the checkout into the server folder.

        Never through a link in the checkout (T530): `_refuse_checkout_links()`
        refused one before the install changed anything, and the copy asks again
        of every folder it lists (`_stop_at_links`) and of the way to the source,
        because `copytree` follows a symlink and, on Python 3.11 under Windows,
        walks into a junction as a folder.

        T684: every file the steps write is recorded (`module_deploys`) BEFORE
        anything is moved or copied, and that record is what Remove and the next
        Update take back. A file of the player's at one of those paths is moved
        aside first (`ASIDE_SUFFIX`), never overwritten; Remove puts it back. A
        file the previous deploy wrote and this one does not (upstream renamed or
        dropped it) is taken back after the copy. Without a record nobody can tell
        the module's files from the player's -- an install made before the record
        existed, or a record that cannot be read -- so nothing is set aside or
        taken back on a guess, and the copy runs as it always did.
        """
        if not manifest.deploy:
            return  # nothing to copy, and so nothing to record
        item = module_deploys.key(manifest.type, manifest.id)
        ledger = module_deploys.read(self.server_dir)
        before = ledger.get(item) if ledger is not None else None
        if before is None and ledger is not None and first:
            before = module_deploys.Deployed()
        if ledger is None:
            log.skipped.append(
                f"{module_deploys.DEPLOYS_FILE}: the record of which files modules put in your "
                f"server folder could not be read, so {manifest.name}'s files were copied without "
                "setting aside any of yours they replace"
            )
        fold = self._fold()
        planned: list[tuple[Deploy, Path, Path]] = []
        sources: dict[str, Path] = {}
        roots: list[str] = []
        for step in manifest.deploy:
            src = clone / step.src
            target = self._deploy_target(step.src, step.dest)
            _look_again(clone, step.src)
            if not (src.is_dir() or src.is_file()):
                raise ApplyError(f"deploy source missing in clone: {src}")
            sources.update(self._deploy_files(step, src, target))
            roots.append(_posix_rel(self.server_dir, target if src.is_dir() else target.parent))
            planned.append((step, src, target))
        files = sorted(sources)
        asides = dict(before.asides) if before is not None else {}
        moves: list[tuple[str, Path, Path]] = []
        if before is not None:
            mine = {fold(rel) for rel in before.files}
            held = {fold(rel) for rel, aside in asides.items() if self._still_aside(aside)}
            for rel in files:
                path = self.server_dir / rel
                # A set-aside the record planned and a killed process never made: the
                # file at the name is still the player's, whatever the record lists.
                unmoved = rel in asides and not self._still_aside(asides[rel])
                if unmoved and not (path.is_file() or path.is_symlink()):
                    asides.pop(rel)
                if (not unmoved and fold(rel) in mine | held) or not (
                    path.is_file() or path.is_symlink()
                ):
                    continue
                aside = _free_aside(path)
                asides[rel] = _posix_rel(self.server_dir, aside)
                moves.append((rel, path, aside))
            # The record names every file this press may write, with the bytes it is
            # about to write, and every move it is about to make, BEFORE any happens.
            planned_files = dict(before.files)
            planned_files.update({rel: sha256_of(src) for rel, src in sources.items()})
            problem = module_deploys.write(
                self.server_dir,
                item,
                module_deploys.Deployed(
                    files=planned_files,
                    roots=tuple(sorted(set(before.roots) | set(roots))),
                    asides=asides,
                ),
            )
            if problem:
                # Nothing is moved that the record cannot name: the copy overwrites,
                # as every install before the record did, and the report says so.
                log.skipped.append(
                    f"{module_deploys.DEPLOYS_FILE}: {problem}, so {manifest.name}'s files were "
                    "copied without setting aside any of yours they replace"
                )
                before, moves, asides = None, [], {}
            else:
                log.deployed = True
        for number, (rel, path, aside) in enumerate(moves):
            try:
                os.replace(path, aside)
            except OSError as exc:
                # Review round 2: the record must say only what happened. The moves not
                # made leave it, and nothing is copied over the file that did not move.
                for undone, _path, _aside in moves[number:]:
                    asides.pop(undone, None)
                assert before is not None  # moves are only planned with a record
                module_deploys.write(
                    self.server_dir,
                    item,
                    module_deploys.Deployed(
                        files=before.files,
                        roots=tuple(sorted(set(before.roots) | set(roots))),
                        asides=asides,
                    ),
                )
                raise ApplyRefusal(
                    f"Your {rel} could not be set aside ({exc}), so none of {manifest.name}'s "
                    f"files were copied and your file is as it was. Close whatever has it "
                    f"open, then install {manifest.name} again."
                ) from exc
            log.done.append(
                f"set aside your {rel} as {aside.name}: {manifest.name} has a file of that name"
            )
        for step, src, target in planned:
            if src.is_dir():
                shutil.copytree(
                    src, target, dirs_exist_ok=True, ignore=_stop_at_links(manifest, clone)
                )
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, target)
            log.done.append(f"deploy {step.src} → {_rel(self.server_dir, target)}")
            for old, new in step.rename:
                (target / old).replace(target / new)
                log.done.append(f"rename {old} → {new}")
        if ledger is None:
            return
        all_roots = set(roots) | (set(before.roots) if before is not None else set())
        if before is not None:
            # What the previous deploy wrote and this one did not: upstream renamed or
            # dropped it, and left in place it would keep loading (catalog audit C4).
            # Compared case-blind where the filesystem is: `Foo.lua` -> `foo.lua` there
            # is one file, and taking back the old name would delete the new one.
            known = module_deploys.Deployed(
                files=before.files, roots=tuple(all_roots), asides=asides
            )
            now = {fold(rel) for rel in files}
            for rel in sorted(before.files):
                if fold(rel) not in now:
                    self._take_back_deployed(rel, known, log)
                    asides.pop(rel, None)
        record = module_deploys.Deployed(
            files={rel: _sha_or_blank(self.server_dir / rel) for rel in files},
            roots=tuple(sorted(all_roots)),
            asides=asides,
        )
        problem = module_deploys.write(self.server_dir, item, record)
        if problem:
            log.skipped.append(
                f"{module_deploys.DEPLOYS_FILE}: {problem}, so removing {manifest.name} will "
                "take back its files by the list in its checkout"
            )
        else:
            log.deployed = True

    def _fold(self) -> Callable[[str], str]:
        """How record paths compare here: case-blind where the filesystem is (review round 2)."""
        if module_deploys.folds_case(self.server_dir):
            return str.casefold
        return str

    def _still_aside(self, aside: str) -> bool:
        """Is the player's file really at its recorded aside? A move the record planned and a
        killed process never made is no aside (review round 2)."""
        return os.path.lexists(self.server_dir / aside)

    def _rehash_deployed(self, manifest: Manifest) -> None:
        """Record the bytes this app's own patches left in the deployed files (review round 2).

        Run after each pass of patches, so a file is "changed by the player" only when its
        bytes differ from what this app last wrote.
        """
        item = module_deploys.key(manifest.type, manifest.id)
        ledger = module_deploys.read(self.server_dir)
        record = ledger.get(item) if ledger is not None else None
        if record is None:
            return
        files = {rel: _sha_or_blank(self.server_dir / rel) for rel in record.files}
        if files != dict(record.files):
            module_deploys.write(
                self.server_dir,
                item,
                module_deploys.Deployed(files=files, roots=record.roots, asides=record.asides),
            )

    def _refuse_a_deploy_clash(self, manifest: Manifest, clone: Path) -> None:
        """Refuse a deploy onto a file ANOTHER module's deploy put there (review round 2).

        T262's rule for the client, for the server folder: setting the other module's
        file aside as if it were the player's would put the wrong file back at either
        Remove. Both modules are named and nothing of this one is deployed.
        """
        ledger = module_deploys.read(self.server_dir)
        if not ledger:
            return
        fold = self._fold()
        mine: set[str] = set()
        for step in manifest.deploy:
            src = clone / step.src
            if src.is_dir() or src.is_file():
                target = self._deploy_target(step.src, step.dest)
                mine.update(fold(rel) for rel in self._deploy_files(step, src, target))
        item = module_deploys.key(manifest.type, manifest.id)
        clashes: dict[str, list[str]] = {}
        for other, record in ledger.items():
            if other == item:
                continue
            for rel in record.files:
                if fold(rel) in mine and os.path.lexists(self.server_dir / rel):
                    clashes.setdefault(other.partition("/")[2], []).append(rel)
        if not clashes:
            return
        said = "; ".join(
            f"{', '.join(sorted(rels))}, which {other} put there"
            for other, rels in sorted(clashes.items())
        )
        raise ApplyRefusal(
            f"{manifest.id} would put a file into your server folder where another module's "
            f"file already is: {said}. Remove {' and '.join(sorted(clashes))} first, then "
            f"install {manifest.id}. Nothing of {manifest.id} was deployed."
        )

    def _deploy_files(self, step: Deploy, src: Path, target: Path) -> dict[str, Path]:
        """The server-relative paths `step` writes, each with its source: every file under
        `src`, renamed as the step says."""
        if src.is_file():
            return {_posix_rel(self.server_dir, target): src}
        out: dict[str, Path] = {}
        for folder, dirs, names in os.walk(src):
            # Links are refused by the copy itself (`_stop_at_links`); never walked here.
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(folder, d))]
            for name in names:
                rel = PurePosixPath(Path(folder, name).relative_to(src).as_posix())
                for old, new in step.rename:
                    old_p = PurePosixPath(old)
                    if rel == old_p:
                        rel = PurePosixPath(new)
                    elif rel.is_relative_to(old_p):
                        rel = PurePosixPath(new) / rel.relative_to(old_p)
                out[_posix_rel(self.server_dir, target / rel)] = Path(folder, name)
        return out

    def _take_back_deployed(self, rel: str, record: module_deploys.Deployed, log: _Log) -> None:
        """Delete one recorded deploy file, put back the player's file it replaced, tidy up.

        Never through a link: a folder on the way that is a link now (the player
        swapped `lua_scripts/lib` for one) is not this app's to walk into. A folder
        the file leaves empty goes too, up to the folder the step deployed into,
        which stays (it may be `lua_scripts`, which every script shares).
        """
        path = self.server_dir / rel
        link = next(
            (
                p
                for p in reversed(path.parents)
                if p.is_relative_to(self.server_dir) and p != self.server_dir and p.is_symlink()
            ),
            None,
        )
        if link is not None:
            log.skipped.append(
                f"{rel}: {_rel(self.server_dir, link)} is a link now, so nothing was deleted "
                "through it"
            )
            return
        recorded = record.files.get(rel, "")
        if path.is_file() and not path.is_symlink() and recorded and sha256_of(path) != recorded:
            # Review round 2: not the bytes this app left there, so not this app's to
            # delete. The player's own file it replaced, if any, stays aside beside it.
            log.skipped.append(
                f"{rel}: kept because you changed it after the module put it there"
                + (
                    f"; your earlier file is still set aside as {record.asides[rel]}"
                    if rel in record.asides
                    else ""
                )
            )
            return
        if path.is_symlink() or path.is_file():
            path.unlink()
            log.done.append(f"rm {rel}")
        elif path.is_dir():
            log.skipped.append(f"{rel}: a folder is there now, not the module's file; left")
            return
        aside = record.asides.get(rel)
        if aside:
            held = self.server_dir / aside
            if (held.is_file() or held.is_symlink()) and not os.path.lexists(path):
                os.replace(held, path)
                log.done.append(f"put back your {rel}")
            elif os.path.lexists(held):
                log.skipped.append(f"{rel}: your own file is still set aside as {aside}")
            else:
                log.skipped.append(f"{rel}: your own file was set aside as {aside}, which is gone")
        root = record.root_of(rel)
        if root is None:
            return
        stop = self.server_dir / root
        folder = path.parent
        while folder != stop and folder.is_relative_to(stop):
            try:
                folder.rmdir()
            except OSError:
                break
            folder = folder.parent

    def _undeploy_recorded(self, manifest: Manifest, log: _Log) -> bool:
        """Take back what the record says `manifest` deployed; False with no record (T684)."""
        item = module_deploys.key(manifest.type, manifest.id)
        ledger = module_deploys.read(self.server_dir)
        record = ledger.get(item) if ledger is not None else None
        if record is None:
            return False
        for rel in sorted(record.files):
            self._check_hold()
            self._take_back_deployed(rel, record, log)
        # A player's file set aside at a path the record no longer lists.
        for rel in sorted(set(record.asides) - set(record.files)):
            self._take_back_deployed(rel, record, log)
        # The OLD name of a renamed file too (T104): an install made before a rename
        # was added to the manifest holds the file under that name, live.
        for step in manifest.deploy:
            target = self._deploy_target(step.src, step.dest)
            for old, _new in step.rename:
                path = target / old
                rel = _posix_rel(self.server_dir, path)
                if rel not in record.files and (path.is_file() or path.is_symlink()):
                    self._take_back_deployed(rel, record, log)
        problem = module_deploys.write(self.server_dir, item, None)
        if problem:
            log.skipped.append(
                f"{module_deploys.DEPLOYS_FILE}: Yu'lon could not forget {manifest.id}'s "
                f"files ({problem})"
            )
        return True

    def _folders(self, manifest: Manifest, log: _Log) -> None:
        """Make each `folders` entry, empty, where it is not already a folder (T587).

        A place the module reads and the player fills: mod-ale loads `.lua` files
        from `lua_scripts` and nothing else made it, so a Lua engine installed
        alone started with nothing to load. Idempotent, and never a write into a
        folder that is there -- what the player put in one stays. A file or a link
        on the path is reported and left: `mkdir` through it would land somewhere
        this app did not choose.
        """
        for rel in manifest.folders:
            path = self.server_dir / rel
            if path.is_symlink() or (os.path.lexists(path) and not path.is_dir()):
                log.skipped.append(
                    f"{rel}: something that is not a plain folder is there, so the folder for "
                    f"{manifest.name}'s files was not made"
                )
            elif path.is_dir():
                log.done.append(f"folder {rel} (already there)")
            else:
                path.mkdir(parents=True, exist_ok=True)
                log.done.append(f"mkdir {rel}")

    def _lay_party_bridge(self, manifest: Manifest, log: _Log) -> None:
        """Put My Party's bridge scripts beside the Lua engine, once it is installed (T792).

        `party.deploy()` had no caller, so My Party stopped at "the bridge scripts are not in
        the server folder yet" on every install. The scripts are read when the world starts,
        which for a C++ module is after the rebuild that compiles it in, and a Rebuild lays
        them again (`stage_recreate`). A failure is reported in `skipped` and never fails the
        install: the My Party tab names it, and **Set up My Party** tries again. Only for
        `mod-ale`; the same hold check as the writes around it.
        """
        if manifest.id != "mod-ale":
            return
        self._check_hold()
        laid = party.lay_bridge(self.server_dir)
        if isinstance(laid, str):
            log.skipped.append(laid)
        elif laid is not None:
            where = _rel(self.server_dir, party.dest_dir(self.server_dir))
            said = f"My Party bridge scripts: {len(laid.names) - len(laid.kept)} in {where}"
            log.done.append(said if laid.changed else f"{said} (already there)")
            if laid.kept:
                log.skipped.append(party.kept_sentence(laid.kept))

    def _take_back_party_bridge(self, manifest: Manifest, log: _Log) -> None:
        """Take out the bridge scripts this app put beside the Lua engine, on its Remove (T792).

        Only the files whose bytes are ones this app wrote (`party.take_back_bridge`, which
        reads its record, so an older bundled version goes too), so a script somebody edited,
        or another module's, stays and keeps the folder (`_unfolders`).
        A failure is reported and never fails the Remove.
        """
        if manifest.id != "mod-ale":
            return
        gone = party.take_back_bridge(self.server_dir)
        if isinstance(gone, str):
            log.skipped.append(gone)
            return
        if gone.gone:
            log.done.append(f"rm My Party bridge scripts ({len(gone.gone)})")
        if gone.kept:
            log.skipped.append(
                f"{', '.join(gone.kept)} in the script folder were changed on this machine, so "
                "they were left as they are."
            )

    def _unfolders(self, manifest: Manifest, log: _Log) -> None:
        """Take back each `folders` entry that is still empty; leave one that holds anything.

        The player's scripts are not this app's to delete, so a folder with
        anything in it stays and the report names it (`left_behind`). Only the
        folder itself goes -- never a parent, and never through `rmtree`.
        """
        # Deepest first, so a folder listed beside its own parent leaves neither behind.
        for rel in sorted(
            manifest.folders, key=lambda r: len(PurePosixPath(r).parts), reverse=True
        ):
            path = self.server_dir / rel
            if path.is_symlink() or not path.is_dir():
                continue
            try:
                # `rmdir` itself is the emptiness test: one call that refuses a folder
                # holding anything, so no listing and no gap between look and delete.
                path.rmdir()
                log.done.append(f"rmdir {rel}")
            except OSError as exc:
                if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                    log.kept_folders.append(f"{rel} (kept: it holds your files)")
                else:
                    logger.warning(f"could not take back {rel}: {exc}")
                    log.skipped.append(f"{rel}: could not be taken back {_cannot_write(exc, path)}")

    def _undeploy(self, step: Deploy, clone: Path, log: _Log) -> None:
        """Delete exactly what `_deploy()` put under `dest` — never the dest dir itself.

        A directory source may land in a SHARED dir (battlepass: `lua_scripts/` →
        `.../lua_scripts/`, next to every other ALE script), so the deployed set is
        re-derived from the clone's `src` listing plus `rename`. Without the clone
        that set is unknowable for a directory: the files stay and the step is
        reported skipped — never guessed at (review finding, 2026-08-21).
        """
        target = self._deploy_target(step.src, step.dest)
        src = clone / step.src
        link = _checkout_link(clone, step.src, whole_tree=False)
        if link is not None:
            # T530: the names listed through a link are another folder's, and each
            # is deleted here, so a source that became a link is not listed at all.
            log.skipped.append(
                f"{step.src}: {_rel(clone, link)} in the module's files is a link, so the files "
                f"deployed into {_rel(self.server_dir, target)} are unknown and were left in place"
            )
            return
        if src.is_dir():
            # BOTH names of a renamed file (T104 fix wave). A rename added to a
            # manifest after installs exist -- accountwide's Ashen Order script,
            # `.lua` -> `.lua.unused` -- leaves every earlier install holding the
            # OLD name, and deleting only the new one left that live script
            # behind in silence.
            #
            # T684: FILES, never a whole folder. This is the install made before
            # the deploy record, and it used to delete each top-level NAME, so
            # Battle Pass's `lib/` took the player's own libraries with it.
            listed = {PurePosixPath(rel) for rel in self._deploy_files(step, src, target)}
            listed |= {
                PurePosixPath(_posix_rel(self.server_dir, target / old))
                for old, _new in step.rename
            }
            folders: set[Path] = set()
            for rel in sorted(listed):
                path = self.server_dir / rel
                if path.is_symlink() or path.is_file():
                    path.unlink()
                    log.done.append(f"rm {rel}")
                    folders.update(
                        p for p in path.parents if p.is_relative_to(target) and p != target
                    )
            for folder in sorted(folders, key=lambda p: len(p.parts), reverse=True):
                try:
                    folder.rmdir()
                except OSError:
                    pass  # it holds something of the player's
            return
        if target.is_file():
            self._rm(target, log)
        elif target.is_dir():
            log.skipped.append(
                f"{step.src}: clone missing, so the files deployed into "
                f"{_rel(self.server_dir, target)} are unknown and were left in place"
            )

    def _rm(self, path: Path, log: _Log) -> None:
        # `is_symlink()` FIRST, because `is_dir()` follows the link: a symlink to
        # a directory used to take the tree branch and, since T49 gave that
        # branch a retry that walks, would have been followed into somebody
        # else's files (review, 2026-09-13). A manifest that says "remove this
        # path" means the link, never what it points at.
        if path.is_symlink():
            path.unlink()
            log.done.append(f"rm {_rel(self.server_dir, path)}")
        elif path.is_dir():
            rmtree.remove_tree(path)  # T49: may be a checkout, so read-only packs
            log.done.append(f"rm -r {_rel(self.server_dir, path)}")
        elif path.is_file():
            path.unlink()
            log.done.append(f"rm {_rel(self.server_dir, path)}")

    def _deploy_target(self, src: str, dest: str) -> Path:
        target = self.server_dir / dest
        # "file.lua" → "dir/" means dir/file.lua; "dir/" → "dir2/" means dir2 itself.
        if dest.endswith("/") and not src.endswith("/"):
            return target / Path(src).name
        return target

    def _patches(
        self, manifest: Manifest, clone: Path, vals: Mapping[str, str], when: When, log: _Log
    ) -> None:
        for patch in manifest.patches:
            if patch.when != when:
                continue
            base = clone if patch.in_clone else self.server_dir
            files = sorted(base.glob(patch.file)) if _is_glob(patch.file) else [base / patch.file]
            spelled = _lua_spelling(manifest, vals) if patch.file.endswith(".lua") else vals
            replacement = _render(patch.replace, spelled, f"patch {patch.file}")
            matched = False
            for path in files:
                if patch.in_clone:
                    _look_again(clone, path.relative_to(clone).as_posix())
                if not path.is_file():
                    raise ApplyError(f"patch target missing: {path}")
                outcome = _apply_patch(path, patch, replacement)
                if outcome != "did not match":
                    matched = True
                    log.done.append(f"patch {_rel(base, path)} ({outcome})")
            if not matched:
                # T689: said, not logged as "already applied". A glob is one patch, so
                # it is reported once, when no file it names held what it looks for.
                log.skipped.append(
                    f"patch {patch.file}: did not match, so this change of {manifest.name}'s "
                    "was not made (the file may have changed upstream)"
                )

    def _sql(
        self,
        manifest: Manifest,
        clone: Path,
        vals: Mapping[str, str],
        when: When,
        log: _Log,
        undo: Mapping[str, str] | None = None,
    ) -> None:
        """Run this action's SQL under the server's cross-process hold, when it sends any (T568).

        The hold is taken only for an action with a direct SQL step (not `db-import`, which
        the server's own importer applies), and covers `_sql_held()` whole: the world
        readings, the database start, any ledger read, and every statement.
        """
        direct = any(step.when == when and step.applied_by != "db-import" for step in manifest.sql)
        with self._held(f"{when.capitalize()} {manifest.name}", needed=direct):
            self._sql_held(manifest, clone, vals, when, log, undo)

    def _forget_a_bridge_record(self, manifest: Manifest) -> None:
        """Delete mod-ale's bridge record when this item's clone IS modules/mod-ale (T867-D D1).

        A Remove has just deleted the clone, and a fresh Install is about to fill
        it with upstream's text: either way every row in the record names a file
        that no longer exists as Yu'lon left it, and `put_back()` could only keep
        the row forever. Deleting it here is what makes the sentence every kept
        row carries ("Remove and add mod-ale again") true. Not a refusal if the
        file cannot be deleted: `put_back()` drops it on the absent folder too.
        """
        # Here for `_put_back_a_bridge()`'s reason: the families import this module.
        from yulon import ale_playerbots  # noqa: PLC0415

        if self.clone_dir(manifest) != self.server_dir / ale_playerbots.ALE:
            return
        try:
            (self.server_dir / ale_playerbots.RECORD).unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning(f"could not remove the mod-ale bridge record: {exc}")

    def _put_back_a_bridge(self, press: str) -> None:
        """Put back mod-ale files a compile Yu'lon never saw finish left bridged (T645).

        `ale_playerbots` rewrites mod-ale's Playerbots names for one compile and puts the
        files back after it; a crash inside that window leaves them, with their record in
        the server folder, and the reset questions below would then refuse mod-ale's
        Update as "changes that are not committed". Only where a record is there, and
        under this server's hold (T568): another Yu'lon's compile holds it for the whole
        window, so its bridged file is never put back under it -- the press refuses in the
        holder's words instead. Touches only a file whose bytes are still the bridge's.
        """
        # Here and not at the top: `ale_playerbots` writes through the families' conf
        # writer, and the families import this module.
        from yulon import ale_playerbots  # noqa: PLC0415

        if not (self.server_dir / ale_playerbots.RECORD).exists():
            return
        with self._held(press):
            for line in ale_playerbots.put_back(self.server_dir):
                logger.info(line)

    @contextmanager
    def _held(self, press: str, *, needed: bool = True) -> Iterator[None]:
        """The server's cross-process hold for the block, shared with an outer one (T568, T607).

        An Install, a Remove and a Configure take it for the whole action: they clone into
        `modules/`, copy files into the server folder, make folders and edit conf files, which
        is what another Yu'lon's Rebuild or Update reads while it builds. The SQL inside shares
        that hold (one reservation, one loss event, the outer press's name); a bare `_sql()`
        takes its own, and only for an action that sends direct SQL.
        """
        if not needed or self._hold_server is None or self._held_depth:
            yield
            return
        with ExitStack() as held:
            held_by: object = None
            try:
                held_by = held.enter_context(self._hold_server(press))
            except docker.ServerReservationUnavailable as unavailable:
                # Docker not answering, or a folder that takes no id file: met by the press in
                # its own words, as every other press does (cold review of T568).
                if not unavailable.moot:
                    raise ApplyRefusal(str(unavailable)) from unavailable
            except SaidByYulon as refused:
                # The holder's own sentence ("Another Yu'lon is working on ..."), shown as
                # written; nothing was sent.
                raise ApplyRefusal(str(refused)) from refused
            self._hold_lost = getattr(held_by, "lost", None)
            self._held_depth += 1
            try:
                yield
            finally:
                self._held_depth -= 1
                self._hold_lost = None

    def _sql_held(
        self,
        manifest: Manifest,
        clone: Path,
        vals: Mapping[str, str],
        when: When,
        log: _Log,
        undo: Mapping[str, str] | None = None,
    ) -> None:
        """Run this action's SQL steps; a relative manifest's as one recorded text (T115).

        A `reapplies_on_top()` manifest's install or remove goes through
        `_run_relative()` once the guards below have passed -- the same
        running-world refusal and the same database start as any other press.
        `undo` is its applied record on a re-install: the values to divide out
        first.
        """
        plan = self._plan_sql(manifest, clone, vals, when)
        migrations = self._plan_migrations(manifest, clone, vals, when)
        if self._refuse_direct_sql_into_a_running_world(manifest, when):
            log.world_stopped = True
        # Second, and never first: a press against a live world is refused above
        # having started nothing. Starting containers under a world this guard
        # is about to refuse would undo the guard's own advice on a stack the
        # user had Stopped.
        if self._start_the_database_for_direct_sql(manifest, when, log):
            # THIRD, and the reason the guard is asked twice for one press.
            # `start_database()` waits for the database to report healthy, up to
            # 180 s (`docker._DB_HEALTHY_TIMEOUT_SECONDS = 180.0`, read on the
            # tree 2026-09-09; these comments said 120 s until then). The first
            # reading is
            # that old by the time the first statement would be sent, and the
            # Server tab's Start is a button the same user can press in the
            # meantime — as is a `compose up` in another terminal. A world
            # started inside that window is holding these tables when the writes
            # land, which is the whole of what this guard is for, and the report
            # would have said the world was left stopped.
            #
            # The same sentence as the first refusal, deliberately: it is the
            # same fact and the same remedy, and a second vocabulary for one
            # rule is how a user comes to meet two. Nothing is reported when it
            # raises — `install()` never returns a report — so the database this
            # run started is left up and unmentioned. That is the safe side of
            # the trade: a container that is running when it need not be, rather
            # than rows written under a live world.
            if self._refuse_direct_sql_into_a_running_world(manifest, when):
                log.world_stopped = True
        # T787. With the database up (the start above, which stops nothing afterwards) and
        # before the backup or any statement: the factory's own refusal, if it has one.
        # Never on a Remove (T788): its SQL takes rows back, and a refusal there would keep
        # the very marks the check exists to keep off a real account.
        if (
            when != "remove"
            and self._before_direct_sql is not None
            and self.sql is not None
            and any(step.when == when and step.applied_by == "direct" for step in manifest.sql)
        ):
            self._before_direct_sql(manifest)
        # T596. With the database up and before anything is sent: which ledgered
        # files the server already has, then the backup of what is left to write.
        ledgered = self._already_in_the_ledger(manifest, migrations)
        if self._back_up_before_sql(manifest, when, ledgered, log):
            # The backup can take minutes: the ledger is read again for what is
            # sent (Codex review), so a row written meanwhile is not sent over.
            ledgered = self._already_in_the_ledger(manifest, migrations)
        if (
            when in ("install", "remove")
            and reapplies_on_top(manifest)
            and not reapply_steps_problem(manifest)
        ):
            log.sql_attempted = True
            self._run_relative(manifest, vals, when, undo, log)
            return
        for index, step in enumerate(manifest.sql):
            if step.when != when:
                continue
            if step.applied_by == "db-import":
                log.pending_sql.append(self._pending_sql(step, clone))
                continue
            if self.sql is None:
                log.skipped.append(f"sql → {step.db}: no SQL runner configured")
                continue
            # T63: between the guard above and the write below, the one question
            # neither of them asks — is this step's turn yet? Skipping here and
            # not inside `_run_sql()` keeps that function what it is (it writes),
            # and keeps the skip in the same list the user already reads.
            if index in ledgered:
                log.skipped.append(
                    f"{_step_name(step)}: already applied — the database's own migrations "
                    f"ledger holds these exact bytes under {step.migration_module} (or an "
                    "earlier file of this press has them), so it was not sent again"
                )
                continue
            if not self._precondition_met(step, log):
                continue
            log.sql_attempted = True
            if index in migrations:
                self._run_migration(step, migrations[index], log)
            else:
                self._run_sql(step, clone, vals, log, plan.get(index))
            log.sql_sent += 1
            self._verify_sql(manifest, step, log)

    def _refuse_direct_sql_into_a_running_world(self, manifest: Manifest, when: When) -> bool:
        """Checklist 8.7a's guard: no direct SQL into a live world's databases.

        Returns whether it ASKED and was told "not running" (T130), which is
        the SQL route's source of `ApplyReport.world_stopped` (a conf-only run reads it in
        `_report`, T397). Every early return below is `False`, because none of them read
        anything about the world.

        Owner answer 7 (`phase8-parity-decisions.md:44`) is the rule — *no
        direct writes to `characters`/`world` while running; reads are fine* —
        and until this function existed the applier had **no** running-world
        guard on this route at all. Only the `db-import` route was ever pressed
        live (`8.7a-wotlk-yulon-ubuntu-2026-09-08/11-cycle2-up.log`), and that
        route's guard is not here: it is `docker.apply_module_sql()`
        (`docker.py:2029-2036`), which refuses when `spec.world`/`spec.auth` are
        in `_running().ours`. **That guard could not be reused.** It needs a
        `ContainerSpec`, a compose project name and Docker itself, and this
        module's whole contract is that it never touches Docker (module
        docstring, style-guide §3/§5): the applier is called down into and
        signals up. So this is a second ENFORCEMENT POINT for one rule, not a
        second rule — the fact is asked through a seam so the caller can hand
        both routes the same answer, and the sentence deliberately echoes
        `docker.py`'s ("holds ... in memory and saves them back over whatever it
        finds. Press Stop") so a user meets one rule and not two.

        Four decisions, each of which could have gone the other way:

        * **A pre-pass over the action's steps, not a check inside the loop.**
          `all-stackables` sends three statements to `world` on install; a guard
          consulted per statement can let the first through and refuse the
          second, which is a half-applied mod and a worse bug than no guard.
          Nothing has run when this raises, so *no rows written* is true of the
          whole action and not merely of the step that tripped it.
        * **It raises rather than reporting `skipped`.** `phase8-designs/
          c-operators-risk.md` says both — `:90` "refused", `:345` "skipped with
          the step named" — and `checklist.md:2501`, which is the definition of
          done this box ticks on, says *refused ... with the step named and no
          rows written, and applies once the server is stopped*. A `skipped`
          line inside a press that otherwise succeeds is not a refusal: the
          module would end up marked installed with its SQL never applied, which
          is the very defect 8.7a's third clause is about. `ApplyError` is this
          engine's one refusal vocabulary and every caller of `install()`
          already handles it. It also has to be a raise for `remove()`, whose
          SQL is the module's *undo* and whose next statements delete the clone
          holding it — a skip there loses that file forever, and `remove()`'s
          own comment already puts its refusals before the SQL for this reason.
          What the message must NOT claim is that nothing happened: by the time
          `_sql()` runs, `install()` has cloned, deployed and patched. It says
          what is true — no SQL, no rows — and that a second press repeats the
          steps already taken.
        * **`auth` is never a reason to refuse, but an `auth` step alongside a
          refused one does not run either.** Half a manifest is not an outcome
          anyone asked for, and the `auth` write survives the refusal being
          lifted (a second press re-runs it).
        * **The seam absent means the behaviour every caller had before this
          landed, byte for byte** (`c-operators-risk.md:345`). It shipped that
          way: for one day no caller passed `world_running` at all, so
          `_world_running` was `None` on all four games and this function
          returned at its first line — a capability, not a defence. T2's press
          had to attach the seam itself, and recorded that the Modules tab as it
          then shipped would have written 7 219 rows into a live world without a
          word. Every factory the app builds an `Applier` through passes it now
          (T7), and `test_apply.py` enumerates them so the next one added is
          caught rather than discovered.

        Fails closed on anything short of a clear "no": `None` and a seam that
        raises are both refusals, because *could not ask* is not *not running* —
        the same three-valued discipline `docker._running()` uses for a project
        it cannot read.
        """
        if self._world_running is None:
            return False  # no seam: the behaviour every existing caller has today
        at_risk = [
            step
            for step in manifest.sql
            if step.when == when and step.applied_by == "direct" and step.db in WORLD_HELD_DBS
        ]
        # No runner means this run writes nothing whatever and `_sql()` already
        # says so per step. Refusing here would be a refusal about a write that
        # was never going to happen, and it would replace that message.
        if not at_risk or self.sql is None:
            return False
        why = ""
        try:
            running: bool | None = self._world_running()
        except Exception as exc:  # noqa: BLE001 - any seam failure is one answer here
            logger.warning(f"could not tell whether the world is running: {exc}")
            running, why = None, f"{type(exc).__name__}: {exc}"
        if running is False:
            return True
        # Named as the manifest spells them, and unrendered for `_pending_sql`'s
        # reason: `_render()` raises for a value this run has not got, and a
        # refusal that dies while composing its own sentence names nothing.
        steps = ", ".join(_step_name(step) for step in at_risk)
        dbs = ", ".join(sorted({step.db for step in at_risk}))
        if running is None:
            # T176: the remedy names Start first. `docker.world_running()` gives
            # `None` both for a world container that is not there -- removed, and
            # not created again by a Start -- and for a daemon that will not
            # answer, and this seam cannot tell the two apart. The sentence said
            # only "Stop the server", which cannot create a container, so on a
            # stack a recreate left without its world every second press met
            # this same refusal. Still a refusal: *could not tell* is not *no*.
            raise ApplyRefusal(
                f"{manifest.id}: could not tell whether the world server is running "
                f"({why or 'the seam gave no answer'}), and a running one holds {dbs} in memory "
                f"and writes back over whatever it finds there. No SQL was run and no rows were "
                f"written: {steps}. If the world server's container is not there yet, press "
                f"Start once on the Server tab (it creates it), then Stop, then {when} again. "
                f"If Docker itself is not answering, start it, then Stop the server and {when} "
                f"again."
            )
        raise ApplyRefusal(
            f"{manifest.id}: the world server is running, and it holds {dbs} in memory and writes "
            f"back over whatever it finds there. No SQL was run and no rows were written: "
            f"{steps}. Press Stop, then {when} again — the steps this run already took repeat, "
            f"and the SQL follows them."
        )

    def _start_the_database_for_direct_sql(self, manifest: Manifest, when: When, log: _Log) -> bool:
        """Make *"Press Stop, then install again"* a thing that can be done.

        The guard above tells a user to stop the server. The app's Stop is
        `docker.stop_staged()`, which takes the whole compose project down —
        database included — and every direct SQL step in this engine is a
        `docker exec` into that container. So the instruction ended in
        `Error response from daemon: container 3c922e8e... is not running`,
        measured through the app's own controls (T2, `4-press-world-stopped.log`).
        That is `bug-checklist §46` — *"there is no compliant way to install a
        SQL mod at all"* — whose title scopes it to CMaNGOS and whose mechanism
        is shared, so it was AzerothCore's too.

        Three decisions:

        * **The world is not started, ever.** Only the database, alone, which is
          the "world down, database up" state §46 says the app had no way to
          reach. Starting the world would put back the very thing the refusal
          above exists to keep away from these tables.
        * **Every `direct` step counts, not only the `WORLD_HELD_DBS` ones.**
          The guard's set is about what a running worldserver holds in memory;
          this is about whether there is a database process to talk to at all,
          and an `auth`-only mod fails the same way on a stopped stack. The
          `when` filter is kept, so a configure over a manifest whose SQL is all
          install-time reaches for nothing.
        * **A failure to start is a refusal, carrying the daemon's own
          sentence.** `docker.start_database()` names the container, the timeout
          and where the logs are; nothing here knows better, and a paraphrase
          would send the operator looking in the wrong place. Nothing has run
          when this raises, for the same reason the guard is a pre-pass.

        Returns whether the start seam was CONSULTED — not whether it started
        anything. `_sql()` re-reads the running-world guard on a true answer,
        because consulting it is what opens the window: the call can block for
        up to three minutes waiting on health (`_DB_HEALTHY_TIMEOUT_SECONDS`),
        and the world can come up inside it. `False` here means nothing was
        asked of Docker and no time passed,
        so the first reading is still the current one.
        """
        if self._start_database is None or self.sql is None:
            return False
        direct = [
            step for step in manifest.sql if step.when == when and step.applied_by == "direct"
        ]
        if not direct:
            return False
        try:
            started = self._start_database()
        except Exception as exc:  # noqa: BLE001 - any failure to start is one answer here
            steps = ", ".join(_step_name(step) for step in direct)
            raise _kept(
                exc,
                f"{manifest.id}: the database could not be started, so no SQL was run and no "
                f"rows were written: {steps}. {exc}",
            ) from exc
        if started and _STARTED_DB_LINE not in log.done:
            log.done.append(_STARTED_DB_LINE)
        return True

    def _pending_sql(self, step: SqlStep, clone: Path) -> PendingSql:
        """Resolve a deferred step's glob so the count reported is a real one.

        The path is globbed UNRENDERED on purpose. `_action_templates()` leaves
        db-import paths out of `required_prompts()`, so a `{key}` in one was
        never put to the user and `_render()` here would raise on a step this
        run is not performing — turning a report into a failure. A `{key}` gets
        `files=None` instead of a glob that would match nothing and call it
        zero; see `PendingSql`.

        A step with no `path` cannot happen — `SqlStep._exactly_one_body`
        requires exactly one of `path`/`statement`, and an inline `statement`
        is never `applied_by="db-import"` (there is no file for the importer to
        find) — but the assert says so rather than the type checker alone.
        """
        assert step.path is not None
        return PendingSql(db=step.db, path=step.path, files=_sql_files(clone, step.path))

    def _plan_sql(
        self, manifest: Manifest, clone: Path, vals: Mapping[str, str], when: When
    ) -> dict[int, tuple[tuple[str, ...], str]]:
        """Resolve, read and check every named SQL file this press will run, before any runs.

        T100. Without it a press of several SQL steps ran them in order until one
        was missing or unusable, and the ones before it stayed applied --
        `hearthstone-cd`'s reset landed and then "sql file missing in clone" was
        reported, with a custom cooldown already gone; and after round 2, a
        good first step committed before a later `then` file was found to hold
        DDL (Codex, round 3). So every named file of every direct step is looked
        for here, and every `then` step's files are read, decoded and put through
        `transaction_refusal()` -- the only place "nothing was run" is said.

        Returns, per index into `manifest.sql`, the file names and the ONE text
        `_run_transaction()` sends, so nothing is read twice or read differently
        later. A glob is left alone: it names no file that can be missing.
        """
        if self.sql is None:
            return {}
        missing: list[str] = []
        refusals: list[str] = []
        plan: dict[int, tuple[tuple[str, ...], str]] = {}
        for index, step in enumerate(manifest.sql):
            if step.when != when or step.applied_by != "direct" or step.path is None:
                continue
            names = tuple(_render(t, vals, "sql path") for t in (step.path, *step.then))
            absent = [n for n in names if not _is_glob(n) and not (clone / n).is_file()]
            missing += absent
            if not step.then or absent:
                continue
            texts: list[str] = []
            for name in names:
                _look_again(clone, name)
                try:
                    text = (clone / name).read_bytes().decode("utf-8-sig")
                except UnicodeDecodeError as exc:
                    refusals.append(f"{name}: not UTF-8 text ({exc.reason} at byte {exc.start})")
                    continue
                refusal = transaction_refusal(name, text)
                if refusal:
                    refusals.append(refusal)
                texts.append(text if text.endswith("\n") else text + "\n")
            plan[index] = (names, "START TRANSACTION;\n" + "".join(texts) + "COMMIT;\n")
        if missing:
            refusals.insert(
                0,
                f"{', '.join(missing)} is not in the module's files; its upstream may have "
                f"renamed or removed it",
            )
        if refusals:
            raise ApplyRefusal(f"{manifest.id}: nothing was run. " + " ".join(refusals))
        return plan

    def _plan_migrations(
        self, manifest: Manifest, clone: Path, vals: Mapping[str, str], when: When
    ) -> dict[int, _Migration]:
        """Read every ledgered file of this press, hash it and build what will be sent (T596).

        Before the database is asked anything, like `_plan_sql()`: the bytes the
        hash is taken of are the bytes sent, read once. A file that is missing
        was already refused by `_plan_sql()`, which runs first.

        The hash is the server's own: SHA1 of the file's bytes as upper-case hex
        (`Util.cpp` `ByteArrayToHexStr`, `%02X`), the Name its stem
        (`AutoUpdater.cpp` `path().stem()`). A file that can go inside one
        transaction is sent with its row as ONE text, so the row exists exactly
        when the file's statements do; one that cannot (DDL commits by itself, or
        it is not UTF-8) runs alone and its row follows only if it ran.
        """
        if self.sql is None:
            return {}
        found: dict[int, _Migration] = {}
        refusals: list[str] = []
        for index, step in enumerate(manifest.sql):
            if step.migration_module is None or step.when != when or step.path is None:
                continue
            name = _render(step.path, vals, "sql path")
            path = clone / name
            if not path.is_file():
                continue
            _look_again(clone, name)
            data = path.read_bytes()
            digest = hashlib.sha1(data).hexdigest().upper()
            record = (
                f"INSERT INTO `{MIGRATIONS_TABLE}` (`Name`, `Module`, `Hash`, `AppliedAt`) "
                f"VALUES ({_sql_string(PurePosixPath(name).stem)}, "
                f"{_sql_string(step.migration_module)}, {_sql_string(digest)}, NOW());"
            )
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                refusals.append(
                    f"{name}: not UTF-8 text ({exc.reason} at byte {exc.start}), and Yu'lon "
                    "sends a package's SQL as text"
                )
                continue
            body = text if text.endswith("\n") else text + "\n"
            alone = transaction_refusal(name, text)
            if alone:
                # Still ONE script: `mysql` stops at the first error, so the row
                # is written only when every statement of the file succeeded.
                found[index] = _Migration(
                    name, digest, record, MIGRATIONS_TABLE_DDL + body + record + "\n", alone
                )
                continue
            found[index] = _Migration(
                name,
                digest,
                record,
                MIGRATIONS_TABLE_DDL + "START TRANSACTION;\n" + body + record + "\nCOMMIT;\n",
                "",
            )
        if refusals:
            raise ApplyRefusal(f"{manifest.id}: nothing was run. " + " ".join(refusals))
        return found

    def _already_in_the_ledger(
        self, manifest: Manifest, migrations: Mapping[int, _Migration]
    ) -> frozenset[int]:
        """The ledgered steps whose file the database's `migrations` table already holds (T596).

        Asked per database and Module, once, before the first statement of the
        press. Compared exactly, as the server's updater compares `Module:Hash`
        in a C++ map: a row in another case or under another Module is a
        different migration to it, so it is one here too.

        No table at all is a real answer -- a world that has never started, whose
        updater makes the table on its first run -- and means nothing is applied.
        Anything that cannot be READ refuses the press: "could not ask" sent as
        "nothing applied" is how a file runs twice.
        """
        if not migrations:
            return frozenset()
        reader = self.sql if isinstance(self.sql, SqlReader) else None
        held: dict[tuple[Db, str], set[str]] = {}
        done: set[int] = set()
        for index, migration in migrations.items():
            step = manifest.sql[index]
            assert step.migration_module is not None
            key = (step.db, step.migration_module)
            if key not in held:
                held[key] = self._ledger_hashes(manifest, reader, *key)
            if migration.digest in held[key]:
                done.add(index)
            # Two files with the same bytes are ONE migration to the updater
            # (its map is keyed `Module:Hash`): the first is sent, the rest are
            # done once it is (Codex review). `migrations` is in step order.
            held[key].add(migration.digest)
        return frozenset(done)

    def _ledger_hashes(
        self, manifest: Manifest, reader: SqlReader | None, db: Db, module: str
    ) -> set[str]:
        why = "this install has no database reader"
        if reader is not None:
            try:
                table = reader.query(
                    db,
                    "SELECT COUNT(*) FROM information_schema.TABLES WHERE "
                    f"TABLE_SCHEMA = DATABASE() AND TABLE_NAME = '{MIGRATIONS_TABLE}'",
                )
                if table.strip() in ("", "0"):
                    return set()
                rows = reader.query(
                    db,
                    # BINARY: the column is `utf8_general_ci`, and the updater's
                    # `Module:Hash` key is compared case-sensitively (Codex review).
                    f"SELECT Hash FROM `{MIGRATIONS_TABLE}` "
                    f"WHERE BINARY Module = {_sql_string(module)}",
                )
                return {line.strip() for line in rows.splitlines() if line.strip()}
            except Exception as exc:  # noqa: BLE001 - every failure is "could not read"
                why = f"{type(exc).__name__}: {exc}"
        raise ApplyRefusal(
            f"{manifest.id}: Yu'lon could not read the {db} database's migrations ledger "
            f"({why}), so it cannot tell which of this item's files the database already has. "
            "No SQL was run and no rows were written."
        )

    def _back_up_before_sql(
        self, manifest: Manifest, when: When, ledgered: Set[int], log: _Log
    ) -> bool:
        """E2 (T596): the backup of the databases this press will write, before the first write.

        Only those databases (owner, 2026-10-08), so a press that sends nothing
        -- every file already in the ledger -- takes none. A backup that fails
        refuses the press with nothing sent. It can take minutes, so the
        running-world guard is asked again after it, as after the database start.
        Returns whether a backup was taken, so the caller reads the ledger again.
        """
        if self.sql_backup is None or self.sql is None:
            return False
        dbs = tuple(
            sorted(
                {
                    step.db
                    for index, step in enumerate(manifest.sql)
                    if step.when == when and step.applied_by == "direct" and index not in ledgered
                }
            )
        )
        if not dbs:
            return False
        try:
            line = self.sql_backup.before(manifest, dbs)
        except Exception as exc:  # noqa: BLE001 - any failure to back up is one answer here
            refused = ApplyRefusal(
                f"{manifest.id}: a backup of the {', '.join(dbs)} database could not be taken "
                f"before its database changes, so none were sent. {exc}"
            )
            refused.detail = getattr(exc, "detail", "") or ""
            raise refused from exc
        if not line:
            return False
        log.done.append(line)
        if self._refuse_direct_sql_into_a_running_world(manifest, when):
            log.world_stopped = True
        return True

    def _run_migration(self, step: SqlStep, migration: _Migration, log: _Log) -> None:
        """Send a ledgered file and its row as ONE script: in a transaction when it can be.

        Either way the row is the script's last statement and `mysql` stops at the
        first error, so the row exists only when the whole file ran. A file that
        cannot be one transaction (DDL commits by itself) can still be left part
        applied by a failure, and the error says so.
        """
        assert self.sql is not None
        where = f"recorded in its migrations ledger as {step.migration_module}"
        try:
            try:
                self.sql.run_statement(step.db, migration.text)
            except ApplyError:
                raise
            except (OSError, ValueError) as exc:
                # An encode error or a broken pipe is not an `ApplyError`, so it used to
                # skip the words below and the caller's handling of one (review,
                # 2026-10-09). `UnicodeError` is a `ValueError`.
                raise ApplyError(f"{migration.name}: sending it failed ({exc})") from exc
        except ApplyError as exc:
            if migration.alone:
                exc.args = (
                    f"{exc}. {migration.name} could not run inside one transaction "
                    f"({migration.alone}), so the statements before the failing one may have "
                    "stayed applied, and its row in the migrations ledger was not written: "
                    "check the database before installing again, which sends the whole file "
                    "again.",
                    *exc.args[1:],
                )
            raise
        if migration.alone:
            log.done.append(
                f"sql {migration.name} → {step.db}, then {where} (not one transaction: "
                f"{migration.alone})"
            )
        else:
            log.done.append(f"sql {migration.name} → {step.db} ({where})")

    def _run_transaction(
        self, step: SqlStep, planned: tuple[tuple[str, ...], str], log: _Log
    ) -> None:
        """`path` and every `then` file as ONE text inside one transaction (T100 review).

        Sent over `run_statement()` -- the runner every inline step already
        uses, which pipes the text into `mysql` on stdin. `mysql` reading a
        script stops at the first error, and the session it ends rolls back the
        transaction still open, so a chosen file that fails takes the reset
        before it with it. That holds only for statements that do not commit on
        their own, which `_plan_sql()` has already made sure of for every file
        (`transaction_refusal()`). `item_template` is InnoDB on AzerothCore --
        read on the live world database, see the T100 gate -- which is what
        makes the rollback real.
        """
        assert self.sql is not None
        names, text = planned
        self.sql.run_statement(step.db, text)
        for name in names:
            log.done.append(f"sql {name} → {step.db}")

    def _run_sql(
        self,
        step: SqlStep,
        clone: Path,
        vals: Mapping[str, str],
        log: _Log,
        planned: tuple[tuple[str, ...], str] | None = None,
    ) -> None:
        assert self.sql is not None
        if step.statement is not None:
            self.sql.run_statement(step.db, _render(step.statement, vals, "sql statement"))
            log.done.append(f"sql inline → {step.db}")
            return
        if step.then:
            assert planned is not None, "a `then` step runs only from `_plan_sql()`'s text"
            self._run_transaction(step, planned, log)
            return
        assert step.path is not None
        pattern = _render(step.path, vals, "sql path")
        files = sorted(clone.glob(pattern)) if _is_glob(pattern) else [clone / pattern]
        for path in files:
            _look_again(clone, path.relative_to(clone).as_posix())
            if not path.is_file():
                raise ApplyError(f"sql file missing in clone: {path}")
            self.sql.run_file(step.db, path)
            log.done.append(f"sql {_rel(clone, path)} → {step.db}")

    def _ask_db(self, check: ExistsCheck) -> tuple[bool | None, str]:
        """Did a row come back — `True`, `False`, or `None` for *could not ask*, and why.

        Three-valued for `docker._running()`'s reason, and here the third value
        is not a rare one: the case T63 exists for — `acore_playerbots` before
        mod-playerbots has ever started — is a schema that does not exist, and a
        `mysql` told to connect to it fails rather than returning no rows. So
        *the database is not there yet* and *the table is not there yet* arrive
        by two different routes and must mean the same thing to both callers.

        The query is sent UNRENDERED. Only `Prompt.exists` templates over the
        user's answers; a `SqlStep` check is the catalog's own sentence about
        the module's own tables, `test_manifest.py::test_no_sql_step_check_
        carries_a_template_field` holds every shipped one to that, and rendering
        here would mean a `{` in somebody's SQL could raise inside a check whose
        whole job is to answer a question.
        """
        if not isinstance(self.sql, SqlReader):
            return None, "this install has no database reader"
        try:
            rows = self.sql.query(check.db, check.query)
        except Exception as exc:  # noqa: BLE001 - every seam failure is one answer here
            return None, f"{type(exc).__name__}: {exc}"
        return bool(rows.strip()), ""

    def _check_hold(self) -> None:
        """Between an action's steps: stop at once if another Yu'lon's "Stop anyway" ended the hold.

        The SQL checks between its statements (`_refuse_if_the_hold_was_lost`); this is the same
        for the rest of an Install, Remove or Configure -- the clone, the copies, the folders,
        the patches and the conf edits -- so nothing more is written under a server that
        another Yu'lon has just stopped (T607 review).
        """
        if self._hold_lost is not None and self._hold_lost.is_set():
            raise ApplyRefusal(forgetting.ACTION_HOLD_LOST)

    def _refuse_if_the_hold_was_lost(self) -> None:
        """No statement is sent once another Yu'lon's Stop anyway ended this press's hold (T568)."""
        if self._hold_lost is not None and self._hold_lost.is_set():
            raise ApplyRefusal(forgetting.SQL_HOLD_LOST)

    def _precondition_met(self, step: SqlStep, log: _Log) -> bool:
        """Whether this step's turn has come — and if not, why, in the report.

        T63. A direct step can be correct and still be too early: `mod-city-bots`
        writes `playerbots_account_type`, which mod-playerbots creates on the
        world server's FIRST start, and that start is after the rebuild an
        install only *reports*. Before this, the step would have been run
        regardless and `mysql` would have failed on a missing table — an
        `ApplyError` out of `_run_sql()`, after the clone, the deploy and the
        patches, for a module that is in fact installed correctly and merely not
        finished. That is a press reported as broken when the true answer is
        "come back after the rebuild".

        Three decisions:

        * **Skipped, not refused.** Everything this press did is real and worth
          keeping, and the remaining work is the user's (rebuild, start once).
          The sentence goes in `skipped`, which the Modules tab already prints
          under `– skipped:` (`controller_view.py::_format_apply_report`), so
          nothing new has to be reached for the user to be told.
        * **Fails CLOSED.** `None` — no reader, or a query that raised — skips
          too, carrying the seam's own words. *Could not ask* is not *yes*, and
          the write on the other side of this question is a `DROP TABLE`.
        * **Per step, not a pre-pass.** Unlike the running-world guard, a
          precondition is about ONE step's own tables; a manifest's other steps
          are not implicated and are not held back by it.
        """
        self._refuse_if_the_hold_was_lost()
        if step.precondition is None:
            return True
        found, why = self._ask_db(step.precondition)
        if found:
            return True
        detail = (
            step.precondition.missing if found is False else f"{why}. {step.precondition.missing}"
        )
        log.skipped.append(f"{_step_name(step)}: {detail}")
        return False

    def _verify_sql(self, manifest: Manifest, step: SqlStep, log: _Log) -> None:
        """Prove the step produced the state it claims, or raise saying which half did not.

        T63, and the half that is a port rather than an invention:
        `city_bots_import_roster()` in `guides/wow-wotlk/wow-manage.sh` counts
        400 roster rows AND 400 city-bot account types after its import and
        calls anything else a failure, because `mysql` exiting 0 over a file of
        400 inserts says the statements parsed, not that the cast is there.

        **Each entry is asked separately and says its own sentence**, which is
        the whole reason `verify` is a list and not one query with two clauses:
        a single check that both counts are 400 is green for two different
        reasons and red for two more, and a refusal that cannot say which half
        failed sends the operator to look in the wrong table.

        It raises, like every other refusal in this engine — but the message is
        careful not to claim nothing happened, because something did: the file
        ran. A `skipped` line would be the worse lie of the two (the module
        would be marked installed with its roster half-written), and a repeat is
        safe: the roster file drops and recreates its own table, so pressing
        Install again after fixing the cause is a repair and not a second copy.

        `None` — no reader, or a query that raised — is reported and does NOT
        refuse, and that is the opposite of `_precondition_met()`'s fail-closed
        on purpose: there the unknown gates a write, here the write has already
        happened and an unaskable database is not evidence against it.
        """
        for check in step.verify:
            found, why = self._ask_db(check)
            if found:
                continue
            if found is None:
                log.skipped.append(
                    f"{_step_name(step)}: ran, but NOT checked against the database ({why}), "
                    f"so {check.missing[0].lower() + check.missing[1:]} would not be noticed here"
                )
                continue
            raise ApplyRefusal(
                f"{manifest.id}: {check.missing}. {_step_name(step)} was run — the file's "
                f"statements reached the database — so this is the result being wrong and not "
                f"the step being skipped. Fix the cause and {step.when} again: the import "
                f"replaces its own rows, so a repeat repairs rather than duplicates."
            )

    def _conf(
        self,
        manifest: Manifest,
        clone: Path,
        vals: Mapping[str, str],
        log: _Log,
        *,
        first: bool = False,
    ) -> None:
        for conf in manifest.conf:
            if _is_glob(conf.file) or not conf.file.endswith(_CONF_KEY_WRITE_SUFFIXES):
                continue  # Lua/DB-table "conf" is patched or prompted, not key-written
            target = self.server_dir / conf.file
            if first and conf.template is not None and target.is_file():
                _look_again(clone, conf.template)
                template = clone / conf.template
                # A conf written for this module -- every key its own template sets is
                # there, as after a Remove and Install of the same module -- keeps the
                # player's settings in effect (review round 2). Another module's (AH Bot's
                # under AH Bot Plus) goes aside.
                if not (template.is_file() and _conf_written_from(target, template)):
                    self._set_an_earlier_conf_aside(manifest, conf.file, target, log)
            if conf.template is not None and not target.exists():
                _look_again(clone, conf.template)
                template = clone / conf.template
                if not template.is_file():
                    log.skipped.append(f"conf {conf.file}: template {conf.template} not in clone")
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(template, target)
                _comment_unreadable_lines(target)
                log.done.append(
                    f"activate {conf.file} from {conf.template} — the world reads "
                    f"{conf.file} at its next start"
                )
                log.conf_restart = True
            self._add_new_conf_keys(manifest, clone, conf, target, log)
            writes = [(k.key, k.default) for k in conf.keys if k.default is not None]
            # A key the catalog names with no `default` is a step nobody takes.
            # Measured on yulon-ubuntu 2026-09-08 (8.7a, defect 1): the four
            # `mod_npc_beastmaster.conf` keys and `Creatures.CustomIDs` on the
            # core's own `worldserver.conf` were dropped here in silence — absent
            # from `done`, absent from `skipped`, with the file byte-identical
            # afterwards. Reported rather than filled in: which value belongs in
            # a user's core configuration is the catalog's sentence to write, and
            # `Creatures.CustomIDs` in particular is an APPEND to a list this
            # applier has no syntax for.
            valueless = [k.key for k in conf.keys if k.default is None]
            if valueless:
                log.skipped.append(
                    f"conf {conf.file}: no value in the catalog for "
                    f"{', '.join(valueless)} — not written"
                )
            if not writes:
                continue
            if not target.is_file():
                log.skipped.append(f"conf {conf.file}: file missing, keys not written")
                continue
            changed = False
            restoring = {k.key for k in conf.keys if k.restore}
            for key, default in writes:
                value = _render(default, vals, f"conf {key}")
                was = _raw_conf_value(target, key) if key in restoring else None
                mode = _set_conf_key(target, key, value)
                changed = changed or mode != "unchanged"
                if key in restoring and mode != "unchanged":
                    self._record_conf_before(manifest, conf.file, key, was, value, log)
            if not changed:
                continue  # every key already read this value: nothing to restart for
            log.done.append(
                f"set {len(writes)} key(s) in {conf.file} — the world reads "
                f"{conf.file} at its next start"
            )
            log.conf_restart = True

    def _add_new_conf_keys(
        self, manifest: Manifest, clone: Path, conf: ConfFile, target: Path, log: _Log
    ) -> None:
        """Append the keys the module's template has and the live conf lacks (T818).

        A module update re-runs `_conf()` over a conf the player has edited. New
        keys the module's `.conf.dist` adds never reached that file, so the
        server ran on the module's built-in default for them. This adds only
        those, with their comment blocks, and never changes an existing value:
        a key is there when the conf has it active or commented out. A key the
        player deleted on purpose comes back with the default -- the app does
        not track deliberate deletes.

        Guarded on the vocabulary, not on the whole file: the live conf must
        share at least one key with this same template. That is weaker than the
        first-install aside's `_conf_written_from` on purpose -- a conf that is
        missing the new keys fails that check BY DEFINITION, so using it here
        would run on nothing but a file that needs nothing. A player's own
        extra keys do not disqualify it (the rename keeps those too), and an
        empty or foreign file shares nothing and is left alone. Skipped for a
        template not in the clone; nothing to add writes nothing, backs up
        nothing, and says nothing. Backed up beside itself first
        (`tuning.backup`, which the Tuning tab's Revert lists) and written
        atomically, the way `playerbots_rename` settles. A file that cannot be
        read is left alone -- an install over it that rewrote bytes it could
        not decode would be the defect, not the repair.
        """
        if conf.template is None or not target.is_file():
            return
        _look_again(clone, conf.template)
        template = clone / conf.template
        if not template.is_file():
            return
        if not _conf_shares_keys(target, template):
            return
        try:
            before = target.read_text(encoding="utf-8")
            dist = template.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return
        # Local: the families package imports this module (through `installer`).
        from yulon.catalog.families.conf import add_missing_keys, replace_file  # noqa: PLC0415

        after, added = add_missing_keys(before, dist)
        if not added:
            return
        try:
            tuning.backup(target, root=self.server_dir)
            replace_file(target, after)
        except (OSError, tuning.TuningError, InstallerError) as exc:
            raise ApplyError(
                f"conf {conf.file} could not be updated with the module's new "
                f"setting(s) ({exc}), so nothing in it was changed."
            ) from exc
        log.done.append(
            f"added {added} new setting(s) to {conf.file}; your own values were not changed"
        )
        log.conf_restart = True

    def _record_conf_before(
        self, manifest: Manifest, rel: str, key: str, was: str | None, value: str, log: _Log
    ) -> None:
        """Keep what a `restore` key read before this write, for Remove to put back (T753)."""
        problem = module_answers.record_conf_before(self.server_dir, manifest, rel, key, was, value)
        if problem:
            log.skipped.append(
                f"{module_answers.ANSWERS_FILE}: the {key} value from before {manifest.name} "
                f"could not be saved ({problem}), so Remove will not put it back"
            )

    def _restore_conf(self, manifest: Manifest, log: _Log) -> None:
        """Put back the shared conf keys this module's install changed, if still its own (T753).

        Each `restore` key the install changed goes back to what the file held before,
        but only while it still reads what the install wrote: a value the player set since
        is theirs, and stays. A key the install added is taken out again. A key already back
        at its old value (a Remove that stopped after this step) is left as it is; the record
        is dropped by `_remove()` once everything else went through.
        """
        recorded = module_answers.conf_before(self.server_dir, manifest)
        for rel, keys in recorded.items():
            target = self.server_dir / rel
            for key, (was, wrote) in keys.items():
                try:
                    now = tuning.conf_value(target.read_text(encoding="utf-8"), key)
                except (OSError, UnicodeDecodeError) as exc:
                    log.skipped.append(
                        f"conf {rel}: could not be read ({exc}), so {key} was not put back"
                    )
                    continue
                if now == (None if was is None else _unquoted(was)):
                    continue  # an earlier Remove that stopped later already put it back
                if now != _unquoted(wrote):
                    log.skipped.append(
                        f"conf {rel}: {key} was changed since {manifest.name} set it, so it is "
                        "left as it is"
                    )
                    continue
                if was is None:
                    _drop_conf_key(target, key)
                    log.done.append(f"take {key} out of {rel}: {manifest.name} had added it")
                else:
                    _set_conf_key(target, key, was)
                    log.done.append(f"put back {key} = {was} in {rel}, as before {manifest.name}")
                log.conf_restart = True

    def _set_an_earlier_conf_aside(
        self, manifest: Manifest, rel: str, target: Path, log: _Log
    ) -> None:
        """Move a conf a FIRST install finds in its place aside, so its own template is used (T689).

        `_conf()` copies a template only where no file is, and Remove leaves the
        activated conf (a world built with the module still reads it until the
        Rebuild, T596). So the file a first install meets was an earlier install's:
        AH Bot, Remove, AH Bot Plus ran Plus on AH Bot's 69-key `mod_ahbot.conf`,
        without 443 of its 447 keys. Moved aside, never deleted: what the player
        tuned stays readable beside it under a name the world does not load. Only a
        first install (no checkout before this press): an Update or a reinstall over
        the checkout keeps the conf it has, as it always did.
        """
        aside = target.with_name(target.name + EARLIER_CONF_SUFFIX)
        number = 1
        while os.path.lexists(aside):
            aside = target.with_name(f"{target.name}{EARLIER_CONF_SUFFIX}.{number}")
            number += 1
        try:
            os.replace(target, aside)
        except OSError as exc:
            log.skipped.append(
                f"conf {rel}: an earlier install's file is there and could not be set aside "
                f"{_cannot_write(exc, target)}, so {manifest.name} runs on it instead of its own"
            )
            return
        log.done.append(
            f"set aside {rel} as {aside.name}: an earlier install left it, so "
            f"{manifest.name} starts from its own; your settings in it are kept there"
        )

    def _client(self, manifest: Manifest, clone: Path, log: _Log) -> None:
        """Copy this manifest's `client` steps into the game client's own folders.

        **Never the checkout's bookkeeping** (T65). Two `wow-tortoise` addons
        deploy with `src: "."` -- the addon IS the repository root -- so the
        copy carried `.git` and this app's `CLAIM_FILE` into
        `Interface/AddOns/<name>`. Git writes its pack and idx files 0444, and
        `copytree(dirs_exist_ok=True)` cannot open a 0444 destination for
        writing: the SECOND install of either addon died with a raw
        `shutil.Error` (Errno 13) before it had landed a single new file, so
        the addon could be installed once and never updated or reinstalled. A
        pinned install failed identically, which is why this is not T60's.

        Left out rather than force-overwritten: WoW reads the `.toc` and the
        files it names, so a copy of somebody's git history in the AddOns
        folder was never wanted -- it was 20+ MB of what the user's client has
        to scan, and it is why the manifests' notes claimed the `.git` copy was
        intended. Those notes are corrected with this change. A user who
        removes and reinstalls also gets no stale `.git` back, because the
        clone is where the history lives and it stays there.
        """
        if self.client_dir is not None:
            log.client_ran = True
        ready = self.client_dir is not None and self._writes_a_ready_client()

        def check(path: Path, file: bool) -> None:
            link = self._link_on_the_way(path, ready, file=file)
            if link is not None:
                raise ApplyError(
                    f"{link} became a link to another place while {manifest.id} was being "
                    f"installed, so the copy into your game client stopped there: writing "
                    f"through it would have changed what it points to. Anything copied before "
                    f"that stays in your game client: Remove takes back what it can prove is its "
                    f"own and names the rest. Replace the link with a real folder or file, or "
                    f"remove it, then install {manifest.id} again."
                )

        claimed = self._claimed_asides(log)
        # T613 review round 1: bytes already at a name are "already ours" only where
        # another item of this server or another server has a receipt for them.
        others = self._other_receipts(manifest.id) or {}
        for copy in log.previous_copies:
            if copy.folder:
                # The player's own folder set aside by an earlier install stays recorded.
                log.current_copies.setdefault(copy.path, copy)
        for step in manifest.client:
            if self.client_dir is None:
                log.skipped.append(f"client {step.src}: no client dir configured")
                continue
            src = clone / step.src
            _look_again(clone, step.src)  # on the way; `_plan_onto()` never enters one under it
            target = self._client_target(step, src)
            place: Callable[[Path, Path], object]
            if step.dest == "data":
                place = self._placer(step.src, log, claimed)
            elif step.dest == "addons" and manifest.origin is not None:
                # T613 PR-2: an OUTSIDE add-on's files get receipts, so its Remove
                # can take them back; a shipped add-on's folder is never deleted.
                if _path_key(target) in log.players_addons:
                    self._set_addon_folder_aside(step, target, log, manifest.id)
                place = self._placer(step.src, log, claimed, addon=target.name, shared=others)
            elif step.dest == "addons":
                # T613 review round 1: a shipped add-on's files are recorded too, so no
                # outside add-on takes them for its own; they are never taken back.
                place = self._recorder(step.src, target.name, log)
            else:
                place = _copy_unshared
            if src.is_dir():
                _copy_onto(src, target, place, check)
            elif src.is_file():
                check(target, False)
                target.mkdir(parents=True, exist_ok=True)
                dest = target / (client_names.match(os.listdir(target), src.name) or src.name)
                check(dest, True)
                place(src, dest)
            else:
                raise ApplyError(f"client source missing in clone: {src}")
            log.done.append(f"client {step.src} → {step.dest}")
        log.client_copies = list(log.current_copies.values())

    def _missing_addon_files(self, manifest: Manifest) -> list[tuple[Path, Path]]:
        """`(clone file, client path)` for each file of an `addons` step the client lacks (T612).

        Reads the existing clone and the client folder and nothing else: no git, no network.
        A file still there under any spelling of its name (`_plan_onto()`) is not missing,
        whatever the player did to its contents.
        """
        clone = self.clone_dir(manifest)
        if self.client_dir is None or not clone.is_dir():
            return []
        lacking: list[tuple[Path, Path]] = []
        for step in manifest.client:
            src = clone / step.src
            if step.dest != "addons" or not src.is_dir():
                continue
            _look_again(clone, step.src)
            target = self._client_target(step, src)
            lacking.extend(
                (source, dest)
                for source, dest in _plan_onto(src, target)
                if not os.path.lexists(dest)
            )
        return lacking

    def client_files_missing(self, manifest: Manifest) -> tuple[Path, ...]:
        """The client files of `manifest`'s add-on steps that its clone has and the client lacks.

        T612. A deleted ready-to-play client, made again, or an add-on folder deleted by hand,
        leaves the clone installed and the files gone. Local reads only.
        """
        return tuple(dest for _source, dest in self._missing_addon_files(manifest))

    def put_back_client_files(self, manifest: Manifest) -> tuple[Path, ...]:
        """Copy back, from the existing clone, each add-on file the client lacks; the paths put.

        T612. Never touches git or the network, never overwrites a file that is there (an
        edit stays), and records nothing: the clone's claim is what it was. Writes through
        no link (`_link_on_the_way()`).

        Raises:
            ApplyError: a link now stands on the way to a file, or a file could not be copied.
        """
        ready = self.client_dir is not None and self._writes_a_ready_client()
        put: list[Path] = []
        for source, dest in self._missing_addon_files(manifest):
            link = self._link_on_the_way(dest, ready, file=True)
            if link is not None:
                raise ApplyError(
                    f"{link} is a link to another place, so {manifest.id} was not put back "
                    "into your game client there: writing through it would change what it "
                    "points to."
                )
            dest.parent.mkdir(parents=True, exist_ok=True)
            _copy_unshared(source, dest)
            put.append(dest)
        return tuple(put)

    def _set_addon_folder_aside(
        self, step: ClientFile, target: Path, log: _Log, item_id: str
    ) -> None:
        """Move the player's own add-on folder at `target` aside whole, recorded first (r1).

        Recorded twice before the rename: in the claim, and in `ADDON_ASIDES_FILE` beside
        the server, which outlives the clone (re-review).
        """
        aside = target.with_name(target.name + FOLDER_ASIDE_SUFFIX)
        number = 0
        while os.path.lexists(aside):
            number += 1
            aside = target.with_name(f"{target.name}{FOLDER_ASIDE_SUFFIX}.{number}")
        if log.persist is None:
            raise ApplyError(
                f"{target} is an add-on of yours, and Yu'lon has no record of this install to "
                "note where it would move it, so it was not moved and nothing was copied over it."
            )
        key = str(target)
        # The note is this server's shared state: written under the server's cross-process hold
        # (T568), which an Install already holds (`_held()` is shared with an outer one).
        with self._held(f"Set your {target.name} add-on aside"):
            log.current_copies[key] = ClientCopy(
                step=step.src,
                path=key,
                sha256="",
                aside=str(aside),
                addon=target.name,
                folder=True,
            )
            note = {"item": item_id, "addon": target.name, "target": key, "aside": str(aside)}
            noted: list[dict[str, str]] | None = None
            try:
                log.persist(self._claim_copies(log))
                noted = _add_addon_aside(self.server_dir, note)
                os.rename(target, aside)
            except BaseException:
                self._unplan(log, key, None)
                if noted is not None:
                    self._forget_addon_aside(note["aside"])
                raise
        log.new_asides[key] = str(aside)
        log.done.append(
            f"set your own {target.name} add-on aside as {aside.name} in {target.parent}"
        )

    def _recorder(self, step: str, addon: str, log: _Log) -> Callable[[Path, Path], None]:
        """`_copy_unshared()` for a SHIPPED add-on, with a receipt marked `shipped` (r1)."""

        def place(src: Path, dest: Path) -> None:
            _copy_unshared(src, dest)
            try:
                digest = sha256_of(dest)
            except OSError:
                return
            log.current_copies[str(dest)] = ClientCopy(
                step=step, path=str(dest), sha256=digest, addon=addon, shipped=True
            )

        return place

    def _client_target(self, step: ClientFile, src: Path) -> Path:
        """The client folder a `client` step copies into, under the names already on disk."""
        assert self.client_dir is not None
        if step.dest == "addons":
            where = f"Interface/AddOns/{step.name or src.name}"
        elif step.dest == "interface":
            where = "Interface"
        else:
            where = client_names.DATA_FOLDER
        # The client's own folders, whatever their case (T261/T262): `data/` and
        # `interface/addons/` are those folders on a disk that tells cases apart.
        return self.client_dir.joinpath(*client_names.on_disk(self.client_dir, where).parts)

    def _data_destinations(self, manifest: Manifest, clone: Path) -> list[tuple[str, Path]]:
        """`(step, path)` for every file this manifest's `dest: data` steps would write.

        Reads only (`_plan_onto()`): for the module-on-module refusal and for the
        asides an earlier install left with no record. Empty with no client folder.
        """
        if self.client_dir is None:
            return []
        out: list[tuple[str, Path]] = []
        for step in manifest.client:
            if step.dest == "data":
                _target, files = self._step_destinations(step, clone)
                out.extend((step.src, dest) for dest in files)
        return out

    def _step_destinations(self, step: ClientFile, clone: Path) -> tuple[Path, list[Path]]:
        """The folder a `client` step copies into, and every file it would write there.

        Reads only (`_plan_onto()`). No files for a source missing from the clone,
        which `_client()` refuses on its own.
        """
        src = clone / step.src
        target = self._client_target(step, src)
        if src.is_dir():
            return target, [dest for _source, dest in _plan_onto(src, target)]
        if src.is_file():
            names = os.listdir(target) if target.is_dir() else []
            return target, [target / (client_names.match(names, src.name) or src.name)]
        return target, []

    def _refuse_links(self, manifest: Manifest, clone: Path) -> None:
        """Refuse an install whose client copy would write through a link (T300).

        The rule is `yulon.links`': a walk or a copy never goes through a link it
        did not choose. A file copied onto a symlink or junction lands in the file
        it points to, wherever that is, and a folder that is one takes every file
        under it there. So, before anything of the module is copied or deployed:

        * in a ready-to-play client (its marker, or the origins it was made from),
          which Yu'lon makes with no link in it, a link anywhere from the client
          folder down to a file the copy writes is refused;
        * in the player's own client a linked folder is the player's choice (a
          `Data/` on another drive) and is followed, but a linked file is refused:
          writing it would change the file it points to, maybe another client's.

        Raises:
            ApplyRefusal: naming every such link.
            OSError: a path on the way could not be looked at.
        """
        if self.client_dir is None:
            return
        client = self.client_dir
        ready = self._writes_a_ready_client()
        found: set[Path] = set()
        looked: set[Path] = set()
        for step in manifest.client:
            target, files = self._step_destinations(step, clone)
            found.update(dest for dest in files if links.is_link(dest))
            if not ready:
                continue
            for folder in {target, *(dest.parent for dest in files)}:
                while folder != client and folder.is_relative_to(client) and folder not in looked:
                    looked.add(folder)
                    if links.is_link(folder):
                        found.add(folder)
                    folder = folder.parent
        if not found:
            return
        named = "; ".join(str(path) for path in sorted(found))
        if ready:
            why = (
                "Yu'lon made this ready-to-play client without links, so something else put "
                "them there. Replace each with a real folder or file, or remove it, then "
                f"install {manifest.id} again."
            )
        else:
            why = (
                "Replace each linked file with a copy of the file it points to, or remove "
                f"it, then install {manifest.id} again."
            )
        raise ApplyRefusal(
            f"{manifest.id} would write into your game client through a link, which would "
            f"change what the link points to instead: {named}. {why} Nothing of "
            f"{manifest.id} was put into your game client or deployed."
        )

    def _refuse_checkout_links(
        self, manifest: Manifest, clone: Path, action: When, vals: Mapping[str, str]
    ) -> None:
        """Refuse `action` if anything it reads or writes in the checkout is reached through a link.

        T530. A module repository may hold symlinks (and "Install from link..."
        lets any repository be a module); every step that reads the checkout
        followed them, so `secret -> /home/<user>/.ssh/id_rsa` or `up -> ../../..`
        put a file from elsewhere on the player's disk into the server folder, the
        game client or the database, and an `in_clone` patch through one rewrote
        it. The rule is `yulon.links`': never through a link Yu'lon did not choose,
        and a module's links are the repository's choice, not Yu'lon's.

        Looked at, without following anything, for each path `action` reads or
        writes (`_checkout_paths()`): every folder on the way from the checkout to
        it, the path itself, and for a folder that is copied, or the fixed folder
        in front of a glob, everything under it. A link there refuses the action,
        whether it points outside the checkout or inside it: no shipped module
        has one (measured 2026-10-07, all 37 repositories), refusing needs only
        "is this a link", and following one safely needs a containment test on
        the resolved path and a loop guard (`up -> ..` points inside). Run before
        `action` changes anything; a link elsewhere in the checkout, where
        nothing of Yu'lon's looks, is left alone.

        Raises:
            ApplyRefusal: naming the module, the link and where it points.
        """
        if not clone.is_dir():
            return
        for rel, ignore, whole in _checkout_paths(manifest, action, vals):
            link = _checkout_link(clone, rel, whole_tree=True, ignore=ignore, top=not whole)
            if link is not None:
                raise ApplyRefusal(_checkout_link_said(manifest.id, clone, link, action))

    def _writes_a_ready_client(self) -> bool:
        """Whether `client_dir` is a ready-to-play client: its marker, or its origins."""
        assert self.client_dir is not None
        return bool(self.client_origins) or os.path.lexists(self.client_dir / play_client.MARKER)

    def _link_on_the_way(self, path: Path, ready: bool, *, file: bool) -> Path | None:
        """The link a write to `path` would now go through, or None: `_refuse_links()` at the copy.

        `_refuse_links()` looks before deploy and SQL, which can take minutes; the
        copy asks again for each folder and file as it writes it (Codex review of
        T300), so a link made meanwhile stops the copy at the link. The same rule:
        in a ready-to-play client the outermost link from the client folder down to
        `path`; in the player's own client only `path` itself, and only a file.
        What it does not cover is a link made between this look and the write a
        moment later, which no path-based copy can rule out.

        Raises:
            OSError: a path on the way could not be looked at.
        """
        client = self.client_dir
        assert client is not None
        if not ready:
            return path if file and links.is_link(path) else None
        way = [path, *(folder for folder in path.parents if folder.is_relative_to(client))]
        for folder in reversed(way):
            if folder != client and links.is_link(folder):
                return folder
        return None

    def _here(self, path: str) -> Path:
        """A receipt's path in the client this applier writes to (`rebased()`)."""
        if self.client_dir is None:
            return Path(path)
        return rebased(Path(path), self.client_dir, self.client_origins)

    def _receipts_by_item(self) -> list[tuple[str, ClientCopy]]:
        """Every client-file receipt of this server's clones, with the id of the item that wrote it.

        The key is `id_for_folder(name)` and not the folder: a claim is written with the
        manifest's id, so the folder's own spelling would read every claim of a capitals
        item as another item's (`client_receipts()` has the argument, T861).
        """
        found: list[tuple[str, ClientCopy]] = []
        for folder in sorted(set(CLONE_DIRS.values())):
            for name in sorted(docker.clone_names(self.server_dir / folder)):
                clone = self.server_dir / folder / name
                item_id = id_for_folder(name)
                found.extend((item_id, copy) for copy in read_client_copies(clone, item_id=item_id))
        return found

    def _claimed_asides(self, log: _Log) -> set[Path]:
        """Every aside a receipt of this server records, in this client; and this run's."""
        claimed: set[Path] = set()
        copies = [copy for _item, copy in self._receipts_by_item()]
        for copy in [*copies, *log.previous_copies, *log.current_copies.values()]:
            claimed.update(self._here(name) for name in (copy.aside, *copy.kept) if name)
        return claimed

    def _refuse_a_clash(self, manifest: Manifest, clone: Path) -> None:
        """Refuse an install whose client file is a file ANOTHER module put there (lead, T262).

        Setting the other module's file aside would chain: removing either would
        then put the wrong file under the live name. So both modules are named, and
        nothing of this one goes into the client or the server.
        """
        mine = {dest: step for step, dest in self._data_destinations(manifest, clone)}
        if not mine:
            return
        clashes: dict[str, list[str]] = {}
        for item, copy in self._receipts_by_item():
            if item == manifest.id:
                continue
            path = self._here(copy.path)
            if path in mine and os.path.lexists(path):
                clashes.setdefault(item, []).append(path.name)
        if not clashes:
            return
        said = "; ".join(
            f"{', '.join(sorted(set(names)))}, which {item} put there"
            for item, names in clashes.items()
        )
        raise ApplyRefusal(
            f"{manifest.id} would put a file into your game client under a name another module "
            f"already uses: {said}. Remove {' and '.join(sorted(clashes))} first, then install "
            f"{manifest.id}. Nothing of {manifest.id} was put into your game client or deployed."
        )

    def _placer(
        self,
        step: str,
        log: _Log,
        claimed: set[Path],
        *,
        addon: str = "",
        shared: Mapping[str, object] | None = None,
    ) -> Callable[[Path, Path], None]:
        """`_copy_unshared()`, after setting aside a file of the player's at the name.

        The owner's decision on the cold review of T262 ("set aside, put back"):
        overwriting the player's `Data/patch-a.mpq` of another mod, then deleting it at
        Remove because its hash was the one Yu'lon wrote, lost it. So a file there
        whose bytes differ from the module's moves to a free `<name>` +
        `ASIDE_SUFFIX` sibling first, whatever case brought the name here, exact
        included, and a read-only one too: a rename clears no flag and needs none
        cleared. Not set aside:

        * the same bytes: that file is the module's patch already;
        * a file this item put there itself, by its earlier receipt with the bytes
          that receipt recorded: a reinstall replaces its own copy, and the
          player's file set aside the first time stays recorded (carried over);
        * a file shared through a hard link (a ready-to-play client's archive and
          the player's own): replaced as before, its inode untouched;
        * anything but a plain file: a link is refused before the copy
          (`_refuse_links()`, T300) and by `_copy_unshared()` itself.

        A file written by this same step is overwritten, so two source names that
        land on one name set nothing aside twice. Every receipt goes into
        `log.current_copies`; one whose player's file is about to be moved is
        written to the claim BEFORE the rename (`_set_aside()`), so a failure or a
        crash after it never leaves the player's file moved and unrecorded.

        `addon` (T613 PR-2) is an outside add-on's folder name, carried on each
        receipt. For such a file the same bytes already at the name -- the same
        add-on installed into a set client by another server -- are recorded and
        not copied again.
        """
        ours = {self._here(copy.path): copy for copy in log.previous_copies}
        fresh: set[Path] = set()

        def place(src: Path, dest: Path) -> None:
            previous = ours.get(dest)
            before = log.current_copies.get(str(dest))
            if before is None:
                before = ClientCopy(
                    step=step,
                    path=str(dest),
                    sha256=sha256_of(src),
                    aside=previous.aside if previous is not None else "",
                    kept=previous.kept if previous is not None else (),
                    aside_unknown=previous.aside_unknown if previous is not None else False,
                    addon=addon,
                )
                before = self._adopt_orphans(before, dest, claimed, log)
            if (
                addon
                and dest not in fresh
                and _path_key(dest) in (shared or {})
                and _holds_these_bytes(dest, before.sha256)
            ):
                fresh.add(dest)
                log.current_copies[str(dest)] = before
                return
            if dest not in fresh:
                before = self._set_aside(
                    src, dest, previous, before, log, same_bytes_too=bool(addon)
                )
            fresh.add(dest)
            log.current_copies[str(dest)] = before
            _copy_unshared(src, dest)
            try:
                landed = replace(before, sha256=sha256_of(dest))
            except OSError as exc:
                if not (before.aside or before.kept):
                    logger.warning(
                        f"could not hash {dest} after copying it, so it is not recorded: {exc}"
                    )
                    del log.current_copies[str(dest)]
                return
            log.current_copies[str(dest)] = landed

        return place

    @staticmethod
    def _adopt_orphans(copy: ClientCopy, dest: Path, claimed: set[Path], log: _Log) -> ClientCopy:
        """Take on the asides of `dest` that no receipt records (belt), each in its own role.

        Only `<name>.yulon-module-old` itself, and only while the live name is free or
        holds this module's own bytes, is the player's file an earlier install moved
        and never recorded: it becomes this receipt's aside, put back at Remove. Every
        other one -- a numbered copy, which is a changed copy an earlier Remove named
        as kept (m910q live check, D2), or one beside a file of the player's -- is
        recorded as kept: named at Remove, never moved over the live name.
        """
        orphans = [path for path in _aside_names(dest) if path not in claimed]
        if not orphans:
            return copy
        claimed.update(orphans)
        primary = dest.name.casefold() + ASIDE_SUFFIX
        live_is_ours = not os.path.lexists(dest) or _same_hash(dest, copy.sha256)
        aside = copy.aside
        kept = list(copy.kept)
        for orphan in orphans:
            if not aside and orphan.name.casefold() == primary and live_is_ours:
                aside = str(orphan)
                log.done.append(
                    f"found your own {dest.name} set aside as {orphan.name} in {dest.parent} "
                    "by an earlier install that left no record of it; removing this module "
                    "puts it back"
                )
                continue
            kept.append(str(orphan))
            log.done.append(
                f"found {orphan.name} beside {dest.name} in {dest.parent}, a copy of yours "
                "Yu'lon kept earlier; it stays as it is, and removing this module names it"
            )
        return replace(copy, aside=aside, kept=tuple(kept))

    def _set_aside(
        self,
        src: Path,
        dest: Path,
        previous: ClientCopy | None,
        copy: ClientCopy,
        log: _Log,
        *,
        same_bytes_too: bool = False,
    ) -> ClientCopy:
        """Move the player's `dest` to a free aside name when `_placer()`'s rule says so.

        `same_bytes_too` (an outside add-on's file, T613 review round 1): a file of the
        player's with the add-on's own bytes is set aside as well, so Remove puts
        theirs back rather than deleting a file Yu'lon did not put there.

        The receipt naming the aside is written to the claim FIRST (`log.persist`),
        then the file is renamed: a crash between the two leaves a record of an
        aside that is not there yet, which Remove passes over, and never a moved
        file with no record. No claim to write to refuses the move instead, with
        the player's file untouched.
        """
        try:
            st = os.lstat(dest)
        except FileNotFoundError:
            return copy
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            return copy
        here = sha256_of(dest)
        if here == sha256_of(src) and not same_bytes_too:
            return copy
        if previous is not None and here == previous.sha256:
            return copy  # this item's own copy from an earlier install
        aside = dest.with_name(dest.name + ASIDE_SUFFIX)
        number = 0
        while os.path.lexists(aside):
            number += 1
            aside = dest.with_name(f"{dest.name}{ASIDE_SUFFIX}.{number}")
        if copy.aside:
            # An aside is already recorded for this name (a reinstall over a file the
            # player changed since): that one is the player's original and stays the one
            # Remove puts back. This one is kept and recorded too, and named.
            planned = replace(copy, kept=(*copy.kept, str(aside)))
            said = (
                f"kept your changed {dest.name} as {aside.name} in {dest.parent}; "
                "Yu'lon will not delete it"
            )
        else:
            planned = replace(copy, aside=str(aside))
            said = f"set your own {dest.name} aside as {aside.name} in {dest.parent}"
        if log.persist is None:
            raise ApplyError(
                f"{dest} is a file of yours that this module's {dest.name} would replace, and "
                "Yu'lon has no record of this install to note where it would move yours, so it "
                "was not moved and nothing was copied over it."
            )
        key = str(dest)
        prior = log.current_copies.get(key)
        log.current_copies[key] = planned
        try:
            log.persist(self._claim_copies(log))
            os.rename(dest, aside)
        except BaseException:
            # Nothing moved (the record could not be written, or the rename was
            # refused): the receipt as it was, so no claim holds an aside that is
            # not there (second scoped re-review of T262).
            self._unplan(log, key, prior)
            raise
        log.new_asides[key] = str(aside)  # the primary aside, or one more kept copy
        log.done.append(said)
        return planned

    def _unplan(self, log: _Log, key: str, prior: ClientCopy | None) -> None:
        """The receipt for `key` back as it was before a move that did not happen; rewritten."""
        if prior is None:
            log.current_copies.pop(key, None)
        else:
            log.current_copies[key] = prior
        if log.persist is None:
            return
        try:
            log.persist(self._claim_copies(log))
        except OSError as exc:
            # The write that failed was atomic, so the claim on disk is still the
            # one before the plan; only a rename refused AFTER a written plan can
            # leave that plan behind, and the next write replaces it.
            logger.warning(f"the client-file record could not be rewritten: {exc}")

    def _claim_copies(self, log: _Log) -> list[ClientCopy]:
        """The receipts the claim holds mid-install: the earlier ones this run has not replaced."""
        now = {self._here(path) for path in log.current_copies}
        kept = [copy for copy in log.previous_copies if self._here(copy.path) not in now]
        return [*kept, *log.current_copies.values()]

    def _put_asides_back(self, log: _Log) -> list[str]:
        """After a failed install: each player's file THIS run set aside, back under its name.

        The module's copy at that name is deleted first when it is still byte for byte
        what was copied (or never landed). What could not be put back stays recorded in
        the claim, so Remove names or restores it; the sentences say which.
        """
        left: list[str] = []
        for path, moved in sorted(log.new_asides.items()):
            copy = log.current_copies.get(path)
            if copy is None:
                continue
            if copy.folder:
                # The player's add-on folder: this run's files there go, then it comes back.
                undo = _Log()
                ours = [
                    c for c in log.current_copies.values() if c.addon == copy.addon and not c.folder
                ]
                self._take_back_one_addon(copy.addon, ours, {}, undo)
                self._put_players_folders_back([copy], undo, item_id="", keep=())
                if os.path.lexists(moved):
                    left.extend(undo.client_left_behind)
                    continue
                for c in ours:
                    log.current_copies.pop(c.path, None)
                del log.current_copies[path]
                continue
            undo = _Log()
            take_back_file(Path(path), copy.sha256, undo, Path(moved))
            if os.path.lexists(moved):
                left.extend(undo.client_left_behind)
                continue
            # Back as before this run: the claim's earlier receipt for the name, if any,
            # holds again (`_claim_copies()`), with its own aside and no kept copy.
            del log.current_copies[path]
        log.new_asides.clear()
        if log.persist is not None:
            try:
                log.persist(self._claim_copies(log))
            except OSError as exc:
                logger.warning(
                    f"the client-file record could not be rewritten after a failure: {exc}"
                )
        return left

    def _unclient(self, manifest: Manifest, clone: Path, log: _Log) -> None:
        """Take back the client patches this app can PROVE it put there; name the rest (T67).

        The owner's rule, 2026-09-16: a module's client MPQ is deleted from the
        client's `Data/` only if it is still byte-for-byte the file this app
        copied, and an addon folder is never deleted at all.

        Why an MPQ is deleted and an addon folder is not, when both were copied
        by the same step: the 3.3.5a client loads EVERY `Patch-*.MPQ` in `Data/`
        at start and offers what they contain. A left-behind ARAC patch goes on
        offering race/class pairs the server no longer has DBCs for, which is a
        character creation screen that lies and a login that fails. An addon does
        nothing of the kind, the game has a checkbox for turning it off, and the
        player may have keybinds and saved variables attached to it.

        Why a checksum and not "the app installed this item, so this file is
        its": the path is `<the user's game>/Data/<a name a catalog entry
        chose>`. The user may have put their own patch there, or edited ours.
        `Ownership`'s lesson holds — evidence, and a refusal when there is none.

        Must run BEFORE the clone is deleted: the receipts live in the clone's
        claim file, which the `rmtree` at the end of `remove()` takes with it.
        """
        copies = read_client_copies(clone, item_id=manifest.id) if clone.is_dir() else ()
        for step in manifest.client:
            if self.client_dir is None:
                log.client_left_behind.append(
                    f"{step.src} (in whatever game client you installed it into — no game "
                    f"client folder is set here now, so Yu'lon could not reach it)"
                )
                continue
            if step.dest == "addons":
                name = step.name or Path(step.src).name
                if manifest.origin is not None:
                    # T613 PR-2 (owner, 2026-10-09 Q1): an OUTSIDE add-on's own files
                    # are taken back by receipt; a shipped one keeps the rule below.
                    mine = [c for c in copies if c.step == step.src and c.addon and not c.folder]
                    if mine:
                        self._take_back_addon_files(mine, log, manifest.id)
                    else:
                        log.client_left_behind.append(
                            f"the {name} add-on folder in {self._addons_dir()} (Yu'lon has no "
                            "record of the files it copied there, so it left them alone; "
                            "disable it in the game's AddOns menu)"
                        )
                    continue
                log.client_left_behind.append(
                    f"the {name} addon folder in your game client's Interface/AddOns "
                    f"(Yu'lon does not delete addons — disable it in the game's AddOns menu)"
                )
                continue
            if step.dest == "interface":
                log.client_left_behind.append(
                    f"{step.src} (copied into your game client's Interface folder, where "
                    f"Yu'lon cannot tell its own files from the game's)"
                )
                continue
            mine = [c for c in copies if c.step == step.src and not c.addon]
            if not mine:
                log.client_left_behind.append(
                    f"{step.src} (in your game client's Data folder — Yu'lon has no record of "
                    f"copying it, so it left it alone)"
                )
                continue
            for copy in mine:
                self._take_back(copy, log)
        if manifest.origin is not None:
            # Re-review: after every step's files, by add-on name, whatever the steps are now.
            self._put_players_folders_back(copies, log, item_id=manifest.id)
        if self.client_dir is not None:
            dests = {self._here(copy.path) for copy in copies if not copy.folder}
            if clone.is_dir():
                dests.update(dest for _step, dest in self._data_destinations(manifest, clone))
            self._orphans_back(dests, log)

    def _orphans_back(self, dests: Iterable[Path], log: _Log) -> None:
        """Asides of `dests` no receipt records (belt): put back where the name is free, else named.

        An aside only a crash or an unreadable record could leave, found by its name
        beside each file this module writes or wrote.
        """
        claimed = self._claimed_asides(_Log())
        for dest in sorted(dests):
            primary = dest.name.casefold() + ASIDE_SUFFIX
            for orphan in _aside_names(dest):
                if orphan in claimed:
                    continue
                # Only the un-numbered aside is ever the player's file moved by an
                # install; a numbered one is a kept copy, named and never put back (D2).
                if orphan.name.casefold() == primary and not os.path.lexists(dest):
                    _put_back(orphan, dest, log)
                else:
                    _aside_kept(orphan, dest, f"{dest.name} is there again", log)

    def take_back_everything(self) -> tuple[list[str], list[str]]:
        """Every module's client files taken back, and the player's files put back (Uninstall).

        Each receipt of every clone of this server, by `_take_back()`'s rule, then
        the belt for asides no receipt records. Answers what was done, and what was
        left and why: an aside that could not be put back is named, never deleted.
        """
        log = _Log()
        dests: set[Path] = set()
        addons: list[ClientCopy] = []
        for _item, copy in self._receipts_by_item():
            if not copy.folder:
                dests.add(self._here(copy.path))
            if copy.addon:
                addons.append(copy)  # counted per add-on, not said per file
                continue
            self._take_back(copy, log)
        if addons:
            # Every item goes, so only another server's receipt keeps a file.
            self._take_back_addon_files(addons, log, None)
        # The server folder and its note go right after: name the paths, promise no note.
        self._put_players_folders_back(addons, log, item_id=None, noting=False)
        if self.client_dir is not None or dests:
            self._orphans_back(dests, log)
        return log.done, [*log.skipped, *log.client_left_behind]

    def _take_back(self, copy: ClientCopy, log: _Log) -> None:
        """One recorded `Data/` file (an add-on's go through `_take_back_addon_files()`)."""
        self._take_back_copy(copy, log)

    def _take_back_copy(
        self,
        copy: ClientCopy,
        log: _Log,
        *,
        label: str | None = None,
        where: str = "your game client's Data folder",
        quiet: bool = False,
    ) -> TakenBack:
        """One recorded file: delete it if it is still ours byte-for-byte, else say why not.

        Looked for in the client this applier writes to: a receipt from before
        a ready-to-play client existed is moved onto it (`rebased()`), so the
        player's own client is never where a Remove deletes. Such a file stays
        in the player's own client, so the ready-to-play client records it
        (`play_client.record_taken_back()`) and Play and Refresh do not name
        the original's copy as left out of it (T181a).
        """
        path = Path(copy.path)
        aside = Path(copy.aside) if copy.aside else None
        if self.client_dir is not None:
            path = rebased(path, self.client_dir, self.client_origins)
            if aside is not None:
                aside = rebased(aside, self.client_dir, self.client_origins)
            if path != Path(copy.path) and path.is_relative_to(self.client_dir):
                _record_taken_back(
                    self.client_dir,
                    path.relative_to(self.client_dir),
                    game=self.client_game,
                    server_dir=self.server_dir,
                )
        return take_back_file(
            path,
            copy.sha256,
            log,
            aside,
            kept=[self._here(k) for k in copy.kept],
            aside_unknown=copy.aside_unknown,
            label=label,
            where=where,
            quiet=quiet,
        )

    def _addons_dir(self) -> Path:
        """This client's `Interface/AddOns`, in the case it has on disk."""
        assert self.client_dir is not None
        return self.client_dir.joinpath(
            *client_names.on_disk(self.client_dir, "Interface/AddOns").parts
        )

    def _other_receipts(self, item_id: str | None) -> dict[str, str] | None:
        """Every file another item's receipt names (normalised) → who; None: not all readable.

        Another item of THIS server (any but `item_id`; None, for an Uninstall where
        all go, counts none of them), shipped add-ons included (T613 review round 1),
        and every item of another server (`other_server_dirs`). The answer is the
        sentence's subject: "<item> on this server" or "the server in <folder>".
        """
        found: dict[str, str] = {}
        if item_id is not None:
            for item, copy in self._receipts_by_item():
                if item != item_id and not copy.folder:
                    found.setdefault(_path_key(self._here(copy.path)), f"{item} on this server")
        if self.other_server_dirs is None:
            return found
        try:
            others = tuple(self.other_server_dirs())
            for server in others:
                if server == self.server_dir:
                    continue
                for copy in client_receipts(server):
                    if not copy.folder:
                        found.setdefault(_path_key(Path(copy.path)), f"the server in {server}")
        except Exception as exc:  # noqa: BLE001 - kept whole and said, never guessed
            logger.warning(f"could not read the other servers' client-file records: {exc}")
            return None
        return found

    def _take_back_addon_files(
        self, copies: Sequence[ClientCopy], log: _Log, item_id: str | None
    ) -> None:
        """An OUTSIDE add-on's files taken back by receipt, then its emptied folders (T613 PR-2).

        The owner's rule (2026-10-09, Q1): each file whose bytes are still the ones
        Yu'lon copied is deleted (`take_back_file()`), an edited one is kept and
        named, and a folder left empty goes, up to and including the add-on's own.
        A receipt is acted on only inside `Interface/AddOns/<its add-on>/` and never
        through a link there, so `WTF/` (beside `Interface/`) and another add-on's
        folder are never reached, whatever a claim says. A file another server's
        receipt names (a set game client two servers share), or another item's of
        this one (`item_id`'s are its own), is left for that one. Counted per
        add-on: an add-on is hundreds of files.

        A receipt's path must be absolute and plain (no `..`) and really (links
        followed) inside the add-on's folder; an aside or kept copy must be beside
        its file; the player's folder set aside must be beside the add-on's
        (T613 review round 1). Anything else is named and left.
        """
        groups: dict[str, list[ClientCopy]] = {}
        for copy in copies:
            if not copy.shipped:  # a shipped add-on's files stay, by Remove, Update, Uninstall
                groups.setdefault(copy.addon, []).append(copy)
        others = self._other_receipts(item_id)
        for addon, mine in groups.items():
            self._take_back_one_addon(addon, mine, others, log)

    def _take_back_one_addon(
        self,
        addon: str,
        copies: Sequence[ClientCopy],
        others: Mapping[str, str] | None,
        log: _Log,
    ) -> None:
        if self.client_dir is None:
            log.client_left_behind.append(
                f"the {addon} add-on folder (in whatever game client you installed it into — "
                "no game client folder is set here now, so Yu'lon could not reach it)"
            )
            return
        addons = self._addons_dir()
        try:
            names = os.listdir(addons)
        except OSError:
            names = []
        folder = addons / (client_names.match(names, addon) or addon)
        if links.is_link(folder):
            log.client_left_behind.append(
                f"the {addon} add-on folder in {addons} (it is a link to another place now, so "
                "Yu'lon took nothing back through it)"
            )
            return
        if others is None:
            log.client_left_behind.append(
                f"the {addon} add-on folder in {addons} (Yu'lon could not read whether another "
                "server also installed it into this game client, so it left it alone)"
            )
            return
        quiet = _Log()
        taken: list[Path] = []
        gone = 0
        shared: dict[str, int] = {}
        named: set[str] = set()
        for copy in copies:
            if copy.folder:
                continue  # `_put_players_folders_back()`, by add-on name
            path = self._here(copy.path)
            if (
                not _plain_absolute(copy.path)
                or not _strictly_inside(path, folder)
                or not _really_inside(path, folder)
            ):
                log.client_left_behind.append(
                    f"{copy.path} (Yu'lon's record names it outside the {addon} add-on folder, "
                    "so it left it alone)"
                )
                continue
            who = others.get(_path_key(path))
            if who is not None:
                shared[who] = shared.get(who, 0) + 1
                named.add(_path_key(path))
                continue
            copy = self._confined(copy, path, quiet)
            rel = Path(os.path.normpath(path)).relative_to(os.path.normpath(folder)).as_posix()
            did = self._take_back_copy(
                copy, quiet, label=rel, where=f"the {addon} add-on folder", quiet=True
            )
            if did == "taken":
                taken.append(path)
            elif did == "gone":
                gone += 1
            else:
                named.add(_path_key(path))
            for other in (copy.aside, *copy.kept):
                if other:
                    named.add(_path_key(self._here(other)))
        _remove_emptied_folders(folder, taken)
        if taken:
            files = "file" if len(taken) == 1 else "files"
            log.done.append(f"took back {len(taken)} {files} of the {addon} add-on from {folder}")
        if gone:
            files = "file was" if gone == 1 else "files were"
            log.skipped.append(f"{gone} {files} of the {addon} add-on already gone from {folder}")
        log.done.extend(quiet.done)
        log.skipped.extend(quiet.skipped)
        log.client_left_behind.extend(quiet.client_left_behind)
        for who, count in sorted(shared.items()):
            files = "file" if count == 1 else "files"
            until = (
                "it removes them too" if who.startswith("the server in ") else "it is removed too"
            )
            log.client_left_behind.append(
                f"{count} {files} of the {addon} add-on, which {who} also installed into this "
                f"game client: they stay until {until}"
            )
        if os.path.isdir(folder) and _holds_more_than(folder, named):
            log.client_left_behind.append(
                f"the {addon} add-on folder in {addons} stays: it still holds files Yu'lon did "
                "not put there"
            )

    def _confined(self, copy: ClientCopy, path: Path, log: _Log) -> ClientCopy:
        """`copy` with only the aside and kept copies that are beside its file (r1); named."""
        aside = copy.aside
        if aside and not _beside(self._here_str(aside), path, ASIDE_SUFFIX):
            log.client_left_behind.append(
                f"{aside} (Yu'lon's record names it as where your own {path.name} was set aside, "
                "and it is not beside it, so Yu'lon left it alone)"
            )
            aside = ""
        kept = tuple(k for k in copy.kept if _beside(self._here_str(k), path, ASIDE_SUFFIX))
        return replace(copy, aside=aside, kept=kept)

    def _here_str(self, raw: str) -> str:
        return str(self._here(raw)) if _plain_absolute(raw) else raw

    def _put_players_folders_back(
        self,
        copies: Iterable[ClientCopy],
        log: _Log,
        *,
        item_id: str | None,
        keep: Iterable[str] = (),
        noting: bool = True,
    ) -> None:
        """Every player's add-on folder set aside for this item: put back, or named and noted.

        Re-review: matched by ADD-ON NAME, never by the step that wrote it, so an Update
        that moved the add-on in its source (`pfUI` to `sub/pfUI`), renamed or dropped it
        still finds the aside. The asides are the claim's folder receipts in `copies` and
        the server's note (`ADDON_ASIDES_FILE`) of `item_id`'s (every item's when None),
        which outlives the clone. An add-on name in `keep` is still being written by this
        item and is left aside. One put back, or one gone, leaves the note; one that
        cannot be (no client folder, its name taken) is named with its full path and its
        note stays, so a later Remove can do it. `noting=False` (Uninstall, which deletes
        the server folder and the note with it) names the path and promises no note.
        """
        # The server's note and the player's folders: under the server's cross-process hold
        # (T568) as well as this process's lock. Shared with an Install's or Remove's own hold.
        with self._held(PUT_FOLDERS_BACK_PRESS), _ADDON_ASIDES_LOCK:
            self._put_players_folders_back_locked(
                copies, log, item_id=item_id, keep=keep, noting=noting
            )

    def _forget_addon_aside(self, aside: str) -> None:
        """Drop one aside's note, under the server hold and the lock; logged when it cannot be."""
        with self._held(PUT_FOLDERS_BACK_PRESS), _ADDON_ASIDES_LOCK:
            noted = read_addon_asides(self.server_dir)
            left = [e for e in noted if _path_key(Path(e["aside"])) != _path_key(Path(aside))]
            try:
                _write_addon_asides(self.server_dir, left)
            except OSError as exc:
                logger.warning(f"could not take back the note of {aside}: {exc}")

    def _put_players_folders_back_locked(
        self,
        copies: Iterable[ClientCopy],
        log: _Log,
        *,
        item_id: str | None,
        keep: Iterable[str],
        noting: bool,
    ) -> None:
        noted, untrusted = _read_addon_asides_checked(self.server_dir)
        log.client_left_behind.extend(untrusted)
        wanted: dict[str, tuple[str, str, str]] = {}
        for copy in copies:
            if copy.folder:
                wanted.setdefault(_path_key(Path(copy.aside)), (copy.addon, copy.aside, ""))
        for entry in noted:
            if item_id is None or entry["item"] == item_id:
                wanted.setdefault(
                    _path_key(Path(entry["aside"])), (entry["addon"], entry["aside"], entry["item"])
                )
        keep_keys = {name.casefold() for name in keep}
        done: set[str] = set()
        for key, (addon, aside, _item) in wanted.items():
            if addon.casefold() in keep_keys:
                continue
            if self._put_the_players_folder_back(addon, aside, log, noting=noting):
                done.add(key)
        left = [e for e in noted if _path_key(Path(e["aside"])) not in done]
        known = {_path_key(Path(e["aside"])) for e in noted}
        for key, (addon, aside, item) in wanted.items():
            if key not in done and key not in known and addon.casefold() not in keep_keys:
                left.append(
                    {"item": item or (item_id or ""), "addon": addon, "target": "", "aside": aside}
                )
        if left != noted:
            try:
                _write_addon_asides(self.server_dir, left)
            except OSError as exc:
                logger.warning(f"could not rewrite {ADDON_ASIDES_FILE}: {exc}")

    def _put_the_players_folder_back(
        self, addon: str, aside_raw: str, log: _Log, *, noting: bool = True
    ) -> bool:
        """One aside back under its name, or named; True when nothing is left to note."""
        aside = self._here_str(aside_raw)
        moved = Path(aside)
        note = (
            f"; Yu'lon keeps a note of it in {self.server_dir / ADDON_ASIDES_FILE}"
            if noting
            else ""
        )
        if self.client_dir is None:
            log.client_left_behind.append(
                f"your own {addon} add-on, which Yu'lon set aside as {aside_raw} when it "
                "installed this (no game client folder is set here now, so Yu'lon could not "
                f"reach it){note}; rename it back to {addon} when you want it again"
            )
            return False
        addons = self._addons_dir()
        try:
            names = os.listdir(addons)
        except OSError:
            names = []
        folder = addons / (client_names.match(names, addon) or addon)
        if (
            not _plain_absolute(aside)
            or _path_key(moved.parent) != _path_key(addons)
            or not moved.name.casefold().startswith((folder.name + FOLDER_ASIDE_SUFFIX).casefold())
        ):
            log.client_left_behind.append(
                f"{aside_raw} (Yu'lon's record names it as where your own {folder.name} add-on "
                "was set aside, and it is not beside it, so Yu'lon left it alone)"
            )
            return True
        if links.is_link(moved) or not moved.is_dir():
            log.client_left_behind.append(
                f"your own {folder.name} add-on, which Yu'lon set aside as {moved} when it "
                "installed this, is no longer there, so it could not be put back"
            )
            return True
        if os.path.lexists(folder):
            log.client_left_behind.append(
                f"your own {folder.name} add-on, which Yu'lon set aside as {moved} when it "
                f"installed this ({folder.name} is there again){note}; rename it back to "
                f"{folder.name} when you want it again"
            )
            return False
        real_addons = _path_key(Path(os.path.realpath(addons)))
        if (
            _path_key(Path(os.path.realpath(folder.parent))) != real_addons
            or _path_key(Path(os.path.realpath(moved.parent))) != real_addons
        ):
            # The last guard (round 4): the note's name rule keeps both ends in AddOns, and
            # this is what holds when a name slips past it (a rule this platform's paths
            # read otherwise); `test_the_real_parent_check_is_the_last_guard...` pins it.
            log.client_left_behind.append(
                f"{moved} (it or its add-on's name is not in {addons} itself, so Yu'lon did "
                "not move it)"
            )
            return True
        try:
            os.rename(moved, folder)
        except OSError as exc:
            log.client_left_behind.append(
                f"your own {folder.name} add-on, which Yu'lon set aside as {moved} when it "
                f"installed this (it could not be put back: {exc}){note}; rename it back to "
                f"{folder.name} when you want it again"
            )
            return False
        log.done.append(f"put your own {folder.name} add-on back in {addons}")
        return True

    def _dbc(self, manifest: Manifest, clone: Path, log: _Log) -> None:
        for step in manifest.server_dbc:
            if self.dbc is None:
                log.skipped.append(f"server_dbc {step.src}: no DBC copier configured")
                continue
            _look_again(clone, step.src, whole_tree=True)
            self.dbc.copy_dbc_dir(clone / step.src)
            log.done.append(f"server_dbc {step.src} → data/dbc/")

    # -- helpers -----------------------------------------------------------

    def _values(self, manifest: Manifest, values: Mapping[str, str] | None) -> dict[str, str]:
        """Defaults, then what this install remembers, then what the caller handed in.

        The middle layer is T104's. It is what makes a Remove of a mob
        multiplier divide by the factor install multiplied by, and what any
        caller that asks nothing (`values=None`) now gets instead of the
        manifest's default. An install with no record -- every one made before
        T104 -- gets exactly the defaults it always did.
        """
        merged = {p.key: p.default for p in manifest.prompts if p.default is not None}
        merged.update(self.remembered_answers(manifest))
        merged.update(values or {})
        return merged

    def remembered_answers(self, manifest: Manifest) -> dict[str, str]:
        """The answers last given for `manifest` on this install that are still usable.

        Only declared questions, and only answers `check_answer()` accepts: a
        saved `choice` the manifest no longer offers is dropped rather than
        pre-filled, and the default takes its place. Never raises; a record it
        cannot read is no record (`module_answers._read_all()`).
        """
        saved = module_answers.read_answers(self.server_dir, manifest)
        usable: dict[str, str] = {}
        for prompt in manifest.prompts:
            if prompt.key in saved:
                value = stored_answer(prompt, saved[prompt.key])
                if check_answer(prompt, value) == "":
                    usable[prompt.key] = value
        return usable

    def applied_record(self, manifest: Manifest) -> tuple[dict[str, str] | None, str]:
        """What this install's database holds for a relative manifest, and why not (T115).

        `(values, "")` for a usable record: every answer the remove statements
        render, each one `check_answer()` accepts and, for a number, not zero --
        nothing divides by zero, and MySQL would write NULL. `(None, "")` for no
        record at all. `(None, why)` for a record that is there and cannot be
        used, which is a known re-run with unknown values -- including one still
        marked in flight (`module_answers.is_pending()`), where a press stopped
        between marking its statement and recording the result.
        """
        if module_answers.is_pending(self.server_dir, manifest):
            return None, (
                "an earlier press stopped while its SQL was being sent, so Yu'lon cannot tell "
                "whether the database holds the values from before it or after it"
            )
        raw = module_answers.read_applied(self.server_dir, manifest)
        if raw is None:
            return None, ""
        out: dict[str, str] = {}
        for prompt in required_prompts(manifest, "remove"):
            value = raw.get(prompt.key)
            if value is None:
                return None, f"it has no value for {prompt.question!r}"
            value = stored_answer(prompt, value)
            problem = check_answer(prompt, value)
            if not problem and prompt.kind in ("int", "float") and float(value) == 0:
                problem = "it is zero, and nothing divides by zero"
            if problem:
                return None, f"{prompt.question!r} was recorded as {value!r}: {problem}"
            out[prompt.key] = value
        return out, ""

    def forget_applied(self, manifest: Manifest) -> str:
        """Forget that `manifest` is applied, sending no SQL; `""` if done, else why not (T121).

        For a record that no longer describes the database -- a restored backup,
        a database made again by hand. The tab asks first and says the database
        is not changed; `module_answers.forget_applied()` does the write.
        """
        return module_answers.forget_applied(self.server_dir, manifest)

    def reapply_refusal(self, manifest: Manifest) -> str | None:
        """Why running this relative manifest's install again is refused, or `None` (T115).

        The ruling: a KNOWN re-run whose applied values cannot be read is refused,
        never guessed. Known means a record that is there but unusable, or a
        clone whose install finished with no record at all (a sourced relative
        manifest; none is shipped). Remove asks for the values in its own dialog,
        so the remedy is Remove, then Install. An install made by an older
        Yu'lon leaves neither, and the database cannot say what it was
        multiplied by, so that one is not detectable here.
        """
        if not reapplies_on_top(manifest):
            return None
        # T121 fix wave (Codex high): an answers file that cannot be read says
        # nothing about this mod or its alternatives, so nothing may run over
        # it. Asked by the tab before any dialog, and by `install()` (through
        # `_undo_values()`) before the conflict guard, the database start or
        # any SQL -- not at the pending-mark write after all three.
        unreadable = module_answers.recorded_keys(self.server_dir).unreadable
        if unreadable:
            # Named the way the re-run refusal below names it, not `id:`-prefixed:
            # the tab puts `install <id>:` in front of whatever this says.
            return (
                f"{manifest.name} ({manifest.id}) was not run. {unreadable_record(unreadable)} "
                "Nothing was changed."
            )
        applied, why = self.applied_record(manifest)
        if applied is not None:
            problem = reapply_steps_problem(manifest)
            if not problem:
                return None
            why = f"{problem}, so Yu'lon cannot undo the last values and apply these in one go"
        elif not why:
            finished = clone_install_completed(self.clone_dir(manifest), item_id=manifest.id)
            if finished is not True:
                return None
            why = "there is no record of the values it was applied with"
        return (
            f"{manifest.name} ({manifest.id}) is already applied to this server's database, "
            f"and running it again would multiply the values it already multiplied: {why}. "
            f"Remove it first, then Install. Nothing was changed."
        )

    def _undo_values(self, manifest: Manifest) -> dict[str, str] | None:
        """The applied record a re-install undoes first, `None` for a first install; or refuse."""
        refusal = self.reapply_refusal(manifest)
        if refusal is not None:
            raise ApplyRefusal(refusal)
        if not reapplies_on_top(manifest):
            return None
        return self.applied_record(manifest)[0]

    def _relative_text(
        self,
        manifest: Manifest,
        when: When,
        vals: Mapping[str, str],
        undo: Mapping[str, str] | None,
    ) -> tuple[Db, str]:
        """One transaction: on a re-install, remove's statements with `undo` first, then `when`'s.

        Sent over `run_statement()` as T100's `_run_transaction()` sends its
        files: `mysql` stops at the first error and the session it ends rolls
        the transaction back, so the divide never lands without the multiply.
        `creature_template` is InnoDB on AzerothCore (read on the m910q world
        database, T115 gate), which is what makes that rollback real.
        """
        passes: list[tuple[When, Mapping[str, str]]] = []
        if when == "install" and undo is not None:
            passes.append(("remove", {**vals, **undo}))
        passes.append((when, vals))
        parts: list[str] = []
        db: Db | None = None
        for step_when, values in passes:
            for step in manifest.sql:
                if step.when != step_when:
                    continue
                assert step.statement is not None, "`reapply_steps_problem()` refused this"
                db = step.db
                text = _render(step.statement, values, "sql statement").strip()
                parts.append(text if text.endswith(";") else text + ";")
        assert db is not None, "a relative manifest has install and remove SQL"
        return db, "START TRANSACTION;\n" + "\n".join(parts) + "\nCOMMIT;\n"

    def _run_relative(
        self,
        manifest: Manifest,
        vals: Mapping[str, str],
        when: When,
        undo: Mapping[str, str] | None,
        log: _Log,
    ) -> None:
        """Mark the record pending, send the one text, then record what the database holds.

        **The order is the fix-wave's (cold review, Important).** The first
        version wrote the new record before `_sql()`'s guards and database start,
        which can wait up to 180 s: killed there, the record said x-new over a
        database still at x-old, and Remove divided by the wrong number. Now:

        1. Nothing is written until the statement is the very next thing.
        2. `record_pending()` marks it in flight, fail-closed: if that cannot be
           written, nothing is sent. A kill from here on leaves a mark that
           `applied_record()` reads as unusable -- a re-run is refused and Remove
           asks -- instead of an answer that may be wrong.
        3. The statement. A failure is NOT proof of a rollback (Codex, T115):
           ERROR 2013 or a broken `docker exec` can come after the server ran
           COMMIT. So the mark stays and the failure says Yu'lon cannot tell
           whether the change landed. Only `SqlNotSent` -- no process ever ran --
           drops the mark, leaving the untouched applied record true.
        4. After the commit, `record_applied()` writes the new values (or clears
           them for a Remove) and drops the mark in one write.

        With no SQL runner nothing is sent, so the record is left alone (Minor 3).
        """
        if self.sql is None:
            log.skipped.append(f"sql → {manifest.id}: no SQL runner configured")
            return
        # T568 (Codex review): the relative text is a sent statement too, and a record is
        # marked pending before it; a hold another Yu'lon's Stop anyway ended sends neither.
        self._refuse_if_the_hold_was_lost()
        db, text = self._relative_text(manifest, when, vals, undo)
        after = (
            {p.key: vals[p.key] for p in required_prompts(manifest, "remove")}
            if when == "install"
            else None
        )
        was_pending = module_answers.is_pending(self.server_dir, manifest)
        problem = module_answers.record_pending(self.server_dir, manifest, after)
        if problem:
            raise ApplyRefusal(
                f"{manifest.id}: nothing was run. Yu'lon could not note in its record that "
                f"this SQL was about to run ({problem}), and without that note an "
                f"interrupted run could leave the record saying the wrong values."
            )
        try:
            self.sql.run_statement(db, text)
        except SqlNotSent:
            # Proven: no process ran, so the database is as the applied record
            # says -- unless an EARLIER press was interrupted, whose mark stays.
            if not was_pending:
                dropped = module_answers.clear_pending(self.server_dir, manifest)
                if dropped:
                    logger.warning(
                        f"{manifest.id}: nothing reached the database, but the in-flight mark "
                        f"could not be dropped ({dropped}); the next Install will be refused "
                        f"and Remove will ask for the values"
                    )
            raise
        except Exception as exc:
            # NOT proof of a rollback (Codex, T115): ERROR 2013 or a broken
            # `docker exec` can come after the server ran COMMIT. The mark stays,
            # so the record reads as unknown: a re-run is refused and Remove asks.
            raise ApplyError(
                f"{manifest.id}: the SQL failed ({exc}), and Yu'lon cannot tell whether the "
                f"change reached the database before it did. Its record of the values is now "
                f"marked as unknown: Install is refused until you Remove {manifest.id}, and "
                f"Remove will ask which values are in the database."
            ) from exc
        if when == "install" and undo is not None:
            log.done.append(
                f"sql inline → {db}: undid the values applied last time and applied these, "
                f"in one transaction"
            )
        else:
            log.done.append(f"sql inline → {db}")
        problem = module_answers.record_applied(self.server_dir, manifest, after)
        if problem:
            log.skipped.append(
                f"{module_answers.ANSWERS_FILE}: the SQL ran, but the record of what it "
                f"applied could not be updated ({problem}); it stays marked as interrupted, "
                f"so the next Install of {manifest.id} is refused and Remove asks for the values"
            )

    def _remember(self, manifest: Manifest, values: Mapping[str, str] | None, log: _Log) -> None:
        """Keep the answers this press was handed, once every step they fed has run (T104).

        Only what the caller HANDED IN, never the defaults filled in around it:
        `values=None` is a caller that asked nothing, and it must not overwrite
        what the player said last time. Only declared questions.
        """
        declared = {prompt.key for prompt in manifest.prompts}
        answers = {k: str(v) for k, v in (values or {}).items() if k in declared}
        if not answers:
            return
        problem = module_answers.record_answers(self.server_dir, manifest, answers)
        if problem:
            log.skipped.append(
                f"{module_answers.ANSWERS_FILE}: your answers could not be saved ({problem}), "
                f"so the next Update of {manifest.id} will offer the defaults instead"
            )

    def _world_read_stopped_for_a_conf_write(self, log: _Log) -> bool:
        """Whether a conf write that asks for a restart found the world already stopped (T397).

        A conf-only install sends no SQL, so the SQL guard never read the world and the
        report said "Stop and then Start" to a player who had stopped it first. One read,
        only when a conf write is what asks for the restart; only an explicit "not running"
        counts, a running world or a seam that cannot answer leave the old line.
        """
        if log.world_stopped or not log.conf_restart or self._world_running is None:
            return log.world_stopped
        try:
            return self._world_running() is False
        except Exception as exc:  # noqa: BLE001 - could not ask is not "stopped"
            logger.warning(f"could not tell whether the world is running: {exc}")
            return False

    def _report(self, action: When, manifest: Manifest, log: _Log) -> ApplyReport:
        report = ApplyReport(
            action=action,
            item_id=manifest.id,
            family=manifest.type,
            done=tuple(log.done),
            skipped=tuple(log.skipped),
            rebuild_required=manifest.build.rebuild and action != "configure",
            # Declared first, then derived. Three of the four derived clauses
            # read the manifest itself — NPCs, direct SQL and server DBCs, all
            # of which reach the database or the data volume. The fourth reads
            # what THIS RUN actually did: `log.conf_restart`, set by `_conf()`
            # the moment it writes a byte to a file the running world reads
            # only at startup (T27; measured live, `.notes/gates/8.6-spec-
            # takes-effect-yulon-ubuntu2-2026-09-10/03-activate.log:38` —
            # activating `mod-playerbots`' conf reported `restart_recommended
            # = False` while the world went on running the OLD config until
            # the next restart). A conf step that found nothing to write —
            # the file already there, no keyed value in the catalog — leaves
            # `conf_restart` False, same as a manifest with no `conf` at all.
            # `build.restart` is the one clause that is a DECLARATION rather
            # than an observation; every clause here can only ADD a yes, never
            # take one away.
            restart_recommended=bool(
                manifest.build.restart
                or manifest.npcs
                or any(s.applied_by == "direct" for s in manifest.sql)
                or manifest.server_dbc
                or log.conf_restart
            ),
            pending_sql=tuple(log.pending_sql),
            left_behind=(
                # The backup's name last, after the database changes it was taken
                # before (T596 live check: first, it read as the thing left behind).
                (
                    *_left_behind(
                        manifest,
                        (*log.client_left_behind, *log.kept_folders),
                        tuple(log.uninstall_sql),
                    ),
                    *log.kept_database,
                )
                if action == "remove"
                else ()
            ),
            world_stopped=self._world_read_stopped_for_a_conf_write(log),
            rebuild_first=tuple(log.rebuild_first),
        )
        logger.info(
            f"{action} {manifest.id}: {len(report.done)} step(s), "
            f"{len(report.skipped)} skipped, {len(report.pending_sql)} left unapplied, "
            f"rebuild={report.rebuild_required}"
        )
        return report


# --------------------------------------------------------------- functions


def _left_behind(
    manifest: Manifest, client: tuple[str, ...] = (), uninstall: tuple[str, ...] = ()
) -> tuple[str, ...]:
    """The steps `remove()` did not take back (see `ApplyReport.left_behind`).

    The server DBC and SQL halves are read off the MANIFEST, because the rows and
    the files in question were put there by an INSTALL, possibly long ago, and a
    remove run has no record of that install — only of what the manifest says it
    does.

    The client half is the opposite and is passed IN, because since T67 there is
    such a record: `_unclient()` has just been through every `client` step with
    the receipts the install wrote, deleted what it could show was its own, and
    written a sentence for each one it did not. Reading `manifest.client` here as
    well would name the file it had just deleted. `uninstall` is passed in for the
    same reason: `_uninstall_scripts()` read the clone this remove has since deleted.

    The SQL half names every install-time file, db-import ones included (T751): City
    Bots' 400 accounts and 400 characters are its db-import SQL, and until T751 one
    remove step anywhere in a manifest hid every install line, so Battle Pass's tables
    went unnamed behind its vendor NPC's remove step. What a manifest's own remove steps
    take back IN FULL is declared on them (`SqlStep.undoes`, T751 round 2) after reading
    both sides, and only those files are left out: the shape of a manifest cannot tell
    a full undo from a partial one (mod-level-one-mounts' "level twenty" file puts the
    mounts back at ten times their stock price). A path-less install statement on a
    database the manifest also gives a remove step is left out too: those are this
    catalog's own statements, written together with their undo (the mob modifiers,
    Bigger Stacks, Battle Pass's vendor NPC).
    """
    out = [
        f"the server DBC files from {step.src} (in the server's data volume)"
        for step in manifest.server_dbc
    ]
    out += client
    removed = {step.db for step in manifest.sql if step.when == "remove"}
    undone = {(step.db, name) for step in manifest.sql for name in step.undoes}
    for step in manifest.sql:
        if step.when != "install":
            continue
        if step.path is None:
            if step.db not in removed:
                out.append(f"what its SQL wrote into the {step.db} database")
            continue
        out += [
            f"what {name} wrote into the {step.db} database ({_WHAT_A_DB_HOLDS[step.db]})"
            for name in (step.path, *step.then)
            if (step.db, name) not in undone
        ]
    out += uninstall
    return tuple(out)


_WHAT_A_DB_HOLDS: dict[Db, str] = {
    "auth": "accounts or tables",
    "characters": "characters or tables",
    "world": "tables or rows",
    "playerbots": "tables or rows",
    "ale": "tables or rows",
}
"""What a module's SQL can have put in each database, in the words a Remove report uses (T751)."""

_UNINSTALL_WORDS = re.compile(r"uninstall|delete|remove", re.IGNORECASE)
"""What marks a module's own uninstall SQL: City Bots' `data/sql/uninstall/`, mod-1v1-arena's
`data/sql/delete/1v1_delete.sql`. Only asked of files the updater never applies, so an
update named `..._remove_duplicates.sql` is never taken for one."""

_UNINSTALL_DOES = (
    (re.compile(r"\bDROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?`?(\w+)`?", re.IGNORECASE), "drop"),
    (re.compile(r"\bTRUNCATE\s+(?:TABLE\s+)?`?(\w+)`?", re.IGNORECASE), "empty"),
    (re.compile(r"\bDELETE\s+FROM\s+`?(\w+)`?", re.IGNORECASE), "delete rows from"),
    (re.compile(r"\bUPDATE\s+`?(\w+)`?\s+SET\b", re.IGNORECASE), "change rows in"),
)
_SQL_COMMENT = re.compile(r"(?:--|#)[^\n]*|/\*.*?\*/", re.DOTALL)
_UNINSTALL_MAX_TABLES = 6
"""How many tables one verb names before the rest are counted: a report line, not a listing."""


def _uninstall_scripts(manifest: Manifest, clone: Path) -> tuple[str, ...]:
    """A sentence for each uninstall SQL file the module ships and nothing ran (T751).

    Named, never run: such a script deletes rows and drops tables, its author wrote it for
    a person to read first, and Remove has no backup to put any of it back. Read here, at
    the remove, because the clone it is in is deleted a few steps later; the sentence
    names the repository so the file can still be found.

    A file counts when it lies under `IMPORTER_SQL_ROOT` in a folder the updater never
    walks, `_UNINSTALL_WORDS` is in its path there, and no `sql` step of the manifest names
    it (a declared remove step has just been run).

    Never raises (T751 round 2): `remove()` calls it after the deploys are undone and
    before the clone is deleted, so an `OSError` anywhere in the reading (a listing, an
    `is_file()` that re-raises `PermissionError` on 3.13, a step's own glob) would end the
    Remove half done. It costs these sentences and nothing else.
    """
    try:
        return _uninstall_sentences(manifest, clone)
    except OSError as exc:
        logger.warning(f"could not look for {manifest.id}'s uninstall SQL: {exc}")
        return ()


def _uninstall_sentences(manifest: Manifest, clone: Path) -> tuple[str, ...]:
    """`_uninstall_scripts()`'s reading, which may raise `OSError`."""
    root = clone / IMPORTER_SQL_ROOT
    found = sorted(p for p in root.rglob("*.sql") if p.is_file())
    declared = _declared_sql(manifest, clone)
    repo = manifest.source.repo if manifest.source is not None else None
    out: list[str] = []
    for path in found:
        rel = path.relative_to(clone).as_posix()
        below = rel[len(IMPORTER_SQL_ROOT) :]
        if updater_walks(rel) or not _UNINSTALL_WORDS.search(below) or declared(rel):
            continue
        try:
            text = _SQL_COMMENT.sub(" ", path.read_text(encoding="utf-8", errors="replace"))
        except OSError as exc:
            # One unreadable file still gets its sentence, without what it would do.
            logger.warning(f"could not read {rel}: {exc}")
            text = ""
        does = [_uninstall_does(verb, pattern.findall(text)) for pattern, verb in _UNINSTALL_DOES]
        does = [d for d in does if d]
        folders = below.split("/")[:-1]
        target = next(
            (db for part in folders for db in (*IMPORTER_DB_NAMES, "playerbots") if db in part),
            None,
        )
        where = f"against the {target} database " if target else ""
        what = f"{where}it would {_and(does)}" if does else "read it before running it by hand"
        source = f" (in {repo})" if repo else ""
        out.append(
            f"the module's own uninstall SQL {rel}{source}, which Yu'lon did not run: {what}"
        )
    return tuple(out)


def _declared_sql(manifest: Manifest, clone: Path) -> Callable[[str], bool]:
    """Does any `sql` step of `manifest` name the clone-relative file? (`_uninstall_scripts()`)

    The files are resolved by `_sql_files()`, the resolver every other reader of a step's
    path uses; a path with a `{key}` in it (which that resolver will not render) is matched
    with each field as a wildcard instead.
    """
    named: set[str] = set()
    patterns: list[str] = []
    for step in manifest.sql:
        # T788: a remove step that does an uninstall file's work names it; that file is handled.
        named.update(step.stands_in_for)
        if step.path is None:
            continue
        files = _sql_files(clone, step.path)
        if files is None:
            patterns.append(re.sub(r"\{[^}]*\}", "*", step.path))
        else:
            named.update(files)
    return lambda rel: rel in named or any(fnmatch.fnmatchcase(rel, p) for p in patterns)


def _uninstall_does(verb: str, found: Sequence[str]) -> str:
    """`drop the tables a and b`, `delete rows from c`; empty when `found` is."""
    tables = list(dict.fromkeys(found))
    if not tables:
        return ""
    shown = tables[:_UNINSTALL_MAX_TABLES]
    if len(tables) > len(shown):
        shown.append(f"{len(tables) - len(shown)} more")
    if verb == "drop":
        verb = "drop the table" if len(tables) == 1 else "drop the tables"
    return f"{verb} {_and(shown)}"


def _and(items: Sequence[str]) -> str:
    """`a`, `a and b`, `a, b and c`."""
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _sql_files(clone: Path, path: str) -> tuple[str, ...] | None:
    """A step's declared `path` resolved against `clone`. `None` when it cannot be.

    Shared by `Applier._pending_sql()` (which reports what is waiting) and
    `module_sql_plan()` (which reports what each route owns), because the two
    describe the SAME files and a second resolver here would be a second answer
    to "which files does this step name".

    The path is globbed UNRENDERED on purpose. `_action_templates()` leaves
    db-import paths out of `required_prompts()`, so a `{key}` in one was never
    put to the user and `_render()` would raise on a step this run is not
    performing -- turning a report into a failure. A `{key}` gets `None` instead
    of a glob that would match nothing and call it zero; see `PendingSql`.

    `as_posix()`, not `_rel()`: these names are compared against the manifest's
    own `path` (forward slashes, always) and read by a person who may be on
    Windows, and `_rel()` would answer `data\\sql\\db-world\\a.sql` there and
    `data/sql/db-world/a.sql` on the Linux box the same install was measured on.
    One spelling, both.
    """
    if _fields(path):
        return None
    matches = sorted(clone.glob(path)) if _is_glob(path) else [clone / path]
    return tuple(p.relative_to(clone).as_posix() for p in matches if p.is_file())


MIGRATIONS_TABLE = "migrations"
"""The Tortoise core's per-database ledger, `AutoUpdater::MigrationTable` (T596)."""

MIGRATIONS_TABLE_DDL = (
    f"CREATE TABLE IF NOT EXISTS `{MIGRATIONS_TABLE}` ("
    "`Id` INT(10) UNSIGNED NOT NULL AUTO_INCREMENT, "
    "`Name` VARCHAR(255) NOT NULL DEFAULT '0' COLLATE 'utf8_general_ci', "
    "`Module` VARCHAR(255) NOT NULL DEFAULT '' COLLATE 'utf8_general_ci', "
    "`Hash` VARCHAR(128) NOT NULL DEFAULT '0' COLLATE 'utf8_general_ci', "
    "`AppliedAt` DATETIME NOT NULL, "
    "PRIMARY KEY(`Id`) USING BTREE"
    ") COLLATE = 'utf8_general_ci' ENGINE = InnoDB;\n"
)
"""The updater's own `CREATE TABLE IF NOT EXISTS`, column for column (`AutoUpdater.cpp:135-145`).

Sent before a ledgered file so a world that has never started -- whose updater
has not yet made the table -- still gets its row, in the table the updater will
then find and keep.
"""


@dataclass(frozen=True)
class _Migration:
    """One ledgered file, read and hashed before the database is asked anything (T596)."""

    name: str
    """The clone-relative path, as the report names it."""
    digest: str
    """SHA1 of the bytes, upper-case hex: the server updater's own `Hash`."""
    record: str
    """The `INSERT` of its ledger row."""
    text: str
    """The table's DDL, the file and its row as ONE script: one transaction when it can be."""
    alone: str
    """Why it cannot be one transaction; empty when it can."""


def _sql_string(value: str) -> str:
    """`value` as a MySQL string literal: quotes doubled, backslashes escaped."""
    return "'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


_TRANSACTION_SAFE = frozenset({"UPDATE", "INSERT", "REPLACE", "DELETE", "SELECT", "SET"})
"""The statements a `then` step may hold: row changes and reads, nothing else (T100 round 3).

An ALLOWLIST, because the list of statements MySQL commits around by itself
(8.4 manual, "Statements That Cause an Implicit Commit") is long, grows with
each release, and a denylist that misses one entry calls a half-applied step
atomic. `SET` is further narrowed in `transaction_refusal()` to user variables.
"""

_USER_VARIABLE_SET = re.compile(r"SET\s+@[A-Za-z0-9_$.]+\s*(:?=)", re.IGNORECASE)


class _SqlSplitError(ValueError):
    """The text cannot be split into statements this app can vouch for."""


def split_sql(text: str) -> list[str]:
    """Statements of a SQL script, comments removed, quoted text kept as written.

    A small scanner, not a parser: it knows exactly what decides where a MySQL
    statement ends -- `'...'`, `"..."` and `` `...` `` quoting (a backslash
    escapes inside the first two, a doubled quote closes and reopens), `-- `,
    `#` and `/* */` comments, and `;` -- so a `;` or a keyword inside a string
    or a comment is not a statement. It refuses (`_SqlSplitError`) what it will
    not guess at: an executable `/*! ... */` comment (MySQL runs its body), a
    backslash outside a quote (a `mysql` client command such as `\\!` or
    `\\g`), and a quote or comment left open at the end of the text.
    """
    statements: list[str] = []
    current: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if ch in "'\"`":
            j = i + 1
            while True:
                if j >= n:
                    raise _SqlSplitError(f"a {ch} quote is never closed")
                if text[j] == "\\" and ch != "`":
                    j += 2
                    continue
                if text[j] == ch:
                    break
                j += 1
            current.append(text[i : j + 1])
            i = j + 1
        elif ch == "#" or (ch == "-" and nxt == "-" and (i + 2 >= n or text[i + 2] <= " ")):
            j = text.find("\n", i)
            i = n if j < 0 else j
            current.append(" ")
        elif ch == "/" and nxt == "*":
            if i + 2 < n and text[i + 2] == "!":
                raise _SqlSplitError("an executable /*! ... */ comment, which MySQL runs")
            j = text.find("*/", i + 2)
            if j < 0:
                raise _SqlSplitError("a /* comment is never closed")
            current.append(" ")
            i = j + 2
        elif ch == "\\":
            raise _SqlSplitError("a backslash outside a quote, which the mysql client runs")
        elif ch == ";":
            statements.append("".join(current).strip())
            current = []
            i += 1
        else:
            current.append(ch)
            i += 1
    statements.append("".join(current).strip())
    return [statement for statement in statements if statement]


def transaction_refusal(name: str, text: str) -> str:
    """Why `text` cannot go inside one transaction, or `""` when every statement can.

    Checked per statement, after `split_sql()`: a DDL statement second on a
    line used to pass a check that only looked at the start of each line
    (Codex, T100 round 3). Every statement's first word must be one of
    `_TRANSACTION_SAFE`, and a `SET` must assign user variables only (`SET @x =
    ...`) -- `SET autocommit`, `SET TRANSACTION`, `SET PASSWORD` and every other
    system variable are refused, the first two because they end or reshape the
    transaction this is for.
    """
    tail = "so this step cannot run inside one transaction"
    try:
        statements = split_sql(text)
    except _SqlSplitError as exc:
        return f"{name}: {exc}, {tail}"
    for statement in statements:
        word = statement.split(None, 1)[0].upper() if statement.split() else ""
        shown = " ".join(statement.split())[:60]
        if word not in _TRANSACTION_SAFE:
            return f"{name}: “{shown}” is not a row change or a read, {tail}"
        if word == "SET" and not all(
            _USER_VARIABLE_SET.match("SET " + part.strip())
            for part in statement[3:].split(",")
            if part.strip()
        ):
            return f"{name}: “{shown}” sets more than a user variable, {tail}"
    return ""


def _render(template: str, values: Mapping[str, str], what: str) -> str:
    """`{key}` substitution; a missing key is an `ApplyError`, never silent garbage."""
    try:
        return template.format_map(dict(values))
    except KeyError as exc:
        raise ApplyError(f"{what}: no value for {{{exc.args[0]}}}") from exc
    except (IndexError, ValueError) as exc:
        raise ApplyError(f"{what}: bad template {template!r}: {exc}") from exc


def _is_glob(path: str) -> bool:
    return any(ch in path for ch in "*?[")


def _step_name(step: SqlStep) -> str:
    """How a SQL step is named to a human — the manifest's own spelling, unrendered.

    The same shape `_refuse_direct_sql_into_a_running_world()` builds its list
    from, and for the same reason: a sentence about a step that has not run must
    not die composing its own subject. One function, so a user who meets the
    running-world refusal and then a skipped precondition reads one vocabulary.
    """
    return f"sql {step.path or 'inline'} → {step.db}"


def _apply_patch(path: Path, patch: Patch, replacement: str) -> str:
    """Apply one patch: "changed", "already applied" (it matched, nothing differs), or
    "did not match" -- never the second for the third, which hid a patch that had stopped
    matching upstream (T689: ActiveChat's `pcall(require, "data.context")`)."""
    text = path.read_text(encoding="utf-8")
    if patch.regex:
        new, count = re.subn(patch.find, replacement, text, flags=re.MULTILINE)
    else:
        count = text.count(patch.find)
        new = text.replace(patch.find, replacement)
    if not count:
        return "did not match"
    if new == text:
        return "already applied"
    path.write_text(new, encoding="utf-8", newline="\n")
    return "changed"


_KeyMode = Literal["replace", "append", "unchanged"]


def _comment_unreadable_lines(path: Path) -> None:
    """Write a just-activated conf's refused lines as comments (T204), logged once.

    `families.conf.comment_unreadable()`'s rule, the one the server confs take: a
    line that is not blank, not a comment, not a `[section]` and has no `=` stops a
    TrinityCore-style reader. A conf that is not UTF-8 is left as it was copied,
    as it always was.
    """
    # Local: the families package imports this module (through `installer`).
    from yulon.catalog.families.conf import comment_unreadable  # noqa: PLC0415

    try:
        with path.open(encoding="utf-8", newline="") as fh:
            text = fh.read()
    except (OSError, UnicodeDecodeError):
        return
    readable, refused = comment_unreadable(text)
    if not refused:
        return
    with path.open("w", encoding="utf-8", newline="") as fh:
        fh.write(readable)
    logger.warning(
        f"commented out line(s) {', '.join(map(str, refused))} of {path}: the server "
        "refuses a line that is not blank and not a comment but has no '=' or opens a "
        "'[' it never closes"
    )


_CONF_KEY = re.compile(r"^[ \t]*([A-Za-z0-9_.\-]+)[ \t]*=", re.MULTILINE)


def _conf_written_from(conf: Path, template: Path) -> bool:
    """Does `conf` set every key `template` sets? Then an install of this module wrote it.

    Unreadable either way reads as "no": the conf then goes aside, never deleted.
    """
    try:
        have = set(_CONF_KEY.findall(conf.read_text(encoding="utf-8")))
        want = set(_CONF_KEY.findall(template.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError):
        return False
    return want <= have


def _conf_shares_keys(conf: Path, template: Path) -> bool:
    """Does `conf` set at least one key `template` sets? Then it speaks its language (T818).

    The guard for appending new keys on an update. Weaker than
    `_conf_written_from` on purpose: a conf missing the template's new keys
    fails that check by definition, so it would only ever run where there is
    nothing to add. One shared key is enough because the step only ADDS keys
    the conf lacks -- nothing in it is ever changed, and the catalog's own key
    writes below already overwrite same-named keys unconditionally. An empty
    or foreign file shares nothing and is left alone.

    Unreadable either way reads as "no": the conf is then left alone, never written.
    """
    try:
        have = set(_CONF_KEY.findall(conf.read_text(encoding="utf-8")))
        want = set(_CONF_KEY.findall(template.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError):
        return False
    return bool(have & want)


def _set_conf_key(path: Path, key: str, value: str) -> _KeyMode:
    """Set `key = value` in a worldserver-style conf: replace the line, append it, or —

    T27 round 2 (Codex adversarial review): a re-apply of a keyed conf that already
    reads `key = value` byte-for-byte used to hit the replace branch every time and
    write the file anyway, so `_conf()` could not tell a real change from a no-op —
    it reported `restart_recommended = True` over a conf it had not touched. `new ==
    text` is that no-op, caught before the write rather than after: nothing on disk
    changes, and the caller sees `"unchanged"` rather than `"replace"`.
    """
    if "\n" in value or "\r" in value:
        # One key, one line: a line break would write a second key (review round 2).
        raise ApplyRefusal(
            f"The value for {key} has a line break in it, and a setting is one line. "
            "Type it on one line, then try again. Nothing was written."
        )
    text = path.read_text(encoding="utf-8")
    pattern = re.compile(rf"^[ \t]*{re.escape(key)}[ \t]*=.*$", re.MULTILINE)
    # A function, not a template: the typed answer is text, and `re` reads a template's
    # backslashes (`Welcome \o/` raised, a typed `\n` became a second line; T689).
    new, count = pattern.subn(lambda _match: f"{key} = {value}", text, count=1)
    if count:
        if new == text:
            return "unchanged"
        path.write_text(new, encoding="utf-8", newline="\n")
        return "replace"
    sep = "" if text.endswith("\n") or not text else "\n"
    path.write_text(f"{text}{sep}{key} = {value}\n", encoding="utf-8", newline="\n")
    return "append"


def _raw_conf_value(path: Path, key: str) -> str | None:
    """The value of `key`'s first active line in `path`, as written (quotes kept), or None.

    `tuning.conf_value()`'s rule for which line counts, without its quote stripping: this
    is what goes back into the file on Remove (T753).
    """
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "[")):
            continue
        head, sep, tail = line.partition("=")
        if sep and head.strip() == key:
            return tail.strip()
    return None


def _unquoted(value: str) -> str:
    """A written conf value as `tuning.conf_value()` reads it back: trimmed, `"` removed."""
    return value.strip().strip('"')


def _drop_conf_key(path: Path, key: str) -> None:
    """Take `key`'s first active line out of a worldserver-style conf (T753)."""
    text = path.read_text(encoding="utf-8")
    pattern = re.compile(rf"^[ \t]*{re.escape(key)}[ \t]*=.*(?:\r?\n|\Z)", re.MULTILINE)
    new = pattern.sub("", text, count=1)
    if new != text:
        path.write_text(new, encoding="utf-8", newline="\n")


def _rel(base: Path, path: Path) -> str:
    try:
        return str(path.relative_to(base))
    except ValueError:
        return str(path)


def _posix_rel(base: Path, path: Path) -> str:
    """`path` under `base`, spelled with `/` on every OS: how the deploy record names a file."""
    return path.relative_to(base).as_posix()


def _sha_or_blank(path: Path) -> str:
    """The SHA-256 of a regular file there, `""` for anything else (gone, a link, a folder)."""
    if path.is_symlink() or not path.is_file():
        return ""
    return sha256_of(path)


def _free_aside(path: Path) -> Path:
    """Where a player's file at `path` goes aside: `<name>.yulon-module-old`, then `.1`, `.2`..."""
    aside = path.with_name(path.name + ASIDE_SUFFIX)
    number = 1
    while os.path.lexists(aside):
        aside = path.with_name(f"{path.name}{ASIDE_SUFFIX}.{number}")
        number += 1
    return aside


_WHY_CHARS = 160
"""The longest reason a row's line carries, in characters (T793)."""


def _cut_reason(why: str) -> str:
    """`why` cut to `_WHY_CHARS` at a word, and ended "…" where it was cut (T793)."""
    if len(why) <= _WHY_CHARS:
        return why
    return why[:_WHY_CHARS].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"


@dataclass(frozen=True)
class ModuleUpdate:
    """One installed module and how far behind its upstream it is (checklist 8.7a)."""

    key: str
    """The folder name under `modules/` — which is the module's id, and the same
    string `docker.allowed_modules()` hands the importer."""

    path: Path
    is_checkout: bool
    """Whether this folder is a git checkout at all. A `modules/` directory also
    holds `CMakeLists.txt`, `ModulesLoader.cpp.in.cmake` and friends beside the
    modules (read off yulon-ubuntu, 2026-09-07), and a user can copy a module in
    by hand with no `.git` in it. Both are still listed — a folder the importer
    will be handed is worth showing — but neither can be asked."""

    behind: BehindCount
    """Commits the upstream has that this checkout does not. `None` is "could not
    ask": no `.git`, an offline machine, a repository that has gone private.
    Never collapsed into `0` — see `git.BehindReader`. `Behind.UNCOUNTED` is
    "behind, by a number this shallow checkout cannot prove" (T147), and is
    never shown as a figure. The three `Behind` members about a release (T150)
    are a release row's "not behind, and not on it either": each is its own
    sentence in `line` and none of them is an update."""

    family: str = "module"
    """Which manifest family's clone folder this row was read from (T126).

    `modules/` was the only folder counted until T126, so every row was a
    `module`. Tortoise counts `sql_scripts/clones/` -- its two client addons are
    `mod`s -- and the tab keys its chips by `(family, id)`.
    """

    installed_release: str = ""
    """The release tag this app's install recorded in the clone's claim, or `""`."""

    head: str = ""
    """The commit the checkout was on when counted: what a cached row is valid for."""

    checked_unix: int = 0
    """When this row was counted, for `cached_module_updates()`."""

    fetched: str = ""
    """The commit the count was taken against: what a fresh fetch named (T557).

    What a put-back tip is compared with. Never `head`: HEAD is where the clone
    is, the fetched commit is where the author is.
    """

    put_back_tip: str = ""
    """The newest version, when it is the one that was put back after it failed to build (T557, D2).

    Set by `_without_put_back_tips()` and never cached: the record decides it
    on every read. The row is then not behind (no chip, no update to offer), and
    its line says why.
    """

    release: str = ""
    """For a module that follows its releases (T126): the newest release's tag.

    Its `behind` is then counted against that release's commit rather than the
    branch tip, and the row says "new release vX" instead of a commit count --
    a count of in-between commits is not what an update of such a module brings.
    A checkout that is not under that commit says so instead, and is offered
    nothing: the update resets to the release, which from there is a downgrade
    (T150).
    """

    why: str = ""
    """Git's own reason for a row it could not answer, or `""` (T793).

    Set from `Counted.why` by `_module_update()` and cached with the row for the same retry
    wait, so the press that reads the cache says what the press that asked said.
    """

    @property
    def line(self) -> str:
        """The row as the Modules tab prints it.

        Here rather than in the view because it is the sentence the figure is
        READ in, and the one thing 8.7a's definition of done is about is that
        this number equals the same range run by hand. A view that formatted it
        itself could round, pluralise or default it without a test noticing.

        On a shallow checkout that range is itself wrong unless the walk proves
        it (T147, `git._behind_after_fetch()`), so a row git could not prove
        says there is an update and prints no number at all -- unless GitHub's
        compare counted it, when `behind` is GitHub's number, the one a full
        clone would have given (T148, `_question()`). A release row
        whose checkout is not under the release says where it is instead, and
        that there is no update (T150, `_NOT_UNDER_RELEASE`).
        """
        if not self.is_checkout:
            return f"{self.key}: not a git checkout — nothing to compare"
        if self.behind is None:
            if self.why:
                return f"{self.key}: could not ask git — {_cut_reason(self.why)}"
            return f"{self.key}: could not ask (no answer from git)"
        if self.put_back_tip:
            return PUT_BACK_TIP_LINE.format(id=self.key, new=self.put_back_tip[:7])
        placed = _NOT_UNDER_RELEASE.get(self.behind) if isinstance(self.behind, Behind) else None
        if placed is not None:
            return f"{self.key}: {placed.format(release=self.release or 'the release it follows')}"
        if self.release:
            if is_behind(self.behind):
                word = upstream.release_word(self.release, self.installed_release)
                return f"{self.key}: {word} {self.release}"
            return f"{self.key}: on the newest release, {self.release}"
        if isinstance(self.behind, Behind):
            return (
                f"{self.key}: update available (a shallow checkout cannot count how many commits)"
            )
        plural = "" if self.behind == 1 else "s"
        return f"{self.key}: {self.behind} commit{plural} behind"


PUT_BACK_TIP_LINE = (
    "{id}: the newest version ({new}) did not build on this server and was put back, so it "
    "is not offered. Yu'lon will offer the next one when its author publishes it."
)
"""Check for updates, on a row whose newest version was put back (T557, D2)."""


_NOT_UNDER_RELEASE: dict[Behind, str] = {
    Behind.AHEAD_OF_RELEASE: (
        "ahead of the newest release, {release} — this checkout already has it and commits "
        "newer than it, so there is no update to offer"
    ),
    Behind.OFF_RELEASE: (
        "not on the newest release, {release} — this checkout and the release each have "
        "commits the other does not, and updating would drop this checkout's, so no update is "
        "offered"
    ),
    Behind.NOT_IN_RELEASE: (
        "not on the newest release, {release} — the release does not contain this checkout's "
        "commit, and a shallow checkout cannot show whether that commit is newer or on another "
        "line, so no update is offered"
    ),
}
"""A release row that is not under its release, in the words its line says it in (T150).

Here rather than in the view for `line`'s own reason. Every sentence ends on
"no update", because the update resets the clone to the release, and from any
of these three that is a step back or sideways the person did not ask for.
"""


def module_updates(
    server_dir: Path,
    *,
    git: BehindReader,
    branches: Mapping[str, str | None] | None = None,
    kind: ManifestType = "module",
    releases: Mapping[str, str] | None = None,
    newest_release: Callable[[str], upstream.Release | None] | None = None,
    compare_commits: CompareCommits | None = None,
    now: int | None = None,
    manifests: Iterable[Manifest] = (),
) -> tuple[ModuleUpdate, ...]:
    """How far behind each installed module of `server_dir` is (checklist 8.7a).

    Enumerated from DISK, not from the manifest store, and that is the whole
    point: "installed" means a clone is in `modules/`, so a module a user put
    there by hand is listed and a manifest nobody installed is not. It is the
    same enumeration `docker.allowed_modules()` hands the importer, for the same
    reason — the folder is what the server has, and the catalog is only what it
    could have had.

    `branches` maps a module key to the branch its manifest names, because the
    manifest's branch is what an update would fetch. Every module in the
    `wow-wotlk` catalog omits `source.branch`, so the ordinary answer is `None`
    and the ordinary fetch is `origin HEAD` — which is exactly why a wrong
    branch here would go unnoticed until the first module that names one.

    Costs one `git fetch` per checkout, so it belongs behind a control the user
    pressed. Nothing outside each clone's `.git` is written and no working tree
    is touched.

    `releases` maps a module key to the GitHub repository of a manifest that
    says `follow: releases` (T126). Such a checkout is counted against its
    newest release's commit -- the fetch names that commit instead of a branch
    -- and its row carries the release's tag. It is asked AS a release, so a
    checkout newer than that commit, or off its line, is not counted as behind
    it (T150, `git._behind_after_fetch()`).

    **A row a shallow checkout could not settle asks GitHub (T148)** --
    `Behind.UNCOUNTED`, or a release it could not place -- through
    `compare_commits` (GitHub's compare API by default), and shows its answer
    instead: a number, or where the checkout stands to its release. The
    question is about the exact commits git counted, its answer is kept while
    they are the same, a failed ask waits an hour, and a press asks at most
    `GITHUB_ASKS_PER_PRESS` and none after GitHub refuses (`_GitHubCounts`).
    Every other row costs GitHub nothing, and a GitHub that does not answer
    leaves the row saying "update available", as it did.

    `manifests` is the catalog the caller already holds (T861): a clone folder
    named `mod-twow-QOL-followers/` gets the id `mod-twow-qol-followers` for its
    row, so the tab's chips and the cache are keyed like every other row.
    """
    known = clone_ids(manifests)
    root = server_dir / CLONE_DIRS[kind]
    branch_of = branches or {}
    release_of = releases or {}
    resolve = newest_release if newest_release is not None else _github_newest_release
    try:
        entries = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name)
    except OSError as exc:
        # Not an error and not empty-with-a-shrug: the three CMaNGOS games have
        # no `modules/` at all, and a server dir that cannot be listed is a
        # different problem than one with nothing installed. Logged, either way.
        logger.debug(f"no {CLONE_DIRS[kind]} folder to list under {server_dir}: {exc}")
        return ()
    github = _github_counts(server_dir, compare_commits, now)
    rows = [
        _module_update(
            path,
            kind,
            git,
            branch_of.get(known.get((str(kind), path.name), path.name)),
            release_of.get(known.get((str(kind), path.name), path.name)),
            resolve,
            github,
            key=known.get((str(kind), path.name), path.name),
        )
        for path in entries
    ]
    return tuple(_without_put_back_tips(server_dir, github.settle(rows)))


def _without_put_back_tips(server_dir: Path, rows: Sequence[ModuleUpdate]) -> list[ModuleUpdate]:
    """`rows`, with a newest version that was put back no longer offered (T557, D2).

    A row is changed only when the commit its count was taken against
    (`fetched`) IS the tip the record says was put back. The author pushing past
    it makes `fetched` differ, and the row is offered as normal. A record that
    cannot be read hides nothing: an update offered twice is better than one
    that is never offered.
    """
    ledger = module_moves.read(server_dir)
    if ledger is None or not ledger.skipped:
        return list(rows)
    kept: list[ModuleUpdate] = []
    for row in rows:
        skip = ledger.skipped.get(module_moves.key(row.family, row.key))
        if skip is not None and row.fetched and row.fetched == skip.tip and is_behind(row.behind):
            row = replace(row, behind=0, put_back_tip=skip.tip)
        kept.append(row)
    return kept


def _module_update(
    path: Path,
    kind: ManifestType,
    git: BehindReader,
    branch: str | None,
    slug: str | None,
    resolve: Callable[[str], upstream.Release | None],
    github: _GitHubCounts,
    *,
    key: str | None = None,
) -> ModuleUpdate:
    """One clone's row: counted against its branch, or against its newest release (T126).

    A row git could not settle is posed to `github`, which the caller settles
    once every row is counted (T148). `key` is the item's id when its folder
    differs from it (T861), and defaults to the folder's own name.
    """
    item_id = key if key is not None else path.name
    checkout = (path / ".git").is_dir()
    if not checkout:
        return ModuleUpdate(key=item_id, path=path, is_checkout=False, behind=None, family=kind)
    if slug is None:
        counted = _counted(git, path, branch, release=False)
        question = _question(counted, path, kind, git, slug=None, release=False)
        if question is not None:
            github.pose(question)
        return ModuleUpdate(
            key=item_id,
            path=path,
            is_checkout=True,
            behind=counted.behind,
            family=kind,
            fetched=counted.fetched or "",
            why=counted.why or "",
        )
    release = resolve(slug)
    counted = (
        _counted(git, path, release.sha, release=True) if release is not None else Counted(None)
    )
    question = _question(counted, path, kind, git, slug=slug, release=True)
    if question is not None:
        github.pose(question)
    return ModuleUpdate(
        key=item_id,
        path=path,
        is_checkout=True,
        behind=counted.behind,
        family=kind,
        fetched=counted.fetched or "",
        release=release.tag if release is not None else "",
        installed_release=clone_release(path, item_id=item_id),
        why=counted.why or "",
    )


MODULE_UPDATES_FILE = ".yulon-module-updates.json"
"""The day's cached "Check for updates" rows, beside `.yulon-install.json` (T126)."""


class CountingGit(BehindReader, Protocol):
    """What `cached_module_updates()` asks git: the count, and what a row is valid for."""

    def head_sha(self, dest: Path) -> str | None: ...


def cached_module_updates(
    server_dir: Path,
    *,
    kind: ManifestType,
    git: CountingGit | None = None,
    branches: Mapping[str, str | None] | None = None,
    releases: Mapping[str, str] | None = None,
    newest_release: Callable[[str], upstream.Release | None] | None = None,
    compare_commits: CompareCommits | None = None,
    now: int | None = None,
    cancel: threading.Event | None = None,
    keep_count_on_failure: bool = False,
    manifests: Iterable[Manifest] = (),
) -> tuple[ModuleUpdate, ...]:
    """`module_updates()`, with each row kept for a day -- T124's rule, for modules (T126).

    A row is reused while the clone is still on the commit it was counted at
    (`head`) and it is younger than `upstream.MAX_AGE_SECONDS` -- or
    `upstream.RETRY_SECONDS` for a row that could not be asked. An Update moves
    the clone's HEAD, so the row it made stale is recounted on the next press
    without anybody having to drop it. A release-following module costs two
    GitHub requests per count (a third where its shallow checkout cannot place
    itself, T148), so without this a Check pressed repeatedly would
    spend the unauthenticated limit.

    A clone whose HEAD cannot be read is counted every time and never cached:
    there is nothing to say what a cached row would be valid for.

    **The background refresh (T621) asks with two more arguments.** `cancel`, once set,
    stops the walk before the next clone is asked, and the clone being asked when it was set
    is not cached at all (neither as a count nor as a failure): its answer is a cut-off
    fetch's. `keep_count_on_failure` makes a clone that could not be asked keep the count
    it had, while it is still the same commit, and be asked again after `RETRY_SECONDS`
    (the hour an unanswered row has always waited): a dead line at breakfast must not
    blank the chip the player saw yesterday. The Check press passes neither and still shows
    a failure as a failure.
    """
    reader: CountingGit = git if git is not None else _default_git(server_dir)  # type: ignore[assignment]
    clock = upstream.now_unix() if now is None else now
    resolve = newest_release if newest_release is not None else _github_newest_release
    if cancel is not None:
        resolve = _abandoned_on_cancel(resolve, cancel)
        compare_commits = _abandoned_on_cancel(
            compare_commits if compare_commits is not None else _github_compare_or_refused,
            cancel,
        )
    kept = _read_module_updates(server_dir, clock)
    known = clone_ids(manifests)
    root = server_dir / CLONE_DIRS[kind]
    try:
        entries = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name)
    except OSError as exc:
        logger.debug(f"no {CLONE_DIRS[kind]} folder to list under {server_dir}: {exc}")
        return ()
    github = _github_counts(server_dir, compare_commits, clock)
    rows: list[ModuleUpdate] = []
    asked = False
    stale = _read_module_updates_any_age(server_dir) if keep_count_on_failure else {}
    for path in entries:
        item_id = known.get((str(kind), path.name), path.name)
        head = reader.head_sha(path) if (path / ".git").is_dir() else None
        old = kept.get((kind, item_id))
        if head is not None and old is not None and old.head == head:
            rows.append(replace(old, path=path))
            continue
        if cancel is not None and cancel.is_set():
            break
        row = _module_update(
            path,
            kind,
            reader,
            (branches or {}).get(item_id),
            (releases or {}).get(item_id),
            resolve,
            github,
            key=item_id,
        )
        if cancel is not None and cancel.is_set():
            break
        asked = True
        counted = replace(row, head=head or "", checked_unix=clock)
        before = stale.get((kind, item_id))
        if (
            counted.behind is None
            and counted.is_checkout
            and head is not None
            and before is not None
            and before.head == head
            and before.behind is not None
        ):
            # Expires after `RETRY_SECONDS`, by the day's own freshness rule.
            counted = replace(
                before,
                path=path,
                checked_unix=clock - upstream.MAX_AGE_SECONDS + upstream.RETRY_SECONDS,
            )
        rows.append(counted)
    if cancel is not None and cancel.is_set():
        # No more GitHub asks, and a row that still owes GitHub its question (a number a
        # shallow checkout cannot prove) is left out of the cache, not kept as answered.
        rows = [row for row in rows if not isinstance(row.behind, Behind)]
    else:
        rows = github.settle(rows)
    if asked:
        _write_module_updates(server_dir, [row for row in rows if row.head], keep=kept, family=kind)
    return tuple(_without_put_back_tips(server_dir, rows))


_CANCEL_POLL_SECONDS = 0.2
"""How often `_abandoned_on_cancel()` looks at its `cancel` while a call is out."""


def _abandoned_on_cancel(call: Callable[..., Any], cancel: threading.Event) -> Callable[..., Any]:
    """`call`, which a cancel stops waiting for within `_CANCEL_POLL_SECONDS` (T621).

    GitHub's two lookups are bounded only by their own ten-second timeout, and a Quit must
    not wait on that. The call runs on a daemon thread; once `cancel` is set the caller gets
    `None` ("no answer") at once and the thread finishes its one GET and ends by itself.
    """

    def ask(*args: Any) -> Any:
        if cancel.is_set():
            return None
        answer: list[Any] = []
        done = threading.Event()

        def run() -> None:
            try:
                answer.append(call(*args))
            except BaseException as exc:  # noqa: BLE001 - re-raised on the caller's thread
                answer.append(exc)
            finally:
                done.set()

        threading.Thread(target=run, name="update-refresh-lookup", daemon=True).start()
        while not done.wait(_CANCEL_POLL_SECONDS):
            if cancel.is_set():
                return None
        if isinstance(answer[0], BaseException):
            raise answer[0]
        return answer[0]

    return ask


def refresh_module_updates(
    server_dir: Path,
    *,
    kind: ManifestType,
    cancel: threading.Event,
    git: CountingGit | None = None,
    branches: Mapping[str, str | None] | None = None,
    releases: Mapping[str, str] | None = None,
    newest_release: Callable[[str], upstream.Release | None] | None = None,
    compare_commits: CompareCommits | None = None,
    now: int | None = None,
    manifests: Iterable[Manifest] = (),
) -> tuple[ModuleUpdate, ...]:
    """The Modules tab's counts, kept up to date in the background (T621).

    `cached_module_updates()` with a leash: every fetch is bounded and ends when `cancel` is
    set (`RefreshGit`), a clone that cannot be asked keeps its last count, and a clone
    counted within the day is not asked at all -- so this may be called as often as a timer
    likes and goes to the network once per clone per day. The rows land in the same file the
    Check press and the Tortoise addon note read.

    Host git only: where the host has none, the Check press falls back to a container, and a
    `docker run` is not something to start unasked, so nothing is counted. Returns `()` for
    that and for a run that was cancelled; the caller keeps what it had.

    A server inside WSL is counted by the press alone, for the same reason (T772): Git for
    Windows refuses its checkouts, and the git that can read them is a `docker run` in the
    distro (`_distro_git()`).
    """
    if git is None:
        if _distro_git(server_dir) is not None or not git_available():
            return ()
        git = RefreshGit(cancel)
    rows = cached_module_updates(
        server_dir,
        kind=kind,
        git=git,
        branches=branches,
        releases=releases,
        newest_release=newest_release,
        compare_commits=compare_commits,
        now=now,
        cancel=cancel,
        keep_count_on_failure=True,
        manifests=manifests,
    )
    return () if cancel.is_set() else rows


def _read_module_updates(server_dir: Path, now: int) -> dict[tuple[str, str], ModuleUpdate]:
    """The cached rows still fresh at `now`, by `(family, key)`. Empty on any damage."""
    fresh: dict[tuple[str, str], ModuleUpdate] = {}
    for key, row in _read_module_updates_any_age(server_dir).items():
        limit = upstream.MAX_AGE_SECONDS if row.behind is not None else upstream.RETRY_SECONDS
        if 0 <= now - row.checked_unix < limit:
            fresh[key] = row
    return fresh


def _write_module_updates(
    server_dir: Path,
    rows: Sequence[ModuleUpdate],
    *,
    keep: Mapping[tuple[str, str], ModuleUpdate],
    family: str,
) -> None:
    """Write the rows, keeping other families' fresh rows. Best-effort, logged."""
    others = [row for (fam, _key), row in keep.items() if fam != family]
    payload = {
        "version": 1,
        "rows": [
            {
                "family": row.family,
                "key": row.key,
                "head": row.head,
                "behind": _behind_to_json(row.behind),
                "release": row.release,
                "installed_release": row.installed_release,
                "checked_unix": row.checked_unix,
                "fetched": row.fetched,
                "why": row.why,
            }
            for row in [*others, *rows]
        ],
    }
    _replace_json(server_dir / MODULE_UPDATES_FILE, payload, "the module-update reading")


def _replace_json(path: Path, payload: object, what: str) -> None:
    """`payload` at `path` in one rename, through a temp of this writer's own. Best-effort, logged.

    The two module caches' one writer (T148). `mkstemp` in the same folder and
    `os.replace`, as `write_clone_claim()` does: both used to write a fixed
    `<file>.new`, and with one name a second writer overwrote, renamed away or
    unlinked the first one's temp (Codex, T148 round 2).
    """
    tmp: Path | None = None
    try:
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
        os.close(fd)
        tmp = Path(name)
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except OSError as exc:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        logger.warning(f"could not keep {what} in {path}: {exc}")


_BEHIND_BY_VALUE = {member.value: member for member in Behind}
"""Every `Behind` member by the value the cache file spells it with (T147, T150)."""


def _behind_to_json(behind: BehindCount) -> int | str | None:
    """A row's figure as the cache file spells it: `Behind.UNCOUNTED` by its value (T147)."""
    return behind.value if isinstance(behind, Behind) else behind


def _behind_from_json(said: object) -> BehindCount:
    """`_behind_to_json()` read back. Anything else raises, and the whole file is then unread.

    A cache written before T147 holds only numbers and `null`, so it reads as
    it did; one written after it and read by an older build fails that build's
    `int()` and is simply counted again. The same holds for T150's three
    answers: a T147 build knows only `uncounted` by name, so it reaches `int()`
    with `ahead-of-release` and counts again -- it never reads one as a number.
    """
    if said is None:
        return None
    if isinstance(said, str) and said in _BEHIND_BY_VALUE:
        return _BEHIND_BY_VALUE[said]
    if isinstance(said, bool) or not isinstance(said, int | str):
        raise TypeError(f"not a count: {said!r}")
    return int(said)


MODULE_COMPARE_FILE = ".yulon-module-compare.json"
"""GitHub's answers for the rows git could not count, beside the day's rows (T148)."""

CompareCommits = Callable[[str, str, str], upstream.Comparison | upstream.Refused | None]
"""`(slug, base, ref)` in, GitHub's compare out: `Refused` for a 403 or 429, `None` otherwise."""

GITHUB_ASKS_PER_PRESS = 8
"""The most compare requests one "Check for updates" press sends (T148).

Out of the unauthenticated 60 an hour, which the Server tab's upstream
reading (T124) and the release lookups (T126) draw on too. A row past it
keeps git's answer and is asked on a later press.
"""

_ASKS_GITHUB = frozenset({Behind.UNCOUNTED, Behind.UNPLACED})
"""The two answers a shallow checkout gives when its own graph cannot settle the row (T148).

The same two `git.is_behind()` offers an update for: behind by a number the
walk cannot prove, and a release it cannot place. Every other answer is git's
word and costs GitHub nothing -- a count, a zero, a release row it placed, and
`None`, where the fetch itself failed and there is nothing to settle.
"""


@dataclass(frozen=True)
class _Asked:
    """One row's GitHub answer, and the question it answers: repository, HEAD, ref (T148)."""

    slug: str
    head: str
    ref: str
    said: upstream.Comparison | None
    checked_unix: int


@dataclass(frozen=True)
class _Question:
    """What one row would ask GitHub: a repository, from HEAD to the commit git counted (T148)."""

    family: str
    key: str
    slug: str
    head: str
    ref: str
    release: bool


class _GitHubCounts:
    """GitHub's compare for the rows a shallow checkout could not count, for one press (T148).

    Rows are posed first (`pose()`) and asked together (`settle()`), so the
    press can choose WHICH to ask. What it enforces, and nothing more:

    - **An answer is kept for as long as the same question is asked.** The
      question is exact -- one repository, HEAD, and the commit the count was
      taken against (`git.Counted`) -- and GitHub's answer to two fixed
      commits cannot change. An upstream that moved or rewrote its history is
      a new fetched commit, and so a new question, at once.
    - **"No answer" is kept `upstream.RETRY_SECONDS`** (T124's hour): offline,
      a HEAD GitHub has never seen, a refusal. Not a request per press.
    - **At most `GITHUB_ASKS_PER_PRESS` asks, and none after a refusal.** A
      row either rule leaves out was not asked: it keeps git's answer and is
      NOT recorded, so a later press asks it.
    - **Never-asked questions first, then failures by oldest attempt**, name
      order only between equals (Codex, round 3): with more rows than the
      budget that keep failing, every row is asked within
      ceil(rows / budget) presses an hour apart, instead of the first ones by
      name forever.

    There is no record of a refusal beyond this press: T124's and T126's
    GitHub reads keep none to share (`upstream.Refused`), and this does not
    invent one for them.
    """

    def __init__(self, server_dir: Path, compare: CompareCommits, now: int) -> None:
        self._path = server_dir / MODULE_COMPARE_FILE
        self._compare = compare
        self._now = now
        self._kept = _read_compares(self._path)
        self._asked: dict[tuple[str, str], _Asked] = {}
        self._said: dict[tuple[str, str], upstream.Comparison] = {}
        self._posed: list[tuple[_Question, _Asked | None]] = []
        self._release: dict[tuple[str, str], bool] = {}

    def pose(self, question: _Question) -> None:
        """Serve `question` from the file if it can be; otherwise queue it for `settle()`."""
        at = (question.family, question.key)
        self._release[at] = question.release
        old = self._kept.get(at)
        same = old is not None and (old.slug, old.head, old.ref) == (
            question.slug,
            question.head,
            question.ref,
        )
        if old is not None and same:
            if old.said is not None:
                self._said[at] = old.said
                return
            if 0 <= self._now - old.checked_unix < upstream.RETRY_SECONDS:
                return
        self._posed.append((question, old if same else None))

    def settle(self, rows: Sequence[ModuleUpdate]) -> list[ModuleUpdate]:
        """`rows` with GitHub's answer where it has one, after asking what this press may."""
        self._ask()
        if self._asked:
            live = {(row.family, row.key) for row in rows}
            _write_github_counts(self._path, self._asked, live)
        settled: list[ModuleUpdate] = []
        for row in rows:
            at = (row.family, row.key)
            said = self._said.get(at)
            placed = None if said is None else _github_placed(said, release=self._release[at])
            if placed is None:
                settled.append(row)
                continue
            logger.debug(
                f"GitHub counted {row.key}, which its shallow checkout could not: {placed}"
            )
            settled.append(replace(row, behind=placed))
        return settled

    def _ask(self) -> None:
        def turn(posed: tuple[_Question, _Asked | None]) -> tuple[int, int, str, str]:
            question, failed = posed
            if failed is None:
                return (0, 0, question.family, question.key)
            return (1, failed.checked_unix, question.family, question.key)

        for question, _failed in sorted(self._posed, key=turn):
            if len(self._asked) >= GITHUB_ASKS_PER_PRESS:
                logger.debug(
                    f"not asking GitHub about {question.key} in this press; a later one will"
                )
                continue
            said = self._compare(question.slug, question.head, question.ref)
            refused = isinstance(said, upstream.Refused)
            answer = said if isinstance(said, upstream.Comparison) else None
            at = (question.family, question.key)
            self._asked[at] = _Asked(question.slug, question.head, question.ref, answer, self._now)
            if answer is not None:
                self._said[at] = answer
            if refused:
                logger.info("GitHub refused; the rest of this press's rows wait for a later one")
                break


def _write_github_counts(
    path: Path, asked: Mapping[tuple[str, str], _Asked], live: Set[tuple[str, str]]
) -> None:
    """This press's answers, merged onto the file as it is when written. Best-effort, logged (T148).

    Read again here rather than when the press began, so the rows of any
    write that landed while this press was asking GitHub are kept. No lock is
    taken: writers are serialised by T152's single-instance guard and the
    view's busy lock (`_set_busy`), not by anything here.

    One row per clone on disk: `live` is every clone this press listed, and a
    row of the same family for any other -- removed, renamed -- is dropped
    (Codex, round 4), answer or failure, so the file follows the folder and
    not the history of the catalog. Another family's rows are that family's
    press's to judge and stay. A live row keeps its timestamp: a "no answer"
    past its hour still says WHEN it was tried, which is how the next press
    picks the oldest (`_GitHubCounts`).
    """
    families = {family for family, _key in live}
    rows = {
        at: row for at, row in _read_compares(path).items() if at[0] not in families or at in live
    }
    rows.update(asked)
    _replace_json(
        path,
        {
            "version": 1,
            "rows": [
                {
                    "family": family,
                    "key": key,
                    "slug": row.slug,
                    "head": row.head,
                    "ref": row.ref,
                    "ahead": None if row.said is None else row.said.ahead,
                    "behind": None if row.said is None else row.said.behind,
                    "status": "" if row.said is None else row.said.status,
                    "checked_unix": row.checked_unix,
                }
                for (family, key), row in rows.items()
            ],
        },
        "GitHub's module counts",
    )


def _github_counts(
    server_dir: Path, compare: CompareCommits | None, now: int | None
) -> _GitHubCounts:
    """This press's `_GitHubCounts`: GitHub's compare unless a test hands one in (T148).

    `_github_compare_or_refused` is looked up here, at the press, so a test
    that swaps it swaps it for the real entry points too.
    """
    return _GitHubCounts(
        server_dir,
        compare if compare is not None else _github_compare_or_refused,
        upstream.now_unix() if now is None else now,
    )


def _read_compares(path: Path) -> dict[tuple[str, str], _Asked]:
    """Every answer `_write_github_counts()` kept, by `(family, key)`; {} on any damage (T148)."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload["version"] != 1:
            return {}
        rows: dict[tuple[str, str], _Asked] = {}
        for row in payload["rows"]:
            ahead, behind = row["ahead"], row["behind"]
            said = (
                None
                if ahead is None or behind is None
                else upstream.Comparison(
                    ahead=int(ahead), behind=int(behind), status=str(row.get("status", ""))
                )
            )
            rows[(str(row["family"]), str(row["key"]))] = _Asked(
                slug=str(row["slug"]),
                head=str(row["head"]),
                ref=str(row["ref"]),
                said=said,
                checked_unix=int(row["checked_unix"]),
            )
        return rows
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.debug(f"{path} is not a set of GitHub counts this build can use: {exc}")
        return {}


def _github_placed(said: upstream.Comparison, *, release: bool) -> BehindCount:
    """GitHub's compare of HEAD with the target, spelled as `commits_behind()` would (T148).

    `None` where it says nothing the row may show instead of git's own answer.

    **A release** is placed whatever GitHub says, as `Applier.update()` places
    it before a reset (`_placed_by_github()`): nothing of HEAD's missing from
    the release is "under it", by `ahead`; otherwise HEAD is past it, or off
    its line. GitHub has the whole graph, so this is the full checkout's answer.

    **A branch** takes GitHub's number only when it is plainly behind: the tip
    has commits HEAD lacks and HEAD has none the tip lacks. Diverged is
    upstream rewriting its history under the checkout (measured on
    mod-playerbots: `ahead_by` 285, `behind_by` 2, `diverged`), where the
    Update's reset also DROPS commits and a bare "285 behind" would hide it.
    A HEAD at or past the fetched commit contradicts the walk that just called
    it behind; git's own word stands.
    """
    if said.behind == 0 and (release or said.ahead > 0):
        return said.ahead
    if not release:
        return None
    return Behind.AHEAD_OF_RELEASE if said.ahead == 0 else Behind.OFF_RELEASE


def _question(
    counted: Counted,
    path: Path,
    kind: ManifestType,
    git: BehindReader,
    *,
    slug: str | None,
    release: bool,
) -> _Question | None:
    """What this row would ask GitHub, or None where it asks nothing (T148).

    Only `_ASKS_GITHUB` asks, and only about the two commits the count itself
    was taken between (`git.Counted`: HEAD and the commit its own fetch
    brought, read in the same operation as the count) -- never a later read
    of `FETCH_HEAD`, which a fetch in between would have moved (Codex, round
    3), and never the branch's NAME, whose answer changes under a kept one
    (cold review, round 2). The repository is `slug` for a release row (the
    manifest's, which the release was resolved in) and otherwise `origin` --
    the repository the count's own fetch asked, and the only one a module no
    manifest covers has (WotLK's mod-playerbots, cloned by the server
    install). A reader that cannot say the two commits, an origin not on
    GitHub, or one git will not read asks nothing, and the row keeps git's
    "Update available".
    """
    if counted.behind not in _ASKS_GITHUB or counted.head is None or counted.fetched is None:
        return None
    if slug is None and isinstance(git, RemoteReader):
        url = git.remote_url(path)
        slug = upstream.github_slug(url) if url else None
    if slug is None:
        return None
    return _Question(kind, path.name, slug, counted.head, counted.fetched, release)


def _counted(git: BehindReader, path: Path, ref: str | None, *, release: bool) -> Counted:
    """The count with its two commits where the reader says them, the figure alone otherwise."""
    if isinstance(git, CountedReader):
        return git.counted_behind(path, ref, release=release)
    return Counted(git.commits_behind(path, ref, release=release))


def cached_module_update(server_dir: Path, family: str, key: str) -> ModuleUpdate | None:
    """The last cached row for one clone, however old, or None (T126).

    What the Tortoise addon's note reads to tell a release name that matches the
    server's from one that has since been re-published: a file read, no git.
    """
    return _read_module_updates_any_age(server_dir).get((family, key))


def _read_module_updates_any_age(server_dir: Path) -> dict[tuple[str, str], ModuleUpdate]:
    """Every cached row regardless of age, by `(family, key)`. Empty on any damage."""
    path = server_dir / MODULE_UPDATES_FILE
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return {
            (str(row["family"]), str(row["key"])): ModuleUpdate(
                key=str(row["key"]),
                path=server_dir,
                is_checkout=True,
                behind=_behind_from_json(row["behind"]),
                family=str(row["family"]),
                release=str(row.get("release", "")),
                installed_release=str(row.get("installed_release", "")),
                head=str(row["head"]),
                checked_unix=int(row["checked_unix"]),
                fetched=str(row.get("fetched", "")),
                why=str(row.get("why", "")),
            )
            for row in payload["rows"]
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


# ---------------------------------------------------------------------------
# What "Apply module SQL" may hand to the core's own updater (T78)


IMPORTER_SQL_ROOT = "data/sql/"
"""The subtree of a module's clone AzerothCore's own updater is pointed at.

`UpdateFetcher.cpp:159-186` joins every allowed module name onto
`<source>/modules/<name>/data/sql/` and skips the ones that are not directories
-- the reading recorded on `docker.ALL_MODULES`, measured live 2026-09-07. It is
the ROOT and not the answer: what the updater opens under it is the folders
`updater_walks()` names, and nothing else.
"""

IMPORTER_DB_NAMES: tuple[Db, ...] = ("auth", "characters", "world")
"""What the core updater looks for in the name of each folder under `IMPORTER_SQL_ROOT`.

**A folder whose name CONTAINS one is walked, recursively; no other is.** `DBUpdater`
runs once for each of the three `DatabaseLoader` pools, and `UpdateFetcher.cpp:159-186`
(read at 2a2211cd) keeps a folder under `<module>/data/sql/` when
`dirName.find(_dbModuleName)` finds that pool's name: `db-world`, but also `world`
(mod-individual-progression) and `db_world` (mod-mount-scaling). Until T689 this was
the three exact names `db-auth`/`db-characters`/`db-world`, narrower than the rule, so
a direct file under `data/sql/world/` would not have withheld its module. See
`updater_walks()`.
Evidence in this tree, none of it inferred:

* `catalog/installers/wow-wotlk/native/base.yml.tmpl:163-164` mounts `./modules`
  into the importer *because* "the import applies every module's own
  `data/sql/db-auth` and `db-characters` updates as well as AzerothCore's", and
  `docker.verify_import()` carries the live measurement behind it (yulon-ubuntu
  2026-08-23: a first-ever import of an install carrying mod-city-bots came out
  with 400 accounts and 400 characters, every row from that module's own
  `db-auth`/`db-characters` files). Those two plus `db-world` are the three.
* `data/sql/playerbots/` is NOT one of them, and that is the whole of T78 round
  3. mod-playerbots builds its OWN `DatabaseLoader` for `acore_playerbots` with
  no module list at all, so nothing joins a path under `playerbots/` and no
  press of any button applies a file there -- this app does, at install. The
  2026-09-17 live gate is the measurement: City Bots' `db-auth`, `db-characters`
  and `db-world` files were the updater's to apply, and its one
  `data/sql/playerbots/updates/…citizen_roster.sql` was not.

A direct `.sql` OUTSIDE these directories is therefore never in the updater's
way, and withholding its module -- which is the only granularity
`AC_UPDATES_ALLOWED_MODULES` has -- costs real db-import work for nothing. That
is what it cost live: City Bots' three db-import groups went unapplied because
of its one `playerbots/` file, the world died on `Table 'acore_world.city_bot_poi'
doesn't exist`, and the app's own remedy ("Press Apply module SQL") could not be
followed by pressing the button it named.
"""


def updater_folder_dbs(folder: str) -> tuple[Db, ...]:
    """The databases whose updater walks a folder called `folder` under `IMPORTER_SQL_ROOT`.

    The one rule (T752): `updater_walks()` asks it, and so does a custom module's
    derivation (`module_source._sql_steps()`), which had its own fixed list until then.
    Every pool whose name the folder's name contains, in `IMPORTER_DB_NAMES` order, because
    each `DBUpdater` pass makes the same `find()` on its own name; empty for every folder the
    updater never opens (`playerbots`, `dev`, `uninstall`, ...).
    """
    return tuple(name for name in IMPORTER_DB_NAMES if name in folder)


def updater_walks(path: str) -> bool:
    """Is clone-relative `path` in a folder the core updater walks (`IMPORTER_DB_NAMES`)?"""
    parts = PurePosixPath(path).parts
    return (
        len(parts) >= 4
        and "/".join(parts[:2]) + "/" == IMPORTER_SQL_ROOT
        and bool(updater_folder_dbs(parts[2]))
    )


_APPLIED_UPDATE = re.compile(r"Applying update\s+[\"']?(\S+\.sql)")
"""The importer's own evidence that it applied a file.

Measured live 2026-09-07 while `acore_world.updates` went 2967 ->
2968: `>> Applying update aoe_loot_module_string.sql`. The quotes are optional in
the pattern because the same image prints its refusals wrapped in ANSI colour
runs (the round-3 gate's importer capture) and this line's exact punctuation is
upstream's to change; the file name is the part that is stable.
"""


@dataclass(frozen=True)
class ModuleSqlFile:
    """One SQL file of one installed module, and which route owns it.

    `route` is the manifest's `applied_by` for the step that names the file, so
    it is a declaration and not a guess: `direct` means THIS app runs the file
    with its own client, `db-import` means the file is left to the core updater.
    A file is evidence of no database row either way -- what a press then did
    with it is the verdict `module_sql_report()` prints.
    """

    module: str
    db: Db
    path: str
    route: Literal["direct", "db-import"]
    when: When = "install"
    installed_on: str = ""
    """The date on this app's claim for the clone, `""` when there is no claim.

    **The date the module was INSTALLED here, and nothing more than that** --
    the name said `applied_on` for one round of review and was wrong twice over.
    `install()` writes the claim at `apply.py:1366` and runs the SQL at
    `apply.py:1386`, so the claim exists for every install that got as far as
    cloning, including one whose `_run_sql()` then raised -- T2 measured exactly
    that, `DockerSql` refusing with *"container ... is not running"*. Nothing in
    this app records that a direct file reached a database; that is the whole of
    T78, and it is why no sentence built from this may say "applied".

    No claim means no date: a clone this app did not make has no install of ours
    to date, and the directory's own mtime is whatever last wrote inside it -- a
    `git pull`, an editor, the compile. It was the fallback for one round of
    review, and printing it as a date this app did something would be inventing
    the record T78 exists because we do not keep.
    """


@dataclass(frozen=True)
class ModuleSqlPlan:
    """Which installed modules the core updater may be given, and why not the rest.

    Built before the importer is started, so the refusal it would otherwise
    produce is a sentence the user reads instead of an exit code.
    """

    allowed: str
    """The value for `AC_UPDATES_ALLOWED_MODULES`.

    `docker.ALL_MODULES` when the folder could not be read or holds no module at
    all -- exactly what `docker.allowed_modules()` answers, so an install this
    plan has nothing to say about behaves as it did before T78. Otherwise the
    comma-joined `handed`, and an empty `handed` with modules on disk is `""`,
    which upstream reads as *"Loading modules: none"*: the third meaning
    recorded on `docker.ALL_MODULES`, and the only one that applies no module
    file at all."""

    handed: tuple[str, ...]
    withheld: tuple[str, ...]
    unmanifested: tuple[str, ...]
    files: tuple[ModuleSqlFile, ...]


def module_sql_plan(
    server_dir: Path,
    manifests: Sequence[Manifest],
    installed: Sequence[str] | None,
) -> ModuleSqlPlan:
    """Split the modules on disk into the ones the updater may have and the ones it may not.

    **The defect (T78, round-3 gate press 9c).** ARAC's
    `data/sql/db-world/arac.sql` is `applied_by="direct"`: this app runs it
    itself, with its own client, and nothing writes a row into the `updates`
    ledger when it does -- upstream's updater has no way to learn that a file it
    can see has already been run. `docker.allowed_modules()` then handed the
    importer every folder under `modules/`, ARAC among them, so the updater
    opened `arac.sql`, ran it against a world database that already held its
    columns, and the press ended `ac-db-import exited 1, so its modules' SQL may
    be part-applied` over a state this app itself had created.

    **What "in the updater's way" means, and it is per FILE (T78 round 3).** The
    first version of this asked only whether a direct file was under
    `data/sql/`, which is where the updater is pointed rather than what it
    walks. City Bots keeps three db-import groups under the three directories
    the updater DOES walk and one direct file under `data/sql/playerbots/`,
    which nothing joins a path for -- and that one file withheld the module
    whole. Measured live 2026-09-17: City Bots installed with "3 left
    unapplied", the rebuild succeeded, the world aborted on `Table
    'acore_world.city_bot_poi' doesn't exist`, the app printed its own correct
    remedy ("Press Apply module SQL on the Modules tab, then Start"), and that
    button withheld `mod-city-bots`; the world restarted 18 times. A direct file
    outside `IMPORTER_DB_NAMES`' folders is now no reason to withhold anything, and a
    direct file inside one still withholds its module -- that is the only lever
    `AC_UPDATES_ALLOWED_MODULES` offers for a file the updater can see, and the
    module's db-import work is the price. `module_sql_report()` then says which
    file cost it.

    **Why this and not a ledger row.** Recording the direct route's files in
    `updates` was the other candidate and is refused on evidence: nothing in this
    repository carries that table's schema -- no fixture, no SQL file, no compose
    file names one of its columns -- the updater re-checks the hash it stored on
    every later run, and its own refusal says in as many words that applying
    repository SQL with your own client and using the auto-update system are not
    to be mixed. A row written from here would be this app guessing at somebody
    else's bookkeeping, and a wrong guess aborts the NEXT legitimate update
    rather than this press.

    `installed` is the folder listing -- `None` for "could not be read", which is
    the one answer that is not a decision: the plan then changes nothing and the
    press behaves exactly as it did before, which is what
    `docker.allowed_modules()` does with the same `None`.

    A module on disk that no manifest describes is handed over: this app has no
    record of applying anything of its own, the updater is its only route, and
    withholding it would silently stop applying SQL that has always been applied.
    """
    if installed is None:
        return ModuleSqlPlan(
            allowed=docker.ALL_MODULES, handed=(), withheld=(), unmanifested=(), files=()
        )
    # `installed` is the folder listing, and since T861 a folder can carry the author's
    # exact name rather than the id. Looked up by `clone_folder`, case-sensitively.
    by_folder = {
        clone_folder(manifest): manifest for manifest in manifests if manifest.type == "module"
    }
    handed: list[str] = []
    withheld: list[str] = []
    unmanifested: list[str] = []
    files: list[ModuleSqlFile] = []
    for name in installed:
        manifest = by_folder.get(name)
        if manifest is None:
            unmanifested.append(name)
            handed.append(name)
            continue
        clone = server_dir / CLONE_DIRS["module"] / name
        installed_on = _installed_on(clone)
        conflicting = False
        for step in manifest.sql:
            if step.path is None:
                continue  # an inline statement is in no file the updater could open
            for found in _sql_files(clone, step.path) or (step.path,):
                files.append(
                    ModuleSqlFile(
                        module=name,
                        db=step.db,
                        path=found,
                        route=step.applied_by,
                        when=step.when,
                        installed_on=installed_on if step.applied_by == "direct" else "",
                    )
                )
                # Decided per RESOLVED FILE and then raised to the module,
                # because the module is the only granularity the updater has.
                # `_blocking_files()` re-asks the same question of the same
                # strings when the report has to name them, so the sentence
                # cannot name a file the decision was not made on.
                if step.applied_by == "direct" and _the_updater_would_find_it(found):
                    conflicting = True
        (withheld if conflicting else handed).append(name)
    return ModuleSqlPlan(
        allowed=",".join(handed) if installed else docker.ALL_MODULES,
        handed=tuple(handed),
        withheld=tuple(withheld),
        unmanifested=tuple(unmanifested),
        files=tuple(files),
    )


def _the_updater_would_find_it(path: str) -> bool:
    """Would the core updater open this clone-relative file if it were given the module?

    Asked of ONE FILE, and the caller supplies the other half (`applied_by ==
    "direct"`): a db-import file under the same prefix is the updater's job and
    is no reason to withhold anything.

    `updater_walks()`, not `IMPORTER_SQL_ROOT`, and the difference is T78 round
    3. `data/sql/` is where the updater is POINTED; the three directories under
    it are what it walks. A direct file anywhere else under `data/sql/` --
    City Bots' `data/sql/playerbots/updates/2026_07_15_00_citizen_roster.sql` is
    the shipped one -- is as invisible to it as Battle Pass's `sql/`, so
    withholding a module over it takes that module's REAL db-import work down
    with it and leaves the world unable to start. See `IMPORTER_DB_NAMES`.

    `.sql`, because the updater applies nothing else: `npc-teleporter` keeps two
    `data/sql/db-world/*.dist` files, which sit inside a walked directory and
    are not update files.

    The step's `when` is deliberately not read by the caller. A `remove` step's
    file is one this app runs itself too, and a Down script applied by the
    updater on an install that still wants the module is a worse outcome than a
    skipped update.
    """
    return path.endswith(".sql") and updater_walks(path)


def _blocking_files(plan: ModuleSqlPlan, module: str) -> tuple[str, ...]:
    """The files of `module` that are the reason it was withheld, in plan order.

    Derived from the plan rather than carried beside it, and asked with the same
    predicate `module_sql_plan()` decided with, over the same resolved strings.
    A second field would be a second answer to "which file cost this module its
    updates", and the sentence could then name a file the decision was not made
    on -- which is exactly the shape of the bug being fixed, one level up.
    """
    return tuple(
        entry.path
        for entry in plan.files
        if entry.module == module
        and entry.route == "direct"
        and _the_updater_would_find_it(entry.path)
    )


def _and_list(items: Sequence[str]) -> str:
    """`a`, `a and b`, `a, b and c` -- for a sentence a person reads, not a log grep."""
    if len(items) == 1:
        return items[0]
    return f"{', '.join(items[:-1])} and {items[-1]}"


def _installed_on(clone: Path) -> str:
    """The date on this app's own claim for `clone`, or `""` when there is none.

    The claim and nothing else. A directory mtime was the fallback for one round
    of review and is not a date this app did anything: it moves when a `git
    pull`, an editor or a compile writes inside the checkout, and for a clone
    this app never made it would put OUR name on a stranger's timestamp. No
    claim is no record, and the sentence then carries no date at all.
    """
    try:
        return date.fromtimestamp((clone / CLAIM_FILE).stat().st_mtime).isoformat()
    except (OSError, ValueError, OverflowError):
        return ""


def applied_updates(lines: Sequence[str]) -> frozenset[str]:
    """The file names the importer said it applied, as base names.

    Base names, because that is what upstream prints and what `UpdateFetcher`
    keys its ledger on -- not the clone-relative path this app tracks a step by.
    Two modules shipping a file of the same name would therefore both read as
    applied; that is the direction that cannot invent an application which did
    not happen.
    """
    found: set[str] = set()
    for line in lines:
        match = _APPLIED_UPDATE.search(line)
        if match:
            found.add(PurePosixPath(match.group(1)).name)
    return frozenset(found)


_FAILED_UPDATE = re.compile(r"Applying of file '([^']+\.sql)' to database '[^']*' failed")
"""The importer's own word that a file did NOT apply (T214, PR 305's live check, 2026-10-05).

`Applying of file '/azerothcore/modules/mod-npc-beastmaster/data/sql/db-world/
zz_gate305_broken.sql' to database 'acore_world' failed! If you are a user, ...`,
printed after `>> Applying update "zz_gate305_broken.sql"` -- so the file was
started, and `applied_updates()` alone reported it applied.
"""

_MYSQL_ERROR_LINE = re.compile(r"^ERROR \d+ \([0-9A-Z]+\)")
"""mysql's own error line, printed just before the failure line above."""


def failed_updates(lines: Sequence[str]) -> dict[str, str]:
    """The file names the importer said it failed to apply, each with mysql's error line.

    Base names, as `applied_updates()` reads them. The error is the last
    `ERROR nnnn (state) ...` line before the failure line, `""` when there is none.
    """
    failed: dict[str, str] = {}
    error = ""
    for line in lines:
        plain = line.strip()
        if _MYSQL_ERROR_LINE.match(plain):
            error = plain
            continue
        match = _FAILED_UPDATE.search(plain)
        if match:
            failed[PurePosixPath(match.group(1)).name] = error
            error = ""
    return failed


class LedgerReader(Protocol):
    """The read half of the SQL seam, as `DockerSql.query()` is: one SELECT, tab-separated rows."""

    def query(self, db: Db, statement: str) -> str: ...


Ledger = Mapping[Db, frozenset[str]]
"""Per database, which of the asked-about file names its `updates` table holds."""


def read_ledger(sql: LedgerReader, plan: ModuleSqlPlan) -> Ledger | None:
    """Which of `plan`'s db-import files each database's `updates` table holds; None if unread.

    The database's own record, asked after a run (T214): the importer applies a
    file and then writes its row, so a row is the one proof a file is in the
    database. Read only -- `module_sql_plan()` says why this app writes nothing
    there. The rows are keyed by base name, as upstream ledgers them
    (`mod-npc-beastmaster.json` notes `updates.name: beastmaster_tames.sql`).

    None when any database could not be asked: a report must then claim nothing
    the database was not asked about.
    """
    wanted: dict[Db, set[str]] = {}
    for entry in plan.files:
        name = PurePosixPath(entry.path).name
        if entry.route == "db-import" and entry.module not in plan.withheld and "*" not in name:
            wanted.setdefault(entry.db, set()).add(name)
    ledger: dict[Db, frozenset[str]] = {}
    for db, names in sorted(wanted.items()):
        quoted = ", ".join(
            "'" + n.replace("\\", "\\\\").replace("'", "''") + "'" for n in sorted(names)
        )
        try:
            rows = sql.query(db, f"SELECT name FROM updates WHERE name IN ({quoted})")
        except Exception as exc:  # noqa: BLE001 - an unread ledger is reported, not raised
            logger.warning(f"could not read the {db} database's updates ledger: {exc}")
            return None
        ledger[db] = frozenset(line.strip() for line in rows.splitlines() if line.strip())
    return ledger


def module_sql_report(
    plan: ModuleSqlPlan,
    *,
    service: str,
    applied: frozenset[str],
    refusal: str = "",
    failed: Mapping[str, str] | None = None,
    ledger: Ledger | None = None,
    ran: bool = True,
) -> tuple[str, ...]:
    """One sentence per SQL file: what this press did with it, and what it did not.

    The report T78 owes. Three verdicts were asked for and there are five, and
    the two that were added are the two that would otherwise have been lies:

    * a db-import file the importer did not name is not "applied" (nothing ran)
      and not "refused" (nothing complained) -- it is a file already in the
      updater's own ledger, which is what every press after the first looks
      like;
    * a db-import file inside a WITHHELD module was not offered to the updater
      at all, so no verdict of this run belongs to it.

    **The withheld module's sentence names the file that cost it.** It used to
    say "this app runs that folder's SQL itself", which is true of ARAC -- whose
    one SQL step IS the direct one -- and false of every module with more than
    one. The 2026-09-17 gate read that sentence over `mod-city-bots`, where the
    app runs one of four SQL groups; saying which file is what makes it true of
    a mixed module, and it is the sentence a user needs to act on.

    **Nothing here says a direct file was applied**, and that is the whole
    discipline of this function rather than a nicety. This app keeps no record
    that a direct file reached a database -- exactly the gap T78 is about -- so
    the only honest report of one is which route owns it, plus the date of this
    app's own claim where there is one. See `ModuleSqlFile.installed_on`.

    `refusal` is the updater's words, empty when it exited 0. It is no longer
    printed against each file (T214): PR 305's live check read the whole
    sentence on every file applied on an earlier day. Instead:

    * a file in `failed` (the importer's own "Applying of file ... failed!")
      is `failed`, with mysql's error line;
    * with the database's `updates` `ledger` read, a file is `applied` only if
      the importer named it AND the ledger holds it, `already applied` if the
      ledger holds it and this run did not name it, and `not applied`
      otherwise -- the order the files were listed in decides nothing;
    * with no ledger, nothing is said to be in the database: a file the
      importer named is what it "reported", and a file it did not name after it
      stopped is `not known`. Only a run that finished may still read an
      unnamed file as already ledgered, because the updater applies every
      pending file before it says it is up to date.

    `ran` is whether the importer printed anything, so a run refused before it
    started says so rather than "stopped before it got to this file".
    """
    failures = failed or {}
    lines: list[str] = []
    for name in plan.withheld:
        blocking = _blocking_files(plan, name)
        what = _and_list(blocking) if blocking else "that folder's SQL"
        lines.append(
            f"{name}: not given to {service} -- this app runs {what} itself, and "
            f"the updater refuses a file it holds no ledger row for."
        )
    for name in plan.unmanifested:
        lines.append(
            f"{name}: given to {service} -- this app has no manifest for it and runs none of "
            f"its SQL, so the updater is its only route."
        )
    for entry in plan.files:
        where = f"sql {entry.path} -> {entry.db}"
        if entry.route == "direct":
            # NEVER "applied". This app keeps no record that a direct file
            # reached a database -- that absence IS T78 -- and the claim it does
            # keep is written before the SQL runs (`install()`, apply.py:1366
            # ahead of :1386), so an install whose `_run_sql()` raised leaves a
            # clone and a claim behind with nothing in the world database. What
            # is known is the route and, if this app made the clone, the date it
            # installed the module; the sentence says exactly those two.
            when = "at install" if entry.when == "install" else f"on {entry.when}"
            on = f" (module installed here on {entry.installed_on})" if entry.installed_on else ""
            lines.append(
                f"{where}: not handed to the updater: this app applies it itself {when}{on}"
            )
        elif entry.module in plan.withheld:
            # The module went nowhere, so neither did this file. Reporting it as
            # already-ledgered would be the T78 defect upside down: a promise
            # that a file is in the database because nothing complained about a
            # run it was never part of.
            lines.append(
                f"{where}: not applied: {entry.module} was not given to {service}, so the "
                f"updater was not offered this file either"
            )
        else:
            verdict = _db_import_verdict(entry, service, applied, refusal, failures, ledger, ran)
            lines.append(f"{where}: {verdict}")
    return tuple(lines)


def _db_import_verdict(
    entry: ModuleSqlFile,
    service: str,
    applied: frozenset[str],
    refusal: str,
    failed: Mapping[str, str],
    ledger: Ledger | None,
    ran: bool,
) -> str:
    """What one db-import file of a module given to the updater came to (`module_sql_report()`)."""
    name = PurePosixPath(entry.path).name
    if "*" in name:
        return "nothing to apply: no file here matches it"
    if name in failed:
        return f"failed: {failed[name] or 'what the importer said is under Details'}"
    named = name in applied
    if ledger is not None:
        held = name in ledger.get(entry.db, frozenset())
        if held:
            return "applied" if named else "already applied"
        if named:
            return f"not applied: {service} started it, and the database has no record of it"
        if not refusal:
            return f"not applied: {service} did not apply it, and the database has no record of it"
        if not ran:
            return f"not applied: {service} did not run"
        return f"not applied: {service} stopped before it got to this file"
    if named:
        return f"{service} reported applying it; its updates ledger could not be read to confirm"
    if not refusal:
        return (
            f"not applied now: {service} did not name it, which is what a file already in "
            f"its updates ledger looks like"
        )
    if not ran:
        return f"not applied: {service} did not run"
    return f"not known: {service} stopped, and its updates ledger could not be read"


def _github_compare(slug: str, base: str, ref: str) -> upstream.Comparison | None:
    """`Applier`'s default compare (T150): GitHub's compare API, over verified HTTPS."""
    return upstream.compare(slug, base, ref, get=upstream.https_get)


def _github_compare_or_refused(
    slug: str, base: str, ref: str
) -> upstream.Comparison | upstream.Refused | None:
    """The Modules count's default compare (T148): `_github_compare`, saying a refusal apart."""
    return upstream.compare_or_refused(slug, base, ref, get=upstream.https_get)


def _github_newest_release(slug: str) -> upstream.Release | None:
    """`Applier`'s default release resolver: GitHub's releases API, over verified HTTPS."""
    return upstream.newest_release(slug, get=upstream.https_get)
