#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全库打星条目之间的重复统计。

范围：videos.stars 有星（1-5）的全部条目。
判定三层：
  A 同番号（javdb_code 相同且所在文件夹不同；同文件夹=合法分集，排除）
  B 同 MD5（md5_hash 相同，字节级拷贝）
  C 感知重复（仅本地 国产mac+mp42，用 VDF 两轮扫描的组共现；能抓换名/重编码/剪辑）
输出：vid_fp_work/rated_dupes_summary.md + rated_dupes.csv
"""
import csv
import json
import sqlite3
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parent
WORK = REPO / 'vid_fp_work'
DB = REPO / 'media_library.db'


def parent(p):
    return p.rsplit('/', 1)[0]


def main():
    con = sqlite3.connect(f'file:{DB}?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    rated = con.execute(
        """SELECT id, file_path, file_name, stars, duration, md5_hash, title
           FROM videos
           WHERE stars IS NOT NULL AND stars NOT IN ('', '0')"""
    ).fetchall()
    by_id = {r['id']: r for r in rated}
    print(f'全库打星条目: {len(rated)}')

    def lib_of(p):
        for tag, pref in [('国产mac', '~/影视/国产mac'), ('mp42', '~/Downloads/mp42'),
                          ('JAV(DXP)', '/volume1/Video/JAV'), ('usr(DXP)', '/volume1/Video/usr'),
                          ('国产(DXP)', '/volume1/Video/国产'), ('Video-本地mac', '~/影视/AV'),
                          ('BLACK', '/Volumes/BLACK'), ('SLIM_3T', '/Volumes/SLIM_3T'), ('DX4600', '/Volumes/')]:
            if p.startswith(pref):
                return tag
        return p.split('/')[1] if p.startswith('/') else '其他'

    # ---- A 同番号（跨文件夹） ----
    code_rows = defaultdict(list)
    for r in con.execute(
        """SELECT v.id, v.file_path, v.stars, ji.javdb_code
           FROM videos v JOIN javdb_info ji ON ji.video_id = v.id
           WHERE v.stars IS NOT NULL AND v.stars NOT IN ('', '0') AND ji.javdb_code != ''"""
    ):
        code_rows[r['javdb_code']].append(r)
    dupe_code = {c: rs for c, rs in code_rows.items() if len({parent(x['file_path']) for x in rs}) >= 2}
    a_items = {r['id'] for rs in dupe_code.values() for r in rs}
    print(f'A 同番号跨文件夹: {len(dupe_code)} 个番号，涉及 {len(a_items)} 个打星条目')

    # ---- B 同 MD5 ----
    md5_rows = defaultdict(list)
    for r in rated:
        if r['md5_hash']:
            md5_rows[r['md5_hash']].append(r)
    dupe_md5 = {m: rs for m, rs in md5_rows.items()
                if len(rs) >= 2 and len({parent(x['file_path']) for x in rs}) >= 1 and len(rs) >= 2}
    b_items = {r['id'] for rs in dupe_md5.values() for r in rs}
    # 排除只有同文件夹多份的（同文件夹多拷贝罕见；保留）
    print(f'B 同MD5: {len(dupe_md5)} 组，涉及 {len(b_items)} 个打星条目')

    # ---- C 感知重复（本地两库，VDF 组共现且双方都打星） ----
    vdf_ids = set()
    pair_rows = []
    for f in ['vdf_mac_results.json', 'vdf_mac_results_ai.json']:
        p = WORK / f
        if not p.exists():
            continue
        for g in json.load(open(p, encoding='utf-8')):
            ps = [it['Path'] for it in g.get('Items', [])]
            for i in range(len(ps)):
                for j in range(i + 1, len(ps)):
                    pair_rows.append((ps[i], ps[j]))
    id_by_path = {r['file_path']: r['id'] for r in rated}
    c_pairs = []
    for a, b in pair_rows:
        ia, ib = id_by_path.get(a), id_by_path.get(b)
        if ia and ib:
            c_pairs.append((ia, ib))
            vdf_ids |= {ia, ib}
    c_items = set(vdf_ids)
    # C 中排除已被 A/B 覆盖的增量
    c_new = c_items - a_items - b_items
    print(f'C 感知重复(本地): {len(c_pairs)} 对，涉及 {len(c_items)} 个打星条目（A/B 外增量 {len(c_new)}）')

    # ---- 汇总与清单 ----
    union = a_items | b_items | c_items
    # 每个条目的重复原因与伙伴
    partners = defaultdict(set)
    reason = defaultdict(set)
    for c, rs in dupe_code.items():
        ids = [r['id'] for r in rs]
        for i in ids:
            partners[i] |= {x for x in ids if x != i}
            reason[i].add('同番号')
    for m, rs in dupe_md5.items():
        ids = [r['id'] for r in rs]
        for i in ids:
            partners[i] |= {x for x in ids if x != i}
            reason[i].add('同MD5')
    for ia, ib in c_pairs:
        partners[ia] |= {ib}
        partners[ib] |= {ia}
        reason[ia].add('感知')
        reason[ib].add('感知')

    def loc_pair(p1, p2):
        l1, l2 = parent(p1), parent(p2)
        return '同库' if l1 == l2 else '跨库'

    rows = []
    for i in sorted(union):
        r = by_id[i]
        pals = sorted(partners[i])
        rows.append({
            'stars': r['stars'], 'title': (r['title'] or '').replace('\n', ' ')[:60],
            'duration': r['duration'] or '', 'path': r['file_path'], 'lib': lib_of(r['file_path']),
            '原因': '+'.join(sorted(reason[i])), '重复伙伴数': len(pals),
            '伙伴路径示例': by_id[pals[0]]['file_path'] if pals else '',
            '新老关系': '、'.join(sorted({loc_pair(r['file_path'], by_id[q]['file_path']) for q in pals})) if pals else '',
        })
    cols = ['stars', 'title', 'duration', 'path', 'lib', '原因', '重复伙伴数', '伙伴路径示例', '新老关系']
    with open(WORK / 'rated_dupes.csv', 'w', encoding='utf-8', newline='') as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)

    # 统计输出
    n_cross = sum(1 for r in rows if r['新老关系'] == '跨库')
    n_same = sum(1 for r in rows if r['新老关系'] == '同库')
    n_mixed = len(rows) - n_cross - n_same
    print(f'\n合计: {len(union)} 个打星条目至少有一个打星重复伙伴 '
          f'（占打星总量 {len(rated)} 的 {len(union)/len(rated)*100:.1f}%）')
    print(f'  其中重复伙伴全在同库: {n_same}，全在跨库: {n_cross}，混合: {n_mixed}')
    by_r = defaultdict(int)
    for r in rows:
        by_r[r['原因']] += 1
    print('  原因组合:', dict(sorted(by_r.items(), key=lambda x: -x[1])))
    print(f'清单: {WORK}/rated_dupes.csv')


if __name__ == '__main__':
    main()
