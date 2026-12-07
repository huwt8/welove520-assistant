# 熊猫侦探社

> 由 `playbook.py` 自动生成（手改会被覆盖）。判据只在 `farm_panda:segment_from_document` 一处实现。

- **入口 / 建筑**：熊猫侦探社（`msg_type=29`）
- **页面**：`panda`（左侧导航） ｜ **通道**：`panda`
- **状态落在**：`checkin_state.json` 的 `farm_panda` 段（info / offers / bought）
- **名单 / 策略**：`data/accounts/<号>/panda_watch.json`（目标物品 + 自动找 / 自动买开关）

## 数据从哪来

- `msg_type=29` `REDPANDA_INFO` —— hire_and_panda；雇佣 / 睡觉 / 结果有效期 / 雇佣卡
- `msg_type=32` `items` —— find 回执：三档报价 ×2/×4/×6
- `msg_type=31` `sleep_left_time` —— buy 回执：买完要睡 2 小时

## 状态怎么判

- **hired**：`0` = 未雇佣（绝不自动花彩虹币）、`1` = 在岗
- **sleeping**：`0` = 醒着、`1` = 睡觉中（买完要睡 2 小时）
- **has_result**：`0` = 没有结果（findItemLeftTime=-2）、`1` = 有结果待买（3 小时过期）

判据函数：`farm_panda:segment_from_document`（页面、通道探针、落盘同步都调它，不许各写一份）

## 怎么发包

**只读**（不花资源、可随时调）：

- `/v1/game/farm/panorama` — 全景（`msg_type=29` 就是状态）
- `/v1/game/farm/panda/query` — 单独查一次状态

**写**（会改服务端状态，走「预演 → 确认 → 当场重算 ts/签名 → 受理才回写」）：

- `/v1/game/farm/panda/find` — 找物（免费）（动作 `farm.panda`）
  - 关键参数：item_id
- `/v1/game/farm/panda/buy` — 买数量最多那档（动作 `farm.panda`）
  - 关键参数：only_id = 那一档的 id
- `/v1/game/farm/panda/hire` — 雇佣（**只手动**，花彩虹币）（动作 `farm.panda.hire`）
  - 关键参数：hire_id 1/2/3 = 15/60/100 彩虹币
  - ⚠ 自动化里一条都不发 —— 花彩虹币必须人来点
- `/v1/game/farm/panda/refuse` — 放弃这次结果（动作 `farm.panda`）
  - 关键参数：无参数

常见返回码（来自代码里的 `RESULT_NOTES`，改一处手册跟着变）：

| result | 人话 |
|---|---|
| 160 | 签名不对（endpoint 传错时会出现） |
| 170 | token 失效 |
| 1201 | 农场侧未初始化 |
| 20047 | 小熊猫正在睡觉（买完 / 放弃后要睡 2 小时） |
| 30001 | 参数不对（item_id / only_id 抄错？） |
| 30004 | 条件不满足（状态变了？先重拉一次全景） |

## 谁来调度、多久一次

- 间隔：`600` 秒（条件满足时只守 `8` 秒防抖）
- 每日上限：`12` 轮（兜底）
- 互斥组：`无`
- 判据（人话）：每 10 分钟看一次（时间驱动：睡觉剩余 / 结果过期由服务端按绝对时刻推；一轮写一次状态文件，条件驱动会自己触发自己）

## 纪律 / 坑

「两小时间隔」不是 find 的冷却，是**买完要睡**；结果 3 小时不买就过期。同步新快照时 `offers` 跟着 `has_result` 走：结果没了就清掉旧报价。

## 自检

`python farm_panda.py --selftest`（88 条）
