"""Precarga en los flujos 15 y 17 los datos que el agente casi siempre consulta, para que
Gemini responda en una sola llamada. Mantiene las herramientas (por si hacen falta) y suma
los datos precargados al verificador, para que no marque como «sin respaldo» lo que sí salió
de Odoo. Idempotente: si los nodos ya existen, no los duplica.

Uso: python3 optimizar.py <exportado.json> <salida.json>
"""
import copy
import json
import sys
import uuid

PRECARGA = {
    # id del flujo: (nombre del agente, [(nombre del nodo, ruta), ...])
    "Vnt17PrspctMrblN": ("Agente de ventas", [("Precargar planes y cobertura", "sales")]),
    "Kge2vCbS05k6Tpd5": ("Agente de soporte", [("Precargar avisos pendientes", "charges"),
                                               ("Precargar plan y contrato", "service")]),
}
MARCA = "Datos ya consultados al sistema"


def main(src, out):
    flow = json.load(open(src, encoding="utf-8"))
    agent_name, extras = PRECARGA[flow["id"]]
    nodes = {n["name"]: n for n in flow["nodes"]}
    base = nodes["Leer historial"]
    conns = flow["connections"]

    # 1. Nodos de precarga en cadena: Leer historial -> precarga... -> ¿Hay IA disponible?
    after = conns["Leer historial"]["main"][0]
    prev = "Leer historial"
    x, y = base["position"]
    for i, (name, path) in enumerate(extras, 1):
        if name not in nodes:
            node = copy.deepcopy(base)
            node.update(id=str(uuid.uuid4()), name=name, position=[x + 200 * i, y + 160])
            params = node["parameters"]
            params["url"] = ("=http://api:8000/api/v1/messaging/n8n/conversations/"
                             "{{ $('Al ser llamado').first().json.conversacion_id }}/" + path)
            params.pop("sendQuery", None)
            params.pop("queryParameters", None)
            # Si Odoo responde error (p. ej. 409: no es cliente), se sigue sin esos datos.
            node["onError"] = "continueRegularOutput"
            node["alwaysOutputData"] = True
            flow["nodes"].append(node)
            nodes[name] = node
        conns[prev] = {"main": [[{"node": name, "type": "main", "index": 0}]]}
        prev = name
    conns[prev] = {"main": [after]}

    # 2. El agente recibe los datos en el mensaje y la regla de no volver a consultarlos.
    agent = nodes[agent_name]["parameters"]
    text = agent["text"]
    if MARCA not in text:
        bloques = "\n".join(
            "- %s: {{ JSON.stringify($('%s').first().json) }}" % (path, name)
            for name, path in extras)
        agent["text"] = (text + "\n\n" + MARCA + " para esta conversación (vienen de Odoo "
                         "recién, valen igual que una herramienta; si un dato está aquí, "
                         "respóndelo sin volver a consultarlo):\n" + bloques)
        opts = agent.setdefault("options", {})
        sm = opts.get("systemMessage", "")
        opts["systemMessage"] = sm + (
            "\n\nRapidez: con el mensaje vienen los datos ya consultados al sistema. Úsalos "
            "directamente y responde en una sola vez; llama a una herramienta solo si el dato "
            "que necesitas no está ahí o vino vacío o con error.")

    # 3. El verificador también acepta lo precargado como respaldo.
    ver = nodes["Verificar datos de la respuesta"]["parameters"]
    code = ver["jsCode"]
    if "precargados" not in code:
        names = ", ".join("'%s'" % n for n, _ in extras)
        code = code.replace(
            "const consultado = pasos.length > 0;",
            "// Datos precargados antes del agente: cuentan como consulta y como respaldo.\n"
            "const precargados = [%s].map((n) => { try { return $(n).first().json; } "
            "catch (e) { return null; } }).filter((j) => j && !j.error && "
            "Object.keys(j).length);\n"
            "const consultado = pasos.length > 0 || precargados.length > 0;" % names)
        code = code.replace(
            "  JSON.stringify(pasos.map((p) => p.observation ?? '')),",
            "  JSON.stringify(pasos.map((p) => p.observation ?? '')),\n"
            "  JSON.stringify(precargados),", 1)
        assert "precargados.length" in code and "JSON.stringify(precargados)" in code
        ver["jsCode"] = code

    json.dump(flow, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(flow["name"], "->", out, "| nodos:", len(flow["nodes"]))


if __name__ == "__main__":
    main(*sys.argv[1:3])
