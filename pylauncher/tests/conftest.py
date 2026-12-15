"""Shared pytest fixtures: an offscreen Qt application, and a pinned docker CLI name.

Also the one home for every wall-clock bound the Qt tests wait on, and for the
audit that keeps those bounds named. Until 2026-09-04 four files each carried
their own copy of the same pump-and-join helper (`_wait_for`, `_wait`, `_drain`,
`_pump_until`), each with its own typed-in number and each expiring silently;
the fix that named the numbers and reported the expiry landed in one of the
four and left three verbatim. One helper, one docstring, one report.
"""

from __future__ import annotations

import ast
import atexit
import inspect
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import weakref
import zlib
from collections.abc import Callable, Iterator, Mapping
from logging.handlers import RotatingFileHandler
from pathlib import Path, PureWindowsPath
from typing import Any, NoReturn

import pytest

from yulon import apply as apply_module
from yulon import docker as docker_module
from yulon import log as log_module
from yulon import platform, server_build_gone
from yulon.catalog import upstream

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def pytest_addoption(parser: pytest.Parser) -> None:
    """`--shard-id N --num-shards M`: run the Nth of M slices of the collected tests.

    CI splits its pytest run into six jobs per Python version (`ci.yml`); a run given neither
    option is the whole suite, so the local runners (`yt`, `yt-vm`) are unchanged.
    """
    group = parser.getgroup("shards", "split the run into slices")
    group.addoption("--shard-id", type=int, default=0, help="which slice to run (0-based)")
    group.addoption("--num-shards", type=int, default=1, help="how many slices the run is cut into")


def shard_of(nodeid: str, num_shards: int) -> int:
    """The slice a test belongs to: its node id's CRC-32 modulo the slice count.

    The node id and not the file, so the biggest files spread over every slice; the same
    answer in every process (under xdist each worker collects and filters on its own).
    """
    return zlib.crc32(nodeid.encode()) % num_shards


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Keep this slice's tests, after every other hook (the `-m` expression's) has run."""
    num_shards = config.getoption("--num-shards")
    shard_id = config.getoption("--shard-id")
    if num_shards == 1 and shard_id == 0:
        return
    if num_shards < 1 or not 0 <= shard_id < num_shards:
        raise pytest.UsageError(
            f"--shard-id {shard_id} is not a slice of --num-shards {num_shards}"
        )
    kept = [item for item in items if shard_of(item.nodeid, num_shards) == shard_id]
    dropped = [item for item in items if shard_of(item.nodeid, num_shards) != shard_id]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
    items[:] = kept


def _redirect_qt_settings() -> Path:
    """Point Qt's own settings files at a scratch directory, for the whole process.

    A widget `QFileDialog` writes its sidebar, history and last folder to
    `QtProject.conf` when it is DESTROYED, shown or not, and that file is
    shared by every Qt app the user runs (`~/.config/QtProject.conf` on Linux).
    The guards below cover Yu'lon's own data directory and the environment of
    child processes; neither reaches Qt's settings in THIS process, and until
    T215 no test destroyed a file dialog, so nothing showed it. T215's first
    test run replaced a developer's file with 19 pytest folders and dropped
    Computer and Home from it (review, 2026-10-04).

    `setPath` rather than a scratch `XDG_CONFIG_HOME`: the variable would also
    reach every child the suite starts, and `git` reads its own config from
    there. Done here, at import, before any `QSettings` exists. On Windows and
    macOS Qt's native store is the registry or a plist, which `setPath` does
    not move, so the tests that build a dialog instance are Linux-only.
    """
    from PySide6.QtCore import QSettings

    scratch = Path(tempfile.mkdtemp(prefix="yulon-test-qt-settings-"))
    atexit.register(lambda: shutil.rmtree(scratch, ignore_errors=True))
    for fmt in (QSettings.Format.NativeFormat, QSettings.Format.IniFormat):
        for scope in (QSettings.Scope.UserScope, QSettings.Scope.SystemScope):
            QSettings.setPath(fmt, scope, str(scratch))
    return scratch


QT_SETTINGS_SCRATCH = _redirect_qt_settings()
"""Where Qt's `QtProject.conf` and every other `QSettings` file goes during the suite."""

THE_ANSWER_HANDED_TO_CHILDREN = "YULON_TEST_THE_USERS_OWN_CONFIG_DIR"
"""Env var carrying the REAL `config_dir()` down to every child this suite starts.

Without it the child redirect below defeats itself, silently. That redirect
hands a child a scratch `XDG_DATA_HOME`/`APPDATA`/`HOME`, and a child that is
ITSELF a pytest -- every `xdist` worker is one, spawned by a controller that
has already imported this module -- would then import this module and resolve
`THE_USERS_OWN_CONFIG_DIR` under the scratch it was handed. Every assertion in
this file would go on passing, about a scratch directory, with nothing left
between that worker and the user's own log. The answer travels down with the
redirect rather than being recomputed under it.
"""


def _the_users_own_config_dir() -> Path:
    """The real `config_dir()`, or the answer a parent process already resolved.

    Reads `os.environ` and takes no environment argument. It carried an
    `env: Mapping | None = None` parameter until 2026-09-05; nothing ever
    passed it, and `test_log.py`'s nested-pytest test records the reason it
    never would -- the claim is about what SURVIVES a process boundary, and
    a dict crosses none. Measured on m910q 2026-09-05 (review, round 3):
    hard-wiring the branch to `os.environ` left the suite at `2554 passed,
    4 skipped`, which is what a parameter no caller can reach is worth.
    """
    handed_down = os.environ.get(THE_ANSWER_HANDED_TO_CHILDREN)
    return Path(handed_down) if handed_down else platform.config_dir()


THE_USERS_OWN_CONFIG_DIR = _the_users_own_config_dir()
"""Where a REAL run of this app would put `yulon.log`, resolved once at import.

Read before any fixture has redirected anything, because the whole point is to
compare against the answer the user's own machine gives.
"""

THE_AMBIENT_CONFIG_DIR = platform.config_dir()
"""What `config_dir()` answers from the environment this PROCESS was handed.

The same directory as `THE_USERS_OWN_CONFIG_DIR` in a run started by a person,
and a different one in a run started by this suite: an `xdist` worker inherits
the scratch `XDG_DATA_HOME` the child guard gave it, so the ambient answer
there is a directory shared by every worker on the box and every test in it.

Both have to be redirected away from and for different reasons -- the first
because it is the user's, the second because it is nobody's -- which is what
`a_directory_no_test_chose` is. Measured on m910q 2026-09-05, `--checks` under
`-n auto --dist loadfile` with only the first clause:
`test_usage_and_a_bad_flag_leave_no_config_dir_behind` failed on
`assert not PosixPath('/tmp/yulon-test-child-home-p1qhr7ic/yulon').exists()`
-- a directory an earlier child had already made, in a test whose whole
premise is that its config dir is untouched. Serial, that run was green.
"""

UNGUARDED_OPEN_LOG = log_module._open_log
"""`log._open_log` as the app ships it, kept so the guard below can call through to it."""

UNREDIRECTED_CONFIG_DIR = platform.config_dir
"""`platform.config_dir` as the app ships it, kept because the fixture below replaces it.

A test that needs to ask what a REAL run would answer -- rather than what a test
is allowed to see -- has to call this one: the redirect is installed on the
module attribute, so `platform.config_dir()` inside a test is the redirect.
"""


def _is_at_or_inside(directory: Path | str, other: Path) -> bool:
    """Is `directory` `other` itself, or somewhere inside it?"""
    try:
        resolved = Path(directory).resolve()
    except OSError:  # pragma: no cover - a path the OS refuses to resolve is not the real one
        return False
    outer = other.resolve()
    return resolved == outer or outer in resolved.parents


def is_the_users_own_config_dir(directory: Path | str) -> bool:
    """Is `directory` the user's own app-state directory, or somewhere inside it?"""
    return _is_at_or_inside(directory, THE_USERS_OWN_CONFIG_DIR)


def a_directory_no_test_chose(directory: Path | str) -> bool:
    """Is `directory` one this suite must answer a scratch path for instead?

    Two of them, and the second exists only because this suite starts children:
    the user's own, and whatever `config_dir()` answers from the ambient
    environment -- which in an `xdist` worker is the scratch home the child
    guard handed it, shared by every worker and every test. See
    `THE_AMBIENT_CONFIG_DIR` for the failure that named the second.
    """
    return is_the_users_own_config_dir(directory) or _is_at_or_inside(
        directory, THE_AMBIENT_CONFIG_DIR
    )


def _guarded_open_log(directory: Path, max_bytes: int, backup_count: int) -> RotatingFileHandler:
    """`log._open_log`, refusing the user's own directory before it creates anything.

    `AssertionError`, deliberately, and not `OSError`: `configure()` catches
    `OSError` and falls back to the temp dir, so an `OSError` here would be
    handled, logged as a "could not write its log" notice and swallowed. An
    `AssertionError` comes out through `configure()` and fails whatever asked.
    """
    assert not is_the_users_own_config_dir(directory), (
        f"a test asked to open the user's own log under {directory}. That file is what a "
        "user sends to support; the suite may not append to it. Point this test's "
        "`platform.config_dir()` at a tmp_path instead."
    )
    return UNGUARDED_OPEN_LOG(directory, max_bytes, backup_count)


log_module._open_log = _guarded_open_log
"""Installed HERE, at conftest import, and not inside the autouse fixture below.

A fixture's `monkeypatch` covers a test and nothing else, and a log file can be
opened outside every such window: module-scope code runs at COLLECTION, before
any fixture exists, and a background thread outlives the `monkeypatch` undo of
the test that started it.

Measured on m910q 2026-09-05 against a one-line test module whose BODY called
`configure(config_dir=platform.config_dir())`, same command both ways:

    guard installed by the autouse fixture   1 passed                +98 bytes
    guard installed here, at import          1 error during collection   +0

and the 98 bytes were `INFO [tests.test_zzz_import_time] a module body wrote
this at collection time`, in `/home/user/.local/share/yulon/yulon.log`. The
redirect below stays per-test, because it hands out a FRESH directory and a
session-wide one would let each test read the last one's log.
"""


