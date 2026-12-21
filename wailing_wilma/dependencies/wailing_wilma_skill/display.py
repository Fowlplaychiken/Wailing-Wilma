"""Read-only, bounded display projection. Never returns model text or labels."""
import json

from .policy import PERSONAL_STATUS_CATEGORIES

VISION_KEYS = {
    "shield_charge": "shields", "shields_critical_warning": "shields",
    "fuel_percent": "fuel", "quantum_fuel_percent": "quantum_fuel",
    "hull_integrity_percent": "hull", "armor_percent": "armor",
    "oxygen_percent": "oxygen", "suit_oxygen_percent": "suit_oxygen",
    "power_online": "power", "power_plant_distortion_warning": "power",
    "reactor_explosion_imminent_warning": "power",
    "overheating": "heat", "fire_warning": "fire", "smoke_warning": "smoke",
    "personal_blood_loss_warning": "blood_loss",
    "personal_high_pressure_warning": "pressure",
    "personal_incapacitated_warning": "incapacitation",
    "life_support_offline_warning": "life_support",
    "life_support_demand_percent": "life_support_demand",
    "torque_imbalance_warning": "torque", "emp_warning": "emp", "personal_hydration_status": "hydration",
    "personal_nutrition_status": "nutrition",
    "personal_heat_status": "hot", "personal_cold_status": "cold",
    "environment_warning": "atmosphere", "component_failed": "component",
    "component_health": "component",
}
SAFE_KEYS = frozenset(VISION_KEYS.values()) | {
    "health", "blood_oxygen", "blood_loss", "incapacitation", "collision", "impact", "radar", "engines", "flight",
    "life_support", "torque", "vehicle_health", "boost",
}

def vision_candidates(rows, policy, freshness):
    silent = policy.muted_categories | policy.voice_muted
    for row in rows:
        key = VISION_KEYS.get(row.kind)
        ttl = min(2000, freshness - row.age_ms)
        if (key and row.fresh and row.warning_text and row.level in ("warning", "critical")
                and row.category not in silent
                and (row.category != "life_support_demand" or policy.life_support_demand_enabled)
                and (row.category not in PERSONAL_STATUS_CATEGORIES
                     or row.category in policy.personal_status_categories)
                and ttl > 0):
            yield key, 2 if row.level == "critical" else 1, ttl

def render(state, muted, candidates=()):
    best = max(((key, rank, ttl) for key, rank, ttl in candidates
                if key in SAFE_KEYS and rank in (1, 2, 3) and 0 < ttl <= 2000),
               key=lambda item: (item[1], item[2], item[0]), default=None)
    warning = dict(key=best[0], rank=best[1], ttl_ms=best[2]) if best and state == "watching" else None
    return json.dumps(dict(v=1, state=state, muted=bool(muted), warning=warning), separators=(",", ":"))
