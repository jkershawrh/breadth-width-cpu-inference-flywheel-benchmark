import copy
import hmac
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, jsonify, request, url_for
import draft_author
import release_handoff
from order_client import OrderError, check_readiness, provision_seat

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 32_768
api_dir = Path(__file__).resolve().parent
factory_dir = Path(os.environ.get("FACTORY_PATH", api_dir / "factory")).resolve()
release_dir = Path(os.environ.get("PIPELINE_RELEASE_PATH", api_dir / "releases")).resolve()
seat_receipt = Path(os.environ.get("PIPELINE_SEAT_RECEIPT", "/etc/praxis/launchpad/receipt.json"))
stage_names = ("Factory scaffold", "Quickstart validation", "Lab composition", "Launchpad access")
prepare_stage_names = ("Plan the lab", "Quickstart validation", "Lab composition", "Ready to order")
jobs = {}
lock = threading.Lock()
workers = ThreadPoolExecutor(max_workers=2)


class Blocked(Exception):
    pass


class Failed(Exception):
    pass


class WaitingForRelease(Exception):
    pass


class StorageError(Exception):
    pass


class JobStore:
    """Private, single-process job state and workspaces on a persistent volume."""

    def __init__(self, directory):
        import fcntl

        self.directory = Path(directory).resolve()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.owner = (self.directory / ".owner").open("a")
        try:
            fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.workspaces = self.directory / "workspaces"
            self.workspaces.mkdir(mode=0o700, exist_ok=True)
            self.recover()
        except Exception:
            self.owner.close()
            raise

    def workspace(self, job_id):
        return self.workspaces / job_id

    def save(self, job):
        state = {key: value for key, value in job.items() if key not in ("workspace", "updated")}
        path = self.directory / f"{job['jobId']}.json"
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.directory,
                                             prefix=".checkpoint-", delete=False) as output:
                temporary = Path(output.name)
                json.dump(state, output, default=os.fspath)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
            temporary = None
            directory = os.open(self.directory, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except (OSError, TypeError, ValueError) as error:
            raise StorageError(f"Could not save pipeline job {job['jobId']}") from error
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    app.logger.exception("Could not clean an incomplete pipeline checkpoint")

    def load(self, job_id):
        try:
            if str(uuid.UUID(job_id)) != job_id:
                return None
        except ValueError:
            return None
        path = self.directory / f"{job_id}.json"
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
            if job["jobId"] != job_id:
                raise ValueError("Job ID does not match its checkpoint filename")
            job["workspace"] = self.workspace(job_id)
            if "profileDir" in job:
                job["profileDir"] = Path(job["profileDir"])
            if "sources" in job:
                job["sources"] = [Path(source) for source in job["sources"]]
            return job
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError) as error:
            raise StorageError(f"Could not load pipeline job {job_id}") from error

    def clean_workspace(self, job_id):
        try:
            shutil.rmtree(self.workspace(job_id))
        except FileNotFoundError:
            pass
        except OSError:
            app.logger.exception("Could not clean pipeline workspace for job %s", job_id)

    def recover(self):
        for temporary in self.directory.glob(".checkpoint-*"):
            temporary.unlink()
        for path in self.directory.glob("*.json"):
            job = self.load(path.stem)
            if job is not None:
                self.fail_interrupted(job)
        for path in self.workspaces.iterdir():
            if path.is_dir() and not path.is_symlink():
                job = self.load(path.name)
                if job is None or not snapshot(job).get("nextStage"):
                    self.clean_workspace(path.name)

    def fail_interrupted(self, job):
        current = job["stages"][job["stage"] - 1]
        if current["status"] == "running":
            detail = "This stage was interrupted before completion was recorded."
            if job["stage"] == 4 and job["automatic"]:
                detail += " The Launchpad order outcome is unknown. Retry with the same request ID to check it."
            current.update(status="failed", detail=detail)
            job["interrupted"] = True
            for item in job["quickstarts"]:
                if item["status"] == "running":
                    item["status"] = "failed"
            self.save(job)


