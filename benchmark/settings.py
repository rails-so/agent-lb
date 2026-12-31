"""Bound workload sizes before starting the isolated service."""

from math import isfinite

_ENV = {
    "worker_mib": (384, 4096),
    "worker_cpu_percent": (25, 400),
    "driver_mib": (384, 2048),
    "timeout_s": (30, 1800),
}
_BURST = {"concurrency": (1, 32), "input_mib": (0.001, 10), "bursts": (1, 20), "idle_s": (0.1, 60)}
_STREAM = {"frames": (1, 128), "interval_s": (0.0, 0.5)}
_PROFILES = {
    "smoke": (_STREAM, _BURST),
    "memory": (_STREAM, _BURST),
    "retries": (
        {"slots": (1, 16), "handshake_s": (0.0, 3), "initial_handshake_s": (0.0, 5)},
        {"concurrency": (1, 8), "input_mib": (0.001, 2), "waves": (1, 12), "attempts": (1, 3), "deadline_s": (0.1, 20)},
    ),
    "failover": ({"close_delay_s": (0.1, 3)}, {"rounds": (1, 8), "disconnect": None}),
    "slow_reader": ({"frames": (1, 2048)}, {"pause_s": (0.1, 10)}),
    "storage": ({"cutoff_days": (1, 365)}, {"sessions": (1, 12), "input_mib": (0.001, 4)}),
}


def validate(config: dict) -> None:
    if config.keys() != {"scenario", "workload", "environment"}:
        raise ValueError("Expected scenario, workload and environment")
    scenario = config["scenario"].copy()
    limits, workload = _PROFILES[scenario.pop("name")]
    for group, fields in ((scenario, limits), (config["workload"], workload), (config["environment"], _ENV)):
        if group.keys() != fields.keys():
            raise ValueError(f"Expected benchmark fields {sorted(fields)}")
        for key, bounds in fields.items():
            value = group[key]
            if bounds is None:
                if type(value) is not bool:
                    raise ValueError(f"{key} must be boolean")
                continue
            low, high = bounds
            numeric = type(value) is int or (type(low) is float and type(value) is float and isfinite(value))
            if not numeric or not low <= value <= high:
                raise ValueError(f"{key} must be between {low} and {high}")
