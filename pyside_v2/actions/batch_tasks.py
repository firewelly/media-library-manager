# -*- coding: utf-8 -*-
"""
批量任务动作（原生 PySide6，替代 Tk 桥接）。

所有深度依赖 Tk GUI 的菜单功能在此用底层 manager + TaskRunnerDialog 重写。
不走 gui_adapter 桥接，直接调 utils.* 的 manager。
"""

import os
import sqlite3
from datetime import datetime

from pyside_v2.dialogs.task_runner import TaskRunnerDialog


# =====================================================================
# 辅助：获取在线活跃文件夹
# =====================================================================
def _get_online_folders(core):
    """返回活跃且在线的文件夹列表。"""
    core.cursor.execute("SELECT folder_path, folder_type FROM folders WHERE is_active = 1")
    rows = core.cursor.fetchall()
    return [(fp, ft) for fp, ft in rows if fp and os.path.exists(fp)]


# =====================================================================
# 扫描媒体文件
# =====================================================================
def scan_media(main_window):
    """扫描活跃文件夹，导入新视频。"""
    core = main_window.core
    folders = _get_online_folders(core)
    if not folders:
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.information(main_window, "提示", "没有在线的活跃文件夹")
        return

    video_exts = {'.mp4', '.avi', '.mkv', '.mov', '.wmv', '.flv', '.webm', '.m4v',
                  '.3gp', '.ts', '.mts', '.m2ts'}

    def task(progress_cb, log_cb, cancel_cb):
        # 收集所有视频
        log_cb("收集视频文件…")
        all_files = []
        for fp, ft in folders:
            if cancel_cb():
                return "已取消"
            for root, dirs, files in os.walk(fp):
                for f in files:
                    if any(f.lower().endswith(e) for e in video_exts):
                        all_files.append((os.path.join(root, f), ft))
        log_cb(f"共 {len(all_files)} 个视频文件")

        if not all_files:
            return "未找到视频文件"

        added = skipped = updated = 0
        total = len(all_files)
        for i, (fpath, ft) in enumerate(all_files):
            if cancel_cb():
                log_cb("用户取消")
                break
            try:
                r = core.add_video_to_db_optimized(fpath, ft)
                if r == 'added':
                    added += 1
                elif r == 'updated':
                    updated += 1
                else:
                    skipped += 1
            except Exception:
                skipped += 1

            if (i + 1) % 200 == 0 or i == total - 1:
                pct = int((i + 1) / total * 100)
                progress_cb(pct, f"扫描 {i+1}/{total}: 新增{added} 跳过{skipped}")
                core.conn.commit()
                # 日志降频：每 200 条记一次汇总，不逐条记
                log_cb(f"  [{i+1}/{total}] 新增:{added} 跳过:{skipped}")

        core.conn.commit()
        return f"扫描完成：新增 {added}，更新 {updated}，跳过 {skipped}（共 {total}）"

    TaskRunnerDialog.run(main_window, "扫描媒体文件", task,
                         on_done=main_window.load_videos)


# =====================================================================
# 综合媒体库更新
# =====================================================================
def comprehensive_update(main_window):
    """全量更新：新增 + 删失踪 + 更新MD5。"""
    core = main_window.core
    folders = _get_online_folders(core)
    if not folders:
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.information(main_window, "提示", "没有在线的活跃文件夹")
        return

    def task(progress_cb, log_cb, cancel_cb):
        # 用 fast_smart_media_updater（纯函数，已在 SmartUpdateDialog 验证）
        import fast_smart_media_updater as fsu
        folder_paths = [fp for fp, _ in folders]

        def fsu_progress(msg):
            log_cb(msg)

        log_cb(f"开始综合更新 {len(folder_paths)} 个文件夹…")
        stats = fsu.run_fast_update(
            folders=folder_paths, enable_md5=True, dry_run=False,
            delete_missing=True, quiet=True, progress=fsu_progress,
            db_path_override=getattr(core, 'db_path', None),
        )
        added = sum(getattr(s, 'new_count', 0) for s in stats.values())
        updated = sum(getattr(s, 'updated_count', 0) + getattr(s, 'moved_count', 0)
                      for s in stats.values())
        removed = sum(getattr(s, 'deleted_count', 0) for s in stats.values())
        progress_cb(100, "完成")
        return f"综合更新完成：新增 {added}，更新 {updated}，删除 {removed}"

    TaskRunnerDialog.run(main_window, "智能媒体库更新", task,
                         on_done=main_window.load_videos)


