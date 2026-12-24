import pytest

import release_security as security


PIN = "registry.example/content@sha256:" + "a" * 64
BINDING = {
    "kind": "RoleBinding",
    "metadata": {"name": "edit-showroom-sa"},
    "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "edit"},
    "subjects": [{"kind": "ServiceAccount", "name": "showroom", "namespace": "seat"}],
}


def deployment(image):
    return {"kind": "Deployment", "spec": {"template": {"spec": {"containers": [{"image": image}]}}}}


def test_scoped_render_refuses_chart_role_bindings():
    security.scoped_showroom([deployment(PIN)], "rollout")
    with pytest.raises(ValueError, match="Unexpected rendered"):
        security.scoped_showroom([BINDING], "rollout")
    with pytest.raises(ValueError, match="No approved"):
        security.scoped_showroom([BINDING], None)


def test_terminal_only_rejects_implicit_or_explicit_credentials():
    item = deployment(PIN)
    pod = item["spec"]["template"]["spec"]
    with pytest.raises(ValueError, match="must not mount"):
        security.scoped_showroom([item], "terminal-only")
    pod["automountServiceAccountToken"] = False
    security.scoped_showroom([item], "terminal-only")
    pod["volumes"] = [{"projected": {"sources": [{"serviceAccountToken": {"path": "token"}}]}}]
    with pytest.raises(ValueError, match="must not mount"):
        security.scoped_showroom([item], "terminal-only")
    del pod["volumes"]
    pod["containers"][0]["envFrom"] = [{"secretRef": {"name": "example"}}]
    with pytest.raises(ValueError, match="must not mount"):
        security.scoped_showroom([item], "terminal-only")


def test_runtime_refuses_tags_before_scanning_and_binds_findings_to_digest(monkeypatch):
    reports = []

    def scan(kind, target):
        reports.append((kind, target))
        return ["CVE-2099-1234"]

    monkeypatch.setattr(security, "advisory_scan", scan)
    monkeypatch.setattr(security, "advisory_database", lambda: {"version": "test"})
    with pytest.raises(ValueError, match="digest pins"):
        security.runtime_checks([deployment(PIN), deployment("registry.example/sidecar:latest")],
                                revision="b" * 40, content_image=PIN)
    assert reports == []

    receipt = security.runtime_checks([deployment(PIN)], revision="b" * 40, content_image=PIN)
    assert reports == [("image", PIN)]
    assert receipt["labRevision"] == "b" * 40
    assert receipt["contentImage"] == PIN
    assert receipt["highOrCriticalAdvisories"] == {PIN: ["CVE-2099-1234"]}
