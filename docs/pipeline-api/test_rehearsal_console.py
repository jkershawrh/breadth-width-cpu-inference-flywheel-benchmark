import pytest

from learner_permissions import ordered_rollout_grants
from rehearsal_console import NAME, resources


def test_rehearsal_console_is_loopback_only_and_uses_a_short_learner_token():
    namespace = "praxis-rollout-console-aabbccdd"
    image = "quay.example/console@sha256:" + "a" * 64
    perspectives = [{"id": "dev", "visibility": {"state": "Disabled"}}]
    objects = resources(namespace, image, 19000, perspectives)
    kinds = {item["kind"] for item in objects}
    assert not kinds & {"Service", "Route", "Ingress", "ClusterRole", "ClusterRoleBinding", "Secret"}
    pod = next(item for item in objects if item["kind"] == "Pod")["spec"]
    assert pod["serviceAccountName"] == NAME and pod["automountServiceAccountToken"] is False
    assert "--listen=http://127.0.0.1:9000" in pod["containers"][0]["command"][-1]
    assert '"Disabled"' in pod["containers"][0]["env"][0]["value"]
    assert pod["activeDeadlineSeconds"] < pod["volumes"][0]["projected"]["sources"][0]["serviceAccountToken"]["expirationSeconds"]
    assert next(item for item in objects if item["kind"] == "NetworkPolicy")["spec"]["ingress"] == []
    role = next(item for item in objects if item["kind"] == "Role")
    assert all(not set(rule["resources"]) & {"*", "secrets", "nodes", "pods/exec", "roles"} for rule in role["rules"])


@pytest.mark.parametrize("namespace,image", (
    ("openshift-console", "example/console@sha256:" + "a" * 64),
    ("praxis-rollout-console-aabbccdd", "example/console:latest"),
))
def test_rehearsal_refuses_shared_namespaces_and_unpinned_images(namespace, image):
    with pytest.raises(ValueError):
        resources(namespace, image, 19000)


def test_ordered_grants_use_only_the_rehearsed_namespace_role():
    namespace = "launchpad-assigned-seat"
    role, binding = ordered_rollout_grants(namespace, "assigned-participant")
    rehearsal_role = next(item for item in resources(
        "praxis-rollout-console-aabbccdd", "example/console@sha256:" + "a" * 64, 19000,
    ) if item["kind"] == "Role")
    assert role["rules"] == rehearsal_role["rules"]
    assert role["metadata"]["namespace"] == binding["metadata"]["namespace"] == namespace
    assert binding["roleRef"]["kind"] == "Role"
    assert binding["subjects"] == [
        {"apiGroup": "rbac.authorization.k8s.io", "kind": "User", "name": "assigned-participant"},
        {"kind": "ServiceAccount", "name": "showroom", "namespace": namespace},
    ]
