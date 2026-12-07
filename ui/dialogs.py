"""弹窗层（Qt）：登录选号 / 账号管理 / 数据库 / 凭证。

2026-10-26 P3 从 `welove520.py` 搬出。四个弹窗都是「读一份状态 → 用户改 → 落盘」，
业务逻辑本身在 `accounts` / `credentials` / `lover_db` 里，这里只负责摆控件与提示。
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont, QIntValidator
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QFileDialog, QFormLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMessageBox, QPlainTextEdit, QPushButton, QSpinBox, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

import accounts as accounts_mod
import appenv
import credentials as credentials_mod
import lover_db as db_mod
import account_probe as probe_mod
import paths
from appenv import db_store, spawn_account_window

class LoginDialog(QDialog):
    """启动选号登录：**先选账号再进看板**，倒计时到了自动登录（默认 15 秒）。

    为什么单独一个弹窗而不是复用 AccountDialog：AccountDialog 是**管理**窗口
    （建号/探测/多开/移出），操作重、信息密；登录窗口只需要回答「这次用哪个号」，
    而且要能在 15 秒内什么都不点就走完，所以只留一张账号表 + 一个倒计时。

    语义约定（与「切换账号会重启看板」的既有约定一致）：
    * 选中的号 == 本进程的号 → 直接 accept，正常进入；
    * 选中的号是**别的号** → `set_active` 落盘后由调用方**重启进程**
      （`paths.ACTIVE_ACCOUNT` 等 20 多处路径在 import 时就按旧号算死了，
      靠重启换干净；此时本进程什么数据都还没加载，重启零成本）。
    * reject（点「退出」或关窗口）→ 调用方直接退出程序（不登录就不进看板）。

    「15 秒内自动登录」记忆在 `config/accounts.json` 顶层的 `login` 键
    （`accounts_mod.set_login_pref`）—— 弹窗出现时还没确定用哪个号，
    所以它必须是全机的选择，不能放进按账号的 ui_prefs。
    """

    AUTO_SECONDS = 15

    def __init__(self, parent=None):
        super().__init__(parent)
        self.chosen = ""          # accept 时选中的账号 id（空 = 没选）
        self.need_restart = False # 选的号 != 本进程的号 → 调用方要重启进程
        self.setWindowTitle("选择账号登录")
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        intro = QLabel("选择这次要登录的账号（一个账号 = 一套独立数据库）：\n"
                       "倒计时结束会用**当前选中**的账号自动登录；点「登录」立即进入。")
        intro.setWordWrap(True)
        intro.setStyleSheet("color:#666;")
        layout.addWidget(intro)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["账号 ID", "昵称 / 等级", "最后同步"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.doubleClicked.connect(lambda *_: self.on_login())
        self.table.itemSelectionChanged.connect(self.on_selection_changed)
        layout.addWidget(self.table, 1)

        auto_row = QHBoxLayout()
        self.chk_auto = QCheckBox(f"{self.AUTO_SECONDS} 秒内自动登录")
        self.chk_auto.setChecked(bool(accounts_mod.login_pref("auto_login", True)))
        self.chk_auto.setToolTip(
            "开（默认）：15 秒倒计时走完就用当前选中的账号自动登录，不用天天手点。\n"
            "换号/想多看一眼：点一下别的行（倒计时重新数 15 秒）或直接把勾去掉。\n"
            "这个选择记在本机（所有账号共用），不是按账号记的。")
        self.chk_auto.toggled.connect(self.on_auto_toggled)
        auto_row.addWidget(self.chk_auto)
        auto_row.addStretch(1)
        layout.addLayout(auto_row)

        self.lbl_countdown = QLabel("")
        self.lbl_countdown.setStyleSheet("color:#185FA5;font-weight:bold;")
        layout.addWidget(self.lbl_countdown)

        buttons = QDialogButtonBox()
        self.btn_manage = buttons.addButton("管理账号…", QDialogButtonBox.ActionRole)
        self.btn_quit = buttons.addButton("退出", QDialogButtonBox.DestructiveRole)
        self.btn_login = buttons.addButton("登录", QDialogButtonBox.AcceptRole)
        buttons.accepted.connect(self.on_login)
        buttons.rejected.connect(self.reject)
        self.btn_manage.clicked.connect(self.on_manage)
        layout.addWidget(buttons)

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self.on_tick)
        self.remaining = self.AUTO_SECONDS
        self.reload()
        if self.chk_auto.isChecked():
            self._timer.start()
        self._update_countdown_label()

    # ---- 列表 ----
    def reload(self) -> None:
        """按账号表重画（「管理账号…」里建了新号后也走这里）。"""
        records = accounts_mod.accounts()
        current = accounts_mod.resolve_active_id()
        self.table.setRowCount(0)
        for aid, record in records.items():
            row = self.table.rowCount()
            self.table.insertRow(row)
            name = record.get("name") or "未命名"
            level = record.get("level")
            self.table.setItem(row, 0, QTableWidgetItem(aid))
            self.table.setItem(row, 1, QTableWidgetItem(
                f"{name}  Lv{level}" if level else name))
            self.table.setItem(row, 2, QTableWidgetItem(
                str(record.get("last_sync_at") or record.get("last_probe_at") or "—")))
            if aid == current:
                self.table.selectRow(row)     # 默认选中本进程的号（倒计时登录它）
        if not self.table.selectedItems():
            self.table.selectRow(0)

    def selected_id(self) -> str:
        row = self.table.currentRow()
        if row < 0:
            return ""
        item = self.table.item(row, 0)
        return item.text() if item else ""

    # ---- 倒计时 ----
    def on_selection_changed(self) -> None:
        """换了选中行：倒计时从头数（自动登录**当前选中**的号，不能数到一半换人）。"""
        self.remaining = self.AUTO_SECONDS
        self._update_countdown_label()

    def on_auto_toggled(self, checked: bool) -> None:
        accounts_mod.set_login_pref(auto_login=bool(checked))
        if checked:
            self.remaining = self.AUTO_SECONDS
            self._timer.start()
        else:
            self._timer.stop()
        self._update_countdown_label()

    def on_tick(self) -> None:
        self.remaining -= 1
        if self.remaining <= 0:
            self._timer.stop()
            self.on_login()
            return
        self._update_countdown_label()

    def _update_countdown_label(self) -> None:
        if not self.chk_auto.isChecked():
            self.lbl_countdown.setText("倒计时：关（点「登录」进入）")
            return
        record = accounts_mod.get(self.selected_id()) or {}
        who = record.get("name") or self.selected_id() or "—"
        self.lbl_countdown.setText(f"{self.remaining} 秒后自动登录：{who}"
                                   f"（点别的行重新数 15 秒；点「登录」立即进入）")

    # ---- 动作 ----
    def on_login(self) -> None:
        aid = self.selected_id()
        if not aid or not accounts_mod.get(aid):
            QMessageBox.information(self, "登录", "先选一个账号。")
            return
        self.chosen = aid
        if aid == accounts_mod.resolve_active_id():
            self.accept()                 # 就是本进程的号 → 正常进入
            return
        accounts_mod.set_active(aid)
        self.need_restart = True          # 换了号 → 调用方重启进程（干净换库）
        self.accept()

    def on_manage(self) -> None:
        """临时借用管理窗口：粘 token 建新号 / 移出列表，回来刷新选号表。"""
        dialog = AccountDialog(self)
        dialog.exec()
        self.reload()


class AccountDialog(QDialog):
    """账号管理：**一个账号 = 一个 id = 一套独立数据库**。

    这里的「切换」会**重启看板**。业务模块的路径（`paths.DB_PATH`、
    `OUT_DIR = paths.RESPONSES_DIR` 等）在 import 那一刻就按当时的 active 账号算死了，
    重启是最干净、也最不容易出错的做法 —— 比「悄悄换掉一半路径、另一半还指着旧库」安全。

    账号 id 取自 **token 前缀**（`<male_id>-<随机串>`），所以**粘一个 token 就知道是谁**，
    不会出现「先拉数据、再猜该往哪个库写」这种串号窗口。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.switched = False
        self.setWindowTitle("账号")
        self.resize(860, 500)
        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        intro = QLabel(
            "一个账号 = 一个 id（token 前缀 `male_id`）= 一套独立数据库，互不串数据：\n"
            f"    {paths.DATA_DIR / 'accounts'}\\<id>\\lover.sqlite3\n"
            "切换账号会重启看板（约 1~2 秒）；想同时挂两个号，让它们各开一个窗口即可。")
        intro.setWordWrap(True)
        intro.setStyleSheet("color:#666;")
        layout.addWidget(intro)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["", "账号 ID", "昵称 / 等级", "金币 ｜ 农田 / 货仓", "最后同步", "数据库"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Fixed)
        self.table.setColumnWidth(0, 30)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.Stretch)
        self.table.doubleClicked.connect(lambda *_: self.on_switch())
        layout.addWidget(self.table, 1)

        add_row = QHBoxLayout()
        self.edit_token = QLineEdit()
        self.edit_token.setEchoMode(QLineEdit.Password)
        self.edit_token.setPlaceholderText(
            "粘贴 access_token（形如 703687…-随机串）—— 前缀就是账号 ID，自动识别")
        add_row.addWidget(self.edit_token, 1)
        self.chk_show = QCheckBox("显示")
        self.chk_show.toggled.connect(
            lambda on: self.edit_token.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password))
        add_row.addWidget(self.chk_show)
        self.btn_add = QPushButton("添加 / 更新并切换")
        self.btn_add.clicked.connect(self.on_add)
        add_row.addWidget(self.btn_add)
        layout.addLayout(add_row)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        self.btn_probe = buttons.addButton("获取账号信息", QDialogButtonBox.ActionRole)
        self.btn_window = buttons.addButton("新窗口打开", QDialogButtonBox.ActionRole)
        self.btn_open_all = buttons.addButton("全部账号各开一个窗口",
                                              QDialogButtonBox.ActionRole)
        self.btn_switch = buttons.addButton("切换到此账号", QDialogButtonBox.AcceptRole)
        self.btn_delete = buttons.addButton("移出列表（不删数据）", QDialogButtonBox.DestructiveRole)
        buttons.rejected.connect(self.reject)
        self.btn_probe.clicked.connect(self.on_probe)
        self.btn_window.clicked.connect(self.on_open_window)
        self.btn_open_all.clicked.connect(self.on_open_all)
        self.btn_switch.clicked.connect(self.on_switch)
        self.btn_delete.clicked.connect(self.on_delete)
        self.btn_open_all.setToolTip(
            "把账号表里的每个号都各开一个**独立进程**：各用各的库、锁与六条自动化通道，\n"
            "可以同时挂机。当前这个号已经开着了，会自动跳过。\n"
            "命令行等价：python welove520.py --open-all")
        layout.addWidget(buttons)

        self.reload()

    # ---- 列表 ----
    def reload(self) -> None:
        records = accounts_mod.accounts()
        active = accounts_mod.resolve_active_id()
        self.table.setRowCount(0)
        for aid, record in records.items():
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setItem(row, 0, QTableWidgetItem("●" if aid == active else ""))
            self.table.setItem(row, 1, QTableWidgetItem(aid))
            name = record.get("name") or "未命名"
            level = record.get("level")
            self.table.setItem(row, 2, QTableWidgetItem(f"{name}  Lv{level}" if level else name))
            gold = record.get("gold_coin")
            crops = record.get("crops_capacity")
            goods = record.get("goods_capacity")
            fields = record.get("fields_count")
            bits = []
            if gold:
                bits.append(f"{int(gold):,}")
            if fields is not None and crops:
                bits.append(f"农田 {fields}/{crops}")
            elif crops:
                bits.append(f"农田容量 {crops}")
            if goods:
                bits.append(f"货仓 {goods}")
            self.table.setItem(row, 3, QTableWidgetItem(" ｜ ".join(bits) or "—"))
            self.table.setItem(row, 4, QTableWidgetItem(
                str(record.get("last_sync_at") or record.get("last_probe_at") or "—")))
            db = accounts_mod.db_path_of(aid)
            if db.is_file() and db.stat().st_size > 4096:
                size = db.stat().st_size / 1024 / 1024
                text = f"{db.relative_to(paths.APP_ROOT)}（{size:.1f} MB）"
            else:
                text = "（还没建库 —— 切过去后点「⟳ 获取最新数据」）"
            self.table.setItem(row, 5, QTableWidgetItem(text))
            if aid == active:
                self.table.selectRow(row)
        if not records:
            self.table.setRowCount(1)
            self.table.setItem(0, 1, QTableWidgetItem("（还没有账号）"))
            self.table.setItem(0, 2, QTableWidgetItem("在上面粘一个 token 就能建号"))

    def selected_id(self) -> str:
        row = self.table.currentRow()
        if row < 0:
            return ""
        item = self.table.item(row, 1)
        return item.text() if item else ""

    # ---- 动作 ----
    def on_switch(self) -> None:
        aid = self.selected_id()
        if not aid or not accounts_mod.get(aid):
            QMessageBox.information(self, "账号", "先选一个账号。")
            return
        if aid == accounts_mod.active_id():
            self.reject()
            return
        accounts_mod.set_active(aid)
        self.switched = True
        self.accept()

    def on_add(self) -> None:
        token = self.edit_token.text().strip()
        if not token:
            QMessageBox.information(self, "账号", "先粘一个 access_token。")
            return
        aid = accounts_mod.id_from_token(token)
        if not aid:
            QMessageBox.warning(
                self, "认不出这个 token",
                "token 应该形如 `<ACCESS_TOKEN>`。\n"
                "短横线前那段数字就是账号 ID；认不出就不会建号 ——\n"
                "宁可让你重粘一次，也不能把两个号指到同一个库上。")
            return
        existed = accounts_mod.get(aid) is not None
        accounts_mod.upsert_by_token(token, fv=credentials_mod.resolve_fv(), make_active=True)
        self.edit_token.clear()
        # 建档之后立刻探测一次：token 前缀只能回答「是谁」，昵称/等级/金币/容量
        # 要问服务端（只发一次只读 panorama，不落盘、不写库）。
        result = self._probe_token(token)
        if result.ok and result.info:
            probe_mod.remember(result.info)
            info = result.info
            QMessageBox.information(
                self, "账号",
                f"{'已更新' if existed else '已添加'}账号 {aid}\n\n"
                f"{info.describe()}\n"
                f"农田 {info.fields_count} 块 ｜ 工厂 {info.factories_count} 座 ｜ "
                f"动物 {info.animals_count} 只")
        else:
            QMessageBox.warning(
                self, "账号已记录，但信息没取到",
                f"账号 {aid} 已记下 token。\n探测失败：{result.error or '未知原因'}\n\n"
                "不影响使用：切过去后点「⟳ 获取最新数据」即可建库。")
        self.reload()
        self.switched = True
        self.accept()

    # ---- 探测 / 多开 ----
    def _probe_token(self, token: str):
        """带等待光标的探测；任何异常都收成 ProbeResult（界面不炸）。"""
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            return probe_mod.probe(token=token)
        except Exception as exc:  # noqa: BLE001
            return probe_mod.ProbeResult(error=f"{type(exc).__name__}: {exc}")
        finally:
            QApplication.restoreOverrideCursor()

    def on_probe(self) -> None:
        aid = self.selected_id()
        record = accounts_mod.get(aid) if aid else None
        if not record:
            QMessageBox.information(self, "账号", "先选一个账号。")
            return
        token = accounts_mod.normalize_token(record.get("token"))
        if not token:
            QMessageBox.warning(self, "没有 token",
                                f"账号 {aid} 还没记 token。\n"
                                "在下面粘一次 token（添加/更新）之后再探测。")
            return
        result = self._probe_token(token)
        if result.ok and result.info:
            probe_mod.remember(result.info)
            self.reload()
            info = result.info
            QMessageBox.information(
                self, "账号信息",
                f"{aid}\n\n{info.describe()}\n\n"
                f"农田 {info.fields_count} 块 / 容量 {info.crops_capacity} ｜ "
                f"工厂 {info.factories_count} 座 ｜ 动物 {info.animals_count} 只\n"
                f"货仓容量 {info.goods_capacity} ｜ 钻石 {info.rainbow_coin}")
        else:
            QMessageBox.warning(self, "探测失败",
                                f"{result.error or '未知原因'}\n\n"
                                "账号表里的 token 不会被改动；重新登录后粘一次新的即可。")

    def on_open_window(self) -> None:
        """用**独立进程**打开这个号（多开）：互不抢锁、各跑各的通道。"""
        aid = self.selected_id()
        if not aid or not accounts_mod.get(aid):
            QMessageBox.information(self, "账号", "先选一个账号。")
            return
        ok, detail = spawn_account_window(aid)
        if not ok:
            QMessageBox.warning(self, "打开失败",
                                f"{detail}\n请手动运行：\n"
                                f"python welove520.py --account {aid}")
            return
        QMessageBox.information(
            self, "已打开新窗口",
            f"正在用账号 {aid} 打开独立窗口。\n\n"
            "两个窗口各用各的数据库、各自的自动化通道；"
            "同一个号仍然只允许一个窗口（防止同一件事发两遍）。")

    def on_open_all(self) -> None:
        """把**其它账号**都各开一个窗口（当前这个号已经开着了，跳过）。"""
        others = [str(aid) for aid in accounts_mod.accounts()
                  if str(aid) != paths.ACTIVE_ACCOUNT]
        if not others:
            QMessageBox.information(
                self, "多账号",
                f"账号表里只有 {paths.ACTIVE_ACCOUNT} 一个号。\n\n"
                "先在「添加账号」里粘贴另一个号的 access_token（会自动探测昵称/等级并建独立库）。")
            return
        started, skipped, failed = [], [], []
        for aid in others:
            ok, detail = spawn_account_window(aid)
            if ok:
                started.append(aid)
            elif "已经在运行" in detail:
                skipped.append(aid)
            else:
                failed.append(f"{aid}（{detail}）")
            time.sleep(0.25)
        text = []
        if started:
            text.append(f"已打开 {len(started)} 个窗口：{'、'.join(started)}")
        if skipped:
            text.append(f"已在运行（跳过）：{'、'.join(skipped)}")
        if failed:
            text.append(f"失败：{'；'.join(failed)}")
        text.append("每个窗口各用各的库与通道；关掉窗口就是退出那个号。")
        QMessageBox.information(self, "多账号同时运行", "\n\n".join(text))

    def on_delete(self) -> None:
        aid = self.selected_id()
        if not aid or not accounts_mod.get(aid):
            return
        answer = QMessageBox.question(
            self, "移出账号列表",
            f"把 {aid} 从列表里移出？\n\n"
            f"数据目录会原样保留：\n{accounts_mod.dir_of(aid)}\n\n"
            "（只是不在列表里显示，随时可以粘回 token 重新加进来）")
        if answer != QMessageBox.Yes:
            return
        accounts_mod.remove(aid)
        self.reload()


