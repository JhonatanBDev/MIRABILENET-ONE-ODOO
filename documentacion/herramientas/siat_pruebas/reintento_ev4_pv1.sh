#!/bin/sh
# Reintenta el evento 4 de la etapa V en el PV 1 (falló el 27/11 con 991 del SIN)
# cuando termina cadena_faltantes.sh.
cd /opt/mirabilenet-odoo
while pgrep -f cadena_faltantes.sh >/dev/null; do sleep 60; done
L=siat_pruebas/pv1_faltantes.log
echo "=== $(date +%H:%M:%S) inicio reintento V evento 4 (1)" >> $L
docker compose run --rm --no-deps -T -e SIAT_PV=1 -e SIAT_ETAPA=5 -e SIAT_EVENTOS=4 \
  -e SIAT_CANTIDAD=1 -e SIAT_FACTURAS_EVENTO=1 odoo odoo shell -c /etc/odoo/odoo.conf \
  -d mirabilenet --no-http --log-level=warn < siat_pruebas/etapas_facturas.py 2>&1 \
  | grep -v without_demo >> $L
echo "=== $(date +%H:%M:%S) REINTENTO TERMINADO" >> $L
