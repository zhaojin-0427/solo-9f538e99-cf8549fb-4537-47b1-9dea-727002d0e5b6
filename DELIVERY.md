# 收尾核对报告：拉线转接器试配台

交付时间：2026-12-05 ｜ 分支：main ｜ 工作区：`/workspace`

## 一、交付物清单

| 文件 | 作用 |
| --- | --- |
| `app/fit.py` | 纯计算引擎：倍率估算、实测替换、公共横移区间交集、minimax 推荐、配置合格校验、调整计划 |
| `app/db.py` | SQLite schema 与连接（外键、WAL、busy_timeout） |
| `app/seed.py` | 样车数据播种（并发安全 `BEGIN IMMEDIATE`） |
| `app/service.py` | 上下文装载、最新读数映射、失准自动暂停复核、确认快照 |
| `app/main.py` | Flask 应用工厂、全部路由、表单解析与服务端校验、JSON 报告接口 |
| `app/templates/base.html`、`index.html`、`records.html` | 试配页与记录页（中文车间 UI） |
| `app/static/style.css`、`app/static/app.js` | 样式与动态增删挡位/转接器行 |
| `tests/test_fit_math.py`（10 例）、`tests/test_workflow.py`（7 例）、`tests/conftest.py` | pytest 套件，每例独立临时 SQLite |
| `scripts/selftest_scenarios.py` | 三情形端到端演练脚本（20 项核对） |
| `Dockerfile`、`docker-compose.yml`、`.dockerignore`、`requirements.txt` | 容器化启动（`docker compose up --build` → :8000） |
| `pytest.ini`、`.gitignore`、`data/.gitkeep`、`README.md` | 测试配置、忽略规则、数据卷目录、使用文档 |

## 二、已实现（对照需求逐条）

1. **Flask 试配页** `/`：车辆切换/新建；参数表单覆盖
   齿片位置、各挡累计拉线量、转接器位移倍率、容许误差、旋钮调节范围
   （最小/最大）、当前旋钮横移；所有输入与展示均标注 **mm**，支持动态
   增删挡位行与转接器行，服务端严格校验（非数字、容差≤0、范围颠倒、
   倍率≤0、重名、越界挡位等），校验失败回显输入且不落库。
2. **倍率估算 + 共用旋钮**：零位基线 `b_i = r × pull_i`；同一转接器的
   所有挡叠加同一个旋钮横移 `x`，误差 `b_i+x−cog_i`。
3. **各转接器横移区间**：逐转接器输出每挡 `q_i=cog_i−b_i`、所需横移
   极差、理论交集 `[q_max−tol, q_min+tol]`、与旋钮范围取交后的
   **可行区间** `[L,U]`、推荐 `x_rec` 与推荐点最大误差；页面有汇总表
   和可展开的逐挡明细（标注“倍率估算/实测替换”），另有
   `GET /api/bikes/<id>/report` JSON。
4. **补录实测替换估值**：`POST /bikes/<id>/measurements` 录入
   “某转接器 + 某挡位 + 旋钮零位实测后拨位置”（含时间/备注）；
   同一 `(adapter, gear)` 按最大 id 取最新，计算时该挡直接用实测替换
   倍率估值；实测历史全部保留在 `measurements` 表。
5. **确认以最新读数为准**：`POST /bikes/<id>/confirm` 在提交瞬间用
   库内最新参数与最新实测重新逐挡校验，越限即拒绝、不写记录；通过才
   写 `installations`（含调节前 x、确认 x、容差/范围、是否换件、
   逐挡快照 JSON、确认人）。
6. **失准暂停交车**：补测、保存试配参数、手动复核都会调用
   `reevaluate_bike()`；任何 `confirmed` 记录在最新读数下出现超限即
   置 `paused`，写入中文原因（如“第 4 挡误差 +4.40mm（偏 + 方向，
   限 ±0.80mm）”）与 `delivery_events`；试配页/记录页红色横幅与
   记录状态同步。
7. **原装车记录照留**：`original_records` 表随样车写入换手柄前的原车
   配置 JSON；记录页只读展示，全应用没有任何编辑/删除该表的路由或代码；
   测试断言暂停流程后原装记录仍在、内容未变。
8. **一套调整建议**：`build_plan()` 先看当前在装转接器是否可行——可行
   则“不换转接器、只调旋钮”；不可行而其他转接器可行则选对齐质量最优者
   并标“建议更换转接器”；都不可行给出倍率极差/旋钮行程两类诊断。
   建议卡明示**是否换转接器、调节前横移量、调节后横移量、Δx 与方向、
   预计最大误差**，并带一键确认表单。
9. **重新确认才恢复交车**：交车状态以该车**最新一条**装车记录为准；
   暂停后师傅按建议调旋钮或换件再次确认会新增 `confirmed` 记录，状态
   自动恢复“可交车”；旧 `paused` 记录与事件全部保留。
10. **SQLite 持久化 + 样车数据**：7 速样车（齿片 0…31.2mm 间距 5.2、
    累计拉线 0…15.6mm 步长 2.6，正确倍率 2.00），候选 AD-200(2.00，
    在装)、AD-185(1.85)、AD-210(2.10)，2 条 AD-200 零位实测
    （5.35/25.80，小偏差仍合格），1 条已确认 AD-200@0 装车记录与
    事件，1 条原装车记录。
11. **Docker Compose**：`Dockerfile`（python:3.12-slim、Flask 3.0.3、
    gunicorn 23、非 root 无关、内置 urllib 健康检查、`--preload`）、
    `docker-compose.yml`（8000 端口、`./data:/data` 卷、`FIT_DB=/data/fit.db`、
    健康检查、restart 策略）。

## 三、已验证（本环境实际执行）

