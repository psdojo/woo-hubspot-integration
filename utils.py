#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast
from urllib.request import Request, urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parent
ARTIFACTS = ROOT / "artifacts"


class AppError(RuntimeError):
    pass


def announce(step: int, total: int, message: str) -> None:
    """Print a progress line with the percentage of steps completed."""
    percent = int(step / total * 100)
    print(f"[{step}/{total} {percent:>3}%] {message}", flush=True)


@dataclass
class RunContext:
    env_file: Path
    env: dict[str, str]
    namespace: str
    secret: str
    steps: list[dict[str, Any]] = field(default_factory=list)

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

    return RunContext(env_file, env, namespace, secret)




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


def service_timeline(
    ctx: RunContext,
    logs: str,
    service: str = "redis",
    markers: tuple[str, str] = ("Ready to accept connections", "Received SIGTERM"),
) -> dict[str, Any]:
    """Start/stop/restart times for a service, plus the commands that caused them."""
    start_marker, stop_marker = markers
    pattern = (
        rf"^{re.escape(service)}-\d+\s+\|\s+(\S+)\s+"
        rf".*?({re.escape(start_marker)}|{re.escape(stop_marker)})"
    )
    events = [
        {"time": m.group(1), "action": "stop" if m.group(2) == stop_marker else "start"}
        for line in logs.splitlines()
        if (m := re.match(pattern, line))
    ]
    starts = [e["time"] for e in events if e["action"] == "start"]
    stops = [e["time"] for e in events if e["action"] == "stop"]
    return {
        "started_at": starts[0] if starts else None,
        "stopped_at": stops[0] if stops else None,
        "restarted_at": next((s for s in starts if stops and s > stops[0]), None),
        "events": events,
        "caused_by": [
            step
            for step in ctx.steps
            if service in step.get("argv", [])
            and {"stop", "start", "restart", "up", "down", "kill"}
            & set(step.get("argv", []))
        ],
    }


def docker_compose(
    ctx: RunContext,
    *args: Any,
    capture_output: bool = True,
    check: bool = True,
    timeout: int = 600,
) -> str:
    command = [
        "docker",
        "compose",
        "--env-file",
        str(ctx.env_file),
        "-p",
        ctx.namespace,
        *map(str, args),
    ]

    result = subprocess.run(
        command,
        cwd=ROOT,
        env=ctx.env,
        capture_output=capture_output,
        text=True,
        timeout=timeout,
    )

    ctx.steps.append({
        "time": datetime.now(timezone.utc).isoformat(),
        "argv": command,
        "rc": result.returncode,
        "stderr": (result.stderr or "").strip() if capture_output else "",
    })

    if check and result.returncode:
        output = []
        if result.stdout:
            output.append(f"stdout:\n{result.stdout.strip()}")
        if result.stderr:
            output.append(f"stderr:\n{result.stderr.strip()}")
        detail = "\n".join(output) or "(Compose returned no output)"
        raise AppError(
            f"Compose failed ({result.returncode}): "
            f"{' '.join(map(str, command))}\n{detail}"
        )

    return (result.stdout or "").strip()


def wp(ctx: RunContext, *args: Any, check: bool = True) -> str:
    site_url = ctx.env["WORDPRESS_URL"]

    return docker_compose(
        ctx,
        "run",
        "--rm",
        "-T",
        "-e",
        f"WEBHOOK_URL={ctx.env['WEBHOOK_URL']}",
        "-e",
        f"HTTP_HOST={site_url.split('://', 1)[-1].split('/', 1)[0]}",
        "wpcli",
        "wp",
        f"--url={site_url}",
        *args,
        check=check,
        timeout=120,
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the WooCommerce webhook delivery case study."
    )
    parser.add_argument("--env-file", default=str(ROOT / ".env"))
    return parser.parse_args()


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
    print(f"Starting services: {', '.join(services)}", flush=True)
    docker_compose(ctx, "up", "-d", "--wait", *services)
    print("Initializing WordPress and WooCommerce...", flush=True)
    docker_compose(ctx, "run", "--rm", "wpcli")
    print("Services ready.", flush=True)


