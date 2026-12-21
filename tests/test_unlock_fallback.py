"""Tests for multi-source upcoming unlock data and explicit gate status."""
from datetime import datetime, timedelta
from types import SimpleNamespace
import sys

import pandas as pd

import stock_data_fetcher as sdf


def _future_date(days=7):
    return (datetime.now().date() + timedelta(days=days)).strftime("%Y-%m-%d")


def test_unlocks_use_eastmoney_queue_fields(monkeypatch):
    date = _future_date()
    ak = SimpleNamespace(
        stock_restricted_release_queue_em=lambda symbol: pd.DataFrame([
            {"解禁时间": date, "占流通市值比例": "6.25%", "解禁数量": 12345}
        ]),
        stock_restricted_release_queue_sina=lambda symbol: (_ for _ in ()).throw(
            AssertionError("Sina must not run after Eastmoney succeeds")),
    )
    monkeypatch.setattr(sdf, "_check_source", lambda name: True)
    monkeypatch.setitem(sys.modules, "akshare", ak)

    out = sdf.fetch_upcoming_unlocks("600519", within_days=30)

    assert out == [{"date": date, "pct_of_float": 6.25,
                    "detail": "12345", "source":
                    "akshare/stock_restricted_release_queue_em"}]


def test_unlocks_fall_back_to_sina_without_ratio(monkeypatch):
    date = _future_date()
    ak = SimpleNamespace(
        stock_restricted_release_queue_em=lambda symbol: (_ for _ in ()).throw(
            ConnectionError("Eastmoney unavailable")),
        stock_restricted_release_queue_sina=lambda symbol: pd.DataFrame([
            {"解禁日期": date, "解禁数量": 9876}
        ]),
    )
    monkeypatch.setattr(sdf, "_check_source", lambda name: True)
    monkeypatch.setitem(sys.modules, "akshare", ak)

    out = sdf.fetch_upcoming_unlocks("600519", within_days=30)

    assert out[0]["date"] == date
    assert out[0]["pct_of_float"] is None
    assert out[0]["source"].endswith("queue_sina")


def test_analyze_marks_unlock_gate_not_enabled(monkeypatch):
    monkeypatch.setattr(sdf, "fetch_cn_a", lambda code, days: {
        "ohlcv": [{"date": f"2025-{(i - 1) // 28 + 1:02d}-{(i - 1) % 28 + 1:02d}",
                   "open": 10, "close": 10, "high": 10.1,
                   "low": 9.9, "volume": 1000} for i in range(1, 121)],
        "name": "TEST", "source": "syn", "errors": [], "realtime": {},
        "adjustment": "qfq",
    })
    monkeypatch.setattr(sdf, "fetch_upcoming_unlocks", lambda code, within_days=60: [])
    monkeypatch.setattr(sdf, "_benchmark_closes", lambda market, days=140: None)
    monkeypatch.setattr(sdf, "calc_relative_strength",
                        lambda market, closes, bench: {"rs_60d": None, "rs_20d": None})
    monkeypatch.setattr(sdf, "calc_tradability",
                        lambda realtime, code, name="": {"limit_status": "normal"})

    result = sdf.analyze_stock("600519", days=120, fetch_news=False)

    assert result["events"]["unlock_gate_status"] == "not_enabled"
    assert result["indicators"]["context"]["unlock_gate_status"] == "not_enabled"


def test_eastmoney_empty_or_past_batches_mark_verified_zero_unlock(monkeypatch):
    past_date = (datetime.now().date() - timedelta(days=180)).strftime("%Y-%m-%d")
    ak = SimpleNamespace(
        stock_restricted_release_queue_em=lambda symbol: pd.DataFrame([
            {"解禁时间": past_date, "占流通市值比例": "5.0%", "解禁数量": 10000}
        ]),
    )
    monkeypatch.setattr(sdf, "_check_source", lambda name: True)
    monkeypatch.setitem(sys.modules, "akshare", ak)
    monkeypatch.setattr(sdf, "fetch_cn_a", lambda code, days: {
        "ohlcv": [{"date": f"2025-{(i - 1) // 28 + 1:02d}-{(i - 1) % 28 + 1:02d}",
                   "open": 10, "close": 10, "high": 10.1,
                   "low": 9.9, "volume": 1000} for i in range(1, 121)],
        "name": "苏泊尔", "source": "syn", "errors": [], "realtime": {"price": 58.0, "pe_ratio": 20.0, "pb_ratio": 3.0},
        "adjustment": "qfq",
    })
    monkeypatch.setattr(sdf, "_benchmark_closes", lambda market, days=140: None)
    monkeypatch.setattr(sdf, "calc_relative_strength",
                        lambda market, closes, bench: {"rs_60d": 1.0, "rs_20d": 1.0})
    monkeypatch.setattr(sdf, "calc_tradability",
                        lambda realtime, code, name="": {"limit_status": "normal"})

    result = sdf.analyze_stock("002032", days=120, fetch_news=False)
    assert result["events"]["unlock_pct_30d"] == 0.0
    assert result["events"]["unlock_gate_status"] == "active"
    assert "events.unlock_pct_30d" not in result["data_quality"]["missing_fields"]


def test_o10_chinese_news_events_and_list_news_downweighting():
    today = datetime.now().strftime("%Y-%m-%d")
    items = [
        {"title": "【数据揭秘】融资客看好个股一览",
         "content": "002043 688827 000559 002032 立案调查",
         "date": today},
        {"title": "苏泊尔发布2026年三季报：拟实施中期现金分红并回购股份",
         "content": "公司业绩同比增长，拟派息并回购股份",
         "date": today},
    ]
    summary = sdf.analyze_news_sentiment(items)

    # Company-specific item sorted first and properly classified
    assert items[0]["scope"] == "company"
    assert items[0]["is_list_news"] is False
    assert items[0]["sentiment"] == "positive"
    assert "dividend" in items[0]["event_type"]
    assert "buyback_holding" in items[0]["event_type"]

    # List news item sorted second, tagged market_list, and its body risk word
    # does not trigger false company major_risk
    assert items[1]["scope"] == "market_list"
    assert items[1]["is_list_news"] is True
    assert items[1]["major_risk"] is False
    assert summary["has_major_risk"] is False
    assert summary["company_specific_count"] == 1
    assert summary["list_news_count"] == 1
    assert summary["sentiment_label"] == "positive"
