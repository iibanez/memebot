# memebot — paper trading de memecoins en Solana

Dinero **ficticio**, precios **reales** (DexScreener + GeckoTerminal). No usa wallets ni firma transacciones.

GitHub Actions ejecuta un ciclo cada ~5 minutos (`.github/workflows/trade.yml`) y guarda la cartera en `state.json` y el historial en `trades.csv`.

- **Ver tu saldo: abre [SALDO.md](SALDO.md)** (se actualiza en cada ciclo). Historial completo en `trades.csv`.
- Ajustar la estrategia: edita `config.json` y haz commit.
- Pausar: pestaña **Actions** → `paper-trade` → **Disable workflow**.
- Probar sin red: `python3 memebot.py demo`.

## Cómo se simulan las salidas
- **Stop loss (−20%) y trailing stop:** se simulan como órdenes programadas en el exchange. En cada ciclo el bot revisa las velas de 1 minuto (GeckoTerminal) desde la revisión anterior. Si el mínimo tocó el stop, vende a ese precio menos el deslizamiento. Si una vela **abrió** por debajo del stop (hueco), vende al precio de apertura, como pasaría en la realidad.
- **Take profit (+40%):** orden límite, se llena al precio pedido sin deslizamiento extra.
- Si una misma vela toca el stop y el take profit, se asume lo peor (stop).
- **Liquidez desplomada y tiempo máximo:** los decide el bot en cada revisión, con venta a mercado.
