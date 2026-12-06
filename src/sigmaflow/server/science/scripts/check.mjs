/** Syntax + pure-function checks. No development dependencies. */
import fs from 'node:fs/promises';
import path from 'node:path';
import vm from 'node:vm';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
const root=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'..');
const files=(await fs.readdir(path.join(root,'js'))).filter(f=>f.endsWith('.js'));
for(const file of files){const result=spawnSync(process.execPath,['--check',path.join(root,'js',file)],{encoding:'utf8'});if(result.status)throw new Error(result.stderr);console.log('Syntax OK:',file);}
const local=new Map();const context={CS:{},window:{},localStorage:{getItem:k=>local.get(k),setItem:(k,v)=>local.set(k,v),removeItem:k=>local.delete(k)},EventTarget,Event,console,Date,Math,JSON,Map,Set,setTimeout,URL,Blob};
context.window=context;vm.createContext(context);
for(const file of ['data.js','core.js'])vm.runInContext(await fs.readFile(path.join(root,'js',file),'utf8'),context);
const {CS}=context;
assert.equal(CS.escape('<img onerror="alert(1)">'),'&lt;img onerror=&quot;alert(1)&quot;&gt;');
assert.equal(CS.parseCSV('a,b\r\n"x,y","he said ""hi"""\r\n').rows[1][0],'x,y');
assert.equal(CS.parseCSV('a,b\r\n"x,y","he said ""hi"""\r\n').rows[1][1],'he said "hi"');
assert.equal(CS.parseCSV('a\n1\n2\n3\n',',',2).rows.length,2);
assert.equal(CS.parseCSV('a,b\n"hello\nworld",2').rows[1][0],'hello\nworld');
const seq=CS.sequenceStats('>one\nACGTNN\n>two\nGGCC');
assert.equal(seq.length,2);assert.equal(seq[0].length,6);assert.equal(seq[0].gc,'50.00');assert.equal(seq[0].ambiguous,2);assert.equal(seq[1].gc,'100.00');
assert.equal(CS.sequenceStats('NNNN')[0].gc,null);
assert.throws(()=>CS.sequenceStats('MALFORMED123'));
assert.throws(()=>CS.sequenceStats(''));
assert.ok(CS.csvCell('=SUM(A1:A2)').startsWith('"\''));
console.log('PASS: HTML escaping, CSV parsing/limits, DNA statistics, invalid input, CSV formula escaping.');
// 存盘前必须先确认身份: 未确认时 save() 不写盘(避免覆盖上一位用户的桶)
CS.state.projects.push({id:'unit-test',name:'Persistence check'});
CS.save();
assert.equal(local.has('sigmaflow-science.workspace.v1.alice'),false);
CS.adoptUser('alice');
CS.state.projects.push({id:'unit-test',name:'Persistence check'});
CS.save();
assert.ok(local.get('sigmaflow-science.workspace.v1.alice').includes('unit-test'));
assert.equal(local.get('sigmaflow-science.workspace.v1.last'),'alice');
CS.state.settings.persist=false; CS.save();
assert.equal(local.has('sigmaflow-science.workspace.v1.alice'),false);
assert.equal(local.get('sigmaflow-science.workspace.v1.alice.persist'),'false');
CS.reset();
assert.equal(CS.state.projects.some(p=>p.id==='unit-test'),false);
// 账号隔离: bob 只看到自己的存档, 不继承 alice 的偏好与项目
assert.equal(CS.state.cacheUser,'alice');   // reset 不能把账号归属丢成 anon
CS.state.settings.persist=true; CS.save();
CS.state.settings.theme='dark'; CS.state.projects.push({id:'alice-proj',name:'A'}); CS.save();
assert.ok(local.get('sigmaflow-science.workspace.v1.alice').includes('alice-proj'));
assert.equal(CS.adoptUser('bob'),true);
assert.equal(CS.state.settings.theme,'neumorph');
assert.equal(CS.state.projects.some(p=>p.id==='alice-proj'),false);
assert.equal((CS.state.settings.navVirtual||{}).cell,undefined);
CS.state.settings.navVirtual={cell:true}; CS.save();
assert.equal(JSON.parse(local.get('sigmaflow-science.workspace.v1.bob')).settings.theme,'neumorph');
assert.equal(CS.adoptUser('alice'),true);
assert.equal(CS.state.settings.theme,'dark');
assert.ok(CS.state.projects.some(p=>p.id==='alice-proj'));
assert.equal(CS.navVirtualOn('cell'),false);
assert.equal(JSON.parse(local.get('sigmaflow-science.workspace.v1.bob')).settings.navVirtual.cell,true);
// 输入框"当前项目"取值: 已归档/已删除的项目不算(否则按钮会显示下拉里选不到的旧名字)
CS.state.projects = [{id:'p-arch',name:'虚拟患者',archived:true},{id:'p-live',name:'在用项目',archived:false}];
CS.state.projectId = 'p-arch'; assert.equal(CS.activeProject(), null);
CS.state.projectId = 'p-live'; assert.equal(CS.activeProject().name, '在用项目');
CS.state.projectId = 'p-gone'; assert.equal(CS.activeProject(), null);
CS.state.projectId = null;     assert.equal(CS.activeProject(), null);
console.log('PASS: active project ignores archived/deleted projects.');
console.log('PASS: state saving, persistence opt-out, reset, and per-account isolation.');
// 主题风格目录(core.js CS.themes)与 css/themes.css 一一对应: id 唯一、默认主题合法、
// 非默认主题都有 :root[data-theme=<id>] 覆盖块(漏写会切成"默认风格但名字变了")
{
  const ids = CS.themes.map(t => t.id);
  assert.equal(new Set(ids).size, ids.length, '主题 id 重复');
  assert.equal(CS.defaults().settings.theme, 'neumorph');
  for (const t of CS.themes) assert.ok(t.name && t.desc && t.swatch && t.swatch.bg && t.swatch.accent, `主题 ${t.id} 缺名称/说明/预览色`);
  const themesCss = await fs.readFile(path.join(root, 'css', 'themes.css'), 'utf8');
  for (const id of ids.filter(x => x !== 'neumorph')) assert.ok(themesCss.includes(`:root[data-theme="${id}"]`), `themes.css 缺 ${id} 主题块`);
  const indexHtml = await fs.readFile(path.join(root, 'index.html'), 'utf8');
  assert.ok(indexHtml.includes('css/themes.css') && indexHtml.indexOf('css/app.css') < indexHtml.indexOf('css/themes.css'), 'themes.css 须在 app.css 之后引入');
  CS.state = CS.defaults();
  assert.equal(CS.themeId(), 'neumorph');
  CS.state.settings.theme = 'bogus';
  assert.equal(CS.themeId(), 'neumorph', '未知主题应回落默认');
  CS.state.settings.theme = 'dark';
  assert.equal(CS.themeId(), 'dark');
  console.log(`PASS: theme catalog (${ids.join('/')}) matches css/themes.css, default + fallback resolve.`);
}
