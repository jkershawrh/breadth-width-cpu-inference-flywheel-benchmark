import json
import threading
import uuid
from http.server import ThreadingHTTPServer

import pytest
import requests

import app as pipeline
import order_broker
from release_handoff import catalog_expectation


def test_scoped_readiness_requires_clean_security_receipts_for_the_exact_release():
    revision = "a" * 40
    image = "registry/lab@sha256:" + "b" * 64
    quickstart = "c" * 40
    pins = {
        name: f"registry/{name}@sha256:" + char * 64
        for name, char in zip(("antora", "proxy", "content", "terminal"), "1234")
    }
    advisory_results = {reference: [] for reference in (image, *pins.values())}
    review = {
        "catalogId": "operator-lab", "labRevision": revision, "contentImage": image,
        "learnerJob": "operator-learner", "labRepository": "https://github.com/example/operator-lab",
        "learnerPermissionProfile": "rollout", "quickstartEvidence": [{"revision": quickstart}],
        "showroomRuntimeImages": pins,
        "sourceSecurity": {key: {"revision": ref, "gitleaksVersion": "8.30.1", "highOrCriticalAdvisories": []}
                           for key, ref in (("lab", revision), ("quickstart", quickstart))},
        "runtimeSecurity": {
            "labRevision": revision, "contentImage": image, "renderedPermissions": "rollout",
            "renderedSha256": "d" * 64, "highOrCriticalAdvisories": advisory_results, "scanFailures": {},
        },
    }
    assert catalog_expectation(review)["learnerPermissionProfile"] == "rollout"
    assert catalog_expectation(review)["showroomRuntimeImages"] == pins
    advisory_results.pop(pins["terminal"])
    with pytest.raises(ValueError, match="clean, revision-bound"):
        catalog_expectation(review)
    advisory_results[pins["terminal"]] = []
    review["runtimeSecurity"]["highOrCriticalAdvisories"][image] = ["CVE-2099-1234"]
    with pytest.raises(ValueError, match="clean, revision-bound"):
        catalog_expectation(review)
    review["runtimeSecurity"]["highOrCriticalAdvisories"][image] = []
    review["sourceSecurity"]["quickstart"]["revision"] = "e" * 40
    with pytest.raises(ValueError, match="clean, revision-bound"):
        catalog_expectation(review)


