"""Change charge_behaviour, the one thing that needs root.

tee runs as root through pkexec (a password dialog) or sudo (a terminal prompt) and writes the
value, given on standard input, to each battery's charge_behaviour file. For a charge limit, tee
stays open: one password, then a write when the limit is reached.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from subprocess import PIPE

from charge_toggle.sysfs import AUTO, PAUSE, PowerState

VALUES = (AUTO, PAUSE)


class ControlError(Exception):
    """Charging was not changed; the message says why."""


def targets(state: PowerState) -> list[str]:
    paths = [os.path.join(b.path, "charge_behaviour") for b in state.batteries if b.can_pause]
    if not paths:
        raise ControlError("This laptop can't pause charging.")
    return paths


def elevate(
    interactive: bool,
    env: Mapping[str, str] = os.environ,
    which: Callable[[str], str | None] = shutil.which,
) -> list[str]:
    """pkexec in a desktop session, sudo in a plain terminal."""
    pkexec, sudo = which("pkexec"), which("sudo")
    desktop = bool(env.get("WAYLAND_DISPLAY") or env.get("DISPLAY"))
    if pkexec and (desktop or not interactive):
        return [pkexec]
    if sudo and interactive:
        return [sudo]
    if pkexec:
        return [pkexec]
    raise ControlError("This needs root, but neither pkexec nor sudo is installed.")


def line(value: str) -> str:
    """A value as tee is sent it."""
    if value not in VALUES:
        raise ControlError(f"Refusing to write {value!r}.")
    return value + "\n"  # the kernel ignores the newline


def tee(paths: Sequence[str], elevation: Sequence[str]) -> list[str]:
    """tee as root, writing what it reads to each charge_behaviour file."""
    for path in paths:
        if not os.path.isabs(path) or os.path.basename(path) != "charge_behaviour":
            raise ControlError(f"Refusing to write to {path!r}.")
    return [*elevation, shutil.which("tee") or "/usr/bin/tee", *paths]


def command(value: str, paths: Sequence[str], elevation: Sequence[str]) -> list[str]:
    line(value)  # refuses anything but the two values
    return tee(paths, elevation)


def failure(code: int, err: str) -> str:
    if code == 126:
        return "Cancelled."
    if code == 127:
        return "Not authorized."
    lines = err.strip().splitlines()
    return lines[-1] if lines else f"Failed with exit code {code}."


def write(
    value: str,
    paths: Sequence[str],
    elevation: Sequence[str],
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> None:
    args = command(value, paths, elevation)
    try:
        result = run(
            args, input=value, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
        )
    except OSError as e:
        raise ControlError(str(e)) from e
    if result.returncode:
        raise ControlError(failure(result.returncode, result.stderr or ""))


class Writer:
    """tee kept running as root: the password once, then any number of writes.

    It starts by writing probe, the current value, which changes nothing. tee echoes it once it
    runs, which shows that the password was accepted.
    """

    def __init__(
        self,
        paths: Sequence[str],
        elevation: Sequence[str],
        probe: str,
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
    ) -> None:
        args = tee(paths, elevation)
        try:
            self.process = popen(args, stdin=PIPE, stdout=PIPE, stderr=PIPE, text=True)
        except OSError as e:
            raise ControlError(str(e)) from e
        self.closed = False
        self.error: str | None = None
        self.write(probe)
        if not self.process.stdout.readline():  # tee never ran: cancelled or refused
            self.process.wait()
            self.check()

    def check(self) -> None:
        """Raises ControlError if tee has ended."""
        if self.closed or self.process.poll() is not None:
            raise ControlError(self.close() or "Stopped.")

    def write(self, value: str) -> None:
        text = line(value)
        self.check()
        try:
            self.process.stdin.write(text)
            self.process.stdin.flush()
        except BrokenPipeError:
            self.process.wait()
            self.check()

    def close(self) -> str | None:
        """Ends tee. Returns what went wrong, if anything did."""
        if not self.closed:
            self.closed = True
            _, err = self.process.communicate()  # closes stdin, so tee ends
            if self.process.returncode:
                self.error = failure(self.process.returncode, err or "")
        return self.error
