#!/usr/bin/env python3
"""Run the WooCommerce-to-HubSpot reliability case study using external state."""

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from helpers import (ARTIFACTS, QUEUE_HOOK, ROOT, STATE_FILE, WEBHOOK_URL,
                     CaseStudyError, docker_compose, load_env_file, wp)


@dataclass
class RunContext:
    env_file: Path
    env: dict
    namespace: str
    created_webhook_id: str | None = None
    updated_webhook_id: str | None = None


def create_namespace():
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"run-{timestamp}-{os.getpid()}"


def create_context():
    parser = argparse.ArgumentParser(description="Run the WooCommerce-to-HubSpot reliability case study.")
    parser.add_argument("--env-file", default=str(ROOT / ".env"), help="Environment file (default: .env).")
    parser.add_argument(
        "--reset", action="store_true", help="Start a new run namespace instead of resuming the existing one."
    )
    args = parser.parse_args()

    env_file = Path(args.env_file).resolve()
    file_values = load_env_file(env_file)
    env = os.environ.copy()
    env.update(file_values)

    state = load_env_file(STATE_FILE) if STATE_FILE.is_file() else {}
    previous_namespace = state.get("RUN_NAMESPACE")
    if args.reset and previous_namespace:
        print(f"==> [reset] Removing previous run environment: {previous_namespace}")
        docker_compose(env_file, env, previous_namespace, "down", "--volumes", "--remove-orphans", check=False)
        STATE_FILE.unlink(missing_ok=True)
        previous_namespace = None

    namespace = previous_namespace or create_namespace()
    # The middleware uses this same namespace when constructing HubSpot sync keys.
    env["HUBSPOT_RUN_NAMESPACE"] = namespace

    # Persist only the run identity, never phase or operation completion flags.
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(f"RUN_NAMESPACE={namespace}\n", encoding="utf-8")

    webhook_secret = env.get("WOOCOMMERCE_WEBHOOK_SECRET") or env.get("WOO_WEBHOOK_SECRET")
    required = (
        "HUBSPOT_ACCESS_TOKEN",
        "HUBSPOT_BASE_URL",
        "HUBSPOT_SOURCE_NAMESPACE",
        "HUBSPOT_STAGE_PROCESSING",
        "HUBSPOT_STAGE_COMPLETED",
    )
    missing = [key for key in required if not env.get(key)]
    if not webhook_secret:
        missing.insert(0, "WOO_WEBHOOK_SECRET or WOOCOMMERCE_WEBHOOK_SECRET")
    if missing:
        raise CaseStudyError("Missing required environment values: " + ", ".join(missing))

    print(f"Run namespace: {namespace}")
    print(f"Run identity file: {STATE_FILE}")
    return RunContext(env_file, env, namespace)


# -----------------------------------------------------------------------------
# Phase 1: Environment, webhook registration and happy-path validation
# -----------------------------------------------------------------------------


def initialize_environment(ctx):

    print("==> [environment] Starting core services...")

    docker_compose(
        ctx.env_file,
        ctx.env,
        ctx.namespace,
        "--profile",
        "local",
        "up",
        "-d",
        "--wait",
        "db",
        "redis",
        "wordpress",
        "middleware",
        timeout=600,
    )

    print("==> [environment] Waiting for WordPress configuration...")

    for _ in range(60):
        output = docker_compose(
            ctx.env_file,
            ctx.env,
            ctx.namespace,
            "exec",
            "-T",
            "wordpress",
            "sh",
            "-c",
            "test -s /var/www/html/wp-config.php && echo READY",
            check=False,
            timeout=15,
        )
        if output == "READY":
            break
        time.sleep(1)
    else:
        raise CaseStudyError("WordPress did not create wp-config.php in time")

    print("==> [environment] Initializing WordPress and WooCommerce...")
    docker_compose(ctx.env_file, ctx.env, ctx.namespace, "run", "--rm", "wpcli")

    wp(ctx.env_file, ctx.env, ctx.namespace, "db", "query", "SELECT 1")
    print("PASS [environment] WordPress and database are ready")


