"""EBB (EiBotBoard / AxiDraw) serial flow control + a pyserial-compatible mock.

Protocol (legacy reply mode, the firmware default)::

    open port -> 'V' -> reply must contain 'EBB' (version banner) ->
    'QP' (pen state, read-only) ->
    for each command: send '<cmd>\\r', wait for exactly one 'OK'
      reply starting with '!'  -> abort: send 'SP,1' (pen up), report
      timeout                 -> abort: best-effort 'SP,1', report
    finally: the EBB executes SM moves from a small FIFO, so the streamer
    polls 'QM' (motor status) until command/motor 1/motor 2 all report 0.

Safety: commands are checked against :data:`sciscribe.gcode.ebb._ALLOWED`
*before* anything is sent (no BL/RB/R/ST/CU/HM ...).  Real ports need an
explicit name and ``i_understand=True`` (same rule as the GRBL streamer).
"""
from __future__ import annotations

import time
from collections import deque
from typing import Callable, Iterable

from .gcode.ebb import MAX_STEP_RATE, _ALLOWED, xy_from_motor
from .serial_sender import ForbiddenCommandError, HandshakeError, StreamError, StreamReport

EBB_VERSION = "EBBv13_and_above EB Firmware Version 3.0.2"


class MockEBBSerial:
    """Fake EBB: answers OK / !-errors, tracks motor steps and pen state.

    Fault injection: ``error_at`` (n-th command answered ``!6 Err``),
    ``silent_at`` (stop answering), ``no_version`` (V never answered),
    ``busy_polls`` (QM reports moving for n polls).
    """

    def __init__(self, port: str = "MOCK-EBB", *, error_at: int | None = None, silent_at: int | None = None,
                 no_version: bool = False, busy_polls: int = 1, kinematics: str = "corexy"):
        self.port = port
        self.is_open = True
        self.error_at = error_at
        self.silent_at = silent_at
        self.no_version = no_version
        self.busy_polls = busy_polls
        self.kinematics = kinematics
        self.received: list[str] = []
        self.count = 0  # non-query commands
        self.steps = [0, 0]
        self.pen_up = True
        self.motors_enabled = False
        self.track: list[tuple[bool, float, float]] = []  # (pen_down, x_steps, y_steps) after each SM
        self._busy = 0
        self._silent = False
        self._out: deque[bytes] = deque()
        self._inbuf = b""

    def _emit(self, s: str) -> None:
        self._out.append((s + "\r\n").encode("ascii"))

    def readline(self) -> bytes:
        return self._out.popleft() if self._out else b""

    def reset_input_buffer(self) -> None:
        self._out.clear()

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self.is_open = False

    def write(self, data: bytes) -> int:
        self._inbuf += data
        while b"\r" in self._inbuf:
            raw, self._inbuf = self._inbuf.split(b"\r", 1)
            line = raw.decode("ascii").strip()
            if line:
                self._command(line)
        return len(data)

    def _command(self, line: str) -> None:
        self.received.append(line)
        if self._silent:
            return
        up = line.upper()
        parts = up.split(",")
        cmd = parts[0]
        if cmd == "V":
            if not self.no_version:
                self._emit(EBB_VERSION)
            return
        if cmd == "QP":
            self._emit("1" if self.pen_up else "0")
            self._emit("OK")
            return
        if cmd == "QM":
            moving = 1 if self._busy > 0 else 0
            self._busy = max(0, self._busy - 1)
            self._emit(f"QM,{moving},{moving},{moving},0")
            return
        if cmd == "QS":
            self._emit(f"{self.steps[0]},{self.steps[1]}")
            self._emit("OK")
            return
        self.count += 1
        if self.silent_at is not None and self.count >= self.silent_at:
            self._silent = True
            return
        if self.error_at is not None and self.count == self.error_at:
            self._emit("!6 Err: Invalid parameter value")
            return
        if not _ALLOWED.match(up):
            self._emit(f"!8 Err: Unknown command '{cmd}'")
            return
        if cmd == "EM":
            self.motors_enabled = parts[1] != "0"
            self.steps = [0, 0]
        elif cmd == "SP":
            self.pen_up = parts[1] == "1"
        elif cmd == "SM":
            ms = int(parts[1])
            s1, s2 = int(parts[2]), int(parts[3]) if len(parts) > 3 else 0
            if ms < 1 or max(abs(s1), abs(s2)) * 1000.0 / ms > MAX_STEP_RATE:
                self._emit("!6 Err: Invalid parameter value")
                return
            if not self.motors_enabled:
                self._emit("!6 Err: motors disabled")
                return
            self.steps[0] += s1
            self.steps[1] += s2
            x, y = xy_from_motor(self.steps[0], self.steps[1], self.kinematics)
            self.track.append((not self.pen_up, x, y))
            self._busy = self.busy_polls
        self._emit("OK")


