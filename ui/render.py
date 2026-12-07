"""页面**渲染层**（Qt）：把「页面计划」（`ui/blocks` + `ui/pages_*` 产出的 dict 列表）
画成控件 —— 卡片 / 表格 / 键值 / 说明 / 操作区 / 开关 / 原始 JSON / 可折叠块。

2026-10-26 P3 从 `welove520.py` 搬出。这一层**只认 dict 的形状，不认识任何业务**：
不 import 业务模块、不读库、不发包。所以玩法怎么变，这里一个字都不用改。

两边的分工：

* `ui/blocks.py` / `ui/pages_*.py` / `ui/panels.py` —— 「算」：输出纯数据，零 Qt；
* `ui/render.py`（本文件）—— 「画」：把纯数据变成控件，零业务。

`welove520.py` 仍然把这里的名字导回去，所以 `Dashboard`、自检、离屏截图都不用改。
"""

from __future__ import annotations

import json
import time

from PySide6.QtCore import QObject, QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QCompleter, QDoubleSpinBox, QFrame,
    QHBoxLayout, QHeaderView, QLabel, QLayout, QLineEdit, QPlainTextEdit, QPushButton,
    QScrollArea, QSizePolicy, QSpinBox, QSplitter, QTableWidget, QTableWidgetItem,
    QTextEdit, QToolButton,
    QVBoxLayout, QWidget,
)

from ui.blocks import TONE, cards, note, page_signature, s, table

#: 「原始数据」页搜索最多记多少处命中 —— 整份报文几十万字符，全列会把界面拖死。
SEARCH_MAX_HITS = 200

# ---- 控件外观常量（2026-10-26 随渲染层一起搬过来；改样式只动这里）----
CARD_W = 244                # 卡片固定宽（放得下「名 #ID + 带原生键的明细行 + 角标」）

CARD_CSS = "QFrame#dataCard{background:#FCFCFD;border:1px solid #E4E4E9;border-radius:8px;}"

CARD_TITLE_CSS = "font-weight:600;color:#3A3A42;"

CARD_SUB_CSS = "color:#888;font-size:11px;"

CARD_LINE_CSS = "color:#5F5E5A;font-size:11px;"

TAG_BASE_CSS = "border-radius:8px;padding:1px 7px;font-size:10px;"   # 角标底样式 + TONE 配色

PAGE_TITLE_CSS = "font-weight:600;color:#2F2F36;font-size:14px;"

SECTION_CSS = "font-weight:600;color:#5F5E5A;font-size:12px;"

NOTE_CSS = "color:#888;font-size:11px;"

TABLE_CSS = (
    "QTableWidget{background:#FFFFFF;alternate-background-color:#FAFAFB;"
    "gridline-color:#EDEDF0;font-size:12px;}"
    "QHeaderView::section{background:#F4F4F6;color:#5F5E5A;border:0;"
    "border-right:1px solid #E4E4E9;border-bottom:1px solid #E4E4E9;padding:3px 6px;}"
)

ACTION_ROW_CSS = ("QFrame#actionRow{background:#FCFCFD;border:1px solid #E8E8ED;"
                  "border-radius:8px;}")

ACTION_CARD_CSS = ("QFrame#actionCard{background:#FFFFFF;border:1px solid #E4E4E9;"
                   "border-radius:10px;}")

ACTION_ROW_IN_CARD_CSS = "QFrame#actionRow{background:transparent;border:0;border-radius:0;}"

ACTION_CAPTION_CSS = "font-weight:600;color:#3A3A42;font-size:12px;"

ACTION_BUTTON_CSS = {
    # 主按钮 = 真的会写服务端的那一下（蓝色实心）；次要按钮 = 灰底描边
    "primary": ("QPushButton{background:#185FA5;color:#FFFFFF;border:0;border-radius:6px;"
                "padding:4px 12px;font-size:12px;}QPushButton:hover{background:#144C86;}"
                "QPushButton:disabled{background:#C3D3E4;color:#F2F6FA;}"),
    "danger": ("QPushButton{background:#A32D2D;color:#FFFFFF;border:0;border-radius:6px;"
               "padding:4px 12px;font-size:12px;}QPushButton:hover{background:#8A2424;}"
               "QPushButton:disabled{background:#E5C9C9;color:#FBF3F3;}"),
    "plain": ("QPushButton{background:#F1EFE8;color:#2F2F36;border:1px solid #D3D1C7;"
              "border-radius:6px;padding:4px 12px;font-size:12px;}"
              "QPushButton:hover{background:#E9E6DD;}QPushButton:disabled{color:#A8A69E;}"),
}

COLLAPSIBLE_CSS = ("QToolButton{color:#2F2F36;font-size:12px;font-weight:600;"
                   "border:0;padding:2px 0;text-align:left;}"
                   "QToolButton:hover{color:#185FA5;}")

AUTOSAVE_DEBOUNCE_MS = 600


class ActionHub(QObject):
    """按钮 → 页面 → 窗口 的信号中转（`_make_actions` 造出来的按钮都挂它）。

    为什么要一个中转 QObject：区块构造器是**模块级纯函数**，拿不到 `PageView`；
    挂个 hub 后 `PageView._add_block()` 把它接到自己的 `action_requested` 信号上，
    重建区块时也能重新接好（见 `PageView._wire`）。
    """

    triggered = Signal(dict)


class FlowHost(QWidget):
    """承载 FlowLayout 的宿主（把「换行后的高度」透给父布局，见 desktop_app 注释）。"""

    def __init__(self, parent=None, margin: int = 0, spacing: int = 6, hint_width: int = 0):
        super().__init__(parent)
        self.flow = FlowLayout(self, margin=margin, spacing=spacing)
        self._hint_width = int(hint_width or 0)
        policy = self.sizePolicy()
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        return self.flow.content_height(max(1, int(width)))

    def sizeHint(self) -> QSize:  # noqa: N802
        width = self._hint_width or max(1, self.width())
        return QSize(width, self.heightForWidth(width))

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self.flow.minimumSize()

    def sync_height(self) -> None:
        """卡片的字变了（热更新）之后重算换行高度：让外层滚动区立刻收到新尺寸。"""
        self.flow.invalidate()
        self.updateGeometry()
        parent = self.parentWidget()
        if parent is not None:
            parent.updateGeometry()


class FlowLayout(QLayout):
    """从左到右排列、放不下自动换行的布局（与 farm_dashboard.desktop_app 同源）。"""

    def __init__(self, parent=None, margin: int = 0, spacing: int = 6):
        super().__init__(parent)
        self._items: list = []
        self._spacing = spacing
        self.setContentsMargins(margin, margin, margin, margin)

    def addItem(self, item):  # noqa: N802
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index):  # noqa: N802
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index):  # noqa: N802
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self):  # noqa: N802
        return Qt.Orientations(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        return self._layout(QRect(0, 0, max(1, int(width)), 0), True)

    def content_height(self, width: int) -> int:
        return self._layout(QRect(0, 0, max(1, int(width)), 0), True)

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802
        super().setGeometry(rect)
        self._layout(rect, False)

    def sizeHint(self) -> QSize:  # noqa: N802
        return self.minimumSize()

    def minimumSize(self) -> QSize:  # noqa: N802
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        return size + QSize(margins.left() + margins.right(), margins.top() + margins.bottom())

    def _layout(self, rect: QRect, test_only: bool) -> int:
        margins = self.contentsMargins()
        area = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())
        x, y = area.x(), area.y()
        line_height = 0
        for item in self._items:
            hint = item.sizeHint()
            next_x = x + hint.width() + self._spacing
            if next_x - self._spacing > area.right() and line_height > 0:
                x = area.x()
                y += line_height + self._spacing
                next_x = x + hint.width() + self._spacing
                line_height = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x = next_x
            line_height = max(line_height, hint.height())
        return y + line_height - rect.y() + margins.bottom()


