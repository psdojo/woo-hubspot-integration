#!/usr/bin/env python3

from __future__ import annotations

import argparse
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import helpers1
from helpers1 import (QUEUE_HOOK, ROOT, AppError, docker_compose, hubspot_api,
                      load_env_file, poll_hubspot, upsert_webhook, wp)


@dataclass
class RunContext:
    env_file: Path
    env: dict[str, str]
    namespace: str
    secret: str
    webhook_id: str | None = None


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

def create_order(ctx: RunContext, email: str, first: str, last: str) -> dict:
    order_id = str(helpers1.create_order(ctx, email, first, last))
    return {
        "order_id": order_id,
        "email": email,
        "sync_key": f"{ctx.env['HUBSPOT_SOURCE_NAMESPACE']}:{ctx.namespace}:{order_id}",
    }


def dispatch_webhooks(ctx: RunContext, *, check: bool = True):
    return wp(ctx, "action-scheduler", "run", f"--hooks={QUEUE_HOOK}", check=check)



def start_services(ctx: RunContext) -> list[str]:
    return [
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
        ),
        docker_compose(ctx, "--profile", "setup", "run", "--rm", "wpcli"),
        wp(ctx, "core", "is-installed"),
        wp(ctx, "plugin", "is-installed", "woocommerce"),
        wp(ctx, "plugin", "is-active", "woocommerce"),
    ]


def simulate_outage(ctx: RunContext, webhook_id: str) -> list[dict]:
    docker_compose(ctx, "stop", "middleware")

    orders = []
    for attempt in range(1, 9):
        status = wp(
            ctx, "--user=1", "wc", "webhook", "get", webhook_id, "--field=status"
        ).strip()
        if status == "disabled":
            break

        email = f"outage-{attempt}-{ctx.namespace}@example.com"
        order = create_order(ctx, email, "Outage", "Trigger")
        dispatch_webhooks(ctx, check=False)
        orders.append({
            **order,
            "phase": "outage_trigger",
            "expected_hubspot": False,
        })
        # Allow Action Scheduler/WooCommerce to persist the failed delivery result.
        time.sleep(1)

    return orders


def restore_integration(ctx: RunContext, webhook_id: str) -> None:
    docker_compose(ctx, "up", "-d", "--wait", "middleware")
    wp(ctx, "--user=1", "wc", "webhook", "update", webhook_id, "--status=active")


def reconcile_orders(ctx: RunContext, orders: list[dict]) -> list[dict]:
    reconciled_orders = []
    for order in orders:
        order_id = order["order_id"]
        woo_order_id = wp(
            ctx, "--user=1", "wc", "shop_order", "get", order_id, "--field=id", check=False
        ).strip()
        deals = hubspot_api(
            ctx,
            "POST",
            "crm/v3/objects/deals/search",
            {
                "filterGroups": [
                    {"filters": [
                        {"propertyName": "woo_order_sync_key", "operator": "EQ", "value": order["sync_key"]}
                    ]}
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
                    {"filters": [{"propertyName": "email", "operator": "EQ", "value": order["email"]}]}
                ],
                "limit": 1,
            },
        ).get("results", [])
        deal_id = deals[0].get("id") if deals else None
        contact_id = contacts[0].get("id") if contacts else None

        reconciled_orders.append({
            **order,
            "woo_found": woo_order_id == order_id,
            "deal_found": bool(deals),
            "contact_found": bool(contacts),
            "deal_id": deal_id,
            "contact_id": contact_id,
        })

    return reconciled_orders