def ensure_webhooks(ctx):
    print("==> [webhooks] Inspecting and ensuring WooCommerce webhooks...")
    secret = ctx.env.get("WOOCOMMERCE_WEBHOOK_SECRET") or ctx.env.get("WOO_WEBHOOK_SECRET")
    if not secret:
        raise CaseStudyError("Missing WOOCOMMERCE_WEBHOOK_SECRET or WOO_WEBHOOK_SECRET")

    raw_webhooks = wp(ctx.env_file, ctx.env, ctx.namespace, "--user=1", "wc", "webhook", "list", "--format=json")
    try:
        webhooks = json.loads(raw_webhooks or "[]")
    except json.JSONDecodeError as error:
        raise CaseStudyError(f"Could not parse WooCommerce webhook list: {raw_webhooks!r}") from error

    if not isinstance(webhooks, list):
        raise CaseStudyError("WooCommerce webhook list did not return a JSON array")

    for name, topic in (
        (f"python-case-study-created-{ctx.namespace}", "order.created"),
        (f"python-case-study-updated-{ctx.namespace}", "order.updated"),
    ):
        matches = [webhook for webhook in webhooks if webhook.get("name") == name]
        if len(matches) > 1:
            raise CaseStudyError(f"Duplicate WooCommerce webhooks found: {name}")

        if matches:
            webhook = matches[0]
            webhook_id = str(webhook.get("webhook_id") or webhook.get("id") or "")
            if not webhook_id.isdigit():
                raise CaseStudyError(f"Webhook {name!r} has no valid ID")
            if webhook.get("delivery_url") != WEBHOOK_URL:
                raise CaseStudyError(
                    f"Unexpected delivery URL for webhook {webhook_id}: {webhook.get('delivery_url')!r}"
                )

            previous_status = str(webhook.get("status") or "")
            update_args = ["--user=1", "wc", "webhook", "update", webhook_id]
            if webhook.get("topic") != topic:
                update_args.append(f"--topic={topic}")
            # Secret is write-only: refresh it from configuration. Do not pass
            # --status here, because a disabled webhook may indicate an outage
            # that is still in progress.
            update_args.append(f"--secret={secret}")
            wp(ctx.env_file, ctx.env, ctx.namespace, *update_args)

            current_status = wp(
                ctx.env_file, ctx.env, ctx.namespace, "--user=1", "wc", "webhook", "get", webhook_id, "--field=status"
            ).strip()
            current_topic = wp(
                ctx.env_file, ctx.env, ctx.namespace, "--user=1", "wc", "webhook", "get", webhook_id, "--field=topic"
            ).strip()
            current_url = wp(
                ctx.env_file,
                ctx.env,
                ctx.namespace,
                "--user=1",
                "wc",
                "webhook",
                "get",
                webhook_id,
                "--field=delivery_url",
            ).strip()

            if current_topic != topic or current_url != WEBHOOK_URL:
                raise CaseStudyError(
                    f"Webhook {webhook_id} configuration mismatch: topic={current_topic!r}, delivery_url={current_url!r}"
                )
            if previous_status and current_status != previous_status:
                raise CaseStudyError(
                    f"Updating webhook {webhook_id} unexpectedly changed status from {previous_status!r} to {current_status!r}"
                )
        else:
            webhook_id = wp(
                ctx.env_file,
                ctx.env,
                ctx.namespace,
                "--user=1",
                "wc",
                "webhook",
                "create",
                f"--name={name}",
                "--status=active",
                f"--topic={topic}",
                f"--delivery_url={WEBHOOK_URL}",
                f"--secret={secret}",
                "--porcelain",
            ).strip()
            if not webhook_id.isdigit():
                raise CaseStudyError(f"Invalid webhook ID for {name}: {webhook_id!r}")

        if topic == "order.created":
            ctx.created_webhook_id = webhook_id
        else:
            ctx.updated_webhook_id = webhook_id

    print(f"PASS [webhooks] Current webhook IDs: created={ctx.created_webhook_id}, updated={ctx.updated_webhook_id}")


