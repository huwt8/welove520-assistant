# 火车

> 由 `playbook.py` 自动生成（手改会被覆盖）。判据只在 `farm_train:segment_from_document` 一处实现。

- **入口 / 建筑**：火车 700201~（`train_list[].train_item_id`）
- **页面**：`train`（左侧导航） ｜ **通道**：`train`
- **状态落在**：`checkin_state.json` 的 `farm_train` 段（trains / stock / demand / checked_at）
- **名单 / 策略**：`data/accounts/<号>/train_watch.json`（空名单 = 不限种类）

## 数据从哪来

- `msg_type=127` `train_list` —— train；整份火车状态 + 每节车厢的 box_list
- `msg_type=3` `warehouses` —— 同一份全景里的仓库 = 装箱用的「仓库」列

## 状态怎么判

- **train_status**：`0` = 未装满、`1` = 已发车、`2` = 等待取货
- **box_status**：`0` = 未装箱、`1` = 已装箱、`2` = 可领奖

判据函数：`farm_train:segment_from_document`（页面、通道探针、落盘同步都调它，不许各写一份）

## 怎么发包

**只读**（不花资源、可随时调）：

- `/v1/game/farm/panorama` — 全景（只读，一轮 1 条）

**写**（会改服务端状态，走「预演 → 确认 → 当场重算 ts/签名 → 受理才回写」）：

- `/v1/game/farm/train/collect` — 领奖（一列一条）（动作 `farm.train`）
  - 关键参数：train_item_id + slots=700201:2,700201:3
  - ⚠ slots 是 `<列车>:<车厢>` 逗号拼接；回执 127 带**领完后的新需求**，必须合回落盘状态，否则页面会滞后到下一轮
- `/v1/game/farm/train/containerize` — 装箱（一节一条）（动作 `farm.train`）
  - 关键参数：containerized_farm_id + slot + rainbow_coin=0 + train_item_id
  - ⚠ `rainbow_coin` 恒 0：缺货在本地拦下，绝不花彩虹币补齐

常见返回码（来自代码里的 `RESULT_NOTES`，改一处手册跟着变）：

| result | 人话 |
|---|---|
| 160 | 签名不对（endpoint 传错时会出现） |
| 170 | token 失效 |
| 1201 | 农场侧未初始化 |
| 20121 | 物品不足（这一节车厢要的货不够，先攒货 / 排产） |
| 30001 | 参数不对（slot / train_item_id 抄错？） |
| 30004 | 条件不满足（车厢状态变了？先重拉一次全景） |

## 谁来调度、多久一次

- 间隔：`600` 秒（条件满足时只守 `8` 秒防抖）
- 每日上限：`72` 轮（兜底）
- 互斥组：`produce`
- 判据（人话）：有可领奖的车厢 / 货够可装的车厢（条件满足立刻跑）；都没有就每 10 分钟兜底看一眼（发车、返程、换需求由服务端推）

## 纪律 / 坑

判据只有一份：页面、通道探针、落盘同步都调 `segment_from_document()`；`checked_at` 是「自动通道上一轮」的时刻，同步新快照时**不能改它**。

## 自检

`python farm_train.py --selftest`（94 条：签名回归 / 解析 / 排产 / 同步）
