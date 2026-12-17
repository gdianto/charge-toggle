import sys

import pytest

import charge_toggle
from charge_toggle import cli, control
from charge_toggle.control import ControlError

PAUSED = {
    "charge_behaviour": "auto [inhibit-charge] force-discharge",
    "status": "Not charging",
    "power_now": "0",
}
CHARGING = {"charge_behaviour": "[auto] inhibit-charge force-discharge", "status": "Charging"}
NO_CHARGER = {"AC": {"online": "0"}, "ucsi-source-psy-USBC000:001": {"online": "0"}, "BAT0": {"status": "Discharging"}}  # fmt: skip


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    clock = [0.0]  # sleeping only moves this clock

    def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(cli.time, "sleep", sleep)
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(control, "elevate", lambda interactive: ["pkexec"])
    monkeypatch.setattr(cli, "notify", lambda summary, body: None)


def run(capsys, *args):
    code = cli.main(list(args))
    out, err = capsys.readouterr()
    return code, out.splitlines(), err.strip()


def firmware(root, calls, **after):
    """A stand-in for control.write that answers the way the firmware does."""

    def write(value, paths, elevation):
        calls.append(value)
        for attr, text in after.items():
            (root / "BAT0" / attr).write_text(text + "\n")

    return write


def test_status(tree, capsys):
    tree("thinkpad-t14s-gen4")
    assert run(capsys, "status") == (
        0,
        ["37% · Charging at 48 W", "65 W charger · enough on its own"],
        "",
    )


def test_status_explains_a_limit_only_laptop(tree, capsys):
    tree("synthetic-limit-only")
    _, out, _ = run(capsys, "status")
    assert out[-1] == "This laptop only supports a charge limit"


def test_pause(tree, capsys, monkeypatch):
    root, calls = tree("thinkpad-t14s-gen4"), []
    monkeypatch.setattr(control, "write", firmware(root, calls, **PAUSED))
    assert run(capsys, "pause") == (
        0,
        ["37% · Paused · running on the charger", "65 W charger · enough on its own"],
        "",
    )
    assert calls == ["inhibit-charge"]


def test_resume(tree, capsys, monkeypatch):
    root, calls = tree("thinkpad-t14s-gen4", {"BAT0": PAUSED}), []
    monkeypatch.setattr(control, "write", firmware(root, calls, **CHARGING, power_now="40000000"))
    code, out, _ = run(capsys, "resume")
    assert (code, out[0], calls) == (0, "37% · Charging at 40 W", ["auto"])


def test_already_paused(tree, capsys, monkeypatch):
    tree("thinkpad-t14s-gen4", {"BAT0": PAUSED})
    monkeypatch.setattr(control, "write", lambda *args: pytest.fail("nothing to change"))
    code, out, _ = run(capsys, "pause")
    assert (code, out[0]) == (0, "37% · Paused · running on the charger")


def test_pause_needs_a_charger(tree, capsys):
    tree("thinkpad-t14s-gen4", NO_CHARGER)
    assert run(capsys, "pause") == (1, [], "No charger connected.")


def test_pause_on_a_laptop_that_cannot(tree, capsys):
    tree("synthetic-limit-only")
    assert run(capsys, "pause") == (1, [], "This laptop only supports a charge limit")


def test_cancelled(tree, capsys, monkeypatch):
    tree("thinkpad-t14s-gen4")

    def cancelled(*args):
        raise ControlError("Cancelled.")

    monkeypatch.setattr(control, "write", cancelled)
    assert run(capsys, "pause") == (1, [], "Cancelled.")


class FakeWriter:
    """A stand-in for control.Writer: tee kept open, with the firmware answering."""

    def __init__(self, root, log, charges_by=0, **after):
        self.root, self.log, self.charges_by, self.after = root, log, charges_by, after

    def __call__(self, paths, elevation, probe):
        self.log.append(("probe", probe))
        return self

    def check(self):
        # Each look at the battery finds it a little fuller.
        capacity = self.root / "BAT0" / "capacity"
        capacity.write_text(f"{int(capacity.read_text()) + self.charges_by}\n")

    def write(self, value):
        self.log.append(("write", value))
        for attr, text in self.after.items():
            (self.root / "BAT0" / attr).write_text(text + "\n")

    def close(self):
        self.log.append(("close",))
        return None


