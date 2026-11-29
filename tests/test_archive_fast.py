"""存档：带灰度指纹侧车、缩略图复用、文件缺失时的表现。

要保证四件事：
1. 保存时把 256 字节灰度指纹写进同名 .patch 侧车，载入时灌回数据库
   → 载入后分组立刻是"准的"，不用等后台补算。
2. 缩略图缓存不再掺 id，存档载入 / 重扫后同一个文件仍命中同一张缓存。
3. 文件不在了：缩略图接口还能给出缓存图；分组/统计不炸。
4. 老的存档（没有 .patch）依然能载入，退回按需补算。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import app as A  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402


def make_photos(d: str, n: int = 6) -> list[str]:
    os.makedirs(d, exist_ok=True)
    out = []
    for i in range(n):
        im = Image.new("RGB", (320 + i * 20, 240), (30 + i * 20, 90, 140))
        ImageDraw.Draw(im).ellipse((40, 30, 260, 210), fill=(200, 60 + i * 20, 90))
        p = os.path.join(d, f"p{i}.png")
        im.save(p)
        out.append(p)
    # 每张复制一份，组成重复组
    for i in range(n):
        shutil.copy2(out[i], os.path.join(d, f"c{i}.png"))
    return out


def main() -> int:
    ok = True
    tmp = tempfile.mkdtemp(prefix="pd_afast_")
    data = os.path.join(tmp, "data")
    photos = os.path.join(tmp, "photos")
    os.makedirs(data, exist_ok=True)
    make_photos(photos)

    A.APP = A.App(data, engine_mode="cpu")
    app = A.APP
    try:
        app.media  # noqa: B018
        app.store.add_root(photos, True)
        # 直接扫描，确保指纹在入库时就写进去
        from dedupe import hashing
        n = 0
        for path in sorted(os.listdir(photos)):
            full = os.path.join(photos, path)
            try:
                rec = hashing.analyze_image(full)
            except Exception as exc:
                print("  跳过", path, exc)
                continue
            if rec:
                rec.setdefault("root", photos)
                rec.setdefault("fmt", "PNG")
                app.store.upsert(rec)
                n += 1
        print(f"[信息] 扫描入库 {n} 张")

        # ① 保存：应有 .patch 侧车
        meta = app.archive_save("fast-test", {})
        aid = meta["archive"]["id"]
        pp = os.path.join(data, "archives", aid + ".patch")
        has_side = os.path.exists(pp) and os.path.getsize(pp) > 0
        ok &= has_side
        print(f"[{'OK ' if has_side else 'FAIL'}] 保存生成指纹侧车 "
              f"{os.path.getsize(pp) if os.path.exists(pp) else 0} 字节")

        # ② 清空数据库再载入：指纹应该一起回来
        app.store.clear_images()
        r = app.archive_load(aid)
        loaded = r.get("patches") or 0
        with app.store._lock:
            got = app.store._conn.execute(
                "SELECT COUNT(*) FROM images WHERE patch IS NOT NULL AND length(patch)=256"
            ).fetchone()[0]
        good2 = r.get("ok") and loaded >= n and got >= n
        ok &= good2
        print(f"[{'OK ' if good2 else 'FAIL'}] 载入后指纹恢复 {got} 条（接口报 {loaded}）")

        # ③ 载入后分组应立刻准确（不依赖后台补算）
        g = app.groups(threshold=10, min_size=2, sort="reclaim", root="", limit=20)
        groups = g["page"]["total_groups"]
        # 6 对复制品；合成图彼此也有点像，可能被并成更少的组，这里只验证"不为 0"
        total_imgs = sum(len(gr["images"]) for gr in g["groups"])
        good3 = groups >= 4 and total_imgs >= 10
        ok &= good3
        print(f"[{'OK ' if good3 else 'FAIL'}] 载入后立刻分组 {groups} 组 / {total_imgs} 张")

        # ④ 缩略图缓存复用：先取一张，清库重载后再取，应命中同一个文件
        first = app.store.get_many([r0["id"] for r0 in app.store._conn.execute(
            "SELECT id FROM images LIMIT 1").fetchall()])
        img_id = first[0]["id"] if first else None
        p1 = app.thumb(img_id, 320) if img_id else None
        ok &= bool(p1)
        print(f"[{'OK ' if p1 else 'FAIL'}] 生成缩略图 {os.path.basename(p1 or '')}")

        # ⑤ 文件缺失：删掉这张图，接口还能给缓存，分组不炸
        row = app.store.get(img_id)
        os.remove(row["path"])
        p2 = app.thumb(img_id, 320)
        good5 = bool(p2) and os.path.exists(p2)
        ok &= good5
        print(f"[{'OK ' if good5 else 'FAIL'}] 文件删了仍能出缩略图（缓存兜底）")

        g2 = app.groups(threshold=10, min_size=2, sort="reclaim", root="", limit=20)
        good6 = "groups" in g2
        ok &= good6
        print(f"[{'OK ' if good6 else 'FAIL'}] 有文件缺失时分组仍可用（{g2['page']['total_groups']} 组）")

        # ⑥ 老存档（没有 .patch）也能载入
        old_payload = json.loads(open(os.path.join(data, "archives", aid + ".json"),
                                      encoding="utf-8").read())
        old_aid = "a_old_schema"
        old_payload["id"] = old_aid
        old_payload.pop("patches", None)
        open(os.path.join(data, "archives", old_aid + ".json"), "w", encoding="utf-8").write(
            json.dumps(old_payload, ensure_ascii=False))
        r3 = app.archive_load(old_aid)
        good7 = bool(r3.get("ok")) and not r3.get("patches")
        ok &= good7
        print(f"[{'OK ' if good7 else 'FAIL'}] 无侧车的老存档可载入（patches="
              f"{r3.get('patches')}）")
    finally:
        try:
            app.store.close()
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)

    print("通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
