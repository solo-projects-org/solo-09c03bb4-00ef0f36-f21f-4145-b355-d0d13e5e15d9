# 交付说明：码头水尺复核 Flask 网页

- 交付日期：2026-12-02
- 工作目录：`/workspace`（git 仓库，初始提交为空的平台标记提交 `c34ce2f`，全部交付物为工作区新文件，未代为提交）
- 技术栈：Python 3.11（开发自测）/ Python 3.12（Docker 镜像）、Flask 3.1.3、Gunicorn 27.0.1、SQLite（标准库 `sqlite3`）、原生 Jinja 模板 + 少量 CSS（无前端 CDN 依赖，离线可用）、Docker Compose

---

## 一、需求逐条落实

| # | 需求（原话要点） | 落实情况 | 主要位置 |
|---|---|---|---|
| 1 | 给码头计量员做 Flask 网页，复核同一艘船各航次卸货量 | 完整 Web 应用：仪表盘、航次登记/详情、列表筛选、交接回查、表版管理、换表流程、单舷查数共 11 个页面 + 只读 JSON API；样例以同一艘“海澜轮”4 个航次贯穿 | `app/routes.py`、`app/templates/` |
| 2 | 上传船方吃水（米）与排水量（吨）对照 CSV | 上传接口 + 健壮解析：中英文表头（吃水/draft/draught、排水量/displacement/disp）、UTF-8 BOM/GBK/GB18030、表头前说明行、坏行中文报错、排序去重、SHA-256 留痕 | `app/core.py:parse_table_csv`、`/tables/upload` |
| 3 | 标定水密度 1.025 t/m³ | 上传表单与全部计算默认 `1.025`；每个表版登记 `density_cal`（样例三份表均为 1.025），导航栏常驻标定值 | `app/core.py:CAL_DENSITY_DEFAULT`、`templates/base.html` |
| 4 | 逐航次录入卸前/卸后已校正吃水、实测水密度、非货物总重 | 新航次表单两组各 3 项；详情页可修正重算；`readings` 表 `pre/post` 两行 | `voyage_form.html`、`voyage_detail.html`、`core.create_voyage/update_readings` |
| 5 | 表内线性插值 → 实测/标定密度比换算 → 各扣非货 → 卸前减卸后 | 严格按口径实现，保留 D₀、密度比、D、货物净重全部中间量并在页面/快照展示 | `core.interpolate_displacement/compute_reading` |
| 6 | 吃水超出表界就拒算 | 端点含容差判定、**不外推**；越界舷置 `out_of_range`，航次显示“拒算”、禁止交接，并会在换表批量校验中阻断换表；单舷查数同样拒算（HTTP 400） | `core.DraftOutOfRange`、`calc_voyage`、`lookup_reading` |
| 7 | 用 SQLite 保存底数 | 单文件库（`METRO_DB`，默认 `data/metrology.db`），6 张表 + 索引 + 外键 + WAL + busy_timeout；启动自动建表；随 Compose 挂载 `./data` | `app/db.py`、`docker-compose.yml` |
| 8 | 交接按当时生效表办理，之后回查表版号、两次排水量、卸货量 | 交接时以**当前 active 表**重算并写 `handovers` 快照（冗余 `version_no`、两舷 D₀/D/各输入、`detail_json`）；交接后航次只读；列表可按表版筛选，详情页展示两次换算排水量 | `core.handover_voyage`、`handovers.html`、`handover_detail.html` |
| 9 | 准备换表时照常登记航次、查数和交接 | 上传新表只建 `prepared` 事件、新表 `pending` 不参与出数；登记/查数/交接一律取 active 原表（有专门测试覆盖“待生效期间交接仍用 V1”） | `core.create_table_version`、`tests/test_core.py::test_handover_during_pending_uses_old_table` |
| 10 | 换表生效时所有未交接航次一起按新表出数 | `effect_switch` 先对全部 `open` 航次用新表纯试算，通过后在同一事务内逐趟重算落库、更新 `voyages.table_id`，新表 active、旧表 superseded，事件记录每趟新旧卸货量 | `core.effect_switch` |
| 11 | 有一趟无法换算就退回换表，继续用原表 | 试算发现任一失败即：事件置 `rolled_back` 并记录阻断航次/原因/逐趟校验，新表置 `rolled_back`，**不改动任何航次数据**，active 仍是原表；页面红色提示阻断航次与越界信息 | 同上；`switches.html` 历史明细 |
| 12 | Docker Compose 启动网页，附能试跑换表和交接的样例 | `Dockerfile`（python:3.12-slim + gunicorn）、`docker-compose.yml`（端口 8000、健康检查、数据/样例挂载）、3 份样例 CSV、`scripts/seed_demo.py`、`scripts/selftest_http.py`、`scripts/demo.sh` | 仓库根目录 |
| 13 | 交付前核对改动并自测，写明实现、实测结果、未完成项 | 见本文件；15 个 unittest + 37 项 HTTP E2E 全部通过，关键输出摘录于第四节 | `tests/`、`scripts/selftest_http.py`、`DELIVERY.md` |

