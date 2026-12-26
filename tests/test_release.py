"""Exercise the public ZIP in isolation. No game, credentials or reader needed."""

import asyncio
import hashlib
import importlib
import inspect
import json
import runpy
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import build
import sync_skill


def _decorator(**kwargs):
    return lambda function: function


class ReleaseTest(unittest.TestCase):
    def test_clean_install(self):
        with tempfile.TemporaryDirectory() as staging:
            staging = Path(staging)
            first = build.build(staging / "first")
            second = build.build(staging / "second")
            self.assertEqual(first["sha256"], second["sha256"])
            namespace = "wailing_wilma_skill_v" + build.release_version().replace(".", "_")
            with zipfile.ZipFile(first["archive"]) as archive:
                manifest = json.loads(archive.read("wailing_wilma/manifest.json"))
                self.assertIs(manifest["game_input"], False)
                self.assertEqual(manifest["version"], build.release_version())
                expected = {*build.SKILL_FILES, *build.DOCUMENTATION}
                expected.update(f"dependencies/{namespace}/{name}" for name in build.DEPENDENCY_FILES)
                expected.add("dependencies/sc_panel_link_v1.py")
                self.assertEqual(set(manifest["files"]), expected)
                self.assertCountEqual(
                    archive.namelist(),
                    ["wailing_wilma/" + name for name in expected | {"manifest.json"}],
                )
                for name, digest in manifest["files"].items():
                    data = archive.read("wailing_wilma/" + name)
                    self.assertEqual(hashlib.sha256(data).hexdigest(), digest, name)
                archive.extractall(staging)

            root = staging / "wailing_wilma"
            # Supply only the v3 loader interfaces needed at import time.
            facades = {
                "api.enums": SimpleNamespace(SpeechPriority=SimpleNamespace(BACKGROUND=1)),
                "services.image_generation": SimpleNamespace(vision_base64=None),
                "skills.skill_base": SimpleNamespace(
                    Skill=object, tool=_decorator, command_action=_decorator,
                ),
            }
            with patch.dict(sys.modules, facades), patch.object(
                sys, "path", [str(root / "dependencies"), *sys.path]
            ):
                skill = runpy.run_path(str(root / "main.py"))["WailingWilma"]
                self.assertEqual(skill.__module__, namespace + ".skill")
                help_packs = importlib.import_module(namespace + ".help_packs")
                module = importlib.import_module(namespace + ".skill")
                self.assertFalse(hasattr(module.WailingWilma, "wilma_review_adjustment"))
                self.assertEqual(module._FLIGHT_ALIASES["cruise control"], "cruise")
                self.assertEqual(module._flight_status("flight assists", {
                    "type": "spaceship", "settings": {
                        "ifcs_proximity_assist": {"active": True, "enabled": True},
                    },
                }), "Proximity assist active.")
                self.assertTrue(help_packs.load_intents())
                packs = help_packs.load_packs(game_build="5.0.0").packs
                self.assertEqual(len(packs), 3)
                for pack in packs:
                    self.assertTrue(all(
                        source["url"].startswith("https://") for source in pack.sources.values()
                    ))
                    for entry in pack.entries:
                        self.assertTrue(entry["source_ids"])
                        self.assertTrue(set(entry["source_ids"]).issubset(pack.sources))

                instruments = importlib.import_module(namespace + ".instruments")
                for phrase, topic in (
                    ("my heading", "heading"), ("our heading", "heading"),
                    ("instruments", "flight"), ("my instruments", "flight"),
                    ("our instruments", "flight"),
                ):
                    self.assertEqual(instruments.FLIGHT_TOPICS[phrase], topic)
                self.assertNotIn("my heading to a station", instruments.FLIGHT_TOPICS)
                self._check_cockpit_origin(skill, instruments)
                window = SimpleNamespace(image_path=r"D:\Games\PTU\Bin64\StarCitizen.exe")
                self.assertEqual(instruments.game_branch(window), "PTU")
                wrong = SimpleNamespace(state=lambda branch: {"environment": "LIVE"})
                self.assertIsNone(instruments.log_state(wrong, window))
                unknown = SimpleNamespace(image_path=r"D:\Games\PREVIEW\Bin64\StarCitizen.exe")
                self.assertIsNone(instruments.log_state(wrong, unknown))
                gauges = {"altitude_sent": True, "altitude": 500,
                          "radar_altitude": 105, "vertical_speed": -4}
                state = {
                    "vehicle": {"type": "spaceship", "landed": False, "gear": "deployed",
                                "instruments": gauges},
                    "derived": {"in_jump": False, "in_planet_frame": True, "radar_valid": True},
                }
                self._warning_displays(namespace)
                asyncio.run(self._disconnect(skill, state))
                calls = instruments.LandingCallouts(state, 1)
                gauges["radar_altitude"] = 99
                self.assertEqual(calls.observe(state, 1.2), "100 meters.")
                self.assertIsNone(calls.observe(state, 1.4))
                state["vehicle"]["landed"] = True
                gauges["radar_altitude"] = 3.5
                self.assertIsNone(calls.observe(state, 1.6))
                self.assertEqual(instruments.flight_report("landing", state), "Landed. Gear deployed.")

    def _check_cockpit_origin(self, skill_type, instruments):
        def blocked(*args):
            self.fail("A simulated reading was requested.")

        skill = object.__new__(skill_type)
        skill._game_source = instruments.GameSource()
        reader = SimpleNamespace(released=True, available=True, live=True, answering=True,
                                 state=blocked, situation=blocked)
        log = SimpleNamespace(environment="SIMULATOR", state=blocked)
        skill.wingman = SimpleNamespace(sc_telemetry=reader, sc_gamelog=log)
        self.assertIsNone(instruments.log_state(log, None))
        self.assertIsNone(skill._telemetry_seat())
        self.assertIn("simulator", skill._connection_status())
        clock = [10.0]
        with patch.object(instruments, "time", SimpleNamespace(monotonic=lambda: clock[0])):
            log.environment = "LIVE"
            self.assertFalse(skill._telemetry_source_current(reader))
            clock[0] = 17.9
            self.assertFalse(skill._telemetry_source_current(reader))
            clock[0] = 18.0
            self.assertTrue(skill._telemetry_source_current(reader))
            reader.answering = False
            self.assertFalse(skill._telemetry_source_current(reader))
        del log.environment
        self.assertFalse(skill._telemetry_source_current(reader))

    def _warning_displays(self, namespace):
        policy = importlib.import_module(namespace + ".policy")
        display = importlib.import_module(namespace + ".display")
        hud = importlib.import_module(namespace + ".display_hud")
        self.assertEqual(set(display.VISION_KEYS), policy._KINDS)
        self.assertLessEqual(set(display.VISION_KEYS.values()), set(hud.TEXT))
        samples = (
            ("component_health", "Port cooler", 15, "HEALTH 15%", "component", 1),
            ("component_failed", "Cooler 1", True, "FAILED", "component", 2),
            ("environment_warning", "Atmospheric pressure", True,
             "Warning. Atmospheric pressure. Divert path.", "atmosphere", 1),
            ("personal_heat_status", "Heat exposure", "exposure",
             policy._PERSONAL_STATUS_EVIDENCE["personal_heat_status"]["exposure"], "hot", 1),
            ("personal_cold_status", "Cold exposure", "damage",
             policy._PERSONAL_STATUS_EVIDENCE["personal_cold_status"]["damage"], "cold", 2),
        )
        for kind, label, value, evidence, key, rank in samples:
            with self.subTest(kind=kind):
                watch = policy.WilmaPolicy(
                    confirmations=2, personal_status_categories={"thermal_exposure"},
                    freshness_ms=1000,
                )

                def indicator(at, **options):
                    rows = watch.snapshot(at, **options)
                    choices = display.vision_candidates(rows, watch, watch.freshness_ms)
                    return json.loads(display.render("watching", True, choices))["warning"]

                for tick in (100, 200):
                    notices = watch.observe(
                        (policy.Reading(kind, label, value, evidence),),
                        capture_id=str(tick), captured_ms=tick, now_ms=tick, scope="game",
                        scene="fps" if kind.startswith("personal") else "cockpit",
                    )
                    if tick == 100:
                        self.assertIsNone(indicator(tick))
                self.assertTrue(notices)
                self.assertEqual(indicator(300), {"key": key, "rank": rank, "ttl_ms": 900})
                if kind == "environment_warning":
                    self.assertIsNone(indicator(300, verify_cockpit=True))
                    watch.record_cockpit_verification(notices, notices)
                    self.assertEqual(indicator(300, verify_cockpit=True)["key"], key)
                self.assertIsNone(indicator(310, scope_current=False))
                self.assertIsNone(indicator(1200))

    async def _disconnect(self, skill_type, state):
        """Wingman cancels the poll on unsubscribe, even from inside delivery."""
        polls, workers = [], []

        def subscribe(callback, interval):
            async def poll():
                for _ in range(2):
                    await asyncio.sleep(0)
                    polls.append(interval)
                    outcome = callback(None)
                    if inspect.isawaitable(outcome):
                        await asyncio.wait_for(outcome, timeout=1)

            worker = asyncio.create_task(poll())
            workers.append(worker)
            return SimpleNamespace(unsubscribe=worker.cancel)

        skill = object.__new__(skill_type)
        skill._profile_loop = asyncio.get_running_loop()
        skill._state_lock = threading.RLock()
        skill._muted = False
        skill._landing = None
        skill.wingman = SimpleNamespace(sc_telemetry=SimpleNamespace(on_state=subscribe))
        skill._pilot_instruments = lambda source: ("current", state)
        self.assertIn("armed", await skill.wilma_landing_watch(True))
        worker, = workers
        await asyncio.wait({worker}, timeout=1)
        self.assertTrue(worker.cancelled())
        self.assertEqual(polls, [0.2])
        self.assertIsNone(skill._landing)

    def test_reader_keeps_its_own_release_contract(self):
        with tempfile.TemporaryDirectory() as staging:
            result = build.build_reader(Path(staging) / "reader")
            self.assertEqual(Path(result["archive"]).name, f"wilma-terminal-ocr-{build.READER_VERSION}.zip")
            with zipfile.ZipFile(result["archive"]) as archive:
                requirements = archive.read("wilma-terminal-ocr/requirements.txt")
                original_requirements = (build.ROOT / "terminal_reader/requirements.txt").read_bytes()
                self.assertEqual(requirements, original_requirements.replace(b"\r\n", b"\n"))
                self.assertIn(b"starlette==1.11.2", requirements.splitlines())
                for name in ("policy.py", "prompt.py"):
                    relative = "integrations/wingman_wilma/" + name
                    original = (build.ROOT / "terminal_reader" / relative).read_bytes()
                    self.assertEqual(
                        archive.read("wilma-terminal-ocr/" + relative),
                        original.replace(b"\r\n", b"\n"),
                    )

    def test_passive_flight_modes(self):
        from wailing_wilma.dependencies.wailing_wilma_skill.instruments import flight_mode_report

        unknown = "I can't confirm that from ship telemetry."
        self.assertEqual(flight_mode_report("flight assists", None), unknown)
        self.assertEqual(flight_mode_report("flight assists", {
            "type": "ground", "settings": {"ifcs_coupled": {"active": True}},
        }), unknown)
        ship = {"type": "spaceship", "settings": {
            "ifcs_coupled": {"active": False, "enabled": False},
            "ifcs_proximity_assist": {"active": False, "enabled": True},
            "ifcs_stability": {"active": True, "enabled": False},
            "ifcs_wind_compensation": {"active": 1, "enabled": True},
        }}
        self.assertEqual(flight_mode_report("coupled", ship), unknown)
        self.assertEqual(flight_mode_report("wind compensation", ship), unknown)
        self.assertEqual(flight_mode_report("flight assists", ship),
                         "Proximity assist inactive. Stability assist active.")

    def test_export_refuses_action_routes(self):
        with self.assertRaisesRegex(ValueError, "Action invocation"):
            sync_skill.check_module('getattr(tools, "invoke")', "skill.py")
        with self.assertRaisesRegex(ValueError, "Active integration"):
            sync_skill.check_module('"wilma_review_adjustment"', "skill.py")

    def test_export_refuses_private_imports_and_nonpublic_citations(self):
        with self.assertRaisesRegex(ValueError, "Review new import"):
            sync_skill.check_module("from companion.executor import send", "skill.py")
        with self.assertRaisesRegex(ValueError, "Review relative import"):
            sync_skill.check_module("from ..other_app import send", "skill.py")
        pack = {
            "reviewed": {"by": "Reviewer"},
            "sources": [{"id": "local", "url": "file:///review.txt"}],
            "entries": [{"source_ids": ["local"]}],
        }
        with self.assertRaisesRegex(ValueError, "Review the help source"):
            sync_skill.public_help("pack.json", json.dumps(pack))


if __name__ == "__main__":
    unittest.main()
