#!/usr/bin/env python3
"""Pruebas unitarias y de humo. No tocan state.json ni trades.csv reales."""
import csv
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import memebot  # noqa: E402


def _pair(**kw):
    base = dict(
        token="Mint1111111111111111111111111111111111111",
        symbol="TEST",
        pair_address="Pair1111111111111111111111111111111111111",
        price_usd=1.0,
        liquidity_usd=50000,
        fdv_usd=200000,
        age_minutes=120,
        volume_h1=50000,
        buys_h1=200,
        sells_h1=100,
        change_m5=5.0,
        change_h1=20.0,
        url="https://dexscreener.com/solana/test",
        name="Test Token",
    )
    base.update(kw)
    return memebot.Pair(**base)


class FakeHTTP:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, req, timeout=15):
        url = req.full_url if hasattr(req, "full_url") else req.get_full_url()
        body = req.data.decode() if req.data else ""
        self.calls.append((url, body, timeout, dict(req.headers)))
        for key, handler in self.routes.items():
            if key in url or (body and key in body):
                payload = handler(url, body) if callable(handler) else handler
                if isinstance(payload, Exception):
                    raise payload
                raw = json.dumps(payload).encode()
                return _Resp(raw)
        raise TimeoutError(f"no mock for {url}")


class _Resp:
    def __init__(self, raw):
        self._raw = raw
        self.status = 200

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class EntryAndOnchainTests(unittest.TestCase):
    def setUp(self):
        memebot._ONCHAIN_CACHE.clear()
        memebot._HONEYPOT_CACHE.clear()
        memebot._SOL_USD_CACHE.update(ts=0.0, price=None)
        self.cfg = dict(memebot.DEFAULT_CONFIG)
        with open(os.path.join(HERE, "config.json")) as f:
            self.cfg.update(json.load(f))
        self.cfg["jupiter_min_interval_seconds"] = 0
        self._sleep = mock.patch.object(memebot.time, "sleep", lambda *_a, **_k: None)
        self._sleep.start()

    def tearDown(self):
        self._sleep.stop()

    def test_market_filters_still_reject_low_liquidity(self):
        why = memebot.entry_reasons(self.cfg, _pair(liquidity_usd=1000))
        self.assertTrue(any(x.startswith("liq ") for x in why))

    def test_default_min_age_is_20_minutes(self):
        self.assertEqual(memebot.DEFAULT_CONFIG["min_age_minutes"], 20)
        self.assertEqual(self.cfg["min_age_minutes"], 20)

    def test_mint_and_freeze_authority_rejected(self):
        mint = "MintAuth111111111111111111111111111111111"

        def rpc(url, body):
            req = json.loads(body)
            if req["method"] == "getAccountInfo":
                return {"result": {"value": {"data": {"parsed": {"info": {
                    "mintAuthority": "Auth111",
                    "freezeAuthority": "Frz111",
                    "supply": "1000",
                    "decimals": 6,
                }}}}}}
            return {"result": {"value": []}}

        routes = {
            "api.mainnet-beta.solana.com": rpc,
            "solana-rpc.publicnode.com": rpc,
            "/report/summary": {"score_normalised": 1, "risks": [], "rugged": False},
            "/report": {
                "rugged": False, "mintAuthority": "Auth111", "freezeAuthority": "Frz111",
                "topHolders": [{"address": "H1", "owner": "O1", "pct": 5.0}],
                "knownAccounts": {}, "markets": [], "lockers": {},
            },
        }
        with mock.patch("urllib.request.urlopen", FakeHTTP(routes)):
            why = memebot.onchain_reasons(self.cfg, mint, "PairX")
        self.assertIn("mint authority activa", why)
        self.assertIn("freeze authority activa", why)

    def test_concentration_excludes_lp_and_rejects_whale(self):
        mint = "MintWhale11111111111111111111111111111111"
        pair = "PairLP11111111111111111111111111111111111"
        report = {
            "rugged": False,
            "mintAuthority": None,
            "freezeAuthority": None,
            "topHolders": [
                {"address": "Vault", "owner": pair, "pct": 80.0},
                {"address": "Whale", "owner": "WhaleOwner", "pct": 30.0},
                {"address": "H2", "owner": "O2", "pct": 8.0},
            ],
            "knownAccounts": {pair: {"name": "Pump Fun AMM", "type": "AMM"}},
            "markets": [{"pubkey": pair, "liquidityA": "Vault"}],
            "lockers": {},
        }

        def rpc(url, body):
            return {"result": {"value": {"data": {"parsed": {"info": {
                "mintAuthority": None, "freezeAuthority": None,
                "supply": "1000", "decimals": 6,
            }}}}}}

        routes = {
            "api.mainnet-beta.solana.com": rpc,
            "solana-rpc.publicnode.com": rpc,
            "/report/summary": {"score_normalised": 1, "risks": []},
            "/report": report,
        }
        with mock.patch("urllib.request.urlopen", FakeHTTP(routes)):
            why = memebot.onchain_reasons(self.cfg, mint, pair)
        self.assertTrue(any(x.startswith("holder ") for x in why), why)

    def test_rugcheck_score_and_rugged_rejected(self):
        mint = "MintRug1111111111111111111111111111111111"

        def rpc(url, body):
            return {"result": {"value": {"data": {"parsed": {"info": {
                "mintAuthority": None, "freezeAuthority": None,
                "supply": "1000", "decimals": 6,
            }}}}}}

        routes = {
            "api.mainnet-beta.solana.com": rpc,
            "solana-rpc.publicnode.com": rpc,
            "/report/summary": {
                "score_normalised": 73,
                "risks": [{"name": "Creator history of rugged tokens", "level": "danger"}],
            },
            "/report": {"rugged": True, "topHolders": [], "knownAccounts": {}, "markets": [], "lockers": {}},
        }
        with mock.patch("urllib.request.urlopen", FakeHTTP(routes)):
            why = memebot.onchain_reasons(self.cfg, mint, "PairY")
        self.assertTrue(any("rugcheck score" in x for x in why), why)
        self.assertIn("rugcheck rugged", why)
        self.assertTrue(any("Creator history" in x for x in why), why)

    def test_api_timeout_fail_closed_rejects(self):
        mint = "MintOk11111111111111111111111111111111111"

        def boom(url, body):
            raise TimeoutError("slow")

        routes = {
            "api.mainnet-beta.solana.com": boom,
            "solana-rpc.publicnode.com": boom,
            "rugcheck.xyz": boom,
        }
        with mock.patch("urllib.request.urlopen", FakeHTTP(routes)):
            why = memebot.onchain_reasons(self.cfg, mint, "PairZ")
        self.assertTrue(any(x.startswith("on-chain incompleto") for x in why), why)

    def test_api_timeout_fail_open_when_disabled(self):
        mint = "MintOk11111111111111111111111111111111111"
        self.cfg["onchain_fail_closed"] = False

        def boom(url, body):
            raise TimeoutError("slow")

        routes = {
            "api.mainnet-beta.solana.com": boom,
            "solana-rpc.publicnode.com": boom,
            "rugcheck.xyz": boom,
        }
        with mock.patch("urllib.request.urlopen", FakeHTTP(routes)):
            why = memebot.onchain_reasons(self.cfg, mint, "PairZ")
        self.assertEqual(why, [])

    def test_token2022_transfer_fee_rejected(self):
        mint = "MintT221111111111111111111111111111111111"

        def rpc(url, body):
            req = json.loads(body)
            if req["method"] == "getAccountInfo":
                return {"result": {"value": {
                    "owner": memebot.TOKEN_2022_PROGRAM,
                    "data": {"program": "spl-token-2022", "parsed": {"info": {
                        "mintAuthority": None, "freezeAuthority": None,
                        "supply": "1000", "decimals": 6,
                        "extensions": [
                            {"extension": "metadataPointer", "state": {}},
                            {"extension": "transferFeeConfig", "state": {"transferFeeBasisPoints": 500}},
                        ],
                    }}},
                }}}
            return {"result": {"value": []}}

        routes = {
            "api.mainnet-beta.solana.com": rpc,
            "solana-rpc.publicnode.com": rpc,
            "/report/summary": {"score_normalised": 1, "risks": [], "rugged": False},
            "/report": {
                "rugged": False,
                "topHolders": [{"address": "H1", "owner": "O1", "pct": 4.0}],
                "knownAccounts": {}, "markets": [], "lockers": {},
            },
        }
        with mock.patch("urllib.request.urlopen", FakeHTTP(routes)):
            why = memebot.onchain_reasons(self.cfg, mint, "PairT22")
        self.assertIn("token-2022 transfer fee", why)

    def test_token2022_metadata_only_passes(self):
        mint = "MintMeta111111111111111111111111111111111"

        def rpc(url, body):
            req = json.loads(body)
            if req["method"] == "getAccountInfo":
                return {"result": {"value": {
                    "owner": memebot.TOKEN_2022_PROGRAM,
                    "data": {"program": "spl-token-2022", "parsed": {"info": {
                        "mintAuthority": None, "freezeAuthority": None,
                        "supply": "1000", "decimals": 6,
                        "extensions": [
                            {"extension": "metadataPointer", "state": {}},
                            {"extension": "tokenMetadata", "state": {}},
                        ],
                    }}},
                }}}
            return {"result": {"value": []}}

        routes = {
            "api.mainnet-beta.solana.com": rpc,
            "solana-rpc.publicnode.com": rpc,
            "/report/summary": {"score_normalised": 1, "risks": [], "rugged": False},
            "/report": {
                "rugged": False,
                "topHolders": [{"address": "H1", "owner": "O1", "pct": 4.0}],
                "knownAccounts": {}, "markets": [], "lockers": {},
            },
        }
        with mock.patch("urllib.request.urlopen", FakeHTTP(routes)):
            why = memebot.onchain_reasons(self.cfg, mint, "PairMeta")
        self.assertEqual(why, [])

    def test_low_liquidity_danger_is_ignored(self):
        mint = "MintLiq1111111111111111111111111111111111"

        def rpc(url, body):
            return {"result": {"value": {"data": {"parsed": {"info": {
                "mintAuthority": None, "freezeAuthority": None,
                "supply": "1000", "decimals": 6,
            }}}}}}

        routes = {
            "api.mainnet-beta.solana.com": rpc,
            "solana-rpc.publicnode.com": rpc,
            "/report/summary": {
                "score_normalised": 33,
                "risks": [{"name": "Low Liquidity", "level": "danger"}],
            },
            "/report": {
                "rugged": False,
                "topHolders": [{"address": "H1", "owner": "O1", "pct": 4.0}],
                "knownAccounts": {}, "markets": [], "lockers": {},
            },
        }
        with mock.patch("urllib.request.urlopen", FakeHTTP(routes)):
            why = memebot.onchain_reasons(self.cfg, mint, "PairL")
        self.assertEqual(why, [])


