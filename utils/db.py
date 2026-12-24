import os
import sqlite3
from typing import Dict, Any, List, Optional, Tuple

DB_FILENAME = 'media_library.db'

def get_connection(base_dir: str) -> sqlite3.Connection:
    db_path = os.path.join(base_dir, DB_FILENAME)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def upsert_actors(conn: sqlite3.Connection, actors: List[Dict[str, Any]]) -> List[int]:
    cur = conn.cursor()
    actor_ids = []
    for actor in actors:
        if isinstance(actor, str):
            name, profile_url = actor.strip(), None
        else:
            name = actor.get('name') or actor.get('name_common') or actor.get('name_traditional')
            profile_url = actor.get('profile_url') or actor.get('link') or actor.get('url')
        if not name:
            continue
        cur.execute("SELECT id, profile_url FROM actors WHERE name = ?", (name,))
        row = cur.fetchone()
        if row:
            aid = row[0]
            if profile_url and not (row[1] or '').strip():
                cur.execute(
                    "UPDATE actors SET profile_url=?, updated_at=datetime('now', 'localtime') WHERE id=?",
                    (profile_url, aid))
            actor_ids.append(aid)
        else:
            cur.execute(
                "INSERT INTO actors(name, profile_url, created_at, updated_at) "
                "VALUES (?, ?, datetime('now', 'localtime'), datetime('now', 'localtime'))",
                (name, profile_url))
            actor_ids.append(cur.lastrowid)
    conn.commit()
    return actor_ids

def link_video_actor(conn: sqlite3.Connection, video_id: int, actor_id: int, actor_name: str = None):
    cur = conn.cursor()
    cur.execute(
        "SELECT 1 FROM video_actors WHERE video_id = ? AND actor_id = ?",
        (video_id, actor_id)
    )
    if cur.fetchone():
        return
    cur.execute(
        "INSERT INTO video_actors(video_id, actor_id, created_at) "
        "VALUES (?, ?, datetime('now', 'localtime'))",
        (video_id, actor_id)
    )
    conn.commit()

def upsert_tags(conn: sqlite3.Connection, tags: List[str]) -> List[int]:
    cur = conn.cursor()
    tag_ids = []
    for tag in tags:
        tag_name = (tag.get('name') if isinstance(tag, dict) else str(tag or '')).strip()
        if not tag_name:
            continue
        cur.execute("SELECT id FROM javdb_tags WHERE tag_name = ?", (tag_name,))
        row = cur.fetchone()
        if row:
            tag_ids.append(row[0])
        else:
            cur.execute("INSERT INTO javdb_tags(tag_name) VALUES (?)", (tag_name,))
            tag_ids.append(cur.lastrowid)
    conn.commit()
    return tag_ids

def upsert_jav_info(
    conn: sqlite3.Connection,
    video_id: int,
    info: Dict[str, Any]
) -> int:
    """写入/更新 javdb_info（对齐 javsp_integration 使用的真实表结构）。

    info 兼容 utils.jav.search_movie_info() 的返回格式（video_id/detail_url/title/...）。
    """
    import json
    cur = conn.cursor()

    code = info.get('video_id') or info.get('javdb_code') or info.get('code') or ''
    url = info.get('detail_url') or info.get('javdb_url') or ''
    title = info.get('title') or info.get('javdb_title') or ''
    release_date = info.get('release_date') or ''
    duration = info.get('duration') or ''
    studio = info.get('studio') or ''
    series = info.get('series') or ''
    rating = info.get('rating')
    rating_text = '' if rating is None else str(rating)
    score = None
    if rating is not None:
        try:
            score = float(rating)
        except (TypeError, ValueError):
            score = None
    cover_url = info.get('cover_image_url') or info.get('cover_url') or ''
    local_cover_path = info.get('local_image_path') or info.get('local_cover_path') or ''

    cover_image_data = info.get('cover_image_data')
    if cover_image_data is None and local_cover_path and os.path.exists(local_cover_path):
        try:
            with open(local_cover_path, 'rb') as f:
                cover_image_data = f.read()
        except Exception:
            cover_image_data = None

    magnets = info.get('magnet_links')
    if magnets is None:
        magnets = []
    if isinstance(magnets, str):
        magnet_links = magnets
    else:
        magnet_links = json.dumps(list(magnets), ensure_ascii=False)

    vals = (code, url, title, release_date, duration, studio, series,
            rating_text, score, cover_url, local_cover_path, cover_image_data,
            magnet_links)
    cur.execute("SELECT id FROM javdb_info WHERE video_id = ?", (video_id,))
    row = cur.fetchone()
    if row:
        info_id = row[0]
        cur.execute(
            "UPDATE javdb_info SET javdb_code=?, javdb_url=?, javdb_title=?, "
            "release_date=?, duration=?, studio=?, series=?, rating=?, score=?, "
            "cover_url=?, local_cover_path=?, cover_image_data=?, magnet_links=?, "
            "updated_at=datetime('now', 'localtime') WHERE video_id=?",
            vals + (video_id,),
        )
    else:
        cur.execute(
            "INSERT INTO javdb_info(video_id, javdb_code, javdb_url, javdb_title, "
            "release_date, duration, studio, series, rating, score, cover_url, "
            "local_cover_path, cover_image_data, magnet_links) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (video_id,) + vals,
        )
        info_id = cur.lastrowid
    conn.commit()

    # 处理标签关联
    tags = info.get('tags') or []
    tag_ids = upsert_tags(conn, tags)
    for tid in tag_ids:
        cur.execute(
            "SELECT 1 FROM javdb_info_tags WHERE javdb_info_id=? AND tag_id=?",
            (info_id, tid))
        if not cur.fetchone():
            cur.execute(
                "INSERT INTO javdb_info_tags(javdb_info_id, tag_id) VALUES (?,?)",
                (info_id, tid))
    conn.commit()

    # 处理演员关联
    actors = info.get('actors') or []
    actor_ids = upsert_actors(conn, actors)
    for aid in actor_ids:
        link_video_actor(conn, video_id, aid)
    return info_id

