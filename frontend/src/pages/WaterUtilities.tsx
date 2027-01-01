import { useCallback, useEffect, useState } from "react";
import { Droplets, Play } from "lucide-react";
import { PageHeader } from "../kit/AppShell";
import { Button, Card, Chip, DemoBadge, EmptyState, Skeleton, StatTile } from "../kit/primitives";
import { api, UtilitiesBatch, UtilitiesResult } from "../lib/api";

/* Pump and meter checks on an invented day of telemetry. The rules run on the server. */

const LABELS: Record<string, string> = {
  dry_running: "Dry running",
  low_pressure: "Low pressure",
  overcurrent: "Overcurrent",
  index_went_backwards: "Meter went backwards",
  night_flow: "Night flow (possible leak)",
};

const FIELDS: [string, string][] = [
  ["dry_run_flow_m3h", "Dry-running flow (m3/h)"],
  ["min_pressure_bar", "Minimum pressure (bar)"],
  ["max_current_a", "Maximum current (A)"],
  ["consecutive_readings", "Readings before alerting"],
  ["night_min_m3h", "Night flow limit (m3/h)"],
];

export default function WaterUtilities() {
  const [batch, setBatch] = useState<UtilitiesBatch | null>(null);
  const [result, setResult] = useState<UtilitiesResult | null>(null);
  const [limits, setLimits] = useState<Record<string, string>>({});
  const [error, setError] = useState("");

  const run = useCallback(async (next: UtilitiesBatch, chosen: Record<string, string>) => {
    setError("");
    try {
      const numbers = Object.fromEntries(
        FIELDS.map(([k]) => [k, chosen[k]]).filter(([, v]) => v).map(([k, v]) => [k, Number(v)]),
      );
      const outcome = await api.utilitiesAnalyze(next, numbers);
      setResult(outcome);
      setLimits(Object.fromEntries(Object.entries(outcome.thresholds).map(([k, v]) => [k, String(v)])));
    } catch (e) {
      setError(e instanceof Error ? e.message : "The checks could not run.");
    }
  }, []);

  useEffect(() => {
    api.utilitiesSample()
      .then((sample) => { setBatch(sample); return run(sample, {}); })
      .catch((e) => setError(e instanceof Error ? e.message : "The sample could not be loaded."));
  }, [run]);

  return (
    <div>
      <PageHeader title="Water Utilities" sub="Pump and meter checks on telemetry. Nothing is stored."
        actions={<DemoBadge label="Synthetic data" />} />
      {error && <div className="mb-4 rounded-xl border border-line p-3 text-[13px] text-bad">{error}</div>}
      <Card>
        <form className="grid gap-3 sm:grid-cols-3" onSubmit={(e) => { e.preventDefault(); if (batch) run(batch, limits); }}>
          {FIELDS.map(([key, label]) => (
            <label key={key} className="text-[12px] text-muted">
              {label}
              <input type="number" step="any" min={0} value={limits[key] ?? ""}
                onChange={(e) => setLimits({ ...limits, [key]: e.target.value })}
                className="num mt-1 w-full rounded-lg border border-line bg-transparent px-3 py-2 text-sm text-body" />
            </label>
          ))}
          <div className="self-end"><Button type="submit" disabled={!batch}><Play size={14} /> Run checks</Button></div>
        </form>
      </Card>
      {!result ? (
        !error && <Skeleton className="mt-5 h-56 w-full" />
      ) : (
        <>
          <div className="my-5 grid gap-4 sm:grid-cols-3">
            <StatTile label="Pump readings" value={result.pump_readings} sub="one day, every 15 minutes" />
            <StatTile label="Meter readings" value={result.meter_readings} sub="hourly" />
            <StatTile label="Alerts" value={result.alert_count} icon={Droplets}
              delta={result.alert_count ? { text: "needs attention", good: false } : { text: "all clear" }} />
          </div>
          {result.alerts.length === 0 ? (
            <Card><EmptyState icon={Droplets} title="No alerts" hint="No rule fired with these thresholds." /></Card>
          ) : (
            <div className="space-y-3">
              {result.alerts.map((a) => (
                <Card key={`${a.rule}-${a.asset}`}>
                  <div className="flex flex-wrap items-center gap-3">
                    <Chip tone={a.severity === "high" ? "bad" : "warn"}>{a.severity}</Chip>
                    <span className="num whitespace-nowrap text-sm text-body">{a.asset}</span>
                    <span className="text-sm text-body">{LABELS[a.rule] ?? a.rule}</span>
                    <span className="min-w-0 flex-1 text-[13px] text-dim">{a.reason}</span>
                    <span className="num text-[11.5px] text-muted">from {a.since.slice(11, 16)} UTC</span>
                  </div>
                </Card>
              ))}
            </div>
          )}
        </>
      )}
    </div>
  );
}
