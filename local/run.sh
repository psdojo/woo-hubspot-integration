#!/usr/bin/env bash
set -euo pipefail

MODE="${1:-mock}"

case "$MODE" in
mock)
	echo "starting mock HubSpot using wiremock"

	docker run -d --rm -p 8080:8080 wiremock/wiremock:3.13.2

	export ENV_FILE=.env.mock
	export HUBSPOT_BASE_URL=http://host.docker.internal:8080
	export HUBSPOT_ASSERT_BASE_URL=http://127.0.0.1:8080
	export HUBSPOT_ACCESS_TOKEN=mock-token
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

bash ./local.sh all
