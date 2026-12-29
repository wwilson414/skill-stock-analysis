#!/usr/bin/env python3
"""P4-3: SQLite persistence layer (ROADMAP P4-3, reports/signals.db).

Tables
------
  signals(date, code, market, phase, mom, mr_score, comp_vol,
          combo_signal, combo_phase, combo_weight, gate_blocked, source,
          created_at)   PRIMARY KEY (date, code)
  trades(id, date, code, direction, price, size, pnl, status, created_at)
  portfolio(date, cash, positions, total_value, daily_return)

Conventions
-----------
* Incremental append: `save_signals` upserts on (date, code) — re-running a
  day never duplicates rows nor rewrites history (created_at is preserved on
  conflict; signal columns are refreshed).
* sqlite3 stdlib only (no ORM dependency); Row factory for dict access.
* Data flow (P4-3 onwards): analyze_stock() `combo` field / p4 harness rows
  -> row_to_signal() -> Store.save_signals() -> paper_trader.py (P4-4) replay.

Usage
  python3 references/store.py --demo                    # hermetic smoke (/tmp scratch db)
  python3 references/store.py --db reports/signals.db   # inspect the pipeline db
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import tempfile

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    date          TEXT NOT NULL,
    code          TEXT NOT NULL,
    market        TEXT,
    phase         TEXT,
    mom           REAL,
    mr_score      REAL,
    comp_vol      REAL,
    combo_signal  REAL,
    combo_phase   TEXT,
    combo_weight  REAL,
    gate_blocked  INTEGER DEFAULT 0,
    source        TEXT,
    created_at    TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (date, code)
);
CREATE INDEX IF NOT EXISTS idx_signals_code  ON signals(code);
CREATE INDEX IF NOT EXISTS idx_signals_phase ON signals(phase);
CREATE INDEX IF NOT EXISTS idx_signals_date  ON signals(date);

CREATE TABLE IF NOT EXISTS trades (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    date       TEXT NOT NULL,
    code       TEXT NOT NULL,
    direction  TEXT NOT NULL,          -- BUY / SELL
    price      REAL NOT NULL,
    size       REAL NOT NULL,
    pnl        REAL,
    status     TEXT DEFAULT 'open',    -- open / closed / cancelled
    created_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_trades_code ON trades(code);

CREATE TABLE IF NOT EXISTS portfolio (
    date         TEXT PRIMARY KEY,
    cash         REAL,
    positions    INTEGER,
    total_value  REAL,
    daily_return REAL
);

CREATE TABLE IF NOT EXISTS investment_theses (
    ticker                  TEXT PRIMARY KEY,
    raw_ticker              TEXT,
    market                  TEXT,
    company_name            TEXT,
    buy_date                TEXT,
    buy_price               REAL,
    position_size           REAL,
    currency                TEXT,
    buy_reason              TEXT,
    core_thesis             TEXT,
    expected_holding_period TEXT,
    expected_return_drivers TEXT,
    main_risks              TEXT,
    exit_conditions         TEXT,
    follow_up_indicators    TEXT,
    review_schedule         TEXT,
    next_review_date        TEXT,
    review_notes            TEXT,
    status                  TEXT DEFAULT 'INSUFFICIENT_DATA',
    status_history          TEXT,
    last_reviewed_at        TEXT,
    created_at              TEXT DEFAULT (datetime('now')),
    updated_at              TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_theses_status ON investment_theses(status);
CREATE INDEX IF NOT EXISTS idx_theses_next_review ON investment_theses(next_review_date);
"""

_SIGNAL_COLS = ("date", "code", "market", "phase", "mom", "mr_score",
                "comp_vol", "combo_signal", "combo_phase", "combo_weight",
                "gate_blocked", "source")


