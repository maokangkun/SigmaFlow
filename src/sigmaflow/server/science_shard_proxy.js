#!/usr/bin/env node
/**
 * science 按会话粘性的分片代理(由 science_workers.py 拉起)。
 *
 * 为什么按用户名而不是按请求: science 的会话状态在进程内(在飞 chat、断线 journal、
 * store 缓存), 项目库是整库 JSON 重写、没有跨进程文件锁。同一个用户的请求一旦
 * 落到两个进程, 两个进程就会互相覆盖 projects.json。把同一用户钉死在一个 worker,
 * 进程内状态与库文件就永远只被一个进程碰。
 *
 * 用户从会话 cookie 取(格式 user.exp.sig, 见 science_auth._session_token)。
 * 无 cookie(首屏、静态资源、登录前)与 WebSocket 一律回落到 worker 0。
 *
 * 环境变量: LISTEN_HOST/LISTEN_PORT, UPSTREAM_HOST, UPSTREAM_PORTS(逗号分隔),
 *          COOKIE_NAME, PRESERVE_HOST=1, SHARD_STICKY=0 可关(调试用)。
 */
'use strict';

const http = require('http');

const LISTEN_HOST = process.env.LISTEN_HOST || '127.0.0.1';
const LISTEN_PORT = parseInt(process.env.LISTEN_PORT || '0', 10);
const UPSTREAM_HOST = process.env.UPSTREAM_HOST || '127.0.0.1';
const PORTS = String(process.env.UPSTREAM_PORTS || '')
  .split(',')
  .map((p) => parseInt(p.trim(), 10))
  .filter((p) => p > 0);
const COOKIE_NAME = process.env.COOKIE_NAME || 'sigmaflow_session';
const STICKY = process.env.SHARD_STICKY !== '0';

if (!LISTEN_PORT || !PORTS.length) {
  console.error('science_shard_proxy: LISTEN_PORT 与 UPSTREAM_PORTS 必填');
  process.exit(2);
}

/** FNV-1a 32 位: 稳定、跨进程一致(不能用 Math.random / 内存 Map, 重启即漂移)。 */
function hash32(str) {
  let h = 0x811c9dc5;
  for (let i = 0; i < str.length; i += 1) {
    h ^= str.charCodeAt(i);
    h = (h + ((h << 1) + (h << 4) + (h << 7) + (h << 8) + (h << 24))) >>> 0;
  }
  return h >>> 0;
}

function readCookie(header, name) {
  if (!header) return '';
  const parts = String(header).split(';');
  for (const part of parts) {
    const eq = part.indexOf('=');
    if (eq < 0) continue;
    if (part.slice(0, eq).trim() !== name) continue;
    const raw = part.slice(eq + 1).trim();
    try {
      return decodeURIComponent(raw);
    } catch {
      // 畸形百分号转义(%zz 之类)会让 decodeURIComponent 抛 URIError。
      // 这里不能抛: forward/forwardUpgrade 都在 http 回调里同步调用, 抛出即
      // 未捕获异常, 整个代理进程退出 —— 任何一个客户端发个坏 cookie 就能把
      // 所有人的服务打断。拿不到名字就按无 cookie 处理(回落 worker 0), 真实
      // 鉴权在各 worker 里做, 这里只是路由。
      return raw;
    }
  }
  return '';
}

function userOf(req) {
  const token = readCookie(req.headers.cookie, COOKIE_NAME);
  if (!token) return '';
  const idx = token.lastIndexOf('.');
  if (idx <= 0) return '';
  const head = token.slice(0, idx);
  const dot = head.lastIndexOf('.');
  if (dot <= 0) return '';
  return head.slice(0, dot);
}

function pick(req) {
  if (!STICKY) return PORTS[0];
  // WebSocket 无 cookie 时也走 worker 0 —— 前端所有 WS 都在登录后建立, 带 cookie
  const user = userOf(req);
  if (!user) return PORTS[0];
  return PORTS[hash32(user) % PORTS.length];
}

