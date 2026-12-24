# -*- coding: utf-8 -*-
"""
v2 全量 GUI/UI E2E 测试（隔离环境：临时 DB + 临时配置 + 合成测试视频）。

与 tests/test_v2_e2e.py 互补：
- test_v2_e2e.py    覆盖布局/筛选/详情/批量生成封面/JAV 信息更新
- 本文件覆盖：全部对话框深度交互、侧栏导航、右键菜单、详情操作、
  快捷键、全部 batch_tasks 菜单动作、导入视频对话框、设置/统计/去重/
  演员库/演员详情/标签管理/文件夹管理/智能更新/任务对话框 等。

运行：
    python3 tests/test_v2_all_ui_e2e.py [--keep]
"""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(_TESTS_DIR)
os.chdir(_PROJECT_ROOT)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import test_v2_e2e as base
from test_v2_e2e import (
    build_env, flush, wait_for, db_one, db_exec, row_index_for_id,
    select_video, ModalDriver, wait_query_idle, _gen_video,
)

_passed = 0
_failed = 0
_errors = []


def check(name, condition, detail=""):
    global _passed, _failed
    if condition:
        _passed += 1
        print(f"  ✅ {name}")
    else:
        _failed += 1
        _errors.append(f"{name}: {detail}")
        print(f"  ❌ {name}  {detail}")


def wait_task_idle(win, app, timeout_ms=15000):
    wait_query_idle(win, app, timeout_ms)


def drive_task(win, app, trigger, answer_prefix=None):
    """驱动 TaskRunnerDialog（及可选 QMessageBox）完成并关闭。"""
    drv = ModalDriver(app, answer_prefix=answer_prefix)
    drv.start()
    try:
        trigger()
    finally:
        drv.stop()
    wait_query_idle(win, app)
    flush(app, 150)
    return drv


def _gen_video_unique(path, color):
    """生成内容唯一的测试视频（metadata comment 随机，避免不同文件 MD5 相同）。"""
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=c={color}:s=160x120:r=5:d=12",
        "-metadata", f"comment={os.urandom(8).hex()}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        str(path),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr)


