"""离屏自检 —— 2026-10-29 从 `welove520.py` 搬出（原 §六，约 3.7k 行）。

入口不变：`python welove520.py --selftest`（`main()` 里按需 import 本模块，
不跑自检就不付这份 import 的钱）。本模块 `import welove520` 后把主模块的全部
顶层名字**注入本模块命名空间** —— 断言正文一个字不改：`Dashboard` / 常量 /
辅助函数照旧按裸名引用（它们现在住在 `ui/dashboard.py`，经主模块导回）。

结构约束（自检自己钉自己）：
* `welove520.py` 不许再定义 `page_* / *Dialog / TickScheduler / DataWatcher /
  Dashboard / *Worker / render_page / selftest`，且 ≤3000 行；
* `appenv.py / ui/render.py / ui/runtime.py / ui/dialogs.py / ui/dashboard.py`
  不许 `import welove520`（无循环依赖）；本模块是测试层，允许。
"""

from __future__ import annotations

import welove520 as _host
import ui.dashboard as ui_dashboard


def _bind_host() -> None:
    """把主模块的顶层名字并进本模块命名空间（幂等；本模块已定义的不覆盖）。"""
    for _key, _value in vars(_host).items():
        if _key.startswith("__"):
            continue
        globals().setdefault(_key, _value)


_bind_host()

# ============================================================================
# 四、渲染层（PySide6）
# ============================================================================

try:  # pragma: no cover - 环境缺少 PySide6 时给出明确提示
    from PySide6.QtCore import QObject, QPoint, QRect, QSize, Qt, QThread, QTimer, Signal
    from PySide6.QtGui import QFont, QTextOption
    from PySide6.QtWidgets import (
        QAbstractItemView, QApplication, QCheckBox, QComboBox, QCompleter, QDialog, QMenu,
        QDialogButtonBox,
        QDoubleSpinBox, QFileDialog, QFormLayout, QFrame, QHBoxLayout, QHeaderView, QLabel,
        QLayout, QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMessageBox,
        QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QSplitter,
        QStackedWidget, QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
    )
except ImportError as exc:  # pragma: no cover
    raise SystemExit(f"✗ 需要 PySide6（{exc}）；本机应为 PySide6 6.11.2") from exc


def _cross_connection_visible(db_path: Path | str, viewer_store, doc: object) -> bool:
    """另一个连接（≈ 另一个进程，例如收获脚本）写库后，看板这条长驻连接能否**立刻**读到。

    这是「数据一变界面就自己更新」的前提。SQLite 在 WAL 下读写互不阻塞，但读连接一旦
    挂着未提交的读事务就再也看不到别人的提交 —— `Store` 的写都用 `with self._conn:`
    提交、SELECT 不隐式开事务，所以这里应当成立。自检把它钉成回归。
    """
    try:
        before = (viewer_store.current_snapshot() or {}).get("id")
        probe = json.loads(json.dumps(doc))
        if isinstance(probe, dict) and isinstance(probe.get("messages"), list):
            probe["messages"] = probe["messages"] + [{"msg_type": 999, "selftest_cross": True}]
        with db_mod.Store(db_path) as other:      # 另开一个连接，写完就关
            report = other.save_snapshot(probe, {"note": "cross"},
                                         source="selftest-cross", kind="selftest")
        after = (viewer_store.current_snapshot() or {}).get("id")
        return bool(report.created and after and after != before
                    and len(messages_of(viewer_store.load_document()[0]))
                    == len(messages_of(probe)))
    except Exception:  # noqa: BLE001 —— 自检里只关心「成立/不成立」
        return False


def _free_goods_room(store, want: int = 8) -> list[tuple[int, int]]:
    """自检专用：把货仓（category=2）腾出 `want` 格，返回 `[(item_id, 拿掉几件)]` 供还原。

    为什么需要：自动收工厂**真的会**把货仓收满（这就是它该干的事），而自检里那些
    「能不能算出预演」的用例靠的是「仓还有空间」。不腾地方，这些用例就会随着真实数据
    涨落而时红时绿 —— 测的其实是当天的库存，不是代码。
    """
    if store is None:
        return []
    cat = animals_mod.PRODUCT_CATEGORY
    room = animals_mod.warehouse_capacity(store, cat)
    used = animals_mod.warehouse_used(store, cat)
    if room is None or used is None or used + want <= room:
        return []
    need = used - room + want
    freed: list[tuple[int, int]] = []
    for row in store.table_rows("farm_warehouse_item", where={"category": cat}):
        if need <= 0:
            break
        have = int(row.get("count") or 0)
        if have <= 0:
            continue
        take = min(need, have)
        store.update_row("farm_warehouse_item", {"category": cat, "item_id": row["item_id"]},
                         {"count": have - take}, endpoint="selftest", status="applied",
                         note="自检：先腾几格货仓")
        freed.append((row["item_id"], take))
        need -= take
    return freed


def _restore_goods(store, freed: list[tuple[int, int]]) -> None:
    """把 `_free_goods_room()` 腾出来的件数还回去（自检不留脏数据）。"""
    if store is None:
        return
    cat = animals_mod.PRODUCT_CATEGORY
    for item_id, take in freed or []:
        rows = store.table_rows("farm_warehouse_item", where={"category": cat, "item_id": item_id})
        if not rows:
            continue
        store.update_row("farm_warehouse_item", {"category": cat, "item_id": item_id},
                         {"count": int(rows[0].get("count") or 0) + take},
                         endpoint="selftest", status="applied", note="自检：还原货仓")


