# 果园花圃

> 由 `playbook.py` 自动生成（手改会被覆盖）。判据只在 `farm_terrain:rows_of` 一处实现。

- **入口 / 建筑**：果树 `fruit_trees[]` / 花丛 `flower_bushes[]`（`msg_type=2`）
- **页面**：`orchard`（左侧导航） ｜ **通道**：无（手动按钮 / 取数时顺带同步）
- **状态落在**：SQLite `farm_terrain`（果树 / 花丛）

## 数据从哪来

- `msg_type=2` `fruit_trees` —— farm_base；果树：produce_start_time / left_time / 状态
- `msg_type=2` `flower_bushes` —— farm_base；花丛：同上，枯萎/枯竭另有字段

## 状态怎么判

- **collect_count**：`<3` = 已收 x/4 次（还在长）、`3` = 收满 3 次：rc=0 枯萎待复活 / rc=1 复活后重新长第 4 次、`>=4` = 收满 4 次 —— 只能砍
- **revive_count**：`0` = 没复活过（收满 3 次就是枯萎）、`>=1` = 复活过 1 次（上限抬到 4 次；再收满只能砍）

判据函数：`farm_terrain:rows_of`（页面、通道探针、落盘同步都调它，不许各写一份）

## 怎么发包

**只读**（不花资源、可随时调）：

（无）

**写**（会改服务端状态，走「预演 → 确认 → 当场重算 ts/签名 → 受理才回写」）：

- `/v1/game/farm/fruit/harvest` — 收获（果树）（动作 `farm.orchard.harvest`）
  - 关键参数：tree_id
- `/v1/game/farm/tree/revive` — 复活（果树）（动作 `farm.orchard.revive`）
  - 关键参数：tree_id（花金币）
- `/v1/game/farm/tree/requestRevive` — 请好友复活（果树）（动作 `farm.orchard.request`）
  - 关键参数：tree_id
- `/v1/game/farm/tree/clean` — 砍伐（**不可逆**）（动作 `farm.orchard.clean`）
  - 关键参数：tree_id
- `/v1/game/farm/flowerbush/revive` — 复活（花丛）（动作 `farm.orchard.revive`）
  - 关键参数：bush_id

## 谁来调度、多久一次

- 无通道：只在手动点按钮、或「⟳ 获取最新数据」时顺带同步判据。

## 纪律 / 坑

果树**总共可收 4 次**（2026-10-30 文档抓包）：收满 3 次枯萎（此时 `revive_count` **仍是 0**），复活成功那一下才变 1、上限抬到 4 次，第 4 次收满就只能砍。`revive_count` 是「复活过几次」，**不是**枯萎标记 —— 这条读过反，改回来过。页面一棵一行（状态 ｜ 剩余 ｜ 已收次数 ｜ 操作都在同一行），卡片墙已删。这一行**没有自动通道**（砍伐不可逆，不自动化）；收获可一键，复活/砍伐逐棵点。花丛只产花蜜、没有「收获」—— 收蜜在**蜂箱**（见「蜂箱」那一页）。

## 自检

`python farm_terrain.py --selftest`