## 二、交付物结构

```
/workspace
├── Dockerfile                  # 镜像：装依赖 → 复制 app/scripts/samples → gunicorn 启动
├── docker-compose.yml         # web 服务：8000 端口、METRO_DB、./data 与 ./samples 挂载、healthcheck
├── docker-entrypoint.sh       # 容器入口：确保 /app/data 存在后 exec CMD
├── requirements.txt           # Flask==3.1.3 / gunicorn==27.0.1（实测版本）
├── README.md                  # 操作手册（启动、试跑、口径、页面、CSV 格式、模型、运维）
├── DELIVERY.md                 # 本文件
├── .dockerignore / .gitignore
├── app/
│   ├── __init__.py            # 应用工厂、配置（METRO_DB/SECRET_KEY）、数字格式化过滤器
│   ├── wsgi.py                # gunicorn 入口 app.wsgi:app
│   ├── db.py                  # SQLite 连接、PRAGMA、SCHEMA（6 表 + 部分唯一索引）
│   ├── core.py                # CSV 解析、插值/换算、表版/航次/交接/换表全部业务逻辑（无 Flask 依赖）
│   ├── routes.py              # 11 个页面路由 + /healthz + /api/state
│   ├── templates/             # base/index/tables/table_detail/switches/voyages(_form/detail)/handovers/handover_detail/lookup
│   └── static/style.css       # 自研中文海事风 UI，无外部资源
├── samples/
│   ├── table_v1_base.csv       # V1 底数 2.00–12.00 m / 21 点
│   ├── table_v2_revised.csv    # V2 修订表（同表界，数值上调）→ 成功换表
│   └── table_v3_narrow_bad.csv# V3 窄表 4.00–11.00 m / 8 点 → 触发退回
├── scripts/
│   ├── demo.sh                # 一键：compose up --build → 等健康 → seed --reset → selftest_http
│   ├── seed_demo.py           # 灌入完整样例链路（带断言，失败非零退出）
│   └── selftest_http.py       # 标准库黑盒 E2E（multipart 上传、cookie、37 项断言）
├── tests/
│   ├── test_core.py           # 8 个服务层用例
│   └── test_web.py            # 7 个 Flask test_client 路由用例
└── data/
    └── metrology.db           # 已用 seed 灌入“干净演示态”（V2 生效、V3 退回、001 已交接）；*.db 已 gitignore
```

## 三、实现要点

**计算（`app/core.py`）**