def validate_happy_path(ctx):
    print("==> [happy_path] Finding or verifying the baseline order...")
    email = f"happy-path-{ctx.namespace}@example.com"
    php = f"$orders = wc_get_orders(['billing_email' => {json.dumps(email)},'limit' => 2, 'return' => 'ids']);echo wp_json_encode($orders);"
    existing = json.loads(wp(ctx.env_file, ctx.env, ctx.namespace, "eval", php) or "[]")
    if len(existing) > 1:
        raise CaseStudyError(f"Multiple WooCommerce orders found for {email}")

    webhook_status = wp(
        ctx.env_file,
        ctx.env,
        ctx.namespace,
        "--user=1",
        "wc",
        "webhook",
        "get",
        ctx.created_webhook_id,
        "--field=status",
    ).strip()

    if existing:
        order_id = str(existing[0])
    else:
        if webhook_status != "active":
            raise CaseStudyError(
                f"Cannot create the baseline order because the order.created webhook is {webhook_status!r}"
            )
        billing = json.dumps({"email": email, "first_name": "Happy", "last_name": "Path"})
        order_id = wp(
            ctx.env_file,
            ctx.env,
            ctx.namespace,
            "--user=1",
            "wc",
            "shop_order",
            "create",
            "--status=processing",
            f"--billing={billing}",
            "--porcelain",
        ).strip()

    if not order_id.isdigit():
        raise CaseStudyError(f"Invalid happy-path order ID: {order_id!r}")

    order_status = wp(
        ctx.env_file, ctx.env, ctx.namespace, "--user=1", "wc", "shop_order", "get", order_id, "--field=status"
    ).strip()
    if order_status not in {"processing", "completed"}:
        raise CaseStudyError(f"Happy-path order {order_id} has unexpected status {order_status!r}")

    # Inspect HubSpot before starting middleware or dispatching Action Scheduler.
    # If the baseline order is already fully synchronized, leave the middleware
    # untouched; it may be intentionally stopped for an in-progress outage.
    sync_key = f"{ctx.env['HUBSPOT_SOURCE_NAMESPACE']}:{ctx.namespace}:{order_id}"
    hubspot_headers = {"Authorization": f"Bearer {ctx.env['HUBSPOT_ACCESS_TOKEN']}", "Content-Type": "application/json"}
    hubspot_base = ctx.env["HUBSPOT_BASE_URL"].rstrip("/")
    deals_request = Request(
        f"{hubspot_base}/crm/v3/objects/deals/search",
        data=json.dumps(
            {
                "filterGroups": [
                    {"filters": [{"propertyName": "woo_order_sync_key", "operator": "EQ", "value": sync_key}]}
                ],
                "properties": ["woo_order_id", "woo_order_sync_key", "dealstage"],
                "limit": 2,
            }
        ).encode("utf-8"),
        headers=hubspot_headers,
        method="POST",
    )
    with urlopen(deals_request, timeout=30) as response:
        deals = json.loads(response.read().decode("utf-8") or "{}").get("results", [])
    if len(deals) > 1:
        raise CaseStudyError(f"Multiple HubSpot deals found for WooCommerce order {order_id}")

    final_sync_exists = bool(
        deals
        and deals[0].get("properties", {}).get("woo_order_id") == order_id
        and deals[0].get("properties", {}).get("woo_order_sync_key") == sync_key
        and deals[0].get("properties", {}).get("dealstage") == ctx.env["HUBSPOT_STAGE_COMPLETED"]
    )

    if not final_sync_exists:
        if webhook_status != "active":
            raise CaseStudyError(
                f"The baseline order is not fully synchronized, but its webhook is {webhook_status!r}. Refusing to change the outage state."
            )

        running = docker_compose(ctx.env_file, ctx.env, ctx.namespace, "ps", "--status", "running", "--services")
        if "middleware" not in running.splitlines():
            print("==> [happy_path] Starting middleware because sync is incomplete...")
            docker_compose(ctx.env_file, ctx.env, ctx.namespace, "up", "-d", "--wait", "middleware")

        wp(ctx.env_file, ctx.env, ctx.namespace, "action-scheduler", "run", f"--hooks={QUEUE_HOOK}")

        expected_current_stage = (
            ctx.env["HUBSPOT_STAGE_PROCESSING"] if order_status == "processing" else ctx.env["HUBSPOT_STAGE_COMPLETED"]
        )
        deal_id = None
        last_state = "HubSpot deal/contact has not appeared yet"
        for _ in range(30):
            deals_request = Request(
                f"{hubspot_base}/crm/v3/objects/deals/search",
                data=json.dumps(
                    {
                        "filterGroups": [
                            {"filters": [{"propertyName": "woo_order_sync_key", "operator": "EQ", "value": sync_key}]}
                        ],
                        "properties": ["woo_order_id", "woo_order_sync_key", "amount", "dealstage"],
                        "limit": 2,
                    }
                ).encode("utf-8"),
                headers=hubspot_headers,
                method="POST",
            )
            with urlopen(deals_request, timeout=30) as response:
                deals = json.loads(response.read().decode("utf-8") or "{}").get("results", [])

            contacts_request = Request(
                f"{hubspot_base}/crm/v3/objects/contacts/search",
                data=json.dumps(
                    {
                        "filterGroups": [{"filters": [{"propertyName": "email", "operator": "EQ", "value": email}]}],
                        "properties": ["email"],
                        "limit": 2,
                    }
                ).encode("utf-8"),
                headers=hubspot_headers,
                method="POST",
            )
            with urlopen(contacts_request, timeout=30) as response:
                contacts = json.loads(response.read().decode("utf-8") or "{}").get("results", [])

            if len(deals) > 1 or len(contacts) > 1:
                raise CaseStudyError(
                    f"Expected one HubSpot deal and contact for order {order_id}; found {len(deals)} deals and {len(contacts)} contacts"
                )

            if len(deals) == 1 and len(contacts) == 1:
                properties = deals[0].get("properties", {})
                try:
                    amount = f"{float(properties.get('amount') or 0):.2f}"
                except (TypeError, ValueError):
                    amount = "invalid"

                if (
                    properties.get("woo_order_id") == str(order_id)
                    and properties.get("woo_order_sync_key") == sync_key
                    and amount == "0.00"
                    and properties.get("dealstage") == expected_current_stage
                    and contacts[0].get("properties", {}).get("email", "").lower() == email.lower()
                ):
                    deal_id = deals[0]["id"]
                    break

                last_state = f"Deal properties mismatch: order={properties.get('woo_order_id')}, amount={amount}, stage={properties.get('dealstage')}"

            time.sleep(1)

        if not deal_id:
            raise CaseStudyError(f"Timed out waiting for HubSpot deal/contact for order {order_id}. {last_state}")
    else:
        deal_id = deals[0]["id"]

    if order_status == "processing":
        wp(
            ctx.env_file,
            ctx.env,
            ctx.namespace,
            "--user=1",
            "wc",
            "shop_order",
            "update",
            order_id,
            "--status=completed",
        )
        wp(ctx.env_file, ctx.env, ctx.namespace, "action-scheduler", "run", f"--hooks={QUEUE_HOOK}")

    last_state = "HubSpot deal has not reached the completed stage"
    for _ in range(30):
        deal_request = Request(
            f"{hubspot_base}/crm/v3/objects/deals/{deal_id}?properties=woo_order_id,woo_order_sync_key,dealstage",
            headers=hubspot_headers,
        )
        with urlopen(deal_request, timeout=30) as response:
            deal = json.loads(response.read().decode("utf-8") or "{}")
        properties = deal.get("properties", {})
        if (
            properties.get("woo_order_id") == str(order_id)
            and properties.get("woo_order_sync_key") == sync_key
            and properties.get("dealstage") == ctx.env["HUBSPOT_STAGE_COMPLETED"]
        ):
            break

        last_state = f"Current HubSpot deal stage: {properties.get('dealstage')}"
        time.sleep(1)
    else:
        raise CaseStudyError(
            f"Timed out waiting for HubSpot deal {deal_id} to reach {ctx.env['HUBSPOT_STAGE_COMPLETED']}. {last_state}"
        )

    final_status = wp(
        ctx.env_file, ctx.env, ctx.namespace, "--user=1", "wc", "shop_order", "get", order_id, "--field=status"
    ).strip()
    if final_status != "completed":
        raise CaseStudyError(f"Expected happy-path order {order_id} completed; got {final_status!r}")

    print(f"PASS [happy_path] WooCommerce order {order_id} matches HubSpot")


