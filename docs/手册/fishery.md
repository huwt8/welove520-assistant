# 鱼饵垂钓

> 由 `playbook.py` 自动生成（手改会被覆盖）。判据只在 `farm_fishery:plan_round` 一处实现。

- **入口 / 建筑**：熊猫垂钓大师 `105026`（Lv27，渔场）+ 鱼饵工厂 `105027`（Lv27）
- **页面**：`fishery`（左侧导航） ｜ **通道**：`fishery`
- **状态落在**：`raw_segment`（`msg_type=104`）+ `meta: fishery.state`（发包回写）；库存与上下限在 `item_policy`

## 数据从哪来

- `msg_type=104` （标量段） —— fishing；垂钓周期：`left_time` / `fish_count` / `last_fish_time` / `op_time`
- `msg_type=2` `factories` —— farm_base；两座建筑本体 + `products[]`（渔场的产物就是钓上来的海鲜）
- `msg_type=3` `warehouses` —— 诱饵与海鲜的库存（category 2）

## 状态怎么判

- **left_time**：`-1` = 现在可以垂钓（`<=0` 同义）、`>0` = 周期冷却中，`op_time + left_time` 才是下一周期
- **fish_count**：`0~1` = 本周期还能再钓、`2` = 本周期已钓满，等下一周期

判据函数：`farm_fishery:plan_round`（页面、通道探针、落盘同步都调它，不许各写一份）

## 怎么发包

**只读**（不花资源、可随时调）：

- `/v1/game/farm/panorama` — 全景（周期 + 两座厂的队列，只读）

**写**（会改服务端状态，走「预演 → 确认 → 当场重算 ts/签名 → 受理才回写」）：

- `/v1/game/farm/fishery/fish` — 垂钓一次（耗 1 份诱饵）（动作 `farm.fishery.fish`）
  - 关键参数：fishery_id + seafood_id + rainbow_coin=undefined
  - ⚠ 2026-10-29 抓包逐字（172 字节，sig 可复现）：`fishery_id` 是渔场实例 id，`seafood_id` 是**要钓的海鲜**（207001/207002/207003），`rainbow_coin` 是字面量 undefined（不是 0）
- `/v1/game/farm/factory/harvest` — 收垂钓产物（10 秒后）（动作 `factory.harvest`）
  - 关键参数：factory_id=渔场 id + product_ids
  - ⚠ 渔场的产物走**普通**工厂收获：`factory_id` 就是 `fishery_id`
- `/v1/game/farm/factory/produce` — 鱼饵厂排产诱饵（一锅 1 份）（动作 `factory.produce`）
  - 关键参数：factory_id=鱼饵厂 id + item_id=诱饵

常见返回码（来自代码里的 `RESULT_NOTES`，改一处手册跟着变）：

| result | 人话 |
|---|---|
| 20003 | 生产栏位已满（渔场只有一个槽位，产物没收走就排不进新的） |
| 20007 | 仓库已满（收进不来） |
| 20041 | 钓鱼大师太累了（本周期钓满了 / 还没到下一周期 —— 本地判据是 `fish_count < 2` 且 `left_time <= 0`） |
| 20046 | 还不能垂钓（周期没到 / 诱饵不足） |

## 谁来调度、多久一次

- 间隔：`600` 秒（条件满足时只守 `8` 秒防抖）
- 每日上限：`48` 轮（兜底）
- 互斥组：`produce`
- 判据（人话）：周期可钓（`left_time<=0` 且本周期没钓满 2 次）且海鲜低于下限、诱饵够；或诱饵低于下限且鱼饵厂有空位（本地读 msg_type=104 + 库存，0 发包）

## 纪律 / 坑

**不是普通工厂**：渔场的生产动作是 `fishery/fish`，`factory/produce` 对它无效。一次耗 1 份诱饵、产 1 件海鲜、10 秒完工，再用 `factory/harvest` 收；渔场只有 **1 个槽位**，所以顺序必须是「收 → 钓 → 等 10 秒 → 收」。**一个周期最多钓 2 次**（`fish_count`），之后 `left_time>0`，到 `op_time + left_time` 才开下一周期（实测 ≈3 小时）。诱饵低于下限时在鱼饵厂排产（配方见配置表 `material`）。⚠ 这 6 件（206001~3 / 207001~3）由本页专管，谷仓/货仓的监控清单不再列它们。

## 自检

`python farm_fishery.py --selftest`
