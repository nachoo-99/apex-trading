"""Try the Binance connector against the real demo account, end to end.

Buys a little BTC with simulated money, leaves a stop at the exchange, finds
both again from a second connection (as after a restart), cancels the stop,
lets a closer one trigger if the price allows it, and sells what it bought.

It needs neither the database nor Redis, so it can run beside the bot. Whatever
fails, it cancels its own orders and sells its own coins before leaving.

Run it with ``scripts/probar_binance_demo.sh``, which asks for the keys.
Exit codes: 0 all passed, 1 something failed, 3 Binance rejected the keys.
"""

from __future__ import annotations

import asyncio
import logging
import os
import resource
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import structlog

from connectors.base import AuthenticationError, OrderRejectedError
from connectors.binance import BinanceConnector
from models import Order, OrderStatus, OrderType, Side

if TYPE_CHECKING:
    from collections.abc import Callable

SYMBOL = "BTCUSDT"
SPEND = Decimal("50")  # simulated USDT
FAR_STOP = Decimal("0.95")
NEAR_STOP = Decimal("0.9999")
KEYS_REJECTED = 3


class CheckFailedError(Exception):
    """Binance answered, but not what the bot needs."""


def _ok(text: str) -> None:
    print(f"  OK   {text}", flush=True)


def _note(text: str) -> None:
    print(f"  --   {text}", flush=True)


def _fail(text: str) -> None:
    print(f"  MAL  {text}", flush=True)


def _expect(condition: bool, problem: str) -> None:
    if not condition:
        raise CheckFailedError(problem)