VARS_THAT_DECIDE_A_CHILDS_CONFIG_DIR = ("XDG_DATA_HOME", "APPDATA", "HOME", "USERPROFILE")
"""Every environment variable `platform.config_dir()` can reach the user's log through.

All four, on every OS, rather than this OS's two: the value is handed to a
CHILD, and the cheap version of this ("set the one this platform reads") is a
guard whose coverage depends on which box the suite is running on. `HOME` is in
the list for macOS, where `config_dir()` has no override of its own and
`Path.home()` is the only way in -- which is why
`test_every_entry_point_that_runs_for_a_user_leaves_the_same_log_behind` is
skipped there and this is not.

`test_log.py::test_the_variables_the_child_guard_rewrites_really_move_config_dir`
drives the list against the real `config_dir()` on whatever box is running, so
a rewrite of this list that no longer covers this platform fails here rather
than in a support inbox.
"""

CHILD_SCRATCH_HOME = Path(tempfile.mkdtemp(prefix="yulon-test-child-home-"))
"""The home/data directory every child process the suite starts is pointed at.

Per PROCESS (each `xdist` worker makes its own), and removed at exit.
"""

atexit.register(lambda: shutil.rmtree(CHILD_SCRATCH_HOME, ignore_errors=True))

UNGUARDED_POPEN_INIT = subprocess.Popen.__init__
"""`subprocess.Popen.__init__` as CPython ships it, kept so the guard can call through."""

ENV_IS_POSITIONAL_ARGUMENT = list(inspect.signature(UNGUARDED_POPEN_INIT).parameters).index("env")
"""How many positional arguments a `Popen(...)` call needs before it is passing `env`.

Asked of the signature this interpreter actually ships, counting `self`, so
the guard below can refuse a positional `env` without restating CPython's
parameter order. It was the literal `11` until 2026-09-05; a literal that
drifts stops the guard SEEING the environment it exists to rewrite, and it
would drift silently, because nothing downstream reads the number back
(review, round 3: widening it so it could never fire left the whole suite
at `2554 passed, 4 skipped` on m910q).
"""


def leads_to_the_users_own_log(value: str) -> bool:
    """Would a child pointed at `value` end up writing the user's own `yulon.log`?

    True for the directory itself and for every directory it hangs under, which
    is what makes one check enough for all four variables: `HOME` and
    `USERPROFILE` are ancestors of the user's config dir, `XDG_DATA_HOME` and
    `APPDATA` are its parent.
    """
    try:
        candidate = Path(value).resolve()
    except OSError:  # pragma: no cover - a path the OS refuses to resolve is not the real one
        return False
    real = THE_USERS_OWN_CONFIG_DIR.resolve()
    return candidate == real or candidate in real.parents


def child_env_with_the_users_own_log_out_of_reach(
    env: Mapping[str, str] | None,
) -> dict[str, str]:
    """The environment a child process gets: the caller's, with no route to the user's log.

    The child half of `_the_users_own_log_is_out_of_reach`, and the half that
    fixture cannot do. Its redirect patches `platform.config_dir` IN THIS
    PROCESS; a child has its own, resolves it from its own environment, and
    inherits the real `HOME` from the suite. Measured on m910q 2026-09-05, the
    whole suite run under a stand-in home (`HOME=/tmp/red-home`) with this
    rewrite removed: `/tmp/red-home/.local/share/yulon/yulon.log` was created
    and written -- the same appending-to-support's-evidence the in-process
    guard was added to stop, through the one door it does not cover.

    What wrote it was `test_log.py`'s own probe child, and that is worth being
    exact about: of the three sites where this suite already spawns the app,
    none writes the user's log TODAY, because each happens to point its child
    at a directory of its own. The hole is that nothing said they had to. The
    in-process rule had exactly the same shape until `test_spine.py` grew a
    fourth `install_wiring.main()` call and wrote 54,500 bytes into the real
    file.

    Same conditional shape as the in-process redirect, for the same reason: a
    variable the CALLER named is left exactly as the caller named it, so
    `test_main.py`'s deliberately unwritable `APPDATA` and
    `test_every_entry_point_that_runs_for_a_user_leaves_the_same_log_behind`'s
    per-entry-point `XDG_DATA_HOME` still reach the child. "Named by the
    caller" is `var in given` AND a value that differs from what this process
    would have handed down.

    `var in given` is load-bearing, and was missing until 2026-09-05 (review,
    round 3). Without it an OMITTED variable also "differs" -- `given.get(var)`
    is `None` -- so a partial `env=` dict read as four deliberate unsets and
    every one of the four was DROPPED from the child's environment instead of
    being pointed at the scratch home. An unset route is not a closed one: on
    POSIX `Path.home()` falls back to the passwd database, which is the user's
    own, and on macOS that is `config_dir()`'s only input.

    Measured on m910q 2026-09-05, a probe child spawned the way the suite
    spawns one and handed `{"EXIT_CODE": "3", "PYTHONPATH": ...}`: under
    `-n 2 --dist loadfile` it reached the OS with all four unset and
    answered `/home/user/.local/share/yulon`, the user's own; serially only
    `HOME` was dropped (the box's own `XDG_DATA_HOME` was unset, so that
    one compared equal to the omission and was rewritten) and the child
    landed on the scratch. Green on the spelling CI runs, open on the
    spelling the local gate runs.

    That is not a shape only a probe can make. `runner.interact(...,
    env={"EXIT_CODE": "3"})` in
    `test_installer.py::test_interact_raises_on_nonzero_exit_after_yielding_output`
    reaches `Popen(env=child_env(env))` with that one-key dict verbatim --
    `yulon/runner.py:241` returns it unchanged off-frozen, `:623` spawns
    with it (read, not run). The round-3 review's census of `-n auto --dist
    loadfile` on m910q, same date, found 138 real children and exactly that
    one holding all four routes as `None`; it runs `bash`, so nothing was
    written that day, which is word for word this guard's own argument for
    why the in-process rule's shape was a hole.

    A caller that names one of them AS the user's own directory is refused
    outright rather than rewritten, exactly as `_guarded_open_log` refuses it
    in-process: rewriting would hide the mistake, and the caller stated an
    intent that the suite may not carry out.
    """
    inherited = dict(os.environ)
    given = dict(os.environ) if env is None else dict(env)
    for var in VARS_THAT_DECIDE_A_CHILDS_CONFIG_DIR:
        named_by_the_caller = var in given and given[var] != inherited.get(var)
        if named_by_the_caller:
            assert not leads_to_the_users_own_log(given[var]), (
                f"a test asked to start a child process with {var}={given[var]}, which points "
                "it at the user's own yulon.log. That file is what a user sends to support; "
                "the suite may not append to it. Point this child at a tmp_path instead."
            )
            continue
        given[var] = str(CHILD_SCRATCH_HOME)
    given[THE_ANSWER_HANDED_TO_CHILDREN] = str(THE_USERS_OWN_CONFIG_DIR)
    return given


def _guarded_popen_init(self: subprocess.Popen, *args: object, **kwargs: object) -> None:
    """Every child process in the suite, `subprocess.run` and `Popen` alike, through one seam.

    `Popen.__init__` and not `subprocess.run`, because `run`, `call`,
    `check_call` and `check_output` are four spellings of the same constructor
    and a guard on any one of them is a guard on one call site.
    """
    assert len(args) < ENV_IS_POSITIONAL_ARGUMENT, (
        "a test passed `env` to Popen positionally, so the guard on the user's own log "
        "cannot see it. Pass it as a keyword."
    )
    kwargs["env"] = child_env_with_the_users_own_log_out_of_reach(
        kwargs.get("env")  # type: ignore[arg-type]
    )
    UNGUARDED_POPEN_INIT(self, *args, **kwargs)  # type: ignore[arg-type]


subprocess.Popen.__init__ = _guarded_popen_init  # type: ignore[method-assign,assignment]
"""Installed at conftest import, for the reasons `_guarded_open_log` is, and one more.

The in-process rule covers what this process opens. It cannot see a child at
all: a child gets its own interpreter, its own `platform.config_dir` and the
real `HOME` this process was started with, so a suite that had closed every
in-process route was still one `subprocess.run` away from writing the file it
had just been fixed to protect -- and the suite ALREADY spawns the app as a
child, at three sites -- `test_main.py`'s launcher and `test_install_wiring.py`'s
`--help` run and entry-point table -- two of which drive a `main()` whose first
act is to open a log (review, 2026-09-05).
"""


def root_handler_levels() -> dict[logging.Handler, int]:
    """The level of every handler currently on the root logger, keyed by the handler itself."""
    return {handler: handler.level for handler in logging.getLogger().handlers}


def restore_root_logging(levels: dict[logging.Handler, int]) -> None:
    """Undo what a test's `configure()` did to the process-global root logger.

    Two separate leaks, measured on m910q 2026-09-05 by a probe test run after
    `tests/test_spine.py` in the same process:

    * `stderr handler pinned at WARNING`. `configure(stderr_level=...)` applies
      a level to the handler module-scope `get_logger()` built at import, which
      is the point of it — and nothing ever takes that level off again, so one
      `install_wiring.main()` in a test silences INFO on stderr for the rest of
      the process. Every handler that was there before the test gets its level
      back.
    * `leaked file handlers:
      ['/home/user/.local/share/yulon/yulon.log']`. A `RotatingFileHandler` a
      test opened stays on the root logger, writing every record the remaining
      ~2,450 tests emit into a directory that is usually deleted underneath
      it. Those are removed and closed, and `_file_configured` is recomputed
      from the handlers that remain, so the module's idea of "done" matches the
      handlers that actually exist.

    A handler that is NEITHER in `levels` NOR a file handler is left exactly
    alone: pytest puts its own `LogCaptureHandler` on the root logger per
    phase, and a teardown that removed everything it did not recognise would
    take `caplog`'s with it.

    `_file_configured` is RECOMPUTED rather than restored, and that is the half
    that decides whether the NEXT test gets a log at all: `configure()` opens
    the file at most once per process, so a run that left the flag True hands
    every test after it a `configure(config_dir=...)` that quietly does
    nothing. Measured on m910q 2026-09-05 before this moved here, as
    `test_install_wiring.py`'s own fixture: green serially (i sorts before s)
    and two failures under `-n auto --dist loadfile`, on gw3. `_file_problem`
    goes with it, so one test's unwritable directory is never another test's
    diagnosis.

    Recomputed from the handlers that REMAIN, and not simply set to False,
    because the two answers differ for a file handler that was in `levels` --
    one that existed before the test, was therefore not leaked by it, and is
    left in place by the loop above. `False` there would tell the module that
    file logging is off while the handler is still on the root logger, and the
    next `configure(config_dir=...)` would open a second one. No test in the
    suite produces that state on its own today, so the branch is driven
    directly by
    `test_log.py::test_a_file_handler_that_was_already_there_keeps_file_logging_marked_done`;
    before it, `= False` passed everything (review, 2026-09-05).
    """
    root = logging.getLogger()
    for handler in list(root.handlers):
        if handler in levels:
            handler.setLevel(levels[handler])
        elif isinstance(handler, RotatingFileHandler):
            root.removeHandler(handler)
            handler.close()
    log_module._file_configured = any(
        isinstance(handler, RotatingFileHandler) for handler in root.handlers
    )
    log_module._file_problem = None


