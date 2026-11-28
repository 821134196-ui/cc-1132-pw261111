#!/usr/bin/env python3
"""验证场景: 用系统镜像目录模拟更新历史。

镜像历史(三个更新包, 1.1 是"中间包"):
  pkg-1.0  tools v1 + 运行时 rt-A
  pkg-1.1  tools v2, 与 1.0 共享运行时 rt-A   <- 跨两个更新包的共享运行时
  pkg-1.2  tools v3 + 新运行时 rt-B

场景 A  主流程: 1.0 完整启动 -> 装 1.1 启动过一半 -> 用户创建新文件 -> 回退
场景 B  单备份盘约束: 当前版本未启动完成时, 轮换保护拒绝再装 1.2;
        关掉保护演示: 轮换后 1.0 快照丢失, 回退不可能
场景 C  空间不足: 验证拒绝发生在 preflight(第 1 步), 机器零变更
"""
import hashlib
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from machine import (BOOT_BOOTED, Workstation, UpdateRefused,
                     RollbackImpossible, dir_size)

SANDBOX = Path(__file__).resolve().parent / "sandbox"
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"    [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def make_file(path: Path, size: int, seed: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    block = (seed * 4096)[:4096]
    left = size
    with path.open("w") as f:
        while left > 0:
            chunk = block[:left]
            f.write(chunk)
            left -= len(chunk)


def digest(path: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(Path(path).rglob("*")):
        if p.is_file():
            h.update(str(p.relative_to(path)).encode())
            h.update(p.read_bytes())
    return h.hexdigest()[:12]


def tree(root: Path, label=""):
    print(f"    {label or root.name}/")
    for p in sorted(Path(root).rglob("*")):
        rel = p.relative_to(root)
        tag = f" ({p.stat().st_size}B)" if p.is_file() else "/"
        print(f"      {rel}{tag}")


def build_images(root: Path) -> dict:
    """生成三个系统镜像目录。"""
    specs = {
        "pkg-1.0": ("1.0", "rt-A", {"bin/editor": 9000, "bin/compiler": 15000,
                                    "lib/libcore.so": 12000}, {"rt-A/rtlib.so": 30000}),
        "pkg-1.1": ("1.1", "rt-A", {"bin/editor": 11000, "bin/compiler": 16000,
                                    "bin/debugger": 8000, "lib/libcore.so": 13000},
                    {"rt-A/rtlib.so": 30000}),          # 与 1.0 共享运行时
        "pkg-1.2": ("1.2", "rt-B", {"bin/editor": 12000, "bin/compiler": 18000,
                                    "bin/debugger": 9000, "lib/libcore.so": 14000},
                    {"rt-B/rtlib.so": 34000}),          # 新运行时
    }
    out = {}
    for name, (ver, rt, tools, runtime) in specs.items():
        d = root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "image.json").write_text(
            f'{{"version": "{ver}", "runtime": "{rt}"}}')
        for rel, size in tools.items():
            make_file(d / "tools" / rel, size, f"{name}:{rel}:")
        for rel, size in runtime.items():
            make_file(d / "runtime" / rel, size, f"runtime:{rel}:")
        out[ver] = d
    return out


def fresh(name, **kw):
    root = SANDBOX / name
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    return root


# ---------------------------------------------------------------- 场景 A
def scenario_a(images):
    print("\n=== 场景 A: 中间包启动过一半 -> 回退到上一可启动版本 ===")
    ws = Workstation(fresh("a"), backup_capacity=1 << 20)

    print("  [t0] 用户已有工作文件; 安装 pkg-1.0 并完整启动")
    (ws.user / "projects").mkdir(parents=True)
    (ws.user / "projects/notes.txt").write_text("原始笔记 v1\n")
    ws.apply_update(images["1.0"]); ws.boot(1.0)

    print("  [t1] 安装中间包 pkg-1.1(共享运行时 rt-A), 启动到 50% 中断")
    ws.apply_update(images["1.1"]); ws.boot(0.5)
    assert ws.current.boot == "partial"

    print("  [t2] 用户又创建新文件, 并修改旧文件")
    (ws.user / "projects/draft-v2.txt").write_text("在 1.1 上写的新稿\n")
    (ws.user / "projects/notes.txt").write_text("原始笔记 v1\n在 1.1 上追加的一行\n")
    rt_hash_before = digest(ws.runtimes)

    print("  [t3] 回退到上一可启动版本")
    target = ws.rollback()
    print(f"       回退目标 = {target.version}")
    tree(ws.machine, "回退后 machine/")

    tools_now = digest(ws.tools)
    tools_10 = digest(images["1.0"] / "tools")
    print("  验证:")
    check("tools/ 恢复为 1.0 内容", tools_now == tools_10)
    check("1.1 独有的 bin/debugger 已随 tools 卷一起回退",
          not (ws.tools / "bin/debugger").exists())
    check("runtime/ 未被回退触碰(共享运行时原地保留)",
          digest(ws.runtimes) == rt_hash_before)
    check("运行时按 rt-id 单层归档 runtime/rt-A/rtlib.so",
          (ws.runtimes / "rt-A/rtlib.so").is_file())
    check("用户新建文件留在新位置",
          (ws.user / "projects/draft-v2.txt").read_text() == "在 1.1 上写的新稿\n")
    check("用户对旧文件的修改保留",
          "追加" in (ws.user / "projects/notes.txt").read_text())
    check("更新点日志只剩 1.0(booted)",
          [(p.version, p.boot) for p in ws.points] == [("1.0", BOOT_BOOTED)])
    check("备份盘仍持有 1.0 快照(下次更新时再轮换)",
          ws.backup_manifest()["version"] == "1.0")


