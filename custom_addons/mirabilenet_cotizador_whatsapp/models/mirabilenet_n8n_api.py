"""Herramientas del cotizador para los flujos de n8n (bots de ventas y de soporte).

La IA solo elige el kit o transcribe el pedido: los productos, los precios y el margen los pone
el motor del cotizador. Una cotización con alertas no sale sola."""
import json
import re
import logging
import uuid

from odoo import api, models
from odoo.exceptions import UserError

from odoo.addons.mirabilenet_whatsapp.whatsapp.content import SendRejected
from odoo.addons.mirabilenet_whatsapp.whatsapp import content

_logger = logging.getLogger(__name__)
MAX_PRODUCTS = 8
MAX_ITEMS = 30
#: 1 = el bot busca en todo el catálogo con stock del proveedor; 0 = solo lo marcado
#: «Ofrecer en el bot».
ALL_CATALOG_PARAM = "mirabilenet_cotizador.bot_todo_el_catalogo"
#: 1 = el bot envía sola toda cotización (las alertas quedan como nota interna); 0 = las que
#: tienen alertas esperan a un vendedor.
AUTONOMOUS_PARAM = "mirabilenet_cotizador_whatsapp.bot_autonomo"


class MirabilenetN8nApi(models.AbstractModel):
    _inherit = "mirabilenet.n8n.api"

    # ------------------------------------------------------------------
    @api.model
    def _cot_city(self, name, conversation=None):
        """La ciudad de DigiCorp con cuyo stock se cotiza. Manda la región de la conversación
        (Yapacaní cotiza con Santa Cruz aunque el cliente diga «Yapacaní»); si la región no
        tiene ciudad, la que dijo el cliente; si no, la ciudad base."""
        City = self.env["mirabilenet.cot.city"].sudo()
        region = self._conversation_region(conversation) if conversation else None
        if region and region.mirabilenet_cot_city_id:
            return region.mirabilenet_cot_city_id.sudo()
        name = content.clean_text(name, 60)
        city = City.search([("name", "=ilike", name)], limit=1) if name else City
        return city or City.search([("is_base", "=", True)], limit=1) or City.search([], limit=1)

    @api.model
    def _cot_currency(self):
        return self.env.company.currency_id.name or "BOB"

    @api.model
    def conversation_kits(self, pk):
        """Kits que el bot puede ofrecer. Sin precio: el precio sale al cotizar."""
        conversation = self._conversation(pk)
        if not conversation:
            return 404, {"detail": "Conversacion inexistente."}
        kits = self.env["mirabilenet.cot.kit"].sudo().search([("offer_bot", "=", True)])
        cities = self.env["mirabilenet.cot.city"].sudo().search([]).mapped("name")
        def row(k):
            if k.kind == "productos":
                params = (k.definition or {}).get("parametros") or {}
                return {"codigo": k.code, "nombre": k.name, "tipo": "productos",
                        "para_que_sirve": k.description or None,
                        "que_preguntar": [q for q in (k.questions or "").split("\n") if q.strip()],
                        "pide_metros": params.get("metros", {}).get("nombre"),
                        "pide_unidades": params.get("unidades", {}).get("nombre")}
            return {"codigo": k.code, "nombre": k.name, "tipo": "camaras", "camaras": k.cameras,
                    "tecnologia": k.technology or None, "gama": k.range_ or None,
                    "dias_de_grabacion": k.days}
        return 200, {"ciudades": cities, "kits": [row(k) for k in kits]}

    @api.model
    def conversation_products(self, pk, params):
        """Equipos publicados para el bot, con el precio de venta que calcula el motor."""
        conversation = self._conversation(pk)
        if not conversation:
            return 404, {"detail": "Conversacion inexistente."}
        words = content.clean_text((params or {}).get("buscar"), 80)
        city = self._cot_city((params or {}).get("ciudad"), conversation)
        everything = self.env["ir.config_parameter"].sudo().get_param(
            ALL_CATALOG_PARAM, "1") == "1"
        domain = [("sale_ok", "=", True), ("mirabilenet_cot_category", "!=", False),
                  ("standard_price", ">", 0)]
        domain += ([("mirabilenet_cot_stock_total", ">", 0)] if everything
                   else [("mirabilenet_cot_offer_bot", "=", True)])
        for word in words.split()[:5]:
            domain += ["|", "|", "|", "|", ("name", "ilike", word),
                       ("mirabilenet_cot_brand", "ilike", word),
                       ("mirabilenet_cot_category", "ilike", word),
                       ("mirabilenet_cot_subcategory", "ilike", word),
                       ("mirabilenet_cot_sku", "=ilike", word)]
        found = self.env["product.template"].sudo().search(domain, limit=60)

        def rank(product):
            stock = product._mirabilenet_cot_stock_in(city.name) if city else None
            return (0 if (stock or 0) > 0 else 1, not product.mirabilenet_cot_offer_bot,
                    product.mirabilenet_cot_price)
        items = []
        for product in sorted(found, key=rank)[:MAX_PRODUCTS]:
            stock = product._mirabilenet_cot_stock_in(city.name) if city else None
            items.append({
                "codigo": product.mirabilenet_cot_sku or str(product.id),
                "nombre": product.name, "marca": product.mirabilenet_cot_brand or None,
                "categoria": product.mirabilenet_cot_category,
                "precio": round(product.mirabilenet_cot_price, 2),
                "precio_con_factura": round(product.mirabilenet_cot_price_invoiced, 2),
                "unidades_en_la_ciudad": stock,
                "hay_en_la_ciudad": None if stock is None else stock > 0,
                "garantia_dias": product.mirabilenet_cot_warranty_days or None})
        return 200, {"ciudad": city.name or None, "moneda": self._cot_currency(),
                     "equipos": items}

    # ------------------------------------------------------------------
    @api.model
    @api.model
    def _cot_real_name(self, name):
        """Un nombre de verdad, no «Cliente», «señor» ni un número."""
        plain = (name or "").strip().lower()
        generic = {"cliente", "señor", "senor", "señora", "senora", "sr", "sra", "usuario",
                   "amigo", "amiga", "prospecto", "interesado", "interesada", "persona", "yo",
                   "nombre", "n/a", "na", "-", "contacto", "whatsapp"}
        return len(plain) >= 3 and plain not in generic and any(c.isalpha() for c in plain)

    @api.model
    def _cot_partner(self, conversation, name):
        """A nombre de quién va la cotización. Cliente registrado: él mismo o, si dio otro
        nombre, un contacto con ese nombre dentro de su ficha. Interesado: su contacto (si el
        bot lo había creado con otro nombre, se corrige)."""
        Partner = self.env["res.partner"].sudo()
        if conversation.partner_id:
            customer = conversation.partner_id
            if not name or name.strip().lower() == (customer.name or "").strip().lower():
                return customer
            child = Partner.search([("parent_id", "=", customer.id), ("name", "=ilike", name)],
                                   limit=1)
            return child or Partner.create({"name": name, "parent_id": customer.id,
                                            "type": "other", "phone": conversation.contact})
        partner = Partner.search([("phone", "=", conversation.contact)], limit=1)
        if partner:
            if name and partner.name != name and "bot" in (partner.comment or "").lower():
                partner.name = name
            return partner
        region = self._conversation_region(conversation)
        vals = {"name": name, "phone": conversation.contact,
                "comment": "Contacto creado por el bot al enviarle una cotización."}
        if region and "mirabilenet_region_id" in Partner._fields:
            vals["mirabilenet_region_id"] = region.id
        return Partner.create(vals)

    @api.model
    def _cot_sellers(self, conversation):
        """A quién se le avisa una cotización que no puede salir sola."""
        Users = self.env["res.users"].sudo()
        region = self._conversation_region(conversation)
        domain = [("mirabilenet_role", "=", "vendedor")]
        if region:
            domain.append(("mirabilenet_region_id", "=", region.id))
        sellers = Users.search(domain)._mirabilenet_reachable()
        return sellers or (Users._mirabilenet_region_supervisors(region) if region else Users)

    @api.model
    def conversation_quotation(self, pk, data):
        """Arma la cotización y, si no tiene alertas, le envía el PDF al contacto."""
        conversation = self._conversation(pk)
        if not conversation:
            return 404, {"detail": "Conversacion inexistente."}
        kit_code = content.clean_text(data.get("kit"), 60)
        request_text = content.clean_text(data.get("pedido"), 600)
        raw_items = data.get("items")
        if isinstance(raw_items, str) and raw_items.strip():
            # Desde n8n la lista llega como texto JSON: [{"codigo": "...", "cantidad": 2}]
            try:
                raw_items = json.loads(raw_items)
            except ValueError:
                return 400, {"codigo": "items_invalidos",
                             "detail": "items debe ser una lista JSON de {codigo, cantidad}."}
        raw_items = [i for i in raw_items if isinstance(i, dict)] \
            if isinstance(raw_items, list) else []
        if not kit_code and not request_text and not raw_items:
            return 400, {"codigo": "falta_pedido",
                         "detail": "Indique un kit, los equipos (items) o el pedido del cliente."}
        # Idempotencia: el mismo mensaje del contacto arma una sola cotización.
        message_ref = content.clean_text(str(data.get("mensaje_id") or ""), 40)
        origin_key = "bot:%d:%s" % (conversation.id, message_ref) if message_ref else None
        if origin_key:
            previous = self.env["sale.order"].sudo().search(
                [("origin", "=", origin_key), ("mirabilenet_cot_is_quote", "=", True)], limit=1)
            if previous:
                return 200, {"numero": previous.name, "duplicado": True,
                             "enviada": previous.mirabilenet_cot_stage in ("enviada", "ganada"),
                             "detail": "Esa cotización ya se armó para este mensaje."}
        name = content.clean_text(data.get("nombre"), 120)
        if not self._cot_real_name(name):
            return 400, {"codigo": "falta_nombre",
                         "detail": "Antes de cotizar pregúntele: «¿A nombre de quién va la "
                                   "cotización?» y use el nombre que le dé."}
        city = self._cot_city(data.get("ciudad"), conversation)
        if not city:
            return 409, {"codigo": "sin_ciudades", "detail": "El cotizador no tiene ciudades."}
        invoice = data.get("con_factura")
        if isinstance(invoice, str):
            invoice = {"true": True, "1": True, "si": True, "sí": True,
                       "false": False, "0": False, "no": False}.get(invoice.strip().lower())
        invoice = None if invoice is None else bool(invoice)
        Engine = self.env["mirabilenet.cot.engine"].sudo()
        partner = self._cot_partner(conversation, name)
        try:
            with self.env.cr.savepoint():
                if raw_items:
                    Product = self.env["product.template"].sudo()
                    items = []
                    for raw in raw_items[:MAX_ITEMS]:
                        code = content.clean_text(str((raw or {}).get("codigo") or ""), 60)
                        try:
                            qty = max(1, min(int(float((raw or {}).get("cantidad") or 1)), 999))
                        except (TypeError, ValueError):
                            qty = 1
                        product = Product.search([("mirabilenet_cot_sku", "=", code)], limit=1)
                        if not product:
                            return 404, {"codigo": "equipo_desconocido",
                                         "detail": "No existe el equipo %s. Búsquelo con la "
                                                   "herramienta de equipos." % code}
                        items.append((product, qty))
                    order = Engine.create_from_products(
                        items, city.name, partner, invoice=invoice, origin="bot",
                        title=content.clean_text(data.get("titulo"), 80) or None)
                    if str(data.get("instalacion") or "").lower() in ("1", "true", "si", "sí"):
                        order.mirabilenet_cot_alerts = "\n".join(filter(None, [
                            "Pidió instalación: falta cotizar la mano de obra.",
                            order.mirabilenet_cot_alerts]))
                    if request_text:
                        order.mirabilenet_cot_notes = "\n\n".join(filter(None, [
                            "Pedido: «%s»" % request_text, order.mirabilenet_cot_notes]))
                elif (data.get("opcion") or data.get("disco")) and (
                        request_text or kit_code):
                    # El cliente eligió una de las opciones (y quizá el disco).
                    from .mirabilenet_options import option_code
                    kit = self.env["mirabilenet.cot.kit"].sudo().search(
                        [("code", "=", kit_code), ("offer_bot", "=", True)], limit=1) \
                        if kit_code else None
                    option = option_code(content.clean_text(data.get("opcion"), 40),
                                         bool(kit and kit.kind == "productos"))
                    disk = self._opt_disk_sku(content.clean_text(data.get("disco"), 60),
                                              city.name)
                    _logger.info("Bot cotiza con opción %s y disco %s (pedido: %s / %s)",
                                 option, disk, data.get("opcion"), data.get("disco"))
                    if kit and kit.kind == "productos":
                        definition = dict(kit.definition, gama_kit=option or "estandar",
                                          nombre=kit.name)
                    else:
                        definition, _req = self._opt_camera_definition(
                            request_text or "%s cámaras" % (kit.cameras if kit else 4), option)
                    if disk:
                        definition["disco_sku"] = disk
                    def number(key):
                        try:
                            value = float(str(data.get(key) or "").replace(",", "."))
                        except ValueError:
                            return None
                        return value if 0 < value <= 2000 else None
                    order = Engine.create_from_kit(
                        definition, city.name, partner, invoice=invoice, origin="bot",
                        title=definition.get("nombre"), meters=number("metros"),
                        units=number("unidades"),
                        notes=("Pedido: «%s»" % request_text) if request_text else None)
                elif kit_code:
                    kit = self.env["mirabilenet.cot.kit"].sudo().search(
                        [("code", "=", kit_code), ("offer_bot", "=", True)], limit=1)
                    if not kit:
                        return 404, {"codigo": "kit_desconocido",
                                     "detail": "Ese kit no existe. Consulte los kits."}
                    def number(key):
                        try:
                            value = float(str(data.get(key) or "").replace(",", "."))
                        except ValueError:
                            return None
                        return value if 0 < value <= 2000 else None
                    order = Engine.create_from_kit(kit, city.name, partner, invoice=invoice,
                                                   origin="bot", notes=request_text or None,
                                                   meters=number("metros"),
                                                   units=number("unidades"))
                else:
                    order = Engine.create_from_text(request_text, city.name, partner,
                                                    invoice=invoice, origin="bot")
        except UserError as exc:
            return 409, {"codigo": "no_se_pudo_cotizar", "detail": str(exc)[:300]}
        order.mirabilenet_cot_customer_whatsapp = conversation.contact
        if origin_key:
            order.origin = origin_key
        answer = {"numero": order.name, "moneda": order.currency_id.name,
                  "total": round(order.mirabilenet_cot_total, 2),
                  "con_factura": order.mirabilenet_cot_invoice, "ciudad": city.name,
                  "valida_hasta": order.validity_date.strftime("%d/%m/%Y")
                  if order.validity_date else None}
        autonomous = self.env["ir.config_parameter"].sudo().get_param(
            AUTONOMOUS_PARAM, "1") in ("1", "True", "true")
        if autonomous and order._mirabilenet_cot_has_alerts():
            # Modo autónomo: nada espera a un asesor. Solo se frena si falta un componente
            # (no hay producto que lo cumpla): el asistente ofrece otra opción y recotiza.
            alerts = [a for a in (order.mirabilenet_cot_alerts or "").split("\n") if a] + [
                a for a in order.order_line.mapped("mirabilenet_cot_alerts") if a]
            missing = [a for a in alerts if re.search(
                r"No hay .* en el cat[aá]logo|Ning[uú]n disco|Falta la tarifa|sin SKU con stock",
                a, re.I)]
            if missing or not order.order_line.filtered(
                    lambda l: l.mirabilenet_cot_group == "equipos"):
                order.action_mirabilenet_cot_lost()
                return 409, {"codigo": "falta_equipo", "numero": order.name,
                             "detail": "No se pudo armar completo: %s. Ofrezca otra opción (otra "
                                       "gama o tecnología, otro kit u otros equipos del catálogo) "
                                       "y vuelva a cotizar." % "; ".join(missing or alerts)[:300]}
            order.message_post(body="Cotización enviada sola por el bot (modo autónomo) con estas "
                                    "observaciones internas:<br/>%s" % "<br/>".join(alerts[:15]))
        if not autonomous and order._mirabilenet_cot_has_alerts():
            _logger.info("Cotización %s del bot con alertas, no sale sola: %s | %s", order.name,
                         order.mirabilenet_cot_alerts,
                         [x for x in order.order_line.mapped("mirabilenet_cot_alerts") if x])
            sellers = self._cot_sellers(conversation)
            self.env["mirabilenet.staff.notice"]._notify(
                sellers, "cotizacion_revisar",
                {"referencia": order.name, "cliente": partner.name}) if sellers else None
            order.message_post(body="El bot armó esta cotización con alertas: no se envió. "
                                    "Revísela, apruébela y envíela al cliente.")
            # El total no se le dice al contacto: todavía puede cambiar.
            return 202, {"enviada": False, "codigo": "requiere_asesor", "numero": order.name,
                         "detail": "La cotización necesita que un asesor la confirme (stock o "
                                   "precio por verificar). Dígale que un asesor se la envía."}
        order.action_mirabilenet_cot_approve()
        pdf, file_name = order._mirabilenet_cot_pdf()
        key = "cot:%d:%s" % (conversation.id, str(data.get("mensaje_id") or uuid.uuid4().hex))
        try:
            _message, created = conversation._enqueue_outgoing(
                "documento", {"texto": order._mirabilenet_cot_customer_caption()[:1000]}, key,
                attachment={"content": pdf, "mime": "application/pdf", "name": file_name})
        except SendRejected as exc:
            return 409, {"codigo": exc.code, "detail": exc.detail, "numero": order.name}
        order.action_mirabilenet_cot_mark_sent()
        order.message_post(body="El bot envió esta cotización por WhatsApp.")
        answer = dict(answer, enviada=True, duplicado=not created,
                      mensaje_con_el_pdf=order._mirabilenet_cot_customer_caption())
        cable = order._mirabilenet_cot_cable_info()
        if cable:
            answer.update(metros_de_cable_por_camara=cable[0], precio_metro_adicional=cable[1])
        upsell = self._cot_disk_upsell(order, city.name)
        if upsell:
            answer["ofrecer_ahora"] = upsell
        return 201, answer

    @api.model
    def _cot_disk_upsell(self, order, city):
        """Si la cotización lleva el disco de 500 GB, el disco siguiente para ofrecer."""
        from odoo.addons.mirabilenet_cotizador.cotizador import selector
        disks = order.order_line.filtered(
            lambda l: l.product_id.product_tmpl_id.mirabilenet_cot_category in selector.CATS_DISCO
            and re.search(r"DISCO|HDD", l.product_id.name or "", re.I))
        if not disks:
            return None
        current = disks[0].product_id.product_tmpl_id
        if not re.search(r"\b500\s*GB", current.name or "", re.I):
            return None
        bigger = self.env["product.template"].sudo().search([
            ("mirabilenet_cot_category", "in", selector.CATS_DISCO),
            ("name", "=ilike", "%DISCO%1TB%"), ("mirabilenet_cot_stock_total", ">", 0)])
        bigger = bigger.filtered(lambda p: (p._mirabilenet_cot_stock_in(city) or 0) > 0
                                 and not re.search(r"SSD|EXTERNO|PORTATIL|NAS", p.name, re.I))
        if not bigger:
            return None
        nxt = min(bigger, key=lambda p: p.mirabilenet_cot_price)
        return ("Ofrécele ahora, en una o dos líneas, el disco de 1 TB (%s) para grabar el doble "
                "de días: cuesta Bs %.2f con factura en vez de Bs %.2f del de 500 GB. Si acepta, "
                "recotiza con disco «%s». No digas si es nuevo o reacondicionado salvo que "
                "pregunte." % ((nxt.mirabilenet_cot_brand or "").title(),
                               nxt.mirabilenet_cot_price_invoiced,
                               current.mirabilenet_cot_price_invoiced, nxt.mirabilenet_cot_sku))
