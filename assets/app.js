// Govee2MQTT device dashboard.
//
// Every value from /api/devices (names, ids, IPs, colours) comes from the Govee
// cloud or from LAN replies any host can send, so rows are built with DOM calls:
// text goes in through textContent, attributes through setAttribute, and handlers
// through addEventListener. Nothing from a device is ever parsed as HTML.
'use strict';

const BULB_PATH = 'M9.663 17h4.673M12 3v1m6.364 1.636l-.707.707M21 12h-1M4 12H3m3.343-5.657l-.707-.707m2.828 9.9a5 5 0 117.072 0l-.548.547A3.374 3.374 0 0014 18.469V19a2 2 0 11-4 0v-.531c0-.895-.356-1.754-.988-2.386l-.548-.547z';
const SVG_NS = 'http://www.w3.org/2000/svg';

function timeAgo(isoStr) {
  if (!isoStr) return '-';
  const seconds = Math.floor((Date.now() - new Date(isoStr).getTime()) / 1000);
  if (!Number.isFinite(seconds)) return '-';
  if (seconds < 5) return 'just now';
  if (seconds < 60) return seconds + 's ago';
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return minutes + 'm ago';
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return hours + 'h ago';
  return Math.floor(hours / 24) + 'd ago';
}

// A whole number in [low, high]; anything else (a string, null, NaN) becomes low.
function clampInt(value, low, high) {
  const n = Math.round(Number(value));
  if (!Number.isFinite(n)) return low;
  return Math.min(high, Math.max(low, n));
}

function rgbToHex(color) {
  const c = color || {};
  return '#' + [c.r, c.g, c.b]
    .map(v => clampInt(v, 0, 255).toString(16).padStart(2, '0'))
    .join('');
}

function text(value) {
  return typeof value === 'string' || typeof value === 'number' ? String(value) : '';
}

// --- DOM helpers ---
function el(tag, className, content) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined) node.textContent = content;
  return node;
}

function bulbIcon(on) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('class', 'w-4 h-4');
  svg.setAttribute('viewBox', '0 0 24 24');
  if (on) {
    svg.setAttribute('fill', 'currentColor');
  } else {
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '1.5');
  }
  const path = document.createElementNS(SVG_NS, 'path');
  if (!on) {
    path.setAttribute('stroke-linecap', 'round');
    path.setAttribute('stroke-linejoin', 'round');
  }
  path.setAttribute('d', BULB_PATH);
  svg.appendChild(path);
  return svg;
}

// --- API ---
// Reads are GET; anything that changes a device is a JSON POST (the server refuses
// cross-site and non-JSON state changes).
async function apiCall(url, method = 'GET') {
  try {
    const init = method === 'GET' ? {} : {
      method, headers: { 'Content-Type': 'application/json' }, body: '{}',
    };
    const resp = await fetch(url, init);
    if (!resp.ok) { console.error('API error:', resp.status); return null; }
    return await resp.json();
  } catch (err) { console.error('Fetch error:', err); return null; }
}

// A URL path cannot carry "." or ".." as a segment (browsers resolve them away,
// even percent-encoded), so such an id or scene name cannot be addressed.
function pathSafe(segment) {
  return segment !== '' && segment !== '.' && segment !== '..';
}

function deviceUrl(deviceId, suffix) {
  return '/api/device/' + encodeURIComponent(deviceId) + '/' + suffix;
}

// A command's values are shown at once, and kept over the 5 s refresh until the
// bridge reports state read after the command (or OPTIMISTIC_MS pass), so the
// row does not flick back to the value from before the command.
const OPTIMISTIC_MS = 10000;
const optimistic = new Map();  // device id -> { changes, at, since }

function optimisticUpdate(deviceId, changes) {
  const held = optimistic.get(deviceId);
  const device = devices.find(d => d.id === deviceId);
  const since = held ? held.since : text(device && device.state ? device.state.updated : '');
  optimistic.set(deviceId, { changes: Object.assign(held ? held.changes : {}, changes), at: Date.now(), since });
  if (device && device.state) {
    Object.assign(device.state, changes);
    renderTable();
  }
}

function applyOptimistic(device) {
  const held = optimistic.get(device.id);
  if (!held) return;
  const s = device.state;
  const updated = s ? text(s.updated) : '';
  if (Date.now() - held.at > OPTIMISTIC_MS || (updated !== '' && updated !== held.since)) {
    optimistic.delete(device.id);
  } else if (s && typeof s === 'object') {
    Object.assign(s, held.changes);
  }
}

// Send a command; when the bridge refuses it, the values shown for it are dropped
// and the page says so until the next refresh shows the real state.
const FAILED_MS = 10000;
let failedUntil = 0;  // while set, the header says a command failed

