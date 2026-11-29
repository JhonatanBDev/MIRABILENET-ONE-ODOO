"""Herramientas para que el bot cierre la venta él mismo.

- install_slots: cupos de instalación de la región, según la lista de espera.
- signup: alta de internet. Crea el cliente (estado prospecto) y su servicio pendiente de
  instalación con la fecha y franja elegidas; la instalación se paga al técnico.
- quotation_accept: el cliente acepta una cotización. Se confirma la venta, se agenda la
  instalación si corresponde y se le envía el QR con el anticipo.
Todo es idempotente por conversación (alta) o por cotización (aceptación)."""
import base64
import logging
import re

from odoo import _, api, fields, models

from odoo.addons.mirabilenet_whatsapp.whatsapp import content
from odoo.addons.mirabilenet_whatsapp.whatsapp.content import SendRejected

_logger = logging.getLogger(__name__)
CI_RE = re.compile(r"^\d{5,10}(-?[0-9A-Z]{1,2})?$")
NIT_RE = re.compile(r"^\d{5,15}$")
SUPERVISOR_ROLES = ("admin_regional", "noc")


def _float(value):
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return 0.0


class MirabilenetN8nApi(models.AbstractModel):
    _inherit = "mirabilenet.n8n.api"

    # ------------------------------------------------------------------ ayudas
    @api.model
    def _bot_region(self, conversation, locality=None):
        if conversation.partner_id.mirabilenet_region_id:
            return conversation.partner_id.mirabilenet_region_id
        return self._region_by_locality(locality) or self._conversation_region(conversation)

    @api.model
    def _bot_coverage(self, region, zone_name):
        """Estado de cobertura de la zona en la región: «Cobertura disponible», «Cobertura
        parcial», «Proximamente», «no_registrada» o «sin_datos» (la región no tiene zonas)."""
        listing = [c for c in self._coverage() if c["region"] == region.name]
        if not listing:
            return "sin_datos"
        text = (zone_name or "").strip().lower()
        for c in listing:
            if text and text in (c["zona"].strip().lower(), (c["sector"] or "").strip().lower()):
                return c["estado"]
        return "no_registrada"

    @api.model
    def _bot_plan(self, name, region):
        name = content.clean_text(name, 80)
        if not name:
            return self.env["product.template"]
        domain = [("mirabilenet_is_plan", "=", True), "|",
                  ("mirabilenet_region_id", "=", False), ("mirabilenet_region_id", "=", region.id)]
        plans = self._published_plans(domain + [("name", "=ilike", name)], "id", 2)
        if len(plans) != 1:
            plans = self._published_plans(domain + [("name", "ilike", name)], "id", 2)
        return plans if len(plans) == 1 else self.env["product.template"]

    @api.model
    def _bot_identity(self, data):
        """(nombre, ci, error)."""
        name = content.clean_text(data.get("nombre"), 120)
        ci = re.sub(r"[\s.]", "", content.clean_text(data.get("ci"), 20)).upper()
        if len(name.split()) < 2:
            return name, ci, (400, {"codigo": "falta_nombre_completo",
                                    "detail": "Hace falta el nombre y apellido."})
        if not CI_RE.match(ci):
            return name, ci, (400, {"codigo": "ci_invalido",
                                    "detail": "El CI debe tener solo números (5 a 10) y, si "
                                              "tiene, el complemento."})
        return name, ci, None

    @api.model
    def _bot_location(self, data):
        lat, lng = _float(data.get("latitud")), _float(data.get("longitud"))
        if not (-23.5 <= lat <= -9.5 and -70 <= lng <= -57.4):   # Bolivia, aproximado
            lat = lng = 0.0
        return lat, lng

    @api.model
    def _bot_slot(self, region, data):
        """(fecha, franja, error). Si el cupo pedido ya no está, devuelve los libres."""
        Agenda = self.env["mirabilenet.bot.agenda"]
        day = content.clean_text(data.get("fecha"), 10)
        slot = content.clean_text(data.get("franja"), 10).lower().replace("ñ", "n")
        if not day or not slot:
            return None, None, (400, {"codigo": "falta_agenda",
                                      "detail": "Indique fecha y franja de un cupo libre.",
                                      **Agenda.free_slots(region)})
        if not Agenda.check_slot(region, day, slot):
            return None, None, (409, {"codigo": "cupo_ocupado",
                                      "detail": "Ese cupo ya no está libre; ofrezca otro.",
                                      **Agenda.free_slots(region)})
        return fields.Date.to_date(day), slot, None

    @api.model
    def _bot_alert_staff(self, record, region, summary, note):
        """Actividad para los supervisores de la región (o el administrador)."""
        users = self.env["res.users"].sudo().search([
            ("mirabilenet_role", "in", SUPERVISOR_ROLES),
            ("mirabilenet_region_id", "=", region.id)]) if region else self.env["res.users"]
        users = users or self.env.ref("base.user_admin")
        activity_type = self.env.ref("mail.mail_activity_data_todo", raise_if_not_found=False)
        for user in users[:3]:
            try:
                record.sudo().activity_schedule(
                    activity_type_id=activity_type.id if activity_type else False,
                    summary=summary[:120], note=note, user_id=user.id)
            except Exception:  # noqa: BLE001 - el aviso nunca frena la venta
                _logger.exception("No se pudo crear la actividad para %s", user.login)

    # ------------------------------------------------------------------ cupos
    @api.model
    def conversation_install_slots(self, pk, params):
        conversation = self._conversation(pk)
        if not conversation:
            return 404, {"detail": "Conversacion inexistente."}
        region = self._bot_region(conversation, (params or {}).get("zona"))
        if not region:
            return 409, {"codigo": "sin_region", "detail": "No sé en qué región instalar."}
        return 200, self.env["mirabilenet.bot.agenda"].free_slots(region)

    # ------------------------------------------------------------------ alta de internet
    @api.model
    def conversation_signup(self, pk, data):
        conversation = self._conversation(pk)
        if not conversation:
            return 404, {"detail": "Conversacion inexistente."}
        Service = self.env["mirabilenet.service"].sudo()
        previous = Service.search([("mirabilenet_bot_conversation_id", "=", conversation.id),
                                   ("state", "!=", "baja")], limit=1)
        if previous:
            return 200, dict(self._bot_signup_json(previous), duplicado=True)
        if conversation.partner_id:
            return 409, {"codigo": "ya_es_cliente",
                         "detail": "Este número ya es cliente: un cambio de plan o un segundo "
                                   "servicio lo gestiona soporte."}
        name, ci, error = self._bot_identity(data)
        if error:
            return error
        address = content.clean_text(data.get("direccion"), 200)
        reference = content.clean_text(data.get("referencia"), 200)
        zone_name = content.clean_text(data.get("zona"), 80)
        lat, lng = self._bot_location(data)
        if len(address) < 5:
            return 400, {"codigo": "falta_direccion", "detail": "Hace falta la dirección."}
        if not (lat or lng) and len(reference) < 5:
            return 400, {"codigo": "falta_ubicacion",
                         "detail": "Pida que comparta su ubicación por WhatsApp o una "
                                   "referencia clara de cómo llegar."}
        region = self._bot_region(conversation, zone_name)
        if not region:
            return 409, {"codigo": "sin_region", "detail": "No sé en qué región instalar."}
        coverage = self._bot_coverage(region, zone_name)
        if coverage == "Proximamente":
            return 409, {"codigo": "sin_cobertura_aun",
                         "detail": "En esa zona todavía no hay servicio."}
        plan = self._bot_plan(data.get("plan"), region)
        if not plan:
            return 404, {"codigo": "plan_desconocido",
                         "detail": "No encuentro ese plan publicado en la región %s; consulte "
                                   "los planes." % region.name}
        day, slot, error = self._bot_slot(region, data)
        if error:
            return error
        zone = self.env["mirabilenet.zone"].sudo().search(
            [("region_id", "=", region.id), "|", ("name", "=ilike", zone_name),
             ("sector", "=ilike", zone_name)], limit=1) if zone_name else False
        Partner = self.env["res.partner"].sudo()
        partner = Partner.search([("phone", "=", conversation.contact),
                                  ("mirabilenet_is_customer", "=", False)], limit=1)
        vals = {"name": name, "mirabilenet_is_customer": True, "mirabilenet_region_id": region.id,
                "phone": conversation.contact, "mirabilenet_whatsapp": conversation.contact,
                "street": address, "mirabilenet_ci": ci,
                "comment": "Alta hecha por el bot de WhatsApp."}
        if zone:
            vals["mirabilenet_zone_id"] = zone.id
        nit = re.sub(r"\D", "", content.clean_text(data.get("nit"), 20))
        if nit and NIT_RE.match(nit):
            vals.update({"vat": nit, "mirabilenet_requires_invoice": True})
            legal = content.clean_text(data.get("razon_social"), 120)
            if legal and "mira_siat_legal_name" in Partner._fields:
                vals["mira_siat_legal_name"] = legal
        if partner:
            partner.write(vals)
        else:
            partner = Partner.create(vals)
        notes = ["Alta por el bot de WhatsApp (conversación %d)." % conversation.id,
                 "Cobertura de la zona: %s." % {"sin_datos": "sin zonas cargadas, a confirmar",
                                                "no_registrada": "zona no registrada, a confirmar"
                                                }.get(coverage, coverage),
                 "La instalación se cobra al instalar."]
        if reference:
            notes.append("Referencia: %s" % reference)
        service = Service.create({
            "partner_id": partner.id, "region_id": region.id, "plan_id": plan.id,
            "install_address": address, "notes": "\n".join(notes),
            "mirabilenet_install_date": day, "mirabilenet_install_slot": slot,
            "mirabilenet_install_lat": lat, "mirabilenet_install_lng": lng,
            "mirabilenet_install_reference": reference or False,
            "mirabilenet_bot_conversation_id": conversation.id, "mirabilenet_bot_signup": True,
        })
        conversation.partner_id = partner
        origin = "whatsapp:conversacion:%d" % conversation.id
        Lead = self.env["crm.lead"].sudo()
        lead = Lead.search([("mirabilenet_origin", "=", origin)], limit=1)
        won = self.env["crm.stage"].sudo().search([("is_won", "=", True)], limit=1)
        lead_vals = {"mirabilenet_customer_id": partner.id, "mirabilenet_status": "convertido"}
        if won:
            lead_vals["stage_id"] = won.id
        if lead:
            lead.write(lead_vals)
        else:
            Lead.create(dict(lead_vals, name="Alta por WhatsApp: %s" % name, contact_name=name,
                             type="opportunity", phone=conversation.contact[:40],
                             mirabilenet_region_id=region.id, mirabilenet_origin=origin,
                             mirabilenet_plan_interest=plan.name, partner_id=partner.id))
        when = self.env["mirabilenet.bot.agenda"].label(day, slot)
        self._bot_alert_staff(
            partner, region, "Instalar %s: %s" % (plan.name, when),
            "<p>Alta hecha por el bot. %s, CI %s, %s. %s</p>" % (
                name, ci, address, service.mirabilenet_install_map or reference or ""))
        self.env["mirabilenet.audit.log"]._log(
            "crear", "Alta por el bot de WhatsApp: %s (%s)" % (name, plan.name), record=service,
            region=region, payload={"conversacion_id": conversation.id, "cobertura": coverage})
        return 201, dict(self._bot_signup_json(service), duplicado=False,
                         cobertura=coverage)

    @api.model
    def _bot_signup_json(self, service):
        Agenda = self.env["mirabilenet.bot.agenda"]
        return {
            "solicitud": service.partner_id.mirabilenet_code or service.name,
            "plan": service.plan_id.name, "precio_mensual": round(service.monthly_price, 2),
            "moneda": service.currency_id.name,
            "instalacion": Agenda.label(service.mirabilenet_install_date,
                                        service.mirabilenet_install_slot)
            if service.mirabilenet_install_date else None,
            "estado": "Pendiente de instalación",
        }

    # ------------------------------------------------------------------ aceptar cotización
    @api.model
    def conversation_quotation_accept(self, pk, data):
        conversation = self._conversation(pk)
        if not conversation:
            return 404, {"detail": "Conversacion inexistente."}
        number = content.clean_text(data.get("numero"), 30).upper()
        Order = self.env["sale.order"].sudo()
        order = Order.search([("name", "=", number), ("mirabilenet_cot_is_quote", "=", True),
                              ("mirabilenet_cot_customer_whatsapp", "=", conversation.contact)],
                             limit=1)
        if not order:
            return 404, {"codigo": "cotizacion_desconocida",
                         "detail": "No encuentro esa cotización para este número."}
        if order.mirabilenet_cot_stage == "ganada":
            return 200, dict(self._bot_order_json(order), duplicado=True)
        if order.mirabilenet_cot_stage not in ("aprobada", "enviada"):
            return 409, {"codigo": "requiere_asesor",
                         "detail": "Esa cotización todavía la revisa un asesor."}
        today = self.env["mirabilenet.bot.agenda"]._today()
        if order.validity_date and order.validity_date < today:
            return 409, {"codigo": "cotizacion_vencida",
                         "detail": "La cotización venció: vuelva a cotizar (los precios "
                                   "pueden cambiar)."}
        name, ci, error = self._bot_identity(dict(data, nombre=data.get("nombre")
                                                  or order.partner_id.name))
        if error:
            return error
        address = content.clean_text(data.get("direccion"), 200)
        if len(address) < 5:
            return 400, {"codigo": "falta_direccion",
                         "detail": "Hace falta la dirección de instalación o entrega."}
        region = self._bot_region(conversation, content.clean_text(data.get("zona"), 80))
        install = str(data.get("instalacion") or "").lower() in ("1", "true", "si", "sí") or any(
            line.mirabilenet_cot_group == "mano_obra" for line in order.order_line)
        day = slot = None
        if install:
            if not region:
                return 409, {"codigo": "sin_region", "detail": "No sé en qué región instalar."}
            day, slot, error = self._bot_slot(region, data)
            if error:
                return error
        lat, lng = self._bot_location(data)
        partner = order.partner_id
        partner_vals = {"mirabilenet_ci": ci, "street": partner.street or address}
        nit = re.sub(r"\D", "", content.clean_text(data.get("nit"), 20))
        if nit and NIT_RE.match(nit):
            partner_vals["vat"] = nit
            legal = content.clean_text(data.get("razon_social"), 120)
            if legal and "mira_siat_legal_name" in partner._fields:
                partner_vals["mira_siat_legal_name"] = legal
        if region and not partner.mirabilenet_region_id:
            partner_vals["mirabilenet_region_id"] = region.id
        partner.write(partner_vals)
        share = self.env["mirabilenet.bot.agenda"]._param("anticipo")
        try:
            share = min(max(float(share), 0.0), 1.0)
        except ValueError:
            share = 0.5
        total = order.mirabilenet_cot_total or order.amount_total
        order.write({
            "mirabilenet_install_address": address, "mirabilenet_install_lat": lat,
            "mirabilenet_install_lng": lng,
            "mirabilenet_install_reference": content.clean_text(data.get("referencia"), 200)
            or False,
            "mirabilenet_install_date": day, "mirabilenet_install_slot": slot,
            "mirabilenet_bot_region_id": region.id if region else False,
            "mirabilenet_bot_conversation_id": conversation.id,
            "mirabilenet_bot_advance": round(total * share, 2),
            "mirabilenet_bot_advance_state": "pendiente" if share > 0 else "no_aplica",
        })
        order.action_mirabilenet_cot_won()
        order.message_post(body=_("El cliente aceptó la cotización por WhatsApp (bot)."))
        qr = self._bot_send_advance_qr(conversation, order, region, data.get("mensaje_id"))
        when = self.env["mirabilenet.bot.agenda"].label(day, slot) if day else "sin instalación"
        self._bot_alert_staff(order, region, "Venta confirmada por el bot: %s" % order.name,
                              "<p>%s, CI %s. %s. Anticipo %s %s (%s).</p>" % (
                                  name, ci, when, order.currency_id.name,
                                  order.mirabilenet_bot_advance, qr.get("estado")))
        return 201, dict(self._bot_order_json(order), duplicado=False, qr=qr)

    @api.model
    def _bot_send_advance_qr(self, conversation, order, region, message_id):
        if order.mirabilenet_bot_advance_state != "pendiente":
            return {"estado": "sin_anticipo"}
        qr = self.env["mirabilenet.payment.qr"].sudo()._current(region) if region else None
        if not qr or not qr.image:
            self.env["mirabilenet.integration.alert"]._raise(
                "qr-faltante-venta:%s" % (region.id if region else 0), "Bot con IA",
                "Anticipo de venta", "El bot confirmó la venta %s y no hay QR de pago vigente "
                "en la región %s: envíele al cliente cómo pagar el anticipo."
                % (order.name, region.name if region else "?"))
            return {"estado": "sin_qr"}
        raw = base64.b64decode(qr.image)
        mime = content.real_type(raw)
        if mime not in ("image/jpeg", "image/png"):
            return {"estado": "sin_qr"}
        text = ("💳 *Anticipo del pedido %s*: %s %s\nCuando pagues, mándanos por aquí la foto "
                "o el PDF del comprobante." % (order.name, order.currency_id.name,
                                                 "%.2f" % order.mirabilenet_bot_advance))
        try:
            conversation._enqueue_outgoing(
                "imagen", {"texto": text[:1024]},
                "anticipo:%d:%s" % (order.id, message_id or "qr"),
                attachment={"content": raw, "mime": mime,
                            "name": content.safe_file_name("qr-anticipo-%s" % order.name, mime)})
        except SendRejected as exc:
            return {"estado": "no_enviado", "detalle": exc.detail}
        return {"estado": "enviado"}

    @api.model
    def _bot_order_json(self, order):
        Agenda = self.env["mirabilenet.bot.agenda"]
        return {
            "pedido": order.name, "total": round(order.mirabilenet_cot_total or order.amount_total, 2),
            "moneda": order.currency_id.name,
            "anticipo": round(order.mirabilenet_bot_advance, 2),
            "estado_anticipo": dict(order._fields["mirabilenet_bot_advance_state"].selection).get(
                order.mirabilenet_bot_advance_state),
            "instalacion": Agenda.label(order.mirabilenet_install_date,
                                        order.mirabilenet_install_slot)
            if order.mirabilenet_install_date and order.mirabilenet_install_slot else None,
        }

    # ------------------------------------------------------------------ soporte
    @api.model
    def conversation_service(self, pk):
        status, data = super().conversation_service(pk)
        if status != 200:
            return status, data
        conversation = self._conversation(pk)
        Agenda = self.env["mirabilenet.bot.agenda"]
        pending = self.env["mirabilenet.service"].sudo().search([
            ("partner_id", "=", conversation.partner_id.id),
            ("state", "=", "pendiente_instalacion"), ("mirabilenet_install_date", "!=", False)])
        if pending:
            data["instalaciones_agendadas"] = [
                {"plan": s.plan_id.name, "cuando": Agenda.label(s.mirabilenet_install_date,
                                                                s.mirabilenet_install_slot)}
                for s in pending]
        orders = self.env["sale.order"].sudo().search([
            ("mirabilenet_bot_conversation_id", "=", conversation.id), ("state", "=", "sale")],
            order="id desc", limit=3)
        if orders:
            data["pedidos"] = [self._bot_order_json(o) for o in orders]
        return status, data