def workspace_path(job):
    workspace = job["workspace"]
    return workspace if isinstance(workspace, Path) else Path(workspace.name)


def checkpoint(job):
    if store is not None:
        store.save(job)


def find_job(job_id):
    job = jobs.get(job_id)
    if job is None and store is not None:
        job = store.load(job_id)
        if job is not None:
            store.fail_interrupted(job)
    return job


def enqueue(job):
    checkpoint(job)
    workers.submit(run_stage, job)
    jobs[job["jobId"]] = job


def command(job, label, args, cwd):
    try:
        result = subprocess.run(args, cwd=cwd, capture_output=True, text=True, errors="replace", timeout=180)
    except FileNotFoundError as error:
        raise Blocked(f"{label}: required executable {args[0]} is unavailable.") from error
    except subprocess.TimeoutExpired as error:
        raise Failed(f"{label} exceeded its 180-second execution limit.") from error
    with lock:
        job["logs"].append({
            "stage": job["stage"], "check": label, "exitCode": result.returncode,
            "output": (result.stdout + result.stderr)[-6000:],
        })
        checkpoint(job)
    return result


def scaffold(job):
    adapter = api_dir / "scaffold.py"
    if not (factory_dir / "scripts" / "init_repo.py").is_file():
        raise Blocked("A pinned quickstart-factory source is required in the API image.")
    output = workspace_path(job) / "quickstarts"
    result = command(job, "Factory scaffold", [sys.executable, str(adapter), str(factory_dir), str(output)], output.parent)
    if result.returncode == 42:
        raise Blocked("The factory did not recognize a supported capability in this prompt.")
    if result.returncode:
        raise Failed("The factory scaffold command failed. See its output below.")
    sources = sorted(path for path in output.iterdir() if (path / "chart" / "Chart.yaml").is_file())
    if not sources:
        raise Failed("The factory produced no quickstart charts.")
    capabilities = {path.name for path in sources}
    profile_dir = release_dir
    profile = None
    for manifest in sorted(release_dir.glob("*/manifest.json")):
        candidate = json.loads(manifest.read_text())
        if set(candidate["quickstarts"]) == capabilities:
            profile, profile_dir = candidate, manifest.parent
            break
    releases = profile["quickstarts"] if profile else {}
    quickstarts = []
    for path in sources:
        item = {"name": path.name, "status": "pending"}
        if path.name in releases:
            release = releases[path.name]
            source = profile_dir / path.name
            if not (source / "Makefile").is_file():
                raise Blocked(f"The pinned source for {path.name} is missing from the API image.")
            shutil.rmtree(path)  # this job's own disposable scaffold
            shutil.copytree(source, path)
            item.update(name=release.get("name", path.name), repository=release["repository"], revision=release["revision"])
        quickstarts.append(item)
    with lock:
        job["sources"] = sources
        job["quickstarts"] = quickstarts
        if profile:
            job["profile"] = profile
            job["profileDir"] = profile_dir
    reused = sum("revision" in item for item in quickstarts)
    return f"Planned {len(sources)} capabilities: {reused} pinned source(s) and {len(sources) - reused} new scaffold(s)."


