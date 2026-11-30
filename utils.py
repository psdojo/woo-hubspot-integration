#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from urllib.request import Request, urlopen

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
    middleware_stopped: bool = False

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



def get_webhook_url(ctx: RunContext) -> str:
    return ctx.env["WEBHOOK_URL"]


def set_middleware_available(ctx: RunContext, *, available: bool) -> None:
    profiles = {
        profile.strip()
        for profile in ctx.env.get("COMPOSE_PROFILES", "").split(",")
        if profile.strip()
    }

    if profiles not in ({"local"}, {"prod"}):
        raise AppError("COMPOSE_PROFILES must be exactly 'local' or 'prod'")

    if available:
        docker_compose(ctx, "up", "-d", "--wait", "middleware")
        ctx.middleware_stopped = False
    else:
        docker_compose(ctx, "stop", "middleware")
        ctx.middleware_stopped = True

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
        results.append(
            {
                **order,
                "hubspot_deal_id": deal_id,
            }
        )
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
