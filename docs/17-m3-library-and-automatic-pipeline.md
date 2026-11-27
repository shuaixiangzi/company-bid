# M3 公司资料库与自动全链

M3 使用 M2 的 PostgreSQL 任务状态与租约、同一个 Executor 和 N0～N6 节点，以及不可变文件区。资料库固定单公司。成员的招标原件和私有补充资料按项目归属授权。全链使用创建运行时冻结的档案修订和公共资料版本。历史 M2 fixture 继续用于恢复、安全及权限复验。

## 启动与配置

安装本项目依赖并配置专用数据库的 `COMPANY_BID_M2_DSN`、受控文件根目录 `COMPANY_BID_M2_ROOT` 及 API 会话签名密钥 `COMPANY_BID_M2_SESSION_SECRET`。账号创建和数据库命名规则见 [M2 运行底座](16-m2-runtime.md)。迁移程序逐份校验 SQL 的 SHA-256。M3 增加以下迁移。

| 迁移 | 内容 |
| --- | --- |
| `002_m3_library_and_pipeline.sql` | 公司档案历史修订与公共资料版本扩展、入库任务、运行冻结档案/公共资料及项目输入、导入来源索引 |
| `003_m3_quotas.sql` | PostgreSQL 共享并发容量和等待队列、运行预算快照、模型/OCR 传输账本字段 |

```powershell
uv sync --extra platform --extra test --extra otlp
python -m company_bid.platform.admin migrate
python -m company_bid.platform.admin serve --host 127.0.0.1 --port 8000 --plaintext-http
```

在共享同一数据库和受控目录的独立终端启动 Worker。可运行多个 Worker 进程，`--once` 用于领取一个待处理任务。

```powershell
python -m company_bid.platform.worker
```

| 环境变量 | 默认值及用途 |
| --- | --- |
| `COMPANY_BID_PLATFORM_BACKEND` | `offline`。真实 N0～N6 本地验收使用确定性模型和按源/位置绑定的 OCR 录制。M4 获授权后可在服务端显式选 `deepseek`，模型与独立 OCR 的凭据由 `COMPANY_BID_DEEPSEEK_API_KEY` 注入。 |
| `COMPANY_BID_PLATFORM_OCR_RECORDINGS` | 可选的受控 JSON 文件。结构为源 SHA-256、逻辑位置及 `{text,image_sha256}` 或 `{error:true}`。 |
| `COMPANY_BID_M3_MAX_UPLOAD_BYTES` | 52,428,800 字节。按实际读取字节并计算 SHA-256。 |
| `COMPANY_BID_M3_MAX_ACTIVE_RUNS`、`COMPANY_BID_M3_MODEL_SLOTS`、`COMPANY_BID_M3_OCR_SLOTS`、`COMPANY_BID_M3_RENDER_SLOTS` | 分别 3、2、1、1。通过 `admin migrate` 应用并持久化。 |
| `COMPANY_BID_M3_MAX_MODEL_CALLS`、`COMPANY_BID_M3_MAX_OCR_PAGES`、`COMPANY_BID_M3_MAX_ESTIMATED_USD`、`COMPANY_BID_M3_MAX_EXECUTION_SECONDS` | 分别 150、150、1.50、3600。生成时冻结。按已启动的传输尝试和保守预留计量。 |

资料入库沿用原件读取和独立 OCR 接口。机器识别候选字段进入受控审核记录。管理员可以从本项目已封存的材料目录或带目录 SHA-256 的来源核查快照导入。命令校验目录和原件哈希，将资料作为 `pending_review` 版本写入新资料库。

```powershell
python -m company_bid.platform.admin import-company-snapshot <清单> --source-root <受控材料目录> --actor-id <超管UUID>
```

## HTTP API

生成命令和写标前提交沿用 `Idempotency-Key`。资料档案用 `expected_revision`，资料修改用 `expected_version`。成员可见资料摘要。项目输入、运行和下载按归属检查，访问其他成员的对象返回 404。

| 路由 | 内容 |
| --- | --- |
| `GET/PUT /company/profile` | 固定公司摘要及超管修订 |
| `GET/POST /company/materials` | 资料列表及新增，上传 multipart 字段 `file` 与 JSON `metadata` |
| `GET/PATCH /company/materials/{material_id}` | 资料版本、分类、启用状态及入库进度 |
| `POST /company/materials/{material_id}/versions` | 上传新版本 |
| `POST /company/materials/{material_id}/ingest` | 领取独立入库任务前的异步入队 |
| `GET/POST /projects/{project_id}/inputs` | 私有原件和补充资料列表及上传，multipart 字段 `file` 与 `purpose=tender\|supplement` |
| `DELETE /projects/{project_id}/inputs/{input_id}` | 删除未被任何运行引用的输入，已有引用返回 409 |
| `POST /projects/{project_id}/runs` | 以 `tender_input_id`、可选 `supplement_input_ids` 创建自动运行，`pause_before_writing` 默认 false |
| `GET /projects/{project_id}/runs/{run_id}` | 节点进度、等待原因、计时及警告。成功后含 L1 分工、高危项计数、M 编号、下载文件名、哈希和路径 |
| `GET /projects/{project_id}/runs/{run_id}/pre-writing-questions` | N3 可选暂停的精简问题、修订与摘要哈希 |
| `POST /projects/{project_id}/runs/{run_id}/pre-writing-answers` | 回答或 `skip=true`。可附本项目的付款图片凭证。生成从 N4 开始的子运行，保留原暂停运行 |
| `GET /projects/{project_id}/runs/{run_id}/artifacts[/{artifact_id}]` | 三份正式 Word 的元数据和下载 |

