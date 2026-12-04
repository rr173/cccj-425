# 教室积水沙盘服务（保险练习）

整数高程网格 + 整数水位的淹水沙盘，配套保单、理赔、分片出款与重启对账。
仅依赖 Python 3 标准库，持久化用两个独立的 SQLite 文件（沙盘服务库 + 出款台库）。

## 领域模型与关键语义

### 淹水（`flood_sandbox/geometry.py`）

- 地图外边界是开放海水；边界格满足 `高程 < 水位`（严格小于）即进水。
- 水沿四邻 BFS 扩散，只进入同样低于水位的格。
- 登记的堤门若处于**关闭**状态，则封住对应边，水不能穿过；门两侧可各自连通各自的海。
- 内陆低地若不与外边界连通，即使低于水位也不淹（没有“盆地上天降雨”模型）。

### 地图版本与堤门（`service.FloodService`）

- 工作图可反复增量修改；`edit_map` 接收一份改图，同一目标的多个操作**按最后一个生效**，
  整份改图要么全部成功、要么全部不落库。
- 堤门必须先 `register_gate` 登记，才能在改图里开闭。
- `freeze_version` 把当时的高程与全部关闭边整体快照成不可变版本；
  冻结后工作图仍可改，但已有版本永不变更，因此保单不会读到两版混合的地图。
- 已存在冻结版后禁止整体重置工作图（防止参照被破坏）。

### 保单与理赔凭据

- 保单绑定一个冻结**参照版**、一个关注水位和一组关注格（带各自保额）；不同保单可相交。
- 理赔凭据 = 参照版 + 一次水位 + 申报被淹格。服务在参照版上独立计算淹水集合：
  - 申报的每一格都必须属于关注格、且在该版本该水位下**确实被淹**（虚报干地 → 400 拒绝）；
  - 允许只报被淹关注格的一个子集（分片申请），未申报的格留给后续理赔。
- 理赔永远按它自己的参照版计算，工作图后续变化对它无影响。

### 计费去重与分片出款

- 去重键：`(保单, 水位, 格)`，即“同一保单一次涨水的同一关注格”。
- 每个去重键同一时刻只有一个持有者（`leases` 表，状态 held → paid）：
  - 无租约 → 本申请持有并立即派发；
  - 已 paid → 本申请该格记 `paid_elsewhere`，**绝不重复计费**；
  - 有 held（旧申请在途）→ 本申请该格 `waiting`，按 `claim_cells.id` FIFO 排队。
- 每个可付格生成一个全局单调、可比对的独立操作号 `OP-n`，一片付款一个号。
- 等待台端结果期间，与在途申请**无交集**的理赔格可并行出款；有交集时非相交部分先付、
  相交部分等待。旧申请成功 → 等待格转 `paid_elsewhere`；旧申请被明确拒绝（未执行）
  → 租约释放，FIFO 队首获得计费权并派发，才可就该格发票。
- 已实付金额原样可查（理赔视图 `paid_amount`、保单台账 `policy_ledger`），不可撤回。
- 未实付的申请可撤回（在途格须等台端结果）或更正（在途/已付格必须保留）。

### 出款台与重启对账（`platform.PayoutPlatform` + `service.reconcile`）

- 出款台是独立 SQLite 组件，按操作号**幂等**：同号重提永远返回同一条记录，不重复出款。
- 服务端“先落库操作号、再调用台端”；任何故障后重启都能凭操作号找回同一笔指令。
- `reconcile`（服务启动时自动执行）：
  - 台端查得到的在途号 → 同步终态；
  - 台端查无此号（宕机发生在台端落账前）→ 用**原操作号原金额补送**；
  - 台端不可达 → 报告 `platform_down` 并安全跳过，下次再对账。
- 内置故障注入 `down`（请求不达）/ `lost`（台端已受理但响应丢失）用于演练。

## 运行

```bash
python3 -m flood_sandbox.api --db sandbox.db --platform-db platform.db --port 8000
# 加 --manual 使出款台停在 inflight，由管理端手动裁决，便于演练等待语义
```

老师疏散演练的可复跑交互式示例（自动建图/冻结/开立/规划/执行/重放/修订重规划）：

```bash
python3 examples/drill_walkthrough.py --port 8000
```

课堂堤门交接演示需要两个进程（独立模拟控制台 + 带 `--console-url` 的沙盘服务），
一键剧本（自动起控制台子进程、注入三类故障、中途重启控制台）：

```bash
python3 examples/handoff_walkthrough.py --sandbox-port 8020 --console-port 8021
# 或分终端手动启动：
python3 -m flood_sandbox.console --db gate_console.db --port 8010
python3 -m flood_sandbox.api --db sandbox.db --platform-db platform.db --port 8000 \
  --console-url http://127.0.0.1:8010
```

