"""F5 race fix (2026-11-14): bot must pair dw + perp from the SAME cycle.

Proven in review/F5-BACKTEST.md §3.3, baris per baris dari DB live:
- COINx 13 Nov 02:42:52 UTC: bot memakai perp siklus 02:41 ($129.53)
  dengan dw siklus 02:36 ($130.85) -> -1.01% -> alert menyala; replay
  sejajar-siklus (02:41: perp $129.53 vs dw $130.70) -> -0.90% -> tidak.
- METAx 13 Nov 15:28:18 UTC: bot memakai perp 15:26 ($625.63) dengan
  dw 15:21 ($632.75) -> -1.12% -> menyala; replay sejajar-siklus
  (15:26: perp $625.63 vs dw $629.12) -> -0.56% -> tidak.
Kedua kasus memakai HARGA ASLI dari DB (deviations + perp_snapshots
13 Nov); hanya stempel waktunya digeser ke "sekarang" supaya dev row
lolos gate dev_stale (<= 15 mnt, dihitung dari jam nyata).

Aturan baru (sama persis dengan qa/f5_audit.py perp_dev_series yang
dipakai replay): perp yang dipakai adalah snapshot TERBARU pada/ SEBELUM
ts deviations row — tidak pernah snapshot yang LEBIH BARU dari dev row.
Bila hanya ada snapshot yang lebih baru, ticker itu tidak punya kaki
perp pada pass ini (perp_px None -> perp_fresh False -> tidak dievaluasi).
Bila snapshot siklus dev hilang (perp sempat gagal satu siklus), dipakai
snapshot terakhir pada/sebelumnya yang masih segar (<= 15 mnt) — BUKAN
snapshot siklus berikutnya.

- (R1) Dua kasus nyata: kode lama menyala (-1.01% / -1.12%), kode baru
  tidak menyala (-0.88% / -0.49% pada dw siklus dev) dan perp_ts yang
  dipakai == dev ts (siklus sama).
- (R2) Alert sejati pada siklus yang sama TETAP menyala, dengan dev_pct
  dari pasangan siklus-sama (-1.10%), bukan dari snapshot yang lebih
  baru (-1.50% pada kode lama).
- (R3) Hanya snapshot lebih baru yang ada -> tidak ada kaki perp,
  tidak menyala (kode lama menyala).
- (R4) Siklus perp hilang: dipakai snapshot terakhir pada/sebelum dev
  ts (aturan yang sama dengan replay), bukan snapshot berikutnya.

Pure + stubbed-DB only: no network, no token, no Telegram send, no
production reads/writes. Run: python3 qa/test_f5_race_fix.py
(exit 0 = PASS).
"""
import os
import sys
from datetime import datetime, timedelta, timezone

ROOT = "/home/hatch/workspace/radar-tokenized-stocks"
sys.path.insert(0, ROOT)
import bot  # noqa: E402  (token is lazy; import touches no vault/DB)

FAILURES = []
UTC = timezone.utc
NOW = datetime.now(UTC)
DEV_TS = NOW - timedelta(minutes=7)      # dev row: 7 mnt lalu (segar)
NEWER_TS = NOW - timedelta(minutes=2)    # snapshot perp 1 siklus LEBIH BARU
OLDER_TS = NOW - timedelta(minutes=12)   # snapshot perp 1 siklus LEBIH LAMA


def ts(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)


def dev_row(ticker, dw, ts_dt):
    return {"ticker_id": ticker, "ts": ts(ts_dt),
            "depth_weighted_price": dw, "dev_vs_median_pct": 0.10,
            "qualifying_depth_usd": 3000000.0, "pools_used": 2,
            "exit_score": 10.0, "exit_score_version": "exit_score_v2",
            "exit_score_components": 4}


def perp_row(ticker, px, ts_dt):
    return {"ticker_id": ticker, "ts": ts(ts_dt),
            "perp_px": px, "perp_px_source": "mark"}


def make_fake(dev_rows, perp_rows):
    def fake_query(sql, args=None):
        if "FROM universe ORDER BY tier" in sql:
            seen = []
            for r in dev_rows:
                if r["ticker_id"] not in seen:
                    seen.append(r["ticker_id"])
            return [{"ticker_id": t, "issuer": "xStocks"} for t in seen]
        if "FROM deviations" in sql:
            return sorted(dev_rows, key=lambda r: r["ts"], reverse=True)
        if "FROM perp_snapshots" in sql:
            return sorted(perp_rows, key=lambda r: r["ts"], reverse=True)
        if "FROM pools p" in sql:
            # Fix #3 (2026-11-15): venue loads are batched — the batched
            # query returns rows for ALL anchored tickers (bot.py groups
            # them by ticker_id); the per-ticker MAX fallback returns
            # rows for args[0] only.
            if "IN (" in sql:
                rows = []
                for r in dev_rows:
                    rows.append({"ticker_id": r["ticker_id"],
                                 "dex": "raydium", "price_usd": 400.10,
                                 "reserve_usd": 3000000.0})
                    rows.append({"ticker_id": r["ticker_id"],
                                 "dex": "orca", "price_usd": 400.20,
                                 "reserve_usd": 500000.0})
                return rows
            return [{"ticker_id": args[0] if args else None,
                     "dex": "raydium", "price_usd": 400.10,
                     "reserve_usd": 3000000.0},
                    {"ticker_id": args[0] if args else None,
                     "dex": "orca", "price_usd": 400.20,
                     "reserve_usd": 500000.0}]
        if "FROM redemption_windows" in sql:
            return [{"status": "open", "window_note": None,
                     "next_open_at": None}]
        if "FROM por_feeds" in sql:
            return [{"age_hours": 6.0,
                     "last_update_ts": ts(NOW - timedelta(hours=6))}]
        raise AssertionError(f"unexpected query: {sql[:100]}")
    return fake_query


