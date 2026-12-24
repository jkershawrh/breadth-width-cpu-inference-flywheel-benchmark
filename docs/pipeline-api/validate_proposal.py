"""Run independent JSON acceptance cases for a Python proposal in rootless Podman."""

import argparse
import hashlib
import json
import os
import re
import selectors
import subprocess
import sys
import tempfile
import time
import uuid

MAX_SOURCE = 64 * 1024
MAX_CASES_FILE = 256 * 1024
MAX_OUTPUT = 64 * 1024
IMAGE_DIGEST = re.compile(r"[^@\s]+@sha256:[a-f0-9]{64}")


class ValidationError(Exception):
    pass


class CaseLimit(Exception):
    pass


def read_limited(path, limit):
    with open(path, "rb") as file:
        data = file.read(limit + 1)
    if not data or len(data) > limit:
        raise ValidationError(f"{path} must contain between 1 and {limit} bytes.")
    return data


def json_value(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, ensure_ascii=True)


def read_cases(raw):
    data = json.loads(raw)
    if not isinstance(data, list) or not 1 <= len(data) <= 32:
        raise ValidationError("Provide 1–32 independently authored acceptance cases.")
    names = set()
    for case in data:
        if not isinstance(case, dict) or set(case) != {"name", "input", "output"}:
            raise ValidationError("Every acceptance case needs name, input, and output fields.")
        name = case["name"]
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120 or name in names:
            raise ValidationError("Each acceptance case needs a unique name of at most 120 characters.")
        names.add(name)
        if len(json_value(case["input"])) > 16384 or len(json_value(case["output"])) > MAX_OUTPUT - 1:
            raise ValidationError("An acceptance case exceeds the input or output size limit.")
    return data


def collect_stdout(process, deadline):
    output = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while selector.select(max(0, deadline - time.monotonic())):
            data = os.read(process.stdout.fileno(), MAX_OUTPUT + 1 - len(output))
            if not data:
                return bytes(output)
            output.extend(data)
            if len(output) > MAX_OUTPUT:
                raise CaseLimit("output-limit")
            if time.monotonic() >= deadline:
                break
    raise CaseLimit("timeout")


def run_case(image, source, value):
    name = f"praxis-acceptance-{uuid.uuid4()}"
    command = [
        "podman", "run", "--rm", "--pull=never", "--name", name, "--interactive",
        "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "--pids-limit=32", "--memory=128m", "--cpus=0.5", "--timeout=12",
        "--log-driver=none", "--http-proxy=false", "--unsetenv-all", "--user=65534:65534",
        "--entrypoint=/usr/local/bin/python3", image, "-IB", "-c", source,
    ]
    deadline = time.monotonic() + 25
    # stdin only contains the case input. Expected answers stay in the verifier.
    with tempfile.TemporaryFile() as input_file:
        input_file.write(json_value(value).encode("ascii") + b"\n")
        input_file.seek(0)
        with subprocess.Popen(command, stdin=input_file, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            try:
                output = collect_stdout(process, deadline)
                status = process.wait(timeout=max(0, deadline - time.monotonic()))
            except (CaseLimit, subprocess.TimeoutExpired) as error:
                process.kill()
                subprocess.run(["podman", "rm", "-f", "--ignore", name], capture_output=True, timeout=15, check=False)
                return (str(error) if isinstance(error, CaseLimit) else "timeout"), None
    if status == 125:
        raise ValidationError("Podman could not start the digest-pinned validation container.")
    if status != 0:
        return "nonzero-exit", None
    try:
        return "completed", json_value(json.loads(output))
    except (ValueError, RecursionError):
        return "invalid-json", None


def validate(image, source, raw_cases):
    if not IMAGE_DIGEST.fullmatch(image):
        raise ValidationError("The Python runner image must be pinned by a SHA-256 digest.")
    code = source.decode("utf-8")
    if "\x00" in code:
        raise ValidationError("The Python source contains a NUL character.")
    cases = read_cases(raw_cases)
    runtime = subprocess.run(["podman", "info", "--format", "{{.Host.Security.Rootless}}"],
                             check=True, capture_output=True, text=True, timeout=15)
    if runtime.stdout.strip() != "true":
        raise ValidationError("Acceptance cases require rootless Podman.")
    checks = []
    for case in cases:
        reason, output = run_case(image, code, case["input"])
        passed = reason == "completed" and output == json_value(case["output"])
        checks.append({"name": case["name"], "passed": passed,
                       "result": ("matched" if passed else "wrong-output") if reason == "completed" else reason})
    return {
        "passed": all(check["passed"] for check in checks),
        "sourceSha256": hashlib.sha256(source).hexdigest(),
        "casesSha256": hashlib.sha256(raw_cases).hexdigest(),
        "runnerImage": image,
        "checks": checks,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="Locally available official Python image pinned by digest")
    parser.add_argument("--source", required=True, help="UTF-8 Python module reading one JSON value on stdin")
    parser.add_argument("--cases", required=True, help="Trusted independent acceptance cases")
    args = parser.parse_args()
    try:
        receipt = validate(args.image, read_limited(args.source, MAX_SOURCE), read_limited(args.cases, MAX_CASES_FILE))
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError, ValidationError) as error:
        print(f"Validation unavailable: {error}", file=sys.stderr)
        return 2
    print(json.dumps(receipt, indent=2))
    return 0 if receipt["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
