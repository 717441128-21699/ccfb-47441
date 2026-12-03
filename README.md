# 江城地铁 · 夜间施工调度后端

地铁运营公司行车调度的夜间施工（请点 → 批点 → 作业中 → 销点）数字化后端。
用 **Python + FastAPI + SQLite** 实现，线路的车站、区间、供电分区由 YAML
配置描述；附带一个一夜 **48 张请点单** 的终端演练脚本，把全流程和全部安全
规则跑通并打印批复结果、驳回原因与当晚区段占用。

> 业务背景：末班车回库到首班车出库只有三四个小时，几十家单位下隧道作业
> （修轨道、修接触网、换信号机、保洁……）。纸质请点单下，两家抢同一段、
> 该停电没停、地线漏拆等风险全靠值班调度人脑记忆。本系统用规则引擎和状态
> 机把这条线管起来。

---

## 1. 需求与实现对照

| 需求 | 实现 |
|---|---|
| 请点 / 批点 / 作业中 / 销点 全链路 | `app/service.py` 状态机：`REJECTED / APPROVED → IN_PROGRESS → CLOSED`，每步写 `order_events` 审计流水 |
| Python + FastAPI 接口、SQLite 存储 | `app/main.py`（30+ 接口）、`app/database.py`（12 张表） |
| 站、区间、供电分区用配置文件描述 | `config/network.yaml`：2 条线、24 个区段（13+11）、6 个供电分区，启动时校验覆盖连续性并 seed 入库 |
| 每张单写清作业区段、起止时间、人数、工器具、是否停电 | `work_orders` 表 + `OrderCreate` 模型；工器具为 `{name,qty}` 清单 |
| 服务按规则批或驳回 | `app/rules.py::evaluate_application`，提交即自动批复，返回 `approved/errors/warnings/checks/conditions` |
| 作业中可申请延点 | `POST /api/orders/{id}/extension`，规则校验截止时刻与延点后区段冲突 |
| 到点没销点升级报警 | `POST /api/alarms/scan`：到点生成 `WARN`，超 `escalate_after_minutes`（15 分钟）生成 `ESCALATED`，幂等 |
| 首班前所有区段必须销完 | `preflight_line` 清场检查 + `POST /api/lines/{id}/pressure-run` 空车压道闸门 |
| **规则 1a** 停电分区先停电、作业区两头挂接地线才能开工 | `cut_power`（停电）→ `install_grounding`（A/B 两端）→ `start_order` 校验：分区 `CUT` 且 A/B 端各≥1 组地线，否则 `START_PRECONDITION_FAILED` |
| **规则 1b** 停电前确认分区内没有还在跑的工程车 | `cut_power` 查 `vehicles` 表 `status='RUNNING'`，有车则 `VEHICLE_RUNNING_IN_ZONE` 拦截；车辆 `update` 离场后才可停电 |
| **规则 1c** 动火作业附消防审批 | 缺 `fire_approval_no` 直接驳回（`FIRE_APPROVAL`） |
| **规则 1d** 进隧道深处带规定数量有毒气体检测仪 | 申报 `deep_tunnel` 或所选区段 `deep_tunnel=true` 时，`gas_detectors ≥ min_gas_detectors_deep_tunnel(=2)`，不足驳回 |
| **规则 2a** 送电前所有接地线拆除登记，少拆一处不能送电 | `restore_power` 查分区内 `INSTALLED` 地线，有残留即 `GROUNDING_NOT_CLEARED`；拆除走 `remove_grounding` 登记编号 |
| **规则 2b** 延点结束不晚于首班前规定分钟数 | 每线 `finish_before_first_train_minutes=40`，`latest_work_end = first_train - 40min`，计划与延点都卡这条线 |
| **规则 2c** 首班前一列空车压道跑过全线才算恢复 | `record_pressure_run` 前置校验（无未销单、无遗留地线、分区全送电）+ 压道时间窗口，登记 `PASS` 后线路才恢复 |
| 两条线的站区间/供电分区/一晚请点单自编 | `config/network.yaml`（滨江线 L1、云山线 L2）+ `config/night_orders.yaml`（48 单 + 4 台工程车） |
| 演练脚本打印每张单批复结果、驳回原因、当晚区段占用 | `scripts/drill.py`：8 个阶段，终端输出决策、拦截、报警、占用明细 + 半小时甘特图 + 相邻作业对 + 台账 + 断言；报表落 `data/night_report.json` |

**区段冲突模型**：每条线的站、区间按里程顺序编成一条“区段链”，每个区段
恰好属于一个供电分区且分区覆盖为链上连续段。两张未驳回单据在同一线路上
时间区间（半开）重叠且区段集合相交 → 硬冲突驳回（解决“两家抢同一段”）；
区段在链上直接相邻且时间重叠 → 不驳回，产生“相邻作业提醒”并在夜班报告
中列出全部相邻作业对（解决“挨得太近”的防护联络问题）。

---

## 2. 目录结构