def test_durable_operator_handoff_reaches_only_ready_to_order(monkeypatch, tmp_path):
    store = pipeline.JobStore(tmp_path / "state")
    queued = []
    monkeypatch.setattr(pipeline, "jobs", {})
    monkeypatch.setattr(pipeline, "store", store)
    monkeypatch.setattr(pipeline.workers, "submit", lambda fn, job: queued.append((fn, job)))
    monkeypatch.setattr(pipeline, "release_dir", tmp_path / "no-pinned-profiles")
    monkeypatch.setenv("PIPELINE_ORDER_KEY", "operator")
    monkeypatch.setenv("PIPELINE_RELEASE_KEY", "release-worker")
    monkeypatch.setenv("PIPELINE_RELEASE_QUEUE", str(tmp_path / "queue"))
    monkeypatch.setattr(pipeline.draft_author, "configured", lambda: True)
    monkeypatch.setattr(pipeline, "provision_seat", lambda *args: pytest.fail("Preparation must never order"))

    def plan(prompt, record):
        record("reasoning", [{"role": "user", "content": prompt}])
        return {"title": "Diagnose a rollout", "operatorConsole": True, "quickstarts": [{"slug": "rollout"}]}

    monkeypatch.setattr(pipeline.draft_author, "plan", plan)
    monkeypatch.setattr(pipeline.draft_author, "propose", lambda *args: [{"path": "rollout.py", "content": "pass"}])
    monkeypatch.setattr(pipeline.draft_author, "workshop", lambda *args: {"minutes": 60, "modules": []})
    checks = []

    def verify(*, candidate):
        checks.append(candidate)
        return {"labRevision": "a" * 40, "seatCount": 1, "catalogUrl": "https://launchpad.example/catalog",
                "catalogId": "operator-lab", "readyToOrder": True}

    monkeypatch.setattr(pipeline, "check_readiness", verify)
    run_id = str(uuid.uuid4())
    browser = {"X-Praxis-Order-Key": "operator"}
    worker = {"Authorization": "Bearer release-worker"}
    state_url = f"/api/prompt/{run_id}/status"
    review_url = f"/api/release/{run_id}/review"
    submit = {"prompt": "OpenShift operator rollout", "prepare": True, "requestId": run_id}

    def run_stage():
        fn, job = queued.pop(0)
        fn(job)

    try:
        with pipeline.app.test_client() as client:
            assert client.post("/api/prompt", headers=browser, json=submit).status_code == 202
            run_stage()
            assert client.get(state_url, headers=browser).get_json()["status"] == "waiting"
            assert client.get(review_url, headers=browser).status_code == 403
            assert client.get(review_url, headers=worker).get_json()["status"] == "waiting"
            assigned = json.loads((tmp_path / "queue" / f"{run_id}.json").read_text())
            assert assigned["plan"]["operatorConsole"] is True and assigned["modelPrompts"][0]["label"] == "reasoning"
            store.owner.close()
            store = pipeline.JobStore(tmp_path / "state")
            monkeypatch.setattr(pipeline, "store", store)
            assert client.get(state_url, headers=browser).get_json()["status"] == "waiting"

            review = {
                "catalogId": "operator-lab", "labRevision": "a" * 40, "learnerJob": "operator-learner",
                "labRepository": "https://github.com/example/operator-lab", "contentImage": "registry/lab@sha256:" + "b" * 64,
                "privatePublicationVerified": True, "coldRehearsalVerified": True, "readyToOrder": False,
                "quickstartEvidence": [{"repository": "https://github.com/example/rollout-checker"}],
            }
            receipt = {"draftSha256": assigned["draftSha256"], "review": review}
            assert client.post(review_url, headers=browser, json=receipt).status_code == 403
            assert client.post(review_url, headers=worker, json=receipt).status_code == 400
            receipt["operatorConsole"] = {"learnerPermissions": True, "labRevision": review["labRevision"],
                                          "access": "c" * 64, "topology": "d" * 64, "diagnosis": "e" * 64}
            assert client.post(review_url, headers=worker, json={**receipt, "draftSha256": "old"}).status_code == 400
            assert client.post(review_url, headers=worker, json=receipt).status_code == 400
            review["publishedConsoleScreenshots"] = {step + ".png": receipt["operatorConsole"][step]
                                                    for step in ("access", "topology", "diagnosis")}
            assert not checks
            assert client.post(review_url, headers=worker, json=receipt).status_code == 202
            assert client.post(review_url, headers=worker, json=receipt).status_code == 202
            assert len(queued) == 1
            run_stage()
            result = client.get(state_url, headers=browser).get_json()
            assert result["readyRelease"]["readyToOrder"] and result["releaseEvidence"] == receipt
            assert result["stages"][1]["status"] == result["stages"][2]["status"] == "verified"
            assert client.get(review_url, headers=worker).get_json()["readyRelease"] == result["readyRelease"]
            assert "launchpad" not in result
            assert len(checks) == 1
    finally:
        store.owner.close()


