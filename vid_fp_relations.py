#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""vid-fp 关系整理：解析 vid-fp 扫描 JSON，结合 DB 元数据分类「重复/片段/合集/部分重叠」。

输入（vid_fp_work/）:
  results.json   NAS 上 vid-fp 的扫描产物（nas_get 取回）
  metadata.csv   vid_fp_prepare.py 的 DB 元数据
输出（vid_fp_work/）:
  relations.csv         对级关系明细
  relations_report.md   按组展示的可读报告

用法: python3 vid_fp_relations.py [results.json] [--min-seg 0.85]
"""
import csv
import json
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parent
WORK = REPO / 'vid_fp_work'
NFC = unicodedata.normalize


def norm(p):
    return NFC('NFC', p)


def fmt_hms(sec):
    sec = int(round(sec))
    return f'{sec//3600}:{sec%3600//60:02d}:{sec%60:02d}'


def load_metadata():
    meta = {}
    with open(WORK / 'metadata.csv', encoding='utf-8') as f:
        for m in csv.DictReader(f):
            meta[norm(m['nas_path'])] = m
    return meta


def load_pairs(results_path):
    """从 JSON 展开 (a, b) 对级记录。matched_* 以 a 的时间轴为准。"""
    d = json.load(open(results_path, encoding='utf-8'))
    pair_map = {}
    group_of = {}
    durations = {}
    gid = 0
    for grp in d.get('results', []):
        gid += 1
        for f in grp.get('files', []):
            p = norm(f['full_path'])
            group_of[p] = gid
            durations[p] = f.get('length_seconds') or 0
            for m in f.get('matches', []):
                q = norm(m['full_path'])
                key = tuple(sorted((p, q)))
                rec = pair_map.setdefault(key, {})
                side = 'a' if p < q else 'b'
                rec[side] = {
                    'matched_seconds': m.get('matched_seconds') or 0,
                    'from': m.get('matched_from_seconds') or 0,
                    'to': m.get('matched_to_seconds') or 0,
                    'identical': bool(m.get('identical')),
                }
    return pair_map, group_of, durations, d.get('summary', {})


def classify(dur_a, dur_b, ma, mb, min_seg=0.85):
    ra = ma / dur_a if dur_a else 0
    rb = mb / dur_b if dur_b else 0
    if ra >= 0.90 and rb >= 0.90:
        return '重复'
    if min(ra, rb) >= min_seg:
        return '片段'
    return '部分重叠'


def main():
    args = sys.argv[1:]
    results_path = WORK / 'results.json'
    min_seg = 0.85
    it = iter(args)
    for a in it:
        if a.startswith('--min-seg'):
            min_seg = float(next(it))
        else:
            results_path = Path(a)

    meta = load_metadata()
    pair_map, group_of, durations, summary = load_pairs(results_path)

    def dur_of(p):
        if p in durations and durations[p]:
            return durations[p]
        m = meta.get(p)
        try:
            return float(m['duration_s']) if m and m['duration_s'] else 0
        except (ValueError, TypeError):
            return 0

    def short(p):
        m = meta.get(p)
        if m:
            return f"{m['lib']}/{m['file_name']}"
        return p.split('/')[-1]

    def code_of(p):
        m = meta.get(p)
        return (m['javdb_code'] if m else '') or ''

    def actors_of(p):
        m = meta.get(p)
        return (m['actors'] if m else '') or ''

    def lib_of(p):
        m = meta.get(p)
        return m['lib'] if m else '?'

    def md5_of(p):
        m = meta.get(p)
        return (m['md5_hash'] if m else '') or ''

    # ---- 对级分类 + 输出 CSV ----
    rows = []
    rel_count = defaultdict(int)
    for (a, b), sides in sorted(pair_map.items()):
        # 两侧各自记自己时间轴上的 matched；单侧时用对方秒数兜底（匹配素材秒数是对称的）
        sa = sides.get('a', sides.get('b'))
        sb = sides.get('b', sides.get('a'))
        ma = sa['matched_seconds']
        mb = sb['matched_seconds']
        da, db = dur_of(a), dur_of(b)
        rel = classify(da, db, ma, mb, min_seg)
        rel_count[rel] += 1
        ident = bool(sa.get('identical')) and bool(sb.get('identical'))
        rows.append({
            'group_id': group_of.get(a, ''),
            'relation': rel,
            'identical': ident,
            'path_a': a, 'path_b': b,
            'lib_a': lib_of(a), 'lib_b': lib_of(b),
            'code_a': code_of(a), 'code_b': code_of(b),
            'dur_a': round(da, 1), 'dur_b': round(db, 1),
            'matched_a_sec': round(ma, 1),
            'matched_a_range': f"{fmt_hms(sa.get('from', 0))}-{fmt_hms(sa.get('to', 0))}",
            'matched_b_sec': round(mb, 1),
            'matched_b_range': f"{fmt_hms(sb.get('from', 0))}-{fmt_hms(sb.get('to', 0))}",
            'ratio_a': round(ma / da, 3) if da else 0,
            'ratio_b': round(mb / db, 3) if db else 0,
            'md5_equal': 'Y' if md5_of(a) and md5_of(a) == md5_of(b) else '',
            'actors_a': actors_of(a), 'actors_b': actors_of(b),
        })

    cols = ['group_id', 'relation', 'identical', 'path_a', 'path_b', 'lib_a', 'lib_b',
            'code_a', 'code_b', 'dur_a', 'dur_b', 'matched_a_sec', 'matched_a_range',
            'matched_b_sec', 'matched_b_range', 'ratio_a', 'ratio_b', 'md5_equal',
            'actors_a', 'actors_b']
    with open(WORK / 'relations.csv', 'w', encoding='utf-8', newline='') as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)

    # ---- 组级报告 ----
    members = defaultdict(list)
    for p, g in group_of.items():
        members[g].append(p)

    # 每文件的包含证据：contains[p] = [(q, b_range)] p 包含 q；inside[p] = [(q, p_range)] p 被包含于 q
    contains = defaultdict(list)
    inside = defaultdict(list)
    for r in rows:
        a, b = r['path_a'], r['path_b']
        if r['relation'] == '重复':
            continue
        if r['ratio_a'] >= min_seg and r['ratio_b'] < min_seg:  # a ⊂ b
            inside[a].append((b, r['matched_b_range']))
            contains[b].append((a, r['matched_b_range']))
        elif r['ratio_b'] >= min_seg and r['ratio_a'] < min_seg:  # b ⊂ a
            inside[b].append((a, r['matched_a_range']))
            contains[a].append((b, r['matched_a_range']))

    def role_of(p):
        n_in = len(inside[p])
        n_cont = len(contains[p])
        if n_cont >= 2:
            return f'合集(含{n_cont}段)'
        if n_cont == 1 and n_in == 0:
            return '容器?'
        if n_in >= 1 and n_cont == 0:
            return '片段'
        if n_in >= 1 and n_cont >= 1:
            return '中间层'
        return ''

    lines = []
    ap = lines.append
    ap('# vid-fp 视频关系检查报告（DXP4800）')
    ap('')
    ap(f'- 扫描文件: 17,200（范围 = folders 表 is_active 的 DXP4800 三库：JAV / usr / 国产_NAS1）')
    s = summary
    ap(f"- 匹配组: {s.get('total_groups', '?')}，命中文件: {s.get('total_files_matched', '?')}，"
       f"耗时 {s.get('time_elapsed_seconds', 0)/3600:.1f}h")
    ap(f'- 对级关系: ' + '，'.join(f'{k} {v}' for k, v in sorted(rel_count.items())))
    ap('- 跨库重复拷贝（usr↔JAV 同番号）是刻意保留的合法状态，仅列出。')
    ap('- 时间区间来自关键帧指纹（采样间隔 10s），边界为近似值。')
    ap('')
    ap('---')
    for g in sorted(members):
        ps = sorted(members[g])
        roles = {p: role_of(p) for p in ps}
        ap(f'## 组 {g}（{len(ps)} 文件）')
        ap('')
        ap('| 角色 | 库 | 番号 | 时长 | 文件 | 演员 | md5同 |')
        ap('|---|---|---|---|---|---|---|')
        for p in ps:
            m = meta.get(p, {})
            ap(f"| {roles[p] or '-'} | {lib_of(p)} | {code_of(p)} | {fmt_hms(dur_of(p))} "
               f"| {short(p)} | {actors_of(p)[:40]} | {'Y' if any(md5_of(p)==md5_of(q) for q in ps if q!=p) else ''} |")
        ap('')
        ap('**关系明细:**')
        ap('')
        for r in rows:
            if r['path_a'] in members[g] and r['path_b'] in members[g]:
                tag = '＝' if r['relation'] == '重复' else ('⊂' if r['relation'] == '片段' else '∼')
                ap(f"- `{short(r['path_a'])}` {tag} `{short(r['path_b'])}`  "
                   f"[A侧 {r['matched_a_range']} ({r['ratio_a']*100:.0f}%) | "
                   f"B侧 {r['matched_b_range']} ({r['ratio_b']*100:.0f}%)]"
                   + ('  (md5相同)' if r['md5_equal'] else ''))
        ap('')

    # 无关系文件统计
    n_meta = len(meta)
    n_in_rel = len({r['path_a'] for r in rows} | {r['path_b'] for r in rows})
    ap('---')
    ap('')
    ap(f'## 附注')
    ap('')
    ap(f'- metadata 共 {n_meta} 行，出现在关系中的文件 {n_in_rel} 个，其余无任何 ≥10% 匹配。')
    ap('- NAS 侧存在性过滤缺失行见 missing.txt（DB 幽灵行，多为无扩展名目录型路径）。')

    (WORK / 'relations_report.md').write_text('\n'.join(lines), encoding='utf-8')
    print(f"对级 {len(rows)} 条: " + '，'.join(f'{k} {v}' for k, v in sorted(rel_count.items())))
    print(f"组 {len(members)} 个; 报告/CSV 已写入 {WORK}")


if __name__ == '__main__':
    main()
