/* 示例 UI mod 入口 — SFM SDK 用法模板(原生 ES module, 免构建)。
 *
 * 可用 API 见 js/sfm.js: registerView / registerCard / registerSetting /
 * call(path, opts) / on(event, fn)。
 * 样式约定: 视图挂在 .sfm-view-host 里, 页头/列表行/状态徽标的样式由
 * app.css 的 .sfm-view-host 段提供(颜色走设计令牌, 随页面主题切换);
 * 这里只写结构, 不要内联颜色。
 */
const state = { note: '未加载' };

async function renderOverview(el) {
  el.innerHTML = '<div class="panel"><div class="setting-row no-divider" id="sfm-demo-list"><p class="tiny muted">加载中…</p></div></div>';
  try {
    const d = await SFM.call('/mods');
    const badge = m => '<span class="sfm-state" data-state="' + m.state + '">' + m.state + (m.stateReason ? ' · ' + m.stateReason : '') + '</span>';
    const rows = (d.mods || []).map(m =>
      '<div class="setting-row compact"><div><h3>' + m.name + ' <span class="sfm-id tiny">v' + m.version + ' · ' + m.id + '</span></h3></div>' + badge(m) + '</div>').join('');
    const list = el.querySelector('#sfm-demo-list');
    if (list) list.outerHTML = '<div class="sfm-list-head"><h2>已装载</h2><span class="count">epoch ' + d.epoch + ' · 共 ' + d.mods.length + ' 个</span></div>' + rows;
  } catch (err) {
    const list = el.querySelector('#sfm-demo-list');
    if (list) list.textContent = '加载失败: ' + (err && err.message || err);
  }
}

SFM.registerView({
  id: 'example-ui-overview',
  title: 'Mod 速览',
  icon: 'grid',
  order: 600,
  nav: false, // 不进侧栏; 入口在 设置 → Mod(见 views.js 的 viewLinks)
  mount: renderOverview,
  unmount() { state.note = '已卸载'; },
});

SFM.registerSetting({
  id: 'example-ui-note',
  render(el) {
    el.innerHTML = '<h3>示例 UI Mod</h3><p class="small muted">这个设置区块同样来自运行时注入的 example-ui。它演示 SFM.registerSetting: 任何 UI mod 都能在 Mod 管理页贡献自己的配置界面。</p>';
  },
});
