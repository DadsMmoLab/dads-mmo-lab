"""Wiring an install engine for the app: the per-game seams `catalog/` may not build itself.

`catalog/` must not import a `controller_*` package, and `repair.py` is what
knows the `acore_*` schema names that answer "does this install's database look
imported?". So the probe pair is assembled HERE and handed down — once, for
`main.py`'s Catalog tab, `ui/controller_view.py`'s Server tab and the CLI
harness alike. Before this module each of the first two hand-wrote the same
lambdas and the same fixed-password fallback, and the harness in
`catalog/installer.py` wrote a third copy behind a lazy import that broke the
layering rule it was under.

Also the CLI harness (`python -m yulon.install_wiring <game> [--server-dir]
[--client-dir]`), moved from `catalog/installer.py` for the same reason: it
must wire the probe, and it could not from inside `catalog/`.

No UI here (style-guide §3): this module knows entries, engines and seams. The
one thing that looks like UI, `_terminal_prompter`, is the harness's own stdio
and never reaches the GUI, which passes `ui/widgets/prompt.py` instead.
"""

from __future__ import annotations

import argparse
import dataclasses
import getpass
import logging
import sys
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from yulon import docker, module_moves, platform, server_build_presses, table_repair, wsl
from yulon import engine as engine_seam
from yulon.after_stop import TrueAfterStop, stop_took_effect
from yulon.catalog import script_built, upstream

# By name and not as the module. `import_gate_for()` below binds a local called
# `native` in a walrus (`entry.install.native`), and a module of the same name
# imported at the top of the file is exactly the kind of shadow that type-checks
# in one function and not in the other.
from yulon.catalog.catalog import (
    INSTALL_RECORD,
    CatalogEntry,
    DbPasswordUnknown,
    SingleEntry,
    load_catalog,
)
from yulon.catalog.families import azerothcore, trinitycore
from yulon.catalog.installer import (
    DEFAULT_INSTALLERS_ROOT,
    SUDO_PROMPT_PREFIX,
    InstallEngine,
    InstallerError,
    InstallOptions,
    InstallRun,
    WorldStoppedAfterReadyError,
    installer_for,
)
from yulon.catalog.native import (
    NOTHING_BUILT,
    PARKED_TAG_SUFFIX,
    REPAIR_FILES_LABEL,
    WSL_DISTRO_STOPPED_NOTE,
    CatalogPin,
    ComposeRepairRoute,
    ConfCheck,
    ConfRepaired,
    ConfRepairRoute,
    CorrectionRoute,
    KeptBuildRoute,
    LatestRoute,
    PutFoldersBackRoute,
    RewrittenHistory,
    Seams,
    SourceVersion,
    StagedInstaller,
    ale_playerbots_note,
    core_off_its_moved_pin_note,
    correction_phases,
    module_before_rebuild_note,
    module_order_note,
    moved_pin_confirmation,
    moved_pins,
    parked_build_note,
    put_the_folders_back_confirmation,
    put_the_folders_back_offered,
    read_state,
    return_to_pin_confirmation,
    rewritten_line,
    source_version,
    sources_still_off,
    tested_pins,
    update_to_latest_confirmation,
)
from yulon.catalog.snapshot import (
    BACKUPS_FOLDER,
    ROLLBACK_SAFETY_LABEL,
    SNAPSHOT_LABEL,
    CopyNotUsable,
    DatabaseSnapshot,
    PutBack,
    Snapshot,
    kept_copies_bytes,
    prune_older,
)
from yulon.log import configure, get_logger, use_utf8_streams
from yulon.said import with_details
from yulon.ui import lines

if TYPE_CHECKING:
    from yulon.apply import RootPassword
    from yulon.controller_wow_wotlk import maintenance as wotlk_maintenance

logger = get_logger(__name__)

DEFAULT_DB_ROOT_PASSWORD = "password"
"""acore-docker's default root password: what every fixed-password WotLK install shares with
backup, the console and every archived guide, and the fallback when an entry's plan has no
fixed value (moved from `controller_wow_wotlk.modules`, which re-exports it)."""


def fixed_db_password(entry: CatalogEntry) -> str:
    """The published password the app falls back to for `entry` when it knows no folder.

    A `generated` plan has no value, so the fallback is the published one (WotLK's
    `password`, which is also what an install made before generated passwords has).
    It is NOT "this install's password": a caller that holds a `server_dir` must ask
    `entry.install.db_password(server_dir)`, which reads the record a new install
    wrote or answers the published value for an old folder (T748).
    """
    return entry.install.password.value or DEFAULT_DB_ROOT_PASSWORD


def import_gate_for(
    entry: CatalogEntry,
    *,
    server_dir: Path | None = None,
    wsl_distro: str | None = None,
) -> tuple[docker.ImportProbe | None, docker.ResetUnfinished | None]:
    """The AzerothCore probe/reset pair for `entry`, or `(None, None)`.

    Only for a game that names a one-shot import service: `repair.import_state()`
    looks for the `acore_*` schemas by name, so attaching it to every entry told
    a healthy CMaNGOS install its databases were never imported and offered it
    the destructive Repair button (review, 2026-08-23). `import_service` is the
    same fact `repair_import()` refuses on, so the two agree by construction.

    Both seams, because neither answers the whole question alone: `DockerMysql`
    can list schemas without naming one to connect to, `DockerSql` reads inside
    them. Both bind to THIS entry's db container, never `docker_ctl.SPEC.db`.

    Two facts travel with them that a bare `(container, password)` pair loses.
    `schemas=entry.schema_map()` is what keeps a CMaNGOS install off
    AzerothCore's `acore_*` names — this function holds both the entry and the
    seam, so it is one of the few places that can say which schemas exist here.
    `wsl_distro` is the other half of that sentence: the schemas say WHICH
    databases, the distro says which daemon they are inside, and without it a
    WSL-resident server's `docker exec` goes to the Windows-local daemon that
    has never heard of `ac-database`. It defaults to None because the Catalog
    tab and the CLI install locally; the Server tab knows the distro of an
    existing install and passes it.

    With a `server_dir` the password is that folder's own (`db_password()`), so a
    new install's probe asks with the password its database was created with (T748).
    Without one, the published fallback is used: correct for an old folder and not
    for a new one, which is why the engine passes the folder and the Server tab
    passes its own (`ui/controller_view.py`). The folder's password is read when the
    database is first asked, not here. A game with no import service never reaches the line.

    `apply` and the two controller modules are imported inside the function on
    purpose: `controller_wow_wotlk.modules` imports THIS module at module scope
    for `DEFAULT_DB_ROOT_PASSWORD`, so naming its package up top would close the
    import graph on itself the first time anything in that package moves.
    """
    spec = entry.container_spec()
    import_service = spec.import_service
    if not import_service:
        return None, None

    from yulon.apply import DockerSql
    from yulon.controller_wow_wotlk import maintenance as wotlk_maintenance
    from yulon.controller_wow_wotlk import repair as wotlk_repair

    password: RootPassword
    if server_dir is None:
        password = fixed_db_password(entry)
    else:
        folder = server_dir

        def password() -> str:
            # The folder's own password (T748), read when the database is first asked, so a
            # tab built for a server inside a stopped WSL distro does not start it (T133).
            # `known_db_password()`: the file, else the `.env` line a new install was given,
            # else a refusal in player words (T785) -- never the published default.
            try:
                return entry.install.known_db_password(folder)
            except DbPasswordUnknown as exc:
                raise _PasswordUnknown(str(exc)) from exc

    # `client=` on BOTH. This function is entry-driven -- it builds the import
    # gate for whichever game is being installed, not for WotLK -- so an
    # unbound seam here falls back to `mysql` on the three CMaNGOS games, which
    # run MariaDB and ship no such binary, whenever the container cannot be
    # probed. Found by an audit of every construction site after the same
    # defect had been fixed in the controller packages and then again in the UI
    # (review, 2026-09-03).
    client = native.db.client if (native := entry.install.native) is not None else None
    sql = DockerSql(
        spec.db, password, schemas=entry.schema_map(), wsl_distro=wsl_distro, client=client
    )
    mysql = wotlk_maintenance.DockerMysql(spec.db, password, wsl_distro=wsl_distro, client=client)
    bootstrap = None if native is None or native.azerothcore is None else native.azerothcore
    names = entry.databases

    def probe() -> docker.ImportState:
        try:
            state = wotlk_repair.import_state(
                sql, mysql, lambda: docker.health(spec.db, wsl_distro=wsl_distro)
            )
        except _PasswordUnknown as exc:
            return docker.ImportState("unreadable", str(exc))
        if bootstrap is None or not bootstrap.world_bootstrap_service:
            return state
        if state.state != "partial" or server_dir is None:
            return state
        # T812 live-proof D3: the CoA world bootstrap fills `acore_world` from
        # the baseline BEFORE the import has created `acore_auth` and
        # `acore_characters`, which the generic probe reads as `partial` — and
        # `reset_unfinished()` then finds nothing to drop, so the import was
        # never run. Ask the two facts that make it the bootstrap's own work:
        # no import in this folder was ever started and not seen to finish
        # (its record is what a world an import touched would leave), and the
        # schemas hold exactly the loaded world (`version` is the table that
        # script loads last). Everything else keeps the probe's answer,
        # including every game with no bootstrap and every world with the
        # import's own tables in it.
        try:
            if docker.one_shot_ended_marker(server_dir, import_service).is_file():
                return state
            loaded = wotlk_repair.only_the_world_was_loaded(
                sql,
                mysql,
                done_marker=azerothcore.AzerothCoreInstaller.WORLD_BOOTSTRAP_DONE_TABLE,
            )
        except Exception as exc:  # noqa: BLE001 - an unproven answer keeps the probe's
            logger.warning(f"could not tell whether only the world was loaded: {exc}")
            return state
        if not loaded:
            return state
        return docker.ImportState(
            "absent",
            f"{names.world} holds the base data this install loaded and "
            f"{names.auth}, {names.characters} hold no tables, so the import never ran",
        )

    def reset(*, everything: bool = False, seeded: bool = False) -> tuple[str, ...]:
        try:
            return wotlk_repair.reset_unfinished(sql, mysql, everything=everything, seeded=seeded)
        except _PasswordUnknown as exc:
            raise InstallerError(f"Nothing was dropped: {str(exc).rstrip('.')}.") from exc

    return probe, reset