上传失败响应给出稳定代码和中文处理指引。M4 轮询可使用 `queued_active_run_slot`、`waiting_model_slot`、`waiting_ocr_slot`、`waiting_render_slot`，并根据 `pause_reason=pre_writing_review` 显示可选问题。默认自动运行可直接下载《投标文件.docx》《待补清单.docx》和《办理与诊断附录.docx》。

私有报价 XLSX 原件进入运行快照和来源台账，报价继续由经办人填写核对。OCR 和模型调用预算独立记录；M4 开启官网后端前仍须复核跨运行累计费用保护与供本轮使用的额度。

## 禁联网验收

验收使用独立 PostgreSQL 测试库。测试环境变量 `COMPANY_BID_M2_TEST_DSN` 只接受 `company_bid_m2_test` 前缀。M3 端到端测试启动独立的回环 HTTP API 和 Worker。测试合成原件、公司资料、OCR 录制和 Word 输出都置于受控测试临时目录。

```powershell
python -m pytest -q tests/test_m3_platform.py tests/test_m3_quotas.py tests/test_m2_platform.py
```

### 实测记录

验收使用独立原生 PostgreSQL 18.7。用已有 `001_runtime.sql` 及项目输入行建立临时库，再应用 002 和 003。升级保留 001 的登记和原输入，补齐项目输入的所有者约束。重复迁移结果一致，修改临时库中登记的哈希后被拒绝。重新构建的 wheel 携带三份与工作区哈希一致的迁移。

上方命令合并执行 M3 HTTP/Worker 用例 5 项、全局配额与预算用例 10 项、M2 故障与权限回归 11 项。最终 26 项全部通过，零跳过，耗时 358.86 秒。M2 既有 Starlette TestClient 产生一条弃用提示。

| 验收组 | 实测结果 |
| --- | --- |
| 原生 PDF 与资料冻结 | 旧运行使用排队时的档案修订与启用执照并嵌入原件图像。停用资料和改公司档案后，新运行输出待补，旧运行的附件与来源保持不变。 |
| 混合 PDF 与 DOCX | 混合 PDF 只对选定图像区段做模拟 OCR，绑定渲染哈希。模拟 OCR 失败停在 N1，不发布成品。含嵌图的无物理页码 DOCX 走通全链并保留可编辑合并表。 |
| 上传与隔离 | 拒绝加密 PDF、宏、压缩包、内部膨胀异常、旧格式、伪装扩展名、文件名路径及已知长度和分块传输的超限文件。跨账号统一 404，已有引用的输入返回 409。存量目录首次导入与重复导入均通过，原清单和文件保持不变。 |
| 写标前核对与结果 | 默认全自动出稿。N3 可选暂停后，提交签署身份与跳过均派生子运行、复用 N0～N3 并发布三份 Word。父运行保持暂停。HTTP 返回 L1 分工、高危计数、M 编号和校验过的文件下载元数据。 |
| 槽位与预算 | 验证 3 个活跃运行、2 个模型槽、1 个 OCR 槽与 1 个渲染槽。两个独立 Worker 实际争用渲染槽，等待原因可见。验证每运行的模型次数、OCR 页数、费用预留和执行时长超限会保留断点。 |

WPS 只读导出 DOCX 代表样本，投标文件、待补清单、办理与诊断附录分别为 7、2、5 页。L1 占 1 页。视觉核对合并表头、报价空格的待补 M 编号、首页分工与附录回查。原生 PDF 代表样本的待补清单为 2 页，L1 占 1 页。

另外以独立 HTTP/Worker 测试复验 N3 暂停后补传社保证明。跨项目凭证被拒绝。正确凭证仅绑定子运行，N6 投标文件嵌入与上传 SHA-256 一致的 PNG 并保留待核提示。父运行未改动。资料异步入库也单独复验了图像区域 OCR 成功、待核字段候选及模拟失败留档。

封存证据复验中，C09 的递交地点、邮寄及随附材料出现在同一条 L1 待核项。R08 重放原始写作响应，经当前校验及约束纠正单条冲突，保留其余段落、步骤和覆盖索引。复验使用只读归档和局部输出，历史 M1.5 结论保留，R01 仍登记为已知尾项。

使用 `python .local/m3-core-offline-regression.py` 安装套接字与 DNS 禁网审计后执行 M1.5 受影响的 55 个测试文件，共 1,048 项通过。M2 Canary 与 M3 真实链的公司内部来源说明及测试密钥扫描均为零命中。

整个 M3 的真实模型和 OCR 调用均为 0，新增费用为 $0。历史直连费用保护占用 $8.48311548，上限 $10.00，保留 $1.51688452 至 M4。接口具备接入公司资料、项目及上传、进度及结果和超管调试工作台的条件。
