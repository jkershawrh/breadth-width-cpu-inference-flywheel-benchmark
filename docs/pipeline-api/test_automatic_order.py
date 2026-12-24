import datetime
import json
import time
import uuid
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from app import app, jobs, lock, workers
import app as pipeline
import order_broker


def test_automatic_order_requires_operator_key_and_is_idempotent(monkeypatch):
    calls = []
    monkeypatch.setenv("PIPELINE_ORDER_KEY", "test-order-key")
    monkeypatch.setattr(pipeline, "scaffold", lambda job: calls.append("scaffold") or "Scaffolded")
    monkeypatch.setattr(pipeline, "verify_quickstarts", lambda job: calls.append("validate") or "Validated")

    def compose(job):
        calls.append("compose")
        job["lab"] = {"revision": "revision"}
        job["profile"] = {"orderProfile": "cpu-audio"}
        return "Composed"

    def provision(run_id, profile):
        assert profile == "cpu-audio"
        calls.append(run_id)
        now = datetime.datetime.now(datetime.timezone.utc)
        return {
            "labRevision": "revision", "seatCount": 1, "learnerVerified": True,
            "verifiedAt": now.isoformat(), "expiresAt": (now + datetime.timedelta(hours=1)).isoformat(),
            "workshopUrl": "https://launchpad.example/workshops/fresh",
            "learnerUrl": "https://learner.example", "workshopId": "fresh",
        }

    monkeypatch.setattr(pipeline, "compose_lab", compose)
    monkeypatch.setattr(pipeline, "provision_seat", provision)
    run_id = str(uuid.uuid4())
    request = {"prompt": "Transcribe audio", "automatic": True, "requestId": run_id}
    headers = {"X-Praxis-Order-Key": "test-order-key"}
    with app.test_client() as client:
        try:
            assert client.post("/api/prompt", json=request).status_code == 403
            for _ in range(2):
                assert client.post("/api/prompt", json=request, headers=headers).status_code == 202
            workers.submit(lambda: None).result(timeout=3)
            end = time.monotonic() + 3
            while time.monotonic() < end:
                state = client.get(f"/api/prompt/{run_id}/status", headers=headers).get_json()
                if state["status"] != "running":
                    break
                time.sleep(.01)
            assert [stage["status"] for stage in state["stages"]] == ["verified"] * 4
            assert state["launchpad"]["workshopId"] == "fresh"
            assert calls == ["scaffold", "validate", "compose", run_id]
            assert client.get(f"/api/prompt/{run_id}/status").status_code == 403
        finally:
            with lock:
                job = jobs.pop(run_id, None)
                if job:
                    job["workspace"].cleanup()


def test_broker_reuses_the_launchpad_order_for_the_same_run(monkeypatch):
    orders = []
    calls = []
    workshop_id = str(uuid.uuid4())

    def launchpad(method, path, **kwargs):
        calls.append((method, path))
        if path == "/workshops":
            return orders.copy()
        if path == f"/catalog/{order_broker.catalog}":
            return {"status": "active", "metadata": {"workload_revision": order_broker.revision}}
        if path == "/workshops/capacity-preview":
            return {"can_provision": True, "selected_cluster": "flightpath"}
        if path == "/workshops/orders":
            assert kwargs["headers"]["Idempotency-Key"] == f"praxis:{run}"
            orders.append({
                **kwargs["json"], "status": "awaiting_confirmation", "cluster_ref": "flightpath",
                "workshop_id": workshop_id,
            })
            return orders[0]
        if path == f"/workshops/{workshop_id}/confirm":
            orders[0]["status"] = "queued"
            return orders[0]
        raise AssertionError(path)

    monkeypatch.setattr(order_broker, "launchpad", launchpad)
    run = str(uuid.uuid4())
    for _ in range(2):
        assert order_broker.find_order(run, True)["workshop_id"] == workshop_id
    assert calls.count(("POST", "/workshops/orders")) == 1
    assert calls.count(("POST", f"/workshops/{workshop_id}/confirm")) == 1
    with pytest.raises(order_broker.Rejected, match="different lab"):
        order_broker.find_order(run, True, "rag-autoscaling")
    assert calls.count(("POST", "/workshops/orders")) == 1


@pytest.mark.parametrize("target,allowed", [("/wetty", True), ("https://other.example/wetty", False)])
def test_showroom_redirect_stays_on_the_learner_origin(monkeypatch, target, allowed):
    urls = []
    monkeypatch.setenv("BROKER_SHOWROOM_CA", "/ca.pem")

    def get(url, **options):
        urls.append(url)
        assert options["allow_redirects"] is False
        return SimpleNamespace(status_code=301, headers={"Location": target}) if len(urls) == 1 else SimpleNamespace(status_code=200)

    monkeypatch.setattr(order_broker.requests, "get", get)
    if allowed:
        assert order_broker.showroom_page("https://learner.example", "/wetty/").status_code == 200
        assert urls[-1] == "https://learner.example/wetty"
    else:
        with pytest.raises(order_broker.Rejected):
            order_broker.showroom_page("https://learner.example", "/wetty/")
        assert len(urls) == 1


