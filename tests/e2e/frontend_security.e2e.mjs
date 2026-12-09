/** Science 前端安全回归(jsdom): 直接加载仓库里的前端源码(非 dist), 断言 6 条已修复的漏洞不会被改回去。
 *  每条断言都对应提交 fix(science/js): webview sandbox escape, cross-account uploads, XSS ... 里的一条修复;
 *  它们在修复前的源码上全部失败(见该提交信息)。
 *  用法: node tests/e2e/frontend_security.e2e.mjs        # 全部 PASS 才 exit 0
 *        node tests/e2e/frontend_security.e2e.mjs patched  # 审核期对照: 读 ./patched/js/*.js 覆盖同名源码 */
import fs from 'node:fs';
// 不直接 import 'jsdom': 由 harness 统一导入并在缺失时以 77(skip) 退出, 否则本文件会先于守卫崩掉
import { boot, sleep, jsFileFor, JSDOM } from './harness.mjs';

process.on('uncaughtException', e => { console.log('[uncaught in jsdom]', String(e && e.message || e).slice(0, 120)); });

const now = () => new Date().toISOString();
async function withChat(target, blocks, opts = {}) {
  const r = await boot({ target, hash: '/home', ...opts });
  r.CS.state.runs.push({ id: 'run-1', kind: 'chat', title: 't', projectId: null, prompt: '', datasetIds: [], config: {},
    messages: [{ role: 'user', content: 'x', at: now() }, { role: 'assistant', content: '', model: 'm', tokens: 1, promptTokens: 1, at: now(), blocks }],
    status: 'complete', progress: 0, transport: 'chat', isDemo: false, createdAt: now(), steps: [] });
  r.CS.state.currentRunId = 'run-1'; r.CS.ui.route = 'chat'; r.CS.render();
  return r;
}
const REMOTE = { type: 'webview', mode: 'remote', sid: 'SID123', url: 'https://evil.test/page.html', title: 'Needs verification' };
const LOCAL = { type: 'webview', mode: 'local', path: 'report.html', pid: 'pr-1', title: 'report.html' };