def load_with(dev_rows, perp_rows):
    orig = bot.db_query
    bot.db_query = make_fake(dev_rows, perp_rows)
    try:
        return bot.load_live_tickers(now_utc=NOW)
    finally:
        bot.db_query = orig


def perp_alerts(tickers, ticker):
    return [a for a in bot.evaluate_alerts(tickers, False)
            if a["type"] == "perp_deviation" and a["ticker"] == ticker]


def by_ticker(tickers, ticker):
    return [t for t in tickers if t["ticker"] == ticker][0]


# ---------------- (R1) dua kasus nyata 13 Nov ----------------
# COINx: dw 02:36 = 130.85; perp 02:36 = 129.70 (-0.88%), perp 02:41 = 129.53.
# METAx: dw 15:21 = 632.75; perp 15:21 = 629.66 (-0.49%), perp 15:26 = 625.63.
tickers = load_with(
    [dev_row("COINx", 130.85, DEV_TS), dev_row("METAx", 632.75, DEV_TS)],
    [perp_row("COINx", 129.53, NEWER_TS), perp_row("COINx", 129.70, DEV_TS),
     perp_row("METAx", 625.63, NEWER_TS), perp_row("METAx", 629.66, DEV_TS)])
c, m = by_ticker(tickers, "COINx"), by_ticker(tickers, "METAx")
check("R1 COINx memakai perp siklus sama ($129.70, ts == dev ts)",
      c.get("perp_px") == 129.70 and c.get("perp_ts") == ts(DEV_TS)
      and c.get("perp_fresh") is True,
      f"perp_px={c.get('perp_px')} perp_ts={c.get('perp_ts')} dev_ts={ts(DEV_TS)}")
check("R1 COINx race TIDAK menyala (kode lama: -1.01% menyala)",
      not perp_alerts(tickers, "COINx"),
      f"got {perp_alerts(tickers, 'COINx')}")
check("R1 METAx memakai perp siklus sama ($629.66, ts == dev ts)",
      m.get("perp_px") == 629.66 and m.get("perp_ts") == ts(DEV_TS)
      and m.get("perp_fresh") is True,
      f"perp_px={m.get('perp_px')} perp_ts={m.get('perp_ts')} dev_ts={ts(DEV_TS)}")
check("R1 METAx race TIDAK menyala (kode lama: -1.12% menyala)",
      not perp_alerts(tickers, "METAx"),
      f"got {perp_alerts(tickers, 'METAx')}")

# ---------------- (R2) alert sejati siklus-sama tetap menyala ----------------
# dw = 100.00; perp siklus sama = 98.90 (-1.10%, di atas ambang);
# perp 1 siklus lebih baru = 98.50 (kode lama menghitung -1.50%).
tickers = load_with(
    [dev_row("TSLAx", 100.00, DEV_TS)],
    [perp_row("TSLAx", 98.50, NEWER_TS), perp_row("TSLAx", 98.90, DEV_TS)])
t = by_ticker(tickers, "TSLAx")
p = perp_alerts(tickers, "TSLAx")
check("R2 alert sejati tetap menyala dengan dev siklus-sama -1.10%",
      len(p) == 1 and p[0]["dev_pct"] == -1.1
      and t.get("perp_px") == 98.90,
      f"got {p} perp_px={t.get('perp_px')}")

# ---------------- (R3) hanya snapshot lebih baru -> tanpa kaki perp ----------------
tickers = load_with(
    [dev_row("NVDAx", 100.00, DEV_TS)],
    [perp_row("NVDAx", 98.90, NEWER_TS)])
t = by_ticker(tickers, "NVDAx")
check("R3 hanya perp lebih baru -> perp_px None, tidak segar, tidak menyala",
      t.get("perp_px") is None and t.get("perp_fresh") is False
      and not perp_alerts(tickers, "NVDAx"),
      f"perp_px={t.get('perp_px')} perp_fresh={t.get('perp_fresh')} "
      f"alerts={perp_alerts(tickers, 'NVDAx')}")

# ---------------- (R4) siklus perp hilang -> snapshot terakhir sebelumnya ----------------
# dw 02:41 COINx = 130.70; perp 02:41 HILANG; perp 02:36 = 129.70
# (-0.77%, di bawah ambang); perp 02:46 = 129.45 (lebih baru, jangan dipakai).
tickers = load_with(
    [dev_row("COINx", 130.70, DEV_TS)],
    [perp_row("COINx", 129.45, NEWER_TS), perp_row("COINx", 129.70, OLDER_TS)])
t = by_ticker(tickers, "COINx")
check("R4 perp siklus hilang -> dipakai snapshot terakhir sebelumnya ($129.70)",
      t.get("perp_px") == 129.70 and t.get("perp_ts") == ts(OLDER_TS)
      and t.get("perp_fresh") is True and not perp_alerts(tickers, "COINx"),
      f"perp_px={t.get('perp_px')} perp_ts={t.get('perp_ts')} "
      f"alerts={perp_alerts(tickers, 'COINx')}")

print()
if FAILURES:
    print(f"FAILURES: {len(FAILURES)}: {FAILURES}")
    sys.exit(1)
print("ALL PASS")
