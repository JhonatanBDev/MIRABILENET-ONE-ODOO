"""Anticipo de una venta de equipos: lectura del comprobante, pre-aprobación, técnico y gerente.

1. Llega la foto del comprobante (records.py la liga a la venta).
2. n8n (flujo «21 Anticipo: leer comprobante») la lee con IA: monto, fecha, número de
   operación, banco, destinatario.
3. Odoo la compara con lo esperado. Si cuadra, el anticipo queda **pre-aprobado**: se asigna
   el técnico con un horario tentativo (según sus reparaciones y trabajos pendientes) y se
   avisa al técnico y al cliente. Si no cuadra, queda observado, sin técnico todavía.
4. En los dos casos el gerente recibe el comprobante por WhatsApp y confirma con un botón
   («Sí, llegó» / «No llegó») o con sus palabras. Su «sí» verifica el pago; su «no» lo rechaza,
   libera el turno del técnico y avisa al cliente.
"""
import base64
import json
import logging
import re
import unicodedata
from datetime import timedelta
from urllib.request import Request, urlopen

from odoo import _, api, fields, models

from odoo.addons.mirabilenet_personal.models import mirabilenet_staff_template as staff_tpl
from odoo.addons.mirabilenet_whatsapp.whatsapp import n8n

_logger = logging.getLogger(__name__)

PARAM = "mirabilenet_bot_ventas."
OCR_URL_PARAM = PARAM + "ocr_webhook_url"
OCR_DEFAULT_URL = "http://n8n:5678/webhook/mirabilenet-ocr-comprobante"
OCR_MAX_ATTEMPTS = 3
#: Diferencia de monto que todavía se acepta (redondeos del banco).
TOLERANCE = 1.0
#: Un comprobante más viejo que esto, respecto de la aceptación de la venta, se observa.
MAX_DAYS_BEFORE = 2

# Avisos nuevos al personal (se suman a los del módulo de personal).
NEW_KINDS = [("instalacion_asignada", "Instalación asignada al técnico"),
             ("instalacion_cancelada", "Instalación suspendida (pago no confirmado)"),
             ("anticipo_verificar", "Comprobante de anticipo para el gerente")]
staff_tpl.VARIABLES.update({
    "horario": "Horario tentativo de la instalación",
    "detalle": "Qué hay que instalar",
    "monto": "Monto esperado del anticipo",
    "lectura": "Lo que leyó el sistema en el comprobante",
    "resultado": "Pre-aprobado u observado, con el motivo",
})
staff_tpl.ACTIONS.update({"pago_llego": "Sí, llegó", "pago_no_llego": "No llegó"})

SI = ("si", "sí", "llego", "llegó", "confirmo", "confirmado", "confirmada", "correcto", "ok",
      "okey", "recibido", "aprobado", "aprobar", "esta bien", "está bien", "ya esta", "ya está",
      "verificado", "dale")
NO = ("no llego", "no llegó", "no ha llegado", "no hay", "no esta", "no está", "no entro",
      "no entró", "rechaz", "falso", "no aparece", "no figura", "no")


def _plain(text):
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", text.lower()).strip()


def answer_of(text):
    """'si', 'no' o None. Lo negativo se revisa primero («no llegó» no es «llegó»)."""
    plain = _plain(text)
    if not plain:
        return None
    words = set(re.findall(r"[a-z]+", plain))
    for phrase in NO:
        p = _plain(phrase)
        if (" " in p and p in plain) or p in words or (p == "rechaz" and "rechaz" in plain):
            return "no"
    for phrase in SI:
        p = _plain(phrase)
        if (" " in p and p in plain) or p in words:
            return "si"
    return None


class MirabilenetStaffTemplate(models.Model):
    _inherit = "mirabilenet.staff.template"

    kind = fields.Selection(selection_add=NEW_KINDS, ondelete={k: "cascade" for k, _l in NEW_KINDS})


