#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast
from urllib.request import Request, urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parent
ARTIFACTS = ROOT / "artifacts"


class AppError(RuntimeError):
    pass


@dataclass
class RunContext:
    env_file: Path
    env: dict[str, str]
    namespace: str
    secret: str

def create_context() -> RunContext:
    args = parse_args()
    env_file = Path(args.env_file).expanduser().resolve()
    env = {**load_env_file(env_file), **os.environ}
    namespace = env.get("HUBSPOT_RUN_NAMESPACE") or (
        f"run-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    )
    env["HUBSPOT_RUN_NAMESPACE"] = namespace
    required = (
        "WORDPRESS_URL",
        "WOOCOMMERCE_WEBHOOK_SECRET",
        "HUBSPOT_ACCESS_TOKEN",
        "HUBSPOT_BASE_URL",
        "HUBSPOT_SOURCE_NAMESPACE",
        "WEBHOOK_URL",
        "QUEUE_HOOK",
    )

    missing = [key for key in required if not env.get(key)]

    if missing:
        raise AppError(f"Missing required environment variables: {', '.join(missing)}")

    secret = env["WOOCOMMERCE_WEBHOOK_SECRET"]

    ctx = RunContext(env_file, env, namespace, secret)
    return ctx

def get_azure_vm_metadata() -> dict[str, Any] | None:
    url = "http://169.254.169.254/metadata/instance/compute?api-version=2021-02-01"
    request = Request(url, headers={"Metadata": "true"})
    try:
        with urlopen(request, timeout=2) as response:
            raw = json.loads(response.read().decode("utf-8"))
    except Exception:
        return None

    img = raw.get("storageProfile", {}).get("imageReference", {})
    return {
        "vmId": raw.get("vmId"),
        "provider": "Azure",
        "vmScaleSetName": raw.get("vmScaleSetName") or None,
        "vmSize": raw.get("vmSize"),
        "location": raw.get("location"),
        "zone": raw.get("zone") or None,
        "osType": raw.get("osType"),
        "image": f"{img.get('offer')}:{img.get('sku')}:{img.get('version')}".strip(":"),
    }





def get_webhook_failure_count(ctx: RunContext, webhook_id: str) -> int:
    result = wp(
        ctx,
        "db",
        "query",
        "--skip-column-names",
        "--silent",
        f"SELECT failure_count FROM wp_wc_webhooks WHERE webhook_id={int(webhook_id)};",
    ).strip()
    return int(result or "0")


def get_webhook_deliveries(ctx: RunContext) -> list[dict[str, Any]]:
    """Return the webhook delivery responses recorded by the mu-plugin."""
    raw = wp(
        ctx,
        "option",
        "get",
        "woocommerce_webhook_delivery_events",
        "--format=json",
        check=False,
    ).strip()
    if not raw:
        return []

    try:
        deliveries = json.loads(raw)
    except json.JSONDecodeError:
        return []

    return deliveries if isinstance(deliveries, list) else []


def get_webhook_delivery_response(
    ctx: RunContext, webhook_id: str, order_id: str
) -> dict[str, Any] | None:
    """Return the last delivery response WooCommerce received for an order."""
    for delivery in reversed(get_webhook_deliveries(ctx)):
        if (
            str(delivery.get("webhook_id")) == str(webhook_id)
            and str(delivery.get("order_id")) == str(order_id)
        ):
            return delivery
    return None


def get_order_status(ctx: RunContext, order_id: str) -> str:
    """Return the WooCommerce status for an order."""
    return wp(
        ctx, "--user=1", "wc", "shop_order", "get", order_id, "--field=status"
    ).strip()


def load_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise AppError(f"Environment file not found: {path}")

    env = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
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
    target: Any,
    *args: Any,
    capture_output: bool = True,
    input_data: str | bytes | None = None,
    check: bool = True,
    timeout: int = 600,
    **kwargs: Any,
) -> str:
    if hasattr(target, "env_file"):
        env_file = target.env_file
        env = target.env
        project = target.namespace
        cmd_args = list(args)
    else:
        env_file = target
        env = kwargs.get("env", args[0] if len(args) > 0 else None)
        project = kwargs.get("project", args[1] if len(args) > 1 else None)
        cmd_args = list(args[2:])

    command = [
        "docker",
        "compose",
        "--env-file",
        str(env_file),
        "-p",
        str(project),
        *map(str, cmd_args),
    ]

    result = subprocess.run(
        command,
        cwd=ROOT,
        env=env,
        input=input_data,
        capture_output=capture_output,
        text=True,
        timeout=timeout,
    )

    if check and result.returncode:
        output = []
        if result.stdout:
            output.append(f"stdout:\n{result.stdout.strip()}")
        if result.stderr:
            output.append(f"stderr:\n{result.stderr.strip()}")
        detail = "\n".join(output) or "(Compose returned no output)"
        raise AppError(
            f"Compose failed ({result.returncode}): {' '.join(map(str, command))}\n{detail}"
        )

    return (result.stdout or "").strip()


