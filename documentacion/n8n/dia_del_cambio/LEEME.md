# Flujos de n8n para el día del cambio (NO importados)

Generados el 24/11/2026 desde /opt/mirabilenet-one/n8n-workflows (10, 15 y 17) con
documentacion/herramientas/generar_flujos_cotizacion.py y generar_flujo_20_personal.py,
apuntando a Odoo por la red interna: http://odoo:8000 (puerto real de odoo.conf; la guía dice
8069, que es el de desarrollo). Todos los http://api:8000 se cambiaron por http://odoo:8000.

- 15_soporte.json   (id Kge2vCbS05k6Tpd5): + kits, equipos y enviar cotización
- 17_ventas.json    (id Vnt17PrspctMrblN): + kits, equipos y enviar cotización
- 20_personal.json  (id Prsnl20MrblNtWA): flujo nuevo, webhook /webhook/mirabilenet-personal
- origen/: copia de los flujos de partida.

Usan las credenciales del n8n de producción por id (MIRABILENET API, Gemini): no hay
secretos en estos archivos, pero sí la lógica del negocio. No subirlos a un lugar público.

## El día del cambio
1. Respaldar los flujos actuales del n8n (export:workflow --all --backup).
2. Importar estos tres (n8n import:workflow --separate) y activarlos.
3. En Odoo: mirabilenet.n8n_inbound_webhook_url = http://n8n:5678/webhook/mirabilenet-entrante
   y mirabilenet.n8n_staff_webhook_url = http://n8n:5678/webhook/mirabilenet-personal.
4. Los demás flujos (10, 11, 13, 14, 16, 19) siguen llamando a http://api:8000: o se cambian
   igual a http://odoo:8000, o se da a Odoo el alias «api» (docker-compose.cambio.yml).