# =====================================================================
# 同步打分到文件名（优化版）
# =====================================================================
def sync_stars_to_filename(main_window):
    """把星级（!数量）同步写入文件名。

    优化点（vs Tk 版）：
    1. 先查在线文件夹，只处理这些文件夹下的视频（不浪费在离线文件上）
    2. 只查 stars>0 的视频（无星级的不需要同步）
    3. 批量 commit（每 200 条一次，而非每条一次）
    4. 日志精简：只记录实际重命名的 + 错误；跳过的不逐条记录
    5. 进度更新降频（每 200 条更新一次 UI，避免重绘开销）
    6. 演员规则：有演员信息的不加叹号（对齐 Tk 业务逻辑）
    """
    core = main_window.core

    def task(progress_cb, log_cb, cancel_cb):
        # ---- 第 1 步：确定在线文件夹 ----
        log_cb("检查在线文件夹…")
        cur = core.conn.cursor()
        cur.execute("SELECT folder_path FROM folders WHERE is_active = 1")
        all_folders = [r[0] for r in cur.fetchall()]
        online_folders = [f for f in all_folders if f and os.path.exists(f)]
        log_cb(f"在线文件夹：{len(online_folders)} / {len(all_folders)}")
        if not online_folders:
            return "没有在线文件夹"

        # ---- 第 2 步：查询有星级评分的在线视频（带演员信息）----
        log_cb("查询有星级评分的视频…")
        # 用 source_folder LIKE 筛选在线文件夹下的视频 + stars>0
        # 只查需要的字段，避免取回全行
        folder_conds = " OR ".join(
            ["(source_folder = ? OR source_folder LIKE ?)"] * len(online_folders))
        folder_params = []
        for f in online_folders:
            folder_params.extend([f, f"{f.rstrip(os.sep)}{os.sep}%"])

        cur.execute(
            f"""SELECT v.id, v.file_path, v.file_name, v.stars,
                       (SELECT GROUP_CONCAT(a.name, ', ') FROM video_actors va
                        JOIN actors a ON va.actor_id = a.id
                        WHERE va.video_id = v.id) AS actors
                FROM videos v
                WHERE v.stars > 0 AND ({folder_conds})""",
            folder_params
        )
        videos = cur.fetchall()
        total = len(videos)
        log_cb(f"有星级评分的在线视频：{total} 个")
        if total == 0:
            return "没有需要同步的视频（无星级评分）"

        # ---- 第 3 步：逐个处理 ----
        renamed = skipped_no_change = skipped_offline = skipped_has_actor = error = 0
        batch_size = 200

        for i, (vid, fpath, fname, stars, actors) in enumerate(videos):
            if cancel_cb():
                log_cb("用户取消")
                break

            try:
                # 检查文件是否在线（快速判断）
                if not os.path.exists(fpath):
                    skipped_offline += 1
                    continue

                # 演员规则：有演员信息的不加叹号（对齐 Tk）
                has_actors = actors is not None and actors.strip() != ''
                if has_actors:
                    required_bangs = 0  # 有演员 → 不加叹号
                else:
                    required_bangs = max(0, stars - 1)  # stars-1 个叹号（1星=0, 2星=1...）

                # 计算当前叹号数（用 file_path 的真实文件名，DB file_name 可能已剥掉 ! 前缀）
                real_fname = os.path.basename(fpath)
                name, ext = os.path.splitext(real_fname)
                current_bangs = 0
                clean_name = name
                while clean_name.startswith('!'):
                    current_bangs += 1
                    clean_name = clean_name[1:]

                # 叹号数已正确 → 跳过（不记日志，减少噪音）
                if current_bangs == required_bangs:
                    skipped_no_change += 1
                    continue

                # 生成新文件名
                new_fname = ('!' * required_bangs) + clean_name + ext
                new_path = os.path.join(os.path.dirname(fpath), new_fname)

                # 冲突处理（加序号）
                if os.path.exists(new_path) and new_path != fpath:
                    base, e = os.path.splitext(new_path)
                    n = 1
                    while os.path.exists(new_path):
                        new_path = f"{base}_{n}{e}"
                        n += 1
                    new_fname = os.path.basename(new_path)

                if new_path == fpath:
                    skipped_no_change += 1
                    continue

                # 重命名
                os.rename(fpath, new_path)
                cur.execute(
                    "UPDATE videos SET file_path=?, file_name=? WHERE id=?",
                    (new_path, new_fname, vid)
                )
                renamed += 1
                # 只记录实际重命名的（精简日志）
                log_cb(f"  重命名: {fname} → {new_fname}")

            except Exception as e:
                error += 1
                log_cb(f"  ⚠️ 错误: {fname} - {e}")

            # 批量 commit + 进度更新（降频）
            if (i + 1) % batch_size == 0 or i == total - 1:
                pct = int((i + 1) / total * 100)
                progress_cb(pct, f"处理 {i+1}/{total}（重命名 {renamed}）")
                core.conn.commit()

        core.conn.commit()
        cur.close()

        # 汇总（精简，只有关键数字）
        return (f"同步完成：重命名 {renamed}，跳过 {skipped_no_change + skipped_offline + skipped_has_actor}"
                f"（其中文件不存在 {skipped_offline}，叹号已正确 {skipped_no_change}），"
                f"错误 {error}（共 {total}）")

    TaskRunnerDialog.run(main_window, "同步打分到文件名", task,
                         on_done=main_window.load_videos)


