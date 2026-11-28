#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""收藏演员归位 usr 库 + 同演员异体名文件夹合并。

规则（用户定）：
  - merge.conf 每行第一列 = 规范名（目标文件夹名），其余为别名；
  - conf 未覆盖的组用 DB actors.name；
  - 收藏演员（actors.is_favorite）名下的 JAV 目录整目录并入 usr；
  - 非收藏演员在 JAV 内部合并到规范名目录；
  - 目标侧若已有同演员目录，沿用其现有目录名（保证一个演员一个文件夹）。

分类：
  A: JAV/<src>/  -> usr/<dst>/   （收藏演员搬库）
  B: JAV/<src>/  -> JAV/<dst>/   （库内合并/改名）

同名作品文件夹冲突：文件级比对——
  视频大小一致 → 删源副本；不一致 → 保留更大的一份（被弃文件进 #recycle）；
  metadata 目标已有 → 删源；目标没有 → 并入；子目录目标有 → 只并入差异。
DB 记录同步：moved/replaced 改路径（source_folder 库标记 JAV<->usr 同步），
deleted 删记录（先导出备份 JSON，仿 merge_videos.py 惯例）。

注意（NFC/NFD）：SMB listdir 返回 NFD、JSON/DB 多为 NFC，所有"路径当键"
的比对一律走 variants() 双形式（见 smb-path-nfc-nfd-key-matching 教训）。

用法:
  python3 organize_favorites.py              # 干跑
  python3 organize_favorites.py --apply      # 执行
  python3 organize_favorites.py --only=a     # 只跑 A（收藏搬 usr）
  python3 organize_favorites.py --only=b     # 只跑 B（JAV 内合并）
