#!/usr/bin/env python3
"""Site adapter for the reviewed missing-LAB_MESSAGE OpenShift rollout exercise."""

import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
from uuid import uuid4

import yaml

from prepare_candidate import git, normalize_showroom_modes, prepare
from order_broker import Pending
from publish_candidate import repository
from quickstart_contracts import load_contracts, reviewed_goal
from release_security import runtime_checks, scoped_showroom, source_checks
from release_worker import record as write
from render_rehearsal import render_learner, render_showroom
from run_rollout_console import credential, run as capture_console, verified_cluster
from verify_rehearsal import PINNED_IMAGE, verify

ROOT = Path("content/modules/ROOT")
JOB = "rollout-synthetic-learner"
PURPOSE = "praxis.redhat.com/purpose"
OWNER = "praxis.redhat.com/release-run"


def load(path):
    return json.loads(path.read_bytes())


def command(*args, input=None, timeout=120):
    return subprocess.check_output(list(map(str, args)), input=input, timeout=timeout)


def configuration():
    return SimpleNamespace(**load(Path(os.environ["PRAXIS_ROLLOUT_RELEASE_CONFIG"])))


class RolloutRelease:
    catalog_prefix = "rollout-lab"
    profile = "rollout"
    job = JOB
    requires_console = True
    permission_profile = "rollout"

    def __init__(self, request, directory):
        self.request = request
        self.directory = directory
        self.config = configuration()
        self.run_id = request["runId"]
        self.catalog = self.catalog_prefix + "-" + self.run_id.replace("-", "")
        self.repository = f"{self.config.owner}/{self.catalog}"
        self.bundle = directory / "bundle"
        self.lab = directory / "lab"
        self.kubeconfig = Path(self.config.kubeconfig)
        self.cluster = verified_cluster(self.kubeconfig)
        self.marker = f"Praxis release {self.run_id}"

    def oc(self, namespace, *args, **kwargs):
        return command("oc", "--kubeconfig", self.kubeconfig, "-n", namespace, *args, **kwargs)

    def object(self, namespace, resource, name):
        raw = self.oc(namespace, "get", resource, name, "--ignore-not-found", "-o", "json")
        return json.loads(raw) if raw else None

    def create(self, namespace, *items):
        self.oc(namespace, "create", "-f", "-", input=json.dumps({"apiVersion": "v1", "kind": "List", "items": items}).encode())

    def commit(self, path, message):
        git(path, "init", "-q", "-b", "work-in-progress")
        git(path, "add", "--all")
        git(path, "-c", "user.name=Praxis release worker", "-c", "user.email=praxis-release@users.noreply.github.com",
            "-c", "core.hooksPath=/dev/null", "commit", "-qm", message)
        return git(path, "rev-parse", "HEAD").decode().strip()

    def scan_sources(self, directory, quickstarts, lab, lab_revision):
        checks = {module: source_checks(checkout, revision) for checkout, revision, module, _ in quickstarts}
        checks["lab"] = source_checks(lab, lab_revision)
        write(directory / "source-security.json", checks)
        if any(report["highOrCriticalAdvisories"] for report in checks.values()):
            raise ValueError("High or critical source dependency advisories block private publication.")

    def package_showroom_chart(self, lab):
        # Argo reconciles RBAC separately from ordinary manifest differences.
        # Only the provisioner should own the seat's learner binding.
        chart = Path(self.config.showroom_chart)
        rbac = chart / "templates/terminal/rbac.yaml"
        if "name: edit" not in rbac.read_text():
            raise ValueError("Review the upstream Showroom terminal RBAC before releasing.")
        scoped_chart = lab / "pilot/showroom-chart"
        shutil.copytree(chart, scoped_chart,
                        ignore=lambda path, names: [rbac.name] if Path(path) == rbac.parent else [])
        # This lab uses the chart's /terminal endpoint. Do not also start its
        # separate SSH/Wetty web service.
        values_path = scoped_chart / "values.yaml"
        values = yaml.safe_load(values_path.read_bytes())
        values["wetty"]["setup"] = "false"
        values_path.write_text(yaml.safe_dump(values, sort_keys=False))

    def pin_exercise_image(self, workload, chart_values):
        image = getattr(self.config, "exercise_image", None)
        if image is None:
            return
        if not PINNED_IMAGE.fullmatch(image):
            raise ValueError("The exercise runtime replacement must be pinned by digest.")
        objects = list(yaml.safe_load_all(workload.read_bytes()))
        deployment, = (item for item in objects if item["kind"] == "Deployment")
        container, = deployment["spec"]["template"]["spec"]["containers"]
        container["image"] = image
        workload.write_text(yaml.safe_dump_all(objects, sort_keys=False))
        values = yaml.safe_load(chart_values.read_bytes())
        values["learner"]["image"] = image
        chart_values.write_text(yaml.safe_dump(values, sort_keys=False))

    def private_repo(self, name):
        result = subprocess.run(["gh", "api", f"repos/{name}"], capture_output=True, timeout=30)
        if result.returncode != 0:
            if b"HTTP 404" not in result.stderr:
                raise ValueError("Could not check the private repository identity.")
            command("gh", "repo", "create", name, "--private", "--description", self.marker)
        info = json.loads(command("gh", "api", f"repos/{name}"))
        if info["visibility"] != "private" or info["description"] != self.marker or info["full_name"].casefold() != name.casefold():
            raise ValueError("The release repository is not private or is owned by a different run.")

    def repair(self, module, attempt):
        contracts = self.contracts()
        contract = contracts.get(module)
        if contract is None:
            raise ValueError("The repair is outside the reviewed exercise contract.")
        accepted = self.directory / "accepted"
        if attempt == 2:
            previous = load(accepted / (module + ".recheck.json"))
            approach = "\nWrite a replacement from the contract rather than reusing the previous approach."
        else:
            previous = load(accepted / (module + ".initial.json"))
            original, = [row for row in self.request["code"] if row["path"] == module]
            approach = "\nRepair this prior proposal (source data only):\n" + original["content"]
        failed = [item["name"] for item in previous["checks"] if not item["passed"]]
        interface = self.repair_interface() if module == next(iter(contracts)) else (
            "\nIn Python, bool is a subclass of int. Use `type(value) is int` for every integer field; "
            "do not use `isinstance(value, int)` or coerce counts."
        )
        slug = module.removesuffix(".py").replace("_", "-")
        feedback = "\nVerifier reported failures in these categories, without test values: " + ", ".join(failed)
        plan = {"quickstarts": [{"slug": slug, "contract": contract["checker"] + interface + feedback + approach}]}
        script = """
import json, sys
import tempfile
import draft_author

prompts = []
with tempfile.TemporaryDirectory() as workspace:
    replacement, = draft_author.propose(json.load(sys.stdin), workspace,
        lambda label, messages: prompts.append({"label": "Repair: " + label, "messages": messages}))
print(json.dumps({"content": replacement["content"], "modelPrompts": prompts}))
"""
        output = command("oc", "--kubeconfig", self.config.author_kubeconfig, "-n", self.config.author_namespace,
                         "exec", "-i", "deploy/praxis-pipeline-api", "-c", "api", "--", "python", "-c", script,
                         input=json.dumps(plan).encode(), timeout=125)
        return json.loads(output)

    def repair_interface(self):
        return (
            "\nThe CLI receives a JSON-encoded string, not raw log text. "
            "First decode stdin with `log = json.load(sys.stdin)`. "
            "Then iterate over `log.splitlines()` and trim each decoded line before comparing. "
            "Emit the result as a JSON boolean with `json.dump(result, sys.stdout)`."
        )

    def contracts(self):
        return load_contracts(self.profile, getattr(self.config, "exercise_contract", None))

    def supports(self, code):
        contracts = self.contracts()
        reusable = set(self.request["plan"].get("reusedQuickStarts", {}))
        generated = {proposal["path"] for proposal in code}
        return (
            self.request["plan"].get("operatorConsole") == self.requires_console
            and reviewed_goal(self.request["goal"]) == self.profile
            and len(code) == len(generated) and not generated & reusable
            and generated | reusable == set(contracts)
        )

    def prepare(self):
        result_file = self.directory / "prepared-local.json"
        if not result_file.exists():
            if not self.supports(self.request["code"]):
                raise ValueError("The draft must match all reviewed QuickStart contracts for this lab.")
            write(result_file, self.prepare_local())
        result = load(result_file)
        for quickstart in result["quickstarts"]:
            if not quickstart.get("reused"):
                self.private_repo(quickstart.get("repository", self.repository + "-quickstart"))
        self.private_repo(self.repository)
        return result

    def package_quickstarts(self, work, lab):
        checkouts, pins, evidence = [], [], []
        prompts = list(self.request["modelPrompts"])
        reusable = self.request.get("plan", {}).get("reusedQuickStarts", {})
        for index, (module, contract) in enumerate(self.contracts().items(), 1):
            source = self.directory / "accepted" / module
            receipt = source.with_name(module + ".json")
            shutil.copyfile(source, lab / ROOT / "attachments" / module)
            if module in reusable:
                pin = reusable[module]
                checkout = self.directory / f"reused-{module}"
                repo = repository(pin["repository"], self.config.owner)
                revision = pin["revision"]
            else:
                checkout = work / f"quickstart-{index}"
                repo = f"{self.repository}-qs-{index}"
                checkout.mkdir()
                shutil.copyfile(source, checkout / module)
                shutil.copyfile(receipt, checkout / "acceptance.json")
                title = source.stem.replace("_", " ").capitalize()
                (checkout / "README.md").write_text(
                    f"# {title}\n\nRun `python3 {module}` with the input JSON on stdin.\n\n"
                    f"{contract['checker']}\n"
                )
                revision = self.commit(checkout, f"Publish QuickStart: {title}")
            checkouts.append((checkout, revision, module, receipt))
            pins.append({"repository": f"https://github.com/{repo}", "revision": revision})
            evidence.append({"checkout": str(checkout.relative_to(self.directory)),
                              "revision": revision, "repository": repo, "reused": module in reusable})
            for suffix in (".repair.json", ".repair-2.json"):
                repair = source.with_name(module + suffix)
                if repair.is_file():
                    prompts.extend(load(repair)["modelPrompts"])
        (lab / "pilot/quickstarts.yaml").write_text(yaml.safe_dump({"quickstarts": pins}))
        write(lab / "evidence/acceptance.json", {module: load(receipt) for _, _, module, receipt in checkouts})
        write(lab / "evidence/model-prompts.json", prompts)
        write(lab / "evidence/workshop-draft.json", self.request["workshop"])
        return checkouts, evidence

    def prepare_local(self):
        template = Path(self.config.template)
        revision = self.config.template_revision
        work = Path(tempfile.mkdtemp(prefix="prepare-", dir=self.directory))
        self.lab = work / "lab"
        self.bundle = work / "bundle"
        self.lab.mkdir()
        archive = git(template, "archive", revision)
        with tarfile.open(fileobj=io.BytesIO(archive)) as stream:
            members = stream.getmembers()
            if any((not member.isfile() and not member.isdir()) or Path(member.name).is_absolute()
                   or ".." in Path(member.name).parts for member in members):
                raise ValueError("The reviewed template must contain only regular files and directories.")
            stream.extractall(self.lab, members=members)
        attachment = self.lab / ROOT / "attachments"
        old = "deploy_and_diagnose_workload.py"
        (attachment / old).unlink()
        quickstarts, quickstart_paths = self.package_quickstarts(work, self.lab)
        primary = quickstarts[0][2]
        (self.lab / "pilot/chart/files/acceptance.json").unlink()
        chart_files = self.lab / "pilot/chart/files"
        workload = attachment / "rollout-demo.yaml"
        self.pin_exercise_image(workload, self.lab / "pilot/chart/values.yaml")
        logged = b"rollout-lab: missing required LAB_MESSAGE"
        if self.contracts()[primary]["log"] != logged.decode():
            raise ValueError("The tested checker and browser scenario must share the exercise contract.")
        guide = Path(self.config.exercise_page).read_text()
        if any(module not in guide for _, _, module, _ in quickstarts) or logged.decode() not in guide:
            raise ValueError("The trusted exercise page must use every tested QuickStart and the observed failure.")
        (self.lab / ROOT / "pages/04-recover.adoc").write_text(guide)
        for path in [self.lab / "default-site.yml", self.lab / "content/antora.yml", *self.lab.glob("content/modules/ROOT/pages/*.adoc")]:
            path.write_text(path.read_text().replace("openshift-rollout-diagnosis-lab", self.catalog).replace(old, primary))
        fingerprints = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in attachment.iterdir() if path.is_file()}
        verifier = Path(__file__).with_name("verify_published_exercises.py").read_text()
        (chart_files / "verify.py").write_text(
            verifier + f"\n\nverify_exercises('http://showroom:8080/www/{self.catalog}/_attachments/', {fingerprints!r})\n"
        )
        chart = (self.lab / "pilot/chart/templates/learner.yaml")
        chart.write_text(chart.read_text().replace('  acceptance.json: |\n    {{- .Files.Get "files/acceptance.json" | nindent 4 }}\n', ""))
        # Capture the exact exercise manifest before the screenshots exist in Git.
        scratch = work / "before-capture/showroom-build/bundle"
        (scratch / ROOT / "attachments").mkdir(parents=True)
        (scratch / ".source-revision").write_text(revision)
        shutil.copyfile(workload, scratch / ROOT / "attachments/rollout-demo.yaml")
        captures = work / "captures"
        capture_console(SimpleNamespace(bundle=work / "before-capture", kubeconfig=self.kubeconfig,
                                        output=captures, image=self.config.console_image))
        console_assets = self.lab / ROOT / "assets/images/console"
        capture = load(captures / "capture.json")
        if capture["workloadSha256"] != fingerprints["rollout-demo.yaml"]:
            raise ValueError("The Console capture used a different exercise manifest.")
        for step in ("access", "topology", "diagnosis"):
            shutil.copyfile(captures / capture[step], console_assets / capture[step])
            capture[step] = "console/" + capture[step]
        capture.pop("sourceRevision")
        write(self.lab / "evidence/console-capture.json", capture)
        self.package_showroom_chart(self.lab)
        lab_revision = self.commit(self.lab, "Assemble the private rollout diagnosis workshop")
        self.scan_sources(work, quickstarts, self.lab, lab_revision)
        capture["labRevision"] = lab_revision
        write(work / "console.json", capture)
        intake = yaml.safe_load(Path(self.config.intake).read_bytes())
        intake["onboarding_contract"] = f"catalog-onboarding/{self.catalog}.yaml"
        intake["catalog"]["catalog_item_id"] = self.catalog
        intake["catalog"]["status"] = "draft"
        intake["runtime"]["learner_permission_profile"] = "rollout"
        intake["runtime"]["showroom_runtime_images"] = {
            **self.config.showroom_runtime_images,
            "terminal": self.config.terminal_image,
        }
        for item in intake["sources"].values():
            item.update(repo_url=f"https://github.com/{self.repository}.git", revision=lab_revision)
        intake["sources"]["showroom"].pop("content_image", None)
        intake["sources"]["workload"]["gitops_repo_url"] = f"git@github.com:{self.repository}.git"
        intake_path = work / "intake.yaml"
        intake_path.write_text(yaml.safe_dump(intake, sort_keys=False))
        prepare(SimpleNamespace(lab=self.lab, revision=lab_revision, intake=intake_path,
                                 launchpad=Path(self.config.launchpad), antora=Path(self.config.antora),
                                 showroom_packager=getattr(self.config, "showroom_packager", None),
                                 content_loader_image=getattr(self.config, "content_loader_image", None),
                                 output=self.bundle, quickstart=quickstarts))
        return {"lab": str(self.lab.relative_to(self.directory)), "bundle": str(self.bundle.relative_to(self.directory)),
                "console": str((work / "console.json").relative_to(self.directory)),
                "quickstarts": quickstart_paths}

    def prepared_bundle(self):
        return self.directory / load(self.directory / "candidate.json")["bundle"]

    def build(self):
        bundle = self.prepared_bundle()
        args = load(bundle / "showroom-build-args.json")
        context = bundle / "showroom-build"
        normalize_showroom_modes(context)
        ns = self.config.build_namespace
        build_config = self.catalog
        template = self.object(ns, "buildconfig", self.config.build_config)["spec"]
        if template["source"]["type"] != "Binary" or template["output"]["to"]["kind"] != "ImageStreamTag":
            raise ValueError("The reviewed loader template must use a binary build and internal image output.")
        build_args = template["strategy"]["dockerStrategy"]["buildArgs"]
        for item in build_args:
            if item["name"] in args:
                item["value"] = args[item["name"]]
        template["output"]["to"]["name"] = self.config.build_repository.rsplit("/", 1)[-1] + ":" + build_config
        existing = self.object(ns, "buildconfig", build_config)
        if existing is None:
            self.create(ns, {"apiVersion": "build.openshift.io/v1", "kind": "BuildConfig",
                             "metadata": {"name": build_config, "labels": {OWNER: self.run_id}}, "spec": template})
        elif (existing["metadata"]["labels"].get(OWNER) != self.run_id or
              existing["spec"]["strategy"]["dockerStrategy"]["buildArgs"] != build_args):
            raise ValueError("The binary build configuration does not match this release.")
        started = self.directory / "build-started.json"
        previous = load(started) if started.is_file() else {}
        if previous.get("config") == build_config and previous.get("runtimeReadable") is True:
            name = previous["name"]
        else:
            rbac = "rbac.authorization.k8s.io/v1"
            metadata = {"name": build_config, "labels": {OWNER: self.run_id}}
            role = {"apiVersion": rbac, "kind": "Role", "metadata": metadata, "rules": [
                {"apiGroups": ["build.openshift.io"], "resources": [resource],
                 "resourceNames": [build_config], "verbs": [verb]}
                for resource, verb in (("buildconfigs", "get"), ("buildconfigs/instantiatebinary", "create"))
            ]}
            binding = {"apiVersion": rbac, "kind": "RoleBinding", "metadata": metadata,
                       "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": build_config},
                       "subjects": [{"kind": "ServiceAccount", "name": self.config.build_account, "namespace": ns}]}
            try:
                for kind, resource in (("role", role), ("rolebinding", binding)):
                    saved = self.object(ns, kind, build_config)
                    if saved is None:
                        self.create(ns, resource)
                    elif saved["metadata"]["labels"].get(OWNER) != self.run_id:
                        raise ValueError("Build authorization is owned by another release.")
                with tempfile.TemporaryDirectory() as path:
                    credential_path = Path(path) / "builder"
                    builder = credential(["oc", "--kubeconfig", str(self.kubeconfig), "-n", ns],
                                         self.cluster, ns, self.config.build_account, credential_path)
                    name = command(*builder, "start-build", build_config, f"--from-dir={context}",
                                   "-o", "name").decode().strip()
                write(started, {"config": build_config, "name": name, "runtimeReadable": True})
            finally:
                for kind in ("rolebinding", "role"):
                    saved = self.object(ns, kind, build_config)
                    if saved and saved["metadata"]["labels"].get(OWNER) == self.run_id:
                        self.oc(ns, "delete", kind, build_config, "--ignore-not-found")
        self.oc(ns, "wait", "--for=jsonpath={.status.phase}=Complete", name, "--timeout=240s", timeout=260)
        build = json.loads(self.oc(ns, "get", name, "-o", "json"))
        build_args = {item["name"]: item["value"] for item in build["spec"]["strategy"]["dockerStrategy"]["buildArgs"]}
        if any(build_args.get(key) != value for key, value in args.items()):
            raise ValueError("The completed loader image was not built from this release's source arguments.")
        output = build["status"]["output"]["to"]["imageDigest"]
        return {"labRevision": args["LAB_SOURCE_REVISION"], "contentImage": f"{self.config.build_repository}@{output}"}

    def gitops(self):
        ns = self.config.gitops_namespace
        revision = load(self.prepared_bundle() / "evidence.json")["labRevision"]
        url = f"git@github.com:{self.repository}.git"
        with tempfile.TemporaryDirectory() as directory:
            secret = self.object(ns, "secret", self.catalog)
            if secret is None:
                key = Path(directory) / "deploy"
                command("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", self.catalog, "-f", key)
                self.create(ns, {"apiVersion": "v1", "kind": "Secret",
                                 "metadata": {"name": self.catalog, "labels": {
                                     OWNER: self.run_id, "argocd.argoproj.io/secret-type": "repository"}},
                                 "stringData": {"type": "git", "url": url, "sshPrivateKey": key.read_text()}})
                public = key.with_suffix(".pub").read_text().strip()
            else:
                if (secret["metadata"]["labels"].get(OWNER) != self.run_id or
                        base64.b64decode(secret["data"]["url"]).decode() != url):
                    raise ValueError("Argo repository credential is owned by another release.")
                key = Path(directory) / "deploy"
                with os.fdopen(os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
                    file.write(base64.b64decode(secret["data"]["sshPrivateKey"], validate=True))
                public = command("ssh-keygen", "-y", "-f", key).decode().strip()
            keys = json.loads(command("gh", "api", f"repos/{self.repository}/keys"))
            matches = [item for item in keys if item["title"] == self.catalog]
            if not matches:
                command("gh", "api", f"repos/{self.repository}/keys", "--input", "-",
                        input=json.dumps({"title": self.catalog, "key": public, "read_only": True}).encode())
            elif len(matches) != 1 or not matches[0]["read_only"] or matches[0]["key"].split()[:2] != public.split()[:2]:
                raise ValueError("The private GitOps deploy key differs from the saved read-only credential.")
        render = self.catalog + "-check"
        app = self.object(ns, "application", render)
        if not app:
            self.create(ns, {"apiVersion": "argoproj.io/v1alpha1", "kind": "Application",
                             "metadata": {"name": render, "labels": {OWNER: self.run_id}},
                             "spec": {"project": "default", "source": {"repoURL": url, "targetRevision": revision,
                                                                       "path": "pilot/chart",
                                                                       "helm": {"releaseName": "rehearsal"}},
                                      "destination": {"server": "https://kubernetes.default.svc", "namespace": render}}})
        elif app["metadata"]["labels"].get(OWNER) != self.run_id or app["spec"].get("syncPolicy"):
            raise ValueError("Cold render must belong to this release and run without a sync policy.")
        try:
            self.oc(ns, "wait", f"--for=jsonpath={{.status.sync.revision}}={revision}", f"application/{render}", "--timeout=90s")
            self.oc(ns, "wait", f'--for=jsonpath={{.status.resources[?(@.name=="{self.job}")].kind}}=Job',
                    f"application/{render}", "--timeout=90s")
            status = self.object(ns, "application", render)["status"]
            if status.get("operationState") or status.get("sync", {}).get("revision") != revision:
                raise ValueError("Argo did not render the learner Job without syncing.")
            result = {"revision": revision, "synced": False}
        except subprocess.SubprocessError:
            status = self.object(ns, "application", render).get("status", {})
            write(self.directory / "gitops-diagnostics.json", status.get("conditions", []))
            raise
        finally:
            self.oc(ns, "delete", "application", render, "--wait=false")
        if self.permission_profile:
            name = self.catalog + "-showroom-check"
            self.create(ns, {"apiVersion": "argoproj.io/v1alpha1", "kind": "Application",
                             "metadata": {"name": name, "labels": {OWNER: self.run_id}},
                             "spec": {"project": "default", "source": {"repoURL": url, "targetRevision": revision,
                                                                        "path": "pilot/showroom-chart",
                                                                        "helm": {"releaseName": "showroom"}},
                                      "destination": {"server": "https://kubernetes.default.svc", "namespace": name}}})
            try:
                self.oc(ns, "wait", f"--for=jsonpath={{.status.sync.revision}}={revision}", f"application/{name}", "--timeout=90s")
                status = self.object(ns, "application", name)["status"]
                kinds = {resource["kind"] for resource in status.get("resources", [])}
                if status.get("operationState") or not {"Deployment", "ServiceAccount"} <= kinds or "RoleBinding" in kinds:
                    raise ValueError("Argo must render the private Showroom chart without proposing a role binding.")
                result["showroomRevision"] = revision
            finally:
                self.oc(ns, "delete", "application", name, "--wait=false")
        return result

    def showroom_values(self, namespace, revision, image, terminal_image, runtime_images, values):
        script = """
import sys, uuid
from app.adapters.openshift.showroom_gitops import ShowroomSeat, ShowroomToolTab, build_showroom_application
import json
ns, rev, image, terminal, console, repo, catalog, cluster, runtime_images, profile = sys.argv[1:]
url = f'{console}/k8s/ns/{ns}/core~v1~Pod' if console else ''
tabs = [ShowroomToolTab(name='Terminal', path='/terminal', port=443)]
if url:
    tabs.append(ShowroomToolTab(name='OpenShift Console', url=url, external=True))
seat = ShowroomSeat(namespace=ns, workshop_id=str(uuid.uuid4()), seat_id=str(uuid.uuid4()),
    participant_id='rollout-release-check', workspace_url='', content_repo_url=repo, content_ref=rev,
    apps_domain='private-rehearsal.invalid', cluster_id=cluster, content_playbook='default-site.yml',
    antora_name=catalog, antora_version='', journey=catalog, console_url=url, terminal_storage_enabled=False,
    terminal_image=terminal, git_cloner_image=image, tool_tabs=tuple(tabs), runtime_images=json.loads(runtime_images),
    content_only=profile == "terminal-only")
print(build_showroom_application(seat)['spec']['source']['helm']['values'])
"""
        self.oc(self.config.catalog_namespace, "rollout", "status", "deploy/backend", "--timeout=75s", timeout=80)
        data = self.oc(self.config.catalog_namespace, "exec", "-i", "deploy/backend", "-c", "backend",
                       "--", "python", "-", namespace, revision, image, terminal_image,
                       self.config.console_origin if self.requires_console else "", f"https://github.com/{self.repository}.git", self.catalog,
                       self.config.cluster_ref, json.dumps(runtime_images), self.permission_profile,
                       input=script.encode())
        values.write_bytes(data)

    def rehearse(self):
        built = load(self.directory / "build.json")
        bundle = self.prepared_bundle()
        intake = yaml.safe_load((bundle / "intake.yaml").read_bytes())
        profile = intake["runtime"].get("learner_permission_profile")
        if profile != self.permission_profile:
            raise ValueError("No approved rendered permissions profile for this release.")
        revision, image = built["labRevision"], built["contentImage"]
        ns = "praxis-rollout-cold-" + uuid4().hex
        build_ns = self.config.build_namespace
        self.create("default", {"apiVersion": "v1", "kind": "Namespace",
                                "metadata": {"name": ns, "labels": {PURPOSE: "private-release-cold-check", OWNER: self.run_id}}})
        try:
            self.oc(build_ns, "create", "rolebinding", ns, "--clusterrole=system:image-puller",
                    f"--serviceaccount={ns}:showroom", f"--serviceaccount={ns}:default")
            with tempfile.TemporaryDirectory() as directory:
                values = Path(directory) / "values.yaml"
                runtime_images = intake["runtime"]["showroom_runtime_images"]
                terminal_image = runtime_images.get("terminal", self.config.terminal_image)
                self.showroom_values(ns, revision, image, terminal_image, runtime_images, values)
                args = SimpleNamespace(namespace=ns, bundle=bundle, image=image, values=values,
                                       terminal_image=terminal_image,
                                       chart=bundle / "learner-source/pilot/showroom-chart",
                                       showroom_pod_uid="pending")
                showroom = render_showroom(args, revision)
                learner = render_learner(args, revision, intake)
                scoped_showroom(showroom + learner, profile)
                exercise_objects = []
                if self.requires_console:
                    exercise = bundle / "showroom-build/bundle" / ROOT / "attachments/rollout-demo.yaml"
                    exercise_objects = list(yaml.safe_load_all(exercise.read_bytes()))
                    if sorted(item["kind"] for item in exercise_objects) != ["Deployment", "Service"]:
                        raise ValueError("The rollout exercise must contain one Deployment and one Service.")
                security = runtime_checks(
                    showroom + learner + exercise_objects, revision=revision, content_image=image,
                    registry_origin=getattr(self.config, "scan_registry_origin", None), profile=profile,
                )
                write(self.directory / "runtime-security.json", security)
                if any(security["highOrCriticalAdvisories"].values()):
                    raise ValueError("High or critical container image advisories block the release.")
                if security["scanFailures"]:
                    raise ValueError("One or more exact container image digests could not be scanned.")
                self.create(ns, *showroom)
                try:
                    self.oc(ns, "rollout", "status", "deploy/showroom", "--timeout=130s", timeout=145)
                except subprocess.SubprocessError:
                    pods = json.loads(self.oc(ns, "get", "pods", "-o", "json"))["items"]
                    details = []
                    for pod in pods:
                        status = pod["status"]
                        details.append({key: status.get(key) for key in (
                            "phase", "conditions", "initContainerStatuses", "containerStatuses",
                        )})
                    events = json.loads(self.oc(ns, "get", "events", "-o", "json"))["items"]
                    deployment = self.object(ns, "deployment", "showroom")
                    write(self.directory / "cold-pod-diagnostics.json", {
                        "pods": details, "deployment": deployment.get("status", {}),
                        "warnings": [event["message"] for event in events if event.get("type") == "Warning"],
                    })
                    raise
                pods = json.loads(self.oc(ns, "get", "pods", "-l", "app.kubernetes.io/name=showroom", "-o", "json"))["items"]
                pod, = pods
                args.pod = pod["metadata"]["name"]
                args.showroom_pod_uid = pod["metadata"]["uid"]
                args.job = self.job
                args.console_origin = self.config.console_origin
                self.create(ns, *render_learner(args, revision, intake))
                self.oc(ns, "wait", "--for=condition=Complete", f"job/{self.job}", "--timeout=105s")
                try:
                    result = self.verify_as_reader(ns, args, Path(directory))
                except Pending:
                    diagnostics = {}
                    for container in pod["spec"]["containers"]:
                        name = container["name"]
                        log = self.oc(ns, "logs", f"pod/{args.pod}", "-c", name, "--tail=25")
                        diagnostics[name] = log.decode(errors="replace")
                    write(self.directory / "cold-showroom-diagnostics.json", diagnostics)
                    raise
            return {**result, "runtimeSecurity": security}
        finally:
            for namespace, kind in ((build_ns, "rolebinding"), ("default", "clusterrolebinding"),
                                    ("default", "clusterrole"), ("default", "namespace")):
                self.oc(namespace, "delete", kind, ns, "--ignore-not-found", "--wait=false", timeout=25)

    def verify_as_reader(self, ns, args, directory):
        account = "cold-verifier"
        self.oc(ns, "create", "serviceaccount", account)
        for name, verbs, resource, resource_name in (
            ("pod", "get", "pods", args.pod), ("pod-exec", "get,create", "pods/exec", args.pod),
            ("job", "get", "jobs.batch", self.job), ("service", "get", "services", "showroom"),
            ("exposure", "list", "routes.route.openshift.io,ingresses.networking.k8s.io", None),
        ):
            selection = [f"--resource-name={resource_name}"] if resource_name else []
            self.oc(ns, "create", "role", name, f"--verb={verbs}", f"--resource={resource}", *selection)
            self.oc(ns, "create", "rolebinding", name, f"--role={name}", f"--serviceaccount={ns}:{account}")
        self.oc("default", "create", "clusterrole", ns, "--verb=get", "--resource=namespaces", f"--resource-name={ns}")
        self.oc("default", "create", "clusterrolebinding", ns, f"--clusterrole={ns}", f"--serviceaccount={ns}:{account}")
        args.kubeconfig = directory / "verifier"
        credential(["oc", "--kubeconfig", str(self.kubeconfig), "-n", ns], self.cluster, ns, account, args.kubeconfig)
        return verify(args)

    def activate(self):
        review = load(self.directory / "review.json")
        intake = yaml.safe_load((self.prepared_bundle() / "intake.yaml").read_bytes())
        if (review["catalogId"] != self.catalog or intake["runtime"]["allowed_exposure_policies"] != ["internal"]
                or intake["certification"]["max_workshop_seats"] != 1
                or (self.requires_console and not review["publishedConsoleScreenshots"])
                or not review["privatePublicationVerified"] or not review["coldRehearsalVerified"]):
            raise ValueError("Activation requires the matching one-seat internal release and Console evidence.")
        intake["sources"]["showroom"]["content_image"] = review["contentImage"]
        intake["catalog"]["status"] = "active"
        intake["certification"]["activation_blockers"] = []
        intake_path = self.directory / "active-intake.yaml"
        catalog = self.directory / "active-catalog.yaml"
        intake_path.write_text(yaml.safe_dump(intake, sort_keys=False))
        onboarding = Path(self.config.launchpad) / "scripts/catalog_onboarding.py"
        self.oc(self.config.catalog_namespace, "get", "deploy", "backend", "lifecycle-worker", "-o", "name")
        command(sys.executable, onboarding, "render", intake_path, "--output", catalog)
        command(sys.executable, onboarding, "validate", intake_path, "--catalog", catalog,
                "--showroom-dir", self.directory / load(self.directory / "candidate.json")["lab"],
                "--workload-dir", self.directory / load(self.directory / "candidate.json")["lab"],
                "--build-showroom", "--antora-bin", self.config.antora, timeout=240)
        ns = self.config.catalog_namespace
        config = self.object(ns, "configmap", self.catalog)
        raw = catalog.read_text()
        if not config:
            self.create(ns, {"apiVersion": "v1", "kind": "ConfigMap", "immutable": True,
                             "metadata": {"name": self.catalog, "labels": {OWNER: self.run_id}},
                             "data": {"catalog-item.yaml": raw}})
        elif config["metadata"]["labels"].get(OWNER) != self.run_id or config["data"]["catalog-item.yaml"] != raw:
            raise ValueError("Another catalog item already occupies this release name.")
        for deployment in ("backend", "lifecycle-worker"):
            container = {"name": deployment, "volumeMounts": [
                {"name": self.catalog, "mountPath": f"/opt/catalog/{self.catalog}/catalog-item.yaml",
                 "subPath": "catalog-item.yaml", "readOnly": True},
            ]}
            patch = {"spec": {"template": {"spec": {"containers": [container], "volumes": [
                {"name": self.catalog, "configMap": {"name": self.catalog}},
            ]}}}}
            self.oc(ns, "patch", "deploy", deployment, "--type=strategic", "--patch-file=/dev/stdin",
                    input=json.dumps(patch).encode())
            self.oc(ns, "rollout", "status", f"deploy/{deployment}", "--timeout=105s")
        return {"catalogId": self.catalog}


def main(adapter=RolloutRelease):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("repair", "prepare", "build", "gitops", "rehearse", "activate"))
    parser.add_argument("request", type=Path)
    parser.add_argument("directory", type=Path)
    parser.add_argument("module", nargs="?")
    parser.add_argument("attempt", type=int, nargs="?", choices=(1, 2))
    args = parser.parse_args()
    # Existing renderers and the browser log progress to stdout. Keep that
    # output separate from the adapter's machine-readable result.
    result_fd = os.dup(sys.stdout.fileno())
    sys.stdout.flush()
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    release = adapter(load(args.request), args.directory)
    result = release.repair(args.module, args.attempt) if args.stage == "repair" else getattr(release, args.stage)()
    with os.fdopen(result_fd, "w") as output:
        print(json.dumps(result), file=output)


if __name__ == "__main__":
    main()
