#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""去掉 JAV/usr 文件名里的下载站前缀（hhd800.com@、kpkp3.com-、第一会所@ 等），
并把改名同步回数据库（videos.file_path/nas_path/file_name）。

默认干跑；--apply 才执行。
"""
import os
import re
import sqlite3
import sys
import unicodedata

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'media_library.db')
SIZE_FILES = ['results/usr_video_sizes.tsv', 'results/jav_video_sizes.tsv']
VIDEO_EXT = {'.mp4', '.avi', '.mkv', '.wmv', '.ts', '.mov', '.m4v', '.mpg', '.mpeg'}
SIDECARS = ['', '-poster.jpg', '-thumb.jpg', '.nfo', '.json']

SITE_PREFIX = re.compile(
    r'^(?:[A-Za-z0-9][A-Za-z0-9.-]*\.(?:com|net|org|cc|tv|me|xyz|top)[@_-])+', re.I)
HAND_PREFIXES = [
    (re.compile(r'^frozencliffs@第一会所@(?:\[HD\])?'), ''),
    (re.compile(r'^龍王@18P2P@'), ''),
    (re.compile(r'^\[QVODABM\]-'), ''),
]
CODE_ONLY = re.compile(r'^([A-Za-z]{2,6})0*(\d+)([a-z]*)$')


def nfd(s):
    return unicodedata.normalize('NFD', s or '')


def new_name(base):
    name = base
    for pat, repl in HAND_PREFIXES:
        name = pat.sub(repl, name)
    name = SITE_PREFIX.sub('', name)
    if name == base:
        return None
    # 去前缀后只剩番号本体时，规范成大写、去零填充
    stem, ext = os.path.splitext(name)
    m = CODE_ONLY.match(stem)
    if m:
        stem = f'{m.group(1).upper()}-{int(m.group(2))}'
        name = stem + ext
    elif re.match(r'^[a-z]{2,6}-\d+', stem):
        name = stem.upper() + ext
    return name if name and name != base else None


def load_candidates():
    out = []
    for f in SIZE_FILES:
        if not os.path.isfile(f):
            continue
        for line in open(f, encoding='utf-8', errors='replace'):
            try:
                size, path = line.rstrip('\n').split('\t', 1)
            except ValueError:
                continue
            if '/.@__thumb/' in path or os.path.basename(path).startswith('._'):
                continue
            if os.path.splitext(path)[1].lower() not in VIDEO_EXT:
                continue
            base = os.path.basename(path)
            nn = new_name(base)
            if nn and nn != base:
                out.append((int(size), path, nn))
    return out


def update_db(old_path, new_path, apply_):
    conn = sqlite3.connect(DB)
    k_dir, k_name = nfd(os.path.dirname(old_path)), nfd(os.path.basename(old_path))
    rows = []
    for vid, fp, np_ in conn.execute('SELECT id, file_path, nas_path FROM videos'):
        for raw in (fp, np_):
            if raw and (nfd(os.path.dirname(raw)), nfd(os.path.basename(raw))) == (k_dir, k_name):
                rows.append(vid)
                break
    if apply_:
        for vid in rows:
            conn.execute('UPDATE videos SET file_path=?, nas_path=?, file_name=?, updated_at=datetime(\'now\',\'localtime\') WHERE id=?',
                         (new_path, new_path, os.path.basename(new_path), vid))
        conn.commit()
    conn.close()
    return rows


def main():
    apply_ = '--apply' in sys.argv
    cands = load_candidates()
    print(f"{'执行' if apply_ else '干跑'}：{len(cands)} 个文件待去站点前缀")
    renamed = skipped = db_rows = 0
    for size, path, nn in sorted(cands):
        d = os.path.dirname(path)
        target = os.path.join(d, nn)
        print(f'  {size/1024/1024:8.1f}MB {os.path.basename(path)}\n              -> {nn}')
        if os.path.exists(target):
            print('    目标已存在，跳过')
            skipped += 1
            continue
        ids = update_db(path, target, apply_)
        db_rows += len(ids)
        if not apply_:
            continue
        try:
            os.rename(path, target)
        except OSError as exc:
            print(f'    重命名失败: {exc}')
            skipped += 1
            continue
        old_base = os.path.splitext(path)[0]
        new_base = os.path.splitext(target)[0]
        for suf in SIDECARS[1:]:
            p = old_base + suf
            if os.path.isfile(p):
                try:
                    os.rename(p, new_base + suf)
                except OSError:
                    pass
        renamed += 1
    print(f"\n{'完成' if apply_ else '干跑结束'}：重命名 {renamed}，跳过 {skipped}，DB 同步行 {db_rows}")


if __name__ == '__main__':
    main()