class ElidedLabel(QLabel):
    """单行状态/消息栏：**文字再长也不许把布局撑宽**（2026-10-19「页面上下轻微抖动」的根因）。

    根因：`lbl_tick`（本地计时那一长行）和 `lbl_message` 是普通 QLabel，文本一变长
    minimumSizeHint 就跟着变宽 → 主窗口布局被挤窄 → 页面宽度变了 → 卡片墙重新换行
    → 页面内容高度微变 —— 看起来就是「页面上下轻微抖动」，而且这条消息栏每几秒就在变。

    修法（= 用户说的「固定宽度」）：
    * 横向 size policy = Ignored —— 这一行拿多少宽度都行，**绝不反向要求布局变宽**；
    * `sizeHint/minimumSizeHint` 也钉成一行字高、零宽下限（双保险，光改 policy 不够）；
    * 显示时按当前宽度裁出「…」省略（`elidedText`），窗口 resize 后重裁；
    * 高度恒等于一行字 —— 文本怎么变，这行占的高度不变；
    * `text()` 仍返回**全文**（自检的 substring 断言、`_tick_count` 之类不受影响），
      只有屏幕上画出来的那一行是省略后的；全文塞进 tooltip，鼠标停上去能看全。
    """

    def __init__(self, text: str = "", parent=None):
        super().__init__(parent)
        self._full = ""
        self._tip_base = ""                      # 外部 setToolTip 的说明（作前缀保留）
        policy = self.sizePolicy()
        policy.setHorizontalPolicy(QSizePolicy.Ignored)
        policy.setVerticalPolicy(QSizePolicy.Fixed)
        self.setSizePolicy(policy)
        if text:
            self.setText(text)

    # ---- 尺寸：永不横向要宽度，竖向恒为一行 ----
    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(0, self.fontMetrics().height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(0, self.fontMetrics().height())

    # ---- 文本：全文存住，显示层单独省略 ----
    def setText(self, text) -> None:  # noqa: N802
        self._full = str(text)
        self._apply_tip()
        self._refit()

    def text(self) -> str:  # noqa: N802
        return self._full

    def setToolTip(self, tip) -> None:  # noqa: N802
        # 外部给的说明（如 lbl_tick 那条静态说明）不会被 setText 冲掉：作前缀保留
        self._tip_base = str(tip)
        self._apply_tip()

    def _apply_tip(self) -> None:
        tip = self._tip_base
        if self._full:
            tip = (tip + "\n————\n" if tip else "") + self._full
        QLabel.setToolTip(self, tip)

    def _refit(self) -> None:
        if not self._full:
            QLabel.setText(self, "")
            return
        shown = self.fontMetrics().elidedText(
            self._full, Qt.ElideRight, max(20, self.width() - 2))
        QLabel.setText(self, shown)          # 绕过本类覆盖，只改显示文本

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._refit()                        # 宽度变了 → 重新省略


class AutoHeightScrollArea(QScrollArea):
    """卡片自动换行时，把内容宿主的 minimumHeight 同步成「当前宽度真正需要的高度」。"""

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self.sync_content_height()

    def sync_content_height(self) -> None:
        content = self.widget()
        if content is None:
            return
        try:
            need = int(content.heightForWidth(max(1, self.viewport().width())))
        except Exception:  # noqa: BLE001 —— 半成品布局不许把整页拖崩
            return
        if need > 0 and content.minimumHeight() != need:
            content.setMinimumHeight(need)


def _flow_label(text: str, css: str = "", wrap: bool = True) -> QLabel:
    """块内长文本（note / 行提示）：**文字内容永远不把布局的最小宽度撑宽**。

    与 `ElidedLabel` 同一个根因（2026-10-19「页面上下轻微抖动」）：QLabel 哪怕开了
    wordWrap，`minimumSizeHint` 也会按「最长的不可断行段」算出一个大宽度，一级级
    传到主窗口 → 页面宽度被文本左右 → 卡片墙重新换行 → 页面高度微变。
    修法：显式 `setMinimumWidth(1)` —— 显式最小宽度**覆盖** minimumSizeHint，
    布局给多宽就画多宽（`wrap=True` 时自动折行，竖向 heightForWidth 透真实高度），
    但文字不再反向要求宽度。不用 Ignored 策略：那会在「文字 + stretch」的行布局里
    把标签挤成 0 宽、折行高度爆掉（第一版实测）。
    """
    label = _label(text, css, wrap=wrap)
    policy = label.sizePolicy()
    policy.setHeightForWidth(bool(wrap))
    label.setSizePolicy(policy)
    label.setMinimumWidth(1)
    return label


def _label(text: str, css: str = "", wrap: bool = True) -> QLabel:
    label = QLabel(str(text))
    if css:
        label.setStyleSheet(css)
    label.setWordWrap(wrap)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return label


def _collapsible_hint(block: dict) -> str:
    """折叠标题后面的规模提示：`17 行 × 14 列` / `8 项` / `3 张`。"""
    kind = block.get("kind")
    if kind == "table":
        return f"{len(block.get('rows') or [])} 行 × {len(block.get('headers') or [])} 列"
    if kind == "kv":
        return f"{len(block.get('pairs') or [])} 项"
    if kind == "cards":
        return f"{len(block.get('cards') or [])} 张"
    return ""


def _relayout_after_toggle(widget: QWidget) -> None:
    """展开/收起之后把「换行高度 → 滚动区间」整条链重新收敛一遍。

    `AutoHeightScrollArea` 只在自己 resize 时算高度，子控件显隐不会触发它，
    所以这里手工往上找一个带 `sync_content_height` 的祖先调一下。
    """
    parent = widget.parentWidget()
    while parent is not None:
        sync = getattr(parent, "sync_content_height", None)
        if callable(sync):
            try:
                sync()
            except Exception:  # noqa: BLE001
                pass
        parent.updateGeometry()
        parent = parent.parentWidget()


def _wrap_collapsible(block: dict, inner: QWidget) -> QWidget:
    """给内容套一个「▸ 标题（规模）」的可折叠头 —— 默认收起，点一下展开。"""
    wrapper = QWidget()
    layout = QVBoxLayout(wrapper)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(4)
    title = str(block.get("title") or "")
    hint = _collapsible_hint(block)

    toggle = QToolButton()
    toggle.setCheckable(True)
    toggle.setChecked(False)
    toggle.setToolButtonStyle(Qt.ToolButtonTextOnly)
    toggle.setCursor(Qt.PointingHandCursor)
    toggle.setStyleSheet(COLLAPSIBLE_CSS)

    def label_text(expanded: bool) -> str:
        head = "▾" if expanded else "▸"
        tail = f"（{hint}）" if hint else ""
        return f"{head} {title}{tail}"

    toggle.setText(label_text(False))
    toggle.setToolTip("点一下展开 / 收起 —— 默认收起，页面先看结论")
    layout.addWidget(toggle)
    layout.addWidget(inner)
    inner.setVisible(False)

    def on_toggled(checked: bool) -> None:
        inner.setVisible(bool(checked))
        toggle.setText(label_text(bool(checked)))
        _relayout_after_toggle(wrapper)

    toggle.toggled.connect(on_toggled)

    def _patch(new: dict) -> bool:
        # 收起状态下也照常更新内容（本来就是隐藏的，几乎不花时间）；
        # **展开状态是用户的选择，绝不被热更新重置**。
        patch = getattr(inner, "_patch", None)
        if patch is not None and not patch(new):
            return False
        return True

    wrapper._patch = _patch
    wrapper._toggle = toggle
    wrapper._inner = inner
    return wrapper


def enable_height_for_width(widget: QWidget) -> QWidget:
    """给「内部布局会换行」的容器打开 heightForWidth 标志（与 desktop_app 同名函数一致）。

    `QWidget.heightForWidth` 会自动转发给它的 layout，但 sizePolicy 不声明
    hasHeightForWidth 时父布局仍会认为它高度恒定 —— 少这一半，整条链算不出
    换行后的高度。
    """
    policy = widget.sizePolicy()
    policy.setHeightForWidth(True)
    policy.setVerticalPolicy(QSizePolicy.Preferred)
    widget.setSizePolicy(policy)
    return widget


def build_block(block: dict) -> QWidget | None:
    """区块 → 控件（不认识的种类返回 None，与第一版一致：宁可少一块也不崩）。

    `block["collapsible"]` 为真时，外面再套一层「点一下才展开」的壳
    （大表/全字段这类**长但不常看**的内容默认收起，别把页面撑成一屏表格）。
    """
    builder = BLOCK_BUILDERS.get(str(block.get("kind")))
    if builder is None:
        return None
    widget = builder(block)
    if block.get("collapsible") and widget is not None:
        return _wrap_collapsible(block, widget)
    return widget


def _make_table(block: dict) -> QWidget:
    """表格区块：标题 + 过滤框 + QTableWidget（Interactive 列宽，绝不用 ResizeToContents）。

    `wrapper._patch(new_block)` 是**热更新钩子**：表头/行数不变时只改单元格文字
    （控件的选中行、列宽、过滤框里的字都留着）；结构变了返回 False，交给上层重建这一块。
    """
    wrapper = QWidget()
    layout = QVBoxLayout(wrapper)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(4)
    head = QHBoxLayout()
    headers = list(block.get("headers") or [])
    title_label = _label(block["title"], SECTION_CSS)
    head.addWidget(title_label)
    head.addStretch(1)
    table = QTableWidget(len(block["rows"]), len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectRows)
    table.setSelectionMode(QAbstractItemView.SingleSelection)
    table.setAlternatingRowColors(True)
    table.verticalHeader().setVisible(False)
    table.setStyleSheet(TABLE_CSS)
    header = table.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.Interactive)   # ← 性能铁律
    header.setStretchLastSection(True)
    for row_index, row in enumerate(block["rows"]):
        for column, value in enumerate(row):
            cell = QTableWidgetItem(str(value))
            cell.setToolTip(str(value))
            table.setItem(row_index, column, cell)
        table.setRowHeight(row_index, 20)
    table.setCurrentCell(-1, -1)   # 别让 (0,0) 带着深色选中框出场
    # 预设列宽（只做一次，按表头文字估宽；个别表可自带精确列宽）
    for column, name in enumerate(headers):
        width = (block.get("widths") or [None] * len(headers))[column]
        if width is None:
            width = min(280, max(90, len(name) * 14 + 40))
        table.setColumnWidth(column, int(width))
    # 表格高度：普通表按「最多 12 行」截断（表内自己滚）；`tall=True` 的表（鸟巢 65 巢这种）
    # 按行数**整张摊开**，表内不出现滚轮 —— 用户要的是「跟着页面一起滚」。
    tall = bool(block.get("tall"))

    def size_for(count: int) -> int:
        if tall:
            return 30 + 21 * max(1, count) + 6
        return min(420, 30 + 21 * max(1, min(count, 12)))

    if tall:
        table.setFixedHeight(size_for(len(block["rows"])))
    else:
        table.setMinimumHeight(size_for(len(block["rows"])))
    note_label = None
    if block.get("note"):
        note_label = _flow_label("· " + block["note"], NOTE_CSS)
    # 过滤框：状态放字典里，方便 _patch 重新套用（行内容变了，命中集合也会变）
    fstate: dict = {"edit": None, "apply": None}
    if block.get("filterable", True) and len(block["rows"]) > 12:
        edit = QLineEdit()
        edit.setPlaceholderText("按关键字过滤本表…")
        edit.setClearButtonEnabled(True)
        head.addStretch(1)
        head.addWidget(edit)   # 过滤框放右侧（放左侧会把长标题挤成两行）

        def apply_filter(text: str, table=table) -> None:
            needle = text.strip().lower()
            for row_index in range(table.rowCount()):
                if not needle:
                    table.setRowHidden(row_index, False)
                    continue
                hit = any(needle in str(table.item(row_index, c).text()).lower()
                          for c in range(table.columnCount()) if table.item(row_index, c))
                table.setRowHidden(row_index, not hit)

        edit.textChanged.connect(apply_filter)
        fstate["edit"], fstate["apply"] = edit, apply_filter
    layout.addLayout(head)
    layout.addWidget(table)
    if note_label is not None:
        layout.addWidget(note_label)

    def _patch(new: dict) -> bool:
        if list(new.get("headers") or []) != headers:
            return False
        rows = list(new.get("rows") or [])
        if any(len(row) != table.columnCount() for row in rows):
            return False
        # 行数变了**就地增减行**（以前直接 return False → 整块重建：滚动条跳回顶部、
        # 选中行丢失、列宽被重算 —— 仓库页「总在刷新」的观感就是它）。
        if len(rows) != table.rowCount():
            bar = table.verticalScrollBar().value()
            selected = table.currentRow()
            table.setRowCount(len(rows))
            for row_index in range(len(rows)):
                for column in range(table.columnCount()):
                    if table.item(row_index, column) is None:
                        table.setItem(row_index, column, QTableWidgetItem(""))
                if table.rowHeight(row_index) <= 0:
                    table.setRowHeight(row_index, 20)
            if tall:
                table.setFixedHeight(size_for(len(rows)))
            else:
                table.setMinimumHeight(size_for(len(rows)))
            if 0 <= selected < len(rows):
                table.selectRow(selected)
            else:
                table.setCurrentCell(-1, -1)
            table.verticalScrollBar().setValue(bar)
        for row_index, row in enumerate(rows):
            for column, value in enumerate(row):
                cell = table.item(row_index, column)
                if cell is None:
                    return False
                text = str(value)
                if cell.text() != text:
                    cell.setText(text)
                if cell.toolTip() != text:
                    cell.setToolTip(text)
        if title_label.text() != new["title"]:
            title_label.setText(new["title"])
        if note_label is not None and new.get("note") and note_label.text() != "· " + new["note"]:
            note_label.setText("· " + new["note"])
        if fstate["edit"] is not None and fstate["edit"].text():
            fstate["apply"](fstate["edit"].text())   # 内容变了要重算隐藏行
        return True

    wrapper._table = table  # 供自检/调试读取
    wrapper._patch = _patch
    return wrapper


