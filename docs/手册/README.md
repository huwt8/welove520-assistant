# 玩法手册（索引）

> 由 `python playbook.py --docs` 从 `playbook.py` 生成。
> 查「现在是怎么做的」看这里；查「哪天为什么这么改」看 [`docs/接口与签名.md`](../接口与签名.md)。
> 查「这个 id 是什么 / 这个取值什么意思 / 请求头长什么样」看 [`docs/资料库/`](../资料库/README.md)（`python library.py`）。

## 日常

| 玩法 | 数据段 | 读 / 写 | 通道 | 页面 | 判据 |
|---|---|---|---|---|---|
| [每日想你（打卡）](checkin.md) | （非全景） | 1 / 2 | `checkin` | `checkin` | `analyze` |
| [农场签到](signin.md) | 119 | 0 / 1 | `—` | `checkin` | `digest` |
| [农场宝箱](giftbox.md) | 2、101 | 0 / 2 | `—` | `checkin` | `digest` |
| [农场广告奖励](ad.md) | 172、142 | 0 / 2 | `—` | `checkin` | `digest` |

## 农场

| 玩法 | 数据段 | 读 / 写 | 通道 | 页面 | 判据 |
|---|---|---|---|---|---|
| [农田（种植 / 收获）](fields.md) | 2 | 1 / 2 | `harvest` | `fields` | `scan_fields` |
| [果园花圃](orchard.md) | 2、2 | 0 / 5 | `—` | `orchard` | `rows_of` |
| [蜂箱](hive.md) | 2、2 | 1 / 1 | `hive` | `orchard` | `hive_ready` |
| [鱼饵垂钓](fishery.md) | 104、2、3 | 1 / 3 | `fishery` | `fishery` | `plan_round` |
| [工厂](factories.md) | 2 | 1 / 3 | `factory` | `factories` | `is_ready_product` |
| [养殖（动物 / 饲料厂）](yards.md) | 2、2、3 | 0 / 3 | `feed` | `yards` | `pick_animals` |
| [仓库（谷仓 / 货仓 · 补货 / 出售）](warehouses.md) | 3 | 0 / 3 | `restock/sell` | `barn` | `plan_fill` |

## 经营

| 玩法 | 数据段 | 读 / 写 | 通道 | 页面 | 判据 |
|---|---|---|---|---|---|
| [火车](train.md) | 127、3 | 1 / 2 | `train` | `train` | `segment_from_document` |
| [订单](orders.md) | 15、226、102 | 1 / 4 | `orders` | `orders` | `check_order` |
| [鸟巢](nest.md) | 466、102 | 1 / 1 | `nest` | `nest` | `shape_nest` |
| [市场](market.md) | 920、2 | 1 / 1 | `market` | `market` | `shape_item` |
| [熊猫侦探社](panda.md) | 29、32、31 | 2 / 4 | `panda` | `panda` | `segment_from_document` |
| [神秘商店](secretshop.md) | （非全景） | 1 / 1 | `secretshop` | `secretshop` | `plan` |
| [小动物](npc.md) | 16、3 | 1 / 2 | `npc` | `npc` | `segment_from_document` |

## 其他

| 玩法 | 数据段 | 读 / 写 | 通道 | 页面 | 判据 |
|---|---|---|---|---|---|
| [厨房 · 餐厅](kitchen.md) | 472、477 | 0 / 0 | `—` | `kitchen` | 只读 |
| [建筑](buildings.md) | 2、2、2 | 0 / 0 | `—` | `` | 只读 |
| [物品谱系](items.md) | （非全景） | 0 / 0 | `—` | `` | 只读 |
| [障碍物 · 地形](obstacles.md) | 2 | 0 / 0 | `—` | `` | 只读 |
| [任务 · 活动 · 礼包](tasks.md) | 83 | 0 / 0 | `—` | `` | 只读 |


## 三个消费者

- **手册**：本目录（每玩法一页，含判据字段、接口、错误码、频率纪律）
- **自检**：`python playbook.py --selftest` —— 通道/动作/判据/路径一致性
- **人**：新增玩法先在 `playbook.py` 写一条，再补模块