const checks = {
  'WV-1 网页卡片 iframe 沙箱不含 allow-popups-to-escape-sandbox(弹窗继承沙箱, 不能把同源代理页放出沙箱)': async t => {
    const r = await withChat(t, [REMOTE, LOCAL]);
    const frames = [...r.doc.querySelectorAll('iframe.wv-frame')];
    const bad = frames.filter(f => /allow-popups-to-escape-sandbox|allow-same-origin|allow-top-navigation/.test(f.getAttribute('sandbox') || ''));
    const ok = frames.length === 2 && frames.every(f => /allow-scripts/.test(f.getAttribute('sandbox') || ''));
    return { ok: ok && bad.length === 0, detail: `sandbox=${JSON.stringify(frames.map(f => f.getAttribute('sandbox')))} bad=${bad.length}` };
  },
  'WV-2 本地 HTML 的「新窗口」不再直接导航到本站 origin 的 /api/wv/file(改为沙箱 iframe 承载); 远程页仍打开真实地址': async t => {
    const written = [];
    const fake = { document: { open() {}, write(s) { written.push(s); }, close() {} } };
    const r = await withChat(t, [REMOTE, LOCAL], { openReturn: fake });
    const btns = [...r.doc.querySelectorAll('[data-action="wv-open"]')];
    const local = btns.find(b => (b.dataset.real || '').includes('/wv/file/'));
    const remote = btns.find(b => (b.dataset.real || '').startsWith('https://evil.test/'));
    local.click(); remote.click();
    await sleep(20);
    const directNav = r.openCalls.some(c => c.url.includes('/wv/file/'));
    const wrap = written.join('');
    const wrapped = /<iframe[^>]*sandbox="allow-scripts allow-forms allow-popups"/.test(wrap) && !/allow-same-origin/.test(wrap) && /src="http:\/\/127\.0\.0\.1:4110\/sigmaflow\/api\/wv\/file\/report\.html\?projectId=pr-1"/.test(wrap);
    const remoteOk = r.openCalls.some(c => c.url === 'https://evil.test/page.html' && /noopener/.test(c.features || ''));
    return { ok: !directNav && wrapped && remoteOk, detail: `openCalls=${JSON.stringify(r.openCalls.map(c => c.url))} wrappedSandbox=${wrapped} remoteKept=${remoteOk}` };
  },
  'WV-3 「新窗口」拒绝非 http(s) 目标(javascript:/data:/本站路径), 不交给 window.open': async t => {
    const r = await withChat(t, [{ ...REMOTE, url: 'javascript:window.__xss=1' }, { ...REMOTE, url: '/sigmaflow/api/wv/file/report.html?projectId=pr-1' }, { ...REMOTE, url: 'data:text/html,<script>1</script>' }]);
    for (const b of r.doc.querySelectorAll('[data-action="wv-open"]')) b.click();
    await sleep(20);
    const ok = r.openCalls.length === 0 && !r.w.__xss;
    return { ok, detail: `openCalls=${JSON.stringify(r.openCalls.map(c => c.url))}` };
  },
  'UP-1 待发附件按账号分桶: 同一浏览器换账号登录(bob)不继承上一位(alice)的附件名/路径, 也不注进 bob 的消息': async t => {
    const a = await boot({ target: t, hash: '/home' });
    a.CS.ui.pendingUploads = [{ name: 'alice-secret.txt', size: 12, status: 'done', path: '/srv/science/users/alice/staging/alice-secret.txt', error: '', thumb: '' }];
    a.CS._persistUploads();
    const stored = {}; for (let i = 0; i < a.w.localStorage.length; i++) { const k = a.w.localStorage.key(i); stored[k] = a.w.localStorage.getItem(k); }
    const b = await boot({ target: t, hash: '/home', me: { mode: 'multi', user: { name: 'bob' } }, seedStorage: ls => { for (const [k, v] of Object.entries(stored)) ls.setItem(k, v); } });
    b.CS.state.runs.push({ id: 'run-b', kind: 'chat', title: 't', projectId: null, prompt: '', datasetIds: [], config: {}, messages: [], status: 'complete', progress: 0, transport: 'chat', isDemo: false, createdAt: now(), steps: [] });
    b.CS.state.currentRunId = 'run-b'; b.CS.ui.route = 'chat'; b.CS.ui.draftKey = 'run-b'; b.CS.ui.composer = 'hi'; b.CS.render();
    b.doc.querySelector('form[data-form="composer"]').dispatchEvent(new b.w.Event('submit', { bubbles: true, cancelable: true }));
    await sleep(50);
    const leaked = JSON.stringify(b.CS.ui.pendingUploads).includes('alice-secret') || JSON.stringify(b.CS.state.runs[0].messages).includes('alice-secret');
    const msg = JSON.stringify(b.CS.state.runs.find(x => x.id === 'run-b').messages);
    return { ok: !leaked, detail: `bob msg=${msg.slice(0, 120)} keys=${Object.keys(stored).join(',')}` };
  },
  'UP-2 [preserve] 合法功能保留: 同一账号刷新后待发附件仍恢复': async t => {
    const a = await boot({ target: t, hash: '/home' });
    a.CS.ui.pendingUploads = [{ name: 'mine.txt', size: 12, status: 'done', path: '/srv/staging/mine.txt', error: '', thumb: '' }];
    a.CS._persistUploads();
    const stored = {}; for (let i = 0; i < a.w.localStorage.length; i++) { const k = a.w.localStorage.key(i); stored[k] = a.w.localStorage.getItem(k); }
    const b = await boot({ target: t, hash: '/home', seedStorage: ls => { for (const [k, v] of Object.entries(stored)) ls.setItem(k, v); } });
    const ok = (b.CS.ui.pendingUploads || []).some(u => u.path === '/srv/staging/mine.txt');
    return { ok, detail: `restored=${JSON.stringify(b.CS.ui.pendingUploads)}` };
  },
  'UP-3 页内切换账号(enterAccount)清掉上一位的待发附件并按新账号恢复': async t => {
    const rows = JSON.stringify([{ name: 'alice-secret.txt', size: 12, status: 'done', path: '/srv/staging/alice-secret.txt', thumb: '', error: '' }]);
    const r = await boot({ target: t, hash: '/home', seedStorage: ls => {
      ls.setItem('sigmaflow-science.pendingUploads', rows);
      ls.setItem('sigmaflow-science.workspace.v1.alice.uploads', rows);
    } });
    r.CS.enterAccount({ mode: 'multi', user: { name: 'bob' } });
    const ok = !JSON.stringify(r.CS.ui.pendingUploads || []).includes('alice-secret');
    return { ok, detail: `after switch pendingUploads=${JSON.stringify(r.CS.ui.pendingUploads)}` };
  },
  'UP-4 [preserve] 鉴权探测未返回期间已上传的附件不被后到的恢复覆盖': async t => {
    const rows = JSON.stringify([{ name: 'mine.txt', size: 12, status: 'done', path: '/srv/staging/mine.txt', thumb: '', error: '' }]);
    const r = await boot({ target: t, hash: '/home', meDelay: 600, settle: 250, seedStorage: ls => {
      ls.setItem('sigmaflow-science.pendingUploads', rows); ls.setItem('sigmaflow-science.workspace.v1.alice.uploads', rows);
    } });
    const pendingAt = !r.CS.state.identityResolved;
    r.CS.ui.pendingUploads = (r.CS.ui.pendingUploads || []).concat([{ name: 'early.bin', size: 3, status: 'done', path: '/srv/staging/early.bin', thumb: '', error: '' }]);
    await sleep(900);
    const paths = (r.CS.ui.pendingUploads || []).map(u => u.path);
    const ok = pendingAt && paths.includes('/srv/staging/early.bin') && paths.includes('/srv/staging/mine.txt');
    return { ok, detail: `identityPendingAtInject=${pendingAt} resolved=${r.CS.state.identityResolved} paths=${JSON.stringify(paths)}` };
  },
  'PG-1 病原体页测序样本芯片: 样本 id(智能体可控)不进入行内 onclick 的 JS 字符串, 点击不执行注入代码; 选中功能保留': async t => {
    const payload = "'+(window.__xss=(window.__xss||0)+1)+'";
    const dom = new JSDOM('<!doctype html><body><div id="pathogen-root"><div id="p2MolSamples"></div></div></body>', { runScripts: 'dangerously', url: 'http://127.0.0.1:4110/science/#/pathogen' });
    const w = dom.window; w.matchMedia = () => ({ matches: false });
    w.CS = { escape: v => String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])), toast() {}, ensureLazy: async () => true };
    w.PathoCatalog = { get: () => null, search: () => [], all: () => [], byKind: () => [], arch: {} };
    w.PathoHost = { state: () => ({ entry: {}, samples: [], mol: { samples: [{ id: payload, label: payload, t: 1, depth: 100 }] } }), DRUGS: {} };
    w.PathoDiag = {}; w.PathoMol = { variants: a => { w.__molArgs = a; return { ok: true, text: '' }; } }; w.PathoPredict = {}; w.PathoPop = { state: () => null }; w.PathoTrial = { DEFAULT_EXAMPLE: {} }; w.Patho3D = { open() {} };
    w.eval(fs.readFileSync(jsFileFor(t, 'js/pathogen.js'), 'utf8'));
    w.PathoUI.renderMolSamples();
    const btn = w.document.querySelector('#p2MolSamples button');
    const attr = btn && (btn.getAttribute('onclick') || '');
    btn.click(); await sleep(20);
    const injected = /__xss/.test(attr) || !!w.__xss;
    const kept = attr.includes('this.dataset.sample') && btn.dataset.sample === payload && w.PathoUI.molSelected === payload && w.__molArgs && w.__molArgs.sample === payload;
    return { ok: !injected && kept, detail: `onclick=${JSON.stringify(attr)} xss=${w.__xss} molSelected=${JSON.stringify(w.PathoUI.molSelected)}` };
  },
  'RT-1 hash 路由白名单只认自有视图: #/constructor 与 #/__proto__ 落回 home, 渲染不抛错; 正常路由不受影响': async t => {
    const r1 = await boot({ target: t, hash: '/constructor', settle: 300 });
    const appHtml = (r1.doc.getElementById('app') || {}).innerHTML || '';
    const c1 = r1.CS.ui.route === 'home' && !appHtml.includes('[object Object]');
    const r2 = await boot({ target: t, hash: '/__proto__', settle: 300 });
    let threw = null; try { r2.CS.render(); } catch (e) { threw = String(e && e.message || e); }
    const c2 = r2.CS.ui.route === 'home' && !threw;
    const r3 = await boot({ target: t, hash: '/settings', settle: 300 });
    const c3 = r3.CS.ui.route === 'settings' && !!r3.doc.querySelector('.settings-layout');
    const r4 = await boot({ target: t, hash: '/tools', settle: 300 });
    const c4 = r4.CS.ui.route === 'tools' && !!r4.doc.querySelector('.tools-grid');
    return { ok: c1 && c2 && c3 && c4, detail: `constructor=${c1} proto=${c2} settings=${c3} tools=${c4}` };
  },
};

