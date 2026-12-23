# Cerebro: un solo inversor

Le das un capital y decide solo cuánto tener en acciones, bonos, oro, Bitcoin y efectivo. Es **una sola cuenta**: adentro usa varias reglas a la vez, suma lo que pide cada una y hace una sola compra. El objetivo es crecer a largo plazo sin caer más de 30%. **Corre en simulación, con USD 10.000 inventados.** También puede mandar las mismas órdenes a la cuenta de práctica de Alpaca ([cómo](#cuenta-de-práctica-de-alpaca)), nunca a una con plata real.

## Reglas

| Parte | Fondo | Tope |
| --- | --- | --- |
| Acciones | SPY | 54% |
| Bonos del Tesoro | IEF | 18% |
| Oro | GLD | 18% |
| Bitcoin | BTC/USD | 10% |
| Efectivo con interés | BIL | lo que queda |

| Regla | Peso | Qué pide |
| --- | --- | --- |
| Reparto | 50% | Una vez por mes: el tope de cada parte, o la mitad si está abajo de su promedio de 200 días |
| Tendencia | 50% | Todos los días: el tope si vale más que hace 250 ruedas y nada si vale menos, entrando y saliendo en 25 pasos (Chan, *Algorithmic Trading*, Ejemplo 6.1) |
| Activas | 0% | Se suman acá cuando una pase el backtesting ([BACKTEST.md](BACKTEST.md)) |

- **Mitad y mitad, fijo.** No se eligió por cuál ganó más: eso sería acomodar el pasado.
- **Seguro sobre toda la cuenta** (Chan, capítulo 8): lo que piden las reglas se multiplica por `min(1; 4,83 × (30% − caída) / (1 − caída))`. Empieza a achicar cerca de 12% de caída desde el máximo. Al 30% vende lo que quede y no compra hasta que una persona lo rearme. El 4,83 es medio Kelly, medido solo con 2002 a 2012.
- Decide con el cierre de un día y opera al siguiente. No mueve diferencias menores a 2% de la cuenta, salvo para cerrar una posición.
- Sin plata prestada ni ventas en corto. Cada operación paga 0,05%, y 0,25% en Bitcoin.
- El precio de Bitcoin es el de las 16:00 de Nueva York, cuando cierra la bolsa.

Las reglas están en `cerebro/engine.py`. Cambiarlas para que el pasado dé mejor invalida la medición.

## Qué dio en el pasado

Medido con el mismo código que corre todos los días:

| | Por año | Caída máxima | Sharpe |
| --- | --- | --- | --- |
| **La cuenta, noviembre de 2015 a 2026** | 14,8% | 16,8% | 1,11 |
| Solo con reparto | 15,2% | 18,4% | 1,15 |
| Solo con tendencia | 14,2% | 19,2% | 1,04 |
| Bolsa (SPY) | 13,7% | 33,7% | 0,68 |
| **La cuenta, 2022 a 2026** | 9,3% | 13,9% | 0,52 |
| Bolsa (SPY) | 10,4% | 24,5% | 0,43 |

Con costos tres veces mayores, el primer tramo da 14,7%.

- **Lo que suma juntar las reglas es una caída algo menor, no más ganancia.**
- **No hay que esperar que se repita el 14,8%.** Son once años de Bitcoin subiendo muchísimo. Sin Bitcoin, estas reglas dieron cerca de 8,4% por año entre 2002 y 2026.
- La tendencia no pasa la prueba de azar que exige Chan, y del reparto no está demostrado que agregue ganancia. La tendencia tampoco protege en caídas rápidas, como las de 1987 y 2020.
- Una caída pasada no limita la futura: un salto de un día para el otro puede pasar el 30%.

```bash
python3 scripts/download_daily_bars.py --out daily SPY IEF GLD BTC-USD ^IRX
python -m scripts.backtest_cerebro --data daily   # --years, --start 2022-01-03, --cost 3
```

De dónde salió el reparto: [recomendación original](https://claude.ai/artifact/M2mKQtwYcGtiUoaHVvnPzi).

## Uso, dentro de la VM

```bash
cd /opt/apex-trading && sudo git pull
sudo bash scripts/cerebro.sh instalar
```

Si ya estaba corriendo, no hay que reinstalar: con el `git pull` sigue la misma cuenta con las reglas nuevas.

El primer día solo anota el punto de partida y compra al cierre siguiente. Después corre solo dos veces por día; la segunda cubre a la primera si falló. No toca el bot: comparte las claves de Alpaca y de Telegram del `.env`, y nada más.

| Para | Comando |
| --- | --- |
| Ver cómo va | `sudo bash scripts/cerebro.sh estado` |
| Ver además qué pide cada regla | `sudo bash scripts/cerebro.sh detalle` |
| Volver a invertir después del freno | `sudo bash scripts/cerebro.sh rearmar` |
| Apagarlo sin borrar la historia | `sudo bash scripts/cerebro.sh quitar` |
| Ver si falló alguna vez | `journalctl -t apex-cerebro --since yesterday` |

Al rearmar, el 30% se cuenta de nuevo desde la plata de ese día. Si antes cayó 30%, otro 30% deja la cuenta 51% abajo del máximo original.

Con Telegram configurado avisa cuando opera, cuando salta el freno y cuando no puede correr. Su estado entra en el backup cifrado de cada 2 horas.

## Cuenta de práctica de Alpaca

Sirve para ver si las órdenes se cumplen como supone la simulación, con plata ficticia:

```bash
sudo bash scripts/cerebro.sh practica
```

- Usa las mismas reglas. Mira los cierres del día anterior y opera una vez por rueda, en los últimos 20 minutos. Vende primero y compra después. Lo que sobra va a BIL, salvo un colchón de 0,5%.
- Usa **todo el saldo de la cuenta de práctica**, que puede ser distinto de los USD 10.000 de la simulación. Por eso `estado` compara las dos en porcentaje, sobre los mismos días.
- La cuenta tiene que ser solo del inversor. Si encuentra otra posición, por ejemplo una compra de prueba, no opera y avisa cuál es.
- Nunca pide prestado ni manda dos veces la misma orden: cada parte tiene como máximo una compra y una venta por día.
- Si falla, reintenta a los 10 minutos con lo que Alpaca diga que hay.
- **No puede usar plata real.** La dirección de la cuenta de práctica está fija en `cerebro/practice.py`, sin opción para cambiarla, y además exige `ALPACA_PAPER=true`.
- Si reiniciás la cuenta de práctica en Alpaca, borrá `/var/lib/apex-cerebro/practica.json`: si no, el cambio de saldo parece una ganancia o una caída.
- `quitar` apaga la simulación y la práctica. No vende lo comprado.

## Diferencias con la plata real

- La simulación opera siempre al precio de cierre exacto y con fracciones. La cuenta de práctica opera minutos antes, a precios de mercado, pero tampoco refleja demoras ni órdenes grandes.
- No descuenta impuestos ni comisiones propias del broker.
- El seguro actúa al cierre siguiente: en un derrumbe de un día no evita esa caída.
