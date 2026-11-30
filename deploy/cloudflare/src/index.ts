/// <reference types="@cloudflare/workers-types" />
//
// Reference Cloudflare Worker shim for the Python Cloudflare*Adapter classes in
// src/bodhan_dub/service/cloudflare.py. That file is the authoritative HTTP
// contract; this module implements it without changing the Python side.
//
// Reference-only: no deployment is performed here. Bindings are placeholders
// in wrangler.toml and all secrets must be supplied by the operator.

type Json = Record<string, unknown>;

interface Env {
  ASSET_BUCKET: R2Bucket;
  JOB_QUEUE: Queue<{ taskId: string; jobId: string; profile: string }>;
  SHIM_STATE: DurableObjectNamespace;
  SHIM_TOKEN?: string;
  URL_SIGNING_SECRET?: string;
  SECRETS_MASTER_KEY?: string;
  MAX_UPLOAD_BYTES?: string;
  MAX_DURATION_S?: string;
}

interface Cursor {
  c: number;
  id: string;
}

const KEY_RE = /^[A-Za-z0-9][A-Za-z0-9._/\-=]*$/;
const ID_RE = /^[A-Za-z0-9_-]{1,128}$/;
const STATUSES = new Set([
  "queued", "running", "partial", "warned", "succeeded", "failed", "cancelled",
]);
const TRANSITIONS: Record<string, string[]> = {
  queued: ["running", "failed", "cancelled", "warned"],
  running: ["partial", "succeeded", "warned", "failed", "cancelled"],
  partial: ["running", "succeeded", "warned", "failed", "cancelled"],
  succeeded: [],
  warned: [],
  failed: [],
  cancelled: [],
};
const MAX_EVENTS = 5000;
const MAX_PRESIGN_TTL_S = 24 * 3600;
const DEFAULT_MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024;

// ---------------------------------------------------------------------------
// Small helpers (no runtime dependencies beyond the Workers platform)
// ---------------------------------------------------------------------------

class ShimError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

function json(value: unknown, status = 200): Response {
  return new Response(JSON.stringify(value), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
    },
  });
}

function errorResponse(error: ShimError): Response {
  // CloudflareShimError in the Python adapter never echoes headers or bodies.
  // This envelope is machine-readable but deliberately contains no request data.
  return json({
    error: {
      code: error.code,
      message: error.message,
      status: error.status,
    },
  }, error.status);
}

function failure(status: number, code: string, message: string): never {
  throw new ShimError(status, code, message);
}

function utf8(value: string): Uint8Array {
  return new TextEncoder().encode(value);
}

function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return btoa(binary);
}

function base64ToBytes(value: string): Uint8Array {
  const binary = atob(value);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) out[i] = binary.charCodeAt(i);
  return out;
}