const targets = process.argv[2] === 'patched' ? ['patched'] : ['base'];   // 默认: 只验仓库当前源码
const results = {};
for (const t of targets) {
  results[t] = {};
  for (const [name, fn] of Object.entries(checks)) {
    try { results[t][name] = await fn(t); } catch (e) { results[t][name] = { ok: false, detail: 'EXC ' + String(e && e.message || e).slice(0, 160) }; }
  }
}
let fail = 0;
const one = targets.length === 1 ? targets[0] : null;   // 单目标: 读实际跑的那个, 不假定是 patched
for (const name of Object.keys(checks)) {
  const b = results.base && results.base[name], pt = results.patched && results.patched[name];
  const preserve = /\[preserve\]/.test(name);
  let verdict;
  if (one) {
    const r = results[one][name];                       // 仓库内回归: 当前源码必须通过(含 [preserve] 的合法功能)
    verdict = r && r.ok ? 'PASS' : 'FAIL';
  } else {
    verdict = preserve ? (b.ok && pt.ok ? 'OK(legit kept: base PASS → patched PASS)' : 'UNEXPECTED')
                       : (b.ok === false && pt.ok === true ? 'OK(base FAIL → patched PASS)' : 'UNEXPECTED');
  }
  if (verdict === 'UNEXPECTED' || verdict === 'FAIL') fail++;
  console.log(`[${verdict}] ${name}`);
  if (results.base) console.log(`     base:    ${results.base[name].ok ? 'PASS' : 'FAIL'}  ${results.base[name].detail.slice(0, 160)}`);
  if (results.patched) console.log(`     patched: ${results.patched[name].ok ? 'PASS' : 'FAIL'}  ${results.patched[name].detail.slice(0, 160)}`);
}
console.log(fail ? `\n${fail} check(s) not meeting expectation` : '\nAll checks meet expectation');
process.exit(fail ? 1 : 0);