@pytest.mark.parametrize("broken", [None, "version", "header", "second_page"])
def test_showroom_verifies_the_pages_loaded_by_its_shell(monkeypatch, broken):
    settings = {
        "type": "showroom",
        "antora": {"dir": "www", "name": "workshop", "modules": [{"name": "index"}, {"name": "run"}]},
        "tabs": [{"name": "Terminal", "path": "/terminal"}],
    }
    if broken == "version":
        settings["antora"]["version"] = "main"
    html = "<header>Workshop</header><main>Exercise</main><footer>Workshop</footer>"
    pages = {
        "/": "<title>Showroom</title>",
        "/ui-config.yml": json.dumps(settings),
        "/www/workshop/index.html": html.replace("<header>Workshop</header>", "") if broken == "header" else html,
        "/www/workshop/run.html": html,
        "/terminal": "<title>ttyd - Terminal</title>",
    }
    if broken == "second_page":
        del pages["/www/workshop/run.html"]

    def get(origin, path):
        assert origin == "https://learner.example"
        return SimpleNamespace(status_code=200 if path in pages else 404, text=pages.get(path, ""))

    monkeypatch.setattr(order_broker, "showroom_page", get)
    if broken:
        with pytest.raises(order_broker.Rejected, match="returned HTTP 404|missing its header or footer"):
            order_broker.verify_showroom("https://learner.example", "workshop", "Exercise")
    else:
        assert order_broker.verify_showroom("https://learner.example", "workshop", "Exercise") == ("/www/workshop", 2)


def test_prepare_runs_to_ready_without_ordering(monkeypatch):
    calls = []
    monkeypatch.setenv("PIPELINE_ORDER_KEY", "test-order-key")
    monkeypatch.setattr(pipeline, "plan_preparation", lambda job: calls.append("plan") or "Planned")
    monkeypatch.setattr(pipeline, "verify_quickstarts", lambda job: calls.append("tests") or "Tested")

    def compose(job):
        job["profile"] = {"prepareProfile": "inventory-reconciliation"}
        job["lab"] = {"revision": "tested"}
        calls.append("compose")
        return "Composed"

    def ready(profile):
        assert profile == "inventory-reconciliation"
        calls.append("preview")
        return {"readyToOrder": True, "labRevision": "tested", "seatCount": 1,
                "catalogUrl": "https://launchpad.example/catalog"}

    monkeypatch.setattr(pipeline, "compose_lab", compose)
    monkeypatch.setattr(pipeline, "check_readiness", ready)
    monkeypatch.setattr(pipeline, "provision_seat", lambda *args: pytest.fail("prepare must not order"))
    headers = {"X-Praxis-Order-Key": "test-order-key"}
    run = str(uuid.uuid4())
    data = {"prompt": "Prepare inventory", "requestId": run, "prepare": True}
    path = f"/api/prompt/{run}"
    with app.test_client() as client:
        try:
            assert client.post("/api/prompt", json=data).status_code == 403
            assert client.post("/api/prompt", json={**data, "automatic": True}, headers=headers).status_code == 400
            assert client.post("/api/prompt", json=data, headers=headers).status_code == 202
            end = time.monotonic() + 3
            while time.monotonic() < end:
                state = client.get(path + "/status", headers=headers).get_json()
                if state["status"] != "running":
                    break
                time.sleep(.01)
            assert calls == ["plan", "tests", "compose", "preview"]
            assert state["readyRelease"]["readyToOrder"] is True
            assert "nextStage" not in state and "launchpad" not in state
            assert client.get(path + "/status").status_code == 403
            assert client.post(path + "/continue", headers=headers).status_code == 409
        finally:
            with lock:
                job = jobs.pop(run, None)
                if job:
                    job["workspace"].cleanup()


def test_readiness_checks_only_the_catalog_and_capacity(monkeypatch):
    expected = order_broker.readiness_profiles["inventory-reconciliation"]
    revision = expected["revision"]
    calls = []
    monkeypatch.setenv("BROKER_PORTAL_URL", "https://launchpad.example")

    def launchpad(method, path, **kwargs):
        calls.append((method, path))
        if method == "GET":
            return {"status": "active", "metadata": {
                "workload_revision": revision, "showroom_content_ref": revision,
                "showroom_content_image": "registry.example/lab@" + expected["content_digest"],
                "allowed_exposure_policies": ["internal"], "max_workshop_seats": 1,
                "workload_readiness": [{
                    "group": "batch", "version": "v1", "plural": "jobs", "name": expected["learner_job"],
                    "condition_type": "Complete", "expected_status": "True",
                }],
            }}
        assert path == "/workshops/capacity-preview"
        assert kwargs["json"]["num_users"] == 1 and kwargs["json"]["exposure_policy"] == "internal"
        return {"can_provision": True, "selected_cluster": "flightpath"}

    monkeypatch.setattr(order_broker, "launchpad", launchpad)
    assert order_broker.check_readiness("inventory-reconciliation")["readyToOrder"] is True
    assert calls == [("GET", "/catalog/inventory-reconciliation-lab"), ("POST", "/workshops/capacity-preview")]