def record_order(
    ctx: RunContext,
    webhook_id: str,
    *,
    check: bool = True,
    wait_hubspot: bool = False,
) -> dict[str, Any]:
    """Create an order, dispatch webhooks, and capture its webhook status."""
    order_id = wp(
        ctx,
        "--user=1",
        "wc",
        "shop_order",
        "create",
        "--status=processing",
        "--porcelain",
    ).strip()
    sync_key = f"{ctx.env['HUBSPOT_SOURCE_NAMESPACE']}:{ctx.namespace}:{order_id}"
    wp(ctx, "action-scheduler", "run", f"--hooks={ctx.env['QUEUE_HOOK']}", check=check)
    if wait_hubspot:
        poll_hubspot(ctx, "deals", "woo_order_sync_key", sync_key)
    return {
        "sync_key": sync_key,
        "webhook_status": wp(
            ctx, "--user=1", "wc", "webhook", "get", webhook_id, "--field=status"
        ).strip(),
    }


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


def hubspot_api(
    ctx: RunContext,
    method: str,
    endpoint: str,
    payload: dict[str, Any] | list[Any] | None = None,
) -> dict[str, Any]:
    url = f"{ctx.env['HUBSPOT_BASE_URL'].rstrip('/')}/{endpoint.lstrip('/')}"
    headers = {
        "Authorization": f"Bearer {ctx.env['HUBSPOT_ACCESS_TOKEN']}",
        "Content-Type": "application/json",
    }
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = Request(url, data=data, headers=headers, method=method)
    with urlopen(request, timeout=30) as response:
        body = response.read().decode("utf-8")
        return cast(dict[str, Any], json.loads(body or "{}"))


def reconcile_orders(
    ctx: RunContext, orders: list[dict[str, Any]]
) -> list[dict[str, Any]]:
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
                "properties": ["createdate", "hs_lastmodifieddate", "dealstage"],
                "limit": 1,
            },
        ).get("results", [])
        deal = deals[0] if deals else {}
        properties = deal.get("properties") or {}
        # Webhook delivery data stays in wordpress.options; the key lives in sync_key.
        record = {
            key: value for key, value in order.items() if key != "webhook_status"
        }
        record["hubspot_deal_id"] = deal.get("id")
        record["hubspot_deal_created_at"] = properties.get("createdate") or None
        record["hubspot_deal_updated_at"] = (
            properties.get("hs_lastmodifieddate") or None
        )
        record["hubspot_deal_stage"] = properties.get("dealstage")
        results.append(record)
    return results


