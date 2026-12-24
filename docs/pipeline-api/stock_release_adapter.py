#!/usr/bin/env python3
"""Release the reviewed warehouse stock comparison exercise."""

import hashlib
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace

import yaml

from quickstart_contracts import load_contracts, reviewed_goal
from rollout_release_adapter import ROOT, RolloutRelease, git, main, prepare, write


class StockRelease(RolloutRelease):
    catalog_prefix = "stock-snapshot-lab"
    profile = "stock"
    job = "inventory-synthetic-learner"
    requires_console = False
    permission_profile = "terminal-only"
    title = "Compare Warehouse Stock Snapshots"
    description = "Practice explaining missing SKUs and count discrepancies using synthetic stock snapshots."

    def fixtures(self):
        before = {"skus": [{"sku": "BELT", "quantity": 8, "location": "A"},
                           {"sku": "MOTOR", "quantity": 3, "location": "B"}]}
        after = {"skus": [{"sku": "BELT", "quantity": 0, "location": "A"}]}
        return {"snapshots.json": [before, after],
                "snapshots-duplicate.json": [before, {"skus": [*after["skus"], dict(after["skus"][0])]}]}

    def repair_interface(self):
        return (
            "\nUse `json.load(sys.stdin)`. Compute a single result object for both accepted and invalid input, "
            "then have one shared CLI output path: `json.dump(result, sys.stdout)`. "
            "An invalid snapshot is a normal data result, not a program exception. "
            "The invalid branch returns the error dictionary to the same output path; "
            "it must never print that dictionary to stderr or call sys.exit."
        )

    def assemble(self, work, lab):
        pages = lab / ROOT / "pages"
        attachments = lab / ROOT / "attachments"
        evidence = lab / "evidence"
        chart = lab / "pilot/chart"
        for path in (pages, attachments, evidence, chart / "files", chart / "templates"):
            path.mkdir(parents=True)
        quickstarts, quickstart_paths = self.package_quickstarts(work, lab)
        case_dir = Path(__file__).with_name(f"{self.profile}-release")
        for name, data in self.fixtures().items():
            write(attachments / name, data)
        for page in (case_dir / "pages").glob("*.adoc"):
            shutil.copyfile(page, pages / page.name)
        names = sorted(page.name for page in pages.glob("*.adoc"))
        nav = ["index.adoc", *[name for name in names if name != "index.adoc"]]
        (lab / ROOT / "nav.adoc").write_text("".join(f"* xref:{name}[]\n" for name in nav))
        (lab / "content/antora.yml").write_text(
            f"name: {self.catalog}\ntitle: {self.title}\nversion: ~\nnav: [modules/ROOT/nav.adoc]\n"
        )
        playbook = yaml.safe_load(git(Path(self.config.template), "show",
                                      f"{self.config.template_revision}:default-site.yml"))
        playbook["site"].update(title=self.title, start_page=f"{self.catalog}::index.adoc")
        (lab / "default-site.yml").write_text(yaml.safe_dump(playbook, sort_keys=False))
        (lab / "README.md").write_text(f"# {self.title}\n\n"
                                     "Private 75-minute terminal-based Showroom lab using synthetic stock data.\n")
        for filename in ("Chart.yaml", "values.yaml", "templates/learner.yaml"):
            data = git(Path(self.config.template), "show", f"{self.config.template_revision}:pilot/chart/{filename}").decode()
            data = data.replace("rollout-synthetic-learner", self.job).replace("rollout-learner-check", "stock-learner-check")
            data = data.replace('  acceptance.json: |\n    {{- .Files.Get "files/acceptance.json" | nindent 4 }}\n', "")
            (chart / filename).write_text(data)
        values_path = chart / "values.yaml"
        values = yaml.safe_load(values_path.read_bytes())
        values["learner"]["image"] = self.config.exercise_image
        values_path.write_text(yaml.safe_dump(values, sort_keys=False))
        self.package_showroom_chart(lab)
        deployment = lab / "pilot/showroom-chart/templates/deployment.yaml"
        template = deployment.read_text()
        account = "      serviceAccountName: {{ .Release.Name }}\n"
        if template.count(account) != 1:
            raise ValueError("Review the stock Showroom service account template.")
        deployment.write_text(template.replace(account, account + "      automountServiceAccountToken: false\n"))
        fingerprints = {file.name: hashlib.sha256(file.read_bytes()).hexdigest() for file in attachments.iterdir()}
        verifier = Path(__file__).with_name("verify_published_exercises.py").read_text()
        (chart / "files/verify.py").write_text(
            verifier + f"\n\nverify_exercises('http://showroom:8080/www/{self.catalog}/_attachments/', {fingerprints!r})\n"
        )
        revision = self.commit(lab, f"Assemble Showroom: {self.title}")
        return revision, quickstarts, quickstart_paths

    def prepare_local(self):
        work = Path(tempfile.mkdtemp(prefix="prepare-", dir=self.directory))
        lab, bundle = (work / name for name in ("lab", "bundle"))
        revision, quickstarts, quickstart_paths = self.assemble(work, lab)
        self.scan_sources(work, quickstarts, lab, revision)
        intake = yaml.safe_load(Path(self.config.intake).read_bytes())
        intake["onboarding_contract"] = f"catalog-onboarding/{self.catalog}.yaml"
        intake["catalog"].update(catalog_item_id=self.catalog, status="draft", display_name=self.title,
                                 description=self.description)
        for item in intake["sources"].values():
            item.update(repo_url=f"https://github.com/{self.repository}.git", revision=revision)
        intake["sources"]["showroom"].pop("content_image", None)
        intake["sources"]["workload"]["gitops_repo_url"] = f"git@github.com:{self.repository}.git"
        intake["runtime"]["tabs"] = [tab for tab in intake["runtime"]["tabs"] if tab["source"] == "showroom.terminal"]
        intake["runtime"]["learner_permission_profile"] = self.permission_profile
        intake["runtime"]["showroom_terminal_storage"] = False
        intake["runtime"]["showroom_runtime_images"] = {
            **self.config.showroom_runtime_images, "terminal": self.config.terminal_image,
        }
        intake["runtime"]["workload"]["helm_values"]["learner"]["image"] = self.config.exercise_image
        intake["runtime"]["workload"]["readiness"][0]["name"] = self.job
        intake["certification"]["production_blockers"] = ["Verify the ordered terminal experience and measure learner timing."]
        intake_path = work / "intake.yaml"
        intake_path.write_text(yaml.safe_dump(intake, sort_keys=False))
        prepare(SimpleNamespace(lab=lab, revision=revision, intake=intake_path,
                                 launchpad=Path(self.config.launchpad), antora=Path(self.config.antora),
                                 showroom_packager=getattr(self.config, "showroom_packager", None),
                                 content_loader_image=self.config.content_loader_image,
                                 output=bundle, quickstart=quickstarts))
        return {"lab": str(lab.relative_to(self.directory)), "bundle": str(bundle.relative_to(self.directory)),
                "quickstarts": quickstart_paths}


class StockAuditRelease(StockRelease):
    profile = "stock-audit"
    catalog_prefix = "stock-audit-lab"
    title = "Audit Warehouse Stock Minimums"
    description = "Use a stock snapshot to identify which warehouse locations fall below their inventory minimum."

    def contracts(self):
        return load_contracts(self.profile)

    def repair_interface(self):
        return "\nValidate quantities before comparing them; in Python a boolean is not a valid quantity."

    def fixtures(self):
        return {
            "audit-snapshot.json": {"skus": [
                {"sku": "BELT", "location": "A", "quantity": 5},
                {"sku": "MOTOR", "location": "A", "quantity": 2},
                {"sku": "FUSE", "location": "B", "quantity": 4},
            ]},
            "minimums.json": {"A": 10, "B": 4, "C": 2},
        }


if __name__ == "__main__":
    main(lambda request, directory: (
        StockAuditRelease if reviewed_goal(request["goal"]) == "stock-audit" else StockRelease
    )(request, directory))
