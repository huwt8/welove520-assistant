# 每日想你（打卡）

> 由 `playbook.py` 自动生成（手改会被覆盖）。判据只在 `checkin_lover:analyze` 一处实现。

- **入口 / 建筑**：小程序链路 `mp.welove520.com`（不在农场全景里）
- **页面**：`checkin`（左侧导航） ｜ **通道**：`checkin`
- **状态落在**：`checkin_state.json`（punch / month / tree / anniversaries）

## 数据从哪来

- **不在农场全景里**：数据来自小程序链路 / 落盘的 `checkin_state.json`（见下面「状态落在」）。

## 状态怎么判

- **punch.punched**：`0` = 今天还没打、`1` = 今天已打（再打回 2205）
- **month.streak**：`n` = 连签 n 天（由 punchData 逐日推算）

判据函数：`checkin_lover:analyze`（页面、通道探针、落盘同步都调它，不许各写一份）

## 怎么发包

**只读**（不花资源、可随时调）：

- `https://mp.welove520.com/v1/mp` — 只读刷新：月历 / 纪念日 / 爱情树

**写**（会改服务端状态，走「预演 → 确认 → 当场重算 ts/签名 → 受理才回写」）：

- `/v1/mp/daily/miss` — 今天想你（打卡）（动作 `checkin.daily`）
  - 关键参数：form_id=0
  - ⚠ 同一天重复打会回 2205，不算失败；一天只发一次
- `/tree（tree.welove520.com）` — 爱情树一键日常（动作 `checkin.tree`）
  - ⚠ 浇水 / 施肥 / 领奖按当天状态走，具体分支见 `checkin_lover`

## 谁来调度、多久一次

- 间隔：`60` 秒（条件满足时只守 `8` 秒防抖）
- 每日上限：`2` 轮（兜底）
- 互斥组：`无`
- 判据（人话）：今天还没「想你」（当天已打过 → 直接不再判定）

## 纪律 / 坑

农场之外的第二条链路（不用 sig 签名，用同一个 token）；节奏是**一天一次**，`max_per_day=2` 只给一次失败重试。

## 自检

`python checkin_lover.py --selftest`（31 条，全走假传输）
