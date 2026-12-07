"""「原始数据」页（2026-10-26 P3 从 `welove520.py` 搬出；2026-10-31 只剩这一页）。

2026-10-31 用户口径：导航里的「其他 / 其余 / 总览」三个板块整组删除 ——
建筑、物品谱系、障碍物、任务、打卡记录、开关设置（原「其他」）、其余消息段
（原「其余」，含段覆盖表）、总览（农场指标 / 账号 / 段清单 / 数据来源）**全部下线**，
本模块只保留原始报文页（`--dump` 与排查时看原样 JSON 仍要靠它）。

页面 = 纯数据（`dict`），**一个 Qt 控件都不碰**；渲染层在 `ui/render.py`。
判据不在这一层：这里只把上游模块算好的东西摆成原始 JSON 与解析文本。
"""

from __future__ import annotations

import copy
import json

import catalog as catalog_mod

from ui.blocks import messages_of, note, page


#: 「原始数据」页的缓存：`json.dumps(indent=2)` 整份报文要 30ms+，而这一页只依赖报文本身
#: （同一快照永远一样），每次热更新重算纯属浪费。只留最近一份。
_RAW_PAGE_CACHE: dict[tuple, dict] = {}


def page_raw(doc: object, cat, meta: dict) -> dict:
    msgs = messages_of(doc)
    key = (str(meta.get("source") or meta.get("name") or ""),
           str(meta.get("snapshot_id") or ""),
           int(meta.get("size") or 0), len(msgs))
    cached = _RAW_PAGE_CACHE.get(key)
    if cached is not None:
        return copy.deepcopy(cached)     # 深拷贝：下游会往 blocks 里挂操作块
    segments = []
    for index, message in enumerate(msgs):
        parsed = catalog_mod.describe_response(message, top=20)
        segments.append({
            "label": f"段 {index} · msg_type={message.get('msg_type')} · "
                     f"{catalog_mod.MSG_TYPE_SEMANTIC.get(message.get('msg_type'), '?')}",
            "json": json.dumps(message, ensure_ascii=False, indent=2),
            "parsed": "\n".join(parsed) if parsed else "（这段没有可翻译的道具 ID）",
        })
    result = page("raw", "原始数据", "原始", f"{len(segments)} 段", [
        {"kind": "raw", "title": "逐段 JSON 与配置表解析（这一段就是原样 JSON，键名原生）",
         "segments": segments},
        note(f"整份响应 {meta.get('size', 0):,} 字节；左侧下拉切换段，右侧是 catalog 的字段/道具解析。"
             f"要落成 Markdown/CSV 表格请跑 http/response_tables.py。"),
    ])
    _RAW_PAGE_CACHE.clear()              # 只留最近一份（换数据源时旧的自然丢掉）
    _RAW_PAGE_CACHE[key] = result
    return copy.deepcopy(result)
