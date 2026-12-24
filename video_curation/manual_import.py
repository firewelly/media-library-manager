# -*- coding: utf-8 -*-
"""把手工合并/重剪好的簇输出导入目标文件夹并入库。

适用于：人工先把一个簇里的多个视频合并成根目录输出文件（不删除输出），
再由本工具统一搬入媒体库文件夹、继承原片/来源元数据并新建 DB 记录。

规则：
- 输出文件名沿用某个源文件名时，以该源文件对应备份记录作为基准元数据；
- 标签取该簇所有来源备份记录的并集（基准在前，其余按 created_at 排序）；
- 星数取基准记录（文件名带 ``!`` 前缀时也会被 stars_from_name 识别）；
- 描述/分类/年份/评分缺失时依次从其他来源补齐；
- 时间字段使用本地时间 ``YYYY-MM-DD HH:MM:SS``。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

from .common import (
    md5_of, now_str, probe_video, stars_from_name, strip_bangs, tags_union,
    validate_encoded,
)
from .db import connect_db, insert_video


def import_cluster_output(*, hold_dir: str, target_dir: str, db_path: str,
                          manifest_items: list[dict], backup_meta: list[dict],
                          cluster_outputs: list[tuple[int, str]],
                          dry_run: bool = False) -> list[dict]:
    backup_by_path = {b.get("file_path"): b for b in backup_meta if b.get("file_path")}
    manifest_by_cluster: dict[int, list[dict]] = {}
    for it in manifest_items:
        manifest_by_cluster.setdefault(int(it["cluster"]), []).append(it)

    conn = connect_db(db_path)
    cur = conn.cursor()
    audit = []
    try:
        for cid, name in cluster_outputs:
            cdir = os.path.join(hold_dir, f"cluster_{cid:04d}")
            src = os.path.join(cdir, name)
            dst = os.path.join(target_dir, name)
            if not os.path.isfile(src):
                raise FileNotFoundError(f"output missing: {src}")
            if os.path.exists(dst):
                raise FileExistsError(f"target exists: {dst}")
            if cur.execute(
                "SELECT 1 FROM videos WHERE file_path=? OR file_name=?",
                (dst, strip_bangs(name)),
            ).fetchone():
                raise RuntimeError(f"DB conflict: {name}")
            items = manifest_by_cluster.get(cid, [])
            rows = [backup_by_path[it["orig"]] for it in items if it.get("orig") in backup_by_path]
            base = next((r for r in rows if r.get("file_name") == name), None)
            if base is None:
                raise RuntimeError(f"no base backup metadata matching output name: {name}")
            ordered = [base] + sorted(
                [r for r in rows if r is not base],
                key=lambda r: r.get("created_at") or "",
            )
            tags = tags_union(*(r.get("tags") for r in ordered))
            desc = base.get("description") or next((r.get("description") for r in ordered if r.get("description")), None)
            genre = base.get("genre") or next((r.get("genre") for r in ordered if r.get("genre")), None)
            year = base.get("year") if base.get("year") is not None else next(
                (r.get("year") for r in ordered if r.get("year") is not None), None
            )
            rating = base.get("rating") if base.get("rating") is not None else next(
                (r.get("rating") for r in ordered if r.get("rating") is not None), None
            )
            stars = int(base.get("stars") or 0)
            if name.startswith("!"):
                stars = stars_from_name(name)
            title = base.get("title") or os.path.splitext(strip_bangs(name))[0]
            meta = probe_video(src)
            ok, res = validate_encoded(src)
            if not ok:
                raise RuntimeError(f"output invalid: {res}")
            md5 = md5_of(src)
            if dry_run:
                audit.append({
                    "cluster": cid, "file_name": name, "title": title, "stars": stars,
                    "tags": tags, "duration": int(round(meta.get("vduration") or meta.get("duration") or 0)),
                    "resolution": meta.get("resolution"), "size": meta.get("size"),
                    "dry_run": True,
                })
                continue
            os.makedirs(target_dir, exist_ok=True)
            shutil.move(src, dst)
            now = now_str()
            new_id = insert_video(
                cur, file_path=dst, file_size=meta["size"], title=title,
                description=desc, genre=genre, year=year, rating=rating,
                stars=stars, tags=tags, created_at=base.get("created_at") or now,
                duration=int(round(meta.get("vduration") or meta.get("duration") or 0)),
                resolution=meta.get("resolution") or "",
                file_created_time=base.get("file_created_time") or now,
                source_folder=target_dir, md5_hash=md5, updated_at=now,
            )
            conn.commit()
            audit.append({
                "cluster": cid, "id": new_id, "file_path": dst, "file_name": name,
                "title": title, "stars": stars, "tags": tags,
                "duration": int(round(meta.get("vduration") or meta.get("duration") or 0)),
                "resolution": meta.get("resolution"), "size": meta.get("size"),
                "md5": md5, "metadata_sources": [r["file_path"] for r in ordered],
                "created_at": base.get("created_at"), "inserted_at": now,
            })
            # 清理空簇目录
            if os.path.isdir(cdir):
                for x in list(os.listdir(cdir)):
                    p = os.path.join(cdir, x)
                    if x == ".DS_Store" and os.path.isfile(p):
                        os.unlink(p)
                if not os.listdir(cdir):
                    os.rmdir(cdir)
    finally:
        conn.close()
    return audit


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="导入手工合并/重剪的簇输出并入库")
    p.add_argument("--hold-dir", required=True)
    p.add_argument("--target-dir", required=True)
    p.add_argument("--db", required=True)
    p.add_argument("--manifest", required=True, help="隔离清单 JSON")
    p.add_argument("--backup", required=True, help="已隔离记录元数据备份 JSON")
    p.add_argument("--cluster-output", action="append", required=True,
                   help="簇编号=输出文件名，可重复，例如 --cluster-output 22=merged.mp4")
    p.add_argument("--audit", help="审计 JSON 输出路径")
    p.add_argument("--dry-run", action="store_true")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    outputs = []
    for raw in args.cluster_output:
        if "=" not in raw:
            raise SystemExit(f"invalid --cluster-output: {raw}")
        cid, name = raw.split("=", 1)
        outputs.append((int(cid), name))
    manifest = json.load(open(args.manifest, encoding="utf-8"))
    manifest = manifest.get("items", manifest) if isinstance(manifest, dict) else manifest
    backup = json.load(open(args.backup, encoding="utf-8"))
    backup = backup.get("items", backup) if isinstance(backup, dict) else backup
    audit = import_cluster_output(
        hold_dir=args.hold_dir, target_dir=args.target_dir, db_path=args.db,
        manifest_items=manifest, backup_meta=backup,
        cluster_outputs=outputs, dry_run=args.dry_run,
    )
    for row in audit:
        print(json.dumps({k: row.get(k) for k in ("cluster", "id", "file_name", "stars",
                                                  "duration", "resolution", "size", "dry_run")},
                         ensure_ascii=False))
    if args.audit:
        os.makedirs(os.path.dirname(os.path.abspath(args.audit)), exist_ok=True)
        with open(args.audit, "w", encoding="utf-8") as f:
            json.dump(audit, f, ensure_ascii=False, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
