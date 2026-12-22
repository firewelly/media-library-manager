#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VDF（Video Duplicate Finder）多轮结果合并与关系整理。

把一轮或多轮 vdf-cli 的 JSON 结果（组=GroupId+Items）按「同簇共现」并集聚类，
输出统一簇报告：谁是谁的子集、合集容器、共享素材的不同组合剪辑。

用法: python3 vid_fp_vdf_relations.py a.json [b.json ...] [--prefix-label 轮次名=文件名 ...]
输出: vid_fp_work/vdf_relations_report.md + vdf_relations.csv
"""
import csv
import json
import sys
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parent
WORK = REPO / 'vid_fp_work'


def load_groups(path, label):
    d = json.load(open(path, encoding='utf-8'))
    groups = []
    for g in d:
        members = {}
        for it in g.get('Items', []):
            members[it['Path']] = {
                'similarity': it.get('Similarity'),
                'flags': it.get('Flags') or '',
                'partial_offset': it.get('PartialClipOffset') or '',
                'duration': it.get('Duration') or '',
                'size': it.get('SizeLong') or 0,
                'is_best_duration': it.get('IsBestDuration'),
                'is_best_size': it.get('IsBestSize'),
            }
        if len(members) >= 2:
            groups.append({'label': label, 'members': members})
    return groups


def dur_s(dur):
    try:
        h, m, s = dur.split(':')
        return int(h) * 3600 + int(m) * 60 + float(s)
    except Exception:
        return 0.0


def main():
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    files = args or [str(WORK / 'vdf_mac_results.json')]
    rounds = [(Path(f).stem, Path(f)) for f in files]

    # 路径 → 元信息（取各轮并集，最后看到的为准）
    info = {}
    # 并查集
    parent = {}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    all_members = []  # (group_label, members_dict)
    for label, f in rounds:
        for g in load_groups(f, label):
            for p, m in g['members'].items():
                info[p] = m | {'path': p}
                if p not in parent:
                    parent[p] = p
            ps = list(g['members'])
            for q in ps[1:]:
                union(ps[0], q)
            all_members.append((label, g['members']))

    clusters = defaultdict(list)
    for p in parent:
        clusters[find(p)].append(p)

    def lib_of(p):
        return '国产mac' if p.startswith('~/影视/国产mac') else 'mp42'

    def short(p):
        return p.rsplit('/', 1)[-1]

    rows = []
    lines = ['# VDF 视频关系报告（国产mac + mp42）', '']
    n_rounds = ' + '.join(l for l, _ in rounds)
    lines += [f'- 输入轮次: {n_rounds}', f'- 统一簇数: {len(clusters)}（按同簇共现并集）', '']

    order = sorted(clusters.values(), key=lambda c: -(sum(dur_s(info[p]['duration']) for p in c)))
    for idx, members in enumerate(order, 1):
        members = sorted(members, key=lambda p: -dur_s(info[p]['duration']))
        total_s = sum(dur_s(info[p]['duration']) for p in members)
        cross = len({lib_of(p) for p in members}) > 1
        tag = '跨库' if cross else ''
        # 簇内关系类型判断
        has_partial = any('Partial' in info[p]['flags'] for p in members)
        durs = [dur_s(info[p]['duration']) for p in members]
        similar_all = durs and max(durs) - min(durs) < max(durs) * 0.05
        if len(members) >= 4 or (not similar_all and len(members) >= 3):
            ctype = '素材组合/合集簇'
        elif has_partial:
            ctype = '含片段'
        else:
            ctype = '重复组'
        lines.append(f'## 簇 {idx} · {ctype} · {len(members)} 个文件 · 合计 {int(total_s//60)} 分钟 {tag}')
        lines.append('')
        lines.append('| 时长 | 相似度 | Flags | 片段偏移 | 库 | 文件 |')
        lines.append('|---|---|---|---|---|---|')
        for p in members:
            m = info[p]
            lines.append(f"| {m['duration']} | {m['similarity'] and round(m['similarity'],1)} "
                         f"| {m['flags']} | {m['partial_offset']} | {lib_of(p)} | {short(p)} |")
            rows.append({
                'cluster': idx, 'type': ctype, 'duration': m['duration'],
                'similarity': m['similarity'], 'flags': m['flags'],
                'partial_offset': m['partial_offset'], 'lib': lib_of(p), 'path': p,
            })
        lines.append('')

    with open(WORK / 'vdf_relations.csv', 'w', encoding='utf-8', newline='') as f:
        w = csv.DictWriter(f, fieldnames=['cluster', 'type', 'duration', 'similarity',
                                          'flags', 'partial_offset', 'lib', 'path'])
        w.writeheader()
        w.writerows(rows)
    (WORK / 'vdf_relations_report.md').write_text('\n'.join(lines), encoding='utf-8')

    n_type = defaultdict(int)
    for r in rows:
        n_type[r['type']] += 1
    print(f"输入 {len(files)} 轮 → 统一簇 {len(clusters)} 个，成员 {len(rows)} 条")
    print('类型分布:', dict(n_type))
    print(f"报告: {WORK/'vdf_relations_report.md'}")


if __name__ == '__main__':
    main()