class DatabaseDialog(QDialog):
    """本地数据库面板：快照 / 业务表行数 / 待同步变更 + 导入当前数据源 + 清理旧快照。

    数据库是看板的**首选数据源**（启动时先读它，取回数据后写它），
    所以把它的状态摊开给用户看，避免「界面显示的是哪来的数据」这种黑盒感。
    """

    def __init__(self, dashboard: "Dashboard"):
        super().__init__(dashboard)
        self.dash = dashboard
        self.setWindowTitle("本地数据库（SQLite）")
        self.resize(700, 580)
        layout = QVBoxLayout(self)
        self.txt = QPlainTextEdit()
        self.txt.setReadOnly(True)
        self.txt.setFont(QFont("Consolas", 10))
        self.txt.setLineWrapMode(QPlainTextEdit.NoWrap)
        layout.addWidget(self.txt, 1)

        row = QHBoxLayout()
        self.btn_import = QPushButton("把当前显示的数据存入数据库")
        self.btn_import.setToolTip("把看板当前这份数据（_last_doc）写成一个新快照（同一份数据会自动去重）")
        self.btn_import.clicked.connect(self.on_import)
        row.addWidget(self.btn_import)
        self.btn_prune = QPushButton("只保留最近 10 份快照")
        self.btn_prune.clicked.connect(self.on_prune)
        row.addWidget(self.btn_prune)
        self.btn_vacuum = QPushButton("整理（VACUUM）")
        self.btn_vacuum.clicked.connect(self.on_vacuum)
        row.addWidget(self.btn_vacuum)
        row.addStretch(1)
        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self.accept)
        row.addWidget(self.btn_close)
        layout.addLayout(row)

        self.refresh()

    def refresh(self) -> None:
        store = db_store(self.dash.db_path)
        if store is None:
            self.txt.setPlainText(f"✗ 打不开数据库：{self.dash.db_path}")
            return
        try:
            info = store.status()
        except Exception as exc:  # noqa: BLE001
            self.txt.setPlainText(f"✗ 读取状态失败：{type(exc).__name__}: {exc}")
            return
        lines = [
            f"库文件     : {info['path']}",
            f"大小       : {info['size_bytes'] / 1024:.1f} KB ｜ journal={info['journal_mode']}"
            f" ｜ schema v{info['version']}",
            f"快照数     : {info['snapshots']}",
        ]
        current = info["current"]
        if current:
            lines += [
                f"当前快照   : #{current['id']} ｜ {current['taken_at']} ｜ "
                f"{current['msg_count']} 段 ｜ {current['farm_name']} "
                f"Lv{current['level']} 金币{current['gold_coin']}",
                f"　　　　     来源 kind={current['source_kind']} ｜ {current['source'] or '—'}",
                "",
                "业务表行数（当前快照）：",
            ]
            for table, count in info["tables"].items():
                cn = db_mod.TABLE_SPECS[table]["cn"] if table in db_mod.TABLE_SPECS else table
                lines.append(f"  {table:<24} {cn:<12} {count}")
            lines += [
                "",
                f"待同步变更 : {info['mutations']['pending']}"
                f" ｜ 已应用 {info['mutations']['applied']}"
                f" ｜ 共 {info['mutations']['total']}",
                "",
                "最近快照：",
            ]
            for snap in store.snapshots(limit=10):
                mark = "▶" if snap["is_current"] else " "
                lines.append(f" {mark} #{snap['id']:<4} {snap['taken_at']}  {snap['msg_count']:>3} 段  "
                             f"{str(snap['source_kind'] or ''):<8} {snap['farm_name'] or ''}")
        else:
            lines += ["", "库里还没有快照 —— 点主窗口「⟳ 获取最新数据」，"
                          "或用下面的「把当前显示的数据存入数据库」。"]
        lines += ["", "命令行等价操作：",
                  "  python lover_db.py                 # 看这份统计",
                  "  python lover_db.py --import 报文.txt",
                  "  python lover_db.py --dump farm_order",
                  "  python lover_db.py --sql \"SELECT item_id, SUM(count) FROM farm_warehouse_item GROUP BY 1\""]
        self.txt.setPlainText("\n".join(lines))

    def on_import(self) -> None:
        doc = getattr(self.dash, "_last_doc", None)
        store = db_store(self.dash.db_path)
        if store is None or doc is None:
            QMessageBox.warning(self, "无法入库", "当前没有可入库的数据。")
            return
        meta = dict(getattr(self.dash, "meta", None) or {})
        try:
            report = store.save_snapshot(doc, meta,
                                         source=str(meta.get("source") or meta.get("path") or ""),
                                         kind="manual")
        except SystemExit as exc:
            QMessageBox.warning(self, "入库失败", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "入库失败", f"{type(exc).__name__}: {exc}")
            return
        self.refresh()
        self.dash.refresh_targets()
        QMessageBox.information(self, "已存入数据库", report.summary())

    def on_prune(self) -> None:
        store = db_store(self.dash.db_path)
        if store is None:
            return
        dropped = store.prune(10)
        self.refresh()
        self.dash.refresh_targets()
        QMessageBox.information(self, "已清理", f"删除了 {len(dropped)} 份更早的快照：{dropped}")

    def on_vacuum(self) -> None:
        store = db_store(self.dash.db_path)
        if store is None:
            return
        store.vacuum()
        self.refresh()
        QMessageBox.information(self, "已整理", "VACUUM 完成，库文件已压缩。")