class ClickableCard(QFrame):
    """可点卡片：整卡一处左键点击 = 发一条操作（神秘商店「点物品卡进名单」）。

    与操作按钮同一条路：`clicked` → 卡片墙的 `ActionHub` → `PageView.action_requested`
    → `Dashboard.on_action` —— 卡片自己不预演、不发包。
    """

    clicked = Signal()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802（Qt 命名）
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)


def _make_card(entry: dict) -> QFrame:
    action = entry.get("action")
    frame: QFrame = ClickableCard() if action else QFrame()
    frame.setObjectName("dataCard")
    frame.setStyleSheet(CARD_CSS)
    frame.setFixedWidth(CARD_W)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(9, 7, 9, 8)
    layout.setSpacing(3)
    head = QHBoxLayout()
    head.setSpacing(4)
    title_label = _label(entry["title"], CARD_TITLE_CSS)
    head.addWidget(title_label)
    head.addStretch(1)
    tag = None
    if entry.get("tag"):
        tag = QLabel(entry["tag"][0])
        tag.setStyleSheet(TAG_BASE_CSS + entry["tag"][1])
        tag.setProperty("_css", TAG_BASE_CSS + entry["tag"][1])
        head.addWidget(tag)
    layout.addLayout(head)
    sub_label = None
    if entry.get("sub"):
        sub_label = _flow_label(entry["sub"], CARD_SUB_CSS, wrap=False)
        layout.addWidget(sub_label)
    line_labels = []
    for line in entry.get("lines", []):
        label = _label(line, CARD_LINE_CSS)
        layout.addWidget(label)
        line_labels.append(label)
    if entry.get("tip"):
        frame.setToolTip(entry["tip"])
    if action is not None:
        frame._action = dict(action)               # 点击时读它 —— 热更新可换 add/remove
        frame.setCursor(Qt.PointingHandCursor)

    def _set(new: dict) -> bool:
        """热更新：能就地改的就就地改，**明细行数变了也不再重建整块**。

        （以前行数一变就 `return False` → 上层重建这一块，卡片墙跟着闪一下；
        仓库/农田这种「行数天天变」的页面因此看起来总在刷新。）
        """
        if bool(new.get("tag")) != (tag is not None):
            return False
        if bool(new.get("sub")) != (sub_label is not None):
            return False
        lines = list(new.get("lines") or ())
        while len(line_labels) > len(lines):        # 多了 → 就地摘掉尾部 label
            label = line_labels.pop()
            layout.removeWidget(label)
            label.hide()
            label.setParent(None)
            label.deleteLater()
        while len(line_labels) < len(lines):        # 少了 → 就地补 label
            label = _label("", CARD_LINE_CSS)
            layout.addWidget(label)
            line_labels.append(label)
        if title_label.text() != new["title"]:
            title_label.setText(new["title"])
        if tag is not None and new["tag"]:
            if tag.text() != new["tag"][0]:
                tag.setText(new["tag"][0])
            # ⚠ 只有样式**真的变了**才重设：`setStyleSheet` 会让 Qt 重新解析整段 QSS，
            # 单次约 0.2ms；倒计时每拍对每张卡片都无条件调一次，实测占了整拍的一半。
            css = TAG_BASE_CSS + new["tag"][1]
            if tag.property("_css") != css:
                tag.setStyleSheet(css)
                tag.setProperty("_css", css)
        if sub_label is not None and new.get("sub") and sub_label.text() != new["sub"]:
            sub_label.setText(new["sub"])
        for label, line in zip(line_labels, lines):
            if label.text() != line:
                label.setText(line)
        tip = new.get("tip") or ""
        if frame.toolTip() != tip:
            frame.setToolTip(tip)
        if action is not None and isinstance(new.get("action"), dict):
            frame._action = dict(new["action"])    # 名单变了 → 下一次点击换反向操作
        return True

    frame._set = _set   # 供卡片墙的热更新钩子调用
    frame._patch = _set  # 万一有页面把单张卡片直接当区块（`card()`），也能热更新
    return frame


