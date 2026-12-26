"""Read-only briefings from Wingman's public game-log and telemetry facades.

Keep labels local. Nothing that can originate in a log, ship name or message is
spoken as free text. The log is history, never continuity of a flight instrument.
"""

from __future__ import annotations

import threading
import time

from datetime import datetime
from math import isfinite
from pathlib import PureWindowsPath

ENVIRONMENTS = frozenset({"LIVE", "PTU", "EPTU", "HOTFIX", "TECH-PREVIEW"})
_SESSION_BOUNDARIES = frozenset({"session_start", "user_login", "join_pu"})
# Types from ScGameLogService after the stock State reducer has accepted the row.
_EVENTS = {
    "injury": "injury reported",
    "bleeding": "bleeding reported",
    "incapacitated": "incapacitation reported",
    "med_bed_heal": "medical treatment logged",
    "fuel_low": "low fuel reported",
    "ship_entered": "boarding logged",
    "ship_exited": "ship exit logged",
    "hangar_ready": "hangar ready",
    "hangar_queue": "hangar queue update",
    "insurance_claim_complete": "insurance claim result received",
    "vehicle_impounded": "vehicle impounded",
    "refinery_complete": "refinery job complete",
    "mission_accepted": "mission accepted",
    "mission_complete": "mission complete",
    "mission_failed": "mission failed",
    "mission_withdrawn": "mission withdrawn",
    "mission_objective_new": "new mission objective",
    "objective_complete": "objective complete",
    "quantum_route_set": "quantum route set",
    "location_arrived": "arrival logged",
}
LOG_TYPES = frozenset(_EVENTS) | _SESSION_BOUNDARIES


def game_branch(window):
    """Use the foreground executable's immediate game directory, never its title."""
    image = getattr(window, "image_path", None)
    if not isinstance(image, str):
        return None
    path = PureWindowsPath(image)
    if path.name.casefold() != "starcitizen.exe" or path.parent.name.casefold() != "bin64":
        return None
    branch = path.parent.parent.name.upper()
    return branch if branch in ENVIRONMENTS else None


# Core can run its simulator with a fresh, live-looking stream even when
# real Game Telemetry is off. The public Game.log environment identifies it.
COCKPIT_HOLDS = {
    "simulator": "Wingman simulator active. Live instrument reports are paused.",
    "handoff": "Waiting for the game feed after the simulation.",
    "unconfirmed": "I can't confirm a live game source.",
}


class GameSource:
    """Keep practice readings separate, including while Core retires a reader."""

    def __init__(self):
        self._resume = 0.0
        self._lock = threading.Lock()

    def hold(self, wingman, reader):
        try:
            modern = callable(getattr(reader, "situation", None))
            log = getattr(wingman, "sc_gamelog", None)
            # None means no log events yet. A missing facade on a cockpit
            # build means we cannot tell which source is in use.
            environment = log.environment if modern else getattr(log, "environment", None)
            if environment is not None and not isinstance(environment, str):
                return "unconfirmed"
            with self._lock:
                if environment == "SIMULATOR":
                    self._resume = None
                    return "simulator"
                if self._resume is None:
                    # Core restores the log before stopping its telemetry
                    # reader. Allow its 5 s join and 3 s frame lifetime.
                    self._resume = time.monotonic() + 8
                if self._resume and time.monotonic() < self._resume:
                    return "handoff"
            # answering reflects the player's switch. The status property
            # also scans user.cfg files and is unsuitable for the poll loop.
            if modern:
                live = reader.live
                if type(live) is not bool or (live and reader.answering is not True):
                    return "unconfirmed"
        except Exception:
            return "unconfirmed"
        return None


def log_state(source, window):
    if getattr(source, "environment", None) == "SIMULATOR":
        return None
    branch = game_branch(window)
    if not branch:
        # Unscoped state is whichever file logged last. It is useful for an
        # idle diagnostic but cannot identify an unfamiliar foreground build.
        if getattr(window, "image_path", None) is not None:
            return None
        return source.state()
    state = source.state(branch)
    if isinstance(state, dict) and state.get("environment") == branch:
        return state
    return None  # An empty PTU log must never display LIVE ship or health data.


