# 拉线转接器试配台（Flask + SQLite + Docker Compose）

旧车更换变速手柄后，需要为每一个挡位找到能让后拨准确对准飞轮齿片的
**拉线转接器**。本应用提供一个车间试配页：录入齿片位置、各挡累计拉线量、
转接器位移倍率、容许误差与旋钮调节范围（位移一律 mm），用倍率估算后拨
位置；所有挡位共用同一个旋钮横移量，系统列出每个转接器“让全部挡位误差
都不超限”的横移区间，给出一套调整建议（是否换转接器、调节前后横移量），
并用 SQLite 保存零位实测与装车记录。已确认配置若被最新读数证伪会自动
**暂停交车**；师傅按最新读数重新确认合格配置后才恢复交车。原装车记录
单独存档、只读保留。

## 快速开始（Docker Compose，推荐）

```bash
# 在本目录（含 docker-compose.yml）执行
docker compose up --build
# 浏览器打开
http://localhost:8000
```

- 首次启动自动建表并写入**样车数据**（样车 S-07：7 速、7 个齿片、
  3 个候选转接器、2 条零位实测、1 条已确认装车记录、1 条原装车记录）。
- SQLite 数据库位于宿主机 `./data/fit.db`（容器内 `/data/fit.db`，
  由 compose 挂载），容器重建后实测与装车记录不丢。
- 健康检查：`curl http://localhost:8000/healthz`。
- 停止：`docker compose down`（加 `-v` 不影响 `./data` 挂载目录）。

> 若 8000 端口被占用，改 `docker-compose.yml` 中 `ports` 左侧宿主端口即可。
> 生产/多人使用请通过环境变量 `SECRET_KEY` 设置固定密钥。

## 本地直接运行（无 Docker 时）

需要 Python 3.11+：

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
# 方式 A：gunicorn（与容器内一致的启动命令）
FIT_DB=./data/fit.db .venv/bin/gunicorn --preload --bind 0.0.0.0:8000 \
    --workers 2 app.main:app