class MirabilenetStaffNotice(models.Model):
    _inherit = "mirabilenet.staff.notice"

    kind = fields.Selection(selection_add=NEW_KINDS, ondelete={k: "cascade" for k, _l in NEW_KINDS})
    proof_id = fields.Many2one("mirabilenet.whatsapp.proof", string="Comprobante", index=True,
                               ondelete="cascade")

    @api.model
    def _open_proof_checks(self, user):
        return self.sudo().search([
            ("user_id", "=", user.id), ("kind", "=", "anticipo_verificar"),
            ("answered_at", "=", False), ("proof_id.state", "=", "revision"),
            ("create_date", ">=", fields.Datetime.subtract(fields.Datetime.now(), days=7))],
            order="id desc")

    @api.model
    def _handle_incoming(self, user, kind, text, data, external_id=""):
        """El gerente también puede contestar con sus palabras: «sí llegó», «no llegó»,
        «confirmo COT-2026-0099»."""
        option = (data or {}).get("opcion_id") or ""
        if kind != "respuesta" or not option:
            checks = self._open_proof_checks(user.sudo())
            answer = answer_of(text) if checks else None
            if checks and answer:
                upper = (text or "").upper()
                named = checks.filtered(lambda n: n.proof_id._mirabilenet_check_ref()
                                        and n.proof_id._mirabilenet_check_ref().upper() in upper)
                if not named and len(checks) > 1:
                    self._reply(user, _(
                        "Tengo %s comprobantes esperando su confirmación. Indique cuál, "
                        "por ejemplo «llegó %s»: %s", len(checks),
                        checks[0].proof_id._mirabilenet_check_ref(),
                        ", ".join(n.proof_id._mirabilenet_check_ref() for n in checks)))
                    return "anticipo_cual"
                notice = named[:1] or checks[:1]
                return notice._apply("pago_llego" if answer == "si" else "pago_no_llego")
            done = self._mirabilenet_install_by_text(user.sudo(), text)
            if done:
                return done
        return super()._handle_incoming(user, kind, text, data, external_id)

    @api.model
    def _mirabilenet_install_by_text(self, user, text):
        """«terminé la instalación S00012», «listo», «recibido»: sobre sus instalaciones
        abiertas, si no hay una avería abierta que pueda ser lo que quiso decir."""
        from odoo.addons.mirabilenet_personal.personal import interprete
        plain = _plain(text)
        action = ("recibido" if re.search(r"\brecibid[oa]\b", plain) else
                  "terminada" if interprete.accion(text) == "arreglado" or "termin" in plain
                  or "instalad" in plain else None)
        if not action:
            return None
        tasks = self.env["project.task"].sudo().search([
            ("user_ids", "in", user.id), ("mirabilenet_sale_order_id", "!=", False),
            ("is_closed", "=", False)], order="date_deadline, id")
        if not tasks:
            return None
        upper = (text or "").upper()
        named = tasks.filtered(lambda t: t.mirabilenet_sale_order_id.name.upper() in upper)
        if not named and self._open_assignments(user):
            return None          # puede ser la avería: que lo resuelva el flujo de averías
        task = named[:1] or tasks[:1]
        return task._mirabilenet_apply_action(action, user)

    def _apply(self, action, note=False):
        self.ensure_one()
        if self.proof_id and action in ("pago_llego", "pago_no_llego"):
            self.sudo().write({"answer": staff_tpl.ACTIONS[action],
                               "answered_at": fields.Datetime.now()})
            return self.proof_id._mirabilenet_manager_answer(self.user_id, action == "pago_llego")
        return super()._apply(action, note=note)


class ProjectTask(models.Model):
    _inherit = "project.task"

    mirabilenet_sale_order_id = fields.Many2one("sale.order", string="Venta a instalar",
                                                index=True, ondelete="set null")

    def _mirabilenet_notify_assignees(self, users):
        # La instalación se avisa con su propia plantilla (con dirección y horario).
        if self.env.context.get("mirabilenet_no_task_notice"):
            return
        return super()._mirabilenet_notify_assignees(users)

    def _mirabilenet_apply_action(self, action, user):
        result = super()._mirabilenet_apply_action(action, user)
        order = self.sudo().mirabilenet_sale_order_id
        if order and action == "terminada" and order.mirabilenet_install2_task_id \
                and self.sudo() != order.mirabilenet_install2_task_id:
            order.message_post(body=_("%s terminó el cableado (WhatsApp).", user.name))
            return result
        if order and action == "terminada":
            order.mirabilenet_install_done = True
            order.message_post(body=_("%s terminó la instalación (WhatsApp).", user.name))
        return result


