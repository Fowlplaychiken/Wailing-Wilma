"""Optional Wingman HUD projection of confirmed display status."""
import asyncio
import json
import time

TITLE = "Wailing Wilma"
TEXT = {
    "shields": "Shield warning", "fuel": "Hydrogen fuel warning",
    "quantum_fuel": "Quantum fuel warning", "hull": "Hull warning", "armor": "Armor warning",
    "oxygen": "Oxygen warning", "suit_oxygen": "Suit oxygen warning", "power": "Power warning",
    "heat": "Heat warning", "fire": "Fire warning", "smoke": "Smoke warning",
    "pressure": "High pressure warning", "life_support_demand": "Life support demand warning",
    "blood_oxygen": "Blood oxygen warning", "emp": "EMP warning",
    "hydration": "Hydration warning", "nutrition": "Nutrition warning", "health": "Health warning",
    "blood_loss": "Blood loss warning", "incapacitation": "Incapacitation warning",
    "collision": "Proximity warning", "impact": "Impact warning", "life_support": "Life support warning",
    "radar": "Radar warning", "engines": "Engine warning", "flight": "Flight warning",
    "hot": "Heat exposure", "cold": "Cold exposure",
    "atmosphere": "Atmospheric pressure warning", "component": "Component warning",
    "torque": "Torque imbalance warning", "vehicle_health": "Vehicle health warning", "boost": "Boost warning",
}

async def run(skill, generation):
    """Refresh only while the owned watch has current evidence. Clear on exit."""
    shown = None
    refreshed = 0
    shown_rank = None
    hud = getattr(skill.wingman, "hud", None)
    if hud is None:
        return
    try:
        while generation == skill._generation:
            enabled = (getattr(hud, "info_enabled", False) is True
                       and skill.retrieve_custom_property_value("display_hud", []) is not False)
            warning = None
            if enabled:
                try:
                    status = json.loads(await skill.wilma_status("display"))
                    if status["state"] == "watching":
                        warning = status["warning"]
                except (ValueError, TypeError, KeyError):
                    pass
            key = warning.get("key") if isinstance(warning, dict) else None
            ttl = warning.get("ttl_ms", 0) if isinstance(warning, dict) else 0
            rank = warning.get("rank", 0) if isinstance(warning, dict) else 0
            now = time.monotonic()
            if key in TEXT and type(rank) is int and rank in (1, 2, 3) and type(ttl) is int and 0 < ttl <= 2000:
                if key != shown or rank != shown_rank or now - refreshed >= 0.35:
                    duration = min(ttl / 1000, 1.0)
                    try:
                        await asyncio.wait_for(hud.add_info(TITLE, TEXT[key], color={1: "#ffbf55", 2: "#ff8866", 3: "#ff4455"}[rank], duration=duration), 1.0)
                        shown, shown_rank, refreshed = key, rank, now
                    except (AttributeError, OSError, RuntimeError, TypeError):
                        pass
            elif shown is not None:
                try:
                    await asyncio.wait_for(hud.remove_info(TITLE), 1.0)
                except (AttributeError, OSError, RuntimeError, TypeError):
                    pass
                shown = None
            await asyncio.sleep(0.25)
    finally:
        if shown is not None:
            try:
                await asyncio.wait_for(hud.remove_info(TITLE), 1.0)
            except (AttributeError, OSError, RuntimeError, TypeError):
                pass
