# Copyright (c) 2026 Taras Bulubas. All rights reserved.
# Use requires prior written permission; see LICENSE.

"""Deterministic analytics. Every number shown in the app is computed here, never by the LLM;
Gemma only gets the results and writes a commentary on them."""
from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from datetime import date

import pandas as pd

from energie import db


# ---------- prices ----------

def tariff_at(con, meter: str, day: date | None = None) -> dict:
    """The price that holds on `day` (today by default): the last tariff that started on or before
    it. Without one, the placeholder price (placeholder=True) until the bills' prices are entered."""
    d = (day or date.today()).isoformat()
    past = [t for t in db.tariffs(con, meter) if t["valid_from"] <= d]
    if past:
        return past[-1] | {"placeholder": False}
    return {"meter": meter, "valid_from": None, "energy_eur_kwh": db.DEFAULT_PRICE_EUR_KWH[meter],
            "base_eur_month": 0.0, "placeholder": True}


def next_tariff(con, meter: str, day: date | None = None) -> dict | None:
    """The next announced price change after `day`, if the user has entered one."""
    d = (day or date.today()).isoformat()
    future = [t for t in db.tariffs(con, meter) if t["valid_from"] > d]
    return (future[0] | {"placeholder": False}) if future else None


@dataclass
class Prices:
    electricity_eur_kwh: float       # the price per kWh that holds today
    gas_eur_kwh: float
    gas_correction_factor: float     # "Zustandszahl" on a German gas bill
    gas_calorific_value: float       # "Brennwert", kWh per m3

    @property
    def gas_kwh_per_m3(self) -> float:
        return self.gas_correction_factor * self.gas_calorific_value

    @classmethod
    def from_db(cls, con, day: date | None = None) -> "Prices":
        return cls(tariff_at(con, "electricity", day)["energy_eur_kwh"], tariff_at(con, "gas", day)["energy_eur_kwh"],
                   db.get_float(con, "gas_correction_factor"), db.get_float(con, "gas_calorific_value"))


# ---------- meter readings ----------

def readings(con: sqlite3.Connection, meter: str) -> pd.DataFrame:
    df = pd.read_sql_query("SELECT ts, value FROM meter_readings WHERE meter=? ORDER BY ts", con, params=(meter,))
    df["ts"] = pd.to_datetime(df["ts"])
    return df


def meter_intervals(con: sqlite3.Connection, meter: str) -> pd.DataFrame:
    """Consumption between consecutive readings, scaled to 24 h.

    With dense data (gas pulses from the collector) only the last reading of each day is used,
    so the result stays one interval per day."""
    df = readings(con, meter)
    df = df.groupby(df["ts"].dt.date).tail(1).reset_index(drop=True)
    out = pd.DataFrame({"t0": df["ts"].shift(), "t1": df["ts"], "v0": df["value"].shift(), "v1": df["value"]})
    out = out.dropna().reset_index(drop=True)
    out["hours"] = (out["t1"] - out["t0"]).dt.total_seconds() / 3600
    out["delta"] = out["v1"] - out["v0"]
    out["per_24h"] = out["delta"] / out["hours"] * 24
    return out


def recent_rate(con: sqlite3.Connection, meter: str, days: float = 7, min_days: float = 3) -> dict:
    """The rate over about the last `days` before the newest reading: from the oldest reading within
    that window (half a day of slack, as readings are taken at slightly different times) to the
    newest; {} when they are less than `min_days` apart (a gap in the readings)."""
    df = readings(con, meter)
    if len(df) < 2:
        return {}
    end = df.iloc[-1]
    start = df[df["ts"] >= end["ts"] - pd.Timedelta(days=days + 0.5)].iloc[0]
    span = (end["ts"] - start["ts"]).total_seconds() / 86400
    if span < min_days:
        return {}
    return {"from": start["ts"], "to": end["ts"], "days": span, "per_day": (end["value"] - start["value"]) / span}


def overall_rate(con: sqlite3.Connection, meter: str) -> dict:
    df = readings(con, meter)
    if len(df) < 2:
        return {}
    hours = (df["ts"].iloc[-1] - df["ts"].iloc[0]).total_seconds() / 3600
    delta = df["value"].iloc[-1] - df["value"].iloc[0]
    return {"from": df["ts"].iloc[0], "to": df["ts"].iloc[-1], "days": hours / 24,
            "delta": delta, "per_day": delta / hours * 24, "per_year": delta / hours * 24 * 365}


