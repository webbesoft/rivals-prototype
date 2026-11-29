"""Read the registered policy; reporting does not activate a challenger."""

import hashlib
import json
from pathlib import Path


def promotion_policy(experiment_version=None):
    filename = {
        "forecast-experiment-v4": "forecast-promotion-v2.json",
        "forecast-experiment-v5": "forecast-promotion-v3.json",
        "forecast-study-v1": "forecast-study-policy.json",
        "forecast-study-v2": "forecast-study-policy-v2.json",
    }.get(experiment_version, "forecast-promotion-policy.json")
    path = Path(__file__).resolve().parents[2] / "docs" / filename
    raw = path.read_bytes()
    return {**json.loads(raw), "sha256": hashlib.sha256(raw).hexdigest()}
