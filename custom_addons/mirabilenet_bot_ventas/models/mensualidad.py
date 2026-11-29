"""Cobro de la mensualidad de internet por WhatsApp, sin personas en el medio.

1. El cliente quiere pagar (internet, wifi, mensualidad, cuota, «cancelar el mes», «cuánto
   debo»…). Si escribe desde su número registrado ya está identificado. Si escribe desde otro
   número (o paga la cuenta de otra persona), el bot pregunta de qué cliente es la cuenta: el
   código de cliente (CLI-00114, «114»), el carnet, o el nombre y la localidad, y Odoo lo busca.
2. Odoo calcula qué mes corresponde según la modalidad del servicio:
   - Prepago (Yapacaní): mes calendario, se paga por adelantado y vence el día de vencimiento
     de la región.
   - Pospago (Vinto K): el período ya usado, del día del alta al día anterior del mes
     siguiente.
   Sabe hasta cuándo está pagado por el campo «Pagado hasta» del servicio; si está vacío no
   inventa deudas viejas: cobra el período que corresponde ahora.
3. El cliente elige cuántos meses paga (puede adelantar). Se crea el cobro y le llega el QR.
4. Su foto o PDF del comprobante se lee sola (flujo 21) y va al gerente con «Sí, llegó» /
   «No llegó». Con el «sí» el servicio queda pagado hasta el último día del período, se pide
   reactivar si estaba cortado y se le avisa al cliente.
"""
import base64
import calendar
import logging
import re
import unicodedata
from datetime import date, timedelta

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from odoo.addons.mirabilenet_personal.models import mirabilenet_staff_template as staff_tpl
from odoo.addons.mirabilenet_whatsapp.whatsapp import content, phones
from odoo.addons.mirabilenet_whatsapp.whatsapp.content import SendRejected

from .anticipo import MAX_DAYS_BEFORE, OCR_MAX_ATTEMPTS, TOLERANCE

_logger = logging.getLogger(__name__)

CASHIER = "account.group_account_invoice"
MONTHS = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
          "septiembre", "octubre", "noviembre", "diciembre")
#: Cuánto vale la identificación de una cuenta hecha en el chat (otro número).
IDENTIFY_HOURS = 24
#: Búsquedas de clientes por conversación y día (evita que se recorra la base).
MAX_LOOKUPS = 8
#: Un cobro esperando el comprobante: la foto que llegue en este tiempo es para él.
WAIT_PROOF_HOURS = 48
MAX_MONTHS = 12
KIND = "mensualidad_verificar"
NEW_KINDS = [(KIND, "Comprobante de mensualidad para el gerente")]
staff_tpl.VARIABLES.update({"periodo": "Mes o meses que paga el cliente"})
STATES = [("esperando", "Esperando comprobante"), ("revision", "Comprobante en verificación"),
          ("pagado", "Pagado"), ("rechazado", "No llegó el pago"), ("cancelado", "Cancelado")]


def plain(text):
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9 ]+", " ", text.lower()).split()