# 方式 B：Flask 开发服务器
FIT_DB=./data/fit.db .venv/bin/python -m flask --app app.main run --host 0.0.0.0 --port 8000
```

## 自测

```bash
.venv/bin/pip install pytest        # 仅测试需要
.venv/bin/python -m pytest -q       # 17 个用例：数学区间 + 端到端流程
.venv/bin/python scripts/selftest_scenarios.py   # 三情形演练脚本（20 项核对）
```

测试使用 `tmp_path` 下的独立 SQLite，不污染样车库。

## 数学模型（全部长度单位 mm）

设挡位 `i = 1..N`（按录入顺序）：

- `cog_i`：第 i 挡齿片（飞轮片）的轴向目标位置；
- `pull_i`：新手柄在第 i 挡的**累计**拉线量（相对第 1 挡零位）；
- `r_a`：转接器 `a` 的位移倍率。

旋钮零位时的后拨位置基线：

```
b_{a,i} = r_a × pull_i                 （倍率估算）
若补录了该转接器在旋钮零位的单挡实测 m_{a,i}，则 b_{a,i} = m_{a,i}  （实测替换，最新一条生效）
```

旋钮横移 `x` 对所有挡叠加同一平移：`y_i(x) = b_{a,i} + x`，
误差 `e_i(x) = y_i(x) − cog_i`，合格条件 `|e_i(x)| ≤ tol`。

每挡恰好对准所需的横移 `q_{a,i} = cog_i − b_{a,i}`，于是该挡允许的
旋钮区间为 `[q_i − tol, q_i + tol]`。**所有挡公共可行区间**：

```
L0 = max_i(q_i − tol) = q_max − tol
U0 = min_i(q_i + tol) = q_min + tol
```

再与旋钮物理范围 `[kmin, kmax]` 取交：

```
[L, U] = [max(L0, kmin), min(U0, kmax)]
```

- `L ≤ U` 即存在让每挡都达标的横移区间；
- 倍率是否匹配看所需横移极差 `spread = q_max − q_min`：
  `spread ≤ 2·tol` 才有公共交集（旋钮只能整体平移，救不了倍率发散）；
- 推荐值取最小化最大绝对误差的 minimax 点 `x_opt = (q_max+q_min)/2`
  在可行窗口上的截断 `x_rec = clamp(x_opt, L, U)`。

### 调整建议规则

1. 当前标记为“在装”的转接器可行 → **不换转接器**，把旋钮从
   `x_before`（表单“当前旋钮横移”）调到 `x_after = x_rec`，报告 `Δx` 与方向；
2. 当前在装转接器不可行、但有其他可行转接器 → **建议更换**为对齐质量
   最好（推荐点最大误差最小，并列时离当前旋钮最近）的候选，同样给出
   调节前后横移量；
3. 全部不可行 → 给出逐转接器诊断（倍率极差超限 / 旋钮行程无交集）。

## 车间操作流程（与页面对应）

1. **① 录入**：选择/新建车辆，填各挡齿片位置与累计拉线量、候选转接器
   倍率、容许误差、旋钮范围和当前旋钮横移；可动态增删挡位/转接器行；
   保存即重算。
2. **③ 看区间**：每个转接器一张区间行 + 可展开逐挡明细，标注基线来自
   “倍率估算”还是“实测替换”，绿色区间即合格横移范围。
3. **④ 补测**：对某转接器在旋钮零位实测某一挡后拨位置并录入；该挡估值
   立即被实测替换；系统同时用最新读数复核所有已确认装车记录。
4. **② 出建议**：页面顶部给出唯一一套建议（换不换件、调节前/后 x、Δx、
   预计最大误差）。
5. **确认装车**：点击“师傅确认合格配置并装车”。服务端在提交瞬间用数据库
   中**最新参数与最新实测**逐挡复验；通过才写 `installations` 记录
   （含调节前后量、是否换件、逐挡快照）并恢复/保持可交车；不通过则拒绝。
6. **失准暂停 / 重新确认**：任何补测或参数保存后自动复核；已确认记录若
   超限即置 `paused` 并写 `delivery_events`，交车横幅变红。师傅按建议
   调旋钮或换件后再次确认，生成新的 `confirmed` 记录，交车恢复；旧记录
   与 `original_records` 始终保留。

## 页面与接口

| 路径 | 方法 | 说明 |
| --- | --- | --- |
| `/` | GET | 试配页（录入、区间、建议、补测、最近记录），`?bike_id=` 选车 |
| `/records` | GET | 交车状态、装车记录与快照、全部实测、流转日志、原装车记录 |
| `/healthz` | GET | 健康检查 |
| `/api/bikes/<id>/report` | GET | 全部计算结果与交车状态 JSON（便于脚本/集成） |
| `/bikes` | POST | 新建车辆 |
| `/bikes/<id>/spec` | POST | 保存试配参数（挡位/转接器/容差/旋钮范围/当前 x）并重算复核 |
| `/bikes/<id>/adapters/<aid>/make-current` | POST | 标记当前在装转接器 |
| `/bikes/<id>/measurements` | POST | 补录零位单挡实测 |
| `/bikes/<id>/confirm` | POST | 按最新读数复验并确认装车 |
| `/bikes/<id>/recheck` | POST | 手动按最新读数复核全部已确认配置 |

## SQLite 表

- `bikes` 车辆；`bike_params` 容差/旋钮范围/当前横移；
- `gear_specs` 各挡齿片位置与累计拉线量；`adapters` 候选转接器倍率与在装标记；
- `measurements` 零位单挡实测（追加写，按 `(adapter, gear)` 最大 id 取最新）；
- `original_records` 原装车记录（只追加、页面只读，无删除接口）；
- `installations` 装车确认记录（`confirmed/paused` 状态、调节前后 x、
  `switch_adapter`、JSON 逐挡快照）；
- `delivery_events` 确认/暂停/复核事件流。

数据库路径由环境变量 `FIT_DB` 控制，默认 `<仓库>/data/fit.db`。

## 目录结构

```
app/
  fit.py        # 纯计算：区间交集、实测替换、方案推荐、合格校验
  db.py         # SQLite schema / 连接（WAL、外键、忙等）
  seed.py       # 样车数据 + 并发安全播种
  service.py    # 装载上下文、最新读数复核、确认快照
  main.py       # Flask 路由、表单校验、应用工厂
  templates/    # base / index（试配页）/ records（记录页）
  static/       # style.css / app.js（动态行）
tests/          # pytest：数学单测 + 三情形端到端
scripts/selftest_scenarios.py  # 三情形演练脚本
Dockerfile  docker-compose.yml  requirements.txt  pytest.ini
```

## 设计边界

- 旋钮横移在本模型中按**后拨轴向 mm 的公共平移**建模（题目指定位移用 mm、
  所有挡共用一个横移量）；未把旋钮螺纹圈数/拉线 mm 与后拨 mm 的换算引入，
  如需“拧几圈”可在拿到旋钮螺距后由 `Δx / 螺距` 换算。
- 录入数据需保证挡位顺序一致；系统对非单调的齿片/拉线给出软提示，
  但不强制（坐标方向可能因测量基准不同而反向）。
- 这是车间试配辅助工具，最终装车仍需师傅现场确认限位与变速手感。