# ---------- Shelly 24 h totals ----------

def shelly(con: sqlite3.Connection, scope: str) -> pd.DataFrame:
    df = pd.read_sql_query("SELECT window_end, floor, name, energy_wh/1000.0 AS kwh FROM shelly_periods "
                           "WHERE scope=? ORDER BY window_end", con, params=(scope,))
    df["window_end"] = pd.to_datetime(df["window_end"])
    df["day"] = df["window_end"].dt.normalize()
    return df


def full_windows(con: sqlite3.Connection) -> set:
    """Windows that show every floor ever seen: before all floors had plugs, the Shelly total
    covers less of the house and would distort the coverage."""
    fl = shelly(con, "floor")
    if fl.empty:
        return set(shelly(con, "total")["window_end"])
    n = fl.groupby("window_end")["name"].nunique()
    return set(n[n == n.max()].index)


COVERAGE_COLS = ["day", "meter_kwh", "shelly_kwh", "unmetered_kwh", "coverage", "full"]


def coverage(con: sqlite3.Connection, tol_h: float = 3.0) -> pd.DataFrame:
    """How much of the house the plugs see, per interval of the main meter, and the unmetered rest
    (kWh per 24 h): from the collector's counters where they cover the interval, else from the
    Shelly app's 24 h totals (screenshots); a day both have is taken from the collector."""
    col, shots = collector_coverage(con), screenshot_coverage(con, tol_h)
    if shots.empty:
        return col
    if col.empty:
        return shots
    shots = shots[~shots["day"].isin(col["day"])]
    return pd.concat([shots, col]).sort_values("day").reset_index(drop=True)


def screenshot_coverage(con: sqlite3.Connection, tol_h: float = 3.0) -> pd.DataFrame:
    """Each Shelly 24 h window next to the main meter's interval with about the same bounds."""
    iv = meter_intervals(con, "electricity")
    tot = shelly(con, "total")
    full = full_windows(con)
    rows = []
    for _, s in tot.iterrows():
        start = s["window_end"] - pd.Timedelta(hours=24)
        m = iv[((iv["t1"] - s["window_end"]).abs() <= pd.Timedelta(hours=tol_h)) &
               ((iv["t0"] - start).abs() <= pd.Timedelta(hours=tol_h))]
        if m.empty:
            continue
        r = m.iloc[0]
        rows.append({"day": s["window_end"].normalize(), "meter_kwh": r["per_24h"], "shelly_kwh": s["kwh"],
                     "unmetered_kwh": r["per_24h"] - s["kwh"], "coverage": s["kwh"] / r["per_24h"],
                     "full": s["window_end"] in full})
    return pd.DataFrame(rows, columns=COVERAGE_COLS)


def collector_coverage(con: sqlite3.Connection, days: int | None = None) -> pd.DataFrame:
    """Each interval between two readings of the main meter (from the photos) against the plugs'
    energy in the same hours, from the collector's counters. The hours are whole: the hour a
    reading falls in is left out at both ends, which about cancels out and is little against a
    day. An interval counts as `full` when every plug
    reported through all of it (none was added or offline meanwhile)."""
    iv = meter_intervals(con, "electricity")
    h = counter_hours(con, days or COST_DAYS)
    if iv.empty or h.empty:
        return pd.DataFrame(columns=COVERAGE_COLS)
    span = h.groupby("name").agg(first=("first", "min"), last=("last", "max"))
    slack = pd.Timedelta(hours=1)
    rows = []
    for _, r in iv.iterrows():
        if span["first"].min() > r["t0"] + slack or span["last"].max() < r["t1"] - slack:
            continue                       # the counters do not reach back (or forward) that far
        # the hours whose samples lie within the interval (an hour's energy ends with its samples)
        inside = h[(h["first"] > r["t0"]) & (h["last"] <= r["t1"])]
        if inside.empty:
            continue
        shelly_kwh = inside["kwh"].sum() / r["hours"] * 24
        full = bool(((span["first"] <= r["t0"] + slack) & (span["last"] >= r["t1"] - slack)).all())
        rows.append({"day": r["t1"].normalize(), "meter_kwh": r["per_24h"], "shelly_kwh": shelly_kwh,
                     "unmetered_kwh": r["per_24h"] - shelly_kwh, "coverage": shelly_kwh / r["per_24h"],
                     "full": full})
    return pd.DataFrame(rows, columns=COVERAGE_COLS)