def day_in_month(year, month, day):
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def add_months(start, months, anchor):
    """La fecha del día `anchor` `months` meses después del mes de `start`."""
    index = start.month - 1 + months
    return day_in_month(start.year + index // 12, index % 12 + 1, anchor)


def month_label(day):
    return "%s %s" % (MONTHS[day.month - 1], day.year)


def fmt(day):
    return day.strftime("%d/%m/%Y")


class MirabilenetService(models.Model):
    _inherit = "mirabilenet.service"

    mirabilenet_paid_until = fields.Date(
        string="Pagado hasta", tracking=True,
        help="Último día cubierto por los pagos de la mensualidad. Lo actualiza el cobro por "
             "WhatsApp cuando el gerente confirma el pago; se puede corregir a mano. Vacío: el "
             "bot cobra solo el período que corresponde ahora.")
    mirabilenet_monthly_payment_ids = fields.One2many(
        "mirabilenet.monthly.payment", "service_id", string="Cobros de mensualidad")

    # ------------------------------------------------------------------ períodos
    def _mirabilenet_anchor(self):
        self.ensure_one()
        if self.payment_mode == "pospago" and self.date_start:
            return self.date_start.day
        return 1

    def _mirabilenet_period(self, start):
        """(inicio, fin) del período que empieza en `start`."""
        self.ensure_one()
        anchor = self._mirabilenet_anchor()
        return start, add_months(start, 1, anchor) - timedelta(days=1)

    def _mirabilenet_period_containing(self, day):
        self.ensure_one()
        anchor = self._mirabilenet_anchor()
        start = day_in_month(day.year, day.month, anchor)
        if start > day:
            start = add_months(start, -1, anchor)
        return start

    def _mirabilenet_period_json(self, start, today):
        self.ensure_one()
        begin, end = self._mirabilenet_period(start)
        region = self.region_id
        if self.payment_mode == "prepago":
            due = day_in_month(begin.year, begin.month, region.dia_vencimiento or 10)
            label = month_label(begin)
        else:
            due = end + timedelta(days=1)
            label = month_label(begin) if begin.day == 1 else "%s (del %s al %s)" % (
                month_label(begin), begin.strftime("%d/%m"), end.strftime("%d/%m"))
        return {"mes": label, "desde": fmt(begin), "hasta": fmt(end), "vence": fmt(due),
                "vencido": due < today, "monto": "%.2f" % self.monthly_price,
                "_inicio": begin, "_fin": end}

    def _mirabilenet_billing(self, today, months=0):
        """Qué debe y qué puede adelantar. `months`: cuántos períodos quiere pagar desde el
        primero impago (0 = solo lo que debe, o el próximo si está al día)."""
        self.ensure_one()
        anchor = self._mirabilenet_anchor()
        current = self._mirabilenet_period_containing(today)
        if self.payment_mode == "prepago":
            last_due = current                       # el mes en curso se paga por adelantado
        else:
            last_due = add_months(current, -1, anchor)   # el período ya usado
        known = bool(self.mirabilenet_paid_until)
        if known:
            first = self._mirabilenet_period_containing(
                self.mirabilenet_paid_until + timedelta(days=1))
        else:
            first = last_due
        if self.date_start:
            # Un alta reciente no debe períodos anteriores a su alta.
            start_period = self._mirabilenet_period_containing(self.date_start)
            if first < start_period:
                first = start_period
        owed = []
        start = first
        while start <= last_due and len(owed) < 24:
            owed.append(self._mirabilenet_period_json(start, today))
            start = add_months(start, 1, anchor)
        wanted = max(int(months or 0), len(owed), 1)
        wanted = min(wanted, max(MAX_MONTHS, len(owed)))
        plan = []
        start = first
        for _i in range(wanted):
            plan.append(self._mirabilenet_period_json(start, today))
            start = add_months(start, 1, anchor)
        return {"known": known, "owed": owed, "plan": plan}


class MirabilenetConversation(models.Model):
    _inherit = "mirabilenet.conversation"

    mirabilenet_pay_partner_id = fields.Many2one(
        "res.partner", string="Cuenta a pagar (identificada en el chat)", readonly=True,
        ondelete="set null",
        help="Cliente que la persona identificó en el chat con su código, carnet o nombre "
             "para pagar su internet desde otro número.")
    mirabilenet_pay_partner_at = fields.Datetime(readonly=True)
    mirabilenet_pay_by = fields.Char(readonly=True)
    mirabilenet_lookup_day = fields.Date(readonly=True)
    mirabilenet_lookup_count = fields.Integer(readonly=True)

    def _mirabilenet_pay_partner(self):
        """(cliente, cómo se identificó) para cobrar la mensualidad."""
        self.ensure_one()
        conversation = self.sudo()
        limit = fields.Datetime.now() - timedelta(hours=IDENTIFY_HOURS)
        if conversation.mirabilenet_pay_partner_id and conversation.mirabilenet_pay_partner_at \
                and conversation.mirabilenet_pay_partner_at >= limit:
            return conversation.mirabilenet_pay_partner_id, conversation.mirabilenet_pay_by
        if conversation.partner_id and conversation.partner_id.mirabilenet_is_customer:
            return conversation.partner_id, "telefono"
        return self.env["res.partner"], None

    def _mirabilenet_waiting_monthly(self):
        self.ensure_one()
        return self.env["mirabilenet.monthly.payment"].sudo().search([
            ("conversation_id", "=", self.id), ("state", "=", "esperando"),
            ("write_date", ">=", fields.Datetime.now() - timedelta(hours=WAIT_PROOF_HOURS))],
            order="id desc", limit=1)

    @api.model
    def _handle_by_system(self, incoming):
        """La foto o el PDF que llega con un cobro de mensualidad esperando es su comprobante
        (aunque escriba desde un número que no es el registrado)."""
        if incoming.get("type") in ("image", "document"):
            try:
                contact = phones.normalize_number(str(incoming.get("from") or ""))
            except phones.NotSendable:
                contact = None
            conversation = self.sudo().search([("channel", "=", "whatsapp"),
                                               ("contact", "=", contact)], limit=1) \
                if contact else self.browse()
            payment = conversation._mirabilenet_waiting_monthly() if conversation else None
            if payment and not self._mirabilenet_bot_waiting_order(contact):
                Proof = self.env["mirabilenet.whatsapp.proof"].sudo()
                result = Proof._store_from_meta(incoming, payment.partner_id)
                if result and result[0] in ("guardado", "duplicado") and result[1]:
                    return "mensualidad", payment._mirabilenet_take_proof(result[1])
        return super()._handle_by_system(incoming)

    def _sim_image(self, message, raw, mime):
        payment = self._mirabilenet_waiting_monthly()
        if payment and not self._mirabilenet_bot_waiting_order(self.contact):
            Proof = self.env["mirabilenet.whatsapp.proof"].sudo()
            _result, record = Proof._store(payment.partner_id, raw, message.external_id,
                                           simulated=True)
            if record:
                return "mensualidad", payment._mirabilenet_take_proof(record)
        return super()._sim_image(message, raw, mime)

    def _sim_cleanup(self):
        removed = super()._sim_cleanup()
        payments = self.env["mirabilenet.monthly.payment"].sudo().search(
            [("conversation_id", "=", self.id)])
        proofs = payments.mapped("proof_id")
        removed["mensualidades"] = len(payments)
        payments.unlink()
        if proofs:
            self.env["mirabilenet.staff.notice"].sudo().search(
                [("proof_id", "in", proofs.ids)]).unlink()
            self.env.cr.execute("DELETE FROM mirabilenet_whatsapp_proof WHERE id IN %s",
                                [tuple(proofs.ids)])
        self.sudo().write({"mirabilenet_pay_partner_id": False, "mirabilenet_pay_partner_at": False,
                           "mirabilenet_pay_by": False, "mirabilenet_lookup_count": 0})
        return removed


class MirabilenetMonthlyPayment(models.Model):
    _name = "mirabilenet.monthly.payment"
    _description = "MIRABILENET: cobro de mensualidad por WhatsApp"
    _inherit = ["mail.thread"]
    _order = "id desc"

    name = fields.Char(string="Número", readonly=True, copy=False, default="/")
    conversation_id = fields.Many2one("mirabilenet.conversation", string="Conversación",
                                      readonly=True, index=True, ondelete="set null")
    contact = fields.Char(string="WhatsApp que paga", readonly=True)
    partner_id = fields.Many2one("res.partner", string="Cliente", required=True, readonly=True,
                                 index=True, ondelete="restrict")
    identified_by = fields.Selection(
        [("telefono", "Su número registrado"), ("codigo", "Código de cliente"),
         ("carnet", "Carnet"), ("nombre", "Nombre y localidad")],
        string="Identificado por", readonly=True)
    service_id = fields.Many2one("mirabilenet.service", string="Servicio", required=True,
                                 readonly=True, index=True, ondelete="restrict")
    region_id = fields.Many2one(related="service_id.region_id", store=True, string="Región")
    payment_mode = fields.Selection(related="service_id.payment_mode", string="Modalidad")
    currency_id = fields.Many2one(related="service_id.currency_id")
    months = fields.Integer(string="Meses", readonly=True)
    period_label = fields.Char(string="Corresponde a", readonly=True)
    date_from = fields.Date(string="Desde", readonly=True)
    date_to = fields.Date(string="Hasta", readonly=True)
    monthly_price = fields.Monetary(string="Mensualidad", readonly=True)
    amount = fields.Monetary(string="Total", readonly=True)
    advance = fields.Boolean(string="Incluye meses adelantados", readonly=True)
    state = fields.Selection(STATES, string="Estado", default="esperando", required=True,
                             readonly=True, index=True, tracking=True)
    proof_id = fields.Many2one("mirabilenet.whatsapp.proof", string="Comprobante", readonly=True,
                               ondelete="set null")
    simulated = fields.Boolean(string="De prueba (simulador)", readonly=True)
    confirmed_by = fields.Many2one("res.users", string="Confirmó", readonly=True)
    confirmed_at = fields.Datetime(string="Confirmado", readonly=True)

    @api.model_create_multi
    def create(self, vals_list):
        Sequence = self.env["ir.sequence"].sudo()
        for vals in vals_list:
            if vals.get("name", "/") == "/":
                vals["name"] = Sequence.next_by_code("mirabilenet.monthly.payment") or "/"
        return super().create(vals_list)

    # ------------------------------------------------------------------
    def _mirabilenet_apply_plan(self, plan):
        self.ensure_one()
        service = self.service_id
        labels = [p["mes"] for p in plan]
        label = labels[0] if len(labels) == 1 else "%s a %s" % (labels[0], labels[-1])
        if self.payment_mode == "pospago" and len(labels) > 1:
            label = "%d meses, del %s al %s" % (len(plan), plan[0]["desde"], plan[-1]["hasta"])
        today = fields.Date.context_today(self)
        self.write({
            "months": len(plan), "period_label": label[:200],
            "date_from": plan[0]["_inicio"], "date_to": plan[-1]["_fin"],
            "monthly_price": service.monthly_price,
            "amount": service.monthly_price * len(plan),
            "advance": any(not p["vencido"] and p["_inicio"] > today for p in plan)})

    def _mirabilenet_json(self):
        self.ensure_one()
        return {"numero": self.name, "corresponde_a": self.period_label, "meses": self.months,
                "pagado_hasta_al_confirmar": fmt(self.date_to),
                "total": "%.2f" % self.amount, "moneda": self.currency_id.name,
                "estado": dict(STATES)[self.state]}

    def _mirabilenet_tell(self, text, key):
        self.ensure_one()
        conversation = self.conversation_id
        if conversation and conversation._window_is_open():
            try:
                conversation._enqueue_outgoing("texto", {"texto": text}, key, origin="persona")
                return True
            except Exception as exc:  # noqa: BLE001 - el aviso nunca frena el cobro
                _logger.info("Aviso del cobro %s no enviado: %s", self.name, exc)
        self.message_post(body=_("No se pudo avisar al cliente por WhatsApp: %s", text))
        return False

    def _mirabilenet_take_proof(self, proof):
        """El comprobante llegó: se liga al cobro y se manda a leer."""
        self.ensure_one()
        payment = self.sudo()
        proof = proof.sudo()
        if not proof.monthly_payment_id:
            proof.monthly_payment_id = payment
        payment.write({"proof_id": proof.id, "state": "revision"})
        payment.message_post(body=_("Llegó el comprobante %s: se lee solo y va al gerente.",
                                    proof.id))
        self.env["mirabilenet.whatsapp.proof"]._mirabilenet_queue_ocr(proof)
        return {"resultado": "mensualidad_recibida", "comprobante_id": proof.id,
                "cobro": payment.name, "corresponde_a": payment.period_label,
                "monto": "%.2f" % payment.amount, "moneda": payment.currency_id.name}

    def _mirabilenet_confirm(self, manager):
        """El gerente confirmó que llegó: queda pagado hasta el fin del período."""
        self.ensure_one()
        payment = self.sudo()
        service = payment.service_id
        payment.write({"state": "pagado", "confirmed_by": manager.id,
                       "confirmed_at": fields.Datetime.now()})
        reactivated = False
        if payment.simulated:
            payment.message_post(body=_("Prueba del simulador: el servicio no se modifica."))
        else:
            if not service.mirabilenet_paid_until or service.mirabilenet_paid_until < payment.date_to:
                service.mirabilenet_paid_until = payment.date_to
            service.message_post(body=_(
                "Mensualidad pagada por WhatsApp (%(n)s): %(p)s, %(c)s %(a).2f. Confirmó "
                "%(m)s. Pagado hasta el %(h)s.", n=payment.name, p=payment.period_label,
                c=payment.currency_id.name, a=payment.amount, m=manager.name,
                h=fmt(service.mirabilenet_paid_until)))
            if service.state in ("suspendido", "moroso") and service.region_id.reactivacion_automatica:
                service._request_transition(
                    "activar", reason=_("Pago de mensualidad %s confirmado", payment.name),
                    key="mensualidad-%d" % payment.id)
                reactivated = True
        code = payment.partner_id.mirabilenet_code
        text = _("✅ ¡Listo! Confirmamos su pago de internet de %(p)s (%(n)s). Su servicio queda "
                 "pagado hasta el %(h)s.", p=payment.period_label, n=payment.name,
                 h=fmt(payment.date_to))
        if reactivated:
            text += _(" Ya pedimos que se reactive su internet: vuelve en unos minutos.")
        if code:
            text += _("\nSu código de cliente es *%s*: si nos escribe desde otro número, con ese "
                      "código lo ubicamos al toque.", code)
        payment._mirabilenet_tell(text, "mensualidad:%d:pagado" % payment.id)
        return reactivated

    def _mirabilenet_reject(self, reason):
        self.ensure_one()
        payment = self.sudo()
        payment.state = "rechazado"
        payment._mirabilenet_tell(_(
            "Revisamos su comprobante de %(p)s y el pago todavía no figura en nuestra cuenta "
            "(%(r)s). Si ya pagó, mándenos otra foto clara del comprobante y lo volvemos a "
            "revisar.", p=payment.period_label, r=reason), "mensualidad:%d:rechazado" % payment.id)


class MirabilenetWhatsappProof(models.Model):
    _inherit = "mirabilenet.whatsapp.proof"

    monthly_payment_id = fields.Many2one("mirabilenet.monthly.payment",
                                         string="Cobro de mensualidad", index=True,
                                         readonly=True, ondelete="set null")

    def _notify_customer(self, text, event):
        """El cliente de una mensualidad se entera por el chat donde pagó (puede ser otro
        número que el registrado): lo avisa el cobro, no el comprobante."""
        if self.sudo().monthly_payment_id:
            return True
        return super()._notify_customer(text, event)

    def _mirabilenet_check_ref(self):
        self.ensure_one()
        return self.monthly_payment_id.name or self.sale_order_id.name or ""

    @api.model
    def _mirabilenet_queue_ocr(self, proof):
        if proof.monthly_payment_id and not proof.ocr_state:
            proof.sudo().ocr_state = "pendiente"
            self.env.ref("mirabilenet_bot_ventas.cron_anticipo_ocr").sudo()._trigger()
            return
        return super()._mirabilenet_queue_ocr(proof)

    @api.model
    def _cron_anticipo_ocr(self):
        done = super()._cron_anticipo_ocr()
        proofs = self.sudo().search([("ocr_state", "=", "pendiente"),
                                     ("monthly_payment_id", "!=", False),
                                     ("state", "=", "revision")], order="id", limit=10)
        for proof in proofs:
            proof._mirabilenet_process_monthly()
            self.env.cr.commit()
        return done + len(proofs)

    def _mirabilenet_evaluate_monthly(self, data):
        self.ensure_one()
        payment = self.monthly_payment_id
        notes = []
        if not data.get("es_comprobante"):
            return "observado", _("no parece un comprobante de pago")
        if not data.get("legible", True):
            notes.append(_("no se lee bien"))
        if (data.get("estado_transaccion") or "").lower() == "fallida":
            notes.append(_("el comprobante dice que la transacción no se completó"))
        amount = float(data.get("monto") or 0)
        currency = (data.get("moneda") or "").upper()
        if currency and currency != (payment.currency_id.name or "BOB").upper():
            notes.append(_("está en %s y la mensualidad es en %s", currency,
                           payment.currency_id.name))
        elif amount + TOLERANCE < payment.amount:
            notes.append(_("el monto (%(a).2f) es menor a lo que debe pagar (%(e).2f)",
                           a=amount, e=payment.amount))
        day = fields.Date.to_date(data.get("fecha")) if re.match(
            r"^\d{4}-\d{2}-\d{2}$", data.get("fecha") or "") else None
        today = fields.Date.context_today(self)
        asked = fields.Date.to_date(payment.create_date) if payment.create_date else today
        if not day:
            notes.append(_("no se ve la fecha"))
        elif day > today + timedelta(days=1) or day < asked - timedelta(days=MAX_DAYS_BEFORE + 1):
            notes.append(_("la fecha (%s) no corresponde a este pago", day.strftime("%d/%m/%Y")))
        reference = re.sub(r"\s+", "", data.get("numero_operacion") or "")
        if reference and self.sudo().search_count([
                ("ocr_reference", "=", reference), ("id", "!=", self.id),
                ("state", "!=", "rechazado")]):
            notes.append(_("ese número de operación ya se usó en otro comprobante"))
        if notes:
            return "observado", "; ".join(notes)
        return "preaprobado", _("monto, fecha y número de operación cuadran")

    def _mirabilenet_process_monthly(self):
        self.ensure_one()
        proof = self.sudo()
        payment = proof.monthly_payment_id
        try:
            data = proof._mirabilenet_read()
        except Exception as exc:  # noqa: BLE001 - n8n caído o lectura rara: se reintenta
            attempts = proof.ocr_attempts + 1
            _logger.info("Lectura del comprobante %s falló (%s): %s", proof.id, attempts, exc)
            proof.ocr_attempts = attempts
            if attempts < OCR_MAX_ATTEMPTS:
                return False
            proof.write({"ocr_state": "error", "precheck": "observado",
                         "precheck_note": _("no se pudo leer automáticamente")})
            proof._mirabilenet_after_monthly_check()
            return False
        reference = re.sub(r"\s+", "", data.get("numero_operacion") or "")
        proof.write({
            "ocr_state": "leido", "ocr_data": data, "ocr_attempts": proof.ocr_attempts + 1,
            "ocr_amount": float(data.get("monto") or 0),
            "ocr_currency": (data.get("moneda") or "")[:8],
            "ocr_date": ("%s %s" % (data.get("fecha") or "", data.get("hora") or "")).strip(),
            "ocr_reference": reference[:60] or False,
            "ocr_bank": (data.get("banco_origen") or "")[:80] or False,
            "ocr_payee": (data.get("destinatario") or data.get("cuenta_destino") or "")[:120]
            or False})
        state, note = proof._mirabilenet_evaluate_monthly(data)
        proof.write({"precheck": state, "precheck_note": note[:250]})
        payment.message_post(body=_("Comprobante %(id)s leído: %(res)s (%(note)s).", id=proof.id,
                                    res=dict(proof._fields["precheck"].selection)[state],
                                    note=note))
        proof._mirabilenet_after_monthly_check()
        return True

    def _mirabilenet_after_monthly_check(self):
        proof = self.sudo()
        payment = proof.monthly_payment_id
        payment._mirabilenet_tell(_(
            "📩 Recibimos su comprobante de %(p)s (%(c)s %(a).2f). Lo estamos confirmando con "
            "caja y le aviso por aquí apenas quede registrado.", p=payment.period_label,
            c=payment.currency_id.name, a=payment.amount), "mensualidad:%d:recibido" % payment.id)
        proof._mirabilenet_send_monthly_to_manager()

    def _mirabilenet_send_monthly_to_manager(self):
        proof = self.sudo()
        if proof.manager_notified:
            return
        payment = proof.monthly_payment_id
        managers = self._mirabilenet_managers(payment.region_id)
        if not managers:
            payment.message_post(body=_("No hay gerente con WhatsApp para confirmar el pago."))
            return
        reading = (_("%(m)s %(c)s, %(f)s, op. %(r)s, %(b)s → %(d)s", m=proof.ocr_amount or "?",
                     c=proof.ocr_currency or "", f=proof.ocr_date or "sin fecha",
                     r=proof.ocr_reference or "-", b=proof.ocr_bank or "banco ?",
                     d=proof.ocr_payee or "destino ?")
                   if proof.ocr_state == "leido" else _("no se pudo leer"))
        result = "%s: %s" % (dict(proof._fields["precheck"].selection).get(proof.precheck, "-"),
                             proof.precheck_note or "")
        partner = payment.partner_id
        who = "%s (%s, %s)" % (partner.name, partner.mirabilenet_code or "sin código",
                               payment.region_id.name)
        if payment.identified_by != "telefono":
            who += _(" · pagó desde otro número")
        if payment.simulated:
            who = "[PRUEBA] " + who
        notices = self.env["mirabilenet.staff.notice"]._notify(managers, KIND, {
            "referencia": payment.name, "cliente": who, "periodo": payment.period_label,
            "monto": "%s %.2f" % (payment.currency_id.name, payment.amount),
            "lectura": reading, "resultado": result, "enlace": proof._mirabilenet_public_link()})
        notices.write({"proof_id": proof.id})
        proof.manager_notified = True

    def _mirabilenet_manager_answer(self, manager, arrived):
        proof = self.sudo()
        if not proof.monthly_payment_id:
            return super()._mirabilenet_manager_answer(manager, arrived)
        Notice = self.env["mirabilenet.staff.notice"]
        payment = proof.monthly_payment_id
        if proof.state != "revision":
            Notice._reply(manager, _("El comprobante de %s ya fue revisado (%s).", payment.name,
                                     dict(proof._fields["state"].selection)[proof.state]))
            return "ya_revisado"
        Notice.sudo().search([("proof_id", "=", proof.id), ("answered_at", "=", False)]).write(
            {"answered_at": fields.Datetime.now(), "answer": _("Respondió %s", manager.name)})
        if arrived:
            proof.with_user(manager).sudo().action_verify()
            reactivated = payment._mirabilenet_confirm(manager)
            Notice._reply(manager, _("Listo: %(n)s confirmado. %(c)s queda pagado hasta el %(h)s.%(r)s",
                                     n=payment.name, c=payment.partner_id.name,
                                     h=fmt(payment.date_to),
                                     r=_(" Pedí reactivar su servicio.") if reactivated else ""))
            return "mensualidad_confirmada"
        reason = _("el pago no figura todavía en nuestra cuenta")
        proof.with_user(manager).sudo().with_context(mirabilenet_reason=reason).action_reject()
        payment._mirabilenet_reject(reason)
        Notice._reply(manager, _("Anotado: el pago de %s no llegó. Ya le avisé al cliente.",
                                 payment.name))
        return "mensualidad_rechazada"

    def action_verify(self):
        """Un comprobante de mensualidad no va contra una factura: verificarlo deja el cobro
        listo para confirmarse (lo decide una persona de caja o el gerente)."""
        self.ensure_one()
        proof = self.sudo()
        if not proof.monthly_payment_id or proof.charge_id:
            return super().action_verify()
        if not self.env.su and not self.env.user.has_group(CASHIER):
            raise AccessError(_("Su rol no verifica comprobantes."))
        if proof.state != "revision":
            raise UserError(_("El comprobante ya fue revisado."))
        proof.write({"state": "verificado", "reviewed_at": fields.Datetime.now(),
                     "reviewed_by": self.env.uid})
        payment = proof.monthly_payment_id
        if payment.state in ("esperando", "revision"):
            payment._mirabilenet_confirm(self.env.user)
        return True

    def action_reject(self, reason=None):
        result = super().action_reject(reason)
        payment = self.sudo().monthly_payment_id
        if payment and payment.state in ("esperando", "revision") and \
                not self.env.context.get("mirabilenet_reason"):
            payment._mirabilenet_reject(self.sudo().reject_reason or "")
        return result


class MirabilenetStaffTemplate(models.Model):
    _inherit = "mirabilenet.staff.template"

    kind = fields.Selection(selection_add=NEW_KINDS, ondelete={KIND: "cascade"})


class MirabilenetStaffNotice(models.Model):
    _inherit = "mirabilenet.staff.notice"

    kind = fields.Selection(selection_add=NEW_KINDS, ondelete={KIND: "cascade"})

    @api.model
    def _open_proof_checks(self, user):
        return self.sudo().search([
            ("user_id", "=", user.id), ("kind", "in", ("anticipo_verificar", KIND)),
            ("answered_at", "=", False), ("proof_id.state", "=", "revision"),
            ("create_date", ">=", fields.Datetime.subtract(fields.Datetime.now(), days=7))],
            order="id desc")


class MirabilenetN8nApi(models.AbstractModel):
    _inherit = "mirabilenet.n8n.api"

    # ------------------------------------------------------------------ búsqueda
    @api.model
    def _pay_region(self, locality):
        words = " ".join(plain(locality))
        if len(words) < 3:
            return self.env["mirabilenet.region"]
        found = self.env["mirabilenet.region"]
        for region in self.env["mirabilenet.region"].sudo().search([("active", "=", True)]):
            names = [region.name, region.code] + region.zone_ids.mapped("name") + [
                z.sector for z in region.zone_ids if z.sector]
            if any(" ".join(plain(n)) and (" ".join(plain(n)) in words or words in " ".join(plain(n)))
                   for n in names if n and len(" ".join(plain(n))) >= 3):
                found |= region
        return found if len(found) == 1 else self.env["mirabilenet.region"]

    @api.model
    def _pay_customers(self, code="", name="", locality=""):
        """(clientes, cómo) que coinciden. Nunca devuelve una lista larga."""
        Partner = self.env["res.partner"].sudo()
        base = [("mirabilenet_is_customer", "=", True)]
        services = self.env["mirabilenet.service"].sudo()
        code = (code or "").strip()
        if code:
            digits = re.sub(r"\D", "", code)
            letters = " ".join(plain(code))
            if digits and (letters.startswith("cli") or len(digits) <= 5):
                found = Partner.search(base + [("mirabilenet_code", "=ilike",
                                                "CLI-%05d" % int(digits))])
                if found:
                    return found, "codigo"
            if digits and len(digits) >= 5:
                found = Partner.search(base + [("mirabilenet_ci", "=like", digits + "%")])
                found = found.filtered(lambda p: re.sub(r"\D", "", p.mirabilenet_ci or "") == digits)
                if found:
                    return found, "carnet"
            found = Partner.search(base + [("mirabilenet_code", "=ilike", code)])
            if found:
                return found, "codigo"
            if not name:
                return Partner, "codigo"
        tokens = [t for t in plain(name) if len(t) >= 3 and t not in ("del", "los", "las")]
        if not tokens:
            return Partner, "nombre"
        region = self._pay_region(locality)
        domain = list(base)
        if region:
            domain.append(("mirabilenet_region_id", "=", region.id))
        # Se filtra en Python: los nombres traen tildes y eñes que «ilike» no iguala.
        candidates = Partner.search(domain, limit=5000)

        def matches(partner):
            words = plain(partner.name)
            return all(any(w.startswith(t) or t.startswith(w) and len(w) >= 4 for w in words)
                       for t in tokens)

        found = candidates.filtered(matches)
        with_service = found.filtered(lambda p: services.search_count(
            [("partner_id", "=", p.id), ("state", "!=", "baja")]))
        return (with_service or found), "nombre"

    @api.model
    def conversation_customer_lookup(self, pk, data):
        """Ubica la cuenta a pagar cuando la persona escribe desde otro número."""
        conversation = self._conversation(pk)
        if not conversation:
            return 404, {"detail": "Conversacion inexistente."}
        conv = conversation.sudo()
        today = self._today()
        count = conv.mirabilenet_lookup_count if conv.mirabilenet_lookup_day == today else 0
        if count >= MAX_LOOKUPS:
            return 429, {"codigo": "demasiadas_busquedas",
                         "detail": "Ya se buscó muchas veces en este chat. Pídale su código de "
                                   "cliente (está en sus recibos) o que escriba desde el número "
                                   "registrado."}
        conv.write({"mirabilenet_lookup_day": today, "mirabilenet_lookup_count": count + 1})
        code = content.clean_text(data.get("codigo"), 40)
        name = content.clean_text(data.get("nombre"), 120)
        locality = content.clean_text(data.get("localidad"), 80)
        if not code and not name:
            return 400, {"codigo": "faltan_datos",
                         "detail": "Pregúntele de qué cliente es la cuenta: su código de "
                                   "cliente, o el nombre completo del titular y su localidad."}
        if name and not code and not locality:
            return 400, {"codigo": "falta_localidad",
                         "detail": "Pregúntele de qué localidad es la cuenta (Yapacaní, Vinto K…)."}
        found, how = self._pay_customers(code, name, locality)
        if not found:
            return 404, {"codigo": "no_encontrado",
                         "detail": "No hay un cliente con esos datos. Pídale que revise el "
                                   "nombre completo del titular (como está en el contrato) o su "
                                   "código de cliente."}
        if len(found) > 1:
            return 409, {"codigo": "varios", "coincidencias": len(found),
                         "detail": "Hay %d clientes que coinciden. Pídale el nombre completo con "
                                   "los dos apellidos, el barrio o el código de cliente. No "
                                   "nombres a los otros clientes." % len(found)}
        partner = found
        conv.write({"mirabilenet_pay_partner_id": partner.id,
                    "mirabilenet_pay_partner_at": fields.Datetime.now(),
                    "mirabilenet_pay_by": how})
        services = self.env["mirabilenet.service"].sudo().search(
            [("partner_id", "=", partner.id), ("state", "!=", "baja")])
        return 200, {"cliente": partner.name, "codigo_cliente": partner.mirabilenet_code,
                     "localidad": partner.mirabilenet_region_id.name,
                     "zona": partner.mirabilenet_zone_id.name or None,
                     "identificado_por": how, "servicios": len(services),
                     "siguiente_paso": "Confírmale en una línea el titular y la localidad y "
                                       "consulta «Ver mensualidad»."}

    # ------------------------------------------------------------------ mensualidad
    @api.model
    def _pay_context(self, pk):
        conversation = self._conversation(pk)
        if not conversation:
            return None, None, None, (404, {"detail": "Conversacion inexistente."})
        partner, how = conversation._mirabilenet_pay_partner()
        if not partner:
            return conversation, None, None, (409, {
                "codigo": "sin_identificar",
                "detail": "Este número no está registrado. Pregúntele de qué cliente es la "
                          "cuenta: «¿A nombre de quién está el internet? Me pasa el nombre "
                          "completo del titular y la localidad, o su código de cliente». Luego "
                          "usa «Buscar cliente para pagar»."})
        return conversation, partner, how, None

    @api.model
    def _pay_services(self, partner):
        return self.env["mirabilenet.service"].sudo().search(
            [("partner_id", "=", partner.id), ("state", "not in", ("baja", "pendiente_instalacion"))],
            order="id")

    @api.model
    def _pay_pick(self, services, choice):
        try:
            index = int(re.sub(r"\D", "", str(choice or "")) or 0)
        except ValueError:
            index = 0
        if len(services) == 1:
            return services
        if 1 <= index <= len(services):
            return services[index - 1]
        return None

    @api.model
    def _pay_months(self, value):
        try:
            return max(0, min(int(re.sub(r"[^\d]", "", str(value or "")) or 0), MAX_MONTHS))
        except ValueError:
            return 0

    @api.model
    def _pay_service_json(self, index, service, months):
        today = self._today()
        billing = service._mirabilenet_billing(today, months)
        strip = lambda p: {k: v for k, v in p.items() if not k.startswith("_")}  # noqa: E731
        owed = [strip(p) for p in billing["owed"]]
        plan = [strip(p) for p in billing["plan"]]
        pending = self.env["mirabilenet.monthly.payment"].sudo().search(
            [("service_id", "=", service.id), ("state", "in", ("esperando", "revision"))],
            order="id desc", limit=1)
        data = {
            "servicio": index, "plan": service.plan_id.name,
            "modalidad": "prepago (se paga el mes por adelantado)"
            if service.payment_mode == "prepago" else "pospago (se paga el período ya usado)",
            "estado": {"activo": "Activo", "moroso": "Con corte parcial por pago",
                       "suspendido": "Cortado por pago"}.get(service.state, service.state),
            "mensualidad": "%.2f" % service.monthly_price, "moneda": service.currency_id.name,
            "pagado_hasta": fmt(service.mirabilenet_paid_until)
            if service.mirabilenet_paid_until else None,
            "meses_que_debe": owed,
            "total_que_debe": "%.2f" % (service.monthly_price * len(owed)),
            "al_dia": not owed,
            "si_paga": {"meses": len(plan), "corresponde_a": [p["mes"] for p in plan],
                        "queda_pagado_hasta": plan[-1]["hasta"],
                        "total": "%.2f" % (service.monthly_price * len(plan))},
        }
        if not billing["known"]:
            data["nota"] = ("Sin pagos registrados en el sistema: se cobra el período actual. "
                            "No le digas que debe meses anteriores.")
        if pending:
            data["cobro_en_curso"] = pending._mirabilenet_json()
        if not service.monthly_price:
            data["sin_precio"] = True
        return data

    @api.model
    def conversation_monthly(self, pk, params):
        """Cuánto es su mensualidad, qué mes corresponde y cuánto sería adelantar."""
        conversation, partner, how, error = self._pay_context(pk)
        if error:
            return error
        services = self._pay_services(partner)
        if not services:
            return 404, {"codigo": "sin_servicio",
                         "detail": "Ese cliente no tiene un servicio de internet activo."}
        months = self._pay_months(params.get("meses"))
        result = [self._pay_service_json(i, s, months) for i, s in enumerate(services, 1)]
        if any(r.get("sin_precio") for r in result):
            region = services[:1].region_id
            self.env["mirabilenet.integration.alert"]._raise(
                "mensualidad-sin-precio:%d" % partner.id, "Bot con IA", "Cobro de mensualidad",
                "%s (%s, %s) quiere pagar su internet y su servicio no tiene precio mensual "
                "cargado. Cárguelo en Internet → Servicios." % (
                    partner.name, partner.mirabilenet_code or "sin código", region.name))
        return 200, {
            "titular": partner.name, "codigo_cliente": partner.mirabilenet_code,
            "localidad": partner.mirabilenet_region_id.name,
            "identificado_por": {"telefono": "su número registrado", "codigo": "código de cliente",
                                 "carnet": "carnet", "nombre": "nombre y localidad"}.get(how, how),
            "servicios": result,
            "como_seguir": "Dile el monto de su mensualidad y a qué mes corresponde, y pregúntale "
                           "si paga solo eso o quiere adelantar meses. Con su respuesta usa "
                           "«Pagar mensualidad» con los meses.",
        }

    @api.model
    def conversation_monthly_payment(self, pk, data):
        """Crea (o actualiza) el cobro y le manda el QR con el detalle."""
        conversation, partner, how, error = self._pay_context(pk)
        if error:
            return error
        services = self._pay_services(partner)
        service = self._pay_pick(services, data.get("servicio"))
        if not service:
            return 400, {"codigo": "elige_servicio",
                         "detail": "El cliente tiene %d servicios: pregúntale cuál paga "
                                   "(1, 2…)." % len(services)}
        if not service.monthly_price:
            return 409, {"codigo": "sin_precio",
                         "detail": "Su servicio no tiene precio cargado. Dile que estás "
                                   "confirmando el monto de su plan y que le escribes apenas lo "
                                   "tengas; no inventes un monto."}
        Payment = self.env["mirabilenet.monthly.payment"].sudo()
        busy = Payment.search([("service_id", "=", service.id), ("state", "=", "revision")],
                              limit=1)
        if busy:
            return 409, {"codigo": "en_revision", "cobro": busy._mirabilenet_json(),
                         "detail": "Ya mandó el comprobante de ese cobro y se está confirmando "
                                   "con caja: no le pidas pagar de nuevo."}
        months = self._pay_months(data.get("meses"))
        billing = service._mirabilenet_billing(self._today(), months)
        if months and months < len(billing["owed"]):
            # Primero se pagan los meses que debe: no se deja un hueco.
            months = len(billing["owed"])
        payment = Payment.search([("conversation_id", "=", conversation.id),
                                  ("service_id", "=", service.id), ("state", "=", "esperando")],
                                 order="id desc", limit=1)
        if not payment:
            payment = Payment.create({
                "conversation_id": conversation.id, "contact": conversation.contact,
                "partner_id": partner.id, "service_id": service.id, "identified_by": how,
                "simulated": conversation.channel == "simulador"})
        payment._mirabilenet_apply_plan(billing["plan"])
        qr = self._pay_send_qr(conversation, payment, data.get("mensaje_id"))
        return 201, dict(payment._mirabilenet_json(), qr=qr,
                         siguiente_paso="Dile en una o dos líneas que le mandaste el QR con el "
                                        "monto y que cuando pague te mande por aquí la foto del "
                                        "comprobante.")

    @api.model
    def _pay_send_qr(self, conversation, payment, message_id):
        region = payment.region_id
        qr = self.env["mirabilenet.payment.qr"].sudo()._current(region)
        if not qr or not qr.image:
            self.env["mirabilenet.integration.alert"]._raise(
                "qr-faltante-mensualidad:%d" % region.id, "Bot con IA", "Cobro de mensualidad",
                "Un cliente quiere pagar su mensualidad y la región %s no tiene un QR de pago "
                "vigente en Mensajería → QR de pago." % region.name)
            return {"estado": "sin_qr"}
        raw = base64.b64decode(qr.image)
        mime = content.real_type(raw)
        if mime not in ("image/jpeg", "image/png"):
            return {"estado": "sin_qr"}
        text = _("💳 *Pago de internet %(n)s*\nTitular: %(t)s\nCorresponde a: %(p)s\nTotal: "
                 "%(c)s %(a).2f\n📸 Cuando pague, mándenos por aquí la foto o el PDF del "
                 "comprobante.", n=payment.name, t=payment.partner_id.name,
                 p=payment.period_label, c=payment.currency_id.name, a=payment.amount)
        try:
            conversation._enqueue_outgoing(
                "imagen", {"texto": text[:1024]},
                "mensualidad:%d:%s:%s" % (payment.id, payment.months, message_id or "qr"),
                attachment={"content": raw, "mime": mime,
                            "name": content.safe_file_name("qr-pago-%s" % payment.name, mime)})
        except SendRejected as exc:
            return {"estado": "no_enviado", "detalle": exc.detail}
        return {"estado": "enviado"}
