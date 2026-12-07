# 小动物

> 由 `playbook.py` 自动生成（手改会被覆盖）。判据只在 `farm_npc_order:segment_from_document` 一处实现。

- **入口 / 建筑**：小动物找物品（订单池 `msg_type=16`）
- **页面**：`npc`（左侧导航） ｜ **通道**：`npc`
- **状态落在**：`checkin_state.json` 的 `farm_npc` 段
- **名单 / 策略**：`data/accounts/<号>/npc_order_watch.json`（名单 + mode=all/any）

## 数据从哪来

- `msg_type=16` `orders` —— order_pool；订单池：slot / items / appear_left_time
- `msg_type=3` `warehouses` —— 同一份全景的库存（够不够交）

## 状态怎么判

- **status**：`1` = 挂着（可交付）、`其它` = 不碰
- **appear_left_time**：`>0` = 小动物还没到场（交不了）、`<=0` = 已到场

判据函数：`farm_npc_order:segment_from_document`（页面、通道探针、落盘同步都调它，不许各写一份）

## 怎么发包

**只读**（不花资源、可随时调）：

- `/v1/game/farm/panorama` — 全景（订单池就在里面，一轮 1 条）

**写**（会改服务端状态，走「预演 → 确认 → 当场重算 ts/签名 → 受理才回写」）：

- `/v1/game/farm/npc/order/complete` — 按名单完成（动作 `farm.npc`）
  - 关键参数：order_id + rainbow_coin=0
- `/v1/game/farm/npc/order/refuse` — 取消（名单外）（动作 `farm.npc`）
  - 关键参数：order_id

常见返回码（来自代码里的 `RESULT_NOTES`，改一处手册跟着变）：

| result | 人话 |
|---|---|
| 160 | 签名不对（endpoint 传错时会出现） |
| 170 | token 失效 |
| 1201 | 农场侧未初始化 |
| 20095 | 小动物还没到场（appear_left_time > 0，等它来了再操作） |
| 20145 | 订单未到显示时间（这个槽位还没开放，别反复试） |
| 30001 | 参数不对（order_id 抄错？） |
| 30002 | 订单不存在（可能已被完成 / 取消，先重拉一次） |
| 30004 | 订单条件不满足（货不够 / 还在倒计时） |

## 谁来调度、多久一次

- 间隔：`600` 秒（条件满足时只守 `8` 秒防抖）
- 每日上限：`72` 轮（兜底）
- 互斥组：`无`
- 判据（人话）：每 10 分钟扫一轮（时间驱动：订单到场由服务端按绝对时刻推，本地判不出；一轮写一次状态文件，条件驱动会自己触发自己）

## 纪律 / 坑

`rainbow_coin` 恒 0；缺货的单只跳过、不取消（等收获补上）；完成/取消后服务端立刻补一单到同槽位，新单留到下一轮。

## 自检

`python farm_npc_order.py --selftest`（72 条）