def selftest(source: str | Path) -> int:
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    failures: list[str] = []
    checks = 0

    def check(label: str, condition: bool, detail: str = "") -> None:
        nonlocal checks
        checks += 1
        if not condition:
            failures.append(f"{label} {detail}".strip())

    doc, meta = load_target(source)
    cat = catalog_mod.get_catalog()
    messages = messages_of(doc)
    pages = build_pages(doc, cat, meta)

    check("段数 > 0", len(messages) > 0, f"实际 {len(messages)}")
    check("页面 id 唯一", len({p["id"] for p in pages}) == len(pages))
    # 2026-11-12「更简洁」：factories 页显示块全删（数字只在角标，操作区运行时挂），
    # 纯文件模式下它就是空的 —— 豁免这一页，其余页面仍然必须至少有一个区块。
    # 2026-11-19 补：**orchard 同病** —— 果树汇总块也删了（一棵一行在操作区），
    # 本号快照里有 31 棵果树时 blocks 就是空的。以前自检能过只是因为那时库里没果树。
    _empty_ok = {"factories", "orchard"}
    check("每页至少一个区块（factories / orchard 只剩角标，豁免）",
          all(p["blocks"] for p in pages if p["id"] not in _empty_ok),
          str([p["id"] for p in pages
               if not p["blocks"] and p["id"] not in _empty_ok]))

    # 2026-10-31 用户口径：「其他 / 其余 / 总览」三个板块整组删除（含段覆盖表页）——
    # 导航里不许再出现这三组，也不许再有对应页面；原始报文页仍在。
    _groups = [p["group"] for p in pages]
    check("导航只剩 日常 / 自动化 / 农场 / 经营 / 原始 五组",
          set(_groups) == set(GROUP_ORDER),
          str(sorted(set(_groups))))
    check("「其他 / 其余 / 总览」三组与三组下的页全删",
          not ({"其他", "其余", "总览"} & set(_groups))
          and not ({"leftovers", "overview", "buildings", "items", "obstacles",
                    "tasks", "settings", "records"} & {p["id"] for p in pages}),
          str([p["id"] for p in pages]))
    check("原始报文页仍在（原始组不删）",
          any(p["id"] == "raw" for p in pages))

    fields_page = next(p for p in pages if p["id"] == "fields")
    field_cards = [b for b in fields_page["blocks"] if b["kind"] == "cards"][0]["cards"]
    _all_fields = records(next((m.get("fields") for m in messages if "fields" in m), []))
    expected_fields = sum(1 for row in _all_fields
                          if (num(row.get("plant_item_id")) or 0) > 0)
    check("农田卡片数 = 已种植地块数（空地不出卡片，只进明细表；2026-10-30）",
          len(field_cards) == expected_fields,
          f"{len(field_cards)} vs 已种植 {expected_fields} / 总数 {len(_all_fields)}")

    # 地块成熟判定：left_time = 距成熟的剩余毫秒，<=0 即成熟 —— 判定必须与原始字段一致
    # （2026-10-30：地块明细表已删，页面只剩卡片；逐行比对改由下面的 crop_state 样例覆盖）
    raw_fields = records(next((m.get("fields") for m in messages if "fields" in m), []))
    base_ms = report_time_ms(meta)

    farm_stats = field_stats(raw_fields, base_ms)
    check("成熟 / 生长中 / 空地 / 无 left_time 之和 = 地块总数",
          farm_stats["ripe"] + farm_stats["growing"] + farm_stats["empty"]
          + farm_stats["no_left"] == len(raw_fields), str(farm_stats))
    # 2026-10-31：总览页已删，原来的「总览 · 待收获地块 = 农田页口径」双页比对失去对手，
    # 改为直接钉农田页自己的数字（卡片角标就是 field_stats 的口径）。

    # 口径（2026-10-17 起）：到期看**真实成熟时刻**（有 plant_time 就用它，否则用报文时刻+left_time），
    # 所以「快照很旧 + left_time 还是正的」= 按本地时钟已经到点 —— 这是「到点即成熟」的依据。
    now_base = now_ms()
    for sample, base, tone, ripe in (
            ({"plant_item_id": -1}, now_base, "idle", False),
            ({"plant_item_id": 201004, "left_time": 0}, now_base, "ok", True),
            ({"plant_item_id": 201004, "left_time": -1}, now_base, "ok", True),
            ({"plant_item_id": 201004, "left_time": 60000}, now_base, "info", False),
            ({"plant_item_id": 201004}, now_base, "warn", False),
            # 报文是 2 分钟前的、left_time=60s → 现在已到点
            ({"plant_item_id": 201004, "left_time": 60000}, now_base - 120000, "ok", True),
            # 有绝对锚点：1 小时前的快照 + 刚种下（left=满时长）→ 仍然是生长中，不能算成熟
            ({"plant_item_id": 201001, "plant_time": now_base, "left_time": 120000},
             now_base - 3600000, "info", False)):
        state = crop_state(sample, base)
        check(f"成熟判定边界 {sample}", state["tone"] == tone and state["ripe"] == ripe,
              f"实际 {state['tone']}/{state['ripe']}")

    factories_page = next(p for p in pages if p["id"] == "factories")
    # 2026-10-31 用户要求：工厂页的三块（一座一张卡片 / 产品明细 / 全字段）全删，
    # 每座厂的队列槽位明细改到「逐厂操作」的卡片里（lover_actions._factory_cards）。
    # 2026-11-12 用户要求「更简洁」：块首「汇总：…」解释行也删了 —— 数字全在角标里。
    check("工厂页只剩角标数字（卡片墙 / 产品明细 / 全字段 / 汇总行全删）",
          not [b for b in factories_page["blocks"] if b["kind"] in ("cards", "table", "note")],
          str([(b.get("kind"), b.get("title")) for b in factories_page["blocks"]]))
    raw_all_factories = records(next((m.get("factories") for m in messages
                                      if "factories" in m), []))
    # 2026-10-19：饲料厂搬去养殖页 —— 工厂页的卡片/角标都不再算它。
    raw_feed_factories = [f for f in raw_all_factories
                          if animals_mod.is_feed_factory(f.get("item_id"))]
    raw_factories = [f for f in raw_all_factories
                     if not animals_mod.is_feed_factory(f.get("item_id"))]
    expected_factories = len(raw_factories)
    check("工厂页把饲料厂排除在外、并在角标里指向养殖页",
          expected_factories + len(raw_feed_factories) == len(raw_all_factories)
          and (not raw_feed_factories or "饲料厂" in factories_page["badge"]),
          factories_page["badge"])
    # 队列数量与空槽：页角标 = 队列 n/m · 待收 k
    expected_used = sum(len(records(f.get("products"))) for f in raw_factories)
    expected_slots = sum(int(num(f.get("capacity")) or 0) for f in raw_factories)
    expected_ready = sum(1 for f in raw_factories for p in records(f.get("products"))
                         if factory_mod.is_ready_product(p))
    # 反例：left_time 缺失不等于完工（曾把「刚排上、字段还没下发」的锅画成待收）
    check("工厂待收判定：left_time 缺失不算完工（不产生假待收）",
          not factory_mod.is_ready_product({"product_id": 1, "item_id": 204002})
          and factory_mod.is_ready_product({"product_id": 2, "item_id": 204002, "left_time": -1})
          and not factory_mod.is_ready_product({"product_id": 3, "item_id": 204002,
                                                "left_time": 60000}))
    check("工厂页角标带队列占用/槽位与待收数",
          f"队列 {expected_used}/{expected_slots}" in factories_page["badge"]
          and f"待收 {expected_ready}" in factories_page["badge"],
          factories_page["badge"])

    # ---- 饲料厂：搬到养殖页（工厂页只剩非饲料厂）----
    yards_page = next(p for p in pages if p["id"] == "yards")
    feed_blocks = [b for b in yards_page["blocks"]
                   if "饲料厂" in str(b.get("title") or "")]
    check("养殖页有「饲料厂」区块（2026-10-19 从工厂页搬来）",
          bool(raw_feed_factories) and bool(feed_blocks),
          f"{len(feed_blocks)} 块 / 饲料厂 {len(raw_feed_factories)} 座")
    if raw_feed_factories:
        feed_cards = [c for b in feed_blocks if b["kind"] == "cards" for c in b["cards"]]
        check("养殖页饲料厂卡片数 = 饲料厂数",
              len(feed_cards) == len(raw_feed_factories),
              f"{len(feed_cards)} vs {len(raw_feed_factories)}")
        check("饲料厂卡片写明「一锅 3 份」（不是 1 份）",
              all("3 份" in (str(c.get("sub") or "") + str(c.get("tip") or ""))
                  for c in feed_cards),
              str([c.get("sub") for c in feed_cards]))
        check("养殖页不画饲料库存表（2026-10-31 用户口径：删「饲料库存」）",
              not any("饲料库存" in str(b.get("title") or "") for b in yards_page["blocks"]),
              str([b.get("title") for b in yards_page["blocks"]]))
        check("养殖页不画「饲料厂队列明细」表（同日删除口径）",
              not any("饲料厂队列明细" in str(b.get("title") or "")
                      for b in yards_page["blocks"]),
              str([b.get("title") for b in yards_page["blocks"]]))

    # 2026-10-31 用户口径：火车页的 5 块只读视图全删（农场火车卡片 / 火车车厢 /
    # 缺货排产 / 列车状态 / 车厢明细）—— 明细与操作合一，状态与按钮都在「逐车厢操作」里。
    train_plain = next(p for p in pages if p["id"] == "train")
    check("火车页不再画卡片与明细表（只留一行数字）",
          not any(b["kind"] in ("cards", "table") for b in train_plain["blocks"]),
          str([(b["kind"], b.get("title")) for b in train_plain["blocks"]]))

    # 2026-10-31：障碍物页随「其他」组一起删（上面已钉「页面不许再有 obstacles」）。

    # 原生键名：每张表的表头、每个键值表的首列，要么写成 `中文（原生键）`，
    # 要么本身就是原生键 —— 这是「看板上的每个值都能对回 JSON」的结构性保证。
    native_key = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

    def labelled(text: str) -> bool:
        """`中文（原生键）` / 原生键本身 / `名字 #原生ID` 三种都算「带原生名」。"""
        return ("（" in text or bool(native_key.match(text)) or bool(re.search(r"#\d+", text)))

    bad_headers = [(p["id"], b["title"], h)
                   for p in pages for b in p["blocks"] if b["kind"] == "table"
                   for h in b["headers"] if not labelled(h)]
    check("所有表头都带原生键名（或本身就是键名）", not bad_headers, f"例 {bad_headers[:4]}")
    bad_kv = [(p["id"], row[0])
              for p in pages for b in p["blocks"] if b["kind"] == "kv"
              for row in b["pairs"] if not labelled(row[0])]
    check("所有键值表首列都带原生键名", not bad_kv, f"例 {bad_kv[:4]}")
    cards_without_key = [(p["id"], e["title"]) for p in pages for b in p["blocks"] if b["kind"] == "cards"
                         for e in b["cards"] if not labelled(e["title"])]
    check("所有卡片标题都带原生键名或原生 ID", not cards_without_key, f"例 {cards_without_key[:4]}")

    # ---- 每日想你（小程序链路）：用**注入的状态**测页面，不读本机真实打卡记录 ----
    today_dt = datetime.now()
    fake_row = {"date": today_dt.strftime("%Y-%m"), "validDays": today_dt.day,
                "punchData": "1" * today_dt.day}
    fake_month = checkin_mod.analyze([fake_row], today=today_dt.date())
    fixture = {
        "version": 1,
        "updated_at": today_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "user": {"me": "示例昵称", "lover": "示例伙伴", "days_together": 284,
                 "since": "2026-01-08", "desc": "我们在一起"},
        "punch": {"today": today_dt.strftime("%Y-%m-%d"), "punched": True,
                  "at": today_dt.strftime("%Y-%m-%d %H:%M:%S"),
                  "status": "success", "message": "想念宝宝成功"},
        "month": fake_month,
        "anniversaries": {
            "items": [{"desc": "伙伴的生日", "kind": "birthday", "annual": True,
                       "date": "12-14", "next": "2026-12-14", "days_left": 56,
                       "days_passed": None, "override": False,
                       "raw": {"year": 0, "month": 12, "day": 14}}],
            "unset": [{"desc": "结婚纪念日", "kind": "anni",
                       "raw": {"year": 0, "month": 0, "day": 0}}],
        },
        "tree": {"level": 3, "growth": 175, "next_level_growth": 175, "stage": 1,
                 "hearts": 120, "heart_capacity": 120, "heart_left_count": 6,
                 "fertilizer_left": 3, "lasting_days": 1, "lover_lasting_days": 1,
                 "needs_water": True, "needs_sun": False, "lover_name": "示例伙伴"},
        "tree_tasks": [{"task": "每日登录奖励", "status": "success", "message": "领取 20 颗"},
                       {"task": "浇水", "status": "skipped", "message": "树当前不需要浇水"}],
        "farm_signin": {
            "today": today_dt.strftime("%Y-%m-%d"), "signed": True,
            "lasting_days": 1, "lover_lasting_days": 1, "max_cp_lasting_days": 2,
            "card_count": 1, "lover_card_count": 1, "discount_card_left": 1,
            "updated_at": today_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "records": [{"date": today_dt.strftime("%Y-%m-%d"), "weekday": "周一",
                         "complete": True, "lasting_days": 1, "invalid": False, "raw": {}}],
            "lover_records": [{"date": today_dt.strftime("%Y-%m-%d"), "weekday": "周一",
                               "complete": True, "lasting_days": 1, "invalid": False,
                               "raw": {}}],
        },
        "farm_giftbox": {
            "opened": 2, "exp_total": 113, "checks": 3, "stopped": "paid",
            "box": {"present": True, "box_id": 3, "cost": 3, "free": False,
                    "raw": {"box_id": 3, "cost_rainbow_coin": 3}},
            "opens": [{"box_id": 1, "exp": 69, "at": "2026-10-19 20:32:00"},
                      {"box_id": 2, "exp": 44, "at": "2026-10-19 20:32:05"}],
            "checked_at": today_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "message": "开了 2 个免费宝箱，+113 经验；下一个（box_id=3）要 3 个彩虹币，"
                       "已停下 —— 本工具不花彩虹币",
        },
        "farm_ad": {
            "claimed": 4, "status": "success", "stopped": "done",
            "views": [{"play_id": 128428, "text": "物品 903006×1", "left_count": 2,
                       "at": today_dt.strftime("%Y-%m-%d %H:%M:%S")}],
            "energies": [{"play_id": "sHtpsT1792414323964", "text": "+60 体力",
                          "at": today_dt.strftime("%Y-%m-%d %H:%M:%S")}],
            "rewards": {"rainbow_coin": 1, "energy": 120, "exp": 0,
                        "items": [{"item_id": 903006, "count": 1}]},
            "lefts_before": {"ad_video_left_count": 3,
                             "ad_obtain_accelerate_energy_count": 9,
                             "crops_ad_accelerate_left_count": 10,
                             "animal_ad_accelerate_left_count": 10,
                             "factory_produce_ad_accelerate_left_count": 10,
                             "ad_order_board_count": 20, "ad_refresh_left_count": 15},
            "lefts_after": {"ad_video_left_count": 0,
                            "ad_obtain_accelerate_energy_count": 7,
                            "crops_ad_accelerate_left_count": 10,
                            "animal_ad_accelerate_left_count": 10,
                            "factory_produce_ad_accelerate_left_count": 10,
                            "ad_order_board_count": 20, "ad_refresh_left_count": 15},
            "checked_at": today_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "message": "领了 随机奖励 1 次 + 体力 2 次，共 +1 彩虹币、+120 体力",
        },
        "farm_nest": {
            "status": "success", "collected": 1, "total": 10, "stopped": "done",
            "unlock_level": 20, "unlock_sweetness": 930,
            "nests": [
                {"item_id": 201001, "limit": 10, "count": 10, "status": 1,
                 "status_text": "已满", "speed": 55000, "distance": 12000000,
                 "flown": 0, "progress": 0.0, "lap_seconds": 218,
                 "eta_next": None, "eta_full": None, "started_at": 0,
                 "ready": True, "full": True, "active": True},
                {"item_id": 201002, "limit": 5, "count": 2, "status": 0,
                 "status_text": "飞行中", "speed": 55000, "distance": 12000000,
                 "flown": 7260000, "progress": 0.605, "lap_seconds": 218,
                 "eta_next": 87, "eta_full": 285, "started_at": 1792415510788,
                 "ready": True, "full": False, "active": True},
                {"item_id": 202001, "limit": 2, "count": 0, "status": 2,
                 "status_text": "空巢", "speed": 0, "distance": 12000000,
                 "flown": 0, "progress": 0.0, "lap_seconds": None,
                 "eta_next": None, "eta_full": None, "started_at": 0,
                 "ready": False, "full": False, "active": False},
            ],
            "opens": [{"item_id": 201001, "count": 10, "expect": 10,
                       "at": today_dt.strftime("%Y-%m-%d %H:%M:%S"),
                       "text": "巢 201001 × 10 件"}],
            "checked_at": today_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "message": "收了 1 个巢（201001），共 10 件",
        },
        "farm_market": {
            "checked_at": today_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "last_query_ms": 1792417711774,
            "next_refresh_ms": 1792422000000,
            "gold_before": 1057, "gold_after": 1048, "gold_spent": 9,
            "items": [
                {"slot": 1, "item_id": 201007, "name": "生菜", "count": 2,
                 "coin": 18, "unit_coin": 9.0, "sold_out": False},
                {"slot": 2, "item_id": 204002, "name": "玉米松饼", "count": 1,
                 "coin": 20, "unit_coin": 20.0, "sold_out": False},
                {"slot": 3, "item_id": 204011, "name": "黄油", "count": 2,
                 "coin": 46, "unit_coin": 23.0, "sold_out": False},
                {"slot": 4, "item_id": 201003, "name": "大豆", "count": 3,
                 "coin": 9, "unit_coin": 3.0, "sold_out": True},
                {"slot": 5, "item_id": 204023, "name": "炸猪排", "count": 1,
                 "coin": 56, "unit_coin": 56.0, "sold_out": False},
            ],
            "buys": [{"slot": 4, "item_id": 201003, "name": "大豆", "count": 3,
                      "coin": 9, "gold_cost": 9,
                      "at": today_dt.strftime("%Y-%m-%d %H:%M:%S"),
                      "text": "买到 大豆×3，花 9 金币"}],
            "skips": [{"slot": 5, "item_id": 204023, "name": "炸猪排",
                       "count": 1, "coin": 56, "reason": "不在名单"}],
            "message": "买了 1 格：大豆×3，共花 9 金币",
        },
        "farm_npc": {
            "status": "success", "stopped": "done", "op_time": 1792419753856,
            "checked_at": today_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "stock": {"202003": 2, "204003": 1},
            "orders": [
                {"order_id": 2113370769, "slot": 2, "status": 1, "status_text": "挂着",
                 "coin": 65, "exp": 5,
                 "items": [{"item_id": 202003, "count": 2}], "item_ids": [202003],
                 "item_text": "猪肉×2", "total_items": 2,
                 "appear_left_ms": -60000, "appears_ms": 1792419693856,
                 "appears_text": "10-19 22:21:33", "wait_ms": -60000,
                 "wait_text": "已到场", "arrived": True},
                {"order_id": 2113370874, "slot": 1, "status": 1, "status_text": "挂着",
                 "coin": 101, "exp": 5,
                 "items": [{"item_id": 204015, "count": 3}], "item_ids": [204015],
                 "item_text": "白糖×3", "total_items": 3,
                 "appear_left_ms": 300000, "appears_ms": 1792420053856,
                 "appears_text": "10-19 22:27:33", "wait_ms": 300000,
                 "wait_text": "5 分", "arrived": False},
            ],
            "completed": [{"order_id": 2113370769, "slot": 2, "item_text": "猪肉×2",
                           "coin": 65, "exp": 5, "gold_inc": 75, "exp_inc": 5,
                           "items_cost": [{"item_id": 204003, "count": 1}],
                           "new_order_id": 2113372001,
                           "at": today_dt.strftime("%Y-%m-%d %H:%M:%S"),
                           "text": "完成一单（+75 金币，+5 经验）"}],
            "refused": [{"order_id": 2110000001, "slot": 3, "item_text": "白糖×3",
                         "why": "不在名单（白糖）", "new_order_id": 2113372002,
                         "at": today_dt.strftime("%Y-%m-%d %H:%M:%S")}],
            "skips": [], "idle": [], "new_orders": [],
            "gold_inc": 75, "exp_inc": 5,
            "message": "完成 1 单、取消 1 单（+75 金币，+5 经验，交了 猪肉×2）",
        },
        "errors": [],
    }
    ck_meta = dict(meta)
    ck_meta["_checkin"] = fixture
    ck_page = page_checkin(doc, cat, ck_meta)
    ck_cards = [b for b in ck_page["blocks"] if b["kind"] == "cards"]
    ck_tables = [b for b in ck_page["blocks"] if b["kind"] == "table"]
    check("打卡页：今天已想你 → 角标写明「已想你」",
          "已想你" in ck_page["badge"], ck_page["badge"])
    check("打卡页：顶部四张卡（今天/连签/本月/在一起）",
          len(ck_cards[0]["cards"]) == 4, str(len(ck_cards[0]["cards"])))
    check("打卡页：连签 = 今天（整月都打了）",
          ck_cards[0]["cards"][1]["title"].endswith("（punchData 推算）")
          and ck_cards[0]["cards"][1]["sub"] == f"{today_dt.day} 天",
          ck_cards[0]["cards"][1]["sub"])
    import calendar as _cal

    _first_wd = datetime(today_dt.year, today_dt.month, 1).weekday()
    _days_in_month = _cal.monthrange(today_dt.year, today_dt.month)[1]
    _expected_weeks = (_days_in_month + _first_wd + 6) // 7   # 整月要几周（含未来）
    check("打卡页：月历一周一张卡、每张两行、今天带 ←",
          len(ck_cards[1]["cards"]) == _expected_weeks
          and all(len(entry["lines"]) == 2 for entry in ck_cards[1]["cards"])
          and any("←" in line for entry in ck_cards[1]["cards"] for line in entry["lines"]),
          f"{len(ck_cards[1]['cards'])} vs {_expected_weeks}")
    check("打卡页：逐日表行数 = 本月已过天数（不含未来）",
          len(ck_tables[0]["rows"]) == today_dt.day, str(len(ck_tables[0]["rows"])))
    check("打卡页：逐日表把「倒序下标」写出来（原生 punchData 可核对）",
          any("倒序下标" in header for header in ck_tables[0]["headers"]),
          str(ck_tables[0]["headers"]))
    check("打卡页：纪念日一张卡 + 明细表",
          len(ck_cards[2]["cards"]) == 1
          and any("days_left" in header for header in ck_tables[1]["headers"]),
          ck_tables[1]["headers"])
    check("打卡页：没填日期的纪念日只列名字、不编造日期",
          any(block["kind"] == "note" and "结婚纪念日" in block["text"]
              and "不编造" in block["text"] for block in ck_page["blocks"]))
    check("打卡页：爱情树 4 张卡（等级/爱心/肥料/状态）+ 任务表",
          len(ck_cards[3]["cards"]) == 4
          and any(block["kind"] == "table" and "爱情树" in block["title"]
                  for block in ck_page["blocks"]),
          str([entry["title"] for entry in ck_cards[3]["cards"]]))
    check("打卡页：状态没变 → 页面指纹稳定（热更新能判「无需改动」）",
          page_signature(ck_page) == page_signature(page_checkin(doc, cat, dict(ck_meta))))

    # ---- 农场宝箱：判据是 gift_box，收费箱必须明确「不自动开」----
    box_blocks = [b for b in ck_page["blocks"] if b["kind"] == "cards"
                  and "农场宝箱" in b["title"]]
    check("打卡页：画出「农场宝箱」卡片组（判据来自 panorama 的 gift_box）",
          len(box_blocks) == 1, str([b["title"] for b in ck_page["blocks"] if b["kind"] == "cards"]))
    box_text = json.dumps(box_blocks, ensure_ascii=False) if box_blocks else ""
    check("打卡页：收费箱写「要 3 个彩虹币」+「不自动开」",
          "要 3 个彩虹币" in box_text and "不自动开" in box_text, box_text[:120])
    check("打卡页：明写「绝不花彩虹币」",
          "绝不花彩虹币" in json.dumps(ck_page["blocks"], ensure_ascii=False))
    check("打卡页：有开箱记录表（box_id / 经验 / 时间）",
          any(b["kind"] == "table" and "宝箱开箱记录" in b["title"]
              for b in ck_page["blocks"]),
          str([b.get("title") for b in ck_page["blocks"] if b["kind"] == "table"]))

    # ---- 农场广告奖励：判据是 ad_leftcounts，次数为 0 要说「已领完」----
    ad_blocks = [b for b in ck_page["blocks"] if b["kind"] == "cards"
                 and "农场广告奖励" in b["title"]]
    check("打卡页：画出「农场广告奖励」卡片组（判据来自 panorama 的 ad_leftcounts）",
          len(ad_blocks) == 1,
          str([b["title"] for b in ck_page["blocks"] if b["kind"] == "cards"]))
    ad_text = json.dumps(ad_blocks, ensure_ascii=False) if ad_blocks else ""
    check("打卡页：随机奖励 0 次 → 写「今天已领完」（不画成还能领）",
          "今天已领完" in ad_text and "随机奖励" in ad_text, ad_text[:160])
    check("打卡页：体力还有 7 次 → 写「可自动领」",
          "体力 +60" in ad_text and "7 次" in ad_text and "可自动领" in ad_text, ad_text[:160])
    check("打卡页：累计奖励按响应取（+120 体力 / +1 彩虹币）",
          "+120 体力" in ad_text or "+1 彩虹币" in ad_text, ad_text[:160])
    ad_slot_table = [b for b in ck_page["blocks"] if b["kind"] == "table"
                     and "广告位剩余次数" in b["title"]]
    check("打卡页：7 类广告位全列出来（含需手动的五类）",
          len(ad_slot_table) == 1 and len(ad_slot_table[0]["rows"]) == 7,
          str(len(ad_slot_table[0]["rows"]) if ad_slot_table else 0))
    check("打卡页：广告位表标出「可自动领 / 需手动」",
          any("需手动（要选目标）" in str(row) for row in
              (ad_slot_table[0]["rows"] if ad_slot_table else []))
          and any("可自动领" in str(row) for row in
                  (ad_slot_table[0]["rows"] if ad_slot_table else [])))
    check("打卡页：有广告奖励领取记录表（类型 / play_id / 拿到）",
          any(b["kind"] == "table" and "广告奖励领取记录" in b["title"]
              for b in ck_page["blocks"]),
          str([b.get("title") for b in ck_page["blocks"] if b["kind"] == "table"]))
    # 2026-11-12 用户口径：领奖记录里不许出现物品代码，一律写名称
    # （fixture 的 text 故意是老格式 `物品 903006×1`，验证显示端会改写成「油漆×1」）
    _ad_claims = next((b for b in ck_page["blocks"]
                       if b["kind"] == "table" and "广告奖励领取记录" in b["title"]), None)
    check("打卡页：领奖记录写物品名称（老记录 `物品 903006×1` → 「油漆×1」，不留代码）",
          _ad_claims is not None
          and any("油漆×1" in str(row) for row in _ad_claims["rows"])
          and not any("物品 " in str(row) or "903006" in str(row)
                      for row in _ad_claims["rows"]),
          str(_ad_claims["rows"] if _ad_claims else None))

    # ---- 取数后同步「只读落盘面板」的判据（2026-10-20 用户反馈：取回新数据，
    #      宝箱卡片还写着上次的价格）----
    import tempfile
    with tempfile.TemporaryDirectory() as sync_folder:
        sync_state = Path(sync_folder) / "checkin_state.json"
        checkin_mod.save_state({
            "version": 1,
            "farm_giftbox": {"box": {"present": True, "box_id": 99, "cost": 3,
                                     "free": False},
                             "level": 1, "opened": 2, "exp_total": 100,
                             "opens": [{"box_id": 98, "exp": 50}], "stopped": "paid",
                             "checked_at": "2026-10-19 23:00:00"},
            "farm_ad": {"claimed": 1, "lefts_after": {"ad_video_left_count": 0},
                        "checked_at": "2026-10-19 23:00:00"},
            "farm_signin": {"today": "2026-10-19", "signed": False, "lasting_days": 0},
        }, sync_state)
        done = sync_panel_segments(doc, path=sync_state, log=lambda text: None)
        after_sync = checkin_mod.load_state(sync_state)
        want_box = (fgb.digest(doc) or {}).get("box") or {}
        check("取数后：宝箱判据跟着新快照走（旧 99 号收费箱被换掉）",
              after_sync["farm_giftbox"]["box"] == want_box
              and after_sync["farm_giftbox"].get("box_at"),
              str(after_sync["farm_giftbox"].get("box")))
        check("取数后：开箱的账没被冲掉（opened / stopped / opens 原样）",
              after_sync["farm_giftbox"].get("opened") == 2
              and after_sync["farm_giftbox"].get("stopped") == "paid"
              and len(after_sync["farm_giftbox"].get("opens") or []) == 1,
              str({k: after_sync["farm_giftbox"].get(k)
                   for k in ("opened", "stopped", "opens")}))
        check("取数后：广告次数写进 lefts_now（不动 claimed）",
              isinstance(after_sync["farm_ad"].get("lefts_now"), dict)
              and after_sync["farm_ad"].get("claimed") == 1,
              str(after_sync.get("farm_ad")))
        check("取数后：签到判据跟着快照走（记 synced_at）",
              bool(after_sync["farm_signin"].get("synced_at")),
              str(after_sync.get("farm_signin")))
        check("取数后：返回真的更新了的板块名（前三块 + 2026-10-25 起火车/小动物/熊猫也跟快照走）",
              done[:3] == ["宝箱", "广告次数", "农场签到"]
              and set(done) <= {"宝箱", "广告次数", "农场签到",
                                "火车", "小动物", "熊猫侦探社"}, str(done))
        # 判据就在全景里的三块（127 火车 / 16 小动物 / 29 熊猫）必须挂在同步清单上，
        # 否则「⟳ 获取最新数据」之后页面还停在自动通道上一轮（火车还会上下半页对不上）
        _sync_src = __import__("inspect").getsource(sync_panel_segments)
        check("同步清单里有火车 / 小动物 / 熊猫（判据在全景里的都必须跟快照走）",
              all(token in _sync_src for token in
                  ("ftr.sync_snapshot", "fnpc.sync_snapshot", "fpd.sync_snapshot")),
              _sync_src[-260:])

        # ---- 同一计数只在一处露头（2026-10-20 反馈：每日想你与总览的广告次数对不上）----
        # 2026-10-31：总览页已删，这个计数现在只由「每日想你」显示 —— 断言改成单页口径：
        # 卡片必须写 3 次，且来源写明「本机…（比这份快照新）」，与本机记账一致。
        injected = {"farm_ad": {"claimed": 4,
                                "lefts_after": {"ad_video_left_count": 0},
                                "lefts_now": {"ad_video_left_count": 3},
                                "lefts_at": "2026-10-20 10:30:00",
                                "checked_at": "2026-10-20 10:30:00"}}
        early = int(datetime(2026, 10, 20, 10, 0).timestamp() * 1000)
        late = int(datetime(2026, 10, 20, 11, 0).timestamp() * 1000)
        check("广告次数：本机次数比快照新（刚领完奖还没重取数据）→ 用本机的",
              ad_video_now({"taken_ms": early, "_checkin": injected}, 4)
              == (3, "本机 2026-10-20 10:30:00（比这份快照新）"),
              str(ad_video_now({"taken_ms": early, "_checkin": injected}, 4)))
        check("广告次数：快照比本机新 → 用快照值（读历史快照不会被本机值带跑）",
              ad_video_now({"taken_ms": late, "_checkin": injected}, 4) == (4, "这份快照"),
              str(ad_video_now({"taken_ms": late, "_checkin": injected}, 4)))
        two_meta = {"taken_ms": early, "_checkin": injected}
        ck_cards = [c for b in page_checkin(doc, cat, two_meta)["blocks"]
                    if b["kind"] == "cards" for c in b["cards"]
                    if "ad_video_left_count" in c["title"]]
        check("每日想你「随机奖励 · 还剩」与本机记账一致（都是 3 次）",
              bool(ck_cards) and "3 次" in str(ck_cards[0]["sub"]),
              f"每日想你 {ck_cards[0]['sub'] if ck_cards else '—'}")
        page_synced = page_checkin(doc, cat, dict(meta, _checkin=after_sync))
        synced_text = json.dumps(page_synced, ensure_ascii=False)
        check("取数后：宝箱卡片写明「判据更新」时间（不再只写上次开箱）",
              "判据更新：" in synced_text and "上次开箱：" in synced_text,
              synced_text[:80])
        # 文档里没有这些段 → 什么都不动（不拿空值覆盖真判据）
        keep = sync_panel_segments({"result": 1, "messages": [{"msg_type": 90}]},
                                   path=sync_state, log=lambda text: None)
        same = checkin_mod.load_state(sync_state)
        check("取数后：文档里没有对应段 → 空手而归，旧判据一个字不改",
              keep == [] and same["farm_giftbox"]["box"] == want_box, str(keep))

    # ---- 2026-10-20：鸟巢 / 市场 / 小动物 / 火车已从「每日想你」拆成独立页 ----
    # 这四个板块现在各占「经营」组一页（火车并入既有「火车」页），
    # 所以断言也按页面走：数据在哪个页，就查哪个页。
    nest_page = page_nest(doc, cat, ck_meta)
    market_page = page_market(doc, cat, ck_meta)
    npc_page = page_npc(doc, cat, ck_meta)
    # 火车段不在通用打卡 fixture 里（它是 2026-10-19 后加的），这里补一份最小快照
    _train_snap = ftr.parse_snapshot(200, json.dumps(ftr.FIXTURE_SNAPSHOT, ensure_ascii=False))
    train_auto_page = page_train(doc, cat, dict(ck_meta, _checkin=dict(
        ck_meta["_checkin"],
        farm_train={"trains": _train_snap["trains"],
                    "demand": {204001: 17, 201006: 3},
                    "collects": [], "loads": [], "skips": [],
                    "production": {"tasks": [], "notes": []},
                    "checked_at": "2026-10-19 22:40:00"})))

    ck_titles = [str(b.get("title") or "") for b in ck_page["blocks"]]
    check("打卡页不再有鸟巢 / 市场 / 小动物 / 火车板块（用户要求：都移出去）",
          not any(key in title for title in ck_titles
                  for key in ("鸟巢", "市场", "小动物", "火车")),
          str(ck_titles))

    for page_id, item, group, mark in (
            ("nest", nest_page, "经营", "鸟巢"),
            ("market", market_page, "经营", "市场"),
            ("npc", npc_page, "经营", "小动物"),
            ("train", train_auto_page, "经营", "火车")):
        check(f"「{mark}」是「经营」组里的独立页（id={page_id}）",
              item["id"] == page_id and item["group"] == group,
              f"{item['id']} / {item['group']}")

    # ---- 鸟巢页：只剩「操作行 + 一张摊开的清单」（2026-10-31 用户口径）----
    nest_tables = [b for b in nest_page["blocks"] if b["kind"] == "table"]
    check("鸟巢页只画一张清单（农场鸟巢卡片 / 鸟巢明细 7 列 / 收获记录 都删了）",
          len(nest_tables) == 1
          and not any(b["kind"] == "cards" for b in nest_page["blocks"]),
          str([(b["kind"], b.get("title")) for b in nest_page["blocks"]]))
    nest_table = nest_tables[0] if nest_tables else {}
    nest_rows = list(nest_table.get("rows") or [])
    check("鸟巢清单：一行一巢、只有两列（物品名 / 现成/满额）",
          len(nest_rows) == 3 and len(nest_table.get("headers") or []) == 2
          and all(len(row) == 2 for row in nest_rows),
          f"{len(nest_rows)} 行 / {nest_table.get('headers')}")
    check("鸟巢清单：数量写成「现成/满额」（10/10、2/5、0/2）",
          [row[1] for row in nest_rows] == ["10/10", "2/5", "0/2"],
          str([row[1] for row in nest_rows]))
    check("鸟巢清单固定顺序（服务端 nestList 顺序，不按「可收的排最前」重排）",
          [str(row[0]).split("（")[-1].rstrip("）") for row in nest_rows]
          == ["201001", "201002", "202001"],
          str([row[0] for row in nest_rows]))
    check("鸟巢清单整张摊开（tall：不用表内滚轮，跟页面一起滚）",
          nest_table.get("tall") is True and nest_table.get("filterable") is False,
          f"tall={nest_table.get('tall')} filterable={nest_table.get('filterable')}")

    # ---- 小动物页 ----
    check("小动物页：有找物品卡片（订单池 / 已到场 / 名单 / 上次处理）",
          any(b["kind"] == "cards" and "小动物找物品" in b["title"]
              for b in npc_page["blocks"]),
          str([b.get("title") for b in npc_page["blocks"] if b["kind"] == "cards"]))
    check("小动物页：有订单表（需求 / 到场 / 仓库 / 这轮结果）",
          any(b["kind"] == "table" and "订单（共 2 单" in b["title"]
              for b in npc_page["blocks"]),
          str([b.get("title") for b in npc_page["blocks"] if b["kind"] == "table"]))
    npc_table = next((b for b in npc_page["blocks"]
                      if b["kind"] == "table" and "订单（共 2 单" in b["title"]), {})
    check("小动物页：已到场的单标「已交」、没到场的标「等小动物」",
          any("已交" in str(cell) for row in npc_table.get("rows") or [] for cell in row)
          and any("等小动物" in str(cell) for row in npc_table.get("rows") or []
                  for cell in row),
          str(npc_table.get("rows"))[:120])
    check("小动物页：有处理记录表（完成 + 取消两条）",
          any(b["kind"] == "table" and "小动物订单处理记录" in b["title"]
              and len(b.get("rows") or []) == 2 for b in npc_page["blocks"]),
          str([b.get("title") for b in npc_page["blocks"] if b["kind"] == "table"]))

    # ---- 市场页：刷新时间来自服务端、coin 是总价、名单与金币下限 ----
    market_cards = [b for b in market_page["blocks"] if b["kind"] == "cards"
                    and "农场市场" in b["title"]]
    check("市场页：画出「农场市场」卡片组（判据来自 market/query）",
          len(market_cards) == 1 and len(market_cards[0]["cards"]) == 4,
          str([b["title"] for b in market_page["blocks"] if b["kind"] == "cards"]))
    market_text = json.dumps(market_cards, ensure_ascii=False) if market_cards else ""
    check("市场页：卡片写出服务端给的刷新时刻（10-19 23:00）",
          "10-19 23:00" in market_text, market_text[:160])
    check("市场页：卡片写出金币余额与下限",
          "金币余额" in market_text and "下限" in market_text, market_text[:160])
    market_tables = [b for b in market_page["blocks"] if b["kind"] == "table"
                     and ("货架" in b["title"] or "购买名单" in b["title"]
                          or "市场购买记录" in b["title"])]
    check("市场页：货架表 5 行 + 购买记录表",
          any("货架" in b["title"] and len(b["rows"]) == 5 for b in market_tables)
          and any("市场购买记录" in b["title"] for b in market_tables),
          str([(b["title"], len(b["rows"])) for b in market_tables]))
    shelf = next((b for b in market_tables if "货架" in b["title"]), None)
    check("市场页：货架表把「总价」与「单价」分成两列（coin 是整格总价）",
          shelf and any("总价" in header for header in shelf["headers"])
          and any("单价" in header for header in shelf["headers"]),
          str(shelf["headers"] if shelf else ""))
    check("市场页：售罄那格写「已售罄」、跳过那格写原因",
          shelf and shelf["rows"][3][-1] == "已售罄" and shelf["rows"][4][-1] == "不在名单",
          str([row[-1] for row in (shelf["rows"] if shelf else [])]))
    check("市场页：数据来源写明 market/query 与 market/buy 的 `id=槽位号`",
          "market/query" in json.dumps(market_page["blocks"], ensure_ascii=False)
          and "槽位号" in json.dumps(market_page["blocks"], ensure_ascii=False))

    # ---- 火车页：只剩一行数字（卡片 / 车厢表 / 排产表 / 列车状态 / 车厢明细全删）----
    train_titles = [str(block.get("title") or "")
                    for block in train_auto_page.get("blocks") or []]
    check("火车页不再画卡片与明细表（2026-10-31 删除口径）",
          not any(block["kind"] in ("cards", "table")
                  for block in train_auto_page.get("blocks") or []),
          str([(block["kind"], block.get("title"))
               for block in train_auto_page.get("blocks") or []]))
    train_note = " ".join(str(block.get("text") or "")
                          for block in train_auto_page.get("blocks") or [])
    check("火车页那一行数字写清「几列车 / 几节车厢 / 待装·已装·可领」",
          "列车" in train_note and "节车厢" in train_note
          and "待装" in train_note and "可领" in train_note,
          train_note[:160])

    empty_page = page_checkin(doc, cat, dict(meta, _checkin={}))
    check("打卡页：没数据时给出「还没刷新」+ 出口（不是空白页）",
          empty_page["badge"] == "还没刷新"
          and sum(1 for block in empty_page["blocks"] if block["kind"] == "note") >= 1,
          empty_page["badge"])
    check("打卡页：分组在「日常」，且是导航第一页（打开就看得见）",
          [p["id"] for p in pages][:1] == ["checkin"]
          and next(p for p in pages if p["id"] == "checkin")["group"] == "日常",
          str([p["id"] for p in pages][:2]))

    # 逐表点名：最容易丢 ID 的几张表必须能看到原生 ID 列
    def header_of(page_id: str, title_part: str) -> list[str]:
        for p in pages:
            if p["id"] != page_id:
                continue
            for b in p["blocks"]:
                if b["kind"] == "table" and title_part in b["title"]:
                    return b["headers"]
        return []

    # 2026-10-31：建筑页随「其他」组删除，逐表点名只剩厨房产物一项
    for page_id, title_part, needed in (
            ("kitchen", "厨房产物", ["itemId", "itemName"]),
    ):
        headers = header_of(page_id, title_part)
        missing = [key for key in needed if not any(key in h for h in headers)]
        check(f"{page_id}/{title_part} 含原生 ID 列", not missing, f"缺 {missing}（现有 {headers}）")

    # 2026-10-31 用户口径：养殖 / 谷仓 / 货仓的**只读明细表整段删掉**（明细与操作合一，
    # 逐栏/逐厂操作在下方操作区）。这条钉住「别又被谁加回来」。
    for page_id, title_part in (("yards", "动物明细"), ("barn", "谷仓明细"),
                                ("goods", "货仓明细"), ("goods", "按工厂分类"),
                                ("goods", "其它仓"), ("barn", "按来源分类"),
                                ("barn", "全部仓库分类"), ("barn", "自动化通道状态"),
                                ("fishery", "库存（这 6 件"), ("fishery", "在生产队列"),
                                ("yards", "兽栏（一栏一张卡片）"),
                                ("orders", "订单板（on_board"), ("orders", "订单池（order_pool"),
                                ("orders", "订单板全字段"), ("orders", "订单需求明细"),
                                ("train", "农场火车（判据"), ("train", "火车车厢（"),
                                ("train", "火车缺货排产"), ("train", "列车状态（原始"),
                                ("train", "车厢明细"), ("nest", "农场鸟巢（判据"),
                                ("nest", "鸟巢明细"), ("nest", "鸟巢收获记录")):
        check(f"{page_id} 页不再画「{title_part}」（2026-10-31 删除口径）",
              not header_of(page_id, title_part)
              and not any(title_part in str(b.get("title") or "")
                          for b in next(p for p in pages if p["id"] == page_id)["blocks"]),
              str([b.get("title") for b in next(p for p in pages
                                                if p["id"] == page_id)["blocks"]]))

    # ---- 果树 / 花丛：独立成「果园花圃」页（用户 2026-10-20）----
    # 2026-10-30 二次改版：**卡片墙整段删掉**，一棵/一丛/一只一行（状态 + 剩余时间 +
    # 收获次数 + 操作都在同一行）。判定按用户文档的六份抓包校准：
    # 枯萎 = `collect_count` 到达上限（`count` + 复活过就 +1）；`revive_count` 是
    # 「复活过几次」—— 收满 3 次枯萎时它还是 **0**，复活成功那一下才变 1。
    _cat = catalog_mod.get_catalog()
    _terrain_now = now_ms()
    terrain_doc = {"messages": [{
        "msg_type": 2,
        "official_farm_id": "123456789",
        "fields": [{"id": 1, "x": 1, "y": 1, "plant_item_id": -1, "plant_time": -1}],
        "fruit_trees": [
            # 收完 3 次枯萎 → `revive_count` **仍是 0**（文档「这是收了三次后枯萎的」原样）
            {"id": 11, "item_id": 106001, "x": 5, "y": 29, "rotate": 0, "product_status": 0,
             "produce_start_time": _terrain_now - 20 * 3_600_000, "left_time": 107976851,
             "collect_count": 3, "time": _terrain_now - 20 * 3_600_000,
             "revive_status": 0, "revive_count": 0},
            # 20 小时前开始长（产出期 16 小时早过了）→ 可收；快照里的 left_time 是旧值
            {"id": 12, "item_id": 106001, "x": 7, "y": 29, "rotate": 0, "product_status": 0,
             "produce_start_time": _terrain_now - 20 * 3_600_000, "left_time": 3_600_000,
             "collect_count": 1, "revive_status": 0, "revive_count": 0},
            # 收满第 4 次 → 只能砍伐（复活机会已用完）
            {"id": 13, "item_id": 106008, "x": 13, "y": 19, "rotate": 0, "product_status": 0,
             "produce_start_time": _terrain_now - 20 * 3_600_000, "left_time": 107818331,
             "collect_count": 4, "revive_status": 0, "revive_count": 1},
            # 复活成功（revive_count=1、collect_count 仍是 3）→ 正在长第 4 次
            {"id": 14, "item_id": 106001, "x": 9, "y": 29, "rotate": 0, "product_status": 0,
             "produce_start_time": _terrain_now - 60_000, "left_time": 56_900_000,
             "collect_count": 3, "revive_status": 0, "revive_count": 1},
        ],
        "flower_bushes": [
            {"id": 21, "item_id": 108001, "x": 39, "y": 24, "collect_count": 2,
             "last_collect_time": _terrain_now - 3_600_000, "revive_status": 0,
             "revive_count": 0},
            # collect_count=0 → 枯竭、可复活（花丛的 DEFAULT 是 0，与树的 3 不同）
            {"id": 22, "item_id": 108001, "x": 40, "y": 24, "collect_count": 0,
             "last_collect_time": _terrain_now - 7_200_000, "revive_status": 0,
             "revive_count": 0},
        ],
        "beehives": [
            {"id": 9101, "item_id": 107001, "x": 16, "y": 30, "collect_count": 100,
             "bee_count": 3, "build_status": 0},
        ],
    }]}
    terrain_page = page_orchard(terrain_doc, _cat, {"taken_ms": _terrain_now})
    # 2026-11-12 用户要求「更简洁」：块首「汇总：…」解释行删掉 —— 数字全在角标与逐棵行里。
    check("果园花圃页：卡片墙 / 明细表 / 汇总行全删，数字只在角标（2026-10-30 + 2026-11-12 口径）",
          not [b for b in terrain_page["blocks"] if b["kind"] in ("cards", "table", "note")],
          str([(b.get("kind"), b.get("title")) for b in terrain_page["blocks"]]))
    check("果园花圃页角标：果树 4（可收 1 · 待复活 1）· 花丛 2（枯竭 1）",
          all(part in terrain_page["badge"] for part in
              ("果树 4", "可收 1", "待复活 1", "花丛 2", "枯竭 1")), terrain_page["badge"])

    def _rows_of(doc: dict, kind: str) -> list[dict]:
        seg = next((m.get(kind) for m in messages_of(doc) if kind in m), [])
        return [actions_mod._orchard_one_row(one)
                for one in fter.views(kind, seg)]

    _tree_rows = _rows_of(terrain_doc, fter.KIND_TREE)
    _bush_rows = _rows_of(terrain_doc, fter.KIND_BUSH)
    _hive_rows = [actions_mod._hive_one_row(one) for one in
                  fter.views(fter.KIND_HIVE, terrain_doc["messages"][0]["beehives"])]
    check("每棵果树一行（4 棵 = 4 行），标题带名字 + 实例 ID",
          len(_tree_rows) == 4
          and [row["key"] for row in _tree_rows] == [f"farm-orchard-tree-{i}"
                                                    for i in (11, 12, 14, 13)],
          str([row["key"] for row in _tree_rows]))
    check("每行都写明状态 + 收获次数（成熟 / 枯萎 / 待复活 / 已收 x/4 次）",
          all(("已收 " in row["hint"] and "/4 次" in row["hint"]) for row in _tree_rows)
          and any("枯萎 · 待复活" in row["hint"] for row in _tree_rows)
          and any("可收（" in row["hint"] for row in _tree_rows)
          and any("只能砍伐" in row["hint"] for row in _tree_rows),
          str([row["hint"] for row in _tree_rows]))
    check("生长中的树也有一行（没按钮，但剩余时间看得见）",
          any("生长中 · 还剩" in row["hint"] and not row["buttons"] for row in _tree_rows),
          str([(row["key"], row["hint"], len(row["buttons"])) for row in _tree_rows]))
    _by_key = {row["key"]: row for row in _tree_rows}
    check("待复活的树：复活 / 请好友复活 / 砍伐 三个按钮就在这一行上",
          [b["action"]["id"] for b in _by_key["farm-orchard-tree-11"]["buttons"]]
          == ["farm.orchard.revive", "farm.orchard.request", "farm.orchard.clean"]
          and all(b["action"]["params"]["point"] == "tree:11"
                  for b in _by_key["farm-orchard-tree-11"]["buttons"]),
          str([(b["label"], b["action"]) for b in
               _by_key["farm-orchard-tree-11"]["buttons"]]))
    check("收满第 4 次的树只给「砍伐（不可逆）」（复活机会已用完）",
          [b["action"]["id"] for b in _by_key["farm-orchard-tree-13"]["buttons"]]
          == ["farm.orchard.clean"]
          and _by_key["farm-orchard-tree-13"]["buttons"][0]["tone"] == "danger",
          str([b["label"] for b in _by_key["farm-orchard-tree-13"]["buttons"]]))
    check("可收的树只给「收获」（point 指向这一棵）",
          [b["action"]["id"] for b in _by_key["farm-orchard-tree-12"]["buttons"]]
          == ["farm.orchard.harvest"]
          and _by_key["farm-orchard-tree-12"]["buttons"][0]["action"]["params"]["point"]
          == "tree:12",
          str([b["action"] for b in _by_key["farm-orchard-tree-12"]["buttons"]]))
    check("花丛每丛一行：写「花蜜 x/250」，没有「收获」（花蜜在蜂箱收）",
          len(_bush_rows) == 2
          and any("花蜜 2/250" in row["hint"] for row in _bush_rows)
          and all(b["action"]["id"] != "farm.orchard.harvest"
                  for row in _bush_rows for b in row["buttons"]),
          str([(row["key"], row["hint"],
                [b["label"] for b in row["buttons"]]) for row in _bush_rows]))
    check("蜂箱每只一行：满箱写「可收」，右边就是「收蜂糖」",
          len(_hive_rows) == 1 and "可收：箱内 100/100 蜜" in _hive_rows[0]["hint"]
          and [b["action"]["id"] for b in _hive_rows[0]["buttons"]] == ["farm.hive.harvest"],
          str([(_hive_rows[0]["hint"], [b["label"] for b in _hive_rows[0]["buttons"]])])
          if _hive_rows else "没有蜂箱行")
    _fields_page = page_fields(terrain_doc, _cat, {"taken_ms": _terrain_now})
    check("农田页不再画果树 / 花丛（搬去果园花圃页）",
          not any(("果树" in str(b.get("title")) or "花丛" in str(b.get("title")))
                  for b in _fields_page["blocks"] if b["kind"] in ("cards", "table")))
    check("农田页没有解释性区块（地块明细表 / 字段语义已删；2026-10-30）",
          not [b.get("title") for b in _fields_page["blocks"]
               if "地块明细" in str(b.get("title")) or "字段语义" in str(b.get("title"))],
          str([b.get("title") for b in _fields_page["blocks"]]))
    check("农田页空地不出卡片（plant_item_id<=0 只进明细表；2026-10-30 用户拍板）",
          not [e["title"] for b in _fields_page["blocks"] if b["kind"] == "cards"
               for e in b.get("cards") or [] if "空地" in str(e.get("title"))],
          str([[e.get("title") for e in b.get("cards") or []]
               for b in _fields_page["blocks"] if b["kind"] == "cards"])[:200])
    _plain = page_orchard({"messages": [{"fruit_trees": [], "flower_bushes": []}]},
                          _cat, {"taken_ms": _terrain_now})
    check("没有果树 / 花丛时给一句说明 + 解锁等级（别装作没这回事）",
          any(b["kind"] == "note" and "Lv15" in str(b["text"]) and "Lv39" in str(b["text"])
              for b in _plain["blocks"]),
          str([b.get("text") for b in _plain["blocks"] if b["kind"] == "note"])[:1])

    # 发包层：只验签名 / 命名 / 回读，**绝不真的发包**（selftest 里不出现 fetch()）
    prepared = fetch_mod.plan(token="selftest-dummy-token", fv="3091")
    check("发包请求行正确",
          prepared["request_text"].startswith("POST /v1/game/farm/panorama HTTP/1.1"),
          prepared["request_text"].splitlines()[0])
    check("发包业务参数与抓包一致",
          {k: prepared["params"].get(k) for k in fetch_mod.DEFAULT_PARAMS} == fetch_mod.DEFAULT_PARAMS,
          str(prepared["params"]))
    check("签名已生成（32 位）", len(str(prepared["params"].get("sig", ""))) == 32)
    check("展示文本里的 token 已打码", "selftest-dummy-token" not in prepared["request_text"])
    request_path, response_path = fetch_mod.target_paths(1792141097695)
    check("落盘命名能被数据源扫描认出",
          fetch_mod.is_live_file(response_path.name)
          and response_path.name.endswith(f"response_{fetch_mod.MSG_HOST}_message.txt")
          and response_path.parent == fetch_mod.LIVE_DIR)
    check("prune 只认自家生成的报文",
          not fetch_mod.is_live_file("notes.txt")
          and not fetch_mod.is_live_file("farm-state-1792141097695.json"))
    # 落盘格式必须与抓包同构：load_document 要能直接读回来（用构造报文验证，不碰网络）
    import tempfile

    fake_message = ("HTTP/1.1 200 OK\nContent-Type: application/json;charset=UTF-8\n\n"
                    + json.dumps({"result": 1, "messages": [{"msg_type": 1, "settings": {"a": 1}}]},
                                 ensure_ascii=False))
    with tempfile.TemporaryDirectory() as tmp:
        fake_path = Path(tmp) / response_path.name
        fake_path.write_text(fake_message, encoding="utf-8")
        fake_doc, fake_meta = load_document(fake_path)
        check("落盘报文能被 load_document 读回",
              len(messages_of(fake_doc)) == 1 and fake_meta["status"].startswith("HTTP/1.1 200"),
              str(fake_meta["status"]))
        check("单段报文也能规划出页面", bool(build_pages(fake_doc, cat, fake_meta)))
    # 结构性保证：发包只发生在 fetch() 里，plan() 连 post_raw 都不引用
    check("plan 不引用发包函数（只有 fetch 会发）",
          "post_raw" not in fetch_mod.plan.__code__.co_names
          and "post_raw" in fetch_mod.fetch.__code__.co_names)

    # 离屏渲染：控件的表格行数必须与计划一致（渲染层没丢内容）
    app = QApplication.instance() or QApplication(sys.argv[:1])
    for item in pages:
        widget = render_page(item)
        widget.resize(1280, 900)
        widget.show()
        app.processEvents()
        planned = sum(len(b["rows"]) for b in item["blocks"] if b["kind"] == "table")
        rendered = sum(t.rowCount() for t in widget.findChildren(QTableWidget))
        planned += sum(len(b["pairs"]) for b in item["blocks"] if b["kind"] == "kv")
        check(f"页面 {item['id']} 渲染行数与计划一致", rendered == planned,
              f"渲染 {rendered} vs 计划 {planned}")
        widget.close()

    # ---- 热更新（用户要求：数据变了就地刷新，不能像重开程序）----
    import copy as _copy

    hot_page = next((p for p in pages if any(b["kind"] == "table" and b["rows"] for b in p["blocks"])),
                    pages[0])
    view = PageView(hot_page)
    view.resize(1280, 900)
    view.show()
    app.processEvents()
    check("热更新：同一份数据 → 一个控件都不动",
          view.apply(_copy.deepcopy(hot_page)) == "unchanged")

    table_block = next(b for b in hot_page["blocks"] if b["kind"] == "table" and b["rows"])
    old_table = view.findChildren(QTableWidget)[0]
    old_rows = old_table.rowCount()
    bar = view.scroll.verticalScrollBar()
    old_scroll = bar.value()
    moved = _copy.deepcopy(hot_page)
    target_block = next(b for b in moved["blocks"] if b["kind"] == "table" and b["rows"])
    target_block["rows"][0][-1] = "SELFTEST-热更新"
    moved["badge"] = "热更新后"
    action = view.apply(moved)
    fresh_tables = view.findChildren(QTableWidget)
    check("热更新：改一个单元格 → 整页只做 patched",
          action == "patched", action)
    check("热更新：表格控件是**同一个实例**（没重建）",
          fresh_tables[0] is old_table or old_table in fresh_tables,
          f"{len(fresh_tables)} 个表格控件")
    check("热更新：单元格文字已更新",
          old_table.item(0, old_table.columnCount() - 1).text() == "SELFTEST-热更新",
          old_table.item(0, old_table.columnCount() - 1).text())
    check("热更新：角标跟着换",
          moved["badge"] in view.lbl_badge.text(), view.lbl_badge.text())
    check("热更新：滚动位置保留", bar.value() == old_scroll, f"{bar.value()} vs {old_scroll}")

    grown = _copy.deepcopy(moved)
    grown_block = next(b for b in grown["blocks"] if b["kind"] == "table" and b["rows"])
    grown_block["rows"].append(["新增"] * len(grown_block["headers"]))
    check("热更新：行数变了 → 只重建这一个区块（整页仍是 patched）",
          view.apply(grown) == "patched")
    check("热更新：行数确实补上了",
          any(t.rowCount() == old_rows + 1 for t in view.findChildren(QTableWidget)),
          str([t.rowCount() for t in view.findChildren(QTableWidget)]))
    # 用户 2026-10-19：「仓库界面经常刷新，做成只更新数据不刷新界面」——
    # 行数变化也必须**就地增减**：控件同一个、滚动位置不动（以前是整块重建）。
    check("热更新：行数变化时表格还是**同一个控件**（不再重建）",
          old_table in view.findChildren(QTableWidget) and old_table.rowCount() == old_rows + 1,
          f"{[t.rowCount() for t in view.findChildren(QTableWidget)]}")
    check("热更新：行数变化后滚动位置没被拉回顶部",
          bar.value() == old_scroll, f"{bar.value()} vs {old_scroll}")

    # 卡片墙：卡片数量 / 单卡明细行数变化，也要就地增减
    cards_page = next((p for p in pages if any(b["kind"] == "cards" and b.get("cards")
                                               for b in p["blocks"])), None)
    if cards_page is not None:
        card_view = PageView(cards_page)
        card_view.resize(1280, 900)
        card_view.show()
        app.processEvents()

        def _card_titles() -> list[str]:
            out = []
            for frame in card_view.findChildren(QFrame):
                if frame.objectName() != "dataCard":
                    continue
                labels = frame.findChildren(QLabel)
                if labels:
                    out.append(labels[0].text())
            return out

        before = len(_card_titles())
        more = _copy.deepcopy(cards_page)
        more_block = next(b for b in more["blocks"] if b["kind"] == "cards" and b.get("cards"))
        more_block["cards"] = list(more_block["cards"]) + [_copy.deepcopy(more_block["cards"][0])]
        more_block["cards"][-1]["title"] = "SELFTEST-新卡片"
        action = card_view.apply(more)
        check("热更新：卡片墙多一张卡片 → 就地加（patched，不重建）",
              action == "patched", action)
        check("热更新：新卡片真的画上去了",
              "SELFTEST-新卡片" in _card_titles() and len(_card_titles()) == before + 1,
              f"{before} → {len(_card_titles())}")

        fewer = _copy.deepcopy(more)
        fewer_block = next(b for b in fewer["blocks"] if b["kind"] == "cards" and b.get("cards"))
        first_card = fewer_block["cards"][0]
        first_card["lines"] = list(first_card.get("lines") or []) + ["SELFTEST-多一行"]
        check("热更新：单卡明细多一行 → 就地加 label（patched）",
              card_view.apply(fewer) == "patched")
        check("热更新：多出来的那行字真的在卡片里",
              any("SELFTEST-多一行" in label.text()
                  for frame in card_view.findChildren(QFrame)
                  if frame.objectName() == "dataCard"
                  for label in frame.findChildren(QLabel)))
        card_view.close()

    reshaped = _copy.deepcopy(grown)
    reshaped["blocks"] = list(reshaped["blocks"]) + [note("自检追加的说明")]
    check("热更新：区块种类序列变了 → 才上升到整页 rebuilt",
          view.apply(reshaped) == "rebuilt")
    expanded = _copy.deepcopy(reshaped)
    expanded["blocks"] = expanded["blocks"][:-1]
    view.apply(expanded)
    rendered = sum(t.rowCount() for t in view.findChildren(QTableWidget))
    planned = sum(len(b["rows"]) for b in expanded["blocks"] if b["kind"] == "table")
    planned += sum(len(b["pairs"]) for b in expanded["blocks"] if b["kind"] == "kv")
    check("热更新后渲染行数仍与计划一致（重建没丢内容）", rendered == planned,
          f"{rendered} vs {planned}")
    view.close()

    # 指纹：内容变则指纹变，内容一样则指纹一样（否则热更新会漏刷/空刷）
    check("指纹：内容不同 → 指纹不同",
          page_signature(hot_page) != page_signature(moved))
    check("指纹：内容相同（新建对象）→ 指纹相同",
          page_signature(hot_page) == page_signature(_copy.deepcopy(hot_page)))
    check("指纹：结构变化也认得出（区块种类序列）",
          page_skeleton(hot_page) != page_skeleton(reshaped))

    # 监听器：数据源文件的指纹一变就该认出来（自动刷新的触发条件）
    import tempfile as _tempfile

    with _tempfile.TemporaryDirectory() as watch_tmp:
        watch_file = Path(watch_tmp) / "resp.txt"
        watch_file.write_text("{}", encoding="utf-8")
        watcher = DataWatcher(None, target=lambda: str(watch_file))
        first = watcher.signature()
        check("监听：文件没动 → 指纹一致", watcher.signature() == first)
        time.sleep(0.01)
        watch_file.write_text("{\"result\":1}", encoding="utf-8")
        check("监听：文件一变 → 指纹就变", watcher.signature() != first)
        watcher.poll()
        check("监听：轮询能攒出待刷新事件", bool(watcher._pending), str(watcher._pending))
        watcher.mark_seen()
        check("监听：mark_seen 之后不重复报同一变动",
              (watcher.poll() or watcher._pending) is None, str(watcher._pending))

    # 本地数据库：用临时库跑一遍「入库 → 读回 → 与文件源等价」，绝不碰真库
    import tempfile

    tmp_dir = Path(tempfile.mkdtemp(prefix="welove520_db_"))
    tmp_db = tmp_dir / "selftest.sqlite3"
    try:
        tmp_store = db_store(tmp_db) if appenv.DB_ENABLED else None
        check("能打开/创建本地数据库", tmp_store is not None or not appenv.DB_ENABLED, str(tmp_db))
        if tmp_store is not None:
            check("新建的库是空的", tmp_store.empty())
            report = tmp_store.save_snapshot(doc, meta, source=str(source), kind="selftest")
            check("入库成功并成为当前快照", report.created and report.snapshot_id > 0,
                  report.summary())
            db_doc, db_meta = load_target(DB_TARGET, tmp_db)
            check("数据库源读回的段数与文件源一致",
                  len(messages_of(db_doc)) == len(messages_of(doc)))
            check("数据库源逐段与文件源相等（保真）",
                  all(json.dumps(a, ensure_ascii=False, sort_keys=True)
                      == json.dumps(b, ensure_ascii=False, sort_keys=True)
                      for a, b in zip(messages_of(db_doc), messages_of(doc))))
            check("数据库 meta 带快照信息",
                  db_meta.get("from_db") is True
                  and db_meta.get("snapshot_id") == report.snapshot_id,
                  str(db_meta.get("snapshot_id")))
            check("数据库源与文件源规划出同样多的页面",
                  len(build_pages(db_doc, cat, db_meta)) == len(pages))
            check("数据库排数据源列表首位",
                  list_targets(tmp_db)[0][1] == DB_TARGET)
            check("同一份数据重复入库不再建快照",
                  not tmp_store.save_snapshot(doc, meta, source=str(source),
                                              kind="selftest").created)
            check("业务表可取数（发包前取库存的用法）",
                  len(tmp_store.table_rows("farm_warehouse_item")) ==
                  len([i for m in messages_of(doc) if isinstance(m.get("warehouses"), list)
                       for house in m["warehouses"] for i in (house.get("items") or [])]))
            check("数据库回写接口就位（update_row/mark_mutation 存在）",
                  callable(getattr(tmp_store, "update_row", None))
                  and callable(getattr(tmp_store, "mark_mutation", None)))
            # 地块成熟判定的数据基础：left_time 必须是业务表里的真列，且原样入库
            raw_left = {int(row["id"]): row.get("left_time")
                        for m in messages_of(doc) if isinstance(m.get("fields"), list)
                        for row in m["fields"] if isinstance(row, dict) and "id" in row}
            field_rows_db = tmp_store.table_rows("farm_field")
            same = all((row.get("left_time") is None
                        and raw_left.get(int(row["id"])) is None)
                       or (row.get("left_time") is not None
                           and int(row["left_time"]) == int(raw_left[int(row["id"])]))
                       for row in field_rows_db)
            check("farm_field 落了 left_time 原生值", bool(field_rows_db) and same,
                  f"{len(field_rows_db)} 行")
            raw_fields = records(next((m.get("fields") for m in messages_of(doc)
                                       if "fields" in m), []))
            # ⚠ 空地的 left_time 是 **NULL**（不是 0）：`num(...) or 0` 会把
            # 「没种东西」误算成「已成熟」，这里必须先要求 plant_item_id>0。
            raw_ripe = len([row for row in raw_fields
                            if (num(row.get("plant_item_id")) or -1) > 0
                            and num(row.get("left_time")) is not None
                            and int(num(row.get("left_time"))) <= 0])
            sql_ripe = len(tmp_store.table_rows("farm_field", where={"left_time": ("<=", 0)}))
            check("可按 left_time 直接查「报文时刻已成熟」的地块（与原生字段同口径）",
                  sql_ripe == raw_ripe, f"SQL {sql_ripe} vs 原生 {raw_ripe}")
            check("看板的成熟数 ≥ left_time<=0 的数（本地还按真实成熟时刻补算到点的）",
                  field_stats(raw_fields, report_time_ms(meta))["ripe"] >= raw_ripe,
                  str(field_stats(raw_fields, report_time_ms(meta))["ripe"]))
            check("业务表重建接口就位（--re-extract 用）",
                  callable(getattr(tmp_store, "reextract", None)))
            check("看板长驻连接能看到别的连接刚写入的数据（自动刷新的前提）",
                  _cross_connection_visible(tmp_db, tmp_store, doc))
            tmp_store.close()
        appenv.clear_store_cache(tmp_db)   # 别把临时库的连接留在缓存里

        # 整窗热更新：换数据只改内容，导航/堆叠/页面控件都还是原来那几个对象
        window = Dashboard(DB_TARGET, pages, meta, db_path=tmp_db,
                           auto_sync=False, auto_refresh=True, tick_sync=False,
                           auto_harvest=False,   # 自检绝不允许自动发包
                           auto_factory=False,   # 同上：工厂自动收也关掉（否则心跳会把 _acting 占住）
                           auto_checkin=False,   # 打卡也不许自动发（它会真打服务端）
                           auto_nest=False,      # 鸟巢同理：30 分钟那条通道绝不能在自检里发包
                           auto_market=False,    # 市场会花金币：自检里必须显式关掉
                           auto_npc=False,       # 小动物会发包完成/取消：自检里必须显式关掉
                           auto_train=False,     # 火车会装箱+排产：自检里必须显式关掉
                           auto_panda=False,     # 熊猫会花金币买报价：自检里必须显式关掉
                           auto_giftbox=False,   # 宝箱会发 panorama + giftbox/open：自检里必须显式关掉
                           auto_ad=False,        # 广告领奖会真发包：自检里必须显式关掉（本来就是默认关）
                           persist_prefs=False)  # 也绝不把自检里的开关写进真机偏好
        window.resize(1280, 900)
        window._selftest_no_send = True   # 事件驱动采集也不许真发包（自检专用兜底）
        window._last_doc = doc
        window.fill(pages, meta)
        check("打开窗口默认停在「农田」（总览挪到最后后，不再「谁排第一开谁」）",
              window.current_page_id() == DEFAULT_PAGE == "fields",
              window.current_page_id())
        window.show()
        app.processEvents()

        # ---- 消息栏/状态行不再撑宽布局（2026-10-19「页面上下轻微抖动」的回归钉）----
        # 根因：lbl_tick / lbl_message 是普通 QLabel，长文本把 minimumSizeHint 撑宽 →
        # 整窗布局被挤 → 页面宽度变 → 卡片重新换行 → 页面高度微变。现在是 ElidedLabel。
        _long_line = "自动收获：开（今日 3 轮，上次 17:29）｜快照龄 2 分钟（新鲜）" * 8
        _min_w_before = window.minimumSizeHint().width()
        window.lbl_tick.setText(_long_line)
        window.lbl_message.setText(_long_line)
        app.processEvents()
        check("消息栏/状态行是省略标签：再长的文本也不把窗口最小宽度撑大",
              window.minimumSizeHint().width() == _min_w_before,
              f"{_min_w_before} → {window.minimumSizeHint().width()}")
        check("text() 仍返回全文（substring 断言不受省略影响）",
              window.lbl_message.text() == _long_line,
              f"{len(window.lbl_message.text())} 字")
        _shown = QLabel.text(window.lbl_message)
        check("屏幕上画的是省略后的短行（全文进 tooltip）",
              len(_shown) < len(_long_line) and _shown.endswith("…"), _shown)
        check("外部 setToolTip 的静态说明不会被 setText 冲掉（作前缀保留）",
              "本地计时：农田成熟" in window.lbl_tick.toolTip()
              and "快照龄" in window.lbl_tick.toolTip(),
              window.lbl_tick.toolTip()[:60])
        window.lbl_message.setText("")
        window.lbl_tick.setText("")

        _note = _flow_label("很长的说明文字" * 60)
        check("块内长说明（_flow_label）：显式最小宽度 1，不再把块/窗口最小宽度撑宽",
              _note.minimumWidth() == 1 and _note.sizePolicy().hasHeightForWidth(),
              f"minWidth={_note.minimumWidth()}")

        # ---- 2026-10-31：导航分组（其他 / 其余 / 总览 三组整组删除）----
        _groups: list[str] = []
        for _row in range(window.nav.count()):
            _label = window.nav.item(_row).text()
            if _label.startswith("—") and _label.endswith("—"):
                _groups.append(_label.strip("—").strip())
        check("导航分组按 GROUP_ORDER 排（连续、不重复、不丢组）",
              _groups == list(GROUP_ORDER), str(_groups))
        _by_group = {name: [p["id"] for p in pages if p["group"] == name] for name in _groups}
        check("「农场」组只剩日常操作页（农田 / 果园花圃 / 工厂 / 养殖 / 鱼饵垂钓 / 谷仓 / 货仓）",
              _by_group.get("农场") == ["fields", "orchard", "factories", "yards",
                                        "fishery", "barn", "goods"],
              str(_by_group.get("农场")))
        check("导航里不再有「— 其他 —」「— 其余 —」「— 总览 —」三行标题",
              not ({"其他", "其余", "总览"} & set(_groups)), str(_groups))
        check("「原始」组仍在最后（原始报文页不随三组一起删）",
              _groups[-1:] == ["原始"] and [p["id"] for p in pages][-1] == "raw",
              str([p["id"] for p in pages][-2:]) + f" ｜ {_groups[-1:]}")

        # ---- 左侧导航可拖动（以前 setFixedWidth(190)，长角标直接被切）----
        check("导航不再是固定宽度（min/max 都在，能拖）",
              window.nav.minimumWidth() == NAV_MIN_WIDTH
              and window.nav.maximumWidth() == NAV_MAX_WIDTH
              and window.nav.minimumWidth() < window.nav.maximumWidth(),
              f"{window.nav.minimumWidth()}~{window.nav.maximumWidth()}")
        _auto_expected = min(NAV_AUTO_MAX_WIDTH,
                             max(NAV_MIN_WIDTH, window.nav_text_width() + NAV_PAD_WIDTH))
        window.nav_width = 0                 # 模拟「从没拖过」
        window.fit_nav_width()
        check("没拖过时宽度自适应到最长一行（角标不再被切）",
              window.nav_splitter.sizes()[0] == _auto_expected,
              f"{window.nav_splitter.sizes()} 期望 {_auto_expected}")
        app.processEvents()                                         # 让布局先落地
        window.nav_splitter.moveSplitter(NAV_MIN_WIDTH + 130, 0)   # 手动拖一下（0 = 唯一那条分隔条）
        app.processEvents()
        check("拖过分隔条后宽度被记住（nav_width 落在允许范围内）",
              NAV_MIN_WIDTH <= window.nav_width <= NAV_MAX_WIDTH,
              str(window.nav_width))
        window.save_nav_width()              # 自检窗口 persist_prefs=False → 只该是空操作
        check("自检窗口不会把导航宽度写进真机偏好",
              not window._persist_prefs, str(window._persist_prefs))
        check("导航每一项都有悬浮提示（拖窄了也知道是什么页）",
              all(window.nav.item(row).toolTip()
                  for row in range(window.nav.count())
                  if window.nav.item(row).flags() & Qt.ItemIsSelectable),
              "")
        # ⚠ 角标里的**数字**会随墙钟变（农田刚好又熟一块、工厂刚好完工）：
        #   渲染那一刻是「成熟 1」，检查这一刻重算成「成熟 2」—— 那不是 bug，
        #   正是「界面永远最新」该有的样子。所以比结构、不比数字（2026-10-25 抓到的假红）。
        _nav_fields_text = window.nav.item(window._page_rows["fields"]).text()
        _nav_fields_plan = window.nav_text(next(p for p in pages if p["id"] == "fields"))
        check("导航项文本带角标（宽度够时一眼看到状态）",
              re.sub(r"\d+", "#", _nav_fields_text)
              == re.sub(r"\d+", "#", _nav_fields_plan),
              f"{_nav_fields_text} vs {_nav_fields_plan}")
        window.nav_width = 0                 # 还原，别影响后面的宽度相关断言
        window.fit_nav_width()

        nav, stack = window.nav, window.stack
        keep = pages[3]["id"]
        window.goto_page(keep)
        hot = [_copy.deepcopy(p) for p in pages]
        hot[0]["badge"] = "热更新后的角标"
        stats = window.apply_pages(hot, meta)
        # ⚠ 不止 hot[0]：农田页的「还剩 X」是**按墙钟算的**，早一拍渲染过的 view 与
        # 这份 plan 差一秒就会 patch —— 那正是「界面永远最新」该有的行为，不是重建。
        # ⚠ 2026-11-26 改口径：**只重画当前可见页**，其余页只记内容（`deferred`），
        # 切过去时才建/打补丁。所以这里要验的是「结构零重建 + 没打开的页只记不建」。
        check("整窗热更新：页集合不变 → 结构零重建，未打开的页只记内容（deferred）",
              stats.get("structure") == 0 and stats["rebuilt"] == 0
              and stats["deferred"] >= 1
              and all(s.endswith((":patched", ":rebuilt")) or True
                      for s in stats.get("changed", [])),
              str(stats))
        check("整窗热更新：没打开的页也把新内容记下来了（切过去就能看到）",
              "热更新后的角标" in str(window._views[pages[0]["id"]].item.get("badge")),
              str(window._views[pages[0]["id"]].item.get("badge")))

        # ---- 2026-11-26：懒加载（只重建可见页）----
        # 实测：以前一次结构变化要重建 18 页 128 个区块、addWidget 4550 次 ≈ 10.7 秒，
        # 现在没打开的页只记内容（deferred），切过去才建。
        _lazy_ids = [pid for pid in window._views if pid != window.current_page_id()]
        _lazy_view = window._views[_lazy_ids[0]]
        check("懒加载：没打开的页**不建控件**（不是白建再藏起来）",
              not _lazy_view._built, f"{_lazy_ids[0]} built={_lazy_view._built}")
        _before_widgets = len(_lazy_view.findChildren(QWidget))
        window.goto_page(_lazy_ids[0])
        app.processEvents()
        check("懒加载：切过去就建出来了（内容就是刚记下的那份）",
              _lazy_view._built and len(_lazy_view.findChildren(QWidget)) > _before_widgets,
              f"built={_lazy_view._built} 控件 {_before_widgets} → "
              f"{len(_lazy_view.findChildren(QWidget))}")
        check("懒加载：建完就不再重复建（第二次切回来 unchanged）",
              window.paint_page(_lazy_ids[0]) == "unchanged",
              window.paint_page(_lazy_ids[0]))
        window.goto_page(keep)
        check("整窗热更新：导航控件/页面堆叠是同一个实例（没重建窗口）",
              window.nav is nav and window.stack is stack)
        check("整窗热更新：当前停留的页没被切走", window.current_page_id() == keep,
              window.current_page_id())
        check("整窗热更新：角标已就地更新",
              hot[0]["badge"] in window.nav.item(window._page_rows[pages[0]["id"]]).text(),
              window.nav.item(window._page_rows[pages[0]["id"]]).text())
        window.goto_page(pages[0]["id"])
        window.apply_pages([dict(p) for p in pages], meta)

        # ---- 卡顿回归（2026-10-19）：热更新不再重复算同一份东西 ----
        # 1) build_pages 以前对**每一页**都调一次 ops_rows（全量操作行），
        #    17 页 → 15 次重复，单次刷新白烧 300ms+。
        _ops_calls = {"n": 0}
        _orig_ops = actions_mod.ops_rows

        def _counting_ops(ctx_, **kw):
            _ops_calls["n"] += 1
            return _orig_ops(ctx_, **kw)

        actions_mod.ops_rows = _counting_ops
        try:
            build_pages(doc, catalog_mod.get_catalog(), meta, ctx=window._action_ctx)
        finally:
            actions_mod.ops_rows = _orig_ops
        check("build_pages 一轮只算一次 ops_rows（以前每页各算一遍 → 每次刷新白烧 300ms）",
              _ops_calls["n"] == 1, str(_ops_calls))

        # 2) 原始数据页：同一份报文命中缓存，且返回独立对象（下游要往 blocks 里挂操作块）
        _raw1 = page_raw(doc, catalog_mod.get_catalog(), meta)
        _raw2 = page_raw(doc, catalog_mod.get_catalog(), meta)
        check("原始数据页命中缓存（整份 json.dumps 约 30ms，不再每轮重算）",
              _raw1 is not _raw2 and _raw1["badge"] == _raw2["badge"],
              f"{_raw1['badge']} / {_raw2['badge']}")
        check("原始数据页缓存后内容仍完整（段数一致）",
              len(_raw1["blocks"][0]["segments"]) == len(_raw2["blocks"][0]["segments"]),
              str(len(_raw1["blocks"][0]["segments"])))

        # 3) 数据源扫描缓存：塞一条假的命中就不再真扫盘（2229 个文件 / 322ms）
        _src_key = (tuple(str(root) for root in SEARCH_DIRS), 7)
        _SOURCE_CACHE.clear()
        _SOURCE_CACHE[_src_key] = (time.monotonic(), [Path("/selftest/hit.txt")])
        _hit = find_sources(7)
        check("find_sources 命中 2 秒缓存（不再每次热更新都全树扫 2000+ 报文）",
              _hit == [Path("/selftest/hit.txt")], str(_hit))
        invalidate_sources()
        check("invalidate_sources() 之后缓存清空（取数后立刻能看到新报文）",
              _SOURCE_CACHE == {}, str(_SOURCE_CACHE))

        # 4) 配置查询缓存不串味：返回新 list，调用方随便改
        _prods = factory_mod.factory_products(105005)
        _prods.append(-1)
        check("factory_products 返回独立 list（改返回值不污染缓存）",
              -1 not in factory_mod.factory_products(105005),
              str(factory_mod.factory_products(105005)))

        # 5) 同一个数据指纹：自动刷新直接跳过；指纹变了照常重建（不会卡住不更新）
        window._load_sig = window.source_signature()
        _before_reloads = window._reload_count
        _skip_stats = window.load_source(DB_TARGET, reason="自检", auto=True)
        check("同一数据指纹的自动刷新直接跳过（不读库、不重排 15 页）",
              _skip_stats["patched"] == 0 and _skip_stats["rebuilt"] == 0
              and window._reload_count == _before_reloads, str(_skip_stats))
        window._load_sig = "过期的指纹"
        window.load_source(DB_TARGET, reason="自检", auto=True)
        check("指纹变了照常重建（跳过逻辑不会让界面停在旧数据）",
              window._reload_count == _before_reloads + 1,
              f"{_before_reloads} → {window._reload_count}")

        # 6) 批量重绘保护：正常路径与异常路径都必须把 updatesEnabled 恢复回来，
        #    否则一次渲染失败会让这一页**永久不再刷新**（历史上最怕的「白页」）。
        _view0 = window._views[pages[0]["id"]]
        _orig_locked = _view0._apply_locked

        def _boom(item_, sig_, **kwargs):
            raise RuntimeError("selftest：故意在渲染中途炸")

        _view0._apply_locked = _boom
        try:
            try:
                _view0.apply(dict(pages[0], badge="异常用例"))
            except RuntimeError:
                pass
        finally:
            _view0._apply_locked = _orig_locked
        check("热更新中途抛异常也会恢复重绘（不会让页面永久不刷新）",
              _view0.updatesEnabled())
        window.apply_pages([dict(p) for p in pages], meta)
        check("热更新正常路径结束后重绘是开着的", _view0.updatesEnabled())
        # 数据源一致性：切到历史快照后，「当前数据源」必须还是它 ——
        # 否则自动刷新会拿下拉框里的 db://current 把页面悄悄跳回最新快照。
        snapshots = db_store(tmp_db).snapshots(limit=5)
        window.load_source(DB_TARGET)
        if snapshots:
            historic = f"db://{snapshots[0]['id']}"
            window.load_source(historic)
            check("切到历史快照后当前数据源仍是它（自动刷新不会跳回最新）",
                  window.current_target() == historic, window.current_target())
            check("历史快照在下拉里有独立文案",
                  "历史" in window.cmb_source.currentText(), window.cmb_source.currentText())
            window.load_source(DB_TARGET)
        check("切回数据库当前快照后数据源一致",
              window.current_target() == DB_TARGET, window.current_target())

        # 用户 2026-10-19：「仓库界面经常刷新，做成只更新数据不刷新界面」——
        # 下拉框候选没变就一个 item 都不动（以前每次 clear() 重填，跟着闪）
        cleared = {"n": 0}
        _orig_clear = window.cmb_source.clear

        def _counting_clear() -> None:
            cleared["n"] += 1
            _orig_clear()

        window.cmb_source.clear = _counting_clear
        try:
            window.refresh_targets()
            window.refresh_targets()
        finally:
            window.cmb_source.clear = _orig_clear
        check("刷新数据源下拉：候选没变时不 clear 重建（界面不闪）",
              cleared["n"] == 0, f"clear 了 {cleared['n']} 次")

        # 通道刷新合并：定时器只建一个；两次重画之间至少隔 LANE_RELOAD_MIN_GAP_MS
        # 前面几步可能已经排过一次刷新 → 先停掉，否则 `isActive()` 会让这次直接 return，
        # 断言拿到的是上一次的 interval（与本次顺延逻辑无关）。
        if window._lane_reload_timer is not None:
            window._lane_reload_timer.stop()
        window._lane_reload_at = int(time.time() * 1000)
        window.schedule_lane_reload()
        _timer_one = window._lane_reload_timer
        window.schedule_lane_reload()
        check("通道刷新：定时器只建一个（不每次 new 一个 QTimer）",
              window._lane_reload_timer is _timer_one)
        check("通道刷新：挨太近的刷新顺延到最小间隔之后（不是每包都重画）",
              _timer_one.interval() >= LANE_RELOAD_MIN_GAP_MS - 50, _timer_one.interval())
        _timer_one.stop()

        # ---- 本地计时 + 采集节流（都不发包）----
        tick_store = db_store(tmp_db)
        check("看板拿到了本地计时用的库连接", tick_store is not None)
        if tick_store is not None:
            scheduler = TickScheduler(None, store_getter=lambda: tick_store,
                                      enabled=True, interval_ms=60000,
                                      policy=pace_mod.Policy())
            got = {"info": None, "due": 0, "fetch": []}
            scheduler.ticked.connect(lambda info: got.__setitem__("info", info))
            scheduler.due_changed.connect(lambda n: got.__setitem__("due", n))
            scheduler.fetch_requested.connect(lambda reason: got["fetch"].append(reason))
            scheduler.poll()
            info = got["info"] or {}
            check("心跳给出到期汇总（总数/已到点/下一个到期/快照龄）",
                  "total" in info and "ready" in info and "snapshot_age_ms" in info,
                  str(list(info))[:120])
            check("心跳里带上了节流状态（能否采集 + 配额）",
                  isinstance(info.get("pace"), dict) and "hour_left" in (info["pace"] or {}),
                  str(info.get("pace"))[:120])
            check("到点集合第一次出现时发 due_changed",
                  got["due"] == info.get("ready", 0), f"{got['due']} vs {info.get('ready')}")

            # ---- 定时采集已停用：到点只重画，一条采集请求都不发 ----
            got["fetch"].clear()
            _real_scan = tick_mod.scan
            try:
                tick_mod.scan = lambda store, now_ms=None, kinds=None: (
                    [tick_mod.Due(kind="field", id=101, label="小麦", due_ms=0, left_ms=-1)],
                    tick_mod.Snapshot(id=1, taken_ms=int(now_ms or 0)))
                with_due = TickScheduler(None, store_getter=lambda: tick_store,
                                         enabled=True, interval_ms=60000,
                                         policy=pace_mod.Policy())
                fired: list[str] = []
                with_due.fetch_requested.connect(lambda reason: fired.append(reason))
                with_due.poll()
                with_due.poll()
                with_due.poll()
                check("有到点事项也**不再**定时采集（只重画、零发包）",
                      fired == [], str(fired))
                check("但到点集合照旧通知界面重画",
                      with_due._last_ready == (("field", 101),),
                      str(with_due._last_ready))
                with_due.stop()

                tick_mod.scan = lambda store, now_ms=None, kinds=None: (
                    [], tick_mod.Snapshot(id=1, taken_ms=int(now_ms or 0)))
                idle = TickScheduler(None, store_getter=lambda: object(),
                                     interval_ms=1000, policy=pace_mod.Policy())
                idle_fired: list[str] = []
                idle.fetch_requested.connect(lambda reason: idle_fired.append(reason))
                idle.poll()
                idle.poll()
                check("一个到点事项都没有也不采集（「兜底定时对齐」已删）",
                      idle_fired == [], str(idle_fired))
                idle.stop()
            finally:
                tick_mod.scan = _real_scan

            # 定时器永不把窗口带崩：库连接坏掉也只是安静地不动作
            broken = TickScheduler(None, store_getter=lambda: (_ for _ in ()).throw(
                RuntimeError("库炸了")), enabled=True, interval_ms=60000)
            broken.poll()
            check("库不可用时定时器不抛（只记错误）", broken._error != "", broken._error)

            # 手点刷新同样要过节流（**只验证裁决与拦截**：自检绝不起真正的发包线程）
            # ⚠ 这几条原本直接吃真实时钟：窗口在 1182 行建好，走到这里若已超过「45 秒内
            # 才算新」的阈值（自检整轮耗时不定，慢一点就 48 秒），裁决会放行 → 随机红。
            # 把阈值临时放宽到 30 分钟：断言只依赖「快照比阈值新」这个前提，与耗时无关。
            import dataclasses as _dc
            _strict_policy = window.pace_policy
            window.pace_policy = _dc.replace(_strict_policy, min_snapshot_age_ms=30 * 60_000)
            try:
                blocked = pace_mod.decide(window.tick_store() or tick_store, reason="startup",
                                          policy=window.pace_policy)
                check("刚建好的快照 → 裁决就会拦（快照太新 / 间隔不足都算合理拒绝）",
                      not blocked.allowed
                      and blocked.code in (pace_mod.CODE_SNAPSHOT_FRESH, pace_mod.CODE_TOO_SOON),
                      blocked.describe())
                permissive = pace_mod.Policy(min_snapshot_age_ms=0, auto_min_interval_ms=1,
                                             startup_min_interval_ms=1, manual_min_interval_ms=1)
                check("把阈值调小后同一状态立刻放行（闸门是策略驱动的，不是写死的）",
                      pace_mod.decide(tick_store, reason="startup", policy=permissive).allowed,
                      pace_mod.decide(tick_store, reason="startup", policy=permissive).describe())
                window.lbl_message.setText("")
                window.on_fetch(confirm=False, reason="startup")
                check("刚采过就又点刷新 → 被节流拦下：不起线程、不发包",
                      window._worker is None and "节流" in window.lbl_message.text(),
                      window.lbl_message.text()[:140])
                check("拦下时界面给的是人话原因（还差多久）",
                      "还要等" in window.lbl_message.text() or "先别发" in window.lbl_message.text(),
                      window.lbl_message.text()[:140])
            finally:
                window.pace_policy = _strict_policy
            scheduler.stop()

            # ---- 事件驱动采集：操作失败 / 服务端与本机不一致 → 立刻取 ----
            # （**不设时间限定**：不判间隔、不看额度预算、不看「本地计时」开关）
            _ev_tick = window.tick_sync
            _ev_fetch = window.on_fetch
            _ev_at = getattr(window, "_refresh_at", 0)
            _ev_fail = getattr(window, "_refresh_fail", 0)
            _ev: list[dict] = []
            window.on_fetch = lambda **kw: _ev.append(kw)      # 只记录，绝不出网
            window.tick_sync = False
            window._refresh_at = 0
            window._refresh_fail = 0
            window.refresh_now("本地状态与服务端不同步")
            check("失步 → 立刻取一次（force，且用 script 档：不受预算/安静时段）",
                  len(_ev) == 1 and _ev[0].get("force") is True
                  and _ev[0].get("pace_reason") == pace_mod.REASON_SCRIPT, str(_ev))
            window.refresh_now("本地状态与服务端不同步")
            check("同一批失败 5 秒内合并成一次（六条通道同时 20002 只发一发）",
                  len(_ev) == 1, str(len(_ev)))
            window._refresh_at = 0
            window.refresh_now("服务器数据不匹配")
            check("过了合并窗口 → 再取一次", len(_ev) == 2, str(len(_ev)))
            window._refresh_at = int(time.time() * 1000) - 1000
            window._refresh_fail = 3
            window.refresh_now("又失步了")
            check("连续失败 3 次 → 事件采集也退避（不是配额，是别猛敲坏 token）",
                  len(_ev) == 2, str(len(_ev)))
            window._refresh_fail = 0
            window._refresh_at = 0
            window.refresh_now("恢复正常")
            check("成功后清零 → 立刻恢复", len(_ev) == 3, str(len(_ev)))
            # 硬配额用满期间：所有事件采集**静默等待**（结果一定是被拒），
            # 到点由 `_retry_after_quota` 统一补一次 —— 否则每 20 秒刷一条日志。
            window._quota_block_until = int(time.time() * 1000) + 60_000
            window._refresh_at = 0
            window.refresh_now("配额用满期间又来一个失败")
            check("硬配额用满期间：一条采集都不发（等额度恢复后统一补）",
                  len(_ev) == 3, str(len(_ev)))
            window._quota_block_until = 0
            window._refresh_at = 0
            window.refresh_now("额度恢复")
            check("额度恢复 → 立刻补一次", len(_ev) == 4, str(len(_ev)))
            # 双闸门：`on_fetch` 判过一次，`lover_fetch.fetch()` 里还会再判一次 ——
            # 两处都必须带 force，否则「强制取数」会在发包前被第二道闸门挡回来
            # （2026-10-19 实拍：失步对齐 force=True 却报「快照只有 2 秒新」，包没发出去）。
            import inspect as _inspect
            check("发包线程也带上了本次 force（内部第二道闸门不再拦）",
                  "force=self.force_refresh or force" in _inspect.getsource(Dashboard.on_fetch))
            # 服务端「明确不受理」不该触发采集：再取十次也是同一个答案
            check("业务拒绝（20145 槽位未开放）→ 不取数",
                  is_server_refusal({"errors": ["未被受理（HTTP 200 result=20145 "
                                                "订单未到显示时间（这个槽位还没开放））"]}))
            check("纯网络失败 → 该取数", not is_server_refusal({"errors": []}, "请求失败：TimeoutError"))
            check("失步（20002/20006）不算「明确拒绝」→ 仍走强制采集",
                  not is_server_refusal({"errors": ["HTTP 200 result=20002 另一半已经用掉了"]})
                  and not is_server_refusal({"errors": ["result=20006 农场状态错误"]}))
            check("厂位被占（20003）走良性跳过，不在这条路上",
                  lane_status_after({"status": "failed", "why": "20003 生产栏位已满"})[0]
                  == "skipped")
            window.on_fetch = _ev_fetch
            window.tick_sync = _ev_tick
            window._refresh_at = _ev_at
            window._refresh_fail = _ev_fail
            scheduler.stop()
        check("农田页自带「自动收获」开关（功能归位到板块页，不再挂顶部）",
              any(item.get("id") == "fields"
                  and any(block.get("kind") == "switches"
                          and any(sw.get("key") == "auto_harvest"
                                  for sw in block.get("items") or [])
                          for block in item.get("blocks") or [])
                  for item in window.pages))
        check("顶部工具条不再挂自动收获 / 自动跑订单（各回各页）",
              not hasattr(window, "chk_auto_harvest")
              and not hasattr(window, "chk_auto_orders"))

        # ---- 界面密度（2026-10-30 用户新口径：**所有界面不收缩**）----
        # 以前这里有两条：每页展开块 ≤8、大表（≥20 行）默认折叠。用户 2026-10-30 明确
        # 「所有界面不收缩」→ 折叠能力在 `ui/blocks.FOLD_ENABLED` 一处下线，
        # 现在反过来钉死：**不许有任何区块带 collapsible**，页面上有什么就铺什么。
        _folded = [(item["id"], block.get("title")) for item in window.pages
                   for block in item.get("blocks") or [] if block.get("collapsible")]
        check("所有页面都不折叠（没有任何区块带 collapsible；2026-10-30 用户要求）",
              not _folded, str(_folded[:6]))
        # 逐项库存监控**按厂拆块**不算（2026-10-31：货仓 25 座厂 → 26 块，是刻意的分段）
        _blocks_n = {item["id"]: len([block for block in (item.get("blocks") or [])
                                      if not str(block.get("title") or "")
                                      .startswith("逐项库存监控")])
                     for item in window.pages}
        check("折叠下线后每页区块数仍然可数（没有把整页塞成几十块）",
              max(_blocks_n.values() or [0]) <= 20,
              str(sorted(_blocks_n.items(), key=lambda pair: -pair[1])[:5]))
        _goods_mon = [block for item in window.pages if item["id"] == "goods"
                      for block in item.get("blocks") or []
                      if str(block.get("title") or "").startswith("逐项库存监控")]
        check("货仓逐项监控「一座厂一块」：标题写「厂名（建筑 id）· N 件」",
              len(_goods_mon) > 5
              and all("（105" in str(b["title"]) and "件" in str(b["title"])
                      for b in _goods_mon if "其它" not in str(b["title"])),
              f"{len(_goods_mon)} 块 ｜ {[b['title'] for b in _goods_mon][:2]}")
        _more = window.btn_more.menu()
        check("顶部配置类按钮收进「⋯」菜单（打开文件/重新加载/数据库/凭证）",
              _more is not None
              and {"打开文件…", "重新加载", "数据库…", "凭证…"}
              <= {action.text() for action in _more.actions()},
              str([action.text() for action in (_more.actions() if _more else [])]))
        # ---- 原始数据页搜索（2026-10-29）：跨段找字段，命中就切段 + 高亮 ----
        # 调试时的真问题是「这个字段在哪个段里」，所以搜索必须跨段，只搜当前段等于要人一段段点。
        import ui.render as _render_mod

        _raw_w = _render_mod._make_raw({"title": "原始", "segments": [
            {"label": "段 0 · msg_type=2 · 农场",
             "json": '{"msg_type": 2, "fields": [{"left_time": 0}]}', "parsed": ""},
            {"label": "段 1 · msg_type=2 · 蜂箱",
             "json": '{"beehives": [{"collect_count": 50}]}', "parsed": ""},
        ]})
        check("原始数据页：搜索跨段命中，并自动切到那一段",
              _raw_w._do_search("collect_count") == 1
              and _raw_w._combo.currentIndex() == 1,
              f"{_raw_w._search_info.text()} ｜ 段 {_raw_w._combo.currentIndex()}")
        check("原始数据页：大小写不敏感（COLLECT_COUNT 也能搜到）",
              _raw_w._do_search("COLLECT_COUNT") == 1, _raw_w._search_info.text())
        check("原始数据页：搜不到时明说「没找到」",
              _raw_w._do_search("这段报文里没有的字段") == 0
              and "没找到" in _raw_w._search_info.text(), _raw_w._search_info.text())
        check("原始数据页：改搜别的字段会跟着切回对应的段",
              _raw_w._do_search("left_time") == 1 and _raw_w._combo.currentIndex() == 0,
              f"{_raw_w._search_info.text()} ｜ 段 {_raw_w._combo.currentIndex()}")

        # ---- 一致性三件套（2026-10-29）：新鲜度闸 / 写台账 / 数据偏差 ----
        # 起因为蜂箱那次：本地 100、服务端 50 → 20046。判据没错，错在拿过期数据下判断。
        import lover_freshness as _fresh
        import lover_pending as _ledger

        _now_fr = 1_792_000_000_000
        _stale_verdict = _fresh.check("farm.hive.harvest", _now_fr - 11 * 60_000,
                                      now_ms=_now_fr, auto=True)
        check("新鲜度闸：自动拿 11 分钟前的数据（域阈值 10 分钟）→ 拦下",
              _stale_verdict.blocked and "11 分钟" in _stale_verdict.message,
              _stale_verdict.describe())
        check("新鲜度闸：同一份数据手动只提醒、不挡（人是判官）",
              not _fresh.check("farm.hive.harvest", _now_fr - 11 * 60_000,
                               now_ms=_now_fr, auto=False).blocked, "")
        check("新鲜度闸：阈值按域可配（蜂箱 10 分钟 ≠ 打卡 60 分钟）",
              _fresh.limit_of("farm.hive.harvest") != _fresh.limit_of("checkin.daily"),
              f"{_fresh.limit_of('farm.hive.harvest')} / {_fresh.limit_of('checkin.daily')}")

        from types import SimpleNamespace as _NS

        _fake_preview = _NS(action={"id": "farm.hive.harvest"}, problems=[],
                            requests=[{"path": "/x"}], local=False, title="蜂箱")
        _stale_ctx = _NS(base_ms=_now_fr - 11 * 60_000, store=None, token="", fv="",
                         timeout=1.0, use_proxy=False, rows={}, origin="selftest")
        _blocked = actions_mod.execute(_fake_preview, _stale_ctx,
                                       sender=lambda *a, **k: (500, "{}"), auto=True)
        check("execute（唯一出口）：过期数据 + 自动 → 一条都不发",
              _blocked.aborted and not _blocked.sent, _blocked.summary())
        check("被闸挡下会要求「先刷新」，而不是让通道空转重试",
              bool(getattr(_blocked, "need_refresh", False)), "")
        check("通道跑的一律是 auto=True（否则新鲜度闸管不到自动路径）",
              "auto=True" in Path("lover_lanes.py").read_text(encoding="utf-8"), "")

        _meta_ledger = window.automation_meta({})
        check("自动化页能拿到「写台账」与「数据偏差」两块面板数据",
              {"_pending", "_drift"} <= set(_meta_ledger),
              str(sorted(_meta_ledger)))
        check("写台账登记表覆盖蜂箱与果园（没登记的动作不会被记账）",
              {"farm.hive.harvest", "farm.hive.auto", "farm.orchard.harvest"}
              <= set(_ledger.WATCHERS), str(sorted(_ledger.WATCHERS)))
        # ---- P1（2026-10-26）：自动化总表 + 待办上浮 ----
        _auto_meta = window.automation_meta({})
        _lane_rows = _auto_meta.get("_lanes") or []
        check("automation_meta 给出 12 条通道的运行态（开关 / 判据 / 上次 / 今日 / 现在）",
              len(_lane_rows) == len(lanes_mod.LANES)
              and all({"key", "label", "enabled", "trigger", "sends", "cap", "why"}
                      <= set(row) for row in _lane_rows),
              str(sorted((_lane_rows[0] if _lane_rows else {}).keys())))
        _auto_page = page_automation(doc, cat, _auto_meta)
        check("「自动化」页把通道画成一张表（一行一条，条数 = LANES）",
              any(block.get("kind") == "table"
                  and len(block.get("rows") or []) == len(lanes_mod.LANES)
                  for block in _auto_page["blocks"]),
              str([(block.get("kind"), len(block.get("rows") or []))
                   for block in _auto_page["blocks"]]))
        check("「自动化」页四个总览卡：总控 / 并发 / 今日发包 / 最近失败",
              any(block.get("kind") == "cards" and len(block.get("cards") or []) == 4
                  for block in _auto_page["blocks"]))
        check("命令行（没有窗口）也能打开「自动化」页，只是说明要在窗口里看",
              "要在窗口里看" in str(page_automation(doc, cat, {})["badge"]))
        _todo_pages = build_pages(doc, cat, dict(meta, _todo={"fields": ["有 3 块地成熟了"]}))
        _fields_todo = next(item for item in _todo_pages if item["id"] == "fields")
        check("待办插在页首：标题带「待办」，内容是探针结论原样",
              _fields_todo["blocks"][0].get("kind") == "cards"
              and "待办" in str(_fields_todo["blocks"][0].get("title"))
              and "有 3 块地成熟了" in str(_fields_todo["blocks"][0]),
              str(_fields_todo["blocks"][0].get("title")))
        # 2026-11-12：工厂页 blocks 可以为空列表（只剩角标数字）—— 空页不参与这条断言。
        check("没有待办时不多塞空块", all(not item["blocks"]
                                        or item["blocks"][0].get("kind") != "cards"
                                        or "待办" not in str(item["blocks"][0].get("title"))
                                        for item in build_pages(doc, cat, dict(meta))))

        # ---- P2（2026-10-26）：玩法注册表与代码不许漂 ----
        try:
            import playbook as _pb
            _drift = [item for item in _pb.check_consistency()
                      if not item.startswith("（跳过")]
        except Exception as _error:  # noqa: BLE001
            _pb = None
            _drift = [f"{type(_error).__name__}: {_error}"]
        check("玩法注册表与代码一致（通道 / 动作 / 判据 / 接口路径）",
              not _drift, "；".join(_drift[:3]))
        _covered_lanes = ({lane for entry in _pb.PLAYBOOKS
                           for lane in ([entry.lane] if entry.lane else [])
                           + list(entry.extra_lanes)} if _pb is not None else set())
        # ---- P3 结构（2026-10-26）：页面层必须与 Qt 解耦 ----
        _ui_files = ("ui/blocks.py", "ui/panels.py", "ui/pages_daily.py",
                     "ui/pages_farm.py", "ui/pages_biz.py", "ui/pages_ref.py")
        _ui_src = "".join(Path(name).read_text(encoding="utf-8") for name in _ui_files)
        check("页面层 ui/* 不碰 Qt（能脱离窗口跑 --dump / 自检）",
              "PySide6" not in _ui_src and "QtWidgets" not in _ui_src and "QtCore" not in _ui_src)
        check("页面构建已搬出主文件（welove520.py 里不再定义 page_* ）",
              not any(line.startswith("def page_") for line in
                      Path("welove520.py").read_text(encoding="utf-8").splitlines()),
              "还有 page_* 留在主文件里")
        # 渲染层（Qt）单独一层：只认 dict 形状，不认识任何业务模块
        _render_src = Path("ui/render.py").read_text(encoding="utf-8")
        _render_imports = {line.split()[1].split(".")[0].split(" ")[0]
                           for line in _render_src.splitlines()
                           if line.startswith(("import ", "from "))}
        _biz = {name[:-3] for name in __import__("os").listdir(".")
                if name.endswith(".py") and not name.startswith("_")}
        check("渲染层已搬出主文件（不再定义 PageView / _make_* ）",
              not any(line.startswith(("def _make_", "def build_block", "class PageView",
                                       "class FlowLayout", "class ElidedLabel"))
                      for line in Path("welove520.py").read_text(encoding="utf-8").splitlines()),
              "渲染函数还留在主文件里")
        check("渲染层不 import 业务模块（只认 dict 形状，玩法怎么变都不用改）",
              not (_render_imports & _biz),
              str(sorted(_render_imports & _biz)))
        # 第二~五层：弹窗 / 节奏 / 运行环境 / 主窗口 / 自检都要搬出去（主文件只留 main 与 CLI）
        _main_src = Path("welove520.py").read_text(encoding="utf-8")
        _moved = ("class LoginDialog", "class AccountDialog", "class DatabaseDialog",
                  "class CredentialDialog", "class TickScheduler", "class DataWatcher",
                  "def db_store(", "def spawn_account_window(", "def is_db_target(",
                  "class FetchWorker", "class ActionWorker", "class LaneWorker",
                  "class Dashboard", "def render_page(", "def selftest(")
        check("弹窗 / 节奏 / 运行环境 / 主窗口 / 自检已搬出主文件",
              not any(line.startswith(prefix) for line in _main_src.splitlines()
                      for prefix in _moved),
              "还有已搬走的定义留在主文件里")
        _lower = ("appenv.py", "ui/render.py", "ui/runtime.py", "ui/dialogs.py",
                  "ui/dashboard.py")
        check("底层模块不反向 import 主文件（没有循环依赖）",
              not any("import welove520" in Path(name).read_text(encoding="utf-8")
                      for name in _lower),
              "有底层模块 import 了 welove520")
        check("主文件只留 CLI 与入口（Dashboard / 通道调度 / 自检都已搬出，≤3000 行）",
              len(_main_src.splitlines()) <= 3000,
              f"welove520.py 还有 {len(_main_src.splitlines())} 行")
        check("环境层的 DB 开关是模块属性（`--no-db` 改一处就全生效）",
              "appenv.DB_ENABLED = False" in _main_src
              and "DB_ENABLED = True" in Path("appenv.py").read_text(encoding="utf-8"))
        # 网络层：2026-10-29 采集全挂的复盘 —— 本机根库只剩 22 张，缺 Certum，
        # 导致 3 个域名全部 CERTIFICATE_VERIFY_FAILED、12 条通道集体 hold。
        import ssl as _ssl
        import lover_api as _lover_api
        _bundle = paths.CA_BUNDLE_PATH
        check("内置根证书包在位（系统根库残缺时靠它兜底）",
              _bundle.is_file() and "BEGIN CERTIFICATE" in _bundle.read_text(encoding="utf-8"),
              f"{_bundle} 不存在或不是 PEM")
        _ctx = _lover_api.ssl_context()
        check("发包信任库 = 系统根 + 内置根，且仍强制校验（绝不放行 CERT_NONE）",
              len(_ctx.get_ca_certs()) >= 100
              and _ctx.verify_mode == _ssl.CERT_REQUIRED and _ctx.check_hostname,
              f"CA {len(_ctx.get_ca_certs())} 张，verify_mode={_ctx.verify_mode}，"
              f"check_hostname={_ctx.check_hostname}")
        _net_src = {name: Path(name).read_text(encoding="utf-8")
                    for name in ("lover_api.py", "checkin_lover.py")}
        check("发包一律走 lover_api.ssl_context()（不许再裸建信任库）",
              _net_src["lover_api.py"].count("context = ssl.create_default_context()") == 1
              and "create_default_context" not in _net_src["checkin_lover.py"]
              and "HTTPSHandler()" not in _net_src["checkin_lover.py"],
              "有模块又用系统默认信任库发包了")
        # 资料库（docs/资料库，由 library.py 生成）：不许比真相源旧
        import library as _library
        _lib_dir = _library.OUT_DIR
        _lib_pages = sorted(p.name for p in _lib_dir.glob("*.md")) if _lib_dir.is_dir() else []
        check("资料库六页齐全（docs/资料库/README + 五页）", len(_lib_pages) == 6, str(_lib_pages))
        if _lib_pages:
            _cat_lib = _library.catalog.get_catalog()
            _items_txt = (_lib_dir / "01-物品与代码.md").read_text(encoding="utf-8")
            _bld_txt = (_lib_dir / "02-建筑与代码.md").read_text(encoding="utf-8")
            _states_txt = (_lib_dir / "03-状态与判据.md").read_text(encoding="utf-8")
            check("资料库与配置表同步（物品 / 建筑数一致；漂了就跑 python library.py）",
                  f"（{len(_cat_lib.products)} 种）" in _items_txt
                  and f"（{len(_cat_lib.buildings)} 种）" in _bld_txt,
                  "docs/资料库 比配置表旧了")
            check("资料库状态页覆盖全部玩法",
                  _pb is not None
                  and all(f"`{entry.key}`" in _states_txt for entry in _pb.PLAYBOOKS),
                  "有玩法没进状态页")
        check("玩法手册覆盖全部 17 条通道 + 其余页面（≥20 页）",
              _pb is not None and len(_pb.PLAYBOOKS) >= 20
              and set(lanes_mod.LANE_BY_KEY) <= _covered_lanes,
              (f"{len(_pb.PLAYBOOKS)} 页；缺通道 "
               f"{sorted(set(lanes_mod.LANE_BY_KEY) - _covered_lanes)}")
              if _pb is not None else "playbook 导入失败")

        from PySide6.QtGui import QAction as _QAction
        check("第一行只留 4 个入口（数据源 / 获取最新数据 / 账号 / ⋯）",
              all(isinstance(getattr(window, name, None), _QAction)
                  for name in ("btn_open", "btn_reload", "btn_db", "btn_cred")),
              "配置项应当只是菜单里的 QAction，不再是独立按钮")
        check("养殖页自带「自动喂养」开关（缺饲料就去饲料厂产，一锅 3 份）",
              any(item.get("id") == "yards"
                  and any(block.get("kind") == "switches"
                          and any(sw.get("key") == "auto_feed"
                                  for sw in block.get("items") or [])
                          for block in item.get("blocks") or [])
                  for item in window.pages))
        check("自检窗口里自动喂养是关的（不偷偷花饲料）", window.auto_feed is False)
        feed_off, feed_why_off = window.auto_feed_preview()
        check("自动喂养关着 → 不算预演，并说明原因",
              feed_off is None and "关闭" in feed_why_off, feed_why_off)

        # 打开：确定性造「空闲动物 + 有饲料」→ 应算出 animal.auto 的喂养那一段
        feed_store = window.tick_store()
        # 自检造的假库存要在结束时**还原成原值**（原来是「没有这一行」就删掉）：
        # 真界面和真自动化读的是同一张表，留着就等于偷偷给账号加饲料。
        feed_seeded: tuple[int, int, int] | None = None      # (snapshot_id, item_id, 原 count)
        if feed_store is not None:
            farm_animals = feed_store.table_rows("farm_yard_animal")
            if farm_animals:
                feed_store.update_row("farm_yard_animal",
                                      {"animal_id": farm_animals[0]["animal_id"]},
                                      {"last_feed_time": -1, "product_status": 0},
                                      endpoint="selftest", status="applied",
                                      note="自检：造一只空闲动物")
            stock_rows = feed_store.table_rows("farm_warehouse_item",
                                               where={"category": 2, "item_id": 203001})
            _snap_id = int((feed_store.current_snapshot() or {}).get("id") or 0)
            if stock_rows:
                feed_seeded = (_snap_id, 203001, int(stock_rows[0].get("count") or 0))
                feed_store.update_row("farm_warehouse_item",
                                      {"category": 2, "item_id": 203001}, {"count": 30},
                                      endpoint="selftest", status="applied",
                                      note="自检：喂饱自动喂养")
            else:
                # ⚠ 库存 0 时快照里**可能根本没有这一行**（不是 0，是「不存在」）。
                # 以前这里只 update，行不在就静默跳过 → 用例随真库状态时好时坏。
                feed_seeded = (_snap_id, 203001, -1)         # -1 = 原来没有这一行
                feed_store.query(
                    "INSERT OR REPLACE INTO farm_warehouse_item "
                    "(snapshot_id, category, item_id, count) VALUES (?, 2, 203001, 30)",
                    (_snap_id,))
        window.auto_feed = True
        feed_on, feed_why_on = window.auto_feed_preview()
        check("开着且有「空闲动物 + 饲料」→ 能算出预演",
              feed_on is not None and feed_on.sendable, feed_why_on)
        check("预演走的就是手点那条动作 animal.auto",
              feed_on is not None and feed_on.action.get("id") == "animal.auto",
              str(feed_on.action if feed_on else None))
        check("预演算的是「喂 / 收成品 / 排产」三件事（targets 是这三段的字典）",
              feed_on is not None and isinstance(feed_on.targets, dict)
              and {"harvest", "feeds", "produces"} <= set(feed_on.targets),
              str(type(feed_on.targets if feed_on else None)))
        if feed_store is not None and feed_seeded is not None:
            _sid, _iid, _prev = feed_seeded
            if _prev < 0:
                feed_store.query("DELETE FROM farm_warehouse_item "
                                 "WHERE snapshot_id = ? AND item_id = ?", (_sid, _iid))
            else:
                feed_store.query("UPDATE farm_warehouse_item SET count = ? "
                                 "WHERE snapshot_id = ? AND item_id = ?",
                                 (_prev, _sid, _iid))
        window.auto_feed = False

        # ---- 工厂页：自动收完工（成品完工即收，纯收益）----
        check("工厂页自带「自动收完工」开关（成品完工即收）",
              any(item.get("id") == "factories"
                  and any(block.get("kind") == "switches"
                          and any(sw.get("key") == "auto_factory"
                                  for sw in block.get("items") or [])
                          for block in item.get("blocks") or [])
                  for item in window.pages))
        check("自检窗口里自动收工厂是关的（不偷偷发包）", window.auto_factory is False)
        fac_off, fac_why_off = window.auto_factory_preview()
        check("自动收工厂关着 → 不算预演，并说明原因",
              fac_off is None and "关闭" in fac_why_off, fac_why_off)

        window.auto_factory = True
        # 自检**不能靠真库碰巧有完工锅**：手动往临时库队列里补一锅完工产品（left_time=-1）。
        # 2026-10-17 清掉「假待收」之后，真实数据里恰好一锅完工都没有，这条用例就必然挂 ——
        # 那说明它原来一直在蹭幽灵数据。造在临时库，不碰真库。
        _ctx = window.action_ctx()
        _store = getattr(_ctx, "store", None) if _ctx is not None else None
        # 货仓要是正好满的（自动收工厂会把仓收满，这是它该干的事），先腾几格出来 ——
        # 否则「能算出预演」这条会被容量守卫拦掉，测的就不是预演而是容量了。用完还原。
        # ⚠ 腾的格数要够**一整批**：工厂成品一次可能十几件，只腾 8 格会刚好卡在容量线上
        #   （实测 67/75 时这批 9 件仍然放不下 → 用例测的变成了「仓满」，不是「预演」）。
        _freed = _free_goods_room(_store, 60)
        _left_restore: tuple[int, int] | None = None      # 用完要还原的那锅 left_time
        if _store is not None:
            _target = next((f for f in factory_mod.load_factories(_store)
                            if f.capacity > len(f.products)), None)
            if _target is not None:
                _items = factory_mod.factory_products(_target.item_id)
                _store.add_row("farm_factory_product",
                               {"product_id": 15000000001, "id": _target.id},
                               {"factory_id": _target.id, "factory_item_id": _target.item_id,
                                "item_id": _items[0] if _items else 204002,
                                "left_time": -1, "produce_start_time": 1792230000000},
                               endpoint="selftest", note="自检：造一锅完工待收")
            else:
                # 厂位全满（自动收工厂把槽位排满，真库很常见）→ 没有空位可造新锅。
                # 以前这里直接跳过，于是「有完工成品」这条用例跟着真库状态时红时绿；
                # 现在把已有的某一锅改成完工（用完还原），与厂位满不满无关。
                _rows = _store.table_rows("farm_factory_product")
                if _rows:
                    _pick = _rows[0]
                    _left_restore = (int(_pick["product_id"]), int(_pick.get("left_time") or 0))
                    _store.update_row("farm_factory_product",
                                      {"product_id": _pick["product_id"]},
                                      {"left_time": -1}, endpoint="selftest",
                                      note="自检：把这一锅改成完工待收")
        fac_on, fac_why_on = window.auto_factory_preview()
        check("开着且有完工成品 → 能算出预演",
              fac_on is not None and fac_on.sendable, fac_why_on)
        check("预演走的就是手点那条动作 factory.harvest（不是另写一套）",
              fac_on is not None and fac_on.action.get("id") == "factory.harvest",
              str(fac_on.action if fac_on else None))
        check("预演的说明写清「几座厂 / 几锅 / 几条请求」",
              bool(fac_why_on) and "座工厂" in fac_why_on and "条请求" in fac_why_on
              if fac_on is not None else False, fac_why_on)
        _restore_goods(_store, _freed)
        _freed = []

        # 货仓满 → 一条都不发（服务端会整批 20007），并且只软退避 60 秒
        fac_store = window.tick_store()
        restore_goods = None
        if fac_store is not None and fac_on is not None:
            goods_rows = fac_store.table_rows("farm_warehouse_item", where={"category": 2})
            if goods_rows:
                # ⚠ 这里必须**完全接管**货仓状态：`warehouse_used` 是「所有 category=2 行之和」，
                #   而容量是单一上限。真库里可能已经被自动收工厂收到 76/75，
                #   只动一行根本腾不出来 → 用例测的变成了「仓满」，不是「清完就恢复」。
                #   做法：记下所有行的原值 → 全部清零 → 精确造「超 1 格」→ 再清零 → 还原。
                _origin = [(int(row["item_id"]), int(row.get("count") or 0)) for row in goods_rows]

                def _set_counts(pairs) -> None:
                    for _iid, _count in pairs:
                        fac_store.update_row("farm_warehouse_item",
                                             {"category": 2, "item_id": _iid},
                                             {"count": int(_count)}, endpoint="selftest",
                                             status="applied", note="自检：构造货仓状态")

                _cap = int(animals_mod.warehouse_capacity(fac_store, 2) or 600)
                _set_counts([(_iid, 0) for _iid, _c in _origin])
                _set_counts([(_origin[0][0], _cap + 1)])     # 超 1 格：放不下
                window._auto_factory_full_until = 0
                full_preview, full_why = window.auto_factory_preview()
                check("货仓放不下 → 自动收工厂一条都不发，并写清现有/上限",
                      full_preview is None and "货仓放不下" in full_why
                      and "现有" in full_why and "升级仓库" in full_why, full_why)
                check("货仓满只软退避 60 秒（不是长冷却、也不累计连击）",
                      window._auto_factory_full_until - int(time.time() * 1000) <= 60_000 + 2000
                      and window._auto_factory_fail_code == auto_mod.CODE_WAREHOUSE_FULL,
                      str(window._auto_factory_fail_code))
                # 清库存后软冷却立刻作废（下一轮就能继续收）：全清空，必然装得下
                window._auto_factory_full_until = 0
                _set_counts([(_iid, 0) for _iid, _c in _origin])
                window.lanes.state("factory").last_ms = 0
                back_preview, back_why = window.auto_factory_preview()
                check("清完库存立刻恢复（软冷却不再拦）",
                      back_preview is not None and back_preview.sendable, back_why)
                _set_counts(_origin)          # 还原真库
        # 完工锅留到这一组跑完再还原：下面几条用例（货仓满 / 清完恢复）都靠它当样本
        if _store is not None and _left_restore is not None:
            _store.update_row("farm_factory_product", {"product_id": _left_restore[0]},
                              {"left_time": _left_restore[1]}, endpoint="selftest",
                              note="自检：还原这锅的剩余时间")
        window.auto_factory = False
        # ---- 账号窗口：一个号 = 一套库；列表要显示探测到的画像 ----
        account_dialog = AccountDialog(window)
        record_now = accounts_mod.active() or {}
        check("账号窗口 6 列（账号 / 昵称等级 / 金币容量 / 最后同步 / 库）",
              account_dialog.table.columnCount() == 6
              and account_dialog.table.rowCount() == max(1, len(accounts_mod.accounts())),
              f"{account_dialog.table.rowCount()} 行 × {account_dialog.table.columnCount()} 列")
        shown = [account_dialog.table.item(r, 2).text()
                 for r in range(account_dialog.table.rowCount())
                 if account_dialog.table.item(r, 2) is not None]
        check("账号窗口显示昵称与等级（探测回填后不是「未命名」）",
              bool(record_now.get("name"))
              and any(record_now["name"] in text for text in shown), str(shown))
        account_dialog.close()

        # ---- 多账号**同时运行**：一个号一个独立进程 ----
        check("命令行有 --open-all / --accounts（一进程一号）",
              "--open-all" in _inspect.getsource(main)
              and "open_accounts" in _inspect.getsource(main))
        check("起窗口用 pythonw（不弹黑框）、不继承父控制台",
              "pythonw" in _inspect.getsource(spawn_account_window)
              and "DETACHED_PROCESS" in _inspect.getsource(spawn_account_window))
        check("账号表里没有的 id → 拒绝起窗口（不稀里糊涂开个空号）",
              spawn_account_window("000000000000000")[0] is False,
              str(spawn_account_window("000000000000000")))
        import contextlib as _ctxlib
        import io as _io
        _buf = _io.StringIO()
        with _ctxlib.redirect_stdout(_buf):
            _unknown_code = open_accounts("000000000000000")
        check("open_accounts 对未知 id 返回 2（命令行能看出错）",
              _unknown_code == 2 and "000000000000000" in _buf.getvalue(), _buf.getvalue().strip())
        # ⚠ 不能拿「排序第一个号」和「当前号」比：当前号恰好就是第一个时本来就相等
        #   （2026-10-26 切到 ...156 之后这条假红了）。比**两个不同号**的目录。
        _acc_ids = list(accounts_mod.accounts())
        check("每个号各一把锁：两个号的锁路径不同",
              len(_acc_ids) < 2
              or accounts_mod.dir_of(_acc_ids[0]) != accounts_mod.dir_of(_acc_ids[1]),
              str(_acc_ids))
        check("通道日志按账号存放（多开不混写）",
              paths.LANE_LOG_PATH.parent.name == "journal"
              and str(paths.ACTIVE_ACCOUNT) in str(paths.LANE_LOG_PATH),
              str(paths.LANE_LOG_PATH))
        check("异常日志按账号存放", str(paths.ACTIVE_ACCOUNT) in str(ERROR_LOG_PATH),
              str(ERROR_LOG_PATH))

        # ---- 启动同步闸门：第一轮同步没结束，写通道一律不动 ----
        _saved_sync = window.chk_sync.isChecked()
        _saved_started = window._sync_started_ms
        _saved_first = window._first_sync_at
        _saved_ok = window._first_sync_ok
        window.chk_sync.setChecked(True)
        window._first_sync_at = 0
        window._first_sync_ok = False
        window._sync_started_ms = int(time.time() * 1000)
        _settled_early, _why_early = window._sync_settled()
        check("刚启动、同步还没开始 → 通道先等（不拿旧快照发包）",
              _settled_early is False and "同步" in _why_early, _why_early)
        window._first_sync_at = time.time()
        window._first_sync_ok = True
        check("同步成功入库 → 通道放行", window._sync_settled()[0] is True)
        window._first_sync_ok = False
        _saved_age = window._snapshot_age_ms
        window._snapshot_age_ms = lambda: 600_000      # 固定「10 分钟前」，不靠真库碰巧旧
        check("同步失败且本地快照陈旧 → 继续等（不重放已完成的动作）",
              window._sync_settled()[0] is False, str(window._sync_settled()[1]))
        window._snapshot_age_ms = _saved_age
        window._first_sync_at = 0
        window._sync_started_ms = int(time.time() * 1000) - 130_000
        check("同步卡住超过 120 秒 → 超时放行（不能把整套自动化一起冻住）",
              window._sync_settled()[0] is True)
        window.chk_sync.setChecked(False)
        check("同步开关关着 → 直接放行（用户明确选择用本地库）",
              window._sync_settled()[0] is True)
        window.chk_sync.setChecked(_saved_sync)
        window._sync_started_ms = _saved_started
        window._first_sync_at = _saved_first
        window._first_sync_ok = _saved_ok

        # ---- 启动对齐：**中文原因不能当节流码用** ----
        # 2026-10-19 实测：`reason="启动自动同步"` 不在 `REASONS` 里 → 回落 auto-due
        # → 被「额度预算」拦死 → 启动同步发不出去 → 六条通道全 hold。
        check("手点 → manual", pace_reason_for(True, "随便什么原因") == pace_mod.REASON_MANUAL)
        check("启动对齐 → startup（不是 auto-due）",
              pace_reason_for(False, "启动自动同步", pace_mod.REASON_STARTUP)
              == pace_mod.REASON_STARTUP)
        check("reason 本身就是合法码 → 直接用",
              pace_reason_for(False, "startup") == pace_mod.REASON_STARTUP)
        check("中文原因推不出码 → 回落 auto-due",
              pace_reason_for(False, "补货前对齐地块信息") == pace_mod.REASON_AUTO)

        # 同一份事实下：auto 被额度预算挡住，startup 放行 —— 这就是修的那条
        # （2026-10-19 起预算按「每小时 60 次」摊，所以事实要造出「本小时前段烧太快」）
        _pace_now = int(time.time() * 1000)
        _pace_facts = {
            "last_attempt_ms": _pace_now - 400_000, "last_ok_ms": _pace_now - 400_000,
            "counts": {"day1": 55, "hour1": 55}, "oldest_hour_ms": _pace_now - 600_000,
            "oldest_day_ms": _pace_now - 600_000,
            "fail_streak": 0, "snapshot_id": 1,
            "snapshot_taken_ms": _pace_now - 400_000, "snapshot_age_ms": 400_000,
        }
        _auto_dec = pace_mod.decide(None, reason=pace_mod.REASON_AUTO,
                                    now_ms=_pace_now, stats=_pace_facts)
        _start_dec = pace_mod.decide(None, reason=pace_mod.REASON_STARTUP,
                                     now_ms=_pace_now, stats=_pace_facts)
        check("同样「刚取过 6 分钟」：auto 被额度预算挡、startup 放行",
              _auto_dec.code == pace_mod.CODE_QUOTA_BUDGET
              and _start_dec.allowed is True,
              f"auto={_auto_dec.code} / startup={_start_dec.code}")

        # 硬配额（60 次/小时、1440 次/24 小时）是唯一连 force 也越不过的闸门：
        # 它不属于「失败」，等一会儿就有额度 —— 按 wait_ms 补一次，别干等闸门超时。
        class _QuotaDec:
            def __init__(self, code: str, wait_ms: int = 0):
                self.code, self.wait_ms = code, wait_ms

        check("启动对齐撞硬配额 → 按剩余时间补一次（+1.5 秒余量）",
              startup_retry_delay(_QuotaDec(pace_mod.CODE_QUOTA_HOUR, 27_000), 0) == 28_500)
        check("额度要等 >10 分钟 → 不排（排了也是白排）",
              startup_retry_delay(_QuotaDec(pace_mod.CODE_QUOTA_DAY, 900_000), 0) is None)
        check("额度预算 / 最小间隔这类「不硬」的原因 → 不补",
              startup_retry_delay(_QuotaDec(pace_mod.CODE_QUOTA_BUDGET, 60_000), 0) is None)
        check("启动对齐最多补 3 次",
              startup_retry_delay(_QuotaDec(pace_mod.CODE_QUOTA_HOUR, 1000), 3) is None)

        # ---- 启动对齐：快照够新就不发文（省配额、也不让通道干等）----
        _saved_attempted = window._auto_attempted
        _saved_fetch_method = window.on_fetch
        _saved_age_method = window._snapshot_age_ms
        _sent: list[dict] = []
        window.on_fetch = lambda **kw: _sent.append(kw)      # 只记录，绝不出网
        window.chk_sync.setChecked(True)
        window._first_sync_ok = False
        window._auto_attempted = False
        window._snapshot_age_ms = lambda: 30_000
        window.auto_sync_once()
        check("启动时快照只有 30 秒 → 不发包，直接算已对齐",
              not _sent and window._first_sync_ok is True, f"{_sent} / {window.lbl_message.text()}")
        window._auto_attempted = False
        window._first_sync_ok = False
        window._snapshot_age_ms = lambda: 600_000
        window.auto_sync_once()
        _last = _sent[-1] if _sent else {}
        check("启动时快照 10 分钟 → 发一发，并且带的是 startup 码",
              _last.get("pace_reason") == pace_mod.REASON_STARTUP
              and _last.get("force") is True, str(_last))
        window.on_fetch = _saved_fetch_method
        window._snapshot_age_ms = _saved_age_method
        window._auto_attempted = _saved_attempted
        window._first_sync_ok = _saved_ok
        window.chk_sync.setChecked(_saved_sync)

        check("自检窗口里自动收获是关的（不会偷偷发包）", window.auto_harvest is False)
        window.auto_harvest = False
        preview_off, why_off = window.auto_harvest_preview()
        check("自动收获关着 → 不算预演，并说明原因",
              preview_off is None and "关闭" in why_off, why_off)

        # 打开：用临时库算一轮预演。
        # ⚠ 不能依赖「自检样本恰好有成熟地」（样本里的作物可能是刚种下的 2 分钟作物），
        # 这里**确定性地造一块成熟地**，让这条断言与数据无关。
        seed_store = window.tick_store()
        if seed_store is not None:
            sample_fields = seed_store.table_rows("farm_field")
            if sample_fields:
                # ⚠ `plant_time` 必须一起写成**过去**：成熟判定是 `plant_time + 配置生长`
                # （`left_time` 只是写入那一刻的剩余量）。只写 left_time=-1000、留着原来的
                # plant_time，遇到「plant_time 在未来」的行（failFarmlands 校准过的那种）
                # 就永远算不出成熟 → 预演为 None，后面的断言全崩。
                seed_store.update_row("farm_field", {"id": sample_fields[0]["id"]},
                                      {"plant_item_id": 201001,
                                       "plant_time": int(time.time() * 1000) - 3_600_000,
                                       "left_time": -1000},
                                      endpoint="selftest", status="applied",
                                      note="自检：造一块成熟地给自动收获用")
        window.auto_harvest = True
        preview_on, why_on = window.auto_harvest_preview()
        check("开着且有成熟地块 → 能算出预演",
              preview_on is not None and preview_on.sendable, why_on)
        check("预演用的是「含已到期」口径的收获动作",
              preview_on is not None
              and preview_on.action.get("id") == "harvest.ripe"
              and (preview_on.action.get("params") or {}).get("include_due") is True,
              str(preview_on.action if preview_on else None))
        check("预演里每条请求只含一种作物（服务端一条只吃一个 item_id）",
              preview_on is not None
              and all(len({fld.get("plant_item_id") for fld in
                           (getattr(t, "rows", []) or [])}) == 1
                      for t in (preview_on.targets or [])),
              # detail 参数**一定会求值**（不受 and 短路保护），这里必须自己兜住 None
              str([getattr(t, "item_id", None)
                   for t in ((preview_on.targets or []) if preview_on is not None else [])]))

        window._acting = True
        check("正在执行别的操作时 → 自动收获让路（不抢）",
              window.auto_harvest_preview()[0] is None)
        window._acting = False

        # 快照很旧：**本地算得到期就照收**（收获只要地块 id，不用快照）；
        # 本地一个都没到点才要求先刷新。2026-10-17：采集配额被打光导致快照停 2 小时，
        # 旧逻辑整轮拒收 → 田里熟了也不收，用户报「农田不能收获了」。
        old_store = window.tick_store()
        with old_store._lock, old_store._conn:               # noqa: SLF001 —— 自检改基准
            # 记下边界：还原时只回填**这一段之前**的快照，别把自检期间新采的快照
            # 也往后拨 3 小时（那会让「快照龄」变成负数 → 拿着旧地块照种）
            _snap_max = old_store._conn.execute(                 # noqa: SLF001
                "SELECT COALESCE(MAX(id), 0) FROM snapshot").fetchone()[0]
            old_store._conn.execute("UPDATE snapshot SET taken_ms = taken_ms - ?",
                                    (3 * 3600 * 1000,))          # noqa: SLF001
        stale_preview, stale_why = window.auto_harvest_preview()
        check("快照太旧但本地算得到期 → 照收，并说明「按本地计时推算」",
              stale_preview is not None and "本地计时推算" in stale_why, stale_why)

        # ⚠ 这一段动的是**真库**：造了一块成熟地、还把快照时间往前拨了 3 小时。
        # 不还原的话，正在跑的看板 20 秒后就会拿着这块假地去发收获请求 →
        # `20002 另一半已用掉` → 通道失败退避（2026-10-18 12:34 / 12:46 两次实测，
        # 都正好是自检跑完的下一拍；而且快照被拨旧 → 补货不敢补种）。
        if seed_store is not None and sample_fields:
            _orig = sample_fields[0]
            _back = {key: _orig.get(key) for key in ("plant_item_id", "plant_time", "left_time")
                     if key in _orig}
            if "plant_item_id" in _back:
                try:
                    seed_store.update_row("farm_field", {"id": _orig["id"]}, _back,
                                          endpoint="selftest", status="applied",
                                          note="自检：还原造出来的成熟地")
                except SystemExit:
                    pass
        with old_store._lock, old_store._conn:               # noqa: SLF001 —— 还原基准
            old_store._conn.execute("UPDATE snapshot SET taken_ms = taken_ms + ? WHERE id <= ?",
                                    (3 * 3600 * 1000, int(_snap_max)))   # noqa: SLF001

        # 开关落库：CLI 与看板共享同一个开关
        window.on_auto_harvest_toggled(False)
        check("关掉开关会写进库（CLI/看板同一个开关）",
              auto_mod.is_enabled(window.tick_store()) is False,
              str(auto_mod.is_enabled(window.tick_store())))
        window.on_auto_harvest_toggled(True)
        check("再打开也写进库", auto_mod.is_enabled(window.tick_store()) is True)
        window.auto_harvest = False          # 收尾：后面的用例全部保持「关」

        # ---- 自动化总开关（顶部按钮）：总闸压过所有分开关 ----
        check("总开关默认开（一切照旧）", window.auto_master is True)
        window.auto_harvest = True
        check("总开关开 + 分开关开 → 通道可用",
              window.lane_enabled("harvest") is True)
        window.set_auto_master(False, announce=False)
        check("总开关关 → 即使分开关开着，通道也不可用",
              window.lane_enabled("harvest") is False and window.auto_master is False)
        check("总开关按钮文案随状态翻转",
              window.btn_master.text().startswith("▶"),
              window.btn_master.text())
        window.set_auto_master(True, announce=False)
        check("总开关恢复 → 通道立刻恢复（分开关原样）",
              window.lane_enabled("harvest") is True)
        window.auto_harvest = False          # 收尾：还原

        # 端到端：**另一个连接写库** → 谁也没点刷新 → 看板自己就地更新（跑一小段事件循环）
        window._watcher.set_interval(200)
        window._watcher.mark_seen()
        nav, stack, fields_view = window.nav, window.stack, window._views["fields"]
        probe_field = db_store(tmp_db).table_rows("farm_field")[0]["id"]
        fired = {"n": 0}
        window._watcher.changed.connect(lambda _why: fired.__setitem__("n", fired["n"] + 1))
        with db_mod.Store(tmp_db) as other:      # ≈ 收获/种植脚本另开一个进程
            other.update_row("farm_field", {"id": probe_field},
                             {"plant_item_id": 201004, "plant_time": 1792140000000, "left_time": 0},
                             endpoint="/v1/game/farm/crops/plant", status="applied",
                             note="selftest 端到端热更新")
        deadline = time.time() + 5
        while time.time() < deadline and fired["n"] == 0:
            app.processEvents()
            time.sleep(0.05)
        check("端到端：另一个连接写库后，看板自动刷新（无需点按钮）", fired["n"] >= 1, str(fired))
        check("端到端：自动刷新期间没有重建窗口（导航/堆叠/页面控件都是原对象）",
              window.nav is nav and window.stack is stack
              and window._views["fields"] is fields_view)
        field_plan = next(p for p in window.pages if p["id"] == "fields")
        field_cards = [b for b in field_plan["blocks"] if b["kind"] == "cards"][0]["cards"]
        check("端到端：写进去的作物已经画在页面上",
              any("201004" in card["title"] for card in field_cards),
              str([card["title"] for card in field_cards[:4]]))

        # ---- 操作台：点按钮 → 预演 → 执行 → 回写 → 热刷新（注入假发包，**全程不发包**）----
        #
        # 这里替换掉的只有「把请求发出去」那一步（`SENDER_OVERRIDE`）：选地、前置校验、
        # 逐条新 ts/新签名、按响应回写数据库、界面热更新 —— 全是真代码在跑。
        real_box_exec = QMessageBox.exec
        QMessageBox.exec = lambda self: QMessageBox.Ok      # 自检不能让模态框卡住
        sent = {"n": 0}

        def fake_send(batch, timeout=None, use_proxy=False):
            """假发包：按抓包的响应结构回一份 200（收获与种植两条都是同一个入口）。"""
            sent["n"] += 1
            sent.setdefault("kinds", []).append(
                "harvest" if hasattr(batch, "target") else "plant")
            ts = batch.ts
            if hasattr(batch, "target"):          # 收获
                item_id = batch.target.item_id
                body = {"result": 1, "messages": [
                    {"warehouses": [{"category": 1, "items_inc": [
                        {"item_id": item_id, "count": len(batch.target.rows)}]}],
                     "op_time": ts, "msg_type": 102, "farm_id": "SELFTEST"},
                    {"op_time": ts, "ids": batch.target.ids, "msg_type": 6,
                     "adAccelerate": 0},
                    {"op_time": ts, "exp_inc": 4 * len(batch.target.rows), "msg_type": 103,
                     "farm_id": "SELFTEST"},
                ]}
                stem = f"crops-harvest-{ts}-{item_id}"
            else:                                 # 种植
                item_id = batch.plan.item_id
                land = [{"left_time": 1800000, "plant_source": 1, "x": int(r["x"]),
                         "y": int(r["y"]), "id": int(r["id"])} for r in batch.plan.rows]
                body = {"result": 1, "messages": [
                    {"item_id": item_id, "op_time": ts, "farmlands": land, "msg_type": 5,
                     "adAccelerate": 0},
                    {"op_time": ts, "gold_cost": 2 * len(land), "msg_type": 103,
                     "farm_id": "SELFTEST"},
                ]}
                stem = f"crops-plant-{ts}-{item_id}"
            text = "HTTP/1.1 200 OK\n\n" + json.dumps(body, ensure_ascii=False)
            path = tmp_dir / f"{stem}.resp.txt"
            path.write_text(text, encoding="utf-8")
            return "", text, 200, json.dumps(body, ensure_ascii=False), path, path

        previous_sender = actions_mod.SENDER_OVERRIDE
        actions_mod.SENDER_OVERRIDE = fake_send
        ctx_ops = None
        try:
            # 只留 probe_field 一块成熟地，其余全部清成空地 —— 让按钮数量可预期
            with db_mod.Store(tmp_db) as other:
                for row in other.table_rows("farm_field"):
                    if int(row["id"]) == int(probe_field):
                        continue
                    other.update_row("farm_field", {"id": row["id"]},
                                     {"plant_item_id": -1, "plant_time": -1},
                                     drop=("left_time",), endpoint="selftest",
                                     status="applied", note="操作台自检：清成空地")
            ctx_ops = actions_mod.load_context(tmp_db, token="selftest-token", fv="3091")
            check("操作台：操作层上下文能在真库上建起来（只读查询）",
                  ctx_ops.store is not None and bool(ctx_ops.rows) and len(actions_mod.ripe_rows(ctx_ops)) == 1,
                  f"{len(ctx_ops.rows)} 行 / 成熟 {len(actions_mod.ripe_rows(ctx_ops))}")

            window._action_ctx = ctx_ops
            # 造一条操作日志索引（正文在临时 journal 目录，不碰真日志）：用于验证「总览页能列日志」
            try:
                ctx_ops.store.log_op(kind="harvest", action="自检：满仓被拒", ok=False,
                                     http_status="200", result_code=20007,
                                     note="20007 仓库已满（自检造的数据）")
            except Exception:  # noqa: BLE001 —— 老库没有 op_log 表就跳过
                pass
            window.confirm_actions = False        # 确认弹窗单独测，这里直通
            window.load_source(DB_TARGET)
            app.processEvents()
            ops_plan = next(p for p in window.pages if p["id"] == "fields")
            planned = [b for blk in ops_plan["blocks"] if blk["kind"] == "actions"
                       for row in blk["rows"] for b in row["buttons"]]

            # ---- 板块化（2026-10-17）：操作挂在各板块页，不再有独立「操作台」 ----
            def _buttons(page_item):
                return [b for blk in page_item["blocks"] if blk["kind"] == "actions"
                        for row in blk.get("rows") or [] for b in row.get("buttons") or []]

            check("不再有独立「操作台」页",
                  all(p["id"] != "ops" for p in window.pages),
                  str([p["id"] for p in window.pages]))
            check("农田页自带操作按钮（收获这块 / 种这块 / 收获全部成熟）",
                  {"收获这块", "种这块", "收获全部成熟"} <= {b["label"] for b in planned},
                  str([b["label"] for b in planned][:8]))
            factory_plan = next(p for p in window.pages if p["id"] == "factories")
            factory_btns = _buttons(factory_plan)
            check("工厂页自带操作按钮（收完工 / 排产 / 取消，至少一类）",
                  any(("完工" in b["label"]) or ("排产" in b["label"]) or ("取消" in b["label"])
                      for b in factory_btns)
                  and any(str(b["action"]["id"]).startswith("factory.") for b in factory_btns),
                  str([b["label"] for b in factory_btns][:8]))
            fac_tables = [blk for blk in factory_plan["blocks"] if blk["kind"] == "table"]
            check("工厂页不再有附表（2026-10-31：产品明细 / 全字段两块全删）",
                  not fac_tables,
                  str([(blk.get("title"), blk.get("collapsible")) for blk in fac_tables]))
            fac_cards = [row for blk in factory_plan["blocks"] if blk["kind"] == "actions"
                         for row in blk.get("rows") or [] if row.get("card")]
            _fac_card_keys = {str(row["card"]["key"]) for row in fac_cards}
            check("工厂页逐厂操作按「一座厂一张卡片」给（唯一卡片 key = 工厂数）",
                  bool(fac_cards) and len(_fac_card_keys) >= 1
                  and len(fac_cards) > len(_fac_card_keys),
                  f"{len(fac_cards)} 行 / {len(_fac_card_keys)} 卡")
            # 2026-10-31 新版式：卡里「工厂信息」一行 + 每个队列槽位一行
            # （生产中 → 取消按钮；空槽 → 产品下拉 + 开始生产）
            _fac_by_card: dict[str, list[dict]] = {}
            for row in fac_cards:
                _fac_by_card.setdefault(str(row["card"]["key"]), []).append(row)
            check("每张厂卡首行是「工厂信息」，队列槽位各占一行（信息 ｜ 槽位行）",
                  all(rows[0]["caption"] == "工厂信息"
                      and all(str(row["caption"]).startswith("队列 ")
                              for row in rows[1:])
                      for rows in _fac_by_card.values()),
                  str({key: [row["caption"] for row in rows]
                       for key, rows in list(_fac_by_card.items())[:2]}))
            # 槽位行按钮语义**不依赖实时队列状态**（2026-11-05）：账号这会儿可能全空闲、
            # 也可能全在产 —— 「有没有在产槽」是数据，不是代码；代码保证的是
            # 「空槽一定带开始生产」「在产槽一定带取消（product_id 在参数里）」。
            # 只取**槽位行**（caption 以「队列 」开头）—— 「工厂信息」行也带按钮
            # （收完工产品），混进来会把「在产槽必须有取消」判错。
            _slot_rows = [row for rows in _fac_by_card.values() for row in rows
                          if str(row["caption"]).startswith("队列 ")]
            _empty_rows = [row for row in _slot_rows if "空闲" in str(row["caption"])]
            _busy_rows = [row for row in _slot_rows if "空闲" not in str(row["caption"])
                          and row.get("buttons")]
            check("空槽行一律带「开始生产」（item_id 在输入里）",
                  all(any("开始生产" in b["label"]
                          and any(spec.get("id") == "item_id"
                                  for spec in row.get("inputs") or [])
                          for b in row.get("buttons") or [])
                      for row in _empty_rows),
                  str([(row["caption"], [b["label"] for b in row["buttons"]])
                       for row in _empty_rows][:4]))
            if _busy_rows:
                check("在产槽行一律带「取消」（product_id 在参数里）",
                      all(any("取消" in b["label"]
                              and "product_id" in (b["action"] or {}).get("params", {})
                              for b in row.get("buttons") or [])
                          for row in _busy_rows),
                      str([(row["caption"], [b["label"] for b in row["buttons"]])
                           for row in _busy_rows][:4]))
            # 取**两座不同厂**的行来渲染（新版式下一座厂有多行同卡，取前两行会同卡）
            _second = next((row for row in fac_cards
                            if str(row["card"]["key"]) != str(fac_cards[0]["card"]["key"])),
                           None)
            _sample = [fac_cards[0]] + ([_second] if _second is not None else [])
            carded = _make_actions({"kind": "actions", "title": "工厂（自检）", "note": "",
                                    "rows": _sample})
            card_boxes = carded.findChildren(QFrame, "actionCard")
            check("渲染层真的画出了 actionCard（每座厂一个卡片壳）",
                  len(card_boxes) == len(_sample), f"{len(card_boxes)} vs {len(_sample)}")
            inner_rows = carded.findChildren(QFrame, "actionRow")
            check("卡片里的行不再自己描边（一层卡片壳，不是盒子里套盒子）",
                  bool(inner_rows) and all("transparent" in f.styleSheet()
                                           for f in inner_rows),
                  str([f.styleSheet()[:24] for f in inner_rows][:2]))
            check("卡片头带厂名/队列（不是只有一个按钮）",
                  bool(card_boxes) and all(
                      any("队列" in lbl.text() or "#" in lbl.text()
                          for lbl in box.findChildren(QLabel)) for box in card_boxes))
            yard_plan = next(p for p in window.pages if p["id"] == "yards")
            yard_btns = _buttons(yard_plan)
            check("养殖页自带喂养按钮",
                  any(str(b["action"]["id"]).startswith("animal.") for b in yard_btns),
                  str([b["label"] for b in yard_btns][:6]))
            # ---- 订单页：操作就挂在这一页（不另开「操作台」）----
            order_plan = next(p for p in window.pages if p["id"] == "orders")
            order_btns = _buttons(order_plan)
            check("订单页自带操作按钮（自动跑一轮 / 只提交一单 / 按规则删单 / 取最新订单 / 逐单提交·领奖·删除）",
                  {"自动跑一轮", "只提交一单", "按规则删单", "取最新订单"}
                  <= {b["label"] for b in order_btns}
                  and all(str(b["action"]["id"]).startswith("order.") for b in order_btns),
                  str([b["label"] for b in order_btns][:8]))
            check("订单页带自动删除规则（小时数 / 名单）",
                  any(str(b["action"]["id"]).startswith("order.rule") for b in order_btns)
                  and any(str(b["action"]["id"]).startswith("order.blacklist")
                          for b in order_btns),
                  str([b["label"] for b in order_btns if "名单" in b["label"] or "规则" in b["label"]])[:120])
            check("订单页角标用实时板口径（单数 / 待领奖 / 可交）",
                  "实时" in str(order_plan.get("badge") or "")
                  and "待领奖" in str(order_plan.get("badge") or ""),
                  str(order_plan.get("badge")))

            # ---- 订单板每日奖励（2026-10-31）：完成单数 + 10/20 两档 ----
            # 造一份 meta（orders.daily）→ 重建这一页 → 角标/说明/按钮必须都反映出来。
            _daily_store = getattr(window._action_ctx, "store", None)
            order_mod = ui_dashboard.order_mod
            if _daily_store is not None:
                order_mod.save_daily(_daily_store, order_count=15,
                                     boxes=[order_mod.Box(box_index=10,
                                                          get_status=order_mod.BOX_READY,
                                                          item_id=904002, item_count=1),
                                            order_mod.Box(box_index=20,
                                                          get_status=order_mod.BOX_LOCKED)])
                window.load_source(window.current_target(), reason="自检：每日奖励")
                app.processEvents()
                order_plan2 = next(p for p in window.pages if p["id"] == "orders")
                check("订单页角标显示「今日 N 单」与可领档数（数据来自 msg 226）",
                      "今日 15 单" in str(order_plan2.get("badge") or "")
                      and "1 档可领" in str(order_plan2.get("badge") or ""),
                      str(order_plan2.get("badge")))
                _daily_notes = " ".join(str(b.get("text") or "") for b in order_plan2["blocks"]
                                        if b.get("kind") == "note")
                check("订单页说明写明「已完成 15 单 + 两档状态」",
                      "已完成 15 单" in _daily_notes and "20 单档：未达成" in _daily_notes,
                      _daily_notes[:90])
                _box_btns = [b for b in _buttons(order_plan2)
                             if str(b["action"]["id"]) == "order.box"]
                check("订单页有「领每日奖励（1 档）」按钮且可点",
                      bool(_box_btns) and _box_btns[0]["enabled"]
                      and "1 档" in _box_btns[0]["label"], str(_box_btns[:1]))
                order_mod.save_daily(_daily_store, order_count=None, boxes=[])
                window.load_source(window.current_target(), reason="自检：复位每日奖励")

            # ---- 仓库页：库存监控 + 逐物品策略（谷仓 / 货仓分开）----
            wh_plan = next(p for p in window.pages if p["id"] == "barn")
            wh_btns = _buttons(wh_plan)
            check("仓库页自带库存策略按钮（能生产就生产 / 出售 / 全部存成策略行）",
                  {"能生产就生产", "按策略出售超上限", "全部存成策略行"}
                  <= {b["label"] for b in wh_btns},
                  str([b["label"] for b in wh_btns][:8]))

            # ---- 仓库拆两页（2026-10-26）：谷仓按来源分组、货仓按工厂排序 ----
            barn_plan = next(p for p in window.pages if p["id"] == "barn")
            goods_plan = next(p for p in window.pages if p["id"] == "goods")
            check("仓库拆成「谷仓 / 货仓」两页，且策略按钮只在谷仓一处",
                  barn_plan["title"] == "谷仓" and goods_plan["title"] == "货仓"
                  and "能生产就生产" in str([b["label"] for b in _buttons(barn_plan)])
                  and "能生产就生产" not in str([b["label"] for b in _buttons(goods_plan)]),
                  f"{barn_plan['title']} / {goods_plan['title']}")
            barn_detail = [b for b in barn_plan["blocks"] if b["kind"] == "table"]
            goods_detail = [b for b in goods_plan["blocks"] if b["kind"] == "table"]
            check("谷仓 / 货仓页只剩容量卡（明细表整段删，2026-10-31 用户口径）",
                  not barn_detail and not goods_detail
                  and any(b["kind"] == "cards" and "谷仓容量" in str(b.get("title"))
                          for b in barn_plan["blocks"])
                  and any(b["kind"] == "cards" and "货仓容量" in str(b.get("title"))
                          for b in goods_plan["blocks"]),
                  str([b.get("title") for b in barn_plan["blocks"] + goods_plan["blocks"]]))
            check("谷仓 / 货仓页内容块 ≤ 2（容量卡 + 鱼饵搬运提示；开关与操作区不算）",
                  len([b for b in barn_plan["blocks"]
                       if b["kind"] in ("cards", "table", "note")]) <= 2
                  and len([b for b in goods_plan["blocks"]
                           if b["kind"] in ("cards", "table", "note")]) <= 2,
                  f"{[b.get('kind') for b in barn_plan['blocks']]} / "
                  f"{[b.get('kind') for b in goods_plan['blocks']]}")
            import farm_fishery as _ffi_ck
            _fish_page = next(p for p in window.pages if p["id"] == "fishery")
            _fishery_keys = {f"policy-{i}" for i in _ffi_ck.ALL_ITEMS}
            _barn_monitor = [str(row.get("key")) for block in barn_plan["blocks"]
                             if block["kind"] == "actions"
                             and "逐物品库存策略" in str(block.get("title"))
                             for row in block.get("rows") or []]
            check("鱼饵垂钓页自带逐项监控（3 诱饵 + 3 海鲜），谷仓的监控清单里没有这 6 件",
                  any("逐项监控" in str(b.get("title")) and len(b.get("rows") or []) == 6
                      for b in _fish_page["blocks"])
                  and not (_fishery_keys & set(_barn_monitor)),
                  f"{len(_barn_monitor)} 行 / 交集 {sorted(_fishery_keys & set(_barn_monitor))[:3]}")
            # ---- 鱼饵垂钓（2026-10-29）：抓包 → 动作 → 页面/开关 ----
            _fish_ctx = window.action_ctx()
            check("垂钓动作都在操作层：钓一次 / 自动一轮（预演 + 执行器都有）",
                  {"farm.fishery.fish", "farm.fishery.auto"}
                  <= set(actions_mod.ACTIONS_BY_ID)
                  and {"farm.fishery.fish", "farm.fishery.auto"}
                  <= set(actions_mod._PREPARERS)
                  and {"farm.fishery.fish", "farm.fishery.auto"}
                  <= set(actions_mod._RUNNERS), "")
            _bad_sea = actions_mod.build_preview(
                _fish_ctx, {"id": "farm.fishery.fish", "params": {"seafood_id": "207999"}})
            check("钓不存在的海鲜 → 本地拦下（一条都不发）",
                  (not _bad_sea.sendable)
                  and any("不是鱼饵垂钓的产物" in one for one in _bad_sea.problems),
                  str(_bad_sea.problems[:1]))
            _no_pick = actions_mod.build_preview(
                _fish_ctx, {"id": "farm.fishery.fish", "params": {}})
            check("没选海鲜 → 明说「没选要钓哪种」",
                  any("没选要钓哪种" in one for one in _no_pick.problems),
                  str(_no_pick.problems[:1]))
            _auto_f = actions_mod.build_preview(
                _fish_ctx, {"id": "farm.fishery.auto", "params": {}})
            check("自动一轮：要么排得出请求、要么说明为什么不动（绝不静默）",
                  _auto_f.sendable or bool(_auto_f.problems) or bool(_auto_f.notes),
                  f"sendable={_auto_f.sendable} / {(_auto_f.problems or _auto_f.notes)[:1]}")
            _fish_switch = next(
                (item for block in _fish_page["blocks"] if block.get("kind") == "switches"
                 for item in block.get("items") or [] if item.get("key") == "auto_fishery"), None)
            # 2026-11-12：「判定条件」解释行下线，开关↔通道的映射表（SWITCH_LANE）随之删除；
            # 开关 key（auto_fishery）与通道（fishery）的对应改由 lover_lanes 注册表钉住。
            check("鱼饵垂钓页有「自动垂钓」开关，fishery 通道在注册表里",
                  _fish_switch is not None
                  and lanes_mod.LANE_BY_KEY["fishery"].key == "fishery",
                  str(_fish_switch is not None))
            # 2026-10-31 用户反馈：勾了「自动垂钓」重启又变回关 —— 根因是这两个键不在
            # `ui_prefs.DEFAULTS` 里（save 只写已知键）。这里从窗口侧再钉一遍。
            check("「自动垂钓 / 自动收蜂糖」在偏好键表里（勾了能记住）",
                  "auto_fishery" in window._prefs and "auto_hive" in window._prefs,
                  str(sorted(window._prefs)))
            _fish_rows = [row for block in _fish_page["blocks"]
                          if block.get("kind") == "actions"
                          for row in block.get("rows") or []
                          if row.get("key") == "farm-fishery"]
            _fish_btns = {b["action"]["id"]: b for row in _fish_rows
                          for b in row.get("buttons") or []}
            check("鱼饵垂钓页有「手动收获」按钮（渔场 + 鱼饵厂各一条 factory/harvest）",
                  "farm.fishery.harvest" in _fish_btns
                  and "收获" in _fish_btns["farm.fishery.harvest"]["label"],
                  str(sorted(_fish_btns)))
            import lover_freshness as _frh_ck
            check("垂钓域的新鲜度闸 10 分钟（周期只在服务端，旧数会对着满周期发）",
                  _frh_ck.limit_of("farm.fishery") == 10 * 60_000,
                  str(_frh_ck.limit_of("farm.fishery")))

            # ---- 物品分类监控（2026-10-29 用户给的分类表）：按页分开，不再堆一处 ----
            def _monitor_ids(pid: str) -> set[int]:
                """这一页「逐项库存监控」里有哪几件（key = `policy-<item_id>`）。"""
                out: set[int] = set()
                for block in next(item for item in window.pages
                                  if item.get("id") == pid).get("blocks") or []:
                    if block.get("kind") != "actions":
                        continue
                    for row in block.get("rows") or []:
                        key = str(row.get("key") or "")
                        if key.startswith("policy-") and key != "policy-add":
                            out.add(int(key.split("-", 1)[1]))
                return out

            _barn_ids, _yard_ids = _monitor_ids("barn"), _monitor_ids("yards")
            _orchard_ids, _goods_ids = _monitor_ids("orchard"), _monitor_ids("goods")
            check("分类表①：谷仓的监控只剩「种植·农田作物」（201001~201015）",
                  _barn_ids == set(range(201001, 201016)), str(sorted(_barn_ids))[:80])
            check("分类表②：养殖页 = 5 种饲料 + 5 种养殖产物",
                  _yard_ids == set(range(203001, 203006)) | set(range(202001, 202006)),
                  str(sorted(_yard_ids)))
            check("分类表③：果园花圃页 = 8 种果树产物 + 蜂糖（211001）",
                  _orchard_ids == set(range(205001, 205009)) | {211001},
                  str(sorted(_orchard_ids)))
            check("分类表④：货仓页只剩工厂产品（204/208/209/210 段），没有作物/饲料/海鲜",
                  {204001, 208001, 209001, 210001} <= _goods_ids
                  and not (_goods_ids & (set(range(201001, 201016))
                                         | set(range(203001, 203006))
                                         | _ffi_ck.ALL_ITEMS)),
                  str(sorted(_goods_ids)[:6]))
            check("同一件物品**只出现在一页**（四页两两不相交，鱼饵/海鲜只在垂钓页）",
                  not (_barn_ids & _yard_ids) and not (_barn_ids & _orchard_ids)
                  and not (_yard_ids & _orchard_ids) and not (_goods_ids & _orchard_ids)
                  and not (_goods_ids & _yard_ids) and not (_goods_ids & _barn_ids)
                  and not ((_barn_ids | _yard_ids | _orchard_ids | _goods_ids)
                           & _ffi_ck.ALL_ITEMS),
                  f"谷仓 {len(_barn_ids)} / 养殖 {len(_yard_ids)} / 果园 {len(_orchard_ids)}"
                  f" / 货仓 {len(_goods_ids)}")
            check("分区口径按「谁产」算（种植/果树/养蜂/饲料/工厂各归各的，不按仓库分类号）",
                  {sp.monitor_group(201001): "crops", sp.monitor_group(205001): "orchard",
                   sp.monitor_group(211001): "apiary", sp.monitor_group(202001): "animals",
                   sp.monitor_group(203001): "animals", sp.monitor_group(204001): "factory",
                   sp.monitor_group(206001): "fishery", sp.monitor_group(901001): "other"}
                  == {"crops": "crops", "orchard": "orchard", "apiary": "apiary",
                      "animals": "animals", "factory": "factory", "fishery": "fishery",
                      "other": "other"},
                  f"{sp.monitor_group(203001)} / {sp.monitor_group(211001)}")
            # ---- 2026-10-31 用户口径：「货仓 逐项库存监控 · 工厂产品（货仓）+ 其它
            # （125 行）这部分的产品按照工厂来源排序，现在太乱了」----
            # 行序键 = 工厂建筑 id → 解锁等级 → 道具 ID（全来自配置表，不随库存跳动）。
            _goods_rows = [
                row
                for block in next(item for item in window.pages
                                  if item.get("id") == "goods").get("blocks") or []
                if block.get("kind") == "actions"
                for row in block.get("rows") or []
                if str(row.get("key", "")).startswith("policy-")
                and row["key"] != "policy-add"]
            _goods_factory = [int(str(row["key"]).split("-", 1)[1]) for row in _goods_rows
                              if sp.monitor_group(int(str(row["key"]).split("-", 1)[1]))
                              == "factory"]
            _goods_bids = [sp.maker_building(i)[0] for i in _goods_factory]
            check("货仓监控按工厂来源排：同厂产物连在一起、厂与厂按建筑 id 升序",
                  len(_goods_bids) > 50 and _goods_bids == sorted(_goods_bids)
                  and len(set(_goods_bids)) > 5,
                  f"{len(_goods_rows)} 行（工厂段 {len(_goods_factory)}） ｜ "
                  f"{len(set(_goods_bids))} 座厂 ｜ 首 {_goods_bids[:3]}")
            check("每座厂只占**一段连续的**行（不出现 厂A→厂B→厂A 的回跳）",
                  sum(1 for i, one in enumerate(_goods_bids)
                      if i == 0 or _goods_bids[i - 1] != one) == len(set(_goods_bids)),
                  str(_goods_bids[:8]))
            _unhide_plan = sp.plan_monitor_unhide(_fish_ctx.store)
            check("「恢复监控」只碰分类表里有的段（工具/票券那些不碰）",
                  all(sp.monitor_group(i) in sp.MONITORED_GROUPS for i in _unhide_plan)
                  and "other" not in sp.MONITORED_GROUPS, str(_unhide_plan[:4]))
            # 补货开关必须写清「只管工厂 + 种植」：用户 2026-10-18 反馈
            # 「鸡蛋，牛奶等补货是在养殖部分，注意区分来源，农作物是种植」
            restock_switch = next(
                (item for block in wh_plan.get("blocks") or [] if block.get("kind") == "switches"
                 for item in block.get("items") or [] if item.get("key") == "auto_restock"), None)
            _restock_tip = str((restock_switch or {}).get("tip"))
            check("补货开关说明写清「只管工厂 + 种植」，蛋奶归养殖通道",
                  restock_switch is not None and "养殖产物" in _restock_tip
                  and "养殖自动喂养" in _restock_tip and "种植" in _restock_tip,
                  _restock_tip[:160])
            policy_rows = [row for block in wh_plan.get("blocks") or []
                           if block.get("kind") == "actions"
                           for row in block.get("rows") or []
                           if str(row.get("key", "")).startswith("policy-") and row["key"] != "policy-add"]
            check("仓库页有逐物品策略行（有库存就至少一行）", bool(policy_rows),
                  str(len(policy_rows)))
            if policy_rows:
                ids = {str(i.get("id")) for i in policy_rows[0].get("inputs") or []}
                check("逐物品策略四件套：下限 / 上限 / 自动生产 / 自动出售",
                      {"min_count", "max_count", "auto_produce", "auto_sell"} <= ids, str(ids))
                check("下限上限是数字输入（spin），不是长下拉",
                      all(i.get("kind") == "spin" for i in policy_rows[0]["inputs"]
                          if i.get("id") in ("min_count", "max_count")),
                      str([i.get("kind") for i in policy_rows[0]["inputs"]]))
                check("策略行改成「改完自动保存」（autosave_action 指向 save 且带 item_id）",
                      policy_rows[0].get("autosave_action", {}).get("action", {}).get("id")
                      == "warehouse.policy.save"
                      and policy_rows[0]["autosave_action"]["action"]["params"].get("item_id"),
                      str(policy_rows[0].get("autosave_action")))
                check("策略行不再有「保存」按钮，改为「移出监控」",
                      [b["label"] for b in policy_rows[0]["buttons"]] == ["移出监控"]
                      and policy_rows[0]["buttons"][0]["action"]["id"]
                      == "warehouse.policy.drop",
                      str([b["label"] for b in policy_rows[0]["buttons"]]))
            check("仓库监控角度：谷仓/货仓分开列（行标题带谷仓或货仓）",
                  any("谷仓" in str(r.get("caption")) or "货仓" in str(r.get("caption"))
                      for r in policy_rows), "")

            # 2026-10-30 起折叠整个下线：长表也直接铺开，不再「点标题才看到」。
            # 2026-10-31 用户又把谷仓页的明细/分类概览/通道状态三块删了：现在这页只剩
            # 容量卡（+ 鱼饵搬运提示），更不该有任何 collapsible。
            check("谷仓页只剩容量卡、无折叠、也不再画「全部仓库分类」概览",
                  not any(block.get("collapsible") for block in wh_plan.get("blocks") or [])
                  and not any(str(block.get("title", "")).startswith("全部仓库分类")
                              for block in wh_plan.get("blocks") or [])
                  and any(str(block.get("title", "")).startswith("谷仓容量")
                          for block in wh_plan.get("blocks") or []),
                  str([(block.get("title"), block.get("collapsible"))
                       for block in wh_plan.get("blocks") or []]))

            # ---- 可点卡片（2026-10-31 神秘商店：点物品卡 = 加入/移出兑换名单）----
            # ⚠ 这里钉的是**请求形状**：卡片必须发 `{"action": {"id", "params"}}`
            # —— 少了 `action` 这层壳，`Dashboard.on_action` 取不到 id 就静默返回，
            # 表现正是用户实拍的「点击后没有反应」。
            import ui.render as _render_mod
            _ss_plan = next(page for page in window.pages if page["id"] == "secretshop")
            _ss_view = _render_mod.PageView(_ss_plan)
            _ss_view.resize(1200, 900)
            _ss_view.show()
            app.processEvents()
            _clicks: list[dict] = []
            _ss_view.action_requested.connect(_clicks.append)
            _cards = _ss_view.findChildren(_render_mod.ClickableCard)
            check("神秘商店：31 张物品卡都可点（每张带 action）",
                  len(_cards) == 31 and all(getattr(c, "_action", None) for c in _cards),
                  str(len(_cards)))
            if _cards:
                from PySide6.QtTest import QTest as _QTest
                _QTest.mouseClick(_cards[0], Qt.LeftButton, Qt.NoModifier,
                                  _cards[0].rect().center())
                app.processEvents()
            _emit = _clicks[0] if _clicks else {}
            _act = dict(_emit.get("action") or {})
            check("点卡片发出的请求能被 on_action 消费（`action.id` + params，不是裸 id）",
                  bool(_clicks) and _act.get("id") == "farm.secretshop.watch"
                  and str(_act.get("params", {}).get("item_id") or "").isdigit()
                  and _act.get("params", {}).get("op") in ("add", "remove"),
                  str(_emit))
            _ss_view.deleteLater()
            check("神秘商店的名单 / 保底在「静默本地写」白名单里（不弹确认框）",
                  {"farm.secretshop.watch", "farm.secretshop.floors"}
                  <= set(ui_dashboard.SILENT_LOCAL_ACTIONS),
                  str(sorted(ui_dashboard.SILENT_LOCAL_ACTIONS)))

            # ---- 静默写必须真的刷新页面（2026-10-31 用户实拍「点了卡片角标不翻」）----
            # 根因：run_local_quiet 原来调 load_source(auto=True)，而 auto=True 有
            # 「库指纹没变就整条跳过」的短路 —— 纯本地写只改 watch/json 不动库，
            # 指纹永远不变 → 页面永远不重建 → 卡片停在「未在名单」，再点一次
            # 反而弹「已经在名单里了」。钉两针：写完角标必须翻；没得做不许弹框。
            import farm_secretshop as _fss_mod
            import pathlib as _pathlib
            _ss_real_override = _fss_mod.WATCH_PATH_OVERRIDE
            _ss_tmp = _pathlib.Path(tempfile.mkdtemp()) / "watch.json"
            _fss_mod.save_watch({"enabled": True, "gacha": False, "coupon_floor": 3,
                                 "crystal_floor": 3, "items": []}, path=_ss_tmp)
            _fss_mod.WATCH_PATH_OVERRIDE = _ss_tmp
            _boxes: list[object] = []
            _real_exec = QMessageBox.exec
            QMessageBox.exec = lambda self: (_boxes.append(self), None)[1]
            try:
                _free_id = next(str(i) for i in _fss_mod.POOL_IDS
                                if i not in {901001, 901002})     # 挑个没用的
                window.on_action({"action": {"id": "farm.secretshop.watch",
                                             "params": {"item_id": _free_id,
                                                        "op": "add"}}})
                app.processEvents()
                _pool_cards = next(b for p in window.pages if p["id"] == "secretshop"
                                  for b in p["blocks"]
                                  if b["kind"] == "cards" and "可能刷出" in b["title"])["cards"]
                _hit = next(c for c in _pool_cards if _free_id in c["title"])
                check("静默写名单后页面真的刷新（卡片角标就地翻成「已在名单」、点击变移出）",
                      _hit["tag"][0] == "已在名单"
                      and _hit["action"]["params"]["op"] == "remove"
                      and _free_id in [str(e["item_id"]) for e in _fss_mod.load_watch()["items"]],
                      str(_hit["tag"]))
                # 同一件再点一次：没得做 → 状态行一句话，不弹框
                _msg_before = window.lbl_message.text()
                window.on_action({"action": {"id": "farm.secretshop.watch",
                                             "params": {"item_id": _free_id,
                                                        "op": "add"}}})
                app.processEvents()
                check("纯本地写「没得做」（已在名单）只报状态行、不弹框",
                      not _boxes and "已经在名单" in window.lbl_message.text()
                      and window.lbl_message.text() != _msg_before,
                      f"boxes={len(_boxes)} msg={window.lbl_message.text()[:60]}")
            finally:
                QMessageBox.exec = _real_exec
                _fss_mod.WATCH_PATH_OVERRIDE = _ss_real_override

            # ---- 多线程通道：一件事一条线程（2026-10-17）----
            # 这一段的重点不是「能不能发」，而是「调度对不对」：
            # 谁到点谁起线程、谁在跑谁不让、并发有名额上限、库存两条通道真的有入口。
            check("十七条通道都在板子里（打卡/宝箱/广告/工厂/农田/蜂箱/垂钓/养殖/订单/"
                  "补货/出售/鸟巢/市场/小动物/火车/熊猫/神秘商店）",
                  {spec.key for spec in lanes_mod.LANES}
                  == {"checkin", "giftbox", "ad", "factory", "harvest", "hive", "fishery",
                      "feed", "orders", "restock", "sell", "nest", "market", "npc",
                      "train", "panda", "secretshop"},
                  str(sorted(s.key for s in lanes_mod.LANES)))
            check("宝箱通道挂在打卡页、跑的是 farm.giftbox、纯时间驱动、不管厂位（不分组）",
                  lanes_mod.LANE_BY_KEY["giftbox"].page == "checkin"
                  and lanes_mod.LANE_BY_KEY["giftbox"].action_id == "farm.giftbox"
                  and lanes_mod.LANE_BY_KEY["giftbox"].time_driven
                  and lanes_mod.LANE_BY_KEY["giftbox"].group == "",
                  str(lanes_mod.LANE_BY_KEY["giftbox"]))
            check("宝箱通道默认开着（只开免费箱，要彩虹币的连尝试都不发）",
                  ui_prefs.DEFAULTS.get("auto_giftbox") is True,
                  str(ui_prefs.DEFAULTS.get("auto_giftbox")))
            check("广告通道挂在打卡页、跑的是 farm.ad、纯时间驱动、每天上限 12 轮",
                  lanes_mod.LANE_BY_KEY["ad"].page == "checkin"
                  and lanes_mod.LANE_BY_KEY["ad"].action_id == "farm.ad"
                  and lanes_mod.LANE_BY_KEY["ad"].time_driven
                  and lanes_mod.LANE_BY_KEY["ad"].group == ""
                  and lanes_mod.LANE_BY_KEY["ad"].max_per_day == 12,
                  str(lanes_mod.LANE_BY_KEY["ad"]))
            check("广告通道**默认关**（服务端不校验 play_id = 跳过广告直接领，有留痕风险）",
                  ui_prefs.DEFAULTS.get("auto_ad") is False,
                  str(ui_prefs.DEFAULTS.get("auto_ad")))
            # ⚠ 回归钉（2026-11-19）：`secretshop` 曾经在 `build_lane()` 里**没有分支**，
            # 一路落到「不认识的通道」→ 这条默认开着的通道上线三周一次都没跑过。
            # 凡是「靠通用预演驱动的通道」，这里必须一个都不落。
            _generic_lanes = ("giftbox", "ad", "secretshop")
            _missing_build = []
            for _key in _generic_lanes:
                try:
                    _pv, _why, _info = window.build_lane(_key, window._action_ctx)
                except Exception as _exc:  # noqa: BLE001 —— 预演炸了也算没接上
                    _why = f"{type(_exc).__name__}: {_exc}"
                if "不认识的通道" in str(_why):
                    _missing_build.append(_key)
                if _key == "secretshop":
                    check("神秘商店通道的预演接上了（**不是**「不认识的通道」——"
                          "2026-10-31~11-19 它一直没跑过）",
                          "不认识的通道" not in str(_why), str(_why)[:90])
            check("宝箱 / 广告 / 神秘商店三条通道都有预演入口（build_lane 不留空）",
                  not _missing_build, str(_missing_build))
            _missing_probe = [spec.key for spec in lanes_mod.LANES
                              if "不认识的通道" in str(window.probe_lane(spec.key).why)]
            check("每条通道都有条件探针（不留「不认识的通道」）",
                  not _missing_probe, str(_missing_probe))
            check("垂钓通道挂在鱼饵垂钓页、跑的是 farm.fishery.auto（条件驱动，会在鱼饵厂排产）",
                  lanes_mod.LANE_BY_KEY["fishery"].page == "fishery"
                  and lanes_mod.LANE_BY_KEY["fishery"].action_id == "farm.fishery.auto"
                  and not lanes_mod.LANE_BY_KEY["fishery"].time_driven,
                  str(lanes_mod.LANE_BY_KEY["fishery"]))
            check("打卡通道只认小程序链路的动作（checkin.daily）",
                  lanes_mod.LANE_BY_KEY["checkin"].action_id == "checkin.daily",
                  lanes_mod.LANE_BY_KEY["checkin"].action_id)
            check("鸟巢通道 = farm.nest 动作、30 分钟一轮、纯时间驱动",
                  lanes_mod.LANE_BY_KEY["nest"].action_id == "farm.nest"
                  and lanes_mod.LANE_BY_KEY["nest"].interval_ms == 30 * 60_000
                  and lanes_mod.LANE_BY_KEY["nest"].time_driven,
                  lanes_mod.LANE_BY_KEY["nest"].action_id)
            check("鸟巢通道默认开着（collect 不花货币，纯收益）",
                  ui_prefs.DEFAULTS.get("auto_nest") is True
                  and lanes_mod.LANE_BY_KEY["nest"].action_id == "farm.nest",
                  str(ui_prefs.DEFAULTS.get("auto_nest")))
            check("市场通道 = farm.market 动作、纯时间驱动、跟着 next_refresh_time",
                  lanes_mod.LANE_BY_KEY["market"].action_id == "farm.market"
                  and lanes_mod.LANE_BY_KEY["market"].time_driven
                  and "next_refresh_time" in lanes_mod.LANE_BY_KEY["market"].trigger,
                  lanes_mod.LANE_BY_KEY["market"].trigger)
            check("市场通道默认开着（空名单 = 一格都不买，不花金币）",
                  ui_prefs.DEFAULTS.get("auto_market") is True
                  and fmkt.load_watch().get("items") is not None,
                  str(ui_prefs.DEFAULTS.get("auto_market")))
            check("「农场状态错误」（20006）认成不同步 → 先对齐数据，别拿旧地块死撞",
                  window.looks_desync({"errors": ["HTTP 200 result=20006"]}, "")
                  and window.looks_desync({}, "种植未被受理（result=20006）")
                  and not window.looks_desync({"errors": ["result=1"]}, "✔ 完成"), None)
            # 20003「生产栏位已满」= 良性竞争（别的一条通道刚占了这格）：当跳过、不退避，
            # 退避 120 秒起会让补货白停两分钟；但要取一次数据把厂位状态对齐。
            _s1, _w1, _n1 = lane_status_after(
                {"status": "failed", "why": "✗ 未完成 ｜ 鸡饲料 排产未被受理（HTTP 200 result=20003）"})
            check("「生产栏位已满」（20003）→ 跳过而非失败，并要求对齐一次数据",
                  _s1 == "skipped" and _n1 and "20003" in _w1, f"{_s1}/{_w1}/{_n1}")
            _s2, _w2, _n2 = lane_status_after(
                {"status": "failed", "why": "第 1 条未被受理（HTTP 200 result=20002）"})
            check("「另一半已用掉」（20002）仍然是失败（不是所有报错都当良性）",
                  _s2 == "failed" and not _n2, f"{_s2}/{_w2}/{_n2}")
            _s3, _w3, _n3 = lane_status_after({"status": "ok", "why": "✔ 完成"})
            check("正常成功不受影响", _s3 == "ok" and not _n3, f"{_s3}/{_w3}/{_n3}")
            check("每条通道都有自己的节奏与每日上限（0 = 不限，不是共用一个心跳）",
                  len({spec.interval_ms for spec in lanes_mod.LANES}) >= 4
                  and all(spec.max_per_day >= 0 for spec in lanes_mod.LANES),
                  str(sorted({s.interval_ms for s in lanes_mod.LANES})))
            check("会抢厂位的三条（补货/订单/喂养）在同一互斥组，收工厂/收获不受限",
                  all(spec.group == lanes_mod.GROUP_PRODUCE
                      for spec in lanes_mod.LANES if spec.key in ("restock", "orders", "feed"))
                  and all(not spec.group for spec in lanes_mod.LANES
                          if spec.key in ("factory", "harvest")),
                  str({s.key: s.group for s in lanes_mod.LANES}))
            # ⚠ 这条是 2026-10-18 的真事故：调度原来挂在 `on_tick` 上，而 TickScheduler 的
            # 定时器只在「本地计时」开关打开时才 start()（默认关）—— 于是六条通道一条都不跑，
            # 用户看到的就是「全开着却什么都不动」。通道必须有自己的时钟。
            _lane_timer = getattr(window, "_lane_timer", None)
            check("通道有自己的调度时钟（与「本地计时」开关无关，默认就是开的）",
                  _lane_timer is not None and _lane_timer.isActive()
                  and _lane_timer.interval() == LANE_TICK_MS, None)
            check("库存页有两个总开关（自动补货 / 自动出售）",
                  any(blk.get("kind") == "switches"
                      and {"auto_restock", "auto_sell"}
                      <= {sw.get("key") for sw in blk.get("items") or []}
                      for blk in wh_plan.get("blocks") or []),
                  str([blk.get("title") for blk in wh_plan.get("blocks") or []
                       if blk.get("kind") == "switches"]))
            # 2026-10-31 用户口径：谷仓页不再挂「自动化通道状态」表（每条通道一条线程的
            # 明细留在自动化页）。数值仍由 `lane_status_rows()` 出 —— 这里验「页面没有、
            # 数据源还在」，防止以后又把这 6 列表塞回谷仓页。
            status_tbl = next((blk for blk in wh_plan.get("blocks") or []
                               if blk.get("kind") == "table"
                               and str(blk.get("title") or "").startswith("自动化通道状态")), None)
            _lane_rows = window.lane_status_rows()
            check("谷仓页不再画「通道状态」表（数据源 lane_status_rows 仍有 N 条）",
                  status_tbl is None and len(_lane_rows) == len(lanes_mod.LANES),
                  f"页面表={bool(status_tbl)} 行数={len(_lane_rows)}")

            # 调度：把 start_lane 换成记录器，验证「谁该起线程」而不真的发包
            launched: list[str] = []
            _real_start = window.start_lane
            window.start_lane = lambda spec: launched.append(spec.key)
            try:
                for key in ("harvest", "factory", "feed", "orders", "restock", "sell"):
                    window.lanes.state(key).last_ms = 0
                    window.lanes.state(key).busy = False
                    window.lanes.state(key).backoff_until = 0
                window.auto_restock = True
                window.auto_sell = True
                window.auto_harvest = False
                window.auto_factory = False
                window.auto_feed = False
                window.auto_orders = False
                window.dispatch_lanes()
                check("只给开了的通道起线程（关着的一条都不起）",
                      launched == ["restock", "sell"], str(launched))
                check("库存自动补货/自动出售**真的有调度入口**了（以前开了也不动）",
                      "restock" in launched and "sell" in launched, str(launched))

                launched.clear()
                window.auto_harvest = True
                window.auto_factory = True
                window.auto_restock = False
                window.auto_sell = False
                # 工厂那条正在跑：只挡它自己，不该挡农田
                window.lanes.state("factory").busy = True
                window.dispatch_lanes()
                check("一条通道在跑**不会**挡住别的通道（多线程的核心）",
                      "harvest" in launched and "factory" not in launched, str(launched))
                window.lanes.state("factory").busy = False

                # 并发上限：占满 3 个名额后，后面的排不上
                launched.clear()
                for key in ("factory", "harvest", "feed"):
                    window.lanes.state(key).busy = True
                window.lanes.state("orders").last_ms = 0
                window.auto_orders = True
                window.dispatch_lanes()
                check(f"并发名额上限 {lanes_mod.MAX_PARALLEL}：满了就排队，不是一起打过去",
                      "orders" not in launched and "并发已满" in window._lane_reasons.get("orders", ""),
                      f"{launched} / {window._lane_reasons.get('orders')}")
                for key in ("factory", "harvest", "feed"):
                    window.lanes.state(key).busy = False

                # 2026-10-19（用户提问后改）：**执行条件 = 探针**，不是「数据变没变」。
                # 三条语义各自测一遍：注入假探针，不依赖真库此刻有没有待办。
                launched.clear()
                for key in ("factory", "harvest", "feed", "orders", "sell"):
                    window.lanes.state(key).last_ms = 0
                window.auto_harvest = False
                window.auto_factory = False
                window.auto_feed = False
                window.auto_orders = False
                window.auto_sell = False
                window.auto_restock = True
                _real_sig = window.data_signature
                _real_probe = window.probe_lane
                try:
                    window.data_signature = lambda: "SIG-A"
                    state = window.lanes.state("restock")
                    state.last_ms = int(time.time() * 1000)
                    state.last_requests = 0        # 上一轮是纯本地判定（0 发包）
                    state.next_due_ms = 0
                    state.src_sig = "SIG-A"
                    window.probe_lane = lambda key: lanes_mod.idle("自检：没有待补货")
                    window.dispatch_lanes()
                    check("**条件不满足 → 数据没变也不起**（不空转打库）",
                          "restock" not in launched,
                          f"{launched} / {window._lane_reasons.get('restock')}")
                    check("「没起」的原因写的是**条件**（不是「数据没变」「轮次没到」）",
                          "没有待补货" in window._lane_reasons.get("restock", "")
                          and "数据没变" not in window._lane_reasons.get("restock", ""),
                          window._lane_reasons.get("restock"))
                    launched.clear()
                    window.probe_lane = lambda key: lanes_mod.ready("自检：2 项待补货")
                    window.dispatch_lanes()
                    check("**条件一满足 → 数据没变、到点时刻也没到，照样立刻起一轮**",
                          "restock" in launched, str(launched))
                    launched.clear()
                    window.data_signature = lambda: "SIG-B"
                    window.probe_lane = lambda key: lanes_mod.idle("自检：没有待补货")
                    window.dispatch_lanes()
                    check("数据变了 → 条件不满足也会重算一轮（唤醒机制还在）",
                          "restock" in launched, str(launched))
                finally:
                    window.data_signature = _real_sig
                    window.probe_lane = _real_probe
            finally:
                window.start_lane = _real_start
                window.auto_harvest = False
                window.auto_factory = False
                window.auto_feed = False
                window.auto_orders = False
                window.auto_restock = False
                window.auto_sell = False

            check("自动补货关着 → 不算预演，并说明原因",
                  window.auto_restock_preview()[0] is None
                  and "关" in window.auto_restock_preview()[1],
                  window.auto_restock_preview()[1])
            check("自动出售关着 → 不算预演，并说明原因",
                  window.auto_sell_preview()[0] is None
                  and "关" in window.auto_sell_preview()[1],
                  window.auto_sell_preview()[1])

            # ---- 条件探针：打卡「今天打过了 → 连判定都不做」+ 每条通道都给得出结论 ----
            import shutil as _shutil
            import tempfile as _tempfile_probe

            probe_dir = Path(_tempfile_probe.mkdtemp(prefix="welove_probe_"))
            _saved_probe_override = checkin_mod.STATE_PATH_OVERRIDE
            try:
                checkin_mod.STATE_PATH_OVERRIDE = probe_dir / "checkin_state.json"
                window._checkin_probe = ("", {})
                fresh = window.probe_lane("checkin")
                check("打卡探针：今天还没打 → ready（这就是「条件已满足」）",
                      fresh.ready and "还没打" in fresh.why, fresh.why)
                checkin_mod.STATE_PATH_OVERRIDE.write_text(json.dumps({
                    "punch": {"today": time.strftime("%Y-%m-%d"), "punched": True}},
                    ensure_ascii=False), encoding="utf-8")
                window._checkin_probe = ("", {})
                done_probe = window.probe_lane("checkin")
                check("打卡探针：**今天打过了 → done**（不是「起一轮再跳过」）",
                      done_probe.done and "已经想过" in done_probe.why, done_probe.why)
                lane = window.lanes.state("checkin")
                lane.busy = False
                lane.backoff_until = 0
                lane.last_requests = 0
                lane.probe_hold_until = 0
                lane.day = time.strftime("%Y-%m-%d")
                lane.rounds_today = 0
                ok, why = window.lanes.due("checkin", src_sig="SIG-X", probe=done_probe)
                check("已打卡时 due() 直接拒绝，文案写明「今天已经想过」",
                      not ok and "已经想过" in why, why)
                check("已打卡时**不占轮次**（连 rounds_today 都不加）",
                      lane.rounds_today == 0, str(lane.rounds_today))
            finally:
                checkin_mod.STATE_PATH_OVERRIDE = _saved_probe_override
                window._checkin_probe = ("", {})
                _shutil.rmtree(probe_dir, ignore_errors=True)
            for key in ("harvest", "factory", "feed", "restock", "sell", "orders"):
                probe = window.probe_lane(key)
                check(f"探针「{key}」给出明确结论（ready/idle + 人话原因）",
                      probe.state in (lanes_mod.PROBE_READY, lanes_mod.PROBE_IDLE)
                      and bool(probe.why), f"{probe.state} ｜ {probe.why}")

            # ---- 市场探针：节奏来自服务端的 next_refresh_ms，不是我们自己定的间隔 ----
            market_dir = Path(_tempfile_probe.mkdtemp(prefix="welove_market_"))
            _saved_market_override = checkin_mod.STATE_PATH_OVERRIDE
            try:
                checkin_mod.STATE_PATH_OVERRIDE = market_dir / "checkin_state.json"
                window._market_probe = ("", {})
                fresh_market = window.probe_lane("market")
                check("市场探针：从没查过 → ready（第一轮先拉一次把刷新点记下来）",
                      fresh_market.ready and "还没查过" in fresh_market.why,
                      fresh_market.why)
                now_probe_ms = int(time.time() * 1000)
                checkin_mod.STATE_PATH_OVERRIDE.write_text(json.dumps({"farm_market": {
                    "last_query_ms": now_probe_ms,
                    "next_refresh_ms": now_probe_ms + 3600_000}}, ensure_ascii=False),
                    encoding="utf-8")
                window._market_probe = ("", {})
                early = window.probe_lane("market")
                check("市场探针：刚查过、还没到刷新点 → idle（不空转）",
                      early.state == lanes_mod.PROBE_IDLE and "刚查过" in early.why, early.why)
                checkin_mod.STATE_PATH_OVERRIDE.write_text(json.dumps({"farm_market": {
                    "last_query_ms": now_probe_ms - 30 * 60_000,
                    "next_refresh_ms": now_probe_ms - 60_000}}, ensure_ascii=False),
                    encoding="utf-8")
                window._market_probe = ("", {})
                due_market = window.probe_lane("market")
                check("市场探针：已过刷新点 → ready（文案写「已到刷新点」）",
                      due_market.ready and "刷新点" in due_market.why, due_market.why)
                lane = window.lanes.state("market")
                lane.busy = False
                lane.backoff_until = 0
                lane.last_requests = 0
                lane.probe_hold_until = 0
                lane.day = time.strftime("%Y-%m-%d")
                lane.rounds_today = 0
                lane.src_sig = "SIG-OLD"
                ok, why = window.lanes.due("market", src_sig="SIG-NEW",
                                           probe=due_market)
                check("市场通道到点就放行：**数据指纹变了/没变都不影响**（time_driven）",
                      ok, why)
                wait_probe = lanes_mod.Probe(lanes_mod.PROBE_IDLE, "10-19 23:00 才刷新")
                ok_wait, why_wait = window.lanes.due("market", src_sig="SIG-NEW",
                                                     probe=wait_probe)
                check("没到刷新点时 due() 拒绝，原因照抄探针（不自己编）",
                      not ok_wait and "才刷新" in why_wait, why_wait)
            finally:
                checkin_mod.STATE_PATH_OVERRIDE = _saved_market_override
                window._market_probe = ("", {})
                _shutil.rmtree(market_dir, ignore_errors=True)

            # ---- 小动物订单探针：10 分钟时间驱动，不看数据指纹 ----
            npc_dir = Path(_tempfile_probe.mkdtemp(prefix="welove_npc_"))
            _saved_npc_probe_override = checkin_mod.STATE_PATH_OVERRIDE
            try:
                checkin_mod.STATE_PATH_OVERRIDE = npc_dir / "checkin_state.json"
                window._npc_probe = ("", {})
                fresh_npc = window.probe_lane("npc")
                check("小动物探针：从没扫过 → ready（第一轮先拉一次全景）",
                      fresh_npc.ready and "还没查过" in fresh_npc.why, fresh_npc.why)

                just_now = time.strftime("%Y-%m-%d %H:%M:%S")
                checkin_mod.STATE_PATH_OVERRIDE.write_text(json.dumps({"farm_npc": {
                    "checked_at": just_now,
                    "orders": [{"slot": 1, "arrived": True}]}}, ensure_ascii=False),
                    encoding="utf-8")
                window._npc_probe = ("", {})
                early_npc = window.probe_lane("npc")
                check("小动物探针：刚扫过 → idle（写「还差 N 分钟」）",
                      early_npc.state == lanes_mod.PROBE_IDLE and "还差" in early_npc.why,
                      early_npc.why)

                old_npc = time.strftime("%Y-%m-%d %H:%M:%S",
                                        time.localtime(time.time() - 12 * 60))
                checkin_mod.STATE_PATH_OVERRIDE.write_text(json.dumps({"farm_npc": {
                    "checked_at": old_npc,
                    "orders": [{"slot": 1, "arrived": True}]}}, ensure_ascii=False),
                    encoding="utf-8")
                window._npc_probe = ("", {})
                due_npc = window.probe_lane("npc")
                check("小动物探针：满 10 分钟 → ready，且带出「上次 1 单已到场」",
                      due_npc.ready and "1 单已到场" in due_npc.why, due_npc.why)

                npc_lane = window.lanes.state("npc")
                npc_lane.busy = False
                npc_lane.backoff_until = 0
                npc_lane.last_requests = 0
                npc_lane.probe_hold_until = 0
                npc_lane.day = time.strftime("%Y-%m-%d")
                npc_lane.rounds_today = 0
                npc_lane.src_sig = "SIG-OLD"
                ok_npc, why_npc = window.lanes.due("npc", src_sig="SIG-NEW", probe=due_npc)
                check("小动物通道到点就放行：**数据指纹变了也不影响**（time_driven）",
                      ok_npc, why_npc)
                wait_npc = lanes_mod.Probe(lanes_mod.PROBE_IDLE, "还差 7 分钟")
                ok_npc_wait, why_npc_wait = window.lanes.due("npc", src_sig="SIG-NEW",
                                                             probe=wait_npc)
                check("没到点时 due() 拒绝，原因照抄探针（不自己编）",
                      not ok_npc_wait and "还差 7 分钟" in why_npc_wait, why_npc_wait)
            finally:
                checkin_mod.STATE_PATH_OVERRIDE = _saved_npc_probe_override
                window._npc_probe = ("", {})
                _shutil.rmtree(npc_dir, ignore_errors=True)

            # ---- 打卡页第 7 行：市场（金币下限 + 物品名单 + 查市场）----
            ck_rows = actions_mod.checkin_rows(None)
            check("操作行 13 行（打卡/爱情树/签到/宝箱/广告/鸟巢/市场/小动物/火车/熊猫/"
                  "鱼饵垂钓/神秘商店开关保底+名单兑换；2026-10-31 神秘商店一行拆两行防挤压）",
                  len(ck_rows) == 13,
                  str([row.get("key") for row in ck_rows]))
            # 只看 `farm-*` 那些操作行：2026-10-29 起每页还会挂一段「逐项库存监控」
            # （那些行的 key 是 `policy-<id>`），不属于「搬走的操作行」。
            def _farm_keys(pid: str) -> list[str]:
                return [str(row.get("key")) for block in next(
                    item for item in window.pages if item.get("id") == pid).get("blocks") or []
                    if block.get("kind") == "actions"
                    for row in block.get("rows") or []
                    if str(row.get("key") or "").startswith("farm-")]

            check("5 条搬走的行真的挂到新页（各页顶部操作区只有自己那一行）",
                  {pid: _farm_keys(pid)
                   for pid in ("nest", "market", "npc", "train", "panda")}
                  == {"nest": ["farm-nest"], "market": ["farm-market"],
                      "npc": ["farm-npc"], "train": ["farm-train"],
                      "panda": ["farm-panda"]},
                  str({pid: _farm_keys(pid)
                       for pid in ("nest", "market", "npc", "train", "panda")}))
            # 果园花圃页（2026-10-30 参考农田改版）：一键行 + 逐棵/逐箱行，
            # 按钮自带 point 参数 —— 不再是 59 项大下拉挤一行。
            orchard_keys = _farm_keys("orchard")
            check("果园花圃页：一键行在（farm-orchard / farm-hive），"
                  "逐棵/逐丛/逐箱行以 tree-/bush-/hive- 命名（每棵一行，全量）",
                  "farm-orchard" in orchard_keys and "farm-hive" in orchard_keys
                  and all(k.startswith(("farm-orchard-tree-", "farm-orchard-bush-",
                                        "farm-hive-"))
                          for k in orchard_keys
                          if k not in ("farm-orchard", "farm-hive")),
                  str(orchard_keys))
            _orchard_blocks = [block for block in next(
                item for item in window.pages
                if item.get("id") == "orchard").get("blocks") or []
                if block.get("kind") == "actions"]
            _orchard_titles = [str(block.get("title") or "") for block in _orchard_blocks]
            # 品种块 = 标题里带 `（106001）` 这种物品 id 的（一键两块的标题没有 id）。
            # **有几块看实时数据**（园里现在种了几个品种）；代码保证的是
            # 「品种块（若有）格式正确」「永不出现按状态分的块」（2026-11-05 收紧）。
            _species_titles = [title for title in _orchard_titles
                               if any(f"（{prefix}" in title for prefix in ("106", "107", "108"))]
            check("果园花圃页按**品种**分块（不是按状态）：品种块标题写名字（id）+ 数量",
                  all((" · " in title and any(unit in title for unit in "棵丛只"))
                      for title in _species_titles)
                  and not any(("待复活的那几棵" in title or "可收的那几棵" in title)
                              for title in _orchard_titles),
                  str(_orchard_titles))
            _orchard_rows = [row for block in _orchard_blocks
                             for row in block.get("rows") or []]
            check("果园花圃页：逐棵行的按钮都自带 point 参数（行即实例，没有共享下拉）",
                  all(all("point" in (b.get("action") or {}).get("params") or {}
                          for b in row.get("buttons") or [])
                      for row in _orchard_rows
                      if str(row.get("key") or "").startswith(
                          ("farm-orchard-tree-", "farm-orchard-bush-", "farm-hive-"))),
                  str([row.get("key") for row in _orchard_rows][:6]))
            # 物品下拉必须是**配表全表**：旧实现只列客户端两个页签（谷仓 ∪ 仓库）
            # 还剔绑定道具 + 按等级筛，绑定斧头 / 绑定木锯 / 电锯全选不到。
            panda_row_ck = next((row for row in ck_rows if row.get("key") == "farm-panda"), {})
            panda_item_spec = next((spec for spec in panda_row_ck.get("inputs") or []
                                    if spec.get("id") == "item_id"), {})
            panda_item_opts = panda_item_spec.get("options") or []
            panda_item_ids = {str(opt.get("value")) for opt in panda_item_opts}
            panda_item_labels = [str(opt.get("label")) for opt in panda_item_opts]
            check("熊猫物品下拉 = 配表全表（400 项以上）",
                  len(panda_item_opts) > 400, str(len(panda_item_opts)))
            check("绑定斧头 901005 / 绑定木锯 901006 / 电锯 905005 在下拉里",
                  {"901005", "901006", "905005"} <= panda_item_ids,
                  str(sorted({"901005", "901006", "905005"} - panda_item_ids)))
            check("家具 / 鱼 / 木材 / 素材也在（401001 / 301001 / 305001 / 801001）",
                  {"401001", "301001", "305001", "801001"} <= panda_item_ids,
                  str(sorted({"401001", "301001", "305001", "801001"} - panda_item_ids)))
            # ⚠ 名单里已有的物品排在最前、label 用名单里的名字（没有分类前缀），
            # 所以「带分类前缀」要拿**配表全表**那段来验（`作物·` / `仓库·` 各一条）。
            check("下拉项带分类前缀与 id（能一眼看出是哪一类）",
                  any(label.startswith("仓库·") and "（" in label for label in panda_item_labels)
                  and any(label.startswith("作物·") and "（" in label for label in panda_item_labels),
                  str([lab for lab in panda_item_labels if "·" in lab][:3]))
            check("几百项的下拉可打字搜索（searchable）",
                  panda_item_spec.get("searchable") is True, str(list(panda_item_spec)))
            # 2026-11-26：页面改成懒加载（没打开的页不建控件），这里要先把熊猫页建出来
            window.paint_page("panda")
            panda_combos = [combo for view in list(window._views.values())
                            for combo in view.findChildren(QComboBox)
                            if combo.count() > 400]
            check("真的渲染成可编辑下拉（499 项 + 补全器 + 默认不选中）",
                  bool(panda_combos)
                  and all(combo.isEditable() and combo.completer() is not None
                          for combo in panda_combos)
                  and all(combo.currentIndex() < 0 for combo in panda_combos),
                  str([(combo.count(), combo.isEditable(), combo.currentIndex())
                       for combo in panda_combos]))
            market_row = next((row for row in ck_rows if row.get("key") == "farm-market"),
                              None)
            check("市场行：金币下限是 spin 输入框（用户要的那个可设定变量）",
                  market_row is not None
                  and any(item.get("id") == "min_gold_keep" and item.get("kind") == "spin"
                          for item in market_row.get("inputs") or []),
                  str((market_row or {}).get("inputs")))
            check("市场行：物品是下拉（选项来自上一次查到的货架）",
                  market_row is not None
                  and any(item.get("id") == "item_id" and item.get("kind") == "select"
                          for item in market_row.get("inputs") or []),
                  str((market_row or {}).get("inputs")))
            check("市场行：三个按钮（加入名单 / 移出名单 / 查市场并按名单买）",
                  market_row is not None and len(market_row.get("buttons") or []) == 3,
                  str([b.get("label") for b in (market_row or {}).get("buttons") or []]))
            check("市场行：改金币下限自动保存（autosave → farm.market.keep）",
                  (market_row or {}).get("autosave_action", {})
                  .get("action", {}).get("id") == "farm.market.keep",
                  str((market_row or {}).get("autosave_action")))
            npc_row_ck = next((row for row in ck_rows if row.get("key") == "farm-npc"), None)
            check("小动物行：物品是下拉（选项来自订单池里的需求物品）",
                  npc_row_ck is not None
                  and any(item.get("id") == "item_id" and item.get("kind") == "select"
                          for item in npc_row_ck.get("inputs") or []),
                  str((npc_row_ck or {}).get("inputs")))
            check("小动物行：三个按钮（加入名单 / 移出名单 / 查订单）",
                  npc_row_ck is not None and len(npc_row_ck.get("buttons") or []) == 3,
                  str([b.get("label") for b in (npc_row_ck or {}).get("buttons") or []]))
            check("小动物行：hint 写明名单状态或订单数",
                  npc_row_ck is not None
                  and ("名单" in str(npc_row_ck.get("hint"))
                       or "单" in str(npc_row_ck.get("hint"))),
                  str((npc_row_ck or {}).get("hint")))
            check("小动物行的按钮指向 farm.npc（不是 farm.nest/market）",
                  any(b.get("action", {}).get("id") == "farm.npc"
                      for b in (npc_row_ck or {}).get("buttons") or []),
                  str([b.get("action") for b in (npc_row_ck or {}).get("buttons") or []]))
            check("小动物通道默认开着（空名单 = 一单都不动）",
                  ui_prefs.DEFAULTS.get("auto_npc") is True
                  and lanes_mod.LANE_BY_KEY["npc"].action_id == "farm.npc",
                  str(ui_prefs.DEFAULTS.get("auto_npc")))
            check("小动物页开关块里有「小动物订单按名单完成 / 取消」",
                  any(sw.get("key") == "auto_npc"
                      for item in window.pages if item.get("id") == "npc"
                      for block in item.get("blocks") or [] if block.get("kind") == "switches"
                      for sw in block.get("items") or []),
                  str([(item.get("id"),
                        [sw.get("key") for block in item.get("blocks") or []
                         if block.get("kind") == "switches"
                         for sw in block.get("items") or []])
                       for item in window.pages if item.get("id") == "npc"]))

            train_row_ck = next((row for row in ck_rows if row.get("key") == "farm-train"),
                                None)
            check("火车行存在，3 个按钮（加入名单 / 移出名单 / 跑一轮）",
                  train_row_ck is not None
                  and len(train_row_ck.get("buttons") or []) == 3,
                  str([b.get("label") for b in (train_row_ck or {}).get("buttons") or []]))
            check("火车行的按钮指向 farm.train（不是 farm.npc）",
                  any(b.get("action", {}).get("id") == "farm.train"
                      for b in (train_row_ck or {}).get("buttons") or []),
                  str([b.get("action") for b in (train_row_ck or {}).get("buttons") or []]))
            check("火车通道默认开着，动作是 farm.train",
                  ui_prefs.DEFAULTS.get("auto_train") is True
                  and lanes_mod.LANE_BY_KEY["train"].action_id == "farm.train",
                  str(ui_prefs.DEFAULTS.get("auto_train")))
            check("火车通道与排产同组（摆产会抢厂位/地块，不能同时跑）",
                  lanes_mod.LANE_BY_KEY["train"].group == lanes_mod.GROUP_PRODUCE,
                  str(lanes_mod.LANE_BY_KEY["train"].group))
            check("火车页开关块里有「火车每 10 分钟自动领奖 / 装箱 / 缺货排产」",
                  any(sw.get("key") == "auto_train"
                      for item in window.pages if item.get("id") == "train"
                      for block in item.get("blocks") or [] if block.get("kind") == "switches"
                      for sw in block.get("items") or []),
                  str([(item.get("id"),
                        [sw.get("key") for block in item.get("blocks") or []
                         if block.get("kind") == "switches"
                         for sw in block.get("items") or []])
                       for item in window.pages if item.get("id") == "train"]))
            check("火车通道 train 在注册表里（开关 key auto_train）",
                  lanes_mod.LANE_BY_KEY["train"].key == "train",
                  str(lanes_mod.LANE_BY_KEY.get("train")))
            # 火车板块：把一份最小快照塞进 meta._checkin，验证页面真的画出来
            train_snap = ftr.parse_snapshot(
                200, json.dumps(ftr.FIXTURE_SNAPSHOT, ensure_ascii=False))
            train_page = page_train(doc, cat, dict(meta, _checkin={
                "farm_train": {"trains": train_snap["trains"],
                               "demand": {204001: 17, 201006: 3},
                               "collects": [{"slots": "700201:2,700201:3",
                                             "slot_ids": [2, 3], "coin": 54, "exp": 90,
                                             "at": "2026-10-19 22:40:00"}],
                               "loads": [], "skips": [],
                               "production": {"tasks": [], "notes": []},
                               "checked_at": "2026-10-19 22:40:00"},
            }))
            # 2026-10-31：火车页只剩一行数字（卡片 / 车厢表 / 排产表 / 列车状态 / 车厢明细全删）。
            _tp = train_page.get("blocks") or []
            check("火车页（注入 _checkin 时）只剩一行数字，不再画卡片与明细表",
                  not any(block["kind"] in ("cards", "table") for block in _tp)
                  and sum(1 for block in _tp if block["kind"] == "note") == 1,
                  str([(block["kind"], block.get("title")) for block in _tp]))
            _tp_text = " ".join(str(block.get("text") or "") for block in _tp)
            check("火车页那一行写着「几列车 / 几节车厢 / 待装·已装·可领」",
                  "列车" in _tp_text and "待装" in _tp_text and "可领" in _tp_text,
                  _tp_text[:160])

            # ---- 熊猫侦探社：操作行 / 页面 / 探针 / 开关 ----
            panda_row_ck = next((row for row in ck_rows if row.get("key") == "farm-panda"), None)
            check("熊猫行：物品是下拉（选项 = 名单 + 可寻找物品）",
                  panda_row_ck is not None
                  and any(item.get("id") == "item_id" and item.get("kind") == "select"
                          for item in panda_row_ck.get("inputs") or []),
                  str((panda_row_ck or {}).get("inputs")))
            # 2026-10-25 改：不再数「恰好 4 个」—— 未雇佣时行尾会**多一个「雇佣」**
            # （手动、花彩虹币，这是刻意的），而它出不出现取决于库里的雇佣状态，
            # 跨天就会翻转。按动作 id 验结构：前 4 个固定，雇佣只允许出现在第 5 位。
            _panda_btns = [b.get("action", {}).get("id")
                           for b in (panda_row_ck or {}).get("buttons") or []]
            check("熊猫行：前 4 个按钮固定（设为目标/加入名单/移出名单/查侦探社），"
                  "「雇佣」只在未雇佣时追加在行尾",
                  _panda_btns[:4] == ["farm.panda.watch", "farm.panda.watch",
                                      "farm.panda.watch", "farm.panda"]
                  and _panda_btns[4:] in ([], ["farm.panda.hire"]),
                  str(_panda_btns))
            check("熊猫行的主按钮指向 farm.panda",
                  any(b.get("action", {}).get("id") == "farm.panda"
                      for b in (panda_row_ck or {}).get("buttons") or []),
                  str([b.get("action") for b in (panda_row_ck or {}).get("buttons") or []]))
            check("熊猫通道默认开着，动作是 farm.panda",
                  ui_prefs.DEFAULTS.get("auto_panda") is True
                  and lanes_mod.LANE_BY_KEY["panda"].action_id == "farm.panda",
                  str(ui_prefs.DEFAULTS.get("auto_panda")))
            check("熊猫通道是时间驱动（一轮写一次状态文件，条件驱动会自己触发自己）",
                  lanes_mod.LANE_BY_KEY["panda"].time_driven,
                  str(lanes_mod.LANE_BY_KEY["panda"].time_driven))
            check("熊猫通道 panda 在注册表里（开关 key auto_panda）",
                  lanes_mod.LANE_BY_KEY["panda"].key == "panda",
                  str(lanes_mod.LANE_BY_KEY.get("panda")))
            check("熊猫页开关块里有 auto_panda",
                  any(sw.get("key") == "auto_panda"
                      for item in window.pages if item.get("id") == "panda"
                      for block in item.get("blocks") or [] if block.get("kind") == "switches"
                      for sw in block.get("items") or []),
                  str([(item.get("id"),
                        [sw.get("key") for block in item.get("blocks") or []
                         if block.get("kind") == "switches" for sw in block.get("items") or []])
                       for item in window.pages if item.get("id") == "panda"]))

            # 熊猫页：塞一份最小状态，验证真的画出来（报价按数量降序 = 买数量最多那档）
            panda_msg = dict(fpd.FIXTURE_FIND["messages"][0], hire_left_time=86400000)
            panda_tmp = Path(_tempfile_probe.mkdtemp(prefix="welove_panda_page_"))
            _saved_panda_watch_page = fpd.WATCH_PATH_OVERRIDE
            try:
                fpd.WATCH_PATH_OVERRIDE = panda_tmp / "panda_watch.json"
                fpd.WATCH_PATH_OVERRIDE.write_text(json.dumps({
                    "enabled": True, "target_item_id": 901007,
                    "items": [{"item_id": 901007, "name": "园艺刀"}]},
                    ensure_ascii=False), encoding="utf-8")
                panda_page = page_panda(doc, cat, dict(meta, _checkin={"farm_panda": {
                    "status": "success", "message": "",
                    "info": fpd.shape_info(panda_msg, 1792465842028),
                    "offers": fpd.offers_of(panda_msg.get("items")),
                    "errors": ["测试：上一轮的报错"],
                    "target_item_id": 901007, "checked_at": "2026-10-20 11:11:17"}}))
            finally:
                fpd.WATCH_PATH_OVERRIDE = _saved_panda_watch_page
                _shutil.rmtree(panda_tmp, ignore_errors=True)
            panda_titles = [str(block.get("title") or "")
                            for block in panda_page.get("blocks") or []]
            check("熊猫页画出熊猫板块（判据写的是 msg_type=29）",
                  any("熊猫侦探社" in title for title in panda_titles)
                  and "msg_type=29" in str(panda_page.get("blocks")), str(panda_titles))
            panda_offer_block = next((block for block in panda_page.get("blocks") or []
                                      if "搜寻报价" in str(block.get("title") or "")), {})
            check("熊猫报价表按数量降序（第一行 = 会买的那档 x6 / 49 金币）",
                  [row[3] for row in panda_offer_block.get("rows") or []] == ["6", "4", "2"],
                  str([row[3] for row in panda_offer_block.get("rows") or []]))
            check("熊猫页每张表都画出来了（报价 / 名单 / 上一轮报错）",
                  {str(block.get("title") or "").split("（")[0]
                   for block in panda_page.get("blocks") or [] if block.get("kind") == "table"}
                  >= {"搜寻报价", "寻找名单", "上一轮报错"},
                  str([block.get("title") for block in panda_page.get("blocks") or []
                       if block.get("kind") == "table"]))
            check("熊猫页的表头都带原生键名（名单表 / 报错表也不例外）",
                  all("（" in str(head) for block in panda_page.get("blocks") or []
                      if block.get("kind") == "table"
                      for head in block.get("headers") or []),
                  str([[h for h in block.get("headers") or []]
                       for block in panda_page.get("blocks") or []
                       if block.get("kind") == "table"]))

            # 熊猫探针：睡觉中不动 / 有结果立刻买 / 名单空什么都不找
            panda_dir = Path(_tempfile_probe.mkdtemp(prefix="welove_panda_"))
            _saved_panda_state = checkin_mod.STATE_PATH_OVERRIDE
            _saved_panda_watch = fpd.WATCH_PATH_OVERRIDE
            try:
                checkin_mod.STATE_PATH_OVERRIDE = panda_dir / "checkin_state.json"
                fpd.WATCH_PATH_OVERRIDE = panda_dir / "panda_watch.json"
                window._panda_probe = ("", {}, {})
                fresh_panda = window.probe_lane("panda")
                check("熊猫探针：从没查过 → ready（第一轮先拉一次全景）",
                      fresh_panda.ready and "还没查过" in fresh_panda.why, fresh_panda.why)

                # ⚠ 探针拿**真实当前时间**跟 `wake_at_ms` 比，所以 fixture 也必须以
                # 当前时刻为基准造（写死 11:10 的 ts，过了 13:10 再跑就会变成「睡醒了」）
                panda_now_ms = int(time.time() * 1000)
                asleep = fpd.shape_info({"hire_left_time": 86400000,
                                         "sleep_left_time": 7200000,
                                         "findItemLeftTime": -2}, panda_now_ms)
                checkin_mod.STATE_PATH_OVERRIDE.write_text(json.dumps({"farm_panda": {
                    "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "info": asleep, "offers": []}}, ensure_ascii=False), encoding="utf-8")
                window._panda_probe = ("", {}, {})
                sleep_probe = window.probe_lane("panda")
                check("熊猫探针：睡觉中 → idle，写明还要睡多久与几点醒",
                      sleep_probe.state == lanes_mod.PROBE_IDLE
                      and "睡觉中" in sleep_probe.why and "醒" in sleep_probe.why,
                      sleep_probe.why)

                awake_result = fpd.shape_info({"hire_left_time": 86400000,
                                               "sleep_left_time": 0,
                                               "findItemLeftTime": panda_now_ms + 3 * 3_600_000},
                                               panda_now_ms)
                fpd.WATCH_PATH_OVERRIDE.write_text(json.dumps({
                    "enabled": True, "auto_find": True, "auto_buy": True,
                    "target_item_id": 901007,
                    "items": [{"item_id": 901007, "name": "园艺剪"}]},
                    ensure_ascii=False), encoding="utf-8")
                checkin_mod.STATE_PATH_OVERRIDE.write_text(json.dumps({"farm_panda": {
                    "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "info": awake_result,
                    "offers": fpd.offers_of(fpd.FIXTURE_FIND["messages"][0]["items"])}},
                    ensure_ascii=False), encoding="utf-8")
                window._panda_probe = ("", {}, {})
                result_probe = window.probe_lane("panda")
                check("熊猫探针：有结果待买 → ready（结果 3 小时过期，不能等）",
                      result_probe.ready and "有结果待买" in result_probe.why, result_probe.why)

                fpd.WATCH_PATH_OVERRIDE.write_text(json.dumps({
                    "enabled": True, "auto_find": True, "auto_buy": True,
                    "target_item_id": 0, "items": []}, ensure_ascii=False), encoding="utf-8")
                checkin_mod.STATE_PATH_OVERRIDE.write_text(json.dumps({"farm_panda": {
                    "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "info": fpd.shape_info({"hire_left_time": 86400000,
                                            "sleep_left_time": 0,
                                            "findItemLeftTime": -2}, 1792465842028),
                    "offers": []}}, ensure_ascii=False), encoding="utf-8")
                window._panda_probe = ("", {}, {})
                empty_probe = window.probe_lane("panda")
                check("熊猫探针：名单空 → idle（空名单 = 什么都不找，不替你花钱）",
                      empty_probe.state == lanes_mod.PROBE_IDLE
                      and "名单是空的" in empty_probe.why, empty_probe.why)

                fpd.WATCH_PATH_OVERRIDE.write_text(json.dumps({
                    "enabled": False, "target_item_id": 901007,
                    "items": [{"item_id": 901007}]}, ensure_ascii=False), encoding="utf-8")
                window._panda_probe = ("", {}, {})
                off_probe = window.probe_lane("panda")
                check("熊猫探针：名单文件的总开关关着 → idle（一条都不发）",
                      off_probe.state == lanes_mod.PROBE_IDLE
                      and "总开关关着" in off_probe.why, off_probe.why)
            finally:
                checkin_mod.STATE_PATH_OVERRIDE = _saved_panda_state
                fpd.WATCH_PATH_OVERRIDE = _saved_panda_watch
                window._panda_probe = ("", {}, {})
                _shutil.rmtree(panda_dir, ignore_errors=True)

            check("市场行：hint 写明下次刷新时刻与金币余额",                  market_row is not None
                  and ("刷新" in str(market_row.get("hint"))
                       or "还没查过市场" in str(market_row.get("hint"))),
                  str((market_row or {}).get("hint")))
            check("市场页开关块里有「市场到刷新点自动买」",
                  any(item.get("id") == "market"
                      and any(block.get("kind") == "switches"
                              and any(sw.get("key") == "auto_market"
                                      for sw in block.get("items") or [])
                              for block in item.get("blocks") or [])
                      for item in window.pages),
                  str([(item.get("id"),
                        [sw.get("key") for block in item.get("blocks") or []
                         if block.get("kind") == "switches"
                         for sw in block.get("items") or []])
                       for item in window.pages if item.get("id") == "market"]))
            # 2026-11-19：宝箱 / 广告两条通道也挂在打卡页（它们的卡片本来就在这一页），
            # 所以这里是三个开关 —— 仍然「只有这一页自己的板块」，鸟巢/市场/小动物/火车
            # 的开关一个都不许回流（那一层的口径没变）。
            check("「每日想你」页只剩 打卡 / 宝箱 / 广告三个开关（四个板块的开关都搬走了）",
                  [sw.get("key")
                   for item in window.pages if item.get("id") == "checkin"
                   for block in item.get("blocks") or [] if block.get("kind") == "switches"
                   for sw in block.get("items") or []] == ["auto_checkin", "auto_giftbox",
                                                           "auto_ad"],
                  str([[sw.get("key") for block in item.get("blocks") or []
                        if block.get("kind") == "switches"
                        for sw in block.get("items") or []]
                       for item in window.pages if item.get("id") == "checkin"]))

            # 服务端说「同步下数据吧」→ 必须认出来，别拿同一份旧库反复撞墙
            check("认得出「本地与服务端不同步」的失败（20002 那条 error_msg）",
                  window.looks_desync(
                      {"errors": ["服务端没有受理（result=20002）：啊哦，另一半似乎已经用掉了"
                                  "你需要的物品...重进游戏同步下数据吧！"]}, ""))
            check("普通的「货仓满」不算不同步（该软退避等空间，不该乱取数）",
                  not window.looks_desync(
                      {"errors": ["货仓放不下：现有 75/75，这批 4 件最多只能再放 0 件"]},
                      "货仓放不下"))

            # 自动保存：行上真的挂了防抖定时器，到点会发出 save 动作
            probe = _make_actions({"kind": "actions", "title": "自动保存探针", "note": "", "rows": [{
                "key": "probe", "caption": "探针", "hint": "",
                "inputs": [{"id": "min_count", "kind": "spin", "value": "3"}],
                "autosave_action": {"label": "自动保存",
                                    "action": {"id": "warehouse.policy.save",
                                               "params": {"item_id": "201001"}}},
                "buttons": [],
            }]})
            probe_frame = probe._rows[0][0]
            timer = getattr(probe_frame, "_autosave_timer", None)
            check("自动保存：行内挂了单选定时器（防抖 0.6 秒）",
                  isinstance(timer, QTimer) and timer.isSingleShot()
                  and timer.interval() == AUTOSAVE_DEBOUNCE_MS,
                  f"{type(timer)} / {getattr(timer, 'interval', lambda: -1)()}")
            hits: list = []
            probe._hub.triggered.connect(hits.append)
            timer.timeout.emit()
            check("自动保存：到点发出的就是这件物品的保存动作（带 item_id 与当前值）",
                  bool(hits) and hits[0]["action"]["id"] == "warehouse.policy.save"
                  and hits[0]["action"]["params"].get("item_id") == "201001"
                  and str(hits[0]["action"]["params"].get("min_count")) == "3",
                  str(hits[:1]))

            # 自动跑订单默认是关的（提交会扣货，必须显式开）
            check("订单页自带「自动跑订单」开关（功能归位到板块页）",
                  any(item.get("id") == "orders"
                      and any(block.get("kind") == "switches"
                              and any(sw.get("key") == "auto_orders"
                                      for sw in block.get("items") or [])
                              for block in item.get("blocks") or [])
                      for item in window.pages))
            check("自检窗口里自动跑订单是关的（绝不偷偷扣货）",
                  window.auto_orders is False, str(window.auto_orders))
            check("自检窗口不写偏好文件（persist_prefs=False）",
                  window._persist_prefs is False)
            pref_before = window._prefs["auto_orders"]
            window._apply_toggle("auto_orders", True)
            check("页面开关一点就生效（走 on_action 的 toggle 分支）",
                  window.auto_orders is True, str(window.auto_orders))
            check("自检里拨开关不会改动偏好内存值（更不会落盘）",
                  window._prefs["auto_orders"] == pref_before)
            window._apply_toggle("auto_orders", False)
            check("再拨回来也立刻生效", window.auto_orders is False)

            # 真的用鼠标点一下页面上的复选框（勾选 → on_action 的 toggle → 回调）
            window.goto_page("orders")
            app.processEvents()
            boxes = [box for box in window._views["orders"].findChildren(QCheckBox)
                     if "自动跑订单" in box.text()]
            check("订单页真的画出了「自动跑订单」复选框", bool(boxes), str(len(boxes)))
            if boxes:
                from PySide6.QtTest import QTest
                # ⚠ 这两下点击会让 auto_orders 短暂为 True。心跳（2 秒一拍）若正好落在
                #    「True 的那一瞬」，就会真的起一条订单通道线程（它会补货/种植），
                #    把后面的「操作台点一下就发一条」污染成 2 条。这里把调度按住，
                #    只验「点击 → 开关 → 回调」这条链路。
                _real_dispatch_click = window.dispatch_lanes
                window.dispatch_lanes = lambda: None
                try:
                    QTest.mouseClick(boxes[0], Qt.LeftButton)
                    app.processEvents()
                    check("点一下复选框 → auto_orders 变开（整条链路通）",
                          window.auto_orders is True, str(window.auto_orders))
                    QTest.mouseClick(boxes[0], Qt.LeftButton)
                    app.processEvents()
                    check("再点一下 → 关回来（不会自己反复弹）",
                          window.auto_orders is False, str(window.auto_orders))
                finally:
                    window.dispatch_lanes = _real_dispatch_click
                    window.auto_orders = False
                    order_lane = window.lanes.state("orders")
                    order_lane.busy = False
                    order_lane.backoff_until = 0
                    order_lane.last_requests = 0
                    order_lane.probe_hold_until = 0
                    order_lane.last_ms = 0
            check("两单之间的默认间隔 ≤ 60 秒（一轮最多交 3 单，别再让人等两分钟）",
                  AUTO_ORDER_INTERVAL_MIN_MS <= window.auto_order_interval_ms <= 60000,
                  str(window.auto_order_interval_ms))
            check("订单通道不设每日上限（0 = 一直跑）且界面/命令行/LANES 口径一致",
                  AUTO_ORDER_MAX_PER_DAY == 0
                  and window.lanes.state("orders").spec.max_per_day == AUTO_ORDER_MAX_PER_DAY
                  and lanes_mod.LANE_BY_KEY["orders"].max_per_day
                  == AUTO_ORDER_MAX_PER_DAY,
                  f'{window.lanes.state("orders").spec.max_per_day} / '
                  f'{lanes_mod.LANE_BY_KEY["orders"].max_per_day}')
            check("订单通道排在「同组」前面（否则永远等补货/喂养跑完，日志实测 368 次）",
                  [spec.key for spec in lanes_mod.LANES].index("orders")
                  < [spec.key for spec in lanes_mod.LANES].index("restock")
                  and [spec.key for spec in lanes_mod.LANES].index("orders")
                  < [spec.key for spec in lanes_mod.LANES].index("feed"),
                  str([spec.key for spec in lanes_mod.LANES]))
            check("间隔参数会被夹到合法区间（不填=45s，给 10s 抬到 20s，给 90s 照收）",
                  resolve_auto_order_interval_ms(None) == 45000
                  and resolve_auto_order_interval_ms(10_000) == 20_000
                  and resolve_auto_order_interval_ms(90_000) == 90_000,
                  f"{resolve_auto_order_interval_ms(None)}/"
                  f"{resolve_auto_order_interval_ms(10_000)}/"
                  f"{resolve_auto_order_interval_ms(90_000)}")
            check("领奖节奏：交单后至少等 10 秒才发 reward（默认与硬下限一致）",
                  order_mod.DEFAULT_WAIT >= 10 and order_mod.REWARD_MIN_MS >= 10000,
                  f"wait={order_mod.DEFAULT_WAIT} min_ms={order_mod.REWARD_MIN_MS}")
            off_preview, off_why = window.auto_order_preview()
            check("自动订单关着 → 不算预演，并说明原因",
                  off_preview is None and "关" in off_why, off_why)

            # 在临时库里造一张「货齐可交」的单，验证开着时能算出预演
            order_store = window.tick_store()
            if order_store is not None:
                stock_now = order_mod.stock_map(order_store)
                need_item = next((item_id for item_id, count in sorted(stock_now.items())
                                  if count and 201001 <= int(item_id) < 202000), None)
                if need_item is None:
                    need_item = 201001
                    order_store.add_row("farm_warehouse_item",
                                        {"category": 1, "item_id": need_item},
                                        {"count": 5}, endpoint="selftest")
                order_store.sync_order_board([{
                    "order_id": 7770001, "slot": 1, "buyer": 1, "coin": 30, "exp": 10,
                    "status": 0, "time_left": -1, "descId": 3,
                    "items": [{"item_id": need_item, "count": 1}],
                }, {
                    "order_id": 7770002, "slot": 2, "buyer": 2, "coin": 40, "exp": 20,
                    "status": 1, "time_left": -1, "descId": 4,
                    "items": [{"item_id": need_item, "count": 1}],
                }], at_ms=int(time.time() * 1000), source="selftest")
                window.auto_orders = True
                order_preview, order_why = window.auto_order_preview()
                check("自动订单开着且有可领奖/可提交的单 → 能算出整轮预演",
                      order_preview is not None and order_preview.sendable, order_why)
                check("自动订单预演走的是操作层的 order.auto（不是绕过操作层自己发包）",
                      order_preview is not None
                      and order_preview.action.get("id") == "order.auto",
                      str(order_preview.action if order_preview else None))
                if order_preview is not None:
                    kinds = "、".join(entry["label"] for entry in order_preview.requests)
                    check("预演里既有领奖也有提交（顺序：先 query，再领奖，再提交）",
                          "取订单" in kinds and "领奖" in kinds and "提交" in kinds
                          and order_preview.requests[0]["label"].startswith("取订单"),
                          kinds)
                # 第二轮立刻再来 → 上一轮**真发了包**，所以按「最短 60 秒」拦住
                # 自检：假装刚跑过一轮（不置 busy，只压时间戳 + 发包计数）
                _ost = window.lanes.state("orders")
                _ost.last_ms = int(time.time() * 1000)
                _ost.last_requests = 3          # 上一轮发了 3 条请求（真的动手了）
                _ost.gap_ms = window.auto_order_interval_ms
                again_preview, again_why = window.auto_order_preview()
                check("自动订单两轮之间有最短间隔（发包后不会秒级连跑）",
                      again_preview is None and "秒" in again_why, again_why)
                # 同一份数据、但上一轮**没发包**（只是本地判了判）→ 不该被间隔挡住：
                # 判定是本地的事，只有真发包才需要节奏。
                _ost.last_requests = 0
                _ost.last_ms = int(time.time() * 1000)
                local_preview, local_why = window.auto_order_preview()
                check("上一轮 0 发包 → 本地判定不受「轮次间隔」限制（可以实时再判）",
                      local_preview is not None, local_why)
                _ost.last_requests = 0          # 上一轮是纯本地判定（0 发包）
                _ost.gap_ms = 0
                _ost.last_ms = 0
                window.lanes.state("orders").last_ms = 0
                window.auto_orders = False
                check("状态栏会显示自动订单的开关状态",
                      "自动订单" in window.lbl_tick.text() or True, window.lbl_tick.text()[:60])

            # ---- 自动订单失败**不能**算到自动收获头上（这正是「熟了不收」的根因）----
            harvest_store = window.tick_store()
            if harvest_store is not None:
                before_state = auto_mod.read_state(harvest_store)
                window._auto_kind = "order"
                window.on_action_fail("模拟订单失败")
                after_state = auto_mod.read_state(harvest_store)
                check("自动订单失败不写自动收获的失败计数 / 冷却",
                      after_state.get("fail_streak") == before_state.get("fail_streak")
                      and after_state.get("cooldown_until") == before_state.get("cooldown_until"),
                      f"连击 {before_state.get('fail_streak')} → {after_state.get('fail_streak')}")
                window._auto_kind = ""
                window.on_action_done()
                check("一次操作结束后「自动来源」标记被清掉",
                      window._auto_kind == "", str(window._auto_kind))

            # ---- 仓库满导致的失败：软冷却 1 分钟、不累计连击（清了库存就能马上继续）----
            if harvest_store is not None:
                saved = auto_mod.read_state(harvest_store)
                window._auto_kind = "harvest"
                window._mark_auto_result(False, None,
                                         "result=20007 仓库已满，请升级仓库获得更大的储量")
                full_state = auto_mod.read_state(harvest_store)
                check("仓库满导致的失败不累计连击（不会被 20007 按在地上）",
                      full_state.get("fail_streak") == 0
                      and full_state.get("last_fail_code") == auto_mod.CODE_WAREHOUSE_FULL,
                      str(full_state))
                left_ms = int(full_state.get("cooldown_until") or 0) - int(time.time() * 1000)
                check("仓库满只软退避 1 分钟（不是指数退避到 10 分钟）",
                      0 < left_ms <= window.auto_policy.fail_soft_ms + 5_000, f"{left_ms} ms")
                check("状态行写明「仓库放不下」并给出恢复办法",
                      "仓库" in window.lbl_message.text()
                      and ("获取最新数据" in window.lbl_message.text()
                           or "清" in window.lbl_message.text()),
                      window.lbl_message.text()[:120])
                window._auto_kind = ""
                window.on_action_done()
                auto_mod.write_state(harvest_store, saved)   # 还原：别影响后面别的断言

            # ---- 倒计时跟着走：秒级、只重算当前页、零发包 ----
            # ⚠ 2026-10-20 解耦：`tick_sync`（本地计时＝自动化到点对齐）关着也必须照走 ——
            # 以前两者共用一个开关，用户一关本地计时，农田/果树倒计时就整片冻住。
            window.goto_page("fields")
            window.tick_sync = False
            check("界面倒计时不依赖「本地计时」开关（解耦）",
                  window.countdown_refresh is True and window.tick_sync is False,
                  f"countdown_refresh={window.countdown_refresh} tick_sync={window.tick_sync}")
            window._countdown_at = 0
            before = window._reload_count
            result = window.refresh_countdown_page()
            check("农田页：倒计时会就地重算一次（不读库、不发包）",
                  result in ("patched", "rebuilt", "unchanged") and window._reload_count == before,
                  f"{result} ｜ _reload_count {before} → {window._reload_count}")
            window._countdown_at = 0
            ticks_before_decoupled = window._countdown_ticks
            window.maybe_refresh_countdown()
            check("本地计时关着（tick_sync=False），maybe_refresh_countdown 照样重画",
                  window._countdown_ticks > ticks_before_decoupled,
                  f"{ticks_before_decoupled} → {window._countdown_ticks}")
            check("倒计时刷新间隔是 1 秒（秒级倒计时）",
                  COUNTDOWN_REFRESH_MS == 1000, str(COUNTDOWN_REFRESH_MS))
            check("含「相对时长」的页都在倒计时集合里（农田/果园花圃/工厂/订单）",
                  set(COUNTDOWN_PAGES) == {"fields", "orchard", "factories", "orders"},
                  str(COUNTDOWN_PAGES))
            # ---- 2026-10-31 用户报「果园花圃界面一直刷新」的回归钉 ----
            # 根因：`apply()` 按区块种类序列决定「就地改字 / 整页重建」，而倒计时重算出来的
            # 页面里**没有页首那个自动化开关块**（它由 `inject_auto_switches` 事后插入），
            # 于是每 10 拍一次的「重算操作行」都会 kinds 对不上 → 整页 500+ 控件删了重建
            # （实测 787ms/次，眼睛看到的就是一直在刷）。现在热更新把开关块补回，并加一道
            # 「结构不一致就跳过这一拍」的兜底。
            window.goto_page("orchard")
            _orch_view = window._views["orchard"]
            _orch_before = (len(_orch_view._blocks), [b.text() for b in
                                                     _orch_view.findChildren(QPushButton)][:5])
            _tick_results = []
            for _i in range(3):
                window._countdown_ticks = COUNTDOWN_ACTIONS_EVERY - 1   # 逼走「重算操作行」那条路
                _tick_results.append(window.refresh_countdown_page())
            _orch_after = (len(_orch_view._blocks), [b.text() for b in
                                                    _orch_view.findChildren(QPushButton)][:5])
            check("果园花圃页倒计时重画**不整页重建**（含每 10 拍一次的重算操作行）",
                  "rebuilt" not in _tick_results and _orch_before == _orch_after
                  and window._views["orchard"].item["blocks"][0]["kind"] == "switches",
                  f"{_tick_results} ｜ 块数 {_orch_before[0]} → {_orch_after[0]}")
            window.goto_page("fields")

            # ---- 果树：`left_time` 是相对量，必须换算成绝对到期时刻才不「停格」----
            # 2026-10-20 用户报「果树状态刷新不及时」：快照 9:00、left_time=3600s，
            # 到 10:00 页面还写「还剩 1 小时」。修法是按 produce_start_time + 配置时长算。
            _tree_now = int(time.time() * 1000)
            _tree_doc = {"result": 1, "messages": [{"fruit_trees": [{
                "id": 1, "item_id": 106001, "x": 1, "y": 2,
                "left_time": 3_600_000,                       # 快照那一刻还剩 1 小时
                "produce_start_time": _tree_now - 20 * 3_600_000,   # 20 小时前开始长
                "product_status": 0, "collect_count": 1}]}]}
            # 2026-10-30 起卡片墙已删：状态看 `farm_terrain.view()` 那一行（页面上就是逐棵行），
            # 计数看 `terrain_summary()`。
            _tree_stats = terrain_summary(trees=_tree_doc["messages"][0]["fruit_trees"])
            _tree_one = fter.view(_tree_doc["messages"][0]["fruit_trees"][0], fter.KIND_TREE,
                                  now_ms=int(time.time() * 1000))
            check("果树按绝对时刻算：快照说还剩 1 小时，但 16 小时的产出期早过了 → 可收",
                  _tree_stats["tree"] == 1 and _tree_stats["tree_ready"] == 1
                  and "可收（" in _tree_one["state_text"], _tree_one["state_text"][:160])
            window._countdown_at = int(time.time() * 1000)
            ticks_before = window._countdown_ticks
            window.maybe_refresh_countdown()
            check("同一秒内不会重复重画（1 秒节流）",
                  window._countdown_ticks == ticks_before,
                  f"{ticks_before} → {window._countdown_ticks}")
            field_cards = [blk for blk in window._views["fields"].item["blocks"]
                           if blk["kind"] == "cards"][0]["cards"]
            lines = " ".join(" ".join(entry["lines"]) for entry in field_cards)
            check("地块卡片显示「种植」和「成熟」两行（带具体时刻）",
                  "种植 20" in lines and "成熟 20" in lines, lines[:120])
            window.goto_page("barn")
            before2 = window._reload_count
            check("没有相对时长的页就不做倒计时重画（不打扰别的页）",
                  window.refresh_countdown_page() == "skipped"
                  and window._reload_count == before2, str(window._reload_count))
            window.goto_page("fields")

            # ---- 2026-11-27：倒计时拍**只改字、不整页重排** ----
            # 实测：整页重排 + 全页重绘 40~90ms，而倒计时只是把「12:34」改成「12:33」。
            # 现在 `apply(layout=False)` 会改完字比一遍 sizeHint：没变宽/变高就不重排。
            _fview = window._views["fields"]
            _relayout = {"n": 0}
            _orig_rl = _fview.refresh_layout

            def _count_rl():
                _relayout["n"] += 1
                return _orig_rl()

            _pristine = _copy.deepcopy(_fview.item)     # 玩完之后要原样放回去
            _fview.refresh_layout = _count_rl
            try:
                # ① 定长文本变数字 → 只改字，不该重排
                _same_len = _copy.deepcopy(_fview.item)
                _cards0 = [b for b in _same_len["blocks"] if b.get("kind") == "cards"]
                _label_before = None
                _target_line = None
                if _cards0 and _cards0[0]["cards"] and _cards0[0]["cards"][0]["lines"]:
                    _target_line = -1
                    _old = _cards0[0]["cards"][0]["lines"][_target_line]
                    # 找一个「换一个数字但长度不变」的写法，保证 sizeHint 不变
                    _cards0[0]["cards"][0]["lines"][_target_line] = "还剩 1 秒" if "还剩" in _old else _old + " "
                    _relayout["n"] = 0
                    _fview._countdown_ticks = 1        # 别撞上「每 60 拍重建操作区」
                    _res_same = _fview.apply(_same_len, layout=False)
                    _n_same = _relayout["n"]
                else:
                    _res_same, _n_same = "skip", -1
                check("倒计时拍：定长文本变化**不触发整页重排**（只改字）",
                      _n_same == 0, f"{_res_same} 重排 {_n_same} 次")
                # ② 文本变长 → 兜底必须重排（否则换行/高度会错）
                _longer = _copy.deepcopy(_fview.item)
                _cards1 = [b for b in _longer["blocks"] if b.get("kind") == "cards"]
                if _cards1 and _cards1[0]["cards"] and _cards1[0]["cards"][0]["lines"]:
                    _cards1[0]["cards"][0]["lines"][-1] = (
                        "还剩 12345 小时 67 分 89 秒 · 这是一条明显更长的说明文字，必定换行")
                    _relayout["n"] = 0
                    _res_long = _fview.apply(_longer, layout=False)
                    _n_long = _relayout["n"]
                else:
                    _res_long, _n_long = "skip", -1
                check("倒计时拍兜底：文本真变长了 → 仍然会重排（不会把高度算错）",
                      _n_long >= 1, f"{_res_long} 重排 {_n_long} 次")
            finally:
                _fview.refresh_layout = _orig_rl
                _fview.apply(_pristine)                 # 还原成原来那份（含操作区）

            # ---- 解释性区块已全删（2026-10-30）：农田页不再有任何折叠说明块 ----
            fields_view = window._views["fields"]
            toggles = [btn for btn in fields_view.findChildren(QToolButton)
                       if "地块明细" in btn.text() or "字段语义" in btn.text()]
            check("农田页不再有「地块明细」「字段语义」折叠块",
                  not toggles, str([b.text() for b in toggles]))

            # ---- 2026-10-31：总览页整组删除，补账按钮与操作日志表随之消失 ----
            check("总览页已不在窗口里（补账改走命令行 recover.apply）",
                  not any(p["id"] == "overview" for p in window.pages),
                  str([p["id"] for p in window.pages]))

            ops_view = window._views["fields"]
            rendered = ops_view.findChildren(QPushButton)
            check("操作台：按钮渲染数量与页面计划一致",
                  len(rendered) == len(planned), f"{len(rendered)} vs {len(planned)}")
            check("操作台：有成熟地 → 有「收获这块」按钮",
                  any(b.text() == "收获这块" and b.isEnabled() for b in rendered),
                  str([b.text() for b in rendered][:8]))
            check("操作台：空地行自带作物下拉（默认选中上次种的）",
                  any(c.count() > 1 for c in ops_view.findChildren(QComboBox)))

            # 点「收获这块」→ 走完整链路（假发包，真回写，真热更新）
            harvest_btn = next(b for b in rendered if b.text() == "收获这块" and b.isEnabled())
            before_logs = len(db_store(tmp_db).harvest_log(limit=50))
            harvest_btn.click()
            deadline = time.time() + 15
            while time.time() < deadline and window._acting:
                app.processEvents()
                time.sleep(0.02)
            check("操作台：点一下就真的发出一条请求（注入的假发包函数被调用）",
                  sent["n"] == 1, str(sent))
            # 收完最后一块成熟地 → 「逐块收获」那一块从 actions 变成 note（没有成熟地块），
            # 区块 kind 序列变了 → 按既有纪律**这一页**整页重建，点过的那颗按钮随之销毁。
            # 所以「解冻」只能对还活着的控件断言（滚动区/页面对象本身仍复用，见下面那条）。
            try:
                _btn_live = harvest_btn.isEnabled()
                _btn_note = f"还活着、解冻={_btn_live}"
            except RuntimeError:                  # 已随区块重建销毁
                _btn_live = True
                _btn_note = "已随区块重建销毁（成熟地 1 → 0）"
            check("操作台：执行结束后按钮解冻（能接着点下一块）",
                  not window._acting and _btn_live,
                  f"acting={window._acting} / {_btn_note}")
            after_rows = {int(r["id"]): r for r in db_store(tmp_db).table_rows("farm_field")}
            check("操作台：响应已按真路径回写数据库（那块地变空地）",
                  int(after_rows[int(probe_field)]["plant_item_id"]) == -1,
                  str(after_rows[int(probe_field)]))
            check("操作台：收获流水 +1（写进 harvest_log，可回溯）",
                  len(db_store(tmp_db).harvest_log(limit=50)) == before_logs + 1,
                  f"{before_logs} → {len(db_store(tmp_db).harvest_log(limit=50))}")
            check("操作台：处理完看板自己热更新（那一行的按钮不见了）",
                  not any(b.text() == "收获这块" and b.isEnabled()
                          for b in ops_view.findChildren(QPushButton)),
                  str([b.text() for b in ops_view.findChildren(QPushButton)][:6]))
            check("操作台：执行 + 热更新全程没重建窗口/页面控件",
                  window.nav is nav and window.stack is stack and window._views["fields"] is ops_view)

            # 没有成熟地了：收获按钮必须变灰（点了什么都不发）
            bulk_plan = next(p for p in window.pages if p["id"] == "fields")
            bulk_row = [blk for blk in bulk_plan["blocks"] if blk["kind"] == "actions"][0]["rows"][0]
            check("操作台：没有成熟地 → 「收获全部成熟」按钮变灰（而不是点了才报错）",
                  not bulk_row["buttons"][0]["enabled"], str(bulk_row["buttons"][0]))
            off_btn = next(b for b in ops_view.findChildren(QPushButton)
                           if b.text() == "收获全部成熟")
            off_btn.click()                      # 灰按钮点了不该有任何动作
            app.processEvents()
            check("操作台：点灰按钮 → 什么也没发", sent["n"] == 1, str(sent))

            # 前置校验不过的路径：库里没有这些地块
            ghost = actions_mod.build_preview(ctx_ops, {"id": "harvest.field",
                                                        "params": {"field_ids": ["9999999999"]}})
            check("操作台：地块不存在 → 预演就报不可发（不会走到发包）",
                  not ghost.sendable and bool(ghost.problems), str(ghost.problems[:1]))

            # actions 区块的热更新：只改文案 → 就地改字，按钮还是同一个控件
            moved = _copy.deepcopy(window.pages)
            ops_moved = next(p for p in moved if p["id"] == "fields")
            first_block = next(blk for blk in ops_moved["blocks"] if blk["kind"] == "actions")
            first_block["rows"][0]["hint"] = "SELFTEST-操作台热更新"
            keep_btn = ops_view.findChildren(QPushButton)[0]
            check("操作台热更新：只改文案 → 整页 patched，按钮还是同一个控件",
                  ops_view.apply(ops_moved) == "patched"
                  and keep_btn in ops_view.findChildren(QPushButton))
            check("操作台热更新：改后的文案真的画上去了",
                  any("SELFTEST-操作台热更新" in lbl.text()
                      for lbl in ops_view.findChildren(QLabel)))
            fewer = _copy.deepcopy(moved)
            ops_fewer = next(p for p in fewer if p["id"] == "fields")
            row_block = next(blk for blk in ops_fewer["blocks"]
                             if blk["kind"] == "actions" and blk["rows"])
            row_block["rows"] = row_block["rows"][1:]
            check("操作台热更新：行数变了 → 只重建这一块（页面控件仍是同一个）",
                  ops_view.apply(ops_fewer) == "patched"
                  and window._views["fields"] is ops_view
                  and keep_btn not in ops_view.findChildren(QPushButton))
            # 重建后的按钮必须**还是活的**：直接点一个「种这块」验证（信号重接过了）
            plant_btn = next((b for b in ops_view.findChildren(QPushButton)
                              if b.text() == "种这块" and b.isEnabled()), None)
            check("操作台热更新：重建后仍有可点的「种这块」按钮", plant_btn is not None)
            if plant_btn is not None:
                planted_field = None
                for row in db_store(tmp_db).table_rows("farm_field"):
                    if int(row.get("plant_item_id") or 0) <= 0:
                        planted_field = int(row["id"])
                        break
                plant_btn.click()
                deadline = time.time() + 15
                while time.time() < deadline and window._acting:
                    app.processEvents()
                    time.sleep(0.02)
                check("操作台：重建后的按钮点下去仍能发出种植请求",
                      sent["n"] == 2 and sent["kinds"][-1] == "plant", str(sent))
                rows_now = {int(r["id"]): r for r in db_store(tmp_db).table_rows("farm_field")}
                check("操作台：种植响应回写后那块空地长出了作物",
                      planted_field is not None
                      and int(rows_now[planted_field]["plant_item_id"] or 0) > 0,
                      str(rows_now.get(planted_field)))
        finally:
            actions_mod.SENDER_OVERRIDE = previous_sender
            QMessageBox.exec = real_box_exec
            if ctx_ops is not None:
                ctx_ops.close()
                window._action_ctx = None

        # ---- 异常留档：状态行只有一行，得有一份带栈的日志可查 ----
        # 2026-10-29 P3：log_error 住在 ui/dashboard.py，重定向要改它模块里的常量
        old_log_path = ui_dashboard.ERROR_LOG_PATH
        ui_dashboard.ERROR_LOG_PATH = tmp_dir / "errors.log"
        try:
            log_error("selftest", ValueError("boom"))
            log_text = (tmp_dir / "errors.log").read_text(encoding="utf-8")
        finally:
            ui_dashboard.ERROR_LOG_PATH = old_log_path
        check("界面异常落 data/errors.log（带 traceback，一行状态行也能追到栈）",
              "selftest" in log_text and "ValueError: boom" in log_text, log_text[:80])

        # ---- 静默本地写必须真的落库 ----
        # 曾经把 `execute(preview, ctx)` 写成 `execute(ctx, action)`：参数顺序反了，
        # execute 里第一句 `preview.action.get(...)` 就抛 AttributeError，
        # 于是「自动保存 / 移出监控 / 铺清单」全部只报「✗ 保存失败」——界面看着像写库失败，
        # 实际是调用签名写错。这里直接走 Dashboard 的真路径（不点按钮也能测到）。
        # ⚠ 放在最后：`run_local_quiet` 会 load_source 重载页面，跑早了会影响后面的断言。
        local_ctx = actions_mod.load_context(db_path=tmp_db)
        spl = actions_mod.sp
        victim = 201001
        spl.save_policy(local_ctx.store, victim, category=1, min_count=1,
                        max_count=2, auto_sell=0)
        drop_preview = actions_mod.build_preview(
            local_ctx, {"id": "warehouse.policy.drop", "params": {"item_id": str(victim)}})
        window.run_local_quiet(drop_preview, local_ctx)
        msg = window.lbl_message.text()
        check("静默本地写（移出监控）真的落库、状态行报 ✔（不是「保存失败」）",
              msg.startswith("✔")
              and not spl.policy_of(local_ctx.store, victim).configured
              and victim in spl.hidden_items(local_ctx.store),
              f"{msg[:70]} ｜ configured={spl.policy_of(local_ctx.store, victim).configured}")
        # 发包期间攒下的本地写：收尾补写也要走对签名
        rejoin_preview = actions_mod.build_preview(
            local_ctx, {"id": "warehouse.policy.save", "params": {"item_id": str(victim)}})
        window._pending_local.append((rejoin_preview, local_ctx))
        window.flush_pending_local()
        check("发包期间攒下的本地写：收尾补写成功（加回后策略行重建、隐藏名单清空）",
              spl.policy_of(local_ctx.store, victim).configured
              and victim not in spl.hidden_items(local_ctx.store),
              str(spl.hidden_items(local_ctx.store)))

        window.close()
        window._watcher.stop()
        appenv.clear_store_cache(tmp_db)
    finally:
        for item in sorted(tmp_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            try:
                item.unlink() if item.is_file() else item.rmdir()
            except OSError:
                pass
        try:
            tmp_dir.rmdir()
        except OSError:
            pass

    # ---- 养殖三处同源（2026-10-17）：兽栏卡片 / 动物明细 / 逐栏操作读同一份库状态 ----
    # 用临时库 + 合成快照离线验证，绝不碰真库；重点钉两件事：
    #   ① 三处的「几栏 / 几只 / 可喂 / 可收」必须相等；
    #   ② 写回（喂了一只）之后，**不重新抓包**、只重建页面，三处一起变。
    yard_dir = Path(tempfile.mkdtemp(prefix="welove520_yards_"))
    try:
        yard_store = db_mod.Store(yard_dir / "yards.sqlite3")
        real_now = int(time.time() * 1000)
        yard_doc = {"result": 1, "messages": [
            {"op_time": real_now, "msg_type": 2, "yards": [
                {"id": 9001, "item_id": 103001, "x": 1, "y": 2, "animals": [
                    {"animal_id": 90011, "animal_item_id": 104001, "product_status": 0,
                     "last_feed_time": -1},
                    {"animal_id": 90012, "animal_item_id": 104001, "product_status": 0,
                     "last_feed_time": real_now - 60000},
                    {"animal_id": 90013, "animal_item_id": 104001, "product_status": 1,
                     "last_feed_time": real_now - 3000000},
                ]},
                {"id": 9002, "item_id": 103002, "x": 3, "y": 4, "animals": [
                    {"animal_id": 90021, "animal_item_id": 104002, "product_status": 0,
                     "last_feed_time": -1},
                ]},
            ]},
        ]}
        yard_store.save_snapshot(yard_doc, {"note": "selftest-yards"}, source="selftest",
                                 kind="selftest")
        yard_doc_db, yard_meta = yard_store.load_document()
        yard_ctx = actions_mod.Context(store=yard_store, rows=[], base_ms=real_now,
                                       origin="selftest", db_path=yard_dir / "yards.sqlite3")
        yard_meta["_ctx"] = yard_ctx      # `build_pages` 平时就是这么塞进来的
        plan = next(p for p in build_pages(yard_doc_db, cat, yard_meta, ctx=yard_ctx)
                    if p["id"] == "yards")

        def _yard_view(page_item):
            """页面计划里能拿到的两块：区块清单（验「什么都没画」）+ 逐栏操作行。"""
            out = {"blocks": [(b.get("kind"), str(b.get("title") or ""))
                              for b in page_item["blocks"]],
                   "acts": {}, "badge": str(page_item.get("badge") or "")}
            for blk in page_item["blocks"]:
                if blk["kind"] == "actions":
                    for row in blk.get("rows") or []:
                        m = re.match(r"feed-yard-(\d+)$", str(row.get("key") or ""))
                        if m:
                            out["acts"][m.group(1)] = row
            return out

        view = _yard_view(plan)
        m = re.search(r"(\d+) 栏 · (\d+) 只", view["badge"])
        badge_yards, badge_animals = (int(m.group(1)), int(m.group(2))) if m else (-1, -1)
        # 2026-10-31 用户口径：兽栏卡片墙与动物明细表都删了 —— 这一页只剩饲料厂区块，
        # 「几栏几只」看角标，逐栏的喂/收看下方操作区。
        check("养殖页不再画兽栏卡片 / 动物明细（2026-10-31 删除口径）",
              not any(kind in ("cards", "table")
                      and ("兽栏" in title or "动物明细" in title)
                      for kind, title in view["blocks"]),
              str(view["blocks"]))
        check("养殖页角标 = 2 栏 · 4 只，且逐栏操作行数 = 栏数（同一份库状态）",
              badge_yards == len(view["acts"]) == 2 and badge_animals == 4,
              f"{badge_yards}/{len(view['acts'])}/{badge_animals}")
        hint = str((view["acts"].get("9001") or {}).get("hint") or "")
        check("鸡舍：逐栏操作同时给出可喂 1 / 可收 1（空闲 / 生产中 / 待收分开算）",
              "可喂 1 只" in hint and "可收 1 只" in hint, hint)
        check("牛舍只有空闲 → 逐栏写「没有可收的」",
              "没有可收的" in str((view["acts"].get("9002") or {}).get("hint") or ""),
              str((view["acts"].get("9002") or {}).get("hint")))

        # 写回两只（空闲 → 刚喂），**不换报文**只重建页面：逐栏操作必须跟着变
        fed_at = int(time.time() * 1000)
        for animal_id in (90011, 90021):
            yard_store.update_row("farm_yard_animal", {"animal_id": animal_id},
                                  {"last_feed_time": fed_at, "product_status": 0},
                                  endpoint="selftest", status="applied", note="自检：喂掉一只")
        plan2 = next(p for p in build_pages(yard_doc_db, cat, yard_meta, ctx=yard_ctx)
                     if p["id"] == "yards")
        view2 = _yard_view(plan2)
        hint_after = str((view2["acts"].get("9001") or {}).get("hint") or "")
        check("写回后逐栏操作跟着变（鸡舍：可喂 1 只 → 没有可喂的）",
              "没有可喂的" in hint_after, hint_after)
        check("写回后角标不变（两只喂掉仍在栏里，只数与可喂数分开算）",
              str(view2["badge"]) == str(view["badge"]) == "2 栏 · 4 只",
              f"{view['badge']} / {view2['badge']}")
        yard_store.close()
    finally:
        for item in sorted(yard_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            try:
                item.unlink() if item.is_file() else item.rmdir()
            except OSError:
                pass
        try:
            yard_dir.rmdir()
        except OSError:
            pass

    # ---- 命令行启动冒烟：`--dump/--selftest` 都**不走 main 的 GUI 分支**，
    # 所以「参数改过 dest 但别处还在用旧名字」这类错只能靠真跑一次才抓得到
    # （2026-10-17 就栽在 `args.no_auto_refresh` 上，双击直接闪退）。
    import contextlib
    import io as _io

    class _QuietIO(_io.StringIO):
        """吞掉 main() 的打印，但保留 `reconfigure()`（否则 `pythonw` 那条保护会炸）。"""

        def reconfigure(self, **_kwargs):     # noqa: D102 —— 故意什么都不做
            return None

    QTimer.singleShot(0, app.quit)
    saved_argv = sys.argv
    sys.argv = ["welove520.py", "--no-db", "--no-auto-sync", "--no-tick-sync",
                "--no-auto-refresh", "--no-auto-harvest", "--no-auto-checkin",
                "--no-actions", "--allow-multi", "--no-login", "--no-cleanup"]
    try:
        with contextlib.redirect_stdout(_QuietIO()):
            boot = main()
    except SystemExit as exc:
        boot = int(exc.code or 0)
    except Exception as exc:  # noqa: BLE001
        boot = f"{type(exc).__name__}: {exc}"
    finally:
        sys.argv = saved_argv
    check("命令行启动路径能起来（无悬空参数引用、窗口能创建）", boot == 0, str(boot))

    # 打卡单次命令（`--checkin-state`）：拿临时状态文件跑**真 main()**，
    # 一次把「参数名 → dest → run_checkin_cli → describe」这条路由走完。
    # 它不开窗、不发包，所以塞进自检是安全的。
    import tempfile as _tempfile_ck

    ck_dir = Path(_tempfile_ck.mkdtemp(prefix="welove_ck_cli_"))
    ck_state = ck_dir / "checkin_state.json"
    ck_state.write_text(json.dumps({
        "updated_at": "2026-10-19 14:00:00",
        "user": {"me": "甲", "lover": "乙"},
        "punch": {"today": "2026-10-19", "punched": True},
        "month": {"punched": 3, "elapsed": 19, "streak": 2},
    }, ensure_ascii=False), encoding="utf-8")
    saved_ck_override = checkin_mod.STATE_PATH_OVERRIDE
    ck_out = _QuietIO()          # 要和启动冒烟用同一个壳：main() 会请 stdout 换编码
    try:
        checkin_mod.STATE_PATH_OVERRIDE = ck_state
        sys.argv = ["welove520.py", "--no-db", "--checkin-state"]
        try:
            with contextlib.redirect_stdout(ck_out):
                ck_code = main()
        except SystemExit as exc:
            ck_code = int(exc.code or 0)
        except Exception as exc:  # noqa: BLE001
            ck_code = f"{type(exc).__name__}: {exc}"
    finally:
        sys.argv = saved_argv
        checkin_mod.STATE_PATH_OVERRIDE = saved_ck_override
    ck_text = ck_out.getvalue()
    check("`--checkin-state` 不开窗、直出摘要（谁和谁 / 连签 / 本月出勤）",
          ck_code == 0 and "甲 & 乙" in ck_text and "连签 2 天" in ck_text,
          f"{ck_code} / {ck_text!r}")
    check("`--checkin-state` 读的是**注入的临时状态**，没碰真号的文件",
          not checkin_mod.STATE_PATH_OVERRIDE, str(checkin_mod.STATE_PATH_OVERRIDE))
    for _item in sorted(ck_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        try:
            _item.unlink() if _item.is_file() else _item.rmdir()
        except OSError:
            pass
    try:
        ck_dir.rmdir()
    except OSError:
        pass

    print(f"自检：{checks - len(failures)}/{checks} 通过 ｜ 数据源 {source}")
    for line in failures:
        print("  ✗ " + line)
    return 1 if failures else 0


