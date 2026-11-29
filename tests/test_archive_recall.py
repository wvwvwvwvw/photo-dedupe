"""载入存档：快、且不能丢结果。

回归两个真问题：
1. 存档里不带灰度指纹，载入后指纹是缺的。以前「两边都有指纹才比较」，
   结果缺指纹的边被整条丢掉 —— 68k 的库载入后分组从 6501 掉到 ~540。
   现在缺指纹要放行（只对"两边都有指纹且对不上"的边做否决）。
2. 载入要快：6.8 万行 replace_all 曾经 2.5 秒，现在批量+关同步+延迟建索引。
"""

from __future__ import annotations

import os
import sys
import time

import numpy as np

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from dedupe import grouping as G  # noqa: E402


def make_data(n: int, dup_pairs: list[tuple[int, int]], patch: bool) -> dict:
    """造 n 条记录；dup_pairs 里的两条给同样的哈希（模拟重复图）。"""
    rng = np.random.default_rng(7)
    ph = rng.integers(1, 2**63, size=n, dtype=np.uint64)
    for a, b in dup_pairs:
        ph[b] = ph[a]
    data = {
        "ids": np.arange(1, n + 1, dtype=np.int64),
        "ph": ph,
        "phc": ph.copy(),
        "pix": np.full(n, 1_000_000, dtype=np.int32),
        "size": np.full(n, 500_000, dtype=np.int64),
        "sharp": np.full(n, 50.0, dtype=np.float32),
        "mtime": np.zeros(n, dtype=np.int64),
        "ar": np.ones(n, dtype=np.float32),
        "rc": np.zeros(n, dtype=np.int16),
        "dh": ph.copy(),                     # 和 pHash 同步，保证过 dHash 关
        "roots": [],
    }
    if patch:
        pm = rng.integers(0, 255, size=(n, 256), dtype=np.uint8)
        data["patch"] = pm
        data["has_patch"] = np.ones(n, dtype=bool)
    else:
        data["patch"] = np.zeros((n, 256), dtype=np.uint8)
        data["has_patch"] = np.zeros(n, dtype=bool)
    return data


def main() -> int:
    ok = True
    dup_pairs = [(0, 1), (10, 11), (100, 101), (200, 201), (300, 301)]

    # ① 没有指纹时，重复对必须还在
    d = make_data(600, dup_pairs, patch=False)
    res = G.prepare(d, threshold=8, recall="fast")
    groups = int(res["counts"].size)
    found = sum(1 for c in res["counts"] if c >= 2)
    good = found >= len(dup_pairs)
    ok &= good
    print(f"[{'OK ' if good else 'FAIL'}] 无指纹：找到 {found} 组重复（期望 ≥{len(dup_pairs)}）"
          f" 总簇 {groups} 边 {res['edges']}")

    # ② 部分有指纹（载入后正在后台补）也要放行
    d2 = make_data(600, dup_pairs, patch=True)
    d2["has_patch"] = np.zeros(600, dtype=bool)
    d2["has_patch"][:50] = True             # 只给前 50 条补了指纹
    for a, b in dup_pairs:                  # 真重复的指纹本来就该一致
        d2["patch"][b] = d2["patch"][a]
    res2 = G.prepare(d2, threshold=8, recall="fast")
    found2 = sum(1 for c in res2["counts"] if c >= 2)
    good2 = found2 >= len(dup_pairs)
    ok &= good2
    print(f"[{'OK ' if good2 else 'FAIL'}] 部分指纹：找到 {found2} 组（期望 ≥{len(dup_pairs)}）")

    # ③ 两边都有指纹但完全不像 → 必须被否掉
    d3 = make_data(4, [(0, 1)], patch=True)
    d3["patch"][0] = 0
    d3["patch"][1] = 255
    res3 = G.prepare(d3, threshold=8, recall="fast")
    rejected = res3["edges"] == 0
    ok &= rejected
    print(f"[{'OK ' if rejected else 'FAIL'}] 指纹冲突：边数 {res3['edges']}（期望 0，说明指纹仍能纠错）")

    # ④ 大批量走 LSH（index.EXACT_LIMIT 以上）：3.5 万条、3000 组重复
    d4 = make_data(35000, [(i, i + 1) for i in range(0, 9000, 3)], patch=False)
    t0 = time.time()
    res4 = G.prepare(d4, threshold=8, recall="fast")
    dt = time.time() - t0
    dups = 35000 - int(res4["counts"].size)
    fast = dt < 1.5 and dups >= 2900
    ok &= fast
    print(f"[{'OK ' if fast else 'FAIL'}] 3.5 万条：{dt*1000:.0f} ms，找到重复 {dups} 条")

    print("通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
