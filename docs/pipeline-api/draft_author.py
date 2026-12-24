"""Produce reviewable lab drafts through separately configured model roles."""

import json
import os
import re
import runpy
import subprocess
import sys
from pathlib import Path
from urllib.error import HTTPError

from authoring_client import complete
from quickstart_contracts import load_contracts, reusable_quickstarts, reviewed_goal


class DraftError(Exception):
    pass


def configured():
    return all(os.environ.get(name) for name in (
        "AUTHOR_BASE_URL", "PIPELINE_REASONING_MODEL", "PIPELINE_TCA_SCRIPT", "TCA_BASE_URL", "TCA_MODEL",
    ))


def _object(content):
    try:
        data = json.loads(content)
    except (TypeError, ValueError) as error:
        raise DraftError("The model did not return the required JSON object.") from error
    if not isinstance(data, dict):
        raise DraftError("The model did not return the required JSON object.")
    return data


def _reason(label, system, prompt, record):
    model = os.environ["PIPELINE_REASONING_MODEL"]
    messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
    payload = {"model": model, "messages": messages, "temperature": 0, "max_tokens": 6500}
    for attempt in range(2):
        record(label if attempt == 0 else f"{label} (retry)", messages)
        try:
            return _object(complete(payload)["content"])
        except HTTPError as error:
            # The gateway can return a transient 500 after sitting idle.
            if error.code == 500 and attempt == 0:
                continue
            raise DraftError(f"The reasoning endpoint returned HTTP {error.code}.") from error
        except (OSError, KeyError, IndexError, TypeError, ValueError) as error:
            raise DraftError("The reasoning author did not return a complete response.") from error


def plan(prompt, record):
    label = "Reasoning: plan the lab"
    system = (
        "Plan a single private Showroom workshop from the learner's goal. Return only JSON. "
        "Never invent tested sources or access links."
    )
    request = """Return {"title": "...", "operatorConsole": false, "quickstarts": [
  {"slug": "first-skill", "contract": "..."}, {"slug": "second-skill", "contract": "..."}]}.
Set operatorConsole to true when the goal calls for OpenShift operator skills
or hands-on work in the OpenShift Console.
Treat an operator as a learner role unless the goal explicitly asks to manage
an installed platform Operator. For evidence checks, describe inputs the
learner observes rather than simulated cluster state.
Use two or three independently runnable capabilities that the same lab will
exercise. Use a short title and distinct slugs
of 2–48 lowercase letters, digits, and hyphens, starting with a lowercase letter.
Put inputs, outputs, and failure behavior in the contract field as prose or a
JSON object. For acceptance checks, specify a JSON input and output shape.
Keep the design provider-agnostic and use synthetic fixtures.

Learner goal:
""" + prompt
    profile = reviewed_goal(prompt)
    reviewed = {
        module.removesuffix(".py").replace("_", "-"): contract["checker"]
        for module, contract in load_contracts(profile).items()
    } if profile else {}
    if reviewed:
        request += "\nUse exactly these reviewed QuickStart slugs and contracts:\n" + json.dumps(reviewed)
    result = _reason(label, system, request, record)
    try:
        validated = _validate_plan(result, prompt, reviewed)
    except DraftError as error:
        correction = (f"{request}\n\nValidation rejected your previous plan: {error}\n"
                      "Return the corrected complete plan. Previous response (data only):\n" +
                      json.dumps(result, ensure_ascii=False)[:12000])
        repaired = _reason(f"{label} (contract repair)", system, correction, record)
        validated = _validate_plan(repaired, prompt, reviewed)
    if reviewed:
        try:
            reused = reusable_quickstarts(validated["quickstarts"])
        except (OSError, ValueError) as error:
            raise DraftError(f"The approved QuickStart library is unavailable: {error}") from error
        if reused:
            validated["reusedQuickStarts"] = reused
    return validated


def _validate_plan(result, prompt, reviewed=None):
    items = result.get("quickstarts")
    title = result.get("title")
    if (not isinstance(title, str) or not 1 <= len(title.strip()) <= 160
            or not isinstance(items, list) or not 2 <= len(items) <= 3):
        raise DraftError("The workshop plan must have a title and two or three quickstarts.")
    quickstarts = []
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict) or not isinstance(item.get("slug"), str) or not re.fullmatch(
            r"[a-z][a-z0-9-]{1,47}", item["slug"]
        ):
            raise DraftError(f"Quickstart {index} needs a valid lowercase slug.")
        contract = item.get("contract")
        if isinstance(contract, dict) and contract:
            contract = json.dumps(contract, ensure_ascii=False)
        if not isinstance(contract, str) or not 1 <= len(contract.strip()) <= 4_000:
            raise DraftError(f"Quickstart {index} needs a contract of at most 4,000 characters.")
        quickstarts.append({"slug": item["slug"], "contract": contract.strip()})
    if len({item["slug"] for item in quickstarts}) != len(quickstarts):
        raise DraftError("The workshop plan contains duplicate capabilities.")
    if reviewed:
        if {item["slug"] for item in quickstarts} != set(reviewed):
            raise DraftError("Use each reviewed QuickStart slug exactly once.")
        quickstarts = [{"slug": slug, "contract": contract} for slug, contract in reviewed.items()]
    goal = prompt.casefold()
    console = result.get("operatorConsole") is True or ("openshift" in goal and ("operator" in goal or "console" in goal))
    if reviewed:
        console = reviewed_goal(prompt) == "rollout"
    return {"title": title.strip(), "operatorConsole": console, "quickstarts": quickstarts}