def verify_quickstarts(job):
    if "draftPlan" in job:
        try:
            proposals = draft_author.propose(job["draftPlan"], workspace_path(job), prompt_recorder(job))
        except draft_author.DraftError as error:
            raise Blocked(str(error)) from error
        with lock:
            job["draftCode"] = proposals
        reused = len(job["draftPlan"].get("reusedQuickStarts", {}))
        if reused:
            return f"Selected {reused} approved revision(s) and generated {len(proposals)} proposal(s) for independent testing."
        return "TCA returned scoped coding proposals. They have not passed executable acceptance tests."
    for path, item in zip(job["sources"], job["quickstarts"]):
        with lock:
            item["status"] = "running"
        try:
            lint = None
            if (path / "chart" / "Chart.yaml").is_file():
                lint = command(job, f"{path.name}: helm lint", ["helm", "lint", "chart"], path)
            tests = command(job, f"{path.name}: make test-all", ["make", "test-all"], path)
        except (Blocked, Failed) as error:
            with lock:
                item["status"] = "blocked" if isinstance(error, Blocked) else "failed"
            raise
        with lock:
            if (lint is not None and lint.returncode) or tests.returncode:
                item["status"] = "failed"
            else:
                item["status"] = "verified" if "revision" in item else "blocked"
    if any(item["status"] == "failed" for item in job["quickstarts"]):
        raise Failed("At least one scaffold failed lint or tests. See the recorded command output.")
    if any(item["status"] == "blocked" for item in job["quickstarts"]):
        raise Blocked("Scaffold checks passed, but revision-bound workload evidence is required.")
    if "profile" not in job:
        raise Blocked("The quickstart checks passed. No reviewed lab profile matches this complete set of capabilities.")
    return f"All pinned quickstart checks passed. The available lab profile is {job['profile']['label']}."


def compose_lab(job):
    if "draftPlan" in job:
        try:
            outline = draft_author.workshop(job["draftPlan"], prompt_recorder(job))
        except draft_author.DraftError as error:
            raise Blocked(str(error)) from error
        with lock:
            job["draftWorkshop"] = outline
        return f"The reasoning model drafted a {outline['minutes']}-minute workshop. No private artifact is published."
    profile_dir = job["profileDir"]
    chart = profile_dir / "lab" / "chart"
    workspace = workspace_path(job)
    if not (chart / "Chart.yaml").is_file():
        raise Blocked("The pinned composition chart is missing from the API image.")
    values = job["profile"]["lab"].get("chartValues", [])
    for check, args in (
        ("Lab chart: helm lint", ["helm", "lint", str(chart)]),
        ("Lab chart: helm template", ["helm", "template", "pipeline-proof", str(chart)]),
    ):
        if command(job, check, [*args, *values], workspace).returncode:
            raise Failed(f"{check} failed. See its output below.")
    detail = "The pinned chart rendered. The learner readiness check runs on the ordered seat."
    if (profile_dir / "fixture.wav").is_file():
        probe = api_dir / "verify_lab.py"
        result = command(job, "Deployed lab fixture", [sys.executable, str(probe), str(profile_dir)], workspace)
        if result.returncode == 2:
            raise Blocked("The pilot service endpoints are not configured.")
        if result.returncode:
            raise Failed("The deployed lab did not return the expected fixture result.")
        detail = "The pinned chart rendered and the deployed pilot produced the expected transcript, label, and fields."
    elif job["profile"].get("prepareProfile") == "inventory-reconciliation":
        result = command(job, "Pinned inventory learner exercises",
                         [sys.executable, str(api_dir / "verify_inventory.py"), str(profile_dir / "lab")], workspace)
        if result.returncode:
            raise Failed("The published inventory exercises did not pass. See the recorded checks.")
        detail = "The pinned chart and published inventory exercises passed, including source-row verification."
    with lock:
        job["lab"] = job["profile"]["lab"]
    return detail


def prompt_recorder(job):
    def record(label, messages):
        with lock:
            job.setdefault("modelPrompts", []).append({"label": label, "messages": messages, "historical": False})
            checkpoint(job)
    return record