@pytest.fixture(autouse=True)
def _the_users_own_log_is_out_of_reach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """No test may write `~/.local/share/yulon/yulon.log`, nor leave logging changed behind it.

    Measured on m910q 2026-09-05, `pytest -q tests/test_spine.py`, same command
    both ways: at `6546b190` the user's own log grew by 0 bytes; one commit
    later, with the CLI harness configuring file logging the way every other
    entry point does, it grew by **54,500 bytes** — 2,876,987 to 2,931,487 —
    and its last two lines were a fabricated `install of wow-wotlk finished`
    and the warning from a worker the fixture abandoned. That file is what a
    user sends to support. A suite that appends invented installs to it has
    destroyed the evidence it exists to preserve, and neither the fix nor the
    tests were wrong about anything else: nothing in the suite had ever said
    where a test's `config_dir()` may point.

    Three things, in the order they matter:

    * **The redirect.** `platform.config_dir()` answers a scratch directory
      whenever the real function would have answered one no test chose --
      the user's own, or the ambient one an `xdist` worker inherits. Only
      then, so the five `test_platform.py` tests that drive `config_dir()`
      against a made-up `$HOME`/`%APPDATA%` still see their own answer, and so
      a test that sets up its own directory keeps it. This is what makes
      `test_spine.py`'s four `install_wiring.main()` sites harmless without
      any of them knowing about logging at all.
    * **The guard**, `_guarded_open_log` above, which is not part of this
      fixture at all: it is installed once at import, so that collection and a
      background thread are covered too. The redirect is the fix; the guard is
      what makes the fix provable, and it fails loudly in whatever asked.
      `test_log.py` drives it directly.
    * **The restore.** `install_wiring.main()` calls
      `configure(stderr_level=WARNING)`, which pins a process-global handler
      for good, and leaves a file handler on the root logger behind it. Both
      are undone by `restore_root_logging()`, which carries the measurements
      and the reasoning; `test_log.py` drives it directly, because a fixture
      cannot assert on its own teardown.

    All three are IN-PROCESS, and that was the whole of the rule until
    2026-09-05 (review). A child process has its own `platform.config_dir`,
    its own `log._open_log` and the real `HOME` this one was started with, so
    none of the three can see it -- and this suite spawns the app as a child
    at three sites. The child half is
    `child_env_with_the_users_own_log_out_of_reach`, installed on
    `subprocess.Popen.__init__` above.
    """
    scratch = tmp_path / "config-dir"
    real_config_dir = platform.config_dir

    def redirected() -> Path:
        wanted = real_config_dir()
        return scratch if a_directory_no_test_chose(wanted) else wanted

    monkeypatch.setattr(platform, "config_dir", redirected)

    levels = root_handler_levels()
    yield
    restore_root_logging(levels)


