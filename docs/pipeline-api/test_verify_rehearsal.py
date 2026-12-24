from datetime import datetime
from types import SimpleNamespace

import pytest
import yaml

from order_broker import Rejected, verify_showroom_surface
from verify_rehearsal import IMAGE, POD_UID, REVISION, verify_job


def test_rehearsal_uses_configured_left_pane_and_checks_packaged_pages():
    config = {
        "type": "showroom",
        "antora": {"dir": "www", "name": "inventory", "modules": [{"name": "index"}]},
        "tabs": [{"name": "Terminal", "path": "/terminal"}],
    }
    pages = {
        "/": "<title>Showroom</title>",
        "/ui-config.yml": yaml.safe_dump(config),
        "/www/inventory/index.html": "<header></header><footer></footer>",
        "/www/inventory/01-validate.html": "<header></header><footer></footer>",
        "/terminal": "ttyd",
    }

    def fetch(path):
        return SimpleNamespace(text=pages.get(path, ""), status_code=200 if path in pages else 404)

    assert verify_showroom_surface(fetch, "inventory", additional_pages=("index", "01-validate")) == ("/www/inventory", 1)
    del pages["/www/inventory/01-validate.html"]
    with pytest.raises(Rejected, match="01-validate returned HTTP 404"):
        verify_showroom_surface(fetch, "inventory", additional_pages=("index", "01-validate"))


@pytest.mark.parametrize("changed", (None, POD_UID, "startTime"))
def test_learner_job_must_be_bound_to_the_ready_showroom_pod(changed):
    image, revision, pod_uid = "runner@sha256:abcd", "revision", "pod-uid"
    args = SimpleNamespace(image=image)
    job = {
        "metadata": {"uid": "job-uid", "annotations": {IMAGE: image, REVISION: revision, POD_UID: pod_uid}},
        "status": {"startTime": "2026-12-23T04:00:10Z", "succeeded": 1,
                   "conditions": [{"type": "Complete", "status": "True"}]},
    }
    ready_at = datetime.fromisoformat("2026-12-23T04:00:00+00:00")
    if changed == POD_UID:
        job["metadata"]["annotations"][POD_UID] = "previous-pod"
    if changed == "startTime":
        job["status"]["startTime"] = "2026-12-23T03:59:59Z"
    if changed:
        with pytest.raises(Rejected):
            verify_job(args, job, revision, pod_uid, ready_at)
    else:
        assert verify_job(args, job, revision, pod_uid, ready_at) == "job-uid"
