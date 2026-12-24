import hashlib
import json

import pytest
import yaml

from review_release import review


@pytest.fixture
def reviewed(tmp_path):
    lab, quickstart = "1" * 40, "2" * 40
    image = "registry.example/showroom@sha256:" + "3" * 64
    (tmp_path / "evidence.json").write_text(json.dumps({
        "status": "draft", "readyToOrder": False, "labRevision": lab,
        "quickstarts": [{"repository": "https://github.com/example/quickstart", "revision": quickstart}],
    }))
    (tmp_path / "validation.json").write_text(json.dumps({
        "catalog_item_id": "lab", "validation_status": "pass", "activation_status": "blocked",
        "checks": {"showroom_build": "pass"}, "source_revisions": {"workload": lab, "showroom": lab},
    }))
    (tmp_path / "intake.yaml").write_text(yaml.safe_dump({
        "catalog": {"catalog_item_id": "lab", "status": "draft"}, "runtime": {
            "allowed_exposure_policies": ["internal"], "workload": {"readiness": [{
                "name": "learner", "group": "batch", "plural": "jobs", "condition_type": "Complete", "expected_status": "True",
            }]},
        },
        "sources": {role: {"repo_url": "https://github.com/example/lab", "revision": lab}
                    for role in ("workload", "showroom")},
    }))
    source = tmp_path / "showroom-build" / "bundle"
    content = source / "content" / "modules" / "ROOT"
    (content / "pages").mkdir(parents=True)
    (content / "attachments").mkdir()
    (content / "pages" / "index.adoc").write_text("= Index\n")
    (content / "attachments" / "exercise.py").write_bytes(b"print('exercise')\n")
    (source / ".source-revision").write_text(lab + "\n")
    publication = {
        "published": True, "readyToOrder": False,
        "sources": [{"repository": f"example/{name}", "revision": revision, "verifiedPrivateRef": True,
                     "ref": f"refs/heads/work-in-progress/{revision[:12]}"}
                    for name, revision in (("lab", lab), ("quickstart", quickstart))],
    }
    rehearsal = {
        "coldRehearsalPassed": True, "readyToOrder": False, "catalogId": "lab", "labRevision": lab,
        "contentImage": image, "terminalImage": image, "verifiedAt": "2026-12-23T05:24:48Z",
        "namespaceUid": "ns", "showroomPodUid": "pod", "learnerJobUid": "job", "learnerJob": "learner",
        "leftPaneLinkCount": 1, "packagedGuidePageCount": 1,
        "attachments": {"exercise.py": hashlib.sha256(b"print('exercise')\n").hexdigest()},
    }
    return tmp_path, publication, rehearsal


def test_review_binds_publication_and_rehearsal_without_promotion(reviewed):
    bundle, publication, rehearsal = reviewed
    result = review(bundle, "example", publication, rehearsal)
    assert result["privatePublicationVerified"] and result["coldRehearsalVerified"]
    assert result["readyToOrder"] is False


def test_review_rejects_mismatched_exercise_bytes(reviewed):
    bundle, publication, rehearsal = reviewed
    rehearsal["attachments"]["exercise.py"] = "0" * 64
    with pytest.raises(ValueError, match="exercise files"):
        review(bundle, "example", publication, rehearsal)


def test_review_rejects_stale_publication(reviewed):
    bundle, publication, rehearsal = reviewed
    publication["sources"][1]["revision"] = "0" * 40
    with pytest.raises(ValueError, match="exact lab and quickstart commits"):
        review(bundle, "example", publication, rehearsal)


def test_review_requires_the_published_screenshot_bytes_and_console_tab(reviewed):
    bundle, publication, rehearsal = reviewed
    images = bundle / "showroom-build" / "bundle" / "content" / "modules" / "ROOT" / "assets" / "images" / "console"
    images.mkdir(parents=True)
    (images / "access.png").write_bytes(b"fixture")
    with pytest.raises(ValueError, match="exact bundled Console screenshots"):
        review(bundle, "example", publication, rehearsal)

    rehearsal["consoleScreenshots"] = {"access.png": hashlib.sha256(b"fixture").hexdigest()}
    with pytest.raises(ValueError, match="Console tab"):
        review(bundle, "example", publication, rehearsal)

    rehearsal["consoleTabVerified"] = True
    assert review(bundle, "example", publication, rehearsal)["publishedConsoleScreenshots"] == rehearsal["consoleScreenshots"]
