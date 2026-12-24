"""Private Launchpad ordering adapter for reviewed pilot profiles. Run one replica."""

import hmac
import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
import yaml

catalog = "cpu-audio-pipeline"
tenant = "praxis-dashboard-seat"
revision = "366b95b4fddba402ec0f9910d641015c95d19dd1"
profiles = {
    "cpu-audio": (catalog, revision, "CPU audio pipeline", "Run and verify the workload"),
    "rag-autoscaling": (
        "rag-autoscaling-lab", "9f83e19bb258155ae832730b7891c12bc2c07d97",
        "RAG autoscaling lab", "Verify the answer and scale-out",
    ),
}
configuration = Path(os.environ.get("BROKER_FIXTURE_DIR", "/etc/praxis-fixture"))
readiness_profiles = {
    "inventory-reconciliation": {
        "catalog": "inventory-reconciliation-lab",
        "revision": "291a6362e32c2199925c743e0aebcdb93badd63e",
        "content_digest": "sha256:3868c2c2bb0a4bf41a9c5f2c6f75365dccada23adb1281bf71fc348fb97f5672",
        "learner_job": "inventory-synthetic-learner",
    },
}
order_lock = threading.Lock()
closed = {"failed", "cancelled", "expired", "terminated", "reclaimed"}


class Rejected(Exception):
    pass


class Pending(Exception):
    pass


def showroom_page(origin, path):
    url = origin.rstrip("/") + path
    trust = os.environ["BROKER_SHOWROOM_CA"]
    response = requests.get(url, timeout=(5, 15), verify=trust, allow_redirects=False)
    if response.status_code in (301, 302, 307, 308):
        target = urljoin(url, response.headers.get("Location", ""))
        parsed = urlsplit(target)
        if parsed.scheme != "https" or parsed.netloc != urlsplit(origin).netloc:
            raise Rejected("The Showroom redirected outside the assigned learner origin.")
        response = requests.get(target, timeout=(5, 15), verify=trust, allow_redirects=False)
    return response


def verify_showroom(origin, catalog_id, guide_heading):
    return verify_showroom_surface(lambda path: showroom_page(origin, path), catalog_id, guide_heading)


