# memebot — paper trading de memecoins en Solana

Dinero **ficticio**, precios **reales** (DexScreener + GeckoTerminal). No usa wallets ni firma transacciones.

GitHub Actions ejecuta un ciclo cada ~5 minutos (`.github/workflows/trade.yml`) y guarda la cartera en `state.json` y el historial en `trades.csv`.

- Ver resultados: abre `trades.csv` en GitHub, o en local `python3 memebot.py report`.
- Ajustar la estrategia: edita `config.json` y haz commit.
- Pausar: pestaña **Actions** → `paper-trade` → **Disable workflow**.
- Probar sin red: `python3 memebot.py demo`.
