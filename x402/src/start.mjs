import http from "node:http";
import { createApp } from "./app.mjs";
import { ConfigError, loadConfig, publicConfig } from "./config.mjs";

async function main() {
  const major = Number.parseInt(process.versions.node.split(".")[0], 10);
  if (major < 22) {
    // Below the engines range the rail misbehaves mid-request (escrow quotes answer
    // 500 on Node 18); refuse to start instead.
    console.error(
      `[x402] Node.js ${process.versions.node} is not supported. The x402 rail needs Node.js 22 or newer.`,
    );
    process.exit(1);
  }

  let config;
  try {
    config = loadConfig();
  } catch (error) {
    if (error instanceof ConfigError) {
      console.error(`[x402] configuration error: ${error.message}`);
      process.exit(1);
    }
    throw error;
  }

  if (!config.enabled) {
    console.error(
      "[x402] X402_ENABLED is not set. Configure the rail and set X402_ENABLED=1 to serve paid routes.",
    );
    process.exit(2);
  }

  let localFacilitator;
  if (config.localFacilitator) {
    const { startLocalFacilitator } = await import("./facilitator.mjs");
    localFacilitator = await startLocalFacilitator();
    console.log(
      `[x402] local facilitator listening on ${localFacilitator.host}:${localFacilitator.port}`,
    );
  }

  const { app } = await createApp(config);
  const server = http.createServer({ maxHeaderSize: config.maxHeaderBytes }, app);

  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(config.port, config.host, resolve);
  });

  console.log("[x402] NightPay Cardano x402 gateway");
  console.log(JSON.stringify(publicConfig(config), null, 2));
  console.log(`[x402] listening on http://${config.host}:${config.port} -> ${config.upstreamUrl}`);

  const shutdown = async (signal) => {
    console.log(`[x402] ${signal}: shutting down`);
    await new Promise((resolve) => server.close(resolve));
    if (localFacilitator?.server) {
      await new Promise((resolve) => localFacilitator.server.close(resolve));
    }
    process.exit(0);
  };

  process.on("SIGINT", () => void shutdown("SIGINT"));
  process.on("SIGTERM", () => void shutdown("SIGTERM"));
}

main().catch((error) => {
  console.error(`[x402] failed to start: ${String(error?.stack || error)}`);
  process.exit(1);
});
