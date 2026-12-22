#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""规划：删除 DX4600 上与 DXP4800 收藏演员作品同番号的副本。

保留侧：/Volumes/Video/usr、/Volumes/Video/JAV（DXP4800）中属于收藏演员的视频
删除侧：/Volumes/app、/Volumes/NAS_VOL2、/Volumes/JAV_HDD（DX4600）中同番号视频

默认干跑，只输出清单；--apply 才真正删除。
安全约束：只删 DX4600 前缀下的真实文件；DXP 侧文件少于 DX4600 侧或质量更差时默认跳过。
"""
import collections
import json
import os
import re
import sqlite3
import sys
import unicodedata

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'media_library.db')
DXP_PREFIXES = ('/Volumes/Video/usr/', '/Volumes/Video/JAV/')
DX4600_PREFIXES = ('/Volumes/app/', '/Volumes/NAS_VOL2/', '/Volumes/JAV_HDD/')
VEXT = ('.mp4', '.avi', '.mkv', '.wmv', '.ts', '.mov', '.m4v', '.mpg', '.mpeg')
PAREN = re.compile(r'[（(【\[].*?[）)】\]]')


def nfc(s):
    return unicodedata.normalize('NFC', s or '')


def norm_name(s):
    s = nfc(s).lower()
    s = PAREN.sub('', s)
    s = re.sub(r'[\s\-_.・,，、]+', '', s)
    return s


def norm_code(code):
    code = nfc(code or '').strip().upper().replace('_', '-')
    code = re.sub(r'-(?:UC|U|C|BD)$', '', code)
    return code


def resolution_px(res):
    m = re.match(r'(\d+)x(\d+)', res or '')
    return int(m.group(1)) * int(m.group(2)) if m else 0


def quality(row):
    name, res = row['file_name'], row['resolution']
    subs = 1 if re.search(r'-C\b|中文字幕|字幕|CHT', name, re.I) else 0
    unc = 1 if re.search(r'-U(?:C)?\b|無碼|无码|uncensored', name, re.I) else 0
    return (subs, unc, resolution_px(res))


def load_rows(conn):
    q = """
        SELECT v.id, v.file_path, v.file_name, v.file_size, v.resolution,
               (SELECT j.javdb_code FROM javdb_info j WHERE j.video_id=v.id LIMIT 1) AS code,
               (SELECT GROUP_CONCAT(a.name, '|') FROM video_actors va
                  JOIN actors a ON a.id=va.actor_id
                 WHERE va.video_id=v.id AND a.is_favorite=1) AS fav_actors
          FROM videos v
         WHERE (v.file_path LIKE '/Volumes/Video/%'
                OR v.file_path LIKE '/Volumes/app/%'
                OR v.file_path LIKE '/Volumes/NAS_VOL2/%'
                OR v.file_path LIKE '/Volumes/JAV_HDD/%')
    """
    return conn.execute(q).fetchall()


def main():
    apply_ = '--apply' in sys.argv
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row

    favs = conn.execute(
        'SELECT id, name, COALESCE(aliases,\'\') aliases FROM actors WHERE is_favorite=1'
    ).fetchall()
    alias_map = {}
    for f in favs:
        for alias in [f['name']] + re.split(r'[,，、]', f['aliases']):
            key = norm_name(alias)
            if key:
                alias_map.setdefault(key, set()).add(f['name'])

    def folder_fav(path):
        parts = path.split('/')
        if len(parts) < 5:
            return set()
        # /Volumes/Video/usr/<演员>... 或 /Volumes/Video/JAV/<演员>...
        folder = parts[4]
        key = norm_name(folder)
        hit = set(alias_map.get(key, ()))
        if not hit:
            for ak, names in alias_map.items():
                if len(ak) >= 3 and (ak in key or key in ak):
                    hit |= names
        return hit

    rows = load_rows(conn)
    dxp, dx4600 = [], []
    for r in rows:
        p = r['file_path']
        if os.path.splitext(p)[1].lower() not in VEXT:
            continue
        if p.startswith(DXP_PREFIXES):
            # 收藏判定：数据库关联优先，文件名/文件夹名兜底
            names = set(filter(None, (r['fav_actors'] or '').split('|')))
            names |= folder_fav(p)
            if names:
                dxp.append((r, names))
        elif p.startswith(DX4600_PREFIXES):
            code = norm_code(r['code'])
            if not code:
                continue
            dx4600.append((r, code))

    dxp_by_code = collections.defaultdict(list)
    code_favs = collections.defaultdict(set)
    for r, names in dxp:
        code = norm_code(r['code'])
        if not code:
            continue
        dxp_by_code[code].append(r)
        code_favs[code] |= names
    dx46_by_code = collections.defaultdict(list)
    for r, code in dx4600:
        dx46_by_code[code].append(r)

    print(f'收藏演员 {len(favs)} 人；DXP 收藏侧视频 {len(dxp)} 条，可识别番号 {len(dxp_by_code)} 组')
    print(f'DX4600 候选视频 {len(dx4600)} 条，{len(dx46_by_code)} 组番号')
    print()

    def dedupe_drop(rows_):
        """同一物理文件可能因 NFC/NFD 双路径重复入库，按 inode 去重。"""
        seen, out = set(), []
        for r in rows_:
            p = r['file_path']
            try:
                st = os.stat(p)
                key = (st.st_dev, st.st_ino)
            except OSError:
                continue
            if key in seen:
                continue
            seen.add(key)
            out.append(r)
        return out

    to_delete, review = [], []
    for code in sorted(set(dxp_by_code) & set(dx46_by_code)):
        keep = dxp_by_code[code]
        drop = dedupe_drop(dx46_by_code[code])
        if not drop:
            continue
        reason = []
        # 保留侧必须真实存在，否则不能删 DX4600（DXP 离线时全部进复核）
        missing_keep = [r['file_path'] for r in keep if not os.path.isfile(r['file_path'])]
        if missing_keep:
            reason.append(f'DXP不可验证({len(missing_keep)}/{len(keep)})')
        kq = sorted((quality(r) for r in keep), reverse=True)[0]
        dq = sorted((quality(r) for r in drop), reverse=True)[0]
        if len(drop) > len(keep):
            reason.append(f'DXP少{len(keep)}->{len(drop)}')
        if dq > kq:
            reason.append(f'DX4600更优{kq}->{dq}')
        if not missing_keep:
            ksize = sum(os.path.getsize(r['file_path']) for r in keep)
            dsize = sum(r['file_size'] or 0 for r in drop)
            if dsize > ksize * 1.3 and dsize - ksize > 1e9:
                reason.append(f'DX4600体积更大{ksize/1e9:.1f}->{dsize/1e9:.1f}GB')
        item = {
            'code': code,
            'favs': sorted(code_favs[code]),
            'keep': [r['file_path'] for r in keep],
            'drop': [{'path': r['file_path'], 'size': r['file_size'] or 0,
                      'resolution': r['resolution']} for r in drop],
            'reason': reason,
        }
        (review if reason else to_delete).append(item)

    def total(items):
        return sum(d['size'] for it in items for d in it['drop'])

    print(f'== 可直接删除 {len(to_delete)} 组，'
          f'{sum(len(it["drop"]) for it in to_delete)} 个文件，'
          f'{total(to_delete)/1e9:.1f} GB')
    for it in to_delete:
        print(f'  {it["code"]:<14} {"/".join(it["favs"])[:20]:<20} '
              f'删{len(it["drop"])}个 {sum(d["size"] for d in it["drop"])/1e9:6.2f}GB')
        for d in it['drop']:
            print(f'      - {d["path"]}')

    print(f'\n== 需人工确认 {len(review)} 组，'
          f'{sum(len(it["drop"]) for it in review)} 个文件，'
          f'{total(review)/1e9:.1f} GB')
    for it in review:
        print(f'  {it["code"]:<14} {"/".join(it["favs"])[:20]:<20} '
              f'{"; ".join(it["reason"])}  删{len(it["drop"])}个 '
              f'{sum(d["size"] for d in it["drop"])/1e9:.2f}GB')
        for d in it['drop']:
            print(f'      - {d["path"]}')

    manifest = os.path.join(os.path.dirname(DB),
                            'results', 'dxp_fav_dedupe_manifest.json')
    os.makedirs(os.path.dirname(manifest), exist_ok=True)
    with open(manifest, 'w', encoding='utf-8') as f:
        json.dump({'delete': to_delete, 'review': review}, f,
                  ensure_ascii=False, indent=1)
    print(f'\n清单已写入 {manifest}')

    if not apply_:
        print('干跑结束。确认后加 --apply 删除。')
        return

    deleted = freed = 0
    for it in to_delete:
        for d in it['drop']:
            p = d['path']
            if not p.startswith(DX4600_PREFIXES) or not os.path.isfile(p):
                print('跳过:', p)
                continue
            os.remove(p)
            deleted += 1
            freed += d['size']
            print('已删除:', p)
    print(f'完成：删除 {deleted} 个文件，释放 {freed/1e9:.1f} GB')


if __name__ == '__main__':
    main()
