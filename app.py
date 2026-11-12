#!/usr/bin/env python3
"""Run the WooCommerce-to-HubSpot reliability case study with checkpoint and resume support."""

import json
import subprocess
import sys
import time

from helpers import (
    STATE_FILE,
    QUEUE_HOOK,
    WEBHOOK_URL,
    CaseStudyError,
    docker_compose,
    init_run_context,
    wp,
    upsert_webhook,
)


def main():
    ctx = init_run_context()
    if ctx is None:
        return 0

    env_file, env, namespace, checkpoint = ctx

    try:
        # region Stage 1: Environment Setup

        print("==> Starting Docker Compose environment...")
        docker_compose(
            env_file,
            env,
            namespace,
            "--profile",
            "local",
            "up",
            "-d",
        )

        print("==> Initializing WordPress and WooCommerce...")
        docker_compose(
            env_file,
            env,
            namespace,
            "run",
            "--rm",
            "wpcli",
        )

        wp(
            env_file,
            env,
            namespace,
            "db",
            "query",
            "SELECT 1",
        )
        print("PASS [environment] WordPress and database are ready")

        # endregion

        # region Stage 2: Webhook Registration
        if not checkpoint.is_done("webhooks"):
            print("==> Registering WooCommerce webhooks...")

            webhook_secret = env.get("WOOCOMMERCE_WEBHOOK_SECRET") or env.get(
                "WOO_WEBHOOK_SECRET"
            )

            created_webhook_id = upsert_webhook(
                env_file,
                env,
                namespace,
                f"python-case-study-created-{namespace}",
                "order.created",
                webhook_secret,
            )

            if not created_webhook_id.isdigit():
                raise CaseStudyError(
                    f"Invalid created webhook ID: {created_webhook_id}"
                )

            updated_webhook_id = upsert_webhook(
                env_file,
                env,
                namespace,
                f"python-case-study-updated-{namespace}",
                "order.updated",
                webhook_secret,
            )

            if not updated_webhook_id.isdigit():
                raise CaseStudyError(
                    f"Invalid updated webhook ID: {updated_webhook_id}"
                )

            checkpoint.save_stage(
                "webhooks",
                created_webhook_id=created_webhook_id,
                updated_webhook_id=updated_webhook_id,
            )

            print(
                f"PASS [setup] Webhooks registered: "
                f"{created_webhook_id}, {updated_webhook_id}"
            )
        else:
            print("⏩ Skipping [webhooks] (already completed)")

        created_webhook_id = checkpoint.get("created_webhook_id")
        updated_webhook_id = checkpoint.get("updated_webhook_id")

        # endregion

        # region Stage 3: Happy Path order creation and update
        if not checkpoint.is_done("happy_path"):
            print("==> [happy path] Creating order...")

            happy_email = f"happy-path-{namespace}@example.com"
            billing = json.dumps(
                {
                    "email": happy_email,
                    "first_name": "Happy",
                    "last_name": "Path",
                }
            )

            happy_order_id = wp(
                env_file,
                env,
                namespace,
                "--user=1",
                "wc",
                "shop_order",
                "create",
                "--status=processing",
                f"--billing={billing}",
                "--porcelain",
            ).strip()

            if not happy_order_id.isdigit():
                raise CaseStudyError(f"Invalid order ID: {happy_order_id}")

            # Process the queued order-created webhook.
            wp(
                env_file,
                env,
                namespace,
                "action-scheduler",
                "run",
                f"--hooks={QUEUE_HOOK}",
            )

            # Directly verify middleware received and processed the order
            synced = False
            for _ in range(15):
                logs = docker_compose(env_file, env, namespace, "logs", "middleware")
                if f"Synced WooCommerce order {happy_order_id}" in logs:
                    synced = True
                    break
                time.sleep(1)

            if not synced:
                raise CaseStudyError(
                    f"Timed out waiting for middleware to sync order {happy_order_id}"
                )

            print(f"PASS [happy path] order {happy_order_id} synced by middleware")

            # Update the order to completed.
            wp(
                env_file,
                env,
                namespace,
                "--user=1",
                "wc",
                "shop_order",
                "update",
                happy_order_id,
                "--status=completed",
            )

            # Process the order-updated webhook.
            wp(
                env_file,
                env,
                namespace,
                "action-scheduler",
                "run",
                f"--hooks={QUEUE_HOOK}",
            )

            status = wp(
                env_file,
                env,
                namespace,
                "--user=1",
                "wc",
                "shop_order",
                "get",
                happy_order_id,
                "--field=status",
            ).strip()

            if status != "completed":
                raise CaseStudyError(
                    f"Expected order {happy_order_id} status completed; received {status}."
                )

            checkpoint.save_stage(
                "happy_path",
                happy_order_id=happy_order_id,
            )
            print(f"PASS [happy path] order {happy_order_id} updated to completed")
        else:
            print("⏩ Skipping [happy path] (already completed)")

        happy_order_id = checkpoint.get("happy_order_id")

        # endregion

        # region Stage 4: Outage Simulation and Webhook Disabling
        if not checkpoint.is_done("outage"):
            print("==> [outage] Stopping middleware...")

            docker_compose(
                env_file,
                env,
                namespace,
                "stop",
                "middleware",
            )

            for attempt in range(1, 13):
                billing = json.dumps(
                    {
                        "email": f"outage-{attempt}-{namespace}@example.com",
                        "first_name": "Outage",
                        "last_name": "Trigger",
                    }
                )

                wp(
                    env_file,
                    env,
                    namespace,
                    "--user=1",
                    "wc",
                    "shop_order",
                    "create",
                    "--status=processing",
                    f"--billing={billing}",
                    "--porcelain",
                )

                wp(
                    env_file,
                    env,
                    namespace,
                    "action-scheduler",
                    "run",
                    f"--hooks={QUEUE_HOOK}",
                    check=False,
                )

                failures = wp(
                    env_file,
                    env,
                    namespace,
                    "db",
                    "query",
                    "--skip-column-names",
                    "--silent",
                    (
                        "SELECT failure_count FROM wp_wc_webhooks "
                        f"WHERE webhook_id={int(created_webhook_id)};"
                    ),
                )

                failures = int(failures.strip())

                status = wp(
                    env_file,
                    env,
                    namespace,
                    "--user=1",
                    "wc",
                    "webhook",
                    "get",
                    created_webhook_id,
                    "--field=status",
                ).strip()

                if status == "disabled":
                    break

            if failures <= 0 or status != "disabled":
                raise CaseStudyError(
                    f"Webhook was not disabled: status={status}, failures={failures}."
                )

            checkpoint.save_stage("outage", failures=failures)
            print(
                f"PASS [outage] webhook {created_webhook_id} disabled "
                f"after {failures} failures"
            )
        else:
            print("⏩ Skipping [outage] (already completed)")

        # endregion

        # region Stage 5: Test Order Creation During Outage
        if not checkpoint.is_done("data_gap"):
            print("==> [data gap] Creating order during outage...")

            gap_email = f"during-outage-{namespace}@example.com"
            billing = json.dumps(
                {
                    "email": gap_email,
                    "first_name": "During",
                    "last_name": "Outage",
                }
            )

            gap_order_id = wp(
                env_file,
                env,
                namespace,
                "--user=1",
                "wc",
                "shop_order",
                "create",
                "--status=processing",
                f"--billing={billing}",
                "--porcelain",
            ).strip()

            if not gap_order_id.isdigit():
                raise CaseStudyError(f"Invalid order ID: {gap_order_id}")

            wp(
                env_file,
                env,
                namespace,
                "action-scheduler",
                "run",
                f"--hooks={QUEUE_HOOK}",
                check=False,
            )

            # Directly verify via middleware logs that gap order was never received
            logs = docker_compose(env_file, env, namespace, "logs", "middleware")
            if f"Synced WooCommerce order {gap_order_id}" in logs:
                raise CaseStudyError(
                    f"Expected no middleware sync for order {gap_order_id}; found in logs."
                )

            checkpoint.save_stage("data_gap", gap_order_id=gap_order_id)
            print(f"PASS [data gap] order {gap_order_id} absent from middleware sync")
        else:
            print("⏩ Skipping [data gap] (already completed)")

        gap_order_id = checkpoint.get("gap_order_id")

        # endregion

        # region Stage 6: Recovery of Middleware and Webhook
        if not checkpoint.is_done("recovery"):
            print("==> [recovery] Restarting middleware...")

            docker_compose(
                env_file,
                env,
                namespace,
                "up",
                "-d",
                "--wait",
                "middleware",
            )

            # Reactivate the webhook disabled during the outage.
            wp(
                env_file,
                env,
                namespace,
                "--user=1",
                "wc",
                "webhook",
                "update",
                created_webhook_id,
                "--status=active",
            )

            status = wp(
                env_file,
                env,
                namespace,
                "--user=1",
                "wc",
                "webhook",
                "get",
                created_webhook_id,
                "--field=status",
            ).strip()

            if status != "active":
                raise CaseStudyError("Webhook recovery failed.")

            print(f"PASS [recovery] webhook {created_webhook_id} reactivated")

            recovery_email = f"post-recovery-{namespace}@example.com"
            billing = json.dumps(
                {
                    "email": recovery_email,
                    "first_name": "Post",
                    "last_name": "Recovery",
                }
            )

            recovery_order_id = wp(
                env_file,
                env,
                namespace,
                "--user=1",
                "wc",
                "shop_order",
                "create",
                "--status=processing",
                f"--billing={billing}",
                "--porcelain",
            ).strip()

            if not recovery_order_id.isdigit():
                raise CaseStudyError(f"Invalid order ID: {recovery_order_id}")

            wp(
                env_file,
                env,
                namespace,
                "action-scheduler",
                "run",
                f"--hooks={QUEUE_HOOK}",
            )

            # Directly verify via middleware logs that recovery order was synced
            synced = False
            for _ in range(15):
                logs = docker_compose(env_file, env, namespace, "logs", "middleware")
                if f"Synced WooCommerce order {recovery_order_id}" in logs:
                    synced = True
                    break
                time.sleep(1)

            if not synced:
                raise CaseStudyError(
                    f"Timed out waiting for recovery order {recovery_order_id} to sync"
                )

            checkpoint.save_stage(
                "recovery",
                recovery_order_id=recovery_order_id,
            )
            print(f"PASS [recovery] order {recovery_order_id} successfully synced")
        else:
            print("⏩ Skipping [recovery] (already completed)")

        # endregion

        # region Stage 7: Reconciliation of Orders and Webhook State
        if not checkpoint.is_done("reconciliation"):
            print("==> [reconciliation] Checking final state...")

            happy_status = wp(
                env_file,
                env,
                namespace,
                "--user=1",
                "wc",
                "shop_order",
                "get",
                happy_order_id,
                "--field=status",
            ).strip()

            if happy_status != "completed":
                raise CaseStudyError(
                    f"Expected happy order {happy_order_id} status completed; got {happy_status}."
                )

            logs = docker_compose(env_file, env, namespace, "logs", "middleware")
            if f"Synced WooCommerce order {gap_order_id}" in logs:
                raise CaseStudyError(
                    f"Expected no middleware sync for gap order {gap_order_id}; found in logs."
                )

            active_status = wp(
                env_file,
                env,
                namespace,
                "--user=1",
                "wc",
                "webhook",
                "get",
                created_webhook_id,
                "--field=status",
            ).strip()

            if active_status != "active":
                raise CaseStudyError(
                    f"Expected webhook {created_webhook_id} to be active; got {active_status}."
                )

            checkpoint.save_stage("reconciliation")
            print(
                "PASS [reconciliation] Final invariants verified directly via wp and docker compose"
            )
        else:
            print("⏩ Skipping [reconciliation] (already completed)")

        print(f"PASS: Full case study completed in {namespace}")
        print(f"INFO: Run namespace saved in {STATE_FILE}")
        # endregion

        return 0

    except BaseException as error:
        print(
            f"\n⚠️  Run halted or failed: {error}\n"
            f"ℹ️  Environment and state preserved in namespace '{namespace}'.\n"
            f"ℹ️  Simply run 'python3 app.py' to resume, or 'python3 app.py -reset' to clean and restart.",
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