def test_dynamic_broker_verifies_matching_source_and_cannot_order(monkeypatch):
    expected = {
        "catalog": "operator-lab", "revision": "a" * 40, "content_digest": "sha256:" + "b" * 64,
        "learner_job": "operator-learner", "repository": "https://github.com/example/operator-lab",
        "image": "registry/lab@sha256:" + "b" * 64,
    }
    meta = {
        "workload_revision": expected["revision"], "showroom_content_ref": expected["revision"],
        "showroom_content_image": expected["image"], "allowed_exposure_policies": ["internal"],
        "max_workshop_seats": 1, "workload_repo": "git@github.com:example/operator-lab.git",
        "workload_gitops_ready": True, "showroom_content_repo_url": expected["repository"],
        "workshop_cluster_ref": "flightpath",
        "workload_readiness": [{"group": "batch", "version": "v1", "plural": "jobs", "name": expected["learner_job"],
                                "condition_type": "Complete", "expected_status": "True"}],
    }
    calls = []

    def launchpad(method, path, **kwargs):
        calls.append((method, path))
        if method == "GET":
            return {"status": "active", "metadata": meta}
        assert path == "/workshops/capacity-preview"
        assert kwargs["json"]["num_users"] == 1
        assert kwargs["json"]["exposure_policy"] == "internal"
        return {"can_provision": True, "selected_cluster": "flightpath",
                "learner_permission_profile": meta.get("verified_learner_permission_profile")}

    monkeypatch.setenv("BROKER_PORTAL_URL", "https://launchpad.example")
    monkeypatch.setattr(order_broker, "launchpad", launchpad)
    assert order_broker.check_catalog(expected)["readyToOrder"] is True
    assert calls == [("GET", "/catalog/operator-lab"), ("POST", "/workshops/capacity-preview")]
    meta["workload_repo"] = "git@github.com:example/unrelated.git"
    with pytest.raises(order_broker.Rejected, match="does not match"):
        order_broker.check_catalog(expected)
    assert calls[-1] == ("GET", "/catalog/operator-lab")
    meta["workload_repo"] = "git@github.com:example/operator-lab.git"
    pins = {name: f"registry/{name}@sha256:" + "c" * 64 for name in ("antora", "proxy", "content", "terminal")}
    scoped = {**expected, "learner_permission_profile": "rollout", "showroom_runtime_images": pins}
    with pytest.raises(order_broker.Rejected, match="learner permissions profile"):
        order_broker.check_catalog(scoped)
    assert calls[-1] == ("GET", "/catalog/operator-lab")
    meta["learner_permission_profile"] = "rollout"
    with pytest.raises(order_broker.Rejected, match="runtime image digests"):
        order_broker.check_catalog(scoped)
    meta["showroom_runtime_images"] = {**pins, "terminal": "registry/terminal@sha256:" + "d" * 64}
    with pytest.raises(order_broker.Rejected, match="runtime image digests"):
        order_broker.check_catalog(scoped)
    assert calls[-1] == ("GET", "/catalog/operator-lab")
    meta["showroom_runtime_images"] = pins
    with pytest.raises(order_broker.Rejected, match="did not verify"):
        order_broker.check_catalog(scoped)
    meta["verified_learner_permission_profile"] = "rollout"
    assert order_broker.check_catalog(scoped)["readyToOrder"] is True


def test_broker_http_release_endpoint_has_no_order_transition(monkeypatch):
    monkeypatch.setenv("BROKER_TOKEN", "readiness-client")
    checked = []
    monkeypatch.setattr(order_broker, "find_order", lambda *args: pytest.fail("Release HTTP must not order"))
    monkeypatch.setattr(order_broker, "check_catalog", lambda proof: checked.append(proof) or {"readyToOrder": True})
    payload = {"catalogId": "operator-lab", "labRevision": "a" * 40, "contentImage": "registry/lab@sha256:" + "b" * 64,
               "learnerJob": "operator-learner", "labRepository": "https://github.com/example/operator-lab"}
    with ThreadingHTTPServer(("127.0.0.1", 0), order_broker.Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            headers = {"Authorization": "Bearer readiness-client"}
            assert requests.post(base + "/release-readiness", json=payload, timeout=3).status_code == 401
            assert requests.post(base + "/orders/cpu-audio", json=payload, headers=headers, timeout=3).status_code == 404
            assert requests.post(base + "/release-readiness", json={}, headers=headers, timeout=3).status_code == 400
            response = requests.post(base + "/release-readiness", json=payload, headers=headers, timeout=3)
            assert response.status_code == 200 and response.json()["readyToOrder"]
            assert len(checked) == 1 and checked[0]["catalog"] == "operator-lab"
            scoped = {**payload, "learnerPermissionProfile": "rollout"}
            assert requests.post(base + "/release-readiness", json=scoped, headers=headers, timeout=3).status_code == 400
            scoped["showroomRuntimeImages"] = {
                name: f"registry/{name}@sha256:" + "c" * 64 for name in ("antora", "proxy", "content", "terminal")
            }
            response = requests.post(base + "/release-readiness", json=scoped, headers=headers, timeout=3)
            assert response.status_code == 200
            assert checked[1]["showroom_runtime_images"] == scoped["showroomRuntimeImages"]
        finally:
            server.shutdown()
            thread.join()