def add_test_video(env, name, color="cyan", folder=None, stars=0, tags="",
                   title=None, md5_hash=None, make_file=True,
                   duration=12, resolution="160x120",
                   file_created_time="2026-12-10 10:00:00",
                   is_nas_online=1, with_db=True):
    """在临时环境内创建测试视频文件（可选插入 videos 记录）。"""
    folder = folder or env["media_dir"]
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name)
    if make_file:
        _gen_video_unique(path, color)
    if not with_db:
        return None, path
    conn = sqlite3.connect(env["db_path"])
    cur = conn.cursor()
    cur.execute(
        """INSERT INTO videos
           (file_path, file_name, file_size, md5_hash, title, description, genre,
            year, rating, stars, tags, is_nas_online, duration, resolution,
            file_created_time, source_folder)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (path, os.path.basename(path),
         os.path.getsize(path) if os.path.exists(path) else 0,
         md5_hash, title if title is not None else os.path.splitext(name)[0],
         "", "剧情", 2024, 4.0, stars, tags, is_nas_online,
         duration, resolution, file_created_time, os.path.dirname(path)))
    vid = cur.lastrowid
    conn.commit()
    conn.close()
    return vid, path


def online_count(win, cond="1=1", params=()):
    scope_sql, scope_params = win.core.online_scope("v")
    cur = win.core.conn.cursor()
    try:
        cur.execute(
            f"SELECT COUNT(*) FROM videos v WHERE {cond} AND {scope_sql}",
            list(params) + list(scope_params))
        return cur.fetchone()[0]
    finally:
        cur.close()


# ======================================================================
# 8. 全部对话框深度测试
# ======================================================================
def run_dialog_tests(win, app, env):
    from PySide6.QtWidgets import (
        QMessageBox, QInputDialog, QFileDialog, QLabel, QPushButton, QListWidgetItem,
    )
    from PySide6.QtCore import Qt, QTimer

    # ---------------- 8.1 TagManagerDialog ----------------
    print("\n--- 8.1 标签管理 ---")
    from pyside_v2.dialogs.tag_manager import TagManagerDialog
    dlg = TagManagerDialog(win)
    items = [dlg.list.item(i).text() for i in range(dlg.list.count())]
    check("标签管理加载 tags + javdb_tags（3 个）",
          dlg.list.count() == 3 and "高清" in items and "待编辑" in items, str(items))
    dlg.search.setText("待编辑")
    flush(app, 60)
    check("标签搜索过滤", dlg.list.count() == 1 and dlg.list.item(0).text() == "待编辑",
          str(dlg.list.count()))
    dlg.search.setText("")
    flush(app, 60)

    with patch.object(QInputDialog, "getText", return_value=("新标签X", True)):
        dlg._add_tag()
    flush(app, 80)
    check("标签添加写 DB",
          db_one(env["db_path"], "SELECT COUNT(*) FROM tags WHERE tag_name='新标签X'") == 1)
    check("添加后列表刷新",
          any(dlg.list.item(i).text() == "新标签X" for i in range(dlg.list.count())))

    row_x = next((i for i in range(dlg.list.count())
                  if dlg.list.item(i).text() == "新标签X"), None)
    dlg.list.setCurrentRow(row_x)
    with patch.object(QInputDialog, "getText", return_value=("改名标签Y", True)):
        dlg._edit_tag()
    flush(app, 80)
    check("标签编辑改名写 DB",
          db_one(env["db_path"], "SELECT COUNT(*) FROM tags WHERE tag_name='新标签X'") == 0 and
          db_one(env["db_path"], "SELECT COUNT(*) FROM tags WHERE tag_name='改名标签Y'") == 1)

    row_hi = next((i for i in range(dlg.list.count())
                   if dlg.list.item(i).text() == "高清"), None)
    check("javdb 标签出现在管理列表", row_hi is not None)
    dlg.list.setCurrentRow(row_hi)
    with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
        dlg._delete_tag()
    flush(app, 80)
    check("删除标签同步移除 javdb_tags 关联",
          not any(dlg.list.item(i).text() == "高清" for i in range(dlg.list.count())) and
          db_one(env["db_path"], "SELECT COUNT(*) FROM javdb_tags WHERE tag_name='高清'") == 0)
    row_y = next((i for i in range(dlg.list.count())
                  if dlg.list.item(i).text() == "改名标签Y"), None)
    if row_y is not None:
        dlg.list.setCurrentRow(row_y)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            dlg._delete_tag()
        flush(app, 80)
    check("标签删除写 DB",
          db_one(env["db_path"], "SELECT COUNT(*) FROM tags WHERE tag_name='改名标签Y'") == 0)
    dlg.btn_refresh.click()
    flush(app, 60)
    dlg.close()

    # ---------------- 8.2 FolderManagerDialog ----------------
    print("\n--- 8.2 文件夹管理 ---")
    from pyside_v2.dialogs.folder_manager import FolderManagerDialog
    from pyside_v2.widgets import NavRow
    new_folder = os.path.join(env["env_dir"], "new_lib")
    os.makedirs(new_folder, exist_ok=True)
    fd = FolderManagerDialog(win)
    before_rows = fd.table.rowCount()
    check("文件夹管理加载列表（2 行）", before_rows == 2, f"rows={before_rows}")
    with patch.object(QFileDialog, "getExistingDirectory", return_value=new_folder), \
         patch.object(QInputDialog, "getItem", return_value=("nas", True)):
        fd._add_folder()
    flush(app, 100)
    check("添加文件夹写 DB",
          db_one(env["db_path"], "SELECT COUNT(*) FROM folders WHERE folder_path=?",
                 (new_folder,)) == 1)
    check("添加后表格刷新", fd.table.rowCount() == before_rows + 1)
    sidebar_texts = [r.button.text() for r in win.sidebar.findChildren(NavRow)]
    check("侧栏同步新增文件夹", "new_lib" in sidebar_texts, str(sidebar_texts))
    row_new = next((r for r in range(fd.table.rowCount())
                    if fd.table.item(r, 0).text() == new_folder), None)
    fd.table.setCurrentCell(row_new, 0)
    fd._toggle_active()
    flush(app, 80)
    check("停用文件夹写 DB",
          db_one(env["db_path"], "SELECT is_active FROM folders WHERE folder_path=?",
                 (new_folder,)) == 0)
    row_new = next((r for r in range(fd.table.rowCount())
                    if fd.table.item(r, 0).text() == new_folder), None)
    fd.table.setCurrentCell(row_new, 0)
    with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
        fd._delete_folder()
    flush(app, 100)
    check("删除文件夹管理记录",
          db_one(env["db_path"], "SELECT COUNT(*) FROM folders WHERE folder_path=?",
                 (new_folder,)) == 0)
    fd.close()

    # ---------------- 8.3 ActorBrowserDialog / ActorDetailWindow ----------------
    print("\n--- 8.3 演员库 / 演员详情 ---")
    from pyside_v2.dialogs.actor_browser import ActorBrowserDialog
    from pyside_v2.dialogs.actor_detail import ActorDetailWindow
    import pyside_v2.dialogs.actor_detail as actor_detail_mod

    ab = ActorBrowserDialog(win)
    check("演员库加载 65 个演员", ab._total == 65, f"total={ab._total}")
    check("演员库第 1 页 60 张卡片", ab.grid_layout.count() == 60,
          str(ab.grid_layout.count()))
    check("演员库页码 1 / 2", ab.page_label.text() == "1 / 2", ab.page_label.text())
    ab._go_next()
    flush(app, 80)
    check("演员库下一页 5 张卡片",
          ab._page_no == 1 and ab.grid_layout.count() == 5,
          f"page={ab._page_no} cards={ab.grid_layout.count()}")
    ab._goto(0)
    ab.search_input.setText("测试演员甲")
    ab._on_search()
    flush(app, 80)
    check("演员库搜索演员名", ab._total == 1 and ab.grid_layout.count() == 1,
          f"total={ab._total}")
    ab.search_input.setText("")
    ab._on_search()
    flush(app, 60)
    ab.sort_combo.setCurrentIndex(1)  # 名字 A→Z
    flush(app, 80)
    check("演员库按名字排序", ab._sort == "name" and ab._total == 65)
    ab.chk_fav.setChecked(True)
    flush(app, 80)
    check("演员库仅收藏筛选（2 人）", ab._total == 2, f"total={ab._total}")
    ab.chk_fav.setChecked(False)
    flush(app, 80)
    opened = {}

    def fake_exec(self):
        opened["name"] = self.search_input.text()
        return 0

    with patch.object(actor_detail_mod.ActorDetailWindow, "exec", fake_exec):
        ab._open_detail(1)
    check("演员卡片点击打开演员详情", opened.get("name") == "测试演员甲", str(opened))
    ab.close()

    ad = ActorDetailWindow(win, actor_name="测试演员甲")
    flush(app, 120)
    check("演员详情加载演员 ID", getattr(ad, "_actor_id", None) == 1)
    check("演员详情名字/别名",
          ad.name_label.text() == "测试演员甲" and "别名甲" in ad.alias_label.text(),
          f"{ad.name_label.text()} / {ad.alias_label.text()}")
    check("演员详情统计（2 部 / 在线 2）",
          "库内作品 2" in ad.stats_label.text() and "在线 2" in ad.stats_label.text(),
          ad.stats_label.text())
    check("演员详情结构化信息（生日/身高/罩杯）",
          "1998-01-01" in ad.info_label.text() and "165" in ad.info_label.text() and
          "C" in ad.info_label.text(), ad.info_label.text())
    check("演员详情 bio 展示", "详细介绍甲" in ad.bio_view.toPlainText(),
          ad.bio_view.toPlainText())
    check("演员详情头像加载",
          ad.avatar_label.pixmap() is not None and not ad.avatar_label.pixmap().isNull())
    check("演员详情作品列表 2 项", ad.works_list.count() == 2,
          str(ad.works_list.count()))
    fav_before = db_one(env["db_path"], "SELECT is_favorite FROM actors WHERE id=1") or 0
    ad._toggle_fav()
    flush(app, 80)
    fav_after = db_one(env["db_path"], "SELECT is_favorite FROM actors WHERE id=1")
    check("演员收藏按钮切换写 DB", fav_after == (0 if fav_before else 1),
          f"{fav_before}->{fav_after}")
    ad._toggle_fav()
    flush(app, 80)
    win._current_video_id = None
    ad._open_movie(ad.works_list.item(0))
    flush(app, 100)
    check("演员详情双击作品跳转主列表", win._current_video_id is not None,
          str(win._current_video_id))
    ad.close()

    ad2 = ActorDetailWindow(win)
    ad2.search_input.setText("不存在的演员")
    with patch.object(QMessageBox, "information") as info_mock:
        ad2._search()
    check("演员详情未找到演员提示", info_mock.called)
    ad2.close()

    # ---------------- 8.4 DuplicatesDialog ----------------
    print("\n--- 8.4 去重复管理 ---")
    from pyside_v2.dialogs.duplicates import DuplicatesDialog
    dup_dir = os.path.join(env["env_dir"], "dup_staging")
    os.makedirs(dup_dir, exist_ok=True)
    src_dup = os.path.join(env["env_dir"], "_dup_src.mp4")
    _gen_video_unique(src_dup, "magenta")
    dup_bytes = Path(src_dup).read_bytes()
    dup_md5 = hashlib.md5(dup_bytes).hexdigest()
    dup_ids = []
    for suffix, stars in (("A", 1), ("B", 5)):
        p = os.path.join(dup_dir, f"DUP-{suffix}.mp4")
        Path(p).write_bytes(dup_bytes)
        conn = sqlite3.connect(env["db_path"])
        cur = conn.cursor()
        cur.execute(
            """INSERT INTO videos
               (file_path, file_name, file_size, md5_hash, title, stars, tags,
                is_nas_online, source_folder)
               VALUES (?,?,?,?,?,?,?,1,?)""",
            (p, os.path.basename(p), len(dup_bytes), dup_md5,
             os.path.basename(p), stars, "", dup_dir))
        dup_ids.append(cur.lastrowid)
        conn.commit()
        conn.close()
    os.unlink(src_dup)

    dd = DuplicatesDialog(win)
    ok_dup = wait_for(
        app,
        lambda: not dd._worker.isRunning() and "正在" not in dd.hint_label.text(),
        10000, "duplicates scan")
    flush(app, 120)
    check("重复管理扫描完成并找到 1 组",
          ok_dup and len(dd._groups) == 1 and dd.group_list.count() == 1,
          f"groups={len(dd._groups)} hint={dd.hint_label.text()}")
    check("重复组表格 2 行", dd.table.rowCount() == 2, str(dd.table.rowCount()))
    dd._keep_highest()
    checked_rows = [r for r in range(2) if dd.table.item(r, 0).checkState() == Qt.Checked]
    check("保留最高分策略：只勾选低分项", len(checked_rows) == 1, str(checked_rows))
    dd._select_all_in_group()
    check("全选本组", all(dd.table.item(r, 0).checkState() == Qt.Checked for r in range(2)))
    dd._select_none_in_group()
    check("全不选", all(dd.table.item(r, 0).checkState() == Qt.Unchecked for r in range(2)))
    dd._keep_largest()
    checked_rows = [r for r in range(2) if dd.table.item(r, 0).checkState() == Qt.Checked]
    check("保留最大策略勾选 1 项", len(checked_rows) == 1, str(checked_rows))
    with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
        dd._delete_selected()
    wait_for(
        app,
        lambda: dd._worker is not None and not dd._worker.isRunning() and
                "正在" not in dd.hint_label.text(),
        10000, "duplicates reload")
    wait_query_idle(win, app)
    flush(app, 150)
    remaining = db_one(
        env["db_path"], "SELECT COUNT(*) FROM videos WHERE md5_hash=?", (dup_md5,))
    remaining_path = db_one(
        env["db_path"], "SELECT file_path FROM videos WHERE md5_hash=?", (dup_md5,))
    check("删除勾选后重复组清空",
          len(dd._groups) == 0 and "未发现" in dd.hint_label.text(),
          f"groups={len(dd._groups)} hint={dd.hint_label.text()}")
    check("仅删库记录时磁盘文件保留",
          remaining == 1 and remaining_path and os.path.exists(remaining_path),
          f"remaining={remaining} path={remaining_path}")
    dd.close()

    # ---------------- 8.5 SmartUpdateDialog ----------------
    print("\n--- 8.5 快速智能媒体库更新 ---")
    from pyside_v2.dialogs.smart_update_dialog import SmartUpdateDialog
    import fast_smart_media_updater as fsu
    fast_path = os.path.join(env["media_dir"], "FASTNEW-001 新增.mp4")
    _gen_video_unique(fast_path, "teal")
    old_min_size = fsu.SMALL_FILE_MIN_SIZE
    old_cache_file = fsu.CACHE_FILE
    fsu.SMALL_FILE_MIN_SIZE = 0
    fsu.CACHE_FILE = os.path.join(env["env_dir"], "md5_cache.json")
    try:
        su = SmartUpdateDialog(win)
        folder_texts = [su.folder_list.item(i).text()
                        for i in range(su.folder_list.count())]
        check("智能更新对话框加载在线文件夹",
              any(env["media_dir"] in t for t in folder_texts), str(folder_texts))
        su.chk_delete.setChecked(False)
        su.chk_md5.setChecked(False)
        su._start()
        ok_su = wait_for(
            app,
            lambda: su._worker is not None and not su._worker.isRunning() and
                    su.status_label.text().startswith(("完成", "更新出错")),
            20000, "smart update worker")
        flush(app, 150)
        wait_query_idle(win, app)
        check("智能更新完成并报告新增 1",
              ok_su and "新增 1" in su.status_label.text(),
              su.status_label.text())
        check("智能更新新文件已入库",
              db_one(env["db_path"], "SELECT COUNT(*) FROM videos WHERE file_path=?",
                     (fast_path,)) == 1)
        su.close()
    finally:
        fsu.SMALL_FILE_MIN_SIZE = old_min_size
        fsu.CACHE_FILE = old_cache_file

    # ---------------- 8.6 SettingsDialog ----------------
    print("\n--- 8.6 设置对话框 ---")
    from pyside_v2.dialogs.settings import SettingsDialog
    theme_file = Path(env["env_dir"]) / "gui_theme.json"
    sd = SettingsDialog(win)
    check("设置对话框加载当前值",
          sd.page_size_spin.value() == 300 and sd.debounce_spin.value() == 200,
          f"{sd.page_size_spin.value()}/{sd.debounce_spin.value()}")
    sd.page_size_spin.setValue(120)
    sd.debounce_spin.setValue(300)
    sd.online_chk.setChecked(True)
    sd.player_edit.setText("/usr/bin/true")
    sd._on_save()
    flush(app, 80)
    saved_cfg = json.loads(Path(env["env_dir"], "gui_config_v2.json").read_text(encoding="utf-8"))
    check("设置保存写入 gui_config_v2.json",
          saved_cfg.get("page_size") == 120 and saved_cfg.get("search_debounce_ms") == 300 and
          saved_cfg.get("player_path") == "/usr/bin/true", str(saved_cfg))
    check("设置同步主题文件",
          theme_file.exists() and
          json.loads(theme_file.read_text(encoding="utf-8")).get("theme") == "light")
    # 恢复默认设置
    win.core_settings.update(page_size=300, search_debounce_ms=200,
                             show_online_only=True, player_path="")
    win.apply_settings()
    wait_query_idle(win, app)
    flush(app, 100)
    # 恢复默认列宽
    win.video_table.setColumnWidth(1, 400)
    sd2 = SettingsDialog(win)
    with patch.object(QMessageBox, "information"):
        sd2._reset_columns()
    flush(app, 60)
    check("恢复默认列宽",
          win.video_table.columnWidth(1) == win.video_model.column_widths.get("title", 280),
          str(win.video_table.columnWidth(1)))
    with patch.object(QFileDialog, "getOpenFileName", return_value=("/tmp/player", "")):
        sd2._browse_player()
    check("浏览播放器路径填充", sd2.player_edit.text() == "/tmp/player")
    sd2.close()

    # ---------------- 8.7 StatsDialog ----------------
    print("\n--- 8.7 库统计 ---")
    from pyside_v2.dialogs.stats import StatsDialog
    stats = StatsDialog(win)
    stats.show()
    ok_stats = wait_for(app, lambda: not stats._worker.isRunning(), 8000, "stats worker")
    flush(app, 150)
    try:
        waiting_text = stats.waiting.text()
    except RuntimeError:
        waiting_text = "(已渲染结果)"
    labels = [w.text() for w in stats.body.findChildren(QLabel)]
    joined = "\n".join(labels)
    check("统计对话框渲染统计卡片", ok_stats and "视频总数" in joined and "库容量" in joined,
          waiting_text)
    check("统计对话框渲染分布区", "星级分布" in joined and "年份 Top 10" in joined,
          joined[:200])
    stats.close()
    flush(app, 80)

    # ---------------- 8.8 JavInfoDialog 边界 ----------------
    print("\n--- 8.8 JAV 信息面板边界 ---")
    from pyside_v2.dialogs.jav_info_dialog import JavInfoDialog
    from utils import jav as utils_jav
    jd = JavInfoDialog(win)
    with patch.object(QMessageBox, "information") as info_mock:
        jd._search()
    check("JAV 信息面板空番号提示", info_mock.called)
    jd.code_input.setText("NOPE-999")
    orig_search = utils_jav.search_movie_info
    utils_jav.search_movie_info = lambda c: None
    try:
        jd._search()
    finally:
        utils_jav.search_movie_info = orig_search
    check("JAV 信息面板未找到提示", "未找到" in jd.result_view.toPlainText(),
          jd.result_view.toPlainText())
    jd.close()

    # ---------------- 8.9 TaskRunnerDialog 错误/取消 ----------------
    print("\n--- 8.9 TaskRunnerDialog ---")
    from pyside_v2.dialogs.task_runner import TaskRunnerDialog

    def bad_task(progress_cb, log_cb, cancel_cb):
        raise RuntimeError("boom-test")

    td = TaskRunnerDialog("错误测试", bad_task, win)
    ok_err = wait_for(app, lambda: td.btn_close.isEnabled(), 5000, "task error")
    check("TaskRunnerDialog 错误态显示",
          ok_err and "错误" in td.status_label.text(), td.status_label.text())
    td.close()

    def cancel_task(progress_cb, log_cb, cancel_cb):
        for _ in range(500):
            if cancel_cb():
                return "已取消"
            time.sleep(0.01)
        return "完成"

    td2 = TaskRunnerDialog("取消测试", cancel_task, win)
    QTimer.singleShot(80, td2._cancel)
    ok_cancel = wait_for(app, lambda: td2.btn_close.isEnabled(), 5000, "task cancel")
    check("TaskRunnerDialog 取消任务",
          ok_cancel and "已取消" in td2.status_label.text(), td2.status_label.text())
    td2.close()
    flush(app, 80)


# ======================================================================
# 9. 主窗口交互 / 侧栏 / 右键菜单 / 详情操作 / 快捷键
# ======================================================================
def run_window_tests(win, app, env):
    from PySide6.QtWidgets import (
        QMessageBox, QFileDialog, QMenu, QDialog, QLabel, QPushButton, QApplication,
    )
    from PySide6.QtCore import Qt, QPointF, QPoint
    from PySide6.QtGui import QShortcut
    from PySide6.QtTest import QTest

    # ---------------- 9.1 菜单结构 ----------------
    print("\n--- 9.1 菜单结构 ---")
    mb = win.menuBar()
    top_titles = [a.text() for a in mb.actions()]
    check("菜单栏含 文件/工具/界面/帮助",
          top_titles == ["文件", "工具", "界面", "帮助"], str(top_titles))
    menus = {}
    for a in mb.actions():
        m = a.menu()
        if m:
            menus[a.text()] = [x.text() for x in m.actions() if x.text()]
    expected_menus = {
        "文件": ["扫描媒体文件", "智能媒体库更新", "导入NFO文件", "导入视频文件",
               "批量导入NFO信息", "批量导入JAVDB信息", "去重复", "去重复管理（交互式）"],
        "工具": ["标签管理", "文件夹管理", "📊 库统计", "同步打分到文件", "批量计算MD5",
               "智能去重", "文件移动管理", "清理演员信息", "重新导入元数据", "批量生成封面",
               "批量自动更新所有标签", "批量标注没有标签的文件", "批量清理文件名",
               "修正JAVDB错误信息", "快速智能媒体库更新", "⚠️ 完全重置数据库", "JAV信息面板"],
        "界面": ["列表视图", "封面墙视图", "刷新", "清空筛选", "重置界面布局"],
        "帮助": ["关于", "快捷键"],
    }
    for menu_name, expected in expected_menus.items():
        got = menus.get(menu_name, [])
        missing = [e for e in expected if e not in got]
        check(f"菜单「{menu_name}」包含全部条目", not missing, f"missing={missing}")

    # ---------------- 9.2 侧栏导航 ----------------
    print("\n--- 9.2 侧栏导航 ---")
    from pyside_v2.widgets import NavRow
    rows = win.sidebar.findChildren(NavRow)
    by_key = {r._key: r for r in rows}
    check("侧栏含全部导航/管理/文件夹项",
          all(k in by_key for k in ("all", "favorites", "recent", "notag",
                                    "actors", "tags", "folders", "settings")) and
          any(k.startswith("folder:") for k in by_key),
          str(list(by_key)))
    check("侧栏底部在线/离线统计",
          "在线" in win.sidebar._footer.text() and "离线" in win.sidebar._footer.text(),
          win.sidebar._footer.text())

    by_key["favorites"].button.click()
    flush(app, 80)
    wait_query_idle(win, app)
    exp = online_count(win, "v.stars >= 4")
    check("侧栏「收藏」筛选（★4+）",
          win.video_model.total_count == exp, f"got={win.video_model.total_count} exp={exp}")
    check("侧栏导航按钮互斥高亮",
          by_key["favorites"].button.isChecked() and
          not by_key["all"].button.isChecked())

    by_key["recent"].button.click()
    flush(app, 80)
    wait_query_idle(win, app)
    exp = online_count(win,
                       "v.file_created_time >= datetime('now','localtime','-30 days')")
    check("侧栏「最近添加」筛选",
          win.video_model.total_count == exp,
          f"got={win.video_model.total_count} exp={exp}")

    folder_row = by_key.get(f"folder:{env['media_dir']}")
    if folder_row is None:
        # 文件夹按钮可能因前面刷新重建过，重新查找
        rows = win.sidebar.findChildren(NavRow)
        folder_row = next((r for r in rows if r._key == f"folder:{env['media_dir']}"), None)
    check("侧栏含媒体库文件夹项", folder_row is not None)
    if folder_row:
        folder_row.button.click()
        flush(app, 80)
        wait_query_idle(win, app)
        exp = online_count(win, "v.source_folder LIKE ?", (env["media_dir"] + "%",))
        check("侧栏文件夹筛选",
              win.video_model.total_count == exp,
              f"got={win.video_model.total_count} exp={exp}")

    # 管理类导航 → 打开对应对话框（patch exec 避免阻塞）
    from pyside_v2.dialogs import (
        ActorBrowserDialog, TagManagerDialog, FolderManagerDialog,
    )
    from pyside_v2.dialogs.settings import SettingsDialog
    with patch.object(ActorBrowserDialog, "exec", return_value=0) as m:
        win.on_nav_changed("actors")
    check("侧栏「演员库」打开演员浏览", m.called)
    with patch.object(TagManagerDialog, "exec", return_value=0) as m:
        win.on_nav_changed("tags")
    check("侧栏「标签管理」打开标签对话框", m.called)
    with patch.object(FolderManagerDialog, "exec", return_value=0) as m:
        win.on_nav_changed("folders")
    check("侧栏「文件夹管理」打开文件夹对话框", m.called)
    with patch.object(SettingsDialog, "exec", return_value=0) as m:
        win.on_nav_changed("settings")
    check("侧栏「设置」打开设置对话框", m.called)
    win.clear_filters()
    wait_query_idle(win, app)
    flush(app, 100)

    # ---------------- 9.3 详情面板操作 ----------------
    print("\n--- 9.3 详情面板操作 ---")
    select_video(win, app, 1)
    # 布局顺序：metadata 滚动区 < 竖排按钮 < 封面
    meta_right = win.detail_meta_scroll.mapTo(
        win.detail_panel, win.detail_meta_scroll.rect().topRight()).x()
    btn_left = win.btn_play.mapTo(win.detail_panel, win.btn_play.rect().topLeft()).x()
    cover_left = win.cover_label.mapTo(win.detail_panel, win.cover_label.rect().topLeft()).x()
    check("详情布局：metadata < 按钮列 < 封面",
          meta_right < btn_left < cover_left,
          f"meta_right={meta_right} btn_left={btn_left} cover_left={cover_left}")
    check("按钮竖排一列（播放/保存/更多）",
          win.btn_play.x() == win.btn_save.x() == win.btn_more.x() and
          win.btn_play.y() < win.btn_save.y() < win.btn_more.y())
    body = win.detail_meta_scroll.widget()
    check("metadata 多列同处一个垂直滚动区",
          win.meta_col_basic.parent() is body and
          win.meta_col_javdb.parent() is body and
          win.meta_col_misc.parent() is body)
    check("有 JAVDB 数据的视频显示 JAVDB 列", win.meta_col_javdb.isVisible())
    # 常用字段在首屏无需下滑
    vp = win.detail_meta_scroll.viewport()
    def _y_in_vp(w):
        return w.mapTo(vp, w.rect().topLeft()).y()
    vsize = vp.height()
    check("标题/星级/标签/演员/路径位于顶部首屏可见",
          all(0 <= _y_in_vp(w) < vsize for w in (
              win.detail_title_edit, win.detail_stars_label,
              win.detail_tags_edit, win.actor_links_container,
              win.detail_path_edit)),
          f"vp_h={vsize} ys={[ _y_in_vp(w) for w in (win.detail_title_edit, win.detail_stars_label, win.detail_tags_edit, win.actor_links_container, win.detail_path_edit)]}")
    # 演员仅可点击跳转，不可编辑
    actor_links = [w for w in win.detail_panel.findChildren(QLabel)
                   if w.objectName() == "actorLink"]
    check("演员显示为可点击链接且不可编辑",
          {l.text() for l in actor_links} >= {"测试演员甲", "测试演员乙"} and
          not hasattr(win, "detail_actors_edit"),
          str([l.text() for l in actor_links]))
    import pyside_v2.dialogs.actor_detail as actor_detail_mod
    link_jia = next(l for l in actor_links if l.text() == "测试演员甲")
    with patch.object(actor_detail_mod.ActorDetailWindow, "exec", return_value=0) as m:
        QTest.mouseClick(link_jia, Qt.LeftButton)
        flush(app, 80)
    check("点击演员链接打开演员详情", m.called)
    # 路径只读可选可复制
    check("路径字段只读且包含文件名",
          win.detail_path_edit.isReadOnly() and
          os.path.basename(win.detail_path_edit.text()) ==
          os.path.basename(env["paths"][1]),
          win.detail_path_edit.text())
    win.btn_copy_path.click()
    check("路径复制按钮生效",
          QApplication.clipboard().text() == win.detail_path_edit.text())

    # 非 JAV（国产）视频自动隐藏 JAVDB 列，且可手动展开
    select_video(win, app, 4)
    check("无 JAVDB 数据的视频隐藏 JAVDB 列",
          not win.meta_col_javdb.isVisible())
    win.btn_toggle_javdb.click()
    flush(app, 60)
    check("可手动展开 JAVDB 列", win.meta_col_javdb.isVisible())
    win.btn_toggle_javdb.click()
    flush(app, 60)
    check("可再次收起 JAVDB 列", not win.meta_col_javdb.isVisible())
    select_video(win, app, 1)
    check("切回 JAV 视频恢复 JAVDB 列",
          win.meta_col_javdb.isVisible() and
          win.detail_magnet_edit.toPlainText().count("magnet:") == 2)

    # 详情星级点击（真实鼠标事件点第 5 星 → 设 5 星）
    char_w = win.detail_stars_label.fontMetrics().horizontalAdvance("★") or 16
    QTest.mouseClick(
        win.detail_stars_label, Qt.LeftButton, Qt.NoModifier,
        QPoint(int(char_w * 4 + char_w / 2), 8))
    flush(app, 120)
    wait_query_idle(win, app)
    check("详情星级标签鼠标点击设置星级（5 星）",
          db_one(env["db_path"], "SELECT stars FROM videos WHERE id=1") == 5,
          str(db_one(env["db_path"], "SELECT stars FROM videos WHERE id=1")))
    win._set_stars([1], 3)
    flush(app, 100)
    wait_query_idle(win, app)
    check("恢复 v1 星级为 3", db_one(env["db_path"], "SELECT stars FROM videos WHERE id=1") == 3)
    select_video(win, app, 1)
    # 快捷键 _quick_set_star
    win._quick_set_star(2)
    flush(app, 100)
    wait_query_idle(win, app)
    check("快捷键打分 _quick_set_star(2)",
          db_one(env["db_path"], "SELECT stars FROM videos WHERE id=1") == 2,
          str(db_one(env["db_path"], "SELECT stars FROM videos WHERE id=1")))
    win._set_stars([1], 3)
    flush(app, 100)
    wait_query_idle(win, app)
    select_video(win, app, 1)

    # 详情按钮：播放 / 保存
    with patch("subprocess.Popen") as p:
        win.btn_play.click()
        flush(app, 60)
    check("详情播放按钮生效", p.called)

    # 全字段编辑 + 保存
    edit_vid, edit_path = add_test_video(
        env, "EDITALL-001 全字段.mp4", color="deepskyblue", stars=0, tags="旧标签")
    conn = sqlite3.connect(env["db_path"])
    conn.execute(
        "INSERT INTO javdb_info (video_id, javdb_code, javdb_title, release_date, "
        "score, studio, series, magnet_links) VALUES (?,?,?,?,?,?,?,?)",
        (edit_vid, "OLD-001", "旧JAVDB标题", "2020-01-01", 3.0, "旧片商", "旧系列",
         json.dumps(["magnet:?xt=urn:btih:OLD"])))
    conn.execute(
        "INSERT INTO tags (tag_name) VALUES ('标签J1'), ('标签J2')")
    conn.commit()
    conn.close()
    win.load_videos()
    wait_query_idle(win, app)
    flush(app, 100)
    check("定位并选中全字段测试视频", select_video(win, app, edit_vid))
    win.detail_title_edit.setText("全字段编辑标题")
    win.detail_tags_edit.setText("标签甲, 标签乙")
    win.detail_desc_edit.setPlainText("新的详细描述\n第二行")
    win.detail_year_edit.setText("2026")
    win.detail_genre_edit.setText("测试分类")
    win.detail_file_size_edit.setText("2.50 MB")
    win.detail_duration_edit.setText("00:01:30")
    win.detail_resolution_edit.setText("1920x1080")
    win.detail_created_edit.setText("2026-11-11 11:11:11")
    win.detail_code_edit.setText("EDIT-001")
    win.detail_javdb_title_edit.setText("编辑JAVDB标题")
    win.detail_javdb_tags_edit.setText("标签J1, 标签J2")
    win.detail_score_edit.setText("4.8")
    win.detail_release_date_edit.setText("2026-12-01")
    win.detail_studio_edit.setText("编辑片商")
    win.detail_series_edit.setText("编辑系列")
    win.detail_magnet_edit.setPlainText(
        "magnet:?xt=urn:btih:AAAA\nmagnet:?xt=urn:btih:BBBB")
    # 路径只读，尝试 setText 也不应参与保存
    win.detail_path_edit.setText("/tmp/should-not-save.mp4")
    win.btn_save.click()
    flush(app, 150)
    wait_query_idle(win, app)
    erow = sqlite3.connect(env["db_path"]).execute(
        "SELECT title, tags, description, year, genre, file_size, duration, "
        "resolution, file_created_time, file_path FROM videos WHERE id=?",
        (edit_vid,)).fetchone()
    check("保存全部基础/文件字段",
          erow[:5] == ("全字段编辑标题", "标签甲, 标签乙", "新的详细描述\n第二行", 2026, "测试分类") and
          erow[5] == int(2.5 * 1024 * 1024) and erow[6] == 90 and
          erow[7] == "1920x1080" and erow[8] == "2026-11-11 11:11:11",
          str(erow))
    check("只读路径不被保存修改", erow[9] == edit_path, str(erow[9]))
    jrow = sqlite3.connect(env["db_path"]).execute(
        "SELECT javdb_code, javdb_title, release_date, score, studio, series, magnet_links "
        "FROM javdb_info WHERE video_id=?", (edit_vid,)).fetchone()
    check("保存全部 JAVDB 字段与磁力链接",
          jrow is not None and jrow[0] == "EDIT-001" and
          jrow[1] == "编辑JAVDB标题" and jrow[2] == "2026-12-01" and
          abs(jrow[3] - 4.8) < 1e-6 and jrow[4] == "编辑片商" and
          jrow[5] == "编辑系列" and "AAAA" in (jrow[6] or "") and
          "BBBB" in (jrow[6] or ""), str(jrow))
    jtags = [r[0] for r in sqlite3.connect(env["db_path"]).execute(
        "SELECT t.tag_name FROM javdb_info j "
        "JOIN javdb_info_tags jit ON jit.javdb_info_id=j.id "
        "JOIN javdb_tags t ON jit.tag_id=t.id WHERE j.video_id=?",
        (edit_vid,)).fetchall()]
    check("保存 JAVDB 标签关联", sorted(jtags) == ["标签J1", "标签J2"], str(jtags))
    check("保存后详情表单已刷新",
          win.detail_title_edit.text() == "全字段编辑标题" and
          win.detail_score_edit.text() == "4.8" and
          win.btn_copy_magnets.text() == "复制全部 (2)",
          f"{win.detail_title_edit.text()} / {win.detail_score_edit.text()}")

    # 无效值校验：不写入
    win.detail_year_edit.setText("不是年份")
    with patch.object(QMessageBox, "critical") as err_mock:
        win.btn_save.click()
        flush(app, 80)
    check("非法年份校验阻止保存", err_mock.called)
    check("非法值未写入 DB",
          db_one(env["db_path"], "SELECT year FROM videos WHERE id=?", (edit_vid,)) == 2026)
    win.load_detail(edit_vid)
    flush(app, 80)

    # 点星不覆盖未保存的表单编辑
    win.detail_title_edit.setText("尚未保存的标题")
    win._set_stars([edit_vid], 4)
    flush(app, 100)
    wait_query_idle(win, app)
    check("点星更新星级但不重置未保存表单",
          win.detail_title_edit.text() == "尚未保存的标题" and
          db_one(env["db_path"], "SELECT stars FROM videos WHERE id=?", (edit_vid,)) == 4,
          win.detail_title_edit.text())
    select_video(win, app, 1)

    # 更多菜单
    import pyside_v2.windows.main_window as mw_mod

    class _CapturingMenu(QMenu):
        captured_actions = []

        def exec(self, *a, **k):
            type(self).captured_actions = [x.text() for x in self.actions()]
            return None

    with patch.object(mw_mod, "QMenu", _CapturingMenu):
        win._show_more_menu()
    more = _CapturingMenu.captured_actions
    check("更多菜单含全部操作项",
          all(any(k in t for t in more)
              for k in ("设置星级", "添加标签", "更新 JAVDB", "刷新封面", "打开目录", "删除视频")),
          str(more))

    # 打开目录 / 在文件管理器中显示 / 播放（mock subprocess.Popen）
    with patch("subprocess.Popen") as p:
        win._open_current_dir()
    check("打开目录调用系统命令", p.called, str(p.call_args))
    with patch("subprocess.Popen") as p:
        win._show_in_finder(1)
    check("在文件管理器中显示调用 open -R",
          p.called and p.call_args[0][0][0] == "open")
    with patch("subprocess.Popen") as p:
        win._play_video(1)
    check("播放调用系统默认播放器",
          p.called and p.call_args[0][0][0] == "open")
    with patch("subprocess.Popen") as p:
        win._play_current()
    check("Space 播放当前视频", p.called)
    win.core_settings.set("player_path", "/usr/bin/true")
    with patch("subprocess.Popen") as p:
        win._play_video(1)
    check("自定义播放器生效",
          p.called and p.call_args[0][0] == ["/usr/bin/true", env["paths"][1]])
    win.core_settings.set("player_path", "")

    # 复制文件路径
    win._copy_path(1)
    from PySide6.QtWidgets import QApplication
    check("复制文件路径到剪贴板",
          QApplication.clipboard().text() == env["paths"][1],
          QApplication.clipboard().text())

    # 右键菜单（表格 + 封面墙）
    _r1 = row_index_for_id(win, 1)
    win.video_table.selectRow(_r1)
    win.video_table.scrollTo(win.video_model.index(_r1, 0))
    flush(app, 100)
    rect = win.video_table.visualRect(win.video_model.index(_r1, 0))
    with patch.object(mw_mod, "QMenu", _CapturingMenu):
        win.show_context_menu(rect.center())
    check("表格右键菜单（单选）包含常用项",
          all(any(k in t for t in _CapturingMenu.captured_actions)
              for k in ("播放", "复制文件路径", "移动到", "清理文件名", "刷新封面", "删除视频")),
          str(_CapturingMenu.captured_actions))
    win._switch_view(1)
    flush(app, 80)
    wait_for(app, lambda: win.cover_model.rowCount() > 0 and
             len(win.cover_model._pixmaps) > 0, 10000, "cover wall ready")
    win.cover_wall.select_video_by_id(1)
    flush(app, 100)
    _CapturingMenu.captured_actions = []
    idx = win.cover_model.index(0, 0)
    crect = win.cover_wall.visualRect(idx)
    with patch.object(mw_mod, "QMenu", _CapturingMenu):
        win.show_cover_context_menu(crect.center())
    check("封面墙右键菜单可弹出", bool(_CapturingMenu.captured_actions),
          str(_CapturingMenu.captured_actions))
    win._switch_view(0)
    flush(app, 80)

    # 详情演员链接
    import pyside_v2.dialogs.actor_detail as actor_detail_mod
    with patch.object(actor_detail_mod.ActorDetailWindow, "exec", return_value=0) as m:
        win._open_actor_detail("测试演员甲")
    check("详情演员链接打开演员详情", m.called)
    # 磁力链接复制
    select_video(win, app, 1)
    win._copy_magnet_all(["magnet:?xt=urn:btih:1111"])
    check("复制全部磁力链接", "1111" in QApplication.clipboard().text())

    # ---------------- 9.4 更新元数据 / 清理文件名 / 导入NFO ----------------
    print("\n--- 9.4 单条元数据/文件名/NFO ---")
    meta_vid, meta_path = add_test_video(
        env, "META-001 元数据.mp4", color="navy",
        duration=0, resolution="", file_created_time=None)
    db_exec(env["db_path"], "UPDATE videos SET file_size=0 WHERE id=?", (meta_vid,))
    win._update_metadata([meta_vid])
    flush(app, 150)
    wait_query_idle(win, app)
    mrow = sqlite3.connect(env["db_path"]).execute(
        "SELECT duration, resolution, file_size, file_created_time "
        "FROM videos WHERE id=?", (meta_vid,)).fetchone()
    check("更新元数据写库（时长/分辨率/大小/创建时间）",
          mrow is not None and mrow[0] and mrow[1] == "160x120" and
          (mrow[2] or 0) > 0 and mrow[3], str(mrow))

    # 单条清理文件名
    messy_vid, messy_path = add_test_video(
        env, "[site] CLEAN-001 测试 文件.mp4", color="olive")
    win._clean_filename_single(messy_vid)
    flush(app, 100)
    wait_query_idle(win, app)
    new_path = db_one(env["db_path"], "SELECT file_path FROM videos WHERE id=?", (messy_vid,))
    check("单条清理文件名重命名并写库",
          new_path and os.path.basename(new_path) == "CLEAN-001测试文件.mp4" and
          os.path.exists(new_path), str(new_path))

    # 批量清理文件名（当前筛选）
    bclean_ids = []
    for i, nm in enumerate(("[site] BATCHCLEAN-A.mp4", "[site] BATCHCLEAN-B.mp4")):
        vid, path = add_test_video(env, nm, color="orange")
        bclean_ids.append((vid, path))
    win.search_input.setText("BATCHCLEAN")
    win._on_search()
    flush(app, 80)
    wait_query_idle(win, app)
    wait_for(app, lambda: win.video_model.total_count == 2, 5000, "batchclean filter")
    with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
        drv_bc = drive_task(win, app, win.on_batch_clean_filenames)
    check("批量清理文件名（当前筛选）成功 2",
          drv_bc.task_summary is not None and "成功 2" in drv_bc.task_summary,
          str(drv_bc.task_summary))
    win.clear_filters()
    wait_query_idle(win, app)
    check("批量清理后文件名规范化",
          all(os.path.exists(os.path.join(env["media_dir"], f"BATCHCLEAN-{c}.mp4"))
              for c in ("A", "B")),
          str(os.listdir(env["media_dir"])[:10]))

    # 单条导入 NFO
    nfo_vid, nfo_path = add_test_video(env, "NFOSINGLE-001 单条.mp4", color="pink")
    nfo_single = os.path.splitext(nfo_path)[0] + ".nfo"
    Path(nfo_single).write_text(
        "<movie><title>单条NFO标题</title><genre>动作</genre><year>2025</year>"
        "<actor><name>NFO演员甲</name></actor><tag>NFO标签</tag></movie>",
        encoding="utf-8")
    with patch.object(QFileDialog, "getOpenFileName", return_value=(nfo_single, "")):
        win._import_nfo_single(nfo_vid)
    flush(app, 100)
    wait_query_idle(win, app)
    nrow = sqlite3.connect(env["db_path"]).execute(
        "SELECT title, genre, year, tags FROM videos WHERE id=?", (nfo_vid,)).fetchone()
    check("单条导入 NFO 更新字段",
          nrow == ("单条NFO标题", "动作", 2025, "NFO标签"), str(nrow))
    nactor = db_one(
        env["db_path"],
        "SELECT COUNT(*) FROM video_actors va JOIN actors a ON va.actor_id=a.id "
        "WHERE va.video_id=? AND a.name='NFO演员甲'", (nfo_vid,))
    check("单条导入 NFO 关联演员", nactor == 1, str(nactor))

    # 菜单「导入NFO文件」多选
    nfo2_vid, nfo2_path = add_test_video(env, "NFOMENU-001 菜单.mp4", color="gray")
    nfo_menu = os.path.splitext(nfo2_path)[0] + ".nfo"
    Path(nfo_menu).write_text(
        "<movie><title>菜单NFO标题</title><year>2024</year></movie>", encoding="utf-8")
    with patch.object(QFileDialog, "getOpenFileNames", return_value=([nfo_menu], "")), \
         patch.object(QMessageBox, "information"):
        win.on_import_nfo()
    flush(app, 100)
    wait_query_idle(win, app)
    check("菜单导入NFO文件生效",
          db_one(env["db_path"], "SELECT title FROM videos WHERE id=?", (nfo2_vid,)) ==
          "菜单NFO标题")

    # ---------------- 9.5 旋转 / 复制迁移 JavSP / 删除 / 移动 ----------------
    print("\n--- 9.5 旋转/迁移/删除/移动 ---")
    rot_vid, rot_path = add_test_video(env, "ROTATE-001 旋转.mp4", color="beige")
    db_exec(env["db_path"], "UPDATE videos SET thumbnail_data=NULL WHERE id=?", (rot_vid,))
    with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
        win._rotate_video(rot_vid, 90)
    ok_rot = wait_for(
        app,
        lambda: hasattr(win, "_rotate_worker") and
                not win._rotate_worker.isRunning() and
                db_one(env["db_path"],
                       "SELECT length(thumbnail_data) FROM videos WHERE id=?",
                       (rot_vid,)) not in (None, 0),
        30000, "rotate worker")
    flush(app, 200)
    _, rot_res = win.core.get_video_info(rot_path)
    check("旋转视频 90° 完成并刷新封面",
          ok_rot and rot_res == "120x160", f"res={rot_res} msg={win.status_bar.currentMessage()}")

    # 复制 JavSP（视频 + 侧车文件 + 新库记录）
    jsp_copy_vid, jsp_copy_path = add_test_video(
        env, "JSPCOPY-001 复制.mp4", color="salmon")
    sidecar = os.path.splitext(jsp_copy_path)[0] + ".nfo"
    Path(sidecar).write_text("<movie><title>侧车NFO</title></movie>", encoding="utf-8")
    copy_target = os.path.join(env["env_dir"], "jsp_copy_target")
    os.makedirs(copy_target, exist_ok=True)
    with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
        win._migrate_javsp([jsp_copy_vid], copy_target, is_copy=True)
    flush(app, 120)
    check("复制 JavSP：目标视频与侧车文件存在",
          os.path.exists(os.path.join(copy_target, "JSPCOPY-001 复制.mp4")) and
          os.path.exists(os.path.join(copy_target, "JSPCOPY-001 复制.nfo")),
          str(os.listdir(copy_target)))
    check("复制 JavSP：新库记录写入",
          db_one(env["db_path"],
                 "SELECT COUNT(*) FROM videos WHERE file_path LIKE ?",
                 (copy_target + "%",)) == 1)

    # 迁移 JavSP（移动视频 + 侧车 + 更新库记录）
    jsp_mig_vid, jsp_mig_path = add_test_video(
        env, "JSPMIG-001 迁移.mp4", color="khaki")
    sidecar2 = os.path.splitext(jsp_mig_path)[0] + ".nfo"
    Path(sidecar2).write_text("<movie><title>迁移侧车</title></movie>", encoding="utf-8")
    mig_target = os.path.join(env["env_dir"], "jsp_mig_target")
    os.makedirs(mig_target, exist_ok=True)
    with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
        win._migrate_javsp([jsp_mig_vid], mig_target, is_copy=False)
    flush(app, 120)
    new_mig_path = db_one(
        env["db_path"], "SELECT file_path FROM videos WHERE id=?", (jsp_mig_vid,))
    check("迁移 JavSP：视频与侧车移动到目标",
          new_mig_path and new_mig_path.startswith(mig_target) and
          os.path.exists(new_mig_path) and
          os.path.exists(os.path.splitext(new_mig_path)[0] + ".nfo") and
          not os.path.exists(jsp_mig_path),
          str(new_mig_path))

    # 移动单个 / 批量
    move_target = os.path.join(env["env_dir"], "move_target")
    os.makedirs(move_target, exist_ok=True)
    mv_vid, mv_path = add_test_video(env, "MOVES-001 移动.mp4", color="lavender")
    win._move_single(mv_vid, move_target)
    flush(app, 80)
    wait_query_idle(win, app)
    check("单个移动文件并更新库路径",
          db_one(env["db_path"], "SELECT file_path FROM videos WHERE id=?", (mv_vid,)) ==
          os.path.join(move_target, "MOVES-001 移动.mp4") and
          os.path.exists(os.path.join(move_target, "MOVES-001 移动.mp4")))
    bmv = [add_test_video(env, f"MOVE-B{i} 批量.mp4", color="orchid") for i in (1, 2)]
    win._batch_move([v for v, _ in bmv], move_target)
    flush(app, 80)
    wait_query_idle(win, app)
    check("批量移动文件并更新库路径",
          all(db_one(env["db_path"], "SELECT file_path FROM videos WHERE id=?", (v,)) ==
              os.path.join(move_target, os.path.basename(p)) and
              os.path.exists(os.path.join(move_target, os.path.basename(p)))
              for v, p in bmv))

    # 删除视频（回收站 + 删库记录）
    del_vid, del_path = add_test_video(env, "DELETE-001 删除.mp4", color="silver")
    with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
        win._delete_videos([del_vid])
    flush(app, 100)
    wait_query_idle(win, app)
    check("删除视频移除库记录",
          db_one(env["db_path"], "SELECT COUNT(*) FROM videos WHERE id=?", (del_vid,)) == 0)

    # ---------------- 9.6 快捷键 / 工具栏 / 其他菜单动作 ----------------
    print("\n--- 9.6 快捷键/工具栏/菜单动作 ---")
    shortcuts = win.findChildren(QShortcut)
    check("快捷键已注册（含 Ctrl+R/F、0-5、Space/Enter、数字打分）",
          len(shortcuts) == 22, str(len(shortcuts)))
    win.search_input.setText("abc")
    win._focus_search()
    flush(app, 80)
    check("Ctrl+F 聚焦搜索框并全选",
          win.search_input.selectedText() == "abc",
          f"selected={win.search_input.selectedText()!r}")
    win.search_input.setText("")
    win._on_search()
    flush(app, 60)

    win.on_header_clicked("size")
    flush(app, 80)
    wait_query_idle(win, app)
    ind = win.video_table.horizontalHeader().sortIndicatorSection()
    keys = win.video_model.column_keys
    check("表头点击排序切换并显示箭头",
          win.core.sort_column_name == "size" and keys[ind] == "size",
          f"ind={ind} key={keys[ind] if 0 <= ind < len(keys) else None}")
    win.clear_filters()
    wait_query_idle(win, app)

    # 列表内点击星级
    star_vid, _ = add_test_video(env, "STARCLICK-001 点星.mp4", color="coral")
    win.load_videos()
    wait_query_idle(win, app)
    flush(app, 100)
    win._on_star_clicked_in_list(star_vid, 5)
    flush(app, 100)
    wait_query_idle(win, app)
    check("列表点击星级列设置 5 星",
          db_one(env["db_path"], "SELECT stars FROM videos WHERE id=?", (star_vid,)) == 5)
    win._on_star_clicked_in_list(star_vid, 5)
    flush(app, 100)
    wait_query_idle(win, app)
    check("再点同一星降一级（5→4）",
          db_one(env["db_path"], "SELECT stars FROM videos WHERE id=?", (star_vid,)) == 4)

    # 视图切换按钮
    win.btn_view_wall.click()
    flush(app, 80)
    check("顶部按钮切换封面墙", win.view_stack.currentIndex() == 1)
    win.btn_view_table.click()
    flush(app, 80)
    check("顶部按钮切回列表", win.view_stack.currentIndex() == 0)

    # Enter 快捷键为当前视频生成封面
    select_video(win, app, 1)
    db_exec(env["db_path"], "UPDATE videos SET thumbnail_data=NULL WHERE id=1")
    win.load_detail(1)
    flush(app, 80)
    win._gen_thumb_current()
    flush(app, 150)
    check("Enter 为当前视频生成封面",
          db_one(env["db_path"], "SELECT length(thumbnail_data) FROM videos WHERE id=1")
          not in (None, 0))

    # 重置界面布局
    win.video_table.setColumnWidth(0, 333)
    win.on_reset_gui_layout()
    flush(app, 60)
    check("重置界面布局恢复默认列宽",
          win.video_table.columnWidth(0) == win.core.default_columns.get("javdb_code", {}).get("width", 100),
          str(win.video_table.columnWidth(0)))

    # 帮助菜单
    with patch.object(QMessageBox, "about") as m:
        win.show_about()
    check("关于对话框可弹出", m.called)
    with patch.object(QMessageBox, "information") as m:
        win.show_shortcuts()
    check("快捷键说明对话框可弹出", m.called)

    # 文件移动管理（信息提示）
    with patch.object(QMessageBox, "information") as m:
        win.on_file_move_manager()
    check("文件移动管理提示可弹出", m.called)

    # 各菜单/按钮打开的对话框（patch exec）
    from pyside_v2.dialogs import ImportVideosDialog
    from pyside_v2.dialogs.duplicates import DuplicatesDialog
    from pyside_v2.dialogs.smart_update_dialog import SmartUpdateDialog
    from pyside_v2.dialogs.jav_info_dialog import JavInfoDialog
    from pyside_v2.dialogs.stats import StatsDialog
    with patch.object(ImportVideosDialog, "exec", return_value=0) as m:
        win.btn_scan.click()
        flush(app, 60)
    check("导入视频按钮打开导入对话框", m.called)
    with patch.object(DuplicatesDialog, "exec", return_value=0) as m:
        win.on_open_duplicates()
    check("菜单「去重复管理（交互式）」打开对话框", m.called)
    with patch.object(StatsDialog, "exec", return_value=0) as m:
        win.on_open_stats()
    check("菜单「库统计」打开对话框", m.called)
    with patch.object(JavInfoDialog, "exec", return_value=0) as m:
        win.open_jav_info_dialog()
    check("菜单「JAV信息面板」打开对话框", m.called)
    with patch.object(SmartUpdateDialog, "exec", return_value=0) as m:
        win.on_quick_smart_media_update()
    check("菜单「快速智能媒体库更新」打开对话框", m.called)


# ======================================================================
# 10. 全部批量任务（batch_tasks）
# ======================================================================
def run_batch_tests(win, app, env):
    from PySide6.QtWidgets import QMessageBox
    from utils import jav as utils_jav

    # ---------------- 10.1 批量自动标签（mock 分析器） ----------------
    print("\n--- 10.1 批量自动标签 ---")
    called_paths = []
    orig_auto_tag = win.core.auto_tag_video

    def fake_auto_tag(path, use_retry=False):
        called_paths.append(path)
        return True, "已添加标签: 测试标签"

    win.core.auto_tag_video = fake_auto_tag
    try:
        tag_vid, tag_path = add_test_video(env, "AUTOTAG-001 标签.mp4", color="crimson", tags="")
        drv = drive_task(win, app, win.on_batch_auto_tag_all)
        check("批量自动更新所有标签任务完成",
              drv.task_summary is not None and "自动标签完成" in drv.task_summary and
              tag_path in called_paths,
              f"{drv.task_summary} called={len(called_paths)}")
        tag_vid2, tag_path2 = add_test_video(env, "AUTOTAG-002 无标签.mp4", color="gold", tags="")
        called_paths.clear()
        drv = drive_task(win, app, win.on_batch_auto_tag_no_tags)
        check("批量标注无标签文件任务完成",
              drv.task_summary is not None and "自动标签完成" in drv.task_summary and
              tag_path2 in called_paths,
              f"{drv.task_summary} called={len(called_paths)}")
    finally:
        win.core.auto_tag_video = orig_auto_tag

    # ---------------- 10.2 重新导入元数据 ----------------
    print("\n--- 10.2 重新导入元数据 ---")
    reimp_vid, reimp_path = add_test_video(
        env, "REIMPORT-001 元数据.mp4", color="olive",
        duration=0, resolution="", file_created_time=None)
    db_exec(env["db_path"],
            "UPDATE videos SET source_folder='' WHERE id=?", (reimp_vid,))
    drv = drive_task(win, app, win.on_reimport_metadata)
    check("重新导入元数据任务完成",
          drv.task_summary is not None and "重新导入元数据完成" in drv.task_summary,
          str(drv.task_summary))
    rr = sqlite3.connect(env["db_path"]).execute(
        "SELECT duration, resolution, file_created_time, source_folder "
        "FROM videos WHERE id=?", (reimp_vid,)).fetchone()
    check("重新导入元数据补齐字段",
          rr is not None and rr[0] and rr[1] == "160x120" and rr[2] and
          rr[3] == os.path.dirname(reimp_path), str(rr))

    # ---------------- 10.3 同步打分到文件名 ----------------
    print("\n--- 10.3 同步打分到文件名 ---")
    sync_vid, sync_path = add_test_video(env, "SYNCSTAR-001 打分.mp4", color="teal", stars=3)
    drv = drive_task(win, app, win.on_sync_stars_to_filename)
    new_sync = db_one(env["db_path"], "SELECT file_path FROM videos WHERE id=?", (sync_vid,))
    check("同步打分重命名（3星 → !! 前缀）",
          new_sync == os.path.join(env["media_dir"], "!!SYNCSTAR-001 打分.mp4") and
          os.path.exists(new_sync), str(new_sync))
    drv = drive_task(win, app, win.on_sync_stars_to_filename)
    check("同步打分幂等（重命名 0）",
          drv.task_summary is not None and "重命名 0" in drv.task_summary,
          str(drv.task_summary))

    # ---------------- 10.4 批量计算 MD5 ----------------
    print("\n--- 10.4 批量计算 MD5 ---")
    md5_vid, _ = add_test_video(env, "MD5TEST-001 校验.mp4", color="plum", md5_hash=None)
    db_exec(env["db_path"], "UPDATE videos SET md5_hash=NULL WHERE id=?", (md5_vid,))
    drv = drive_task(win, app, win.on_batch_calculate_md5)
    got_md5 = db_one(env["db_path"], "SELECT md5_hash FROM videos WHERE id=?", (md5_vid,))
    check("批量计算 MD5 写入 32 位哈希",
          drv.task_summary is not None and "MD5 计算完成" in drv.task_summary and
          isinstance(got_md5, str) and len(got_md5) == 32,
          f"{drv.task_summary} md5={got_md5}")

    # ---------------- 10.5 去重（智能去重 / 去重复） ----------------
    print("\n--- 10.5 去重 ---")
    dedupe_dir = os.path.join(env["env_dir"], "dedupe_staging")
    os.makedirs(dedupe_dir, exist_ok=True)

    def make_dup_pair(label, stars_pair, color="chocolate"):
        src = os.path.join(dedupe_dir, f"_{label}.mp4")
        _gen_video_unique(src, color)
        data = Path(src).read_bytes()
        md5 = hashlib.md5(data).hexdigest()
        ids = []
        for i, st in enumerate(stars_pair):
            p = os.path.join(dedupe_dir, f"{label}-{i}.mp4")
            Path(p).write_bytes(data)
            conn = sqlite3.connect(env["db_path"])
            cur = conn.cursor()
            cur.execute(
                """INSERT INTO videos
                   (file_path, file_name, file_size, md5_hash, title, stars, tags,
                    is_nas_online, source_folder)
                   VALUES (?,?,?,?,?,?,?,1,?)""",
                (p, os.path.basename(p), len(data), md5, os.path.basename(p), st, "",
                 dedupe_dir))
            ids.append(cur.lastrowid)
            conn.commit()
            conn.close()
        os.unlink(src)
        return ids, md5

    dup_smart, md5_smart = make_dup_pair("SMARTDUP", (1, 5), color="chocolate")
    drv = drive_task(win, app, win.on_smart_remove_duplicates)
    check("智能去重任务执行完成",
          drv.task_summary is not None and "去重完成：删除 1" in drv.task_summary,
          str(drv.task_summary))
    kept = db_one(env["db_path"], "SELECT id FROM videos WHERE md5_hash=?", (md5_smart,))
    check("智能去重保留高星项（id=%s）" % dup_smart[1], kept == dup_smart[1], str(kept))
    check("智能去重删除的重复文件已移出磁盘",
          not os.path.exists(os.path.join(dedupe_dir, "SMARTDUP-0.mp4")))

    dup_plain, md5_plain = make_dup_pair("PLAINDUP", (2, 2), color="saddlebrown")
    with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
        drv = drive_task(win, app, win.on_remove_duplicates)
    check("去重复菜单执行完成",
          drv.task_summary is not None and "去重完成：删除 1" in drv.task_summary,
          str(drv.task_summary))
    kept2 = db_one(env["db_path"], "SELECT id FROM videos WHERE md5_hash=?", (md5_plain,))
    check("去重复保留一条记录", kept2 in dup_plain, str(kept2))

    # ---------------- 10.6 清理演员信息 ----------------
    print("\n--- 10.6 清理演员信息 ---")
    conn = sqlite3.connect(env["db_path"])
    conn.execute("INSERT INTO actors (name) VALUES ('孤立演员ZZZ')")
    conn.commit()
    conn.close()
    with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
        drv = drive_task(win, app, win.on_clean_actor_data)
    check("清理演员任务完成",
          drv.task_summary is not None and "演员清理完成" in drv.task_summary,
          str(drv.task_summary))
    check("孤立演员已清理",
          db_one(env["db_path"], "SELECT COUNT(*) FROM actors WHERE name='孤立演员ZZZ'") == 0)

    # ---------------- 10.7 批量导入 NFO ----------------
    print("\n--- 10.7 批量导入 NFO ---")
    bnfo_vid, bnfo_path = add_test_video(env, "BATCHNFO-001 批量.mp4", color="indigo")
    bnfo_file = os.path.splitext(bnfo_path)[0] + ".nfo"
    Path(bnfo_file).write_text(
        "<movie><title>批量NFO标题</title><genre>剧情</genre><year>2023</year>"
        "<actor><name>批量NFO演员</name></actor></movie>", encoding="utf-8")
    drv = drive_task(win, app, win.on_batch_import_nfo_for_no_actors)
    check("批量导入 NFO 任务完成（至少成功 1）",
          drv.task_summary is not None and "成功" in drv.task_summary and
          "成功 0" not in drv.task_summary,
          str(drv.task_summary))
    check("批量导入 NFO 更新目标视频",
          db_one(env["db_path"], "SELECT title FROM videos WHERE id=?", (bnfo_vid,)) ==
          "批量NFO标题")

    # ---------------- 10.8 批量导入 JAVDB ----------------
    print("\n--- 10.8 批量导入 JAVDB ---")
    bjdb_vid, _ = add_test_video(env, "JAVT-001 抓取.mp4", color="skyblue")
    orig_search = utils_jav.search_movie_info

    def fake_search(code):
        if "JAVT-001" in (code or ""):
            return {
                "video_id": "JAVT-001",
                "detail_url": "https://example.invalid/JAVT-001",
                "title": "批量抓取标题",
                "release_date": "2025-02-02",
                "rating": 4.2,
                "tags": ["测试标签"],
                "actors": [{"name": "抓取演员"}],
                "magnet_links": ["magnet:?xt=urn:btih:9999999999999999999999999999999999999999"],
            }
        return None

    utils_jav.search_movie_info = fake_search
    try:
        drv = drive_task(win, app, win.on_batch_import_javdb_for_no_title)
    finally:
        utils_jav.search_movie_info = orig_search
    check("批量导入 JAVDB 任务完成并成功至少 1 条",
          drv.task_summary is not None and "成功" in drv.task_summary and
          "成功 0" not in drv.task_summary,
          str(drv.task_summary))
    check("批量导入 JAVDB 写入目标视频",
          db_one(env["db_path"],
                 "SELECT javdb_title FROM javdb_info WHERE video_id=?", (bjdb_vid,)) ==
          "批量抓取标题")

    # ---------------- 10.9 修正 JAVDB 错误标题 ----------------
    print("\n--- 10.9 修正 JAVDB 错误信息 ---")
    drv = drive_task(win, app, win.on_fix_javdb_error_titles)
    new_title = db_one(
        env["db_path"], "SELECT javdb_title FROM javdb_info WHERE video_id=2")
    check("修正 JAVDB 错误标题任务完成",
          drv.task_summary is not None and "修正" in drv.task_summary,
          str(drv.task_summary))
    check("错误标题已被修正", new_title and new_title != "官方App下載", str(new_title))

    # ---------------- 10.10 扫描媒体文件 ----------------
    print("\n--- 10.10 扫描媒体文件 ---")
    scan_name = "SCANNEW-001 扫描.mp4"
    _, scan_path = add_test_video(env, scan_name, color="peru", with_db=False)
    drv = drive_task(win, app, win.on_scan_media)
    check("扫描媒体文件任务完成",
          drv.task_summary is not None and "扫描完成" in drv.task_summary and
          "新增 1" in drv.task_summary,
          str(drv.task_summary))
    check("扫描新增文件入库",
          db_one(env["db_path"], "SELECT COUNT(*) FROM videos WHERE file_path=?",
                 (scan_path,)) == 1)

    # ---------------- 10.11 综合媒体库更新 ----------------
    print("\n--- 10.11 综合媒体库更新 ---")
    import fast_smart_media_updater as fsu
    comp_name = "COMPNEW-001 综合.mp4"
    _, comp_path = add_test_video(env, comp_name, color="cornsilk", with_db=False)
    old_min_size = fsu.SMALL_FILE_MIN_SIZE
    old_cache_file = fsu.CACHE_FILE
    fsu.SMALL_FILE_MIN_SIZE = 0
    fsu.CACHE_FILE = os.path.join(env["env_dir"], "md5_cache.json")
    try:
        drv = drive_task(win, app, win.on_comprehensive_media_update)
    finally:
        fsu.SMALL_FILE_MIN_SIZE = old_min_size
        fsu.CACHE_FILE = old_cache_file
    check("综合更新任务完成并报告新增",
          drv.task_summary is not None and "综合更新完成" in drv.task_summary and
          "新增 1" in drv.task_summary,
          str(drv.task_summary))
    check("综合更新新文件入库",
          db_one(env["db_path"], "SELECT COUNT(*) FROM videos WHERE file_path=?",
                 (comp_path,)) == 1)

    # ---------------- 10.12 导入视频文件对话框 ----------------
    print("\n--- 10.12 导入视频文件对话框 ---")
    from pyside_v2.dialogs.import_videos import ImportVideosDialog
    from PySide6.QtWidgets import QFileDialog
    imp_src_dir = os.path.join(env["env_dir"], "import_src")
    os.makedirs(imp_src_dir, exist_ok=True)
    imp_src_file = os.path.join(imp_src_dir, "NEWIMP-001 导入测试.mp4")
    _gen_video_unique(imp_src_file, "thistle")
    iv = ImportVideosDialog(win)
    combo_items = [iv.target_combo.itemText(i) for i in range(iv.target_combo.count())]
    check("导入对话框加载目标文件夹（且带 data）",
          env["media_dir"] in combo_items and
          iv.target_combo.findData(env["media_dir"]) >= 0, str(combo_items))
    with patch.object(QFileDialog, "getExistingDirectory", return_value=imp_src_dir):
        iv._add_folder()
    check("导入对话框添加源文件夹",
          iv.source_list.count() == 1 and
          iv.source_list.item(0).text().startswith("[文件夹] "))
    # 继续添加文件后移除
    with patch.object(QFileDialog, "getOpenFileNames", return_value=([imp_src_file], "")):
        iv._add_files()
    check("导入对话框添加源文件", iv.source_list.count() == 2)
    iv.source_list.setCurrentRow(1)
    iv._remove_selected()
    check("导入对话框移除选中源", iv.source_list.count() == 1)
    iv.target_combo.setCurrentText(env["media_dir"])
    iv._start_import()
    ok_imp = wait_for(
        app,
        lambda: iv._import_worker is not None and not iv._import_worker.isRunning() and
                iv.status_label.text().startswith(("完成", "未找到", "导入出错")),
        30000, "import worker")
    flush(app, 150)
    wait_query_idle(win, app)
    check("导入视频对话框完成并报告成功 1",
          ok_imp and "成功 1" in iv.status_label.text(), iv.status_label.text())
    # 清理后文件名 NEWIMP-001导入测试.mp4（空格移除）
    imported_path = os.path.join(env["media_dir"], "NEWIMP-001导入测试.mp4")
    check("导入视频已移动到目标并入库",
          os.path.exists(imported_path) and
          db_one(env["db_path"], "SELECT COUNT(*) FROM videos WHERE file_path=?",
                 (imported_path,)) == 1,
          str(os.listdir(env["media_dir"])[-5:]))
    iv.close()


# ======================================================================
# 11. 完全重置数据库 + 收尾
# ======================================================================
def run_reset_and_close(win, app, env):
    from PySide6.QtWidgets import QMessageBox
    print("\n--- 11.1 完全重置数据库 ---")
    with patch.object(QMessageBox, "critical", return_value=QMessageBox.Yes):
        drv = drive_task(win, app, win.on_full_database_reset)
    flush(app, 200)
    wait_query_idle(win, app)
    total = db_one(env["db_path"], "SELECT COUNT(*) FROM videos")
    check("完全重置数据库重新扫描完成",
          drv.task_summary is not None and "重置完成" in drv.task_summary and
          total and total > 0,
          f"{drv.task_summary} total={total}")
    check("重置后主列表有数据",
          win.video_model.total_count > 0, str(win.video_model.total_count))


def main():
    keep = "--keep" in sys.argv
    env = build_env()
    print(f"测试环境: {env['env_dir']}")

    # 锚定 runtime 目录到临时环境（必须在 import pyside_v2/utils 之前）
    sys.argv = [os.path.join(env["env_dir"], "media_library.py")]
    from utils.runtime import runtime_dir, runtime_path
    check("隔离：runtime_dir 指向临时环境",
          os.path.realpath(runtime_dir()) == os.path.realpath(env["env_dir"]))
    check("隔离：DB 指向临时库",
          os.path.realpath(runtime_path("media_library.db")) ==
          os.path.realpath(env["db_path"]))
    check("隔离：临时库 != 生产库",
          os.path.realpath(runtime_path("media_library.db")) !=
          os.path.realpath(os.path.join(_PROJECT_ROOT, "media_library.db")))

    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication(sys.argv)
    import pyside_v2.theme.theme_manager as theme_manager_mod
    theme_manager_mod._THEME_FILE = Path(env["env_dir"]) / "gui_theme.json"
    from pyside_v2.windows.main_window import MainWindow

    win = MainWindow()
    win.show()
    flush(app, 300)
    wait_query_idle(win, app)
    check("MainWindow 创建成功", win.isVisible())

    try:
        run_dialog_tests(win, app, env)
        run_window_tests(win, app, env)
        run_batch_tests(win, app, env)
        run_reset_and_close(win, app, env)
    except Exception:
        import traceback
        traceback.print_exc()
        global _failed
        _failed += 1
        _errors.append("未捕获异常（见 traceback）")
    finally:
        try:
            win.close()
            flush(app, 300)
            check("关闭后无残留运行中的 QThread",
                  all(not w.isRunning() for w in win._workers if w is not None))
        except Exception:
            pass
        if keep:
            print(f"保留测试环境: {env['env_dir']}")
        else:
            import shutil
            shutil.rmtree(env["env_dir"], ignore_errors=True)

    print("\n" + "=" * 60)
    print(f"  全量 UI E2E 结果: {_passed} 通过, {_failed} 失败")
    if _errors:
        for e in _errors:
            print(f"   ❌ {e}")
    print("=" * 60)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
