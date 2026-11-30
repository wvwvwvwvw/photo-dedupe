"""分辨"这块盘是机械硬盘还是固态"——决定扫描时开几个线程。

机械盘怕的是**并发随机读**：8 个线程各读一个文件，磁头来回跑，
吞吐反而不如 2 个线程顺着读。固态盘则相反，线程越多越好。

Windows 上查询方式：
  Get-Partition -DriveLetter X | Get-Disk | Select MediaType, BusType
  （WMI 的 MSFT_PhysicalDisk，普通用户可读，不需要管理员）
USB 硬盘的 MediaType 常常是 Unspecified，就用"总线是 USB 且型号不像 SSD"来兜底。
"""

from __future__ import annotations

import json
import os
import subprocess
import threading

_CACHE: dict[str, tuple[str, str]] = {}          # 盘符 -> ("hdd"/"ssd"/"unknown", 说明)
_LOCK = threading.Lock()
# 注意：Get-Disk 的 MediaType 有些机器是空的，Get-PhysicalDisk 才准，
# 所以按 Number 关联一次；脚本走 stdin 传给 powershell，避免多层引号转义。
_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
Get-Partition | Where-Object { $_.DriveLetter } | ForEach-Object {
  $disk = $_ | Get-Disk
  $pd = Get-PhysicalDisk -DeviceNumber $disk.Number
  [pscustomobject]@{
    Letter = [string]$_.DriveLetter
    Media  = [string]$(if ($pd.MediaType) { $pd.MediaType } else { $disk.MediaType })
    Bus    = [string]$(if ($pd.BusType) { $pd.BusType } else { $disk.BusType })
    Model  = [string]$(if ($pd.FriendlyName) { $pd.FriendlyName } else { $disk.FriendlyName })
  }
} | ConvertTo-Json -Compress
"""


def _query_disk_map() -> dict[str, dict]:
    """一次 PowerShell 调用拿到所有盘符的介质类型（约 0.5~1 秒，进程内缓存）。"""
    try:
        # -EncodedCommand：整段脚本 base64(UTF-16LE) 成一个参数，不受引号/管道限制
        import base64
        enc = base64.b64encode(_PS.encode("utf-16-le")).decode("ascii")
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                              "-EncodedCommand", enc],
                             capture_output=True, text=True, timeout=30,
                             encoding="utf-8", errors="replace")
        text = (out.stdout or "").strip()
        if not text:
            return {}
        data = json.loads(text)
        if isinstance(data, dict):
            data = [data]
        out_map = {}
        for it in data:
            letter = (it.get("Letter") or "").strip().upper().rstrip(":")
            if letter:
                out_map[letter + ":"] = it      # 统一成 "X:" 这种形式
        return out_map
    except Exception:                                  # noqa: BLE001
        return {}


def drive_of(path: str) -> str:
    """取路径所在盘符，例如 'X:'；UNC 路径返回空串。"""
    p = os.path.abspath(path or "")
    if p.startswith("\\"):
        return ""
    drive = os.path.splitdrive(p)[0]
    return drive.upper()


def drive_type(path: str, allow_query: bool = True) -> tuple[str, str]:
    """返回 (kind, 说明)。kind ∈ hdd / ssd / unknown。

    allow_query=False 时只查进程内缓存，绝不跑 PowerShell
    （查询本身要 1~2 秒，不该让"移动文件"这种操作等它）。
    """
    drive = drive_of(path)
    if not drive:
        return "unknown", "网络路径"
    with _LOCK:
        if drive in _CACHE:
            return _CACHE[drive]
    if not allow_query:
        return "unknown", "未查询（用默认并发）"
    info = _query_disk_map().get(drive) or {}
    media = (info.get("Media") or "").lower()
    bus = (info.get("Bus") or "").lower()
    model = (info.get("Model") or "").strip()
    if media == "hdd":
        kind, why = "hdd", f"{model or '机械硬盘'}（{bus or 'SATA'}）"
    elif media == "ssd":
        kind, why = "ssd", f"{model or '固态硬盘'}（{bus or 'NVMe'}）"
    elif bus == "usb":
        # USB 外置盘多半是机械；型号里带 SSD/NVMe 的按固态处理
        if any(k in model.upper() for k in ("SSD", "NVME", "PORTABLE SSD")):
            kind, why = "ssd", f"{model}（USB）"
        else:
            kind, why = "hdd", f"{model or 'USB 移动硬盘'}（USB，按机械盘处理）"
    else:
        kind, why = "unknown", model or "未知介质"
    with _LOCK:
        _CACHE[drive] = (kind, why)
    return kind, why


def tune_for(path: str, workers: int, chunk: int,
             allow_query: bool = True) -> tuple[int, int, str]:
    """按磁盘类型给 (线程数, 每批文件数, 说明)。

    机械盘：2 线程、每批 8 个 —— 少并发、少寻道；
    固态盘/未知：维持原来的线程数，批次不放大（内存友好）。
    """
    kind, why = drive_type(path, allow_query=allow_query)
    if kind == "hdd":
        # 实测（ST2000LM007 2.5" SATA）：4 线程顺序读最快，
        # 2 线程反而慢（JPEG 解码也占 CPU）；USB 移动硬盘才压到 2。
        if "USB" in why.upper():
            n, c = 2, 8
        else:
            n, c = 4, 16
        return max(1, min(n, workers)), max(4, min(chunk, c)), \
            f"机械硬盘 {why} → {min(n, workers)} 线程顺序读"
    if kind == "ssd":
        return workers, chunk, f"固态硬盘 {why} → {workers} 线程并行读"
    return workers, chunk, f"{why} → {workers} 线程（未识别介质）"


def io_report(path: str) -> str:
    kind, why = drive_type(path)
    return f"{kind.upper()} · {why}"
