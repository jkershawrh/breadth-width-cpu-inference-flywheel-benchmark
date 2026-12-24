import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
import rollout_release_adapter as adapter
from prepare_candidate import bind_quickstarts, check_quickstart
from stock_release_adapter import StockRelease


def test_scoped_rollout_chart_keeps_its_terminal_without_wetty_or_edit(tmp_path):
    release = adapter.RolloutRelease.__new__(adapter.RolloutRelease)
    chart = tmp_path / "upstream"
    release.config = SimpleNamespace(showroom_chart=chart)
    terminal = chart / "templates/terminal"
    terminal.mkdir(parents=True)
    (terminal / "rbac.yaml").write_text("roleRef:\n  name: edit\n")
    config = "terminal:\n  setup: 'true'\nwetty:\n  setup: 'true'\n"
    (chart / "values.yaml").write_text(config)

    release.package_showroom_chart(tmp_path / "lab")

    scoped = tmp_path / "lab/pilot/showroom-chart"
    assert not (scoped / "templates/terminal/rbac.yaml").exists()
    assert yaml.safe_load((scoped / "values.yaml").read_bytes()) == {
        "terminal": {"setup": "true"}, "wetty": {"setup": "false"},
    }
    assert (chart / "values.yaml").read_text() == config


def test_rollout_exercise_and_learner_job_use_the_same_reviewed_replacement(tmp_path):
    release = adapter.RolloutRelease.__new__(adapter.RolloutRelease)
    workload = tmp_path / "rollout-demo.yaml"
    workload.write_text(
        "kind: Deployment\nspec:\n  template:\n    spec:\n      containers:\n        - image: old\n"
        "---\nkind: Service\nspec: {}\n"
    )
    chart = tmp_path / "values.yaml"
    chart.write_text("learner:\n  image: old\n")
    release.config = SimpleNamespace(exercise_image="registry.example/exercise:latest")

    with pytest.raises(ValueError, match="pinned by digest"):
        release.pin_exercise_image(workload, chart)
    assert "image: old" in workload.read_text() and "image: old" in chart.read_text()

    release.config.exercise_image = "registry.example/exercise@sha256:" + "b" * 64
    release.pin_exercise_image(workload, chart)

    deployment, service = yaml.safe_load_all(workload.read_bytes())
    assert deployment["spec"]["template"]["spec"]["containers"][0]["image"] == release.config.exercise_image
    assert yaml.safe_load(chart.read_bytes())["learner"]["image"] == release.config.exercise_image
    assert service == {"kind": "Service", "spec": {}}


@pytest.mark.parametrize(("release_type", "goal"), [
    (adapter.RolloutRelease, "Teach an OpenShift operator about missing LAB_MESSAGE in rollout-demo."),
    (StockRelease, "Teach an inventory learner to compare warehouse stock snapshots."),
])
def test_two_independent_private_quickstarts_are_pinned_into_one_lab(tmp_path, monkeypatch, release_type, goal):
    release = release_type.__new__(release_type)
    release.config = SimpleNamespace()
    release.directory = tmp_path
    release.repository = "example/rollout-lab"
    work = tmp_path / "prepared"
    lab = work / "lab"
    for folder in (tmp_path / "accepted", lab / adapter.ROOT / "attachments", lab / "pilot", lab / "evidence"):
        folder.mkdir(parents=True)
    modules = list(release.contracts())
    release.request = {
        "goal": goal, "plan": {"operatorConsole": release.requires_console},
        "code": [{"path": module} for module in modules],
        "modelPrompts": [], "workshop": {"minutes": 75},
    }
    for module in modules:
        fixtures = Path(__file__).with_name(f"{release.profile}-release") / "cases" / f"{module}.json"
        assert adapter.load(fixtures)
        source = f"# stand-alone module: {module}\n".encode()
        (tmp_path / "accepted" / module).write_bytes(source)
        adapter.write(tmp_path / "accepted" / f"{module}.json", {
            "passed": True, "sourceSha256": hashlib.sha256(source).hexdigest(), "casesSha256": "a" * 64,
            "runnerImage": "registry.example/python@sha256:" + "b" * 64,
            "checks": [{"passed": True, "result": "matched"}],
        })

    assert release.supports(release.request["code"])
    assert not release.supports(release.request["code"][:1])
    checkouts, rows = release.package_quickstarts(work, lab)
    proof = [check_quickstart(path, revision, module, adapter.load(receipt))
             for path, revision, module, receipt in checkouts]
    verified = bind_quickstarts(lab, release.commit(lab, "Assemble lab"), proof)
    created = []
    monkeypatch.setattr(release, "prepare_local", lambda: {"quickstarts": rows})
    monkeypatch.setattr(release, "private_repo", created.append)

    assert release.prepare()["quickstarts"] == rows
    assert release.prepare()["quickstarts"] == rows
    assert created == [f"{release.repository}-qs-1", f"{release.repository}-qs-2", release.repository] * 2
    assert {item["repository"] for item in verified} == {
        f"https://github.com/{release.repository}-qs-1", f"https://github.com/{release.repository}-qs-2",
    }
    for checkout, _, module, _ in checkouts:
        assert [path.name for path in checkout.glob("*.py")] == [module]


