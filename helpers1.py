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
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
ARTIFACTS = ROOT / ".reproduction-artifacts"
WEBHOOK_URL = "http://middleware:3000/webhooks/woocommerce"
QUEUE_HOOK = "woocommerce_deliver_webhook_async"




class AppError(RuntimeError):
    pass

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


def docker_compose(target, *args, capture_output=True, input_data=None, check=True, timeout=600, **kwargs):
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
        f"WEBHOOK_URL={WEBHOOK_URL}",
        "-e",
        f"HTTP_HOST={site_url.split('://', 1)[-1].split('/', 1)[0]}",
        "wpcli",
        "wp",
        f"--url={site_url}",
        *cmd_args,
        check=check,
        timeout=120,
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
        f"--delivery_url={WEBHOOK_URL}",
        f"--secret={ctx.secret}",
        "--status=active",
        "--porcelain",
    ).strip()





def create_order(ctx, email, first_name, last_name, status="processing") -> dict:
    billing = json.dumps(
        {"email": email, "first_name": first_name, "last_name": last_name}
    )
    order_id = wp(
        ctx,
        "--user=1",
        "wc",
        "shop_order",
        "create",
        f"--status={status}",
        f"--billing={billing}",
        "--porcelain",
    ).strip()
    return {
        "order_id": order_id,
        "email": email,
        "sync_key": f"{ctx.env['HUBSPOT_SOURCE_NAMESPACE']}:{ctx.namespace}:{order_id}",
    }

def hubspot_api(ctx, method, endpoint, payload=None, timeout=30):
    url = f"{ctx.env['HUBSPOT_BASE_URL'].rstrip('/')}/{endpoint.lstrip('/')}"
    headers = {
        "Authorization": f"Bearer {ctx.env['HUBSPOT_ACCESS_TOKEN']}",
        "Content-Type": "application/json",
    }
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = Request(url, data=data, headers=headers, method=method)
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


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


@dataclass
class RunContext:
    env_file: Path
    env: dict[str, str]
    namespace: str
    secret: str


def parse_args():
    parser = argparse.ArgumentParser(
        description="Run the WooCommerce-to-HubSpot reliability case study."
    )
    parser.add_argument("--env-file", default=str(ROOT / ".env"))
    return parser.parse_args()


def create_context() -> RunContext:
    args = parse_args()
    env_file = Path(args.env_file).expanduser().resolve()
    env = {**load_env_file(env_file), **os.environ}
    namespace = f"run-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    env["HUBSPOT_RUN_NAMESPACE"] = namespace
    required = (
        "HUBSPOT_ACCESS_TOKEN",
        "HUBSPOT_BASE_URL",
        "HUBSPOT_SOURCE_NAMESPACE",
        "HUBSPOT_STAGE_PROCESSING",
        "WOOCOMMERCE_WEBHOOK_SECRET",
    )

    missing = [key for key in required if not env.get(key)]

    if missing:
        raise AppError(f"Missing required environment variables: {', '.join(missing)}")

    secret = env["WOOCOMMERCE_WEBHOOK_SECRET"]

    ctx = RunContext(env_file, env, namespace, secret)
    print(f"==> Run namespace: {namespace}")
    return ctx




def dispatch_webhooks(ctx: RunContext, *, check: bool = True):
    return wp(ctx, "action-scheduler", "run", f"--hooks={QUEUE_HOOK}", check=check)


def start_services(ctx: RunContext) -> None:
    print("==> Starting Docker services", flush=True)
    docker_compose(
        ctx,
        "--profile",
        "local",
        "up",
        "-d",
        "--wait",
        "db",
        "redis",
        "wordpress",
        "middleware",
        capture_output=False,
    )
    print("==> Running WordPress/WooCommerce setup, including HPOS", flush=True)
    docker_compose(
        ctx,
        "--profile",
        "setup",
        "run",
        "--rm",
        "wpcli",
        capture_output=False,
    )
    print("==> WordPress setup and HPOS checks completed", flush=True)


def reconcile_orders(ctx: RunContext, orders: list[dict]) -> list[dict]:
    reconciliation = []
    for order in orders:
        order_id = order["order_id"]
        woo_order_id = wp(
            ctx,
            "--user=1",
            "wc",
            "shop_order",
            "get",
            order_id,
            "--field=id",
            check=False,
        ).strip()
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
        contacts = hubspot_api(
            ctx,
            "POST",
            "crm/v3/objects/contacts/search",
            {
                "filterGroups": [
                    {
                        "filters": [
                            {
                                "propertyName": "email",
                                "operator": "EQ",
                                "value": order["email"],
                            }
                        ]
                    }
                ],
                "limit": 1,
            },
        ).get("results", [])
        reconciliation.append(
            {
                **order,
                "woo_order_id": woo_order_id,
                "hubspot_deal_id": deals[0].get("id") if deals else None,
                "hubspot_contact_id": contacts[0].get("id") if contacts else None,
            }
        )
    return reconciliation

