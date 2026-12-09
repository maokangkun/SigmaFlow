/** jsdom boot harness for SigmaFlow Science frontend (source files, not dist).
 *  target: 'base' reads js from the repo (read-only); 'patched' overlays fe/patched/js/*.js. */
import fs from 'node:fs';
import path from 'node:path';
// jsdom 是可选依赖(与 boot_flow.e2e.mjs 同一约定): 缺了就以 77 退出, 由 run.mjs 归为"环境缺失"并点名,
// 而不是让门禁直接报错, 也不是静默算通过。
let JSDOM, ResourceLoader, VirtualConsole;
try {
  ({ JSDOM, ResourceLoader, VirtualConsole } = await import('jsdom'));
} catch (e) {
  if (e && e.code === 'ERR_MODULE_NOT_FOUND') {
    console.log('SKIP: 本机无 jsdom(tests/e2e 下 npm install 可装) —— 前端安全回归未执行');
    process.exit(77);
  }
  throw e;
}

// 测试文件位于 <repo>/tests/e2e/, 前端源码位于 <repo>/src/sigmaflow/server/science/ —— 都相对本文件定位。
const HERE = path.dirname(new URL(import.meta.url).pathname);
export const REPO_SRC = path.resolve(HERE, '..', '..', 'src', 'sigmaflow', 'server', 'science');
export const PATCHED = path.resolve(HERE, 'patched');   // 审核期用于"修复前/后"对照; 仓库内回归不走它
export const BASE = 'http://127.0.0.1:4110/science/';

const sleep = ms => new Promise(r => setTimeout(r, ms));
const originOf = u => new URL(u).origin;

export function jsFileFor(target, rel) {
  // rel like 'js/app.js' or 'js/patho/patho3d.js'
  if (target === 'patched') {
    const p = path.join(PATCHED, rel);
    if (fs.existsSync(p)) return p;
  }
  return path.join(REPO_SRC, rel);
}

class Loader extends ResourceLoader {
  constructor(target) { super(); this.target = target; }
  fetch(url) {
    if (originOf(url) !== originOf(BASE)) return Promise.resolve(Buffer.from(''));
    const p = decodeURIComponent(new URL(url).pathname).replace(/^\/science\/?/, '') || 'index.html';
    if (p.endsWith('.css')) return Promise.resolve(Buffer.from(''));
    if (p.startsWith('js/vendor/')) return Promise.resolve(Buffer.from(''));
    try { return Promise.resolve(fs.readFileSync(jsFileFor(this.target, p))); }
    catch { return Promise.reject(new Error(`404 ${p}`)); }
  }
}

export async function boot({ target = 'base', hash = '', me = { mode: 'multi', user: { name: 'alice' } }, meDelay = 20, seedStorage = null, routes = null, settle = 700, url = null, openReturn = null } = {}) {
  const errors = [], openCalls = [], fetches = [];
  const vc = new VirtualConsole();
  vc.on('jsdomError', e => {
    const m = String((e && (e.detail && e.detail.message || e.message)) || e);
    if (!/Not implemented|Could not parse CSS/.test(m)) errors.push(m.slice(0, 300));
  });
  const reply = (status, body, headers) => ({ ok: status < 400, status, json: async () => body, headers: new Map(Object.entries(headers || {})) });
  async function route(url, init = {}) {
    const u = String(url); fetches.push({ url: u, method: init.method || 'GET', body: init.body || null });
    if (routes) { const r = await routes(u, init); if (r) return r; }
    if (u.endsWith('/health')) return reply(200, { status: 'ok' });
    if (u.includes('/auth/wechat/config')) return reply(200, { enabled: false });
    if (u.includes('/auth/me')) { await sleep(meDelay); return reply(200, me); }
    if (u.includes('/mods/ui/registry')) return reply(200, { mods: [], epoch: 1 });
    return reply(200, {});
  }
  const pageUrl = url || (BASE + (hash ? '#' + String(hash).replace(/^#/, '') : ''));
  const dom = new JSDOM(fs.readFileSync(path.join(REPO_SRC, 'index.html'), 'utf8'), {
    url: pageUrl, runScripts: 'dangerously', resources: new Loader(target), pretendToBeVisual: true, virtualConsole: vc,
    beforeParse(w) {
      w.fetch = route;
      w.WebSocket = class { constructor() { this.readyState = 0; } send() {} close() { this.readyState = 3; } addEventListener() {} removeEventListener() {} };
      w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
      w.scrollTo = () => {};
      w.open = (u, t, f) => { openCalls.push({ url: String(u ?? ''), target: t, features: f }); return openReturn || null; };
      if (!w.navigator.clipboard) w.navigator.clipboard = { writeText: async () => {} };
      const noopObserver = class { constructor() {} observe() {} unobserve() {} disconnect() {} takeRecords() { return []; } };
      for (const K of ['IntersectionObserver', 'ResizeObserver', 'PerformanceObserver', 'ReportingObserver']) if (!w[K]) w[K] = noopObserver;
      if (!w.Element.prototype.scrollIntoView) w.Element.prototype.scrollIntoView = () => {};
      if (!w.Element.prototype.animate) w.Element.prototype.animate = () => ({ finished: Promise.resolve(), cancel() {}, finish() {} });
      if (!w.structuredClone) w.structuredClone = v => JSON.parse(JSON.stringify(v));
      if (!w.crypto.randomUUID) w.crypto.randomUUID = () => 'uuid-' + Math.random().toString(16).slice(2);
      if (!w.CS) w.CS = {};
      if (!w.CSS) w.CSS = {}; if (!w.CSS.escape) w.CSS.escape = s => String(s).replace(/[^a-zA-Z0-9_\u00a0-\uffff-]/g, c => '\\' + c);
      if (seedStorage) seedStorage(w.localStorage);
    },
  });
  await sleep(settle);
  return { dom, w: dom.window, doc: dom.window.document, CS: dom.window.CS, errors, openCalls, fetches, route };
}

export { sleep, JSDOM };   // JSDOM 从这里取: jsdom 只在本文件导入一次, 缺失时的 skip 守卫才能覆盖所有用例