"""
import datetime
import json
import os
import sqlite3
import sys
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, 'media_library.db')
CONF = os.path.join(HERE, 'merge.conf')
JAV = '/Volumes/Video/JAV'
USR = '/Volumes/Video/usr'
RECYCLE = '/Volumes/Video/#recycle'
BACKUP_DIR = os.path.join(HERE, 'results')
VIDEO_EXT = {'.mp4', '.avi', '.mkv', '.wmv', '.ts', '.mov', '.m4v', '.mpg', '.mpeg', '.flv', '.webm'}
NOW = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
TS = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
RECYCLE_DIR = os.path.join(RECYCLE, f'organize_favorites_{TS}')

apply_mode = False


def nfc(s):
    return unicodedata.normalize('NFC', s or '')


def nfd(s):
    return unicodedata.normalize('NFD', s or '')


def variants(s):
    return [s, nfc(s), nfd(s)]


def find_dir(path):
    """按 NFC 归一化解析磁盘上实际存在的目录形式；不存在则原样返回"""
    if os.path.isdir(path):
        return path
    parent, base = os.path.split(path)
    if os.path.isdir(parent):
        for n in os.listdir(parent):
            if nfc(n) == nfc(base):
                return os.path.join(parent, n)
    return path


def find_file(path):
    if os.path.exists(path):
        return path
    parent, base = os.path.split(path)
    if os.path.isdir(parent):
        for n in os.listdir(parent):
            if nfc(n) == nfc(base):
                return os.path.join(parent, n)
    return path


def list_dir(base):
    if not os.path.isdir(base):
        return []
    return [n for n in os.listdir(base)
            if os.path.isdir(os.path.join(base, n)) and not n.startswith(('#', '.', '_'))]


def recycle_path(name):
    """回收站内不冲突的目标路径"""
    dst = os.path.join(RECYCLE_DIR, name)
    if not os.path.exists(dst):
        return dst
    base, ext = os.path.splitext(name)
    c = 1
    while os.path.exists(dst):
        dst = os.path.join(RECYCLE_DIR, f'{base}_{c}{ext}')
        c += 1
    return dst


# ---------------------------------------------------------------- 映射构建
def load_conf():
    """merge.conf: 第一列=规范名。返回 alias2canon（NFC 键，含规范名自身）"""
    alias2canon = {}
    for line in open(CONF, encoding='utf-8'):
        line = line.rstrip('\n').strip()
        if not line or line.startswith('#'):
            continue
        parts = [p.strip() for p in line.split('\t') if p.strip()]
        if parts:
            canon = nfc(parts[0])
            alias2canon.setdefault(canon, canon)
            for a in parts[1:]:
                alias2canon.setdefault(nfc(a), canon)
    return alias2canon


def load_db_actors(conn):
    """DB 别名 -> 规范名（actors.name）；收藏演员规范名集合。全部 NFC 键。"""
    alias2name, fav_names = {}, set()
    for row in conn.execute('SELECT name, name_common, name_traditional, aliases, is_favorite FROM actors'):
        name, fav = row['name'], row['is_favorite']
        vs = set()
        for k in ('name', 'name_common', 'name_traditional', 'aliases'):
            if row[k]:
                vs.update(x.strip() for x in str(row[k]).replace('/', ',').replace(';', ',').split(',') if x.strip())
        if fav:
            fav_names.add(nfc(name))
        for v in vs:
            alias2name.setdefault(nfc(v), nfc(name))
        alias2name.setdefault(nfc(name), nfc(name))
    return alias2name, fav_names


def build_plan(conn):
    """生成 A/B 两类搬运清单。

    A: [(src, dst, basis)]      JAV/<src> -> usr/<dst>
    B: [(dst, [src, ...])]      JAV 内合并；dst 可能不在 srcs 里（改名场景）
    """
    alias2canon = load_conf()
    alias2db, fav_names = load_db_actors(conn)
    jav_dirs = list_dir(JAV)
    usr_by_nfc = {}
    for u in list_dir(USR):
        usr_by_nfc.setdefault(nfc(u), u)

    def resolve(name):
        """目录名 -> (target, db_name, is_fav, basis)"""
        cd = nfc(name)
        canon = alias2canon.get(cd)
        dbn = alias2db.get(cd) or (alias2db.get(canon) if canon else None)
        is_fav = bool(dbn and dbn in fav_names) or bool(canon and canon in fav_names)
        target = canon or dbn or cd
        basis = 'conf' if canon else ('db' if dbn else 'as-is')
        return target, dbn, is_fav, basis

    def usr_target(target, dbn):
        """usr 侧已有同演员目录则沿用其名，避免新建重复目录"""
        if nfc(target) in usr_by_nfc:
            return target
        if dbn:
            for alias, nm in alias2db.items():
                if nm == dbn and alias in usr_by_nfc:
                    return usr_by_nfc[alias]
        return target

    plan_a, b_groups = [], {}
    for d in jav_dirs:
        target, dbn, is_fav, basis = resolve(d)
        if is_fav:
            plan_a.append((d, usr_target(target, dbn), basis))
        else:
            b_groups.setdefault(target, []).append(d)

    # B 类范围收紧：只做多目录合并 + conf 明确授权的改名；
    # DB-only 的单目录改名（多为艺名变更/规范名归属）不在用户要求内，跳过
    plan_b = []
    for t, ds in sorted(b_groups.items()):
        if len(ds) > 1:
            plan_b.append((t, sorted(ds)))
        elif nfc(ds[0]) != t and nfc(ds[0]) in alias2canon:
            plan_b.append((t, ds))  # conf 授权的异名单目录改名
    return plan_a, plan_b


# ---------------------------------------------------------------- DB 记录
def db_rows_under(conn, prefix):
    """某目录前缀下的视频记录（substr 精确前缀，双形式），返回 dict 列表"""
    out, seen = [], set()
    pfx = prefix.rstrip('/') + '/'
    for pv in variants(pfx):
        for r in conn.execute(
                'SELECT id, file_path, nas_path, source_folder, file_name FROM videos '
                'WHERE substr(file_path,1,?)=? OR substr(nas_path,1,?)=?',
                (len(pv), pv, len(pv), pv)):
            if r['id'] not in seen:
                seen.add(r['id'])
                out.append(dict(r))
    return out


def db_record_at(conn, folder, basename):
    """目标文件夹下同名文件的记录"""
    pfx = folder.rstrip('/') + '/'
    for pv in variants(pfx):
        for r in conn.execute(
                'SELECT id, file_path, nas_path, source_folder, file_name FROM videos '
                'WHERE (substr(file_path,1,?)=? OR substr(nas_path,1,?)=?) AND file_name=?',
                (len(pv), pv, len(pv), pv, basename)):
            return dict(r)
    return None


def stash_backup_row(conn, backup_rows, vid):
    """删除前把整行存内存（导出必须在 DELETE 之前，否则查不到）"""
    if vid in backup_rows:
        return
    row = conn.execute('SELECT * FROM videos WHERE id=?', (vid,)).fetchone()
    if row:
        cols = [c[1] for c in conn.execute('PRAGMA table_info(videos)').fetchall()]
        backup_rows[vid] = {c: row[i] for i, c in enumerate(cols) if c != 'thumbnail_data'}


def export_backup(backup_rows):
    if not backup_rows:
        return None
    os.makedirs(BACKUP_DIR, exist_ok=True)
    path = os.path.join(BACKUP_DIR, f'favorites_merge_backup_{TS}.json')
    with open(path, 'w', encoding='utf-8') as f:
        json.dump([backup_rows[k] for k in sorted(backup_rows)], f, ensure_ascii=False, indent=1, default=str)
    return path


def update_paths(conn, vid, old_path, new_path, marker_pairs, backup_rows=None, stats=None):
    """记录改路径：file_path/nas_path 换新，source_folder 按库标记语义处理。

    marker_pairs: [(旧库根, 新库根)]——A 类 [(JAV, USR)]，B 类 [(JAV, JAV)]（不动）。
    目标路径已被其他记录占用（幽灵/重复）→ 先 stash+删占用者，防 UNIQUE 撞。
    """
    for ov in variants(new_path):
        clash = conn.execute('SELECT id, file_path FROM videos WHERE (file_path=? OR nas_path=?) AND id<>?',
                             (ov, ov, vid)).fetchone()
        if clash:
            exists_real = os.path.exists(clash['file_path'] or '')
            if backup_rows is not None:
                stash_backup_row(conn, backup_rows, clash['id'])
            conn.execute('DELETE FROM videos WHERE id=?', (clash['id'],))
            if stats is not None:
                stats['lines'].append(f'    [占用清理] id={clash["id"]} -> {ov[-55:]} ({"" if exists_real else "幽灵"}记录)')
                stats['db_updated'] += 1
            break
    row = conn.execute('SELECT source_folder FROM videos WHERE id=?', (vid,)).fetchone()
    sf = row['source_folder'] if row else None
    # source_folder 语义（借鉴 db_apply_jav_to_usr_move）：
    #   位于旧作品目录内 → 换新目录；等于旧库根（库标记）→ 换新库根；其它不动
    new_sf = sf
    if sf:
        for ov in variants(old_path):
            if sf == ov:
                new_sf = new_path
                break
            if sf.startswith(ov.rstrip('/') + '/'):
                new_sf = new_path
                break
        else:
            for marker_old, marker_new in marker_pairs:
                if sf in variants(marker_old):
                    new_sf = marker_new
                    break
    conn.execute('UPDATE videos SET file_path=?, nas_path=?, file_name=?, source_folder=?, updated_at=? WHERE id=?',
                 (new_path, new_path, os.path.basename(new_path), new_sf, NOW, vid))


# ---------------------------------------------------------------- 合并
def merge_work_dir(src_dir, dst_dir, report):
    """把源作品文件夹并入目标作品文件夹（文件级）。

    返回 actions: [(op, src_file, dst_file_or_None)]，op ∈ moved/deleted/replaced
    （kept 的 metadata 不产生 action；apply 时直接落盘 + 记录）
    """
    actions = []
    for name in sorted(os.listdir(src_dir)):
        s = os.path.join(src_dir, name)
        if os.path.isdir(s):
            d = find_file(os.path.join(dst_dir, name))
            if d and os.path.exists(d) and not os.path.isdir(d):
                # 目标同名是文件 → 回收后再整目录并入
                report.append(f'    目标同名文件回收: {name}')
                if apply_mode:
                    os.rename(d, recycle_path(name))
                    os.rename(s, os.path.join(dst_dir, name))
                actions.append(('moved', s, os.path.join(dst_dir, name)))
                continue
            if d and os.path.isdir(d):
                for sub in sorted(os.listdir(s)):
                    ss, dd = os.path.join(s, sub), os.path.join(d, sub)
                    if not os.path.exists(dd):
                        report.append(f'    子目录并入: {name}/{sub}')
                        if apply_mode:
                            os.rename(ss, dd)
                        actions.append(('moved', ss, dd))
                continue
            report.append(f'    子目录并入: {name}/ (整目录)')
            if apply_mode:
                os.rename(s, os.path.join(dst_dir, name))
            actions.append(('moved', s, os.path.join(dst_dir, name)))
            continue
        ext = os.path.splitext(name)[1].lower()
        d = find_file(os.path.join(dst_dir, name))
        if d and os.path.exists(d):
            if ext not in VIDEO_EXT:
                report.append(f'    冗余 metadata 删源: {name}')
                actions.append(('deleted', s, d))
                if apply_mode:
                    os.rename(s, recycle_path(name))
                continue
            if os.path.getsize(s) == os.path.getsize(d):
                report.append(f'    重复副本删源: {name} ({os.path.getsize(s)}B)')
                actions.append(('deleted', s, d))
                if apply_mode:
                    os.rename(s, recycle_path(name))
                continue
            if os.path.getsize(s) > os.path.getsize(d):
                report.append(f'    源更大覆盖目标: {name} (源{os.path.getsize(s)} > 目标{os.path.getsize(d)})')
                actions.append(('replaced', s, d))
                if apply_mode:
                    os.rename(d, recycle_path(name))
                    os.rename(s, d)
            else:
                report.append(f'    目标更大删源: {name} (目标{os.path.getsize(d)} > 源{os.path.getsize(s)})')
                actions.append(('deleted', s, d))
                if apply_mode:
                    os.rename(s, recycle_path(name))
            continue
        report.append(f'    并入: {name}')
        if apply_mode:
            os.rename(s, os.path.join(dst_dir, name))
        actions.append(('moved', s, os.path.join(dst_dir, name)))
    return actions


def sync_merge_db(conn, src_work, dst_work, actions, marker_pairs, stats, backup_rows):
    """冲突并入后的 DB 同步（仅 apply）"""
    src_rows = db_rows_under(conn, src_work)
    by_base = {}
    for r in src_rows:
        by_base.setdefault(nfc(os.path.basename(r['file_path'])), r)
    for op, s, d in actions:
        row = by_base.get(nfc(os.path.basename(s)))
        if not row:
            continue
        if op in ('moved', 'replaced'):
            update_paths(conn, row['id'], s, d, marker_pairs, backup_rows, stats)
            stats['db_updated'] += 1
            if op == 'replaced':
                old = db_record_at(conn, os.path.dirname(d), os.path.basename(d))
                # 旧记录指向已被回收的目标旧文件 → 删（但排除刚改好的这条）
                if old and old['id'] != row['id'] and not os.path.exists(old['file_path'] or ''):
                    stash_backup_row(conn, backup_rows, old['id'])
                    conn.execute('DELETE FROM videos WHERE id=?', (old['id'],))
        elif op == 'deleted':
            keep = db_record_at(conn, os.path.dirname(d), os.path.basename(d)) if d else None
            if keep and keep['id'] != row['id']:
                stash_backup_row(conn, backup_rows, row['id'])
                conn.execute('DELETE FROM videos WHERE id=?', (row['id'],))
            elif d:
                # 目标文件无记录 → 源记录改指目标文件
                update_paths(conn, row['id'], s, d, marker_pairs, backup_rows, stats)
                stats['db_updated'] += 1


def move_actor_dir(conn, src_base, dst_base, src_name, dst_name, stats, backup_rows):
    """把 <src_base>/<src_name>/ 并入 <dst_base>/<dst_name>/（含 DB 同步）"""
    src_actor = find_dir(os.path.join(src_base, src_name))
    if not os.path.isdir(src_actor):
        return
    dst_actor = find_dir(os.path.join(dst_base, dst_name))
    if not os.path.isdir(dst_actor):
        stats['dst_created'].append(f'{dst_base}/{dst_name}')
        if apply_mode:
            os.makedirs(dst_actor, exist_ok=True)
        else:
            dst_actor = os.path.join(dst_base, dst_name)
    dst_lib_marker = dst_base  # usr 或 JAV（库标记语义）
    marker_pairs = [(src_base, dst_base)]

    for w in sorted(os.listdir(src_actor)):
        src_work = os.path.join(src_actor, w)
        if not os.path.isdir(src_work):
            # 演员目录下的散文件：并入目标演员目录（同名冲突保留目标）
            dst_f = find_file(os.path.join(dst_actor, w))
            if dst_f and os.path.exists(dst_f):
                if apply_mode:
                    os.rename(src_work, recycle_path(w))
                stats['lines'].append(f'  [散文件删源] {w[:50]}')
                continue
            stats['lines'].append(f'  [散文件并入] {w[:50]}')
            if apply_mode:
                os.rename(src_work, os.path.join(dst_actor, w))
            continue
        dst_work = find_file(os.path.join(dst_actor, w))
        if dst_work and os.path.isdir(dst_work):
            stats['conflicts'] += 1
            stats['lines'].append(
                f'  [冲突并入] {src_base}/{src_name}/{w[:45]} -> {dst_base}/{dst_name}/{w[:45]}')
            actions = merge_work_dir(src_work, dst_work, stats['lines'])
            if apply_mode:
                sync_merge_db(conn, src_work, dst_work, actions, marker_pairs, stats, backup_rows)
                if not os.listdir(src_work):
                    os.rmdir(src_work)
        else:
            if dst_work and os.path.exists(dst_work):
                # 目标同名是文件（历史怪文件，如误命名的 NFO）→ 移入回收站后整搬
                stats['lines'].append(
                    f'  [怪文件回收] {dst_work[-60:]} (文件 {os.path.getsize(dst_work)}B)')
                if apply_mode:
                    os.rename(dst_work, recycle_path(w))
            dst_work_new = os.path.join(dst_actor, w)
            dst_work_new = os.path.join(dst_actor, w)
            stats['lines'].append(f'  [整搬] {src_base}/{src_name}/{w[:48]} -> {dst_base}/{dst_name}/{w[:42]}')
            if apply_mode:
                os.rename(src_work, dst_work_new)
                for r in db_rows_under(conn, src_work):
                    update_paths(conn, r['id'], src_work, dst_work_new, marker_pairs, backup_rows, stats)
                    stats['db_updated'] += 1

    if apply_mode and not os.listdir(src_actor):
        os.rmdir(src_actor)
        stats['actor_dirs_removed'] += 1


# ---------------------------------------------------------------- main
def main():
    global apply_mode
    apply_mode = '--apply' in sys.argv
    only = None
    for a in sys.argv[1:]:
        if a.startswith('--only='):
            only = {x.strip().lower() for x in a.split('=', 1)[1].split(',') if x.strip()}

    conn = sqlite3.connect(DB, timeout=60)
    conn.row_factory = sqlite3.Row
    if apply_mode:
        os.makedirs(RECYCLE_DIR, exist_ok=True)

    plan_a, plan_b = build_plan(conn)
    stats = {'lines': [], 'work_dirs': 0, 'conflicts': 0, 'db_updated': 0,
             'actor_dirs_removed': 0, 'dst_created': []}
    backup_rows = {}

    print(f"{'执行' if apply_mode else '干跑'}：A 类 {len(plan_a)} 个目录, B 类 {len(plan_b)} 组")

    if (not only or 'a' in only) and plan_a:
        print('\n=== A 类: 收藏演员 JAV -> usr ===')
        for src, dst, basis in plan_a:
            print(f'  {src} -> usr/{dst} [{basis}]')
        print()
        for src, dst, basis in plan_a:
            move_actor_dir(conn, JAV, USR, src, dst, stats, backup_rows)

    if (not only or 'b' in only) and plan_b:
        print('\n=== B 类: JAV 内部合并 ===')
        for dst, srcs in plan_b:
            print(f'  [{dst}] <- {srcs}')
        print()
        for dst, srcs in plan_b:
            for src in srcs:
                if nfc(src) == nfc(dst):
                    continue  # 主目录自身不动
                move_actor_dir(conn, JAV, JAV, src, dst, stats, backup_rows)

    if apply_mode:
        bp = export_backup(backup_rows)
        if bp:
            print(f'\n删除记录备份: {len(backup_rows)} 条 -> {os.path.basename(bp)}')
        conn.commit()
        print(f"DB 提交: 改路径 {stats['db_updated']} 条, 删记录 {len(backup_rows)} 条, "
              f"移除源目录 {stats['actor_dirs_removed']} 个")
    else:
        print(f"\n汇总: 作品/散文件操作 {len(stats['lines'])} 行, 冲突并入 {stats['conflicts']} 个, "
              f"新建目标目录 {len(stats['dst_created'])} 个")
        print('干跑结束（--apply 执行）')
    conn.close()

    # 明细落盘留档
    os.makedirs(BACKUP_DIR, exist_ok=True)
    logp = os.path.join(BACKUP_DIR, f'organize_favorites_{TS}.log')
    with open(logp, 'w', encoding='utf-8') as f:
        f.write('\n'.join(stats['lines']))
    print(f'明细日志: results/organize_favorites_{TS}.log')


if __name__ == '__main__':
    main()