function upstreamHeaders(req) {
  const headers = Object.assign({}, req.headers);
  delete headers['accept-encoding']; // 不重写正文, 但保持与既有代理一致
  headers.host = process.env.PRESERVE_HOST === '1' && req.headers.host
    ? req.headers.host
    : UPSTREAM_HOST + ':' + req.__port;
  return headers;
}

function forward(req, res) {
  const port = pick(req);
  req.__port = port;
  const up = http.request({
    host: UPSTREAM_HOST,
    port,
    method: req.method,
    path: req.url,
    headers: upstreamHeaders(req),
    agent: false,
  });
  up.on('response', (ur) => {
    res.writeHead(ur.statusCode, ur.headers);
    ur.pipe(res);
  });
  up.on('error', (err) => {
    if (!res.headersSent) {
      res.writeHead(502, { 'content-type': 'text/plain; charset=utf-8' });
      res.end('science_shard_proxy: upstream ' + port + ' error: ' + err.message);
    } else {
      res.destroy();
    }
  });
  req.pipe(up);
}

function forwardUpgrade(req, socket, head) {
  const port = pick(req);
  req.__port = port;
  const up = http.request({
    host: UPSTREAM_HOST,
    port,
    method: req.method,
    path: req.url,
    headers: upstreamHeaders(req),
  });
  up.on('upgrade', (upRes, upSocket, upHead) => {
    let hdrs = 'HTTP/1.1 101 Switching Protocols\r\n';
    Object.keys(upRes.headers || {}).forEach((k) => {
      const v = upRes.headers[k];
      if (Array.isArray(v)) v.forEach((vv) => { hdrs += k + ': ' + vv + '\r\n'; });
      else hdrs += k + ': ' + v + '\r\n';
    });
    hdrs += '\r\n';
    socket.write(hdrs);
    if (upHead && upHead.length) socket.write(upHead);
    upSocket.pipe(socket);
    socket.pipe(upSocket);
    upSocket.on('error', () => socket.destroy());
    socket.on('error', () => upSocket.destroy());
  });
  up.on('response', (upRes) => {
    // 上游不回 101 时把普通响应透传(否则客户端会一直等)
    let hdrs = 'HTTP/1.1 ' + upRes.statusCode + ' ' + (upRes.statusMessage || '') + '\r\n';
    Object.keys(upRes.headers || {}).forEach((k) => {
      const v = upRes.headers[k];
      if (Array.isArray(v)) v.forEach((vv) => { hdrs += k + ': ' + vv + '\r\n'; });
      else hdrs += k + ': ' + v + '\r\n';
    });
    hdrs += '\r\n';
    socket.write(hdrs);
    upRes.pipe(socket);
  });
  up.on('error', () => socket.destroy());
  up.end();
}

const server = http.createServer(forward);
server.keepAliveTimeout = 65000;
server.headersTimeout = 70000;
server.requestTimeout = 0; // SSE 长连接不能有整体请求超时
server.on('upgrade', forwardUpgrade);
server.on('clientError', (err, socket) => {
  try {
    socket.end('HTTP/1.1 400 Bad Request\r\n\r\n');
  } catch (e) { /* ignore */ }
});

server.on('error', (err) => {
  console.error('science_shard_proxy: 监听失败 ' + LISTEN_HOST + ':' + LISTEN_PORT +
                ' -> ' + err.code + ' ' + err.message);
  process.exit(3);
});

server.listen(LISTEN_PORT, LISTEN_HOST, () => {
  console.log(
    'science_shard_proxy listening on http://' + LISTEN_HOST + ':' + LISTEN_PORT +
      ' -> ' + PORTS.map((p) => '127.0.0.1:' + p).join(', ') +
      ' (cookie ' + COOKIE_NAME + ', sticky=' + STICKY + ')'
  );
});

for (const sig of ['SIGTERM', 'SIGINT']) {
  process.on(sig, () => {
    server.close(() => process.exit(0));
    setTimeout(() => process.exit(0), 3000);
  });
}