## HTTP API 摘要

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/admin/map/init` | 初始化/重置工作图（HTTP 下高程键用 `"x,y"`） |
| POST | `/admin/map/edit` | 一份改图批量修改，最后操作胜出 |
| POST | `/admin/gates` | 登记堤门 |
| POST | `/admin/versions` | 冻结新版本 |
| GET | `/admin/versions[/{v}]` | 版本列表/详情 |
| GET | `/map` | 工作图现状 |
| POST | `/map/flood` | 工作图淹水模拟 |
| POST | `/policies` | 登记保单 |
| GET | `/policies[/{id}]` | 保单列表/详情 |
| GET | `/policies/{id}/ledger` | 保单台账（已发金额、逐格租约归属） |
| POST | `/claims` | 提交理赔 |
| GET | `/claims[?policy_id=]` | 理赔列表 |
| GET | `/claims/{id}` | 理赔详情（逐格状态、操作号、已发金额） |
| POST | `/claims/{id}/withdraw` | 撤回（可带 `cells` 部分撤回） |
| POST | `/claims/{id}/correct` | 更正申报被淹格 |
| GET | `/operations[?claim_id=]` | 分片付款操作列表 |
| GET | `/operations/{op}` | 单个操作 |
| POST | `/admin/reconcile` | 立即对账 |
| POST | `/admin/platform/settle` | 手动裁决台端指令（success/failed） |
| POST | `/admin/platform/fault` | 故障注入（`down`/`lost`/`null`） |
| GET | `/admin/platform/inflight` | 台端在途指令 |
| POST | `/drills` | 开立疏散演练（冻结版 + 道路 + 队伍 + 避难点 + 可操作门 + 逐拍水位/检修） |
| GET | `/drills` | 演练列表（下一待执行拍、状态） |
| GET | `/drills/{id}` | 演练详情（门态、队伍位置/入所、名额、拍条件、活动方案） |
| POST | `/drills/{id}/revise` | 修订未执行拍的水位/检修（立即停用原方案剩余指令） |
| GET | `/drills/{id}/revisions` | 修订记录 |
| POST | `/drills/{id}/plans` | 从当前状态求解最优逐拍方案（`PLN-n`，无解返回 `feasible:false`） |
| GET | `/drills/{id}/plans` | 该演练的全部方案（含被取代/无解记录） |
| GET | `/plans/{pid}` | 方案详情（逐拍门态、移动、入所指令 + 淹水预览） |
| POST | `/drills/{id}/execute` | 按 `{plan_id, beat}` 执行一拍；同方案同拍重送返回原结果 |
| GET | `/drills/{id}/executions` | 已执行记录（按拍号，每条是当拍完整生效结果） |
| POST | `/storage-experiments` | 开立蓄排实验（冻结版 + 选格/阀 + 量杯 + 最高水面 + 初始示踪水） |
| GET | `/storage-experiments` | 蓄排实验列表 |
| GET | `/storage-experiments/{sid}` | 实验当前状态（阀态、逐格水量、各杯水量及来源） |
| GET | `/storage-experiments/{sid}/steps` | 历史步摘要（步号、阀变动、泵送） |
| GET | `/storage-experiments/{sid}/steps/{n}` | 第 n 步状态（`0` 为初始状态） |
| POST | `/storage-experiments/{sid}/steps` | 执行一步 `{step, valve_changes, pumps}` |
| POST | `/storage-experiments/{sid}/branch` | 从已完成步（或初始）开新实验，试另一种做法 |
| POST | `/handoff-demos` | 选冻结图开立课堂堤门交接演示（恰好四道四邻堤门，初态取自冻结图） |
| GET | `/handoff-demos` | 交接演示列表 |
| GET | `/handoff-demos/{did}` | 演示详情：每道门接管情况 + 每条指令受理/实际结果 + 控制台缓存门态 |
| POST | `/handoff-demos/{did}/handovers` | 老师指定某道门由某组接管（带请求编号，待确认/已确认） |
| GET | `/handoff-demos/{did}/handovers[/{rid}]` | 接管记录列表 / 单条（原样可查） |
| POST | `/handoff-demos/{did}/commands` | 学生以某次接管身份提交开关指令（带请求编号） |
| GET | `/handoff-demos/{did}/commands[/{rid}]` | 指令列表（可 `?gate=`）/ 单条受理与实际结果 |
| POST | `/handoff-demos/{did}/sync` | 与模拟控制台对账：续推待确认交接/指令、拉实际门态与结果 |
| POST | `/handoff/reconcile` | 对全部交接演示立即对账（服务启动时也自动执行） |
| POST | `/handoff-demos/{did}/flood` | 按**控制台实际门态** + 冻结图其余边计算指定水位淹水格 |
| GET | `/handoff-demos/{did}/timeline` | 接管/送达/动作先后时间线（含控制台全局事件序号） |

> 交接演示还需要一个**独立运行的模拟控制台**进程（`python3 -m flood_sandbox.console`，
> 自带 SQLite 与故障/管线控制接口），沙盘服务启动时用 `--console-url` 指向它。
> 详见下文“堤门交接演示”一节。

## 疏散演练调度（涨水疏散逐拍方案）

在既有沙盘服务上增加了一层“演练调度”：老师选定一张**冻结图**开立演练，
登记演练道路、每队起点/人数、避难点/容量、本场可操作堤门边，以及从第 0 拍起
每拍的整数水位和检修门；服务求解出字典序最优的逐拍方案，老师按方案编号和拍号
逐拍执行，门态、移动、入所同一拍一起生效。演练门态只保存在本场独立表中，
**不修改工作图与冻结版本**。代码在 `flood_sandbox/drill.py`（纯求解器）与
`FloodService` 的演练方法中；可运行的完整示例见 `examples/drill_walkthrough.py`。

### 领域规则（与题设一一对应）

- 规模上限：网格 ≤ 12×12、拍数 ≤ 12、可操作门 ≤ 4、队伍 ≤ 6（超限 400）。
- 边的写法二选一：规范字符串 `"x1,y1|x2,y2"`，或端点数组 `[[x1,y1],[x2,y2]]`；
  所有道路/门/检修边都必须是四邻格且在图内。
- 可操作门的**初始开闭取自冻结图快照**（在 `versions.gates_json` 关闭边集合中即关）；
  冻结图里关闭但**不属本场可操作**的边整场保持封住，其余边保持冻结原样。
- 每拍至多切换一道“可操作且当拍不在检修名单”的门；检修门保留拍前状态。
  拍内顺序：先切门 → 用变更后的门态 + 本拍水位调 `compute_flooded` 算全图淹水
  → 队伍行动/入所。
- 未入所队伍每拍**整队**等待或沿**一条登记道路**移动；出发格与到达格本拍都必须
  干燥（等待时就是当前格）。
- 同一条道路（不分方向）每拍最多通过一队；格上允许任意多队叠放。
- 队伍移动后位于避难点即可当拍整队入所（在避难格原地等待也可入所）；入所按人数
  占用名额至演练结束并退出网格行动；累计人数超过容量则无解。
- 优化目标（字典序）：**① 所有队伍最后入所的拍号最早；② 切门次数最少；
  同分任取**（求解器给确定性的首个最优解）。拍号从 0 开始；方案覆盖全部给定拍，
  最后入所之后的拍是“不切门、无移动”的尾拍，便于老师把整个涨水过程逐拍走完。
- 无可行方案时 `POST /drills/{id}/plans` 返回 HTTP 200 且
  `{"feasible": false, "status": "infeasible", "reason": "..."}`，原因具体到
  容量/道路连通/拍数/水淹/检修约束。

### 求解器为什么可复跑且够快

门态只有 `2^G ≤ 16` 种。对一条确定的门序列，每拍淹水集合确定；队伍间唯一耦合
是道路容量，因此固定门序列后的路由被建模为**时间展开网络上的整数最大流**
（等待弧容量无穷表示格可叠队；每条道路每拍用容量 1 的共享门控装置强制双向合计
至多一队；每队一条容量 1 源弧，避难各边界时刻到汇点表示入所），最大流等于队数
即可行并做流分解还原逐拍动作。门序列按切门数升序枚举、外层按最早可行截止拍递增，
配合单队可达剪枝、首拍必要条件剪枝和“全门常关”乐观快判，在最大规模
（12×12/12 拍/4 门/6 队）下通常 0.2 秒内完成；`tests/test_drill_planner.py`
内含 1000 个随机极小实例与独立穷举 DP 的字典序最优对拍。

### 接口用法（curl 示例）

```bash
python3 -m flood_sandbox.api --db sandbox.db --platform-db platform.db --port 8000
```

```bash
# 0) 准备并冻结一张图（沿用既有地图接口；高程键 HTTP 下用 "x,y"）
curl -s localhost:8000/admin/map/init -d '{"width":5,"height":3,"elevations":{
  "0,0":9,"1,0":9,"2,0":9,"3,0":9,"4,0":9,
  "0,1":0,"1,1":0,"2,1":0,"3,1":0,"4,1":9,
  "0,2":9,"1,2":9,"2,2":9,"3,2":9,"4,2":9}}'