class _PasswordUnknown(InstallerError):
    """A folder's import gate was asked, and that folder's password cannot be read (T748)."""


SNAPSHOT_LEASE_REASON = (
    "Yu'lon is copying or putting back this server's databases for an update to latest"
)
"""What a Backup or Restore of the same server is refused with while the update's copy runs."""


class _MaintenanceSnapshot:
    """`snapshot.DatabaseSnapshot` on the Maintenance tab's own dump and restore (T217).

    `catalog/` must not import a controller package, so the binding is made here,
    like the import probe's. Every call holds `docker.maintenance_lease()` for its
    whole length, so a Backup or Restore pressed on the same server meanwhile is
    refused instead of interleaving with it. `take()` and `put_back()` start the
    database alone when it is down (the update's stop leaves it up; a server that
    was stopped before the press has it down) and leave it running, since the
    recreate that follows needs it. The world and login servers are never started
    here, and `restore()` refuses while either runs.
    """

    def __init__(
        self, entry: CatalogEntry, *, wsl_distro: str | None, checks_damage: bool = False
    ) -> None:
        self.entry = entry
        self.wsl_distro = wsl_distro
        self.checks_damage = checks_damage
        """T839: a crashed MyISAM table is looked for and named (the CMaNGOS family only)."""

    def _mysql(self, server_dir: Path) -> wotlk_maintenance.DockerMysql:
        from yulon.controller_wow_wotlk import maintenance

        try:
            # Never the published default in place of an unknowable one (T748 round 4).
            password = self.entry.install.known_db_password(server_dir)
        except DbPasswordUnknown as exc:
            raise maintenance.MaintenanceError(str(exc)) from exc
        client = native.db.client if (native := self.entry.install.native) is not None else None
        return maintenance.DockerMysql(
            self.entry.container_spec().db, password, wsl_distro=self.wsl_distro, client=client
        )

    def _database_up(self, server_dir: Path) -> None:
        spec = self.entry.container_spec()
        if spec.db in set(docker.status(wsl_distro=self.wsl_distro)):
            return
        docker.start_database(
            spec,
            server_dir,
            because="nothing was copied or put back",
            wsl_distro=self.wsl_distro,
        )

    def take(self, server_dir: Path, databases: Sequence[str]) -> Snapshot:
        from yulon.controller_wow_wotlk import maintenance

        spec = self.entry.container_spec()
        try:
            with docker.maintenance_lease(server_dir, SNAPSHOT_LEASE_REASON):
                # T712: read with the copy, and written into it.
                record = maintenance.import_record_text(server_dir, spec.import_service)
                self._database_up(server_dir)
                report = maintenance.backup(
                    server_dir,
                    self._mysql(server_dir),
                    game=maintenance.game_of(self.entry),
                    only=tuple(databases),
                    label=SNAPSHOT_LABEL,
                    spec=spec,
                    core_databases=self.entry.core_databases(),
                    wsl_distro=self.wsl_distro,
                    # T712: carried in every file of the copy, so whoever restores it puts
                    # the unfinished-import record back as it was (`IMPORT_RECORD_LEAD`).
                    import_record=record,
                )
        except (
            maintenance.MaintenanceError,
            docker.DockerCommandError,
            docker.MaintenanceLeaseTaken,
            OSError,
        ) as exc:
            refused = InstallerError(str(exc))
            damaged = self._damaged_in_the_dump(exc, databases)
            if damaged:
                raise table_repair.mark_damaged(refused, damaged) from exc
            raise refused from exc
        return Snapshot(
            directory=report.directory,
            files=tuple(dump.path for dump in report.dumps),
            databases=report.databases,
            size_bytes=report.total_bytes,
        )

    def _damaged_in_the_dump(
        self, exc: Exception, databases: Sequence[str]
    ) -> tuple[table_repair.CrashedTable, ...]:
        """The crashed tables a failed dump named (T839); () off the CMaNGOS family."""
        if not self.checks_damage:
            return ()
        text = f"{exc}\n{getattr(exc, 'detail', '')}"
        return table_repair.damaged_in_dump(text, getattr(exc, "database", ""), databases)

    def damaged_tables(
        self, server_dir: Path, databases: Sequence[str]
    ) -> tuple[table_repair.CrashedTable, ...] | None:
        """Which MyISAM/Aria tables of `databases` are damaged, asked before the build (T839).

        Read-only and bounded (`table_repair.find_damaged()`). None -- not checked -- off the
        CMaNGOS family, when the database is not running (it is not started for this), and
        when the check could not run: the copy's own failure is still the backstop then.
        """
        from yulon.controller_wow_wotlk import maintenance

        if not self.checks_damage:
            return None
        spec = self.entry.container_spec()
        try:
            if spec.db not in set(docker.status(wsl_distro=self.wsl_distro)):
                logger.info(f"{spec.db} is not running; the copy checks for a damaged table")
                return None
            mysql = self._mysql(server_dir)
            return table_repair.find_damaged(mysql.query, databases)
        except (maintenance.MaintenanceError, docker.DockerCommandError, OSError) as exc:
            detail = getattr(exc, "detail", "")
            names = ", ".join(databases)
            logger.warning(f"could not check {names} for a damaged table: {exc} {detail}")
            return None

    def put_back(self, server_dir: Path, snapshot: Snapshot) -> PutBack:
        from yulon.controller_wow_wotlk import maintenance

        spec = self.entry.container_spec()
        restored: list[str] = []
        safety: list[Path] = []
        try:
            # Every file is checked before anything is dropped or loaded: a copy
            # cut short, or one holding no table list, drops nothing (cold review
            # of 23361ca3, the lead's decision of 2026-10-04).
            holds: dict[Path, dict[str, tuple[str, ...]]] = {}
            for path in snapshot.files:
                try:
                    holds[path] = maintenance.tables_in_copy(path)
                except maintenance.MaintenanceError as exc:
                    raise CopyNotUsable(
                        f"the copy {path} is not complete ({exc}), so nothing was dropped or "
                        "put back"
                    ) from exc
            with docker.maintenance_lease(server_dir, SNAPSHOT_LEASE_REASON):
                self._database_up(server_dir)
                mysql = self._mysql(server_dir)
                for path in snapshot.files:
                    game = maintenance.game_of(self.entry)
                    plan = maintenance.plan_restore(
                        path, server_dir, game=game, spec=spec, wsl_distro=self.wsl_distro
                    )
                    if plan.refusals:
                        raise maintenance.MaintenanceError(" ".join(plan.refusals))
                    # The copy is this server's own, taken moments ago by `take()`, so
                    # one a Yu'lon older than the game record wrote needs no question
                    # (T603). A copy that records ANOTHER game is already a refusal above.
                    plan = plan.with_unlabeled_accepted()
                    # A replacement, not the Maintenance tab's merge: the tables
                    # the copy does not hold -- made by the new build or by its
                    # database updates -- are dropped before the copy loads.
                    tables = holds[path]
                    report = maintenance.restore(
                        plan,
                        mysql,
                        game=game,
                        confirm=plan.token,
                        spec=spec,
                        core_databases=self.entry.core_databases(),
                        wsl_distro=self.wsl_distro,
                        safety_label=ROLLBACK_SAFETY_LABEL,
                        before_load=partial(_drop_what_the_copy_lacks, mysql, tables),
                        # T712 round 3: "no import record" is applied by the last file only.
                        last_of_a_copy=path == snapshot.files[-1],
                    )
                    restored.extend(report.databases)
                    safety.extend(report.safety_backup)
        except (
            maintenance.MaintenanceError,
            docker.DockerCommandError,
            docker.MaintenanceLeaseTaken,
            OSError,
        ) as exc:
            done = f" ({', '.join(restored)} went back before that)" if restored else ""
            raise InstallerError(f"{exc}{done}") from exc
        return PutBack(restored=tuple(restored), safety=tuple(safety))

    def prune(self, server_dir: Path, snapshot: Snapshot) -> tuple[Path, ...]:
        return prune_older(snapshot.directory, snapshot.files)


