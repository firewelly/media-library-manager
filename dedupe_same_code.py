#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同一文件夹内同番号多视频去重：保留更完整/中字/高清的一份，删除多余编码。

保守规则（命中任一即整组跳过，只报告不删）：
  - 分碟/分段标记：CD1、Disc、Part、#1、_1.._n、A-H 后缀、前編/後編、初会篇/再会篇、vol.
  - 时长差 > 15%（可能是不同剪辑/短片）
  - 无法读取时长
保留优先级：中文字幕(-C/中文字幕) > 无码(-U/-UC) > 分辨率 > 码率/大小。

默认干跑；--apply 执行。
"""
import os
import re
import sqlite3
import subprocess
import sys
import unicodedata

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'media_library.db')
VEXT = ('.mp4', '.avi', '.mkv', '.wmv', '.ts', '.mov', '.m4v', '.mpg', '.mpeg')
PART = re.compile(
    r'(?:CD\s*\d|Disc\s*\d|Part\s*\d|[#_]\d{1,2}(?:\.|$)|'
    r'[-_ ][A-H](?:\.|$|\s)|前編|後編|上巻|下巻|初会篇|再会篇|vol\.?\s*\d|'
    r'_\d{1,2}\.(?:mp4|avi|mkv|wmv|ts)$)', re.I)


def nfd(s):
    return unicodedata.normalize('NFD', s or '')


def probe(path):
    try:
        out = subprocess.run(
            ['/opt/homebrew/bin/ffprobe', '-v', 'error', '-show_entries',
             'format=duration,size,bit_rate:stream=width,height,codec_name',
             '-of', 'default=noprint_wrappers=1', path],
            capture_output=True, text=True, timeout=60).stdout
        d = {}
        for line in out.splitlines():
            if '=' in line:
                k, v = line.split('=', 1)
                d[k] = v
        return {
            'dur': float(d.get('duration') or 0),
            'w': int(float(d.get('width') or 0)),
            'h': int(float(d.get('height') or 0)),
            'br': int(float(d.get('bit_rate') or 0)),
            'size': os.path.getsize(path),
        }
    except Exception:
        return None


def quality_key(item):
    path, meta, name = item
    subs = 0 if re.search(r'-C\b|中文字幕|CHT|字幕', name, re.I) else 1
    unc = 0 if re.search(r'-U(?:C)?\b|uncensored|無碼|无码', name, re.I) else 1
    res = meta['w'] * meta['h']
    return (subs, unc, -res, -meta['br'], -meta['size'])


def main():
    apply_ = '--apply' in sys.argv
    conn = sqlite3.connect(DB, timeout=30)
    rows = conn.execute(
        'SELECT v.id, v.file_path, v.file_name, j.javdb_code FROM videos v '
        'JOIN javdb_info j ON j.video_id=v.id').fetchall()
    groups = {}
    for vid, fp, fn, code in rows:
        if not fp or not code:
            continue
        if os.path.splitext(fp)[1].lower() not in VEXT:
            continue
        if not os.path.isfile(fp):
            continue
        groups.setdefault((os.path.dirname(fp), code.upper()), []).append((vid, fp, fn))

    print(f"{'执行' if apply_ else '干跑'}")
    deleted = skipped = 0
    for (folder, code), items in sorted(groups.items()):
        if len(items) < 2:
            continue
        names = [x[2] for x in items]
        if any(PART.search(n) for n in names):
            print(f'  [跳过-分碟] {code} {folder[-50:]}')
            skipped += 1
            continue
        metas = []
        for vid, fp, fn in items:
            m = probe(fp)
            if not m or m['dur'] <= 0:
                metas = None
                break
            metas.append((fp, m, fn))
        if not metas:
            print(f'  [跳过-读取失败] {code} {folder[-50:]}')
            skipped += 1
            continue
        durs = [m['dur'] for _, m, _ in metas]
        if max(durs) - min(durs) > max(durs) * 0.15:
            print(f'  [跳过-时长差] {code} {folder[-50:]} {[round(x/60,1) for x in durs]}')
            skipped += 1
            continue
        metas.sort(key=quality_key)
        keep = metas[0]
        losers = metas[1:]
        print(f'  {code} 保留 {keep[2][:50]} ({keep[1]["w"]}x{keep[1]["h"]})')
        for fp, m, fn in losers:
            print(f'      删除 {fn[:55]} ({m["w"]}x{m["h"]}, {m["dur"]/60:.1f}min)')
            deleted += 1
            if not apply_:
                continue
            vid = next(v for v, p, _ in items if p == fp)
            try:
                os.remove(fp)
            except OSError as exc:
                print('        删除文件失败:', exc)
                continue
            base = os.path.splitext(fp)[0]
            for suf in ('-poster.jpg', '-thumb.jpg', '.nfo', '.json', '-fanart.jpg'):
                q = base + suf
                if os.path.isfile(q):
                    os.remove(q)
            conn.execute('DELETE FROM javdb_info WHERE video_id=?', (vid,))
            conn.execute('DELETE FROM video_actors WHERE video_id=?', (vid,))
            conn.execute('DELETE FROM videos WHERE id=?', (vid,))
    if apply_:
        conn.commit()
    conn.close()
    print(f"\n{'完成' if apply_ else '干跑结束'}：删除 {deleted}，跳过组 {skipped}")


if __name__ == '__main__':
    main()
