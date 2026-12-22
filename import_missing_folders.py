#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把本次收藏/合并整理后仍未入库的作品文件夹补录进 videos 表。

背景：A/B 类搬运只更新已有记录；目标目录里历史就无记录的视频（292 个）
不会自动出现。本脚本对「有 movie.json / movie.nfo」的文件夹新建记录
（videos + javdb_info + 演员 + 标签）；无 metadata 的输出清单，待刮削批次。

时间戳统一 TEXT 'YYYY-MM-DD HH:MM:SS' 本地时区（见 timestamp-storage-convention）。

用法:
  python3 import_missing_folders.py            # 干跑
  python3 import_missing_folders.py --apply    # 入库
"""
import datetime
import json
import os
import sqlite3
import sys
import unicodedata

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import organize_favorites as of  # noqa: E402  复用 variants/find_file/NFC 防御
from sidecar_json_import import load_sidecar_json, merge_nfo_with_sidecar  # noqa: E402

DB = of.DB
NOW = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
VEXT = ('.mp4', '.avi', '.mkv', '.wmv', '.ts', '.mov', '.m4v', '.mpg', '.mpeg')
TARGETS = [
    # A 类 usr 目标
    'usr/涼森れむ(凉森玲梦)', 'usr/楓カレン（枫花恋）', 'usr/旬果', 'usr/五日市芽依',
    'usr/田中ねね', 'usr/波多野结衣', 'usr/小島みなみ', 'usr/七ツ森りり', 'usr/三佳詩',
    'usr/<actor>', 'usr/朝日しずく', 'usr/彩月七緒', 'usr/愛才りあ',
    # B 类 JAV 目标
    'JAV/ひなたまりん', 'JAV/一乃あおい', 'JAV/伊沢むつみ', 'JAV/古川いおり', 'JAV/天使もえ',
    'JAV/天月あず', 'JAV/宇野栞菜', 'JAV/小花のん', 'JAV/希のぞみ', 'JAV/弥生みづき',
    'JAV/新ありな', 'JAV/星宮こと', 'JAV/木下ひまり', 'JAV/松永さな', 'JAV/森日向子',
    'JAV/相沢みなみ', 'JAV/美咲かんな', 'JAV/花城れん', 'JAV/若月みいな', 'JAV/葵いぶき',
    'JAV/蒼井空', 'JAV/藍芽みずき', 'JAV/藤子みお', 'JAV/西宮ゆめ', 'JAV/辻井ほのか',
    'JAV/鷲尾芽衣',
]
BASE = '/Volumes/Video/'


def nfc(s):
    return unicodedata.normalize('NFC', s or '')


def has_record(c, fp):
    for form in (fp, nfc(fp), unicodedata.normalize('NFD', fp)):
        c.execute('SELECT 1 FROM videos WHERE file_path=? OR nas_path=?', (form, form))
        if c.fetchone():
            return True
    return False


def load_folder_meta(folder):
    sidecar = os.path.join(folder, 'movie.json')
    if os.path.isfile(sidecar):
        data = load_sidecar_json(sidecar)
        if data:
            return merge_nfo_with_sidecar({}, data)
    nfo = os.path.join(folder, 'movie.nfo')
    if os.path.isfile(nfo):
        try:
            import media_library
            obj = media_library.MediaLibrary.__new__(media_library.MediaLibrary)
            data = obj.parse_nfo_file(nfo)
            if data:
                return merge_nfo_with_sidecar(data, None)
        except Exception as e:
            print(f'    NFO 解析失败: {e}')
    return None


def score_of(rating):
    try:
        return round(float(rating) / 2, 2) if rating not in (None, '') else None
    except (TypeError, ValueError):
        return None


def insert_work(c, folder, merged, stats):
    """一个作品文件夹入库：每个视频一条 videos 记录 + 共享 javdb_info/演员/标签"""
    code = merged.get('code') or ''
    title = merged.get('javdb_title') or merged.get('title') or os.path.basename(folder)
    year = merged.get('year')
    rating = merged.get('rating')
    duration = merged.get('duration')
    plot = merged.get('plot') or ''
    genre = merged.get('genre') or ''
    tags = merged.get('tags') or []
    poster = os.path.join(folder, 'poster.jpg')
    poster = poster if os.path.isfile(poster) else None

    vids = [f for f in os.listdir(folder) if os.path.splitext(f)[1].lower() in VEXT]
    new_ids = []
    for f in sorted(vids):
        fp = os.path.join(folder, f)
        st = os.stat(fp)
        c.execute('''INSERT INTO videos (file_path, file_name, file_size, title, description,
                     genre, year, rating, stars, tags, nas_path, is_nas_online, created_at,
                     updated_at, duration, file_created_time, source_folder)
                     VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                  (fp, f, st.st_size, title, plot or None, genre or None, year, rating, 0,
                   ', '.join(str(t) for t in tags) if tags else None, fp, 1, NOW, NOW,
                   duration, datetime.datetime.fromtimestamp(st.st_mtime).strftime('%Y-%m-%d %H:%M:%S'),
                   folder))
        new_ids.append(c.lastrowid)

    # javdb_info（挂最后一个视频，与 upsert_metadata 惯例一致）
    if new_ids:
        vid = new_ids[-1]
        magnet = merged.get('magnet_list')
        magnet_json = json.dumps(magnet, ensure_ascii=False) if magnet else None
        c.execute('''INSERT INTO javdb_info (video_id, javdb_code, javdb_url, javdb_title,
                     release_date, duration, studio, series, rating, score, cover_url,
                     local_cover_path, magnet_links, created_at, updated_at)
                     VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                  (vid, code, merged.get('javdb_url'), title, merged.get('premiered'),
                   duration, merged.get('studio'), merged.get('series'), rating,
                   score_of(rating), merged.get('cover_url'), poster, magnet_json, NOW, NOW))
        info_id = c.lastrowid

        for tag in tags:
            tag = str(tag).strip()
            if not tag:
                continue
            row = c.execute('SELECT id FROM javdb_tags WHERE tag_name=?', (tag,)).fetchone()
            tid = row[0] if row else c.execute(
                "INSERT INTO javdb_tags (tag_name, tag_type, created_at) VALUES (?,?,?)",
                (tag, 'genre', NOW)).lastrowid
            c.execute('INSERT OR IGNORE INTO javdb_info_tags (javdb_info_id, tag_id, created_at) VALUES (?,?,?)',
                      (info_id, tid, NOW))

    # 演员
    links = {}
    for e in merged.get('actor_entries') or []:
        if e.get('name') and e.get('link'):
            links[of.nfc(e['name'])] = e['link']
    for name in merged.get('actors') or []:
        name = str(name).strip()
        if not name:
            continue
        row = c.execute('SELECT id, profile_url FROM actors WHERE name=?', (name,)).fetchone()
        if not row:
            row = c.execute('SELECT id, profile_url FROM actors WHERE aliases LIKE ?',
                            ('%' + name + '%',)).fetchone()
        if row:
            aid, prof = row[0], row[1]
            link = links.get(nfc(name))
            if link and not prof:
                c.execute('UPDATE actors SET profile_url=?, updated_at=? WHERE id=?', (link, NOW, aid))
        else:
            aid = c.execute('INSERT INTO actors (name, profile_url, created_at, updated_at) VALUES (?,?,?,?)',
                            (name, links.get(nfc(name)), NOW, NOW)).lastrowid
        for vid in new_ids:
            c.execute('INSERT OR IGNORE INTO video_actors (video_id, actor_id, created_at) VALUES (?,?,?)',
                      (vid, aid, NOW))
    return len(new_ids)


def main():
    apply_ = '--apply' in sys.argv
    conn = sqlite3.connect(DB, timeout=60)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()

    scanned = imported = skipped_no_meta = 0
    pending_dirs = []
    for t in TARGETS:
        base = of.find_dir(BASE + t)
        if not os.path.isdir(base):
            print(f'目录不存在: {t}')
            continue
        for w in sorted(os.listdir(base)):
            folder = os.path.join(base, w)
            if not os.path.isdir(folder):
                continue
            vids = [f for f in os.listdir(folder) if os.path.splitext(f)[1].lower() in VEXT]
            if not vids:
                continue
            if all(has_record(c, os.path.join(folder, f)) for f in vids):
                continue  # 全部已入库
            scanned += 1
            merged = load_folder_meta(folder)
            if merged is None:
                skipped_no_meta += 1
                pending_dirs.append((t, w, len(vids)))
                continue
            n = insert_work(c, folder, merged, {}) if apply_ else len(vids)
            imported += n
            print(f'  [{"入库" if apply_ else "可入库"} {n}视频] {t}/{w[:50]}')
    if apply_:
        conn.commit()
        print(f'\n提交: 新增视频记录 {imported} 条')
    else:
        print(f'\n干跑: 可入库 {imported} 个视频')
    print(f'无 metadata 待刮削: {skipped_no_meta} 个文件夹')
    with open('results/pending_scrape_folders.json', 'w', encoding='utf-8') as f:
        json.dump([{'actor': a, 'folder': w, 'videos': n} for a, w, n in pending_dirs],
                  f, ensure_ascii=False, indent=1)
    print('待刮削清单: results/pending_scrape_folders.json')
    conn.close()


if __name__ == '__main__':
    main()
