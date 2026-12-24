"""Verify exercise bytes even when Launchpad starts the Job before Showroom."""

import hashlib
import time
from urllib.error import HTTPError, URLError
from urllib.request import urlopen


def verify_exercises(base, fingerprints, timeout=120):
    deadline = time.monotonic() + timeout
    for name, expected in fingerprints.items():
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Showroom did not serve {name} before the learner deadline.")
            try:
                with urlopen(base + name, timeout=min(5, remaining)) as response:
                    actual = hashlib.sha256(response.read()).hexdigest()
            except HTTPError as error:
                if error.code not in {404, 502, 503, 504}:
                    raise
            except (URLError, TimeoutError):
                pass
            else:
                if actual != expected:
                    raise ValueError(f"Unexpected published bytes for {name}")
                print(f"Verified published exercise: {name}")
                break
            time.sleep(min(2, max(0, deadline - time.monotonic())))
