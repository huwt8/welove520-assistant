# 工厂

> 由 `playbook.py` 自动生成（手改会被覆盖）。判据只在 `factory_lover:is_ready_product` 一处实现。

- **入口 / 建筑**：工厂 `factories[]`（**不含饲料厂 105001**，那边归养殖页）
- **页面**：`factories`（左侧导航） ｜ **通道**：`factory`
- **状态落在**：SQLite `farm_factory` + `farm_factory_product`（队列）

## 数据从哪来

- `msg_type=2` `factories` —— farm_base；每座厂：id / item_id / capacity / products[]

## 状态怎么判

- **product.left_time**：`<=0` = 完工待收、`>0` = 在产（剩余时长）

判据函数：`factory_lover:is_ready_product`（页面、通道探针、落盘同步都调它，不许各写一份）

## 怎么发包

**只读**（不花资源、可随时调）：

- `/v1/game/farm/panorama` — 全景（工厂队列）

**写**（会改服务端状态，走「预演 → 确认 → 当场重算 ts/签名 → 受理才回写」）：

- `/v1/game/farm/factory/harvest` — 收一座厂的完工产品（动作 `factory.harvest`）
  - 关键参数：factory_id（同厂多个 product 合并一条）
- `/v1/game/farm/factory/produce` — 排产（动作 `factory.produce`）
  - 关键参数：factory_id + item_id + times
- `/v1/game/farm/factory/producecancel` — 取消这锅（动作 `factory.cancel`）
  - 关键参数：factory_id + product_id

## 谁来调度、多久一次

- 间隔：`90` 秒（条件满足时只守 `8` 秒防抖）
- 每日上限：`400` 轮（兜底）
- 互斥组：`无`
- 判据（人话）：有工厂的锅已经完工（本地按开工时刻算，不看数据变没变）

## 纪律 / 坑

「待收」只认 `is_ready_product`：`left_time` **缺失 ≠ 完工**（曾把刚排上的锅画成待收）。饲料厂（105001）不在这里，见「养殖」。

## 自检

`python factory_lover.py --selftest`（52 条）
