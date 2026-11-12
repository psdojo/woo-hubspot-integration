# WooCommerce to HubSpot Middleware

## Run the case study with Python

The Python runner provisions the baseline, restores a disposable Docker Compose
environment, executes the WooCommerce webhook outage/recovery scenario, and
verifies records against the real HubSpot API. It replaces the Bash/Jest
case-study workflow.

The middleware is Python too: Flask validates WooCommerce webhook signatures
and queues accepted orders in Redis; a separate RQ worker retries HubSpot
contact/deal synchronization.

1. Copy `.env.example` to `.env` and set your database credentials, webhook
	secret, HubSpot private-app token, source namespace, and actual HubSpot
	pipeline/stage internal IDs.
2. Grant the private app `crm.objects.contacts.read`,
	`crm.objects.contacts.write`, `crm.objects.deals.read`, and
	`crm.objects.deals.write` scopes. Create the custom deal properties
	`woo_order_sync_key` (unique text) and `woo_order_id` (text).
3. Ensure Docker Engine, Docker Compose, Python 3, and `jq` are installed.
4. Run the full workflow:

	```sh
	python3 case_study.py all
	```

The runner also accepts `baseline`, `restore`, `test`, and `cleanup` phases.
Run `python3 case_study.py --help` for usage. A failed run is left available for
inspection; remove its containers and volumes with `python3 case_study.py cleanup`.

The real case study creates contacts and deals in the configured HubSpot
account. Use a development portal and never commit `.env` or paste its token
into logs or chat.