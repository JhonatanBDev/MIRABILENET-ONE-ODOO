"""Foto del módem o router en soporte técnico.

Cuando el asistente le pide al cliente una foto del equipo (luces PON/LOS, el cable de fibra),
la imagen que llega en los 30 minutos siguientes no es un comprobante: se guarda, n8n la mira
con IA (flujo «22 Soporte: mirar foto del equipo») y el asistente recibe lo que se ve
(«PON roja parpadeando, LOS roja: sin señal de fibra») para seguir el diagnóstico."""
import base64
import json
import logging
import re
from datetime import timedelta
from urllib.request import Request, urlopen

from odoo import _, api, fields, models

from odoo.addons.mirabilenet_whatsapp.whatsapp import n8n, phones
from odoo.addons.mirabilenet_whatsapp.whatsapp.gateway import WhatsAppError

_logger = logging.getLogger(__name__)
PARAM = "mirabilenet_bot_ventas."
URL_DEFAULT = "http://n8n:5678/webhook/mirabilenet-foto-equipo"
WAIT_MINUTES = 30
ASKS_PHOTO = re.compile(
    r"(foto|imagen).{0,60}(m[oó]dem|router|\bluces\b|\bONT\b|cable de fibra)"
    r"|(m[oó]dem|router|\bluces\b).{0,60}(foto|imagen)", re.I | re.S)
#: Un mensaje que habla de pagos nunca es un pedido de foto del equipo.
NOT_PHOTO = re.compile(r"comprobante|anticipo|\bpag[oa]|\bQR\b|transferencia", re.I)


class MirabilenetConversation(models.Model):
    _inherit = "mirabilenet.conversation"

    mirabilenet_photo_until = fields.Datetime(
        string="Espera foto del equipo hasta", readonly=True,
        help="El asistente pidió una foto del módem: la imagen que llegue hasta esta hora se "
             "analiza como foto del equipo, no como comprobante.")

    def _expects_equipment_photo(self):
        self.ensure_one()
        until = self.sudo().mirabilenet_photo_until
        if not (until and until > fields.Datetime.now()):
            return False
        # Una foto ya recibida después del pedido «consume» la espera.
        return not self.env["mirabilenet.bot.photo"].sudo().search_count([
            ("conversation_id", "=", self.id),
            ("create_date", ">=", until - timedelta(minutes=WAIT_MINUTES))])

    def _enqueue_outgoing(self, kind, content_data, key, origin="bot", attachment=None):
        result = super()._enqueue_outgoing(kind, content_data, key, origin=origin,
                                           attachment=attachment)
        text = (content_data or {}).get("texto") or ""
        if origin == "bot" and ASKS_PHOTO.search(text) and not NOT_PHOTO.search(text):
            self.sudo().write({"mirabilenet_photo_until": fields.Datetime.now()
                               + timedelta(minutes=WAIT_MINUTES)})
        return result

    @api.model
    def _handle_by_system(self, incoming):
        if incoming.get("type") == "image":
            try:
                contact = phones.normalize_number(str(incoming.get("from") or ""))
            except phones.NotSendable:
                contact = None
            conversation = self.sudo().search([("channel", "=", "whatsapp"),
                                               ("contact", "=", contact)], limit=1) \
                if contact else self.browse()
            if conversation and conversation._expects_equipment_photo() and not \
                    self._mirabilenet_bot_waiting_order(contact):
                raw = mime = None
                Settings = self.env["mirabilenet.whatsapp.settings"]
                settings = Settings._load()
                try:
                    raw, mime = Settings._gateway().download_media(
                        media_id=str((incoming.get("image") or {}).get("id") or ""),
                        token=settings._secret("access_token"), api_version=settings.api_version)
                except WhatsAppError as exc:
                    _logger.info("Foto del equipo no descargada (%s)", exc)
                if raw:
                    photo = self.env["mirabilenet.bot.photo"].sudo().create({
                        "conversation_id": conversation.id, "image": base64.b64encode(raw),
                        "mime": mime or "image/jpeg",
                        "external_id": str(incoming.get("id") or "")[:120]})
                    return "foto_equipo", {"foto_id": photo.id}
        return super()._handle_by_system(incoming)

    def _notify_n8n(self, message, handled=None, proof=None):
        """La foto del equipo se le pasa al asistente recién analizada."""
        if handled == "foto_equipo":
            photo = self.env["mirabilenet.bot.photo"].sudo().browse(
                (proof or {}).get("foto_id")).exists()
            if photo:
                photo.message_id = message
                photo._queue()
                return self.env["mirabilenet.n8n.event"]
        return super()._notify_n8n(message, handled, proof)

    def _sim_image(self, message, raw, mime):
        """Imagen enviada desde el simulador."""
        if self._expects_equipment_photo() and not self._mirabilenet_bot_waiting_order(
                self.contact):
            photo = self.env["mirabilenet.bot.photo"].sudo().create({
                "conversation_id": self.id, "image": base64.b64encode(raw), "mime": mime,
                "message_id": message.id, "external_id": message.external_id})
            photo._queue()
            return "foto_equipo", None
        return super()._sim_image(message, raw, mime)


