import { useCallback, useEffect, useMemo, useState } from "react";
import { Play, RotateCcw, ShieldAlert, ShieldCheck, Upload } from "lucide-react";
import { PageHeader } from "../kit/AppShell";
import { Button, Card, Chip, DemoBadge, EmptyState, Skeleton, StatTile } from "../kit/primitives";
import { api, AssuranceBatch, AssuranceResult, AssuranceTxn } from "../lib/api";

/* Fraud and revenue-assurance controls. Every rule runs on the server; this page only
   chooses the batch and the thresholds and shows what was raised. */

const LABELS: Record<string, string> = {
  duplicate_id: "Repeated transaction id",
  duplicate_payment: "Duplicate payment",
  velocity: "Velocity",
  amount_limit: "Amount above limit",
  structuring: "Structuring",
  missing_in_ledger: "Missing in ledger",
  missing_at_partner: "Missing at partner",
  amount_mismatch: "Amount mismatch",
  status_mismatch: "Status mismatch",
};

const FIELDS: [string, string][] = [
  ["single_amount_max", "Single amount limit"],
  ["velocity_max", "Transactions allowed per window"],
  ["velocity_window_s", "Velocity window (s)"],
  ["duplicate_window_s", "Duplicate window (s)"],
  ["structuring_count", "Near-limit amounts to flag"],
  ["structuring_window_s", "Structuring window (s)"],
];

