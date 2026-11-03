#!/usr/bin/env bash

set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"

# cd "$(dirname -- "$0")"

MODE="${1:-}"

if [[ -z "$MODE" ]]; then
	echo "Usage: ./local.sh [mock|real] [phase]"
	echo "Examples:"
	echo "  ./local.sh mock"
	echo "  ./local.sh real"
	exit 1
fi

case "$MODE" in
mock)
	echo "Mock mode: using WireMock + integration test setup"
	export ENV_FILE=.env.mock
	export HUBSPOT_BASE_URL=http://host.docker.internal:8080
	export HUBSPOT_ASSERT_BASE_URL=http://127.0.0.1:8080
	export HUBSPOT_ACCESS_TOKEN=mock-token

	"$PROJECT_ROOT/node_modules/.bin/jest" \
		--rootDir="$PROJECT_ROOT" \
		--runTestsByPath "$PROJECT_ROOT/__tests__/integration.test.cjs"
	exit 0
	;;
real)
	echo "using real HubSpot dev API"
	export ENV_FILE=.env.real
	;;
*)
	echo "Usage: $0 [mock|real]"
	exit 1
	;;
esac

ENV_FILE="${ENV_FILE:-.env}"

if [[ ! -f "$ENV_FILE" ]]; then
	echo "Environment file not found: $ENV_FILE" >&2
	exit 1
fi

set -a
source "$ENV_FILE"
set +a
PHASE="${2:-all}"

STATE_FILE=".run-state.env"
[[ -f "$STATE_FILE" ]] && source "$STATE_FILE"

save_state() {
	cat >"$STATE_FILE" <<EOF
HUBSPOT_RUN_NAMESPACE="${HUBSPOT_RUN_NAMESPACE:-}"
CREATED_WEBHOOK_ID="${CREATED_WEBHOOK_ID:-}"
HAPPY_PATH_ORDER_ID="${HAPPY_PATH_ORDER_ID:-}"
HAPPY_PATH_DEAL_ID="${HAPPY_PATH_DEAL_ID:-}"
HAPPY_PATH_CONTACT_ID="${HAPPY_PATH_CONTACT_ID:-}"
GAP_ORDER_ID="${GAP_ORDER_ID:-}"
RECOVERY_ORDER_ID="${RECOVERY_ORDER_ID:-}"
EOF
}

: "${HUBSPOT_SOURCE_NAMESPACE:?Set HUBSPOT_SOURCE_NAMESPACE in $ENV_FILE}"
: "${MYSQL_ROOT_PASSWORD:?Set MYSQL_ROOT_PASSWORD in $ENV_FILE}"
: "${MYSQL_DATABASE:?Set MYSQL_DATABASE in $ENV_FILE}"
: "${MYSQL_USER:?Set MYSQL_USER in $ENV_FILE}"
: "${MYSQL_PASSWORD:?Set MYSQL_PASSWORD in $ENV_FILE}"
: "${WOO_WEBHOOK_SECRET:?Set WOO_WEBHOOK_SECRET in $ENV_FILE}"
: "${HUBSPOT_ACCESS_TOKEN:?Set HUBSPOT_ACCESS_TOKEN in $ENV_FILE}"
: "${HUBSPOT_STAGE_PROCESSING:?Set HUBSPOT_STAGE_PROCESSING in $ENV_FILE}"
: "${HUBSPOT_STAGE_COMPLETED:?Set HUBSPOT_STAGE_COMPLETED in $ENV_FILE}"

for cmd in docker curl node jq sha256sum; do
	command -v "$cmd" >/dev/null 2>&1 || {
		echo "Required command not found: $cmd" >&2
		exit 1
	}
done

export WEBHOOK_URL="http://middleware:3000/webhooks/woocommerce"
export HUBSPOT_BASE_URL="${HUBSPOT_BASE_URL:-${HUBSPOT_BASE_PATH:-https://api.hubapi.com}}"