- 插值：按吃水排序后定位相邻点 `D = D1 + (d−d1)(D2−D1)/(d2−d1)`；边界用 1e-9 m 浮点容差，端点取端值，越界抛 `DraftOutOfRange`。
- 换算与扣重严格按需求公式；密度、非货重做正数/非负校验。
- 每个航次两舷结果含 `ok/error` 与全部中间量；批量换表用“纯试算 → 单事务落库”两段式，保证失败时零改动。
- 换表并发/重复准备由服务层检查 + SQLite 部分唯一索引
  `CREATE UNIQUE INDEX ... ON switch_events(status) WHERE status='prepared'` 双重约束。

**可追溯**

- `handovers` 冗余保存表版号与两舷 9 个数值列 + `detail_json`（含公式、密度比、时间、经办人）。
- `switch_events.detail_json` 保存每次换表的逐趟校验结果，以及成功时每趟“旧卸货量→新卸货量”。
- `table_versions.sha256` 记录上传 CSV 指纹；表详情页列出全部表行与引用计数。

**界面**：中文界面、flash 反馈、状态徽章、卸货量高亮、公式条、确认对话框；
所有 POST 走 PRG（表单校验失败回显输入并返回 400）；无外部 CDN/字体依赖。

## 四、实测结果（以下均为本环境真实执行输出）

### 4.1 环境与静态检查

- `Python 3.11.2`；用户态安装 `Flask 3.1.3`、`gunicorn 27.0.1`（与 `requirements.txt` 钉版一致）。
- `python3 -m compileall app scripts tests` → **python compile OK**。
- `bash -n scripts/demo.sh docker-entrypoint.sh` → **shell syntax OK**。
- PyYAML 解析 `docker-compose.yml` → `compose YAML OK`，服务 `web`、端口 `['8000:8000']`、
  `METRO_DB=/app/data/metrology.db`、两个挂载与 healthcheck 均在。
- 本环境**没有 docker / docker-compose 可执行文件与守护进程**（`which docker` 为空），
  因此未能在本机实际 `docker compose build/up`（见第六节未完成项第 1 条）；
  改用与镜像 CMD 完全相同的 gunicorn 命令（`gunicorn -b 127.0.0.1:8000 -w 1 --threads 8 app.wsgi:app`）直跑验证。

### 4.2 自动化单元/路由测试：15/15 通过

命令：`python3 -m unittest discover -s tests`

```
...............
----------------------------------------------------------------------
Ran 15 tests in 2.046s
OK
```

覆盖：样例 CSV 解析（21/21/8 行、表界）、英文表头与 GBK 编码、坏表头/坏行/单行拒绝、
插值中点（10.25→24450）与端点/越界、密度比换算、完整“首表→交接→准备 V2→生效重算→
窄表退回→人工撤回→重复版号拒绝”、越界航次阻断交接与换表、待生效期间交接仍用原表（X-HAND=12,700.00 t）、
全部页面 200、multipart 上传首表生效、交接快照与已交接只读、HTTP 层换表成功/退回、查数 400。

### 4.3 样例播种：断言全部通过（`scripts/seed_demo.py --reset`，退出码 0）

```
[1] 首表生效：V1-2026-BASE，表界 2.00~12.00 m，21 点
[2] 航次 DEMO-2026-001 已交接：卸货量 14,268.68 t，锁定表版 V1-2026-BASE
[3] 已准备换表：V2-2026-REV（事件 #1，待生效；原表仍为 V1）
[4] 航次 DEMO-2026-002 登记并按 V1 查数：卸货量 12,240.00 t（预期 12,240.00）
[5] V2 生效：影响 1 个未交接航次；DEMO-2026-002 12,240.00 → 12,420.00 t（预期 12,420.00）
    已交接 DEMO-2026-001 保持 V1-2026-BASE 快照 14,268.68 t 不变
[6] 已准备窄表 V3-2026-NARROW（表界 4.00~11.00 m，事件 #2）
[7] 航次 DEMO-2026-003 按当前 V2 查数：卸货量 16,704.00 t（预期 16,704.00）
[8] V3 生效校验失败并自动退回：阻断航次 DEMO-2026-003
    原因：吃水 11.20 m 超出水尺表界 [4.00, 11.00] m，按规定拒算
[9] 退回后当前生效表仍为 V2-2026-REV；航次数据未被新表改动
[10] 航次 DEMO-2026-004-OOR 登记后被拒算：吃水 13.20 m 超出水尺表界 [2.00, 12.00] m，按规定拒算
```

