# -*- coding: utf-8 -*-
"""生成待审阅/自动审阅簇的决策 JSON。

典型用法::

    python -m video_curation.review \\
        --hold-dir /path/to/hold \\
        --db media_library.db \\
        --manifest /path/to/manifest.json \\
        --backup /path/to/deleted_db_backup.json \\
        --output /path/to/review.json

hold 目录约定：
- ``cluster_XXXX/`` 每个目录一个重复簇；
- 根目录的符号链接指向库内保留原片（作为 LIB 基准）；
- 子目录中放隔离出来的暂存视频（H1/H2/...）；
- 根目录下的视频文件视为已手工生成的输出，不参与本次审阅；
- 可选 ``_保留对照.txt`` 记录原对照关系。
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys

from .common import strip_bangs
from .compare import CompareConfig, review_hold, summarize_review
from .db import connect_db


def _load_json_list(path: str | None):
    if not path:
        return []
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict) and "items" in data:
        return data["items"]
    if isinstance(data, list):
        return data
    raise ValueError(f"unrecognized JSON structure: {path}")


def _load_manifest(path: str | None):
    if not path:
        return []
    return _load_json_list(path)


def build_db_map(db_path: str, hold_dir: str, min_cluster=None, max_cluster=None,
                 clusters=None) -> dict[str, dict]:
    conn = connect_db(db_path, readonly=True)
    try:
        cur = conn.cursor()
        out = {}
        for d in glob.glob(os.path.join(hold_dir, "cluster_*")):
            try:
                cid = int(os.path.basename(d).split("_", 1)[1])
            except Exception:
                continue
            if min_cluster is not None and cid < min_cluster:
                continue
            if max_cluster is not None and cid > max_cluster:
                continue
            if clusters and cid not in clusters:
                continue
            for name in os.listdir(d):
                p = os.path.join(d, name)
                if os.path.islink(p):
                    target = os.readlink(p)
                    row = cur.execute("SELECT * FROM videos WHERE file_path=?", (target,)).fetchone()
                    if row:
                        out[target] = dict(row)
        return out
    finally:
        conn.close()


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="逐帧比对重复簇并生成决策 JSON")
    p.add_argument("--hold-dir", required=True, help="隔离暂存目录（含 cluster_* 子目录）")
    p.add_argument("--db", required=True, help="媒体库 SQLite 数据库路径（只读打开）")
    p.add_argument("--manifest", help="隔离清单 JSON：{'items':[{'cluster','orig','moved'}]}")
    p.add_argument("--backup", help="已隔离/删除记录的元数据备份 JSON（列表）")
    p.add_argument("--output", required=True, help="输出 review JSON 路径")
    p.add_argument("--cache-dir", help="帧缓存目录（默认 <hold-dir>/_frame_cache）")
    p.add_argument("--min-cluster", type=int, help="只处理 cluster >= N")
    p.add_argument("--max-cluster", type=int, help="只处理 cluster <= N")
    p.add_argument("--clusters", help="只处理指定簇，逗号分隔")
    p.add_argument("--threads", type=int, default=1, help="抽帧线程数（默认 1，磁盘密集时保持单线程）")
    p.add_argument("--frame-width", type=int, default=48)
    p.add_argument("--frame-height", type=int, default=27)
    p.add_argument("--threshold", type=float, default=28.0, help="帧匹配平均像素差阈值")
    p.add_argument("--dominance", type=float, default=0.88, help="被包含判定覆盖率")
    p.add_argument("--related", type=float, default=0.25, help="关联判定最低覆盖率")
    p.add_argument("--min-unique", type=int, default=30, help="有效独有片段最少秒数")
    p.add_argument("--gap-merge", type=int, default=4, help="独有片段小缝隙合并秒数")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    clusters = None
    if args.clusters:
        clusters = {int(x) for x in args.clusters.split(",") if x.strip()}
    config = CompareConfig(
        frame_width=args.frame_width,
        frame_height=args.frame_height,
        threshold=args.threshold,
        dominance_ratio=args.dominance,
        related_ratio=args.related,
        min_unique=args.min_unique,
        gap_merge=args.gap_merge,
        threads=max(1, args.threads),
    )
    manifest = _load_manifest(args.manifest)
    backup = _load_json_list(args.backup)
    backup_by_path = {b.get("file_path"): b for b in backup if b.get("file_path")}
    backup_by_strip: dict[str, list[dict]] = {}
    for b in backup:
        fp = b.get("file_path") or b.get("file_name") or ""
        if fp:
            backup_by_strip.setdefault(strip_bangs(os.path.basename(fp)), []).append(b)

    db_map = build_db_map(args.db, args.hold_dir, args.min_cluster, args.max_cluster, clusters)
    results = review_hold(
        args.hold_dir,
        db_rows_by_path=db_map,
        backup_by_path=backup_by_path,
        backup_by_strip=backup_by_strip,
        manifest_items=manifest,
        config=config,
        cache_dir=args.cache_dir,
        min_cluster=args.min_cluster,
        max_cluster=args.max_cluster,
        clusters=clusters,
        progress=lambda msg: print(msg, flush=True),
    )
    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=1)
    print("saved", args.output, "clusters", len(results), "summary", dict(summarize_review(results)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
