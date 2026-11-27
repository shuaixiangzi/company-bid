# M2 可恢复的运行底座

M2 复用 `company_bid.runtime.Executor` 的 N0～N6 节点、单元检查点、精确复用与重跑合同。平台代码集中在 `company_bid.platform`。本阶段的入口运行确定性节点，实际招标解析、模型、OCR 和真实公司资料接入属于 M3。用于验证的三个 Word 均有模拟文件标识。

## PostgreSQL 与存储

使用独立数据库和 `company_bid_platform` schema。连接配置须显式指定数据库，`ai_bid` 在连接前被拒绝。SQL 迁移 `001_runtime.sql` 由 `schema_migrations` 登记版本、文件 SHA-256 和时间。重跑迁移检查相同哈希。

| 关系 | 持久职责 |
| --- | --- |
| `users` | 命名账号、Argon2 密码散列、角色及可用状态 |
| `company_profile`、`company_material_versions` | 单例公司档案、公共资料版本和来源文件引用 |
| `projects`、`project_inputs` | 项目所有者、修订号及项目私有输入关联。项目状态按有无生成历史派生 |
| `generation_runs` | 冻结输入引用、配置哈希、节点版本表及父 run |
| `jobs`、`job_attempts` | 权威状态、游标、取消、租约、fencing token 和 Worker 尝试 |
| `node_attempts`、`node_checkpoints`、`provider_call_attempts` | 节点和单元尝试、检查点版本和复用、用量及费用元数据 |
| `artifacts`、`run_results` | 不可变文件清单与同 run 发布的成员可下载结果。其余运行文件由超管诊断接口授权 |
| `audit_events`、`command_keys` | 命令审计和按账号、项目及键绑定的幂等结果 |

文件存储复用校验 SHA-256 的不可变发布方法。完整输入、配置快照、节点内容和诊断捕获保存在受控文件区。数据库存引用与安全元数据。Worker 用短事务领取与续租，执行节点和文件写入在事务外进行。提交检查点和成品时锁定同一 job 行并核对租约、token、取消与修订版本。已发布成品清单、成功状态与审计同事务落地。取消后产生的未引用文件没有下载入口。

API 事件和 SDK span 持久写入本地 JSONL。Worker 日志与 span 按运行和 fencing token 分目录。诊断可从数据库查询节点和单元尝试、耗时、状态、trace、异常代码及复用来源。可选 API OTLP 导出失效时，仍保留本地记录并登记导出状态。

## 启动

在项目根目录安装依赖。需要 API OTLP HTTP 导出时可安装 `otlp` extra，并通过环境注入 `COMPANY_BID_M2_OTLP_TRACES_ENDPOINT`。

```powershell
uv sync --locked --extra platform --extra test
```

为本项目准备空白 PostgreSQL 数据库，先从受控配置向 API 和 Worker 注入同一 `COMPANY_BID_M2_DSN` 与同一独立的 `COMPANY_BID_M2_ROOT`。API 另需 `COMPANY_BID_M2_SESSION_SECRET`，长度至少 32 个 UTF-8 字节。会话默认使用 Secure 和 HttpOnly Cookie。账号创建交互式读取密码。

```powershell
uv run --no-sync python -m company_bid.platform.admin migrate
uv run --no-sync python -m company_bid.platform.admin create-user platform-admin --role superadmin
uv run --no-sync python -m company_bid.platform.admin create-user operator-a --role member
uv run --no-sync python -m company_bid.platform.admin create-user operator-b --role member
```

用两个终端分别启动 API 和 Worker。明文 HTTP 参数仅用于回环地址上的本地测试。Worker 默认持续轮询，`--once` 处理一个可领取任务后退出。

```powershell
uv run --no-sync python -m company_bid.platform.admin serve --host 127.0.0.1 --port 8000 --plaintext-http
```

```powershell
uv run --no-sync python -m company_bid.platform.worker
```

M2 测试输入使用服务端预放的 JSON。默认路径为 `<受控根>/staging/<账号ID>/<模拟输入ID>.json`。账号 ID 和输入 ID 为 32 位十六进制标识。可通过 `COMPANY_BID_M2_STAGING_ROOT` 指定专用暂存目录。创建 run 后按源文件 SHA-256 和内容冻结输入。