def device_daily(con: sqlite3.Connection) -> pd.DataFrame:
    """Day x device matrix in kWh. The Shelly app leaves out a device with ~0 Wh, so gaps between
    a device's first and last appearance are filled with 0."""
    d = shelly(con, "device")
    if d.empty:
        return pd.DataFrame()
    piv = d.pivot_table(index="day", columns="name", values="kwh", aggfunc="sum")
    for c in piv.columns:
        first, last = piv[c].first_valid_index(), piv[c].last_valid_index()
        piv.loc[first:last, c] = piv.loc[first:last, c].fillna(0.0)
    return piv


def device_stats(con: sqlite3.Connection, p: Prices) -> pd.DataFrame:
    cols = ["floor", "name", "mean", "min", "max", "count", "cv", "avg_w", "kwh_year", "eur_year"]
    piv = device_daily(con)
    if piv.empty:
        return pd.DataFrame(columns=cols)
    floors = shelly(con, "device").drop_duplicates("name", keep="last").set_index("name")["floor"]
    long = piv.reset_index().melt(id_vars="day", var_name="name", value_name="kwh").dropna()
    long["floor"] = long["name"].map(floors)
    g = long.groupby(["floor", "name"])["kwh"].agg(["mean", "min", "max", "count", "std"]).reset_index()
    g["cv"] = (g["std"] / g["mean"]).fillna(0)
    g["avg_w"] = g["mean"] * 1000 / 24
    g["kwh_year"] = g["mean"] * 365
    g["eur_year"] = g["kwh_year"] * p.electricity_eur_kwh
    return g.sort_values("kwh_year", ascending=False).reset_index(drop=True)[cols]


def gas_intervals(con: sqlite3.Connection, p: Prices) -> pd.DataFrame:
    iv = meter_intervals(con, "gas")
    iv["kwh_per_24h"] = iv["per_24h"] * p.gas_kwh_per_m3
    return iv


def summary(con: sqlite3.Connection, p: Prices) -> dict:
    el = overall_rate(con, "electricity")
    gas = overall_rate(con, "gas")
    cov = coverage(con)
    cov = cov[cov["full"]]
    base = tariff_at(con, "electricity")["base_eur_month"]
    # gas is deliberately not extrapolated to a year: a few weeks are not representative
    return {
        "electricity": el,
        "gas": (gas | {"kwh_per_day": gas["per_day"] * p.gas_kwh_per_m3}) if gas else {},
        "coverage_mean": cov["coverage"].mean() if len(cov) else None,
        "unmetered_mean_kwh": cov["unmetered_kwh"].mean() if len(cov) else None,
        "electricity_eur_year": el["per_year"] * p.electricity_eur_kwh + 12 * base if el else None,
    }


def gas_cost(con: sqlite3.Connection, p: Prices, day: date | None = None) -> dict:
    """What gas costs per day and per month at today's price, at the rate so far and at the rate of
    the last week: no yearly figure (heating), but how the current season compares to the advance."""
    t = tariff_at(con, "gas", day)

    def cost(m3_day: float) -> dict:
        kwh = m3_day * p.gas_kwh_per_m3
        eur = kwh * t["energy_eur_kwh"] + t["base_eur_month"] * 12 / 365
        return {"kwh_day": kwh, "eur_day": eur, "eur_month": eur * 365 / 12}

    overall, recent = overall_rate(con, "gas"), recent_rate(con, "gas")
    if not overall:
        return {}
    return {"placeholder": t["placeholder"], "overall": cost(overall["per_day"]) | {"days": overall["days"]},
            "recent": (cost(recent["per_day"]) | {"days": recent["days"]}) if recent else None}


# a yearly estimate needs this many days of readings: electricity runs much the same all year,
# gas heats, so a few winter weeks say little about a year
MIN_DAYS_FOR_YEAR = {"electricity": 14, "gas": 330}


