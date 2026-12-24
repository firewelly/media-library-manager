# -*- coding: utf-8 -*-
"""收尾人工已审阅簇：导入暂存视频、继承被删原片星数/标签、清理目录。

人工审阅约定：
- 每个 ``cluster_XXXX/`` 根目录中的符号链接指向库内原片；
- 子目录中的视频是 6-01 后隔离出来的无星重复视频；
- 若人工删掉了簇里的符号链接，表示库内对应原片也应删除，
  其星数、标签、描述等由新导入视频继承（新视频按星数补 ``!`` 前缀）；
- ``_保留对照.txt`` 中的 ``保留: <路径>`` 行用于识别被删的库内原片；
- 根目录下的视频文件视为已合并输出，不参与导入；
- 所有删除通过 send2trash 移入废纸篓。
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime

from .common import (
    bang_prefix, md5_of, now_str, probe_video, split_tags, stars_from_name,
    strip_bangs, tags_union, trash_path, unique_target_path, VIDEO_EXTS,
)
from .compare import list_held_files
from .db import connect_db, delete_video_and_relations, insert_video


def _load_manifest(path: str | None):
    if not path:
        return []
    data = json.load(open(path, encoding="utf-8"))
    return data.get("items", data) if isinstance(data, dict) else data


def _load_backup(path: str | None):
    if not path:
        return []
    data = json.load(open(path, encoding="utf-8"))
    return data.get("items", data) if isinstance(data, dict) else data


def parse_note_targets(note_path: str) -> list[str]:
    out = []
    if not os.path.exists(note_path):
        return out
    with open(note_path, encoding="utf-8") as f:
        for line in f:
            if "保留:" not in line:
                continue
            part = line.split("保留:", 1)[1].strip()
            part = re.split(r"\s{2,}相似度=", part)[0].strip()
            part = re.split(r"\s*相似度=", part)[0].strip()
            if part:
                out.append(part)
    return out


def _match_backup(p: str, cluster_dir: str, cid: int, manifest_by_cluster: dict,
                  backup_by_orig: dict, backup_by_strip: dict):
    bname = os.path.basename(p)
    stripped = strip_bangs(bname)
    for it in manifest_by_cluster.get(cid, []):
        moved = it.get("moved", "")
        if os.path.abspath(moved) == os.path.abspath(p):
            bk = backup_by_orig.get(it.get("orig", ""))
            if bk:
                return bk
    for it in manifest_by_cluster.get(cid, []):
        if strip_bangs(os.path.basename(it.get("moved", ""))) == stripped:
            bk = backup_by_orig.get(it.get("orig", ""))
            if bk:
                return bk
    cands = backup_by_strip.get(stripped, [])
    return cands[0] if cands else None


def build_plan(*, hold_dir: str, target_dir: str, db_path: str, manifest_items: list[dict],
               backup_meta: list[dict], min_cluster: int | None = None,
               max_cluster: int | None = None, trash_source_clusters: set[int] | None = None):
    trash_source_clusters = trash_source_clusters or set()
    manifest_by_cluster: dict[int, list[dict]] = {}
    for it in manifest_items:
        manifest_by_cluster.setdefault(int(it["cluster"]), []).append(it)
    backup_by_orig = {b.get("file_path"): b for b in backup_meta if b.get("file_path")}
    backup_by_strip: dict[str, list[dict]] = {}
    for b in backup_meta:
        fp = b.get("file_path") or b.get("file_name") or ""
        if fp:
            backup_by_strip.setdefault(strip_bangs(os.path.basename(fp)), []).append(b)

    conn = connect_db(db_path, readonly=True)
    cur = conn.cursor()
    plan = []
    errors = []
    taken: set[str] = set()
    try:
        for d in sorted(glob.glob(os.path.join(hold_dir, "cluster_*"))):
            try:
                cid = int(os.path.basename(d).split("_", 1)[1])
            except Exception:
                continue
            if min_cluster is not None and cid < min_cluster:
                continue
            if max_cluster is not None and cid > max_cluster:
                continue
            symlinks = []
            for name in os.listdir(d):
                p = os.path.join(d, name)
                if os.path.islink(p):
                    symlinks.append((name, os.readlink(p)))
            files = list_held_files(d)
            note_targets = parse_note_targets(os.path.join(d, "_保留对照.txt"))
            sym_targets = {t for _, t in symlinks}
            deleted_lib_targets = [t for t in note_targets if t not in sym_targets]

            if cid in trash_source_clusters:
                for p in files:
                    plan.append({"cluster": cid, "op": "trash_source_after_merge",
                                 "src": p, "dst": None, "name": os.path.basename(p)})
                continue
            if not files:
                plan.append({"cluster": cid, "op": "no_files", "src": None, "dst": None,
                             "n_symlinks": len(symlinks),
                             "deleted_lib_targets": deleted_lib_targets})
                continue

            for p in files:
                bname = os.path.basename(p)
                stripped = strip_bangs(bname)
                bk = _match_backup(p, d, cid, manifest_by_cluster, backup_by_orig,
                                   backup_by_strip) or {}
                if not bk:
                    errors.append({"cluster": cid, "file": p, "warning": "backup metadata missing"})
                meta = probe_video(p)
                stars = stars_from_name(bname)
                tags = bk.get("tags") or ""
                title = bk.get("title") or os.path.splitext(stripped)[0]
                desc = bk.get("description")
                genre = bk.get("genre")
                year = bk.get("year")
                rating = bk.get("rating")
                duration = bk.get("duration") or int(round(meta.get("vduration") or meta.get("duration") or 0))
                resolution = bk.get("resolution") or meta.get("resolution")
                orig_row = None
                inherit = False
                if not symlinks and deleted_lib_targets:
                    tgt = deleted_lib_targets[0]
                    row = cur.execute("SELECT * FROM videos WHERE file_path=?", (tgt,)).fetchone()
                    if row is None:
                        row = cur.execute(
                            "SELECT * FROM videos WHERE file_path LIKE ?",
                            ("%/" + os.path.basename(tgt),),
                        ).fetchone()
                    if row is not None:
                        orig_row = dict(row)
                        inherit = True
                        stars = orig_row.get("stars") or stars
                        tags = tags_union(orig_row.get("tags"), tags)
                        if not desc:
                            desc = orig_row.get("description")
                        if not genre:
                            genre = orig_row.get("genre")
                        if year is None and orig_row.get("year") is not None:
                            year = orig_row.get("year")
                        if rating is None and orig_row.get("rating") is not None:
                            rating = orig_row.get("rating")
                    else:
                        errors.append({"cluster": cid, "file": p,
                                       "warning": f"deleted library row not found: {tgt}"})

                if inherit:
                    stem, ext = os.path.splitext(stripped)
                    base_name = bang_prefix(stars) + stem + ext
                else:
                    base_name = bname
                dst = unique_target_path(target_dir, base_name, taken)
                collision = dst != os.path.join(target_dir, base_name)
                plan.append({
                    "cluster": cid, "op": "import", "src": p, "dst": dst,
                    "src_name": bname, "dst_name": os.path.basename(dst),
                    "stars": stars, "tags": tags, "title": title,
                    "description": desc, "genre": genre, "year": year, "rating": rating,
                    "duration": duration, "resolution": resolution,
                    "file_created_time": bk.get("file_created_time"),
                    "created_at": bk.get("created_at"),
                    "inherit": inherit,
                    "orig_target": orig_row.get("file_path") if orig_row else None,
                    "orig_id": orig_row.get("id") if orig_row else None,
                    "orig_stars": orig_row.get("stars") if orig_row else None,
                    "orig_tags": orig_row.get("tags") if orig_row else None,
                    "collision": collision,
                    "deleted_lib_targets": deleted_lib_targets,
                    "backup_missing": not bool(bk),
                })
    finally:
        conn.close()
    return plan, errors


def apply_plan(*, plan: list[dict], errors: list[dict], hold_dir: str, target_dir: str,
               db_path: str, note_archive: str, dry_run: bool = True) -> dict:
    if not dry_run:
        os.makedirs(note_archive, exist_ok=True)
        os.makedirs(target_dir, exist_ok=True)
    now = now_str()
    conn = connect_db(db_path)
    cur = conn.cursor()
    results = []
    try:
        for op in plan:
            if op["op"] == "trash_source_after_merge":
                p = op["src"]
                if os.path.exists(p):
                    try:
                        if not dry_run:
                            trash_path(p)
                        results.append({"op": "trash_source", "path": p, "ok": True})
                    except Exception as e:
                        results.append({"op": "trash_source", "path": p, "ok": False, "err": str(e)})
                continue
            if op["op"] != "import":
                continue
            src, dst = op["src"], op["dst"]
            if not os.path.exists(src):
                results.append({"op": "import", "src": src, "ok": False, "err": "src missing"})
                continue
            if dry_run:
                results.append({"op": "import", "cluster": op["cluster"], "src": src,
                                "dst": dst, "ok": True, "dry_run": True,
                                "stars": op["stars"], "inherit": op.get("inherit")})
                continue
            try:
                os.makedirs(target_dir, exist_ok=True)
                shutil.move(src, dst)
                try:
                    meta = probe_video(dst)
                    ok, res = _validate(dst)
                    if not ok:
                        raise RuntimeError(f"moved file invalid: {res}")
                    size = meta["size"]
                    md5 = md5_of(dst)
                    file_name = strip_bangs(os.path.basename(dst))
                    title = strip_bangs(op["title"]) if op.get("title") else os.path.splitext(file_name)[0]
                    duration = op.get("duration") or int(round(meta.get("vduration") or meta.get("duration") or 0))
                    resolution = op.get("resolution") or meta.get("resolution")
                    fct = op.get("file_created_time")
                    if not fct:
                        st = os.stat(dst)
                        fct = datetime.fromtimestamp(
                            getattr(st, "st_birthtime", st.st_ctime)
                        ).strftime("%Y-%m-%d %H:%M:%S")
                    new_id = insert_video(
                        cur, file_path=dst, file_size=size, title=title,
                        description=op.get("description"), genre=op.get("genre"),
                        year=op.get("year"), rating=op.get("rating"),
                        stars=op.get("stars") or 0, tags=op.get("tags") or "",
                        created_at=op.get("created_at") or now,
                        duration=int(duration or 0), resolution=resolution or "",
                        file_created_time=fct, source_folder=target_dir,
                        md5_hash=md5, updated_at=now,
                    )
                    if op.get("inherit") and op.get("orig_id"):
                        oid = op["orig_id"]
                        delete_video_and_relations(cur, oid)
                        ot = op.get("orig_target")
                        if ot and os.path.exists(ot):
                            try:
                                trash_path(ot)
                            except Exception as e:
                                results.append({"op": "trash_lib_warn", "path": ot, "err": str(e)})
                    conn.commit()
                except Exception:
                    conn.rollback()
                    # 文件已搬走但入库失败：尽量搬回暂存区，避免丢文件
                    if os.path.exists(dst) and not os.path.exists(src):
                        try:
                            shutil.move(dst, src)
                        except Exception:
                            pass
                    raise
                results.append({
                    "op": "import", "cluster": op["cluster"], "src": src, "dst": dst,
                    "new_id": new_id, "stars": op.get("stars"), "inherit": op.get("inherit"),
                    "orig_deleted": op.get("orig_target"), "ok": True,
                })
            except Exception as e:
                results.append({"op": "import", "cluster": op["cluster"], "src": src,
                                "ok": False, "err": str(e)})

        # 清理已处理簇：归档 note、删除 symlink、空子目录/空簇目录（根目录有输出则保留）
        if not dry_run:
            touched = {op.get("cluster") for op in plan if op.get("cluster") is not None}
            failed = {
                r.get("cluster") for r in results
                if (r.get("op") == "import" and not r.get("ok"))
                or (r.get("op") == "trash_source" and not r.get("ok"))
            }
            for cid in sorted(touched - failed):
                d = os.path.join(hold_dir, f"cluster_{cid:04d}")
                if not os.path.isdir(d):
                    continue
                note = os.path.join(d, "_保留对照.txt")
                if os.path.exists(note):
                    shutil.move(note, os.path.join(note_archive, f"cluster_{cid:04d}.txt"))
                for name in list(os.listdir(d)):
                    p = os.path.join(d, name)
                    if os.path.islink(p):
                        os.unlink(p)
                for root, _, fs in os.walk(d, topdown=False):
                    if os.path.abspath(root) == os.path.abspath(d):
                        continue
                    for f in fs:
                        if f == ".DS_Store":
                            try:
                                os.unlink(os.path.join(root, f))
                            except OSError:
                                pass
                    try:
                        if not os.listdir(root):
                            os.rmdir(root)
                    except OSError:
                        pass
                ds = os.path.join(d, ".DS_Store")
                if os.path.exists(ds):
                    try:
                        os.unlink(ds)
                    except OSError:
                        pass
                if os.path.isdir(d) and not os.listdir(d):
                    os.rmdir(d)
    finally:
        conn.close()
    return {"applied_at": now, "apply": not dry_run, "plan": plan, "errors": errors,
            "results": results}


def _validate(path: str) -> tuple[bool, object]:
    from .common import validate_encoded
    return validate_encoded(path)


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="收尾人工已审阅簇：导入、继承星数/标签、清理")
    p.add_argument("--hold-dir", required=True, help="隔离暂存目录")
    p.add_argument("--target-dir", required=True, help="导入目标文件夹")
    p.add_argument("--db", required=True, help="媒体库 SQLite 数据库路径")
    p.add_argument("--manifest", help="隔离清单 JSON")
    p.add_argument("--backup", help="已删/隔离记录元数据备份 JSON")
    p.add_argument("--note-archive", help="对照 note 归档目录（默认 <hold-dir>/_notes_archive）")
    p.add_argument("--audit", help="审计 JSON 输出路径")
    p.add_argument("--min-cluster", type=int)
    p.add_argument("--max-cluster", type=int)
    p.add_argument("--trash-source-clusters", help="合并后直接删除源文件的簇，逗号分隔（如 22）")
    p.add_argument("--apply", action="store_true", help="真正执行；默认只生成计划")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    manifest = _load_manifest(args.manifest)
    backup = _load_backup(args.backup)
    trash_clusters = set()
    if args.trash_source_clusters:
        trash_clusters = {int(x) for x in args.trash_source_clusters.split(",") if x.strip()}
    plan, errors = build_plan(
        hold_dir=args.hold_dir, target_dir=args.target_dir, db_path=args.db,
        manifest_items=manifest, backup_meta=backup,
        min_cluster=args.min_cluster, max_cluster=args.max_cluster,
        trash_source_clusters=trash_clusters,
    )
    from collections import Counter
    print("ops:", dict(Counter(x["op"] for x in plan)))
    print("imports:", sum(1 for x in plan if x["op"] == "import"),
          "inherit:", sum(1 for x in plan if x.get("inherit")),
          "errors/warnings:", len(errors))
    for e in errors[:20]:
        print(" WARN", e)
    result = apply_plan(
        plan=plan, errors=errors, hold_dir=args.hold_dir, target_dir=args.target_dir,
        db_path=args.db,
        note_archive=args.note_archive or os.path.join(args.hold_dir, "_notes_archive"),
        dry_run=not args.apply,
    )
    if args.audit:
        os.makedirs(os.path.dirname(os.path.abspath(args.audit)), exist_ok=True)
        with open(args.audit, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=1)
        print("audit ->", args.audit)
    if args.apply:
        ok = sum(1 for r in result["results"] if r.get("op") == "import" and r.get("ok"))
        print("APPLIED", len(result["results"]), "actions; imported ok:", ok)
    return 0


if __name__ == "__main__":
    sys.exit(main())
