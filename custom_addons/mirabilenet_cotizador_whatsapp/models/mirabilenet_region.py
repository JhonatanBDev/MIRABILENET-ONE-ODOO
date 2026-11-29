from odoo import fields, models


class MirabilenetRegion(models.Model):
    _inherit = "mirabilenet.region"

    mirabilenet_cot_city_id = fields.Many2one(
        "mirabilenet.cot.city", string="Ciudad para cotizar",
        help="Con el stock de qué ciudad de DigiCorp cotiza el bot a los contactos de esta "
             "región (por ejemplo, Yapacaní cotiza con Santa Cruz). Vacío: la ciudad que diga "
             "el cliente o la ciudad base.")