class DemoCheck:
    def __init__(
        self,
        make_connector: Callable[[], BinanceConnector],
        *,
        near_stop_seconds: float = 60.0,
        poll_seconds: float = 2.0,
    ) -> None:
        self._make_connector = make_connector
        self._near_stop_seconds = near_stop_seconds
        self._poll_seconds = poll_seconds
        self._broker = make_connector()
        self._sent: list[UUID] = []  # every order of this run, landed or not

    async def run(self) -> int:
        try:
            await self._broker.connect()
        except AuthenticationError as exc:
            _fail(str(exc))
            return 1 if "HTTP 451" in str(exc) else KEYS_REJECTED
        except Exception as exc:
            _fail(f"no pude conectar: {exc!r}")
            return 1
        _ok("Binance aceptó las claves de la demo")
        passed = False
        try:
            await self._check()
            passed = True
        except AuthenticationError as exc:
            _fail(f"{exc}. ¿La clave tiene permiso de trading spot?")
        except Exception as exc:
            _fail(str(exc) or repr(exc))
        finally:
            passed = await self._clean_up() and passed
            await self._broker.disconnect()
        return 0 if passed else 1

    async def _check(self) -> None:
        account = await self._broker.get_equity()
        _ok(f"saldo simulado: {account.buying_power:.2f} USDT disponibles")
        _expect(account.buying_power >= SPEND, f"hacen falta {SPEND} USDT simulados para la prueba")

        bars = await self._broker.get_historical_bars(SYMBOL, 60)
        _expect(len(bars) == 60, f"pedí 60 velas y llegaron {len(bars)}")
        age = (datetime.now(tz=UTC) - bars[-1].bucket_end).total_seconds()
        _expect(age < 300, f"la última vela tiene {age:.0f} segundos")
        _ok("60 velas de 1 minuto, al día")

        price = await self._live_price()
        _ok(f"precios en vivo: BTC a {price:.2f} USDT")

        held_before = await self._held(self._broker)
        if held_before:
            _note(f"la cuenta ya tenía {held_before} BTC comprados por el bot: no los toco")

        buy = await self._send(Side.BUY, OrderType.MARKET, SPEND / price)
        _expect(buy.status == OrderStatus.FILLED, f"la compra quedó en estado {buy.status}")
        quantity, paid = buy.filled_quantity, buy.average_fill_price
        assert paid is not None
        _ok(f"compra: {quantity} BTC a {paid:.2f} con la comisión incluida")
        _expect(
            await self._held(self._broker) == held_before + quantity,
            "la posición no coincide con lo comprado",
        )

        stop = await self._send(Side.SELL, OrderType.STOP, quantity, stop=price * FAR_STOP)
        _expect(stop.status == OrderStatus.SUBMITTED, f"el stop quedó en estado {stop.status}")
        _ok(f"stop STOP_LOSS cargado en Binance a {price * FAR_STOP:.2f}")

        await self._check_after_restart(stop, held_before + quantity)

        assert stop.broker_order_id is not None
        _expect(await self._broker.cancel_order(stop.broker_order_id), "no pude cancelar el stop")
        _ok("stop cancelado")

        exit_order = await self._try_near_stop(quantity)
        if exit_order is None:
            exit_order = await self._send(Side.SELL, OrderType.MARKET, quantity)
            _expect(
                exit_order.status == OrderStatus.FILLED,
                f"la venta quedó en estado {exit_order.status}",
            )
        received = exit_order.average_fill_price
        assert received is not None
        _expect(
            await self._held(self._broker) == held_before, "quedó una posición abierta al final"
        )
        _ok(
            f"venta a {received:.2f}; resultado simulado de la vuelta completa: "
            f"{(received - paid) * quantity:.2f} USDT"
        )

    async def _live_price(self) -> Decimal:
        stream = self._broker.stream_prices([SYMBOL])
        try:
            async with asyncio.timeout(30):
                for _ in range(3):
                    quote = await anext(stream)
        except TimeoutError:
            raise CheckFailedError("no llegaron precios en vivo en 30 segundos") from None
        finally:
            await stream.aclose()  # type: ignore[attr-defined]
        return quote.last

    async def _check_after_restart(self, stop: Order, expected: Decimal) -> None:
        """A new connector remembers nothing: it must learn it from Binance."""
        fresh = self._make_connector()
        await fresh.connect()
        try:
            found = await fresh.get_order_by_client_id(stop.client_order_id)
            _expect(
                found is not None and found.status == OrderStatus.SUBMITTED,
                "después de reconectar no encontré el stop",
            )
            _expect(await self._held(fresh) == expected, "después de reconectar cambió la posición")
        finally:
            await fresh.disconnect()
        _ok("al reconectar de cero encuentra la posición y el stop")

    async def _try_near_stop(self, quantity: Decimal) -> Order | None:
        """Wait for a stop just below the price to trigger. None if it didn't."""
        price = await self._live_price()
        try:
            stop = await self._send(Side.SELL, OrderType.STOP, quantity, stop=price * NEAR_STOP)
        except OrderRejectedError as exc:
            _note(f"no pude probar un stop pegado al precio: {exc}")
            return None
        _note(f"espero hasta {self._near_stop_seconds:.0f} s a que salte un stop pegado al precio")
        waited = 0.0
        while waited < self._near_stop_seconds:
            await asyncio.sleep(self._poll_seconds)
            waited += self._poll_seconds
            if await self._is_filled(stop):
                break
        assert stop.broker_order_id is not None
        if not await self._broker.cancel_order(stop.broker_order_id):
            filled = await self._broker.get_order_by_client_id(stop.client_order_id)
            if filled is not None and filled.status == OrderStatus.FILLED:
                _ok("el stop saltó solo y vendió")
                return filled
            raise CheckFailedError("el stop no se pudo cancelar y tampoco vendió")
        _note("el precio no bajó hasta el stop en ese tiempo; no es un error")
        return None

    async def _is_filled(self, order: Order) -> bool:
        found = await self._broker.get_order_by_client_id(order.client_order_id)
        return found is not None and found.status == OrderStatus.FILLED

    async def _send(
        self, side: Side, order_type: OrderType, quantity: Decimal, *, stop: Decimal | None = None
    ) -> Order:
        order = Order(
            client_order_id=uuid4(),
            symbol=SYMBOL,
            side=side,
            order_type=order_type,
            quantity=quantity,
            stop_price=stop,
        )
        self._sent.append(order.client_order_id)
        return await self._broker.place_order(order)

    async def _held(self, broker: BinanceConnector) -> Decimal:
        positions = await broker.get_positions()
        return sum((p.quantity for p in positions if p.symbol == SYMBOL), Decimal(0))

    async def _clean_up(self) -> bool:
        """Leave nothing of this run open. Asks Binance what really landed."""
        left = Decimal(0)
        try:
            for client_id in self._sent:
                order = await self._broker.get_order_by_client_id(client_id)
                if order is None:
                    continue
                if order.status in {OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED}:
                    assert order.broker_order_id is not None
                    await self._broker.cancel_order(order.broker_order_id)
                    order = await self._broker.get_order_by_client_id(client_id) or order
                left += order.filled_quantity if order.side == Side.BUY else -order.filled_quantity
            if left > 0:
                await self._send(Side.SELL, OrderType.MARKET, left)
                _note(f"vendí los {left} BTC simulados que habían quedado de la prueba")
        except Exception as exc:
            _fail(f"no pude cerrar todo, revisá órdenes y saldo en la web de la demo: {exc}")
            return False
        return True


def main() -> int:
    os.environ.setdefault("APEX_PROFILE", "binance-demo")
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR))
    print("Prueba con la cuenta demo de Binance (plata simulada)", flush=True)
    try:
        code = asyncio.run(DemoCheck(BinanceConnector).run())
    except KeyboardInterrupt:  # run() has already cleaned up
        print("RESULTADO: prueba cortada")
        return 130
    memory_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    print(f"  --   memoria máxima de la prueba: {memory_mb:.0f} MB")
    print("RESULTADO: todo bien" if code == 0 else "RESULTADO: falló, ver la línea MAL")
    return code


if __name__ == "__main__":
    sys.exit(main())