def cost_outlook(con: sqlite3.Connection, p: Prices, day: date | None = None) -> dict:
    """Yearly cost and monthly advance per meter: the consumption so far extrapolated to a year,
    at the price that holds now and at the next announced price (the advance to pay from then)."""
    out = {}
    for meter in db.METERS:
        rate = overall_rate(con, meter)
        if not rate or rate["days"] < MIN_DAYS_FOR_YEAR[meter]:
            continue
        kwh_year = rate["per_year"] * (p.gas_kwh_per_m3 if meter == "gas" else 1)

        def cost(t: dict) -> dict:
            eur = kwh_year * t["energy_eur_kwh"] + 12 * t["base_eur_month"]
            return {k: t[k] for k in ("valid_from", "energy_eur_kwh", "base_eur_month", "placeholder")} | {
                "eur_year": eur, "eur_month": eur / 12}

        nxt = next_tariff(con, meter, day)
        out[meter] = {"kwh_year": kwh_year, "days": rate["days"], "now": cost(tariff_at(con, meter, day)),
                      "next": cost(nxt) if nxt else None}
    return out


# ---------- collector data (cumulative counters) ----------

# Energy per device and hour, summed by SQLite: the collector stores a sample per plug and minute
# (half a million rows a month for a dozen plugs), far too many to load into pandas on a Pi. The
# energy of a step is the difference to the previous sample of the same plug. A counter that drops
# to less than half (a plug whose counter was reset) starts again from 0, so the new value is the
# increase; a small drop is a plug that rebooted and restored a slightly older stored value (e.g.
# 12345.678 -> 12345.0 Wh): no energy, not the whole counter. The first sample of a plug in the
# window has no previous one and adds nothing (TOTAL() of NULL is 0), but it starts the time
# covered. `first`/`last`: the first and last sample of that hour.
HOURLY_SQL = """
WITH s AS (
    SELECT name, ts, total_wh,
           LAG(total_wh) OVER (PARTITION BY name ORDER BY ts) AS prev
    FROM shelly_counters
    WHERE ts >= (SELECT datetime(MAX(ts), ?) FROM shelly_counters))
SELECT substr(ts, 1, 13) AS hour, name,
       TOTAL(CASE WHEN total_wh >= prev THEN total_wh - prev
                  WHEN total_wh < prev * 0.5 THEN total_wh
                  ELSE 0 END) / 1000.0 AS kwh,
       MIN(ts) AS first, MAX(ts) AS last
FROM s
GROUP BY name, substr(ts, 1, 13)
ORDER BY hour, name"""


# The hourly sums change only when new samples arrive (a sync every few minutes), but every page
# load needs them and the query reads every sample: on a Pi, seconds for a month of data. So the
# result is kept per database until its newest sample changes; the sync loop refreshes it ahead.
_HOURS_CACHE: dict[str, tuple[str | None, int, pd.DataFrame]] = {}
_HOURS_LOCK = threading.Lock()


def counter_hours(con: sqlite3.Connection, days: int = 7) -> pd.DataFrame:
    """kWh per hour and device over the last `days` before the newest sample, with the first and
    last sample of each hour."""
    read_days = max(days, COST_DAYS)              # one cached read serves every shorter window
    newest = con.execute("SELECT MAX(ts) FROM shelly_counters").fetchone()[0]
    key = str(db.DB_PATH)
    with _HOURS_LOCK:
        hit = _HOURS_CACHE.get(key)
        if hit and hit[0] == newest and hit[1] >= read_days:
            return last_days(hit[2], days).copy()
        df = pd.read_sql_query(HOURLY_SQL, con, params=(f"-{read_days} days",))
        df["hour"] = pd.to_datetime(df["hour"] + ":00:00")
        df["first"], df["last"] = pd.to_datetime(df["first"]), pd.to_datetime(df["last"])
        _HOURS_CACHE[key] = (newest, read_days, df)
    return last_days(df, days).copy()


def last_days(hours: pd.DataFrame, days: int) -> pd.DataFrame:
    """The rows of `counter_hours()` within the last `days` (a shorter window from a longer read)."""
    if hours.empty:
        return hours
    return hours[hours["last"] >= hours["last"].max() - pd.Timedelta(days=days)]


