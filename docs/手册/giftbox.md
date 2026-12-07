# 农场宝箱

> 由 `playbook.py` 自动生成（手改会被覆盖）。判据只在 `farm_giftbox:digest` 一处实现。

- **入口 / 建筑**：宝箱（`msg_type=2.gift_box`）
- **页面**：`checkin`（左侧导航） ｜ **通道**：无（手动按钮 / 取数时顺带同步）
- **状态落在**：`checkin_state.json` 的 `farm_giftbox` 段（box / opened / opens）

## 数据从哪来

- `msg_type=2` `gift_box` —— farm_base；box_id / cost / free / level
- `msg_type=101` `random_box` —— 开箱结果（exp）

## 状态怎么判

- **box.free**：`0` = 要花彩虹币、`1` = 免费箱（才自动开）

判据函数：`farm_giftbox:digest`（页面、通道探针、落盘同步都调它，不许各写一份）

## 怎么发包

**只读**（不花资源、可随时调）：

（无）

**写**（会改服务端状态，走「预演 → 确认 → 当场重算 ts/签名 → 受理才回写」）：

- `/v1/game/farm/giftbox/open` — 开箱（动作 `farm.giftbox`）
  - 关键参数：box_id + rainbow_coin=0
  - ⚠ **只开 free=1 的箱子**；要花彩虹币的一律不碰
- `/v1/game/farm/giftbox/del` — 放弃（只手动）（动作 `farm.giftbox`）
  - 关键参数：box_id

## 谁来调度、多久一次

- 无通道：只在手动点按钮、或「⟳ 获取最新数据」时顺带同步判据。

## 纪律 / 坑

取数时会 `sync_snapshot` 把判据对齐（以前只有开箱才写，页面会停在上次的价格）。

## 自检

`python farm_giftbox.py --selftest`
