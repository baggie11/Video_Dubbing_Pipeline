export type JobStatus =
  | "queued"
  | "running"
  | "partial"
  | "warned"
  | "succeeded"
  | "failed"
  | "cancelled";

export interface SignedUrl {
  url: string;
  method: string;
  headers: Record<string, string>;
  expires_in: number;
}

export interface Job {
  id: string;
  status: JobStatus;
  stage: string;
  progress: number;
  queue_position: number | null;
  eta_s: number | null;
  error: string | null;
  artifacts: Record<string, string>;
  metadata: Record<string, unknown>;
  langs: string[];
}

export interface Download {
  name: string;
  url: string;
  method: string;
  headers: Record<string, string>;
  expires_in: number;
}

export class ApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
  }
}

export function browserUrl(signed: SignedUrl): string {
  if (signed.url.startsWith("local://upload/")) {
    return `/local-upload/${encodeKey(signed.url.slice("local://upload/".length).split("?")[0])}`;
  }
  if (signed.url.startsWith("local://download/")) {
    return `/local-object/${encodeKey(signed.url.slice("local://download/".length).split("?")[0])}`;
  }
  return signed.url;
}

function encodeKey(key: string): string {
  return key.split("/").map(encodeURIComponent).join("/");
}

async function request<T>(path: string, token: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  headers.set("Authorization", `Bearer ${token}`);
  const response = await fetch(path, { ...init, headers });
  if (!response.ok) {
    const body = await response.text();
    throw new ApiError(body || response.statusText, response.status);
  }
  return (await response.json()) as T;
}

export async function signUpload(
  token: string,
  key: string,
  content_type: string,
): Promise<SignedUrl> {
  return request<SignedUrl>("/api/uploads", token, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ key, content_type }),
  });
}

export async function uploadFile(signed: SignedUrl, file: File, token: string): Promise<void> {
  const headers = new Headers(signed.headers);
  // Local signed URLs point back at the API, which requires the bearer token.
  // External presigned URLs (direct R2) must not carry a second auth mechanism.
  if (signed.url.startsWith("local://upload/")) {
    headers.set("Authorization", `Bearer ${token}`);
  }
  const response = await fetch(browserUrl(signed), {
    method: signed.method || "PUT",
    headers,
    body: file,
  });
  if (!response.ok) {
    throw new ApiError(await response.text(), response.status);
  }
}

export async function createJob(
  token: string,
  objectKey: string,
  langs: string[],
  settings: Record<string, unknown>,
  contentType: string,
): Promise<Job> {
  return request<Job>("/api/jobs", token, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ object_key: objectKey, langs, settings, content_type: contentType }),
  });
}

export async function getJob(token: string, id: string): Promise<Job> {
  return request<Job>(`/api/jobs/${encodeURIComponent(id)}`, token);
}

export async function getDownloads(token: string, id: string): Promise<Download[]> {
  const payload = await request<{ downloads: Download[] }>(
    `/api/jobs/${encodeURIComponent(id)}/downloads`, token,
  );
  return payload.downloads;
}

export async function cancelJob(token: string, id: string): Promise<Job> {
  return request<Job>(`/api/jobs/${encodeURIComponent(id)}/cancel`, token, { method: "POST" });
}
