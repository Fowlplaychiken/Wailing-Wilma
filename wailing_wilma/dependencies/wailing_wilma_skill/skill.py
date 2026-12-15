"""Standalone, passive Wailing Wilma visual warning skill."""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import math
import os
import sqlite3
import threading
import time
from collections.abc import Mapping
from concurrent.futures import Future
from contextlib import ExitStack, asynccontextmanager
from typing import NamedTuple
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from api.enums import SpeechPriority
from services.image_generation import vision_base64
from skills.skill_base import Skill, command_action, tool

from . import help as screen_help
from . import instruments
from .feedback import (
    FEEDBACK_ISSUES,
    FeedbackCapture,
    FeedbackNotice,
    WarningSubmission,
    record_feedback,
    record_missed_warning,
    utc_timestamp,
    write_replay_timing,
)
from .foreground import foreground_game
from .help_packs import PackError, load_packs
from .image_encoding import encode_capture, encode_cockpit_verification
from .policy import (
    COCKPIT_VERIFIED_CAPTIONS,
    DEFAULT_CONFIRMATIONS,
    INCAPACITATION_WARNING,
    PERSONAL_STATUS_CATEGORIES,
    VEHICLE_SCENES,
    WilmaPolicy,
    cockpit_verification_keys,
    describe_last_warning,
    describe_state,
    fold_text,
    parse_visual_report,
)
from .preferences import OTHER_CATEGORIES, read_preferences, read_reader_settings
from .prompt import COCKPIT_VERIFICATION_PROMPT, build_prompt
from .reader import ReaderSettings, ReaderUnavailable, read_image

_PROMPT = build_prompt()

# Game-log warnings that Wingman's stock Star Citizen Events skill already
# speaks, mapped to the Wilma category it covers, with that skill's switches.
_NOT_PERCENT = {"power", "heat", "environment", "emp", "fire", "life_support_demand",
                "life_support_system"} | PERSONAL_STATUS_CATEGORIES
_SPOKEN = {"quantum_fuel": "quantum fuel", "life_support": "oxygen", "emp": "EMP",
           "suit_oxygen": "suit oxygen", "hydration": "hydration", "nutrition": "nutrition",
           "blood_loss": "blood loss", "pressure": "high pressure", "thermal_exposure": "thermal exposure",
           "life_support_demand": "life support demand", "life_support_system": "life support system"}
_FIRST_PROBLEM_TIMEOUT_S = 3
_STOP_TIMEOUT_S = 5
_SEAT_SUBSCRIPTION_RETRY_NS = 5_000_000_000
_SPEECH_SUBMISSION_RESERVE_MS = 250
_OWNED_TIMEOUT = object()
_START_FAILED = object()
# Words a player may use for a category, mapped to Wilma's category names.
_HEARD = {
    "shield": "shields", "shields": "shields", "component": "components",
    "components": "components", "system": "components", "systems": "components",
    "fuel": "fuel", "hydrogen": "fuel", "hydrogen_fuel": "fuel",
    "quantum": "quantum_fuel", "quantum_fuel": "quantum_fuel",
    "oxygen": "life_support", "life_support": "life_support", "hull": "hull",
    "ship_oxygen": "life_support", "cabin_oxygen": "life_support",
    "life_support_demand": "life_support_demand", "life_support_load": "life_support_demand",
    "life_support_system": "life_support_system", "life_support_status": "life_support_system",
    "life_support_offline": "life_support_system",
    "suit_oxygen": "suit_oxygen", "helmet_oxygen": "suit_oxygen", "personal_oxygen": "suit_oxygen",
    "armor": "armor", "armour": "armor", "power": "power", "heat": "heat",
    "overheating": "heat", "temperature": "heat", "environment": "environment",
    "emp": "emp", "fire": "fire", "fires": "fire",
    "hydration": "hydration", "thirst": "hydration", "nutrition": "nutrition", "hunger": "nutrition",
    "blood_loss": "blood_loss", "bleeding": "blood_loss",
    "pressure": "pressure", "high_pressure": "pressure",
    "incapacitation": "incapacitation", "incapacitated": "incapacitation",
    "thermal_exposure": "thermal_exposure", "heat_exposure": "thermal_exposure",
    "cold_exposure": "thermal_exposure",
}

_SHIP_POWER_QUESTIONS = {
    "power plant": ("powerplants", "the power plant"),
    "power plant power": ("powerplants", "the power plant"),
    "powerplant": ("powerplants", "the power plant"),
    "life support power": ("life_support", "life support"),
    "cooler power": ("coolers", "the coolers"),
    "engine power": ("engines", "the engines"),
    "sensor power": ("sensors", "the sensors"),
    "gravity generator power": ("gravity_generators", "the gravity generators"),
    "shield generator power": ("shield_generators", "the shield generators"),
    "shield emitter power": ("shield_emitters", "the shield emitters"),
}

_FLIGHT_LIGHTS = {
    "engines": ("thr", {"off": "Engines off.", "minor_on": "Engine damage indicated.",
                        "major_on": "Engine warning. Could be startup, a fault or a jump."}),
    "proximity": ("prox", {"minor_on": "Object nearby.", "major_on": "Collision danger."}),
    "quantum mode": ("qdrv", {"nominal": "Quantum mode active."}),
}
_FLIGHT_MODES = {
    "coupled": ("ifcs_coupled", "Coupled mode"),
    "cruise": ("ifcs_cruise_mode", "Cruise control"),
    "g safe": ("ifcs_g_safe", "G-safe"),
    "speed limiter": ("ifcs_speed_limiter", "Speed limiter"),
    "gravity compensation": ("ifcs_gravity_compensation", "Gravity compensation"),
}
_FLIGHT_ALIASES = {"engine status": "engines", "engine warning": "engines",
                   "proximity warning": "proximity", "collision warning": "proximity",
                   "boost reserves": "boost", "boost reserve": "boost",
                   "coupled mode": "coupled", "cruise control": "cruise", "gsafe": "g safe"}
_LOG_EVENTS = {"last bleeding": ("bleeding", "bleeding"),
               "last incapacitation": ("incapacitated", "incapacitation")}


def _flight_status(topic, vehicle):
    unknown = "I can't confirm that from ship telemetry."
    if vehicle is None:
        return unknown
    if topic in _FLIGHT_LIGHTS:
        key, meanings = _FLIGHT_LIGHTS[topic]
        lights = vehicle.get("lights")
        state = lights.get(key) if isinstance(lights, dict) else None
        return meanings.get(state, unknown) if isinstance(state, str) else unknown
    if topic in _FLIGHT_MODES:
        key, label = _FLIGHT_MODES[topic]
        settings = vehicle.get("settings")
        mode = settings.get(key) if isinstance(settings, dict) else None
        # Active is distinct from merely enabled. Missing flags normalize to false.
        if isinstance(mode, dict) and mode.get("active") is True:
            return f"{label} active."
        return unknown
    instruments = vehicle.get("instruments")
    if not isinstance(instruments, dict):
        return unknown
    reserve = instruments.get("boost_reserves")
    low = instruments.get("boost_critical") is True
    if type(reserve) in (float, int) and 0 < reserve <= 1:
        return f"Boost reserves {_spoken_percent(100 * reserve)}." + (" Low boost warning." if low else "")
    return "Low boost warning. Reserve unconfirmed." if low else unknown


_PLAYER_GAUGES = {
    "personal_health": ("health", "Your health"),
    "hydration": ("thirst", "Hydration"),
    "nutrition": ("hunger", "Nutrition"),
}

_LOCAL_READINGS = {
    "heart_rate": ("Your heart rate", "beats per minute", 0),
    "outside_temperature": ("Local temperature", "degrees Celsius", 1),
    "gravity": ("Local gravity", "g", 2),
}


def _local_reading(field, player):
    # Core fills absent environmental fields with False and zero. Neither
    # is evidence of vacuum, clean air, radiation dose or remaining oxygen.
    if field in ("breathable", "radiation"):
        known = player is not None and player.get("environment_known") is True
        if field == "breathable":
            if known and player.get(field) is True:
                return "Local sensors report breathable air here."
            return "I can't confirm breathable air here."
        rate = player.get(field) if known else None
        if type(rate) in (float, int) and 0 < rate < math.inf:
            return "Local sensors detect radiation. Exposure level unknown."
        return "I can't confirm local radiation levels."
    label, unit, precision = _LOCAL_READINGS[field]
    value = player.get(field) if player is not None else None
    # The public normalizer uses zero for missing numeric fields. Don't infer
    # zero gravity, freezing conditions or cardiac arrest from a default.
    if (type(value) in (int, float) and -math.inf < value < math.inf and value != 0
            and (player.get("environment_known") is True if field == "outside_temperature" else value > 0)):
        rounded = round(value, precision)
        if not rounded and field == "outside_temperature":
            direction = "below" if value < 0 else "above"
            return f"Local temperature is just {direction} zero degrees Celsius from live telemetry."
        if rounded:
            number = f"{rounded:.{precision}f}"
            if precision:
                number = number.rstrip("0").rstrip(".")
            return f"{label} is {number} {unit} from live telemetry."
    return f"I can't confirm {label.lower()} right now."


_SCENE_PLAIN = {
    "fps": "on foot", "menu_or_map": "a menu or map is showing",
    "cutscene_or_loading": "a cutscene or loading screen", "unknown": "scene not recognised",
}


class _CaptureExpired(TimeoutError):
    """The capture ran out of its reading budget before a request."""

# Plain words for the foreground source's status codes, for the player.
_PLAIN = {
    "star_citizen_not_foreground": "waiting for Star Citizen to be the window in front",
    "foreground_source_not_supported_on_this_platform": "screen reading needs Windows",
    "foreground_geometry_unavailable": "cannot find the Star Citizen window area",
    "foreground_source_unavailable": "cannot check which window is in front",
    "video_player_not_foreground":
        "test mode, waiting for a Chrome or Firefox video window to be in front",
    "screen_source_unknown": "the screen source setting is not recognised",
}


_ENGINEERING_REVIEW_ACTIONS = {
    "front_shields": "v_shield_raise_level_forward",
    "rear_shields": "v_shield_raise_level_back",
    "left_shields": "v_shield_raise_level_left",
    "right_shields": "v_shield_raise_level_right",
    "top_shields": "v_shield_raise_level_up",
    "bottom_shields": "v_shield_raise_level_down",
    "weapons_power_down": "v_engineering_assignment_weapons_decrease",
    "weapons_power_up": "v_engineering_assignment_weapons_increase",
    "shield_power_up": "v_engineering_assignment_shields_increase",
    "shield_power_down": "v_engineering_assignment_shields_decrease",
    "engines_power_up": "v_engineering_assignment_engine_increase",
    "engines_power_down": "v_engineering_assignment_engine_decrease",
    "reset_power": "v_engineering_assignment_reset",
    "reset_shields": "v_shield_reset_level",
}
_SPOKEN_ENGINEERING_REVIEW = "sc_review_engineering_change"


def _owner_review_link(page: object, action_id: str) -> str | None:
    if not isinstance(page, str) or any(not "!" <= c <= "~" for c in page):
        return None
    try:
        parts = urlsplit(page)
        host = ipaddress.ip_address(parts.hostname or "")
        port = parts.port
    except ValueError:
        return None
    if (not host.is_loopback or parts.scheme not in {"http", "https"} or port is None
            or parts.path not in {"/computer/", "/computer/index.html"}
            or parts.username is not None or parts.query or parts.fragment
            or "%" in parts.netloc
            or "?" in page or "#" in page):
        return None
    host_part = f"[{host}]" if host.version == 6 else str(host)
    query = urlencode({"engineering_action": action_id})
    return f"{parts.scheme}://{host_part}:{port}/computer/?{query}"


# Spoken once when the offloaded reader drops, and once when it comes back (A-17).
READER_DOWN_LINE = "Wilma can't reach its reader, warnings paused."
READER_BACK_LINE = "Wilma's reader is back, warnings resumed."
_INVALID_READER_STATUS = "invalid vision reader; check Wailing Wilma settings"


def _spoken(names):
    return ", ".join(_SPOKEN.get(name, name) for name in names)


def _spoken_percent(value: float) -> str:
    if value < 1:
        return "below 1%"
    if 99 < value < 100:
        return "above 99%"
    return f"{value:.0f}%"


def _gauge_percent(player, field):
    current, maximum = player.get(field), player.get(field + "_max")
    if (type(current) in (int, float) and type(maximum) in (int, float)
            and 0 < current <= maximum < math.inf):
        return _spoken_percent(100 * (current / maximum))
    return None


