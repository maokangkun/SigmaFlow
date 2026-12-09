/** 刷新直落会话页的启动回归(jsdom · 免浏览器 · 免服务)。
 *
 * 现象(用户报): 在 #/chat/<id> 刷新后显示「开始一个新的科研任务」, 切到别的
 * 页面再切回来才看得到内容 —— 说明数据最终是拿得到的, 只是**启动时序**把它
 * 落空了。
 *
 * 根因: 启动期先 `CS.ui.route = applyRoute()`(此时缓存桶还没切到本账号),
 * 随后 `/auth/me` 回来才 `CS.adoptUser(uname)`; adoptUser 换桶时会
 * `CS.state = CS.defaults()` 并把桶内容 applyStored 回去 —— 但 boot 早于它跑过
 * 的 applyRoute 已经把 currentRunId 设好, 而 applyStored 用桶里落盘的
 * currentRunId 覆盖了它。桶里那份是「上一次保存时」的值, 与地址栏无关。
 * 于是首帧落在 applyRoute 设的 id 上, 换桶后再没人重新对齐 hash。
 *
 * 本用例断言「刷新直落 #/chat/<id>」后: 路由是 chat、当前会话是地址栏那个、
 * 且会话消息已从服务端拉到并渲染(而不是空态文案)。
 */
import { boot, sleep } from './harness.mjs';

process.on('uncaughtException', e => { console.log('[uncaught in jsdom]', String((e && e.message) || e).slice(0, 160)); });

const RUN = 'run-e9e5dc6c-4c81-4a83-af20-1988f29ed2d9';

const conversationPage = {
  title: '会话标题', projectId: null, status: 'complete', total: 2, offset: 0, limit: 30,
  content: [
    { role: 'user', content: '这是刷新前的老消息', at: '2026-12-09T10:00:00.000Z' },
    { role: 'assistant', content: '这是助手的回答', at: '2026-12-09T10:00:05.000Z' },
  ],
};

/** 起一次 boot: /conversations/<id>/content 返回上面那条会话。 */
async function bootAtChat({ seedBucket = true } = {}) {
  const r = await boot({
    hash: '/chat/' + RUN,
    settle: 900,
    me: { mode: 'multi', user: { name: 'alice' } },
    seedStorage: ls => {
      // 模拟「上次在这个会话里」的落盘状态: 会话列表 + 该会话的本地副本都在,
      // 而 currentRunId 恰好也是它(最常见的情形)
      if (!seedBucket) return;
      ls.setItem('sigmaflow-science.last', 'alice');
      ls.setItem('sigmaflow-science.alice', JSON.stringify({
        version: 1,
        runs: [{ id: RUN, kind: 'chat', title: '会话标题', messages: [], status: 'complete', progress: 0, transport: 'chat', isDemo: false, createdAt: '2026-12-09T10:00:00.000Z', steps: [] }],
        projects: [], datasets: [], bookmarks: [], notes: {},
        projectId: null,
        currentRunId: RUN,
      }));
    },
    routes: u => {
      if (u.includes('/conversations/' + RUN + '/content')) {
        return { ok: true, status: 200, json: async () => conversationPage, headers: new Map() };
      }
      if (u.includes('/conversations')) {
        return { ok: true, status: 200, json: async () => ({ conversations: [{ id: RUN, title: '会话标题', createdAt: '2026-12-09T10:00:00.000Z' }] }), headers: new Map() };
      }
      return null;
    },
  });
  // 等启动链走完(auth/me → adoptUser → loadProjects → loadConversations → 回源)
  for (let i = 0; i < 60; i++) { await sleep(25); r.CS.render(); }
  r._fetches = r.fetches.filter(f => /conversations|auth\/me/.test(f.url)).map(f => f.method + ' ' + f.url);
  return r;
}

const state = r => ({
  route: r.CS.ui.route,
  currentRunId: r.CS.state.currentRunId,
  runIds: (r.CS.state.runs || []).map(x => x.id),
  msgCount: (r.CS.state.runs.find(x => x.id === RUN) || {}).messages?.length || 0,
  text: (r.doc.querySelector('.conversation') || r.doc.querySelector('#app') || {}).textContent || '',
});

const checks = {
  'RF-1 刷新直落 #/chat/<id>: 路由仍是 chat 且当前会话就是地址栏那个': async () => {
    const r = await bootAtChat();
    const s = state(r);
    return { ok: s.route === 'chat' && s.currentRunId === RUN, detail: JSON.stringify(s).slice(0, 300) + ' fetches=' + JSON.stringify(r._fetches) };
  },
  'RF-2 刷新直落后能看到会话内容(不是「开始一个新的科研任务」空态)': async () => {
    const r = await bootAtChat();
    const s = state(r);
    const empty = /开始一个新的科研任务/.test(s.text);
    return { ok: !empty && s.msgCount >= 2, detail: `emptyState=${empty} msgs=${s.msgCount} runIds=${JSON.stringify(s.runIds)} fetches=${JSON.stringify(r._fetches)} text=${s.text.replace(/\s+/g, ' ').slice(0, 100)}` };
  },
  'RF-3 本地没有该会话副本时(换设备/清缓存)同样能直落并拉到内容': async () => {
    const r = await bootAtChat({ seedBucket: false });
    const s = state(r);
    const empty = /开始一个新的科研任务/.test(s.text);
    return { ok: s.route === 'chat' && s.currentRunId === RUN && !empty && s.msgCount >= 2, detail: JSON.stringify(s).slice(0, 300) };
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
console.log(`\n刷新直落回归: ${pass} 通过 / ${fail} 失败`);
process.exit(fail ? 1 : 0);
