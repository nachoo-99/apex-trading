# Backtesting

`scripts/backtest.py` pasa precios históricos por el bot y dice si hay evidencia de que sus estrategias ganan plata. Sigue el capítulo 1 de *Algorithmic Trading*, de Ernest Chan. No toca la base de datos ni manda órdenes.

## Resultado al 22/12/2026: ninguna variante pasa

| Velas | Acciones | Cripto |
|---|---|---|
| 1 minuto | -7,2% | -37,9% |
| 5 minutos | +0,2% | -33,4% |
| 15 minutos | +2,7% | -12,9% |
| 1 hora | +3,5% | -5,9% |
| 2 horas | +1,4% | sin probar |
| 4 horas | -1,4% | -5,4% |
| Comprar y esperar | +31,5% | -48,2% |

Son los resultados totales de enero de 2025 a noviembre de 2026, con costos y las dos estrategias juntas. Las acciones usan precios de Alpaca y las monedas, de Binance. El bot está casi siempre con la mayor parte en efectivo, y comprar y esperar invierte todo.

**La mejor variante no se distingue del azar.** Es acciones con velas de una hora:

| Prueba | Resultado | ¿Pasa? |
|---|---|---|
| Sharpe contra comprar y esperar | 0,81 contra 0,76 | Sí |
| Walk-forward | +2,6% | Sí |
| Azar 1, ganancias diarias | p = 0,131 | No |
| Azar 3, entradas en cualquier momento | p = 0,608 | No |

La p dice cada cuánto el azar da un resultado igual o mejor. Chan pide menos de 0,01. Acá se divide por la cantidad de variantes, porque la mejor de varias siempre parece buena: con seis, 0,0017. La prueba 2 no se corrió porque las otras dos ya fallaron.

### Reversión a la media sola: descartada

Un adelanto con precios de Yahoo sugería que esta estrategia, con velas de una hora, le ganaba al azar en acciones y en cripto. Se probó sola, sin cambiarle nada:

| Prueba | Resultado | El azar la iguala o supera |
|---|---|---|
| Acciones, 2025 y 2026, precios de Alpaca | 0,0% | 24% de las veces |
| Cripto, septiembre de 2020 a diciembre de 2024 | -6,1% | 97% de las veces |

La segunda es la que decide, porque son años que no se usaron para elegirla. La primera usa las mismas fechas que Yahoo, pero arma las velas en punto, como el bot, y no desde las 9:30. Que un cambio así borre la ganancia ya indica que era frágil.

### Una ventaja real que no alcanza para los costos

En acciones con velas de 1 minuto, reversión a la media sí supera al azar (p menor que 0,001 en 4088 trades). Gana 2,1 bps por trade antes de costos, y entrar y salir cuesta unos 4. La mayor parte viene de TTWO, la menos operada de las seis, y de AAPL. En SPY es de 0,4. Parte puede ser un efecto de los precios, que saltan entre la punta compradora y la vendedora sin que se pueda aprovechar.

### El modelo de aprendizaje no ayuda

Entrenado con 2025 y probado con 2026, con velas de 1 minuto, no aprueba un grupo de trades que gane con claridad en ningún caso. El mejor, reversión a la media en acciones, promedia +0,5 bps, con un intervalo de 95% entre -5,5 y +6,7.

Costos supuestos por cada compra o venta: 2 bps en acciones y 11 en cripto (0,10% de comisión más deslizamiento).

## Estrategias diarias de los capítulos 4 y 6: tampoco pasan (22/12/2026)

`scripts/backtest_daily.py` prueba 14 variantes con los parámetros del libro, sin ajustarlos. El examen es de 2013 a noviembre de 2026: el libro salió en 2013, así que su autor no pudo acomodarlas a esos años. El bot todavía no puede operar ninguna.