def _drop_what_the_copy_lacks(
    mysql: wotlk_maintenance.SchemaMysql, tables: Mapping[str, Sequence[str]]
) -> None:
    """`restore()`'s `before_load` for the update copy: each database loses what the copy lacks."""
    from yulon.controller_wow_wotlk import maintenance

    for database, keep in tables.items():
        maintenance.drop_tables_not_in(mysql, database, keep)


def database_snapshot_for(
    entry: CatalogEntry, *, wsl_distro: str | None = None
) -> DatabaseSnapshot | None:
    """The update route's database copy for `entry` (T217), or None for an entry with no engine.

    Built for every entry with a native block: whether a copy is taken is the
    family's answer (`databases_a_new_build_changes()`), asked by the engine, so an
    entry whose new build changes nothing never calls it.
    """
    if entry.install.native is None:
        return None
    # T839: the CMaNGOS family keeps MyISAM tables a crash can mark, and offers T822's
    # Repair press; every other family's copy is what it was.
    return _MaintenanceSnapshot(
        entry, wsl_distro=wsl_distro, checks_damage=entry.install.native.family == "cmangos"
    )


def single_installer_for_app(
    entry: SingleEntry,
    *,
    platform_id: Callable[[], str] = platform.detect,
    installers_root: Path = DEFAULT_INSTALLERS_ROOT,
) -> InstallRun:
    """The engine the app drives for a single server (`catalog.SingleEntry`), by its runtime.

    No import gate and no database snapshot to wire: a server of this kind has no
    database container, no import and no update route. One factory nonetheless, so
    the Catalog tile and this harness build the engine the same way: the container
    engine for a `native` install, the host-program one for a `process` install, and
    the published-images one for a `stack` install.
    """
    if entry.install.process is not None:
        from yulon.catalog.process_install import ProcessInstaller, ProcessSeams

        return ProcessInstaller(
            entry, installers_root=installers_root, seams=ProcessSeams(platform_id=platform_id)
        )
    if entry.install.stack is not None:
        from yulon.catalog.stack_install import StackInstaller, StackSeams

        return StackInstaller(
            entry, installers_root=installers_root, seams=StackSeams(platform_id=platform_id)
        )
    from yulon.catalog.single_install import SingleInstaller, SingleSeams

    return SingleInstaller(
        entry, installers_root=installers_root, seams=SingleSeams(platform_id=platform_id)
    )


def installer_for_app(
    entry: CatalogEntry,
    *,
    platform_id: Callable[[], str] = platform.detect,
    installers_root: Path = DEFAULT_INSTALLERS_ROOT,
    wsl_distro: str | None = None,
) -> InstallEngine:
    """The engine the app drives for `entry`: `installer_for()` plus this game's import gate.

    `wsl_distro` is for an EXISTING install that lives inside a distro -- the
    Modules tab's Rebuild and Update to latest (T125) -- and builds the engine on
    `Seams.in_wsl()`, whose every docker and git question goes to that distro's
    Docker. An install never passes one: it creates the server on whatever
    daemon this process reaches, and Yu'lon does not install into a distro
    (`pyplan/wsl-resident-servers.md` §7).
    """
    copy = database_snapshot_for(entry, wsl_distro=wsl_distro)
    modules = importer_modules_for(entry)

    def folder_gate(
        server_dir: Path,
    ) -> tuple[docker.ImportProbe | None, docker.ResetUnfinished | None]:
        # The engine asks with the folder it is working on, so the password is that folder's
        # (T748). There is no engine-wide pair: one with no folder could only ask with the
        # published `password`, which a new install does not have (T785).
        return import_gate_for(entry, server_dir=server_dir, wsl_distro=wsl_distro)

    if wsl_distro is None:
        return installer_for(
            entry,
            platform_id=platform_id,
            installers_root=installers_root,
            database_snapshot=copy,
            importer_modules=modules,
            import_gate=folder_gate,
        )
    return installer_for(
        entry,
        installers_root=installers_root,
        seams=Seams.in_wsl(wsl_distro),
        database_snapshot=copy,
        importer_modules=modules,
        import_gate=folder_gate,
    )


def importer_modules_for(entry: CatalogEntry) -> Callable[[Path], str] | None:
    """Which modules a Rebuild's importer may update, for `entry` (T706); None = no importer.

    The Modules tab's own split (`controller_wow_wotlk.modules.importer_modules()`),
    read off the folder when the Rebuild runs, under the game's own manifests
    (`user_game` is the entry, as the Modules tab binds it). Imported inside the
    function for `import_gate_for()`'s reason.
    """
    if not entry.container_spec().import_service:
        return None

    def allowed(server_dir: Path) -> str:
        from yulon.controller_wow_wotlk import modules as wotlk_modules

        return wotlk_modules.importer_modules(server_dir, user_game=entry.id)

    return allowed


def _refuse_unless_in_the_distro(server_dir: Path, wsl_distro: str) -> None:
    """The folder must be a WSL folder IN `wsl_distro`; refused before anything is read or run.

    `platform.wsl_linux_path_in()` keeps the distro the UNC path names and
    compares it with the one the install is remembered under, so a stale name
    cannot send a rebuild to the same Linux path in another distro (a clone of
    it, say). The image names come from the install's own record
    (`native.recorded_install_id()`), read only after this has passed.
    """
    try:
        inside = platform.wsl_linux_path_in(server_dir, wsl_distro)
    except platform.WslDistroMismatch as exc:
        raise InstallerError(str(exc)) from exc
    if inside is None:
        raise InstallerError(
            f"{server_dir} is not a folder inside the WSL distro {wsl_distro}, so there is no "
            "server there to rebuild. Nothing was started."
        )


def _in_the_distro(server_dir: Path, wsl_distro: str | None) -> bool:
    """`_refuse_unless_in_the_distro()` as a yes/no, for a READING, which must not raise."""
    if wsl_distro is None:
        return True
    try:
        _refuse_unless_in_the_distro(server_dir, wsl_distro)
    except InstallerError as exc:
        logger.warning(f"not reading {server_dir}: {exc}")
        return False
    return True


def _distro_down(wsl_distro: str | None) -> bool:
    """True unless WSL SAID this install's distro is running, so a READING must not touch it.

    `wsl.may_read()`, the tab's own rule (T133): WSL's listing, which starts
    nothing, where asking the folder (`\\\\wsl.localhost\\...`) or its Docker would
    boot the distro (`pyplan/wsl-resident-servers.md` §2). A listing that did
    not answer is no permission either (T133 review). A local install is never
    down here.
    """
    return not wsl.may_read(wsl_distro)


