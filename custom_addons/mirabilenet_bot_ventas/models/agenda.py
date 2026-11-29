"""Agenda de instalaciones que ofrece el bot: cupos por día y franja según la lista de espera.

Cada región tiene N instalaciones por franja (mañana / tarde) en los días laborables. Ocupan
cupo las instalaciones ya agendadas (servicios pendientes de instalación y ventas de equipos
con instalación) y, antes que nadie, la lista de espera: los servicios pendientes que todavía
no tienen fecha toman los primeros cupos libres. Lo que queda es lo que el bot puede ofrecer.
"""
from collections import Counter
from datetime import datetime, timedelta

import pytz

from odoo import api, models

PARAM = "mirabilenet_bot_ventas."
DEFAULTS = {"cupos_por_franja": "3", "dias_laborables": "0,1,2,3,4,5", "dias_minimos": "1",
            "horizonte_dias": "21", "anticipo": "0.5", "trabajos_por_tecnico_franja": "2",
            "dias_tareas_cercanas": "7"}
SLOTS = [("manana", "mañana"), ("tarde", "tarde")]
DAYS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
TZ = "America/La_Paz"


class MirabilenetBotAgenda(models.AbstractModel):
    _name = "mirabilenet.bot.agenda"
    _description = "Bot: agenda de instalaciones"

    @api.model
    def _param(self, key):
        return self.env["ir.config_parameter"].sudo().get_param(PARAM + key, DEFAULTS[key])

    @api.model
    def _int(self, key):
        try:
            return int(float(self._param(key)))
        except (TypeError, ValueError):
            return int(DEFAULTS[key])

    @api.model
    def _today(self):
        return datetime.now(pytz.timezone(TZ)).date()

    @api.model
    def _workdays(self):
        try:
            return {int(d) for d in self._param("dias_laborables").split(",") if d.strip()}
        except ValueError:
            return {0, 1, 2, 3, 4, 5}

    @api.model
    def label(self, day, slot):
        return "%s %s por la %s" % (DAYS[day.weekday()], day.strftime("%d/%m"),
                                    dict(SLOTS).get(slot, slot))

    @api.model
    def _occupied(self, region, since):
        """Cupos tomados por (fecha, franja) y la lista de espera sin fecha."""
        Service = self.env["mirabilenet.service"].sudo()
        pending = Service.search([("region_id", "=", region.id),
                                  ("state", "=", "pendiente_instalacion")])
        taken = Counter((s.mirabilenet_install_date, s.mirabilenet_install_slot)
                        for s in pending if s.mirabilenet_install_date
                        and s.mirabilenet_install_date >= since and s.mirabilenet_install_slot)
        waiting = len(pending.filtered(lambda s: not s.mirabilenet_install_date))
        orders = self.env["sale.order"].sudo().search([
            ("mirabilenet_bot_region_id", "=", region.id), ("state", "=", "sale"),
            ("mirabilenet_install_date", ">=", since)])
        taken.update((o.mirabilenet_install_date, o.mirabilenet_install_slot) for o in orders
                     if o.mirabilenet_install_slot)
        # Segundo día de las instalaciones de cámaras (colocar los equipos).
        if "mirabilenet_install2_date" in self.env["sale.order"]._fields:
            second = self.env["sale.order"].sudo().search([
                ("mirabilenet_bot_region_id", "=", region.id), ("state", "=", "sale"),
                ("mirabilenet_install2_date", ">=", since)])
            taken.update((o.mirabilenet_install2_date, o.mirabilenet_install2_slot)
                         for o in second if o.mirabilenet_install2_slot)
        return taken, waiting, len(pending)

    @api.model
    def free_slots(self, region, limit=6):
        """Los próximos cupos libres de la región, ya descontada la lista de espera."""
        today = self._today()
        start = today + timedelta(days=max(self._int("dias_minimos"), 0))
        capacity = max(self._int("cupos_por_franja"), 1)
        taken, waiting, pending = self._occupied(region, start)
        workdays = self._workdays()
        free, backlog = [], waiting
        day = start
        for _i in range(max(self._int("horizonte_dias"), 7)):
            if day.weekday() in workdays:
                for slot, _label in SLOTS:
                    room = capacity - taken.get((day, slot), 0)
                    used = min(room, backlog)          # la lista de espera va primero
                    backlog -= max(used, 0)
                    room -= max(used, 0)
                    if room > 0:
                        free.append({"fecha": day.isoformat(), "franja": slot,
                                     "texto": self.label(day, slot), "libres": room})
            if len(free) >= limit:
                break
            day += timedelta(days=1)
        first = free[0]["fecha"] if free else None
        wait_days = (datetime.strptime(first, "%Y-%m-%d").date() - today).days if first else None
        demand = ("alta" if wait_days is not None and wait_days > 5 else
                  "media" if wait_days is not None and wait_days > 2 else "normal")
        cost = self.env["ir.config_parameter"].sudo().get_param(
            PARAM + "costo_instalacion_%s" % (region.code or region.id).lower()) or \
            self.env["ir.config_parameter"].sudo().get_param(PARAM + "costo_instalacion")
        return {"region": region.name, "costo_instalacion": cost or None,
                "instalacion_se_paga": "al técnico el día de la instalación",
                "instalaciones_pendientes": pending,
                "en_lista_de_espera_sin_fecha": waiting, "demanda": demand,
                "dias_de_espera": wait_days, "cupos": free[:limit]}

    @api.model
    def check_slot(self, region, day, slot):
        """True si ese día y franja siguen libres."""
        if slot not in dict(SLOTS):
            return False
        return any(c["fecha"] == day and c["franja"] == slot
                   for c in self.free_slots(region, limit=60)["cupos"])

    # ------------------------------------------------------------------
    # Técnico de una instalación de equipos
    # ------------------------------------------------------------------
    @api.model
    def _technicians(self, region):
        return self.env["res.users"].sudo().search([
            ("mirabilenet_role", "=", "tecnico"), ("mirabilenet_region_id", "=", region.id),
            ("share", "=", False)]).filtered("active")

    @api.model
    def _technician_load(self, user, since):
        """Lo que el técnico ya tiene antes: reparaciones abiertas (van primero), tareas con
        fecha cercana y las instalaciones que ya tiene agendadas, por (fecha, franja)."""
        repairs = self.env["maintenance.request"].sudo().search_count([
            ("user_id", "=", user.id), ("stage_id.done", "=", False)])
        horizon = since + timedelta(days=self._int("dias_tareas_cercanas"))
        tasks = self.env["project.task"].sudo().search_count([
            ("user_ids", "in", user.id), ("is_closed", "=", False),
            ("mirabilenet_sale_order_id", "=", False), ("project_id", "!=", False),
            "|", ("date_deadline", "=", False), ("date_deadline", "<=", horizon)])
        orders = self.env["sale.order"].sudo().search([
            ("mirabilenet_install_user_id", "=", user.id), ("state", "=", "sale"),
            ("mirabilenet_install_done", "=", False), ("mirabilenet_install_date", ">=", since)])
        booked = Counter((o.mirabilenet_install_date, o.mirabilenet_install_slot) for o in orders)
        if "mirabilenet_install2_date" in self.env["sale.order"]._fields:
            second = self.env["sale.order"].sudo().search([
                ("mirabilenet_install_user_id", "=", user.id), ("state", "=", "sale"),
                ("mirabilenet_install_done", "=", False), ("mirabilenet_install2_date", ">=", since)])
            booked.update((o.mirabilenet_install2_date, o.mirabilenet_install2_slot) for o in second)
        return repairs, tasks, booked

    @api.model
    def assign_technician(self, region, preferred_day=None, preferred_slot=None, exclude=None,
                          allow_today=False, only=None, after=None):
        """Elige técnico y horario tentativo. Prioridad: las reparaciones abiertas del técnico
        (fibra caída, averías) y sus tareas cercanas ocupan sus primeros turnos; después sus
        instalaciones ya agendadas. Gana el que puede ir antes (empate: el menos cargado).
        Respeta la fecha que eligió el cliente si ese técnico está libre ese turno."""
        techs = only or self._technicians(region)
        if not techs:
            return None
        cupos = self.free_slots(region, limit=60)["cupos"]
        today = self._today()
        today_slots = []
        if allow_today and today.weekday() in self._workdays():
            # «Si hay tiempo ese día y el técnico no tiene pendientes, comenzamos hoy»: la mañana
            # hasta las 10 y la tarde hasta las 15 (hora de Bolivia).
            hour = datetime.now(pytz.timezone(TZ)).hour
            for slot, limit_hour in (("manana", 10), ("tarde", 15)):
                if hour < limit_hour:
                    today_slots.append({"fecha": today.isoformat(), "franja": slot, "hoy": True})
        if after:
            cupos = [c for c in cupos if c["fecha"] > after.isoformat()]
        exclude = exclude or self.env["sale.order"]
        capacity = max(self._int("trabajos_por_tecnico_franja"), 1)
        start = self._today() + timedelta(days=max(self._int("dias_minimos"), 0))
        best = None
        for tech in techs:
            repairs, tasks, booked = self._technician_load(tech, start)
            for o in exclude:
                if o.mirabilenet_install_user_id == tech and o.mirabilenet_install_date:
                    booked[(o.mirabilenet_install_date, o.mirabilenet_install_slot)] -= 1
            before = repairs + tasks
            pick = None
            free_today = not before and not any(v > 0 for (d, _s), v in booked.items() if d == today)
            for c in (today_slots if free_today else []) + cupos:
                day = datetime.strptime(c["fecha"], "%Y-%m-%d").date()
                room = capacity - max(booked.get((day, c["franja"]), 0), 0)
                used = min(max(room, 0), before)
                before -= used
                room -= used
                if room <= 0:
                    continue
                if preferred_day and (day, c["franja"] == "tarde") < (
                        preferred_day, preferred_slot == "tarde"):
                    continue
                pick = (day, c["franja"])
                break
            if not pick:
                continue
            load = repairs + tasks + sum(booked.values())
            key = (pick[0], pick[1] == "tarde", load)
            if best is None or key < best[0]:
                best = (key, tech, pick, {"reparaciones": repairs, "tareas": tasks,
                                          "instalaciones": sum(max(v, 0) for v in booked.values())})
        if not best:
            return None
        _key, tech, (day, slot), load = best
        return {"tecnico": tech, "fecha": day, "franja": slot, "texto": self.label(day, slot),
                "carga": load,
                "movida": bool(preferred_day and (day, slot) != (preferred_day, preferred_slot))}
