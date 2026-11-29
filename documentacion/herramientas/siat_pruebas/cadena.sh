#!/bin/sh
# Corre las etapas de facturas una tras otra, cuando terminan las etapas II y III.
cd /opt/mirabilenet-odoo
until grep -q "FIN etapas" siat_pruebas/etapas_2_3.log; do sleep 30; done
correr() {  # $1 etiqueta, resto: variables -e
  et="$1"; shift
  echo "=== $(date +%H:%M:%S) inicio $et" >> siat_pruebas/cadena.log
  docker compose run --rm --no-deps -T "$@" odoo odoo shell -c /etc/odoo/odoo.conf -d mirabilenet \
    --no-http --log-level=warn < siat_pruebas/etapas_facturas.py 2>&1 | grep -v without_demo >> siat_pruebas/cadena.log
}
correr "IV"  -e SIAT_ETAPA=4  -e SIAT_CANTIDAD=125
correr "VII" -e SIAT_ETAPA=7  -e SIAT_CANTIDAD=125
correr "XI"  -e SIAT_ETAPA=11 -e SIAT_CANTIDAD=125
correr "V-VI eventos 1-4" -e SIAT_ETAPA=5 -e SIAT_CANTIDAD=10 -e SIAT_EVENTOS=1,2,3,4
echo "=== $(date +%H:%M:%S) CADENA TERMINADA" >> siat_pruebas/cadena.log
