import { Component, markup, onMounted, onWillStart, onWillUnmount, useRef, useState } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardActionServiceProps } from "@web/webclient/actions/action_service";

const MODEL = "mirabilenet.conversation";
const POLL_MS = 1500;

/** Simulador con aspecto de WhatsApp: escribe como el contacto y muestra lo que responde el
 *  asistente (por n8n, como en producción). Nada sale a Meta. */
export class MirabilenetSimulator extends Component {
    static template = "mirabilenet_whatsapp.Simulator";
    static props = { ...standardActionServiceProps };

    setup() {
        this.orm = useService("orm");
        this.notification = useService("notification");
        this.dialog = useService("dialog");
        this.list = useRef("list");
        this.input = useRef("input");
        this.fileInput = useRef("file");
        this.state = useState({
            contact: "", region: false, regions: [], clients: [], messages: [], text: "",
            waiting: false, sending: false, convState: "bot", client: false, regionName: "",
            showLocation: false, lat: "-17.2502", lng: "-63.8835",
        });
        onWillStart(async () => {
            const o = await this.orm.call(MODEL, "sim_options", []);
            this.state.contact = localStorage.getItem("mirabilenet_sim_contact") || o.contacto_por_defecto;
            this.state.regions = o.regiones;
            this.state.region = Number(localStorage.getItem("mirabilenet_sim_region")) || o.region_usuario;
            this.state.clients = o.clientes;
            await this.load(true);
        });
        onMounted(() => {
            this.timer = setInterval(() => this.load(false), POLL_MS);
            this.scroll();
        });
        onWillUnmount(() => clearInterval(this.timer));
    }

    get lastId() {
        const m = this.state.messages;
        return m.length ? m[m.length - 1].id : 0;
    }

    async load(full) {
        if (this.loading) return;
        this.loading = true;
        try {
            const r = await this.orm.call(MODEL, "sim_load", [this.state.contact, full ? 0 : this.lastId]);
            const before = this.state.messages.length;
            if (full) {
                this.state.messages = r.mensajes;
            } else {
                // Los ya mostrados pueden cambiar de estado (enviado/fallido): se refrescan.
                const known = new Set(this.state.messages.map((m) => m.id));
                for (const m of r.mensajes) if (!known.has(m.id)) this.state.messages.push(m);
            }
            this.state.convState = r.estado;
            this.state.client = r.cliente;
            this.state.regionName = r.region || "";
            const last = this.state.messages[this.state.messages.length - 1];
            this.state.waiting = Boolean(last && last.de === "contacto" && r.estado === "bot");
            if (this.state.messages.length !== before) this.scroll();
        } finally {
            this.loading = false;
        }
    }

    scroll() {
        requestAnimationFrame(() => {
            const el = this.list.el;
            if (el) el.scrollTop = el.scrollHeight;
        });
    }

    async changeContact(ev) {
        this.state.contact = ev.target.value.trim();
        localStorage.setItem("mirabilenet_sim_contact", this.state.contact);
        this.state.messages = [];
        await this.load(true);
    }

    pickClient(ev) {
        if (!ev.target.value) return;
        this.changeContact({ target: { value: ev.target.value } });
        ev.target.value = "";
    }

    changeRegion(ev) {
        this.state.region = Number(ev.target.value) || false;
        localStorage.setItem("mirabilenet_sim_region", String(this.state.region || ""));
    }

    onKeydown(ev) {
        if (ev.key === "Enter" && !ev.shiftKey) {
            ev.preventDefault();
            this.send();
        }
    }

    async send(location = null) {
        const text = this.state.text.trim();
        if (!location && !text) return;
        this.state.sending = true;
        try {
            await this.orm.call(MODEL, "sim_send", [this.state.contact], {
                text: location ? null : text, region_id: this.state.region, location,
            });
            if (!location) this.state.text = "";
            this.state.showLocation = false;
            await this.load(false);
            this.state.waiting = true;
            this.scroll();
        } catch (e) {
            this.notification.add(e.data?.message || String(e.message || e), { type: "danger" });
        } finally {
            this.state.sending = false;
            this.input.el?.focus();
        }
    }

    pickImage() {
        this.fileInput.el?.click();
    }

    async onImage(ev) {
        const file = ev.target.files?.[0];
        ev.target.value = "";
        if (!file) return;
        const b64 = await new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = () => resolve(String(reader.result).split(",")[1]);
            reader.onerror = reject;
            reader.readAsDataURL(file);
        });
        this.state.sending = true;
        try {
            await this.orm.call(MODEL, "sim_send", [this.state.contact], {
                text: this.state.text.trim() || null, region_id: this.state.region,
                image: { b64, nombre: file.name },
            });
            this.state.text = "";
            await this.load(false);
            this.state.waiting = true;
        } catch (e) {
            this.notification.add(e.data?.message || String(e.message || e), { type: "danger" });
        } finally {
            this.state.sending = false;
        }
    }

    sendLocation() {
        this.send({ latitud: this.state.lat, longitud: this.state.lng });
    }

    async reset() {
        if (!window.confirm(_t("¿Borrar este chat de prueba y lo que el asistente creó en él (cotizaciones, altas, consultas)?"))) return;
        const r = await this.orm.call(MODEL, "sim_reset", [this.state.contact]);
        const b = r.borrados || {};
        const parts = Object.entries(b).filter(([, n]) => n).map(([k, n]) => `${n} ${k}`);
        this.notification.add(_t("Chat reiniciado") + (parts.length ? ": " + parts.join(", ") : ""), { type: "success" });
        this.state.messages = [];
        await this.load(true);
    }

    format(text) {
        // Negritas *así*, cursivas _así_ y saltos de línea, como en WhatsApp (texto escapado).
        const esc = (text || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
        return markup(esc.replace(/\*([^*\n]+)\*/g, "<b>$1</b>").replace(/(^|\s)_([^_\n]+)_/g, "$1<i>$2</i>")
            .replace(/(https?:\/\/[^\s<]+)/g, '<a href="$1" target="_blank" rel="noopener">$1</a>')
            .replace(/\n/g, "<br/>"));
    }

    mapUrl(m) {
        return `https://maps.google.com/?q=${m.ubicacion.latitud},${m.ubicacion.longitud}`;
    }
}

registry.category("actions").add("mirabilenet_whatsapp.simulador", MirabilenetSimulator);