def _make_cards(block: dict) -> QWidget:
    """卡片墙区块：标题 + FlowHost（自适应换行）。

    **刻意不放内层 QScrollArea**：页面本身已经是「只上下滚」的滚动区，卡片墙再套
    一层滚动区就会变成「页里页框」（外层把高度分给多个内层滚动区，出现大片空档，
    第一版截图里「农场指标」和「账号与伙伴」之间隔了 200px 空白就是这个原因）。
    FlowHost 自带 heightForWidth，外层滚动区按宽度把它撑到换行后的真实高度即可。
    """
    wrapper = QWidget()
    layout = QVBoxLayout(wrapper)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(4)
    title_label = _label(block["title"], SECTION_CSS)
    layout.addWidget(title_label)
    note_label = None
    if block.get("note"):
        note_label = _flow_label("· " + block["note"], NOTE_CSS)
        layout.addWidget(note_label)
    empty_label = None
    if not block["cards"]:
        empty_label = _label("（空）", NOTE_CSS, wrap=False)
        layout.addWidget(empty_label)
        wrapper._patch = lambda new: bool(
            new.get("title") == block.get("title") and not new.get("cards"))
        return wrapper
    host = FlowHost(margin=2, spacing=8, hint_width=CARD_W + 14)
    hub = ActionHub(wrapper)          # 可点卡片共用：clicked → hub → PageView
    wrapper._hub = hub

    def _wire_card(frame: QFrame) -> None:
        """可点卡片 → 与按钮**同一个请求形状**（`{"action": {"id", "params"}}`）。

        ⚠ 这里必须套 `action` 这层壳：`Dashboard.on_action` 读的是
        `request["action"]["id"]`，直接发 `{"id":…, "params":…}` 会被当成「没有动作」
        静默丢掉 —— 表现就是「点了没反应」（2026-10-31 用户实拍）。
        """
        if getattr(frame, "_action", None) is None:
            return

        def _fire(f=frame) -> None:
            spec = dict(f._action or {})
            hub.triggered.emit({"action": {"id": spec.get("id"),
                                           "params": dict(spec.get("params") or {})},
                                "label": "点卡片", "values": {}, "row": ""})

        frame.clicked.connect(_fire)

    frames = []
    for entry in block["cards"]:
        frame = _make_card(entry)
        _wire_card(frame)
        host.flow.addWidget(frame)
        frames.append(frame)
    layout.addWidget(host)
    wrapper._host = host
    frames = frames

    def _patch(new: dict) -> bool:
        cards = list(new.get("cards") or [])
        if not cards:
            return False                  # 有 → 无：重建这一块（几乎不发生，别硬撑）
        # 卡片增减也**就地**加/摘（以前直接 return False → 整块重建、页面闪一下）
        while len(frames) > len(cards):
            frame = frames.pop()
            host.flow.removeWidget(frame)
            frame.hide()
            frame.setParent(None)
            frame.deleteLater()
        while len(frames) < len(cards):
            frame = _make_card(cards[len(frames)])
            _wire_card(frame)
            host.flow.addWidget(frame)
            frames.append(frame)
        for frame, entry in zip(frames, cards):
            if not frame._set(entry):
                return False
        if title_label.text() != new["title"]:
            title_label.setText(new["title"])
        if note_label is not None and new.get("note") and note_label.text() != "· " + new["note"]:
            note_label.setText("· " + new["note"])
        host.sync_height()                # 文字变长变短会改换行高度
        return True

    wrapper._patch = _patch
    return wrapper


def _make_note(block: dict) -> QWidget:
    """说明区块：一行灰字（带热更新钩子）。"""
    wrapper = QWidget()
    layout = QVBoxLayout(wrapper)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    label = _flow_label("· " + block["text"], NOTE_CSS)
    layout.addWidget(label)

    def _patch(new: dict) -> bool:
        text = "· " + str(new.get("text") or "")
        if label.text() != text:
            label.setText(text)
        return True

    wrapper._note = label
    wrapper._patch = _patch
    return wrapper


def _make_kv(block: dict) -> QWidget:
    wrapper = QWidget()
    layout = QVBoxLayout(wrapper)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(4)
    title_label = _label(block["title"], SECTION_CSS)
    layout.addWidget(title_label)
    # 首列统一是 `中文（原生键）`（见 fld）；少数手写的键值对第二格是来源说明
    def table_block(pairs: list) -> dict:
        rows = [["  ·  ".join(part for part in (key, note) if part), value]
                for key, note, value in pairs]
        return {"title": "", "headers": ["字段（原生键）", "值"], "rows": rows,
                "filterable": False, "widths": [320, 520]}

    inner = _make_table(table_block(block["pairs"]))
    layout.addWidget(inner)

    def _patch(new: dict) -> bool:
        if not inner._patch(table_block(list(new.get("pairs") or []))):
            return False
        if title_label.text() != new["title"]:
            title_label.setText(new["title"])
        return True

    wrapper._patch = _patch
    wrapper._inner = inner
    return wrapper


