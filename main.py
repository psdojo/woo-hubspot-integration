#!/usr/bin/env python3

from __future__ import annotations

import sys

from utils import (
    AppError,
    capture_environment,
    create_context,
    docker_compose,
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
        start_services(ctx)
        docker_compose(ctx, "ps", capture_output=False)

        webhook_id = upsert_webhook(ctx, f"created-{ctx.namespace}", "order.created")
        orders = [record_order(ctx, webhook_id, wait_hubspot=True)]

        # Stop Redis so subsequent webhook deliveries fail and accumulate failures.
        docker_compose(ctx, "stop", "redis")

        for _ in range(1, 9):
            order = record_order(ctx, webhook_id, check=False)
            orders.append(order)
            # Once WooCommerce disables the webhook, record one more order with no delivery.
            if order["webhook_status"] == "disabled":
                orders.append(record_order(ctx, webhook_id, check=False))
                break

        docker_compose(ctx, "ps", capture_output=False)

        # Restore Redis, reactivate the webhook, and record the recovery order.
        docker_compose(ctx, "up", "-d", "--wait", "redis")
        wp(ctx, "--user=1", "wc", "webhook", "update", webhook_id, "--status=active")
        orders.append(record_order(ctx, webhook_id, wait_hubspot=True))

        docker_compose(ctx, "ps", capture_output=False)

        # Compare every WooCommerce order with its HubSpot deal and save the report.
        reconciliation = reconcile_orders(ctx, orders)
        report_generate(capture_environment(ctx), reconciliation)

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
