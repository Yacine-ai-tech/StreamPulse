export class ApiError extends Error { constructor(public status: number, message: string) { super(message); this.name = 'ApiError'; } }

/** Typed client for the StreamPulse API. */

export type ClassifiedRecord = Record<string, unknown> & {
  domain?: string;
  confidence?: number;
  method?: "keyword" | "llm";
  image_category?: string | null;
  image_confidence?: number | null;
};

export type IngestResult = {
  source: string;
  records_in: number;
  records_inserted: number;
  log_id: number;
};

export type HistoryRow = {
  id: number;
  source: string;
  status: string;
  records: number;
  error: string | null;
  payload: string | null;
  created_at: string;
  updated_at: string;
};

export type LiveEvent = {
  event: string; // "ingest"
  source: string;
  records: ClassifiedRecord[];
  receivedAt: number; // added client-side
};

const BASE = import.meta.env.VITE_API_BASE_URL || "";
const INTERNAL_TOKEN = (
  import.meta.env.VITE_STREAMPULSE_INTERNAL_TOKEN ||
  import.meta.env.VITE_INTERNAL_TOKEN ||
  import.meta.env.VITE_OMNIINTEL_INTERNAL_TOKEN ||
  ""
).trim();
const delay = (ms: number) => new Promise(resolve => setTimeout(resolve, ms));

// One anonymous, per-browser id — demo writes and live events are scoped to this browser.
// It is not an authentication credential; global ingestion requires a service token or a
// signed webhook.
export function demoSessionId(): string {
  const key = "demo_session_id";
  let id = localStorage.getItem(key);
  if (!id) {
    id = crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2)}`;
    localStorage.setItem(key, id);
  }
  return id;
}

async function req<T>(path: string, init?: RequestInit, retryCount = 0): Promise<T> {
  // Retries are only safe for idempotent GETs — retrying a POST (ingest, replay,
  // webhook) after a 5xx or a network failure that may have already reached the
  // server would create duplicate records.
  const isGet = !init?.method || init.method.toUpperCase() === "GET";
  try {
    const headers = new Headers(init?.headers);
    headers.set("X-Demo-Session-Id", demoSessionId());
    if (INTERNAL_TOKEN) {
      headers.set("X-StreamPulse-Internal-Token", INTERNAL_TOKEN);
      headers.set("X-Internal-Token", INTERNAL_TOKEN);
    }
    const res = await fetch(BASE + path, { ...init, headers });
    if (!res.ok) {
      if (isGet && res.status >= 500 && retryCount < 5) {
        await delay(2000 * (retryCount + 1));
        return req<T>(path, init, retryCount + 1);
      }
      let detail = res.statusText;
      try {
        const body = await res.json();
        detail = body.detail ?? JSON.stringify(body);
      } catch { /* keep statusText */ }
      throw new ApiError(res.status, detail);
    }
    return res.json() as Promise<T>;
  } catch (err: any) {
    if (isGet && (err instanceof TypeError || err.message === 'Failed to fetch') && retryCount < 5) {
      await delay(2000 * (retryCount + 1));
      return req<T>(path, init, retryCount + 1);
    }
    throw err;
  }
}

const post = (body: unknown) => ({
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

export type AssuranceTxn = {
  txn_id: string; sender: string; receiver: string; amount: number; timestamp: string; status?: string;
};
export type AssuranceBatch = { ledger: AssuranceTxn[]; partner?: AssuranceTxn[] | null };
export type AssuranceAlert = {
  control: string; severity: "high" | "medium"; account: string; transactions: string[]; reason: string;
};
export type AssuranceResult = {
  transactions_checked: number; alert_count: number; by_control: Record<string, number>;
  alerts: AssuranceAlert[]; limits: Record<string, number>;
};

export type UtilitiesBatch = { pumps: Record<string, unknown>[]; meters: Record<string, unknown>[] };
export type UtilitiesResult = {
  pump_readings: number; meter_readings: number; alert_count: number;
  alerts: { rule: string; severity: "high" | "medium"; asset: string; since: string; reason: string }[];
  thresholds: Record<string, number>;
};

export const api = {
  utilitiesSample: () => req<UtilitiesBatch>("/utilities/sample"),
  utilitiesAnalyze: (batch: UtilitiesBatch, thresholds: Record<string, number>) =>
    req<UtilitiesResult>("/utilities/analyze", post({ ...batch, thresholds })),
  assuranceSample: () => req<AssuranceBatch>("/assurance/sample"),
  assuranceAnalyze: (batch: AssuranceBatch, limits: Record<string, number>) =>
    req<AssuranceResult>("/assurance/analyze", post({ ...batch, limits })),
  health: () => req<{ status: string }>("/health"),
  status: () => req<{ status: string; connected_clients: number; records_stored?: number; ingestion_events?: number }>(`/pipeline/status?session_id=${demoSessionId()}`),
  history: (limit = 100) => req<{ history: HistoryRow[] }>(`/pipeline/history?limit=${limit}&session_id=${demoSessionId()}`),
  ingestJson: (records: Record<string, unknown>[], source: string) =>
    req<IngestResult>("/ingest/json", post({ records, source })),
  ingestEmail: (payload: Record<string, unknown>) =>
    req<IngestResult>("/ingest/email", post(payload)),
  ingestCsv: (file: File, source: string) => {
    const fd = new FormData();
    fd.append("file", file);
    fd.append("source", source);
    return req<IngestResult>("/ingest/csv", { method: "POST", body: fd });
  },
  replay: (logId: number) =>
    req<IngestResult>(`/pipeline/replay/${logId}`, { method: "POST" }),
  /** Webhook call with real HMAC-SHA256 signature computed in-browser (WebCrypto).
   *  The secret never leaves the browser except as the signature header. */
  async webhook(source: string, body: string, secret: string, vision = false) {
    const enc = new TextEncoder();
    const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
    const sigBuf = await crypto.subtle.sign("HMAC", key, enc.encode(body));
    const sig = Array.from(new Uint8Array(sigBuf)).map((b) => b.toString(16).padStart(2, "0")).join("");
    return req<IngestResult>(`/webhook/${encodeURIComponent(source)}${vision ? "/with-vision" : ""}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Signature-256": `sha256=${sig}` },
      body,
    });
  },
};