curl -s localhost:8000/admin/versions -d '{"note":"通道图"}'   # 得到 version=1

# 1) 开立演练：道路=中段走廊三条边；两队；避难 (3,1) 容 30；
#    可操作门 0,1|1,1（冻结图未关闭 -> 初始开）；3 拍水位与检修
curl -s localhost:8000/drills -H 'Content-Type: application/json' -d '{
  "version": 1, "name": "三(1)班演练",
  "roads": [[[0,1],[1,1]], [[1,1],[2,1]], [[2,1],[3,1]]],
  "teams": [{"team_id":"T1","start":[1,1],"size":12},
            {"team_id":"T2","start":[2,1],"size":8}],
  "shelter": {"cell":[3,1],"capacity":30},
  "gates": [[[0,1],[1,1]]],
  "beats": [
    {"water_level": 0, "maintenance": []},
    {"water_level": 1, "maintenance": []},
    {"water_level": 1, "maintenance": ["0,1|1,1"]}
  ]}'
# -> {"drill_id":"DRL-1", "next_beat":0, "gates":[{"edge":"0,1|1,1","closed":false,...}], ...}

# 2) 求方案（返回 PLN-1；instructions 即老师的逐拍脚本）
curl -s localhost:8000/drills/DRL-1/plans -X POST
# 每拍指令形如：
# {"beat":1,"gate_switch":{"edge":"0,1|1,1","from_closed":false,"to_closed":true},
#  "moves":[{"team_id":"T1","from":[2,1],"to":[3,1],"road":"2,1|3,1"}],
#  "entries":[{"team_id":"T1","cell":[3,1],"size":12,"beat":1}],
#  "flooded_cells":[[0,1]],"gate_states_after":[...]}

# 3) 按方案编号 + 拍号逐拍执行（门态/移动/入所同事务生效）。
#    这里执行有实质动作的第 0、1 拍；第 2 拍是“全员已入所”的无动作尾拍，先留着。
curl -s localhost:8000/drills/DRL-1/execute -d '{"plan_id":"PLN-1","beat":0}'
curl -s localhost:8000/drills/DRL-1/execute -d '{"plan_id":"PLN-1","beat":1}'
# 同一方案同一拍重送 -> 200 且返回原结果，仅多 "replayed": true
curl -s localhost:8000/drills/DRL-1/execute -d '{"plan_id":"PLN-1","beat":1}'

# 4) 查下一待执行拍（此时为 2）、队伍/门态/名额、方案与已执行记录
curl -s localhost:8000/drills/DRL-1
curl -s localhost:8000/plans/PLN-1
curl -s localhost:8000/drills/DRL-1/executions

# 5) 修订尚未执行的第 2 拍（只能改 beat >= next_beat=2；修订已执行拍会 409）。
#    修订立即把当前活动方案置为 superseded、active_plan_id 置空：
curl -s localhost:8000/drills/DRL-1/revise -d '{"updates":[
  {"beat":2,"water_level":2,"maintenance":["0,1|1,1"]}]}'