# ---------------------------------------------------------------- 场景 B
def scenario_b(images):
    print("\n=== 场景 B: 一块备份盘存不下每个更新点的全量 ===")
    print("  B1) 轮换保护开启: 当前版本未启动完成时拒绝再更新")
    ws = Workstation(fresh("b1"), backup_capacity=1 << 20)
    ws.apply_update(images["1.0"]); ws.boot(1.0)
    ws.apply_update(images["1.1"]); ws.boot(0.5)          # 中间包只启动了一半
    try:
        ws.apply_update(images["1.2"])
        check("拒绝在未启动完成的版本上轮换备份盘", False, "未抛异常")
    except UpdateRefused as e:
        check("拒绝在未启动完成的版本上轮换备份盘", e.step == "preflight", e.reason)
    check("备份盘仍持有 1.0 快照", ws.backup_manifest()["version"] == "1.0")
    check("tools/ 仍是 1.1, 未被写入 1.2",
          digest(ws.tools) == digest(images["1.1"] / "tools"))

    print("  B2) 演示若强行轮换: 唯一可启动快照被覆盖, 回退不可能")
    ws2 = Workstation(fresh("b2"), backup_capacity=1 << 20,
                      enforce_rotation_guard=False)
    ws2.apply_update(images["1.0"]); ws2.boot(1.0)
    ws2.apply_update(images["1.1"]); ws2.boot(0.5)
    ws2.apply_update(images["1.2"]); ws2.boot(0.5)        # 备份盘被轮换为 1.1 快照
    try:
        ws2.rollback()
        check("回退应失败(1.0 快照已被轮换掉)", False, "回退竟然成功")
    except RollbackImpossible as e:
        check("回退应失败(1.0 快照已被轮换掉)", True, str(e))
    check("备份盘现在持有 1.1(非可启动版本)的快照",
          ws2.backup_manifest()["version"] == "1.1")


# ---------------------------------------------------------------- 场景 C
def scenario_c(images):
    print("\n=== 场景 C: 空间不足时在哪一步拒绝 ===")
    snap_tools = dir_size(images["1.0"] / "tools")
    print(f"  1.0 tools 快照需 {snap_tools}B; 备份盘容量给 {snap_tools - 1}B")
    ws = Workstation(fresh("c1"), backup_capacity=snap_tools - 1)
    (ws.user / "keep.txt").parent.mkdir(parents=True, exist_ok=True)
    (ws.user / "keep.txt").write_text("用户文件\n")
    ws.apply_update(images["1.0"]); ws.boot(1.0)
    before_tools = digest(ws.tools)
    try:
        ws.apply_update(images["1.1"])
        check("空间不足应拒绝更新", False, "未抛异常")
    except UpdateRefused as e:
        check("空间不足应拒绝更新", e.step == "preflight", e.reason)
        print(f"       拒绝发生在第 1 步 preflight: {e.reason}")
    check("拒绝后 tools/ 零变更", digest(ws.tools) == before_tools)
    check("拒绝后备份盘仍为空(尚未进入轮换步)", ws.backup_manifest() is None
          and dir_size(ws.backup_disk) == 0)
    check("拒绝后更新点日志零变更",
          [(p.version, p.boot) for p in ws.points] == [("1.0", BOOT_BOOTED)])
    check("拒绝后用户文件完好", (ws.user / "keep.txt").read_text() == "用户文件\n")

    print("  共享运行时 vs 新运行时对备份盘预算的影响:")
    cap = snap_tools + 1024     # 够放 tools 快照, 但放不下 tools+旧运行时
    ws2 = Workstation(fresh("c2"), backup_capacity=cap)
    ws2.apply_update(images["1.0"]); ws2.boot(1.0)
    ws2.apply_update(images["1.1"]); ws2.boot(1.0)        # 共享 rt-A: 快照不含运行时
    check("容量仅够 tools 时, 共享运行时的 1.0->1.1 成功", ws2.current.version == "1.1")
    try:
        ws2.apply_update(images["1.2"])                   # rt-B 不共享 -> 快照须含 rt-A
        check("容量不够含旧运行时的快照时拒绝 1.1->1.2", False, "未抛异常")
    except UpdateRefused as e:
        check("容量不够含旧运行时的快照时拒绝 1.1->1.2", e.step == "preflight", e.reason)


def main():
    if SANDBOX.exists():
        shutil.rmtree(SANDBOX)
    images = build_images(fresh("images"))
    print(f"镜像目录: {SANDBOX/'images'}")
    for ver, d in sorted(images.items()):
        print(f"  {d.name}: tools={dir_size(d/'tools')}B runtime={dir_size(d/'runtime')}B")

    scenario_a(images)
    scenario_b(images)
    scenario_c(images)

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n===== 结果: {len(RESULTS) - len(failed)}/{len(RESULTS)} 通过 =====")
    if failed:
        print("失败项:", *failed, sep="\n  - ")
        sys.exit(1)


if __name__ == "__main__":
    main()