@pytest.fixture(autouse=True)
def _the_support_file_does_not_look_in_the_real_home(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`sources_for_app()` looks for failed installs under an empty folder, not `~` (T351).

    Without this, any test that builds `Sources` without `home=` reads the
    developer's own `~/yulon-*` folders and passes or fails with their machine.
    """
    from yulon.support import sources

    empty = tmp_path_factory.mktemp("no-home")
    monkeypatch.setattr(sources, "default_home", lambda: empty)


@pytest.fixture(autouse=True)
def _this_computer_is_in_utc(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every render answers the same on any box: this computer's time zone is UTC (T171).

    A new install's override gets the computer's zone, so without this a
    compose file rendered by the suite would say `Europe/Oslo` on one box and
    nothing on a UTC CI runner, and every byte-for-byte assertion on an
    installed override would pass or fail on the box's clock. The tests of
    `time_zone.host_zone()` itself take the real function back.
    """
    from yulon.catalog import time_zone

    monkeypatch.setattr(time_zone, "host_zone", lambda: time_zone.UTC)


@pytest.fixture(autouse=True)
def _docker_cli_is_the_plain_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every argv assertion in the suite gets `docker` at argv[0], on any machine.

    `platform.docker_program()` answers with what THIS host has: the plain name
    where docker is on the live PATH, an absolute `...\\resources\\bin\\docker.exe`
    on a Windows box where it is not, and `None` where Docker is not installed
    at all. All three are correct, and all three would be baked into the ~60
    tests that assert `["docker", "compose", ...]` — which would then pass or
    fail on the developer's Docker install rather than on the code. Pinning the
    resolved value keeps those tests about argv *shape*, and keeps the promise
    that the suite needs no Docker (and no Windows install) to run.

    Pinning the cache rather than the function leaves `docker_programs()` and
    `docker_ready()` untouched, so `test_provision.py` still exercises the real
    resolution; the tests that exercise `docker_program()` itself set the cache
    back to None first, and a `monkeypatch` from the test body wins over this
    one.
    """
    monkeypatch.setattr(platform, "_resolved_docker_cli", "docker")


@pytest.fixture(autouse=True)
def _no_docker_is_installed_on_this_linux_box(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provisioning tests see a machine with no Docker on it, whatever this one has (T700).

    `platform.linux_docker_on_board()` reads the systemd unit directories and
    Docker Desktop's install paths, so without this the install-path tests pass or
    fail on the developer's own docker-ce. `test_docker_consent.py` sets what a
    test needs.
    """
    monkeypatch.setattr(platform, "_SYSTEMD_UNIT_DIRS", ())
    monkeypatch.setattr(platform, "_docker_desktop_paths", lambda: ())
    monkeypatch.setattr(platform, "_docker_snap_paths", lambda: ())
    monkeypatch.setattr(platform, "_docker_rootless_paths", lambda: ())
    monkeypatch.setattr(platform, "_user_rootless_unit_paths", lambda _home=None: ())
    monkeypatch.setattr(platform, "_rootless_socket_without_system_socket", lambda: False)
    monkeypatch.setattr(platform, "_docker_cli_context", lambda: None)


@pytest.fixture(autouse=True)
def _this_linux_box_is_not_image_based(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`platform.is_image_based()` reads `/run/ostree-booted`; point it at nothing (T796)."""
    monkeypatch.setattr(
        platform, "OSTREE_BOOTED_PATH", str(tmp_path_factory.mktemp("no-ostree") / "ostree-booted")
    )


@pytest.fixture(autouse=True)
def _compose_is_new_enough(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every Start asks `docker compose version` first (T658); a unit test's Compose is new enough.

    Without this, every test that drives `Controller.start()` through seam-level fakes
    (`docker.start_staged`, `port_conflicts`) would reach the real Docker CLI for that one
    question, and the guard below fails it. `tests/test_compose_too_old.py` puts the real
    `docker.compose_refusal` back and drives it through a runner double.
    """
    from yulon import docker

    monkeypatch.setattr(docker, "compose_refusal", lambda *, wsl_distro=None: None)


@pytest.fixture(autouse=True)
def _each_test_starts_with_no_unread_container_on_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """`docker` logs a failed state read once per change, and remembers it to know (PR 291).

    A fresh memory per test, so one test's failed read cannot hide the next
    test's first line, whatever order the suite runs in.
    """
    from yulon import docker

    monkeypatch.setattr(docker, "_UNREAD_SAID", {})


@pytest.fixture(autouse=True)
def _engine_switch_never_leaks_between_tests(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """A developer shell with `YULON_ENGINE=podman` must not redden golden tests (T887r2).

    Clears the switch and any ambient `DOCKER_HOST` / `DOCKER_CONTEXT` and resets
    the cached answer before and after every test, so each test selects its engine
    explicitly. `apply_docker_host()` writes `os.environ` directly (that is how
    children inherit it), bypassing `monkeypatch` tracking, so `_reset_for_tests`
    removes any `DOCKER_HOST` Yu'lon itself exported on teardown. Integration
    tests reach the real daemon through `DOCKER_HOST`, so it is left alone for
    them (T887r3).
    """
    from yulon import engine

    monkeypatch.delenv("YULON_ENGINE", raising=False)
    if request.node.get_closest_marker("integration") is None:
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
        monkeypatch.setattr(engine, "_ambient_orbstack_installed", lambda: False)
        monkeypatch.setattr(engine, "_ambient_rootless_installed", lambda: False)
        monkeypatch.setattr(engine, "_ambient_system_docker_installed", lambda: True)
    engine._reset_for_tests()
    try:
        yield
    finally:
        engine._reset_for_tests()


@pytest.fixture(scope="session")
def qapp() -> Iterator[object]:
    """One offscreen `QApplication` for the whole session (Qt allows exactly one)."""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True, scope="session")
def _no_job_thread_runs_into_interpreter_teardown() -> Iterator[None]:
    """Join every view job's thread at the end of the run, as `main()` does at exit (T764).

    A view job's thread quits through `worker.done -> thread.quit`, a call queued to the GUI
    thread, so a test that builds a view and never pumps the event loop leaves the thread in
    its event loop. Held by `job.in_flight()` into interpreter teardown, that QThread is
    destroyed while running and Qt aborts the run AFTER pytest has printed its summary
    ("QThread: Destroyed while thread '' is still running", rc 134): five files alone did it,
    and the full run passed only because a later test pumped the loop. `wait_all()` quits each
    thread directly. A job still busy past the bound is named here rather than in an abort.
    Since T769 the fixture below joins each test's own threads at that test's end; this one
    is left for what a module fixture started.
    """
    yield
    job = sys.modules.get("yulon.ui.widgets.job")
    holder = getattr(job, "_in_flight", None) if job is not None else None
    if holder is None:
        return
    if not holder.wait_all(timeout_ms=HANG_BOUND_MS):
        raise RuntimeError(
            f"background jobs still running at the end of the run: {holder.still_running()}"
        )


_HELD_BEFORE_THE_TEST: list[list[Any]] = []
"""The threads held when each running guard began, innermost last (read by the helper below)."""


def _held_job_pairs() -> list[tuple[Any, Any, Any]]:
    """Every `(thread, worker, delivery)` `job.in_flight()` holds, running or already ended.

    Read through `sys.modules`, as the session fixture above does: a test that never
    imported the job module cannot have started a job, and importing it here would load Qt
    for every test. An ended thread is still held while its answer has not returned (T771).
    """
    job = sys.modules.get("yulon.ui.widgets.job")
    holder = getattr(job, "_in_flight", None) if job is not None else None
    if holder is None:
        return []
    return list(holder._pairs)


def joining_the_job_threads_left_behind(bound_ms: int) -> Iterator[None]:
    """The body of the fixture below: note what is held, yield to the test, join what it added.

    A plain generator so `test_job_threads_left_behind.py` can drive the very code the
    fixture runs, inside one test, with a bound of its own.
    """
    before = [pair[0] for pair in _held_job_pairs()]
    _HELD_BEFORE_THE_TEST.append(before)
    try:
        yield
    finally:
        popped = _HELD_BEFORE_THE_TEST.pop()
        if popped is not before:
            raise AssertionError("the held-before stack is out of order")
    left = [pair for pair in _held_job_pairs() if not any(pair[0] is t for t in before)]

    # A thread joined directly (an exit join, `wait_all`) has ended with its answer still
    # queued to the GUI thread: it is held, not running, and still a leak (T771).
    def _running(thread: Any) -> bool:
        try:
            return bool(thread.isRunning())
        except RuntimeError:  # its C++ object is already deleted: nothing runs in it
            return False

    left = [pair for pair in left if _running(pair[0]) or pair[2] is not None]
    if not left:
        return
    job = sys.modules["yulon.ui.widgets.job"]
    hung: list[str] = []
    unpumped: list[str] = []
    for thread, worker, delivery in left:
        name = job.in_flight()._labels.get(id(thread)) or job.describe(worker)
        if thread.isRunning():
            thread.quit()
            if not thread.wait(bound_ms):
                hung.append(name)
                continue
        if delivery is None or not delivery.delivered:
            # Its answer was handed over and the thread is only on its way out: that is a
            # test that waited for its job, not a leak. Anything else never got its answer.
            unpumped.append(name)
    if hung:
        pytest.fail(
            f"this test left background jobs running that did not finish within {bound_ms} ms "
            f"of being told to quit (T769): {hung}. Join them in the test's own teardown."
        )
    if unpumped:
        pytest.fail(
            f"this test left background jobs whose answer it never took (T771): {unpumped}. "
            "They are joined now. Build the view with `job_runner=run_inline`, or pump the "
            "event loop until the job's answer has arrived."
        )


@pytest.fixture(autouse=True)
def _job_threads_a_test_leaves_running_are_joined() -> Iterator[None]:
    """Fail a test that leaves a job thread running, and join that thread at its end.

    A view built with real job threads and never pumped leaves each job's thread in its event
    loop: the `worker.done -> thread.quit` call is queued to the GUI thread and nothing
    delivers it. Five files did that alone, and before T764 the run aborted after its
    summary. The session fixture above joined them, but only at the end of the run, so a job
    that HUNG was reported against no test, or against whichever ran last (T769: joined here,
    the hang fails the test that started it). Since T771 every leak fails too, once the last
    leaking files were fixed: a job whose answer the test never took is a test that did not
    wait for what it started, and its answer would land in whichever test pumps next.

    Threads already running when the test began (a module fixture's) are left to their
    owner; the session fixture still joins whatever is left at the end of the run.
    """
    yield from joining_the_job_threads_left_behind(HANG_BOUND_MS)


def take_every_held_answer() -> None:
    """Deliver the answers of job threads that have ALREADY ENDED, right after a test joined
    them directly (`shutdown()`, `wait()`).

    A joined thread has ended but its answer is still queued to the GUI thread; the guard
    above fails the test that leaves it there (T771), so a test that joins pumps it here.
    Never takes a thread still running (an unpumped job is the guard's to fail: draining it
    would switch the guard off) nor one held before the test began (a module fixture's).
    """
    before = _HELD_BEFORE_THE_TEST[-1] if _HELD_BEFORE_THE_TEST else []
    ended = [
        delivery
        for thread, _worker, delivery in _held_job_pairs()
        if delivery is not None and not thread.isRunning() and not any(thread is t for t in before)
    ]
    # Each answer on its own: a pump over the whole queue would deliver a running job's too.
    from PySide6.QtCore import QCoreApplication

    deadline = time.monotonic() + HANG_BOUND
    for delivery in ended:
        while not delivery.delivered:
            if time.monotonic() >= deadline:
                raise AssertionError("a joined job's answer never arrived")
            QCoreApplication.sendPostedEvents(delivery, 0)
            time.sleep(0.005)


def pump_until_every_job_has_answered(what: str) -> None:
    """Pump the GUI loop until every job this test started has ended and its answer is taken.

    The guard above fails a test that leaves one of these unanswered (T771). An answer can
    start more jobs: a status read asked again when the one before was superseded, and that
    answer asks about the import, and so on. So each check looks at what is held NOW, and a
    job that a delivery starts is waited for as well. Bounded as every wait here (`pump_until`),
    and it says what it was waiting for when the bound runs out.
    """
    before = _HELD_BEFORE_THE_TEST[-1] if _HELD_BEFORE_THE_TEST else []

    def settled() -> bool:
        return all(
            not thread.isRunning() and (delivery is None or delivery.delivered)
            for thread, _worker, delivery in _held_job_pairs()
            if not any(thread is t for t in before)
        )

    pump_until(settled, what)


def process_events(ms: int = 50) -> None:
    """Pump the Qt event loop for `ms` milliseconds (lets queued signals deliver)."""
    from PySide6.QtCore import QCoreApplication, QDeadlineTimer, QEventLoop

    deadline = QDeadlineTimer(ms)
    while not deadline.hasExpired():
        QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 10)


HANG_BOUND = 60.0
"""A DEADLOCK BREAKER for every Qt wait in the suite, not an assertion about how fast Qt is.

Every wait that takes this is for a queued signal to cross a thread boundary,
and a healthy run costs milliseconds. Measured on m910q (4 cores) 2026-09-04,
the worst of them --
`test_log_panel.py::test_a_runner_dropped_before_its_thread_runs_does_not_leave_the_worker_dead`,
the one bug-checklist section 33 names -- reported `0.03s call` on an idle box,
and 0.59s to 0.97s in six consecutive runs with 96 CPU spinners beside it as
loadavg climbed from 36 to 98. Sixty seconds is sixty times the worst of those
and two thousand times the idle one, and the spread is what sizes it: a box
loaded 25x over its cores moved this test by a factor of 30, not of 2000.

The number is large on purpose, because the bound is on THIS PROCESS and the
contention is on the BOX. `test_steam_deck_script.py` records what a
stopwatch-sized bound cost: 60 seconds against a run measured at 0.16s went
red under 15-way parallel load, passed 14 of 14 re-run serially, and the run it
happened in was read as a real single failure -- three clean re-runs later a
merge went through on a result nobody had explained. Contention is bounded,
some multiple of a run costing milliseconds; a hang is unbounded, and any
finite bound catches an unbounded wait eventually. (That file keeps its own
`HANG_BOUND`, sized by its own measurements of a bash subprocess.)

Deleting the bounds is not an option. Every wait here is on work whose only way
out is a queued slot on this thread, so a wedged subject with no bound is a
suite that never returns -- which CI reports as a stuck job rather than a red
one. A minute per genuinely wedged test is the price of reporting it as a
failure.

Rejected: a bound proportional to measured load, which needs a calibration step
that is itself load-sensitive -- when it fires you cannot tell a hang from a
starved calibration. And a merely bigger number with no name, which is the same
defect with a bigger constant: what changed is that the argument for the size
travels with it, and that expiry says WHICH of the two happened (`pump_until`).
"""

HANG_BOUND_MS = int(HANG_BOUND * 1000)
"""`HANG_BOUND` for the Qt joins, which are spelled in milliseconds.

Derived rather than typed, so the two cannot drift apart.
"""

PUMP_YIELD = 0.005
"""The CPU `pump_until` hands to the thread it is waiting for. Not a deadline.

Nothing is judged by it, and lengthening it only makes the loop coarser. It is
named because it is the one number here whose size has an argument nobody would
guess: `process_events` busy-spins on `processEvents(AllEvents, 10)`, which
returns immediately on an empty queue, so without a real `sleep` the loop
yields nothing at all -- measured on m910q (4 cores, loadavg 2) 2026-09-04:
one `process_events(20)` made 6684 calls to `processEvents` in 20.0 ms of
wall clock at CPU/wall 1.00, and 5806 in 20.8 ms at 0.85 with the whole suite
running `-n auto` beside it. Five milliseconds against a `process_events(5)`
slice puts the loop at roughly half its time asleep.
"""

PUMPED_HEALTHY = 98
"""Turns per second `pump_until` gets on an unloaded box, measured, not guessed.

m910q (4 cores) 2026-09-04, this exact loop body: **98 turns/s** at loadavg 9,
14 and 22 -- flat, because one `process_events(5)` plus one `PUMP_YIELD` is
about 10 ms of wall clock and the loop is asleep for half of it -- and **24
turns/s** with the whole suite running 14-way beside it at loadavg 83. Later
the same day, after the helper moved here: 98, 98 and 99 turns/s at loadavg 2,
and 84, 94 and 89 turns/s with the whole suite running `-n auto` (four
workers on the four cores) beside it at loadavg 3 -- xdist at its default
width on this box moves the rate by a tenth, not by four.

The factor of four between the two is what makes the rate worth reporting. A
starved run and a wedged subject are told apart by it IN THE REPORT rather than
by re-running, which is the damage bug-checklist section 33 is really about:
the cost of a rare red is not the wasted minute, it is that a real single
failure stops being distinguishable from noise.
"""

JOB_PACE = 0.005
"""How often a fake job yields a line while it waits to be stopped. Not a deadline.

The `time.sleep(JOB_PACE)` inside a test's job source is the JOB'S OWN WORK --
the thing the panel is supposed to stream while it happens -- and nothing is
judged by it. It is named anyway, because the audit below reads every `sleep`
in a file and an unnamed one would be indistinguishable from a bound: the
exclusion that used to let it through ("skip nested defs") also let through
`gate.wait(5.0)` inside a job source, which IS a bound and the one whose
removal the log-panel fix consisted of (measured 2026-09-04 on m910q: with
that exclusion, reverting the fix left the audit at `1 passed`).
"""


def pump_until(done: Callable[[], bool], what: str, *, timeout: float = HANG_BOUND) -> None:
    """Pump the GUI event loop until `done()`, and FAIL saying which way it went wrong.

    A WALL CLOCK, not a number of turns. The log-panel copy of this counted
    iterations until 2026-09-03 and pumped with a bare `processEvents()`, so it
    burned its whole budget in about a second on a loaded box: `processEvents`
    returns immediately on an empty queue, and the worker whose signal the loop
    was waiting for had not been scheduled yet. `sleep` is the thing that
    actually hands the CPU to the worker this loop is waiting for.

    **Expiry is reported here.** The copies this replaced RETURNED on the
    deadline, silently, leaving the caller's own `assert` to say "the job thread
    never exited" -- the sentence of a regression -- whether the thread had
    wedged or the box had simply never scheduled it. Both readings were
    available and neither was supported, so the honest response to a red run
    was to re-run, which is exactly the habit bug-checklist section 33 says
    costs more than the red run itself. The rate below separates them with a
    measurement: see `PUMPED_HEALTHY`. The report is pinned by
    `test_log_panel.py::test_an_expired_pump_says_so_and_reports_how_fast_it_ran`;
    without that test, restoring the silent return left 21 passed (measured
    2026-09-04, m910q).

    `timeout` is keyword-only so the audit can find it: a bound passed
    positionally to a helper whose other arguments are a lambda and a sentence
    cannot be told from them by shape.
    """
    started = time.monotonic()
    deadline = started + timeout
    turns = 0
    while True:
        if done():
            return
        if time.monotonic() >= deadline:
            elapsed = time.monotonic() - started
            rate = turns / elapsed if elapsed else 0.0
            pytest.fail(
                f"{what}: never happened within {timeout}s. The GUI loop was pumped {turns} "
                f"times in {elapsed:.1f}s ({rate:.0f} turns/s, against {PUMPED_HEALTHY}/s "
                "measured on an idle box and 24/s on one running the whole suite 14-way at "
                "loadavg 83). "
                "A rate near the idle figure means the loop ran and the condition never came "
                "true, which is the regression this wait exists to catch; a rate far below it "
                "means the box never scheduled this process, and nothing is wrong with the code."
            )
        process_events(5)
        time.sleep(PUMP_YIELD)
        turns += 1


def join_panel_thread(panel: object) -> None:
    """Join a `LogPanel`'s worker thread WITHOUT pumping the Qt event loop.

    `wait_for_panel()` is the one to want almost always: it pumps, so the job's
    queued `run_finished` reaches its slots and the panel is settled. This one
    is for the rare test that must observe the world in the gap BETWEEN the
    worker exiting and the owner reacting to it -- T74's
    `test_the_suggestion_is_never_created_by_asking_about_it`, which asserts on
    a directory that the view's own finished handling would go on to touch.
    Pump afterwards (`wait_for_panel`) so the queued signal is spent inside the
    test that caused it rather than in whichever test next pumps the shared
    `QApplication`.

    `HANG_BOUND_MS` is the same deadlock breaker `wait_for_panel` takes, and it
    is asserted here for the same reason: a `wait()` whose result is dropped
    turns a hung thread into a mystery in the NEXT assertion.
    """
    assert panel.wait(HANG_BOUND_MS), (  # type: ignore[attr-defined]
        "the panel's job thread never exited"
    )


def wait_for_panel(panel: object, *, timeout: float = HANG_BOUND) -> None:
    """Pump until a `LogPanel`'s job has stopped running, then join its thread.

    The join used to be `panel.wait(1000)` (or 2000) with its result thrown
    away, in three separate copies of this helper, so a box that had not
    finished the job left every assertion after the call reading a
    half-written panel and failing for a reason that named the panel's
    contents rather than the wait. It is `HANG_BOUND_MS` and asserted now:
    whatever went wrong, it is said here.

    Typed as `object` because this module is imported by tests that never load
    a widget; the two attributes used are the `LogPanel` ones.
    """
    pump_until(
        lambda: not panel.running,  # type: ignore[attr-defined]
        "the panel's job stopped running",
        timeout=timeout,
    )
    assert panel.wait(HANG_BOUND_MS), (  # type: ignore[attr-defined]
        "the panel reported the job done but its thread never joined"
    )
    process_events(50)


def spelled_bounds(test_file: str) -> set[str]:
    """Every wall-clock bound written in `test_file`, as the source text of its argument.

    For the audit each Qt test file runs on itself: the set this returns must
    EQUAL the file's list of named bounds, so a typed number, an expression, or
    a sixth name with no docstring behind it fails by not being in the list.
    That equality is the shape `test_steam_deck_script.py` used first, and it
    is stronger than "no literal and only these names" in two ways measured on
    m910q 2026-09-04 against the log-panel audit: `gate.wait(5.0)` inside a
    nested job source, and `timeout=HANG_BOUND * 2`, each left that audit at
    `1 passed`. Both are in the set here; neither is in any allow-list.

    What is read, from every call in the file, nested defs and lambdas
    included (`ast.walk`):

    * a `timeout=` keyword on ANY call -- the spelling `subprocess.run`,
      `Thread.join`, `Event.wait` and the helpers above all share;
    * every positional argument of `time.sleep`, of anything spelled `.wait`,
      `.wait_all` or `.communicate`, and of `.join` on anything but a string literal
      (`"\\n".join(...)` is a string operation with the same spelling, and an
      audit that flagged it would be reporting a genexp as a bound);
    * a call to `time.monotonic` itself, spelled `time.monotonic()`, because a
      deadline built by hand from the clock (`deadline = time.monotonic() +
      5.0`, and there were four of those) has no call argument to read. The
      wait it feeds goes through `pump_until`, which is why no test file needs
      the clock.

    Not read, and stated so the price is known: a bound passed positionally to
    a helper other than those named (`pump_until` and `wait_for_panel` make
    theirs keyword-only for this reason), and a loop bounded by a turn count
    rather than a clock (`for _ in range(50): process_events(20)` -- there were
    two; both went through `pump_until` on 2026-09-04).
    """
    tree = ast.parse(Path(test_file).read_text(encoding="utf-8"))
    spelled: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = ast.unparse(node.func)
        if func == "time.monotonic":
            spelled.add("time.monotonic()")
            continue
        bounds = [keyword.value for keyword in node.keywords if keyword.arg == "timeout"]
        positional_is_a_bound = (
            func == "time.sleep"
            or func.endswith((".wait", ".wait_all", ".communicate"))
            or (
                func.endswith(".join")
                and isinstance(node.func, ast.Attribute)
                and not (
                    isinstance(node.func.value, ast.Constant)
                    and isinstance(node.func.value.value, str)
                )
            )
        )
        if positional_is_a_bound:
            bounds += node.args
        spelled.update(ast.unparse(value) for value in bounds)
    return spelled


@pytest.fixture(autouse=True)
def _no_forced_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """`main._hard_exit` is `os._exit`; reached in-process it would end pytest itself (T113).

    `main()` leaves through it when a background job outlives the exit join.
    Replaced here so a test that reaches it by accident FAILS, naming the seam,
    instead of the run vanishing mid-file with no report. A test that means to
    reach it patches it again; the real one is proved in a child process.
    """
    import main

    def _refuse(code: int) -> NoReturn:
        raise AssertionError(
            f"main._hard_exit({code}) was reached in-process: a background job outlived "
            "the exit join. Patch main._hard_exit in the test if that is the point."
        )

    monkeypatch.setattr(main, "_hard_exit", _refuse)


@pytest.fixture(autouse=True)
def _no_modal_dialogs() -> Iterator[None]:
    """Never let a test block on a modal dialog.

    `QMessageBox.warning()` and friends are modal: called from a slot in an
    offscreen test they wait for a click that never comes, and the whole run
    hangs. Tests that care about a dialog patch it themselves and see their own
    patch (this one is applied first).

    **`exec` is covered as well as the static calls, and that is the point.**
    A dialog can be spelled two ways -- the class method
    `QMessageBox.question(...)`, or an instance plus `box.exec()` -- and only
    the first went through the names above. The moment `_qt_suggestion_asker`
    was rebuilt as an instance so its buttons could be relabelled, this fixture
    stopped covering it and `test_install_asks_for_folders_then_streams_the_installer`
    blocked forever: at zero CPU, with no failure and no output, until something
    killed the run. A guard that promises "never block on a modal" has to cover
    both spellings or it is only a guard against the one somebody happened to
    use first.

    `exec` answers `No` for the same reason `question` does: it is the reply
    that takes no action, so a test that did not opt in cannot be walked through
    a destructive path by the guard itself.

    **Its own `MonkeyPatch`, not the test's (T243).** A test that calls
    `monkeypatch.undo()` -- to put back an `os` function it broke, say -- undid
    this guard too, and the next modal it reached was real. Under the static
    `question()` that had not yet mattered, because each such test patched
    `question` again; once Rebuild and `_confirm()` asked through an instance
    and `exec()`, `test_an_older_press_failing_leaves_the_current_press_waiting`
    sat in a real modal loop until it was killed. The test's own patches still
    win -- they are made later -- and its `undo()` now puts back this guard
    rather than Qt.
    """
    try:
        from PySide6.QtWidgets import QMessageBox
    except ImportError:  # pragma: no cover - Qt-less environments skip UI tests anyway
        yield
        return
    with pytest.MonkeyPatch.context() as guard:
        _disarm_modals(guard, QMessageBox)
        yield


def _qts_own_question() -> object:
    """Qt's own static `QMessageBox.question`, read once, when this module is imported.

    Before any test or this guard has patched it -- and it has to be then. A test's
    `monkeypatch` is set up before the guard (`_no_forced_exit` asks for it first),
    so it is undone after the guard has put Qt's back, and leaves the guard's fake
    on `QMessageBox` for good. Read at each test's start, "Qt's own" was that fake
    from the second test on (cold review, T243: `tests/guard_order_probe.py`).
    """
    try:
        from PySide6.QtWidgets import QMessageBox
    except ImportError:  # pragma: no cover - Qt-less environments skip UI tests anyway
        return None
    return QMessageBox.question


QT_QUESTION = _qts_own_question()
"""Qt's own static `question()`; see `_qts_own_question`."""


def _qts_own(name: str) -> object:
    try:
        from PySide6.QtWidgets import QMessageBox
    except ImportError:  # pragma: no cover
        return None
    return getattr(QMessageBox, name)


QT_WARNING = _qts_own("warning")
QT_INFORMATION = _qts_own("information")
QT_CRITICAL = _qts_own("critical")
"""Qt's own static notices, read at import for the reason `QT_QUESTION` is."""


def _disarm_modals(monkeypatch: pytest.MonkeyPatch, QMessageBox: Any) -> None:  # noqa: N803
    for name in ("warning", "information", "critical", "about"):
        monkeypatch.setattr(QMessageBox, name, lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No)
    # The static convenience methods above are not the only modal in `QMessageBox`:
    # an instance `.exec()` (`QMessageBox(...)`, then `box.exec()`) blocks the same
    # way, but never passes through `question`/`warning`/etc., so it slips past a
    # guard that only fakes the static spellings. Pass 12 rebuilt the suggestion
    # asker onto `box.exec()` and a run that reached it hung the suite for hours.
    # Disarm the slot too, so NO `QMessageBox` modal can block an offscreen run
    # (verified: the class-level `exec` patch takes effect on Shiboken 6.11.2).
    monkeypatch.setattr(QMessageBox, "exec", _answer_like_the_static_question)


def three_way_only(answer: Callable[[Any], object]) -> Callable[[Any], object]:
    """An `exec` fake for a test that answers the three-way boxes; a Yes/No box still goes
    to `question`, as it does under the guard (`_answer_like_the_static_question`).

    For the tests that patch `exec` to answer `ask_update_choice()` or
    `ask_backup_choice()` and `question` to answer the Yes/No questions around
    them: since T243 those Yes/No questions are boxes too, and a bare `exec`
    fake would answer them with the three-way answer.
    """

    def exec_(box: Any) -> object:
        from PySide6.QtWidgets import QMessageBox

        yes_no = QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        if box.standardButtons() in (yes_no, QMessageBox.StandardButton.Ok):
            # A Yes/No question goes to `question`, a one-button notice to the static
            # `warning`/`information`/`critical` a test watches (T355).
            return _answer_like_the_static_question(box)
        return answer(box)

    return exec_


def _answer_like_the_static_question(box: Any) -> object:
    """`exec()` under the guard: a Yes/No box is answered by whatever `question` is now.

    T243 moved the long Yes/No questions (Rebuild, Return to the tested pin,
    `_confirm()`'s and the rest) from the static `QMessageBox.question()` to
    `message_box.ask_yes_no()`, an instance and `exec()`, so that the box can
    fit the screen. Every test that says Yes to one of them says it by patching
    `question`, and the static call's box and this one are the same question:
    the same parent, title, text, buttons and default. So a Yes/No box is handed
    to `question` -- the guard's own No above, or a test's patch -- with exactly
    the arguments the static call took.

    ONLY Yes/No. A three-way box (`ask_backup_choice()`, the install folder
    asker) is not something the static call could ask, so a test that said Yes
    to a Rebuild has not said "back up first" to one of those; they still answer
    `No`, which each of them reads as Cancel.
    """
    from PySide6.QtWidgets import QMessageBox

    ok_only = QMessageBox.StandardButton.Ok
    notice = {
        QMessageBox.Icon.Warning: ("warning", QT_WARNING),
        QMessageBox.Icon.Information: ("information", QT_INFORMATION),
        QMessageBox.Icon.Critical: ("critical", QT_CRITICAL),
    }.get(box.icon())
    if box.standardButtons() == ok_only and notice is not None:
        # T355: a one-button notice (`message_box.show_warning` and its siblings) is the
        # static call's box; tests that watch `QMessageBox.warning` see the same arguments.
        name, qts_own = notice
        static = getattr(QMessageBox, name)
        if static is qts_own:
            return ok_only
        static(box.parentWidget(), box.windowTitle(), box.text())
        return ok_only
    yes_no = QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
    if box.standardButtons() != yes_no or QMessageBox.question is QT_QUESTION:
        # Not the static call's shape, or a test has put Qt's own `question()` back:
        # handing the box to that would open a real modal, the one thing this guards.
        return QMessageBox.StandardButton.No
    return QMessageBox.question(
        box.parentWidget(),
        box.windowTitle(),
        box.text(),
        box.standardButtons(),
        box.standardButton(box.defaultButton()),
    )


def _the_running_qapplication() -> object | None:
    """The process's QApplication if a test already made one; never makes one itself.

    Headless tests (`--provision` must not need Qt) import nothing from PySide6,
    so this reads `sys.modules` rather than importing it.
    """
    widgets = sys.modules.get("PySide6.QtWidgets")
    if widgets is None:
        return None
    return widgets.QApplication.instance()


def _address(widget: Any) -> int:
    import shiboken6

    return int(shiboken6.getCppPointer(widget)[0])


def top_level_widget_snapshot() -> dict[int, weakref.ref[Any]]:
    """Every live top-level widget, by C++ address, with a WEAK reference to its wrapper.

    Weak, because a strong reference to a Python-owned widget is what keeps it
    alive: the snapshot would itself be the leak it is there to find.

    The address alone is not an identity. Qt reuses a freed widget's address,
    so a widget a test makes where a snapshotted one used to be would pass for
    it and be spared. The weak reference tells them apart: the entry counts only
    while it still returns that very wrapper. A widget Qt made for itself may
    lose its wrapper as soon as this returns, so its entry can go dead while the
    widget lives; the `createdByPython` filter below, not the snapshot, is what
    spares those.
    """
    app = _the_running_qapplication()
    if app is None:
        return {}
    from PySide6.QtWidgets import QApplication

    return {_address(w): weakref.ref(w) for w in QApplication.topLevelWidgets()}


def _was_in(before: Mapping[int, weakref.ref[Any]], widget: Any) -> bool:
    then = before.get(_address(widget))
    return then is not None and then() is widget


def destroy_the_widgets_left_behind(before: Mapping[int, weakref.ref[Any]]) -> int:
    """Delete every orphan top-level widget Python made that was not alive in `before`.

    Returns how many it deleted. Three filters, each keeping something alive
    that is not a test's leftover:

    - in `before` (same address AND same wrapper): alive when the test started,
      so a longer-scoped fixture's (`test_main.py`'s module-scoped `_app_window`
      is built before any function-scoped fixture, so it is always in the
      snapshot);
    - `parentWidget()` set: a dialog or menu is a top-level WINDOW with a parent,
      and its parent decides when it goes;
    - not `createdByPython`: a widget Qt made for itself is Qt's to delete (a
      `QCompleter`'s popup is parentless, and the completer deletes it).

    `deleteLater` plus a DeferredDelete-only `sendPostedEvents`, not
    `processEvents()`: the deletion happens here, and no other queued event gets
    delivered after the test's own assertions finished.
    """
    app = _the_running_qapplication()
    if app is None:
        return 0
    import shiboken6
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication

    left = [
        w
        for w in QApplication.topLevelWidgets()
        if w.parentWidget() is None and shiboken6.createdByPython(w) and not _was_in(before, w)
    ]
    for widget in left:
        widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    return len(left)


def destroying_what_is_left_behind() -> Iterator[None]:
    """The body of both fixtures below: snapshot, yield to the test or module, delete the rest.

    A plain generator so `test_leaked_widgets.py` can drive the very code the
    fixtures run, inside one test, without depending on test order.
    """
    before = top_level_widget_snapshot()
    yield
    destroy_the_widgets_left_behind(before)


@pytest.fixture(autouse=True)
def _widgets_a_test_leaves_behind_are_destroyed() -> Iterator[None]:
    """Delete the top-level widgets a test orphaned, so the next app-wide restyle stays cheap.

    T109. Most views connect a child's signal to a lambda that captures the view
    (`button.clicked.connect(lambda: self.start_install(e))`). That is a cycle
    through C++ that Python's collector cannot see, so every `CatalogView`,
    `ControllerView` and `LogPanel` a test built stayed alive for the rest of the
    run: measured 2026-09-24, 29,422 live widgets by the middle of
    `test_controller_view.py`. `QApplication.setStyleSheet` and `setStyle`
    re-polish every live widget, and the two app-level tests in `test_theme.py`
    spent 146 s and 148 s there on the laptop (304 s and 266 s on m910q).

    Autouse fixtures in this file are set up before, and so torn down after, a
    test module's own function fixtures: a fixture that stops a view's threads
    in its teardown has done so before this one deletes the view.
    `test_leaked_widgets.py` holds this to what it deletes and what it spares.
    """
    yield from destroying_what_is_left_behind()


@pytest.fixture(autouse=True, scope="module")
def _widgets_a_module_leaves_behind_are_destroyed() -> Iterator[None]:
    """The same, once per module, for what a module-scoped fixture built.

    The per-test fixture cannot touch a module-scoped fixture's widget: pytest
    builds it before any function fixture, so it is in every test's snapshot.
    That is right while the module runs and wrong after. `test_main.py`'s
    `_app_window` is stopped by its own teardown and was never deleted, so one
    `main._Window` carried 12,731 widgets into every later module (measured
    2026-09-24, T109).

    Autouse and module-scoped, so pytest sets it up before a module's own
    module fixtures and tears it down after them: `_app_window`'s teardown has
    stopped the window's threads (`main._stop_background_threads`) before this
    deletes the window.
    """
    yield from destroying_what_is_left_behind()


@pytest.fixture(autouse=True)
def _no_test_leaves_the_application_restyled() -> Iterator[None]:
    """Fail the test that leaves the `QApplication`'s style sheet or palette changed (T212).

    There is one `QApplication` for the whole session, so an app-wide restyle a
    test does not undo is felt by every later test, in whichever file happens to
    run next. `test_theme.py` themed the app and left it themed, and the theme's
    touch-target floor grew `test_gamepad_keyboard.py`'s fixed-size buttons from
    60x20 to 98x50: four navigation tests failed, but only in that order.

    Put back and failed, rather than only put back, so the leak is named at the
    test that made it and not found later as a mystery in somebody else's file.
    Read only when a `QApplication` exists: a test that never imported Qt cannot
    have restyled one, and importing it here would load Qt for every test.
    """
    widgets = sys.modules.get("PySide6.QtWidgets")
    app = widgets.QApplication.instance() if widgets is not None else None
    if app is None:
        yield
        return
    from PySide6.QtGui import QPalette

    sheet, palette = app.styleSheet(), QPalette(app.palette())
    yield
    changed = [
        what
        for what, same in (
            ("style sheet", app.styleSheet() == sheet),
            ("palette", app.palette() == palette),
        )
        if not same
    ]
    if not changed:
        return
    app.setStyleSheet(sheet)
    app.setPalette(palette)
    pytest.fail(
        f"this test left the application's {' and '.join(changed)} changed. Every later test "
        "in the session inherits it (T212); put it back in the test's own teardown."
    )


UNGUARDED_HTTPS_GET = upstream.https_get
"""The real GET, kept for the one test that proves it is verified and capped."""


@pytest.fixture(autouse=True)
def _no_unit_test_asks_github(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any test that would reach GitHub through `upstream.https_get` fails, loudly (T124).

    Every network read T124/T126 add goes through that one function: the
    `Seams.upstream_get` default looks it up at call time for exactly this
    reason. AssertionError, not OSError, because every caller turns an OSError
    into "no network" -- which would let a forgotten double pass as a quiet
    "nothing new".
    """

    def refuse(url: str, accept: str) -> bytes:
        raise AssertionError(f"a test asked GitHub for {url}; give it a double")

    monkeypatch.setattr(upstream, "https_get", refuse)


@pytest.fixture(autouse=True)
def _no_unit_test_asks_github_for_a_release(monkeypatch: pytest.MonkeyPatch) -> None:
    """An `Applier` built without a `newest_release` seam asks GitHub; no test may (T126).

    Found by the suite itself: the addon install tests built a bare `Applier`
    for `tortoise-bots-manager`, which follows its releases since T126, and
    passed -- having resolved the REAL newest release over the network. One of
    them then failed only because the real commit was not in its local origin.
    A test that needs a release passes the seam; one that forgot fails here,
    loudly, instead of depending on GitHub.
    """

    def refuse(slug: str) -> None:
        raise AssertionError(
            f"a test asked GitHub for the newest release of {slug}; pass `newest_release=`"
        )

    monkeypatch.setattr(apply_module, "_github_newest_release", refuse)


@pytest.fixture(autouse=True)
def _no_unit_test_asks_the_coa_client_site(monkeypatch: pytest.MonkeyPatch) -> None:
    """Update client's network reads go through `coa_client._network`; no test may (T825).

    The Server tab of a Conquest of Azeroth server checks the client manifest when it
    opens, so a view test that forgot a double would otherwise ask the real site.
    """
    from yulon import coa_client

    def refuse(url: str, *_a: object, **_k: object) -> None:
        raise AssertionError(f"a test asked the CoA client site for {url}; give it a double")

    monkeypatch.setattr(coa_client, "_network", refuse)


REAL_DATABASE_VOLUME = docker_module.database_volume
"""The real `docker.database_volume`, for the tests that ask Docker's double about the database."""


@pytest.fixture(autouse=True)
def _no_unit_test_asks_whether_the_database_is_there(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every Start asks Docker whether the database is there (T377); a unit test hears nothing.

    `docker.database_volume()` is the first question `database_presence.take_reading()`
    asks, and None -- no volume named -- makes the reading `unknown` before
    anything else is asked. `unknown` changes nothing: the Start goes on as it
    did before T377, so every test written about something else keeps testing
    that, through doubles that never answered `compose config`. The tests
    about the question itself put the real one back with `real_database_read`.
    """
    monkeypatch.setattr(docker_module, "database_volume", lambda *_a, **_k: None)


REAL_IMAGE_REFUSAL = server_build_gone.refusal_before_start
"""The real `server_build_gone.refusal_before_start`, for the tests about Start's image check."""


@pytest.fixture(autouse=True)
def _no_unit_test_asks_whether_the_image_is_there(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every Start asks Docker whether the built image is there (T627); a unit test hears nothing.

    No refusal lets the Start go on as it did before T627, so every test written about
    something else keeps testing that. The tests about the question put the real one back
    with `real_image_read`.
    """
    monkeypatch.setattr(server_build_gone, "refusal_before_start", lambda *_a, **_k: None)


@pytest.fixture
def real_image_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo `_no_unit_test_asks_whether_the_image_is_there` for a test about the question."""
    monkeypatch.setattr(server_build_gone, "refusal_before_start", REAL_IMAGE_REFUSAL)


@pytest.fixture
def real_database_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo `_no_unit_test_asks_whether_the_database_is_there` for a test about the question."""
    monkeypatch.setattr(docker_module, "database_volume", REAL_DATABASE_VOLUME)


REAL_LEFT_TOOL_READ = docker_module.tool_containers_left_running
"""The real `docker.tool_containers_left_running`, for the tests about that question."""


@pytest.fixture(autouse=True)
def _no_claim_sweep_outlives_its_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """A claim given up while it came up is looked for in the background (T543).

    That thread outlives the test that started it, and would then ask whatever docker
    the next test has -- or the real one. Unit tests sweep for no time; the test about
    the sweep sets its own.
    """
    monkeypatch.setattr(docker_module, "_CLAIM_SWEEP_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def _no_unit_test_asks_for_tool_containers_left_running(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every Re-extract asks Docker for extraction containers an earlier Yu'lon left (T303).

    `docker ps`, before anything moves and again before old map data is put back; a unit
    test hears none, so the tests written about something else keep testing that. The
    tests about the question put the real one back with `real_left_tool_read`.
    """
    monkeypatch.setattr(
        docker_module,
        "tool_containers_left_running",
        lambda *_a, **_k: docker_module.StillWriting(),
    )


@pytest.fixture
def real_left_tool_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo `_no_unit_test_asks_for_tool_containers_left_running` for a test about it."""
    monkeypatch.setattr(docker_module, "tool_containers_left_running", REAL_LEFT_TOOL_READ)


@pytest.fixture(autouse=True)
def _classic_mysql_client_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer the client probe without touching the seam the tests assert on.

    `apply.mysql_client()` asks the database container whether it has `mysql` or
    only `mariadb` (mariadb:11 dropped the mysql* symlinks). That probe is a
    `docker exec` like every other call in these modules, so left real it would
    appear in argv assertions that are about SQL. Answering None here means the
    classic names are used, which is what every test written before the probe
    existed expects; `test_apply.py` drives the resolver itself directly.
    """
    monkeypatch.setattr(apply_module, "_probe_client", lambda container, candidates: None)
    apply_module._client_cache.clear()


DOCKER_ARGV0S = ("docker", "docker.exe", "wsl", "wsl.exe")
r"""Every argv[0] `docker._docker()` can produce, so the guard below knows one when it sees one.

`platform.docker_prefix()` answers `["docker"]`, an absolute
`...\resources\bin\docker.exe`, or `["wsl", "-d", <distro>, "--exec", "docker"]`.
The guard matches on the BASENAME, so the pinned Windows path is caught too.
"""


def argv_reaches_the_docker_cli(command: object) -> bool:
    """Does this argv start a docker CLI? The one rule the guard below is built on.

    Public and named so a test can drive the RULE rather than the fixture: an
    autouse fixture that refuses something is very hard to prove is doing
    anything at all, and until 2026-09-05 nothing proved this one. See
    `tests/test_docker_guard.py`.
    """
    if not isinstance(command, (list, tuple)) or not command:
        return False
    # `PureWindowsPath` on every host, not `Path`. `Path` is the RUNNING
    # platform's flavour, and on Linux a Windows argv[0] has no separator it
    # recognises: `Path(r"C:\Program Files\Docker\resources\bin\docker.exe").name`
    # is that whole string there, so the pinned Windows spelling the guard's
    # docstring claims to catch would sail through on the box this suite
    # actually runs on. Windows flavour splits on both `/` and `\`, so it is
    # right for either shape.
    return PureWindowsPath(str(command[0])).name.lower() in DOCKER_ARGV0S


@pytest.fixture(autouse=True)
def _no_unit_test_holds_a_real_distro_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail a test that would spawn or end a real WSL hold (T132).

    `wsl.hold()` starts a DETACHED `wsl.exe -d <distro> --exec ... sleep infinity`
    that is built to outlive the process that made it. On a Windows machine with
    WSL - a CI runner, a developer's box - a test that reached it through
    `Controller.start()` would leave a real distro pinned open after the suite.
    Tests that mean to exercise `hold()`/`release()` hand them their own
    `popen=`/`run=`, which never reaches these.
    """
    from yulon import wsl

    def refuse(argv: object, **kwargs: object) -> None:
        pytest.fail(f"a test reached a real WSL hold or release: {argv!r}")

    monkeypatch.setattr(wsl, "_spawn", refuse)
    monkeypatch.setattr(wsl, "_run_release", refuse)


@pytest.fixture(autouse=True)
def _no_unit_test_binds_a_real_host_port_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every Start binds this server's host ports first (T671); a unit test's are free.

    Without this, a test driving `Controller.start()` would bind 3724, 8085 and 3306 on
    the machine running the suite, and fail wherever one is taken. The tests about the
    probe itself (`tests/test_start_ports.py`) put the real `platform.bind_tcp` back.
    """
    from yulon import controller

    monkeypatch.setattr(
        controller,
        "bind_host_port",
        lambda host, port: platform.PortBind(host, port, "free", "not bound in a unit test"),
    )


@pytest.fixture(autouse=True)
def _no_unit_test_starts_a_real_game(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail a test that would start a real WoW client through Play (T181).

    `play_launch.launch()` starts the game DETACHED, so a test that reached it
    without its own `popen=` would leave a Wine or Proton session running on the
    test box after the suite, or a `Wow.exe` window on a Windows runner.
    """
    from yulon import play_launch

    def refuse(argv: object, **kwargs: object) -> None:
        pytest.fail(f"a test reached a real game launch: {argv!r}")

    monkeypatch.setattr(play_launch, "_spawn", refuse)


@pytest.fixture(autouse=True)
def _no_unit_test_talks_to_a_real_docker_daemon(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail a non-integration test that reaches `docker` through `runner`.

    A unit test that shells out is not a unit test: it is slow, it answers
    differently on a box with Docker than on one without, and on the owner's
    laptop a single `docker` invocation auto-starts Docker Desktop's WSL2 VM
    (~2.4 GB) — the failure mode that crashed his PC on 2026-09-01 and the
    reason this suite is run on a test box at all.

    The reach is easy to add by accident and invisible once added, because a
    real `docker inspect` against a container that does not exist returns a
    perfectly usable "no" — which is what the test wanted anyway. The wait this
    file's `test_ready_budget.py` covers acquired exactly that: the management
    waits went through `native.wait_ready_quietly()`, whose first act is a state
    read, and every test that patched only `docker.wait_ready_for` started
    inspecting a container on the box running the suite.

    `runner.run`/`runner.stream` rather than `docker._docker`, because `_docker`
    is where the argv is BUILT and the tests that assert argv shape patch below
    it. Only docker argv is refused; every other subprocess (git, wsl-less
    shells) still runs, so this cannot quietly disable a test that was never
    about docker.

    TWO OF THE THREE ROUTES, and the third is named rather than implied. `docker.py`
    reaches the CLI through `runner.run()`, through `runner.stream()`
    (`run_attached()` at docker.py:2518, `follow_logs()` at :2351) and through a
    bare `subprocess.Popen` in `exec_stdin()` (docker.py:3338). `stream` was
    added here on 2026-09-05 after a review pointed out the guard covered one
    route and the commit message claimed all of them; adding it changed no
    result (m910q, whole suite, 0 failures either way), so what it buys is the
    NEXT accidental reach, not a defect today. `exec_stdin()` is still open:
    patching `subprocess.Popen` for the whole suite would catch every unrelated
    child process this repo spawns, and that is a bigger decision than a guard.
    """
    if request.node.get_closest_marker("integration"):
        return
    from yulon import runner

    real_run, real_stream = runner.run, runner.stream

    def refuse(command: object) -> None:
        if argv_reaches_the_docker_cli(command):
            pytest.fail(
                f"a unit test shelled out to the real docker CLI: {command!r}. "
                "Patch the seam the code under test reads (docker.container_state, "
                "docker._logs, native._world_output, or the installer's seams) instead."
            )

    def guarded(
        command: list[str], *args: object, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        refuse(command)
        return real_run(command, *args, **kwargs)  # type: ignore[arg-type]

    def guarded_stream(command: list[str], *args: object, **kwargs: object) -> object:
        # NOT a generator function. `runner.stream()` is one, and a `def` with a
        # `yield` in it runs no code at all until the first `next()` — the
        # refusal would then fire wherever the caller happened to iterate, or
        # not at all for a caller that builds the generator and drops it.
        refuse(command)
        return real_stream(command, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(runner, "run", guarded)
    monkeypatch.setattr(runner, "stream", guarded_stream)


@pytest.fixture
def a_world_container_that_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """`native._world_output()` answering "up, never restarted, printing", with no daemon.

    For the tests whose subject is a ready wait's ARGUMENTS. Since 2026-09-04 a
    management wait polls in windows and reads the container's state and log
    between them (`native.wait_ready_quietly`), so patching `wait_ready_for`
    alone no longer covers everything the call touches: the state read is the
    FIRST thing it does, before any window, and it went to whatever docker the
    box running the suite had. Four tests were doing that until 2026-09-05 —
    `docker inspect t-world`, `ac-worldserver`, `tbc-mangosd`,
    `tortoise-mangosd` — and passing.

    A constant, and a benign one: every test that takes this fixture also makes
    the wait answer True on its first window, so nothing is decided by the
    reading. A test ABOUT the reading builds its own (see
    `tests/test_ready_budget.py`, where `FakeWorld` is the machine).

    Since T71 the wait keeps reading this constant for a grace window after the
    banner — an unchanging "up, never restarted" world, which is what that watch
    calls still up — and it sleeps between polls. `time.sleep` goes with the
    reading for that reason: without it these tests answer the same and take
    `READY_GRACE_SECONDS` of real wall clock EACH to do it (four games to a test
    in `test_controller_view.py`, so four minutes for one assertion about
    arguments).
    """
    from yulon.catalog import native

    monkeypatch.setattr(
        native,
        "_world_output",
        lambda spec, **_kwargs: native.WorldOutput(
            # Every family's ready marker: one fixture answers for all four
            # games, and T71's watch asks each of them whether THIS run's log
            # still holds its own banner (a log without it is a container that
            # restarted since). `_world_output()` really does return the whole
            # of the current run, banner included.
            text="loading\nready...\nAvg Diff: 15ms\nWorld server is up and running",
            restarts=0,
            status="running",
        ),
    )
    monkeypatch.setattr(native.time, "sleep", lambda seconds: None)


@pytest.fixture
def the_compose_project_is_not_pinned(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """`docker.pin_project_name()` recorded instead of run. Returns what it was asked to pin.

    `catalog_view._pin_compose_project()` runs at the end of every successful
    install and shells out to `docker compose config --format json` to learn
    what compose is calling the project. Four GUI tests whose subject is a
    BUTTON reached the box's daemon through it (measured m910q 2026-09-05); on
    a box with no docker they were passing through the best-effort `except`
    instead, which is a third behaviour again. Neither is the button.
    """
    from yulon import docker

    pinned: list[Path] = []
    monkeypatch.setattr(
        docker, "pin_project_name", lambda server_dir, **_kw: pinned.append(server_dir)
    )
    return pinned


@pytest.fixture(autouse=True)
def _no_login_key_watch_survives_a_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """A watch one test started is never "still running" for the next (T888, testing.md 6).

    `forever_key` and `forever_keywatch` keep their started watches in a module-level dict
    keyed by the client folder. A watch a test starts is its own business; one it leaves in
    that dict makes the next Play on the same folder believe its watch is live and skip
    starting one, and the thread behind the entry is not real. Replaced rather than
    cleared, so a test that keeps its own copy still sees what it put there.
    """
    from yulon import forever_key, forever_keywatch

    monkeypatch.setattr(forever_key, "_WATCHES", {})
    monkeypatch.setattr(forever_keywatch, "_WATCHES", {})


@pytest.fixture(autouse=True)
def _no_save_wait_runs_on_the_real_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stop's wait for a saving world never sleeps, and its clock moves 2 s a look (T384).

    `docker.save_then_stop_the_world()` waits up to `WORLD_SAVE_CEILING_SECONDS` (30 minutes)
    for a world it has seen running and cannot read the traffic of. A test's fake docker that
    answers "running" to every inspect and nothing to every exec is exactly that world, and on
    the real clock it would hold the run for half an hour instead of failing on its argv. The
    tests of the wait itself (`test_stop_saves_before_exit.py`) set their own clock.
    """
    from yulon import docker

    ticks = iter(range(0, 10**9, 2))
    monkeypatch.setattr(docker, "_save_clock", lambda: float(next(ticks)))
    monkeypatch.setattr(docker, "_SAVE_POLL_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def _no_stop_types_at_a_real_console(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stop of a world that saves first never runs a real `docker attach` (T410, T411).

    `docker.save_then_stop_the_world()` types `saveall` at a Centurion or Tortoise
    console through the console transport, which opens a pty and starts the docker
    CLI with `subprocess.Popen` -- outside the `runner.run` every stop test fakes.
    Here it fails as a console this host cannot reach does, so such a stop says
    `SAVE_FIRST_NOT_ASKED` and goes on. The tests of the save itself
    (`test_stop_saves_before_exit.py`) put their own console in its place.
    """
    from yulon import docker
    from yulon.controller_wow_wotlk.console import ConsoleError

    def unreachable(command: str, **_kw: object) -> object:
        raise ConsoleError(f"no console in the test suite ({command!r} was not typed)")

    monkeypatch.setattr(docker, "_console_send", unreachable)
    # T496: the command channels the wiring registers for a stop are this test's alone.
    monkeypatch.setattr(docker, "_save_channels", {})


@pytest.fixture(autouse=True)
def _no_server_reservation_runs_at_a_real_docker() -> Iterator[None]:
    """A lifecycle command or a press makes no real server reservation (T568).

    `docker.server_claim()` is a `docker run` that the daemon arbitrates, and an engine or
    controller test that fakes `docker.compose` fakes nothing it would answer. Off here; the
    tests of the reservation itself (`test_server_claim.py`, `test_server_reservation.py`)
    switch `RESERVATIONS_ON` on against `support_fake_docker`, and a guard test pins that the
    default the app ships with is on.
    """
    from yulon import docker

    # Not through `monkeypatch`: a test that calls `monkeypatch.undo()` part-way (several do)
    # would switch the reservations back on under the rest of it.
    was = docker.RESERVATIONS_ON
    docker.RESERVATIONS_ON = False
    yield
    docker.RESERVATIONS_ON = was


@pytest.fixture(autouse=True)
def _no_machine_probes_in_the_support_file(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """`system-info.txt` (T636) asks Docker and the OS how big the machine is; no unit test does.

    Patched where `system_info` looks them up, so a test that hands its own
    `machine=`/`engine=` (or calls `machine.machine_lines` itself) is untouched.
    """
    if request.node.get_closest_marker("integration"):
        return
    from yulon.support import sources

    monkeypatch.setattr(sources, "docker_size", lambda distro: None)
    monkeypatch.setattr(sources, "machine_lines", lambda: ["CPU: test"])


@pytest.fixture(autouse=True)
def _an_uninstall_finds_no_movement_map_container(monkeypatch: pytest.MonkeyPatch) -> None:
    """An `Uninstaller` that was not given the T854 seams asks no real Docker for tool containers.

    Its default lists this install's running `yulon-extract-*` containers before anything is
    removed, and no unit test may reach the real CLI. `test_uninstall_stops_movement_map_job.py`
    passes its own seams over a fake daemon.
    """
    from yulon import purge

    monkeypatch.setattr(purge.Uninstaller, "_real_tool_containers", lambda self, projects: [])
