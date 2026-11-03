if (!process.env.HUBSPOT_BASE_URL) {
  require("dotenv").config();
}

const apiBaseUrl = (
  process.env.HUBSPOT_ASSERT_BASE_URL ||
  process.env.HUBSPOT_BASE_URL ||
  process.env.HUBSPOT_BASE_PATH ||
  "https://api.hubapi.com"
).replace(/\/+$/, "");

const accessToken = process.env.HUBSPOT_ACCESS_TOKEN;
const sourceNamespace = process.env.HUBSPOT_SOURCE_NAMESPACE;
const runNamespace = process.env.HUBSPOT_RUN_NAMESPACE;
const [mode, orderId, ...args] = process.argv.slice(2);

if (!accessToken) throw new Error("HUBSPOT_ACCESS_TOKEN is required");
if (!sourceNamespace || !runNamespace) {
  throw new Error(
    "Usage: assert-hubspot-state.js <created|updated|missing> <order-id> ...",
  );
}

if (!mode || !orderId) {
  throw new Error(
    "Usage: assert-hubspot-state.js <created|updated|missing> <order-id> ...",
  );
}

const syncKey = `${sourceNamespace}:${runNamespace}:${orderId}`;

async function request(path, options = {}) {
  const response = await fetch(`${apiBaseUrl}${path}`, {
    ...options,
    headers: {
      Authorization: `Bearer ${accessToken}`,
      "Content-Type": "application/json",
      ...options.headers,
    },
  });
  const text = await response.text();
  let body = {};
  if (text) {
    try {
      body = JSON.parse(text);
    } catch {
      body = { message: text };
    }
  }
  if (!response.ok) {
    throw new Error(
      `HubSpot API ${response.status}: ${body.message || text || "request failed"}`,
    );
  }
  return body;
}

async function searchDeals() {
  const result = await request("/crm/v3/objects/deals/search", {
    method: "POST",
    body: JSON.stringify({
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
      properties: ["woo_order_id", "woo_order_sync_key", "amount", "dealstage"],
      limit: 2,
    }),
  });
  return result.results || [];
}

async function waitFor(check, description) {
  let lastState = "";

  for (let attempt = 0; attempt < 30; attempt += 1) {
    const result = await check();
    if (result.done) return result.value;
    lastState = result.state || "";
    await new Promise((resolve) => setTimeout(resolve, 1000));
  }
  throw new Error(`Timed out waiting for ${description}. ${lastState}`);
}

async function assertCreated() {
  const [email, expectedAmount, expectedStage] = args;
  if (!email || !expectedAmount || !expectedStage) {
    throw new Error("created mode requires <email> <amount> <stage>");
  }

  return waitFor(async () => {
    const [deals, contactsResult] = await Promise.all([
      searchDeals(),
      request("/crm/v3/objects/contacts/search", {
        method: "POST",
        body: JSON.stringify({
          filterGroups: [
            {
              filters: [
                {
                  propertyName: "email",
                  operator: "EQ",
                  value: email,
                },
              ],
            },
          ],
          properties: ["email"],
          limit: 2,
        }),
      }),
    ]);
    const contacts = contactsResult.results || [];
    if (!deals.length || !contacts.length) {
      return { done: false, state: "Deal or contact has not appeared yet." };
    }
    if (deals.length !== 1 || contacts.length !== 1) {
      throw new Error("Expected exactly one matching deal and contact.");
    }
    const deal = deals[0];
    const amount = Number(deal.properties.amount || 0).toFixed(2);

    if (
      deal.properties.woo_order_id !== orderId ||
      deal.properties.woo_order_sync_key !== syncKey ||
      amount !== Number(expectedAmount).toFixed(2) ||
      deal.properties.dealstage !== expectedStage
    ) {
      return {
        done: false,
        state: `Deal properties mismatch: order=${deal.properties.woo_order_id}, amount=${amount}, stage=${deal.properties.dealstage}`,
      };
    }

    return {
      done: true,
      value: `${deal.id}\t${contacts[0].id}`,
    };
  }, `created HubSpot deal/contact for order ${orderId}`);
}

async function assertUpdated() {
  const [dealId, expectedStage] = args;
  if (!dealId || !expectedStage) {
    throw new Error("updated mode requires <deal-id> <stage>");
  }

  return waitFor(async () => {
    const deal = await request(
      `/crm/v3/objects/deals/${encodeURIComponent(dealId)}?properties=woo_order_id,woo_order_sync_key,dealstage`,
    );

    if (
      deal.properties.woo_order_id !== orderId ||
      deal.properties.woo_order_sync_key !== syncKey ||
      deal.properties.dealstage !== expectedStage
    ) {
      return {
        done: false,
        state: `Deal stage is currently ${deal.properties.dealstage}, expected ${expectedStage}.`,
      };
    }

    return { done: true };
  }, `deal ${dealId} to reach stage ${expectedStage}`);
}

async function assertMissing() {
  const deals = await searchDeals();
  if (deals.length > 0) {
    throw new Error(
      `Expected order ${orderId} to be missing in HubSpot, but found deal ID: ${deals[0].id}`,
    );
  }
  return true;
}

async function main() {
  if (mode === "created") {
    const output = await assertCreated();
    if (output) console.log(output);
  } else if (mode === "updated") {
    await assertUpdated();
  } else if (mode === "missing") {
    await assertMissing();
  } else {
    throw new Error(`Unknown mode: ${mode}. Use created, updated, or missing.`);
  }
}

main().catch((error) => {
  console.error(`Assertion error: ${error.message}`);
  process.exit(1);
});