ModulePutBack = Callable[[tuple[str, ...]], str]
"""Put back the modules a failed build named; the sentences that say what was done (T557).

`apply.failed_build_put_back()`: over the Modules tab's own applier, so the
put-back goes through the same git seam the tab's Update did. This module
builds no Applier.
"""


def _settle(server_dir: Path) -> None:
    problem = module_moves.settle(server_dir)
    if problem:
        logger.warning(f"the build worked, but the module-update record was not settled: {problem}")


def with_module_moves(
    lines: Iterator[str],
    server_dir: Path,
    *,
    put_back: ModulePutBack | None,
    kept_settles: bool = True,
    note: ModuleNote | None = None,
    lag: str = "",
) -> Iterator[str]:
    """A build press's lines, passed through, with the module-update record kept true (T557).

    Every line goes to a `module_moves.BuildErrorScanner` on its way out: the
    stream, not the error's last words, which are 400 characters and often lose
    the path. Then, by how the press ended:

    - **it returned**: every clone on disk was just compiled, so no update is
      unbuilt any more (`module_moves.settle()`); so does a build that was KEPT
      after its world came up (`WorldStoppedAfterReadyError`), when
      `kept_settles`. **Not when the generator's return value is
      `native.NOTHING_BUILT` (T863)**: the Update that moved nothing and found
      every record current ends without a compile, and settling there would
      erase module moves nobody has built -- the very work the exit refused to
      skip;
    - **Stop** (a failure that IS the Stop taking effect: `after_stop.stop_took_effect()`):
      nothing changes. The cancel event is not asked (T592): a compile error that
      lands as Stop is pressed is still the compile error, and its module goes back;
    - **a failure the old build is not back from** (`TrueAfterStop`: a
      rollback that stopped half-way, the new build running): nothing
      changes either -- the sources must stay with the build the tags name;
    - **any other failure**: `put_back(named)` puts back the modules the
      errors named, and its sentences go after the failure's own words. The
      engine has already put the old images back, so the old build and the
      put-back sources agree again. Same exception, same type and detail.

    `put_back` None is the server's "Update to latest" route (T64): a module
    that fails there fails against a core that just moved, and that route puts
    the core back, so it only settles.

    `note` (T586) is asked, after any put-back, for one more sentence about the
    modules the errors named -- which press builds them, and in which order --
    on the same failures the put-back runs on; nothing when no module was named.
    `lag` (T645) is said INSTEAD when an error was inside mod-ale's Playerbots
    support (`BuildErrorScanner.ale_playerbots_failed`): there the cause is known,
    and "update mod-ale" is not the way out (`native.ale_playerbots_note()`).
    """
    scanner = module_moves.BuildErrorScanner()
    returned: object = None

    def scanned(through: Iterator[str]) -> Iterator[str]:
        """`through`'s lines, fed to the scanner; its return value is kept (T863)."""
        nonlocal returned
        while True:
            try:
                line = next(through)
            except StopIteration as done:
                returned = done.value
                return
            scanner.feed(line)
            yield line

    try:
        yield from scanned(lines)
    except WorldStoppedAfterReadyError:
        if kept_settles:
            _settle(server_dir)
        raise
    except InstallerError as exc:
        if stop_took_effect(exc) or isinstance(exc, TrueAfterStop):
            raise
        said = ""
        if put_back is not None:
            try:
                said = put_back(scanner.named)
            except Exception as failure:  # noqa: BLE001 - never hide the build's own failure
                logger.warning(
                    f"could not put the named modules back after a failed build: {failure}"
                )
                said = ""
        noted = ""
        if lag and scanner.ale_playerbots_failed:
            noted = lag
        elif note is not None and scanner.named:
            try:
                noted = note(scanner.named)
            except Exception as failure:  # noqa: BLE001 - never hide the build's own failure
                logger.warning(f"could not say what the failed module needs: {failure}")
        tail = " ".join(part for part in (said, noted) if part)
        if tail:
            exc.args = (f"{exc} {tail}",)
        raise
    finally:
        close = getattr(lines, "close", None)
        if close is not None:
            close()
    if returned is not NOTHING_BUILT:
        _settle(server_dir)


ModuleNote = Callable[[tuple[str, ...]], str]
"""What a failed build's named modules need next, as one sentence or `""` (T586)."""


def _catalog_pins(
    entry: CatalogEntry, server_dir: Path, wsl_distro: str | None
) -> tuple[CatalogPin, ...]:
    """The catalog's pins for the sources an update moves, with each checkout's HEAD (T588).

    `()` where the entry has no "Update the server to latest…" (so no return
    press either), or where reading the folder would boot a stopped distro.
    """
    block = entry.install.native
    if block is None or not block.update_to_latest:
        return ()
    if not _in_the_distro(server_dir, wsl_distro) or _distro_down(wsl_distro):
        return ()
    return tested_pins(server_dir, installer_for(entry).sources_that_move())


def _core_note(entry: CatalogEntry, server_dir: Path, wsl_distro: str | None) -> ModuleNote:
    """A Rebuild's T586 note: the modules failed while the server is off a pin that moved."""

    def note(named: tuple[str, ...]) -> str:
        pins = _catalog_pins(entry, server_dir, wsl_distro)
        if not pins:
            return ""
        moved = moved_pins(read_state(server_dir, valid=()), pins)
        return core_off_its_moved_pin_note(moved, named) if moved else ""

    return note


def rebuild_note_for_app(
    entry: CatalogEntry, server_dir: Path, *, wsl_distro: str | None = None
) -> Callable[[], str]:
    """The note the Rebuild question carries before the compile, or "" for none (T795).

    Said when the core is off a pin that moved AND a module went in or was updated since
    the last build: the compile that follows is the one T586 failed in. Files only
    (`.git/HEAD` and the module records), no git run, and a server inside a WSL distro that
    is stopped is not read. A heuristic: the build is never refused for it.
    """

    def note() -> str:
        pins = _catalog_pins(entry, server_dir, wsl_distro)
        if not pins:
            return ""
        moved = moved_pins(read_state(server_dir, valid=()), pins)
        if not moved:
            return ""
        # Local: the module engine is not otherwise needed here (it is a type-only import above).
        from yulon.apply import rebuilds_owed_now  # noqa: PLC0415

        owed = rebuilds_owed_now(server_dir)
        named = tuple(sorted({key.partition("/")[2] for key in owed} - {""}))
        return module_before_rebuild_note(moved, named) if named else ""

    return note


RebuildSource = Callable[[threading.Event | None], Iterator[str]]
"""What a controller tab drives to rebuild its install: cancel in, lines out.

Deliberately not the `InstallEngine` itself. The tab holds a server dir and a
distro and nothing else; handing it an engine would make it responsible for
`InstallOptions`, for the factory and for the WSL question below, none of which
is a view's business (style-guide §3).
"""


def rebuild_for_app(
    entry: CatalogEntry,
    server_dir: Path,
    *,
    wsl_distro: str | None = None,
    put_back: ModulePutBack | None = None,
) -> RebuildSource:
    """The rebuild a controller tab presses, wired for the install at `server_dir`.

    `put_back` (T557) is what a failed build does with the modules its errors
    name (`with_module_moves()`); None puts nothing back and only settles.

    The engine is built PER PRESS, inside the generator, not here. Building it
    eagerly would run `import_gate_for()` and construct four seams for every tab
    the app opens, for a button most of them will never be pressed; building it
    on the press also means a rebuild after a Docker reinstall gets a fresh
    engine rather than one bound at startup.

    **A server living inside a WSL distro is rebuilt THERE (T125).** Until
    T125 this refused, and the refusal was right for the seams it had: they
    addressed the local daemon, so a rebuild would have compiled on Windows'
    own Docker and left the distro's server running the build it already had.
    `installer_for_app(wsl_distro=)` now builds the engine on
    `Seams.in_wsl()`, which addresses the distro's Docker for every docker and
    git question. Its images are named after the install id the folder's
    record carries (`native.recorded_install_id()`), after the folder is
    checked to be in that distro at all (`_refuse_unless_in_the_distro()`).
    """

    def rebuild(cancel: threading.Event | None = None) -> Iterator[str]:
        if wsl_distro is not None:
            _refuse_unless_in_the_distro(server_dir, wsl_distro)
        engine = installer_for_app(entry, wsl_distro=wsl_distro)
        # T170: this press compiles a server whose images are gone, without a
        # rollback -- its confirmation says so (`native.no_rollback_confirmation()`).
        yield from with_module_moves(
            engine.rebuild(
                InstallOptions(server_dir=server_dir), cancel=cancel, missing_images_ok=True
            ),
            server_dir,
            put_back=put_back,
            note=_core_note(entry, server_dir, wsl_distro),
            lag=ale_playerbots_note(server_build_presses.REBUILD),
        )

    return rebuild


