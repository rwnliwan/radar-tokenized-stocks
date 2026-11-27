"""OPSI 1 — /api/latest venues 2h rewrite (2026-11-27).

Rewrites the two 2-hour venues statements in loadLatest() (api/worker.js)
from the 2h range scan on idx_snapshots_ts to the per-pool MAX + EXISTS
pattern of the 2026-11-15 health fix (fix #2, review/FIX-HEALTH-READS-QA.md):

  - derived table: per-ticker latest ts = MAX over its pools of the
    per-pool scalar MAX(ts) on idx_snapshots_pool_ts (one bounded seek
    per pool) instead of a 2h range scan of idx_snapshots_ts (~2,628
    rows + probe multiplication);
  - venues list: same outer join (pools x snapshots at s.ts = mts),
    ORDER BY unchanged;
  - venues-live count: driven from pools + EXISTS probe per pool,
    exactly the loadHealthMeta shape.

Semantics IDENTICAL by construction (same argument as the health fix):
a ticker's mts is the MAX of the same set of timestamps either way;
a ticker with no snapshot in 2h gets mts = NULL in the new derived
table (no row in `latest` in the old one) so its pools contribute
nothing in both. Verified here by byte-identical value comparison
(OLD, NEW, OLD triple-run to detect a poller cycle landing mid-test).

Runs EXPLAIN QUERY PLAN (planning only, ~0 rows) + one execution of
each statement + calibration counts. Token via turso_client (vault).
Usage: python3 review/explain_latest_venues_2026-11-27.py
Exit 0 = plans cheap + values byte-identical; else DO NOT DEPLOY.
"""
import json
import sys

sys.path.insert(0, "/home/hatch/workspace/radar-tokenized-stocks")
import turso_client  # noqa: E402

DERIVED_OLD = (
    "(SELECT p2.ticker_id AS tid, MAX(s2.ts) AS mts "
    "FROM pools p2 JOIN snapshots s2 ON s2.pool_id = p2.pool_id "
    "WHERE s2.ts >= strftime('%Y-%m-%dT%H:%M:%SZ','now','-2 hours') "
    "GROUP BY p2.ticker_id)"
)

DERIVED_NEW = (
    "(SELECT p0.ticker_id AS tid, "
    "MAX((SELECT MAX(s2.ts) FROM snapshots s2 "
    "WHERE s2.pool_id = p0.pool_id "
    "AND s2.ts >= strftime('%Y-%m-%dT%H:%M:%SZ','now','-2 hours'))) AS mts "
    "FROM pools p0 GROUP BY p0.ticker_id)"
)

# Q5 — venues list, as deployed in loadLatest().
OLD_Q5 = (
    "SELECT p.ticker_id, p.dex, s.price_usd, s.reserve_usd "
    "FROM pools p JOIN snapshots s ON s.pool_id = p.pool_id "
    "JOIN " + DERIVED_OLD + " latest "
    "ON latest.tid = p.ticker_id AND s.ts = latest.mts "
    "WHERE p.is_active = 1 "
    "ORDER BY s.reserve_usd DESC"
)

# Q5 NEW — same outer shape, derived table rebuilt per-pool.
NEW_Q5 = (
    "SELECT p.ticker_id, p.dex, s.price_usd, s.reserve_usd "
    "FROM pools p JOIN snapshots s ON s.pool_id = p.pool_id "
    "JOIN " + DERIVED_NEW + " latest "
    "ON latest.tid = p.ticker_id AND s.ts = latest.mts "
    "WHERE p.is_active = 1 "
    "ORDER BY s.reserve_usd DESC"
)

# Q5 NEW-X — CROSS JOIN forces pools-first loop order, so the snapshots
# seek is per (pool_id, mts) on idx_snapshots_pool_ts even if the
# planner would otherwise drive from `latest` and probe
# idx_snapshots_ts (ts=?) once per ticker (~149 rows each). Used only
# if the plain NEW_Q5 plan takes the expensive path.
# MEASURED 27 Nov: FAILS — planner still puts SCAN s first (full
# 903K-row scan). The single CROSS JOIN only constrains p vs latest,
# not the third table. Kept here as a negative control.
NEW_Q5X = (
    "SELECT p.ticker_id, p.dex, s.price_usd, s.reserve_usd "
    "FROM pools p "
    "CROSS JOIN " + DERIVED_NEW + " latest "
    "ON latest.tid = p.ticker_id "
    "JOIN snapshots s ON s.pool_id = p.pool_id AND s.ts = latest.mts "
    "WHERE p.is_active = 1 "
    "ORDER BY s.reserve_usd DESC"
)