[[ -t 1 ]] && exec > >(tee "../nogit/repro-$(date -u +%Y%m%dT%H%M%SZ).txt") 2>&1

# ---------------------------------------------------------------------------
# 2. Helpers & Assertions
# ---------------------------------------------------------------------------
wp() {
	local project="$1"
	shift
	docker compose -p "$project" run --rm -T \
		-e WEBHOOK_URL="$WEBHOOK_URL" wpcli wp "$@"
}

assert_created() { node ./assert-hubspot-state.js created "$@"; }
assert_updated() { node ./assert-hubspot-state.js updated "$@"; }
assert_missing() { node ./assert-hubspot-state.js missing "$@"; }

# ---------------------------------------------------------------------------
# 3. Phase Implementations
# ---------------------------------------------------------------------------
phase_baseline() {
	echo "==> [baseline] Checking baseline artifacts..."

	if [[ -f .reproduction-artifacts/baseline.sql &&
		-f .reproduction-artifacts/baseline.sql.sha256 &&
		-f .reproduction-artifacts/baseline.manifest &&
		-f .reproduction-artifacts/baseline.sources.sha256 ]]; then

		(cd .reproduction-artifacts && sha256sum --check baseline.sql.sha256)
		echo "PASS [baseline] sql checksum verified"

		sha256sum --check .reproduction-artifacts/baseline.sources.sha256
		echo "PASS [baseline] source file checksums verified"

		grep -Fqx "$(git rev-parse HEAD)" .reproduction-artifacts/baseline.manifest
		echo "PASS [baseline] git commit matches manifest"

		grep -Fqx "$(docker image inspect wordpress-repro:7.1.2-woo-11.2.1 --format '{{.Id}}')" .reproduction-artifacts/baseline.manifest
		grep -Fqx "$(docker image inspect woo-hubspot-middleware --format '{{.Id}}')" .reproduction-artifacts/baseline.manifest
		grep -Fqx "$(docker image inspect wpcli:php8.3-trixie --format '{{.Id}}')" .reproduction-artifacts/baseline.manifest
		grep -Fqx "$(docker image inspect mysql:8.4.3 --format '{{.Id}}')" .reproduction-artifacts/baseline.manifest
		grep -Fqx "$(docker image inspect redis:7-alpine --format '{{.Id}}')" .reproduction-artifacts/baseline.manifest
		echo "PASS [baseline] all image digests verified"

	elif [[ -e .reproduction-artifacts/baseline.sql ||
		-e .reproduction-artifacts/baseline.sql.sha256 ||
		-e .reproduction-artifacts/baseline.manifest ||
		-e .reproduction-artifacts/baseline.sources.sha256 ]]; then

		echo "Baseline artifacts are incomplete; refusing to run." >&2
		exit 1

	else
		mkdir -p .reproduction-artifacts

		echo "==> [baseline] Building images..."
		docker compose -p baseline config --quiet
		docker compose -p baseline pull db redis
		docker compose -p baseline build wordpress middleware wpcli
		echo "PASS [baseline] images built"

		echo "==> [baseline] Installing WordPress + WooCommerce..."
		docker compose -p baseline down --volumes --remove-orphans >/dev/null 2>&1 || true
		docker compose -p baseline up -d --wait db wordpress

		installed=0
		for attempt in {1..30}; do
			if wp baseline core is-installed >/dev/null 2>&1; then
				installed=1
				break
			fi

			if wp baseline core install \
				--url=http://localhost:8080 \
				--title="WooCommerce case-study baseline" \
				--admin_user=repro-admin \
				--admin_password=local-test-password \
				--admin_email=repro@example.test \
				--skip-email >/dev/null 2>&1; then
				installed=1
				break
			fi

			sleep 2
		done

		[[ "$installed" == "1" ]] || {
			echo "WordPress installation did not complete." >&2
			exit 1
		}

		wp baseline core is-installed
		wp baseline plugin activate woocommerce >/dev/null
		wp baseline wc hpos enable >/dev/null
		echo "PASS [baseline] WordPress and WooCommerce installed"

		baseline_state="$(wp baseline db query --skip-column-names --silent "
      SELECT IF(
        (SELECT COUNT(*) FROM wp_wc_orders)=0
        AND (SELECT COUNT(*) FROM wp_wc_webhooks)=0
        AND (SELECT COUNT(*) FROM wp_actionscheduler_actions
             WHERE hook='woocommerce_deliver_webhook_async'
             AND status IN ('pending','in-progress'))=0,
        'BASELINE_OK',
        'BASELINE_INVALID'
      );
    ")"

		[[ "$baseline_state" == "BASELINE_OK" ]] || {
			echo "Baseline is not clean: $baseline_state" >&2
			exit 1
		}
		echo "PASS [baseline] database state is clean"

		temporary_sql="$(mktemp .reproduction-artifacts/baseline.sql.XXXXXX)"
		docker compose -p baseline exec -T db sh -ec '
      export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"
      exec mysqldump --single-transaction --quick --add-drop-table \
        --user=root "$MYSQL_DATABASE"
    ' >"$temporary_sql"

		[[ -s "$temporary_sql" ]] || {
			echo "Generated baseline SQL is empty." >&2
			exit 1
		}
		echo "PASS [baseline] sql snapshot exported"

		echo "==> [baseline] Verifying SQL snapshot restore..."
		docker compose -p baseline exec -T db sh -ec '
      export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"
      mysql --user=root -e "CREATE DATABASE baseline_verify"
      mysql --user=root baseline_verify
    ' <"$temporary_sql"

		restored_orders="$(docker compose -p baseline exec -T db sh -ec '
      export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"
      mysql --user=root --batch --skip-column-names \
        baseline_verify -e "SELECT COUNT(*) FROM wp_wc_orders"
    ')"
		restored_webhooks="$(docker compose -p baseline exec -T db sh -ec '
      export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"
      mysql --user=root --batch --skip-column-names \
        baseline_verify -e "SELECT COUNT(*) FROM wp_wc_webhooks"
    ')"

		[[ "$restored_orders" == "0" && "$restored_webhooks" == "0" ]] || {
			echo "Restored snapshot contains orders or webhooks." >&2
			exit 1
		}
		echo "PASS [baseline] sql snapshot restore verified"

		docker compose -p baseline exec -T db sh -ec '
      export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"
      mysql --user=root -e "DROP DATABASE baseline_verify"
    '

		mv "$temporary_sql" .reproduction-artifacts/baseline.sql
		(cd .reproduction-artifacts && sha256sum baseline.sql >baseline.sql.sha256)

		{
			git rev-parse HEAD
			docker image inspect wordpress-repro:7.1.2-woo-11.2.1 --format '{{.Id}}'
			docker image inspect woo-hubspot-middleware --format '{{.Id}}'
			docker image inspect wpcli:php8.3-trixie --format '{{.Id}}'
			docker image inspect mysql:8.4.3 --format '{{.Id}}'
			docker image inspect redis:7-alpine --format '{{.Id}}'
		} >.reproduction-artifacts/baseline.manifest

		sha256sum \
			compose.yml \
			./middleware/index.js \
			./middleware/Dockerfile \
			package-lock.json \
			./wordpress/Dockerfile \
			./wordpress/mu-plugins/repro-test.php \
			./wpcli/Dockerfile \
			>.reproduction-artifacts/baseline.sources.sha256

		docker compose -p baseline down --volumes --remove-orphans
		echo "PASS [baseline] baseline snapshot created and recorded"
	fi

	save_state
}

