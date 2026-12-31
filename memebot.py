#!/usr/bin/env python3
"""
memebot — paper trading de memecoins en Solana.

Usa precios reales de DexScreener (con GeckoTerminal como respaldo para
tokens en tendencia) pero dinero FICTICIO. Nunca firma ni envía transacciones.

Uso:
  python3 memebot.py run            # bucle continuo (Ctrl+C para parar)
  python3 memebot.py run --once     # un solo ciclo de escaneo + gestión
  python3 memebot.py scan           # solo muestra candidatos, no opera
  python3 memebot.py report         # estado de la cartera y estadísticas
  python3 memebot.py reset          # reinicia la cartera
  python3 memebot.py demo           # simulación offline con datos sintéticos
  python3 memebot.py test-webhook   # envía un evento de prueba al webhook sombra
"""
import argparse
import csv
import json
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, asdict, field
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "state.json")
TRADES_FILE = os.path.join(HERE, "trades.csv")
CONFIG_FILE = os.path.join(HERE, "config.json")
ENV_FILE = os.path.join(HERE, ".env")

DEFAULT_GROKBOT_WEBHOOK_URL = (
    "https://api2.cursor.sh/automations/webhook/b02f3f7b-6918-5aa2-b85f-04b8d31df456"
)
RUGCHECK_SUMMARY = "https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary"
RUGCHECK_REPORT = "https://api.rugcheck.xyz/v1/tokens/{mint}/report"
# Quote gratis sin API key (lite-api.jup.ag quedó deprecado). Keyless ≈ 0.5 RPS.
JUPITER_QUOTE_URL = "https://api.jup.ag/swap/v2/order"
SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SOL_DECIMALS = 9
USDC_DECIMALS = 6
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
TOKEN_2022_REJECT_EXTENSIONS = {
    "transferFeeConfig": "token-2022 transfer fee",
    "transferHook": "token-2022 transfer hook",
    "permanentDelegate": "token-2022 permanent delegate",
}
BURN_ADDRESSES = {
    "11111111111111111111111111111111",
    "1nc1nerator11111111111111111111111111111111",
}

DEFAULT_CONFIG = {
    "starting_cash_usd": 200.0,
    "position_size_usd": 20.0,      # cuánto "compra" por operación
    "max_open_positions": 5,
    "loop_seconds": 60,

    # --- filtros de entrada (anti-basura / anti-rug básicos) ---
    "min_liquidity_usd": 25000,
    "max_fdv_usd": 20_000_000,
    "min_liquidity_to_mcap_pct": 5.0,  # liquidez DexScreener / fdv (o marketCap)
    "min_age_minutes": 20,          # no entrar al lanzamiento; esperar ≥20 min de vida
    "max_age_hours": 72,
    "min_volume_h1_usd": 20000,
    "min_txns_h1": 150,
    "min_buy_sell_ratio_h1": 1.15,  # más compras que ventas en la última hora
    "min_change_m5_pct": 2.0,       # momentum de corto plazo
    "min_change_h1_pct": 5.0,
    "max_change_h1_pct": 150.0,     # no comprar velas ya verticales
    # Anti-crash: DexScreener h6/h24 + drawdown de velas 1m (GeckoTerminal).
    # Un rebote de 5m/1h no basta si el gráfico ya se desplomó.
    "chart_stability_enabled": True,
    "chart_lookback_minutes": 60,   # ventana de velas para el máximo reciente
    "max_drawdown_from_high_pct": 20.0,  # rechaza si el precio está ≥20% bajo el máximo
    "max_dump_h6_pct": -25.0,       # rechaza si h6 ≤ −25%
    "max_dump_h24_pct": -40.0,      # rechaza si h24 ≤ −40%
    "cooldown_minutes": 360,        # no recomprar un token recién cerrado
    "cooldown_loss_minutes": 720,   # tras un stop / pérdida, esperar más

    # --- filtros on-chain / RugCheck (fail-closed si la API no responde) ---
    "onchain_checks_enabled": True,
    "onchain_fail_closed": True,    # si no se puede comprobar, no comprar
    "onchain_timeout_seconds": 4,
    "onchain_retries": 1,           # un reintento ante timeout / 429 / 5xx
    "reject_mint_authority": True,
    "reject_freeze_authority": True,
    "reject_token2022_hooks": True,  # transfer fee, transfer hook, permanent delegate
    "max_single_holder_pct": 25.0,  # excluye LP, AMM, lockers y burn
    "max_top10_holder_pct": 60.0,
    "max_rugcheck_score": 40,       # score_normalised 0-100; >40 ≈ Danger
    "reject_rugged": True,
    "reject_rugcheck_danger": True,
    "rugcheck_ignore_risks": ["Low Liquidity"],  # ya filtramos liquidez en DexScreener
    "solana_rpc_urls": [
        "https://api.mainnet-beta.solana.com",
        "https://solana-rpc.publicnode.com",
    ],

    # --- honeypot / vendibilidad (quote de venta Jupiter, sin firmar nada) ---
    "honeypot_check_enabled": True,
    "honeypot_timeout_seconds": 4,
    "max_sell_price_impact_pct": 10.0,  # impacto de precio de la venta
    "min_sell_quote_pct": 85.0,        # USD cotizados al vender / tamaño de posición
    "jupiter_quote_url": JUPITER_QUOTE_URL,
    "jupiter_min_interval_seconds": 2.1,  # keyless ≈ 0.5 RPS

    # --- salidas ---
    "take_profit_pct": 25.0,
    "stop_loss_pct": -20.0,
    "trailing_stop_pct": 10.0,      # se activa al superar trailing_activate_pct
    "trailing_activate_pct": 18.0,
    "stop_gap_close_pct": 8.0,      # si el cierre atraviesa el stop de más, fill al cierre
    "max_hold_minutes": 240,
    "min_liquidity_exit_usd": 10000,  # si la liquidez se desploma, salir

    # --- costes simulados ---
    "fee_pct": 0.5,                 # comisión DEX + priority fee aprox., por lado
    "base_slippage_pct": 0.5,       # deslizamiento mínimo por lado
}


# ----------------------------------------------------------------------------
# Datos
# ----------------------------------------------------------------------------
UA = {"User-Agent": "memebot-paper/1.0", "Accept": "application/json"}
_WEBHOOK_THREADS = []
_ONCHAIN_CACHE = {}
_HONEYPOT_CACHE = {}
_JUPITER_LAST_TS = 0.0
_SOL_USD_CACHE = {"ts": 0.0, "price": None}


def load_dotenv(path=None):
    """Carga KEY=VALUE desde .env sin pisar variables ya definidas."""
    path = path or ENV_FILE
    if not os.path.exists(path):
        return
    try:
        with open(path) as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key, val = key.strip(), val.strip().strip('"').strip("'")
                if key:
                    os.environ.setdefault(key, val)
    except OSError as e:
        log(f"aviso: no se pudo leer .env: {e}")


def http_json(url, timeout=15, data=None, headers=None):
    hdrs = dict(UA)
    if headers:
        hdrs.update(headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def http_json_or_none(url, timeout=4, data=None, headers=None):
    try:
        return http_json(url, timeout=timeout, data=data, headers=headers)
    except Exception:
        return None


def _retryable_http_error(exc):
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, urllib.error.HTTPError):
        return int(getattr(exc, "code", 0) or 0) in (408, 425, 429, 500, 502, 503, 504)
    if isinstance(exc, urllib.error.URLError):
        return True
    return False


def http_json_retry(url, timeout=4, data=None, headers=None, retries=1):
    """GET/POST JSON. Reintenta una vez ante timeout, 429 o 5xx. None si falla."""
    attempts = max(0, int(retries)) + 1
    last_err = None
    for i in range(attempts):
        try:
            return http_json(url, timeout=timeout, data=data, headers=headers)
        except Exception as e:
            last_err = e
            if i + 1 >= attempts or not _retryable_http_error(e):
                break
            time.sleep(0.35)
    return None


