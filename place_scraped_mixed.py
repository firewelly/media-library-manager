#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 JavSP 刮削完成的暂存文件夹按演员归位、按 `<番号> <标题>` 重命名。

输入：/Volumes/Video/_scraped 与 /Volumes/Video/_scrape_in 下含 movie.json 的文件夹
输出：/Volumes/Video/JAV/<演员>/<番号> <标题>/
未刮削的文件夹统一移入 /Volumes/Video/JAV/#未知女优/。

默认干跑；--apply 执行。
"""
import glob
import json
import os
import re
import sqlite3
import sys

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'media_library.db')
JAV = '/Volumes/Video/JAV'
STAGES = ['/Volumes/Video/_scraped', '/Volumes/Video/_scrape_in']
UNSCRAPED_DEST = os.path.join(JAV, '#未知女优')
VIDEO_EXT = {'.mp4', '.avi', '.mkv', '.wmv', '.ts', '.mov', '.m4v', '.mpg', '.mpeg'}


def sanitize(name, limit=180):
    """清理非法字符并按 UTF-8 字节截断（SMB 单个文件名上限约 255 字节）"""
    name = re.sub(r'[\\/:*?"<>|]', ' ', name)
    name = re.sub(r'\s+', ' ', name).strip(' .')
    raw = name.encode('utf-8')
    if len(raw) > limit:
        name = raw[:limit].decode('utf-8', 'ignore').strip(' .')
    return name


def load_actor_map():
    """演员名 -> (目标文件夹名, 是否已存在)。结合 actors 表别名；不存在时用库内规范名新建。"""
    tops = [n for n in os.listdir(JAV)
            if os.path.isdir(os.path.join(JAV, n)) and not n.startswith(('#', '.', '_'))]
    conn = sqlite3.connect(f'file:{DB}?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    cache = {}

    def resolve(actress):
        if actress in cache:
            return cache[actress]
        variants = {actress}
        canonical = actress
        for r in conn.execute(
                'SELECT name, name_common, name_traditional, aliases FROM actors '
                'WHERE name=? OR name_common=? OR name_traditional=? OR aliases LIKE ?',
                (actress, actress, actress, '%' + actress + '%')):
            if r['name']:
                canonical = r['name']
            for k in ('name', 'name_common', 'name_traditional', 'aliases'):
                if r[k]:
                    variants.update(x.strip() for x in str(r[k]).replace('/', ',').replace(';', ',').split(','))
        hit = None
        for v in sorted(variants, key=len, reverse=True):
            for t in tops:
                if t == v or t.startswith(v) or v in t:
                    hit = t
                    break
            if hit:
                break
        cache[actress] = (hit or canonical, bool(hit))
        return cache[actress]

    return resolve


def main():
    apply_ = '--apply' in sys.argv
    resolve = load_actor_map()
    folders = []
    for stage in STAGES:
        for d in sorted(glob.glob(os.path.join(stage, '*'))):
            if os.path.isdir(d) and os.path.isfile(os.path.join(d, 'movie.json')):
                folders.append(d)
    print(f"{'执行' if apply_ else '干跑'}：{len(folders)} 个已刮削文件夹")
    moved = 0
    for d in folders:
        info = json.load(open(os.path.join(d, 'movie.json'), encoding='utf-8')).get('info', {})
        code = info.get('dvdid') or os.path.basename(d)
        title = sanitize(info.get('title') or '')
        acts = info.get('actress') or []
        actor = acts[0] if acts else None
        dest_actor = '#未知女优'
        if actor:
            dest_actor, _ = resolve(actor)
        newname = sanitize(f'{code} {title}'.strip())
        target = os.path.join(JAV, dest_actor, newname)
        print(f'  {os.path.basename(d)[:30]:30s} -> {dest_actor}/{newname[:60]}')
        if not apply_:
            continue
        os.makedirs(os.path.join(JAV, dest_actor), exist_ok=True)
        if os.path.exists(target):
            # 目标已存在：把文件并进去
            for name in os.listdir(d):
                s, t = os.path.join(d, name), os.path.join(target, name)
                if not os.path.exists(t):
                    os.rename(s, t)
            if not os.listdir(d):
                os.rmdir(d)
        else:
            os.rename(d, target)
        moved += 1
    print(f"\n{'完成' if apply_ else '干跑结束'}：归位 {moved}")

    # 未刮削项
    leftovers = []
    for stage in STAGES:
        for d in sorted(glob.glob(os.path.join(stage, '*'))):
            if not os.path.isdir(d):
                continue
            if os.path.isfile(os.path.join(d, 'movie.json')):
                continue
            videos = [n for n in os.listdir(d) if os.path.splitext(n)[1].lower() in VIDEO_EXT]
            if os.path.basename(d) == '_待识别' or any(os.path.isdir(os.path.join(d, n)) for n in os.listdir(d)):
                for sub in sorted(os.listdir(d)):
                    p = os.path.join(d, sub)
                    if os.path.isdir(p):
                        leftovers.append(p)
            elif videos:
                leftovers.append(d)
    print(f'\n未刮削待移入 #未知女优: {len(leftovers)} 个')
    for p in leftovers:
        print('  ', os.path.basename(p))
        if apply_:
            os.makedirs(UNSCRAPED_DEST, exist_ok=True)
            dst = os.path.join(UNSCRAPED_DEST, os.path.basename(p))
            if os.path.exists(dst):
                for name in os.listdir(p):
                    s, t = os.path.join(p, name), os.path.join(dst, name)
                    if not os.path.exists(t):
                        os.rename(s, t)
                if not os.listdir(p):
                    os.rmdir(p)
            else:
                os.rename(p, dst)
    print('\n完成' if apply_ else '\n干跑结束（--apply 执行）')


if __name__ == '__main__':
    main()
