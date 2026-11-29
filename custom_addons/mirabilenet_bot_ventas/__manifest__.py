{
    "name": "MIRABILENET: Cierre de ventas por el bot",
    "version": "19.0.1.4.0",
    "summary": "El bot de WhatsApp cierra ventas solo: alta de internet con agenda de "
               "instalación, aceptación de cotizaciones y anticipo por QR",
    "description": "Herramientas para los flujos de n8n (17 Ventas y 15 Soporte): cupos de "
                   "instalación según la lista de espera, alta del cliente y su servicio "
                   "pendiente de instalación, aceptación de una cotización con anticipo por QR "
                   "y comprobante del anticipo. Detalle en readme/.",
    "category": "MIRABILENET",
    "author": "MIRABILENET",
    "license": "AGPL-3",
    "depends": ["mirabilenet_cotizador_whatsapp", "mirabilenet_isp", "mirabilenet_web", "crm",
                "mirabilenet_personal", "project"],
    "data": [
        "security/ir.model.access.csv",
        "data/mirabilenet_bot_ventas_data.xml",
        "data/mirabilenet_bot_anticipo_data.xml",
        "data/mirabilenet_bot_mensualidad_data.xml",
        "views/mirabilenet_bot_ventas_views.xml",
        "views/mirabilenet_bot_mensualidad_views.xml",
    ],
    "installable": True,
    "application": False,
}
