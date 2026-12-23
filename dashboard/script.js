"use strict";

const byId = id => document.getElementById(id);
const format = (value, digits = 0) => Number(value).toLocaleString(undefined, {maximumFractionDigits: digits});
const percent = ratio => format(100 * ratio, 1) + "%";
const replicaName = url => url ? new URL(url).host : "—";
const samples = [];
const metricNames = ["Total requests", "Throughput", "P95 latency", "Success rate", "Cache hit ratio", "Active services"];

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function row(values) {
  const tr = element("tr");
  for (const value of values) tr.append(element("td", value));
  return tr;
}

function table(id, rows, empty, columns) {
  if (!rows.length) {
    const placeholder = row([empty]);
    placeholder.firstChild.colSpan = columns;
    rows.push(placeholder);
  }
  byId(id).replaceChildren(...rows);
}

const metricValues = metricNames.map(name => {
  const card = element("div", undefined, "metric");
  const value = element("strong", "—");
  card.append(element("label", name), value);
  byId("cards").append(card);
  return value;
});

function chart(id, color) {
  const canvas = byId(id);
  const {width, height} = canvas.getBoundingClientRect();
  const dpi = window.devicePixelRatio || 1;
  canvas.width = Math.max(1, Math.round(width * dpi));
  canvas.height = Math.max(1, Math.round(height * dpi));
  const ctx = canvas.getContext("2d");
  ctx.scale(dpi, dpi);
  const bottom = height - 8;
  ctx.strokeStyle = "#343c37";
  ctx.setLineDash([3, 5]);
  for (let i = 0; i < 3; i++) {
    const y = 8 + i * (bottom - 8) / 2;
    ctx.beginPath();
    ctx.moveTo(0, y);
    ctx.lineTo(width, y);
    ctx.stroke();
  }
  if (!samples.length) return;
  const values = samples.map(sample => sample[id]);
  const max = Math.max(...values, 1);
  const points = values.map((v, i) => [3 + i * (width - 6) / Math.max(1, values.length - 1), bottom - (v / max) * (bottom - 8)]);
  ctx.setLineDash([]);
  ctx.beginPath();
  ctx.moveTo(...points[0]);
  for (const point of points.slice(1)) ctx.lineTo(...point);
  ctx.strokeStyle = color;
  ctx.lineWidth = 2;
  ctx.stroke();
  const last = points[points.length - 1];
  ctx.lineTo(last[0], bottom);
  ctx.lineTo(points[0][0], bottom);
  ctx.closePath();
  const fill = ctx.createLinearGradient(0, 0, 0, bottom);
  fill.addColorStop(0, color + "42");
  fill.addColorStop(1, color + "04");
  ctx.fillStyle = fill;
  ctx.fill();
  ctx.beginPath();
  ctx.arc(...last, 3, 0, Math.PI * 2);
  ctx.fillStyle = color;
  ctx.fill();
}

function drawCharts() {
  chart("rate", "#c2f579");
  chart("latency", "#ebb26a");
}

function renderServices(services) {
  const nodes = [];
  const balances = [];
  const circuits = [];
  for (const service of services) {
    const card = element("div", undefined, "service");
    card.append(element("h3", service.name));
    const total = service.instances.reduce((sum, item) => sum + item.forwarded, 0);
    for (const instance of service.instances) {
      const replica = replicaName(instance.url);
      const health = instance.healthy ? "Healthy" : "Unhealthy";
      const line = element("div");
      line.append(element("span", replica), element("span", health, health.toLowerCase()));
      card.append(line);
      balances.push(row([service.name, service.algorithm.replaceAll("_", " "), replica,
        instance.forwarded, total ? percent(instance.forwarded / total) : "—", instance.active]));
      circuits.push(row([replica, instance.state, instance.failures, health]));
    }
    nodes.push(card);
  }
  byId("services").replaceChildren(...nodes);
  table("balance-rows", balances, "No configured replicas", 6);
  table("circuit-rows", circuits, "No configured replicas", 4);
}

