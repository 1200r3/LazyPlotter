"""Protocol back-ends: how pen lifts, moves and headers are spelled.

Back-ends only *format* commands; all geometry and safety decisions live in
:mod:`sciscribe.gcode.compiler`.
"""
from __future__ import annotations

def f3(v: float) -> str:
    s = f"{v:.3f}"
    s = s.rstrip("0").rstrip(".") if "." in s else s
    return "0" if s in ("-0", "") else s


class Backend:
    name = "base"

    def __init__(self, profile_pen: dict, motion: dict):
        self.profile_pen = profile_pen
        self.motion = motion

    # --- overridables -----------------------------------------------------
    def header(self) -> list[str]:
        return ["G21 G90 G94 G54"]

    def footer(self) -> list[str]:
        return []

    def pen_up(self) -> list[str]:
        raise NotImplementedError

    def pen_down(self) -> list[str]:
        raise NotImplementedError

    def travel(self, x: float, y: float) -> str:
        return f"G0 X{f3(x)} Y{f3(y)}"

    def write(self, x: float, y: float, feed: float | None) -> str:
        return f"G1 X{f3(x)} Y{f3(y)}" + (f" F{f3(feed)}" if feed is not None else "")

    def dwell(self, seconds: float) -> list[str]:
        return [f"G4 P{f3(seconds)}"] if seconds and seconds > 0 else []

    @property
    def z_moves(self) -> bool:
        return False


class GrblZStepper(Backend):
    """GRBL 1.1 with a stepper-driven Z pen lift (e.g. BtWriter / Grbl_Esp32)."""

    name = "grbl_zstepper"

    @property
    def z_moves(self) -> bool:
        return True

    def _z(self, z: float) -> str:
        return f"G1 Z{f3(z)} F{f3(self.profile_pen.get('z_feed_mm_min', 1000))}"

    def pen_up(self) -> list[str]:
        return [self._z(self.profile_pen.get("pen_up_z_mm", 0.0))] + self.dwell(self.profile_pen.get("pen_up_dwell_sec", 0))

    def pen_down(self) -> list[str]:
        return [self._z(self.profile_pen.get("pen_down_z_mm", 5.0))] + self.dwell(self.profile_pen.get("pen_down_dwell_sec", 0))


class GrblServo(Backend):
    """GRBL 1.1 RC-servo pen lift through the spindle PWM (M3 Sxx / M5)."""

    name = "grbl_servo"

    def pen_up(self) -> list[str]:
        return [self.profile_pen.get("pen_up_cmd", "M5")] + self.dwell(self.profile_pen.get("pen_up_dwell_sec", 0.15))

    def pen_down(self) -> list[str]:
        return [self.profile_pen.get("pen_down_cmd", "M3 S30")] + self.dwell(self.profile_pen.get("pen_down_dwell_sec", 0.15))


class MarlinZ(Backend):
    """Marlin (3D-printer conversions): Z lift, G4 dwell in milliseconds, explicit G0 feed."""

    name = "marlin_z"

    def header(self) -> list[str]:
        return ["G21", "G90"]

    @property
    def z_moves(self) -> bool:
        return True

    def _z(self, z: float) -> str:
        return f"G1 Z{f3(z)} F{f3(self.profile_pen.get('z_feed_mm_min', 1800))}"

    def dwell(self, seconds: float) -> list[str]:
        return [f"G4 P{int(round(seconds * 1000))}"] if seconds and seconds > 0 else []

    def pen_up(self) -> list[str]:
        return [self._z(self.profile_pen.get("pen_up_z_mm", 5.0))] + self.dwell(self.profile_pen.get("pen_up_dwell_sec", 0))

    def pen_down(self) -> list[str]:
        return [self._z(self.profile_pen.get("pen_down_z_mm", 0.0))] + self.dwell(self.profile_pen.get("pen_down_dwell_sec", 0))

    def travel(self, x: float, y: float) -> str:
        return f"G0 X{f3(x)} Y{f3(y)} F{f3(self.motion.get('xy_travel_feed_mm_min', 6000))}"


def backend_for(profile) -> Backend:
    pen = profile.pen
    motion = profile.motion
    protocol = profile.protocol
    ptype = pen.get("type", "z_stepper")
    if protocol == "ebb":
        raise ValueError("EBB (AxiDraw) profiles are not G-code: use compile_page (dispatches to gcode.ebb) "
                         "and sciscribe.ebb_serial; this G-code helper is unsupported for them")
    if protocol.startswith("marlin"):
        if ptype != "z_stepper":
            raise ValueError("Marlin backend supports z_stepper pen lift only")
        return MarlinZ(pen, motion)
    if ptype == "z_stepper":
        return GrblZStepper(pen, motion)
    if ptype == "servo_pwm":
        if pen.get("forbid_servo_commands"):
            raise ValueError("profile forbids servo commands but declares a servo pen")
        return GrblServo(pen, motion)
    raise ValueError(f"unsupported pen type {ptype!r} for protocol {protocol!r}")
