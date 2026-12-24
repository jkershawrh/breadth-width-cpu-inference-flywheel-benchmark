"""Namespace-local permissions shared by rollout rehearsal and certification."""


def rollout_rules():
    read = ["get", "list", "watch"]
    write = ["create", "patch", "update", "delete"]
    return [
        {"apiGroups": ["apps"], "resources": ["deployments"], "verbs": read + write},
        {"apiGroups": ["apps"], "resources": ["replicasets"], "verbs": read},
        {"apiGroups": [""], "resources": ["services"], "verbs": write},
        {"apiGroups": [""], "resources": ["pods", "pods/log", "events", "services", "endpoints"], "verbs": read},
        {"apiGroups": ["events.k8s.io"], "resources": ["events"], "verbs": read},
    ]


def ordered_rollout_grants(namespace, participant, account="showroom"):
    api = "rbac.authorization.k8s.io"
    name = "praxis-rollout-learner"
    metadata = {"name": name, "namespace": namespace}
    return [
        {"apiVersion": f"{api}/v1", "kind": "Role", "metadata": metadata, "rules": rollout_rules()},
        {"apiVersion": f"{api}/v1", "kind": "RoleBinding", "metadata": metadata,
         "roleRef": {"apiGroup": api, "kind": "Role", "name": name},
         "subjects": [{"apiGroup": api, "kind": "User", "name": participant},
                      {"kind": "ServiceAccount", "name": account, "namespace": namespace}]},
    ]