def test_repair_specs_include_decoding_and_start_over_after_first_attempt(tmp_path, monkeypatch):
    release = adapter.RolloutRelease.__new__(adapter.RolloutRelease)
    release.directory = tmp_path
    release.config = SimpleNamespace(
        exercise_contract=tmp_path / "contract.yaml", author_kubeconfig="author", author_namespace="authoring",
    )
    module = "check_log.py"
    release.config.exercise_contract.write_text(f"module: {module}\nchecker: Compare the decoded log lines.\n")
    release.request = {"code": [{"path": module, "content": "prior source"}]}
    accepted = tmp_path / "accepted"
    accepted.mkdir()
    for suffix in ("initial", "recheck"):
        (accepted / f"{module}.{suffix}.json").write_text(json.dumps({
            "checks": [{"name": "Multiline log", "passed": False}],
        }))
    contracts = []

    def propose(*args, input, **kwargs):
        contracts.append(json.loads(input)["quickstarts"][0]["contract"])
        return b'{"content": "replacement", "modelPrompts": []}'

    monkeypatch.setattr(adapter, "command", propose)
    release.repair(module, 1)
    release.repair(module, 2)
    assert all("json.load(sys.stdin)" in contract and "log.splitlines()" in contract for contract in contracts)
    assert "prior source" in contracts[0]
    assert "prior source" not in contracts[1]


def test_recovery_repair_explicitly_rejects_boolean_counts(tmp_path, monkeypatch):
    release = adapter.RolloutRelease.__new__(adapter.RolloutRelease)
    release.directory = tmp_path
    release.config = SimpleNamespace(author_kubeconfig="author", author_namespace="authoring")
    module = "verify_rollout_recovery.py"
    release.request = {"code": [{"path": module, "content": "prior source"}]}
    (tmp_path / "accepted").mkdir()
    adapter.write(tmp_path / "accepted" / f"{module}.initial.json", {
        "checks": [{"name": "Booleans are not replica counts", "passed": False}],
    })

    def propose(*args, input, **kwargs):
        contract = json.loads(input)["quickstarts"][0]["contract"]
        assert "type(value) is int" in contract
        assert "log.splitlines()" not in contract
        return b'{"content": "replacement", "modelPrompts": []}'

    monkeypatch.setattr(adapter, "command", propose)
    assert release.repair(module, 1)["content"] == "replacement"


def test_binary_loader_build_pins_arguments_in_release_specific_configuration(tmp_path, monkeypatch):
    release = adapter.RolloutRelease.__new__(adapter.RolloutRelease)
    release.catalog = "rollout-lab-test"
    release.run_id = "test"
    release.directory = tmp_path
    release.kubeconfig = tmp_path / "provisioner"
    release.cluster = {}
    release.config = SimpleNamespace(
        build_namespace="builder", build_config="template", build_repository="registry/builder/loader", build_account="runner",
    )
    revision = "a" * 40
    (tmp_path / "showroom-build-args.json").write_text(json.dumps({"LAB_SOURCE_REVISION": revision}))
    context = tmp_path / "showroom-build"
    context.mkdir(mode=0o700)
    marker = context / ".source-revision"
    marker.touch(mode=0o600)
    monkeypatch.setattr(release, "prepared_bundle", lambda: tmp_path)
    template = {
        "source": {"type": "Binary"}, "strategy": {"dockerStrategy": {"buildArgs": [
            {"name": "LAB_SOURCE_REVISION", "value": "old"},
            {"name": "CONTENT_LOADER_IMAGE", "value": "approved-loader"},
        ]}}, "output": {"to": {"kind": "ImageStreamTag", "name": "loader:candidate"}},
    }
    objects = {("buildconfig", "template"): {"spec": template}}
    started = []

    def create(namespace, resource):
        objects[(resource["kind"].lower(), resource["metadata"]["name"])] = resource

    def oc(namespace, operation, *args, **kwargs):
        if operation == "get":
            return json.dumps({"spec": objects[("buildconfig", release.catalog)]["spec"], "status": {
                "output": {"to": {"imageDigest": "sha256:" + "b" * 64}},
            }}).encode()
        if operation == "delete":
            objects.pop(args[:2])

    def start(*args):
        started.append(args)
        return b"build.build.openshift.io/rollout-lab-test-1\n"

    monkeypatch.setattr(release, "create", create)
    monkeypatch.setattr(release, "object", lambda namespace, kind, name: objects.get((kind, name)))
    monkeypatch.setattr(release, "oc", oc)
    monkeypatch.setattr(adapter, "credential", lambda *args: ["scoped-builder"])
    monkeypatch.setattr(adapter, "command", start)
    assert release.build() == release.build()
    spec = objects[("buildconfig", release.catalog)]["spec"]
    assert spec["output"]["to"]["name"] == "loader:rollout-lab-test"
    assert context.stat().st_mode & 0o777 == 0o755 and marker.stat().st_mode & 0o777 == 0o644
    assert {"name": "LAB_SOURCE_REVISION", "value": revision} in spec["strategy"]["dockerStrategy"]["buildArgs"]
    assert started == [("scoped-builder", "start-build", release.catalog, f"--from-dir={tmp_path / 'showroom-build'}", "-o", "name")]
    assert all(kind == "buildconfig" for kind, name in objects)
