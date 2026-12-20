#!/usr/bin/env python3
"""Pruebas unitarias y de humo. No tocan state.json ni trades.csv reales."""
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

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class EntryAndOnchainTests(unittest.TestCase):
    def setUp(self):
        memebot._ONCHAIN_CACHE.clear()
        self.cfg = dict(memebot.DEFAULT_CONFIG)
        with open(os.path.join(HERE, "config.json")) as f:
            self.cfg.update(json.load(f))

    def test_market_filters_still_reject_low_liquidity(self):
        why = memebot.entry_reasons(self.cfg, _pair(liquidity_usd=1000))
        self.assertTrue(any(x.startswith("liq ") for x in why))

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

    def test_api_timeout_does_not_reject(self):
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


class ScanOutputTests(unittest.TestCase):
    def test_scan_surfaces_onchain_reason(self):
        cfg = dict(memebot.DEFAULT_CONFIG)
        p = _pair()

        class Feed:
            def candidate_tokens(self):
                return [p.token]

            def best_pairs(self, mints):
                return {p.token: p}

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
