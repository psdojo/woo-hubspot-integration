#!/usr/bin/env python3

from __future__ import annotations

import sys

from utils import (
    AppError,
    announce,
    capture_environment,
    create_context,
    docker_compose,
    publish_release,
    reconcile_orders,
    record_order,
    report_generate,
    start_services,
    upsert_webhook,
    wp,
)


def main() -> int:
    # Load run settings, then start the isolated WordPress and middleware stack.
    ctx = create_context()

    try:
        announce(1, 6, "Starting services")
        start_services(ctx)

        announce(2, 6, "Registering webhook and syncing baseline order")
        webhook_id = upsert_webhook(ctx, f"created-{ctx.namespace}", "order.created")
        orders = [record_order(ctx, webhook_id, wait_hubspot=True)]

        # Stop Redis so subsequent webhook deliveries fail and accumulate failures.
        announce(3, 6, "Simulating webhook failures")
        docker_compose(ctx, "stop", "redis")

        for attempt in range(1, 9):
            order = record_order(ctx, webhook_id, check=False)
            orders.append(order)
            print(f"    Order {attempt}/8: webhook {order['webhook_status']}", flush=True)
            # Once WooCommerce disables the webhook, record one more order with no delivery.
            if order["webhook_status"] == "disabled":
                orders.append(record_order(ctx, webhook_id, check=False))
                break

        # Restore Redis, reactivate the webhook, and record the recovery order.
        announce(4, 6, "Restoring Redis and reactivating the webhook")
        docker_compose(ctx, "up", "-d", "--wait", "redis")
        wp(ctx, "--user=1", "wc", "webhook", "update", webhook_id, "--status=active")
        orders.append(record_order(ctx, webhook_id, wait_hubspot=True))

        # Compare every WooCommerce order with its HubSpot deal and save the report.
        announce(5, 6, "Reconciling orders with HubSpot")
        reconciliation = reconcile_orders(ctx, orders)

        announce(6, 6, "Saving report and publishing artifacts")
        run_dir = report_generate(capture_environment(ctx), reconciliation)
        publish_release(
            ctx,
            [run_dir / "report.json", run_dir / "environment_logs.log"],
        )

    except Exception as exc:
        if not isinstance(exc, AppError):
            raise AppError(f"Scenario failed: {exc}") from exc
        raise
    finally:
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
