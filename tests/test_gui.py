import os
import time

import pytest

pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QMessageBox

from charge_toggle import gui, status
from charge_toggle.sysfs import read_power_state

THINKPAD = "thinkpad-t14s-gen4"
HELPING = {"charge_behaviour": "auto [inhibit-charge] force-discharge", "status": "Discharging", "power_now": "8000000"}  # fmt: skip
PAUSED = {"charge_behaviour": "auto [inhibit-charge] force-discharge", "status": "Not charging", "power_now": "0"}  # fmt: skip


@pytest.fixture(scope="module", autouse=True)
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def settings(tmp_path, monkeypatch):
    """Keeps every window away from the real settings file."""
    path = str(tmp_path / "settings.ini")
    monkeypatch.setattr(gui, "QSettings", lambda *args: QSettings(path, QSettings.Format.IniFormat))
    return path


def wait(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        QApplication.processEvents()


@pytest.fixture
def root_tee(tmp_path, monkeypatch):
    """Stands in for pkexec tee. Returns where it writes, and the files it was given."""
    written, given = tmp_path / "written", []

    def tee(paths, elevation):
        given.extend(paths)
        return ["tee", str(written)]

    monkeypatch.setattr(gui.control, "elevate", lambda interactive: [])
    monkeypatch.setattr(gui.control, "tee", tee)
    return written, given


def arm(w, limit):
    w.limit.setValue(limit)
    w.limit_switch.click()
    wait(lambda: w.armed)
    return w.writer


def disarm(w, writer):
    w.limit_switch.click()
    assert writer.waitForFinished(5000)
    assert w.writer is None


def answer(root, **attrs):
    """Changes the fake tree the way the firmware would."""
    for attr, text in attrs.items():
        (root / "BAT0" / attr).write_text(text + "\n")


def window(notes=None):
    sent = notes if notes is not None else []
    return gui.Window(read=read_power_state, send=lambda summary, body: sent.append(summary))


def test_charging(tree):
    tree(THINKPAD)
    w = window()
    assert (w.level.text(), w.battery.text(), w.charger.text()) == (
        "37%",
        "Charging at 48 W",
        "65 W charger · enough on its own",
    )
    assert w.switch.isChecked()
    assert w.switch.isEnabled()
    assert w.note.isHidden()


def test_paused(tree):
    tree(THINKPAD, {"BAT0": {"charge_behaviour": "auto [inhibit-charge] force-discharge"}})
    assert not window().switch.isChecked()


def test_weak_charger(tree, monkeypatch):
    monkeypatch.setattr(status, "SUSTAIN_S", 0)
    tree(THINKPAD, {"BAT0": HELPING})
    notes = []
    w = window(notes)
    w.refresh()
    assert w.charger.text() == "65 W charger · too weak on its own"
    assert gui.AMBER in w.charger.styleSheet()
    assert notes == ["Charger too weak"]  # once, not on every refresh


def test_no_charger(tree):
    unplugged = {"online": "0"}
    tree(
        THINKPAD,
        {
            "AC": unplugged,
            "ucsi-source-psy-USBC000:001": unplugged,
            "BAT0": {"status": "Discharging"},
        },
    )
    w = window()
    assert not w.switch.isEnabled()
    assert w.switch.toolTip() == "Connect the charger first"


def test_laptop_that_cannot_pause(tree):
    tree("synthetic-limit-only")
    w = window()
    assert not w.switch.isEnabled()
    assert w.note.text() == "This laptop only supports a charge limit"
    assert not w.note.isHidden()


@pytest.mark.parametrize(("script", "message"), [("exit 0", None), ("exit 126", None), ("exit 1", "Failed with exit code 1.")])  # fmt: skip
def test_flipping_the_switch(tree, monkeypatch, script, message):
    root = tree(THINKPAD)
    calls, shown = [], []
    monkeypatch.setattr(gui.control, "elevate", lambda interactive: [])

    def command(value, paths, elevation):
        calls.append((value, paths))
        return ["sh", "-c", f"cat > /dev/null; {script}"]

    monkeypatch.setattr(gui.control, "command", command)
    monkeypatch.setattr(gui.QMessageBox, "warning", lambda parent, title, text: shown.append(text))
    w = window()
    w.switch.click()
    assert not w.switch.isEnabled()  # while the password dialog is open
    assert w.process.waitForFinished(5000)
    assert w.process is None
    assert calls == [("inhibit-charge", [str(root / "BAT0" / "charge_behaviour")])]
    assert shown == ([message] if message else [])
    assert w.switch.isChecked()  # the fake tree didn't change, so the switch shows the truth


def test_limit_row(tree):
    tree(THINKPAD)
    w = window()
    assert not w.limit_box.isHidden()
    assert w.limit.value() == 80
    assert not w.limit_switch.isChecked()  # off at every launch
    assert w.limit_switch.isEnabled()


def test_limit_row_hidden_when_charging_cannot_pause(tree):
    tree("synthetic-limit-only")
    assert window().limit_box.isHidden()


def test_limit_is_remembered(tree, settings):
    tree(THINKPAD)
    first = window()
    first.limit.setValue(65)
    assert window().limit.value() == 65
    QSettings(settings, QSettings.Format.IniFormat).setValue("limit", "lots")
    assert window().limit.value() == 80


def test_limit_reached(tree, root_tee):
    root = tree(THINKPAD)  # 37%, charging
    written, given = root_tee
    notes = []
    w = window(notes)
    writer = arm(w, 30)
    assert given == [str(root / "BAT0" / "charge_behaviour")]
    assert not w.limit.isHidden()

    w.refresh()  # 37% ≥ 30%
    assert w.stopping
    assert writer.waitForBytesWritten(5000) or not writer.bytesToWrite()
    answer(root, **PAUSED)
    w.refresh()
    w.refresh()  # alerts once, not on every refresh
    assert notes == ["Charging stopped at 37%"]
    assert [box.text() for box in w.findChildren(QMessageBox)] == ["Charging stopped at 37%"]
    assert not w.switch.isChecked()

    disarm(w, writer)
    assert written.read_text() == "auto\ninhibit-charge\n"  # the probe, then the pause


@pytest.mark.parametrize("now", ["Not charging", "Full"])
def test_limit_turned_on_above_the_level_while_not_charging(tree, root_tee, now):
    root = tree(THINKPAD, {"BAT0": {"status": now, "power_now": "0"}})  # 37%, not paused
    written, _ = root_tee
    notes = []
    w = window(notes)
    writer = arm(w, 30)  # pauses at once
    assert w.stopping
    answer(root, **PAUSED)
    w.refresh()
    assert notes == ["Charging stopped at 37%"]
    disarm(w, writer)
    assert written.read_text() == "auto\ninhibit-charge\n"


def test_limit_turned_on_while_already_paused_above_the_level(tree, root_tee):
    tree(THINKPAD, {"BAT0": PAUSED})  # 37%
    written, _ = root_tee
    notes = []
    w = window(notes)
    writer = arm(w, 30)
    w.refresh()
    assert notes == ["Charging stopped at 37%"]  # said once, nothing more to write
    assert [box.text() for box in w.findChildren(QMessageBox)] == ["Charging stopped at 37%"]
    disarm(w, writer)
    assert written.read_text() == "inhibit-charge\n"  # only the probe


def test_limit_pauses_again_after_replugging(tree, root_tee):
    root = tree(THINKPAD, {"BAT0": PAUSED})  # 37%
    written, _ = root_tee
    notes = []
    w = window(notes)
    writer = arm(w, 30)
    # Unplugged: the ThinkPad goes back to charging normally.
    for charger in ("AC", "ucsi-source-psy-USBC000:001"):
        (root / charger / "online").write_text("0\n")
    answer(root, charge_behaviour="[auto] inhibit-charge force-discharge", status="Discharging")
    w.refresh()
    assert not w.stopping
    # Plugged in again, still above the limit.
    for charger in ("AC", "ucsi-source-psy-USBC000:001"):
        (root / charger / "online").write_text("1\n")
    answer(root, status="Charging")
    w.refresh()
    assert w.stopping
    answer(root, **PAUSED)
    w.refresh()
    assert notes == ["Charging stopped at 37%", "Charging stopped at 37%"]
    disarm(w, writer)
    assert written.read_text() == "inhibit-charge\ninhibit-charge\n"  # the probe, the pause


def test_limit_not_reached(tree, root_tee):
    tree(THINKPAD)
    written, _ = root_tee
    w = window()
    writer = arm(w, 80)
    w.refresh()
    assert not w.stopping
    disarm(w, writer)
    assert written.read_text() == "auto\n"


@pytest.mark.parametrize(("script", "message"), [("exit 126", None), ("exit 127", "Not authorized.")])  # fmt: skip
def test_limit_not_authorized(tree, monkeypatch, script, message):
    tree(THINKPAD)
    shown = []
    monkeypatch.setattr(gui.control, "elevate", lambda interactive: [])
    monkeypatch.setattr(gui.control, "tee", lambda paths, elevation: ["sh", "-c", script])
    monkeypatch.setattr(gui.QMessageBox, "warning", lambda parent, title, text: shown.append(text))
    w = window()
    w.limit_switch.click()
    assert w.limit_switch.isChecked()
    assert not w.limit_switch.isEnabled()  # while the password dialog is open
    assert not w.switch.isEnabled()
    writer = w.writer
    assert writer.waitForFinished(5000)
    assert (w.writer, w.armed) == (None, False)
    assert not w.limit_switch.isChecked()
    assert w.limit_switch.isEnabled()
    assert shown == ([message] if message else [])


def test_limit_writer_complains(tree, monkeypatch):
    tree(THINKPAD)
    shown = []
    script = "head -n 1; echo 'tee: BAT0/charge_behaviour: Invalid argument' >&2; cat > /dev/null"
    monkeypatch.setattr(gui.control, "elevate", lambda interactive: [])
    monkeypatch.setattr(gui.control, "tee", lambda paths, elevation: ["sh", "-c", script])
    monkeypatch.setattr(gui.QMessageBox, "warning", lambda parent, title, text: shown.append(text))
    w = window()
    w.limit_switch.click()
    wait(lambda: shown)
    assert shown == ["tee: BAT0/charge_behaviour: Invalid argument"]
    assert (w.writer, w.armed) == (None, False)
    assert not w.limit_switch.isChecked()


def test_switch_needs_no_password_while_the_limit_is_on(tree, root_tee, monkeypatch):
    tree(THINKPAD)
    written, _ = root_tee
    monkeypatch.setattr(gui.control, "command", lambda *args: pytest.fail("asked for a password"))
    w = window()
    writer = arm(w, 80)
    w.switch.click()  # pause
    assert w.process is None
    assert writer.waitForBytesWritten(5000) or not writer.bytesToWrite()
    disarm(w, writer)
    assert written.read_text() == "auto\ninhibit-charge\n"


def test_cannot_resume_past_the_limit(tree, root_tee, monkeypatch):
    tree(THINKPAD, {"BAT0": PAUSED})  # 37%, paused
    written, _ = root_tee
    shown = []
    monkeypatch.setattr(gui.QMessageBox, "information", lambda parent, title, text: shown.append(text))  # fmt: skip
    w = window()
    writer = arm(w, 30)
    w.switch.click()  # resume
    assert shown == [
        "Charging is limited to 30%. Raise the limit or turn it off to charge further."
    ]
    assert not w.switch.isChecked()
    disarm(w, writer)
    assert written.read_text() == "inhibit-charge\n"  # only the probe: the current value


def answering(monkeypatch, button):
    """Answers the question asked before closing with button, and records the question."""
    asked = []

    def question(parent, title, text, buttons, default):
        asked.append(text)
        return button

    monkeypatch.setattr(gui.QMessageBox, "question", question)
    return asked


def test_closing_with_the_limit_on_asks_first(tree, root_tee, monkeypatch):
    tree(THINKPAD)
    w = window()
    writer = arm(w, 80)
    asked = answering(monkeypatch, QMessageBox.StandardButton.Cancel)
    assert not w.close()  # kept open, and the limit stays on
    assert asked == ["The 80% limit only works while Charge Toggle is open. Close it and turn the limit off?"]  # fmt: skip
    assert (w.writer, w.armed) == (writer, True)

    answering(monkeypatch, QMessageBox.StandardButton.Close)
    assert w.close()
    assert writer.state() == gui.QProcess.ProcessState.NotRunning
    assert w.writer is None


def test_closing_with_the_limit_off_asks_nothing(tree, monkeypatch):
    tree(THINKPAD)
    asked = answering(monkeypatch, QMessageBox.StandardButton.Cancel)
    assert window().close()
    assert asked == []
