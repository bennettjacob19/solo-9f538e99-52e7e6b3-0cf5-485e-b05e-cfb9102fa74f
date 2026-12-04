# 崩溃转储归档台（Crash Dump Archive）

服务反复崩溃时，值班员需要**每个服务 / 构建号的第一份完整转储**。本项目是一个 Flask 归档页：

- 内置两个服务样例：`pay-gateway`（支付网关）、`auth-core`（认证服务），Compose 启动时自动播种各一份 128 KiB 样例转储；
- 网页支持**多个上报并行**：先报**总长度 + SHA-256**，再**分段发送**；每个任务可**暂停 / 继续 / 重试 / 断开**；
- 按 `服务 + 构建号` 归档，只交付**核验通过的首份**；同组其余核验通过件登记为**重复**并在页面展示，载荷即弃；
- 值班员**下载**并显式**确认取走**后删除载荷、释放档案空间（记录保留，作为重复判定依据）；
- 正文容量上限 `BODY_QUOTA_BYTES`，**归档实存与在途暂存共用额度**；分段写入即占额度，**断开 / 超时回收 / 校验失败**时归还未入档空间；
- 额度不足可在**开传预检**或**接收分段途中**被退回；页面分开显示**实存字节**与**预留字节**及可用量；
- 一份慢传停在半途时，其已收分段占用预留；另一服务的上报只要额度足够即可先核验入档。

技术栈：Flask 3 + SQLite（WAL，账本）+ 本地文件载荷 + 原生 JS（无构建步骤）+ Gunicorn + Docker Compose。

---

## 1. 用 Docker Compose 启动（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- 端口映射 `8000:8000`，数据落在命名卷 `crash-dump-archive-data`（容器内 `/data`）；
- 首次启动入口脚本会执行 `python -m app.seed`，幂等播种两个内置服务的样例转储；
- 健康检查：`GET /healthz`（Compose healthcheck 与编排已配置）；
- 停止：`docker compose down`（加 `-v` 会删除数据卷）。

调整容量上限等参数见 [`docker-compose.yml`](docker-compose.yml) 的 `environment`：

| 变量 | 默认（compose） | 说明 |
| --- | --- | --- |
| `BODY_QUOTA_BYTES` | `268435456`（256 MiB） | 正文容量上限，实存 + 暂存共用 |
| `DATA_DIR` | `/data` | 账本、归档、暂存根目录 |
| `DEFAULT_CHUNK_SIZE` | `524288`（512 KiB） | 初始化未指定分段大小时的默认值 |
| `MAX_CHUNK_BYTES` | `8388608`（8 MiB） | 单段硬上限 |
| `UPLOAD_STALE_SECONDS` | `300` | 会话多久无分段/心跳即被回收 |
| `REAPER_INTERVAL_SECONDS` | `20` | 后台回收线程扫描间隔 |
| `SEED_SAMPLES` | `1` | 启动是否播种内置样例；小额度时样例自动缩小，播种失败也不阻止启动 |

`BODY_QUOTA_BYTES` 与 `SEED_SAMPLES` 在 compose 中用 `${VAR:-默认}` 写法，可由宿主环境覆盖。

> 演练小额度场景（与 `scripts/e2e_check.py quota` 的算术配套，需空数据且不播种）：
>
> ```bash
> BODY_QUOTA_BYTES=100000 SEED_SAMPLES=0 docker compose up --build
> python scripts/e2e_check.py quota --base http://localhost:8000
> ```
>
> 可复现“慢传半途占位 → 跨服务先入档 → 途中退回 → 取走恢复”。
> 仓库自带的 `bash scripts/verify.sh` 会在本机用 gunicorn 自动跑完整套（含 100KB 额度服务）。

## 2. 本地直接运行（无 Docker 时）

需要 Python 3.11+ 与 `pip install -r requirements.txt`：

```bash
export DATA_DIR=/tmp/archive-data
export BODY_QUOTA_BYTES=268435456
python -m app.seed            # 可选：播种两个内置服务样例
python -m app.wsgi            # Flask 开发服务器，0.0.0.0:8000（threaded）
# 或生产式：
gunicorn -w 1 -k gthread --threads 16 -b 127.0.0.1:8000 app.wsgi:app
```

> 单 worker + 多线程是有意为之：进程内 `RLock` + SQLite `BEGIN IMMEDIATE` 共同保证额度与“首份抢占”的串行正确性；
> 横向多副本需要共享存储并改造部署，见“待完成项”。