# -----------------------------------------------------------------------------
# Phase 2: Outage, data gap and recovery
# -----------------------------------------------------------------------------


def simulate_outage(ctx):
    webhook_id = ctx.created_webhook_id
    if not webhook_id:
        raise CaseStudyError("Created webhook ID was not populated from WooCommerce")

    gap_email = f"during-outage-{ctx.namespace}@example.com"
    gap_lookup = f"$orders = wc_get_orders(['billing_email' => {json.dumps(gap_email)},'limit' => 2, 'return' => 'ids']);echo wp_json_encode($orders);"
    gap_orders = json.loads(wp(ctx.env_file, ctx.env, ctx.namespace, "eval", gap_lookup) or "[]")
    if len(gap_orders) > 1:
        raise CaseStudyError(f"Multiple data-gap orders found for {gap_email}")

    status = wp(
        ctx.env_file, ctx.env, ctx.namespace, "--user=1", "wc", "webhook", "get", webhook_id, "--field=status"
    ).strip()
    # The gap order is created only after the outage has been demonstrated.
    # If it exists and the webhook is active, recovery has already reactivated it.
    if gap_orders and status == "active":
        print(
            "PASS [outage] Data-gap order exists and webhook is active; external state indicates recovery has already begun"
        )
        return

    print("==> [outage] Ensuring middleware is stopped...")
    docker_compose(ctx.env_file, ctx.env, ctx.namespace, "stop", "middleware")

    if status != "disabled":
        for attempt in range(1, 13):
            email = f"outage-{attempt}-{ctx.namespace}@example.com"
            php = f"$orders = wc_get_orders(['billing_email' => {json.dumps(email)},'limit' => 2, 'return' => 'ids']);echo wp_json_encode($orders);"
            existing = json.loads(wp(ctx.env_file, ctx.env, ctx.namespace, "eval", php) or "[]")
            if len(existing) > 1:
                raise CaseStudyError(f"Multiple outage orders found for {email}")

            if not existing:
                billing = json.dumps({"email": email, "first_name": "Outage", "last_name": "Trigger"})
                order_id = wp(
                    ctx.env_file,
                    ctx.env,
                    ctx.namespace,
                    "--user=1",
                    "wc",
                    "shop_order",
                    "create",
                    "--status=processing",
                    f"--billing={billing}",
                    "--porcelain",
                ).strip()
                if not order_id.isdigit():
                    raise CaseStudyError(f"Invalid outage order ID for {email}: {order_id!r}")

            wp(ctx.env_file, ctx.env, ctx.namespace, "action-scheduler", "run", f"--hooks={QUEUE_HOOK}", check=False)

            status = wp(
                ctx.env_file, ctx.env, ctx.namespace, "--user=1", "wc", "webhook", "get", webhook_id, "--field=status"
            ).strip()
            if status == "disabled":
                break

    if status != "disabled":
        raise CaseStudyError(f"WooCommerce webhook {webhook_id} was not disabled; status={status!r}")

    failures_output = wp(
        ctx.env_file,
        ctx.env,
        ctx.namespace,
        "db",
        "query",
        "--skip-column-names",
        "--silent",
        f"SELECT failure_count FROM wp_wc_webhooks WHERE webhook_id={int(webhook_id)};",
    )
    try:
        failures = int(failures_output.strip())
    except (TypeError, ValueError) as error:
        raise CaseStudyError(f"Could not parse WooCommerce failure count: {failures_output!r}") from error

    if failures <= 0 or status != "disabled":
        raise CaseStudyError(f"Webhook was not disabled: status={status}, failures={failures}.")

    print(f"PASS [outage] WooCommerce disabled webhook {webhook_id}; {failures} failed delivery log(s) found")


