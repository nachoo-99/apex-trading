from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from ai_research import CatalystEngine
from config import get_settings
from monitoring import configure_logging


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scan de catalizadores con AI Research para APEX Trading."
    )
    parser.add_argument("--today", action="store_true", help="Escanea earnings de hoy.")
    parser.add_argument("--week", action="store_true", help="Escanea earnings de esta semana.")
    parser.add_argument("--symbol", help="Analiza un simbolo puntual.")
    parser.add_argument(
        "--json",
        action="store_true",
        help="Imprime salida JSON compacta en lugar de texto legible.",
    )
    return parser.parse_args()


async def _run() -> int:
    args = _parse_args()
    if not any((args.today, args.week, args.symbol)):
        print("Usa --today, --week o --symbol TICKER.", flush=True)
        return 1

    settings = get_settings()
    configure_logging(settings.app)
    if not settings.ai_research.enabled:
        print(
            "AI Research esta deshabilitado. Configura AI_RESEARCH_ENABLED=true para usar este script.",
            flush=True,
        )
        return 1

    engine = CatalystEngine(settings)
    if args.symbol:
        reports = (await engine.scan_symbol(args.symbol),)
    elif args.week:
        reports = await engine.scan_week()
    else:
        reports = await engine.scan_today()

    if args.json:
        print(json.dumps([report.as_dict() for report in reports], indent=2), flush=True)
        return 0

    if not reports:
        print("No se encontraron oportunidades para el criterio solicitado.", flush=True)
        return 0

    for report in reports:
        print("=" * 72, flush=True)
        print(
            f"{report.symbol} | score={report.analysis.catalyst_score} "
            f"| bias={report.analysis.bias} "
            f"| confidence={report.analysis.confidence:.2f} "
            f"| action={report.analysis.suggested_action}",
            flush=True,
        )
        verified = (
            "VERIFICADO"
            if any(source.verified for source in report.sources)
            else "NO VERIFICADO"
        )
        print(f"Estado de fuentes: {verified}", flush=True)
        official_sources = [
            source for source in report.sources
            if source.verified and source.source_type.value == "OFFICIAL"
        ]
        if official_sources:
            official = official_sources[0]
            print(
                f"Fuente oficial usada: {official.label} | {official.source_url}",
                flush=True,
            )
        if report.analysis.reason:
            print(f"Razon de descarte/politica: {report.analysis.reason}", flush=True)
        if report.earnings is not None:
            print(
                f"Earnings: {report.earnings.report_date.isoformat()} "
                f"({report.earnings.when})",
                flush=True,
            )
        if report.market_context is not None:
            print(
                f"Market: price={report.market_context.price} "
                f"change_pct={report.market_context.change_pct} "
                f"volume={report.market_context.volume} "
                f"premarket_gap_pct={report.market_context.premarket_gap_pct}",
                flush=True,
            )
            print(
                f"Sector: {report.market_context.sector} "
                f"({report.market_context.sector_reference_symbol}) "
                f"momentum={report.market_context.sector_momentum}",
                flush=True,
            )
        if report.fundamentals is not None:
            print(
                f"Fundamentals: eps_est={report.fundamentals.eps_estimate} "
                f"eps_real={report.fundamentals.eps_actual} "
                f"rev_est={report.fundamentals.revenue_estimate} "
                f"rev_real={report.fundamentals.revenue_actual} "
                f"surprise={report.fundamentals.earnings_surprise}",
                flush=True,
            )
        print("Reasons:", flush=True)
        for reason in report.analysis.key_reasons:
            print(f"- {reason}", flush=True)
        print("Risk flags:", flush=True)
        if report.analysis.risk_flags:
            for flag in report.analysis.risk_flags:
                print(f"- {flag}", flush=True)
        else:
            print("- none", flush=True)
        print("Recent news:", flush=True)
        if report.news:
            for item in report.news[:5]:
                print(
                    f"- {item.timestamp.isoformat()} | {item.source} | {item.headline}",
                    flush=True,
                )
        else:
            print("- none", flush=True)
    print("=" * 72, flush=True)
    print("Analisis solamente. No se ejecutaron ordenes.", flush=True)
    return 0


def main() -> int:
    try:
        return asyncio.run(_run())
    except KeyboardInterrupt:
        print("\nInterrumpido.", flush=True)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
