/* Shared state and safe local utilities. */
(() => {
  'use strict';
  // 单页应用路由: 刷新时禁止浏览器恢复上次滚动位置(会话页头部会先落在视口外
  // 上方, 渲染完再跳回, 观感很差), 一律从顶部开始, 由路由切换统一 scrollTo
  // (history 只在浏览器存在; 无 DOM 环境(check.mjs/node)下跳过)
  if (typeof history !== 'undefined' && 'scrollRestoration' in history) history.scrollRestoration = 'manual';
  if (typeof window !== 'undefined' && window.scrollTo) window.scrollTo(0, 0);
  // 同域下可能并存多套部署(/…/sigmaflow/ 与 /…/pathoseer/): 缓存键加上部署前缀,
  // 否则两套系统会互相读到对方的主题、侧栏开关与项目缓存。未配置时保持原键名不变。
  const key = 'sigmaflow-science.workspace.v1'
    + (((typeof window !== 'undefined' && window.__DEPLOY) || {}).publicPath || '').replace(/[^a-z0-9]+/gi, '-');
  // 部署配置(服务端注入 window.__DEPLOY): 标题/主题/隐藏页面/功能开关。
  // 未注入时回落到通用默认名。
  const DEPLOY = (typeof window !== 'undefined' && window.__DEPLOY) || {};
  CS.deploy = DEPLOY;
  CS.brand = DEPLOY.title || '科研工作空间';
  CS.brandShort = DEPLOY.short || CS.brand;
  CS.feature = name => !(DEPLOY.features && DEPLOY.features[name] === false);
  // 三种"根"不要混用:
  //   deployPrefix()  部署对外前缀: 根部署为 publicPath(如 /pathoseer), 否则空串。
  //                   用于拼 <prefix>/api、<prefix>/workspace/。
  //   appRoot()       science 应用根 <prefix>/science/; 未配置 publicPath 的部署由
  //                   location 推断(把当前模块地址去重)。plague 等子应用相对它解析。
  //   assetBase()     构建产物里的相对资源(/a/、/vendor/、/science/m/)所在目录 ——
  //                   等于本模块地址去掉文件名。契约: 无论部署在 /science/ 还是
  //                   /<prefix>/science/, 资源与 index.html 同目录; 不走 appRoot(),
  //                   因为 Caddy 的 handle_path 会把 /sigmaflow/science/ 剥成 /science/,
  //                   那时 appRoot() 推出来是 /science, 拼出的 /science/m/... 在网关下没有路由。
  CS.deployPrefix = () => {
    if (typeof DEPLOY.publicPath === 'string') return DEPLOY.publicPath;
    const p = typeof location !== 'undefined' ? location.pathname : '';
    const m = p.match(/^(.*)\/science(\/|$)/);
    return m ? m[1] : '';
  };
  CS.appRoot = () => {
    const prefix = CS.deployPrefix();
    if (!prefix) {
      // 兜底: 从本模块地址推断(不看 location.pathname —— 前缀代理会剥掉前缀,
      // 地址栏仍是 /<prefix>/science/ 而服务端只看到 /science/)。
      const self = (typeof document !== 'undefined' && document.currentScript && document.currentScript.src) || '';
      const m = self.match(/^(.*\/science\/)(?:a|js)\/[^/]*\.js$/);
      if (m) return m[1].replace(/\/$/, '');
    }
    return prefix + '/science';
  };
  CS.assetBase = () => {
    if (DEPLOY.assetBase) return String(DEPLOY.assetBase).replace(/\/$/, '');
    const self = (typeof document !== 'undefined' && document.currentScript && document.currentScript.src) || '';
    const m = self.match(/^(.*)\/[^/]*\.js$/);
    if (m) return m[1];
    const p = typeof location !== 'undefined' ? location.pathname : '';
    return p.replace(/index\.html$/, '').replace(/\/$/, '');
  };
  // 部署在子路径下被反代剥掉前缀时(/pathoseer/api -> /api), 浏览器地址栏仍在 /pathoseer/science/, 相对资源会错;
  // 这里把这种形态重定向到带尾斜杠的地址。
  if (typeof location !== 'undefined' && /\/science$/.test(location.pathname) && !/{/.test(location.pathname)) {
    try { location.replace(location.pathname + '/' + location.hash); return; } catch (e) {}
  }
  // 本地缓存按账号隔离: 每个账号一个桶(key.<slug>), 而 key 本身只存
  // "上一位使用者"的指针。否则同一浏览器换账号会继承上一位用户的设置、
  // 侧栏开关与项目缓存(实测过项目串号)。身份确认前只读指针桶、不写盘。
  const slugOf = u => String(u || '').trim().toLowerCase().replace(/[^a-z0-9_.-]+/g, '_').slice(0, 48) || 'anon';
  const keyFor = u => key + '.' + slugOf(u);
  let pointerUser = '';
  try { pointerUser = localStorage.getItem(key + '.last') || ''; } catch {}
  let bucketKey = keyFor(pointerUser);
  CS.bucketKey = () => keyFor(CS.state.cacheUser);
  const clone = x => JSON.parse(JSON.stringify(x));
  CS.escape = value => String(value ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  CS.uid = (prefix = 'id') => prefix + '-' + (globalThis.crypto?.randomUUID?.() || Date.now().toString(36) + Math.random().toString(36).slice(2, 9));
  CS.formatBytes = bytes => { if (!bytes) return '0 B'; const units = ['B', 'KB', 'MB', 'GB']; const i = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), 3); return `${(bytes / 1024 ** i).toFixed(i ? 1 : 0)} ${units[i]}`; };
  CS.today = () => new Date().toISOString().slice(0, 10);
  CS.time = value => new Date(value).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' });
// 素材 URL 加版本戳(构建号): 配合服务端 immutable 长缓存, 刷新不再重下 10MB 级素材,
// 素材更新后构建号变化自然换 URL。
CS.assetUrl = p => {
  const v = (typeof window !== 'undefined') ? window.__ASSETV : null;
  if (!v || !p || /^data:|^https?:|\?v=/.test(p)) return p;
  return p + (p.indexOf('?') >= 0 ? '&' : '?') + 'v=' + v;
};
// 按需加载重型脚本(cell3d 3D 内核/xterm 终端/patient 生理引擎): 首屏不下载,
// 走进用到它们的页面时再注入; 同一 key 只注入一次, 并发调用共享同一个 Promise。
CS._lazy = {};
CS.ensureLazy = (...keys) => {
  const loads = keys.filter(k => !CS._lazy[k]).map(k => {
    const url = (window.__LAZY || {})[k];
    if (!url) return Promise.resolve(false);
    CS._lazy[k] = new Promise(resolve => {
      const s = document.createElement('script');
      s.src = url; s.async = false;
      s.onload = () => resolve(true);
      s.onerror = () => { CS._lazy[k] = null; resolve(false); };
      document.head.appendChild(s);
    });
    return CS._lazy[k];
  });
  return Promise.all(loads).then(() => true);
};
// 串行版: 有依赖顺序的脚本(先 xterm 再 fit 插件)按序注入
CS.ensureLazySeq = async (...keys) => { for (const k of keys) await CS.ensureLazy(k); return true; };
// ---- 端砚点阵光斑: 点阵纸面上一个看不见的圆, 圆内的点更深、越靠圆心越实, 圆外渐隐回浅点。
// 圆心沿一条**随机闭合曲线**在整个页面上游走(曲线是整数次谐波叠加 r(θ)=1+Σa_k·cos(kθ+φ_k),
// 首尾天然重合), 每走两圈换一条 —— 换之前先把圆心按 smoothstep 在新旧两条曲线上插值过去,
// 所以看不到跳变; 单帧位移另有硬上限兜底。鼠标在页面里时圆心循着指针走、随速度收窄,
// 停下 1.2s 后重新漫游。chat / trace / 登录页不显示这一层。
// 只写 CSS 变量, 不碰布局。
CS.dotGlow = (() => {
  let frame = 0, live = false, t = 0, last = 0, lastPaint = 0;
  const PERIOD = 46000;      // 漫游一圈约 46s
  const HARMONICS = 6;       // 随机曲线的谐波数
  const LOOPS = 1;           // 一条曲线走几圈后换下一条(约 46s 换一次形状)
  const CROSS_MS = 2400;     // 换曲线时的插值时长
  const TAU_FOLLOW = 70;     // 跟随鼠标的逼近时间常数(ms)
  const TAU_ROAM = 150;      // 漫游时的逼近时间常数(ms)
  const IDLE_MS = 1200;      // 指针停下多久后重新漫游
  const MAX_STEP = 42;       // 漫游时单帧最大位移(px)
  const MAX_STEP_FOLLOW = 180; // 跟随鼠标时放宽: 光斑要能跟上一次大跳
  const R_BASE = 240, R_MIN = 190, R_MAX = 290, R_TAU = 260;
  const HIDDEN_ROUTES = ['chat', 'trace', 'auth'];
  // 涟漪(点击): 每次点击向外散出 3 道环, 程序生成并复用
  const RIPPLE_LAYERS = 3;
  const RIPPLE_LIFE = 1400;     // ms
  const RIPPLE_SPAN = 300;      // 每道环最终半径(像素)
  const RIPPLE_GAP = 160;       // 各道环的出发延迟(ms)
  const root = () => document.documentElement;
  const vw = () => window.innerWidth || 1440, vh = () => window.innerHeight || 900;

  // 随机设计一条闭合曲线, 并按视口长宽比铺满(留 3% 边)
  const design = () => {
    const hs = [];
    for (let k = 1; k <= HARMONICS; k++) {
      const a = k === 1 ? 0.30 + Math.random() * 0.22 : (0.05 + Math.random() * 0.24) / k;
      hs.push([k, a, Math.random() * Math.PI * 2]);
    }
    let lo = Infinity, hi = -Infinity;
    for (let i = 0; i < 96; i++) {
      const th = (i / 96) * Math.PI * 2;
      let r = 1;
      for (const [k, a, p] of hs) r += a * Math.cos(k * th + p);
      lo = Math.min(lo, r); hi = Math.max(hi, r);
    }
    const d = (hi - lo) / (hi + lo);
    const c = { hs, sx: 0.97 * 48 / (1 + d), sy: 0.97 * 44 / (1 + d) };
    // 保底: 中心包围盒至少 64% x 58%, 不会抽到一条只在中间打转的窄曲线
    let bx0 = 1e9, bx1 = -1e9, by0 = 1e9, by1 = -1e9;
    const p = {};
    for (let i = 0; i < 96; i++) {
      at(c, (i / 96) * Math.PI * 2, p);
      bx0 = Math.min(bx0, p.x); bx1 = Math.max(bx1, p.x);
      by0 = Math.min(by0, p.y); by1 = Math.max(by1, p.y);
    }
    c.sx *= Math.max(1, 64 / Math.max(bx1 - bx0, 0.01));
    c.sy *= Math.max(1, 58 / Math.max(by1 - by0, 0.01));
    return c;
  };
  const at = (c, th, out) => {
    let r = 1;
    for (const [k, a, p] of c.hs) r += a * Math.cos(k * th + p);
    out.x = 50 + c.sx * r * Math.cos(th);
    out.y = 50 + c.sy * r * Math.sin(th);
    return out;
  };

  let cur = design(), next = null, crossAt = 0, curveId = 0;
  const pos = { x: 62, y: 32 };
  let rad = R_BASE;
  const mouse = { x: 50, y: 50, inside: false, at: -1e9, px: 0, py: 0, pt: 0, v: 0 };
  const a1 = {}, a2 = {};
  const ripples = [];
  let rippleSeq = 0;
  // 涟漪层延时建: core.js 会被无 DOM 的环境单独求值(语法检查),
  // 顶层直接 createElement 会在那里抛 ReferenceError
  const ensureRipples = () => {
    if (ripples.length || typeof document === 'undefined' || !document.body) return;
    for (let i = 0; i < RIPPLE_LAYERS; i++) {
      const el = document.createElement('div');
      el.className = 'dy-ripple';
      el.dataset.ripple = String(i);
      document.body.appendChild(el);
      ripples.push({ el, t0: -1 });
    }
  };

  const paint = () => {
    const s = root().style;
    s.setProperty('--dy-dot-x', pos.x.toFixed(2) + '%');
    s.setProperty('--dy-dot-y', pos.y.toFixed(2) + '%');
    s.setProperty('--dy-dot-r', Math.round(rad) + 'px');
  };
  const step = now => {
    if (!live) return;
    const dt = last ? Math.min(now - last, 120) : 16;
    last = now;
    t += (dt / PERIOD) * Math.PI * 2;
    // 走满 LOOPS 圈: 设计下一条, 从此刻起在新旧两条曲线上插值
    if (!next && t >= LOOPS * Math.PI * 2) { next = design(); crossAt = now; }

    at(cur, t, a1);
    let tx = a1.x, ty = a1.y;
    if (next) {
      at(next, t, a2);
      const k = Math.min(1, (now - crossAt) / CROSS_MS);
      const s = k * k * (3 - 2 * k);            // smoothstep: 起止都不带速度
      tx = a1.x + (a2.x - a1.x) * s;
      ty = a1.y + (a2.y - a1.y) * s;
      // t 已比新曲线多走了一段, 按比例折回去, 接上时相位是连续的
      if (k >= 1) { cur = next; next = null; t = t % (Math.PI * 2); curveId++; }
    }
    const following = mouse.inside && now - mouse.at < IDLE_MS;
    if (following) { tx = mouse.x; ty = mouse.y; }

    // 逼近: 时间常数换算成每帧系数(与帧率无关); 单帧位移封顶, 任何跳变都过不去
    const W = vw(), H = vh();
    let dx = tx - pos.x, dy = ty - pos.y;
    const len = Math.hypot(dx * W / 100, dy * H / 100);
    const cap = following ? MAX_STEP_FOLLOW : MAX_STEP;
    if (len > cap) { const k = cap / len; dx *= k; dy *= k; }
    const ease = 1 - Math.exp(-dt / (following ? TAU_FOLLOW : TAU_ROAM));
    pos.x += dx * ease; pos.y += dy * ease;

    // 半径: 鼠标越快收得越窄, 更聚焦
    const rt = (R_BASE + 18 * Math.sin(t + 0.7)) * (following ? Math.max(0.72, 1 - mouse.v / 2600) : 1);
    rad += (Math.min(R_MAX, Math.max(R_MIN, rt)) - rad) * (1 - Math.exp(-dt / R_TAU));

    if (now - lastPaint >= 32) {
      paint(); paintRipples(now); lastPaint = now;
      if (document.body.dataset.dotglowCurve !== String(curveId))
        document.body.dataset.dotglowCurve = String(curveId);
    }
    frame = requestAnimationFrame(step);
  };
  // 涟漪: 半径用缓出曲线扩散, 透明度四分之三处前保持, 之后渐隐
  const paintRipples = now => {
    for (let i = 0; i < ripples.length; i++) {
      const r = ripples[i];
      if (r.t0 < 0) continue;
      const age = now - r.t0 - i * RIPPLE_GAP;
      if (age < 0) { r.el.style.display = 'none'; continue; }
      const k = age / RIPPLE_LIFE;
      if (k >= 1) { r.t0 = -1; r.el.style.display = 'none'; r.el.style.opacity = '0'; continue; }
      const ease = 1 - Math.pow(1 - k, 2.2);              // 先快后慢, 像水面
      const st = r.el.style;
      st.display = 'block';
      st.setProperty('--dy-ripple-r', Math.round(10 + ease * RIPPLE_SPAN) + 'px');
      st.opacity = String(k < 0.35 ? 1 : Math.pow(1 - (k - 0.35) / 0.65, 0.85));
    }
  };
  const burst = (xPct, yPct) => {
    ensureRipples();
    rippleSeq++;
    rippleSeq %= 1e6;
    const now = performance.now();
    for (const r of ripples) {
      r.t0 = now;
      const st = r.el.style;
      st.display = 'block';
      st.setProperty('--dy-ripple-x', xPct.toFixed(2) + '%');
      st.setProperty('--dy-ripple-y', yPct.toFixed(2) + '%');
      st.setProperty('--dy-ripple-r', '10px');
      st.opacity = '1';
    }
    document.body.dataset.dotglowRipple = String(rippleSeq);
  };
  const stop = () => {
    live = false; last = 0; lastPaint = 0;
    if (frame) cancelAnimationFrame(frame);
    frame = 0;
    const s = root().style;                     // 停在固定位置, 与 css 的静态规则一致
    s.setProperty('--dy-dot-x', '62%'); s.setProperty('--dy-dot-y', '32%');
    s.setProperty('--dy-dot-r', '200px');
    for (const r of ripples) { r.t0 = -1; r.el.style.display = 'none'; }
  };
  const hiddenRoute = () => HIDDEN_ROUTES.includes(CS.ui && CS.ui.route);
  // 由 app.js 在每次渲染后调用: 主题/动效/路由任一变化都重新对表
  const sync = () => {
    if (typeof window === 'undefined' || typeof document === 'undefined' || !window.requestAnimationFrame) return;
    const systemCalm = typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches;
    const theme = CS.themeId() === 'duanyan' && CS.dotGlowEnabled !== false;
    const calm = CS.state.settings.reducedMotion || systemCalm;
    const mode = !theme || hiddenRoute() ? 'hidden' : calm ? 'off' : 'on';
    document.body.dataset.dotglow = mode;
    if (mode !== 'on') { stop(); return; }
    ensureRipples();
    if (live) return;
    live = true;
    paint();
    frame = requestAnimationFrame(step);
  };
  if (typeof document !== 'undefined' && document.addEventListener) {
    // 指针: 跟随; 离开页面、失焦或按键(打字)都回到漫游
    document.addEventListener('pointermove', e => {
      const now = performance.now();
      const dtm = now - mouse.pt;
      if (mouse.pt && dtm > 0 && dtm < 400) {
        const d = Math.hypot(e.clientX - mouse.px, e.clientY - mouse.py);
        mouse.v = 0.7 * mouse.v + 0.3 * (d / dtm) * 1000;      // 平滑速度 px/s
      }
      mouse.px = e.clientX; mouse.py = e.clientY; mouse.pt = now;
      mouse.x = (e.clientX / vw()) * 100; mouse.y = (e.clientY / vh()) * 100;
      mouse.inside = true; mouse.at = now;
    }, { passive: true });
    document.addEventListener('pointerleave', () => { mouse.inside = false; }, { passive: true });
    window.addEventListener('blur', () => { mouse.inside = false; });
    // 点击(左键/触控): 在指针处放一次涟漪; 右键菜单与滚动不算
    document.addEventListener('pointerdown', e => {
      if (e.button !== 0 || document.body.dataset.dotglow !== 'on') return;
      burst((e.clientX / vw()) * 100, (e.clientY / vh()) * 100);
    }, { passive: true });
    document.addEventListener('keydown', () => { mouse.at = -1e9; }, true);
    // 标签页隐藏时停摆(省电), 回来继续
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) stop();
      else sync();
    });
  }
  return { sync, stop };
})();
CS.elapsedMs = ms => {
  // 不足一秒时用 ms 呈现, 避免 trace 里常见的小耗时被整成 0s
  const n = Math.max(0, Number(ms) || 0);
  if (n < 1000) return Math.round(n) + 'ms';
  const s = Math.round(n / 1000);
  if (s < 60) return s + 's';
  const m = Math.floor(s / 60);
  if (m < 60) return m + 'm' + String(s % 60).padStart(2, '0') + 's';
  const h = Math.floor(m / 60);
  return h + 'h' + String(m % 60).padStart(2, '0') + 'm' + String(s % 60).padStart(2, '0') + 's';
};
CS.elapsed = start => {
  const s = Math.max(0, Math.floor((Date.now() - new Date(start).getTime()) / 1000));
  if (s < 60) return s + 's';
  const m = Math.floor(s / 60);
  if (m < 60) return m + 'm' + String(s % 60).padStart(2, '0') + 's';
  const h = Math.floor(m / 60);
  return h + 'h' + String(m % 60).padStart(2, '0') + 'm' + String(s % 60).padStart(2, '0') + 's';
};
CS.tokRateText = m => {
  if (!m || !m.tokens) return '';
  const seconds = m.streaming ? (Date.now() - new Date(m.at).getTime()) / 1000 : (m.elapsed || 0) / 1000;
  if (seconds <= 0) return '';
  return (m.tokens / seconds).toFixed(1) + ' tok/s';
};
CS.num = tokens => Math.round(tokens || 0).toLocaleString();
// 中文数量级缩写(Token 用量统计卡): 1.2亿 / 45.6万 / 123
// Agent 工具分组键: 内置工具中高频六件套另立"基础"组, 其余内置进"高级"; MCP/Sciverse/arXiv 按各自 origin
CS.BASIC_TOOL_IDS = ['bash', 'edit', 'read', 'write', 'grep', 'ask'];
CS.toolGroupKey = t => ((t && (t.origin || 'builtin')) === 'builtin' && CS.BASIC_TOOL_IDS.includes(t && t.id)) ? 'builtin_basic' : (t && t.origin) || 'builtin';
CS.usageNum = n => {
  n = Math.round(n || 0);
  if (n >= 1e8) return (n / 1e8).toFixed(1) + '亿';
  if (n >= 1e4) return (n / 1e4).toFixed(1) + '万';
  return n.toLocaleString();
};
// 上下文 token 估算(近似值): 中文≈0.6 token/字, 其他≈1 token/4.6 字符,
// 按真实 glm-5.3 usage 校准过; 服务端另有 sys/tools 的精确口径(/context-info)
CS.estimateTokens = text => {
  if (!text) return 0;
  let cjk = 0;
  for (const ch of text) {
    const c = ch.codePointAt(0);
    if ((c >= 0x4e00 && c <= 0x9fff) || (c >= 0x3000 && c <= 0x303f) || (c >= 0xff00 && c <= 0xffef)) cjk++;
  }
  return Math.round(cjk * 0.6 + (text.length - cjk) / 4.6);
};
// 无 ~ 前缀的紧凑数(标题栏 usage 行等真实口径展示), 与 kfmt 同一套 M/K 阶梯
CS.knum = n => CS.kfmt(n).slice(1);
// 标题栏 usage 行: 全会话累计的输入/输出/缓存读取(计费口径, 含压缩前历史) + 上下文占比
CS.chatUsage = () => {
  const msgs = CS.currentRun()?.messages || [];
  let tin = 0, tout = 0, tcache = 0;
  msgs.forEach(m => { if (m.role === 'assistant') { tin += m.promptTokens || 0; tout += m.tokens || 0; tcache += m.cacheTokens || 0; } });
  const ctx = CS.contextUsage();
  return { tin, tout, tinCache: tcache, pct: ctx.pct, win: ctx.window };
};
// 会话元数据: 开始时间 / 总耗时 / 消息数 / 工具调用次数(含 ask 卡)
CS.chatMeta = () => {
  const run = CS.currentRun();
  const msgs = run?.messages || [];
  let start = null, end = null, tools = 0, elapsed = 0, hasElapsed = false;
  msgs.forEach(m => {
    const t = m.at ? Date.parse(m.at) : NaN;
    if (!isNaN(t)) { if (start === null || t < start) start = t; if (end === null || t > end) end = t; }
    if (m.role === 'assistant') {
      tools += (m.tools?.length || 0) + (m.asks?.length || 0);
      if (typeof m.elapsed === 'number' && m.elapsed > 0) { elapsed += m.elapsed; hasElapsed = true; }
    }
  });
  // 进行中的本轮回复: 计入实时已过时间, 让总耗时在生成期间跳动
  msgs.forEach(m => {
    if (m.role === 'assistant' && m.streaming && m.at) {
      const t = Date.parse(m.at);
      if (!isNaN(t)) { elapsed += Math.max(0, Date.now() - t); hasElapsed = true; }
    }
  });
  if (start === null) {
    const c = run?.createdAt ? Date.parse(run.createdAt) : NaN;
    if (!isNaN(c)) { start = c; end = c; }
  }
  // 旧存档没有每轮 elapsed: 回退首末时间差口径
  if (!hasElapsed && start !== null) elapsed = Math.max(0, (end || start) - start);
  return { start, end, elapsed: Math.round(elapsed), msgs: msgs.length, tools };
};
// 时长紧凑展示: 45秒 / 12分 / 1时23分 / 2天4时
CS.fmtDur = ms => {
  const s = Math.max(0, Math.round((ms || 0) / 1000));
  if (s < 60) return s + '秒';
  const m = Math.floor(s / 60), sec = s % 60;
  if (m < 60) return sec ? m + '分' + sec + '秒' : m + '分';
  const h = Math.floor(m / 60), mm = m % 60;
  if (h < 24) return h + '时' + String(mm).padStart(2, '0') + '分';
  const d = Math.floor(h / 24), hh = h % 24;
  return d + '天' + hh + '时';
};
// 日期时间紧凑展示: 10-20 14:02; 跨年时带上年份 25-12-03 14:02
CS.fmtDT = ts => {
  const d = new Date(ts);
  if (isNaN(d.getTime())) return '—';
  const p = n => String(n).padStart(2, '0');
  const base = p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
  return d.getFullYear() === new Date().getFullYear() ? base : String(d.getFullYear() % 100) + '-' + base;
};
// 路径紧凑展示: 保留尾段(目录名在尾部更有辨识度), 超长时用前省略号
CS.tpath = (s, max = 20) => {
  s = (s || '').trim();
  if (!s || s.length <= max) return s;
  return '…' + s.slice(-(max - 1));
};
// 消息分类 (标题栏轨迹热力图的颜色): user/think/tool/reply/system
CS.msgKind = m => {
  if (m.role === 'user') return 'user';
  if (/^\[Conversation compressed/.test(m.content || '')) return 'system';
  if (m.role !== 'assistant') return m.role === 'system' ? 'system' : 'reply';
  if (m.tools?.length || m.asks?.length) return 'tool';
  if ((m.reasoning || '').trim()) return 'think';
  return 'reply';
};
// token 数值的紧凑展示: ~850 / ~1.7K / ~67.7K / ~131K; 到 M 用 M 单位(~1M / ~1.2M), 不到的才用 K
CS.kfmt = n => {
  n = Math.round(n || 0);
  if (n < 1000) return '~' + n;
  // 999.5K 起四舍五入会进到 1000K, 一并按 M 口径展示, 避免“1000K”这种写法
  if (n >= 999500) {
    const m = n / 1e6;
    const one = Math.round(m * 10) / 10;
    return '~' + (m >= 100 ? Math.round(m) : (one % 1 ? one : one.toFixed(0))) + 'M';
  }
  const k = n / 1000;
  return '~' + (k < 100 ? Math.round(k * 10) / 10 : Math.round(k)) + 'K';
};
// 当前会话的上下文占用估算: 系统提示词 + 工具定义 + 对话消息(含草稿)
// 对话部分优先用最近一次请求的真实 promptTokens 锚定, 其后新增内容再用启发式估算
// 成本格式化: 大数取整, 小数保留有效位
CS.fmtCost = u => {
  if (!u || u <= 0) return '—';
  if (u >= 100) return '$' + Math.round(u).toLocaleString('en-US');
  if (u >= 1) return '$' + u.toFixed(2);
  if (u >= 0.01) return '$' + u.toFixed(3);
  return '$' + u.toFixed(4);
};
// 压缩契约口径: 最后一张摘要卡(含)之后 + 卡本身 的对话上下文估算。
// 在压缩前后各调用一次, 口径一致才能如实反映压缩收益
CS.contractMsgsEst = () => {
  const all = CS.currentRun()?.messages || [];
  let cardIdx = -1;
  all.forEach((m, i) => { if (String(m.content || '').startsWith('[Conversation compressed')) cardIdx = i; });
  const slice = cardIdx >= 0 ? all.slice(cardIdx) : all;
  const est = slice.reduce((sum, m) => sum + CS.estimateTokens(m.content), 0);
  return est + 9 * slice.length;
};
CS.contextUsage = () => {
  const model = CS.ui.models.find(x => x.id === CS.state.settings.modelId);
  const win = model?.contextWindow || 131072;
  const info = CS.ui.contextInfo || {};
  // 服务端未就绪时的回退值: 与实测(新会话首轮 ≈2780 prompt tokens)校准的常数
  const sysT = info.systemTokens || 183;
  const toolT = info.toolsTokens || 2570;
  // 压缩契约口径: 最后一张摘要卡(含)之后的消息才真正发给模型
  const all = CS.currentRun()?.messages || [];
  let cardIdx = -1;
  all.forEach((m, i) => { if (String(m.content || '').startsWith('[Conversation compressed')) cardIdx = i; });
  const msgs = cardIdx >= 0 ? all.slice(cardIdx) : all;
  let anchorIdx = -1, anchorP = 0;
  msgs.forEach((m, i) => { if (m.role === 'assistant' && m.promptTokens) { anchorIdx = i; anchorP = m.promptTokens; } });
  // 优先用 contextTokens(最后一轮当次 prompt = 真实窗口占用)。老的 promptTokens 是
  // 单次请求内 max_turn 多轮循环的累计值, 不能当窗口占用锚点(旧数据无 contextTokens 时回退)。
  let ctxP = 0;
  msgs.forEach((m, i) => { if (m.role === 'assistant' && m.contextTokens) { if (i >= anchorIdx) { ctxP = m.contextTokens; anchorIdx = i; } } });
  if (ctxP && anchorP && ctxP <= anchorP) { /* 旧数据: contextTokens 缺失 */ }
  const useCtx = ctxP > 0 && ctxP >= anchorP;
  // 锚点只在其含义成立时使用: 锚点应远大于固定开销(sys+tools); 荒谬值(超窗口)不采信, 回退逐条估算
  const winLimit = Math.floor(win * 0.98);
  if (useCtx) anchorP = ctxP;
  if (anchorP > winLimit) { anchorIdx = -1; }
  // 老数据识别: promptTokens 若是 max_turn 多轮循环的累计值, 会远超逐条估算的总和;
  // 超出 25 倍视为口径污染, 回退逐条估算(新数据有 contextTokens, 不走本分支)
  if (!useCtx && anchorIdx >= 0) {
    const estAll = msgs.reduce((a, m) => a + CS.estimateTokens(m.content), 0);
    if (anchorP - sysT - toolT > estAll * 25) anchorIdx = -1;
  }
  let base = 0, after = 0, count = 0;
  if (anchorIdx >= 0 && anchorP > sysT + toolT) {
    base = Math.max(0, anchorP - sysT - toolT);
    for (let j = anchorIdx + 1; j < msgs.length; j++) { after += CS.estimateTokens(msgs[j].content); count++; }
    count++;
  } else {
    anchorIdx = -1;
    msgs.forEach(m => { base += CS.estimateTokens(m.content); count++; });
  }
  const draft = (CS.ui.composer || '').trim();
  if (draft) { after += CS.estimateTokens(draft); count++; }
  const msgsT = Math.max(0, base + after + 9 * count);  // 每条消息约 9 token 模板开销(实测)
  const total = sysT + toolT + msgsT;
  // 一位小数: 工具定义是大头(~28k), 消息压缩的收益在 131k 窗口里不足 1%,
  // 整数百分比会完全吞掉这个变化, 展示小数让压缩效果可见
  const pct = Math.min(100, Math.round(total / win * 1000) / 10);
  return { sysT, toolT, msgsT, total, window: win, pct };
};
CS.tokRateTag = m => {
  const text = CS.tokRateText(m);
  if (!text) return '';
  return `<span class="tok-rate"${m.streaming ? ` data-start="${m.at}"` : ''}>${text}</span>`;
};
  // 文件预览语法着色: json/jsonl 与通用代码共用一个 tokenizer(按 kind 走分部表达),
  // 每个 token 独立转义防 XSS; 分类规则简单但覆盖 md/json/代码类文件的主要场景。
  const FS_KW = new Set(('def class import from return if elif else for while try except finally with as pass break continue in is not and or lambda none true false self yield raise assert async await del global nonlocal ' +
    'function const let var new this typeof instanceof export default extends super null undefined void of case switch do then fi until range dim sub mkdir cd ls cat echo exit local readonly declare shift ' +
    'select insert update delete join on group by order limit create table drop alter index where values set ' +
    'func type struct impl use pub fn match mod crate loop ref mut if let else static enum trait').split(" "));
  const FS_KW_RE = /(\/\*[\s\S]*?\*\/|\/\/[^\n]*|#(?!!)[^\n]*|<!--[\s\S]*?-->)|("(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`)|(\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b)|([A-Za-z_$][\w$]*)/g;
  const FS_JSON_RE = /("(?:[^"\\]|\\.)*")(\s*:)|("(?:[^"\\]|\\.)*")|(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)|\b(true|false|null)\b/g;
  CS.fsHighlight = (code, lang) => {
    code = String(code == null ? '' : code);
    const E = t => t.replace(/[&<>]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
    if (lang === 'json' || lang === 'jsonl') {
      let out = '', last = 0, m;
      FS_JSON_RE.lastIndex = 0;
      while ((m = FS_JSON_RE.exec(code))) {
        out += E(code.slice(last, m.index));
        if (m[1]) out += `<span class="tk-k">${E(m[1])}</span>` + E(m[2] || '');
        else if (m[3]) out += `<span class="tk-s">${E(m[3])}</span>`;
        else if (m[4]) out += `<span class="tk-n">${E(m[4])}</span>`;
        else if (m[5]) out += `<span class="tk-k">${E(m[5])}</span>`;
        last = m.index + m[0].length;
      }
      return out + E(code.slice(last));
    }
    let out = '', last = 0, m;
    FS_KW_RE.lastIndex = 0;
    while ((m = FS_KW_RE.exec(code))) {
      out += E(code.slice(last, m.index));
      if (m[1]) out += `<span class="tk-c">${E(m[1])}</span>`;
      else if (m[2]) out += `<span class="tk-s">${E(m[2])}</span>`;
      else if (m[3]) out += `<span class="tk-n">${E(m[3])}</span>`;
      else if (m[4]) out += FS_KW.has(m[4].toLowerCase()) ? `<span class="tk-k">${E(m[4])}</span>` : E(m[4]);
      last = m.index + m[0].length;
    }
    return out + E(code.slice(last));
  };

CS.datetime = value => {
  const d = new Date(value);
  const date = d.toLocaleDateString('zh-CN', { month: '2-digit', day: '2-digit' });
  const time = d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' });
  return `${date} ${time}`;
};
const _markdownCache = new Map();  // key: 原文, value: 消毒后 HTML; 流式重渲染时命中缓存, 避免整段会话反复解析
CS.markdown = text => {
  const _mdKey = String(text ?? '');
  if (_markdownCache.has(_mdKey)) return _markdownCache.get(_mdKey);
  // DOM 白名单消毒: 只保留安全的标签与属性, 拒绝一切事件属性与 javascript:/data: URL。
  // 相比正则方案, DOM 解析不存在实体编码(如 &#111;nerror)等绕过方式。
  const doc = new DOMParser().parseFromString(marked.parse(String(text ?? ''), { breaks: true }), 'text/html');
  const allowedTags = new Set(['A','B','I','EM','STRONG','U','S','DEL','SUP','SUB','P','BR','UL','OL','LI','BLOCKQUOTE','CODE','PRE','H1','H2','H3','H4','H5','H6','HR','TABLE','THEAD','TBODY','TR','TH','TD','SPAN','DIV','IMG','INPUT']);
  const safeUrl = value => {
    try { const u = new URL(value, location.href); return ['http:', 'https:', 'mailto:'].includes(u.protocol) ? u.href : null; }
    catch { return null; }
  };
  doc.body.querySelectorAll('*').forEach(el => {
    if (!allowedTags.has(el.tagName)) { el.replaceWith(...el.childNodes); return; }
    [...el.attributes].forEach(attr => {
      const name = attr.name.toLowerCase();
      let keep = false;
      if (el.tagName === 'A' && name === 'href') keep = true;
      if (el.tagName === 'IMG' && (name === 'src' || name === 'alt')) keep = true;
      if (el.tagName === 'INPUT' && ['checked', 'disabled', 'type'].includes(name)) keep = true;
      if (!keep) { el.removeAttribute(attr.name); return; }
      if (name === 'href' || name === 'src') {
        const safe = safeUrl(attr.value);
        if (safe === null) el.removeAttribute(attr.name);
        else el.setAttribute(name, safe);
      }
    });
  });
  const html = doc.body.innerHTML;
  if (_markdownCache.size > 500) _markdownCache.clear();  // 上限保护, 防止超长会话内存膨胀
  _markdownCache.set(_mdKey, html);
  return html;
};
  CS.date = value => new Date(value).toLocaleDateString('zh-CN', { month: '2-digit', day: '2-digit' });
  CS.relative = value => { const delta = Math.max(0, Date.now() - new Date(value).getTime()); return delta < 60000 ? '刚刚' : delta < 3600000 ? `${Math.floor(delta / 60000)} 分钟前` : delta < 86400000 ? `${Math.floor(delta / 3600000)} 小时前` : CS.date(value); };
  CS.download = (name, body, type = 'text/plain;charset=utf-8') => {
    const blob = body instanceof Blob ? body : new Blob([body], { type });
    const url = URL.createObjectURL(blob); const a = document.createElement('a');
    a.href = url; a.download = name; document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1500);
  };
  CS.csvCell = value => {
    let str = String(value ?? '');
    // Prevent spreadsheet formula interpretation when exporting user-provided values.
    if (/^[=+@\-\t\r]/.test(str)) str = "'" + str;
    return '"' + str.replace(/"/g, '""') + '"';
  };
  CS.parseCSV = (text, delimiter = ',', maxRows = 101) => {
    const rows = []; let row = [], field = '', quoted = false;
    text = text.replace(/^\uFEFF/, '');
    for (let i = 0; i < text.length; i++) {
      const c = text[i];
      if (c === '"') { if (quoted && text[i + 1] === '"') { field += '"'; i++; } else quoted = !quoted; }
      else if (c === delimiter && !quoted) { row.push(field); field = ''; }
      else if ((c === '\n' || c === '\r') && !quoted) {
        if (c === '\r' && text[i + 1] === '\n') i++;
        row.push(field); if (row.some(v => v.trim() !== '')) rows.push(row); row = []; field = '';
        if (rows.length >= maxRows) return { rows, limited: true };
      } else field += c;
    }
    if (field || row.length) { row.push(field); rows.push(row); }
    return { rows, limited: false, incompleteQuote: quoted };
  };
  CS.sequenceStats = text => {
    if (!text.trim()) throw new Error('请先输入 DNA 序列或 FASTA 文本。');
    if (text.length > 1000000) throw new Error('本地工具最多处理 1 MB 文本，请使用后端处理大文件。');
    let entries = [], current = { name: 'sequence_1', sequence: '' };
    for (const line of text.split(/\r?\n/)) {
      if (!line.trim()) continue;
      if (line.startsWith('>')) { if (current.sequence) entries.push(current); current = { name: line.slice(1).trim() || 'unnamed', sequence: '' }; }
      else current.sequence += line.replace(/\s/g, '').toUpperCase();
    }
    if (current.sequence) entries.push(current);
    if (!entries.length) throw new Error('未找到序列正文。');
    entries = entries.map(entry => {
      if (/[^ACGTRYSWKMBDHVN]/.test(entry.sequence)) throw new Error('仅接受 DNA IUPAC 字符 A/C/G/T/R/Y/S/W/K/M/B/D/H/V/N；请检查非序列文本。');
      const counts = Object.fromEntries(['A', 'C', 'G', 'T', 'N'].map(base => [base, entry.sequence.split(base).length - 1]));
      const canonical = counts.A + counts.C + counts.G + counts.T;
      return { name: entry.name, length: entry.sequence.length, counts, ambiguous: entry.sequence.length - canonical, gc: canonical ? ((counts.G + counts.C) / canonical * 100).toFixed(2) : null };
    });
    return entries;
  };
  // 页面主题风格(设置 → 外观与交互): swatch 给选择卡片画缩略预览, 与 css/themes.css
  // 的 :root[data-theme=<id>] 一一对应(默认的 neumorph 即 tokens.css, check.mjs 校验)
  CS.themes = [
    { id: 'neumorph', name: '新拟态', desc: '默认风格。柔和的双向投影、浅灰底色、紫色点缀。', swatch: { bg: '#f3f4f6', sidebar: '#eef0f3', surface: '#f7f8fa', accent: '#7775b6', ink: '#292d3c', line: '#e1e4eb', radius: '16px', shadow: '5px 5px 10px #dfe2e9aa,-5px -5px 10px #ffffffcc', panelLine: '#ffffffba' } },
    { id: 'flat', name: '简约扁平', desc: '去掉投影，用细线分隔，更紧凑利落。', swatch: { bg: '#f5f6f8', sidebar: '#ffffff', surface: '#ffffff', accent: '#6f6cd6', ink: '#1f2430', line: '#e2e5ea', radius: '12px', shadow: '0 1px 2px #1e22310a', panelLine: '#e2e5ea' } },
    { id: 'dark', name: '暗色', desc: '深色底、浅色字，弱光环境下更舒适。', swatch: { bg: '#0f1115', sidebar: '#15181d', surface: '#1b1f26', accent: '#8e8cf0', ink: '#e4e7ee', line: '#2a303a', radius: '14px', shadow: '0 6px 16px #00000080', panelLine: '#ffffff14' } },
    { id: 'paper', name: '暖纸', desc: '米黄纸色配衬线标题，适合长时间阅读。', swatch: { bg: '#f3eee4', sidebar: '#ece6d9', surface: '#fbf8f1', accent: '#a9622f', ink: '#3a3126', line: '#ddd3c1', radius: '10px', shadow: '0 2px 6px #7a6a4f1f', panelLine: '#e9e1d2' } },
    { id: 'duanyan', name: '书生端砚', desc: '参照书生·端砚：纸白底、墨青字、蓝色点缀、点阵纸面。', swatch: { bg: '#fdfcf8', sidebar: '#fbfaf6', surface: '#ffffff', accent: '#0d53de', ink: '#1a2332', line: '#e8e4d9', radius: '12px', shadow: '0 2px 6px #0f1c2e14', panelLine: '#ece8dd', dots: '#d8d3c6' } },
  ];
  CS.themeId = () => (CS.themes.some(t => t.id === CS.state.settings.theme) ? CS.state.settings.theme : 'neumorph');
  // 侧栏里可选的"虚拟"页面: 默认不在导航显示, 由 设置 -> 外观与交互 逐个打开。
// 关掉的页面路由也不可达(parseHash 落回 home 并提示去设置打开, 见 app.js) ——
// 深链 #/pathogen 之类同样被拦。
CS.virtualNav = [
  ['cell', '虚拟细胞'],
  ['patient', '虚拟患者'],
  ['pathogen', '虚拟病原体'],
  ['plague', '虚拟疫情'],
  ['fly', '虚拟果蝇'],
];
// 某一项当前是否显示: settings.navVirtual 是 { id: true/false } 的稀疏表, 缺省即关闭
CS.navVirtualOn = id => {
  // 部署配置里 hiddenNav 的页面一律不可见、不可访, 与用户自己关掉的效果一致
  if ((DEPLOY.hiddenNav || []).indexOf(id) >= 0) return false;
  return !!(CS.state.settings.navVirtual && CS.state.settings.navVirtual[id]);
};
// 能否把会话关联到该项目: 已归档的不行(归档 = 不再往里写), 未知项目放行
// (项目列表可能还没拉回来, 不能因为"没查到"就丢掉会话的归属)。
CS.canTargetProject = id => {
  const p = ((CS.state || {}).projects || []).find(x => x.id === id);
  return !p || !p.archived;
};
// 当前关联项目: 已归档或已删除的不算。否则输入框会显示一个下拉里根本选不到的
// 项目名(实测: 只剩已归档的内置环境项目时, 按钮显示"虚拟患者", 列表却是空的)。
CS.activeProject = () => {
  const st = CS.state || {};
  if (!st.projectId) return null;
  // 当前项目必须属于当前选中机器: 切到远端机器后本机项目不再显示在按钮上
  const mid = (CS.ui && CS.ui.selectedMachine) || 'local';
  return (st.projects || []).find(p => p.id === st.projectId && !p.archived && (p.machine || 'local') === mid) || null;
};
// 部署配置里的公共只读数据记录(真实文件): 不进 localStorage, 每次按 window.__DEPLOY
// 重建 —— 配置改了刷新即生效, 也不会被某个账号的旧存档盖住。
CS.deployDatasets = () => ((typeof window !== 'undefined' && window.__DEPLOY) || {}).dataSets || [];
CS.applyDeployDatasets = list => {
  const mine = CS.deployDatasets();
  if (!mine.length || !Array.isArray(list)) return list;
  const ids = new Set(mine.map(d => d.id));
  return [...mine.map(r => ({ ...r, source: 'demo', deploy: true, added: '' })), ...list.filter(d => !ids.has(d.id))];
};
CS.defaults = () => ({
    // 新账号不预置任何项目: 首次进入就是空白, 由用户自建。
    // (演示项目仍在 CS.data.projects 里作为演示模板, 但不再写进新账号的默认状态)
    // 部署配置里的公共只读数据记录一并进默认数据表: 初始化/重置/换账号都经
    // 过这里, 否则新账号(无存档, applyStored 提前 return)看不到它们
    version: 1, projects: [], datasets: CS.applyDeployDatasets(clone(CS.data.datasets)), runs: [],
    bookmarks: [], notes: {}, projectId: null, currentRunId: null,
    settings: { persist: true, contrast: false, reducedMotion: !!((DEPLOY.defaults || {}).reducedMotion), theme: ((DEPLOY.defaults || {}).theme) || 'neumorph', mode: 'local', endpoint: (typeof window !== 'undefined' && window.__API_BASE) || '/sigmaflow/api', inspector: true, model: 'openrouter/free', modelId: null, apiKey: '', lastTest: null, notifySound: true, soundVolume: 1, enterSend: true, autoScroll: true, toolGroupsOpen: {}, uiScale: 100, terminalTheme: 'monokai', navVirtual: {} },
    cacheUser: '',
    username: '',
    me: null
  });
  let stored;
  try { stored = JSON.parse(localStorage.getItem(bucketKey) || 'null'); } catch { CS.storageUnavailable = true; }
  CS.state = CS.defaults();
  // 把一个桶里的存档套到当前 state 上(启动时读指针桶, 身份确认后读自己的桶)
  const applyStored = st => {
    if (!st || st.version !== 1) return;
    for (const field of ['projects', 'datasets', 'runs', 'bookmarks']) if (Array.isArray(st[field])) CS.state[field] = st[field];
    CS.state.datasets = CS.applyDeployDatasets(CS.state.datasets);
    if (st.settings && typeof st.settings === 'object') Object.assign(CS.state.settings, st.settings);
    if (st.notes && typeof st.notes === 'object') CS.state.notes = st.notes;
    CS.state.projectId = st.projectId || null; CS.state.currentRunId = st.currentRunId || null;
  };
  CS.applyStored = applyStored;
  applyStored(stored);
  try { if (localStorage.getItem(bucketKey + '.persist') === 'false') CS.state.settings.persist = false; } catch {}
  // A browser refresh must not silently restart an execution.
  CS.state.runs.forEach(run => { if (['running', 'connecting'].includes(run.status)) { run.status = run.transport === 'remote' ? 'error' : 'paused'; run.reloaded = true; if (run.transport === 'remote') run.error = '页面已重新加载；服务端任务可能继续运行。请重连以同步状态。'; } });
  // 清除刷新前残留的流式标记: 消息以 streaming:true 落盘后, 若中途刷新页面,
  // 没有对应的生成循环来清除它, 会让 favicon/绿点永远误判为"生成中";
  // 工具调用的 running 标记同样属于页面内存态, 刷新后一并清除。
  // 未回答的 ask 也一并标记失效: 服务端已随断开取消了等待者。
  CS.state.runs.forEach(run => (run.messages || []).forEach(m => { delete m.streaming; (m.tools || []).forEach(t => { delete t.running; }); (m.blocks || []).forEach(b => { if (b.type === 'ask' && !b.answered) b.stale = true; }); }));
  // 压缩等待消息若因刷新中断, 直接丢弃(id 无主的占位卡没有意义)
  CS.state.runs.forEach(run => { (run.messages || []).forEach(m => { if (m.compactPending) { (run.messages || []).splice(run.messages.indexOf(m), 1); } }); });
  CS.ui = {
    route: 'home', admin: null, isAdmin: false, mobileSidebar: false, composer: '', attachments: [],
    filters: { data: '', dataTab: 'all', project: '', projectTab: 'active', literature: '', paperTab: 'all', tools: '', toolTab: 'all' },
    datasetSelection: new Set(), resultTab: 'overview', markerSearch: '', group: 'all', zoom: 1,
    workflowId: 'singlecell', workflowCategory: 'all', datasetId: 'ds-pbmc', organism: 'Homo sapiens', advanced: false,
    minGenes: 200, maxMito: 20, activeTool: 'sequence', sequence: CS.data.sampleFASTA, sequenceResult: null,
    modal: null, expandedLogs: new Set(), selectedCell: null, note: '', apiHealth: null,
    machines: [], machinesLoaded: false, selectedMachine: 'local', canManageMachines: false,
    machineMenu: false, machineSearch: '',
    userMenu: false, authTab: 'login', modelMenu: false, projectMenu: false, projectSettingsMenu: null, expandedProjects: new Set(), conversations: [], settingsTab: (() => { try { const t = localStorage.getItem(bucketKey + '.settingsTab'); return ['general','appearance','usage','privacy','agent','tools','skills','mcp','mods','keys','sysprompt','context'].includes(t) ? t : 'general'; } catch { return 'general'; } })(), models: [], providers: [], edit: null, providerModels: null, draftModelName: '', draftProviderId: null, dropdown: null, pendingDelete: null, modelsLoaded: false, thinkingOpen: false, thinkingText: '', toolsOpen: false, blockOpen: {}, askOpen: {}, planMode: false, canJumpLatest: false, contextInfo: null, contextMenu: false, agentTools: null, toolDraft: null,  agentSkills: null, skillDraft: null, mcpServers: null, mcpDraft: null, systemPrompt: null, syspromptDraft: null, tokens: null, tokensDraft: null, fsCollapsed: false, fs: null, terminal: { open: false, cols: 0, rows: 0 }, compactCollapsedSet: new Set()
  };
  // 侧栏项目折叠状态持久化: 记录用户显式展开的项目, 刷新后保持一致。
  try { const fold = JSON.parse(localStorage.getItem(bucketKey + '.fold') || 'null'); if (Array.isArray(fold)) CS.ui.expandedProjects = new Set(fold.map(String)); } catch {}
  CS.persistFold = () => { try { localStorage.setItem(bucketKey + '.fold', JSON.stringify([...CS.ui.expandedProjects])); } catch {} };
  CS.expandProject = id => { if (id && !CS.ui.expandedProjects.has(id)) { CS.ui.expandedProjects.add(id); CS.persistFold(); } };
  // 侧栏「项目」大类的整体折叠: 隐藏全部项目行与会话列表, 新建入口保留。
  try {
    CS.ui.projectsCollapsed = localStorage.getItem(bucketKey + '.foldProj') === '1';
    CS.ui.unassignedCollapsed = localStorage.getItem(bucketKey + '.foldLoose') === '1';
  } catch {}
  CS.persistFoldSection = () => { try { localStorage.setItem(bucketKey + '.foldProj', CS.ui.projectsCollapsed ? '1' : '0'); } catch {} };
  CS.persistFoldLoose = () => { try { localStorage.setItem(bucketKey + '.foldLoose', CS.ui.unassignedCollapsed ? '1' : '0'); } catch {} };
  CS.ui.fsCollapsed = localStorage.getItem(bucketKey + '.foldFs') === '1';
  CS.ui.sidebarFolded = localStorage.getItem(bucketKey + '.foldBar') === '1';
  // 虚拟细胞页状态: 当前模型(4 类, 默认动物)与自动旋转开关(会话内, 不持久化)
  CS.ui.cellModel = 'animal';
  CS.ui.cellAutoRotate = true;
  CS.persistFoldBar = () => { try { localStorage.setItem(bucketKey + '.foldBar', CS.ui.sidebarFolded ? '1' : '0'); } catch {} };
  CS.ui.terminal.width = Number(localStorage.getItem(bucketKey + '.termW')) || 480;
  CS.persistTermWidth = () => { try { localStorage.setItem(bucketKey + '.termW', String(CS.ui.terminal.width)); } catch {} };
  CS.persistFoldFs = () => { try { localStorage.setItem(bucketKey + '.foldFs', CS.ui.fsCollapsed ? '1' : '0'); } catch {} };
  CS.files = new Map(); // File objects only live in memory; raw file bytes never enter localStorage.
  CS.save = () => {
    try {
      // 身份确认前一律不写: 否则"上一位用户的指针桶"会被当前这次登录的数据覆盖
      if (!CS.state.identityResolved) return;
      const bk = CS.bucketKey();
      localStorage.setItem(bk + '.persist', String(CS.state.settings.persist));
      if (!CS.state.settings.persist) { localStorage.removeItem(bk); return; }
      // 部署数据记录是配置派生的, 落盘会把"某次打开时的配置"固化成账号状态
      const state = { ...CS.state, runs: CS.state.runs.slice(-40), datasets: CS.state.datasets.filter(d => !d.deploy) };
      localStorage.setItem(bk, JSON.stringify(state));
    } catch { CS.storageUnavailable = true; }
  };
  // 归零只清当前账号的桶(不碰其他账号)。登出时不调它:
  // 那会把该用户的偏好也清掉。
  CS.reset = () => {
    // 只清当前账号的桶; 身份归属(cacheUser/identityResolved)必须保留 ——
    // 否则之后的 save() 会把默认值写进 anon 桶, 而不是该用户的桶
    const bk = CS.bucketKey();
    const keepUser = CS.state.cacheUser, keepResolved = CS.state.identityResolved;
    try { for (const suf of ['', '.persist', '.fold', '.foldProj', '.foldLoose', '.foldFs', '.foldBar', '.termW', '.settingsTab', '.uploads']) localStorage.removeItem(bk + suf); } catch {}
    CS.state = CS.defaults();
    CS.state.cacheUser = keepUser; CS.state.identityResolved = keepResolved;
    CS.files.clear(); CS.ui.attachments = []; CS.ui.datasetSelection.clear(); CS.save();
  };
  // 确认当前账号后切换到它自己的桶: 换账号不继承上一位用户的
  // 设置/项目/侧栏开关。返回 true 表示真的换了桶(需重新渲染)。
  CS.adoptUser = uname => {
    const u = String(uname || '');
    const changed = !CS.state.identityResolved || CS.state.cacheUser !== u;
    CS.state.identityResolved = true;
    CS.state.cacheUser = u;
    try { localStorage.setItem(key + '.last', u); } catch {}
    if (!changed) return false;
    const keepEndpoint = CS.state.settings.endpoint;
    const keepMe = CS.state.me, keepUsername = CS.state.username;
    let raw = null;
    try { raw = JSON.parse(localStorage.getItem(keyFor(u)) || 'null'); } catch {}
    CS.state = CS.defaults();
    // me/登录名不属于本地缓存: 重置 state 后必须原样放回,
    // 否则调用方之后读 CS.state.me 得到 null(界面掉登录态、桶键变 anon)
    CS.state.me = keepMe; CS.state.username = keepUsername;
    CS.state.settings.endpoint = keepEndpoint;
    CS.state.cacheUser = u; CS.state.identityResolved = true;
    applyStored(raw);
    try { if (localStorage.getItem(keyFor(u) + '.persist') === 'false') CS.state.settings.persist = false; } catch {}
    // 旁路键(折叠/终端宽/设置页标签)同样按账号重读
    try {
      const fold = JSON.parse(localStorage.getItem(keyFor(u) + '.fold') || 'null');
      CS.ui.expandedProjects = new Set(Array.isArray(fold) ? fold.map(String) : []);
      CS.ui.projectsCollapsed = localStorage.getItem(keyFor(u) + '.foldProj') === '1';
      CS.ui.unassignedCollapsed = localStorage.getItem(keyFor(u) + '.foldLoose') === '1';
      CS.ui.fsCollapsed = localStorage.getItem(keyFor(u) + '.foldFs') === '1';
      CS.ui.sidebarFolded = localStorage.getItem(keyFor(u) + '.foldBar') === '1';
      const tw = Number(localStorage.getItem(keyFor(u) + '.termW'));
      if (tw) CS.ui.terminal.width = tw;
      const tab = localStorage.getItem(keyFor(u) + '.settingsTab');
      if (tab !== null) CS.ui.settingsTab = tab;
    } catch {}
    bucketKey = keyFor(u);
    return true;
  };
  CS.currentRun = () => CS.state.runs.find(r => r.id === CS.state.currentRunId);
  CS.currentProject = () => CS.state.projects.find(p => p.id === CS.state.projectId) || CS.state.projects[0];
  CS.workflow = id => CS.data.workflows.find(w => w.id === id) || CS.data.workflows[0];
  CS.statusLabel = status => ({ awaiting: '等待确认', running: '执行中', paused: '已暂停', cancelled: '已取消', complete: '已完成', error: '连接异常', connecting: '连接中' }[status] || status);
  CS.bus = new EventTarget();
  CS.emit = type => CS.bus.dispatchEvent(new Event(type));
  CS.toast = (message, type = 'success') => {
    const node = document.createElement('div'); node.className = 'toast ' + type;
    node.innerHTML = CS.icon(type === 'error' ? 'info' : 'checkcircle') + `<span>${CS.escape(message)}</span>`;
    document.getElementById('toast-root').append(node); setTimeout(() => node.remove(), 4200);
  };
  CS.report = run => {
    const project = CS.state.projects.find(p => p.id === (run?.projectId || CS.state.projectId));
    return `# ${CS.brand} · 演示分析记录\n\n> 本报告是界面演示，不是真实生物学分析结果。所有图表与分析指标均为合成示例。\n\n## 项目\n${project?.name || '未指定'}\n\n## 研究问题\n${run?.prompt || 'PBMC 单细胞图谱交互演示'}\n\n## 执行状态\n${run ? CS.statusLabel(run.status) : '示例预览'}\n\n## 输入记录\n${(run?.datasetIds || ['ds-pbmc']).map(id => '- ' + (CS.state.datasets.find(d => d.id === id)?.name || id)).join('\n')}\n\n## 流程\n${(run?.steps || CS.workflow('singlecell').steps.map(s => ({title:s[0]}))).map((s, i) => `${i + 1}. ${s.title}`).join('\n')}\n\n## 参数\n\`\`\`json\n${JSON.stringify(run?.config || {}, null, 2)}\n\`\`\`\n\n## 说明与限制\n- 没有对上传文件执行单细胞、差异表达或任何模型推理。\n- 图表为固定种子生成的合成数据，不支持科研或临床结论。\n- 本地序列统计是独立的真实浏览器计算，与演示分析流程不同。\n- 原始文件仅保留在当前页面内存，不会由演示流程上传。\n\n生成时间：${new Date().toISOString()}\n`;
  };
})();
