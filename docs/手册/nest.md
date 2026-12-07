# 鸟巢

> 由 `playbook.py` 自动生成（手改会被覆盖）。判据只在 `farm_nest:shape_nest` 一处实现。

- **入口 / 建筑**：鸟巢（`gardennest`，`msg_type=466`）
- **页面**：`nest`（左侧导航） ｜ **通道**：`nest`
- **状态落在**：`checkin_state.json` 的 `farm_nest` 段
- **名单 / 策略**：无（鸟巢不收名单控制）

## 数据从哪来

- `msg_type=466` `nestList` —— 每个巢的 status / currCount
- `msg_type=102` `warehouses` —— warehouse_change；收获回执的 items_inc

## 状态怎么判

- **status**：`0` = 飞行中、`1` = 已满（可收）、`2` = 空巢

判据函数：`farm_nest:shape_nest`（页面、通道探针、落盘同步都调它，不许各写一份）

## 怎么发包

**只读**（不花资源、可随时调）：

- `/v1/game/farm/gardennest/nestlist` — 查巢（一轮 1 条）

**写**（会改服务端状态，走「预演 → 确认 → 当场重算 ts/签名 → 受理才回写」）：

- `/v1/game/farm/gardennest/collect` — 收一个巢（动作 `farm.nest`）
  - 关键参数：item_id（巢的 item_id，不是槽位号）
  - ⚠ `currCount>0` 才值得发；有几件收几件，不等攒满

## 谁来调度、多久一次

- 间隔：`1800` 秒（条件满足时只守 `8` 秒防抖）
- 每日上限：`50` 轮（兜底）
- 互斥组：`无`
- 判据（人话）：距上次刷新满 30 分钟（时间驱动：不看数据指纹，否则一轮写一次状态文件就会自己触发自己）

## 纪律 / 坑

这一条是**纯时间驱动**（30 分钟一轮）：存量只存在于服务端，本地那份 nestList 判不出「现在有几件」，条件驱动没有意义。

## 自检

`python farm_nest.py --selftest`
