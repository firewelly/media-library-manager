#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""JavSP 批量补刮完成后的收尾：归位、改名、回填 DB 路径、导入元数据。

输入：
  results/missing_scrape_mapping.json  {暂存路径: 原始路径}
  /Volumes/Video/_scrape_in            暂存目录（每番号一个）

行为：
  - 有 movie.json：按演员归位到 JAV/<演员>/<番号> <标题>/
  - 无 movie.json：退回原始目录
  - DB 路径同步
  - 调用 import_scraped_sidecars.py 导入元数据
"""
import datetime
import json
import os
import re
import sqlite3
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from place_scraped_mixed import load_actor_map, sanitize  # noqa: E402

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'media_library.db')
STAGE = '/Volumes/Video/_scrape_in'
JAV = '/Volumes/Video/JAV'
MAP_FILE = 'results/missing_scrape_mapping.json'
VEXT = ('.mp4', '.avi', '.mkv', '.wmv', '.ts', '.mov', '.m4v')


def nfd(s):
    import unicodedata
    return unicodedata.normalize('NFD', s or '')


def move_into(src_dir, dst_dir):
    os.makedirs(dst_dir, exist_ok=True)
    for name in os.listdir(src_dir):
        s, t = os.path.join(src_dir, name), os.path.join(dst_dir, name)
        if os.path.exists(t):
            print(f'    目标已有同名文件，跳过: {t}')
            continue
        os.rename(s, t)
    if not os.listdir(src_dir):
        os.rmdir(src_dir)


def main():
    apply_ = '--apply' in sys.argv
    data = json.load(open(MAP_FILE, encoding='utf-8'))
    mapping = data['mapping']
    resolve = load_actor_map()
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    conn = sqlite3.connect(DB, timeout=30)

    staged_dirs = [os.path.join(STAGE, d) for d in sorted(os.listdir(STAGE))]
    staged_dirs = [d for d in staged_dirs if os.path.isdir(d)]
    scraped = unscraped = 0
    final_map = {}
    import_targets = []

    for d in staged_dirs:
        sidecar = os.path.join(d, 'movie.json')
        videos = [f for f in os.listdir(d) if os.path.splitext(f)[1].lower() in VEXT]
        if not videos:
            continue
        orig = mapping.get(os.path.join(d, videos[0]))
        if not orig:
            print(f'  [跳过-无映射] {d}')
            continue
        if os.path.isfile(sidecar):
            info = json.load(open(sidecar, encoding='utf-8')).get('info', {})
            code = info.get('dvdid') or os.path.basename(d)
            title = sanitize(info.get('title') or '')
            actor = (info.get('actress') or [None])[0]
            dest_actor = resolve(actor)[0] if actor else '#未知女优'
            newname = sanitize(f'{code} {title}'.strip())
            dst = os.path.join(JAV, dest_actor, newname)
            print(f'  {code}: {dest_actor}/{newname[:50]}')
            if apply_:
                move_into(d, dst)
            final = os.path.join(dst, os.path.basename(orig))
            final_map[orig] = final
            import_targets.append(final)
            scraped += 1
        else:
            dst = os.path.dirname(orig)
            print(f'  [未刮削-退回] {os.path.basename(orig)[:50]} -> {dst[-40:]}')
            if apply_:
                move_into(d, dst)
            final_map[orig] = orig
            unscraped += 1

    print(f'\n已刮削 {scraped}，未刮削退回 {unscraped}')
    if not apply_:
        print('干跑结束（--apply 执行）')
        return

    # 回填 DB 路径
    updated = 0
    for orig, final in final_map.items():
        row = conn.execute('SELECT id FROM videos WHERE file_path=? OR nas_path=?', (orig, orig)).fetchone()
        if not row:
            continue
        vid = row[0]
        conn.execute('UPDATE videos SET file_path=?, nas_path=?, file_name=?, source_folder=?, updated_at=? WHERE id=?',
                     (final, final, os.path.basename(final), os.path.dirname(final), now, vid))
        if os.path.isfile(os.path.join(os.path.dirname(final), 'poster.jpg')):
            conn.execute('UPDATE javdb_info SET local_cover_path=? WHERE video_id=?',
                         (os.path.join(os.path.dirname(final), 'poster.jpg'), vid))
        updated += 1
    conn.commit()
    conn.close()
    print(f'DB 路径更新 {updated} 条')

    if import_targets:
        open('results/import_targets.txt', 'w', encoding='utf-8').write('\n'.join(import_targets))
        subprocess.run([sys.executable, '-I', 'import_scraped_sidecars.py', '--apply'], check=False)


if __name__ == '__main__':
    main()
