#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把混装文件夹拆分/刮削/归位后，videos 表里的路径同步到新位置。

规则：只处理 source_folder 命中 stamps 的行；按文件名匹配新位置；
目标已被其它行占用时删除旧行（同一文件只保留一条）。

具体番号/文件名属于个人媒体数据，不入库：运行时从 JSON 配置读取
（默认 results/sync_moved_paths.json，该目录已被 .gitignore 覆盖）。格式：

{
  "cutoff": "2026-11-07 16:00:00",            # 只取该时间之后写出 movie.json 的新目录
  "new_json": "results/jav_movie_json_times.tsv",   # 每行：mtime<TAB>movie.json 路径
  "stamps": ["ABC-123 标题", "DEF-456 标题"],  # 原混装目录名片段，用于定位待同步行
  "rename": {"ABC00123HHB_000.mp4": "ABC-123.mp4"},  # 改名映射（可选）
  "unscraped_dir": "/Volumes/Video/JAV/#未知女优",
  "unscraped": ["FC2-123456"],                 # 该目录下未刮削的子文件夹名（可选）
  "hold_glob": "/Volumes/Video/_scrape_hold/*"  # 额外待同步目录（可选）
}

用法：
  python3 sync_moved_paths.py --data results/sync_moved_paths.json
"""
import argparse
import datetime
import glob
import json
import os
import sqlite3
import sys
import time
import unicodedata

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'media_library.db')
DATA_DEFAULT = 'results/sync_moved_paths.json'
EXT = ('.mp4', '.avi', '.mkv', '.wmv', '.ts', '.mov', '.m4v')


def norm(s):
    return unicodedata.normalize('NFD', s or '')


def load_config(path):
    """读取个人媒体数据配置；缺失时给出格式说明并退出。"""
    if not os.path.exists(path):
        print(f'缺少配置 {path}；这是个人媒体数据，不入库，需本地自建。', file=sys.stderr)
        print('格式见本文件开头 docstring。', file=sys.stderr)
        return None
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def main():
    ap = argparse.ArgumentParser(description='同步混装文件夹归位后的 videos 路径')
    ap.add_argument('--data', default=DATA_DEFAULT, help='个人媒体数据配置（JSON）')
    args = ap.parse_args()

    cfg = load_config(args.data)
    if cfg is None:
        return 2

    stamps_raw = [s for s in cfg.get('stamps') or [] if s]
    stamps = tuple(norm(s) for s in stamps_raw)
    rename = {norm(k): norm(v) for k, v in (cfg.get('rename') or {}).items()}
    cutoff = time.mktime(time.strptime(cfg['cutoff'], '%Y-%m-%d %H:%M:%S'))

    newdirs = []
    for line in open(cfg['new_json'], encoding='utf-8', errors='replace'):
        mtime, path = line.rstrip('\n').split('\t', 1)
        if int(mtime) > cutoff:
            newdirs.append(os.path.dirname(path))
    unscraped_dir = cfg.get('unscraped_dir')
    for name in cfg.get('unscraped') or []:
        if not unscraped_dir:
            break
        p = os.path.join(unscraped_dir, name)
        if os.path.isdir(p):
            newdirs.append(p)
    if cfg.get('hold_glob'):
        newdirs += [p for p in glob.glob(cfg['hold_glob']) if os.path.isdir(p)]

    index = {}
    for d in newdirs:
        for f in os.listdir(d):
            if os.path.splitext(f)[1].lower() in EXT:
                index.setdefault(norm(f), []).append(os.path.join(d, f))
    print(f'新目录 {len(newdirs)}，索引文件 {len(index)}')

    conn = sqlite3.connect(DB, timeout=30)
    rows = conn.execute('SELECT id, file_name, file_path, nas_path, source_folder FROM videos').fetchall()
    print(f'读取 videos {len(rows)} 行')
    owner = {}
    for vid, fn, fp, np_, sf in rows:
        if fp:
            owner[norm(fp)] = vid
        if np_:
            owner[norm(np_)] = vid

    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    updated = dup = 0
    for vid, fn, fp, np_, sf in rows:
        if not any(k in norm(sf) for k in stamps):
            continue
        targets = index.get(rename.get(norm(fn), norm(fn)))
        if not targets:
            continue
        target = targets[0]
        if fp and norm(os.path.normpath(fp)) == norm(os.path.normpath(target)):
            continue
        other = owner.get(norm(target))
        if other and other != vid:
            conn.execute('DELETE FROM javdb_info WHERE video_id=?', (vid,))
            conn.execute('DELETE FROM video_actors WHERE video_id=?', (vid,))
            conn.execute('DELETE FROM videos WHERE id=?', (vid,))
            dup += 1
        else:
            conn.execute(
                'UPDATE videos SET file_path=?, nas_path=?, file_name=?, source_folder=?, updated_at=? WHERE id=?',
                (target, target, os.path.basename(target), os.path.dirname(target), now, vid))
            conn.execute('UPDATE javdb_info SET local_cover_path=? WHERE video_id=?',
                         (os.path.join(os.path.dirname(target), 'poster.jpg'), vid))
            owner[norm(target)] = vid
            updated += 1
    conn.commit()
    print(f'路径更新 {updated}，重复行删除 {dup}')
    if stamps_raw:
        where = ' OR '.join(['source_folder LIKE ?'] * len(stamps_raw))
        left = conn.execute(f'SELECT count(*) FROM videos WHERE {where}',
                            [f'%{s}%' for s in stamps_raw]).fetchone()[0]
        print(f'旧路径残留 {left} 行')
    conn.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
