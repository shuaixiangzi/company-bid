# 内网生产部署与运维手册

适用于单台 Windows 内网主机。PostgreSQL、API 与 Generation Worker 分进程运行，浏览器统一访问 HTTPS 工作台。本机 WPS 用于下载件刷域和实页检查，正式 Word 由 Worker 发布。

## 安装与配置

1. 准备持久化的 PostgreSQL 数据目录、应用文件根与独立备份盘。PostgreSQL 只监听本机回环地址。为应用建独立数据库及数据库角色，授予本库连接、迁移与日常读写权限。生产、验收和恢复使用不同的库与文件根。禁止连接旧库 `ai_bid`。
2. 将批准的代码版本安装在固定位置。构建需要 Python 3.12 及以上和 Node。正式 SDK 要求 Node 24.9 及以上，并校验 `@deepseek-ai/dsh` 的 `0.2.2-rc.5` 版本及 `lib\bin.js` 入口。使用批准的软件包渠道部署。API 与 Worker 使用同一发布版本。

   ```powershell
   uv sync --locked --extra platform
   npm --prefix frontend ci
   npm --prefix frontend run build
   ```

3. 由服务账户的受控配置向各进程注入以下变量。受控文件根应使用固定的短绝对路径，例如 `D:\BidStore`。原件、公司资料、OCR 缓存、Word、检查点及日志均随该根保留。暂存目录沿用根下默认的 `staging`。

| 配置 | 作用 |
|---|---|
| `COMPANY_BID_M2_DSN`、`COMPANY_BID_M2_ROOT` | API、Worker、管理员命令使用同一独立库和同一受控根。DSN 明确包含库名，数据库密码用受控配置注入 |
| `COMPANY_BID_PLATFORM_BACKEND=deepseek` | API 与 Generation Worker 启用正式后端 |
| `COMPANY_BID_M2_SESSION_SECRET` | API 会话签名密钥，至少 32 个 UTF-8 字节。轮换后现有会话需重新登录 |
| `COMPANY_BID_M4_WEB_DIST` | API 使用该版本构建完成的 `frontend\dist` 绝对路径 |
| `COMPANY_BID_SEMI_FINISHED_NODE`、`COMPANY_BID_SEMI_FINISHED_DSH_CLI` | API 与 Worker 指向同一 `node.exe` 及同一 SDK `lib\bin.js`。新运行冻结路径与哈希 |
| `COMPANY_BID_SEMI_FINISHED_KEY_FILE` | Generation Worker 读取仅服务账户可访问的 UTF-8 密钥文件。注入 `COMPANY_BID_DEEPSEEK_API_KEY` 时该变量优先于文件。API 开通正式运行时校验本机 SDK 安装 |

密钥文件放在运行文件根和备份包之外。数据库密码、会话密钥和官网密钥分别保管。路径和哈希会随运行冻结，升级前先备份并保留用于核对历史运行的版本。

## 启动、HTTPS 与权限

使用配置好的管理终端初始化数据库。创建账号时将下面的变量设为实际发放的个人登录名，按提示输入密码。角色由授权范围决定。

```powershell
.\.venv\Scripts\python.exe -m company_bid.platform.admin migrate
.\.venv\Scripts\python.exe -m company_bid.platform.admin create-user $ApprovedLogin --role $ApprovedRole
```

分别启动 API 与 Generation Worker。资料解析队列需要持续处理时，另按同一配置启动 `--role ingest` 的 Worker，并应用同一平台费用上限。

```powershell
# API
.\.venv\Scripts\python.exe -m company_bid.platform.admin serve --host 127.0.0.1 --port 8000
# Generation Worker
.\.venv\Scripts\python.exe -m company_bid.platform.worker --role generation
```