# =====================================================================
# 批量计算 MD5
# =====================================================================
def batch_calculate_md5(main_window):
    """批量计算缺失的 MD5。"""
    core = main_window.core

    def task(progress_cb, log_cb, cancel_cb):
        scope_sql, scope_params = core.online_scope("videos")
        core.cursor.execute(
            f"SELECT id, file_path FROM videos WHERE (md5_hash IS NULL OR md5_hash = '') AND {scope_sql}",
            scope_params
        )
        videos = core.cursor.fetchall()
        total = len(videos)
        log_cb(f"共 {total} 个视频需要计算 MD5")
        if total == 0:
            return "所有视频已有 MD5"
        ok = fail = 0
        for i, (vid, fpath) in enumerate(videos):
            if cancel_cb():
                break
            try:
                md5 = core.calculate_md5_hash(fpath)
                if md5:
                    core.cursor.execute("UPDATE videos SET md5_hash=? WHERE id=?", (md5, vid))
                    ok += 1
                else:
                    fail += 1
                if (i + 1) % 20 == 0 or i == total - 1:
                    pct = int((i + 1) / total * 100)
                    progress_cb(pct, f"计算 {i+1}/{total}（成功 {ok}）")
                    core.conn.commit()
                    # 日志降频：每 20 条记一次进度，不逐条记
                    if (i + 1) % 100 == 0:
                        log_cb(f"  [{i+1}/{total}] 已计算 {ok} 个，失败 {fail}")
            except Exception:
                fail += 1
        core.conn.commit()
        return f"MD5 计算完成：成功 {ok}，失败 {fail}（共 {total}）"

    TaskRunnerDialog.run(main_window, "批量计算 MD5", task,
                         on_done=main_window.load_videos)


# =====================================================================
# 智能去重 / 去重复
# =====================================================================
def _find_duplicate_groups(core):
    """返回 [(type, hash, rows)]；按 md5_hash / file_hash 分组。

    rows: (id, file_path, file_name, file_size, stars)
    """
    groups = []
    seen_ids = set()
    for col in ("md5_hash", "file_hash"):
        try:
            core.cursor.execute(
                f"SELECT {col} FROM videos WHERE {col} IS NOT NULL AND {col} != '' "
                f"GROUP BY {col} HAVING COUNT(*) > 1")
            hashes = [r[0] for r in core.cursor.fetchall()]
        except Exception:
            # 老库可能没有 file_hash 列
            continue
        for h in hashes:
            core.cursor.execute(
                f"SELECT id, file_path, file_name, file_size, stars "
                f"FROM videos WHERE {col} = ? ORDER BY id", (h,))
            rows = core.cursor.fetchall()
            if len(rows) < 2:
                continue
            # 避免同一组同时被 md5_hash 和 file_hash 重复计入
            ids = tuple(r[0] for r in rows)
            if any(i in seen_ids for i in ids):
                continue
            seen_ids.update(ids)
            groups.append((col, h, rows))
    return groups


def _remove_duplicates_impl(main_window, keep_key, title):
    """去重实现：每组保留 keep_key 最大的一条，其余移入回收站并删库记录。"""
    core = main_window.core

    def task(progress_cb, log_cb, cancel_cb):
        log_cb("开始查找重复文件…")
        groups = _find_duplicate_groups(core)
        if not groups:
            log_cb("没有发现重复文件")
            return "没有发现重复的视频"
        total = sum(len(rows) - 1 for _, _, rows in groups)
        log_cb(f"发现 {len(groups)} 组重复，共 {total} 个待删除")
        removed = failed = done = 0
        for _, _, rows in groups:
            if cancel_cb():
                break
            keep = max(rows, key=keep_key)
            keep_id = keep[0]
            for row in rows:
                if row[0] == keep_id:
                    continue
                if cancel_cb():
                    break
                vid, fpath, fname = row[0], row[1], row[2]
                try:
                    if fpath and os.path.exists(fpath):
                        try:
                            from send2trash import send2trash
                            send2trash(fpath)
                        except Exception:
                            pass
                    core.delete_video(vid)
                    removed += 1
                    log_cb(f"删除重复: {fname}")
                except Exception as e:
                    failed += 1
                    log_cb(f"删除失败: {fname} - {e}")
                done += 1
                if done % 5 == 0 or done == total:
                    progress_cb(int(done / max(total, 1) * 100),
                                f"处理 {done}/{total}（已删 {removed}）")
        core.conn.commit()
        return f"去重完成：删除 {removed}，失败 {failed}（{len(groups)} 组重复）"

    TaskRunnerDialog.run(main_window, title, task, on_done=main_window.load_videos)