phase_restore() {
	echo "==> [restore] Starting fresh run environment..."

	HUBSPOT_RUN_NAMESPACE="run-$(date -u +%Y%m%d-%H%M%S)-$$"
	export HUBSPOT_RUN_NAMESPACE

	docker compose -p "$HUBSPOT_RUN_NAMESPACE" config --quiet
	docker compose -p "$HUBSPOT_RUN_NAMESPACE" up -d --wait db redis

	echo "==> [restore] Restoring baseline SQL snapshot..."
	docker compose -p "$HUBSPOT_RUN_NAMESPACE" exec -T db sh -ec '
    export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"
    exec mysql --user=root "$MYSQL_DATABASE"
  ' <.reproduction-artifacts/baseline.sql

	docker compose -p "$HUBSPOT_RUN_NAMESPACE" up -d --wait wordpress middleware

	cleanup_run() {
		result=$?
		if [[ "${run_started:-0}" == "1" && "$result" == "0" ]]; then
			:
		elif [[ "${run_started:-0}" == "1" ]]; then
			echo "Run failed; preserving $HUBSPOT_RUN_NAMESPACE for inspection." >&2
		fi
	}
	wp "$HUBSPOT_RUN_NAMESPACE" core is-installed >/dev/null || {
		echo "Restored WordPress database is not installed." >&2
		exit 1
	}
	echo "PASS [restore] WordPress database restored cleanly"

	echo "==> [restore] Waiting for middleware to reject unsigned requests..."
	status=""
	for attempt in {1..30}; do
		status="$(wp "$HUBSPOT_RUN_NAMESPACE" eval '
      $response = wp_remote_post(getenv("WEBHOOK_URL"), array(
        "timeout" => 5,
        "headers" => array("Content-Type" => "application/json"),
        "body" => "{}"
      ));
      echo is_wp_error($response)
        ? "ERROR"
        : wp_remote_retrieve_response_code($response);
    ' 2>/dev/null || true)"

		[[ "$status" == "401" ]] && break
		sleep 2
	done

	[[ "$status" == "401" ]] || {
		echo "Expected unsigned request to return 401; got $status" >&2
		exit 1
	}
	echo "PASS [restore] middleware is live and rejects unsigned requests with 401"

	save_state
}

