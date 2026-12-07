# 市场

> 由 `playbook.py` 自动生成（手改会被覆盖）。判据只在 `farm_market:shape_item` 一处实现。

- **入口 / 建筑**：农场市场（5 格货架，`msg_type=920`）
- **页面**：`market`（左侧导航） ｜ **通道**：`market`
- **状态落在**：`checkin_state.json` 的 `farm_market` 段
- **名单 / 策略**：`data/accounts/<号>/market_watch.json`（物品名单 + 金币下限）

## 数据从哪来

- `msg_type=920` `market` —— 货架：item_id / count / coin / soldOut
- `msg_type=2` `gold_coin` —— farm_base；金币余额（低于下限一格都不买）

## 状态怎么判

- **soldOut**：`0` = 在售、`1` = 已售空

判据函数：`farm_market:shape_item`（页面、通道探针、落盘同步都调它，不许各写一份）

## 怎么发包

**只读**（不花资源、可随时调）：

- `/v1/game/farm/market/query` — 查货架 + 下次刷新时刻
  - ⚠ 刷新点由服务端给，不猜周期

**写**（会改服务端状态，走「预演 → 确认 → 当场重算 ts/签名 → 受理才回写」）：

- `/v1/game/farm/market/buy` — 买一格（动作 `farm.market`）
  - 关键参数：id = **槽位号**（不是 item_id）+ coin = 那一格总价
  - ⚠ 金币低于下限时一格都不买

## 谁来调度、多久一次

- 间隔：`3600` 秒（条件满足时只守 `8` 秒防抖）
- 每日上限：`24` 轮（兜底）
- 互斥组：`无`
- 判据（人话）：到了服务端给的 next_refresh_time（不是固定间隔；刷新点由 market/query 返回，一次刷新只买一轮）

## 纪律 / 坑

**纯时间驱动**，但节奏是服务端的 `next_refresh_time`（实测 23:00 整）；买完再查这个值不变。

## 自检

`python farm_market.py --selftest`