def remove_duplicates(main_window):
    """去重复：按 MD5/文件哈希分组，保留每组最大文件，其余移至回收站并删库记录。"""
    _remove_duplicates_impl(
        main_window,
        keep_key=lambda r: (r[3] or 0, -(r[0] or 0)),
        title="去重复",
    )


def smart_remove_duplicates(main_window):
    """智能去重：保留每组星级最高/体积最大的一条，其余移至回收站并删库记录。"""
    _remove_duplicates_impl(
        main_window,
        keep_key=lambda r: (r[4] or 0, r[3] or 0, -(r[0] or 0)),
        title="智能去重",
    )


# =====================================================================
# 清理演员信息
# =====================================================================
def clean_actor_data(main_window):
    """清理无效演员数据（调 MaintenanceManager）。"""
    core = main_window.core

    def task(progress_cb, log_cb, cancel_cb):
        progress_cb(30, "正在清理演员…")
        log_cb("开始清理无效演员…")
        try:
            if hasattr(core.maintenance_manager, 'clean_actor_data'):
                result = core.maintenance_manager.clean_actor_data()
                log_cb(f"清理结果: {result}")
                progress_cb(100, "完成")
                return f"演员清理完成: {result}"
            else:
                # 手动清理：删除无关联的演员
                core.cursor.execute(
                    "DELETE FROM actors WHERE id NOT IN (SELECT DISTINCT actor_id FROM video_actors)"
                )
                deleted = core.cursor.rowcount
                core.conn.commit()
                log_cb(f"删除无关联演员: {deleted}")
                progress_cb(100, "完成")
                return f"清理完成：删除 {deleted} 个无关联演员"
        except Exception as e:
            return f"清理出错: {e}"

    TaskRunnerDialog.run(main_window, "清理演员信息", task)


# =====================================================================
# 完全重置数据库
# =====================================================================
def full_database_reset(main_window):
    """完全重置数据库（高危，需确认）。"""
    from PySide6.QtWidgets import QMessageBox
    reply = QMessageBox.critical(
        main_window, "⚠️ 危险操作",
        "完全重置数据库将清空所有视频记录并重新扫描！\n\n确定继续吗？此操作不可撤销。",
        QMessageBox.Yes | QMessageBox.No, QMessageBox.No
    )
    if reply != QMessageBox.Yes:
        return

    core = main_window.core
    folders = _get_online_folders(core)

    def task(progress_cb, log_cb, cancel_cb):
        log_cb("清空 videos 表…")
        progress_cb(10, "清空中…")
        core.cursor.execute("DELETE FROM videos")
        core.conn.commit()
        log_cb("已清空，开始重新扫描…")
        progress_cb(20, "重新扫描…")

        # 复用 scan 逻辑
        video_exts = {'.mp4', '.avi', '.mkv', '.mov', '.wmv', '.flv', '.webm', '.m4v'}
        all_files = []
        for fp, ft in folders:
            for root, dirs, files in os.walk(fp):
                for f in files:
                    if any(f.lower().endswith(e) for e in video_exts):
                        all_files.append((os.path.join(root, f), ft))
        total = len(all_files)
        log_cb(f"共 {total} 个视频")
        added = 0
        for i, (fpath, ft) in enumerate(all_files):
            if cancel_cb():
                break
            try:
                core.add_video_to_db_optimized(fpath, ft)
                added += 1
            except Exception:
                pass
            if i % 100 == 0:
                pct = 20 + int(i / total * 80)
                progress_cb(pct, f"重新扫描 {i+1}/{total}")
                core.conn.commit()
        core.conn.commit()
        return f"重置完成：重新导入 {added} 个视频"

    TaskRunnerDialog.run(main_window, "完全重置数据库", task,
                         on_done=main_window.load_videos)


# =====================================================================
# 批量生成封面
# =====================================================================
# 支持的视频扩展名（对齐 Tk 版过滤条件）
SUPPORTED_THUMBNAIL_EXTS = {
    '.mp4', '.avi', '.mkv', '.rmvb', '.mov', '.wmv', '.flv', '.webm',
    '.m4v', '.ts', '.m2ts', '.mpg', '.mpeg', '.mts', '.3gp',
}


def _ask_thumbnail_mode(parent, count, scope_desc):
    """询问封面生成模式（对齐 Tk 版 是/否/取消 三选一）。

    返回：True=仅生成缺失封面 / False=重新生成所有封面 / None=取消。
    """
    from PySide6.QtWidgets import QMessageBox

    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Question)
    box.setWindowTitle("批量生成封面")
    box.setText(
        f"{scope_desc}：共 {count} 个视频\n\n"
        "此操作将：\n"
        "✓ 跳过 NAS 离线 / 文件不存在的视频\n"
        "✓ 跳过不支持的视频格式\n"
        "✓ 需要 FFmpeg 支持\n\n"
        "是：仅生成缺失封面（跳过已有封面的视频）\n"
        "否：重新生成所有封面（覆盖已有封面）\n"
        "取消：取消操作"
    )
    btn_missing = box.addButton("是：仅生成缺失封面", QMessageBox.YesRole)
    btn_all = box.addButton("否：重新生成全部封面", QMessageBox.NoRole)
    btn_cancel = box.addButton("取消", QMessageBox.RejectRole)
    box.setDefaultButton(btn_missing)
    box.setEscapeButton(btn_cancel)
    box.exec()
    clicked = box.clickedButton()
    if clicked == btn_missing:
        return True
    if clicked == btn_all:
        return False
    return None


