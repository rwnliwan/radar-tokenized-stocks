# OPSI 1 — /api/latest venues 2h rewrite (per-pool MAX + EXISTS)

**Date:** 2026-11-27. **ACC:** Septian, 26 Nov 11:09 WITA ("klo ga works
baru opsi 1") — kondisi terpenuhi di cek harian 27 Nov 09:56 WITA.
**Scope:** query rewrite ONLY in `loadLatest()` (`api/worker.js`):
the two 2-hour venues statements (venues list + venues-live count).
No threshold, alert-logic, poller, cron, token, or response-shape
change.

## 1. Diagnosis (verified, not assumed)

- **Trigger:** cek harian 27 Nov 09:56 WITA — rate **11,725 reads/min**
  (> 8K), projection **506.5M/month (101% of the 500M limit)**,
  verdict **DANGER twice running** (26 Nov: 554.1M). Actuals:
  reads 291,544,044 (58.3%), written 5,190,388 (51.9% of 10M),
  storage 360.3 MB. The TTL 60s→300s mitigation (deploy 26 Nov
  ~11:05, version d7a1433d) did NOT bring the rate under 8K.
- **Culprit:** `/api/latest` → `loadLatest()`. Per-MISS ~8.5K rows
  (TTL commit 367ba47), venues 2h scans dominate.
- **Mechanism (from live EXPLAIN QUERY PLAN, §3):** the per-ticker
  latest-ts derived table range-scanned `idx_snapshots_ts` over the
  last 2h (~2,774 rows — calibrated 27 Nov 10:0x WITA) + one
  pools-PK probe per row; then the outer join probed
  `idx_snapshots_ts (ts=?)` once per distinct latest-ts (~44 values),
  reading ALL pools written at that minute (~149 rows each) + one
  pools probe per row. Probe multiplication, not a full table scan —
  the same mechanism as the 2026-11-15 health fix (fix #2), which
  is why the same cure applies.
- **False premise, corrected:** the old comment claimed the derived
  table was "bounded, not the old per-row correlated scan". Bounded
  in rows returned, but the 2h range scan + per-minute probes are
  what burn. The comment is corrected in this fix (see §2).

## 2. The fix

Both statements now drive from `pools` (one row per pool) with the
per-ticker latest-ts table built from per-pool scalar `MAX(ts)` on
`idx_snapshots_pool_ts (pool_id = ? AND ts >= ?)` — one bounded seek
per pool — instead of the 2h range scan. A ticker whose pools have
no snapshot in the last 2h gets `mts = NULL`, so its pools are never
counted — identical to the old query, where such a ticker simply has
no row in `latest`.

- **Venues list:** chained `CROSS JOIN` forces the loop order
  pools → latest → snapshots, so each pool seeks its snapshot by
  (pool_id, ts). A plain JOIN was measured and REJECTED (planner
  still drives from `latest` and probes `idx_snapshots_ts (ts=?)`
  once per ticker); a single CROSS JOIN was measured and REJECTED
  (planner still full-scans snapshots, 903K rows). Only the chained
  CROSS JOIN takes the cheap path on the live planner.
- **Venues-live count:** pools-driven + EXISTS probe per pool on
  `idx_snapshots_pool_ts`, exactly the `loadHealthMeta` shape
  (fix #2, 2026-11-15).

Semantics are IDENTICAL by construction (same set of pools listed /
counted: an active pool with a snapshot at its own ticker's latest
ts within 2h) and verified by byte-identical value comparison (§4).

## 3. EXPLAIN QUERY PLAN — live Turso DB (planning only, ~0 rows)

Run: `python3 review/explain_latest_venues_2026-11-27.py`
(log: `review/explain_latest_venues-2026-11-27.log`).

**OLD Q5 (venues list, as deployed):**
```
CO-ROUTINE latest
SEARCH s2 USING INDEX idx_snapshots_ts (ts>?)
SEARCH p2 USING INDEX sqlite_autoindex_pools_1 (pool_id=?)
USE TEMP B-TREE FOR GROUP BY
SCAN latest
SEARCH s USING INDEX idx_snapshots_ts (ts=?)
SEARCH p USING INDEX sqlite_autoindex_pools_1 (pool_id=?)
USE TEMP B-TREE FOR ORDER BY
```

**NEW Q5 (chained CROSS JOIN, deployed):**
```
MATERIALIZE latest
SCAN p0
USE TEMP B-TREE FOR GROUP BY
CORRELATED SCALAR SUBQUERY 1
SEARCH s2 USING COVERING INDEX idx_snapshots_pool_ts (pool_id=? AND ts>?)
SCAN p
SEARCH latest USING AUTOMATIC COVERING INDEX (tid=?)
SEARCH s USING INDEX idx_snapshots_pool_ts (pool_id=? AND ts=?)
USE TEMP B-TREE FOR ORDER BY
```

**OLD Q6 (venues-live, as deployed):** same 2h range scan +
`idx_snapshots_ts (ts=?)` probes as OLD Q5, plus
`USE TEMP B-TREE FOR count(DISTINCT)`.

**NEW Q6 (deployed):**
```
CO-ROUTINE latest
SCAN p0
USE TEMP B-TREE FOR GROUP BY
CORRELATED SCALAR SUBQUERY 2
SEARCH s2 USING COVERING INDEX idx_snapshots_pool_ts (pool_id=? AND ts>?)
SCAN p
SEARCH latest USING AUTOMATIC COVERING INDEX (tid=?)
CORRELATED SCALAR SUBQUERY 4
SEARCH s USING COVERING INDEX idx_snapshots_pool_ts (pool_id=? AND ts=?)
SCALAR SUBQUERY 1
SCAN pools
```

Every snapshots access in the new plans is a bounded seek on
`idx_snapshots_pool_ts` (equality on `pool_id`). No bare `SCAN
snapshots`, no `idx_snapshots_ts` range/equality probe.

**Rejected variants (measured, kept in the verification script as
negative controls):**
- Plain JOIN (derived table fixed, outer join unchanged): outer join
  still `SEARCH s USING INDEX idx_snapshots_ts (ts=?)` — FAIL.
- Single CROSS JOIN: `SCAN s` — full 903K-row scan of snapshots —
  FAIL (and the first verdict function missed it because it only
  matched the literal `SCAN snapshots`, not the alias `SCAN s` —
  fixed in the same script; lesson in §8).
- INDEXED BY `idx_snapshots_pool_ts` alone: `SCAN s USING INDEX
  idx_snapshots_pool_ts` — a full INDEX scan (903K entries), not
  seeks — FAIL. INDEXED BY restricts which index, not how it is
  walked.

## 4. Value comparison — byte-identical (live Turso)

Run: `python3 review/explain_latest_venues_2026-11-27.py`
(triple-run OLD, NEW, OLD per statement, bracketed by
poller_health cycle_ts; data stable within each run).

- Q5: old = new = 146 rows, byte-identical JSON, **3 runs**
  (cycles 02:01, 02:01, 02:11 UTC).
- Q6: old = new = (total 149, live 146), byte-identical, 3 runs.
- Calibration: snapshots last 2h 2,774; active pools 149;
  tickers 44; snapshots total 903,112.
- Permanent guard `qa/check_latest_venues_query_plan.py`
  (synthetic live-scale DB, 149 pools / 44 tickers / 21 days
  ≈ 900K snapshots, one stale pool + one wholly stale ticker,
  NO ANALYZE): new plans PASS, OLD Q5/Q6 FAIL the plan rules
  (negative control), old vs new values identical on synthetic
  data (145 rows; total 149, live 145), worst-case bound
  **4,172 < 5,000** per statement, realistic cost with the
  MIN/MAX optimization **~745 rows/run per statement**.

## 5. Tests updated

The four worker test harnesses key their Hrana mock on SQL text,
so the mock had to learn the new shapes (same as the 2026-11-15
health rewrite did in the same files):

- `qa/test_r7_worker.mjs`, `qa/test_r8_worker.mjs`,
  `qa/test_r9_worker.mjs`, `qa/test_radar_fix_worker.mjs`:
  new `CROSS JOIN snapshots s` branch returns the same
  per-ticker venues dataset (old branch kept for loadTicker
  stage 2, whose venue SQL is unchanged); the health/EXISTS
  matcher now accepts either `MAX(ts)` or `MAX(s2.ts)` spelling
  (the new venues-live count shares the EXISTS shape).
- P2-M2 SQL-shape assertions in r8/r9: the finder now also
  matches `CROSS JOIN snapshots s`; the "no global-MAX join"
  and "per-ticker MAX + GROUP BY" checks pass unchanged.
- All four suites PASS (0 FAIL), plus
  `qa/check_health_query_plan.py` and
  `qa/check_sparkline_query_plan.py` still PASS.

## 6. Deploy + live verification

- Deployed 27 Nov 2026 ~10:12 WITA via `python3
  api/deploy_worker.py` (wrangler): **Worker radar-api version
  1046edb1-fed6-4e89-9bc3-ee7dd13f2867**.
- `/api/latest` post-deploy (cache-buster, fresh MISS): HTTP 200,
  44 tickers, `venues_live` 146, `venues_total` 149 — identical
  to `/api/health` post-deploy (146/149) and to the direct Turso
  NEW Q6 result. No 502, no shape change.
- **Race note (honest, measured):** comparing the post-deploy
  payload against a direct OLD Q5 run ~1 minute later showed 42/44
  tickers differing in best_price/spread — NOT a semantic
  difference. The Worker computed at 02:12:19 UTC while the 02:11
  poller cycle's snapshots were still landing progressively; the
  payload's values match the 02:06-anchored snapshot rows exactly
  (AAPLr 356.79 @ 02:06, COINx 106.043 @ 02:06) and the later run's
  values match the 02:11-anchored rows exactly (356.76 @ 02:11,
  106.39 @ 02:11). Two reads minutes apart on live,
  progressively-written data are not the same data — which is why
  the byte-identical proof is done OLD-vs-NEW back-to-back in one
  run (§4), not payload-vs-later-query. The verification script
  was re-run a third time post-deploy: PASS again.
- The repeat fetch with the same cache-buster was also a MISS:
  per-colo edge cache (egress jumps colos; same note as the 26 Nov
  TTL deploy) — expected, not a defect.

## 7. Burn effect

- Per-MISS estimate: old ~8.5K rows → new ~3–3.5K rows
  (Q5 ~745 + Q6 ~745 + deviations/series/health/redemption/por
  ~1.5–2K). Saving ~5–5.5K rows per MISS.
- **Rate proof: PENDING — via the daily check 28 Nov 09:56.**
  A baseline row was written to `usage-api-log.md` at 27 Nov
  10:17 WITA (reads 302,857,585) so the 28 Nov check computes its
  rate over the ~23.6h post-deploy window. The rate column on the
  10:17 row itself (518,306/min) is a counter-flush artifact, NOT
  real burn — annotated in the log. No rate claim is made until
  the 28 Nov check lands.

## 8. Lessons (for the learning-draft; chief verifies before skill)

1. A plain JOIN rewrite can fix the derived table and still leave
   the expensive outer probe — always EXPLAIN the WHOLE statement,
   not just the part you changed.
2. A plan guard that matches `SCAN <table>` by literal table name
   misses `SCAN <alias>` — match aliases too (this guard's first
   version passed a full-scan plan).
3. `INDEXED BY` restricts WHICH index the planner uses, not HOW
   it walks it — it can still full-scan that index. Only a forced
   loop order (chained CROSS JOIN) or a correlated EXISTS/seek
   shape guarantees seeks.
4. Post-deploy payload-vs-later-query comparisons on live data
   are invalid when the poller writes progressively — the proof
   must be OLD-vs-NEW back-to-back in one run, bracketed by the
   poller cycle.
5. The Platform API usage counter flushes in bursts — a short
   window's "rate" column is meaningless; only the ~24h delta
   between daily checks is a rate.

## 9. Files changed

- `api/worker.js` — Q5 + Q6 in `loadLatest()` only.
- `review/explain_latest_venues_2026-11-27.py` + log — live
  EXPLAIN + byte-identical verification (3 passes).
- `review/FIX-LATEST-VENUES-READS-QA.md` — this file.
- `qa/check_latest_venues_query_plan.py` — permanent guard.
- `qa/test_r{7,8,9}_worker.mjs`, `qa/test_radar_fix_worker.mjs`
  — mock updates for the new SQL shapes (no assertion change
  except the P2-M2 finder in r8/r9).