class ScriptBuiltRebuild(NamedTuple):
    """T804's second Rebuild route: the question's gate and the press it runs on Yes."""

    applies: Callable[[], bool]
    """Cheap and file-only (the GUI thread asks it): may this folder be a script-built server?"""
    source: RebuildSource
    """`script_built.rebuild_as_built()`, which checks every rule again before it compiles."""


SCRIPT_BUILT_ENTRY_ID = "wow-wotlk"


def script_built_rebuild_for_app(
    entry: CatalogEntry,
    server_dir: Path,
    *,
    wsl_distro: str | None = None,
) -> ScriptBuiltRebuild | None:
    """ "Rebuild it the way it was built" for a WotLK server the old script built in WSL (T804).

    None unless the tab's server lives in a WSL distro and the entry is WotLK: the only
    place that script ran. `applies()` is the cheap file half (`script_built.looks_script_built()`)
    and never reads a distro WSL did not say is running (`_distro_down()`, T133); the press
    runs all of `script_built.check()` on its worker before anything is compiled.
    """
    if wsl_distro is None or entry.id != SCRIPT_BUILT_ENTRY_ID:
        return None
    distro = wsl_distro

    def applies() -> bool:
        if not _in_the_distro(server_dir, distro) or _distro_down(distro):
            return False
        return script_built.looks_script_built(server_dir)

    def source(cancel: threading.Event | None = None) -> Iterator[str]:
        return script_built.rebuild_as_built(server_dir, distro, cancel)

    return ScriptBuiltRebuild(applies, source)


def repair_database_for_app(
    entry: CatalogEntry,
    server_dir: Path,
    *,
    wsl_distro: str | None = None,
) -> RebuildSource | None:
    """T377's Repair for a server whose database Docker no longer has, or None where none.

    Every native install: the press is the install's own database stages run
    again (`StagedInstaller.repair_database()`), which every family has. A server
    inside a WSL distro is repaired there, on `rebuild_for_app()`'s terms -- the
    folder checked to be in that distro, the engine on `Seams.in_wsl()`. The
    engine is built per press, for `rebuild_for_app()`'s reason.
    """
    if entry.install.native is None:
        return None

    def repair(cancel: threading.Event | None = None) -> Iterator[str]:
        if wsl_distro is not None:
            _refuse_unless_in_the_distro(server_dir, wsl_distro)
        engine = installer_for_app(entry, wsl_distro=wsl_distro)
        if not isinstance(engine, StagedInstaller):
            raise InstallerError(
                f"{entry.name} has no way to make its database again here. Nothing was started."
            )
        yield from engine.repair_database(InstallOptions(server_dir=server_dir), cancel=cancel)

    return repair


def rebuild_refusal_for_app(
    entry: CatalogEntry,
    server_dir: Path,
    *,
    wsl_distro: str | None = None,
    engine: Callable[[], InstallEngine] | None = None,
) -> Callable[[], str | None]:
    """What the Rebuild press would refuse before compiling, asked before its question (T217).

    `StagedInstaller.rebuild_refusal_before_asking()`, on an engine built per
    ask (`engine`, for a test's seams; else `installer_for(entry)`). A server
    inside a WSL distro answers None: reading its checkout from Windows goes
    through `\\\\wsl.localhost`, and the press still makes its own check there.
    """

    def ask() -> str | None:
        if wsl_distro is not None:
            return None
        made = engine() if engine is not None else installer_for(entry)
        if not isinstance(made, StagedInstaller):
            return None
        return made.rebuild_refusal_before_asking(server_dir)

    return ask


def update_to_latest_for_app(
    entry: CatalogEntry,
    server_dir: Path,
    *,
    wsl_distro: str | None = None,
) -> LatestRoute | None:
    """The "Update the server to latest…" control for this install, or None when it has none.

    Two reasons to answer None, and they are different facts — `controller_view.
    _updates_route()`'s division, applied to T64's control:

    * **The entry does not offer it.** `install.native.update_to_latest`, read
      off the catalog rather than off an id, so an entry that gains the flag
      gains the control with no code change here. An entry with no `native`
      block at all has no engine either and is the same answer.

    A server inside a WSL distro is offered it too since T125, on the engine
    `installer_for_app(wsl_distro=)` builds there. Its two READINGS --
    `source_version` on every tab reload, `upstream_news` once a day -- answer
    "nothing to say" while the distro is stopped rather than read the folder
    or ask its git, either of which would boot it (wsl-resident-servers §2).

    The engine is built inside each callable, per press, for `rebuild_for_app()`'s
    reason — except `source_version`, which is called on every tab reload and
    therefore builds nothing at all: it reads one small JSON file. `valid=()` is
    what says so, and `catalog.native._parse_state()` documents it as "the caller is not
    asking about stages", which this one is not.
    """
    block = entry.install.native
    if block is None or not block.update_to_latest:
        return None
    options = InstallOptions(server_dir=server_dir)
    moving = installer_for(entry).sources_that_move()
    # The repository the dialog names. The FIRST source that moves is the core
    # in every shipped entry, and it is the one whose sha a user would paste
    # into an issue. Read through the engine rather than as `sources[0]` so the
    # dialog can never name a database repository this press does not touch.
    repo = moving[0].repo if moving else entry.emulator.sources[0].repo

    # T126: a release on history upstream rewrote moves only when the question
    # the player answered said so. What the question said is kept here, between
    # `confirmation()` and `press()`, and a press that met a divergence the
    # question did not describe (the day's count was stale or missing) is
    # remembered, so the next question carries its line.
    acknowledged: dict[str, str] = {}
    met: dict[str, str] = {}

    def rewritten() -> dict[str, str]:
        # A file read, no network and no engine: this runs on the GUI thread,
        # inside the press, before the question is shown.
        keys = [(source.repo, source.follow) for source in moving]
        rows = upstream.read_cached(server_dir, keys, upstream.now_unix()).values()
        found = {
            row.repo: rewritten_line(row.repo, row.release, row.rewritten)
            for row in rows
            if row.rewritten and row.release
        }
        return {**found, **met}

    def kept_copies() -> int:
        # T646: a directory listing in the server folder; callers read it only where the
        # folder may be read (this distro, not stopped), like the upstream cache.
        return kept_copies_bytes(server_dir / BACKUPS_FOLDER)

    def confirmation() -> str:
        # §2: the cache lives in the server folder, and reading a WSL folder
        # starts its distro -- for a question the player may cancel. The folder
        # is checked to be in THIS distro before anything else, and a stopped
        # distro is asked only through WSL's own listing. What an earlier press
        # met (`met`) is in memory and still named; a divergence nobody could
        # read now is refused by the press before anything moves (T126) and
        # named the next time.
        # (A folder in another distro is not read either; the press refuses it.)
        elsewhere = not _in_the_distro(server_dir, wsl_distro)
        stopped = not elsewhere and _distro_down(wsl_distro)
        said = dict(met) if (elsewhere or stopped) else rewritten()
        acknowledged.clear()
        acknowledged.update(said)
        # T217: the databases the press copies, asked of the family (no git, no docker).
        family = installer_for(entry)
        copied = family.snapshot_databases() if isinstance(family, StagedInstaller) else ()
        not_copied = family.snapshot_left_out() if isinstance(family, StagedInstaller) else ()
        text = update_to_latest_confirmation(
            entry,
            server_dir,
            repo,
            tuple(said.values()),
            copied=copied,
            not_copied=not_copied,
            kept_bytes=0 if (elsewhere or stopped) else kept_copies(),
        )
        return f"{text}\n\n{WSL_DISTRO_STOPPED_NOTE}" if stopped else text

    def engine() -> InstallEngine:
        if wsl_distro is not None:
            _refuse_unless_in_the_distro(server_dir, wsl_distro)
        return installer_for_app(entry, wsl_distro=wsl_distro)

    def press(cancel: threading.Event | None = None) -> Iterator[str]:
        try:
            # T557: a finished update compiled every module clone, so the record
            # settles; a failure here never puts a module back (`with_module_moves()`).
            yield from with_module_moves(
                engine().update_to_latest(
                    options, cancel=cancel, rewritten_ok=frozenset(acknowledged)
                ),
                server_dir,
                put_back=None,
                kept_settles=False,
                note=partial(module_order_note, press=server_build_presses.UPDATE_TO_LATEST),
                lag=ale_playerbots_note(server_build_presses.UPDATE_TO_LATEST),
            )
        except RewrittenHistory as exc:
            met[exc.repo] = exc.line
            raise
        met.clear()

    def to_pin(cancel: threading.Event | None = None) -> Iterator[str]:
        yield from with_module_moves(
            engine().update_to_latest(options, to_pin=True, cancel=cancel),
            server_dir,
            put_back=None,
            kept_settles=False,
            note=partial(module_order_note, press=server_build_presses.RETURN_TO_PIN),
            lag=ale_playerbots_note(server_build_presses.RETURN_TO_PIN),
        )

    def pins() -> tuple[CatalogPin, ...]:
        # T588: `.git/HEAD` per moving source, no git run, from `moving` as read
        # when the route was built. Only ever asked after the distro check.
        return tested_pins(server_dir, moving)

    def version() -> SourceVersion:
        if not _in_the_distro(server_dir, wsl_distro) or _distro_down(wsl_distro):
            return SourceVersion(line="", past_the_pin=False)
        return source_version(
            read_state(server_dir, valid=()), sources_still_off(server_dir), pins()
        )

    def pin_confirmation() -> str:
        # T588: the question names the move the version line offered, from the same
        # two readings; a folder this must not read gets the question it always had.
        if _in_the_distro(server_dir, wsl_distro) and not _distro_down(wsl_distro):
            kept = kept_copies()
            moved = moved_pins(read_state(server_dir, valid=()), pins())
            if moved:
                return moved_pin_confirmation(entry, server_dir, moved, kept)
            return return_to_pin_confirmation(entry, server_dir, repo, kept)
        return return_to_pin_confirmation(entry, server_dir, repo)

    def news() -> upstream.UpstreamNews:
        # T124. Built per call like the presses: it is asked off the GUI thread
        # and at most once a day reaches past its cache. No import gate: it asks
        # nothing of the databases.
        if not _in_the_distro(server_dir, wsl_distro) or _distro_down(wsl_distro):
            # "Could not ask", which the tab shows as nothing: no cache read (a
            # read of the folder boots the distro as well) and no git.
            return upstream.UpstreamNews(checked_unix=upstream.now_unix(), sources=())
        if wsl_distro is None:
            found = installer_for(entry).upstream_news(options)
        else:
            found = installer_for(entry, seams=Seams.in_wsl(wsl_distro)).upstream_news(options)
        # T802: no install record = built by another launcher; the press refuses there.
        return dataclasses.replace(found, adopted=not (server_dir / INSTALL_RECORD).is_file())

    return LatestRoute(
        confirmation=confirmation,
        press=press,
        pin_confirmation=pin_confirmation,
        to_pin=to_pin,
        source_version=version,
        upstream_news=news,
    )