def plan_preparation(job):
    def normalize(text):
        return " ".join(text.casefold().split()).rstrip(".")

    requested = normalize(job["prompt"])
    for manifest in sorted(release_dir.glob("*/manifest.json")):
        profile = json.loads(manifest.read_text())
        if not profile.get("prepareProfile") or requested not in map(normalize, profile["prompts"]):
            continue
        workspace = workspace_path(job)
        items = []
        sources = []
        for name, source in sorted(profile["quickstarts"].items()):
            original = manifest.parent / name
            if not (original / "Makefile").is_file():
                raise Blocked(f"The pinned source for {name} is missing from the API image.")
            target = workspace / name
            shutil.copytree(original, target)
            sources.append(target)
            items.append({"name": name, "status": "pending", **source})
        evidence = manifest.parent / "lab" / "evidence"
        prompts = json.loads((evidence / "model-prompts.json").read_text())
        prompts["lab-cli.repair-prompt.json"] = json.loads((evidence / "lab-cli-repair-prompt.json").read_text())
        with lock:
            job.update(profile=profile, profileDir=manifest.parent, sources=sources, quickstarts=items)
            job["modelPrompts"] = [
                {"label": name, "messages": value["messages"] if isinstance(value, dict) else value,
                 "historical": True}
                for name, value in prompts.items()
            ]
        return f"Matched {profile['label']}. Reusing {len(sources)} pinned quickstarts and the tested workshop."
    if not draft_author.configured():
        raise Blocked("No tested private release matches this prompt. New authoring is not configured for this dashboard.")
    try:
        blueprint = draft_author.plan(job["prompt"], prompt_recorder(job))
    except draft_author.DraftError as error:
        raise Blocked(str(error)) from error
    with lock:
        job["draftPlan"] = blueprint
        for stage, label in zip(job["stages"][1:], ("Draft quickstarts", "Draft workshop", "Release validation")):
            stage["label"] = label
    return f"The reasoning model proposed {len(blueprint['quickstarts'])} capabilities for {blueprint['title']}."


def finish_preparation(job):
    candidate = None
    if "draftPlan" in job:
        if "releaseReceipt" not in job:
            queue = os.environ.get("PIPELINE_RELEASE_QUEUE")
            if store is None or not queue or not os.environ.get("PIPELINE_RELEASE_KEY"):
                raise Blocked("This draft needs independent tests and a verified private Launchpad release before it is ready to order.")
            with lock:
                job["releaseRequested"] = True
                checkpoint(job)
            release_handoff.publish_request(queue, release_handoff.assignment(job))
            raise WaitingForRelease("The draft is queued for independent validation and private publication.")
        candidate = release_handoff.validate_receipt(job, job["releaseReceipt"])
    try:
        result = check_readiness(candidate=candidate) if candidate else check_readiness(job["profile"]["prepareProfile"])
    except OrderError as error:
        raise Blocked(str(error)) from error
    try:
        release_handoff.check_result(result, candidate["labRevision"] if candidate else job["lab"]["revision"])
        if candidate and result.get("catalogId") != candidate["catalogId"]:
            raise ValueError("Launchpad returned a different catalog item.")
    except ValueError as error:
        raise Blocked(str(error)) from error
    with lock:
        if candidate:
            job["lab"] = {"revision": candidate["labRevision"], "repository": candidate["labRepository"]}
        job["readyRelease"] = result
    return "One private lab is ready to order. Launchpad approved one internal seat. No order was placed."


def launchpad(job):
    if job["automatic"]:
        try:
            receipt = provision_seat(job["jobId"], job["profile"].get("orderProfile", "cpu-audio"))
        except OrderError as error:
            raise Blocked(str(error)) from error
    else:
        if not seat_receipt.is_file():
            raise Blocked("The lab is verified on OpenShift. There is no verified Launchpad learner seat for this revision yet.")
        receipt = json.loads(seat_receipt.read_text(encoding="utf-8"))
    if (
        receipt["labRevision"] != job["lab"]["revision"] or
        receipt["seatCount"] != 1 or receipt["learnerVerified"] is not True or
        datetime.fromisoformat(receipt["expiresAt"]) <= datetime.now(timezone.utc)
    ):
        raise Blocked("There is no current verified one-seat Launchpad receipt for this lab revision.")
    links = {field: receipt[field] for field in ("workshopUrl", "learnerUrl")}
    for link in links.values():
        parsed = urlsplit(link)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
            raise Failed("The Launchpad evidence does not contain valid access links.")
    with lock:
        job["launchpad"] = {**links, "verifiedAt": receipt["verifiedAt"], "expiresAt": receipt["expiresAt"]}
        if job["automatic"]:
            job["launchpad"]["workshopId"] = receipt["workshopId"]
    return f"One Launchpad seat was provisioned and learner access was verified at {receipt['verifiedAt']}."


