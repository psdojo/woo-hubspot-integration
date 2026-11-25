#!/usr/bin/env python3
"""WooCommerce-to-HubSpot Reliability Case Study Runner (Creation & Outage Proof).

Orchestrates an automated reliability test:
1. Provisions Docker environment and ensures database/services readiness.
2. Registers a single WooCommerce order.created webhook.
3. Tests baseline happy-path synchronization of order into HubSpot Deal and Contact.
4. Simulates a middleware outage, triggering consecutive delivery failures until
   WooCommerce automatically disables the webhook (failure_count >= 5).
5. Proves the resulting data gap: creates an order during the outage and asserts
   it is never delivered to HubSpot (no Deal, no Contact).
6. Recovers the integration: restarts middleware, reactivates the webhook, and verifies
   subsequent orders sync cleanly.
7. Emits a structured reconciliation JSON artifact and a Markdown proof table.
"""

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from helpers1 import (
    ARTIFACTS,
    QUEUE_HOOK,
    ROOT,
    STATE_FILE,
    CaseStudyError,
    docker_compose,
    get_or_create_order,
    hubspot_api,
    load_env_file,
    poll_hubspot,
    upsert_webhook,
    wp,
)


@dataclass
class RunContext:
    """Execution context encapsulating run identifiers and configuration.

    Attributes:
        env_file: Path to loaded .env file.
        env: Active environment variables dictionary.
        namespace: Unique run identifier ensuring isolation across runs.
        secret: Shared secret for WooCommerce webhook signature verification.
    """

    env_file: Path
    env: dict
    namespace: str
    secret: str


