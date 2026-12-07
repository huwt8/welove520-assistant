# 订单

> 由 `playbook.py` 自动生成（手改会被覆盖）。判据只在 `order_lover:check_order` 一处实现。

- **入口 / 建筑**：订单板（槽位 1~7，`msg_type=15`）
- **页面**：`orders`（左侧导航） ｜ **通道**：`orders`
- **状态落在**：SQLite `order_board` 表 + meta `orders.daily`（`lover.sqlite3`）
- **名单 / 策略**：`store_policy` 的三条删单规则（名单 / 零库存且不自动生产 / 超过 n 小时）

## 数据从哪来

- `msg_type=15` `orders` —— order_board；订单板（query 响应与全景都会刷新它）
- `msg_type=226` `orderCount / boxList` —— order_board_daily；当日完成单数 + 每日奖励两档（10 / 20 单，`getStatus` 0 未达成 / 1 可领 / 2 已领）
- `msg_type=102` `warehouses[].items_inc` —— warehouse_change；领宝箱到手物品

## 状态怎么判

- **status**：`0` = 待提交、`1` = 已完成待领奖
- **time_left**：`-1` = 无倒计时、`>0` = 倒计时中（这单先交不了）

判据函数：`order_lover:check_order`（页面、通道探针、落盘同步都调它，不许各写一份）

## 怎么发包

**只读**（不花资源、可随时调）：

- `/v1/game/farm/order/query` — 取订单（两次至少隔 3 秒）

**写**（会改服务端状态，走「预演 → 确认 → 当场重算 ts/签名 → 受理才回写」）：

- `/v1/game/farm/order/accomplish` — 提交一单（动作 `order.submit`）
  - 关键参数：order_id + by_rainbow_coin=0
- `/v1/game/farm/order/reward` — 领奖（动作 `order.reward`）
  - 关键参数：order_id
  - ⚠ 交单后要满 10 秒服务端才标完成；本地按 submit_ms 先等够
- `/v1/game/farm/order/refuse` — 删单（同槽位立刻换新单）（动作 `order.refuse`）
  - 关键参数：order_id
  - ⚠ 20145「未到显示时间」= 这单删不了，记黑名单 10 分钟，**不要当整轮失败**（会退避 10 分钟，把可提交的单拖住）
- `/v1/game/farm/order/boxreward` — 领每日奖励宝箱（10 / 20 单档）（动作 `order.box`）
  - 关键参数：box_index=10|20（只有这一个业务参数）
  - ⚠ 只领 `getStatus=1` 的档；一档一条，失败即停。响应 msg 226 带回新的 orderCount / boxList

常见返回码（来自代码里的 `RESULT_NOTES`，改一处手册跟着变）：

| result | 人话 |
|---|---|
| 20007 | 仓库已满（这是收获/入库的错，订单一般不会遇到） |
| 20145 | 订单未到显示时间（这个槽位还没开放，删不了 —— 别反复试） |
| 30001 | 参数不对（order_id 抄错？） |
| 30002 | 订单不存在（可能已被领奖/删除，先 --refresh） |
| 30003 | 订单还没完成，先等几秒再领奖 |
| 30004 | 订单条件不满足（货不够 / 还在倒计时） |

## 谁来调度、多久一次

- 间隔：`600` 秒（条件满足时只守 `8` 秒防抖）
- 每日上限：不限（`0` = 一直跑）
- 互斥组：`produce`
- 判据（人话）：订单板上有能提交的单 / 待领奖的单 / 按规则该删的单

## 纪律 / 坑

自动一轮：取单 → 领奖 → 按规则删单 → 缺货排产 → **逐单提交（默认最多 3 单）** → 等 10 秒 → 再取一次领奖 → 顺带领每日奖励（够 10 / 20 单才发）。删单与提交都受 `store_policy` 约束。

## 自检

`python order_lover.py --selftest`（81 条：签名 / 判定 / 删单 / 一轮多单 / 每日奖励档位）