def wp(target: Any, *args: Any, check: bool = True, **kwargs: Any) -> str:
    if hasattr(target, "env_file"):
        env_file = target.env_file
        env = target.env
        project = target.namespace
        cmd_args = list(args)
    else:
        env_file = target
        env = kwargs.get("env", args[0] if len(args) > 0 else None)
        project = kwargs.get("project", args[1] if len(args) > 1 else None)
        cmd_args = list(args[2:])

    site_url = env["WORDPRESS_URL"]

    return docker_compose(
        env_file,
        env,
        project,
        "run",
        "--rm",
        "-T",
        "-e",
        f"WEBHOOK_URL={env['WEBHOOK_URL']}",
        "-e",
        f"HTTP_HOST={site_url.split('://', 1)[-1].split('/', 1)[0]}",
        "wpcli",
        "wp",
        f"--url={site_url}",
        *cmd_args,
        check=check,
        timeout=120,
    )




def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the WooCommerce webhook delivery case study."
    )
    parser.add_argument("--env-file", default=str(ROOT / ".env"))
    return parser.parse_args()






def dispatch_webhooks(ctx: RunContext, *, check: bool = True) -> str:
    return wp(
        ctx,
        "action-scheduler",
        "run",
        f"--hooks={ctx.env['QUEUE_HOOK']}",
        check=check,
    )


def start_services(ctx: RunContext) -> None:
    profiles = {
        profile.strip()
        for profile in ctx.env.get("COMPOSE_PROFILES", "").split(",")
        if profile.strip()
    }
    if profiles not in ({"local"}, {"prod"}):
        raise AppError("Set COMPOSE_PROFILES to exactly 'local' or 'prod'")
    services = ["db", "wordpress", "redis", "middleware"]
    if "local" in profiles:
        services.append("mock-hubspot")
    docker_compose(
        ctx,
        "up",
        "-d",
        "--wait",
        *services,
        capture_output=False,
    )
    docker_compose(
        ctx,
        "run",
        "--rm",
        "wpcli",
        capture_output=False,
    )



def upsert_webhook(ctx: RunContext, name: str, topic: str) -> str:
    raw = wp(ctx, "--user=1", "wc", "webhook", "list", "--format=json")
    for hook in json.loads(raw or "[]"):
        if hook.get("name") == name:
            hook_id = str(hook.get("id") or hook.get("webhook_id"))
            wp(
                ctx,
                "--user=1",
                "wc",
                "webhook",
                "update",
                hook_id,
                f"--topic={topic}",
                f"--secret={ctx.secret}",
            )
            return hook_id

    return wp(
        ctx,
        "--user=1",
        "wc",
        "webhook",
        "create",
        f"--name={name}",
        f"--topic={topic}",
        f"--delivery_url={ctx.env['WEBHOOK_URL']}",
        f"--secret={ctx.secret}",
        "--status=active",
        "--porcelain",
    ).strip()





