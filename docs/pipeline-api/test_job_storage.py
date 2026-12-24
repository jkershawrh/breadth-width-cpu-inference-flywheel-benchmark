from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

import app as pipeline


@pytest.fixture
def durable(monkeypatch, tmp_path):
    queued = []
    state_dir = tmp_path / "state"
    monkeypatch.setenv("PIPELINE_ORDER_KEY", "test-operator")
    monkeypatch.setattr(pipeline, "jobs", {})
    monkeypatch.setattr(pipeline.workers, "submit", lambda function, job: queued.append((function, job)))
    monkeypatch.setattr(pipeline, "store", None)

    def restart():
        queued.clear()
        pipeline.jobs.clear()
        if pipeline.store is not None:
            pipeline.store.owner.close()
        monkeypatch.setattr(pipeline, "store", pipeline.JobStore(state_dir))

    def finish():
        function, job = queued.pop(0)
        function(job)

    restart()
    with pipeline.app.test_client() as client:
        yield client, queued, finish, restart
    pipeline.store.owner.close()


def test_completed_order_remains_idempotent_and_expiration_is_rechecked(durable, monkeypatch):
    client, queued, finish, restart = durable
    run_id = str(uuid4())
    data = {"prompt": "Audio", "automatic": True, "requestId": run_id}
    headers = {"X-Praxis-Order-Key": "test-operator"}
    path = f"/api/prompt/{run_id}/status"
    now = datetime.now(timezone.utc)
    calls = []

    monkeypatch.setattr(pipeline, "scaffold", lambda job: "Planned")
    monkeypatch.setattr(pipeline, "verify_quickstarts", lambda job: "Checked")

    def compose(job):
        job["profile"] = {"orderProfile": "cpu-audio"}
        job["lab"] = {"revision": "proof"}
        return "Rendered"

    def provision(job_id, profile):
        calls.append((job_id, profile))
        return {
            "labRevision": "proof", "seatCount": 1, "learnerVerified": True, "workshopId": "example",
            "verifiedAt": now.isoformat(), "expiresAt": (now + timedelta(minutes=1)).isoformat(),
            "workshopUrl": "https://workshop.example/guide", "learnerUrl": "https://learner.example",
        }

    monkeypatch.setattr(pipeline, "compose_lab", compose)
    monkeypatch.setattr(pipeline, "provision_seat", provision)
    assert client.post("/api/prompt", json=data, headers=headers).status_code == 202
    finish()
    completed = client.get(path, headers=headers).get_json()
    assert completed["launchpad"]["workshopId"] == "example"
    assert not pipeline.store.workspace(run_id).exists()
    restart()

    assert client.get(path).status_code == 403
    assert client.get(path, headers=headers).get_json() == completed
    assert client.post("/api/prompt", json=data, headers=headers).get_json() == completed
    assert client.post("/api/prompt", json={**data, "prompt": "Different"}, headers=headers).status_code == 409
    assert not queued and calls == [(run_id, "cpu-audio")]

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return (now + timedelta(hours=1)).astimezone(tz)

    monkeypatch.setattr(pipeline, "datetime", Later)
    expired = client.get(path, headers=headers).get_json()
    assert expired["status"] == "blocked"
    assert not expired["orderable"] and "launchpad" not in expired


def test_manual_continue_restores_workspace_and_evidence(durable, monkeypatch):
    client, _, finish, restart = durable

    def scaffold(job):
        workspace = pipeline.workspace_path(job)
        source = workspace / "example"
        source.mkdir()
        (source / "fixture").write_text("source proof")
        job.update(sources=[source], profileDir=workspace, quickstarts=[{"name": "example", "status": "pending"}])
        return "Scaffolded"

    def verify(job):
        assert isinstance(job["profileDir"], Path)
        assert (job["sources"][0] / "fixture").read_text() == "source proof"
        job["quickstarts"][0]["status"] = "verified"
        job["logs"].append({"stage": 2, "check": "fixture", "exitCode": 0, "output": "source proof"})
        return "Checked"

    monkeypatch.setattr(pipeline, "scaffold", scaffold)
    monkeypatch.setattr(pipeline, "verify_quickstarts", verify)
    response = client.post("/api/prompt", json={"prompt": "Manual"})
    path = response.headers["Location"]
    finish()
    restart()
    assert client.get(path).get_json()["nextStage"] == 2
    assert client.post(path.removesuffix("/status") + "/continue?stage=2").status_code == 202
    finish()
    restart()
    verified = client.get(path).get_json()
    assert verified["nextStage"] == 3
    assert verified["quickstarts"][0]["status"] == "verified"
    assert verified["logs"][0]["output"] == "source proof"