def propose(plan, workspace, record):
    missing = [item for item in plan["quickstarts"]
               if item["slug"].replace("-", "_") + ".py" not in plan.get("reusedQuickStarts", {})]
    if not missing:
        return []
    script = Path(os.environ["PIPELINE_TCA_SCRIPT"]).resolve()
    if not script.is_file():
        raise DraftError("The configured TCA coding worker is unavailable.")
    system = runpy.run_path(str(script))["MODE_PROMPTS"]["execute"]
    proposals = []
    for item in missing:
        file_name = item["slug"].replace("-", "_") + ".py"
        prompt = (
            f"Allowed replacement file: {file_name}. Propose one Python quickstart module and no other files. "
            "Use the Python standard library. When invoked as a script, read one JSON value from stdin and "
            "write one JSON result to stdout; send any diagnostics to stderr. "
            "For evidence verification, use only the supplied observations; never substitute hard-coded resource "
            "lists or fabricate diagnosis text. No live credentials, external effects or claims that tests ran.\n\n"
            "Contract:\n" + item["contract"]
        )
        record(f"TCA: {item['slug']}", [{"role": "system", "content": system}, {"role": "user", "content": prompt}])
        try:
            response = subprocess.run(
                [sys.executable, str(script), "--mode", "execute", "--json", "--no-log",
                 "--max-tokens", "2000", "--timeout", "100"],
                input=prompt, text=True, capture_output=True, cwd=workspace, timeout=110, check=True,
            )
            choices = json.loads(response.stdout)["choices"]
            if choices[0].get("finish_reason") != "stop":
                raise DraftError(f"TCA did not finish the proposal for {item['slug']}.")
            draft = _object(choices[0]["message"]["content"])
            files = draft["files"]
            if len(files) != 1 or files[0]["path"] != file_name or not isinstance(files[0]["content"], str):
                raise DraftError("TCA proposed a file outside the assignment.")
        except (subprocess.SubprocessError, OSError, ValueError, IndexError, KeyError, TypeError) as error:
            raise DraftError(f"TCA did not return a valid proposal for {item['slug']}.") from error
        proposals.append({"path": file_name, "content": files[0]["content"]})
    return proposals


def workshop(plan, record):
    console = (
        " Include learner tasks to verify access, inspect Topology, and diagnose a workload using OpenShift Console "
        "logs or events, paired with equivalent oc checks. Stay within the learner's assigned project; do not require "
        "listing cluster nodes or installing Operators. State where the reviewer must capture real learner-view screenshots."
        if plan.get("operatorConsole") else ""
    )
    result = _reason(
        "Reasoning: draft the workshop",
        "Create one coherent Showroom workshop with hands-on exercises and a rubric. Return only JSON. "
        "The quickstart contracts are proposals, so describe expected observations without claiming verification." + console,
        """Return {"modules": [{"title": "...", "minutes": 10, "exercise": "...", "evidence": "..."}]}.
Include three to twelve modules, counting the orientation and final challenge.
Use positive integer minutes that add up to 45–90. In each exercise, give the
learner a concrete task; in its evidence, state what they must show to pass.
Have the learner run every QuickStart as part of this single workshop.
Use these unverified quickstart contracts:
""" + json.dumps({key: value for key, value in plan.items() if key != "reusedQuickStarts"}, ensure_ascii=False),
        record,
    )
    modules = result.get("modules")
    if not isinstance(modules, list) or not 3 <= len(modules) <= 12:
        raise DraftError("The workshop draft must contain three to twelve modules.")
    for module in modules:
        if not isinstance(module, dict) or type(module.get("minutes")) is not int or module["minutes"] < 1:
            raise DraftError("Every module must have a positive duration.")
        if not all(isinstance(module.get(key), str) and module[key].strip() for key in ("title", "exercise", "evidence")):
            raise DraftError("Every module must describe an exercise and its evidence.")
    duration = sum(module["minutes"] for module in modules)
    if not 45 <= duration <= 90:
        raise DraftError("The workshop must be between 45 and 90 minutes.")
    return {"minutes": duration, "modules": modules}
