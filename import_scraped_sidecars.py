#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把本次批量刮削产生的 movie.json（javsp-sidecar）导入数据库。

只处理显式传入的视频路径（默认读取 results/import_targets.txt），
避免把同一文件夹的 movie.json 误套到同目录的其它视频上。
"""
import datetime
import glob
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sidecar_json_import import load_sidecar_json, merge_nfo_with_sidecar  # noqa: E402

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'media_library.db')
TARGETS = 'results/import_targets.txt'
EXT = ('.mp4', '.avi', '.mkv', '.wmv', '.ts', '.mov', '.m4v')


def nfd(s):
    import unicodedata
    return unicodedata.normalize('NFD', s or '')


def collect_targets():
    paths = []
    for line in open(TARGETS, encoding='utf-8'):
        p = line.strip()
        if p and os.path.isfile(p):
            paths.append(p)
    return paths


def upsert_metadata(conn, vid, merged, folder, now):
    code = merged.get('code')
    jtitle = merged.get('javdb_title') or merged.get('title') or code
    plot = merged.get('plot') or ''
    year = merged.get('year')
    genre = merged.get('genre') or ''
    tags = merged.get('tags') or []
    rating = merged.get('rating')
    duration = merged.get('duration')

    conn.execute(
        'UPDATE videos SET title=?, '
        'description=COALESCE(?, description), year=COALESCE(?, year), '
        'genre=COALESCE(?, genre), rating=COALESCE(?, rating), '
        'duration=COALESCE(?, duration), '
        "tags=COALESCE(NULLIF(?, ''), tags), updated_at=? WHERE id=?",
        (jtitle, plot or None, year, genre or None, rating, duration,
         ', '.join(tags), now, vid))

    score = None
    try:
        score = round(float(rating) / 2, 2) if rating not in (None, '') else None
    except (TypeError, ValueError):
        pass
    magnet = merged.get('magnet_list')
    magnet_json = json.dumps(magnet, ensure_ascii=False) if magnet else None
    poster = os.path.join(folder, 'poster.jpg')
    poster = poster if os.path.isfile(poster) else None

    row = conn.execute('SELECT id FROM javdb_info WHERE video_id=?', (vid,)).fetchone()
    if row:
        conn.execute(
            'UPDATE javdb_info SET javdb_code=?, javdb_url=?, javdb_title=?, release_date=?, '
            'duration=?, studio=?, series=?, rating=?, score=?, cover_url=?, local_cover_path=?, '
            'magnet_links=?, updated_at=? WHERE video_id=?',
            (code, merged.get('javdb_url'), jtitle, merged.get('premiered'), duration,
             merged.get('studio'), merged.get('series'), rating, score, merged.get('cover_url'),
             poster, magnet_json, now, vid))
        info_id = row[0]
    else:
        cur = conn.execute(
            'INSERT INTO javdb_info (video_id, javdb_code, javdb_url, javdb_title, release_date, '
            'duration, studio, series, rating, score, cover_url, local_cover_path, magnet_links, '
            'created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (vid, code, merged.get('javdb_url'), jtitle, merged.get('premiered'), duration,
             merged.get('studio'), merged.get('series'), rating, score, merged.get('cover_url'),
             poster, magnet_json, now, now))
        info_id = cur.lastrowid

    # 标签
    for tag in tags:
        tag = str(tag).strip()
        if not tag:
            continue
        t = conn.execute('SELECT id FROM javdb_tags WHERE tag_name=?', (tag,)).fetchone()
        if t:
            tid = t[0]
        else:
            tid = conn.execute("INSERT INTO javdb_tags (tag_name, tag_type, created_at) VALUES (?,?,?)",
                               (tag, 'genre', now)).lastrowid
        conn.execute('INSERT OR IGNORE INTO javdb_info_tags (javdb_info_id, tag_id, created_at) VALUES (?,?,?)',
                     (info_id, tid, now))

    # 演员
    conn.execute('DELETE FROM video_actors WHERE video_id=?', (vid,))
    links = {}
    for e in merged.get('actor_entries') or []:
        if e.get('name') and e.get('link'):
            links[nfd(e['name'])] = e['link']
    for name in merged.get('actors') or []:
        name = str(name).strip()
        if not name:
            continue
        a = conn.execute('SELECT id, profile_url FROM actors WHERE name=?', (name,)).fetchone()
        if not a:
            a = conn.execute('SELECT id, profile_url FROM actors WHERE aliases LIKE ?', ('%' + name + '%',)).fetchone()
        if a:
            aid, prof = a
            link = links.get(nfd(name))
            if link and not prof:
                conn.execute('UPDATE actors SET profile_url=?, updated_at=? WHERE id=?', (link, now, aid))
        else:
            link = links.get(nfd(name))
            aid = conn.execute('INSERT INTO actors (name, profile_url, created_at, updated_at) VALUES (?,?,?,?)',
                               (name, link, now, now)).lastrowid
        conn.execute('INSERT OR IGNORE INTO video_actors (video_id, actor_id, created_at) VALUES (?,?,?)',
                     (vid, aid, now))


def parse_nfo_file(path):
    """NFO 兜底解析：复用 media_library 的解析器，不初始化 GUI"""
    try:
        import media_library
        obj = media_library.MediaLibrary.__new__(media_library.MediaLibrary)
        return obj.parse_nfo_file(path)
    except Exception as e:
        print(f"  NFO 解析失败 {path}: {e}")
        return None


def load_folder_metadata(folder):
    """优先 movie.json（sidecar，字段最全），缺失时回退 movie.nfo"""
    sidecar = os.path.join(folder, 'movie.json')
    if os.path.isfile(sidecar):
        data = load_sidecar_json(sidecar)
        if data:
            return merge_nfo_with_sidecar({}, data)
    nfo = os.path.join(folder, 'movie.nfo')
    if os.path.isfile(nfo):
        data = parse_nfo_file(nfo)
        if data:
            return merge_nfo_with_sidecar(data, None)
    return None


def main():
    apply_ = '--apply' in sys.argv
    targets = collect_targets()
    print(f"{'执行' if apply_ else '干跑'}：{len(targets)} 个视频")
    conn = sqlite3.connect(DB, timeout=30)
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    done = skipped = 0
    for path in targets:
        folder = os.path.dirname(path)
        merged = load_folder_metadata(folder)
        if merged is None:
            skipped += 1
            continue
        row = None
        import unicodedata
        for pv in (path, unicodedata.normalize('NFC', path), unicodedata.normalize('NFD', path)):
            row = conn.execute('SELECT id FROM videos WHERE file_path=? OR nas_path=?', (pv, pv)).fetchone()
            if row:
                break
        if not row:
            print('  DB 无记录:', path)
            skipped += 1
            continue
        vid = row[0]
        print(f"  [{vid}] {os.path.basename(folder)[:40]} -> {merged.get('code')}")
        if apply_:
            upsert_metadata(conn, vid, merged, folder, now)
            done += 1
    if apply_:
        conn.commit()
    conn.close()
    print(f"\n{'完成' if apply_ else '干跑结束'}：导入 {done if apply_ else len(targets)-skipped}，跳过 {skipped}")


if __name__ == '__main__':
    main()
