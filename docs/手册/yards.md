# 养殖（动物 / 饲料厂）

> 由 `playbook.py` 自动生成（手改会被覆盖）。判据只在 `feed_lover_animals:pick_animals` 一处实现。

- **入口 / 建筑**：兽栏 `yards[]` + 动物 + **饲料厂 105001**（两座一起产）
- **页面**：`yards`（左侧导航） ｜ **通道**：`feed`
- **状态落在**：SQLite `farm_yard` + `farm_yard_animal`；饲料在 `farm_factory*`

## 数据从哪来

- `msg_type=2` `yards` —— farm_base；每栏的动物状态
- `msg_type=2` `factories` —— farm_base；饲料厂的槽位与在产（105001）
- `msg_type=3` `warehouses` —— 饲料库存（喂之前看够不够）

## 状态怎么判

- **animal**：`idle` = 空闲可喂、`producing` = 在产（有产物待收）
- **feed**：`1` = 一份饲料喂一只、`3` = 一锅产 3 份

判据函数：`feed_lover_animals:pick_animals`（页面、通道探针、落盘同步都调它，不许各写一份）

## 怎么发包

**只读**（不花资源、可随时调）：

（无）

**写**（会改服务端状态，走「预演 → 确认 → 当场重算 ts/签名 → 受理才回写」）：

- `/v1/game/farm/animals/feed` — 喂一座栏（动作 `animal.feed`）
  - 关键参数：yard_id + animal_ids[]
- `/v1/game/farm/animals/harvest` — 收一座栏的产物（动作 `animal.harvest`）
  - 关键参数：yard_id + animal_ids[]
- `/v1/game/farm/factory/produce` — 饲料缺了排产（两座厂分摊）（动作 `animal.auto`）
  - 关键参数：factory_id + item_id + times
  - ⚠ 缺口按各厂空位分摊，**原料跨厂累计扣**（谷仓是全号共享的）

## 谁来调度、多久一次

- 间隔：`90` 秒（条件满足时只守 `8` 秒防抖）
- 每日上限：`300` 轮（兜底）
- 互斥组：`produce`
- 判据（人话）：有动物空闲可喂 / 有产物待收（空闲就直接喂；饲料不够才排产，一锅 3 份）

## 纪律 / 坑

三量口径：能喂几只 = 现有 + 本轮会收；还要不要排产 = 缺 − (现有+待收+**在产**)，所以不会每轮重复排产。收产物会按仓库上限截断。

## 自检

`python feed_lover_animals.py --selftest`（110 条）
