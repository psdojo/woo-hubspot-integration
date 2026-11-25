#!/usr/bin/env python3

from __future__ import annotations

import json
import sys
import time

from helpers1 import (
    ARTIFACTS,
    AppError,
    RunContext,
    create_context,
    create_order,
    dispatch_webhooks,
    docker_compose,
    poll_hubspot,
    reconcile_orders,
    start_services,
    upsert_webhook,
    wp,
    get_order_status,
    get_webhook_failure_count,
)


def main() -> int:
    ctx = create_context()

    try:
        print("Starting services and WordPress setup", flush=True)
        start_services(ctx)

        print("Registering webhook", flush=True)
        webhook_id = str(
            upsert_webhook(ctx, f"created-{ctx.namespace}", "order.created")
        )
        webhook_status = wp(
            ctx, "--user=1", "wc", "webhook", "get", webhook_id, "--field=status"
        ).strip()

        print("Creating baseline order and checking HubSpot sync", flush=True)
        baseline_order = create_order(
            ctx,
            f"baseline-order-{ctx.namespace}@example.com",
            "First_Name",
            "Last_Name",
        )
        dispatch_webhooks(ctx)
        baseline_order["order_status"] = get_order_status(
            ctx, baseline_order["order_id"]
        )
        baseline_order["phase"] = "baseline_order"
        baseline_order["webhook_status"] = webhook_status
        baseline_deal = poll_hubspot(
            ctx,
            "deals",
            "woo_order_sync_key",
            baseline_order["sync_key"],
            ctx.env["HUBSPOT_STAGE_PROCESSING"],
            timeout=30,
        )
        baseline_order["hubspot_deal_id_baseline"] = baseline_deal["id"]
        orders = [baseline_order]

        print("Stopping middleware and simulating outage", flush=True)
        docker_compose(ctx, "stop", "middleware")

        for attempt in range(1, 9):

            email = f"outage-{attempt}-{ctx.namespace}@example.com"
            order = create_order(ctx, email, "First_Name", "Last_Name")
            dispatch_webhooks(ctx, check=False)
            time.sleep(1)
            failure_count = get_webhook_failure_count(ctx, webhook_id)
            order_status = get_order_status(ctx, order["order_id"])
            webhook_status = wp(
                ctx, "--user=1", "wc", "webhook", "get", webhook_id, "--field=status"
            ).strip()
            orders.append(
                {
                    **order,
                    "phase": "outage",
                    "order_status": order_status,
                    "webhook_status": webhook_status,
                    "webhook_failure_count": failure_count,
                }
            )
            if webhook_status == "disabled":
                gap_order = create_order(
                    ctx,
                    f"during-outage-{ctx.namespace}@example.com",
                    "First_Name",
                    "Last_Name",
                )
                dispatch_webhooks(ctx, check=False)
                gap_order.update(
                    {
                        "phase": "outage_gap",
                        "webhook_status": webhook_status,
                        "webhook_failure_count": failure_count,
                    }
                )
                time.sleep(5)
                orders.append(gap_order)
                break

        print("Restarting middleware and reactivating webhook", flush=True)
        docker_compose(ctx, "up", "-d", "--wait", "middleware")
        wp(ctx, "--user=1", "wc", "webhook", "update", webhook_id, "--status=active")
        webhook_status = wp(
            ctx, "--user=1", "wc", "webhook", "get", webhook_id, "--field=status"
        ).strip()

        recovery_order = create_order(
            ctx, f"post-recovery-{ctx.namespace}@example.com", "First_Name", "Last_Name"
        )
        dispatch_webhooks(ctx)
        recovery_order["order_status"] = get_order_status(ctx, recovery_order["order_id"])
        recovery_order.update(
            {
                "phase": "recovery",
                "webhook_status": webhook_status,
            }
        )
        recovery_deal = poll_hubspot(
            ctx,
            "deals",
            "woo_order_sync_key",
            recovery_order["sync_key"],
            ctx.env["HUBSPOT_STAGE_PROCESSING"],
            timeout=30,
        )
        recovery_order["hubspot_deal_id_recovery"] = recovery_deal["id"]
        orders.append(recovery_order)

        print("Reconciling WooCommerce and HubSpot records", flush=True)
        reconciliation = reconcile_orders(ctx, orders)

        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        report_file = ARTIFACTS / f"reconciliation-{ctx.namespace}.json"
        report_file.write_text(json.dumps(reconciliation, indent=2), encoding="utf-8")
        print(f"\nArtifact saved: {report_file}")

    except Exception as exc:
        if not isinstance(exc, AppError):
            raise AppError(f"Scenario failed: {exc}") from exc
        raise
    finally:
        print(f"Cleaning up environment: {ctx.namespace}")
        docker_compose(ctx, "down", "--volumes", "--remove-orphans", check=False)

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AppError as exc:
        print(f"\nFAIL: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
