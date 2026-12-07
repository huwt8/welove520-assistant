#!/usr/bin/env python3
"""固定信息资料库：物品代码 / 建筑代码 / 状态判据 / 请求协议 / 数据段字段，**全部生成**。

与 `docs/手册/` 的分工
----------------------
两套文档切分维度不同，互相不替代：

* `docs/手册/` 按**玩法**切（一个玩法一页）：火车怎么装箱、鸟巢怎么判、有什么错误码。
  回答「这件事怎么做」。
* `docs/资料库/` 按**数据类型**切（一份数据一页）：`201001` 是什么、`left_time=-1`
  什么意思、`WELOVE-UA` 长什么样、`msg_type=466` 是哪一段。
  回答「这个符号是什么意思」。

两者都从同一批真相生成：`data/catalog/farm_catalog_full.json`（配置表）、
`playbook.py`（玩法元数据）、各模块常量（请求头 / 签名 / 错误码）。

    python library.py                  # 生成 docs/资料库/
    python library.py --out <目录>      # 换个输出目录（排查时生成到临时目录对比）
    python library.py --selftest       # 校验「生成结果 vs 真相源」一致

五页：

    01-物品与代码.md     499 物品：代码 / 名称 / 来源 / 解锁 / 耗时 / 产量 / 单价 / 材料
    02-建筑与代码.md     440 建筑：代码 / 名称 / type / 尺寸 / 解锁 / 建造耗时 / 产出
    03-状态与判据.md     20 个玩法的状态字段 → 取值含义 + 判据函数 + 状态落在哪
    04-请求与协议.md     请求头逐条 / 签名算法 / 接口清单（读·写）/ 错误码总表
    05-数据段与字段.md   `msg_type` 语义表 + 字段词表 + 每个段被哪些玩法用

纪律
----
**这里一个数字都不许手写**。改了配置表 / 注册表 / 常量，重跑一次就够；
`--selftest` 会拿生成出来的文本回查真相源（条目数、关键常量、每个错误码是否都在），
漂了就红 —— 免得像以前那样「文档写着 555 项、代码已经是 564 项」。
"""

from __future__ import annotations

import importlib
import sys
from collections import defaultdict
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

import catalog  # noqa: E402
import item_graph as graph  # noqa: E402
import playbook  # noqa: E402

OUT_DIR = APP_ROOT / "docs" / "资料库"

#: 物品页的分组顺序（按来源；`KIND_ORDER` 之外的一律落到「其他」组尾）
KIND_ORDER = (
    graph.KIND_CROP, graph.KIND_TREE, graph.KIND_ANIMAL, graph.KIND_HIVE,
    graph.KIND_FACTORY, graph.KIND_KITCHEN, graph.KIND_FISH, graph.KIND_BUILD,
    graph.KIND_SHOP, graph.KIND_OTHER,
)

#: 建筑 type 里**已经用代码确认过**的几个（`item_graph._building_kind` /
#: `feed_lover_animals.yard_config`）；其余只有数值、没有语义，资料库如实标
#: 「未标注」而不是猜。
BUILDING_TYPE_LABELS = {
    103: "畜栏（装动物）",
    104: "动物（养殖）",
    105: "工厂",
    106: "果树 / 花丛",
    107: "蜂箱（装蜜蜂）",
}

BANNER = ("> 本页由 `python library.py` 生成，**手改会被下次生成覆盖**。\n"
          "> 改了配置表 / playbook / 模块常量，重跑一次即可；`python library.py --selftest` 校验没漂。")


# --------------------------------------------------------------------------- 小工具

def _cell(value: object) -> str:
    """表格单元格：竖线转义、None 变 `—`、换行压平。"""
    text = "—" if value is None or value == "" else str(value)
    return text.replace("|", "\\|").replace("\n", " ").strip()


def _yes_no(value: object) -> str:
    return "是" if value else "—"


def _seconds(value: object) -> str:
    """秒 → 人话（0/None 显示 `—`）。"""
    try:
        seconds = int(value or 0)
    except (TypeError, ValueError):
        return "—"
    return graph.human_time(seconds) if seconds > 0 else "—"


