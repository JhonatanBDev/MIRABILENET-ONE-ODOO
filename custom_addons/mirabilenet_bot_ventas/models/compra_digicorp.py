"""Compra en DigiCorp de lo que no tenemos en el almacén de la regional.

Cuando el gerente confirma que llegó el anticipo, Odoo carga en el carrito de la cuenta de
DigiCorp (la misma del scraper) los equipos de la venta, todos de una sola sucursal si se
puede: DigiCorp solo acepta un almacén por carrito. Al gerente le llega por WhatsApp el
detalle y el enlace del carrito; él solo paga y responde «pagado». Entonces se le avisa al
técnico de qué sucursal retirar los equipos para el segundo día de la instalación.

El cable UTP, los conectores, el cable canal y las fuentes salen del almacén de la regional:
no se compran. El carrito es uno solo: si ya hay una compra esperando el pago, la siguiente
espera su turno."""
import json
import logging
import math
import re
from datetime import timedelta

import requests

from odoo import _, api, fields, models

_logger = logging.getLogger(__name__)
API = "https://nweb.apidigicorp.com/api_neweb/api/"
SITE = "https://www.digicorp.com.bo"
CART_URL = SITE + "/verificar/carrito"
PAID_WORDS = re.compile(r"\b(pagad[oa]s?|pagu[eé]|ya pag\w*|pago hecho|pago realizado|comprad[oa])\b",
                        re.I)


class DigicorpClient:
    """Sesión mínima con la API del sitio de DigiCorp (la que usa su página web)."""

    def __init__(self, user, password):
        self.user, self.password, self.token = user, password, None

    def _headers(self):
        return {"Authorization": "Bearer " + self.token, "X-Pais": "BO",
                "Origin": SITE, "Referer": SITE + "/", "Content-Type": "application/json"}

    def login(self):
        r = requests.post(API + "Auth/login", timeout=30, headers={"Origin": SITE, "Referer": SITE + "/"},
                          json={"email": self.user, "password": self.password, "pais": "BO"})
        data = r.json() if r.content else {}
        if r.status_code != 200 or not data.get("token"):
            raise ValueError(_("DigiCorp no aceptó el inicio de sesión (%s).", r.status_code))
        self.token = data["token"]

    def get(self, path):
        r = requests.get(API + path, headers=self._headers(), timeout=30)
        r.raise_for_status()
        return r.json()

    def set_item(self, sku, warehouse_id, warehouse_name, qty):
        r = requests.post(API + "Carrito/item", headers=self._headers(), timeout=30, json={
            "sku": sku, "almacenId": warehouse_id, "nombreAlmacen": warehouse_name,
            "cantidad": int(qty)})
        body = r.json() if r.content else {}
        if r.status_code != 200:
            raise ValueError(body.get("message") or _("DigiCorp respondió %s", r.status_code))
        return body