def recap(events, branch, now):
    """Summarize the last five minutes in this session, newest first."""
    entries = []
    seen = set()
    for event in events:
        if getattr(event, "environment", None) != branch:
            continue
        kind = getattr(event, "type", None)
        if not isinstance(kind, str):
            continue
        if kind in _SESSION_BOUNDARIES:
            break
        if (
            kind not in _EVENTS
            or kind in seen
            or getattr(event, "catching_up", None) is not False
            or getattr(event, "status", None) != "observed"
        ):
            continue
        when = getattr(event, "time", None)
        if not isinstance(when, datetime) or when.utcoffset() is None:
            continue
        age = now - when.timestamp()
        if not 0 <= age < 300:
            continue
        seen.add(kind)
        if age < 2:
            ago = "just now"
        elif age < 60:
            ago = f"{int(age)} seconds ago"
        else:
            ago = "a minute ago" if age < 120 else f"{int(age // 60)} minutes ago"
        entries.append(f"{_EVENTS[kind]} {ago}")
        if len(entries) == 3:
            break
    if not entries:
        return "No recent events to report from the game log."
    return "Recent log. " + ". ".join(entry.capitalize() for entry in entries) + "."


FLIGHT_TOPICS = {
    "altitude": "altitude",
    "altimeter": "altitude",
    "radar altitude": "clearance",
    "radar height": "clearance",
    "height above ground": "clearance",
    "ground clearance": "clearance",
    "agl": "clearance",
    "heading": "heading",
    "my heading": "heading",
    "our heading": "heading",
    "compass heading": "heading",
    "vertical speed": "vertical",
    "descent rate": "vertical",
    "climb rate": "vertical",
    "speed": "speed",
    "ship speed": "speed",
    "landing check": "landing",
    "landing report": "landing",
    "approach": "landing",
    "flight instruments": "flight",
    "instruments": "flight",
    "my instruments": "flight",
    "our instruments": "flight",
    "flight report": "flight",
}


# The public telemetry facade reports switch activity separately from availability.
# A missing or unrecognized setting never establishes an inactive switch.
FLIGHT_MODES = {
    "coupled": ("ifcs_coupled", "Coupled mode"),
    "cruise": ("ifcs_cruise_mode", "Cruise control"),
    "g safe": ("ifcs_g_safe", "G-safe"),
    "speed limiter": ("ifcs_speed_limiter", "Speed limiter"),
    "gravity compensation": ("ifcs_gravity_compensation", "Gravity compensation"),
    "proximity assist": ("ifcs_proximity_assist", "Proximity assist"),
    "landing assist": ("ifcs_proximity_assist_landing", "Landing proximity assist"),
    "flight control": ("ifcs_core", "Flight control"),
    "stability assist": ("ifcs_stability", "Stability assist"),
    "wind compensation": ("ifcs_wind_compensation", "Wind compensation"),
}


def flight_mode_report(topic, vehicle):
    """Read a current ship setting without changing it or assuming absent flags."""
    unknown = "I can't confirm that from ship telemetry."
    if not isinstance(vehicle, dict) or vehicle.get("type") != "spaceship":
        return unknown
    settings = vehicle.get("settings")
    if not isinstance(settings, dict):
        return unknown
    names = tuple(FLIGHT_MODES) if topic == "flight assists" else (topic,)
    lines = []
    for name in names:
        if name not in FLIGHT_MODES:
            continue
        key, label = FLIGHT_MODES[name]
        setting = settings.get(key)
        if not isinstance(setting, dict):
            continue
        active, enabled = setting.get("active"), setting.get("enabled")
        if active is True:
            lines.append(f"{label} active.")
        elif active is False and enabled is True:
            lines.append(f"{label} inactive.")
        if len(lines) == 4:
            break
    return " ".join(lines) or unknown


def _number(raw, bound):
    # Absent numeric fields become zero in Wingman. Preserve that uncertainty,
    # including a possible due-north heading or a zero vertical speed.
    return type(raw) in (int, float) and -bound < raw < bound and isfinite(raw) and raw != 0


def _unit(value, units):
    if value < 1:
        return f"under one {units.removesuffix('s')}"
    rounded = round(value)
    return f"{rounded} {units.removesuffix('s') if rounded == 1 else units}"


