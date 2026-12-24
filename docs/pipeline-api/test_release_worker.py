import hashlib
import json
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest

import release_worker as worker
from release_handoff import draft_digest
from stock_release_adapter import StockAuditRelease


def test_worker_resumes_same_draft_without_repeating_completed_work(tmp_path, monkeypatch):
    run = str(uuid4())
    queue = tmp_path / f"{run}.json"
    draft = {"runId": run, "goal": "A new learner goal"}
    draft["draftSha256"] = draft_digest(draft)
    queue.write_text(json.dumps(draft))
    args = SimpleNamespace(state=tmp_path)
    calls = []

    def release(args, request, directory):
        def prepare():
            calls.append(request)
            return {"tested": True}

        assert worker.cached(directory, "candidate", prepare)["tested"]
        if len(calls) == 1 and not (directory / "interrupted").exists():
            (directory / "interrupted").touch()
            raise ValueError("Interrupted")
        return {"readyToOrder": True}

    monkeypatch.setattr(worker, "release", release)
    with pytest.raises(ValueError, match="Interrupted"):
        worker.consume(args, queue)
    assert worker.consume(args, queue) == worker.consume(args, queue) == {"readyToOrder": True}
    assert calls == [draft]
    draft["goal"] = "A different goal"
    with pytest.raises(ValueError, match="fingerprint"):
        queue.write_text(json.dumps(draft))
        worker.consume(args, queue)


def test_worker_does_not_activate_when_gitops_did_not_render_exact_revision(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "verify_proposals", lambda *args: {})
    revision = "a" * 40
    (tmp_path / "intake.yaml").write_text("runtime: {}\n")
    monkeypatch.setattr(worker, "candidate_paths", lambda *args: (tmp_path, [], None, revision, {}))
    monkeypatch.setattr(worker, "publish", lambda *args, **kwargs: {})
    steps = []

    def adapter(args, stage, directory):
        steps.append(stage)
        if stage == "build":
            return {"labRevision": revision, "contentImage": "local/image@sha256:" + "a" * 64}
        return {"revision": revision, "synced": True}

    monkeypatch.setattr(worker, "run_adapter", adapter)
    with pytest.raises(ValueError, match="without syncing"):
        worker.release(SimpleNamespace(owner="example"), {}, tmp_path)
    assert steps == ["build", "gitops"]


def test_one_failing_quickstart_blocks_the_whole_lab_publication(tmp_path, monkeypatch):
    cases = tmp_path / "cases"
    cases.mkdir()
    request = {"code": [{"path": "first.py", "content": "pass"}, {"path": "second.py", "content": "fail"}]}
    for proposal in request["code"]:
        (cases / (proposal["path"] + ".json")).write_text("[]")
    args = SimpleNamespace(cases=cases, runner_image="registry.example/python@sha256:" + "a" * 64)

    def check(image, source, fixtures):
        return {
            "passed": source == b"pass",
            "sourceSha256": hashlib.sha256(source).hexdigest(),
            "casesSha256": hashlib.sha256(fixtures).hexdigest(),
            "runnerImage": image,
        }

    monkeypatch.setattr(worker, "validate", check)
    monkeypatch.setattr(worker, "run_adapter", lambda *args: {"content": "fail", "modelPrompts": ["repair"]})
    monkeypatch.setattr(worker, "candidate_paths", lambda *args: pytest.fail("Do not assemble a partial lab."))
    monkeypatch.setattr(worker, "publish", lambda *args, **kwargs: pytest.fail("Do not publish a partial release."))

    with pytest.raises(ValueError, match=r"Independent acceptance failed for second\.py"):
        worker.release(args, request, tmp_path)
    assert json.loads((tmp_path / "accepted/first.py.json").read_text())["passed"] is True


def test_reused_quickstart_is_retested_and_pinned_without_publishing_a_copy(tmp_path, monkeypatch):
    module = "summarize_stock_by_location.py"
    new = "flag_stock_shortfalls.py"
    release = StockAuditRelease.__new__(StockAuditRelease)
    release.config = SimpleNamespace(owner="example")
    release.directory = tmp_path
    release.repository = "example/new-audit"
    old = tmp_path / "old"
    old.mkdir()
    (old / module).write_text("pass\n")
    image = "registry.example/python@sha256:" + "a" * 64
    accepted = {"passed": True, "checks": [{"passed": True, "result": "matched"}], "runnerImage": image,
                "casesSha256": "b" * 64, "sourceSha256": hashlib.sha256(b"pass\n").hexdigest()}
    (old / "acceptance.json").write_text(json.dumps(accepted))
    revision = release.commit(old, "Previously released QuickStart")
    contract = release.contracts()[module]["checker"]
    pin = {"repository": "https://github.com/example/old", "revision": revision,
           "contractSha256": hashlib.sha256(contract.encode()).hexdigest()}
    library = tmp_path / "library.json"
    library.write_text(json.dumps({module: pin}))
    monkeypatch.setenv("PRAXIS_QUICKSTART_LIBRARY", str(library))
    slug = module.removesuffix(".py").replace("_", "-")
    release.request = {
        "goal": "Use a stock snapshot for a warehouse audit.",
        "plan": {"operatorConsole": False, "reusedQuickStarts": {module: pin},
                 "quickstarts": [{"slug": slug, "contract": contract}]},
        "code": [{"path": new, "content": "pass"}], "workshop": {}, "modelPrompts": [],
    }
    cases = tmp_path / "cases"
    cases.mkdir()
    for name in (module, new):
        (cases / (name + ".json")).write_text("[]")
    args = SimpleNamespace(cases=cases, owner="example", runner_image=image)
    monkeypatch.setattr(worker, "private_repository", lambda repo: 5)
    monkeypatch.setattr(worker, "remote_revision", lambda target: revision)

    def local_fetch(*args):
        if "fetch" in args:
            args = (*args[:-2], str(old), revision)
        return subprocess.check_output(["git", *args]).decode().strip()

    calls = []
    monkeypatch.setattr(worker, "private_git", local_fetch)

    def verify(image, data, fixtures):
        calls.append(data)
        return {**accepted, "sourceSha256": hashlib.sha256(data).hexdigest(),
                "casesSha256": hashlib.sha256(fixtures).hexdigest()}

    monkeypatch.setattr(worker, "validate", verify)
    assert release.supports(release.request["code"])
    receipts = worker.verify_proposals(args, release.request, tmp_path)
    assert calls == [b"pass", b"pass\n"]
    assert receipts[module]["casesSha256"] != accepted["casesSha256"]
    work = tmp_path / "new"
    lab = work / "lab"
    for path in (lab / "pilot", lab / "evidence", lab / "content/modules/ROOT/attachments"):
        path.mkdir(parents=True)
    sources, rows = release.package_quickstarts(work, lab)
    reused, = [row for row in rows if row["reused"]]
    assert reused["revision"] == revision and reused["repository"] == "example/old"
    assert (lab / "content/modules/ROOT/attachments" / module).read_bytes() == b"pass\n"
    assert len(sources) == 2 and rows[0]["repository"] == "example/new-audit-qs-1"
    monkeypatch.setattr(worker, "remote_revision", lambda target: None)
    with pytest.raises(ValueError, match="reviewed private ref"):
        worker.verify_proposals(args, release.request, tmp_path)
