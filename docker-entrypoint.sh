#!/bin/sh
set -e

: "Starting Azure Container App entrypoint"

if [ -z "$SYNC_INTERVAL" ]; then
  SYNC_INTERVAL=60
fi

echo "==== INICIANDO SINCRONIZACION DE CATALOGOS ===="
python -u sync_catalogs.py || echo "Advertencia: Fallo en catálogos, pero continuando..."

echo "==== INICIANDO RECUPERACION RETROACTIVA (BACKFILL) ===="
if [ -n "$BACKFILL_START_DATE" ]; then
  python -u backfill_sync.py "$BACKFILL_START_DATE" || echo "Advertencia: Fallo en backfill, pero continuando..."
else
  python -u backfill_sync.py || echo "Advertencia: Fallo en backfill, pero continuando..."
fi

echo "==== INICIANDO RECONCILIACION DE ORDENES ABIERTAS ===="
python -u reconcile_open_orders.py --startup || echo "Advertencia: Fallo en reconciliación inicial, pero continuando..."

echo "==== INICIANDO MEJORA DE FOTOS CON IA (GEMINI) ===="
python -u enhance_photos_batch.py || echo "Advertencia: Fallo en mejora de fotos con IA, pero continuando..."

CYCLE_COUNT=0

while true; do
  echo "==== SYNC START: $(date -u +'%Y-%m-%dT%H:%M:%SZ') ===="
  python -u app.py || echo "Advertencia: Fallo en sincronización principal, reintentando en el próximo ciclo..."
  echo "==== SYNC END: $(date -u +'%Y-%m-%dT%H:%M:%SZ') ===="

  CYCLE_COUNT=$((CYCLE_COUNT + 1))
  # Cada 30 ciclos (~30 min), refrescar catálogo de cuadrillas, barrido profundo de 72h, reconciliación de abiertas y fotos IA
  if [ "$CYCLE_COUNT" -ge 30 ]; then
    echo "==== CICLO PROGRAMADO: REFRESCANDO CATALOGO, BARRIDO PROFUNDO (72H), RECONCILIACION Y FOTOS ===="
    python -u sync_catalogs.py || echo "Advertencia: Fallo en sincronización periódica de catálogos..."
    python -u app.py 3 || echo "Advertencia: Fallo en barrido profundo de 72h..."
    python -u reconcile_open_orders.py || echo "Advertencia: Fallo en reconciliación de órdenes abiertas..."
    python -u enhance_photos_batch.py || echo "Advertencia: Fallo en procesamiento de fotos pendientes..."
    CYCLE_COUNT=0
  fi

  echo "Waiting $SYNC_INTERVAL seconds until next sync..."
  sleep "$SYNC_INTERVAL"
done