# 旧方案剩余的第 2 拍再执行 -> 409 StateError；已执行的第 0/1 拍仍可幂等重放。
# 重新规划从已执行得到的门态、队伍位置与已占名额继续（start_beat=next_beat=2；
# 本例两队均已入所，新方案是覆盖第 2 拍的无动作尾拍）：
curl -s localhost:8000/drills/DRL-1/plans -X POST
# 更典型的“中途涨水/检修导致原方案失效 -> 无解提示 -> 改条件重规划续拍”完整循环，
# 见 examples/drill_walkthrough.py 与 tests/test_drill_api.py。
```

错误码沿用既有约定：输入/规模/规则校验失败 `400 ValidationError`；
演练/方案/冻结版不存在 `404 NotFoundError`；乱序执行、执行已停用方案、
修订已执行拍、容量/道路冲突等 `409 StateError`。

### 并发、顺序与重启

- 所有演练写操作都在 `FloodService` 的同一把可重入锁 + 单个 SQLite 事务内完成；
  HTTP 层是 `ThreadingHTTPServer`，并发的修订/规划/推进被串行化，结果必然符合
  某个完整处理顺序（测试 `ConcurrencyTest` 覆盖同拍并发执行的单次生效与乱序
  并发后的 0..k-1 前缀不变量）。
- `drills.next_beat`、逐拍门态、队伍位置/入所、方案指令、执行结果（含完整
  当拍结果 JSON）全部落同一个服务 SQLite；重启后 `GET /drills/{id}` 仍给出
  同一待执行拍，旧方案已执行拍重放返回原结果，并可从当前拍继续
  （`test_restart_*` 与 `tests/test_drill_service.py` 覆盖双实例重启）。
- 修订只改未执行拍并保留全部执行记录；即使新条件下重新规划无解
  （`feasible:false`），旧方案剩余指令也保持停用、不可执行，老师必须改条件后
  重新规划。

## 蓄排实验（关阀留水 / 抽水去向）

在既有沙盘服务上增加一层“蓄排实验”：老师从一张**冻结图**里选出参与蓄水的格与
相邻格之间的联通阀，登记量杯与统一整数最高水面，给出各格/各杯的非负整数示踪水；
之后每一步可同时改若干阀的开闭并提交若干泵送请求。服务精确计算关阀后各格留住
多少水、抽水后每种颜色的水去了哪里，并支持从同一历史状态开两条实验试两种抽法。
纯领域逻辑在 `flood_sandbox/storage.py`，持久化/接口在 `FloodService` 与
`api.py`；可运行示例见 `examples/storage_walkthrough.py`。

### 领域规则（与题设一一对应）

- **实验区与海和未选格隔绝**：选中的格之间**只有**登记为联通阀且处于开启状态的
  边可以过水；其余相邻关系一律封死，因此连通的格共享一个水面。
- **底高与上限**：每格底高取自冻结图；实验另设统一的整数最高水面 `max_surface`，
  必须**严格高于**所有选中格的底高，否则 `400` 拒绝开立。
- **水量与水面**：格面积为一单位。连通水体达到平衡时共享水面 `L`，每格水量为
  `max(0, L - 底高)`，水面未到格底时该格为空。开立时按初始阀态达到平衡；
  任一体水面超过上限即拒绝开立。
- **混合**：连通水体内各来源（颜色）**均匀混合**；量杯**单独混匀**，与格体互不
  混合，只经泵送转移。
- **阀初始开闭取自冻结图**（在 `versions.gates_json` 关闭边集合中即关）。
- 水量与容量同单位，量杯容量为整数；开立时的初始水量必须是非负**整数**，
  允许空格、空杯。逐步计算后可能出现分数，用 `Fraction` **精确保存与返回**，
  JSON 中以 `"n"` 或 `"n/d"` 最简字符串表示。

### 一步之内的顺序

1. 老师给出的若干阀开闭**一起生效**（同一边多次给出时最后一个胜出）；
2. 按变更后的阀态重算连通水体：关阀切分时各格**留住变更前自己的水量与来源份额**；
   开阀合并时水面**重新平衡、来源重新混匀**；
3. 所有泵送请求统一按**阀变更后、泵送前**的水量及来源比例计算，
   **本步新泵入的水不能供本步继续取出**；
4. 泵送校验：
   - 同一连通水体内的格不能彼此泵送；量杯不能向自身泵送；取水格/量杯与受水格/
     量杯都必须在实验内登记；
   - **吸口高度 = 取水格底高**。对任一吸口高度 `h`，把吸口高度 `h` 及以上的请求
     量相加，不得超过抽水前水面从 `L` 降到 `h` 可释放的水量
     `Σ_c [当前水量_c - max(0, min(L,h) - 底高_c)]`；
   - 量杯取水合计不得超过泵送前杯中原有水量；
5. 扣除/加入水量后**再次平衡**每个水体，核对各水体最高水面不超上限、各杯不超容量；
6. 任一泵送或容量/水面条件不成立，**整步不生效**（阀也保持原状）；每个来源的水量
   全程守恒。

### 步号、历史与分支

- 每步带**连续步号**（从 1 开始）；`GET .../steps/{n}` 可查初始（`n=0`）与任一已
  完成步的阀态、逐格水量、各杯水量及来源。
- 同一步号**同一内容**重送返回原结果（多 `"replayed": true`）；同号不同内容或
  跳步返回 `409 StateError`。
- `POST .../branch` 从任一已完成步或初始状态开一条**新实验**，继承当时的阀、格与
  量杯状态；两条实验各自独立继续，**原实验的历史结果仍可查询**。要“从同一历史
  状态试两种抽法”，就从该步各开一条分支、分别执行下一步即可（见下例）。
- 所有写操作在服务锁 + 单事务内完成，并发请求必然对应某个完整处理顺序；状态与
  逐步结果全部落同一个 SQLite，**服务重启后可继续查询与执行**。

### 接口用法（curl 示例）

```bash
python3 -m flood_sandbox.api --db sandbox.db --platform-db platform.db --port 8000
```

```bash
# 0) 冻结一张低地图：3x3 中间行三格底高 0；(1,1)|(2,1) 之间登记一道阀并冻结时关闭
curl -s localhost:8000/admin/map/init -H 'Content-Type: application/json' -d '{
  "width":3,"height":3,"elevations":{
    "0,0":9,"1,0":9,"2,0":9,"0,1":0,"1,1":0,"2,1":0,"0,2":9,"1,2":9,"2,2":9}}'
curl -s localhost:8000/admin/gates -d '{"edge":[[1,1],[2,1]]}'
curl -s localhost:8000/admin/versions -d '{"note":"低地图"}'        # -> version=1

# 1) 开立实验：三格、两道阀（初始开闭关随冻结图）、最高水面 5、
#    量杯 C1/C2、初始红水 2 在 (0,1)、蓝水 1 在 (2,1)、C1 绿水 3
curl -s localhost:8000/storage-experiments -H 'Content-Type: application/json' -d '{
  "version":1,"name":"三(1)班蓄排",
  "cells":[[0,1],[1,1],[2,1]],
  "valves":["0,1|1,1","1,1|2,1"],
  "max_surface":5,
  "cups":[{"cup":"C1","capacity":20},{"cup":"C2","capacity":20}],
  "initial_sources":{
    "cells":{"0,1":{"red":2},"2,1":{"blue":1}},
    "cups":{"C1":{"green":3}}}}'
# -> {"experiment_id":"STR-1","valves":{"0,1|1,1":false,"1,1|2,1":true},
#     "cells":{...每格 volume/sources...},"cups":{...},"components":[...]}

# 2) 执行一步：打开关着的阀 1,1|2,1（三格并成一个水体），同时从 (0,1) 抽 1 到 C2。
#    抽出水按“合并后、抽水前”的混合比例（红 2/3、蓝 1/3）计入 C2。
curl -s localhost:8000/storage-experiments/STR-1/steps -H 'Content-Type: application/json' -d '{
  "step":1,
  "valve_changes":[{"edge":"1,1|2,1","closed":false}],
  "pumps":[{"from":{"cell":"0,1"},"to":{"cup":"C2"},"amount":1}]}'