关键数值均与独立手算一致（如 002 在 V1：10.25 m 插值 24,450、5.75 m 插值 12,210，
(24450−9350)−(12210−9350)=12,240；V2 对应 24,760/12,340 → 12,420）。

### 4.4 HTTP 端到端自测：37/37 通过（对真实 gunicorn 服务）

命令：`METRO_BASE_URL=http://127.0.0.1:8002 python3 scripts/selftest_http.py`
（另在 8000 端口对同一份最终代码跑过一次，同样 37/37）

```
== 结果：37 通过，0 失败
HTTP 端到端自测全部通过 ✅
```

覆盖：`/healthz`；7 个页面 + 表/航次/交接详情页 200 且含关键文案；
HTTP 登记 `HTTP-HAND-*` 并交接（V2 下 12,890.00 t，快照显示两次排水量 21,060.00 / 8,170.00）；
multipart 上传宽表 → 待生效 → 生效成功（新表切换、未交接航次重算 10,000.00、
样例 002→9,000.00、原拒算的 004 在覆盖表下恢复为 14,400.00、已交接记录仍锁 V2/V1）；
上传窄表生效被拒并自动退回（提示含“换表已退回”与 `DEMO-2026-003`，active 仍为宽表、
无 pending、窄表 `rolled_back`、事件记录阻断航次）；单舷查数 9 m→20,000.00、越界 99 m→400 拒算。

### 4.5 页面与日志抽查

对 `/`、`/tables`、`/switches`、`/voyages`、`/handovers`、`/lookup`、
`/voyages/1..4`、`/handovers/1`、`/tables/2` 逐一请求：**全部 HTTP 200，页面无 Traceback/500 标记**；
gunicorn 日志无异常。另用不设 `METRO_DB` 的方式启动（验证默认路径 `<项目根>/data/metrology.db`），
`/api/state` 正确读到播种库（active=V2-2026-REV，4 航次）。

### 4.6 SQLite 底数直接核查（`data/metrology.db`，即 Compose 挂载库）

```
integrity_check: ok
table_versions:
  1 V1-2026-BASE   superseded     ρ=1.025 界 2.0~12.0 21 点
  2 V2-2026-REV    active         ρ=1.025 界 2.0~12.0 21 点
  3 V3-2026-NARROW rolled_back    ρ=1.025 界 4.0~11.0  8 点
voyages:
  DEMO-2026-001      handed_over  V1-2026-BASE  卸前货净 19080.00  卸后货净 4811.32  → 14268.68
  DEMO-2026-002      open         V2-2026-REV   15410.00 / 2990.00 → 12420.00
  DEMO-2026-003      open         V2-2026-REV   18292.00 / 1588.00 → 16704.00
  DEMO-2026-004-OOR  open         V2-2026-REV   卸前 NULL（拒算）/ 卸后 3460.00
handovers: #1 DEMO-2026-001 @ V1-2026-BASE discharge=14268.68 王交接
switch_events: #1 effective(影响1)  #2 rolled_back(fail=DEMO-2026-003, 开放2趟)
```

## 五、交付前核对与复现命令

改动均在 `/workspace` 工作区（`git status` 显示为新增未跟踪文件；`data/metrology.db`、
`__pycache__` 已被 `.gitignore` 忽略）。建议验收方按以下顺序复现：

