"""Reviewed authoring contracts; independent test cases stay on the verifier."""

import hashlib
import json
import os
import re
from pathlib import Path

import yaml


def load_contracts(profile, primary=None):
    directory = Path(__file__).with_name(f"{profile}-release")
    companions = ([directory.with_name("stock-release") / "companion.yaml"] if profile == "stock-audit"
                  else sorted(directory.glob("companion*.yaml")))
    paths = [primary or directory / "contract.yaml", *companions]
    contracts = [yaml.safe_load(Path(path).read_text()) for path in paths]
    by_module = {item["module"]: item for item in contracts}
    if not 2 <= len(contracts) <= 3 or len(by_module) != len(contracts):
        raise ValueError(f"Profile {profile} needs two or three distinct QuickStart contracts.")
    return by_module


def reviewed_goal(goal):
    normalized = goal.casefold()
    if "lab_message" in normalized and "rollout-demo" in normalized:
        return "rollout"
    if "snapshot" in normalized and ("stock" in normalized or "inventory" in normalized):
        return "stock-audit" if "warehouse audit" in normalized else "stock"
    return None


def reusable_quickstarts(quickstarts):
    """Match reviewed contracts against the deployment's approved private pins."""
    path = os.environ.get("PRAXIS_QUICKSTART_LIBRARY")
    if not path:
        return {}
    library = json.loads(Path(path).read_bytes())
    if not isinstance(library, dict):
        raise ValueError("The QuickStart library must map modules to approved pins.")
    selected = {}
    for item in quickstarts:
        module = item["slug"].replace("-", "_") + ".py"
        if module not in library:
            continue
        pin = library[module]
        if (
            not isinstance(pin, dict)
            or set(pin) != {"repository", "revision", "contractSha256"}
            or not all(isinstance(value, str) for value in pin.values())
            or not re.fullmatch(r"https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", pin["repository"])
            or not re.fullmatch(r"[a-f0-9]{40}", pin["revision"])
            or not re.fullmatch(r"[a-f0-9]{64}", pin["contractSha256"])
        ):
            raise ValueError(f"Invalid approved QuickStart pin for {module}.")
        if pin["contractSha256"] == hashlib.sha256(item["contract"].encode()).hexdigest():
            selected[module] = {**pin, "repository": pin["repository"].lower().removesuffix(".git")}
    return selected
