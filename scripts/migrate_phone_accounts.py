#!/usr/bin/env python3
"""把 `ph<11位号码>` 形式的历史账号改名成裸号码, 并把它的目录一起挪。

背景: 手机号验证码登录最初用 `ph` 前缀避免与普通用户名撞名; 现在改为账号名就是
号码本身(`features` 不需要动), 靠"注册/建号拒绝 11 位纯数字" + "抢注账号拒绝
验证码接管"两条守则隔离命名空间。

为什么单独写个脚本而不是运行时兼容: 账号名同时是**目录名**(projects/conversations
/文件树都在 `<数据根>/users/<账号>/` 下)。只在服务端做别名映射, 会让老账号的
数据与新账号名指不到同一处; 必须把记录与目录一起改。

用法:
  sudo -u <服务账号> python3 scripts/migrate_phone_accounts.py --dry-run
  sudo -u <服务账号> python3 scripts/migrate_phone_accounts.py --apply

默认数据根取 SIGMAFLOW_SCIENCE_DIR, 否则 ~/.sigmaflow/science。
--apply 前会自动备份 users.json 与 users.json.log。
"""

import argparse
import json
import os
import shutil
import sys
import time


def _data_root() -> str:
    return os.environ.get("SIGMAFLOW_SCIENCE_DIR") or os.path.join(
        os.path.expanduser("~"), ".sigmaflow", "science"
    )


def _legacy_to_phone(name: str) -> str:
    """'ph13800138000' -> '13800138000'; 不是这种形态返回空串。"""
    text = str(name or "")
    if len(text) == 13 and text.startswith("ph") and text[2:].isdigit():
        return text[2:]
    return ""


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="真的改(默认只打印)")
    ap.add_argument("--dry-run", action="store_true", help="只打印(默认行为)")
    ap.add_argument("--root", default="", help="数据根(默认取环境变量/家目录)")
    args = ap.parse_args()

    root = args.root or _data_root()
    users_path = os.path.join(root, "users.json")
    log_path = os.path.join(root, "users.json.log")
    users_dir = os.path.join(root, "users")

    if not os.path.exists(users_path):
        print("找不到 %s" % users_path, file=sys.stderr)
        return 2

    # 当前生效账号 = 快照 + 追加日志(删除标记生效)
    users = {}
    with open(users_path, encoding="utf-8") as fh:
        loaded = json.load(fh)
    if isinstance(loaded, dict):
        users.update(loaded)
    if os.path.exists(log_path):
        with open(log_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                name = str(item.get("n") or "")
                rec = item.get("r")
                if rec is None:
                    users.pop(name, None)
                elif name:
                    users[name] = rec

    plan = []
    for name, rec in sorted(users.items()):
        phone = _legacy_to_phone(name)
        if not phone:
            continue
        target_exists = phone in users
        plan.append((name, phone, rec, target_exists))

    if not plan:
        print("没有需要迁移的账号(数据根 %s)" % root)
        return 0

    print("数据根: %s" % root)
    print("待迁移 %d 个:" % len(plan))
    blocked = False
    for name, phone, rec, target_exists in plan:
        src = os.path.join(users_dir, name)
        dst = os.path.join(users_dir, phone)
        print(
            "  %s -> %s | 目录%s | 目标账号已存在=%s"
            % (name, phone, "有" if os.path.isdir(src) else "无", target_exists)
        )
        if target_exists:
            blocked = True

    if blocked and args.apply:
        print("\n有目标账号已存在, 拒绝自动合并(需要人工决定谁留下)", file=sys.stderr)
        return 3

    if not args.apply:
        print("\n(试运行) 加 --apply 执行")
        return 0

    stamp = time.strftime("%Y%m%d-%H%M%S")
    shutil.copy2(users_path, users_path + ".bak-ph-" + stamp)
    if os.path.exists(log_path):
        shutil.copy2(log_path, log_path + ".bak-ph-" + stamp)
    print("\n已备份到 *.bak-ph-%s" % stamp)

    # 1) 目录先挪(记录后写: 万一目录挪失败, 账号名还没变, 可以重跑)
    for name, phone, rec, _ in plan:
        src = os.path.join(users_dir, name)
        dst = os.path.join(users_dir, phone)
        if os.path.isdir(src):
            if os.path.exists(dst):
                print("跳过目录(目标已存在): %s" % dst, file=sys.stderr)
            else:
                os.rename(src, dst)
                print("目录 %s -> %s" % (name, phone))

    # 2) 记录: 日志里追加"旧名删除 + 新名写入"(与服务的 append 语义一致)
    with open(log_path, "a", encoding="utf-8") as fh:
        for name, phone, rec, _ in plan:
            new_rec = dict(rec or {})
            new_rec.setdefault("phone", phone)
            new_rec["renamedFrom"] = name
            fh.write(
                json.dumps(
                    {"n": name, "r": None}, ensure_ascii=False, separators=(",", ":")
                )
                + "\n"
            )
            fh.write(
                json.dumps(
                    {"n": phone, "r": new_rec},
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
            )
    print("已写入 %d 条改名记录(旧名删除 + 新名写入)" % len(plan))
    print("提示: 服务会自动重放日志; 如不想等待, 重启一次服务。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