def verify_data_gap(ctx):
    webhook_id = ctx.created_webhook_id
    if not webhook_id:
        raise CaseStudyError("Created webhook ID was not populated from WooCommerce")

    email = f"during-outage-{ctx.namespace}@example.com"
    status = wp(
        ctx.env_file, ctx.env, ctx.namespace, "--user=1", "wc", "webhook", "get", webhook_id, "--field=status"
    ).strip()

    php = f"$orders = wc_get_orders(['billing_email' => {json.dumps(email)},'limit' => 2, 'return' => 'ids']);echo wp_json_encode($orders);"
    existing = json.loads(wp(ctx.env_file, ctx.env, ctx.namespace, "eval", php) or "[]")
    if len(existing) > 1:
        raise CaseStudyError(f"Multiple data-gap orders found for {email}")

    if not existing:
        if status != "disabled":
            raise CaseStudyError(
                f"Refusing to create the data-gap order while the webhook is {status!r}; the outage has not been established"
            )
        billing = json.dumps({"email": email, "first_name": "During", "last_name": "Outage"})
        order_id = wp(
            ctx.env_file,
            ctx.env,
            ctx.namespace,
            "--user=1",
            "wc",
            "shop_order",
            "create",
            "--status=processing",
            f"--billing={billing}",
            "--porcelain",
        ).strip()
    else:
        order_id = str(existing[0])

    if not order_id.isdigit():
        raise CaseStudyError(f"Invalid data-gap order ID: {order_id!r}")

    # Do not dispatch the Action Scheduler again once recovery has reactivated
    # the webhook. Doing so could deliver an old pending event after recovery.
    if status == "disabled":
        docker_compose(ctx.env_file, ctx.env, ctx.namespace, "stop", "middleware")
        wp(ctx.env_file, ctx.env, ctx.namespace, "action-scheduler", "run", f"--hooks={QUEUE_HOOK}", check=False)

    sync_key = f"{ctx.env['HUBSPOT_SOURCE_NAMESPACE']}:{ctx.namespace}:{order_id}"
    hubspot_headers = {"Authorization": f"Bearer {ctx.env['HUBSPOT_ACCESS_TOKEN']}", "Content-Type": "application/json"}
    hubspot_base = ctx.env["HUBSPOT_BASE_URL"].rstrip("/")

    deals_request = Request(
        f"{hubspot_base}/crm/v3/objects/deals/search",
        data=json.dumps(
            {
                "filterGroups": [
                    {"filters": [{"propertyName": "woo_order_sync_key", "operator": "EQ", "value": sync_key}]}
                ],This is taking a little longer than usual
                "properties": ["woo_order_id", "woo_order_sync_key"],
                "limit": 2,
            }
        ).encode("utf-8"),
        headers=hubspot_headers,
        method="POST",
    )
    with urlopen(deals_request, timeout=30) as response:
        deals = json.loads(response.read().decode("utf-8") or "{}").get("results", [])

    contacts_request = Request(
        f"{hubspot_base}/crm/v3/objects/contacts/search",
        data=json.dumps(
            {
                "filterGroups": [{"filters": [{"propertyName": "email", "operator": "EQ", "value": email}]}],
                "properties": ["email"],
                "limit": 2,
            }
        ).encode("utf-8"),
        headers=hubspot_headers,
        method="POST",
    )
    with urlopen(contacts_request, timeout=30) as response:
        contacts = json.loads(response.read().decode("utf-8") or "{}").get("results", [])
    if deals or contacts:
        raise CaseStudyError(
            f"Expected data-gap order {order_id} to be absent from HubSpot; found {len(deals)} deal(s) and {len(contacts)} contact(s)"
        )

    print(f"PASS [data_gap] WooCommerce order {order_id} is absent from HubSpot")