- 使用公司现有 Windows 服务包装器，或用任务计划程序分别守护两个命令。动作填实际 `.venv\Scripts\python.exe` 的绝对路径，参数按上文传递，工作目录填固定发布目录。设为系统启动时运行、无需个人登录、失败延迟重启，并为各任务禁用重复启动实例。先启动 PostgreSQL，再启动 API 与 Worker。服务账号使用最小权限，运行文件根及服务日志目录允许写入，发布代码只读。
- 在同一台主机终止 TLS，反向代理将 `/app` 与 API 请求原路径转发到 `http://127.0.0.1:8000`。保留外部 `Host`（含非默认端口），由代理覆盖 `X-Forwarded-Proto: https` 及 `X-Forwarded-For`，后端仅信任来自 `127.0.0.1` 的代理头。代理请求体限制须容纳应用上传上限及表单开销。生产启动保留默认 Secure Cookie，使用公司受信证书并限制入口为内网。数据库、API 回环端口和受控文件根只供服务使用。
- `member` 可操作本人项目、制作任务和交付。`superadmin` 可统筹读取全员项目与诊断，并维护公共资料库。涉及其他所有者项目的写操作仍受所有者限制。账号一人一号。用项目详情、列表与下载三处验证成员的隔离，跨所有者请求应返回 404。
- 在有桌面会话的本机 WPS 打开下载件的副本，更新目录和页码后查看实页。自动核对使用本机 `KWPS.Application`，按序打开两个文件的副本。遇到 `WPS_INSTANCE_BUSY` 时关闭核对会话中的已有文档再执行。留存各自原 DOCX 的 SHA-256、刷新副本与 PDF 页证据。

## 费用、排队与故障处理

| Worker / 新运行配置 | 生效范围 |
|---|---|
| `COMPANY_BID_M3_MAX_PLATFORM_ESTIMATED_USD` | Worker 的跨运行、同库累计美元保护。正式部署须设置经批准的最大值，并让使用同库的所有 Worker 一致 |
| `COMPANY_BID_M3_MAX_ESTIMATED_USD` | 单次运行总费用保护，API 冻结新运行，Worker 同时作为实际发出请求的保护。商务半成品总额上限 0.30 USD，其中 OCR 至多 0.10 USD，SDK 至多 0.20 USD，配置较低时受较低上限约束 |
| `COMPANY_BID_M3_MAX_MODEL_CALLS`、`COMPANY_BID_M3_MAX_OCR_PAGES` | 新运行冻结调用次数和页数。扫描页官方请求预留 0.0015 USD，商务半成品最多预留 66 个付费页，每页一次，自动重试为零 |
| `COMPANY_BID_M3_MAX_EXECUTION_SECONDS` | 新正式运行的总执行时限，默认 3600 秒。输入冻结后，SDK 最多使用剩余时限中的 900 秒 |
| `COMPANY_BID_M3_MAX_ACTIVE_RUNS`、`COMPANY_BID_M3_MODEL_SLOTS`、`COMPANY_BID_M3_OCR_SLOTS`、`COMPANY_BID_M3_RENDER_SLOTS` | 共享运行、模型、OCR、渲染槽位。区分排队与 Worker 失联，调整前核对当前数据库容量和硬件负载 |

超管按运行查询调用、失败码及日志；数据库按 `provider_call_attempts`、`standalone_ocr_dispatches` 与 `sdk_budget_reservations` 对账。OCR 页费估算以人民币单列，美元保守预留和 SDK 结算单独汇总。未知结算保留预留，查询历史费用时计入旧运行。换库或回到较早备份时，先核对备份点之后的实际费用及已经发出的请求，再恢复正式调用权限。

发现队列不前进时先查数据库、Worker 进程与租约。遇到关键招标页读取失败、账本异常或预算保护触发，保存调用与来源，等待复核。成功 OCR 仅在原件、物理页、渲染图及引擎指纹认证后复用。失败页及已发出的购买记录须保留。当运行已经进入 SDK 付费尝试时，Worker 恢复仍受该运行的购买意图限制。