def _briefing(state, rows, last, *, brief):
    """Summarize only current evidence without submitting or consuming a warning."""
    live, routine = [], []
    covered = set()
    fuel = None
    if state:
        player, vehicle = state
        if vehicle:
            lights = vehicle.get("lights")
            if isinstance(lights, dict):
                for topic in ("proximity", "engines"):
                    key, meanings = _FLIGHT_LIGHTS[topic]
                    indicator = lights.get(key)
                    if isinstance(indicator, str) and indicator in meanings:
                        live.append(meanings[indicator])
                if lights.get("shld") == "major_on":
                    live.append("Shields down or recharging.")
                elif lights.get("shld") == "off":
                    live.append("Shields off.")
            instruments = vehicle.get("instruments")
            if isinstance(instruments, dict):
                if instruments.get("boost_critical") is True:
                    live.append("Low boost warning.")
                fuel = instruments.get("hydrogen_fuel")
                if type(fuel) in (int, float) and 0 < fuel <= 1:
                    routine.append(f"Hydrogen {_spoken_percent(fuel * 100)}.")
                    covered.add("fuel")
        for category, (field, label) in _PLAYER_GAUGES.items():
            value = _gauge_percent(player, field)
            if value:
                routine.append(f"{label} {value}.")
                covered.add(category)
    fresh = [row for row in rows if row.fresh]
    if brief:
        critical, cautions = [], []
        for row in sorted(fresh, key=lambda r: r.kind != "reactor_explosion_imminent_warning"):
            if row.warning_text:
                text = row.warning_text + "."
                if row.kind == "fuel_percent" and "fuel" in covered:
                    if _spoken_percent(row.value_or_level) != _spoken_percent(fuel * 100):
                        text = f"Hydrogen readings disagree. Telemetry shows {_spoken_percent(fuel * 100)}."
                (critical if row.level == "critical" else cautions).append(text)
        # Avoid repeating a shield banner when the more specific current HUD warning is present.
        if any(r.kind == "shields_critical_warning" and r.warning_text for r in fresh):
            live = [line for line in live if line not in {"Shields down or recharging.", "Shields off."}]
        items = list(dict.fromkeys(critical + live + cautions))
        if items:
            return " ".join(items[:3]) + (" More warnings on request." if len(items) > 3 else "")
        if routine:
            return " ".join(routine[:3])
        if fresh:
            row = fresh[0]
            return describe_state([row], None, category=row.category)
        return "No current readings confirmed."
    if not live and not routine:
        return describe_state(rows, last)
    # Never hide an independent warning behind a routine number.
    remaining = [row for row in fresh if row.category not in covered or row.warning_text]
    report = "Live telemetry. " + " ".join(live + routine)
    return report + " " + (describe_state(remaining, last) if remaining else describe_last_warning(last))


def _heard_category(category: str, *, allow_gear: bool = False) -> str | None:
    heard = " ".join(str(category).lower().replace("-", " ").split())
    name = heard.removesuffix(" warnings").removesuffix(" warning").replace(" ", "_")
    if allow_gear and name in {"gear", "landing_gear"}:
        return "landing_gear"
    return _HEARD.get(name)


class _CaptureContext(NamedTuple):
    fingerprint: str | None
    off_seat: bool = False
    seated: bool = False
    seat_revision: int | None = None
    vehicle_type: str | None = None


class _Approach(NamedTuple):
    window: str
    seat: tuple
    ship: str | None


class _ConfirmedWarning(NamedTuple):
    submission: WarningSubmission
    line: str
    confirmed_ms: int


