"""Deterministic checks for water-pump and meter telemetry.

Rules an operator can read and argue with. Thresholds are illustrative defaults for invented
data; a real site would set them from its own pump curves and demand profile.
"""
from __future__ import annotations

import random
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional


@dataclass(frozen=True)
class PumpReading:
    pump_id: str
    timestamp: datetime
    running: bool
    flow_m3h: float
    pressure_bar: float
    current_a: float


@dataclass(frozen=True)
class MeterReading:
    meter_id: str
    timestamp: datetime
    total_m3: float          # cumulative index, as shown on the dial


@dataclass(frozen=True)
class Thresholds:
    dry_run_flow_m3h: float = 1.0
    min_pressure_bar: float = 1.5
    max_current_a: float = 18.0
    consecutive_readings: int = 3        # a pump fault must persist this long
    night_start_hour: int = 1            # local time is taken to be the timestamp's
    night_end_hour: int = 5
    night_min_m3h: float = 0.05          # flow that never falls below this suggests a leak


def _alert(rule: str, severity: str, asset: str, since: datetime, reason: str) -> Dict:
    return {"rule": rule, "severity": severity, "asset": asset,
            "since": since.isoformat(), "reason": reason}


def pump_alerts(readings: List[PumpReading], limits: Thresholds) -> List[Dict]:
    """One alert per pump and rule, at the first run of enough consecutive bad readings."""
    rules = (
        ("dry_running", "high", "running with almost no flow",
         lambda r: r.running and r.flow_m3h < limits.dry_run_flow_m3h),
        ("low_pressure", "medium", f"pressure under {limits.min_pressure_bar} bar",
         lambda r: r.running and r.pressure_bar < limits.min_pressure_bar),
        ("overcurrent", "high", f"current over {limits.max_current_a} A",
         lambda r: r.current_a > limits.max_current_a),
    )
    by_pump: Dict[str, List[PumpReading]] = defaultdict(list)
    for reading in sorted(readings, key=lambda r: r.timestamp):
        by_pump[reading.pump_id].append(reading)
    alerts: List[Dict] = []
    for pump, items in by_pump.items():
        for name, severity, reason, is_bad in rules:
            run: List[PumpReading] = []
            for reading in items:
                run = run + [reading] if is_bad(reading) else []
                if len(run) >= limits.consecutive_readings:
                    alerts.append(_alert(name, severity, pump, run[0].timestamp, reason))
                    break
    return alerts


def meter_alerts(readings: List[MeterReading], limits: Thresholds) -> List[Dict]:
    """A dial that goes backwards, and night-time flow that never stops."""
    by_meter: Dict[str, List[MeterReading]] = defaultdict(list)
    for reading in sorted(readings, key=lambda r: r.timestamp):
        by_meter[reading.meter_id].append(reading)
    alerts: List[Dict] = []
    for meter, items in by_meter.items():
        nights: Dict[date, List[float]] = defaultdict(list)
        backwards = False
        for before, after in zip(items, items[1:]):
            hours = (after.timestamp - before.timestamp).total_seconds() / 3600
            used = after.total_m3 - before.total_m3
            if used < 0 and not backwards:
                backwards = True
                alerts.append(_alert("index_went_backwards", "high", meter, after.timestamp,
                                     f"index fell by {-used:.2f} m3"))
            if hours > 0 and limits.night_start_hour <= before.timestamp.hour < limits.night_end_hour:
                nights[before.timestamp.date()].append(used / hours)
        # Three hourly intervals are the least that can show the flow never stopped.
        for night, rates in sorted(nights.items()):
            if len(rates) >= 3 and min(rates) > limits.night_min_m3h:
                since = datetime.combine(night, datetime.min.time(), timezone.utc)
                alerts.append(_alert("night_flow", "medium", meter,
                                     since.replace(hour=limits.night_start_hour),
                                     f"never below {min(rates):.2f} m3/h during the night"))
                break
    return alerts


def analyze(pumps: List[PumpReading], meters: List[MeterReading],
            limits: Thresholds = Thresholds()) -> Dict:
    alerts = pump_alerts(pumps, limits) + meter_alerts(meters, limits)
    by_rule: Dict[str, int] = defaultdict(int)
    for alert in alerts:
        by_rule[alert["rule"]] += 1
    return {
        "pump_readings": len(pumps),
        "meter_readings": len(meters),
        "alert_count": len(alerts),
        "by_rule": dict(by_rule),
        "alerts": alerts,
        "thresholds": asdict(limits),
    }


def synthetic_day(seed: int = 11, start: Optional[datetime] = None) -> Dict:
    """One invented day: three pumps and three meters, with known faults."""
    rng = random.Random(seed)
    start = start or datetime(2027, 1, 4, tzinfo=timezone.utc)
    pumps: List[PumpReading] = []
    for step in range(96):                                    # every 15 minutes
        stamp = start + timedelta(minutes=15 * step)
        for pump in ("PUMP-1", "PUMP-2", "PUMP-3"):
            flow, pressure, current = (round(rng.uniform(18, 24), 1),
                                       round(rng.uniform(2.6, 3.2), 2),
                                       round(rng.uniform(11, 14), 1))
            if pump == "PUMP-2" and 40 <= step < 46:          # suction lost
                flow, pressure = 0.2, 0.4
            if pump == "PUMP-3" and 70 <= step < 75:          # motor overload
                current = 22.5
            pumps.append(PumpReading(pump, stamp, True, flow, pressure, current))
    meters: List[MeterReading] = []
    for meter, total in (("METER-A", 1200.0), ("METER-B", 830.0), ("METER-C", 415.0)):
        for hour in range(24):
            stamp = start + timedelta(hours=hour)
            night = 1 <= hour < 5
            used = 0.0 if night else rng.uniform(0.1, 0.9)
            if meter == "METER-B" and night:                  # a leak
                used = 0.35
            total += used
            shown = total - 40 if meter == "METER-C" and hour == 14 else total
            meters.append(MeterReading(meter, stamp, round(shown, 3)))
    return {"pumps": pumps, "meters": meters}