def test_blocked_and_interrupted_final_stage_retry_same_run(durable, monkeypatch):
    client, queued, finish, restart = durable
    calls = []
    headers = {"X-Praxis-Order-Key": "test-operator"}
    run_id = str(uuid4())
    data = {"prompt": "Pinned lab", "prepare": True, "requestId": run_id}
    path = f"/api/prompt/{run_id}"

    def plan(job):
        calls.append("plan")
        pipeline.prompt_recorder(job)("intent", [{"role": "user", "content": "Pinned lab"}])
        return "Planned"

    def compose(job):
        job.update(profile={"prepareProfile": "inventory"}, lab={"revision": "proof"})
        return "Composed"

    def readiness(profile):
        calls.append(profile)
        if calls.count(profile) == 1:
            raise pipeline.OrderError("No capacity")
        return {"labRevision": "proof", "seatCount": 1, "catalogUrl": "https://launchpad.example/catalog"}

    monkeypatch.setattr(pipeline, "plan_preparation", plan)
    monkeypatch.setattr(pipeline, "verify_quickstarts", lambda job: "Checked")
    monkeypatch.setattr(pipeline, "compose_lab", compose)
    monkeypatch.setattr(pipeline, "check_readiness", readiness)
    assert client.post("/api/prompt", json=data, headers=headers).status_code == 202
    finish()
    restart()
    assert client.get(path, headers=headers).get_json()["status"] == "blocked"
    assert client.post("/api/prompt", json=data, headers=headers).get_json()["status"] == "running"
    restart()  # The accepted retry did not record a completion.
    interrupted = client.get(path, headers=headers).get_json()
    assert [stage["status"] for stage in interrupted["stages"]] == ["verified"] * 3 + ["failed"]
    assert "interrupted" in interrupted["stages"][-1]["detail"]
    assert not queued and calls == ["plan", "inventory"]

    for _ in range(2):
        assert client.post("/api/prompt", json=data, headers=headers).status_code == 202
    assert len(queued) == 1
    finish()
    restart()
    completed = client.get(path, headers=headers).get_json()
    assert completed["readyRelease"]["labRevision"] == "proof"
    assert completed["modelPrompts"][0]["label"] == "intent"
    assert calls == ["plan", "inventory", "inventory"]


def test_interrupted_early_stage_is_failed_and_not_replayed(durable):
    client, queued, _, restart = durable
    headers = {"X-Praxis-Order-Key": "test-operator"}
    run_id = str(uuid4())
    data = {"prompt": "Pinned lab", "automatic": True, "requestId": run_id}
    assert client.post("/api/prompt", json=data, headers=headers).status_code == 202
    restart()
    state = client.get(f"/api/prompt/{run_id}", headers=headers).get_json()
    assert [stage["status"] for stage in state["stages"]] == ["failed", "pending", "pending", "pending"]
    assert client.post("/api/prompt", json=data, headers=headers).get_json() == state
    assert not queued and not pipeline.store.workspace(run_id).exists()


def test_unavailable_checkpoint_does_not_dispatch_job(durable, monkeypatch):
    client, queued, _, _ = durable
    headers = {"X-Praxis-Order-Key": "test-operator"}
    data = {"prompt": "Audio", "automatic": True, "requestId": str(uuid4())}

    def fail_replace(source, target):
        raise OSError("Storage unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(pipeline.os, "replace", fail_replace)
        assert client.post("/api/prompt", json=data, headers=headers).status_code == 503
    assert not queued
    assert client.post("/api/prompt", json=data, headers=headers).status_code == 202
    assert len(queued) == 1