# 同号同内容重送 -> 200 且 replayed:true；同号不同内容 / 跳步 -> 409

# 3) 关阀切分：各格留住变更前自己的水量与份额
curl -s localhost:8000/storage-experiments/STR-1/steps -H 'Content-Type: application/json' \
  -d '{"step":2,"valve_changes":[{"edge":"0,1|1,1","closed":true}],"pumps":[]}'

# 4) 查初始/任一步
curl -s localhost:8000/storage-experiments/STR-1/steps/0
curl -s localhost:8000/storage-experiments/STR-1/steps/1
curl -s localhost:8000/storage-experiments/STR-1/steps
curl -s localhost:8000/storage-experiments/STR-1

# 5) 从第 1 步开两条分支，比较两种抽法（A 抽 1、B 抽 2 到 C1）
curl -s localhost:8000/storage-experiments/STR-1/branch -d '{"from_step":1,"name":"抽法A"}'
curl -s localhost:8000/storage-experiments/STR-1/branch -d '{"from_step":1,"name":"抽法B"}'
# -> STR-2 / STR-3，各自 next_step=2
curl -s localhost:8000/storage-experiments/STR-2/steps -d '{"step":2,
  "pumps":[{"from":{"cell":"1,1"},"to":{"cup":"C1"},"amount":1}]}'
curl -s localhost:8000/storage-experiments/STR-3/steps -d '{"step":2,
  "pumps":[{"from":{"cell":"1,1"},"to":{"cup":"C1"},"amount":2}]}'
# 原实验 STR-1 仍停在 next_step=3，历史可选
```

错误码沿用既有约定：输入/规则/规模校验失败 `400 ValidationError`；实验/步不存在
`404 NotFoundError`；同号不同内容、跳步、同体内互泵、量杯自泵、超量取水、
超容量/超最高水面等 `409 StateError`。

## 堤门交接演示（课堂分组轮操 + 独立模拟控制台）

几组学生轮流操纵教室里的模型堤门，上一组的开关指令可能卡在途中，老师仍要让
下一组接手。这一层在既有沙盘 HTTP 服务上新增“课堂堤门交接演示”，并配套一个
**可独立重启的模拟控制台**：

- **沙盘服务**（`flood_sandbox.api`，本仓库既有 HTTP 服务）：老师/学生面对的
  服务。负责选冻结图开立演示、受理接管请求与开关指令、保存请求编号与内容指纹、
  记录“受理”和从控制台对账回来的“实际结果”，并用控制台实际门态跑既有淹水规则。
- **模拟控制台**（`flood_sandbox.console`，独立进程 + 独立 SQLite + 自己的 HTTP
  接口）：本场演示里每道门**实际开闭位置**的唯一事实源，保存接管任次、指令管线
  与带全局序号的事件流水，内置三类链路故障与管线推进开关。
- 两端**各存各的持久状态，只通过 HTTP/JSON 接口交互**（沙盘侧用
  `flood_sandbox.console_client.ConsoleClient`，绝不打开控制台的 DB 文件）。
  任一端重启后都能继续未定的交接、核对旧结果；控制台事件序号让“接管与动作的
  先后”始终可解释。

可复跑的完整剧本（自动起控制台子进程、中途杀掉再同端口/同 DB 重启）：

```bash
python3 examples/handoff_walkthrough.py                 # 默认端口 8020/8021
python3 examples/handoff_walkthrough.py --sandbox-port 8030 --console-port 8031
```

### 领域规则（与题设一一对应）

- 老师选**一张冻结图**开立演示，指定**恰好四道**四邻边堤门交给控制台
  （每条边都必须是网格内四邻格；重复/非四邻/数量不对一律 `400`）。
  四道門的**初始开闭严格取自冻结快照**（在 `versions.gates_json` 关闭边集合中即关）；
  冻结图里其余关闭边整场原样保留，淹水计算时用“冻结关闭边 − 四道交接门
  ＋ 控制台实际门态”作为封边集合。
- 老师可多次指定某道门由哪个组接管；每次交接是一个带请求编号的**任次**
  （控制台按门维护单调 `tenure_no` 与全局事件 `seq`）；**同一组日后可以再接手**，
  但会生成新任次。
- 学生提交开关指令时必须带 `handover_id`，表明自己是**哪一次接管**的操作方；
  该接管必须属于同一道门且已被控制台确认。待确认交接不能用于提交指令（`409`）。
- **受理与动作是两件事**：指令在沙盘落库即 `accepted`；沙盘随后尽力转发控制台，
  转发失败/延迟/回执丢失都不影响受理记录，由即时状态采纳 + `sync`/启动对账收敛。
- 控制台在**动作时刻**按“指令所属任次是否仍是该门当前任次”裁决：
  - 是 → 真正改变门位，记 `acted`（含 `changed` 与动作事件序号）；
  - 否（已被更新的接管取代，**哪怕新任次仍是同一小组**）→ 记
    `rejected/tenure_superseded`，门不动；引用了控制台不存在的接管 →
    `rejected/unknown_handover`。
- 一次接管**确认成功后新组即可操作**，不必等之前滞留指令送达或动作：交接请求
  与指令管线互不阻塞。旧指令若在交接前**已实际动作**，永远记 `success`，交接
  基于门的实际位置继续（交接不重置门位）；其余旧指令在动作时失去资格。
- 资格裁决按门独立：W 门的交接/滞留不影响 E/N/S 门的接管与已受理指令。
- 控制台暂不可达时，交接在沙盘侧停在 `pending_confirmation`，任何视图都明确
  `confirmed:false`，**不得宣称交接成功**；控制台恢复后 `sync`/启动对账用原
  请求编号幂等续定。
- 淹水查询 `POST /handoff-demos/{did}/flood` **实时取控制台当前实际门态**：
  尚未动作的目标位置绝不参与计算；控制台取不到实际门态时返回 `503
  ConsoleUnavailableError` 并明确中文告知，而不是用缓存/目标值冒充现实。
- **请求编号契约**：交接与开关指令都由客户端提供 `request_id`（1–128 位
  字母/数字/中文/`._-:`）。同号同内容重送返回原来的请求（响应带 `replayed:true`，
  任次/动作序号不变、不产生第二条事件）；同号变更内容返回 `409 StateError`。
  编号在各自表内全局为主键，跨演示复用同号但内容不同同样拒绝。

### 状态词汇

- 交接 `status`：`pending_confirmation`（已受理、待控制台确认）→
  `confirmed`（控制台已登记任次，成功终态；记录不可变）。
- 指令沙盘生命周期 `lifecycle`：
  `waiting_delivery`（已受理未送达）→ `delivery_delayed`（控制台复现延迟送达，
  暂存管道）→ `queued`（控制台已收到、待动作）→ `acted`（已实际动作，
  `outcome=success`）／`rejected`（失去动作资格，`outcome=rejected`，带
  `reject_reason`）／`result_unknown`（回执丢失或通信失败，`outcome=unknown`，
  待对账）。每条指令同时有 `accepted:true` 与 `actual_result` 维度，便于老师
  区分“受理了没有”和“实际结果如何”。
- 控制台指令管线状态：`staged`（`in_transit` 延迟送达暂存）→ `queued`
  （`received` 待动作）→ `acted` / `rejected`；所有转移写 `console_events`
  （`demo_registered / handover_confirmed / command_received / command_action`，
  `seq` 全局单调）。

### 启动两个服务（两个终端）

```bash
# 终端 A：独立模拟控制台（自己的 SQLite，默认 127.0.0.1:8010）
python3 -m flood_sandbox.console --db gate_console.db --host 127.0.0.1 --port 8010

