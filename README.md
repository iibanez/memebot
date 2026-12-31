# memebot — paper trading de memecoins en Solana

Dinero **ficticio**, precios **reales** (DexScreener + GeckoTerminal). No usa wallets ni firma transacciones.

GitHub Actions ejecuta un ciclo cada ~5 minutos (`.github/workflows/trade.yml`) y guarda la cartera en `state.json` y el historial en `trades.csv`.

- **Ver tu saldo: abre [SALDO.md](SALDO.md)** (se actualiza en cada ciclo). Historial completo en `trades.csv`.
- Historial anterior archivado: [trades_archive_pre_binding_2026-12-22.csv](trades_archive_pre_binding_2026-12-22.csv) y [trades_archive_2026-12-28.csv](trades_archive_2026-12-28.csv).
- Ajustar la estrategia: edita `config.json` y haz commit.
- Pausar: pestaña **Actions** → `paper-trade` → **Disable workflow**.
- Probar sin red: `python3 memebot.py demo`.
- Probar el webhook sombra: `python3 memebot.py test-webhook`.

## Filtros de entrada (edad, liquidez/mcap y gráfico)
Antes de mirar on-chain, el bot exige:
- **Edad mínima** `min_age_minutes` (20 por defecto; también `MIN_AGE_MINUTES`). No entra en el lanzamiento: el par tiene que llevar al menos 20 minutos vivo. Si DexScreener no trae `pairCreatedAt`, el candidato se **rechaza** (fail-closed), para que un token recién creado no se cuele.
- **Liquidez / market cap** ≥ `min_liquidity_to_mcap_pct` (5% por defecto). Usa `liquidity.usd` y `fdv` (o `marketCap` si no hay fdv) de DexScreener. Si falta el market cap o es 0, se rechaza (`sin market cap`). Un rechazo sale como `liq/mcap 3.2%`.
- **Anti-crash / estabilidad del gráfico** (fuentes públicas ya usadas, sin APIs de pago):
  - DexScreener `priceChange.h6` ≤ `max_dump_h6_pct` (−25%): el gráfico se desplomó en 6 h, aunque m5/h1 reboten.
  - DexScreener `priceChange.h24` ≤ `max_dump_h24_pct` (−40%).
  - Velas de 1 minuto de GeckoTerminal: si el precio actual está ≥ `max_drawdown_from_high_pct` (20%) por debajo del máximo de los últimos `chart_lookback_minutes` (60), se rechaza. Así no se compra un rebote después de una caída violenta.
- El resto de filtros de liquidez, volumen, ratio compra/venta y momentum m5/h1 se mantienen.

Los umbrales viven en `config.json`. En el log del ciclo, un rechazo de mercado o de gráfico sale como `SKIP  SÍMBOLO  motivo`.

## Filtros on-chain
Además de liquidez, edad y momentum, el bot rechaza un candidato si detecta:
- **mint authority** o **freeze authority** activa (RPC `getAccountInfo`);
- **Token-2022** con extensión `transferFeeConfig`, `transferHook` o `permanentDelegate` (`reject_token2022_hooks`, activo por defecto). Se lee del mint parsed; metadata u otras extensiones no bloquean;
- **concentración** excesiva: un holder > `max_single_holder_pct` (25%) o top-10 > `max_top10_holder_pct` (60%), excluyendo LP/AMM, lockers y burn;
- **RugCheck** con `score_normalised` > `max_rugcheck_score` (40), flag `rugged`, o un riesgo `danger` distinto de *Low Liquidity* (la liquidez ya se filtra con DexScreener).

Usa la API pública `https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary` y, si hace falta, el report completo y el RPC de Solana. Timeout corto y **un reintento** ante timeout, 429 o 5xx. Con `onchain_fail_closed` (true por defecto), si mint/freeze, RugCheck o holders **no se pueden comprobar**, el candidato se rechaza (`on-chain incompleto: …`) y no se compra. Pon `onchain_fail_closed` en false para el comportamiento antiguo (fail-open). `scan` muestra el rechazo on-chain junto al resto de filtros.

## Honeypot / vendibilidad
Antes de comprar, el bot pide un **quote de venta** (solo lectura, sin wallet ni firma) a Jupiter, API pública sin clave: `https://api.jup.ag/swap/v2/order`. El tamaño es `position_size_usd / precio`, pasado a unidades raw con los decimals del mint. Primero token → SOL; si no hay ruta, token → USDC.