phase_happy_path() {
	echo "==> [happy-path] Registering WooCommerce webhooks..."

	created_webhook_id="$(wp "$HUBSPOT_RUN_NAMESPACE" --user=1 wc webhook create \
		--name="case study order created" \
		--status=active --topic=order.created \
		--delivery_url="$WEBHOOK_URL" \
		--secret="$WOO_WEBHOOK_SECRET" --porcelain)"

	wp "$HUBSPOT_RUN_NAMESPACE" --user=1 wc webhook create \
		--name="case study order updated" \
		--status=active --topic=order.updated \
		--delivery_url="$WEBHOOK_URL" \
		--secret="$WOO_WEBHOOK_SECRET" --porcelain >/dev/null

	echo "PASS [happy-path] webhooks registered (created_id=$created_webhook_id)"

	# 1. Create order
	order_email="happy-path-${HUBSPOT_RUN_NAMESPACE}@example.com"
	billing="$(jq -cn --arg email "$order_email" '{email:$email,first_name:"Happy",last_name:"Path"}')"
	order_id="$(wp "$HUBSPOT_RUN_NAMESPACE" --user=1 wc shop_order create --status=processing --billing="$billing" --porcelain)"

	wp "$HUBSPOT_RUN_NAMESPACE" action-scheduler run --hooks=woocommerce_deliver_webhook_async >/dev/null

	identity="$(assert_created "$order_id" "$order_email" "0.00" "$HUBSPOT_STAGE_PROCESSING")"
	IFS=$'\t' read -r deal_id contact_id <<<"$identity"

	[[ -n "$deal_id" && -n "$contact_id" ]] || {
		echo "Create assertion did not return HubSpot deal/contact IDs." >&2
		exit 1
	}
	echo "PASS [happy-path] order created: woo=$order_id hubspot_deal=$deal_id hubspot_contact=$contact_id"

	# 2. Update order
	wp "$HUBSPOT_RUN_NAMESPACE" --user=1 wc shop_order update "$order_id" --status=completed >/dev/null
	wp "$HUBSPOT_RUN_NAMESPACE" action-scheduler run --hooks=woocommerce_deliver_webhook_async >/dev/null

	assert_updated "$order_id" "$deal_id" "$HUBSPOT_STAGE_COMPLETED"
	echo "PASS [happy-path] order updated: deal stage transitioned to COMPLETED"

	export HAPPY_PATH_ORDER_ID="$order_id"
	export HAPPY_PATH_DEAL_ID="$deal_id"
	export HAPPY_PATH_CONTACT_ID="$contact_id"
	export CREATED_WEBHOOK_ID="$created_webhook_id"

	save_state
}

