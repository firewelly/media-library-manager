#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核对 GLOWY2T 丢失清单：按番号+字幕/无码/清晰度判断是否真的缺，生成重下磁链清单。"""
import collections
import json
import os
import re
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from magnet_pref import pick_best_from_links

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'media_library.db')
OUT_DIR = os.path.join(os.path.dirname(DB), 'results')
VEXT = ('.mp4', '.avi', '.mkv', '.wmv', '.ts', '.mov', '.m4v', '.mpg', '.mpeg')


def norm_code(code):
    code = (code or '').upper().replace('_', '-').strip()
    return re.sub(r'-(?:UC|U|C|BD)$', '', code)


def code_from_name(name):
    m = re.search(r'([A-Z]{2,6})[-_]?(\d{2,5})(?:[-_](?:UC|U|C|BD))?\b', name.upper())
    return norm_code(m.group(1) + '-' + m.group(2)) if m else ''


def attrs(name, res):
    up = name.upper()
    subs = 1 if re.search(r'[-_.]UC\b|[-_.]C\b|中文字幕|中字|字幕', name, re.I) else 0
    unc = 1 if re.search(r'[-_.]U(?:C)?\b|無碼|无码|UNCENSORED', up) else 0
    m = re.match(r'(\d+)x(\d+)', res or '')
    px = int(m.group(1)) * int(m.group(2)) if m else 0
    return (subs, unc, px)


def main():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    lost = c.execute("""
        SELECT v.id, v.file_path, v.file_name, v.file_size, v.resolution,
               j.javdb_code, j.magnet_links
          FROM videos v LEFT JOIN javdb_info j ON j.video_id=v.id
         WHERE v.file_path LIKE '/Volumes/BUF_2T/%'
    """).fetchall()
    others = c.execute("""
        SELECT v.id, v.file_path, v.file_name, v.file_size, v.resolution,
               j.javdb_code
          FROM videos v LEFT JOIN javdb_info j ON j.video_id=v.id
         WHERE v.file_path NOT LIKE '/Volumes/BUF_2T/%'
    """).fetchall()

    by_code = collections.defaultdict(list)
    for r in others:
        code = norm_code(r['javdb_code']) or code_from_name(r['file_name'])
        if code:
            by_code[code].append(r)

    covered, missing = [], []
    for r in lost:
        code = norm_code(r['javdb_code']) or code_from_name(r['file_name'])
        la = attrs(r['file_name'], r['resolution'])
        hits = []
        for h in by_code.get(code, []):
            if not os.path.isfile(h['file_path']):
                continue
            ha = attrs(h['file_name'], h['resolution'])
            if ha[0] >= la[0] and ha[1] >= la[1] and (not la[2] or not ha[2] or ha[2] >= la[2]):
                hits.append(h)
        item = {
            'lost_path': r['file_path'],
            'file_name': r['file_name'],
            'size': r['file_size'] or 0,
            'code': code,
            'magnet': pick_best_from_links(json.loads(r['magnet_links'])) if r['magnet_links'] else None,
        }
        if hits:
            hits.sort(key=lambda h: (-attrs(h['file_name'], h['resolution'])[0],
                                     -attrs(h['file_name'], h['resolution'])[1],
                                     attrs(h['file_name'], h['resolution'])[2]))
            item['covered_by'] = hits[0]['file_path']
            covered.append(item)
        else:
            missing.append(item)

    # 同番号只下一次（保留体积最大的记录作为参考）
    uniq = {}
    for it in missing:
        if it['code'] and (it['code'] not in uniq or it['size'] > uniq[it['code']]['size']):
            uniq[it['code']] = it
    missing_uniq = sorted(uniq.values(), key=lambda x: x['code'])

    os.makedirs(OUT_DIR, exist_ok=True)
    manifest = os.path.join(OUT_DIR, 'glowy2t_redownload_manifest.json')
    with open(manifest, 'w', encoding='utf-8') as f:
        json.dump({'covered': covered, 'missing': missing_uniq}, f,
                  ensure_ascii=False, indent=1)
    magfile = os.path.join(OUT_DIR, 'glowy2t_redownload_magnets.txt')
    with open(magfile, 'w', encoding='utf-8') as f:
        for it in missing_uniq:
            if it['magnet']:
                f.write(f"# {it['code']} {it['file_name']} {it['size']/1e9:.2f}GB\n{it['magnet']}\n")

    total = sum(it['size'] for it in missing_uniq)
    withmag = [it for it in missing_uniq if it['magnet']]
    print(f'丢失记录 {len(lost)} 条；已有合格副本 {len(covered)} 条')
    print(f'真缺失 {len(missing)} 条 -> 去重 {len(missing_uniq)} 个番号，'
          f'参考体积 {total/1e9:.1f} GB')
    print(f'有磁链 {len(withmag)} 个，缺磁链 {len(missing_uniq)-len(withmag)} 个')
    print('缺磁链：', [it['code'] for it in missing_uniq if not it['magnet']])
    print('清单:', manifest)
    print('磁链:', magfile)


if __name__ == '__main__':
    main()
