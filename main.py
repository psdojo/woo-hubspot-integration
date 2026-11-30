#!/usr/bin/env python3

from __future__ import annotations

import json
import platform
import sys
import time
from datetime import datetime, timezone
from uuid import uuid4

from utils import (
    ARTIFACTS,
    AppError,
    create_context,
    create_order,
    dispatch_webhooks,
    docker_compose,
    get_azure_vm_metadata,
    get_order_status,
    get_webhook_failure_count,
    poll_hubspot,
    reconcile_orders,
    set_middleware_available,
    start_services,
    upsert_webhook,
    wp,
)


def main() -> int:
    # Load run settings, then start the isolated WordPress and middleware stack.

    ctx = create_context()

    try:
        start_services(ctx)

        # Register an order-created webhook
        webhook_id = upsert_webhook(ctx, f"created-{ctx.namespace}", "order.created")
        orders = []

        # Record a healthy baseline order.
        order = create_order(ctx)
        dispatch_webhooks(ctx)
        # Continue only after HubSpot confirms the deal exists.
        poll_hubspot(ctx, "deals", "woo_order_sync_key", order["sync_key"])
        order.update(
            {
                "order_status": get_order_status(ctx, order["order_id"]),
                "webhook_status": wp(
                    ctx,
                    "--user=1",
                    "wc",
                    "webhook",
                    "get",
                    webhook_id,
                    "--field=status",
                ).strip(),
                "webhook_failure_count": get_webhook_failure_count(ctx, webhook_id),
            }
        )
        orders.append(order)

        # Stop middleware so subsequent webhook deliveries fail and accumulate failures.
        set_middleware_available(ctx, available=False)

        for attempt in range(1, 9):
            order = create_order(ctx)
            order["order_status"] = get_order_status(ctx, order["order_id"])
            dispatch_webhooks(ctx, check=False)
            order["webhook_failure_count"] = get_webhook_failure_count(ctx, webhook_id)

            order["webhook_status"] = wp(
                ctx, "--user=1", "wc", "webhook", "get", webhook_id, "--field=status"
            ).strip()

            orders.append(order)

            # Once WooCommerce disables the webhook, record one more order with no delivery.
            if order["webhook_status"] == "disabled":
                gap_order = create_order(ctx)
                dispatch_webhooks(ctx, check=False)
                gap_order["order_status"] = get_order_status(ctx, gap_order["order_id"])
                gap_order["webhook_status"] = wp(
                    ctx,
                    "--user=1",
                    "wc",
                    "webhook",
                    "get",
                    webhook_id,
                    "--field=status",
                ).strip()
                gap_order["webhook_failure_count"] = get_webhook_failure_count(
                    ctx, webhook_id
                )
                orders.append(gap_order)
                break

        # Restore middleware, reactivate the webhook, and record the recovery order.
        set_middleware_available(ctx, available=True)

        wp(ctx, "--user=1", "wc", "webhook", "update", webhook_id, "--status=active")

        order = create_order(ctx)
        dispatch_webhooks(ctx)
        poll_hubspot(ctx, "deals", "woo_order_sync_key", order["sync_key"])
        order["webhook_status"] = wp(
            ctx, "--user=1", "wc", "webhook", "get", webhook_id, "--field=status"
        ).strip()
        order["order_status"] = get_order_status(ctx, order["order_id"])
        order["webhook_failure_count"] = get_webhook_failure_count(ctx, webhook_id)
        orders.append(order)

        # Compare every WooCommerce order with its HubSpot deal and save the report.
        reconciliation = reconcile_orders(ctx, orders)

        vm_info = get_azure_vm_metadata()
        if vm_info:
            print(
                f"Verified Azure VM: vmId={vm_info.get('vmId')}, size={vm_info.get('vmSize')}"
            )

        payload = {
            "metadata": vm_info,
            "reconciliation": reconciliation,
        }

        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        # Use exclusive creation and retry on a name collision to avoid overwriting reports.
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


    except Exception as exc:
        if not isinstance(exc, AppError):
            raise AppError(f"Scenario failed: {exc}") from exc
        raise
    finally:
        if ctx.middleware_stopped:
            try:
                set_middleware_available(ctx, available=True)
            except Exception as exc:
                print(f"WARNING: Could not restore middleware: {exc}", file=sys.stderr)
        # Always tear down this run's Docker resources.
        print(f"Cleaning up environment: {ctx.namespace}")
        docker_compose(ctx, "down", "--volumes", "--remove-orphans", check=False)

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AppError as exc:
        print(f"\nFAIL: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
