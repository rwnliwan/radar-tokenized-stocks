"""Permanent guard for the /api/latest venues 2h read cost (OPSI 1,
2026-11-27; Septian ACC 26 Nov 11:09).

The 2026-11-26 daily check (27 Nov 09:56 WITA) showed the TTL 60s->300s
mitigation was NOT enough: rate 11,725 reads/min (> 8K), 506.5M/month
projection (101% of the 500M limit), DANGER verdict twice running.
Per-MISS /api/latest reads ~8.5K rows, dominated by the two 2h venues
statements in loadLatest(): the per-ticker latest-ts derived table
range-scanned idx_snapshots_ts over the last 2h (~2,774 rows) and the
outer join probed idx_snapshots_ts (ts=?) once per distinct latest-ts
(~44 values x ~149 pools each) — the same probe-multiplication
mechanism as the 2026-11-15 health fix (fix #2).

The 2026-11-27 rewrite (OPSI 1) drives both statements from pools:
the derived table is built from per-pool scalar MAX(ts) on
idx_snapshots_pool_ts (one bounded seek per pool), and the venues list
uses a chained CROSS JOIN to force the loop order pools -> latest ->
snapshots, so each pool seeks its snapshot by (pool_id, ts). The
venues-live count is pools-driven + EXISTS, exactly the loadHealthMeta
shape. Two variants were measured and REJECTED on live EXPLAIN
27 Nov (review/explain_latest_venues_2026-11-27.py): a plain JOIN
(still probes idx_snapshots_ts per ticker) and a single CROSS JOIN
(still full-scans snapshots) — the guard must catch both.

This guard proves the rewrite (and any future edit) keeps that shape:

  1. It extracts BOTH statements AS WRITTEN in api/worker.js
     (loadLatest) — not copies — so a future edit to the SQL is
     tested, not the copy.
  2. It runs EXPLAIN QUERY PLAN on a synthetic DB built from
     schema.sql at LIVE scale (149 pools / 44 tickers, 21 days of
     5-min snapshots ≈ 900K rows — the size of the live snapshots
     table — one stale pool, one wholly stale ticker) and FAILS if
     the plan:
       - does a bare SCAN of snapshots under any alias (s / s2 /
         snapshots), or
       - probes idx_snapshots_ts with a range/equality predicate
         (ts>? / ts=?) — the 2h range scan / per-minute probe that
         cost the ~8.5K, or
       - does NOT use idx_snapshots_pool_ts for its snapshots seeks.
     SCALE AND STATS ARE LOAD-BEARING HERE (found 2026-11-15): a
     small synthetic DB, or a DB with ANALYZE run, makes the local
     planner choose the cheap path for the OLD query too — the
     negative control then passes vacuously and the guard cannot
     detect the regression. The live planner (no ANALYZE statistics
     on the live DB, ~900K snapshots rows) chooses the ts-index
     range scan for the old query; only a live-scale DB with NO
     ANALYZE reproduces that choice. So this guard deliberately
     builds 21 days of snapshots and does NOT run ANALYZE.
  3. Negative control: the PRE-FIX statements (kept here as
     constants) MUST fail rule 2 — proving the guard can detect the
     regression. If an old statement ever passes, the guard itself
     is broken.
  4. Value check: old and new statements return identical results
     on the synthetic data (venues list as ordered lists — reserve
     differs per pool so ORDER BY is deterministic — and the live
     count as (total, live)), matching the expected counts (145
     venues rows; total 149, live 145 — one stale pool + one wholly
     stale ticker's 3 pools excluded). This pins the per-ticker
     anchor + 2h-window semantics, including the NULL-mts case (a
     ticker with no snapshot in 2h contributes 0).
  5. Worst-case rows bound: every snapshots access in the new plan
     is a bounded seek whose probe count is bounded by the pool
     count, so the per-run rows read are bounded by
         P (derived SCAN p0) + P x max_rows_per_pool_in_2h
           (scalar MAX, worst case without the MIN/MAX optimization)
         + P (outer SCAN p) + P (latest probes) + P (snapshots seeks)
     with P = active pools. The guard asserts this bound < 5000 per
     statement. With the MIN/MAX optimization (the usual case) each
     scalar MAX is a single index entry, so the realistic cost is
     ~750 rows/run per statement. The LIVE measured value is
     confirmed separately on the Turso dashboard Top Queries — this
     guard is the structural proof, the dashboard is the
     measurement.

All local sqlite, never touches Turso live, no network.
Usage: python3 qa/check_latest_venues_query_plan.py   (exit 0 = PASS)
"""
import os
import re
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA = os.path.join(ROOT, "schema.sql")
WORKER = os.path.join(ROOT, "api", "worker.js")