def _make_actions(block: dict) -> QWidget:
    """操作区块：按操作层给的行画「说明 + 输入 + 按钮」，点击只发信号、不自己发包。

    `wrapper._patch(new)` 返回 True 的条件很严：行集合与**每个按钮要执行的动作**都必须
    一模一样 —— 否则点击闭包里还留着旧参数（例如地块 ID 变了），那就成了「按 A 却发 B」。
    这种不一致一律返回 False，让上层按既有纪律**只重建这一块**。
    """
    wrapper = QWidget()
    layout = QVBoxLayout(wrapper)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(6)
    # 整块也只认内容高（Maximum）：滚动区的「内容高度」是按初始宽度估的，估高以后
    # 多出来的竖向空间会被 Preferred 的块均摊 —— 表现为整块被拉长、行间大片空白
    # （2026-10-31 工厂页逐厂卡片实拍）。页尾本来就有 addStretch 兜底，安全。
    _wrapper_policy = wrapper.sizePolicy()
    _wrapper_policy.setVerticalPolicy(QSizePolicy.Maximum)
    wrapper.setSizePolicy(_wrapper_policy)
    title_label = _label(block.get("title") or "", SECTION_CSS, wrap=False)
    layout.addWidget(title_label)
    hub = ActionHub(wrapper)

    rows_host = QWidget()
    rows_layout = QVBoxLayout(rows_host)
    rows_layout.setContentsMargins(0, 0, 0, 0)
    rows_layout.setSpacing(6)
    layout.addWidget(rows_host)

    built: list[tuple] = []          # [(frame, row_dict, {input_id: 控件}, [button])]
    card_frames: dict[str, dict] = {}   # 卡片 key → 卡片头控件（热更新时改字用）

    def card_host(row: dict):
        """这一行该放进哪 —— 有 `card` 就放进「一座一张卡片」的卡片体，否则平铺。

        行上有 `{"card": {"key","title","sub","tag":{"text","tone"}}}` 时，
        同一张卡的连续（或不连续）行都塞进同一个卡片体里；卡片本身按**首次出现**的顺序
        摆在原来的位置。这样操作层只要给行贴一个 `card` 就能变成卡片式，
        渲染层不需要知道「工厂」这种业务概念。
        """
        spec = row.get("card") or {}
        ckey = str(spec.get("key") or "")
        if not ckey:
            return rows_layout
        known = card_frames.get(ckey)
        if known is not None:
            return known["body"]
        frame = QFrame()
        frame.setObjectName("actionCard")
        frame.setStyleSheet(ACTION_CARD_CSS)
        # 同 build_row：卡片壳也不吃容器多分的竖向空间（行已是 Maximum，壳再一拉
        # 行虽不变形，卡底下也会多出一段空白 —— 一起按内容算高）
        _card_policy = frame.sizePolicy()
        _card_policy.setVerticalPolicy(QSizePolicy.Maximum)
        frame.setSizePolicy(_card_policy)
        outer = QVBoxLayout(frame)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(6)
        head = QHBoxLayout()
        head.setSpacing(6)
        title = _label(str(spec.get("title") or ""), CARD_TITLE_CSS, wrap=False)
        head.addWidget(title)
        head.addStretch(1)
        tag_spec = spec.get("tag") or {}
        tag = QLabel(str(tag_spec.get("text") or ""))
        tag_css = TAG_BASE_CSS + TONE.get(str(tag_spec.get("tone") or "idle"), TONE["idle"])
        tag.setStyleSheet(tag_css)
        tag.setProperty("_css", tag_css)
        head.addWidget(tag)
        outer.addLayout(head)
        sub = None
        if spec.get("sub"):
            sub = _label(str(spec["sub"]), NOTE_CSS, wrap=False)
            outer.addWidget(sub)
        body_widget = QWidget()
        body = QVBoxLayout(body_widget)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(4)
        outer.addWidget(body_widget)
        rows_layout.addWidget(frame)
        card_frames[ckey] = {"frame": frame, "body": body, "title": title,
                             "sub": sub, "tag": tag}
        return body

    def emit_action(spec: dict, row: dict, controls: dict) -> None:
        """把「哪个按钮 + 这一行输入框里的值」拼成一个规范化 action 发出去。"""
        payload = dict(spec.get("action") or {})
        params = dict(payload.get("params") or {})
        values: dict[str, str] = {}
        for key, widget in controls.items():
            if isinstance(widget, (QSpinBox, QDoubleSpinBox)):
                value = f"{widget.value():g}"
            else:
                value = widget.currentData()
                if isinstance(widget, QComboBox) and widget.isEditable() and widget.currentIndex() < 0:
                    # 只打了字没从弹窗里选：先按整串精确找，再按「包含」找（`绑定斧头`
                    # → `仓库·绑定斧头（901005）`）；还是找不到就把原文交上去，由操作层
                    # 报「没有选物品 / 不认识的物品」，不要静默用上一项的值。
                    typed = str(widget.currentText() or "").strip()
                    hit = widget.findText(typed) if typed else -1
                    if hit < 0 and typed:
                        hit = widget.findText(typed, Qt.MatchContains)
                    value = (widget.itemData(hit) if hit >= 0
                             else (typed or None))
                if value is None:
                    value = widget.currentText()
            values[key] = str(value)
            if str(value).strip():
                params[key] = value
        hub.triggered.emit({
            "action": {"id": payload.get("id"), "params": params},
            "label": spec.get("label") or "",
            "values": values,
            "row": row.get("key") or "",
        })

    def build_row(row: dict) -> tuple:
        frame = QFrame()
        frame.setObjectName("actionRow")
        frame.setStyleSheet(ACTION_ROW_CSS)
        # 行高只认内容（Maximum = 不会比 sizeHint 更高）：容器一旦被滚动区的
        # 「内容高度预估值」多分了竖向空间，Preferred 的行会被均摊拉高 —— 表现为
        # 一行里大片空白、按钮孤零零悬在中间（2026-10-31 工厂页逐厂卡片实拍）。
        _row_policy = frame.sizePolicy()
        _row_policy.setVerticalPolicy(QSizePolicy.Maximum)
        frame.setSizePolicy(_row_policy)
        box = QHBoxLayout(frame)
        box.setContentsMargins(10, 6, 10, 6)
        box.setSpacing(8)
        text = QVBoxLayout()
        text.setSpacing(1)
        caption = _flow_label(row.get("caption") or "", ACTION_CAPTION_CSS, wrap=False)
        hint = _flow_label(row.get("hint") or "", NOTE_CSS)
        if row.get("hint"):
            hint.setToolTip(row["hint"])
        text.addWidget(caption)
        if row.get("hint"):
            text.addWidget(hint)
        box.addLayout(text)
        box.addStretch(1)

        controls: dict = {}
        for spec in row.get("inputs") or []:
            kind = str(spec.get("kind") or "select")
            if kind == "hidden":
                continue
            if spec.get("label"):
                box.addWidget(_label(f"{spec['label']}：", NOTE_CSS, wrap=False))
            width = int(spec.get("width") or (90 if kind == "spin" else 240))
            if kind == "spin":
                decimals = int(spec.get("decimals") or 0)
                if decimals:
                    widget = QDoubleSpinBox()
                    widget.setDecimals(decimals)
                    widget.setRange(float(spec.get("minimum") or 0),
                                    float(spec.get("maximum") or 999))
                    widget.setSingleStep(float(spec.get("step") or 1))
                else:
                    widget = QSpinBox()
                    widget.setRange(int(spec.get("minimum") or 0),
                                    int(spec.get("maximum") or 999))
                    widget.setSingleStep(int(spec.get("step") or 1))
                widget.setValue(float(spec.get("value") or 0))
                widget.setMinimumWidth(width)
                widget.setMaximumWidth(width + 60)
                if spec.get("tip"):
                    widget.setToolTip(str(spec["tip"]))
                box.addWidget(widget)
                controls[str(spec["id"])] = widget
                continue
            combo = QComboBox()
            combo.setMinimumWidth(width)
            if width < 200:
                combo.setMaximumWidth(width + 60)   # 开关类下拉别把行撑爆
            for option in spec.get("options") or []:
                combo.addItem(str(option.get("label")), str(option.get("value")))
                if option.get("tip"):
                    # 选项级悬停提示（如工厂排产：原料/耗时收进 tip，标签只留产品名）
                    combo.setItemData(combo.count() - 1, str(option["tip"]),
                                      Qt.ToolTipRole)
            index = combo.findData(str(spec.get("value")))
            combo.setCurrentIndex(index if index >= 0 else 0)
            if spec.get("searchable"):
                # 几百项的下拉（熊猫的物品全表 499 项）只靠滚轮没法用：允许直接打字，
                # 按「包含」匹配 label（`素材·白兰花（801001）` 打 801001 或 白兰都能中）。
                # ⚠ `emit_action` 里对 editable 且 currentIndex<0 的情况另取了文本，见那里。
                combo.setEditable(True)
                combo.setInsertPolicy(QComboBox.NoInsert)
                combo.setMaxVisibleItems(20)
                if spec.get("value") in (None, ""):
                    # 几百项的下拉不能默认选中第一项 —— 否则「没选就点按钮」会静默把
                    # 第一件（作物·南瓜）当成目标。留空，让操作层报「没有选物品」。
                    combo.setCurrentIndex(-1)
                    combo.setEditText("")
                line = combo.lineEdit()
                if line is not None:
                    line.setPlaceholderText(str(spec.get("placeholder")
                                                or "打字搜（名字或 id）"))
                completer = combo.completer()
                if completer is not None:
                    completer.setCompletionMode(QCompleter.PopupCompletion)
                    completer.setFilterMode(Qt.MatchContains)
                    completer.setCaseSensitivity(Qt.CaseInsensitive)
            if spec.get("tip"):
                combo.setToolTip(spec["tip"])
            box.addWidget(combo)
            controls[str(spec["id"])] = combo

        # 自动保存：控件一变就落库（防抖 `AUTOSAVE_DEBOUNCE_MS`）。
        # 「改完还要再点一次保存、还要再确认一次」是用户明确反对的交互（2026-10-17）；
        # 这里仍然走操作层那条预演/校验/写库的同一路径，只是不弹框、不用手点。
        auto_spec = row.get("autosave_action")
        if auto_spec and controls:
            timer = QTimer(frame)
            timer.setSingleShot(True)
            timer.setInterval(AUTOSAVE_DEBOUNCE_MS)
            timer.timeout.connect(lambda s=auto_spec, r=row, c=controls: emit_action(s, r, c))
            for widget in controls.values():
                if isinstance(widget, (QSpinBox, QDoubleSpinBox)):
                    widget.valueChanged.connect(lambda *_args: timer.start())
                elif isinstance(widget, QComboBox):
                    widget.currentIndexChanged.connect(lambda *_args: timer.start())
            frame._autosave_timer = timer

        buttons: list[QPushButton] = []
        for spec in row.get("buttons") or []:
            button = QPushButton(str(spec.get("label") or "执行"))
            button.setStyleSheet(ACTION_BUTTON_CSS.get(str(spec.get("tone") or "plain"),
                                                       ACTION_BUTTON_CSS["plain"]))
            button.setEnabled(bool(spec.get("enabled", True)))
            if spec.get("tip"):
                button.setToolTip(str(spec["tip"]))
            button.clicked.connect(lambda _checked=False, s=spec, r=row, c=controls:
                                   emit_action(s, r, c))
            box.addWidget(button)
            buttons.append(button)
        return frame, controls, buttons, caption, hint

    for row in block.get("rows") or []:
        frame, controls, buttons, caption, hint = build_row(row)
        if row.get("card"):
            frame.setStyleSheet(ACTION_ROW_IN_CARD_CSS)   # 卡片里的行不再自己描边
        card_host(row).addWidget(frame)
        built.append((frame, row, controls, buttons, caption, hint))

    note_label = _flow_label("· " + block["note"], NOTE_CSS) if block.get("note") else None
    if note_label is not None:
        layout.addWidget(note_label)

    def _patch(new: dict) -> bool:
        rows = new.get("rows") or []
        if [str(row.get("key")) for row in rows] != [str(item[1].get("key")) for item in built]:
            return False                       # 行集合变了 → 重建这一块
        if [str((row.get("card") or {}).get("key") or "") for row in rows] != [
                str((item[1].get("card") or {}).get("key") or "") for item in built]:
            return False                       # 卡片归属变了（多了/少了一座厂）→ 重建
        for row in rows:
            spec = row.get("card") or {}
            known = card_frames.get(str(spec.get("key") or ""))
            if known is None:
                continue
            if bool(spec.get("sub")) != (known["sub"] is not None):
                return False                   # 副标题有无变化 → 结构变了，交给上层重建
            if known["title"].text() != str(spec.get("title") or ""):
                known["title"].setText(str(spec.get("title") or ""))
            if known["sub"] is not None and known["sub"].text() != str(spec.get("sub") or ""):
                known["sub"].setText(str(spec.get("sub") or ""))
            tag_spec = spec.get("tag") or {}
            if known["tag"].text() != str(tag_spec.get("text") or ""):
                known["tag"].setText(str(tag_spec.get("text") or ""))
            css = TAG_BASE_CSS + TONE.get(str(tag_spec.get("tone") or "idle"), TONE["idle"])
            if known["tag"].property("_css") != css:   # 变了才重设（QSS 重解析很贵）
                known["tag"].setStyleSheet(css)
                known["tag"].setProperty("_css", css)
        for (frame, old_row, controls, buttons, caption, hint), row in zip(built, rows):
            same_buttons = ([(b.get("label"), b.get("action")) for b in old_row.get("buttons") or []]
                            == [(b.get("label"), b.get("action")) for b in row.get("buttons") or []])
            if not same_buttons:
                return False                   # 按钮要干的事变了 → 重建（别让闭包发旧动作）
            if caption.text() != row.get("caption"):
                caption.setText(row.get("caption") or "")
            if hint.text() != row.get("hint"):
                hint.setText(row.get("hint") or "")
            for spec in row.get("inputs") or []:
                widget = controls.get(str(spec["id"]))
                if widget is None:
                    continue
                if isinstance(widget, (QSpinBox, QDoubleSpinBox)):
                    # 用户正在改这一格时不要动它 —— 否则倒计时重画会把刚输入的数字打回去
                    if (not widget.hasFocus()
                            and abs(float(widget.value()) - float(spec.get("value") or 0)) > 1e-9):
                        widget.blockSignals(True)
                        widget.setValue(float(spec.get("value") or 0))
                        widget.blockSignals(False)
                    continue
                wanted = [str(o.get("label")) for o in spec.get("options") or []]
                if [widget.itemText(i) for i in range(widget.count())] != wanted:
                    current = widget.currentData()
                    widget.blockSignals(True)
                    widget.clear()
                    for option in spec.get("options") or []:
                        widget.addItem(str(option.get("label")), str(option.get("value")))
                    index = widget.findData(str(current))
                    widget.setCurrentIndex(index if index >= 0 else 0)
                    widget.blockSignals(False)
            for spec, button in zip(row.get("buttons") or [], buttons):
                if button.text() != str(spec.get("label")):
                    button.setText(str(spec.get("label")))
                button.setEnabled(bool(spec.get("enabled", True)))
        if title_label.text() != (new.get("title") or ""):
            title_label.setText(new.get("title") or "")
        if note_label is not None and note_label.text() != "· " + str(new.get("note") or ""):
            note_label.setText("· " + str(new.get("note") or ""))
        return True

    wrapper._hub = hub
    wrapper._patch = _patch
    wrapper._rows = built
    return wrapper


