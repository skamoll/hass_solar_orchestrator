"""Passive ACS (hot water) block in the heater card of the sidebar panel."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

PANEL_JS = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "hass_solar_orchestrator"
    / "frontend"
    / "solar-orchestrator-panel.js"
)

HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

class FakeEl {
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase();
    this.listeners = {};
    this.style = {};
    this.dataset = {};
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.textContent = "";
    this.className = "";
    this.title = "";
    this._innerHTML = "";
    this.id = "";
    this.classList = { toggle: () => {}, contains: () => false };
  }
  set innerHTML(v) {
    this._innerHTML = String(v);
    this._byId = new Map();
    const re = /<([a-z0-9-]+)\b([^>]*)>/gi;
    let m;
    while ((m = re.exec(this._innerHTML))) {
      const idM = /\bid="([^"]+)"/.exec(m[2]);
      if (idM) {
        const el = new FakeEl(m[1]);
        el.id = idM[1];
        el.hidden = /\shidden(\s|$|=)/.test(m[2]);
        this._byId.set(el.id, el);
      }
    }
  }
  get innerHTML() { return this._innerHTML; }
  getElementById(id) { return this._byId ? (this._byId.get(id) || null) : null; }
  querySelectorAll() { return []; }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  setAttribute() {}
  closest() { return null; }
}

class FakeHTMLElement {
  constructor() {
    this.isConnected = true;
    this.shadowRoot = new FakeEl("shadow-root");
    this.shadowRoot.activeElement = null;
  }
  attachShadow() { return this.shadowRoot; }
}

const defined = {};
const sandbox = {
  HTMLElement: FakeHTMLElement,
  customElements: { define: (name, cls) => { defined[name] = cls; } },
  window: {
    location: { hash: "" },
    setInterval: () => 1, clearInterval: () => {},
    setTimeout: () => 1, clearTimeout: () => {},
    requestAnimationFrame: (fn) => { fn(); return 1; }, cancelAnimationFrame: () => {},
    addEventListener: () => {}, removeEventListener: () => {},
  },
  document: {
    hidden: false, addEventListener: () => {}, removeEventListener: () => {},
    createElement: (t) => new FakeEl(t),
  },
  URL: { createObjectURL: () => "blob:1", revokeObjectURL: () => {} },
  Blob: class {},
  console,
};
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sandbox);
const panel = new defined["solar-orchestrator-panel"]();
panel._mountOnce();
const q = (id) => panel.shadowRoot.getElementById(id);
const IDS = ["hw-acs-mode", "hw-acs-conf", "hw-acs-reserve", "hw-acs-range", "hw-acs-days",
  "hw-acs-next", "hw-acs-risk", "hw-acs-calib", "hw-acs-note", "hw-acs-warn"];
const allText = () => IDS.map((id) => q(id).textContent).join(" | ");

const soon = new Date(Date.now() + 2 * 3600 * 1000).toISOString();
const okReport = (over = {}) => ({
  status: "ok", observational: true, target_c: 38, temp_c: 55, risk: "low",
  confidence: "high", confidence_reasons: [], warnings: [],
  reserve: { mixed_l: 120.4, mixed_l_low: 100, mixed_l_high: 140 },
  next_draw: { start: soon, inlet_l: 40, covered: true, deficit_mixed_l: 0 },
  ...over,
});
const hwWith = (acs, calib = "calibrated") => ({
  enabled: true, comfort_times: "07:00, 20:00",
  learner: { calibration: { status: calib, cap_source: "learned", cap_confidence: "high" } },
  acs,
});

// 1. No ACS payload: block hidden, nothing throws.
assert.strictEqual(q("hw-acs").hidden, true, "hidden by default");
panel._renderHeaterPlan(undefined, {});
assert.strictEqual(q("hw-acs").hidden, true);
panel._renderHeaterPlan({ enabled: true }, {});
assert.strictEqual(q("hw-acs").hidden, true);

// 2. Patterns, coverage and calibration: full data, low risk allowed.
panel._renderHeaterPlan(hwWith({
  mode: "shadow", covered_days: 10, predictions: 3, flow_fresh: true, reserve: okReport(),
}), {});
assert.strictEqual(q("hw-acs").hidden, false);
assert.strictEqual(q("hw-acs-reserve").textContent, "≈ 120 L");
assert.strictEqual(q("hw-acs-range").textContent, "100 L–140 L a 38 °C");
assert.ok(q("hw-acs-days").textContent.startsWith("10"));
assert.ok(
  q("hw-acs-next").textContent.includes("~40 L · suficiente"),
  q("hw-acs-next").textContent,
);
assert.strictEqual(q("hw-acs-risk").textContent, "Bajo");
assert.strictEqual(q("hw-acs-conf").textContent, "Confianza alta");
assert.strictEqual(q("hw-acs-calib").textContent, "Calibrado");

// 2b. Next draw uses the HA-local ISO string and flags the next day.
panel._renderHeaterPlan(hwWith({ covered_days: 10, predictions: 3, reserve: okReport({
  generated_at: "2026-12-17T22:00:00+01:00",
  next_draw: { start: "2026-12-18T07:15:00+01:00", inlet_l: 30, covered: true },
}) }), {});
assert.strictEqual(q("hw-acs-next").textContent, "mañana 07:15 · ~30 L · suficiente");
assert.ok(q("hw-acs-mode").textContent.includes("Observación"));
assert.ok(q("hw-acs-note").textContent.includes("no modifica el plan"));
assert.ok(q("hw-acs-note").textContent.includes("07:00, 20:00"), "current schedule shown");

// 3. No patterns / low coverage: never "Bajo" nor any guarantee.
for (const acs of [
  { mode: "shadow", covered_days: 10, predictions: 0, reserve: okReport({ next_draw: null }) },
  { mode: "shadow", covered_days: 1, predictions: 2, reserve: okReport() },
]) {
  panel._renderHeaterPlan(hwWith(acs), {});
  const txt = allText();
  assert.ok(!txt.includes("Bajo"), txt);
  assert.ok(!/garantiz|suficiente|cubierta/i.test(txt.replace("no hay garantías", "")), txt);
  assert.strictEqual(q("hw-acs-risk").textContent, "Sin evaluar");
  assert.ok(q("hw-acs-note").textContent.includes("Datos limitados"));
  assert.strictEqual(q("hw-acs-conf").textContent, "Confianza limitada");
  assert.ok(!q("hw-acs-conf").className.includes("optimal"));
}
panel._renderHeaterPlan(hwWith({
  covered_days: 0, predictions: 0, reserve: okReport({ next_draw: null }),
}), {});
assert.strictEqual(q("hw-acs-next").textContent, "Sin patrón aún");

// 4. Uncalibrated heater also blocks a low risk.
panel._renderHeaterPlan(
  hwWith({ covered_days: 10, predictions: 3, reserve: okReport() }, "uncalibrated"), {},
);
assert.strictEqual(q("hw-acs-risk").textContent, "Sin evaluar");
assert.strictEqual(q("hw-acs-calib").textContent, "Sin calibrar");

// 5. Unavailable / invalid / observer error shapes.
panel._renderHeaterPlan(hwWith({
  covered_days: 5, predictions: 2, reserve: { status: "unavailable" },
}), {});
assert.strictEqual(q("hw-acs-reserve").textContent, "No disponible");
assert.strictEqual(q("hw-acs-risk").textContent, "Sin evaluar");
panel._renderHeaterPlan(hwWith({ covered_days: 5, predictions: 2, reserve: {
  status: "no_data", observational: true, reason: "temperature_unknown", target_c: 38,
  reserve: null, risk: "unknown", next_draw: null, confidence: "low", warnings: [],
} }), {});
assert.strictEqual(q("hw-acs-reserve").textContent, "Sin temperatura");
assert.strictEqual(q("hw-acs-range").textContent, "— a 38 °C");
assert.ok(!/temperature|unknown/.test(q("hw-acs-warn").textContent), "no raw English codes");
panel._renderHeaterPlan(hwWith({ mode: "shadow", error: "KeyError" }), {});
assert.strictEqual(q("hw-acs").hidden, false);
assert.ok(q("hw-acs-warn").textContent.includes("KeyError"));
assert.strictEqual(q("hw-acs-risk").textContent, "Sin evaluar");

// 6. Untrusted strings land in textContent verbatim (no HTML injection path).
const evil = '<img src=x onerror="alert(1)">';
panel._renderHeaterPlan(hwWith({ covered_days: 10, predictions: 3, flow_fresh: false,
  reserve: okReport({ warnings: [evil] }) }), {});
assert.ok(q("hw-acs-warn").textContent.includes(evil));
assert.ok(q("hw-acs-warn").textContent.includes("Caudalímetro sin datos recientes"));
"""


def test_acs_panel_block() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    res = subprocess.run([node, "-e", HARNESS, str(PANEL_JS)], capture_output=True, text=True)
    assert res.returncode == 0, f"STDOUT:{res.stdout}\nSTDERR:{res.stderr}"