class CredentialDialog(QDialog):
    """凭证录入窗口：**写的是当前账号的 token（`config/accounts.json`）**，界面只回显掩码。

    刻意不做「留空即删除」：留空 = 保持原值不变，删除要单独按「清除本地凭证」，
    免得手一滑把凭证清掉。源码里永远不出现明文 token。

    粘了**另一个号**的 token 就等于换号：账号 id 从 token 前缀解析，保存后
    当前账号会切过去，调用方（看板）会提示重启 —— 否则会出现「token 是新号、
    库还是旧号」的串号状态。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.switched = False          # token 前缀换了号 → 调用方要提示重启
        self.setWindowTitle("凭证设置")
        self.setMinimumWidth(560)
        info = credentials_mod.describe()
        form = QFormLayout(self)
        form.setSpacing(8)

        current = QLabel(
            f"当前 access_token：{info['token_masked'] or '未设置'}（{info['token_source']}）\n"
            f"小程序 token：{info['mp_token_masked'] or '未单独设置（回落通用 token）'}\n"
            f"凭证文件：{info['store']}")
        current.setStyleSheet("color:#888;")
        current.setWordWrap(True)
        form.addRow(current)

        self.edit_token = QLineEdit()
        self.edit_token.setEchoMode(QLineEdit.Password)
        self.edit_token.setPlaceholderText("留空 = 保持不变；粘贴新的 access_token 则覆盖")
        self.chk_show = QCheckBox("显示明文")
        self.chk_show.toggled.connect(
            lambda on: self.edit_token.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password))
        token_row = QHBoxLayout()
        token_row.addWidget(self.edit_token, 1)
        token_row.addWidget(self.chk_show)
        token_box = QWidget()
        token_box.setLayout(token_row)
        form.addRow("access_token", token_box)

        self.edit_mp = QLineEdit()
        self.edit_mp.setEchoMode(QLineEdit.Password)
        self.edit_mp.setPlaceholderText("留空 = 保持不变（小程序链路专用，可选）")
        form.addRow("mp token", self.edit_mp)

        self.edit_fv = QLineEdit(credentials_mod.resolve_fv())
        form.addRow("fv（客户端版本号，非凭证）", self.edit_fv)

        note = QLabel("凭证保存在本机 config/accounts.json 的当前账号下（勿提交、勿外传）；"
                      "看板与脚本源码中都不会出现明文 token。粘了别的号的 token 会自动切号，"
                      "切号后需要重启看板。")
        note.setWordWrap(True)
        note.setStyleSheet("color:#888;")
        form.addRow(note)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        self.btn_clear = buttons.addButton("清除本地凭证", QDialogButtonBox.DestructiveRole)
        buttons.accepted.connect(self.on_save)
        buttons.rejected.connect(self.reject)
        self.btn_clear.clicked.connect(self.on_clear)
        form.addRow(buttons)

    def on_save(self) -> None:
        values: dict = {}
        token = self.edit_token.text().strip()
        mp_token = self.edit_mp.text().strip()
        before = accounts_mod.active_id()
        if token:
            values[credentials_mod.TOKEN_KEY] = token
        if mp_token:
            values[credentials_mod.MP_TOKEN_KEY] = mp_token
        values[credentials_mod.FV_KEY] = self.edit_fv.text().strip() or credentials_mod.DEFAULT_FV
        try:
            credentials_mod.save_store(**values)
        except ValueError as exc:       # token 形状不对：留在弹窗里改，别把窗口关掉
            QMessageBox.warning(self, "凭证", str(exc))
            return
        # 新 token 顺手探测一次：把昵称/等级/容量补进账号表（失败不影响保存）
        if token:
            QApplication.setOverrideCursor(Qt.WaitCursor)
            try:
                result = probe_mod.probe(token=token)
            except Exception:  # noqa: BLE001 —— 探测只是补展示信息
                result = None
            finally:
                QApplication.restoreOverrideCursor()
            if result is not None and result.ok:
                probe_mod.remember(result.info)
        self.switched = accounts_mod.active_id() != before
        self.accept()

    def on_clear(self) -> None:
        answer = QMessageBox.question(
            self, "清除凭证",
            f"确定删除本地凭证文件？\n{credentials_mod.store_path()}\n\n"
            "删除后「获取最新数据」将无法发包，直到重新填写。")
        if answer == QMessageBox.Yes:
            credentials_mod.clear_store()
            self.accept()
