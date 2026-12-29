"""Single-owner serial daemon v0.2 with hardened state machine and preemptive feed-hold (!).

Hardening upgrades (fixing ALL P0 serial bugs audited by GPT-6.3-Astra xhigh):
1. Per-job irreversible cancel_event: ESTOP + immediate reset_estop CANNOT resume an old run;
   reset_estop is refused while worker is still tearing down an active run.
2. Strict GRBL status parsing (<Idle|MPos:x,y,z|...|WCO:wx,wy,wz>):
   - Pre-run probe MUST confirm Idle, expected WCO, and start pos near (0,0,z_up) — empty
     or non-Idle or offset WCO refuses with 0 motion lines sent.
   - Post-run probe MUST confirm valid Idle and end pos near (0,0,z_up) — persistent Alarm
     or timeout latches ESTOP and NEVER returns ok=True!
3. Non-blocking / 15 ms-sliced serial read with incremental line buffer, zero blocking flush(),
   bounded write timeout, and honest reporting of estop_wire_delivered.
4. Top-level try/except/finally around worker loop: uncaught OSError/RuntimeError NEVER kills
   the worker thread or leaves callers hung in RUNNING; worker health check & job deadline.
5. Re-verifies CompiledBatch integrity hash + lints G-code right before wire transmission.
6. Explicit separation of reserve_run() -> execute_reserved_run() so invalid/replayed tokens
   are rejected BEFORE touching disk or camera files.

Note: GRBL '!' is controller feed-hold (motion pause), NOT a substitute for physical power-off E-stop.
"""
from __future__ import annotations

import math
import queue
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Protocol

from .safety import ArmAuthorization, CompiledBatch, MachineEnvelope, PenProfile, SafetyError


class TransportError(RuntimeError):
    """Raised on serial disconnect or read/write timeout."""


@dataclass(frozen=True)
class GrblStatus:
    state: str
    substate: str | None
    full_state: str
    mpos: tuple[float, float, float] | None
    wco: tuple[float, float, float] | None
    raw: str


_STATUS_RE = re.compile(r"^<([^|>]+)(.*?)>$")
_MPOS_FULL_RE = re.compile(r"^MPos:(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)$")
_WCO_FULL_RE = re.compile(r"^WCO:(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)$")


def parse_grbl_status(line: str) -> GrblStatus | None:
    """Parse GRBL real-time '?' status line by '|' fields with exact match & duplicate-field rejection (P0-2)."""
    text = (line or "").strip()
    m = _STATUS_RE.match(text)
    if not m:
        return None
    full_state = m.group(1).strip()
    if ":" in full_state:
        state, substate = full_state.split(":", 1)
        state, substate = state.strip(), substate.strip()
    else:
        state, substate = full_state, None
    body = m.group(2)
    mpos = None
    wco = None
    mpos_seen = 0
    wco_seen = 0
    for field in body.split("|"):
        f = field.strip()
        if not f:
            continue
        if f.startswith("MPos:"):
            mpos_seen += 1
            if mpos_seen > 1:
                return None  # duplicate MPos field rejected!
            mm = _MPOS_FULL_RE.match(f)
            if not mm:
                return None  # trailing garbage / corrupt MPos rejected!
            vals = (float(mm.group(1)), float(mm.group(2)), float(mm.group(3)))
            if not all(math.isfinite(v) for v in vals):
                return None
            mpos = vals
        elif f.startswith("WCO:"):
            wco_seen += 1
            if wco_seen > 1:
                return None  # duplicate / contradictory WCO field rejected!
            mw = _WCO_FULL_RE.match(f)
            if not mw:
                return None  # trailing garbage / corrupt WCO rejected!
            vals = (float(mw.group(1)), float(mw.group(2)), float(mw.group(3)))
            if not all(math.isfinite(v) for v in vals):
                return None
            wco = vals
    return GrblStatus(state=state, substate=substate, full_state=full_state, mpos=mpos, wco=wco, raw=text)


class SerialTransport(Protocol):
    name: str
    is_mock: bool

    def open(self) -> None: ...
    def close(self) -> None: ...
    def write_raw(self, data: bytes) -> int: ...
    def readline(self, timeout_s: float) -> str: ...


class MockGrblTransport:
    """Deterministic in-memory GRBL-ESP32 simulator with full fault-injection hooks."""

    is_mock = True

    def __init__(
        self,
        *,
        line_delay_s: float = 0.001,
        stall_on_line: int | None = None,
        disconnect_on_line: int | None = None,
        open_error: Exception | None = None,
        pre_probe_override: str | None = None,
        post_probe_override: str | None = None,
        initial_pos: tuple[float, float, float] = (0.0, 0.0, 0.0),
        wco: tuple[float, float, float] = (0.0, 0.0, 0.0),
    ):
        self.name = "MockGrbl(BtWriter)"
        self.line_delay_s = line_delay_s
        self.stall_on_line = stall_on_line
        self.disconnect_on_line = disconnect_on_line
        self.open_error = open_error
        self.pre_probe_override = pre_probe_override
        self.post_probe_override = post_probe_override
        self._opened = False
        self._resp_q: queue.Queue[str] = queue.Queue()
        self.sent_lines: list[str] = []
        self.raw_writes: list[bytes] = []
        self.pos = [float(initial_pos[0]), float(initial_pos[1]), float(initial_pos[2])]
        self.wco = [float(wco[0]), float(wco[1]), float(wco[2])]
        self.state = "Idle"
        self._cmd_count = 0

    def open(self) -> None:
        if self.open_error is not None:
            raise self.open_error
        self._opened = True
        if self.state != "Alarm":
            self.state = "Idle"

    def close(self) -> None:
        self._opened = False

    def write_raw(self, data: bytes) -> int:
        if not self._opened:
            raise TransportError("mock port is not open")
        self.raw_writes.append(data)
        if data == b"!":
            self.state = "Hold:0"
            return len(data)
        if data == b"?":
            if self._cmd_count == 0 and self.pre_probe_override is not None:
                if self.pre_probe_override:
                    self._resp_q.put(self.pre_probe_override)
                return len(data)
            if self._cmd_count > 0 and self.post_probe_override is not None:
                if self.post_probe_override:
                    self._resp_q.put(self.post_probe_override)
                return len(data)
            x, y, z = self.pos
            wx, wy, wz = self.wco
            self._resp_q.put(
                f"<{self.state}|MPos:{x:.3f},{y:.3f},{z:.3f}|FS:0,0|Pn:XY|WCO:{wx:.3f},{wy:.3f},{wz:.3f}>"
            )
            return len(data)
        text = data.decode("ascii", errors="replace").strip()
        if not text:
            return len(data)
        self._cmd_count += 1
        self.sent_lines.append(text)
        if self.disconnect_on_line is not None and self._cmd_count >= self.disconnect_on_line:
            self._opened = False
            raise TransportError("simulated USB serial disconnect")
        if self.stall_on_line is not None and self._cmd_count >= self.stall_on_line:
            return len(data)
        mx = re.search(r"X(-?\d+(?:\.\d+)?)", text)
        my = re.search(r"Y(-?\d+(?:\.\d+)?)", text)
        mz = re.search(r"Z(-?\d+(?:\.\d+)?)", text)
        if mx:
            self.pos[0] = float(mx.group(1))
        if my:
            self.pos[1] = float(my.group(1))
        if mz:
            self.pos[2] = float(mz.group(1))
        if self.line_delay_s > 0:
            time.sleep(self.line_delay_s)
        self._resp_q.put("ok")
        return len(data)

    def readline(self, timeout_s: float) -> str:
        if not self._opened:
            raise TransportError("mock port closed")
        try:
            return self._resp_q.get(timeout=min(timeout_s, 0.02))
        except queue.Empty:
            return ""