FAILURES = []

# The pre-fix statements (verbatim, from worker.js before 2026-11-27).
# Negative control only — they MUST fail the plan rules below.
OLD_Q5 = (
    "SELECT p.ticker_id, p.dex, s.price_usd, s.reserve_usd "
    "FROM pools p JOIN snapshots s ON s.pool_id = p.pool_id "
    "JOIN (SELECT p2.ticker_id AS tid, MAX(s2.ts) AS mts "
    "FROM pools p2 JOIN snapshots s2 ON s2.pool_id = p2.pool_id "
    "WHERE s2.ts >= strftime('%Y-%m-%dT%H:%M:%SZ','now','-2 hours') "
    "GROUP BY p2.ticker_id) latest "
    "ON latest.tid = p.ticker_id AND s.ts = latest.mts "
    "WHERE p.is_active = 1 "
    "ORDER BY s.reserve_usd DESC"
)

OLD_Q6 = (
    "SELECT (SELECT COUNT(*) FROM pools WHERE is_active = 1) AS total, "
    "COUNT(DISTINCT s.pool_id) AS live FROM snapshots s "
    "JOIN pools p ON p.pool_id = s.pool_id "
    "JOIN (SELECT p2.ticker_id AS tid, MAX(s2.ts) AS mts "
    "FROM pools p2 JOIN snapshots s2 ON s2.pool_id = p2.pool_id "
    "WHERE s2.ts >= strftime('%Y-%m-%dT%H:%M:%SZ','now','-2 hours') "
    "GROUP BY p2.ticker_id) latest "
    "ON latest.tid = p.ticker_id AND s.ts = latest.mts "
    "WHERE p.is_active = 1"
)

ROW_BOUND_LIMIT = 5000


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name + (f": {detail}" if detail else ""))


def extract_sql(start_marker):
    """Concatenate the string literals of one loadLatest statement as
    written in api/worker.js, starting at the given literal."""
    src = open(WORKER).read()
    fn = src.index("async function loadLatest")
    start = src.index(start_marker, fn)
    parts = []
    i = start
    lit_re = re.compile(r'\s*"((?:[^"\\]|\\.)*)"\s*(\+)?')
    # Between concatenated literals worker.js has `//` comment lines
    # — skip whitespace and //-comments, too.
    skip_re = re.compile(r"(?:\s|//[^\n]*\n)*")
    while True:
        m = lit_re.match(src, i)
        assert m, "venues SQL literal scan failed — worker.js shape changed?"
        parts.append(m.group(1))
        if m.group(2) != "+":
            break
        i = skip_re.match(src, m.end()).end()
    return "".join(parts)


