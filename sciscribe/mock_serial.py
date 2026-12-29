"""A pyserial-compatible fake GRBL controller (Grbl_Esp32 / BtWriter flavour).

Used by the test-suite and by ``sciscribe send --mock`` so that the whole
pipeline can be exercised without hardware.  Fault injection covers every
abort path of :mod:`sciscribe.serial_sender`:

* ``error_at``  - answer ``error:<code>`` to the n-th G-code line;
* ``alarm_at``  - raise ``ALARM:<code>`` instead of ``ok`` on the n-th line;
* ``reset_at``  - simulate an unexpected controller reset (banner re-sent);
* ``silent_at`` - stop answering (timeout path);
* ``no_banner`` - never print the welcome banner (handshake timeout);
* ``start_state`` - e.g. ``"Alarm"`` to test the pre-start idle check.
"""
from __future__ import annotations

import re
from collections import deque

ESP32_BOOT = [
    "ets Jun  8 2016 00:22:57",
    "rst:0x1 (POWERON_RESET),boot:0x13 (SPI_FAST_FLASH_BOOT)",
    "configsip: 0, SPIWP:0xee",
    "mode:DIO, clock div:1",
    "load:0x3fff0018,len:4",
    "entry 0x400806a8",
    "[MSG:Grbl_ESP32 Ver 1.3a Date 20220414]",
    "[MSG:Compiled with ESP32 SDK:v3.2.3-14-gd3e562907]",
    "[MSG:Using machine:BtWriter]",
    "[MSG:Axis count 3]",
    "[MSG:Bluetooth Started with BtWriter]",
]
BANNER = "Grbl 1.1h ['$' for help]"
_WORD = re.compile(r"([A-Z])\s*(-?\d+(?:\.\d+)?)")


class MockGrblSerial:
    def __init__(self, port: str = "MOCK", baudrate: int = 115200, timeout: float = 0.0, *,
                 boot_lines=None, banner: str = BANNER, no_banner: bool = False,
                 error_at: int | None = None, error_code: int = 20,
                 alarm_at: int | None = None, alarm_code: int = 1,
                 reset_at: int | None = None, silent_at: int | None = None,
                 start_state: str = "Idle", busy_polls: int = 1, homing_enabled: bool = False):
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self.is_open = True
        self.banner = banner
        self.no_banner = no_banner
        self.error_at, self.error_code = error_at, error_code
        self.alarm_at, self.alarm_code = alarm_at, alarm_code
        self.reset_at = reset_at
        self.silent_at = silent_at
        self.busy_polls = busy_polls
        self.homing_enabled = homing_enabled
        self.state = start_state
        self.pos = [0.0, 0.0, 0.0]
        self.received: list[str] = []
        self.realtime: list[str] = []
        self.line_count = 0
        self._busy = 0
        self._silent = False
        self._out: deque[bytes] = deque()
        self._inbuf = b""
        self.resets = 0
        self.motion_log: list[tuple[str, float, float, float]] = []
        self._boot(boot_lines if boot_lines is not None else ESP32_BOOT)

    # ---------------------------------------------------------------- pyserial API
    def _emit(self, line: str) -> None:
        self._out.append((line + "\r\n").encode("utf-8"))

    def _boot(self, boot_lines) -> None:
        for ln in boot_lines:
            self._emit(ln)
        if not self.no_banner:
            self._emit(self.banner)

    @property
    def in_waiting(self) -> int:
        return sum(len(b) for b in self._out)

    def readline(self) -> bytes:
        if self._out:
            return self._out.popleft()
        return b""

    def read(self, n: int = 1) -> bytes:
        return self.readline()[:n]

    def reset_input_buffer(self) -> None:
        self._out.clear()

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self.is_open = False

    def write(self, data: bytes) -> int:
        if not self.is_open:
            raise IOError("port closed")
        for byte in data:
            ch = bytes([byte])
            if ch == b"?":
                self.realtime.append("?")
                self._status()
            elif ch == b"!":
                self.realtime.append("!")
                self.state = "Hold:0"
            elif ch == b"~":
                self.realtime.append("~")
                if self.state.startswith("Hold"):
                    self.state = "Idle"
            elif ch == b"\x18":
                self.realtime.append("^X")
                self._soft_reset()
            elif ch in (b"\n", b"\r"):
                if self._inbuf:
                    self._line(self._inbuf.decode("utf-8", "replace"))
                    self._inbuf = b""
            else:
                self._inbuf += ch
        return len(data)

    # ---------------------------------------------------------------- behaviour
    def _soft_reset(self) -> None:
        self.resets += 1
        self.state = "Alarm" if self.state.startswith("Alarm") else "Idle"
        self._busy = 0
        self._boot([])

    def _status(self) -> None:
        if self._silent:
            return
        st = self.state
        if self._busy > 0 and st == "Idle":
            st = "Run"
            self._busy -= 1
        x, y, z = self.pos
        self._emit(f"<{st}|MPos:{x:.3f},{y:.3f},{z:.3f}|FS:0,0|Pn:XY|WCO:0.000,0.000,0.000>")

    def _line(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        self.received.append(line)
        if self._silent:
            return
        if line.startswith("$"):
            self._system(line)
            return
        self.line_count += 1
        n = self.line_count
        if self.silent_at is not None and n >= self.silent_at:
            self._silent = True
            return
        if self.reset_at is not None and n == self.reset_at:
            self.resets += 1
            self.state = "Idle"
            self._boot(ESP32_BOOT[:2])
            return
        if self.alarm_at is not None and n == self.alarm_at:
            self.state = "Alarm"
            self._emit(f"ALARM:{self.alarm_code}")
            return
        if self.state.startswith("Alarm"):
            self._emit("error:9")  # G-code locked out during alarm
            return
        if self.error_at is not None and n == self.error_at:
            self._emit(f"error:{self.error_code}")
            return
        words = dict((k, float(v)) for k, v in _WORD.findall(line.upper().split(";")[0]))
        moved = False
        for i, ax in enumerate("XYZ"):
            if ax in words:
                self.pos[i] = words[ax]
                moved = True
        if moved:
            kind = "G0" if line.upper().startswith("G0 ") or line.upper() == "G0" else "G1"
            self.motion_log.append((kind, *self.pos))
            self._busy = self.busy_polls
        self._emit("ok")

    def _system(self, line: str) -> None:
        up = line.upper()
        if up == "$H":
            self._emit("error:5" if not self.homing_enabled else "ok")  # homing not enabled
        elif up == "$X":
            if self.state.startswith("Alarm"):
                self.state = "Idle"
                self._emit("[MSG:Caution: Unlocked]")
            self._emit("ok")
        elif up in ("$G",):
            self._emit("[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0]")
            self._emit("ok")
        else:
            self._emit("ok")
