// Choose the gateway of a group of sub-devices, when the cloud sent more than one
// gateway without its key. The server takes the key from the sub-devices, tries it
// on the gateway, and keeps the choice only if it connects (or when forced).

import { state } from "./state.js";
import { toast } from "./dom.js";
import { postGateway, sync } from "./api.js";
import { t } from "./i18n.js";

const $modal = document.getElementById("gateway-modal");
const $title = document.getElementById("gateway-modal-title");
const $subs = document.getElementById("gateway-modal-subs");
const $select = document.getElementById("gateway-modal-select");
const $status = document.getElementById("gateway-modal-status");
const $submit = document.getElementById("gateway-modal-submit");
const $force = document.getElementById("gateway-modal-force");
const $cancel = document.getElementById("gateway-modal-cancel");
const $close = document.getElementById("gateway-modal-close");

let current = null;
let busy = false;

const choices = () => state.snapshot?.gateways || { gateways: [], groups: [] };

// The group a device's card can choose a gateway for: its own, or for a gateway
// without a key the first group still without one.
export function groupFor(id) {
  const { gateways, groups } = choices();
  return groups.find((g) => g.parent === id || g.subdevices.some((d) => d.id === id))
    || (gateways.some((g) => g.id === id && g.gateway) ? groups.find((g) => !g.parent) : null)
    || null;
}

export function isInferredGateway(id) {
  return choices().groups.some((g) => g.parent === id);
}

export function unlinkedGroups() {
  return choices().groups.filter((g) => !g.parent);
}

// Whether the bridge would take this device as the cloud list has it.
export function isAddable(dev) {
  return Boolean(dev.type === "SubDevice" ? dev.parent_id : dev.key);
}

// "Add" on a card. Without a key or a parent the bridge refuses the device, so
// ask for the gateway instead, or say why there is nothing to ask.
export async function addDevice(dev) {
  if (isAddable(dev)) return sync("add", dev);
  const group = groupFor(dev.id);
  if (group) return openGatewayModal(group, dev.id);
  if (dev.type !== "SubDevice") {
    toast(t("gateway.noKey", { name: dev.name || dev.id }), "error");
    return undefined;
  }
  return sync("add", dev);
}

function setStatus(text, error = false) {
  $status.textContent = text;
  $status.className = `text-xs min-h-[1rem] ${error ? "text-rose-600 dark:text-rose-400" : "text-slate-500 dark:text-slate-400"}`;
}

function setBusy(value) {
  busy = value;
  for (const control of [$select, $submit, $force, $cancel, $close]) control.disabled = value;
}

export function openGatewayModal(group, preselect = null) {
  if (busy) return;
  current = group;
  const gateways = [...choices().gateways].sort((a, b) => b.gateway - a.gateway);
  $title.textContent = t(group.parent ? "gateway.again" : "gateway.choose");
  $subs.textContent = group.subdevices.map((d) => d.name || d.id).join(", ");
  $select.replaceChildren(...gateways.map((g) => {
    const name = g.name || g.id;
    const label = g.id === group.parent ? t("gateway.current", { name })
      : g.gateway ? name : t("gateway.unlikely", { name });
    return new Option(`${label} · ${g.id}`, g.id);
  }));
  const first = gateways.find((g) => g.id === preselect && g.id !== group.parent)
    || gateways.find((g) => g.gateway && g.id !== group.parent) || gateways[0];
  if (first) $select.value = first.id;
  $force.classList.add("hidden");
  setStatus("");
  $modal.classList.remove("hidden");
  $select.focus();
}

function closeModal() {
  if (busy) return;
  $modal.classList.add("hidden");
  current = null;
}

async function apply(force) {
  if (busy || !current || !$select.value) return;
  setBusy(true);
  setStatus(t(force ? "gateway.saving" : "gateway.trying"));
  const r = await postGateway({ subdevice: current.subdevices[0].id, gateway: $select.value, force });
  setBusy(false);
  if (r.error) return setStatus(r.error, true);
  if (!r.saved) {
    setStatus(t(`gateway.${r.result}`), true);
    $force.classList.toggle("hidden", r.result !== "unreachable");
    return undefined;
  }
  closeModal();
  toast(t(force ? "gateway.forced" : "gateway.connected"), force ? "warning" : "ok");
  return undefined;
}

export function initGatewayModal() {
  $submit.addEventListener("click", () => apply(false));
  $force.addEventListener("click", () => apply(true));
  $cancel.addEventListener("click", closeModal);
  $close.addEventListener("click", closeModal);
  $select.addEventListener("change", () => { $force.classList.add("hidden"); setStatus(""); });
  $modal.addEventListener("click", (e) => { if (e.target === $modal) closeModal(); });
  $modal.addEventListener("keydown", (e) => { if (e.key === "Escape") closeModal(); });
}