```
workspace/
├── config/
│   ├── network.yaml          # 两条线路：时间窗口、站/区间链、供电分区、规则参数
│   └── night_orders.yaml     # 演练夜 48 张请点单 + 工程车台账（含剧本场景标记）
├── app/
│   ├── settings.py            # 路径与环境变量（METRO_CONFIG/METRO_ORDERS/METRO_DB_PATH）
│   ├── timeutils.py           # ISO 时间解析、区间重叠、格式化
│   ├── config_loader.py      # YAML 加载 + NetworkIndex（区段链/分区索引/连续性校验）
│   ├── database.py            # SQLite schema、连接、拓扑 seed、JSON 辅助
│   ├── rules.py               # 批复规则、延点规则、开工条件校验
│   ├── service.py             # 业务服务层（API 与演练共用，动作时间可注入）
│   ├── schemas.py             # FastAPI/Pydantic 请求模型
│   └── main.py                # FastAPI 路由与异常处理
├── scripts/
│   ├── drill.py               # ★ 一夜演练脚本（终端全流程演示 + 断言）
│   └── smoke_api.py           # TestClient 31 项接口冒烟（独立 smoke.db）
├── run_drill.bat / run_api.bat / run_smoke.bat   # Windows 一键入口
├── requirements.txt
└── data/                      # 运行期生成（*.db、night_report.json、日志，已 gitignore）
```

## 3. 快速开始

环境：Windows + Python 3.12（已验证依赖 `fastapi 0.165 / uvicorn 0.55 /
pydantic 2.14 / PyYAML 6 / httpx 0.29`；Python 3.14 亦可）。

```powershell
# 如缺依赖：
py -3.12 -m pip install -r requirements.txt

# 1) 跑一夜演练（重建 data/drill.db，约 1~2 秒，退出码 0 = 全部断言通过）
py -3.12 scripts/drill.py
#    或双击 run_drill.bat

# 2) 启动接口服务
py -3.12 -m uvicorn app.main:app --host 127.0.0.1 --port 8099
#    打开 http://127.0.0.1:8099/docs 看交互式文档；或双击 run_api.bat

# 3) 接口冒烟（31 项检查，TestClient 全链路）
py -3.12 scripts/smoke_api.py
```

> 注意：本机 `python` 命令指向 Microsoft Store 占位程序，请使用 `py -3.12`
> 或 Python312 的完整路径。

演练完整输出示例已保存在 `data/drill_output.txt`（本次运行产物），结构化
夜班报表在 `data/night_report.json`。

## 4. 演练剧本（48 单）

- **滨江线 L1**（7 站 6 区间 / 3 供电分区，首班 05:30，作业截止 04:50）：
  24 单，含换轨、接触网、信号机、动火焊轨、深隧堵漏、保洁、站台门等。
- **云山线 L2**（6 站 5 区间 / 3 供电分区，含 3 段长隧道，首班 05:40，
  作业截止 05:00）：24 单。
- 结果：**批准 39 / 驳回 9**，9 张驳回分别覆盖：同段抢占（Q-L1-05 撞
  Q-L1-02、Q-L1-18 撞 Q-L1-08、Q-L1-23 撞 Q-L1-02、Q-L2-24 撞 Q-L2-02、
  Q-L2-15 撞 Q-L2-01）、动火缺消防审批（Q-L1-07、Q-L2-07）、深隧检测仪
  不足（Q-L1-09、Q-L2-08）。
- 6 次“规则拦截 → 正确处置”：
  1. Q-L1-02 只挂 A 端地线申请开工 → 拦截，补挂 B 端后开工；
  2. Q-L1-02 延点到 05:10（晚于 04:50 红线）→ 驳回；改报 04:45 → 批准；
  3. Q-L1-08 停电时分区内有运行工程车 GC-L1-03 → 拦截，车离场销记后停电；
  4. Q-L2-11 同理拦截 GC-L2-01；
  5. L1-PZ-B 送电时 GD-L1B-B 未拆 → `GROUNDING_NOT_CLEARED`，补拆登记后送电；
  6. L2 压道时 Q-L2-22 未销点 → `LINE_NOT_READY_FOR_PRESSURE`，补销后压道成功。
- 报警：Q-L2-02 到点未销 → 03:25 `WARN`（超时 5 分钟）→ 03:40
  `ESCALATED`（超时 20 分钟、越过 15 分钟升级线）；Q-L2-22 终扫 `WARN`。
- 收尾：两线接地线全部拆除登记、6 个供电分区全部恢复送电，压道空车
  L1-0501（05:03–05:20 跑 13 段）、L2-0602（05:12–05:28 跑 11 段）均
  `PASS`，两条线认定恢复。脚本末尾 6 条断言全部 `[√ PASS]`，退出码 0。

