/** 状态栏(输入框下方硬件信息条)回归(jsdom · 免浏览器 · 免服务)。
 *
 * 覆盖两条曾经出问题/新增的契约:
 *   HB-1 非管理员拿到的 /system 是脱敏视图(没有 cpu.model / disk.path / gpus[].name),
 *        渲染不能抛异常 —— 修复前 s.gpus[0].name.replace(...) 抛 TypeError, innerHTML
 *        赋值被跳过, 状态栏永远停在骨架动画上(线上复现, 只有普通账号中招)。
 *   HB-2 features.hardwareBar=false 时整条不渲染(PathoSeer 用法); 默认(true)渲染。
 *
 * 断言对象是 DOM 状态, 不是视觉; 像素观感由用户验收。
 */
import { boot, sleep } from './harness.mjs';

process.on('uncaughtException', e => { console.log('[uncaught in jsdom]', String((e && e.message) || e).slice(0, 160)); });

// 与 science.py::_redact_system_stats 的非管理员返回完全同形: 无型号/无路径名
const REDACTED = {
  os: 'Ubuntu 24.04.1 LTS',
  cpu: { cores: 128, usage: 8.7 },
  memory: { used_gb: 98.6, total_gb: 1007.5, percent: 9.8 },
  disk: { used_gb: 2277.0, total_gb: 3519.8, percent: 68.2 },
  disks: [{ used_gb: 2277.0, total_gb: 3519.8, percent: 68.2 }, { used_gb: 0.0, total_gb: 503.8, percent: 0.0 }],
  gpus: [{ usage: 0.0, mem_used_gb: 71.6, mem_total_gb: 80.0 }, { usage: 12.5, mem_used_gb: 54.8, mem_total_gb: 80.0 }],
  net: { up_bps: 1234.5, down_bps: 987654.0 },
};
// 管理员视图: 带型号与路径
const FULL = {
  ...REDACTED,
  cpu: { model: 'Intel(R) Xeon(R) Platinum 8358P CPU @ 2.60GHz', cores: 128, usage: 8.7 },
  disk: { ...REDACTED.disk, path: '/data' },
  disks: [{ ...REDACTED.disks[0], path: '/data' }],
  gpus: REDACTED.gpus.map(g => ({ ...g, name: 'NVIDIA A100-SXM4-80GB' })),
};

/** 起一次 boot, 挂一个会话页(状态栏只在非 home 渲染), 并让 /system 返回 payload。 */
const TARGET = process.argv[2] || 'base';   // 'patched' = 读 tests/e2e/patched/js/*.js(修复前/后对照)

async function bootChat({ system = REDACTED, deploy = null }) {
  const now = new Date().toISOString();
  const r = await boot({
    target: TARGET,
    hash: '/home',
    settle: 700,
    routes: u => (u.includes('/system') ? { ok: true, status: 200, json: async () => system, headers: new Map() } : null),
  });
  if (deploy) r.w.__DEPLOY = deploy;
  r.CS.state.runs.push({ id: 'run-hb', kind: 'chat', title: 't', projectId: null, prompt: '', datasetIds: [], config: {},
    messages: [{ role: 'user', content: 'x', at: now }], status: 'complete', progress: 0, transport: 'chat', isDemo: false, createdAt: now, steps: [] });
  r.CS.state.currentRunId = 'run-hb';
  r.CS.ui.route = 'chat';
  r.CS.render();
  return r;
}

const barStats = r => {
  const el = r.doc.getElementById('sys-stats');
  if (!el) return { present: false };
  return {
    present: true,
    skel: el.querySelectorAll('.sys-skel').length,
    lines: el.querySelectorAll('.sys-line').length,
    gpuCards: el.querySelectorAll('.sys-gpu').length,
    gpuModel: (el.querySelector('.sys-gpu-model') || {}).textContent || '',
    text: (el.textContent || '').replace(/\s+/g, ' ').trim(),
  };
};

const checks = {
  'HB-1 脱敏视图(无 cpu.model/disk.path/gpus[].name)下状态栏照常渲染, 不再卡在骨架条': async () => {
    const r = await bootChat({ system: REDACTED });
    // 轮询 3s 一次; 等待第一次渲染完成(修复前这里永远等不到)
    for (let i = 0; i < 30 && barStats(r).skel > 0; i++) { await sleep(100); r.CS.emit('render'); }
    const s = barStats(r);
    const ok = s.present && s.skel === 0 && s.lines >= 1
      && /CPU 128核/.test(s.text) && /内存/.test(s.text) && /网速/.test(s.text)
      && s.gpuCards === 2 && s.gpuModel === '' && !/undefined|NaN|null/.test(s.text + s.gpuModel);
    return { ok, detail: JSON.stringify(s).slice(0, 400) };
  },
  'HB-2 管理员视图保留型号与卡数标签(功能不被容错改动削弱)': async () => {
    const r = await bootChat({ system: FULL });
    for (let i = 0; i < 30 && barStats(r).skel > 0; i++) { await sleep(100); r.CS.emit('render'); }
    const s = barStats(r);
    const ok = s.present && s.skel === 0 && s.gpuCards === 2 && /A100-SXM4-80GB/.test(s.gpuModel) && /×2/.test(s.gpuModel);
    return { ok, detail: JSON.stringify(s).slice(0, 400) };
  },
  'HB-3 features.hardwareBar=false 时整条不渲染(PathoSeer 用法), 也不发 /system 请求': async () => {
    const r = await bootChat({ system: REDACTED });
    // 关掉开关后重渲染(模拟部署配置下发 false)
    r.w.__DEPLOY = { features: { hardwareBar: false } };
    r.CS.feature = name => !(r.w.__DEPLOY.features && r.w.__DEPLOY.features[name] === false);
    r.CS.render();
    const s = barStats(r);
    const hits = r.fetches.filter(f => f.url.includes('/system')).length;
    const ok = !s.present && hits === 0;
    return { ok, detail: `present=${s.present} systemFetches=${hits}` };
  },
  'HB-4 默认(无部署配置)仍渲染状态栏, 开关不误伤默认部署': async () => {
    const r = await bootChat({ system: FULL });
    r.CS.render();
    const s = barStats(r);
    return { ok: s.present === true, detail: `present=${s.present} feature=${r.CS.feature('hardwareBar')}` };
  },
};

let pass = 0, fail = 0;
for (const [name, fn] of Object.entries(checks)) {
  try {
    const out = await fn();
    if (out.ok) { pass++; console.log(`PASS  ${name}`); }
    else { fail++; console.log(`FAIL  ${name}\n      ${out.detail}`); }
  } catch (e) {
    fail++; console.log(`FAIL  ${name}\n      threw: ${String((e && e.stack) || e).slice(0, 400)}`);
  }
}
console.log(`\n状态栏回归: ${pass} 通过 / ${fail} 失败`);
process.exit(fail ? 1 : 0);