def main() -> int:
    ctx = create_context()
    try:
        for output in start_services(ctx):
            if output:
                print(output)
        database_result = wp(
            ctx, "db", "query", "--batch", "--skip-column-names", "SELECT 1"
        ).strip()
        print(database_result)
        if database_result != "1":
            raise AppError(f"Expected database query to return '1', got {database_result!r}")
    except Exception as exc:
        raise AppError(f"Service startup and checks failed: {exc}") from exc

    try:
        ctx.webhook_id = str(upsert_webhook(ctx, f"created-{ctx.namespace}", "order.created"))
        status = wp(
            ctx, "--user=1", "wc", "webhook", "get", webhook_id, "--field=status"
        ).strip()
        if status != "active":
            raise AppError(f"Expected new webhook to be active, got {status!r}")
    except Exception as exc:
        raise AppError(f"Webhook setup failed: {exc}") from exc

    try:
        baseline_order = create_order(
            ctx, f"happy-path-{ctx.namespace}@example.com", "Happy", "Path"
        )
        dispatch_webhooks(ctx)
        baseline_order["phase"] = "baseline_order"
        baseline_order["expected_hubspot"] = True
        baseline_order["order_status"] = wp(
            ctx, "--user=1", "wc", "shop_order", "get", baseline_order["order_id"], "--field=status"
        ).strip()
        if baseline_order["order_status"] != "processing":
            raise AppError(
                f"Expected order {baseline_order['order_id']} to be processing, "
                f"got {baseline_order['order_status']!r}"
            )
        deal = poll_hubspot(
            ctx, "deals", "woo_order_sync_key", baseline_order["sync_key"], ctx.env["HUBSPOT_STAGE_PROCESSING"]
        )
        contact = poll_hubspot(ctx, "contacts", "email", baseline_order["email"])
    except Exception as exc:
        raise AppError(f"Baseline phase failed: {exc}") from exc

    orders = [baseline_order]

    try:
        orders.extend(simulate_outage(ctx, webhook_id))
        outage_status = wp(ctx, "--user=1", "wc", "webhook", "get", webhook_id, "--field=status").strip()
        failure_count = int(
            wp(
                ctx,
                "db",
                "query",
                "--skip-column-names",
                "--silent",
                f"SELECT failure_count FROM wp_wc_webhooks WHERE webhook_id={int(webhook_id)};",
            ).strip()
            or "0"
        )
        if outage_status != "disabled" or failure_count < 5:
            raise AppError(
                "Expected a disabled webhook with at least 5 failures; "
                f"got status={outage_status!r}, failure_count={failure_count}"
            )
    except Exception as exc:
        raise AppError(f"Middleware outage phase failed: {exc}") from exc

    try:
        status = wp(
            ctx, "--user=1", "wc", "webhook", "get", webhook_id, "--field=status"
        ).strip()
        if status != "disabled":
            raise AppError(f"Cannot create the outage gap: webhook status is {status!r}, not 'disabled'")
        gap_order = create_order(
            ctx, f"during-outage-{ctx.namespace}@example.com", "During", "Outage"
        )
        dispatch_webhooks(ctx, check=False)
        gap_order.update({"phase": "outage_gap", "expected_hubspot": False, "webhook_status": status})
        time.sleep(5)
        gap_deals = hubspot_api(
            ctx,
            "POST",
            "crm/v3/objects/deals/search",
            {
                "filterGroups": [
                    {"filters": [
                        {"propertyName": "woo_order_sync_key", "operator": "EQ", "value": gap_order["sync_key"]}
                    ]}
                ],
                "limit": 1,
            },
        ).get("results", [])
        gap_contacts = hubspot_api(
            ctx,
            "POST",
            "crm/v3/objects/contacts/search",
            {
                "filterGroups": [
                    {"filters": [{"propertyName": "email", "operator": "EQ", "value": gap_order["email"]}]}
                ],
                "limit": 1,
            },
        ).get("results", [])
        if gap_deals or gap_contacts:
            raise AppError(
                f"Outage order {gap_order['order_id']} unexpectedly reached HubSpot "
                f"(deals={len(gap_deals)}, contacts={len(gap_contacts)})"
            )
        gap_order.update({"deal_id": None, "contact_id": None})
        orders.append(gap_order)
    except Exception as exc:
        raise AppError(f"Outage gap phase failed: {exc}") from exc

    try:
        restore_integration(ctx, webhook_id)
        status = wp(
            ctx, "--user=1", "wc", "webhook", "get", webhook_id, "--field=status"
        ).strip()
        if status != "active":
            raise AppError(f"Expected webhook to reactivate, got {status!r}")
        recovery = create_order(
            ctx, f"post-recovery-{ctx.namespace}@example.com", "Post", "Recovery"
        )
        dispatch_webhooks(ctx)
        recovery.update({"phase": "recovery", "expected_hubspot": True, "webhook_status": status})
        deal = poll_hubspot(
            ctx, "deals", "woo_order_sync_key", recovery["sync_key"], ctx.env["HUBSPOT_STAGE_PROCESSING"]
        )
        contact = poll_hubspot(ctx, "contacts", "email", recovery["email"])
        recovery.update({
            "deal_id": deal["id"],
            "deal_stage": deal["properties"]["dealstage"],
            "contact_id": contact["id"],
        })
        orders.append(recovery)
    except Exception as exc:
        raise AppError(f"Recovery phase failed: {exc}") from exc

    try:
        reconciliation = reconcile_orders(ctx, orders)
        final_status = wp(ctx, "--user=1", "wc", "webhook", "get", webhook_id, "--field=status").strip()
    except Exception as exc:
        raise AppError(f"Reconciliation reads failed: {exc}") from exc

    mismatches = []
    for order in reconciliation:
        expected = order["expected_hubspot"]
        passed = (
            order["woo_found"]
            and order["deal_found"] == expected
            and order["contact_found"] == expected
        )
        print(
            f"{'PASS' if passed else 'DIFF'} {order['phase']} order #{order['order_id']}: "
            f"Woo={'found' if order['woo_found'] else 'missing'}, "
            f"Deal={order['deal_id'] or 'absent'}, Contact={order['contact_id'] or 'absent'}"
        )
        if not passed:
            mismatches.append(order["order_id"])
    if final_status != "active":
        mismatches.append(f"webhook {webhook_id} status={final_status}")
    if mismatches:
        raise AppError(f"Reconciliation found mismatches: {', '.join(mismatches)}")

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AppError as exc:
        print(f"\nFAIL: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

