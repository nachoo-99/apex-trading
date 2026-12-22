# Backtesting

`scripts/backtest.py` pasa precios históricos por el bot y dice si hay evidencia de que sus estrategias ganan plata. Sigue el capítulo 1 de *Algorithmic Trading*, de Ernest Chan. No toca la base de datos ni manda órdenes.

## Resultado al 22/12/2026: ninguna variante pasa

| | Acciones, velas de 1 hora | Cripto, velas de 4 horas |
|---|---|---|
| Resultado en dos años, con costos | +5,4% | -5,4% |
| Sharpe del bot | 1,20 | -0,74 |
| Sharpe de comprar y esperar | 0,59 | -0,27 |
| Peor caída | 1,8% | 7,8% |
| Azar 1, ganancias diarias (p) | 0,046 | 0,848 |
| Azar 2, precios mezclados (p) | 0,032 | 0,617 |
| Azar 3, entradas en cualquier momento (p) | 0,290 | 0,914 |
| Walk-forward | +5,4% | -9,5% |

Cada columna muestra la mejor de las variantes probadas: tres en acciones (1, 2 y 4 horas) y cinco en cripto (1, 5, 15, 60 y 240 minutos). La p dice cada cuánto el azar da un resultado igual o mejor. Chan pide menos de 0,01. Acá se divide por la cantidad de variantes, porque la mejor de varias siempre parece buena: 0,0033 en acciones y 0,002 en cripto.

**Cripto.** Pierde en las cinco variantes, y cuanto más corta la vela, peor: -37,9% con velas de 1 minuto, por la cantidad de operaciones y sus comisiones.

**Acciones.** La ganancia con velas de una hora es una pista y no alcanza como prueba. Con velas de 2 y 4 horas el bot pierde.

**La pista está en una de las dos estrategias.** Con velas de una hora, el azar iguala a reversión a la media el 1,7% de las veces en acciones y el 1,3% en cripto. A momentum lo iguala el 75,8% y el 68,7%. Son 112 y 98 trades, y después de costos el resultado medio todavía puede ser cero. Es una hipótesis para probar con datos nuevos, no un resultado.

**El modelo de aprendizaje no ayuda.** En cripto con velas de 1 minuto, entrenado con 2025 y probado con 2026, los trades que aprueba pierden 22,6 bps en promedio en reversión a la media, contra 21,6 de todos. En acciones no llega a los 500 trades que necesita.

Supuestos: 11 bps por cada compra o venta en cripto (0,10% de comisión más deslizamiento) y 2 bps en acciones. Las acciones salen de Yahoo, que no ajusta por dividendos. Falta repetirlas con Alpaca.

## Por qué no usamos un repositorio de backtesting

Chan recomienda que el backtest y el bot sean el mismo programa. Así el backtest no puede mirar el futuro ni opera distinto que el bot. Acá ya es así: las estrategias, el riesgo, los stops y la ejecución son los del bot, y solo cambian los precios y el reloj.

Con NautilusTrader, zipline-reloaded o LEAN habría que escribir las estrategias de nuevo en cada plataforma, o pasar todo el bot a ella. Lo primero rompe esa regla. Lo segundo solo tendría sentido con una estrategia que gane.

Sí usamos uno como control: `tests/test_backtest_crosscheck.py` escribe momentum otra vez desde sus reglas y la opera con [vectorbt](https://github.com/polakowa/vectorbt). Los trades y sus resultados coinciden. Corre en cada pull request.

## El capítulo 1, punto por punto

| Qué pide Chan | Qué hace el backtest |
|---|---|
| No mirar el futuro | Usa el código del bot, vela por vela. Las órdenes se ejecutan a la apertura de la vela siguiente. Un test cambia los precios futuros y comprueba que los trades anteriores no cambian. |
| No ajustar hasta que dé bien | Usa la configuración del bot sin tocarla, exige más cuando se prueban varias velas y hace walk-forward. |
| Significancia estadística | Las tres pruebas de azar del ejemplo 1.1. |
| Comparar con una referencia adecuada | Comprar y esperar, con Sharpe y ratio de información. |
| Tiempo para recuperarse de una caída | Días sin recuperar. |
| Splits y dividendos | Los precios de Alpaca se bajan ajustados. El control de precios avisa si hay saltos de más de 20%. |
| Costos | En cada compra y cada venta. |
| Ventas en corto | Se apagan con `--no-short`. Para acciones se supone que siempre hay para pedir prestadas, sin costo. |
| Cambios de régimen | Resultado período por período. |

**Lo que no cubre:**

- **Sesgo de supervivencia.** Las seis acciones y las tres monedas se eligieron hoy, no al principio del período. Chan aconseja usar solo los últimos años para reducir el daño, y son dos.
- **Precios de la bolsa principal.** Los precios juntan todos los mercados. Afecta sobre todo a la apertura.
- **Prueba definitiva.** Para Chan es operar hacia adelante. Eso lo hace el bot en simulación, con precios que nadie vio.

Una diferencia con el libro: en la segunda prueba, Chan inventa precios con los mismos cuatro momentos que los reales. Acá se mezclan las velas reales dentro de la misma hora del día. Eso conserva los momentos, los saltos de apertura y la relación entre acciones.

## Cómo correrlo

Con los archivos mensuales de Binance (`BTCUSDT-1m-2026-01.zip`, de [data.binance.vision](https://data.binance.vision/)) en `data/klines`:

```
python scripts/backtest.py --data data/klines --symbols BTCUSDT ETHUSDT SOLUSDT \
    --start 2025-01 --end 2026-12 --period-months 3 --minutes 15 60 240 \
    --cost-bps 11 --no-short --simulations 500
```

- `--minutes`: largo de las velas a comparar.
- `--cost-bps`: costo de cada compra o venta. 1 bp es 0,01%.
- `--simulations`: mercados con precios mezclados para la segunda prueba. Con 500 tarda varios minutos.

Para acciones, `scripts/bajar_precios_alpaca.sh` baja dos años de precios desde el servidor, con las claves que el bot ya tiene, y deja `~/apex-precios.tar`. Descomprimido, sirve como carpeta para `--data`.

## Diferencias con el bot en marcha

- El freno por pérdidas seguidas lo rearma una persona. El backtest lo rearma solo al día siguiente.
- El simulador del bot ejecuta al último precio y no cobra nada.
- Las velas son de operaciones reales. El bot arma las suyas con el punto medio entre compra y venta.
- El filtro de señales con IA queda apagado.
- Los stops se revisan al cierre de cada vela, no en el exchange.
