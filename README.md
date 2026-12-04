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

## 测试

```bash
python3 -m unittest discover -s tests -v
```

共 97 个测试覆盖：淹水几何与堤门、改图最后操作胜出与冻结快照隔离、凭据真实性校验、
同格去重与 FIFO、无交集并行出款、迟到实付与明确拒绝后的发票权、撤回/更正、
台端宕机/响应丢失/双端重启下的幂等对账；36 个演练测试；以及新增的 32 个蓄排实验
测试（`tests/test_storage_service.py` 30 + `tests/test_storage_api.py` 2）：开立
平衡与超限拒绝、冻结初始阀态、关阀切分留水、开阀合并混匀、泵送按“阀后泵前”快照
比例、同体互泵/量杯自泵/超量取水/超容拒绝、吸口高度累计约束、泵入超最高水面拒绝、
分数精确与逐来源守恒、步号幂等/跳步/异内容拒绝、任一历史步与初始查询、双分支比较
两种抽法、并发串行化与双实例重启续算。

- `tests/test_storage_service.py`（30）：上述服务层规则与并发/重启；
- `tests/test_storage_api.py`（2）：真实 HTTP 服务器上的老师完整流程与错误状态码。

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