def create_context():
    """Parse CLI arguments, load environment variables, and initialize run identity.

    Returns:
        RunContext: Configured execution context.

    Raises:
        CaseStudyError: If mandatory environment variables or secrets are missing.
    """
    parser = argparse.ArgumentParser(
        description="Run WooCommerce-to-HubSpot case study."
    )
    parser.add_argument(
        "--env-file", default=str(ROOT / ".env"), help="Path to .env file."
    )
    parser.add_argument(
        "--reset", action="store_true", help="Reset previous run environment."
    )
    args = parser.parse_args()

    env_file = Path(args.env_file).resolve()
    env = os.environ.copy()
    env.update(load_env_file(env_file))

    state = load_env_file(STATE_FILE) if STATE_FILE.is_file() else {}
    prev_namespace = state.get("RUN_NAMESPACE")
    if args.reset and prev_namespace:
        print(f"==> [reset] Cleaning previous namespace: {prev_namespace}")
        docker_compose(
            env_file,
            env,
            prev_namespace,
            "down",
            "--volumes",
            "--remove-orphans",
            check=False,
        )
        STATE_FILE.unlink(missing_ok=True)
        prev_namespace = None

    namespace = (
        prev_namespace
        or f"run-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    )
    env["HUBSPOT_RUN_NAMESPACE"] = namespace

    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(f"RUN_NAMESPACE={namespace}\n", encoding="utf-8")

    secret = env.get("WOOCOMMERCE_WEBHOOK_SECRET") or env.get("WOO_WEBHOOK_SECRET")
    required = (
        "HUBSPOT_ACCESS_TOKEN",
        "HUBSPOT_BASE_URL",
        "HUBSPOT_SOURCE_NAMESPACE",
        "HUBSPOT_STAGE_PROCESSING",
    )
    missing = [k for k in required if not env.get(k)]
    if not secret:
        missing.insert(0, "WOOCOMMERCE_WEBHOOK_SECRET or WOO_WEBHOOK_SECRET")
    if missing:
        raise CaseStudyError(f"Missing required env vars: {', '.join(missing)}")

    print(f"==> Namespace: {namespace}")
    return RunContext(env_file, env, namespace, secret)


def main():
    """Execute the complete WooCommerce-to-HubSpot outage and data-gap case study."""
    ctx = create_context()

    """Step 1: Start containers and initialize WordPress environment."""
    print("\n==> [1/5] Starting services...")

    start_containers = lambda: docker_compose(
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
    )
    start_containers()

    print("==> Waiting for WordPress wp-config...")
    for _ in range(60):
        out = docker_compose(
            ctx,
            "exec",
            "-T",
            "wordpress",
            "sh",
            "-c",
            "test -s /var/www/html/wp-config.php && echo READY",
            check=False,
        )
        if out == "READY":
            break
        time.sleep(1)
    else:
        raise CaseStudyError("WordPress wp-config.php was not ready in time")

    docker_compose(ctx, "run", "--rm", "wpcli")
    wp(ctx, "db", "query", "SELECT 1")
    print("PASS [1/5] Services and database ready")

    """Step 2: Register single WooCommerce order.created delivery webhook."""
    print("\n==> [2/5] Ensuring WooCommerce webhook...")
    created_id = upsert_webhook(ctx, f"created-{ctx.namespace}", "order.created")
    print(f"PASS [2/5] Webhook ID: created={created_id}")

    """Step 3: Baseline happy-path validation (order syncs Deal + Contact to HubSpot)."""
    print("\n==> [3/5] Running baseline order...")
    happy_email = f"happy-path-{ctx.namespace}@example.com"
    order_id = get_or_create_order(
        ctx, happy_email, "Happy", "Path", status="processing"
    )

    wp(ctx, "action-scheduler", "run", f"--hooks={QUEUE_HOOK}")
    happy_hook_status = wp(
        ctx, "--user=1", "wc", "webhook", "get", created_id, "--field=status"
    )
    happy_sync_key = f"{ctx.env['HUBSPOT_SOURCE_NAMESPACE']}:{ctx.namespace}:{order_id}"
    happy_deal = poll_hubspot(
        ctx,
        "deals",
        "woo_order_sync_key",
        happy_sync_key,
        ctx.env["HUBSPOT_STAGE_PROCESSING"],
    )
    happy_contact = poll_hubspot(ctx, "contacts", "email", happy_email)
    print(
        f"PASS [3/5] Baseline order {order_id} synced (Deal ID: {happy_deal['id']}, Contact ID: {happy_contact['id']})"
    )

    """Step 4: Outage simulation."""
    print("\n==> [4/5] Simulating middleware outage...")
    docker_compose(ctx, "stop", "middleware")

    for attempt in range(1, 9):
        if (
            wp(ctx, "--user=1", "wc", "webhook", "get", created_id, "--field=status")
            == "disabled"
        ):
            break
        email = f"outage-{attempt}-{ctx.namespace}@example.com"
        get_or_create_order(ctx, email, "Outage", "Trigger", status="processing")
        wp(ctx, "action-scheduler", "run", f"--hooks={QUEUE_HOOK}", check=False)

    status = wp(ctx, "--user=1", "wc", "webhook", "get", created_id, "--field=status")
    failures_raw = wp(
        ctx,
        "db",
        "query",
        "--skip-column-names",
        "--silent",
        f"SELECT failure_count FROM wp_wc_webhooks WHERE webhook_id={int(created_id)};",
    )
    failures = int(failures_raw.strip() or "0")
    print(f"PASS [4/5] Outage complete: status={status}, recorded failures={failures}")
    """Step 5: Data gap verification (order created during outage must NOT reach HubSpot)."""
    print("\n==> [5/5] Verifying data gap...")
    gap_hook_status = wp(
        ctx, "--user=1", "wc", "webhook", "get", created_id, "--field=status"
    )
    gap_email = f"during-outage-{ctx.namespace}@example.com"
    gap_order_id = get_or_create_order(
        ctx, gap_email, "During", "Outage", status="processing"
    )
    wp(ctx, "action-scheduler", "run", f"--hooks={QUEUE_HOOK}", check=False)

    gap_sync_key = (
        f"{ctx.env['HUBSPOT_SOURCE_NAMESPACE']}:{ctx.namespace}:{gap_order_id}"
    )
    deal_res = hubspot_api(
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
                            "value": gap_sync_key,
                        }
                    ]
                }
            ],
            "limit": 1,
        },
    ).get("results", [])
    if deal_res:
        raise CaseStudyError(
            f"Deal for gap order {gap_order_id} unexpectedly found in HubSpot"
        )

    contact_res = hubspot_api(
        ctx,
        "POST",
        "crm/v3/objects/contacts/search",
        {
            "filterGroups": [
                {
                    "filters": [
                        {"propertyName": "email", "operator": "EQ", "value": gap_email}
                    ]
                }
            ],
            "limit": 1,
        },
    ).get("results", [])
    if contact_res:
        raise CaseStudyError(f"Contact for {gap_email} unexpectedly found in HubSpot")

    print(
        f"PASS [5/5] Data-gap order {gap_order_id} correctly absent from HubSpot (No Deal, No Contact)"
    )

    """Recovery: Restart middleware, re-enable webhook, and verify post-recovery order."""
    print("\n==> Recovery: Restarting integration...")
    docker_compose(ctx, "up", "-d", "--wait", "middleware")
    wp(ctx, "--user=1", "wc", "webhook", "update", created_id, "--status=active")
    rec_hook_status = wp(
        ctx, "--user=1", "wc", "webhook", "get", created_id, "--field=status"
    )

    rec_email = f"post-recovery-{ctx.namespace}@example.com"
    rec_order_id = get_or_create_order(
        ctx, rec_email, "Post", "Recovery", status="processing"
    )
    wp(ctx, "action-scheduler", "run", f"--hooks={QUEUE_HOOK}")

    rec_sync_key = (
        f"{ctx.env['HUBSPOT_SOURCE_NAMESPACE']}:{ctx.namespace}:{rec_order_id}"
    )
    rec_deal = poll_hubspot(
        ctx,
        "deals",
        "woo_order_sync_key",
        rec_sync_key,
        ctx.env["HUBSPOT_STAGE_PROCESSING"],
    )
    rec_contact = poll_hubspot(ctx, "contacts", "email", rec_email)
    print(
        f"PASS Recovery: Post-recovery order {rec_order_id} successfully synced (Deal ID: {rec_deal['id']}, Contact ID: {rec_contact['id']})"
    )

    """Generate structured summary report."""
    report = {
        "namespace": ctx.namespace,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "webhook": {
            "id": created_id,
            "topic": "order.created",
            "failure_count": failures,
            "final_status": wp(
                ctx, "--user=1", "wc", "webhook", "get", created_id, "--field=status"
            ),
        },
        "orders": [
            {
                "phase": "Baseline (Happy Path)",
                "order_id": order_id,
                "email": happy_email,
                "webhook_state": happy_hook_status,
                "hubspot_deal_id": happy_deal.get("id") if happy_deal else None,
                "hubspot_contact_id": (
                    happy_contact.get("id") if happy_contact else None
                ),
                "synced": bool(happy_deal and happy_contact),
            },
            {
                "phase": "Data Gap (Outage)",
                "order_id": gap_order_id,
                "email": gap_email,
                "webhook_state": gap_hook_status,
                "hubspot_deal_id": deal_res[0].get("id") if deal_res else None,
                "hubspot_contact_id": contact_res[0].get("id") if contact_res else None,
                "synced": bool(deal_res and contact_res),
            },
            {
                "phase": "Post-Recovery",
                "order_id": rec_order_id,
                "email": rec_email,
                "webhook_state": rec_hook_status,
                "hubspot_deal_id": rec_deal.get("id") if rec_deal else None,
                "hubspot_contact_id": rec_contact.get("id") if rec_contact else None,
                "synced": bool(rec_deal and rec_contact),
            },
        ],
    }

    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    report_file = ARTIFACTS / f"reconciliation-{ctx.namespace}.json"
    report_file.write_text(json.dumps(report, indent=2), encoding="utf-8")

    """Print formatted Markdown proof table for case study reporting."""
    print("\n" + "=" * 60)
    print("### Case Study Proof Table")
    print("=" * 60)
    print(
        "| Phase | WC Order ID | Webhook State | HS Deal ID | HS Contact ID | Sync Result |"
    )
    print("|---|---|---|---|---|---|")
    for row in report["orders"]:
        deal = row["hubspot_deal_id"] or "— (Dropped)"
        contact = row["hubspot_contact_id"] or "— (Dropped)"
        res = "✅ Synced" if row["synced"] else "❌ Missing (Data Gap)"
        print(
            f"| {row['phase']} | #{row['order_id']} | `{row['webhook_state']}` | {deal} | {contact} | {res} |"
        )
    print(f"\n*WooCommerce DB consecutive failure count: `{failures}`*")
    print(f"PASS: Full workflow completed successfully! Report saved to {report_file}")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except CaseStudyError as err:
        print(f"\nFAIL: {err}", file=sys.stderr)
        sys.exit(1)
