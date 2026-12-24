# -*- coding: utf-8 -*-
"""
主窗口 - Phase 1 + 2。

Phase 1: 菜单栏（文件/工具/界面/帮助，对齐 v1 全部菜单项）
Phase 2: 高性能视频列表（QTableView + QAbstractTableModel）+ load_videos 查询
"""

import os
import json
import platform
import sqlite3

from PySide6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QStatusBar,
    QSplitter, QScrollArea, QMenu, QMessageBox, QPushButton, QLineEdit,
    QApplication, QComboBox, QStackedWidget, QFrame,
)
from PySide6.QtCore import Qt, Signal, QPoint, QThread
from PySide6.QtGui import QAction, QKeySequence, QShortcut, QPixmap

from pyside_v2.core import MediaLibraryCore, qt_log_handler
from pyside_v2.core.formatters import format_duration, format_file_size, format_datetime
from pyside_v2.core.settings import SettingsManager
from pyside_v2.theme import Tokens, init_theme, current, color_hex
from pyside_v2.widgets import VideoTableModel, VideoTableView, Sidebar, ClickableLabel
from pyside_v2.widgets.cover_wall import CoverModel, CoverWallView, ThumbnailWorker
from gui_adapter import setup_full_integration


class MainWindow(QMainWindow):
    """主窗口。"""

    def __init__(self):
        super().__init__()

        # 所有后台 QThread 引用（closeEvent 时统一等待，避免销毁运行中线程崩溃）
        self._workers = []
        self._query_worker = None
        self._thumb_worker = None

        # 0. 应用设置（gui_config_v2.json）
        self.core_settings = SettingsManager()

        # 1. 后端 facade
        self.core = MediaLibraryCore()

        # 2. 高级工具管理器
        try:
            from utils.advanced_tools import AdvancedToolsManager
            self.advanced_tools_manager = AdvancedToolsManager(self.core.db_manager)
        except Exception as e:
            print(f"⚠️ AdvancedToolsManager 初始化失败: {e}")
            self.advanced_tools_manager = None

        # 筛选状态
        self.show_online_only = True
        self.is_filtering = False
        self._current_video_id = None
        self._nav_filter = 'all'          # 当前侧栏导航筛选
        self._search_text = ''            # 顶部搜索文本
        self._star_filter = 0             # 星级筛选（0=全部，>0=该星级及以上）

        # 3. UI
        self.setup_ui()
        self.create_menus()
        self.create_shortcuts()

        # 主题管理器（初始化后应用持久化的主题；设置文件的 theme 优先）
        self.theme_mgr = init_theme(QApplication.instance())
        saved_theme = self.core_settings.get("theme")
        if saved_theme and saved_theme != self.theme_mgr.theme_name:
            self.theme_mgr.apply(saved_theme)
        self._update_theme_button()

        # 应用持久化设置（每页条数/防抖/默认仅在线）+ 列布局
        self._apply_persisted_settings()

        # 侧栏加载存储位置
        self.sidebar.load_storage_locations(self.core)
        self.sidebar.select_all()

        # 4. 桥接后端
        bound = self.setup_function_integration()
        print(f"✅ 已桥接 {bound} 个后端方法")

        # 关键：桥接过程(gui_adapter.bind_functions)会创建临时 MediaLibrary 实例，
        # 其 __del__/GC 会关闭共享的 core.conn，导致后续 core.cursor 失效。
        # 这里重建 core 的 conn/cursor，确保数据加载可用。
        self._reconnect_core()

        # 5. 日志
        qt_log_handler.log_signal.connect(self.append_log)

        # 6. 首次加载数据
        self.load_videos()

    def _apply_persisted_settings(self):
        """启动时应用 gui_config_v2.json 的非主题设置。"""
        s = self.core_settings
        # 每页条数（两个 model 同步）
        page_size = int(s.get("page_size") or 300)
        self.video_model._page_size = page_size
        if hasattr(self, "cover_model"):
            self.cover_model._page_size = page_size
        # 搜索防抖
        self._search_timer.setInterval(int(s.get("search_debounce_ms") or 500))
        # 默认仅在线
        show_online = bool(s.get("show_online_only"))
        self.show_online_only = show_online
        self.btn_online.setChecked(show_online)
        # 列布局
        header_b64 = s.get("header_state") or ""
        if header_b64:
            try:
                import base64
                self.video_table.restore_header_state(base64.b64decode(header_b64))
                # 从恢复的表头状态反推排序字段（QHeaderView state 含排序指示）
                ind = self.video_table.horizontalHeader().sortIndicatorSection()
                order = self.video_table.horizontalHeader().sortIndicatorOrder()
                keys = self.video_model.column_keys
                if 0 <= ind < len(keys):
                    self.core.sort_column_name = keys[ind]
                    from PySide6.QtCore import Qt as _Qt
                    self.core.sort_reverse = (order == _Qt.DescendingOrder)
            except Exception:
                pass

    def _reconnect_core(self):
        """重建 core 的 SQLite 连接（修复桥接导致的连接关闭问题）。"""
        import sqlite3
        from utils.runtime import runtime_path
        try:
            db_path = runtime_path('media_library.db')
            self.core.conn = sqlite3.connect(db_path, check_same_thread=False)
            self.core.cursor = self.core.conn.cursor()
        except Exception as e:
            print(f"⚠️ 重建数据库连接失败: {e}")

    def _track_worker(self, worker):
        """登记一个后台 QThread，closeEvent 时统一等待它结束。"""
        if worker is not None:
            self._workers.append(worker)

    def closeEvent(self, event):
        """关闭窗口前：等待所有后台线程结束，避免销毁运行中的 QThread 致 Qt fatal abort。"""
        # 清理所有登记的 worker（最多等 3 秒）
        for w in self._workers:
            try:
                if w and w.isRunning():
                    w.quit()
                    w.wait(3000)
            except Exception:
                pass
        # 额外兜底：扫描子对象里的 QThread（防止有遗漏未登记的）
        from PySide6.QtCore import QThread
        for child in self.findChildren(QThread):
            try:
                if child.isRunning():
                    child.quit()
                    child.wait(3000)
            except Exception:
                pass
        # 保存列布局（header state base64 → gui_config_v2.json）
        try:
            if hasattr(self, 'video_table'):
                import base64
                state = self.video_table.save_header_state()
                if state:
                    self.core_settings.set("header_state", base64.b64encode(bytes(state)).decode("ascii"))
                self.core.save_column_config()
        except Exception:
            pass
        event.accept()

    # ==================================================================
    # UI 骨架（对齐 ui_design：侧栏 + topbar + 列表 + 右详情卡片）
    # ==================================================================
    def setup_ui(self):
        self.setWindowTitle("媒体库管理器 v2")
        self.resize(1320, 860)

        central = QWidget()
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- 左：侧栏导航 ----
        self.sidebar = Sidebar(self)
        self.sidebar.nav_changed.connect(self.on_nav_changed)
        root.addWidget(self.sidebar)

        # ---- 右：主区（topbar + 内容 + 状态栏）----
        main = QWidget()
        main_lay = QVBoxLayout(main)
        main_lay.setContentsMargins(0, 0, 0, 0)
        main_lay.setSpacing(0)
        root.addWidget(main, 1)

        # -- 顶部工具栏 topbar --
        topbar = QWidget()
        topbar.setObjectName("topbar")
        topbar.setFixedHeight(Tokens.TOPBAR_H)
        tbar_lay = QHBoxLayout(topbar)
        tbar_lay.setContentsMargins(16, 0, 16, 0)
        tbar_lay.setSpacing(12)

        # 搜索框
        self.search_input = QLineEdit()
        self.search_input.setObjectName("searchBox")
        self.search_input.setPlaceholderText("搜索标题 / 番号 / 演员 / 标签…")
        self.search_input.setFixedWidth(340)
        self.search_input.returnPressed.connect(self._on_search)
        # 实时搜索（500ms 防抖，大库查询较重，避免快速打字触发无效查询）
        from PySide6.QtCore import QTimer
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(500)
        self._search_timer.timeout.connect(self._on_search)
        self.search_input.textChanged.connect(lambda: self._search_timer.start())
        tbar_lay.addWidget(self.search_input)

        # 仅在线按钮
        self.btn_online = QPushButton("仅在线")
        self.btn_online.setProperty("role", "on")
        self.btn_online.setCheckable(True)
        self.btn_online.setChecked(self.show_online_only)
        self.btn_online.setCursor(Qt.PointingHandCursor)
        self.btn_online.clicked.connect(self._toggle_online_only)
        tbar_lay.addWidget(self.btn_online)

        # 星级筛选（对齐 Tk star_filter 0-5）
        tbar_lay.addWidget(QLabel("星级："))
        self.star_filter_combo = QComboBox()
        self.star_filter_combo.addItems(["全部", "★1+", "★2+", "★3+", "★4+", "★5"])
        self.star_filter_combo.setFixedWidth(80)
        self.star_filter_combo.currentIndexChanged.connect(self._on_star_filter_change)
        tbar_lay.addWidget(self.star_filter_combo)

        tbar_lay.addStretch()

        # 视图切换（表格 / 封面墙）
        self.btn_view_table = QPushButton("▦ 列表")
        self.btn_view_table.setCheckable(True)
        self.btn_view_table.setChecked(True)
        self.btn_view_wall = QPushButton("▢ 封面")
        self.btn_view_wall.setCheckable(True)
        for b in (self.btn_view_table, self.btn_view_wall):
            b.setCursor(Qt.PointingHandCursor)
        self.btn_view_table.clicked.connect(lambda: self._switch_view(0))
        self.btn_view_wall.clicked.connect(lambda: self._switch_view(1))
        tbar_lay.addWidget(self.btn_view_table)
        tbar_lay.addWidget(self.btn_view_wall)

        # 主题切换
        self.btn_theme = QPushButton("◐")
        self.btn_theme.setProperty("role", "icon")
        self.btn_theme.setFixedWidth(32)
        self.btn_theme.setCursor(Qt.PointingHandCursor)
        self.btn_theme.setToolTip("切换深/浅色主题")
        self.btn_theme.clicked.connect(self._toggle_theme)
        tbar_lay.addWidget(self.btn_theme)

        # 导入视频文件按钮（主操作，对接桥接的 import_videos）
        self.btn_scan = QPushButton("＋ 导入视频文件")
        self.btn_scan.setProperty("role", "primary")
        self.btn_scan.setCursor(Qt.PointingHandCursor)
        self.btn_scan.clicked.connect(self.on_import_videos)
        tbar_lay.addWidget(self.btn_scan)

        main_lay.addWidget(topbar)

        # -- 内容区（上方列表 + 下方详情，垂直分割可拖动）--
        content = QSplitter(Qt.Vertical)
        content.setHandleWidth(1)
        content.setContentsMargins(0, 0, 0, 0)
        content.setChildrenCollapsible(False)

        # 列表区（视图堆叠 + 翻页栏，垂直）
        list_area = QWidget()
        list_lay = QVBoxLayout(list_area)
        list_lay.setContentsMargins(12, 12, 6, 12)
        list_lay.setSpacing(0)

        # 列表（真实数据，分页）
        page_size = int(self.core_settings.get("page_size") or 300)
        self.video_model = VideoTableModel(page_size=page_size)
        self.video_table = VideoTableView(self)
        self.video_table.set_model(self.video_model)
        self.video_table.selection_changed.connect(self.on_video_selected)
        self.video_table.double_clicked.connect(self.on_video_double_clicked)
        self.video_table.header_clicked.connect(self.on_header_clicked)
        self.video_table.star_clicked.connect(self._on_star_clicked_in_list)
        self.video_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.video_table.customContextMenuRequested.connect(self.show_context_menu)

        # 封面墙（同一份查询数据，缩略图懒加载）
        self.cover_model = CoverModel()
        self.cover_wall = CoverWallView(self)
        self.cover_wall.set_model(self.cover_model)
        self.cover_wall.selection_changed.connect(self.on_video_selected)
        self.cover_wall.double_clicked.connect(self.on_video_double_clicked)
        self.cover_wall.customContextMenuRequested.connect(self.show_cover_context_menu)

        # 视图堆叠：0=表格 / 1=封面墙
        self.view_stack = QStackedWidget()
        self.view_stack.addWidget(self.video_table)
        self.view_stack.addWidget(self.cover_wall)
        list_lay.addWidget(self.view_stack, 1)

        # 翻页栏
        page_bar = QWidget()
        page_bar.setObjectName("pageBar")
        pbl = QHBoxLayout(page_bar)
        pbl.setContentsMargins(12, 6, 12, 6)
        self.page_label = QLabel("0 / 0")
        self.page_label.setObjectName("pageLabel")
        pbl.addStretch()
        self.btn_first = QPushButton("⟨⟨"); self.btn_first.setFixedWidth(34)
        self.btn_prev = QPushButton("⟨"); self.btn_prev.setFixedWidth(34)
        self.btn_next = QPushButton("⟩"); self.btn_next.setFixedWidth(34)
        self.btn_last = QPushButton("⟩⟩"); self.btn_last.setFixedWidth(34)
        for b in (self.btn_first, self.btn_prev, self.btn_next, self.btn_last):
            b.setCursor(Qt.PointingHandCursor)
            b.setProperty("role", "icon")
        self.btn_first.clicked.connect(self.go_first_page)
        self.btn_prev.clicked.connect(self.go_prev_page)
        self.btn_next.clicked.connect(self.go_next_page)
        self.btn_last.clicked.connect(self.go_last_page)
        pbl.addWidget(self.btn_first)
        pbl.addWidget(self.btn_prev)
        pbl.addWidget(self.page_label)
        pbl.addWidget(self.btn_next)
        pbl.addWidget(self.btn_last)
        list_lay.addWidget(page_bar)

        list_area.setMinimumHeight(180)
        content.addWidget(list_area)

        # 下方详情面板（卡片式，横向分列）
        self.detail_panel = self._build_detail_panel()
        self.detail_scroll = QScrollArea()
        self.detail_scroll.setWidgetResizable(True)
        self.detail_scroll.setFrameShape(QScrollArea.NoFrame)
        self.detail_scroll.setWidget(self.detail_panel)
        self.detail_scroll.setMinimumHeight(180)
        content.addWidget(self.detail_scroll)

        content.setStretchFactor(0, 3)
        content.setStretchFactor(1, 2)
        content.setSizes([520, 320])
        self.content_splitter = content
        main_lay.addWidget(content, 1)

        # -- 状态栏 --
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("就绪")
        self.video_count_label = QLabel("0 个视频")
        self.video_count_label.setObjectName("videoCountLabel")
        self.status_bar.addPermanentWidget(self.video_count_label)

    def _build_detail_panel(self):
        """构建下方详情面板。

        从左到右：
        1) 两~三列可编辑 metadata（同一个垂直滚动区，一起上下滚动）：
           - 基础列（常用字段在上：标题/星级/标签/演员/路径/描述…）
           - JAVDB 列（有 JAVDB 信息时显示；无则为国产视频隐藏）
           - 文件信息列（大小/时长/分辨率等）
        2) 竖排操作按钮（播放 / 保存 / 更多）
        3) 封面
        """
        panel = QWidget()
        panel.setObjectName("detailPanel")
        panel.setMinimumHeight(160)
        root_lay = QHBoxLayout(panel)
        root_lay.setContentsMargins(16, 12, 16, 12)
        root_lay.setSpacing(16)

        # ---- 左侧：metadata 滚动区（多列作为一体上下滚动）----
        self.detail_meta_scroll = QScrollArea()
        self.detail_meta_scroll.setObjectName("detailMetaScroll")
        self.detail_meta_scroll.setWidgetResizable(True)
        self.detail_meta_scroll.setFrameShape(QFrame.NoFrame)
        self.detail_meta_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.detail_meta_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)

        meta_widget = QWidget()
        meta_widget.setObjectName("detailMetaBody")
        meta_lay = QHBoxLayout(meta_widget)
        meta_lay.setContentsMargins(0, 0, 8, 0)
        meta_lay.setSpacing(18)

        def _row(label_text, widget, top_align=False, label_w=60):
            row = QWidget()
            row.setStyleSheet("background: transparent;")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(0, 0, 0, 0)
            rl.setSpacing(8)
            lbl = QLabel(label_text)
            lbl.setObjectName("detailFormLabel")
            lbl.setFixedWidth(label_w)
            lbl.setAlignment(Qt.AlignRight |
                             (Qt.AlignTop if top_align else Qt.AlignVCenter))
            rl.addWidget(lbl)
            rl.addWidget(widget, 1)
            return row

        def _section(text):
            lbl = QLabel(text)
            lbl.setObjectName("detailSectionTitle")
            lbl.setContentsMargins(0, 2, 0, 0)
            return lbl

        from PySide6.QtWidgets import QPlainTextEdit as _PTE

        # ============ 列 1：基础信息（常用字段在上）============
        self.meta_col_basic = QWidget()
        self.meta_col_basic.setObjectName("detailMetaCol")
        col1 = QVBoxLayout(self.meta_col_basic)
        col1.setContentsMargins(0, 0, 0, 0)
        col1.setSpacing(5)
        col1.addWidget(_section("基础信息"))

        self.detail_title_edit = QLineEdit()
        self.detail_title_edit.setObjectName("detailTitleEdit")
        self.detail_title_edit.setPlaceholderText("标题")
        col1.addWidget(_row("标题", self.detail_title_edit))

        self.detail_sub = QLabel("")
        self.detail_sub.setObjectName("detailSub")
        self.detail_sub.setContentsMargins(68, 0, 0, 0)
        col1.addWidget(self.detail_sub)

        # 星级（点击即改）
        star_row_w = QWidget()
        star_row_w.setStyleSheet("background: transparent;")
        star_row = QHBoxLayout(star_row_w)
        star_row.setContentsMargins(0, 0, 0, 0)
        star_row.setSpacing(8)
        star_lbl = QLabel("星级")
        star_lbl.setObjectName("detailFormLabel")
        star_lbl.setFixedWidth(60)
        star_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        star_row.addWidget(star_lbl)
        self.detail_stars_label = ClickableLabel("☆☆☆☆☆")
        self.detail_stars_label.setStyleSheet(
            f"font-size: 16px; color: {color_hex('star_on')};"
        )
        self.detail_stars_label.setCursor(Qt.PointingHandCursor)
        self.detail_stars_label.setToolTip("点击设置星级（点同一星降级）")
        self.detail_stars_label.clicked.connect(self._detail_star_clicked)
        star_row.addWidget(self.detail_stars_label)
        star_hint = QLabel("点击设置")
        star_hint.setObjectName("detailHint")
        star_row.addWidget(star_hint)
        star_row.addStretch()
        col1.addWidget(star_row_w)

        self.detail_tags_edit = QLineEdit()
        self.detail_tags_edit.setPlaceholderText("标签，逗号分隔")
        col1.addWidget(_row("标签", self.detail_tags_edit))

        # 演员：只读 + 可点击跳演员详情
        actor_row_w = QWidget()
        actor_row_w.setStyleSheet("background: transparent;")
        actor_row = QHBoxLayout(actor_row_w)
        actor_row.setContentsMargins(0, 0, 0, 0)
        actor_row.setSpacing(8)
        actor_lbl = QLabel("演员")
        actor_lbl.setObjectName("detailFormLabel")
        actor_lbl.setFixedWidth(60)
        actor_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        actor_row.addWidget(actor_lbl)
        self.actor_links_container = QWidget()
        self.actor_links_container.setStyleSheet("background: transparent;")
        self.actor_links_layout = QHBoxLayout(self.actor_links_container)
        self.actor_links_layout.setContentsMargins(0, 0, 0, 0)
        self.actor_links_layout.setSpacing(6)
        self.actor_links_layout.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        actor_row.addWidget(self.actor_links_container, 1)
        col1.addWidget(actor_row_w)

        # 文件路径：只读可选可复制
        path_w = QWidget()
        path_w.setStyleSheet("background: transparent;")
        path_lay = QHBoxLayout(path_w)
        path_lay.setContentsMargins(0, 0, 0, 0)
        path_lay.setSpacing(6)
        self.detail_path_edit = QLineEdit()
        self.detail_path_edit.setObjectName("detailValueMono")
        self.detail_path_edit.setProperty("role", "readonly")
        self.detail_path_edit.setReadOnly(True)
        self.detail_path_edit.setPlaceholderText("文件路径")
        self.detail_path_edit.setToolTip("只读：可选择后复制")
        path_lay.addWidget(self.detail_path_edit, 1)
        self.btn_copy_path = QPushButton("复制")
        self.btn_copy_path.setCursor(Qt.PointingHandCursor)
        self.btn_copy_path.setStyleSheet("font-size: 11px; padding: 2px 8px;")
        self.btn_copy_path.clicked.connect(self._copy_current_path)
        path_lay.addWidget(self.btn_copy_path)
        col1.addWidget(_row("路径", path_w))

        self.detail_desc_edit = _PTE()
        self.detail_desc_edit.setPlaceholderText("描述…")
        self.detail_desc_edit.setMinimumHeight(58)
        self.detail_desc_edit.setMaximumHeight(110)
        col1.addWidget(_row("描述", self.detail_desc_edit, top_align=True))

        self.detail_year_edit = QLineEdit()
        self.detail_year_edit.setPlaceholderText("年份（如 2024）")
        col1.addWidget(_row("年份", self.detail_year_edit))
        self.detail_genre_edit = QLineEdit()
        self.detail_genre_edit.setPlaceholderText("分类 / 类型")
        col1.addWidget(_row("分类", self.detail_genre_edit))

        self.detail_created_edit = QLineEdit()
        self.detail_created_edit.setObjectName("detailValueMono")
        self.detail_created_edit.setPlaceholderText("YYYY-MM-DD HH:MM:SS")
        col1.addWidget(_row("创建时间", self.detail_created_edit))
        col1.addStretch()

        # ============ 列 2：JAVDB 信息（无数据时整列隐藏）============
        self.meta_col_javdb = QWidget()
        self.meta_col_javdb.setObjectName("detailMetaCol")
        col2 = QVBoxLayout(self.meta_col_javdb)
        col2.setContentsMargins(0, 0, 0, 0)
        col2.setSpacing(5)
        col2.addWidget(_section("JAVDB 信息"))

        self.detail_code_edit = QLineEdit()
        self.detail_code_edit.setPlaceholderText("番号，如 ABC-123")
        col2.addWidget(_row("番号", self.detail_code_edit))
        self.detail_javdb_title_edit = QLineEdit()
        self.detail_javdb_title_edit.setPlaceholderText("JAVDB 标题")
        col2.addWidget(_row("JAVDB标题", self.detail_javdb_title_edit))
        self.detail_javdb_tags_edit = QLineEdit()
        self.detail_javdb_tags_edit.setPlaceholderText("JAVDB 标签，逗号分隔")
        col2.addWidget(_row("JAVDB标签", self.detail_javdb_tags_edit))
        self.detail_score_edit = QLineEdit()
        self.detail_score_edit.setPlaceholderText("如 4.5")
        col2.addWidget(_row("JAVDB评分", self.detail_score_edit))
        self.detail_release_date_edit = QLineEdit()
        self.detail_release_date_edit.setPlaceholderText("YYYY-MM-DD")
        col2.addWidget(_row("发行日期", self.detail_release_date_edit))
        self.detail_studio_edit = QLineEdit()
        self.detail_studio_edit.setPlaceholderText("厂商 / 片商")
        col2.addWidget(_row("厂商", self.detail_studio_edit))
        self.detail_series_edit = QLineEdit()
        self.detail_series_edit.setPlaceholderText("系列")
        col2.addWidget(_row("系列", self.detail_series_edit))

        mag_head = QWidget()
        mag_head.setStyleSheet("background: transparent;")
        mhl = QHBoxLayout(mag_head)
        mhl.setContentsMargins(0, 2, 0, 0)
        mhl.setSpacing(8)
        mag_lbl = QLabel("磁力链接")
        mag_lbl.setObjectName("detailFormLabel")
        mag_lbl.setFixedWidth(60)
        mag_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        mhl.addWidget(mag_lbl)
        self.btn_copy_magnets = QPushButton("复制全部")
        self.btn_copy_magnets.setCursor(Qt.PointingHandCursor)
        self.btn_copy_magnets.setStyleSheet("font-size: 11px; padding: 2px 8px;")
        self.btn_copy_magnets.clicked.connect(self._copy_magnets_from_editor)
        mhl.addWidget(self.btn_copy_magnets)
        mhl.addStretch()
        col2.addWidget(mag_head)
        self.detail_magnet_edit = _PTE()
        self.detail_magnet_edit.setObjectName("detailValueMono")
        self.detail_magnet_edit.setPlaceholderText("每行一条磁力链接（可编辑）")
        self.detail_magnet_edit.setMinimumHeight(78)
        self.detail_magnet_edit.setMaximumHeight(140)
        self.detail_magnet_edit.textChanged.connect(self._update_magnet_copy_button)
        col2.addWidget(self.detail_magnet_edit)
        col2.addStretch()

        # ============ 列 3：文件信息 ============
        self.meta_col_misc = QWidget()
        self.meta_col_misc.setObjectName("detailMetaCol")
        col3 = QVBoxLayout(self.meta_col_misc)
        col3.setContentsMargins(0, 0, 0, 0)
        col3.setSpacing(5)
        col3.addWidget(_section("文件信息"))

        self.detail_file_size_edit = QLineEdit()
        self.detail_file_size_edit.setObjectName("detailValueMono")
        self.detail_file_size_edit.setPlaceholderText("例如 12.5 MB")
        col3.addWidget(_row("大小", self.detail_file_size_edit))
        self.detail_duration_edit = QLineEdit()
        self.detail_duration_edit.setObjectName("detailValueMono")
        self.detail_duration_edit.setPlaceholderText("例如 00:12:30")
        col3.addWidget(_row("时长", self.detail_duration_edit))
        self.detail_resolution_edit = QLineEdit()
        self.detail_resolution_edit.setObjectName("detailValueMono")
        self.detail_resolution_edit.setPlaceholderText("例如 1920x1080")
        col3.addWidget(_row("分辨率", self.detail_resolution_edit))
        col3.addSpacing(6)
        self.btn_toggle_javdb = QPushButton("编辑 JAVDB 信息")
        self.btn_toggle_javdb.setCursor(Qt.PointingHandCursor)
        self.btn_toggle_javdb.setStyleSheet("font-size: 11px; padding: 3px 8px;")
        self.btn_toggle_javdb.setToolTip("显示/隐藏 JAVDB 字段（国产视频默认隐藏）")
        self.btn_toggle_javdb.clicked.connect(self._toggle_javdb_column)
        col3.addWidget(self.btn_toggle_javdb)
        col3.addStretch()

        meta_lay.addWidget(self.meta_col_basic, 3)
        meta_lay.addWidget(self.meta_col_javdb, 3)
        meta_lay.addWidget(self.meta_col_misc, 2)
        self.detail_meta_scroll.setWidget(meta_widget)
        self.detail_meta_scroll.viewport().setAutoFillBackground(False)
        meta_widget.setAutoFillBackground(False)
        root_lay.addWidget(self.detail_meta_scroll, 1)

        # ---- 中间：操作按钮竖排一列 ----
        actions_col = QVBoxLayout()
        actions_col.setContentsMargins(0, 0, 0, 0)
        actions_col.setSpacing(8)
        self.btn_play = QPushButton("▶ 播放")
        self.btn_play.setProperty("role", "primary")
        self.btn_play.setCursor(Qt.PointingHandCursor)
        self.btn_play.setFixedSize(96, 34)
        self.btn_play.clicked.connect(lambda: self._play_video(self._current_video_id))
        self.btn_save = QPushButton("💾 保存")
        self.btn_save.setProperty("role", "primary")
        self.btn_save.setCursor(Qt.PointingHandCursor)
        self.btn_save.setFixedSize(96, 34)
        self.btn_save.clicked.connect(self._save_video_info)
        self.btn_more = QPushButton("⋯ 更多")
        self.btn_more.setCursor(Qt.PointingHandCursor)
        self.btn_more.setFixedSize(96, 34)
        self.btn_more.clicked.connect(self._show_more_menu)
        actions_col.addWidget(self.btn_play)
        actions_col.addWidget(self.btn_save)
        actions_col.addWidget(self.btn_more)
        actions_col.addStretch()
        root_lay.addLayout(actions_col)

        # ---- 最右侧：封面 ----
        cover_col = QVBoxLayout()
        cover_col.setContentsMargins(0, 0, 0, 0)
        cover_col.setSpacing(0)
        self.cover_label = QLabel()
        self.cover_label.setObjectName("coverLabel")
        cover_w = 168
        self.cover_label.setFixedSize(cover_w, int(cover_w / Tokens.COVER_RATIO))
        self.cover_label.setAlignment(Qt.AlignCenter)
        self.cover_label.setText("封面")
        cover_col.addWidget(self.cover_label, 0, Qt.AlignTop | Qt.AlignHCenter)
        cover_col.addStretch()
        root_lay.addLayout(cover_col)

        return panel

    def _show_more_menu(self):
        """详情面板「⋯ 更多」按钮：弹出二级操作菜单。"""
        menu = QMenu(self.detail_panel)
        menu.addAction("★ 设置星级", self._show_star_dialog)
        menu.addAction("# 添加标签", self._add_tag_to_video)
        menu.addSeparator()
        menu.addAction("🔎 更新 JAVDB", self._fetch_javdb_info)
        menu.addAction("🖼 刷新封面", lambda: self._refresh_thumbnail(self._current_video_id))
        menu.addAction("📂 打开目录", self._open_current_dir)
        menu.addSeparator()
        del_act = menu.addAction("🗑 删除视频")
        del_act.triggered.connect(lambda: self._delete_videos([self._current_video_id]))
        menu.exec(self.btn_more.mapToGlobal(QPoint(0, self.btn_more.height())))

    def _clear_layout(self, layout):
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                # 立即隐藏/脱离父级，再 deleteLater：避免事件循环延迟删除期间留下残影
                w.hide()
                w.setParent(None)
                w.deleteLater()
            elif item.layout() is not None:
                # 嵌套布局也要递归清空，避免残留控件
                self._clear_layout(item.layout())

    # ==================================================================
    # 菜单（Phase 1 - 对齐 v1 全部菜单项）
    # ==================================================================
    def create_menus(self):
        mb = self.menuBar()

        # ---- 文件 ----
        file_menu = mb.addMenu("文件")
        file_menu.addAction("扫描媒体文件", self.on_scan_media)
        file_menu.addAction("智能媒体库更新", self.on_comprehensive_media_update)
        file_menu.addSeparator()
        file_menu.addAction("导入NFO文件", self.on_import_nfo)
        file_menu.addAction("导入视频文件", self.on_import_videos)
        file_menu.addSeparator()
        file_menu.addAction("批量导入NFO信息", self.on_batch_import_nfo_for_no_actors)
        file_menu.addAction("批量导入JAVDB信息", self.on_batch_import_javdb_for_no_title)
        file_menu.addSeparator()
        file_menu.addAction("去重复", self.on_remove_duplicates)
        file_menu.addAction("去重复管理（交互式）", self.on_open_duplicates)

        # ---- 工具 ----
        tools_menu = mb.addMenu("工具")
        tools_menu.addAction("标签管理", self.on_manage_tags)
        tools_menu.addAction("文件夹管理", self.on_manage_folders)
        tools_menu.addAction("📊 库统计", self.on_open_stats)
        tools_menu.addSeparator()
        tools_menu.addAction("同步打分到文件", self.on_sync_stars_to_filename)
        tools_menu.addSeparator()
        tools_menu.addAction("批量计算MD5", self.on_batch_calculate_md5)
        tools_menu.addAction("智能去重", self.on_smart_remove_duplicates)
        tools_menu.addAction("文件移动管理", self.on_file_move_manager)
        tools_menu.addSeparator()
        tools_menu.addAction("清理演员信息", self.on_clean_actor_data)
        tools_menu.addAction("重新导入元数据", self.on_reimport_metadata)
        tools_menu.addSeparator()
        tools_menu.addAction("批量生成封面", self.on_batch_generate_thumbnails)
        tools_menu.addAction("批量自动更新所有标签", self.on_batch_auto_tag_all)
        tools_menu.addAction("批量标注没有标签的文件", self.on_batch_auto_tag_no_tags)
        tools_menu.addAction("批量清理文件名", self.on_batch_clean_filenames)
        tools_menu.addSeparator()
        tools_menu.addAction("修正JAVDB错误信息", self.on_fix_javdb_error_titles)
        tools_menu.addSeparator()
        tools_menu.addAction("快速智能媒体库更新", self.on_quick_smart_media_update)
        tools_menu.addSeparator()
        tools_menu.addAction("⚠️ 完全重置数据库", self.on_full_database_reset)
        tools_menu.addSeparator()
        tools_menu.addAction("JAV信息面板", self.open_jav_info_dialog)

        # ---- 界面 ----
        view_menu = mb.addMenu("界面")
        view_menu.addAction("列表视图", lambda: self._switch_view(0))
        view_menu.addAction("封面墙视图", lambda: self._switch_view(1))
        view_menu.addSeparator()
        view_menu.addAction("刷新", self.refresh_data)
        view_menu.addAction("清空筛选", self.clear_filters)
        view_menu.addAction("重置界面布局", self.on_reset_gui_layout)

        # ---- 帮助 ----
        help_menu = mb.addMenu("帮助")
        help_menu.addAction("关于", self.show_about)
        help_menu.addAction("快捷键", self.show_shortcuts)

    # ==================================================================
    # 快捷键（对齐 v1）
    # ==================================================================
    def create_shortcuts(self):
        QShortcut(QKeySequence("Ctrl+R"), self, activated=self.refresh_data)
        QShortcut(QKeySequence("Ctrl+F"), self, activated=self._focus_search)
        for i in range(6):
            QShortcut(QKeySequence(f"Ctrl+{i}"), self,
                      activated=lambda r=i: self._quick_set_star(r))
        QShortcut(QKeySequence(Qt.Key_Space), self, activated=self._play_current)
        QShortcut(QKeySequence(Qt.Key_Return), self, activated=self._gen_thumb_current)

        # 列表专属：当视频列表有焦点时，直接按 0-5 数字键打分（无需 Ctrl）
        # 用 WidgetShortcut 作用域，避免和搜索框输入冲突
        for i in range(6):
            sc = QShortcut(QKeySequence(str(i)), self.video_table,
                           activated=lambda r=i: self._quick_set_star(r))
            sc.setContext(Qt.WidgetShortcut)
        # 封面墙同样生效（WidgetShortcut 互斥，不会与表格双触发）
        for i in range(6):
            sc = QShortcut(QKeySequence(str(i)), self.cover_wall,
                           activated=lambda r=i: self._quick_set_star(r))
            sc.setContext(Qt.WidgetShortcut)

    def _focus_search(self):
        """Ctrl+F：聚焦搜索框并全选。"""
        self.search_input.setFocus()
        self.search_input.selectAll()

    def _quick_set_star(self, rating):
        """快捷键设置星级：支持批量（多选时确认后批量设置）。"""
        ids = self._active_view_selected_ids()
        if not ids:
            # 兼容：无多选时用当前选中
            if self._current_video_id is not None:
                ids = [self._current_video_id]
            else:
                self.status_bar.showMessage("请先选择视频", 2000)
                return

        if len(ids) == 1:
            self._set_stars(ids, rating)
        else:
            star_text = f"{rating} 星" if rating > 0 else "清除星级"
            reply = QMessageBox.question(
                self, "确认批量设置",
                f"确定要将选中的 {len(ids)} 个视频设置为{star_text}吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes
            )
            if reply == QMessageBox.Yes:
                self._set_stars(ids, rating)

    def _set_stars(self, video_ids, rating):
        """设置一批视频的星级并刷新（同步 DB + 视图局部刷新）。"""
        ok = 0
        for vid in video_ids:
            if self.core.update_video(vid, stars=rating):
                ok += 1
        star_text = f"{rating} 星" if rating > 0 else "清除星级"
        self.status_bar.showMessage(f"已将 {ok}/{len(video_ids)} 个视频设置为{star_text}", 3000)
        # 刷新当前页（星级列会重绘）
        self.load_videos()
        # 若当前详情是其中之一，只更新星级显示（不重载整个表单，避免覆盖未保存编辑）
        if self._current_video_id in video_ids:
            self._current_stars = rating
            self.detail_stars_label.setText(
                "★" * rating + "☆" * (5 - rating)
            )

    def _play_current(self):
        if self._current_video_id is not None:
            self._play_video(self._current_video_id)

    def _gen_thumb_current(self):
        """Enter：为当前视频生成封面。"""
        if self._current_video_id is not None:
            self._refresh_thumbnail(self._current_video_id)

    # ==================================================================
    # 主题 / 导航 / 搜索
    # ==================================================================
    def _toggle_theme(self):
        self.theme_mgr.toggle()
        self._update_theme_button()
        self._refresh_inline_colors()

    def _update_theme_button(self):
        self.btn_theme.setText("☀" if self.theme_mgr.theme_name == "dark" else "☾")

    def _refresh_inline_colors(self):
        """主题切换后刷新内联 setStyleSheet 的颜色（QSS 占位符不作用于内联样式）。

        base.qss 的 @@token@@ 只在 ThemeManager.apply() 时插值一次，而各组件
        的 setStyleSheet(f"color: {color_hex(...)}") 内联样式不会自动跟随。
        需要在这里重建常驻组件的内联样式。
        """
        # 详情面板星级标签
        if hasattr(self, 'detail_stars_label'):
            self.detail_stars_label.setStyleSheet(
                f"font-size:16px; color: {color_hex('star_on')};"
            )
        # 重新加载详情面板的演员链接区（颜色在内联 stylesheet 中）
        if self._current_video_id is not None:
            self.load_detail(self._current_video_id)

    def _toggle_online_only(self):
        self.show_online_only = self.btn_online.isChecked()
        self.video_model._current_page_no = 0
        self.load_videos()

    def _on_star_filter_change(self, idx):
        """星级筛选变化（0=全部，1-5=该星级及以上）。"""
        self._star_filter = idx  # idx 直接对应星级（0=全部，1=★1+...5=★5）
        self.video_model._current_page_no = 0
        self.load_videos()

    def _on_search(self):
        self._search_text = self.search_input.text().strip()
        self.is_filtering = bool(self._search_text)
        self.video_model._current_page_no = 0
        self.load_videos()

    def on_nav_changed(self, key):
        """侧栏导航变化 → 设置筛选 → 重新加载。"""
        self._nav_filter = key
        # 管理类导航：打开对应对话框
        if key == 'tags':
            self.on_manage_tags(); return
        if key == 'folders':
            self.on_manage_folders(); return
        if key == 'actors':
            from pyside_v2.dialogs import ActorBrowserDialog
            ActorBrowserDialog(self).exec(); return
        if key == 'settings':
            self.on_open_settings(); return
        # 筛选类导航：重新查询
        self.video_model._current_page_no = 0
        self.load_videos()

    # ==================================================================
    # 设置 / 统计 / 去重复 / 视频定位
    # ==================================================================
    def on_open_settings(self):
        """打开设置对话框，确定后立即应用。"""
        from pyside_v2.dialogs.settings import SettingsDialog
        dlg = SettingsDialog(self)
        if dlg.exec():
            self.apply_settings()

    def apply_settings(self):
        """将 gui_config_v2.json 的设置应用到运行中的界面（无需重启）。"""
        s = self.core_settings
        # 主题
        theme = s.get("theme")
        if theme and theme != self.theme_mgr.theme_name:
            self.theme_mgr.apply(theme)
            self._update_theme_button()
            self._refresh_inline_colors()
        # 每页条数（两个 model 同步；页码归零后重载）
        page_size = int(s.get("page_size") or 300)
        if page_size != self.video_model.page_size:
            self.video_model._page_size = page_size
            self.cover_model._page_size = page_size
            self.video_model._current_page_no = 0
            self.load_videos()
        # 搜索防抖
        self._search_timer.setInterval(int(s.get("search_debounce_ms") or 500))
        # 默认仅在线
        show_online = bool(s.get("show_online_only"))
        if show_online != self.show_online_only:
            self.show_online_only = show_online
            self.btn_online.setChecked(show_online)
            self.load_videos()
        self.status_bar.showMessage("✅ 设置已应用", 3000)

    def on_open_stats(self):
        """打开库统计面板。"""
        from pyside_v2.dialogs.stats import StatsDialog
        StatsDialog(self).exec()

    def on_open_duplicates(self):
        """打开交互式去重复管理界面；关闭后刷新主列表。"""
        from pyside_v2.dialogs.duplicates import DuplicatesDialog
        DuplicatesDialog(self).exec()
        self.load_videos()

    def on_full_database_reset(self):
        """完全重置数据库（batch_tasks 内置二次确认）。"""
        from pyside_v2.actions.batch_tasks import full_database_reset
        full_database_reset(self)

    def select_video_by_id(self, video_id):
        """在当前视图中定位视频行（供演员详情等跳转）。"""
        if video_id is None:
            return False
        row = None
        for r in range(self.video_model.rowCount()):
            if self.video_model.video_id_at(r) == video_id:
                row = r
                break
        if row is None:
            self.status_bar.showMessage("目标不在当前页，请调整筛选或翻页", 4000)
            return False
        # 定位到封面墙（若当前在封面视图）
        if self.view_stack.currentIndex() == 1:
            self.cover_wall.select_video_by_id(video_id)
        else:
            self.video_table.selectRow(row)
            self.video_table.scrollTo(self.video_model.index(row, 0))
        self._current_video_id = video_id
        self.load_detail(video_id)
        return True

    def _open_current_dir(self):
        """在文件管理器中打开当前视频所在目录。"""
        if self._current_video_id is None:
            return
        try:
            file_path = self.core.get_video_path(self._current_video_id)
            if not file_path:
                return
            import os, subprocess
            folder = os.path.dirname(file_path)
            if platform.system() == 'Darwin':
                subprocess.Popen(['open', folder])
            elif platform.system() == 'Windows':
                subprocess.Popen(['explorer', folder])
            else:
                subprocess.Popen(['xdg-open', folder])
        except Exception as e:
            self.show_error("打开目录失败", str(e))

    # ==================================================================
    # 右键菜单（单选/多选，对齐 v1）
    # ==================================================================
    def show_context_menu(self, position):
        """列表右键菜单。position 是 video_table viewport 相对坐标。"""
        from PySide6.QtWidgets import QApplication as _QApp
        index = self.video_table.indexAt(position)
        if not index.isValid():
            return
        # 确保点击项在选中集合里
        ids = self.video_table.selected_video_ids()
        vid_clicked = index.data(Qt.UserRole)
        if vid_clicked not in ids:
            self.video_table.selectRow(index.row())
            ids = [vid_clicked]

        menu = QMenu(self)
        count = len(ids)

        if count == 1:
            self._build_single_menu(menu, ids[0])
        else:
            self._build_batch_menu(menu, ids, count)

        menu.exec(self.video_table.viewport().mapToGlobal(position))

    def show_cover_context_menu(self, position):
        """封面墙右键菜单。position 是 cover_wall viewport 相对坐标。"""
        index = self.cover_wall.indexAt(position)
        if not index.isValid():
            return
        ids = self.cover_wall.selected_video_ids()
        vid_clicked = index.data(Qt.UserRole)
        if vid_clicked not in ids:
            self.cover_wall.setCurrentIndex(index)
            ids = [vid_clicked]

        menu = QMenu(self)
        if len(ids) == 1:
            self._build_single_menu(menu, ids[0])
        else:
            self._build_batch_menu(menu, ids, len(ids))
        menu.exec(self.cover_wall.viewport().mapToGlobal(position))

    def _active_view_selected_ids(self):
        """当前可见视图（表格/封面墙）的选中 video_id 列表。"""
        if self.view_stack.currentIndex() == 1:
            return self.cover_wall.selected_video_ids()
        return self.video_table.selected_video_ids()

    def _build_single_menu(self, menu, video_id):
        """单选右键菜单。"""
        # 播放
        menu.addAction("▶ 播放", lambda: self._play_video(video_id))
        menu.addSeparator()
        # 在文件管理器显示 / 复制路径
        menu.addAction("在文件管理器中显示", lambda: self._show_in_finder(video_id))
        menu.addAction("复制文件路径", lambda: self._copy_path(video_id))
        menu.addSeparator()
        # 移动到...
        move_menu = menu.addMenu("移动到…")
        self._fill_move_menu(move_menu, lambda f: self._move_single(video_id, f))
        # 清理文件名 / 自动标签 / 更新 JAVDB / 更新元数据 / 导入NFO
        menu.addAction("清理文件名", lambda: self._clean_filename_single(video_id))
        menu.addAction("自动标签", lambda: self._auto_tag_single(video_id))
        menu.addAction("🔎 更新 JAVDB 信息", lambda: self._fetch_javdb_for_videos([video_id]))
        menu.addAction("更新元数据", lambda: self._update_metadata([video_id]))
        menu.addAction("导入 NFO…", lambda: self._import_nfo_single(video_id))
        menu.addSeparator()
        # 快速设置星级
        star_menu = menu.addMenu("快速设置星级")
        star_menu.addAction("清除星级", lambda: self._set_stars([video_id], 0))
        for i in range(1, 6):
            star_menu.addAction(f"{'★'*i} {i} 星", lambda r=i: self._set_stars([video_id], r))
        menu.addSeparator()
        # 刷新封面
        menu.addAction("刷新封面", lambda: self._refresh_thumbnail(video_id))
        # 视频旋转子菜单
        rotate_menu = menu.addMenu("顺时针旋转")
        rotate_menu.addAction("旋转 90°", lambda: self._rotate_video(video_id, 90))
        rotate_menu.addAction("旋转 180°", lambda: self._rotate_video(video_id, 180))
        rotate_menu.addAction("旋转 270°", lambda: self._rotate_video(video_id, 270))
        # 迁移/复制 JavSP（单个）
        migrate_menu = menu.addMenu("迁移 JavSP 到…")
        self._fill_move_menu(migrate_menu, lambda f: self._migrate_javsp([video_id], f, is_copy=False))
        copy_menu = menu.addMenu("复制 JavSP 到…")
        self._fill_move_menu(copy_menu, lambda f: self._migrate_javsp([video_id], f, is_copy=True))
        menu.addSeparator()
        # 删除
        del_action = menu.addAction("🗑 删除视频")
        del_action.triggered.connect(lambda: self._delete_videos([video_id]))

    def _build_batch_menu(self, menu, ids, count):
        """多选右键菜单（批量）。"""
        menu.addAction(f"已选择 {count} 个文件").setEnabled(False)
        menu.addSeparator()
        # 批量星级
        star_menu = menu.addMenu(f"批量设置星级 ({count})")
        star_menu.addAction("清除星级", lambda: self._set_stars(ids, 0))
        for i in range(1, 6):
            star_menu.addAction(f"{'★'*i} {i} 星", lambda r=i: self._set_stars(ids, r))
        menu.addSeparator()
        # 批量移动
        move_menu = menu.addMenu(f"批量移动到… ({count})")
        self._fill_move_menu(move_menu, lambda f: self._batch_move(ids, f))
        # 批量迁移 JavSP
        mig_menu = menu.addMenu(f"批量迁移 JavSP 到… ({count})")
        self._fill_move_menu(mig_menu, lambda f: self._migrate_javsp(ids, f, is_copy=False))
        # 批量复制 JavSP
        cp_menu = menu.addMenu(f"批量复制 JavSP 到… ({count})")
        self._fill_move_menu(cp_menu, lambda f: self._migrate_javsp(ids, f, is_copy=True))
        menu.addSeparator()
        # 批量清理文件名 / 自动标签 / 更新 JAVDB / 更新元数据 / 生成封面
        menu.addAction(f"批量清理文件名 ({count})", lambda: self._batch_clean_filename(ids))
        menu.addAction(f"🏷 批量自动标签 ({count})", lambda: self._auto_tag_batch(ids))
        menu.addAction(f"🔎 批量更新 JAVDB ({count})", lambda: self._fetch_javdb_for_videos(ids))
        menu.addAction(f"批量更新元数据 ({count})", lambda: self._update_metadata(ids))
        menu.addAction(f"🖼 批量生成封面 ({count})", lambda: self._generate_thumbnails_batch(ids))
        menu.addSeparator()
        del_action = menu.addAction(f"批量删除 ({count})")
        del_action.triggered.connect(lambda: self._delete_videos(ids))

    def _fill_move_menu(self, move_menu, handler):
        """填充"移动到"子菜单（在线文件夹列表）。"""
        online_folders = self.core.get_online_folders()
        if online_folders:
            for folder in online_folders:
                name = os.path.basename(folder) or folder
                move_menu.addAction(name, lambda checked=False, f=folder: handler(f))
        else:
            move_menu.addAction("（无在线文件夹）").setEnabled(False)

    # ---- 右键菜单调用的操作 ----
    def _show_in_finder(self, video_id):
        try:
            fp = self.core.get_video_path(video_id)
            if not fp:
                return
            import subprocess
            if platform.system() == 'Darwin':
                subprocess.Popen(['open', '-R', fp])
            elif platform.system() == 'Windows':
                subprocess.Popen(['explorer', '/select,', fp])
            else:
                subprocess.Popen(['xdg-open', os.path.dirname(fp)])
        except Exception as e:
            self.show_error("打开失败", str(e))

    def _copy_path(self, video_id):
        try:
            fp = self.core.get_video_path(video_id)
            if fp:
                QApplication.clipboard().setText(fp)
                self.status_bar.showMessage("文件路径已复制", 2000)
        except Exception as e:
            self.show_error("复制失败", str(e))

    def _move_single(self, video_id, target_folder):
        """移动单个文件到目标文件夹。"""
        try:
            old_path = self.core.get_video_path(video_id)
            if not old_path:
                return
            self.core.move_file(video_id, old_path, target_folder)
            self.status_bar.showMessage(f"已移动到 {os.path.basename(target_folder)}", 3000)
            self.load_videos()
        except FileExistsError as e:
            self.show_error("移动失败", str(e))
        except Exception as e:
            self.show_error("移动失败", str(e))

    def _batch_move(self, ids, target_folder):
        """批量移动。"""
        ok = 0
        for vid in ids:
            try:
                old_path = self.core.get_video_path(vid)
                if old_path:
                    self.core.move_file(vid, old_path, target_folder)
                    ok += 1
            except Exception:
                pass
        self.status_bar.showMessage(f"已移动 {ok}/{len(ids)} 到 {os.path.basename(target_folder)}", 4000)
        self.load_videos()

    def _clean_filename_single(self, video_id):
        ok, msg = self.core.clean_filename_for_video(video_id)
        self.status_bar.showMessage(msg, 3000)
        if ok:
            self.load_videos()

    def _batch_clean_filename(self, ids):
        ok = 0
        for vid in ids:
            success, _ = self.core.clean_filename_for_video(vid)
            if success:
                ok += 1
        self.status_bar.showMessage(f"已清理 {ok}/{len(ids)} 个文件名", 3000)
        self.load_videos()

    def _auto_tag_single(self, video_id):
        """自动标签单个视频（调用桥接的 auto_tag 逻辑）。"""
        self._auto_tag_batch([video_id])

    def _auto_tag_batch(self, video_ids):
        """批量自动标签（支持单选/多选；成功后刷新主列表 + 详情）。"""
        if not video_ids:
            return
        n = len(video_ids)
        self.status_bar.showMessage(f"自动标签中…（{n} 个视频，可能较慢）")
        QApplication.processEvents()
        ok_count = 0
        fail_count = 0
        for i, vid in enumerate(video_ids):
            try:
                self.core.cursor.execute("SELECT file_path FROM videos WHERE id = ?", (vid,))
                r = self.core.cursor.fetchone()
                if not r or not r[0]:
                    fail_count += 1
                    continue
                self.status_bar.showMessage(
                    f"自动标签 {i+1}/{n}: {os.path.basename(r[0])}", 3000
                )
                QApplication.processEvents()
                ok, msg = self.core.auto_tag_video(r[0], use_retry=False)
                if ok:
                    ok_count += 1
                else:
                    fail_count += 1
            except Exception as e:
                fail_count += 1
                self.status_bar.showMessage(f"自动标签失败 {vid}: {e}", 3000)
        self.status_bar.showMessage(
            f"自动标签完成：成功 {ok_count}，失败 {fail_count}", 5000
        )
        # 关键：刷新主列表（标签列才会更新）+ 当前详情
        self.load_videos()
        if self._current_video_id in video_ids:
            self.load_detail(self._current_video_id)

    def _refresh_thumbnail(self, video_id):
        """刷新封面（生成缩略图）。"""
        self.status_bar.showMessage("生成封面中…")
        try:
            self.core.cursor.execute("SELECT file_path FROM videos WHERE id = ?", (video_id,))
            r = self.core.cursor.fetchone()
            if r and r[0]:
                ok, out = self.core.generate_thumbnail_for_video(r[0])
                if ok and out:
                    # 写入 thumbnail_data（读完临时文件即删）
                    with open(out, 'rb') as f:
                        data = f.read()
                    try:
                        os.unlink(out)
                    except OSError:
                        pass
                    self.core.cursor.execute(
                        "UPDATE videos SET thumbnail_data=?, "
                        "updated_at=datetime('now', 'localtime') WHERE id=?",
                        (data, video_id)
                    )
                    self.core.conn.commit()
                    self.status_bar.showMessage("封面已刷新", 3000)
                    if self._current_video_id == video_id:
                        self._load_cover(video_id)
                    if self.view_stack.currentIndex() == 1:
                        self._load_cover_thumbnails()
                else:
                    self.status_bar.showMessage(out or "生成失败", 3000)
        except Exception as e:
            self.status_bar.showMessage(f"生成封面失败: {e}", 3000)

    def _generate_thumbnails_batch(self, ids):
        """批量生成封面（对齐 Tk batch_generate_thumbnails_from_context）。"""
        if not ids:
            return
        from pyside_v2.actions import batch_tasks
        batch_tasks.batch_generate_thumbnails(self, video_ids=ids)

    def _update_metadata(self, ids):
        """更新元数据（单/批通用，对齐 Tk update_single_file_metadata）。

        重新获取文件大小/时长/分辨率/创建时间并写库。
        """
        if not ids:
            return
        n = len(ids)
        self.status_bar.showMessage(f"更新元数据中…（{n} 个，可能较慢）")
        QApplication.processEvents()
        ok_count = 0
        from datetime import datetime as _dt
        for i, vid in enumerate(ids):
            try:
                self.core.cursor.execute("SELECT file_path FROM videos WHERE id=?", (vid,))
                r = self.core.cursor.fetchone()
                if not r or not r[0] or not os.path.exists(r[0]):
                    continue
                file_path = r[0]
                self.status_bar.showMessage(
                    f"更新元数据 {i+1}/{n}: {os.path.basename(file_path)}", 3000
                )
                QApplication.processEvents()
                file_size = os.path.getsize(file_path)
                try:
                    stat = os.stat(file_path)
                    fctime = _dt.fromtimestamp(
                        stat.st_birthtime if hasattr(stat, 'st_birthtime') else stat.st_ctime
                    ).strftime("%Y-%m-%d %H:%M:%S")
                except Exception:
                    fctime = None
                duration, resolution = self.core.get_video_info(file_path)
                updates = {"file_size": file_size}
                if duration is not None:
                    updates["duration"] = duration
                if resolution:
                    updates["resolution"] = resolution
                if fctime:
                    updates["file_created_time"] = fctime
                if self.core.update_video(vid, **updates):
                    ok_count += 1
            except Exception:
                pass
        self.status_bar.showMessage(f"元数据更新完成：{ok_count}/{n}", 5000)
        self.load_videos()
        if self._current_video_id in ids:
            self.load_detail(self._current_video_id)

    def _import_nfo_single(self, video_id):
        """导入单个视频的 NFO（对齐 Tk import_nfo_from_context）。"""
        from PySide6.QtWidgets import QFileDialog
        nfo_path, _ = QFileDialog.getOpenFileName(
            self, "选择 NFO 文件", "", "NFO 文件 (*.nfo);;所有文件 (*)"
        )
        if not nfo_path:
            return
        try:
            ok, msg = self.core.import_nfo_file(nfo_path, video_id=video_id)
            self.status_bar.showMessage(msg, 4000)
            if ok:
                self.load_detail(video_id)
                self.load_videos()
        except Exception as e:
            self.show_error("导入 NFO 失败", str(e))

    def _delete_videos(self, ids):
        """删除视频（回收站 + 删库记录）。"""
        reply = QMessageBox.question(
            self, "确认删除",
            f"确定要删除选中的 {len(ids)} 个视频吗？\n（文件移至回收站，库记录删除）",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if reply != QMessageBox.Yes:
            return
        ok = 0
        for vid in ids:
            try:
                self.core.cursor.execute("SELECT file_path FROM videos WHERE id = ?", (vid,))
                r = self.core.cursor.fetchone()
                if r and r[0] and os.path.exists(r[0]):
                    try:
                        from send2trash import send2trash
                        send2trash(r[0])
                    except Exception:
                        pass
                if self.core.delete_video(vid):
                    ok += 1
            except Exception:
                pass
        self.status_bar.showMessage(f"已删除 {ok}/{len(ids)} 个视频", 3000)
        self.load_videos()

    def _rotate_video(self, video_id, degrees):
        """顺时针旋转视频（对接 utils.video_rotate，后台线程）。"""
        try:
            self.core.cursor.execute("SELECT file_path FROM videos WHERE id=?", (video_id,))
            r = self.core.cursor.fetchone()
            if not r or not r[0]:
                return
            file_path = r[0]
            reply = QMessageBox.question(
                self, "确认旋转",
                f"确定要将视频顺时针旋转 {degrees}° 吗？\n此操作将重新编码并覆盖原文件，可能较慢。",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            )
            if reply != QMessageBox.Yes:
                return

            self.status_bar.showMessage(f"正在旋转 {degrees}°…（后台执行）")
            QApplication.processEvents()

            from utils import video_rotate
            from pyside_v2.core.bridge import GenericWorker

            def worker_func(progress_callback, cancel_check):
                def cb(percent, msg):
                    if cancel_check():
                        return
                    p = 50 if percent == -1 else percent
                    progress_callback(msg, p, {})
                success, msg = video_rotate.rotate_video(file_path, degrees, cb)
                return {'success': success, 'msg': msg}

            worker = GenericWorker(worker_func)
            self._rotate_worker = worker    # 保存引用 + 登记等待
            self._track_worker(worker)
            def on_finished(result):
                success = result.get('success')
                msg = result.get('msg', '')
                if success:
                    self.status_bar.showMessage(f"已旋转 {degrees}°", 3000)
                    # 重新生成封面 + 刷新详情
                    self._refresh_thumbnail(video_id)
                    if self._current_video_id == video_id:
                        self.load_detail(video_id)
                else:
                    self.show_error("旋转失败", msg)
            def on_error(err):
                self.show_error("旋转出错", err)
            worker.finished_signal.connect(on_finished)
            worker.error_signal.connect(on_error)
            worker.start()
        except Exception as e:
            self.show_error("旋转失败", str(e))

    def _migrate_javsp(self, ids, target_folder, is_copy=False):
        """批量迁移/复制 JavSP 文件到目标文件夹（对接 core.migrate/copy_javsp_file）。"""
        action = "复制" if is_copy else "迁移"
        reply = QMessageBox.question(
            self, f"确认{action}",
            f"确定要{action} {len(ids)} 个视频的 JavSP 文件到\n{target_folder} 吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if reply != QMessageBox.Yes:
            return

        self.status_bar.showMessage(f"正在{action} JavSP…")
        ok = 0
        for i, vid in enumerate(ids):
            try:
                self.core.cursor.execute("SELECT file_path FROM videos WHERE id=?", (vid,))
                r = self.core.cursor.fetchone()
                if not r or not r[0]:
                    continue
                self.status_bar.showMessage(f"{action} {i+1}/{len(ids)}: {os.path.basename(r[0])}")
                QApplication.processEvents()
                if is_copy:
                    self.core.copy_javsp_file(vid, r[0], target_folder)
                else:
                    self.core.migrate_javsp_file(vid, r[0], target_folder)
                ok += 1
            except Exception as e:
                self.status_bar.showMessage(f"{action}失败 {vid}: {e}", 3000)
        self.status_bar.showMessage(f"已{action} {ok}/{len(ids)} 个 JavSP 文件", 4000)
        self.load_videos()

    # ==================================================================
    # 数据加载（Phase 2 核心 - 分页 + 核心字段，性能版）
    # ==================================================================
    def load_videos(self):
        """异步加载当前页视频列表。

        查询在后台线程执行（QueryWorker），UI 保持响应——冷查询（SQLite 大库
        首次磁盘读）可能 2-5s，热查询 0.1s。查询期间状态栏显示"加载中"。
        """
        if not self.core.ensure_connection():
            self.show_error("加载失败", "数据库连接失败")
            return

        # 构建 SQL（同步，纯字符串拼接，不查库）
        fields, where_clause, order_clause, params, offset, limit, page_size, page_no = \
            self._build_query()

        # 防止并发：若有旧 worker 在跑，等其结束（新查询覆盖）
        if hasattr(self, '_query_worker') and self._query_worker and self._query_worker.isRunning():
            self._query_worker.quit()
            self._query_worker.wait(500)

        self.status_bar.showMessage("⏳ 加载中…")
        self.video_count_label.setText("查询中…")

        # 闭包：在 worker 线程里执行 COUNT + 分页。
        # 用独立 cursor（共享 connection 但 SQLite 不支持并发游标，
        # 独立 cursor 避免和主线程/详情子查询的 cursor 冲突）。
        def do_query():
            cur = self.core.conn.cursor()
            # 强制走列表覆盖索引：查询列/过滤列都在索引内，避免行读取触发缩略图 BLOB 页
            hint = " INDEXED BY idx_videos_list_cover"

            def run(sql, sql_params):
                try:
                    cur.execute(sql, sql_params)
                except sqlite3.OperationalError as e:
                    # 旧库尚未建覆盖索引时回退
                    if "no such index" in str(e).lower():
                        cur.execute(sql.replace(hint, ""), sql_params)
                    else:
                        raise

            count_sql = f"SELECT COUNT(*) FROM videos v{hint} {where_clause}"
            run(count_sql, params)
            total = cur.fetchone()[0]
            page_sql = (f"SELECT {fields} FROM videos v{hint} {where_clause} "
                        f"{order_clause} LIMIT ? OFFSET ?")
            run(page_sql, params + [limit, offset])
            rows = cur.fetchall()
            cur.close()
            return rows, total

        from pyside_v2.workers import QueryWorker
        self._query_worker = QueryWorker(do_query, page_no, self)
        self._track_worker(self._query_worker)
        self._query_worker.finished_signal.connect(self._on_query_finished)
        self._query_worker.error_signal.connect(self._on_query_error)
        self._query_worker.start()

    def _build_query(self):
        """构建查询 SQL 各部分（同步，不执行）。"""
        fields = ('v.id, v.file_path, v.file_name, v.title, v.stars, v.tags, v.file_size, '
                  'v.duration, v.resolution, v.file_created_time, v.source_folder, '
                  # 演员子查询（索引11）
                  '(SELECT GROUP_CONCAT(a.name, ", ") FROM video_actors va '
                  'JOIN actors a ON va.actor_id=a.id WHERE va.video_id=v.id) AS actors_display, '
                  # JAVDB 番号子查询（索引12）
                  '(SELECT j.javdb_code FROM javdb_info j WHERE j.video_id=v.id) AS javdb_code, '
                  # JAVDB 评分子查询（索引13）
                  '(SELECT j.score FROM javdb_info j WHERE j.video_id=v.id) AS javdb_rating')

        conditions = []
        params = []

        if self.is_filtering and self._search_text:
            self._apply_search_filters(conditions, params)
        self._apply_nav_filter(conditions, params)

        # 在线状态以库根文件夹为粒度实时判断（不再看逐视频快照 is_nas_online）
        if getattr(self, 'show_online_only', False):
            scope_sql, scope_params = self.core.online_scope('v')
            conditions.append(scope_sql)
            params.extend(scope_params)

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""

        # 排序
        from pyside_v2.widgets.video_model import SORT_MAPPING
        order_col = 'file_created_time'
        if getattr(self.core, 'sort_column_name', None):
            order_col = SORT_MAPPING.get(self.core.sort_column_name, 'file_created_time')
        direction = "DESC" if getattr(self.core, 'sort_reverse', False) else "ASC"
        if not getattr(self.core, 'sort_column_name', None):
            direction = "DESC"
        order_clause = f"ORDER BY {order_col} {direction}"
        if getattr(self.core, 'sort_column_name', None) == 'status':
            # 与列表显示一致：按所属库根是否在线分组
            online_roots, _ = self.core.get_online_roots()
            if online_roots:
                cases = " ".join("WHEN v.source_folder LIKE ? THEN 1" for _ in online_roots)
                order_clause = f"ORDER BY CASE {cases} ELSE 0 END {direction}"
                params.extend(os.path.join(r, '') + '%' for r in online_roots)
            else:
                order_clause = f"ORDER BY v.source_folder {direction}"

        # 有筛选时不排序（结果少；排序会退化全表扫）
        has_filter = bool(self._search_text) or self._nav_filter in (
            'favorites', 'recent', 'notag'
        ) or self._nav_filter.startswith('folder:')
        if has_filter and not getattr(self.core, 'sort_column_name', None):
            order_clause = ""

        page_size = self.video_model.page_size
        page_no = self.video_model.current_page_no
        offset = page_no * page_size
        limit = page_size
        return fields, where_clause, order_clause, params, offset, limit, page_size, page_no

    def _on_query_finished(self, rows, total, page_no):
        """查询完成（主线程）：更新模型 + 状态栏。"""
        page_size = self.video_model.page_size
        offset = page_no * page_size
        # 状态列按库根挂载情况实时显示
        self.video_model.set_root_status(self.core.get_library_root_status())
        self.video_model.set_page(rows, total, page_no)
        # 封面墙同步同一份数据；视图可见时才懒加载缩略图
        self.cover_model.set_page(rows)
        if self.view_stack.currentIndex() == 1:
            self._load_cover_thumbnails()
        start = offset + 1 if total > 0 else 0
        end = min(offset + len(rows), total)
        self.video_count_label.setText(f"{total} 个视频")
        self.status_bar.showMessage(
            f"显示 {start}-{end} / 共 {total}（第 {page_no+1} 页）", 3000)
        max_page = max(1, (total - 1) // page_size + 1) if total > 0 else 1
        self.page_label.setText(f"{page_no + 1} / {max_page}")

    # ---- 视图切换（表格 / 封面墙）----
    def _switch_view(self, index):
        """0=表格 1=封面墙；切换时保持选中并按需加载缩略图。"""
        self.view_stack.setCurrentIndex(index)
        self.btn_view_table.setChecked(index == 0)
        self.btn_view_wall.setChecked(index == 1)
        if index == 1 and self.video_model.rowCount() > 0:
            self._load_cover_thumbnails()
            # 同步当前选中到封面墙
            if self._current_video_id is not None:
                self.cover_wall.select_video_by_id(self._current_video_id)

    def _load_cover_thumbnails(self):
        """后台批量加载当前页缩略图 → cover_model。"""
        ids = [self.video_model.video_id_at(r) for r in range(self.video_model.rowCount())]
        ids = [i for i in ids if i is not None]
        if not ids:
            return
        # 复用旧 worker 未结束时直接放弃（新页数据已变）
        self._thumb_worker = ThumbnailWorker(self.core, ids, self)
        self._track_worker(self._thumb_worker)
        self._thumb_worker.pixmaps_ready.connect(self.cover_model.set_pixmaps)
        self._thumb_worker.start()

    def _on_query_error(self, msg):
        self.status_bar.showMessage(f"❌ 查询失败: {msg}", 5000)
        self.video_count_label.setText("查询失败")

    def go_first_page(self):
        self._goto_page(0)

    def go_prev_page(self):
        self._goto_page(max(0, self.video_model.current_page_no - 1))

    def go_next_page(self):
        page_size = self.video_model.page_size
        max_page = max(0, (self.video_model.total_count - 1) // page_size)
        self._goto_page(min(max_page, self.video_model.current_page_no + 1))

    def go_last_page(self):
        page_size = self.video_model.page_size
        max_page = max(0, (self.video_model.total_count - 1) // page_size)
        self._goto_page(max_page)

    def _goto_page(self, page_no):
        if page_no != self.video_model.current_page_no:
            # 直接改 model 内部字段，load_videos 会读取
            self.video_model._current_page_no = page_no
            self.load_videos()

    def _apply_search_filters(self, conditions, params):
        """顶部搜索框 → 标题/文件名/标签/演员 综合搜索。

        性能关键：用 id IN (子查询) 而非直接 OR LIKE。
        原因：当和 is_nas_online 等条件 AND 时，直接 OR LIKE 会强制全表扫描；
        用 IN 子查询让 SQLite 先在子查询里用 LIKE 缩小范围（~0.05s），
        再对外层少量结果过滤，整体 0.06s（直接 AND 要 3s）。
        """
        text = self._search_text
        if not text:
            return
        kw = f"%{text}%"
        # 子查询：title/file_name/tags LIKE + javdb_code/javdb_title LIKE + 演员名 LIKE
        # 注意：番号/标题在 javdb_info 表，videos 表没有 javdb_code 列
        conditions.append(
            "v.id IN ("
            "SELECT id FROM videos WHERE title LIKE ? OR file_name LIKE ? OR tags LIKE ? "
            "UNION "
            "SELECT video_id FROM javdb_info WHERE javdb_code LIKE ? OR javdb_title LIKE ? "
            "UNION "
            "SELECT va.video_id FROM video_actors va JOIN actors a ON va.actor_id=a.id "
            "WHERE a.name LIKE ?"
            ")"
        )
        params.extend([kw, kw, kw, kw, kw, kw])

    def _apply_nav_filter(self, conditions, params):
        """侧栏导航 → 筛选条件。"""
        # 星级筛选（独立维度，可与导航叠加）
        if self._star_filter > 0:
            conditions.append("v.stars >= ?")
            params.append(self._star_filter)

        key = self._nav_filter
        if key == 'all':
            return
        if key == 'favorites':
            conditions.append("v.stars >= 4")           # 高星视为收藏
        elif key == 'recent':
            conditions.append("v.file_created_time >= datetime('now', 'localtime', '-30 days')")
        elif key == 'notag':
            conditions.append("(v.tags IS NULL OR v.tags = '' OR v.tags = '<无标签>')")
        elif key.startswith('folder:'):
            folder_path = key[len('folder:'):]
            if platform.system() == 'Windows':
                conditions.append("REPLACE(v.source_folder, CHAR(92), '/') LIKE REPLACE(?, CHAR(92), '/') || '%'")
                params.append(folder_path)
            else:
                conditions.append("v.source_folder LIKE ?")
                params.append(f"{folder_path}%")

    # ==================================================================
    # 列表交互
    # ==================================================================
    def on_video_selected(self, video_id):
        self._current_video_id = video_id
        if video_id is not None:
            self.load_detail(video_id)

    def load_detail(self, video_id):
        """填充下方详情面板（多列可编辑 metadata + 封面）。"""
        try:
            self.core.cursor.execute(
                "SELECT v.title, v.file_name, v.file_size, v.duration, v.resolution, "
                "v.file_created_time, v.file_path, v.source_folder, v.stars, v.tags, "
                "v.year, v.genre, v.description, "
                "j.javdb_code, j.javdb_title, j.score, j.release_date, j.studio, j.series, "
                "j.magnet_links "
                "FROM videos v LEFT JOIN javdb_info j ON v.id = j.video_id "
                "WHERE v.id = ?", (video_id,)
            )
            row = self.core.cursor.fetchone()
            if not row:
                return
            (title, file_name, fsize, dur, res, fctime, fpath, sfolder,
             stars, tags, vyear, vgenre, description,
             jcode, jtitle, jscore, jrelease, jstudio, jseries, magnet_links) = row

            # 演员
            self.core.cursor.execute(
                "SELECT a.name FROM video_actors va JOIN actors a ON va.actor_id=a.id "
                "WHERE va.video_id=?", (video_id,))
            actor_names = [r[0] for r in self.core.cursor.fetchall() if r[0]]

            # JAVDB 标签
            self.core.cursor.execute(
                "SELECT GROUP_CONCAT(jt.tag_name, ', ') FROM javdb_info j "
                "JOIN javdb_info_tags jit ON jit.javdb_info_id=j.id "
                "JOIN javdb_tags jt ON jit.tag_id=jt.id "
                "WHERE j.video_id=?", (video_id,))
            jt_row = self.core.cursor.fetchone()
            javdb_tags = jt_row[0] if jt_row and jt_row[0] else ""

            self._detail_raw = {
                "file_name": file_name, "file_size": fsize, "duration": dur,
                "resolution": res, "file_created_time": fctime,
                "file_path": fpath, "source_folder": sfolder,
            }

            # ---- 列 1：基础信息 ----
            self.detail_title_edit.setText(title or "")
            self._render_actor_links(actor_names)
            self.detail_tags_edit.setText(tags or "")
            self.detail_year_edit.setText("" if vyear in (None, "") else str(vyear))
            self.detail_genre_edit.setText(vgenre or "")
            self.detail_desc_edit.setPlainText(description or "")
            self.detail_path_edit.setText(fpath or "")
            self.detail_path_edit.setToolTip(fpath or "只读：可选择后复制")

            # ---- 列 2：JAVDB 信息 ----
            self.detail_code_edit.setText(jcode or "")
            self.detail_javdb_title_edit.setText(jtitle or "")
            self.detail_release_date_edit.setText(jrelease or "")
            self.detail_score_edit.setText(
                "" if jscore in (None, "") else str(jscore))
            self.detail_studio_edit.setText(jstudio or "")
            self.detail_series_edit.setText(jseries or "")
            self.detail_javdb_tags_edit.setText(javdb_tags or "")
            magnet_lines = self._parse_magnet_list(magnet_links)
            magnet_text = "\n".join(magnet_lines)
            self.detail_magnet_edit.blockSignals(True)
            self.detail_magnet_edit.setPlainText(magnet_text)
            self.detail_magnet_edit.blockSignals(False)
            self._update_magnet_copy_button()
            self.detail_javdb_tags_edit.setProperty("loaded_text", javdb_tags or "")
            self._detail_raw["javdb_tags_text"] = javdb_tags or ""
            self._detail_raw["magnet_text"] = magnet_text
            self._detail_raw["magnet_links_raw"] = magnet_links

            # JAVDB 列自适应：有数据才显示（国产非 JAV 视频收起整列）
            has_javdb = any([jcode, jtitle, jscore, jrelease, jstudio, jseries,
                             javdb_tags, magnet_lines])
            self.meta_col_javdb.setVisible(has_javdb)
            self.btn_toggle_javdb.setText("收起 JAVDB 信息" if has_javdb else "编辑 JAVDB 信息")
            self.btn_toggle_javdb.setProperty("expanded", bool(has_javdb))

            # ---- 列 3：文件信息 ----
            size_text = self._fmt_size(fsize)
            self.detail_file_size_edit.setText(size_text)
            self.detail_file_size_edit.setProperty("loaded_text", size_text)
            dur_text = self._fmt_duration(dur)
            self.detail_duration_edit.setText(dur_text)
            self.detail_duration_edit.setProperty("loaded_text", dur_text)
            self.detail_resolution_edit.setText(res or "")
            created_text = self._fmt_dt(fctime)
            self.detail_created_edit.setText(created_text)
            self.detail_created_edit.setProperty("loaded_text", created_text)

            # 星级 / 副标题
            self._current_stars = stars or 0
            self.detail_stars_label.setText(
                "★" * (stars or 0) + "☆" * (5 - (stars or 0))
            )
            sub_parts = []
            if jcode:
                sub_parts.append(jcode)
            if jrelease:
                sub_parts.append(f"{jrelease} 发行")
            self.detail_sub.setText(" · ".join(sub_parts) if sub_parts else file_name or "")

            # 光标归零：长文本从开头显示（避免 setText 后停在末尾导致只看到尾部）
            for le in (
                self.detail_title_edit, self.detail_tags_edit, self.detail_year_edit,
                self.detail_genre_edit, self.detail_path_edit, self.detail_code_edit,
                self.detail_javdb_title_edit, self.detail_javdb_tags_edit,
                self.detail_score_edit, self.detail_release_date_edit,
                self.detail_studio_edit, self.detail_series_edit,
                self.detail_file_size_edit, self.detail_duration_edit,
                self.detail_resolution_edit, self.detail_created_edit,
            ):
                le.setCursorPosition(0)
            self.detail_desc_edit.moveCursor(self.detail_desc_edit.textCursor().MoveOperation.Start)
            self.detail_magnet_edit.moveCursor(self.detail_magnet_edit.textCursor().MoveOperation.Start)

            self._load_cover(video_id)
        except Exception as e:
            print(f"加载详情失败: {e}")

    def _toggle_javdb_column(self):
        """手动显示/收起 JAVDB 字段列（国产视频也可补填 JAVDB 信息）。"""
        show = not self.meta_col_javdb.isVisible()
        self.meta_col_javdb.setVisible(show)
        self.btn_toggle_javdb.setText("收起 JAVDB 信息" if show else "编辑 JAVDB 信息")

    def _render_actor_links(self, actor_names):
        """渲染演员可点击链接（点击进演员详情；演员不可编辑）。"""
        self._clear_layout(self.actor_links_layout)
        if not actor_names:
            none_lbl = QLabel("—")
            none_lbl.setObjectName("detailValue")
            self.actor_links_layout.addWidget(none_lbl)
            self.actor_links_layout.addStretch()
            return
        shown = actor_names[:5]
        for i, name in enumerate(shown):
            link = ClickableLabel(name)
            link.setObjectName("actorLink")
            link.setStyleSheet(
                f"color: {color_hex('accent')}; background: transparent; text-decoration: underline;"
            )
            link.setCursor(Qt.PointingHandCursor)
            link.setToolTip("点击查看演员详情")
            link.clicked.connect(lambda n=name: self._open_actor_detail(n))
            self.actor_links_layout.addWidget(link)
            if i < len(shown) - 1:
                sep = QLabel("·")
                sep.setObjectName("detailHint")
                self.actor_links_layout.addWidget(sep)
        if len(actor_names) > 5:
            more = QLabel(f"等 {len(actor_names)} 人")
            more.setObjectName("detailHint")
            self.actor_links_layout.addWidget(more)
        self.actor_links_layout.addStretch()

    def _open_actor_detail(self, actor_name):
        """从详情面板演员链接打开演员详情窗口。"""
        try:
            from pyside_v2.dialogs import ActorDetailWindow
            ActorDetailWindow(self, actor_name=actor_name, parent=self).exec()
        except Exception as e:
            self.status_bar.showMessage(f"打开演员详情失败: {e}", 3000)

    @staticmethod
    def _parse_magnet_list(raw):
        """把 magnet_links 原始值（JSON 数组 / 换行文本）解析为列表。"""
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if x and str(x).strip()]
            if parsed:
                return [str(parsed).strip()]
            return []
        except (json.JSONDecodeError, TypeError, ValueError):
            return [ln.strip() for ln in str(raw).splitlines() if ln.strip()]

    def _update_magnet_copy_button(self):
        lines = [ln.strip() for ln in
                 self.detail_magnet_edit.toPlainText().splitlines() if ln.strip()]
        if lines:
            self.btn_copy_magnets.setEnabled(True)
            self.btn_copy_magnets.setText(f"复制全部 ({len(lines)})")
        else:
            self.btn_copy_magnets.setEnabled(False)
            self.btn_copy_magnets.setText("复制全部")

    def _copy_magnets_from_editor(self):
        lines = [ln.strip() for ln in
                 self.detail_magnet_edit.toPlainText().splitlines() if ln.strip()]
        if lines:
            self._copy_magnet_all(lines)

    def _copy_magnet_all(self, links):
        QApplication.clipboard().setText("\n".join(links))
        self.status_bar.showMessage(f"已复制 {len(links)} 条磁力链接", 2000)

    def _copy_text(self, text):
        QApplication.clipboard().setText(text)
        self.status_bar.showMessage("已复制", 1500)

    def _load_cover(self, video_id):
        """加载封面缩略图（thumbnail_data BLOB 或 JAVDB 封面）。"""
        try:
            from PySide6.QtGui import QPixmap
            data = self.core.get_thumbnail(video_id)
            if data:
                pix = QPixmap()
                pix.loadFromData(data)
                if not pix.isNull():
                    self.cover_label.setPixmap(
                        pix.scaled(self.cover_label.size(), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
                    )
                    self.cover_label.setText("")
                    return
            # JAVDB 封面兜底
            self.core.cursor.execute("SELECT cover_image_data FROM javdb_info WHERE video_id=?", (video_id,))
            row = self.core.cursor.fetchone()
            if row and row[0]:
                pix = QPixmap()
                pix.loadFromData(row[0])
                if not pix.isNull():
                    self.cover_label.setPixmap(
                        pix.scaled(self.cover_label.size(), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
                    )
                    self.cover_label.setText("")
                    return
            self.cover_label.setText("无封面")
            self.cover_label.setPixmap(QPixmap())
        except Exception as e:
            self.cover_label.setText("无封面")

    # ---- 详情面板操作按钮 ----
    def _copy_current_path(self):
        """复制当前视频的文件路径（路径字段只读）。"""
        path = self.detail_path_edit.text().strip()
        if path:
            QApplication.clipboard().setText(path)
            self.status_bar.showMessage("文件路径已复制", 2000)

    def _save_video_info(self):
        """保存详情面板的全部可编辑字段（基础信息 / 文件信息 / JAVDB / 标签 / 磁力）。"""
        if self._current_video_id is None:
            return
        vid = self._current_video_id
        raw = getattr(self, "_detail_raw", {}) or {}
        try:
            title = self.detail_title_edit.text().strip()
            tags = self.detail_tags_edit.text().strip()
            desc = self.detail_desc_edit.toPlainText().strip()
            genre = self.detail_genre_edit.text().strip()
            year_text = self.detail_year_edit.text().strip()
            if year_text:
                if not year_text.isdigit():
                    raise ValueError("年份必须是数字")
                year = int(year_text)
            else:
                year = None

            # 文件信息：未编辑则保留原值（避免格式化精度损失/格式改写）
            size_text = self.detail_file_size_edit.text().strip()
            if size_text == self.detail_file_size_edit.property("loaded_text"):
                file_size = raw.get("file_size")
            elif not size_text or size_text in ("—", "-"):
                file_size = None
            else:
                file_size = self._parse_size_text(size_text)

            dur_text = self.detail_duration_edit.text().strip()
            if dur_text == self.detail_duration_edit.property("loaded_text"):
                duration = raw.get("duration")
            elif not dur_text or dur_text in ("—", "-"):
                duration = None
            else:
                duration = self._parse_duration_text(dur_text)

            resolution = self.detail_resolution_edit.text().strip() or None
            created_text = self.detail_created_edit.text().strip()
            if created_text == self.detail_created_edit.property("loaded_text"):
                fctime = raw.get("file_created_time")
            else:
                fctime = None if (not created_text or created_text == "—") else created_text

            # 注意：路径 / 文件名 / 来源文件夹 / 演员 均不在本表单编辑范围内
            self.core.cursor.execute(
                "UPDATE videos SET title=?, tags=?, description=?, genre=?, year=?, "
                "file_size=?, duration=?, resolution=?, file_created_time=?, stars=?, "
                "updated_at=datetime('now', 'localtime') WHERE id=?",
                (title, tags, desc, genre or None, year, file_size, duration,
                 resolution, fctime, self._current_stars or 0, vid))

            self._save_detail_javdb(vid)

            self.core.conn.commit()
            self.status_bar.showMessage("已保存", 2500)
            self.load_videos()
            self.load_detail(vid)
        except Exception as e:
            try:
                self.core.conn.rollback()
            except Exception:
                pass
            self.show_error("保存失败", str(e))

    @staticmethod
    def _parse_size_text(text):
        """解析 "12.5 MB" 这类大小文本为字节数。"""
        import re
        s = (text or "").strip().replace(",", "")
        m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*([KMGTPE]?i?B?)?", s, re.I)
        if not m:
            raise ValueError("文件大小格式无效（示例：12.5 MB）")
        val = float(m.group(1))
        unit = (m.group(2) or "B").upper().replace("IB", "B")
        mult = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3,
                "TB": 1024 ** 4, "PB": 1024 ** 5}
        if unit not in mult:
            raise ValueError("文件大小单位无效（支持 B/KB/MB/GB/TB）")
        return int(val * mult[unit])

    @staticmethod
    def _parse_duration_text(text):
        """解析时长文本（HH:MM:SS / MM:SS / 秒数）为秒。"""
        import re
        s = (text or "").strip()
        if ":" in s:
            parts = s.split(":")
            try:
                nums = [int(float(p)) for p in parts]
            except ValueError:
                raise ValueError("时长格式无效（示例：00:12:30 或 750）")
            if len(nums) == 2:
                return nums[0] * 60 + nums[1]
            if len(nums) == 3:
                return nums[0] * 3600 + nums[1] * 60 + nums[2]
            raise ValueError("时长格式无效（示例：00:12:30 或 750）")
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", s):
            raise ValueError("时长格式无效（示例：00:12:30 或 750）")
        return int(float(s))

    @staticmethod
    def _split_name_list(text):
        """按中英文逗号/顿号/分号拆分名称列表并去重。"""
        import re
        names = []
        seen = set()
        for n in re.split(r"[,，、;；]", text or ""):
            n = n.strip()
            if n and n not in seen:
                seen.add(n)
                names.append(n)
        return names

    def _save_detail_javdb(self, video_id):
        """同步 JAVDB 字段、JAVDB 标签与磁力链接。"""
        cur = self.core.cursor
        code = self.detail_code_edit.text().strip()
        jtitle = self.detail_javdb_title_edit.text().strip()
        release = self.detail_release_date_edit.text().strip()
        score_text = self.detail_score_edit.text().strip()
        studio = self.detail_studio_edit.text().strip()
        series = self.detail_series_edit.text().strip()
        tags_text = self.detail_javdb_tags_edit.text().strip()
        magnet_text_in = self.detail_magnet_edit.toPlainText()
        magnets = [ln.strip() for ln in magnet_text_in.splitlines() if ln.strip()]

        score = None
        if score_text:
            try:
                score = float(score_text)
            except ValueError:
                raise ValueError("JAVDB 评分必须是数字（如 4.5）")
        # 未编辑时保留原始存储（避免 20 条磁链/含逗号标签被重写改写）
        raw = getattr(self, "_detail_raw", {}) or {}
        if magnet_text_in.strip() == (raw.get("magnet_text") or "").strip():
            magnet_json = raw.get("magnet_links_raw")
        else:
            magnet_json = json.dumps(magnets, ensure_ascii=False) if magnets else None

        cur.execute("SELECT id FROM javdb_info WHERE video_id=?", (video_id,))
        row = cur.fetchone()
        has_any = any([code, jtitle, release, score_text, studio, series,
                       tags_text, magnets])
        if row:
            info_id = row[0]
            cur.execute(
                "UPDATE javdb_info SET javdb_code=?, javdb_title=?, release_date=?, "
                "score=?, studio=?, series=?, magnet_links=?, "
                "updated_at=datetime('now', 'localtime') WHERE video_id=?",
                (code, jtitle, release, score, studio, series, magnet_json, video_id))
        elif has_any:
            cur.execute(
                "INSERT INTO javdb_info (video_id, javdb_code, javdb_title, "
                "release_date, score, studio, series, magnet_links) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (video_id, code, jtitle, release, score, studio, series,
                 magnet_json))
            info_id = cur.lastrowid
        else:
            return

        # 同步 JAVDB 标签关系（未编辑时跳过，避免含逗号的原始标签名被拆分）
        if tags_text == (self.detail_javdb_tags_edit.property("loaded_text") or ""):
            return
        tag_names = self._split_name_list(tags_text)
        cur.execute(
            "SELECT tag_id FROM javdb_info_tags WHERE javdb_info_id=?", (info_id,))
        old_tag_ids = {r[0] for r in cur.fetchall()}
        new_tag_ids = []
        for tname in tag_names:
            cur.execute("SELECT id FROM javdb_tags WHERE tag_name=?", (tname,))
            r = cur.fetchone()
            if r:
                tid = r[0]
            else:
                cur.execute("INSERT INTO javdb_tags (tag_name) VALUES (?)", (tname,))
                tid = cur.lastrowid
            new_tag_ids.append(tid)
        for old in old_tag_ids - set(new_tag_ids):
            cur.execute(
                "DELETE FROM javdb_info_tags WHERE javdb_info_id=? AND tag_id=?",
                (info_id, old))
        for tid in new_tag_ids:
            if tid not in old_tag_ids:
                cur.execute(
                    "INSERT INTO javdb_info_tags (javdb_info_id, tag_id) VALUES (?, ?)",
                    (info_id, tid))

    def _show_star_dialog(self):
        """弹出星级设置对话框。"""
        if self._current_video_id is None:
            return
        from PySide6.QtWidgets import QDialog, QVBoxLayout, QHBoxLayout, QRadioButton, QButtonGroup, QDialogButtonBox
        dlg = QDialog(self)
        dlg.setWindowTitle("设置星级")
        dlg.setFixedSize(320, 130)
        lay = QVBoxLayout(dlg)
        row = QHBoxLayout()
        grp = QButtonGroup(dlg)
        for i in range(6):
            text = "清除" if i == 0 else f"{'★'*i} {i}星"
            rb = QRadioButton(text)
            grp.addButton(rb, i)
            row.addWidget(rb)
        cur = getattr(self, '_current_stars', 0) or 0
        btns = grp.buttons()
        if cur < len(btns):
            btns[cur].setChecked(True)
        lay.addLayout(row)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        lay.addWidget(bb)
        if dlg.exec() == QDialog.Accepted:
            r = grp.checkedId()
            if r >= 0:
                self._set_stars([self._current_video_id], r)

    def _detail_star_clicked(self, event=None):
        """点击详情星级标签：根据点击位置算星级。"""
        if self._current_video_id is None:
            return
        lbl = self.detail_stars_label
        char_w = lbl.fontMetrics().horizontalAdvance('★')
        if char_w <= 0:
            return
        pos = None
        if event is not None and hasattr(event, "position"):
            pos = event.position()
        if pos is None:
            pos = getattr(lbl, "_last_click_pos", None)
        if pos is None:
            return
        star = int(pos.x() / char_w) + 1
        star = max(0, min(5, star))
        # 再点同一星降一级（0=清除）
        if star == getattr(self, '_current_stars', 0):
            star = star - 1 if star > 0 else 0
        self._set_stars([self._current_video_id], star)

    def _add_tag_to_video(self):
        """添加标签：弹出输入框，追加到标签字段。"""
        if self._current_video_id is None:
            return
        from PySide6.QtWidgets import QInputDialog
        text, ok = QInputDialog.getText(self, "添加标签", "输入标签（多个用逗号分隔）：")
        if ok and text.strip():
            current = self.detail_tags_edit.text().strip()
            new_tags = (current + ", " if current else "") + text.strip()
            self.detail_tags_edit.setText(new_tags)
            self.status_bar.showMessage("已添加，点「保存」生效", 3000)

    def _fetch_javdb_info(self):
        """抓取当前视频的 JAVDB 信息并入库（对接 utils.jav）。"""
        if self._current_video_id is not None:
            self._fetch_javdb_for_videos([self._current_video_id])

    def _fetch_javdb_for_videos(self, video_ids):
        """批量抓取 JAVDB 信息并入库（单选/多选通用）。

        对接 utils.jav.search_movie_info / save_movie_info_to_db。
        成功后刷新主列表 + 当前详情。
        """
        if not video_ids:
            return
        from utils import jav as utils_jav
        n = len(video_ids)
        ok_count = 0
        fail_count = 0
        for i, vid in enumerate(video_ids):
            try:
                self.core.cursor.execute("SELECT file_name FROM videos WHERE id=?", (vid,))
                r = self.core.cursor.fetchone()
                if not r or not r[0]:
                    fail_count += 1
                    continue
                code = utils_jav.extract_code(r[0])
                if not code:
                    self.status_bar.showMessage(
                        f"[{i+1}/{n}] 无法提取番号: {r[0]}", 3000
                    )
                    fail_count += 1
                    continue
                self.status_bar.showMessage(
                    f"[{i+1}/{n}] 获取 JAVDB: {code}…", 3000
                )
                QApplication.processEvents()
                info = utils_jav.search_movie_info(code)
                if not info:
                    fail_count += 1
                    continue
                if utils_jav.save_movie_info_to_db(self.core.conn, vid, info):
                    ok_count += 1
                else:
                    fail_count += 1
            except Exception as e:
                fail_count += 1
                self.status_bar.showMessage(f"获取 JAVDB 失败 {vid}: {e}", 3000)
        self.status_bar.showMessage(
            f"JAVDB 更新完成：成功 {ok_count}，失败 {fail_count}", 5000
        )
        # 刷新主列表 + 当前详情
        self.load_videos()
        if self._current_video_id in video_ids:
            self.load_detail(self._current_video_id)

    @staticmethod
    def _fmt_size(size):
        return format_file_size(size)

    @staticmethod
    def _fmt_duration(sec):
        # JAVDB 导入的时长是 "122 分鍾" 文本，统一走 formatters 归一
        return format_duration(sec)

    @staticmethod
    def _fmt_dt(dt):
        return format_datetime(dt)

    def on_video_double_clicked(self, video_id):
        if video_id is not None:
            self._play_video(video_id)

    def on_header_clicked(self, col_key):
        """表头点击切换排序。"""
        if self.core.sort_column_name == col_key:
            self.core.sort_reverse = not self.core.sort_reverse
        else:
            self.core.sort_column_name = col_key
            self.core.sort_reverse = False
        self._sync_sort_indicator()
        self.load_videos()

    def _sync_sort_indicator(self):
        """表头显示当前排序方向箭头。"""
        col_key = getattr(self.core, 'sort_column_name', None)
        header = self.video_table.horizontalHeader()
        if not col_key:
            header.setSortIndicator(-1, Qt.AscendingOrder)
            return
        keys = self.video_model.column_keys
        if col_key in keys:
            order = Qt.DescendingOrder if self.core.sort_reverse else Qt.AscendingOrder
            header.setSortIndicator(keys.index(col_key), order)

    def _on_star_clicked_in_list(self, video_id, star):
        """列表内点击星级列直接打分（对齐 Tk on_star_click）。"""
        # 再点同一星 = 降一级（0=清除）
        try:
            self.core.cursor.execute("SELECT stars FROM videos WHERE id=?", (video_id,))
            r = self.core.cursor.fetchone()
            cur = (r[0] if r and r[0] else 0)
        except Exception:
            cur = 0
        new_star = star - 1 if star == cur else star
        self._set_stars([video_id], new_star)

    # 暴露给右键菜单（Phase 6）的信号占位
    context_menu_requested = Signal(object)

    # ==================================================================
    # adapter 契约方法
    # ==================================================================
    def show_error(self, title, message):
        QMessageBox.critical(self, title, str(message))

    def refresh_data(self):
        self.load_videos()

    def clear_filters(self):
        self.is_filtering = False
        self._search_text = ""
        self._nav_filter = 'all'
        self._star_filter = 0
        self.core.sort_column_name = None
        self.core.sort_reverse = False
        self.video_model._current_page_no = 0
        # 清空搜索框 + 重置侧栏选中 + 星级筛选
        self.search_input.clear()
        self.star_filter_combo.setCurrentIndex(0)
        self.sidebar.select_all()
        self.load_videos()

    def on_reset_gui_layout(self):
        """重置列布局（修复 v1 setup_table_columns 未定义 bug，改用 QHeaderView 原生）。"""
        # 重置为默认列宽
        for i, key in enumerate(self.video_model.column_keys):
            w = self.core.default_columns.get(key, {}).get('width', 100)
            self.video_table.setColumnWidth(i, w)
        self.status_bar.showMessage("界面布局已重置", 3000)

    def setup_function_integration(self):
        integration = setup_full_integration(self)
        import media_library
        original_class = media_library.MediaLibrary
        public_methods = [
            m for m in dir(original_class)
            if not m.startswith('_') and callable(getattr(original_class, m, None))
        ]
        bound = sum(1 for m in public_methods if hasattr(self, m) and callable(getattr(self, m)))
        return bound

    # ==================================================================
    # 菜单动作处理器（大部分走桥接，Phase 4/5/6 补充完整）
    # ==================================================================
    def _bridged(self, method_name, *args, **kwargs):
        """调用桥接来的后端方法。"""
        m = getattr(self, method_name, None)
        if m and callable(m):
            return m(*args, **kwargs)
        self.status_bar.showMessage(f"⚠️ {method_name} 暂未实现（见 Phase 4/5/6）", 4000)

    # 文件菜单
    def on_scan_media(self):
        """扫描媒体文件（原生，调 batch_tasks.scan_media）。"""
        from pyside_v2.actions import batch_tasks
        batch_tasks.scan_media(self)

    def on_comprehensive_media_update(self):
        """智能媒体库更新（原生）。"""
        from pyside_v2.actions import batch_tasks
        batch_tasks.comprehensive_update(self)

    def on_import_nfo(self):
        """导入 NFO 文件（原生）。"""
        from PySide6.QtWidgets import QFileDialog, QMessageBox
        from PySide6.QtCore import Qt
        nfo_paths, _ = QFileDialog.getOpenFileNames(
            self, "选择 NFO 文件", "", "NFO 文件 (*.nfo);;所有文件 (*)"
        )
        if not nfo_paths:
            return
        ok = 0
        for nfo in nfo_paths:
            # 找同目录的视频
            base = os.path.splitext(nfo)[0]
            self.core.cursor.execute(
                "SELECT id FROM videos WHERE file_path LIKE ?", (base + '%',)
            )
            row = self.core.cursor.fetchone()
            vid = row[0] if row else None
            success, msg = self.core.import_nfo_file(nfo, video_id=vid)
            if success:
                ok += 1
        QMessageBox.information(self, "导入完成", f"成功导入 {ok}/{len(nfo_paths)} 个 NFO 文件")
        self.load_videos()

    def on_import_videos(self):
        """打开导入视频文件对话框（原生 PySide6）。"""
        from pyside_v2.dialogs import ImportVideosDialog
        dlg = ImportVideosDialog(self)
        dlg.exec()

    def on_batch_import_nfo_for_no_actors(self):
        """批量导入 NFO（为无演员的视频）（原生）。"""
        from pyside_v2.actions import batch_tasks
        batch_tasks.batch_import_nfo(self)

    def on_batch_import_javdb_for_no_title(self):
        """批量导入 JAVDB（为无标题的视频）（原生）。"""
        from pyside_v2.actions import batch_tasks
        batch_tasks.batch_import_javdb(self)

    def on_remove_duplicates(self):
        """去重复（原生：按 MD5/文件哈希分组，保留每组一个，其余移入回收站并删记录）。"""
        from PySide6.QtWidgets import QMessageBox
        reply = QMessageBox.question(
            self, "确认", "确定要查找并删除重复视频吗？\n（基于 MD5，保留每组一个，其余重复文件移至回收站并删除库记录）",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if reply != QMessageBox.Yes:
            return
        from pyside_v2.actions import batch_tasks
        batch_tasks.remove_duplicates(self)

    # 工具菜单
    def on_manage_tags(self):
        from pyside_v2.dialogs.tag_manager import TagManagerDialog
        TagManagerDialog(self).exec()
    def on_manage_folders(self):
        from pyside_v2.dialogs.folder_manager import FolderManagerDialog
        FolderManagerDialog(self).exec()

    def on_sync_stars_to_filename(self):
        """同步打分到文件名（原生）。"""
        from pyside_v2.actions import batch_tasks
        batch_tasks.sync_stars_to_filename(self)

    def on_batch_calculate_md5(self):
        """批量计算 MD5（原生）。"""
        from pyside_v2.actions import batch_tasks
        batch_tasks.batch_calculate_md5(self)

    def on_smart_remove_duplicates(self):
        """智能去重（原生）。"""
        from pyside_v2.actions import batch_tasks
        batch_tasks.smart_remove_duplicates(self)

    def on_file_move_manager(self):
        """文件移动管理（暂用提示，可通过右键菜单移动文件）。"""
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.information(self, "文件移动管理",
            "可通过以下方式移动文件：\n"
            "• 右键视频 → 移动到…（单个）\n"
            "• 多选视频 → 右键 → 批量移动到…\n"
            "• 工具菜单 → 文件夹管理")

    def on_clean_actor_data(self):
        """清理演员信息（原生）。"""
        from PySide6.QtWidgets import QMessageBox
        reply = QMessageBox.question(
            self, "确认", "确定要清理无效的演员信息吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if reply != QMessageBox.Yes:
            return
        from pyside_v2.actions import batch_tasks
        batch_tasks.clean_actor_data(self)

    def on_reimport_metadata(self):
        """重新导入元数据（原生 TaskRunnerDialog，复用 AdvancedToolsManager）。"""
        from pyside_v2.actions import batch_tasks
        batch_tasks.reimport_incomplete_metadata(self)

    def on_batch_generate_thumbnails(self):
        """批量生成封面（原生）。"""
        from pyside_v2.actions import batch_tasks
        batch_tasks.batch_generate_thumbnails(self)

    def on_batch_auto_tag_all(self):
        """批量自动更新所有标签（原生 TaskRunnerDialog）。"""
        from pyside_v2.actions import batch_tasks
        batch_tasks.batch_auto_tag(self, no_tags_only=False)

    def on_batch_auto_tag_no_tags(self):
        """批量标注没有标签的文件（原生 TaskRunnerDialog）。"""
        from pyside_v2.actions import batch_tasks
        batch_tasks.batch_auto_tag(self, no_tags_only=True)

    def on_batch_clean_filenames(self):
        """批量清理文件名（原生 TaskRunnerDialog，当前筛选条件）。"""
        from pyside_v2.actions import batch_tasks
        batch_tasks.batch_clean_filenames(self)

    def on_fix_javdb_error_titles(self):
        """修正 JAVDB 错误信息（原生）。"""
        from pyside_v2.actions import batch_tasks
        batch_tasks.fix_javdb_error_titles(self)

    def on_quick_smart_media_update(self):
        """快速智能媒体库更新（原生对话框）。"""
        from pyside_v2.dialogs import SmartUpdateDialog
        SmartUpdateDialog(self).exec()
    def open_jav_info_dialog(self):
        from pyside_v2.dialogs.jav_info_dialog import JavInfoDialog
        JavInfoDialog(self).exec()

    def _bridged_confirm(self, method_name, title, prompt):
        """带确认框的桥接调用。"""
        reply = QMessageBox.question(self, title, prompt, QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if reply == QMessageBox.Yes:
            self._bridged(method_name)

    def _bridged_bg(self, method_name, label):
        """桥接调用耗时操作：状态栏提示 + 调用后刷新。
        同步执行（会短暂阻塞 UI），但后端方法本身多为多线程或快操作。
        完整异步化在 Phase 4 异步任务系统统一处理。
        """
        m = getattr(self, method_name, None)
        if not (m and callable(m)):
            self.status_bar.showMessage(f"⚠️ {method_name} 不可用", 4000)
            return
        self.status_bar.showMessage(f"⏳ {label} 执行中…")
        QApplication.processEvents()
        try:
            result = m()
            self.status_bar.showMessage(f"✅ {label} 完成", 4000)
            self.refresh_data()
        except Exception as e:
            self.show_error(label + "失败", str(e))

    # 帮助
    def show_about(self):
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.about(self, "关于",
            "视频媒体库管理器 v2 (PySide6)\n\n"
            "性冷淡风 / Normcore 界面\n"
            "复用 media_library.py 全部后端能力\n\n"
            "Phase 0-2 已完成：脚手架 + 主题 + 高性能列表")

    def show_shortcuts(self):
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.information(self, "快捷键",
            "Ctrl+R  刷新\n"
            "Ctrl+F  聚焦搜索\n"
            "Ctrl+0..5  设置星级\n"
            "Space   播放\n"
            "Enter   生成封面")

    # ==================================================================
    # 播放（跨平台，移植自 v1）
    # ==================================================================
    def _play_video(self, video_id):
        try:
            file_path = self.core.get_video_path(video_id)
            if not file_path:
                return
            if not os.path.exists(file_path):
                self.status_bar.showMessage(f"文件不存在: {file_path}", 4000)
                return
            # 设置里配置了播放器则优先使用
            player = self.core_settings.get("player_path") if hasattr(self, "core_settings") else ""
            if player:
                import subprocess
                subprocess.Popen([player, file_path])
                return
            if platform.system() == 'Darwin':
                import subprocess
                subprocess.Popen(['open', file_path])
            elif platform.system() == 'Windows':
                os.startfile(file_path)
            else:
                import subprocess
                subprocess.Popen(['xdg-open', file_path])
        except Exception as e:
            self.show_error("播放失败", str(e))

    # ==================================================================
    # 日志
    # ==================================================================
    def append_log(self, message: str):
        self.status_bar.showMessage(message, 5000)