def _raw_pair(**kw):
    now_ms = int(time.time() * 1000)
    raw = {
        "chainId": "solana",
        "pairAddress": "Pair1111111111111111111111111111111111111",
        "pairCreatedAt": now_ms - 45 * 60 * 1000,
        "priceUsd": "1.0",
        "fdv": 200000,
        "liquidity": {"usd": 50000},
        "volume": {"h1": 50000, "h24": 200000},
        "txns": {"h1": {"buys": 200, "sells": 100}},
        "priceChange": {"m5": 5.0, "h1": 20.0, "h6": 8.0, "h24": 12.0},
        "baseToken": {
            "address": "Mint1111111111111111111111111111111111111",
            "symbol": "TEST",
            "name": "Test Token",
        },
        "url": "https://dexscreener.com/solana/test",
    }
    raw.update(kw)
    return raw


def _stable_candles(price=1.0, peak=1.05, n=20, start=1_700_000_000):
    rows = []
    for i in range(n):
        high = peak if i == n // 2 else price * 1.01
        rows.append((start + i * 60, price, high, price * 0.99, price))
    return rows


def _crash_candles(price=1.0, peak=1.30, n=20, start=1_700_000_000):
    rows = []
    for i in range(n):
        high = peak if i == 2 else price * 1.02
        close = peak if i < 3 else price
        rows.append((start + i * 60, close, high, min(close, price) * 0.98, close))
    return rows


