# Activar mirabilenet.com -> Odoo en el nginx del sistema anterior

Solo con confirmación. Respaldo de la configuración anterior:
`/opt/mirabilenet-odoo/respaldos/nginx-anterior-20261124_0533/` (conf.d, compose y `nginx -T`).

## Activar

```
cd /opt/mirabilenet-one/deploy/nginx
mv mirabilenet.conf mirabilenet.conf.desactivado-$(date +%Y%m%d_%H%M)   # no termina en .conf: nginx no lo carga
cp /opt/mirabilenet-odoo/nginx/mirabilenet-odoo.conf mirabilenet-odoo.conf
docker exec mirabilenet-one-nginx-1 nginx -t && docker exec mirabilenet-one-nginx-1 nginx -s reload
```

Comprobar: `https://mirabilenet.com/`, `/web/login`, `/saltcontrol/`.

## Volver atrás (segundos)

```
cd /opt/mirabilenet-one/deploy/nginx
rm mirabilenet-odoo.conf
mv mirabilenet.conf.desactivado-20261124_0546 mirabilenet.conf
docker exec mirabilenet-one-nginx-1 nginx -t && docker exec mirabilenet-one-nginx-1 nginx -s reload
```
(si `api`/`panel` ya se detuvieron, levantarlos antes: `cd /opt/mirabilenet-one && docker compose start api panel worker beat db redis`)

## Certificado

El nginx usa un certificado propio (`deploy/tls/server.crt`, CA «MIRABILENET ONE Root CA»,
vence 2028) detrás de Cloudflare. Ya cubre mirabilenet.com y www: no hace falta otro.
Un subdominio nuevo solo necesita su registro DNS proxied en Cloudflare; con SSL «Full» sirve
este mismo certificado; con «Full (strict)» habría que usar un certificado de origen de Cloudflare.
