"""JavSP sidecar JSON（schema: javsp-sidecar/N）的查找、校验与 NFO 数据合并

JavSP_mac2 刮削时（仅当 JavDB 爬虫成功）会在视频文件夹内写出与 NFO 同基名的
sidecar JSON（通常为 movie.json），内含 JavDB 全量抓取数据。媒体库导入 NFO 时
若发现该文件，同字段冲突以 JSON 为准，从而免去对 JavDB 详情页的第二次访问。

字段契约（变更需同步两侧文档）:
  ../JavSP_mac2/javdb_sidecar_json_plan.md
  scrape_import_integration_plan.md
"""
import json
import os
import re
from urllib.parse import urlsplit, urlunsplit

# 接受任意 javsp-sidecar/N 版本；字段全部按 optional 处理
SCHEMA_PATTERN = re.compile(r'^javsp-sidecar/\d+$')

JAVDB_MAIN_DOMAIN = 'javdb.com'


def normalize_javdb_link(url):
    """把 JavDB 镜像域名链接归一化为主站 javdb.com 的绝对地址

    与 javdb_information_updater.normalize_to_main_javdb 保持一致：
    更新器判断"已抓过"的谓词依赖 profile_url LIKE '%javdb.com%'。
    """
    try:
        if not url:
            return None
        parts = urlsplit(str(url))
        host = (parts.netloc or '').lower()
        if not host:
            return url
        if 'javdb' in host and host != JAVDB_MAIN_DOMAIN:
            return urlunsplit((parts.scheme or 'https', JAVDB_MAIN_DOMAIN,
                               parts.path, parts.query, parts.fragment))
        return str(url)
    except Exception:
        return url


def load_sidecar_json(path):
    """读取并校验 sidecar JSON；不是合法的 javsp-sidecar 文件时返回 None"""
    try:
        with open(path, 'rt', encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    schema = data.get('_schema')
    if not isinstance(schema, str) or not SCHEMA_PATTERN.match(schema):
        return None
    if not isinstance(data.get('info'), dict):
        return None
    return data


def find_and_load_sidecar(video_dir, video_basename=None):
    """按约定顺序查找并加载 sidecar JSON

    查找顺序与 auto_import_nfo_for_video 的 NFO 查找对称:
      1. <视频基名>.json
      2. movie.json
      3. 目录内其他 .json（须带 _schema: javsp-sidecar 标记）
    """
    tried = []
    if video_basename:
        tried.append(os.path.join(video_dir, video_basename + '.json'))
    tried.append(os.path.join(video_dir, 'movie.json'))
    for cand in tried:
        if os.path.isfile(cand):
            data = load_sidecar_json(cand)
            if data:
                return cand, data
    try:
        for name in sorted(os.listdir(video_dir)):
            if not name.lower().endswith('.json'):
                continue
            cand = os.path.join(video_dir, name)
            if cand in tried:
                continue
            data = load_sidecar_json(cand)
            if data:
                return cand, data
    except OSError:
        pass
    return None, None


def merge_nfo_with_sidecar(nfo_data, sidecar):
    """以 NFO 解析结果为基础合并 sidecar 数据；同一字段冲突时 sidecar（JSON）优先

    Returns:
        merged: 与 parse_nfo_file 输出同构的 dict，另含 sidecar 独有键
                （duration/series/javdb_url/cover_url/magnet_list/actor_entries）
    """
    merged = dict(nfo_data or {})
    info = (sidecar or {}).get('info') or {}
    if not info:
        return merged

    def has(key):
        v = info.get(key)
        return v is not None and v != '' and v != []

    # 番号
    dvdid = info.get('dvdid') or info.get('cid')
    if dvdid:
        merged['code'] = dvdid
        merged['uniqueid'] = dvdid
    # 标题：sidecar 为不含番号的裸标题；javdb_title 与网页抓取入库格式一致需带番号
    title = info.get('title')
    if title:
        merged['title'] = title
        if dvdid and dvdid.lower() not in str(title).lower():
            merged['javdb_title'] = f"{dvdid} {title}"
        else:
            merged['javdb_title'] = title
    if has('ori_title'):
        merged['ori_title'] = info['ori_title']
    if has('plot'):
        merged['plot'] = info['plot']
    if has('publish_date'):
        merged['premiered'] = info['publish_date']
        year = str(info['publish_date'])[:4]
        if year.isdigit():
            merged['year'] = year
    if has('director'):
        merged['director'] = info['director']
    # JavDB「片商」在 JavSP 中为 producer 字段
    if has('producer'):
        merged['studio'] = info['producer']
    # videos.genre 用归一化标签，缺失时回退 JavDB 原始标签
    genres = info.get('genre_norm') or info.get('genre')
    if genres:
        merged['genre'] = ', '.join(genres)
    # javdb_tags 写 JavDB 原始标签（与网页抓取同源）
    if has('genre'):
        merged['tags'] = list(info['genre'])
    if has('actress'):
        merged['actors'] = list(info['actress'])
    links = info.get('actress_links')
    if links:
        entries = [{'name': e.get('name'), 'link': normalize_javdb_link(e.get('link'))}
                   for e in links if isinstance(e, dict) and (e.get('name') or '').strip()]
        if entries:
            merged['actor_entries'] = entries
    if info.get('score') is not None:
        # 10 分制原值存 rating；入库 javdb_info.score 时统一 ÷2（库内为 5 分制）
        merged['rating'] = str(info['score'])
    if info.get('duration') is not None:
        merged['duration'] = str(info['duration'])
    if has('serial'):
        merged['series'] = info['serial']
    if has('url'):
        merged['javdb_url'] = info['url']
    if has('cover'):
        merged['cover_url'] = info['cover']
    if has('magnet'):
        merged['magnet_list'] = list(info['magnet'])
    return merged
