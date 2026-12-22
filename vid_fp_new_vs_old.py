#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统计 2026-06-01 之后入库的本地视频（国产mac + mp42）中，
与老视频（6月1日前入库）重复/高度相似/片段已被覆盖的数量与清单。

数据源：VDF 两轮扫描 JSON（vid_fp_work/vdf_mac_results*.json）的组共现关系。
入库时间代理 = 文件 birth time（stat %B）。
输出：vid_fp_work/new_vs_old_summary.md + new_vs_old_list.csv
"""
import csv
import json
import os
import subprocess
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent
WORK = REPO / 'vid_fp_work'
DIRS = ['~/影视/国产mac', '~/Downloads/mp42']
CUTOFF = datetime(2026, 6, 1).timestamp()

VID_EXT = {'.mp4', '.mkv', '.avi', '.wmv', '.mov', '.ts', '.flv', '.webm', '.m4v', '.rmvb'}


def birth_map():
    """目录下全部视频文件的 birth time。"""
    out = {}
    for d in DIRS:
        r = subprocess.run(['find', d, '-type', 'f', '-print0'], capture_output=True, text=False)
        for raw in r.stdout.split(b'\0'):
            if not raw:
                continue
            p = raw.decode('utf-8', 'surrogateescape')
            if os.path.splitext(p)[1].lower() not in VID_EXT:
                continue
            try:
                st = os.stat(p)
                out[p] = st.st_birthtime if hasattr(st, 'st_birthtime') else st.st_mtime
            except OSError:
                pass
    return out


def load_pairs():
    """两轮 JSON 的组共现 → 每个文件的相关文件集合（带最强相似度/flags/偏移/时长）。"""
    info = {}
    rel = defaultdict(dict)  # p -> {q: evidence}
    for f in ['vdf_mac_results.json', 'vdf_mac_results_ai.json']:
        path = WORK / f
        if not path.exists():
            continue
        d = json.load(open(path, encoding='utf-8'))
        for g in d:
            items = g.get('Items', [])
            for it in items:
                p = it['Path']
                cur = {'dur': it.get('Duration') or '', 'flag': it.get('Flags') or '',
                       'off': it.get('PartialClipOffset') or '', 'sim': it.get('Similarity') or 0,
                       'date': it.get('DateCreated') or ''}
                if p not in info or (cur['sim'] or 0) >= info[p].get('sim', 0):
                    info[p] = cur
            for i in range(len(items)):
                for j in range(len(items)):
                    if i == j:
                        continue
                    a, b = items[i], items[j]
                    ev = {'sim': b.get('Similarity') or 0, 'flag': b.get('Flags') or '',
                          'off': b.get('PartialClipOffset') or '', 'dur': b.get('Duration') or ''}
                    old = rel[a['Path']].get(b['Path'])
                    if old is None or ev['sim'] > old['sim']:
                        rel[a['Path']][b['Path']] = ev
    return info, rel


def dur_s(d):
    try:
        h, m, s = d.split(':')
        return int(h) * 3600 + int(m) * 60 + float(s)
    except Exception:
        return 0


def main():
    bm = birth_map()
    info, rel = load_pairs()
    new_files = {p: t for p, t in bm.items() if t >= CUTOFF}
    old_files = {p for p, t in bm.items() if t < CUTOFF}
    print(f'库内视频总数 {len(bm)}；6-01 后入库 {len(new_files)}，之前 {len(old_files)}')

    rows = []
    cat_cnt = defaultdict(int)
    for p, t in sorted(new_files.items(), key=lambda x: x[1]):
        evs = []
        for q, ev in rel.get(p, {}).items():
            if q in old_files:
                evs.append((q, ev))
        dt = datetime.fromtimestamp(t).strftime('%Y-%m-%d')
        if not evs:
            cat = '新内容'
        else:
            best_q, best_ev = max(evs, key=lambda x: x[1]['sim'])
            p_dur = dur_s(info.get(p, {}).get('dur', ''))
            # 重复：≥96 且时长接近；高度相似：90–96；全覆盖：片段标记/多老片拼合覆盖
            if best_ev['sim'] >= 96 and p_dur and abs(p_dur - dur_s(best_ev['dur'])) <= max(p_dur, dur_s(best_ev['dur'])) * 0.05:
                cat = '重复'
            elif best_ev['sim'] >= 90:
                cat = '高度相似'
            else:
                cov_old = sum(dur_s(e['dur']) for _, e in evs)
                partial = any('Partial' in e['flag'] for _, e in evs)
                if (partial and p_dur and cov_old >= p_dur * 0.8) or (p_dur and cov_old >= p_dur * 0.9):
                    cat = '片段已覆盖'
                else:
                    cat = '部分重叠(老视频)'
        cat_cnt[cat] += 1
        rows.append({'入库日期': dt, '判定': cat, '库': '国产mac' if '/国产mac/' in p else 'mp42',
                     '时长': info.get(p, {}).get('dur', ''), '路径': p,
                     '关联老视频数': len(evs),
                     '最强老视频': best_q if evs else '',
                     '相似度': round(best_ev['sim'], 1) if evs else '',
                     '片段偏移': best_ev['off'] if evs else '',
                     'Flags': best_ev['flag'] if evs else ''})

    cols = ['入库日期', '判定', '库', '时长', '路径', '关联老视频数', '最强老视频', '相似度', '片段偏移', 'Flags']
    with open(WORK / 'new_vs_old_list.csv', 'w', encoding='utf-8', newline='') as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)

    lines = ['# 6-01 后入库 vs 之前视频 关系列表', '',
             f'- 库：国产mac + mp42，共 {len(bm)} 个视频；6-01 后入库 {len(new_files)} 个',
             '']
    for cat in ['重复', '高度相似', '片段已覆盖', '部分重叠(老视频)', '新内容']:
        sub = [r for r in rows if r['判定'] == cat]
        if not sub:
            continue
        lines.append(f'## {cat}：{len(sub)} 个')
        lines.append('')
        lines.append('| 入库日期 | 库 | 时长 | 相似度 | 偏移 | 文件 | 关联老视频数 |')
        lines.append('|---|---|---|---|---|---|---|')
        for r in sub:
            lines.append(f"| {r['入库日期']} | {r['库']} | {r['时长']} | {r['相似度']} | {r['片段偏移']} "
                         f"| {r['路径'].rsplit('/',1)[-1]} | {r['关联老视频数']} |")
        lines.append('')
    (WORK / 'new_vs_old_summary.md').write_text('\n'.join(lines), encoding='utf-8')

    print('判定分布:', dict(cat_cnt))
    print(f"清单: {WORK/'new_vs_old_list.csv'} / new_vs_old_summary.md")


if __name__ == '__main__':
    sys.exit(main())