def put_the_folders_back_for_app(
    entry: CatalogEntry,
    server_dir: Path,
    *,
    wsl_distro: str | None = None,
    engine: Callable[[], InstallEngine] | None = None,
) -> PutFoldersBackRoute | None:
    """The "Put the folders back…" control for this install, or None where it has no engine (T786).

    Only a native install has the press (`StagedInstaller.put_the_folders_back()`); for any
    other entry the menu entry does not exist. `offered` is the engine's own reading
    (`put_the_folders_back_offered()`, files only), and a server inside a WSL distro that is
    stopped, or whose folder is in another distro, answers False rather than boot or read it.

    The engine is built per press (`engine`, for a test's seams; else `installer_for_app()`),
    for `rebuild_for_app()`'s reason. The press holds the server's reservation itself, so the
    tab takes none.
    """
    if entry.install.native is None:
        return None

    def offered() -> bool:
        if not _in_the_distro(server_dir, wsl_distro) or _distro_down(wsl_distro):
            return False
        return put_the_folders_back_offered(server_dir)

    def confirmation() -> str:
        return put_the_folders_back_confirmation(entry, server_dir)

    def press(cancel: threading.Event | None = None) -> Iterator[str]:
        if wsl_distro is not None:
            _refuse_unless_in_the_distro(server_dir, wsl_distro)
        made = engine() if engine is not None else installer_for_app(entry, wsl_distro=wsl_distro)
        if not isinstance(made, StagedInstaller):
            raise InstallerError(
                f"{entry.name} has no folders to put back here. Nothing was changed."
            )
        yield from made.put_the_folders_back(InstallOptions(server_dir=server_dir), cancel=cancel)

    return PutFoldersBackRoute(offered=offered, confirmation=confirmation, press=press)


ReextractPress = Callable[..., Iterator[str]]
"""`press(cancel=None, client_dir=None)`: the "Re-extract map data" run, its lines live (T179)."""


def reextract_for_app(
    entry: CatalogEntry,
    server_dir: Path,
    *,
    wsl_distro: str | None = None,
) -> ReextractPress | None:
    """T179 Task 6's "Re-extract map data" press for this install, or None when it has none.

    Offered where the entry's family extracts its map data through the TrinityCore
    engine's temporary client (`trinitycore.needs_reextract()` says when it is
    due). Not for a server inside a WSL distro: the extraction runs an install's
    containers, which `Seams.in_wsl()` refuses, and the movement-map job it
    restarts lives on this host's Docker. The engine is built per press, for
    `rebuild_for_app()`'s reason; `client_dir` None uses the client the map data
    was last made from.
    """
    native = entry.install.native
    if wsl_distro is not None or native is None or native.trinitycore is None:
        return None

    def press(
        cancel: threading.Event | None = None, client_dir: Path | None = None
    ) -> Iterator[str]:
        engine = installer_for_app(entry)
        if not isinstance(engine, trinitycore.TrinityCoreInstaller):
            raise InstallerError(
                f"{entry.name}'s install engine cannot extract map data again. That is a bug in "
                "this build. Nothing was started."
            )
        yield from engine.reextract(
            InstallOptions(server_dir=server_dir, client_dir=client_dir), cancel=cancel
        )

    return press


WorldReimportPress = Callable[..., Iterator[str]]
"""`press(cancel=None)`: the "Finish the world update" run, its lines live (T179)."""


def world_reimport_for_app(
    entry: CatalogEntry,
    server_dir: Path,
    *,
    wsl_distro: str | None = None,
) -> WorldReimportPress | None:
    """T179 Task 6's "Finish the world update" press for this install, or None when it has none.

    Offered where the entry's family is the TrinityCore engine, whose update
    route imports the world tables it changed and leaves a record when they did
    not all go in (`trinitycore.pending_world_reimport()` says when). A server in
    a WSL distro is offered it too: the press asks git, the database and the
    world server, all of which `Seams.in_wsl()` addresses to the distro.
    """
    native = entry.install.native
    if native is None or native.trinitycore is None:
        return None

    def press(cancel: threading.Event | None = None) -> Iterator[str]:
        if wsl_distro is not None:
            _refuse_unless_in_the_distro(server_dir, wsl_distro)
        engine = installer_for_app(entry, wsl_distro=wsl_distro)
        if not isinstance(engine, trinitycore.TrinityCoreInstaller):
            raise InstallerError(
                f"{entry.name}'s install engine cannot finish a world update. That is a bug in "
                "this build. Nothing was started."
            )
        yield from engine.finish_world_reimport(
            InstallOptions(server_dir=server_dir), cancel=cancel
        )

    return press


