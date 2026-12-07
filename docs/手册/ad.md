# 农场广告奖励

> 由 `playbook.py` 自动生成（手改会被覆盖）。判据只在 `farm_ad_reward:digest` 一处实现。

- **入口 / 建筑**：广告视频（`msg_type=172.ad_leftcounts`）
- **页面**：`checkin`（左侧导航） ｜ **通道**：无（手动按钮 / 取数时顺带同步）
- **状态落在**：`checkin_state.json` 的 `farm_ad` 段（lefts_now / claimed）

## 数据从哪来

- `msg_type=172` `ad_leftcounts` —— ad_limits；各类广告剩余次数
- `msg_type=142` `ad_reward` —— 随机奖励结果（items / left_count）

## 状态怎么判

- **lefts**：`>0` = 还有次数可领、`0` = 今天领完了

判据函数：`farm_ad_reward:digest`（页面、通道探针、落盘同步都调它，不许各写一份）

## 怎么发包

**只读**（不花资源、可随时调）：

（无）

**写**（会改服务端状态，走「预演 → 确认 → 当场重算 ts/签名 → 受理才回写」）：

- `/v1/game/farm/ad-video/view` — 领一次广告奖励（动作 `farm.ad`）
  - 关键参数：type（奖励类型）
- `/v1/game/farm/ad-video/obtain/accEnergy` — 领体力（动作 `farm.ad`）
  - 关键参数：无业务参数

## 谁来调度、多久一次

- 无通道：只在手动点按钮、或「⟳ 获取最新数据」时顺带同步判据。

## 纪律 / 坑

「总览」与「每日想你」两处都读 `lefts_now`，**同一个口径**（`lefts_of`）；`claimed` 是这一轮领了几次，不参与显示。

## 自检

`python farm_ad_reward.py --selftest`
