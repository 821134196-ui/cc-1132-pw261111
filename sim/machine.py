"""按卷本地更新的工作站模拟器。

模型:
  machine/tools/     工具卷      —— 更新/回退的唯一目标(整机工具版本)
  machine/runtime/   共享运行时卷 —— 相邻两个更新包可共用同一运行时, 按 rt-id 分目录
  machine/user/      用户状态卷   —— 更新与回退都绝不触碰
  machine/state.json 更新点日志   —— 每个更新点的版本/运行时/启动状态
  backup/            唯一备份盘   —— 在不同更新点间轮换, 同一时刻只保存一份快照

更新流水线(拒绝只能发生在第 1 步, 之后任何一步失败都会留下不一致状态):
  1. preflight  预检: 备份盘容量 + 工具卷容量 + 轮换保护, 全部通过才继续
  2. rotate     轮换备份盘: 擦掉旧快照, 写入当前 tools(必要时含当前运行时)
  3. apply      应用镜像: 替换 tools 卷内容, 安装新运行时(若未共享)
  4. register   登记更新点: boot=pending
  5. boot       首次启动: 完成 -> booted(可回退目标); 中断 -> partial(不可作为回退目标)
"""
from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path

BOOT_PENDING = "pending"   # 已应用, 尚未启动
BOOT_PARTIAL = "partial"   # 启动过一半, 未完成 —— 不是可启动版本
BOOT_BOOTED = "booted"     # 完成过一次完整启动 —— 已知良好, 可作为回退目标


class UpdateRefused(Exception):
    """更新在任何变更发生之前被拒绝。step 指明拒绝发生在流水线的哪一步。"""

    def __init__(self, step: str, reason: str):
        super().__init__(f"[{step}] {reason}")
        self.step = step
        self.reason = reason


class RollbackImpossible(Exception):
    """回退目标存在, 但唯一备份盘上的快照已被轮换掉。"""


def dir_size(path: Path) -> int:
    return sum(p.stat().st_size for p in Path(path).rglob("*") if p.is_file())


def replace_dir(src: Path, dst: Path) -> None:
    src, dst = Path(src), Path(dst)
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)


@dataclass
class UpdatePoint:
    version: str
    runtime: str
    boot: str = BOOT_PENDING


