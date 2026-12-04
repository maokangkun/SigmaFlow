/** 启动流回归(jsdom · 免浏览器 · 免服务)。
 *
 * 用 jsdom 加载**本仓库磁盘上的 science dist**(真实 index.html + 按原序执行的
 * 构建产物脚本), 对 fetch 做路由桩, 逐 8ms 采样 #app 的页面状态序列, 断言
 * 多用户模式下的「鉴权待定」启动流。回归两个曾出现的缺陷(b983b58 修复):
 *
 *  1. 未登录访问闪 home —— /auth/me 返回前 me 为 null, 渲染门禁对其放行, 先画
 *     出主应用再被强跳登录页。修复要点是待定标记必须在 app.js 求值期间的首帧
 *     渲染**之前**置位; 本套件正是靠首帧采样抓到过一版「置位晚一步」的无效修复。
 *  2. UI mod 注册表盲目重试 —— 未登录时 SFM 对 /mods/ui/registry 重试 20 次全
 *     401, 而登录是页内切换(不刷新)且从不重新拉取。
 *
 * 场景: anon(未登录直达 → 登录) / loggedin(已登录直达) / me-hang(/auth/me 挂起,
 * 验证 2.5s 超时兜底放行而不卡在启动层) / sso-button(统一认证入口随 /auth/me 的
 * sso.enabled 显隐, 点击取跳转地址) / sso-return(SSO 回跳带 code+state 换会话,
 * 成功直落主应用且查询串被清掉, 失败落回登录页)。
 *
 * 边界(有意为之):
 *  - 注册表桩返回**空 mod 列表**: mod 入口不在 dist 内(由服务端路由伺服), 且
 *    jsdom(vm) 上下文里的动态 import() 在 node 18 上会触发原生崩溃(SIGSEGV,
 *    实测: 含一个 mod 即崩, 空列表稳定), 不在本套件范围。
 *  - jsdom 是 DOM 模拟器: 只验证逻辑与 DOM 状态序列, 不验证 CSS 绘制/视觉。
 *  - 测的是磁盘上的 dist: 改了 science 源码要先构建(`make science-boot-flow`
 *    会先构建; `make science-regression` 在其构建步骤之后运行本套件)。
 *  - 全程不出网: fetch 全量路由桩, WebSocket 以恒不连通的桩替代, 子资源只从
 *    dist 目录读文件。
 *  - jsdom 不实现导航: 点 SSO 按钮后的 location.href 跳转本身不可观测, 只断言
 *    取跳转地址的请求; 真实 SSO 往返无法离线覆盖(后端契约见
 *    tests/test_science_sso.py)。
 *
 * 运行: make science-boot-flow(构建+测) / node tests/e2e/boot_flow.e2e.mjs(测当前
 * 磁盘产物); 由 run.mjs 自动发现, `make e2e` 一并执行。被测目录可用
 * SIGMAFLOW_E2E_DIST 覆盖(对照验证: 指向修复前的 dist 应当 FAIL)。
 * node < 18、未构建 dist、未装 jsdom 时 SKIP(exit 0), 不挂红。
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { skip } from './helpers.mjs';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
// 被测的 dist: 默认本仓库磁盘上的 science dist; SIGMAFLOW_E2E_DIST 可指向别处
// (如修复前的产物), 用于验证本套件确实能检出缺陷。
const DIST = process.env.SIGMAFLOW_E2E_DIST
  ? path.resolve(process.env.SIGMAFLOW_E2E_DIST)
  : path.join(REPO, 'src', 'sigmaflow', 'server', 'science', 'dist');
// 与线上部署同形的本机地址; 实际不会发起任何网络请求(见文件头)。
const BASE = 'http://127.0.0.1:4110/science/';
// 时间预算: me 300ms 返回(留出待定启动层被采样到的窗口); 结算等待留足余量,
// 让"旧行为"在窗口内可观测(旧版注册表重试 500ms/次)且慢机器也能跑完。
const T = { meDelay: 300, settle: 4500, afterLogin: 3000, hang: 5000, sso: 2500 }; // sso: 提示条 4.2s 后消失, 结算要赶在它消失前

if (Number(process.versions.node.split('.')[0]) < 18) skip(`需要 node >= 18(jsdom 下限), 当前 ${process.version}`);
if (!fs.existsSync(path.join(DIST, 'index.html'))) skip(`未找到 science dist(${DIST}); 先构建: make science-boot-flow`);
let JSDOM, ResourceLoader, VirtualConsole;
try { ({ JSDOM, ResourceLoader, VirtualConsole } = await import('jsdom')); }
catch { skip('未安装 jsdom(tests/e2e 依赖): cd tests/e2e && npm install'); }

const sleep = ms => new Promise(r => setTimeout(r, ms));
const originOf = u => new URL(u).origin;

/** 子资源只从 dist 目录取文件; 其余来源一律回空, 不出网。CSS 与逻辑无关, 回空。 */
class FileLoader extends ResourceLoader {
  fetch(url) {
    if (originOf(url) !== originOf(BASE)) return Promise.resolve(Buffer.from(''));
    let p = decodeURIComponent(new URL(url).pathname).replace(/^\/science\/?/, '') || 'index.html';
    if (p.endsWith('.css')) return Promise.resolve(Buffer.from(''));
    try { return Promise.resolve(fs.readFileSync(path.join(DIST, p))); }
    catch { return Promise.reject(new Error(`404 ${p}`)); }
  }
}

