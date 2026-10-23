az group create --name woo-hubspot-rg --location centralindia

az provider register --namespace Microsoft.App --wait
az provider register --namespace Microsoft.OperationalInsights --wait

az containerapp env create \
	--name woo-hubspot-env \
	--resource-group woo-hubspot-rg \
	--location centralindia \
	--environment-mode WorkloadProfiles

az containerapp create \
	--name woo-redis \
	--resource-group woo-hubspot-rg \
	--environment woo-hubspot-env \
	--image redis:7-alpine \
	--workload-profile-name Consumption \
	--target-port 6379 \
	--ingress internal \
	--transport tcp

az containerapp create \
	--name woo-hubspot-middleware \
	--resource-group woo-hubspot-rg \
	--environment woo-hubspot-env \
	--image "docker.io/pranjalsharma012/woo-hubspot-middleware:v1" \
	--workload-profile-name Consumption \
	--ingress external \
	--target-port 3000 \
	--env-vars REDIS_HOST=woo-redis REDIS_PORT=6379

az containerapp show \
	--name woo-hubspot-middleware \
	--resource-group woo-hubspot-rg \
	--query properties.configuration.ingress.fqdn \
	--output tsv

az vm create \
	--resource-group woo-hubspot-rg \
	--name woo-wp-vm \
	--image Ubuntu2204 \
	--size Standard_B2ats_v2 \
	--location centralindia \
	--os-disk-size-gb 64 \
	--storage-sku Premium_LRS \
	--admin-username azureuser \
	--generate-ssh-keys \
	--public-ip-sku Standard \
	--boot-diagnostics-storage ""

sudo apt-get update
sudo apt-get install -y ca-certificates curl gnupg

sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
sudo chmod a+r /etc/apt/keyrings/docker.gpg

echo \
	"deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu \
  $(. /etc/os-release && echo "$VERSION_CODENAME") stable" |
	sudo tee /etc/apt/sources.list.d/docker.list >/dev/null

sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

sudo usermod -aG docker $USER
newgrp docker
