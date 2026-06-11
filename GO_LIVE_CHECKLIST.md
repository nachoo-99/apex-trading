# APEX TRADING — Checklist de Go-Live (capital real)

> **Estado: DOCUMENTACIÓN. NO ejecutar nada de este archivo todavía.**
> El deployment actual corre 24/7 en modo `dry_run` (connector simulado en
> memoria + datos de mercado reales de Alpaca). Ninguna orden sale del proceso.
> Este checklist define qué tiene que pasar — con evidencia — antes de tocar
> capital real. Fuente: ROADMAP.md (plan 4 semanas + scaling de 4 fases).

---

## 1. Evidencia de paper trading (gate principal)

| # | Criterio | Cómo se verifica | Estado |
|---|----------|------------------|--------|
| 1 | **500+ trades cerrados** en paper | Grafana → "Progreso hacia Go-Live" / tabla `trades` en TimescaleDB | ☐ |
| 2 | **Sharpe > 1.5 por 2 meses consecutivos** | Grafana → "Sharpe Ratio Evolución Histórica" (PerformanceTracker) | ☐ |
| 3 | **Win rate > 58%** sostenido | `/status` → métricas por estrategia | ☐ |
| 4 | **3 meses sin trip del circuit breaker por drawdown** | Logs: cero eventos `RiskTripReason.DRAWDOWN` | ☐ |
| 5 | **P&L paper positivo neto** sobre la ventana completa | Dump diario de TimescaleDB + evidencia en `evidence/` | ☐ |

## 2. Infraestructura y herramientas previas

| # | Criterio | Detalle | Estado |
|---|----------|---------|--------|
| 6 | **Backtester (Phase 2)** operativo | Validar las 2 estrategias contra históricos antes de arriesgar capital | ☐ |
| 7 | **Kill / pause remoto auditado** | Endpoint autenticado + log de auditoría de quién lo accionó y cuándo; hoy el kill switch es `KILL_SWITCH=1` + restart (manual por SSH) | ☐ |
| 8 | **Backups verificados** | Restore real (no en seco) ensayado al menos 1 vez por mes | ☐ |
| 9 | **Alertas Telegram activas** | Boot, fills, circuit breaker — confirmadas en el teléfono | ☐ |
| 10 | **Runbook de incidentes** | Qué hacer ante: VM caída, Alpaca down, breaker disparado | ☐ |

## 3. Secuencia de activación (cuando 1–10 estén ✓)

1. Generar keys **live** de Alpaca (canal seguro, nunca al repo).
2. `ALPACA_PAPER=false` + **mantener `DRY_RUN=1` 48 hs** — señales reales,
   cero ejecución (`/positions` vacío, `/signals` lleno).
3. Revisión humana de las señales de esas 48 hs.
4. `DRY_RUN=0` con **$5,000–10,000** (NO el capital completo), mismos
   parámetros de Fase 1: 5% por posición, máx 3 posiciones, breaker -20%.
5. Monitoreo activo 24 hs (dashboard + Telegram).

## 4. Reglas que NO cambian al ir a live

- 5% por posición · máx 3 posiciones abiertas · circuit breaker -20% peak-to-trough.
- One parameter at a time: cualquier cambio de parámetro requiere su propia
  ventana de evaluación.
- Proof over simulation: ninguna decisión de escalado sin evidencia capturada.
- El breaker disparado lo re-arma un humano, nunca un proceso automático.

## 5. Scaling de fases (referencia ROADMAP.md)

| Fase | Pos. size | Max pos. | Requisito de entrada |
|------|-----------|----------|----------------------|
| 1 (actual, paper) | 5% | 3 | — |
| 2 | 7% | 4 | win rate > 48%, Sharpe > 0.3 |
| 3 | (ver ROADMAP mes 2) | — | evaluación semana 3+ |
| Live | 5% real | 3 | Sharpe > 0.8 × 2 meses + checklist completo |
