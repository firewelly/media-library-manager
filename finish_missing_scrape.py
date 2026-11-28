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
import unicodedata

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from place_scraped_mixed import load_actor_map, sanitize  # noqa: E402


def norm_nfc(s):
    return unicodedata.normalize('NFC', s or '')


def find_dir_on_disk(path):
    """按 NFC 归一化在父目录里找磁盘上的实际形式（SMB 上 NFD/NFC 混杂）"""
    if os.path.isdir(path):
        return path
    parent, base = os.path.split(path)
    if os.path.isdir(parent):
        for n in os.listdir(parent):
            if norm_nfc(n) == norm_nfc(base):
                return os.path.join(parent, n)
    return path

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'media_library.db')
STAGE = '/Volumes/Video/_scrape_in'
JAV = '/Volumes/Video/JAV'
MAP_FILE = 'results/missing_scrape_mapping.json'
VEXT = ('.mp4', '.avi', '.mkv', '.wmv', '.ts', '.mov', '.m4v')


def nfd(s):
    import unicodedata
    return unicodedata.normalize('NFD', s or '')


def move_into(src_dir, dst_dir):
    """把暂存目录内容并入 dst_dir，返回 [(源名, 目标名)] 供 DB 用磁盘实际形式"""
    os.makedirs(dst_dir, exist_ok=True)
    moved = []
    for name in os.listdir(src_dir):
        s, t = os.path.join(src_dir, name), os.path.join(dst_dir, name)
        if os.path.exists(t):
            print(f'    目标已有同名文件，跳过: {t}')
            continue
        os.rename(s, t)
        moved.append((name, name))
    if not os.listdir(src_dir):
        os.rmdir(src_dir)
    return moved


def pick_moved_name(moved, want):
    """从 move_into 结果里按 NFC 归一化找磁盘上实际的目标名"""
    for s_name, d_name in moved:
        if norm_nfc(s_name) == norm_nfc(want):
            return d_name
    return want


def main():
    apply_ = '--apply' in sys.argv
    only = None
    for a in sys.argv[1:]:
        if a.startswith('--only='):
            only = a.split('=', 1)[1]
    data = json.load(open(MAP_FILE, encoding='utf-8'))
    # mapping 键按 NFC 归一化建索引：SMB listdir 返回 NFD，直接 get 会 miss
    norm_map = {}
    for k, v in data['mapping'].items():
        norm_map.setdefault(norm_nfc(k), v)
    resolve = load_actor_map()
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    conn = sqlite3.connect(DB, timeout=30)

    staged_dirs = [os.path.join(STAGE, d) for d in sorted(os.listdir(STAGE))]
    staged_dirs = [d for d in staged_dirs if os.path.isdir(d)]
    scraped = unscraped = 0
    final_map = {}
    import_targets = []

    for d in staged_dirs:
        if only and os.path.basename(d) != only:
            continue
        sidecar = os.path.join(d, 'movie.json')
        videos = [f for f in os.listdir(d) if os.path.splitext(f)[1].lower() in VEXT]
        if not videos:
            continue
        orig = norm_map.get(norm_nfc(os.path.join(d, videos[0])))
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
            dst = find_dir_on_disk(os.path.join(JAV, dest_actor, newname))
            print(f'  {code}: {os.path.relpath(dst, JAV)[:55]}')
            moved = move_into(d, dst) if apply_ else []
            final_name = pick_moved_name(moved, os.path.basename(orig)) if apply_ else os.path.basename(orig)
            final = os.path.join(dst, final_name)
            final_map[orig] = final
            import_targets.append(final)
            scraped += 1
        else:
            dst = find_dir_on_disk(os.path.dirname(orig))
            print(f'  [未刮削-退回] {os.path.basename(orig)[:50]} -> {dst[-40:]}')
            moved = move_into(d, dst) if apply_ else []
            final_name = pick_moved_name(moved, os.path.basename(orig)) if apply_ else os.path.basename(orig)
            final = os.path.join(dst, final_name)
            final_map[orig] = final
            unscraped += 1

    print(f'\n已刮削 {scraped}，未刮削退回 {unscraped}')
    if not apply_:
        print('干跑结束（--apply 执行）')
        return

    # 回填 DB 路径
    updated = 0
    for orig, final in final_map.items():
        # DB 里新旧两种归一化形式都可能存在，双形式匹配
        row = None
        for ov in (orig, norm_nfc(orig), unicodedata.normalize('NFD', orig)):
            row = conn.execute('SELECT id FROM videos WHERE file_path=? OR nas_path=?', (ov, ov)).fetchone()
            if row:
                break
        if not row:
            print(f'  [DB 无记录] ...{orig[-55:]}')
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
