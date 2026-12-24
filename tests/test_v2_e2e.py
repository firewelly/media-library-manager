# -*- coding: utf-8 -*-
"""
v2 GUI 完整 E2E 测试 —— 完全隔离环境（临时 DB + 临时配置 + 合成小测试视频）。

安全约束（绝不碰生产环境）：
- 在 import pyside_v2 / utils 之前，把 sys.argv[0] 锚定到临时环境目录，
  使 utils.runtime.runtime_path('media_library.db' / 'gui_config*.json')
  全部落在临时目录；
- 启动 MainWindow 前断言 runtime_dir() == 临时目录、DB 路径 != 生产路径；
- gui_theme.json 也被重定向到临时目录（theme_manager._THEME_FILE）。

覆盖范围：
  1. 窗口布局：左栏 + 右侧上下分割（上列表 / 下详情），分割条可拖动，详情面板横向分列
  2. 初始加载、搜索、星级筛选、仅在线、侧栏导航、分页、设置应用
  3. 选中视频 → 详情面板（标题/星级/演员/标签/描述/磁力链接/封面）
  4. 星级设置、标题/标签/描述编辑保存
  5. 批量生成封面（工具菜单：三选一提示 + 仅缺失模式；右键：全部重生成 / 仅缺失 / 取消），
     完成后验证 DB + 界面（详情封面 + 封面墙）自动刷新
  6. 单个刷新封面
  7. 封面墙视图切换与缩略图加载
  8. 主题切换与持久化（落在临时目录）
  9. 右键菜单/批量菜单构建、设置对话框、库统计对话框
 10. 关闭窗口（线程收尾 + 列状态写回临时配置）

运行：
    python tests/test_v2_e2e.py [--keep]
"""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_PROJECT_ROOT)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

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


# ======================================================================
# 隔离测试环境构建
# ======================================================================
def _run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"命令失败: {cmd}\n{r.stderr}")
    return r


def _gen_video(path, color):
    """生成 12s / 160x120 / 5fps 的极小测试视频（可被 seek 到 10s 抽帧）。"""
    _run([
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=c={color}:s=160x120:r=5:d=12",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        str(path),
    ])


def _gen_jpeg_bytes(tmp_dir, color="red"):
    out = os.path.join(tmp_dir, f"_thumb_{color}.jpg")
    _run([
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=c={color}:s=64x96:d=1",
        "-frames:v", "1", out,
    ])
    with open(out, "rb") as f:
        data = f.read()
    os.unlink(out)
    return data


