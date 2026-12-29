"""Strict, line-by-line G-code streamer for GRBL 1.1 (Grbl_Esp32 / BtWriter).

Protocol (``flow_control = strict_single_line_ok``)::

    open port (DTR reset) -> wait for banner matching handshake_wait_regex,
    skipping ESP32 boot logs -> send '?' and require <Idle|...> ->
    for each line: send, then wait for exactly one 'ok' ->
      'error:N'      -> abort: lift the pen, report
      'ALARM:N'      -> abort: controller locked, report (no further motion)
      banner again   -> unexpected reset -> abort
      timeout        -> feed-hold '!' and abort
    -> finally poll '?' until <Idle> before declaring success.

Safety rules enforced *before* anything is written:

* nothing ever opens a real serial port implicitly - callers pass a port
  object (``MockGrblSerial`` in tests/CLI ``--mock``), or use
  :func:`open_real_port` which needs an explicit port name *and*
  ``i_understand=True`` and the optional ``pyserial`` package;
* ``$H`` (when the profile forbids homing), any ``$n=`` EEPROM write,
  ``$RST`` and spindle/servo M3/M4/M5 on Z-lift machines are refused.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable


class StreamError(RuntimeError):
    def __init__(self, message: str, report: "StreamReport | None" = None):
        super().__init__(message)
        self.report = report


class HandshakeError(StreamError):
    pass


class ForbiddenCommandError(StreamError):
    pass


@dataclass
class StreamReport:
    sent: int = 0
    acked: int = 0
    skipped_comments: int = 0
    status: str = "pending"  # pending | ok | error | alarm | reset | timeout | refused
    error: str = ""
    final_state: str = ""
    log: list[str] = field(default_factory=list)
    elapsed_s: float = 0.0
    pen_lifted_on_abort: bool = False


def strip_comment(line: str) -> str:
    line = re.sub(r"\([^)]*\)", "", line)
    return line.split(";", 1)[0].strip()


def check_forbidden(line: str, profile=None) -> str | None:
    up = line.upper().replace(" ", "")
    forbid_homing = True if profile is None else profile.forbid_homing
    if up.startswith("$H") and forbid_homing:
        return "homing ($H) is forbidden for this machine"
    if re.match(r"^\$\d+=", up) or up.startswith("$RST") or up.startswith("$N"):
        return "EEPROM/settings writes are forbidden"
    if profile is not None:
        pen = profile.pen
        if (pen.get("forbid_servo_commands") or pen.get("type") == "z_stepper") and re.search(r"M0?[345](?!\d)", up):
            return "spindle/servo command on a Z-lift machine"
        if profile.forbid_homing and re.match(r"^G28(\D|$)", up):
            return "G28 homing is forbidden for this machine"
    return None


class GrblStreamer:
    def __init__(self, port, profile=None, *, handshake_regex: str | None = None,
                 handshake_timeout: float | None = None, line_timeout: float = 30.0,
                 idle_timeout: float = 120.0, poll_interval: float = 0.05,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 require_idle: bool | None = None):
        self.port = port
        self.profile = profile
        conn = profile.connection if profile is not None else {}
        self.handshake_regex = re.compile(handshake_regex or conn.get("handshake_wait_regex", r"Grbl\s+1\."))
        self.handshake_timeout = handshake_timeout if handshake_timeout is not None else float(conn.get("handshake_timeout_sec", 6.0))
        self.require_idle = conn.get("require_idle_query_before_start", True) if require_idle is None else require_idle
        self.line_timeout = line_timeout
        self.idle_timeout = idle_timeout
        self.poll_interval = poll_interval
        self.clock = clock
        self.sleep = sleep
        self.report = StreamReport()

    # ------------------------------------------------------------------ io
    def _readline(self) -> str:
        raw = self.port.readline()
        if not raw:
            return ""
        line = raw.decode("utf-8", "replace").strip()
        if line:
            self.report.log.append("<< " + line)
        return line

    def _write(self, text: str) -> None:
        self.report.log.append(">> " + text.strip())
        self.port.write(text.encode("ascii"))

    def _wait_for(self, predicate, timeout: float, what: str) -> str:
        deadline = self.clock() + timeout
        while self.clock() < deadline:
            line = self._readline()
            if line and predicate(line):
                return line
            if not line:
                self.sleep(self.poll_interval)
        raise StreamError(f"timeout waiting for {what}", self.report)

    # ------------------------------------------------------------ handshake
    def handshake(self) -> str:
        deadline = self.clock() + self.handshake_timeout
        silent_probe_at = self.clock() + min(0.6, self.handshake_timeout)
        saw_boot_output = False
        banner_seen = False
        while self.clock() < deadline:
            line = self._readline()
            if line:
                saw_boot_output = True
                if self.handshake_regex.search(line):
                    banner_seen = True
                    break
            else:
                if not saw_boot_output and self.clock() >= silent_probe_at:
                    # Board was already booted and did not reset on open (e.g. ESP32 with DTR/RTS low);
                    # verify it is live GRBL via realtime '?' status report without wiping WCO/G92 zero.
                    break
                self.sleep(self.poll_interval)
        if not banner_seen and saw_boot_output:
            self.report.status = "timeout"
            raise HandshakeError("handshake failed: timeout waiting for GRBL welcome banner", self.report)
        try:
            state = self.query_state()
        except StreamError as exc:
            self.report.status = "timeout"
            raise HandshakeError(f"handshake failed: {exc}", self.report) from None
        if self.require_idle and not state.startswith("Idle"):
            self.report.status = "refused"
            raise HandshakeError(f"controller is not Idle before start (state={state}); refusing to stream",
                                 self.report)
        return state

    def query_state(self) -> str:
        self._write("?")
        line = self._wait_for(lambda ln: ln.startswith("<"), 3.0, "status report")
        return line[1:].split("|", 1)[0].rstrip(">")

    # --------------------------------------------------------------- stream
    def _abort(self, status: str, message: str) -> None:
        self.report.status = status
        self.report.error = message
        if status in ("error", "timeout") and self.profile is not None:
            try:
                if status == "timeout":
                    self.port.write(b"!")
                from .gcode.backends import backend_for

                for cmd in backend_for(self.profile).pen_up():
                    self._write(cmd + "\n")
                    self._wait_for(lambda ln: ln == "ok" or ln.startswith("error") or ln.startswith("ALARM"),
                                   5.0, "pen-up ack")
                self.report.pen_lifted_on_abort = True
            except Exception:  # noqa: BLE001 - best effort, already aborting
                self.report.pen_lifted_on_abort = False
        raise StreamError(message, self.report)

    def stream(self, lines: Iterable[str], skip_handshake: bool = False) -> StreamReport:
        t0 = self.clock()
        program = []
        for raw in lines:
            line = strip_comment(raw)
            if not line:
                self.report.skipped_comments += 1
                continue
            reason = check_forbidden(line, self.profile)
            if reason:
                self.report.status = "refused"
                raise ForbiddenCommandError(f"refusing to stream '{line}': {reason}", self.report)
            program.append(line)
        if not skip_handshake:
            self.handshake()
        for line in program:
            self._write(line + "\n")
            self.report.sent += 1
            deadline = self.clock() + self.line_timeout
            while True:
                if self.clock() >= deadline:
                    self._abort("timeout", f"no 'ok' for line {self.report.sent}: {line}")
                resp = self._readline()
                if not resp:
                    self.sleep(self.poll_interval)
                    continue
                if resp == "ok":
                    self.report.acked += 1
                    break
                if resp.startswith("error"):
                    self._abort("error", f"controller replied {resp} to line {self.report.sent}: {line}")
                if resp.startswith("ALARM"):
                    self._abort("alarm", f"controller raised {resp} at line {self.report.sent}: {line}")
                if self.handshake_regex.search(resp) or resp.startswith("Grbl"):
                    self._abort("reset", f"unexpected controller reset at line {self.report.sent}")
                # status reports, [MSG:..], [GC:..] -> ignore and keep waiting
        # wait for motion to finish
        deadline = self.clock() + self.idle_timeout
        while True:
            state = self.query_state()
            if state.startswith("Idle"):
                break
            if state.startswith("Alarm"):
                self._abort("alarm", "controller entered ALARM while finishing")
            if self.clock() >= deadline:
                self._abort("timeout", "controller never returned to Idle")
            self.sleep(max(self.poll_interval, 0.2))
        self.report.final_state = state
        self.report.status = "ok"
        self.report.elapsed_s = round(self.clock() - t0, 3)
        return self.report


def open_real_port(port_name: str, profile, i_understand: bool = False):
    """Open a *real* serial port. Requires an explicit port and confirmation flag."""
    if not i_understand:
        raise PermissionError("refusing to open a real serial port without explicit confirmation "
                              "(remove the pen for dry runs, keep a hand on the power switch)")
    if not port_name:
        raise ValueError("an explicit port name (e.g. COM3) is required")
    try:
        import serial  # type: ignore
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise RuntimeError("pyserial is not installed: pip install pyserial") from exc
    conn = profile.connection
    ser = serial.Serial()
    ser.port = port_name
    ser.baudrate = int(conn.get("baud_rate", 115200))
    ser.bytesize = int(conn.get("bytesize", 8))
    ser.parity = conn.get("parity", "N")
    ser.stopbits = int(conn.get("stopbits", 1))
    ser.timeout = 0.1
    if not conn.get("dtr_reset_expected", False):
        # Keep DTR/RTS de-asserted before open so ESP32/CH340 boards do not involuntarily reboot
        # or lose a manually positioned work origin.
        ser.dtr = False
        ser.rts = False
    ser.open()
    return ser
