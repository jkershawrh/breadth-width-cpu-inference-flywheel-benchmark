import hashlib
import io
from urllib.error import URLError

import pytest

import verify_published_exercises as probe


def test_waits_for_showroom_dns_but_never_accepts_different_bytes(monkeypatch):
    attempts = []
    body = b"tested exercise"

    def fetch(url, timeout):
        attempts.append(url)
        if len(attempts) == 1:
            raise URLError("Showroom does not have a DNS record yet")
        return io.BytesIO(body)

    monkeypatch.setattr(probe, "urlopen", fetch)
    monkeypatch.setattr(probe.time, "sleep", lambda delay: None)
    expected = hashlib.sha256(body).hexdigest()
    probe.verify_exercises("http://showroom/", {"example.py": expected})
    assert len(attempts) == 2
    with pytest.raises(ValueError, match="Unexpected published bytes"):
        probe.verify_exercises("http://showroom/", {"example.py": "0" * 64})
    assert len(attempts) == 3
