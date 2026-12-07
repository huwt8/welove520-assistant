# 仓库（谷仓 / 货仓 · 补货 / 出售）

> 由 `playbook.py` 自动生成（手改会被覆盖）。判据只在 `store_policy:plan_fill` 一处实现。

- **入口 / 建筑**：仓库 `warehouses[]`：谷仓 category 1（作物 / 果树花丛）→ `barn` 页，货仓 category 2（工厂产物 / 养殖产物）→ `goods` 页（按工厂分组排序）
- **页面**：`barn`/`goods`（左侧导航） ｜ **通道**：`restock` / `sell`
- **状态落在**：SQLite `farm_warehouse_item`（现有量）+ `item_policy`（逐物品策略）

## 数据从哪来

- `msg_type=3` `warehouses` —— 每类仓库的 items[]（item_id / count）

## 状态怎么判

- **policy**：`min/max` = 逐物品上下限（0 = 不限）、`auto_produce` = 是否自动生产
- **sale**：`超上限` = 现有 > max_count 才卖

判据函数：`store_policy:plan_fill`（页面、通道探针、落盘同步都调它，不许各写一份）

## 怎么发包

**只读**（不花资源、可随时调）：

（无）

**写**（会改服务端状态，走「预演 → 确认 → 当场重算 ts/签名 → 受理才回写」）：

- `/v1/game/farm/market/sale` — 出售超上限的物品（动作 `warehouse.sell`）
  - 关键参数：item_id + count
- `/v1/game/farm/factory/produce` — 补货：能生产就生产（动作 `warehouse.restock`）
  - 关键参数：factory_id + item_id + times
- `/v1/game/farm/crops/plant` — 补货：缺作物就补种（动作 `warehouse.restock`）
  - 关键参数：field_id + item_id

## 谁来调度、多久一次

- 间隔：`120` 秒（条件满足时只守 `8` 秒防抖）
- 每日上限：`200` 轮（兜底）
- 互斥组：`produce`
- 判据（人话）：页面上显示待补货，且还有空闲厂位或空地（与「能生产就生产」同一份计划；不含饲料厂 —— 饲料归养殖页）
- 另有通道 `sell`（同一份数据、另一条流水线）

## 纪律 / 坑

补货与出售是**两条通道**（`restock` / `sell`），同属 `GROUP_PRODUCE` 的只有补货；补货不排饲料厂（饲料归养殖页，避免两边各排一锅）。**页面拆成两页（2026-10-26）**：谷仓 `barn` 按来源分组（农田作物 / 果树花丛），货仓 `goods` 按「哪座厂产的」分组排序（工厂按建筑 id 升序 → 养殖 → 无配方）；策略与补货按钮只在谷仓页一处（同一份策略管两个仓）。

## 自检

`python store_policy.py --selftest`（115 条）
