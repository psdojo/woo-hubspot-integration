const express = require("express");

const app = express();
app.use(express.json());

const contactsByEmail = new Map();
const dealsBySyncKey = new Map();
const dealsById = new Map();
let nextContactId = 1;
let nextDealId = 1;

app.get("/healthz", (req, res) => res.sendStatus(200));

app.use((req, res, next) => {
  if (req.get("authorization") !== "Bearer mock-token") {
    return res.status(401).json({ message: "Mock token required" });
  }
  next();
});

function batchUpsert(objectType, req, res) {
  const inputs = req.body?.inputs || [];
  const records = [];

  for (const input of inputs) {
    const properties = input.properties || {};
    const key = String(input.id);

    if (objectType === "contacts") {
      const existing = contactsByEmail.get(key);
      const record = {
        id: existing?.id || `mock-contact-${nextContactId++}`,
        properties: { ...(existing?.properties || {}), ...properties },
      };
      contactsByEmail.set(key, record);
      records.push(record);
      continue;
    }

    if (objectType === "deals") {
      const existing = dealsBySyncKey.get(key);
      const record = {
        id: existing?.id || `mock-deal-${nextDealId++}`,
        properties: { ...(existing?.properties || {}), ...properties },
      };
      dealsBySyncKey.set(key, record);
      dealsById.set(record.id, record);
      records.push(record);
      continue;
    }

    return res
      .status(404)
      .json({ message: `Unknown object type: ${objectType}` });
  }

  return res.json({
    status: "COMPLETE",
    results: records.map((record, index) => ({
      id: record.id,
      properties: record.properties,
      createdAt: new Date().toISOString(),
      updatedAt: new Date().toISOString(),
      archived: false,
      new: index === 0,
    })),
  });
}

app.post("/crm/v3/objects/:objectType/batch/upsert", (req, res) => {
  batchUpsert(req.params.objectType, req, res);
});

app.post("/crm/v3/objects/:objectType/search", (req, res) => {
  const records =
    req.params.objectType === "contacts"
      ? [...contactsByEmail.values()]
      : req.params.objectType === "deals"
        ? [...dealsBySyncKey.values()]
        : [];

  const groups = req.body?.filterGroups || [];
  const matches = records.filter(
    (record) =>
      groups.length === 0 ||
      groups.some((group) =>
        (group.filters || []).every(
          (filter) =>
            String(record.properties[filter.propertyName] ?? "") ===
            String(filter.value),
        ),
      ),
  );

  return res.json({
    total: matches.length,
    results: matches.map((record) => ({
      id: record.id,
      properties: record.properties,
      createdAt: new Date().toISOString(),
      updatedAt: new Date().toISOString(),
      archived: false,
    })),
  });
});

app.get("/crm/v3/objects/deals/:dealId", (req, res) => {
  const deal = dealsById.get(req.params.dealId);
  if (!deal) return res.status(404).json({ message: "Deal not found" });

  return res.json({
    id: deal.id,
    properties: deal.properties,
    createdAt: new Date().toISOString(),
    updatedAt: new Date().toISOString(),
    archived: false,
  });
});

app.put(
  "/crm/v4/objects/deals/:dealId/associations/contacts/:contactId",
  (req, res) => {
    const deal = dealsById.get(req.params.dealId);
    const contactExists = [...contactsByEmail.values()].some(
      (contact) => contact.id === req.params.contactId,
    );

    if (!deal || !contactExists) {
      return res.status(404).json({ message: "Deal or contact not found" });
    }

    return res.json({});
  },
);

app.use((req, res) => {
  res
    .status(404)
    .json({ message: `No mock route for ${req.method} ${req.path}` });
});

const port = Number.parseInt(process.env.MOCK_PORT || "4010", 10);
app.listen(port, "0.0.0.0", () => {
  console.log(`Mock HubSpot API listening on port ${port}`);
});
