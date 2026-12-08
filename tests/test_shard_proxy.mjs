/**
 * science_shard_proxy 的纯函数契约(不需要起服务, 不需要浏览器)。
 *
 * 重点是"坏输入不能让代理进程挂掉": forward/forwardUpgrade 在 http 回调里
 * 同步调用 pick(), 那里抛出的异常是未捕获异常, 会让整个代理退出 ——
 * 一个客户端发个畸形 cookie 就能打断所有人的服务。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const src = fs.readFileSync(
  path.join(here, '..', 'src', 'sigmaflow', 'server', 'science_shard_proxy.js'),
  'utf8'
);
// 抽真实源码里的这几个纯函数来测(不执行 listen 相关代码)
const from = src.indexOf('function hash32');
const to = src.indexOf('function upstreamHeaders');
assert.ok(from > 0 && to > from, '代理源码结构变了, 需要同步本测试');
const factory = new Function(
  'COOKIE_NAME',
  'PORTS',
  'STICKY',
  src.slice(from, to) + '\nreturn { pick, readCookie, userOf };'
);
const { pick, readCookie } = factory('sigmaflow_session', [1, 2], true);

// 正常 cookie 解析出名字
assert.equal(readCookie('sigmaflow_session=alice.1.2', 'sigmaflow_session'), 'alice.1.2');

// 畸形百分号转义: 不抛异常, 按原样返回(随后 userOf 拿不到合法三段式 -> 回落 worker 0)
const bad = ['%zz', '%E0%A4%A', '%', 'a%zzb'];
for (const v of bad) {
  let out;
  assert.doesNotThrow(() => {
    out = readCookie('sigmaflow_session=' + v, 'sigmaflow_session');
  }, `畸形 cookie ${v} 抛异常了`);
  assert.equal(typeof out, 'string');
}

// 真正要守的: pick() 对畸形 cookie 不抛, 且回落到 worker 0
for (const cookie of bad.map((v) => 'sigmaflow_session=' + v)) {
  const req = { headers: { cookie } };
  let port;
  assert.doesNotThrow(() => {
    port = pick(req);
  }, `pick 对 ${cookie} 抛异常 -> 代理进程会退出`);
  assert.equal(port, 1, '无法识别用户时应回落到第一个 worker');
}

// 同一用户(符号前段相同)必须粘到同一 worker
assert.equal(
  pick({ headers: { cookie: 'sigmaflow_session=bob.123.sig' } }),
  pick({ headers: { cookie: 'sigmaflow_session=bob.999.sig' } }),
  '同一用户必须粘到同一 worker'
);

console.log('PASS: shard proxy cookie parsing survives malformed input and keeps sticky routing.');