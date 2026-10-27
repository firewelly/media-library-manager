#!/usr/bin/env python3
"""
normalize_timestamps.py — 时间字段存量数据统一迁移

库内规范(2026-10 定案):
  * 所有时间字段统一为 TEXT 'YYYY-MM-DD HH:MM:SS'(本地时区,无时区后缀)
  * 纯日期字段(birth_date / release_date)保持 'YYYY-MM-DD'
  * actors.debut_date 保持原始粒度(YYYY / YYYY-MM / YYYY-MM-DD),不迁移

转换规则(按值形态分桶,全部幂等,重跑 0 改动):
  videos.file_created_time   整数unix秒→本地文本;ISO-T→重排;微秒文本→截断;标准文本(本地)→不动
  videos.created_at          标准文本(CURRENT_TIMESTAMP 写的 UTC)→+时区修正;ISO-T/微秒(本地)→只重排
  videos.updated_at          同 created_at
  actors.last_crawled_at     整数→本地文本;标准文本(UTC)→+时区修正;ISO-T→重排
  javdb_info.release_date    '0000-00-00' → NULL

用法:
  python3 normalize_timestamps.py            # dry-run,只打印转换计划与样本
  python3 normalize_timestamps.py --apply    # 备份后执行迁移
  可选: --no-tz-shift  只统一格式,不做 UTC→本地 的时区修正
        --no-backfill  不回填 file_created_time 为 NULL 的行
        --db PATH      指定数据库路径(默认脚本同目录 media_library.db)
"""

import argparse
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone

FMT = "%Y-%m-%d %H:%M:%S"
STD_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
MIN_YEAR, MAX_YEAR = 2000, 2027


def classify(v):
    """把库里的值分桶: int / std / micro / isot / null / other"""
    if v is None:
        return "null"
    if isinstance(v, int):
        return "int" if 1_000_000_000 <= v <= 2_000_000_000 else "int_bad"
    if isinstance(v, float):
        return "int" if 1_000_000_000 <= v <= 2_000_000_000 else "int_bad"
    s = str(v)
    if STD_RE.match(s):
        return "std"
    if re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d+$", s):
        return "micro"
    if re.match(r"^\d{4}-\d{2}-\d{2}T", s):
        return "isot"
    return "other"


def parse_any(v):
    """尽力把任意形态解析成 naive datetime(本地时区语义);失败返回 None"""
    if isinstance(v, (int, float)) and 1_000_000_000 <= v <= 2_000_000_000:
        return datetime.fromtimestamp(v)
    s = str(v).strip().replace("T", " ").split(".")[0]
    # 依次尝试 秒/分/日 三种精度,兼容 'YYYY-MM-DD HH:MM:SS[.ffffff]' 等形态
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def shift_utc_to_local(dt):
    """把 naive UTC 时间转成本地时区 naive 时间"""
    return dt.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)


def out_of_range(dt):
    return not (MIN_YEAR <= dt.year <= MAX_YEAR)


def file_birthtime_text(path):
    """与 UI 导入路径一致的文件创建时间(birthtime 优先)"""
    try:
        st = os.stat(path)
        ts = st.st_birthtime if hasattr(st, "st_birthtime") else st.st_ctime
        return datetime.fromtimestamp(ts).strftime(FMT)
    except OSError:
        return None


def plan_field(conn, table, col, is_utc_std):
    """
    返回 (updates, skipped): updates=[(id, old, new)], skipped=[(id, old, reason)]
    is_utc_std: 该字段的标准文本桶是否按 UTC 处理(created_at/updated_at/last_crawled_at=True)
    """
    updates, skipped = [], []
    for rid, v in conn.execute(f"SELECT id, {col} FROM {table} WHERE {col} IS NOT NULL"):
        kind = classify(v)
        if kind in ("std",):
            if not is_utc_std:
                continue  # 本地标准文本,已达标
            dt = datetime.strptime(str(v), FMT)
            if out_of_range(dt):
                skipped.append((rid, v, "年份越界"))
                continue
            new = shift_utc_to_local(dt).strftime(FMT)
            if new != str(v):
                updates.append((rid, v, new))
        elif kind in ("micro", "isot"):
            dt = parse_any(v)
            if dt is None or out_of_range(dt):
                skipped.append((rid, v, "无法解析或年份越界"))
                continue
            updates.append((rid, v, dt.strftime(FMT)))
        elif kind == "int":
            dt = datetime.fromtimestamp(v)
            if out_of_range(dt):
                skipped.append((rid, v, "年份越界"))
                continue
            updates.append((rid, v, dt.strftime(FMT)))
        else:
            skipped.append((rid, v, "未知形态"))
    return updates, skipped


