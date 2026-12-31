/* Solar Orchestrator custom sidebar panel v0.3.0 (single-mount DOM + rAF surgical patch) */
class SolarOrchestratorPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._snapshot = null;
    this._selectedEntryId = null;
    this._entryEpoch = 0;
    this._scan = null;
    this._tab = window.location.hash === "#config" ? "config" : "status";
    this._draft = {};
    this._dirty = false;
    this._rafPending = false;
    this._rafId = null;
    this._mounted = false;
    this._timer = null;
    this._toastTimer = null;
    this._inFlightSnapshot = false;
    this._inFlightBlackbox = false;
    this._bbFilterEquip = "";
    this._bbFilterType = "";
    this._bbOpen = false;
    this._advOpen = false;
    this._alertsOpen = false;
    this._onHashChange = () => {
      const nextTab = window.location.hash === "#config" ? "config" : "status";
      if (nextTab !== this._tab) {
        this._tab = nextTab;
        this._schedulePatch();
      }
    };
    this._onVisibilityChange = () => {
      if (!document.hidden && this.isConnected) {
        this._fetchSnapshot();
      }
    };
  }

  connectedCallback() {
    if (!this._mounted) {
      this._mountOnce();
      this._mounted = true;
    }
    window.addEventListener("hashchange", this._onHashChange);
    document.addEventListener("visibilitychange", this._onVisibilityChange);
    if (this._timer) {
      window.clearInterval(this._timer);
    }
    this._fetchSnapshot();
    this._timer = window.setInterval(() => {
      if (!document.hidden) this._fetchSnapshot();
    }, 5000);
  }

  disconnectedCallback() {
    window.removeEventListener("hashchange", this._onHashChange);
    document.removeEventListener("visibilitychange", this._onVisibilityChange);
    if (this._timer) {
      window.clearInterval(this._timer);
      this._timer = null;
    }
    if (this._rafId !== null) {
      window.cancelAnimationFrame(this._rafId);
      this._rafId = null;
      this._rafPending = false;
    }
    if (this._toastTimer) {
      window.clearTimeout(this._toastTimer);
      this._toastTimer = null;
    }
  }

  set hass(value) {
    const first = !this._hass;
    const prevAdmin = this._hass?.user?.is_admin;
    this._hass = value;
    if (first && this.isConnected) {
      this._fetchSnapshot();
    } else if (prevAdmin !== value?.user?.is_admin && this._snapshot) {
      this._schedulePatch();
    }
  }

  _esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  _isAdmin() {
    return this._hass?.user?.is_admin === true;
  }

  _isEn() {
    return String(this._hass?.language || "").toLowerCase().startsWith("en");
  }

  _selectEntry(nextEntryId) {
    if (!nextEntryId || nextEntryId === this._selectedEntryId) return;
    this._entryEpoch += 1;
    this._selectedEntryId = nextEntryId;
    this._draft = {};
    this._dirty = false;
    this._scan = null;
    this._snapshot = null;
    this._inFlightSnapshot = false;
    this._inFlightBlackbox = false;
    const q = (id) => this.shadowRoot?.getElementById(id);
    if (q("dirty-bar")) q("dirty-bar").hidden = true;
    if (q("scan-results")) {
      q("scan-results").textContent = "Pulsa Escanear para comprobar tus entidades en vivo.";
    }
    if (q("bb-list")) q("bb-list").innerHTML = "";
    if (q("st-headline")) q("st-headline").textContent = "Cargando...";
    this._fetchSnapshot(true);
    if (this._bbOpen) this._refreshBlackbox();
  }

  _formatError(err) {
    const code = err?.code || "";
    const msg = err?.message || String(err || "Error desconocido");
    if (code === "unauthorized" || /unauthorized/i.test(msg)) {
      return "Permisos insuficientes: se requiere usuario administrador.";
    }
    return msg;
  }

  _fmtW(val) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
    const n = Number(val);
    if (Math.abs(n) >= 1000) return `${(n / 1000).toFixed(2)} kW`;
    return `${Math.round(n)} W`;
  }

  _fmtFresh(age) {
    if (age === null || age === undefined) return "sin dato";
    if (age > 60) return `obsoleto (${age}s)`;
    return `hace ${age}s`;
  }

  async _fetchSnapshot(force = false) {
    if (!this._hass || (this._inFlightSnapshot && !force)) return;
    const epoch = this._entryEpoch;
    const reqEntryId = this._selectedEntryId;
    this._inFlightSnapshot = true;
    try {
      const msg = { type: "hass_solar_orchestrator/snapshot" };
      if (reqEntryId) msg.entry_id = reqEntryId;
      const res = await this._hass.callWS(msg);
      if (epoch !== this._entryEpoch) return;
      if (reqEntryId && res?.entry_id && res.entry_id !== reqEntryId) return;
      this._snapshot = res;
      if (this._snapshot?.entry_id) {
        this._selectedEntryId = this._snapshot.entry_id;
      }
      this._schedulePatch();
    } catch (err) {
      if (epoch !== this._entryEpoch) return;
      const msg = this._formatError(err);
      if (!this._snapshot) {
        const hl = this.shadowRoot?.getElementById("st-headline");
        if (hl) hl.textContent = `Error conectando: ${msg}`;
      }
      this._showToast(`Error leyendo estado: ${msg}`);
    } finally {
      if (epoch === this._entryEpoch) {
        this._inFlightSnapshot = false;
      }
    }
  }

  async _callService(service, data) {
    if (!this._hass) return false;
    if (!this._isAdmin()) {
      this._showToast("Permisos insuficientes: solo un administrador puede ejecutar esta acción.");
      return false;
    }
    const epoch = this._entryEpoch;
    const entryId = this._selectedEntryId || this._snapshot?.entry_id;
    if (this._selectedEntryId && this._snapshot?.entry_id && this._snapshot.entry_id !== this._selectedEntryId) {
      this._showToast("Cambiando de instancia, espera un momento.");
      return false;
    }
    try {
      const payload = { ...(data || {}) };
      if (entryId && payload.config_entry_id === undefined) {
        payload.config_entry_id = entryId;
      }
      await this._hass.callService("hass_solar_orchestrator", service, payload);
      if (epoch === this._entryEpoch) {
        await this._fetchSnapshot(true);
      }
      return true;
    } catch (err) {
      this._showToast(`Error en ${service}: ${this._formatError(err)}`);
      return false;
    }
  }

  _showToast(msg) {
    const el = this.shadowRoot.getElementById("so-toast");
    if (!el) return;
    if (this._toastTimer) {
      window.clearTimeout(this._toastTimer);
      this._toastTimer = null;
    }
    el.textContent = msg;
    el.style.display = msg ? "block" : "none";
    if (msg) {
      this._toastTimer = window.setTimeout(() => {
        if (el) el.style.display = "none";
        this._toastTimer = null;
      }, 4500);
    }
  }

  _mountOnce() {
    this.shadowRoot.innerHTML = `
      <style>
        :host {
          display: block; min-height: 100vh;
          background: var(--primary-background-color, #111);
          color: var(--primary-text-color, #eee);
          font-family: var(--paper-font-body1_-_font-family, Roboto, sans-serif);
        }
        * { box-sizing: border-box; }
        .header {
          position: sticky; top: 0; z-index: 20;
          background: var(--app-header-background-color, var(--card-background-color, #1c1c1c));
          border-bottom: 1px solid var(--divider-color, #333);
          padding: 10px 16px; display: flex; flex-wrap: wrap; align-items: center;
          gap: 10px; justify-content: space-between;
        }
        .brand { display: flex; align-items: center; gap: 8px; font-weight: 600; font-size: 17px; }
        .pill {
          display: inline-flex; align-items: center; gap: 5px;
          padding: 3px 9px; border-radius: 14px; font-size: 12px; font-weight: 600;
          background: rgba(128,128,128,0.18);
        }
        .pill.optimal { background: rgba(76,175,80,0.2); color: #66bb6a; }
        .pill.warning { background: rgba(255,152,0,0.22); color: #ffa726; }
        .pill.critical { background: rgba(244,67,54,0.22); color: #ef5350; }
        .pill.shadow { background: rgba(33,150,243,0.2); color: #42a5f5; }
        .pill.manual { background: rgba(156,39,176,0.22); color: #ba68c8; }
        .tabs { display: flex; gap: 6px; }
        .tab-btn {
          border: 1px solid var(--divider-color, #444);
          background: transparent; color: inherit; padding: 7px 12px;
          border-radius: 8px; cursor: pointer; font-weight: 500;
        }
        .tab-btn.active { background: #f59e0b; color: #0f172a; border-color: transparent; font-weight: 700; }
        .shadow-banner {
          background: rgba(33,150,243,0.15); border-bottom: 1px solid rgba(33,150,243,0.35);
          padding: 8px 16px; font-size: 13px; display: flex; justify-content: space-between; flex-wrap: wrap; gap: 8px;
        }
        .wrap { max-width: 1360px; margin: 0 auto; padding: 14px; }
        .grid { display: grid; grid-template-columns: repeat(12, 1fr); gap: 14px; }
        .card {
          background: linear-gradient(180deg, rgba(19,30,54,0.95) 0%, rgba(14,22,40,0.95) 100%);
          border: 1px solid rgba(56,189,248,0.16); border-radius: 14px; padding: 16px;
          box-shadow: 0 8px 24px rgba(0,0,0,0.28);
        }
        .c12 { grid-column: span 12; }
        .c8 { grid-column: span 8; }
        .c7 { grid-column: span 7; }
        .c6 { grid-column: span 6; }
        .c5 { grid-column: span 5; }
        .c4 { grid-column: span 4; }
        @media (max-width: 960px) { .c8, .c7, .c6, .c5, .c4 { grid-column: span 12; } }
        h3 { margin: 0 0 10px 0; font-size: 15px; font-weight: 600; display: flex; align-items: center; gap: 8px; }
        .muted { color: var(--secondary-text-color, #94a3b8); font-size: 12px; }
        .big { font-size: 19px; font-weight: 700; }
        .row { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
        .btn {
          border: 1px solid rgba(148,163,184,0.28);
          background: rgba(30,41,59,0.75); color: inherit;
          padding: 7px 12px; border-radius: 9px; cursor: pointer; font-size: 13px; font-weight: 500;
        }
        .btn:hover:not(:disabled) { background: rgba(51,65,85,0.9); }
        .btn.primary { background: var(--primary-color, #03a9f4); color: #fff; border-color: transparent; }
        .btn.amber { background: linear-gradient(180deg, #fbbf24 0%, #f59e0b 100%); color: #0f172a; border-color: transparent; font-weight: 700; }
        .btn.danger { background: rgba(244,67,54,0.2); color: #ef5350; border-color: rgba(244,67,54,0.4); }
        .btn:disabled { opacity: 0.45; cursor: not-allowed; }
        .cfg-hero { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
        .cfg-hero-left { display: flex; align-items: center; gap: 12px; }
        .cfg-icon-box {
          width: 42px; height: 42px; border-radius: 11px; display: flex; align-items: center; justify-content: center;
          background: rgba(139,92,246,0.18); border: 1px solid rgba(139,92,246,0.4); font-size: 20px;
        }
        .cfg-title { font-size: 18px; font-weight: 700; margin: 0; }
        .cfg-stack { display: flex; flex-direction: column; gap: 14px; }
        .load-card-row {
          padding: 11px 13px; border-radius: 11px; background: rgba(15,23,42,0.65);
          border: 1px solid rgba(148,163,184,0.14); margin-bottom: 9px;
          display: flex; justify-content: space-between; align-items: center; gap: 10px;
        }
        .load-card-left { display: flex; align-items: center; gap: 11px; min-width: 0; }
        .load-ico {
          width: 34px; height: 34px; border-radius: 9px; background: rgba(56,189,248,0.12);
          border: 1px solid rgba(56,189,248,0.25); display: flex; align-items: center; justify-content: center; font-size: 17px; flex-shrink: 0;
        }
        .load-sub { font-family: monospace; font-size: 11px; color: #94a3b8; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 240px; }
        .badge-mode {
          padding: 3px 10px; border-radius: 999px; font-size: 11px; font-weight: 700;
          background: rgba(245,158,11,0.2); color: #fbbf24; border: 1px solid rgba(245,158,11,0.45);
        }
        .badge-mode.active { background: rgba(34,197,94,0.2); color: #4ade80; border-color: rgba(34,197,94,0.45); }
        .sw-toggle {
          position: relative; width: 40px; height: 22px; border-radius: 999px;
          background: rgba(100,116,139,0.45); border: 1px solid rgba(148,163,184,0.3);
          cursor: pointer; padding: 0; transition: background 0.2s; flex-shrink: 0;
        }
        .sw-toggle.on { background: #22c55e; border-color: #16a34a; }
        .sw-toggle::after {
          content: ""; position: absolute; top: 2px; left: 2px; width: 16px; height: 16px;
          border-radius: 50%; background: #fff; transition: transform 0.2s;
        }
        .sw-toggle.on::after { transform: translateX(18px); }
        .sw-toggle:disabled { opacity: 0.4; cursor: not-allowed; }
        .mode-cards { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; margin-top: 8px; }
        .mode-card {
          padding: 12px; border-radius: 11px; background: rgba(15,23,42,0.65);
          border: 1px solid rgba(148,163,184,0.18); cursor: pointer; text-align: left; color: inherit;
          display: flex; flex-direction: column; gap: 6px; transition: border-color 0.2s, box-shadow 0.2s;
        }
        .mode-card.active {
          border-color: #22c55e; background: rgba(34,197,94,0.1);
          box-shadow: 0 0 0 1px rgba(34,197,94,0.35), 0 0 16px rgba(34,197,94,0.12);
        }
        .mode-card-hdr { display: flex; align-items: center; justify-content: space-between; font-weight: 700; font-size: 13.5px; }
        .mode-card.active .mode-card-hdr { color: #4ade80; }
        .ha-table { width: 100%; border-collapse: collapse; font-size: 12.5px; margin-top: 6px; }
        .ha-table th { text-align: left; color: #94a3b8; font-weight: 600; padding: 7px 8px; border-bottom: 1px solid rgba(148,163,184,0.18); font-size: 11.5px; }
        .ha-table td { padding: 7px 8px; border-bottom: 1px solid rgba(148,163,184,0.09); vertical-align: middle; }
        .ha-ent-id { font-family: monospace; font-size: 11.5px; color: #cbd5e1; max-width: 240px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .st-pill { display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; }
        .st-pill.ok { background: rgba(34,197,94,0.18); color: #4ade80; border: 1px solid rgba(34,197,94,0.4); }
        .st-pill.warn { background: rgba(245,158,11,0.18); color: #fbbf24; border: 1px solid rgba(245,158,11,0.4); }
        .st-pill.off { background: rgba(148,163,184,0.16); color: #cbd5e1; border: 1px solid rgba(148,163,184,0.3); }
        .tariff-split { display: grid; grid-template-columns: 1.15fr 1fr; gap: 12px; margin-top: 8px; }
        @media (max-width: 700px) { .tariff-split, .mode-cards { grid-template-columns: 1fr; } }
        .sub-box { padding: 12px; border-radius: 11px; background: rgba(15,23,42,0.55); border: 1px solid rgba(148,163,184,0.13); }
        .sub-box-title { font-size: 12.5px; font-weight: 700; color: #38bdf8; margin-bottom: 10px; display: flex; align-items: center; gap: 6px; }
        .field-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 8px; font-size: 12.5px; }
        .field-row:last-child { margin-bottom: 0; }
        .inp-unit { display: flex; align-items: center; gap: 6px; }
        .inp-unit input { width: 86px; text-align: right; font-weight: 600; }
        .tariff-summary {
          margin-top: 12px; padding: 9px 12px; border-radius: 9px;
          background: rgba(15,23,42,0.75); border: 1px solid rgba(56,189,248,0.18);
          font-size: 12px; display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
        }
        .comfort-form { display: flex; flex-direction: column; gap: 12px; margin-top: 8px; min-width: 0; }
        .cf-check { display: flex; align-items: center; gap: 8px; font-size: 13px; font-weight: 600; }
        .cf-row { display: grid; grid-template-columns: minmax(0, 1fr) 150px; gap: 10px; }
        @media (max-width: 600px) { .cf-row { grid-template-columns: 1fr; } }
        .cf-field { display: flex; flex-direction: column; gap: 6px; min-width: 0; font-size: 12.5px; }
        .cf-field label { font-weight: 600; }
        .cf-field input[type="text"], .cf-field input[type="number"] { width: 100%; min-width: 0; box-sizing: border-box; }
        .cf-field .btn { align-self: flex-start; }
        .limit-box { min-width: 0; flex-wrap: wrap; }
        .limits-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; margin-top: 8px; }
        @media (max-width: 600px) { .limits-grid { grid-template-columns: 1fr; } }
        .limit-box {
          padding: 12px; border-radius: 11px; background: rgba(15,23,42,0.6);
          border: 1px solid rgba(148,163,184,0.14); display: flex; align-items: center; justify-content: space-between; gap: 8px;
        }
        .limit-box label { font-size: 12.5px; font-weight: 600; display: flex; align-items: center; gap: 8px; }
        .adv-pill { padding: 2px 8px; border-radius: 6px; font-size: 11px; font-weight: 700; background: rgba(139,92,246,0.22); color: #c4b5fd; border: 1px solid rgba(139,92,246,0.4); }
        .icp-bar { width: 140px; height: 8px; border-radius: 4px; background: rgba(128,128,128,0.25); overflow: hidden; }
        .icp-fill { height: 100%; background: #22c55e; transition: width 0.3s; }
        .icp-fill.warn { background: #ffa726; }
        .icp-fill.crit { background: #ef5350; }
        .hero-status {
          position: relative; overflow: hidden;
          background:
            linear-gradient(90deg, rgba(11,18,35,0.92) 0%, rgba(16,25,48,0.72) 52%, rgba(16,25,48,0.25) 100%),
            url("/hass_solar_orchestrator_static/assets/hero-mountains.jpg") center 62% / cover no-repeat;
          border: 1px solid rgba(245,158,11,0.32);
        }
        .hero-sun-badge {
          width: 54px; height: 54px; border-radius: 50%; flex-shrink: 0;
          background: radial-gradient(circle, rgba(251,191,36,0.28) 0%, rgba(245,158,11,0.08) 70%);
          border: 2px solid #f59e0b; box-shadow: 0 0 18px rgba(245,158,11,0.35);
          display: flex; align-items: center; justify-content: center; font-size: 26px; color: #fbbf24;
        }
        .flow-card {
          display: flex; flex-direction: column; justify-content: space-between;
          background:
            radial-gradient(circle at 50% 44%, rgba(14,165,233,0.12) 0%, transparent 58%),
            linear-gradient(180deg, rgba(15,24,46,0.98) 0%, rgba(10,16,32,0.98) 100%);
        }
        .flow-pills {
          display: inline-flex; background: rgba(15,23,42,0.8); border: 1px solid rgba(148,163,184,0.2);
          border-radius: 999px; padding: 2px; font-size: 11.5px;
        }
        .flow-pill { padding: 3px 10px; border-radius: 999px; color: #94a3b8; }
        .flow-pill.active { background: rgba(99,102,241,0.35); color: #e0e7ff; font-weight: 700; border: 1px solid rgba(129,140,248,0.5); }
        .flow-svg { width: 100%; max-height: 270px; display: block; margin: 4px 0 10px 0; }
        .flow-line { stroke: rgba(56,189,248,0.38); stroke-width: 2.2; fill: none; }
        .flow-line.idle { stroke: rgba(148,163,184,0.22); }
        .flow-chevs.idle { display: none; }
        .flow-chev { fill: none; stroke: #fbbf24; stroke-width: 2.4; stroke-linecap: round; stroke-linejoin: round; offset-rotate: auto; animation: flowchev var(--dur, 1.4s) linear infinite; }
        .flow-chev.c2 { animation-delay: calc(var(--dur, 1.4s) * -0.333); }
        .flow-chev.c3 { animation-delay: calc(var(--dur, 1.4s) * -0.666); }
        .flow-chevs.rev .flow-chev { offset-rotate: auto 180deg; animation-direction: reverse; }
        @keyframes flowchev { 0% { offset-distance: 10%; opacity: 0; } 18% { opacity: 1; } 82% { opacity: 1; } 100% { offset-distance: 90%; opacity: 0; } }
        @media (prefers-reduced-motion: reduce) { .flow-chev { animation: none; offset-distance: 50%; } .flow-chev.c2, .flow-chev.c3 { display: none; } }
        .flow-lbl { font-size: 11px; font-weight: 700; fill: #f8fafc; paint-order: stroke; stroke: #0f172a; stroke-width: 4px; stroke-linejoin: round; }
        .flow-lbl.idle { fill: #94a3b8; font-weight: 600; }
        .node-title { font-size: 10.5px; fill: #cbd5e1; font-weight: 600; }
        .node-val { font-size: 12.5px; fill: #ffffff; font-weight: 800; }
        .flow-grid {
          display: grid; grid-template-columns: repeat(4, 1fr); gap: 0;
          background: rgba(15,23,42,0.68); border: 1px solid rgba(148,163,184,0.16); border-radius: 12px; overflow: hidden;
        }
        @media (max-width: 680px) { .flow-grid { grid-template-columns: repeat(2, 1fr); } }
        .node { padding: 11px 14px; border-right: 1px solid rgba(148,163,184,0.12); }
        .node:last-child { border-right: none; }
        .node .val { font-size: 18px; font-weight: 800; margin: 3px 0; }
        .equip-body { display: flex; align-items: center; gap: 14px; }
        .equip-art { width: 72px; height: 78px; flex-shrink: 0; display: flex; align-items: center; justify-content: center; border-radius: 10px; overflow: hidden; background: #111c33; border: 1px solid rgba(148,163,184,0.16); }
        .equip-art.ev { width: 104px; height: 74px; }
        .equip-img { width: 100%; height: 100%; object-fit: cover; display: block; }
        .equip-info { flex: 1; min-width: 0; }
        ha-icon { --mdc-icon-size: 18px; vertical-align: middle; }
        .pool-kpis {
          display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px;
          padding-top: 8px; margin-top: 8px; border-top: 1px solid rgba(148,163,184,0.12); font-size: 11.5px;
        }
        @media (max-width: 600px) { .pool-kpis { grid-template-columns: repeat(2, 1fr); } }
        .net-cost-pill {
          margin-top: 10px; display: inline-flex; align-items: center; gap: 8px;
          padding: 5px 12px; border-radius: 999px; background: rgba(34,197,94,0.14);
          border: 1px solid rgba(34,197,94,0.38); font-size: 12px; color: #bbf7d0;
        }
        .load-row {
          padding: 9px 11px; border-radius: 8px; background: rgba(128,128,128,0.07);
          margin-bottom: 8px; display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap;
        }
        .fc-strip { display: grid; grid-template-columns: repeat(auto-fit, minmax(105px, 1fr)); gap: 10px; }
        .fc-day {
          padding: 11px 8px; border-radius: 11px; background: rgba(15,23,42,0.65);
          border: 1px solid rgba(148,163,184,0.16); text-align: center; font-size: 12px;
          display: flex; flex-direction: column; align-items: center; gap: 4px;
        }
        .fc-day.today { border-color: #f59e0b; box-shadow: 0 0 14px rgba(245,158,11,0.18); background: rgba(245,158,11,0.07); }
        .fc-ico { font-size: 24px; margin: 4px 0; }
        .sem-chart { display: flex; align-items: flex-end; gap: 12px; height: 138px; padding: 14px 8px 4px 8px; border-bottom: 1px solid rgba(148,163,184,0.2); }
        .sem-col { flex: 1; display: flex; flex-direction: column; align-items: center; gap: 5px; height: 100%; justify-content: flex-end; }
        .sem-bar {
          width: 100%; max-width: 38px; border-radius: 6px 6px 0 0;
          background: linear-gradient(180deg, #4ade80 0%, #16a34a 100%);
          box-shadow: 0 0 12px rgba(34,197,94,0.28); transition: height 0.3s;
        }
        .hp-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
        .hp-summary { margin: 8px 0 4px; font-size: 13px; line-height: 1.45; }
        .hp-chart { display: flex; align-items: flex-end; gap: 3px; height: 130px; padding: 10px 2px 0; border-bottom: 1px solid rgba(148,163,184,0.25); position: relative; }
        .hp-col { flex: 1; min-width: 0; height: 100%; display: flex; align-items: flex-end; justify-content: center; position: relative; cursor: default; }
        .hp-col:hover { background: rgba(148,163,184,0.08); border-radius: 4px 4px 0 0; }
        .hp-pv { position: absolute; bottom: 0; left: 8%; right: 8%; border: 1px dashed rgba(250,204,21,0.7); border-bottom: none; border-radius: 4px 4px 0 0; background: rgba(250,204,21,0.07); }
        .hp-ev { position: relative; width: 56%; display: flex; flex-direction: column-reverse; border-radius: 3px 3px 0 0; overflow: hidden; z-index: 1; }
        .hp-ev-solar { background: #22c55e; }
        .hp-ev-grid { background: #3b82f6; }
        .hp-deadline { position: absolute; top: -2px; right: -2px; font-size: 12px; }
        .hp-price { display: flex; gap: 3px; padding: 4px 2px 0; }
        .hp-price > div { flex: 1; height: 5px; border-radius: 3px; }
        .hp-lbls { display: flex; gap: 3px; padding: 3px 2px 0; font-size: 10px; color: #94a3b8; }
        .hp-lbls > div { flex: 1; text-align: center; overflow: hidden; }
        .hp-legend { display: flex; gap: 14px; flex-wrap: wrap; font-size: 11px; color: #94a3b8; margin-top: 8px; }
        .hp-legend i { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 4px; vertical-align: -1px; }
        .hp-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 8px; margin-top: 10px; font-size: 12px; }
        .hp-kpis > div { padding: 7px 9px; border-radius: 8px; background: rgba(128,128,128,0.08); }
        .hp-kpis strong { display: block; font-size: 15px; color: var(--primary-text-color, #f8fafc); }
        .hp-warn { margin-top: 8px; font-size: 12px; color: #fbbf24; }
        .wk { margin-top: 10px; cursor: pointer; border-radius: 10px; padding: 8px 10px; background: rgba(128,128,128,0.06); }
        .wk:hover { background: rgba(128,128,128,0.12); }
        .wk-row { display: grid; grid-template-columns: 34px 1fr; align-items: center; gap: 6px; height: 22px; }
        .wk-day { font-size: 11px; color: #94a3b8; font-weight: 600; }
        .wk-day.today { color: #f59e0b; }
        .wk-track { position: relative; height: 16px; border-radius: 4px; background: rgba(148,163,184,0.10); }
        .wk-hours { display: grid; grid-template-columns: 34px 1fr; gap: 6px; }
        .wk-hours > div:last-child { position: relative; height: 14px; font-size: 10px; color: #64748b; }
        .wk-blk { position: absolute; top: 0; bottom: 0; border-radius: 4px; background: rgba(249,115,22,0.75); font-size: 10px; color: #fff; overflow: hidden; white-space: nowrap; padding-left: 3px; line-height: 16px; }
        .wk-blk.hot { background: rgba(239,68,68,0.85); }
        .wk-now { position: absolute; top: -2px; bottom: -2px; width: 2px; background: #38bdf8; }
        .sem-lbls { display: flex; gap: 12px; padding: 5px 8px 0 8px; font-size: 11px; color: #94a3b8; }
        .sem-lbls > div { flex: 1; text-align: center; }
        input, select {
          background: var(--primary-background-color, #111); color: var(--primary-text-color, #eee);
          border: 1px solid var(--divider-color, #555); border-radius: 6px; padding: 6px 8px; font-size: 13px;
        }
        .form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 10px; }
        .field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; }
        .bb-list { max-height: 280px; overflow-y: auto; font-family: monospace; font-size: 12px; }
        .bb-item { padding: 6px 0; border-bottom: 1px solid var(--divider-color, #2a2a2a); }
        .help-tip { display: inline-block; width: 16px; height: 16px; line-height: 16px; text-align: center; border-radius: 50%; background: rgba(128,128,128,0.3); font-size: 11px; cursor: help; }
        .priority { display:grid; grid-template-columns:1fr 1fr; gap:20px; color:#f1f5f9; }
        .priority > div { min-width:0; display:grid; align-content:start; gap:10px; }
        .priority > div + div { border-left:1px solid #334155; padding-left:20px; }
        .priority h3 { margin:0; font-size:16px; display:flex; align-items:center; gap:8px; }
        .priority ha-icon { color:#fbbf24; --mdc-icon-size:20px; }
        .priority small { line-height:1.45; color:#bdcbe0; font-size:13px; }
        .priority .row { justify-content:flex-start; }
        .priority .btn, .priority select { min-height:42px; font-size:14px; }
        .priority .btn[aria-pressed=true] { border-color:#38bdf8; color:#bae6fd; background:#0c4a6e; opacity:1; }
        .priority .btn.amber:hover:not(:disabled) { background:#fcd34d; }
        .priority .slots { display:grid; grid-template-columns:repeat(3,1fr); gap:6px; }
        .priority .slots button { padding:7px 4px; }
        .priority #quick-power { font-size:19px; font-variant-numeric:tabular-nums; color:#fbbf24; }
        .priority #quick-warn { color:#fcd34d; }
        .priority :focus-visible { outline:2px solid #7dd3fc; outline-offset:3px; }
        @media (max-width: 860px) {
          .priority { grid-template-columns:1fr; gap:16px; }
          .priority > div + div { border:0; border-top:1px solid #334155; padding:16px 0 0; }
          .grid { grid-template-columns:repeat(12,minmax(0,1fr)); }
          .grid > * { min-width:0; }
        }
        [hidden] { display: none !important; }
        #so-toast {
          display: none; position: fixed; bottom: 20px; right: 20px; z-index: 50;
          background: #323232; color: #fff; padding: 10px 16px; border-radius: 8px; font-size: 13px;
          box-shadow: 0 4px 16px rgba(0,0,0,0.4);
        }
      </style>

      <div class="header">
        <div class="brand">
          <span>☀️ Solar Orchestrator</span>
          <select id="sel-entry" aria-label="Instancia de Solar Orchestrator" hidden></select>
          <span class="pill shadow" id="hdr-tl">SHADOW</span>
          <span class="pill" id="hdr-mode">🛡️ MODO SOMBRA</span>
        </div>
        <div class="row">
          <div>
            <div class="muted" id="hdr-icp-txt">Margen ICP: —</div>
            <div class="icp-bar"><div class="icp-fill" id="hdr-icp-bar" style="width:0%"></div></div>
          </div>
          <button type="button" class="btn danger" id="btn-manual-total">⏸ Manual total (1h)</button>
          <button type="button" class="btn" id="btn-alerts" aria-expanded="false" title="Ver alertas activas">🔔 <span id="hdr-alert-cnt">0</span></button>
          <div class="tabs">
            <button type="button" class="tab-btn active" id="tab-btn-status">📊 Estado General</button>
            <button type="button" class="tab-btn" id="tab-btn-config">⚙️ Configuración</button>
          </div>
        </div>
      </div>

      <div class="shadow-banner" id="shadow-banner">
        <span>🛡️ <strong>Modo Sombra:</strong> observando en vivo y simulando decisiones. <strong>0 escrituras físicas</strong>.</span>
        <span class="muted">Activa cargas individualmente en Configuración → Control granular.</span>
      </div>

      <div class="wrap" id="alerts-drawer" hidden>
        <div class="card"><h3>Alertas activas</h3><div id="alerts-list"></div></div>
      </div>

      <div class="wrap" id="view-status">
        <div class="grid">
          <div class="card c12 hero-status">
            <div class="row">
              <div class="row" style="gap:14px">
                <div class="hero-sun-badge">☀️</div>
                <div>
                  <div class="muted">¿Qué pasa ahora?</div>
                  <div class="big" id="st-headline">Cargando...</div>
                  <div class="muted" id="st-hero-sub" style="margin-top:4px">🍃 Previsión mañana: — · Reserva actual: —</div>
                  <div class="muted" id="st-bat-advice" style="margin-top:4px" hidden></div>
                  <div class="muted" id="st-climate-advice" style="margin-top:3px" hidden></div>
                  <div class="muted" id="st-weather-error" style="margin-top:3px" hidden></div>
                </div>
              </div>
              <div class="row">
                <span class="pill optimal" id="st-washer" hidden></span>
                <span class="pill warning" id="st-storm" hidden>⛈️ Temporal en camino</span>
                <span class="pill warning" id="st-telemetry-status" hidden></span>
              </div>
            </div>
          </div>

          <section class="card c12 priority" aria-label="Prioridades de energía">
            <div>
              <div class="row" style="justify-content:space-between">
                <h3><ha-icon icon="mdi:car-electric"></ha-icon>Carga del coche</h3>
                <strong id="quick-power">—</strong>
              </div>
              <small id="quick-status" role="status">Comprobando el cargador…</small>
              <div class="row">
                <select id="quick-duration" aria-label="Duración de la carga máxima">
                  <option value="30">30 min</option><option value="60" selected>1 hora</option>
                  <option value="120">2 horas</option><option value="240">4 horas</option>
                </select>
                <button class="btn amber" id="btn-ev-boost" disabled>Carga máxima</button>
                <button class="btn" id="btn-ev-auto" disabled>Volver a automático</button>
              </div>
              <div class="row">
                <label for="soc-target">Objetivo <strong id="soc-value">80 %</strong></label>
                <input type="range" min="20" max="100" step="1" value="80" id="soc-target" style="flex:1;min-width:100px;accent-color:#38bdf8">
                <button class="btn" id="soc-start" disabled>Cargar hasta 80 %</button>
              </div>
              <small id="soc-info" role="status"></small>
              <small id="quick-source">Puede usar red y batería de casa.</small>
              <small id="quick-warn" hidden></small>
            </div>
            <div>
              <h3><ha-icon icon="mdi:solar-power"></ha-icon>Prioridad solar</h3>
              <small id="quick-order">La casa tiene siempre la primera prioridad.</small>
              <div class="slots" role="group" aria-label="Primer destino del excedente">
                <button class="btn" id="first-ev" disabled>Coche</button>
                <button class="btn" id="first-heater" disabled>Termo</button>
                <button class="btn" id="first-pool" disabled>Depuradora</button>
              </div>
              <small id="quick-note"></small>
            </div>
          </section>

          <div class="card c12" id="byd-nag-banner" style="border-color:#ffa726;background:rgba(255,152,0,0.1)" hidden>
            <div class="row">
              <div><strong>🚗 BYD en casa con sol y sin enchufar</strong><div class="muted" id="byd-nag-detail"></div></div>
              <button class="btn" id="btn-mute-byd">Silenciar hoy</button>
            </div>
          </div>

          <div class="card c7 flow-card">
            <div class="row">
              <h3 style="margin:0">⚡ Flujo energético en vivo (V3-M11)</h3>
              <div class="flow-pills">
                <span class="flow-pill active">En tiempo real</span>
                <span class="flow-pill">24 h</span>
                <span class="flow-pill">7 días</span>
              </div>
            </div>
            <svg class="flow-svg" viewBox="0 0 520 236" aria-label="Flujo energético solar">
              <defs>
                <filter id="so-glow" x="-30%" y="-30%" width="160%" height="160%">
                  <feGaussianBlur stdDeviation="3.5" result="blur"/>
                  <feMerge><feMergeNode in="blur"/><feMergeNode in="SourceGraphic"/></feMerge>
                </filter>
              </defs>
              <path id="svg-l-solar" class="flow-line idle" d="M260,72 L260,94"/>
              <path id="svg-l-bat" class="flow-line idle" d="M122,102 Q178,102 222,124"/>
              <path id="svg-l-grid" class="flow-line idle" d="M298,130 L398,108"/>
              <path id="svg-l-ev" class="flow-line idle" d="M226,154 Q188,176 156,184"/>
              <path id="svg-l-heater" class="flow-line idle" d="M294,154 Q332,176 364,184"/>
              <g id="svg-c-solar" class="flow-chevs idle">
                <path class="flow-chev c1" style="offset-path:path('M260,72 L260,94')" d="M-3,-3.5 L2,0 L-3,3.5"/>
                <path class="flow-chev c2" style="offset-path:path('M260,72 L260,94')" d="M-3,-3.5 L2,0 L-3,3.5"/>
              </g>
              <g id="svg-c-bat" class="flow-chevs idle">
                <path class="flow-chev c1" style="offset-path:path('M122,102 Q178,102 222,124')" d="M-3,-3.5 L2,0 L-3,3.5"/>
                <path class="flow-chev c2" style="offset-path:path('M122,102 Q178,102 222,124')" d="M-3,-3.5 L2,0 L-3,3.5"/>
                <path class="flow-chev c3" style="offset-path:path('M122,102 Q178,102 222,124')" d="M-3,-3.5 L2,0 L-3,3.5"/>
              </g>
              <g id="svg-c-grid" class="flow-chevs idle">
                <path class="flow-chev c1" style="offset-path:path('M298,130 L398,108')" d="M-3,-3.5 L2,0 L-3,3.5"/>
                <path class="flow-chev c2" style="offset-path:path('M298,130 L398,108')" d="M-3,-3.5 L2,0 L-3,3.5"/>
                <path class="flow-chev c3" style="offset-path:path('M298,130 L398,108')" d="M-3,-3.5 L2,0 L-3,3.5"/>
              </g>
              <g id="svg-c-ev" class="flow-chevs idle">
                <path class="flow-chev c1" style="offset-path:path('M226,154 Q188,176 156,184')" d="M-3,-3.5 L2,0 L-3,3.5"/>
                <path class="flow-chev c2" style="offset-path:path('M226,154 Q188,176 156,184')" d="M-3,-3.5 L2,0 L-3,3.5"/>
                <path class="flow-chev c3" style="offset-path:path('M226,154 Q188,176 156,184')" d="M-3,-3.5 L2,0 L-3,3.5"/>
              </g>
              <g id="svg-c-heater" class="flow-chevs idle">
                <path class="flow-chev c1" style="offset-path:path('M294,154 Q332,176 364,184')" d="M-3,-3.5 L2,0 L-3,3.5"/>
                <path class="flow-chev c2" style="offset-path:path('M294,154 Q332,176 364,184')" d="M-3,-3.5 L2,0 L-3,3.5"/>
                <path class="flow-chev c3" style="offset-path:path('M294,154 Q332,176 364,184')" d="M-3,-3.5 L2,0 L-3,3.5"/>
              </g>

              <circle cx="260" cy="38" r="33" fill="rgba(245,158,11,0.14)" stroke="#f59e0b" stroke-width="2.5" filter="url(#so-glow)"/>
              <text x="260" y="25" text-anchor="middle" font-size="13">☀️</text>
              <text x="260" y="39" text-anchor="middle" class="node-title">Sol</text>
              <text id="svg-n-solar" x="260" y="54" text-anchor="middle" class="node-val">—</text>

              <circle cx="260" cy="134" r="39" fill="rgba(14,165,233,0.16)" stroke="#38bdf8" stroke-width="2.8" filter="url(#so-glow)"/>
              <text x="260" y="119" text-anchor="middle" font-size="15">🏠</text>
              <text x="260" y="135" text-anchor="middle" class="node-title">Casa</text>
              <text id="svg-n-house" x="260" y="152" text-anchor="middle" class="node-val">—</text>

              <circle cx="88" cy="96" r="34" fill="rgba(34,197,94,0.14)" stroke="#22c55e" stroke-width="2.5" filter="url(#so-glow)"/>
              <text x="88" y="83" text-anchor="middle" font-size="13">🔋</text>
              <text x="88" y="97" text-anchor="middle" class="node-title">Batería</text>
              <text id="svg-n-bat" x="88" y="112" text-anchor="middle" class="node-val">—</text>

              <circle cx="432" cy="96" r="34" fill="rgba(168,85,247,0.15)" stroke="#a855f7" stroke-width="2.5" filter="url(#so-glow)"/>
              <text x="432" y="83" text-anchor="middle" font-size="13">🗼</text>
              <text x="432" y="97" text-anchor="middle" class="node-title">Red</text>
              <text id="svg-n-grid" x="432" y="112" text-anchor="middle" class="node-val">—</text>

              <circle cx="124" cy="192" r="32" fill="rgba(56,189,248,0.14)" stroke="#0ea5e9" stroke-width="2.4" filter="url(#so-glow)"/>
              <text x="124" y="180" text-anchor="middle" font-size="13">🚗</text>
              <text x="124" y="194" text-anchor="middle" class="node-title">VE</text>
              <text id="svg-n-ev" x="124" y="208" text-anchor="middle" class="node-val">—</text>

              <circle cx="396" cy="192" r="32" fill="rgba(249,115,22,0.15)" stroke="#f97316" stroke-width="2.4" filter="url(#so-glow)"/>
              <text x="396" y="180" text-anchor="middle" font-size="13">💧</text>
              <text x="396" y="194" text-anchor="middle" class="node-title">Termo</text>
              <text id="svg-n-heater" x="396" y="208" text-anchor="middle" class="node-val">—</text>

              <text id="svg-t-solar" class="flow-lbl idle" x="270" y="86" text-anchor="start">—</text>
              <text id="svg-t-bat" class="flow-lbl idle" x="174" y="98" text-anchor="middle">—</text>
              <text id="svg-t-grid" class="flow-lbl idle" x="346" y="106" text-anchor="middle">—</text>
              <text id="svg-t-ev" class="flow-lbl idle" x="184" y="162" text-anchor="end">—</text>
              <text id="svg-t-heater" class="flow-lbl idle" x="336" y="162" text-anchor="start">—</text>
            </svg>
            <div class="flow-grid">
              <div class="node"><div class="muted">☀️ Solar</div><div class="val" id="val-solar">—</div><div class="muted" id="fr-solar">—</div></div>
              <div class="node"><div class="muted">🏠 Casa (#1 fija)</div><div class="val" id="val-house">—</div><div class="muted">Inamovible</div></div>
              <div class="node"><div class="muted">🗼 Red</div><div class="val" id="val-grid">—</div><div class="muted" id="fr-grid">—</div></div>
              <div class="node"><div class="muted">🔋 Batería (<span id="val-batsoc">—</span>%)</div><div class="val" id="val-bat">—</div><div class="muted">Solo lectura (D2)</div></div>
            </div>
          </div>

          <div class="c5 cfg-stack">
            <div class="card">
              <div class="row">
                <h3 style="margin:0"><ha-icon icon="mdi:water-boiler" style="color:#38bdf8"></ha-icon> Termo eléctrico · 1,05 kW</h3>
                <span class="pill" id="badge-termo-state">—</span>
              </div>
              <div class="equip-body" style="margin-top:10px">
                <div class="equip-art">
                  <img class="equip-img" src="/hass_solar_orchestrator_static/assets/termo-elacell.jpg" alt="Termo eléctrico">
                </div>
                <div class="equip-info">
                  <div><ha-icon icon="mdi:water-thermometer" style="color:#38bdf8"></ha-icon> Agua: <strong id="val-termo-temp">—</strong> °C &nbsp; <ha-icon icon="mdi:flash" style="color:#fbbf24"></ha-icon> Potencia: <strong id="val-termo-pwr">—</strong></div>
                  <div class="muted" id="val-termo-reason" style="margin:6px 0">—</div>
                  <div class="row" style="margin-top:8px">
                    <button class="btn amber" id="btn-extra-shower">+ Ducha extra hoy</button>
                  </div>
                  <div class="row" style="margin-top:8px" role="group" aria-label="Control manual del termo">
                    <button class="btn" data-ovr="heater" data-act="on">Encender 1 h</button>
                    <button class="btn" data-ovr="heater" data-act="off">Apagar 1 h</button>
                    <button class="btn" data-ovr="heater" data-act="auto">Auto</button>
                  </div>
                </div>
              </div>
            </div>

            <div class="card">
              <div class="row">
                <h3 style="margin:0"><ha-icon icon="mdi:car-electric" style="color:#38bdf8"></ha-icon> BYD Atto 3 y Trydan</h3>
                <span class="pill" id="badge-ev-mode">observing</span>
              </div>
              <div class="equip-body" style="margin-top:10px">
                <div class="equip-art ev">
                  <img class="equip-img" src="/hass_solar_orchestrator_static/assets/byd-atto3.jpg" alt="BYD Atto 3">
                </div>
                <div class="equip-info">
                  <div>SoC: <strong id="val-ev-soc">—</strong>%</div>
                  <div class="icp-bar" style="width:100%;margin:5px 0"><div class="icp-fill" id="ev-soc-bar" style="width:0%"></div></div>
                  <div style="font-size:12.5px">Carga: <strong id="val-ev-pwr">—</strong> (<span id="val-ev-amps">—</span> A)</div>
                  <div class="muted" id="val-ev-reason" style="margin:3px 0">—</div>
                  <div class="muted" id="val-ev-assist" style="margin:2px 0;font-size:11px">—</div>

                </div>
              </div>
            </div>

            <div class="card">
              <div class="row">
                <h3 style="margin:0"><ha-icon icon="mdi:pool" style="color:#38bdf8"></ha-icon> Depuradora & Ahorro (V3-M07 / M08)</h3>
                <span class="pill" id="badge-pool-mode">observing</span>
              </div>
              <div style="margin-top:6px;font-size:13px">Depuradora hoy: <strong id="val-pool-min">0</strong> / <span id="val-pool-max">360</span> min</div>
              <div class="icp-bar" style="width:100%;margin:7px 0"><div class="icp-fill" id="pool-bar" style="width:0%"></div></div>
              <div class="muted" id="val-pool-season" style="margin-bottom:6px" hidden></div>
              <div class="muted" id="val-pool-override" style="margin-bottom:6px" hidden></div>
              <div class="row" style="margin-bottom:8px" role="group" aria-label="Control manual de la depuradora">
                <button class="btn" data-ovr="pool" data-act="on">Encender 1 h</button>
                <button class="btn" data-ovr="pool" data-act="off">Apagar 1 h</button>
                <button class="btn" data-ovr="pool" data-act="auto">Auto</button>
              </div>
              <div class="pool-kpis">
                <div><div class="muted">🍃 Ahorro hoy</div><strong id="val-savings">—</strong></div>
                <div><div class="muted">🛒 Compra red</div><strong id="val-import-cost">—</strong></div>
                <div><div class="muted">☁️ Nubes hoy</div><strong><span id="val-cloud-pocket">0.00</span> / 0.50 kWh</strong></div>
                <div><div class="muted">🪙 Vertido hoy</div><strong id="val-export-rev">—</strong></div>
              </div>
              <div class="net-cost-pill">
                <span>♻️ Coste neto hoy / mes:</span>
                <strong id="val-net-cost" style="color:#4ade80">—</strong>
              </div>
            </div>
          </div>

          <div class="card c12" id="hp-card">
            <div class="hp-head">
              <h3 style="margin:0">🗓️ Plan del VE · próximas horas</h3>
              <div class="row">
                <span class="pill shadow" title="Solo recomendación: el plan no acciona nada todavía">🛡️ Sombra</span>
                <span class="pill" id="hp-status">—</span>
              </div>
            </div>
            <div class="hp-summary" id="hp-summary">—</div>
            <div id="hp-body">
              <div class="hp-chart" id="hp-chart" role="img" aria-label="Plan horario de carga del VE"></div>
              <div class="hp-price" id="hp-price" title="Precio de la red por hora (verde = barato, rojo = caro)"></div>
              <div class="hp-lbls" id="hp-lbls"></div>
              <div class="hp-legend">
                <span><i style="background:#22c55e"></i>VE con sol</span>
                <span><i style="background:#3b82f6"></i>VE con red</span>
                <span><i style="border:1px dashed #facc15"></i>FV prevista</span>
                <span><i style="background:linear-gradient(90deg,#22c55e,#ef4444)"></i>Precio red</span>
                <span>🏁 Hora objetivo</span>
              </div>
              <div class="hp-kpis" id="hp-kpis"></div>
            </div>
            <div class="muted" id="hp-accuracy" style="margin-top:8px;font-size:12px"></div>
            <div class="hp-warn" id="hp-warn"></div>
          </div>

          <div class="card c12" id="hw-card">
            <div class="hp-head">
              <h3 style="margin:0">🚿 Plan del termo · agua caliente garantizada</h3>
              <div class="row">
                <span class="pill" id="hw-mode">—</span>
                <span class="pill" id="hw-status">—</span>
              </div>
            </div>
            <div class="hp-summary" id="hw-summary">—</div>
            <div id="hw-body">
              <div class="hp-lbls" id="hw-temps" title="Temperatura prevista del agua al final de cada hora (°C)"></div>
              <div class="hp-chart" id="hw-chart" role="img" aria-label="Plan horario del termo" style="height:90px"></div>
              <div class="hp-price" id="hw-price" title="Precio de la red por hora (verde = barato, rojo = caro)"></div>
              <div class="hp-lbls" id="hw-lbls"></div>
              <div class="hp-legend">
                <span><i style="background:#22c55e"></i>Termo con sol</span>
                <span><i style="background:#3b82f6"></i>Termo con red</span>
                <span><i style="background:rgba(34,211,238,0.12);border-top:2px solid rgba(34,211,238,0.85)"></i>Agua consumida prevista</span>
                <span>🚿 Hora de ducha</span>
              </div>
              <div class="hp-kpis" id="hw-kpis"></div>
            </div>
            <div id="hw-acs" style="margin-top:12px;padding-top:10px;border-top:1px solid rgba(128,128,128,0.2)" hidden>
              <div class="row" style="justify-content:flex-start;gap:6px">
                <strong style="font-size:13px">💧 Agua caliente observada</strong>
                <span class="pill shadow" id="hw-acs-mode">—</span>
                <span class="pill" id="hw-acs-conf">—</span>
              </div>
              <div class="hp-kpis" id="hw-acs-kpis">
                <div class="muted">Reserva estimada<strong id="hw-acs-reserve">—</strong></div>
                <div class="muted">Rango a temp. objetivo<strong id="hw-acs-range">—</strong></div>
                <div class="muted">Días cubiertos<strong id="hw-acs-days">—</strong></div>
                <div class="muted">Próxima extracción<strong id="hw-acs-next">—</strong></div>
                <div class="muted">Riesgo<strong id="hw-acs-risk">—</strong></div>
                <div class="muted">Calibración<strong id="hw-acs-calib">—</strong></div>
              </div>
              <div class="muted" id="hw-acs-note" style="margin-top:6px;font-size:12px;overflow-wrap:anywhere"></div>
              <div class="hp-warn" id="hw-acs-warn" style="overflow-wrap:anywhere;white-space:pre-line"></div>
            </div>
            <div class="wk" id="hw-week" title="Pulsa para editar la semana en Home Assistant" hidden></div>
            <div class="muted" id="hw-times" style="margin-top:8px;font-size:12px"></div>
            <div class="muted" id="hw-model" style="margin-top:4px;font-size:12px"></div>
            <div class="hp-warn" id="hw-warn"></div>
          </div>

          <div class="card c7">
            <h3>🌤️ Previsión 3–5 días & SEM (V3-M05)</h3>
            <div class="fc-strip" id="fc-strip" style="margin-top:10px"></div>
          </div>

          <div class="card c5">
            <div class="row">
              <h3 style="margin:0">📊 Producción prevista (SEM)</h3>
              <div class="muted">Mañana: <strong id="val-sem-tmw" style="color:#f8fafc">—</strong> kWh</div>
            </div>
            <div class="sem-chart" id="sem-bars-chart"></div>
            <div class="sem-lbls" id="sem-bars-lbls"></div>
          </div>

          <div class="card c12">
            <div class="row">
              <h3 style="margin:0">📚 Caja Negra local (<span id="bb-count">0</span>)</h3>
              <div class="row">
                <button class="btn" id="btn-bb-download">⬇ Descargar JSON</button>
                <button class="btn" id="btn-bb-toggle">👁 Mostrar / Ocultar</button>
              </div>
            </div>
            <div id="bb-body" hidden style="margin-top:10px">
              <div class="row" style="margin-bottom:8px">
                <select id="bb-filter-equip" aria-label="Filtrar caja negra por equipo">
                  <option value="">Todos los equipos</option>
                  <option value="heater">Termo</option>
                  <option value="ev">VE / BYD</option>
                  <option value="pool">Depuradora</option>
                  <option value="system">Sistema</option>
                </select>
                <select id="bb-filter-type" aria-label="Filtrar caja negra por tipo">
                  <option value="">Todos los tipos</option>
                  <option value="simulated">Simulado (Sombra)</option>
                  <option value="action">Acción real</option>
                  <option value="shower_pattern">Patrón de ducha</option>
                  <option value="conflict">Conflicto HA</option>
                  <option value="override">Override</option>
                </select>
              </div>
              <div class="bb-list" id="bb-list"></div>
            </div>
          </div>
        </div>
      </div>

      <div class="wrap" id="view-config" hidden>
        <div class="grid">
          <div class="card c12" id="config-readonly-banner" hidden style="border-color:#ffa726;background:rgba(255,152,0,0.1)">
            🔒 <strong>Modo solo lectura:</strong> se requieren permisos de administrador en Home Assistant para modificar la configuración o escanear entidades.
          </div>

          <div class="card c12">
            <div class="cfg-hero">
              <div class="cfg-hero-left">
                <div class="cfg-icon-box">⚙️</div>
                <div>
                  <h2 class="cfg-title">Configuración del orquestador</h2>
                  <div class="muted">Entidades, reglas de activación, tarifas, límites y parámetros avanzados.</div>
                </div>
              </div>
              <div class="row">
                <span class="muted" id="cfg-last-scan">🟢 Estado sincronizado</span>
                <button type="button" class="btn" id="btn-validate-cfg">✓ Validar</button>
                <button type="button" class="btn" id="btn-cancel-draft">↺ Restaurar</button>
                <button type="button" class="btn amber" id="btn-save-draft">💾 Guardar cambios</button>
              </div>
            </div>
            <div id="dirty-bar" hidden style="margin-top:8px;font-size:12px;color:#fbbf24">● Hay cambios pendientes en borrador sin guardar.</div>
          </div>

          <div class="c5 cfg-stack">
            <div class="card">
              <h3>🔌 Activación granular por carga (V3-M10) <span class="help-tip" title="Cada carga arranca en Observación (0 escrituras). Si hay automatizaciones antiguas activas en HA, el paso a Activo queda bloqueado.">?</span></h3>
              <div id="granular-loads-list"></div>
            </div>

            <div class="card">
              <h3>🔀 Modo global del árbitro <span class="help-tip" title="Define la estrategia principal del orquestador.">?</span></h3>
              <div class="mode-cards" id="global-mode-cards">
                <button type="button" class="mode-card" data-gmode="auto_solar">
                  <div class="mode-card-hdr"><span>☀️ Auto Solar</span><span class="mc-chk"></span></div>
                  <div class="muted">Prioriza el excedente y optimiza el consumo.</div>
                </button>
                <button type="button" class="mode-card" data-gmode="manual_total">
                  <div class="mode-card-hdr"><span>✋ Manual</span><span class="mc-chk"></span></div>
                  <div class="muted">Respeta forzados manuales.</div>
                </button>
                <button type="button" class="mode-card" data-gmode="observing">
                  <div class="mode-card-hdr"><span>🔭 Observación</span><span class="mc-chk"></span></div>
                  <div class="muted">Monitoriza sin actuar.</div>
                </button>
              </div>
              <div class="field-row" style="margin-top:10px">
                <label for="sel-global-mode" class="muted">Selector completo de modo</label>
                <select id="sel-global-mode">
                  <option value="observing">🛡️ Modo Sombra (observing)</option>
                  <option value="auto_solar">☀️ Auto Solar</option>
                  <option value="auto_ev_modulated">⚡ Auto VE Modulado</option>
                  <option id="force-option" value="force_ev">🚗 Carga máxima sin temporizador</option>
                  <option value="house_priority">🏠 Prioridad Casa/Batería</option>
                  <option value="manual_total">⏸️ Manual total (vuelve a Sombra al vencer)</option>
                </select>
              </div>
            </div>
          </div>

          <div class="card c7">
            <div class="row" style="margin-bottom:6px">
              <h3 style="margin:0">📚 Integración con Home Assistant (V3-M09) <span class="help-tip" title="Escanea tus integraciones Sungrow, Trydan, BYD, Termo, Galería y Weather.">?</span></h3>
              <button type="button" class="btn amber" id="btn-scan-entities">🔍 Escanear entidades HA</button>
            </div>
            <div id="scan-results" style="margin-top:6px"></div>
          </div>

          <div class="card c6">
            <h3>🪙 Tarifas y potencia contratada <span class="help-tip" title="El margen ICP evita saltos del contador manteniendo reserva doméstica.">?</span></h3>
            <div class="tariff-split">
              <div class="sub-box">
                <div class="sub-box-title">⚡ Red y potencia</div>
                <div class="field-row">
                  <label for="inp-contracted">Potencia contratada</label>
                  <div class="inp-unit"><input id="inp-contracted" data-cfg="contracted_power_w" type="number" min="1000" step="250"><span class="muted">W</span></div>
                </div>
                <div class="field-row">
                  <label for="inp-icp-margin">Margen ICP</label>
                  <div class="inp-unit"><input id="inp-icp-margin" data-cfg="icp_margin_w" type="number" min="100" step="50"><span class="muted">W</span></div>
                </div>
                <div class="field-row">
                  <label for="inp-icp-cont" title="Importación que se admite sin límite de tiempo. 0: manda la potencia contratada y no se toleran picos.">Red sin límite de tiempo</label>
                  <div class="inp-unit"><input id="inp-icp-cont" data-cfg="icp_continuous_w" type="number" min="0" max="15000" step="100"><span class="muted">W</span></div>
                </div>
                <div class="field-row">
                  <label for="inp-icp-burst-min" title="Con el doble de exceso, la cuarta parte del tiempo.">Tiempo con 500 W más</label>
                  <div class="inp-unit"><input id="inp-icp-burst-min" data-cfg="icp_burst_minutes" type="number" min="0" max="30" step="1"><span class="muted">min</span></div>
                </div>
                <div class="field-row">
                  <label for="inp-icp-burst" title="Por encima de esta potencia se recorta al momento.">Pico máximo</label>
                  <div class="inp-unit"><input id="inp-icp-burst" data-cfg="icp_burst_w" type="number" min="0" max="15000" step="100"><span class="muted">W</span></div>
                </div>
                <div class="field-row">
                  <label for="sel-tariff-mode">Modo tarifa</label>
                  <select id="sel-tariff-mode" data-cfg="tariff_mode">
                    <option value="manual_20td">Manual 2.0TD (P1/P2/P3)</option>
                    <option value="sensor">Sensor HA (PVPC/ESIOS)</option>
                    <option value="conservative">Conservador</option>
                  </select>
                </div>
              </div>
              <div class="sub-box">
                <div class="sub-box-title">🏷️ Precios energía</div>
                <div class="field-row">
                  <label for="inp-p1">P1 (€/kWh)</label>
                  <div class="inp-unit"><input id="inp-p1" data-cfg="tariff_p1_eur" type="number" min="0" step="0.001"></div>
                </div>
                <div class="field-row">
                  <label for="inp-p2">P2 (€/kWh)</label>
                  <div class="inp-unit"><input id="inp-p2" data-cfg="tariff_p2_eur" type="number" min="0" step="0.001"></div>
                </div>
                <div class="field-row">
                  <label for="inp-p3">P3 (€/kWh)</label>
                  <div class="inp-unit"><input id="inp-p3" data-cfg="tariff_p3_eur" type="number" min="0" step="0.001"></div>
                </div>
              </div>
            </div>
            <div class="tariff-summary" id="cfg-tariff-summary">
              <span>📊 <strong>Resumen</strong></span>
              <span class="muted" id="cfg-tariff-summary-txt">Potencia efectiva: — · Límite ICP: — · Tarifa: Manual 2.0TD</span>
            </div>
          </div>

          <div class="card c6">
            <h3>⏲️ Límites operativos <span class="help-tip" title="Umbrales principales de batería, cargador VE, termo y depuradora.">?</span></h3>
            <div class="limits-grid">
              <div class="limit-box">
                <label for="inp-soc-floor">🔋 Suelo carga batería <span class="help-tip" title="Por debajo de este SOC no se desvía potencia de carga de la batería a otras cargas. No protege la descarga: esa reserva se fija en el inversor. Se compara directamente en la escala configurada.">?</span></label>
                <div class="inp-unit"><input id="inp-soc-floor" data-cfg="house_soc_floor" type="number" min="0" max="100"><span class="muted">%</span></div>
              </div>
              <div class="limit-box">
                <label for="inp-ev-soc-floor">🚗🔋 Reserva mínima VE <span class="help-tip" title="Mínimo de batería en la escala configurada para que el VE use apoyo o recupere potencia de carga; con reserva baja solo se permite solar neta sostenida sin gastar batería.">?</span></label>
                <div class="inp-unit"><input id="inp-ev-soc-floor" data-cfg="ev_battery_soc_floor" type="number" min="0" max="100"><span class="muted">%</span></div>
              </div>
              <div class="limit-box">
                <label for="sel-soc-scale">📏 Escala SoC batería <span class="help-tip" title="Escala del sensor de SoC configurado. Nunca se convierte implícitamente entre SOC útil y SOC de batería.">?</span></label>
                <select id="sel-soc-scale" data-cfg="battery_soc_scale">
                  <option value="configured">Sensor configurado</option>
                  <option value="usable">SOC útil (relativo)</option>
                  <option value="battery">SOC total batería (BMS)</option>
                </select>
              </div>
              <div class="limit-box">
                <label for="inp-ev-max">🚗 Amperios máx. VE</label>
                <div class="inp-unit"><input id="inp-ev-max" data-cfg="ev_max_amps" type="number" min="6" max="32"><span class="muted">A</span></div>
              </div>
              <div class="limit-box">
                <label for="inp-heater-temp">🌡️ Temp. objetivo termo</label>
                <div class="inp-unit"><input id="inp-heater-temp" data-cfg="heater_target_temp_c" type="number" min="30" max="75"><span class="muted">°C</span></div>
              </div>
              <div class="limit-box">
                <label for="inp-pool-max">📅 Cuota depuradora</label>
                <div class="inp-unit"><input id="inp-pool-max" data-cfg="pool_daily_max_minutes" type="number" min="30" max="720"><span class="muted">min/día</span></div>
              </div>
            </div>
          </div>

          <div class="card c6">
            <h3>🌙 Carga nocturna del coche <span class="help-tip" title="Completa con red lo que falte para el objetivo del coche, solo de 00:00 a 08:00 (valle). Empieza cuando la batería de casa se ha agotado, para no vaciarla en el coche.">?</span></h3>
            <div class="comfort-form">
              <label class="cf-check" for="chk-night"><input id="chk-night" data-cfg="ev_night_charge_enabled" type="checkbox"> Cargar con red por la noche si hace falta</label>
              <div class="cf-row">
                <div class="cf-field">
                  <label for="inp-night-start">No empezar antes de</label>
                  <input id="inp-night-start" data-cfg="ev_grid_deadline_hhmm" type="time">
                </div>
                <div class="cf-field">
                  <label for="inp-night-end">Hora objetivo</label>
                  <input id="inp-night-end" data-cfg="ev_target_time_hhmm" type="time">
                </div>
              </div>
            </div>
            <div class="muted" id="val-night" style="font-size:12px;margin-top:8px">—</div>
          </div>

          <div class="card c6">
            <h3>🚿 Agua caliente garantizada <span class="help-tip" title="El orquestador decide cuándo encender el termo: primero con sol y, si no basta, con la red en las horas más baratas, para que el agua esté caliente a las horas indicadas.">?</span></h3>
            <div class="comfort-form">
              <label class="cf-check" for="chk-comfort"><input id="chk-comfort" data-cfg="heater_comfort_enabled" type="checkbox"> Activar garantía de agua caliente</label>
              <div class="cf-field">
                <label for="inp-comfort-schedule">Programación semanal (ayudante de HA)</label>
                <input id="inp-comfort-schedule" data-cfg="heater_comfort_schedule" type="text" placeholder="schedule.agua_caliente">
                <button type="button" class="btn" id="btn-edit-schedule">✏️ Editar la semana</button>
              </div>
              <div class="cf-row">
                <div class="cf-field">
                  <label for="inp-comfort-times">Horas de ducha (si no hay programación)</label>
                  <input id="inp-comfort-times" data-cfg="heater_comfort_times" type="text" placeholder="07:00, 20:00, LX 19:00@45" title="HH:MM separadas por comas. Días opcionales (L M X J V S D) y temperatura propia con @: «LX 19:00@45» = lunes y miércoles a las 19:00 a 45 °C.">
                </div>
                <div class="cf-field cf-narrow">
                  <label for="inp-comfort-temp">Temperatura mínima (°C)</label>
                  <input id="inp-comfort-temp" data-cfg="heater_comfort_temp_c" type="number" min="30" max="65">
                </div>
              </div>
            </div>
            <div class="muted" style="font-size:12px;margin-top:8px">Con una programación semanal de HA (Ajustes → Dispositivos → Ayudantes → Programación), cada bloque significa «agua caliente desde esa hora»; añade el dato <code>temperatura: 45</code> a un bloque para pedir más temperatura. Si está vacía se usan las «Horas de ducha». «Temp. objetivo termo» es el máximo hasta el que se llena con sol (batería térmica). Las automatizaciones de HA que encienden el termo deben desactivarse para no competir.</div>
          </div>

          <div class="card c12">
            <div class="row" style="cursor:pointer" id="adv-header-row">
              <div class="row" style="gap:10px">
                <h3 style="margin:0">🎚️ Opciones avanzadas</h3>
                <span class="adv-pill">Avanzado</span>
                <span class="muted">Ajustes estacionales, límites por temporada y parámetros de comportamiento.</span>
              </div>
              <button type="button" class="btn" id="btn-toggle-adv">⌄ Mostrar / Ocultar</button>
            </div>
            <div id="adv-body" hidden style="margin-top:12px">
              <div class="form-grid">
                <div class="field"><label for="inp-pool-season-enabled">Limitar depuradora por temporada</label><input id="inp-pool-season-enabled" data-cfg="pool_season_enabled" type="checkbox"></div>
                <div class="field"><label for="inp-pool-season-start">Inicio temporada (MM-DD)</label><input id="inp-pool-season-start" data-cfg="pool_season_start" type="text" placeholder="05-01"></div>
                <div class="field"><label for="inp-pool-season-end">Fin temporada (MM-DD)</label><input id="inp-pool-season-end" data-cfg="pool_season_end" type="text" placeholder="09-30"></div>
              </div>
            </div>
          </div>
        </div>
      </div>
      <div id="so-toast" role="status" aria-live="polite"></div>
    `;
    this._bindStaticEvents();
  }

  _bindStaticEvents() {
    const q = (id) => this.shadowRoot.getElementById(id);
    q("sel-entry").addEventListener("change", (e) => {
      this._selectEntry(e.target.value);
    });
    q("tab-btn-status").addEventListener("click", () => {
      this._tab = "status";
      window.location.hash = "estado";
      this._schedulePatch();
    });
    q("tab-btn-config").addEventListener("click", () => {
      this._tab = "config";
      window.location.hash = "config";
      this._schedulePatch();
      if (!this._scan && this._isAdmin()) {
        q("btn-scan-entities")?.click();
      }
    });
    q("btn-validate-cfg")?.addEventListener("click", () => {
      q("btn-scan-entities")?.click();
    });
    q("adv-header-row")?.addEventListener("click", (e) => {
      if (e.target.closest("#btn-toggle-adv")) return;
      this._advOpen = !this._advOpen;
      q("adv-body").hidden = !this._advOpen;
    });
    this.shadowRoot.querySelectorAll(".mode-card[data-gmode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (!this._isAdmin()) return;
        const m = btn.dataset.gmode;
        this._callService("set_mode", { mode: m, duration_minutes: 60 });
      });
    });
    q("btn-manual-total").addEventListener("click", async () => {
      const ok = await this._callService("set_mode", { mode: "manual_total", duration_minutes: 60 });
      if (ok) this._showToast("Manual total activado (1h). Volverá a Modo Sombra al vencer.");
    });
    q("btn-alerts").addEventListener("click", () => {
      this._alertsOpen = !this._alertsOpen;
      this._schedulePatch();
    });
    q("btn-extra-shower").addEventListener("click", async () => {
      const ok = await this._callService("extra_shower_today", {});
      if (ok) this._showToast("Ducha extra activada hasta medianoche.");
    });
    this.shadowRoot.querySelectorAll("[data-ovr]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const { ovr: load, act: action } = btn.dataset;
        const payload = { load_id: load, action };
        if (action !== "auto") payload.duration_minutes = 60;
        const name = load === "heater" ? "Termo" : "Depuradora";
        const ok = await this._callService("override_load", payload);
        if (ok) {
          this._showToast(
            action === "auto"
              ? `${name}: control automático.`
              : `${name}: orden de ${action === "on" ? "encendido" : "apagado"} durante 1 h. Las protecciones siguen activas.`
          );
        }
      });
    });
    q("soc-target").addEventListener("input", () => this._schedulePatch());
    q("soc-start").addEventListener("click", () => this._priorityAction("target"));
    q("btn-ev-boost").addEventListener("click", () => this._priorityAction("boost"));
    q("btn-ev-auto").addEventListener("click", () => this._priorityAction("auto"));
    for (const id of ["ev", "heater", "pool"]) {
      q("first-" + id).addEventListener("click", () => this._priorityAction(id));
    }
    q("btn-mute-byd").addEventListener("click", async () => {
      const ok = await this._callService("mute_ev_nag_today", {});
      if (ok) this._showToast("Aviso BYD silenciado hasta medianoche.");
    });
    q("btn-bb-toggle").addEventListener("click", () => {
      this._bbOpen = !this._bbOpen;
      q("bb-body").hidden = !this._bbOpen;
      if (this._bbOpen) this._refreshBlackbox();
    });
    q("bb-filter-equip").addEventListener("change", (e) => {
      this._bbFilterEquip = e.target.value;
      this._refreshBlackbox();
    });
    q("bb-filter-type").addEventListener("change", (e) => {
      this._bbFilterType = e.target.value;
      this._refreshBlackbox();
    });
    q("btn-bb-download").addEventListener("click", async () => {
      if (!this._hass) return;
      try {
        const res = await this._hass.callWS({
          type: "hass_solar_orchestrator/blackbox",
          entry_id: this._selectedEntryId || this._snapshot?.entry_id || undefined,
          equipment: this._bbFilterEquip || undefined,
          event_type: this._bbFilterType || undefined,
          collapse: false,
        });
        const blob = new Blob([JSON.stringify(res.entries || [], null, 2)], { type: "application/json" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = `solar-orchestrator-blackbox-${new Date().toISOString().slice(0, 10)}.json`;
        a.click();
        window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      } catch (err) {
        this._showToast(`Error descargando Caja Negra: ${this._formatError(err)}`);
      }
    });
    q("sel-global-mode").addEventListener("change", async (e) => {
      const ok = await this._callService("set_mode", { mode: e.target.value, duration_minutes: 60 });
      if (!ok && this._snapshot?.mode) {
        e.target.value = this._snapshot.mode;
      }
    });
    q("btn-scan-entities").addEventListener("click", async () => {
      if (!this._hass) return;
      if (!this._isAdmin()) {
        this._showToast("Permisos insuficientes: se requiere usuario administrador.");
        return;
      }
      const btn = q("btn-scan-entities");
      const epoch = this._entryEpoch;
      const entryId = this._selectedEntryId || this._snapshot?.entry_id || undefined;
      btn.disabled = true;
      btn.textContent = "⏳ Escaneando...";
      try {
        const scan = await this._hass.callWS({
          type: "hass_solar_orchestrator/entities_scan",
          entry_id: entryId,
        });
        if (epoch !== this._entryEpoch) return;
        this._scan = scan;
        this._renderScan();
      } catch (err) {
        if (epoch === this._entryEpoch) {
          this._showToast(`Error escaneando entidades: ${this._formatError(err)}`);
        }
      } finally {
        btn.disabled = !this._isAdmin();
        btn.textContent = "🔍 Escanear entidades HA";
      }
    });
    q("btn-edit-schedule").addEventListener("click", () => this._openScheduleEditor());
    q("hw-week").addEventListener("click", () => this._openScheduleEditor());
    q("btn-toggle-adv").addEventListener("click", () => {
      this._advOpen = !this._advOpen;
      q("adv-body").hidden = !this._advOpen;
    });
    this.shadowRoot.querySelectorAll("[data-cfg]").forEach((el) => {
      const evName = el.type === "checkbox" || el.tagName === "SELECT" ? "change" : "input";
      el.addEventListener(evName, (e) => {
        const key = e.target.dataset.cfg;
        if (e.target.type === "checkbox") {
          this._draft[key] = Boolean(e.target.checked);
        } else if (e.target.type === "number") {
          const raw = e.target.value.trim();
          const num = Number(raw);
          if (raw === "" || !Number.isFinite(num)) {
            delete this._draft[key];
            this._dirty = Object.keys(this._draft).length > 0;
            q("dirty-bar").hidden = !this._dirty;
            return;
          }
          this._draft[key] = num;
        } else {
          this._draft[key] = e.target.value;
        }
        this._dirty = true;
        q("dirty-bar").hidden = false;
      });
    });
    q("btn-cancel-draft").addEventListener("click", () => {
      this._draft = {};
      this._dirty = false;
      q("dirty-bar").hidden = true;
      this._syncConfigInputs(true);
    });
    q("btn-save-draft").addEventListener("click", async () => {
      const data = { ...this._draft };
      if (!Object.keys(data).length) {
        this._dirty = false;
        q("dirty-bar").hidden = true;
        return;
      }
      const btn = q("btn-save-draft");
      btn.disabled = true;
      try {
        const ok = await this._callService("save_settings", { data });
        if (ok) {
          this._draft = {};
          this._dirty = false;
          q("dirty-bar").hidden = true;
          this._showToast("Configuración guardada.");
        }
      } finally {
        btn.disabled = !this._isAdmin();
      }
    });
  }

  async _refreshBlackbox() {
    if (!this._hass || this._inFlightBlackbox) return;
    const epoch = this._entryEpoch;
    this._inFlightBlackbox = true;
    try {
      const res = await this._hass.callWS({
        type: "hass_solar_orchestrator/blackbox",
        entry_id: this._selectedEntryId || this._snapshot?.entry_id || undefined,
        equipment: this._bbFilterEquip || undefined,
        event_type: this._bbFilterType || undefined,
        collapse: true,
      });
      if (epoch !== this._entryEpoch) return;
      const list = this.shadowRoot.getElementById("bb-list");
      if (!list) return;
      const entries = res.entries || [];
      if (!entries.length) {
        list.innerHTML = '<div class="muted">Sin entradas para los filtros actuales.</div>';
        return;
      }
      list.innerHTML = entries
        .map(
          (b) =>
            `<div class="bb-item">[${this._esc((b.ts || "").slice(11, 19))}] <strong>${this._esc(b.type)}</strong> (${this._esc(b.target)}) · ${this._esc(b.message)} ${b.count > 1 ? `<span class="pill">×${Number(b.count)}</span>` : ""} ${b.executed ? "✅" : "🛡️"}</div>`
        )
        .join("");
    } catch (err) {
      if (epoch === this._entryEpoch) {
        this._showToast(`Error cargando Caja Negra: ${this._formatError(err)}`);
      }
    } finally {
      if (epoch === this._entryEpoch) {
        this._inFlightBlackbox = false;
      }
    }
  }

  _renderHourlyPlan(hp) {
    const q = (id) => this.shadowRoot.getElementById(id);
    if (!q("hp-card")) return;
    const plan = hp && hp.plan;
    const fmt = (v, dec = 1) => (v === null || v === undefined || Number.isNaN(Number(v)) ? "—" : Number(v).toFixed(dec));
    const STATUS = {
      not_connected: ["VE no conectado", ""],
      unknown_soc: ["SoC desconocido", "warning"],
      reached: ["Objetivo alcanzado", "optimal"],
      solar_only: ["Solo sol", "optimal"],
      solar_plus_grid: ["Sol + red barata", "warning"],
      at_risk: ["No llega", "critical"],
      no_data: ["Sin datos", "warning"],
    };
    const [label, cls] = STATUS[plan?.status] || ["Sin plan", ""];
    const statusEl = q("hp-status");
    statusEl.textContent = label;
    statusEl.className = `pill ${cls}`;
    q("hp-summary").textContent = plan?.summary || "El plan aparecerá cuando el coordinador lo calcule (cada 5 min).";

    const slots = plan?.slots || [];
    q("hp-body").hidden = slots.length === 0;
    if (slots.length) {
      // Scale bars by full-hour energy so a partial first hour still reads correctly.
      const maxKwh = Math.max(
        0.5,
        ...slots.map((sl) => Math.max(Number(sl.pv_kwh) || 0, (sl.ev_solar_kwh || 0) + (sl.ev_grid_kwh || 0)) / Math.max(sl.fraction || 1, 0.05))
      );
      const prices = slots.map((sl) => sl.price_eur_kwh).filter((v) => v !== null && v !== undefined);
      const pMin = prices.length ? Math.min(...prices) : 0;
      const pMax = prices.length ? Math.max(...prices) : 0;
      const priceColor = (v) => {
        if (v === null || v === undefined) return "rgba(148,163,184,0.25)";
        const t = pMax > pMin ? (v - pMin) / (pMax - pMin) : 0;
        return `hsl(${Math.round(130 - 130 * t)}, 70%, 48%)`;
      };
      const pct = (kwh, frac) => Math.min(100, ((Number(kwh) || 0) / Math.max(frac || 1, 0.05) / maxKwh) * 100);
      const hourOf = (iso) => String(iso || "").slice(11, 13);
      const last = slots.length - 1;
      q("hp-chart").innerHTML = slots
        .map((sl, i) => {
          const ev = (sl.ev_solar_kwh || 0) + (sl.ev_grid_kwh || 0);
          const tip = [
            `${hourOf(sl.start)}:00`,
            `FV prevista: ${sl.pv_kwh === null ? "—" : fmt(sl.pv_kwh, 2) + " kWh"}`,
            `Consumo base: ${fmt(sl.base_load_kwh, 2)} kWh`,
            `VE sol: ${fmt(sl.ev_solar_kwh, 2)} kWh · VE red: ${fmt(sl.ev_grid_kwh, 2)} kWh`,
            `Precio: ${sl.price_eur_kwh === null ? "—" : fmt(sl.price_eur_kwh, 3) + " €/kWh"}`,
          ].join("\n");
          const pv = sl.pv_kwh === null ? "" : `<div class="hp-pv" style="height:${pct(sl.pv_kwh, sl.fraction)}%"></div>`;
          const evBar = ev > 0.01
            ? `<div class="hp-ev" style="height:${pct(ev, sl.fraction)}%"><div class="hp-ev-solar" style="flex:${sl.ev_solar_kwh || 0}"></div><div class="hp-ev-grid" style="flex:${sl.ev_grid_kwh || 0}"></div></div>`
            : "";
          const flag = i === last && plan.deadline ? '<span class="hp-deadline">🏁</span>' : "";
          return `<div class="hp-col" title="${this._esc(tip)}">${pv}${evBar}${flag}</div>`;
        })
        .join("");
      q("hp-price").innerHTML = slots.map((sl) => `<div style="background:${priceColor(sl.price_eur_kwh)}"></div>`).join("");
      q("hp-lbls").innerHTML = slots
        .map((sl, i) => `<div>${i % 2 === 0 || slots.length <= 12 ? this._esc(hourOf(sl.start)) : ""}</div>`)
        .join("");
      const cost = plan.est_grid_cost_eur;
      q("hp-kpis").innerHTML = [
        ["Energía necesaria", `${fmt(plan.energy_needed_kwh)} kWh`],
        ["Con sol", `${fmt(plan.solar_kwh)} kWh`],
        ["Con red", `${fmt(plan.grid_kwh)} kWh`],
        ["Coste red estimado", cost === null || cost === undefined ? "—" : `${fmt(cost, 2)} €`],
        ["Faltaría", `${fmt(plan.shortfall_kwh)} kWh`],
        ["Hora objetivo", plan.deadline ? String(plan.deadline).slice(11, 16) : "—"],
      ]
        .map(([k, v]) => `<div class="muted">${this._esc(k)}<strong>${this._esc(v)}</strong></div>`)
        .join("");
    }

    const acc = hp?.accuracy || {};
    const accParts = [];
    if (acc.hours_scored) {
      accParts.push(`Acierto en sombra: ${acc.hours_scored} h evaluadas`);
      if (acc.ev_mae_kwh !== null && acc.ev_mae_kwh !== undefined) accParts.push(`error VE ±${fmt(acc.ev_mae_kwh, 2)} kWh/h`);
      if (acc.pv_bias_pct !== null && acc.pv_bias_pct !== undefined) {
        const b = Number(acc.pv_bias_pct);
        accParts.push(`la previsión FV ${b >= 0 ? "sobrestima" : "subestima"} un ${fmt(Math.abs(b), 0)} %`);
      }
    } else {
      accParts.push("Acierto en sombra: aún sin horas completas evaluadas.");
    }
    q("hp-accuracy").textContent = accParts.join(" · ");
    const warns = plan?.warnings || [];
    q("hp-warn").innerHTML = warns.map((w) => `⚠️ ${this._esc(w)}`).join("<br>");
  }

  _renderHeaterPlan(hw, loadModes) {
    const q = (id) => this.shadowRoot.getElementById(id);
    if (!q("hw-card")) return;
    const plan = hw && hw.plan;
    const fmt = (v, dec = 1) => (v === null || v === undefined || Number.isNaN(Number(v)) ? "—" : Number(v).toFixed(dec));
    const STATUS = {
      disabled: ["Desactivada", ""],
      no_data: ["Sin temperatura", "warning"],
      ok: ["Garantizada con sol", "optimal"],
      grid_planned: ["Garantizada (red barata)", "warning"],
      at_risk: ["No se garantiza", "critical"],
    };
    const [label, cls] = STATUS[plan?.status] || ["Sin plan", ""];
    const st = q("hw-status");
    st.textContent = label;
    st.className = `pill ${cls}`;
    const active = (loadModes.heater || "observing") === "active";
    const mode = q("hw-mode");
    mode.textContent = !hw?.enabled ? "⏸ Desactivada" : active ? "⚡ Controla el termo" : "🛡️ Sombra";
    mode.className = `pill ${hw?.enabled && active ? "optimal" : "shadow"}`;
    const src = hw?.comfort_source && hw.comfort_source !== "texto" ? `programación ${hw.comfort_source}` : "horas de ducha";
    q("hw-summary").title = `Necesidades (${src}): ${hw?.comfort_times || "—"}`;
    q("hw-summary").textContent = plan?.summary || (hw?.enabled ? "El plan aparecerá en unos minutos." : "Activa la garantía en Configuración → Agua caliente garantizada.");

    const slots = plan?.slots || [];
    q("hw-body").hidden = slots.length === 0;
    if (slots.length) {
      const hourOf = (iso) => String(iso || "").slice(11, 13);
      const windowsByHour = {};
      (plan.windows || []).forEach((w) => {
        windowsByHour[String(w.at).slice(0, 13)] = w;
      });
      const maxDemand = Math.max(10, ...slots.map((sl) => Number(sl.demand_l) || 0));
      q("hw-chart").innerHTML = slots
        .map((sl) => {
          const frac = Math.max(Number(sl.fraction) || 1, 0.05);
          const solarPct = Math.min(100, ((sl.solar_kwh || 0) / frac / ((plan.model?.power_w || 1070) / 1000)) * 100);
          const gridPct = Math.min(100, ((sl.grid_kwh || 0) / frac / ((plan.model?.power_w || 1070) / 1000)) * 100);
          const demPct = Math.min(100, ((Number(sl.demand_l) || 0) / maxDemand) * 100);
          const w = windowsByHour[String(sl.start).slice(0, 13)];
          const tip = [
            `${hourOf(sl.start)}:00`,
            `Agua al final de la hora: ${fmt(sl.temp_end_c)} °C`,
            `Calentar con sol: ${fmt(sl.solar_kwh, 2)} kWh · con red: ${fmt(sl.grid_kwh, 2)} kWh`,
            `Consumo previsto: ${fmt(sl.demand_l, 0)} L`,
            `Precio: ${sl.price_eur_kwh === null || sl.price_eur_kwh === undefined ? "—" : fmt(sl.price_eur_kwh, 3) + " €/kWh"}`,
            w ? `🚿 ${String(w.at).slice(11, 16)}: ${fmt(w.predicted_c)} °C (mín. ${fmt(w.target_c)} °C)` : "",
          ].filter(Boolean).join("\n");
          const dem = demPct > 1 ? `<div class="hp-pv" style="height:${demPct}%;border:none;border-top:2px solid rgba(34,211,238,0.85);background:rgba(34,211,238,0.12)"></div>` : "";
          const heat = solarPct + gridPct > 1
            ? `<div class="hp-ev" style="height:${Math.min(100, solarPct + gridPct)}%"><div class="hp-ev-solar" style="flex:${solarPct}"></div><div class="hp-ev-grid" style="flex:${gridPct}"></div></div>`
            : "";
          const flag = w ? `<span class="hp-deadline" title="Hora de ducha">${w.met ? "🚿" : "⚠️"}</span>` : "";
          return `<div class="hp-col" title="${this._esc(tip)}">${dem}${heat}${flag}</div>`;
        })
        .join("");
      const prices = slots.map((sl) => sl.price_eur_kwh).filter((v) => v !== null && v !== undefined);
      const pMin = prices.length ? Math.min(...prices) : 0;
      const pMax = prices.length ? Math.max(...prices) : 0;
      q("hw-price").innerHTML = slots
        .map((sl) => {
          const v = sl.price_eur_kwh;
          if (v === null || v === undefined) return '<div style="background:rgba(148,163,184,0.25)"></div>';
          const t = pMax > pMin ? (v - pMin) / (pMax - pMin) : 0;
          return `<div style="background:hsl(${Math.round(130 - 130 * t)},70%,48%)"></div>`;
        })
        .join("");
      const tempColor = (t) => (t >= 40 ? "#f97316" : t >= 35 ? "#fbbf24" : "#60a5fa");
      q("hw-temps").innerHTML = slots
        .map((sl, i) => `<div style="color:${tempColor(Number(sl.temp_end_c))}">${i % 2 === 0 || slots.length <= 12 ? Math.round(Number(sl.temp_end_c)) + "°" : ""}</div>`)
        .join("");
      q("hw-lbls").innerHTML = slots
        .map((sl, i) => `<div>${i % 2 === 0 || slots.length <= 12 ? this._esc(hourOf(sl.start)) : ""}</div>`)
        .join("");
      const nextW = (plan.windows || [])[0];
      q("hw-kpis").innerHTML = [
        ["Agua ahora", `${fmt(plan.temp_now_c)} °C`],
        ["Próxima ducha", nextW ? `${String(nextW.at).slice(11, 16)} · ${fmt(nextW.predicted_c)} °C` : "—"],
        ["Con sol (24 h)", `${fmt(plan.solar_kwh)} kWh`],
        ["Con red (24 h)", `${fmt(plan.grid_kwh)} kWh`],
        ["Coste red estimado", `${fmt(plan.est_grid_cost_eur, 2)} €`],
      ]
        .map(([k, v]) => `<div class="muted">${this._esc(k)}<strong>${this._esc(v)}</strong></div>`)
        .join("");
    }
    const m = plan?.model || hw?.learner?.model;
    q("hw-model").textContent = m
      ? `Modelo aprendido del termo: ${fmt(m.power_w, 0)} W · ${fmt(m.cap_kwh_per_c, 3)} kWh/°C (${fmt(((m.power_w / 1000) / m.cap_kwh_per_c), 1)} °C/h) · pérdidas ${fmt(m.ua_w_per_k, 2)} W/K · corte termostato ${fmt(m.max_c)} °C · ambiente ${fmt(m.ambient_c)} °C`
      : "";
    const warns = [hw?.comfort_schedule_error, ...(plan?.warnings || [])].filter(Boolean);
    q("hw-warn").innerHTML = warns.map((w) => `⚠️ ${this._esc(w)}`).join("<br>");
    this._renderWeek(hw);
    q("hw-times").textContent = hw?.comfort_times ? `🗓️ Agua caliente (${src}): ${hw.comfort_times}` : "";
    this._renderAcs(hw);
  }

  // Passive hot-water (ACS) observation. Text only (textContent); never alters the plan.
  _renderAcs(hw) {
    const q = (id) => this.shadowRoot.getElementById(id);
    const box = q("hw-acs");
    if (!box) return;
    const acs = hw && typeof hw.acs === "object" ? hw.acs : null;
    if (!acs) {
      box.hidden = true;
      return;
    }
    box.hidden = false;
    const set = (id, text, cls, title) => {
      const el = q(id);
      if (!el) return;
      el.textContent = text;
      if (cls !== undefined) el.className = cls;
      if (title !== undefined) el.title = title;
    };
    const num = (v) => (v === null || v === undefined || v === "" || !Number.isFinite(Number(v)) ? null : Number(v));
    const litres = (v) => (num(v) === null ? "—" : `${Math.round(num(v))} L`);
    const deg = (v) => (num(v) === null ? "—" : `${num(v).toFixed(0)} °C`);
    const when = (iso) => {
      const d = iso ? new Date(iso) : null;
      if (!d || Number.isNaN(d.getTime())) return "—";
      const hhmm = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
      const today = new Date();
      const tomorrow = new Date(today.getFullYear(), today.getMonth(), today.getDate() + 1);
      if (d.toDateString() === today.toDateString()) return hhmm;
      if (d.toDateString() === tomorrow.toDateString()) return `mañana ${hhmm}`;
      return `${d.getDate()}/${d.getMonth() + 1} ${hhmm}`;
    };

    const rep = acs.reserve && typeof acs.reserve === "object" ? acs.reserve : {};
    const ok = rep.status === "ok";
    const res = ok && rep.reserve && typeof rep.reserve === "object" ? rep.reserve : null;
    const calib = hw?.learner?.calibration || {};
    const calibStatus = calib.status || "uncalibrated";
    const predictions = num(acs.predictions) || 0;
    const coveredDays = num(acs.covered_days) || 0;
    const MIN_DAYS = 3; // mirrors acs_demand.MIN_SAMPLE_DAYS

    // Without patterns or with poor coverage no guarantee and no "low" risk is shown.
    const limits = [];
    if (predictions === 0) limits.push("sin patrones de consumo detectados");
    if (coveredDays < MIN_DAYS) limits.push(`${coveredDays} de ${MIN_DAYS} días mínimos con cobertura completa`);
    if (calibStatus === "uncalibrated" || calibStatus === "insufficient_coverage") limits.push("termo sin calibrar");
    if (!ok) limits.push("reserva no calculada");
    else if (rep.confidence === "low") limits.push("confianza baja");
    const limited = limits.length > 0;

    const observing = acs.mode === "shadow" || rep.observational === true;
    set("hw-acs-mode", observing ? "🛡️ Observación" : "Observación", "pill shadow");
    const CONF = { high: ["Confianza alta", "optimal"], medium: ["Confianza media", "warning"], low: ["Confianza baja", "warning"] };
    let [confLabel, confCls] = ok ? CONF[rep.confidence] || ["Confianza —", ""] : ["Sin estimación", ""];
    if (ok && limited) [confLabel, confCls] = ["Confianza limitada", ""];
    set("hw-acs-conf", confLabel, `pill ${confCls}`, Array.isArray(rep.confidence_reasons) ? rep.confidence_reasons.map((r) => String(r).replace(/_/g, " ")).join(", ") : "");

    const STATUS = {
      unavailable: "No disponible",
      error: "Error de cálculo",
      no_data: "Sin temperatura",
      invalid: "Datos no válidos",
    };
    const REASON = {
      temperature_unknown: "Sin temperatura",
      invalid_time: "Hora no válida",
      invalid_target: "Objetivo no válido",
      model_missing: "Modelo del termo ausente",
      model_not_finite: "Modelo del termo incompleto",
      model_non_positive: "Modelo del termo no válido",
      model_inconsistent: "Modelo del termo incoherente",
    };
    const target = num(rep.target_c);
    if (res) {
      set("hw-acs-reserve", `≈ ${litres(res.mixed_l)}`, undefined, `Agua mezclada a ${deg(target)} con la temperatura actual (${deg(rep.temp_c)})`);
      set("hw-acs-range", `${litres(res.mixed_l_low)}–${litres(res.mixed_l_high)} a ${deg(target)}`);
    } else {
      set("hw-acs-reserve", REASON[rep.reason] || STATUS[rep.status] || "Desconocida", undefined, rep.error ? String(rep.error) : "");
      set("hw-acs-range", target === null ? "—" : `— a ${deg(target)}`);
    }

    set("hw-acs-days", `${coveredDays} (mín. ${MIN_DAYS})`, undefined, "Días completos con caudalímetro sin huecos (mínimo para detectar patrones)");

    const nd = ok && rep.next_draw && typeof rep.next_draw === "object" ? rep.next_draw : null;
    const fallback = Array.isArray(acs.next_draws) ? acs.next_draws[0] : null;
    if (nd) {
      let mark = "";
      if (!limited) mark = nd.covered ? " · suficiente" : ` · déficit ≈ ${litres(nd.deficit_mixed_l)}`;
      else if (nd.covered === false) mark = ` · posible déficit ≈ ${litres(nd.deficit_mixed_l)}`;
      // HA-local ISO, sliced like the rest of the card (browser tz may differ).
      const s = String(nd.start || "");
      const day = String(rep.generated_at || "").slice(0, 10);
      const at = s.length >= 16 ? (day && s.slice(0, 10) !== day ? `mañana ${s.slice(11, 16)}` : s.slice(11, 16)) : when(s);
      set("hw-acs-next", `${at} · ~${litres(nd.inlet_l)}${mark}`);
    } else if (fallback) {
      set("hw-acs-next", `${when(fallback.start)} · ~${litres(fallback.liters)}`);
    } else {
      set("hw-acs-next", predictions === 0 ? "Sin patrón aún" : "—");
    }

    const RISK = { low: ["Bajo", "optimal"], medium: ["Medio", "warning"], high: ["Alto", "critical"] };
    const risk = ok ? rep.risk : "unknown";
    const riskEl = q("hw-acs-risk");
    let riskText;
    let riskColor = "";
    if (!limited && RISK[risk]) {
      riskText = RISK[risk][0];
      riskColor = risk === "low" ? "#66bb6a" : risk === "medium" ? "#ffa726" : "#ef5350";
    } else if (limited && (risk === "medium" || risk === "high")) {
      riskText = `${RISK[risk][0]} (datos limitados)`;
      riskColor = risk === "medium" ? "#ffa726" : "#ef5350";
    } else {
      riskText = "Sin evaluar";
    }
    if (riskEl) {
      riskEl.textContent = riskText;
      riskEl.style.color = riskColor;
    }

    const CALIB = {
      uncalibrated: "Sin calibrar",
      learning: "Aprendiendo",
      calibrated: "Calibrado",
      insufficient_coverage: "Cobertura insuficiente",
    };
    const calibTitle = [calib.cap_source ? `origen ${calib.cap_source}` : "", calib.cap_confidence ? `confianza ${calib.cap_confidence}` : ""].filter(Boolean).join(" · ");
    set("hw-acs-calib", CALIB[calibStatus] || String(calibStatus), undefined, calibTitle);

    const note = [
      "Estimación pasiva: no modifica el plan ni enciende el termo.",
      hw?.comfort_times ? `Mandan los horarios vigentes: ${hw.comfort_times}.` : "Sin horarios de agua caliente configurados.",
    ];
    if (limited) note.push(`Datos limitados (${limits.join("; ")}): no hay garantías.`);
    if (acs.episode_open) note.push("Extracción en curso.");
    set("hw-acs-note", note.join(" "));

    const warns = [];
    if (acs.flow_fresh === false) warns.push("Caudalímetro sin datos recientes.");
    if (acs.error) warns.push(`Error del observador: ${acs.error}`);
    if (!ok && rep.status === "error") warns.push(`Reserva no calculada: ${String(rep.error || "error").replace(/_/g, " ")}`);
    if (Array.isArray(rep.warnings)) warns.push(...rep.warnings.filter(Boolean).map(String));
    set("hw-acs-warn", warns.map((w) => `⚠️ ${w}`).join("\n"));
  }

  _navigate(path) {
    window.history.pushState(null, "", path);
    window.dispatchEvent(new CustomEvent("location-changed", { detail: { replace: false } }));
  }

  _openScheduleEditor() {
    const inp = this.shadowRoot.getElementById("inp-comfort-schedule");
    const entityId = ((inp && inp.value) || this._snapshot?.config?.heater_comfort_schedule || "").trim();
    if (!entityId.startsWith("schedule.") || !this._hass?.states?.[entityId]) {
      this._navigate("/config/helpers");
      return;
    }
    // Open HA's own dialog on its settings view (where the visual week editor lives).
    const ev = new CustomEvent("hass-more-info", {
      detail: { entityId, view: "settings" },
      bubbles: true,
      composed: true,
    });
    this.dispatchEvent(ev);
    window.setTimeout(() => {
      const root = document.querySelector("home-assistant")?.shadowRoot;
      const dialog = root?.querySelector("ha-more-info-dialog");
      const opened = dialog && (dialog._entityId === entityId || dialog.entityId === entityId || dialog.open);
      if (!opened) this._navigate("/config/helpers");
    }, 400);
  }

  _renderWeek(hw) {
    const el = this.shadowRoot.getElementById("hw-week");
    if (!el) return;
    const sched = hw?.comfort_schedule || {};
    const days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"];
    const labels = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"];
    if (!hw?.comfort_source || hw.comfort_source === "texto" || !Object.keys(sched).length) {
      el.hidden = true;
      return;
    }
    el.hidden = false;
    const toMin = (t) => {
      const [h, m] = String(t || "0:0").split(":").map(Number);
      return (h || 0) * 60 + (m || 0);
    };
    const now = new Date();
    const todayIdx = (now.getDay() + 6) % 7;
    const nowPct = ((now.getHours() * 60 + now.getMinutes()) / 1440) * 100;
    const rows = days.map((d, i) => {
      const blocks = (sched[d] || []).map((b) => {
        const from = toMin(b.from);
        let to = toMin(b.to);
        if (to <= from) to = 1440;
        const temp = b.data && (b.data.temperatura ?? b.data.temperature ?? b.data.temp);
        const left = (from / 1440) * 100;
        const width = Math.max(0.8, ((to - from) / 1440) * 100);
        const label = `${String(b.from).slice(0, 5)}${temp ? " · " + temp + "°" : ""}`;
        return `<div class="wk-blk ${temp ? "hot" : ""}" style="left:${left}%;width:${width}%" title="${this._esc(label + " – " + String(b.to).slice(0, 5))}">${this._esc(label)}</div>`;
      }).join("");
      const nowMark = i === todayIdx ? `<div class="wk-now" style="left:${nowPct}%"></div>` : "";
      return `<div class="wk-row"><div class="wk-day ${i === todayIdx ? "today" : ""}">${labels[i]}</div><div class="wk-track">${blocks}${nowMark}</div></div>`;
    }).join("");
    const ticks = [0, 6, 12, 18, 24].map((h) => `<span style="position:absolute;left:${(h / 24) * 100}%;transform:translateX(${h === 24 ? "-100%" : h === 0 ? "0" : "-50%"})">${h}h</span>`).join("");
    el.innerHTML = `<div class="row" style="justify-content:space-between;margin-bottom:6px"><strong style="font-size:13px">🗓️ Semana de agua caliente</strong><span class="muted" style="font-size:12px">✏️ Pulsa para editar</span></div>${rows}<div class="wk-hours"><div></div><div>${ticks}</div></div>`;
  }

  _renderScan() {
    const el = this.shadowRoot.getElementById("scan-results");
    if (!el) return;
    const roleMeta = {
      solar_power: ["☀️", "Potencia solar"],
      grid_power: ["🔌", "Potencia red"],
      battery_power: ["⚡", "Potencia batería"],
      battery_soc: ["🔋", "Batería (SoC)"],
      house_power: ["🏠", "Consumo casa"],
      ev_soc: ["🚗", "SoC vehículo"],
      ev_plugged: ["🔗", "VE conectado"],
      ev_charging: ["⚡", "VE cargando"],
      ev_power: ["🔌", "Potencia VE"],
      ev_amps_setpoint: ["🎚️", "Consigna A VE"],
      ev_min_amps: ["⏱️", "Amperios mín. VE"],
      ev_max_amps_entity: ["🚀", "Amperios máx. VE"],
      heater_switch: ["🚿", "Termo (switch)"],
      heater_power: ["⚡", "Potencia termo"],
      heater_temp: ["🌡️", "Temp. termo"],
      shower_flow: ["💧", "Caudal termo"],
      pool_switch: ["🏊", "Depuradora (switch)"],
      pool_minutes_today: ["🌊", "Depuradora (min)"],
      weather: ["🌤️", "Clima"],
      solar_forecast_tomorrow: ["📊", "Previsión solar"],
    };
    const tsEl = this.shadowRoot.getElementById("cfg-last-scan");
    if (tsEl && this._scan) {
      const nowStr = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      tsEl.textContent = `🟢 Último escaneo: hoy, ${nowStr}`;
    }
    const roles = this._scan?.roles || {};
    const items = Object.entries(roles);
    if (!items.length) {
      el.innerHTML = '<div class="muted">Pulsa «Escanear entidades HA» para comprobar las entidades vinculadas en vivo.</div>';
      return;
    }
    const rows = items
      .map(([k, v]) => {
        const [ico, lbl] = roleMeta[k] || ["🔹", k];
        const liveStr = String(v.live ?? "—");
        const isOff = liveStr.toLowerCase() === "off";
        const pillCls = v.status === "ok" ? (isOff ? "off" : "ok") : "warn";
        const pillTxt = v.status === "ok" ? (isOff ? "⚪ Off" : "🟢 OK") : "⚠️ Revisar";
        return `<tr>
          <td><span>${ico}</span> <strong>${this._esc(lbl)}</strong></td>
          <td class="ha-ent-id" title="${this._esc(v.selected || "")}">${this._esc(v.selected || "No encontrada")}</td>
          <td><span class="st-pill ${pillCls}">${pillTxt}</span></td>
          <td><strong>${this._esc(liveStr)}</strong></td>
        </tr>`;
      })
      .join("");
    el.innerHTML = `<table class="ha-table">
      <thead><tr><th>Rol / Función</th><th>Entidad</th><th>Estado</th><th>Valor actual</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>`;
  }

  _syncConfigInputs(force = false) {
    const cfg = this._snapshot?.config || {};
    this.shadowRoot.querySelectorAll("[data-cfg]").forEach((el) => {
      const key = el.dataset.cfg;
      if (!force && (this._dirty || this.shadowRoot.activeElement === el)) return;
      if (key in this._draft && !force) return;
      if (cfg[key] !== undefined) {
        if (el.type === "checkbox") {
          el.checked = Boolean(cfg[key]);
        } else if (String(el.value) !== String(cfg[key])) {
          el.value = cfg[key];
        }
      }
    });
  }

  _priorityState() {
    const d = this._snapshot || {}, s = d.snapshot || {}, p = d.plan || {}, c = d.config || {};
    const labels = { ev: "Coche", heater: "Termo", pool: "Depuradora" };
    const order = Array.isArray(c.priority_order) ? c.priority_order : [];
    const valid = order.length === 4 && order[0] === "house" &&
      Object.keys(labels).every(id => order.includes(id));
    const active = id => d.load_modes?.[id] === "active" && !c.blocked_loads?.includes(id) &&
      !d.conflicts?.some(x => x.load === id) &&
      (id !== "heater" || c.heater_enabled !== false) &&
      (id !== "pool" || (c.pool_enabled !== false && s.pool_in_season !== false));
    const force = d.mode === "force_ev";
    const auto = ["auto_solar", "auto_ev_modulated"].includes(d.mode);
    const ready = this._isAdmin() && !this._priorityBusy && !!d.entry_id &&
      (!this._selectedEntryId || this._selectedEntryId === d.entry_id);
    const manualPause = p.ev_paused && !p.ev_pause_owned;
    // A timed override entered from untimed force would restore force at expiry.
    const timed = force && Date.parse(p.ev_commitment?.boost_until || "") > Date.now();
    const eligible = ready && (auto || timed) && active("ev") && s.ev_connected &&
      !manualPause && !p.degraded && p.safety_state === "normal" &&
      !["external_override", "quarantined", "blocked",
        "ev_telemetry_stale", "ev_pilot_fault", "ev_pilot_unverified"].includes(p.ev_wait_reason);
    const target = Number(this.shadowRoot.getElementById("soc-target").value || 80);
    const canTarget = eligible && target !== s.ev_session_target && s.ev_pause_ready &&
      s.ev_soc_ready && s.ev_soc != null && target > s.ev_soc &&
      Number.isInteger(target) && target >= 20 && target <= 100;
    const canBoost = eligible && !s.ev_session_target && p.ev_wait_reason !== "target_soc_reached" &&
      (s.ev_soc == null || c.ev_target_soc == null || s.ev_soc < c.ev_target_soc);
    return { d, s, p, c, labels, order, valid, active, force, timed, auto, ready, manualPause, canBoost, canTarget, target };
  }

  async _priorityAction(action) {
    const { d, order, valid, active, force, auto, ready, canBoost } = this._priorityState();
    if (!ready) return;
    let service = "override_load", payload;
    if (action === "target") {
      const { canTarget, target } = this._priorityState();
      if (!canTarget) return;
      payload = { load_id: "ev", action: "charge_now", duration_minutes: 480, target_soc: target };
    } else if (action === "boost") {
      const minutes = Number(this.shadowRoot.getElementById("quick-duration").value);
      if (!canBoost || ![30, 60, 120, 240].includes(minutes)) return;
      payload = { load_id: "ev", action: "charge_now", duration_minutes: minutes };
    } else if (action === "auto") {
      if (!force && !d.snapshot?.ev_session_target) return;
      payload = { load_id: "ev", action: "auto" };
    } else {
      if (!valid || !["ev", "heater", "pool"].includes(action) || !active(action) ||
          !(auto || force) || order[1] === action) return;
      service = "set_priorities";
      payload = { priority_order: ["house", action, ...order.slice(1).filter(id => id !== action)] };
    }
    const epoch = this._entryEpoch;
    this._priorityBusy = true;
    this._schedulePatch();
    try {
      const ok = await this._callService(service, { ...payload, config_entry_id: d.entry_id });
      if (ok && epoch === this._entryEpoch) {
        this._showToast(service === "set_priorities" ? "Orden solar guardado" :
          action === "auto" ? "Fin de la carga máxima solicitado" : "Carga máxima solicitada");
      }
    } finally {
      this._priorityBusy = false;
      this._schedulePatch();
    }
  }

  _patchPriority(q, setTxt) {
    const { d, s, p, labels, order, valid, active, force, timed, auto, ready, manualPause, canBoost } = this._priorityState();
    setTxt("quick-power", this._fmtW(s.ev_power_w));
    let status = !s.ev_connected ? "Coche desconectado" : manualPause ? "Pausa manual" :
      !active("ev") ? "Control del coche inactivo" : auto ? "Carga solar automática" : "Modo " + d.mode;
    if (force) {
      const end = Date.parse(p.ev_commitment?.boost_until || "");
      const until = timed ? new Date(end).toLocaleTimeString("es-ES",
        {hour:"2-digit", minute:"2-digit", timeZone:this._hass?.config?.time_zone}) : null;
      status = "Carga máxima" + (until ? " hasta las " + until : " · sin temporizador") +
        (!s.ev_connected ? " · desconectado" : manualPause ? " · pausa manual" :
          s.ev_power_w > 50 ? " · cargando" : " · en espera");
    }
    setTxt("quick-status", status);
    setTxt("force-option", timed ? "🚗 Carga máxima temporizada" : "🚗 Carga máxima sin temporizador");
    q("quick-duration").hidden = q("btn-ev-boost").hidden = force && !timed;
    q("quick-duration").disabled = !canBoost;
    q("btn-ev-boost").disabled = !canBoost;
    setTxt("btn-ev-boost", force ? "Reiniciar plazo" : "Carga máxima");
    const { target, canTarget } = this._priorityState();
    const session = s.ev_session_target;
    setTxt("soc-value", target + " %");
    setTxt("soc-start", (timed ? "Ajustar objetivo al " : "Cargar hasta ") + target + " %");
    q("soc-target").disabled = !ready || (!!session && !timed);
    q("soc-target").hidden = q("soc-start").hidden = !!session && !timed;
    q("soc-start").disabled = !canTarget;
    const info = s.ev_target_hold || (session ? "Objetivo activo del " + session + " %. Ajustarlo conserva el plazo." :
      !s.ev_connected ? "Conecta el coche para cargar por porcentaje." :
      !s.ev_soc_ready ? "Esperando una lectura reciente del BYD." :
      !s.ev_pause_ready ? "Pausa del cargador no disponible." :
      timed ? "Añadir un objetivo conserva el plazo actual." :
      !auto ? "Vuelve a automático para elegir un objetivo." :
      target <= s.ev_soc ? "Elige un porcentaje superior al actual." :
      "Carga máxima hasta el objetivo, con límite de 8 h. El BYD puede informar con retraso.");
    setTxt("soc-info", (s.ev_soc_ready ? "BYD " + s.ev_soc + " % · " : "") + info);
    if (session) q("btn-ev-boost").hidden = q("quick-duration").hidden = true;
    q("btn-ev-auto").hidden = !force && !session;
    q("btn-ev-auto").disabled = !ready || (!force && !session);
    setTxt("quick-source", force ?
      "Consumo de red " + this._fmtW(s.grid_w == null ? null : Math.max(0, s.grid_w)) +
      " · Batería de casa " + (s.battery_soc ?? "—") + "% · " +
      (s.battery_w == null ? "sin lectura" : s.battery_w === 0 ? "en reposo" :
        (s.battery_w > 0 ? "entrega " : "recibe ") + this._fmtW(Math.abs(s.battery_w))) :
      "La carga máxima puede usar red y batería de casa. Reduce potencia al acercarse a la reserva y respeta el horario de agua caliente.");
    const notices = [];
    const floor = p.ev_battery_soc_floor ?? d.config?.ev_battery_soc_floor;
    const reserve = "Reserva de casa" + (floor != null ? " del " + floor + " %" : "");
    if (force && s.ev_connected && !manualPause) {
      if (p.ev_reserve_action === "force_ev_reserve_solar")
        notices.push(reserve + ". Carga limitada al excedente solar para evitar la descarga.");
      if (p.ev_reserve_action === "force_ev_reserve_grid")
        notices.push(reserve + ". Red permitida mientras la batería no entregue potencia.");
      if (p.ev_reserve_action === "ev_reserve_telemetry_missing")
        notices.push("Lectura de batería no fiable. Subidas bloqueadas.");
    }
    if (force && !timed) notices.push("Vuelve a automático para iniciar una carga con temporizador.");
    if (s.ev_connected && s.ev_soc == null) notices.push("BYD sin datos. No se puede verificar el objetivo de carga.");
    if (p.ev_wait_reason === "comfort_heater_priority") notices.push("Tiene prioridad el horario de agua caliente.");
    if (p.degraded) notices.push("Mediciones incompletas. No se puede iniciar la carga máxima.");
    if (force && !manualPause && s.ev_connected && s.ev_power_w <= 50 && p.why_by_device?.ev)
      notices.push(p.why_by_device.ev);
    q("quick-warn").hidden = !notices.length;
    setTxt("quick-warn", notices.join(" "));
    setTxt("quick-order", valid ? "Casa → " + order.slice(1).map(id => labels[id]).join(" → ") : "Orden no disponible");
    for (const id of Object.keys(labels)) {
      const btn = q("first-" + id);
      btn.setAttribute("aria-pressed", String(valid && order[1] === id));
      btn.disabled = !ready || !valid || !active(id) || !(auto || force) || order[1] === id;
    }
    const disabled = Object.keys(labels).filter(id => !active(id)).map(id => labels[id]);
    setTxt("quick-note", (force ? "El orden se aplicará cuando termine la carga máxima. " :
      "Elige quién recibe primero el excedente después de la casa. ") +
      "Se guarda hasta que lo cambies. " + (disabled.length ? "Sin control activo · " + disabled.join(", ") : ""));
  }

  _schedulePatch() {
    if (this._rafPending) return;
    this._rafPending = true;
    this._rafId = window.requestAnimationFrame(() => {
      this._rafPending = false;
      this._rafId = null;
      this._patchDOM();
    });
  }

  _patchDOM() {
    const d = this._snapshot;
    if (!d) return;
    const p = d.plan || {};
    const s = d.snapshot || {};
    const isAdmin = this._isAdmin();
    const q = (id) => this.shadowRoot.getElementById(id);
    const setTxt = (id, v) => {
      const el = q(id);
      if (el && el.textContent !== String(v)) el.textContent = String(v);
    };

    this._patchPriority(q, setTxt);
    q("view-status").hidden = this._tab !== "status";
    q("view-config").hidden = this._tab !== "config";
    q("tab-btn-status").classList.toggle("active", this._tab === "status");
    q("tab-btn-config").classList.toggle("active", this._tab === "config");
    q("shadow-banner").hidden = d.mode !== "observing";
    q("alerts-drawer").hidden = !this._alertsOpen;
    q("btn-alerts").setAttribute("aria-expanded", String(this._alertsOpen));
    q("config-readonly-banner").hidden = isAdmin;

    const entries = d.entries || [];
    const selEntry = q("sel-entry");
    if (selEntry) {
      selEntry.hidden = entries.length <= 1;
      if (entries.length > 1) {
        const key = entries.map((e) => `${e.entry_id}:${e.title || e.entry_id}`).join("|");
        if (selEntry.dataset.key !== key) {
          selEntry.dataset.key = key;
          selEntry.innerHTML = entries
            .map((e) => `<option value="${this._esc(e.entry_id)}">${this._esc(e.title || e.entry_id)}</option>`)
            .join("");
        }
        const activeId = this._selectedEntryId || d.entry_id || "";
        if (activeId && selEntry.value !== activeId) {
          selEntry.value = activeId;
        }
      }
    }

    const tl = p.traffic_light || "shadow";
    const tlEl = q("hdr-tl");
    tlEl.className = `pill ${tl}`;
    setTxt("hdr-tl", tl.toUpperCase());
    const manualUntilTxt =
      d.mode === "manual_total" && d.manual_total_until
        ? ` (hasta ${String(d.manual_total_until).slice(11, 16)})`
        : "";
    setTxt(
      "hdr-mode",
      d.mode === "observing"
        ? "🛡️ MODO SOMBRA"
        : d.mode === "manual_total"
        ? `⏸️ MANUAL TOTAL${manualUntilTxt}`
        : `⚡ ${(d.mode || "").toUpperCase()}`
    );
    setTxt("hdr-icp-txt", `Margen ICP: ${p.icp_headroom_w !== null && p.icp_headroom_w !== undefined ? this._fmtW(p.icp_headroom_w) : "no disponible"}`);
    const icpPct = p.icp_load_ratio_pct ?? 0;
    const bar = q("hdr-icp-bar");
    bar.style.width = `${Math.min(100, icpPct)}%`;
    bar.className = `icp-fill ${icpPct >= 90 ? "crit" : icpPct >= 75 ? "warn" : ""}`;
    const alerts = p.alerts || [];
    setTxt("hdr-alert-cnt", alerts.length);
    const alertsListEl = q("alerts-list");
    if (alertsListEl) {
      alertsListEl.innerHTML = alerts.length
        ? alerts
            .map((a) => {
              const sev = a.severity === "critical" ? "critical" : a.severity === "warning" ? "warning" : "shadow";
              return `<div class="load-row"><div><span class="pill ${sev}">${this._esc(a.severity || "info")}</span> <strong>${this._esc(a.title || a.alert_id || "Alerta")}</strong><div class="muted">${this._esc(a.detail || "")}</div></div></div>`;
            })
            .join("")
        : '<div class="muted">Sin alertas activas.</div>';
    }

    const isEn = this._isEn();
    setTxt("st-headline", p.human_headline || "—");
    q("st-washer").hidden = !p.washer_suggestion;
    if (p.washer_suggestion) setTxt("st-washer", `🧺 ${p.washer_suggestion}`);
    q("st-storm").hidden = !p.storm_alert;
    const telStatus = s.telemetry_status || p.telemetry_status || "ok";
    const telEl = q("st-telemetry-status");
    if (telEl) {
      if (telStatus === "cloud_fallback") {
        telEl.hidden = false;
        telEl.className = "pill warning";
        telEl.textContent = isEn
          ? "☁️ Cloud fallback: starts blocked"
          : "☁️ Datos de la nube: arranques bloqueados";
      } else if (telStatus === "degraded") {
        telEl.hidden = false;
        telEl.className = "pill critical";
        telEl.textContent = isEn
          ? "⚠️ Degraded telemetry: starts frozen"
          : "⚠️ Telemetría degradada: arranques congelados";
      } else {
        telEl.hidden = true;
      }
    }
    q("st-bat-advice").hidden = !p.battery_advice;
    if (p.battery_advice) setTxt("st-bat-advice", `🔋 ${p.battery_advice}`);
    q("st-climate-advice").hidden = !p.climate_advice;
    if (p.climate_advice) setTxt("st-climate-advice", `❄️ ${p.climate_advice}`);
    const wErrEl = q("st-weather-error");
    if (wErrEl) {
      if (s.weather_fetch_failed) {
        const since = s.weather_last_error_at ? String(s.weather_last_error_at).slice(0, 16).replace("T", " ") : "—";
        const retry = s.weather_next_retry_at ? String(s.weather_next_retry_at).slice(0, 16).replace("T", " ") : "—";
        const errTxt = s.weather_last_error ? ` (${s.weather_last_error})` : "";
        const fails = s.weather_failures || 1;
        wErrEl.hidden = false;
        wErrEl.textContent = isEn
          ? `🌦️ Weather fetch failing (${fails}x) since ${since}, next retry ${retry}${errTxt}`
          : `🌦️ Previsión meteorológica fallando (${fails}x) desde ${since}, próximo reintento ${retry}${errTxt}`;
      } else {
        wErrEl.hidden = true;
      }
    }

    q("byd-nag-banner").hidden = !p.byd_unplugged_surplus_alert;
    if (p.byd_unplugged_surplus_alert) {
      setTxt("byd-nag-detail", `SoC ${s.ev_soc ?? "—"}% · Excedente libre ${this._fmtW(p.usable_surplus_w)}`);
    }

    setTxt("val-solar", this._fmtW(s.solar_w));
    setTxt("fr-solar", this._fmtFresh((p.freshness_by_source || {}).modbus_solar));
    setTxt("val-house", this._fmtW(s.house_w));
    const gridDir = s.grid_w === null || s.grid_w === undefined ? "—" : s.grid_w > 20 ? `Importa ${this._fmtW(s.grid_w)}` : s.grid_w < -20 ? `Exporta ${this._fmtW(-s.grid_w)}` : "0 W";
    setTxt("val-grid", gridDir);
    setTxt("fr-grid", this._fmtFresh((p.freshness_by_source || {}).modbus_grid));
    setTxt("val-batsoc", s.battery_soc ?? "—");
    const batDir = s.battery_w === null || s.battery_w === undefined ? "—" : s.battery_w < -20 ? `Carga ${this._fmtW(-s.battery_w)}` : s.battery_w > 20 ? `Descarga ${this._fmtW(s.battery_w)}` : "Reposo";
    setTxt("val-bat", batDir);

    const setFlow = (lineId, chevId, lblId, w, text, rev = false) => {
      const line = q(lineId);
      const chev = q(chevId);
      const lbl = q(lblId);
      const mag = Math.abs(w || 0);
      const idle = !(mag > 50);
      const dur = Math.max(0.4, Math.min(2.8, 2.8 / (1 + mag / 1200))).toFixed(2);
      if (line) {
        line.classList.toggle("idle", idle);
        line.style.strokeWidth = idle ? "1.5" : String(Math.min(4.5, 1.8 + mag / 1400).toFixed(1));
      }
      if (chev) {
        chev.classList.toggle("idle", idle);
        chev.classList.toggle("rev", Boolean(rev));
        chev.style.setProperty?.("--dur", `${dur}s`);
      }
      if (lbl) {
        lbl.textContent = text;
        lbl.classList.toggle("idle", idle);
      }
    };

    setFlow("svg-l-solar", "svg-c-solar", "svg-t-solar", s.solar_w, this._fmtW(s.solar_w));
    const batW = s.battery_w || 0;
    const batTxt = s.battery_w === null || s.battery_w === undefined ? "—" : batW < -50 ? `← ${this._fmtW(-batW)}` : batW > 50 ? `${this._fmtW(batW)} →` : this._fmtW(batW);
    setFlow("svg-l-bat", "svg-c-bat", "svg-t-bat", batW, batTxt, batW < 0);
    const gW = s.grid_w || 0;
    const gTxt = s.grid_w === null || s.grid_w === undefined ? "—" : gW < -50 ? `${this._fmtW(-gW)} →` : gW > 50 ? `← ${this._fmtW(gW)}` : this._fmtW(gW);
    setFlow("svg-l-grid", "svg-c-grid", "svg-t-grid", gW, gTxt, gW > 0);
    setFlow("svg-l-ev", "svg-c-ev", "svg-t-ev", s.ev_power_w, this._fmtW(s.ev_power_w));
    setFlow("svg-l-heater", "svg-c-heater", "svg-t-heater", s.heater_power_w, this._fmtW(s.heater_power_w));
    setTxt("svg-n-solar", this._fmtW(s.solar_w));
    setTxt("svg-n-house", this._fmtW(s.house_w));
    setTxt("svg-n-grid", this._fmtW(Math.abs(gW)));
    setTxt("svg-n-bat", s.battery_soc !== null && s.battery_soc !== undefined ? `${s.battery_soc}%` : "—");
    setTxt("svg-n-ev", s.ev_soc !== null && s.ev_soc !== undefined ? `${s.ev_soc}%` : "—");
    setTxt("svg-n-heater", s.heater_temp_c !== null && s.heater_temp_c !== undefined ? `${Number(s.heater_temp_c).toFixed(1)} °C` : "—");
    const evBar = q("ev-soc-bar");
    if (evBar) evBar.style.width = `${Math.min(100, Math.max(0, Number(s.ev_soc || 0)))}%`;
    const semTmw = s.solar_forecast_tomorrow_kwh ?? "—";
    const socFlr = (d.config || {}).house_soc_floor ?? 20;
    const evSocFlr = (d.config || {}).ev_battery_soc_floor ?? 10;
    const socSrc = p.battery_soc_source || s.battery_soc_source || "none";
    const socScale = p.battery_soc_scale || (d.config || {}).battery_soc_scale || "configured";
    setTxt("st-hero-sub", `🍃 Previsión mañana: ${semTmw} kWh · Reserva VE: ${evSocFlr}% · Suelo carga: ${socFlr}% · SoC: ${socSrc} (${socScale})`);

    setTxt("val-termo-temp", s.heater_temp_c !== null && s.heater_temp_c !== undefined ? Number(s.heater_temp_c).toFixed(1) : "—");
    setTxt("val-termo-pwr", p.heater_thermostat_idle ? "Reposo termostato" : this._fmtW(s.heater_power_w));
    setTxt("badge-termo-state", p.shower_veto_active ? "🚿 Ducha / Veto" : p.extra_shower_active ? "🚿 Ducha extra" : s.heater_on ? "ON" : "OFF");
    const hLoad = (p.flex_loads || []).find((x) => x.load_id === "heater");
    setTxt("val-termo-reason", hLoad?.reason || "—");
    const pLoad = (p.flex_loads || []).find((x) => x.load_id === "pool");
    const poolOvr = q("val-pool-override");
    if (poolOvr) {
      poolOvr.hidden = !pLoad?.override_until;
      poolOvr.textContent = pLoad?.override_until ? pLoad.reason : "";
    }

    setTxt("val-ev-soc", s.ev_soc ?? "—");
    setTxt("val-ev-pwr", this._fmtW(s.ev_power_w));
    setTxt("val-ev-amps", s.ev_current_a ?? "—");
    setTxt("badge-ev-mode", (d.load_modes || {}).ev || "observing");
    setTxt("val-ev-reason", (p.why_by_device || {}).ev || "—");
    setTxt("val-night", `Estado: ${s.ev_night_charge?.detail || "—"}`);
    const assistParts = [
      p.ev_reserve_action === "force_ev_reserve_solar" ? "Reserva de casa · Solo excedente" :
      d.mode === "force_ev" ? "Carga máxima con red autorizada" : `Apoyo red: ${p.ev_grid_assist_status || "disabled"}${p.ev_grid_assist_w > 0 ? ` (${this._fmtW(p.ev_grid_assist_w)})` : ""}`,
      `Apoyo automático de red hoy: ${Number(p.ev_grid_assist_today_wh || 0).toFixed(0)} Wh`,
    ];
    if (p.ev_solar_fraction_today_pct !== null && p.ev_solar_fraction_today_pct !== undefined) {
      assistParts.push(`Solar VE hoy: ${Number(p.ev_solar_fraction_today_pct).toFixed(0)}%`);
    }
    if (p.ev_wait_reason) {
      assistParts.push(`Estado: ${p.ev_wait_reason}`);
    }
    const shDiffs = p.shadow_comparison?.shadow_active ? (p.shadow_comparison.differences || []) : [];
    if (shDiffs.length) {
      assistParts.push(`Sombra vs vivo: ${shDiffs.join("; ")}`);
    }
    setTxt("val-ev-assist", assistParts.join(" · "));

    const cfg = d.config || {};
    const poolInSeason = p.pool_in_season !== false && s.pool_in_season !== false;
    setTxt("val-pool-min", s.pool_minutes_today ?? 0);
    setTxt("val-pool-max", s.pool_daily_max_minutes ?? 360);
    const poolBadge = q("badge-pool-mode");
    if (poolBadge) {
      poolBadge.className = "pill";
      poolBadge.textContent = !poolInSeason
        ? isEn
          ? "out of season"
          : "fuera de temporada"
        : (d.load_modes || {}).pool || "observing";
    }
    const poolPct = poolInSeason
      ? Math.min(100, ((s.pool_minutes_today || 0) / Math.max(1, s.pool_daily_max_minutes || 360)) * 100)
      : 0;
    q("pool-bar").style.width = `${poolPct}%`;
    const poolSeasonEl = q("val-pool-season");
    if (poolSeasonEl) {
      if (!poolInSeason || cfg.pool_season_enabled) {
        const wStart = cfg.pool_season_start || "05-01";
        const wEnd = cfg.pool_season_end || "09-30";
        poolSeasonEl.hidden = false;
        poolSeasonEl.textContent = isEn
          ? `Season window: ${wStart} → ${wEnd}`
          : `Temporada: ${wStart} → ${wEnd}`;
      } else {
        poolSeasonEl.hidden = true;
      }
    }

    const fmtEurPair = (today, month) =>
      today !== null && today !== undefined
        ? `${Number(today).toFixed(2)} € / ${Number(month || 0).toFixed(2)} €`
        : "Sin tarifa";
    setTxt("val-savings", fmtEurPair(p.estimated_savings_today_eur, p.estimated_savings_month_eur));
    setTxt("val-import-cost", fmtEurPair(p.grid_import_cost_today_eur, p.grid_import_cost_month_eur));
    setTxt("val-export-rev", fmtEurPair(p.grid_export_revenue_today_eur, p.grid_export_revenue_month_eur));
    setTxt("val-net-cost", fmtEurPair(p.net_cost_today_eur, p.net_cost_month_eur));
    setTxt("val-cloud-pocket", Number(p.cloud_pocket_used_kwh_today || 0).toFixed(2));
    setTxt("val-sem-tmw", s.solar_forecast_tomorrow_kwh ?? "—");
    setTxt("bb-count", (d.blackbox || []).length);

    this._renderHourlyPlan(d.hourly_plan);
    this._renderHeaterPlan(d.heater_plan, d.load_modes || {});

    // Forecast strip & SEM bars
    const fc = s.weather_daily_forecast || [];
    const condIcon = (c) => {
      const lc = String(c || "").toLowerCase();
      if (lc.includes("rain") || lc.includes("lluv") || lc.includes("pouring")) return "🌧️";
      if (lc.includes("storm") || lc.includes("lightning") || lc.includes("torment")) return "⛈️";
      if (lc.includes("cloud") || lc.includes("nubl") || lc.includes("overcast")) return "⛅";
      if (lc.includes("partly") || lc.includes("parcial")) return "🌤️";
      return "☀️";
    };
    q("fc-strip").innerHTML = fc.length
      ? fc
          .slice(0, 5)
          .map(
            (day, idx) =>
              `<div class="fc-day ${idx === 0 ? "today" : ""}"><strong>${this._esc((day.datetime || "").slice(0, 10))}</strong><div class="muted">${this._esc(day.condition || "—")}</div><div class="fc-ico">${condIcon(day.condition)}</div><strong>${this._esc(day.templow ?? "—")}° / ${this._esc(day.temperature ?? "—")}°</strong></div>`
          )
          .join("")
      : '<div class="muted">Sin previsión diaria cacheada aún.</div>';

    const semChart = q("sem-bars-chart");
    const semLbls = q("sem-bars-lbls");
    if (semChart && semLbls) {
      const baseKwh = Number(s.solar_forecast_tomorrow_kwh) || 14;
      const daysSrc = fc.length ? fc.slice(0, 5) : [{ datetime: "Día 1" }, { datetime: "Día 2" }, { datetime: "Día 3" }, { datetime: "Día 4" }, { datetime: "Día 5" }];
      const bars = daysSrc.map((day, idx) => {
        const lc = String(day.condition || "").toLowerCase();
        const factor = idx === 1 ? 1.0 : lc.includes("rain") ? 0.55 : lc.includes("cloud") ? 0.78 : 1.05;
        const kwh = Math.max(2, +(baseKwh * factor).toFixed(1));
        const pct = Math.min(100, Math.round((kwh / 22) * 100));
        const lbl = String(day.datetime || "").slice(5, 10) || `D+${idx}`;
        return { kwh, pct, lbl };
      });
      semChart.innerHTML = bars
        .map((b) => `<div class="sem-col"><span class="muted" style="font-size:10px">${b.kwh}</span><div class="sem-bar" style="height:${b.pct}%"></div></div>`)
        .join("");
      semLbls.innerHTML = bars.map((b) => `<div>${this._esc(b.lbl)}</div>`).join("");
    }

    // Granular loads list in Config (only update if not focused inside)
    const lm = d.load_modes || { pool: "observing", heater: "observing", ev: "observing" };
    const conflicts = d.conflicts || [];
    const glEl = q("granular-loads-list");
    if (glEl && !this.shadowRoot.activeElement?.closest("#granular-loads-list")) {
      const meta = {
        pool: ["🏊", "Depuradora"],
        heater: ["🚿", "Termo eléctrico"],
        ev: ["🚗", "Vehículo eléctrico"],
      };
      glEl.innerHTML = ["pool", "heater", "ev"]
        .map((lid) => {
          const mode = lm[lid] || "observing";
          const isActive = mode === "active";
          const c = conflicts.find((x) => x.load === lid);
          const [ico, label] = meta[lid];
          const subTxt = c ? `🔒 Conflicto: ${this._esc(c.entity_id)}` : "Sin conflictos detectados";
          const nextMode = isActive ? "observing" : "active";
          return `<div class="load-card-row">
            <div class="load-card-left">
              <div class="load-ico">${ico}</div>
              <div>
                <strong>${label}</strong>
                <div class="load-sub">${subTxt}</div>
              </div>
            </div>
            <div class="row">
              <span class="badge-mode ${isActive ? "active" : ""}">${isActive ? "Activo" : "Observación"}</span>
              <button type="button" class="sw-toggle ${isActive ? "on" : ""} btn-lm" data-lid="${lid}" data-mode="${nextMode}" aria-label="Alternar ${label}" ${(!isAdmin || (!isActive && c)) ? "disabled" : ""}></button>
            </div>
          </div>`;
        })
        .join("");
      glEl.querySelectorAll(".btn-lm").forEach((b) => {
        b.addEventListener("click", () => this._callService("set_load_mode", { load_id: b.dataset.lid, mode: b.dataset.mode }));
      });
    }

    this.shadowRoot.querySelectorAll(".mode-card[data-gmode]").forEach((btn) => {
      const active = btn.dataset.gmode === d.mode;
      btn.classList.toggle("active", active);
      btn.disabled = !isAdmin;
      const chk = btn.querySelector(".mc-chk");
      if (chk) chk.textContent = active ? "✔" : "";
    });

    if (q("sel-global-mode") && this.shadowRoot.activeElement !== q("sel-global-mode")) {
      q("sel-global-mode").value = d.mode;
    }
    const cPow = Number(this._draft.contracted_power_w ?? cfg.contracted_power_w ?? 5750);
    const iMrg = Number(this._draft.icp_margin_w ?? cfg.icp_margin_w ?? 500);
    const tMod = this._draft.tariff_mode ?? cfg.tariff_mode ?? "manual_20td";
    const tLbl = tMod === "sensor" ? "Sensor HA" : tMod === "conservative" ? "Conservador" : "Manual 2.0TD";
    setTxt("cfg-tariff-summary-txt", `Potencia efectiva: ${Math.max(0, (Number(this._draft.icp_continuous_w ?? cfg.icp_continuous_w) || cPow) - iMrg).toLocaleString("es-ES")} W · Límite ICP: ${cPow.toLocaleString("es-ES")} W · Tarifa: ${tLbl}`);
    if (!this._scan) {
      this._renderScan();
    }
    for (const id of ["btn-manual-total", "btn-extra-shower", "btn-mute-byd", "btn-scan-entities", "btn-validate-cfg", "btn-cancel-draft", "btn-save-draft", "sel-global-mode"]) {
      const el = q(id);
      if (el) el.disabled = !isAdmin;
    }
    const passive = d.mode === "observing" || d.mode === "manual_total";
    this.shadowRoot.querySelectorAll("[data-ovr]").forEach((el) => {
      // In shadow the order would only be simulated: do not offer it.
      const shadow = passive || (d.load_modes || {})[el.dataset.ovr] !== "active";
      el.disabled = !isAdmin || (shadow && el.dataset.act !== "auto");
      el.title = shadow ? "La carga está en modo Sombra: el orquestador no la controla." : "";
    });
    this.shadowRoot.querySelectorAll("[data-cfg]").forEach((el) => {
      el.disabled = !isAdmin;
    });
    this._syncConfigInputs(false);
    if (this._bbOpen) this._refreshBlackbox();
  }
}

// A reload can serve this file twice in the same page.
if (!customElements.get("solar-orchestrator-panel")) {
  customElements.define("solar-orchestrator-panel", SolarOrchestratorPanel);
}
