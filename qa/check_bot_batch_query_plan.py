"""Permanent guard for the bot.py batched venue loads (fix #3, 2026-11-15).

The old load_live_tickers() ran one ts-anchored venue query PER
TICKER: 44 queries/pass, ~285 rows each, ~12.5K rows/pass, 3.51M
rows/day (Yesterday 14 Nov Top Queries). The fix
(_load_venues_batched, bot.py) groups the frozen anchors by DISTINCT
deviations cycle ts and runs ONE query per distinct ts with the
tickers sharing it in an IN list (normally D=1 — the poller writes a
cycle under one ts) — ~285 rows/pass in the normal case.

This guard proves the batching (and any future edit) keeps that shape:

  1. It extracts the batched statement AS WRITTEN in bot.py
     (_load_venues_batched) — not a copy — instantiates the IN list
     with 3 tickers, and checks its EXPLAIN QUERY PLAN on a synthetic
     DB built from schema.sql at LIVE scale (44 tickers, 149 pools,
     10 days of 5-min snapshots ~430K rows, 10 days of deviations
     ~127K rows, NO ANALYZE — same scale/stats discipline as
     qa/check_health_query_plan.py and qa/check_sparkline_query_plan.py):
       - no bare SCAN of snapshots (the plan must be the ts-seek
         SEARCH s USING INDEX idx_snapshots_ts (ts=?) + pools probe,
         the proven old per-ticker plan shape), and
       - no bare SCAN of pools.
  2. Negative control (BEHAVIORAL — a plan rule cannot distinguish
     old from new here, because the old per-ticker statement has the
     SAME ts-seek plan shape; the improvement is frequency, not plan):
     a reference implementation of the PRE-FIX per-ticker loop MUST
     issue 44 pools queries on the synthetic data, while the new code
     MUST issue exactly (# distinct anchor ts) + (# fallback tickers)
     pools queries (2 in the synthetic case: 1 batched + 1 fallback).
     If the code ever regresses to per-ticker queries, the count
     check fails. The old loop is kept here as a constant + loop.
  3. Value check: old loop vs new code return IDENTICAL per-ticker
     venue sets on the synthetic data (exact sets — venue order was
     never part of the contract: the old code had no ORDER BY), and
     the row count matches the expected venue population. The stale
     ticker (no deviations row in the 500-row window) MUST go through
     the UNCHANGED per-pool MAX fallback and return the same venues
     as the old loop's fallback.
  4. The fallback SQL text in bot.py must still be present verbatim
     (the fix must not remove or merge it into the batched query).
  5. Worst-case rows bound: one distinct-ts query reads at most
     3 x (snapshot rows at any single ts) — ts rows + pools probes +
     returned rows. With 149 pools the bound is 447 < 500 per query;
     per pass it is (distinct ts, <= ~12) x 447, normally 1 x 447.
     The guard asserts the per-query bound < 500.

All local sqlite, never touches Turso live, no network.
Usage: python3 qa/check_bot_batch_query_plan.py   (exit 0 = PASS)
"""
import os
import re
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA = os.path.join(ROOT, "schema.sql")
BOT = os.path.join(ROOT, "bot.py")

sys.path.insert(0, ROOT)
import bot  # noqa: E402  (token is lazy; import touches no vault/DB)

FAILURES = []

# The pre-fix per-ticker statements (verbatim, from bot.py before
# 2026-11-15). Reference for the value + call-count comparison only.
OLD_ANCHORED_SQL = (
    "SELECT p.dex, s.price_usd, s.reserve_usd FROM pools p "
    "JOIN snapshots s ON s.pool_id = p.pool_id "
    "WHERE p.ticker_id = ? AND p.is_active = 1 "
    "AND s.reserve_usd >= ? "
    "AND s.ts = ?"
)
OLD_FALLBACK_SQL = (
    "SELECT p.dex, s.price_usd, s.reserve_usd FROM pools p "
    "JOIN snapshots s ON s.pool_id = p.pool_id "
    "WHERE p.ticker_id = ? AND p.is_active = 1 "
    "AND s.reserve_usd >= ? "
    "AND s.ts = (SELECT MAX(ts) FROM snapshots s2 WHERE s2.pool_id = p.pool_id)"
)
LIQ_MIN = 100000.0
ROW_BOUND_LIMIT = 500


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name + (f": {detail}" if detail else ""))