class RealGrblTransport:
    """Real pyserial GRBL-ESP32 transport: DTR=False, RTS=False, 15ms sliced non-blocking read."""

    is_mock = False

    def __init__(self, port: str, baudrate: int = 115200):
        self.port = port
        self.baudrate = baudrate
        self.name = f"RealGrbl({port}@{baudrate})"
        self._ser = None
        self._rx_buf = bytearray()

    def open(self) -> None:
        import serial  # type: ignore

        ser = serial.Serial()
        ser.port = self.port
        ser.baudrate = self.baudrate
        ser.timeout = 0.015  # 15 ms max slice so ESTOP preempts rapidly
        ser.write_timeout = 0.5
        # Prevent ESP32 auto-reset & WCO loss on port open!
        ser.dtr = False
        ser.rts = False
        ser.open()
        self._ser = ser
        self._rx_buf.clear()
        time.sleep(0.12)
        ser.reset_input_buffer()

    def close(self) -> None:
        self._rx_buf.clear()
        if self._ser is not None:
            try:
                self._ser.close()
            finally:
                self._ser = None

    def write_raw(self, data: bytes) -> int:
        if self._ser is None or not self._ser.is_open:
            raise TransportError(f"serial port {self.port} not open")
        try:
            # Drop blocking per-line flush() so ESTOP is never stuck behind output drain; verify byte count!
            written = self._ser.write(data)
            n = int(written) if written is not None else 0
            if n < len(data):
                raise TransportError(f"short serial write ({n}/{len(data)} bytes)")
            return n
        except TransportError:
            raise
        except Exception as exc:
            raise TransportError(f"serial write failed: {exc}") from exc

    def readline(self, timeout_s: float) -> str:
        if self._ser is None or not self._ser.is_open:
            raise TransportError(f"serial port {self.port} not open")
        deadline = time.monotonic() + timeout_s
        while True:
            nl = self._rx_buf.find(b"\n")
            if nl != -1:
                line = bytes(self._rx_buf[:nl]).decode("ascii", errors="replace").strip()
                del self._rx_buf[:nl + 1]
                if line:
                    return line
            if time.monotonic() >= deadline:
                return ""
            try:
                waiting = getattr(self._ser, "in_waiting", 0)
                chunk = self._ser.read(waiting if waiting > 0 else 1)
            except Exception as exc:
                raise TransportError(f"serial read failed: {exc}") from exc
            if chunk:
                self._rx_buf.extend(chunk)


@dataclass
class RunResult:
    ok: bool
    state: str
    sent_lines: int
    total_lines: int
    duration_s: float
    final_status: str = ""
    error: str = ""
    estop_requested: bool = False
    estop_wire_delivered: bool = False
    controller_hold_confirmed: bool = False