def test_stop_at(tree, capsys, monkeypatch):
    root, log, notes = tree("thinkpad-t14s-gen4"), [], []
    monkeypatch.setattr(control, "Writer", FakeWriter(root, log, charges_by=1, **PAUSED))
    monkeypatch.setattr(cli, "notify", lambda summary, body: notes.append(summary))
    code, out, err = run(capsys, "stop-at", "40")  # 37% now: three looks until 40%
    assert (code, err) == (0, "")
    assert out == [
        "Charging will stop at 40%. Waiting… (Ctrl-C to cancel)",
        "Charging stopped at 40%.",
        "40% · Paused · running on the charger",
        "65 W charger · enough on its own",
    ]
    assert log == [("probe", "auto"), ("write", "inhibit-charge"), ("close",)]
    assert notes == ["Charging stopped at 40%"]


@pytest.mark.parametrize("now", ["Charging", "Not charging", "Full"])
def test_stop_at_a_level_already_reached(tree, capsys, monkeypatch, now):
    root, log = tree("thinkpad-t14s-gen4", {"BAT0": {"status": now}}), []
    monkeypatch.setattr(control, "Writer", FakeWriter(root, log, **PAUSED))
    code, out, _ = run(capsys, "stop-at", "30%")  # 37% already
    assert (code, out[0]) == (0, "Charging stopped at 37%.")  # at once, without waiting
    assert log == [("probe", "auto"), ("write", "inhibit-charge"), ("close",)]


def test_stop_at_when_already_paused_above_the_level(tree, capsys, monkeypatch):
    tree("thinkpad-t14s-gen4", {"BAT0": PAUSED})
    monkeypatch.setattr(control, "Writer", lambda *args: pytest.fail("asked for a password"))
    code, out, _ = run(capsys, "stop-at", "30")
    assert (code, out[0]) == (0, "Charging is already paused at 37%.")


def test_stop_at_waits_for_the_charger(tree, capsys, monkeypatch):
    root, log = tree("thinkpad-t14s-gen4", NO_CHARGER), []
    writer = FakeWriter(root, log, **PAUSED)
    plugged = {"AC": {"online": "1"}, "BAT0": {"status": "Charging"}}

    def check():
        for supply, attrs in plugged.items():
            for attr, text in attrs.items():
                (root / supply / attr).write_text(text + "\n")

    writer.check = check  # the charger is plugged in while it waits
    monkeypatch.setattr(control, "Writer", writer)
    code, out, _ = run(capsys, "stop-at", "30")
    assert (code, out[:2]) == (0, ["Charging will stop at 30%. Waiting… (Ctrl-C to cancel)", "Charging stopped at 37%."])  # fmt: skip


def test_stop_at_when_charging_does_not_pause(tree, capsys, monkeypatch):
    root, log = tree("thinkpad-t14s-gen4"), []
    monkeypatch.setattr(control, "Writer", FakeWriter(root, log))  # the firmware ignores it
    code, _, err = run(capsys, "stop-at", "30")
    assert (code, err) == (1, "Charging didn't pause.")
    assert log[-1] == ("close",)


def test_stop_at_cancelled(tree, capsys, monkeypatch):
    tree("thinkpad-t14s-gen4")

    def cancelled(paths, elevation, probe):
        raise ControlError("Cancelled.")

    monkeypatch.setattr(control, "Writer", cancelled)
    assert run(capsys, "stop-at", "80") == (1, [], "Cancelled.")


def test_stop_at_on_a_laptop_that_cannot(tree, capsys):
    tree("synthetic-limit-only")
    assert run(capsys, "stop-at", "80") == (1, [], "This laptop only supports a charge limit")


@pytest.mark.parametrize("percent", ["0", "100", "150", "eighty"])
def test_stop_at_needs_a_percentage(capsys, percent):
    with pytest.raises(SystemExit):
        cli.main(["stop-at", percent])
    assert "choose a percentage from 1 to 99" in capsys.readouterr().err


def test_menu_entry(capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert run(capsys, "install-desktop")[1][0] == "Added Charge Toggle to the application menu."
    assert run(capsys, "uninstall-desktop")[1] == ["Removed it from the application menu."]
    assert run(capsys, "uninstall-desktop")[1] == ["Nothing to remove."]


def test_window_without_pyside6(capsys, monkeypatch):
    # Block PySide6, including submodules other tests may already have imported.
    for name in [n for n in sys.modules if n.split(".")[0] == "PySide6"] + ["PySide6"]:
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.delitem(sys.modules, "charge_toggle.gui", raising=False)
    monkeypatch.delattr(charge_toggle, "gui", raising=False)
    code, _, err = run(capsys)
    assert code == 2
    assert err.startswith("The window needs PySide6")


def test_version(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--version"])
    assert capsys.readouterr().out.strip() == f"charge-toggle {charge_toggle.__version__}"