```bash
# 方式 A：Docker Compose（交付主路径）
./scripts/demo.sh                 # 构建+启动+播种+37 项 HTTP 自测；完成后访问 http://localhost:8000
./scripts/demo.sh --down         # 停止

# 方式 B：本地 Python（本交付环境即按此验证）
python3 -m pip install -r requirements.txt
python3 -m unittest discover -s tests          # 15/15 OK
python3 scripts/seed_demo.py --reset           # 样例链路（断言全过）
METRO_DB=$PWD/data/metrology.db \
  python3 -m gunicorn -b 0.0.0.0:8000 -w 1 --threads 8 app.wsgi:app &
python3 scripts/selftest_http.py               # 37/37 PASS
```

## 六、未完成项 / 已知限制（如实说明）

1. **未在本环境实际构建/启动 Docker 镜像**：该环境无 docker CLI/守护进程（也无 sudo 安装），
   故 `docker compose up --build` 与 `demo.sh` 的容器段未在这里跑过；
   已完成的替代验证：compose YAML 结构校验、Dockerfile/entrypoint 语法与路径核对、
   用同一 gunicorn 入口在 Python 3.11 直跑并通过全部 HTTP 自测（镜像基础为 python:3.12-slim，
   依赖均为纯 Python/有 wheel 的常用包）。请在装有 Docker 的交付环境首跑 `./scripts/demo.sh` 做最终确认。
2. **无登录鉴权与多用户权限**：按“码头内网班组工具”定位未做账号体系/CSRF 令牌；
   Flask `SECRET_KEY` 支持环境变量覆盖（仅影响 session flash）。若要上生产，请加反向代理鉴权或扩展登录。
3. **未做浏览器视觉/截图回归**：UI 为服务端渲染 + 原生 CSS，已通过全部页面 HTTP 200 与关键文案/数值断言，
   但没有真实浏览器截图比对；不同浏览器下数字格式（千分位、2 位小数）表现一致（服务端格式化）。
4. **规模与分页**：航次列表与表行一次性渲染（样例 21 点/少量航次无压力）；
   若船方表有数百上千行或航次累积过万，建议后续加分页/虚拟滚动与列表筛选（数据层已留索引）。
5. **交接不可撤销**：按“可回查、防篡改”的计量要求，交接后航次只读、无冲销/删除功能；
   制度上的更正需另走冲销或新航次流程（如需要可再加“红冲交接”模块）。
6. **标定密度**：全局默认 1.025 且每张表版可单独登记 `density_cal`，但未做独立的“全局参数设置页”；
   当前需求固定 1.025，已满足。
7. **时间戳**使用运行主机本地时间字符串（容器已设 `TZ=Asia/Shanghai`）；未做 UTC 统一。
8. 测试中的 HTTP 自测会向所连数据库追加 `HTTP-*` 演示数据并执行一次额外换表；
   `demo.sh` 每次用 `seed_demo.py --reset` 重建干净样例库，不受影响。

---

结论：需求中的计算口径、越界拒算、SQLite 底数、表版追溯、交接快照、换表准备/生效批量重算/失败自动退回、
Docker Compose 与可试跑样例均已实现并通过 15 个单元/路由测试 + 37 项 HTTP E2E + 样例全链路断言；
唯一未在本环境执行的是 Docker 镜像的实际构建（环境缺 Docker），其余均为实测通过。

---

# 增量交付：共用吃水零点偏移核查页（2026-12-03）

## 七、需求逐条落实