# 终端 B：沙盘服务，启动时告诉它控制台在哪（交接路由才可用）
python3 -m flood_sandbox.api --db sandbox.db --platform-db platform.db --port 8000 \
  --console-url http://127.0.0.1:8010
```

控制台是普通独立进程：`Ctrl+C` 优雅退出；直接再用同一 `--db` 启动即完成重启，
门位/任次/管线/事件全部保留。测试里也用“关闭服务器实例 + 同端口重建”模拟进程
重启（`tests/test_console.py::ConsoleHttpRestartTest`、
`tests/test_handoff_api.py`）。

### 接口用法（curl 复现完整课堂剧本）

下面用 README 既有那张 5x3 通道图之外的**星形图**（5x5，中央池 `(2,2)`，
W/E/N/S 四邻门，四条轴臂高程 0 直通外海，其余格高程 9；四门登记时默认关闭，
冻结后初态全关；水位 1 时四门全关淹 8 个臂格、任一门开则中央池 `(2,2)` 进水）。

```bash
S=http://127.0.0.1:8000
C=http://127.0.0.1:8010
G='["1,2|2,2","2,2|3,2","2,1|2,2","2,2|2,3"]'

# 0) 建图、登记四道堤门（默认关）、冻结 -> version=1
curl -s $S/admin/map/init -H 'Content-Type: application/json' -d '{
  "width":5,"height":5,"elevations":{
    "0,0":9,"1,0":9,"2,0":0,"3,0":9,"4,0":9,
    "0,1":9,"1,1":9,"2,1":0,"3,1":9,"4,1":9,
    "0,2":0,"1,2":0,"2,2":0,"3,2":0,"4,2":0,
    "0,3":9,"1,3":9,"2,3":0,"3,3":9,"4,3":9,
    "0,4":9,"1,4":9,"2,4":0,"3,4":9,"4,4":9}}'
for pair in '[[1,2],[2,2]]' '[[2,2],[3,2]]' '[[2,1],[2,2]]' '[[2,2],[2,3]]'; do
  curl -s $S/admin/gates -H 'Content-Type: application/json' -d "{\"edge\":$pair}" >/dev/null
done
curl -s $S/admin/versions -H 'Content-Type: application/json' -d '{"note":"星形四邻图"}'

# 1) 开立课堂演示（恰好四道；初态取自 V1 = 全关）-> HND-1
curl -s $S/handoff-demos -H 'Content-Type: application/json' -d "{
  \"version\":1,\"name\":\"三(2)班堤门交接\",\"gates\":$G}"

# 2) 老师把 W 门交给第一组（请求编号 HO-W1）；控制台确认后才成功
curl -s $S/handoff-demos/HND-1/handovers -H 'Content-Type: application/json' -d '{
  "request_id":"HO-W1","gate":"1,2|2,2","group_id":"第一组"}'
# -> {"request_id":"HO-W1","status":"confirmed","tenure_no":1,"console_seq":2,"confirmed":true,...}

# 3) 第一组以 HO-W1 操作方身份提交“开 W”（CMD-1）；无故障时控制台当场动作
curl -s $S/handoff-demos/HND-1/commands -H 'Content-Type: application/json' -d '{
  "request_id":"CMD-1","gate":"1,2|2,2","closed":false,"handover_id":"HO-W1"}'
# -> lifecycle=acted, outcome=success, actual_closed=false, changed=true, action_seq=4

# 4) 按控制台实际门态查水位 1：W 已开 -> 中央池 (2,2) 在内，共 9 格
curl -s $S/handoff-demos/HND-1/flood -H 'Content-Type: application/json' -d '{"water_level":1}'

# 5) 复现“指令延迟送达”：控制台切入 delivery_delay，旧组 CMD-2（关 W）卡在暂存
curl -s $C/console/admin/fault -H 'Content-Type: application/json' -d '{"kind":"delivery_delay"}'
curl -s $S/handoff-demos/HND-1/commands -H 'Content-Type: application/json' -d '{
  "request_id":"CMD-2","gate":"1,2|2,2","closed":true,"handover_id":"HO-W1"}'
# -> 沙盘 200，lifecycle=delivery_delayed, delivery_state=staged
curl -s $C/console/admin/queue                 # 控制台可见 staged=[CMD-2]

# 6) 老师不等滞留指令，把 W 交给第二组 -> HO-W2 立即 confirmed（tenure_no=2）
curl -s $S/handoff-demos/HND-1/handovers -H 'Content-Type: application/json' -d '{
  "request_id":"HO-W2","gate":"1,2|2,2","group_id":"第二组"}'

