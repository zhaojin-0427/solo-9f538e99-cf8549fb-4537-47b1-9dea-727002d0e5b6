# 收尾核对报告：拉线转接器试配台（交车复核并发修复）

交付时间：2026-12-05 ｜ 分支：main ｜ 工作区：`/workspace`

本次针对“一位师傅确认装车、另一位同时给同一辆车补测，超差配置有时被标成
可交车；复核没做完就停机、重启后误判”的问题，重做了交车复核的事务与
一致性设计。沿用原 SQLite 库（含旧库自动迁移）、Docker Compose 启动方式
与网页演示形态。

## 一、问题根因（修复前）

1. **补测与确认交叠误判**：写库 `commit()` 与后续复核分散在多个独立事务里。
   确认请求先按旧数据校验通过，期间另一连接的补测先提交，确认未在同一
   事务内重读最新值就写入 `confirmed` —— 超差配置被标成可交车。
2. **复核中断 / 重启误判**：复核的多次 UPDATE/INSERT 与触发它的写入不在
   同一原子事务，进程中途终止留下半成品；重启后也没有恢复机制。
3. **读侧无一致时点**：试配页/记录页/报告接口内多次 SELECT 各自独立，
   可能把 A 时点的试配数据与 B 时点的交车状态拼在同一响应里。

## 二、实际修复（对照本次需求逐条）

| 需求 | 修复实现 |
| --- | --- |
| 补测/改参数使已确认配置超差时暂停交车，留存当时逐挡快照 | 复核仍在写事务内进行；暂停时新增 `installations.pause_snapshot_json`，保存“当时最新读数 + 原确认旋钮设定”的逐挡基线/来源/误差/合格标志，与 `paused` 状态、暂停原因、`delivery_events` 同一事务写入；记录页可展开暂停快照 |
| 新值、复核后的交车状态、流转记录一起生效 | 所有写路由（补测、参数保存、在装切换、确认、手动复核）统一在 `db.write_tx`（`BEGIN IMMEDIATE`）单事务内完成“写新值 → 复核 → 状态 → 快照 → 事件 → 版本号”，要么全可见要么全回滚 |
| 复核失败或中途重启，沿用上一份完整结果 | 连接关闭隐式事务（`isolation_level=None`）+ 显式事务；异常/进程终止时未提交事务整体回滚，库内始终是上一份完整结果。启动时 `service.recover_pending_rechecks()` 做幂等恢复复核，只对新发现的失准写暂停与事件，合格记录不动、不重复留痕 |
| 确认时用同一组最新数据校验并留逐挡快照，超限退回 | `service.confirm_installation` 在写事务内先 `SELECT` 车辆行加锁，再用事务内最新参数/齿片/拉线/最新实测逐挡复验；超限抛 `ConfirmationRejected`，事务回滚、不写任何记录；通过才写带逐挡快照的 `installations` 与 `confirmed` 事件 |
| 确认期间同车新值先保存：可用新值复验原设定，也可刷新后再确认 | 新增 `bike_data_versions` 版本表，每次试配数据变更在同事务 +1；确认表单携带页面版本，落后时返回 302 引导页（不写入），提供“用最新读数复验该设定（`use_latest=1`）”与“刷新页面后再确认”两个按钮；用新值复验仍超限则拒绝 |
| 试配页、记录页、报告接口每次给出同一时点的数据与状态 | 三个读出口统一在 `db.snapshot_read`（`BEGIN` 快照事务）内装载，记录页的全量明细也在同一快照事务读取；响应中带 `data_version`，页面显示 v 号 |
| 沿用原 SQLite 库 | 表结构保留，`init_db` 增加幂等迁移：`ALTER TABLE` 补 `pause_snapshot_json` 列、建 `bike_data_versions` 并为旧车辆补 v1；已在旧库副本上验证数据零丢失 |
| Docker Compose 启动、网页演示 | `Dockerfile`/`docker-compose.yml` 不变（gunicorn `--preload -w2` + `./data:/data` 卷）；WAL + `busy_timeout=10000` 支撑多 worker |

### 改动文件

- `app/db.py`：显式事务连接（`isolation_level=None`）、`write_tx` /
  `snapshot_read` 上下文、schema 新增版本表与暂停快照列、旧库迁移、
  teardown 兜底回滚。
- `app/service.py`：版本号读写、暂停/确认两套逐挡快照、`reevaluate_bike`
  改为不自行 commit（事务内复用）、`confirm_installation` 单事务确认与
  `StaleDataError`/`ConfirmationRejected`、`recover_pending_rechecks`
  启动恢复、测试钩子 `HOOKS`（生产空操作）。
- `app/main.py`：全部路由按“快照读 / 单写事务”重划事务边界；确认路由
  处理版本落后与复验拒绝；应用工厂启动时调用恢复。
- `app/seed.py`：样车初始化写入 v1 版本行；播种事务可嵌套复用。
- `app/templates/index.html`、`records.html`、`static/style.css`：
  版本号展示、版本冲突提示条与“用最新复验/刷新”按钮、暂停快照展开。
- `tests/test_concurrency_recovery.py`（新增 12 例）、
  `scripts/selftest_scenarios.py`（扩成六情形 35 项核对）、README/本文档。

