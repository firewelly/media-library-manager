# -*- coding: utf-8 -*-
"""媒体库 SQLite 读写辅助（与项目 media_library.db 表结构对齐）。"""

from __future__ import annotations

import os
import sqlite3

from .common import now_str, strip_bangs


def connect_db(db_path: str, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        uri = f"file:{os.path.abspath(db_path)}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
    else:
        conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def fetch_video_by_path(cur, path: str) -> dict | None:
    row = cur.execute("SELECT * FROM videos WHERE file_path=?", (path,)).fetchone()
    return dict(row) if row else None


def insert_video(cur, *, file_path: str, file_size: int, title: str | None,
                 description: str | None, genre: str | None, year, rating,
                 stars: int, tags: str | None, created_at: str | None,
                 duration: int, resolution: str, file_created_time: str | None,
                 source_folder: str, md5_hash: str | None = None,
                 updated_at: str | None = None) -> int:
    """新增一条视频记录，返回 id。缩略图字段留空，由后续刷新封面生成。"""
    name = strip_bangs(os.path.basename(file_path))
    now = now_str()
    cur.execute(
        """
        INSERT INTO videos
        (file_path, file_name, file_size, file_hash, title, description, genre, year,
         rating, stars, tags, nas_path, is_nas_online, created_at, updated_at,
         thumbnail_data, thumbnail_path, duration, resolution, file_created_time,
         source_folder, md5_hash)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            file_path, name, int(file_size), None, title, description, genre, year,
            rating, int(stars or 0), tags or "", None, 1,
            created_at or now, updated_at or now, None, None,
            int(duration or 0), resolution or "", file_created_time, source_folder,
            md5_hash,
        ),
    )
    return int(cur.lastrowid)


def update_video_for_replace(cur, vid: int, *, file_path: str, file_size: int,
                             title: str | None, description: str | None,
                             genre: str | None, year, rating, stars: int,
                             tags: str | None, file_created_time: str | None,
                             duration: int, resolution: str, source_folder: str,
                             md5_hash: str | None = None) -> None:
    """原地更新被替换的库内记录（保留 id / created_at / 星数继承结果）。"""
    name = strip_bangs(os.path.basename(file_path))
    cur.execute(
        """
        UPDATE videos SET
            file_path=?, file_name=?, file_size=?, md5_hash=?, title=?,
            description=?, genre=?, year=?, rating=?, stars=?, tags=?,
            is_nas_online=1, updated_at=?, duration=?, resolution=?,
            file_created_time=?, source_folder=?,
            thumbnail_data=NULL, thumbnail_path=NULL
        WHERE id=?
        """,
        (
            file_path, name, int(file_size), md5_hash, title, description, genre,
            year, rating, int(stars or 0), tags or "", now_str(),
            int(duration or 0), resolution or "", file_created_time,
            source_folder, vid,
        ),
    )


def delete_video_and_relations(cur, vid: int) -> None:
    """删除视频记录及演员/JAVDB 关联（用于“库内原片被新视频替代且不保留 id”的场景）。"""
    cur.execute("DELETE FROM video_actors WHERE video_id=?", (vid,))
    cur.execute(
        "DELETE FROM javdb_info_tags WHERE javdb_info_id IN "
        "(SELECT id FROM javdb_info WHERE video_id=?)",
        (vid,),
    )
    cur.execute("DELETE FROM javdb_info WHERE video_id=?", (vid,))
    cur.execute("DELETE FROM videos WHERE id=?", (vid,))
