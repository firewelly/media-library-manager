#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
演员缺失作品桌面清单生成
========================
输入: compare_actor_missing.py 生成的缺失CSV + javdb_actor_all.py 的爬取CSV
输出: 桌面上的 Markdown 清单（每部附 JavDB 链接 + 磁力链接，含磁链优选）

磁链优选: 统一走 magnet_pref.py（字幕(UC>C) > 破解(LTX>U>有码) > 1080p/4K > 体积）。
用法:
    python3 build_actor_missing_desktop.py missing_彩月七緒_xxx.csv ../results/javdb_彩月七緒_solo.csv
"""

import os
import csv
import sys
import argparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from magnet_pref import pick_best_from_links, magnet_hash


def load_missing(csv_path):
    with open(csv_path, 'r', newline='', encoding='utf-8-sig') as f:
        return list(csv.DictReader(f))


def load_magnets(crawl_csv):
    """code -> {'primary': magnet, 'all': [magnets]}"""
    out = {}
    with open(crawl_csv, 'r', newline='', encoding='utf-8') as f:
        for row in csv.DictReader(f):
            code = (row.get('video_id') or '').strip().upper()
            if not code:
                continue
            all_m = [m.strip() for m in (row.get('all_magnet_links') or '').split(';') if m.strip()]
            primary = (row.get('magnet_link') or '').strip()
            if all_m and not primary:
                primary = all_m[0]
            out[code] = {'primary': primary, 'all': all_m}
    return out


def pick_magnet(entry):
    """按 magnet_pref 规则链挑选（中文字幕 > LTX破解 > 其他破解 > 有码 > 清晰度 > 体积）"""
    if not entry:
        return '', 0
    all_m = [m for m in (entry['all'] or []) if m] or ([entry['primary']] if entry['primary'] else [])
    if not all_m:
        return '', 0
    best = pick_best_from_links(all_m)
    return (best or all_m[0]), len(all_m)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('missing_csv')
    ap.add_argument('crawl_csv')
    ap.add_argument('--actor', default='', help='演员显示名')
    ap.add_argument('--out', default='', help='输出文件路径（默认桌面 彩月七緒_缺失单体作品.md）')
    args = ap.parse_args()

    actor = args.actor or '彩月七緒'
    missing = load_missing(args.missing_csv)
    magnets = load_magnets(args.crawl_csv)

    rows = []
    for m in missing:
        code = (m.get('code') or '').strip().upper()
        entry = magnets.get(code)
        mag, n_all = pick_magnet(entry)
        rows.append({
            'code': code,
            'date': (m.get('release_date') or '').strip(),
            'rating': (m.get('rating') or '').strip(),
            'n_magnets': n_all,
            'magnet': mag,
            'magnet_hash': magnet_hash(mag),
            'title': (m.get('title') or '').strip(),
            'url': (m.get('detail_url') or '').strip(),
        })

    # 按发行日期倒序，空的排最后
    rows.sort(key=lambda r: r['date'] or '', reverse=True)

    out_path = args.out or os.path.expanduser(f'~/Desktop/{actor}_缺失单体作品.md')
    with open(out_path, 'w', encoding='utf-8') as f:
        f.write(f'# {actor} 缺失单体作品（有磁力链接，本地未入库）\n\n')
        f.write(f'- 生成时间: {__import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M")}\n')
        f.write(f'- 缺失作品: **{len(rows)}** 部（均为单体作品且有磁力）\n')
        f.write(f'- 磁链优选: 字幕(UC>C) > 破解(LTX>U>有码) > 1080p/4K > 体积(5-10GB, VR放宽)，兜底 JavDB 首位\n\n')
        f.write('| # | 番号 | 日期 | 评分 | 磁力数 | 标题 | 磁力链接 |\n')
        f.write('|---|------|------|------|--------|------|----------|\n')
        for i, r in enumerate(rows, 1):
            t = r['title'].replace('|', '/')[:70]
            mag_short = r['magnet_hash']
            f.write(f"| {i} | {r['code']} | {r['date']} | {r['rating']} | {r['n_magnets']} | {t} | `{mag_short}` |\n")
        f.write('\n## 磁力完整链接\n\n')
        for r in rows:
            if r['magnet']:
                f.write(f"### {r['code']} {r['title'][:60]}\n\n")
                f.write(f"- 页面: {r['url']}\n")
                f.write(f"- 磁力({r['n_magnets']}个取最优): {r['magnet']}\n\n")

    print(f'输出: {out_path}  共 {len(rows)} 部缺失')


if __name__ == '__main__':
    main()