class MirabilenetBotPhoto(models.Model):
    _name = "mirabilenet.bot.photo"
    _description = "Bot: foto del equipo del cliente"
    _order = "id desc"

    conversation_id = fields.Many2one("mirabilenet.conversation", required=True,
                                      ondelete="cascade", index=True)
    message_id = fields.Many2one("mirabilenet.conversation.message", ondelete="set null")
    image = fields.Binary(string="Foto", attachment=True)
    mime = fields.Char()
    external_id = fields.Char(index=True)
    state = fields.Selection([("pendiente", "Por analizar"), ("hecho", "Analizada"),
                              ("error", "No se pudo analizar")], default="pendiente", index=True)
    attempts = fields.Integer()
    analysis = fields.Json(string="Lo que se ve")
    summary = fields.Char(string="Resumen")

    def _queue(self):
        self.env.ref("mirabilenet_bot_ventas.cron_foto_equipo").sudo()._trigger()

    @api.model
    def _cron_analyze(self):
        for photo in self.sudo().search([("state", "=", "pendiente")], order="id", limit=10):
            photo._analyze()
            self.env.cr.commit()

    def _read(self):
        url = self.env["ir.config_parameter"].sudo().get_param(PARAM + "foto_webhook_url") \
            or URL_DEFAULT
        n8n.check_url(url)
        image = self.image.decode() if isinstance(self.image, bytes) else (self.image or "")
        body = n8n.encode_body({"evento": "foto_equipo", "foto_id": self.id,
                                "mime": self.mime or "image/jpeg", "imagen_b64": image,
                                "modelo": self.env["ir.config_parameter"].sudo().get_param(
                                    PARAM + "ocr_modelo", "gemini-flash-latest")})
        request = Request(url, data=body, method="POST")
        for name, value in n8n.headers_for(n8n.webhook_secret(), body).items():
            request.add_header(name, value)
        with urlopen(request, timeout=90) as response:
            answer = json.loads(response.read() or b"{}")
        if not answer.get("ok"):
            raise ValueError(answer.get("error") or "análisis fallido")
        return answer.get("lectura") or {}

    @api.model
    def _summary_of(self, data):
        if not data.get("es_equipo"):
            return _("La foto no parece mostrar el módem o el router.")
        if not data.get("legible", True):
            return _("La foto del equipo está borrosa u oscura: no se distinguen las luces.")
        lights = ", ".join("%s %s%s" % (l.get("nombre") or "?", l.get("color") or "",
                                        (" " + l["estado"]) if l.get("estado")
                                        and l["estado"] != "no se sabe" else "")
                           for l in (data.get("luces") or [])[:8])
        parts = [data.get("tipo_equipo") or _("equipo"),
                 _("luces: %s", lights) if lights else _("no se distinguen las luces"),
                 _("PON: %s", data["pon"]) if data.get("pon") else "",
                 _("LOS: %s", data["los"]) if data.get("los") else "",
                 _("cable de fibra: %s", data["cable_fibra"]) if data.get("cable_fibra") else "",
                 _("diagnóstico: %s", data.get("diagnostico") or "no se puede saber")]
        return "; ".join(p for p in parts if p)

    def _analyze(self):
        self.ensure_one()
        try:
            data = self._read()
            summary = self._summary_of(data)
            self.write({"state": "hecho", "analysis": data, "summary": summary[:250]})
        except Exception as exc:  # noqa: BLE001 - n8n caído: se reintenta dos veces
            self.attempts += 1
            _logger.info("Foto del equipo %s sin analizar: %s", self.id, exc)
            if self.attempts < 3:
                return
            summary = _("No se pudo analizar la foto automáticamente.")
            self.write({"state": "error", "summary": summary})
        conversation = self.conversation_id
        message = self.message_id
        if not message:
            return
        event = conversation._event(message)
        event["mensaje"] = dict(event["mensaje"], tipo="texto", texto=_(
            "[Aviso del sistema] El cliente mandó la foto del equipo que le pediste. Lo que se "
            "ve: %s", self.summary))
        self.env["mirabilenet.n8n.event"]._enqueue(event)
