"""Prepare a local, non-orderable Launchpad review bundle from verified commits."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import tempfile

import yaml

from verify_rehearsal import PINNED_IMAGE

REVISION = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")


def git(checkout, *args):
    env = os.environ.copy()
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(name, None)
    return subprocess.check_output(["git", "-C", str(checkout), *args], env=env, timeout=90)


def check_revision(revision):
    if not REVISION.fullmatch(revision):
        raise ValueError("Every source must identify a full commit SHA.")


def check_quickstart(checkout, revision, module, receipt):
    check_revision(revision)
    if git(checkout, "rev-parse", f"{revision}^{{commit}}").decode().strip() != revision:
        raise ValueError("The quickstart revision must identify a commit.")
    path = PurePosixPath(module)
    if path.is_absolute() or ".." in path.parts or path.suffix != ".py":
        raise ValueError("Provide a relative Python module path in the quickstart commit.")
    source = git(checkout, "show", f"{revision}:{path}")
    checks = receipt.get("checks")
    if (
        receipt.get("passed") is not True or
        receipt.get("sourceSha256") != hashlib.sha256(source).hexdigest() or
        not DIGEST.fullmatch(receipt.get("casesSha256", "")) or
        not re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", receipt.get("runnerImage", "")) or
        not isinstance(checks, list) or not checks or any(
            not isinstance(check, dict) or check.get("passed") is not True or check.get("result") != "matched"
            for check in checks
        )
    ):
        raise ValueError("Each quickstart must have passing evidence for the exact committed module.")
    return {"revision": revision, "module": str(path), "acceptance": receipt}


def bind_quickstarts(lab, revision, quickstarts):
    pinned = yaml.safe_load(git(lab, "show", f"{revision}:pilot/quickstarts.yaml"))["quickstarts"]
    repositories = {item["revision"]: item["repository"] for item in pinned}
    revisions = {proof["revision"] for proof in quickstarts}
    if len(revisions) != len(quickstarts) or len(revisions) != len(pinned) or revisions != repositories.keys():
        raise ValueError("Supply one acceptance receipt per quickstart pinned in the lab.")
    if len({url.rstrip("/").removesuffix(".git").casefold() for url in repositories.values()}) != len(pinned):
        raise ValueError("Every quickstart pinned in the lab needs a distinct source repository.")
    for proof in quickstarts:
        proof["repository"] = repositories[proof["revision"]]
        attachment = "content/modules/ROOT/attachments/" + PurePosixPath(proof["module"]).name
        published = git(lab, "show", f"{revision}:{attachment}")
        if hashlib.sha256(published).hexdigest() != proof["acceptance"]["sourceSha256"]:
            raise ValueError(f"The lab attachment {attachment} does not match the tested module.")
    return quickstarts


def normalize_showroom_modes(build):
    # OpenShift assigns a runtime UID different from the image owner.
    # The surrounding candidate directory remains private on the worker.
    for path in [build, *build.rglob("*")]:
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            path.chmod(0o755)
        elif stat.S_ISREG(mode):
            path.chmod(0o755 if mode & 0o111 else 0o644)
        else:
            raise ValueError(f"Unexpected file type in the Showroom build context: {path.name}")


def prepare(args):
    check_revision(args.revision)
    if git(args.lab, "rev-parse", "HEAD").decode().strip() != args.revision or git(
        args.lab, "status", "--porcelain", "--untracked-files=all"
    ):
        raise ValueError("The lab checkout must be clean and at the exact requested revision.")
    intake_text = args.intake.read_text(encoding="utf-8")
    intake = yaml.safe_load(intake_text)
    if intake["catalog"].get("status") != "draft" or intake["runtime"].get("allowed_exposure_policies") != ["internal"]:
        raise ValueError("Candidate intake must be a draft with internal exposure only.")
    if any(intake["sources"][source]["revision"] != args.revision for source in ("workload", "showroom")):
        raise ValueError("The draft's workload and Showroom must use the reviewed lab commit.")
    chart_path = PurePosixPath(intake["sources"]["workload"]["deploy_path"])
    loader_image = getattr(args, "content_loader_image", None)
    if loader_image is not None and not PINNED_IMAGE.fullmatch(loader_image):
        raise ValueError("The content loader replacement must be pinned by digest.")
    if chart_path.is_absolute() or ".." in chart_path.parts or not chart_path.parts:
        raise ValueError("The learner Helm chart must be within the reviewed lab commit.")
    quickstarts = [
        check_quickstart(checkout, revision, module, json.loads(Path(receipt).read_text(encoding="utf-8")))
        for checkout, revision, module, receipt in args.quickstart
    ]
    bind_quickstarts(args.lab, args.revision, quickstarts)
    blockers = intake.setdefault("certification", {}).setdefault("activation_blockers", [])
    review_blocker = "Private publication and a cold Launchpad rehearsal have not been verified by candidate preparation."
    if review_blocker not in blockers:
        blockers.append(review_blocker)

    # Use a throwaway checkout so Antora can write its site without touching the reviewed tree.
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise ValueError("The output directory must not already exist.")
    launchpad = args.launchpad.resolve()
    onboarding = [sys.executable, str(launchpad / "scripts" / "catalog_onboarding.py")]
    prepare_showroom = getattr(args, "showroom_packager", None)
    if prepare_showroom is None:
        prepare_showroom = launchpad / "workshop-images" / "showroom-pinned-source" / "prepare.sh"
    with tempfile.TemporaryDirectory(prefix=".candidate-", dir=output.parent) as directory:
        root = Path(directory)
        source, bundle = root / "source", root / "bundle"
        git(args.lab, "clone", "--quiet", "--no-local", "--no-checkout", "--", str(args.lab.resolve()), str(source))
        git(source, "checkout", "--quiet", "--detach", args.revision)
        bundle.mkdir(mode=0o700)
        draft, catalog, report = (bundle / name for name in ("intake.yaml", "catalog-item.yaml", "validation.json"))
        draft.write_text(yaml.safe_dump(intake, sort_keys=False), encoding="utf-8")
        subprocess.run([*onboarding, "render", str(draft), "--output", str(catalog)], check=True, timeout=60)
        permission_profile = intake["runtime"].get("learner_permission_profile")
        if permission_profile:
            metadata = yaml.safe_load(catalog.read_bytes())["metadata"]
            if metadata.get("learner_permission_profile") != permission_profile:
                raise ValueError("Launchpad catalog rendering did not retain the learner permissions profile.")
            if metadata.get("showroom_runtime_images") != intake["runtime"].get("showroom_runtime_images"):
                raise ValueError("Launchpad catalog rendering did not retain the reviewed runtime image pins.")
        subprocess.run([
            *onboarding, "validate", str(draft), "--catalog", str(catalog),
            "--workload-dir", str(source), "--showroom-dir", str(source), "--build-showroom",
            "--antora-bin", str(args.antora.resolve()), "--report", str(report),
        ], check=True, timeout=240)
        subprocess.run(["bash", str(prepare_showroom), str(source), args.revision, str(bundle / "showroom-build")],
                        check=True, timeout=90)
        normalize_showroom_modes(bundle / "showroom-build")
        learner_source = bundle / "learner-source"
        learner_source.mkdir()
        paths = [str(chart_path)]
        if permission_profile:
            paths.append("pilot/showroom-chart")
        archive = git(source, "archive", args.revision, "--", *paths)
        subprocess.run(["tar", "-xf", "-", "-C", str(learner_source)], input=archive, check=True, timeout=60)
        if not (learner_source / chart_path / "Chart.yaml").is_file():
            raise ValueError("The candidate workload deploy path does not contain a Helm chart.")
        if permission_profile and not (learner_source / "pilot/showroom-chart/Chart.yaml").is_file():
            raise ValueError("The scoped Showroom chart must be committed in the reviewed lab revision.")
        build_args = {
            "LAB_SOURCE_REVISION": args.revision,
            "LAB_SOURCE_DATE": git(source, "show", "-s", "--format=%cI", args.revision).decode().strip(),
        }
        if loader_image is not None:
            build_args["CONTENT_LOADER_IMAGE"] = loader_image
        (bundle / "showroom-build-args.json").write_text(json.dumps(build_args, indent=2) + "\n", encoding="utf-8")
        (bundle / "evidence.json").write_text(json.dumps({
            "status": "draft", "readyToOrder": False, "labRevision": args.revision, "quickstarts": quickstarts,
        }, indent=2) + "\n", encoding="utf-8")
        bundle.rename(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lab", type=Path, required=True)
    parser.add_argument("--showroom-packager", type=Path, help="Reviewed pinned-source prepare.sh from the build checkout")
    parser.add_argument("--content-loader-image", help="Reviewed content loader replacement pinned by digest")
    parser.add_argument("--revision", required=True)
    parser.add_argument("--intake", type=Path, required=True)
    parser.add_argument("--launchpad", type=Path, required=True, help="Reviewed Launchpad checkout")
    parser.add_argument("--antora", type=Path, required=True, help="Installed Antora executable")
    parser.add_argument("--output", type=Path, required=True, help="New directory for the draft bundle")
    parser.add_argument("--quickstart", nargs=4, action="append", required=True,
                        metavar=("CHECKOUT", "COMMIT", "MODULE", "RECEIPT"))
    args = parser.parse_args()
    try:
        prepare(args)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError, subprocess.SubprocessError) as error:
        print(f"Candidate preparation failed: {error}", file=sys.stderr)
        return 1
    print(f"Draft candidate written to {args.output}; it is not ready to order.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
