#!/usr/bin/env bash
set -euo pipefail

if [[ ! -f .env ]]; then
	echo "Run this from the project root and create .env first." >&2
	exit 1
fi

set -a
source .env
set +a

: "${MYSQL_ROOT_PASSWORD:?Set MYSQL_ROOT_PASSWORD in .env}"
: "${MYSQL_DATABASE:?Set MYSQL_DATABASE in .env}"
: "${MYSQL_USER:?Set MYSQL_USER in .env}"
: "${MYSQL_PASSWORD:?Set MYSQL_PASSWORD in .env}"
: "${WEBHOOK_URL:?Set WEBHOOK_URL in .env}"
: "${WOO_WEBHOOK_SECRET:?Set WOO_WEBHOOK_SECRET in .env}"

docker compose config --quiet
docker compose down --volumes --remove-orphans

docker compose up -d --build --wait db wordpress

wp() {
	docker compose run --rm -T \
		-e WEBHOOK_URL="$WEBHOOK_URL" \
		wpcli wp "$@"
}
installed=0
for i in {1..30}; do
	if wp core install \
		--url=http://localhost:8080 \
		--title="WooCommerce webhook repro" \
		--admin_user=repro-admin \
		--admin_password=local-test-password \
		--admin_email=repro@example.test \
		--skip-email >/dev/null 2>&1; then
		installed=1
		break
	fi
	sleep 2
done

if [[ "$installed" != "1" ]]; then
	echo "WordPress installation did not complete." >&2
	exit 1
fi

wp core is-installed
wp plugin activate woocommerce
wp wc hpos enable
wp wc hpos status

status="$(wp eval '
$url=getenv("WEBHOOK_URL"); 
$r=wp_remote_post($url, array(
	"timeout"=>5, 
	"headers"=>array("Content-Type"=>"application/json"), 
	"body"=>"{}"
)); 
echo is_wp_error($r) ? "ERROR" : wp_remote_retrieve_response_code($r);
')"

if [[ "$status" != "401" ]]; then
	echo "Expected receiver HTTP 401, got $status" >&2
	exit 1
fi

echo "run_at=$(date -u +%FT%TZ)"
echo "woocommerce=$(wp plugin get woocommerce --field=version)"
echo "wordpress=$(wp core version)"
echo "hpos=$(wp option get woocommerce_custom_orders_table_enabled)"
echo "middleware_image=$(docker compose -p local images middleware --format json | jq -r '.[0].ID')"
echo "middleware_commit=$(curl -s "$MIDDLEWARE_URL/health" | jq -r .commit)"
echo "webhook_url=$WEBHOOK_URL"
echo "orders_per_run=$ORDERS"
echo "secret_sha=$(printf %s "$WOO_WEBHOOK_SECRET" | sha256sum | cut -c1-8)"

webhook_id="$(wp --user=1 wc webhook create \
	--name='Order created repro' \
	--status=active \
	--topic=order.created \
	--delivery_url="$WEBHOOK_URL" \
	--secret="$WOO_WEBHOOK_SECRET" \
	--porcelain)"

result="$(
	wp db query --skip-column-names --silent "
SELECT IF(
  (SELECT status FROM wp_wc_webhooks WHERE webhook_id=$webhook_id)='active'
  AND (SELECT failure_count FROM wp_wc_webhooks WHERE webhook_id=$webhook_id)=0
  AND (SELECT COUNT(*) FROM wp_wc_orders)=0
  AND (SELECT COUNT(*) FROM wp_actionscheduler_actions
       WHERE hook='woocommerce_deliver_webhook_async'
       AND status IN ('pending','in-progress'))=0,
  'BASELINE_OK',
  'BASELINE_INVALID'
);"
)"

if [[ "$result" != "BASELINE_OK" ]]; then
	echo "Baseline check failed: $result" >&2
	exit 1
fi

echo "clean woocommerce webhook baseline created successfully"

#!/usr/bin/env bash
set -euo pipefail

set -a
source .env
set +a