| # | 需求要点 | 落实情况 | 主要位置 |
|---|---|---|---|
| 1 | 加核查页，选 2～50 个**已交接航次** | `/offset-check` 建批表单只列 `handovers` 记录；服务端强制 2～50（`MIN_VOYAGES/MAX_VOYAGES`），重复勾选按 handover_id 去重且先配对后去重防止与复秤量错位 | `routes.py:offset_check_new`、`offset_check.py` |
| 2 | 逐趟填复秤吨数；填共用吨数容差与待查偏移范围（厘米） | 每行一个复秤输入（勾选才启用）；容差单边非负、范围上下限均为有限厘米且上限>下限，范围限 ±1000cm | 建批表单 + `parse_tolerance/parse_cm/validate_range` |
| 3 | 同一偏移加到每趟卸前、卸后吃水，按各自交接快照的表版、密度、非货物重试算 | `trial_discharge` 把 δ（米）同时加两舷，按快照 `table_id` 读表行，复用 `core.compute_reading` 走插值→密度换算→扣非货→相减，与正式计重同口径 | `offset_check.py:load_check_voyage/trial_discharge` |
| 4 | 任一吃水越界，该偏移就不适用于这趟 | 适用域=表界减两舷原始吃水取交集；域内才试算，越界由 `interpolate_displacement` 抛 `DraftOutOfRange`，该 δ 不计入本趟可行集；页面逐趟显示适用域 | `applicable_domain/voyage_feasible_ranges` |
| 5 | 列出所有航次试算量都在各自复秤容差内的偏移**闭区间**，保留单点和区间之间的空档 | 分段线性精确求解（非采样）：表内吃水点平移到 δ 轴 + 适用域端点 + 范围端点并成全局网格，逐单元解 `r−tol ≤ aδ+b ≤ r+tol`，各趟可行集合求交；输出闭区间集合，区间/单点分型，空档由 `merge/intersect` 的 EPS 判定严格保留 | `build_grid/_linear_roots/voyage_feasible_ranges/intersect_intervals` |
| 6 | 无共同解时，列出暂去掉哪一趟复秤参照就能有解，附各自可行范围 | `run_check` 在共同解为空时逐趟剔除一个参照、对其余航次重判交集，给出每方案 `feasible/ranges/remaining_members`，页面“单趟排查”表展示（含“仍无共同解”） | `run_check.drop_ones`、模板单趟排查卡 |
| 7 | 逐趟改填复秤量后用本批参照重判；输入无效则保留原参照和结果 | `/offset-check/rejudge` 先全量校验+试算，通过才替换会话参照；任一无效直接 flash 并 redirect，会话批次不动（有测试覆盖） | `offset_check_rejudge` |
| 8 | 核查过程只读交接快照 | 引擎仅 SELECT `handovers/table_versions/table_rows/voyages`，无任何 INSERT/UPDATE/DELETE；批次/复秤/参数存 Flask session；测试比对 `/api/state` 前后 handover 全等 | `offset_check.py` 全文 + `test_read_only_does_not_mutate_snapshots` |
| 9 | Docker Compose 启动网页演示 | 未改 compose/Dockerfile（纯 Python/模板/静态文件新增，镜像已 COPY app 目录，无需改构建）；本环境无 docker，用相同 gunicorn 入口直跑验证（见下） | docker-compose.yml 不变 |
| 10 | 完工前核对、试跑断开范围和单趟排查、写明功能/实测/未完成项 | 22 个 unittest + 51 项 HTTP 自测全绿；断开范围与单趟排查均有单元+黑盒+暴力枚举交叉验证；见本章节与第六节 | tests/、scripts/selftest_http.py |

## 八、本次新增/改动文件

```
app/offset_check.py              # 新增：核查领域引擎（约 400 行，无 Flask 依赖，可独立测试）
app/routes.py                    # 改动：+4 个路由（GET 页 / new / rejudge / clear），session 批次
app/templates/offset_check.html  # 新增：建批表单 + 共同解 + 单趟排查 + 逐趟明细 + 重判表单
app/templates/base.html          # 改动：导航栏加“零点核查”
app/templates/index.html         # 改动：仪表盘加核查入口卡
tests/test_offset_check.py       # 新增：4 个引擎用例 + 3 个 Web 用例（共 7 个）
scripts/selftest_http.py         # 改动：+14 项核查黑盒检查（37 → 51）
README.md                        # 改动：页面一览 + 核查专章 + 测试计数
DELIVERY.md                      # 改动：本章节
```
数据库 schema、`core.py` 计算口径、`db.py`、Dockerfile/compose、样例 CSV 均**未改动**。

## 九、实现要点

