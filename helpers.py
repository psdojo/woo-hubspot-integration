#!/usr/bin/env python3
"""Low-level shared command helpers for the WooCommerce-HubSpot case study."""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ARTIFACTS = ROOT / ".reproduction-artifacts"
STATE_FILE = ROOT / ".run-state.env"
WEBHOOK_URL = "http://middleware:3000/webhooks/woocommerce"
QUEUE_HOOK = "woocommerce_deliver_webhook_async"


class CaseStudyError(RuntimeError):
    """Raised when a case-study operation cannot complete as expected."""


def load_env_file(path):
    if not path.is_file():
        raise CaseStudyError(f"Environment file not found: {path}")

    env = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue

        if line.startswith("export "):
            line = line[7:].lstrip()

        (key, sep, value) = line.partition("=")
        if not sep:
            continue

        value = value.strip()
        if value[:1] in ("'", '"') and value.endswith(value[0]):
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].rstrip()

        env[key.strip()] = value

    return env


def docker_compose(
    env_file, env, project, *args, input_data=None, check=True, timeout=600
):
    command = [
        "docker",
        "compose",
        "--env-file",
        str(env_file),
        "-p",
        str(project),
        *map(str, args),
    ]

    result = subprocess.run(
        command,
        cwd=ROOT,
        env=env,
        input=input_data,
        capture_output=True,
        text=True,
        timeout=timeout,
    )

    if check and result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise CaseStudyError(
            f"Compose command failed ({result.returncode}): {' '.join(map(str, args[:3]))}"
            + (f"\n{detail}" if detail else "")
        )

    return result.stdout.strip()


def wp(env_file, env, project, *args, check=True):
    return docker_compose(
        env_file,
        env,
        project,
        "run",
        "--rm",
        "-T",
        "-e",
        f"WEBHOOK_URL={WEBHOOK_URL}",
        "wpcli",
        "wp",
        *args,
        check=check,
        timeout=120,
    )