class Workstation:
    def __init__(self, root, backup_capacity: int, tools_capacity: int | None = None,
                 enforce_rotation_guard: bool = True):
        self.root = Path(root)
        self.machine = self.root / "machine"
        self.tools = self.machine / "tools"
        self.runtimes = self.machine / "runtime"
        self.user = self.machine / "user"
        self.state_file = self.machine / "state.json"
        self.backup_disk = self.root / "backup"          # 唯一一块备份盘
        self.snapshot = self.backup_disk / "snapshot"    # 同一时刻只有一份快照
        self.backup_capacity = backup_capacity
        self.tools_capacity = tools_capacity
        self.enforce_rotation_guard = enforce_rotation_guard
        for d in (self.tools, self.runtimes, self.user, self.backup_disk):
            d.mkdir(parents=True, exist_ok=True)
        self.points: list[UpdatePoint] = []
        self._save()

    # ---------- 状态 ----------
    @property
    def current(self) -> UpdatePoint | None:
        return self.points[-1] if self.points else None

    def last_bootable(self) -> UpdatePoint | None:
        for p in reversed(self.points):
            if p.boot == BOOT_BOOTED:
                return p
        return None

    def _save(self) -> None:
        self.state_file.write_text(json.dumps(
            {"points": [vars(p) for p in self.points]}, indent=2, ensure_ascii=False))

    def backup_manifest(self) -> dict | None:
        m = self.snapshot / "manifest.json"
        return json.loads(m.read_text()) if m.exists() else None

    # ---------- 更新流水线 ----------
    def apply_update(self, image) -> None:
        image = Path(image)
        meta = json.loads((image / "image.json").read_text())
        version, runtime = meta["version"], meta["runtime"]
        cur = self.current

        # ---- 第 1 步: preflight 预检(唯一允许拒绝的点, 此时机器零变更) ----
        shared_runtime = cur is not None and cur.runtime == runtime
        includes_runtime = False
        snap_bytes = dir_size(self.tools)
        if cur is not None and not shared_runtime and (self.runtimes / cur.runtime).exists():
            includes_runtime = True            # 运行时不共享 -> 旧运行时也必须进快照
            snap_bytes += dir_size(self.runtimes / cur.runtime)
        if snap_bytes > self.backup_capacity:
            raise UpdateRefused(
                "preflight",
                f"快照需 {snap_bytes}B, 备份盘容量仅 {self.backup_capacity}B"
                f"{'(含未共享运行时)' if includes_runtime else '(运行时共享, 无需备份)'}")
        if self.tools_capacity is not None and dir_size(image / "tools") > self.tools_capacity:
            raise UpdateRefused("preflight", "新镜像大于工具卷容量")
        if (self.enforce_rotation_guard and cur is not None and cur.boot != BOOT_BOOTED):
            man, tgt = self.backup_manifest(), self.last_bootable()
            if man and tgt and man["version"] == tgt.version:
                raise UpdateRefused(
                    "preflight",
                    f"当前版本 {cur.version} 从未完成启动, 而备份盘持有唯一可启动快照 "
                    f"{tgt.version}; 拒绝轮换(一块备份盘存不下两个更新点的全量)")

        # ---- 第 2 步: rotate 轮换备份盘(旧快照被销毁) ----
        if self.snapshot.exists():
            shutil.rmtree(self.snapshot)
        if cur is not None:
            replace_dir(self.tools, self.snapshot / "tools")
            if includes_runtime:
                replace_dir(self.runtimes / cur.runtime,
                            self.snapshot / f"runtime-{cur.runtime}")
            (self.snapshot / "manifest.json").write_text(json.dumps({
                "version": cur.version,
                "runtime": cur.runtime,
                "includes_runtime": includes_runtime,
            }, indent=2, ensure_ascii=False))

        # ---- 第 3 步: apply 应用镜像到工具卷; 新运行时未共享才安装 ----
        replace_dir(image / "tools", self.tools)
        if not (self.runtimes / runtime).exists():
            replace_dir(image / "runtime" / runtime, self.runtimes / runtime)

        # ---- 第 4 步: register 登记更新点 ----
        self.points.append(UpdatePoint(version, runtime, BOOT_PENDING))
        self._save()

    # ---------- 启动 ----------
    def boot(self, progress: float = 1.0) -> None:
        """progress=1.0 完整启动 -> booted; <1.0 启动过一半中断 -> partial。"""
        assert self.current, "no update applied"
        self.current.boot = BOOT_BOOTED if progress >= 1.0 else BOOT_PARTIAL
        self._save()

    # ---------- 回退 ----------
    def rollback(self) -> UpdatePoint:
        """回退到上一可启动版本。只恢复 tools 卷(必要时含运行时); user 卷不动。"""
        target = self.last_bootable()
        if target is None:
            raise RollbackImpossible("不存在任何可启动版本")
        if self.current is target:
            raise RollbackImpossible("当前已是最新可启动版本")
        man = self.backup_manifest()
        if not man or man["version"] != target.version:
            raise RollbackImpossible(
                f"目标 {target.version} 的快照已不存在: 唯一备份盘现在持有 "
                f"{man['version'] if man else '空'}(轮换时只保留了一份全量)")
        replace_dir(self.snapshot / "tools", self.tools)
        if man["includes_runtime"] and not (self.runtimes / target.runtime).exists():
            replace_dir(self.snapshot / f"runtime-{target.runtime}",
                        self.runtimes / target.runtime)
        del self.points[self.points.index(target) + 1:]
        self._save()
        return target
