"""The window: the battery level, one switch, two lines of status and a charge limit."""

from __future__ import annotations

import shutil
import sys
import time
from collections.abc import Callable
from importlib import resources

from PySide6.QtCore import QProcess, QRectF, QSettings, QSize, Qt, QTimer
from PySide6.QtGui import QCloseEvent, QColor, QFont, QIcon, QPainter, QPalette
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QMessageBox,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from charge_toggle import control
from charge_toggle.status import DEFAULT_LIMIT, LIMITS, Status, describe, reached, shortfall
from charge_toggle.sysfs import AUTO, PAUSE, PowerState, read_power_state

REFRESH_MS = 2000
NOTIFY_EVERY_S = 600
AMBER = "#d97706"


def notify(summary: str, body: str) -> None:
    if shutil.which("notify-send"):
        QProcess.startDetached("notify-send", ["--app-name=Charge Toggle", summary, body])


class Switch(QAbstractButton):
    """An on/off switch in the palette's colours."""

    def __init__(self) -> None:
        super().__init__()
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def sizeHint(self) -> QSize:
        return QSize(44, 24)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        if not self.isEnabled():
            painter.setOpacity(0.4)
        track = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        role = QPalette.ColorRole.Highlight if self.isChecked() else QPalette.ColorRole.Mid
        painter.setBrush(self.palette().color(role))
        painter.drawRoundedRect(track, track.height() / 2, track.height() / 2)
        size = track.height() - 6
        x = track.right() - 3 - size if self.isChecked() else track.left() + 3
        painter.setBrush(QColor("white"))
        painter.drawEllipse(QRectF(x, track.top() + 3, size, size))