class AgeAndChartFilterTests(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(memebot.DEFAULT_CONFIG)
        with open(os.path.join(HERE, "config.json")) as f:
            self.cfg.update(json.load(f))
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        os.environ.pop("MIN_AGE_MINUTES", None)

    def tearDown(self):
        self._env.stop()

    def test_missing_pair_created_at_fails_closed(self):
        raw = _raw_pair()
        raw.pop("pairCreatedAt")
        p = memebot._parse_dexscreener_pair(raw)
        self.assertIsNotNone(p)
        self.assertFalse(p.age_known)
        self.assertIsNone(p.age_minutes)
        why = memebot.entry_reasons(self.cfg, p)
        self.assertIn("sin fecha de creación", why)

    def test_zero_pair_created_at_fails_closed(self):
        p = memebot._parse_dexscreener_pair(_raw_pair(pairCreatedAt=0))
        self.assertFalse(p.age_known)
        why = memebot.entry_reasons(self.cfg, _pair(age_minutes=None, age_known=False))
        self.assertIn("sin fecha de creación", why)

    def test_age_under_20_minutes_rejected(self):
        why = memebot.entry_reasons(self.cfg, _pair(age_minutes=19.0))
        self.assertTrue(any(x.startswith("muy nuevo") for x in why), why)

    def test_age_at_least_20_minutes_passes_age_check(self):
        why = memebot.entry_reasons(self.cfg, _pair(age_minutes=20.0))
        self.assertFalse(any(x.startswith("muy nuevo") for x in why), why)
        self.assertNotIn("sin fecha de creación", why)
        why_ok = memebot.entry_reasons(self.cfg, _pair(age_minutes=21.0))
        self.assertFalse(any(x.startswith("muy nuevo") for x in why_ok), why_ok)

    def test_parsed_age_respects_20_minute_floor(self):
        now_ms = int(time.time() * 1000)
        young = memebot._parse_dexscreener_pair(
            _raw_pair(pairCreatedAt=now_ms - 10 * 60 * 1000))
        old = memebot._parse_dexscreener_pair(
            _raw_pair(pairCreatedAt=now_ms - 25 * 60 * 1000))
        self.assertTrue(any(x.startswith("muy nuevo")
                            for x in memebot.entry_reasons(self.cfg, young)))
        self.assertFalse(any(x.startswith("muy nuevo")
                             for x in memebot.entry_reasons(self.cfg, old)))

    def test_min_age_env_override(self):
        os.environ["MIN_AGE_MINUTES"] = "30"
        why = memebot.entry_reasons(self.cfg, _pair(age_minutes=25.0))
        self.assertTrue(any(x.startswith("muy nuevo") for x in why), why)

    def test_stable_chart_passes(self):
        p = _pair(price_usd=1.0, change_h6=8.0, change_h24=12.0)
        why = memebot.chart_stability_reasons(self.cfg, p, _stable_candles())
        self.assertEqual(why, [])
        dump = memebot.dump_change_reasons(self.cfg, p)
        self.assertEqual(dump, [])
        all_why = memebot.all_entry_reasons(
            self.cfg, p, check_onchain=False, candles=_stable_candles())
        self.assertEqual(all_why, [])

    def test_crashing_chart_rejected_by_drawdown(self):
        p = _pair(price_usd=1.0, change_h6=-5.0, change_h24=-8.0)
        why = memebot.chart_stability_reasons(self.cfg, p, _crash_candles())
        self.assertTrue(any(x.startswith("caída ") for x in why), why)
        all_why = memebot.all_entry_reasons(
            self.cfg, p, check_onchain=False, candles=_crash_candles())
        self.assertTrue(any("desde máximo" in x for x in all_why), all_why)

    def test_h6_dump_rejected_even_if_m5_h1_bounce(self):
        p = _pair(change_m5=4.0, change_h1=8.0, change_h6=-32.0, change_h24=-10.0)
        why = memebot.entry_reasons(self.cfg, p)
        self.assertTrue(any(x.startswith("h6 ") for x in why), why)

    def test_h24_dump_rejected(self):
        p = _pair(change_h6=-10.0, change_h24=-55.0)
        why = memebot.entry_reasons(self.cfg, p)
        self.assertTrue(any(x.startswith("h24 ") for x in why), why)

    def test_step_skips_crash_and_buys_stable(self):
        cfg = dict(self.cfg)
        mint_ok = "MintStable111111111111111111111111111111"
        mint_bad = "MintCrash1111111111111111111111111111111"
        stable = _pair(token=mint_ok, symbol="OK", price_usd=1.0,
                       change_h6=5.0, change_h24=9.0)
        crash = _pair(token=mint_bad, symbol="DUMP", price_usd=1.0,
                      change_m5=9.0, change_h1=30.0, change_h6=4.0, change_h24=6.0)

        class Feed:
            def __init__(self):
                self.pairs = {stable.token: stable, crash.token: crash}

            def candidate_tokens(self):
                return list(self.pairs)

            def best_pairs(self, mints):
                return {m: self.pairs[m] for m in mints if m in self.pairs}

            def candles(self, pair_address, since_ts, now, token=None):
                if token == mint_bad:
                    return _crash_candles()
                return _stable_candles()

        state = memebot.State(cash=200)
        trader = memebot.Trader(cfg, state, Feed())
        trader.write_summary = False
        trader.shadow_webhook = False
        with tempfile.TemporaryDirectory() as td:
            trades = os.path.join(td, "trades.csv")
            state_path = os.path.join(td, "state.json")
            with mock.patch.object(memebot, "TRADES_FILE", trades), \
                 mock.patch.object(memebot, "STATE_FILE", state_path), \
                 mock.patch.object(memebot, "onchain_reasons", return_value=[]), \
                 mock.patch.object(memebot, "honeypot_reasons", return_value=[]), \
                 mock.patch.dict(os.environ, {"GROKBOT_WEBHOOK_KEY": "",
                                              "X_JUDGE_BINDING": "false"}):
                trader.step(now=time.time())
        self.assertIn(mint_ok, state.positions)
        self.assertNotIn(mint_bad, state.positions)


class ExitLogicTests(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(memebot.DEFAULT_CONFIG)
        with open(os.path.join(HERE, "config.json")) as f:
            self.cfg.update(json.load(f))
        self.state = memebot.State(cash=200)
        self.trader = memebot.Trader(self.cfg, self.state, memebot.FakeFeed(n=1))

    def _pos(self, entry=1.0, peak=1.0):
        return memebot.Position(
            token="T", symbol="T", entry_price=entry, qty=20, cost_usd=20,
            opened_at=0, peak_price=peak, mkt_entry_price=entry,
        )

    def test_stop_loss_fills_at_stop(self):
        pos = self._pos()
        candles = [(1, 1.0, 1.0, 0.79, 0.81)]  # low through -20%, close only -19%
        px, reason, is_limit, peak = self.trader.check_orders(pos, candles)
        self.assertAlmostEqual(px, 0.80)
        self.assertIn("stop loss", reason)
        self.assertFalse(is_limit)

    def test_gap_open_fills_at_open(self):
        pos = self._pos()
        candles = [(1, 0.75, 0.76, 0.70, 0.72)]
        px, reason, _, _ = self.trader.check_orders(pos, candles)
        self.assertAlmostEqual(px, 0.75)
        self.assertIn("hueco", reason)

    def test_hard_stop_rug_candle_fills_at_close(self):
        # Vela tipo Santa: abre +1%, mínimo -68%, cierre -47%. El stop a -20%
        # no puede asumirse llenado al precio teórico.
        pos = self._pos()
        candles = [(1, 1.01, 1.02, 0.32, 0.53)]
        px, reason, _, _ = self.trader.check_orders(pos, candles)
        self.assertAlmostEqual(px, 0.53)
        self.assertIn("hueco", reason)

    def test_close_far_through_stop_fills_at_close(self):
        pos = self._pos(peak=1.25)  # trailing active: 1.25 * 0.90 = 1.125
        candles = [(1, 1.20, 1.21, 0.30, 0.32)]
        px, reason, _, _ = self.trader.check_orders(pos, candles)
        self.assertAlmostEqual(px, 0.32)
        self.assertIn("hueco", reason)

    def test_take_profit_limit(self):
        pos = self._pos()
        candles = [(1, 1.0, 1.26, 0.99, 1.10)]
        px, reason, is_limit, _ = self.trader.check_orders(pos, candles)
        self.assertAlmostEqual(px, 1.25)
        self.assertTrue(is_limit)
        self.assertIn("take profit", reason)

    def test_trailing_locks_more_than_old_wide_trail(self):
        # peak +20% → trail 10% => stop at 1.08, not 1.02 as with the old 15% trail
        pos = self._pos(peak=1.20)
        stop, kind, tp = self.trader._levels(pos, 1.20)
        self.assertEqual(kind, "trailing")
        self.assertAlmostEqual(stop, 1.08)
        self.assertAlmostEqual(tp, 1.25)

    def test_old_state_without_loss_cooldown_loads(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "state.json")
            with open(path, "w") as f:
                json.dump({"cash": 123.0, "positions": {}, "cooldown": {},
                           "realized_pnl": 0.0, "wins": 0, "losses": 0}, f)
            with mock.patch.object(memebot, "STATE_FILE", path):
                s = memebot.State.load(self.cfg)
            self.assertEqual(s.cash, 123.0)
            self.assertEqual(s.loss_cooldown, {})


class WebhookTests(unittest.TestCase):
    def setUp(self):
        memebot._WEBHOOK_THREADS.clear()
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        os.environ.pop("GROKBOT_WEBHOOK_KEY", None)
        os.environ.pop("GROKBOT_WEBHOOK_URL", None)

    def tearDown(self):
        self._env.stop()
        memebot.flush_webhooks(timeout=1)

    def test_missing_key_does_not_raise_and_buy_continues(self):
        cfg = dict(memebot.DEFAULT_CONFIG)
        state = memebot.State(cash=200)
        trader = memebot.Trader(cfg, state, feed=object())  # not FakeFeed → webhook on
        trader.shadow_webhook = True

        def boom(*a, **k):
            raise RuntimeError("network down")

        with tempfile.TemporaryDirectory() as td:
            trades = os.path.join(td, "trades.csv")
            with mock.patch.object(memebot, "TRADES_FILE", trades), \
                 mock.patch.object(memebot, "post_grokbot_webhook", boom):
                ok = trader.try_open(_pair(), time.time())
        self.assertTrue(ok)
        self.assertEqual(state.cash, 180.0)

    def test_http_error_is_swallowed(self):
        def boom(req, timeout=5):
            raise memebot.urllib.error.HTTPError(
                "http://x", 500, "err", hdrs=None, fp=io.BytesIO(b""))

        with mock.patch("urllib.request.urlopen", boom):
            ok, detail = memebot.post_grokbot_webhook({"event": "test", "source": "memebot"})
        self.assertFalse(ok)
        self.assertIn("500", detail)

    def test_buy_payload_shape_and_auth_header(self):
        captured = {}

        def capture(req, timeout=5):
            captured["url"] = req.full_url
            captured["headers"] = {k.lower(): v for k, v in req.headers.items()}
            captured["body"] = json.loads(req.data.decode())
            captured["timeout"] = timeout
            return _Resp(b"{}")

        os.environ["GROKBOT_WEBHOOK_KEY"] = "secret-key"
        p = _pair()
        payload = memebot.buy_webhook_payload(p, "tid-1", 1_700_000_000)
        expected = {
            "event", "source", "trade_id", "ts_utc", "mint", "symbol", "name",
            "entry_price", "liquidity_usd", "fdv_usd", "age_minutes",
            "buy_sell_ratio", "m5_pct", "h1_pct", "score", "dex_url",
        }
        self.assertEqual(set(payload), expected)
        with mock.patch("urllib.request.urlopen", capture):
            ok, _ = memebot.post_grokbot_webhook(payload, timeout=5)
        self.assertTrue(ok)
        self.assertEqual(captured["timeout"], 5)
        self.assertEqual(captured["headers"].get("authorization"), "Bearer secret-key")
        self.assertEqual(captured["body"]["event"], "buy")
        self.assertEqual(captured["body"]["source"], "memebot")

    def test_notify_is_non_blocking(self):
        started = threading.Event()
        release = threading.Event()

        def slow(payload, timeout=5):
            started.set()
            release.wait(2)
            return True, "ok"

        with mock.patch.object(memebot, "post_grokbot_webhook", slow):
            t0 = time.time()
            memebot.notify_buy_webhook({"event": "buy", "symbol": "X"})
            elapsed = time.time() - t0
            self.assertLess(elapsed, 0.3)
            self.assertTrue(started.wait(1))
            release.set()
            memebot.flush_webhooks(timeout=2)

    def test_test_webhook_cli_payload(self):
        captured = {}

        def capture(req, timeout=5):
            captured["body"] = json.loads(req.data.decode())
            return _Resp(b"{}")

        with mock.patch("urllib.request.urlopen", capture), \
             mock.patch.object(memebot, "load_dotenv", lambda path=None: None):
            rc = memebot.cmd_test_webhook()
        self.assertEqual(rc, 0)
        self.assertEqual(captured["body"], {"event": "test", "source": "memebot"})


class _CycleFeed:
    """Feed mínimo para Trader.step: no es FakeFeed, así que el juez puede activarse."""

    def __init__(self, pairs, fresh=None):
        self.pairs = {p.token: p for p in pairs}
        self.fresh = {p.token: p for p in (fresh or [])}
        self.best_pairs_calls = []

    def candidate_tokens(self):
        return list(self.pairs)

    def best_pairs(self, mints):
        self.best_pairs_calls.append(list(mints))
        src = self.fresh if len(self.best_pairs_calls) > 1 and self.fresh else self.pairs
        out = {}
        for m in mints:
            if m in src:
                out[m] = src[m]
            elif m in self.pairs:
                out[m] = self.pairs[m]
        return out

    def candles(self, pair_address, since_ts, now, token=None):
        return None


def _comment(login, body):
    return {"user": {"login": login}, "body": body}


def _verdict_json(request_id, mint, verdict, reason="ok", symbol="TEST"):
    return json.dumps({
        "request_id": request_id,
        "mint": mint,
        "symbol": symbol,
        "verdict": verdict,
        "reason": reason,
        "x_posts_found": 3,
        "ts_utc": "2026-12-22T09:50:00Z",
    })


class XJudgeParseTests(unittest.TestCase):
    def test_plain_json(self):
        body = _verdict_json("rid-1", "MintA", "approve")
        data = memebot.parse_x_judge_verdict(body)
        self.assertEqual(data["verdict"], "approve")
        self.assertEqual(data["request_id"], "rid-1")

    def test_fenced_markdown_json(self):
        inner = _verdict_json("rid-2", "MintB", "veto", reason="raid")
        body = "Veredicto del juez:\n```json\n" + inner + "\n```\n"
        data = memebot.parse_x_judge_verdict(body)
        self.assertEqual(data["verdict"], "veto")
        self.assertEqual(data["reason"], "raid")

    def test_untrusted_author_ignored(self):
        comments = [
            _comment("attacker", _verdict_json("rid-3", "MintC", "approve")),
            _comment("IIbanez", _verdict_json("other", "MintC", "approve")),
        ]
        found = memebot.find_trusted_x_judge_verdict(comments, "rid-3", "iibanez")
        self.assertIsNone(found)
        comments.append(_comment("iibanez", _verdict_json("rid-3", "MintC", "approve")))
        found = memebot.find_trusted_x_judge_verdict(comments, "rid-3", "iibanez")
        self.assertEqual(found["verdict"], "approve")


class XJudgeBindingEnabledTests(unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        os.environ.pop("GROKBOT_WEBHOOK_URL", None)
        os.environ.pop("GROKBOT_WEBHOOK_KEY", None)
        os.environ.pop("X_JUDGE_BINDING", None)

    def tearDown(self):
        self._env.stop()

    def test_enabled_when_only_webhook_key_is_set(self):
        os.environ["GROKBOT_WEBHOOK_KEY"] = "test-key"
        os.environ.pop("GROKBOT_WEBHOOK_URL", None)
        self.assertTrue(memebot.grokbot_webhook_url())
        self.assertTrue(memebot.x_judge_binding_enabled())

    def test_enabled_when_webhook_url_is_empty(self):
        os.environ["GROKBOT_WEBHOOK_KEY"] = "test-key"
        os.environ["GROKBOT_WEBHOOK_URL"] = ""
        self.assertEqual(memebot.grokbot_webhook_url(), memebot.DEFAULT_GROKBOT_WEBHOOK_URL)
        self.assertTrue(memebot.x_judge_binding_enabled())

    def test_disabled_when_webhook_key_is_missing(self):
        os.environ.pop("GROKBOT_WEBHOOK_KEY", None)
        os.environ["GROKBOT_WEBHOOK_URL"] = "https://example.test/webhook"
        self.assertFalse(memebot.x_judge_binding_enabled())


class XJudgeGateTests(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(memebot.DEFAULT_CONFIG)
        with open(os.path.join(HERE, "config.json")) as f:
            self.cfg.update(json.load(f))
        self._tmpdir = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self._tmpdir.name, "state.json")
        self.trades_path = os.path.join(self._tmpdir.name, "trades.csv")
        self._patches = [
            mock.patch.object(memebot, "STATE_FILE", self.state_path),
            mock.patch.object(memebot, "TRADES_FILE", self.trades_path),
            mock.patch.object(memebot, "onchain_reasons", return_value=[]),
            mock.patch.object(memebot, "honeypot_reasons", return_value=[]),
            mock.patch.object(memebot, "write_summary", lambda *a, **k: None),
            mock.patch.object(memebot.time, "sleep", lambda *_a, **_k: None),
        ]
        for p in self._patches:
            p.start()
        self._env = mock.patch.dict(os.environ, {
            "GROKBOT_WEBHOOK_URL": "https://example.test/webhook",
            "GROKBOT_WEBHOOK_KEY": "test-key",
            "GITHUB_TOKEN": "gh-token",
            "X_JUDGE_BINDING": "true",
            "X_JUDGE_TIMEOUT_SEC": "0",
            "X_JUDGE_POLL_SEC": "0.1",
            "X_JUDGE_MAX_PER_CYCLE": "2",
            "X_JUDGE_FAIL_OPEN": "false",
            "X_JUDGE_MAX_DRIFT_PCT": "15.0",
            "X_JUDGE_TRUSTED_AUTHOR": "iibanez",
            "X_JUDGE_ISSUE_NUMBER": "3",
            "X_JUDGE_REPO": "iibanez/memebot",
        }, clear=False)
        self._env.start()
        memebot._WEBHOOK_THREADS.clear()
        memebot._ONCHAIN_CACHE.clear()

    def tearDown(self):
        self._env.stop()
        for p in self._patches:
            p.stop()
        memebot.flush_webhooks(timeout=1)
        self._tmpdir.cleanup()

    def _trader(self, feed):
        state = memebot.State(cash=200)
        trader = memebot.Trader(self.cfg, state, feed)
        trader.write_summary = False
        trader.shadow_webhook = True
        return trader, state

    def _run_cycle(self, feed, comments_for_request=None, webhook_ok=True, webhook_payloads=None):
        trader, state = self._trader(feed)
        captured = webhook_payloads if webhook_payloads is not None else []

        def fake_post(payload, timeout=10):
            captured.append(payload)
            return webhook_ok, "ok" if webhook_ok else "HTTP 500"

        def fake_comments(repo, issue_number, since_iso, timeout=15):
            self.assertEqual(repo, "iibanez/memebot")
            self.assertEqual(int(issue_number), 3)
            self.assertTrue(since_iso)
            if comments_for_request is None:
                return []
            req_id = captured[-1]["request_id"] if captured else ""
            return comments_for_request(req_id)

        shadow_calls = []

        def fake_shadow(payload, timeout=5):
            shadow_calls.append(payload)

        with mock.patch.object(memebot, "post_grokbot_webhook_accepted", fake_post), \
             mock.patch.object(memebot, "github_issue_comments", fake_comments), \
             mock.patch.object(memebot, "notify_buy_webhook", fake_shadow):
            trader.step(now=time.time())
        return trader, state, captured, shadow_calls

    def test_approve_refetches_fresh_price_and_buys_without_shadow_webhook(self):
        mint = "MintApprove11111111111111111111111111111"
        original = _pair(token=mint, price_usd=1.0, volume_24h=123456)
        fresh = _pair(token=mint, price_usd=1.05, volume_24h=123456)
        feed = _CycleFeed([original], fresh=[fresh])

        def comments(req_id):
            return [_comment("iibanez", _verdict_json(req_id, mint, "approve", "clean x"))]

        trader, state, payloads, shadow = self._run_cycle(feed, comments)
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["event"], "pre_buy")
        self.assertEqual(payloads[0]["mint"], mint)
        self.assertEqual(payloads[0]["entry_price"], 1.0)
        self.assertEqual(payloads[0]["volume_24h"], 123456)
        self.assertEqual(payloads[0]["verdict_issue_number"], 3)
        self.assertIn(mint, state.positions)
        self.assertAlmostEqual(state.positions[mint]["mkt_entry_price"], 1.05)
        self.assertEqual(shadow, [])
        self.assertGreaterEqual(len(feed.best_pairs_calls), 2)
        self.assertEqual(feed.best_pairs_calls[-1], [mint])
        with open(self.trades_path) as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(list(rows[0].keys()),
                         ["time", "side", "symbol", "token", "price", "usd", "pnl_usd", "pnl_pct", "reason"])
        self.assertEqual(rows[0]["side"], "BUY")
        self.assertEqual(float(rows[0]["price"]), 1.05)

    def test_approve_skips_when_fresh_price_drifts_above_max(self):
        mint = "MintDrift1111111111111111111111111111111"
        original = _pair(token=mint, price_usd=1.0)
        pumped = _pair(token=mint, price_usd=1.20)  # +20% > 15%
        feed = _CycleFeed([original], fresh=[pumped])

        def comments(req_id):
            return [_comment("iibanez", "```json\n" + _verdict_json(req_id, mint, "approve") + "\n```")]

        trader, state, payloads, shadow = self._run_cycle(feed, comments)
        self.assertEqual(state.positions, {})
        self.assertEqual(state.cash, 200)
        self.assertIn(mint, state.judge_skip_until)
        remaining = state.judge_skip_until[mint] - time.time()
        self.assertGreater(remaining, 14 * 60)
        self.assertLessEqual(remaining, 15 * 60 + 5)
        self.assertFalse(os.path.exists(self.trades_path))
        self.assertEqual(shadow, [])

    def test_veto_skips_buy_and_applies_normal_cooldown(self):
        mint = "MintVeto11111111111111111111111111111111"
        feed = _CycleFeed([_pair(token=mint)])

        def comments(req_id):
            return [_comment("iibanez", _verdict_json(req_id, mint, "veto", "bundle on x"))]

        trader, state, payloads, shadow = self._run_cycle(feed, comments)
        self.assertEqual(state.positions, {})
        self.assertIn(mint, state.cooldown)
        self.assertNotIn(mint, state.judge_skip_until)
        self.assertGreater(time.time() - state.cooldown[mint], -1)
        self.assertLess(time.time() - state.cooldown[mint], 5)
        # cooldown normal (360 min): el mint no vuelve a ser candidato de inmediato
        elapsed = time.time() - state.cooldown[mint]
        self.assertLess(elapsed, self.cfg["cooldown_minutes"] * 60)
        self.assertEqual(len(payloads), 1)
        self.assertEqual(shadow, [])

    def test_untrusted_comment_is_ignored_and_times_out_fail_closed(self):
        mint = "MintUntrusted1111111111111111111111111111"
        feed = _CycleFeed([_pair(token=mint)])

        def comments(req_id):
            return [_comment("not-iibanez", _verdict_json(req_id, mint, "approve", "forged"))]

        trader, state, payloads, shadow = self._run_cycle(feed, comments)
        self.assertEqual(len(payloads), 1)
        self.assertEqual(state.positions, {})
        self.assertIn(mint, state.judge_skip_until)
        self.assertEqual(shadow, [])

    def test_timeout_fail_closed_by_default(self):
        mint = "MintTimeout111111111111111111111111111111"
        feed = _CycleFeed([_pair(token=mint)])
        trader, state, payloads, shadow = self._run_cycle(feed, comments_for_request=lambda req: [])
        self.assertEqual(state.positions, {})
        self.assertIn(mint, state.judge_skip_until)
        self.assertEqual(shadow, [])

    def test_timeout_fail_open_still_buys(self):
        os.environ["X_JUDGE_FAIL_OPEN"] = "true"
        mint = "MintFailOpen11111111111111111111111111111"
        original = _pair(token=mint, price_usd=1.0)
        feed = _CycleFeed([original])
        trader, state, payloads, shadow = self._run_cycle(feed, comments_for_request=lambda req: [])
        self.assertIn(mint, state.positions)
        self.assertEqual(len(shadow), 1)
        self.assertEqual(shadow[0]["event"], "buy")

    def test_webhook_failure_fail_closed(self):
        mint = "MintHookFail11111111111111111111111111111"
        feed = _CycleFeed([_pair(token=mint)])
        trader, state, payloads, shadow = self._run_cycle(
            feed, comments_for_request=lambda req: [], webhook_ok=False)
        self.assertEqual(state.positions, {})
        self.assertIn(mint, state.judge_skip_until)

    def test_per_cycle_evaluation_cap(self):
        pairs = [
            _pair(token="MintCapA111111111111111111111111111111", symbol="AAA",
                  change_m5=9.0, change_h1=30.0),
            _pair(token="MintCapB111111111111111111111111111111", symbol="BBB",
                  change_m5=8.0, change_h1=25.0),
            _pair(token="MintCapC111111111111111111111111111111", symbol="CCC",
                  change_m5=7.0, change_h1=20.0),
        ]
        feed = _CycleFeed(pairs, fresh=pairs)

        def comments(req_id):
            mint = req_id.split("-", 1)[1]
            full = next(p.token for p in pairs if p.token.startswith(mint) or p.token[:8] == mint)
            return [_comment("iibanez", _verdict_json(req_id, full, "approve"))]

        trader, state, payloads, shadow = self._run_cycle(feed, comments)
        self.assertEqual(len(payloads), 2)
        self.assertEqual(len(state.positions), 2)
        self.assertNotIn(pairs[2].token, state.positions)
        self.assertEqual(shadow, [])

    def test_github_poll_headers_and_since_query(self):
        captured = {}

        def capture(req, timeout=15):
            captured["url"] = req.full_url
            captured["headers"] = {k.lower(): v for k, v in req.headers.items()}
            return _Resp(b"[]")

        with mock.patch("urllib.request.urlopen", capture):
            comments = memebot.github_issue_comments(
                "iibanez/memebot", 3, "2026-12-22T09:00:00Z")
        self.assertEqual(comments, [])
        self.assertIn("/repos/iibanez/memebot/issues/3/comments?", captured["url"])
        self.assertIn("since=2026-12-22T09%3A00%3A00Z", captured["url"])
        self.assertIn("per_page=100", captured["url"])
        self.assertEqual(captured["headers"].get("authorization"), "Bearer gh-token")
        self.assertEqual(captured["headers"].get("accept"), "application/vnd.github+json")
        self.assertEqual(captured["headers"].get("user-agent"), "memebot")

    def test_binding_disabled_without_webhook_env_keeps_shadow_buy(self):
        os.environ.pop("GROKBOT_WEBHOOK_URL", None)
        os.environ.pop("GROKBOT_WEBHOOK_KEY", None)
        mint = "MintNoBind1111111111111111111111111111111"
        feed = _CycleFeed([_pair(token=mint)])
        trader, state = self._trader(feed)
        shadow = []
        with mock.patch.object(memebot, "consult_x_judge", side_effect=AssertionError("no judge")), \
             mock.patch.object(memebot, "notify_buy_webhook", lambda payload, timeout=5: shadow.append(payload)):
            trader.step(now=time.time())
        self.assertIn(mint, state.positions)
        self.assertEqual(len(shadow), 1)


def _mint_rpc(decimals=6, extensions=None, owner=None):
    owner = owner or memebot.TOKEN_PROGRAM

    def rpc(url, body):
        req = json.loads(body)
        if req["method"] == "getAccountInfo":
            info = {
                "mintAuthority": None, "freezeAuthority": None,
                "supply": "1000000000", "decimals": decimals,
            }
            if extensions is not None:
                info["extensions"] = extensions
            program = "spl-token-2022" if owner == memebot.TOKEN_2022_PROGRAM else "spl-token"
            return {"result": {"value": {
                "owner": owner,
                "data": {"program": program, "parsed": {"info": info}},
            }}}
        return {"result": {"value": []}}

    return rpc


class LiquidityMcapTests(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(memebot.DEFAULT_CONFIG)
        with open(os.path.join(HERE, "config.json")) as f:
            self.cfg.update(json.load(f))

    def test_default_min_liquidity_to_mcap_is_5_pct(self):
        self.assertEqual(memebot.DEFAULT_CONFIG["min_liquidity_to_mcap_pct"], 5.0)
        self.assertEqual(self.cfg["min_liquidity_to_mcap_pct"], 5.0)

    def test_liquidity_below_5_pct_of_mcap_rejected(self):
        # 50k liq / 2M fdv = 2.5%
        why = memebot.entry_reasons(self.cfg, _pair(liquidity_usd=50000, fdv_usd=2_000_000))
        self.assertTrue(any(x.startswith("liq/mcap ") for x in why), why)

    def test_liquidity_at_least_5_pct_of_mcap_passes(self):
        # 50k / 200k = 25%
        why = memebot.entry_reasons(self.cfg, _pair(liquidity_usd=50000, fdv_usd=200000))
        self.assertFalse(any(x.startswith("liq/mcap ") for x in why), why)
        self.assertNotIn("sin market cap", why)
        # exactamente 5%
        why_eq = memebot.entry_reasons(self.cfg, _pair(liquidity_usd=50000, fdv_usd=1_000_000))
        self.assertFalse(any(x.startswith("liq/mcap ") for x in why_eq), why_eq)

    def test_missing_or_zero_mcap_fails_closed(self):
        why_zero = memebot.entry_reasons(self.cfg, _pair(fdv_usd=0))
        self.assertIn("sin market cap", why_zero)
        raw = _raw_pair()
        raw.pop("fdv", None)
        raw.pop("marketCap", None)
        p = memebot._parse_dexscreener_pair(raw)
        self.assertEqual(p.fdv_usd, 0)
        why_missing = memebot.entry_reasons(self.cfg, p)
        self.assertIn("sin market cap", why_missing)

    def test_parser_falls_back_to_market_cap(self):
        raw = _raw_pair()
        raw.pop("fdv", None)
        raw["marketCap"] = 250000
        p = memebot._parse_dexscreener_pair(raw)
        self.assertEqual(p.fdv_usd, 250000)
        why = memebot.liquidity_mcap_reasons(self.cfg, p)
        self.assertEqual(why, [])


class HoneypotSellabilityTests(unittest.TestCase):
    def setUp(self):
        memebot._ONCHAIN_CACHE.clear()
        memebot._HONEYPOT_CACHE.clear()
        memebot._SOL_USD_CACHE.update(ts=0.0, price=None)
        memebot._JUPITER_LAST_TS = 0.0
        self.cfg = dict(memebot.DEFAULT_CONFIG)
        with open(os.path.join(HERE, "config.json")) as f:
            self.cfg.update(json.load(f))
        self.cfg["jupiter_min_interval_seconds"] = 0
        self.cfg["onchain_retries"] = 0
        self._sleep = mock.patch.object(memebot.time, "sleep", lambda *_a, **_k: None)
        self._sleep.start()

    def tearDown(self):
        self._sleep.stop()

    def test_defaults(self):
        self.assertTrue(memebot.DEFAULT_CONFIG["honeypot_check_enabled"])
        self.assertTrue(memebot.DEFAULT_CONFIG["onchain_fail_closed"])
        self.assertEqual(memebot.DEFAULT_CONFIG["max_sell_price_impact_pct"], 10.0)
        self.assertEqual(memebot.DEFAULT_CONFIG["min_sell_quote_pct"], 85.0)
        self.assertEqual(self.cfg["jupiter_quote_url"], "https://api.jup.ag/swap/v2/order")

    def test_healthy_sell_quote_passes(self):
        p = _pair(price_usd=1.0)
        routes = {
            "api.mainnet-beta.solana.com": _mint_rpc(),
            "solana-rpc.publicnode.com": _mint_rpc(),
            "api.jup.ag/swap/v2/order": {
                "outAmount": "329000000",
                "outUsdValue": 19.6,
                "inUsdValue": 20.0,
                "priceImpactPct": "-0.012",
            },
        }
        with mock.patch("urllib.request.urlopen", FakeHTTP(routes)):
            why = memebot.honeypot_reasons(self.cfg, p)
        self.assertEqual(why, [])

    def test_no_route_rejected(self):
        p = _pair()

        def no_route(url, body):
            raise memebot.urllib.error.HTTPError(
                url, 400, "bad", hdrs=None,
                fp=io.BytesIO(b'{"error":"Could not find any route"}'))

        routes = {
            "api.mainnet-beta.solana.com": _mint_rpc(),
            "solana-rpc.publicnode.com": _mint_rpc(),
            "api.jup.ag/swap/v2/order": no_route,
        }
        with mock.patch("urllib.request.urlopen", FakeHTTP(routes)):
            why = memebot.honeypot_reasons(self.cfg, p)
        self.assertIn("honeypot sin ruta de venta", why)

    def test_high_sell_price_impact_rejected(self):
        p = _pair()
        routes = {
            "api.mainnet-beta.solana.com": _mint_rpc(),
            "solana-rpc.publicnode.com": _mint_rpc(),
            "api.jup.ag/swap/v2/order": {
                "outAmount": "1000",
                "outUsdValue": 19.0,
                "priceImpactPct": "0.18",
            },
        }
        with mock.patch("urllib.request.urlopen", FakeHTTP(routes)):
            why = memebot.honeypot_reasons(self.cfg, p)
        self.assertTrue(any(x.startswith("impacto venta ") for x in why), why)

    def test_quoted_out_below_85_pct_rejected(self):
        p = _pair()
        routes = {
            "api.mainnet-beta.solana.com": _mint_rpc(),
            "solana-rpc.publicnode.com": _mint_rpc(),
            "api.jup.ag/swap/v2/order": {
                "outAmount": "1000",
                "outUsdValue": 12.0,  # 60% de $20
                "priceImpactPct": "0.01",
            },
        }
        with mock.patch("urllib.request.urlopen", FakeHTTP(routes)):
            why = memebot.honeypot_reasons(self.cfg, p)
        self.assertTrue(any(x.startswith("venta cotiza ") for x in why), why)

    def test_quote_timeout_fail_closed(self):
        p = _pair()

        def boom(url, body):
            raise TimeoutError("jupiter down")

        routes = {
            "api.mainnet-beta.solana.com": _mint_rpc(),
            "solana-rpc.publicnode.com": _mint_rpc(),
            "api.jup.ag/swap/v2/order": boom,
        }
        with mock.patch("urllib.request.urlopen", FakeHTTP(routes)):
            why = memebot.honeypot_reasons(self.cfg, p)
        self.assertTrue(any("honeypot quote falló" in x for x in why), why)

    def test_quote_timeout_fail_open_when_disabled(self):
        p = _pair()
        self.cfg["onchain_fail_closed"] = False

        def boom(url, body):
            raise TimeoutError("jupiter down")

        routes = {
            "api.mainnet-beta.solana.com": _mint_rpc(),
            "solana-rpc.publicnode.com": _mint_rpc(),
            "api.jup.ag/swap/v2/order": boom,
        }
        with mock.patch("urllib.request.urlopen", FakeHTTP(routes)):
            why = memebot.honeypot_reasons(self.cfg, p)
        self.assertEqual(why, [])

    def test_disabled_skips_jupiter(self):
        self.cfg["honeypot_check_enabled"] = False
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("no network")):
            why = memebot.honeypot_reasons(self.cfg, _pair())
        self.assertEqual(why, [])

    def test_step_skips_honeypot_and_low_liq_mcap(self):
        cfg = dict(self.cfg)
        mint_ok = "MintSell11111111111111111111111111111111"
        mint_hp = "MintHoney1111111111111111111111111111111"
        mint_thin = "MintThin11111111111111111111111111111111"
        ok = _pair(token=mint_ok, symbol="OK", liquidity_usd=50000, fdv_usd=200000)
        honey = _pair(token=mint_hp, symbol="POT", liquidity_usd=50000, fdv_usd=200000)
        thin = _pair(token=mint_thin, symbol="THIN", liquidity_usd=50000, fdv_usd=2_000_000)

        class Feed:
            def __init__(self):
                self.pairs = {ok.token: ok, honey.token: honey, thin.token: thin}

            def candidate_tokens(self):
                return list(self.pairs)

            def best_pairs(self, mints):
                return {m: self.pairs[m] for m in mints if m in self.pairs}

            def candles(self, pair_address, since_ts, now, token=None):
                return _stable_candles()

        def fake_honey(cfg, p, mint_info=None):
            if p.token == mint_hp:
                return ["honeypot sin ruta de venta"]
            return []

        state = memebot.State(cash=200)
        trader = memebot.Trader(cfg, state, Feed())
        trader.write_summary = False
        trader.shadow_webhook = False
        with tempfile.TemporaryDirectory() as td:
            trades = os.path.join(td, "trades.csv")
            state_path = os.path.join(td, "state.json")
            with mock.patch.object(memebot, "TRADES_FILE", trades), \
                 mock.patch.object(memebot, "STATE_FILE", state_path), \
                 mock.patch.object(memebot, "onchain_reasons", return_value=[]), \
                 mock.patch.object(memebot, "honeypot_reasons", fake_honey), \
                 mock.patch.dict(os.environ, {"GROKBOT_WEBHOOK_KEY": "",
                                              "X_JUDGE_BINDING": "false"}):
                trader.step(now=time.time())
        self.assertIn(mint_ok, state.positions)
        self.assertNotIn(mint_hp, state.positions)
        self.assertNotIn(mint_thin, state.positions)


class ScanOutputTests(unittest.TestCase):
    def test_scan_surfaces_onchain_reason(self):
        cfg = dict(memebot.DEFAULT_CONFIG)
        p = _pair()

        class Feed:
            def candidate_tokens(self):
                return [p.token]

            def best_pairs(self, mints):
                return {p.token: p}

            def candles(self, pair_address, since_ts, now, token=None):
                return None

        buf = io.StringIO()
        with mock.patch.object(memebot, "DexScreener", Feed), \
             mock.patch.object(memebot, "onchain_reasons", return_value=["mint authority activa"]), \
             mock.patch("sys.stdout", buf):
            memebot.cmd_scan(cfg)
        out = buf.getvalue()
        self.assertIn("mint authority activa", out)
        self.assertNotIn("COMPRA", out.splitlines()[-1])


if __name__ == "__main__":
    unittest.main()
