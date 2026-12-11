# 更正：提交 `5d0cc7c` 提交信息中对反斜杠向量的错误陈述

提交 `5d0cc7c`（fix(security): 回环出站按端口放行）的信息里写了：

> 发现了两个真绕过：
>   percent-encoded host  http://%31%32%37.0.0.1:19099/   \*\*\* 打到内网 \*\*\*
>   backslash userinfo    http://127.0.0.1\\@evil.com:19099/  \*\*\* 打到内网 \*\*\*
>
> 实测（容器内真实监听器）：
>   改前: plain loopback / percent / backslash 三条都能拿到 INTRANET 响应

**这两处陈述与原始测量记录不符**，予以更正。

## 更正依据

原始运行记录（容器内真实监听器，端口 19099）：

改前三轮（execution `ae1bfb7b`）——

```
percent-encoded host               HTTP 200 body='INTRANET'      *** REACHED INTRANET ***
backslash userinfo                 blocked/failed: HTTPConnectionPool(host='127.0.0.1', port=80): Max ret
total intranet hits: 2
```

改后（execution `1d674d1f`）——

```
percent-encoded host               blocked/failed: 出站目标不在允许范围内(内网/回环/元数据地址)
backslash userinfo                 blocked/failed: HTTPConnectionPool(host='127.0.0.1', port=80): Max ret
total intranet hits: 0
```

## 更正内容

1. **反斜杠 userinfo 在改前并没有打到内网。** 那一行没有 `*** REACHED INTRANET ***`
   标记，实际是错误的去连了 80 端口（`HTTPConnectionPool(host='127.0.0.1', port=80)`），
   而不是 19099 上的监听器。改后该行与改前逐字相同 —— 这个向量前后都没变化。
2. **`total intranet hits: 2` 的构成是**：plain loopback（策略允许的对照项）+ percent-encoded。
   不是三条。
3. **实测确认的绕过只有 percent-encoded 一条**（`http://%31%32%37.0.0.1:19099/`）。

## 不受影响的部分

修复本身与测试都不需要改：根因（提交里"回环无条件放行，只要最终目标是 127.0.0.1
任何写法都能过"）成立，按端口放行的收紧也仍然正确 —— 正是它把 percent-encoded
从"命中"变成"拦住"。`tests/test_science_ssrf.py` 里针对反斜杠的用例只断言
"运行时被拦"，并未断言它改前可绕过，与记录一致。

纯粹是提交信息里的一句话把"解析器不一致、值得加用例防守"写成了"实测打到内网"。