wp() { docker compose -p local run --rm -T -e WEBHOOK_URL="$WEBHOOK_URL" wpcli wp "$@"; }

# ── 1. Clean environment ──────────────────────────────────────────────────────
echo "[1/3] Rebuilding clean environment..."
docker compose -p local down --volumes --remove-orphans
docker compose -p local up -d --build --wait db wordpress middleware
echo "      Services up."

for i in {1..30}; do
	if wp core is-installed; then
		echo "WordPress already installed."
		break
	fi

	if wp core install \
		--url=http://localhost:8080 \
		--title=Repro \
		--admin_user=admin \
		--admin_password=admin \
		--admin_email=a@a.com \
		--skip-email; then
		echo "WordPress installed successfully."
		break
	fi

	if [[ "$i" -eq 30 ]]; then
		echo "WordPress installation failed after 30 attempts."
		exit 1
	fi

	echo "Waiting for WordPress/database (attempt $i/30)..."
	sleep 2
done

wp core is-installed || {
	echo "WordPress is not installed."
	exit 1
}

wp plugin activate woocommerce >/dev/null
wp wc hpos enable >/dev/null
echo "      WooCommerce $(wp plugin get woocommerce --field=version) + HPOS enabled."

docker compose -p local exec -T wordpress tee /var/www/html/wp-content/mu-plugins/allow-local.php >/dev/null <<'EOF'
<?php
add_filter("http_request_host_is_external", "__return_true");
add_filter("http_request_safe_ports", function($p) { $p[]=3000; return $p; });
add_filter("http_request_args", function($a) { $a["reject_unsafe_urls"]=false; return $a; });
EOF

webhook_id="$(wp --user=1 wc webhook create \
	--name="Order created" --status=active --topic=order.created \
	--delivery_url="$WEBHOOK_URL" --secret="$WOO_WEBHOOK_SECRET" \
	--porcelain)"
echo "      Webhook created (id=$webhook_id, url=$WEBHOOK_URL)."

# ── 2. Baseline check ─────────────────────────────────────────────────────────
echo ""
echo "[2/3] Checking baseline state..."
result="$(wp db query --skip-column-names --silent "
SELECT IF(
  (SELECT status FROM wp_wc_webhooks WHERE webhook_id=$webhook_id)='active'
  AND (SELECT failure_count FROM wp_wc_webhooks WHERE webhook_id=$webhook_id)=0
  AND (SELECT COUNT(*) FROM wp_wc_orders)=0
  AND (SELECT COUNT(*) FROM wp_actionscheduler_actions
       WHERE hook='woocommerce_deliver_webhook_async'
       AND status IN ('pending','in-progress'))=0,
  'BASELINE_OK', 'BASELINE_INVALID'
);")"

echo "      $result"
if [[ "$result" != "BASELINE_OK" ]]; then
	echo "Baseline invalid. Aborting." >&2
	exit 1
fi

# ── 3. Run test + print final result ─────────────────────────────────────────
echo ""
echo "[3/3] Running 8 orders..."
for i in {1..8}; do
	wp --user=1 wc shop_order create --status=processing \
		--billing='{"email":"test@test.com"}' >/dev/null
	wp action-scheduler run --hooks=woocommerce_deliver_webhook_async >/dev/null
	wp db query --skip-column-names --silent \
		"SELECT CONCAT('      order=$i  status=', status, '  failure_count=', failure_count) FROM wp_wc_webhooks WHERE webhook_id=$webhook_id;"
done

echo ""
echo "── RESULT ───────────────────────────────────────────────────────────────"
wp db query --skip-column-names "SELECT 'webhook' AS entity, status, failure_count AS value FROM wp_wc_webhooks WHERE webhook_id=$webhook_id;"
wp db query --skip-column-names "SELECT 'orders_created' AS entity, COUNT(*) AS count, NULL FROM wp_wc_orders;"
wp db query --skip-column-names "SELECT 'action_scheduler' AS entity, status, COUNT(*) FROM wp_actionscheduler_actions WHERE hook='woocommerce_deliver_webhook_async' GROUP BY status;"