## 3. 页面怎么用

1. 顶部额度卡：**容量上限 / 实存字节 / 预留字节 / 可用**，下方双色占用条（绿=实存，橙=预留/暂存）。
2. 新建上报：
   - 服务可从 `pay-gateway`、`auth-core` 两个内置样例中选（也可输入合法自定义标识）；构建号带常用候选，或点“生成唯一号”；
   - 来源二选一：**选择本机转储文件**，或**浏览器内生成样例转储**（可选 256 KiB–16 MiB，用 Web Crypto 计算 SHA-256；
     非安全上下文下自动切换到内置纯 JS SHA-256，已用 Node 对照标准向量验证）；
   - 可选分段大小与“段间延迟”（模拟慢链路，便于演练暂停/中断）；可填值班员姓名。
3. **加入并行上传**：每点一次生成一张独立任务卡，多张卡同时传输；卡片实时显示进度、段序号、哈希、状态徽标。
   - **⏸ 暂停**：停止发段，已收分段保留并继续占预留；**▶ 继续**从首个缺失段对齐发送（重传同段幂等）；
   - **■ 断开（归还空间）**：调用 abort，服务端删除暂存并立即释放额度；
   - 额度/网络错误时出现 **↻ 重试发送**（先与服务端对齐 `next_seq`）。
4. **⚡ 同组交错双发**：一键构造同服务、同构建、等长但内容不同的两份样例（64 KiB 段 + 短延迟），
   两个任务真正并发，竞争同一组首份名额——结束后一张“★ 已归档首份”，一张“重复件”。
5. 归档区按组展示：首份卡有 **⬇ 下载转储** 与 **✓ 确认取走并释放空间**（二次确认；确认后载荷删除、实存额度下降、状态变“已取走”）；
   同组重复件以紫色行列出 SHA、大小、时间、上报人，标注“不交付”。页面每 3 秒自动刷新（可关），另有 15 秒心跳保活。

## 4. 上传协议（HTTP API）

所有请求/响应均为 JSON（分段接口的请求体是 `application/octet-stream` 原始字节）。

| 方法与路径 | 作用 |
| --- | --- |
| `GET /` | 归档页 |
| `GET /healthz` | 健康检查 + 额度快照 |
| `GET /api/services` | 两个内置服务目录 |
| `GET /api/quota` | 额度账本快照 |
| `GET /api/archive` | 分组归档（canonical + duplicates）+ 额度 |
| `POST /api/uploads` | 开传：`{service, build, size, sha256, chunk_size?, reporter?, note?}` → `201 {upload_id, chunk_count, next_seq:0, quota}`；额度预检失败 `413 quota_exceeded` |
| `POST /api/uploads/{id}/chunks/{seq}` | 发送第 `seq` 段（从 0 开始，定长 `chunk_size`，末段较短）；返回最新状态；同序号同长度幂等；中途超额 `413 quota_exceeded`（带 `stage:"chunk"` 与额度快照） |
| `GET /api/uploads/{id}` | 会话状态：`received_bytes / received_seqs / missing_seqs / next_seq / status` |
| `POST /api/uploads/{id}/complete` | 拼装 → 校验长度与 SHA-256 → 抢占组首份；`200 {result:"archived"|"duplicate", dump, quota}`；缺段 `409 chunks_missing`；哈希不符 `422 verify_failed`（暂存释放） |
| `POST /api/uploads/{id}/pause` / `/resume` / `/heartbeat` | 暂停 / 继续 / 心跳 |
| `POST /api/uploads/{id}/abort` | 主动断开，删除暂存、归还额度（幂等） |
| `GET /api/dumps/{id}/download` | 仅 `state=archived` 的首份可下载；响应头带 `X-SHA256`；重复件 `409`，已取走 `410` |
| `POST /api/dumps/{id}/pickup` | 确认取走：删除载荷、`state=picked`、释放实存（幂等） |

错误体统一为 `{"error": <code>, "message": ..., ...额外字段}`；额度错误额外平铺 `quota` 与 `details`（含 `stage:"init"|"chunk"`、`seq`、`incoming_bytes`、上限等），方便值班页与脚本判断。

### 存储布局

