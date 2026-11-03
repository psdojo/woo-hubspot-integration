const { spawn, execFileSync } = require("child_process");
const fs = require("fs");
const path = require("path");

const localDir = __dirname;
const port = 4010;
const hostUrl = `http://127.0.0.1:${port}`;
const containerUrl = `http://host.docker.internal:${port}`;
const envFile = path.join(localDir, ".env.mock");

const mockEnv = [
  `HUBSPOT_BASE_URL=${containerUrl}`,
  `HUBSPOT_ASSERT_BASE_URL=${hostUrl}`,
  "HUBSPOT_ACCESS_TOKEN=mock-token",
  "HUBSPOT_SOURCE_NAMESPACE=woo-case-study-mock",
  "HUBSPOT_STAGE_PROCESSING=mock-stage-processing",
  "HUBSPOT_STAGE_COMPLETED=mock-stage-completed",
  "HUBSPOT_RUN_NAMESPACE=mock-bootstrap",
  "MYSQL_ROOT_PASSWORD=mock-root-password",
  "MYSQL_DATABASE=wordpress",
  "MYSQL_USER=wordpress_user",
  "MYSQL_PASSWORD=mock-db-password",
  "WOO_WEBHOOK_SECRET=mock-woo-secret",
].join("\n");

async function waitForMock() {
  for (let attempt = 0; attempt < 30; attempt += 1) {
    try {
      const response = await fetch(`${hostUrl}/healthz`);
      if (response.ok) return;
    } catch {
      // The server may still be starting.
    }
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  throw new Error("Mock HubSpot server did not become ready");
}

async function main() {
  fs.writeFileSync(envFile, `${mockEnv}\n`);

  const mockServer = spawn(
    process.execPath,
    [path.join(localDir, "mock-hubspot.js")],
    {
      cwd: localDir,
      env: { ...process.env, MOCK_PORT: String(port) },
      stdio: "inherit",
    },
  );

  try {
    await waitForMock();

    execFileSync("bash", ["./local.sh", "all"], {
      cwd: localDir,
      env: {
        ...process.env,
        ENV_FILE: ".env.mock",
      },
      stdio: "inherit",
    });
  } finally {
    mockServer.kill("SIGTERM");
  }
}

main().catch((error) => {
  console.error(`Mock run failed: ${error.message}`);
  process.exit(1);
});