def verify_showroom_surface(fetch, catalog_id, guide_heading=None, additional_pages=(), expected_version=None):
    shell = fetch("/")
    config = fetch("/ui-config.yml")
    if shell.status_code != 200 or config.status_code != 200:
        raise Pending(f"Showroom shell returned {shell.status_code}; UI configuration returned {config.status_code}.")
    if "<title>Showroom</title>" not in shell.text:
        raise Rejected("The learner route does not serve the Showroom shell.")
    try:
        settings = yaml.safe_load(config.text)
        antora = settings["antora"]
        version = antora.get("version", "")
        modules = [module["name"] for module in antora["modules"]]
        terminal = next(
            tab["path"] for tab in settings["tabs"]
            if tab.get("path", "").rstrip("/") in ("/terminal", "/wetty")
        )
    except (yaml.YAMLError, AttributeError, KeyError, TypeError, StopIteration) as error:
        raise Rejected("The Showroom is missing a guide or seat terminal configuration.") from error
    if (
        settings.get("type") != "showroom" or antora.get("dir") != "www" or
        antora.get("name") != catalog_id or not 1 <= len(modules) <= 16 or
        (expected_version is not None and version != expected_version) or
        not all(
            isinstance(segment, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", segment)
            for segment in [catalog_id, *modules, *additional_pages] + ([version] if version else [])
        )
    ):
        raise Rejected("The Showroom has an invalid learner guide configuration.")
    guide_root = f"/www/{catalog_id}" + (f"/{version}" if version else "")
    exercise = ["run"] if guide_heading is not None else []
    for module in dict.fromkeys([*modules, *additional_pages, *exercise]):
        response = fetch(f"{guide_root}/{module}.html")
        if response.status_code == 404:
            raise Rejected(f"The Showroom guide page {module} returned HTTP 404.")
        if response.status_code != 200:
            raise Pending(f"The Showroom guide page {module} returned HTTP {response.status_code}.")
        html = response.text.casefold()
        if not re.search(r"<header\b", html) or not re.search(r"<footer\b", html):
            raise Rejected(f"The Showroom guide page {module} is missing its header or footer.")
        if module == "run" and guide_heading is not None and guide_heading.casefold() not in html:
            raise Rejected("The Showroom exercise does not match the assigned lab.")
    response = fetch(terminal)
    marker = "ttyd" if terminal.rstrip("/") == "/terminal" else "wetty"
    if response.status_code != 200 or marker not in response.text.casefold():
        raise Pending(f"The Showroom terminal is not ready (HTTP {response.status_code}).")
    return guide_root, len(modules)


def launchpad(method, path, **kwargs):
    response = requests.request(
        method, os.environ["BROKER_LAUNCHPAD_API"].rstrip("/") + path,
        headers={"X-API-Key": os.environ["ADMIN_API_KEYS"].split(",")[0], **kwargs.pop("headers", {})},
        timeout=(5, 20), allow_redirects=False, **kwargs,
    )
    if response.status_code not in (200, 201, 202):
        raise Rejected(f"Launchpad returned HTTP {response.status_code} for {method} {path.split('/')[1]}.")
    return response.json()


def check_readiness(profile):
    return check_catalog(readiness_profiles[profile])


def check_catalog(expected):
    item = launchpad("GET", f"/catalog/{expected['catalog']}")
    metadata = item.get("metadata", {})
    if metadata.get("learner_permission_profile") != expected.get("learner_permission_profile"):
        raise Rejected("The live catalog does not match the reviewed learner permissions profile.")
    if expected.get("learner_permission_profile") and metadata.get(
        "showroom_runtime_images"
    ) != expected.get("showroom_runtime_images"):
        raise Rejected("The live catalog does not match the reviewed Showroom runtime image digests.")
    if (
        item.get("status") != "active" or
        metadata.get("workload_revision") != expected["revision"] or
        metadata.get("showroom_content_ref") != expected["revision"] or
        metadata.get("showroom_content_image", "").rsplit("@", 1)[-1] != expected["content_digest"] or
        metadata.get("allowed_exposure_policies") != ["internal"] or
        metadata.get("max_workshop_seats") != 1 or metadata.get("activation_blockers")
    ):
        raise Rejected("The live private catalog entry does not match the tested release.")
    gate = {
        "group": "batch", "version": "v1", "plural": "jobs",
        "name": expected["learner_job"], "condition_type": "Complete", "expected_status": "True",
    }
    if not any(gate.items() <= check.items() for check in metadata.get("workload_readiness", [])):
        raise Rejected("The catalog is missing the learner readiness gate.")
    if "repository" in expected:
        repo = expected["repository"].removeprefix("https://github.com/").removesuffix(".git").casefold()
        urls = {f"https://github.com/{repo}", f"https://github.com/{repo}.git", f"git@github.com:{repo}.git",
                f"ssh://git@github.com/{repo}.git"}
        if (
            metadata.get("workload_repo", "").casefold() not in urls or
            metadata.get("showroom_content_repo_url", "").casefold() not in urls or
            metadata.get("showroom_content_image") != expected["image"] or
            metadata.get("workload_gitops_ready") is not True or metadata.get("workshop_cluster_ref") != "flightpath"
        ):
            raise Rejected("The catalog's GitOps source, content image, or cluster does not match the candidate.")
    preview = launchpad("POST", "/workshops/capacity-preview", json={
        "tenant_id": tenant,
        "catalog_item_id": expected["catalog"],
        "num_users": 1,
        "ttl": "2h",
        "purpose": "certification",
        "exposure_policy": "internal",
        "ocp_version": "4.21",
        "target_cluster": "flightpath",
    })
    if preview.get("can_provision") is not True or preview.get("selected_cluster") != "flightpath":
        raise Rejected("Launchpad capacity preview did not approve one internal seat.")
    if expected.get("learner_permission_profile") and preview.get("learner_permission_profile") != expected["learner_permission_profile"]:
        raise Rejected("Launchpad did not verify the reviewed learner permissions on Flightpath.")
    return {
        "readyToOrder": True,
        "catalogId": expected["catalog"],
        "labRevision": expected["revision"],
        "seatCount": 1,
        "catalogUrl": f"{os.environ['BROKER_PORTAL_URL'].rstrip('/')}/catalog",
    }


def find_order(run, create, profile="cpu-audio"):
    catalog_id, lab_revision, title, _ = profiles[profile]
    owner = f"praxis-pipeline-{run}"
    with order_lock:
        orders = launchpad("GET", "/workshops")
        matches = [item for item in orders if item.get("tenant_id") == tenant]
        order = next((item for item in matches if item.get("owner_id") == owner), None)
        if order and order.get("catalog_item_id") != catalog_id:
            raise Rejected("This run already belongs to a different lab.")
        if order is None:
            if not create:
                raise Rejected("No Launchpad order exists for this run.")
            if sum(item.get("status") not in closed for item in matches) >= 2:
                raise Rejected("The unattended pilot already has two active orders. Wait for a seat to expire.")
            item = launchpad("GET", f"/catalog/{catalog_id}")
            metadata = item.get("metadata", {})
            if item.get("status") != "active" or metadata.get("workload_revision") != lab_revision:
                raise Rejected("The active Launchpad catalog revision does not match the tested lab.")
            if profile == "rag-autoscaling":
                expected_gate = {
                    "group": "batch", "version": "v1", "plural": "jobs",
                    "name": "rag-synthetic-learner", "condition_type": "Complete", "expected_status": "True",
                }
                if not any(expected_gate.items() <= check.items() for check in metadata.get("workload_readiness", [])):
                    raise Rejected("The catalog is missing the synthetic learner readiness gate.")
            body = {
                "tenant_id": tenant, "catalog_item_id": catalog_id, "num_users": 1,
                "name": f"{title} {run[:8]}", "owner_id": owner,
                "ttl": "2h", "purpose": "certification", "exposure_policy": "internal",
                "ocp_version": "4.21", "target_cluster": "flightpath",
            }
            preview = launchpad("POST", "/workshops/capacity-preview", json=body)
            if preview.get("can_provision") is not True or preview.get("selected_cluster") != "flightpath":
                raise Rejected("Launchpad capacity preview did not approve one seat on the configured target.")
            order = launchpad("POST", "/workshops/orders", json=body, headers={"Idempotency-Key": f"praxis:{run}"})
        if order.get("num_users") != 1 or order.get("cluster_ref") != "flightpath":
            raise Rejected("The Launchpad order is not the expected one-seat placement.")
        if create and order["status"] == "awaiting_confirmation":
            order = launchpad("POST", f"/workshops/{uuid.UUID(order['workshop_id'])}/confirm")
    return order


def verify_seat(order, profile="cpu-audio"):
    catalog_id, lab_revision, _, guide_heading = profiles[profile]
    if order["status"] in closed:
        raise Rejected(f"The Launchpad order stopped in state {order['status']}.")
    seats = order.get("seats", [])
    if order["status"] not in ("ready", "active") or len(seats) != 1 or seats[0].get("status") != "ready":
        raise Pending
    seat = seats[0]
    lab = launchpad("GET", f"/lab-sessions/{uuid.UUID(seat['session_id'])}")
    namespace = lab.get("namespace", "")
    if lab.get("status") != "ready" or not re.fullmatch(r"launchpad-praxis-dashboard[a-z0-9-]*", namespace):
        raise Rejected("The ready seat does not have the expected isolated namespace.")
    learner = seat.get("showroom_url") or ""
    parsed = urlsplit(learner)
    suffix = os.environ["BROKER_SHOWROOM_SUFFIX"]
    if (
        parsed.scheme != "https" or parsed.hostname != f"showroom-{namespace}.{suffix}" or
        parsed.username or parsed.query or parsed.fragment or parsed.path not in ("", "/")
    ):
        raise Rejected("Launchpad returned an unexpected Showroom address.")
    guide_root, _ = verify_showroom(learner, catalog_id, guide_heading)
    if profile == "cpu-audio":
        verify_audio(namespace)
    else:
        # Launchpad's configured workload readiness requires the synthetic
        # learner Job to complete before it reports this seat ready.
        runner = showroom_page(learner, f"{guide_root}/_attachments/learner.py")
        if runner.status_code != 200 or "def verify_scale(" not in runner.text:
            raise Pending
    expires = datetime.fromisoformat(lab["expires_at"])
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    if expires <= now:
        raise Rejected("The Launchpad seat expired before it could be verified.")
    return {
        "labRevision": lab_revision, "seatCount": 1, "learnerVerified": True,
        "verifiedAt": now.isoformat(timespec="seconds"), "expiresAt": expires.isoformat(timespec="seconds"),
        "workshopId": order["workshop_id"],
        "workshopUrl": f"{os.environ['BROKER_PORTAL_URL'].rstrip('/')}/workshops/{order['workshop_id']}",
        "learnerUrl": learner,
    }


def verify_audio(namespace):
    expected = json.loads((configuration / "expected.json").read_text())

    def probe(service, path, **kwargs):
        response = requests.post(
            f"http://{service}.{namespace}.svc.cluster.local:8080{path}",
            timeout=(5, 65), allow_redirects=False, **kwargs,
        )
        if response.status_code != 200:
            raise Pending
        return response.json()

    transcript = probe("transcribe-cpu-quickstart", "/v1/audio/transcriptions",
                       files={"file": ("fixture.wav", (configuration / "fixture.wav").read_bytes(), "audio/wav")})
    outputs = {"transcript": " ".join(transcript["text"].split())}
    outputs["classification"] = probe("classification-quickstart", "/classify", json=transcript)
    outputs["extraction"] = probe("extraction-quickstart", "/extract", json=transcript)
    if outputs != expected:
        raise Rejected("The newly ordered seat did not return the expected audio workload result.")


class Handler(BaseHTTPRequestHandler):
    def send_json(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_order(self, create):
        if self.path == "/healthz" and not create:
            return self.send_json(200, {"status": "ok"})
        secret = os.environ["BROKER_TOKEN"]
        auth = self.headers.get("Authorization", "")
        if not secret or not hmac.compare_digest(auth.encode(), f"Bearer {secret}".encode()):
            return self.send_json(401, {"error": "Unauthorized."})
        if not create and self.path.startswith("/readiness/"):
            profile = self.path.removeprefix("/readiness/")
            if profile not in readiness_profiles:
                return self.send_json(404, {"error": "Unknown release profile."})
            try:
                return self.send_json(200, check_readiness(profile))
            except Rejected as error:
                return self.send_json(409, {"error": str(error)})
            except requests.RequestException:
                return self.send_json(503, {"error": "Launchpad capacity preview is unavailable."})
        if not self.path.startswith("/orders/"):
            return self.send_json(404, {"error": "Unknown endpoint."})
        parts = self.path.removeprefix("/orders/").split("/")
        profile = parts[0] if len(parts) == 2 else "cpu-audio"
        if len(parts) > 2 or profile not in profiles:
            return self.send_json(404, {"error": "Unknown lab profile."})
        try:
            run = uuid.UUID(parts[-1])
            if run.version != 4:
                raise ValueError
        except ValueError:
            return self.send_json(400, {"error": "Invalid run ID."})
        try:
            order = find_order(str(run), create, profile)
            if create:
                return self.send_json(202, {"status": "running"})
            return self.send_json(200, verify_seat(order, profile))
        except Pending:
            return self.send_json(202, {"status": "running"})
        except Rejected as error:
            return self.send_json(409, {"error": str(error)})
        except requests.RequestException:
            return self.send_json(503, {"error": "Launchpad or the seat service is temporarily unavailable."})
        except Exception:
            return self.send_json(500, {"error": "The Launchpad ordering service could not verify the seat."})

    def do_GET(self):
        self.handle_order(False)

    def do_PUT(self):
        self.handle_order(True)

    def do_POST(self):
        if self.path != "/release-readiness":
            return self.send_json(404, {"error": "Unknown endpoint."})
        secret = os.environ["BROKER_TOKEN"]
        auth = self.headers.get("Authorization", "")
        if not secret or not hmac.compare_digest(auth.encode(), f"Bearer {secret}".encode()):
            return self.send_json(401, {"error": "Unauthorized."})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 1 <= size <= 4096:
                raise ValueError
            proof = json.loads(self.rfile.read(size))
            fields = {
                "catalogId": r"[a-z0-9][a-z0-9-]{1,62}", "labRevision": r"[0-9a-f]{40}",
                "contentImage": r"[^@\s]+@sha256:[a-f0-9]{64}", "learnerJob": r"[a-z0-9][a-z0-9-]{1,62}",
                "labRepository": r"https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9_.-]+",
            }
            if not isinstance(proof, dict) or not all(
                isinstance(proof.get(field), str) and re.fullmatch(pattern, proof[field])
                for field, pattern in fields.items()
            ):
                raise ValueError
            expected = {
                "catalog": proof["catalogId"], "revision": proof["labRevision"],
                "image": proof["contentImage"], "content_digest": proof["contentImage"].rsplit("@", 1)[-1],
                "repository": proof["labRepository"], "learner_job": proof["learnerJob"],
            }
            if "learnerPermissionProfile" in proof:
                if proof["learnerPermissionProfile"] not in {"rollout", "terminal-only"}:
                    raise ValueError
                pins = proof.get("showroomRuntimeImages")
                required = {"antora", "proxy", "content", "terminal"}
                if (
                    not isinstance(pins, dict) or not required <= pins.keys() or not pins.keys() <= required | {"wetty"}
                    or not all(isinstance(image, str) and re.fullmatch(fields["contentImage"], image)
                               for image in pins.values())
                ):
                    raise ValueError
                expected["learner_permission_profile"] = proof["learnerPermissionProfile"]
                expected["showroom_runtime_images"] = pins
            return self.send_json(200, check_catalog(expected))
        except (ValueError, UnicodeError):
            return self.send_json(400, {"error": "Invalid release-readiness request."})
        except Rejected as error:
            return self.send_json(409, {"error": str(error)})
        except requests.RequestException:
            return self.send_json(503, {"error": "Launchpad capacity preview is unavailable."})

if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
