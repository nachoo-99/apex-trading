# Plan con noticias

El [cerebro](CEREBRO.md) reparte la plata con reglas fijas que miran solo precios. Esto le suma un plan: una vez por día de bolsa, Claude lee las noticias, escribe qué ve y qué busca, y decide si conviene tener más, lo normal o menos de cada parte. **Corre en simulación, con USD 10.000 inventados.** No tiene código para mandar órdenes a un broker.

## Qué hace cada día

1. Junta los titulares nuevos sobre la bolsa, bonos, oro, petróleo y Bitcoin que da Alpaca, y los comunicados de la Reserva Federal. Hasta 200 de Alpaca por día.
2. Se los pasa a Claude Opus 5.6 junto con la tendencia de cada parte y el plan anterior.
3. Guarda el plan: qué está pasando, qué busca, qué puede salir mal, qué lo haría cambiar y las noticias en las que se apoya.
4. Si el plan cambió, opera al cierre siguiente y avisa por Telegram.

## Lo que el plan no puede hacer

| Límite | Cómo se cumple |
| --- | --- |
| Elegir cantidades libres | Solo hay tres posturas: la mitad de lo que pide la regla, lo normal, o un cuarto más |
| Invertir plata prestada | Si todo suma más de 100%, se achica en proporción |
| Apagar el seguro de caída | Se calcula aparte, después del plan, y manda sobre él |
| Apartarse sin motivo | Sin una noticia real citada, la postura vuelve a "normal" |
| Obedecer a una noticia | Los titulares van como datos. Aunque uno engañara al modelo, solo podría mover una postura |
| Seguir con un plan viejo | A los 7 días vence y decide la regla sola |
| Gastar de más | A los USD 10 del mes deja de consultar |

## Cuánto daño puede hacer un plan malo

Se midió con precios de 2001 a 2026 y, con 10% de Bitcoin, de 2015 a 2026, sin usar el modelo. **Estos números son de la versión anterior del cerebro** (solo reparto, con freno de 25%) y no se repitieron con las dos reglas juntas:

| Planes | Caída máxima | Freno |
| --- | --- | --- |
| Ninguno, la regla sola | 18% y 19% | no salta |
| Siempre lo más agresivo | 23% y 22% | no salta |
| Al azar todas las semanas, 60 pruebas por período | hasta 24% | no salta |
| Siempre al revés de lo que va a pasar | 25% y 26% | salta y corta |

Con posturas de una vez y media en lugar de un cuarto más, el freno ya saltaba con planes al azar. Por eso el tope es un cuarto. Se eligió por la caída, no por la ganancia.

## Cómo se sabe si sirve

Arrancan dos cuentas iguales el mismo día: una sigue el plan y la otra no. La diferencia entre las dos es lo que aportan las noticias.

**No se probó con el pasado a propósito.** El modelo puede conocer lo que ocurrió después de cada noticia vieja, y ganaría en la prueba sin saber decidir. Solo vale lo que haga de acá en adelante.

**Un año bueno no lo demuestra.** Eligiendo al azar, 5 de cada 100 años terminan 3 puntos o más arriba de la regla sola. Lo que sí se ve antes es si pierde, si cambia de idea sin motivo o si las razones que da son malas. No hay que cambiarle las reglas ni las instrucciones durante la prueba: eso la reinicia.

## Uso, dentro de la VM

Hace falta una clave de Anthropic, que se paga aparte de una suscripción a Claude. Se estiman USD 3 a 5 por mes, sin medir todavía. En la [consola](https://platform.claude.com) se cargan USD 5 como mínimo; sin recarga automática, no puede gastar más que lo cargado.

```bash
cd /opt/apex-trading && sudo git pull
sudo bash scripts/noticias.sh instalar
```

| Para | Comando |
| --- | --- |
| Ver el plan de hoy y la comparación | `sudo bash scripts/noticias.sh estado` |
| Apagarlo sin borrar la historia | `sudo bash scripts/noticias.sh quitar` |
| Ver si falló alguna vez | `journalctl -t apex-noticias --since yesterday` |

La clave queda en `.env` como `CEREBRO_ANTHROPIC_API_KEY`. **No la pongas como `ANTHROPIC_API_KEY`:** esa la lee el bot, y empezaría a consultar a un modelo antes de cada compra.

No toca el bot ni el cerebro que ya corre. Si salta el freno en la cuenta con noticias, la prueba termina ahí. Anthropic guarda lo que recibe durante 30 días: son titulares públicos y los números de la simulación.
