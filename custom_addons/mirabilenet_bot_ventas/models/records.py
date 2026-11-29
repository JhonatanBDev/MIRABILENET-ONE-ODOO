"""Campos y enganches para que el bot cierre ventas: agenda en el servicio y en la venta,
anticipo de la venta de equipos y comprobante del anticipo."""
import logging

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from odoo.addons.mirabilenet_whatsapp.whatsapp import phones

from .agenda import SLOTS

_logger = logging.getLogger(__name__)
CASHIER = "account.group_account_invoice"
ADVANCE_STATES = [("no_aplica", "No aplica"), ("pendiente", "Pendiente de pago"),
                  ("en_revision", "Comprobante en verificación"),
                  ("preaprobado", "Pre-aprobado (falta confirmar el gerente)"), ("pagado", "Pagado")]


class _InstallFields(models.AbstractModel):
    _name = "mirabilenet.bot.install.mixin"
    _description = "Bot: datos de instalación"

    mirabilenet_install_date = fields.Date(string="Fecha de instalación", index=True,
                                           tracking=True)
    mirabilenet_install_slot = fields.Selection(SLOTS, string="Franja", tracking=True)
    mirabilenet_install_lat = fields.Float(string="Latitud", digits=(10, 6))
    mirabilenet_install_lng = fields.Float(string="Longitud", digits=(10, 6))
    mirabilenet_install_reference = fields.Char(string="Referencia de la dirección")
    mirabilenet_bot_conversation_id = fields.Many2one(
        "mirabilenet.conversation", string="Conversación del bot", ondelete="set null",
        index=True, readonly=True)
    mirabilenet_install_map = fields.Char(string="Mapa", compute="_compute_install_map")

    @api.depends("mirabilenet_install_lat", "mirabilenet_install_lng")
    def _compute_install_map(self):
        for rec in self:
            rec.mirabilenet_install_map = (
                "https://maps.google.com/?q=%.6f,%.6f" % (rec.mirabilenet_install_lat,
                                                          rec.mirabilenet_install_lng)
                if rec.mirabilenet_install_lat or rec.mirabilenet_install_lng else False)


class MirabilenetService(models.Model):
    _name = "mirabilenet.service"
    _inherit = ["mirabilenet.service", "mirabilenet.bot.install.mixin"]

    mirabilenet_bot_signup = fields.Boolean(string="Alta hecha por el bot", readonly=True)


class SaleOrder(models.Model):
    _name = "sale.order"
    _inherit = ["sale.order", "mirabilenet.bot.install.mixin"]

    mirabilenet_bot_region_id = fields.Many2one("mirabilenet.region", string="Región (bot)",
                                                index=True)
    mirabilenet_install_address = fields.Char(string="Dirección de instalación o entrega")
    mirabilenet_bot_advance = fields.Monetary(string="Anticipo", currency_field="currency_id")
    mirabilenet_bot_advance_state = fields.Selection(
        ADVANCE_STATES, string="Estado del anticipo", default="no_aplica", index=True,
        tracking=True)


class ResPartner(models.Model):
    _inherit = "res.partner"

    mirabilenet_ci = fields.Char(string="CI", index=True,
                                 help="Carnet de identidad, con complemento si tiene.")


class MirabilenetWhatsappProof(models.Model):
    _inherit = "mirabilenet.whatsapp.proof"

    sale_order_id = fields.Many2one("sale.order", string="Venta (anticipo)", index=True,
                                    readonly=True, ondelete="set null")

    def action_verify(self):
        """El comprobante de un anticipo no va contra una factura: verificarlo marca el
        anticipo de la venta como pagado (lo decide una persona de caja)."""
        self.ensure_one()
        proof = self.sudo()
        if not proof.sale_order_id or proof.charge_id:
            return super().action_verify()
        if not self.env.su and not self.env.user.has_group(CASHIER):
            raise AccessError(_("Su rol no verifica comprobantes."))
        if proof.state != "revision":
            raise UserError(_("El comprobante ya fue revisado."))
        order = proof.sale_order_id
        proof.write({"state": "verificado", "reviewed_at": fields.Datetime.now(),
                     "reviewed_by": self.env.uid})
        order.mirabilenet_bot_advance_state = "pagado"
        order.message_post(body=_("Anticipo verificado (comprobante %s)%s.", proof.id,
                                  _(", prueba del simulador") if proof.simulated else ""))
        if self.env.context.get("mirabilenet_no_customer_notice"):
            return True     # el aviso al cliente sale con el día de la instalación
        when = (" Queda agendado para el %s." % self.env["mirabilenet.bot.agenda"].label(
            order.mirabilenet_install_date, order.mirabilenet_install_slot)
            if order.mirabilenet_install_date and order.mirabilenet_install_slot else "")
        text = "✅ Recibimos tu anticipo del pedido %s. Ya lo estamos preparando.%s" % (
            order.name, when)
        conversation = order.mirabilenet_bot_conversation_id
        if conversation and conversation._window_is_open():
            try:
                conversation._enqueue_outgoing("texto", {"texto": text},
                                               "anticipo:%d:verificado" % order.id,
                                               origin="persona")
                proof.customer_notified = True
            except Exception as exc:  # noqa: BLE001 - el aviso nunca frena la verificación
                _logger.info("Aviso del anticipo %s no enviado: %s", order.name, exc)
        else:
            order.message_post(body=_("Avise al cliente que su anticipo quedó verificado "
                                      "(la conversación de WhatsApp ya no está abierta)."))
        return True


