"""Smoke-check the approved lab fixture against deployed services."""

import json
import os
import sys
from pathlib import Path

import requests


def main():
    profile = Path(sys.argv[1])
    urls = [os.environ.get(key, "") for key in ("PILOT_TRANSCRIPTION_URL", "PILOT_CLASSIFICATION_URL", "PILOT_EXTRACTION_URL")]
    if not all(urls):
        print("Pilot service endpoints are missing.", file=sys.stderr)
        return 2
    expected = json.loads((profile / "expected.json").read_text())
    try:
        with (profile / "fixture.wav").open("rb") as audio:
            result = requests.post(
                urls[0], files={"file": ("fixture.wav", audio, "audio/wav")},
                timeout=(5, 130), allow_redirects=False,
            )
        if result.status_code != 200:
            print(f"Transcription returned HTTP {result.status_code}.", file=sys.stderr)
            return 1
        transcript = result.json()
        if not isinstance(transcript, dict) or not isinstance(transcript.get("text"), str):
            print("Transcription did not return text.", file=sys.stderr)
            return 1
        outputs = {"transcript": " ".join(transcript["text"].split())}
        for name, url in zip(("classification", "extraction"), urls[1:]):
            result = requests.post(url, json=transcript, timeout=(5, 10), allow_redirects=False)
            if result.status_code != 200:
                print(f"{name} returned HTTP {result.status_code}.", file=sys.stderr)
                return 1
            outputs[name] = result.json()
        print(json.dumps(outputs, indent=2))
        if outputs != expected:
            print("The returned fixture result did not match the expected transcript, label, and fields.", file=sys.stderr)
            return 1
    except (OSError, requests.RequestException, ValueError) as error:
        print(f"Lab fixture request failed: {type(error).__name__}.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
