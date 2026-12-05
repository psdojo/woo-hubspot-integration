from __future__ import annotations

import base64
import hashlib
import hmac
import multiprocessing
import os
import time
from typing import Any

import requests  # type: ignore[import-untyped]
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from redis import Redis
from redis.exceptions import RedisError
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
DEAL_STAGE_PROCESSING = os.getenv("HUBSPOT_STAGE_PROCESSING")
DEAL_STAGE_COMPLETED = os.getenv("HUBSPOT_STAGE_COMPLETED")
REDIS_URL = f"redis://{REDIS_HOST}:{REDIS_PORT}/0"

app = FastAPI()


# Redis
def get_redis() -> Redis:
    return Redis.from_url(REDIS_URL, decode_responses=False)


def get_queue() -> Queue:
    return Queue("hubspot-order-sync", connection=get_redis())


# Webhook security
def verify_signature(body: bytes, signature: str) -> bool:
    digest = hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode(), signature)


# HubSpot sync
def sync_key_for(order_id: int | str) -> str:
    parts = [SOURCE_NAMESPACE]
    if RUN_NAMESPACE:
        parts.append(RUN_NAMESPACE)
    parts.append(str(order_id))
    return ":".join(parts)


def hubspot_request(method: str, endpoint: str, **kwargs: Any) -> Any:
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


def upsert_deal(order: dict[str, Any]) -> str:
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

    result = hubspot_request(
        "POST",
        "/crm/v3/objects/deals/search",
        json={
            "filterGroups": [
                {
                    "filters": [
                        {
                            "propertyName": "woo_order_sync_key",
                            "operator": "EQ",
                            "value": sync_key,
                        }
                    ]
                }
            ],
            "properties": ["woo_order_sync_key"],
            "limit": 1,
        },
    )

    matches = result.get("results", [])
    object_id = matches[0]["id"] if matches else None
    endpoint = "/crm/v3/objects/deals"
    if object_id:
        endpoint += f"/{object_id}"

    result = hubspot_request(
        "PATCH" if object_id else "POST", endpoint, json={"properties": properties}
    )

    return str(object_id or result["id"])


# Background job
def process_order(order: dict[str, Any]) -> None:
    upsert_deal(order)

    print(f"Synced WooCommerce order {order['id']} as a deal")


# Webhook endpoint
@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/ready")
def ready() -> dict[str, str]:
    redis = get_redis()

    try:
        redis.ping()
    except RedisError:
        raise HTTPException(
            status_code=503,
            detail="Redis unavailable",
        )
    finally:
        redis.close()

    return {"status": "ready"}


@app.post("/webhooks/woocommerce", status_code=202)
async def receive_webhook(request: Request) -> dict[str, str]:
    body = await request.body()
    signature = request.headers.get("X-WC-Webhook-Signature", "")
    topic = request.headers.get("X-WC-Webhook-Topic", "")

    if not verify_signature(body, signature):
        raise HTTPException(status_code=401, detail="Invalid signature")

    try:
        order = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    if topic != "order.created":
        return {"status": "ignored"}

    try:
        get_queue().enqueue(
            process_order,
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
def run_api() -> None:
    uvicorn.run(app, host="0.0.0.0", port=PORT)


def run_worker() -> None:
    redis = get_redis()
    queue = Queue("hubspot-order-sync", connection=redis)
    Worker([queue], connection=redis).work(with_scheduler=False)


def main() -> None:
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