phase_outage() {
	echo "==> [outage] Inducing middleware crash (simulating failed redeployment)..."
	SIMULATE_CRASH=true docker compose -p "$HUBSPOT_RUN_NAMESPACE" up -d middleware

	echo "==> [outage] Dispatching 6 orders to exceed WooCommerce failure threshold..."
	for i in {1..7}; do
		trigger_email="outage-trigger-${i}-${HUBSPOT_RUN_NAMESPACE}@example.com"
		trigger_billing="$(jq -cn --arg email "$trigger_email" '{email:$email,first_name:"Outage",last_name:"Trigger"}')"
		wp "$HUBSPOT_RUN_NAMESPACE" --user=1 wc shop_order create --status=processing --billing="$trigger_billing" --porcelain >/dev/null
		wp "$HUBSPOT_RUN_NAMESPACE" action-scheduler run --hooks=woocommerce_deliver_webhook_async >/dev/null 2>&1 || true

		failure_count="$(wp "$HUBSPOT_RUN_NAMESPACE" db query \
			--skip-column-names --silent \
			"SELECT failure_count FROM wp_wc_webhooks WHERE webhook_id=$CREATED_WEBHOOK_ID;")"
		echo "  order $i dispatched — webhook failure_count=$failure_count"
	done

	webhook_status="$(wp "$HUBSPOT_RUN_NAMESPACE" --user=1 wc webhook get "$CREATED_WEBHOOK_ID" --field=status)"
	[[ "$webhook_status" == "disabled" ]] || {
		echo "Expected webhook to be disabled; got: $webhook_status" >&2
		exit 1
	}
	echo "PASS [outage] WooCommerce auto-disabled webhook after repeated failures"

	# Create order while webhook is disabled (data gap)
	echo "==> [outage] Creating orders during disabled period (data gap)..."
	gap_email="during-outage-${HUBSPOT_RUN_NAMESPACE}@example.com"
	gap_billing="$(jq -cn --arg email "$gap_email" '{email:$email,first_name:"During",last_name:"Outage"}')"
	gap_order_id="$(wp "$HUBSPOT_RUN_NAMESPACE" --user=1 wc shop_order create --status=processing --billing="$gap_billing" --porcelain)"
	wp "$HUBSPOT_RUN_NAMESPACE" action-scheduler run --hooks=woocommerce_deliver_webhook_async >/dev/null 2>&1 || true
	echo "  gap order created in Woo: $gap_order_id (no webhook dispatched)"

	# Recover middleware
	echo "==> [outage] Recovering middleware service..."
	SIMULATE_CRASH=false docker compose -p "$HUBSPOT_RUN_NAMESPACE" up -d middleware

	# Reactivate webhook
	wp "$HUBSPOT_RUN_NAMESPACE" --user=1 wc webhook update "$CREATED_WEBHOOK_ID" --status=active >/dev/null
	echo "PASS [outage] middleware recovered and webhook re-activated"

	# Post-recovery order
	echo "==> [outage] Creating post-recovery order to verify sync restored..."
	recovery_email="post-recovery-${HUBSPOT_RUN_NAMESPACE}@example.com"
	recovery_billing="$(jq -cn --arg email "$recovery_email" '{email:$email,first_name:"Post",last_name:"Recovery"}')"
	recovery_order_id="$(wp "$HUBSPOT_RUN_NAMESPACE" --user=1 wc shop_order create --status=processing --billing="$recovery_billing" --porcelain)"
	wp "$HUBSPOT_RUN_NAMESPACE" action-scheduler run --hooks=woocommerce_deliver_webhook_async >/dev/null

	recovery_identity="$(assert_created "$recovery_order_id" "$recovery_email" "0.00" "$HUBSPOT_STAGE_PROCESSING")"
	echo "PASS [outage] post-recovery order synced to HubSpot: $recovery_identity"

	export GAP_ORDER_ID="$gap_order_id"
	export RECOVERY_ORDER_ID="$recovery_order_id"
	save_state
}

