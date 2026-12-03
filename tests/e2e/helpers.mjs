/** E2E 共用工具: 服务探测 / 浏览器启动 / 页面引导 / 会话清理。
 *
 * 服务与模型是外部依赖: 套件在无服务时整体 SKIP(exit 0), 无模型时跳过
 * 需要真实生成的场景(纯 UI 场景照跑) —— make tests 与 CI 不因此挂红。
 */
import { execSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

export const BASE = process.env.SIGMAFLOW_E2E_BASE || 'https://10.140.177.73:8888/sigmaflow';

export async function probe() {
  const out = { base: BASE, up: false, models: false, reason: '' };
  try {
    const r = await fetch(BASE + '/api/health', { signal: AbortSignal.timeout(5000) });
    out.up = r.ok;
  } catch (e) {
    out.reason = String(e.cause?.code || e.message).slice(0, 80);
  }
  if (out.up) {
    try {
      const r = await fetch(BASE + '/api/models', { credentials: 'include', signal: AbortSignal.timeout(5000) });
      const j = await r.json().catch(() => ({}));
      out.models = Array.isArray(j.models) && j.models.length > 0;
    } catch { /* 无模型: UI 场景仍可跑 */ }
  }
  return out;
}

// 套件被整体跳过时的退出码: 与"通过(0)"/"失败(1)"区分开, 让 run.mjs 能
// 如实汇总三态。此前 skip() 直接 exit(0), 运行器把"没跑"计成"通过" ——
// 机器迁移后 chromium 丢失, 浏览器回归全量跳过却仍报 7/7 通过。
export const SKIP_EXIT = 77; // 参考 sysexits 的 EX_NOPERM 惯例: 约定不可用

export function skip(msg) {
  console.log(`SKIP: ${msg}`);
  process.exit(SKIP_EXIT);
}

/** playwright-core 不下载浏览器: 复用本机 ~/.cache/ms-playwright 的 chromium。 */
export function chromiumPath() {
  // PLAYWRIGHT_BROWSERS_PATH 可重定向浏览器安装位置(与官方 CLI 同名同义)
  const cache = process.env.PLAYWRIGHT_BROWSERS_PATH
    ? process.env.PLAYWRIGHT_BROWSERS_PATH
    : path.join(os.homedir(), '.cache/ms-playwright');
  // 目录整体不存在(从未装过 playwright)时 readdirSync 会 ENOENT 崩掉整个套件,
  // 走不到 launch() 的 skip —— 读失败一律视为无 chromium, 交给 skip 兜底
  let dirs = [];
  try {
    dirs = fs.readdirSync(cache).filter(d => /^chromium-\d+$/.test(d)).sort();
  } catch {
    // 缓存目录不存在: 落到下面的环境变量/PATH 兜底, 不再提前返回
  }
  for (const d of dirs.reverse()) {
    for (const sub of ['chrome-linux64/chrome', 'chrome-linux/chrome']) {
      const p = path.join(cache, d, sub);
      if (fs.existsSync(p)) return p;
    }
  }
  // 兜底0: headless shell(playwright 自 1.49 起为无头模式单独下载的精简版,
  // 目录名 chromium_headless_shell-<rev>)。对 DOM/交互类套件与完整版等价;
  // 机器迁移/清理后常见"只剩 headless shell"的状态, 不兜底会让全部浏览器套件
  // 静默退化成 SKIP。依赖 WebGL 的套件向 launch({ webgl: true }) 声明, 由
  // launch 放行软件渲染并实测上下文(见 launch)。
  let shellDirs = [];
  try {
    shellDirs = fs.readdirSync(cache).filter(d => /^chromium_headless_shell-\d+$/.test(d)).sort();
  } catch {
    // 读不到就走后续兜底
  }
  for (const d of shellDirs.reverse()) {
    for (const sub of ['chrome-headless-shell-linux64/chrome-headless-shell', 'chrome-headless-shell-linux/chrome-headless-shell']) {
      const p = path.join(cache, d, sub);
      if (fs.existsSync(p)) return p;
    }
  }
  // 兜底1: 显式指定(SIGMAFLOW_E2E_CHROMIUM=/path/to/chrome)
  if (process.env.SIGMAFLOW_E2E_CHROMIUM && fs.existsSync(process.env.SIGMAFLOW_E2E_CHROMIUM)) {
    return process.env.SIGMAFLOW_E2E_CHROMIUM;
  }
  // 兜底2: PATH 里的系统/conda chromium(如 conda install -c conda-forge chromium)
  for (const name of ['chromium', 'chromium-browser', 'google-chrome', 'google-chrome-stable']) {
    try {
      const which = execSync(`command -v ${name}`, { encoding: 'utf8', stdio: ['ignore','pipe','ignore'] }).trim();
      if (which) return which;
    } catch { /* not on PATH */ }
  }
  return null;
}

let pw = null;
/** 起浏览器。opts.webgl: 套件依赖 WebGL 时声明, 环境给不出上下文则 skip。 */
export async function launch(opts) {
  if (!pw) pw = await import('playwright-core');
  const exe = chromiumPath();
  if (!exe) skip('本机无 chromium 二进制(~/.cache/ms-playwright 或 SIGMAFLOW_E2E_CHROMIUM/PATH); 先跑任意 playwright 安装');
  // --no-sandbox: 容器/CI 内无 userns(如 Lambda 版 chromium 必需);
  // 有系统沙箱的桌面环境同样安全 — 测试负载本就不运行不可信内容
  const args = ['--ignore-certificate-errors', '--no-sandbox', '--disable-setuid-sandbox'];
  if (opts?.webgl) {
    // WebGL 套件: 放行 SwiftShader 软件渲染。无 GPU 的无头环境下浏览器默认不给
    // WebGL 上下文(实测 headless shell 不带此开关: NO_WEBGL; 带上: WebGL2 /
    // ANGLE+SwiftShader), 所以这跟装不装完整版 chromium 无关, 缺的是这个开关。
    // 开关叫 unsafe 是因为软件 GL 实现会暴露给页面内容 —— 这里的浏览器是一次性
    // 的, 只加载本机测试服务上的自有页面, 且本就带 --no-sandbox, 风险面没有
    // 扩大。只对声明了 webgl 的套件加, 其余套件的启动参数不变。
    args.push('--enable-unsafe-swiftshader');
  }
  const browser = await pw.chromium.launch({ executablePath: exe, args });
  // WebGL 感知: 声明了的套件在此实测一次上下文。拿不到属于环境限制, 不是产品
  // 缺陷 —— 交给 skip 如实上报, 而不是让套件对着"不支持 WebGL"的提示去断言
  // 画布然后报假失败。
  if (opts?.webgl && !(await hasWebGL(browser))) {
    await browser.close();
    skip('浏览器无 WebGL 上下文(已放行 SwiftShader 软件渲染仍不可用); 3D 形态回归未执行 —— 换有 GPU 的机器, 或 SIGMAFLOW_E2E_CHROMIUM 指定一个能出 WebGL 的浏览器');
  }
  return browser;
}

async function hasWebGL(browser) {
  const page = await browser.newPage();
  try {
    return await page.evaluate(() => {
      const c = document.createElement('canvas');
      return !!(c.getContext('webgl2') || c.getContext('webgl'));
    });
  } finally {
    await page.close();
  }
}

export async function openPage(browser) {
  const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
  page.on('pageerror', e => { throw new Error('页面异常: ' + String(e).slice(0, 200)); });
  await page.goto(BASE + '/science/#/home', { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => window.CS && CS.state && CS.ui, null, { timeout: 20000 });
  await page.waitForTimeout(1500);
  return page;
}

export async function sendAndWaitDone(page, prompt, { timeout = 180000 } = {}) {
  await page.fill('#composer-text', prompt);
  await page.click('.send-button');
  await page.waitForFunction(() => {
    const r = window.CS && CS.currentRun();
    return r && r.messages.some(m => m.streaming);
  }, null, { timeout: 40000 });
  await page.waitForFunction(() => {
    const r = window.CS && CS.currentRun();
    return r && !r.messages.some(m => m.streaming);
  }, null, { timeout });
}

/** 删除测试会话(标题匹配); 返回删除数。 */
export async function cleanupConversations(page, pattern) {
  return page.evaluate(async re => {
    let n = 0;
    for (const c of CS.ui.conversations || []) {
      if (new RegExp(re).test(c.title || '')) {
        try { await fetch('/sigmaflow/api/conversations/' + c.id, { method: 'DELETE', credentials: 'include' }); n++; } catch {}
      }
    }
    return n;
  }, pattern.source);
}

export function log(key, value) {
  console.log(key, JSON.stringify(value));
}
