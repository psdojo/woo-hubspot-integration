#!/usr/bin/env bash
set -euo pipefail

RESOURCE_GROUP="${RESOURCE_GROUP:-woo-hubspot-run-$(date -u +%Y%m%d%H%M%S)-$$}"
LOCATION="${LOCATION:-centralindia}"
VM_NAME="${VM_NAME:-woo-case-study}"
ADMIN_USER="azureuser"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/woo-case-study}"
REMOTE_DIR="/home/$ADMIN_USER/woo-hubspot-middleware"
GIT_BRANCH="$(git branch --show-current)"
REPO_URL="$(git remote get-url origin)"
RESOURCE_GROUP_CREATED=0

cleanup() {
	local run_status=$?
	trap - EXIT
	if [[ "$RESOURCE_GROUP_CREATED" == 1 ]]; then
		echo "Deleting Azure resource group $RESOURCE_GROUP and its resources..."
		if az group delete --name "$RESOURCE_GROUP" --yes; then
			echo "Azure resource group deleted."
		else
			echo "WARNING: Azure resource group deletion failed; delete $RESOURCE_GROUP manually." >&2
			[[ "$run_status" != 0 ]] || run_status=1
		fi
	fi
	exit "$run_status"
}
trap cleanup EXIT

[[ -f .env ]] || {
	echo "Missing .env; configure real HubSpot credentials first." >&2
	exit 1
}
[[ -n "$GIT_BRANCH" ]] || {
	echo "Run this script from a checked-out Git branch." >&2
	exit 1
}
eval "$(python3 -c 'import shlex; from utils import load_env_file; print("\n".join(f"{k}={shlex.quote(v)}" for k,v in load_env_file(__import__("pathlib").Path(".env")).items()))')"
: "${HUBSPOT_ACCESS_TOKEN:?Set HUBSPOT_ACCESS_TOKEN in .env}"
: "${WOOCOMMERCE_WEBHOOK_SECRET:?Set WOOCOMMERCE_WEBHOOK_SECRET in .env}"

case "$REPO_URL" in
git@github.com:*) REPO_URL="https://github.com/${REPO_URL#git@github.com:}" ;;
ssh://git@github.com/*) REPO_URL="https://github.com/${REPO_URL#ssh://git@github.com/}" ;;
https://github.com/*) ;;
*)
	echo "The origin remote must be a GitHub repository." >&2
	exit 1
	;;
esac
printf -v REPO_URL_Q '%q' "$REPO_URL"

mkdir -p "$(dirname "$SSH_KEY")"
if [[ ! -f "$SSH_KEY" ]]; then ssh-keygen -q -t ed25519 -N "" -f "$SSH_KEY"; fi
if [[ "$(az group exists --name "$RESOURCE_GROUP" --output tsv)" == true ]]; then
	echo "Resource group $RESOURCE_GROUP already exists; refusing to reuse it." >&2
	exit 1
fi

az group create --name "$RESOURCE_GROUP" --location "$LOCATION" --output none
RESOURCE_GROUP_CREATED=1
az provider register --namespace Microsoft.App --wait
az provider register --namespace Microsoft.OperationalInsights --wait

az containerapp env create --name woo-hubspot-env --resource-group "$RESOURCE_GROUP" \
	--location "$LOCATION" --environment-mode WorkloadProfiles --output none
az containerapp create --name woo-redis --resource-group "$RESOURCE_GROUP" \
	--environment woo-hubspot-env --image redis:7-alpine --workload-profile-name Consumption \
	--target-port 6379 --ingress internal --transport tcp --output none
REDIS_FQDN="$(az containerapp show --name woo-redis --resource-group "$RESOURCE_GROUP" \
	--query properties.configuration.ingress.fqdn --output tsv)"

