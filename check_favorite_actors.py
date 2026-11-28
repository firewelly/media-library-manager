#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
核对 JavDB 收藏演员 vs 本地库 actors.is_favorite
================================================
抓取 /users/collection_actors 全部分页作为站点真实收藏，
与 media_library.db 中 is_favorite=1 的演员双向比对：
  1) DB 标记收藏但站点未收藏（漏收藏）
  2) 站点已收藏但 DB 未标记（标记滞后，参考项）
  3) 多个演员共用同一 profile_url（URL 串号嫌疑）

用法:
    python3 check_favorite_actors.py                # 默认：未登录时弹出窗口等待手动登录（最长600秒）
    python3 check_favorite_actors.py --headless     # 纯无头（要求持久会话已登录）
"""

import argparse
import re
import sqlite3
import sys
from pathlib import Path

from config import get_javdb_base_url
from javdb_crawler_single import (
    setup_playwright_session,
    close_playwright_session,
    wait_for_manual_login_pw,
    random_delay,
)

MEDIA_DB = Path(__file__).resolve().parent / "media_library.db"
MAX_PAGES = 20

BOX_SPLIT_RE = re.compile(r'<div class="box actor-box"')
ID_RE = re.compile(r'id="actor-([^"]+)"')
HREF_RE = re.compile(r'<a href="(/actors/[^"]+)" title="([^"]*)"')
NAME_RE = re.compile(r"<strong>([^<]+)</strong>")
ACTOR_ID_RE = re.compile(r"/actors/([A-Za-z0-9]+)")


def parse_favorites(html):
    actors = []
    for chunk in BOX_SPLIT_RE.split(html)[1:]:
        m_id = ID_RE.search(chunk)
        m_href = HREF_RE.search(chunk)
        m_name = NAME_RE.search(chunk)
        if not (m_id and m_href):
            continue
        actors.append({
            "id": m_id.group(1),
            "href": m_href.group(1),
            "title": m_href.group(2),
            "name": m_name.group(1).strip() if m_name else m_href.group(2).split(",")[0].strip(),
        })
    return actors


def strict_login_check(page):
    """严格登录判定：is_logged_in_pw 会被主题/语言下拉里的 /users/ 链接误判"""
    return (page.locator("a[href*='sign_out']").count() > 0
            or page.locator("nav img.avatar").count() > 0)


def fetch_all_favorites(page, base_url):
    """逐页抓取收藏演员，返回 {actor_id: info} 与抓取页数"""
    results = {}
    url = f"{base_url}/users/collection_actors"
    fetched = 0
    while url and fetched < MAX_PAGES:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector(".actor-box", timeout=30000)
        random_delay(1, 2)
        html = page.content()
        actors = parse_favorites(html)
        if not actors:
            break
        for a in actors:
            results[a["id"]] = a
        fetched += 1
        nxt = page.query_selector("nav.pagination a[rel=next]")
        if nxt:
            href = nxt.get_attribute("href") or ""
            url = href if href.startswith("http") else base_url + href
        else:
            url = None
    return results, fetched


def load_db_rows(db_path):
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    return con.execute(
        "SELECT id, name, profile_url, profile_url_uncensored, javdb_uncensored_id, movie_count "
        "FROM actors WHERE is_favorite=1"
    ).fetchall()


def main():
    parser = argparse.ArgumentParser(description="核对收藏演员与本地 is_favorite 标记")
    parser.add_argument("--headless", action="store_true", help="纯无头模式（要求持久会话已登录）")
    parser.add_argument("--login-timeout", type=int, default=600, help="等待手动登录的秒数")
    parser.add_argument("--db", default=str(MEDIA_DB))
    args = parser.parse_args()

    session = setup_playwright_session(use_proxy=True, headless=args.headless,
                                       browser_name="msedge", profile_mode="persisted")
    if not session:
        print("!! Playwright 会话启动失败")
        return 2
    try:
        page = session["page"]
        base_url = get_javdb_base_url(True)
        page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
        if not strict_login_check(page):
            # 只打开一次登录页，轮询等待登录完成，全程不刷新页面
            print(">> 未登录，打开登录页等待手动登录...", flush=True)
            page.goto(f"{base_url}/login", wait_until="domcontentloaded", timeout=60000)
            if not wait_for_manual_login_pw(page, timeout_seconds=args.login_timeout):
                print("!! 登录等待超时，退出")
                return 2
            print(">> 登录成功", flush=True)

        site, pages = fetch_all_favorites(page, base_url)
    finally:
        close_playwright_session(session)

    print(f"\n站点收藏：{len(site)} 人（抓取 {pages} 页）")
    if not site:
        print("!! 未抓到任何收藏演员，可能未登录或页面结构变化")
        return 2

    db_rows = load_db_rows(args.db)
    # aid -> [(姓名, 无码条目ID或None)]
    flagged_ids = {}
    for _id, name, purl, purl_u, uid, mcount in db_rows:
        m = ACTOR_ID_RE.search(purl or "")
        if not m:
            continue
        mu = ACTOR_ID_RE.search(purl_u or "")
        flagged_ids.setdefault(m.group(1), []).append((name, mu.group(1) if mu else (str(uid) if uid else None)))

    # 1) DB 标记收藏但站点未收藏（含“无码条目已收藏”的折中判定）
    missing = []
    for aid, entries in sorted(flagged_ids.items()):
        if aid in site:
            continue
        via_uncens = any(u and u in site for _n, u in entries)
        missing.append((aid, entries, via_uncens))

    print(f"\n== DB 标记收藏但站点未收藏：{len([m for m in missing if not m[2]])} 人 ==")
    for aid, entries, via_uncens in missing:
        names = " / ".join(sorted({n for n, _u in entries}))
        tag = "（无码条目已收藏）" if via_uncens else ""
        print(f"  {aid:>6}  {names}  {tag}")

    # 2) 站点已收藏但 DB 未标记
    extra = [a for aid, a in site.items() if aid not in flagged_ids]
    print(f"\n== 站点已收藏但 DB 未标记 is_favorite：{len(extra)} 人（参考）==")
    for a in extra:
        print(f"  {a['id']:>6}  {a['name']}")

    # 3) 共用同一 profile_url 的收藏行（串号嫌疑）
    print("\n== 共用同一 profile_url 的收藏行 ==")
    bad = {aid: entries for aid, entries in flagged_ids.items()
           if len({n for n, _u in entries}) > 1}
    if not bad:
        print("  无")
    for aid, entries in sorted(bad.items()):
        print(f"  {aid:>6}  {' / '.join(sorted({n for n, _u in entries}))}")

    # 4) 同一人有码/无码双条目重复收藏（一人只收藏一次）
    print("\n== 同一人有码/无码条目重复收藏 ==")
    dual_hits = []
    for aid, entries in flagged_ids.items():
        for _n, uid in entries:
            if uid and uid in site and aid in site and uid != aid:
                dual_hits.append((site[aid]["name"], aid, site[uid]["name"], uid))
    # 收藏页别名交集兜底（DB 无码链接可能没填全）
    import itertools
    for (a1, i1), (a2, i2) in itertools.combinations(site.items(), 2):
        ov = {x.strip() for x in i1["title"].split(",")} & {x.strip() for x in i2["title"].split(",")}
        ov.discard("")
        if ov and not any(a1 in (x[1], x[3]) and a2 in (x[1], x[3]) for x in dual_hits):
            dual_hits.append((i1["name"], a1, i2["name"], a2))
    if not dual_hits:
        print("  无")
    for name1, aid, name2, uid in dual_hits:
        print(f"  {name1}({aid}) + {name2}({uid})  → 建议保留有码 {aid}，取消收藏 {uid}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
