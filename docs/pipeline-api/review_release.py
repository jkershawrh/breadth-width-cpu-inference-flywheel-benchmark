"""Bind separate publication and cold rehearsal receipts to a draft candidate."""

import argparse
import hashlib
import json
from pathlib import Path
import sys

import yaml

from publish_candidate import release_ref, repository
from verify_rehearsal import PINNED_IMAGE, Rejected, timestamp


def review(bundle, owner, publication, rehearsal):
    candidate = json.loads((bundle / "evidence.json").read_bytes())
    validation = json.loads((bundle / "validation.json").read_bytes())
    intake = yaml.safe_load((bundle / "intake.yaml").read_bytes())
    catalog_id = intake["catalog"]["catalog_item_id"]
    revision = candidate["labRevision"]
    showroom = intake["sources"]["showroom"]
    if (
        candidate["status"] != "draft" or candidate["readyToOrder"] is not False or
        intake["catalog"]["status"] != "draft" or intake["runtime"]["allowed_exposure_policies"] != ["internal"] or
        validation["catalog_item_id"] != catalog_id or validation["validation_status"] != "pass" or
        validation["activation_status"] != "blocked" or validation["checks"]["showroom_build"] != "pass" or
        any(intake["sources"][role]["revision"] != revision or validation["source_revisions"][role] != revision
            for role in ("workload", "showroom")) or
        repository(showroom["repo_url"], owner) != repository(intake["sources"]["workload"]["repo_url"], owner)
    ):
        raise ValueError("The review requires a validated draft with one internal lab revision.")

    expected = [(repository(row["repository"], owner), row["revision"]) for row in candidate["quickstarts"]]
    expected.append((repository(showroom["repo_url"], owner), revision))
    if len(expected) < 2 or len({name for name, _ in expected}) != len(expected):
        raise ValueError("The lab and its quickstarts must use distinct approved repositories.")
    published = publication["sources"]
    if (
        publication["published"] is not True or publication["readyToOrder"] is not False or
        len(published) != len(expected) or {(row["repository"], row["revision"]) for row in published} != set(expected) or
        any(row["verifiedPrivateRef"] is not True or row["ref"] not in (
            release_ref(row["revision"]), f"refs/heads/work-in-progress/{row['revision'][:12]}",
        )
            for row in published)
    ):
        raise ValueError("Private publication must verify the exact lab and quickstart commits.")

    content_image = rehearsal["contentImage"]
    if (
        rehearsal["coldRehearsalPassed"] is not True or rehearsal["readyToOrder"] is not False or
        rehearsal["catalogId"] != catalog_id or rehearsal["labRevision"] != revision or
        not PINNED_IMAGE.fullmatch(content_image) or
        (showroom.get("content_image") and showroom["content_image"] != content_image) or
        not all(rehearsal.get(key) for key in ("namespaceUid", "showroomPodUid", "learnerJobUid")) or
        not PINNED_IMAGE.fullmatch(rehearsal["terminalImage"]) or rehearsal["leftPaneLinkCount"] < 1
    ):
        raise ValueError("The cold rehearsal does not match the private lab revision and image.")
    verified_at = timestamp(rehearsal["verifiedAt"]).isoformat(timespec="seconds")
    source = bundle / "showroom-build" / "bundle"
    if (source / ".source-revision").read_text(encoding="utf-8").strip() != revision:
        raise ValueError("The packaged Showroom source marker does not match the reviewed revision.")
    root = source / "content" / "modules" / "ROOT"
    pages = list((root / "pages").glob("*.adoc"))
    attachments = list((root / "attachments").iterdir())
    if not pages or not attachments or any(not path.is_file() or path.is_symlink() for path in attachments):
        raise ValueError("The bundle must contain guide pages and regular exercise attachments.")
    expected_attachments = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in attachments}
    if rehearsal["packagedGuidePageCount"] != len(pages) or rehearsal["attachments"] != expected_attachments:
        raise ValueError("The rehearsal did not verify all of the bundled guide pages and exercise files.")
    screenshots = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                   for path in (root / "assets" / "images" / "console").glob("*.png")}
    if rehearsal.get("consoleScreenshots", {}) != screenshots:
        raise ValueError("The rehearsal did not serve the exact bundled Console screenshots.")
    if screenshots and rehearsal.get("consoleTabVerified") is not True:
        raise ValueError("The rehearsal did not verify the learner's OpenShift Console tab.")
    gates = intake["runtime"]["workload"]["readiness"]
    jobs = [gate["name"] for gate in gates if gate.get("group") == "batch" and gate.get("plural") == "jobs"
            and gate.get("condition_type") == "Complete" and gate.get("expected_status") == "True"]
    if len(jobs) != 1 or rehearsal.get("learnerJob") != jobs[0]:
        raise ValueError("The rehearsal must verify the candidate's configured learner readiness Job.")
    return {
        "catalogId": catalog_id, "labRevision": revision, "contentImage": content_image,
        "labRepository": "https://github.com/" + repository(showroom["repo_url"], owner), "learnerJob": jobs[0],
        "quickstartEvidence": [
            {"repository": item["repository"], "revision": item["revision"], "module": item["module"],
             "acceptance": item["acceptance"]}
            for item in candidate["quickstarts"] if "acceptance" in item
        ],
        "privatePublicationVerified": True, "coldRehearsalVerified": True,
        **({"learnerPermissionProfile": intake["runtime"]["learner_permission_profile"],
            "showroomRuntimeImages": intake["runtime"]["showroom_runtime_images"]}
           if intake["runtime"].get("learner_permission_profile") else {}),
        "publishedConsoleScreenshots": screenshots,
        "rehearsalVerifiedAt": verified_at, "readyToOrder": False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--owner", required=True, help="Approved GitHub repository owner")
    parser.add_argument("--publication", type=Path, required=True)
    parser.add_argument("--rehearsal", type=Path, required=True)
    args = parser.parse_args()
    try:
        publication = json.loads(args.publication.read_bytes())
        rehearsal = json.loads(args.rehearsal.read_bytes())
        print(json.dumps(review(args.bundle, args.owner, publication, rehearsal), indent=2))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, Rejected, yaml.YAMLError) as error:
        print(f"Release evidence review blocked: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
