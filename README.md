# WooCommerce to HubSpot case study

This runner creates a disposable WooCommerce, MySQL, Redis, and middleware
stack on one Azure VM with Docker Compose. It simulates webhook failures and
recovery, checks the resulting deals in HubSpot, writes a JSON report to
`artifacts/`, and removes the Compose stack when it exits.

## Requirements

- Linux host with Docker Engine and the Docker Compose v2 plugin
- Python 3
- A HubSpot development portal and private-app access token

To provision and run everything on Azure, configure `.env` and run
`./azure-deploy.sh` from this checkout on a machine with Azure CLI logged in. It
creates one VM, copies the project and `.env` over SSH, runs `python3 main.py`,
and copies the JSON report back to `artifacts/`. It creates an SSH key at
`~/.ssh/woo-case-study` if needed. At exit, it synchronously deletes its
dedicated resource group and its resources, including on failure. The local
report remains. It does not remove older resource groups or subscription-level
provider registrations. The case study creates real HubSpot deals; use a
development portal.

## Configure

1. Copy `.env.example` to `.env` for a self-hosted real HubSpot run, or use
   `.env.mock` for the WireMock integration run. `.env` should contain real
   HubSpot credentials; `azure-deploy.sh` runs the default (real HubSpot) profile
   on the Azure VM.
2. Set `HUBSPOT_ACCESS_TOKEN` and `WOOCOMMERCE_WEBHOOK_SECRET` to non-empty,
   private values. Use a development HubSpot portal.
3. Set `HUBSPOT_SOURCE_NAMESPACE` and, if desired, the HubSpot deal pipeline
   and processing/completed stage internal IDs.
4. In HubSpot, create deal properties `woo_order_sync_key` (unique text) and
   `woo_order_id` (text). Grant the private app `crm.objects.deals.read` and
   `crm.objects.deals.write` scopes.
5. Keep `.env` private; it is git-ignored.

Leave `COMPOSE_PROFILES` empty to run WordPress, MySQL, Redis, and middleware
against real HubSpot. `.env.mock` sets `COMPOSE_PROFILES=mock` to run WireMock
instead. The webhook delivery URL is internal to Compose:
`http://middleware:3000/webhooks/woocommerce`.

## Run

For a self-hosted real HubSpot run, leave `COMPOSE_PROFILES` empty in `.env`
and run from the repository root:

```sh
python3 main.py
```

The run creates real deals in the configured HubSpot portal. The script
cleans up its Compose resources on completion or failure. The JSON report is
kept in `artifacts/`, and `azure-deploy.sh` publishes it and the environment
log as a GitHub release tagged `run-<run-id>` when `gh` is authenticated.

## Terminal demonstration

![WooCommerce–HubSpot demo](artifacts/demo.gif)

## CI

GitHub Actions runs the Python unit tests and the full case study against
WireMock on pushes and pull requests to `main` or `master`. It does not need
Azure credentials or a real HubSpot token; the mock report is saved as a
workflow artifact.
