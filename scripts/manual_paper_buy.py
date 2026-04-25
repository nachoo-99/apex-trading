from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = PROJECT_ROOT / ".env"
PAPER_API_BASE_URL = "https://paper-api.alpaca.markets"
DATA_API_BASE_URL = "https://data.alpaca.markets"
CONFIRMATION_TEXT = "CONFIRMAR"
MARGIN_FACTOR = Decimal("0.95")
CENT = Decimal("0.01")
FRACTIONAL_QTY_STEP = Decimal("0.000001")
TEST_ORDER_AMOUNT = Decimal("100.00")

ALLOCATIONS: list[tuple[str, Decimal]] = [
    ("YPF", Decimal("0.50")),
    ("AAPL", Decimal("0.125")),
    ("MSFT", Decimal("0.125")),
    ("NKE", Decimal("0.0833")),
    ("LULU", Decimal("0.0833")),
    ("TJX", Decimal("0.0834")),
]


class AlpacaPaperAbort(RuntimeError):
    """Raised when the script must stop before sending live requests."""


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Compra manual SOLO en Alpaca Paper."
    )
    parser.add_argument(
        "--test-aapl-100",
        action="store_true",
        help="Envia solo una compra de prueba por USD 100 en AAPL.",
    )
    return parser.parse_args()


def _load_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        raise AlpacaPaperAbort(f"No existe el archivo requerido: {path}")

    env: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        env[key.strip()] = value.strip()
    return env


def _require_env(env: dict[str, str], key: str) -> str:
    value = env.get(key, "").strip()
    if not value:
        raise AlpacaPaperAbort(f"Falta la variable de entorno {key} en {ENV_PATH}")
    return value


def _require_paper_mode(env: dict[str, str]) -> None:
    paper_flag = _require_env(env, "ALPACA_PAPER").lower()
    if paper_flag != "true":
        raise AlpacaPaperAbort(
            "ALPACA_PAPER debe ser exactamente true. Abortando para evitar live trading."
        )


