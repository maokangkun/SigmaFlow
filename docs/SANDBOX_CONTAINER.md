# PathoSeer 容器化部署与更新流程

服务跑在 `--network none` 的容器里（`deploy/run-pathoseer.sh`）。对外 4121 →
宿主 4199 → 容器 4199；模型网关经 unix socket 桥到宿主 `127.0.0.1:3425`。

## 更新代码：只需重启容器（约 45 秒）

仓库 `src/` 已只读挂进容器（`/mnt/src`），并用 `PYTHONPATH` 盖掉镜像里安装的旧副本：

```bash
sudo docker restart pathoseer
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:4121/api/health
```

前端资源（`science/dist`）同理：先在仓库里 `node scripts/build.mjs` 重建 dist，
再 `docker restart pathoseer`（服务启动时重新读 dist）。

## 什么时候必须重建镜像

只有**镜像内容本身**变了才需要（约 5 分钟）：

| 变更 | 重建镜像? |
|---|---|
| Python / 前端源码 | 否，重启即可 |
| `science/dist/` 重新构建 | 否，重启即可 |
| 新增 Python 依赖（pyproject） | **是** |
| 系统包（apt） | **是** |
| `deploy/entrypoint.sh` / `gw-bridge.py` | **是**（它们在镜像里） |
| `scripts/sandbox/sf-sandbox` / `sf-account` | **是**（同上） |

```bash
sudo docker build --network host -f deploy/Dockerfile -t pathoseer:latest .
sudo bash deploy/run-pathoseer.sh    # 用新镜像重建容器
```

## 常见故障

**某个静态路由请求挂住**（30s 无响应，而 `/api/health` 正常）
多半是文件权限：容器内服务以 uid 993 运行，读不到 660 的文件。`fs.copyFile`
会照抄源文件权限，开发机 umask 0007 时会产出 660。
```bash
ls -l src/sigmaflow/server/science/dist/   # 应为 644
```

**沙箱命令报 `sf-sandbox: --user required`**
请求级绑定丢了。容器模式下先看 `/data/sci/sandbox-accounts.json` 里有没有该账号的
uid —— 注册表是宿主机与容器共用的唯一真相。

**容器里看不到自己的目录 / 写不进去**
`isolate_home()` 会把 `/home/u/<名>/<项目>` 上收到 `/home/u/<名>`，那里才是 bind
进容器的目录。宿主路径（`/home/maokangkun/...`）在容器里不存在。

## 回滚到宿主直跑

```bash
sudo cp /etc/systemd/system/pathoseer-web.service.bak-precontainer-* \
        /etc/systemd/system/pathoseer-web.service
sudo systemctl daemon-reload && sudo systemctl restart pathoseer-web
```