def build_db(path):
    if os.path.exists(path):
        os.remove(path)
    conn = sqlite3.connect(path)
    conn.executescript(open(SCHEMA).read())
    now = datetime.now(timezone.utc)
    # Align the last cycle to a 5-min boundary at/below now.
    last = now.replace(second=0, microsecond=0)
    last -= timedelta(minutes=last.minute % 5)
    tickers = [f"T{i:02d}x" for i in range(44)]
    for t in tickers:
        conn.execute(
            "INSERT INTO universe (ticker_id, underlying, issuer, tier, "
            "status, created_at, updated_at) VALUES "
            "(?,?,?,'xstocks','active','2026-11-01T00:00:00Z',"
            "'2026-11-01T00:00:00Z')", (t, t, "xstocks"))
    # 149 pools, round-robin over 44 tickers (17 tickers own 4 pools,
    # 27 own 3). Stale cases below refer to pool ids / ticker ids.
    pools = [(f"solana:pool{pid}", tickers[pid % 44])
             for pid in range(149)]
    assert len(pools) == 149, len(pools)
    for pool_id, t in pools:
        conn.execute(
            "INSERT INTO pools (pool_id, ticker_id, chain, dex, "
            "pair_address, quote_token, is_active, min_liquidity_usd) "
            "VALUES (?,?,?,'raydium',?,'USDC',1,100000)",
            (pool_id, t, "solana", f"0x{pool_id[-4:]}"))
    # Snapshots: 5-min cycles for 21 days ending at `last` (~900K
    # rows — live scale; see module docstring: scale is load-bearing
    # for reproducing the live planner's choice). NO ANALYZE here:
    # the live DB has no planner statistics, and ANALYZE would flip
    # the planner to the cheap path for the OLD query too, making the
    # negative control vacuous.
    # Stale cases: pool solana:pool148 (ticker T16) stops at last-3h;
    # ticker T43x's 3 pools (pids 43, 87, 131) stop at last-3h (whole
    # ticker out of window). Both keep older snapshots, so only the
    # 2h-window filter excludes them — exactly the NULL-mts case.
    # reserve_usd differs per pool (200000 + pid) so the venues
    # ORDER BY is deterministic in the value check.
    stale_pool = "solana:pool148"
    stale_ticker = "T43x"
    n_cycles = 21 * 24 * 12  # 21 days
    rows = []
    for c in range(n_cycles):
        ts = (last - timedelta(minutes=5 * (n_cycles - 1 - c))).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        cutoff = (last - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for pid, (pool_id, t) in enumerate(pools):
            if ts > cutoff and (pool_id == stale_pool or t == stale_ticker):
                continue
            rows.append((pool_id, ts, 100.0, 200000 + pid))
    conn.executemany(
        "INSERT INTO snapshots (pool_id, ts, price_usd, reserve_usd, source) "
        "VALUES (?,?,?,?,'test')", rows)
    # Deliberately NO ANALYZE — see the snapshot comment above.
    conn.commit()
    return conn, last


def plan_lines(conn, sql):
    return [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)]


def verdict(plan):
    """(ok, reason, uses_pool_ts). The plan must touch snapshots only
    through bounded idx_snapshots_pool_ts seeks, except the scalar
    MAX subqueries. No bare SCAN of snapshots under any alias, no
    idx_snapshots_ts range/equality probe."""
    for ln in plan:
        if re.match(r"SCAN (s|s2|snapshots)\b", ln):
            return False, f"bare SCAN of snapshots: {ln}", False
        if "USING INDEX idx_snapshots_ts" in ln and "(ts" in ln:
            return False, (
                "idx_snapshots_ts range/equality probe "
                f"(the ~8.5K leg): {ln}"), False
        if "USING COVERING INDEX idx_snapshots_ts" in ln and "(ts" in ln:
            return False, (
                "idx_snapshots_ts covering probe "
                f"(the ~8.5K leg): {ln}"), False
    uses_pool_ts = any(
        "idx_snapshots_pool_ts" in ln
        for ln in plan)
    if not uses_pool_ts:
        return False, (
            "no idx_snapshots_pool_ts seek in plan: "
            + " | ".join(plan)), False
    return True, " | ".join(plan), True