phase_reconcile() {
	echo "==> [reconcile] Auditing data gap between WooCommerce and HubSpot..."

	printf "\n%-40s %-18s %-18s %s\n" "EMAIL" "WOO ORDER" "HUBSPOT DEAL" "RESULT"
	printf "%-40s %-18s %-18s %s\n" "$(printf '%.0s-' {1..40})" "$(printf '%.0s-' {1..18})" "$(printf '%.0s-' {1..18})" "------"

	# Happy-path order: must exist
	assert_created "$HAPPY_PATH_ORDER_ID" "happy-path-${HUBSPOT_RUN_NAMESPACE}@example.com" "0.00" "$HUBSPOT_STAGE_COMPLETED" >/dev/null
	printf "%-40s %-18s %-18s %s\n" "happy-path-...@example.com" "$HAPPY_PATH_ORDER_ID" "$HAPPY_PATH_DEAL_ID" "OK — SYNCED"

	# Gap order: must be ABSENT (verifies silent data loss)
	assert_missing "$GAP_ORDER_ID"
	printf "%-40s %-18s %-18s %s\n" "during-outage-...@example.com" "$GAP_ORDER_ID" "(none)" "DATA GAP — MISSING IN HUBSPOT"

	# Post-recovery order: must exist
	assert_created "$RECOVERY_ORDER_ID" "post-recovery-${HUBSPOT_RUN_NAMESPACE}@example.com" "0.00" "$HUBSPOT_STAGE_PROCESSING" >/dev/null
	printf "%-40s %-18s %-18s %s\n" "post-recovery-...@example.com" "$RECOVERY_ORDER_ID" "(verified)" "OK — SYNCED"

	printf "\n"
	echo "PASS [reconcile] data audit complete — gap orders confirmed missing, live orders confirmed synced"
}

# ---------------------------------------------------------------------------
# 4. Entrypoint Router
# ---------------------------------------------------------------------------
case "$PHASE" in
baseline)
	phase_baseline
	echo "DONE: baseline phase complete."
	;;
restore)
	phase_restore
	echo "DONE: restore phase complete. Run namespace: $HUBSPOT_RUN_NAMESPACE"
	;;
happy-path)
	phase_happy_path
	echo "DONE: happy-path phase complete."
	;;
outage)
	phase_outage
	echo "DONE: outage phase complete."
	;;
reconcile)
	phase_reconcile
	echo "DONE: reconcile phase complete."
	;;
cleanup)
	if [[ -n "${HUBSPOT_RUN_NAMESPACE:-}" ]]; then
		docker compose -p "$HUBSPOT_RUN_NAMESPACE" down --volumes --remove-orphans
	fi
	rm -f "$STATE_FILE"
	echo "DONE: test run environment cleaned up."
	;;
all)
	phase_baseline
	phase_restore
	phase_happy_path
	phase_outage
	phase_reconcile
	echo ""
	echo "PASS: run=$HUBSPOT_RUN_NAMESPACE order=$HAPPY_PATH_ORDER_ID deal=$HAPPY_PATH_DEAL_ID contact=$HAPPY_PATH_CONTACT_ID"
	;;
*)
	echo "Unknown phase: $PHASE" >&2
	echo "Usage: $0 [baseline|restore|happy-path|outage|reconcile|cleanup|all]" >&2
	exit 1
	;;
esac