# 7) 推进控制台管线（先送达暂存、再按事件序动作裁决）
curl -s $C/console/admin/pump -H 'Content-Type: application/json' -d '{"stage":"all"}'
# CMD-2 -> rejected/tenure_superseded（门不动，W 仍开）；然后解除故障并对账
curl -s $C/console/admin/fault -H 'Content-Type: application/json' -d '{"kind":"none"}'
curl -s $S/handoff-demos/HND-1/sync -X POST    # 拉齐沙盘侧结论/实际门态

# 8) 复现“收到指令但延迟动作”（E 门）：指令 queued 期间淹水查询仍按 E 实际关
curl -s $S/handoff-demos/HND-1/handovers -H 'Content-Type: application/json' -d '{
  "request_id":"HO-E","gate":"2,2|3,2","group_id":"第三组"}'
curl -s $C/console/admin/fault -H 'Content-Type: application/json' -d '{"kind":"action_delay"}'
curl -s $S/handoff-demos/HND-1/commands -H 'Content-Type: application/json' -d '{
  "request_id":"CMD-E","gate":"2,2|3,2","closed":false,"handover_id":"HO-E"}'
# -> lifecycle=queued, actual_closed=null
curl -s $S/handoff-demos/HND-1/flood -H 'Content-Type: application/json' -d '{"water_level":1}'
# -> gate_states 中 E 的 closed 仍为 true（目标“开”不是现实）
curl -s $C/console/admin/pump -H 'Content-Type: application/json' -d '{"stage":"action"}'
curl -s $C/console/admin/fault -H 'Content-Type: application/json' -d '{"kind":"none"}'
curl -s $S/handoff-demos/HND-1/sync -X POST

# 9) 复现“已经动作但回执丢失”（N 门）：提交后沙盘记 result_unknown，对账后 acted
curl -s $S/handoff-demos/HND-1/handovers -H 'Content-Type: application/json' -d '{
  "request_id":"HO-N","gate":"2,1|2,2","group_id":"第四组"}'
curl -s $C/console/admin/fault -H 'Content-Type: application/json' -d '{"kind":"receipt_lost"}'
curl -s $S/handoff-demos/HND-1/commands -H 'Content-Type: application/json' -d '{
  "request_id":"CMD-N","gate":"2,1|2,2","closed":false,"handover_id":"HO-N"}'
# -> lifecycle=result_unknown（控制台其实已 acted，可用 GET 控制台核对）
curl -s $C/console/demos/HND-1/commands/CMD-N
curl -s $C/console/admin/fault -H 'Content-Type: application/json' -d '{"kind":"none"}'
curl -s $S/handoff-demos/HND-1/sync -X POST
curl -s $S/handoff-demos/HND-1/commands/CMD-N   # -> acted/success

# 10) 控制台不可达 -> 交接待确认；查询明确 503
curl -s $C/console/admin/fault -H 'Content-Type: application/json' -d '{"kind":"down"}'
curl -s $S/handoff-demos/HND-1/handovers -H 'Content-Type: application/json' -d '{
  "request_id":"HO-S","gate":"2,2|2,3","group_id":"第五组"}'
# -> 200 但 status=pending_confirmation, confirmed=false
curl -s -o /dev/null -w '%{http_code}\n' $S/handoff-demos/HND-1/flood \
  -H 'Content-Type: application/json' -d '{"water_level":1}'   # 503
curl -s $C/console/admin/fault -H 'Content-Type: application/json' -d '{"kind":"none"}'
# 也可以直接 kill 控制台进程再用同一 --db/--port 重启，然后：
curl -s $S/handoff/reconcile -X POST           # 续定 HO-S、同步全部结果
curl -s $S/handoff-demos/HND-1/handovers/HO-S # -> confirmed, tenure_no=1

# 11) 查询接管情况 / 每条指令受理与实际结果 / 先后时间线
curl -s $S/handoff-demos/HND-1                 # 详情：四门 current_handover + 全部 handovers/commands
curl -s $S/handoff-demos/HND-1/handovers
curl -s $S/handoff-demos/HND-1/commands
curl -s "$S/handoff-demos/HND-1/commands?gate=2,2%7C3,2"   # 按门过滤（| 编码 %7C）
curl -s $S/handoff-demos/HND-1/timeline        # 本地合并时间线 + 控制台未间断事件流水
curl -s $C/console/demos/HND-1/events         # 控制台侧全局 seq 事件链（动作/接管先后）
```

幂等/冲突示例：

```bash
# 同号同内容重送 -> 原记录 + replayed:true（任次/action_seq 不变）
curl -s $S/handoff-demos/HND-1/handovers -H 'Content-Type: application/json' -d '{
  "request_id":"HO-W1","gate":"1,2|2,2","group_id":"第一组"}'
# 同号变更内容 -> 409 StateError
curl -i -s $S/handoff-demos/HND-1/handovers -H 'Content-Type: application/json' -d '{
  "request_id":"HO-W1","gate":"1,2|2,2","group_id":"冒名组"}'