Se rechaza el candidato si:
- no hay ruta de venta (`honeypot sin ruta de venta`);
- el impacto de precio de la venta supera `max_sell_price_impact_pct` (10% por defecto);
- el USD cotizado al vender queda por debajo de `min_sell_quote_pct` (85% del tamaño de la posición).

Si el quote no se puede obtener (timeout, 429, API caída) y `onchain_fail_closed` está activo, tampoco se compra. El chequeo se puede apagar con `honeypot_check_enabled`. En el log: `SKIP  SÍMBOLO  honeypot: …`.

Jupiter keyless limita a ~0.5 peticiones/s (30/min). El bot espera `jupiter_min_interval_seconds` (2.1 s) entre quotes. En GitHub Actions, si muchos candidatos pasan el resto de filtros, el ciclo puede alargarse o recibir 429; en ese caso el fail-closed evita comprar a ciegas.

## Cómo se simulan las salidas
- **Stop loss (−20%) y trailing stop:** se simulan como órdenes programadas. El trailing se activa al +18% y sigue el máximo a un 10%. En cada ciclo el bot revisa las velas de 1 minuto (GeckoTerminal). Si el mínimo tocó el stop, vende a ese precio menos el deslizamiento. Si la vela **abrió** por debajo del stop, o el **cierre** quedó más de 8 puntos por debajo, vende al precio de apertura/cierre (hueco).
- **Take profit (+25%):** orden límite, se llena al precio pedido sin deslizamiento extra.
- Si una misma vela toca el stop y el take profit, se asume lo peor (stop).
- **Liquidez desplomada y tiempo máximo:** los decide el bot en cada revisión, con venta a mercado.
- Tras cerrar, no recompra el mismo mint durante 6 h (`cooldown_minutes`); si la salida fue pérdida, 12 h (`cooldown_loss_minutes`).

El take profit bajó de 40% a 25% y el trailing se estrechó porque, en las 25 operaciones cerradas, muchos ganadores llegaban a +20–30% y el trailing ancho devolvía casi todo el beneficio. El stop se mantiene en −20% porque varios trades ganadores primero perforaban −15/−19%.

## Webhook sombra (Grok Bot)
Si el juez X vinculante **no** está activo, en cada compra simulada el bot envía un POST JSON no bloqueante (timeout 5 s) a `GROKBOT_WEBHOOK_URL` (por defecto el automation de Grok Bot). Si existe `GROKBOT_WEBHOOK_KEY` en el entorno o en `.env`, añade `Authorization: Bearer …`. Si falta la clave o el HTTP falla, la compra **sigue igual**.

1. En GitHub: Settings → Secrets → `GROKBOT_WEBHOOK_KEY` (y opcionalmente `GROKBOT_WEBHOOK_URL`). El workflow ya las inyecta.
2. En el EC2: exporta las mismas variables o ponlas en `.env`.
3. Comprueba con `python3 memebot.py test-webhook`.

## Juez X vinculante (pre-buy)
Cuando `GROKBOT_WEBHOOK_KEY` está definida (la URL usa `GROKBOT_WEBHOOK_URL` o el webhook por defecto) y `X_JUDGE_BINDING` no es `false` (por defecto `true`), el bot consulta a Grok Bot **antes** de comprar, después de los filtros de mercado y on-chain:

1. POST `event: "pre_buy"` con un `request_id` único.
2. Grok Bot busca en X y publica un JSON de veredicto en [Issue #3](https://github.com/iibanez/memebot/issues/3).
3. El bot sondea los comentarios (solo acepta los de `@iibanez`) hasta `X_JUDGE_TIMEOUT_SEC` (90 s).
4. `approve` → relee el precio en DexScreener y compra si no subió más de `X_JUDGE_MAX_DRIFT_PCT` (15%). No reenvía el webhook sombra post-compra.
5. `veto` → no compra y aplica el cooldown normal (360 min).
6. Timeout o fallo del webhook → no compra (fail-closed) salvo `X_JUDGE_FAIL_OPEN=true`. Como máximo `X_JUDGE_MAX_PER_CYCLE` (2) consultas por ciclo, para no agotar el timeout de 5 min de GitHub Actions.