def main():
    tmp = tempfile.mkdtemp(prefix="radar-venues-plan-")
    print(f"tmpdir: {tmp}")

    q5 = extract_sql('"SELECT p.ticker_id, p.dex, s.price_usd, s.reserve_usd "')
    q6 = extract_sql(
        '"SELECT (SELECT COUNT(*) FROM pools WHERE is_active = 1) AS total, "')
    check("venues Q5 extracted from api/worker.js (loadLatest)",
          q5.startswith("SELECT p.ticker_id, p.dex")
          and "CROSS JOIN snapshots s" in q5
          and "ORDER BY s.reserve_usd DESC" in q5, q5[:120])
    check("venues-live Q6 extracted from api/worker.js (loadLatest)",
          q6.startswith("SELECT (SELECT COUNT(*) FROM pools")
          and "AS live" in q6 and "EXISTS (SELECT 1 FROM snapshots s" in q6,
          q6[:120])

    conn, last = build_db(os.path.join(tmp, "venues.db"))
    n_pools = conn.execute(
        "SELECT COUNT(*) FROM pools WHERE is_active = 1").fetchone()[0]
    max_per_pool_2h = conn.execute(
        "SELECT MAX(cnt) FROM (SELECT COUNT(*) AS cnt FROM snapshots "
        "WHERE ts >= strftime('%Y-%m-%dT%H:%M:%SZ','now','-2 hours') "
        "GROUP BY pool_id)").fetchone()[0]
    print(f"synthetic DB: pools={n_pools}, "
          f"max rows/pool in 2h window={max_per_pool_2h}, "
          f"last cycle={last.strftime('%Y-%m-%dT%H:%M:%SZ')}")

    # (1) New statements' plans must satisfy the rules.
    for label, sql in [("Q5 venues list", q5), ("Q6 venues-live", q6)]:
        plan = plan_lines(conn, sql)
        ok, reason, _ = verdict(plan)
        check(f"new {label}: no bare snapshots SCAN, no "
              "idx_snapshots_ts range/equality probe, uses "
              "idx_snapshots_pool_ts", ok, reason)

    # (2) Negative control: the pre-fix statements MUST fail them.
    for label, sql in [("OLD Q5", OLD_Q5), ("OLD Q6", OLD_Q6)]:
        old_plan = plan_lines(conn, sql)
        old_ok, old_reason, _ = verdict(old_plan)
        check(f"negative control: {label} FAILS the plan rules "
              "(guard can detect the regression)",
              not old_ok, f"old plan passed?! {old_reason}")

    # (3) Values: old == new on synthetic data, and match expected.
    old5 = conn.execute(OLD_Q5).fetchall()
    new5 = conn.execute(q5).fetchall()
    check("Q5 old vs new values identical on synthetic data",
          old5 == new5,
          f"old rows={len(old5)} new rows={len(new5)}")
    check("Q5 returns 145 rows (149 pools minus 1 stale pool minus "
          "one wholly stale ticker's 3 pools)",
          len(new5) == 145, f"got {len(new5)}")
    old6 = conn.execute(OLD_Q6).fetchone()
    new6 = conn.execute(q6).fetchone()
    check("Q6 old vs new values identical on synthetic data",
          old6 == new6, f"old={old6} new={new6}")
    check("Q6 values match expected (total 149, live 145)",
          tuple(new6) == (149, 145), f"got {new6}")

    # (4) Worst-case rows bound < 5000 per statement (see module
    # docstring). Realistic cost with the MIN/MAX optimization is
    # ~750/run per statement.
    bound = (n_pools + n_pools * max_per_pool_2h
             + n_pools + n_pools + n_pools)
    check(f"worst-case rows/run bound {bound} < {ROW_BOUND_LIMIT}",
          bound < ROW_BOUND_LIMIT,
          f"bound={bound} (pools={n_pools}, "
          f"max/pool/2h={max_per_pool_2h})")
    print(f"INFO realistic cost with MIN/MAX optimization: "
          f"~{5 * n_pools} rows/run per statement "
          f"({n_pools} pool scans + {n_pools} scalar seeks "
          f"+ {n_pools} latest probes + {n_pools} snapshots seeks)")
    conn.close()

    print()
    if FAILURES:
        print(f"FAIL: {len(FAILURES)} check(s) failed:")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("LATEST VENUES QUERY PLAN GUARD: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