def _make_switches(block: dict) -> QWidget:
    """开关区块：标题 + 一行复选框 + 说明。

    点一下**立刻**把新状态报上去（`{"toggle": key, "checked": bool}`），
    由 `Dashboard` 改内存状态 + 落盘 `data/accounts/<id>/ui_prefs.json`（按账号）；
    界面不自己写库、也不发包。

    热更新时只回填 `checked` 与文案，且 `blockSignals(True)` 屏蔽信号 ——
    否则「重画 → setChecked → 又触发一次 toggle」会自己把开关来回拨。
    """
    wrapper = QWidget()
    layout = QVBoxLayout(wrapper)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(6)
    title_label = _label(block.get("title") or "", SECTION_CSS, wrap=False)
    layout.addWidget(title_label)
    hub = ActionHub(wrapper)

    row_host = QFrame()
    row_host.setObjectName("switchRow")
    row_host.setStyleSheet(ACTION_ROW_CSS)
    row = QHBoxLayout(row_host)
    row.setContentsMargins(10, 6, 10, 6)
    row.setSpacing(18)

    boxes: dict[str, QCheckBox] = {}
    for item in block.get("items") or []:
        key = str(item.get("key") or "")
        if not key:
            continue
        box = QCheckBox(str(item.get("label") or key))
        box.setChecked(bool(item.get("checked")))
        if item.get("tip"):
            box.setToolTip(str(item["tip"]))
        box.toggled.connect(lambda checked, k=key: hub.triggered.emit(
            {"toggle": k, "checked": bool(checked)}))
        row.addWidget(box)
        boxes[key] = box
    row.addStretch(1)
    layout.addWidget(row_host)

    note_label = _flow_label("· " + block["note"], NOTE_CSS) if block.get("note") else None
    if note_label is not None:
        layout.addWidget(note_label)

    def _patch(new: dict) -> bool:
        items = new.get("items") or []
        if [str(it.get("key") or "") for it in items] != list(boxes):
            return False                      # 开关集合变了 → 重建这一块
        for item in items:
            box = boxes[str(item.get("key"))]
            wanted = bool(item.get("checked"))
            if box.isChecked() != wanted:
                box.blockSignals(True)        # 回填**不能**再触发一次 toggle
                box.setChecked(wanted)
                box.blockSignals(False)
            if box.text() != str(item.get("label") or box.text()):
                box.setText(str(item.get("label") or box.text()))
            tip = str(item.get("tip") or "")
            if box.toolTip() != tip:
                box.setToolTip(tip)
        if title_label.text() != (new.get("title") or ""):
            title_label.setText(new.get("title") or "")
        if note_label is not None and note_label.text() != "· " + str(new.get("note") or ""):
            note_label.setText("· " + str(new.get("note") or ""))
        return True

    wrapper._hub = hub
    wrapper._patch = _patch
    wrapper._boxes = boxes
    return wrapper


