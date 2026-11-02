require("dotenv").config();

const express = require("express");
const crypto = require("crypto");
const { Client } = require("@hubspot/api-client");
const { Queue, QueueEvents, Worker } = require("bullmq");
const IORedis = require("ioredis");
const { warn } = require("console");

const app = express();
const queueName = "hubspot-order-sync";

const redisConnection = new IORedis({
  host: process.env.REDIS_HOST || "127.0.0.1",
  port: Number.parseInt(process.env.REDIS_PORT || "6379", 10),
  maxRetriesPerRequest: null,
});

function getOrderSyncKey(order) {
  const sourceNamespace = process.env.HUBSPOT_SOURCE_NAMESPACE;
  const runNamespace = process.env.HUBSPOT_RUN_NAMESPACE;
  const orderId = String(order?.id ?? "").trim();

  if (!sourceNamespace || !runNamespace || !orderId) {
    throw new Error(
      "Missing HubSpot source namespace, run namespace, or Woo order ID",
    );
  }

  return `${sourceNamespace}:${runNamespace}:${orderId}`;
}

const orderSyncQueue = new Queue(queueName, {
  connection: redisConnection,
  defaultJobOptions: {
    attempts: 5,
    backoff: { type: "exponential", delay: 5000 },
    removeOnComplete: 1000,
    removeOnFail: 5000,
  },
});

const orderSyncEvents = new QueueEvents(queueName, {
  connection: redisConnection,
});

const hubspotClient = new Client({
  accessToken: process.env.HUBSPOT_ACCESS_TOKEN || "test-token",
  basePath:
    process.env.HUBSPOT_BASE_URL ||
    process.env.HUBSPOT_BASE_PATH ||
    "https://api.hubapi.com",
});

// Preserve the exact request bytes used to generate Woo's signature.
// app.use(
//   express.json({
//     verify(req, res, buffer) {
//       req.rawBody = Buffer.from(buffer);
//     },
//   }),
// );

app.use((req, res, next) => {
  res.on("finish", () =>
    console.log(
      req.method,
      req.originalUrl,
      req.get("x-wc-webhook-topic"),
      res.statusCode,
    ),
  );
  next();
});

function verifyWooCommerceSignature(req) {
  const secret = process.env.WOO_WEBHOOK_SECRET;
  const signature = req.get("x-wc-webhook-signature");
  if (!secret || !signature || !req.rawBody) return false;

  const expected = crypto
    .createHmac("sha256", secret)
    .update(req.rawBody)
    .digest();

  let received;
  try {
    received = Buffer.from(signature, "base64");
  } catch {
    return false;
  }

  return (
    received.length === expected.length &&
    crypto.timingSafeEqual(received, expected)
  );
}

function wooStatusToHubSpotStage(status) {
  const normalizedStatus = String(status || "pending")
    .toUpperCase()
    .replace(/-/g, "_");
  return (
    process.env[`HUBSPOT_STAGE_${normalizedStatus}`] ||
    process.env.HUBSPOT_STAGE_DEFAULT
  );
}

async function upsertContact(order) {
  const billing = order.billing || {};
  const email = billing.email;

  if (!email) return undefined;

  const response = await hubspotClient.crm.contacts.batchApi.upsert({
    inputs: [
      {
        id: email,
        idProperty: "email",
        properties: {
          email,
          firstname: billing.first_name || "",
          lastname: billing.last_name || "",
          phone: billing.phone || "",
        },
      },
    ],
  });
  const contactId = response.results?.[0]?.id;

  if (!contactId) {
    throw new Error(`HubSpot did not return a contact ID for ${email}`);
  }
  return contactId;
}

async function upsertDeal(order) {
  const orderId = String(order.id);
  const syncKey = getOrderSyncKey(order);
  const dealProperties = {
    dealname: `WooCommerce Order #${orderId}`,
    woo_order_id: orderId,
    woo_order_sync_key: syncKey,
    amount: String(order.total || "0.00"),
  };

  const pipeline = process.env.HUBSPOT_PIPELINE_ID;
  const dealstage = wooStatusToHubSpotStage(order.status);

  if (pipeline) dealProperties.pipeline = pipeline;
  if (dealstage) dealProperties.dealstage = dealstage;

  const response = await hubspotClient.crm.deals.batchApi.upsert({
    inputs: [
      {
        id: syncKey,
        idProperty: "woo_order_sync_key",
        properties: dealProperties,
      },
    ],
  });

  const dealId = response.results?.[0]?.id;

  if (!dealId) {
    throw new Error(
      `HubSpot did not return a deal ID for Woo order ${orderId}`,
    );
  }
  return dealId;
}

