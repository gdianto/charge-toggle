"""The charge-toggle command."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time

from charge_toggle import __version__, control, desktop
from charge_toggle.status import LIMITS, Status, describe, reached
from charge_toggle.sysfs import AUTO, PAUSE, read_power_state

WAIT_S = 2  # how often stop-at looks at the battery


def current() -> Status:
    return Status.of(read_power_state())


def show(s: Status) -> None:
    view = describe(s)
    print(f"{view.level} · {view.battery}")
    print(view.charger)
    if view.note:
        print(view.note)


def status() -> int:
    show(current())
    return 0


def set_charging(pause: bool) -> int:
    state = read_power_state()
    s = Status.of(state)
    if not s.can_pause:
        print(describe(s).note or "No battery found.", file=sys.stderr)
        return 1
    if s.paused == pause:
        show(s)
        return 0
    if pause and not s.ac:
        print("No charger connected.", file=sys.stderr)
        return 1
    try:
        elevation = control.elevate(interactive=sys.stdin.isatty())
        control.write(PAUSE if pause else AUTO, control.targets(state), elevation)
    except control.ControlError as e:
        print(e, file=sys.stderr)
        return 1
    show(follow(pause))
    return 0


def follow(pause: bool) -> Status:
    """The status once the firmware has followed a change; it takes a moment."""
    deadline = time.monotonic() + 15
    s = current()
    while time.monotonic() < deadline and not settled(s, pause):
        time.sleep(1)
        s = current()
    return s


def settled(s: Status, pause: bool) -> bool:
    return s.paused == pause and s.battery != ("Charging" if pause else "Not charging")


def stop_at(limit: int) -> int:
    state = read_power_state()
    s = Status.of(state)
    if not s.can_pause:
        print(describe(s).note or "No battery found.", file=sys.stderr)
        return 1
    if s.paused and reached(s, limit):  # nothing to wait for, nothing to write
        print(f"Charging is already paused at {s.level}%.")
        show(s)
        return 0
    try:
        elevation = control.elevate(interactive=sys.stdin.isatty())
        # The password is asked for now, once: the pause at the limit needs none.
        writer = control.Writer(control.targets(state), elevation, PAUSE if s.paused else AUTO)
    except control.ControlError as e:
        print(e, file=sys.stderr)
        return 1
    try:
        if not reached(s, limit):
            print(f"Charging will stop at {limit}%. Waiting… (Ctrl-C to cancel)", flush=True)
        while not reached(s, limit):
            time.sleep(WAIT_S)
            writer.check()
            s = current()
        if not s.paused:
            writer.write(PAUSE)
            s = follow(pause=True)
    except control.ControlError as e:
        print(e, file=sys.stderr)
        return 1
    finally:
        error = writer.close()
    if not s.paused:
        print(error or "Charging didn't pause.", file=sys.stderr)
        return 1
    print(f"Charging stopped at {s.level}%.")
    show(s)
    notify(f"Charging stopped at {s.level}%", f"The battery reached your {limit}% limit.")
    return 0


def notify(summary: str, body: str) -> None:
    if shutil.which("notify-send"):
        subprocess.Popen(
            ["notify-send", "--app-name=Charge Toggle", summary, body],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def percent(text: str) -> int:
    """A limit given on the command line, such as 80 or 80%."""
    try:
        value = int(text.removesuffix("%"))
    except ValueError:
        value = 0
    if value not in LIMITS:
        raise argparse.ArgumentTypeError(
            f"choose a percentage from {LIMITS.start} to {LIMITS.stop - 1}"
        )
    return value


def window() -> int:
    try:
        from charge_toggle import gui
    except ModuleNotFoundError as e:
        if not (e.name or "").startswith("PySide6"):
            raise
        print(
            'The window needs PySide6: pipx inject charge-toggle PySide6, or pip install "charge-toggle[gui]".',
            file=sys.stderr,
        )
        return 2
    return gui.run()


def install_desktop() -> int:
    desktop.install()
    print("Added Charge Toggle to the application menu.")
    print("If it doesn't show up, log out and back in.")
    return 0


def uninstall_desktop() -> int:
    print("Removed it from the application menu." if desktop.uninstall() else "Nothing to remove.")
    return 0


COMMANDS = {
    None: lambda args: window(),
    "status": lambda args: status(),
    "pause": lambda args: set_charging(pause=True),
    "resume": lambda args: set_charging(pause=False),
    "stop-at": lambda args: stop_at(args.percent),
    "install-desktop": lambda args: install_desktop(),
    "uninstall-desktop": lambda args: uninstall_desktop(),
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="charge-toggle",
        description="Pause battery charging while the laptop runs on its charger. "
        "Without a command, opens the window.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="command")
    commands.add_parser("status", help="show the battery and the charger")
    commands.add_parser("pause", help="stop charging (asks for your password)")
    commands.add_parser("resume", help="charge normally again (asks for your password)")
    stop = commands.add_parser(
        "stop-at", help="wait, then pause charging at a level (asks for your password once)"
    )
    stop.add_argument("percent", type=percent, help="the battery level, from 1 to 99")
    commands.add_parser("install-desktop", help="add Charge Toggle to the application menu")
    commands.add_parser("uninstall-desktop", help="remove it from the application menu")
    try:
        args = parser.parse_args(argv)
        return COMMANDS[args.command](args)
    except KeyboardInterrupt:
        return 130