class MirabilenetConversation(models.Model):
    _inherit = "mirabilenet.conversation"

    @api.model
    def _mirabilenet_bot_waiting_order(self, contact):
        return self.env["sale.order"].sudo().search([
            ("mirabilenet_bot_advance_state", "in", ("pendiente", "en_revision")),
            ("mirabilenet_cot_customer_whatsapp", "=", contact)], order="id desc", limit=1)

    @api.model
    def _handle_by_system(self, incoming):
        """Si la persona tiene una venta esperando el anticipo, la foto o el PDF que manda
        es el comprobante de ese anticipo."""
        handled, proof = super()._handle_by_system(incoming)
        if incoming.get("type") not in ("image", "document") or handled == "baja":
            return handled, proof
        try:
            contact = phones.normalize_number(str(incoming.get("from") or ""))
        except phones.NotSendable:
            return handled, proof
        order = self._mirabilenet_bot_waiting_order(contact)
        if not order:
            return handled, proof
        Proof = self.env["mirabilenet.whatsapp.proof"].sudo()
        record = Proof.browse()
        if handled == "comprobante" and (proof or {}).get("comprobante_id"):
            record = Proof.browse(proof["comprobante_id"]).exists()
            if record.charge_id:
                return handled, proof          # era el pago de un aviso de internet
        elif handled is None:
            result = Proof._store_from_meta(incoming, order.partner_id)
            if not result or result[0] not in ("guardado", "duplicado"):
                return handled, proof
            record = result[1]
        if not record:
            return handled, proof
        if not record.sale_order_id:
            record.sale_order_id = order
        order.mirabilenet_bot_advance_state = "en_revision"
        order.message_post(body=_("Llegó por WhatsApp el comprobante del anticipo "
                                  "(comprobante %s): se lee solo y va al gerente.", record.id))
        Proof._mirabilenet_queue_ocr(record)
        return "anticipo", {"resultado": "anticipo_recibido", "comprobante_id": record.id,
                            "pedido": order.name,
                            "anticipo": round(order.mirabilenet_bot_advance, 2),
                            "moneda": order.currency_id.name}


class MirabilenetConversationSimulator(models.Model):
    _inherit = "mirabilenet.conversation"

    def _sim_image(self, message, raw, mime):
        """En el simulador, la foto que manda alguien con una venta esperando el anticipo es
        el comprobante de ese anticipo (se lee solo y va al gerente), como por WhatsApp."""
        order = self._mirabilenet_bot_waiting_order(self.contact)
        if not order:
            return super()._sim_image(message, raw, mime)
        Proof = self.env["mirabilenet.whatsapp.proof"].sudo()
        result, record = Proof._store(order.partner_id, raw, message.external_id, simulated=True)
        if not record:
            return super()._sim_image(message, raw, mime)
        record.sale_order_id = order
        order.mirabilenet_bot_advance_state = "en_revision"
        order.message_post(body=_("Llegó por el simulador el comprobante del anticipo "
                                  "(comprobante %s).", record.id))
        Proof._mirabilenet_queue_ocr(record)
        return "anticipo", {"resultado": "anticipo_recibido", "comprobante_id": record.id,
                            "pedido": order.name,
                            "anticipo": round(order.mirabilenet_bot_advance, 2),
                            "moneda": order.currency_id.name}

    def _sim_cleanup(self):
        """Al reiniciar el simulador también se borran las cotizaciones, ventas y altas de
        internet que el asistente hizo en esa prueba, y los contactos que creó para ellas."""
        removed = super()._sim_cleanup()
        conversation = self.sudo()
        Order = self.env["sale.order"].sudo()
        orders = Order.search(["|", ("mirabilenet_bot_conversation_id", "=", conversation.id),
                               ("origin", "=like", "bot:%d:%%" % conversation.id)])
        partners = orders.mapped("partner_id") | conversation.partner_id
        count = 0
        for order in orders:
            try:
                with self.env.cr.savepoint():
                    tasks = self.env["project.task"].sudo().search(
                        [("mirabilenet_sale_order_id", "=", order.id)])
                    tasks.unlink()
                    self.env["mirabilenet.whatsapp.proof"].sudo().search(
                        [("sale_order_id", "=", order.id)]).unlink()
                    if order.state not in ("draft", "sent", "cancel"):
                        order.with_context(disable_cancel_warning=True)._action_cancel()
                    order.with_context(mirabilenet_cot_force=True).unlink()
                    count += 1
            except Exception as exc:  # noqa: BLE001 - lo que no se deja borrar queda
                _logger.info("Simulador: no se borró %s (%s)", order.name, exc)
        removed["cotizaciones"] = count
        services = self.env["mirabilenet.service"].sudo().search(
            [("mirabilenet_bot_conversation_id", "=", conversation.id)])
        removed["altas"] = 0
        for service in services:
            try:
                with self.env.cr.savepoint():
                    service.unlink()
                    removed["altas"] += 1
            except Exception as exc:  # noqa: BLE001
                _logger.info("Simulador: no se borró el servicio %s (%s)", service.id, exc)
        # Contactos que creó el asistente en la prueba (no clientes que ya existían).
        created = partners.filtered(lambda p: p.phone == conversation.contact and (
            "bot" in (p.comment or "").lower()))
        if conversation.partner_id in created:
            conversation.write({"partner_id": False})
        removed["contactos"] = 0
        for partner in created:
            try:
                with self.env.cr.savepoint():
                    partner.unlink()
                    removed["contactos"] += 1
            except Exception as exc:  # noqa: BLE001
                _logger.info("Simulador: no se borró el contacto %s (%s)", partner.id, exc)
        return removed