def batch_generate_thumbnails(main_window, video_ids=None):
    """批量生成封面（对齐 Tk 版本）。

    - 工具菜单调用：video_ids=None，按当前筛选条件（搜索/侧栏/星级/仅在线）圈定范围
    - 右键菜单调用：video_ids=选中视频 ID 列表
    先弹三选一提示（仅缺失 / 全部重新生成 / 取消），再在 TaskRunnerDialog 中执行；
    完成后刷新列表、当前详情封面和封面墙缩略图。
    """
    from PySide6.QtWidgets import QMessageBox
    core = main_window.core

    ids = list(video_ids) if video_ids is not None else None
    where_sql = ""
    where_params = []

    # 1. 固定目标范围（在弹窗之前取条件，避免弹窗期间筛选变化）
    if ids is not None:
        if not ids:
            return
        scope_desc = f"选中的 {len(ids)} 个视频"
    else:
        try:
            _, where_clause, _, params, *_ = main_window._build_query()
        except Exception:
            where_clause, params = "", []
        where_sql = where_clause or ""
        where_params = list(params or [])
        scope_desc = "当前筛选条件下的视频"

    # 2. 统计数量（用于提示文案）
    try:
        if ids is not None:
            placeholders = ",".join("?" * len(ids))
            core.cursor.execute(
                f"SELECT COUNT(*) FROM videos WHERE id IN ({placeholders})", ids)
        else:
            core.cursor.execute(
                f"SELECT COUNT(*) FROM videos v {where_sql}", where_params)
        count = core.cursor.fetchone()[0]
    except Exception:
        count = len(ids) if ids is not None else 0

    if count == 0:
        QMessageBox.information(main_window, "批量生成封面", "当前范围内没有视频")
        return

    missing_only = _ask_thumbnail_mode(main_window, count, scope_desc)
    if missing_only is None:
        return

    def task(progress_cb, log_cb, cancel_cb):
        # 3. 查询待处理视频
        base_where = []
        base_params = []
        if ids is not None:
            placeholders = ",".join("?" * len(ids))
            base_where.append(f"v.id IN ({placeholders})")
            base_params.extend(ids)
        elif where_sql:
            cond = where_sql[6:] if where_sql.lstrip().upper().startswith("WHERE ") else where_sql
            base_where.append(cond)
            base_params.extend(where_params)

        if missing_only:
            base_where.append(
                "(v.thumbnail_data IS NULL OR v.thumbnail_data = '' OR length(v.thumbnail_data) = 0)")

        where = f"WHERE {' AND '.join(base_where)}" if base_where else ""
        log_cb("模式：" + ("仅生成缺失封面" if missing_only else "重新生成所有封面"))
        log_cb("范围：" + scope_desc)
        core.cursor.execute(
            f"SELECT v.id, v.file_path, v.file_name FROM videos v {where} "
            "ORDER BY v.file_name", base_params)
        videos = core.cursor.fetchall()
        total = len(videos)
        log_cb(f"共找到 {total} 个视频需要处理")
        if total == 0:
            return "没有找到需要生成封面的视频"

        ok = fail = skipped = 0
        for i, (vid, fpath, fname) in enumerate(videos):
            if cancel_cb():
                log_cb("用户取消")
                break
            fname = fname or (os.path.basename(fpath) if fpath else str(vid))
            try:
                if not fpath or not os.path.exists(fpath):
                    skipped += 1
                    log_cb(f"跳过（文件不存在）: {fname}")
                    continue
                ext = os.path.splitext(fpath)[1].lower()
                if ext not in SUPPORTED_THUMBNAIL_EXTS:
                    skipped += 1
                    log_cb(f"跳过（不支持格式）: {fname}")
                    continue

                success, out = core.generate_thumbnail_for_video(fpath)
                if success and out:
                    with open(out, 'rb') as f:
                        data = f.read()
                    # 临时文件读完即删（缩略图已存入 DB）
                    try:
                        os.unlink(out)
                    except OSError:
                        pass
                    core.cursor.execute(
                        "UPDATE videos SET thumbnail_data=?, "
                        "updated_at=datetime('now', 'localtime') WHERE id=?",
                        (data, vid))
                    ok += 1
                    log_cb(f"成功: {fname}")
                else:
                    fail += 1
                    log_cb(f"失败: {fname} - {out}")

            except Exception as e:
                fail += 1
                log_cb(f"失败: {fname} - {e}")

            if (i + 1) % 5 == 0 or i == total - 1:
                pct = int((i + 1) / total * 100)
                progress_cb(
                    pct, f"处理 {i+1}/{total}（成功 {ok}，失败 {fail}，跳过 {skipped}）")
                core.conn.commit()

        core.conn.commit()
        if cancel_cb():
            return f"已取消：成功 {ok}，失败 {fail}，跳过 {skipped}（共 {total}）"
        return f"封面生成完成：成功 {ok}，失败 {fail}，跳过 {skipped}（共 {total}）"

    def on_done():
        # 刷新列表 + 当前详情（封面）+ 封面墙缩略图
        try:
            main_window.load_videos()
        except Exception:
            pass
        cur_vid = getattr(main_window, '_current_video_id', None)
        if cur_vid is not None:
            try:
                main_window.load_detail(cur_vid)
            except Exception:
                pass
        try:
            if (hasattr(main_window, 'view_stack')
                    and main_window.view_stack.currentIndex() == 1):
                main_window._load_cover_thumbnails()
        except Exception:
            pass

    TaskRunnerDialog.run(main_window, "批量生成封面", task, on_done=on_done)