## 接口

| 方法与路径 | 合同 |
| --- | --- |
| `POST /auth/login`、`GET /auth/me`、`POST /auth/logout` | 登录、当前账号、退出 |
| `GET/POST /projects`、`GET/PATCH/DELETE /projects/{project}` | 项目列表、创建、查看、编辑与删除空项目 |
| `GET/POST /projects/{project}/runs`、`GET /projects/{project}/runs/{run}` | 查版本、以 `fixture_id` 创建、查询游标及逐节点状态 |
| `POST …/{run}/cancel`、`POST …/{run}/resume`、`POST …/{run}/rerun` | 取消、同 run 续跑、从 `from_node` 创建子 run |
| `POST …/{run}/step`、`POST …/{run}/repair` | 超管对本人项目单步至指定节点，或所有者为损坏检查点创建修复子 run |
| `GET …/{run}/artifacts`、`GET …/{run}/artifacts/{artifact}` | 正式成品索引和下载 |
| `GET …/{run}/diagnostics`、`GET …/{run}/diagnostics/artifacts/{artifact}` | 超管诊断索引和受控文件 |

run 命令使用 `Idempotency-Key`。已有 run 的写命令同时提交 `expected_revision`。成员的项目、run 和文件须匹配本人的所有权，错误绑定和不存在对象统一返回 404。超管可读全量项目及诊断，项目和运行写命令仍按所有者权限执行。

## 验收命令

测试用 DSN 显式指向独立集群中预建的 `company_bid_m2_test` 数据库，测试角色具备在该集群创建临时测试数据库的权限。套件为每项用例创建一个新数据库并在结束后移除该临时库。先设置 `COMPANY_BID_M2_TEST_DSN`，然后运行。

```powershell
uv run --no-sync pytest tests/test_m2_platform.py -q
```

测试包括进程退出后接管、过期 token 拒绝提交、取消与发布竞争、幂等与子 run、跨账号 404、canary 防泄漏以及超管单步。测试未设置 DSN 时会显式跳过，完成 M2 验收须接入真实独立 PostgreSQL。

### 实测记录

使用独立原生 PostgreSQL **18.7**，测试数据目录位于 `.local/m2-postgres/`，仅监听回环地址。本轮工作区已验证 SQL 迁移随 wheel 发布，重复迁移核对了原 SHA-256。迁移后共有 16 张表，含版本登记。Windows 二进制来源见 [EDB PostgreSQL 发行页](https://www.enterprisedb.com/download-postgresql-binaries)。

| 退出检查 | 实测 |
| --- | --- |
| Worker 崩溃恢复 | 独立进程在 N3 已保存一个单元后退出。替换 Worker 等租约到期后接管。N0～N2 和已提交 N3 单元只执行一次 |
| fencing token | 取到下一 token 后，旧 token 的 checkpoint 与最终发布均被拒绝，成品清单保持空 |
| 取消与发布 | 验证取消先赢、发布先赢和同时发起。取消终态对应 0 件正式成品，成功终态对应 3 件 |
| 命令幂等 | 并发重复创建保留 1 个 job，重复续跑及取消保持同一结果。子 run 只读复用指定节点前的检查点，父 Word 字节不变 |
| 跨账号隔离 | 成员跨项目列表、状态、命令、下载与敏感诊断请求均拒绝。不存在及越权对象统一 404。超管读全量，跨所有者写命令被拒绝 |
| Canary 防泄漏 | 五类标记在普通日志、span、成员接口和数据库行中零命中。招标、公司资料、prompt 和响应可回查受控文件，模拟 API Key 在进入运行产物前被清除 |

同批验证了到期 retry_wait 领取、超管单步至 N3/N4、项目修订和删除空项目。最终矩阵为 11 passed、0 skipped，只有一条 Starlette TestClient 弃用提示。另用实际 HTTP 服务和独立 Worker CLI 跑一份模拟任务，三份 DOCX 都经下载及 ZIP 结构校验。受影响的 54 个 M1.5 测试文件在禁联网下重新执行，1,044 项通过，核心源码与 `809038d` 相同。M2 实际模型、OCR 调用和费用均为零。