/** #app 的页面状态: empty / pending(鉴权待定启动层) / auth(登录页) / shell(主应用壳) */
function stateOf(doc) {
  const html = (doc.getElementById('app') || {}).innerHTML || '';
  if (!html) return 'empty';
  const has = name => html.includes(name) && new RegExp(`class="[^"]*\\b${name}\\b[^"]*"`).test(html);
  if (has('boot-pending')) return 'pending';
  if (has('auth-page')) return 'auth';
  if (has('app-shell')) return 'shell';
  return 'other';
}

/**
 * 一个启动场景。me: 'anon' | 'user' | 'hang'(/auth/me 挂起不返回)。
 * session0: 场景开始前已持有的有效会话(与 me 一致)。
 * sso: /auth/me 下发 sso.enabled; url: 页面地址(SSO 回跳带查询串);
 * ssoReturn: 'ok' | 'fail' 控制 /auth/sso/exchange 桩; clickSso: 落到登录页后点
 * SSO 按钮。返回状态序列 seq、注册表请求计数 reg、SSO 相关请求记录、登录后的
 * 结果与引导期未捕获异常。
 */
async function scenario(name, { me, session0 = null, doLogin = false, dur, url = BASE, sso = false, ssoReturn = null, clickSso = false }) {
  const seq = [], errors = [];
  let session = session0, reg = 0, ssoStart = 0, ssoExchange = null;
  const vc = new VirtualConsole();
  // jsdom 自身的"未实现"提示与 CSS 解析告警是模拟器噪音, 不算引导错误
  vc.on('jsdomError', e => {
    const m = String((e && (e.detail && e.detail.message || e.message)) || e);
    if (!/Not implemented|Could not parse CSS/.test(m)) errors.push(m.slice(0, 200));
  });
  const reply = (status, body) => ({ ok: status < 400, status, json: async () => body });
  async function route(url, init) {
    const u = String(url), body = init && init.body ? JSON.parse(init.body) : null;
    if (u.endsWith('/health')) return reply(200, { status: 'ok' });
    if (u.includes('/auth/wechat/config')) return reply(200, { enabled: false });
    if (u.includes('/auth/sso/start')) { ssoStart++; return reply(200, { url: 'https://sso.test/authentication?redirect=x&clientId=cli_x' }); }
    if (u.includes('/auth/sso/exchange')) {
      ssoExchange = body;
      if (ssoReturn === 'ok' && body && body.code === 'c1' && body.state === 'st1') {
        session = { name: 'zhangsan', hasPassword: false, displayName: '张三' };  // 服务端换票成功即有会话
        return reply(200, { mode: 'multi', user: session });
      }
      return reply(502, { detail: '统一认证登录未完成：无效的 code' });
    }
    if (u.includes('/auth/me')) {
      if (me === 'hang') return new Promise(() => {});            // 挂起: 由 2.5s 兜底放行
      await sleep(T.meDelay);
      return reply(200, { mode: 'multi', user: session, sso: { enabled: sso } });
    }
    if (u.includes('/auth/login')) {
      if (body && body.password === 'pw123456') {
        session = { name: body.username, hasPassword: true };
        return reply(200, { mode: 'multi', user: session });
      }
      return reply(401, { detail: '用户名或密码不正确' });
    }
    if (u.includes('/mods/ui/registry')) {
      reg++;                                                     // 无会话 401 是服务端的真实行为
      return session ? reply(200, { mods: [], epoch: 1 }) : reply(401, { detail: '未登录' });
    }
    return reply(200, {});                                       // 其余端点: 各加载器自带 try/catch
  }
  const dom = new JSDOM(fs.readFileSync(path.join(DIST, 'index.html'), 'utf8'), {
    url, runScripts: 'dangerously', resources: new FileLoader(), pretendToBeVisual: true, virtualConsole: vc,
    beforeParse(w) {
      w.fetch = route;
      // 恒不连通的 WS: 应用会回落 HTTP, 不产生真实的重连/网络副作用
      w.WebSocket = class { constructor() { this.readyState = 0; } send() {} close() { this.readyState = 3; } addEventListener() {} removeEventListener() {} };
      w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
      w.scrollTo = () => {};
      if (!w.navigator.clipboard) w.navigator.clipboard = { writeText: async () => {} };
      // jsdom 缺失的浏览器 API: 启动路径会直接 new 它们, 不补会中断引导(非应用缺陷)
      const noopObserver = class { constructor() {} observe() {} unobserve() {} disconnect() {} takeRecords() { return []; } };
      for (const K of ['IntersectionObserver', 'ResizeObserver', 'PerformanceObserver', 'ReportingObserver']) if (!w[K]) w[K] = noopObserver;
      if (!w.Element.prototype.scrollIntoView) w.Element.prototype.scrollIntoView = () => {};
      if (!w.Element.prototype.animate) w.Element.prototype.animate = () => ({ finished: Promise.resolve(), cancel() {}, finish() {} });
      if (!w.structuredClone) w.structuredClone = v => JSON.parse(JSON.stringify(v));
      if (!w.crypto.randomUUID) w.crypto.randomUUID = () => 'uuid-' + Math.random().toString(16).slice(2);
      if (!w.navigator.sendBeacon) w.navigator.sendBeacon = () => true;
    },
  });
  const w = dom.window, doc = w.document;
  const sampler = setInterval(() => { const s = stateOf(doc); if (seq[seq.length - 1] !== s) seq.push(s); }, 8);
  let afterLogin = null;
  const ssoButtonEl = () => doc.querySelector('[data-action="sso-login"]');
  try {
    await sleep(dur);
    // 登录前的快照: 登录后主应用壳会合法出现, "登录前"类断言必须基于这段序列
    const before = { state: stateOf(doc), reg, seq: seq.slice() };
    if (doLogin) {
      const u = doc.getElementById('auth-username'), p = doc.getElementById('auth-password'), form = doc.querySelector('form[data-form="auth"]');
      if (u && p && form) {
        const reg0 = reg;
        u.value = 'alice'; p.value = 'pw123456';
        form.dispatchEvent(new w.Event('submit', { bubbles: true, cancelable: true }));
        await sleep(T.afterLogin);
        afterLogin = { formFound: true, state: stateOf(doc), newRegFetches: reg - reg0, hash: w.location.hash };
      } else afterLogin = { formFound: false, state: stateOf(doc) };
    }
    const afterSso = { theme: doc.documentElement.dataset.theme, button: !!ssoButtonEl(), start: ssoStart, exchange: ssoExchange, search: w.location.search, text: (doc.getElementById('toast-root') || {}).textContent || '' };
    if (clickSso && ssoButtonEl()) {
      // 走文档级委托(与真实点击同路径); jsdom 不实现导航, 只看取地址的请求
      ssoButtonEl().dispatchEvent(new w.Event('click', { bubbles: true, cancelable: true }));
      await sleep(T.afterLogin);
      afterSso.start = ssoStart;
    }
    return { name, seq: seq.slice(), before, afterLogin, afterSso, errors };
  } finally {
    clearInterval(sampler);
    try { w.close(); } catch { /* 模拟器收尾异常不影响断言 */ }
  }
}

