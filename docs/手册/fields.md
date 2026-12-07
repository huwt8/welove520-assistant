# 农田（种植 / 收获）

> 由 `playbook.py` 自动生成（手改会被覆盖）。判据只在 `lover_tick:scan_fields` 一处实现。

- **入口 / 建筑**：地块 `fields[]`（作物，`msg_type=2`）
- **页面**：`fields`（左侧导航） ｜ **通道**：`harvest`
- **状态落在**：SQLite `farm_field`（地块）+ `plant_log` / `harvest_log`（流水）

## 数据从哪来

- `msg_type=2` `fields` —— farm_base；每块地：item_id / plant_time / left_time / status

## 状态怎么判

- **left_time**：`<=0` = 成熟可收、`>0` = 还在长（按墙钟递减）
- **status**：`0` = 空地、`其它` = 已种 / 锁定（见页面行）

判据函数：`lover_tick:scan_fields`（页面、通道探针、落盘同步都调它，不许各写一份）

## 怎么发包

**只读**（不花资源、可随时调）：

- `/v1/game/farm/panorama` — 全景（地块状态）

**写**（会改服务端状态，走「预演 → 确认 → 当场重算 ts/签名 → 受理才回写」）：

- `/v1/game/farm/crops/harvest` — 收一块地（动作 `harvest.ripe`）
  - 关键参数：field_id
  - ⚠ 成熟即收，不设块数/轮次上限（用户 2026-10-20 明确要求）
- `/v1/game/farm/crops/plant` — 种一块地（动作 `plant.all`）
  - 关键参数：field_id + item_id

## 谁来调度、多久一次

- 间隔：`20` 秒（条件满足时只守 `8` 秒防抖）
- 每日上限：`300` 轮（兜底）
- 互斥组：`无`
- 判据（人话）：有地块的作物已经成熟（本地按种植时刻算，不看数据变没变）

## 纪律 / 坑

到期时刻本地按 `plant_time + 配置时长` 算，**不吃快照年龄**：快照旧了照样收；种植回写会把 `left_time` 写成「刚种满时长」，所以倒计时跟墙钟走。

## 自检

`python harvest_lover_crops.py --selftest` · `python plant_lover_crops.py --selftest`