async function associateDealWithContact(dealId, contactId) {
  if (!contactId) return;

  await hubspotClient.crm.associations.v4.basicApi.create(
    "deals",
    dealId,
    "contacts",
    contactId,
    [{ associationCategory: "HUBSPOT_DEFINED", associationTypeId: 3 }],
  );
}

async function archiveOrderDeal(order) {
  const orderId = String(order.id);
  const syncKey = getOrderSyncKey(order);

  const dealSearch = await hubspotClient.crm.deals.searchApi.doSearch({
    filterGroups: [
      {
        filters: [
          {
            propertyName: "woo_order_sync_key",
            operator: "EQ",
            value: syncKey,
          },
        ],
      },
    ],
    properties: ["woo_order_id", "woo_order_sync_key"],
    limit: 2,
  });

  if (dealSearch.results.length > 1) {
    throw new Error(`Multiple Hubspot deals found for sync key ${syncKey}`);
  }

  const existingDeal = dealSearch.results?.[0];

  if (!existingDeal)
    return { orderId, syncKey, archived: false, reason: "Deal not found" };

  await hubspotClient.crm.deals.basicApi.archive(existingDeal.id);
  return { orderId, syncKey, dealId: existingDeal.id, archived: true };
}

async function processOrderEvent(topic, order) {
  if (topic === "order.deleted") {
    return archiveOrderDeal(order);
  }
  if (topic === "order.created" || topic === "order.updated") {
    return syncOrderToHubSpot(order);
  }
  throw new Error(`Unsupported WooCommerce topic: ${topic}`);
}

async function syncOrderToHubSpot(order) {
  const contactId = await upsertContact(order);
  const dealId = await upsertDeal(order);

  await associateDealWithContact(dealId, contactId);

  return {
    orderId: String(order.id),
    contactId,
    dealId,
  };
}

async function enqueueOrderSync(order, topic) {
  // Each delivery gets a distinct job so a later update is not suppressed.
  const job = await orderSyncQueue.add("sync-order", { order, topic });
  return job.id;
}

app.post("/webhooks/woocommerce", async (req, res) => {
  try {
    if (process.env.SIMULATE_CRASH === "true") {
      console.log("[Chaos] Simulating unhandled crash on webhook receipt.");
      process.exit(1);
    }

    if (!verifyWooCommerceSignature(req)) {
      return res.status(401).json({ error: "Invalid signature" });
    }

    const topic = req.get("x-wc-webhook-topic");

    const supportedTopic = ["oder.created", "order.updated", "order.deleted"];

    if (!supportedTopic.includes(topic)) {
      return res.status(400).json({ error: "Unsupported WooCommerce topic" });
    }

    if (!req.body || !req.body.id) {
      return res.status(400).json({ error: "Invalid WooCommerce order" });
    }

    const jobId = await enqueueOrderSync(req.body, topic);
    return res.status(202).json({ accepted: true, jobId });
  } catch (error) {
    console.error("Woo order sync failed:", error);
    return res.status(500).json({ error: "Order sync failed" });
  }
});

const orderWorker = new Worker(
  queueName,
  async (job) => processOrderEvent(job.data.topic, job.data.order),
  {
    connection: redisConnection,
    // Serialize search/create work within this worker process.
    concurrency: 1,
  },
);

orderWorker.on("completed", (job) => {
  console.log(`[Worker] Job ${job.id} completed.`);
});

orderWorker.on("failed", (job, error) => {
  console.error(`[Worker] Job ${job?.id} failed: ${error.message}`);
});

const PORT = process.env.PORT || 3000;

if (require.main === module) {
  app.listen(PORT, () => {
    console.log(`Woo-HubSpot middleware listening on port ${PORT}`);
  });
}

module.exports = app;