def repair_compose_for_app(
    entry: CatalogEntry,
    server_dir: Path,
    *,
    wsl_distro: str | None = None,
) -> ComposeRepairRoute | None:
    """T106's "Repair server files…" for this install, or None when it has none.

    Offered to the CMaNGOS family (TBC, Vanilla, Tortoise), since T170 to
    AzerothCore (WotLK), and since T179 to TrinityCore (Centurion), read off
    `install.native.family`. The CMaNGOS and TrinityCore installs keep the
    `docker-compose.yml` they were installed with: `rebuild_stages()`
    leaves generate-compose out on purpose, and Update-to-latest rewrites a
    compose file only for a source whose `dest` is the server dir
    (`app_written_paths()`), which is WotLK's alone. So WotLK's own file is
    still not offered a repair -- it follows the app on Update (the engine says
    `follows`), and its override is the Tuning tab's (T94/T101). What WotLK is
    offered is the repository's own file, untouched, which a failed Update's
    restore leaves in its place (`upstream`, T170): the one state its Update
    and Rebuild both refuse. A family added later is not offered it until
    somebody decides it should be. WotLK's Server tab shows the same button for
    a missing module conf too: that is `repair_confs_for_app()` (T137).

    None as well for a server inside a WSL distro, for `rebuild_for_app()`'s
    reason: the engine's seams address this host, so the folder it would render
    for is not the one the containers were made from.

    The engine is built per call, for `rebuild_for_app()`'s reason.
    """
    if wsl_distro is not None:
        return None
    block = entry.install.native
    if block is None or block.family not in ("cmangos", "azerothcore", "trinitycore"):
        return None
    options = InstallOptions(server_dir=server_dir)
    return ComposeRepairRoute(
        check=lambda: installer_for_app(entry).base_compose_check(options),
        repair=lambda: installer_for_app(entry).repair_base_compose(options),
    )


def kept_build_for_app(
    entry: CatalogEntry, server_dir: Path, *, wsl_distro: str | None = None
) -> KeptBuildRoute | None:
    """The Server tab's kept-build banner and "Remove kept build…" (T224, D3), or None.

    Every native install, since every rebuild can keep its build; None for a
    server inside a WSL distro, which keeps none in v1 (owner, D4) -- and whose
    record would be read through `\\wsl.localhost`, starting a stopped distro
    (T133). The check reads one file; the engine is built per press, for
    `rebuild_for_app()`'s reason.
    """
    if wsl_distro is not None or entry.install.native is None:
        return None
    options = InstallOptions(server_dir=server_dir)
    return KeptBuildRoute(
        check=lambda: parked_build_note(server_dir),
        remove=lambda: installer_for_app(entry).remove_kept_build(options),
        size=lambda: _kept_build_bytes(entry, server_dir, wsl_distro=wsl_distro),
    )


def _kept_build_bytes(
    entry: CatalogEntry, server_dir: Path, *, wsl_distro: str | None = None
) -> int | None:
    """What this install's kept `-parked` images take, up to (T864); None unknown. Never raises."""
    try:
        engine = installer_for_app(entry)
        if not isinstance(engine, StagedInstaller):
            return None
        names = [ref + PARKED_TAG_SUFFIX for ref in engine.image_refs_at(server_dir)]
        if not names:
            return None
        facts = docker.image_facts(names, wsl_distro=wsl_distro)
        if not facts:
            return None
        return sum(f.size for f in facts)
    except Exception as exc:  # noqa: BLE001 - a size must never fail a dialog
        logger.warning(f"kept build size is unknown ({exc})")
        return None


def repair_confs_for_app(
    entry: CatalogEntry, server_dir: Path, *, wsl_distro: str | None = None
) -> ConfRepairRoute | None:
    """T137's half of "Repair server files…" for this install, or None when it has none.

    Offered wherever the catalog names `confs_from_dist` -- WotLK's
    `playerbots.conf` today -- and nowhere else, read off the entry rather than
    an id. A server inside a WSL distro is served too, unlike T106's: this reads
    and writes two files in the server folder and asks no daemon, which is the
    reason the Bots tab's count and T94's WotLK reset serve it.

    But the CHECK waits for such a distro to run (review, round 2). The tab asks
    it when it is built, and reading `\\wsl.localhost\\<distro>\\…` starts a
    stopped distro (T133), so until WSL says the distro is running (`_distro_down()`,
    which a listing that did not answer does not satisfy) the check answers
    "nothing to offer" and the next Refresh asks again. The press
    is not gated: it is only offered after a check that read the disk, and it
    is the person asking for the write.
    """
    if not azerothcore.confs_from_dist(entry):
        return None

    def check() -> ConfCheck:
        if _distro_down(wsl_distro):
            return ConfCheck()
        return azerothcore.conf_check(entry, server_dir)

    def repair() -> ConfRepaired:
        # T568: the conf half of "Repair server files…" writes into the server folder like
        # the compose half does (a press of the engine), so it reserves the server too.
        engine = installer_for_app(entry, wsl_distro=wsl_distro)
        with engine.reserved(server_dir, REPAIR_FILES_LABEL):
            return azerothcore.repair_confs(entry, server_dir)

    return ConfRepairRoute(check=check, repair=repair)


def corrections_for_app(
    entry: CatalogEntry,
    server_dir: Path,
    *,
    wsl_distro: str | None = None,
) -> CorrectionRoute | None:
    """T129's "Apply database corrections…" for this install, or None when it has none.

    Offered where the entry's plan marks at least one step `reapply_when_changed`
    (`native.correction_phases()`, read off the catalog: TBC, Vanilla and Tortoise),
    because nothing could ever be offered anywhere else. None as well for a
    server inside a WSL distro, `repair_compose_for_app()`'s reason: these seams
    address this host's Docker, not the distro's.

    The engine is built per call, for `rebuild_for_app()`'s reason -- the check
    asks the database, and is taken once each time the tab sees it come up.
    """
    if wsl_distro is not None or not correction_phases(entry):
        return None
    options = InstallOptions(server_dir=server_dir)
    return CorrectionRoute(
        check=lambda: installer_for_app(entry).correction_check(options),
        confirmation=lambda check: installer_for_app(entry).correction_confirmation(check, options),
        press=lambda check, cancel: installer_for_app(entry).apply_corrections(
            check, options, cancel=cancel
        ),
    )


def _terminal_prompter(prompt: str) -> str:
    """Answer the prompts `run()` forwards, from the terminal.

    The CLI passed no `ask` at all until 2026-08-28, and `runner.interact()`
    writes nothing for a missing answer, so on any box where sudo wants a
    password the CLI parked at the prompt forever: no timeout, no error, a
    process that never exits. Reproduced on yulon-arch, which is not
    passwordless.

    Never returns None. Off a terminal there is nothing to type, and an empty
    answer is the failure path that ENDS: sudo refuses it, retries, gives up,
    and the caller's own guard exits non-zero; a y/n rule reads it as "no". A
    failure the user can read beats a hang they cannot.

    Only a password question is hidden. `ask` is consulted for every question
    an install can raise, and the others are consent questions — "Add '$USER'
    to the docker group (grants root-equivalent access)?", "Install Docker via
    rpm-ostree and reboot now?" — which a person must be able to see themselves
    answering. Two spellings are secret, not one, and both are still matched.
    The bash engine set `SUDO_PROMPT` to a random marker behind
    `SUDO_PROMPT_PREFIX`; 7.2 deleted that engine, so nothing writes that
    spelling today and only the native path's
    `platform.SUDO_PASSWORD_QUESTION`, asked through `SudoSession`, arrives
    here. The prefix is kept rather than dropped because it costs one `in` test
    and the failure it guards against is a root password echoed to the terminal
    as it is typed — which is what the harness this replaced did on the native
    path, knowing only the first spelling.
    """
    if not sys.stdin.isatty():
        sys.stderr.write(f"no terminal to answer {prompt.strip()!r}; declining\n")
        return ""
    if SUDO_PROMPT_PREFIX in prompt or platform.SUDO_PASSWORD_QUESTION in prompt:
        return getpass.getpass(prompt + " ")
    return input(prompt + " ")