def extract_batched_template():
    """The batched statement template AS WRITTEN in bot.py
    (_load_venues_batched): the fixed SELECT/WHERE text with the
    {placeholders} slot for the IN list. A future edit to the SQL is
    tested, not a copy."""
    src = open(BOT).read()
    start = src.index('"SELECT p.ticker_id, p.dex, s.price_usd, s.reserve_usd "')
    parts = []
    i = start
    # NOTE: the SQL in bot.py uses IMPLICIT literal concatenation
    # (adjacent "..." lines, no '+'), unlike the worker.js SQL the
    # health/sparkline guards extract (explicit '+'). The scan below
    # therefore continues over bare adjacent literals too.
    lit_re = re.compile(r'\s*"((?:[^"\\]|\\.)*)"')
    while True:
        m = lit_re.match(src, i)
        assert m, "batched SQL literal scan failed — bot.py shape changed?"
        parts.append(m.group(1))
        k = m.end()
        while k < len(src) and src[k] in " \t\n":
            k += 1
        if k < len(src) and src[k] == "+":
            k += 1
            while k < len(src) and src[k] in " \t\n":
                k += 1
        if k < len(src) and src[k] == '"':
            i = k
            continue
        if src[k:k + 2] == 'f"':
            m2 = re.match(
                r'f"AND p\.ticker_id IN \(\{(placeholders)\}\)"', src[k:])
            assert m2, ("IN-list f-string not found after batched SQL "
                        "literals — bot.py shape changed?")
            parts.append("AND p.ticker_id IN ({placeholders})")
        break
    return "".join(parts)


def instantiate(template, n_tids):
    return template.replace(
        "{placeholders}", ", ".join(["?"] * n_tids))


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
    # 149 pools: 17 tickers get 4 pools, 27 get 3 (17*4 + 27*3 = 149).
    # Ticker T43x (the stale one) gets 3 pools, all ACTIVE — its
    # fallback venues must be non-empty so the fallback path is
    # actually exercised.
    pools_per = [4] * 17 + [3] * 27
    assert sum(pools_per) == 149
    pool_rows = []
    for ti, t in enumerate(tickers):
        for pi in range(pools_per[ti]):
            pool_rows.append((f"pool:{t}:{pi}", t, "solana", "raydium",
                              f"addr:{t}:{pi}", None, 1, 100000))
    conn.executemany(
        "INSERT INTO pools (pool_id, ticker_id, chain, dex, pair_address,"
        " quote_token, is_active, min_liquidity_usd) "
        "VALUES (?,?,?,?,?,?,?,?)", pool_rows)
    for t in tickers:
        conn.execute(
            "INSERT INTO universe (ticker_id, underlying, issuer, tier, "
            "status, created_at, updated_at) VALUES "
            "(?,?,?,'xstocks','active','2026-11-01T00:00:00Z',"
            "'2026-11-01T00:00:00Z')", (t, t, "xstocks"))
    # Deviations: one row per ticker per 5-min cycle for 10 days
    # (~127K rows — live scale). NO ANALYZE (live DB has no planner
    # statistics). Stale ticker T43x stops 2h before `last`, so its
    # newest row is OUTSIDE the 500-row window (44 tickers x 12/hr
    # = ~57 min) — it must take the MAX fallback, like live AMDr.
    n_cycles = 10 * 24 * 12
    stale = tickers[43]
    dev_rows = []
    for c in range(n_cycles):
        ts = (last - timedelta(minutes=5 * (n_cycles - 1 - c))).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        in_last_2h = c >= n_cycles - 24
        for t in tickers:
            if t == stale and in_last_2h:
                continue
            dev_rows.append((t, ts, 100.0, 0.01, 3000000.0, 3))
    conn.executemany(
        "INSERT INTO deviations (ticker_id, ts, depth_weighted_price, "
        "dev_vs_median_pct, qualifying_depth_usd, pools_used) "
        "VALUES (?,?,?,?,?,?)", dev_rows)
    # Snapshots: one row per pool per 5-min cycle for 10 days
    # (~429K rows — live scale; live snapshots is ~900K over 21 days).
    # Reserve alternates 200K/500K (all qualifying); price 100.0 for
    # every pool except the first pool of each ticker (101.0) so venue
    # sets differ per pool. The stale ticker keeps snapshots (its
    # pools still report) — the fallback must find them.
    snap_rows = []
    for c in range(n_cycles):
        ts = (last - timedelta(minutes=5 * (n_cycles - 1 - c))).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        for pi, (pid, t, _ch, _dx, _pa, _qt, _ia, _ml) in enumerate(pool_rows):
            snap_rows.append((pid, ts,
                              101.0 if pi % 4 == 0 else 100.0,
                              500000.0 if pi % 2 else 200000.0))
    conn.executemany(
        "INSERT INTO snapshots (pool_id, ts, price_usd, reserve_usd, "
        "source) VALUES (?,?,?,?,'test')", snap_rows)
    conn.commit()
    return conn, last