def _table(headers: list[str], rows: list[list[object]]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |",
             "|" + "|".join("---" for _ in headers) + "|"]
    lines += ["| " + " | ".join(_cell(c) for c in row) + " |" for row in rows]
    return lines


def _materials(producer) -> str:
    if not producer or not producer.materials:
        return "—"
    return "、".join(f"{graph.name_of(mid)}×{cnt}" for mid, cnt in producer.materials)


# --------------------------------------------------------------------------- 01 物品

def _id_segments(cat: catalog.Catalog) -> list[list[object]]:
    """按 6 位 id 的前三位分段（`201xxx` = 作物、`204xxx` = 加工品…），给个速查。

    分段是**从配置表实际分布算出来的**，不是抄一份规则；名称取每组前三个当样例。
    """
    buckets: dict[int, list[int]] = defaultdict(list)
    for item_id in cat.products:
        buckets[item_id // 1000].append(item_id)

    rows: list[list[object]] = []
    for prefix in sorted(buckets):
        ids = sorted(buckets[prefix])
        samples = "、".join(cat.name(i) or f"#{i}" for i in ids[:3])
        if len(ids) > 3:
            samples += " …"
        rows.append([f"`{prefix}xxx`", len(ids), f"{ids[0]} ~ {ids[-1]}", samples])
    return rows


def items_md(cat: catalog.Catalog) -> str:
    groups: dict[str, list[tuple[int, list]]] = defaultdict(list)
    for item_id in sorted(cat.products):
        made = graph.producers(item_id)
        kind = made[0].kind if made else graph.KIND_SHOP
        groups[kind].append((item_id, made))

    lines = [f"# 物品与代码（{len(cat.products)} 种）", "", BANNER, "",
             "查「这个 id 是什么」：本页。查「这件东西怎么来 / 缺了先动哪一步」："
             "`python item_graph.py` 或看 `docs/手册/items.md`。", "",
             "## 一、代码段速查", "",
             "先按前三位定位大概范围，再去下面分组里搜精确 id（`Ctrl+F` 搜数字最快）。", ""]
    lines += _table(["id 段", "数量", "范围", "举例"], _id_segments(cat))

    lines += ["", "## 二、按来源分组", "",
              "分组按**主来源**（`item_graph.producers()`）；一件东西多条产线时只看第一条，"
              "整链耗时用 `item_graph.lead_time()`。「来源」列只写谁产，耗时与产量单列。", ""]

    for kind in KIND_ORDER:
        rows = groups.get(kind) or []
        if not rows:
            continue
        lines += [f"### {graph.KIND_LABELS.get(kind, kind)}（{len(rows)}）", ""]
        table = []
        for item_id, made in rows:
            entry = cat.products.get(item_id) or {}
            raw = entry.get("raw_config") or {}
            first = made[0] if made else None
            price = graph.sell_price(item_id)
            table.append([
                item_id,
                entry.get("display_name"),
                (f"{graph.KIND_LABELS.get(first.kind, first.kind)}·{first.name}"
                 if first else "商店 / 活动（配置表无产线）"),
                raw.get("level_unlock"),
                _seconds(raw.get("time_produce")),
                raw.get("quantity"),
                f"{price:g}" if price else "—",
                _materials(first),
            ])
        lines += _table(["代码", "名称", "谁产", "解锁 Lv",
                         "一份耗时", "一次产", "单价", "材料"], table)
        lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- 02 建筑

def buildings_md(cat: catalog.Catalog) -> str:
    by_type: dict[object, list[int]] = defaultdict(list)
    for building_id in sorted(cat.buildings):
        raw = (cat.buildings[building_id].get("raw_config") or {})
        by_type[raw.get("type")].append(building_id)

    lines = [f"# 建筑与代码（{len(cat.buildings)} 种）", "", BANNER, "",
             "建筑 id 就是**实例 id 的前缀表**：服务端 `farmlands[].id` / `factories[].id` "
             "是实例号（9~10 位），配置表里的建筑是 6 位 `101xxx~1xxxxx`。", "",
             "`type` 只确认了 103/104/105/106/107 五种语义（见 `item_graph._building_kind`），"
             "其余按数值分组、标「未标注」——**不猜**。", ""]

    for type_key in sorted(by_type, key=lambda t: (t is None, t)):
        ids = by_type[type_key]
        label = BUILDING_TYPE_LABELS.get(type_key, "未标注")
        lines += [f"## type={type_key} · {label}（{len(ids)}）", ""]
        table = []
        for building_id in ids:
            entry = cat.buildings[building_id]
            raw = entry.get("raw_config") or {}
            width, length = raw.get("width"), raw.get("length")
            size = f"{width}×{length}" if width or length else "—"
            made = cat.building_products.get(building_id) or entry.get("produced_products") or []
            names = "、".join(f"{m.get('product_name')}" for m in made[:6]) or "—"
            if len(made) > 6:
                names += f" …（共 {len(made)}）"
            table.append([
                building_id, entry.get("display_name"), size,
                raw.get("level_unlock"), _seconds(raw.get("time_build")),
                _yes_no(raw.get("moveable")), names,
            ])
        lines += _table(["代码", "名称", "占地", "解锁 Lv", "建造耗时", "可移动", "产出"], table)
        lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- 03 状态

def states_md() -> str:
    entries = list(playbook.PLAYBOOKS)
    lines = ["# 状态与判据（%d 个玩法）" % len(entries), "", BANNER, "",
             "「这个字段取 1 是什么意思」查本页；「这一轮该不该发包」看判据函数本体 —— "
             "元数据只指路，**判据永远只有模块里那一个函数**。", "",
             "口径：状态取值来自 `playbook.py` 的 `states`；判据来自 `judge=`；"
             "「状态落在」说明服务端状态在本地存哪儿。", ""]

    # 字段 → 玩法 的反向索引：同一个名字在不同玩法里含义可能不同（`status` 就有四种）
    field_users: dict[str, list[str]] = defaultdict(list)
    field_values: dict[str, int] = defaultdict(int)
    for entry in entries:
        for field_name, mapping in entry.states:
            field_users[field_name].append(entry.name)
            field_values[field_name] += len(mapping)

    lines += ["## 一、字段 → 玩法", "",
              "同名不同义的重灾区是 `status` / `left_time`：**先确认在哪一页**，再看取值。", ""]
    lines += _table(["字段", "出现在哪些玩法", "取值个数"],
                    [[f"`{name}`", "、".join(owners), field_values[name]]
                     for name, owners in sorted(field_users.items())])
    lines += ["", "## 二、逐个玩法", ""]

    for entry in entries:
        lines += [f"### {entry.name}（`{entry.key}`）", ""]
        lines.append(f"- **建筑 / 入口**：{entry.building}")
        if entry.data:
            segs = "、".join(f"`msg_type={seg.msg_type}`"
                             + (f"（`{seg.key}`）" if seg.key else "") for seg in entry.data)
            lines.append(f"- **数据段**：{segs}")
        if entry.judge:
            lines.append(f"- **判据**：`{entry.judge}`")
        if entry.storage:
            lines.append(f"- **状态落在**：{entry.storage}")
        lanes = ([entry.lane] if entry.lane else []) + list(entry.extra_lanes)
        if lanes:
            lines.append(f"- **通道**：`{'`、`'.join(lanes)}`")
        lines.append("")

        if entry.states:
            table = []
            for field_name, mapping in entry.states:
                for value, meaning in mapping.items():
                    table.append([f"`{field_name}`", value, meaning])
            lines += _table(["字段", "取值", "含义"], table)
        else:
            lines.append("（无状态机 —— 这一页只做只读展示或纯时间驱动）")
        lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- 04 协议

def _request_headers() -> list[tuple[str, str, str]]:
    """(头, 值, 说明) —— 值与 `lover_api.post()` 里那份逐字一致。"""
    import lover_api

    return [
        ("Host", lover_api.host_header(), "跟着 `LOVER_API_BASE` 走（方便指向本地 mock）"),
        ("Accept-Encoding", "identity", "**不要压缩**：抓包对照与样本落盘都按明文比对"),
        ("WELOVE-UA",
         lover_api.WELOVE_UA,
         "游戏端特征串：设备/ROM/OSV/客户端版本/语言/平台。改它等于换设备，"
         "风控会当新客户端"),
        ("Content-Type", "application/x-www-form-urlencoded", "表单体，但**不做 urlencode**"),
        ("User-Agent", lover_api.UA, "安卓 Dalvik 串（与 WELOVE-UA 配套）"),
        ("Connection", "Keep-Alive", "单发不重试，但保持连接省握手"),
        ("Content-Length", "（urllib 自动补）", "`plan()` 打印的请求文本里会显式补上"),
    ]


def _sign_steps() -> list[str]:
    import lover_sig

    prefix = ", ".join(str(b) for b in lover_sig.PREFIX)
    suffix = ", ".join(str(b) for b in lover_sig.SUFFIX)
    return [
        "1. `ts = 当前毫秒`，并进参数（`ts` 参与签名，服务端校验时效）",
        "2. 每个参数拼成 `值=键`（值是对象/数组时先 `JSON.stringify`），**不含 `sig`** 本身",
        "3. 按 JS 默认排序（UTF-16 码元）升序",
        "4. `d = METHOD&path&排序后参数;join(\";\")`，末尾补一个 `;`",
        "5. `g = PREFIX + utf8(d) + SUFFIX`（逐字节拼接，见下表）",
        "6. `sig = md5(g)` 的 32 位小写十六进制",
        "",
        f"| 常量 | 字节 | 说明 |",
        f"|---|---|---|",
        f"| `PREFIX` | `{prefix}` | 8 字节，写在明文前面 |",
        f"| `SUFFIX` | `{suffix}` | 8 字节，写在明文后面 |",
    ]


def _error_rows() -> list[tuple[str, int, str]]:
    """(模块, 码, 含义) —— 顺着 playbook 的 `errors_from` 找，不在资料库重抄一份。"""
    rows: list[tuple[str, int, str]] = []
    for entry in playbook.PLAYBOOKS:
        if not entry.errors_from:
            continue
        try:
            table = playbook.resolve(entry.errors_from)
        except Exception:  # noqa: BLE001 —— 模块导入失败不该让整页生不出来
            continue
        if not isinstance(table, dict):
            continue
        module_name = entry.errors_from.split(":")[0]
        for code, meaning in table.items():
            rows.append((module_name, code, str(meaning)))
    return rows


def protocol_md() -> str:
    import lover_api

    apis: list[tuple[str, str, str, str, str, str]] = []
    for entry in playbook.PLAYBOOKS:
        for api in entry.reads:
            apis.append([entry.name, "读", api.path, api.label, api.body or "—",
                         api.action or "—", api.module or "—"])
        for api in entry.writes:
            apis.append([entry.name, "写", api.path, api.label, api.body or "—",
                         api.action or "—", api.module or "—"])

    lines = ["# 请求与协议", "", BANNER, "",
             f"BASE_URL：`{lover_api.BASE_URL}`（可用环境变量 `LOVER_API_BASE` / "
             f"`LOVER_API_HOST` 指向 mock）", "",
             "## 一、请求头", "",
             "发包只有一条路：`lover_api.post()` / `post_raw()`。头是写死的，"
             "**不要在调用处另加**（除了调试用的 `X-` 前缀）。", ""]
    lines += _table(["请求头", "值", "为什么是这个值"],
                    [[name, f"`{value}`", why] for name, value, why in _request_headers()])

    lines += ["", "## 二、签名（`lover_sig.calculate_sig`）", "",
              "已用真实抓包样本复现；只验证过 `/v1/game/farm/` 命名空间。", ""]
    lines += _sign_steps()

    lines += ["", "## 三、接口清单", "",
              "「动作 id」是操作层 `lover_actions.ACTIONS` 里的键 —— 界面上每个按钮对应一个；"
              "写操作必须先出预演（`build_preview`），确认后当场重算 ts/签名才发。", ""]
    lines += _table(["玩法", "读/写", "路径", "用途", "关键参数", "动作 id", "所在模块"], apis)

    errors = _error_rows()
    lines += ["", f"## 四、错误码总表（{len(errors)} 条）", "",
              "只收录**已经踩过并记录**的码；各模块的 `RESULT_NOTES` 是唯一真相，"
              "本表顺着 `playbook.errors_from` 汇总。", ""]
    lines += _table(["模块", "码", "含义"],
                    [[module, code, meaning] for module, code, meaning in errors])
    return "\n".join(lines)


# --------------------------------------------------------------------------- 05 数据段

def segments_md(cat: catalog.Catalog) -> str:
    users: dict[int, list[str]] = defaultdict(list)
    for entry in playbook.PLAYBOOKS:
        for seg in entry.data:
            if entry.name not in users[seg.msg_type]:
                users[seg.msg_type].append(entry.name)

    lines = ["# 数据段与字段", "", BANNER, "",
             "响应是一串 `messages[]`，每段以 `msg_type` 分类。查「466 是哪段」看第一张表；"
             "查「`left_time=-1` 什么意思」看第二张表。", "",
             f"## 一、`msg_type` 语义（{len(catalog.MSG_TYPE_SEMANTIC)} 种）", "",
             "语义表在 `catalog.MSG_TYPE_SEMANTIC`；最后一列是从 playbook 反查的「谁在用」，"
             "空 = 目前没有玩法消费它。", ""]
    rows = []
    for msg_type in sorted(catalog.MSG_TYPE_SEMANTIC):
        rows.append([msg_type, f"`{catalog.MSG_TYPE_SEMANTIC[msg_type]}`",
                     "、".join(users.get(msg_type) or []) or "—"])
    lines += _table(["msg_type", "语义 key", "用它的玩法"], rows)

    lines += ["", f"## 二、字段词表（{len(cat.glossary)} 条）", "",
              "配置表自带 `runtime_field_glossary`，`catalog.EXTRA_FIELD_NOTES` 补的是"
              "抓包里确认过、但配置表没写的部分；两者合并后就是这张表。", ""]
    lines += _table(["字段", "语义"], [[f"`{k}`", v] for k, v in sorted(cat.glossary.items())])
    return "\n".join(lines)


# --------------------------------------------------------------------------- 索引

def index_md(cat: catalog.Catalog, pages: list[tuple[str, str, int]]) -> str:
    lines = ["# welove520 资料库", "", BANNER, "",
             "按**数据类型**切的一份速查：id 是什么、状态取 1 什么意思、头该怎么带。",
             "按玩法切的文档在 [`docs/手册/`](../手册/README.md)（火车怎么装箱、鸟巢怎么判）。",
             "", "## 查什么去哪儿", "",
             "| 我想知道 | 去哪 | 怎么查 |", "|---|---|---|",
             "| `204014` 是什么、卖多少钱 | [物品与代码](01-物品与代码.md) | 搜数字，或搜中文名 |",
             "| 一件东西怎么来的、缺了先补哪步 | [物品与代码](01-物品与代码.md) + "
             "`python item_graph.py` | 看「来源」列 / 跑命令行 |",
             "| `105001` 这个建筑是干嘛的 | [建筑与代码](02-建筑与代码.md) | 搜数字 |",
             "| `left_time=-1`、`status=2` 什么意思 | [状态与判据](03-状态与判据.md) | 按玩法名找 |",
             "| 请求头长什么样、签名怎么算 | [请求与协议](04-请求与协议.md) | 第一、二节 |",
             "| 某个接口的路径和参数 | [请求与协议](04-请求与协议.md) | 第三节接口清单 |",
             "| `20145` 是什么错误 | [请求与协议](04-请求与协议.md) | 第四节错误码 |",
             "| `msg_type=466` 是哪一段 | [数据段与字段](05-数据段与字段.md) | 第一节 |",
             "", "## 本目录五页", "",
             "| 页 | 内容 | 条目 |", "|---|---|---|"]
    for name, desc, count in pages:
        lines.append(f"| [{name}]({name}) | {desc} | {count} |")

    lines += ["", "## 生成与校验", "",
              "```bash", "python library.py            # 重新生成",
              "python library.py --selftest  # 校验生成结果与真相源一致", "```", "",
              "真相源只有四处，资料库不存副本：", "",
              f"* 配置表 `data/catalog/farm_catalog_full.json`"
              f"（生成于 {cat.generated_at or '未知'}；"
              f"{len(cat.products)} 道具 / {len(cat.buildings)} 建筑）",
              "* `playbook.py`：玩法 → 数据段 / 状态取值 / 接口 / 错误码出处",
              "* `catalog.MSG_TYPE_SEMANTIC` + `runtime_field_glossary`：段与字段语义",
              "* `lover_api.py` / `lover_sig.py`：请求头与签名常量",
              "",
              "改了上面任何一处，重跑 `python library.py` 即可；`--selftest` 会回查"
              "「每个错误码 / 每个 msg_type / 每个玩法是否都出现在页面上」，漂了就红。"]
    return "\n".join(lines)


# --------------------------------------------------------------------------- 生成

def build(outdir: str | Path | None = None) -> list[Path]:
    """生成五页 + 索引，返回写出的文件路径。"""
    cat = catalog.get_catalog()
    if not cat.available:
        raise SystemExit("✗ 配置表读不到：data/catalog/farm_catalog_full.json 不存在或损坏")

    target = Path(outdir) if outdir else OUT_DIR
    target.mkdir(parents=True, exist_ok=True)

    pages = [
        ("01-物品与代码.md", "物品 id ↔ 名称 ↔ 来源 / 耗时 / 单价 / 材料", items_md(cat)),
        ("02-建筑与代码.md", "建筑 id ↔ 名称 ↔ type / 占地 / 建造耗时 / 产出", buildings_md(cat)),
        ("03-状态与判据.md", "每个玩法的状态字段取值含义 + 判据 + 存储位置", states_md()),
        ("04-请求与协议.md", "请求头 / 签名算法 / 接口清单 / 错误码总表", protocol_md()),
        ("05-数据段与字段.md", "`msg_type` 语义 + 字段词表", segments_md(cat)),
    ]

    written: list[Path] = []
    api_total = sum(len(entry.reads) + len(entry.writes) for entry in playbook.PLAYBOOKS)
    index_meta = [
        ("01-物品与代码.md", "物品 id ↔ 名称 ↔ 谁产 / 耗时 / 单价 / 材料", len(cat.products)),
        ("02-建筑与代码.md", "建筑 id ↔ 名称 ↔ type / 占地 / 建造耗时 / 产出", len(cat.buildings)),
        ("03-状态与判据.md", "每个玩法的状态字段取值含义 + 判据 + 存储位置",
         len(playbook.PLAYBOOKS)),
        ("04-请求与协议.md", "请求头 / 签名算法 / 接口清单 / 错误码总表",
         f"{api_total} 接口 · {len(_error_rows())} 码"),
        ("05-数据段与字段.md", "`msg_type` 语义 + 字段词表",
         f"{len(catalog.MSG_TYPE_SEMANTIC)} 段 · {len(cat.glossary)} 字段"),
    ]
    for filename, _desc, text in pages:
        path = target / filename
        path.write_text(text.rstrip() + "\n", encoding="utf-8")
        written.append(path)

    readme = target / "README.md"
    readme.write_text(index_md(cat, index_meta).rstrip() + "\n", encoding="utf-8")
    written.append(readme)
    return written


# --------------------------------------------------------------------------- 自检

def selftest() -> int:
    """生成到临时目录，再拿文本回查真相源（不写 docs/资料库，避免半成品落盘）。"""
    import tempfile

    total = failed = 0

    def check(label: str, ok: bool, detail: str = "") -> None:
        nonlocal total, failed
        total += 1
        if not ok:
            failed += 1
            print(f"  ✗ {label}" + (f" ｜ {detail}" if detail else ""))

    with tempfile.TemporaryDirectory() as tmp:
        written = build(tmp)
        texts = {path.name: path.read_text(encoding="utf-8") for path in written}

    cat = catalog.get_catalog()
    check("五页 + 索引都写出来了", len(texts) == 6, f"{len(texts)} 个文件")

    # ---- 物品页：条目数必须等于配置表 ----
    import re

    items = texts.get("01-物品与代码.md", "")
    item_rows = re.findall(r"^\| (\d{6}) \|", items, re.M)
    check("物品页条数 = 配置表道具数",
          len(item_rows) == len(cat.products),
          f"页面 {len(item_rows)} 行 / 配置表 {len(cat.products)}")
    check("物品页每个 id 都出现",
          all(str(i) in items for i in cat.products), "有物品漏了")
    honey_row = next((line for line in items.splitlines() if line.startswith("| 211001 |")), "")
    check("蜂糖按「蜂箱」归类（`category=1` 是谷仓品类，不等于种植农田）",
          "蜂箱" in honey_row and "农田" not in honey_row, honey_row[:110])

    # ---- 建筑页 ----
    buildings = texts.get("02-建筑与代码.md", "")
    building_rows = re.findall(r"^\| (\d{6}) \|", buildings, re.M)
    check("建筑页条数 = 配置表建筑数",
          len(building_rows) == len(cat.buildings),
          f"页面 {len(building_rows)} 行 / 配置表 {len(cat.buildings)}")
    check("建筑页每个 id 都出现",
          all(str(i) in buildings for i in cat.buildings), "有建筑漏了")

    # ---- 状态页：每个玩法都有一节 ----
    states = texts.get("03-状态与判据.md", "")
    check("状态页覆盖全部玩法",
          all(f"`{entry.key}`" in states for entry in playbook.PLAYBOOKS),
          "有玩法没出现")
    check("状态页把每个状态字段都列出来了",
          all(f"`{name}`" in states
              for entry in playbook.PLAYBOOKS for name, _mapping in entry.states),
          "有状态字段漏了")

    # ---- 协议页：请求头/签名/错误码 ----
    import lover_api
    import lover_sig

    proto = texts.get("04-请求与协议.md", "")
    check("请求头用的是 lover_api 里的真值（不是抄的）",
          lover_api.WELOVE_UA in proto and lover_api.UA in proto
          and lover_api.BASE_URL in proto, "头值与常量对不上")
    check("签名常量与 lover_sig 一致",
          all(str(b) in proto for b in lover_sig.PREFIX + lover_sig.SUFFIX),
          "PREFIX/SUFFIX 字节没写全")
    errors = _error_rows()
    check("错误码一条不少", all(str(code) in proto for _m, code, _t in errors),
          f"共 {len(errors)} 条")
    check("每个写接口都在清单里",
          all(api.path in proto for entry in playbook.PLAYBOOKS for api in entry.writes),
          "有写接口漏了")

    # ---- 数据段页 ----
    segs = texts.get("05-数据段与字段.md", "")
    check("msg_type 一个不少",
          all(f"| {t} |" in segs for t in catalog.MSG_TYPE_SEMANTIC),
          f"共 {len(catalog.MSG_TYPE_SEMANTIC)} 种")
    check("字段词表覆盖配置表词表",
          all(k in segs for k in cat.glossary), "有字段漏了")

    # ---- 结构纪律 ----
    check("每页都带「手改会被覆盖」的横幅",
          all("手改会被下次生成覆盖" in text for text in texts.values()),
          "有页面没写来源说明")

    passed = total - failed
    print(f"资料库自检：{passed}/{total} 项通过")
    return 0 if failed == 0 else 1


# --------------------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    if "--selftest" in args:
        return selftest()

    outdir = None
    if "--out" in args:
        index = args.index("--out")
        if index + 1 >= len(args):
            print("✗ --out 后面要给目录")
            return 2
        outdir = args[index + 1]

    written = build(outdir)
    for path in written:
        size = path.stat().st_size
        print(f"  {path.relative_to(APP_ROOT) if path.is_relative_to(APP_ROOT) else path}  ({size // 1024} KB)")
    print(f"资料库已生成：{len(written)} 个文件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