def run_stage(job):
    stages = ((plan_preparation, verify_quickstarts, compose_lab, finish_preparation)
              if job.get("prepare") else (scaffold, verify_quickstarts, compose_lab, launchpad))
    while True:
        stage = job["stage"]
        try:
            detail = stages[stage - 1](job)
            status = "drafted" if "draftPlan" in job and stage < 4 else "verified"
        except Blocked as error:
            status, detail = "blocked", str(error)
        except Failed as error:
            status, detail = "failed", str(error)
        except WaitingForRelease as error:
            status, detail = "waiting", str(error)
        except Exception:
            app.logger.exception("Pipeline stage %s failed for job %s", stage, job["jobId"])
            status, detail = "failed", "Unexpected stage error. See the API service logs."
        with lock:
            job["stages"][stage - 1].update(status=status, detail=detail)
            job["updated"] = time.monotonic()
            advance = ((job["automatic"] or job.get("prepare"))
                       and status in ("verified", "drafted") and stage < len(stages))
            if advance:
                job["stage"] += 1
                next_stage = job["stages"][stage]
                next_stage.update(status="running", detail=f"Running {next_stage['label'].lower()}.")
            try:
                checkpoint(job)
            except StorageError:
                app.logger.exception("Could not checkpoint pipeline job %s", job["jobId"])
                jobs.pop(job["jobId"], None)
                return
            if not advance:
                if store is not None:
                    jobs.pop(job["jobId"], None)
                    if not snapshot(job).get("nextStage"):
                        store.clean_workspace(job["jobId"])
                return


def snapshot(job):
    keys = ("jobId", "stage", "stages", "quickstarts", "logs")
    state = copy.deepcopy({key: job[key] for key in keys})
    current = state["stages"][job["stage"] - 1]
    launchpad_seat = job.get("launchpad")
    if launchpad_seat and datetime.fromisoformat(launchpad_seat["expiresAt"]) <= datetime.now(timezone.utc):
        current.update(status="blocked", detail="The verified Launchpad pilot seat has expired.")
        launchpad_seat = None
    status = current["status"]
    state["status"] = status
    state["orderable"] = status == "verified" and launchpad_seat is not None
    if "lab" in job:
        state["lab"] = job["lab"]
    if state["orderable"]:
        state["launchpad"] = launchpad_seat.copy()
    if "modelPrompts" in job:
        state["modelPrompts"] = copy.deepcopy(job["modelPrompts"])
    if "releaseReceipt" in job:
        state["releaseEvidence"] = copy.deepcopy(job["releaseReceipt"])
    if "draftPlan" in job:
        state["draft"] = {
            "plan": copy.deepcopy(job["draftPlan"]),
            "code": copy.deepcopy(job.get("draftCode", [])),
            "workshop": copy.deepcopy(job.get("draftWorkshop")),
        }
    if status == "verified" and "readyRelease" in job:
        state["readyRelease"] = job["readyRelease"].copy()
        if "releaseReceipt" in job:
            sources = job["releaseReceipt"]["review"].get("quickstartEvidence", [])
            if sources:
                state["stages"][1].update(
                    status="verified", detail=f"Published {len(sources)} independently tested quickstart(s).",
                )
            state["stages"][2].update(
                status="verified", detail="Published the private lab and verified its cold Showroom rehearsal.",
            )
    if not (job["automatic"] or job.get("prepare")) and status == "verified" and job["stage"] < len(stage_names):
        state["nextStage"] = job["stage"] + 1
    return state


state_directory = os.environ.get("PIPELINE_STATE_DIR")
store = JobStore(state_directory) if state_directory else None