# =====================================================================
# 修正 JAVDB 错误标题
# =====================================================================
def fix_javdb_error_titles(main_window):
    """修正 JAVDB 错误标题（调 AdvancedToolsManager）。"""
    core = main_window.core

    def task(progress_cb, log_cb, cancel_cb):
        log_cb("开始修正 JAVDB 错误标题…")
        progress_cb(50, "修正中…")
        try:
            if main_window.advanced_tools_manager:
                result = main_window.advanced_tools_manager.fix_javdb_error_titles()
                log_cb(f"结果: {result}")
                progress_cb(100, "完成")
                return f"JAVDB 标题修正完成: {result}"
            else:
                return "AdvancedToolsManager 不可用"
        except Exception as e:
            return f"修正出错: {e}"

    TaskRunnerDialog.run(main_window, "修正 JAVDB 错误信息", task,
                         on_done=main_window.load_videos)


# =====================================================================
# 批量导入 NFO（为无演员的视频）
# =====================================================================
def batch_import_nfo(main_window):
    """为没有演员的视频批量导入 NFO（调 BatchOperationManager）。"""
    core = main_window.core

    def task(progress_cb, log_cb, cancel_cb):
        log_cb("查找需要导入 NFO 的视频…")
        scope_sql, scope_params = core.online_scope("videos")
        core.cursor.execute(
            f"SELECT id, file_path FROM videos WHERE {scope_sql} AND id NOT IN "
            "(SELECT DISTINCT video_id FROM video_actors)",
            scope_params
        )
        videos = core.cursor.fetchall()
        total = len(videos)
        log_cb(f"共 {total} 个视频无演员，尝试导入 NFO")
        if total == 0:
            return "所有视频已有演员信息"
        ok = fail = 0
        for i, (vid, fpath) in enumerate(videos):
            if cancel_cb():
                break
            try:
                # 找同目录的 .nfo 文件
                nfo = os.path.splitext(fpath)[0] + '.nfo'
                if os.path.exists(nfo):
                    success, msg = core.import_nfo_file(nfo, video_id=vid)
                    if success:
                        ok += 1
                    else:
                        fail += 1
                else:
                    fail += 1
                # 进度+日志降频
                if (i + 1) % 50 == 0 or i == total - 1:
                    pct = int((i + 1) / total * 100)
                    progress_cb(pct, f"导入 {i+1}/{total}（成功 {ok}）")
                    log_cb(f"  [{i+1}/{total}] 成功 {ok}，失败 {fail}")
            except Exception:
                fail += 1
        core.conn.commit()
        return f"NFO 导入完成：成功 {ok}，失败 {fail}（共 {total}）"

    TaskRunnerDialog.run(main_window, "批量导入 NFO 信息", task,
                         on_done=main_window.load_videos)