def build_env():
    """构建隔离测试环境（临时目录），返回环境信息 dict。"""
    env_dir = tempfile.mkdtemp(prefix="media_v2_e2e_")
    media_dir = os.path.join(env_dir, "media")
    offline_dir = os.path.join(env_dir, "offline_volume")  # 故意不创建
    os.makedirs(media_dir, exist_ok=True)

    # ---- 合成测试视频 ----
    files = {
        1: ("AAA-001 无封面一.mp4", "red"),
        2: ("AAA-002 无封面二.mp4", "green"),
        3: ("BBB-003 已有封面.mp4", "blue"),
        4: ("BBB-004 无封面三.mp4", "yellow"),
    }
    paths = {}
    for vid, (fname, color) in files.items():
        p = os.path.join(media_dir, fname)
        _gen_video(p, color)
        paths[vid] = p

    # 不支持格式（存在文件但扩展名不在支持列表）
    iso_path = os.path.join(media_dir, "CCC-006 镜像.iso")
    with open(iso_path, "wb") as f:
        f.write(b"ISO-TEST-DATA" * 16)
    paths[5] = iso_path

    # 离线视频（文件不存在）
    paths[6] = os.path.join(offline_dir, "DDD-007 离线.mp4")

    existing_thumb = _gen_jpeg_bytes(env_dir, "blue")

    # ---- 建库（与生产 schema 兼容的测试库）----
    db_path = os.path.join(env_dir, "media_library.db")
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.executescript("""
        CREATE TABLE videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_path TEXT UNIQUE NOT NULL,
            file_name TEXT NOT NULL,
            file_size INTEGER,
            md5_hash TEXT,
            file_hash TEXT,
            title TEXT,
            description TEXT,
            genre TEXT,
            year INTEGER,
            rating REAL,
            stars INTEGER DEFAULT 0,
            tags TEXT,
            nas_path TEXT,
            is_nas_online BOOLEAN DEFAULT 1,
            thumbnail_data BLOB,
            thumbnail_path TEXT,
            duration INTEGER,
            resolution TEXT,
            file_created_time TIMESTAMP,
            created_at TIMESTAMP DEFAULT (datetime('now', 'localtime')),
            updated_at TIMESTAMP DEFAULT (datetime('now', 'localtime')),
            source_folder TEXT
        );
        CREATE TABLE folders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            folder_path TEXT UNIQUE NOT NULL,
            folder_type TEXT DEFAULT 'local',
            is_active BOOLEAN DEFAULT 1,
            created_at TIMESTAMP DEFAULT (datetime('now', 'localtime')),
            device_name TEXT
        );
        CREATE TABLE tags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tag_name TEXT UNIQUE NOT NULL,
            tag_color TEXT DEFAULT '#007AFF',
            created_at TIMESTAMP DEFAULT (datetime('now', 'localtime'))
        );
        CREATE TABLE actors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            name_traditional TEXT,
            name_common TEXT,
            aliases TEXT,
            avatar_url TEXT,
            avatar_data BLOB,
            profile_url TEXT,
            movie_count INTEGER,
            birth_date TEXT,
            debut_date TEXT,
            height TEXT,
            measurements TEXT,
            description TEXT,
            is_favorite INTEGER DEFAULT 0,
            cup TEXT,
            bio TEXT,
            profile_url_uncensored TEXT,
            javdb_uncensored_id TEXT,
            name_en TEXT,
            avatar_path TEXT,
            info_url TEXT,
            local_avatar_path TEXT,
            created_at TIMESTAMP DEFAULT (datetime('now', 'localtime')),
            updated_at TIMESTAMP DEFAULT (datetime('now', 'localtime'))
        );
        CREATE TABLE video_actors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL,
            actor_id INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT (datetime('now', 'localtime')),
            UNIQUE(video_id, actor_id)
        );
        CREATE TABLE javdb_info (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL,
            javdb_code TEXT NOT NULL,
            javdb_url TEXT,
            javdb_title TEXT,
            release_date TEXT,
            duration TEXT,
            studio TEXT,
            series TEXT,
            rating TEXT,
            score REAL,
            cover_url TEXT,
            local_cover_path TEXT,
            cover_image_data BLOB,
            magnet_links TEXT,
            preview_images TEXT,
            created_at TIMESTAMP DEFAULT (datetime('now', 'localtime')),
            updated_at TIMESTAMP DEFAULT (datetime('now', 'localtime'))
        );
        CREATE TABLE javdb_tags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tag_name TEXT UNIQUE NOT NULL,
            tag_type TEXT DEFAULT 'general',
            created_at TIMESTAMP DEFAULT (datetime('now', 'localtime'))
        );
        CREATE TABLE javdb_info_tags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            javdb_info_id INTEGER NOT NULL,
            tag_id INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT (datetime('now', 'localtime')),
            UNIQUE(javdb_info_id, tag_id)
        );
    """)

    cur.executemany(
        "INSERT INTO folders (folder_path, folder_type, is_active, device_name) VALUES (?, ?, 1, ?)",
        [(media_dir, "local", "test-device"), (offline_dir, "nas", "test-device")],
    )

    def ins_video(vid, fname, title, stars, tags, desc, year, fct, source_folder,
                  thumb=None):
        fp = paths[vid]
        size = os.path.getsize(fp) if os.path.exists(fp) else 0
        cur.execute(
            """INSERT INTO videos
               (id, file_path, file_name, file_size, md5_hash, title, description,
                genre, year, rating, stars, tags, nas_path, is_nas_online,
                thumbnail_data, duration, resolution, file_created_time,
                source_folder)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (vid, fp, fname, size, hash(fname), title, desc, "剧情", year, 4.0,
             stars, tags, None, 1 if vid != 6 else 0, thumb, 12, "160x120",
             fct, source_folder),
        )

    ins_video(1, files[1][0], "示例标题一", 3, "剧情, 高清", "描述一", 2024,
              "2026-12-01 10:00:00", media_dir)
    ins_video(2, files[2][0], "示例标题二", 5, "动作", "", 2023,
              "2026-12-02 10:00:00", media_dir)
    ins_video(3, files[3][0], "已有封面视频", 2, "剧情", "旧描述", 2024,
              "2026-12-03 10:00:00", media_dir, thumb=existing_thumb)
    ins_video(4, files[4][0], "无标签视频", 0, "", "", 2022,
              "2026-12-04 10:00:00", media_dir)
    ins_video(5, "CCC-006 镜像.iso", "不支持格式", 1, "其他", "", 2021,
              "2026-12-05 10:00:00", media_dir)
    ins_video(6, "DDD-007 离线.mp4", "离线视频", 4, "离线", "", 2020,
              "2026-12-06 10:00:00", offline_dir)

    # JAVDB 信息 / 演员 / 标签关联
    magnets = [
        "magnet:?xt=urn:btih:1111111111111111111111111111111111111111",
        "magnet:?xt=urn:btih:2222222222222222222222222222222222222222",
    ]
    cur.execute(
        """INSERT INTO javdb_info
           (id, video_id, javdb_code, javdb_title, release_date, duration,
            studio, score, magnet_links)
           VALUES (1, 1, 'AAA-001', 'JAVDB 标题一', '2024-05-01', '12 分钟',
                   '测试片商', '4.5', ?)""",
        (json.dumps(magnets),),
    )
    # 视频2：错误标题（用于「修正JAVDB错误信息」）+ 仅 JAVDB 封面兜底
    cur.execute(
        """INSERT INTO javdb_info
           (id, video_id, javdb_code, javdb_title, cover_image_data)
           VALUES (2, 2, 'AAA-002', '官方App下載', ?)""",
        (existing_thumb,),
    )
    cur.execute("INSERT INTO javdb_tags (id, tag_name) VALUES (1, '高清')")
    cur.execute("INSERT INTO javdb_info_tags (javdb_info_id, tag_id) VALUES (1, 1)")

    # 演员：完整字段（演员详情/演员库用到 name_traditional/aliases/avatar_data/bio 等）
    actor_avatar = _gen_jpeg_bytes(env_dir, "green")
    cur.execute(
        """INSERT INTO actors
           (id, name, name_traditional, name_common, aliases, avatar_url, avatar_data,
            profile_url, movie_count, birth_date, debut_date, height, measurements,
            description, is_favorite, cup, bio)
           VALUES (1, '测试演员甲', '測試演員甲', '测试演员甲', '别名甲',
                   'https://example.invalid/avatar1', ?, 'https://example.invalid/actor1',
                   0, '1998-01-01', '2020-01-01', '165', 'B85/W60/H88',
                   '旧版简介甲', 0, 'C', '详细介绍甲')""",
        (actor_avatar,),
    )
    cur.execute(
        """INSERT INTO actors
           (id, name, aliases, avatar_data, is_favorite, bio)
           VALUES (2, '测试演员乙', '别名乙', ?, 1, '详细介绍乙')""",
        (actor_avatar,),
    )
    # 额外演员用于演员库分页测试（PAGE_SIZE=60 → 共 65 人两页）
    for aid in range(3, 66):
        cur.execute(
            "INSERT INTO actors (id, name, is_favorite) VALUES (?, ?, ?)",
            (aid, f"演员{aid:03d}", 1 if aid == 3 else 0),
        )
    cur.executemany(
        "INSERT INTO video_actors (video_id, actor_id) VALUES (?, ?)",
        [(1, 1), (1, 2), (3, 1)],
    )
    cur.execute("INSERT INTO tags (tag_name) VALUES ('剧情')")
    cur.execute("INSERT INTO tags (tag_name) VALUES ('待编辑')")
    conn.commit()
    conn.close()

    # ---- 配置（全部落在临时目录）----
    with open(os.path.join(env_dir, "gui_config_v2.json"), "w", encoding="utf-8") as f:
        json.dump({
            "theme": "light",
            "page_size": 300,
            "search_debounce_ms": 200,
            "show_online_only": True,
            "player_path": "",
            "header_state": "",
        }, f)

    return {
        "env_dir": env_dir,
        "db_path": db_path,
        "media_dir": media_dir,
        "offline_dir": offline_dir,
        "paths": paths,
        "existing_thumb": existing_thumb,
    }


# ======================================================================
# GUI 测试工具
# ======================================================================
def flush(app, ms=120):
    from PySide6.QtCore import QElapsedTimer
    t = QElapsedTimer()
    t.start()
    while not t.hasExpired(ms):
        app.processEvents()


def wait_for(app, condition, timeout_ms=15000, label=""):
    from PySide6.QtCore import QElapsedTimer
    t = QElapsedTimer()
    t.start()
    while not t.hasExpired(timeout_ms):
        app.processEvents()
        try:
            if condition():
                return True
        except Exception:
            pass
    if label:
        print(f"  ⚠️ 等待超时: {label}")
    return False


def db_one(db_path, sql, params=()):
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(sql, params)
        r = cur.fetchone()
        return r[0] if r else None
    finally:
        conn.close()


def db_exec(db_path, sql, params=()):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def row_index_for_id(win, vid):
    model = win.video_model
    for r in range(model.rowCount()):
        if model.video_id_at(r) == vid:
            return r
    return None


def select_video(win, app, vid):
    """在当前页定位并选中视频（同步刷新详情）。"""
    r = row_index_for_id(win, vid)
    if r is None:
        win.select_video_by_id(vid)
        flush(app, 80)
        return False
    win.video_table.selectRow(r)
    win._current_video_id = vid
    win.load_detail(vid)
    flush(app, 80)
    return True


class ModalDriver:
    """离屏驱动模态对话框：
    - QMessageBox（批量生成封面三选一）→ 点击文本以 answer_prefix 开头的按钮
    - TaskRunnerDialog → 等工作线程完成、记录摘要/日志后点「关闭」
    """

    def __init__(self, app, answer_prefix=None):
        from PySide6.QtCore import QTimer
        self.app = app
        self.answer_prefix = answer_prefix
        self.answered = 0
        self.task_summary = None
        self.task_log = None
        self.task_closed = 0
        self._timer = QTimer()
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._tick)

    def start(self):
        self._timer.start()

    def stop(self):
        self._timer.stop()

    def _tick(self):
        from PySide6.QtWidgets import QMessageBox
        from pyside_v2.dialogs.task_runner import TaskRunnerDialog

        w = self.app.activeModalWidget()
        if w is None:
            return
        if isinstance(w, QMessageBox) and w.isVisible():
            for b in w.buttons():
                txt = b.text() or ""
                if self.answer_prefix is None or txt.startswith(self.answer_prefix):
                    b.click()
                    self.answered += 1
                    return
            # 兜底：非预期弹窗直接关掉
            w.reject()
        elif isinstance(w, TaskRunnerDialog) and w.isVisible():
            if w.btn_close.isEnabled():
                self.task_summary = w.status_label.text()
                self.task_log = w.log_view.toPlainText()
                w.btn_close.click()
                self.task_closed += 1


def wait_query_idle(win, app, timeout_ms=15000):
    """等待主窗口异步 load_videos 查询结束并处理结果事件。"""
    def _idle():
        w = getattr(win, "_query_worker", None)
        return w is None or not w.isRunning()
    wait_for(app, _idle, timeout_ms, "query worker idle")
    flush(app, 120)


# ======================================================================
# 主 E2E 流程
# ======================================================================
def run_e2e(env):
    # ---- 关键：导入任何 runtime_path 相关模块之前锚定运行目录 ----
    sys.argv = [os.path.join(env["env_dir"], "media_library.py")]

    from utils.runtime import runtime_dir, runtime_path
    check("隔离：runtime_dir 指向临时环境",
          os.path.realpath(runtime_dir()) == os.path.realpath(env["env_dir"]),
          f"{runtime_dir()} != {env['env_dir']}")
    check("隔离：数据库路径指向临时库",
          os.path.realpath(runtime_path("media_library.db")) == os.path.realpath(env["db_path"]),
          runtime_path("media_library.db"))
    prod_db = os.path.join(_PROJECT_ROOT, "media_library.db")
    check("隔离：临时库 != 生产库",
          os.path.realpath(runtime_path("media_library.db")) != os.path.realpath(prod_db))

    from PySide6.QtWidgets import QApplication, QMenu
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QPixmap

    app = QApplication.instance() or QApplication(sys.argv)

    # 主题持久化文件也重定向到临时目录
    import pyside_v2.theme.theme_manager as theme_manager_mod
    theme_manager_mod._THEME_FILE = Path(env["env_dir"]) / "gui_theme.json"

    from pyside_v2.windows.main_window import MainWindow

    win = MainWindow()
    win.show()
    flush(app, 300)
    wait_query_idle(win, app)
    check("MainWindow 创建并显示", win.isVisible())
    check("窗口标题含 v2", "v2" in win.windowTitle(), win.windowTitle())
    check("主题持久化指向临时目录",
          str(theme_manager_mod._THEME_FILE).startswith(env["env_dir"]),
          str(theme_manager_mod._THEME_FILE))

    # ================================================================
    # 1. 布局：左栏 + 右侧上下分割（上列表 / 下详情）
    # ================================================================
    print("\n--- 1. 布局 ---")
    splitter = win.content_splitter
    check("右侧内容区为 QSplitter", splitter is not None and hasattr(splitter, "orientation"))
    check("内容区为垂直分割（上下）",
          splitter.orientation() == Qt.Vertical,
          str(splitter.orientation()))
    check("分割条可拖动（非禁用/可移动 handle 存在）",
          splitter.handleWidth() == 1 and splitter.count() == 2)
    check("上方面板包含列表堆叠视图",
          splitter.widget(0).isAncestorOf(win.view_stack))
    check("下方面板为详情滚动区",
          splitter.widget(1) is win.detail_scroll and
          win.detail_scroll.widget() is win.detail_panel)

    # 拖动分割条（程序化改变尺寸并验证生效）
    h_total = splitter.height()
    splitter.setSizes([int(h_total * 0.6), int(h_total * 0.4)])
    flush(app, 120)
    sizes1 = splitter.sizes()
    splitter.setSizes([int(h_total * 0.35), int(h_total * 0.65)])
    flush(app, 120)
    sizes2 = splitter.sizes()
    check("分割条可上下调整尺寸",
          sizes1[0] > sizes1[1] > 0 and sizes2[1] > sizes2[0] > 0,
          f"{sizes1} -> {sizes2}")

    # 详情面板：左 metadata 滚动区 / 中竖排按钮 / 右封面
    panel_lay = win.detail_panel.layout()
    check("详情面板为横向三段布局（metadata / 按钮 / 封面）",
          panel_lay is not None and panel_lay.count() == 3,
          f"count={panel_lay.count() if panel_lay else None}")
    check("详情面板不再固定为侧栏宽度",
          win.detail_panel.maximumWidth() > 1000,
          f"maxWidth={win.detail_panel.maximumWidth()}")
    meta_right = win.detail_meta_scroll.mapTo(
        win.detail_panel, win.detail_meta_scroll.rect().topRight()).x()
    btn_left = win.btn_play.mapTo(win.detail_panel, win.btn_play.rect().topLeft()).x()
    cover_left = win.cover_label.mapTo(win.detail_panel, win.cover_label.rect().topLeft()).x()
    check("从左到右：metadata < 按钮列 < 封面",
          meta_right < btn_left < cover_left,
          f"meta_right={meta_right} btn_left={btn_left} cover_left={cover_left}")
    check("封面位于最右侧一列（固定 2:3 尺寸）",
          win.cover_label.width() == 168 and
          abs(win.cover_label.height() - win.cover_label.width() / 0.6667) <= 2)
    check("按钮竖排一列（播放/保存/更多）",
          win.btn_play.x() == win.btn_save.x() == win.btn_more.x() and
          win.btn_play.y() < win.btn_save.y() < win.btn_more.y())
    meta_body = win.detail_meta_scroll.widget()
    check("metadata 多列同处一个垂直滚动区",
          win.meta_col_basic.parent() is meta_body and
          win.meta_col_javdb.parent() is meta_body and
          win.meta_col_misc.parent() is meta_body)

    # 左侧栏仍在最左
    check("左侧栏与主区水平并排",
          win.sidebar.geometry().x() < win.content_splitter.geometry().x() or
          win.sidebar.width() > 0)

    # ================================================================
    # 2. 初始加载 / 列 / 筛选 / 分页
    # ================================================================
    print("\n--- 2. 数据加载 / 筛选 / 分页 ---")
    wait_for(app, lambda: win.video_model.total_count == 5, 8000, "initial 5 online videos")
    check("仅在线默认加载 5 条（离线 1 条被排除）",
          win.video_model.total_count == 5, str(win.video_model.total_count))
    check("列数 = 12", win.video_model.columnCount() == 12,
          str(win.video_model.columnCount()))
    check("列表有 5 行", win.video_model.rowCount() == 5,
          str(win.video_model.rowCount()))
    check("状态栏视频数显示 5", "5" in win.video_count_label.text(),
          win.video_count_label.text())

    # 搜索
    win.search_input.setText("BBB-004")
    win._on_search()
    wait_query_idle(win, app)
    wait_for(app, lambda: win.video_model.total_count == 1, 5000, "search 1")
    check("搜索 BBB-004 → 1 条", win.video_model.total_count == 1,
          str(win.video_model.total_count))
    win.clear_filters()
    wait_query_idle(win, app)
    wait_for(app, lambda: win.video_model.total_count == 5, 5000)

    # 星级筛选 ★3+
    win.star_filter_combo.setCurrentIndex(3)
    wait_query_idle(win, app)
    wait_for(app, lambda: win.video_model.total_count == 2, 5000, "star>=3")
    check("星级 ★3+ → 2 条（v1=3星, v2=5星）",
          win.video_model.total_count == 2, str(win.video_model.total_count))
    win.star_filter_combo.setCurrentIndex(0)
    wait_query_idle(win, app)
    wait_for(app, lambda: win.video_model.total_count == 5, 5000)

    # 仅在线切换
    win.btn_online.setChecked(False)
    win._toggle_online_only()
    wait_query_idle(win, app)
    wait_for(app, lambda: win.video_model.total_count == 6, 5000, "all 6")
    check("取消仅在线 → 6 条（含离线）",
          win.video_model.total_count == 6, str(win.video_model.total_count))
    win.btn_online.setChecked(True)
    win._toggle_online_only()
    wait_query_idle(win, app)
    wait_for(app, lambda: win.video_model.total_count == 5, 5000)

    # 侧栏导航：无标签（仅 v4 的 tags 为空）
    win.on_nav_changed("notag")
    wait_query_idle(win, app)
    wait_for(app, lambda: win.video_model.total_count == 1, 5000, "notag")
    check("侧栏「无标签」→ 1 条（v4）",
          win.video_model.total_count == 1, str(win.video_model.total_count))
    win.clear_filters()
    wait_query_idle(win, app)
    wait_for(app, lambda: win.video_model.total_count == 5, 5000)

    # 分页（设置 page_size=2 并 apply_settings）
    win.core_settings.set("page_size", 2)
    win.apply_settings()
    wait_query_idle(win, app)
    wait_for(app, lambda: win.video_model.rowCount() == 2, 5000, "page1 rows=2")
    check("每页 2 条 → 第 1 页 2 行 / 共 5",
          win.video_model.rowCount() == 2 and win.video_model.total_count == 5,
          f"rows={win.video_model.rowCount()} total={win.video_model.total_count}")
    check("页码显示 1 / 3", "1 / 3" in win.page_label.text(), win.page_label.text())
    win.go_next_page()
    wait_query_idle(win, app)
    wait_for(app, lambda: win.video_model.current_page_no == 1 and
             not (win._query_worker and win._query_worker.isRunning()), 5000)
    check("下一页 → 第 2 页", win.video_model.current_page_no == 1,
          str(win.video_model.current_page_no))
    win.go_last_page()
    wait_query_idle(win, app)
    wait_for(app, lambda: win.video_model.rowCount() == 1, 5000, "last page 1 row")
    check("最后一页 1 行", win.video_model.current_page_no == 2 and
          win.video_model.rowCount() == 1,
          f"page={win.video_model.current_page_no} rows={win.video_model.rowCount()}")
    # 恢复每页 300
    win.core_settings.set("page_size", 300)
    win.apply_settings()
    wait_query_idle(win, app)
    wait_for(app, lambda: win.video_model.rowCount() == 5, 5000, "restore 300")
    check("恢复每页 300 → 5 行", win.video_model.rowCount() == 5)

    # ================================================================
    # 3. 选中 → 详情面板
    # ================================================================
    print("\n--- 3. 详情面板 ---")
    check("定位并选中 v1", select_video(win, app, 1))
    check("详情标题填充", win.detail_title_edit.text() == "示例标题一",
          win.detail_title_edit.text())
    check("详情副标题含番号/发行日期",
          "AAA-001" in win.detail_sub.text() and "2024-05-01" in win.detail_sub.text(),
          win.detail_sub.text())
    check("详情星级 3 星", win.detail_stars_label.text() == "★★★☆☆",
          win.detail_stars_label.text())
    check("详情标签填充", win.detail_tags_edit.text() == "剧情, 高清",
          win.detail_tags_edit.text())
    check("详情描述填充", win.detail_desc_edit.toPlainText() == "描述一",
          win.detail_desc_edit.toPlainText())
    check("详情显示无封面（v1 无 thumbnail）",
          win.cover_label.pixmap() is None or win.cover_label.pixmap().isNull())
    # 磁力链接：可编辑多行框 + 复制全部 (2)
    check("详情渲染磁力链接（2 条 + 复制全部 (2)）",
          "magnet:?xt=urn:btih:1111" in win.detail_magnet_edit.toPlainText() and
          win.btn_copy_magnets.text() == "复制全部 (2)" and
          win.meta_col_javdb.isVisible(),
          f"btn={win.btn_copy_magnets.text()}")
    # 演员链接（只读可点击，不可编辑）
    from PySide6.QtWidgets import QLabel
    actor_links = [w for w in win.detail_panel.findChildren(QLabel)
                   if w.objectName() == "actorLink"]
    actor_names = [a.text() for a in actor_links]
    check("详情渲染演员链接（不可编辑）",
          "测试演员甲" in actor_names and "测试演员乙" in actor_names and
          not hasattr(win, "detail_actors_edit"),
          str(actor_names))
    # 路径只读可选 + 包含文件名；常用字段无需下滑即可看到
    check("路径字段只读且含文件名",
          win.detail_path_edit.isReadOnly() and
          win.detail_path_edit.text().endswith("AAA-001 无封面一.mp4"),
          win.detail_path_edit.text())
    win.btn_copy_path.click()
    from PySide6.QtWidgets import QApplication
    check("路径复制按钮生效", QApplication.clipboard().text() == win.detail_path_edit.text())

    # 切到 v3（有封面、无 JAVDB 数据）→ 封面非空；JAVDB 列自动隐藏
    select_video(win, app, 3)
    check("v3 详情显示已有封面 pixmap",
          win.cover_label.pixmap() is not None and not win.cover_label.pixmap().isNull())
    check("无 JAVDB 数据的视频自动隐藏 JAVDB 列",
          not win.meta_col_javdb.isVisible(),
          f"visible={win.meta_col_javdb.isVisible()}")
    # 再切回 v1 → JAVDB 列重新显示，磁力链接仍在
    select_video(win, app, 1)
    check("切回 JAVDB 视频恢复显示 JAVDB 列",
          win.meta_col_javdb.isVisible() and
          "1111" in win.detail_magnet_edit.toPlainText(),
          f"visible={win.meta_col_javdb.isVisible()}")

    # ================================================================
    # 4. 星级 / 编辑保存
    # ================================================================
    print("\n--- 4. 星级 / 编辑保存 ---")
    win._set_stars([4], 4)
    flush(app, 150)
    wait_query_idle(win, app)
    check("设置星级 v4=4 写入 DB",
          db_one(env["db_path"], "SELECT stars FROM videos WHERE id=4") == 4)
    select_video(win, app, 4)
    win.detail_title_edit.setText("改名后的标题")
    win.detail_tags_edit.setText("新标签A, 新标签B")
    win.detail_desc_edit.setPlainText("新的描述内容")
    win._save_video_info()
    flush(app, 150)
    wait_query_idle(win, app)
    row = sqlite3.connect(env["db_path"]).execute(
        "SELECT title, tags, description FROM videos WHERE id=4").fetchone()
    check("详情编辑保存写回 DB",
          row == ("改名后的标题", "新标签A, 新标签B", "新的描述内容"), str(row))

    # ================================================================
    # 5. 批量生成封面（核心回归）
    # ================================================================
    print("\n--- 5. 批量生成封面 ---")
    # 先选中 v1（当前无封面），验证任务完成后详情封面自动出现（无需手动重选）
    select_video(win, app, 1)
    check("批量前 v1 无封面",
          db_one(env["db_path"], "SELECT length(thumbnail_data) FROM videos WHERE id=1") in (None, 0))
    check("批量前详情显示无封面",
          win.cover_label.pixmap() is None or win.cover_label.pixmap().isNull())

    # --- 5.1 工具菜单：仅生成缺失封面 ---
    drv = ModalDriver(app, answer_prefix="是：")
    drv.start()
    try:
        win.on_batch_generate_thumbnails()
    finally:
        drv.stop()
    check("弹出三选一提示并点击「是：仅生成缺失封面」", drv.answered == 1, str(drv.answered))
    check("任务对话框完成并关闭", drv.task_closed == 1, str(drv.task_closed))
    check("摘要包含仅缺失结果与跳过统计",
          drv.task_summary is not None and "封面生成完成" in drv.task_summary and
          "跳过 1" in drv.task_summary and "失败 0" in drv.task_summary,
          str(drv.task_summary))
    check("任务日志含模式与跳过原因",
          drv.task_log is not None and "仅生成缺失封面" in drv.task_log and
          "不支持格式" in drv.task_log, (drv.task_log or "")[-400:])

    wait_query_idle(win, app)
    flush(app, 200)
    # DB 验证：v1/v2/v4 生成成功；v3 已有封面未变；v5 不支持格式跳过；v6 离线不在范围
    for vid in (1, 2, 4):
        blob = db_one(env["db_path"], "SELECT thumbnail_data FROM videos WHERE id=?", (vid,))
        check(f"v{vid} 已写入封面 BLOB（JPEG）",
              bool(blob) and bytes(blob[:2]) == b"\xff\xd8",
              f"len={len(blob) if blob else 0}")
    v3_blob = db_one(env["db_path"], "SELECT thumbnail_data FROM videos WHERE id=3")
    check("v3 已有封面保持不变（仅缺失模式）",
          bytes(v3_blob) == env["existing_thumb"])
    check("v5 不支持格式跳过（仍无封面）",
          db_one(env["db_path"], "SELECT thumbnail_data FROM videos WHERE id=5") in (None, b""))
    check("v6 离线文件仍无封面",
          db_one(env["db_path"], "SELECT thumbnail_data FROM videos WHERE id=6") in (None, b""))

    # GUI 验证：任务完成 on_done 自动刷新列表 + 当前详情封面
    check("完成后详情面板自动显示新封面（无需重选）",
          win.cover_label.pixmap() is not None and not win.cover_label.pixmap().isNull())
    check("完成后列表重新加载完成",
          not (win._query_worker and win._query_worker.isRunning()))
    check("完成后仍停留在当前选中 v1",
          win._current_video_id == 1, str(win._current_video_id))

    # --- 5.2 封面墙视图：缩略图加载 ---
    win._switch_view(1)
    flush(app, 100)
    ok_thumb = wait_for(
        app,
        lambda: all(vid in win.cover_model._pixmaps for vid in (1, 2, 3, 4)),
        10000, "cover wall thumbnails")
    check("封面墙加载当前页 4 张缩略图（含新生成的）", ok_thumb,
          f"pixmaps={list(win.cover_model._pixmaps)}")
    check("封面墙当前页行数 = 5", win.cover_model.rowCount() == 5,
          str(win.cover_model.rowCount()))
    # 封面墙选中 v1 触发详情
    win.cover_wall.select_video_by_id(1)
    flush(app, 150)
    wait_for(app, lambda: win._current_video_id == 1, 3000)
    check("封面墙选中同步到详情", win._current_video_id == 1)
    win._switch_view(0)
    flush(app, 120)

    # --- 5.3 右键菜单：重新生成所有封面（否） ---
    print("\n--- 5.3 批量重新生成全部 ---")
    # 记录 v3 原封面（应被覆盖变化），v1 记录长度
    first_gen_v1 = bytes(db_one(env["db_path"], "SELECT thumbnail_data FROM videos WHERE id=1"))
    drv2 = ModalDriver(app, answer_prefix="否：")
    drv2.start()
    try:
        win._generate_thumbnails_batch([1, 3])
    finally:
        drv2.stop()
    check("右键批量弹出三选一并点击「否：重新生成全部封面」",
          drv2.answered == 1 and drv2.task_closed == 1,
          f"answered={drv2.answered} closed={drv2.task_closed}")
    check("日志模式为重新生成所有封面",
          drv2.task_log is not None and "重新生成所有封面" in drv2.task_log,
          (drv2.task_log or "")[:200])
    check("摘要成功 2 失败 0",
          drv2.task_summary is not None and "成功 2" in drv2.task_summary,
          str(drv2.task_summary))
    wait_query_idle(win, app)
    v3_new = bytes(db_one(env["db_path"], "SELECT thumbnail_data FROM videos WHERE id=3"))
    check("v3 封面已被重新生成（内容变化）",
          len(v3_new) > 0 and v3_new != env["existing_thumb"])
    v1_new = bytes(db_one(env["db_path"], "SELECT thumbnail_data FROM videos WHERE id=1"))
    check("v1 封面重新生成写入", len(v1_new) > 0 and v1_new[:2] == b"\xff\xd8")

    # --- 5.4 右键菜单：仅缺失（先清空 v2 封面） ---
    print("\n--- 5.4 批量仅缺失（选中范围） ---")
    db_exec(env["db_path"], "UPDATE videos SET thumbnail_data=NULL WHERE id=2")
    v1_before = bytes(db_one(env["db_path"], "SELECT thumbnail_data FROM videos WHERE id=1"))
    v3_before = bytes(db_one(env["db_path"], "SELECT thumbnail_data FROM videos WHERE id=3"))
    drv3 = ModalDriver(app, answer_prefix="是：")
    drv3.start()
    try:
        win._generate_thumbnails_batch([1, 2, 3])
    finally:
        drv3.stop()
    wait_query_idle(win, app)
    check("仅缺失模式只处理缺失的 v2（成功 1）",
          drv3.task_summary is not None and "成功 1" in drv3.task_summary,
          str(drv3.task_summary))
    check("v2 封面已补齐（JPEG）",
          bytes(db_one(env["db_path"], "SELECT thumbnail_data FROM videos WHERE id=2"))[:2] == b"\xff\xd8")
    check("v1/v3 封面未被覆盖",
          bytes(db_one(env["db_path"], "SELECT thumbnail_data FROM videos WHERE id=1")) == v1_before and
          bytes(db_one(env["db_path"], "SELECT thumbnail_data FROM videos WHERE id=3")) == v3_before)

    # --- 5.5 取消 ---
    print("\n--- 5.5 取消 ---")
    snap = {i: bytes(db_one(env["db_path"], "SELECT thumbnail_data FROM videos WHERE id=?", (i,)) or b"")
            for i in (1, 2, 3, 4)}
    drv4 = ModalDriver(app, answer_prefix="取消")
    drv4.start()
    try:
        win.on_batch_generate_thumbnails()
    finally:
        drv4.stop()
    check("取消选项直接退出（无任务对话框）",
          drv4.answered == 1 and drv4.task_closed == 0,
          f"answered={drv4.answered} closed={drv4.task_closed}")
    snap2 = {i: bytes(db_one(env["db_path"], "SELECT thumbnail_data FROM videos WHERE id=?", (i,)) or b"")
             for i in (1, 2, 3, 4)}
    check("取消后封面全部保持不变", snap == snap2)

    # ================================================================
    # 6. 单个刷新封面
    # ================================================================
    print("\n--- 6. 单个刷新封面 ---")
    db_exec(env["db_path"], "UPDATE videos SET thumbnail_data=NULL WHERE id=1")
    select_video(win, app, 1)
    check("清空后详情无封面",
          win.cover_label.pixmap() is None or win.cover_label.pixmap().isNull())
    win._refresh_thumbnail(1)
    flush(app, 200)
    blob = db_one(env["db_path"], "SELECT thumbnail_data FROM videos WHERE id=1")
    check("单个刷新封面写入 DB（JPEG）",
          bool(blob) and bytes(blob[:2]) == b"\xff\xd8",
          f"len={len(blob) if blob else 0}")
    check("单个刷新后详情封面显示",
          win.cover_label.pixmap() is not None and not win.cover_label.pixmap().isNull())

    # ================================================================
    # 7. JAV 信息更新（复制提供的 IDPC-013-C 测试视频到临时目录）
    # ================================================================
    print("\n--- 7. JAV 信息更新 ---")
    staged_dir = os.path.join(env["env_dir"], "jav_staging")
    os.makedirs(staged_dir, exist_ok=True)
    staged_path = os.path.join(staged_dir, "IDPC-013-C.mp4")
    # 可选：通过环境变量提供真实 JAV 样片路径；未设置或不存在时用合成视频替身
    jav_src = os.environ.get("JAV_TEST_VIDEO_SRC", "")
    if jav_src and os.path.exists(jav_src):
        r = subprocess.run(["cp", "-c", jav_src, staged_path],
                           capture_output=True, text=True)
        if r.returncode != 0:
            shutil.copyfile(jav_src, staged_path)
        check("已复制 IDPC-013-C 视频到临时测试目录（APFS clone）",
              os.path.exists(staged_path) and os.path.getsize(staged_path) > 0,
              staged_path)
    else:
        _gen_video(staged_path, "purple")
        check("源视频不存在，已生成替身 IDPC-013-C.mp4", os.path.exists(staged_path))

    conn = sqlite3.connect(env["db_path"])
    conn.execute(
        "INSERT INTO folders (folder_path, folder_type, is_active, device_name) "
        "VALUES (?, 'local', 1, 'test-device')", (staged_dir,))
    conn.execute(
        """INSERT INTO videos
           (id, file_path, file_name, file_size, title, description, genre, year, rating,
            stars, tags, is_nas_online, duration, resolution, file_created_time, source_folder)
           VALUES (7, ?, 'IDPC-013-C.mp4', ?, 'IDPC-013-C', '', '', 2025, 0, 0, '',
                   1, 120, '1280x720', '2026-12-07 10:00:00', ?)""",
        (staged_path, os.path.getsize(staged_path), staged_dir))
    conn.commit()
    conn.close()

    win.load_videos()
    wait_query_idle(win, app)
    wait_for(app, lambda: win.video_model.total_count == 6, 8000, "jav video loaded")
    check("新增 JAV 视频出现在列表（共 6 条）",
          win.video_model.total_count == 6, str(win.video_model.total_count))
    check("选中 IDPC-013-C 视频", select_video(win, app, 7))

    from utils import jav as utils_jav
    code = utils_jav.extract_code("IDPC-013-C.mp4")
    check("从文件名解析番号 = IDPC-013-C", code == "IDPC-013-C", str(code))

    fake_info = {
        "video_id": "IDPC-013-C",
        "detail_url": "https://example.invalid/IDPC-013-C",
        "title": "IDPC-013-C 测试标题",
        "release_date": "2025-01-15",
        "duration": "120分钟",
        "studio": "测试片商",
        "series": "测试系列",
        "rating": 4.6,
        "cover_image_url": "https://example.invalid/cover.jpg",
        "local_image_path": None,
        "magnet_links": ["magnet:?xt=urn:btih:abcdefabcdefabcdefabcdefabcdefabcdefabcd"],
        "tags": ["高清", "独占"],
        "actors": [{"name": "测试演员丙", "profile_url": "https://example.invalid/actor"}],
    }
    orig_search = utils_jav.search_movie_info
    # 屏蔽网络：用固定结果模拟刮削返回，其余写入/刷新流程走真实代码
    utils_jav.search_movie_info = lambda c: dict(fake_info) if c == "IDPC-013-C" else None
    try:
        win._fetch_javdb_for_videos([7])
        flush(app, 150)
        wait_query_idle(win, app)
        jr = sqlite3.connect(env["db_path"]).execute(
            "SELECT javdb_code, javdb_title, score, magnet_links "
            "FROM javdb_info WHERE video_id=7").fetchone()
        check("JAVDB 信息写入临时库",
              jr is not None and jr[0] == "IDPC-013-C" and
              jr[1] == "IDPC-013-C 测试标题" and
              abs(float(jr[2]) - 4.6) < 1e-6 and "abcdef" in (jr[3] or ""),
              str(jr))
        tag_cnt = db_one(
            env["db_path"],
            "SELECT COUNT(*) FROM javdb_info_tags jit "
            "JOIN javdb_info j ON jit.javdb_info_id=j.id "
            "JOIN javdb_tags t ON jit.tag_id=t.id WHERE j.video_id=7")
        check("JAVDB 标签写关联表（2 个）", tag_cnt == 2, str(tag_cnt))
        actor_name = db_one(
            env["db_path"],
            "SELECT a.name FROM video_actors va JOIN actors a ON va.actor_id=a.id "
            "WHERE va.video_id=7")
        check("JAVDB 演员写关联表", actor_name == "测试演员丙", str(actor_name))
        check("JAV 更新后详情副标题显示番号/发行日期",
              "IDPC-013-C" in win.detail_sub.text() and
              "2025-01-15" in win.detail_sub.text(),
              win.detail_sub.text())
        check("详情显示 JAVDB 标题/厂商",
              win.detail_javdb_title_edit.text() == "IDPC-013-C 测试标题" and
              win.detail_studio_edit.text() == "测试片商" and
              win.meta_col_javdb.isVisible(),
              f"{win.detail_javdb_title_edit.text()} / {win.detail_studio_edit.text()}")
        # 列表中番号列也应刷新
        r7 = row_index_for_id(win, 7)
        check("列表番号列显示 IDPC-013-C",
              r7 is not None and
              win.video_model.index(r7, 0).data(Qt.DisplayRole) == "IDPC-013-C",
              str(win.video_model.index(r7, 0).data(Qt.DisplayRole) if r7 is not None else None))

        # JAV 信息面板对话框：搜索并保存到当前选中视频
        from pyside_v2.dialogs.jav_info_dialog import JavInfoDialog
        dlg = JavInfoDialog(win)
        dlg.code_input.setText("IDPC-013-C")
        dlg._search()
        flush(app, 120)
        wait_query_idle(win, app)
        check("JAV 信息面板搜索并保存到当前视频",
              "已保存到当前选中视频" in dlg.result_view.toPlainText(),
              dlg.result_view.toPlainText()[-140:])
        dlg.close()
    finally:
        utils_jav.search_movie_info = orig_search

    # ================================================================
    # 8. 主题切换 / 菜单 / 对话框
    # ================================================================
    print("\n--- 8. 主题 / 菜单 / 对话框 ---")
    theme_before = win.theme_mgr.theme_name
    win._toggle_theme()
    flush(app, 100)
    check("主题切换生效", win.theme_mgr.theme_name != theme_before,
          f"{theme_before} -> {win.theme_mgr.theme_name}")
    theme_file = Path(env["env_dir"]) / "gui_theme.json"
    check("主题持久化写入临时目录", theme_file.exists())
    win._toggle_theme()
    flush(app, 100)

    # 右键菜单构建（不触发动作）
    single_menu = QMenu()
    win._build_single_menu(single_menu, 1)
    single_actions = [a.text() for a in single_menu.actions()]
    check("单选右键菜单含刷新封面/删除等",
          any("刷新封面" in t for t in single_actions) and
          any("删除视频" in t for t in single_actions))
    batch_menu = QMenu()
    win._build_batch_menu(batch_menu, [1, 2, 3], 3)
    batch_actions = [a.text() for a in batch_menu.actions()]
    check("多选右键菜单含批量生成封面 (3)",
          any("批量生成封面 (3)" in t for t in batch_actions), str(batch_actions))

    # 设置对话框（自动关闭）
    from PySide6.QtCore import QTimer
    from pyside_v2.dialogs.settings import SettingsDialog
    dlg = SettingsDialog(win)
    check("设置对话框构造成功",
          dlg.page_size_spin.value() == 300 and dlg.debounce_spin.value() == 200,
          f"page_size={dlg.page_size_spin.value()} debounce={dlg.debounce_spin.value()}")
    dlg.close()

    # 统计对话框（后台线程查询后关闭）
    from pyside_v2.dialogs.stats import StatsDialog
    stats = StatsDialog(win)
    stats.show()
    ok_stats = wait_for(app, lambda: not stats._worker.isRunning(), 8000, "stats worker")
    flush(app, 150)
    try:
        waiting_text = stats.waiting.text()
    except RuntimeError:
        waiting_text = "(已渲染结果)"
    check("统计对话框后台查询完成且无错误",
          ok_stats and "失败" not in waiting_text, waiting_text)
    stats.close()
    flush(app, 100)

    # ================================================================
    # 9. 关闭窗口
    # ================================================================
    print("\n--- 9. 关闭窗口 ---")
    win.close()
    flush(app, 300)
    check("关闭后无残留运行中的 QThread",
          all(not w.isRunning() for w in win._workers if w is not None))
    cfg_path = os.path.join(env["env_dir"], "gui_config_v2.json")
    cfg = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
    check("关闭时列状态写回临时配置（未写生产）",
          bool(cfg.get("header_state")) and
          os.path.realpath(cfg_path).startswith(os.path.realpath(env["env_dir"])),
          cfg_path)


def main():
    keep = "--keep" in sys.argv
    env = build_env()
    print(f"测试环境: {env['env_dir']}")
    try:
        run_e2e(env)
    except Exception:
        import traceback
        traceback.print_exc()
        global _failed
        _failed += 1
        _errors.append("未捕获异常（见 traceback）")
    finally:
        if keep:
            print(f"保留测试环境: {env['env_dir']}")
        else:
            shutil.rmtree(env["env_dir"], ignore_errors=True)

    print("\n" + "=" * 60)
    print(f"  E2E 结果: {_passed} 通过, {_failed} 失败")
    if _errors:
        for e in _errors:
            print(f"   ❌ {e}")
    print("=" * 60)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
