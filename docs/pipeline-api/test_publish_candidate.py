import hashlib
import json

import pytest
import yaml

import publish_candidate as publisher


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    repos = []
    module = b"print('fixture')\n"
    quickstart_url = "https://github.com/review-owner/quickstart"
    for name in ("quickstart", "lab"):
        local = tmp_path / name
        local.mkdir()
        publisher.git("-C", local, "init", "--quiet")
        if name == "quickstart":
            (local / "fixture.py").write_bytes(module)
        else:
            attachment = local / "content/modules/ROOT/attachments/fixture.py"
            attachment.parent.mkdir(parents=True)
            attachment.write_bytes(module)
            pins = local / "pilot/quickstarts.yaml"
            pins.parent.mkdir()
            pins.write_text(yaml.safe_dump({"quickstarts": [{"revision": repos[0][1], "repository": quickstart_url}]}))
        publisher.git("-C", local, "add", ".")
        publisher.git("-C", local, "-c", "user.name=Publisher Test", "-c", "user.email=test@example.invalid",
                      "commit", "--quiet", "-m", "Create reviewed fixture")
        commit = publisher.git("-C", local, "rev-parse", "HEAD")
        remote = tmp_path / f"{name}.git"
        publisher.git("init", "--quiet", "--bare", remote)
        repos.append((local, commit, remote))
    (quickstart, quickstart_rev, qs_remote), (lab, lab_rev, lab_remote) = repos
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    lab_url = "https://github.com/review-owner/lab.git"
    (bundle / "intake.yaml").write_text(yaml.safe_dump({
        "catalog": {"catalog_item_id": "fixture", "status": "draft"},
        "runtime": {"allowed_exposure_policies": ["internal"]},
        "sources": {role: {"repo_url": lab_url, "revision": lab_rev} for role in ("workload", "showroom")},
    }))
    (bundle / "validation.json").write_text(json.dumps({
        "catalog_item_id": "fixture", "validation_status": "pass", "activation_status": "blocked",
        "checks": {"showroom_build": "pass"}, "source_revisions": {"workload": lab_rev, "showroom": lab_rev},
    }))
    (bundle / "evidence.json").write_text(json.dumps({
        "status": "draft", "readyToOrder": False, "labRevision": lab_rev,
        "quickstarts": [{
            "revision": quickstart_rev, "repository": quickstart_url, "module": "fixture.py",
            "acceptance": {
                "passed": True, "sourceSha256": hashlib.sha256(module).hexdigest(), "casesSha256": "a" * 64,
                "runnerImage": "python@sha256:" + "b" * 64, "checks": [{"passed": True, "result": "matched"}],
            },
        }],
    }))
    targets = publisher.targets(bundle, "review-owner", lab, [(quickstart_rev, quickstart)])
    assert [item["revision"] for item in targets] == [quickstart_rev, lab_rev]
    # Use actual Git ref operations against disposable local repos. Only the
    # GitHub metadata call and transport target are substituted.
    for target, remote in zip(targets, (qs_remote, lab_remote)):
        target["url"] = str(remote)
    metadata = {targets[0]["repository"]: 1, targets[1]["repository"]: 2}
    monkeypatch.setattr(publisher, "private_repository", metadata.__getitem__)
    return targets


def test_dry_run_and_repeat_publication(candidate):
    first = candidate[0]
    publisher.git("-C", first["checkout"], "push", first["url"], f"{first['revision']}:refs/heads/work-in-progress")
    preview = publisher.publish(candidate, apply=False)
    assert not preview["published"] and not preview["readyToOrder"]
    assert all(publisher.remote_revision(target) is None for target in candidate)

    published = publisher.publish(candidate, apply=True)
    assert published["published"] and not published["readyToOrder"]
    assert publisher.publish(candidate, apply=True) == published


def test_occupied_ref_blocks_other_sources_before_push(candidate):
    first, second = candidate
    publisher.git("-C", first["checkout"], "push", second["url"], f"{first['revision']}:{second['ref']}")
    with pytest.raises(ValueError, match="already occupied"):
        publisher.publish(candidate, apply=True)
    assert publisher.remote_revision(first) is None
    assert publisher.remote_revision(second) == first["revision"]


def test_public_repository_rejected(monkeypatch):
    details = {"id": 2, "full_name": "review-owner/lab", "private": False, "visibility": "public"}
    monkeypatch.setattr(publisher.subprocess, "check_output", lambda *args, **kwargs: json.dumps(details))
    with pytest.raises(ValueError, match="private GitHub repository"):
        publisher.private_repository("review-owner/lab")