def recover_integration(ctx):
    webhook_id = ctx.created_webhook_id
    if not webhook_id:
        raise CaseStudyError("Created webhook ID was not populated from WooCommerce")

    print("==> [recovery] Ensuring middleware is running...")
    docker_compose(ctx.env_file, ctx.env, ctx.namespace, "up", "-d", "--wait", "middleware")

    # Reactivate every webhook disabled during the outage.
    for current_id in (ctx.created_webhook_id, ctx.updated_webhook_id):
        if not current_id:
            continue
        status = wp(
            ctx.env_file, ctx.env, ctx.namespace, "--user=1", "wc", "webhook", "get", current_id, "--field=status"
        ).strip()
        if status != "active":
            wp(
                ctx.env_file,
                ctx.env,
                ctx.namespace,
                "--user=1",
                "wc",
                "webhook",
                "update",
                current_id,
                "--status=active",
            )
        status = wp(
            ctx.env_file, ctx.env, ctx.namespace, "--user=1", "wc", "webhook", "get", current_id, "--field=status"
        ).strip()
        if status != "active":
            raise CaseStudyError(f"Webhook {current_id} was not reactivated")

    email = f"post-recovery-{ctx.namespace}@example.com"
    php = f"$orders = wc_get_orders(['billing_email' => {json.dumps(email)},'limit' => 2, 'return' => 'ids']);echo wp_json_encode($orders);"
    existing = json.loads(wp(ctx.env_file, ctx.env, ctx.namespace, "eval", php) or "[]")
    if len(existing) > 1:
        raise CaseStudyError(f"Multiple recovery orders found for {email}")

    if existing:
        order_id = str(existing[0])
    else:
        billing = json.dumps({"email": email, "first_name": "Post", "last_name": "Recovery"})
        order_id = wp(
            ctx.env_file,
            ctx.env,
            ctx.namespace,
            "--user=1",
            "wc",
            "shop_order",
            "create",
            "--status=processing",
            f"--billing={billing}",
            "--porcelain",
        ).strip()

    if not order_id.isdigit():
        raise CaseStudyError(f"Invalid recovery order ID: {order_id!r}")

    wp(ctx.env_file, ctx.env, ctx.namespace, "action-scheduler", "run", f"--hooks={QUEUE_HOOK}")

    sync_key = f"{ctx.env['HUBSPOT_SOURCE_NAMESPACE']}:{ctx.namespace}:{order_id}"
    hubspot_headers = {"Authorization": f"Bearer {ctx.env['HUBSPOT_ACCESS_TOKEN']}", "Content-Type": "application/json"}
    hubspot_base = ctx.env["HUBSPOT_BASE_URL"].rstrip("/")
    synced = False
    last_state = "HubSpot deal/contact has not appeared yet"
    for _ in range(30):
        deals_request = Request(
            f"{hubspot_base}/crm/v3/objects/deals/search",
            data=json.dumps(
                {
                    "filterGroups": [
                        {"filters": [{"propertyName": "woo_order_sync_key", "operator": "EQ", "value": sync_key}]}
                    ],
                    "properties": ["woo_order_id", "woo_order_sync_key", "amount", "dealstage"],
                    "limit": 2,
                }
            ).encode("utf-8"),
            headers=hubspot_headers,
            method="POST",
        )
        with urlopen(deals_request, timeout=30) as response:
            deals = json.loads(response.read().decode("utf-8") or "{}").get("results", [])

        contacts_request = Request(
            f"{hubspot_base}/crm/v3/objects/contacts/search",
            data=json.dumps(
                {
                    "filterGroups": [{"filters": [{"propertyName": "email", "operator": "EQ", "value": email}]}],
                    "properties": ["email"],
                    "limit": 2,
                }
            ).encode("utf-8"),
            headers=hubspot_headers,
            method="POST",
        )
        with urlopen(contacts_request, timeout=30) as response:
            contacts = json.loads(response.read().decode("utf-8") or "{}").get("results", [])

        if len(deals) == 1 and len(contacts) == 1:
            props = deals[0].get("properties", {})
            try:
                amount = f"{float(props.get('amount') or 0):.2f}"
            except (TypeError, ValueError):
                amount = "invalid"
            if (
                props.get("woo_order_id") == str(order_id)
                and props.get("woo_order_sync_key") == sync_key
                and amount == "0.00"
                and props.get("dealstage") == ctx.env["HUBSPOT_STAGE_PROCESSING"]
                and contacts[0].get("properties", {}).get("email", "").lower() == email.lower()
            ):
                synced = True
                break
            last_state = f"Deal properties mismatch: order={props.get('woo_order_id')}, amount={amount}, stage={props.get('dealstage')}"

        time.sleep(1)

    if not synced:
        raise CaseStudyError(f"Timed out waiting for HubSpot deal/contact for recovery order {order_id}. {last_state}")

    print(f"PASS [recovery] New post-recovery order {order_id} is in HubSpot")


