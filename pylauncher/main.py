"""Entry point for the Yu'lon launcher (PySide6).

Wires the pieces together and nothing more: logging into `config_dir()`,
the catalog tab (CatalogView over a shared LogPanel) and one ControllerView
tab per remembered install (`state.json`). New installs reported by the
catalog view are remembered and get a tab. Everything else lives in `yulon/`.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from yulon import platform
from yulon.log import configure, file_log_problem, get_logger, use_utf8_streams

if TYPE_CHECKING:  # `yulon.state` pulls in pydantic; `--provision` must not pay for it.
    from PySide6.QtWidgets import QMainWindow, QSplitter, QTabWidget

    from yulon import forever_play
    from yulon.state import AppState, KnownInstall
    from yulon.ui.catalog_view import CatalogView
    from yulon.ui.widgets.log_panel import LogPanel
    from yulon.ui.widgets.update_bar import UpdateBar

logger = get_logger(__name__)

DEFAULT_WINDOW_SIZE = (1280, 800)
"""The size the window opens at, and the width every tab has to fit into.

The reference resolution the whole theme scales from (owner answer): font sizes
and control spacing are sized for this width and scale proportionally when the
window is narrower or wider (`yulon/ui/theme.py`'s responsive scale).

A named constant rather than a literal at the `resize()` call because it is the
budget the catalog tiles are measured against: `test_catalog_view.py` asserts
that every Install button is inside the viewport at exactly this width, and a
test that carried its own copy of the number would keep passing if someone
shrank the window.
"""


MINIMUM_WINDOW_SIZE = (960, 640)
"""The smallest the window can be dragged to, and the hardest case for any tab.

Named for `DEFAULT_WINDOW_SIZE`'s reason and T73's: the Modules tab's layout is
asserted at BOTH ends of the range a user can put the window in, and a test
carrying its own copy of this pair would keep passing if someone lowered the
floor -- the size at which a stretch factor stops mattering and the minimum
heights are all there is.

**600 until T85, and it was a promise the Modules tab could not keep.** With the
"A rebuild is owed" banner on screen -- which is the state a user is in for as
long as it takes them to press Rebuild, and the state gate round 6 photographed
-- that tab owes 68px more than it does without one, and 600 is short of it by
more than the whole of `_TabFit`'s ladder: measured themed with a job's log and a
populated report, the tab had 426px and needed 474 with the log folded, the
report folded and the list at `_LIST_FLOOR_FLOOR`. Everything past the ladder is
paid in cut text, and it was paid by the two widgets that have no other way to be
shorter -- the wrapped action bar drawn 82px of its 106 with `Rebuild the
server…` sliced through, and the custom-module card 82 of 122 with both its
buttons below its own edge.

The number is MEASURED and not chosen: swept width by width with the banner up,
the smallest height at which nothing is cut is 634 at 960 wide and rises to 637
between 1090 and 1110, where the theme's font is largest among the widths that
still wrap the bar. 640 is that worst case with three pixels of headroom, so a
font that grows by a pixel is a red test rather than a clipped toolbar. Above
1120 the bar is one line again and the whole question goes away.
"""


_CATALOG_MIN_WIDTH = 420
"""Narrowest the catalog pane may become, in pixels.

Sized to the widest game tile plus its scrollbar, measured 2026-09-02: below
this the tile text clips mid-word and the Install button leaves the viewport.
It is a floor for the splitter, not a preference -- the pane is free to be
wider, and the user is free to drag it.
"""


SHOWN_URL_CHARS = 200
"""How much of a URL the update bar prints before the middle is elided.

The bar is one elided line, and a link from a release body has no length this
app can promise. The whole URL still goes on the clipboard, which is what a
player actually uses (T90, third review).
"""

ABSURD_URL_CHARS = 2000
"""Past this, a link is refused outright rather than shown or copied."""


PANEL_JOIN_MS = 5000
"""How long the exit waits for each log panel's job after asking it to stop."""

UPDATE_JOIN_MS = 8000
"""How long the exit waits for the launch update check's thread."""

UPDATE_CHECK_LABEL = "the launch update check"
"""What the exit log calls the update check's thread: its hold and its join use this one string."""

EXIT_JOIN_MS = 8000
"""How long the exit waits for background jobs nobody else joined (`in_flight().wait_all`).

A job still running after it is left running, and the process leaves through
`_leave_with_jobs_still_running()` rather than Qt's teardown (T113).
"""


def _hard_exit(code: int) -> NoReturn:
    """`process_end.end_now`, behind a name a test can replace (T113).

    That is `os._exit`, except on Windows, where `os._exit` ran every DLL's exit
    code and kept the process alive up to ~40 s after "Quit anyway" (T709).
    `conftest.py` replaces it for every in-process test: reached for real, it
    would end pytest itself. The one test that needs the real thing runs the
    app in a child process, where no conftest applies.
    """
    from yulon import process_end

    process_end.end_now(code)


def _short(url: str) -> str:
    """`url` with its middle replaced by an ellipsis, so both ends stay readable.

    The ends are the parts that say anything: the host at the front, and the
    file name at the back.
    """
    if len(url) <= SHOWN_URL_CHARS:
        return url
    keep = (SHOWN_URL_CHARS - 1) // 2
    return f"{url[:keep]}…{url[-keep:]}"


def build_catalog_tab(
    window: QMainWindow, catalog_view: CatalogView, log_panel: LogPanel
) -> tuple[QTabWidget, UpdateBar, QSplitter]:
    """Wire the window's central widget, tab bar and the Catalog tab's splitter.

    Extracted out of `build_window()` (T28 round 2 review) so a test can lay
    the real catalog tiles out inside the SAME chrome the running app gives
    them, rather than a bare `QSplitter` that skips it. The width a tile
    actually gets is not just "half the window": the tab bar's own frame, the
    central widget's `QVBoxLayout`, and the splitter's `setCollapsible(0,
    False)` / stretch-factor / `setMinimumWidth(_CATALOG_MIN_WIDTH)` rules all
    eat into or bound that budget before a single tile is measured, and a
    fixture that reconstructs only the splitter is measuring a window that
    does not exist (round 1's mistake — it happened not to matter for the
    first two tests, and there was no reason to expect that to keep holding).

    Returns `(tabs, update_bar, splitter)`. `build_window()` itself only needs
    the first two afterwards — `tabs` to add controller tabs and record on the
    window's `tabs` property, `update_bar` for the update host — but a test
    needs the `splitter` too, to drive it across the width range the user can
    actually drag it to (`test_catalog_view.py`'s width matrix). `central` and
    `column` are wiring with nothing left to read once this returns.

    The header goes onto the window as its `header` property rather than into
    this tuple (T90). `build_window()` is the only caller that wants it — for
    `add_action()`, the home of the "Check for Yu'lon updates" button — and a fourth
    element would be a fourth thing for every OTHER caller to name and ignore.
    A property holds a QObject by pointer, which is safe here for the reason
    `_Window`'s docstring gives about lists: only a Python container is copied.
    """
    from PySide6.QtCore import QSize, Qt
    from PySide6.QtWidgets import QSplitter, QTabWidget, QVBoxLayout, QWidget

    from yulon.ui.icons import get_tab_icon
    from yulon.ui.sidebar import SidebarRail, TopMenuBar
    from yulon.ui.widgets.update_bar import UpdateBar

    tabs = QTabWidget(window)
    tabs.setObjectName("sidebar-tabs")
    # Before any tab exists: `setTabBar` is only honoured on an empty widget.
    tabs.setTabBar(SidebarRail(tabs))
    tabs.setTabPosition(QTabWidget.TabPosition.North)
    tabs.tabBar().hide()
    tabs.setIconSize(QSize(18, 18))
    tabs.setUsesScrollButtons(True)
    tabs.setElideMode(Qt.TextElideMode.ElideNone)
    central = QWidget(window)
    column = QVBoxLayout(central)
    column.setSpacing(0)
    # The app's identity banner, styled like a Dadcraft title bar
    # with golden filigree and a realm gem. `DadcraftHeader` was authored as a
    # decoration but was only ever exercised by tests; this is its home.
    from yulon.ui.widgets.dadcraft_decorations import DadcraftHeader

    header = DadcraftHeader(parent=central)
    win_theme = window.property("yulon_theme")
    if isinstance(win_theme, str) and win_theme:
        header.set_theme(win_theme)
    column.addWidget(header)
    window.setProperty("header", header)
    top_menu = TopMenuBar(tabs, parent=central)
    if isinstance(win_theme, str) and win_theme:
        top_menu.apply_theme(win_theme)
        catalog_view.apply_theme(win_theme)
    header.add_action(top_menu)
    window.setProperty("top_menu", top_menu)
    update_bar = UpdateBar(central)
    column.addWidget(update_bar)
    column.addWidget(tabs, 1)
    window.setCentralWidget(central)

    splitter = QSplitter(Qt.Orientation.Vertical)
    splitter.setObjectName("catalog-splitter")
    splitter.addWidget(catalog_view)

    console_tabs = QTabWidget()
    console_tabs.setObjectName("catalog-console-tabs")
    console_tabs.setIconSize(QSize(16, 16))
    console_tabs.addTab(log_panel, get_tab_icon("console"), "Install log")
    toggle_btn = catalog_view.toggle_console_button

    def _set_console_visible(visible: bool) -> None:
        console_tabs.setVisible(visible)
        toggle_btn.setText("▼ Hide install log" if visible else "▲ Show install log")
        if visible:
            # 55/45 rather than a fixed 170 px: the log and its strip get room
            # to be read at any window height (T195 C31). Proportions, because
            # `setSizes` spreads its total over whatever height the splitter has.
            splitter.setSizes([55, 45])

    def _toggle_console() -> None:
        _set_console_visible(console_tabs.isHidden())

    toggle_btn.clicked.connect(_toggle_console)

    def _install_started() -> None:
        # Hidden until the first install of the session (T195 C23): an empty
        # log under the tiles took the room the Install buttons needed.
        toggle_btn.setVisible(True)
        _set_console_visible(True)

    log_panel.run_started.connect(_install_started)

    splitter.addWidget(console_tabs)
    console_tabs.setVisible(False)
    # The catalog shelf sits on top; the console window at the bottom can be
    # toggled or resized via the vertical splitter.
    splitter.setCollapsible(0, False)
    splitter.setCollapsible(1, True)
    splitter.setStretchFactor(0, 3)
    splitter.setStretchFactor(1, 1)
    catalog_view.setMinimumWidth(_CATALOG_MIN_WIDTH)
    tabs.addTab(splitter, "Catalog")
    tabs.setTabIcon(tabs.indexOf(splitter), get_tab_icon("catalog"))
    return tabs, update_bar, splitter


def _warn_about_the_log_file(parent: Any) -> None:
    """Say once, on screen, that the log did not go where it was meant to.

    The frozen build is `console=False` (`build/pylauncher.spec`), so a warning
    on stderr reaches nobody at all: a dialog is the only channel that survives
    the packaging, and it carries the path because finding the log is the only
    reason anyone reads this. Silent when there is nothing to say, which is
    every normal start.
    """
    problem = file_log_problem()
    if problem is None:
        return

    from yulon.ui.message_box import show_warning

    show_warning(parent, "Yu'lon could not write its log", problem)


def _warn_unless_remembered(app_state: AppState, parent: Any) -> bool:
    """Write `state.json`, and say so out loud when it cannot be written.

    Same unwritable config dir as the log file, arriving in a Qt slot rather
    than at startup - so it degrades a running app instead of preventing one,
    and the uncaught `OSError` came out of a slot, where Qt turns it into a
    traceback nobody sees. Swallowing it is no better: the new tab stays on
    screen and the install is simply forgotten, which is indistinguishable from
    a save that worked until the next launch comes up without it. Returning the
    outcome keeps a caller from reporting one as the other.
    """
    from yulon.state import save_state

    try:
        save_state(app_state)
        return True
    except OSError as exc:
        logger.error(f"state.json could not be written: {exc}")

        from yulon.ui.message_box import show_warning

        show_warning(
            parent,
            "Yu'lon cannot remember this server",
            "This server is set up and its tab works, but state.json could not be "
            f"written ({exc}), so Yu'lon will not reopen it after a restart.",
        )
        return False


def in_smoke_test(environ: dict[str, str] | None = None) -> bool:
    """Is this process the one-shot run that PROVES a staged build opens?

    `selfupdate.stage.smoke_test()` starts the newly unpacked build with
    `YULON_SMOKE_TEST=1`, and `release.yml` uses the same variable to check the
    packaged app on every runner. In both cases the app must build its window
    and leave — and **must change nothing on the way**, because on the update
    path it is running out of a staged folder while the OLD build is still
    installed, with the player's real config directory in reach. So under this
    variable there is no update check (no GitHub request, no `update.json`), no
    repair of an unreadable `state.json`, and no removal of a previous build's
    backup. Each of those is pinned in `test_main.py`.
    """
    env = os.environ if environ is None else environ
    return bool(env.get("YULON_SMOKE_TEST"))


def close_refusal(window: object, *, strict: bool = False) -> str | None:
    """Why this window may not close yet, in the tab's own words — or None.

    **One answer, asked by two callers**, and that is why it is a function and
    not a loop inside the close filter. The first thing that refused a close
    was the database import, which runs for ten to thirty minutes and cannot be
    stopped part-way without leaving the databases half written — and a
    self-update that closed the window during one would destroy the install it
    was protecting. So the update asks the SAME question the close filter asks,
    rather than a second question written to look like it. The sweep is
    `_busy_reasons()`, which also asks the Logs tab (a support save, T93).

    `strict` is for a door that does not WAIT for a Stop (the docker-group restart
    replaces the process at once): the quit and the update join their jobs and let a Stop
    carry on, so a Stop in flight does not refuse them (T690).

    Read off `yulon_controllers` as an attribute and not through
    `property()`, for `_Window`'s reason: a list put through `setProperty()`
    comes back as a copy frozen at that call, and the tabs that matter here are
    the ones opened afterwards.
    """
    reasons = _busy_reasons(window, strict=strict)
    return reasons[0] if reasons else None


def announce_previous_update(
    bar: UpdateBar,
    *,
    install: object = None,
    environ: dict[str, str] | None = None,
    version: str | None = None,
) -> bool:
    """First start after a swap: remove `<install>.old` and say so once. Never raises.

    **Not under `YULON_SMOKE_TEST`.** That variable is how the staged build is
    proved before the swap — it opens the window and exits 0 — and it runs with
    the OLD tree still in place and an `.old` possibly beside it from the
    update before this one. A smoke test that deleted anything would be a check
    that changes the thing it is checking.

    A failure here is logged and nothing else: this runs while the window is
    being built, and a launcher that will not open because it could not remove
    a folder is a worse bug than a folder left on disk.
    """
    from yulon import __version__
    from yulon.selfupdate.cleanup import finish_previous_update, without_v
    from yulon.selfupdate.detect import Install, detect_install

    if in_smoke_test(environ):
        return False
    running = version or __version__
    try:
        here = install if isinstance(install, Install) else detect_install()
        outcome = finish_previous_update(here, running=running)
    except Exception as exc:  # noqa: BLE001 - boundary: a start must not fail over this
        logger.info(f"self-update: could not finish the previous update: {exc}")
        return False
    if outcome.problem:
        # A swap that stopped part-way. Said rather than tidied away: the
        # backup is still there and the player needs to know it is.
        bar.show_message(outcome.problem, keep_details=True)
        return False
    if not outcome.removed:
        return False
    # One spelling of the version: the marker carries the feed's tag
    # (`v0.8.73-Public`) and the window title carries `__version__`
    # (`0.8.73-Public`), and the first live gate put the two side by side on
    # one screen (round 3, F9).
    bar.show_message(f"Updated to Yu'lon {without_v(outcome.version or running)}.", fade=True)
    return True


LEFTOVER_COPIES_NOTICE = (
    "Yu'lon could not remove {count} yet. It tries again the next time it starts; the log "
    "says where."
)
LEFTOVER_LIST_UNREAD = (
    "Yu'lon could not read its list of temporary game-client copies to remove. It tries again "
    "the next time it starts; the log says why."
)


@dataclasses.dataclass(frozen=True)
class LeftoverNotice:
    """What the start-up sweep wants said, and the folders it names (none when unreadable)."""

    text: str
    folders: tuple[str, ...] = ()


def leftover_notice_shown(notice: LeftoverNotice, *, config_dir: Path | None = None) -> None:
    """The notice is on the bar: its folders are said, and not said again at the next start."""
    from yulon import ui_settings

    if notice.folders and not ui_settings.remember_leftover_notices(
        notice.folders, ui_settings.ui_settings_path(config_dir)
    ):
        logger.info("could not note that the leftover-copy notice was shown; it is said again")


def sweep_leftover_client_copies(*, config_dir: Path | None = None) -> LeftoverNotice | None:
    """T179: remove the temporary client copies an Uninstall could not; the notice, or None.

    A Centurion install extracts its map data from a temporary copy of the player's
    client made of HARD LINKS beside the original. An Uninstall that could not remove
    one notes it in Yu'lon's own folder (`trinitycore.LEFTOVERS_FILE`), and this is the
    retry it promised: once, at start, through the same link-safe remover. Every
    warning goes to the log at every start; one line is said for a folder still there
    until a notice naming it was shown (`ui_settings.unnoticed_leftovers`). Runs off
    the GUI thread (`build_window()`): removing a client-sized folder of links takes
    a while on a slow disk.
    """
    from yulon import addon_archive, play_client, ui_settings
    from yulon.catalog.families import trinitycore

    # T613 PR-2: the add-on staging and download folders a stopped Yu'lon left,
    # up to 500 MB each, that no press will ever come back for. Logged, never said.
    try:
        for folder in addon_archive.sweep_stale():
            logger.info(f"removed the add-on staging folder {folder}, left by an earlier run")
    except Exception as exc:  # noqa: BLE001 - one sweep must not stop the other
        logger.warning(f"could not sweep the add-on staging folders: {exc}")

    lost: list[play_client.LostFlag] = []
    for warning in trinitycore.remove_recorded_leftovers(config_dir=config_dir, flags_lost=lost):
        logger.warning(warning)

    # T198: a file of the player's whose read-only flag could not be put back, said
    # every time it happens (it happens once: the copy that shared it is gone).
    told = play_client.flags_lost_warning(lost)
    targets = trinitycore.recorded_leftover_targets(config_dir=config_dir)
    if targets is None:
        return LeftoverNotice(f"{LEFTOVER_LIST_UNREAD} {told}".rstrip())
    # Once per folder (T179 Task 5 fix rounds 1-2): a copy left at every start is in
    # the log every time, and said in the bar until a notice naming it was SHOWN
    # (`leftover_notice_shown`, called by the bar) -- not merely offered.
    fresh = ui_settings.unnoticed_leftovers(targets, ui_settings.ui_settings_path(config_dir))
    left = len(fresh)
    if left == 0:
        return LeftoverNotice(told) if told else None
    copies = (
        "a temporary copy of a game client"
        if left == 1
        else f"{left} temporary copies of a game client"
    )
    text = LEFTOVER_COPIES_NOTICE.format(count=copies)
    return LeftoverNotice(f"{text} {told}".rstrip(), tuple(fresh))


HELPER_STAMP_SECONDS = 30.0
"""How long the app waits for the helper to say it is running, before refusing to close.

**Thirty and not ten** (round 4): a cold Windows box scanning a freshly written
`.ps1` can take longer than ten seconds to get PowerShell as far as its first
line, and the price of being too short is a refusal the player has to read and
act on. A long window is only safe because the app now STANDS THE HELPER DOWN
when it gives up — without that, a slow helper became an orphan that swapped
unasked. The cost of not waiting at all was the Windows 11 gate of 2026-09-21,
where the app closed for a helper that had already exited.
"""

STAND_DOWN_SECONDS = 5.0
"""How long the app waits for a helper it has stood down to actually exit."""


def wait_for_helper(stamp: Path, *, seconds: float = HELPER_STAMP_SECONDS, holds: str = "") -> bool:
    """Wait for the helper's own "I am running" file. True if it appeared.

    A poll that keeps painting rather than a `sleep`: this runs on the GUI
    thread, in the moment between starting the helper and closing the window,
    and a window that stops repainting there looks like the crash the whole
    feature is trying not to be. `processEvents()` and not a nested event loop,
    because a nested loop here would let another click start a second update
    while this one is half-way out of the door.
    """
    if not holds:
        # **`"" in anything` is True** (round 5, N5): an empty nonce made this
        # answer yes to ANY stamp, including one left by an earlier attempt,
        # which is the whole failure the nonce exists to stop. A caller with no
        # nonce has a bug, and a bug here closes the window.
        raise ValueError("wait_for_helper needs the nonce the helper was given")

    def arrived() -> bool:
        # **The nonce, not merely the file** (round 4). Nothing used to remove
        # a stamp, so one left by a helper that had given up made this answer
        # True in 0.04 s against a spawn that started nothing at all.
        try:
            return holds in stamp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False

    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if arrived():
            return True
        pump()
        time.sleep(0.05)
    return arrived()


def pump() -> None:
    """Let the window repaint from inside a wait on the GUI thread.

    `processEvents()` and not a nested event loop, because a nested loop would
    let another click start a second update while this one is half-way out of
    the door. **Both** GUI-thread waits use it: the wait for the helper's
    stamp, and the wait for a lock a helper of an earlier press is holding,
    which sat on a bare `time.sleep` and froze the window for its whole ten
    seconds (measured 10.02 s, round 7).
    """
    from PySide6.QtWidgets import QApplication

    QApplication.processEvents()


def _has_stopped(handle: Any) -> bool:
    """Has a helper process really exited? **"I cannot tell" counts as running.**

    Used by the guard that refuses to start a second helper beside one that
    would not stop (round 5, M1): the safe answer to an unanswerable question
    there is the one that starts nothing.
    """
    try:
        return bool(handle.poll() is not None)
    except Exception:  # noqa: BLE001 - a handle that cannot answer is not proof
        return False


def downloads_dir() -> Path:
    """Where a verified file goes when this install cannot be replaced in place.

    `~/Downloads` when it exists, and the home folder when it does not — a
    macOS or read-only-folder player is told the path in the bar and has the
    folder opened for them, so the one thing that matters is that it is
    somewhere they can find and somewhere they can write.
    """
    downloads = Path.home() / "Downloads"
    return downloads if downloads.is_dir() else Path.home()


def build_window() -> object:
    """Create the main window (imports Qt lazily so `--help`-style tooling stays cheap)."""
    import shiboken6
    from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QThread, QUrl, Signal, Slot
    from PySide6.QtGui import QCloseEvent, QDesktopServices, QGuiApplication, QHoverEvent
    from PySide6.QtWidgets import (
        QHBoxLayout,
        QMainWindow,
        QMenu,
        QMessageBox,
        QPushButton,
        QTabBar,
        QToolButton,
        QWidget,
    )

    from yulon import __version__, engine, forgetting, gaming_mode, play_client, ui_settings
    from yulon.catalog import native
    from yulon.catalog.catalog import load_catalog
    from yulon.install_wiring import installer_for_app, single_installer_for_app
    from yulon.process_controller import ProcessController
    from yulon.selfupdate.apply import (
        ReadyToRestart,
        SavedForManualInstall,
        apply_update,
    )
    from yulon.selfupdate.detect import OPEN_PAGE, Install, action_label, detect_install
    from yulon.selfupdate.fetch import Cancelled
    from yulon.selfupdate.layout import WORK_NAMES as work_names_const
    from yulon.selfupdate.layout import discard_ours, helper_stamp, make_way, other_instances
    from yulon.selfupdate.swap import (
        arm,
        discard_script,
        end_helper,
        release_after,
        staging_is_intact,
        stand_down,
        start_helper,
    )
    from yulon.single_controller import SingleController, SingleServer
    from yulon.stack_controller import StackController
    from yulon.state import KnownInstall, load_state
    from yulon.ui.answers import said_yes
    from yulon.ui.catalog_view import CatalogView, prompt_macos_install_runtime
    from yulon.ui.controller_view import ControllerServices, ControllerView
    from yulon.ui.friend_launcher import FriendLauncher
    from yulon.ui.icons import get_app_icon, get_tab_icon
    from yulon.ui.launcher_window import LauncherWindow
    from yulon.ui.logs_view import LogsView
    from yulon.ui.move_in import move_in_for_app
    from yulon.ui.sidebar import TopMenuBar, server_tab_icon
    from yulon.ui.single_server_view import SingleServerView
    from yulon.ui.tab_titles import controller_tab_titles, retitle_controller_tabs
    from yulon.ui.theme import (
        CHECK_UPDATES_BUTTON,
        FORGET_TAB_BUTTON,
        LAUNCH_TAB_BUTTON,
        TAB_BUTTONS,
        apply_dadcraft_theme,
        normalize_theme_name,
    )
    from yulon.ui.tray_settings import SettingsView
    from yulon.ui.widgets.job import threaded_job_runner
    from yulon.ui.widgets.log_panel import LogPanel
    from yulon.ui.widgets.update_dialog import UpdateChoice, UpdateDialog, default_open_url
    from yulon.ui.widgets.update_progress import UpdateProgressDialog
    from yulon.update import (
        UpdateCheck,
        check_with_cache,
        safe_release_url,
        should_announce,
        skip_version,
    )

    class _Window(QMainWindow):
        """The main window, which also carries the two registries the exit path walks.

        They are attributes and NOT `setProperty()` values, and that is
        load-bearing: Qt stores a property as a QVariant, and PySide converts a
        Python list into one by COPYING it. Measured on 6.11.2 - appending to
        the list after `setProperty()` leaves `property()` still answering with
        the snapshot taken at that call. Every tab opened after startup, which
        is every install and every adopt, was therefore invisible to
        `_stop_background_threads()`: a console left following the worldserver
        log on such a tab was never joined, and Qt was then torn down with that
        QThread still running - the 0xC0000409 abort that function exists to
        prevent. A QObject (`tabs`, the update thread) is stored by pointer and
        is unaffected, so those stay properties.
        """

        yulon_controllers: list[QWidget]
        # The single-container servers' tabs (`SingleServerView`), joined and asked
        # alongside `yulon_controllers` (`_stop_background_threads`, `_busy_reasons`).
        yulon_single_views: list[QWidget]
        yulon_log_panels: list[LogPanel]
        # The Logs tab (T93), read by `_busy_reasons()`: a support save holds the close.
        yulon_logs_view: LogsView
        # The Catalog (T690): an install in flight holds the close, like a support save.
        yulon_catalog_view: CatalogView
        yulon_settings_view: SettingsView
        # Centered top navigation bar (Catalog, Servers, Log, Settings).
        yulon_sidebar_pins: TopMenuBar
        yulon_top_menu: TopMenuBar
        # T179: the runner of the start-up sweep of temporary client copies, held
        # so the job is not collected while it runs.
        yulon_sweep_jobs: Any

        # The input sources, so `_stop_background_threads()` can shut them down.
        # Typed as `Any`-free references to their concrete classes, imported in
        # `build_window()`; declared here so mypy knows they exist on the window.
        from yulon.ui.gamepad import GamepadSource, KeyboardSource

        yulon_gamepad: GamepadSource
        yulon_keyboard: KeyboardSource
        # The sidebar's right-click menu, built and not shown (T95): a test
        # drives the builder, because `QMenu.exec` cannot be replaced.
        yulon_tab_menu: Callable[[QPoint], QMenu | None]
        # T187: each server's client launcher window, by the key its tab has,
        # and the one way one is opened (the sidebar ▶, the Server tab's Play).
        yulon_launchers: dict[tuple[str, Path], LauncherWindow]
        yulon_open_launcher: Callable[[str, object], LauncherWindow | None]
        # T540: what the tray reads and calls. `servers_changed` says a server
        # tab came or went, so the tray follows the badges of the tabs there
        # are. `yulon_quit` is the one close the tray never turns into a hide:
        # the window's own `close` until `ui.tray` replaces it.
        servers_changed = Signal()
        yulon_show_server_tab: Callable[[str, object], None]
        yulon_show_logs: Callable[[], None]
        yulon_friend_launcher: QWidget | None
        yulon_show_friend_launcher: Callable[[], None]
        yulon_quit: Callable[[], bool]
        # T690: `close_refusal()` for the tray, which asks it before its Quit question.
        yulon_close_refusal: Callable[..., str | None]
        # T690: why the player chose "Quit anyway" (empty until then). `main()` leaves through
        # the forced exit, without joining the jobs it cuts off, when this is set.
        yulon_forced_quit: str
        yulon_removal_pending: Callable[[], bool]
        yulon_open_settings: Callable[[], None]

        def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt's own name
            """The app is closing: its launcher windows go with it (T187).

            Only a close that was accepted: `main()`'s guard refuses one while
            a job runs, and that guard is an event filter, so a refused close
            never reaches here and the launchers stay. Each is its own window,
            so left open it would keep the app running with no main window.
            """
            super().closeEvent(event)
            if event.isAccepted():
                close_launchers(self)

        def resizeEvent(self, event: object) -> None:
            """Re-scale the theme's font sizes with the window width.

            The theme is authored at a reference width (1280px); narrower or
            wider windows re-generate the stylesheet so every label, button,
            tab and input scales with the window rather than staying fixed and
            clipping or sprawling.

            Coalesced on a timer rather than compared against the last applied
            scale. The old guard was exact float equality on
            `scale_for_width(self.width())`, which is a distinct value for
            every 1px of width between the clamp bounds — so a drag-resize
            reparsed the entire stylesheet, and rebuilt every widget's style,
            on essentially *every* resize event. A single-shot restyle after the
            drag settles is what the scale was meant to cost.
            """
            super().resizeEvent(event)  # type: ignore[arg-type]
            timer = getattr(self, "_theme_resize_timer", None)
            if timer is None:
                from PySide6.QtCore import QTimer

                timer = QTimer(self)
                timer.setSingleShot(True)
                # Long enough to coalesce a drag into one restyle, short enough
                # that a maximise/snap repaints before the user looks at it.
                timer.setInterval(120)
                timer.timeout.connect(self._restyle_for_width)
                self._theme_resize_timer = timer
            timer.start()

        def _restyle_for_width(self) -> None:
            """Re-apply the theme at the window's current width, once per settle."""
            width = self.width()
            if width == getattr(self, "_theme_width", None):
                return
            self._theme_width = width
            apply_dadcraft_theme(self, width=width)

    catalog = load_catalog()
    # `repair=False` under the smoke run: `load_state()` moves an unreadable
    # `state.json` aside, and the smoke run of a STAGED build must not touch
    # the player's files while the old build is still the installed one.
    state = load_state(repair=not in_smoke_test())
    window = _Window()
    window.yulon_quit = window.close
    window.setWindowTitle(f"Dad's MMO Lab — Yu'lon {__version__}")
    window.setWindowIcon(get_app_icon())
    apply_dadcraft_theme(window, theme_name=ui_settings.load_ui_settings().theme)
    window._theme_width = DEFAULT_WINDOW_SIZE[0]  # matches the unscaled theme just applied

    # Gamepad / D-pad navigation (handheld), created HERE — before `tabs`, the
    # `add_controller`/`drop_controller` closures, and the remembered-installs
    # loop below — because those closures call `navigator.invalidate()` when the
    # tab tree changes, and the remembered loop runs *during* this function.
    from yulon.ui.gamepad import install_gamepad_navigation

    navigator, keyboard, gamepad = install_gamepad_navigation(window)
    # The gamepad source is a live 120 Hz QThread once a controller is present.
    # It is held on the window (a pointer, not a `setProperty` copy — see
    # `_Window`) so `_stop_background_threads()` can `stop()` it at exit. Without
    # this the thread outlives teardown and Qt aborts (`QThread: Destroyed while
    # thread is still running`). The keyboard filter's `stop()` is also wired,
    # for the same reason.
    window.yulon_gamepad = gamepad
    window.yulon_keyboard = keyboard

    log_panel = LogPanel()
    panels: list[LogPanel] = [log_panel]

    # The engine and its per-game import gate come from one place (7.1):
    # `install_wiring` is what the Server tab and the CLI harness use too. The
    # copy that stood here hand-wrote the same probe pair and the same
    # fixed-password fallback, and `catalog/` may not import a controller
    # package to do it itself (style-guide §3).
    catalog_view = CatalogView(
        catalog,
        installer_for_app,
        log_panel,
        # The tiles for games already in `state.json` open reading "Installed"
        # and greyed, not "Install" (owner, 2026-09-04). Seeded from state
        # rather than discovered by the view, because `state.json` is the only
        # thing that knows: the view cannot look at a folder it was never told
        # about. Same list `add_controller()` just built the tabs from.
        installed_games=state.installed_dirs(),
        # T601 level 2: "Bring from another computer…" on each tile.
        move_in=move_in_for_app(catalog),
        # T702: the drive is judged as soon as the server folder is chosen.
        ready_check=native.early_refusal,
        # The single-container servers' tiles (DDON), and the engine their Install drives.
        single_installer_factory=single_installer_for_app,
        ask_macos_runtime=prompt_macos_install_runtime,
        select_linux_runtime=engine.select_default_linux_install_runtime,
        busy_check=lambda: close_refusal(window, strict=True),
    )
    catalog_view.stage_changed.connect(lambda _stage: navigator.invalidate())
    tabs, update_bar, _splitter = build_catalog_tab(window, catalog_view, log_panel)
    # T388: where the screen is smaller than the 960x640 floor the contents
    # scroll inside the window. Here and not in `build_catalog_tab`, whose
    # callers measure the unwrapped contents below the floor.
    from yulon.ui.window_fit import fit_to_screen, scroll_wrapped

    contents = window.takeCentralWidget()
    assert contents is not None  # build_catalog_tab just set it
    window.setCentralWidget(scroll_wrapped(contents, MINIMUM_WINDOW_SIZE))
    # T93: directly under Catalog, the owner's placement. INSERTED rather than
    # added: every server tab is appended by `add_controller()` and found by
    # `indexOf()`, so index 1 is this tab's for the life of the window. The
    # tab reads nothing until it is shown (see `logs_view.py`). The lambda reads
    # `state.installs` at each call, so an install made later is in the next save.
    logs_view = LogsView(lambda: list(state.installs), catalog)
    window.yulon_logs_view = logs_view
    tabs.insertTab(1, logs_view, get_tab_icon("console"), "Logs")
    tabs.setTabToolTip(1, "Yu'lon's own logs, and a file to send when something goes wrong")

    def _apply_window_theme(theme_name: str) -> bool:
        resolved = normalize_theme_name(theme_name)
        apply_dadcraft_theme(window, width=window.width() or None, theme_name=resolved)
        for launcher in getattr(window, "yulon_launchers", {}).values():
            if shiboken6.isValid(launcher) and hasattr(launcher, "apply_theme"):
                launcher.apply_theme(resolved)
        friend_launcher = getattr(window, "yulon_friend_launcher", None)
        if (
            friend_launcher is not None
            and shiboken6.isValid(friend_launcher)
            and hasattr(friend_launcher, "apply_theme")
        ):
            friend_launcher.apply_theme(resolved)
        return ui_settings.remember_theme(resolved)

    settings_view = SettingsView(
        ui_settings.load_ui_settings().theme,
        on_theme_changed=_apply_window_theme,
        auto_refresh_runtime=not in_smoke_test(),
        parent=window,
    )
    settings_view.hide()
    window.yulon_settings_view = settings_view
    tabs.tabBar().setTabVisible(0, False)
    tabs.tabBar().setTabVisible(1, False)
    tabs.tabBar().hide()
    tabs.setCurrentIndex(0)

    top_menu = window.property("top_menu")
    assert isinstance(top_menu, TopMenuBar)
    top_menu.set_settings_widget(settings_view)
    top_menu.refresh_servers()
    window.yulon_sidebar_pins = top_menu
    window.yulon_top_menu = top_menu
    window.servers_changed.connect(top_menu.refresh_servers)
    navigator.invalidate()

    def _build_tab_menu(pos: QPoint) -> QMenu | None:
        tab_bar = tabs.tabBar()
        index = tab_bar.tabAt(pos)
        if index < 0:
            return None
        # Only a server tab has a menu. The Catalog's own branch (one disabled
        # caption) went with T192: Catalog and Logs are pinned above the bar
        # and have no tab in it to right-click, so this guard is the backstop.
        widget = tabs.widget(index)
        if not isinstance(widget, ControllerView):
            return None
        menu = QMenu(tab_bar)
        cv = widget
        sd = cv.services.controller.server_dir
        open_dir_act = menu.addAction("Open Server Folder in File Manager")
        open_dir_act.triggered.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(sd)))
        )
        copy_path_act = menu.addAction("Copy Server Path")
        copy_path_act.triggered.connect(lambda: QGuiApplication.clipboard().setText(str(sd)))
        menu.addSeparator()
        if cv.start_button.isEnabled() and cv.start_button.isVisible():
            start_act = menu.addAction("Start Server")
            start_act.triggered.connect(cv.start_server)
        if cv.stop_button.isEnabled() and cv.stop_button.isVisible():
            stop_act = menu.addAction("Stop Server")
            stop_act.triggered.connect(cv.stop_server)
        # T95: the ×'s dialog, for anyone who reads the menu first.
        # The same entry point and the same refusals.
        menu.addSeparator()
        remove_act = menu.addAction(forgetting.BUTTON_LABEL)
        menu_key = (cv.entry.id, sd)
        remove_act.triggered.connect(lambda _checked=False, k=menu_key: request_removal(*k))
        return menu

    def _on_tab_bar_context_menu(pos: QPoint) -> None:
        # Built apart from being shown (T95): `QMenu.exec` cannot be replaced
        # from Python, so the tests drive `_build_tab_menu` instead.
        menu = _build_tab_menu(pos)
        if menu is not None:
            menu.exec(tabs.tabBar().mapToGlobal(pos))

    window.yulon_tab_menu = _build_tab_menu

    tabs.tabBar().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
    tabs.tabBar().customContextMenuRequested.connect(_on_tab_bar_context_menu)

    # Typed as the concrete view, not QWidget: `drop_controller()` and the
    # distro comparison both reach into `services` and `console_log`.
    controllers: dict[tuple[str, Path], ControllerView] = {}
    controller_views: list[QWidget] = []
    # The single-container servers' tabs: a registry of their own, because every
    # reader of `controllers` reaches for a WoW Server tab's services, which a
    # `SingleServerView` does not have and must not pretend to.
    single_views: dict[tuple[str, Path], SingleServerView] = {}
    single_view_list: list[QWidget] = []
    # T192: each tab's status-dot slot, so `drop_controller()` can unhook it.
    status_dots: dict[tuple[str, Path], Callable[[str], None]] = {}
    # T187: one launcher window per server, keyed as its tab is. Made on the
    # first ▶ and kept (closing one hides it) until its server goes.
    launchers: dict[tuple[str, Path], LauncherWindow] = {}
    window.yulon_launchers = launchers

    def open_launcher(game: str, server_dir: object) -> LauncherWindow | None:
        """Show this server's launcher window, made the first time; again, it comes forward.

        Its size and place, and the realm addresses typed into it, come back
        from `ui.json` (`ui_settings`), and go back there when it closes and
        when an address is typed. It is its own top-level window with no
        parent: owned by this window, Windows would keep it above the main
        window, and "Server tab…" could never bring that forward.
        """
        key = (game, Path(str(server_dir)))
        view = controllers.get(key)
        if view is None:
            return None
        launcher = launchers.get(key)
        if launcher is not None and not shiboken6.isValid(launcher):
            launchers.pop(key, None)
            launcher = None
        if launcher is None:
            place = ui_settings.launcher_place(*key)
            launcher = LauncherWindow(view, addresses=place.addresses)
            launcher.setWindowIcon(get_app_icon())
            win_theme = window.property("yulon_theme")
            if isinstance(win_theme, str) and win_theme:
                launcher.apply_theme(win_theme)
            if place.geometry is not None:
                launcher.restore_geometry_text(place.geometry)
            launcher.closed.connect(
                lambda k=key, w=launcher: ui_settings.remember_launcher(
                    *k, geometry=w.geometry_text()
                )
            )
            launcher.addresses_changed.connect(
                lambda addresses, k=key: ui_settings.remember_launcher(*k, addresses=addresses)
            )
            launcher.server_tab_requested.connect(show_server_tab)
            launchers[key] = launcher
        elif launcher.view is not view:  # pragma: no cover - `add_controller` re-points it
            launcher.set_view(view)
        _bring_to_front(launcher)
        return launcher

    window.yulon_open_launcher = open_launcher

    def _launcher_opener(key: tuple[str, Path]) -> Callable[[], None]:
        """`ControllerView.open_launcher` for one tab: its Play opens this server's launcher."""

        def open_it() -> None:
            open_launcher(*key)

        return open_it

    def close_launcher(key: tuple[str, Path]) -> None:
        """The server is going (removed, uninstalled): its launcher closes, before its tab.

        Closed first, so nothing in it can reach the view `drop_controller()`
        is about to destroy (Review Focus 4); its place in `ui.json` goes too,
        with the addresses typed for a server that is no longer on the list.
        """
        launcher = launchers.pop(key, None)
        if launcher is not None and shiboken6.isValid(launcher):
            launcher.close()
            launcher.deleteLater()
        ui_settings.forget_launcher(*key)

    def show_server_tab(game: str, server_dir: object) -> None:
        """The launcher's "Server tab…": this window, on that server's tab."""
        key = (game, Path(str(server_dir)))
        # A WoW core has a controller tab, a single-entry game (DDON, DFO) a single view
        # (T807): the Catalog tile's "Open server" reaches this for both kinds.
        view: QWidget | None = controllers.get(key)
        if view is None:
            view = single_views.get(key)
        if view is None:
            from yulon.ui.message_box import show_information

            show_information(
                window,
                "Open server",
                "Yu'lon has no open tab for that server. Use the tile's Use existing… "
                "button to add it again.",
            )
            return
        tabs.setCurrentWidget(view)
        _bring_to_front(window)

    window.yulon_show_server_tab = show_server_tab

    def show_logs() -> None:
        """The tray's Logs (T540): this window, on the Logs tab (index 1, see above)."""
        tabs.setCurrentIndex(1)
        _bring_to_front(window)

    window.yulon_show_logs = show_logs
    settings_view.logs_requested.connect(show_logs)

    def show_friend_launcher() -> None:
        """The top bar's **Launcher** (T807): the friend-server window, one at a time.

        Built lazily — the window is for exactly the machine that has no server
        installed, so the button must not have cost anything before it is
        pressed — and raised when it is already open instead of doubled.
        """
        launcher = getattr(window, "yulon_friend_launcher", None)
        if launcher is None or not shiboken6.isValid(launcher):
            launcher = FriendLauncher(catalog)
            launcher.setWindowIcon(get_app_icon())
            win_theme = window.property("yulon_theme")
            if isinstance(win_theme, str) and win_theme:
                launcher.apply_theme(win_theme)
            launcher.closed.connect(lambda: setattr(window, "yulon_friend_launcher", None))
            window.yulon_friend_launcher = launcher
        # The launcher is a top-level window of its own (no parent): it is the one
        # brought forward, un-minimized, on the first press and on every later one.
        _bring_to_front(launcher)

    window.yulon_show_friend_launcher = show_friend_launcher
    top_menu.launcher_button.clicked.connect(lambda _checked=False: show_friend_launcher())

    def drop_controller(key: tuple[str, Path]) -> None:
        """Tear one live tab down completely, mirroring `_stop_background_threads()`.

        Same reason as that function: a `QThread` destroyed while running ABORTS
        the process (0xC0000409, verified), so the view's own `shutdown()` and
        its log panels' stop+join have to happen BEFORE the widget leaves
        the tab bar. The three registries are cleaned out with it, because a
        stale entry in any of them is what `_stop_background_threads()` would
        later call `shutdown()`/`wait()` on at exit.
        """
        view = controllers.pop(key)
        # T192: the tab's status dot lets go of the badge first. The badge
        # outlives this call until the deferred delete below, and a rebuilt
        # tab's old badge must not keep a line to the rail.
        dot = status_dots.pop(key, None)
        if dot is not None:
            try:
                view.realm_badge.status_changed.disconnect(dot)
            except (RuntimeError, TypeError):  # pragma: no cover - never connected
                pass
        view.shutdown()
        # EVERY panel the view owns, not the console one by name. It grew a
        # second (the rebuild's) on 2026-09-08, and a panel this loop cannot see
        # is a QThread nobody joins - the abort this function exists to prevent.
        # `log_panels()` is the view's own list, so a third is picked up here
        # without an edit.
        for panel in view.log_panels():
            panel.stop()
            panel.wait(5000)
            if panel in panels:
                panels.remove(panel)
        if view in controller_views:
            controller_views.remove(view)
        index = tabs.indexOf(view)
        if index != -1:
            tabs.removeTab(index)
            forget_buttons.tabs_changed()
        # The tab tree changed; the navigator's cached focus chain is stale.
        navigator.invalidate()
        # `removeTab()` only unparents the page, it does not delete it. Without
        # this the discarded view stays alive for the life of the process, and
        # it is a whole ControllerView (six sub-tabs, a LogPanel, a QTimer).
        view.deleteLater()
        window.servers_changed.emit()

    def _forget_live_record(game: str, server_dir: Path) -> Any:
        """`state.forget()` over the window's own state object, persisted. No Qt."""
        from yulon.state import save_state

        def forget() -> None:
            # Remembered before forgetting, and put back on a failed save
            # (review, T34 round 2): `finish_removal()` (T95; before it,
            # `ControllerView.forget_install()`) catches `OSError` and keeps the
            # tab open, and `purge.run()` catches it for an uninstall. Keeping
            # the tab promises the record is
            # still there — a promise the live `AppState` broke the moment
            # `state.forget()` ran, before this ever tried to write anything.
            # Nothing else calls `remember()` between here and the raise, so a
            # concurrent forget of a DIFFERENT install cannot be undone by this.
            install = state.find(game, server_dir)
            state.forget(game, server_dir)
            try:
                save_state(state)
            except OSError:
                if install is not None:
                    state.remember(install)
                raise

        return forget

    def _remember_client_live(game: str, server_dir: Path) -> Callable[[Path | None], None]:
        """`state.remember()` over the window's own live `AppState` (T36).

        The same shape as `_forget_live_record()` above, for the same reason:
        `ControllerServices.set_client_dir` is the ONE write path a running
        tab has, and the record it writes into is this closure's, not a fresh
        `load_state()` that would undo whatever else the session has
        remembered since.

        `KnownInstall` is a frozen pydantic model rather than a stdlib
        dataclass, so the replacement is `model_copy(update=...)`, not
        `dataclasses.replace()` — the two do the same job here.
        """
        from yulon.state import save_state

        def set_client_dir(client_dir: Path | None) -> None:
            install = state.find(game, server_dir)
            if install is None:
                return
            state.remember(install.model_copy(update={"client_dir": client_dir}))
            try:
                save_state(state)
            except OSError:
                # Restores the WHOLE previous record, `wsl_distro` included —
                # the point of holding `install` rather than re-deriving a
                # `KnownInstall` from just `game`/`server_dir`/`client_dir`
                # would drop it (review pattern, T34 round 2).
                state.remember(install)
                raise

        return set_client_dir

    def _trust_record_live(game: str, server_dir: Path) -> forever_play.TrustRecord:
        """The install record's trust half, over the window's own live `AppState` (T888).

        `remember_stale` RAISES on a failed save, unlike the other two writers: Play calls
        it before a certificate remake replaces the CA it names, and a thumbprint that was
        not written down is a root this computer keeps trusting with no record of it. The
        two that follow a successful prompt stay warnings: the trust itself is in place,
        and the CA can still be taken out from the certificate manager by hand.
        """
        from yulon import forever_play  # TYPE_CHECKING-only at the top; used at run time here
        from yulon.state import save_state

        def install() -> KnownInstall | None:
            return state.find(game, server_dir)

        def stale() -> tuple[str, ...]:
            found = install()
            return tuple(found.stale_ca_thumbprints) if found is not None else ()

        def remember_stale(thumbprint: str) -> None:
            found = install()
            if found is None or thumbprint in found.stale_ca_thumbprints:
                return
            state.remember(
                found.model_copy(
                    update={"stale_ca_thumbprints": [*found.stale_ca_thumbprints, thumbprint]}
                )
            )
            save_state(state)

        def forget_stale(thumbprint: str) -> None:
            found = install()
            if found is None or thumbprint not in found.stale_ca_thumbprints:
                return
            state.remember(
                found.model_copy(
                    update={
                        "stale_ca_thumbprints": [
                            t for t in found.stale_ca_thumbprints if t != thumbprint
                        ]
                    }
                )
            )
            try:
                save_state(state)
            except OSError as exc:
                logger.warning(
                    f"could not forget the replaced certificate for {game} at {server_dir}: {exc}"
                )

        def trusted(thumbprint: str) -> None:
            found = install()
            if found is None or found.trusted_ca_thumbprint == thumbprint:
                return
            state.remember(found.model_copy(update={"trusted_ca_thumbprint": thumbprint}))
            try:
                save_state(state)
            except OSError as exc:
                logger.warning(
                    f"could not remember the trusted certificate for {game} at {server_dir}: {exc}"
                )

        return forever_play.TrustRecord(
            stale=stale,
            remember_stale=remember_stale,
            forget_stale=forget_stale,
            trusted=trusted,
        )

    def _remember_play_client_live(game: str, server_dir: Path) -> Callable[[Path | None], None]:
        """`_remember_client_live()` for the ready-to-play client (T181), same shape and reasons.

        Only `play_client_dir` changes; the record's client folder and distro
        are copied over, and a failed save puts the whole old record back.
        """
        from yulon.state import save_state

        def set_play_client_dir(play_client_dir: Path | None) -> None:
            install = state.find(game, server_dir)
            if install is None:
                return
            state.remember(install.model_copy(update={"play_client_dir": play_client_dir}))
            try:
                save_state(state)
            except OSError:
                state.remember(install)
                raise

        return set_play_client_dir

    def _other_server_dirs(game: str, server_dir: Path) -> Callable[[], tuple[Path, ...]]:
        """Every other install's server folder on this host, read live (T181).

        For Make…'s removal list: a file another server's module also put into
        the player's own client is never offered. WSL-distro installs are left
        out, because reading their folders boots their distro (T133).
        """

        def others() -> tuple[Path, ...]:
            return tuple(
                known.server_dir
                for known in state.installs
                if (known.game, known.server_dir) != (game, server_dir) and known.wsl_distro is None
            )

        return others

    def on_uninstalled(game: str, server_dir: object) -> None:
        """An install is gone (8.9a): drop its tab, and recompute its Catalog tile.

        `state.forget()` again, and deliberately: it is a filter, so calling it
        twice costs nothing, and it is what makes this handler correct on its
        own rather than only when it follows a purge that already did it. The
        SAVE is not repeated - the purge's own last step did that, and reported
        it if it could not.

        `drop_controller()` and not a second teardown: a QThread destroyed while
        running aborts the process, and that function already does the whole
        dangerous part in the right order. It runs here rather than in the view
        because the view is what it destroys.

        The tile is recomputed from the SURVIVING installs, never cleared:
        `installed_dirs()` is one folder per game, so purging one of two WotLK
        installs must leave the tile saying "Installed" and naming the other.
        """
        folder = Path(str(server_dir))
        state.forget(game, folder)
        key = (game, folder)
        close_launcher(key)
        if key in single_views:
            drop_single_view(key)
        if key in controllers:
            drop_controller(key)
            # What tells two tabs apart is the shortest tail they do NOT share,
            # which is a fact about the SET - so removing one can make another's
            # title longer than it needs to be.
            retitle_controller_tabs(tabs, controllers.values())
            # And the header's name for the tab on screen with it: a tab removed
            # off screen moves no selection, so nothing else asks (T192).
            follow_the_tab_on_screen()
        said = uninstall_text.pop(key, "")
        if said:
            # T722: after the drop, so the dead tab's frame is gone and the box
            # has a live window for a parent. Not before it, and not inside the
            # view's slot: the box would open over a tab about to vanish, and a
            # nested loop there runs before `uninstalled` reaches the drop. A
            # failure emits nothing, so this stays shut for one.
            from PySide6.QtCore import QTimer

            from yulon.ui.message_box import show_information

            QTimer.singleShot(0, lambda: show_information(window, "Server uninstalled", said))
        catalog_view.forget_installed(game, state.installed_dirs())

    uninstall_text: dict[tuple[str, Path], str] = {}
    """What each finished uninstall said, kept past its tab (T722).

    `_uninstall_done` writes the words to the tab's label and then emits
    `uninstalled`, whose handler drops the tab — and the label with it. So the
    view says them first through `uninstall_said`, and this remembers them for
    the box shown once the tab is gone.
    """

    removal_pending: set[tuple[str, Path]] = set()
    """Removals waiting on their stop (T95). A key is added right before
    `stop_for_removal()` and taken out by the first answer to it."""

    def request_removal(game: str, server_dir: object) -> None:
        """Take one server off Yu'lon's list, deleting nothing (T95). THE entry point.

        Three routes land here and nowhere else: the × on the server's sidebar
        tab, "Remove from Yu'lon…" in that tab's right-click menu, and the
        Server tab's button of the same name (`ControllerView.remove_requested`,
        T34's "Forget this install…" renamed). One path is one refusal rule,
        one dialog and one forget, so the routes cannot drift apart.

        Refused, with the tab's own reason, while anything runs on it
        (`forget_refusal()`). Dropping the tab is `drop_controller()`, and a
        teardown during an import is the abort `busy_reason()` exists to
        prevent. Asked once, default No, read through `said_yes` (T33).

        Every server whose folder exists is stopped first on the tab's own job
        runner, whatever the last poll said, and the rest continues in
        `on_stopped_for_removal()`. A folder that is gone is never stopped:
        without the folder, no project name can be proved (T34's rule).

        If the window is closed during that stop, the record stays. The stop's
        answer is queued into a loop that has already ended
        (`_stop_background_threads()`), which is the same thing an interrupted
        install does. Nothing half-forgotten is left behind.
        """
        key = (game, Path(str(server_dir)))
        if key in single_views:
            request_single_removal(key)
            return
        view = controllers.get(key)
        if view is None or key in removal_pending:
            return
        refusal = view.forget_refusal()
        if refusal is not None:
            from yulon.ui.message_box import show_information

            show_information(window, forgetting.REFUSED_TITLE, refusal)
            return
        folder_gone = view.folder_is_gone()
        facts = forgetting.Facts(
            name=view.entry.name,
            server_dir=key[1],
            wsl_distro=view.services.controller.wsl_distro,
            folder_gone=folder_gone,
            running=view.last_seen_running(),
            play_client_dir=view.services.play_client_dir,
        )
        answer = QMessageBox.question(
            window,
            forgetting.TITLE,
            forgetting.question(facts),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if not said_yes(answer):
            return
        if folder_gone:
            finish_removal(key)
            return
        # Always, whatever the last poll said (Codex, final review, T95): its
        # "stopped" stays on file until the next poll begins, and a server
        # started outside Yu'lon in that gap would be forgotten while it ran.
        # `stop_staged()` checks ownership and answers False when nothing ran.
        removal_pending.add(key)
        view.stop_for_removal()

    def on_stopped_for_removal(game: str, server_dir: object, ok: bool, why: str) -> None:
        """The stop a removal asked for has ended. Forget, or ask once more if it failed (T95).

        The refusal is asked again before the forget, for the reason noted there.
        """
        key = (game, Path(str(server_dir)))
        if key not in removal_pending:
            return
        removal_pending.discard(key)
        view = controllers.get(key)
        if view is None:
            return
        if not ok:
            answer = QMessageBox.question(
                window,
                forgetting.STOP_FAILED_TITLE,
                forgetting.stop_failed_question(view.entry.name, why),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if not said_yes(answer):
                return
        # Asked again: only the Server buttons were locked during the stop, so
        # a Restore, a backup or a module job may have started in that gap, and
        # dropping the tab now would cut it off (T95 review, round 1).
        refusal = view.forget_refusal()
        if refusal is not None:
            from yulon.ui.message_box import show_information

            show_information(window, forgetting.REFUSED_TITLE, refusal)
            return
        finish_removal(key)

    def _remove_trust(game: str, folder: Path) -> None:
        """Take a WoW Forever install's login trust off this computer as its record goes (T888).

        Its CA is in this computer's trust store (Windows) or its hosts file names the
        server (both), and both outlive the folder: an install left behind trusts a CA
        whose key is gone with it. Nothing here can fail the removal -- a refused prompt
        or a missing `sudo` leaves the command lines in the log (Details) and the record
        is still forgotten, because a server the player cannot remove is worse than a
        trust they can take out by hand.
        """
        from yulon import forever_play

        try:
            entry = catalog.get_single(game)
        except KeyError:
            return
        if entry.install.stack is None or entry.play is None or entry.play.forever is None:
            return
        install = state.find(game, folder)
        # The tagged hosts line is shared by every WoW Forever install (one portal, one
        # 127.0.0.1): it goes only with the last of them (T888).
        shared = any(other.game == game and other.server_dir != folder for other in state.installs)
        left = forever_play.remove_trust(
            entry,
            folder,
            thumbprint=install.trusted_ca_thumbprint if install is not None else None,
            stale=install.stale_ca_thumbprints if install is not None else (),
            strip_hosts=not shared,
        )
        for line in left:
            logger.warning(
                "taking WoW Forever's trust off this computer needs this by hand: " + line
            )

    def finish_removal(key: tuple[str, Path]) -> None:
        """Forget the record, then drop the tab: `_forget_live_record()` + `on_uninstalled()`.

        These are the same two steps an uninstall ends in, called by the window
        itself rather than through `services.uninstall.forget`, which exists
        only on the two families with an Uninstall.

        A failed write keeps the tab. `_forget_live_record()` has already put
        the record back into the live state, and a tab dropped over a record
        that is still in `state.json` would come back at the next launch.
        """
        game, folder = key
        _remove_trust(game, folder)
        try:
            _forget_live_record(game, folder)()
        except OSError as exc:
            logger.error(f"could not forget {game} at {folder}: {exc}")
            from yulon.ui.message_box import show_warning

            show_warning(window, forgetting.SAVE_FAILED_TITLE, forgetting.save_failed(folder, exc))
            return
        logger.info(
            f"{game} at {folder} removed from Yu'lon's list; "
            "nothing on disk or in Docker was deleted"
        )
        on_uninstalled(game, folder)

    # Where the × sits: the style's own close-button side (Fusion's
    # `SH_TabBar_CloseButtonPosition`), which on this West rail is the TOP of the
    # tab (measured offscreen 2026-09-23: the button's y equals the tab's).
    FORGET_SIDE = QTabBar.ButtonPosition.RightSide

    class _ForgetButtons(QObject):
        """Shows a server tab's × on the tab under the mouse and on the current one (T95).

        An event filter on the sidebar's `QTabBar`, which has `WA_Hover` on by
        default. Moving onto the × still sends the bar `HoverMove`, and leaving
        the bar sends `Leave`/`HoverLeave` (both measured), so the × never
        blinks out under the pointer. A hidden tab button still reserves its
        length, so showing it moves nothing.
        """

        def __init__(self, bar: QTabBar) -> None:
            super().__init__(bar)
            self._bar = bar
            self._hovered = -1

        def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
            if isinstance(event, QHoverEvent) and event.type() != QEvent.Type.HoverLeave:
                self._hovered = self._bar.tabAt(event.position().toPoint())
            elif event.type() in (QEvent.Type.HoverLeave, QEvent.Type.Leave):
                self._hovered = -1
            else:
                return False
            self.sync()
            return False

        def attach(self, index: int, button: QWidget) -> None:
            self._bar.setTabButton(index, FORGET_SIDE, button)
            self.sync()

        @Slot()
        def sync(self) -> None:
            current = self._bar.currentIndex()
            for index in range(self._bar.count()):
                strip = self._bar.tabButton(index, FORGET_SIDE)
                if strip is None:
                    continue
                # The strip's buttons, not the strip (T187): each keeps its room
                # hidden (`_tab_buttons`), so the tab's length never moves.
                for button in strip.findChildren(QToolButton):
                    button.setVisible(index in (current, self._hovered))

        @Slot(int)
        def current_changed(self, _index: int) -> None:
            self.sync()

        def tabs_changed(self) -> None:
            """A tab went: its index no longer names what the pointer was over."""
            self._hovered = -1
            self.sync()

    forget_buttons = _ForgetButtons(tabs.tabBar())
    tabs.tabBar().installEventFilter(forget_buttons)
    tabs.currentChanged.connect(forget_buttons.current_changed)

    def follow_the_tab_on_screen(_index: int = -1) -> None:
        """The header's realm badge is the Server tab badge of the tab on screen (T188 C6).

        Hidden on the Catalog and Logs. `currentChanged` covers a tab added
        (`add_controller()` makes it current) and a tab dropped while on screen
        (`removeTab()` moves the selection); a mutation that also called this
        from both changed no test (T188 fix round 1). It is called once more at
        start-up, because the Catalog became current before this was connected.
        """
        header = window.property("header")
        if header is None:
            return
        current = tabs.currentWidget()
        views = list(controllers.values())
        single = next((v for v in single_views.values() if v is current), None)
        if single is not None:
            header.follow(
                single.realm_badge,
                title=single.entry.name,
                tooltip=tabs.tabToolTip(tabs.currentIndex()),
            )
            return
        if current not in views:
            header.follow(None)
            return
        # T192's game strip: the server's whole name beside its badge, worked
        # out over the set of open tabs as the old tab titles were -- the rail
        # shows only the short name. The tab's tooltip carries the full path.
        titles = controller_tab_titles(
            [(view.entry.name, view.services.controller.server_dir) for view in views]
        )
        position = views.index(current)
        header.follow(
            views[position].realm_badge,
            title=titles[position],
            tooltip=tabs.tabToolTip(tabs.currentIndex()),
        )

    tabs.currentChanged.connect(follow_the_tab_on_screen)

    def _tab_buttons(key: tuple[str, Path], name: str) -> QWidget:
        """A server tab's ▶ and × side by side (T187), on the side T95's × alone had.

        Side by side, not stacked: on this West rail Qt hands a tab button its
        sizeHint as it stands, so a 42 x 18 strip fits across the 64px rail and
        the tab is no longer than the × made it (measured offscreen 2026-10-02).
        Each button keeps its room while hidden, so showing them moves nothing.
        Parented to the bar, which deletes the strip with its tab.
        """
        strip = QWidget(tabs.tabBar())
        strip.setObjectName(TAB_BUTTONS)
        row = QHBoxLayout(strip)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        play = QToolButton(strip)
        play.setObjectName(LAUNCH_TAB_BUTTON)
        play.setText("▶")
        play.setAutoRaise(True)
        # Not a gamepad stop, for the ×'s reason: the Server tab's Play is the pad's way.
        play.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        play.setToolTip(f"Play: open the game launcher for {name}")
        play.setAccessibleName("Play")
        play.clicked.connect(lambda _checked=False, k=key: open_launcher(*k))
        for button in (play, _forget_button(key, name, strip)):
            policy = button.sizePolicy()
            policy.setRetainSizeWhenHidden(True)
            button.setSizePolicy(policy)
            row.addWidget(button)
        return strip

    def _forget_button(key: tuple[str, Path], name: str, parent: QWidget) -> QToolButton:
        """The × for one server tab, in its strip (`_tab_buttons`).

        `QTabBar.removeTab()` deletes a tab's buttons (measured offscreen, 2026-09-24).
        """
        button = QToolButton(parent)
        button.setObjectName(FORGET_TAB_BUTTON)
        button.setText("×")
        button.setAutoRaise(True)
        # Not a gamepad stop: a control that comes and goes with the mouse would
        # be a destructive target in the D-pad chain, and a stale entry in the
        # navigator's cache. The Server tab's button is the gamepad's route.
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setToolTip(f"{forgetting.BUTTON_LABEL} {name}")
        button.setAccessibleName(forgetting.BUTTON_LABEL)
        button.clicked.connect(lambda _checked=False, k=key: request_removal(*k))
        return button

    def rebuild_refused(live: Any, title: str, saved: str) -> bool:
        """A rebuild is a teardown: True, after saying why, if the tab has work not to be cut.

        The one question every door asks (`ControllerView.teardown_refusal()`, T690).
        The change that asked for the rebuild is already saved, so what is told is
        when it takes effect, and the tab stays as it is until then.
        """
        reason = live.teardown_refusal()
        if reason is None:
            return False
        from yulon.ui.message_box import show_warning

        logger.info(f"tab rebuild refused: {reason}")
        show_warning(window, title, f"{reason}\n\n{saved}")
        tabs.setCurrentWidget(live)
        return True

    def on_client_dir_changed(game: str, server_dir: object, client_dir: object) -> None:
        """This install's client folder was set, changed or cleared (T36): rebuild its tab.

        Not patched: the folder is baked into a dozen seams at construction
        (`ControllerServices.for_entry()`'s applier, Steam entry), the same
        reason `add_controller()`'s own docstring gives for rebuilding on a
        changed WSL distro rather than mutating a live `Controller`. Dropping
        the old tab and calling `add_controller()` again reaches every one of
        those seams at once, which patching any one of them in place cannot.

        `wsl_distro` is read back off `state.json` rather than threaded through
        the signal, because it never changes here — this is a client-folder
        press, not an adopt — and `add_controller()` needs an argument, not a
        guess.
        """
        sd = Path(str(server_dir))
        cd = Path(str(client_dir)) if client_dir is not None else None
        key = (game, sd)
        if key in controllers:
            if rebuild_refused(
                controllers[key],
                "Cannot rebuild this server's tab yet",
                "The client folder has been saved, and this tab will use it the next time "
                "Yu'lon starts.",
            ):
                # What the tab reads must not stay the old folder while it is saved as the new.
                controllers[key].services.client_dir = cd
                return
            drop_controller(key)
        known = state.find(game, sd)
        add_controller(
            game,
            sd,
            cd,
            known.wsl_distro if known else None,
            known.play_client_dir if known else None,
        )

    def on_play_client_dir_changed(game: str, server_dir: object, play_client_dir: object) -> None:
        """A ready-to-play client was made, recorded or deleted (T181): rebuild its tab.

        `on_client_dir_changed()`'s reason exactly: the folder is baked into the
        applier and the Steam entry, so only a rebuilt tab writes modules into
        the new folder (or, after a Delete, into the player's own client again).
        The client folder and the distro are read back off `state.json`.
        """
        sd = Path(str(server_dir))
        play = Path(str(play_client_dir)) if play_client_dir is not None else None
        key = (game, sd)
        if key in controllers:
            if rebuild_refused(
                controllers[key],
                "Cannot rebuild this server's tab yet",
                "The ready-to-play client change has been saved, and this tab will use it "
                "the next time Yu'lon starts.",
            ):
                # A Delete just removed the folder: the tab must not keep offering it.
                tab = controllers[key]
                tab.services.play_client_dir = play
                tab.play_state_changed.emit()
                return
            drop_controller(key)
        known = state.find(game, sd)
        add_controller(
            game,
            sd,
            known.client_dir if known else None,
            known.wsl_distro if known else None,
            play,
        )

    def add_single_view(game: str, server_dir: Path) -> None:
        """One tab per (game, server dir) for a single-container server; a repeat focuses it.

        The `SingleServerView` counterpart of `add_controller()`, with the parts of
        it that are not about a WoW core: the tab, its status dot, its ×, the
        header and the tray's change signal. No ▶: Play lives on the tab itself.
        """
        key = (game, server_dir)
        live = single_views.get(key)
        if live is not None:
            tabs.setCurrentWidget(live)
            return
        entry = catalog.get_single(game)
        known = state.find(game, server_dir)

        def remember_account(name: str) -> None:
            ui_settings.remember_launcher(game, server_dir, account=name)

        # One controller per runtime (`single_controller.SingleServer`): the container's,
        # the host programs' for a `process` install (DFO), or the compose project's for
        # a `stack` install (FFXI).
        controller: SingleServer
        if entry.install.process is not None:
            controller = ProcessController(entry, server_dir)
        elif entry.install.stack is not None:
            controller = StackController(entry, server_dir)
        else:
            controller = SingleController(entry, server_dir)
        view = SingleServerView(
            entry,
            controller,
            # Play's client folder lives in `state.json` like a WoW tab's, through the
            # same live writer (T36); the account name beside it in `ui.json`.
            client_dir=known.client_dir if known else None,
            remember_client_dir=_remember_client_live(game, server_dir),
            trust_record=_trust_record_live(game, server_dir),
            account=ui_settings.launcher_place(game, server_dir).account,
            remember_account=remember_account,
            # Add to Steam Deck (Gaming Mode)…: a seam on Linux only, None elsewhere.
            gaming_mode_seam=gaming_mode.seam_for(entry, server_dir),
        )
        view.remove_requested.connect(request_removal)
        view.stopped_for_removal.connect(on_single_stopped_for_removal)
        view.action_failed.connect(
            lambda message, name=entry.name: logger.warning(f"{name}: {message}")
        )
        win_theme = window.property("yulon_theme")
        if isinstance(win_theme, str) and win_theme:
            view.apply_theme(win_theme)
        single_views[key] = view
        single_view_list.append(view)
        panels.extend(view.log_panels())
        tabs.addTab(view, entry.name)
        index = tabs.indexOf(view)
        tabs.setTabToolTip(index, str(server_dir))

        def show_status_dot(status: str, view: SingleServerView = view) -> None:
            at = tabs.indexOf(view)
            if at != -1:
                tabs.setTabIcon(at, server_tab_icon(status))

        view.realm_badge.status_changed.connect(show_status_dot)
        status_dots[key] = show_status_dot
        show_status_dot(view.realm_badge.status)
        strip = QWidget(tabs.tabBar())
        strip.setObjectName(TAB_BUTTONS)
        row = QHBoxLayout(strip)
        row.setContentsMargins(0, 0, 0, 0)
        forget = _forget_button(key, entry.name, strip)
        policy = forget.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        forget.setSizePolicy(policy)
        row.addWidget(forget)
        forget_buttons.attach(index, strip)
        navigator.invalidate()
        tabs.setCurrentWidget(view)
        window.servers_changed.emit()

    def drop_single_view(key: tuple[str, Path]) -> None:
        """`drop_controller()` for a single-container tab: shut down, join, unhook, remove."""
        view = single_views.pop(key)
        dot = status_dots.pop(key, None)
        if dot is not None:
            try:
                view.realm_badge.status_changed.disconnect(dot)
            except (RuntimeError, TypeError):  # pragma: no cover - never connected
                pass
        view.shutdown()
        for panel in view.log_panels():
            panel.stop()
            panel.wait(5000)
            if panel in panels:
                panels.remove(panel)
        if view in single_view_list:
            single_view_list.remove(view)
        index = tabs.indexOf(view)
        if index != -1:
            tabs.removeTab(index)
            forget_buttons.tabs_changed()
        navigator.invalidate()
        view.deleteLater()
        window.servers_changed.emit()

    def request_single_removal(key: tuple[str, Path]) -> None:
        """`request_removal()` for a single-container tab: the same question, stop and forget."""
        view = single_views.get(key)
        if view is None or key in removal_pending:
            return
        refusal = single_removal_refusal(view)
        if refusal is not None:
            from yulon.ui.message_box import show_information

            show_information(window, forgetting.REFUSED_TITLE, refusal)
            return
        folder_gone = not key[1].is_dir()
        status = view.realm_badge.status
        facts = forgetting.Facts(
            name=view.entry.name,
            server_dir=key[1],
            wsl_distro=None,
            folder_gone=folder_gone,
            running=None if status == "unknown" else status in ("running", "starting"),
        )
        answer = QMessageBox.question(
            window,
            forgetting.TITLE,
            forgetting.question(facts),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if not said_yes(answer):
            return
        if folder_gone:
            finish_removal(key)
            return
        removal_pending.add(key)
        view.stop_for_removal()

    def on_single_stopped_for_removal(game: str, server_dir: object, ok: bool, why: str) -> None:
        """`on_stopped_for_removal()` for a single-container tab."""
        key = (game, Path(str(server_dir)))
        if key not in removal_pending:
            return
        removal_pending.discard(key)
        view = single_views.get(key)
        if view is None:
            return
        if not ok:
            answer = QMessageBox.question(
                window,
                forgetting.STOP_FAILED_TITLE,
                forgetting.stop_failed_question(view.entry.name, why),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if not said_yes(answer):
                return
        # Asked again, as `on_stopped_for_removal()` does: a press may have begun in the gap.
        refusal = single_removal_refusal(view)
        if refusal is not None:
            from yulon.ui.message_box import show_information

            show_information(window, forgetting.REFUSED_TITLE, refusal)
            return
        finish_removal(key)

    def add_controller(
        game: str,
        server_dir: Path,
        client_dir: Path | None,
        wsl_distro: str | None = None,
        play_client_dir: Path | None = None,
    ) -> None:
        """One tab per (game, server dir); a repeat (e.g. "Use existing…" twice) just focuses it.

        Unless the distro changed. Adopting a WSL-resident server that already
        had a tab used to write the distro to `state.json` and stop there, so
        every button on the open tab kept talking to the LOCAL docker daemon
        until the app was restarted - Start reported nothing up, Stop stopped
        nothing, and none of it said anything was wrong.

        Rebuilt rather than patched in place: `ControllerServices.for_wotlk()`
        bakes the distro into `DockerSql`, `DockerMysql` AND the `Controller`,
        and captures it again in the `logs_source` lambda. Setting
        `controller.wsl_distro` would fix one of those four and leave the
        others pointed at the wrong daemon - the exact half-updated shape this
        branch has already produced four times.
        """
        key = (game, server_dir)
        live = controllers.get(key)
        if live is not None:
            # `None` here means "this caller was not told a distro", NOT "this
            # server is local". `on_installed` never passes one, and "Use
            # existing…" accepts a `\\wsl.localhost\...` folder - the same
            # spelling an adopted server is stored under - so the keys collide.
            # Treating that as a change demoted a working WSL tab to the local
            # daemon: this fix's own failure mode, running backwards
            # (review, 2026-08-26).
            same = wsl_distro is None or live.services.controller.wsl_distro == wsl_distro
            if same:
                tabs.setCurrentWidget(live)
                return
            if (reason := live.teardown_refusal()) is not None:
                # A rebuild is a teardown, and `busy_reason()` exists because one
                # kind of work cannot survive being torn down: the import runs
                # 10-30 minutes inside a blocking `subprocess.run`, so
                # `shutdown()`'s join times out and the deferred delete then
                # destroys a still-running QThread - 0xC0000409, in a LIVE app
                # rather than at exit. The close guard already refuses for this
                # reason; so does this. The tab keeps addressing the old daemon
                # until it is reopened, which is stated rather than silent.
                from yulon.ui.message_box import show_warning

                show_warning(
                    window,
                    "Cannot switch this server over yet",
                    f"{reason}\n\nThe WSL distro has been saved, and this tab will use it "
                    "the next time Yu'lon starts.",
                )
                tabs.setCurrentWidget(live)
                return
            drop_controller(key)
        entry = catalog.get(game)
        services = ControllerServices.for_wotlk(
            entry, server_dir, client_dir, wsl_distro, play_client_dir
        )
        # T36. Unconditional, unlike `uninstall.forget` below: the row is
        # offered on every game's tab (WotLK's client is unread by AzerothCore
        # but still a host path a manifest's `client` step or the Steam entry
        # can use), so every tab built through this closure gets the live
        # write seam rather than only the two families 8.9a gates.
        services.set_client_dir = _remember_client_live(game, server_dir)
        # T181: the ready-to-play client's record, over the same live state.
        services.set_play_client_dir = _remember_play_client_live(game, server_dir)
        # T181, T613 PR-2: on the tab and on every applier it holds, in one call.
        services.bind_other_server_dirs(_other_server_dirs(game, server_dir))
        if services.uninstall is not None:
            # 8.9a. The record is the LAST thing an uninstall forgets, and in a
            # running window "the record" is this closure's live `AppState` -
            # every tab writes into it. The factory's default seam re-reads
            # `state.json`, which is right for a tab built outside a window and
            # wrong here: it would forget this install and silently undo
            # whatever else the session had remembered.
            #
            # No Qt in the seam. It runs on the purge's worker thread, and
            # `_warn_unless_remembered()` opens a QMessageBox - which off the
            # GUI thread is the abort every other note in this file is about.
            # `save_state()`'s `OSError` is caught by `purge.run()` and reported
            # as a warning on a finished uninstall.
            services.uninstall.forget = _forget_live_record(game, server_dir)
        # T676 round 3: the smoke run proves the window BUILDS, not that the
        # servers answer. A polling tab asks docker at once (ps, inspect, the
        # account read: 24 calls for six servers, measured), and on Docker
        # Desktop each can take seconds inside the 60 s the update allows.
        # `status_poll_ms=0` is the tab's own "not polled at all" switch.
        view = (
            ControllerView(entry, services, status_poll_ms=0)
            if in_smoke_test()
            else ControllerView(entry, services)
        )
        view.uninstall_said.connect(lambda text, k=key: uninstall_text.__setitem__(k, text))
        view.uninstalled.connect(on_uninstalled)
        view.client_dir_changed.connect(on_client_dir_changed)
        view.play_client_dir_changed.connect(on_play_client_dir_changed)
        # T95: the Server tab's "Remove from Yu'lon…", and the stop a removal waits for.
        view.remove_requested.connect(request_removal)
        view.stopped_for_removal.connect(on_stopped_for_removal)
        # T187: the Server tab's Play opens this server's launcher window.
        view.open_launcher = _launcher_opener(key)
        # Every failure this view reports also lands in the app log. Each one is
        # already shown on its own tab, but the log is what a user pastes into a
        # bug report, and until now none of them reached it (review, 2026-08-22).
        view.action_failed.connect(
            lambda message, name=entry.name: logger.warning(f"{name}: {message}")
        )
        view.docker_banner.set_runtime_settings_enabled(True)
        view.docker_banner.settings_requested.connect(top_menu.show_settings)
        controllers[key] = view
        controller_views.append(view)
        panels.extend(view.log_panels())
        tabs.addTab(view, entry.name)

        # C28 (T192): the icon is a status dot that follows the Server tab's
        # badge -- through its signal, so T188's held "stopping" shows too --
        # read once now, because the badge already says something.
        def show_status_dot(status: str, view: ControllerView = view) -> None:
            index = tabs.indexOf(view)
            if index != -1:
                tabs.setTabIcon(index, server_tab_icon(status))

        view.realm_badge.status_changed.connect(show_status_dot)
        status_dots[key] = show_status_dot
        show_status_dot(view.realm_badge.status)
        win_theme = window.property("yulon_theme")
        if isinstance(win_theme, str) and win_theme:
            view.apply_theme(win_theme)
        # T95: the ×, on a server page only. Catalog (and T93's Logs) never get
        # one, because only this function attaches it and only to a ControllerView.
        forget_buttons.attach(tabs.indexOf(view), _tab_buttons(key, entry.name))
        # A new page entered the tree; the navigator's focus chain is stale.
        navigator.invalidate()
        # T621: every tab that opens, saved or new, counts its add-ons and modules a little later.
        view.refresh_updates_later()
        # The leaf folder alone was the title, and it is the one part of the
        # path that repeats: the installer suggests the same name every time,
        # so two installs under different parents both read "WoW WotLK —
        # DadsMmoLab". The whole strip is re-titled and not just this tab,
        # because what tells them apart is the shortest tail they do NOT share
        # - a fact about the set, so opening the second tab is what makes the
        # first one's title wrong.
        retitle_controller_tabs(tabs, controllers.values())
        tabs.setCurrentWidget(view)
        # T187: a tab rebuilt over a new ready-to-play client (Make…, Delete), a
        # new client folder or distro: its open launcher drives the new view.
        launcher = launchers.get(key)
        if launcher is not None and shiboken6.isValid(launcher):
            launcher.set_view(view)
        window.servers_changed.emit()

    for install in state.installs:
        if catalog.is_single(install.game):
            add_single_view(install.game, install.server_dir)
            continue
        try:
            add_controller(
                install.game,
                install.server_dir,
                install.client_dir,
                install.wsl_distro,
                install.play_client_dir,
            )
            opened = controllers.get((install.game, install.server_dir))
            if opened is not None:
                opened.put_default_addons_later()  # T612: off the Play path, a few seconds on
        except KeyError:
            logger.warning(f"state.json names unknown game {install.game!r}; skipping")
    # The Catalog was made current before `currentChanged` was connected, so
    # with no server tab nothing has asked yet.
    follow_the_tab_on_screen()

    def _left_behind(game: str, server_dir: Path, client_dir: Path | None) -> Path | None:
        """A ready-to-play client this server left on disk when Yu'lon forgot it (T211 4)."""
        if client_dir is None:
            return None
        try:
            name = catalog.get(game).name
        except KeyError:  # add_controller() says so for an unknown game
            return None
        found = play_client.left_behind(client_dir, name, game=game, server_dir=server_dir)
        if found is not None:
            logger.info(f"{game}: linked the ready-to-play client left at {found} again")
        return found

    def on_installed(game: str, server_dir: object, client_dir: object) -> None:
        sd = Path(str(server_dir))
        cd = Path(str(client_dir)) if client_dir is not None else None
        # Carried over, not defaulted away: `remember()` REPLACES the entry with
        # the same game + dir, and this signal carries no distro - so pointing
        # "Use existing…" at a `\\wsl.localhost\...` folder already known as a
        # WSL server erased the distro from `state.json`, and the next launch
        # built its tab against the local daemon. An install genuinely has no
        # distro to lose, so keeping the known one costs nothing
        # (review, 2026-08-26).
        known = state.find(game, sd)
        # T181, for the distro's reason: dropping it would send this server's
        # module client files back into the player's own client.
        play = known.play_client_dir if known else _left_behind(game, sd, cd)
        state.remember(
            KnownInstall(
                game=game,
                server_dir=sd,
                client_dir=cd,
                wsl_distro=known.wsl_distro if known else None,
                play_client_dir=play,
            ).keeping_unknown_fields_of(known)
        )
        _warn_unless_remembered(state, window)
        if catalog.is_single(game):
            add_single_view(game, sd)
            return
        add_controller(game, sd, cd, known.wsl_distro if known else None, play)

    def on_fresh_install(game: str, server_dir: object, client_dir: object) -> None:
        """A FRESH install ended with the world up and, since T87, with its
        channel keys written, so the tab may mint and prove its account now
        rather than on the next Start.

        Hung off `fresh_install`, not `installed`: "Use existing..." emits
        `installed` too, wrote nothing, and a tab opened over a folder the user
        merely pointed at must not write a row into his auth database
        (review, 2026-09-18). Looked up rather than returned: a repeat install
        into a known folder focuses the existing tab, and that tab is the one
        to ask.
        """
        view = controllers.get((game, Path(str(server_dir))))
        if view is not None:
            view.settle_channel_after_install()
            view.put_default_addons_in()

    def on_adopted(game: str, server_dir: object, client_dir: object, wsl_distro: object) -> None:
        """A server adopted from a WSL distro, which is remembered with it.

        The distro is recorded rather than re-derived on every start: a server
        inside a distro answers only to that distro's docker, and working it out
        again later would mean guessing from a path. See
        `pyplan/wsl-resident-servers.md`.
        """
        sd = Path(str(server_dir))
        cd = Path(str(client_dir)) if client_dir is not None else None
        distro = str(wsl_distro) if wsl_distro else None
        # T181: a re-adopt of a known server keeps its ready-to-play client.
        known = state.find(game, sd)
        play = known.play_client_dir if known else _left_behind(game, sd, cd)
        state.remember(
            KnownInstall(
                game=game, server_dir=sd, client_dir=cd, wsl_distro=distro, play_client_dir=play
            ).keeping_unknown_fields_of(known)
        )
        _warn_unless_remembered(state, window)
        add_controller(game, sd, cd, distro, play)

    catalog_view.installed.connect(on_installed)
    catalog_view.fresh_install.connect(on_fresh_install)
    catalog_view.adopted.connect(on_adopted)
    # T807: the tile's "Open server" press — the window already knows how to find a
    # server's tab (the launcher's "Server tab…" uses it).
    catalog_view.open_server.connect(show_server_tab)

    # README §10: non-blocking update check on a background thread; the bar only
    # if a `-Public` release is newer than this build and has not been skipped.
    class _UpdateWorker(QObject):
        done = Signal(object)

        def run(self) -> None:
            # `check_with_cache` since T90: at most one request a day, and the
            # answer in `update.json` is re-judged against THIS version.
            #
            # `done` is emitted whatever happens. The check promises never to
            # raise, and this is what that promise is FOR — but a promise is an
            # invitation, and the one thing this thread must not do is exit
            # without emitting: nothing else ever clears the "Checking for
            # updates…" the button put on the bar.
            try:
                result: object = check_with_cache()
            except Exception as exc:  # pragma: no cover - the check catches its own
                logger.warning(f"the update check raised despite its contract: {exc!r}")
                result = None
            self.done.emit(result)

    class _UpdateHost(QObject):
        """Owns the update slots ON THE GUI THREAD so the worker's signal is queued.

        A plain function has no thread affinity: connected to a worker-thread
        signal it runs on the WORKER (verified on PySide6 6.11.2 — an explicit
        QueuedConnection does not change that), touching `update_bar` off the GUI
        thread. Only a QObject-bound slot is delivered on this thread
        (review finding, 2026-08-21).

        `check`, `run_job`, `make_dialog` and `open_url` are attributes and not
        hard-wired calls, because every one of them is something a test must be
        able to replace: the check talks to GitHub, the runner starts a thread,
        `QDialog.exec()` blocks an offscreen run forever, and the opener hands a
        URL to the desktop. The defaults are what the app runs.

        **Only one check at a time**, and that is not tidiness: two checks in
        flight are two writers of `update.json`, and the loser of that race
        used to be whatever the player did in between (see `update_state`'s
        `_LOCK`). The lock makes the file safe; this makes the app honest —
        one answer per question asked.
        """

        def __init__(self, parent: QObject) -> None:
            super().__init__(parent)
            self.check: Callable[[], object] = lambda: check_with_cache(force=True)
            self.run_job = threaded_job_runner(window)
            self.make_dialog: Callable[[UpdateCheck], UpdateDialog] = lambda result: UpdateDialog(
                result,
                action_label=action_label(self.current_install(), result),
                parent=window,
                open_url=self.open_a_notes_link,
            )
            self.open_url: Callable[[str], bool] = default_open_url
            self._offered: UpdateCheck | None = None
            self._checking = False
            self.startup_thread: QThread | None = None
            """The launch check's thread, set once it exists. A manual check waits for it."""
            # The install-side seams (T90 plan 3). Every one of them is
            # something a test must be able to replace: `detect_install()`
            # reads this process's own frozen-ness, `apply_update` downloads
            # and unpacks, `start_helper` starts a process that outlives this
            # one, and `close()` ends the app.
            self.current_install: Callable[[], Install] = detect_install
            self.other_copies: Callable[[Path], list[int]] = lambda exe: other_instances(
                exe, os.getpid()
            )
            self.apply: Callable[..., object] = apply_update
            self.start_helper: Callable[..., Any] = start_helper
            self.end_helper: Callable[[Any], bool] = end_helper
            self.release_after: Callable[[Install, Any], None] = release_after
            self.discard_script: Callable[[Any], None] = discard_script
            self.make_way: Callable[..., str | None] = make_way
            self._helper: Any = None
            """A helper that would not stop. While one is here, no second is started."""
            # `window.close()` answers a bool; nothing here reads it, and
            # typing the seam as taking none and returning one would make a
            # test's `lambda: closed.append(1)` the odd one out.
            # T540: through `yulon_quit`, read at the call: with the tray up a
            # `close()` only hides the window, and the helper waits for an exit.
            self.close_window: Callable[[], object] = lambda: window.yulon_quit()
            self.refusal: Callable[[], str | None] = lambda: close_refusal(window)
            self.make_progress: Callable[[str], Any] = lambda version: UpdateProgressDialog(
                version, parent=window
            )
            self.await_helper: Callable[[Path, str], bool] = lambda stamp, nonce: wait_for_helper(
                stamp, holds=nonce
            )
            self._progress: Any = None
            self._installing = False
            self._restarting = False
            """One restart attempt at a time; a re-entrant click made two helpers."""
            self._ready: Any = None
            """A staged update whose close gate refused. Pressing again replaces it."""

        @Slot(object)
        def startup_result(self, result: object) -> None:
            """The launch check, which is quiet: it speaks only to offer an update."""
            if isinstance(result, UpdateCheck) and should_announce(result):
                self._offered = result
                update_bar.show_update(result)

        @Slot(object)
        def manual_result(self, result: object) -> None:
            """The button's check, which always answers.

            The 2026-08-31 post-mortem was a check that failed silently, so a
            failure the user ASKED for is shown. A skipped version is shown too:
            they pressed the button, and hiding the answer to a question they
            just asked is the same defect in a smaller box.
            """
            self._settle()
            if not isinstance(result, UpdateCheck):
                update_bar.show_message("Could not check for updates.")
            elif result.available:
                self._offered = result
                update_bar.show_update(result)
            elif result.error:
                update_bar.show_message(f"Could not check for updates: {result.error}")
            else:
                update_bar.show_message(
                    f"You have the newest version ({result.current}).", fade=True
                )

        @Slot(object)
        def manual_failed(self, problem: object) -> None:
            """`OnError` from `job.py`: the exception the check raised, which it should not."""
            self._settle()
            update_bar.show_message(f"Could not check for updates: {problem}")

        def _settle(self) -> None:
            """One check is over: the button works again. Called by BOTH outcomes."""
            self._checking = False
            check_button.setEnabled(True)

        def open_a_notes_link(self, url: str) -> bool:
            """A link the release body carried. Neutral wording: it is not our page.

            "The download page is: https://evil.example/x" would lend this
            app's own update flow as a character reference to a host the
            release body chose, and put it on the clipboard under that sentence
            (second cold review, 2026-09-21).
            """
            return self.open_or_say(url, what="The link")

        def open_or_say(self, url: str, what: str = "The download page") -> bool:
            """Open `url`, or put it on the bar where the player can get at it.

            The yulon-arch gate (2026-09-21): a box with no browser and no
            `xdg-open`. "Open download page" closed the dialog and then nothing
            happened and nothing was said — `openUrl()` answers a bool and this
            app dropped it. Both routes out of the dialog come here, so there
            is one fallback rather than two.

            `url` is always a string that has already been vetted — through
            `safe_release_url` for the action button, through the scheme check
            for a link in the notes. The raw `html_url` never reaches this, so
            it can never reach the screen or the clipboard either.

            `keep_details` when an offer is standing: the message must not take
            away "See what's new", which was the only route left back to the
            release notes once the browser had refused.
            """
            try:
                opened = bool(self.open_url(url))
            except Exception as exc:  # a missing desktop helper can raise
                logger.info(f"opening {url} failed: {type(exc).__name__}: {exc}")
                opened = False
            if opened:
                return True
            keep = self._offered is not None
            if len(url) > ABSURD_URL_CHARS:
                # A release body chose this string. Past a few thousand
                # characters it is not a link anybody is going to use, and it
                # has no business on the bar or on the clipboard.
                logger.info(f"refusing to show a {len(url)}-character link")
                update_bar.show_message(
                    "Could not open the link, and it is too long to show.", keep_details=keep
                )
                return False
            copied = self._copy(url)
            tail = " It is on your clipboard." if copied else ""
            update_bar.show_message(
                f"Could not open a browser. {what} is: {_short(url)}{tail}",
                keep_details=keep,
            )
            return False

        @staticmethod
        def _copy(url: str) -> bool:
            """Put `url` on the clipboard. False if this machine has none."""
            try:
                clipboard = QGuiApplication.clipboard()
                if clipboard is None:
                    return False
                clipboard.setText(url)
            except Exception as exc:  # no display, no clipboard
                logger.info(f"could not copy {url} to the clipboard: {exc}")
                return False
            return True

        @Slot()
        def check_now(self) -> None:
            if self._checking:
                return
            startup = self.startup_thread
            if startup is not None and startup.isRunning():
                # The launch check is already asking the same question. Saying
                # so beats a second request and a second writer of update.json.
                update_bar.show_message("Yu'lon is already checking for updates.")
                return
            self._checking = True
            check_button.setEnabled(False)
            update_bar.show_message("Checking for updates…")
            self.run_job(self.check, self.manual_result, self.manual_failed)

        @Slot()
        def open_details(self) -> None:
            """Show what is in the release, and do what the player answers.

            What the action button SAYS is what pressing it does, and
            `action_label()` decides both from the same two facts: what kind of
            install this is, and whether the release can be proved. A packaged
            install with checksums and its own artifact gets "Update now"; a
            read-only folder or a Mac gets "Download"; everything else gets the
            release page.

            `deleteLater()` and not simply letting it fall out of scope: the
            dialog is parented to the window, so Qt owns it for the lifetime of
            the app, and every click of "See what's new" would leave another
            one — with its document, its notes and its three buttons — parked
            on the window until the process exits.
            """
            offered = self._offered
            if offered is None:
                return
            dialog = self.make_dialog(offered)
            try:
                dialog.exec()
                choice = dialog.choice
            finally:
                dialog.deleteLater()
            if choice is UpdateChoice.SKIP:
                skip_version(str(offered.latest))
                update_bar.clear()
            elif choice is UpdateChoice.UPDATE:
                self.start_update(offered)

        def start_update(self, offered: UpdateCheck) -> None:
            """The action button was pressed. Install, save, or open the page.

            **The busy question is asked here and nowhere else**, through
            `close_refusal()` — the same function the window's own close filter
            asks. An update ends in `window.close()`, so starting one during a
            database import would be a way to close the window past the guard
            that exists to stop exactly that.
            """
            install = self.current_install()
            ready = self._ready
            if ready is not None and ready.version == str(offered.latest):
                # **The verified build is already staged** and this press is the
                # one the bar asked for after a refused restart. Downloading and
                # unpacking 90 MB again to reach the same bytes is a minute of
                # the player's time for nothing (cold review 2).
                logger.info(f"self-update: reusing the staged {ready.version}")
                self.restart_into(ready)
                return
            if action_label(install, offered) == OPEN_PAGE:
                # The feed chose this string, not this app: `html_url` is
                # handed to the desktop, which starts whatever its scheme says.
                # `safe_release_url` is the rule; `open_or_say` is what happens
                # when there is no browser to hand it to.
                self.open_or_say(safe_release_url(offered.url))
                return
            reason = self.refusal()
            if reason is not None:
                logger.info(f"update refused while busy: {reason}")
                from yulon.ui.message_box import show_information

                show_information(
                    window,
                    "Yu'lon is still working",
                    f"Yu'lon can update when this is finished: {reason}",
                )
                return
            if self._installing or self._restarting:
                return
            self._installing = True
            version = str(offered.latest)
            progress = self.make_progress(version)
            # Parented to the window, so Qt owns it for the lifetime of the
            # app — which is why it is handed back with `deleteLater()` on
            # every path out, exactly as the what's-new dialog is. Without it
            # every press left another dialog parked on the window.
            self._progress = progress
            relay = progress.relay
            cancelled = progress.cancel_event.is_set

            def work() -> object:
                return self.apply(
                    offered,
                    install,
                    downloads_dir=downloads_dir(),
                    pid=os.getpid(),
                    progress=relay.emit_progress,
                    stage_changed=relay.emit_stage,
                    cancelled=cancelled,
                )

            # `show()` and not `exec()`: `exec()` spins a nested event loop
            # that does not return until the dialog closes, and the job runner
            # would then be started from inside it — or, with `run_inline`,
            # would have finished and closed the dialog before `exec()` was
            # ever reached, leaving an offscreen run waiting on a window that
            # is already gone. `setModal(True)` + `show()` is modal to the
            # user and not to this function.
            progress.show()
            self.run_job(work, self.install_done, self.install_failed)

        @Slot(object)
        def install_done(self, outcome: object) -> None:
            """The update finished. Either restart into it, or say where it was saved.

            **Cancel is checked here as well as in the worker** (cold review 2,
            S4). The worker's last look at the event is before it writes the
            helper; this slot runs on the GUI thread, queued, and a Cancel
            pressed in that window would otherwise have been ignored — the app
            would have started the helper and closed itself under a player who
            had just said not to.
            """
            self._installing = False
            progress, self._progress = self._progress, None
            cancelled = progress is not None and progress.cancel_event.is_set()
            if progress is not None:
                progress.close_now()
            if cancelled:
                logger.info("self-update: cancelled after the work finished; discarding it")
                self.discard_staged()
                return
            if isinstance(outcome, ReadyToRestart):
                self.restart_into(outcome)
            elif isinstance(outcome, SavedForManualInstall):
                self.show_saved(outcome)

        def discard_staged(self) -> None:
            """Throw away a staged build nobody is going to install. Never raises.

            **The script of a helper that is still running is not rubbish**
            (round 6): after a helper that would not stop, `_ready` holds that
            attempt, and removing its file here would be deleting a script out
            from under a live process. Harmless on Linux, where the kernel
            keeps the open file, and not something to rely on.
            """
            ready, self._ready = self._ready, None
            running = self._helper is not None and not _has_stopped(self._helper)
            if ready is not None and running:
                logger.info("self-update: leaving the script of a helper that is still running")
            elif ready is not None:
                self.discard_script(ready.plan)
            try:
                install = self.current_install()
                for name in work_names_const:
                    discard_ours(install, name)
            except Exception as exc:  # noqa: BLE001 - tidying must not raise at a slot
                logger.info(f"self-update: could not discard the staged build: {exc}")

        def restart_into(self, ready: ReadyToRestart) -> None:
            """Start the helper and close — **once that helper has proved it is ours**.

            The handshake, in order, and every step of it was paid for:

            1. **one attempt at a time.** `_restarting` is set for the whole of
               this, because a click delivered inside `processEvents()` used to
               re-enter and produce two helpers on one install (round 4, M3).
            2. **is anything refusing a close now?** The work takes minutes and
               a player can start a database import in them (cold review 1).
            3. **is the staged build still there, and is it ours?** A second
               copy, a `/tmp` sweep or the player can have taken it away.
            4. **arm**: a fresh nonce and a script named after it, written now.
            5. **start**, keeping the handle, and wait for a stamp holding THIS
               nonce. A stale stamp answers nothing (round 4, M2).
            6. **no stamp → stand down**: write the stand-down file, terminate
               the process we started, wait for it, and only then speak. An
               orphan used to swap twelve seconds after the app had told the
               player that nothing had changed (round 4, M1).
            """
            if self._restarting:
                logger.info("self-update: a restart is already under way; ignoring")
                return
            progress = self._progress
            if progress is not None and progress.cancel_event.is_set():
                self.discard_staged()
                return
            reason = self.refusal() or self._another_copy_is_open()
            if reason is not None:
                self._ready = ready
                logger.info(f"self-update: staged {ready.version}, waiting for: {reason}")
                update_bar.show_message(
                    f"The update to {ready.version} is ready; it will be installed when "
                    f"this is finished: {reason} — press Update now again.",
                    keep_details=True,
                )
                return
            install = self.current_install()
            gone = staging_is_intact(install, ready.plan)
            if gone is not None:
                self._ready = None
                self.discard_staged()
                logger.info(f"self-update: not closing; the staged update is gone ({gone})")
                update_bar.show_message(
                    f"The update Yu'lon had prepared is no longer there ({gone}). Nothing was "
                    "changed — press Update now again.",
                    keep_details=True,
                )
                return
            self._restarting = True
            try:
                self._try_to_restart(install, ready)
            finally:
                self._restarting = False

        def _try_to_restart(self, install: Install, ready: ReadyToRestart) -> None:
            """The half of `restart_into` that owns a running helper.

            **Nothing is cleared on the way in** (round 5, N2). `clear_stamp`
            removes the stand-down file as well as the stamp, and a helper from
            an earlier attempt that is still running reads that file: clearing
            it before the helper is confirmed gone is telling it to carry on
            after all. A stale stamp costs nothing here — it cannot hold this
            attempt's nonce — so the clearing belongs where the proof is, in
            `release_after()`, once the helper has really gone.
            """
            if self._helper is not None and not _has_stopped(self._helper):
                logger.warning("self-update: a helper from an earlier press is still running")
                self._ready = ready
                update_bar.show_message(
                    "An installer Yu'lon started is still running, so nothing was changed. "
                    "Close Yu'lon and open it again, then press Update now.",
                    keep_details=True,
                )
                return
            try:
                armed = arm(ready.plan)
            except Exception as exc:  # noqa: BLE001 - a refusal, not a crash
                logger.warning(f"self-update: could not write the helper: {exc}")
                self._ready = ready
                update_bar.show_message(
                    f"Yu'lon could not write the installer ({exc}), so nothing was changed.",
                    keep_details=True,
                )
                return
            attempt = dataclasses.replace(ready, plan=armed)
            try:
                handle = self.start_helper(armed)
            except Exception as exc:  # noqa: BLE001 - AppLocker, a missing shell, a full disk
                # **Nothing may escape this slot.** It runs on the GUI thread
                # from a queued signal, where an exception is a traceback
                # nobody sees and an app that has done half an update.
                logger.warning(f"self-update: the installer would not start: {exc}")
                # Nothing ran it, so nothing will delete it.
                self.discard_script(armed)
                self._ready = ready
                update_bar.show_message(
                    f"Yu'lon could not start the installer ({exc}), so nothing was changed. "
                    "You can install the new version by hand from the release page.",
                    keep_details=True,
                )
                return
            if self.await_helper(helper_stamp(install), armed.nonce):
                self._ready = None
                logger.info(f"self-update: the helper is running; closing for {ready.version}")
                self.close_window()
                return
            # **Never close on faith, and never leave one running.**
            stand_down(install, armed)
            self._ready = attempt
            if not self.end_helper(handle):
                # It would not stop. Saying "press Update now again" here is
                # what sent a second helper in beside a live one; the honest
                # answer is that this session cannot try again.
                self._helper = handle
                logger.warning("self-update: the helper did not report in and would not stop")
                update_bar.show_message(
                    "Yu'lon could not start the installer and could not stop it either, so "
                    "nothing was changed. Close Yu'lon and open it again before trying the "
                    "update, or install the new version by hand from the release page.",
                    keep_details=True,
                )
                return
            # **Only now**: the lock this helper took (dash runs no EXIT trap on
            # a signal, and TerminateProcess runs nothing at all), and then the
            # stamp and stand-down, which nothing is left to read.
            self.release_after(install, armed)
            self._helper = None
            logger.warning("self-update: the helper did not report in; not closing")
            # **Why it did not report in matters** (round 6). A helper that
            # exits 73 found the lock already held, and asking the player to
            # press again then asks them to watch the same thing happen for the
            # rest of the session. So the lock is looked at: rubbish is cleared
            # and the press is worth making; a live holder that will not let go
            # is named, and the way out is closing Yu'lon rather than pressing.
            stuck = self.make_way(install, tick=pump)
            if stuck is not None:
                update_bar.show_message(
                    f"Yu'lon could not start the installer: {stuck}",
                    keep_details=True,
                )
                return
            update_bar.show_message(
                "Yu'lon could not start the installer, so nothing was changed. "
                "Press Update now again, or install the new version by hand from the "
                "release page.",
                keep_details=True,
            )

        def _another_copy_is_open(self) -> str | None:
            """Is a second Yu'lon running out of this same install?

            **Two copies open is how an install gets lost** (cold review 1):
            the first one's helper moves the entries under the second one, and
            the second one's next start then reads a tree that was replaced
            beneath it. Asked here, immediately before the helper is started,
            because that is the last moment at which the answer is still true.

            Linux reads `/proc/<pid>/exe`. On Windows there is no such answer
            here, and the honest statement is that the open files are what
            refuses: the helper's `Move-Item` fails on a locked entry and rolls
            everything back. That is on the gate list rather than claimed.
            """
            install = self.current_install()
            target = install.target
            if target is None or not install.executable:
                return None
            others = self.other_copies(target / install.executable)
            if not others:
                return None
            logger.info(f"self-update: {len(others)} other copy/copies of Yu'lon are open")
            return (
                "another copy of Yu'lon is open from the same folder. Close it and press "
                "Update now again."
            )

        def show_saved(self, outcome: SavedForManualInstall) -> None:
            """A verified file the player installs themselves (macOS, a read-only folder)."""
            shown = outcome.path if outcome.path.suffix == ".dmg" else outcome.path.parent
            try:
                self.open_url(QUrl.fromLocalFile(str(shown)).toString())
            except Exception as exc:  # a missing desktop helper can raise
                logger.info(f"could not open {shown}: {type(exc).__name__}: {exc}")
            update_bar.show_message(
                f"Saved to {outcome.path}. Close Yu'lon, then install it.", keep_details=True
            )

        @Slot(object)
        def install_failed(self, problem: object) -> None:
            """A refusal, or a cancel. Both leave the running install exactly as it was."""
            self._installing = False
            self._ready = None
            progress, self._progress = self._progress, None
            if isinstance(problem, Cancelled):
                if progress is not None:
                    progress.close_now()
                return
            logger.info(f"self-update refused: {problem}")
            if progress is not None:
                # NOT closed: the reason replaces the bar and the dialog waits
                # for the player to read it. `finish_error` is what makes Close
                # the one button, and what lets Esc really close from then on.
                progress.finish_error(str(problem))
            else:  # pragma: no cover - there is always a dialog on this path
                update_bar.show_message(f"Could not install the update: {problem}")

    update_host = _UpdateHost(window)
    update_bar.details_requested.connect(update_host.open_details)
    window.setProperty("update_bar", update_bar)
    window.setProperty("update_host", update_host)
    # The first start after a swap: the previous build is beside this one under
    # `.old`, and this is the earliest moment it is provably not needed.
    announce_previous_update(update_bar)

    check_button = QPushButton("Check for Yu'lon updates", window)
    check_button.setObjectName(CHECK_UPDATES_BUTTON)
    # Placed inside the Settings submenu panel (`SettingsView.add_action`).
    check_button.clicked.connect(update_host.check_now)
    settings_view.add_action(check_button)

    def _open_settings_panel() -> None:
        top_menu.show_settings()
        _bring_to_front(window)

    def _prepare_engine_stop_on_gui_thread() -> Callable[[], str | None] | None:
        """Check T711 restore guards on the GUI thread and snapshot plain controllers."""
        if close_refusal(window, strict=True) is not None:
            return None
        wotlk_targets: list[tuple[str, Any]] = []
        for view in list(controllers.values()):
            ctrl = view.services.controller
            if ctrl.wsl_distro is not None:
                continue
            if not view.agrees_to_stop():
                return None
            wotlk_targets.append((view.entry.name, ctrl))
        single_targets: list[tuple[str, Any]] = []
        for sview in list(single_views.values()):
            if isinstance(sview.controller, ProcessController):
                continue
            single_targets.append((sview.entry.name, sview.controller))

        def _stop_snapshotted_servers() -> str | None:
            from yulon.ui.controller_view import EngineMismatch

            for name, ctrl in wotlk_targets:
                if forgetting.engine_sentence(ctrl.server_dir) is not None:
                    continue
                try:
                    st = ctrl.status()
                    if st.any_running:
                        ctrl.stop()
                except EngineMismatch:
                    continue
                except Exception as exc:  # noqa: BLE001
                    return f"{name} could not be saved and stopped first: {exc}"
            for name, sctrl in single_targets:
                if forgetting.engine_sentence(sctrl.server_dir) is not None:
                    continue
                try:
                    sctrl.stop()
                except Exception as exc:  # noqa: BLE001
                    return f"{name} could not be stopped first: {exc}"
            return None

        return _stop_snapshotted_servers

    def _rebuild_local_tabs_for_runtime(*, show_settings_after: bool) -> None:
        """Rebuild local server tabs so engine guards reflect the newly chosen runtime."""
        if close_refusal(window, strict=True) is not None:
            return
        local_keys = [
            key
            for key, live in list(controllers.items())
            if live.services.controller.wsl_distro is None
        ]
        rebuilding: list[tuple[str, Path, Path | None, Path | None]] = []
        for key in local_keys:
            live = controllers.get(key)
            if live is None or live.teardown_refusal() is not None:
                continue
            known = state.find(*key)
            c_dir = known.client_dir if known is not None else None
            p_dir = known.play_client_dir if known is not None else None
            drop_controller(key)
            rebuilding.append((key[0], key[1], c_dir, p_dir))
        for game_id, s_dir, c_dir, p_dir in rebuilding:
            add_controller(game_id, s_dir, c_dir, None, p_dir)
        if not in_smoke_test():
            for sview in list(single_views.values()):
                if not isinstance(sview.controller, ProcessController):
                    sview.poll()
        if show_settings_after:
            top_menu.show_settings()

    settings_view.runtime_panel.bind_coordinators(
        busy_reason=lambda: close_refusal(window, strict=True),
        prepare_engine_stop=_prepare_engine_stop_on_gui_thread,
    )
    settings_view.runtime_switched.connect(
        lambda _chosen: _rebuild_local_tabs_for_runtime(show_settings_after=True)
    )
    catalog_view.runtime_selected.connect(
        lambda _chosen: _rebuild_local_tabs_for_runtime(show_settings_after=False)
    )

    window.yulon_open_settings = _open_settings_panel
    top_menu.settings_button.clicked.disconnect()
    top_menu.settings_button.clicked.connect(lambda _checked=False: window.yulon_open_settings())

    if in_smoke_test():
        # No launch check: it would ask GitHub and write `update.json` in the
        # player's own config directory, from a build that is not installed
        # yet. The window is built either way, which is what the smoke run
        # exists to prove.
        logger.info("YULON_SMOKE_TEST set: the launch update check is not started")
        fit_to_screen(window, DEFAULT_WINDOW_SIZE, MINIMUM_WINDOW_SIZE)
        window.setProperty("tabs", tabs)
        window.yulon_log_panels = panels
        window.yulon_controllers = controller_views
        window.yulon_single_views = single_view_list
        assert isinstance(window, QWidget)
        return window

    # T179: the temporary client copies an Uninstall could not remove, retried once
    # now and off the GUI thread; what is left is logged and said in the bar. Not
    # under the smoke test above, which must change nothing on the machine.

    sweep_jobs = threaded_job_runner(window)
    window.yulon_sweep_jobs = sweep_jobs

    def _swept(notice: object) -> None:
        # Below an update offer and the "Updated to" announcement: it waits for them.
        if isinstance(notice, LeftoverNotice):
            update_bar.offer_notice(notice.text, on_shown=lambda: leftover_notice_shown(notice))

    def _sweep_failed(exc: object) -> None:
        logger.warning(f"could not retry removing the temporary client copies: {exc}")

    sweep_jobs(lambda: sweep_leftover_client_copies(), _swept, _sweep_failed)

    update_thread = QThread(window)
    update_worker = _UpdateWorker()
    update_worker.moveToThread(update_thread)
    # So a manual check can see that this one is still asking (`check_now`).
    update_host.startup_thread = update_thread
    update_thread.started.connect(update_worker.run)
    update_worker.done.connect(update_host.startup_result)
    update_worker.done.connect(update_thread.quit)
    # `setProperty` does NOT keep a Python object alive - a Qt property holds a
    # QObject*, not a reference - so `update_worker` used to die the moment this
    # function returned, and the thread started three lines down then called
    # `run` on freed memory whenever the OS got round to scheduling it. Native
    # backtrace on yulon-ubuntu (2026-08-28): `QThread::started` ->
    # `SignalManager::qt_metacall` -> SIGBUS in `QMetaMethod::name()`, at the
    # end of test_main.py where a window is dropped. `in_flight()` owns the pair
    # until the thread has finished; the properties stay for
    # `_stop_background_threads`, which joins by them.
    # Imported here, not at module scope: `main.py` keeps every Qt import inside
    # the functions that build a window, so `--provision` runs on a box with no
    # Qt at all. A module-level import of this contradicted the file's own
    # lazy-import comments (review, 2026-08-28).
    from yulon.ui.widgets.job import in_flight

    in_flight().hold(update_thread, update_worker, label=UPDATE_CHECK_LABEL)
    window.setProperty("update_thread", update_thread)
    window.setProperty("update_worker", update_worker)
    update_thread.start()
    fit_to_screen(window, DEFAULT_WINDOW_SIZE, MINIMUM_WINDOW_SIZE)
    window.setProperty("tabs", tabs)
    # The live lists themselves, not a copy of either - see `_Window`.
    window.yulon_log_panels = panels
    window.yulon_controllers = controller_views
    window.yulon_single_views = single_view_list
    window.yulon_logs_view = logs_view
    window.yulon_catalog_view = catalog_view
    window.yulon_close_refusal = lambda strict=False: close_refusal(window, strict=strict)
    # T690: a removal waiting for its Stop; quitting drops it, and the tray's box says so.
    window.yulon_removal_pending = lambda: bool(removal_pending)
    assert isinstance(window, QWidget)
    return window


PROVISION_READY = 0
PROVISION_MANUAL = 2
PROVISION_REBOOT = 3


def provision_headless() -> int:
    """Run the Docker provisioning chain with no GUI and report machine-readably.

    Two audiences, and neither of them can drive a window.

    Support: "run Yu'lon with --provision and send me the JSON" answers, in one
    step, every question about why Docker will not come up on a user's machine —
    which of the steps ran, which were skipped and why, and what is left that
    only they can do.

    The clean-box harness (checklist 6.3's "proven on a clean box"): on Windows
    every shipped catalog entry is `platforms: ["linux"]`, so the engine's
    `preflight()` refuses before `ensure_docker()` is ever reached and the chain
    cannot be exercised through the app at all. That chain is nonetheless where
    the four Cross-cutting Windows defects live — download over a verified
    connection, silent install, find the executable that was just installed,
    start it, poll for ready, then build an argv from a CLI this process's own
    PATH never contained. This entry point is how those get exercised on a real
    clean box before 6.2/6.3 make them reachable the ordinary way.

    Exit codes are the harness's control flow, not decoration:
      0  ready — a daemon answers and nothing is outstanding
      3  a reboot is required first (`wsl --install` forces one on a box with no
         WSL), so nothing after it can be judged yet; reboot and run again
      2  not ready, and what remains needs a human

    On Linux, 2 is the *expected* outcome rather than a fault: there is nobody
    here to ask, and the app never runs anything as root with nobody asked (T700),
    so nothing is installed or started and the commands are printed for the user
    to run.
    """
    # The same defect's other half: the human-readable lines below put that same
    # step text through `logging`, and a cp1252 stream cannot encode it either.
    # One home for the rule since 2026-09-03 -- `install_wiring` needed it too
    # and did not have it, which is what stopped the first Windows gate.
    use_utf8_streams()
    logger.info("Yu'lon provisioning (headless)")
    report = platform.ensure_docker()
    payload = {
        "platform": str(report.platform),
        "done": list(report.done),
        "skipped": list(report.skipped),
        "manual_steps": list(report.manual_steps),
        "reboot_required": report.reboot_required,
        "docker_ready": report.docker_ready,
        "ok": report.ok,
        # What happened to the docker-group question. Headless has nobody to
        # ask, so on Linux this is always "not-asked" and the exact command is
        # in `manual_steps` — which makes exit 2 the expected outcome of a
        # clean Linux provision, not a failure. Support reads this line to tell
        # "the user declined root-equivalent access" apart from "it broke".
        "docker_group": str(report.docker_group),
        # Which docker CLI this process resolved, or null. On a clean Windows box
        # this is the single most useful line in the report: it is the difference
        # between "the installer ran" and "the process that ran it can now use
        # what it installed", which is Cross-cutting defect 3 and is invisible
        # from anywhere else.
        "docker_cli": platform.docker_program(),
    }
    # Written to stdout as one line so a harness can parse it without caring
    # about the human-readable logging that shares this stream.
    #
    # `ensure_ascii` is left at its default, and that is the whole point: this
    # ran as `yulon.exe --provision > log 2>&1` on a clean Windows 11 box and
    # died here with UnicodeEncodeError, because a redirected Windows stdout is
    # cp1252 and platform's own step text contains an arrow ("downloaded the
    # installer -> C:\..."). The run had already spent a 659 MB download by
    # then. JSON escapes non-ASCII as \uXXXX, so an ASCII-safe line is not a
    # lossy one -- json.loads returns the identical object (clean-box run,
    # 2026-08-23).
    print("YULON_PROVISION_JSON " + json.dumps(payload))
    for step in report.done:
        logger.info("did: %s", step)
    for step in report.skipped:
        logger.warning("skipped: %s", step)
    for step in report.manual_steps:
        logger.warning("you must: %s", step)
    if report.reboot_required:
        return PROVISION_REBOOT
    return PROVISION_READY if report.ok else PROVISION_MANUAL


def _regain_docker_group() -> None:
    """Restart under `sg docker` when that is all that stands between us and Docker.

    The SILENT half of the fix, and deliberately silent: it runs before the
    window exists and before any Docker question is asked, so the user never
    sees the process it replaces. There is nothing to click and nothing to
    explain -- the app simply opens able to use Docker.

    It covers the user who was joined to the group and then closed the launcher.
    The other half is `CatalogView._offer_a_restart_instead()`, which covers the
    user still sitting in the session the join happened in; that one has to ask,
    because it throws away a running application.

    Not one `os.getgroups()` call. Off Linux `docker_group_reexec()` returns
    None on a `sys.platform` check and spends nothing else. On Linux, before it
    can return None, it spends an env read, a `geteuid()`, a
    `shutil.which("sg")` PATH scan, `os.getgroups()`, and one `grp.getgrgid()`
    per gid -- and for a user who is NOT in the docker group, which is every
    Linux user who has not provisioned Docker, also a `pwd.getpwuid()` and a
    SUBPROCESS (`id -nG <user>`, 5s timeout). All of it runs as the first
    statement of `main()`, before QApplication exists, so a host where that
    subprocess is slow delays the window with nothing on screen yet to say why.
    """
    platform.restart_under_docker_group()


def _busy_reasons(window: object, *, strict: bool = False) -> list[str]:
    """Every reason the window must not close now: each server tab's, the Catalog's, the Logs tab's.

    Module-level so a test can ask it of the real window; `close_refusal()` is
    the one caller, and it answers both the close guard and the self-update.
    A server tab answers `teardown_refusal()` (T690): the ONE predicate every
    door that tears a tab down asks, which counts a Restore, a backup, a network
    apply, a module job and a Start/Stop/Restart as well as the jobs
    `busy_reason()` lists. The Catalog is here because an install runs on its own
    log and belongs to no server tab (Quit used to cancel it silently). The Logs
    tab is here because a support save can sit in a docker read for longer than
    the exit join waits (`in_flight().wait_all(8000)` in
    `_stop_background_threads()`), and a QThread destroyed while running
    aborts the process (T93).
    """
    views: list[object] = [
        *getattr(window, "yulon_controllers", []),
        *getattr(window, "yulon_single_views", []),
    ]
    for name in ("yulon_catalog_view", "yulon_logs_view", "yulon_settings_view"):
        extra = getattr(window, name, None)
        if extra is not None:
            views.append(extra)
    reasons: list[str] = []
    for view in views:
        tab_refusal = getattr(view, "teardown_refusal", None)
        if tab_refusal is not None:
            reason = tab_refusal(quitting=not strict)
        else:
            ask = getattr(view, "busy_reason", None)
            reason = ask() if ask is not None else None
        if reason:
            reasons.append(reason)
    return reasons


def _install_close_guard(window: object) -> object:
    """Put the close filter on `window`, and answer it (a test removes it again).

    Module-level so a test can drive the REAL filter with a Close event; it was a class
    inside `main()`, which only the whole app could reach. Defined with the class inside
    because this module imports PySide6 lazily: the class body names QObject, so a
    module-level definition would need Qt at import time.
    """
    from PySide6.QtCore import QEvent, QObject

    class _RefuseCloseWhileBusy(QObject):
        """Decline to close the window while something is running that cannot be stopped.

        The first such thing was the database import, which runs for 10-30 minutes.
        Closing during one used to freeze the window for `STOP_GRACE_SECONDS + 30`
        seconds -- `ControllerView.shutdown()` joins its worker, `_JobWorker.run()` calls
        its work synchronously so `thread.quit()` cannot preempt a blocking
        `subprocess.run` -- and then abort the process exactly as
        `_stop_background_threads()` describes, because the join expires while the
        thread is still running.

        Refusing is the honest answer rather than a restriction. The import cannot be
        stopped part-way without leaving the databases half-written, so the only choice
        that ever existed was between waiting and a crash; this makes that choice visible
        and takes the crash off the table (review, 2026-08-23).

        T690: a refusal is never a trap. The box offers "Quit anyway", which lets the
        close through, marks the window (`yulon_forced_quit`, the reason) and ends the
        process at once through the forced-exit path instead of joining what it cuts off.

        T93 added a support-file save on the Logs tab; `_busy_reasons()` is the list the
        guard reads. The sweep itself moved out to `close_refusal()` in T90 plan 3,
        because the self-update ends in `window.close()` and has to ask the SAME
        question this filter asks rather than a second one written to look like it.
        """

        def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
            if event.type() is not QEvent.Type.Close:
                return False
            if getattr(watched, "yulon_forced_quit", ""):
                return False  # Quit anyway was chosen: the exit is already decided
            reason = close_refusal(watched)
            if reason is None:
                return False
            logger.info(f"close refused: {reason}")
            from yulon.ui import quit_anyway

            if quit_anyway.ask(None, reason):
                logger.warning(f"quit anyway chosen over running work: {reason}")
                watched.yulon_forced_quit = reason  # type: ignore[attr-defined]
                return False
            event.ignore()
            return True

    guard = _RefuseCloseWhileBusy(window)  # type: ignore[arg-type]
    window.installEventFilter(guard)  # type: ignore[attr-defined]
    return guard


def single_removal_refusal(view: Any) -> str | None:
    """Why a single-container server may not be removed from Yu'lon right now, or None.

    `ControllerView.forget_refusal()` for a tab that has one kind of work, a press that has
    not answered; it asks `teardown_work()` like every other door and words the answer as
    `busy_reason()`.
    """
    if view.teardown_work() is None:
        return None
    reason: str | None = view.busy_reason()
    return reason


def main() -> int:
    """Start the launcher."""
    # BEFORE ANYTHING ELSE, including logging: this is how a packaged build is
    # asked what version it is without a display, a config directory or Qt
    # (T90). The release job runs it on all three runners and compares the
    # answer with the tag, because v0.8.69-fixtest shipped a bundle that was
    # stamped correctly and still reported the hand-written fallback - the
    # stamp module had not reached the bundle, and nothing could see that from
    # outside. `--provision` below is the precedent for an argument answered
    # before PySide6 is imported.
    if "--version" in sys.argv[1:]:
        from yulon import __version__

        print(__version__)
        return 0
    from yulon import engine as engine_seam

    engine_seam.apply_docker_host()
    configure(config_dir=platform.config_dir())
    _regain_docker_group()
    if "--provision" in sys.argv[1:] or os.environ.get("YULON_PROVISION"):
        return provision_headless()
    if "--server" in sys.argv[1:]:
        # A WoW server's Start, Stop or status with no window, for the Steam Deck's Gaming
        # Mode tiles (`server_cli`): after the docker group is regained, before Qt starts an
        # application or this copy claims the single instance (a Yu'lon may be open).
        import logging

        from yulon import server_cli

        # Its own lines are for the tile's window; Yu'lon's log lines stay in yulon.log.
        configure(config_dir=platform.config_dir(), stderr_level=logging.WARNING)
        use_utf8_streams()
        args = sys.argv[1:]
        return server_cli.main(args[args.index("--server") + 1 :])
    logger.info("Yu'lon launcher starting")
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("org.dadsmmolab.yulon")
        except Exception:
            pass

    from PySide6.QtWidgets import QMainWindow

    from yulon.ui.icons import get_app_icon
    from yulon.ui.single_instance import UNANSWERED_TEXT, UNANSWERED_TITLE, InstanceGuard
    from yulon.ui.theme import apply_dadcraft_theme
    from yulon.ui.tray import YulonApplication

    # T540: an application that says when it is asked to quit (the tray's close-to-tray).
    app = YulonApplication(sys.argv)
    app.setWindowIcon(get_app_icon())
    from yulon import ui_settings

    startup_theme = ui_settings.load_ui_settings().theme
    apply_dadcraft_theme(app, theme_name=startup_theme)
    # One Yu'lon per user (T152), claimed BEFORE the window: `build_window()`
    # reads state.json and starts the update check, and a second copy doing
    # either beside the first is the race this exists to stop. After the theme,
    # so the one box a second launch can show looks like the app.
    #
    # T676: NOT under the smoke run. `selfupdate.stage.smoke_test()` starts the
    # staged build while the Yu'lon doing the update is open and holds this lock,
    # with the same config dir, so the claim answered "raised" and the run left
    # before `build_window()`: the check passed a build whose window was never
    # made. The smoke run writes nothing (`in_smoke_test()`) and runs no event
    # loop, so it is not the second copy this guard exists to stop; it neither
    # takes the lock nor asks the open copy anything.
    instance = None if in_smoke_test() else InstanceGuard(platform.config_dir())
    # T540: a `--tray` (sign-in) start only asks whether Yu'lon is there.
    claim = (
        None
        if instance is None
        else instance.claim(verb="present" if "--tray" in sys.argv[1:] else "raise")
    )
    if claim == "raised":
        return 0
    # T540: the sign-in entry (`autostart`) starts Yu'lon with `--tray`: hidden
    # in the tray, and quiet, because nobody at sign-in asked for a window.
    start_in_tray = "--tray" in sys.argv[1:]
    if claim == "unanswered":
        if start_in_tray:
            logger.warning("single instance: a sign-in start found Yu'lon not answering; left")
            return 0
        from yulon.ui.message_box import show_warning

        show_warning(None, UNANSWERED_TITLE, UNANSWERED_TEXT)
        return 1
    # THIS thread runs the event loop, so it is the one thread that must never
    # hold the Windows keep-awake assertion: every install is handed to a
    # `QThread` (`ui/widgets/log_panel.py`), and `SetThreadExecutionState` is
    # scoped to the thread that set it. Declared here rather than inferred from
    # `threading.main_thread()`, because the headless harness's main thread IS
    # its install thread and that inference refused it on `yulon-win11-gate`
    # (bug-checklist §43).
    platform.declare_gui_thread()
    window = build_window()
    assert isinstance(window, QMainWindow)
    if instance is not None:
        # Looked up at each call, not bound here, so a test can wrap it.
        instance.raise_requested.connect(lambda token: _bring_to_front(window, token))
    # What `main()` returns, kept outside the `try` for the forced exit below,
    # which has to leave with the same answer the return would have given.
    code = 0
    try:
        if instance is None:
            # CI / packaging check, and the self-update's proof run (T676: with no
            # instance claim, so it gets here even while the old copy is open):
            # prove the frozen app can build its window, then leave.
            logger.info("YULON_SMOKE_TEST set: window built, exiting 0")
            return 0

        _guard = _install_close_guard(window)
        # T540: AFTER the busy guard, so its filter runs first: a close by hand
        # hides the window into the tray (a job keeps running, so nothing needs
        # refusing), and only a real quit reaches the guard. Held in this frame
        # for the life of the loop; parented to the window as well.
        from yulon.ui.tray import YulonTray

        tray = YulonTray(window, bring_forward=_bring_to_front)
        tray.install()
        if start_in_tray:
            tray.start_hidden()
        else:
            window.show()
        # After show(), so the app is visibly UP before it admits to anything:
        # the log file failing is not a reason to hold the window back.
        _warn_about_the_log_file(window)
        code = int(app.exec())
        return code
    finally:
        _leave_after_the_loop(window, instance, code)


def _leave_after_the_loop(window: object, instance: Any, code: int) -> None:
    """`main()`'s exit, once the event loop has ended: join the jobs, or leave without them.

    A function of its own so a test drives the choice below with a real window and a real
    tab. "Quit anyway" (T690) cuts the work off on the player's word and skips
    `ControllerView.shutdown()`'s wait of up to `STOP_GRACE_SECONDS + 30` seconds per tab.
    Every other exit joins, a quit over a Stop included: the window is already gone and the
    process stays for the minute or two the Stop takes, so that the Stop completes.
    """
    # The window is closed and nothing will pump the socket again; the lock
    # is kept until the jobs are joined, so a relaunch waits for them (T152).
    if instance is not None:  # the smoke run holds no single-instance guard (T676)
        instance.stop_answering()
    quick = _quick_exit_reason(window)
    stuck = _stop_without_joining(window, quick) if quick else _stop_background_threads(window)
    # Before the forced exit as well: `os._exit` would leave the file to the
    # dead-pid check, which works, but a clean release costs nothing.
    if instance is not None:
        instance.release()
    if stuck:
        # A job is still running and nothing can stop it (T113). Returning
        # from here hands its QThread to interpreter teardown, and Qt aborts
        # there: exit 134, a crash report on Windows and macOS. The window is
        # already closed and nothing is saved at close (state.json is written
        # at each action), so leaving now loses nothing a return would keep.
        failure = sys.exc_info()[1]
        if failure is not None:
            logger.error("the launcher ended on an exception", exc_info=failure)
            code = 1
        _leave_with_jobs_still_running(code, stuck)


def _quick_exit_reason(window: object) -> str:
    """Why this exit must not join the jobs, or "" for an ordinary one (T690).

    Only "Quit anyway". A Stop in flight is JOINED: it is Python-driven (wait for the world
    to load, save, `compose stop`, stop by name) and its `compose stop` writes to captured
    pipes, so leaving before it ends cuts the sequence short.
    """
    forced = str(getattr(window, "yulon_forced_quit", "") or "")
    if forced:
        return f"work Quit anyway cut off: {forced}"
    return ""


def _stop_without_joining(window: object, label: str) -> list[str]:
    """The exit that waits for nothing: stop what stops at once, and name what is left (T690).

    `_stop_background_threads()` joins each tab for up to `STOP_GRACE_SECONDS + 30` seconds
    (`ControllerView.shutdown()`). Here the launchers and panels are told to stop, the input
    sources stop, and the answer is `label`, which sends `_leave_after_the_loop()` through
    `_leave_with_jobs_still_running()` (the forced exit that skips Qt's teardown, which would
    abort on a running thread). The jobs' own children, a restore's `docker exec` or a Stop's
    `docker compose stop`, are not signalled: they carry on.
    """
    close_launchers(window)
    for panel in getattr(window, "yulon_log_panels", []):
        panel.stop()
    for name in ("yulon_gamepad", "yulon_keyboard"):
        source = getattr(window, name, None)
        if source is not None:
            source.stop()
    return [label]


def _bring_to_front(window: Any, token: str = "") -> None:
    """Answer a second launch: the window comes forward, un-minimized (T152).

    Each call is a request the desktop may refuse, and none of them failing is
    an error. Windows lets the foreground change hands only when the process
    the user started allows it, which the second launch does before asking
    (`single_instance._let_the_first_take_the_foreground`). GNOME on Wayland
    ignored `activateWindow()` without an activation token (T89's live check),
    so the token the desktop gave the SECOND launch is handed to Qt here, where
    the Wayland plugin reads it from the environment on activation and unsets
    it. `alert()` is what is left when all of that is refused: the taskbar or
    dock entry asks for attention instead of nothing happening.
    """
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QApplication

    wayland = QGuiApplication.platformName() == "wayland"
    if token and wayland:
        os.environ["XDG_ACTIVATION_TOKEN"] = token
    try:
        # Minimized off, everything else kept: a maximized window comes back maximized.
        window.setWindowState(
            (window.windowState() & ~Qt.WindowState.WindowMinimized) | Qt.WindowState.WindowActive
        )
        window.show()
        window.raise_()
        window.activateWindow()
        QApplication.alert(window)
    finally:
        # Unspent (not Wayland, or refused), it would reach every process this
        # app starts - a game client included - as if it were theirs.
        os.environ.pop("XDG_ACTIVATION_TOKEN", None)


def _stop_background_threads(window: object) -> list[str]:
    """Stop every live worker before the interpreter tears Qt down; name any still running.

    A `QThread` destroyed while running does not warn — it ABORTS the process
    (0xC0000409, verified): closing the window mid-install or while following
    a log must first stop and join those panels (review finding, 2026-08-21).

    This runs from `main()`'s `finally`, AFTER `app.exec()` has returned, so
    nothing is pumping the main thread's event queue while `panel.wait()`
    blocks in it. That is not incidental — it is why the join has to be able to
    complete without one, and for a while it could not: a panel's worker
    reached its thread only through `worker.finished -> thread.quit`, a queued
    connection into this very thread. Measured: `wait(3000)` returned False
    with the worker long finished, and Qt was then torn down with the QThread
    still running — the abort above, arriving through the function meant to
    prevent it. `LogPanel`'s worker now ends its own thread's loop directly
    (see `_StreamWorker.run()`), and `ThreadedJobRunner.wait()` quits each
    thread before waiting on it. Nothing here may go back to relying on a
    queued quit (review, 2026-08-23).

    What a close mid-install does NOT do, and never did, is register the
    install: `_on_finished` is queued into this same blocked thread, so
    `run_finished` never fires, `CatalogView._on_run_finished()` never runs and
    nothing is written to `state.json` on this path.

    The answer is every thread still running after its join, named; empty
    when everything finished. A non-empty answer means a job's work is blocked
    where `quit()` cannot reach it, and `main()` must not return into a
    teardown with it still running (T113). EVERY join's result counts, not only
    `wait_all`'s: today each panel's and the update check's thread is also held
    by `in_flight()`, so its survivor would be named there too, but a thread
    this function joins and nobody else holds must not be able to slip through
    on that coincidence. A survivor both lists name is named once, by the
    label its owner gave it (`LogPanel.job_label`, `UPDATE_CHECK_LABEL`).

    The controllers' `shutdown()` joins are not collected here: their jobs run
    in `ThreadedJobRunner`, whose every pair `in_flight()` holds, and their
    panels are in `yulon_log_panels`. The gamepad's thread is not held by
    `in_flight()` on this branch (T111 moves it there).
    """
    from PySide6.QtCore import QThread

    prop = getattr(window, "property", lambda _name: None)
    # Read off the window as attributes: `build_window()`'s `_Window` records
    # why - a list put through `setProperty()` comes back as a copy frozen at
    # that call, and the tabs that matter here are the ones opened after it.
    unjoined: list[str] = []
    # T187: a launcher window drives a view; it goes before the views shut down.
    close_launchers(window)
    for view in (
        *getattr(window, "yulon_controllers", []),
        *getattr(window, "yulon_single_views", []),
    ):
        view.shutdown()
    settings_panel = getattr(window, "yulon_settings_view", None)
    if settings_panel is not None and hasattr(settings_panel, "shutdown"):
        settings_panel.shutdown()
    for panel in getattr(window, "yulon_log_panels", []):
        panel.stop()
        if not panel.wait(PANEL_JOIN_MS):
            unjoined.append(panel.job_label)
    thread = prop("update_thread")
    if isinstance(thread, QThread) and thread.isRunning():
        thread.quit()
        if not thread.wait(UPDATE_JOIN_MS):
            unjoined.append(UPDATE_CHECK_LABEL)
    # The gamepad poller and keyboard filter. The gamepad's 120 Hz QThread must
    # be stopped and joined BEFORE the window is torn down — a QThread destroyed
    # while running aborts the process, exactly like every other worker here.
    # `stop()` only tells it to; the join is `wait_all()` below, which holds the
    # pair since T111 (its own 500 ms wait lost to a slow SDL release).
    # Read as attributes (not `setProperty`) for the reason `_Window` documents.
    gamepad = getattr(window, "yulon_gamepad", None)
    if gamepad is not None:
        gamepad.stop()
    keyboard = getattr(window, "yulon_keyboard", None)
    if keyboard is not None:
        keyboard.stop()
    # Whatever the panels and runners above did not own any more: `job.InFlight`
    # keeps every started pair alive until its thread has finished, so this is
    # the join for a worker whose panel is already gone.
    from yulon.ui.widgets.job import in_flight

    in_flight().wait_all(EXIT_JOIN_MS)
    # Read AFTER the join rather than from its answer: a panel that missed its
    # own join may have finished during `wait_all`'s, and is not stuck now.
    held = in_flight().still_running()
    return held + [name for name in unjoined if name not in held and _still_joined(window, name)]


def close_launchers(window: object) -> None:
    """Close and let go of every client launcher window the main window opened (T187).

    Each closes the way a person closes it, so where it was is remembered.
    Deleted later rather than now: this runs inside the main window's close.
    """
    import shiboken6

    launchers = getattr(window, "yulon_launchers", None)
    if not isinstance(launchers, dict):
        return
    for launcher in list(launchers.values()):
        if shiboken6.isValid(launcher):
            launcher.close()
            launcher.deleteLater()
    launchers.clear()


def _still_joined(window: object, name: str) -> bool:
    """Whether the thread `_stop_background_threads()` named `name` is running now."""
    from PySide6.QtCore import QThread

    if name == UPDATE_CHECK_LABEL:
        thread = getattr(window, "property", lambda _name: None)("update_thread")
        return isinstance(thread, QThread) and thread.isRunning()
    return any(
        panel.running and panel.job_label == name
        for panel in getattr(window, "yulon_log_panels", [])
    )


def _leave_with_jobs_still_running(code: int, stuck: list[str]) -> NoReturn:
    """Name what is stuck, do what the skipped atexit hooks would have done, and leave (T113).

    `os._exit` rather than a return, because a return reaches interpreter
    teardown, which destroys the still-running QThread `job.InFlight` holds,
    and Qt aborts on that ("QThread: Destroyed while thread is still running",
    exit 134, measured 2026-09-25).

    `os._exit` skips every atexit hook. Listed in the real app on 2026-09-25
    by recording `atexit.register` before any import, there are four:

    - `yulon.runner._close_abandoned_streams` - RUN here: it ends a `stream()`
      child nobody closed, which would otherwise outlive the app with PPID 1.
      It may also be what unblocks the stuck job, if that job was reading one.
    - `logging.shutdown` - RUN here, after the above so its lines land: the
      file handler's buffer is support's only record of this exit.
    - `PySide6.QtCore.__moduleShutdown` - NOT run: it is the Qt teardown this
      function exists to avoid.
    - `pygame.base.quit` - NOT run: `SDL_Quit` from this thread while the
      stuck thread may be inside an SDL poll is a second way to hang or crash,
      and the OS releases the joystick handles when the process ends.

    Nothing is connected to `aboutToQuit`, and it has fired inside `app.exec()`
    before this runs anyway. Nothing is written at close: `state.json` is saved
    at each action, and there is no settings or geometry save.
    """
    import logging

    from yulon import runner

    logger.error(
        f"closing with {len(stuck)} background job(s) still running: "
        f"{', '.join(stuck) or 'none named'}; leaving without Qt's teardown, "
        "which would abort on them"
    )
    runner._close_abandoned_streams()
    logging.shutdown()
    for stream in (sys.stdout, sys.stderr):
        # `None` in the windowed build (`console=False`), where there is nothing to flush.
        if stream is not None:
            try:
                stream.flush()
            except (OSError, ValueError):
                pass
    _hard_exit(code)


if __name__ == "__main__":
    raise SystemExit(main())