## 三、已验证（本环境实际执行）

运行环境：Linux，Python 3.11.2，SQLite 3.40.1，依赖按 `requirements.txt`
安装为 **Flask 3.0.3 / gunicorn 23.0.0**（另装 pytest）。本沙箱**没有
docker CLI/daemon**（见待补）。

1. **pytest：29 passed，连跑 5 轮全绿无抖动**
   - 原 17 例（数学 10 + 工作流 7）全部保持通过；
   - 新增 12 例覆盖：正常确认基线；**补测与确认双向交叠**（确认持锁时
     补测等待、补测持锁时确认等待）；读侧在写事务打开期间只读到旧完整
     快照；试配页/记录页/API 同一时点；**版本落后拒绝并可用新值复验**
     （合格放行 / 超差仍拒）；**复核中断事务回滚沿用旧结果**；
     **重启恢复补齐且幂等**；暂停状态/快照/事件/版本同事务生效；
     手动复核留事件。
   - 复现：`python3 -m pytest -q`。
2. **六情形演练脚本：35 项核对全部通过**
   `python3 scripts/selftest_scenarios.py`，含情形 D（确定性交叠，验证
   超差配置不会被标可交车）、E（版本冲突两段式）、F（中断回滚 + 重启恢复）。
3. **真实 gunicorn WSGI 冒烟（与 Dockerfile 同一启动命令，2 worker）**
   `gunicorn --preload --bind 0.0.0.0:8011 --workers 2 app.main:app`：
   - `/healthz` 200；`/`、`/records` 200；报告接口返回版本与状态；
   - 真实 HTTP 走通“合格补测 → 确认 #2 → 超差补测 → 暂停（暂停快照
     第 4 挡误差 +4.40、within_tolerance=false）→ 旧版本确认 302 引导 →
     use_latest 复验被拒且不增记录 → 手动复核”；
   - 杀进程重启后状态完整保留、事件不重复、日志无 traceback/locked。
4. **并发压力**：
   - 直接 SQLite 层 8 线程 40 个混合读写事务，全部成功，每次提交后核对
     “所有 confirmed 记录在最新读数下逐挡合格”不变式成立，版本准确到 v41；
   - HTTP 层对双 worker 打 20 写 + 20 读并发，全部 200/302，gunicorn 日志
     0 个 locked/OperationalError。
5. **旧库迁移**：把修复前的 `data/fit.db` 复制到临时路径用新应用打开，
   新列/版本表补齐、版本 v1、原确认记录与事件原样保留。
6. `python -m compileall app scripts tests` 通过；已清理 `__pycache__`、
   `.pytest_cache` 等本地产物。

## 四、待补 / 限制（如实说明）

1. **未在本机实际执行 `docker compose up --build`**：沙箱无
   `docker`/`docker-compose`/daemon、无 root。已用与 Dockerfile 完全一致的
   Python 依赖版本与 gunicorn 命令（含 `--preload -w2`）在宿主机完成等价
   验证，compose YAML 与 Dockerfile 未改动且经静态核对；请在有 Docker 的
   环境执行 `docker compose up --build` 做最终镜像构建与浏览器走查
   （预期 `http://localhost:8000` 打开样车试配页，旧 `./data/fit.db` 会
   自动迁移）。
2. **未做真实浏览器人工点击**：页面经 Flask 测试客户端（含表单 POST、
   跟随重定向、flash、302 引导）与 gunicorn 实际渲染验证；`app.js` 动态
   增删行为渐进增强，未在多浏览器手工验证。
3. 并发测试通过数据库线程/多 worker 进程 + 确定性事务钩子制造交叠，
   覆盖了 SQLite 层的串行化语义；车间真实双人同时点击的端到端 UI 演练
   建议在 Docker 环境补一次。
4. 模型仍把旋钮作用抽象为后拨轴向 mm 的公共平移，未换算旋钮螺纹圈数；
   无登录/多用户权限、无工单 PDF、无数据库自动备份（沿用上版边界）。
5. Git 改动**尚未提交**（按约定仅在用户要求时提交）；`data/fit.db` 在
   `.gitignore` 中，当前工作区副本已被自动迁移为新 schema（样车数据完好）。

## 五、建议的最终验收操作（在有 Docker 的机器上）

```bash
cd /workspace
docker compose up --build        # 浏览器打开 http://localhost:8000
# 测试在宿主机虚拟环境运行（镜像按 .dockerignore 不含 tests/）：
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
.venv/bin/python -m pytest -q                                   # 期望 29 passed
.venv/bin/python scripts/selftest_scenarios.py                  # 期望 35 项通过
```

页面复现业务闭环：④补录把“AD-200 标准比 / 第 4 挡 / 20.00mm”提交 →
横幅变红“已暂停交车”，记录页可展开**暂停时逐挡快照**；在两个浏览器窗口
分别打开确认与补测、先后提交，可观察版本冲突提示与“用最新读数复验/
刷新后再确认”；调旋钮到推荐值后确认生成新 `confirmed` 记录恢复交车，
旧 `paused` 记录与原装车记录均保留。