async function sendCommand(deviceId, suffix) {
  const result = await apiCall(deviceUrl(deviceId, suffix), 'POST');
  if (result === null) {
    optimistic.delete(deviceId);
    failedUntil = Date.now() + FAILED_MS;
    // Rebuild every row, the one in use too, so the refused value is not left on screen.
    await refreshDevices(true);
  }
}

function togglePower(deviceId, currentlyOn) {
  const action = currentlyOn ? 'off' : 'on';
  optimisticUpdate(deviceId, { on: !currentlyOn });
  sendCommand(deviceId, 'power/' + action);
}

function setColor(deviceId, hexColor) {
  const hex = hexColor.replace('#', '');
  if (!/^[0-9a-fA-F]{6}$/.test(hex)) return;
  const r = parseInt(hex.substring(0, 2), 16);
  const g = parseInt(hex.substring(2, 4), 16);
  const b = parseInt(hex.substring(4, 6), 16);
  optimisticUpdate(deviceId, { color: { r, g, b } });
  sendCommand(deviceId, 'color/' + hex);
}

function setBrightness(deviceId, level) {
  const value = clampInt(level, 0, 100);
  optimisticUpdate(deviceId, { brightness: value });
  sendCommand(deviceId, 'brightness/' + value);
}

function setScene(deviceId, sceneName) {
  if (!pathSafe(sceneName)) return;
  optimisticUpdate(deviceId, { scene: sceneName });
  sendCommand(deviceId, 'scene/' + encodeURIComponent(sceneName));
}

// --- Scenes ---
const sceneCache = new Map();
async function populateScenes(selectEl, deviceId) {
  if (selectEl.dataset.loaded) return;
  if (!sceneCache.has(deviceId)) {
    const scenes = await apiCall(deviceUrl(deviceId, 'scenes'));
    sceneCache.set(deviceId, (Array.isArray(scenes) ? scenes : []).filter(s => typeof s === 'string' && pathSafe(s)));
  }
  selectEl.dataset.loaded = '1';
  selectEl.replaceChildren(el('option', '', '-- scene --'));
  selectEl.firstChild.value = '';
  for (const s of sceneCache.get(deviceId)) {
    const opt = el('option', '', s);
    opt.value = s;
    selectEl.appendChild(opt);
  }
}

// --- Render ---
function sourceBadge(source) {
  if (source === 'LAN' || source === 'PLATFORM API') {
    const lan = source === 'LAN';
    const badge = el('span', 'inline-flex items-center gap-1 text-[11px] ' + (lan ? 'text-emerald-400' : 'text-blue-400'));
    badge.appendChild(el('span', 'w-1.5 h-1.5 rounded-full ' + (lan ? 'bg-emerald-400' : 'bg-blue-400')));
    badge.appendChild(document.createTextNode(lan ? 'LAN' : 'Cloud'));
    return badge;
  }
  return el('span', 'text-[11px] text-gray-600', '-');
}

