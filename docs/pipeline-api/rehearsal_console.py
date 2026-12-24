"""Render a short-lived, loopback-only OpenShift Console for one rehearsal."""

import argparse
import json
import re
import sys

from verify_rehearsal import PINNED_IMAGE
from learner_permissions import rollout_rules

NAME = "rehearsal-console"
NAMESPACE = re.compile(r"praxis-[a-z0-9-]{1,40}-console-[a-z0-9]{6,12}")
TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount"


def resources(namespace, image, port, perspectives=()):
    if not NAMESPACE.fullmatch(namespace):
        raise ValueError("Use a dedicated praxis-<lab>-console-<run-id> rehearsal namespace.")
    if not PINNED_IMAGE.fullmatch(image) or not 1024 <= port <= 65535:
        raise ValueError("Provide a digest-pinned Console image and an unprivileged local port.")
    if not isinstance(perspectives, (list, tuple)):
        raise ValueError("Console perspectives must come from the target Console configuration.")
    metadata = {"name": NAME, "namespace": namespace}
    token = {"serviceAccountToken": {"path": "token", "expirationSeconds": 900}}
    ca = {"configMap": {"name": "kube-root-ca.crt", "items": [{"key": "ca.crt", "path": "ca.crt"}]}}
    # Bridge's supported local development mode still authenticates every
    # cluster API call with this restricted token. There is no Service/Route.
    command = (
        f'export BRIDGE_K8S_AUTH_BEARER_TOKEN="$(cat {TOKEN_PATH}/token)"; '
        'test -n "$BRIDGE_K8S_AUTH_BEARER_TOKEN"; '
        'exec /opt/bridge/bin/bridge --public-dir=/opt/bridge/static '
        '--listen=http://127.0.0.1:9000 '
        f'--base-address=http://127.0.0.1:{port} '
        '--k8s-mode=in-cluster --user-auth=disabled --branding=ocp '
        '--user-settings-location=localstorage --telemetry=DISABLED=true'
    )
    return [
        {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": metadata, "automountServiceAccountToken": False},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role", "metadata": metadata, "rules": rollout_rules()},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding", "metadata": metadata,
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": NAME},
         "subjects": [{"kind": "ServiceAccount", "name": NAME, "namespace": namespace}]},
        {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy", "metadata": metadata,
         "spec": {"podSelector": {"matchLabels": {"app": NAME}}, "policyTypes": ["Ingress"], "ingress": []}},
        {"apiVersion": "v1", "kind": "Pod", "metadata": {**metadata, "labels": {"app": NAME}},
         "spec": {
             "serviceAccountName": NAME, "automountServiceAccountToken": False,
             "restartPolicy": "Never", "activeDeadlineSeconds": 780,
             "securityContext": {"seccompProfile": {"type": "RuntimeDefault"}},
             "containers": [{
                 "name": "console", "image": image, "command": ["/bin/sh", "-ec", command],
                 "env": [{"name": "BRIDGE_PERSPECTIVES", "value": json.dumps(perspectives)}],
                 "securityContext": {"allowPrivilegeEscalation": False, "runAsNonRoot": True,
                                     "capabilities": {"drop": ["ALL"]}},
                 "resources": {"requests": {"cpu": "50m", "memory": "128Mi"},
                               "limits": {"cpu": "500m", "memory": "384Mi"}},
                 "volumeMounts": [{"name": "identity", "mountPath": TOKEN_PATH, "readOnly": True}],
                 "readinessProbe": {"exec": {"command": ["sh", "-c",
                     "test -n \"$(cat /proc/net/tcp | grep '0100007F:2328 .* 0A ' || true)\""]}, "periodSeconds": 3},
             }],
             "volumes": [{"name": "identity", "projected": {"sources": [token, ca]}}],
         }},
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--local-port", type=int, default=19000)
    parser.add_argument("--perspectives", default="[]", help="JSON perspectives from the target Console")
    args = parser.parse_args()
    try:
        print(json.dumps({"apiVersion": "v1", "kind": "List",
                          "items": resources(args.namespace, args.image, args.local_port, json.loads(args.perspectives))}))
    except ValueError as error:
        print(f"Rehearsal Console refused: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
