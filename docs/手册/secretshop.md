# 神秘商店

> 由 `playbook.py` 自动生成（手改会被覆盖）。判据只在 `farm_secretshop:plan` 一处实现。

- **入口 / 建筑**：神秘商店（`secretshop` 直连接口，**每天 20:00 刷新**）
- **页面**：`secretshop`（左侧导航） ｜ **通道**：`secretshop`
- **状态落在**：`checkin_state.json` 的 `farm_secretshop` 段（offers / next_refresh_ms / buys）
- **名单 / 策略**：`data/accounts/<号>/secretshop_watch.json`（自动兑换名单 + 扭蛋券开关 + 两张保底）

## 数据从哪来

- `msg_type=0` `coupon_shop` —— 彩券商店：每件商品的 cost / item_id / buy_count_left
- `msg_type=0` `crystal_shop` —— 水晶商店：同上

## 状态怎么判

- **buy_count_left**：`-1` = 不限次（扭蛋券）、`0` = 已兑完、`1` = 还剩 1 次
- **gacha**：`0` = 扭蛋券不自动兑换、`1` = 扭蛋券按开关 + 保底自动兑换

判据函数：`farm_secretshop:plan`（页面、通道探针、落盘同步都调它，不许各写一份）

## 怎么发包

**只读**（不花资源、可随时调）：

- `/v1/game/farm/secretshop` — 拉两个商店的当前商品（只读）

**写**（会改服务端状态，走「预演 → 确认 → 当场重算 ts/签名 → 受理才回写」）：

- `/v1/game/farm/secretshop/buy` — 兑换一件（动作 `farm.secretshop.buy`）
  - 关键参数：type=商店号(1 彩券 / 2 水晶) & item_id & rainbow_coin=0

## 谁来调度、多久一次

- 间隔：`3600` 秒（条件满足时只守 `8` 秒防抖）
- 每日上限：`6` 轮（兜底）
- 互斥组：`无`
- 判据（人话）：过了每天的 20:00 刷新点、且今天还没查过（时间驱动：商品只在服务端刷新，本地判不出；一轮写一次状态文件，条件驱动会自己触发自己）

## 纪律 / 坑

货币 10 种：彩券 910001~910005、水晶 911001~911005；扭蛋券 200005 两个商店都有、**不限次**，所以「自动兑换」会重复换到不够钱 / 触保底 / 到单轮上限。`rainbow_coin` 恒 0（绝不用彩虹币补差价）。刷新点听服务端的 `next_refresh_time`，没带就按每天 20:00 算。

## 自检

`python farm_secretshop.py --selftest`（36 条）