function render(metrics, health) {
  const active = metrics.services.filter(s => s.instances.some(i => i.healthy)).length;
  const lookups = metrics.cache.HIT + metrics.cache.MISS;
  const values = [format(metrics.total), format(metrics.rps, 2) + " /s", format(metrics.p95_ms, 1) + " ms",
    metrics.total ? percent(metrics.successful / metrics.total) : "—",
    lookups ? percent(metrics.hit_ratio) : "—", active + " / " + metrics.services.length];
  metricValues.forEach((node, index) => { node.textContent = values[index]; });
  samples.push({rate: metrics.rps, latency: metrics.p95_ms});
  if (samples.length > 60) samples.shift();
  byId("rate-value").textContent = format(metrics.rps, 2);
  byId("latency-value").textContent = format(metrics.p95_ms, 1);
  drawCharts();
  const statuses = Object.entries(metrics.statuses).map(([status, count]) => element("span", status + " · " + format(count), "tag"));
  byId("statuses").replaceChildren(...(statuses.length ? statuses : ["No requests yet"]));
  byId("redis").textContent = health.redis ? "Redis · online" : "Redis · offline";
  renderServices(metrics.services);
  const requests = metrics.history.map(item => row([new Date(item.timestamp).toLocaleTimeString(),
    item.method, item.path, item.status, format(item.ms, 2) + " ms", item.cache || "—", replicaName(item.upstream)]));
  table("request-rows", requests, "No requests yet. Send one from the API tester.", 7);
  byId("sample-age").textContent = "Updated " + new Date().toLocaleTimeString();
}

async function json(path, allowDegraded = false) {
  const response = await fetch(path, {cache: "no-store", signal: AbortSignal.timeout(6500)});
  if (!response.ok && !(allowDegraded && response.status === 503)) throw Error("Gateway unavailable");
  return response.json();
}

async function poll() {
  const connection = byId("connection");
  try {
    const [metrics, health] = await Promise.all([json("/gateway/metrics"), json("/gateway/health", true)]);
    render(metrics, health);
    connection.textContent = "Live · 3s";
    connection.className = "pill live";
  } catch {
    connection.textContent = "Disconnected · retrying";
    connection.className = "pill offline";
  } finally {
    window.setTimeout(poll, 3000);
  }
}

const endpoints = [
  ["GET", "/api/products"], ["GET", "/api/products/{id}"], ["GET", "/api/users"],
  ["GET", "/api/users/{id}"], ["GET", "/api/orders"], ["GET", "/api/orders/{id}"], ["POST", "/api/orders"],
];

endpoints.forEach(([method, path], index) => {
  const option = element("option", method + "  " + path);
  option.value = String(index);
  byId("endpoint").append(option);
});

function selectEndpoint() {
  const [method, path] = endpoints[Number(byId("endpoint").value)];
  byId("item-option").hidden = !path.includes("{id}");
  byId("filters").hidden = path !== "/api/products";
  byId("order-option").hidden = method !== "POST";
}

byId("endpoint").addEventListener("change", selectEndpoint);
byId("test-form").addEventListener("submit", async event => {
  event.preventDefault();
  const [method, endpoint] = endpoints[Number(byId("endpoint").value)];
  const url = new URL(endpoint.replace("{id}", encodeURIComponent(byId("item-id").value)), location.origin);
  if (endpoint === "/api/products") {
    for (const key of ["category", "search"]) {
      const value = byId(key).value.trim();
      if (value) url.searchParams.set(key, value);
    }
  }
  const button = event.currentTarget.querySelector("button");
  button.disabled = true;
  byId("test-info").textContent = "Sending…";
  byId("test-result").hidden = true;
  try {
    const options = {method, signal: AbortSignal.timeout(15000)};
    if (method === "POST") {
      options.body = JSON.stringify(JSON.parse(byId("order-body").value));
      options.headers = {"Content-Type": "application/json"};
    }
    const started = performance.now();
    const response = await fetch(url, options);
    const body = await response.text();
    const duration = format(performance.now() - started, 1);
    const cache = response.headers.get("X-Cache") || "—";
    const instance = response.headers.get("X-Instance-ID") || "—";
    byId("test-info").textContent = [response.status, duration + " ms", "Cache " + cache, "Response origin " + instance].join(" · ");
    let formatted = body;
    try { formatted = JSON.stringify(JSON.parse(body), null, 2); } catch {}
    byId("test-result").textContent = formatted;
    byId("test-result").hidden = false;
  } catch (error) {
    byId("test-info").textContent = "Request failed · " + error.message;
  } finally {
    button.disabled = false;
  }
});

const links = [...document.querySelectorAll("nav a")];
function updateNavigation() {
  let current = links[0];
  for (const link of links) {
    if (document.querySelector(link.hash).getBoundingClientRect().top <= 90) current = link;
  }
  links.forEach(link => link.removeAttribute("aria-current"));
  current.setAttribute("aria-current", "location");
}

window.addEventListener("scroll", updateNavigation, {passive: true});
window.addEventListener("resize", drawCharts);
selectEndpoint();
poll();