class EBBStreamer:
    def __init__(self, port, profile=None, *, line_timeout: float = 30.0, idle_timeout: float = 600.0,
                 poll_interval: float = 0.02, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.port = port
        self.profile = profile
        self.line_timeout = line_timeout
        self.idle_timeout = idle_timeout
        self.poll_interval = poll_interval
        self.clock = clock
        self.sleep = sleep
        self.report = StreamReport()

    def _write(self, text: str) -> None:
        self.report.log.append(">> " + text)
        self.port.write((text + "\r").encode("ascii"))

    def _readline(self) -> str:
        raw = self.port.readline()
        line = raw.decode("ascii", "replace").strip() if raw else ""
        if line:
            self.report.log.append("<< " + line)
        return line

    def _wait(self, pred, timeout: float, what: str) -> str:
        deadline = self.clock() + timeout
        while self.clock() < deadline:
            line = self._readline()
            if line and pred(line):
                return line
            if not line:
                self.sleep(self.poll_interval)
        raise StreamError(f"timeout waiting for {what}", self.report)

    def handshake(self) -> str:
        self._write("V")
        try:
            ver = self._wait(lambda s: "EBB" in s.upper(), 3.0, "EBB version string")
        except StreamError as exc:
            self.report.status = "timeout"
            raise HandshakeError(f"handshake failed: {exc}", self.report) from None
        return ver

    def _abort(self, status: str, message: str) -> None:
        self.report.status = status
        self.report.error = message
        try:
            self._write("SP,1,200")
            self._wait(lambda s: s == "OK" or s.startswith("!"), 2.0, "pen-up ack")
            self.report.pen_lifted_on_abort = True
        except Exception:  # noqa: BLE001 - best effort while aborting
            self.report.pen_lifted_on_abort = False
        raise StreamError(message, self.report)

    def stream(self, lines: Iterable[str], skip_handshake: bool = False) -> StreamReport:
        t0 = self.clock()
        program = []
        for raw in lines:
            line = raw.split(";", 1)[0].strip()
            if not line:
                self.report.skipped_comments += 1
                continue
            if not _ALLOWED.match(line.upper()):
                self.report.status = "refused"
                raise ForbiddenCommandError(f"refusing to stream '{line}': not on the EBB whitelist", self.report)
            program.append(line)
        if not skip_handshake:
            self.handshake()
        for line in program:
            self._write(line)
            self.report.sent += 1
            deadline = self.clock() + self.line_timeout
            while True:
                if self.clock() >= deadline:
                    self._abort("timeout", f"no OK for command {self.report.sent}: {line}")
                resp = self._readline()
                if not resp:
                    self.sleep(self.poll_interval)
                    continue
                if resp == "OK":
                    self.report.acked += 1
                    break
                if resp.startswith("!"):
                    self._abort("error", f"EBB replied {resp!r} to command {self.report.sent}: {line}")
        deadline = self.clock() + self.idle_timeout
        while True:
            self._write("QM")
            st = self._wait(lambda s: s.startswith("QM"), 3.0, "motor status")
            if st.split(",")[1:4] == ["0", "0", "0"]:
                break
            if self.clock() >= deadline:
                self._abort("timeout", "motors never stopped")
            self.sleep(max(self.poll_interval, 0.1))
        self.report.final_state = "Idle"
        self.report.status = "ok"
        self.report.elapsed_s = round(self.clock() - t0, 3)
        return self.report


def open_real_ebb_port(port_name: str, i_understand: bool = False):
    """Open a *real* EBB (USB CDC) port - explicit name and confirmation required."""
    if not i_understand:
        raise PermissionError("refusing to open a real serial port without explicit confirmation")
    if not port_name:
        raise ValueError("an explicit port name is required")
    try:
        import serial  # type: ignore
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise RuntimeError("pyserial is not installed: pip install pyserial") from exc
    return serial.Serial(port_name, baudrate=9600, timeout=0.1)
