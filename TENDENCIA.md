# Tendencia: la estrategia del libro de Chan, en simulación

Compra lo que viene subiendo desde hace un año y vende lo que viene bajando. La señal es la del Ejemplo 6.1 de *Algorithmic Trading* (Ernest Chan) y el seguro de caída es el CPPI de su capítulo 8. **Corre con USD 10.000 inventados, al lado del [cerebro](CEREBRO.md)**, para ver cuál rinde más con precios nuevos. No tiene código para mandar órdenes a un broker.

## Reglas

| Parte | Fondo | Tope |
| --- | --- | --- |
| Acciones | SPY | 54% |
| Bonos del Tesoro | IEF | 18% |
| Oro | GLD | 18% |
| Bitcoin | BTC/USD | 10% |
| Efectivo con interés | BIL | lo que queda |

- **Señal, todos los días y por separado:** comprar si el cierre es mayor que el de hace 250 ruedas.
- **De a poco:** tiene el promedio de las últimas 25 señales. Con 10 de 25 a favor, tiene 40% del tope.
- **Seguro de caída:** todo se multiplica por `min(1; 4,92 × (30% − caída) / (1 − caída))`. Empieza a achicar cerca de 12% de caída y al 30% queda en efectivo hasta que una persona la rearme. El 4,92 es medio Kelly, medido solo con datos hasta 2012.
- Decide con el cierre de un día y opera al siguiente. No mueve diferencias menores a 2% de la cuenta, salvo para cerrar una posición.
- Sin plata prestada y sin ventas en corto. Costos: 0,05% por operación, y 0,25% en Bitcoin.

Chan la usa con futuros y también vende en corto. Los topes salen del cerebro y la banda de 2% es una elección propia.

## Qué dio en el pasado

Medido con el mismo código que corre todos los días:

| | Por año | Caída máxima | Sharpe |
| --- | --- | --- | --- |
| **Tendencia, noviembre de 2015 a 2026** | 14,2% | 19,3% | 1,04 |
| Cerebro | 15,5% | 19,2% | 1,15 |
| Bolsa (SPY) | 13,7% | 33,7% | 0,68 |
| **Tendencia, 2022 a 2026** | 10,8% | 11,7% | 0,66 |
| Cerebro | 8,6% | 17,0% | 0,44 |
| Bolsa (SPY) | 10,4% | 24,5% | 0,43 |

Con costos tres veces mayores, el primer tramo da 14,0% por año.

- **No le gana al cerebro** en el tramo largo, y no pasa la prueba de azar de Chan (menos de 1%): las mismas señales en otras fechas igualan su Sharpe 4% de las veces sin Bitcoin (2002 a 2026) y 37% con Bitcoin (desde 2015).
- **La ganancia con Bitcoin no hay que esperarla de nuevo.** Sin Bitcoin y con 60/20/20 fue 8,5% por año entre 2002 y 2026.
- **No protege en caídas rápidas**, como las de 1987 y 2020. Sí en las largas, como la de 2007 a 2009.
- Esos años ya se usaron para probar otras ideas. La prueba limpia es esta simulación, hacia adelante.

```bash
python3 scripts/download_daily_bars.py --out daily SPY IEF GLD BTC-USD ^IRX
python -m scripts.backtest_tendencia --data daily   # --start 2022-01-03, --cost 3
```

## Uso, dentro de la VM

```bash
cd /opt/apex-trading && sudo git pull
sudo bash scripts/tendencia.sh instalar
```

El primer día anota el punto de partida y compra al cierre siguiente. No toca el bot ni la historia del cerebro.

| Para | Comando |
| --- | --- |
| Ver cómo va, comparada con el cerebro | `sudo bash scripts/tendencia.sh estado` |
| Volver a invertir después del límite | `sudo bash scripts/tendencia.sh rearmar` |
| Apagarla sin borrar la historia | `sudo bash scripts/tendencia.sh quitar` |
| Ver si falló alguna vez | `journalctl -t apex-tendencia --since yesterday` |

Su estado entra en el mismo backup cifrado que el del cerebro.
