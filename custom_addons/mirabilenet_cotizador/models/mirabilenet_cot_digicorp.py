"""Conector de DigiCorp: importa al catálogo del cotizador la foto del catálogo que arma el
scraper (/opt/mirabilenet-digicorp). Crea o actualiza los productos por su código de DigiCorp
(precio = costo, categoría, marca, stock total y por ciudad) y deja un registro de cada
sincronización. Nunca borra productos: los que ya no aparecen quedan sin stock."""
import base64
import io
import logging
import re
from concurrent.futures import ThreadPoolExecutor

import requests

from odoo import _, api, fields, models

from .mirabilenet_cot_config import PARAM

_logger = logging.getLogger(__name__)

#: Prefijo del nombre del almacén de DigiCorp («AV-SC Central MN») -> ciudades del cotizador.
#: Los almacenes de La Paz también abastecen a El Alto.
PREFIJO_CIUDADES = {"SC": ["Santa Cruz"], "LP": ["La Paz", "El Alto"], "CB": ["Cochabamba"]}
CIUDADES = ["La Paz", "El Alto", "Cochabamba", "Santa Cruz"]
#: Tipos de almacén que no cuentan para cotizar (exhibición).
TIPOS_EXCLUIDOS = {"SHOWROOM"}


def stock_por_ciudad(almacenes):
    """{ciudad: unidades libres} con los almacenes normales; None si no hay detalle."""
    if almacenes is None:
        return None
    stock = dict.fromkeys(CIUDADES, 0)
    for a in almacenes or []:
        if (a.get("tipo") or "").upper() in TIPOS_EXCLUIDOS or str(a.get("estado", "1")) != "1":
            continue
        m = re.search(r"\b(SC|LP|CB)\b", (a.get("nombreAlmacen") or "").upper())
        if not m:
            continue
        libres = max(int(a.get("stock") or 0) - int(a.get("reserva") or 0), 0)
        for ciudad in PREFIJO_CIUDADES[m.group(1)]:
            stock[ciudad] += libres
    return stock


def stock_por_sucursal(almacenes):
    """{almacén: unidades libres} de los almacenes normales (sin showroom), solo los que tienen.
    Sirve para armar la cotización con lo que hay en una sola sucursal."""
    if almacenes is None:
        return None
    stock = {}
    for a in almacenes or []:
        if (a.get("tipo") or "").upper() in TIPOS_EXCLUIDOS or str(a.get("estado", "1")) != "1":
            continue
        nombre = (a.get("nombreAlmacen") or "").strip()
        if not re.search(r"\b(SC|LP|CB)\b", nombre.upper()):
            continue
        libres = max(int(a.get("stock") or 0) - int(a.get("reserva") or 0), 0)
        if libres:
            stock[nombre] = stock.get(nombre, 0) + libres
    return stock


def image_url(url):
    """La foto grande en vez de la miniatura del listado."""
    return re.sub(r"/img/small/", "/img/large/", url or "") or False


def _download(url):
    """(url, bytes o None). Sin ORM: corre en hilos."""
    try:
        r = requests.get(url, timeout=30)
        if r.status_code == 404 and "/img/large/" in url:
            r = requests.get(url.replace("/img/large/", "/img/small/"), timeout=30)
        if r.ok and r.headers.get("content-type", "").startswith("image/"):
            return url, r.content
    except requests.RequestException:
        pass
    return url, None


def _to_jpeg(raw):
    """webp/png -> JPEG con fondo blanco (Odoo y los PDF lo muestran sin problemas)."""
    from PIL import Image, WebPImagePlugin  # noqa: F401  Odoo solo registra algunos formatos
    img = Image.open(io.BytesIO(raw))
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[-1])
        img = bg
    else:
        img = img.convert("RGB")
    out = io.BytesIO()
    img.save(out, "JPEG", quality=88)
    return base64.b64encode(out.getvalue())


class MirabilenetCotDigicorpSync(models.Model):
    _name = "mirabilenet.cot.digicorp.sync"
    _description = "Cotizador: sincronización con DigiCorp"
    _order = "date desc"

    date = fields.Datetime(string="Fecha", default=fields.Datetime.now, required=True)
    snapshot_date = fields.Datetime(string="Catálogo leído el")
    state = fields.Selection([("ok", "Correcta"), ("error", "Con error")], string="Estado",
                             default="ok", required=True)
    total = fields.Integer(string="Productos leídos")
    created = fields.Integer(string="Nuevos")
    updated = fields.Integer(string="Actualizados")
    with_stock = fields.Integer(string="Con stock")
    with_detail = fields.Integer(string="Con stock por ciudad")
    dropped = fields.Integer(string="Ya no están (quedan sin stock)")
    exchange_rate = fields.Float(string="Tipo de cambio DigiCorp", digits=(12, 4))
    message = fields.Text(string="Detalle")