```
$DATA_DIR/
  archive.db                 # SQLite 账本（uploads/chunks/groups/dumps）
  archive/<service>/<build>/<dump_id>.dump   # 仅首份赢家的载荷
  staging/<upload_id>/parts/<seq:08d>.part  # 已收分段
  staging/<upload_id>/assembled.bin          # 核验拼装临时文件
```

服务/构建标识只允许 `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`，路径拼接无穿越风险。

## 5. 额度模型（关键语义）

```
limit_bytes   = BODY_QUOTA_BYTES
stored_bytes  = Σ dumps.size  WHERE state='archived'   # 已核验且仍在档案区待取走的首份
reserved_bytes= Σ uploads.received_bytes WHERE status IN ('active','paused')  # 在途暂存实际字节
used          = stored + reserved
available     = limit - used
```

- **开传准入**：`stored + reserved + 本次声明 size <= limit`，否则 `413`（“开传退回”）。
  这样一份明显装不下的报告在报备阶段就被拒绝。
- **逐段复核**：每段写入前校验 `stored + reserved(含本会话已收) + 本段长度 <= limit`，否则 `413` 且该段不落盘（“接收途中退回”）；
  会话与已收段保留，可暂停、重试（等其他会话断开/取走释放空间）或断开。
- **完成时**：核验通过且赢得组槽位 → 分段拼装文件原子移动到归档区，会话转 `archived`、dump 行 `archived`：
  字节从 `reserved` 转入 `stored`，**总占用不变**；
  判定重复 / 核验失败 → 删除拼装与分段，会话转 `duplicate`/`failed`，`reserved` 释放。
- **断开 / 超时**：abort 或 reaper（`UPLOAD_STALE_SECONDS` 无活动且无心跳）删除整个暂存目录并清账，`reserved` 归零。
- **确认取走**：删除归档载荷，dump 转 `picked`，`stored` 下降；组的 `canonical_dump_id` 永久指向首份记录，
  因此取走之后同构建的新核验件仍判为**重复**（首份不可变，符合“每个构建的首份”语义）。

该模型精确支撑题目中的交错场景：慢传 A 停在半途只占已收字节；另一服务 B 的报告在 `available` 内即可先完成入档；
若 A 继续发送导致总额超限，会在某一段被中途退回，待 B 被取走释放后 A 可重试完成（测试与演练均已复现）。

## 6. 测试与实测

### 自动化测试（15 项，全部通过）

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -q
# 15 passed
```

`tests/test_archive.py` 用 Flask test client + 临时目录 + 小额度账本，覆盖：
页面/目录/健康检查、非法标识与哈希、**开传额度退回**、完整上传→下载（字节+SHA 头）→确认取走释放→410、
**同组交错多线程竞争（Barrier 分段级并发）首份胜出/重复/拒绝下载**、暂停/继续/幂等重传/缺段对齐、
**断开归还暂存**、**100KB 额度下跨服务优先入档 + seq6 途中 413 + 取走 B 后 A 重试入档 + 开传再拒**、
SHA-256 不符释放、缺段完成拒绝、reaper 超时回收、超大段、取走后再报仍重复、种子幂等。

### 一键端到端核对（真实 gunicorn + HTTP）

```bash
bash scripts/verify.sh /path/to/venv/bin/python
```

脚本会：跑 pytest → 播种并在 `127.0.0.1:8011` 起 256MiB 服务跑 `scripts/e2e_check.py core`（同组交错 + 半途断开）
与 `seedcheck` → 在 `:8012` 起 `BODY_QUOTA_BYTES=100000` 服务跑 `quota` 场景 → 校验 compose YAML。

本次交付前在构建沙箱中的实测结果（Python 3.11.2 + Flask 3.1.3 + gunicorn 27，venv）：

```
pytest        : PASS  (15 passed in ~0.5s)
e2e core      : PASS  (核心场景 16/16)
                - 同组交错：两份 300KiB 等长异内容、10 段 Barrier 并发；
                  A=duplicate / B=archived；canonical SHA 与赢家一致；下载 300000 字节逐位一致；重复件 409
                - 半途断开：1.5MiB/64KiB，发 8 段（524288B）后 abort；
                  中途 reserved=524288 → 断开后 reserved=0；迟到分段 409