# Q5 NEW-I — INDEXED BY forces the snapshots seek onto
# idx_snapshots_pool_ts (pool_id=? AND ts=?), the same fail-loud
# pattern as the 2026-11-15 sparkline fix (INDEXED BY
# idx_deviations_ts). If the index is ever dropped the statement
# fails loudly instead of silently rescanning.
NEW_Q5I = (
    "SELECT p.ticker_id, p.dex, s.price_usd, s.reserve_usd "
    "FROM pools p JOIN snapshots s INDEXED BY idx_snapshots_pool_ts "
    "ON s.pool_id = p.pool_id "
    "JOIN " + DERIVED_NEW + " latest "
    "ON latest.tid = p.ticker_id AND s.ts = latest.mts "
    "WHERE p.is_active = 1 "
    "ORDER BY s.reserve_usd DESC"
)

# Q5 NEW-C — chained CROSS JOIN: (pools CROSS JOIN latest) CROSS JOIN
# snapshots forces the whole loop order pools -> latest -> snapshots,
# so s is always reached by a (pool_id, ts) seek. Fallback if
# INDEXED BY is not enough on its own.
NEW_Q5C = (
    "SELECT p.ticker_id, p.dex, s.price_usd, s.reserve_usd "
    "FROM pools p "
    "CROSS JOIN " + DERIVED_NEW + " latest "
    "ON latest.tid = p.ticker_id "
    "CROSS JOIN snapshots s ON s.pool_id = p.pool_id AND s.ts = latest.mts "
    "WHERE p.is_active = 1 "
    "ORDER BY s.reserve_usd DESC"
)

# Q6 — venues-live count, as deployed in loadLatest().
OLD_Q6 = (
    "SELECT (SELECT COUNT(*) FROM pools WHERE is_active = 1) AS total, "
    "COUNT(DISTINCT s.pool_id) AS live FROM snapshots s "
    "JOIN pools p ON p.pool_id = s.pool_id "
    "JOIN " + DERIVED_OLD + " latest "
    "ON latest.tid = p.ticker_id AND s.ts = latest.mts "
    "WHERE p.is_active = 1"
)

# Q6 NEW — pools-driven + EXISTS, exactly the loadHealthMeta shape.
NEW_Q6 = (
    "SELECT (SELECT COUNT(*) FROM pools WHERE is_active = 1) AS total, "
    "COUNT(*) AS live FROM pools p "
    "JOIN " + DERIVED_NEW + " latest "
    "ON latest.tid = p.ticker_id "
    "WHERE p.is_active = 1 "
    "AND EXISTS (SELECT 1 FROM snapshots s "
    "WHERE s.pool_id = p.pool_id AND s.ts = latest.mts)"
)


def show_plan(label, sql):
    print(f"===== EXPLAIN QUERY PLAN — {label} =====")
    res = turso_client.execute("EXPLAIN QUERY PLAN " + sql)
    lines = [str(r.get("detail")) for r in turso_client.rows(res)]
    for ln in lines:
        print("  " + ln)
    print()
    return lines


def verdict_new(plan):
    """New plans must touch snapshots only via bounded
    idx_snapshots_pool_ts seeks (pool_id=?), except the single MAX(ts)
    probe pattern inside the scalar subquery. No bare SCAN of the
    snapshots table under ANY alias (s / s2 / snapshots), no
    idx_snapshots_ts range/equality probe."""
    import re
    for ln in plan:
        if re.match(r"SCAN (s|s2|snapshots)\b", ln):
            return False, f"bare SCAN of snapshots: {ln}"
        if "USING INDEX idx_snapshots_ts" in ln and "(ts" in ln:
            return False, f"idx_snapshots_ts range/equality probe: {ln}"
        if "USING COVERING INDEX idx_snapshots_ts" in ln and "(ts" in ln:
            return False, f"idx_snapshots_ts covering probe: {ln}"
    uses_pool_ts = any("idx_snapshots_pool_ts" in ln for ln in plan)
    if not uses_pool_ts:
        return False, "no idx_snapshots_pool_ts seek in plan"
    return True, " | ".join(plan)


def canon(rows):
    return json.dumps(rows, sort_keys=True, separators=(",", ":"))


def run(sql):
    return turso_client.rows(turso_client.execute(sql))


def latest_cycle():
    r = run("SELECT cycle_ts FROM poller_health ORDER BY id DESC LIMIT 1")
    return r[0]["cycle_ts"] if r else None


