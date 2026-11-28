#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
演员页面反查工具
================
给定番号，搜索 JavDB 打开作品详情页，打印演员表及其 /actors/ 链接；
可选 --check <actor_url> 同时打开该演员页打印页面标题（用于核对
actors.profile_url 是否指向正确的演员）。

用法:
    python3 verify_actor_page.py MVSD-710
    python3 verify_actor_page.py MVSD-710 --check https://javdb.com/actors/RdEb4
"""

import argparse
import sys

from config import get_javdb_base_url
from javdb_crawler_single import (
    setup_playwright_session,
    close_playwright_session,
    is_logged_in_pw,
    wait_for_manual_login_pw,
    dismiss_age_confirmation_pw,
    search_video_by_code_pw,
    random_delay,
)


def main():
    parser = argparse.ArgumentParser(description='反查番号详情页的演员表及演员主页链接')
    parser.add_argument('code', help='番号，如 MVSD-710')
    parser.add_argument('--check', dest='check_url', default='', help='附带核对的演员页URL')
    parser.add_argument('--headless', action='store_true', help='无头模式')
    args = parser.parse_args()

    session = setup_playwright_session(use_proxy=True, headless=args.headless,
                                       browser_name='msedge', profile_mode='persisted')
    try:
        page = session['page']
        base_url = get_javdb_base_url(True)
        dismiss_age_confirmation_pw(page, timeout_seconds=10)

        if not is_logged_in_pw(page):
            print('>> 未登录，请在浏览器中登录（不要刷新页面），等待最长180秒...', flush=True)
            page.goto(base_url, wait_until='domcontentloaded', timeout=60000)
            wait_for_manual_login_pw(page, timeout_seconds=180)

        detail = search_video_by_code_pw(page, args.code, base_url)
        if not detail:
            print(f'!! 未搜到 {args.code}')
            return
        print(f'详情页: {detail}')
        page.goto(detail, wait_until='domcontentloaded', timeout=60000)
        random_delay(1, 2)
        title = page.title()
        print(f'页面标题: {title}')

        cast = page.evaluate("""
            () => {
              const out = [];
              const anchors = Array.from(document.querySelectorAll(
                ".panel-block a[href*='/actors/'], .movie-panel-info a[href*='/actors/']"));
              for (const a of anchors) {
                out.push({name: (a.textContent||'').trim(), href: a.href});
              }
              return out;
            }
        """)
        print('演员表:')
        seen = set()
        for c in cast:
            key = (c['name'], c['href'])
            if key in seen:
                continue
            seen.add(key)
            print(f"  - {c['name']}  {c['href']}")

        if args.check_url:
            random_delay(1, 2)
            page.goto(args.check_url, wait_until='domcontentloaded', timeout=60000)
            print(f'--check 页面: {args.check_url}')
            print(f'页面标题: {page.title()}')
    finally:
        close_playwright_session(session)


if __name__ == '__main__':
    sys.exit(main())
