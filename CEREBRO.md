# Cerebro: el reparto entre agresivo y pasivo

Reparte la cuenta entre acciones, bonos, oro y efectivo, y baja el riesgo cuando el mercado viene cayendo. El objetivo es crecer a largo plazo sin caer más de 30%. **Corre en simulación, con USD 10.000 inventados.** No tiene código para mandar órdenes a un broker.

Por qué este reparto, qué ganó y cuánto cayó en el pasado: [recomendación completa](https://claude.ai/artifact/M2mKQtwYcGtiUoaHVvnPzi). Una caída pasada no limita la futura.

## Reglas

| Parte | Fondo | Arriba de su promedio de 200 días | Abajo |
| --- | --- | --- | --- |
| Acciones | SPY | 60% | 30% |
| Bonos del Tesoro | IEF | 20% | 10% |
| Oro | GLD | 20% | 10% |
| Efectivo con interés | BIL | lo que queda | lo que queda |

- **Una vez por mes** decide cada parte por separado con el último cierre del mes, y opera al cierre siguiente.
- **Todos los días** mira el freno. Si la cuenta cae 25% desde su máximo, al próximo cierre vende todo y no compra hasta que una persona lo rearme.
- Cada compra o venta paga 0,05%.
- La parte activa está en 0% hasta que una estrategia pase el backtesting ([BACKTEST.md](BACKTEST.md)).

Las reglas están en `cerebro/engine.py`. Cambiarlas para que el pasado dé mejor invalida la medición.

## Uso, dentro de la VM

```bash
cd /opt/apex-trading && sudo git pull
sudo bash scripts/cerebro.sh instalar
```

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