class SaleOrder(models.Model):
    _inherit = "sale.order"

    mirabilenet_install_user_id = fields.Many2one("res.users", string="Técnico asignado",
                                                  tracking=True, index=True, copy=False)
    mirabilenet_install_task_id = fields.Many2one("project.task", string="Tarea de instalación",
                                                  readonly=True, copy=False)
    mirabilenet_install_tentative = fields.Boolean(
        string="Horario tentativo", copy=False, help="Asignado con el anticipo pre-aprobado: se confirma "
        "cuando el gerente confirma que llegó el pago.")
    mirabilenet_install_done = fields.Boolean(string="Instalación terminada", tracking=True,
                                              copy=False)
    mirabilenet_install2_date = fields.Date(string="Día de colocar los equipos", copy=False,
                                            help="Instalación de cámaras en dos días: el primero "
                                                 "el cableado, el segundo los equipos.")
    mirabilenet_install2_slot = fields.Selection([("manana", "Mañana"), ("tarde", "Tarde")],
                                                 string="Franja (equipos)", copy=False)
    mirabilenet_install2_task_id = fields.Many2one("project.task", string="Tarea de equipos",
                                                   readonly=True, copy=False)

    def _mirabilenet_two_step(self):
        """Cámaras: primero el cableado y al día siguiente los equipos (el tiempo de comprar y
        retirar en DigiCorp)."""
        self.ensure_one()
        return any(line.mirabilenet_cot_group == "mano_obra" and "cable" in (line.name or "").lower()
                   for line in self.order_line)

    def _mirabilenet_equipment_day_label(self):
        self.ensure_one()
        Agenda = self.env["mirabilenet.bot.agenda"]
        if self.mirabilenet_install2_date and self.mirabilenet_install2_slot:
            return Agenda.label(self.mirabilenet_install2_date, self.mirabilenet_install2_slot)
        if self.mirabilenet_install_date and self.mirabilenet_install_slot:
            return Agenda.label(self.mirabilenet_install_date, self.mirabilenet_install_slot)
        return ""

    def _mirabilenet_needs_install(self):
        self.ensure_one()
        return bool(self.mirabilenet_install_date or any(
            line.mirabilenet_cot_group == "mano_obra" for line in self.order_line))

    def _mirabilenet_install_project(self):
        project = self.env.ref("mirabilenet_bot_ventas.project_instalaciones",
                               raise_if_not_found=False)
        return project.sudo() if project else self.env["project.project"].sudo().create(
            {"name": "Instalaciones"})

    def _mirabilenet_detail(self, supply=None):
        self.ensure_one()
        items = [line for line in self.order_line if not line.display_type
                 and line.product_uom_qty and line.mirabilenet_cot_group not in ("mano_obra", "viaticos")
                 and (not supply or line.mirabilenet_cot_supply == supply)]
        text = ", ".join("%g %s" % (line.product_uom_qty, (line.product_id.name or line.name)[:40])
                         for line in items[:6])
        if len(items) > 6:
            text += _(" y %s más", len(items) - 6)
        return text or self.name

    def _mirabilenet_assign_installer(self, notify_customer=True, confirmed=False):
        """Asigna técnico y horario tentativo; avisa al técnico y, si se puede, al cliente.
        Devuelve la asignación o None si no hay técnico en la región."""
        self.ensure_one()
        order = self.sudo()
        if not order._mirabilenet_needs_install() or order.mirabilenet_install_task_id:
            return None
        region = order.mirabilenet_bot_region_id or order.partner_id.mirabilenet_region_id
        Agenda = self.env["mirabilenet.bot.agenda"]
        two = order._mirabilenet_two_step()
        pick = Agenda.assign_technician(region, order.mirabilenet_install_date,
                                        order.mirabilenet_install_slot, exclude=order,
                                        allow_today=two) \
            if region else None
        pick2 = Agenda.assign_technician(region, exclude=order, only=pick["tecnico"],
                                         after=pick["fecha"]) if pick and two else None
        if not pick:
            self.env["mirabilenet.integration.alert"]._raise(
                "sin-tecnico:%s" % (region.id if region else 0), "Bot con IA",
                "Instalación sin técnico",
                "La venta %s tiene el anticipo pre-aprobado pero no hay técnico registrado en la "
                "región %s: asígnelo a mano." % (order.name, region.name if region else "?"))
            order.message_post(body=_("No hay técnico en la región para asignar la instalación."))
            return None
        tech = pick["tecnico"]
        order.write({"mirabilenet_install_user_id": tech.id,
                     "mirabilenet_install_date": pick["fecha"],
                     "mirabilenet_install_slot": pick["franja"],
                     "mirabilenet_install2_date": pick2["fecha"] if pick2 else False,
                     "mirabilenet_install2_slot": pick2["franja"] if pick2 else False,
                     "mirabilenet_install_tentative": not confirmed})
        when = pick["texto"]
        if pick2:
            when = _("cableado %(a)s · equipos %(b)s", a=pick["texto"], b=pick2["texto"])
        partner = order.partner_id
        phone = order.mirabilenet_cot_customer_whatsapp or partner.phone or ""
        address = order.mirabilenet_install_address or partner.street or ""
        if order.mirabilenet_install_reference:
            address = "%s (%s)" % (address, order.mirabilenet_install_reference)
        description = "<p>%s</p><ul>%s</ul>" % (
            _("Instalación del pedido %s", order.name), "".join(
                "<li>%s</li>" % v for v in (
                    _("Cliente: %s · %s", partner.name, phone), _("Dirección: %s", address),
                    _("Horario tentativo: %s", when),
                    _("Mapa: %s", order.mirabilenet_install_map or "-"),
                    _("Equipos: %s", order._mirabilenet_detail()))))
        Task = self.env["project.task"].sudo().with_context(
            mirabilenet_no_task_notice=True, mail_create_nolog=True)
        task = Task.create({
            "name": (_("Cableado %s · %s", order.name, partner.name) if pick2
                     else _("Instalación %s · %s", order.name, partner.name)),
            "project_id": order._mirabilenet_install_project().id,
            "user_ids": [(6, 0, tech.ids)], "date_deadline": pick["fecha"],
            "description": description + (_("<p>Día 1: cableado con el material de la regional "
                                             "(UTP, conectores, cable canal, fuentes).</p>")
                                           if pick2 else ""),
            "partner_id": partner.id, "mirabilenet_sale_order_id": order.id})
        order.mirabilenet_install_task_id = task
        if pick2:
            order.mirabilenet_install2_task_id = Task.create({
                "name": _("Equipos %s · %s", order.name, partner.name),
                "project_id": order._mirabilenet_install_project().id,
                "user_ids": [(6, 0, tech.ids)], "date_deadline": pick2["fecha"],
                "description": description + _("<p>Día 2: colocar y configurar los equipos "
                                               "comprados en DigiCorp.</p>"),
                "partner_id": partner.id, "mirabilenet_sale_order_id": order.id})
        load = pick["carga"]
        order.message_post(body=_(
            "Instalación asignada a %(tec)s para el %(cuando)s (tentativo). Antes tiene "
            "%(rep)s reparación(es), %(tar)s tarea(s) y %(ins)s instalación(es).",
            tec=tech.name, cuando=when, rep=load["reparaciones"],
            tar=load["tareas"], ins=load["instalaciones"]))
        self.env["mirabilenet.staff.notice"]._notify(tech, "instalacion_asignada", {
            "referencia": order.name, "cliente": partner.name, "telefono": phone or "-",
            "direccion": address or "-", "horario": when + ("" if confirmed else " (tentativo)"),
            "detalle": (_("Día 1 cableado (material de la regional); día 2 equipos: %s",
                          order._mirabilenet_detail("digicorp"))
                        if pick2 else order._mirabilenet_detail()),
            "mapa": order.mirabilenet_install_map or "-"}, task=task)
        if notify_customer:
            moved = _(" (movimos tu horario porque el técnico tiene trabajos pendientes antes)") \
                if pick["movida"] else ""
            if confirmed and pick2:
                text = _(
                    "✅ Confirmamos tu anticipo de %(pedido)s. Tu instalación va en dos partes con "
                    "%(tec)s: el *%(a)s* pasamos el cableado y el *%(b)s* colocamos y configuramos "
                    "los equipos. El técnico te escribe antes de ir.",
                    pedido=order.name, a=pick["texto"], b=pick2["texto"], tec=tech.name.split()[0])
            elif confirmed:
                text = _(
                    "✅ Confirmamos tu anticipo de %(pedido)s. Tu instalación queda para el "
                    "*%(cuando)s* con %(tec)s. El técnico te escribe antes de ir.",
                    pedido=order.name, cuando=pick["texto"], tec=tech.name.split()[0])
            elif pick2:
                text = _(
                    "✅ Recibimos tu comprobante del anticipo de %(pedido)s y quedó pre-aprobado. "
                    "Tu instalación va en dos partes con %(tec)s: el *%(a)s* pasamos el cableado y "
                    "el *%(b)s* colocamos y configuramos los equipos%(mov)s. Es tentativo: apenas "
                    "confirmemos el pago en caja te lo confirmo.",
                    pedido=order.name, a=pick["texto"], b=pick2["texto"],
                    tec=tech.name.split()[0], mov=moved)
            else:
                text = _(
                    "✅ Recibimos tu comprobante del anticipo de %(pedido)s y quedó pre-aprobado. "
                    "Tu instalación queda tentativa para el *%(cuando)s* con %(tec)s%(mov)s. "
                    "Apenas confirmemos el pago en caja te lo confirmo.",
                    pedido=order.name, cuando=pick["texto"], tec=tech.name.split()[0], mov=moved)
            order._mirabilenet_tell_customer(
                text, "anticipo:%d:%s" % (order.id, "agendado" if confirmed else "preaprobado"))
        return pick

    def _mirabilenet_release_installer(self, reason):
        """El pago no llegó: se libera el turno del técnico y se le avisa."""
        order = self.sudo()
        task, tech = order.mirabilenet_install_task_id, order.mirabilenet_install_user_id
        order.mirabilenet_install2_task_id.with_context(
            mirabilenet_no_task_notice=True).write({"state": "1_canceled"})
        order.mirabilenet_purchase_ids.filtered(lambda p: p.state == "cola").write(
            {"state": "cancelado"})
        if task:
            task.with_context(mirabilenet_no_task_notice=True).write({"state": "1_canceled"})
            if tech:
                self.env["mirabilenet.staff.notice"]._notify(tech, "instalacion_cancelada", {
                    "referencia": order.name, "cliente": order.partner_id.name,
                    "horario": order.env["mirabilenet.bot.agenda"].label(
                        order.mirabilenet_install_date, order.mirabilenet_install_slot)
                    if order.mirabilenet_install_date and order.mirabilenet_install_slot else "-",
                    "nota": reason}, task=task)
        order.write({"mirabilenet_install_task_id": False, "mirabilenet_install_user_id": False,
                     "mirabilenet_install_tentative": False, "mirabilenet_install2_task_id": False,
                     "mirabilenet_install2_date": False, "mirabilenet_install2_slot": False})

    def _mirabilenet_tell_customer(self, text, key):
        self.ensure_one()
        conversation = self.mirabilenet_bot_conversation_id
        if conversation and conversation._window_is_open():
            try:
                conversation._enqueue_outgoing("texto", {"texto": text}, key, origin="persona")
                return True
            except Exception as exc:  # noqa: BLE001 - el aviso nunca frena el proceso
                _logger.info("Aviso al cliente de %s no enviado: %s", self.name, exc)
        self.message_post(body=_("No se pudo avisar al cliente por WhatsApp: %s", text))
        return False