- **精确而非采样**：Q_i(δ) 是分段线性函数，分界点全部来自表内吃水点（平移到 δ 轴）与适用域端点。
  网格单元内每趟 Q_i 线性，容差不等式退化为一元一次区间求解；网格顶点逐个直接试算。
  已用独立的 0.1mm 步长暴力枚举对随机/锚定/折点三类场景交叉验证，**精确解与枚举零分歧**，
  并校验每个区间外侧紧邻点不可行（空档真实）、锚点必在共同解内。
- **空档保留**：区间合并/交集仅在端点间距 ≤ 1e-9 m（纯浮点容差）时才相接，业务量级的空档不会被填平；
  单点（lo==hi）作为独立段输出，模板用“单点”徽章与区间区分。
- **只读保证**：引擎不接受写库连接操作，路由层也无任何写业务表语句；唯一写操作是 Flask 签名会话 cookie。
- **失败原子性**：建批与重判都先完整试算成功才落会话，任何输入/数据异常都不改变既有参照与上次结果。
- **去重配对**：先按表单位置把 `handover_id` 与同行 `reweigh` 配对，再按 id 去重，避免重复勾选造成错位（该缺陷在自测中发现并已修复+回归）。

## 十、实测结果（本环境真实输出）

### 10.1 单元/路由测试：22/22 通过

```
$ python3 -m unittest discover -s tests
......................
Ran 22 tests in 3.7s
OK
```
新增 7 个用例：δ=0 还原快照且越界偏移抛 `DraftOutOfRange`；两趟可行带断开（空档 11.8cm）交集为空、
tol=0 精确单点、merge 不吞单点；三趟无共同解的单趟排查（剔除矛盾趟 C3 后解覆盖 +5cm，剔除其余仍无解）、
改相容后共同解恢复且 drop_ones 为空；输入校验；网页建批/无效保留/清空/无共同解渲染/只读全等。

### 10.2 HTTP 端到端：51/51 通过

```
$ python3 scripts/selftest_http.py
... 互斥复秤量建批 → 提示不存在共同可行偏移 PASS
... 无共同解 → 出现单趟排查表 PASS
... 单趟排查给出两段方向相反的断开可行范围 PASS
== 结果：51 通过，0 失败
```

### 10.3 人工试跑（断开范围 + 单趟排查，真实页面）

对样例 3 趟交接航次，001/002 复秤锚 +5cm、003 锚 −10cm、容差 5t：
页面显示“**不存在共同可行偏移**”，单趟排查表给出
`剔除 DEMO-2026-003 → 有解（1 段）[+4.18, +5.82] cm`，剔除 001/002 均“仍无共同解”，
与构造预期完全一致；把 003 复秤量改为 +5cm 锚点重判后，共同解恢复为 `[+4.31, +5.69] cm`、单趟排查区块消失。
无效重判（负数/非数字）实测 flash“复秤量输入无效，已保留原参照与上次结果”，原 16,632.00 等参照保持不变。

## 十一、本次增量的未完成项 / 限制

1. **Docker 实际构建仍未在本环境执行**（沿用第六节第 1 条：环境无 docker）；
   本次未改 Dockerfile/compose，新增文件均在已 COPY 的 `app/`、`tests/`、`scripts/` 内，
   已用与容器 CMD 相同的 gunicorn 命令直跑通过全部测试；请在有 Docker 的环境跑 `./scripts/demo.sh` 终验。
2. 核查批次与复秤参照存于**浏览器会话 cookie**（签名不加密），清空或换浏览器即失效，未做服务端持久化——
   这与“核查只读、不留业务数据”的定位一致；若需留存核查报告，可后续加导出/留痕模块。
3. 网格规模随“航次数 × 表行数”线性增长，50 趟 × 数百行表仍为毫秒~十毫秒级；若未来单表破千行且批次常满 50 趟，
   可再做只截取搜索范围邻域表点的剪枝优化。