def poll_hubspot(
    ctx: RunContext,
    obj_type: str,
    prop: str,
    val: Any,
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
            return cast(dict[str, Any], results[0])
        time.sleep(1)
    raise AppError(f"Timed out waiting for {obj_type} ({prop}={val})")


@dataclass(frozen=True)
class CmdResult:
    """Outcome of a best-effort diagnostic command."""

    out: str = ""
    error: str | None = None

    def __bool__(self) -> bool:
        return self.error is None


def _cmd(
    args: list[str], env: Mapping[str, str], stdin: str | None = None
) -> CmdResult:
    """Run a diagnostic command from the repo root without raising on failure."""
    try:
        r = subprocess.run(
            args,
            cwd=ROOT,
            input=stdin,
            capture_output=True,
            text=True,
            env=env,
            timeout=180,
        )
    except Exception as exc:  # noqa: BLE001 - never fail artifact collection
        return CmdResult(error=f"ERR: {exc}")
    if r.returncode == 0:
        return CmdResult(out=r.stdout.strip())
    return CmdResult(error=f"ERR({r.returncode}): {r.stderr.strip()}")


def capture_environment(ctx: RunContext) -> dict[str, Any]:
    """Capture filtered environment diagnostics, service timeline, and logs."""
    compose = [
        "docker",
        "compose",
        "--env-file",
        str(ctx.env_file),
        "-p",
        str(ctx.namespace),
    ]
    site = ctx.env["WORDPRESS_URL"]
    host = site.split("://", 1)[-1].split("/", 1)[0]
    php = (
        'ini_set("memory_limit","256M");'
        'global $wpdb; echo wp_json_encode(['
        '"wordpress"=>get_bloginfo("version"),"php"=>PHP_VERSION,'
        '"woocommerce"=>defined("WC_VERSION")?WC_VERSION:null,'
        '"mysql"=>$wpdb?$wpdb->db_version():null,'
        '"active_plugins"=>get_option("active_plugins"),'
        '"options"=>['
        '"webhook_delivery_events"=>get_option("woocommerce_webhook_delivery_events"),'
        '"webhook_status_transitions"=>get_option('
        '"woocommerce_webhook_status_transitions"),'
        ']]);'
    )

    wp_raw = _cmd([
        *compose, "run", "--rm", "-T",
        "-e", f"WEBHOOK_URL={ctx.env['WEBHOOK_URL']}", "-e", f"HTTP_HOST={host}",
        "wpcli", "wp", f"--url={site}", "eval", php,
    ], ctx.env)
    if wp_raw:
        try:
            wp_info = json.loads(wp_raw.out)
        except json.JSONDecodeError:
            wp_info = {"error": wp_raw.out}
    else:
        wp_info = {"error": wp_raw.error}

    redis_raw = _cmd(
        [*compose, "exec", "-T", "redis", "redis-cli"],
        ctx.env,
        stdin="DBSIZE\nLLEN rq:queue:hubspot-order-sync\n",
    )
    redis_lines = redis_raw.out.splitlines()

    ps_raw = _cmd([*compose, "ps", "--format", "json"], ctx.env)
    docker_ps: Any
    if ps_raw:
        try:
            docker_ps = [
                {
                    k: e[k]
                    for k in (
                        "Service",
                        "Name",
                        "State",
                        "Status",
                        "Health",
                        "ExitCode",
                    )
                    if k in e
                }
                for line in ps_raw.out.splitlines()
                if line.strip()
                for e in [json.loads(line)]
            ]
        except json.JSONDecodeError:
            docker_ps = ps_raw.out
    else:
        docker_ps = ps_raw.error

    logs_raw = _cmd(
        [*compose, "logs", "-t", "--no-color", "redis", "middleware"],
        ctx.env,
    )
    logs = logs_raw.out or logs_raw.error or ""

    is_mock = (
        "8089" in ctx.env.get("HUBSPOT_BASE_URL", "")
        or "mock" in ctx.env.get("COMPOSE_PROFILES", "")
    )

    return {
        "env": {
            "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
            "python": platform.python_version(),
            "git_commit": _cmd(["git", "rev-parse", "--short", "HEAD"], ctx.env).out
            or None,
            "hubspot_mode": "mock" if is_mock else "live",
        },
        "wordpress": wp_info,
        "redis": (
            {"dbsize": redis_lines[0], "queue_len": redis_lines[1]}
            if redis_raw and len(redis_lines) == 2
            else redis_raw.error or redis_raw.out
        ),
        "docker_ps": docker_ps,
        "service_timeline": service_timeline(ctx, logs),
        "environment_logs": logs,
    }


def publish_release(ctx: RunContext, artifact_paths: list[Path]) -> None:
    """Publish the run artifacts as a GitHub release when gh is available."""
    if ctx.env.get("PUBLISH_RELEASE", "1") != "1":
        print("Skipping GitHub release (PUBLISH_RELEASE is not 1).", flush=True)
        return

    try:
        auth = subprocess.run(
            ["gh", "auth", "status"], capture_output=True, text=True
        )
    except FileNotFoundError:
        print("Skipping GitHub release: gh is not installed.", flush=True)
        return

    if auth.returncode:
        print("Skipping GitHub release: gh is not authenticated.", flush=True)
        return

    tag = f"run-{ctx.namespace}"
    subprocess.run(
        [
            "gh",
            "release",
            "create",
            tag,
            *map(str, artifact_paths),
            "--title",
            f"Test Run {ctx.namespace}",
            "--notes",
            "Automated integration test artifacts.",
        ],
        cwd=ROOT,
        env=ctx.env,
        check=True,
    )


def report_generate(data: dict[str, Any], reconciliation: list[dict[str, Any]]) -> Path:
    """Write structured report.json and environment_logs.log from collected data."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    run_dir = ARTIFACTS / f"{ts}-{uuid4().hex}"
    run_dir.mkdir(parents=True, exist_ok=True)

    report = {
        "env": data.get("env"),
        "wordpress": data.get("wordpress"),
        "redis": data.get("redis"),
        "docker_ps": data.get("docker_ps"),
        "service_timeline": data.get("service_timeline"),
        "reconciliation": reconciliation,
    }

    (run_dir / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (run_dir / "environment_logs.log").write_text(
        data.get("environment_logs", ""), encoding="utf-8"
    )
    print(f"\nArtifacts saved: {run_dir}")
    return run_dir