class MirabilenetDigicorpPurchase(models.Model):
    _name = "mirabilenet.digicorp.purchase"
    _description = "Compra en DigiCorp para una venta"
    _order = "id desc"
    _inherit = ["mail.thread"]

    order_id = fields.Many2one("sale.order", string="Venta", required=True, index=True,
                               ondelete="cascade")
    state = fields.Selection([("cola", "Esperando turno del carrito"),
                              ("cargado", "En el carrito, falta pagar"),
                              ("pagado", "Pagado por el gerente"), ("error", "Con error"),
                              ("cancelado", "Cancelado")], default="cola", required=True,
                             index=True, tracking=True)
    branch = fields.Char(string="Sucursal de DigiCorp")
    warehouse_id = fields.Char(string="Id del almacén")
    items = fields.Json(string="Ítems cargados")
    missing = fields.Json(string="Ítems que no hay en esa sucursal")
    cart_total = fields.Float(string="Total del carrito (Bs)")
    error = fields.Char(string="Error")
    loaded_at = fields.Datetime(string="Cargado")
    paid_at = fields.Datetime(string="Pagado")
    paid_by = fields.Many2one("res.users", string="Pagó")
    reminded = fields.Boolean(string="Recordatorio enviado")
    manager_id = fields.Many2one("res.users", string="Gerente avisado")

    # ------------------------------------------------------------------ armado
    @api.model
    def _client(self):
        from odoo.addons.mirabilenet_cotizador.wizards.mirabilenet_cot_settings import (
            digicorp_credentials)
        user, password = digicorp_credentials(self.env)
        if not (user and password):
            raise ValueError(_("No hay usuario de DigiCorp en Cotizaciones > Ajustes."))
        client = DigicorpClient(user, password)
        client.login()
        return client

    def _lines(self):
        """[(producto, cantidad a pedir)] de lo que se compra a DigiCorp."""
        self.ensure_one()
        lines = self.order_id.order_line.filtered(
            lambda l: not l.display_type and l.mirabilenet_cot_supply == "digicorp"
            and l.product_id.product_tmpl_id.mirabilenet_cot_sku)
        result = {}
        for line in lines:
            template = line.product_id.product_tmpl_id
            qty = line.mirabilenet_cot_purchase_qty or math.ceil(line.product_uom_qty)
            result[template] = result.get(template, 0) + int(math.ceil(qty))
        return list(result.items())

    def _pick_branch(self, lines):
        """La sucursal (almacén «AV-» de la ciudad) que tiene todo; si ninguna, la que más."""
        order = self.order_id
        city = order.mirabilenet_cot_city_id.name or "Santa Cruz"
        branches = self.env["mirabilenet.cot.engine"]._branches(city)
        best = None
        for branch in branches:
            covered = [(p, q) for p, q in lines
                       if (p._mirabilenet_cot_stock_at_branch(branch) or 0) >= q]
            key = (len(covered), sum(q for _p, q in covered))
            if best is None or key > best[0]:
                best = (key, branch, covered)
            if len(covered) == len(lines):
                break
        return (best[1], best[2]) if best else (None, [])

    # ------------------------------------------------------------------ carrito
    @api.model
    def _cron_process(self):
        """Carga la siguiente compra si el carrito está libre y recuerda las que no se pagan."""
        busy = self.sudo().search([("state", "=", "cargado")], limit=1)
        if busy:
            busy._remind_if_late()
            return
        nxt = self.sudo().search([("state", "=", "cola")], order="id", limit=1)
        if nxt:
            nxt._load()

    def _load(self):
        self.ensure_one()
        purchase = self.sudo()
        lines = purchase._lines()
        if not lines:
            purchase.write({"state": "cancelado", "error": _("La venta no tiene equipos de DigiCorp.")})
            return
        try:
            client = purchase._client()
            cart = client.get("Carrito/listar")
            if cart.get("items"):
                purchase.write({"error": _("El carrito de DigiCorp ya tiene otros productos: "
                                           "páguelos o vacíelo y vuelvo a cargar.")})
                self.env["mirabilenet.integration.alert"]._raise(
                    "digicorp-carrito-ocupado", "DigiCorp", "Carrito ocupado",
                    "El carrito de DigiCorp tiene productos que no cargó el sistema; la compra "
                    "de %s espera. Páguelos o vacíe el carrito." % purchase.order_id.name)
                return
            branch, covered = purchase._pick_branch(lines)
            ids = json.loads(self.env["ir.config_parameter"].sudo().get_param(
                "mirabilenet_cotizador.digicorp_almacenes") or "{}")
            warehouse_id = ids.get(branch or "")
            if not warehouse_id or not covered:
                raise ValueError(_("Ninguna sucursal de DigiCorp en la ciudad tiene estos equipos."))
            names = {str(a.get("idAlm")): a.get("nombre") for a in client.get("Almacen").get("data", [])}
            warehouse_name = names.get(warehouse_id) or re.sub(r"^AV-|\s*MN$", "", branch)
            loaded, missing = [], []
            for product, qty in lines:
                row = {"sku": product.mirabilenet_cot_sku, "nombre": product.name[:70],
                       "cantidad": qty}
                if (product, qty) not in covered:
                    missing.append(dict(row, motivo=_("sin stock en la sucursal")))
                    continue
                try:
                    answer = client.set_item(product.mirabilenet_cot_sku, warehouse_id,
                                             warehouse_name, qty)
                    loaded.append(dict(row, cantidad=int(answer.get("cantidadFinal") or qty)))
                except ValueError as exc:  # el stock real cambió desde la última foto
                    missing.append(dict(row, motivo=str(exc)[:60]))
            if not loaded:
                raise ValueError(_("DigiCorp no aceptó ningún ítem: %s",
                                   "; ".join("%s (%s)" % (m["sku"], m["motivo"]) for m in missing)))
            total = float(client.get("Carrito/listar").get("total") or 0)
        except Exception as exc:  # noqa: BLE001 - DigiCorp caído o la sesión cambió
            _logger.warning("Compra DigiCorp %s: %s", purchase.id, exc)
            purchase.write({"state": "error", "error": str(exc)[:250]})
            self.env["mirabilenet.integration.alert"]._raise(
                "digicorp-compra:%d" % purchase.id, "DigiCorp", "Carga del carrito",
                "No se pudo cargar al carrito de DigiCorp la venta %s: %s"
                % (purchase.order_id.name, exc))
            return
        purchase.write({"state": "cargado", "branch": warehouse_name, "warehouse_id": warehouse_id,
                        "items": loaded, "missing": missing, "cart_total": total,
                        "loaded_at": fields.Datetime.now(), "error": False})
        purchase.order_id.message_post(body=_(
            "Equipos cargados al carrito de DigiCorp (%(s)s), total Bs %(t).2f. Falta que el "
            "gerente pague.", s=warehouse_name, t=total))
        purchase._tell_manager()

    def _detail(self):
        rows = ["• %s × %s" % (i["cantidad"], i["nombre"]) for i in (self.items or [])]
        text = "\n".join(rows[:15])
        if self.missing:
            text += "\n" + _("⚠️ No se pudo cargar (comprar aparte o cambiar de sucursal): %s",
                              ", ".join("%s × %s (%s)" % (i["cantidad"], i["nombre"][:40],
                                                          i.get("motivo") or "-")
                                        for i in self.missing))
        return text

    def _tell_manager(self, reminder=False):
        purchase = self.sudo()
        order = purchase.order_id
        region = order.mirabilenet_bot_region_id or order.partner_id.mirabilenet_region_id
        managers = self.env["mirabilenet.whatsapp.proof"]._mirabilenet_managers(region)
        Notice = self.env["mirabilenet.staff.notice"]
        tech = order.mirabilenet_install_user_id
        when = order._mirabilenet_equipment_day_label()
        text = _(
            "%(rec)s🛒 Cargué al carrito de DigiCorp (sucursal *%(b)s*) los equipos de *%(o)s* "
            "(%(c)s):\n%(d)s\nTotal DigiCorp: *Bs %(t).2f*\nPágalo aquí: %(url)s\n%(inst)s"
            "Cuando esté pagado respóndeme «pagado %(o)s».",
            rec=_("Recordatorio: ") if reminder else "", b=purchase.branch, o=order.name,
            c=order.partner_id.name, d=purchase._detail(), t=purchase.cart_total, url=CART_URL,
            inst=_("Los equipos se colocan el %(w)s (%(tec)s).\n", w=when, tec=tech.name)
            if when and tech else "")
        sent = False
        for manager in managers:
            try:
                Notice._reply(manager, text)
                sent = True
                purchase.manager_id = manager
            except Exception as exc:  # noqa: BLE001 - fuera de la ventana de 24 h
                _logger.info("Aviso de compra a %s no enviado: %s", manager.login, exc)
        if not sent:
            self.env["mirabilenet.integration.alert"]._raise(
                "digicorp-pagar:%d" % purchase.id, "DigiCorp", "Pagar carrito",
                "Pague en DigiCorp los equipos de %s (Bs %.2f, sucursal %s): %s. No se pudo "
                "avisar al gerente por WhatsApp." % (order.name, purchase.cart_total,
                                                       purchase.branch, CART_URL))
        if reminder:
            purchase.reminded = True

    def _remind_if_late(self):
        if self.reminded or not self.loaded_at:
            return
        if fields.Datetime.now() - self.loaded_at > timedelta(hours=3):
            self._tell_manager(reminder=True)

    def _mark_paid(self, manager):
        purchase = self.sudo()
        purchase.write({"state": "pagado", "paid_at": fields.Datetime.now(),
                        "paid_by": manager.id})
        order = purchase.order_id
        order.message_post(body=_("%s pagó en DigiCorp los equipos (%s).", manager.name,
                                  purchase.branch))
        Notice = self.env["mirabilenet.staff.notice"]
        Notice._reply(manager, _("Listo, anoté el pago de %s. Le aviso al técnico.", order.name))
        tech = order.mirabilenet_install_user_id
        if tech:
            try:
                Notice._reply(tech, _(
                    "Equipos de %(o)s pagados en DigiCorp: retíralos de la sucursal *%(b)s* para "
                    "colocarlos el %(w)s.\n%(d)s", o=order.name, b=purchase.branch,
                    w=order._mirabilenet_equipment_day_label() or "-", d=purchase._detail()))
            except Exception as exc:  # noqa: BLE001
                _logger.info("Aviso al técnico de %s no enviado: %s", order.name, exc)
                order.message_post(body=_("No se pudo avisar al técnico por WhatsApp que los "
                                          "equipos están pagados."))
        self.env.ref("mirabilenet_bot_ventas.cron_compra_digicorp").sudo()._trigger()
        return "compra_pagada"


