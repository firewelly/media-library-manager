#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""清理 JAV/usr 两个库中下载站夹带的广告视频，并同步删除数据库记录。

判定：文件名命中广告词库（不看大小，避免误伤真实短片）。
行为：
  1. 删除广告视频文件及其同名 sidecar（-poster.jpg/.nfo/.json）
  2. 删除 videos / javdb_info / video_actors 中对应记录
  3. 广告删完后若文件夹已无视频，连带清掉残留 sidecar 并删除空目录

默认干跑；--apply 才执行。用法：
  python3 cleanup_jav_ads.py            # 干跑
  python3 cleanup_jav_ads.py --apply    # 执行
"""
import os
import re
import sqlite3
import sys
import unicodedata
from collections import defaultdict
from datetime import datetime

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'media_library.db')
SIZE_FILES = ['results/usr_video_sizes.tsv', 'results/jav_video_sizes.tsv']
VIDEO_EXT = {'.mp4', '.avi', '.mkv', '.wmv', '.ts', '.mov', '.m4v', '.mpg', '.mpeg'}
AD_PATTERN = re.compile(
    r'社\s*區\s*最\s*新\s*情\s*報|社区最新情报|最新情报|台\s*妹\s*子|台湾妹妹|台湾uu|'
    r'美女裸聊|uu392|x\s*u\s*u\s*6\s*2|苍\s*老\s*师|三\s*上\s*悠\s*亚|有趣的小视频|'
    r'VIP2209|游戏导航|A漫|AVmans|女神在线视频|55h\.me', re.I)
SIDECAR_SUFFIXES = ['-poster.jpg', '.nfo', '.json', '-thumb.jpg']
JUNK_NAMES = {'.DS_Store', 'Thumbs.db', 'desktop.ini'}


def nfd(s):
    return unicodedata.normalize('NFD', s or '')


def load_ads():
    rows = []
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
            if AD_PATTERN.search(os.path.basename(path)):
                rows.append((int(size), path))
    return rows


def db_delete(paths, apply_):
    """按 (目录, 文件名) 精确匹配删除 DB 记录，返回 (videos, javdb_info, video_actors)"""
    conn = sqlite3.connect(DB)
    keys = {(nfd(os.path.dirname(p)), nfd(os.path.basename(p))) for p in paths}
    matched = []
    for vid, fp, fn, np_ in conn.execute('SELECT id, file_path, file_name, nas_path FROM videos'):
        for raw in (fp, np_):
            if not raw:
                continue
            if (nfd(os.path.dirname(raw)), nfd(os.path.basename(raw))) in keys:
                matched.append((vid, fn))
                break
    ids = [v for v, _ in matched]
    counts = (len(ids), 0, 0)
    if ids and apply_:
        q = ','.join('?' * len(ids))
        ji = conn.execute(f'DELETE FROM javdb_info WHERE video_id IN ({q})', ids).rowcount
        va = conn.execute(f'DELETE FROM video_actors WHERE video_id IN ({q})', ids).rowcount
        vd = conn.execute(f'DELETE FROM videos WHERE id IN ({q})', ids).rowcount
        conn.commit()
        counts = (vd, ji, va)
    conn.close()
    return matched, counts


def clean_dir(d, apply_):
    """广告删完后：若目录内已无视频，清掉残留 sidecar 并删除空目录"""
    if not os.path.isdir(d):
        return
    entries = [e for e in os.listdir(d)]
    videos = [e for e in entries if os.path.splitext(e)[1].lower() in VIDEO_EXT
              and not e.startswith('._')]
    if videos:
        return
    leftovers = [e for e in entries if e not in ('.@__thumb',) and not e.startswith('._')]
    print(f'  目录已无视频，清理残留 {len(leftovers)} 项: {d}')
    if not apply_:
        return
    for e in leftovers:
        p = os.path.join(d, e)
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError as exc:
            print(f'    删除失败 {p}: {exc}')
    for e in ('.@__thumb',):
        p = os.path.join(d, e)
        if os.path.isdir(p):
            for f in os.listdir(p):
                try:
                    os.remove(os.path.join(p, f))
                except OSError:
                    pass
            try:
                os.rmdir(p)
            except OSError:
                pass
    try:
        os.rmdir(d)
    except OSError as exc:
        print(f'    目录未删（非空）: {d} ({exc})')


def main():
    apply_ = '--apply' in sys.argv
    ads = load_ads()
    print(f"{'执行' if apply_ else '干跑'}：广告 {len(ads)} 个")
    log = open('results/ad_cleanup_20261107.log', 'a', encoding='utf-8')
    log.write(f"\n=== {datetime.now():%F %T} {'APPLY' if apply_ else 'DRY'} ===\n")

    dirs = set()
    for size, path in sorted(ads):
        print(f'  {size/1024/1024:7.1f}MB {path}')
        log.write(f'DEL {size}\t{path}\n')
        dirs.add(os.path.dirname(path))
        if not apply_:
            continue
        try:
            os.remove(path)
        except OSError as exc:
            print(f'    删除失败: {exc}')
            log.write(f'FAIL {path}: {exc}\n')
            continue
        base = os.path.splitext(path)[0]
        for suf in SIDECAR_SUFFIXES:
            p = base + suf
            if os.path.isfile(p):
                try:
                    os.remove(p)
                    log.write(f'DEL-SIDECAR {p}\n')
                except OSError as exc:
                    log.write(f'FAIL-SIDECAR {p}: {exc}\n')

    matched, counts = db_delete([p for _, p in ads], apply_)
    print(f'\nDB 匹配视频行: {len(matched)}')
    for vid, fn in matched[:10]:
        print(f'  #{vid} {fn[:50]}')
    if len(matched) > 10:
        print(f'  ... 其余 {len(matched) - 10} 条')
    if apply_:
        print(f'DB 删除: videos={counts[0]} javdb_info={counts[1]} video_actors={counts[2]}')
        log.write(f"DB videos={counts[0]} javdb_info={counts[1]} video_actors={counts[2]}\n")

    print('\n检查空目录:')
    for d in sorted(dirs):
        clean_dir(d, apply_)
    log.close()
    print('\n完成' if apply_ else '\n干跑结束（--apply 执行）')


if __name__ == '__main__':
    main()
