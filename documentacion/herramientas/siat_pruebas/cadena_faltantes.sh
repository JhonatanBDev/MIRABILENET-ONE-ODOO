#!/bin/sh
# Casos que faltaron en la corrida del 26/11 (error 981 corregido en mira_sale_siat 19.0.1.0.2
# y el evento 77 observado por CUF repetido tras un corte del SIN).
# Uso, en /opt/mirabilenet-odoo:  nohup sh siat_pruebas/cadena_faltantes.sh &
# Avance: siat_pruebas/pv0_faltantes.log y siat_pruebas/pv1_faltantes.log
cd /opt/mirabilenet-odoo

correr() {  # $1 log, $2 etiqueta, resto: variables -e
  log="$1"; et="$2"; shift 2
  echo "=== $(date +%H:%M:%S) inicio $et" >> "$log"
  docker compose run --rm --no-deps -T "$@" odoo odoo shell -c /etc/odoo/odoo.conf \
    -d mirabilenet --no-http --log-level=warn < siat_pruebas/etapas_facturas.py 2>&1 \
    | grep -v without_demo >> "$log"
}

pv0() {
  L=siat_pruebas/pv0_faltantes.log
  correr $L "V evento 1 (3)" -e SIAT_PV=0 -e SIAT_ETAPA=5 -e SIAT_EVENTOS=1 -e SIAT_CANTIDAD=3 -e SIAT_FACTURAS_EVENTO=1
  correr $L "V evento 2 (2)" -e SIAT_PV=0 -e SIAT_ETAPA=5 -e SIAT_EVENTOS=2 -e SIAT_CANTIDAD=2 -e SIAT_FACTURAS_EVENTO=1
  correr $L "V evento 3 (1)" -e SIAT_PV=0 -e SIAT_ETAPA=5 -e SIAT_EVENTOS=3 -e SIAT_CANTIDAD=1 -e SIAT_FACTURAS_EVENTO=1
  echo "=== $(date +%H:%M:%S) PV0 TERMINADO" >> $L
}

pv1() {
  L=siat_pruebas/pv1_faltantes.log
  correr $L "IV (1)" -e SIAT_PV=1 -e SIAT_ETAPA=4 -e SIAT_CANTIDAD=1
  correr $L "V eventos 1-4 (1 c/u)" -e SIAT_PV=1 -e SIAT_ETAPA=5 -e SIAT_EVENTOS=1,2,3,4 -e SIAT_CANTIDAD=1 -e SIAT_FACTURAS_EVENTO=1
  correr $L "VI evento 4 (10 paquetes de 500)" -e SIAT_PV=1 -e SIAT_ETAPA=5 -e SIAT_EVENTOS=4 -e SIAT_CANTIDAD=1 -e SIAT_FACTURAS_EVENTO=5000
  echo "=== $(date +%H:%M:%S) PV1 TERMINADO" >> $L
}

pv0 &
pv1 &
wait