def _auth_headers(env: dict[str, str]) -> dict[str, str]:
    return {
        "APCA-API-KEY-ID": _require_env(env, "ALPACA_API_KEY"),
        "APCA-API-SECRET-KEY": _require_env(env, "ALPACA_API_SECRET"),
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _request_json(
    method: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")

    request = urllib.request.Request(url=url, data=body, method=method.upper())
    for key, value in headers.items():
        request.add_header(key, value)

    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            content = response.read().decode("utf-8")
            return json.loads(content) if content else {}
    except urllib.error.HTTPError as exc:
        raw_body = exc.read().decode("utf-8", errors="replace")
        detail: dict[str, Any]
        try:
            detail = json.loads(raw_body) if raw_body else {}
        except json.JSONDecodeError:
            detail = {"message": raw_body}
        raise AlpacaPaperAbort(
            f"HTTP {exc.code} en {url}: {detail or {'message': exc.reason}}"
        ) from exc
    except urllib.error.URLError as exc:
        raise AlpacaPaperAbort(f"No se pudo conectar a {url}: {exc.reason}") from exc


def _request_json_with_status(
    method: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")

    request = urllib.request.Request(url=url, data=body, method=method.upper())
    for key, value in headers.items():
        request.add_header(key, value)

    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            content = response.read().decode("utf-8")
            parsed = json.loads(content) if content else {}
            return response.status, parsed
    except urllib.error.HTTPError as exc:
        raw_body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw_body) if raw_body else {}
        except json.JSONDecodeError:
            parsed = {"message": raw_body}
        return exc.code, parsed
    except urllib.error.URLError as exc:
        raise AlpacaPaperAbort(f"No se pudo conectar a {url}: {exc.reason}") from exc


def _decimal_money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _decimal_qty(value: Decimal) -> Decimal:
    return value.quantize(FRACTIONAL_QTY_STEP, rounding=ROUND_DOWN)


def _build_budget(cash: Decimal) -> Decimal:
    budget = _decimal_money(cash * MARGIN_FACTOR)
    if budget <= Decimal("0"):
        raise AlpacaPaperAbort("El cash disponible es insuficiente para operar.")
    return budget


def _build_plan(budget: Decimal) -> list[dict[str, Any]]:
    plan: list[dict[str, Any]] = []
    allocated = Decimal("0")

    for index, (symbol, weight) in enumerate(ALLOCATIONS):
        if index == len(ALLOCATIONS) - 1:
            amount = budget - allocated
        else:
            amount = _decimal_money(budget * weight)
            allocated += amount

        if amount <= Decimal("0"):
            raise AlpacaPaperAbort(f"El monto asignado para {symbol} es <= 0.")

        plan.append(
            {
                "symbol": symbol,
                "weight": weight,
                "amount": _decimal_money(amount),
            }
        )

    return plan


def _print_summary(cash: Decimal, budget: Decimal, plan: list[dict[str, Any]]) -> None:
    print("Compra manual SOLO Alpaca Paper", flush=True)
    print(f"Proyecto: {PROJECT_ROOT}", flush=True)
    print(f"Cash disponible: USD {cash:.2f}", flush=True)
    print(f"Presupuesto maximo (95%): USD {budget:.2f}", flush=True)
    print("", flush=True)
    print("Resumen de ordenes a enviar:", flush=True)
    for item in plan:
        pct = item["weight"] * Decimal("100")
        print(
            f"- {item['symbol']}: {pct:.2f}% -> USD {item['amount']:.2f}",
            flush=True,
        )


def _confirm_or_abort() -> None:
    user_input = input(f"\nEscribi exactamente {CONFIRMATION_TEXT} para continuar: ").strip()
    if user_input != CONFIRMATION_TEXT:
        raise AlpacaPaperAbort("Operacion cancelada por el usuario.")


def _get_account(headers: dict[str, str]) -> dict[str, Any]:
    return _request_json("GET", f"{PAPER_API_BASE_URL}/v2/account", headers)


def _get_asset(symbol: str, headers: dict[str, str]) -> dict[str, Any]:
    safe_symbol = urllib.parse.quote(symbol, safe="")
    return _request_json("GET", f"{PAPER_API_BASE_URL}/v2/assets/{safe_symbol}", headers)


def _get_latest_trade_price(symbol: str, headers: dict[str, str]) -> Decimal:
    safe_symbol = urllib.parse.quote(symbol, safe="")
    payload = _request_json(
        "GET",
        f"{DATA_API_BASE_URL}/v2/stocks/{safe_symbol}/trades/latest",
        headers,
    )
    trade = payload.get("trade") or {}
    price = trade.get("p")
    if price is None:
        raise AlpacaPaperAbort(f"No se pudo obtener precio actual para {symbol}.")
    decimal_price = Decimal(str(price))
    if decimal_price <= Decimal("0"):
        raise AlpacaPaperAbort(f"Precio invalido para {symbol}: {decimal_price}")
    return decimal_price


def _print_asset_info(asset: dict[str, Any]) -> None:
    print("[INFO] Asset consultado en Alpaca:", flush=True)
    print(f"  symbol: {asset.get('symbol')}", flush=True)
    print(f"  tradable: {asset.get('tradable')}", flush=True)
    print(f"  fractionable: {asset.get('fractionable')}", flush=True)
    print(f"  status: {asset.get('status')}", flush=True)
    print(f"  exchange: {asset.get('exchange')}", flush=True)


def _submit_notional_order(symbol: str, amount: Decimal, headers: dict[str, str]) -> tuple[int, dict[str, Any]]:
    payload = {
        "symbol": symbol,
        "notional": f"{amount:.2f}",
        "side": "buy",
        "type": "market",
        "time_in_force": "day",
    }
    return _request_json_with_status("POST", f"{PAPER_API_BASE_URL}/v2/orders", headers, payload)


def _submit_qty_order(symbol: str, qty: Decimal, headers: dict[str, str]) -> dict[str, Any]:
    payload = {
        "symbol": symbol,
        "qty": format(qty.normalize(), "f"),
        "side": "buy",
        "type": "market",
        "time_in_force": "day",
    }
    return _request_json("POST", f"{PAPER_API_BASE_URL}/v2/orders", headers, payload)


def _can_fallback_to_qty(status_code: int, response: dict[str, Any]) -> bool:
    if status_code not in {400, 403, 422}:
        return False
    message = json.dumps(response, ensure_ascii=True).lower()
    signals = (
        "notional",
        "fraction",
        "fractional",
        "qty",
        "requested asset is not fractionable",
    )
    return any(signal in message for signal in signals)


def _build_qty_for_amount(amount: Decimal, last_price: Decimal, fractionable: bool) -> Decimal:
    if fractionable:
        qty = _decimal_qty(amount / last_price)
    else:
        qty = Decimal(int((amount / last_price).to_integral_value(rounding=ROUND_DOWN)))
    if qty <= Decimal("0"):
        raise AlpacaPaperAbort(
            f"No hay presupuesto suficiente para comprar con qty calculada "
            f"(precio actual ~ USD {last_price})."
        )
    return qty


def _place_buy_order(symbol: str, amount: Decimal, headers: dict[str, str]) -> None:
    asset = _get_asset(symbol, headers)
    _print_asset_info(asset)
    if not asset.get("tradable", False):
        raise AlpacaPaperAbort(f"{symbol} no es tradable en Alpaca.")

    fractionable = bool(asset.get("fractionable", False))
    print(
        f"[INFO] Preparando orden {symbol} por USD {amount:.2f} "
        f"(fractionable={fractionable})",
        flush=True,
    )

    if not fractionable:
        last_price = _get_latest_trade_price(symbol, headers)
        qty = _build_qty_for_amount(amount, last_price, fractionable=False)
        order_response = _submit_qty_order(symbol, qty, headers)
        print(
            f"[OK] Orden enviada con qty entera: symbol={symbol} qty={qty} "
            f"price_ref={last_price} order_id={order_response.get('id')} "
            f"status={order_response.get('status')}",
            flush=True,
        )
        return

    status_code, notional_response = _submit_notional_order(symbol, amount, headers)
    if 200 <= status_code < 300:
        print(
            f"[OK] Orden enviada con notional: symbol={symbol} "
            f"order_id={notional_response.get('id')} status={notional_response.get('status')}",
            flush=True,
        )
        return

    if not _can_fallback_to_qty(status_code, notional_response):
        raise AlpacaPaperAbort(
            f"Alpaca rechazo la orden notional para {symbol}: "
            f"HTTP {status_code} {notional_response}"
        )

    last_price = _get_latest_trade_price(symbol, headers)
    qty = _build_qty_for_amount(amount, last_price, fractionable=True)
    order_response = _submit_qty_order(symbol, qty, headers)
    print(
        f"[OK] Orden enviada con qty fallback: symbol={symbol} qty={qty} "
        f"price_ref={last_price} order_id={order_response.get('id')} "
        f"status={order_response.get('status')}",
        flush=True,
    )


def _build_test_plan() -> list[dict[str, Any]]:
    return [
        {
            "symbol": "AAPL",
            "weight": Decimal("1.00"),
            "amount": TEST_ORDER_AMOUNT,
        }
    ]


def _execute_plan(plan: list[dict[str, Any]], headers: dict[str, str]) -> int:
    successes = 0
    failures = 0

    print("\n[INFO] Enviando ordenes SOLO a Alpaca Paper...", flush=True)
    for item in plan:
        try:
            _place_buy_order(item["symbol"], item["amount"], headers)
            successes += 1
        except AlpacaPaperAbort as exc:
            failures += 1
            print(
                f"[ERROR] No se pudo procesar {item['symbol']}: {exc}",
                flush=True,
            )

    print(
        f"\n[INFO] Resultado final: ok={successes} error={failures}. "
        "No se enviaron ventas.",
        flush=True,
    )
    return 0 if failures == 0 else 1


def main() -> int:
    try:
        args = _parse_args()
        env = _load_env_file(ENV_PATH)
        _require_paper_mode(env)
        headers = _auth_headers(env)

        if args.test_aapl_100:
            plan = _build_test_plan()
            print("Modo test inicial habilitado: compra unica de AAPL por USD 100.00", flush=True)
            _confirm_or_abort()
            return _execute_plan(plan, headers)

        account = _get_account(headers)
        cash = Decimal(str(account.get("cash", "0")))
        if cash <= Decimal("0"):
            raise AlpacaPaperAbort("La cuenta paper no tiene cash disponible.")

        budget = _build_budget(cash)
        plan = _build_plan(budget)
        _print_summary(cash, budget, plan)
        _confirm_or_abort()
        return _execute_plan(plan, headers)
    except AlpacaPaperAbort as exc:
        print(f"[ABORT] {exc}", flush=True)
        return 1
    except KeyboardInterrupt:
        print("\n[ABORT] Interrumpido por el usuario.", flush=True)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