运行环境：Linux，Python 3.11 独立 venv（`/tmp/fitvenv`），依赖按
`requirements.txt` 对齐为 **Flask 3.0.3 / Werkzeug 3.1.9 / Jinja2 3.1.6 /
gunicorn 23.0.0**；本沙箱**没有 docker CLI 与 daemon**（详见待补）。

1. **单元 + 端到端测试：`17 passed`**
   - `tests/test_fit_math.py` 10 例：精确倍率区间、低倍率极差超限、
     实测替换、旋钮范围截断、逐挡违规校验、建议优先当前件与前后量、
     当前件不可行时建议换件、**调旋钮抵消系统零位偏移**、
     **换新倍率正确的转接器修正失准**、无方案诊断。
   - `tests/test_workflow.py` 7 例：样车健康且原装记录保留；
     **补测第 4 挡 20.00mm 使记录 #1 自动 paused（+4.40mm）**；
     **7 挡系统性 +1.2mm 偏移下 x=0 确认被拒、x=−1.20 重新确认生成
     #2 并恢复交车、旧记录留 paused**；
     **旧 AD-200 实测斜率 1.80 失准 → 录入新件 AD-200R(2.00) →
     建议“更换转接器” → 确认新件（switch=1）恢复交车**；
     表单 400 校验不落库；合法保存后建议前后量正确；非法挡位拒绝补测。
   - 复现：`/tmp/fitvenv/bin/python -m pytest -q` → `17 passed`。
2. **三情形演练脚本：20 项核对全部通过**
   `/tmp/fitvenv/bin/python scripts/selftest_scenarios.py`，输出含
   情形 A（失准暂停）、B（调旋钮 −1.20 修正+拒绝旧设置+重新确认）、
   C（换 AD-200R 修正+换件标记+历史保留）的逐条 ✅。
3. **真实 WSGI 冒烟（与容器同一启动命令）**：
   `gunicorn --preload --bind 0.0.0.0:8000 --workers 2 app.main:app`
   （gunicorn 23.0.0、Flask 3.0.3）下 `/healthz` → `{"ok":true}`、
   `/` 与 `/records` 均 HTTP 200（31KB/10KB 渲染）、
   `/api/bikes/1/report` 返回 3 个转接器区间与计划；
   另在 8001 临时库用真实 HTTP POST 走通“补测→302→API paused→
   记录页显示 +4.40mm 原因→recheck 302”。
4. **首次启动播种并发验证**：删除全新 DB 后分别以
   `--preload -w2`（Docker CMD 形态）和无 preload `-w3` 启动，
   两库均恰好 `bikes=1 / gears=7 / adapters=3 / installations=1 /
   measurements=2 / original_records=1`，gunicorn 日志无
   traceback/locked（`BEGIN IMMEDIATE` + WAL 生效）。
5. **配置与编译核对**：`docker-compose.yml` 经 PyYAML 解析通过
   （服务/端口/卷/构建上下文正确）；Dockerfile `COPY` 源 `app/`、
   `requirements.txt` 存在；`python -m compileall app scripts tests` 通过。
6. 收尾已删除本地验证产生的 `data/fit.db*` 与 `__pycache__/.pytest_cache`，
   交付目录仅保留 `data/.gitkeep`；下次启动（含容器）会重新播种样车。

## 四、待补 / 限制（如实说明）

1. **未在本机实际执行 `docker compose up --build`**：该沙箱无
   `docker`/`docker-compose` 二进制、无 `/var/run/docker.sock`、无 root，
   也无 podman/nerdctl。已用与 Dockerfile 相同的 Python 依赖版本和
   gunicorn 命令在宿主机完成等价验证，compose YAML 与 Dockerfile 经静态
   核对；请在有 Docker 的环境执行 `docker compose up --build` 做最终
   镜像构建与浏览器走查（预期 `http://localhost:8000` 打开样车试配页）。
2. **未做真实浏览器人工点击走查**：页面经 Flask 测试客户端（含表单 POST、
   跟随重定向、flash）与 gunicorn 实际渲染验证；`app.js` 的动态增删行
   为渐进增强，未在多浏览器手工验证（无浏览器环境）。
3. 模型按题目约定把旋钮作用抽象为**后拨轴向 mm 的公共平移**，未换算
   旋钮螺纹圈数/拉线 mm；如车间需要“拧几圈”，可按实测螺距用
   `Δx / 螺距` 扩展（数据结构已预留 `x_before/x_after`）。
4. 目前为单机车间工具：无登录/多用户权限、无工单打印/PDF、无数据库
   自动备份与多车批量导入；`SECRET_KEY` 在 compose 中有本地默认值，
   正式部署请通过环境变量覆盖并建议定期备份 `./data/fit.db`。
5. Git 改动**尚未提交**（按约定仅在用户要求时提交）；当前所有文件在
   `main` 工作区为未跟踪状态，需要的话可按规范创建提交
   （提交信息末尾会附 Co-Authored-By 行）。

## 五、建议的最终验收操作（在有 Docker 的机器上）

```bash
cd /workspace
docker compose up --build        # 浏览器打开 http://localhost:8000
# 测试在宿主机虚拟环境运行（镜像按 .dockerignore 不含 tests/）：
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
.venv/bin/python -m pytest -q
.venv/bin/python scripts/selftest_scenarios.py
```

页面上可直接复现业务闭环：在④补录里把“AD-200 标准比 / 第 4 挡 /
20.00mm”提交 → 顶部交车横幅变红“暂停交车”；再按②建议把旋钮调到
推荐值并点“师傅确认合格配置并装车”→ 跳转记录页可见新记录 #2 为
“合格 · 可交车”，记录 #1 保留“暂停交车”。
