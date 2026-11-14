#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把三只混装文件夹拆分/刮削/归位后，videos 表里的路径同步到新位置。

规则：只处理 source_folder 命中三个原混装目录的行；按文件名匹配新位置；
目标已被其它行占用时删除旧行（同一文件只保留一条）。
"""
import datetime
import glob
import os
import sqlite3
import time
import unicodedata

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'media_library.db')
NEW_JSON = 'results/jav_movie_json_times.tsv'
CUTOFF = time.mktime((2026, 11, 7, 16, 0, 0, 0, 0, -1))
STAMPS = tuple(unicodedata.normalize('NFD', x) for x in ('SSIS-154 1ヶ月', 'MIUM-168 あなた', 'DORI-009 【VR】'))
RENAME = {unicodedata.normalize('NFD', 'MEYD00280HHB_000.mp4'): unicodedata.normalize('NFD', 'MEYD-280.mp4'),
          unicodedata.normalize('NFD', 'MIDE00117HHB_000.mp4'): unicodedata.normalize('NFD', 'MIDE-117.mp4')}
EXT = ('.mp4', '.avi', '.mkv', '.wmv', '.ts', '.mov', '.m4v')
UNSCRAPED = ['020522-001', '021316-245', 'FC2-764223', 'HEYZO-1052', 'KTG-8',
             'T-28459', 'S-CUTE 171 YOU', 'TS璇女王4', '一ノ瀬アメリ~KIRARI 03']


def main():
    newdirs = []
    for line in open(NEW_JSON, encoding='utf-8', errors='replace'):
        mtime, path = line.rstrip('\n').split('\t', 1)
        if int(mtime) > CUTOFF:
            newdirs.append(os.path.dirname(path))
    for name in UNSCRAPED:
        p = os.path.join('/Volumes/Video/JAV/#未知女优', name)
        if os.path.isdir(p):
            newdirs.append(p)
    newdirs += [p for p in glob.glob('/Volumes/Video/_scrape_hold/*') if os.path.isdir(p)]

    index = {}
    for d in newdirs:
        for f in os.listdir(d):
            if os.path.splitext(f)[1].lower() in EXT:
                index.setdefault(unicodedata.normalize('NFD', f), []).append(os.path.join(d, f))
    print(f'新目录 {len(newdirs)}，索引文件 {len(index)}')

    conn = sqlite3.connect(DB, timeout=30)
    rows = conn.execute('SELECT id, file_name, file_path, nas_path, source_folder FROM videos').fetchall()
    print(f'读取 videos {len(rows)} 行')
    owner = {}
    for vid, fn, fp, np_, sf in rows:
        if fp:
            owner[unicodedata.normalize('NFD', fp)] = vid
        if np_:
            owner[unicodedata.normalize('NFD', np_)] = vid

    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    updated = dup = 0
    for vid, fn, fp, np_, sf in rows:
        if not any(k in unicodedata.normalize('NFD', sf or '') for k in STAMPS):
            continue
        targets = index.get(RENAME.get(unicodedata.normalize('NFD', fn), unicodedata.normalize('NFD', fn)))
        if not targets:
            continue
        target = targets[0]
        if fp and unicodedata.normalize('NFD', os.path.normpath(fp)) == unicodedata.normalize('NFD', os.path.normpath(target)):
            continue
        other = owner.get(unicodedata.normalize('NFD', target))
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
            owner[unicodedata.normalize('NFD', target)] = vid
            updated += 1
    conn.commit()
    print(f'路径更新 {updated}，重复行删除 {dup}')
    left = conn.execute("SELECT count(*) FROM videos WHERE source_folder LIKE '%SSIS-154 1ヶ月%' "
                        "OR source_folder LIKE '%MIUM-168 あなた%' OR source_folder LIKE '%DORI-009 【VR】%'").fetchone()[0]
    print(f'旧路径残留 {left} 行')
    conn.close()


if __name__ == '__main__':
    main()