function renderDeviceRow(device) {
  const id = text(device.id);
  const controllable = pathSafe(id);
  const s = device.state && typeof device.state === 'object' ? device.state : null;
  const isOn = Boolean(s && s.on);
  const hex = rgbToHex(s ? s.color : null);
  const brightness = s ? clampInt(s.brightness, 0, 100) : 0;
  const updated = s ? text(s.updated) : '';
  const scene = s ? text(s.scene) : '';

  const row = el('tr', 'device-row' + (isOn ? '' : ' off'));
  row.dataset.deviceId = id;

  // Device: icon, name, model
  const nameCell = el('td', 'px-5 py-3');
  const nameWrap = el('div', 'flex items-center gap-3');
  const icon = el('div', 'w-8 h-8 rounded-lg flex items-center justify-center text-xs font-bold shrink-0');
  icon.style.background = isOn ? hex : '#1a1d23';
  icon.style.color = isOn ? (brightness > 50 ? '#000' : '#fff') : '#4b5563';
  icon.style.border = '1px solid rgba(255,255,255,0.06)';
  icon.appendChild(bulbIcon(isOn));
  const labels = el('div');
  labels.appendChild(el('div', 'font-medium text-white text-[13px]', text(device.name)));
  labels.appendChild(el('div', 'text-[11px] text-gray-500 font-mono', text(device.sku)));
  nameWrap.append(icon, labels);
  nameCell.appendChild(nameWrap);

  // IP
  const ipCell = el('td', 'px-4 py-3 text-[12px] text-gray-500 font-mono');
  const ip = text(device.ip);
  if (ip) ipCell.textContent = ip;
  else ipCell.appendChild(el('span', 'text-gray-700', '-'));

  // Power
  const powerCell = el('td', 'px-4 py-3 text-center');
  const toggle = el('div', 'toggle inline-block' + (isOn ? ' on' : ''));
  toggle.appendChild(el('div', 'knob'));
  if (controllable) toggle.addEventListener('click', () => togglePower(id, isOn));
  powerCell.appendChild(toggle);

  // Colour
  const colorCell = el('td', 'px-4 py-3 text-center');
  const swatch = el('div', 'color-swatch inline-block');
  swatch.style.background = hex;
  if (isOn) swatch.style.boxShadow = '0 0 10px ' + hex + '40';
  const picker = el('input');
  picker.type = 'color';
  picker.value = hex;
  picker.title = hex;
  picker.disabled = !controllable;
  picker.addEventListener('change', () => setColor(id, picker.value));
  swatch.appendChild(picker);
  colorCell.appendChild(swatch);

  // Brightness
  const brightCell = el('td', 'px-4 py-3');
  const brightWrap = el('div', 'flex items-center gap-2 justify-center');
  const slider = el('input', 'w-16');
  slider.type = 'range';
  slider.min = '0';
  slider.max = '100';
  slider.value = String(brightness);
  slider.title = brightness + '%';
  slider.disabled = !controllable;
  slider.addEventListener('change', () => setBrightness(id, slider.value));
  brightWrap.append(slider, el('span', 'text-[11px] text-gray-500 w-8 text-right font-mono', brightness + '%'));
  brightCell.appendChild(brightWrap);

  // Scene
  const sceneCell = el('td', 'px-4 py-3 text-center');
  const select = el('select', 'scene-select');
  const current = el('option', '', scene || '-- scene --');
  current.value = '';
  select.appendChild(current);
  select.disabled = !controllable;
  select.addEventListener('change', () => setScene(id, select.value));
  select.addEventListener('focus', () => populateScenes(select, id));
  sceneCell.appendChild(select);

  // Status
  const statusCell = el('td', 'px-4 py-3 text-right');
  const statusWrap = el('div', 'flex flex-col items-end gap-0.5');
  const when = el('span', 'text-[10px] text-gray-600', timeAgo(updated));
  when.title = updated;
  statusWrap.append(sourceBadge(s ? s.source : ''), when);
  statusCell.appendChild(statusWrap);

  row.append(nameCell, ipCell, powerCell, colorCell, brightCell, sceneCell, statusCell);
  return row;
}

let devices = [];

function messageRow(message) {
  const row = el('tr');
  const cell = el('td', 'px-5 py-12 text-center text-gray-600', message);
  cell.colSpan = 7;
  row.appendChild(cell);
  return row;
}

function renderTable(rebuildAll = false) {
  const tbody = document.getElementById('device-table');
  if (devices.length === 0) {
    tbody.replaceChildren(messageRow('No devices found'));
    return;
  }
  // A control in use (an open scene list, a dragged slider) keeps its row; every
  // other row is rebuilt from the latest state.
  const active = document.activeElement;
  const inUse = !rebuildAll && active && active.matches && active.matches('select, input') && tbody.contains(active)
    ? active.closest('tr') : null;
  const keepAt = inUse ? devices.findIndex(d => text(d.id) === inUse.dataset.deviceId) : -1;
  if (keepAt < 0) {
    tbody.replaceChildren(...devices.map(renderDeviceRow));
    return;
  }
  const fresh = renderDeviceRow(devices[keepAt]);
  const focusedCell = active.closest('td');
  const freshCells = Array.from(fresh.children);
  Array.from(inUse.children).forEach((cell, i) => {
    if (cell !== focusedCell && freshCells[i]) cell.replaceWith(freshCells[i]);
  });
  inUse.className = fresh.className;
  for (const row of Array.from(tbody.children)) {
    if (row !== inUse) row.remove();
  }
  inUse.before(...devices.slice(0, keepAt).map(renderDeviceRow));
  inUse.after(...devices.slice(keepAt + 1).map(renderDeviceRow));
}

async function refreshDevices(rebuildAll = false) {
  const data = await apiCall('/api/devices');
  if (!Array.isArray(data)) {
    document.getElementById('status-dot').className = 'w-2 h-2 rounded-full bg-red-500';
    document.getElementById('status-text').textContent = 'Disconnected';
    return;
  }
  const failed = Date.now() < failedUntil;
  document.getElementById('status-dot').className = failed
    ? 'w-2 h-2 rounded-full bg-red-500' : 'w-2 h-2 rounded-full bg-green-500 status-pulse';
  document.getElementById('status-text').textContent = failed ? 'Command failed' : 'Connected';
  devices = data.filter(d => d && typeof d === 'object');
  const lanCount = devices.filter(d => d.has_lan).length;
  document.getElementById('device-count').textContent = devices.length + ' devices · ' + lanCount + ' LAN';
  devices.forEach(applyOptimistic);
  renderTable(rebuildAll);
}

refreshDevices();
setInterval(refreshDevices, 5000);
