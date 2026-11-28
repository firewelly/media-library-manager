#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
抓取 JavDB「無碼」演员页的作品清单（需登录态）
================================================

背景: JavDB 上同一演员常有独立「無碼」页（如 長澤あずさ = Q7G7 有碼 + 8Ad9 無碼），
无码页**需登录**才能打开，因此与无码文件的番号对不上。
本脚本用持久化登录态（.playwright_user_data/msedge）抓取无码页作品清单：

  1. 读取 actors.javdb_uncensored_id（由 link_uncensored_actors.py 写入）；
  2. 用 Playwright 登录态打开无码页并翻页，收集番号+标题；
  3. 与本地库比对（javdb_info.javdb_code + 文件名番号），输出：
       - 该演员无码作品总数 / 本地已有 / 库外缺失（带番号）
  4. 结果写入 results/magnets/uncensored_works_<日期>.txt（gitignore 目录）

用法:
    python3 crawl_uncensored_works.py                    # 全部已关联无码页的演员
    python3 crawl_uncensored_works.py 長澤あずさ          # 指定演员
    python3 crawl_uncensored_works.py --dry-run          # 只统计不写文件
"""

import os
import re
import sys
import json
import time
import random
import sqlite3
import argparse
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from javdb_crawler_single import (
    setup_playwright_session, close_playwright_session, is_cloudflare_challenge_pw,
    interactive_login_recovery, is_login_page_pw,
)
from config import get_javdb_base_url

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "media_library.db")
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results", "magnets")
BASE = get_javdb_base_url(False)   # 直连镜像域名，统一走 config 单点（换域名改 config 即可）
MAX_PAGES = 60


class LoginWallError(Exception):
    """无码页要求登录态（未登录/登录失效时 JavDB 重定向到登录页）"""


def norm_code(c):
    m = re.match(r"^([A-Za-z]{2,6})[-_]?(\d{2,5})$", str(c or "").strip().replace("_", "-").upper())
    return f"{m.group(1)}-{int(m.group(2))}" if m else None


def code_from_name(fn):
    if not fn:
        return None
    s = re.sub(r"\.(mp4|mkv|avi|wmv|ts|iso|m4v|rmvb|mov)$", "", str(fn), flags=re.I)
    s = re.sub(r"[-_ ]?(UC|U|C|CD\d|[45]K|HD|FHD|SD|BD|VR|LEAK|uncensored|无码破解|中文字幕|字幕)$", "", s, flags=re.I)
    return norm_code(s)


def local_codes(cur):
    codes = set()
    for (c,) in cur.execute("SELECT javdb_code FROM javdb_info WHERE javdb_code IS NOT NULL AND javdb_code<>''"):
        n = norm_code(c)
        if n:
            codes.add(n)
    for (fn,) in cur.execute("SELECT file_name FROM videos WHERE file_name IS NOT NULL"):
        n = code_from_name(fn)
        if n:
            codes.add(n)
    return codes


# 优选评分统一收拢到 magnet_pref.py（与 collect_missing_magnets 同一套规则链）：
# 字幕(UC>C) > 破解类型(LTX > -U/-UC等破解 > 有码) > 1080p/4K > 体积(5-10GB, VR放宽)
from magnet_pref import magnet_score as score_magnet


def crawl_uncensored(page, actor_id):
    """抓取无码页作品：返回 [{code,title,mag}]；撞登录墙时抛 LoginWallError 交由 main 恢复"""
    out, seen = [], set()
    for p in range(1, MAX_PAGES + 1):
        url = f"{BASE}/actors/{actor_id}?sort_type=0" + (f"&page={p}" if p > 1 else "")
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        time.sleep(random.uniform(1.2, 2.2))
        if is_cloudflare_challenge_pw(page):
            time.sleep(12)
        html = page.content()
        # 逐页检查登录态：登录过期时中途页也会被重定向到登录页，
        # 旧逻辑只查第1页标题，中途失效会被当成"翻到末页"静默截断
        if is_login_page_pw(page) or "登入" in (page.title() or ""):
            raise LoginWallError(f"{actor_id} page={p}")
        items = re.findall(r'<a href="/v/([A-Za-z0-9]+)" class="box" title="([^"]*)">(.*?)</a>', html, re.S)
        if not items:
            break
        new = 0
        for href, title, body in items:
            m = re.search(r"<strong>([^<]+)</strong>", body)
            code = norm_code(m.group(1)) if m else None
            if not code:                      # 无番号作品（素人/无码常见）：从标题里再试一次
                code = norm_code(re.search(r"([A-Za-z]{2,6}[-_]?\d{2,5})", title or "").group(1)) \
                       if re.search(r"([A-Za-z]{2,6}[-_]?\d{2,5})", title or "") else None
            key = code or ("_" + href)
            if key in seen:
                continue
            seen.add(key)
            out.append({"code": code, "title": title[:70], "href": href,
                        "mag": ("含磁鏈" in body or "含中字磁鏈" in body)})
            new += 1
        print(f"   第 {p} 页 +{new}（累计 {len(out)}）", flush=True)
        if new == 0 or f"page={p+1}" not in html:
            break
    return out


def main():
    ap = argparse.ArgumentParser(description="抓取无码页作品清单（需登录）")
    ap.add_argument("actors", nargs="*")
    ap.add_argument("--db-path", default=DB_PATH)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--magnets", action="store_true",
                    help="只保留有磁链作品并抓取磁链（无磁链一律丢弃）")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    conn = sqlite3.connect(args.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    sql = "SELECT id,name,javdb_uncensored_id FROM actors WHERE javdb_uncensored_id IS NOT NULL AND javdb_uncensored_id<>''"
    if args.actors:
        ph = ",".join("?" * len(args.actors))
        sql += f" AND (name IN ({ph}) OR name_common IN ({ph}) OR name_traditional IN ({ph}))"
        rows = cur.execute(sql, tuple(args.actors) * 3).fetchall()
    else:
        rows = cur.execute(sql + " ORDER BY is_favorite DESC, movie_count DESC").fetchall()
    if args.limit:
        rows = rows[:args.limit]
    print(f"待抓取无码页的演员: {len(rows)} 位")

    local = local_codes(cur)
    magnet_cache_path = os.path.join(OUT_DIR, "uncensored_magnets.json")
    magnet_cache = {}
    if os.path.exists(magnet_cache_path):
        try:
            magnet_cache = json.load(open(magnet_cache_path))
        except Exception:
            magnet_cache = {}
    session = setup_playwright_session(use_proxy=False, headless=True,
                                       browser_name="msedge", profile_mode="persisted")
    if not session:
        print("[错误] 无法启动浏览器会话")
        return 1
    page = session["page"]
    mpage = session["context"].new_page()
    report_lines, summary = [], []
    try:
        for r in rows:
            print(f"\n=== {r['name']} (無碼页 {r['javdb_uncensored_id']}) ===", flush=True)
            works = None
            for login_try in range(2):   # 撞登录墙时：交互式登录恢复一次后重试该演员
                try:
                    works = crawl_uncensored(page, r["javdb_uncensored_id"])
                    break
                except LoginWallError as e:
                    if login_try == 1:
                        print(f"   [错误] 登录恢复后仍撞登录墙（{e}），跳过该演员", flush=True)
                        break
                    print(f"   [登录墙] {e}：关闭会话，弹有头窗口等待手动登录（最长30分钟）…", flush=True)
                    close_playwright_session(session)
                    if not interactive_login_recovery("msedge", False, BASE):
                        print("   [错误] 未完成手动登录，跳过该演员", flush=True)
                        break
                    session = setup_playwright_session(use_proxy=False, headless=True,
                                                       browser_name="msedge", profile_mode="persisted")
                    if not session:
                        print("   [错误] 登录后重建会话失败，跳过该演员", flush=True)
                        break
                    page = session["page"]
                    mpage = session["context"].new_page()   # 旧 context 已关闭，磁链页需重建
            if works is None:
                summary.append((r["name"], None, None, None))
                continue
            if args.magnets:
                keep = []
                for w in works:
                    if not w.get("mag"):
                        continue                      # 无磁链：直接丢弃（无意义）
                    href = w.get("href")
                    if not href:
                        continue
                    if href not in magnet_cache:
                        try:
                            mpage.goto(f"{BASE}/v/{href}", wait_until="domcontentloaded", timeout=45000)
                            time.sleep(random.uniform(0.8, 1.6))
                            mhtml = mpage.content()
                            mags, seen_m = [], set()
                            for blk in re.split(r'<div class="item ', mhtml)[1:]:
                                mm = re.search(r"btih:([a-fA-F0-9]{32,40})", blk)
                                if not mm:
                                    continue
                                h = mm.group(1).lower()
                                if h in seen_m:
                                    continue
                                seen_m.add(h)
                                dn = re.search(r'dn=([^"&\s]+)', blk)
                                link = f"magnet:?xt=urn:btih:{mm.group(1)}" + (f"&dn={dn.group(1)}" if dn else "")
                                tg = re.findall(r'<span class="tag[^"]*">([^<]+)</span>', blk)
                                sz = re.search(r'data-size="(\d+)"', blk)
                                nm = re.search(r'<span class="name">([^<]+)</span>', blk)
                                mags.append({"link": link, "name": nm.group(1) if nm else "",
                                             "tags": tg, "size_mb": int(sz.group(1)) if sz else 0})
                            magnet_cache[href] = mags
                            json.dump(magnet_cache, open(magnet_cache_path, "w"), ensure_ascii=False)
                        except Exception as e:
                            magnet_cache[href] = []
                    w["magnets"] = magnet_cache.get(href) or []
                    if w["magnets"]:
                        keep.append(w)
                works = keep
            have = [w for w in works if w["code"] and w["code"] in local]
            miss = [w for w in works if not (w["code"] and w["code"] in local)]
            nocode = [w for w in works if not w["code"]]
            summary.append((r["name"], len(works), len(have), len(miss)))
            report_lines.append(f"# {r['name']}（無碼：库外 {len(miss)} 部 / 共 {len(works)}）")
            for w in miss:
                if args.magnets:
                    best = sorted(w.get("magnets") or [], key=score_magnet, reverse=True)
                    if not best:
                        continue
                    gb = (best[0].get("size_mb") or 0) / 1024.0
                    hint = f"{w['code'] or '无番号'} | {gb:.1f}GB | {w['title'][:44]}"
                    report_lines.append(f"#   {hint}")
                    report_lines.append(best[0]["link"])
                else:
                    tag = "有磁链" if w["mag"] else "无磁链"
                    report_lines.append(f"   {str(w['code'] or '（无番号）'):<12} {tag}  {w['title'][:60]}")
            report_lines.append("")
    finally:
        close_playwright_session(session)

    print("\n" + "=" * 64)
    print(f"{'演员':<12} {'无码作品':>8} {'本地已有':>8} {'库外':>6}")
    for name, total, have, miss in summary:
        if total is None:
            print(f"{name:<12} {'（未抓取/需登录）':>8}")
        else:
            print(f"{name:<12} {total:>8} {have:>8} {miss:>6}")
    if report_lines and not args.dry_run:
        path = os.path.join(OUT_DIR, f"uncensored_works_{datetime.now():%Y%m%d}.txt")
        open(path, "w", encoding="utf-8").write("\n".join(report_lines))
        print(f"\n清单已写出: {path}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