/** Live stream helper: WebSocket with keepalive + automatic SSE fallback. */
export function openLive(
  onEvent: (ev: LiveEvent) => void,
  onState: (s: "ws" | "sse" | "connecting" | "down") => void,
): () => void {
  let ws: WebSocket | null = null;
  let es: EventSource | null = null;
  let keepalive: number | undefined;
  let closed = false;

  const startSSE = () => {
    if (closed) return;
    onState("connecting");
    // EventSource can't set custom headers, so the session id travels as a query param here
    // (the API's live_sse endpoint accepts either).
    es = new EventSource(`${BASE}/live/sse?session_id=${encodeURIComponent(demoSessionId())}`);
    es.onopen = () => onState("sse");
    es.onmessage = (m) => {
      try {
        const data = JSON.parse(m.data);
        if (data && data.event === "ingest" && Array.isArray(data.records)) {
          onEvent({ ...data, receivedAt: Date.now() });
        }
      } catch { }
    };
    es.onerror = () => { es?.close(); onState("down"); };
  };

  const startWS = () => {
    if (closed) return;
    onState("connecting");
    const baseWsUrl = BASE
      ? BASE.replace(/^http/, "ws").replace(/\/$/, "") + "/live"
      : `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/live`;
    ws = new WebSocket(`${baseWsUrl}?session_id=${encodeURIComponent(demoSessionId())}`);
    ws.onopen = () => {
      onState("ws");
      keepalive = window.setInterval(() => ws?.readyState === 1 && ws.send("ping"), 25000);
    };
    ws.onmessage = (m) => {
      try {
        const data = JSON.parse(m.data);
        if (data && data.event === "ingest" && Array.isArray(data.records)) {
          onEvent({ ...data, receivedAt: Date.now() });
        }
      } catch { /* ignore non-JSON frames */ }
    };
    ws.onclose = () => {
      window.clearInterval(keepalive);
      if (!closed) startSSE();
    };
    ws.onerror = () => ws?.close();
  };

  startWS();
  return () => {
    closed = true;
    window.clearInterval(keepalive);
    ws?.close();
    es?.close();
  };
}

export function parsePayload(row: HistoryRow): unknown {
  try {
    return row.payload ? JSON.parse(row.payload) : null;
  } catch {
    return row.payload;
  }
}

// Backend timestamps come from Python's datetime.now(timezone.utc).isoformat(), which already
// ends in an offset like "+00:00" — blindly appending "Z" (as if it were a naive/offset-less
// string) produces "...+00:00Z", which every JS engine rejects as an invalid ISO string, so
// every row rendered "Invalid Date". Only append "Z" when there's no offset already present.
export function formatTimestamp(createdAt: string): string {
  const hasOffset = /Z$|[+-]\d{2}:\d{2}$/.test(createdAt);
  return new Date(hasOffset ? createdAt : createdAt + "Z").toLocaleString();
}
