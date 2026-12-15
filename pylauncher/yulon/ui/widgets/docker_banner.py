"""The Server tab's one Docker banner: what Yu'lon could not ask, and what to do (T194).

Shown while the tab's status poll cannot reach Docker, hidden by the first
poll that can. The words come from `docker_advice`; this only draws them.
Open Docker Desktop and Try again are its own; a press that lives elsewhere
in the tab (the SteamOS reinstall) is added with `add_press()` and keeps its
own visibility rules.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFrame, QLabel, QPushButton, QVBoxLayout, QWidget

from yulon.docker_advice import Advice
from yulon.ui.theme import COLOR_BG_PARCHMENT, COLOR_TEXT_WARNING, get_theme, normalize_theme_name
from yulon.ui.widgets.flow_layout import flow_bar

BANNER_NAME = "docker-banner"
OPEN_DOCKER_DESKTOP = "Open Docker Desktop"
OPEN_ORBSTACK = "Open OrbStack"
START_DOCKER_ROOTLESS = "Start Docker Rootless"
MANAGE_RUNTIMES = "Runtime settings…"
TRY_AGAIN = "Try again"

_ACTION_LABELS: dict[str, str] = {
    "open-desktop": OPEN_DOCKER_DESKTOP,
    "open-orbstack": OPEN_ORBSTACK,
    "start-rootless": START_DOCKER_ROOTLESS,
}


class DockerBanner(QFrame):
    """An amber-bordered box: a title, the advice, a press row, and a line for a press's answer."""

    settings_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName(BANNER_NAME)
        # By ID, so nothing inside the box is restyled (T188 C1).
        self.setStyleSheet(
            f"QFrame#{BANNER_NAME} {{ background-color: {COLOR_BG_PARCHMENT}; "
            f"border: 1px solid {COLOR_TEXT_WARNING}; }}"
        )
        box = QVBoxLayout(self)
        box.setContentsMargins(8, 6, 8, 6)
        self.title_label = QLabel("", self)
        self.title_label.setWordWrap(True)
        self.title_label.setStyleSheet(f"color: {COLOR_TEXT_WARNING}; font-weight: bold;")
        self.body_label = QLabel("", self)
        self.body_label.setWordWrap(True)
        self.body_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse  # so a command can be copied
        )
        self.open_button = QPushButton(OPEN_DOCKER_DESKTOP, self)
        self.open_button.setProperty("primary", True)
        self.settings_button = QPushButton(MANAGE_RUNTIMES, self)
        self.settings_button.setVisible(False)
        self.settings_button.clicked.connect(self.settings_requested.emit)
        self.retry_button = QPushButton(TRY_AGAIN, self)
        self.presses = flow_bar(self)
        self.presses.flow().addWidget(self.open_button)
        self.presses.flow().addWidget(self.settings_button)
        self.presses.flow().addWidget(self.retry_button)
        # What the last Open Docker Desktop press came back with; hidden while empty.
        self.note_label = QLabel("", self)
        self.note_label.setWordWrap(True)
        self.note_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.note_label.setVisible(False)
        box.addWidget(self.title_label)
        box.addWidget(self.body_label)
        box.addWidget(self.presses)
        box.addWidget(self.note_label)
        self.setVisible(False)

    def apply_theme(self, theme_name: str | None = None) -> None:
        """Restyle the Docker banner for `theme_name`."""
        spec = get_theme(normalize_theme_name(theme_name))
        self.setStyleSheet(
            f"QFrame#{BANNER_NAME} {{ background-color: {spec.bg_container}; "
            f"border: 1px solid {spec.text_warning}; }}"
        )
        self.title_label.setStyleSheet(f"color: {spec.text_warning}; font-weight: bold;")

    def add_press(self, button: QPushButton) -> None:
        """Put `button` in the press row, before Try again; its visibility stays its owner's."""
        flow = self.presses.flow()
        flow.removeWidget(self.retry_button)
        button.setParent(self.presses)
        flow.addWidget(button)
        flow.addWidget(self.retry_button)

    def set_runtime_settings_enabled(self, enabled: bool) -> None:
        """Show the quick jump to Runtime Settings once a host connects `settings_requested`."""
        self._has_settings_jump = enabled

    def show_advice(self, advice: Advice) -> None:
        """Say `advice`, showing the runtime start/open action where applicable.

        A press's answer is about the advice it was pressed under: it stays
        while the polls repeat the same failure and goes when the failure changes.
        """
        if advice.body != self.body_label.text():
            self.say("")
        self.title_label.setText(advice.title)
        self.body_label.setText(advice.body)
        label = _ACTION_LABELS.get(advice.action or "")
        if label is not None:
            self.open_button.setText(label)
        self.open_button.setVisible(label is not None)
        self.settings_button.setVisible(bool(getattr(self, "_has_settings_jump", False)))
        self.setVisible(True)

    def say(self, text: str) -> None:
        """The answer to a press, under the presses; "" hides the line."""
        self.note_label.setText(text)
        self.note_label.setVisible(bool(text))

    def withdraw(self) -> None:
        """Docker answered: the box goes, and a press's old answer with it."""
        self.say("")
        self.setVisible(False)
