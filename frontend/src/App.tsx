import { useCallback, useEffect, useRef, useState } from "react";
import {
  ApiError,
  browserUrl,
  cancelJob,
  createJob,
  getDownloads,
  getJob,
  signUpload,
  uploadFile,
  type Download,
  type Job,
} from "./api";

const TERMINAL = new Set(["succeeded", "warned", "failed", "cancelled"]);

function parseLangs(value: string): string[] {
  return Array.from(new Set(value.split(",").map((item) => item.trim().toLowerCase()).filter(Boolean)));
}

function basicAuthHeader(username: string, password: string): string {
  if (!username || !password) {
    return "";
  }
  const bytes = new TextEncoder().encode(`${username}:${password}`);
  let binary = "";
  bytes.forEach((byte) => {
    binary += String.fromCharCode(byte);
  });
  return `Basic ${btoa(binary)}`;
}

export default function App() {
  const [username, setUsername] = useState(() => localStorage.getItem("bodhan-username") || "");
  const [password, setPassword] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [langs, setLangs] = useState("hi");
  const [qaMode, setQaMode] = useState("full");
  const [job, setJob] = useState<Job | null>(null);
  const [downloads, setDownloads] = useState<Download[]>([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const pollRef = useRef<number | null>(null);
  const authHeader = basicAuthHeader(username, password);

  useEffect(() => {
    localStorage.setItem("bodhan-username", username);
    localStorage.removeItem("bodhan-token");
  }, [username]);

  const clearPolling = useCallback(() => {
    if (pollRef.current !== null) {
      window.clearTimeout(pollRef.current);
      pollRef.current = null;
    }
  }, []);

  useEffect(() => clearPolling, [clearPolling]);

  const poll = useCallback(async (id: string) => {
    try {
      const current = await getJob(authHeader, id);
      setJob(current);
      if (TERMINAL.has(current.status)) {
        clearPolling();
        setBusy(false);
        if (current.status === "succeeded") {
          setDownloads(await getDownloads(authHeader, id));
        }
        return;
      }
      pollRef.current = window.setTimeout(() => void poll(id), 1200);
    } catch (caught) {
      clearPolling();
      setBusy(false);
      setError(caught instanceof ApiError ? caught.message : String(caught));
    }
  }, [authHeader, clearPolling]);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    clearPolling();
    setError("");
    setDownloads([]);
    setJob(null);
    if (!authHeader) {
      setError("Enter your username and password.");
      return;
    }
    if (!file) {
      setError("Choose a video first.");
      return;
    }
    const targets = parseLangs(langs);
    if (!targets.length) {
      setError("Enter at least one target language code.");
      return;
    }
    setBusy(true);
    try {
      const key = `uploads/${crypto.randomUUID()}-${file.name.replace(/[^A-Za-z0-9._-]/g, "_")}`;
      const contentType = file.type || "application/octet-stream";
      const signed = await signUpload(authHeader, key, contentType);
      await uploadFile(signed, file, authHeader);
      const created = await createJob(authHeader, key, targets, { qa_mode: qaMode }, contentType);
      setJob(created);
      pollRef.current = window.setTimeout(() => void poll(created.id), 600);
    } catch (caught) {
      setBusy(false);
      setError(caught instanceof ApiError ? caught.message : String(caught));
    }
  };

  const cancel = async () => {
    if (!job) return;
    try {
      setJob(await cancelJob(authHeader, job.id));
      clearPolling();
      setBusy(false);
    } catch (caught) {
      setError(caught instanceof ApiError ? caught.message : String(caught));
    }
  };

  const signOut = () => {
    clearPolling();
    setUsername("");
    setPassword("");
    setFile(null);
    setJob(null);
    setDownloads([]);
    setError("");
    setBusy(false);
  };

  const status = job?.status ?? (busy ? "submitting" : "idle");
  const progress = job ? Math.round(Math.min(1, Math.max(0, job.progress)) * 100) : 0;

  return (
    <main className="card">
      <h1>Bodhan Dub</h1>
      <p>Upload an English video, choose target languages, and download dubbed MP4s.</p>
      <form onSubmit={submit}>
        <label>
          Username
          <input
            value={username}
            autoComplete="username"
            onChange={(e) => setUsername(e.target.value)}
          />
        </label>
        <label>
          Password
          <input
            type="password"
            value={password}
            autoComplete="current-password"
            onChange={(e) => setPassword(e.target.value)}
          />
        </label>
        <label>
          Source video
          <input
            type="file"
            accept="video/mp4,video/webm,video/x-matroska,video/quicktime"
            onChange={(e) => setFile(e.target.files?.[0] ?? null)}
          />
        </label>
        <label>
          Target languages
          <input value={langs} onChange={(e) => setLangs(e.target.value)} />
        </label>
        <label>
          QA mode
          <select value={qaMode} onChange={(e) => setQaMode(e.target.value)}>
            <option value="full">full</option>
            <option value="selective">selective</option>
            <option value="off">off</option>
          </select>
        </label>
        <button type="submit" disabled={busy}>{busy ? "Working…" : "Dub video"}</button>
        {username || password ? (
          <button type="button" onClick={signOut}>Sign out</button>
        ) : null}
      </form>

      <section aria-live="polite">
        <p className="status">Status: <strong>{status}</strong>{job?.stage ? ` · ${job.stage}` : ""}</p>
        {job?.queue_position ? <p>Queue position: {job.queue_position}</p> : null}
        <progress value={progress} max={100} />
        {error ? <p className="error">{error}</p> : null}
        {job?.error ? <p className="error">{job.error}</p> : null}
        {busy && job ? <button type="button" onClick={cancel}>Cancel</button> : null}
        {downloads.length ? (
          <ul>
            {downloads.map((item) => (
              <li key={item.name}>
                <a href={browserUrl(item)} download={item.name}>Download {item.name}</a>
              </li>
            ))}
          </ul>
        ) : null}
      </section>
      <small>Fixed library voices. No speaker cloning. Quality downgrades require explicit opt-in.</small>
    </main>
  );
}