def http_json_capture(url, timeout=4, data=None, headers=None):
    """Como http_json, pero devuelve (payload|None, error_str|None, http_status|None)."""
    hdrs = dict(UA)
    if headers:
        hdrs.update(headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status = int(getattr(r, "status", 200) or 200)
            raw = r.read().decode()
            if not raw:
                return None, "respuesta vacía", status
            try:
                return json.loads(raw), None, status
            except (TypeError, ValueError, json.JSONDecodeError):
                return None, "JSON inválido", status
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode()[:300]
        except Exception:
            detail = ""
        msg = f"HTTP {e.code}"
        if detail:
            try:
                parsed = json.loads(detail)
                err = parsed.get("error") or parsed.get("errorMessage") or parsed.get("message")
                if err:
                    msg = f"HTTP {e.code}: {err}"
            except Exception:
                msg = f"HTTP {e.code}: {detail[:120]}"
        return None, msg, int(e.code)
    except Exception as e:
        return None, str(e), None


def _optional_pct(value):
    """Convierte un % de DexScreener; None si el campo no viene."""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass
class Pair:
    token: str          # mint del token base
    symbol: str
    pair_address: str
    price_usd: float
    liquidity_usd: float
    fdv_usd: float
    age_minutes: float
    volume_h1: float
    buys_h1: int
    sells_h1: int
    change_m5: float
    change_h1: float
    url: str = ""
    name: str = ""
    volume_24h: float = 0.0
    change_h6: float = None
    change_h24: float = None
    age_known: bool = True


def _parse_dexscreener_pair(p):
    try:
        if p.get("chainId") != "solana":
            return None
        created = p.get("pairCreatedAt")
        # Fail-closed: sin pairCreatedAt no inventamos una edad "vieja".
        if created:
            age = (time.time() * 1000 - float(created)) / 60000
            age_known = True
        else:
            age = None
            age_known = False
        tx = (p.get("txns") or {}).get("h1") or {}
        pc = p.get("priceChange") or {}
        base = p["baseToken"]
        return Pair(
            token=base["address"],
            symbol=base.get("symbol", "?"),
            pair_address=p["pairAddress"],
            price_usd=float(p.get("priceUsd") or 0),
            liquidity_usd=float((p.get("liquidity") or {}).get("usd") or 0),
            fdv_usd=float(p.get("fdv") or p.get("marketCap") or 0),
            age_minutes=age,
            volume_h1=float((p.get("volume") or {}).get("h1") or 0),
            buys_h1=int(tx.get("buys") or 0),
            sells_h1=int(tx.get("sells") or 0),
            change_m5=float(pc.get("m5") or 0),
            change_h1=float(pc.get("h1") or 0),
            url=p.get("url", ""),
            name=base.get("name") or "",
            volume_24h=float((p.get("volume") or {}).get("h24") or 0),
            change_h6=_optional_pct(pc.get("h6")),
            change_h24=_optional_pct(pc.get("h24")),
            age_known=age_known,
        )
    except (KeyError, TypeError, ValueError):
        return None


class DexScreener:
    BASE = "https://api.dexscreener.com"

    def candidate_tokens(self):
        """Mints de Solana con actividad reciente (perfiles nuevos + boosts)."""
        mints = []
        for path in ("/token-profiles/latest/v1",
                     "/token-boosts/latest/v1",
                     "/token-boosts/top/v1"):
            try:
                for item in http_json(self.BASE + path):
                    if item.get("chainId") == "solana":
                        mints.append(item["tokenAddress"])
            except Exception as e:
                log(f"aviso: DexScreener {path} falló: {e}")
        # respaldo: pools en tendencia de GeckoTerminal
        try:
            gt = http_json("https://api.geckoterminal.com/api/v2/networks/solana/trending_pools?page=1")
            for pool in gt.get("data", []):
                base = pool["relationships"]["base_token"]["data"]["id"]  # "solana_<mint>"
                mints.append(base.split("_", 1)[1])
        except Exception as e:
            log(f"aviso: GeckoTerminal falló: {e}")
        return list(dict.fromkeys(mints))  # sin duplicados, en orden

    def best_pairs(self, mints):
        """Devuelve {mint: Pair} con el par de mayor liquidez de cada token."""
        out = {}
        for i in range(0, len(mints), 30):  # el endpoint acepta hasta 30
            chunk = ",".join(mints[i:i + 30])
            try:
                pairs = http_json(f"{self.BASE}/tokens/v1/solana/{chunk}")
            except Exception as e:
                log(f"aviso: DexScreener tokens falló: {e}")
                continue
            for raw in pairs:
                p = _parse_dexscreener_pair(raw)
                if p and (p.token not in out or p.liquidity_usd > out[p.token].liquidity_usd):
                    out[p.token] = p
        return out

    def candles(self, pair_address, since_ts, now, token=None):
        """Velas de 1 minuto (ts, o, h, l, c) del token `token`, de la más vieja a la
        más nueva, que empiezan después de since_ts. None si no hay datos.

        Se pide el precio por la dirección del token, no por "base": GeckoTerminal
        y DexScreener no siempre ordenan igual el par (ej. ETHCH/WETH, donde
        GeckoTerminal toma WETH como base y devolvía el precio de WETH)."""
        if not pair_address:
            return None
        n = min(1000, int((now - since_ts) / 60) + 3)
        url = (f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pair_address}"
               f"/ohlcv/minute?aggregate=1&limit={n}&currency=usd&token={token or 'base'}")
        try:
            data = http_json(url)
            if token:
                base = (((data.get("meta") or {}).get("base") or {}).get("address"))
                quote = (((data.get("meta") or {}).get("quote") or {}).get("address"))
                if token not in (base, quote):
                    log(f"aviso: velas de {pair_address[:8]} no corresponden al token; se ignoran")
                    return None
            rows = data["data"]["attributes"]["ohlcv_list"]
        except Exception as e:
            log(f"aviso: velas de {pair_address[:8]} fallaron: {e}")
            return None
        start = (int(since_ts) // 60 + 1) * 60   # primera vela completa tras la revisión anterior
        return sorted((r[0], r[1], r[2], r[3], r[4]) for r in rows if r[0] >= start)


# ----------------------------------------------------------------------------
# Filtros on-chain / RugCheck (stdlib, timeout corto, fail-closed si no hay dato)
# ----------------------------------------------------------------------------
def _rpc_call(cfg, method, params):
    timeout = cfg.get("onchain_timeout_seconds", 4)
    retries = int(cfg.get("onchain_retries", 1))
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    urls = cfg.get("solana_rpc_urls") or DEFAULT_CONFIG["solana_rpc_urls"]
    for attempt in range(max(0, retries) + 1):
        for url in urls:
            data = http_json_or_none(url, timeout=timeout, data=payload)
            if data and "result" in data:
                return data["result"]
        if attempt < retries:
            time.sleep(0.35)
    return None


def fetch_mint_authorities(cfg, mint):
    """Devuelve autoridades, supply, decimals, owner y extensiones Token-2022.

    None si no hay dato. `extensions` es la lista parsed de getAccountInfo.
    """
    result = _rpc_call(cfg, "getAccountInfo", [mint, {"encoding": "jsonParsed"}])
    try:
        value = result["value"]
        parsed = value["data"]["parsed"]
        info = parsed["info"]
        extensions = info.get("extensions") or []
        if not isinstance(extensions, list):
            extensions = []
        return {
            "mintAuthority": info.get("mintAuthority"),
            "freezeAuthority": info.get("freezeAuthority"),
            "supply": float(info.get("supply") or 0),
            "decimals": int(info.get("decimals") or 0),
            "owner": value.get("owner") or "",
            "program": parsed.get("program") or "",
            "extensions": extensions,
        }
    except (TypeError, KeyError, ValueError):
        return None


def token2022_reasons(cfg, mint_info):
    """Rechaza Token-2022 con transfer fee, transfer hook o permanent delegate."""
    if not cfg.get("reject_token2022_hooks", True):
        return []
    if not mint_info:
        return []
    owner = mint_info.get("owner") or ""
    program = (mint_info.get("program") or "").lower()
    is_2022 = owner == TOKEN_2022_PROGRAM or program in ("spl-token-2022", "token-2022")
    if not is_2022:
        return []
    reasons = []
    for ext in mint_info.get("extensions") or []:
        if not isinstance(ext, dict):
            continue
        name = ext.get("extension") or ext.get("type") or ""
        label = TOKEN_2022_REJECT_EXTENSIONS.get(name)
        if label:
            reasons.append(label)
    return reasons


def _collect_addresses(obj, out):
    if isinstance(obj, str) and 32 <= len(obj) <= 44:
        out.add(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect_addresses(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _collect_addresses(v, out)


def _excluded_holder_addresses(pair_address, report):
    excl = set(BURN_ADDRESSES)
    if pair_address:
        excl.add(pair_address)
    if not report:
        return excl
    known = report.get("knownAccounts") or {}
    if isinstance(known, dict):
        for addr, meta in known.items():
            kind = (meta or {}).get("type", "") if isinstance(meta, dict) else ""
            if kind in ("AMM", "LOCKER", "DEX"):
                excl.add(addr)
    _collect_addresses(report.get("markets") or [], excl)
    _collect_addresses(report.get("lockers") or {}, excl)
    return excl


def _concentration_reasons(cfg, holders, exclude):
    cleaned = []
    for h in holders or []:
        addr = h.get("address") or ""
        owner = h.get("owner") or ""
        if addr in exclude or owner in exclude or addr in BURN_ADDRESSES or owner in BURN_ADDRESSES:
            continue
        pct = h.get("pct")
        if pct is None:
            continue
        cleaned.append(float(pct))
    if not cleaned:
        return []
    reasons = []
    top1 = cleaned[0]
    top10 = sum(cleaned[:10])
    if top1 > cfg.get("max_single_holder_pct", 25.0):
        reasons.append(f"holder {top1:.1f}%")
    if top10 > cfg.get("max_top10_holder_pct", 60.0):
        reasons.append(f"top10 {top10:.1f}%")
    return reasons


def fetch_rpc_holders(cfg, mint, supply):
    """Top holders vía getTokenLargestAccounts + owners. None si no se puede excluir LP."""
    if not supply:
        return None
    largest = _rpc_call(cfg, "getTokenLargestAccounts", [mint])
    try:
        accounts = largest["value"]
    except (TypeError, KeyError):
        return None
    if not isinstance(accounts, list) or not accounts:
        return None
    addrs = [a.get("address") for a in accounts[:20] if a.get("address")]
    owners = {}
    if addrs:
        parsed = _rpc_call(cfg, "getMultipleAccounts", [addrs, {"encoding": "jsonParsed"}])
        try:
            for addr, acc in zip(addrs, parsed["value"]):
                info = (((acc or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
                owners[addr] = info.get("owner") or ""
        except (TypeError, KeyError):
            return None
    holders = []
    identified_owner = False
    for acc in accounts[:20]:
        addr = acc.get("address") or ""
        try:
            amount = float(acc.get("amount") or 0)
        except (TypeError, ValueError):
            amount = 0.0
        owner = owners.get(addr, "")
        if owner:
            identified_owner = True
        holders.append({
            "address": addr,
            "owner": owner,
            "pct": 100.0 * amount / supply if supply else 0.0,
        })
    if not identified_owner:
        return None
    return holders


def fetch_rugcheck_summary(cfg, mint):
    timeout = cfg.get("onchain_timeout_seconds", 4)
    retries = int(cfg.get("onchain_retries", 1))
    return http_json_retry(RUGCHECK_SUMMARY.format(mint=mint), timeout=timeout, retries=retries)


def fetch_rugcheck_report(cfg, mint):
    timeout = cfg.get("onchain_timeout_seconds", 4)
    retries = int(cfg.get("onchain_retries", 1))
    return http_json_retry(RUGCHECK_REPORT.format(mint=mint), timeout=timeout, retries=retries)


def onchain_reasons(cfg, mint, pair_address=""):
    """Motivos on-chain para NO comprar. Vacía = pasa.

    Con onchain_fail_closed (por defecto), si mint/freeze, RugCheck o holders
    no se pueden comprobar, el candidato se rechaza.
    """
    if not cfg.get("onchain_checks_enabled", True):
        return []
    if not mint or str(mint).startswith("FAKE"):
        return []
    cache_key = (mint, pair_address)
    if cache_key in _ONCHAIN_CACHE:
        return list(_ONCHAIN_CACHE[cache_key])

    reasons = []
    timeout_note = []
    fail_closed = cfg.get("onchain_fail_closed", True)

    mint_info = fetch_mint_authorities(cfg, mint)
    report = None
    if mint_info is None:
        timeout_note.append("rpc mint")
    else:
        if cfg.get("reject_mint_authority", True) and mint_info.get("mintAuthority"):
            reasons.append("mint authority activa")
        if cfg.get("reject_freeze_authority", True) and mint_info.get("freezeAuthority"):
            reasons.append("freeze authority activa")
        reasons.extend(token2022_reasons(cfg, mint_info))

    summary = fetch_rugcheck_summary(cfg, mint)
    if summary is None:
        timeout_note.append("rugcheck summary")
    else:
        if cfg.get("reject_rugged", True) and summary.get("rugged") is True:
            reasons.append("rugcheck rugged")
        score_n = summary.get("score_normalised")
        max_score = cfg.get("max_rugcheck_score", 40)
        if score_n is not None and float(score_n) > float(max_score):
            reasons.append(f"rugcheck score {int(float(score_n))}")
        if cfg.get("reject_rugcheck_danger", True):
            ignore = set(cfg.get("rugcheck_ignore_risks") or [])
            for risk in summary.get("risks") or []:
                name = risk.get("name") or "riesgo"
                if risk.get("level") == "danger" and name not in ignore:
                    reasons.append(f"rugcheck {name}")

    # El summary no trae holders ni siempre el flag rugged: el report completo
    # y/o el RPC cubren concentración y autoridades si hace falta.
    need_report = (
        cfg.get("reject_rugged", True)
        or cfg.get("max_single_holder_pct") is not None
        or cfg.get("max_top10_holder_pct") is not None
        or mint_info is None
    )
    if need_report:
        report = fetch_rugcheck_report(cfg, mint)
        if report is None:
            timeout_note.append("rugcheck report")
        else:
            if cfg.get("reject_rugged", True) and report.get("rugged") is True:
                if "rugcheck rugged" not in reasons:
                    reasons.append("rugcheck rugged")
            if mint_info is None:
                if cfg.get("reject_mint_authority", True) and report.get("mintAuthority"):
                    reasons.append("mint authority activa")
                if cfg.get("reject_freeze_authority", True) and report.get("freezeAuthority"):
                    reasons.append("freeze authority activa")

    holders = None
    exclude = _excluded_holder_addresses(pair_address, report)
    if isinstance(report, dict) and isinstance(report.get("topHolders"), list):
        holders = report.get("topHolders")
    else:
        supply = (mint_info or {}).get("supply") or 0
        holders = fetch_rpc_holders(cfg, mint, supply)
        if holders is None:
            timeout_note.append("holders")
    if holders:
        reasons.extend(_concentration_reasons(cfg, holders, exclude))

    if timeout_note:
        detail = ", ".join(timeout_note)
        if fail_closed:
            reasons.append(f"on-chain incompleto: {detail}")
            log(f"aviso: on-chain incompleto para {mint[:8]} ({detail}); fail-closed, no se compra")
        else:
            log(f"aviso: on-chain incompleto para {mint[:8]} ({detail}); no se rechaza por API caída")

    # únicos, en orden
    reasons = list(dict.fromkeys(reasons))
    _ONCHAIN_CACHE[cache_key] = list(reasons)
    return reasons


def _jupiter_throttle(cfg):
    """Respeta el límite keyless de Jupiter (~0.5 RPS)."""
    global _JUPITER_LAST_TS
    interval = float(cfg.get("jupiter_min_interval_seconds", 2.1) or 0)
    if interval <= 0:
        _JUPITER_LAST_TS = time.time()
        return
    wait = interval - (time.time() - _JUPITER_LAST_TS)
    if wait > 0:
        time.sleep(wait)
    _JUPITER_LAST_TS = time.time()


def _price_impact_pct(quote):
    """Jupiter manda priceImpactPct como fracción (0.10 = 10%)."""
    raw = None
    if isinstance(quote, dict):
        raw = quote.get("priceImpactPct")
        if raw is None:
            raw = quote.get("priceImpact")
    if raw is None or raw == "":
        return None
    try:
        val = abs(float(raw))
    except (TypeError, ValueError):
        return None
    # v2 a veces trae priceImpact ya en puntos porcentuales (~0.26 = 0.26%).
    if quote.get("priceImpactPct") is None and val > 1.5:
        return val
    if val > 1.5:
        return val
    return val * 100.0


def _sol_usd_price(cfg):
    """Precio SOL/USD vía quote Jupiter SOL→USDC. Cache ~60 s."""
    now = time.time()
    if _SOL_USD_CACHE["price"] and now - _SOL_USD_CACHE["ts"] < 60:
        return _SOL_USD_CACHE["price"]
    quote, err, _status = _jupiter_quote(cfg, SOL_MINT, USDC_MINT, 10 ** SOL_DECIMALS)
    if not quote:
        return None
    out_usd = quote.get("outUsdValue")
    try:
        if out_usd is not None and float(out_usd) > 0:
            price = float(out_usd)
            _SOL_USD_CACHE.update(ts=now, price=price)
            return price
    except (TypeError, ValueError):
        pass
    try:
        out_amt = float(quote.get("outAmount") or 0)
    except (TypeError, ValueError):
        return None
    if out_amt <= 0:
        return None
    price = out_amt / (10 ** USDC_DECIMALS)
    _SOL_USD_CACHE.update(ts=now, price=price)
    return price


def _jupiter_quote(cfg, input_mint, output_mint, amount):
    """Quote de venta/compra. Devuelve (quote|None, error|None, status|None)."""
    timeout = cfg.get("honeypot_timeout_seconds", cfg.get("onchain_timeout_seconds", 4))
    retries = int(cfg.get("onchain_retries", 1))
    base = cfg.get("jupiter_quote_url") or JUPITER_QUOTE_URL
    url = (f"{base}?inputMint={quote(str(input_mint), safe='')}"
           f"&outputMint={quote(str(output_mint), safe='')}"
           f"&amount={int(amount)}")
    last_err, last_status = None, None
    attempts = max(0, retries) + 1
    for i in range(attempts):
        _jupiter_throttle(cfg)
        payload, err, status = http_json_capture(url, timeout=timeout)
        last_err, last_status = err, status
        if payload and isinstance(payload, dict) and payload.get("outAmount"):
            return payload, None, status
        if payload and isinstance(payload, dict) and not payload.get("outAmount"):
            err = (payload.get("error") or payload.get("errorMessage")
                   or payload.get("errorCode") or "sin ruta")
            return None, str(err), status
        retryable = status in (408, 425, 429, 500, 502, 503, 504) or status is None
        if i + 1 >= attempts or not retryable:
            break
        time.sleep(0.4)
    return None, last_err or "sin quote", last_status


def _quoted_out_usd(cfg, quote, output_mint):
    if not isinstance(quote, dict):
        return None
    for key in ("outUsdValue", "swapUsdValue"):
        try:
            val = quote.get(key)
            if val is not None and float(val) > 0:
                return float(val)
        except (TypeError, ValueError):
            continue
    try:
        out_amt = float(quote.get("outAmount") or 0)
    except (TypeError, ValueError):
        return None
    if out_amt <= 0:
        return None
    if output_mint == USDC_MINT:
        return out_amt / (10 ** USDC_DECIMALS)
    if output_mint == SOL_MINT:
        sol_usd = _sol_usd_price(cfg)
        if not sol_usd:
            return None
        return (out_amt / (10 ** SOL_DECIMALS)) * sol_usd
    return None


def honeypot_reasons(cfg, p: Pair, mint_info=None):
    """Quote de venta Jupiter del tamaño de la posición. Vacía = se puede vender."""
    if not cfg.get("honeypot_check_enabled", True):
        return []
    if not p or not p.token or str(p.token).startswith("FAKE"):
        return []
    cache_key = (p.token, round(float(p.price_usd or 0), 12),
                 float(cfg.get("position_size_usd", 20.0)))
    if cache_key in _HONEYPOT_CACHE:
        return list(_HONEYPOT_CACHE[cache_key])

    reasons = []
    fail_closed = cfg.get("onchain_fail_closed", True)
    size = float(cfg.get("position_size_usd", 20.0))
    if p.price_usd <= 0 or size <= 0:
        reasons.append("honeypot sin precio")
        _HONEYPOT_CACHE[cache_key] = list(reasons)
        return reasons

    info = mint_info if mint_info is not None else fetch_mint_authorities(cfg, p.token)
    if info is None:
        if fail_closed:
            reasons.append("honeypot sin decimals")
            log(f"aviso: honeypot incompleto para {p.token[:8]} (rpc mint); fail-closed, no se compra")
        _HONEYPOT_CACHE[cache_key] = list(reasons)
        return reasons

    decimals = int(info.get("decimals") or 0)
    qty = size / p.price_usd
    raw_amount = int(qty * (10 ** decimals))
    if raw_amount < 1:
        reasons.append("honeypot cantidad 0")
        _HONEYPOT_CACHE[cache_key] = list(reasons)
        return reasons

    quote_data, err, status = _jupiter_quote(cfg, p.token, SOL_MINT, raw_amount)
    output_mint = SOL_MINT
    if quote_data is None:
        quote_usdc, err2, status2 = _jupiter_quote(cfg, p.token, USDC_MINT, raw_amount)
        if quote_usdc is not None:
            quote_data, err, status = quote_usdc, None, status2
            output_mint = USDC_MINT
        else:
            no_route = False
            for candidate_err, candidate_status in ((err, status), (err2, status2)):
                text = (candidate_err or "").lower()
                if candidate_status == 400 or "no route" in text or "could not find" in text \
                        or "sin ruta" in text or "not tradable" in text:
                    no_route = True
            if no_route:
                reasons.append("honeypot sin ruta de venta")
            elif fail_closed:
                reasons.append(f"honeypot quote falló: {err2 or err or 'sin quote'}")
                log(f"aviso: quote Jupiter falló para {p.token[:8]} ({err2 or err}); fail-closed, no se compra")
            _HONEYPOT_CACHE[cache_key] = list(reasons)
            return reasons

    impact = _price_impact_pct(quote_data)
    max_impact = float(cfg.get("max_sell_price_impact_pct", 10.0))
    if impact is not None and impact > max_impact:
        reasons.append(f"impacto venta {impact:.1f}%")

    out_usd = _quoted_out_usd(cfg, quote_data, output_mint)
    min_pct = float(cfg.get("min_sell_quote_pct", 85.0))
    if out_usd is None:
        if fail_closed:
            reasons.append("honeypot sin valor de venta")
    else:
        quoted_pct = 100.0 * out_usd / size
        if quoted_pct < min_pct:
            reasons.append(f"venta cotiza {quoted_pct:.0f}%")

    reasons = list(dict.fromkeys(reasons))
    _HONEYPOT_CACHE[cache_key] = list(reasons)
    return reasons


def all_entry_reasons(cfg, p: Pair, check_onchain=True, candles=None):
    reasons = entry_reasons(cfg, p)
    reasons.extend(chart_stability_reasons(cfg, p, candles))
    if reasons or not check_onchain:
        return reasons
    reasons.extend(onchain_reasons(cfg, p.token, p.pair_address))
    if reasons:
        return reasons
    reasons.extend(honeypot_reasons(cfg, p))
    return reasons


# ----------------------------------------------------------------------------
# Webhook sombra (nunca bloquea ni tumba una compra)
# ----------------------------------------------------------------------------
def grokbot_webhook_url():
    return os.environ.get("GROKBOT_WEBHOOK_URL") or DEFAULT_GROKBOT_WEBHOOK_URL


def grokbot_webhook_headers():
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    key = os.environ.get("GROKBOT_WEBHOOK_KEY") or ""
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def post_grokbot_webhook(payload, timeout=5):
    """POST síncrono. Devuelve (ok, detalle). Nunca lanza."""
    try:
        http_json(
            grokbot_webhook_url(),
            timeout=timeout,
            data=payload,
            headers=grokbot_webhook_headers(),
        )
        return True, "ok"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:
        return False, str(e)


def notify_buy_webhook(payload, timeout=5):
    """Dispara el webhook en un hilo. Un fallo no afecta la compra."""
    def _send():
        try:
            ok, detail = post_grokbot_webhook(payload, timeout=timeout)
            if ok:
                log(f"webhook sombra: buy {payload.get('symbol', '')} enviado")
            else:
                log(f"aviso: webhook sombra falló: {detail}")
        except Exception as e:
            log(f"aviso: webhook sombra falló: {e}")

    try:
        t = threading.Thread(target=_send, daemon=True)
        t.start()
        _WEBHOOK_THREADS.append(t)
    except Exception as e:
        log(f"aviso: no se pudo lanzar webhook sombra: {e}")


def flush_webhooks(timeout=5):
    """Espera un poco a los envíos en vuelo (p. ej. GitHub Actions --once)."""
    pending = list(_WEBHOOK_THREADS)
    _WEBHOOK_THREADS.clear()
    deadline = time.time() + timeout
    for t in pending:
        remaining = max(0.0, deadline - time.time())
        t.join(remaining)


def buy_webhook_payload(p: Pair, trade_id, now):
    ratio = p.buys_h1 / max(p.sells_h1, 1)
    return {
        "event": "buy",
        "source": "memebot",
        "trade_id": trade_id,
        "ts_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "mint": p.token,
        "symbol": p.symbol,
        "name": p.name or p.symbol,
        "entry_price": p.price_usd,
        "liquidity_usd": p.liquidity_usd,
        "fdv_usd": p.fdv_usd,
        "age_minutes": round(p.age_minutes, 2),
        "buy_sell_ratio": round(ratio, 4),
        "m5_pct": p.change_m5,
        "h1_pct": p.change_h1,
        "score": round(score(p), 4),
        "dex_url": p.url,
    }


# ----------------------------------------------------------------------------
# Juez X vinculante (pre-buy): webhook asíncrono + veredicto en GitHub Issue
# ----------------------------------------------------------------------------
X_JUDGE_SHORT_COOLDOWN_MIN = 15
_JSON_FENCE_RE = re.compile(
    r"```(?:json)?\s*(\{.*?\})\s*```",
    re.IGNORECASE | re.DOTALL,
)


def _env_str(name, default=""):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip()


def _env_bool(name, default):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _env_int(name, default):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        return default


def _env_float(name, default):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return float(str(raw).strip())
    except ValueError:
        return default


def x_judge_binding_enabled():
    """Vinculante por defecto si hay clave del webhook. La URL cae al default."""
    if not _env_bool("X_JUDGE_BINDING", True):
        return False
    url = grokbot_webhook_url()
    key = os.environ.get("GROKBOT_WEBHOOK_KEY") or ""
    return bool(url and key)


def x_judge_issue_number():
    return _env_int("X_JUDGE_ISSUE_NUMBER", 3)


def x_judge_repo():
    return _env_str("X_JUDGE_REPO", "iibanez/memebot")


def x_judge_trusted_author():
    return _env_str("X_JUDGE_TRUSTED_AUTHOR", "iibanez")


def x_judge_timeout_sec():
    return max(0, _env_int("X_JUDGE_TIMEOUT_SEC", 90))


def x_judge_poll_sec():
    return max(0.1, _env_float("X_JUDGE_POLL_SEC", 4))


def x_judge_max_drift_pct():
    return _env_float("X_JUDGE_MAX_DRIFT_PCT", 15.0)


def x_judge_fail_open():
    return _env_bool("X_JUDGE_FAIL_OPEN", False)


def x_judge_max_per_cycle():
    return max(0, _env_int("X_JUDGE_MAX_PER_CYCLE", 2))


def utc_iso(ts=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if ts is None else ts))


def pre_buy_webhook_payload(p: Pair, request_id, issue_number):
    return {
        "event": "pre_buy",
        "source": "memebot",
        "request_id": request_id,
        "verdict_issue_number": issue_number,
        "mint": p.token,
        "symbol": p.symbol,
        "name": p.name or p.symbol,
        "entry_price": p.price_usd,
        "fdv": p.fdv_usd,
        "liquidity": p.liquidity_usd,
        "volume_24h": p.volume_24h,
        "change_1h": p.change_h1,
        "pair_address": p.pair_address,
    }


def post_grokbot_webhook_accepted(payload, timeout=10):
    """POST que acepta cualquier 2xx (p. ej. 202 vacío). Nunca lanza."""
    try:
        hdrs = dict(UA)
        hdrs.update(grokbot_webhook_headers())
        body = json.dumps(payload).encode()
        req = urllib.request.Request(grokbot_webhook_url(), data=body, headers=hdrs)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status = int(getattr(r, "status", 200) or 200)
            r.read()
        if 200 <= status < 300:
            return True, f"HTTP {status}"
        return False, f"HTTP {status}"
    except urllib.error.HTTPError as e:
        if 200 <= int(e.code) < 300:
            return True, f"HTTP {e.code}"
        return False, f"HTTP {e.code}"
    except Exception as e:
        return False, str(e)


def parse_x_judge_verdict(body):
    """Extrae el JSON del veredicto (plano o en bloque ```json)."""
    if not body or not isinstance(body, str):
        return None
    text = body.strip()
    blobs = []
    if text.startswith("{"):
        blobs.append(text)
    for match in _JSON_FENCE_RE.finditer(text):
        blobs.append(match.group(1).strip())
    if not blobs:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            blobs.append(text[start:end + 1])
    for raw in blobs:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and data.get("request_id") and data.get("verdict"):
            return data
    return None


def github_issue_comments(repo, issue_number, since_iso, timeout=15):
    """GET comentarios del issue. Devuelve lista o None si falla."""
    url = (
        f"https://api.github.com/repos/{repo}/issues/{int(issue_number)}/comments"
        f"?since={quote(since_iso, safe='')}&per_page=100"
    )
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "memebot",
    }
    token = _env_str("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        data = http_json(url, timeout=timeout, headers=headers)
    except Exception as e:
        log(f"aviso: GitHub comments falló: {e}")
        return None
    if isinstance(data, list):
        return data
    log("aviso: GitHub comments no devolvió una lista")
    return None


def find_trusted_x_judge_verdict(comments, request_id, trusted_author):
    """Solo acepta comentarios del autor de confianza con request_id coincidente."""
    trusted = (trusted_author or "").lower()
    for comment in comments or []:
        login = ((comment.get("user") or {}).get("login") or "")
        if login.lower() != trusted:
            continue
        verdict = parse_x_judge_verdict(comment.get("body") or "")
        if not verdict:
            continue
        if str(verdict.get("request_id")) != str(request_id):
            continue
        return verdict
    return None


def wait_for_x_judge_verdict(request_id, since_iso, timeout_sec=None, poll_sec=None,
                             repo=None, issue_number=None, trusted_author=None):
    """Sondea el issue hasta timeout. Devuelve el dict del veredicto o None."""
    timeout_sec = x_judge_timeout_sec() if timeout_sec is None else timeout_sec
    poll_sec = x_judge_poll_sec() if poll_sec is None else poll_sec
    repo = repo or x_judge_repo()
    issue_number = x_judge_issue_number() if issue_number is None else issue_number
    trusted_author = trusted_author or x_judge_trusted_author()
    deadline = time.time() + max(0.0, float(timeout_sec))
    while True:
        comments = github_issue_comments(repo, issue_number, since_iso)
        verdict = find_trusted_x_judge_verdict(comments, request_id, trusted_author)
        if verdict:
            return verdict
        remaining = deadline - time.time()
        if remaining <= 0:
            return None
        time.sleep(min(float(poll_sec), remaining))


def consult_x_judge(p: Pair):
    """Envía pre_buy y espera el veredicto. Devuelve (verdict_dict|None, detalle)."""
    request_id = f"{int(time.time())}-{p.token[:8]}"
    since_iso = utc_iso(time.time() - 5)
    issue_number = x_judge_issue_number()
    payload = pre_buy_webhook_payload(p, request_id, issue_number)
    log(f"XJUDGE  {p.symbol:<10} consultando request_id={request_id}")
    ok, detail = post_grokbot_webhook_accepted(payload, timeout=10)
    if not ok:
        return None, f"webhook falló: {detail}"
    verdict = wait_for_x_judge_verdict(request_id, since_iso)
    if not verdict:
        return None, "timeout"
    return verdict, "ok"


# ----------------------------------------------------------------------------
# Estado de la cartera
# ----------------------------------------------------------------------------
@dataclass
class Position:
    token: str
    symbol: str
    entry_price: float      # precio efectivo pagado (incluye slippage)
    qty: float
    cost_usd: float         # USD gastados incluyendo comisiones
    opened_at: float
    peak_price: float
    url: str = ""
    pair_address: str = ""
    mkt_entry_price: float = 0.0   # precio de mercado al entrar (sin slippage)
    last_checked: float = 0.0      # última vez que se revisaron las velas
    last_liquidity: float = 0.0


@dataclass
class State:
    cash: float
    positions: dict = field(default_factory=dict)   # mint -> Position (dict)
    cooldown: dict = field(default_factory=dict)    # mint -> timestamp de cierre
    realized_pnl: float = 0.0
    wins: int = 0
    losses: int = 0
    loss_cooldown: dict = field(default_factory=dict)  # mint -> timestamp de pérdida
    judge_skip_until: dict = field(default_factory=dict)  # mint -> timestamp hasta el que no reconsultar

    @classmethod
    def load(cls, cfg):
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE) as f:
                data = json.load(f)
            data.setdefault("loss_cooldown", {})
            data.setdefault("judge_skip_until", {})
            return cls(**data)
        return cls(cash=cfg["starting_cash_usd"])

    def save(self):
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(asdict(self), f, indent=2)
        os.replace(tmp, STATE_FILE)


def log_trade(row):
    new = not os.path.exists(TRADES_FILE)
    with open(TRADES_FILE, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(row.keys()))
        if new:
            w.writeheader()
        w.writerow(row)


def write_summary(cfg, s, market, equity, now):
    """SALDO.md: resumen legible que GitHub muestra directamente."""
    start = cfg["starting_cash_usd"]
    total = s.wins + s.losses
    L = [f"# Saldo (paper trading — dinero ficticio)", "",
         f"_Actualizado: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(now))}_", "",
         "| | |", "|---|---|",
         f"| **Valor total (equity)** | **${equity:,.2f}** ({100 * (equity / start - 1):+.1f}%) |",
         f"| Caja disponible | ${s.cash:,.2f} |",
         f"| Saldo inicial | ${start:,.2f} |",
         f"| PnL realizado | ${s.realized_pnl:+,.2f} |",
         f"| Operaciones cerradas | {total} (ganadoras {s.wins}, perdedoras {s.losses}"
         + (f", win rate {100 * s.wins / total:.0f}%)" if total else ")") + " |", ""]
    L += ["## Posiciones abiertas", ""]
    if s.positions:
        L += ["| Token | Invertido | Valor actual | PnL | Abierta hace |", "|---|---|---|---|---|"]
        for mint, d in s.positions.items():
            p = market.get(mint)
            val = d["qty"] * p.price_usd if p else d["cost_usd"]
            L.append(f"| [{d['symbol']}]({d['url']}) | ${d['cost_usd']:.2f} | ${val:.2f} | "
                     f"{100 * (val / d['cost_usd'] - 1):+.1f}% | {(now - d['opened_at']) / 60:.0f} min |")
    else:
        L.append("Ninguna.")
    L += ["", "## Últimas operaciones", ""]
    if os.path.exists(TRADES_FILE):
        with open(TRADES_FILE) as f:
            rows = list(csv.DictReader(f))[-10:][::-1]
        L += ["| Hora (UTC) | Lado | Token | USD | PnL | Motivo |", "|---|---|---|---|---|---|"]
        for r in rows:
            pnl = f"{float(r['pnl_usd']):+.2f} ({float(r['pnl_pct']):+.1f}%)" if r["pnl_usd"] else ""
            L.append(f"| {r['time']} | {r['side']} | {r['symbol']} | ${r['usd']} | {pnl} | {r['reason']} |")
    else:
        L.append("Todavía no hay operaciones.")
    L += ["", "Historial completo: [trades.csv](trades.csv)", ""]
    with open(os.path.join(HERE, "SALDO.md"), "w") as f:
        f.write("\n".join(L))


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


# ----------------------------------------------------------------------------
# Simulación de ejecución
# ----------------------------------------------------------------------------
def slippage_pct(cfg, size_usd, liquidity_usd):
    """Deslizamiento base + impacto de precio aproximado de un AMM x*y=k."""
    impact = 100 * size_usd / max(liquidity_usd / 2, 1)  # la mitad del pool es el lado cotizado
    return cfg["base_slippage_pct"] + impact


def min_age_minutes(cfg):
    """Edad mínima configurable: env MIN_AGE_MINUTES pisa config.json."""
    env_age = _env_float("MIN_AGE_MINUTES", None)
    if env_age is not None:
        return float(env_age)
    return float(cfg.get("min_age_minutes", 20))


def entry_reasons(cfg, p: Pair):
    """Lista de motivos por los que NO se compra (vacía = pasa el filtro)."""
    r = []
    if p.price_usd <= 0: r.append("sin precio")
    if p.liquidity_usd < cfg["min_liquidity_usd"]: r.append(f"liq ${p.liquidity_usd:,.0f}")
    if p.fdv_usd > cfg["max_fdv_usd"]: r.append(f"fdv ${p.fdv_usd:,.0f}")
    r.extend(liquidity_mcap_reasons(cfg, p))
    min_age = min_age_minutes(cfg)
    if (not getattr(p, "age_known", True)) or p.age_minutes is None:
        r.append("sin fecha de creación")
    else:
        if p.age_minutes < min_age:
            r.append(f"muy nuevo {p.age_minutes:.0f}m")
        if p.age_minutes > cfg["max_age_hours"] * 60:
            r.append("muy viejo")
    if p.volume_h1 < cfg["min_volume_h1_usd"]: r.append(f"vol1h ${p.volume_h1:,.0f}")
    if p.buys_h1 + p.sells_h1 < cfg["min_txns_h1"]: r.append(f"txns {p.buys_h1 + p.sells_h1}")
    ratio = p.buys_h1 / max(p.sells_h1, 1)
    if ratio < cfg["min_buy_sell_ratio_h1"]: r.append(f"b/s {ratio:.2f}")
    if p.change_m5 < cfg["min_change_m5_pct"]: r.append(f"m5 {p.change_m5:+.1f}%")
    if not (cfg["min_change_h1_pct"] <= p.change_h1 <= cfg["max_change_h1_pct"]):
        r.append(f"h1 {p.change_h1:+.1f}%")
    r.extend(dump_change_reasons(cfg, p))
    return r


def liquidity_mcap_reasons(cfg, p: Pair):
    """Rechaza si liquidez < min_liquidity_to_mcap_pct del market cap/FDV.

    Fail-closed: sin FDV/market cap (o 0) no se compra.
    """
    min_pct = cfg.get("min_liquidity_to_mcap_pct", 5.0)
    if min_pct is None:
        return []
    try:
        min_pct = float(min_pct)
    except (TypeError, ValueError):
        min_pct = 5.0
    if min_pct <= 0:
        return []
    fdv = float(p.fdv_usd or 0)
    if fdv <= 0:
        return ["sin market cap"]
    liq = float(p.liquidity_usd or 0)
    ratio = 100.0 * liq / fdv
    if ratio < min_pct:
        return [f"liq/mcap {ratio:.1f}%"]
    return []


def dump_change_reasons(cfg, p: Pair):
    """Rechaza dumps violentos según priceChange h6/h24 de DexScreener."""
    if not cfg.get("chart_stability_enabled", True):
        return []
    r = []
    h6 = getattr(p, "change_h6", None)
    h24 = getattr(p, "change_h24", None)
    max_h6 = cfg.get("max_dump_h6_pct", -25.0)
    max_h24 = cfg.get("max_dump_h24_pct", -40.0)
    if h6 is not None and max_h6 is not None and h6 <= float(max_h6):
        r.append(f"h6 {h6:+.1f}%")
    if h24 is not None and max_h24 is not None and h24 <= float(max_h24):
        r.append(f"h24 {h24:+.1f}%")
    return r


def chart_stability_reasons(cfg, p: Pair, candles):
    """Drawdown desde el máximo de las velas recientes. Vacía = gráfico estable.

    Si no hay velas, no se rechaza por este chequeo: el dump h6/h24 de
    DexScreener ya cubre el caso y GeckoTerminal a veces limita o cae.
    """
    if not cfg.get("chart_stability_enabled", True):
        return []
    if not candles:
        return []
    r = []
    lookback = int(cfg.get("chart_lookback_minutes", 60))
    max_dd = float(cfg.get("max_drawdown_from_high_pct", 20.0))
    highs = []
    for row in candles:
        try:
            high = float(row[2])
        except (TypeError, ValueError, IndexError):
            continue
        if high > 0:
            highs.append(high)
    if not highs:
        return r
    peak = max(highs)
    last = p.price_usd if p.price_usd and p.price_usd > 0 else None
    if last is None:
        try:
            last = float(candles[-1][4])
        except (TypeError, ValueError, IndexError):
            last = 0.0
    if peak > 0 and last > 0:
        dd = 100.0 * (1.0 - last / peak)
        if dd >= max_dd:
            r.append(f"caída {dd:.0f}% desde máximo {lookback}m")
    return r


def score(p: Pair):
    """Ranking simple: presión compradora * momentum, ponderado por liquidez."""
    ratio = p.buys_h1 / max(p.sells_h1, 1)
    return ratio * (p.change_m5 + p.change_h1 / 4) * (p.liquidity_usd ** 0.25)


def candles_look_sane(candles, pos, p, max_ratio=20.0):
    """Defensa ante datos erróneos: descarta velas cuyo precio esté a más de
    max_ratio veces del precio de entrada o del precio actual de DexScreener.
    Un -95% (rug) sigue siendo válido; un x1000 en 5 minutos casi seguro es basura."""
    refs = [x for x in (getattr(pos, "mkt_entry_price", 0) or pos.entry_price,
                        p.price_usd if p else 0) if x and x > 0]
    for _, o, h, l, c in candles:
        for ref in refs:
            if h > ref * max_ratio or (l > 0 and l < ref / (max_ratio * 50)):
                return False
    return True


class Trader:
    def __init__(self, cfg, state: State, feed):
        self.cfg, self.s, self.feed = cfg, state, feed
        self.write_summary = not isinstance(feed, FakeFeed)
        self.shadow_webhook = not isinstance(feed, FakeFeed)

    # -- compras --
    def try_open(self, p: Pair, now, shadow=None):
        cfg = self.cfg
        size = min(cfg["position_size_usd"], self.s.cash)
        if size < 1:
            return False
        slip = slippage_pct(cfg, size, p.liquidity_usd)
        fee = size * cfg["fee_pct"] / 100
        eff_price = p.price_usd * (1 + slip / 100)
        qty = (size - fee) / eff_price
        self.s.cash -= size
        self.s.positions[p.token] = asdict(Position(
            token=p.token, symbol=p.symbol, entry_price=eff_price, qty=qty,
            cost_usd=size, opened_at=now, peak_price=p.price_usd, url=p.url,
            pair_address=p.pair_address, mkt_entry_price=p.price_usd,
            last_checked=now, last_liquidity=p.liquidity_usd))
        log(f"COMPRA  {p.symbol:<10} ${size:.2f} @ {p.price_usd:.8g} "
            f"(slip {slip:.2f}%, liq ${p.liquidity_usd:,.0f}, h1 {p.change_h1:+.0f}%)")
        trade_id = f"{int(now)}-{p.token[:8]}"
        log_trade({"time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                   "side": "BUY", "symbol": p.symbol, "token": p.token,
                   "price": p.price_usd, "usd": round(size, 2), "pnl_usd": "", "pnl_pct": "",
                   "reason": "entry"})
        send_shadow = self.shadow_webhook if shadow is None else bool(shadow)
        if send_shadow:
            try:
                notify_buy_webhook(buy_webhook_payload(p, trade_id, now))
            except Exception as e:
                log(f"aviso: webhook sombra no enviado: {e}")
        return True

    def _short_judge_skip(self, mint, now):
        self.s.judge_skip_until[mint] = now + X_JUDGE_SHORT_COOLDOWN_MIN * 60

    def _fresh_pair(self, mint):
        try:
            market = self.feed.best_pairs([mint]) or {}
        except Exception as e:
            log(f"aviso: no se pudo refrescar precio de {mint[:8]}: {e}")
            return None
        return market.get(mint)

    def _entry_candles(self, p: Pair, now):
        """Velas 1m de la ventana anti-crash. None si no hay datos o es demo."""
        if not self.cfg.get("chart_stability_enabled", True):
            return None
        if isinstance(self.feed, FakeFeed):
            return None
        lookback = float(self.cfg.get("chart_lookback_minutes", 60))
        try:
            return self.feed.candles(
                p.pair_address, now - lookback * 60, now, token=p.token)
        except Exception as e:
            log(f"aviso: velas de entrada de {p.symbol} fallaron: {e}")
            return None

    def apply_x_judge(self, p: Pair, now):
        """Consulta al juez X. Devuelve (pair_para_comprar|None, judged, now)."""
        verdict, detail = consult_x_judge(p)
        now = time.time()
        if verdict is None:
            if x_judge_fail_open():
                log(f"XJUDGE  {p.symbol:<10} {detail}; FAIL_OPEN=true, se compra igual")
                return p, False, now
            log(f"SKIP    {p.symbol:<10} X judge {detail}; fail-closed, cooldown {X_JUDGE_SHORT_COOLDOWN_MIN}m")
            self._short_judge_skip(p.token, now)
            return None, False, now

        decision = str(verdict.get("verdict") or "").strip().lower()
        reason = verdict.get("reason") or ""
        if decision == "veto":
            log(f"VETO    {p.symbol:<10} X judge: {reason or 'sin motivo'}")
            self.s.cooldown[p.token] = now
            return None, True, now
        if decision != "approve":
            if x_judge_fail_open():
                log(f"XJUDGE  {p.symbol:<10} veredicto desconocido {decision!r}; FAIL_OPEN=true")
                return p, False, now
            log(f"SKIP    {p.symbol:<10} X judge veredicto desconocido {decision!r}; fail-closed")
            self._short_judge_skip(p.token, now)
            return None, False, now

        log(f"XJUDGE  {p.symbol:<10} approve: {reason or 'ok'}")
        fresh = self._fresh_pair(p.token)
        if not fresh or fresh.price_usd <= 0:
            log(f"SKIP    {p.symbol:<10} X judge approve pero no hay precio fresco; cooldown {X_JUDGE_SHORT_COOLDOWN_MIN}m")
            self._short_judge_skip(p.token, now)
            return None, True, now
        max_drift = x_judge_max_drift_pct()
        if p.price_usd > 0:
            drift_pct = 100.0 * (fresh.price_usd / p.price_usd - 1.0)
            if drift_pct > max_drift:
                log(f"SKIP    {p.symbol:<10} precio subió {drift_pct:+.1f}% > {max_drift:.1f}% "
                    f"mientras esperaba el juez; cooldown {X_JUDGE_SHORT_COOLDOWN_MIN}m")
                self._short_judge_skip(p.token, now)
                return None, True, now
        fresh_why = entry_reasons(self.cfg, fresh)
        if not fresh_why:
            fresh_why = chart_stability_reasons(
                self.cfg, fresh, self._entry_candles(fresh, now))
        if fresh_why:
            log(f"SKIP    {fresh.symbol:<10} tras juez: {', '.join(fresh_why)}")
            self._short_judge_skip(p.token, now)
            return None, True, now
        return fresh, True, now

    # -- ventas --
    def close(self, mint, price, liquidity, reason, now, limit_order=False):
        """limit_order=True: orden límite (take profit) → se llena al precio
        pedido sin deslizamiento extra. Si no, es una venta a mercado."""
        pos = Position(**self.s.positions.pop(mint))
        gross = pos.qty * price
        slip = 0.0 if limit_order else slippage_pct(self.cfg, gross, liquidity)
        proceeds = gross * (1 - slip / 100) * (1 - self.cfg["fee_pct"] / 100)
        pnl = proceeds - pos.cost_usd
        pnl_pct = 100 * pnl / pos.cost_usd
        self.s.cash += proceeds
        self.s.realized_pnl += pnl
        self.s.cooldown[mint] = now
        if pnl < 0:
            self.s.loss_cooldown[mint] = now
        if pnl >= 0: self.s.wins += 1
        else: self.s.losses += 1
        log(f"VENTA   {pos.symbol:<10} ${proceeds:.2f}  PnL {pnl:+.2f} ({pnl_pct:+.1f}%)  [{reason}]")
        log_trade({"time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                   "side": "SELL", "symbol": pos.symbol, "token": mint,
                   "price": price, "usd": round(proceeds, 2),
                   "pnl_usd": round(pnl, 2), "pnl_pct": round(pnl_pct, 2), "reason": reason})

    def _mkt_entry(self, pos: Position):
        return pos.mkt_entry_price or pos.entry_price / (1 + self.cfg["base_slippage_pct"] / 100)

    def _levels(self, pos: Position, peak):
        """Precios de las órdenes que tendríamos programadas en el exchange."""
        cfg, e = self.cfg, self._mkt_entry(pos)
        stop = e * (1 + cfg["stop_loss_pct"] / 100)
        kind = "stop loss"
        if peak >= e * (1 + cfg["trailing_activate_pct"] / 100):
            trail = peak * (1 - cfg["trailing_stop_pct"] / 100)
            if trail > stop:
                stop, kind = trail, "trailing"
        tp = e * (1 + cfg["take_profit_pct"] / 100)
        return stop, kind, tp

    def check_orders(self, pos: Position, candles):
        """Recorre las velas en orden como lo haría el exchange.
        Devuelve (precio, motivo, es_limite, peak) o (None, None, None, peak).
        Si en una misma vela se tocan stop y take profit, se asume lo peor (stop)."""
        e, peak = self._mkt_entry(pos), pos.peak_price
        pct = lambda px: f"{100 * (px / e - 1):+.1f}%"
        gap_pts = float(self.cfg.get("stop_gap_close_pct", 8.0))
        for ts, o, h, l, c in candles:
            stop, kind, tp = self._levels(pos, peak)
            if o <= stop:   # la vela abrió por debajo: hueco, se vende a la apertura
                return o, f"{kind} con hueco {pct(o)}", False, peak
            if l <= stop:
                # Si el cierre queda muy por debajo del stop, no asumir fill perfecto.
                if c < stop and 100 * (stop - c) / e >= gap_pts:
                    return c, f"{kind} con hueco {pct(c)}", False, peak
                return stop, f"{kind} {pct(stop)}", False, peak
            if o >= tp:     # abrió por encima: la orden límite se llena a la apertura
                return o, f"take profit {pct(o)}", True, peak
            if h >= tp:
                return tp, f"take profit {pct(tp)}", True, peak
            peak = max(peak, h)
        return None, None, None, peak

    def manage_open(self, market, now):
        cfg = self.cfg
        for mint in list(self.s.positions):
            d = self.s.positions[mint]
            pos = Position(**d)
            p = market.get(mint)
            if p:
                d["pair_address"] = pos.pair_address = pos.pair_address or p.pair_address
                d["last_liquidity"] = p.liquidity_usd
            liq = p.liquidity_usd if p else pos.last_liquidity

            # 1) órdenes "programadas": se evalúan con las velas desde la última revisión
            candles = self.feed.candles(pos.pair_address, pos.last_checked or pos.opened_at,
                                        now, token=mint)
            if candles and not candles_look_sane(candles, pos, p):
                log(f"aviso: velas de {pos.symbol} incoherentes con el precio; se ignoran")
                candles = None
            if candles is None and p:          # sin velas: usamos el precio actual
                candles = [(now, p.price_usd, p.price_usd, p.price_usd, p.price_usd)]
            if candles is None:
                continue                        # sin ningún dato; reintenta luego
            price, reason, is_limit, peak = self.check_orders(pos, candles)
            d["peak_price"], d["last_checked"] = peak, now
            if price is not None:
                self.close(mint, price, liq, reason, now, limit_order=is_limit)
                continue

            # 2) salidas que decide el bot en cada revisión (venta a mercado)
            if not p:
                continue
            chg = 100 * (p.price_usd / self._mkt_entry(pos) - 1)
            if p.liquidity_usd < cfg["min_liquidity_exit_usd"]:
                self.close(mint, p.price_usd, liq, "liquidez desplomada", now)
            elif (now - pos.opened_at) / 60 >= cfg["max_hold_minutes"]:
                self.close(mint, p.price_usd, liq, f"tiempo máximo ({chg:+.1f}%)", now)

    def step(self, now=None):
        now = now or time.time()
        cfg = self.cfg
        mints = self.feed.candidate_tokens()
        mints = list(dict.fromkeys(list(self.s.positions) + mints))
        market = self.feed.best_pairs(mints)

        self.manage_open(market, now)

        cands = []
        check_onchain = not isinstance(self.feed, FakeFeed)
        for mint, p in market.items():
            if mint in self.s.positions:
                continue
            if now - self.s.cooldown.get(mint, 0) < cfg["cooldown_minutes"] * 60:
                continue
            loss_cd = cfg.get("cooldown_loss_minutes", 0) * 60
            if loss_cd and now - self.s.loss_cooldown.get(mint, 0) < loss_cd:
                continue
            if now < self.s.judge_skip_until.get(mint, 0):
                continue
            why = entry_reasons(cfg, p)
            if not why:
                candles = self._entry_candles(p, now)
                if candles is None and cfg.get("chart_stability_enabled", True) \
                        and not isinstance(self.feed, FakeFeed):
                    log(f"aviso: sin velas anti-crash para {p.symbol}; se usa solo h6/h24")
                why = chart_stability_reasons(cfg, p, candles)
            if not why and check_onchain:
                why = onchain_reasons(cfg, p.token, p.pair_address)
                if why:
                    log(f"SKIP    {p.symbol:<10} on-chain: {', '.join(why)}")
                    continue
                why = honeypot_reasons(cfg, p)
                if why:
                    log(f"SKIP    {p.symbol:<10} honeypot: {', '.join(why)}")
                    continue
            if why:
                log(f"SKIP    {p.symbol:<10} {', '.join(why)}")
                continue
            cands.append(p)
        cands.sort(key=score, reverse=True)
        binding = x_judge_binding_enabled() and not isinstance(self.feed, FakeFeed)
        judge_evals = 0
        max_evals = x_judge_max_per_cycle()
        for p in cands:
            if len(self.s.positions) >= cfg["max_open_positions"]:
                break
            buy_pair, shadow = p, None
            if binding:
                if judge_evals >= max_evals:
                    log(f"SKIP    {p.symbol:<10} X judge: tope de {max_evals} evaluaciones por ciclo")
                    continue
                judge_evals += 1
                buy_pair, judged, now = self.apply_x_judge(p, now)
                if buy_pair is None:
                    continue
                shadow = not judged
            self.try_open(buy_pair, now, shadow=shadow)

        self.s.save()
        eq = self.equity(market)
        if self.write_summary:
            write_summary(self.cfg, self.s, market, eq, now)
        flush_webhooks(timeout=5)
        log(f"ciclo: {len(market)} tokens vistos, {len(cands)} pasan filtro, "
            f"{len(self.s.positions)} abiertas | caja ${self.s.cash:.2f} | equity ~${eq:.2f}")
        return market

    def equity(self, market):
        eq = self.s.cash
        for mint, d in self.s.positions.items():
            p = market.get(mint)
            eq += d["qty"] * p.price_usd if p else d["cost_usd"]
        return eq


# ----------------------------------------------------------------------------
# Feed sintético para el modo demo (sin red)
# ----------------------------------------------------------------------------
class FakeFeed:
    def __init__(self, n=40, seed=7):
        rnd = random.Random(seed)
        self.rnd = rnd
        self.tokens = {}
        for i in range(n):
            mint = f"FAKE{i:03d}"
            self.tokens[mint] = {
                "symbol": f"MEME{i}", "price": 10 ** rnd.uniform(-6, -2),
                "liq": rnd.uniform(5e3, 3e5), "age": rnd.uniform(5, 3000),
                "drift": rnd.gauss(0, 0.01), "rug": rnd.random() < 0.15,
                "hist": [],
            }

    def candidate_tokens(self):
        return list(self.tokens)

    def candles(self, pair_address, since_ts, now, token=None):
        return None

    def best_pairs(self, mints):
        out = {}
        for m in mints:
            t = self.tokens[m]
            t["age"] += 1
            shock = self.rnd.gauss(t["drift"], 0.06)
            if t["rug"] and self.rnd.random() < 0.03:
                shock, t["liq"] = -0.9, t["liq"] * 0.05
            t["price"] *= max(0.01, 1 + shock)
            t["liq"] *= 1 + shock / 3
            t["hist"].append(t["price"])
            h = t["hist"]
            m5 = 100 * (h[-1] / h[-6] - 1) if len(h) > 5 else 0
            h1 = 100 * (h[-1] / h[-61] - 1) if len(h) > 60 else m5 * 3
            vol = t["liq"] * self.rnd.uniform(0.2, 2)
            buys = int(self.rnd.uniform(50, 600) * (1.3 if m5 > 0 else 0.8))
            sells = int(self.rnd.uniform(50, 600))
            out[m] = Pair(m, t["symbol"], m, t["price"], t["liq"], t["liq"] * 8,
                          t["age"], vol, buys, sells, m5, h1, name=t["symbol"])
        return out


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------
def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE) as f:
            cfg.update(json.load(f))
    else:
        with open(CONFIG_FILE, "w") as f:
            json.dump(DEFAULT_CONFIG, f, indent=2)
    env_age = _env_float("MIN_AGE_MINUTES", None)
    if env_age is not None:
        cfg["min_age_minutes"] = env_age
    env_dd = _env_float("MAX_DRAWDOWN_FROM_HIGH_PCT", None)
    if env_dd is not None:
        cfg["max_drawdown_from_high_pct"] = env_dd
    env_h6 = _env_float("MAX_DUMP_H6_PCT", None)
    if env_h6 is not None:
        cfg["max_dump_h6_pct"] = env_h6
    env_h24 = _env_float("MAX_DUMP_H24_PCT", None)
    if env_h24 is not None:
        cfg["max_dump_h24_pct"] = env_h24
    env_lb = _env_float("CHART_LOOKBACK_MINUTES", None)
    if env_lb is not None:
        cfg["chart_lookback_minutes"] = env_lb
    return cfg


def cmd_report(cfg):
    s = State.load(cfg)
    total = s.wins + s.losses
    print(f"Caja:           ${s.cash:,.2f}")
    print(f"PnL realizado:  ${s.realized_pnl:+,.2f}  "
          f"({100 * s.realized_pnl / cfg['starting_cash_usd']:+.1f}% sobre ${cfg['starting_cash_usd']:,.0f})")
    print(f"Operaciones:    {total}  |  ganadoras {s.wins}  perdedoras {s.losses}"
          + (f"  |  win rate {100 * s.wins / total:.0f}%" if total else ""))
    print(f"Abiertas:       {len(s.positions)}")
    for d in s.positions.values():
        mins = (time.time() - d["opened_at"]) / 60
        print(f"  - {d['symbol']:<10} costo ${d['cost_usd']:.2f}  hace {mins:.0f} min  {d['url']}")


def cmd_scan(cfg):
    feed = DexScreener()
    market = feed.best_pairs(feed.candidate_tokens())
    rows = sorted(market.values(), key=score, reverse=True)
    print(f"{len(rows)} tokens de Solana con datos\n")
    print(f"{'SYM':<10}{'precio':>13}{'liq':>11}{'edad':>7}{'m5%':>7}{'h1%':>8}{'b/s':>6}  resultado")
    now = time.time()
    lookback = float(cfg.get("chart_lookback_minutes", 60))
    for p in rows[:40]:
        candles = None
        candles_fn = getattr(feed, "candles", None)
        if (not entry_reasons(cfg, p) and cfg.get("chart_stability_enabled", True)
                and candles_fn):
            try:
                candles = candles_fn(
                    p.pair_address, now - lookback * 60, now, token=p.token)
            except Exception as e:
                log(f"aviso: velas de scan de {p.symbol} fallaron: {e}")
        why = all_entry_reasons(cfg, p, check_onchain=True, candles=candles)
        age_h = (p.age_minutes / 60) if p.age_minutes is not None else float("nan")
        print(f"{p.symbol[:9]:<10}{p.price_usd:>13.6g}{p.liquidity_usd/1e3:>10.0f}k"
              f"{age_h:>6.0f}h{p.change_m5:>7.1f}{p.change_h1:>8.1f}"
              f"{p.buys_h1/max(p.sells_h1,1):>6.2f}  {'✅ COMPRA' if not why else ', '.join(why)}")


def cmd_demo(cfg, steps):
    global STATE_FILE, TRADES_FILE
    STATE_FILE = os.path.join(HERE, "demo_state.json")
    TRADES_FILE = os.path.join(HERE, "demo_trades.csv")
    for f in (STATE_FILE, TRADES_FILE):
        if os.path.exists(f):
            os.remove(f)
    s = State(cash=cfg["starting_cash_usd"])
    t = Trader(cfg, s, FakeFeed())
    now = time.time()
    market = {}
    for i in range(steps):
        market = t.step(now + i * 60)  # cada paso = 1 minuto simulado
    total = s.wins + s.losses
    print(f"\nDEMO ({steps} min simulados, datos FALSOS): equity ${t.equity(market):.2f}, "
          f"PnL realizado ${s.realized_pnl:+.2f}, {total} cierres, "
          f"win rate {100 * s.wins / total:.0f}%" if total else "\nDEMO: sin cierres")


def cmd_test_webhook():
    load_dotenv()
    payload = {"event": "test", "source": "memebot"}
    key_set = bool(os.environ.get("GROKBOT_WEBHOOK_KEY"))
    print(f"POST {grokbot_webhook_url()}")
    print(f"Authorization: {'Bearer ***' if key_set else '(sin GROKBOT_WEBHOOK_KEY)'}")
    ok, detail = post_grokbot_webhook(payload, timeout=5)
    if ok:
        print("webhook ok")
        return 0
    print(f"webhook falló: {detail}")
    return 1


def main():
    load_dotenv()
    ap = argparse.ArgumentParser(description="Paper trading de memecoins en Solana")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run"); r.add_argument("--once", action="store_true")
    sub.add_parser("scan"); sub.add_parser("report"); sub.add_parser("reset")
    sub.add_parser("test-webhook")
    d = sub.add_parser("demo"); d.add_argument("--steps", type=int, default=300)
    a = ap.parse_args()
    cfg = load_config()

    if a.cmd == "report":
        return cmd_report(cfg)
    if a.cmd == "scan":
        return cmd_scan(cfg)
    if a.cmd == "demo":
        return cmd_demo(cfg, a.steps)
    if a.cmd == "test-webhook":
        return cmd_test_webhook()
    if a.cmd == "reset":
        for f in (STATE_FILE, TRADES_FILE):
            if os.path.exists(f):
                os.remove(f)
        return print("Cartera reiniciada.")

    trader = Trader(cfg, State.load(cfg), DexScreener())
    log("PAPER TRADING — dinero ficticio, precios reales. Ctrl+C para parar.")
    while True:
        try:
            trader.step()
        except Exception as e:
            log(f"error en ciclo: {e}")
        if a.once:
            break
        try:
            time.sleep(cfg["loop_seconds"])
        except KeyboardInterrupt:
            break
    cmd_report(cfg)


if __name__ == "__main__":
    sys.exit(main())