def _make_raw(block: dict) -> QWidget:
    wrapper = QWidget()
    layout = QVBoxLayout(wrapper)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(4)
    title_label = _label(block["title"], SECTION_CSS)
    layout.addWidget(title_label)
    combo = QComboBox()
    for entry in block["segments"]:
        combo.addItem(entry["label"])
    splitter = QSplitter(Qt.Horizontal)
    json_view = QPlainTextEdit()
    parsed_view = QPlainTextEdit()
    for view, title in ((json_view, "JSON"), (parsed_view, "配置表解析")):
        view.setReadOnly(True)
        view.setLineWrapMode(QPlainTextEdit.NoWrap)
        view.setStyleSheet("font-family:Consolas,monospace;font-size:11px;")
        view.setToolTip(title)
    splitter.addWidget(json_view)
    splitter.addWidget(parsed_view)
    splitter.setSizes([640, 360])
    splitter.setMinimumHeight(460)   # 不给最小高度时 QPlainTextEdit 会被压成两行

    # 段内容放在可变容器里：热更新换掉正文后，用户再切下拉看到的必须是**新的**段落
    state = {"segments": list(block["segments"])}

    def show_segment(index: int) -> None:
        segments = state["segments"]
        if not (0 <= index < len(segments)):
            return
        json_view.setPlainText(segments[index]["json"])
        parsed_view.setPlainText(segments[index]["parsed"])

    combo.currentIndexChanged.connect(show_segment)
    layout.addWidget(combo)

    # ---- 搜索：跨**全部段**找字段名 / 值，命中就切到那一段并高亮定位 ----
    # 为什么跨段：调试时的问题是「这个字段在哪个段里」，只搜当前段等于要人一段段点过去。
    search = QLineEdit()
    search.setPlaceholderText("搜字段名或值（跨全部段）：left_time / 211001 / revive_status…")
    search.setClearButtonEnabled(True)
    go_btn = QPushButton("搜索")
    next_btn = QPushButton("下一个")
    hit_info = QLabel("")
    hit_info.setStyleSheet("color:#5A5A60;font-size:12px;")
    bar = QHBoxLayout()
    bar.setSpacing(6)
    bar.addWidget(search, 1)
    bar.addWidget(go_btn)
    bar.addWidget(next_btn)
    bar.addWidget(hit_info)
    layout.addLayout(bar)

    hits: list[tuple[int, str, int]] = []    # `(段序号, "json"|"parsed", 字符位置)`
    at = {"i": -1, "q": ""}

    def _collect(query: str) -> list[tuple[int, str, int]]:
        """先搜 JSON（字段名/原始值），再搜「配置表解析」（中文名、翻译后的人话）。

        为什么不混着排：调试时先要看的是**原生字段**，所以 JSON 的命中整体排前面。
        """
        q = (query or "").strip().lower()
        if not q:
            return []
        found: list[tuple[int, str, int]] = []
        for pane in ("json", "parsed"):
            for index, entry in enumerate(state["segments"]):
                text = str(entry.get(pane) or "").lower()
                pos = text.find(q)
                while pos >= 0:
                    found.append((index, pane, pos))
                    if len(found) >= SEARCH_MAX_HITS:   # 上限：别把界面卡住
                        return found
                    pos = text.find(q, pos + len(q))
        return found

    def _goto(k: int) -> None:
        if not hits:
            return
        at["i"] = k % len(hits)
        seg, pane, pos = hits[at["i"]]
        if combo.currentIndex() != seg:
            combo.blockSignals(True)
            combo.setCurrentIndex(seg)
            combo.blockSignals(False)
            show_segment(seg)                    # 下拉切段时不会自己刷新正文，这里显式来一次
        view = json_view if pane == "json" else parsed_view
        other = parsed_view if pane == "json" else json_view
        other.setExtraSelections([])
        cursor = view.textCursor()
        cursor.setPosition(max(0, pos))
        cursor.setPosition(max(0, pos) + len(at["q"]), QTextCursor.KeepAnchor)
        view.setTextCursor(cursor)
        view.centerCursor()
        mark = QTextEdit.ExtraSelection()        # 常亮标记：光标不在这栏时也能看见位置
        mark.cursor = cursor
        mark.format.setBackground(QColor("#FFE58A"))
        view.setExtraSelections([mark])
        where = "（在「配置表解析」栏）" if pane == "parsed" else ""
        hit_info.setText(f"第 {at['i'] + 1}/{len(hits)} 处 · "
                         f"{state['segments'][seg]['label']}{where}")

    def _clear_marks() -> None:
        json_view.setExtraSelections([])
        parsed_view.setExtraSelections([])

    def do_search(text: str) -> int:
        at["q"] = (text or "").strip()
        hits.clear()
        hits.extend(_collect(at["q"]))
        if not hits:
            hit_info.setText("没找到" if at["q"] else "")
            _clear_marks()
            return 0
        _goto(0)
        return len(hits)

    def next_hit() -> None:
        if hits:
            _goto(at["i"] + 1)

    go_btn.clicked.connect(lambda: do_search(search.text()))
    search.returnPressed.connect(lambda: do_search(search.text()))
    next_btn.clicked.connect(next_hit)

    layout.addWidget(splitter, 1)
    if block["segments"]:
        show_segment(0)

    def _patch(new: dict) -> bool:
        """段数不变时**只换正文**（用户正停在某一段上，选择不能被抢走）。"""
        segments = list(new.get("segments") or [])
        if len(segments) != combo.count():
            return False
        state["segments"] = segments
        combo.blockSignals(True)
        for index, entry in enumerate(segments):
            if combo.itemText(index) != entry["label"]:
                combo.setItemText(index, entry["label"])
        combo.blockSignals(False)
        keep = combo.currentIndex()
        show_segment(keep if 0 <= keep < len(segments) else 0)
        # 正文换了，旧的命中位置全部失效 —— 清掉，别让人点「下一个」跳到错的地方
        hits.clear()
        at["q"], at["i"] = "", -1
        hit_info.setText("")
        _clear_marks()
        if title_label.text() != new["title"]:
            title_label.setText(new["title"])
        return True

    wrapper._combo = combo
    wrapper._patch = _patch
    # 自检用：不点按钮也能跑一次搜索，并读回命中数与当前段
    wrapper._do_search = do_search
    wrapper._search_next = next_hit
    wrapper._search_hits = hits
    wrapper._search_box = search
    wrapper._search_info = hit_info
    return wrapper