export default function FraudControls() {
  const [batch, setBatch] = useState<AssuranceBatch | null>(null);
  const [uploaded, setUploaded] = useState("");
  const [result, setResult] = useState<AssuranceResult | null>(null);
  const [limits, setLimits] = useState<Record<string, string>>({});
  const [control, setControl] = useState("");
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");

  const run = useCallback(async (next: AssuranceBatch, chosen: Record<string, string>) => {
    setBusy(true);
    setError("");
    try {
      const numbers = Object.fromEntries(
        Object.entries(chosen).filter(([, v]) => v !== "").map(([k, v]) => [k, Number(v)]),
      );
      const outcome = await api.assuranceAnalyze(next, numbers);
      setResult(outcome);
      setControl("");
      setLimits(Object.fromEntries(Object.entries(outcome.limits).map(([k, v]) => [k, String(v)])));
    } catch (e) {
      setError(e instanceof Error ? e.message : "The controls could not run.");
    } finally {
      setBusy(false);
    }
  }, []);

  const loadSample = useCallback(async () => {
    setBusy(true);
    setError("");
    setUploaded("");
    try {
      const sample = await api.assuranceSample();
      setBatch(sample);
      await run(sample, {});
    } catch (e) {
      setError(e instanceof Error ? e.message : "The sample could not be loaded.");
      setBusy(false);
    }
  }, [run]);

  useEffect(() => { loadSample(); }, [loadSample]);

  const upload = async (file: File) => {
    try {
      const parsed = JSON.parse(await file.text()) as AssuranceBatch;
      if (!Array.isArray(parsed.ledger) || parsed.ledger.length === 0) throw new Error("no ledger array");
      setBatch(parsed);
      setUploaded(file.name);
      await run(parsed, limits);
    } catch (e) {
      setError(`Could not read ${file.name}: ${e instanceof Error ? e.message : "invalid file"}`);
    }
  };

  const byId = useMemo(() => {
    const map = new Map<string, AssuranceTxn>();
    [...(batch?.partner ?? []), ...(batch?.ledger ?? [])].forEach((t) => map.set(t.txn_id, t));
    return map;
  }, [batch]);

  const alerts = (result?.alerts ?? []).filter((a) => !control || a.control === control);
  const high = (result?.alerts ?? []).filter((a) => a.severity === "high").length;

  return (
    <div>
      <PageHeader
        title="Fraud Controls"
        sub="Deterministic fraud and revenue-assurance rules on Mobile Money style transactions. Nothing is stored."
        actions={
          <>
            {!uploaded && <DemoBadge label="Synthetic data" />}
            <label className="inline-flex cursor-pointer items-center gap-1.5 text-sm text-dim hover:text-body">
              <Upload size={14} /> Load JSON
              <input type="file" accept="application/json,.json" className="sr-only"
                onChange={(e) => { const f = e.target.files?.[0]; if (f) upload(f); e.target.value = ""; }} />
            </label>
            <Button variant="ghost" onClick={loadSample} aria-label="reset to the sample"><RotateCcw size={14} /></Button>
          </>
        }
      />

      {error && <div className="mb-4 rounded-xl border border-line bg-[rgba(255,107,107,0.06)] p-3 text-[13px] text-bad">{error}</div>}

      <Card>
        <form className="grid gap-3 sm:grid-cols-3" onSubmit={(e) => { e.preventDefault(); if (batch) run(batch, limits); }}>
          {FIELDS.map(([key, label]) => (
            <label key={key} className="text-[12px] text-muted">
              {label}
              <input type="number" min={1} value={limits[key] ?? ""}
                onChange={(e) => setLimits({ ...limits, [key]: e.target.value })}
                className="num mt-1 w-full rounded-lg border border-line bg-transparent px-3 py-2 text-sm text-body" />
            </label>
          ))}
          <div className="sm:col-span-3">
            <Button type="submit" disabled={busy || !batch}><Play size={14} /> Run controls</Button>
          </div>
        </form>
      </Card>

      {busy && !result ? (
        <Skeleton className="mt-5 h-56 w-full" />
      ) : result && (
        <>
          <div className="my-5 grid gap-4 sm:grid-cols-3">
            <StatTile label="Transactions checked" value={result.transactions_checked} sub={uploaded || "sample batch"} />
            <StatTile label="Alerts" value={result.alert_count} icon={ShieldAlert}
              delta={result.alert_count ? { text: "needs review", good: false } : { text: "all clear" }} />
            <StatTile label="High severity" value={high} />
          </div>

          <div className="mb-4 flex flex-wrap gap-2">
            <button onClick={() => setControl("")} aria-pressed={!control}>
              <Chip tone={control ? "default" : "accent"}>All {result.alert_count}</Chip>
            </button>
            {Object.entries(result.by_control).map(([key, count]) => (
              <button key={key} onClick={() => setControl(key)} aria-pressed={control === key}>
                <Chip tone={control === key ? "accent" : "default"}>{LABELS[key] ?? key} {count}</Chip>
              </button>
            ))}
          </div>

          {alerts.length === 0 ? (
            <Card><EmptyState icon={ShieldCheck} title="No alerts" hint="No rule fired on this batch with these limits." /></Card>
          ) : (
            <Card>
              <div className="overflow-x-auto">
                <table className="w-full min-w-[640px] text-left text-sm">
                  <thead className="text-[11.5px] uppercase text-muted">
                    <tr><th className="py-2 pr-3">Control</th><th className="pr-3">Severity</th><th className="pr-3">Account</th>
                      <th className="pr-3">Reason</th><th>Transactions (amount)</th></tr>
                  </thead>
                  <tbody>
                    {alerts.map((a, i) => (
                      <tr key={`${a.control}-${a.transactions[0]}-${i}`} className="border-t border-line align-top">
                        <td className="py-2 pr-3 text-body">{LABELS[a.control] ?? a.control}</td>
                        <td className="pr-3 py-2"><Chip tone={a.severity === "high" ? "bad" : "warn"}>{a.severity}</Chip></td>
                        <td className="num whitespace-nowrap pr-3 py-2 text-dim">{a.account}</td>
                        <td className="pr-3 py-2 text-dim">{a.reason}</td>
                        <td className="num py-2 text-[12px] text-muted">
                          {a.transactions.map((id) => `${id} (${byId.get(id)?.amount.toLocaleString() ?? "?"})`).join(", ")}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </Card>
          )}
        </>
      )}
    </div>
  );
}
