// Deployment preflight: presence-only checks. Never read, echo, or persist
// secret values. This is a guard rail for a user-driven deployment step.
import { readFileSync } from "node:fs";

const requiredFlags = [
  "CF_DEPLOY_APPROVED",
  "CF_SHIM_URL",
  "SHIM_TOKEN_SET",
  "URL_SIGNING_SECRET_SET",
  "SECRETS_MASTER_KEY_SET",
];
const missing = requiredFlags.filter((name) => !process.env[name]);
if (missing.length > 0) {
  console.error(`Refusing to deploy: missing ${missing.join(", ")}.`);
  console.error("Set confirmation flags and configure secrets with 'wrangler secret put' first.");
  process.exit(1);
}
if (!/^https:\/\//.test(process.env.CF_SHIM_URL)) {
  console.error("Refusing to deploy: CF_SHIM_URL must be an https:// URL.");
  process.exit(1);
}
const configPath = new URL("../wrangler.toml", import.meta.url);
const config = readFileSync(configPath, "utf8");
const placeholders = config.match(/replaceme/gi) ?? [];
if (placeholders.length > 0) {
  console.error(`Refusing to deploy: ${placeholders.length} replaceme placeholder(s) remain in wrangler.toml.`);
  process.exit(1);
}
console.log("Preflight OK. Deploy only with credentials you control; secret values are never printed.");