@app.errorhandler(StorageError)
def storage_error(error):
    app.logger.error("Pipeline job storage is unavailable", exc_info=error)
    return jsonify(error="Pipeline job storage is unavailable. Try again later."), 503


@app.get("/healthz")
def healthz():
    return jsonify(status="ok")


def can_order():
    key = os.environ.get("PIPELINE_ORDER_KEY", "")
    received = request.headers.get("X-Praxis-Order-Key", "")
    return bool(key and hmac.compare_digest(key.encode(), received.encode()))


@app.get("/api/prompt/capabilities")
def capabilities():
    authorized = can_order()
    return jsonify(automaticOrdering=authorized, prepareRelease=authorized)


@app.post("/api/prompt")
def submit_prompt():
    data = request.get_json(silent=True)
    prompt = data.get("prompt") if isinstance(data, dict) else None
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 4000:
        return jsonify(error="Enter a workload prompt of 1–4000 characters."), 400
    automatic = data.get("automatic") is True
    prepare = data.get("prepare") is True
    if automatic and prepare:
        return jsonify(error="A run must either prepare a lab or order a seat."), 400
    if (automatic or prepare) and not can_order():
        return jsonify(error="Sign in through the authorized dashboard to run this pipeline."), 403
    try:
        job_id = str(uuid.UUID(data["requestId"], version=None)) if (automatic or prepare) else str(uuid.uuid4())
        if (automatic or prepare) and uuid.UUID(job_id).version != 4:
            raise ValueError
    except (KeyError, TypeError, AttributeError, ValueError):
        return jsonify(error="This run needs a UUIDv4 requestId."), 400
    with lock:
        job = find_job(job_id)
        if job is not None:
            if job["automatic"] != automatic or job.get("prepare", False) != prepare or job["prompt"] != prompt.strip():
                return jsonify(error="This request ID is already assigned to a different run."), 409
            final_status = job["stages"][3]["status"]
            retry_pinned = "draftPlan" not in job and (final_status == "blocked" or job.get("interrupted"))
            retry_handoff = (job.get("releaseRequested") and "releaseReceipt" not in job and final_status == "failed")
            if job["stage"] == 4 and (retry_pinned or retry_handoff):
                if len(jobs) >= 32 and store is not None:
                    return jsonify(error="The pipeline job limit is reached. Try again later."), 503
                job.pop("interrupted", None)
                job["stages"][3].update(
                    status="running",
                    detail=("Retrying the release handoff." if retry_handoff else
                            "Checking Launchpad capacity." if prepare else "Checking this run's Launchpad order."),
                )
                enqueue(job)
            return jsonify(snapshot(job)), 202
        if store is None:
            cutoff = time.monotonic() - 3600
            for existing_id, job in list(jobs.items()):
                if job["updated"] < cutoff and job["stages"][job["stage"] - 1]["status"] != "running":
                    jobs.pop(existing_id)["workspace"].cleanup()
        if len(jobs) >= 32:
            return jsonify(error="The pipeline job limit is reached. Try again later."), 503
        workspace = store.workspace(job_id) if store is not None else tempfile.TemporaryDirectory(prefix="praxis-job-")
        job = {
            "jobId": job_id, "stage": 1, "quickstarts": [], "logs": [],
            "automatic": automatic, "prepare": prepare, "prompt": prompt.strip(),
            "stages": [{"label": name, "status": "pending", "detail": ""}
                       for name in (prepare_stage_names if prepare else stage_names)],
            "workspace": workspace, "updated": time.monotonic(),
        }
        job["stages"][0].update(status="running", detail=(
            "Matching the learner goal to tested capabilities." if prepare else "Generating local quickstart scaffolds."
        ))
        if store is not None:
            # A previous attempt may have stopped before its first checkpoint.
            store.clean_workspace(job_id)
            try:
                workspace.mkdir(mode=0o700)
                (workspace / "prompt.txt").write_text(job["prompt"], encoding="utf-8")
            except OSError as error:
                raise StorageError(f"Could not create the workspace for job {job_id}") from error
        else:
            (workspace_path(job) / "prompt.txt").write_text(job["prompt"], encoding="utf-8")
        enqueue(job)
        state = snapshot(job)
    return jsonify(state), 202, {"Location": url_for("prompt_status", job_id=job_id)}


