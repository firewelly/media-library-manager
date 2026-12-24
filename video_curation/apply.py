# -*- coding: utf-8 -*-
"""执行 review JSON 中的清理/替换/合并/导入决策。

动作语义：
- ``keep_lib``：保留库内原片，删除该分量中被淘汰的暂存文件（drop）；
- ``replace_lib``：用更完整/合并后的版本替换库内原片，沿用原 DB 行 id、原路径/文件名、
  原标题与星数；标签取并集；旧文件移入废纸篓；合并输出沿用库内原片文件名；
- ``import_new`` / ``merge_new``：把暂存中与库内无关/误报的视频（或合并结果）
  按原文件名导入目标目录并新建 DB 记录；
- 清理簇目录：归档 ``_保留对照.txt``、删除符号链接、移除空子目录和空簇目录。

安全默认：删除一律通过 send2trash 移入废纸篓；支持 --dry-run 预演。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from collections import Counter

from .common import (
    VIDEO_EXTS, md5_of, now_str, probe_video, stars_from_name, strip_bangs,
    tags_union, trash_path, unique_target_path, validate_encoded,
)
from .db import (
    connect_db, fetch_video_by_path, insert_video, update_video_for_replace,
)
from .merge import merge_segments


def _fill_from_sources(lib_row: dict | None, base_file: dict, appended_files: list[dict]):
    """计算替换/合并后的元数据：星数另由调用方继承，这里处理标签并集与缺失字段补齐。"""
    lib_row = lib_row or {}
    bk = base_file.get("backup") or {}
    tags = tags_union(lib_row.get("tags"), bk.get("tags"))
    desc = lib_row.get("description") or bk.get("description")
    genre = lib_row.get("genre") or bk.get("genre")
    year = lib_row.get("year") if lib_row.get("year") is not None else bk.get("year")
    rating = lib_row.get("rating") if lib_row.get("rating") is not None else bk.get("rating")
    title = (
        lib_row.get("title") or bk.get("title")
        or os.path.splitext(strip_bangs(base_file.get("name") or ""))[0]
    )
    for f in appended_files:
        ab = f.get("backup") or {}
        tags = tags_union(tags, ab.get("tags"))
        if not desc:
            desc = ab.get("description")
        if not genre:
            genre = ab.get("genre")
        if year is None:
            year = ab.get("year")
        if rating is None:
            rating = ab.get("rating")
    return title, desc, genre, year, rating, tags


def _segments_for_merge(files_by_idx: dict[int, dict], base_idx: int,
                        appended: list[dict]) -> list[tuple]:
    base_f = files_by_idx[base_idx]
    bp = probe_video(base_f["path"])
    if bp.get("probe_error"):
        raise RuntimeError(f"probe base failed: {bp['probe_error']}")
    segs = [(base_f["path"], None, None)]
    for ap in appended:
        f = files_by_idx[ap["idx"]]
        vd = probe_video(f["path"]).get("vduration") or 0
        for start, end in ap.get("runs", []):
            end_s = min(float(end) + 1.0, vd) if vd else float(end) + 1.0
            start_s = float(start)
            if end_s - start_s >= 0.4:
                segs.append((f["path"], start_s, end_s))
    return segs


def apply_review(*, hold_dir: str, target_dir: str, db_path: str, review: list[dict],
                 result_json: str | None = None, note_archive: str | None = None,
                 dry_run: bool = False, only_clusters: set[int] | None = None,
                 log_path: str | None = None, progress=None) -> list[dict]:
    """执行 review 列表并返回结果记录列表。"""
    note_archive = note_archive or os.path.join(hold_dir, "_notes_archive")
    os.makedirs(note_archive, exist_ok=True)
    os.makedirs(target_dir, exist_ok=True)
    if result_json:
        os.makedirs(os.path.dirname(os.path.abspath(result_json)), exist_ok=True)

    conn = connect_db(db_path)
    cur = conn.cursor()
    results: list[dict] = []
    counts: Counter = Counter()
    taken: set[str] = set()
    t0 = time.time()

    def log(msg):
        if progress:
            progress(msg)
        elif log_path:
            with open(log_path, "a", encoding="utf-8") as lf:
                lf.write(msg + "\n")

    def add_trash(path: str | None, cid: int, why: str = ""):
        if not path or not os.path.exists(path):
            return
        try:
            if not dry_run:
                trash_path(path)
            results.append({"cluster": cid, "op": "trash", "path": path, "why": why})
        except Exception as e:
            results.append({"cluster": cid, "op": "trash_error", "path": path, "err": str(e)})

    def add_trash_lib_old(path: str, cid: int):
        if not path or not os.path.exists(path):
            return
        try:
            if not dry_run:
                trash_path(path)
            results.append({"cluster": cid, "op": "trash_lib_old", "path": path})
        except Exception as e:
            results.append({"cluster": cid, "op": "trash_error", "path": path, "err": str(e)})

    def dump_results():
        if result_json:
            with open(result_json, "w", encoding="utf-8") as f:
                json.dump(results, f, ensure_ascii=False, indent=1)

    try:
        for ci, item in enumerate(review):
            cid = int(item["cluster"])
            if only_clusters is not None and cid not in only_clusters:
                continue
            cdir = os.path.join(hold_dir, f"cluster_{cid:04d}")
            if not os.path.isdir(cdir):
                log(f"[{ci + 1}/{len(review)}] c{cid} SKIP (cluster dir missing / already processed)")
                continue

            files = item.get("files", [])
            files_by_idx = {int(f.get("idx", i)): f for i, f in enumerate(files)}
            lib_idx = next((i for i, f in enumerate(files) if f.get("role") == "LIB"), None)
            lib_path = files[lib_idx]["path"] if lib_idx is not None else None
            lib_row = None
            if lib_path:
                lib_row = fetch_video_by_path(cur, lib_path)
                if lib_row is None:
                    results.append({"cluster": cid, "op": "error",
                                    "msg": "library DB row missing: " + lib_path})
                    log(f"[{ci + 1}/{len(review)}] c{cid} ERROR lib row missing")
                    continue

            actions = item.get("decision", {}).get("actions", [])
            cluster_ok = True
            cluster_errs: list[str] = []
            action_line = []

            for a in actions:
                act = a["action"]
                base_idx = int(a["base"])
                appended = a.get("append") or []
                drop = a.get("drop") or []
                action_line.append((act, base_idx, [x["idx"] for x in appended], drop))
                counts[act] += 1
                tmp_path = None
                try:
                    if act == "keep_lib":
                        for idx in drop:
                            if lib_idx is not None and int(idx) == lib_idx:
                                continue
                            add_trash(files_by_idx[int(idx)]["path"], cid, "keep_lib_drop")
                        continue

                    appended_files = [files_by_idx[int(x["idx"])] for x in appended]

                    if act == "replace_lib":
                        if lib_idx is None or lib_row is None:
                            raise RuntimeError("replace_lib requires a library original")
                        if os.path.dirname(lib_path) == os.path.abspath(target_dir):
                            final_path = lib_path
                        else:
                            final_path = unique_target_path(target_dir, os.path.basename(lib_path), taken)

                        if appended:
                            segs = _segments_for_merge(files_by_idx, base_idx, appended)
                            tmp_path = os.path.join(
                                target_dir, f".merge_tmp_{cid}_{int(time.time() * 1000)}.mp4"
                            )
                            if dry_run:
                                log(f"DRY merge replace c{cid}: base={base_idx} segs={len(segs)} "
                                    f"name={os.path.basename(final_path)}")
                                continue
                            ok, res = merge_segments(segs, tmp_path,
                                                     log_path=f"/tmp/video_curation_merge_c{cid}.log")
                            if not ok:
                                raise RuntimeError(str(res))
                            op = probe_video(tmp_path)
                            md5 = md5_of(tmp_path)
                            old_lib = lib_path
                            if os.path.exists(old_lib) and old_lib != final_path:
                                add_trash_lib_old(old_lib, cid)
                            if os.path.exists(final_path):
                                add_trash_lib_old(final_path, cid)
                            os.replace(tmp_path, final_path)
                            tmp_path = None
                            title, desc, genre, year, rating, tags = _fill_from_sources(
                                lib_row, files_by_idx[base_idx], appended_files
                            )
                            dur = int(round(op["vduration"] if op["vduration"] > 0 else op["duration"]))
                            fct = lib_row.get("file_created_time") or now_str()
                            update_video_for_replace(
                                cur, lib_row["id"], file_path=final_path,
                                file_size=op["size"], title=title, description=desc,
                                genre=genre, year=year, rating=rating,
                                stars=lib_row.get("stars") or 0, tags=tags,
                                file_created_time=fct, duration=dur,
                                resolution=op["resolution"], source_folder=target_dir,
                                md5_hash=md5,
                            )
                            conn.commit()
                            results.append({
                                "cluster": cid, "op": "replace_lib_merged",
                                "old_id": lib_row["id"], "new_path": final_path,
                                "duration": dur, "segments": len(segs),
                                "stars": lib_row.get("stars") or 0,
                                "tags": tags, "title": title,
                            })
                            used = set()
                            if base_idx != lib_idx:
                                used.add(base_idx)
                            used.update(int(x["idx"]) for x in appended)
                            used.update(int(i) for i in drop if int(i) != lib_idx)
                            for idx in sorted(used):
                                add_trash(files_by_idx[idx]["path"], cid, "replace_lib_merged_src")
                        else:
                            if base_idx == lib_idx:
                                continue
                            src = files_by_idx[base_idx]["path"]
                            if dry_run:
                                log(f"DRY replace single c{cid}: {os.path.basename(src)} -> {final_path}")
                                continue
                            if os.path.exists(lib_path) and lib_path != final_path:
                                add_trash_lib_old(lib_path, cid)
                            if os.path.exists(final_path):
                                add_trash_lib_old(final_path, cid)
                            shutil.move(src, final_path)
                            op = probe_video(final_path)
                            ok, res = validate_encoded(final_path)
                            if not ok:
                                raise RuntimeError(f"moved file invalid: {res}")
                            md5 = md5_of(final_path)
                            title, desc, genre, year, rating, tags = _fill_from_sources(
                                lib_row, files_by_idx[base_idx], []
                            )
                            dur = int(round(op["vduration"] if op["vduration"] > 0 else op["duration"]))
                            fct = lib_row.get("file_created_time") or now_str()
                            update_video_for_replace(
                                cur, lib_row["id"], file_path=final_path,
                                file_size=op["size"], title=title, description=desc,
                                genre=genre, year=year, rating=rating,
                                stars=lib_row.get("stars") or 0, tags=tags,
                                file_created_time=fct, duration=dur,
                                resolution=op["resolution"], source_folder=target_dir,
                                md5_hash=md5,
                            )
                            conn.commit()
                            results.append({
                                "cluster": cid, "op": "replace_lib_single",
                                "old_id": lib_row["id"], "src": src,
                                "new_path": final_path, "duration": dur,
                                "stars": lib_row.get("stars") or 0,
                                "tags": tags, "title": title,
                            })
                            for idx in drop:
                                if int(idx) == lib_idx or int(idx) == base_idx:
                                    continue
                                add_trash(files_by_idx[int(idx)]["path"], cid, "replace_lib_single_drop")

                    elif act in ("import_new", "merge_new"):
                        base_f = files_by_idx[base_idx]
                        bk = base_f.get("backup") or {}
                        if appended:
                            segs = _segments_for_merge(files_by_idx, base_idx, appended)
                            final_path = unique_target_path(target_dir, base_f["name"], taken)
                            if dry_run:
                                log(f"DRY merge_new c{cid}: base={base_idx} segs={len(segs)} "
                                    f"name={os.path.basename(final_path)}")
                                continue
                            tmp_path = os.path.join(
                                target_dir, f".merge_tmp_{cid}_{int(time.time() * 1000)}.mp4"
                            )
                            ok, res = merge_segments(segs, tmp_path,
                                                     log_path=f"/tmp/video_curation_merge_c{cid}.log")
                            if not ok:
                                raise RuntimeError(str(res))
                            _, desc, genre, year, rating, tags = _fill_from_sources(
                                None, base_f, appended_files
                            )
                            title = bk.get("title") or os.path.splitext(strip_bangs(base_f["name"]))[0]
                            op = probe_video(tmp_path)
                            md5 = md5_of(tmp_path)
                            os.replace(tmp_path, final_path)
                            tmp_path = None
                            dur = int(round(op["vduration"] if op["vduration"] > 0 else op["duration"]))
                            stars = stars_from_name(base_f["name"])
                            new_id = insert_video(
                                cur, file_path=final_path, file_size=op["size"], title=title,
                                description=desc, genre=genre, year=year, rating=rating,
                                stars=stars, tags=tags,
                                created_at=bk.get("created_at") or now_str(),
                                duration=dur, resolution=op["resolution"],
                                file_created_time=bk.get("file_created_time") or now_str(),
                                source_folder=target_dir, md5_hash=md5,
                            )
                            conn.commit()
                            results.append({
                                "cluster": cid, "op": "import_new_merged", "new_id": new_id,
                                "new_path": final_path, "segments": len(segs),
                                "stars": stars, "tags": tags, "title": title, "duration": dur,
                            })
                            used = {base_idx}
                            used.update(int(x["idx"]) for x in appended)
                            used.update(int(i) for i in drop)
                            for idx in sorted(used):
                                add_trash(files_by_idx[idx]["path"], cid, "merge_new_src")
                        else:
                            src = base_f["path"]
                            final_path = unique_target_path(target_dir, base_f["name"], taken)
                            if dry_run:
                                log(f"DRY import_new c{cid}: {src} -> {final_path}")
                                continue
                            shutil.move(src, final_path)
                            op = probe_video(final_path)
                            ok, res = validate_encoded(final_path)
                            if not ok:
                                raise RuntimeError(f"moved file invalid: {res}")
                            md5 = md5_of(final_path)
                            _, desc, genre, year, rating, tags = _fill_from_sources(None, base_f, [])
                            title = bk.get("title") or os.path.splitext(strip_bangs(base_f["name"]))[0]
                            dur = int(round(op["vduration"] if op["vduration"] > 0 else op["duration"]))
                            stars = stars_from_name(base_f["name"])
                            new_id = insert_video(
                                cur, file_path=final_path, file_size=op["size"], title=title,
                                description=desc, genre=genre, year=year, rating=rating,
                                stars=stars, tags=tags,
                                created_at=bk.get("created_at") or now_str(),
                                duration=dur, resolution=op["resolution"],
                                file_created_time=bk.get("file_created_time") or now_str(),
                                source_folder=target_dir, md5_hash=md5,
                            )
                            conn.commit()
                            results.append({
                                "cluster": cid, "op": "import_new_single", "new_id": new_id,
                                "src": src, "new_path": final_path, "stars": stars,
                                "tags": tags, "title": title, "duration": dur,
                            })
                            for idx in drop:
                                if int(idx) == base_idx:
                                    continue
                                add_trash(files_by_idx[int(idx)]["path"], cid, "import_new_drop")
                    else:
                        raise RuntimeError(f"unknown action: {act}")
                except Exception as e:
                    cluster_ok = False
                    cluster_errs.append(f"{act}: {e}")
                    results.append({"cluster": cid, "op": "error", "action": act, "err": str(e)})
                    if tmp_path and os.path.exists(tmp_path):
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass

            # 清理簇目录（归档 note、删除 symlink/空目录；有错误或仍有视频则保留目录）
            try:
                if not dry_run:
                    note = os.path.join(cdir, "_保留对照.txt")
                    if os.path.exists(note):
                        shutil.move(note, os.path.join(note_archive, f"cluster_{cid:04d}.txt"))
                    if os.path.isdir(cdir):
                        for name in list(os.listdir(cdir)):
                            p = os.path.join(cdir, name)
                            if os.path.islink(p):
                                os.unlink(p)
                        for root, _, fs in os.walk(cdir, topdown=False):
                            if os.path.abspath(root) == os.path.abspath(cdir):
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
                        ds = os.path.join(cdir, ".DS_Store")
                        if os.path.exists(ds):
                            try:
                                os.unlink(ds)
                            except OSError:
                                pass
                        if cluster_ok and not cluster_errs:
                            rem = [
                                f for _, _, fs in os.walk(cdir) for f in fs
                                if f.lower().endswith(VIDEO_EXTS)
                            ]
                            if not rem and os.path.isdir(cdir) and not os.listdir(cdir):
                                os.rmdir(cdir)
            except Exception as e:
                results.append({"cluster": cid, "op": "cleanup_error", "err": str(e)})

            log(f"[{ci + 1}/{len(review)}] c{cid} {action_line} errs={cluster_errs}")
            if (ci + 1) % 5 == 0:
                dump_results()
        dump_results()
        log(f"DONE {round(time.time() - t0, 1)} s actions {dict(counts)} "
            f"results {len(results)} errors "
            f"{sum(1 for r in results if r.get('op') == 'error' or str(r.get('op', '')).endswith('_error'))}")
        return results
    finally:
        conn.close()


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="执行 review JSON 的清理/合并/替换/导入决策")
    p.add_argument("--hold-dir", required=True, help="隔离暂存目录")
    p.add_argument("--target-dir", required=True, help="媒体库目标文件夹")
    p.add_argument("--db", required=True, help="媒体库 SQLite 数据库路径")
    p.add_argument("--review", required=True, help="review JSON 路径")
    p.add_argument("--result-json", help="结果审计 JSON 输出路径")
    p.add_argument("--note-archive", help="_保留对照.txt 归档目录（默认 <hold-dir>/_notes_archive）")
    p.add_argument("--clusters", help="只处理指定簇，逗号分隔")
    p.add_argument("--dry-run", action="store_true", help="只打印计划，不改文件/数据库")
    p.add_argument("--log", help="日志文件路径")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    with open(args.review, encoding="utf-8") as f:
        review = json.load(f)
    only = None
    if args.clusters:
        only = {int(x) for x in args.clusters.split(",") if x.strip()}

    def progress(msg):
        print(msg, flush=True)
        if args.log:
            with open(args.log, "a", encoding="utf-8") as lf:
                lf.write(msg + "\n")

    results = apply_review(
        hold_dir=args.hold_dir,
        target_dir=args.target_dir,
        db_path=args.db,
        review=review,
        result_json=args.result_json,
        note_archive=args.note_archive,
        dry_run=args.dry_run,
        only_clusters=only,
        log_path=args.log,
        progress=progress,
    )
    errors = sum(1 for r in results if r.get("op") == "error" or str(r.get("op", "")).endswith("_error"))
    print("errors:", errors)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
