# -*- coding: utf-8 -*-
"""video_curation 单元/集成测试（完全隔离在临时目录，不触碰生产库）。"""

import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from video_curation.apply import apply_review
from video_curation.common import (
    bang_prefix, stars_from_name, tags_union, unique_target_path,
)
from video_curation.compare import CompareConfig, analyze_cluster, runs_from_bool
from video_curation.finalize import apply_plan, build_plan
from video_curation.merge import merge_segments


def _gen_video(path, duration=2, color="red", with_audio=False):
    # testsrc 画面细节足够，文件大小可通过 validate_encoded 的最小体积检查
    cmd = ["ffmpeg", "-y", "-loglevel", "error",
           "-f", "lavfi", "-i", f"testsrc=size=320x240:rate=25:duration={duration}"]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast"]
    if with_audio:
        cmd += ["-c:a", "aac", "-shortest"]
    cmd += [path]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr)


def _create_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_path TEXT, file_name TEXT, file_size INTEGER, file_hash TEXT,
            title TEXT, description TEXT, genre TEXT, year INTEGER, rating REAL,
            stars INTEGER, tags TEXT, nas_path TEXT, is_nas_online INTEGER,
            created_at TEXT, updated_at TEXT, thumbnail_data BLOB, thumbnail_path TEXT,
            duration INTEGER, resolution TEXT, file_created_time TEXT,
            source_folder TEXT, md5_hash TEXT
        );
        CREATE TABLE video_actors (video_id INTEGER, actor_id INTEGER);
        CREATE TABLE javdb_info (id INTEGER PRIMARY KEY AUTOINCREMENT, video_id INTEGER);
        CREATE TABLE javdb_info_tags (javdb_info_id INTEGER, tag_id INTEGER);
        """
    )
    conn.commit()
    conn.close()


class TestCommonAndCompare(unittest.TestCase):
    def test_star_marker_and_tags(self):
        self.assertEqual(
            [stars_from_name(x) for x in ("a.mp4", "!a.mp4", "!!a.mp4", "!!!a.mp4", "!!!!a.mp4")],
            [0, 2, 3, 4, 5],
        )
        self.assertEqual(bang_prefix(3), "!!")
        self.assertEqual(bang_prefix(1), "")
        self.assertEqual(tags_union("a, b", "b, c", "c, d"), "a, b, c, d")

    def test_runs_from_bool(self):
        self.assertEqual(runs_from_bool([0, 1, 1, 0, 1, 1], gap=2, min_len=2), [[1, 5]])
        self.assertEqual(runs_from_bool([1, 0, 0, 1], gap=0, min_len=2), [])

    def test_unique_target_path(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "x.mp4"), "w").close()
            p = unique_target_path(d, "x.mp4")
            self.assertEqual(os.path.basename(p), "x_1.mp4")

    def test_decisions_keep_replace_merge(self):
        cache = {}

        def pat(i):
            if i not in cache:
                cache[i] = np.random.default_rng(i).integers(0, 256, (27, 48), dtype=np.uint8)
            return cache[i]

        def frames(ids):
            return np.stack([pat(i) for i in ids])

        cfg = CompareConfig(min_unique=2, gap_merge=0)
        lib = {"idx": 0, "role": "LIB", "name": "lib.mp4", "path": "/x/lib.mp4",
               "duration": 3, "size": 100, "resolution": "720x404", "bitrate": 1,
               "stars": 2, "tags": "old"}
        h_short = {"idx": 1, "role": "H1", "name": "short.mp4", "path": "/y/short.mp4",
                   "duration": 3, "size": 100, "resolution": "720x404", "bitrate": 1,
                   "stars": 0, "tags": "new"}
        r = analyze_cluster([lib, h_short], [frames([0, 1, 2]), frames([0, 1, 2])], 0, cfg)
        self.assertEqual(r["decision"]["actions"][0]["action"], "keep_lib")

        h_long = dict(h_short, duration=5)
        r = analyze_cluster([lib, h_long], [frames([0, 1, 2]), frames([0, 1, 2, 3, 4])], 0, cfg)
        self.assertEqual(r["decision"]["actions"][0]["action"], "replace_lib")
        self.assertEqual(r["decision"]["actions"][0]["base"], 1)

        h_a = dict(h_short, duration=6)
        h_b = dict(h_short, idx=2, role="H2", duration=6, path="/y/b.mp4")
        r = analyze_cluster(
            [lib, h_a, h_b],
            [frames([0, 1, 2]), frames([0, 1, 2, 3, 4, 5]), frames([0, 1, 2, 6, 7, 8])],
            0, cfg,
        )
        act = r["decision"]["actions"][0]
        self.assertEqual(act["action"], "replace_lib")
        self.assertEqual(act["append"][0]["runs"], [[3, 5]])


class TestMerge(unittest.TestCase):
    def test_merge_normalizes_and_keeps_audio(self):
        with tempfile.TemporaryDirectory() as d:
            a = os.path.join(d, "a.mp4")
            b = os.path.join(d, "b.mp4")
            out = os.path.join(d, "out.mp4")
            _gen_video(a, duration=2, color="red", with_audio=True)
            _gen_video(b, duration=2, color="blue", with_audio=True)
            ok, res = merge_segments([(a, None, None), (b, 0.5, 1.5)], out, prefer_hw=False)
            self.assertTrue(ok, res)
            from video_curation.common import probe_video
            meta = probe_video(out)
            self.assertTrue(meta["has_video"] and meta["has_audio"])
            self.assertGreater(meta["duration"], 2.5)


class TestApplyAndFinalize(unittest.TestCase):
    def test_apply_replace_lib_single(self):
        with tempfile.TemporaryDirectory() as root:
            lib_dir = os.path.join(root, "lib")
            hold_dir = os.path.join(root, "hold")
            trash_dir = os.path.join(root, "trash")
            os.makedirs(lib_dir)
            os.makedirs(trash_dir)
            lib_path = os.path.join(lib_dir, "old.mp4")
            held_path = os.path.join(hold_dir, "cluster_0001", "sub", "new.mp4")
            os.makedirs(os.path.dirname(held_path))
            _gen_video(lib_path, duration=2, color="red")
            _gen_video(held_path, duration=3, color="blue")
            os.symlink(lib_path, os.path.join(hold_dir, "cluster_0001", "old.mp4"))
            db = os.path.join(root, "test.db")
            _create_db(db)
            conn = sqlite3.connect(db)
            conn.execute(
                "INSERT INTO videos(file_path,file_name,file_size,title,stars,tags,created_at,"
                "updated_at,duration,resolution,source_folder) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (lib_path, "old.mp4", os.path.getsize(lib_path), "Old Title", 3, "a, b",
                 "2026-01-01 00:00:00", "2026-01-01 00:00:00", 2, "160x120", lib_dir),
            )
            conn.commit()
            conn.close()

            review = [{
                "cluster": 1,
                "files": [
                    {"idx": 0, "role": "LIB", "name": "old.mp4", "path": lib_path},
                    {"idx": 1, "role": "H1", "name": "new.mp4", "path": held_path,
                     "backup": {"tags": "b, c", "title": "New Title",
                                "created_at": "2026-01-02 00:00:00"}},
                ],
                "decision": {"actions": [
                    {"action": "replace_lib", "base": 1, "append": [], "drop": [0], "keep": [1]}
                ]},
            }]

            def fake_trash(p):
                shutil.move(p, os.path.join(trash_dir, os.path.basename(p)))

            import video_curation.apply as apply_mod
            old_trash = apply_mod.trash_path
            apply_mod.trash_path = fake_trash
            try:
                results = apply_review(
                    hold_dir=hold_dir, target_dir=lib_dir, db_path=db, review=review,
                    result_json=os.path.join(root, "result.json"), dry_run=False,
                )
            finally:
                apply_mod.trash_path = old_trash
            self.assertFalse(any(r.get("op") == "error" for r in results))
            self.assertTrue(os.path.exists(lib_path))
            self.assertTrue(os.path.exists(os.path.join(trash_dir, "old.mp4")))
            self.assertFalse(os.path.exists(held_path))
            conn = sqlite3.connect(db)
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM videos").fetchone()
            conn.close()
            self.assertEqual(row["title"], "Old Title")
            self.assertEqual(row["stars"], 3)
            self.assertEqual(row["tags"], "a, b, c")
            self.assertEqual(row["file_name"], "old.mp4")
            self.assertIsNone(row["thumbnail_data"])

    def test_finalize_inherits_stars_and_tags(self):
        with tempfile.TemporaryDirectory() as root:
            lib_dir = os.path.join(root, "lib")
            hold_dir = os.path.join(root, "hold")
            trash_dir = os.path.join(root, "trash")
            os.makedirs(lib_dir)
            os.makedirs(trash_dir)
            old_lib = os.path.join(lib_dir, "old.mp4")
            held = os.path.join(hold_dir, "cluster_0002", "sub", "new.mp4")
            os.makedirs(os.path.dirname(held))
            _gen_video(old_lib, duration=2, color="red")
            _gen_video(held, duration=2, color="blue")
            note = os.path.join(hold_dir, "cluster_0002", "_保留对照.txt")
            with open(note, "w", encoding="utf-8") as f:
                f.write(f"[重复] {old_lib}\n  ⇒ 保留: {old_lib}  相似度=99.0 偏移=00:00:00 时长=00:00:02\n")
            manifest = os.path.join(root, "manifest.json")
            backup = os.path.join(root, "backup.json")
            import json
            with open(manifest, "w", encoding="utf-8") as f:
                json.dump({"items": [{"cluster": 2, "orig": old_lib, "moved": held}]}, f)
            with open(backup, "w", encoding="utf-8") as f:
                json.dump([{
                    "file_path": old_lib, "file_name": "old.mp4", "title": "New Title",
                    "stars": 0, "tags": "b, c", "duration": 2, "resolution": "160x120",
                    "created_at": "2026-01-02 00:00:00",
                    "file_created_time": "2026-01-02 00:00:00",
                }], f)
            db = os.path.join(root, "test.db")
            _create_db(db)
            conn = sqlite3.connect(db)
            conn.execute(
                "INSERT INTO videos(file_path,file_name,file_size,title,stars,tags,created_at,"
                "updated_at,duration,resolution,source_folder) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (old_lib, "old.mp4", os.path.getsize(old_lib), "Old Title", 3, "a, b",
                 "2026-01-01 00:00:00", "2026-01-01 00:00:00", 2, "160x120", lib_dir),
            )
            conn.commit()
            conn.close()

            with open(manifest, encoding="utf-8") as f:
                manifest_items = json.load(f)["items"]
            with open(backup, encoding="utf-8") as f:
                backup_meta = json.load(f)
            plan, errors = build_plan(
                hold_dir=hold_dir, target_dir=lib_dir, db_path=db,
                manifest_items=manifest_items,
                backup_meta=backup_meta,
            )
            self.assertEqual(errors, [])
            imp = [x for x in plan if x["op"] == "import"]
            self.assertEqual(len(imp), 1)
            self.assertTrue(imp[0]["inherit"])
            self.assertEqual(imp[0]["stars"], 3)
            self.assertEqual(imp[0]["tags"], "a, b, c")
            self.assertTrue(os.path.basename(imp[0]["dst"]).startswith("!!"))

            import video_curation.finalize as fin_mod
            old_trash = fin_mod.trash_path
            fin_mod.trash_path = lambda p: shutil.move(p, os.path.join(trash_dir, os.path.basename(p)))
            try:
                res = apply_plan(
                    plan=plan, errors=errors, hold_dir=hold_dir, target_dir=lib_dir,
                    db_path=db, note_archive=os.path.join(hold_dir, "_notes"), dry_run=False,
                )
            finally:
                fin_mod.trash_path = old_trash
            self.assertTrue(any(r.get("op") == "import" and r.get("ok") for r in res["results"]))
            self.assertTrue(os.path.exists(os.path.join(trash_dir, "old.mp4")))
            conn = sqlite3.connect(db)
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM videos").fetchall()
            conn.close()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["stars"], 3)
            self.assertEqual(rows[0]["tags"], "a, b, c")
            self.assertTrue(os.path.basename(rows[0]["file_path"]).startswith("!!"))


if __name__ == "__main__":
    unittest.main()
