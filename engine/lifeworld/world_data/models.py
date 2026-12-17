"""Closed, content-supplied mechanism parameters, frozen with the World build.

Algorithm implementations stay in domain owners. These records supply local
calibration, naming and social-response assumptions; there is no built-in city.
"""

from copy import deepcopy
from ..authoring.schema import object_schema as obj, array_schema as arr, validate_value

TEXT = {"type": "string", "minLength": 1}
NUMBER = {"type": "number", "minimum": 0}
POSITIVE = {"type": "number", "minimum": 0.000001}
RATIO = {"type": "number", "minimum": 0, "maximum": 1}
# Dictionary keys are authored category/condition identifiers. Values are
# validated explicitly below, since the authoring schema supports closed records.
MAPPING = obj({}, extra=True)

MODEL_SCHEMAS = {
    "supply_chain": obj(
        {
            "stage_seconds": MAPPING,
            "quality_pass_rate": RATIO,
            "maximum_quality_pass_rate": RATIO,
            "rework_gain": RATIO,
            "retry_sec": POSITIVE,
        }
    ),
    "temporal": obj({"reply_schedules": MAPPING}),
    "market": obj(
        {
            "concert_demand_share": MAPPING,
            "holiday_demand_multipliers": MAPPING,
            "weather_demand_multipliers": MAPPING,
            "concert_reference_attendees": POSITIVE,
            "concert_scale": NUMBER,
            "price_change_threshold": NUMBER,
        }
    ),
    "mobility": obj({"vehicle_profiles": MAPPING, "effects": MAPPING}),
    "environment": obj(
        {
            "hazard_conditions": arr(
                obj({"rainfall": NUMBER, "wind": NUMBER, "condition": TEXT})
            ),
            "calm_condition": TEXT,
        }
    ),
    "risk": obj(
        {
            "price_shock_threshold": NUMBER,
            "resourcing_delay_sec": NUMBER,
            "reprice_delay_sec": NUMBER,
            "weather_impacts": MAPPING,
        }
    ),
    "geography": obj(
        {
            "mode_speeds_kph": MAPPING,
            "street_names": arr(TEXT),
            "bidirectional": {"type": "boolean"},
            "distance_km_range": arr(POSITIVE),
            "distance_multiplier": POSITIVE,
            "free_speed_kph": POSITIVE,
            "capacity_vph": POSITIVE,
            "signal_delay_min": NUMBER,
            "bpr_alpha": NUMBER,
            "bpr_beta": POSITIVE,
            "address_template": TEXT,
        }
    ),
    "workforce": obj({"service_skill_aliases": arr(arr(TEXT))}),
}


def _numbers(values, label):
    if not isinstance(values, dict):
        raise ValueError(label + " must be an object")
    for key, value in values.items():
        validate_value(key, TEXT, path=label + "/key")
        validate_value(value, NUMBER, path=label + "/" + key)


def validate_models(value):
    if not isinstance(value, dict) or set(value) - set(MODEL_SCHEMAS):
        raise ValueError("mechanism models must name supported domain owners")
    for name, parameters in value.items():
        schema = deepcopy(MODEL_SCHEMAS[name])
        schema["required"] = list(schema["properties"])
        validate_value(parameters, schema, path="mechanisms/" + name)
        if name == "risk":
            for condition, impacts in parameters["weather_impacts"].items():
                validate_value(condition, TEXT, path="risk/weather")
                validate_value(impacts, arr(TEXT), path="risk/" + condition)
        if name == "supply_chain":
            _numbers(parameters["stage_seconds"], "supply_chain/stage_seconds")
            if set(parameters["stage_seconds"]) != {
                "procurement",
                "production",
                "quality_check",
                "shipment",
            } or any(v <= 0 for v in parameters["stage_seconds"].values()):
                raise ValueError(
                    "supply model requires positive durations for every supported stage"
                )
        if name == "temporal":
            from ..core.business_time import validate_opening_hours

            for app_id, schedule in parameters["reply_schedules"].items():
                validate_value(app_id, TEXT, path="temporal/app")
                validate_value(
                    schedule,
                    obj(
                        {
                            "calendar_ref": TEXT,
                            "opening_hours": MAPPING,
                            "spread": RATIO,
                        },
                        ["calendar_ref", "opening_hours", "spread"],
                    ),
                    path="temporal/" + app_id,
                )
                validate_opening_hours(schedule["opening_hours"])
        if name == "market":
            for field in ("concert_demand_share", "holiday_demand_multipliers"):
                _numbers(parameters[field], name + "/" + field)
            for condition, multipliers in parameters[
                "weather_demand_multipliers"
            ].items():
                _numbers(multipliers, name + "/" + condition)
        if name == "geography":
            _numbers(parameters["mode_speeds_kph"], "geography/mode_speeds_kph")
            for speed in parameters["mode_speeds_kph"].values():
                validate_value(speed, POSITIVE, path="geography/mode_speeds_kph")
            bounds = parameters["distance_km_range"]
            if len(bounds) != 2 or not 0 < bounds[0] <= bounds[1]:
                raise ValueError(
                    "geography distance_km_range requires ordered positive bounds"
                )
            if set(
                parameters["address_template"]
                .replace("{district}", "")
                .replace("{road_name}", "")
            ) & {"{", "}"}:
                raise ValueError(
                    "address_template supports only district and road_name"
                )
        if name == "mobility":
            for mode, profile in parameters["vehicle_profiles"].items():
                validate_value(
                    profile,
                    obj(
                        {
                            "speed_kmh": POSITIVE,
                            "capacity": POSITIVE,
                            "weather": MAPPING,
                        },
                        ["speed_kmh", "capacity", "weather"],
                    ),
                    path="mobility/" + mode,
                )
                _numbers(profile["weather"], "mobility/" + mode + "/weather")
            effects = parameters["effects"]
            _numbers(effects, "mobility/effects")
            required_effects = {
                "accident_major",
                "accident_minor",
                "construction",
                "concert",
                "public_max",
                "public_base",
                "public_attendee_scale",
                "infrastructure_default",
                "hazard_default",
            }
            missing = required_effects - set(effects)
            unknown = {
                key
                for key in effects
                if key not in required_effects
                and not key.startswith(("infrastructure_", "hazard_"))
            }
            if missing or unknown:
                raise ValueError(
                    f"mobility effects missing {sorted(missing)} or unknown {sorted(unknown)} parameters"
                )
            validate_value(
                effects["public_attendee_scale"],
                POSITIVE,
                path="mobility/public_attendee_scale",
            )
    return deepcopy(value)
