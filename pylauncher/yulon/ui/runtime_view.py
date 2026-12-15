"""Container runtime selector, engine lifecycle controls, and instance inventory view.

Embedded in `SettingsView` (`ui/tray_settings.py`) and follows style-guide §3
and §5 strictly:

* Zero subprocess calls or `docker` argv construction in UI code; all reads and
  mutations delegate to `docker_instances` and `docker_space` on a worker thread
  via `JobRunner`.
* Call Down / Signal Up: parents call `refresh()`, `set_auto_refresh()`, and
  `shutdown()`; this view emits `runtime_switched(str)` upward without holding
  any parent window reference.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import shiboken6
from PySide6.QtCore import Qt, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QShowEvent
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from yulon import docker_instances, docker_space, engine, platform, ui_settings
from yulon.engine import RuntimePreference
from yulon.log import get_logger
from yulon.said import with_details
from yulon.server_build_presses import FREE_DOCKER_SPACE, MAINTENANCE_TAB
from yulon.ui.icons import dadcraft_icon
from yulon.ui.message_box import FittedMessageBox, show_warning
from yulon.ui.theme import get_theme, normalize_theme_name, resolve_widget_theme
from yulon.ui.widgets.flow_layout import flow_bar
from yulon.ui.widgets.free_docker_space_dialog import FreeDockerSpaceDialog
from yulon.ui.widgets.job import JobRunner, ThreadedJobRunner

logger = get_logger(__name__)

SECTION_HEADING = "Container runtime and instances"
RUNTIME_LABEL = "Preferred runtime:"
REFRESH_LABEL = "Refresh"
START_RUNTIME_LABEL = "Start runtime"
STOP_RUNTIME_LABEL = "Stop runtime"
RESTART_RUNTIME_LABEL = "Restart runtime"
FREE_SPACE_LABEL = FREE_DOCKER_SPACE
CLEAN_ORPHANS_LABEL = "Remove leftover stopped containers"
OPEN_FOLDER_LABEL = "Open selected folder"
LOADING_STATUS = "Checking container runtimes…"
SWITCH_REFUSED_TITLE = "Cannot switch container runtime right now"
STOP_CONFIRM_TITLE = "Stop the container runtime?"
STOP_CONFIRM_TEXT = (
    "Stopping the container runtime stops any running Yu'lon servers on this computer "
    "(saving characters first). Continue?"
)
RESTART_CONFIRM_TITLE = "Restart the container runtime?"
RESTART_CONFIRM_TEXT = (
    "Restarting the container runtime stops any running Yu'lon servers on this computer "
    "(saving characters first), then restarts the engine. Continue?"
)
CATEGORY_WORDS: dict[str, str] = {
    "managed": "Managed in Yu'lon",
    "unregistered": "On disk (not in Yu'lon)",
    "orphaned": "Leftover stopped",
    "foreign": "Other container",
}
BACKUPS_IN_SERVER_TAB = (
    "Old database backups belong to each server and can be removed from that server's "
    f"{MAINTENANCE_TAB} tab."
)
RUNTIME_BUSY_REASON = "A container runtime action is running in Settings. Wait for it to finish."

PrepareStop = Callable[[], Callable[[], str | None] | None]


class RuntimeManagementPanel(QFrame):
    """Settings card for choosing runtimes, controlling engine state, and inspecting containers."""

    runtime_switched = Signal(str)

    def __init__(
        self,
        *,
        run_job: JobRunner | None = None,
        busy_reason: Callable[[], str | None] | None = None,
        prepare_engine_stop: PrepareStop | None = None,
        auto_refresh: bool = False,
        here: Callable[[], platform.PlatformId] = platform.detect,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("panel")
        self.setMaximumWidth(960)
        self._own_runner: ThreadedJobRunner | None = None
        if run_job is not None:
            self._run_job: JobRunner = run_job
            self._auto_refresh = True
        else:
            self._own_runner = ThreadedJobRunner(self)
            self._run_job = self._own_runner
            self._auto_refresh = auto_refresh
        self._busy_reason = busy_reason
        self._prepare_engine_stop = prepare_engine_stop
        self._here = here
        self._snapshot: docker_instances.InstanceSnapshot | None = None
        self._working = False
        self._mutating = False
        self._shutting_down = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        title = QLabel(SECTION_HEADING, self)
        title.setObjectName("subsection-title")
        layout.addWidget(title)

        selector_row = QHBoxLayout()
        self.runtime_label = QLabel(RUNTIME_LABEL, self)
        self.runtime_combo = QComboBox(self)
        self.runtime_combo.setObjectName("settings-runtime-combo")
        self.refresh_button = QPushButton(REFRESH_LABEL, self)
        self.refresh_button.setObjectName("settings-runtime-refresh")
        selector_row.addWidget(self.runtime_label, 0)
        selector_row.addWidget(self.runtime_combo, 1)
        selector_row.addWidget(self.refresh_button, 0)
        layout.addLayout(selector_row)

        self.runtimes_summary = QLabel("", self)
        self.runtimes_summary.setObjectName("settings-runtime-summary")
        self.runtimes_summary.setWordWrap(True)
        self.runtimes_summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.runtimes_summary)

        self.actions_bar = flow_bar(self)
        self.start_button = QPushButton(START_RUNTIME_LABEL, self.actions_bar)
        self.stop_button = QPushButton(STOP_RUNTIME_LABEL, self.actions_bar)
        self.restart_button = QPushButton(RESTART_RUNTIME_LABEL, self.actions_bar)
        self.free_space_button = QPushButton(FREE_SPACE_LABEL, self.actions_bar)
        self.clean_orphans_button = QPushButton(CLEAN_ORPHANS_LABEL, self.actions_bar)
        self.open_folder_button = QPushButton(OPEN_FOLDER_LABEL, self.actions_bar)
        for btn in (
            self.start_button,
            self.stop_button,
            self.restart_button,
            self.free_space_button,
            self.clean_orphans_button,
            self.open_folder_button,
        ):
            self.actions_bar.flow().addWidget(btn)
        layout.addWidget(self.actions_bar)

        self.space_summary = QLabel("", self)
        self.space_summary.setObjectName("settings-space-summary")
        self.space_summary.setWordWrap(True)
        self.space_summary.setVisible(False)
        layout.addWidget(self.space_summary)

        self.containers_tree = QTreeWidget(self)
        self.containers_tree.setObjectName("settings-containers-tree")
        self.containers_tree.setColumnCount(4)
        self.containers_tree.setHeaderLabels(["Container", "Status", "Kind", "Folder / Ports"])
        self.containers_tree.setRootIsDecorated(False)
        self.containers_tree.setAlternatingRowColors(True)
        self.containers_tree.setMinimumHeight(110)
        self.containers_tree.setMaximumHeight(190)
        header = self.containers_tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.containers_tree.setVisible(False)
        layout.addWidget(self.containers_tree)

        self.status_note = QLabel("", self)
        self.status_note.setObjectName("settings-runtime-note")
        self.status_note.setWordWrap(True)
        self.status_note.setVisible(False)
        layout.addWidget(self.status_note)

        self._populate_choices()
        self.runtimes_summary.setText(
            "\n".join(docker_instances.passive_summary_lines(self._here()))
        )
        self.runtime_combo.currentIndexChanged.connect(self._on_runtime_picked)
        self.refresh_button.clicked.connect(self.refresh)
        self.start_button.clicked.connect(self._start_clicked)
        self.stop_button.clicked.connect(self._stop_clicked)
        self.restart_button.clicked.connect(self._restart_clicked)
        self.free_space_button.clicked.connect(self._free_space_clicked)
        self.clean_orphans_button.clicked.connect(self._clean_orphans_clicked)
        self.open_folder_button.clicked.connect(self._open_selected_folder)
        self.containers_tree.itemSelectionChanged.connect(self._sync_buttons)
        self._sync_buttons()
        self.apply_theme(resolve_widget_theme(self))

    def bind_coordinators(
        self,
        *,
        busy_reason: Callable[[], str | None] | None = None,
        prepare_engine_stop: PrepareStop | None = None,
        auto_refresh: bool | None = None,
    ) -> None:
        """Connect GUI-thread busy checks and staged server-stop preparation callbacks."""
        self._busy_reason = busy_reason
        self._prepare_engine_stop = prepare_engine_stop
        if auto_refresh is not None:
            self._auto_refresh = auto_refresh

    def busy_reason(self) -> str | None:
        """Non-None while an engine lifecycle or cleanup action is running."""
        return RUNTIME_BUSY_REASON if self._mutating else None

    def apply_theme(self, theme_name: str | None = None) -> None:
        """Tint icons on the runtime management buttons for `theme_name`."""
        resolved = normalize_theme_name(theme_name or resolve_widget_theme(self))
        spec = get_theme(resolved)
        icon_color = spec.text_primary if spec.is_light else spec.text_gold
        self.refresh_button.setIcon(dadcraft_icon("refresh", icon_color, 14))
        self.open_folder_button.setIcon(dadcraft_icon("folder", icon_color, 14))

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt's own name
        """Sync saved preference and trigger initial worker refresh when enabled."""
        super().showEvent(event)
        self._sync_combo_to_saved()
        if self._snapshot is None and not self._working and not self._shutting_down:
            if self._auto_refresh:
                self.refresh()
            else:
                self.runtimes_summary.setText(
                    "\n".join(docker_instances.passive_summary_lines(self._here()))
                )

    def shutdown(self, timeout_ms: int = 5000) -> None:
        """Wait for any in-flight worker job before Qt destroys this widget."""
        self._shutting_down = True
        if self._own_runner is not None:
            self._own_runner.wait(timeout_ms)

    def _populate_choices(self) -> None:
        choices = docker_instances.choices_for_platform(self._here())
        saved = engine.configured_preference()
        self.runtime_combo.blockSignals(True)
        self.runtime_combo.clear()
        for pref_id, label in choices:
            self.runtime_combo.addItem(label, pref_id)
        idx = self.runtime_combo.findData(saved)
        if idx >= 0:
            self.runtime_combo.setCurrentIndex(idx)
        self.runtime_combo.blockSignals(False)

    def _sync_combo_to_saved(self) -> None:
        saved = engine.configured_preference()
        idx = self.runtime_combo.findData(saved)
        if idx >= 0 and idx != self.runtime_combo.currentIndex():
            self.runtime_combo.blockSignals(True)
            self.runtime_combo.setCurrentIndex(idx)
            self.runtime_combo.blockSignals(False)

    def _active_instance(self) -> docker_instances.RuntimeInstance | None:
        if self._snapshot is None:
            return None
        return next((item for item in self._snapshot.runtimes if item.active), None)

    def _selected_folder(self) -> Path | None:
        items = self.containers_tree.selectedItems()
        if not items:
            return None
        raw = items[0].data(0, Qt.ItemDataRole.UserRole)
        return Path(raw) if isinstance(raw, str) and raw else None

    def _sync_buttons(self) -> None:
        busy = self._working
        self.runtime_combo.setEnabled(not busy)
        self.refresh_button.setEnabled(not busy)
        inst = self._active_instance()
        self.start_button.setVisible(inst is not None and inst.can_start)
        self.start_button.setEnabled(not busy and inst is not None and inst.can_start)
        self.stop_button.setVisible(inst is not None and inst.can_stop)
        self.stop_button.setEnabled(not busy and inst is not None and inst.can_stop)
        self.restart_button.setVisible(inst is not None and inst.can_restart)
        self.restart_button.setEnabled(not busy and inst is not None and inst.can_restart)
        running = inst is not None and inst.status == "running"
        self.free_space_button.setVisible(running)
        self.free_space_button.setEnabled(not busy and running)
        has_orphans = self._snapshot is not None and any(
            c.category == "orphaned" for c in self._snapshot.containers
        )
        self.clean_orphans_button.setVisible(has_orphans)
        self.clean_orphans_button.setEnabled(not busy and has_orphans)
        folder = self._selected_folder()
        self.open_folder_button.setVisible(folder is not None)
        self.open_folder_button.setEnabled(not busy and folder is not None)

    def _say(self, text: str) -> None:
        self.status_note.setText(text)
        self.status_note.setVisible(bool(text))

    def _check_not_busy(self) -> str | None:
        """GUI-thread check for any active build or server/window operation."""
        refused = docker_space.build_press_refusal()
        if refused is not None:
            return refused
        if self._busy_reason is not None:
            return self._busy_reason()
        return None

    @Slot(int)
    def _on_runtime_picked(self, _index: int) -> None:
        raw = self.runtime_combo.currentData()
        chosen: RuntimePreference = ui_settings.clean_container_runtime(raw)
        if chosen == engine.configured_preference():
            return
        reason = self._check_not_busy()
        if reason is not None:
            self._sync_combo_to_saved()
            show_warning(self, SWITCH_REFUSED_TITLE, reason)
            return
        saved = engine.set_runtime_preference(chosen, persist=True)
        resolved_name = engine.display_name(engine.resolve())
        note = f"Active container runtime set to {resolved_name}."
        if not saved:
            note += " This setting could not be saved to disk, so it lasts until Yu'lon closes."
        self._say(note)
        self.runtime_switched.emit(chosen)
        self.refresh()

    @Slot()
    def refresh(self) -> None:
        """Read runtimes and containers on a worker thread."""
        if self._working or self._shutting_down:
            return
        self._working = True
        self._sync_buttons()
        if self._snapshot is None:
            self.runtimes_summary.setText(LOADING_STATUS)
        here = self._here()
        self._run_job(
            lambda: docker_instances.inspect_snapshot(here=here),
            self._on_snapshot_ready,
            self._on_job_failed,
        )

    @Slot(object)
    def _on_snapshot_ready(self, result: object) -> None:
        self._working = False
        if self._shutting_down or not shiboken6.isValid(self):
            return
        if not isinstance(result, docker_instances.InstanceSnapshot):
            self._sync_buttons()
            return
        if result.generation != engine.generation():
            self._sync_buttons()
            self.refresh()
            return
        self._snapshot = result
        self._render_snapshot(result)
        self._sync_buttons()

    def _render_snapshot(self, snap: docker_instances.InstanceSnapshot) -> None:
        lines: list[str] = []
        for item in snap.runtimes:
            prefix = "● " if item.active else "○ "
            active_tag = " (active)" if item.active else ""
            lines.append(f"{prefix}{item.label}{active_tag}: {item.summary_line()}")
        for distro in snap.wsl_distros:
            if not distro.running:
                lines.append(f"○ WSL distro {distro.distro}: stopped (left asleep)")
            elif distro.docker_ready:
                lines.append(f"● WSL distro {distro.distro}: running, Docker ready")
            else:
                lines.append(f"○ WSL distro {distro.distro}: running, no answering Docker")
        self.runtimes_summary.setText("\n".join(lines))

        space_parts: list[str] = []
        if snap.cache_bytes is not None and snap.cache_bytes > 0:
            space_parts.append(f"Build cache: {docker_space.gb_text(snap.cache_bytes)}")
        if snap.old_build_count > 0:
            noun = "image" if snap.old_build_count == 1 else "images"
            space_parts.append(
                f"Old untagged Yu'lon builds: {snap.old_build_count} {noun} "
                f"(up to {docker_space.gb_text(snap.old_build_bytes)})"
            )
        self.space_summary.setText(" · ".join(space_parts))
        self.space_summary.setVisible(bool(space_parts))

        self.containers_tree.clear()
        for entry in snap.containers:
            where = str(entry.working_dir) if entry.working_dir is not None else entry.ports
            if entry.working_dir is not None and entry.ports:
                where = f"{entry.working_dir} ({entry.ports})"
            row = QTreeWidgetItem(
                [
                    entry.name,
                    entry.status_text or entry.state,
                    CATEGORY_WORDS.get(entry.category, entry.category),
                    where,
                ]
            )
            if entry.folder_exists and entry.working_dir is not None:
                row.setData(0, Qt.ItemDataRole.UserRole, str(entry.working_dir))
            self.containers_tree.addTopLevelItem(row)
        self.containers_tree.setVisible(bool(snap.containers))

    @Slot(object)
    def _on_job_failed(self, exc: object) -> None:
        self._working = False
        self._mutating = False
        if self._shutting_down or not shiboken6.isValid(self):
            return
        self._sync_buttons()
        detail = getattr(exc, "detail", "") if isinstance(exc, BaseException) else ""
        if isinstance(detail, str) and detail:
            logger.warning(f"runtime action detail: {detail}")
        shown = with_details(exc) if isinstance(exc, BaseException) else str(exc)
        show_warning(self, "Container runtime", shown)

    def _run_action(self, work: Callable[[], str]) -> None:
        if self._working or self._shutting_down:
            return
        self._working = True
        self._mutating = True
        self._sync_buttons()
        self._run_job(work, self._on_action_done, self._on_job_failed)

    @Slot(object)
    def _on_action_done(self, result: object) -> None:
        self._working = False
        self._mutating = False
        if self._shutting_down or not shiboken6.isValid(self):
            return
        if isinstance(result, str) and result:
            self._say(result)
        self._sync_buttons()
        self.refresh()

    @Slot()
    def _start_clicked(self) -> None:
        inst = self._active_instance()
        if inst is None:
            return
        target_id = inst.id
        self._say(f"Starting {inst.label}…")
        self._run_action(lambda: docker_instances.start_runtime(target_id))

    def _confirm(self, title: str, body: str) -> bool:
        box = FittedMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(title)
        box.setText(body)
        yes_btn = box.addButton(QMessageBox.StandardButton.Yes)
        no_btn = box.addButton(QMessageBox.StandardButton.No)
        box.setDefaultButton(no_btn)
        box.exec()
        return box.clickedButton() is yes_btn

    def _prepare_stop_stopper(self, action_title: str) -> Callable[[], str | None] | None:
        """Validate busy state & T711 restore guards on the GUI thread after confirmation."""
        reason = self._check_not_busy()
        if reason is not None:
            show_warning(self, action_title, reason)
            return None
        if self._prepare_engine_stop is None:
            return lambda: None
        return self._prepare_engine_stop()

    @Slot()
    def _stop_clicked(self) -> None:
        inst = self._active_instance()
        if inst is None:
            return
        reason = self._check_not_busy()
        if reason is not None:
            show_warning(self, "Cannot stop runtime right now", reason)
            return
        if not self._confirm(STOP_CONFIRM_TITLE, STOP_CONFIRM_TEXT):
            return
        stopper = self._prepare_stop_stopper("Cannot stop runtime right now")
        if stopper is None:
            return
        target_id = inst.id
        self._say(f"Stopping {inst.label} safely…")
        self._run_action(
            lambda: docker_instances.stop_runtime(target_id, stop_managed_servers=stopper)
        )

    @Slot()
    def _restart_clicked(self) -> None:
        inst = self._active_instance()
        if inst is None:
            return
        reason = self._check_not_busy()
        if reason is not None:
            show_warning(self, "Cannot restart runtime right now", reason)
            return
        if not self._confirm(RESTART_CONFIRM_TITLE, RESTART_CONFIRM_TEXT):
            return
        stopper = self._prepare_stop_stopper("Cannot restart runtime right now")
        if stopper is None:
            return
        target_id = inst.id
        self._say(f"Restarting {inst.label} safely…")
        self._run_action(
            lambda: docker_instances.restart_runtime(target_id, stop_managed_servers=stopper)
        )

    @Slot()
    def _clean_orphans_clicked(self) -> None:
        self._say("Removing leftover stopped containers…")
        self._run_action(lambda: docker_instances.remove_orphaned_containers())

    @Slot()
    def _open_selected_folder(self) -> None:
        folder = self._selected_folder()
        if folder is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    @Slot()
    def _free_space_clicked(self) -> None:
        if self._working or self._shutting_down:
            return
        reason = self._check_not_busy()
        if reason is not None:
            show_warning(self, "Docker's disk space", reason)
            return
        self._working = True
        self._sync_buttons()
        self._run_job(
            lambda: docker_space.read_space(kept_build=None, wsl_distro=None),
            self._on_space_read,
            self._on_job_failed,
        )

    @Slot(object)
    def _on_space_read(self, result: object) -> None:
        self._working = False
        if self._shutting_down or not shiboken6.isValid(self):
            return
        self._sync_buttons()
        if not isinstance(result, docker_space.Space):
            return
        dialog = FreeDockerSpaceDialog(
            result,
            backups_pointer=BACKUPS_IN_SERVER_TAB,
            windows=self._here() == "windows",
            parent=self,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        reason = self._check_not_busy()
        if reason is not None:
            show_warning(self, "Docker's disk space", reason)
            return
        picked = dialog.choice()
        self._say("Freeing Docker space…")
        self._run_action(
            lambda: "\n".join(docker_space.carry_out_global(picked).lines)
            or "Nothing needed removing."
        )
