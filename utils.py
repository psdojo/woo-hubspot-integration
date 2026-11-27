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
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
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


def get_webhook_url(ctx: RunContext) -> str:
    return ctx.env["WEBHOOK_URL"]


def _azure_management_token() -> str:
    query = urlencode(
        {
            "api-version": "2018-02-01",
            "resource": "https://management.azure.com/",
        }
    )
    request = Request(
        f"http://169.254.169.254/metadata/identity/oauth2/token?{query}",
        headers={"Metadata": "true"},
    )
    try:
        with urlopen(request, timeout=5) as response:
            return json.loads(response.read().decode("utf-8"))["access_token"]
    except Exception as exc:
        raise AppError(f"Could not get an Azure managed-identity token: {exc}") from exc


def _azure_container_app_action(ctx: RunContext, action: str) -> None:
    if action not in {"start", "stop"}:
        raise AppError(f"Unsupported Azure Container App action: {action}")

    required = (
        "AZURE_SUBSCRIPTION_ID",
        "AZURE_RESOURCE_GROUP",
        "AZURE_CONTAINER_APP_NAME",
    )
    missing = [key for key in required if not ctx.env.get(key)]
    if missing:
        raise AppError(
            f"Missing Azure middleware settings: {', '.join(missing)}"
        )

    subscription = ctx.env["AZURE_SUBSCRIPTION_ID"]
    resource_group = ctx.env["AZURE_RESOURCE_GROUP"]
    app_name = ctx.env["AZURE_CONTAINER_APP_NAME"]
    url = (
        "https://management.azure.com/subscriptions/"
        f"{subscription}/resourceGroups/{resource_group}/providers/Microsoft.App/"
        f"containerApps/{app_name}/{action}?api-version=2026-01-01"
    )

    for attempt in range(12):
        request = Request(
            url,
            data=b"",
            headers={
                "Authorization": f"Bearer {_azure_management_token()}",
                "Content-Length": "0",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=60):
                return
        except HTTPError as exc:
            if exc.code != 403 or attempt == 11:
                detail = exc.read().decode("utf-8", errors="replace")
                raise AppError(
                    f"Azure Container App {action} failed ({exc.code}): {detail}"
                ) from exc
            time.sleep(5)
        except Exception as exc:
            raise AppError(f"Azure Container App {action} failed: {exc}") from exc


def _wait_for_middleware(ctx: RunContext, *, available: bool, timeout: int = 120):
    base_url = ctx.env.get("MIDDLEWARE_URL", "").rstrip("/")
    if not base_url:
        raise AppError("MIDDLEWARE_URL is required to control Azure middleware")

    health_url = f"{base_url}/health"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urlopen(health_url, timeout=3) as response:
                is_available = response.status == 200
        except (HTTPError, URLError, TimeoutError, OSError):
            is_available = False

        if is_available == available:
            return
        time.sleep(2)

    state = "healthy" if available else "unavailable"
    raise AppError(f"Azure middleware did not become {state} within {timeout}s")


def set_middleware_available(ctx: RunContext, *, available: bool) -> None:
    profiles = {
        profile.strip()
        for profile in ctx.env.get("COMPOSE_PROFILES", "").split(",")
        if profile.strip()
    }

    if "prod" in profiles:
        if not available:
            _wait_for_middleware(ctx, available=True)
        _azure_container_app_action(ctx, "start" if available else "stop")
        ctx.middleware_stopped = not available
        _wait_for_middleware(ctx, available=available)
        return

    if "local" not in profiles:
        raise AppError("COMPOSE_PROFILES must include 'local' or 'prod'")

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


def load_env_file(path):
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
    target, *args, capture_output=True, input_data=None, check=True, timeout=600, **kwargs
):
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


def wp(target, *args, check=True, **kwargs):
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




def parse_args():
    parser = argparse.ArgumentParser(
        description="Run the WooCommerce webhook delivery case study."
    )
    parser.add_argument("--env-file", default=str(ROOT / ".env"))
    return parser.parse_args()






def dispatch_webhooks(ctx: RunContext, *, check: bool = True):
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
    services = ["db", "wordpress"]
    if "local" in profiles:
        services.extend(["mock-hubspot", "redis", "middleware"])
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


def upsert_webhook(ctx, name, topic):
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





def create_order(ctx, status="processing") -> dict:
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


def hubspot_api(ctx, method, endpoint, payload=None, timeout=30):
    url = f"{ctx.env['HUBSPOT_BASE_URL'].rstrip('/')}/{endpoint.lstrip('/')}"
    headers = {
        "Authorization": f"Bearer {ctx.env['HUBSPOT_ACCESS_TOKEN']}",
        "Content-Type": "application/json",
    }
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = Request(url, data=data, headers=headers, method=method)
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8") or "{}")




def reconcile_orders(ctx: RunContext, orders: list[dict]) -> list[dict]:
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



def poll_hubspot(ctx, obj_type, prop, val, expected_stage=None, timeout=30):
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
                return results[0]
        time.sleep(1)
    raise AppError(f"Timed out waiting for {obj_type} ({prop}={val})")