e2e seedcheck : PASS  (6/6) 两个内置组各 128KiB，下载字节与 SHA-256 一致
e2e quota     : PASS  (16/16)
                - 上限 100000；A(pay-gateway,80k/10段) 发 5 段停在 50k 并暂停
                - B(auth-core,40k) 准入 90k 通过并先归档：stored=40k reserved=50k available=10k
                - A 续发 seq5 后占用 100k 接受；seq6 收到 413 quota_exceeded(stage=chunk, seq=6, used=100000)
                - A 保留 60k；取走 B → stored=0；重试 seq6/seq7 → A 归档 stored=80k
                - 200k 新声明开传即 413(stage=init)
compose yaml  : PASS
```

### 浏览器 DOM 级冒烟（jsdom，15/15 通过）

用 jsdom 加载真实 `/` 页面并执行 `static/app.js`（注入 fetch/WebCrypto），模拟真实点击：
样例上传 256KiB 走 Web Crypto→4 段→归档→额度/归档渲染；4MiB 慢传暂停（服务端 reserved=524288）→断开（reserved 归 0）；
“同组交错双发”按钮产生两张并发卡片，服务端恰为 1 canonical + 1 duplicate，卡片终态正确。
内置 `static/sha256.js` 另用 Node `crypto` 对照 13 种长度（含 0/55/56/64 边界）与 `abc` 标准向量，全部一致。

> 复现 jsdom 冒烟需要 `npm i jsdom@24` 于临时目录并运行驱动（驱动位于构建临时目录，不在仓库内）；
> 它验证的是页面脚本与真实服务的协议衔接，不等同于所有真实浏览器的手工验收。

## 7. 目录结构

```
.
├── Dockerfile                 # python:3.12-slim + gunicorn，非 root 运行，健康检查
├── docker-compose.yml         # 一键启动（卷 + 环境变量 + healthcheck）
├── docker-entrypoint.sh       # 幂等播种 -> exec gunicorn
├── requirements.txt           # 运行时：Flask / gunicorn
├── requirements-dev.txt       # 测试：pytest / requests / PyYAML
├── .dockerignore / .gitignore
├── app/
│   ├── __init__.py / wsgi.py  # 应用工厂与 gunicorn 入口
│   ├── config.py              # 环境变量配置（Settings）
│   ├── catalog.py             # 两个内置服务目录
│   ├── storage.py             # SQLite 账本、配额、归档/重复/取走/回收（核心）
│   ├── server.py              # Flask 路由、错误处理、后台 reaper 线程
│   ├── seed.py                # 内置样例生成与幂等播种
│   ├── templates/index.html    # 归档页
│   └── static/
│       ├── styles.css
│       ├── app.js            # 并行上传状态机 + 归档渲染 + 轮询/心跳
│       └── sha256.js          # 纯 JS SHA-256 兜底
├── tests/test_archive.py      # 15 项集成测试
└── scripts/
    ├── e2e_check.py           # 真实 HTTP 演练：wait/core/quota/seedcheck/all（纯标准库）
    └── verify.sh              # 一键核对（pytest + 双服务 e2e + compose 校验）
```

## 8. 待完成 / 已知限制

- **本构建沙箱没有 Docker 二进制与 daemon**（无 `docker`/`dockerd`/`/var/run/docker.sock`，且无 root 安装权限），
  因此 `docker compose up --build` 未在本机实际执行；已完成的替代验证：Compose YAML 结构与关键配置解析通过、
  Dockerfile 所用依赖与入口命令均已用同款 gunicorn/Flask 在本机真实跑通，`docker-entrypoint.sh` 语法与播种链路已验证。
  在装有 Docker 的环境执行 `docker compose up --build` 即可做最终容器验收。
- 未做真实浏览器（Chrome/Firefox）手工点验；jsdom 覆盖了脚本主链路，Web Crypto 与纯 JS 哈希均有向量/协议验证。
- 当前为**单容器单 worker**（gthread 16 线程）+ 本地卷；额度锁为进程内锁 + SQLite 事务。
  若未来多副本水平扩展，需要把数据目录换成共享卷/对象存储并把配额账本迁到带行锁的集中存储。
- 暂存会话的客户端“断线”主要靠显式 abort、页面心跳 + 服务端超时回收兜底；极端情况下（进程被 kill -9）
  残留文件由启动时 `Storage.reconcile_files()` 按账本清理。
- 样例转储为程序化生成的模拟崩溃数据；接入真实 core dump 时无需改协议，前端直接选择文件即可（哈希在浏览器计算）。