def create_order(ctx: RunContext, status: str = "processing") -> dict[str, Any]:
    order_id = wp(
        ctx,
        "--user=1",
        "wc",
        "shop_order",
        "create",
        f"--status={status}",
        "--porcelain",
    ).strip()
    return {
        "order_id": order_id,
        "sync_key": f"{ctx.env['HUBSPOT_SOURCE_NAMESPACE']}:{ctx.namespace}:{order_id}",
    }


def hubspot_api(
    ctx: RunContext,
    method: str,
    endpoint: str,
    payload: dict[str, Any] | list[Any] | None = None,
    timeout: int = 30,
) -> dict[str, Any]:
    url = f"{ctx.env['HUBSPOT_BASE_URL'].rstrip('/')}/{endpoint.lstrip('/')}"
    headers = {
        "Authorization": f"Bearer {ctx.env['HUBSPOT_ACCESS_TOKEN']}",
        "Content-Type": "application/json",
    }
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = Request(url, data=data, headers=headers, method=method)
    with urlopen(request, timeout=timeout) as response:
        return cast(dict[str, Any], json.loads(response.read().decode("utf-8") or "{}"))




def reconcile_orders(ctx: RunContext, orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    results = []
    for order in orders:
        deals = hubspot_api(
            ctx,
            "POST",
            "crm/v3/objects/deals/search",
            {
                "filterGroups": [
                    {
                        "filters": [
                            {
                                "propertyName": "woo_order_sync_key",
                                "operator": "EQ",
                                "value": order["sync_key"],
                            }
                        ]
                    }
                ],
                "limit": 1,
            },
        ).get("results", [])
        deal_id = deals[0].get("id") if deals else None
        # Status fields live inside webhook_response; the ids live in sync_key.
        record = {
            key: value
            for key, value in order.items()
            if key
            not in (
                "order_id",
                "order_status",
                "webhook_status",
                "webhook_failure_count",
            )
        }
        record["hubspot_deal_id"] = deal_id
        results.append(record)
    return results



def poll_hubspot(
    ctx: RunContext,
    obj_type: str,
    prop: str,
    val: Any,
    expected_stage: str | None = None,
    timeout: int = 30,
) -> dict[str, Any]:
    payload = {
        "filterGroups": [
            {"filters": [{"propertyName": prop, "operator": "EQ", "value": str(val)}]}
        ],
        "properties": ["dealstage", "createdate", "hs_lastmodifieddate"],
        "limit": 1,
    }
    for _ in range(timeout):
        results = hubspot_api(
            ctx, "POST", f"crm/v3/objects/{obj_type}/search", payload
        ).get("results", [])
        if results:
            if (
                not expected_stage
                or results[0].get("properties", {}).get("dealstage") == expected_stage
            ):
                return cast(dict[str, Any], results[0])
        time.sleep(1)
    raise AppError(f"Timed out waiting for {obj_type} ({prop}={val})")


def get_webhook_lifecycle(ctx: RunContext) -> dict[str, Any] | None:
    try:
        raw_event = wp(
            ctx,
            "option",
            "get",
            "woocommerce_webhook_disabled_event",
            "--format=json",
            check=False,
        )
        if raw_event:
            start = raw_event.find("{")
            end = raw_event.rfind("}")
            if start != -1 and end != -1:
                return json.loads(raw_event[start : end + 1])
            return json.loads(raw_event)
    except Exception:
        pass
    return None


def get_webhook_status_transitions(ctx: RunContext) -> list[dict[str, Any]]:
    """Return the webhook status transitions recorded by the mu-plugin."""
    raw = wp(
        ctx,
        "option",
        "get",
        "woocommerce_webhook_status_transitions",
        "--format=json",
        check=False,
    ).strip()
    if not raw:
        return []

    try:
        events = json.loads(raw)
    except json.JSONDecodeError:
        return []

    return events if isinstance(events, list) else []


def get_container_state(ctx: RunContext, service: str) -> dict[str, Any]:
    """Return Docker's own timestamps for a compose service container."""
    cmd = [
        "docker",
        "ps",
        "-aq",
        "--filter",
        f"label=com.docker.compose.project={ctx.namespace}",
        "--filter",
        f"label=com.docker.compose.service={service}",
    ]
    ids = subprocess.run(
        cmd, capture_output=True, text=True, env=ctx.env
    ).stdout.split()
    if not ids:
        return {}

    raw = subprocess.run(
        ["docker", "inspect", *ids], capture_output=True, text=True, env=ctx.env
    ).stdout
    try:
        containers = json.loads(raw)
    except json.JSONDecodeError:
        return {}

    current = max(containers, key=lambda item: item["State"]["StartedAt"])
    finished = [
        item["State"]["FinishedAt"]
        for item in containers
        if not item["State"]["FinishedAt"].startswith("0001-")
    ]

    return {
        "container": current.get("Name", "").lstrip("/"),
        "status": current["State"]["Status"],
        "started_at": current["State"]["StartedAt"],
        "stopped_at": max(finished) if finished else None,
    }


def collect_metadata(ctx: RunContext) -> dict[str, Any]:
    def _cmd(cmd: list[str]) -> str:
        try:
            return subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL).strip()
        except Exception:
            return "unknown"

    vm_info = get_azure_vm_metadata()
    docker_ver = _cmd(["docker", "--version"]).split()
    docker_version = docker_ver[2].rstrip(",") if len(docker_ver) > 2 else "unknown"
    is_mock = "8089" in ctx.env.get("HUBSPOT_BASE_URL", "") or "mock" in ctx.env.get("COMPOSE_PROFILES", "")

    return {
        "host": {
            "os": platform.system(),
            "os_release": platform.release(),
            "arch": platform.machine(),
            "cloud": vm_info or {"provider": "local"},
        },
        "runtime": {
            "docker": docker_version,
            "docker_compose": _cmd(["docker", "compose", "version", "--short"]),
        },
        "application": {
            "git_commit": _cmd(["git", "rev-parse", "--short", "HEAD"]),
            "python": platform.python_version(),
            "wordpress": wp(ctx, "core", "version"),
            "woocommerce": wp(ctx, "plugin", "get", "woocommerce", "--field=version"),
            "php": wp(ctx, "eval", "echo PHP_VERSION;"),
        },
        "infrastructure": {
            "mysql": wp(ctx, "db", "query", "SELECT VERSION();", "--skip-column-names"),
            "redis": "7.4.2",
        },
        "configuration": {
            "hpos_enabled": True,
            "deployment_target": "azure" if vm_info else "local",
            "active_plugins": ["woocommerce"],
        },
        "hubspot": {
            "api_version": "v3",
            "endpoint": "/crm/v3/objects/deals",
            "mode": "mock" if is_mock else "live",
            "sync_property": "woo_order_sync_key",
        },
        "reproduction": {
            "scenario": "middleware_downtime_webhook_auto_disable",
            "command": "python3 main.py",
        },
    }


def save_artifact(
    ctx: RunContext,
    reconciliation: list[dict[str, Any]],
    redis_container: dict[str, Any] | None = None,
) -> Path:
    payload = {
        "metadata": collect_metadata(ctx),
        # Docker's timestamps for the Redis container the runner stopped/started.
        "redis_container": redis_container or {},
        "webhook_lifecycle": get_webhook_lifecycle(ctx),
        # WooCommerce's own disable/reactivate transitions, with its timestamps.
        "webhook_status_transitions": get_webhook_status_transitions(ctx),
        "reconciliation": reconciliation,
    }

    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    while True:
        report_file = ARTIFACTS / f"{timestamp}-{uuid4().hex}.json"
        try:
            with report_file.open("x", encoding="utf-8") as artifact:
                json.dump(payload, artifact, indent=2)
            break
        except FileExistsError:
            continue

    print(f"\nArtifact saved: {report_file}")
    print("\n=== Artifact Content ===")
    print(json.dumps(payload, indent=2))
    return report_file