class Window(QWidget):
    def __init__(
        self,
        read: Callable[[], PowerState] = read_power_state,
        send: Callable[[str, str], None] = notify,
        settings: QSettings | None = None,
    ) -> None:
        super().__init__()
        self.read, self.send = read, send
        self.settings = (
            settings if settings is not None else QSettings("charge-toggle", "charge-toggle")
        )
        self.state = PowerState()
        self.helping_since: float | None = None  # when the battery began helping the charger
        self.notified: float | None = None
        self.process: QProcess | None = None
        # While the limit is on, tee stays running as root, so that pausing needs no password.
        self.writer: QProcess | None = None
        self.armed = False  # the writer runs: the password was accepted
        self.stopping = False  # the limit was reached and the pause is on its way
        self.announced = False  # the alert for the current pause was shown

        self.setWindowTitle("Charge Toggle")
        self.level = QLabel()
        font = self.level.font()
        font.setPointSizeF(font.pointSizeF() * 2.6)
        font.setWeight(QFont.Weight.Light)
        self.level.setFont(font)
        self.switch = Switch()
        self.switch.clicked.connect(self.toggle)
        self.battery = QLabel()
        self.battery.setMinimumWidth(300)
        self.charger = QLabel()
        self.note = QLabel()
        for label in (self.charger, self.note):
            label.setForegroundRole(QPalette.ColorRole.PlaceholderText)

        top = QHBoxLayout()
        top.addWidget(self.level)
        top.addStretch(1)
        top.addWidget(QLabel("Charging"))
        top.addSpacing(10)
        top.addWidget(self.switch)
        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)
        layout.setContentsMargins(24, 18, 24, 22)
        layout.setSpacing(4)
        layout.addLayout(top)
        layout.addSpacing(4)
        for label in (self.battery, self.charger, self.note):
            layout.addWidget(label)

        self.limit = QSpinBox()
        self.limit.setRange(LIMITS.start, LIMITS.stop - 1)
        self.limit.setSuffix("%")
        self.limit.setValue(self.saved_limit())
        self.limit.valueChanged.connect(self.save_limit)
        self.limit_switch = Switch()
        self.limit_switch.setToolTip("Pauses charging at this level while Charge Toggle is open")
        self.limit_switch.clicked.connect(self.toggle_limit)
        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFrameShadow(QFrame.Shadow.Sunken)
        row = QHBoxLayout()
        row.addWidget(QLabel("Stop charging at"))
        row.addWidget(self.limit)
        row.addStretch(1)
        row.addWidget(self.limit_switch)
        self.limit_box = QWidget()  # hidden on laptops that can't pause
        box = QVBoxLayout(self.limit_box)
        box.setContentsMargins(0, 10, 0, 0)
        box.setSpacing(10)
        box.addWidget(line)
        box.addLayout(row)
        layout.addWidget(self.limit_box)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(REFRESH_MS)
        self.refresh()

    def refresh(self) -> None:
        self.state = self.read()
        s = Status.of(self.state)
        now = time.monotonic()
        if not shortfall(s):
            self.helping_since = None
        elif self.helping_since is None:
            self.helping_since = now
        view = describe(s, now - (self.helping_since or now))

        self.level.setText(view.level)
        self.battery.setText(view.battery)
        self.charger.setText(view.charger)
        self.charger.setStyleSheet(f"color: {AMBER}" if view.weak else "")
        self.note.setText(view.note or "")
        self.note.setVisible(bool(view.note))

        if view.weak and (self.notified is None or now - self.notified >= NOTIFY_EVERY_S):
            self.notified = now
            self.send(
                "Charger too weak",
                f"The battery is supplying {view.shortfall:.0f} W while plugged in.",
            )

        if self.armed:
            self.enforce(s, view.level)

        authorizing = self.writer is not None and not self.armed
        if self.process is None:
            self.switch.setChecked(not s.paused)
            self.switch.setEnabled(s.can_pause and (s.ac or s.paused) and not authorizing)
        self.switch.setToolTip("Connect the charger first" if s.can_pause and not s.ac else "")
        self.limit_box.setVisible(s.can_pause)
        self.limit_switch.setChecked(self.writer is not None)
        self.limit_switch.setEnabled(not authorizing)

    def enforce(self, s: Status, level: str) -> None:
        """Pauses charging while the battery is at the limit or above it, and says so once."""
        if s.paused or not s.ac:
            self.stopping = False  # the pause arrived, or the charger is gone
        if not s.paused or not s.ac:
            self.announced = False  # the next pause gets its own alert
        limit = self.limit.value()
        if not reached(s, limit):
            return
        if s.paused:
            if not self.announced:
                self.announced = True
                self.alert(
                    f"Charging stopped at {level}", f"The battery reached your {limit}% limit."
                )
        elif not self.stopping:
            self.stopping = True
            self.writer.write(control.line(PAUSE).encode())
            QTimer.singleShot(500, self, self.refresh)

    def alert(self, summary: str, body: str) -> None:
        """A desktop notification, and a message in the window that doesn't block it."""
        self.send(summary, body)
        box = QMessageBox(QMessageBox.Icon.Information, "Charge Toggle", summary, parent=self)
        box.setInformativeText(body)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.setModal(False)
        box.show()

    def save_limit(self, value: int) -> None:
        self.settings.setValue("limit", value)

    def saved_limit(self) -> int:
        try:
            value = int(self.settings.value("limit", DEFAULT_LIMIT))
        except (TypeError, ValueError):
            value = DEFAULT_LIMIT
        return value if value in LIMITS else DEFAULT_LIMIT

    def toggle(self, on: bool) -> None:
        value = AUTO if on else PAUSE
        if self.armed:  # tee is already running: no password needed
            s, limit = Status.of(self.state), self.limit.value()
            if on and s.level is not None and s.level >= limit:
                self.refresh()
                QMessageBox.information(
                    self,
                    "Charge Toggle",
                    f"Charging is limited to {limit}%. "
                    "Raise the limit or turn it off to charge further.",
                )
                return
            self.writer.write(control.line(value).encode())
            QTimer.singleShot(500, self, self.refresh)
            return
        try:
            args = control.command(
                value, control.targets(self.state), control.elevate(interactive=False)
            )
        except control.ControlError as e:
            self.refresh()
            QMessageBox.warning(self, "Charge Toggle", str(e))
            return
        process = QProcess(self)
        process.setStandardOutputFile(QProcess.nullDevice())
        process.started.connect(
            lambda: (process.write(value.encode()), process.closeWriteChannel())
        )
        process.finished.connect(self.finished)
        process.errorOccurred.connect(self.failed)
        self.process = process
        self.switch.setEnabled(False)
        process.start(args[0], args[1:])

    def finished(self, code: int) -> None:
        process, self.process = self.process, None
        if process is None:
            return
        err = bytes(process.readAllStandardError().data()).decode(errors="replace")
        process.deleteLater()
        self.refresh()
        if code not in (0, 126):  # 126: the password dialog was cancelled
            QMessageBox.warning(self, "Charge Toggle", control.failure(code, err))

    def failed(self, error: QProcess.ProcessError) -> None:
        if error != QProcess.ProcessError.FailedToStart or self.process is None:
            return
        process, self.process = self.process, None
        process.deleteLater()
        self.refresh()
        QMessageBox.warning(self, "Charge Toggle", f"Couldn't start {process.program()}.")

    def toggle_limit(self, on: bool) -> None:
        if not on:
            self.stop_writer()
            self.refresh()
            return
        try:
            args = control.tee(control.targets(self.state), control.elevate(interactive=False))
        except control.ControlError as e:
            self.refresh()
            QMessageBox.warning(self, "Charge Toggle", str(e))
            return
        writer = QProcess(self)
        # Slots are methods, not lambdas: a lambda holding self would keep the window alive.
        writer.started.connect(self.writer_started)
        writer.readyReadStandardOutput.connect(self.writer_echoed)
        writer.readyReadStandardError.connect(self.writer_complained)
        writer.finished.connect(self.writer_finished)
        writer.errorOccurred.connect(self.writer_failed)
        self.writer = writer
        self.refresh()
        writer.start(args[0], args[1:])

    def stop_writer(self) -> None:
        writer, self.writer = self.writer, None
        self.armed = self.stopping = self.announced = False
        if writer is not None:
            writer.closeWriteChannel()  # tee reads the end of its input and exits

    def writer_started(self) -> None:
        # Writing the current value changes nothing; tee echoes it once the password is accepted.
        probe = PAUSE if Status.of(self.state).paused else AUTO
        self.sender().write(control.line(probe).encode())

    def writer_echoed(self) -> None:
        writer = self.sender()
        writer.readAllStandardOutput()  # tee echoes every value; only the first one matters
        if writer is self.writer and not self.armed:
            self.armed = True
            self.complaint(writer)  # tee may have complained before its echo was read
            self.refresh()

    def writer_complained(self) -> None:
        self.complaint(self.sender())

    def complaint(self, writer: QProcess) -> None:
        # Before the password is accepted, this is pkexec; finished() reports it with its code.
        if writer is not self.writer or not self.armed:
            return
        err = bytes(writer.readAllStandardError().data()).decode(errors="replace")
        if not err.strip():
            return
        self.stop_writer()
        self.refresh()
        QMessageBox.warning(self, "Charge Toggle", control.failure(1, err))

    def writer_finished(self, code: int) -> None:
        writer = self.sender()
        err = bytes(writer.readAllStandardError().data()).decode(errors="replace")
        writer.deleteLater()
        if writer is not self.writer:
            return  # stopped on purpose
        self.stop_writer()
        self.refresh()
        if code != 126:  # 126: the password dialog was cancelled
            QMessageBox.warning(self, "Charge Toggle", control.failure(code, err))

    def writer_failed(self, error: QProcess.ProcessError) -> None:
        writer = self.sender()
        if error != QProcess.ProcessError.FailedToStart or writer is not self.writer:
            return
        self.stop_writer()
        writer.deleteLater()
        self.refresh()
        QMessageBox.warning(self, "Charge Toggle", f"Couldn't start {writer.program()}.")

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.armed and not self.close_anyway():
            event.ignore()
            return
        writer = self.writer
        self.stop_writer()
        if writer is not None:
            writer.waitForFinished(1000)
        super().closeEvent(event)

    def close_anyway(self) -> bool:
        """Closing ends the limit, so ask first."""
        Button = QMessageBox.StandardButton
        answer = QMessageBox.question(
            self,
            "Charge Toggle",
            f"The {self.limit.value()}% limit only works while Charge Toggle is open. "
            "Close it and turn the limit off?",
            Button.Close | Button.Cancel,
            Button.Cancel,
        )
        return answer == Button.Close


def run() -> int:
    # Set before the application exists, so the desktop matches it to its menu entry.
    QApplication.setApplicationName("charge-toggle")
    QApplication.setDesktopFileName("charge-toggle")
    app = QApplication.instance() or QApplication(sys.argv)
    app.setWindowIcon(QIcon(str(resources.files("charge_toggle") / "data" / "charge-toggle.svg")))
    window = Window()
    window.show()
    return app.exec()