class MirabilenetWhatsappProof(models.Model):
    _inherit = "mirabilenet.whatsapp.proof"

    ocr_state = fields.Selection([("pendiente", "Por leer"), ("leido", "Leído"),
                                  ("error", "No se pudo leer")], string="Lectura",
                                 readonly=True, index=True)
    ocr_attempts = fields.Integer(readonly=True)
    ocr_data = fields.Json(string="Lectura del comprobante", readonly=True)
    ocr_amount = fields.Float(string="Monto leído", readonly=True)
    ocr_currency = fields.Char(string="Moneda leída", readonly=True)
    ocr_date = fields.Char(string="Fecha leída", readonly=True)
    ocr_reference = fields.Char(string="N.º de operación", readonly=True, index=True)
    ocr_bank = fields.Char(string="Banco", readonly=True)
    ocr_payee = fields.Char(string="Destinatario", readonly=True)
    precheck = fields.Selection([("preaprobado", "Pre-aprobado"), ("observado", "Observado")],
                                string="Pre-aprobación", readonly=True, index=True)
    precheck_note = fields.Char(string="Motivo", readonly=True)
    manager_notified = fields.Boolean(string="Enviado al gerente", readonly=True)

    # ------------------------------------------------------------------
    @api.model
    def _mirabilenet_queue_ocr(self, proof):
        if proof.sale_order_id and not proof.ocr_state:
            proof.sudo().ocr_state = "pendiente"
            self.env.ref("mirabilenet_bot_ventas.cron_anticipo_ocr").sudo()._trigger()

    @api.model
    def _cron_anticipo_ocr(self):
        proofs = self.sudo().search([("ocr_state", "=", "pendiente"),
                                     ("sale_order_id", "!=", False),
                                     ("state", "=", "revision")], order="id", limit=10)
        for proof in proofs:
            proof._mirabilenet_process_advance()
            self.env.cr.commit()
        return len(proofs)

    def _mirabilenet_read(self):
        """Lectura con IA vía n8n. Devuelve el dict leído o lanza excepción."""
        self.ensure_one()
        url = self.env["ir.config_parameter"].sudo().get_param(OCR_URL_PARAM) or OCR_DEFAULT_URL
        n8n.check_url(url)
        body = n8n.encode_body({
            "evento": "ocr_comprobante", "comprobante_id": self.id,
            "mime": self.mime_type or "image/jpeg",
            "imagen_b64": (self.file or b"").decode() if isinstance(self.file, bytes)
            else (self.file or ""),
            "modelo": self.env["ir.config_parameter"].sudo().get_param(
                PARAM + "ocr_modelo", "gemini-flash-latest")})
        request = Request(url, data=body, method="POST")
        for name, value in n8n.headers_for(n8n.webhook_secret(), body).items():
            request.add_header(name, value)
        with urlopen(request, timeout=90) as response:
            answer = json.loads(response.read() or b"{}")
        if not answer.get("ok"):
            raise ValueError(answer.get("error") or "lectura fallida")
        return answer.get("lectura") or {}

    def _mirabilenet_evaluate(self, data):
        """(«preaprobado» | «observado», motivo) comparando la lectura con la venta."""
        self.ensure_one()
        order = self.sale_order_id
        notes = []
        if not data.get("es_comprobante"):
            return "observado", _("no parece un comprobante de pago")
        if not data.get("legible", True):
            notes.append(_("no se lee bien"))
        if (data.get("estado_transaccion") or "").lower() == "fallida":
            notes.append(_("el comprobante dice que la transacción no se completó"))
        expected = order.mirabilenet_bot_advance or 0.0
        amount = float(data.get("monto") or 0)
        currency = (data.get("moneda") or "").upper()
        if currency and currency != (order.currency_id.name or "BOB").upper():
            notes.append(_("está en %s y el anticipo es en %s", currency, order.currency_id.name))
        elif amount + TOLERANCE < expected:
            notes.append(_("el monto (%(a).2f) es menor al anticipo (%(e).2f)", a=amount,
                           e=expected))
        day = fields.Date.to_date(data.get("fecha")) if re.match(
            r"^\d{4}-\d{2}-\d{2}$", data.get("fecha") or "") else None
        today = self.env["mirabilenet.bot.agenda"]._today()
        accepted = fields.Date.to_date(order.date_order) if order.date_order else today
        if not day:
            notes.append(_("no se ve la fecha"))
        elif day > today + timedelta(days=1) or day < accepted - timedelta(days=MAX_DAYS_BEFORE):
            notes.append(_("la fecha (%s) no corresponde a esta venta", day.strftime("%d/%m/%Y")))
        reference = re.sub(r"\s+", "", data.get("numero_operacion") or "")
        if reference and self.sudo().search_count([
                ("ocr_reference", "=", reference), ("id", "!=", self.id),
                ("state", "!=", "rechazado")]):
            notes.append(_("ese número de operación ya se usó en otro comprobante"))
        if notes:
            return "observado", "; ".join(notes)
        return "preaprobado", _("monto, fecha y número de operación cuadran")

    def _mirabilenet_process_advance(self):
        self.ensure_one()
        proof = self.sudo()
        order = proof.sale_order_id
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
            proof._mirabilenet_after_check()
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
        state, note = proof._mirabilenet_evaluate(data)
        proof.write({"precheck": state, "precheck_note": note[:250]})
        order.message_post(body=_("Comprobante %(id)s leído: %(res)s (%(note)s).", id=proof.id,
                                  res=dict(proof._fields["precheck"].selection)[state], note=note))
        proof._mirabilenet_after_check()
        return True

    def _mirabilenet_after_check(self):
        """Pre-aprobado: técnico + cliente. Siempre: al gerente."""
        proof = self.sudo()
        order = proof.sale_order_id
        if proof.precheck == "preaprobado":
            # El técnico se agenda recién cuando el gerente confirma que llegó el pago.
            order.mirabilenet_bot_advance_state = "preaprobado"
            order._mirabilenet_tell_customer(_(
                "✅ Recibimos tu comprobante del anticipo de %s. Lo estamos confirmando con caja; "
                "apenas se confirme te paso el día de la instalación y el técnico.", order.name),
                "anticipo:%d:preaprobado" % order.id)
        else:
            order._mirabilenet_tell_customer(_(
                "Recibimos tu comprobante del anticipo de %s. Lo estamos revisando con caja y "
                "te aviso apenas quede confirmado.", order.name),
                "anticipo:%d:observado" % order.id)
        proof._mirabilenet_send_to_manager()

    @api.model
    def _mirabilenet_managers(self, region):
        Users = self.env["res.users"].sudo()
        managers = Users.search([("mirabilenet_role", "=", "gerencia"),
                                 ("share", "=", False)])._mirabilenet_reachable()
        return managers or Users._mirabilenet_region_supervisors(region)

    def _mirabilenet_public_link(self):
        """Enlace con token para ver la foto sin entrar a Odoo."""
        self.ensure_one()
        attachment = self.env["ir.attachment"].sudo().search([
            ("res_model", "=", self._name), ("res_id", "=", self.id),
            ("res_field", "=", "file")], limit=1)
        if not attachment:
            return "%s/odoo/mirabilenet.whatsapp.proof/%d" % (self.get_base_url(), self.id)
        token = attachment.access_token or attachment.generate_access_token()[0]
        return "%s/web/content/%d?access_token=%s" % (self.get_base_url(), attachment.id, token)

    def _mirabilenet_send_to_manager(self):
        proof = self.sudo()
        if proof.manager_notified:
            return
        order = proof.sale_order_id
        region = order.mirabilenet_bot_region_id or order.partner_id.mirabilenet_region_id
        managers = self._mirabilenet_managers(region)
        if not managers:
            order.message_post(body=_("No hay gerente con WhatsApp para confirmar el pago."))
            return
        reading = (_("%(m)s %(c)s, %(f)s, op. %(r)s, %(b)s → %(d)s", m=proof.ocr_amount or "?",
                     c=proof.ocr_currency or "", f=proof.ocr_date or "sin fecha",
                     r=proof.ocr_reference or "-", b=proof.ocr_bank or "banco ?",
                     d=proof.ocr_payee or "destino ?")
                   if proof.ocr_state == "leido" else _("no se pudo leer"))
        result = "%s: %s" % (dict(proof._fields["precheck"].selection).get(proof.precheck, "-"),
                             proof.precheck_note or "")
        if order.mirabilenet_install_user_id:
            result += _(". Técnico %s, %s (tentativo)", order.mirabilenet_install_user_id.name,
                        self.env["mirabilenet.bot.agenda"].label(
                            order.mirabilenet_install_date, order.mirabilenet_install_slot))
        notices = self.env["mirabilenet.staff.notice"]._notify(managers, "anticipo_verificar", {
            "referencia": order.name, "cliente": order.partner_id.name,
            "monto": "%s %.2f" % (order.currency_id.name, order.mirabilenet_bot_advance),
            "lectura": reading, "resultado": result, "enlace": proof._mirabilenet_public_link()})
        notices.write({"proof_id": proof.id})
        proof.manager_notified = True

    def _mirabilenet_manager_answer(self, manager, arrived):
        """La respuesta del gerente por WhatsApp."""
        proof = self.sudo()
        Notice = self.env["mirabilenet.staff.notice"]
        order = proof.sale_order_id
        if proof.state != "revision":
            Notice._reply(manager, _("El comprobante de %s ya fue revisado (%s).", order.name,
                                     dict(proof._fields["state"].selection)[proof.state]))
            return "ya_revisado"
        # Las demás confirmaciones pendientes de este comprobante (otros gerentes) se cierran.
        Notice.sudo().search([("proof_id", "=", proof.id), ("answered_at", "=", False)]).write(
            {"answered_at": fields.Datetime.now(), "answer": _("Respondió %s", manager.name)})
        if arrived:
            proof.with_user(manager).sudo().with_context(
                mirabilenet_no_customer_notice=True).action_verify()
            if order._mirabilenet_needs_install() and not order.mirabilenet_install_task_id:
                order._mirabilenet_assign_installer(notify_customer=True, confirmed=True)
            elif not order._mirabilenet_needs_install():
                order._mirabilenet_tell_customer(_(
                    "✅ Confirmamos tu anticipo de %s. Te avisamos cuando tu pedido esté listo "
                    "para entregar.", order.name), "anticipo:%d:confirmado" % order.id)
            order.mirabilenet_install_tentative = False
            Notice._reply(manager, _("Listo: anticipo de %s confirmado.", order.name))
            if order._mirabilenet_queue_digicorp_purchase():
                Notice._reply(manager, _("Ahora cargo al carrito de DigiCorp los equipos de %s y "
                                         "te paso el detalle para que lo pagues.", order.name))
            if order.mirabilenet_install_user_id:
                Notice._reply(order.mirabilenet_install_user_id, _(
                    "Confirmado el pago de %s: la instalación del %s queda en firme.",
                    order.name, self.env["mirabilenet.bot.agenda"].label(
                        order.mirabilenet_install_date, order.mirabilenet_install_slot)))
            return "anticipo_confirmado"
        reason = _("el pago no figura todavía en nuestra cuenta")
        order._mirabilenet_release_installer(reason)
        proof.with_user(manager).sudo().with_context(mirabilenet_reason=reason).action_reject()
        order.mirabilenet_bot_advance_state = "pendiente"
        Notice._reply(manager, _("Anotado: el anticipo de %s no llegó. Le avisé al cliente y "
                                 "se liberó el turno del técnico.", order.name))
        return "anticipo_rechazado"