```

### 控制台 HTTP 接口（模拟控制面）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 存活检查（故障 `down` 时仍可用） |
| POST | `/console/demos` | 登记/幂等取回演示与四门初态（同 demo_id 异内容 409） |
| GET | `/console/demos/{did}` | 实际门态 `actual_gates`、每门当前任次、故障模式 |
| POST | `/console/demos/{did}/handovers` | 确认一次接管 `{request_id,edge,group_id}`（同号幂等/异内容 409） |
| POST | `/console/demos/{did}/commands` | 接收开关指令；延迟送达时回 `202` 且 `state=staged`，其余 200 |
| GET | `/console/demos/{did}/commands[/{rid}]` | 指令管线记录（状态/实际位置/裁决原因/序号） |
| POST | `/console/demos/{did}/commands/{rid}/process` | 手动处理一条 `queued` 指令 |
| GET | `/console/demos/{did}/events` | 全局单调事件流水（接管/送达/动作/拒绝的先后） |
| GET | `/console/admin/queue` | 当前 `staged` 与 `queued` 队列 |
| POST | `/console/admin/fault` | 故障注入 `{"kind":"none|delivery_delay|action_delay|receipt_lost|down"}`（运行时内存态，重启清空） |
| POST | `/console/admin/pump` | 推进管线 `{"stage":"delivery|action|all","limit":n}`，确定性 FIFO |

故障语义与复现要点：

- `delivery_delay`：新指令落 `console_commands` 但 `stage=in_transit/state=staged`，
  不分配 received 序号、不动作；`pump delivery`（或 `all`）才送入控制核。
- `action_delay`：指令正常送达（`queued` + `command_received` 事件）但不处理；
  `pump action` / 单条 `process` 才按当前任次裁决并动作。
- `receipt_lost`：指令照常落库并完成动作/裁决，提交后控制台回 `503
  ConsoleReceiptLost`（模拟回执丢失）；沙盘把指令置 `result_unknown`，
  `sync`/重启对账用 GET 原编号核对到终态，绝不重发新指令。
- `down`：所有数据面接口回 `503`（沙盘侧交接停留待确认、淹水查询 503）；
  管理面 `/console/admin/fault` 仍可解除，或直接重启控制台进程。

### 持久化与重启对账

- 沙盘库新增 `handoff_demos / handoff_handovers / handoff_commands` 三表；
  控制台库有 `console_demos / console_gates / console_handovers /
  console_commands / console_events`。两边都用 WAL + 单把线程锁，写操作在
  各自锁内串行。
- 沙盘 `FloodService` 启动时除既有出款台对账外，自动执行
  `reconcile_handoffs()`：补登记未就绪演示 → 按时间序续推 `pending_confirmation`
  交接 → 幂等补推 `waiting_delivery/delivery_delayed/result_unknown` 指令 →
  拉取控制台快照与全部指令终态、刷新缓存实际门态。控制台不可达的演示记入
  报告 `console_down` 并安全跳过；也可随时 `POST /handoff-demos/{id}/sync`
  或 `POST /handoff/reconcile` 手动触发。
- 控制台重启后：门位、任次号、指令状态、事件序号都在；`staged/queued`
  管线可继续 pump，事件 seq 继续单调。沙盘重启后：请求记录、受理状态、已同步
  结果原样可查，启动对账续定未定交接（`tests/test_handoff_service.py` 的
  `test_sandbox_restart_resumes_pending_handover_and_keeps_results`）。

### 并发

所有沙盘交接写操作在 `FloodService` 同一把可重入锁 + 单个 SQLite 事务内完成；
控制台侧同理（`GateConsole._lock`）。HTTP 层均为 `ThreadingHTTPServer`，
并发的交接/指令/对账被各自串行化；请求编号主键 + 内容指纹保证重送与并发重试
不会产生重复任次或重复动作。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

共 130 个测试全部通过：原有 97 个覆盖淹水几何与堤门、改图最后操作胜出与冻结快照
隔离、凭据真实性校验、同格去重与 FIFO、无交集并行出款、迟到实付与明确拒绝后的
发票权、撤回/更正、台端宕机/响应丢失/双端重启下的幂等对账；36 个演练测试；
32 个蓄排实验测试；以及本次新增的 33 个堤门交接测试（见下）。

- `tests/test_storage_service.py`（30）：上述服务层规则与并发/重启；
- `tests/test_storage_api.py`（2）：真实 HTTP 服务器上的老师完整流程与错误状态码。

### 堤门交接测试明细（新增 33 个）

```bash
python3 -m unittest tests.test_console tests.test_handoff_service \
  tests.test_handoff_api tests.test_handoff_walkthrough -v
```

- `tests/test_console.py`（16）：控制台组件自身——演示登记幂等/同号异内容冲突、
  初态取自载荷、每门任次单调且同组可再接手、指令按当前任次裁决（旧任次/同组
  前任指令拒绝且门不动、交接前已动作的旧指令保持成功）、三门独立、未知接管拒绝、
  `delivery_delay/action_delay/receipt_lost/down` 四种故障的精确状态转移、
  回执丢失后落库可查且重放不重复动作、SQLite 重启后队列/任次/事件续跑，以及
  真实 HTTP 服务器同端口重启；
- `tests/test_handoff_service.py`（14）：沙盘编排层（每个用例都起真实控制台
  HTTP 服务 + 双 SQLite）——恰好四门/版本/邻接校验、初态取自指定冻结版、
  非本场边沿用冻结图并继续封水、受理即动作的 happy path、淹水查询不认未动作
  目标且控制台不可达抛 503、延迟送达 + 新交接不等旧指令 + 旧指令动作时
  `tenure_superseded` + 事件先后断言、同组再接手前任指令失效、其他门独立、
  回执丢失→`result_unknown`→对账 acted、请求编号幂等/跨演示同号异内容 409、
  待确认交接禁止提交指令、**沙盘服务重启后续定待确认交接并核对旧结果**、
  时间线合并与水位校验；
- `tests/test_handoff_api.py`（2）：真实双 HTTP 服务器上的老师完整课堂剧本
  （三种故障 + 幂等冲突状态码 + 控制台进程停机/同端口同 DB 重启续定 HO-S +
  时间线序号连续）与错误码/按门过滤；
- `tests/test_handoff_walkthrough.py`（1）：以子进程运行
  `examples/handoff_walkthrough.py` 并断言退出码 0 与全部关键剧情节点。

可复跑示例：

```bash
python3 examples/handoff_walkthrough.py --sandbox-port 8020 --console-port 8021  # 堤门交接完整演示
python3 examples/storage_walkthrough.py --port 8012   # 蓄排实验完整演示
```

### 演练测试明细

- `tests/test_drill_planner.py`（14）：逐拍规则语义、`(最后入所拍, 切门数)`
  字典序最优、检修门时序、道路容量错峰、容量/连通/拍数/规模上限、边键归一，
  以及 1000 个随机极小实例与独立穷举 DP 的最优性对拍 + 方案合法性校验；
- `tests/test_drill_service.py`（18）：开立校验、冻结初始门态与非操作门保持、
  最优方案落库、逐拍原子生效、同方案同拍幂等重放、乱序/越权拒绝、修订停用、
  修订后从门态/位置/名额续接、无解修订不执行旧指令、双实例重启续拍、
  同拍并发单次生效与并发前缀不变量；
- `tests/test_drill_api.py`（4）：真实 HTTP 服务器上的老师完整流程、
  修订→无解→改条件→重规划→续拍、错误状态码与并发重放。

可复跑示例：

```bash
python3 examples/storage_walkthrough.py --port 8012   # 蓄排实验完整演示
```
