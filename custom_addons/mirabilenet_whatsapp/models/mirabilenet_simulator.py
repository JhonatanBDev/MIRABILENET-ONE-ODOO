"""Simulador tipo WhatsApp del panel (Mensajería > Simulador).

Una persona del equipo escribe como si fuera el contacto: el mensaje recorre el circuito real
(Odoo → n8n → asistente → Odoo) y la respuesta vuelve por el canal «simulador», que nunca sale
a Meta. «Reiniciar» borra el chat de prueba y lo que el asistente creó en él (consultas,
cotizaciones, altas), para volver a probar desde cero."""
import logging
import uuid

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from ..whatsapp import content, phones
from .mirabilenet_support_case import OPERATOR

_logger = logging.getLogger(__name__)
#: Número de prueba por defecto: un prospecto que no es cliente.
DEFAULT_CONTACT = "59170000001"


class MirabilenetConversation(models.Model):
    _inherit = "mirabilenet.conversation"

    # ------------------------------------------------------------------ ayudas
    @api.model
    def _sim_check(self):
        if not self.env.su and not self.env.user.has_group(OPERATOR):
            raise AccessError(_("Su rol no usa el simulador."))

    @api.model
    def _sim_contact(self, contact):
        try:
            return phones.normalize_number(contact or DEFAULT_CONTACT)
        except phones.NotSendable as exc:
            raise UserError(str(exc)) from exc

    @api.model
    def _sim_conversation(self, contact):
        return self.sudo().search([("channel", "=", "simulador"), ("contact", "=", contact)],
                                  limit=1)

    def _sim_messages(self, after_id=0):
        self.ensure_one()
        Message = self.env["mirabilenet.conversation.message"].sudo()
        tz = self.env["ir.config_parameter"].sudo().get_param("mirabilenet.timezone",
                                                               "America/La_Paz")
        rows = []
        for m in Message.search([("conversation_id", "=", self.id), ("id", ">", after_id)],
                                order="create_date, id"):
            data = m.data or {}
            stamp = fields.Datetime.context_timestamp(self.with_context(tz=tz), m.create_date)
            row = {"id": m.id, "de": "contacto" if m.direction == "entrante" else (
                "persona" if m.origin == "persona" else "bot"),
                   "tipo": m.kind, "texto": m.text or "", "hora": stamp.strftime("%H:%M"),
                   "estado": m.state or "", "error": m.error_detail or ""}
            if m.kind == "ubicacion":
                row["ubicacion"] = {k: data.get(k) for k in ("latitud", "longitud")}
            if m.kind in ("imagen", "documento"):
                row["archivo"] = {"nombre": data.get("archivo_nombre") or m.kind,
                                  "mime": data.get("mime") or "",
                                  "url": "/web/content/mirabilenet.conversation.message/%d/file"
                                         % m.id if m.file else ""}
            if data.get("botones"):
                row["botones"] = [b.get("titulo") or b.get("title") or str(b)
                                  for b in data["botones"]][:3]
            rows.append(row)
        return rows

    # ------------------------------------------------------------------ llamadas del panel
    @api.model
    def sim_options(self):
        """Regiones y algunos clientes con WhatsApp, para elegir con quién simular."""
        self._sim_check()
        regions = self.env["mirabilenet.region"].sudo().search([])
        partners = self.env["res.partner"].sudo().search(
            [("mirabilenet_is_customer", "=", True), ("mirabilenet_whatsapp", "!=", False)],
            limit=30, order="name")
        return {
            "contacto_por_defecto": DEFAULT_CONTACT,
            "regiones": [{"id": r.id, "nombre": r.name} for r in regions],
            "region_usuario": self.env.user.mirabilenet_region_id.id or (
                regions[:1].id if regions else False),
            "clientes": [{"nombre": p.name, "numero": p.mirabilenet_whatsapp,
                          "region": p.mirabilenet_region_id.name or ""} for p in partners],
        }

    @api.model
    def sim_load(self, contact, after_id=0):
        self._sim_check()
        contact = self._sim_contact(contact)
        conversation = self._sim_conversation(contact)
        partner = self.env["mirabilenet.whatsapp.message"]._partner_by_number(contact)
        if not conversation:
            return {"contacto": contact, "conversacion_id": False, "mensajes": [],
                    "estado": "bot", "cliente": partner.sudo().name or False, "pendientes": 0}
        pending = self.env["mirabilenet.n8n.event"].sudo().search_count([
            ("state", "=", "pendiente")])
        return {"contacto": contact, "conversacion_id": conversation.id,
                "mensajes": conversation._sim_messages(after_id),
                "estado": conversation.state,
                "region": conversation.region_id.name or "",
                "cliente": (conversation.partner_id or partner).sudo().name or False,
                "pendientes": pending}

    @api.model
    def sim_send(self, contact, text=None, region_id=False, location=None, image=None):
        """Mensaje del contacto: texto, ubicación compartida o una foto (comprobante, módem)."""
        self._sim_check()
        contact = self._sim_contact(contact)
        partner = self.env["mirabilenet.whatsapp.message"]._partner_by_number(contact)
        region = partner.sudo().mirabilenet_region_id or (
            self.env["mirabilenet.region"].sudo().browse(int(region_id)).exists()
            if region_id else self.env.user.mirabilenet_region_id)
        existing = self._sim_conversation(contact)
        if existing and region and existing.region_id != region and not partner:
            existing.sudo().write({"region_id": region.id})
        if image:
            import base64
            raw = base64.b64decode((image or {}).get("b64") or "")
            mime = content.real_type(raw) if raw else ""
            if mime not in ("image/jpeg", "image/png", "application/pdf"):
                raise UserError(_("Envíe una foto JPG o PNG, o un PDF."))
            name = content.clean_text(image.get("nombre"), 80) or "foto"
            kind = "documento" if mime == "application/pdf" else "imagen"
            conversation, message, _created = self._register_incoming(
                "simulador", contact, kind, text=content.clean_text(text, 500) or "",
                data={"mime": mime, "archivo_nombre": name},
                external_id="sim-in-%s" % uuid.uuid4().hex, partner=partner, region=region)
            message.sudo().write({"file": base64.b64encode(raw)})
            handled, proof = conversation._sim_image(message, raw, mime)
            if handled != "foto_equipo":
                conversation._notify_n8n(message, handled, proof)
            return {"conversacion_id": conversation.id, "mensaje_id": message.id}
        if location:
            try:
                lat, lng = float(location.get("latitud")), float(location.get("longitud"))
            except (TypeError, ValueError):
                raise UserError(_("Ubicación no válida."))
            kind, data, body = "ubicacion", {"latitud": lat, "longitud": lng,
                                             "nombre": location.get("nombre") or "",
                                             "direccion": location.get("direccion") or ""}, ""
        else:
            body = content.clean_text(text, content.MAX_TEXT)
            if not body:
                raise UserError(_("Escriba un mensaje."))
            kind, data = "texto", None
        conversation, message, _created = self._register_incoming(
            "simulador", contact, kind, text=body, data=data,
            external_id="sim-in-%s" % uuid.uuid4().hex, partner=partner, region=region)
        conversation._notify_n8n(message)
        return {"conversacion_id": conversation.id, "mensaje_id": message.id}

    @api.model
    def sim_reset(self, contact):
        """Borra el chat de prueba y lo que el asistente creó en él."""
        self._sim_check()
        contact = self._sim_contact(contact)
        conversation = self._sim_conversation(contact)
        if not conversation:
            return {"borrados": {}}
        removed = conversation._sim_cleanup()
        Event = self.env["mirabilenet.n8n.event"].sudo()
        Event.search([("state", "=", "pendiente")]).filtered(
            lambda e: ((e.payload or {}).get("conversacion") or {}).get("id") == conversation.id
        ).unlink()
        messages = self.env["mirabilenet.conversation.message"].sudo().search(
            [("conversation_id", "=", conversation.id)])
        removed["mensajes"] = len(messages)
        messages.unlink()
        conversation.sudo().write({"state": "bot", "attended_by": False,
                                   "last_incoming_at": False, "last_outgoing_at": False})
        self.env["mirabilenet.audit.log"]._log(
            "eliminar", "Simulador reiniciado (%s)" % contact, record=conversation,
            region=conversation.region_id, payload=removed)
        return {"borrados": removed}

    def _sim_image(self, message, raw, mime):
        """(manejado, comprobante) de una imagen enviada desde el simulador. Con un cliente
        es un comprobante de pago, igual que por WhatsApp."""
        self.ensure_one()
        partner = self.sudo().partner_id
        if not partner:
            return None, None
        Proof = self.env["mirabilenet.whatsapp.proof"]
        result = Proof.sudo()._store(partner, raw, message.external_id, simulated=True)
        return "comprobante", Proof._for_bot(*result)

    def _sim_cleanup(self):
        """Lo que se borra al reiniciar. Otros módulos agregan lo suyo (ventas, altas)."""
        self.ensure_one()
        removed = {}
        Lead = self.env["crm.lead"].sudo().with_context(active_test=False)
        leads = Lead.search([("mirabilenet_origin", "in", (
            "simulador:conversacion:%d" % self.id, "whatsapp:conversacion:%d" % self.id))])
        removed["consultas"] = len(leads)
        leads.unlink()
        cases = self.env["mirabilenet.support.case"].sudo().search(
            [("conversation_id", "=", self.id)])
        removed["solicitudes"] = len(cases)
        try:
            with self.env.cr.savepoint():
                cases.unlink()
        except Exception as exc:  # noqa: BLE001 - una solicitud que no se deja borrar
            _logger.info("Simulador: no se borraron las solicitudes (%s)", exc)
            removed["solicitudes"] = 0
        return removed