| Variante | Por año | Caída máxima | Sharpe sobre el efectivo | Lo mismo, comprando y esperando | p gaussiana |
|---|---|---|---|---|---|
| Tendencia, 10 fondos, sube y baja | +2,1% | 24,3% | 0,07 | +6,1%, caída 22,4% | 0,40 |
| Tendencia, 10 fondos, solo compra | +4,6% | 17,3% | 0,42 | +6,1%, caída 22,4% | 0,058 |
| Tendencia, BTC y ETH (desde fines de 2018) | +25,5% | 58,7% | 0,65 | +25,4%, caída 76,2% | 0,029 |
| Tendencia rápida (100 y 10 días), BTC y ETH | +30,2% | 65,2% | 0,74 | +25,4%, caída 76,2% | 0,016 |
| Tendencia, 15 monedas | +16,5% | 66,5% | 0,51 | +10,9%, caída 83,3% | 0,072 |
| Las 3 monedas más fuertes de 15 | +24,0% | 72,9% | 0,62 | +10,9%, caída 83,3% | 0,037 |
| Los más fuertes contra los más débiles, sectores y países | 0,0% | 30,1% | -0,15 | +9,2%, caída 37,6% | 0,71 |
| Los más fuertes contra los más débiles, 88 acciones | +0,2% | 42,6% | -0,05 | +14,6%, caída 40,1% | 0,57 |
| Rezagadas, de cierre a cierre | -7,3% | 68,8% | -0,92 | +14,6%, caída 40,1% | 1,00 |
| Rezagadas, de apertura a cierre | +1,7% | 18,2% | 0,03 | +14,6%, caída 40,1% | 0,46 |
| Comprar el hueco de apertura, 88 acciones | +2,3% | 6,4% | 0,30 | +14,6%, caída 40,1% | 0,13 |
| Vender el hueco de apertura, 88 acciones | +2,2% | 7,6% | 0,14 | +14,6%, caída 40,1% | 0,30 |
| Comprar el hueco, otras 244 acciones | +3,2% | 6,6% | 0,51 | +15,5%, caída 40,5% | 0,030 |
| Vender el hueco, otras 244 acciones | +4,7% | 8,5% | 0,72 | +15,5%, caída 40,5% | 0,0038 |

El límite es 0,0007 (0,01 dividido 14 variantes) y hay que cumplirlo en las tres pruebas de azar. Ninguna lo cumple. Costos supuestos por lado: 2 bps en acciones y fondos, 11 en BTC y ETH, 15 en las demás monedas; vender en corto paga 0,5% por año. La plata quieta gana la tasa de las letras del Tesoro de EE. UU., salvo en cripto.

**Cripto.** Las cuatro variantes ganan, pero porque cripto subió: con las mismas posiciones corridas a otros días sale algo parecido entre el 10% y el 28% de las veces. Bajan algo la caída, que igual queda entre 59% y 73%. Son solo ocho años.

**La pista: el hueco de apertura.** Una acción que abre muy lejos del rango de ayer tiende a volver durante el día. Las 244 empresas se agregaron después de ver el resultado de las primeras 88, para no elegir y examinar con los mismos precios.

- Vender el hueco ganó 50 bps por trade antes de costos, en 861 trades. Pasa la prueba de precios mezclados y la de otros días (0,0007 las dos, lo mínimo que se podía medir con 1.500 simulaciones), pero no la gaussiana.
- Aguanta costos más altos a medias: con 10 bps por lado el Sharpe baja de 0,72 a 0,47.
- No es estable: de 2001 a 2006 vender el hueco perdió 10 bps por trade en esas empresas.
- Los precios de apertura parecen reales. En los trades desde enero de 2025, la apertura de otra serie de Yahoo da un resultado similar (112 bps contra 106 al vender). Comprar, en cambio, no ganó en ese tramo.
- Falta lo decisivo: el libro usa el mismo precio de apertura para decidir y para comprar, y eso no se puede hacer. Hay que repetirlo entrando uno a cinco minutos después, con velas de 1 minuto de Alpaca.

**Límites.** Las listas de empresas se escribieron de memoria como eran a fines de 2012 y les faltan las que después desaparecieron, lo que mejora sobre todo a comprar y esperar. Quedaron afuera las estrategias con futuros (roll, calendarios, VX) y los arbitrajes que exigen elegir acciones por cointegración.

```bash
python scripts/download_daily_bars.py --out daily $(python -m scripts.backtest_daily --list)
python -m scripts.backtest_daily --data daily   # --only 13 14 para algunas
```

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
- `--strategies`: prueba solo esas, por ejemplo `mean_reversion`.
- `--simulations`: mercados con precios mezclados para la segunda prueba. Con 500 tarda varios minutos.

Para acciones, `scripts/bajar_precios_alpaca.sh` baja dos años de precios desde el servidor, con las claves que el bot ya tiene, y deja `~/apex-precios.tar`. Descomprimido, sirve como carpeta para `--data`.

## Diferencias con el bot en marcha

- El freno por pérdidas seguidas lo rearma una persona. El backtest lo rearma solo al día siguiente.
- El simulador del bot ejecuta al último precio y no cobra nada.
- Las velas son de operaciones reales. El bot arma las suyas con el punto medio entre compra y venta.
- El filtro de señales con IA queda apagado.
- Los stops se revisan al cierre de cada vela, no en el exchange.