def row_to_signal(row: dict) -> dict:
    """Map a p2/p4 execution row (run_stock_combo output) to a signals row.

    None-safe: absent keys become NULL; gate_blocked stored as 0/1.
    """
    blocked = row.get("combo_blocked")
    return {
        "date": row.get("date"),
        "code": row.get("code"),
        "market": row.get("market"),
        "phase": row.get("phase"),
        "mom": row.get("mom"),
        "mr_score": row.get("mr_score"),
        "comp_vol": row.get("comp_vol"),
        "combo_signal": row.get("combo"),
        "combo_phase": row.get("combo_phase"),
        "combo_weight": row.get("combo_weight"),
        "gate_blocked": 1 if blocked else 0,
        "source": row.get("source"),
    }


class Store:
    """Thin sqlite3 wrapper over the P4-3 schema (CRUD + queries)."""

    def __init__(self, path: str = ":memory:"):
        if path != ":memory:" and os.path.dirname(os.path.abspath(path)):
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    # -- signals ------------------------------------------------------------
    def save_signals(self, rows: list) -> int:
        """Upsert signal rows (dict or p2/p4 row); returns rows written."""
        n = 0
        for r in rows:
            sig = r if "combo_signal" in r else row_to_signal(r)
            vals = [sig.get(c) for c in _SIGNAL_COLS]
            self.conn.execute(
                f"INSERT INTO signals ({', '.join(_SIGNAL_COLS)}) "
                f"VALUES ({', '.join('?' * len(_SIGNAL_COLS))}) "
                f"ON CONFLICT(date, code) DO UPDATE SET "
                + ", ".join(f"{c} = excluded.{c}" for c in _SIGNAL_COLS[2:]),
                vals)
            n += 1
        self.conn.commit()
        return n

    def query_signals(self, code: str = None, phase: str = None,
                      date_from: str = None, date_to: str = None,
                      limit: int = None) -> list:
        """Signals ordered by date/code; filters are AND-combined."""
        q, args = ["SELECT * FROM signals WHERE 1=1"], []
        for col, val in (("code", code), ("phase", phase)):
            if val:
                q.append(f" AND {col} = ?")
                args.append(val)
        if date_from:
            q.append(" AND date >= ?")
            args.append(date_from)
        if date_to:
            q.append(" AND date <= ?")
            args.append(date_to)
        q.append(" ORDER BY date, code")
        if limit:
            q.append(" LIMIT ?")
            args.append(limit)
        return [dict(r) for r in self.conn.execute("".join(q), args)]

    def latest_signal_date(self):
        row = self.conn.execute("SELECT MAX(date) AS d FROM signals").fetchone()
        return row["d"] if row else None

    # -- trades -------------------------------------------------------------
    def save_trade(self, date: str, code: str, direction: str, price: float,
                   size: float, status: str = "open") -> int:
        cur = self.conn.execute(
            "INSERT INTO trades (date, code, direction, price, size, status) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (date, code, direction.upper(), price, size, status))
        self.conn.commit()
        return cur.lastrowid

    def close_trade(self, trade_id: int, pnl: float,
                    status: str = "closed") -> bool:
        cur = self.conn.execute(
            "UPDATE trades SET pnl = ?, status = ? WHERE id = ?",
            (pnl, status, trade_id))
        self.conn.commit()
        return cur.rowcount > 0

    def query_trades(self, code: str = None, status: str = None) -> list:
        q, args = ["SELECT * FROM trades WHERE 1=1"], []
        for col, val in (("code", code), ("status", status)):
            if val:
                q.append(f" AND {col} = ?")
                args.append(val)
        q.append(" ORDER BY id")
        return [dict(r) for r in self.conn.execute("".join(q), args)]

    # -- portfolio ----------------------------------------------------------
    def save_portfolio_snapshot(self, date: str, cash: float,
                                positions: int, total_value: float,
                                daily_return: float = None) -> None:
        self.conn.execute(
            "INSERT INTO portfolio (date, cash, positions, total_value, "
            "daily_return) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(date) DO UPDATE SET cash = excluded.cash, "
            "positions = excluded.positions, "
            "total_value = excluded.total_value, "
            "daily_return = excluded.daily_return",
            (date, cash, positions, total_value, daily_return))
        self.conn.commit()

    def get_portfolio_series(self) -> list:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM portfolio ORDER BY date")]

    # -- investment theses (N-08) -------------------------------------------
    _THESIS_JSON_FIELDS = (
        "expected_return_drivers",
        "main_risks",
        "exit_conditions",
        "follow_up_indicators",
        "status_history",
    )

    @classmethod
    def _decode_thesis_row(cls, row) -> dict:
        d = dict(row)
        for field in cls._THESIS_JSON_FIELDS:
            raw = d.get(field)
            if isinstance(raw, str):
                try:
                    d[field] = json.loads(raw)
                except Exception:
                    d[field] = []
            elif raw is None:
                d[field] = []
        return d

    @staticmethod
    def _canonical_thesis_key(ticker: str) -> str:
        s = str(ticker or "").strip().upper()
        if s.endswith(".HK") and s[:-3].isdigit():
            return s[:-3].zfill(5)
        if s.startswith("HK") and s[2:].isdigit():
            return s[2:].zfill(5)
        if "." in s:
            base, suf = s.rsplit(".", 1)
            if suf in ("SH", "SZ", "SS", "BJ") and base.isdigit():
                return base
        if s[:2] in ("SH", "SZ", "BJ") and s[2:].isdigit():
            return s[2:]
        return s

    def save_thesis(self, thesis: dict) -> dict:
        """Idempotent upsert on `ticker`: preserves `created_at` and merges `status_history`."""
        t = dict(thesis or {})
        raw_tkr = str(t.get("raw_ticker") or t.get("ticker") or "").strip()
        ticker = self._canonical_thesis_key(t.get("ticker") or raw_tkr)
        if not ticker:
            raise ValueError("thesis requires a non-empty 'ticker'")

        existing = self.get_thesis(ticker)
        history = list(t.get("status_history") or [])
        if existing and existing.get("status_history") and not history:
            history = list(existing["status_history"])

        notes = t.get("review_notes") if t.get("review_notes") is not None else t.get("notes")
        payload = {
            "ticker": ticker,
            "raw_ticker": raw_tkr or ticker,
            "market": t.get("market"),
            "company_name": t.get("company_name"),
            "buy_date": t.get("buy_date"),
            "buy_price": t.get("buy_price"),
            "position_size": t.get("position_size"),
            "currency": t.get("currency"),
            "buy_reason": t.get("buy_reason"),
            "core_thesis": t.get("core_thesis"),
            "expected_holding_period": t.get("expected_holding_period"),
            "expected_return_drivers": json.dumps(list(t.get("expected_return_drivers") or []), ensure_ascii=False),
            "main_risks": json.dumps(list(t.get("main_risks") or []), ensure_ascii=False),
            "exit_conditions": json.dumps(list(t.get("exit_conditions") or []), ensure_ascii=False),
            "follow_up_indicators": json.dumps(list(t.get("follow_up_indicators") or []), ensure_ascii=False),
            "review_schedule": t.get("review_schedule"),
            "next_review_date": t.get("next_review_date"),
            "review_notes": notes,
            "status": t.get("status") or "INSUFFICIENT_DATA",
            "status_history": json.dumps(history, ensure_ascii=False),
            "last_reviewed_at": t.get("last_reviewed_at"),
        }
        cols = list(payload.keys())
        update_cols = [c for c in cols if c != "ticker"]
        self.conn.execute(
            f"INSERT INTO investment_theses ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))}) "
            f"ON CONFLICT(ticker) DO UPDATE SET "
            + ", ".join(f"{c} = excluded.{c}" for c in update_cols)
            + ", updated_at = datetime('now')",
            [payload[c] for c in cols],
        )
        self.conn.commit()
        return self.get_thesis(ticker)

    def get_thesis(self, ticker: str) -> dict | None:
        key = self._canonical_thesis_key(ticker)
        row = self.conn.execute(
            "SELECT * FROM investment_theses WHERE ticker = ? OR raw_ticker = ?",
            (key, str(ticker or "").strip()),
        ).fetchone()
        return self._decode_thesis_row(row) if row else None

    def query_theses(self, market: str = None, status: str = None,
                     due_on_or_before: str = None) -> list:
        q, args = ["SELECT * FROM investment_theses WHERE 1=1"], []
        if market:
            q.append(" AND market = ?")
            args.append(market)
        if status:
            q.append(" AND status = ?")
            args.append(status)
        if due_on_or_before:
            q.append(" AND next_review_date IS NOT NULL AND next_review_date <= ?")
            args.append(due_on_or_before)
        q.append(" ORDER BY ticker")
        return [self._decode_thesis_row(r) for r in self.conn.execute("".join(q), args)]


def _demo(db_path: str):
    """Smoke: upsert 2 signals (1 duplicate round), trade lifecycle, portfolio."""
    with Store(db_path) as st:
        demo = [
            {"date": "2026-09-01", "code": "600519", "market": "cn_a",
             "phase": "uptrend_pullback", "mom": 72.0, "mr_score": None,
             "comp_vol": 0.8, "combo": 0.8, "combo_phase": "uptrend_pullback",
             "combo_weight": 1.0, "combo_blocked": False, "source": "demo"},
            {"date": "2026-09-02", "code": "600519", "market": "cn_a",
             "phase": "downtrend_decline", "mom": 31.0, "mr_score": 2.9,
             "comp_vol": None, "combo": 0.87,
             "combo_phase": "downtrend_decline", "combo_weight": 0.3,
             "combo_blocked": False, "source": "demo"},
        ]
        st.save_signals(demo)
        st.save_signals(demo)          # duplicate round -> upsert, still 2 rows
        q = st.query_signals(code="600519")
        assert len(q) == 2, q
        assert q[1]["combo_signal"] == 0.87
        assert q[1]["gate_blocked"] == 0
        tid = st.save_trade("2026-09-01", "600519", "buy", 110.0, 100)
        st.close_trade(tid, pnl=1240.0)
        trades = st.query_trades(code="600519")
        assert trades[0]["pnl"] == 1240.0 and trades[0]["status"] == "closed"
        st.save_portfolio_snapshot("2026-09-01", 90000.0, 1, 111000.0, 0.0)
        st.save_portfolio_snapshot("2026-09-02", 90000.0, 1, 112240.0, 0.0112)
        series = st.get_portfolio_series()
        assert len(series) == 2 and series[-1]["total_value"] == 112240.0
        print(f"[store] demo OK -> {db_path}")
        print(f"[store] latest_signal_date: {st.latest_signal_date()}")
        print(f"[store] signals: {len(q)} | trades: {len(trades)} | "
              f"portfolio: {len(series)}")


def main():
    ap = argparse.ArgumentParser(description="P4-3 SQLite store smoke")
    ap.add_argument("--db", default=None,
                    help="SQLite path (default: reports/signals.db); with "
                         "--demo the default is a scratch file in /tmp")
    ap.add_argument("--demo", action="store_true")
    args = ap.parse_args()
    if args.demo:
        # The demo asserts exact row counts for 600519, which only hold on a
        # scratch database — never touch the pipeline db unless --db was given
        # explicitly (a populated reports/signals.db would fail the assert).
        db = args.db
        if db is None:
            db = os.path.join(tempfile.gettempdir(), "store_demo.db")
            if os.path.exists(db):
                os.remove(db)
        _demo(db)
    else:
        print(f"db: {args.db or 'reports/signals.db'} (use --demo for a smoke run)")


if __name__ == "__main__":
    main()