class SerialDaemon:
    """Single serial-owner background thread with per-job cancel, latched ESTOP, and strict probes."""

    def __init__(
        self,
        transport: SerialTransport,
        env: MachineEnvelope,
        *,
        ack_timeout_s: float = 10.0,
        poll_slice_s: float = 0.015,
        idle_wait_s: float = 4.0,
        job_timeout_s: float = 300.0,
    ):
        self.transport = transport
        self.env = env
        self.ack_timeout_s = ack_timeout_s
        self.poll_slice_s = poll_slice_s
        self.idle_wait_s = idle_wait_s
        self.job_timeout_s = job_timeout_s

        self._lock = threading.Lock()
        self._state = "IDLE"  # IDLE | ARMED | RUNNING | ESTOP
        self._estop_reason = ""
        self._estop_wire_delivered = False
        self._controller_hold_confirmed = False
        self._arm: ArmAuthorization | None = None
        self._arm_expired_job_id: str | None = None
        self._arm_revoked_job_id: str | None = None
        self._verification_epoch: int = 0
        self._active_pen_id: str = "pen_1_black"
        self._pen_swap_state: str = "READY"  # READY | WAIT_PEN_SWAP
        self._current_job_id: str | None = None
        self._active_cancel: threading.Event | None = None
        self._worker_busy = False
        self._progress = {"sent": 0, "total": 0}
        self._last_probe = ""
        self._last_parsed_probe: GrblStatus | None = None
        self._estop_event = threading.Event()
        self._stop_event = threading.Event()
        self._cmd_q: queue.Queue[tuple[str, Any, threading.Event, dict[str, Any]]] = queue.Queue()

        self._thread = threading.Thread(target=self._worker_loop, name="sciscribe-serial-daemon", daemon=True)
        self._thread.start()

    def shutdown(self) -> None:
        self._stop_event.set()
        self._estop_event.set()
        with self._lock:
            if self._active_cancel is not None:
                self._active_cancel.set()
        self._thread.join(timeout=2.0)

    def is_worker_alive(self) -> bool:
        return self._thread.is_alive()

    def can_update_envelope(self) -> tuple[bool, str]:
        with self._lock:
            self._expire_arm_locked()
            if self._state in ("RUNNING", "ARMED") or self._worker_busy:
                return False, f"cannot update machine envelope while state is {self._state}"
            return True, "ok"

    def update_envelope_atomic(self, new_env_or_builder: Any, persist_fn=None) -> Any:
        """Hold daemon lock across load, merge, validate, disk save, and live update so concurrent PUTs cannot split state!"""
        with self._lock:
            self._expire_arm_locked()
            if self._state in ("RUNNING", "ARMED") or self._worker_busy:
                raise SafetyError(f"cannot update machine envelope while state is {self._state}")
            new_env = new_env_or_builder() if callable(new_env_or_builder) else new_env_or_builder
            if not self.transport.is_mock:
                changed_critical = (
                    new_env.z_up_mm != self.env.z_up_mm
                    or new_env.z_max_mm != self.env.z_max_mm
                    or new_env.wco_expected_mm != self.env.wco_expected_mm
                    or new_env.x_min_mm != self.env.x_min_mm
                    or new_env.x_max_mm != self.env.x_max_mm
                    or new_env.y_min_mm != self.env.y_min_mm
                    or new_env.y_max_mm != self.env.y_max_mm
                )
                if changed_critical:
                    self._verification_epoch += 1
                    new_env = new_env.with_verified(origin=False, z_ref=False, transform=False)
                else:
                    new_env = new_env.with_verified(
                        origin=self.env.origin_verified,
                        z_ref=self.env.z_ref_verified,
                        transform=self.env.transform_verified,
                    )
            saved = persist_fn() if callable(persist_fn) else None
            self.env = new_env
            return saved

    def update_envelope(self, new_env: MachineEnvelope) -> None:
        self.update_envelope_atomic(new_env, persist_fn=None)

    def confirm_startup_verified(
        self,
        *,
        origin_confirmed: bool = False,
        z_ref_confirmed: bool = False,
        transform_confirmed: bool = False,
    ) -> dict[str, Any]:
        """Verify real hardware origin via live '?' probe with monotonic verification_epoch anti-race guard (P0-1)."""
        if not (isinstance(origin_confirmed, bool) and isinstance(z_ref_confirmed, bool) and isinstance(transform_confirmed, bool)):
            raise SafetyError("verification flags must be explicit booleans")
        if not (origin_confirmed and z_ref_confirmed and transform_confirmed):
            raise SafetyError(
                "startup verification requires explicit origin_confirmed=true, z_ref_confirmed=true, "
                "and transform_confirmed=true after physical checks"
            )
        with self._lock:
            if self._state != "IDLE" or self._worker_busy:
                raise SafetyError(f"cannot verify startup while state is {self._state}")
            epoch_before = self._verification_epoch
            env_before = self.env

        probe_line = self.probe_for_wco_sync(timeout_s=3.0)
        parsed = parse_grbl_status(probe_line)
        if parsed is None:
            raise SafetyError(f"startup verification failed: unparseable GRBL probe {probe_line!r}")
        err = self._validate_grbl_position(parsed, is_start=True, require_wco=True)
        if err:
            raise SafetyError(f"startup verification failed: {err}")

        with self._lock:
            if (self._verification_epoch != epoch_before
                    or self._state != "IDLE"
                    or self._estop_event.is_set()
                    or self.env != env_before):
                raise SafetyError(
                    "startup verification superseded by concurrent ESTOP or config change; re-verify after recovery"
                )
            self.env = self.env.with_verified(
                origin=True,
                z_ref=True,
                transform=True,
            )
            return {
                "verified": True,
                "verification_epoch": self._verification_epoch,
                "probe": probe_line,
                "mpos": parsed.mpos,
                "wco": parsed.wco,
                "envelope_verified": {
                    "origin": self.env.origin_verified,
                    "z_ref": self.env.z_ref_verified,
                    "transform": self.env.transform_verified,
                },
            }

    def _expire_arm_locked(self) -> str | None:
        if self._state == "ARMED" and self._arm is not None:
            if self._arm.consumed or time.monotonic() > self._arm.expires_at:
                jid = self._arm.job_id
                self._arm = None
                self._state = "IDLE"
                self._arm_expired_job_id = jid
                return jid
        return None

    def pop_expired_arm_job_id(self) -> str | None:
        with self._lock:
            self._expire_arm_locked()
            jid = self._arm_expired_job_id
            self._arm_expired_job_id = None
            return jid

    def status(self, *, compact: bool = False) -> dict[str, Any]:
        with self._lock:
            self._expire_arm_locked()
            arm_info = None
            if self._arm is not None:
                rem = max(0.0, self._arm.expires_at - time.monotonic())
                arm_info = {
                    "job_id": self._arm.job_id,
                    "consumed": self._arm.consumed,
                    "remaining_s": round(rem, 1),
                }
            data: dict[str, Any] = {
                "state": self._state,
                "transport": self.transport.name,
                "is_mock": self.transport.is_mock,
                "worker_alive": self._thread.is_alive(),
                "worker_busy": self._worker_busy,
                "estop_reason": self._estop_reason,
                "estop_wire_delivered": self._estop_wire_delivered,
                "controller_hold_confirmed": self._controller_hold_confirmed,
                "current_job_id": self._current_job_id,
                "progress": dict(self._progress),
                "last_probe": self._last_probe,
                "active_pen_id": self._active_pen_id,
                "pen_swap_state": self._pen_swap_state,
                "verification_epoch": self._verification_epoch,
                "verified": {
                    "origin": self.env.origin_verified,
                    "z_ref": self.env.z_ref_verified,
                    "transform": self.env.transform_verified,
                },
                "arm": arm_info,
            }
            if not compact:
                data["envelope"] = self.env.to_dict()
            return data

    def arm(self, auth: ArmAuthorization) -> dict[str, Any]:
        if not self.is_worker_alive():
            raise SafetyError("serial daemon worker thread is dead; restart server")
        with self._lock:
            self._expire_arm_locked()
            if self._state == "ESTOP":
                raise SafetyError(f"machine is in latched ESTOP ({self._estop_reason}); explicit reset required")
            if self._state == "RUNNING" or self._worker_busy:
                raise SafetyError("machine is currently RUNNING")
            if self._pen_swap_state == "WAIT_PEN_SWAP":
                raise SafetyError("machine is waiting for manual pen swap confirmation; call confirm-swap before arming")
            revoked_job_id = None
            if self._arm is not None and not self._arm.consumed and self._arm.job_id != auth.job_id:
                self._arm.consumed = True
                revoked_job_id = self._arm.job_id
            self._arm = auth
            self._state = "ARMED"
            return {
                "armed": True,
                "job_id": auth.job_id,
                "token": auth.token,
                "revoked_job_id": revoked_job_id,
            }

    def pop_revoked_arm_job_id(self) -> str | None:
        with self._lock:
            jid = self._arm_revoked_job_id
            self._arm_revoked_job_id = None
            return jid

    @property
    def verification_epoch(self) -> int:
        with self._lock:
            return self._verification_epoch

    @property
    def active_pen_id(self) -> str:
        with self._lock:
            return self._active_pen_id

    @property
    def pen_swap_state(self) -> str:
        with self._lock:
            return self._pen_swap_state

    def park_for_pen_swap(self, target_pen_id: str | None = None) -> dict[str, Any]:
        """Safely verify lifted park position and enter WAIT_PEN_SWAP; revokes any active arm & bumps epoch!"""
        with self._lock:
            self._expire_arm_locked()
            if self._state == "ESTOP":
                raise SafetyError(f"cannot enter pen swap while in ESTOP ({self._estop_reason})")
            if self._state == "RUNNING" or self._worker_busy:
                raise SafetyError("cannot enter pen swap while machine is RUNNING")
            revoked = None
            if self._arm is not None and not self._arm.consumed:
                self._arm.consumed = True
                revoked = self._arm.job_id
                self._arm_revoked_job_id = revoked
                self._arm = None
                self._state = "IDLE"
            self._verification_epoch += 1
            epoch = self._verification_epoch

        # Probe live GRBL position (NEVER sends blind $H!) to confirm Idle + lifted Z at park (0,0)
        probe_line = self.probe_for_wco_sync(timeout_s=3.0) if not self.transport.is_mock else self.probe_sync()
        parsed = parse_grbl_status(probe_line)
        if parsed is None:
            raise SafetyError(f"pen swap park check failed: unparseable GRBL probe {probe_line!r}")
        err = self._validate_grbl_position(parsed, is_start=True, require_wco=(not self.transport.is_mock))
        if err:
            raise SafetyError(f"pen swap park check failed: {err}")

        with self._lock:
            self._pen_swap_state = "WAIT_PEN_SWAP"
            return {
                "parked": True,
                "pen_swap_state": self._pen_swap_state,
                "previous_pen_id": self._active_pen_id,
                "target_pen_id": target_pen_id,
                "revoked_job_id": revoked,
                "verification_epoch": epoch,
                "probe": probe_line,
                "mpos": parsed.mpos,
                "note": "机器已确认抬笔静止于安全换笔位（不发 $H），请在不拆纸的前提下更换笔具，换好后调用 confirm-swap。",
            }

    def confirm_pen_changed(
        self,
        active_pen_id: str,
        *,
        pen_mounted_confirmed: bool = False,
        z_rechecked_confirmed: bool = False,
    ) -> dict[str, Any]:
        """Confirm manual pen swap completed; bumps verification_epoch & revokes prior authorization."""
        if not (isinstance(pen_mounted_confirmed, bool) and isinstance(z_rechecked_confirmed, bool)):
            raise SafetyError("pen_mounted_confirmed and z_rechecked_confirmed must be explicit booleans")
        if not (pen_mounted_confirmed and z_rechecked_confirmed):
            raise SafetyError(
                "confirming pen swap requires explicit pen_mounted_confirmed=true and z_rechecked_confirmed=true"
            )
        pid = str(active_pen_id or "").strip()
        if not pid:
            raise SafetyError("active_pen_id is required")

        with self._lock:
            self._expire_arm_locked()
            if self._state == "ESTOP":
                raise SafetyError(f"cannot confirm pen swap while in ESTOP ({self._estop_reason})")
            if self._state == "RUNNING" or self._worker_busy:
                raise SafetyError("cannot confirm pen swap while machine is RUNNING")

        probe_line = self.probe_for_wco_sync(timeout_s=3.0) if not self.transport.is_mock else self.probe_sync()
        parsed = parse_grbl_status(probe_line)
        if parsed is None:
            raise SafetyError(f"post-swap probe failed: unparseable GRBL probe {probe_line!r}")
        err = self._validate_grbl_position(parsed, is_start=True, require_wco=(not self.transport.is_mock))
        if err:
            raise SafetyError(f"post-swap probe failed: {err}")

        with self._lock:
            revoked = None
            if self._arm is not None and not self._arm.consumed:
                self._arm.consumed = True
                revoked = self._arm.job_id
                self._arm_revoked_job_id = revoked
                self._arm = None
                self._state = "IDLE"
            self._verification_epoch += 1
            self._active_pen_id = pid
            self._pen_swap_state = "READY"
            return {
                "confirmed": True,
                "active_pen_id": self._active_pen_id,
                "pen_swap_state": self._pen_swap_state,
                "verification_epoch": self._verification_epoch,
                "revoked_job_id": revoked,
                "probe": probe_line,
            }

    def _invalidate_verification_locked(self) -> None:
        self._verification_epoch += 1
        if not self.transport.is_mock:
            self.env = self.env.with_verified(origin=False, z_ref=False, transform=False)

    def disarm(self) -> dict[str, Any]:
        """Explicitly revoke current ARMED state back to IDLE without triggering ESTOP."""
        with self._lock:
            self._expire_arm_locked()
            if self._state == "RUNNING" or self._worker_busy:
                raise SafetyError("cannot disarm while RUNNING; use ESTOP")
            revoked = None
            if self._arm is not None:
                revoked = self._arm.job_id
                self._arm.consumed = True
                self._arm = None
            if self._state == "ARMED":
                self._state = "IDLE"
            return {"disarmed": revoked is not None, "revoked_job_id": revoked, "state": self._state}

    def trigger_estop(self, reason: str = "operator requested ESTOP") -> dict[str, Any]:
        """Preempts active job via irreversible per-job cancel_event, flushes queue, latches ESTOP,
        and ALWAYS invalidates real-hardware verification across every state (IDLE/ARMED/pre-capture/RUNNING)!"""
        self._estop_event.set()
        with self._lock:
            self._state = "ESTOP"
            self._estop_reason = reason
            if self._active_cancel is not None:
                self._active_cancel.set()
            if self._arm is not None:
                self._arm_revoked_job_id = self._arm.job_id
                self._arm.consumed = True
                self._arm = None
            # P0-3 v0.4.1: ALWAYS invalidate real-hardware verification on ANY ESTOP entry!
            self._invalidate_verification_locked()
            busy = self._worker_busy
            wire_sent = self._estop_wire_delivered
            hold_ok = self._controller_hold_confirmed

        while True:
            try:
                _, _, done_ev, out = self._cmd_q.get_nowait()
                out["result"] = RunResult(False, "ESTOP", 0, 0, 0.0, error=reason, estop_requested=True)
                done_ev.set()
            except queue.Empty:
                break

        return {
            "estop": True,
            "state": "ESTOP",
            "reason": reason,
            "worker_stopping": busy,
            "estop_requested": True,
            "estop_wire_delivered": wire_sent,
            "controller_hold_confirmed": hold_ok,
            "note": "GRBL '!' is feed-hold (motion pause), not physical power cut; verify machine stopped before reset.",
        }

    def reset_estop(self) -> dict[str, Any]:
        """Explicit operator recovery — REFUSED while worker thread has not finished halting previous run!"""
        with self._lock:
            if self._worker_busy:
                raise SafetyError("cannot reset ESTOP while active serial run is still terminating; wait and retry")
            if self._state != "ESTOP":
                return {"state": self._state, "reset": False}
            self._estop_event.clear()
            self._state = "IDLE"
            self._estop_reason = ""
            self._estop_wire_delivered = False
            self._controller_hold_confirmed = False
            self._arm = None
            self._current_job_id = None
            return {"state": "IDLE", "reset": True}

    def probe_sync(self, timeout_s: float = 3.0) -> str:
        if not self.is_worker_alive():
            raise TransportError("serial daemon worker thread is dead")
        done = threading.Event()
        out: dict[str, Any] = {}
        self._cmd_q.put(("probe", None, done, out))
        if not done.wait(timeout=timeout_s):
            raise TransportError("probe timed out waiting for serial daemon")
        if "error" in out:
            raise TransportError(out["error"])
        return str(out.get("probe", ""))

    def probe_for_wco_sync(self, timeout_s: float = 3.5) -> str:
        """Poll GRBL up to 32 times (within 2.5s) to catch periodic 10-frame WCO report on real COM3."""
        if not self.is_worker_alive():
            raise TransportError("serial daemon worker thread is dead")
        done = threading.Event()
        out: dict[str, Any] = {}
        self._cmd_q.put(("probe_wco", None, done, out))
        if not done.wait(timeout=timeout_s):
            raise TransportError("WCO probe timed out waiting for serial daemon")
        if "error" in out:
            raise TransportError(out["error"])
        return str(out.get("probe", ""))

    def reserve_run(
        self,
        batch: CompiledBatch,
        arm_token: str,
        *,
        current_pen: PenProfile | None = None,
    ) -> threading.Event:
        """Atomically verify batch integrity + consume single-use arm token BEFORE pre-motion camera/files."""
        if not self.is_worker_alive():
            raise SafetyError("serial daemon worker thread is dead")
        with self._lock:
            expired_jid = self._expire_arm_locked()
            if self._state == "ESTOP":
                raise SafetyError(f"machine in latched ESTOP: {self._estop_reason}")
            if self._worker_busy or self._state == "RUNNING":
                raise SafetyError("machine is already RUNNING")
            if self._pen_swap_state == "WAIT_PEN_SWAP":
                raise SafetyError("machine is in WAIT_PEN_SWAP; confirm pen swap before executing")
            if self._state != "ARMED" or self._arm is None:
                if expired_jid == batch.job_id:
                    raise SafetyError("authorization expired (re-arm required)")
                raise SafetyError("machine is not ARMED; run /dry-run and /arm first")
            if arm_token != self._arm.token:
                raise SafetyError("invalid arm token")
            if batch.pen_profile_snapshot is not None:
                bound_pid = str(batch.pen_profile_snapshot.get("pen_id") or "")
                if bound_pid != self._active_pen_id:
                    raise SafetyError(
                        f"batch compiled for pen {bound_pid!r}, but active mounted pen is {self._active_pen_id!r}; "
                        "swap pen and confirm-swap before running"
                    )
            # Re-verify hash, envelope match, pen profile, epoch, and G-code safety right before consuming
            batch.verify_integrity(
                self.env,
                current_pen=current_pen,
                current_epoch=self._verification_epoch,
            )
            valid, msg = self._arm.is_valid(batch.job_id, batch.payload_hash)
            if not valid:
                self._state = "IDLE"
                self._arm_expired_job_id = self._arm.job_id
                self._arm = None
                raise SafetyError(msg)
            # Atomic single-use consumption!
            self._arm.consumed = True
            self._state = "RUNNING"
            self._current_job_id = batch.job_id
            self._progress = {"sent": 0, "total": len(batch.gcode_lines)}
            cancel_ev = threading.Event()
            self._active_cancel = cancel_ev
            return cancel_ev

    def abort_reserved_run(self, cancel_ev: threading.Event, reason: str = "") -> None:
        """Abort a reserved run cleanly BEFORE serial motion starts (0 lines sent)."""
        cancel_ev.set()
        with self._lock:
            if self._active_cancel is cancel_ev:
                self._active_cancel = None
            if self._state == "RUNNING":
                self._state = "IDLE"
                self._current_job_id = None
                self._progress = {"sent": 0, "total": 0}

    def _effective_job_timeout(self, batch: CompiledBatch) -> float:
        """Dynamic job deadline derived from compiled duration (P0-4: default 741-stroke report never times out!)."""
        est = float((batch.stats or {}).get("estimated_seconds", 60.0))
        return min(7200.0, max(self.job_timeout_s, est * 2.5 + 120.0))

    def execute_reserved_run(self, batch: CompiledBatch, cancel_ev: threading.Event) -> RunResult:
        """Dispatch a previously reserved batch onto the single serial-owner worker thread."""
        if cancel_ev.is_set() or self._estop_event.is_set():
            self.abort_reserved_run(cancel_ev)
            return RunResult(False, "ESTOP", 0, len(batch.gcode_lines), 0.0,
                             error="preempted before dispatch", estop_requested=True)
        timeout_s = self._effective_job_timeout(batch)
        done = threading.Event()
        out: dict[str, Any] = {}
        self._cmd_q.put(("run", (batch, cancel_ev, timeout_s), done, out))
        if not done.wait(timeout=timeout_s + 10.0):
            cancel_ev.set()
            self.trigger_estop("job execution deadline exceeded")
            return RunResult(False, "ESTOP", self._progress.get("sent", 0), len(batch.gcode_lines),
                             timeout_s, error="job execution deadline exceeded", estop_requested=True)
        return out["result"]

    def run_batch_sync(self, batch: CompiledBatch, arm_token: str) -> RunResult:
        """Convenience combined reserve + execute for direct callers/tests."""
        cancel_ev = self.reserve_run(batch, arm_token)
        return self.execute_reserved_run(batch, cancel_ev)

    # -------------------------------------------------------- serial owner loop
    def _send_estop_to_wire(self) -> tuple[bool, bool]:
        """Write bare '!' verifying actual written byte count and probe briefly for Hold confirmation."""
        wire_ok = False
        hold_ok = False
        try:
            written = self.transport.write_raw(b"!")
            if isinstance(written, int) and written >= 1:
                wire_ok = True
            elif written is None:
                # Backward-compatible guard: never assume True if transport returns 0/False
                wire_ok = False
        except Exception:
            wire_ok = False
        if wire_ok:
            try:
                self.transport.write_raw(b"?")
                resp = self.transport.readline(0.06)
                parsed = parse_grbl_status(resp)
                # P0-2 v0.4.1: ONLY Hold:0 confirms motion pause completed (Hold:1 is still decelerating!)
                if parsed is not None and parsed.full_state == "Hold:0":
                    hold_ok = True
            except Exception:
                pass
        with self._lock:
            if wire_ok:
                self._estop_wire_delivered = True
            if hold_ok:
                self._controller_hold_confirmed = True
        return wire_ok, hold_ok

    def _latch_estop(self, reason: str, *, wire_delivered: bool = False, hold_confirmed: bool = False) -> None:
        self._estop_event.set()
        with self._lock:
            self._state = "ESTOP"
            self._estop_reason = reason
            self._current_job_id = None
            if wire_delivered:
                self._estop_wire_delivered = True
            if hold_confirmed:
                self._controller_hold_confirmed = True
            if self._active_cancel is not None:
                self._active_cancel.set()
            self._invalidate_verification_locked()

    def _probe_until_wco(
        self,
        cancel_ev: threading.Event | None = None,
        *,
        max_attempts: int = 32,
        deadline_s: float = 2.5,
    ) -> tuple[str, GrblStatus | None]:
        """Real COM3 GRBL emits WCO every ~10 '?' frames; poll up to 32 attempts with 15ms ESTOP preemption."""
        deadline = time.monotonic() + deadline_s
        last_raw = ""
        last_parsed: GrblStatus | None = None
        for _ in range(max_attempts):
            if (cancel_ev is not None and cancel_ev.is_set()) or self._estop_event.is_set():
                return last_raw, None
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            last_raw = self._do_probe(cancel_ev, timeout_s=min(0.25, rem))
            last_parsed = parse_grbl_status(last_raw)
            if last_parsed is None:
                # Empty or corrupt WCO frame -> stop immediately if corrupt (non-empty unparseable)
                if last_raw:
                    return last_raw, None
                continue
            if last_parsed.mpos is not None and last_parsed.wco is not None:
                return last_raw, last_parsed
            # Short 8ms gap between queries (fast on real 6.87ms COM3 while checking ESTOP)
            time.sleep(0.008)
        return last_raw, last_parsed

    def _do_probe(self, cancel_ev: threading.Event | None = None, *, timeout_s: float = 0.6) -> str:
        """Send '?' and poll in 15ms slices, aborting immediately if ESTOP/cancel is asserted (P0-3 fix)."""
        if (cancel_ev is not None and cancel_ev.is_set()) or self._estop_event.is_set():
            return ""
        self.transport.write_raw(b"?")
        deadline = time.monotonic() + timeout_s
        line = ""
        while time.monotonic() < deadline:
            if (cancel_ev is not None and cancel_ev.is_set()) or self._estop_event.is_set():
                return ""
            resp = self.transport.readline(self.poll_slice_s)
            if resp:
                line = resp
                if resp.startswith("<") and resp.endswith(">"):
                    break
        parsed = parse_grbl_status(line)
        with self._lock:
            self._last_probe = line
            self._last_parsed_probe = parsed
        return line

    def _validate_grbl_position(self, parsed: GrblStatus, *, is_start: bool, require_wco: bool = True) -> str | None:
        if parsed.state != "Idle":
            return f"controller state is {parsed.state!r}, expected 'Idle'"
        if parsed.mpos is None:
            return f"probe missing MPos coordinates: {parsed.raw!r}"
        # P0-2 fix: missing WCO MUST be rejected before motion!
        if require_wco and parsed.wco is None:
            return f"probe missing WCO coordinates: {parsed.raw!r}"
        tol = self.env.start_pos_tolerance_mm if is_start else self.env.end_pos_tolerance_mm
        target = (0.0, 0.0, self.env.z_up_mm)
        dist = math.sqrt(sum((a - b) ** 2 for a, b in zip(parsed.mpos, target)))
        if dist > tol:
            return f"MPos={parsed.mpos} deviates {dist:.2f} mm from expected {target} (tol {tol} mm)"
        if parsed.wco is not None:
            # P0-2 v0.4.2: EXACT zero WCO (<= 1e-6 mm) so MPos = WPos + WCO can NEVER exceed Z_max/Y_max!
            wco_dist = math.sqrt(sum((a - b) ** 2 for a, b in zip(parsed.wco, self.env.wco_expected_mm)))
            if wco_dist > 1e-6:
                return (
                    f"non-zero WCO={parsed.wco} deviates {wco_dist:.4f} mm from exact zero {self.env.wco_expected_mm} "
                    "(MPos=WPos+WCO would penetrate hard limits)"
                )
        return None

    def _do_run(self, batch: CompiledBatch, cancel_ev: threading.Event, effective_timeout_s: float) -> RunResult:
        t0 = time.monotonic()
        exec_lines = [ln.split(";", 1)[0].strip() for ln in batch.gcode_lines]
        exec_lines = [ln for ln in exec_lines if ln]
        sent = 0
        wire_sent = False
        hold_ok = False

        with self._lock:
            self._worker_busy = True
            self._progress = {"sent": 0, "total": len(exec_lines)}

        opened = False
        try:
            if cancel_ev.is_set() or self._estop_event.is_set():
                return RunResult(False, "ESTOP", 0, len(exec_lines), round(time.monotonic() - t0, 3),
                                 error="preempted before port open", estop_requested=True)

            self.transport.open()
            opened = True

            # P0 #2 & COM3 10-frame WCO fix: poll up to 32 attempts (2.5s) to capture periodic WCO!
            pre_raw, pre_parsed = self._probe_until_wco(cancel_ev, max_attempts=32, deadline_s=2.5)
            if cancel_ev.is_set() or self._estop_event.is_set():
                wire_sent, hold_ok = self._send_estop_to_wire()
                self._latch_estop("preempted during pre-run probe", wire_delivered=wire_sent, hold_confirmed=hold_ok)
                return RunResult(False, "ESTOP", 0, len(exec_lines), round(time.monotonic() - t0, 3),
                                 error="preempted during pre-run probe", estop_requested=True,
                                 estop_wire_delivered=wire_sent, controller_hold_confirmed=hold_ok)

            if pre_parsed is None:
                self._latch_estop(f"pre-run probe missing/corrupt: {pre_raw!r}")
                return RunResult(False, "ESTOP", 0, len(exec_lines), round(time.monotonic() - t0, 3),
                                 final_status=pre_raw, error=f"invalid pre-run probe: {pre_raw!r}")
            pre_err = self._validate_grbl_position(pre_parsed, is_start=True, require_wco=True)
            if pre_err is not None:
                self._latch_estop(f"pre-run check rejected: {pre_err}")
                return RunResult(False, "ESTOP", 0, len(exec_lines), round(time.monotonic() - t0, 3),
                                 final_status=pre_raw, error=pre_err)

            job_deadline = t0 + effective_timeout_s
            for ln in exec_lines:
                if cancel_ev.is_set() or self._estop_event.is_set():
                    wire_sent, hold_ok = self._send_estop_to_wire()
                    self._latch_estop("preempted by ESTOP", wire_delivered=wire_sent, hold_confirmed=hold_ok)
                    return RunResult(False, "ESTOP", sent, len(exec_lines), round(time.monotonic() - t0, 3),
                                     error="preempted by ESTOP", estop_requested=True,
                                     estop_wire_delivered=wire_sent, controller_hold_confirmed=hold_ok)
                if time.monotonic() > job_deadline:
                    wire_sent, hold_ok = self._send_estop_to_wire()
                    self._latch_estop("job timeout exceeded", wire_delivered=wire_sent, hold_confirmed=hold_ok)
                    return RunResult(False, "ESTOP", sent, len(exec_lines), round(time.monotonic() - t0, 3),
                                     error="job timeout exceeded", estop_requested=True,
                                     estop_wire_delivered=wire_sent, controller_hold_confirmed=hold_ok)

                self.transport.write_raw((ln + "\n").encode("ascii"))
                ack_deadline = time.monotonic() + self.ack_timeout_s
                acked = False
                while time.monotonic() < ack_deadline:
                    if cancel_ev.is_set() or self._estop_event.is_set():
                        wire_sent, hold_ok = self._send_estop_to_wire()
                        self._latch_estop("preempted by ESTOP while waiting for ok",
                                          wire_delivered=wire_sent, hold_confirmed=hold_ok)
                        return RunResult(False, "ESTOP", sent, len(exec_lines), round(time.monotonic() - t0, 3),
                                         error="preempted by ESTOP while waiting for ok", estop_requested=True,
                                         estop_wire_delivered=wire_sent, controller_hold_confirmed=hold_ok)
                    resp = self.transport.readline(self.poll_slice_s)
                    if not resp:
                        continue
                    if resp == "ok":
                        acked = True
                        break
                    low = resp.lower()
                    if low.startswith("error:") or low.startswith("alarm:"):
                        wire_sent, hold_ok = self._send_estop_to_wire()
                        self._latch_estop(f"controller reported {resp} on {ln}",
                                          wire_delivered=wire_sent, hold_confirmed=hold_ok)
                        return RunResult(False, "ESTOP", sent, len(exec_lines), round(time.monotonic() - t0, 3),
                                         final_status=resp, error=f"controller {resp}", estop_requested=True,
                                         estop_wire_delivered=wire_sent, controller_hold_confirmed=hold_ok)
                if not acked:
                    wire_sent, hold_ok = self._send_estop_to_wire()
                    self._latch_estop(f"timeout waiting for ok on line {sent + 1}: {ln}",
                                      wire_delivered=wire_sent, hold_confirmed=hold_ok)
                    return RunResult(False, "ESTOP", sent, len(exec_lines), round(time.monotonic() - t0, 3),
                                     error=f"timeout on {ln}", estop_requested=True,
                                     estop_wire_delivered=wire_sent, controller_hold_confirmed=hold_ok)
                sent += 1
                with self._lock:
                    self._progress = {"sent": sent, "total": len(exec_lines)}

            # P0 #2 & #3: Strict post-run Idle & endpoint verification with 15ms ESTOP responsiveness!
            post_raw = ""
            post_parsed: GrblStatus | None = None
            idle_deadline = time.monotonic() + self.idle_wait_s
            while time.monotonic() < idle_deadline:
                if cancel_ev.is_set() or self._estop_event.is_set():
                    wire_sent, hold_ok = self._send_estop_to_wire()
                    self._latch_estop("preempted during final idle verification",
                                      wire_delivered=wire_sent, hold_confirmed=hold_ok)
                    return RunResult(False, "ESTOP", sent, len(exec_lines), round(time.monotonic() - t0, 3),
                                     final_status=post_raw, error="preempted during final idle check",
                                     estop_requested=True, estop_wire_delivered=wire_sent,
                                     controller_hold_confirmed=hold_ok)
                post_raw = self._do_probe(cancel_ev, timeout_s=0.15)
                if cancel_ev.is_set() or self._estop_event.is_set():
                    wire_sent, hold_ok = self._send_estop_to_wire()
                    self._latch_estop("preempted during final idle probe",
                                      wire_delivered=wire_sent, hold_confirmed=hold_ok)
                    return RunResult(False, "ESTOP", sent, len(exec_lines), round(time.monotonic() - t0, 3),
                                     final_status=post_raw, error="preempted during final idle probe",
                                     estop_requested=True, estop_wire_delivered=wire_sent,
                                     controller_hold_confirmed=hold_ok)
                post_parsed = parse_grbl_status(post_raw)
                if post_parsed is not None:
                    if post_parsed.state == "Idle":
                        break
                    if post_parsed.state in ("Alarm", "Hold", "Door"):
                        wire_sent, hold_ok = self._send_estop_to_wire()
                        self._latch_estop(f"controller fault during finish: {post_raw}",
                                          wire_delivered=wire_sent, hold_confirmed=hold_ok)
                        return RunResult(False, "ESTOP", sent, len(exec_lines), round(time.monotonic() - t0, 3),
                                         final_status=post_raw, error=f"post-run controller fault: {post_raw}",
                                         estop_requested=True, estop_wire_delivered=wire_sent,
                                         controller_hold_confirmed=hold_ok)
                time.sleep(self.poll_slice_s)

            if post_parsed is None or post_parsed.state != "Idle":
                wire_sent, hold_ok = self._send_estop_to_wire()
                self._latch_estop(f"did not reach valid Idle after run: {post_raw!r}",
                                  wire_delivered=wire_sent, hold_confirmed=hold_ok)
                return RunResult(False, "ESTOP", sent, len(exec_lines), round(time.monotonic() - t0, 3),
                                 final_status=post_raw, error=f"post-run Idle verification failed: {post_raw!r}",
                                 estop_requested=True, estop_wire_delivered=wire_sent,
                                 controller_hold_confirmed=hold_ok)

            post_err = self._validate_grbl_position(post_parsed, is_start=False, require_wco=False)
            if post_err is not None:
                self._latch_estop(f"post-run endpoint check failed: {post_err}")
                return RunResult(False, "ESTOP", sent, len(exec_lines), round(time.monotonic() - t0, 3),
                                 final_status=post_raw, error=post_err)

            if cancel_ev.is_set() or self._estop_event.is_set():
                return RunResult(False, "ESTOP", sent, len(exec_lines), round(time.monotonic() - t0, 3),
                                 final_status=post_raw, error="ESTOP asserted during completion", estop_requested=True)

            with self._lock:
                self._state = "IDLE"
                self._current_job_id = None
            return RunResult(True, "IDLE", sent, len(exec_lines), round(time.monotonic() - t0, 3),
                             final_status=post_raw)

        except Exception as exc:
            # P0-3 & P0-6: best-effort send '!' on mid-motion read/write fault, never kill worker!
            if opened and sent > 0:
                wire_sent, hold_ok = self._send_estop_to_wire()
            self._latch_estop(f"transport/runtime fault: {type(exc).__name__}: {exc}",
                              wire_delivered=wire_sent, hold_confirmed=hold_ok)
            return RunResult(False, "ESTOP", sent, len(exec_lines), round(time.monotonic() - t0, 3),
                             error=f"{type(exc).__name__}: {exc}", estop_requested=(opened and sent > 0),
                             estop_wire_delivered=wire_sent, controller_hold_confirmed=hold_ok)
        finally:
            if opened:
                try:
                    self.transport.close()
                except Exception:
                    pass
            with self._lock:
                self._worker_busy = False
                if self._active_cancel is cancel_ev:
                    self._active_cancel = None

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                kind, payload, done_ev, out = self._cmd_q.get(timeout=0.04)
            except queue.Empty:
                continue

            try:
                if kind in ("probe", "probe_wco"):
                    opened = False
                    try:
                        self.transport.open()
                        opened = True
                        if kind == "probe_wco":
                            raw, _ = self._probe_until_wco(max_attempts=32, deadline_s=2.5)
                            out["probe"] = raw
                        else:
                            out["probe"] = self._do_probe()
                    except Exception as exc:
                        out["error"] = f"{type(exc).__name__}: {exc}"
                    finally:
                        if opened:
                            try:
                                self.transport.close()
                            except Exception:
                                pass
                elif kind == "run":
                    batch, cancel_ev, timeout_s = payload
                    if self._estop_event.is_set() or cancel_ev.is_set():
                        out["result"] = RunResult(False, "ESTOP", 0, len(batch.gcode_lines), 0.0,
                                                  error="latched ESTOP", estop_requested=True)
                    else:
                        out["result"] = self._do_run(batch, cancel_ev, timeout_s)
            except BaseException as exc:
                self._latch_estop(f"worker loop fatal error: {type(exc).__name__}: {exc}")
                out["error"] = str(exc)
                if kind == "run" and "result" not in out:
                    out["result"] = RunResult(False, "ESTOP", 0, 0, 0.0, error=str(exc))
            finally:
                done_ev.set()