def flight_values(state):
    """Values are SI units. Only the radar gauge can establish terrain clearance."""
    if not isinstance(state, dict):
        return {}
    vehicle = state.get("vehicle")
    if not isinstance(vehicle, dict) or vehicle.get("type") != "spaceship":
        return {}
    result = {}
    gear = vehicle.get("gear")
    if isinstance(gear, str) and gear in ("deployed", "retracted", "deploying", "retracting"):
        result["gear"] = gear
    inst, flags = vehicle.get("instruments"), state.get("derived")
    if (
        not isinstance(inst, dict)
        or not isinstance(flags, dict)
        or flags.get("in_jump") is not False
    ):
        return result
    # Parked recordings can have nonzero radar height at the instrument
    # origin and floating point motion even with the gear on the pad.
    landed = vehicle.get("landed") is True
    if landed:
        result["landed"] = True
    speed = inst.get("speed")
    if not landed and _number(speed, 100_000) and speed >= 0.1:
        result["speed"] = speed
    altitude = inst.get("altitude")
    if (
        flags.get("in_planet_frame") is not True
        or inst.get("altitude_sent") is not True
        or not _number(altitude, 10_000_000)
    ):
        return result
    result["altitude"] = altitude
    heading = inst.get("heading")
    if flags.get("heading_valid") is True and _number(heading, 361) and 0 < heading <= 360:
        result["heading"] = heading
    if landed:
        return result
    clearance = inst.get("radar_altitude")
    if (
        flags.get("radar_valid") is True
        and _number(clearance, 10_000_000)
        and clearance > 0
        and clearance != altitude
    ):
        result["clearance"] = clearance
    vertical = inst.get("vertical_speed")
    if _number(vertical, 100_000) and abs(vertical) >= 0.1:
        result["vertical"] = vertical
    return result


def flight_report(topic, state):
    values = flight_values(state)
    lines = {}
    if "gear" in values:
        lines["gear"] = f"Gear {values['gear']}."
    if "altitude" in values:
        value = values["altitude"]
        sign = "minus " if value < 0 else ""
        lines["altitude"] = f"Altitude {sign}{_unit(abs(value), 'meters')}."
    if "clearance" in values:
        lines["clearance"] = f"Radar height {_unit(values['clearance'], 'meters')}."
    if "heading" in values:
        degrees = round(values["heading"]) or 360
        lines["heading"] = f"Heading {_unit(degrees, 'degrees')}."
    if "speed" in values:
        lines["speed"] = f"Speed {_unit(values['speed'], 'meters')} per second."
    if "vertical" in values:
        direction = "Descending" if values["vertical"] < 0 else "Climbing"
        lines["vertical"] = f"{direction} at {_unit(abs(values['vertical']), 'meters')} per second."
    if topic == "landing" and values.get("landed"):
        return "Landed. " + lines.get("gear", "Gear unconfirmed.")
    if topic == "landing" and lines:
        return " ".join(
            [
                lines.get("gear", "Gear unconfirmed."),
                lines.get("clearance", "Radar height unconfirmed."),
            ]
            + ([lines["vertical"]] if "vertical" in lines else [])
        )
    if topic == "flight":
        report = " ".join(
            lines[k] for k in ("speed", "heading", "altitude", "vertical") if k in lines
        )
        return report or "No current flight instruments confirmed."
    return lines.get(topic, "I can't confirm that from the ship's instruments.")


class LandingCallouts:
    """One requested approach. Consume each downward crossing at most once.

    A discontinuity, missing gauge or stale interval establishes a new baseline.
    A low pass or a climb alone cannot announce a height. Crossing multiple
    thresholds between updates reports only the lowest one.
    """

    def __init__(self, state, now):
        self.remaining = {100, 50, 20, 10, 5}
        self.last = flight_values(state).get("clearance")
        self.sampled = now
        self.started = now

    def observe(self, state, now):
        values = flight_values(state)
        height = values.get("clearance")
        previous, elapsed = self.last, now - self.sampled
        self.last, self.sampled = height, now
        if (
            height is None
            or previous is None
            or not 0 < elapsed <= 1
            or values.get("vertical", 0) >= 0
            or height >= previous
        ):
            return None
        crossed = {mark for mark in self.remaining if height <= mark < previous}
        if not crossed:
            return None
        self.remaining.difference_update(crossed)
        mark = min(crossed)
        # This is a threshold, not a delayed promise of the exact current height.
        if values.get("gear") == "retracted" and mark <= 50:
            return f"Gear up. {mark} meters."
        return f"{mark} meters."
