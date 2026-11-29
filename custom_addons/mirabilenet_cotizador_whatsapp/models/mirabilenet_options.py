"""Opciones de cotización para el bot: de la más barata a la más cara, con pros y contras.

El bot no cotiza directo lo más caro: primero muestra al menos tres opciones de equipos (y,
en cámaras, al menos tres discos) con su precio real, armadas por el motor con stock de la
ciudad, y el cliente elige. Los pros y contras salen de aquí, no los inventa la IA."""
import copy
import re
import unicodedata

from odoo import api, models
from odoo.exceptions import UserError

from odoo.addons.mirabilenet_cotizador.cotizador import desde_texto, selector
from odoo.addons.mirabilenet_whatsapp.whatsapp import content

CAMERA_OPTIONS = [
    ("analogica_economica", "Económica (analógica HD)", "analogica", "economica", 2, {
        "pros": ["Lo más barato", "Buena imagen de día", "Se ve desde el celular con la app"],
        "contras": ["Menos nitidez (2 MP)", "De noche suele verse en blanco y negro",
                    "Menos funciones inteligentes"]}),
    ("ip_economica", "Intermedia (IP 2 MP)", "ip", "economica", 2, {
        "pros": ["Imagen digital más nítida que la analógica",
                 "Un solo cable por cámara (datos y corriente)", "App en el celular"],
        "contras": ["Cuesta más que la analógica", "Menos detalle que las de 4 MP o más"]}),
    ("ip_estandar", "Mejor imagen (IP 4 MP o más)", "ip", "estandar", 4, {
        "pros": ["Mucho más detalle: se distinguen rostros", "Mejor de noche",
                 "Marcas reconocidas con repuesto local"],
        "contras": ["Es la opción más cara", "Ocupa más disco para los mismos días"]}),
]
PRODUCT_OPTIONS = [
    ("economica", "Económica", {"pros": ["El menor precio", "Cumple la función básica"],
                                "contras": ["Marcas más sencillas", "Menos funciones extra"]}),
    ("estandar", "Recomendada", {"pros": ["Mejor relación precio/calidad",
                                          "Marcas reconocidas con repuesto local"],
                                 "contras": ["Cuesta algo más que la económica"]}),
    ("premium", "Premium", {"pros": ["Lo más completo y robusto que hay en stock",
                                     "Más funciones (app, capacidad, materiales)"],
                            "contras": ["Es la opción más cara"]}),
]
DISK_PROS = {
    True: {"pros": ["El más económico por cada día de grabación"],
           "contras": ["Menos garantía que un disco de videovigilancia"]},
    False: {"pros": ["Disco de videovigilancia, hecho para grabar las 24 horas",
                     "Más garantía"],
            "contras": ["Cuesta más"]},
}


def _short(line):
    return "%g × %s" % (line.cantidad, line.descripcion.split(" — ")[0].split("*")[0].strip()[:60])


def _plain(text):
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()


def option_code(text, product_kit=False):
    """El código de la opción a partir de lo que escribió el bot: el código o el nombre
    («intermedia», «la económica», «mejor imagen», «recomendada», «premium»)."""
    t = _plain(text)
    codes = [o[0] for o in PRODUCT_OPTIONS] if product_kit else [o[0] for o in CAMERA_OPTIONS]
    if t in codes:
        return t
    if product_kit:
        return ("premium" if re.search(r"premium|complet|mejor|cara", t) else
                "estandar" if re.search(r"recomend|estandar|intermed|media", t) else
                "economica" if re.search(r"econom|barat", t) else None)
    return ("ip_estandar" if re.search(r"mejor|4 ?mp|estandar|cara|alta", t) else
            "ip_economica" if re.search(r"intermed|ip|2 ?mp|media", t) else
            "analogica_economica" if re.search(r"econom|analog|barat", t) else None)


