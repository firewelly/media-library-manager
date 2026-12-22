#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""vid-fp 关系检查 · 范围盘点：从 media_library.db 导出 DXP4800 本地库的视频清单。

范围 = folders 表 is_active=1 且位于 DXP4800 的三个库：
  /Volumes/Video/JAV  /Volumes/Video/usr  /Volumes/Video/国产_NAS1
电影/电视剧未在 folders 登记不在范围内。

产物（vid_fp_work/）:
  targets.txt   NAS 本地路径清单（/volume1/Video/...，每行一个，LF）
  metadata.csv  video_id, nas_path, lib, file_name, title, javdb_code, actors,
                duration_s, size_bytes, md5_hash —— 供报告 join
  smoke.txt     冒烟测试清单（md5 已知重复对 + 随机样本）
"""
import csv
import random
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent
DB = REPO / 'media_library.db'
OUT = REPO / 'vid_fp_work'

PREFIXES = [
    '/Volumes/Video/JAV/',
    '/Volumes/Video/usr/',
    '/Volumes/Video/国产_NAS1/',
]

def to_nas(mac_path):
    return '/volume1/Video/' + mac_path[len('/Volumes/Video/'):]


def main():
    OUT.mkdir(exist_ok=True)
    con = sqlite3.connect(f'file:{DB}?mode=ro', uri=True)
    con.row_factory = sqlite3.Row

    like = ' OR '.join(['file_path LIKE ?'] * len(PREFIXES))
    args = [p + '%' for p in PREFIXES]
    rows = con.execute(
        f"""SELECT v.id, v.file_path, v.file_name, v.file_size, v.duration,
                   v.title, v.md5_hash,
                   (SELECT ji.javdb_code FROM javdb_info ji WHERE ji.video_id=v.id LIMIT 1) AS javdb_code,
                   (SELECT group_concat(a.name, '|') FROM video_actors va
                     JOIN actors a ON a.id=va.actor_id WHERE va.video_id=v.id) AS actors
            FROM videos v WHERE {like}""",
        args,
    ).fetchall()
    print(f'DB 命中 {len(rows)} 行')

    # targets.txt / metadata.csv
    seen = set()
    meta_rows = []
    for r in rows:
        nas = to_nas(r['file_path'])
        assert '\n' not in nas and '\r' not in nas, nas
        seen.add(nas)
        meta_rows.append({
            'video_id': r['id'],
            'nas_path': nas,
            'lib': nas[len('/volume1/Video/'):].split('/')[0],
            'file_name': r['file_name'] or '',
            'title': (r['title'] or '').replace('\n', ' '),
            'javdb_code': r['javdb_code'] or '',
            'actors': (r['actors'] or '').replace('\n', ' '),
            'duration_s': r['duration'] or 0,
            'size_bytes': r['file_size'] or 0,
            'md5_hash': r['md5_hash'] or '',
        })

    with open(OUT / 'targets.txt', 'w', encoding='utf-8', newline='\n') as f:
        f.write('\n'.join(seen) + '\n')

    cols = ['video_id', 'nas_path', 'lib', 'file_name', 'title', 'javdb_code',
            'actors', 'duration_s', 'size_bytes', 'md5_hash']
    with open(OUT / 'metadata.csv', 'w', encoding='utf-8', newline='') as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(meta_rows)

    # 冒烟清单：md5 已知重复对（双方都在 DXP 范围内）取 2 对 + 随机 2 个
    smoke = []
    pairs = con.execute(
        """SELECT v1.file_path AS a, v2.file_path AS b
           FROM videos v1 JOIN videos v2
             ON v1.md5_hash=v2.md5_hash AND v1.id<v2.id AND v1.md5_hash!=''
           WHERE v1.file_path LIKE '/Volumes/Video/%'
             AND v2.file_path LIKE '/Volumes/Video/%'
           LIMIT 2""",
    ).fetchall()
    for p in pairs:
        smoke += [to_nas(p['a']), to_nas(p['b'])]
    rest = [m['nas_path'] for m in meta_rows if m['nas_path'] not in smoke]
    random.seed(20261219)
    smoke += random.sample(rest, 2)
    with open(OUT / 'smoke.txt', 'w', encoding='utf-8', newline='\n') as f:
        f.write('\n'.join(smoke) + '\n')

    # 汇总
    by_lib = {}
    for m in meta_rows:
        s = by_lib.setdefault(m['lib'], [0, 0, 0])
        s[0] += 1
        try:
            s[1] += float(m['duration_s'])
        except (TypeError, ValueError):
            pass
        s[2] += m['size_bytes'] or 0
    print(f"{'库':<10}{'文件数':>8}{'时长h':>10}{'TB':>8}")
    for lib, (n, dur, sz) in sorted(by_lib.items()):
        print(f'{lib:<10}{n:>8}{dur/3600:>10.0f}{sz/1099511627776:>8.2f}')
    n, dur, sz = (sum(x[i] for x in by_lib.values()) for i in range(3))
    print(f'{"合计":<10}{n:>8}{dur/3600:>10.0f}{sz/1099511627776:>8.2f}')
    print(f'targets/metadata/smoke 已写入 {OUT}')
    print('冒烟清单:')
    for p in smoke:
        print('  ' + p)


if __name__ == '__main__':
    sys.exit(main())
