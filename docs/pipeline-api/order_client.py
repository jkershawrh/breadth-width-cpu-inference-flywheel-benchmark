"""Ask the privately authenticated Launchpad broker for one verified seat."""

import os
import time

import requests


class OrderError(Exception):
    pass


def connection():
    broker = os.environ.get("PIPELINE_ORDER_BROKER", "")
    token = os.environ.get("PIPELINE_BROKER_TOKEN", "")
    if not broker.startswith("https://") or not token:
        raise OrderError("An authenticated Launchpad ordering service is not configured.")
    return broker.rstrip("/"), token, os.environ.get("PIPELINE_BROKER_CA", True)


def check_readiness(profile=None, *, candidate=None):
    broker, token, ca = connection()
    method, path = ("GET", f"/readiness/{profile}") if candidate is None else ("POST", "/release-readiness")
    try:
        response = requests.request(
            method, f"{broker}{path}", headers={"Authorization": f"Bearer {token}"}, json=candidate,
            timeout=(6, 50), verify=ca, allow_redirects=False,
        )
        result = response.json()
    except (ValueError, requests.RequestException) as error:
        raise OrderError("Launchpad readiness could not be checked.") from error
    if response.status_code != 200 or result.get("readyToOrder") is not True:
        raise OrderError(result.get("error", "Launchpad did not approve release readiness."))
    return result


def provision_seat(run_id, profile):
    broker, token, ca = connection()
    url = f"{broker}/orders/{profile}/{run_id}"
    deadline = time.monotonic() + 600
    with requests.Session() as session:
        session.headers["Authorization"] = f"Bearer {token}"
        method = "PUT"
        while time.monotonic() < deadline:
            try:
                response = session.request(method, url, timeout=(6, 115), verify=ca, allow_redirects=False)
                if response.status_code in (502, 503, 504):
                    time.sleep(4)
                    continue
                result = response.json()
            except (ValueError, requests.RequestException):
                time.sleep(4)
                continue
            if response.status_code == 202:
                method = "GET"
            elif response.status_code == 200 and result.get("learnerVerified") is True:
                return result
            else:
                raise OrderError(result.get("error", "Launchpad did not verify this seat."))
            time.sleep(4)
    raise OrderError("Launchpad readiness timed out. Retry the same run ID to check its existing order.")