class MirabilenetN8nApiOptions(models.AbstractModel):
    _inherit = "mirabilenet.n8n.api"

    @api.model
    def _opt_disk_sku(self, text, city):
        """El código del disco: el código mismo o «1 tera reacondicionado», «2tb nuevo»."""
        t = _plain(text)
        if not t:
            return None
        Product = self.env["product.template"].sudo()
        if Product.search_count([("mirabilenet_cot_sku", "=", text.strip())]):
            return text.strip()
        m = re.search(r"(\d+(?:[.,]\d+)?)\s*(tb|tera|teras|gb|giga)", t)
        if not m:
            return None
        value = float(m.group(1).replace(",", "."))
        cap = value / 1000 if m.group(2).startswith("g") else value
        pull = bool(re.search(r"reacond|pull|usad|recuper", t)) if re.search(
            r"reacond|pull|usad|recuper|nuev", t) else None
        from odoo.addons.mirabilenet_cotizador.models.mirabilenet_cot_engine import _Catalogo
        cands = [c for c in selector.candidatos(_Catalogo(self.env), selector.CATS_DISCO,
                                                r"DISCO|HDD", city,
                                                excluir=r"SSD|EXTERNO|PORTATIL|NAS|SERVIDOR")
                 if (c.stock or 0) >= 1 and abs((selector.capacidad_tb(c) or 0) - cap) < 0.01
                 and (pull is None or selector.es_pull(c) == pull)]
        return min(cands, key=lambda c: c.costo).p.sku if cands else None

    @api.model
    def _opt_camera_definition(self, text, option_code):
        """La definición del kit de cámaras para el pedido escrito y la opción elegida."""
        req = desde_texto.requisitos_desde_texto(text)
        option = next((o for o in CAMERA_OPTIONS if o[0] == option_code), None)
        if option:
            req.update(tecnologia=option[2], gama=option[3],
                       resolucion_min=max(req.get("resolucion_min") or 2, option[4]))
            req["dudas"] = [d for d in req.get("dudas") or [] if "económico" not in d]
        Engine = self.env["mirabilenet.cot.engine"].sudo()
        return desde_texto.kit_desde_requisitos(req, Engine._kits()), req

    @api.model
    def _opt_summary(self, quote):
        equipos = [_short(l) for l in quote.lineas if l.grupo == "equipos"]
        return {"total": round(float(quote.total), 2), "con_factura": bool(quote.facturar),
                "equipos": equipos[:8]}

    @api.model
    def _opt_disks(self, city, quote, days):
        """Hasta 5 discos con stock, del más barato al más caro, con los días que graban."""
        Engine = self.env["mirabilenet.cot.engine"].sudo()
        from odoo.addons.mirabilenet_cotizador.models.mirabilenet_cot_engine import _Catalogo
        cat = _Catalogo(self.env)
        calc = quote.almacenamiento
        per_day = (calc.tb_requeridos / max(calc.dias or days or 15, 1)) if calc and calc.tb_requeridos else None
        nvr = next((l for l in quote.lineas if l.grupo == "equipos" and "GRABADOR" in l.descripcion.upper()), None)
        best = {}
        for c in selector.candidatos(cat, selector.CATS_DISCO, r"DISCO|HDD", city,
                                     excluir=r"SSD|EXTERNO|PORTATIL|NAS|SERVIDOR"):
            cap = selector.capacidad_tb(c)
            if not cap or (c.stock or 0) < 1 or cap > 8:
                continue
            key = (cap, selector.es_pull(c))
            if key not in best or c.costo < best[key].costo:
                best[key] = c
        rows = []
        for (cap, pull), c in sorted(best.items(), key=lambda kv: kv[1].costo):
            product = c.p.record
            brand = (c.p.marca or "").title()
            row = {"disco": c.p.sku,
                   "nombre": ("Disco duro %s %s%s" % (selector.etq_tb(cap), brand,
                                                      "" if pull else " de videovigilancia")).strip(),
                   "capacidad": selector.etq_tb(cap), "_pull": pull,
                   "precio": round(product.mirabilenet_cot_price, 2),
                   "precio_con_factura": round(product.mirabilenet_cot_price_invoiced, 2),
                   "dias_aprox_de_grabacion": int(cap / per_day) if per_day else None,
                   "garantia_dias": product.mirabilenet_cot_warranty_days or None}
            row.update(DISK_PROS[pull])
            rows.append(row)
        # El más barato de cada capacidad, de 500 GB hacia arriba (para ofrecer más días).
        picked, caps = [], set()
        for row in rows:
            if row["capacidad"] not in caps:
                caps.add(row["capacidad"])
                picked.append(row)
        picked.sort(key=lambda r: r["precio"])
        for row in picked:
            row.pop("_pull", None)
        return picked[:5]

    @api.model
    def conversation_quotation_options(self, pk, params):
        conversation = self._conversation(pk)
        if not conversation:
            return 404, {"detail": "Conversacion inexistente."}
        params = params or {}
        city = self._cot_city(params.get("ciudad"), conversation)
        Engine = self.env["mirabilenet.cot.engine"].sudo()
        text = content.clean_text(params.get("pedido"), 600)
        kit_code = content.clean_text(params.get("kit"), 60)

        def number(key):
            try:
                value = float(str(params.get(key) or "").replace(",", "."))
            except ValueError:
                return None
            return value if 0 < value <= 2000 else None
        options = []
        kit = self.env["mirabilenet.cot.kit"].sudo().search(
            [("code", "=", kit_code), ("offer_bot", "=", True)], limit=1) if kit_code else None
        if kit and kit.kind == "productos":
            for code, label, proscons in PRODUCT_OPTIONS:
                definition = dict(copy.deepcopy(kit.definition), gama_kit=code)
                quote = Engine.preview_kit(definition, city.name, meters=number("metros"),
                                           units=number("unidades"))
                options.append(dict({"opcion": code, "nombre": label}, **self._opt_summary(quote),
                                    **proscons))
            disks = []
        else:
            if not text and kit:
                text = "%s cámaras" % kit.cameras
            if not text:
                return 400, {"codigo": "falta_pedido",
                             "detail": "Indique el pedido de cámaras (por ejemplo «4 cámaras, 2 "
                                       "afuera») o el código de un kit."}
            try:
                quotes = []
                for code, label, *_rest, proscons in CAMERA_OPTIONS:
                    definition, req = self._opt_camera_definition(text, code)
                    quote = Engine.preview_kit(definition, city.name, meters=req.get("metros"))
                    quotes.append(quote)
                    options.append(dict({"opcion": code, "nombre": label},
                                        **self._opt_summary(quote), **proscons))
            except (desde_texto.PedidoError, ValueError, UserError) as exc:
                return 400, {"codigo": "pedido_incompleto", "detail": str(exc)[:300]}
            disks = self._opt_disks(city.name, quotes[1], 15)
        # Se descartan opciones repetidas (mismo total) o vacías, y se ordenan por precio.
        seen, clean = set(), []
        for o in sorted(options, key=lambda o: o["total"]):
            if o["equipos"] and o["total"] not in seen:
                seen.add(o["total"])
                clean.append(o)
        return 200, {"ciudad": city.name, "moneda": self._cot_currency(), "opciones": clean,
                     "discos": disks,
                     "nota": "Precios de la cotización completa (equipos, materiales, mano de obra "
                             "y viáticos) con disco de 500 GB. Después de mandar la cotización se "
                             "puede ofrecer un disco de más capacidad de la lista; "
                             "sus días de grabación están calculados para la opción intermedia "
                             "(con cámaras de más megapíxeles graba menos días)."}