def main():
    failures = []

    print("===== CALIBRATION =====")
    print("snapshots last 2h:", run(
        "SELECT COUNT(*) AS n FROM snapshots "
        "WHERE ts >= strftime('%Y-%m-%dT%H:%M:%SZ','now','-2 hours')"))
    print("active pools:", run(
        "SELECT COUNT(*) AS n FROM pools WHERE is_active = 1"))
    print("tickers:", run("SELECT COUNT(DISTINCT ticker_id) AS n FROM pools"))
    print("snapshots total:", run("SELECT COUNT(*) AS n FROM snapshots"))
    print()

    plans = {}
    for label, sql in [("OLD Q5", OLD_Q5), ("NEW Q5", NEW_Q5),
                       ("NEW Q5-X (CROSS JOIN)", NEW_Q5X),
                       ("NEW Q5-I (INDEXED BY)", NEW_Q5I),
                       ("NEW Q5-C (chained CROSS JOIN)", NEW_Q5C),
                       ("OLD Q6", OLD_Q6), ("NEW Q6", NEW_Q6)]:
        plans[label] = show_plan(label, sql)

    verdicts = {}
    for label in ["NEW Q5", "NEW Q5-X (CROSS JOIN)", "NEW Q5-I (INDEXED BY)",
                  "NEW Q5-C (chained CROSS JOIN)", "NEW Q6"]:
        ok, reason = verdict_new(plans[label])
        verdicts[label] = ok
        print(("PASS " if ok else "FAIL ") + f"plan {label}: {reason}")
    # Deploy candidate for Q5: INDEXED BY first (mirrors the sparkline
    # fix), chained CROSS JOIN as fallback. Plain NEW Q5 and single
    # CROSS JOIN are rejected variants — their plan verdicts are
    # informational only, not failures.
    q5_candidate = None
    if verdicts["NEW Q5-I (INDEXED BY)"]:
        q5_candidate = "NEW Q5-I (INDEXED BY)"
    elif verdicts["NEW Q5-C (chained CROSS JOIN)"]:
        q5_candidate = "NEW Q5-C (chained CROSS JOIN)"
    else:
        failures.append("no Q5 candidate has a cheap plan")
    if not verdicts["NEW Q6"]:
        failures.append("plan NEW Q6")
    print(f"Q5 deploy candidate: {q5_candidate}")
    print()

    print("===== VALUE COMPARISON (OLD, NEW, OLD triple-run) =====")
    cyc_before = latest_cycle()
    old5a = run(OLD_Q5)
    new5 = run(NEW_Q5)
    new5x = run(NEW_Q5X)
    new5i = run(NEW_Q5I)
    new5c = run(NEW_Q5C)
    old5b = run(OLD_Q5)
    old6a = run(OLD_Q6)
    new6 = run(NEW_Q6)
    old6b = run(OLD_Q6)
    cyc_after = latest_cycle()
    print(f"poller cycle before={cyc_before} after={cyc_after}")
    if cyc_before != cyc_after:
        print("WARN: poller cycle landed mid-test — re-run to confirm")
        failures.append("cycle moved mid-test")
    print(f"Q5 rows: old={len(old5a)} new={len(new5)} newX={len(new5x)} "
          f"newI={len(new5i)} newC={len(new5c)}")
    print(f"Q6 old: {old6a}  new: {new6}")
    print("Q5 old#1 == old#2 (data stable):", canon(old5a) == canon(old5b))
    if canon(old5a) != canon(old5b):
        failures.append("Q5 old runs differ — data moved mid-test")
    print("Q5 old == new (byte-identical):", canon(old5a) == canon(new5))
    if canon(old5a) != canon(new5):
        failures.append("Q5 old != new")
        a, b = old5a, new5
        for i in range(min(len(a), len(b))):
            if canon([a[i]]) != canon([b[i]]):
                print(f"  first diff row {i}: old={a[i]} new={b[i]}")
                break
        print(f"  len old={len(a)} len new={len(b)}")
    print("Q5 old == newX (byte-identical):", canon(old5a) == canon(new5x))
    if canon(old5a) != canon(new5x):
        print("  NOTE: newX value mismatch (rejected variant, informational)")
    print("Q5 old == newI (byte-identical):", canon(old5a) == canon(new5i))
    if canon(old5a) != canon(new5i):
        if q5_candidate == "NEW Q5-I (INDEXED BY)":
            failures.append("Q5 old != newI (deploy candidate)")
        a, b = old5a, new5i
        for i in range(min(len(a), len(b))):
            if canon([a[i]]) != canon([b[i]]):
                print(f"  first diff row {i}: old={a[i]} new={b[i]}")
                break
        print(f"  len old={len(a)} len new={len(b)}")
    print("Q5 old == newC (byte-identical):", canon(old5a) == canon(new5c))
    if canon(old5a) != canon(new5c):
        if q5_candidate == "NEW Q5-C (chained CROSS JOIN)":
            failures.append("Q5 old != newC (deploy candidate)")
        print("  NOTE: newC value mismatch (informational unless candidate)")
    print("Q6 old#1 == old#2 (data stable):", canon(old6a) == canon(old6b))
    if canon(old6a) != canon(old6b):
        failures.append("Q6 old runs differ — data moved mid-test")
    print("Q6 old == new (byte-identical):", canon(old6a) == canon(new6))
    if canon(old6a) != canon(new6):
        failures.append("Q6 old != new")

    print()
    if failures:
        print(f"FAIL: {len(failures)} check(s) failed:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("VENUES REWRITE VERIFICATION: PASS — safe to deploy")
    return 0


if __name__ == "__main__":
    sys.exit(main())
