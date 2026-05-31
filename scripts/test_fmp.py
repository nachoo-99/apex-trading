"""Prueba rápida del módulo AI Research con FMP.

Escanea los 6 símbolos activos y muestra el score de cada uno.
No necesita Docker, Redis ni Postgres — solo la FMP_API_KEY en .env.

Uso:
    python scripts/test_fmp.py
"""

import asyncio
import sys
from pathlib import Path

# Asegura que el root del proyecto esté en el path
sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv
load_dotenv(Path(__file__).parent.parent / ".env")

from config import get_settings
from ai_research.catalyst_engine import CatalystEngine


SYMBOLS = ["AAPL", "MSFT", "SPY", "NVDA", "TTWO", "QQQ"]

BIAS_ICON = {"bullish": "[BULL]", "bearish": "[BEAR]", "neutral": "[FLAT]"}
ACTION_ICON = {"watch": "[WATCH]", "small_buy": "[BUY]", "avoid": "[AVOID]", "no_trade": "[SKIP]"}


async def main() -> None:
    settings = get_settings()

    fmp_key = settings.ai_research.fmp_api_key.get_secret_value()
    if not fmp_key:
        print("❌ FMP_API_KEY no encontrada en .env — abortando.")
        sys.exit(1)

    print(f"\n{'='*60}")
    print("  APEX AI Research — Test FMP")
    print(f"  Símbolos: {', '.join(SYMBOLS)}")
    print(f"  OpenAI: {'configurado' if settings.ai_research.openai_api_key.get_secret_value() else 'NO (usando scoring FMP)'}")
    print(f"{'='*60}\n")

    engine = CatalystEngine(settings)

    for symbol in SYMBOLS:
        print(f"Escaneando {symbol}...", end=" ", flush=True)
        try:
            report = await engine.scan_symbol(symbol)
            a = report.analysis
            mc = report.market_context
            fund = report.fundamentals

            bias_icon = BIAS_ICON.get(a.bias, "?")
            action_icon = ACTION_ICON.get(a.suggested_action, "?")

            print(f"OK\n")
            print(f"  {bias_icon} {symbol:6s}  score={a.catalyst_score:3d}  bias={a.bias:7s}  conf={a.confidence:.2f}  accion={a.suggested_action} {action_icon}")

            if mc:
                price = f"${mc.price}" if mc.price else "N/A"
                chg = f"{mc.change_pct:+.2f}%" if mc.change_pct else "N/A"
                sector = mc.sector or "N/A"
                print(f"  Mercado: precio={price}  cambio={chg}  sector={sector}  momentum={mc.sector_momentum}")

            if fund and fund.earnings_surprise is not None:
                print(f"  Earnings surprise: {fund.earnings_surprise:+.4f}")

            if a.key_reasons:
                print(f"  Razones: {' | '.join(a.key_reasons[:3])}")

            if a.risk_flags and a.risk_flags != ("fmp_only_no_openai",):
                print(f"  Flags:   {' | '.join(a.risk_flags[:2])}")

            print()

        except Exception as exc:
            print(f"ERROR — {exc}\n")

    print(f"{'='*60}")
    print("  Listo. Podés ver estos reportes en vivo en /catalyst cuando Docker corra.")
    print(f"{'='*60}\n")


if __name__ == "__main__":
    asyncio.run(main())
