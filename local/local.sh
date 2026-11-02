#!/usr/bin/env bash
set -Eeuo pipefail

cd "$(dirname "$0")"

[[ -f .env ]] || {
	echo "Create .env before running this script." >&2
	exit 1
}

set -a
source .env
set +a

: "${HUBSPOT_RUN_NAMESPACE:?Set HUBSPOT_RUN_NAMESPACE in .env}"
: "${HUBSPOT_SOURCE_NAMESPACE:?Set HUBSPOT_SOURCE_NAMESPACE in .env}"
: "${MYSQL_ROOT_PASSWORD:?Set MYSQL_ROOT_PASSWORD in .env}"
: "${MYSQL_DATABASE:?Set MYSQL_DATABASE in .env}"
: "${MYSQL_USER:?Set MYSQL_USER in .env}"
: "${MYSQL_PASSWORD:?Set MYSQL_PASSWORD in .env}"
: "${WOO_WEBHOOK_SECRET:?Set WOO_WEBHOOK_SECRET in .env}"
: "${HUBSPOT_ACCESS_TOKEN:?Set HUBSPOT_ACCESS_TOKEN in .env}"
: "${HUBSPOT_SOURCE_NAMESPACE:?Set HUBSPOT_SOURCE_NAMESPACE in .env}"
: "${HUBSPOT_STAGE_PROCESSING:?Set HUBSPOT_STAGE_PROCESSING in .env}"
: "${HUBSPOT_STAGE_COMPLETED:?Set HUBSPOT_STAGE_COMPLETED in .env}"

for command in docker curl node jq sha256sum; do
	command -v "$command" >/dev/null 2>&1 || {
		echo "Required command not found: $command" >&2
		exit 1
	}
done

export WEBHOOK_URL="http://middleware:3000/webhooks/woocommerce"
export HUBSPOT_BASE_URL="${HUBSPOT_BASE_PATH:-https://api.hubapi.com}"
export HUBSPOT_RUN_NAMESPACE="baseline"

exec > >(tee "repro-$(date -u +%Y%m%dT%H%M%SZ).txt") 2>&1

wp() {
	local project="$1"
	shift
	docker compose -p "$project" run --rm -T \
		-e WEBHOOK_URL="$WEBHOOK_URL" wpcli wp "$@"
}

if [[ -f .reproduction-artifacts/baseline.sql &&
	-f .reproduction-artifacts/baseline.sql.sha256 &&
	-f .reproduction-artifacts/baseline.manifest &&
	-f .reproduction-artifacts/baseline.sources.sha256 ]]; then

	(cd .reproduction-artifacts && sha256sum --check baseline.sql.sha256)
	sha256sum --check .reproduction-artifacts/baseline.sources.sha256

	grep -Fqx "$(git rev-parse HEAD)" \
		.reproduction-artifacts/baseline.manifest
	grep -Fqx "$(docker image inspect wordpress-repro:7.1.2-woo-11.2.1 --format '{{.Id}}')" \
		.reproduction-artifacts/baseline.manifest
	grep -Fqx "$(docker image inspect woo-hubspot-middleware --format '{{.Id}}')" \
		.reproduction-artifacts/baseline.manifest
	grep -Fqx "$(docker image inspect wpcli:php8.3-trixie --format '{{.Id}}')" \
		.reproduction-artifacts/baseline.manifest
	grep -Fqx "$(docker image inspect mysql:8.4.3 --format '{{.Id}}')" \
		.reproduction-artifacts/baseline.manifest
	grep -Fqx "$(docker image inspect redis:7-alpine --format '{{.Id}}')" \
		.reproduction-artifacts/baseline.manifest

elif [[ -e .reproduction-artifacts/baseline.sql ||
	-e .reproduction-artifacts/baseline.sql.sha256 ||
	-e .reproduction-artifacts/baseline.manifest ||
	-e .reproduction-artifacts/baseline.sources.sha256 ]]; then

	echo "Baseline artifacts are incomplete; refusing to run." >&2
	exit 1