class WailingWilma(Skill):
    """Opt-in warnings using the configured Wingman vision and speech facades."""

    def __init__(self, config, settings, wingman):
        super().__init__(config=config, settings=settings, wingman=wingman)
        self._task = None
        self._thread = None
        self._worker_loop = None
        self._stopping = False
        self._unloading = False
        self._state_lock = threading.RLock()
        self._capture_slot = threading.Lock()
        self._generation = 0
        self._muted = False
        self._reader_down = None  # None: no read yet this run
        self._announced_reader_down = False
        self._reader_notice_epoch = 0
        self._reader_recovery_checks = 0
        self._policy = WilmaPolicy()
        self._status = "stopped"
        self._scope = None
        self._poll_interval = 1.0
        self._faster_confirmation = False
        self._image_detail = "stock"
        self._using_stock_detail = False
        self._reader_signature = (ReaderSettings(), "")
        self._ocr_client = None
        self._waterfall_route = None
        self._stock_subscription = None
        self._seat_loop = None
        self._seat_subscription_source = None
        self._seat_retry_after_ns: int | None = None
        self._seat_subscription = None
        self._ground_seat_subscription = None
        self._seat_token = None
        self._observed_seat_source = None
        self._observed_seat = None
        self._observed_seat_since = 0.0
        self._ground_seat = False
        self._landing = None
        self._profile_loop = None
        self._seat_revision = 0
        self._owned_tasks = set()
        self._speech_task: asyncio.Task | None = None
        self._last_warning: _ConfirmedWarning | None = None

    async def prepare(self):
        await super().prepare()
        self._profile_loop = asyncio.get_running_loop()
        preferences = read_preferences(
            lambda name: self.retrieve_custom_property_value(name, []))
        self._poll_interval = preferences.interval_seconds
        self._faster_confirmation = preferences.faster_confirmation
        self._image_detail = preferences.image_detail
        self._using_stock_detail = False
        self._reader_signature = (preferences.reader, preferences.reader_secret)
        self._policy = preferences.warning_policy()
        if self.retrieve_custom_property_value("start_enabled", []) is True:
            await self.wilma_start()

    async def unload(self):
        with self._state_lock:
            self._unloading = True
        await self.wilma_stop()
        if self._thread is not None and self._thread.is_alive():
            raise RuntimeError(
                "Wailing Wilma is still settling owned work; unload is not complete.")
        await super().unload()

    @tool(name="wilma_start", description="Start passive Wailing Wilma visual warnings.")
    async def wilma_start(self) -> str:
        with self._state_lock:
            if self._unloading or self.is_unloaded:
                return "Wailing Wilma is unloaded; enable the skill again before starting it."
            if self._thread is not None and self._thread.is_alive():
                return "Wailing Wilma is already running or stopping."
            self._generation += 1
            self._reset_policy()
            self._last_warning = None
            self._reader_down = None
            self._announced_reader_down = False
            self._using_stock_detail = False
            self._status = "starting"
            self._stopping = False
            generation = self._generation
            startup = Future()
            self._follow_stock_events()
            self._thread = self.wingman.run_in_thread(self._worker, generation, startup)
            if self._thread is None:
                self._unfollow_stock_events()
                self._status = "worker could not start"
                return "Wailing Wilma could not start its visual worker."
        problem = await asyncio.shield(asyncio.wrap_future(startup))
        if generation != self._generation:
            return "Wailing Wilma was stopped."
        if problem is _START_FAILED:
            return "Wailing Wilma could not start its visual worker."
        if problem:
            return f"Wailing Wilma started{problem}."
        return ("Wailing Wilma started. Visual warnings are estimates; ask for "
                "Wailing Wilma status to hear what it is reading.")

    async def _worker(self, generation, startup):
        """Own the loop past the initiating assistant turn, including slow child cleanup."""
        with self._state_lock:
            self._worker_loop = asyncio.get_running_loop()
            self._task = asyncio.current_task()
        try:
            if generation != self._generation:
                return
            problem = await self._first_problem()
            startup.set_result(problem)
            if generation == self._generation:
                await self._run(generation)
        except asyncio.CancelledError:
            pass  # the supplier's thread helper closes its loop after this coroutine settles
        except Exception:
            self.log.error("Wailing Wilma visual worker failed.", server_only=True)
        finally:
            if not startup.done():
                startup.set_result(_START_FAILED)
            # A speech request or bounded first-use probe may still be running.
            # Keep the loop alive so a stop timeout cannot endorse a replacement.
            pending = tuple(self._owned_tasks)
            if self._speech_task is not None:
                pending += (self._speech_task,)
            if pending:
                draining = asyncio.gather(*pending, return_exceptions=True)
                try:
                    await asyncio.shield(draining)
                except asyncio.CancelledError:
                    await draining
            try:
                await self._close_ocr_client()
            finally:
                with self._state_lock:
                    self._reset_policy()
                    self._scope = None
                    self._worker_loop = self._task = None
                    self._speech_task = None
                    self._status = "stopped"

    async def _first_problem(self):
        """Name the first thing that will stop a new player hearing warnings.

        Checks only what is cheap and certain; an unknown answer is no problem.
        """
        try:
            try:
                reader, secret_name = self._read_reader()
            except ValueError:
                return "; status: " + _INVALID_READER_STATUS
            if reader.provider == "wingman":
                sees_images = getattr(self.wingman.ai, "sees_images", None)
                if (callable(sees_images)
                        and await self._owned(
                            sees_images(), _FIRST_PROBLEM_TIMEOUT_S, bounded=True) is False):
                    return (", but the configured model cannot read images; choose an "
                            "image-capable model or a separate vision reader in its settings")
            elif secret_name:
                has_secret = await self._owned(
                    self.wingman.secrets.retrieve(secret_name), _FIRST_PROBLEM_TIMEOUT_S,
                    bounded=True)
                if has_secret is not _OWNED_TIMEOUT and not has_secret:
                    return ", but the selected vision reader has no stored key in Wingman's Secrets"
        except Exception:
            pass
        window, reason = self._window()
        if window is None:
            return "; status: " + _PLAIN.get(reason, str(reason))
        return None

    @tool(name="wilma_stop", description="Stop passive Wailing Wilma warnings.")
    async def wilma_stop(self) -> str:
        with self._state_lock:
            thread = self._thread
            task, loop = self._task, self._worker_loop
            cancel = not self._stopping
            if cancel:
                self._generation += 1
                self._stopping = True
            stopped_generation = self._generation
            self._end_landing()
            self._unfollow_stock_events()
        if cancel and loop is not None and task is not None:
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:  # worker already finished and its loop closed
                pass
        if thread is not None:
            await asyncio.to_thread(thread.join, _STOP_TIMEOUT_S)
            if thread.is_alive():
                with self._state_lock:
                    self._status = "stopping; waiting for owned work to finish"
                return "Wailing Wilma is stopping; waiting for owned work to finish."
        with self._state_lock:
            if self._thread is thread and self._generation == stopped_generation:
                self._reset_policy()
                self._scope = None
                self._status = "stopped"
        return "Wailing Wilma stopped."

    @command_action(label="Speak Wilma sitrep", respond="speak",
                    description="Read current warnings and instruments without starting the watch.")
    async def speak_sitrep(self) -> str:
        return await self.wilma_state("sitrep")

    @tool(name="wilma_status", description="Check monitoring, configuration and game data connection. "
          "For a sitrep or current readings use wilma_state instead.")
    async def wilma_status(self) -> str:
        with self._state_lock:
            status = self._status_text()
            if self._landing is not None:
                status += " Landing callouts armed."
            if self._screen_source() != "game" or self._unloading or self.is_unloaded:
                return status
        return status + self._connection_status()

    def _connection_status(self) -> str:
        """Read public stream flags only. A connection does not confirm a gauge or seat."""
        try:
            source = getattr(self.wingman, "sc_telemetry", None)
            if getattr(source, "released", False) is not True:
                return ""
            available = source.available
            if available is False:
                return " Telemetry listener is off."
            if available is True:
                live = source.live
                if live is True and self.wingman.sc_telemetry is source:
                    return " Receiving live telemetry."
                if live is False:
                    if getattr(source, "answering", False) is True:
                        return " Game connected. Waiting for live telemetry."
                    return " Waiting for game telemetry."
        except Exception:
            pass
        return " Telemetry connection unknown."

    @tool(name="wilma_state",
          description=("Read Wilma's confirmed status. Pass one category such as shields, "
                       "oxygen, life support system, power, or landing gear. Oxygen follows the current confirmed "
                       "gauge. Use suit oxygen or ship oxygen for a named gauge. Use fuel for both tanks, hydrogen fuel "
                       "or quantum fuel for one tank. Pass last warning to recall only Wilma's most "
                       "recent spoken warning. For a standalone quick report pass sitrep, which speaks directly. "
                       "For a combined question pass briefing. Omit the category for a full summary. "
                       "Landing gear, VTOL, hydrogen fuel, and the shipwide shield warning light "
                       "can use current ship telemetry. "
                       "For player telemetry pass health, hydration, nutrition, heart rate, local temperature "
                       "gravity, breathable air or radiation. Local conditions include cabin air. "
                       "Air is separate from suit oxygen. Never infer helmet safety or radiation dose. "
                       "For a visible hydration or nutrition warning, specify the warning. "
                       "For power plant status, pass power plant. For other systems, pass "
                       "engine power, sensor power, gravity generator power, life support power, "
                       "cooler power, shield generator power or shield emitter power. "
                       "For flight, use boost, engines, proximity, quantum mode, coupled, cruise, G-safe, "
                       "speed limiter or gravity compensation. Also accepts speed, heading, "
                       "altitude, radar altitude, vertical speed, flight report or landing "
                       "check. Use data check for feed status. For history use what did I "
                       "miss, last bleeding or last incapacitation. "
                       "Stale values are unknown."))
    async def state_tool(self, category: str | None = None) -> str | tuple[str, str]:
        answer = await self.wilma_state(category)
        # Wingman speaks an instant result itself and skips the summarizing call.
        # Keep programmatic reads and combined questions on the ordinary path.
        if (isinstance(category, str) and category.strip().casefold() in {
                "sitrep", "landing check", "flight report", "what did i miss", "data check"}
                and self.retrieve_custom_property_value("direct_sitrep", []) is not False):
            return answer, answer
        return answer

    async def wilma_state(self, category: str | None = None) -> str:
        query = " ".join(category.casefold().split()) if isinstance(category, str) else ""
        if query in {"last warning", "last alert"}:
            with self._state_lock:
                return describe_last_warning(self._warning_history(time.monotonic_ns() // 1_000_000))
        topic = " ".join(query.replace("-", " ").replace("_", " ").split())
        if category is None or topic in {"sitrep", "situation report", "status report", "briefing"}:
            with self._state_lock:
                scope = self._reading_scope_current()
                state = self._current_telemetry_subject(self._telemetry_briefing)
                reader = self._reader_signature[0] if self._reader_signature is not None else None
                current = scope and self._reading_scope_current()
                if scope and not current:
                    state = None  # The subject changed during the combined check.
                now = time.monotonic_ns() // 1_000_000
                rows = self._policy.snapshot(now, scope_current=current,
                                             verify_cockpit=self._cockpit_verification_enabled(reader))
                return _briefing(state, rows, self._warning_history(now), brief=category is not None)
        if topic in {"data check", "connection check", "preflight", "instrument check"}:
            return self._data_check()
        if topic.rstrip("?") in {"what did i miss", "log recap", "recent events", "flight log"}:
            return self._log_recap()
        if topic in instruments.FLIGHT_TOPICS:
            with self._state_lock:
                state = self._current_telemetry_subject(self._flight_snapshot)
                return instruments.flight_report(instruments.FLIGHT_TOPICS[topic], state)
        if topic in _LOG_EVENTS:
            with self._state_lock:
                return self._recent_log_event(*_LOG_EVENTS[topic])
        flight = _FLIGHT_ALIASES.get(topic, topic)
        if flight == "boost" or flight in _FLIGHT_LIGHTS or flight in _FLIGHT_MODES:
            with self._state_lock:
                return _flight_status(flight, self._current_telemetry_vehicle())
        if topic in {"heart rate", "my heart rate", "pulse", "my pulse"}:
            field = "heart_rate"
        elif topic in {"local temperature", "ambient temperature", "outside temperature"}:
            field = "outside_temperature"
        elif topic in {"air", "local air", "breathable air", "atmosphere", "breathable atmosphere",
                       "breathability", "breathable", "is the air breathable", "can i breathe here"}:
            field = "breathable"
        elif topic in {"radiation", "ambient radiation", "local radiation", "radiation level"}:
            field = "radiation"
        elif topic in {"local gravity", "gravity"}:
            field = "gravity"
        else:
            field = None
        if field is not None:
            with self._state_lock:
                return _local_reading(field, self._current_telemetry_subject(self._telemetry_player))
        system_power = _SHIP_POWER_QUESTIONS.get(topic)
        general_oxygen = query in {"oxygen", "oxygen level", "oxygen status"}
        name = None if category is None else _heard_category(
            "oxygen" if general_oxygen else category, allow_gear=True)
        if query in {"health", "my health", "personal health", "suit health"}:
            name = "personal_health"
        if query in {"vtol", "vtol status", "vtol mode"}:
            name = "vtol"
        if category is not None and name is None and system_power is None:
            return "Choose a category Wilma tracks, such as shields, fuel, oxygen, or power."
        both_fuels = query == "fuel"
        live_hydrogen = None
        with self._state_lock:
            if name in _PLAYER_GAUGES and not query.endswith((" warning", " warnings")):
                field, label = _PLAYER_GAUGES[name]
                player = self._current_telemetry_subject(self._telemetry_player)
                if player is not None:
                    value = _gauge_percent(player, field)
                    if value:
                        return f"{label} is {value} from live telemetry."
                if name == "personal_health":
                    return "I can't confirm your health right now."
            if system_power is not None:
                flag, label = system_power
                vehicle = self._current_telemetry_vehicle()
                power = vehicle.get("power") if vehicle is not None else None
                # Wingman supplies False for missing flags as well as explicit False.
                telemetry_on = isinstance(power, dict) and power.get(flag) is True
                if flag == "powerplants":
                    rows = self._policy.snapshot(time.monotonic_ns() // 1_000_000,
                                                 scope_current=self._reading_scope_current())
                    screen_states = {row.value_or_level for row in rows if row.fresh
                                     and row.kind == "power_online"
                                     and row.label.casefold() in {"power plant", "powerplant"}}
                    if len(screen_states) > 1 or (telemetry_on and False in screen_states):
                        return "The current readings disagree about the power plant."
                    if screen_states and not telemetry_on:
                        state = "online" if True in screen_states else "offline"
                        return f"The screen shows the power plant is {state}."
                if telemetry_on:
                    return f"Ship telemetry reports power to {label}."
                return f"I can't confirm power to {label} right now."
            if name in {"landing_gear", "vtol"}:
                vehicle = self._current_telemetry_vehicle()
                field, label = ("gear", "Landing gear") if name == "landing_gear" else ("vtol", "VTOL")
                state = vehicle.get(field) if vehicle is not None else None
                if isinstance(state, str) and state in {"deployed", "retracted", "deploying", "retracting"}:
                    return f"{label} is {state} from live telemetry."
                subject = "the landing gear" if name == "landing_gear" else "VTOL"
                return f"I can't confirm {subject} right now."
            if name == "fuel":
                fuel = self._telemetry_hydrogen()
                if fuel is not None:
                    live_hydrogen = f"Hydrogen fuel is {_spoken_percent(fuel)} from live telemetry."
                    if not both_fuels:
                        return live_hydrogen
            now = time.monotonic_ns() // 1_000_000
            reader = self._reader_signature[0] if self._reader_signature is not None else None
            rows = self._policy.snapshot(now, scope_current=self._reading_scope_current(),
                                         verify_cockpit=self._cockpit_verification_enabled(reader))
            if name == "shields" and not any(row.fresh and row.category == "shields" for row in rows):
                vehicle = self._current_telemetry_vehicle()
                lights = vehicle.get("lights") if vehicle is not None else None
                light = lights.get("shld") if isinstance(lights, dict) else None
                # These are the supplier's two explicit status answers. The
                # light cannot establish charge, facing or a recovery.
                if light == "major_on":
                    return "Live telemetry shows shields are down or recharging."
                if light == "off":
                    return "Live telemetry shows shields are off."
        if both_fuels:
            hydrogen = live_hydrogen or describe_state(rows, None, category="fuel")
            return f"{hydrogen} {describe_state(rows, None, category='quantum_fuel')}"
        if general_oxygen:
            gauges = {row.category for row in rows
                      if row.fresh and row.category in {"life_support", "suit_oxygen"}}
            if not gauges:
                return "Oxygen is unknown. I don't have a current suit or ship reading."
            if len(gauges) > 1:
                return "Do you mean suit oxygen or ship oxygen?"
            name = gauges.pop()
        return describe_state(rows, None, category=name)

    @tool(name="wilma_explain", description=(
        "Explain a warning or label on the player's own Star Citizen screen. Ask Wilma when "
        "the player says 'what is this warning?' or asks what a named label means. Read "
        "the returned answer. Use Wilma state for readings and SC Keybindings for key questions."))
    async def wilma_explain(self, question: str, intent: str | None = None) -> dict:
        if (intent not in (None, "what_is_symbol") or type(question) is not str
                or not question.strip() or len(question) > 500):
            return screen_help.result("Which warning or display label should I explain?")
        if self._unloading or self.is_unloaded:
            return screen_help.result("Wilma is disabled.")
        window, _ = self._window()
        try:
            packs = load_packs()
        except (OSError, PackError):
            return screen_help.result("I couldn't open my display reference.")
        definition = screen_help.definition_for_question(packs, question)
        if window is None:
            return definition or screen_help.result("I can't see your game display right now.")
        context = self._context(window)
        try:
            signature = self._read_reader()
        except ValueError:
            return definition or screen_help.result("Check Wilma's display reader settings.")
        generation, freshness_ms = self._generation, self._policy.freshness_ms

        def current():
            latest, _ = self._window()
            try:
                latest_signature = self._read_reader()
            except ValueError:
                return False
            return (not self._unloading and generation == self._generation and latest is not None
                    and latest.scope == window.scope and context == self._context(latest)
                    and signature == latest_signature)

        labels = screen_help.labels_for_question(
            packs, question, off_seat=context.off_seat, seated=context.seated)
        with self._state_lock:
            live_scope = window.scope + ":" + str(context.fingerprint)
            held = None
            if self._scope == live_scope and signature == self._reader_signature:
                held_checked_ms = time.monotonic_ns() // 1_000_000
                rows = self._policy.snapshot(held_checked_ms,
                    verify_cockpit=self._cockpit_verification_enabled(signature[0]))
                held = screen_help.held_label(rows, labels)
        if held and current():
            label, age_ms = held
            age_ms += time.monotonic_ns() // 1_000_000 - held_checked_ms
            if age_ms < freshness_ms:
                return screen_help.result(label.entry["meaning"], label=label, packs=packs, age_ms=age_ms)
        if definition is not None:
            return definition
        if not labels:
            return screen_help.result("I don't have an explanation for this display yet.")
        reader, secret_name = signature
        structured = reader.terminal_ocr or all(label.needs_ship_overview for label in labels)
        if structured:
            labels = [label for label in labels
                      if label.pack.pack.scope["screen_kind"] in {"helmet_hud", "mfd_page"}]
            if not labels:
                return screen_help.result("Tell me the exact wording and I can look it up.")
            prompt = build_prompt({"incapacitation"}) if all(
                label.text == "YOU ARE INCAPACITATED" for label in labels) else _PROMPT
        else:
            prompt = screen_help.reading_prompt(labels)
        if not self._capture_slot.acquire(blocking=False):
            return screen_help.result("I'm already reading the display. Ask me again in a moment.")
        try:
            sees_images = (getattr(self.wingman.ai, "sees_images", None)
                           if reader.provider == "wingman" else None)
            if callable(sees_images) and await self._owned(sees_images(), 10) is False:
                return screen_help.result("The selected model can't read images.")
            api_key = None
            if secret_name:
                api_key = await self._owned(self.wingman.secrets.retrieve(secret_name), 10)
                if not api_key:
                    return screen_help.result("The selected display reader needs its saved key.")
            if not current():
                return screen_help.result("The display changed while I was checking.")
            captured = time.monotonic_ns() // 1_000_000
            deadline_ms = captured + freshness_ms
            encoded = await self._capture_image(window, current, lossless=reader.lossless_ocr,
                                                deadline_ms=deadline_ms)
            if encoded is None or not current():
                return screen_help.result("The display changed while I was checking.")
            if time.monotonic_ns() // 1_000_000 >= deadline_ms:
                raise _CaptureExpired
            visible = await self._request_image(reader, prompt, encoded,
                                                api_key=api_key, deadline_ms=deadline_ms)
        except _CaptureExpired:
            return screen_help.result("I couldn't read the display in time.")
        except Exception:
            return screen_help.result("I couldn't read the display just now.")
        finally:
            self._capture_slot.release()
        age_ms = time.monotonic_ns() // 1_000_000 - captured
        if age_ms >= freshness_ms:
            return screen_help.result("I couldn't confirm that warning in time.", age_ms=age_ms)
        if structured:
            label = screen_help.match_structured_warning(visible, labels)
        else:
            overview = [label for label in labels if label.needs_ship_overview]
            label = screen_help.match_structured_warning(visible, overview) if overview else None
            if label is None:
                label = screen_help.match_visible(visible, labels)
        display_is_current = current()
        age_ms = time.monotonic_ns() // 1_000_000 - captured
        if not display_is_current or age_ms >= freshness_ms:
            return screen_help.result("I couldn't confirm that warning in time.", age_ms=age_ms)
        if label is None:
            return screen_help.result("I couldn't identify that label. What words do you see?", age_ms=age_ms)
        return screen_help.result(label.entry["meaning"], label=label, packs=packs, age_ms=age_ms)

    @tool(name="wilma_report_warning",
          description=("On an explicit player request, report Wilma's last warning as wrong, late "
                       "or repeated, or report a missed warning. For missed, put what the player "
                       "saw in note. For other issues, note is optional. Saves feedback locally."))
    async def wilma_report_warning(self, issue: str, note: str | None = None) -> str:
        if type(issue) is not str or issue not in FEEDBACK_ISSUES:
            return "Choose wrong, late, repeated, or missed."
        if note is not None and (type(note) is not str or len(note) > 300):
            return "Keep the warning correction to 300 characters or fewer."
        if issue == "missed":
            if not note or not note.strip():
                return "What did you see that Wilma should have announced?"
            with self._state_lock:
                running = bool(self._thread and self._thread.is_alive() and not self._stopping)
                muted = self._muted
                source = self._screen_source()
            try:
                await asyncio.to_thread(
                    record_missed_warning, self.get_generated_files_dir(),
                    note.strip(), utc_timestamp(),
                    monitor_running=running, muted=muted,
                    screen_source=source if source in ("game", "video_playback") else "unknown",
                )
            except (OSError, sqlite3.Error):
                return "Wilma could not save the warning report locally."
            return "Wilma saved the missed warning you described for review."
        with self._state_lock:
            warning = self._last_warning
        if warning is None:
            return "Wilma has no confirmed warning submission from this watch to report."
        try:
            saved = await asyncio.to_thread(record_feedback, self.get_generated_files_dir(),
                                            warning.submission, issue, (note or "").strip() or None)
        except (OSError, sqlite3.Error):
            return "Wilma could not save the warning report locally."
        return ("Wilma saved your warning report for review." if saved
                else "Wilma already has a report for that warning.")

    def _warning_history(self, now_ms: int) -> tuple[str, int] | None:
        warning = self._last_warning
        if warning is None or now_ms < warning.confirmed_ms:
            return None
        return warning.line, now_ms - warning.confirmed_ms

    def _status_text(self):
        available = self._policy.availability(now_ms=time.monotonic_ns() // 1_000_000)
        reading = (_spoken(available["reading"])
                   if available["reading"] and self._reading_scope_current() else "")
        status = _PLAIN.get(self._status, self._status)
        reader = self._reader_signature[0]
        detail = self._image_detail
        if reader.lossless_ocr:
            detail = "lossless PNG"
        elif self._using_stock_detail:
            detail = "stock (high exceeded this reader's context)"
        text = (f"Wailing Wilma: {status}; {'muted' if self._muted else 'unmuted'}; "
                f"image detail: {detail}; "
                f"reader: {reader.provider}; "
                f"reading now: {reading or 'nothing'}")
        if self._waterfall_route:
            text += "; last Waterfall route: " + self._waterfall_route
        if available["muted"]:
            text += "; muted for now: " + _spoken(available["muted"])
        if self._policy.voice_low:
            text += "; warning point changed for now: " + ", ".join(
                f"{_SPOKEN.get(c, c)} {v:g}%" for c, v in sorted(self._policy.voice_low.items()))
        off_categories = tuple(available["off"]) + tuple(
            category for category in OTHER_CATEGORIES
            if category in PERSONAL_STATUS_CATEGORIES
            and category not in self._policy.personal_status_categories
            and category not in available["off"]
        )
        if not self._policy.life_support_demand_enabled and "life_support_demand" not in off_categories:
            off_categories += ("life_support_demand",)
        if off_categories:
            text += "; off in settings: " + _spoken(off_categories)
        if self._policy.confirmations != DEFAULT_CONFIRMATIONS:
            text += f"; fresh readings needed for a warning: {self._policy.confirmations}"
        if self._screen_source() == "video_playback":
            text += "; test mode: reading a video window, not the game"
        return text + "."

    @tool(name="wilma_mute", description="Mute or unmute Wailing Wilma warnings.")
    async def wilma_mute(self, muted: bool) -> str:
        with self._state_lock:
            self._muted = muted
            if muted:
                self._cancel_landing_line(self._landing)
                self._policy.withdraw_warning_attempt()
                self._announced_reader_down = self._reader_down is True
                self._reader_notice_epoch += 1
        return "Wailing Wilma muted." if muted else "Wailing Wilma unmuted."

    @tool(name="wilma_mute_category",
          description=("Mute or unmute one kind of Wailing Wilma warning until changed "
                       "again: shields, components, fuel, quantum fuel, oxygen, suit oxygen, hydration, nutrition, "
                       "blood loss, high pressure, incapacitation, thermal exposure, life support demand, "
                       "life support system, hull, "
                       "armor, power, heat, environment, EMP or fire. "
                       "Saved settings are unchanged."))
    async def wilma_mute_category(self, category: str, muted: bool) -> str:
        name = _heard_category(category)
        if name is None or type(muted) is not bool:
            return ("Wailing Wilma did not change anything. Say one of: shields, components, "
                    "fuel, quantum fuel, oxygen, suit oxygen, hydration, nutrition, blood loss, "
                    "high pressure, incapacitation, thermal exposure, life support demand, life support system, "
                    "hull, armor, power, heat, environment, "
                    "EMP or fire.")
        with self._state_lock:
            if name == "suit_oxygen" and not muted and name not in self._policy.category_thresholds:
                return "Wailing Wilma suit oxygen warnings are still off in saved settings."
            if name == "life_support_demand" and not muted and not self._policy.life_support_demand_enabled:
                return "Wailing Wilma life support demand warnings are still off in saved settings."
            if (name in PERSONAL_STATUS_CATEGORIES and not muted
                    and name not in self._policy.personal_status_categories):
                return f"Wailing Wilma {_SPOKEN.get(name, name)} warnings are still off in saved settings."
            self._policy.mute_for_now(name, muted)
            spoken = _SPOKEN.get(name, name)
            if not muted:
                if name in self._policy.muted_categories:
                    return f"Wailing Wilma {spoken} warnings are still off in saved settings."
                return f"Wailing Wilma {spoken} warnings unmuted."
        return f"Wailing Wilma {spoken} warnings muted until you unmute them."

    @tool(name="wilma_warn_at",
          description=("Change the low-level warning point for one percentage warning "
                       "(shields, components, fuel, quantum fuel, oxygen, suit oxygen, hull or armor) "
                       "until reset or Wingman reloads. Percent 0 restores the saved level. "
                       "Saved settings are unchanged."))
    async def wilma_warn_at(self, category: str, percent: float) -> str:
        name = _heard_category(category)
        if (name is None or name in _NOT_PERCENT
                or type(percent) not in (int, float)):
            return ("Wailing Wilma did not change anything. Say one of: shields, components, "
                    "fuel, quantum fuel, oxygen, suit oxygen, hull or armor, and a percentage.")
        spoken = _SPOKEN.get(name, name)
        try:
            with self._state_lock:
                if name == "suit_oxygen" and name not in self._policy.category_thresholds:
                    return "Wailing Wilma suit oxygen warnings are still off in saved settings."
                low, _critical = self._policy.set_low_for_now(
                    name, None if percent == 0 else percent)
        except ValueError:
            with self._state_lock:
                critical = self._policy.levels(name)[1]
            return (f"Wailing Wilma did not change anything. The {spoken} warning point "
                    f"must be between {critical:g} and 100 percent.")
        if percent == 0:
            return f"Wailing Wilma {spoken} warnings are back to {low:g} percent."
        return f"Wailing Wilma will warn about {spoken} at {low:g} percent until you reset it."

    @tool(name="wilma_review_adjustment",
          description=("For an explicit request for one engineering adjustment, start its "
                       "spoken confirmation review or show its owner review link. Actions: "
                       "front_shields, rear_shields, left_shields, "
                       "right_shields, top_shields, bottom_shields, weapons_power_down, "
                       "weapons_power_up, shield_power_up, shield_power_down, "
                       "engines_power_up, engines_power_down, reset_power, reset_shields. "
                       "Use last_alerted_shield "
                       "only when the player explicitly refers to the last spoken shield "
                       "warning. Clarify other unnamed targets. A warning alone is never an order. "
                       "The companion must receive physical player confirmation before it "
                       "can apply a spoken review."))
    async def wilma_review_adjustment(self, adjustment: str) -> str:
        if self._screen_source() == "video_playback":
            return "Engineering adjustments are unavailable in video test mode."
        if adjustment == "last_alerted_shield":
            with self._state_lock:
                face = None
                if not self._muted and self._reading_scope_current():
                    face = self._policy.last_alerted_shield(time.monotonic_ns() // 1_000_000)
                else:
                    self._policy.clear_warning_reference()
            if face is None:
                return "Please name the shield face you want to increase."
            face = {"port": "left", "starboard": "right"}.get(face, face)
            adjustment = f"{face}_shields"
        action_id = _ENGINEERING_REVIEW_ACTIONS.get(adjustment) if type(adjustment) is str else None
        if action_id is None:
            return "Ask for one supported adjustment and name the system or shield face."
        tools = getattr(self.wingman, "tools", None)
        has = getattr(tools, "has", None)
        source = getattr(tools, "source", None)
        invoke = getattr(tools, "invoke", None)
        if (callable(has) and callable(source) and callable(invoke)
                and has(_SPOKEN_ENGINEERING_REVIEW)
                and source(_SPOKEN_ENGINEERING_REVIEW) == "StarCitizenComputer"):
            result = await invoke(_SPOKEN_ENGINEERING_REVIEW, {"adjustment": adjustment})
            if result.skill == "StarCitizenComputer" and result.response:
                return result.response
            return "I couldn't verify the engineering review. Check the ship before trying again."
        link = _owner_review_link(
            self.retrieve_custom_property_value("engineering_owner_page", []), action_id,
        )
        if link is None:
            return "Set the local Engineering owner page in Wailing Wilma settings first."
        show_dialog = getattr(getattr(self.wingman, "ui", None), "show_dialog", None)
        if not callable(show_dialog):
            return "This Wingman version cannot open the engineering review dialog."
        try:
            shown = await show_dialog(
                "Review one engineering adjustment",
                f"[Select the requested adjustment]({link}) in your open owner panel. "
                "Review the current reading there, then choose Apply if you still want the change.",
            )
        except (AttributeError, OSError, RuntimeError):
            shown = False
        if shown is not True:
            return ("I couldn't show the review link. "
                    "Open your owner panel and select the adjustment under Engineering.")
        return "The engineering review link is ready. Nothing has been applied."

    def _reset_policy(self):
        with self._state_lock:
            self._policy.reset()
            self._reader_recovery_checks = 0
            self._waterfall_route = None

    def _lose_reading(self):
        with self._state_lock:
            self._policy.lose_reading()
            self._reader_recovery_checks = 0

    def _expire_reader_reply(self) -> bool:
        self._lose_reading()
        self._status = "vision response too old; use a faster model or adjust reading age"
        return True

    def _reading_scope_current(self):
        if self._scope is None:
            return False
        window, _ = self._window()
        if (window is None
                or self._scope != window.scope + ":" + str(self._context(window).fingerprint)):
            return False
        try:
            return self._read_reader() == self._reader_signature
        except ValueError:
            return False

    @staticmethod
    def _telemetry_source_current(source, *, release_default=True):
        return (getattr(source, "released", release_default) is True
                and getattr(source, "available", False) is True
                and getattr(source, "live", True) is not False)

    def _telemetry_seat(self):
        """Bind the current seat to the facade that supplied its fresh snapshot."""
        try:
            telemetry = self.wingman.sc_telemetry
            if self._telemetry_source_current(telemetry):
                seat = self._seat_signature(telemetry.state())
                if (seat is not None and self._telemetry_source_current(telemetry)
                        and self.wingman.sc_telemetry is telemetry):
                    return telemetry, seat
        except Exception:
            return None  # Optional on older hosts or when the stream stops.
        return None

    def _current_telemetry_vehicle(self) -> dict | None:
        return self._current_telemetry_subject(self._telemetry_spaceship)

    def _current_telemetry_subject(self, read_subject) -> dict | None:
        if self._screen_source() != "game" or self._unloading or self.is_unloaded:
            return None
        try:
            telemetry = self.wingman.sc_telemetry
            if not self._telemetry_source_current(telemetry, release_default=False):
                return None
            window, _ = self._window()
            if window is None:
                return None
            before = read_subject(telemetry)
            if (before is None or self.wingman.sc_telemetry is not telemetry
                    or not self._telemetry_source_current(telemetry, release_default=False)):
                return None
            after = read_subject(telemetry)
            if after is None or before[0] != after[0]:
                return None
            current, _ = self._window()
            if (current is None or current.scope != window.scope
                    or self.wingman.sc_telemetry is not telemetry
                    or not self._telemetry_source_current(telemetry, release_default=False)
                    or self._screen_source() != "game" or self._unloading or self.is_unloaded):
                return None
            return after[1]
        except Exception:
            return None

    def _telemetry_briefing(self, telemetry):
        state = telemetry.state()
        seat = self._seat_signature(state)
        if seat is None:
            return None
        vehicle = state.get("vehicle") if seat[0] == "seated" and seat[3] == "spaceship" else None
        return (seat, vehicle.get("instance_id") if vehicle else None), (state["player"], vehicle)

    def _telemetry_player(self, telemetry):
        state = telemetry.state()
        seat = self._seat_signature(state)
        if seat is None:
            return None
        player = state["player"]
        return (seat, player["locomotion"]), player

    def _telemetry_spaceship(self, telemetry):
        snapshot = self._flight_snapshot(telemetry)
        if snapshot:
            return snapshot[0], snapshot[1]["vehicle"]
        return None

    def _flight_snapshot(self, telemetry):
        state = telemetry.state()  # The public facade excludes stale frames.
        seat = self._seat_signature(state)
        if seat is None or seat[0] != "seated":
            return None
        vehicle = state.get("vehicle")
        if (not isinstance(vehicle, dict) or vehicle.get("type") != "spaceship"
                or not isinstance(vehicle.get("name"), str) or not vehicle["name"].strip()):
            return None
        return (seat, vehicle.get("instance_id")), state

    def _telemetry_hydrogen(self) -> float | None:
        vehicle = self._current_telemetry_vehicle()
        instruments = vehicle.get("instruments") if vehicle is not None else None
        fuel = instruments.get("hydrogen_fuel") if isinstance(instruments, dict) else None
        # Core normalizes a missing instrument to 0. An empty tank therefore
        # still needs independent evidence, such as the existing screen read.
        if type(fuel) not in (int, float) or not 0 < fuel <= 1:
            return None
        return fuel * 100

    @staticmethod
    def _seat_signature(state):
        player = state.get("player") if isinstance(state, dict) else None
        if not isinstance(player, dict):
            return None
        mode = player.get("locomotion")
        if mode in ("on_foot", "eva"):
            return ("off_seat", mode)
        if mode != "seated":
            return None
        vehicle = state.get("vehicle")
        vehicle = vehicle if isinstance(vehicle, dict) else {}
        name = vehicle.get("name")
        vehicle_type = vehicle.get("type")
        if not isinstance(name, str) or not name.strip() or vehicle_type not in ("ground", "gravlev", "spaceship"):
            vehicle_type = None
        seat = player.get("seat")
        role = player.get("crew_role")
        return ("seated", seat if isinstance(seat, str) else None,
                name if isinstance(name, str) else None, vehicle_type,
                role if role in ("pilot", "gunner", "crew") else None)

    def _observe_seat(self, source, seat):
        if seat is None:
            source = None
        if source is not self._observed_seat_source or seat != self._observed_seat:
            self._observed_seat_source = source
            self._observed_seat = seat
            self._observed_seat_since = time.time()
            self._ground_seat = False
            self._seat_revision += 1

    def _on_ground_vehicle_entered(self, event, source, token):
        with self._state_lock:
            if (self._seat_token is not token or self._ground_seat
                    or self._screen_source() != "game"):
                return
            observation = self._telemetry_seat()
            if observation is None:
                return
            current_source, seat = observation
            if (current_source is not source or source is not self._observed_seat_source
                    or seat != self._observed_seat or seat[0] != "seated"):
                return
            _, seat_name, vehicle_name, vehicle_type, _ = seat
            if not seat_name or vehicle_name or vehicle_type is not None:
                return
            prefix, marker, _ = seat_name.partition("_SCItem")
            details = getattr(event, "data", None)
            occurred = getattr(event, "time", None)
            if (not marker or not prefix or not isinstance(details, Mapping)
                    or details.get("vehicle") != prefix.replace("_", " ")
                    or type(occurred) not in (int, float)
                    or occurred < self._observed_seat_since
                    or not 0 <= (time.time() - occurred) * 1000 < self._policy.freshness_ms):
                return
            # The supplier derives this event from an untyped seat. Use it only
            # for this seat interval. It cannot itself prove a visible warning.
            self._ground_seat = True
            self._seat_revision += 1

    def _seat_event_source(self):
        if self._screen_source() != "game":
            return None
        try:
            source = getattr(self.wingman, "sc_telemetry", None)
            if getattr(source, "released", False) is True and callable(getattr(source, "on_state", None)):
                return source
        except Exception:
            pass  # The direct observation path still handles unavailable telemetry.
        return None

    def _seat_subscription_due(self, source) -> bool:
        return (source is not self._seat_subscription_source
                or (self._seat_retry_after_ns is not None
                    and time.monotonic_ns() >= self._seat_retry_after_ns))

    def _follow_telemetry_seats(self, generation):
        with self._state_lock:
            if generation != self._generation or self._seat_loop is None:
                return
            source = self._seat_event_source()
            if not self._seat_subscription_due(source):
                return
            retrying = source is self._seat_subscription_source
            self._unfollow_telemetry_seats()
            if source is None:
                return
            self._seat_subscription_source = source
            self._seat_token = token = object()

            def update(state):
                with self._state_lock:
                    if (self._seat_token is token and self._screen_source() == "game"
                            and getattr(self.wingman, "sc_telemetry", None) is source):
                        seat = (self._seat_signature(state)
                                if self._telemetry_source_current(source) else None)
                        self._observe_seat(source, seat)

            try:
                # Core coalesces deliveries; only a delivered or directly read
                # snapshot can establish a transition.
                self._seat_subscription = source.on_state(update, interval=0.2)
            except Exception as error:
                self._seat_token = None  # Preserve direct snapshot and vision fallback.
                self._seat_retry_after_ns = time.monotonic_ns() + _SEAT_SUBSCRIPTION_RETRY_NS
                if not retrying:
                    self.log.error(f"Wailing Wilma could not follow seat updates: {type(error).__name__}.",
                                   server_only=True)
                return
            on = getattr(source, "on", None)
            if callable(on):
                try:
                    self._ground_seat_subscription = on(
                        "ground_vehicle_entered",
                        lambda event: self._on_ground_vehicle_entered(event, source, token),
                    )
                except Exception as error:
                    self.log.error(f"Wailing Wilma could not follow ground seats: {type(error).__name__}.",
                                   server_only=True)

    def _unfollow_telemetry_seats(self):
        subscriptions = (self._seat_subscription, self._ground_seat_subscription)
        self._seat_subscription = self._ground_seat_subscription = None
        self._seat_subscription_source = self._seat_token = None
        self._seat_retry_after_ns = None
        if self._ground_seat:
            self._ground_seat = False
            self._seat_revision += 1
        for subscription in subscriptions:
            if subscription is not None:
                try:
                    subscription.unsubscribe()
                except Exception:
                    pass

    def _seat_feed_ready(self, generation) -> bool:
        with self._state_lock:
            if generation != self._generation:
                return False
            owner = self._seat_loop
            source = self._seat_event_source()
            if owner is None or not self._seat_subscription_due(source):
                return True
            if owner is asyncio.get_running_loop():
                self._follow_telemetry_seats(generation)
            elif owner.is_running():
                try:
                    # The supplier creates an asyncio task on Core's loop.
                    owner.call_soon_threadsafe(self._follow_telemetry_seats, generation)
                except RuntimeError:
                    pass  # Closed while scheduling; retain direct observation.
                else:
                    # Wait for a new feed. A retry on the current feed can use its snapshots.
                    return source is self._seat_subscription_source
            return True

    def _context(self, window=None):
        if self._screen_source() == "video_playback":
            with self._state_lock:
                self._ship_exit_veto = None
            return _CaptureContext("video_playback")
        with self._state_lock:
            source = getattr(self.wingman, "sc_gamelog", None)
            stable, aboard = self._ship_log_context(source, window)
            observation = self._telemetry_seat()
            telemetry, seat = observation if observation is not None else (None, None)
            self._observe_seat(telemetry, seat)
            seat_revision = self._seat_revision
            seated = bool(seat and seat[0] == "seated")
            vehicle_type = (seat[3] or ("ground" if self._ground_seat else None)) if seated else None
            identity = self._ship_log_identity(stable)
            if identity != getattr(self, "_ship_event_identity", None):
                self._ship_exit_veto = None
                self._ship_event_identity = identity
            veto = getattr(self, "_ship_exit_veto", None)
            log_off_seat = False
            if veto is not None:
                try:
                    raw = json.dumps(stable, sort_keys=True, default=str).encode()
                    log_fingerprint = hashlib.sha256(raw).hexdigest()
                    age = time.time() * 1000 - veto["event_ms"]
                    now_ns = time.monotonic_ns()
                    elapsed_ns = now_ns - veto["received_ns"]
                    valid = (seat is None and self._ship_events_active(source)
                             and source.available is True
                             and log_fingerprint == veto["context"]
                             and isinstance(aboard, dict) and aboard.get("value") is False
                             and aboard.get("source_occurrence") == veto["occurrence"]
                             and 0 <= age < self._policy.freshness_ms
                             and 0 <= elapsed_ns
                             and elapsed_ns / 1_000_000 + veto["source_age_ms"]
                             < self._policy.freshness_ms
                             and now_ns < veto["deadline_ns"])
                except Exception:
                    valid = False
                if valid:
                    log_off_seat = True
                else:
                    self._ship_exit_veto = None
        if seat_revision:
            stable = dict(stable or {}, telemetry_seat=seat, telemetry_seat_revision=seat_revision)
        raw = json.dumps(stable, sort_keys=True, default=str).encode()
        off_seat = (seat is not None and seat[0] == "off_seat") or log_off_seat
        return _CaptureContext(hashlib.sha256(raw).hexdigest(), off_seat,
                               seated, seat_revision, vehicle_type)

    def _ship_log_context(self, source, window=None):
        try:
            if source is None:
                return None, None
            if window is None:
                window, _ = self._window()
            state = instruments.log_state(source, window)
            # Core also includes observations/timestamps and changing missions.
            # Those are not a new ship/session and must not reset every fight sample.
            # The public game-log state has no seat identity; do not invent one.
            keys = ("environment", "generation", "session_key", "player_name", "player_geid",
                    "shard", "ship", "ship_class", "ship_owner", "aboard_ship", "own_ship")
            stable = {key: state.get(key) for key in keys} if isinstance(state, dict) else None
            observations = state.get("observations") if stable is not None else None
            aboard = observations.get("aboard_ship") if isinstance(observations, dict) else None
            if (isinstance(aboard, dict) and aboard.get("certainty") == "last_observed"
                    and aboard.get("value") is stable["aboard_ship"]
                    and isinstance(aboard.get("source_occurrence"), str)):
                # A leave and rejoin can end with the same scalar ship/session state.
                stable["aboard_ship_occurrence"] = aboard["source_occurrence"]
            return stable, aboard
        except Exception:
            return None, None

    @staticmethod
    def _ship_log_identity(stable):
        if (not isinstance(stable, dict)
                or any(not isinstance(stable.get(key), str) or not stable[key]
                       for key in ("environment", "generation", "session_key"))
                or not any(isinstance(stable.get(key), str) and stable[key]
                           for key in ("player_name", "player_geid"))):
            return None
        return tuple(stable.get(key) for key in (
            "environment", "generation", "session_key", "player_name", "player_geid", "shard"))

    def _end_landing(self):
        watch, self._landing = self._landing, None
        if watch is None:
            return
        owner = watch["owner"]
        if owner is not asyncio.get_running_loop() and owner.is_running():
            try:
                owner.call_soon_threadsafe(self._detach_approach, watch)
                return
            except RuntimeError:
                pass  # The loop closed after the live check.
        self._detach_approach(watch)

    def _detach_approach(self, watch):
        if watch.get("deadline") is not None:
            watch["deadline"].cancel()
        self._cancel_landing_line(watch)
        try:
            watch["subscription"].unsubscribe()
        except Exception:
            # Revoke the token even if a retiring host cannot unsubscribe.
            self.log.error("Wilma could not detach the landing feed.", server_only=True)

    @staticmethod
    def _cancel_landing_line(watch):
        voice = watch.get("voice") if watch is not None else None
        if voice is not None and not voice.done():
            loop = voice.get_loop()
            if loop is asyncio.get_running_loop():
                voice.cancel()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(voice.cancel)

    def _expire_approach(self, watch):
        with self._state_lock:
            if self._landing is watch:
                self._end_landing()

    @staticmethod
    def _airborne_pilot(state):
        return (isinstance(state, dict) and isinstance(state.get("player"), dict)
                and state["player"].get("crew_role") == "pilot"
                and isinstance(state.get("vehicle"), dict)
                and state["vehicle"].get("landed") is False
                and isinstance(state.get("derived"), dict)
                and state["derived"].get("in_jump") is False
                and state["derived"].get("player_down") is False)

    def _approach_feed(self, source):
        return (not self._unloading and not self.is_unloaded and self._screen_source() == "game"
                and getattr(self.wingman, "sc_telemetry", None) is source
                and self._telemetry_source_current(source, release_default=False)
                and getattr(source, "live", None) is True)

    def _pilot_instruments(self, source):
        if not self._approach_feed(source):
            return None
        window, _ = self._window()
        if window is None:
            return None
        snapshot = self._flight_snapshot(source)
        if snapshot is None:
            return None
        (seat, ship), state = snapshot
        if not self._airborne_pilot(state) or not self._approach_feed(source):
            return None
        return _Approach(window.scope, seat, ship), state

    @tool(name="wilma_landing_watch",
          description="Only when asked to start or stop landing height callouts for one approach. "
                      "Use wilma_state for one landing check. No screenshots or controls.")
    async def wilma_landing_watch(self, enabled: bool) -> str:
        # Tool turns can run on short-lived threads. Registration and the
        # backstop timer belong on the profile loop with Core's subscription.
        owner = self._profile_loop
        if owner is not None and owner.is_running() and owner is not asyncio.get_running_loop():
            pending = self.wilma_landing_watch(enabled)
            try:
                result = asyncio.run_coroutine_threadsafe(pending, owner)
            except RuntimeError:
                pending.close()
                return "The landing feed is offline."
            return await asyncio.wrap_future(result)
        with self._state_lock:
            if type(enabled) is not bool:
                return "Should I start or stop landing callouts?"
            if not enabled:
                self._end_landing()
                return "Landing callouts off."
            if self._muted:
                return "Unmute Wilma first."
            unavailable = "I need a live pilot seat and a valid radar height for landing callouts."
            try:
                source = getattr(self.wingman, "sc_telemetry", None)
                current = self._pilot_instruments(source)
                if not current or "clearance" not in instruments.flight_values(current[1]):
                    self._end_landing()
                    return unavailable
                identity, state = current
                if (self._landing and self._landing["identity"] == identity
                        and self._landing["source"] is source
                        and 0 <= time.monotonic() - self._landing["heights"].started < 300):
                    return "Landing callouts already armed."
                self._end_landing()
                watch = {"identity": identity, "source": source,
                         "owner": asyncio.get_running_loop(),
                         "heights": instruments.LandingCallouts(state, time.monotonic())}

                # Core wraps awaitable callbacks in asyncio.wait_for. On 3.11 a
                # callback that ends its own subscription can then cancel the
                # parent just as the child returns and leave the poll running.
                # Stay in the polling task. Only speech needs a separate task.
                def update(delivered):
                    self._landing_update(watch, delivered)

                watch["subscription"] = source.on_state(update, interval=0.2)
                self._landing = watch
                # Core emits a disconnect only after the subscriber has received
                # its first live frame. Bound the subscription even if none arrive.
                watch["deadline"] = asyncio.get_running_loop().call_later(
                    300, self._expire_approach, watch)
            except Exception:
                self._end_landing()
                return unavailable
        return "Landing callouts armed. Radar height in meters."

    def _landing_update(self, watch, delivered):
        # Core polls serially. A long utterance must not block seat, signal
        # loss or touchdown checks. Consume busy crossings without a queue.
        with self._state_lock:
            if watch is not self._landing:
                return
            try:
                source = watch["source"]
                current = self._pilot_instruments(source)
                now = time.monotonic()
                heights = watch["heights"]
                if (not current or current[0] != watch["identity"]
                        or not self._airborne_pilot(delivered)
                        or self._seat_signature(delivered) != current[0].seat
                        or delivered["vehicle"].get("instance_id") != current[0].ship
                        or not 0 <= now - heights.started < 300):
                    self._end_landing()
                    return
                line = heights.observe(current[1], now)
                voice = watch.get("voice")
                if (not line or self._busy() or (voice and not voice.done())
                        or (self._speech_task and not self._speech_task.done())):
                    return
                watch["voice"] = asyncio.create_task(self._speak_height(watch, line, now))
            except Exception:
                self._end_landing()
                return

    async def _speak_height(self, watch, line, sampled):
        try:
            with self._state_lock:
                if (watch is not self._landing or self._busy()
                        or not 0 <= time.monotonic() - sampled <= 0.25):
                    return
                current = self._pilot_instruments(watch["source"])
                if not current or current[0] != watch["identity"]:
                    self._end_landing()
                    return
                readings = instruments.flight_values(current[1])
                if "clearance" not in readings or readings.get("vertical", 0) >= 0:
                    return
            # BACKGROUND returns false when occupied. Never interrupt the pilot
            # or retry a height that is already behind the ship.
            async with asyncio.timeout(10):
                await self.wingman.tts.speak(line, priority=SpeechPriority.BACKGROUND)
        except Exception as exc:
            self.log.error(f"Wilma height callout failed: {type(exc).__name__}.",
                           server_only=True)

    @command_action(label="Speak Wilma landing check", respond="speak",
                    description="Read gear, radar height and vertical speed without a screenshot.")
    async def speak_landing(self) -> str:
        return await self.wilma_state("landing check")

    @command_action(label="Speak Wilma log recap", respond="speak",
                    description="Read up to three recent events from this game session.")
    async def speak_log_recap(self) -> str:
        return self._log_recap()

    def _data_check(self):
        if self._screen_source() != "game":
            return "Video playback mode. Game data is separate."
        if self._unloading or self.is_unloaded:
            return "Wilma is offline."
        window, _ = self._window()
        log = "Waiting for the game log."
        try:
            source = self.wingman.sc_gamelog
            if source.available is False:
                log = "Game log reader off."
            elif source.available is True:
                state = instruments.log_state(source, window)
                branch = state.get("environment") if isinstance(state, dict) else None
                if branch in instruments.ENVIRONMENTS:
                    log = (f"{branch} game log detected." if window is not None else
                           f"Last log was {branch}. Waiting for the game in front.")
                elif window is not None and instruments.game_branch(window):
                    log = f"Waiting for the {instruments.game_branch(window)} log."
        except Exception:
            pass
        connection = self._connection_status()
        return log + (connection or " No live instrument feed.")

    def _log_recap(self):
        unavailable = "I can't confirm recent events for this session."
        if self._screen_source() != "game" or self._unloading or self.is_unloaded:
            return unavailable
        try:
            window, _ = self._window()
            source = self.wingman.sc_gamelog
            if window is None or source.available is not True:
                return unavailable
            state = instruments.log_state(source, window)
            identity = self._ship_log_identity(state)
            if identity is None or state["environment"] not in instruments.ENVIRONMENTS:
                return unavailable
            events = source.recent(limit=64, types=set(instruments.LOG_TYPES))
            answer = instruments.recap(events, state["environment"], time.time())
            latest = instruments.log_state(source, window)
            current, _ = self._window()
            if (current is not None and current.scope == window.scope
                    and self.wingman.sc_gamelog is source and source.available is True
                    and self._ship_log_identity(latest) == identity
                    and self._screen_source() == "game"
                    and not self._unloading and not self.is_unloaded):
                return answer
        except Exception:
            pass
        return unavailable

    def _recent_log_event(self, kind, label):
        from datetime import datetime
        unknown = f"I can't confirm {label} in the last minute."
        if self._screen_source() != "game" or self._unloading or self.is_unloaded:
            return unknown
        try:
            source = self.wingman.sc_gamelog
            window, _ = self._window()
            if window is None or source.available is not True:
                return unknown
            state = instruments.log_state(source, window)
            identity = self._ship_log_identity(state)
            if identity is None:
                return unknown
            event = state["observations"][kind]
            if (event.get("value") is not True or event.get("certainty") != "last_observed"
                    or not isinstance(event.get("source_occurrence"), str)
                    or not event["source_occurrence"].strip()):
                return unknown
            stamp = self._ship_event_time_ms(datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")))
            latest = instruments.log_state(source, window)
            current, _ = self._window()
            if (stamp is None or current is None or current.scope != window.scope
                    or self.wingman.sc_gamelog is not source or source.available is not True
                    or self._ship_log_identity(latest) != identity or self._screen_source() != "game"
                    or latest["observations"][kind] != event):
                return unknown
            age = (time.time() * 1000 - stamp) / 1000
            if 0 <= age < 60:
                when = "just now" if age < 1 else f"{int(age)} second{'s' if age >= 2 else ''} ago"
                return f"Game log recorded {label} {when}. Current condition unconfirmed."
        except Exception:
            return unknown
        return unknown

    def _ship_events_active(self, source):
        thread = self._thread
        return (getattr(self, "_ship_event_token", None) is not None
                and source is getattr(self, "_ship_event_source", None)
                and self._generation == getattr(self, "_ship_event_generation", None)
                and not self._stopping and not self._unloading
                and thread is not None and thread.is_alive())

    @staticmethod
    def _ship_event_time_ms(value):
        from datetime import datetime
        if not isinstance(value, datetime) or value.utcoffset() is None:
            return None
        return value.timestamp() * 1000

    def _on_ship_context_event(self, event, token):
        from datetime import datetime
        # Core's public GameEvent has time/environment/status/data, but no source
        # occurrence. Bind it to the current observation's matching timestamp.
        with self._state_lock:
            if token is not getattr(self, "_ship_event_token", None):
                return
            source = getattr(self.wingman, "sc_gamelog", None)
            if (not self._ship_events_active(source)
                    or self._screen_source() == "video_playback"
                    or self._telemetry_seat() is not None
                    or getattr(event, "catching_up", None) is not False):
                return
            kind = getattr(event, "type", None)
            if kind not in ("ship_entered", "ship_exited"):
                return
            boarded = kind == "ship_entered"
            # Core queues each subscription separately. Neither event may change
            # the confirmed context unless its occurrence is still current.
            try:
                stable, aboard = self._ship_log_context(source)
                identity = self._ship_log_identity(stable)
                event_ms = self._ship_event_time_ms(getattr(event, "time", None))
                age = time.time() * 1000 - event_ms if event_ms is not None else -1
                data = getattr(event, "data", {})
                if (identity is None or identity != self._ship_event_identity
                        or source.available is not True
                        or getattr(event, "environment", None) != stable["environment"]
                        or getattr(event, "status", None) != "observed"
                        or data.get("action") != ("joined" if boarded else "left")
                        or not isinstance(data.get("ship_name"), str) or not data["ship_name"]
                        or stable.get("aboard_ship") is not boarded
                        or not isinstance(aboard, dict) or aboard.get("value") is not boarded
                        or aboard.get("certainty") != "last_observed"
                        or not isinstance(aboard.get("source_occurrence"), str)
                        or not aboard["source_occurrence"]
                        or self._ship_event_time_ms(datetime.fromisoformat(
                            aboard.get("timestamp", "").replace("Z", "+00:00"))) != event_ms
                        or event_ms < self._ship_event_started_ms
                        or not 0 <= age < self._policy.freshness_ms):
                    return
                if boarded:
                    self._ship_exit_veto = None
                    return
                raw = json.dumps(stable, sort_keys=True, default=str).encode()
                received_ns = time.monotonic_ns()
                self._ship_exit_veto = {
                    "context": hashlib.sha256(raw).hexdigest(),
                    "occurrence": aboard["source_occurrence"], "event_ms": event_ms,
                    "received_ns": received_ns, "source_age_ms": age,
                    "deadline_ns": received_ns
                    + int((self._policy.freshness_ms - age) * 1_000_000),
                }
            except Exception:
                return  # Missing/unknown public evidence cannot suppress a reading.

    def _follow_stock_events(self):
        self._unfollow_stock_events()
        try:
            self._seat_loop = asyncio.get_running_loop()
        except RuntimeError:
            self._seat_loop = None
        self._follow_telemetry_seats(self._generation)
        source = getattr(self.wingman, "sc_gamelog", None)
        on = getattr(source, "on", None)
        if not callable(on):
            return  # Older hosts: no deduplication, never fewer warnings.
        subscriptions = []
        try:
            subscriptions.append(on("fuel_low", self._on_stock_event))
            self._stock_subscription = tuple(subscriptions)
        except Exception:
            pass
        ship_subscriptions = []
        try:
            self._ship_event_token = token = object()
            self._ship_event_source = source
            self._ship_event_generation = self._generation
            self._ship_event_started_ms = int(time.time() * 1000)
            stable, _aboard = self._ship_log_context(source)
            self._ship_event_identity = self._ship_log_identity(stable)
            for kind, callback in (
                ("ship_exited", lambda event: self._on_ship_context_event(event, token)),
                ("ship_entered", lambda event: self._on_ship_context_event(event, token)),
            ):
                ship_subscriptions.append(on(kind, callback))
                self._stock_subscription = tuple(subscriptions + ship_subscriptions)
        except Exception:
            # Older suppliers may support fuel events but not both ship events.
            # A partial veto subscription is unusable; preserve independent fuel.
            self._ship_event_token = self._ship_event_source = self._ship_exit_veto = None
            self._stock_subscription = tuple(subscriptions)
            for item in ship_subscriptions:
                try:
                    item.unsubscribe()
                except Exception:
                    pass

    def _unfollow_stock_events(self):
        subscription, self._stock_subscription = self._stock_subscription, None
        self._ship_event_token = self._ship_event_source = self._ship_exit_veto = None
        self._seat_loop = None
        self._unfollow_telemetry_seats()
        for item in subscription or ():
            if item is None:
                continue
            try:
                item.unsubscribe()
            except Exception:
                pass

    def _on_stock_event(self, event):
        # A raw game-log event is not evidence that another skill spoke. Keep
        # Wilma's warning available unless the host exposes an announcement receipt.
        del event

    def _same(self, generation, scope, context):
        window, _ = self._window()
        if (generation != self._generation or window is None
                or window.scope != scope or self._context(window) != context):
            return False
        try:
            return self._read_reader() == self._reader_signature
        except ValueError:
            return False

    def _screen_source(self):
        value = self.retrieve_custom_property_value("screen_source", [])
        return "game" if value is None else value

    def _window(self):
        return foreground_game(source=self._screen_source())

    def _read_reader(self):
        return read_reader_settings(lambda name: self.retrieve_custom_property_value(name, []))

    def _cockpit_verification_enabled(self, reader):
        return (reader is not None and reader.provider == "local" and not reader.terminal_ocr
                and self.retrieve_custom_property_value("verify_cockpit_warnings", []) is True)

    def _busy(self):
        return (self._muted or self.wingman.conversation.user_busy
                or self.wingman.audio.is_playing_at_least(SpeechPriority.BACKGROUND))

    async def _owned(self, awaitable, timeout, *, bounded=False):
        # Most runtime calls keep the original contract: settle the owned worker
        # before returning or raising so callers can safely release its inputs.
        # Only first-use setup probes may opt into a bounded unknown result.
        task = asyncio.ensure_future(awaitable)
        if bounded:
            self._owned_tasks.add(task)

            def settled(done):
                self._owned_tasks.discard(done)
                if not done.cancelled():
                    try:
                        done.exception()
                    except Exception:
                        pass

            task.add_done_callback(settled)
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout)
        except TimeoutError:
            if bounded:
                return _OWNED_TIMEOUT  # Unknown status; the child remains owned.
            raise
        finally:
            if not bounded and not task.done():
                await asyncio.gather(task, return_exceptions=True)

    def _encode_capture(self, image, *, lossless=False):
        detail = self._image_detail
        if lossless:
            detail = "lossless"
        elif self._using_stock_detail:
            detail = "stock"
        if detail == "stock":
            return encode_capture(image, detail, vision_base64)
        # Older v3 hosts may not provide the optional priority helper.
        try:
            from services.thread_priority import below_normal_priority
        except ModuleNotFoundError as error:
            if error.name != "services.thread_priority":
                raise
            return encode_capture(image, detail, vision_base64)

        with below_normal_priority():
            return encode_capture(image, detail, vision_base64)

    async def _capture_image(self, window, current, *, lossless, deadline_ms, proof_scope=None):
        capture = asyncio.ensure_future(self.wingman.screen.capture(
            display=1, region=window.region, dxcam=False))
        try:
            image = await self._owned(capture, 10)
        except BaseException:
            # Cancellation can arrive before the assignment acquires the image.
            # _owned settled the capture; close its result even on that path.
            if capture.done() and not capture.cancelled() and capture.exception() is None:
                close = getattr(capture.result(), "close", None)
                if callable(close):
                    close()
            raise
        close = getattr(image, "close", None)
        try:
            if not current():
                return None
            if time.monotonic_ns() // 1_000_000 >= deadline_ms:
                raise _CaptureExpired

            def encode():
                if time.monotonic_ns() // 1_000_000 >= deadline_ms:
                    raise _CaptureExpired
                return self._encode_capture(image, lossless=lossless)

            encoded = await self._owned(asyncio.to_thread(encode), 10)
            if proof_scope is None:
                return encoded
            if callable(close):
                proof_scope.callback(close)
                close = None
            return encoded, image
        finally:
            # Stock capture returns a fresh PIL image. The owned worker settles
            # before releasing its pixels, including on cancellation.
            if callable(close):
                close()

    async def _request_image(
        self, reader, prompt, encoded, *, api_key, deadline_ms, diagnostics=None,
        client_factory=None, media_type=None, max_output_tokens=512,
    ):
        remaining = (deadline_ms - time.monotonic_ns() // 1_000_000) / 1000
        if remaining <= 0:
            raise TimeoutError
        if media_type is None:
            media_type = "png" if reader.lossless_ocr else "jpeg"
        image_url = f"data:image/{media_type};base64," + encoded
        if reader.provider == "wingman":
            request = asyncio.wait_for(
                self.wingman.ai.generate(
                    prompt,
                    system="Report visible text only; do not infer missing information.",
                    image=image_url,
                ),
                remaining,
            )
        else:
            request = read_image(
                reader, prompt, image_url, api_key=api_key, timeout_seconds=remaining,
                diagnostics=diagnostics, deadline_monotonic_seconds=deadline_ms / 1000,
                client_factory=client_factory, max_output_tokens=max_output_tokens,
            )
        return await self._owned(request, 30)

    async def _verify_cockpit_notices(self, notices, reader, proof_image, *, api_key, deadline_ms):
        guarded = {notice.key for notice in notices
                   if notice.key.partition(":")[0] in COCKPIT_VERIFIED_CAPTIONS}
        if not guarded:
            return notices
        verification_deadline = deadline_ms
        if any(notice.key not in guarded for notice in notices):
            # Leave a local dispatch interval for alerts already supported by this frame.
            verification_deadline -= _SPEECH_SUBMISSION_RESERVE_MS
        verified = frozenset()
        if proof_image is not None and time.monotonic_ns() // 1_000_000 < verification_deadline:
            def encode_proof():
                if time.monotonic_ns() // 1_000_000 >= verification_deadline:
                    return None
                return encode_cockpit_verification(proof_image)

            try:
                proof = await self._owned(asyncio.to_thread(encode_proof), 10)
                if proof is not None:
                    reply = await self._request_image(
                        reader, COCKPIT_VERIFICATION_PROMPT, proof, api_key=api_key,
                        deadline_ms=verification_deadline, media_type="png", max_output_tokens=105,
                    )
                    verified = cockpit_verification_keys(reply)
            except (OSError, ReaderUnavailable, ValueError):
                pass  # An unavailable verifier cannot confirm a cockpit caption.
        return tuple(notice for notice in notices
                     if notice.key not in guarded or notice.key in verified)

    @asynccontextmanager
    async def _ocr_client_factory(self, **options):
        if self._ocr_client is None:
            from httpx import AsyncClient

            if urlsplit(self._reader_signature[0].endpoint).scheme == "http":
                import ssl

                # This fixed, non-redirecting route never uses TLS. Keep
                # verification enabled without loading an unused trust store.
                options["verify"] = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            self._ocr_client = AsyncClient(**options)
        client = self._ocr_client
        try:
            yield client
        finally:
            client.cookies.clear()

    async def _close_ocr_client(self):
        client, self._ocr_client = self._ocr_client, None
        if client is not None:
            await client.aclose()

    async def _sample(self, generation) -> bool | None:
        """Return True when this attempt spent its frame budget."""
        with ExitStack() as proof_scope:
            return await self._sample_frame(generation, proof_scope)

    async def _sample_frame(self, generation, proof_scope):
        window, reason = self._window()
        if window is None:
            self._lose_reading()
            self._status = reason
            return
        try:
            reader_signature = self._read_reader()
        except ValueError:
            with self._state_lock:
                self._lose_reading()
                self._waterfall_route = None
                if self._status != _INVALID_READER_STATUS:
                    self._reader_down = None
                    self._announced_reader_down = False
                    self._reader_notice_epoch += 1
                self._status = _INVALID_READER_STATUS
            return
        if reader_signature != self._reader_signature:
            with self._state_lock:
                self._reset_policy()
                self._reader_signature = reader_signature
                self._using_stock_detail = False
                self._reader_down = None
                self._announced_reader_down = False
                self._reader_notice_epoch += 1
            await self._close_ocr_client()
        reader, secret_name = reader_signature
        with self._state_lock:
            context = self._context(window)
            if not self._seat_feed_ready(generation):
                return True
        scope = window.scope + ":" + str(context.fingerprint)
        if scope != self._scope:
            self._reset_policy()
            self._scope = scope
        terminals_on_foot = self.retrieve_custom_property_value("watch_terminals_on_foot", []) is not False
        personal_categories = sorted(self._policy.personal_status_categories)
        if "suit_oxygen" in self._policy.category_thresholds:
            personal_categories.insert(0, "suit_oxygen")
        prompt = _PROMPT
        if context.off_seat and not terminals_on_foot:
            configured_personal = bool(personal_categories)
            silent = self._policy.muted_categories | self._policy.voice_muted
            personal_categories = [category for category in personal_categories if category not in silent]
            if not personal_categories:
                self._lose_reading()
                self._status = ("personal warnings muted; on-foot capture paused"
                                if configured_personal else "waiting for you to take a seat")
                return
            prompt = build_prompt(personal_categories)
        # Older public v3 facades have generate(image=...) but no capability
        # metadata helper. Missing metadata is unknown, not a broken provider.
        sees_images = (getattr(self.wingman.ai, "sees_images", None)
                       if reader.provider == "wingman" else None)
        if callable(sees_images) and await self._owned(sees_images(), 10) is False:
            self._reset_policy()
            self._status = "configured model does not support images"
            return
        api_key = None
        if secret_name:
            api_key = await self._owned(self.wingman.secrets.retrieve(secret_name), 10)
            if not api_key:
                self._reset_policy()
                self._status = "selected vision reader has no stored credential"
                return
        if not self._same(generation, window.scope, context):
            self._lose_reading()
            return
        captured = time.monotonic_ns() // 1_000_000
        captured_at = utc_timestamp()

        def current():
            return self._same(generation, window.scope, context)

        deadline_ms = captured + self._policy.freshness_ms
        verify_cockpit = not context.off_seat and self._cockpit_verification_enabled(reader)
        proof_image = None
        try:
            encoded = await self._capture_image(window, current, lossless=reader.lossless_ocr,
                deadline_ms=deadline_ms, proof_scope=proof_scope if verify_cockpit else None)
            if encoded is None or not current():
                self._lose_reading()
                return
            if verify_cockpit:
                encoded, proof_image = encoded
            if time.monotonic_ns() // 1_000_000 >= deadline_ms:
                raise _CaptureExpired
        except _CaptureExpired:
            self._lose_reading()
            self._status = "capture too old before vision request"
            return True
        try:
            diagnostics = {} if reader.provider == "waterfall" else None
            # The monitor owns this connection. Interactive help uses a one-off client.
            factory = (self._ocr_client_factory
                       if reader.lossless_ocr and asyncio.get_running_loop() is self._worker_loop
                       else None)
            text = await self._request_image(reader, prompt, encoded, api_key=api_key,
                                             deadline_ms=deadline_ms, diagnostics=diagnostics,
                                             client_factory=factory)
        except (asyncio.CancelledError, Exception) as error:
            # A provider may cancel its individual request while the visual worker is healthy.
            if isinstance(error, asyncio.CancelledError) and (
                    generation != self._generation or asyncio.current_task().cancelling()):
                raise
            proof_scope.close()
            return await self._reader_failed(error, reader, generation, window.scope, context)
        if not self._same(generation, window.scope, context):
            self._lose_reading()
            return
        if time.monotonic_ns() // 1_000_000 >= deadline_ms:
            return self._expire_reader_reply()
        try:
            report = parse_visual_report(text)
        except ValueError:
            if time.monotonic_ns() // 1_000_000 >= deadline_ms:
                return self._expire_reader_reply()
            self._lose_reading()
            self._status = "vision response has no usable structured readings"
            return
        capture_id = str(uuid4())
        scene = report.scene
        readings = report.readings
        vehicle_scene_mismatch = (
            (context.vehicle_type in ("ground", "gravlev") and scene in ("cockpit", "ship_exterior"))
            or (context.vehicle_type == "spaceship" and scene == "ground_vehicle")
        )
        if vehicle_scene_mismatch:
            scene, readings = "unknown", ()
        if context.seated and scene == "fps":
            # The player's incapacitation overlay can cover a seated view.
            # A model's FPS classification still cannot establish other suit readings.
            readings = tuple(row for row in readings if row.kind == INCAPACITATION_WARNING)
            if not readings or "incapacitation" not in personal_categories:
                scene = "unknown"
        if context.off_seat and scene == "engineering_terminal" and not terminals_on_foot:
            scene = "unknown"
        if context.off_seat and scene in ("cockpit", "ship_exterior", "ground_vehicle"):
            scene = "fps"  # A visible cockpit need not be the player's own camera.
        with self._state_lock:
            if generation != self._generation or (context.seat_revision is not None
                                                   and context.seat_revision != self._seat_revision):
                return
            now = time.monotonic_ns() // 1_000_000
            if now >= deadline_ms:
                return self._expire_reader_reply()
            notices = self._policy.observe(readings, capture_id=capture_id,
                captured_ms=captured, now_ms=now, scope=scope, scene=scene,
                terminal=report.terminal)
            if time.monotonic_ns() // 1_000_000 >= deadline_ms:
                return self._expire_reader_reply()
            if diagnostics and (report.readings or not report.rejected_count):
                self._waterfall_route = diagnostics.get("waterfall_route")
            # A reply only restores service once the current frame can be evaluated.
            reader_update = (self._reader_transition(True, generation)
                             if report.readings or not report.rejected_count else False)
        self._status = "watching"
        if vehicle_scene_mismatch:
            self._status = "watching; vehicle type and display disagree"
        elif scene == "fps" and context.seated:
            self._status = "watching your incapacitation warning"
        elif scene == "fps" and personal_categories:
            self._status = "watching your " + _spoken(personal_categories) + " on foot"
        elif scene == "ground_vehicle":
            self._status = "watching your ground vehicle"
        elif scene not in VEHICLE_SCENES:
            self._status = "watching; " + _SCENE_PLAIN[scene] + ", so no ship warnings"
        elif report.scene == "engineering_terminal" and report.terminal is None:
            self._status = "watching; terminal page or subject unclear, so no ship warnings"
        elif report.rejected_count and not report.readings:
            self._status = "vision response has no usable readings"
        if report.rejected_count:
            self._status += f"; {report.rejected_count} reading(s) rejected"
            reason = max(report.rejection_reasons, key=report.rejection_reasons.get)
            self._status += " (" + reason.replace("_", " ") + ")"
        if verify_cockpit and scene == "cockpit" and notices:
            filtered = await self._verify_cockpit_notices(
                notices, reader, proof_image, api_key=api_key, deadline_ms=deadline_ms,
            )
            if not current():
                self._lose_reading()
                return
            if time.monotonic_ns() // 1_000_000 >= deadline_ms:
                return self._expire_reader_reply()
            with self._state_lock:
                if generation != self._generation or (context.seat_revision is not None
                                                       and context.seat_revision != self._seat_revision):
                    return
                self._policy.record_cockpit_verification(notices, filtered)
            if filtered != notices:
                self._status += "; cockpit caption could not be verified"
            notices = filtered
        proof_scope.close()
        if not notices:
            if reader_update:
                await self._offer_speech(lambda: self._speak_reader_update(generation, window.scope, context))
            return
        evidence = FeedbackCapture(capture_id, captured_at, self._screen_source(), scene, context.fingerprint)
        await self._offer_speech(lambda: self._speak_warning(
            notices, generation, window.scope, context,
            evidence=evidence, encoded=encoded, reader=reader, captured=captured,
        ))

    async def _offer_speech(self, speak):
        if self._worker_loop is not asyncio.get_running_loop():
            # An isolated replay step owns its complete submission result.
            await self._owned(speak(), 15)
            return
        if self._speech_task is not None and not self._speech_task.done():
            return  # Keep sampling and offer only the newest evidence at the next free slot.
        self._speech_task = asyncio.create_task(self._play_worker_speech(speak))

    async def _play_worker_speech(self, speak):
        try:
            await self._owned(speak(), 15)
        except Exception as error:
            self.log.error(f"Wailing Wilma speech request failed: {type(error).__name__}.",
                           server_only=True)

    async def _speak_warning(self, notices, generation, window_scope, context,
                             *, evidence, encoded, reader, captured):
        # Prepare the bounded utterance before reserving or spending an offer.
        with self._state_lock:
            if generation != self._generation:
                return
            policy = self._policy
            burst = policy.current_burst(notices, now_ms=time.monotonic_ns() // 1_000_000)
        if not burst:
            return
        line = fold_text(burst)
        timing = None
        if evidence.capture_source == "video_playback":
            timing = {
                "schema_version": 1, "source": "video_playback", "pid": os.getpid(),
                "clock": time.get_clock_info("monotonic").implementation,
                "capture_id": evidence.capture_id, "captured_monotonic_ms": captured,
                "scene": evidence.scene, "warnings": [
                    {"key": notice.key, "severity": notice.severity} for notice in burst
                ],
                "included_reader_notice": False,
                "utterance_sha256": hashlib.sha256(line.encode("utf-8")).hexdigest(),
            }

        # Host activity, the view and the offers can change during preparation.
        # Reserve the exact unexpired offers at the public speech boundary.
        with self._state_lock:
            if generation != self._generation or policy is not self._policy or self._busy():
                return
            if not self._same(generation, window_scope, context):
                self._lose_reading()
                return
            submitted = time.monotonic_ns() // 1_000_000
            attempt = policy.begin_warning_attempt(burst, submitted_ms=submitted)
        if attempt is None:
            return

        spoken = None
        snapshot = None
        if timing is not None:
            timing["speech_requested_monotonic_ns"] = time.monotonic_ns()
        try:
            spoken = await self.wingman.tts.speak(line, priority=SpeechPriority.BACKGROUND)
            if spoken is True:
                snapshot = WarningSubmission(
                    str(uuid4()), evidence, hashlib.sha256(encoded.encode()).hexdigest(),
                    submitted - captured, reader.provider, reader.model,
                    tuple(FeedbackNotice(notice.category, notice.severity, notice.text) for notice in burst),
                )
        finally:
            outcome = spoken if type(spoken) is bool else None
            with self._state_lock:
                current = generation == self._generation and policy is self._policy
                if current and snapshot is not None:
                    # A view change can invalidate the action reference while
                    # Wingman finishes speaking. Keep the confirmed history.
                    self._last_warning = _ConfirmedWarning(snapshot, line, time.monotonic_ns() // 1_000_000)
                same_context = False
                try:
                    same_context = current and self._same(generation, window_scope, context)
                finally:
                    policy.settle_warning_attempt(
                        attempt, spoken=outcome if same_context else False,
                        now_ms=time.monotonic_ns() // 1_000_000,
                    )
            if timing is not None:
                timing.update(accepted=outcome, context_still_current=same_context)
                try:
                    await asyncio.to_thread(
                        write_replay_timing, self.get_generated_files_dir(), timing,
                    )
                except (OSError, ImportError):
                    self.log.error("Wailing Wilma could not write replay timing.", server_only=True)

    async def _reader_failed(self, error, reader, generation, scope, context) -> bool | None:
        with self._state_lock:
            if not self._same(generation, scope, context):
                return
            self._lose_reading()
            if isinstance(error, ReaderUnavailable) and reader.provider == "ollama" and error.context_exceeded:
                if self._image_detail == "high" and not self._using_stock_detail:
                    self._using_stock_detail = True
                    self._status = "watching; next capture will use stock image detail"
                else:
                    self._status = "the image request exceeds Ollama's context even at stock detail"
                return
            if (isinstance(error, TimeoutError)
                    or (isinstance(error, ReaderUnavailable) and error.deadline_exceeded)):
                self._status = "vision frame expired before a fresh reading arrived"
                return True
            if reader.provider == "local" and isinstance(error, ReaderUnavailable):
                if (error.http_status, error.provider_code) == (504, "deadline_exceeded"):
                    self._status = "vision frame expired before a fresh reading arrived"
                    return True
                if reader.lossless_ocr and (error.http_status, error.provider_code) == (503, "reader_busy"):
                    self._status = "local reader busy; waiting for a fresh frame"
                    return
            if isinstance(error, asyncio.CancelledError):
                self._status = "vision reader cancelled this frame"
            elif isinstance(error, ReaderUnavailable):
                self._status = "selected vision reader unavailable: " + str(error)
            else:
                # Avoid leaking URLs, provider bodies or secrets through status.
                self._status = "vision request failed: " + type(error).__name__
            announce = self._reader_transition(False, generation)
        if announce:
            await self._offer_speech(lambda: self._speak_reader_update(generation, scope, context))

    def _reader_transition(self, reachable, generation):
        """Compare the latest result with what the player has been told."""
        with self._state_lock:
            if generation != self._generation:
                return False
            self._reader_down = not reachable
            if self._muted:
                self._announced_reader_down = self._reader_down
            if reachable and self._announced_reader_down:
                self._reader_recovery_checks = min(
                    self._reader_recovery_checks + 1, self._policy.confirmations,
                )
            else:
                self._reader_recovery_checks = 0
            return self._reader_notice_pending()

    def _reader_notice_pending(self):
        # A status update must not take the speech slot between the first
        # fresh warning evidence and its normal confirmation.
        return (not self._muted and self._reader_down is not None
                and self._reader_down != self._announced_reader_down
                and (self._reader_down or self._reader_recovery_checks >= self._policy.confirmations))

    async def _speak_reader_update(self, generation, scope, context):
        try:
            with self._state_lock:
                if not self._reader_notice_pending() or self._busy() or not self._same(generation, scope, context):
                    return
                down = self._reader_down
                epoch = self._reader_notice_epoch
        except Exception:
            return  # An unavailable context cannot support an update.

        # BACKGROUND may decline immediately. A later sample can reconsider the
        # current status. An uncertain result may have already reached the player.
        spoken = None
        try:
            line = READER_DOWN_LINE if down else READER_BACK_LINE
            spoken = await self.wingman.tts.speak(line, priority=SpeechPriority.BACKGROUND)
        except Exception:
            pass  # The status line keeps the exact reason; speech is best effort.
        finally:
            if spoken is not False:
                with self._state_lock:
                    if generation == self._generation and epoch == self._reader_notice_epoch:
                        self._announced_reader_down = down

    async def _run(self, generation):
        previous_followup = False
        while generation == self._generation:
            started = time.monotonic()
            if not self._capture_slot.acquire(blocking=False):
                await asyncio.sleep(self._poll_interval)
                continue
            frame_expired = False
            try:
                frame_expired = await self._sample(generation)
            except asyncio.CancelledError:
                raise
            except Exception:
                self._lose_reading()
                self._status = "visual source unavailable"
            finally:
                self._capture_slot.release()
            if generation != self._generation:
                return
            followup = False
            if frame_expired or self._status.startswith("watching"):
                # A slow or expired frame already used its sampling interval.
                interval = self._poll_interval
                elapsed = time.monotonic() - started
                if (self._faster_confirmation and not previous_followup
                        and not frame_expired and interval > 0.5 and elapsed < interval):
                    with self._state_lock:
                        followup = self._policy.needs_warning_confirmation(
                            now_ms=time.monotonic_ns() // 1_000_000)
                    elapsed = time.monotonic() - started
                    # Spend the option only when it moves the next check earlier.
                    followup = followup and elapsed < interval
                    if followup:
                        interval = max(0.5, interval / 2)
                delay = max(0.0, interval - elapsed)
            else:
                # Missing sources and reader failures still receive a full backoff.
                delay = max(1.0, self._poll_interval)
            previous_followup = followup
            await asyncio.sleep(delay)
