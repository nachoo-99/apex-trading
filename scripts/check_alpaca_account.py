from __future__ import annotations

import json
import traceback
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = PROJECT_ROOT / ".env"
PAPER_API_BASE_URL = "https://paper-api.alpaca.markets"


class AlpacaCheckAbort(RuntimeError):
    """Raised when the account check cannot continue safely."""


def _load_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        raise AlpacaCheckAbort(f"No existe el archivo requerido: {path}")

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
        raise AlpacaCheckAbort(f"Falta la variable de entorno {key} en {ENV_PATH}")
    return value


def _require_paper_mode(env: dict[str, str]) -> None:
    paper_flag = _require_env(env, "ALPACA_PAPER").lower()
    if paper_flag != "true":
        raise AlpacaCheckAbort(
            "ALPACA_PAPER debe ser exactamente true. Abortando para evitar live trading."
        )


def _import_sdk() -> dict[str, Any]:
    try:
        from alpaca.trading.client import TradingClient  # type: ignore[import-not-found]
        from alpaca.trading.enums import OrderSide, TimeInForce  # type: ignore[import-not-found]
        from alpaca.trading.requests import MarketOrderRequest  # type: ignore[import-not-found]
    except ImportError as exc:
        raise AlpacaCheckAbort(
            "alpaca-py no esta instalado en este entorno. "
            "Instalalo antes de correr este script."
        ) from exc

    return {
        "TradingClient": TradingClient,
        "OrderSide": OrderSide,
        "TimeInForce": TimeInForce,
        "MarketOrderRequest": MarketOrderRequest,
    }


def _print_field(name: str, value: Any) -> None:
    print(f"{name}: {value}", flush=True)


def _safe_getattr(obj: Any, name: str, default: Any = None) -> Any:
    try:
        return getattr(obj, name, default)
    except Exception:
        return default


def _resolve_base_url(client: Any) -> str:
    for attr in ("_base_url", "base_url", "url"):
        value = _safe_getattr(client, attr)
        if value:
            return str(value)
    return PAPER_API_BASE_URL


def _to_serializable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): _to_serializable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_to_serializable(item) for item in value]
    if hasattr(value, "model_dump"):
        try:
            return _to_serializable(value.model_dump())
        except Exception:
            pass
    if hasattr(value, "dict"):
        try:
            return _to_serializable(value.dict())
        except Exception:
            pass
    if hasattr(value, "__dict__"):
        try:
            return _to_serializable(vars(value))
        except Exception:
            pass
    return repr(value)


def _dump_json(value: Any) -> str:
    return json.dumps(_to_serializable(value), ensure_ascii=False, indent=2, sort_keys=True)


def _build_test_order(sdk: dict[str, Any]) -> Any:
    return sdk["MarketOrderRequest"](
        symbol="AAPL",
        notional=10,
        side=sdk["OrderSide"].BUY,
        time_in_force=sdk["TimeInForce"].DAY,
    )


def _call_validate_if_available(client: Any, order_request: Any) -> tuple[bool, Any]:
    for method_name in ("validate_order", "preview_order", "validate"):
        method = _safe_getattr(client, method_name)
        if callable(method):
            return True, method(order_request)
    return False, None


def _print_exception_details(exc: BaseException) -> None:
    _print_field("raw_exception_type", type(exc).__name__)
    _print_field("raw_exception", repr(exc))

    message = _safe_getattr(exc, "message")
    if message:
        _print_field("raw_exception_message", message)

    status_code = _safe_getattr(exc, "status_code")
    if status_code is not None:
        _print_field("raw_exception_status_code", status_code)

    error = _safe_getattr(exc, "error")
    if error is not None:
        _print_field("raw_exception_error", _dump_json(error))

    body = _safe_getattr(exc, "body")
    if body is not None:
        _print_field("raw_exception_body", _dump_json(body))

    response = _safe_getattr(exc, "response")
    if response is not None:
        _print_field("raw_exception_response", repr(response))

    _print_field("raw_exception_traceback", "".join(traceback.format_exception(exc)))


def main() -> int:
    try:
        env = _load_env_file(ENV_PATH)
        _require_paper_mode(env)
        sdk = _import_sdk()

        api_key = _require_env(env, "ALPACA_API_KEY")
        api_secret = _require_env(env, "ALPACA_API_SECRET")

        client = sdk["TradingClient"](
            api_key=api_key,
            secret_key=api_secret,
            paper=True,
        )

        _print_field("base_url", _resolve_base_url(client))
        _print_field("paper", True)

        account = client.get_account()
        _print_field("account.status", _safe_getattr(account, "status"))
        _print_field("trading_blocked", _safe_getattr(account, "trading_blocked"))
        _print_field("account_blocked", _safe_getattr(account, "account_blocked"))
        _print_field("trade_suspended_by_user", _safe_getattr(account, "trade_suspended_by_user"))
        _print_field("transfers_blocked", _safe_getattr(account, "transfers_blocked"))
        _print_field("shorting_enabled", _safe_getattr(account, "shorting_enabled"))
        _print_field("equity", _safe_getattr(account, "equity"))
        _print_field("cash", _safe_getattr(account, "cash"))
        _print_field("buying_power", _safe_getattr(account, "buying_power"))

        order_request = _build_test_order(sdk)
        _print_field("request_body", _dump_json(order_request))

        used_validate, validate_result = _call_validate_if_available(client, order_request)
        _print_field("validate_supported", used_validate)

        if used_validate:
            _print_field("validate_result", _dump_json(validate_result))
            _print_field("raw_exception", None)
            return 0

        print(
            "validate/dry-run no esta expuesto por este TradingClient; "
            "se intentara una orden minima REAL en Paper para capturar la respuesta.",
            flush=True,
        )
        try:
            order_response = client.submit_order(order_data=order_request)
            _print_field("order_attempt_result", _dump_json(order_response))
            _print_field("raw_exception", None)
        except Exception as exc:  # noqa: BLE001
            _print_exception_details(exc)

        return 0
    except AlpacaCheckAbort as exc:
        print(f"[ABORT] {exc}", flush=True)
        return 1
    except KeyboardInterrupt:
        print("\n[ABORT] Interrumpido por el usuario.", flush=True)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
