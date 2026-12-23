# Cerebro: el reparto entre agresivo y pasivo

Reparte la cuenta entre acciones, bonos, oro, Bitcoin y efectivo, y baja el riesgo cuando el mercado viene cayendo. El objetivo es crecer a largo plazo sin caer más de 30%. **Corre en simulación, con USD 10.000 inventados.** No tiene código para mandar órdenes a un broker.

Por qué este reparto, qué ganó y cuánto cayó en el pasado: [recomendación completa](https://claude.ai/artifact/M2mKQtwYcGtiUoaHVvnPzi). Una caída pasada no limita la futura.

## Reglas

| Parte | Fondo | Arriba de su promedio de 200 días | Abajo |
| --- | --- | --- | --- |
| Acciones | SPY | 54% | 27% |
| Bonos del Tesoro | IEF | 18% | 9% |
| Oro | GLD | 18% | 9% |
| Bitcoin | BTC/USD | 10% | 5% |
| Efectivo con interés | BIL | lo que queda | lo que queda |

- **Una vez por mes** decide cada parte por separado con el último cierre del mes, y opera al cierre siguiente.
- **Todos los días** mira el freno. Si la cuenta cae 25% desde su máximo, al próximo cierre vende todo y no compra hasta que una persona lo rearme.
- Cada compra o venta paga 0,05%, y 0,25% en Bitcoin.
- El precio de Bitcoin es el de las 16:00 de Nueva York, cuando cierra la bolsa.
- La estrategia de tendencia corre aparte, con su propia plata simulada: [TENDENCIA.md](TENDENCIA.md).
- La parte activa está en 0% hasta que una estrategia pase el backtesting ([BACKTEST.md](BACKTEST.md)).

## Por qué 10% en Bitcoin

Es la forma de sumar riesgo que mejor salió, sin pedir plata prestada. Con precios desde septiembre de 2015:

| | Ganancia por año | Caída máxima |
| --- | --- | --- |
| Sin Bitcoin | 9,1% | 16% |
| **Con 10%** | **15,9%** | **19%** |
| Con 20% | 22,7% | 25% |
| Todo en la bolsa (SPY) | 14,1% | 34% |

**No hay que esperar que se repita.** Son once años de una moneda que subió muchísimo, y sola llegó a caer 83%. En 1.000 décadas simuladas sin ese crecimiento, la ganancia típica es de 8% a 10% por año y el freno salta en 15% a 20% de ellas. Con 20% en Bitcoin salta en más del 70%. Un Bitcoin que se hundiera junto con la bolsa en una crisis como la de 2008 llevaría la caída cerca del 30%.

Las reglas están en `cerebro/engine.py`. Cambiarlas para que el pasado dé mejor invalida la medición.

## Uso, dentro de la VM

```bash
cd /opt/apex-trading && sudo git pull
sudo bash scripts/cerebro.sh instalar
```

Si ya corría sin Bitcoin, no hay que reinstalar: con el `git pull` lo suma en el próximo cierre.

El primer día solo anota el punto de partida y compra al cierre siguiente. Después corre solo dos veces por día; la segunda cubre a la primera si falló. No toca el bot: comparte las claves de Alpaca y de Telegram del `.env`, y nada más.

| Para | Comando |
| --- | --- |
| Ver cómo va | `sudo bash scripts/cerebro.sh estado` |
| Volver a invertir después del freno | `sudo bash scripts/cerebro.sh rearmar` |
| Apagarlo sin borrar la historia | `sudo bash scripts/cerebro.sh quitar` |
| Ver si falló alguna vez | `journalctl -t apex-cerebro --since yesterday` |

Al rearmar, el 25% se cuenta de nuevo desde la plata de ese día. Si antes cayó 25%, otro 25% deja la cuenta 44% abajo del máximo original.

Con Telegram configurado avisa cuando opera, cuando salta el freno y cuando no puede correr. Su estado entra en el backup cifrado de cada 2 horas.

## Diferencias con la plata real

- Opera siempre al precio de cierre exacto y con fracciones. Un broker puede dar otro precio.
- No descuenta impuestos ni comisiones propias del broker.
- El freno actúa al cierre siguiente: en un derrumbe de un día no evita esa caída.
