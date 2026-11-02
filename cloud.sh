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
mkdir -p .reproduction-artifacts
rm -f .reproduction-artifacts/baseline.sql

if [[ "${RESET_REPRO_VOLUMES:-0}" == "1" ]]; then
  docker compose down --volumes --remove-orphans
else
  docker compose down --remove-orphans
fi

docker compose up -d --build --wait db wordpress

wp() {
  docker compose run --rm -T \
    -e WEBHOOK_URL="$WEBHOOK_URL" \
    wpcli wp "$@"
}

if wp core is-installed >/dev/null 2>&1; then
  echo "WordPress is already installed. To reset this repro environment, run:" >&2
  echo "RESET_REPRO_VOLUMES=1 bash create-baseline.sh" >&2
  exit 1
fi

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

status="$(wp eval '$url=getenv("WEBHOOK_URL"); $r=wp_remote_post($url, array("timeout"=>5, "headers"=>array("Content-Type"=>"application/json"), "body"=>"{}")); echo is_wp_error($r) ? "ERROR" : wp_remote_retrieve_response_code($r);')"

if [[ "$status" != "401" ]]; then
  echo "Expected receiver HTTP 401, got $status" >&2
  exit 1
fi

webhook_id="$(wp --user=1 wc webhook create \
  --name='Order created repro' \
  --status=active \
  --topic=order.created \
  --delivery_url="$WEBHOOK_URL" \
  --secret="$WOO_WEBHOOK_SECRET" \
  --porcelain)"

result="$(wp db query --skip-column-names --silent "
SELECT IF(
  (SELECT status FROM wp_wc_webhooks WHERE webhook_id=$webhook_id)='active'
  AND (SELECT failure_count FROM wp_wc_webhooks WHERE webhook_id=$webhook_id)=0
  AND (SELECT COUNT(*) FROM wp_wc_orders)=0
  AND (SELECT COUNT(*) FROM wp_actionscheduler_actions
       WHERE hook='woocommerce_deliver_webhook_async'
       AND status IN ('pending','in-progress'))=0,
  'BASELINE_OK',
  'BASELINE_INVALID'
);")"

if [[ "$result" != "BASELINE_OK" ]]; then
  echo "Baseline check failed: $result" >&2
  exit 1
fi

docker compose exec -T db sh -ec '
  export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"
  exec mysqldump --single-transaction --quick --add-drop-table \
    --user=root "$MYSQL_DATABASE"
' > .reproduction-artifacts/baseline.sql

if [[ ! -s .reproduction-artifacts/baseline.sql ]]; then
  echo "Snapshot is empty." >&2
  exit 1
fi

docker compose exec -T db sh -ec '
  export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"
  mysql --user=root -e "DROP DATABASE IF EXISTS baseline_verify;
    CREATE DATABASE baseline_verify;
    GRANT ALL PRIVILEGES ON baseline_verify.* TO '\''${MYSQL_USER}'\''@'\''%'\'';
    FLUSH PRIVILEGES;"
  mysql --user=root baseline_verify
' < .reproduction-artifacts/baseline.sql

docker compose run --rm -T \
  -e WORDPRESS_DB_NAME=baseline_verify \
  wpcli wp core is-installed

docker compose run --rm -T \
  -e WORDPRESS_DB_NAME=baseline_verify \
  wpcli wp plugin get woocommerce --field=version

restored="$(docker compose run --rm -T \
  -e WORDPRESS_DB_NAME=baseline_verify \
  wpcli wp db query --skip-column-names --silent "
SELECT IF(
  (SELECT COUNT(*) FROM wp_wc_webhooks)=1
  AND (SELECT COUNT(*) FROM wp_wc_webhooks
       WHERE status='active' AND topic='order.created' AND failure_count=0)=1
  AND (SELECT COUNT(*) FROM wp_wc_orders)=0
  AND (SELECT COUNT(*) FROM wp_actionscheduler_actions
       WHERE hook='woocommerce_deliver_webhook_async'
       AND status IN ('pending','in-progress'))=0,
  'RESTORE_OK',
  'RESTORE_INVALID'
);")"

if [[ "$restored" != "RESTORE_OK" ]]; then
  echo "Restore validation failed: $restored" >&2
  exit 1
fi

docker compose exec -T db sh -ec '
  export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"
  mysql --user=root -e "DROP DATABASE baseline_verify"
'

echo "Saved and restore-verified: .reproduction-artifacts/baseline.sql"