else
	mkdir -p .reproduction-artifacts

	echo "Building the baseline images..."
	docker compose -p baseline config --quiet
	docker compose -p baseline pull db redis
	docker compose -p baseline build wordpress middleware wpcli

	echo "Creating the clean baseline..."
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

	echo "Testing the SQL snapshot restore..."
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

	docker compose -p baseline exec -T db sh -ec '
    export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"
    mysql --user=root -e "DROP DATABASE baseline_verify"
  '

	mv "$temporary_sql" .reproduction-artifacts/baseline.sql

	(
		cd .reproduction-artifacts
		sha256sum baseline.sql >baseline.sql.sha256
	)

	{
		printf 'git_commit=%s\n' "$(git rev-parse HEAD)"
		printf 'wordpress_image=%s\n' \
			"$(docker image inspect wordpress-repro:7.1.2-woo-11.2.1 --format '{{.Id}}')"
		printf 'middleware_image=%s\n' \
			"$(docker image inspect woo-hubspot-middleware --format '{{.Id}}')"
		printf 'wpcli_image=%s\n' \
			"$(docker image inspect wpcli:php8.3-trixie --format '{{.Id}}')"
		printf 'mysql_image=%s\n' \
			"$(docker image inspect mysql:8.4.3 --format '{{.Id}}')"
		printf 'redis_image=%s\n' \
			"$(docker image inspect redis:7-alpine --format '{{.Id}}')"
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
fi

#PHASE-1 Restoration

export HUBSPOT_RUN_NAMESPACE="run-$(date -u +%Y%m%d-%H%M%S)-$$"
docker compose -p "$HUBSPOT_RUN_NAMESPACE" config --quiet
docker compose -p "$HUBSPOT_RUN_NAMESPACE" up -d --wait db redis

echo "Restoring the baseline into the fresh run database..."
docker compose -p "$HUBSPOT_RUN_NAMESPACE" exec -T db sh -ec '
  export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"
  exec mysql --user=root "$MYSQL_DATABASE"
' <.reproduction-artifacts/baseline.sql

docker compose -p "$HUBSPOT_RUN_NAMESPACE" up -d --wait wordpress middleware

run_started=1
cleanup_run() {
	result=$?
	if [[ "${run_started:-0}" == "1" && "$result" == "0" ]]; then
		docker compose -p "$HUBSPOT_RUN_NAMESPACE" down --volumes --remove-orphans
	elif [[ "${run_started:-0}" == "1" ]]; then
		echo "Run failed; preserving $HUBSPOT_RUN_NAMESPACE for inspection." >&2
	fi
}
trap cleanup_run EXIT

wp "$HUBSPOT_RUN_NAMESPACE" core is-installed >/dev/null || {
	echo "Restored WordPress database is not installed." >&2
	exit 1
}

echo "Waiting for middleware to reject an unsigned request..."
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

webhook_id="$(wp "$HUBSPOT_RUN_NAMESPACE" --user=1 wc webhook create \
	--name="case study order created" \
	--status=active --topic=order.created \
	--delivery_url="$WEBHOOK_URL" \
	--secret="$WOO_WEBHOOK_SECRET" --porcelain)"

wp "$HUBSPOT_RUN_NAMESPACE" --user=1 wc webhook create \
	--name="case study order updated" \
	--status=active --topic=order.updated \
	--delivery_url="$WEBHOOK_URL" \
	--secret="$WOO_WEBHOOK_SECRET" --porcelain >/dev/null

wp "$HUBSPOT_RUN_NAMESPACE" --user=1 wc webhook create \
	--name="case study order deleted" \
	--status=active --topic=order.deleted \
	--delivery_url="$WEBHOOK_URL" \
	--secret="$WOO_WEBHOOK_SECRET" --porcelain >/dev/null

order_email="case-${HUBSPOT_RUN_NAMESPACE}@example.com"
billing="$(jq -cn --arg email "$order_email" \
	'{email:$email,first_name:"Case",last_name:"Study"}')"

order_id="$(wp "$HUBSPOT_RUN_NAMESPACE" --user=1 wc shop_order create \
	--status=processing --billing="$billing" --porcelain)"

wp "$HUBSPOT_RUN_NAMESPACE" action-scheduler run \
	--hooks=woocommerce_deliver_webhook_async >/dev/null

identity="$(node scripts/assert-hubspot-state.js \
	created "$order_id" "$order_email" "42.50" "$HUBSPOT_STAGE_PROCESSING")"
IFS=$'\t' read -r deal_id contact_id <<<"$identity"

[[ -n "$deal_id" && -n "$contact_id" ]] || {
	echo "Create assertion did not return HubSpot deal/contact IDs." >&2
	exit 1
}

wp "$HUBSPOT_RUN_NAMESPACE" --user=1 wc shop_order update "$order_id" \
	--status=completed >/dev/null
wp "$HUBSPOT_RUN_NAMESPACE" action-scheduler run \
	--hooks=woocommerce_deliver_webhook_async >/dev/null
node scripts/assert-hubspot-state.js \
	updated "$order_id" "$deal_id" "$HUBSPOT_STAGE_COMPLETED"

docker compose -p "$HUBSPOT_RUN_NAMESPACE" run --rm -T \
	-e "ORDER_ID=$order_id" \
	-e WEBHOOK_URL="$WEBHOOK_URL" \
	wpcli wp eval '
$order = wc_get_order((int) getenv("ORDER_ID"));
if (!$order) {
  WP_CLI::error("Order not found after creation.");
}
$order->set_total("42.50");
$order->save();
'

wp "$HUBSPOT_RUN_NAMESPACE" action-scheduler run \
	--hooks=woocommerce_deliver_webhook_async >/dev/null
node scripts/assert-hubspot-state.js \
	deleted "$order_id" "$deal_id" "$contact_id"

SIMULATE_CRASH=true docker compose -p "$HUBSPOT_RUN_NAMESPACE" up -d middleware
for i in {1..5}; do
	wp "$HUBSPOT_RUN_NAMESPACE" --user=1 wc shop_order create --status=processing --porcelain >/dev/null
	wp "$HUBSPOT_RUN_NAMESPACE" action-scheduler run --hooks=woocommerce_deliver_webhook_async >/dev/null 2>&1 || true
done
webhook_status="$(wp "$HUBSPOT_RUN_NAMESPACE" --user=1 wc webhook get 1 --field=status)"
[[ "$webhook_status" == "disabled" ]] || {
	echo "Expected webhook status to be disabled, got: $webhook_status" >&2
	exit 1
}
echo "PASS: run=$"$HUBSPOT_RUN_NAMESPACE" order=$order_id deal=$deal_id contact=$contact_id"