class MirabilenetStaffNoticePurchase(models.Model):
    _inherit = "mirabilenet.staff.notice"

    @api.model
    def _handle_incoming(self, user, kind, text, data, external_id=""):
        """El gerente responde «pagado COT-2026-0012» (o solo «pagado» si hay una sola)."""
        if kind != "respuesta" and PAID_WORDS.search(text or ""):
            Purchase = self.env["mirabilenet.digicorp.purchase"].sudo()
            open_ones = Purchase.search([("state", "=", "cargado")])
            if open_ones and user.sudo().mirabilenet_role in ("gerencia", "admin_regional",
                                                                "finanzas", "superadmin"):
                upper = (text or "").upper()
                named = open_ones.filtered(lambda p: p.order_id.name.upper() in upper)
                return (named[:1] or open_ones[:1])._mark_paid(user.sudo())
        return super()._handle_incoming(user, kind, text, data, external_id)


class SaleOrderPurchase(models.Model):
    _inherit = "sale.order"

    mirabilenet_purchase_ids = fields.One2many("mirabilenet.digicorp.purchase", "order_id",
                                               string="Compras en DigiCorp")

    def _mirabilenet_queue_digicorp_purchase(self):
        self.ensure_one()
        order = self.sudo()
        if order.mirabilenet_purchase_ids.filtered(lambda p: p.state != "cancelado"):
            return False
        if not order.order_line.filtered(lambda l: l.mirabilenet_cot_supply == "digicorp"):
            return False
        self.env["mirabilenet.digicorp.purchase"].sudo().create({"order_id": order.id})
        self.env.ref("mirabilenet_bot_ventas.cron_compra_digicorp").sudo()._trigger()
        return True