const checks = [];
const check = (name, ok, detail) => {
  checks.push({ name, ok: !!ok });
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${ok ? '' : '   <- ' + JSON.stringify(detail)}`);
};
const firstPaint = r => (r.seq[0] === 'empty' ? r.seq[1] : r.seq[0]) || 'empty';

// ---- 场景 1: 未登录直达 → 登录 ----
const anon = await scenario('anon', { me: 'anon', doLogin: true, dur: T.settle });
console.log('scenario', JSON.stringify({ name: anon.name, seqBeforeLogin: anon.before.seq, regBeforeLogin: anon.before.reg, stateBeforeLogin: anon.before.state, afterLogin: anon.afterLogin, errors: anon.errors }));
check('未登录首帧是鉴权待定启动层(不闪 home)', firstPaint(anon) === 'pending', { firstPaint: firstPaint(anon), seqBeforeLogin: anon.before.seq });
check('登录前从未出现主应用壳', !anon.before.seq.includes('shell'), anon.before.seq);
check('未登录最终落到登录页', anon.before.state === 'auth', anon.before);
check('未登录期间不请求 UI mod 注册表', anon.before.reg === 0, { reg: anon.before.reg });
check('登录表单可定位', anon.afterLogin.formFound, anon.afterLogin);
check('登录(页内切换)后进入主应用', anon.afterLogin.state === 'shell', anon.afterLogin);
check('登录后重新拉取 UI mod 注册表', anon.afterLogin.newRegFetches >= 1, anon.afterLogin);

// ---- 场景 2: 已登录直达 ----
const loggedin = await scenario('loggedin', { me: 'user', session0: { name: 'alice', hasPassword: true }, dur: T.settle });
console.log('scenario', JSON.stringify({ name: loggedin.name, seq: loggedin.seq, reg: loggedin.before.reg, errors: loggedin.errors }));
check('已登录首帧同为启动层', firstPaint(loggedin) === 'pending', { firstPaint: firstPaint(loggedin), seq: loggedin.seq });
check('已登录直达不经登录页', !loggedin.seq.includes('auth'), loggedin.seq);
check('已登录最终进入主应用', loggedin.before.state === 'shell', loggedin.before);
check('已登录会拉取 UI mod 注册表', loggedin.before.reg >= 1, { reg: loggedin.before.reg });

// ---- 场景 3: /auth/me 挂起 ----
const hang = await scenario('me-hang', { me: 'hang', dur: T.hang });
console.log('scenario', JSON.stringify({ name: hang.name, seq: hang.seq, errors: hang.errors }));
check('/auth/me 挂起时先显示启动层', hang.seq.includes('pending'), hang.seq);
check('/auth/me 挂起时 2.5s 兜底放行, 不卡在启动层', hang.before.state === 'shell', hang.before);

// ---- 场景 4: 统一认证入口 ----
check('未下发 sso.enabled 时登录页没有 SSO 按钮', !anon.afterSso.button, anon.afterSso);
check('启动即把默认主题挂到 <html data-theme>', anon.afterSso.theme === 'neumorph', anon.afterSso);
const ssoButton = await scenario('sso-button', { me: 'anon', sso: true, clickSso: true, dur: T.settle });
console.log('scenario', JSON.stringify({ name: ssoButton.name, state: ssoButton.before.state, afterSso: ssoButton.afterSso, errors: ssoButton.errors }));
check('sso.enabled 时登录页出现 SSO 按钮', ssoButton.before.state === 'auth' && ssoButton.afterSso.button, ssoButton.afterSso);
check('点击 SSO 按钮向服务端取跳转地址', ssoButton.afterSso.start === 1, ssoButton.afterSso);

// ---- 场景 5: SSO 回跳 ----
const ssoOk = await scenario('sso-return', { me: 'anon', sso: true, ssoReturn: 'ok', url: BASE + '?sso_state=st1&code=c1', dur: T.sso });
console.log('scenario', JSON.stringify({ name: ssoOk.name, seq: ssoOk.seq, afterSso: ssoOk.afterSso, errors: ssoOk.errors }));
check('SSO 回跳用 code+state 换会话', JSON.stringify(ssoOk.afterSso.exchange) === JSON.stringify({ code: 'c1', state: 'st1' }), ssoOk.afterSso.exchange);
check('SSO 回跳首帧仍是启动层, 换票途中不闪 home', firstPaint(ssoOk) === 'pending' && !ssoOk.seq.includes('auth'), { firstPaint: firstPaint(ssoOk), seq: ssoOk.seq });
check('SSO 登录成功直落主应用', ssoOk.before.state === 'shell', ssoOk.before);
check('回跳后查询串里的 code 被清掉', ssoOk.afterSso.search === '', ssoOk.afterSso);
check('SSO 登录后提示展示名', ssoOk.afterSso.text.includes('欢迎，张三。'), ssoOk.afterSso.text);
const ssoFail = await scenario('sso-return-fail', { me: 'anon', sso: true, ssoReturn: 'fail', url: BASE + '?sso_state=st1&code=bad', dur: T.sso });
console.log('scenario', JSON.stringify({ name: ssoFail.name, seq: ssoFail.seq, afterSso: ssoFail.afterSso, errors: ssoFail.errors }));
check('SSO 换票失败落回登录页并给出原因', ssoFail.before.state === 'auth' && ssoFail.afterSso.text.includes('无效的 code'), ssoFail.afterSso);

// ---- 引导期无未捕获异常 ----
const bootErrors = [...new Set([...anon.errors, ...loggedin.errors, ...hang.errors, ...ssoButton.errors, ...ssoOk.errors, ...ssoFail.errors])];
check('六个场景引导期均无未捕获异常', bootErrors.length === 0, bootErrors);

const failed = checks.filter(c => !c.ok).map(c => c.name);
console.log(`\nboot-flow 汇总: ${checks.length - failed.length}/${checks.length} 通过` + (failed.length ? `   FAILED: ${failed.join(' | ')}` : ''));
process.exit(failed.length ? 1 : 0);