切换 OCR 读取策略前，先排空队列并停掉旧版本 Worker，成套保留数据库、原始响应、调用意图和缓存目录。跨版本遇到 `SEMI_FINISHED_TENDER_OCR_RECOVERY_REQUIRED` 时，由运维在同一项目核对原 run、原件哈希、每页结算及失败原因。经授权的离线恢复可在新运行的 `Engine.stage_new` 中传入 `tender_ocr_recovery`，指定 `origin_run_id` 和 `source_sha256`。先认证已购页，再首购尚未读取的页。

同一原件跨多个运行购买时，用 `origin_run_ids` 列出各次购买的封存运行，同时在 `tender_ocr_parent_run_id` 指定本次接续的父运行。保留原单页覆写声明。Worker 对原页图、请求体、响应、派发和旧版判定逐页认证，再用新策略离线复验。v3 保留合法闭合表内最多 40 行空白填写行。官网正常结束、v2 因重复输出拒绝且 v3 整页通过时，可从原响应恢复该页。旧版通过页的转录须逐字一致。纯文字识别覆写沿用原键；已购页的证据不齐或新版仍拒绝时，保存断点并核对原件。

**侧倒扫描页的截断恢复。** 先对照原图和已保存的官网回包，确认失败页的物理页码、方向及遗漏字段。取得单页重读授权后，以同一项目、原件、资料版本和受控库创建正式子运行。在 `Engine.stage_new` 传入 `tender_ocr_parent_run_id` 和 `tender_ocr_page_overrides` 列表，每项填写 `source_sha256`、`page`、`origin_run_id`、`origin_call_id`、顺时针角度 `rotate_cw` 和官网识别用途 `purpose`。可用角度为 0、90、180、270，用途为 `rich_layout_recognition` 或 `text_recognition`。入队时核对父运行修订号。Worker 逐项核对招标派发表 `provider_call_attempts`、原预算、请求、原响应和失败回执，要求 HTTP 200、`MATERIAL_OCR_OUTPUT_INCOMPLETE`、`finish_reason=length` 相符，并检查独立资料 OCR 账本无重复。覆写配置须改变方向或用途，单页仅派发一次。保留旧意图与失败回包，分别对账新旧页费。核对重读结果覆盖原图关键字段；重读仍失败、证据不全或预算不足时停止，保留断点并索取完整来源。

## 每日一致性备份

安排固定维护窗口。暂停对外入口、资料导入和其他写入，让在跑任务结束后停止 API 与所有 Worker。PostgreSQL 保持运行。用明确指向生产应用库的 `PGHOST`、`PGPORT`、`PGUSER`、`PGDATABASE` 及受保护的 `PGPASSFILE` 运行下列命令。命令中的 `company_bid_platform_prod` 要与实际库名一致。备份目录预先配置访问权限，并位于应用文件根之外。

```powershell
$ErrorActionPreference = 'Stop'
if ($env:PGDATABASE -ne 'company_bid_platform_prod') { throw '核对备份库名' }
$active = psql.exe -XAtw --dbname=$env:PGDATABASE --set=ON_ERROR_STOP=1 -c `
    "SELECT (SELECT count(*) FROM company_bid_platform.jobs WHERE status='running') + (SELECT count(*) FROM company_bid_platform.material_ingest_jobs WHERE status='running')"