@app.get("/api/prompt/<job_id>/status")
@app.get("/api/prompt/<job_id>")
def prompt_status(job_id):
    with lock:
        job = find_job(job_id)
        if not job:
            return jsonify(error="Job not found or expired."), 404
        if (job["automatic"] or job.get("prepare")) and not can_order():
            return jsonify(error="Sign in through the authorized dashboard to view this run."), 403
        return jsonify(snapshot(job))


def release_worker_authenticated():
    key = os.environ.get("PIPELINE_RELEASE_KEY", "")
    return bool(key) and hmac.compare_digest(
        request.headers.get("Authorization", "").encode(), f"Bearer {key}".encode()
    )


@app.get("/api/release/<job_id>/review")
def release_review_status(job_id):
    if not release_worker_authenticated():
        return jsonify(error="Release worker authentication is required."), 403
    with lock:
        job = find_job(job_id)
        if job is None or not job.get("releaseRequested"):
            return jsonify(error="No release handoff exists for this run."), 404
        stage = job["stages"][3]
        return jsonify(status=stage["status"], detail=stage["detail"], readyRelease=job.get("readyRelease"))


@app.post("/api/release/<job_id>/review")
def receive_release_review(job_id):
    if not release_worker_authenticated():
        return jsonify(error="Release worker authentication is required."), 403
    receipt = request.get_json(silent=True)
    with lock:
        job = find_job(job_id)
        if job is None or not job.get("releaseRequested"):
            return jsonify(error="No release handoff exists for this run."), 404
        try:
            release_handoff.validate_receipt(job, receipt)
        except (ValueError, KeyError, TypeError) as error:
            return jsonify(error=str(error)), 400
        if "releaseReceipt" in job and job["releaseReceipt"] != receipt:
            return jsonify(error="This draft already has a different release review."), 409
        state = job["stages"][3]
        if state["status"] == "verified" or (state["status"] == "running" and "releaseReceipt" in job):
            return jsonify(status=state["status"]), 202
        if state["status"] not in ("waiting", "failed", "blocked"):
            return jsonify(error="The release handoff has not reached its review stage. Retry shortly."), 409
        if len(jobs) >= 32:
            return jsonify(error="The pipeline job limit is reached. Try again later."), 503
        job.pop("interrupted", None)
        job["releaseReceipt"] = receipt
        state.update(status="running", detail="Verifying the reviewed candidate in the live Launchpad catalog.")
        enqueue(job)
        return jsonify(status=state["status"]), 202


@app.post("/api/prompt/<job_id>/continue")
def continue_prompt(job_id):
    with lock:
        job = find_job(job_id)
        if not job:
            return jsonify(error="Job not found or expired."), 404
        if (job["automatic"] or job.get("prepare")) and not can_order():
            return jsonify(error="Sign in through the authorized dashboard to view this run."), 403
        state = snapshot(job)
        stage = state.get("nextStage")
        if not stage or request.args.get("stage", str(stage)) != str(stage):
            return jsonify(error="There is no available next stage for this job."), 409
        if store is not None and len(jobs) >= 32:
            return jsonify(error="The pipeline job limit is reached. Try again later."), 503
        job["stage"] = stage
        job["stages"][stage - 1].update(status="running", detail=f"Running {stage_names[stage - 1].lower()} checks.")
        enqueue(job)
        return jsonify(snapshot(job)), 202


@app.after_request
def cors(response):
    origin = os.environ.get("PIPELINE_ORIGIN")
    if origin and request.headers.get("Origin") == origin:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.vary.add("Origin")
    return response
