#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_ROOT"

RESOURCE_GROUP="${RESOURCE_GROUP:-woo-hubspot-run-$(date -u +%Y%m%d%H%M%S)-$$}"
LOCATION="${LOCATION:-centralindia}"
VM_NAME="${VM_NAME:-woo-case-study}"

ADMIN_USER="azureuser"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/woo-case-study}"
REMOTE_DIR="/home/$ADMIN_USER/woo-hubspot-middleware"

RESOURCE_GROUP_CREATED=0
KEEP_AZURE_RESOURCES="${KEEP_AZURE_RESOURCES:-0}"
cleanup() {
	local run_status=$?
	trap - EXIT
	if [[ "$RESOURCE_GROUP_CREATED" == 1 && "$KEEP_AZURE_RESOURCES" != 1 ]]; then
		echo "Deleting Azure resource group $RESOURCE_GROUP and its resources..."

		if az group delete --name "$RESOURCE_GROUP" --yes; then
			echo "Azure resource group deleted."
		else
			echo "WARNING: Azure resource group deletion failed; delete $RESOURCE_GROUP manually." >&2
			echo "Preserving Azure resource group: $RESOURCE_GROUP"

			[[ "$run_status" != 0 ]] || run_status=1
		fi

	fi

	exit "$run_status"
}

trap cleanup EXIT

[[ -f .env ]] || {
	echo "Missing .env; configure HubSpot credentials first." >&2
	exit 1
}

eval "$(python3 -c 'import shlex; from utils import load_env_file; from pathlib import Path; print("\n".join(f"{k}={shlex.quote(v)}" for k,v in load_env_file(Path(".env")).items()))')"

GITHUB_REPO="${GITHUB_REPO:?Set GITHUB_REPO to your GitHub repository URL}"
GITHUB_BRANCH="${GITHUB_BRANCH:-main}"

: "${HUBSPOT_ACCESS_TOKEN:?Set HUBSPOT_ACCESS_TOKEN in .env}"
: "${WOOCOMMERCE_WEBHOOK_SECRET:?Set WOOCOMMERCE_WEBHOOK_SECRET in .env}"
: "${HUBSPOT_BASE_URL:?Set HUBSPOT_BASE_URL in .env}"

mkdir -p "$(dirname "$SSH_KEY")"

if [[ ! -f "$SSH_KEY" ]]; then
	ssh-keygen -q -t ed25519 -N "" -f "$SSH_KEY"
fi

if [[ "$(az group exists --name "$RESOURCE_GROUP" --output tsv)" == true ]]; then
	echo "Resource group $RESOURCE_GROUP already exists; refusing to reuse it." >&2
	exit 1
fi

az group create \
	--name "$RESOURCE_GROUP" \
	--location "$LOCATION" \
	--output none

RESOURCE_GROUP_CREATED=1

VM_IP="$(az vm create \
	--resource-group "$RESOURCE_GROUP" \
	--name "$VM_NAME" \
	--image Ubuntu2204 \
	--size Standard_B2ls_v2 \
	--location "$LOCATION" \
	--os-disk-size-gb 64 \
	--storage-sku Premium_LRS \
	--admin-username "$ADMIN_USER" \
	--ssh-key-value "$SSH_KEY.pub" \
	--public-ip-sku Standard \
	--custom-data "$PROJECT_ROOT/azure-cloud-init.yml" \
	--query publicIpAddress \
	--output tsv)"

SSH=(ssh -i "$SSH_KEY" -o StrictHostKeyChecking=accept-new "${ADMIN_USER}@${VM_IP}")
SCP=(scp -i "$SSH_KEY" -o StrictHostKeyChecking=accept-new)

"${SSH[@]}" 'sudo cloud-init status --wait'

"${SSH[@]}" 'sudo apt-get update && sudo apt-get install -y git gh'

printf -v Q_REPO '%q' "$GITHUB_REPO"
printf -v Q_BRANCH '%q' "$GITHUB_BRANCH"
printf -v Q_REMOTE_DIR '%q' "$REMOTE_DIR"

"${SSH[@]}" "git clone --depth 1 --branch $Q_BRANCH $Q_REPO $Q_REMOTE_DIR"

"${SCP[@]}" .env "${ADMIN_USER}@${VM_IP}:${REMOTE_DIR}/.env"

"${SSH[@]}" "chmod 600 '$REMOTE_DIR/.env' && cat >> '$REMOTE_DIR/.env' <<'EOF'
COMPOSE_PROFILES=
WEBHOOK_URL=http://middleware:3000/webhooks/woocommerce
HUBSPOT_CONTAINER_BASE_URL=$HUBSPOT_BASE_URL
EOF"

set +e
"${SSH[@]}" "cd '$REMOTE_DIR' && set -o pipefail && python3 main.py 2>&1 | tee run.log"

RUN_STATUS=$?

set -e

mkdir -p artifacts

if "${SSH[@]}" "test -d '$REMOTE_DIR/artifacts'"; then
	"${SCP[@]}" -r \
		"${ADMIN_USER}@${VM_IP}:${REMOTE_DIR}/artifacts/." \
		artifacts/
fi

"${SCP[@]}" \
	"${ADMIN_USER}@${VM_IP}:${REMOTE_DIR}/run.log" \
	artifacts/azure-run.log || true

if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
	REPORT="$(ls -t artifacts/*/report.json 2>/dev/null | head -1 || true)"

	if [[ -n "$REPORT" ]]; then
		RUN_DIR="$(dirname "$REPORT")"
		RUN_ID="$(basename "$RUN_DIR")"

		gh release create "run-$RUN_ID" \
			"$REPORT" "$RUN_DIR/environment_logs.log" \
			--title "Test Run $RUN_ID" \
			--notes "Automated integration test artifacts." ||
			echo "WARNING: GitHub release failed." >&2
	else
		echo "No report found; skipping GitHub release."
	fi
else
	echo "Skipping GitHub release: gh is not installed or not authenticated."
fi

exit "$RUN_STATUS"