# =====================================================================
# 批量导入 JAVDB（为无标题的视频）
# =====================================================================
def batch_import_javdb(main_window):
    """为没有 JAVDB 标题的视频批量抓取（调 utils.jav）。"""
    core = main_window.core

    def task(progress_cb, log_cb, cancel_cb):
        from utils import jav as utils_jav
        log_cb("查找需要抓取 JAVDB 的视频…")
        scope_sql, scope_params = core.online_scope("v")
        core.cursor.execute(
            "SELECT v.id, v.file_name FROM videos v "
            "LEFT JOIN javdb_info j ON v.id = j.video_id "
            f"WHERE j.javdb_title IS NULL AND {scope_sql}",
            scope_params
        )
        videos = core.cursor.fetchall()
        total = len(videos)
        log_cb(f"共 {total} 个视频需要抓取 JAVDB")
        if total == 0:
            return "所有视频已有 JAVDB 信息"
        ok = fail = 0
        for i, (vid, fname) in enumerate(videos):
            if cancel_cb():
                break
            try:
                code = utils_jav.extract_code(fname)
                if not code:
                    fail += 1
                    continue
                log_cb(f"[{i+1}/{total}] 搜索: {code}")
                info = utils_jav.search_movie_info(code)
                if info:
                    if utils_jav.save_movie_info_to_db(core.conn, vid, info):
                        ok += 1
                        log_cb(f"  ✅ 保存成功: {code}")
                    else:
                        fail += 1
                else:
                    fail += 1
                    log_cb(f"  ⚠️ 未找到: {code}")
                progress_cb(int((i+1)/total*100), f"抓取 {i+1}/{total}")
            except Exception as e:
                fail += 1
                log_cb(f"  ❌ 错误: {e}")
        return f"JAVDB 抓取完成：成功 {ok}，失败 {fail}（共 {total}）"

    TaskRunnerDialog.run(main_window, "批量导入 JAVDB 信息", task,
                         on_done=main_window.load_videos)