## 5. HTTP 接口一览（前缀 `/api`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查 |
| GET | `/network` | 两条线完整拓扑 + 规则参数 |
| GET | `/lines` | 线路列表（含区段/分区计数） |
| GET | `/lines/{line_id}/network` | 单线区段链与供电分区 |
| POST | `/orders` | **提交请点单并自动批复**（201，body 内 `order.status` 为 APPROVED/REJECTED） |
| GET | `/orders?line_id=&status=` | 单据列表（含事件流水、接地线） |
| GET | `/orders/{order_id}` | 单据详情 |
| POST | `/orders/{order_id}/start` | 开工（执行全部开工前条件校验） |
| POST | `/orders/{order_id}/extension` | 延点申请（`new_end_at` + `reason`） |
| POST | `/orders/{order_id}/close` | 销点（`personnel_out`/`tools_accounted`） |
| POST | `/orders/{order_id}/power-cut` | 按单据所在分区停电（含工程车闸门） |
| POST | `/power-zones/{zone_id}/cut` / `/restore` | 分区停电 / 送电（送电校验地线清零） |
| GET | `/power-zones?line_id=` | 分区当前状态 |
| POST | `/grounding` | 挂接地线（`end_tag=A/B`、位置、编号） |
| POST | `/grounding/{code}/remove` | 拆除并登记 |
| GET | `/grounding?line_id=` | 接地线台账 |
| POST | `/vehicles` / `/vehicles/{code}/update` / `GET /vehicles` | 工程车台账与状态 |
| POST | `/alarms/scan` | 超时扫描（可注入 `at`） |
| GET | `/alarms?line_id=&open_only=` | 报警台账 |
| POST | `/lines/{line_id}/pressure-run` | 登记空车压道（清场闸门） |
| GET | `/occupancy/{line_id}` | 按区段的当晚占用视图 |
| GET | `/night-report/{line_id}` | 夜班完整报表（计数/报警/台账/压道/占用/preflight） |

业务错误统一返回 `{"ok":false,"code":"...","message":"...","details":{...}}`，
HTTP 409（状态冲突/条件不满足）或 400（参数/线路错误），常见 code：
`SEGMENT_CONFLICT`（在批复结果的 `reject_reasons` 中）、
`VEHICLE_RUNNING_IN_ZONE`、`START_PRECONDITION_FAILED`、
`EXTENSION_REJECTED`、`CLEARANCE_INCOMPLETE`、
`GROUNDING_NOT_CLEARED`、`LINE_NOT_READY_FOR_PRESSURE`。

所有动作接口都接受可选的 `at`（ISO 时间）用于演练/测试注入虚拟时钟；
不传则取服务器当前时间。

### 调用示例

```bash
curl -X POST http://127.0.0.1:8099/api/orders -H "Content-Type: application/json" -d '{
  "id": "Q-DEMO-1", "line_id": "L1", "contractor": "中铁电气化局·接触网一队",
  "work_type": "接触网检修", "segment_ids": ["L1-ST-WH","L1-SEC-WH-HC"],
  "start_at": "2026-12-05T00:40:00", "end_at": "2026-12-05T04:20:00",
  "headcount": 10, "tools": [{"name":"验电器","qty":2}],
  "need_power_off": true, "gas_detectors": 2
}'
```

典型闭环（与 `scripts/smoke_api.py` 一致）：
`POST /orders`（批准）→ `POST /vehicles` 登记车辆 →
`POST /orders/{id}/power-cut`（有车会 409，先 `POST /vehicles/{code}/update`
离场）→ `POST /grounding` 挂 A/B 两端 → `POST /orders/{id}/start` →
`POST /orders/{id}/extension`（可选）→ `POST /orders/{id}/close` →
`POST /grounding/{code}/remove` 全部拆除 → `POST /power-zones/{z}/restore` →
`POST /lines/L1/pressure-run`。

## 6. 设计说明

- **规则与编排分离**：`rules.py` 只做判定并返回结构化原因；`service.py`
  负责状态流转与持久化；FastAPI 与演练脚本是两个等价入口，演练不经过
  HTTP 但调用同一服务层，因此演练证明的行为就是接口行为（`smoke_api.py`
  另用 TestClient 验证了真实路由）。
- **时间可注入**：服务层所有动作接收显式 `at`，演练用剧本时间戳驱动一夜
  进程，无需真实等待；接口默认 `datetime.now()`。
- **配置即拓扑**：`network.yaml` 是线路事实来源，加载时校验：区段 id 唯一、
  每个区段归属唯一分区、分区覆盖与区段链完全一致且连续；启动时 upsert 到
  SQLite 的 `lines/segments/power_zones` 表。
- **可重复演练**：`drill.py` 每次删除并重建 `data/drill.db`；API 默认库
  `data/metro.db`，可用环境变量 `METRO_DB_PATH` 切换；配置路径可用
  `METRO_CONFIG` / `METRO_ORDERS` 覆盖。
- **审计**：每张单的每次动作（提交、批复、停电、挂/拆地线、开工、延点
  批准/驳回、开工拦截、销点）都写入 `order_events`，单据详情接口可查完整
  时间线。

## 7. 后续可扩展

- 值班调度登录/角色（调度员/调度长/单位联络员）与批复人工复核接口；
- Web 前端：线路区段图上着色占用、地线/停电挂牌看板、报警弹窗；
- 与既有 SCADA/接触网停电系统、工程车 GPS 的对接（当前车辆台账为内置数据）；
- 并发控制：SQLite 已开外键；高并发可换 PostgreSQL，服务层与 SQL 基本兼容。