class PageView(QWidget):
    """单页控件，**支持原地热更新**。

    每页只有**一个**外层滚动区（AutoHeightScrollArea + widgetResizable）：
    内容宿主声明 heightForWidth 后，滚动区会按当前宽度把宿主撑到「换行后的真实
    高度」——这是 desktop_app 果树页踩过的坑（hostForWidth 不声明时换行内容被压成
    视口高度、第二行直接消失），这里从第一版就按对的方式写。

    热更新的三级粒度（`apply()` 的返回值）：
    * `unchanged` —— 整页指纹没变，一个控件都不碰；
    * `patched`   —— 区块序列没变，逐块调 `_patch()` 就地改字（控件的选中/列宽/滚动位置全留着）；
      个别区块结构变了（行数、卡片数）也只重建**那一块**；
    * `rebuilt`   —— 区块序列都变了（少见），重建本页内容，但外层滚动区与滚动值仍保留。

    这一条是「不要每次更新都像重开程序」的关键：数据刷新**不碰**窗口、导航、页面控件本身。

    操作按钮（`actions` 区块）通过 `action_requested(dict)` 信号往上报：
    页面自己不预演、不发包、不写库 —— 只把「用户点了哪个按钮 + 行里选了什么」交出去，
    由 `Dashboard.on_action` 走操作层（`lover_actions`）那条统一的路。
    """

    action_requested = Signal(dict)

    def __init__(self, item: dict, parent=None, *, lazy: bool = False):
        super().__init__(parent)
        self.item: dict = dict(item)
        self._sig = page_signature(item)
        self._kinds: list[str] = []
        #: 控件建出来了没（`lazy=True` 时先只有外壳，切过去才建内容）
        self._built = not lazy
        #: 记下的内容比建出来的新（切过去时要补一次）
        self._dirty = lazy

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.scroll = AutoHeightScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        outer.addWidget(self.scroll)
        self.host = QWidget()
        self.scroll.setWidget(self.host)
        enable_height_for_width(self.host)

        self.body = QVBoxLayout(self.host)
        self.body.setContentsMargins(14, 12, 14, 14)
        self.body.setSpacing(12)
        self.lbl_title = _label(f"{item['group']} · {item['title']}", PAGE_TITLE_CSS)
        self.lbl_badge = _label(item["badge"], NOTE_CSS, wrap=False)
        title_row = QHBoxLayout()
        title_row.addWidget(self.lbl_title)
        title_row.addWidget(self.lbl_badge)
        title_row.addStretch(1)
        self.body.addLayout(title_row)

        self._blocks: list[QWidget] = []
        self._positions: list[int] = []
        if not lazy:
            for block in item.get("blocks") or []:
                self._add_block(block)
        self.body.addStretch(1)

    # ---- 懒加载（2026-11-26）----
    def defer(self, item: dict) -> str:
        """记下新内容，但**先不建控件**（这一页没打开）。

        为什么要它（实测）：一次「结构变了」的数据刷新会让 18 页同时重建 **128 个区块**，
        `addWidget` 4550 次 ≈ 2.3 秒，整段 **10.7 秒** —— 用户看到的就是「突然卡住十秒」。
        而其中绝大多数是**没打开的页**：没人看，建了纯属浪费。
        现在没打开的页只记内容（纯 Python，几十微秒），切过去时再 `materialize()`。
        """
        self.item = dict(item)
        self._sig = page_signature(item)
        self._dirty = True
        return "deferred"

    def materialize(self) -> str:
        """把「记下的内容」真正建成控件（切到这一页时调用）；已经建好就只打补丁。"""
        if not self._built:
            self._built = True
            self._dirty = False
            self.setUpdatesEnabled(False)
            try:
                return self._apply_locked(self.item, page_signature(self.item))
            finally:
                self.setUpdatesEnabled(True)
        if self._dirty:
            self._dirty = False
            # ⚠ 不能走 `apply()`：`defer()` 已经把 `_sig` 记成新签名了，`apply` 会认成
            # 「没变」直接返回 unchanged。这里直接进 `_apply_locked` 补这一次补丁。
            self.setUpdatesEnabled(False)
            try:
                return self._apply_locked(self.item, page_signature(self.item))
            finally:
                self.setUpdatesEnabled(True)
        return "unchanged"

    # ---- 内部：块的增删 ----
    def _wire(self, widget: QWidget) -> None:
        """把区块里的操作按钮接到本页的 `action_requested` 上（重建区块后也要重接）。"""
        hub = getattr(widget, "_hub", None)
        if hub is not None:
            hub.triggered.connect(self.action_requested.emit)

    def _add_block(self, block: dict) -> None:
        widget = build_block(block)
        if widget is None:
            return
        self._wire(widget)
        self.body.addWidget(widget)
        self._blocks.append(widget)
        self._positions.append(self.body.count() - 1)
        self._kinds.append(str(block.get("kind")))

    def _replace_block(self, index: int, widget: QWidget) -> None:
        old = self._blocks[index]
        position = self._positions[index]
        self._wire(widget)
        self.body.insertWidget(position, widget)
        self.body.removeWidget(old)
        old.hide()          # 先藏再脱离父级：否则 setParent(None) 会让它短暂变成一个顶窗
        old.setParent(None)
        old.deleteLater()
        self._blocks[index] = widget

    def _remove_all_blocks(self) -> None:
        for widget in self._blocks:
            self.body.removeWidget(widget)
            widget.hide()
            widget.setParent(None)
            widget.deleteLater()
        self._blocks, self._positions, self._kinds = [], [], []

    # ---- 滚动位置 ----
    def scroll_value(self) -> int:
        return int(self.scroll.verticalScrollBar().value())

    def set_scroll_value(self, value: int) -> None:
        # 内容变矮时 QScrollBar 会自行夹到最大值，这里不用手算
        self.scroll.verticalScrollBar().setValue(int(value))

    def refresh_layout(self) -> None:
        """内容改了之后让高度与滚动区间重新收敛（FlowHost 的换行高度要重算）。"""
        for host in self.findChildren(FlowHost):
            host.sync_height()
        self.scroll.sync_content_height()
        self.body.activate()
        self.host.updateGeometry()
        self._snapshot_hints()

    # ---- 「只改字、不重排」的护栏（2026-11-27）----
    def _snapshot_hints(self) -> None:
        """记下当前每个文字控件的 `sizeHint`（重排之后调一次）。

        倒计时每秒改的是「还剩 12:34」这种**定长文本**，字形宽度不变 → 不需要重排。
        但万一文本长度真的变了（「还剩 59 分」→「还剩 1 小时 2 分」），换行就可能变，
        必须重排。判断依据就是这张表：改完字逐个比 `sizeHint`，有一个变了就重排。

        ⚠ 页首的标题 / 角标**不算**：它们在一条 `QHBoxLayout`（带 stretch）里、
        不换行，也不参与页面高度 —— 但角标里的「34 块可收」每秒都在变，
        把它算进来会让「只改字」这条路永远判成「要重排」（实测就是这样失效的）。
        """
        skip = {id(self.lbl_title), id(self.lbl_badge)}
        labels = self.findChildren(QLabel)
        self._hint_labels = len(labels)
        self._hints = [(label, label.sizeHint()) for label in labels
                       if id(label) not in skip]

    def _hints_changed(self) -> bool:
        """改完字之后：有没有哪个文字控件「变宽/变高」了（= 必须重排）。"""
        hints = getattr(self, "_hints", None)
        labels = self.findChildren(QLabel)
        # 控件增删了（卡片行数变了）→ 必须重排
        if not hints or len(labels) != getattr(self, "_hint_labels", -1):
            return True
        for label, size in hints:
            if label.sizeHint() != size:
                return True
        return False

    # ---- 热更新入口 ----
    def apply(self, item: dict, *, layout: bool = True) -> str:
        """把新的页面计划**就地**应用进来；返回 `unchanged` / `patched` / `rebuilt`。

        `layout=False` 是给**倒计时每秒一拍**用的：只改字，改完比一遍 `sizeHint`，
        没变就不重排（实测整页重排要 30~50ms，而倒计时只是把「12:34」变成「12:33」）。

        ⚠ 整段关掉重绘再打开（`setUpdatesEnabled`）：热更新会连续改几十上百个控件，
        中间每一次 setText / setRowHeight 都触发一次局部重绘 —— 仓库页 5400+ 控件时
        就是肉眼可见的「闪一下 + 顿一下」。`finally` 里必定恢复，渲染抛异常也不会
        让页面永久不再刷新（自检有回归钉）。
        """
        signature = page_signature(item)
        if not self._built:               # 懒加载的页第一次真正渲染
            self.item = dict(item)
            self._sig = signature
            return self.materialize()
        if signature == self._sig:
            self.item = dict(item)
            return "unchanged"
        # ⚠ `layout=False`（倒计时拍）**不关重绘**：关掉再打开会让整个页面重新绘制一遍
        # （实测 37ms，比改字本身还贵）。它只动几个标签，Qt 自己在同一轮事件里就合并了。
        if layout:
            self.setUpdatesEnabled(False)
        try:
            return self._apply_locked(item, signature, layout=layout)
        finally:
            if layout:
                self.setUpdatesEnabled(True)

    def _apply_locked(self, item: dict, signature: str, *, layout: bool = True) -> str:
        """`apply()` 的实际工作（调用方已关掉重绘）。"""
        self.item = dict(item)
        self._sig = signature
        blocks = [block for block in item.get("blocks") or [] if block.get("kind") in BLOCK_BUILDERS]
        if self.lbl_title.text() != f"{item['group']} · {item['title']}":
            self.lbl_title.setText(f"{item['group']} · {item['title']}")
        if self.lbl_badge.text() != item["badge"]:
            self.lbl_badge.setText(item["badge"])

        scroll = self.scroll_value()
        kinds = [str(block.get("kind")) for block in blocks]
        if kinds != self._kinds:
            action = "rebuilt"
            self._remove_all_blocks()
            for block in blocks:
                self._add_block(block)
            self.refresh_layout()                 # 结构变了 → 必定重排
        else:
            action = "patched"
            structural = False
            for index, block in enumerate(blocks):
                patch = getattr(self._blocks[index], "_patch", None)
                if patch is not None and patch(block):
                    continue
                fresh = build_block(block)       # 结构变了 → 只重建这一块
                if fresh is not None:
                    self._replace_block(index, fresh)
                    structural = True
            # 只改字的那条路（`layout=False`）：sizeHint 没变就不必重排。
            if layout or structural or self._hints_changed():
                self.refresh_layout()
        self.set_scroll_value(scroll)
        return action


#: 区块 kind → 渲染函数。加新 kind 只改这张表 + 一个 `_make_*`。
BLOCK_BUILDERS = {"cards": _make_cards, "card": _make_card, "table": _make_table,
                  "kv": _make_kv, "raw": _make_raw, "note": _make_note,
                  "actions": _make_actions, "switches": _make_switches}