function base64UrlEncode(value: string): string {
  return bytesToBase64(utf8(value)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function base64UrlDecode(value: string): string {
  let padded = value.replace(/-/g, "+").replace(/_/g, "/");
  while (padded.length % 4 !== 0) padded += "=";
  return new TextDecoder().decode(base64ToBytes(padded));
}

// Web Crypto exposes no constant-time comparison; compare all bytes and keep
// the loop free of early exits. Length is not secret for tokens/signatures.
function constantTimeEqual(a: Uint8Array, b: Uint8Array): boolean {
  let diff = a.length ^ b.length;
  const n = Math.max(a.length, b.length);
  for (let i = 0; i < n; i += 1) {
    const left = a.length === 0 ? 0 : a[i % a.length];
    const right = b.length === 0 ? 0 : b[i % b.length];
    diff |= (left ?? 0) ^ (right ?? 0);
  }
  return diff === 0;
}

function utf8Equal(a: string, b: string): boolean {
  return constantTimeEqual(utf8(a), utf8(b));
}

async function hmacHex(secret: string, message: string): Promise<string> {
  const key = await crypto.subtle.importKey(
    "raw", utf8(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"],
  );
  const signature = await crypto.subtle.sign("HMAC", key, utf8(message));
  return [...new Uint8Array(signature)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function signingSecret(env: Env): string {
  if (!env.URL_SIGNING_SECRET) {
    failure(500, "misconfigured", "URL_SIGNING_SECRET is not configured");
  }
  return env.URL_SIGNING_SECRET;
}

function masterKey(env: Env): Uint8Array {
  if (!env.SECRETS_MASTER_KEY) {
    failure(500, "misconfigured", "SECRETS_MASTER_KEY is not configured");
  }
  let bytes: Uint8Array;
  try {
    bytes = base64ToBytes(env.SECRETS_MASTER_KEY);
  } catch {
    return failure(500, "misconfigured", "SECRETS_MASTER_KEY is not valid base64");
  }
  if (bytes.length !== 32) {
    failure(500, "misconfigured", "SECRETS_MASTER_KEY must decode to 32 bytes");
  }
  return bytes;
}

async function sealSecret(value: string, env: Env): Promise<string> {
  const key = await crypto.subtle.importKey("raw", masterKey(env), { name: "AES-GCM" }, false, ["encrypt"]);
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const cipher = await crypto.subtle.encrypt({ name: "AES-GCM", iv }, key, utf8(value));
  return `${bytesToBase64(iv)}.${bytesToBase64(new Uint8Array(cipher))}`;
}

async function openSecret(sealed: string, env: Env): Promise<string> {
  const [ivPart, cipherPart, ...extra] = sealed.split(".");
  if (!ivPart || !cipherPart || extra.length > 0) {
    failure(500, "invalid_secret", "stored secret has an invalid envelope");
  }
  const key = await crypto.subtle.importKey("raw", masterKey(env), { name: "AES-GCM" }, false, ["decrypt"]);
  const plain = await crypto.subtle.decrypt(
    { name: "AES-GCM", iv: base64ToBytes(ivPart) }, key, base64ToBytes(cipherPart),
  );
  return new TextDecoder().decode(plain);
}

function validateObjectKey(raw: unknown): string {
  if (typeof raw !== "string" || raw.length === 0 || raw.length > 1024) {
    failure(400, "invalid_key", "object key must be a non-empty string of at most 1024 chars");
  }
  const key: string = raw;
  if (key.includes("\0") || key.includes("\\") || key.startsWith("/") || /^[A-Za-z]:/.test(key)) {
    failure(400, "invalid_key", "object key contains forbidden characters");
  }
  const parts = key.split("/");
  if (parts.some((part) => part === "" || part === "." || part === "..")) {
    failure(400, "invalid_key", "object key contains an empty or traversal segment");
  }
  if (!KEY_RE.test(key)) failure(400, "invalid_key", "object key contains unsupported characters");
  return key;
}

function validateId(raw: unknown, label: string): string {
  if (typeof raw !== "string" || !ID_RE.test(raw)) failure(400, "invalid_id", `invalid ${label}`);
  return raw;
}

function isObject(value: unknown): value is Json {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function numberOr(value: unknown, fallback: number): number {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function stringOr(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback;
}

function nullableString(value: unknown): string | null {
  return typeof value === "string" ? value : null;
}

function compareStrings(a: string, b: string): number {
  return a < b ? -1 : a > b ? 1 : 0;
}

async function readJson(request: Request): Promise<Json> {
  let value: unknown;
  try {
    value = await request.json();
  } catch {
    return failure(400, "invalid_json", "request body must be a JSON object");
  }
  if (!isObject(value)) failure(400, "invalid_json", "request body must be a JSON object");
  return value;
}

function decodedParts(url: URL): string[] {
  const parts = url.pathname.split("/").slice(1).map((raw) => {
    try {
      return decodeURIComponent(raw);
    } catch {
      return failure(400, "invalid_path", "invalid path encoding");
    }
  });
  if (parts.length > 1 && parts[parts.length - 1] === "") parts.pop();
  return parts;
}

function cursorFor(job: Json): string {
  return base64UrlEncode(JSON.stringify({ c: numberOr(job.created_at, 0), id: String(job.id) }));
}

function fromCursor(raw: string): Cursor | null {
  try {
    const parsed: unknown = JSON.parse(base64UrlDecode(raw));
    if (!isObject(parsed)) return null;
    const c = Number(parsed.c);
    const id = parsed.id;
    if (!Number.isFinite(c) || typeof id !== "string") return null;
    return { c, id };
  } catch {
    return null;
  }
}

function normalizeJob(input: Json, id: string): Json {
  const now = Date.now() / 1000;
  return {
    ...input,
    id,
    status: STATUSES.has(stringOr(input.status)) ? stringOr(input.status) : "queued",
    stage: stringOr(input.stage, "queued"),
    progress: numberOr(input.progress, 0),
    attempts: Math.max(0, Math.trunc(numberOr(input.attempts, 0))),
    error: nullableString(input.error),
    artifacts: isObject(input.artifacts) ? input.artifacts : {},
    settings: isObject(input.settings) ? input.settings : {},
    metadata: isObject(input.metadata) ? input.metadata : {},
    langs: Array.isArray(input.langs) ? input.langs.map((item) => String(item)) : [],
    cancellation_requested: Boolean(input.cancellation_requested),
    created_at: numberOr(input.created_at, now),
    updated_at: numberOr(input.updated_at, now),
  };
}

function normalizeTask(input: Json): Json {
  const now = Date.now() / 1000;
  const id = typeof input.id === "string" && ID_RE.test(input.id)
    ? input.id
    : crypto.randomUUID().replace(/-/g, "");
  return {
    ...input,
    id,
    job_id: stringOr(input.job_id),
    kind: stringOr(input.kind, "pipeline"),
    profile: stringOr(input.profile, "cpu"),
    status: "queued",
    attempts: Math.max(0, Math.trunc(numberOr(input.attempts, 0))),
    payload: isObject(input.payload) ? input.payload : {},
    result: isObject(input.result) ? input.result : {},
    error: nullableString(input.error),
    created_at: numberOr(input.created_at, now),
    updated_at: now,
    available_at: numberOr(input.available_at, now),
    lease_until: 0,
  };
}

// ---------------------------------------------------------------------------
// Auth and signed URLs
// ---------------------------------------------------------------------------

function requireAuth(request: Request, env: Env): void {
  if (!env.SHIM_TOKEN) failure(500, "misconfigured", "SHIM_TOKEN is not configured");
  const header = request.headers.get("Authorization") ?? "";
  if (!header.startsWith("Bearer ")) failure(401, "unauthorized", "bearer token required");
  if (!utf8Equal(header.slice(7), env.SHIM_TOKEN)) {
    failure(401, "unauthorized", "invalid bearer token");
  }
}

function hasBearerHeader(request: Request): boolean {
  return (request.headers.get("Authorization") ?? "").startsWith("Bearer ");
}

async function verifySignedUrl(request: Request, key: string, env: Env): Promise<void> {
  const url = new URL(request.url);
  const expiresRaw = url.searchParams.get("expires");
  const signature = url.searchParams.get("sig");
  const contentType = url.searchParams.get("ct");
  if (!expiresRaw || !signature) failure(401, "unauthorized", "signed URL required");
  const expires = Number(expiresRaw);
  if (!Number.isFinite(expires) || expires < Math.floor(Date.now() / 1000)) {
    failure(401, "signed_url_expired", "signed URL has expired");
  }
  const method = request.method;
  const message = `${method}\n${key}\n${expires}` +
    (method === "PUT" ? `\n${contentType ?? ""}` : "");
  const expected = await hmacHex(signingSecret(env), message);
  if (!utf8Equal(signature, expected)) failure(401, "unauthorized", "invalid signed URL");
  if (method === "PUT" && contentType) {
    const actual = request.headers.get("Content-Type");
    if (actual && actual.split(";")[0]?.trim() !== contentType) {
      failure(400, "content_type_mismatch", "Content-Type does not match signed URL");
    }
  }
}

async function presignUrl(
  request: Request,
  env: Env,
  key: string,
  method: "GET" | "PUT",
  expiresIn: unknown,
  contentType: unknown,
): Promise<Response> {
  const ttl = Math.max(1, Math.min(MAX_PRESIGN_TTL_S, Math.trunc(numberOr(expiresIn, method === "PUT" ? 900 : 300))));
  const expires = Math.floor(Date.now() / 1000) + ttl;
  const signedType = method === "PUT" ? stringOr(contentType) : "";
  const message = `${method}\n${key}\n${expires}` + (method === "PUT" ? `\n${signedType}` : "");
  const signature = await hmacHex(signingSecret(env), message);

  const url = new URL(request.url);
  url.pathname = `/objects/${key.split("/").map(encodeURIComponent).join("/")}`;
  url.search = "";
  url.searchParams.set("expires", String(expires));
  url.searchParams.set("sig", signature);
  if (signedType) url.searchParams.set("ct", signedType);

  return json({
    key,
    url: url.toString(),
    method,
    headers: signedType ? { "Content-Type": signedType } : {},
    expires_in: ttl,
    expires_at: expires,
  });
}

// ---------------------------------------------------------------------------
// Durable Object: one coordinator per job plus one registry/queue coordinator
// ---------------------------------------------------------------------------

export class ShimState {
  private readonly state: DurableObjectState;
  private readonly env: Env;

  constructor(state: DurableObjectState, env: Env) {
    this.state = state;
    this.env = env;
  }

  async fetch(request: Request): Promise<Response> {
    try {
      const url = new URL(request.url);
      const parts = url.pathname.split("/").slice(1);
      if (parts[0] !== "internal") failure(404, "not_found", "unknown internal route");
      const rest = parts.slice(2);
      switch (parts[1]) {
        case "job": return await this.jobRoute(request, rest, url);
        case "index": return await this.indexRoute(request, url);
        case "list": return await this.indexRoute(request, url);
        case "idem": return await this.idemRoute(request);
        case "queue": return await this.queueRoute(request, rest, url);
        case "secrets": return await this.secretsRoute(request, rest);
        default: return failure(404, "not_found", "unknown internal route");
      }
    } catch (error) {
      if (error instanceof ShimError) return errorResponse(error);
      // Never log bodies, headers, or secret values.
      console.error("shim_state_error", error instanceof Error ? error.constructor.name : "unknown");
      return errorResponse(new ShimError(500, "internal_error", "state store error"));
    }
  }

  private async jobRoute(request: Request, rest: string[], url: URL): Promise<Response> {
    const method = request.method;
    if (rest.length === 0) {
      if (method === "GET") {
        const id = validateId(url.searchParams.get("id"), "job id");
        const job = await this.state.storage.get<Json>(`job:${id}`);
        if (!job) failure(404, "not_found", "job not found");
        return json(job);
      }
      if (method === "POST") {
        const input = await readJson(request);
        const id = validateId(input.id ?? crypto.randomUUID().replace(/-/g, ""), "job id");
        const existing = await this.state.storage.get<Json>(`job:${id}`);
        if (existing) failure(409, "job_exists", "job already exists");
        const job = normalizeJob(input, id);
        await this.state.storage.put(`job:${id}`, job);
        return json(job, 201);
      }
      if (method === "PATCH") {
        const input = await readJson(request);
        const id = validateId(input.id, "job id");
        return this.state.blockConcurrencyWhile(async () => {
          const current = await this.state.storage.get<Json>(`job:${id}`);
          if (!current) failure(404, "not_found", "job not found");
          const patch = { ...input };
          delete patch.id;
          const job = normalizeJob({ ...current, ...patch }, id);
          await this.state.storage.put(`job:${id}`, job);
          return json(job);
        });
      }
    }
    if (rest.length === 1 && rest[0] === "transition" && method === "POST") {
      const input = await readJson(request);
      const id = validateId(url.searchParams.get("id"), "job id");
      const target = stringOr(input.status);
      if (!STATUSES.has(target)) failure(400, "invalid_status", "invalid job status");
      return this.state.blockConcurrencyWhile(async () => {
        const job = await this.state.storage.get<Json>(`job:${id}`);
        if (!job) failure(404, "not_found", "job not found");
        const current = stringOr(job.status);
        if (!(TRANSITIONS[current] ?? []).includes(target)) {
          failure(409, "invalid_transition", `invalid job transition: ${current} -> ${target}`);
        }
        job.status = target;
        if (input.stage !== undefined && input.stage !== null) job.stage = stringOr(input.stage);
        if (input.progress !== undefined && input.progress !== null) {
          job.progress = numberOr(input.progress, 0);
        }
        if (input.error !== undefined && input.error !== null) job.error = stringOr(input.error);
        job.updated_at = Date.now() / 1000;
        await this.state.storage.put(`job:${id}`, job);
        return json(job);
      });
    }
    if (rest.length === 1 && rest[0] === "events") {
      const id = validateId(url.searchParams.get("id"), "job id");
      if (method === "GET") {
        const events = await this.state.storage.get<Json[]>(`events:${id}`) ?? [];
        return json({ events });
      }
      if (method === "POST") {
        const input = await readJson(request);
        return this.state.blockConcurrencyWhile(async () => {
          const events = await this.state.storage.get<Json[]>(`events:${id}`) ?? [];
          const event: Json = {
            ...input,
            id: stringOr(input.id) || crypto.randomUUID().replace(/-/g, ""),
            job_id: id,
            type: stringOr(input.type, "info"),
            message: stringOr(input.message),
            stage: stringOr(input.stage),
            timestamp: numberOr(input.timestamp, Date.now() / 1000),
            data: isObject(input.data) ? input.data : {},
          };
          events.push(event);
          const trimmed = events.length > MAX_EVENTS ? events.slice(-MAX_EVENTS) : events;
          await this.state.storage.put(`events:${id}`, trimmed);
          return json(event, 201);
        });
      }
    }
    return failure(404, "not_found", "unknown job route");
  }

  private async indexRoute(request: Request, url: URL): Promise<Response> {
    if (request.method !== "POST") failure(405, "method_not_allowed", "POST required");
    if (url.pathname === "/internal/list") return this.listJobs(url);
    const job = await readJson(request);
    const id = validateId(job.id, "job id");
    await this.state.storage.put(`index:${id}`, normalizeJob(job, id));
    return json({ ok: true });
  }

  private async listJobs(url: URL): Promise<Response> {
    const entries = await this.state.storage.list<Json>({ prefix: "index:" });
    let jobs = [...entries.values()];
    const tenant = url.searchParams.get("tenant_id");
    const user = url.searchParams.get("user_id");
    if (tenant !== null) jobs = jobs.filter((job) => stringOr(job.tenant_id) === tenant);
    if (user !== null) jobs = jobs.filter((job) => stringOr(job.user_id) === user);
    jobs.sort((a, b) =>
      numberOr(a.created_at, 0) - numberOr(b.created_at, 0) ||
      compareStrings(String(a.id), String(b.id)),
    );
    const cursorRaw = url.searchParams.get("cursor");
    if (cursorRaw) {
      const cursor = fromCursor(cursorRaw);
      if (cursor) {
        jobs = jobs.filter((job) => {
          const created = numberOr(job.created_at, 0);
          return created > cursor.c || (created === cursor.c && String(job.id) > cursor.id);
        });
      }
    }
    const limit = Math.max(1, Math.min(200, Math.trunc(numberOr(url.searchParams.get("limit"), 50))));
    const page = jobs.slice(0, limit);
    const nextCursor = jobs.length > limit && page.length > 0 ? cursorFor(page[page.length - 1]) : null;
    return json({ jobs: page, next_cursor: nextCursor });
  }

  private async idemRoute(request: Request): Promise<Response> {
    if (request.method !== "POST") failure(405, "method_not_allowed", "POST required");
    const input = await readJson(request);
    const scope = stringOr(input.scope);
    const key = stringOr(input.key);
    const jobId = validateId(input.job_id, "job id");
    if (!scope || !key) failure(400, "invalid_claim", "scope and key are required");
    return this.state.blockConcurrencyWhile(async () => {
      const name = `idem:${base64UrlEncode(scope)}:${base64UrlEncode(key)}`;
      const existing = await this.state.storage.get<string>(name);
      if (existing) return json({ job_id: existing });
      await this.state.storage.put(name, jobId);
      return json({ job_id: jobId });
    });
  }

  private async queueRoute(request: Request, rest: string[], url: URL): Promise<Response> {
    const method = request.method;
    if (rest.length === 0 && method === "GET") return this.queueStats(url);
    if (rest.length === 1 && rest[0] === "stats" && method === "GET") return this.queueStats(url);
    if (rest.length === 1 && rest[0] === "enqueue" && method === "POST") {
      const input = await readJson(request);
      const task = normalizeTask(input);
      await this.state.storage.put(`task:${task.id}`, task);
      return json(task, 201);
    }
    if (rest.length === 1 && rest[0] === "receive" && method === "POST") {
      const input = await readJson(request);
      const profile = stringOr(input.profile, "cpu");
      const limit = Math.max(1, Math.min(100, Math.trunc(numberOr(input.limit, 1))));
      const leaseSeconds = Math.max(1, numberOr(input.lease_s, 30));
      return this.state.blockConcurrencyWhile(async () => {
        const now = Date.now() / 1000;
        const entries = await this.state.storage.list<Json>({ prefix: "task:" });
        const eligible = [...entries.entries()]
          .filter(([, task]) => stringOr(task.profile, "cpu") === profile)
          .filter(([, task]) => numberOr(task.available_at, 0) <= now)
          .filter(([, task]) => {
            const status = stringOr(task.status);
            return status === "queued" ||
              (status === "running" && numberOr(task.lease_until, 0) <= now);
          })
          .sort((a, b) =>
            numberOr(a[1].available_at, 0) - numberOr(b[1].available_at, 0) ||
            numberOr(a[1].created_at, 0) - numberOr(b[1].created_at, 0) ||
            compareStrings(String(a[1].id), String(b[1].id)),
          )
          .slice(0, limit);
        const tasks: Json[] = [];
        for (const [key, task] of eligible) {
          const leased: Json = {
            ...task,
            status: "running",
            attempts: Math.trunc(numberOr(task.attempts, 0)) + 1,
            lease_until: now + leaseSeconds,
            updated_at: now,
          };
          await this.state.storage.put(key, leased);
          tasks.push(leased);
        }
        return json({ tasks });
      });
    }
    if (rest.length === 2 && method === "POST") {
      const id = validateId(rest[0], "task id");
      const action = rest[1];
      const input = await readJson(request);
      const bodyId = validateId(input.id ?? id, "task id");
      if (bodyId !== id) failure(400, "task_id_mismatch", "path and body task ids differ");
      return this.state.blockConcurrencyWhile(async () => {
        const key = `task:${id}`;
        const task = await this.state.storage.get<Json>(key);
        if (!task) failure(404, "not_found", "task not found");
        const now = Date.now() / 1000;
        if (action === "ack") {
          await this.state.storage.delete(key);
          return json({ ok: true });
        }
        if (action === "nack") {
          await this.state.storage.put(key, {
            ...task,
            status: "queued",
            error: nullableString(input.error),
            lease_until: 0,
            available_at: now,
            updated_at: now,
          });
          return json({ ok: true });
        }
        if (action === "to_dlq") {
          await this.state.storage.put(`dlq:${id}`, {
            task,
            error: nullableString(input.error),
            failed_at: now,
          });
          await this.state.storage.delete(key);
          return json({ ok: true });
        }
        return failure(404, "not_found", "unknown queue action");
      });
    }
    return failure(404, "not_found", "unknown queue route");
  }

  private async queueStats(url: URL): Promise<Response> {
    const profile = url.searchParams.get("profile");
    const [tasks, dead] = await Promise.all([
      this.state.storage.list<Json>({ prefix: "task:" }),
      this.state.storage.list<{ task: Json }>({ prefix: "dlq:" }),
    ]);
    const now = Date.now() / 1000;
    const active = [...tasks.values()].filter((task) => profile === null || stringOr(task.profile, "cpu") === profile);
    const deadEntries = [...dead.values()].filter((entry) =>
      profile === null || stringOr(entry.task?.profile, "cpu") === profile,
    );
    const running = active.filter((task) =>
      stringOr(task.status) === "running" && numberOr(task.lease_until, 0) > now,
    );
    const oldest = active.reduce((min, task) => Math.min(min, numberOr(task.created_at, now)), now);
    return json({
      depth: active.length,
      oldest_age_s: active.length === 0 ? 0 : Math.max(0, now - oldest),
      dlq_depth: deadEntries.length,
      in_flight: running.length,
    });
  }

  private async secretsRoute(request: Request, rest: string[]): Promise<Response> {
    if (rest.length === 0) {
      if (request.method !== "GET") failure(405, "method_not_allowed", "GET required");
      const entries = await this.state.storage.list<unknown>({ prefix: "secret:" });
      const names = [...entries.keys()].map((key) => key.slice("secret:".length)).sort(compareStrings);
      return json({ names });
    }
    const name = validateId(rest[0], "secret name");
    const key = `secret:${name}`;
    if (request.method === "GET") {
      const sealed = await this.state.storage.get<string>(key);
      if (!sealed) failure(404, "not_found", "secret not found");
      // Values travel only in the JSON response body and are never logged.
      return json({ name, value: await openSecret(sealed, this.env) });
    }
    if (request.method === "PUT") {
      const input = await readJson(request);
      if (typeof input.value !== "string") failure(400, "invalid_secret", "value must be a string");
      await this.state.storage.put(key, await sealSecret(input.value, this.env));
      return json({ name, saved: true });
    }
    if (request.method === "DELETE") {
      await this.state.storage.delete(key);
      return json({ name, deleted: true });
    }
    return failure(405, "method_not_allowed", "GET/PUT/DELETE required");
  }
}

// ---------------------------------------------------------------------------
// Worker router: exact paths used by src/bodhan_dub/service/cloudflare.py
// ---------------------------------------------------------------------------

function doStub(env: Env, name: string): DurableObjectStub {
  return env.SHIM_STATE.get(env.SHIM_STATE.idFromName(name));
}

function jobStub(env: Env, jobId: string): DurableObjectStub {
  return doStub(env, `job:${jobId}`);
}

function registryStub(env: Env): DurableObjectStub {
  return doStub(env, "registry:global");
}

async function doJson<T = Json>(
  stub: DurableObjectStub,
  method: string,
  path: string,
  input?: Json,
): Promise<T> {
  const response = await stub.fetch(`https://shim.internal${path}`, {
    method,
    headers: input === undefined ? undefined : { "Content-Type": "application/json" },
    body: input === undefined ? undefined : JSON.stringify(input),
  });
  let parsed: unknown;
  try {
    parsed = await response.json();
  } catch {
    return failure(500, "invalid_state_response", "state store returned invalid JSON");
  }
  if (!response.ok) {
    const envelope = isObject(parsed) && isObject(parsed.error) ? parsed.error : {};
    throw new ShimError(
      response.status,
      stringOr(envelope.code, "state_error"),
      stringOr(envelope.message, "state store request failed"),
    );
  }
  return parsed as T;
}

async function mirrorToQueue(env: Env, task: Json): Promise<void> {
  // Cloudflare Queues is push-based and exposes no pull/ack/nack verbs, so the
  // DO is authoritative for the adapter's lease semantics. The binding mirror
  // is best-effort: future push consumers can process task ids without a
  // contract change. Failures never block the shim's deterministic response.
  if (!env.JOB_QUEUE || typeof env.JOB_QUEUE.send !== "function") return;
  try {
    await env.JOB_QUEUE.send({
      taskId: String(task.id),
      jobId: String(task.job_id ?? ""),
      profile: stringOr(task.profile, "cpu"),
    });
  } catch (error) {
    console.error("queue_mirror_failed", error instanceof Error ? error.constructor.name : "unknown");
  }
}

async function handleObjectRequest(
  request: Request,
  env: Env,
  parts: string[],
  url: URL,
): Promise<Response> {
  const method = request.method;
  if (parts[1] === "presign") {
    requireAuth(request, env);
    if (parts.length !== 3 || (parts[2] !== "upload" && parts[2] !== "download")) {
      failure(404, "not_found", "unknown object route");
    }
    if (method !== "POST") failure(405, "method_not_allowed", "POST required");
    const input = await readJson(request);
    // The third segment is the verb; the key itself is always in the JSON body.
    const key = validateObjectKey(input.key);
    if (parts[2] === "upload") {
      return presignUrl(request, env, key, "PUT", input.expires_in, input.content_type);
    }
    return presignUrl(request, env, key, "GET", input.expires_in, null);
  }

  const tail = parts[parts.length - 1];
  const isHead = tail === "head" && parts.length >= 3 && method === "GET";
  const isPeek = tail === "peek" && parts.length >= 3 && method === "GET";
  const key = validateObjectKey(parts.slice(1, isHead || isPeek ? -1 : undefined).join("/"));

  if (isHead) {
    requireAuth(request, env);
    const head = await env.ASSET_BUCKET.head(key);
    if (!head) return json({ exists: false, size: 0, etag: "" });
    return json({ exists: true, size: head.size, etag: head.etag });
  }
  if (isPeek) {
    requireAuth(request, env);
    const n = Math.max(1, Math.min(4096, Math.trunc(numberOr(url.searchParams.get("n"), 64))));
    // R2's range.length is a byte count (not an inclusive end index).
    const object = await env.ASSET_BUCKET.get(key, { range: { offset: 0, length: n } });
    if (!object) failure(404, "not_found", "object not found");
    const bytes = new Uint8Array(await object.arrayBuffer());
    return json({ prefix_b64: bytesToBase64(bytes) });
  }

  if (method === "PUT") {
    if (hasBearerHeader(request)) requireAuth(request, env);
    else await verifySignedUrl(request, key, env);
    const maxBytes = Math.max(0, Math.trunc(numberOr(env.MAX_UPLOAD_BYTES, DEFAULT_MAX_UPLOAD_BYTES)));
    const bytes = new Uint8Array(await request.arrayBuffer());
    if (bytes.byteLength > maxBytes) failure(413, "payload_too_large", "object exceeds MAX_UPLOAD_BYTES");
    const contentType = request.headers.get("Content-Type") ?? "application/octet-stream";
    await env.ASSET_BUCKET.put(key, bytes, { httpMetadata: { contentType } });
    return json({ key, size: bytes.byteLength, etag: `local-${bytes.byteLength}` });
  }
  if (method === "GET") {
    if (hasBearerHeader(request)) requireAuth(request, env);
    else await verifySignedUrl(request, key, env);
    const object = await env.ASSET_BUCKET.get(key);
    if (!object) failure(404, "not_found", "object not found");
    return new Response(object.body, {
      status: 200,
      headers: {
        "Content-Type": stringOr(object.httpMetadata?.contentType, "application/octet-stream"),
        "Content-Length": String(object.size),
        "ETag": object.etag,
      },
    });
  }
  if (method === "DELETE") {
    requireAuth(request, env);
    const existing = await env.ASSET_BUCKET.head(key);
    await env.ASSET_BUCKET.delete(key);
    return json({ key, deleted: existing !== null });
  }
  return failure(405, "method_not_allowed", "GET/PUT/DELETE required");
}

async function handle(request: Request, env: Env): Promise<Response> {
  try {
    const url = new URL(request.url);
    const parts = decodedParts(url);
    const method = request.method;

    if (parts[0] === "objects" && parts.length > 1) {
      return await handleObjectRequest(request, env, parts, url);
    }
    requireAuth(request, env);

    if (parts.length === 1 && parts[0] === "healthz" && method === "GET") {
      return json({ status: "ok", service: "bodhan-dub-shim" });
    }

    if (parts[0] === "jobs") {
      if (parts.length === 1 && method === "GET") {
        const result = await doJson<Json>(registryStub(env), "POST", "/internal/list", {
          cursor: url.searchParams.get("cursor"),
          limit: numberOr(url.searchParams.get("limit"), 50),
          tenant_id: url.searchParams.get("tenant_id"),
          user_id: url.searchParams.get("user_id"),
        });
        return json(result);
      }
      if (parts.length === 1 && method === "POST") {
        const input = await readJson(request);
        const id = validateId(input.id ?? crypto.randomUUID().replace(/-/g, ""), "job id");
        const job = await doJson<Json>(jobStub(env, id), "POST", "/internal/job", { ...input, id });
        await doJson(registryStub(env), "POST", "/internal/index", job);
        return json(job, 201);
      }
      if (parts.length === 2) {
        const id = validateId(parts[1], "job id");
        if (method === "GET") return json(await doJson(jobStub(env, id), "GET", `/internal/job?id=${encodeURIComponent(id)}`));
        if (method === "PATCH") {
          const input = await readJson(request);
          const job = await doJson<Json>(jobStub(env, id), "PATCH", `/internal/job?id=${encodeURIComponent(id)}`, { ...input, id });
          await doJson(registryStub(env), "POST", "/internal/index", job);
          return json(job);
        }
      }
      if (parts.length === 3 && parts[2] === "transition" && method === "POST") {
        const id = validateId(parts[1], "job id");
        const input = await readJson(request);
        const job = await doJson<Json>(
          jobStub(env, id), "POST", `/internal/job/transition?id=${encodeURIComponent(id)}`, input,
        );
        await doJson(registryStub(env), "POST", "/internal/index", job);
        return json(job);
      }
      if (parts.length === 3 && parts[2] === "events") {
        const id = validateId(parts[1], "job id");
        if (method === "GET") {
          return json(await doJson(jobStub(env, id), "GET", `/internal/job/events?id=${encodeURIComponent(id)}`));
        }
        if (method === "POST") {
          const input = await readJson(request);
          return json(await doJson(
            jobStub(env, id), "POST", `/internal/job/events?id=${encodeURIComponent(id)}`, input,
          ), 201);
        }
      }
    }

    if (parts[0] === "idempotency" && parts.length === 2 && parts[1] === "claim" && method === "POST") {
      const input = await readJson(request);
      return json(await doJson(registryStub(env), "POST", "/internal/idem", input));
    }

    if (parts[0] === "queue") {
      if (parts.length === 2 && parts[1] === "enqueue" && method === "POST") {
        const input = await readJson(request);
        const task = await doJson<Json>(registryStub(env), "POST", "/internal/queue/enqueue", input);
        await mirrorToQueue(env, task);
        return json(task, 201);
      }
      if (parts.length === 2 && parts[1] === "receive" && method === "POST") {
        return json(await doJson(registryStub(env), "POST", "/internal/queue/receive", await readJson(request)));
      }
      if (parts.length === 2 && parts[1] === "stats" && method === "GET") {
        const profile = url.searchParams.get("profile");
        const suffix = profile === null ? "" : `?profile=${encodeURIComponent(profile)}`;
        return json(await doJson(registryStub(env), "GET", `/internal/queue/stats${suffix}`));
      }
      if (parts.length === 3 && method === "POST") {
        const id = validateId(parts[1], "task id");
        const action = parts[2];
        const internalAction = action === "to_dlq" ? "to_dlq" : action;
        if (!["ack", "nack", "to_dlq"].includes(internalAction)) {
          failure(404, "not_found", "unknown queue action");
        }
        const input = await readJson(request);
        return json(await doJson(
          registryStub(env), "POST", `/internal/queue/${encodeURIComponent(id)}/${internalAction}`, input,
        ));
      }
    }

    if (parts[0] === "secrets") {
      if (parts.length === 1 && method === "GET") {
        return json(await doJson(registryStub(env), "GET", "/internal/secrets"));
      }
      if (parts.length === 2) {
        const name = validateId(parts[1], "secret name");
        const path = `/internal/secrets/${encodeURIComponent(name)}`;
        if (method === "GET") return json(await doJson(registryStub(env), "GET", path));
        if (method === "PUT") return json(await doJson(registryStub(env), "PUT", path, await readJson(request)));
        if (method === "DELETE") return json(await doJson(registryStub(env), "DELETE", path));
      }
    }

    return failure(404, "not_found", "unknown route");
  } catch (error) {
    if (error instanceof ShimError) return errorResponse(error);
    // Never log request headers, bodies, or secret values.
    console.error("shim_internal_error", error instanceof Error ? error.constructor.name : "unknown");
    return errorResponse(new ShimError(500, "internal_error", "shim internal error"));
  }
}

export default {
  async fetch(request: Request, env: Env, _ctx: ExecutionContext): Promise<Response> {
    return handle(request, env);
  },

  // Optional push-side hook. The adapter's queue contract is served by the
  // registry DO above; this handler exists so a real deployment can attach a
  // push consumer later without changing any HTTP routes.
  async queue(batch: MessageBatch<{ taskId: string }>, _env: Env, _ctx: ExecutionContext): Promise<void> {
    for (const _message of batch.messages) {
      // Messages are acknowledged by returning normally. No payload is logged.
    }
  },
};