def test_new_prompt_returns_drafts_and_blocks_release(monkeypatch, tmp_path):
    author = pipeline.draft_author
    monkeypatch.setattr(pipeline, "release_dir", tmp_path)
    monkeypatch.setattr(author, "configured", lambda: True)
    for name in ("check_readiness", "provision_seat"):
        monkeypatch.setattr(pipeline, name, lambda *args: pytest.fail("An unverified draft reached Launchpad"))

    def stage(result):
        def run(*args):
            args[-1]("Author assignment", [{"role": "user", "content": "Exact model prompt"}])
            return result
        return run

    monkeypatch.setattr(author, "plan", stage({"title": "New workload", "quickstarts": [{"slug": "example"}]}))
    monkeypatch.setattr(author, "propose", stage([{"path": "example.py", "content": "raise AssertionError()"}]))
    monkeypatch.setattr(author, "workshop", stage({"minutes": 60, "modules": []}))
    job = {
        "jobId": str(uuid.uuid4()), "stage": 1, "automatic": False, "prepare": True,
        "stages": [{"label": name, "status": "pending"} for name in pipeline.prepare_stage_names],
        "workspace": SimpleNamespace(name=str(tmp_path)), "prompt": "An unrecognized workload",
        "quickstarts": [], "logs": [],
    }
    pipeline.run_stage(job)
    result = pipeline.snapshot(job)
    assert [s["status"] for s in result["stages"]] == ["drafted", "drafted", "drafted", "blocked"]
    assert result["draft"]["workshop"]["minutes"] == 60
    assert len(result["modelPrompts"]) == 3
    assert all(not p["historical"] for p in result["modelPrompts"])
    assert "readyRelease" not in result and "launchpad" not in result
    assert not list(tmp_path.iterdir())


def test_reasoning_records_transient_gateway_retry(monkeypatch):
    author = pipeline.draft_author
    records = []
    monkeypatch.setenv("PIPELINE_REASONING_MODEL", "test-reasoning")
    replies = iter([
        HTTPError("https://gateway.example", 500, "Internal Server Error", {}, None),
        {"content": json.dumps({"title": "Analyze text", "quickstarts": [
            {"slug": "word-count", "contract": "Count words."},
            {"slug": "line-count", "contract": "Count lines."},
        ]})},
    ])

    def complete(payload):
        assert payload["model"] == "test-reasoning"
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(author, "complete", complete)
    result = author.plan("Count words", lambda label, messages: records.append((label, messages)))
    assert result["quickstarts"][0]["slug"] == "word-count"
    assert records[1] == (records[0][0] + " (retry)", records[0][1])


def test_operator_plan_repairs_invalid_slug_and_preserves_structured_contract(monkeypatch):
    author = pipeline.draft_author
    contract = {"input": {"ready": False}, "output": {"state": "not-ready"}, "failure": "Reject missing ready."}
    companion = {"slug": "verify-recovery", "contract": "Check the observed rollout status."}
    replies = iter([
        {"title": "A rollout", "quickstarts": [{"slug": "Check Rollout", "contract": contract}, companion]},
        {"title": "A rollout", "quickstarts": [{"slug": "check-rollout", "contract": contract}, companion]},
    ])
    calls = []

    def reason(label, system, prompt, record):
        calls.append((label, prompt))
        return next(replies)

    monkeypatch.setattr(author, "_reason", reason)
    plan = author.plan("Teach an OpenShift operator to diagnose a rollout.", lambda *args: None)
    assert plan["operatorConsole"] is True
    assert json.loads(plan["quickstarts"][0]["contract"]) == contract
    assert "contract repair" in calls[1][0] and "lowercase slug" in calls[1][1]


def test_reviewed_rollout_requires_both_quickstarts_and_preserves_their_contracts(monkeypatch):
    author = pipeline.draft_author
    goal = "Teach an OpenShift operator to diagnose missing LAB_MESSAGE in rollout-demo."
    diagnosis = {"slug": "diagnose-rollout-demo-missing-message", "contract": "Draft log contract"}
    recovery = {"slug": "verify-rollout-recovery", "contract": "Draft recovery contract"}
    replies = iter([
        {"title": "A rollout", "quickstarts": [diagnosis]},
        {"title": "A rollout", "quickstarts": [recovery, diagnosis]},
    ])
    monkeypatch.setattr(author, "_reason", lambda *args: next(replies))

    plan = author.plan(goal, lambda *args: None)

    assert plan["operatorConsole"] is True
    assert [item["slug"] for item in plan["quickstarts"]] == [diagnosis["slug"], recovery["slug"]]
    assert "status.observedGeneration" in plan["quickstarts"][1]["contract"]
