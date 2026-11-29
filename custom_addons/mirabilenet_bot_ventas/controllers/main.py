from odoo import http

from odoo.addons.mirabilenet_whatsapp.controllers.n8n_api import (
    CONV, MirabilenetN8nApiController)


def _route(path, methods):
    return http.route(path, type="http", auth="public", methods=methods, csrf=False,
                      save_session=False)


class MirabilenetBotVentasApi(MirabilenetN8nApiController):
    """Cierre de ventas por el bot: mismo token y mismas reglas que el resto de la API."""

    @_route(CONV + "/install-slots", ["GET"])
    def conversation_install_slots(self, pk, **_kw):
        return self._call("conversation_install_slots", pk, query=True)

    @_route(CONV + "/signup", ["POST"])
    def conversation_signup(self, pk, **_kw):
        return self._call("conversation_signup", pk, body=True)

    @_route(CONV + "/quotation-accept", ["POST"])
    def conversation_quotation_accept(self, pk, **_kw):
        return self._call("conversation_quotation_accept", pk, body=True)

    @_route(CONV + "/customer-lookup", ["POST"])
    def conversation_customer_lookup(self, pk, **_kw):
        return self._call("conversation_customer_lookup", pk, body=True)

    @_route(CONV + "/monthly", ["GET"])
    def conversation_monthly(self, pk, **_kw):
        return self._call("conversation_monthly", pk, query=True)

    @_route(CONV + "/monthly-payment", ["POST"])
    def conversation_monthly_payment(self, pk, **_kw):
        return self._call("conversation_monthly_payment", pk, body=True)
