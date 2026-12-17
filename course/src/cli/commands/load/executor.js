// cli/load 的窗口执行器：在固定执行器 Pod 内以 `node` 运行（脚本经 stdin 传入）。
// PARAMS 由 cli.services.load 注入：{windowSeconds, drainSeconds, ratesPerSecond, timeoutMs,
//   maxConcurrency, mix:{browse,cart,checkout}, endpoints:{catalog,carts,ui}}
// 每个窗口输出一行 JSON 到 stdout（最后一行为结果），日志走 stderr。
'use strict';
const http = require('http');

const P = PARAMS;
const deadlineStart = Date.now();
const windowEndMs = deadlineStart + P.windowSeconds * 1000;
const drainEndMs = windowEndMs + P.drainSeconds * 1000;

const stats = {
  targetArrivals: 0, issued: 0, unissued: 0,
  results: { success: 0, http4xx: 0, http5xx: 0, timeout: 0, connectError: 0 },
  latencyMs: { browse: [], cart: [], checkout: [] },
  ordersCreated: 0,
};
let inFlight = 0;

function classify(status) {
  if (status >= 200 && status < 300) return 'success';
  if (status >= 400 && status < 500) return 'http4xx';
  if (status >= 500) return 'http5xx';
  return 'connectError';
}

function request(opts) {
  return new Promise((resolve) => {
    const started = Date.now();
    const req = http.request(opts.url, {
      method: opts.method || 'GET',
      headers: opts.headers || {},
      agent: false,
    }, (res) => {
      let body = '';
      res.on('data', (c) => { body += c; });
      res.on('end', () => resolve({ ok: true, status: res.statusCode, body, headers: res.headers, ms: Date.now() - started }));
    });
    req.on('error', (e) => resolve({ ok: false, error: e.message, ms: Date.now() - started }));
    req.setTimeout(P.timeoutMs, () => req.destroy(new Error('timeout')));
    if (opts.body) req.write(opts.body);
    req.end();
  });
}

function form(obj) {
  return Object.keys(obj).map((k) => encodeURIComponent(k) + '=' + encodeURIComponent(obj[k])).join('&');
}

async function getProduct() {
  const r = await request({ url: P.endpoints.catalog + '/catalog/products?size=20' });
  if (!r.ok || r.status !== 200) return { failed: r };
  const products = JSON.parse(r.body);
  if (!Array.isArray(products) || !products.length) return { status: 500, error: 'empty catalog' };
  return { product: products[Math.floor(Math.random() * products.length)] };
}

async function flowBrowse() {
  const got = await getProduct();
  if (got.failed) return got.failed;
  const detail = await request({ url: P.endpoints.catalog + '/catalog/products/' + got.product.id });
  if (!detail.ok) return detail;
  return detail.status >= 400 ? detail : null;
}

async function flowCart() {
  const got = await getProduct();
  if (got.failed) return got.failed;
  const customer = 'load-' + Math.random().toString(16).slice(2) + Date.now().toString(16);
  const body = JSON.stringify({ itemId: got.product.id, quantity: 1, unitPrice: Math.round(got.product.price) });
  const add = await request({
    url: P.endpoints.carts + '/carts/' + customer + '/items', method: 'POST',
    body, headers: { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(body) },
  });
  if (!add.ok || add.status >= 400) return add;
  const read = await request({ url: P.endpoints.carts + '/carts/' + customer + '/items' });
  if (!read.ok) return read;
  return read.status >= 400 ? read : null;
}

