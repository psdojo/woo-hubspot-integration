#!/usr/bin/env python3

from __future__ import annotations

import sys

from utils import (
    AppError,
    create_context,
    create_order,
    dispatch_webhooks,
    docker_compose,
    get_container_state,
    get_order_status,
    get_webhook_delivery_response,
    get_webhook_failure_count,
    poll_hubspot,
    reconcile_orders,
    save_artifact,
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
                "webhook_response": get_webhook_delivery_response(
                    ctx, webhook_id, order["order_id"]
                ),
            }
        )
        orders.append(order)

        # Stop Redis so subsequent webhook deliveries fail and accumulate failures.
        docker_compose(ctx, "stop", "redis")
        # Read Docker's own stop time now: FinishedAt is reset on restart.
        redis_container = get_container_state(ctx, "redis")

        for attempt in range(1, 9):
            order = create_order(ctx)
            order["order_status"] = get_order_status(ctx, order["order_id"])
            dispatch_webhooks(ctx, check=False)
            order["webhook_failure_count"] = get_webhook_failure_count(ctx, webhook_id)
            order["webhook_response"] = get_webhook_delivery_response(
                ctx, webhook_id, order["order_id"]
            )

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
                gap_order["webhook_response"] = get_webhook_delivery_response(
                    ctx, webhook_id, gap_order["order_id"]
                )
                orders.append(gap_order)
                break

        # Restore Redis, reactivate the webhook, and record the recovery order.
        docker_compose(ctx, "up", "-d", "--wait", "redis")
        restarted = get_container_state(ctx, "redis")
        redis_container["started_at"] = restarted.get("started_at")
        redis_container["status"] = restarted.get("status")

        wp(ctx, "--user=1", "wc", "webhook", "update", webhook_id, "--status=active")

        order = create_order(ctx)
        dispatch_webhooks(ctx)
        poll_hubspot(ctx, "deals", "woo_order_sync_key", order["sync_key"])
        order["webhook_status"] = wp(
            ctx, "--user=1", "wc", "webhook", "get", webhook_id, "--field=status"
        ).strip()
        order["order_status"] = get_order_status(ctx, order["order_id"])
        order["webhook_failure_count"] = get_webhook_failure_count(ctx, webhook_id)
        order["webhook_response"] = get_webhook_delivery_response(
            ctx, webhook_id, order["order_id"]
        )
        orders.append(order)

        # Compare every WooCommerce order with its HubSpot deal and save the report.
        reconciliation = reconcile_orders(ctx, orders)

        save_artifact(ctx, reconciliation, redis_container)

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