if ($LASTEXITCODE -ne 0 -or [int]$active -ne 0) { throw '运行尚未静止' }
$root = (Resolve-Path -LiteralPath $env:COMPANY_BID_M2_ROOT).Path.TrimEnd('\')
$backup = Join-Path 'E:\BidBackups' (Get-Date -Format 'yyyyMMdd-HHmmss')
New-Item -ItemType Directory -Path $backup | Out-Null
$dump = Join-Path $backup 'platform.dump'
$files = Join-Path $backup 'store'
pg_dump.exe --no-password --format=custom --file=$dump --dbname=$env:PGDATABASE
if ($LASTEXITCODE -ne 0) { throw '数据库备份失败' }
pg_restore.exe --list $dump | Set-Content -LiteralPath (Join-Path $backup 'platform.toc') -Encoding UTF8
if ($LASTEXITCODE -ne 0) { throw '数据库备份目录读取失败' }
robocopy.exe $root $files /E /XJ /COPY:DAT /DCOPY:DAT /R:2 /W:2
if ($LASTEXITCODE -ge 8) { throw '文件备份失败' }
function Get-BidFileHashes([string]$path) {
    Get-ChildItem -LiteralPath $path -Recurse -File -Force | ForEach-Object {
        $relative = $_.FullName.Substring($path.Length + 1)
        '{0}  {1}' -f (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash, $relative
    } | Sort-Object
}
$sourceHashes = @(Get-BidFileHashes $root)
$backupHashes = @(Get-BidFileHashes $files)
if ($sourceHashes.Count -eq 0 -or (Compare-Object $sourceHashes $backupHashes)) { throw '文件备份哈希不一致' }
$backupHashes | Set-Content -LiteralPath (Join-Path $backup 'store.sha256.txt') -Encoding UTF8
(Get-FileHash -LiteralPath $dump -Algorithm SHA256).Hash |
    Set-Content -LiteralPath (Join-Path $backup 'platform.sha256.txt') -Encoding UTF8
$root | Set-Content -LiteralPath (Join-Path $backup 'logical-root.txt') -Encoding UTF8
```

同时记录应用发布版本及独立的凭据恢复位置。两份备份和哈希清单核对通过后，再恢复 API、Worker 和正式入口。按公司的授权周期保留加密副本，并用相同步骤定期做恢复演练。

## 恢复到独立环境

采用独立 Windows 主机或虚拟机、独立 PostgreSQL 实例及全新的目标数据库。文件复制到独立物理目录。冻结输入、运行 manifest 及 SDK 配置中存在绝对路径。恢复历史文件时，在隔离主机重建 `logical-root.txt` 中的绝对路径，或在该路径的空位建立指向独立物理目录的 NTFS 目录联接。运行时用该逻辑路径设置 `COMPANY_BID_M2_ROOT`。涉及历史 SDK 路径时还须核对同路径可执行文件及哈希。保留原冻结 JSON 和原始哈希。

在隔离主机运行下列命令。先将 `$backup` 设为选中的备份目录，并将 PostgreSQL 连接变量改到隔离实例。`$env:PGUSER` 需有本次创建空恢复库所需权限。`Get-BidFileHashes` 沿用备份步骤定义。

```powershell
$ErrorActionPreference = 'Stop'
$restoreDb = 'company_bid_platform_restore'
$restoreFiles = 'D:\BidRestore\store'
$logicalRoot = (Get-Content -LiteralPath (Join-Path $backup 'logical-root.txt') -Raw).Trim()
if ((Test-Path -LiteralPath $restoreFiles) -or (Test-Path -LiteralPath $logicalRoot)) {
    throw '恢复文件目标与逻辑路径须为空位'
}
$dump = Join-Path $backup 'platform.dump'
$expectedDump = (Get-Content -LiteralPath (Join-Path $backup 'platform.sha256.txt') -Raw).Trim()
if ((Get-FileHash -LiteralPath $dump -Algorithm SHA256).Hash -ne $expectedDump) { throw '数据库备份哈希不一致' }
createdb.exe --no-password --owner=$env:PGUSER $restoreDb
if ($LASTEXITCODE -ne 0) { throw '恢复库创建失败' }
pg_restore.exe --no-password --exit-on-error --single-transaction --no-owner --no-privileges --dbname=$restoreDb $dump
if ($LASTEXITCODE -ne 0) { throw '数据库恢复失败' }
robocopy.exe (Join-Path $backup 'store') $restoreFiles /E /XJ /COPY:DAT /DCOPY:DAT /R:2 /W:2
if ($LASTEXITCODE -ge 8) { throw '文件恢复失败' }
$expectedFiles = @(Get-Content -LiteralPath (Join-Path $backup 'store.sha256.txt') -Encoding UTF8)
$restoredFiles = @(Get-BidFileHashes $restoreFiles)
if ($expectedFiles.Count -eq 0 -or (Compare-Object $expectedFiles $restoredFiles)) { throw '恢复文件哈希不一致' }
New-Item -ItemType Junction -Path $logicalRoot -Target $restoreFiles | Out-Null
```

重新配置恢复目录权限，确认 API 进程的 `COMPANY_BID_M2_DSN` 指向新库，再用原发布版本运行迁移校验并开启隔离 API。先保持 Worker 停机，用新会话验证项目与公司资料可读，并从网页下载历史两件 DOCX，与备份前的 SHA-256 逐件比对。检查失败节点、租约、购买意图和检查点。恢复演练记录实际读写结果与恢复耗时。正式接管前核对备份之后的变更与付费记录，并按批准的预算启用 Worker。

## 目标主机验收

上线记录应包含批准的代码版本、库名、受控目录、服务身份、费用上限和备份负责人。在实际内网入口验证 HTTPS 登录、两名编标员的项目与下载隔离、超管查阅和 Worker 重启接续。以一次从备份恢复的双文件下载哈希比对确认数据库和文件盘可以共同恢复，并记录备份时间点及恢复耗时。

## 后续 Linux 部署规划（方案 A，已落地）

用户已于 2026-12-11 确认后续向 Linux 服务器迁移采用**方案 A（Linux Docker Compose 主服 ＋ 内网 Windows 轻节点专职 WPS 刷域）**，不额外封装 Electron 桌面壳，保持同事端纯浏览器免安装访问。相关实施与部署产物已落地：

1. **Linux 跨平台兼容补丁**：已修复 `experiments/deepseek_harness/runner/run_sdk.py` 与 `src/company_bid/platform/archive_assistant_sdk.py` 中写死的 `C:/Windows/System32` 子进程 `PATH` 拼接，按 `os.name == "nt"` 区分 Windows 与 Linux，并透传远端 WPS 与内网 OCR 环境变量。
2. **内网 Windows WPS 远程刷域轻服务**：位于 `deploy/wps-node/`（纯 Python 标准库，免外网装包），封装现有 `wps_export.ps1` 为单队列串行 HTTP 服务（`X-WPS-Token` 鉴权、并发互斥锁、超时/繁忙保护与短工作目录 `DSH_WPS_STAGE`），接收 `.docx` 返回 `engine.json`、`refreshed.docx` 与 `pages.pdf`。
3. **Linux 侧远端刷域适配**：已在 `experiments/deepseek_harness/preview.py` 中接入 `COMPANY_BID_WPS_REMOTE_URL` / `COMPANY_BID_WPS_REMOTE_TOKEN`，透明覆盖 `preflight_wps()`、`certify_delivery()`、MCP `draft_preview` 与终审 `final_bid_audit.py`，并在 Linux 侧独立执行 SHA-256、WPS PDF 元数据、页数、目录展开与零域错校验。
4. **内网账号与密码策略**：支持中文用户名（2～64 位）、6 位起密码、`--plaintext-http --allow-lan-http` 纯内网 HTTP 入口（替换 `http://192.168.10.97:8765`），并提供 `company_bid.platform.admin sync-legacy-users` 只读同步旧版 `tenderparse.db` 账号及首次登录自动升级 Argon2id 哈希。
5. **Docker Compose 与离线发布包**：根 `Dockerfile`（Vue 前端 + Python 3.12 + Node 24 + `@deepseek-ai/dsh@0.2.2-rc.5`）、`deploy/linux/docker-compose.yml`（`postgres:18-bookworm` + `migrate` + `api` + `worker-generation` + `worker-ingest`，全部持久化目录落在 `/home/company-bid`）、`deploy/linux/init-host.sh`、`deploy/linux/backup.sh` 以及 `deploy/build-offline-release.ps1` 离线镜像与双机打包脚本。
