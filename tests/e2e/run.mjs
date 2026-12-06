/** E2E 运行器: 顺序执行所有 *.e2e.mjs, 汇总 PASS/FAIL/SKIP。
 * 依赖: tests/e2e/node_modules(首次自动 npm install)。 */
import { execSync, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const dir = path.dirname(fileURLToPath(import.meta.url));
if (!fs.existsSync(path.join(dir, 'node_modules/playwright-core'))) {
  console.log('首次运行: 安装 playwright-core(复用本机 chromium, 不下载浏览器)...');
  try {
    execSync('npm install --no-audit --no-fund', { cwd: dir, stdio: 'inherit' });
  } catch (e) {
    // 离线/registry 不可达: 按套件"环境缺失不挂红"的哲学整体 SKIP,
    // 而不是以一屏 npm 报错砸红 make test-all
    console.log('SKIP: npm install 失败(离线?), E2E 跳过 —— 有网后重跑会自动补装');
    process.exit(0);
  }
}

const suites = fs.readdirSync(dir).filter(f => f.endsWith('.e2e.mjs')).sort();
// 三态汇总: passed / failed / skipped。套件经 helpers.skip() 以 SKIP_EXIT(77)
// 退出 —— 此前它 exit(0), 运行器把"环境缺失没跑"计成"通过"(机器迁移后
// chromium 丢失, 浏览器回归全量跳过却报 7/7 通过)。
const SKIP_EXIT = 77;
let pass = 0, fail = 0, skipped = 0;
const skipLines = [];
for (const suite of suites) {
  console.log(`\n===== ${suite} =====`);
  // 用管道而非 inherit 收集 stdout: 需要 SKIP 行做归因(可选依赖 vs 基础设施缺失)。
  const r = spawnSync(process.execPath, [path.join(dir, suite)], { encoding: 'utf8', timeout: 8 * 60 * 1000 });
  // 两路都转发: 断言失败的栈走 stderr, 只转 stdout 会让失败套件在日志里
  // 只剩一行 "FAILED" 而看不到原因。
  if (r.stdout) process.stdout.write(r.stdout);
  if (r.stderr) process.stderr.write(r.stderr);
  if (r.status === SKIP_EXIT) {
    skipped++;
    // 取最后一条 SKIP 行(一个套件里可能先后打印多条, 以终结它的那条为准)
    const lines = r.stdout.split(/\r?\n/).filter(l => l.startsWith('SKIP: '));
    skipLines.push({ suite, why: lines.length ? lines.pop() : 'SKIP: (未给出原因)' });
    continue;
  }
  if (r.status !== 0) {
    // status 为 null = 被信号终止(超时/被杀), 同样是失败而非通过
    fail++;
    console.error(`^^^ ${suite} FAILED (${r.status === null ? `signal ${r.signal}` : `exit ${r.status}`})`);
  }
  else pass++;
}

console.log(`\nE2E 汇总: ${pass} 通过 / ${fail} 失败 / ${skipped} 跳过 (共 ${suites.length} 套)`);
if (skipped) {
  console.log('\n跳过明细:');
  for (const s of skipLines) console.log(`  - ${s.suite}: ${s.why}`);
}
// 跳过分两类: "无可用模型"是可选依赖(冒烟用空模型库, 属预期); 其余(缺
// chromium / 缺 jsdom / 服务不可达)意味着该层回归此刻根本没在跑 —— 必须
// 醒目说出, 不能淹没在上面的汇总行里。
const infra = skipLines.filter(s => !/无可用模型|需要真实生成/.test(s.why));
if (infra.length) {
  console.log(`\n⚠ 注意: ${infra.length} 个套件因环境缺失未执行 —— 这部分回归当前没有被覆盖:`);
  for (const s of infra) console.log(`  ! ${s.suite}: ${s.why}`);
}
process.exit(fail ? 1 : 0);