def main():
    ap = argparse.ArgumentParser(description="时间字段统一迁移(默认 dry-run)")
    ap.add_argument("--apply", action="store_true", help="实际执行(先自动备份)")
    ap.add_argument("--no-tz-shift", action="store_true",
                    help="只统一格式,标准文本不做 UTC→本地修正")
    ap.add_argument("--no-backfill", action="store_true",
                    help="不回填 file_created_time 为 NULL 的行")
    ap.add_argument("--db", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "media_library.db"))
    args = ap.parse_args()

    if not os.path.exists(args.db):
        sys.exit(f"数据库不存在: {args.db}")

    # 应用占用检测(只提示,不阻断;真正写入前还会拿写锁)
    try:
        r = subprocess.run(["pgrep", "-fl", "media_library"],
                           capture_output=True, text=True)
        if r.stdout.strip():
            print("⚠ 检测到疑似正在运行的应用进程,建议先退出再迁移:")
            for line in r.stdout.strip().splitlines()[:5]:
                print("   ", line.strip())
            if args.apply:
                sys.exit("已取消。请先关闭 Media Library 应用后重试。")
    except Exception:
        pass

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row

    # 时区修正防重跑:记录已完成 +8h 修正的字段,重跑时自动跳过
    conn.execute("""CREATE TABLE IF NOT EXISTS _ts_norm_meta (
                        field TEXT PRIMARY KEY, shifted_at TEXT)""")
    shifted_done = {r[0] for r in conn.execute("SELECT field FROM _ts_norm_meta")}
    conn.commit()

    # ---- 字段清单:(表, 列, 标准文本桶是否UTC) ----
    fields = [
        ("videos", "file_created_time", False),
        ("videos", "created_at", True),
        ("videos", "updated_at", True),
        ("actors", "last_crawled_at", True),
        ("actors", "created_at", True),
        ("actors", "updated_at", True),
        ("folders", "created_at", True),
        ("tags", "created_at", True),
        ("javdb_info", "created_at", True),
        ("javdb_info", "updated_at", True),
        ("video_actors", "created_at", True),
        ("javdb_tags", "created_at", True),
        ("javdb_info_tags", "created_at", True),
    ]
    if args.no_tz_shift:
        fields = [(t, c, False) for (t, c, _) in fields]
    else:
        fields = [(t, c, utc and f"{t}.{c}" not in shifted_done)
                  for (t, c, utc) in fields]

    total_updates = 0
    all_skipped = []
    print(f"=== dry-run 转换计划  (db: {args.db}) ===\n")

    for table, col, is_utc in fields:
        updates, skipped = plan_field(conn, table, col, is_utc)
        all_skipped += [(table, col, *s) for s in skipped]
        total_updates += len(updates)

        # 现状分桶
        buckets = {}
        for (v,) in conn.execute(f"SELECT {col} FROM {table} WHERE {col} IS NOT NULL"):
            buckets[classify(v)] = buckets.get(classify(v), 0) + 1
        null_n = conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {col} IS NULL").fetchone()[0]

        print(f"[{table}.{col}]  现有: {dict(sorted(buckets.items()))} null={null_n}")
        print(f"  → 将转换 {len(updates)} 行"
              + ("  (含 UTC→本地 时区修正)" if is_utc else "")
              + (";跳过 " + str(len(skipped)) if skipped else ""))
        for rid, old, new in updates[:5]:
            print(f"    id={rid}: {old!r} → {new!r}")
        if len(updates) > 5:
            print(f"    ... 共 {len(updates)} 行")
        print()

    # javdb_info.release_date 无效值
    n_zero = conn.execute(
        "SELECT COUNT(*) FROM javdb_info WHERE release_date = '0000-00-00'").fetchone()[0]
    if n_zero:
        print(f"[javdb_info.release_date] '0000-00-00' → NULL: {n_zero} 行\n")
        total_updates += n_zero

    # file_created_time NULL 回填计划
    if not args.no_backfill:
        nulls = conn.execute(
            "SELECT id, file_path FROM videos WHERE file_created_time IS NULL").fetchall()
        fillable, unfilled = [], []
        for r in nulls:
            t = file_birthtime_text(r["file_path"])
            (fillable if t else unfilled).append((r["id"], r["file_path"], t))
        print(f"[videos.file_created_time 回填] NULL 共 {len(nulls)} 行:"
              f" 本地文件可回填 {len(fillable)} 行, 路径不可达保持 NULL {len(unfilled)} 行")
        for rid, path, t in fillable[:5]:
            print(f"    id={rid}: {os.path.basename(path)[:40]!r} → {t!r}")
        print()
        total_updates += len(fillable)
    else:
        fillable = []

    if all_skipped:
        print(f"⚠ 跳过 {len(all_skipped)} 行(无法解析/越界/未知形态),样本:")
        for table, col, rid, old, reason in all_skipped[:10]:
            print(f"    {table}.{col} id={rid}: {old!r} ({reason})")
        print()

    # 时区修正抽查:待修正字段里最新的一行,换算后应与当前钟表接近
    if not args.no_tz_shift:
        pending = [(t, c) for (t, c, utc) in fields if utc]
        if pending:
            pt, pc = pending[0]
            row = conn.execute(
                f"""SELECT {pc} FROM {pt}
                    WHERE {pc} GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9] [0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                    ORDER BY {pc} DESC LIMIT 1""").fetchone()
            if row:
                dt = datetime.strptime(row[0], FMT)
                shifted = shift_utc_to_local(dt).strftime(FMT)
                print("=== 时区修正抽查 ===")
                print(f"  [{pt}.{pc}] 最新值(按 UTC 理解): {row[0]}")
                print(f"  修正后: {shifted}")
                print(f"  当前本地钟表时间: {datetime.now().strftime(FMT)}")
                print("  (若该行是最近写入的,修正后应更接近当前钟表时间)\n")

    print(f"=== 合计将改动 {total_updates} 行 ===")

    if not args.apply:
        print("dry-run 结束,未写库。确认无误后加 --apply 执行。")
        return

    # ---- 备份 ----
    backup = args.db[:-3] if args.db.endswith(".db") else args.db
    backup = f"{backup}_backup_{datetime.now():%Y%m%d_%H%M%S}_pre_ts_norm.db"
    print(f"备份中 → {backup}")
    src = sqlite3.connect(args.db)
    dst = sqlite3.connect(backup)
    with dst:
        src.backup(dst)
    dst.close()
    src.close()
    print("备份完成")

    # ---- 执行 ----
    conn = sqlite3.connect(args.db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        changed = 0
        for table, col, is_utc in fields:
            updates, _ = plan_field(conn, table, col, is_utc)
            conn.executemany(
                f"UPDATE {table} SET {col} = ? WHERE id = ?",
                [(new, rid) for rid, _old, new in updates])
            changed += len(updates)
            print(f"[{table}.{col}] 已更新 {len(updates)} 行")

        cur = conn.execute(
            "UPDATE javdb_info SET release_date = NULL WHERE release_date = '0000-00-00'")
        changed += cur.rowcount
        print(f"[javdb_info.release_date] '0000-00-00'→NULL {cur.rowcount} 行")

        if fillable:
            conn.executemany(
                "UPDATE videos SET file_created_time = ? WHERE id = ?",
                [(t, rid) for rid, _p, t in fillable])
            changed += len(fillable)
            print(f"[videos.file_created_time] NULL 回填 {len(fillable)} 行")

        conn.commit()
        # 记录已完成时区修正的字段,防止未来重跑时二次偏移
        for table, col, was_utc in fields:
            if was_utc:
                conn.execute(
                    "INSERT OR REPLACE INTO _ts_norm_meta (field, shifted_at) VALUES (?, ?)",
                    (f"{table}.{col}", datetime.now().strftime(FMT)))
        conn.commit()
        print(f"\n迁移完成,共改动 {changed} 行。")
    except Exception as e:
        conn.rollback()
        sys.exit(f"迁移失败已回滚: {e}")
    finally:
        conn.close()

    # ---- 验证 ----
    conn = sqlite3.connect(args.db)
    print("\n=== 迁移后验证 ===")
    ok = True
    for table, col, _ in fields:
        bad = conn.execute(
            f"""SELECT COUNT(*) FROM {table}
                WHERE {col} IS NOT NULL
                  AND CAST({col} AS TEXT) NOT GLOB
                      '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9] [0-9][0-9]:[0-9][0-9]:[0-9][0-9]'"""
        ).fetchone()[0]
        status = "OK" if bad == 0 else f"仍有 {bad} 行异常!"
        ok = ok and bad == 0
        print(f"  {table}.{col}: {status}")
    zero = conn.execute(
        "SELECT COUNT(*) FROM javdb_info WHERE release_date = '0000-00-00'").fetchone()[0]
    print(f"  javdb_info.release_date 零值残留: {zero}")
    print("\n全部通过 ✅" if ok and zero == 0 else "\n存在异常,请检查 ⚠️")


if __name__ == "__main__":
    main()