def plan_lines(conn, sql, args=None):
    return [r[3] for r in conn.execute(
        "EXPLAIN QUERY PLAN " + sql, list(args or []))]


def venue_set(rows):
    return sorted((r["dex"], r["price_usd"], r["reserve_usd"]) for r in rows)


def main():
    tmp = tempfile.mkdtemp(prefix="radar-bot-batch-plan-")
    print(f"tmpdir: {tmp}")

    template = extract_batched_template()
    check("batched SQL template extracted from bot.py "
          "(_load_venues_batched)",
          template.startswith(
              "SELECT p.ticker_id, p.dex, s.price_usd, s.reserve_usd")
          and "p.ticker_id IN ({placeholders})" in template
          and "s.ts = ?" in template,
          template[:200])
    sql3 = instantiate(template, 3)

    conn, last = build_db(os.path.join(tmp, "botbatch.db"))
    n_pools = conn.execute(
        "SELECT COUNT(*) FROM pools WHERE is_active = 1").fetchone()[0]
    max_ts_rows = conn.execute(
        "SELECT COUNT(*) FROM snapshots WHERE ts = ?",
        (last.strftime("%Y-%m-%dT%H:%M:%SZ"),)).fetchone()[0]
    print(f"synthetic DB: active pools={n_pools}, "
          f"snapshot rows at newest ts={max_ts_rows}, "
          f"last cycle={last.strftime('%Y-%m-%dT%H:%M:%SZ')}")

    # (1) The new statement's plan must be the bounded ts-seek shape.
    plan = plan_lines(conn, sql3, [LIQ_MIN,
                                   last.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                   "T00x", "T01x", "T02x"])
    print("plan: " + " | ".join(plan))
    bare_scan = [ln for ln in plan
                 if ln.startswith("SCAN snapshots")
                 or ln.startswith("SCAN pools")]
    seeks_ts = any("USING INDEX idx_snapshots_ts" in ln and "(ts" in ln
                   for ln in plan)
    check("new batched SQL: ts-seek on idx_snapshots_ts, no bare SCAN "
          "of snapshots/pools",
          not bare_scan and seeks_ts,
          " | ".join(plan))

    # (2) Fallback SQL text still present verbatim in bot.py.
    src = open(BOT).read()
    check("per-pool MAX fallback SQL still present verbatim in bot.py",
          "AND s.ts = (SELECT MAX(ts) FROM snapshots s2 WHERE "
          "s2.pool_id = p.pool_id)" in src)

    # (3) Behavioural: old loop vs new code on the synthetic DB,
    # with a sqlite-backed fake db_query. Count pools queries.
    def make_fake(counts):
        def fake_query(sql, args=None):
            if "FROM pools p" in sql:
                counts["n"] += 1
            cur = conn.execute(sql, list(args or []))
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]
        return fake_query

    # The `latest` map exactly as load_live_tickers builds it.
    dev_rows = make_fake({"n": 0})(
        "SELECT ticker_id, ts, depth_weighted_price, dev_vs_median_pct, "
        "qualifying_depth_usd, pools_used, exit_score, exit_score_version, "
        "exit_score_components FROM deviations "
        "ORDER BY ts DESC, id DESC LIMIT 500")
    latest = {}
    for r in dev_rows:
        if r["ticker_id"] not in latest:
            latest[r["ticker_id"]] = r
    uni = [{"ticker_id": t, "issuer": "xstocks"}
           for t in [f"T{i:02d}x" for i in range(44)]]
    anchors = [(u["ticker_id"], latest[u["ticker_id"]]["ts"])
               for u in uni
               if u["ticker_id"] in latest
               and latest[u["ticker_id"]].get("ts")]
    no_anchor = [u["ticker_id"] for u in uni
                 if u["ticker_id"] not in latest
                 or not latest[u["ticker_id"]].get("ts")]
    n_distinct_ts = len({mts for _, mts in anchors})
    print(f"synthetic latest: anchored={len(anchors)} "
          f"(distinct ts={n_distinct_ts}), no-anchor={no_anchor}")

    # Old reference loop (pre-fix behaviour): one pools query/ticker.
    old_counts = {"n": 0}
    old_fake = make_fake(old_counts)
    old_by_ticker = {}
    for u in uni:
        tid = u["ticker_id"]
        d = latest.get(tid) or {}
        if d.get("ts"):
            rows = old_fake(OLD_ANCHORED_SQL, [tid, LIQ_MIN, d["ts"]])
        else:
            rows = old_fake(OLD_FALLBACK_SQL, [tid, LIQ_MIN])
        old_by_ticker[tid] = venue_set(rows)
    check("negative control: pre-fix loop issues 44 pools queries "
          "(guard can detect a per-ticker regression)",
          old_counts["n"] == 44, f"old calls={old_counts['n']}")

    # New code, same data, counting pools queries.
    new_counts = {"n": 0}
    orig_query = bot.db_query
    bot.db_query = make_fake(new_counts)
    try:
        tickers = bot.load_live_tickers(now_utc=datetime.now(timezone.utc))
    finally:
        bot.db_query = orig_query
    new_by_ticker = {}
    for t in tickers:
        new_by_ticker[t["ticker"]] = sorted(
            (v["dex"], v["price"], v["reserve"]) for v in t["venues"])
    expected_calls = n_distinct_ts + len(no_anchor)
    check(f"new code issues {expected_calls} pools queries "
          f"({n_distinct_ts} distinct-ts batched + {len(no_anchor)} "
          f"fallback), not 44",
          new_counts["n"] == expected_calls,
          f"new calls={new_counts['n']}")
    check("new code returns all 44 tickers",
          len(tickers) == 44 and set(new_by_ticker) == set(old_by_ticker),
          f"got {len(tickers)} tickers")
    diffs = [tid for tid in sorted(old_by_ticker)
             if old_by_ticker[tid] != new_by_ticker.get(tid)]
    check("old vs new per-ticker venue sets identical (incl. the "
          "stale ticker's fallback venues)",
          not diffs,
          f"diffs={diffs[:5]}")
    stale_tid = no_anchor[0] if no_anchor else None
    if stale_tid:
        check(f"stale ticker {stale_tid} has fallback venues "
              f"(non-empty, same as old loop)",
              len(new_by_ticker.get(stale_tid, [])) > 0
              and new_by_ticker.get(stale_tid) == old_by_ticker.get(stale_tid),
              f"new={new_by_ticker.get(stale_tid)} "
              f"old={old_by_ticker.get(stale_tid)}")

    # (4) Worst-case rows bound per distinct-ts query < 500:
    # ts rows + pools probes + returned rows <= 3 x rows at one ts.
    bound = 3 * max_ts_rows
    check(f"worst-case rows/query bound {bound} < {ROW_BOUND_LIMIT}",
          bound < ROW_BOUND_LIMIT, f"bound={bound} "
          f"(rows at one ts={max_ts_rows})")
    print(f"INFO realistic cost: ~{2 * max_ts_rows + len(anchors)} "
          f"rows/pass in the normal case (D=1: one ts-seek of "
          f"~{max_ts_rows} snapshot rows + ~{max_ts_rows} pools probes "
          f"+ {len(anchors)}-ticker IN list)")
    conn.close()

    print()
    if FAILURES:
        print(f"FAIL: {len(FAILURES)} check(s) failed:")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("BOT BATCH QUERY PLAN GUARD: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
