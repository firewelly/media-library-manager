#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""6-01 后入库的无星重复视频清理（2026-12-20 用户已确认）。

范围：new_vs_old_list.csv 中判定 ∈ {重复, 高度相似, 片段已覆盖} 且 DB 无星号。
动作：
  1. 文件移入 影视/_dupes_hold_20261220/cluster_NNNN/<库>/，簇内附 _保留对照.txt
  2. 全部移动成功后：导出 DB 行级备份 → 删依赖行(video_actors/javdb_info) → 删 videos 行
安全：manifest JSON（原路径→新路径）可整体回滚；DB 备份可恢复行。
"""
import csv
import json
import os
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent
WORK = REPO / 'vid_fp_work'
DB = REPO / 'media_library.db'
HOLD = Path('~/影视/_dupes_hold_20261220')
APPLY = '--apply' in sys.argv

CAND = {'重复', '高度相似', '片段已覆盖'}


def dur_s(d):
    try:
        h, m, s = d.split(':')
        return int(h) * 3600 + int(m) * 60 + float(s)
    except Exception:
        return 0


def main():
    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys=ON')

    # 候选 = 判定三类 且 DB 无星；cluster 从 vdf_relations.csv 借映射
    path2cluster = {}
    for r in csv.DictReader(open(WORK / 'vdf_relations.csv', encoding='utf-8')):
        path2cluster[r['path']] = int(r['cluster'])
    cand = []
    for r in csv.DictReader(open(WORK / 'new_vs_old_list.csv', encoding='utf-8')):
        if r['判定'] not in CAND:
            continue
        row = con.execute("SELECT id, stars FROM videos WHERE file_path=?", (r['路径'],)).fetchone()
        if row is None:
            print(f"[skip 无DB行] {r['路径']}")
            continue
        stars = row['stars']
        if stars is not None and str(stars) not in ('', '0'):
            continue
        cand.append({'cluster': path2cluster.get(r['路径'], 9999), '判定': r['判定'], 'path': r['路径'],
                     'vid': row['id'], 'strong': r['最强老视频'], 'sim': r['相似度'],
                     'off': r['片段偏移'], 'dur': r['时长']})
    total_bytes = sum(os.path.getsize(c['path']) for c in cand if os.path.exists(c['path']))
    print(f'候选 {len(cand)} 个，合计 {total_bytes/1073741824:.2f} GB；APPLY={APPLY}')

    # 按簇组织移动
    by_cluster = {}
    for c in cand:
        by_cluster.setdefault(c['cluster'], []).append(c)
    manifest, moved, errors = [], [], []
    if APPLY:
        HOLD.mkdir(parents=True, exist_ok=True)
    for cl in sorted(by_cluster):
        members = by_cluster[cl]
        cdir = HOLD / f'cluster_{cl:04d}'
        if APPLY:
            cdir.mkdir(parents=True, exist_ok=True)
            with open(cdir / '_保留对照.txt', 'w', encoding='utf-8') as f:
                f.write('本文件夹为 6-01 后入库的无星重复视频（已从库中隔离）。\n')
                f.write('保留在库中的老版本（对照用，不在本文件夹内）：\n\n')
                for m in members:
                    f.write(f"[{m['判定']}] {m['path']}\n  ⇒ 保留: {m['strong']}  相似度={m['sim']} 偏移={m['off']} 时长={m['dur']}\n\n")
        lib_of = '国产mac' if '/国产mac/' in members[0]['path'] else 'mp42'
        used = set()
        for m in members:
            src = Path(m['path'])
            if not src.exists():
                errors.append((m['path'], '文件不存在'))
                continue
            lib = '国产mac' if '/国产mac/' in m['path'] else 'mp42'
            (cdir / lib).mkdir(parents=True, exist_ok=True) if APPLY else None
            dst = cdir / lib / src.name
            stem, ext = src.stem, src.suffix
            k = 2
            while str(dst) in used or (APPLY and dst.exists()):
                dst = cdir / lib / f'{stem}({k}){ext}'
                k += 1
            used.add(str(dst))
            if APPLY:
                try:
                    shutil.move(str(src), str(dst))
                except OSError as e:
                    errors.append((m['path'], str(e)))
                    continue
            manifest.append({'orig': m['path'], 'moved': str(dst), 'vid': m['vid'],
                             'cluster': cl, '判定': m['判定'], 'bytes': src.stat().st_size if src.exists() else 0})
            moved.append(m)

    print(f'移动 {len(manifest)} 个，错误 {len(errors)} 个')
    for p, e in errors[:10]:
        print('  [err]', p, e)
    if not APPLY:
        print('（dry-run 结束，加 --apply 执行）')
        return 0
    if errors:
        print('存在错误，中止 DB 阶段（文件已移动的部分见 manifest）')
    json.dump({'created': datetime.now().isoformat(timespec='seconds'),
               'hold': str(HOLD), 'items': manifest},
              open(WORK / 'dupes_hold_manifest_20261220.json', 'w', encoding='utf-8'),
              ensure_ascii=False, indent=1)

    # ---- DB 阶段 ----
    ok_ids = [m['vid'] for m in manifest]
    if errors or not ok_ids:
        print('跳过 DB 删除（有错误或无可删项）')
        return 1
    # 行级备份（不含 thumbnail_data 大字段）
    backup = []
    for vid in ok_ids:
        r = con.execute('SELECT * FROM videos WHERE id=?', (vid,)).fetchone()
        if r:
            backup.append({k: (None if k == 'thumbnail_data' else r[k]) for k in r.keys()})
    json.dump(backup, open(WORK / 'db_del_backup_20261220.json', 'w', encoding='utf-8'),
              ensure_ascii=False, default=str)
    print(f'DB 行级备份 {len(backup)} 行 → db_del_backup_20261220.json')

    cur = con.cursor()
    q = ','.join('?' * len(ok_ids))
    n1 = cur.execute(f'DELETE FROM video_actors WHERE video_id IN ({q})', ok_ids).rowcount
    n2 = cur.execute(f'DELETE FROM javdb_info WHERE video_id IN ({q})', ok_ids).rowcount
    n3 = cur.execute(f'DELETE FROM videos WHERE id IN ({q})', ok_ids).rowcount
    con.commit()
    print(f'DB 删除：videos {n3} 行，video_actors {n1} 行，javdb_info {n2} 行（已提交）')
    return 0


if __name__ == '__main__':
    sys.exit(main())