class MirabilenetCotDigicorp(models.AbstractModel):
    _name = "mirabilenet.cot.digicorp"
    _description = "Cotizador: conector de DigiCorp"

    @api.model
    def _product_category(self):
        Categ = self.env["product.category"].sudo()
        categ = self.env.ref("mirabilenet_cotizador.product_category_digicorp",
                             raise_if_not_found=False)
        return categ or Categ.search([("name", "=", "DigiCorp")], limit=1) or Categ.create(
            {"name": "DigiCorp"})

    @api.model
    def sync_images(self, limit=None, workers=8, commit_every=100):
        """Descarga las fotos nuevas o cambiadas. No pisa una imagen puesta a mano."""
        Product = self.env["product.template"].sudo().with_context(
            active_test=False, tracking_disable=True)
        todo = Product.search([("mirabilenet_cot_image_src", "!=", False)]).filtered(
            lambda p: p.mirabilenet_cot_image_src != p.mirabilenet_cot_image_loaded
            and (not p.image_1920 or p.mirabilenet_cot_image_loaded))
        if limit:
            todo = todo[:limit]
        by_url = {}
        for p in todo:
            by_url.setdefault(p.mirabilenet_cot_image_src, Product)
            by_url[p.mirabilenet_cot_image_src] |= p
        ok = failed = done = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for url, raw in pool.map(_download, list(by_url)):
                products = by_url[url]
                try:
                    if not raw:
                        raise ValueError("sin imagen")
                    products.write({"image_1920": _to_jpeg(raw),
                                    "mirabilenet_cot_image_loaded": url})
                    ok += len(products)
                except Exception as e:  # una foto rota no frena las demás
                    _logger.warning("DigiCorp: no se pudo cargar la foto %s: %s", url, e)
                    failed += len(products)
                done += 1
                if commit_every and done % commit_every == 0:
                    self.env.cr.commit()
        return {"pendientes": len(todo), "cargadas": ok, "fallidas": failed}

    @api.model
    def import_snapshot(self, data):
        """Importa la foto del scraper: {fecha, tipo_cambio, productos: [...]}."""
        Product = self.env["product.template"].sudo().with_context(
            active_test=False, tracking_disable=True, mail_create_nolog=True)
        Sync = self.env["mirabilenet.cot.digicorp.sync"].sudo()
        productos = data.get("productos") or []
        if not productos:
            return Sync.create({"state": "error", "message": _("La foto del catálogo vino vacía.")})
        when = fields.Datetime.to_datetime((data.get("fecha") or "")[:19].replace("T", " ")) \
            or fields.Datetime.now()
        categ = self._product_category()
        existing = {p.mirabilenet_cot_sku: p for p in Product.search(
            [("mirabilenet_cot_sku", "!=", False)])}
        seen, created, updated, with_stock, with_detail = set(), 0, 0, 0, 0
        to_create = []
        for item in productos:
            code = (item.get("codigo") or "").strip()
            if not code or code in seen:
                continue
            seen.add(code)
            stock = stock_por_ciudad(item.get("almacenes")) if "almacenes" in item else None
            branches = stock_por_sucursal(item.get("almacenes")) if "almacenes" in item else None
            total = int(item.get("stock_total") or 0)
            if total <= 0:
                stock = dict.fromkeys(CIUDADES, 0)
                branches = {}
            with_stock += total > 0
            with_detail += bool(stock and total > 0)
            vals = {
                "standard_price": float(item.get("precio") or 0),
                "mirabilenet_cot_section": item.get("seccion") or False,
                "mirabilenet_cot_category": item.get("categoria") or False,
                "mirabilenet_cot_subcategory": item.get("subcategoria") or False,
                "mirabilenet_cot_brand": item.get("marca") or False,
                "mirabilenet_cot_cost_at": when,
                "mirabilenet_cot_stock_total": total,
                "mirabilenet_cot_stock": stock,
                "mirabilenet_cot_stock_branch": branches,
                "mirabilenet_cot_supplier_sku": item.get("sku_digicorp") or False,
            }
            if item.get("imagen"):
                vals["mirabilenet_cot_image_src"] = image_url(item["imagen"])
            for key, field in (("garantia_dias", "mirabilenet_cot_warranty_days"),
                               ("ficha_pdf", "mirabilenet_cot_datasheet_url")):
                if key in item:
                    vals[field] = item.get(key) or False
            if "fecha_llegada" in item:
                vals["mirabilenet_cot_arrival"] = (item.get("fecha_llegada") or "")[:10] or False
            product = existing.get(code)
            if product:
                if not product.active:
                    vals["active"] = True
                product.write(vals)
                updated += 1
            else:
                name = (item.get("nombre") or code).strip()
                vals.update({
                    "name": name[:120], "description_sale": item.get("descripcion") or name,
                    "default_code": code, "mirabilenet_cot_sku": code, "type": "consu",
                    "sale_ok": True, "purchase_ok": True, "categ_id": categ.id,
                })
                to_create.append(vals)
        for i in range(0, len(to_create), 200):
            Product.create(to_create[i:i + 200])
            created += len(to_create[i:i + 200])
        gone = [p for code, p in existing.items() if code not in seen and p.mirabilenet_cot_category]
        for p in gone:
            p.write({"mirabilenet_cot_stock_total": 0, "mirabilenet_cot_stock": dict.fromkeys(CIUDADES, 0),
                     "mirabilenet_cot_stock_branch": {}})
        warehouses = {}
        for item in productos:
            for a in item.get("almacenes") or []:
                if a.get("nombreAlmacen") and a.get("idAlmacen"):
                    warehouses[a["nombreAlmacen"].strip()] = str(a["idAlmacen"])
        if warehouses:
            import json as _json
            self.env["ir.config_parameter"].sudo().set_param(
                PARAM + "digicorp_almacenes", _json.dumps(warehouses, ensure_ascii=False))
        rate = float((data.get("tipo_cambio") or {}).get("valorActualizado") or 0)
        Param = self.env["ir.config_parameter"].sudo()
        Param.set_param(PARAM + "digicorp_ultima_sync", fields.Datetime.to_string(when))
        if rate:
            Param.set_param(PARAM + "tipo_cambio_digicorp", str(rate))
        log = Sync.create({
            "snapshot_date": when, "total": len(seen), "created": created, "updated": updated,
            "with_stock": with_stock, "with_detail": with_detail, "dropped": len(gone),
            "exchange_rate": rate,
        })
        _logger.info("DigiCorp: %s productos (%s nuevos, %s actualizados, %s con stock)",
                     len(seen), created, updated, with_stock)
        return log