def main(argv: list[str] | None = None) -> int:
    """CLI harness: `python -m yulon.install_wiring <game-id> [--server-dir] [--client-dir]`.

    Streams the engine's lines to stdout and exits 1 with the user-readable
    error on failure — an engine that cannot be built for this game included,
    which since 7.2 is what `installer_for()` raises for an entry with no
    `install.native` block — and 2 for an unknown game. Building the engine is
    INSIDE the `try` for that reason (A1): a refusal that escaped it left the
    harness printing a traceback instead of the sentence written for a person.
    The Catalog tab drives the same `run()`; this is how a gate is run from a
    terminal on a test VM. There is no `--reinstall`: the harness never
    re-answered the existing-server-dir question, and 7.2 deleted
    `InstallOptions.reinstall` along with the rule that read it.

    `--installers-root` is not in the contract's CLI spelling and is not a
    product surface: it lets a gate point the engine at a checkout's templates
    instead of a packaged bundle's.

    Writes the same `yulon.log` as `main.py`, into the same `config_dir()`.
    What holds them to that is a test that RUNS every module this app can be
    started as — three of them since `python -m yulon` became a driven row on
    2026-09-05, not the two this sentence used to name — and fails on the
    disagreement rather than on either missing call; see the `configure()`
    call below.
    """
    # Before ANY output. Windows hands a redirected stream cp1252, and this
    # harness prints whatever the engine yields -- which includes real arrows.
    # Measured on yulon-win11 2026-09-03: the install died at the end of
    # preflight on `→`, so no Windows gate could reach a stage at all.
    use_utf8_streams()
    parser = argparse.ArgumentParser(prog="yulon.install_wiring")
    parser.add_argument("game", help="catalog id, e.g. wow-wotlk")
    parser.add_argument("--server-dir", type=Path, default=None)
    parser.add_argument("--client-dir", type=Path, default=None)
    parser.add_argument("--installers-root", type=Path, default=DEFAULT_INSTALLERS_ROOT)
    args = parser.parse_args(argv)
    # The same `yulon.log` the GUI writes, for the entry point that needs it
    # more. Measured on `yulon-ubuntu` 2026-09-05: after the entire 7.2 gate —
    # every step of it driven through this harness — `~/.local/share/yulon/`
    # did not exist, because `configure(config_dir=...)` appeared exactly once
    # in the tree and that once was `main.py`. A headless install is what a
    # gate box, a Steam Deck shortcut and every scripted install run, and when
    # one fails the terminal is often already closed.
    #
    # `stderr_level=WARNING` is what makes logging the stage lines below
    # affordable: they are on stdout already, a gate runs this as
    # `> log 2>&1`, and an INFO record through the stderr handler would print
    # every line of a 30-minute install twice. The file takes the run, the
    # terminal takes what went wrong.
    #
    # REJECTED — and this is an argument for NOT adding something, not for the
    # level above: a reporter of this harness's own, the CLI's answer to
    # `main.py`'s `_warn_about_the_log_file()` dialog. `main.py` needs one
    # because the frozen build is `console=False` and its stderr reaches
    # nobody, so a dialog is the only channel that survives packaging. This
    # harness already HAS the channel: `configure()` logs its own
    # `file_log_problem()` at WARNING, which is exactly the level named here,
    # so the sentence is on the terminal without another line of code. A
    # second reporter would be a duplicate of a message that is not even about
    # the install, on the one entry point whose output a gate reads line by
    # line. `test_a_harness_run_that_could_not_open_its_log_says_so_rather_
    # than_dying` is what holds the channel open.
    #
    # AFTER `parse_args`, so `--help` and a bad flag stay pure: they exit
    # without creating a config dir on a box that only asked for usage. Held
    # by `test_usage_and_a_bad_flag_leave_no_config_dir_behind`, which was
    # written 2026-09-05 after a review pointed out that moving this call up
    # three lines as a tidy would have broken it in silence.
    configure(config_dir=platform.config_dir(), stderr_level=logging.WARNING)
    engine_seam.select_default_linux_install_runtime()
    engine_seam.apply_docker_host()
    logger.info(
        "install harness: game=%s server_dir=%s client_dir=%s",
        args.game,
        args.server_dir,
        args.client_dir,
    )
    catalog = load_catalog()
    entry: CatalogEntry | SingleEntry
    try:
        entry = catalog.get(args.game)
    except KeyError:
        try:
            entry = catalog.get_single(args.game)
        except KeyError:
            sys.stderr.write(f"unknown game {args.game!r}\n")
            return 2
    # The harness runs an install the way the Install button does, so it is a first install
    # too (T723). Nothing else in this file runs `run()`.
    options = InstallOptions(
        server_dir=args.server_dir, client_dir=args.client_dir, first_install=True
    )
    # One event per run, as the Catalog tab makes one per install. It is the
    # only seam that stops a bridge worker whose consumer has gone: a `run()`
    # given no event leaves `_pump()`'s worker running on abandonment
    # (bug-checklist §21), and until 2026-09-04 this harness gave none — the
    # one install path every gate box runs was the case §21's own closing test
    # could not pass.
    cancel = threading.Event()
    try:
        engine: InstallRun = (
            single_installer_for_app(entry, installers_root=args.installers_root)
            if isinstance(entry, SingleEntry)
            else installer_for_app(entry, installers_root=args.installers_root)
        )
        # `ask=` is not optional. Provisioning asks the docker-group consent and
        # the sudo password through it, and a run given no prompter answers
        # neither — which on a password-sudo box is the hang above.
        for line in engine.run(options, cancel=cancel, ask=_terminal_prompter):
            # STRIPPED OF T35's MARKERS, and this is the site the ticket names.
            # The gate transcripts in `.notes/gates/` are this stream and this
            # log file, and a control character in front of every relayed line
            # would put `\x1etool ` into every one of them — greppable by
            # nothing that greps them today. `lines.parse()` hands back the
            # display text, so every line a run used to write is byte for byte
            # what it writes now.
            #
            # **A progress READING is not written at all, and that is the whole
            # rule.** It is a header field on a screen this harness does not
            # have: one number that replaces the last one. Every relayed
            # reading already has its own raw line written beside it
            # (`lines.relayed()` yields both), so writing the reading too would
            # duplicate the 8005 tile lines of a CMaNGOS install with a
            # rephrased copy of each. The readings with no raw twin are git's
            # clone percentages, which this file never carried before T35
            # either — the clone was not streamed at all. So the transcript is
            # what it always was, plus git's own sentences.
            parsed = lines.parse(line)
            if parsed.kind == "progress":
                continue
            said = parsed.text
            sys.stdout.write(said + "\n")
            sys.stdout.flush()
            # Streamed first, recorded second: stdout is what a gate is reading
            # live, and the file is what is read afterwards. These lines are the
            # whole reason the file is worth opening — an install that failed
            # 20 minutes in is answerable only by which stages it got through.
            logger.info("%s", said)
    except InstallerError as exc:
        # Both, and not a duplicate to be tidied away: the record is what puts
        # the sentence in `yulon.log` (and carries a timestamp), and the plain
        # write is what reaches whatever `sys.stderr` is at this moment —
        # a handler binds its stream when it is constructed, at import, which
        # is before any redirection a caller or a test does.
        # T248: and its Details (`InstallerError.detail`) under it, which a
        # terminal has no fold for.
        said = with_details(exc)
        logger.error(f"install failed: {said}")
        sys.stderr.write(f"install failed: {said}\n")
        return 1
    except KeyboardInterrupt:
        # Ctrl+C, in either of the two places it can land. Measured on m910q
        # 2026-09-05, both of them through the real `main()`, the worker was
        # already stopped by the time this handler ran:
        #
        #   * inside `engine.run()`'s frame — where this thread spends an
        #     install, blocked in the bridge's `lines.get()`. The generator's
        #     own `except BaseException` calls `stop_abandoned_worker()` there.
        #   * inside the `sys.stdout.write` above. The `for` loop's iterator is
        #     the only reference to that generator, so unwinding to this
        #     handler drops it and CPython closes it: the SAME hook runs, as a
        #     `GeneratorExit`, and it runs BEFORE this line
        #     (`test_install_wiring.py`). An earlier version of this comment
        #     said that case "reaches no hook"; that was measured false.
        #
        # `cancel.set()` is kept anyway, because it costs nothing and does not
        # depend on refcounting: setting a set event is a no-op, and the only
        # reader is a worker that is already stopping. 130 is what a shell
        # reports for a SIGINT exit.
        cancel.set()
        sys.stderr.write("install stopped\n")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