RUN_NAMESPACE="run-$(date -u +%Y%m%d-%H%M%S)-$$"
APP_ENV=(
	"REDIS_HOST=$REDIS_FQDN" "REDIS_PORT=6379" "HUBSPOT_ACCESS_TOKEN=secretref:hubspot-token"
	"WOOCOMMERCE_WEBHOOK_SECRET=secretref:webhook-secret" "HUBSPOT_BASE_URL=${HUBSPOT_BASE_URL:-https://api.hubapi.com}"
	"HUBSPOT_SOURCE_NAMESPACE=${HUBSPOT_SOURCE_NAMESPACE:-woocommerce_store}"
	"HUBSPOT_RUN_NAMESPACE=$RUN_NAMESPACE" "HUBSPOT_DEAL_PIPELINE=${HUBSPOT_DEAL_PIPELINE:-}"
	"HUBSPOT_STAGE_PROCESSING=${HUBSPOT_STAGE_PROCESSING:-}"
	"HUBSPOT_STAGE_COMPLETED=${HUBSPOT_STAGE_COMPLETED:-}"
)
az containerapp create --name woo-hubspot-middleware --resource-group "$RESOURCE_GROUP" \
	--environment woo-hubspot-env --image docker.io/pranjalsharma012/woo-hubspot-middleware:v1 \
	--workload-profile-name Consumption --ingress external --target-port 3000 \
	--secrets "hubspot-token=$HUBSPOT_ACCESS_TOKEN" "webhook-secret=$WOOCOMMERCE_WEBHOOK_SECRET" \
	--env-vars "${APP_ENV[@]}" --output none
MIDDLEWARE_FQDN="$(az containerapp show --name woo-hubspot-middleware \
	--resource-group "$RESOURCE_GROUP" --query properties.configuration.ingress.fqdn --output tsv)"

az vm create --resource-group "$RESOURCE_GROUP" --name "$VM_NAME" --image Ubuntu2204 \
	--size Standard_B2ats_v2 --location "$LOCATION" --os-disk-size-gb 64 \
	--storage-sku Premium_LRS --admin-username "$ADMIN_USER" --ssh-key-value "$SSH_KEY.pub" \
	--public-ip-sku Standard --custom-data azure-cloud-init.yml --query publicIpAddress --output tsv
az vm identity assign --resource-group "$RESOURCE_GROUP" --name "$VM_NAME" --output none
SUBSCRIPTION_ID="$(az account show --query id --output tsv)"
APP_ID="$(az containerapp show --name woo-hubspot-middleware --resource-group "$RESOURCE_GROUP" --query id --output tsv)"
PRINCIPAL_ID="$(az vm show --resource-group "$RESOURCE_GROUP" --name "$VM_NAME" --query identity.principalId --output tsv)"
az role assignment create --assignee-object-id "$PRINCIPAL_ID" --assignee-principal-type ServicePrincipal \
	--role "Container Apps Contributor" --scope "$APP_ID" --output none

VM_IP="$(az vm show --resource-group "$RESOURCE_GROUP" --name "$VM_NAME" --show-details --query publicIps --output tsv)"
SSH=(ssh -i "$SSH_KEY" -o StrictHostKeyChecking=accept-new "${ADMIN_USER}@${VM_IP}")
SCP=(scp -i "$SSH_KEY" -o StrictHostKeyChecking=accept-new)
"${SSH[@]}" 'sudo cloud-init status --wait'
"${SSH[@]}" "git clone --depth 1 --branch '$GIT_BRANCH' $REPO_URL_Q '$REMOTE_DIR'"
"${SCP[@]}" .env "${ADMIN_USER}@${VM_IP}:${REMOTE_DIR}/.env"
"${SSH[@]}" "chmod 600 '$REMOTE_DIR/.env' && cat >> '$REMOTE_DIR/.env' <<'EOF'
COMPOSE_PROFILES=prod
MIDDLEWARE_URL=https://$MIDDLEWARE_FQDN
WEBHOOK_URL=https://$MIDDLEWARE_FQDN/webhooks/woocommerce
HUBSPOT_RUN_NAMESPACE=$RUN_NAMESPACE
AZURE_SUBSCRIPTION_ID=$SUBSCRIPTION_ID
AZURE_RESOURCE_GROUP=$RESOURCE_GROUP
AZURE_CONTAINER_APP_NAME=woo-hubspot-middleware
EOF"

set +e
"${SSH[@]}" "cd '$REMOTE_DIR' && python3 main.py"
RUN_STATUS=$?
set -e

mkdir -p artifacts
if "${SSH[@]}" "test -d '$REMOTE_DIR/artifacts'"; then
	"${SCP[@]}" -r "${ADMIN_USER}@${VM_IP}:${REMOTE_DIR}/artifacts/." artifacts/
fi
exit "$RUN_STATUS"