def counter_hourly(con: sqlite3.Connection, days: int = 7, hours: pd.DataFrame | None = None) -> pd.DataFrame:
    """kWh per hour and device from cumulative counters."""
    h = counter_hours(con, days) if hours is None else last_days(hours, days)
    return h[["hour", "name", "kwh"]].reset_index(drop=True)


# the cost per device rests on the last 30 days of the collector (or all of it, if less)
COST_DAYS = 30
COST_COLS = ["name", "days", "kwh_day", "avg_w", "base_w", "eur_day", "eur_month", "eur_year", "base_eur_year"]


def device_costs(con: sqlite3.Connection, p: Prices, days: int = COST_DAYS, min_days: float = 1,
                 hours: pd.DataFrame | None = None) -> pd.DataFrame:
    """What each plug costs per day, month and year at today's price, extrapolated from its
    counter over the last `days`; and what its night base load alone costs a year (what switching
    it off when unused, or a frugal replacement, could save at most). Devices with less than
    `min_days` of data are left out. `hours`: a `counter_hours()` read covering at least `days`."""
    h = counter_hours(con, days) if hours is None else last_days(hours, days)
    if h.empty:
        return pd.DataFrame(columns=COST_COLS)
    g = h.groupby("name").agg(first=("first", "min"), last=("last", "max"), kwh=("kwh", "sum")).reset_index()
    g["days"] = (g["last"] - g["first"]).dt.total_seconds() / 86400
    g = g[g["days"] >= min_days].copy()
    g["kwh_day"] = g["kwh"] / g["days"]
    g["avg_w"] = g["kwh_day"] * 1000 / 24
    g = g.merge(base_load(con, days, hours=h), on="name", how="left")
    g["eur_day"] = g["kwh_day"] * p.electricity_eur_kwh
    g["eur_month"] = g["eur_day"] * 365 / 12
    g["eur_year"] = g["eur_day"] * 365
    g["base_eur_year"] = g["base_w"] * 24 * 365 / 1000 * p.electricity_eur_kwh
    return g.sort_values("eur_year", ascending=False).reset_index(drop=True)[COST_COLS]


def base_load(con: sqlite3.Connection, days: int = 7, hours: pd.DataFrame | None = None) -> pd.DataFrame:
    """Night base load (01:00-05:00) per device in W: what runs while nobody uses anything."""
    h = counter_hourly(con, days, hours)
    if h.empty:
        return pd.DataFrame(columns=["name", "base_w"])
    night = h[h["hour"].dt.hour.between(1, 4)]
    return (night.groupby("name")["kwh"].median() * 1000).rename("base_w").reset_index()


# ---------- findings ----------

def insights(con: sqlite3.Connection, p: Prices) -> list[dict]:
    """Rule-based findings as codes with numbers; the frontend words them in the UI language."""
    out: list[dict] = []
    sm = summary(con, p)
    if sm["coverage_mean"] is not None:
        out.append({"code": "coverage", "pct": round(sm["coverage_mean"] * 100),
                    "unmetered_kwh": round(sm["unmetered_mean_kwh"], 1)})
    dev = device_stats(con, p)
    # steady consumers: little day-to-day variation, a noticeable load all the time (fridges, pumps, aquariums)
    steady = dev[(dev["count"] >= 5) & (dev["cv"] < 0.15) & (dev["avg_w"] >= 5)]
    for _, r in steady.head(4).iterrows():
        out.append({"code": "steady", "name": r["name"], "w": round(r["avg_w"]),
                    "kwh_year": round(r["kwh_year"]), "eur_year": round(r["eur_year"])})
    cov = coverage(con)
    cov = cov[cov["full"]]
    if len(cov) >= 3:
        hi = cov.loc[cov["unmetered_kwh"].idxmax()]
        out.append({"code": "max_unmetered", "kwh": round(hi["unmetered_kwh"], 1), "day": f"{hi['day']:%Y-%m-%d}"})
    g = gas_intervals(con, p)
    if len(g) >= 5:
        out.append({"code": "gas_trend", "recent": round(g.tail(3)["per_24h"].mean(), 2),
                    "start": round(g.head(2)["per_24h"].mean(), 2)})
    bl = base_load(con)
    if len(bl):
        top = bl.sort_values("base_w", ascending=False).head(4)
        out.append({"code": "base_load", "items": [[r["name"], round(r["base_w"])] for _, r in top.iterrows()]})
    return out
