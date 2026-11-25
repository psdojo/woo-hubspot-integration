import base64
import hashlib
import hmac
import multiprocessing
import os
import time

import requests
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from redis import Redis
from rq import Queue, Retry, Worker

# Configuration
PORT = int(os.getenv("PORT", "3000"))
REDIS_HOST = os.getenv("REDIS_HOST", "redis")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
WEBHOOK_SECRET = os.environ["WOOCOMMERCE_WEBHOOK_SECRET"]
HUBSPOT_TOKEN = os.environ["HUBSPOT_ACCESS_TOKEN"]
HUBSPOT_BASE_URL = os.getenv("HUBSPOT_BASE_URL", "https://api.hubapi.com").rstrip("/")
SOURCE_NAMESPACE = os.getenv("HUBSPOT_SOURCE_NAMESPACE", "woocommerce")
RUN_NAMESPACE = os.getenv("HUBSPOT_RUN_NAMESPACE", "")
DEAL_PIPELINE = os.getenv("HUBSPOT_DEAL_PIPELINE")
DEAL_STAGE = os.getenv("HUBSPOT_DEAL_STAGE")
HUBSPOT_STAGE_COMPLETED = os.getenv("HUBSPOT_STAGE_COMPLETED")
HUBSPOT_STAGE_PROCESSING = os.getenv("HUBSPOT_STAGE_PROCESSING")
DEAL_STAGE_PROCESSING = os.getenv("HUBSPOT_STAGE_PROCESSING")
DEAL_STAGE_COMPLETED = os.getenv("HUBSPOT_STAGE_COMPLETED")
REDIS_URL = f"redis://{REDIS_HOST}:{REDIS_PORT}/0"

app = FastAPI()


def sync_key_for(order_id):
    parts = [SOURCE_NAMESPACE]
    if RUN_NAMESPACE:
        parts.append(RUN_NAMESPACE)
    parts.append(str(order_id))
    return ":".join(parts)


# Redis queue
def get_redis():
    return Redis.from_url(REDIS_URL, decode_responses=False)


def get_queue():
    return Queue("hubspot-order-sync", connection=get_redis())


# WooCommerce signature verification
def verify_signature(body: bytes, signature: str) -> bool:
    digest = hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode(), signature)


# HubSpot API
def hubspot_request(method, endpoint, **kwargs):
    response = requests.request(
        method,
        f"{HUBSPOT_BASE_URL}{endpoint}",
        headers={
            "Authorization": f"Bearer {HUBSPOT_TOKEN}",
            "Content-Type": "application/json",
        },
        timeout=20,
        **kwargs,
    )
    response.raise_for_status()
    return response.json() if response.content else None


def find_object(object_type, property_name, value):
    result = hubspot_request(
        "POST",
        f"/crm/v3/objects/{object_type}/search",
        json={
            "filterGroups": [
                {
                    "filters": [
                        {
                            "propertyName": property_name,
                            "operator": "EQ",
                            "value": str(value),
                        }
                    ]
                }
            ],
            "properties": [property_name],
            "limit": 1,
        },
    )

    results = result.get("results", [])
    return results[0]["id"] if results else None


def upsert_object(object_type, property_name, value, properties):
    object_id = find_object(object_type, property_name, value)

    endpoint = f"/crm/v3/objects/{object_type}"
    if object_id:
        endpoint += f"/{object_id}"

    result = hubspot_request(
        "PATCH" if object_id else "POST", endpoint, json={"properties": properties}
    )

    return object_id or result["id"]


def upsert_contact(order):
    billing = order.get("billing", {})
    email = billing.get("email")

    if not email:
        return None

    return upsert_object(
        "contacts",
        "email",
        email,
        {
            "email": email,
            "firstname": billing.get("first_name", ""),
            "lastname": billing.get("last_name", ""),
            "phone": billing.get("phone", ""),
        },
    )


def upsert_deal(order):
    order_id = order["id"]
    sync_key = sync_key_for(order_id)

    properties = {
        "dealname": f"WooCommerce order #{order_id}",
        "amount": str(order.get("total", "0")),
        "deal_currency_code": order.get("currency", "USD"),
        "woo_order_id": str(order_id),
        "woo_order_sync_key": sync_key,
    }

    if DEAL_PIPELINE:
        properties["pipeline"] = DEAL_PIPELINE

    status = order.get("status", "")
    if status == "completed" and DEAL_STAGE_COMPLETED:
        properties["dealstage"] = DEAL_STAGE_COMPLETED
    elif DEAL_STAGE_PROCESSING:
        properties["dealstage"] = DEAL_STAGE_PROCESSING
    elif DEAL_STAGE:
        properties["dealstage"] = DEAL_STAGE

    return upsert_object("deals", "woo_order_sync_key", sync_key, properties)


def associate_contact_and_deal(deal_id, contact_id):
    hubspot_request(
        "PUT", f"/crm/v4/objects/deals/{deal_id}/associations/contacts/{contact_id}/3"
    )


def archive_deal(order):
    sync_key = sync_key_for(order["id"])
    deal_id = find_object("deals", "woo_order_sync_key", sync_key)

    if deal_id:
        hubspot_request("DELETE", f"/crm/v3/objects/deals/{deal_id}")


# Background job
def process_order(topic, order):
    if topic == "order.deleted":
        archive_deal(order)
        return

    if topic not in ("order.created", "order.updated"):
        return

    if not order.get("billing", {}).get("email"):
        print(f"Skipping order {order.get('id')}: missing customer email")
        return

    contact_id = upsert_contact(order)
    deal_id = upsert_deal(order)
    associate_contact_and_deal(deal_id, contact_id)

    print(f"Synced WooCommerce order {order['id']}")


# Webhook endpoint
@app.get("/health")
def health():
    get_redis().ping()
    return {"status": "ok"}


@app.post("/webhooks/woocommerce", status_code=202)
async def receive_webhook(request: Request):
    body = await request.body()
    signature = request.headers.get("X-WC-Webhook-Signature", "")
    topic = request.headers.get("X-WC-Webhook-Topic", "")

    if not verify_signature(body, signature):
        raise HTTPException(status_code=401, detail="Invalid signature")

    try:
        order = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    if topic not in ("order.created", "order.updated", "order.deleted"):
        return {"status": "ignored"}

    try:
        get_queue().enqueue(
            process_order,
            topic,
            order,
            retry=Retry(max=5, interval=[5, 10, 20, 40, 80]),
            job_timeout=120,
            result_ttl=3600,
            failure_ttl=86400,
        )
    except Exception:
        raise HTTPException(status_code=503, detail="Unable to enqueue webhook")

    return {"status": "accepted"}


# Process management
def run_api():
    uvicorn.run(app, host="0.0.0.0", port=PORT)


def run_worker():
    redis = get_redis()
    queue = Queue("hubspot-order-sync", connection=redis)
    Worker([queue], connection=redis).work(with_scheduler=False)


def main():
    context = multiprocessing.get_context("spawn")
    processes = [
        context.Process(target=run_api, name="api"),
        context.Process(target=run_worker, name="worker"),
    ]

    for process in processes:
        process.start()

    try:
        while all(process.is_alive() for process in processes):
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()

        for process in processes:
            process.join(timeout=10)

        for process in processes:
            if process.is_alive():
                process.kill()
                process.join()

    if any(process.exitcode != 0 for process in processes):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
