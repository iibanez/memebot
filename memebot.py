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
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, asdict, field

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
    "min_age_minutes": 30,          # evita los primeros minutos (snipers / rugs)
    "max_age_hours": 72,
    "min_volume_h1_usd": 20000,
    "min_txns_h1": 150,
    "min_buy_sell_ratio_h1": 1.15,  # más compras que ventas en la última hora
    "min_change_m5_pct": 2.0,       # momentum de corto plazo
    "min_change_h1_pct": 5.0,
    "max_change_h1_pct": 150.0,     # no comprar velas ya verticales
    "cooldown_minutes": 360,        # no recomprar un token recién cerrado
    "cooldown_loss_minutes": 720,   # tras un stop / pérdida, esperar más

    # --- filtros on-chain / RugCheck (si la API falla, no se rechaza) ---
    "onchain_checks_enabled": True,
    "onchain_timeout_seconds": 4,
    "reject_mint_authority": True,
    "reject_freeze_authority": True,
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


def _parse_dexscreener_pair(p):
    try:
        if p.get("chainId") != "solana":
            return None
        created = p.get("pairCreatedAt") or 0
        age = (time.time() * 1000 - created) / 60000 if created else 1e9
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
# Filtros on-chain / RugCheck (stdlib, timeout corto, fallback si falla la API)
# ----------------------------------------------------------------------------
def _rpc_call(cfg, method, params):
    timeout = cfg.get("onchain_timeout_seconds", 4)
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    for url in cfg.get("solana_rpc_urls") or DEFAULT_CONFIG["solana_rpc_urls"]:
        data = http_json_or_none(url, timeout=timeout, data=payload)
        if data and "result" in data:
            return data["result"]
    return None


def fetch_mint_authorities(cfg, mint):
    """Devuelve {'mintAuthority', 'freezeAuthority', 'supply'} o None si no hay dato."""
    result = _rpc_call(cfg, "getAccountInfo", [mint, {"encoding": "jsonParsed"}])
    try:
        info = result["value"]["data"]["parsed"]["info"]
        return {
            "mintAuthority": info.get("mintAuthority"),
            "freezeAuthority": info.get("freezeAuthority"),
            "supply": float(info.get("supply") or 0),
            "decimals": int(info.get("decimals") or 0),
        }
    except (TypeError, KeyError, ValueError):
        return None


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
    return http_json_or_none(RUGCHECK_SUMMARY.format(mint=mint), timeout=timeout)


def fetch_rugcheck_report(cfg, mint):
    timeout = cfg.get("onchain_timeout_seconds", 4)
    return http_json_or_none(RUGCHECK_REPORT.format(mint=mint), timeout=timeout)


def onchain_reasons(cfg, mint, pair_address=""):
    """Motivos on-chain para NO comprar. Vacía = pasa o no se pudo comprobar."""
    if not cfg.get("onchain_checks_enabled", True):
        return []
    if not mint or str(mint).startswith("FAKE"):
        return []
    cache_key = (mint, pair_address)
    if cache_key in _ONCHAIN_CACHE:
        return list(_ONCHAIN_CACHE[cache_key])

    reasons = []
    timeout_note = []

    mint_info = fetch_mint_authorities(cfg, mint)
    report = None
    if mint_info is None:
        timeout_note.append("rpc mint")
    else:
        if cfg.get("reject_mint_authority", True) and mint_info.get("mintAuthority"):
            reasons.append("mint authority activa")
        if cfg.get("reject_freeze_authority", True) and mint_info.get("freezeAuthority"):
            reasons.append("freeze authority activa")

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
        log(f"aviso: on-chain incompleto para {mint[:8]} ({', '.join(timeout_note)}); no se rechaza por API caída")

    # únicos, en orden
    reasons = list(dict.fromkeys(reasons))
    _ONCHAIN_CACHE[cache_key] = list(reasons)
    return reasons


def all_entry_reasons(cfg, p: Pair, check_onchain=True):
    reasons = entry_reasons(cfg, p)
    if reasons or not check_onchain:
        return reasons
    reasons.extend(onchain_reasons(cfg, p.token, p.pair_address))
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

    @classmethod
    def load(cls, cfg):
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE) as f:
                data = json.load(f)
            data.setdefault("loss_cooldown", {})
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


def entry_reasons(cfg, p: Pair):
    """Lista de motivos por los que NO se compra (vacía = pasa el filtro)."""
    r = []
    if p.price_usd <= 0: r.append("sin precio")
    if p.liquidity_usd < cfg["min_liquidity_usd"]: r.append(f"liq ${p.liquidity_usd:,.0f}")
    if p.fdv_usd > cfg["max_fdv_usd"]: r.append(f"fdv ${p.fdv_usd:,.0f}")
    if p.age_minutes < cfg["min_age_minutes"]: r.append(f"muy nuevo {p.age_minutes:.0f}m")
    if p.age_minutes > cfg["max_age_hours"] * 60: r.append("muy viejo")
    if p.volume_h1 < cfg["min_volume_h1_usd"]: r.append(f"vol1h ${p.volume_h1:,.0f}")
    if p.buys_h1 + p.sells_h1 < cfg["min_txns_h1"]: r.append(f"txns {p.buys_h1 + p.sells_h1}")
    ratio = p.buys_h1 / max(p.sells_h1, 1)
    if ratio < cfg["min_buy_sell_ratio_h1"]: r.append(f"b/s {ratio:.2f}")
    if p.change_m5 < cfg["min_change_m5_pct"]: r.append(f"m5 {p.change_m5:+.1f}%")
    if not (cfg["min_change_h1_pct"] <= p.change_h1 <= cfg["max_change_h1_pct"]):
        r.append(f"h1 {p.change_h1:+.1f}%")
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
    def try_open(self, p: Pair, now):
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
        if self.shadow_webhook:
            try:
                notify_buy_webhook(buy_webhook_payload(p, trade_id, now))
            except Exception as e:
                log(f"aviso: webhook sombra no enviado: {e}")
        return True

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
            why = all_entry_reasons(cfg, p, check_onchain=check_onchain)
            if why:
                if not entry_reasons(cfg, p):
                    log(f"SKIP    {p.symbol:<10} on-chain: {', '.join(why)}")
                continue
            cands.append(p)
        cands.sort(key=score, reverse=True)
        for p in cands:
            if len(self.s.positions) >= cfg["max_open_positions"]:
                break
            self.try_open(p, now)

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
    for p in rows[:40]:
        why = all_entry_reasons(cfg, p, check_onchain=True)
        print(f"{p.symbol[:9]:<10}{p.price_usd:>13.6g}{p.liquidity_usd/1e3:>10.0f}k"
              f"{p.age_minutes/60:>6.0f}h{p.change_m5:>7.1f}{p.change_h1:>8.1f}"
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