async function flowCheckout() {
  // 完整 UI 购物流程（对齐 cli/deploy/probes.py 的 smoke 步骤），产生真实订单。
  let cookie = '';
  const keep = (r) => {
    const set = r.headers && r.headers['set-cookie'];
    if (set && set.length) cookie = set.map((c) => c.split(';')[0]).join('; ');
    return r;
  };
  const ui = (path, post) => {
    const headers = { Cookie: cookie };
    let body;
    if (post) {
      body = form(post);
      headers['Content-Type'] = 'application/x-www-form-urlencoded';
      headers['Content-Length'] = Buffer.byteLength(body);
    }
    return request({ url: P.endpoints.ui + path, method: post ? 'POST' : 'GET', body, headers }).then(keep);
  };
  const bad = (r) => (!r.ok || r.status >= 400) ? r : null;  // ok:false 传输失败或 HTTP >=400

  let r = await ui('/home'); if (bad(r)) return bad(r) || r;
  r = await ui('/proxy/catalog/products'); if (bad(r)) return bad(r) || r;
  let products;
  try { products = JSON.parse(r.body); } catch (e) { return { status: 500, error: 'bad catalog json' }; }
  if (!Array.isArray(products) || !products.length) return { status: 500, error: 'empty catalog' };
  const product = products[Math.floor(Math.random() * products.length)];
  r = await ui('/catalog/' + product.id); if (bad(r)) return bad(r) || r;
  r = await ui('/cart', { productId: product.id, quantity: 1 }); if (bad(r)) return bad(r) || r;
  r = await ui('/checkout'); if (bad(r)) return bad(r) || r;
  r = await ui('/checkout', {
    firstName: 'Load', lastName: 'Generator', email: 'load@example.com',
    address1: '100 Main Street', address2: '', city: 'Anytown', state: 'CA', zipCode: '11111',
  });
  if (bad(r)) return bad(r) || r;
  let tokens = [];
  let m;
  const re1 = /<input[^>]*name="(?:token|delivery-[^"]+)"[^>]*value="([^"]+)"/g;
  const re2 = /<input[^>]*value="([^"]+)"[^>]*name="(?:token|delivery-[^"]+)"/g;
  while ((m = re1.exec(r.body))) tokens.push(m[1]);
  if (!tokens.length) { while ((m = re2.exec(r.body))) tokens.push(m[1]); }
  if (!tokens.length) return { status: 500, error: 'no delivery token' };
  r = await ui('/checkout/delivery', { token: tokens[0] }); if (bad(r)) return bad(r) || r;
  r = await ui('/checkout/payment', {
    cardHolder: 'Load Generator', cardNumber: '1234567890123456', expiryDate: '01/35', cvc: '123',
  });
  if (bad(r)) return bad(r) || r;
  const confirmed = r.body.indexOf(product.name) !== -1 || /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/.test(r.body);
  return confirmed ? { order: true } : { status: 500, error: 'confirmation mismatch' };
}

const FLOWS = { browse: flowBrowse, cart: flowCart, checkout: flowCheckout };
const mixTotal = P.mix.browse + P.mix.cart + P.mix.checkout;

function pickFlow() {
  let x = Math.random() * mixTotal;
  for (const name of ['browse', 'cart', 'checkout']) {
    if (x < P.mix[name]) return name;
    x -= P.mix[name];
  }
  return 'browse';
}

async function runFlow(name) {
  const started = Date.now();
  let outcome;
  try {
    const result = await FLOWS[name]();
    outcome = result === null ? 'success' : (result.order ? 'success' : classify(result.status || 0));
    if (result && result.error === 'timeout') outcome = 'timeout';
    if (result && result.ok === false && !result.status) outcome = /timeout/i.test(result.error || '') ? 'timeout' : 'connectError';
    if (result && result.order) stats.ordersCreated += 1;
  } catch (e) {
    outcome = 'connectError';
  }
  stats.results[outcome] += 1;
  stats.latencyMs[name].push(Date.now() - started);
  inFlight -= 1;
}

function schedule() {
  const plan = [];
  let t = 0;
  for (const rate of P.ratesPerSecond) {
    for (let j = 0; j < rate; j++) {
      plan.push(t + ((j + Math.random()) / rate));
    }
    t += 1;
  }
  stats.targetArrivals = plan.length;
  return plan;
}

function quantile(sorted, q) {
  if (!sorted.length) return null;
  return sorted[Math.min(sorted.length - 1, Math.ceil(q * sorted.length) - 1)];
}

async function main() {
  const arrivals = schedule();
  for (const at of arrivals) {
    const now = Date.now();
    if (now >= windowEndMs) { stats.unissued += 1; continue; }
    if (inFlight >= P.maxConcurrency) { stats.unissued += 1; continue; }
    const wait = deadlineStart + at * 1000 - now;
    if (wait > 0) await new Promise((r) => setTimeout(r, Math.min(wait, windowEndMs - now)));
    if (Date.now() >= windowEndMs || inFlight >= P.maxConcurrency) { stats.unissued += 1; continue; }
    inFlight += 1;
    stats.issued += 1;
    runFlow(pickFlow());
  }
  while (inFlight > 0 && Date.now() < drainEndMs) {
    await new Promise((r) => setTimeout(r, 50));
  }
  // 收尾时仍在飞的计入 timeout（保证 issued == 五类结果之和）
  if (inFlight > 0) {
    stats.results.timeout += inFlight;
    inFlight = 0;
  }
  const latency = {};
  for (const name of ['browse', 'cart', 'checkout']) {
    const sorted = stats.latencyMs[name].slice().sort((a, b) => a - b);
    latency[name] = {
      count: sorted.length,
      p50: quantile(sorted, 0.5),
      p95: quantile(sorted, 0.95),
      p99: quantile(sorted, 0.99),
    };
  }
  // completed = 收到响应的流程数（success+http4xx+http5xx），区分「发出」与「完成」；
  // timeout/connectError 不算 completed。（本口径之前的旧记录 completed 恒等于 issued。）
  const completed = stats.results.success + stats.results.http4xx + stats.results.http5xx;
  process.stdout.write(JSON.stringify({
    targetArrivals: stats.targetArrivals,
    issued: stats.issued,
    completed: completed,
    unissued: stats.unissued,
    results: stats.results,
    latencyMs: latency,
    ordersCreated: stats.ordersCreated,
  }) + '\n');
}

main().catch((e) => { console.error('EXECUTOR_FATAL ' + (e && e.message)); process.exit(2); });