# -----------------------------------------------------------------------------
# Phase 3: Reconciliation against WooCommerce and HubSpot
# -----------------------------------------------------------------------------


def reconcile_orders(ctx):
    print("==> [reconciliation] Comparing WooCommerce orders with HubSpot...")

    cases = [
        (
            "happy_path",
            f"happy-path-{ctx.namespace}@example.com",
            True,
            "completed",
            ctx.env["HUBSPOT_STAGE_COMPLETED"],
            True,
        ),
        ("during_outage", f"during-outage-{ctx.namespace}@example.com", False, None, None, True),
        (
            "post_recovery",
            f"post-recovery-{ctx.namespace}@example.com",
            True,
            "processing",
            ctx.env["HUBSPOT_STAGE_PROCESSING"],
            True,
        ),
    ]
    cases.extend(
        (f"outage_trigger_{attempt}", f"outage-{attempt}-{ctx.namespace}@example.com", False, None, None, False)
        for attempt in range(1, 13)
    )

    report = {"namespace": ctx.namespace, "generated_at": datetime.now().astimezone().isoformat(), "orders": []}
    mismatches = []

    for label, email, expected_in_hubspot, expected_woo_status, expected_stage, required in cases:
        php = f"$orders = wc_get_orders(['billing_email' => {json.dumps(email)},'limit' => 2, 'return' => 'ids']);echo wp_json_encode($orders);"
        order_ids = json.loads(wp(ctx.env_file, ctx.env, ctx.namespace, "eval", php) or "[]")

        if len(order_ids) > 1:
            raise CaseStudyError(f"Multiple WooCommerce orders found for {email}")
        if not order_ids:
            if required:
                mismatches.append(f"{label}: expected WooCommerce order is missing")
                report["orders"].append(
                    {
                        "label": label,
                        "email": email,
                        "woocommerce_order_id": None,
                        "hubspot_deals": [],
                        "hubspot_contacts": [],
                        "actual_in_hubspot": False,
                        "expected_in_hubspot": expected_in_hubspot,
                        "matches_expectation": False,
                    }
                )
            continue

        order_id = str(order_ids[0])
        woo_status = wp(
            ctx.env_file, ctx.env, ctx.namespace, "--user=1", "wc", "shop_order", "get", order_id, "--field=status"
        ).strip()
        sync_key = f"{ctx.env['HUBSPOT_SOURCE_NAMESPACE']}:{ctx.namespace}:{order_id}"
        hubspot_headers = {
            "Authorization": f"Bearer {ctx.env['HUBSPOT_ACCESS_TOKEN']}",
            "Content-Type": "application/json",
        }
        hubspot_base = ctx.env["HUBSPOT_BASE_URL"].rstrip("/")

        deals_request = Request(
            f"{hubspot_base}/crm/v3/objects/deals/search",
            data=json.dumps(
                {
                    "filterGroups": [
                        {"filters": [{"propertyName": "woo_order_sync_key", "operator": "EQ", "value": sync_key}]}
                    ],
                    "properties": ["woo_order_id", "woo_order_sync_key", "dealstage", "amount"],
                    "limit": 2,
                }
            ).encode("utf-8"),
            headers=hubspot_headers,
            method="POST",
        )
        with urlopen(deals_request, timeout=30) as response:
            deals = json.loads(response.read().decode("utf-8") or "{}").get("results", [])

        contacts_request = Request(
            f"{hubspot_base}/crm/v3/objects/contacts/search",
            data=json.dumps(
                {
                    "filterGroups": [{"filters": [{"propertyName": "email", "operator": "EQ", "value": email}]}],
                    "properties": ["email"],
                    "limit": 2,
                }
            ).encode("utf-8"),
            headers=hubspot_headers,
            method="POST",
        )
        with urlopen(contacts_request, timeout=30) as response:
            contacts = json.loads(response.read().decode("utf-8") or "{}").get("results", [])

        matched = True
        deal_summaries = []
        for deal in deals:
            properties = deal.get("properties", {})
            deal_summaries.append(
                {
                    "id": deal.get("id"),
                    "woo_order_id": properties.get("woo_order_id"),
                    "woo_order_sync_key": properties.get("woo_order_sync_key"),
                    "dealstage": properties.get("dealstage"),
                    "amount": properties.get("amount"),
                }
            )

        if expected_in_hubspot:
            if len(deals) != 1 or len(contacts) != 1:
                matched = False
            elif expected_stage and deals[0].get("properties", {}).get("dealstage") != expected_stage:
                matched = False
            elif deals[0].get("properties", {}).get("woo_order_id") != order_id:
                matched = False
            elif deals[0].get("properties", {}).get("woo_order_sync_key") != sync_key:
                matched = False
        elif deals or contacts:
            matched = False

        if expected_woo_status and woo_status != expected_woo_status:
            matched = False

        record = {
            "label": label,
            "email": email,
            "woocommerce_order_id": order_id,
            "woocommerce_status": woo_status,
            "hubspot_deals": deal_summaries,
            "hubspot_contacts": [contact.get("id") for contact in contacts],
            "actual_in_hubspot": bool(deals or contacts),
            "expected_in_hubspot": expected_in_hubspot,
            "matches_expectation": matched,
        }
        report["orders"].append(record)

        if not matched:
            mismatches.append(f"{label}: WooCommerce order {order_id} does not match the expected HubSpot state")

    for label, webhook_id in (("created", ctx.created_webhook_id), ("updated", ctx.updated_webhook_id)):
        webhook_status = wp(
            ctx.env_file, ctx.env, ctx.namespace, "--user=1", "wc", "webhook", "get", webhook_id, "--field=status"
        ).strip()
        report[f"{label}_webhook_status"] = webhook_status
        if webhook_status != "active":
            mismatches.append(f"{label} webhook {webhook_id} is {webhook_status!r}, not active")

    report_path = ARTIFACTS / f"reconciliation-{ctx.namespace}.json"
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    synced_count = sum(1 for order in report["orders"] if order["expected_in_hubspot"])
    missing_count = sum(1 for order in report["orders"] if not order["expected_in_hubspot"])
    actual_count = sum(1 for order in report["orders"] if order["actual_in_hubspot"])
    print(
        f"INFO [reconciliation] Inspected {len(report['orders'])} WooCommerce orders: {actual_count} actually found in HubSpot; {synced_count} expected present and {missing_count} expected absent"
    )
    print(f"INFO [reconciliation] Report: {report_path}")

    if mismatches:
        raise CaseStudyError("Reconciliation found mismatches:\n- " + "\n- ".join(mismatches))

    print("PASS [reconciliation] WooCommerce and HubSpot match the expected scenario")