# =====================================================================
# 批量清理文件名（当前筛选条件）
# =====================================================================
def batch_clean_filenames(main_window):
    """批量清理当前筛选条件下视频的文件名（对齐 Tk 批量清理文件名(当前筛选)）。"""
    from PySide6.QtWidgets import QMessageBox
    core = main_window.core

    # 固定当前筛选条件
    try:
        _, where_clause, _, params, *_ = main_window._build_query()
    except Exception:
        where_clause, params = "", []
    where_clause = where_clause or ""
    params = list(params or [])
    try:
        core.cursor.execute(f"SELECT COUNT(*) FROM videos v {where_clause}", params)
        count = core.cursor.fetchone()[0]
    except Exception:
        count = 0
    if count == 0:
        QMessageBox.information(main_window, "批量清理文件名", "当前筛选条件下没有视频")
        return

    reply = QMessageBox.question(
        main_window, "确认清理",
        f"确定要清理当前筛选条件下 {count} 个视频的文件名吗？\n（将同时更新文件名和标题）",
        QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
    if reply != QMessageBox.Yes:
        return

    def task(progress_cb, log_cb, cancel_cb):
        log_cb(f"模式：清理当前筛选条件下的文件名（共 {count} 个）")
        core.cursor.execute(
            f"SELECT v.id, v.file_name FROM videos v {where_clause} ORDER BY v.id", params)
        videos = core.cursor.fetchall()
        total = len(videos)
        ok = fail = 0
        for i, (vid, fname) in enumerate(videos):
            if cancel_cb():
                log_cb("用户取消")
                break
            try:
                success, msg = core.clean_filename_for_video(vid)
                if success:
                    ok += 1
                    log_cb(f"成功: {fname} - {msg}")
                else:
                    fail += 1
                    log_cb(f"失败: {fname} - {msg}")
            except Exception as e:
                fail += 1
                log_cb(f"失败: {fname} - {e}")
            if (i + 1) % 5 == 0 or i == total - 1:
                progress_cb(int((i + 1) / max(total, 1) * 100),
                            f"处理 {i+1}/{total}（成功 {ok}，失败 {fail}）")
                core.conn.commit()
        core.conn.commit()
        if cancel_cb():
            return f"已取消：成功 {ok}，失败 {fail}（共 {total}）"
        return f"文件名清理完成：成功 {ok}，失败 {fail}（共 {total}）"

    def on_done():
        try:
            main_window.load_videos()
        except Exception:
            pass
        cur_vid = getattr(main_window, '_current_video_id', None)
        if cur_vid is not None:
            try:
                main_window.load_detail(cur_vid)
            except Exception:
                pass

    TaskRunnerDialog.run(main_window, "批量清理文件名", task, on_done=on_done)


# =====================================================================
# 重新导入元数据（原生实现）
# =====================================================================
def reimport_incomplete_metadata(main_window):
    """重新导入元数据不完整的视频（补全 duration/resolution/file_created_time/source_folder）。"""
    core = main_window.core

    def task(progress_cb, log_cb, cancel_cb):
        from datetime import datetime as _dt
        core.cursor.execute("""
            SELECT id, file_path, file_name, duration, resolution,
                   file_created_time, source_folder
            FROM videos
            WHERE (duration IS NULL OR duration = 0)
               OR (resolution IS NULL OR resolution = '')
               OR (file_created_time IS NULL)
               OR (source_folder IS NULL OR source_folder = '')
            ORDER BY id""")
        rows = core.cursor.fetchall()
        total = len(rows)
        if total == 0:
            return "所有视频的元数据都已完整，无需重新导入"
        log_cb(f"共找到 {total} 个元数据不完整的视频")
        updated = failed = skipped = 0
        for i, (vid, fpath, fname, dur, res, fct, sfolder) in enumerate(rows):
            if cancel_cb():
                log_cb("用户取消")
                break
            try:
                if not fpath or not os.path.exists(fpath):
                    skipped += 1
                    log_cb(f"跳过（文件不存在）: {fname or vid}")
                    continue
                new_dur, new_res = core.get_video_info(fpath)
                new_fct = None
                try:
                    st = os.stat(fpath)
                    new_fct = _dt.fromtimestamp(
                        st.st_birthtime if hasattr(st, 'st_birthtime') else st.st_ctime
                    ).strftime("%Y-%m-%d %H:%M:%S")
                except Exception:
                    pass
                new_sf = os.path.dirname(fpath)
                fields, vals, changed = [], [], []
                if (dur is None or dur == 0) and new_dur is not None:
                    fields.append("duration=?")
                    vals.append(new_dur)
                    changed.append(f"时长={new_dur}")
                if (res is None or res == '') and new_res:
                    fields.append("resolution=?")
                    vals.append(new_res)
                    changed.append(f"分辨率={new_res}")
                if fct is None and new_fct:
                    fields.append("file_created_time=?")
                    vals.append(new_fct)
                    changed.append("创建时间")
                if (sfolder is None or sfolder == '') and new_sf:
                    fields.append("source_folder=?")
                    vals.append(new_sf)
                    changed.append("来源文件夹")
                if fields:
                    fields.append("updated_at=datetime('now', 'localtime')")
                    vals.append(vid)
                    core.cursor.execute(
                        f"UPDATE videos SET {', '.join(fields)} WHERE id=?", vals)
                    updated += 1
                    log_cb(f"更新: {fname or vid} ({', '.join(changed)})")
                else:
                    skipped += 1
            except Exception as e:
                failed += 1
                log_cb(f"失败: {fname or vid} - {e}")
            if (i + 1) % 5 == 0 or i == total - 1:
                progress_cb(int((i + 1) / total * 100),
                            f"处理 {i+1}/{total}（更新 {updated}）")
                core.conn.commit()
        core.conn.commit()
        if cancel_cb():
            return f"已取消：更新 {updated}，跳过 {skipped}，失败 {failed}（共 {total}）"
        return f"重新导入元数据完成：更新 {updated}，跳过 {skipped}，失败 {failed}（共 {total}）"

    TaskRunnerDialog.run(main_window, "重新导入元数据", task,
                         on_done=main_window.load_videos)


# =====================================================================
# 批量自动标签（全量 / 仅无标签）
# =====================================================================
def batch_auto_tag(main_window, no_tags_only=False):
    """批量自动标签（原生 TaskRunnerDialog，调用 core.auto_tag_video）。

    no_tags_only=True：仅处理无标签/标记<无标签>的视频（对齐“批量标注没有标签的文件”）
    no_tags_only=False：处理所有在线视频（对齐“批量自动更新所有标签”）
    """
    core = main_window.core
    title = "批量标注无标签文件" if no_tags_only else "批量自动更新所有标签"

    def task(progress_cb, log_cb, cancel_cb):
        scope_sql, scope_params = core.online_scope("v")
        cond = scope_sql
        params = list(scope_params)
        if no_tags_only:
            cond += (" AND (v.tags IS NULL OR v.tags = '' OR v.tags = '[]' "
                     "OR v.tags = '<无标签>')")
        core.cursor.execute(
            f"SELECT v.id, v.file_path, v.file_name FROM videos v "
            f"WHERE {cond} ORDER BY v.id", params)
        videos = core.cursor.fetchall()
        total = len(videos)
        log_cb(f"模型：{'仅无标签视频' if no_tags_only else '全部在线视频'}")
        log_cb(f"共找到 {total} 个视频需要处理")
        if total == 0:
            return "没有找到需要处理的视频"
        ok = fail = 0
        for i, (vid, fpath, fname) in enumerate(videos):
            if cancel_cb():
                log_cb("用户取消")
                break
            fname = fname or (os.path.basename(fpath) if fpath else str(vid))
            if not fpath or not os.path.exists(fpath):
                fail += 1
                log_cb(f"跳过（文件不存在）: {fname}")
                continue
            try:
                success, msg = core.auto_tag_video(fpath, use_retry=False)
                if success:
                    ok += 1
                    log_cb(f"成功: {fname} - {msg}")
                else:
                    fail += 1
                    log_cb(f"失败: {fname} - {msg}")
            except Exception as e:
                fail += 1
                log_cb(f"失败: {fname} - {e}")
            if (i + 1) % 5 == 0 or i == total - 1:
                progress_cb(int((i + 1) / total * 100),
                            f"处理 {i+1}/{total}（成功 {ok}，失败 {fail}）")
                core.conn.commit()
        core.conn.commit()
        if cancel_cb():
            return f"已取消：成功 {ok}，失败 {fail}（共 {total}）"
        return f"自动标签完成：成功 {ok}，失败 {fail}（共 {total}）"

    TaskRunnerDialog.run(main_window, title, task, on_done=main_window.load_videos)