PHASES = (
    ("baseline", (initialize_environment, ensure_webhooks, validate_happy_path)),
    ("outage_recovery", (simulate_outage, verify_data_gap, recover_integration)),
    ("reconciliation", (reconcile_orders,)),
)


def main():
    ctx = create_context()
    try:
        for phase_name, operations in PHASES:
            print(f"\n========== Phase: {phase_name} ==========")
            for operation in operations:
                operation(ctx)

        print(f"\nPASS: Full case study completed in {ctx.namespace}")
        return 0
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        print(
            f"\nCase study halted: HubSpot API returned HTTP {error.code}: {detail}\nRun namespace preserved: {ctx.namespace}\nRerun 'python3 case_study.py' to inspect external state and continue, or use '--reset' to start a new run namespace.",
            file=sys.stderr,
        )
        raise
    except URLError as error:
        print(
            f"\nCase study halted: HubSpot request failed: {error.reason}\nRun namespace preserved: {ctx.namespace}\nRerun 'python3 case_study.py' to inspect external state and continue, or use '--reset' to start a new run namespace.",
            file=sys.stderr,
        )
        raise
    except Exception as error:
        print(
            f"\nCase study halted: {error}\nRun namespace preserved: {ctx.namespace}\nRerun 'python3 case_study.py' to inspect external state and continue, or use '--reset' to start a new run namespace.",
            file=sys.stderr,
        )
        raise


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (
        CaseStudyError,
        OSError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        ValueError,
        KeyError,
    ) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        raise SystemExit(1)
