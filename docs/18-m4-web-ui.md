# M4 最小可用 Web 界面与超管调试工作台

M4 为固定单公司 2～3 名同事与超级管理员提供简洁的同源 Vue 3 前端界面，直接复用 M2/M3 的 FastAPI 会话 Cookie、项目归属隔离、幂等命令与独立 Worker 底座，**不新增在线 Word 编辑器、不引入逐章审批、不弱化同源与权限约束**。

## 架构与托管方式

- 前端源码位于 `frontend/`（Vue 3.4 + TypeScript 5.4 + Vue Router 4 + Vite 4.5，兼容本机 Node 16.20+）。
- 生产构建输出至 `frontend/dist/`，由 `src/company_bid/platform/web.py` 挂载在 FastAPI 的 `/app` 路径下（`GET /` 自动 `302` 重定向至 `/app/projects`），与所有 REST API（`/auth/*`、`/company/*`、`/projects/*`）路径彻底隔离、零冲突。
- 静态资源响应显式绑定安全 MIME 类型，满足全站 `X-Content-Type-Options: nosniff`、`SameSite=Strict` 与 `_origin_allowed` 同源检查；缺失资源返回 `404`，路径穿越探测受 `Path.resolve()` 与 `is_relative_to()` 边界保护。
- 开发模式可通过 `npm run dev` 在 `127.0.0.1:5173` 启动 Vite 热更新代理，自动转发至 `127.0.0.1:8000`。

## 四个核心页面与路由

| 页面 | 路由 | 权限与核心能力 |
| --- | --- | --- |
| 登录页 | `/app/login` | HttpOnly Cookie 登录、明确中文错误提示与登录回跳 |
| **1. 公司资料管理** | `/app/company` | 固定单公司 12 项基础档案（修订号与来源留痕）；公共资料库分类/状态筛选、有效期与临期预警、原件上传、版本历史、上传新版本、触发异步解析/OCR 与候选字段查看。超管可读写，成员只读摘要。 |
| **2. 项目列表与新建** | `/app/projects`、`/app/projects/:projectId` | 成员仅见本人项目，超管可见全部（他人项目只读）。支持新建/重命名/删除空项目；双区拖拽上传招标原件与项目私有补充资料（含实时中文安全拒收指引）；可选勾选“写标前核对项目信息”；带 `Idempotency-Key` 防连点发起制作；不可变历史版本列表。 |
| **3. 项目进度与结果** | `/app/projects/:projectId/runs/:runId` | N0～N6 七节点进度条、复用标识、已用时与全局并发槽位等待原因自动轮询（刷新/关闭浏览器不丢状态）；N3 写标前暂停自动展开精简核对表单（支持上传私有社保图或一键跳过派生子版本）；完成后突出展示 **L1 经办必办总览** 与三份正式 Word 一键下载（附 SHA-256 校验值）；支持取消、断点续跑与从指定节点派生重跑。 |
| **4. 超管调试工作台** | `/app/debug`、`/app/debug/:projectId/:runId` | 仅 `superadmin` 可见与进入（成员访问自动重定向）。查看全平台项目的节点检查点与复用谱系、Unit 级尝试明细、Worker Fencing Token 领取历史、外部模型/OCR 调用与费用账本、受控诊断产物下载与内存 JSON 只读预览；本人项目可执行 `step`/`resume`/`rerun`/`repair`/`cancel`；支持同项目 **两版本差异对比**（三份 Word SHA-256 逐字节对比、N0～N6 节点输出哈希对比与 L1 待补 M 编号增减对比）。 |

## 构建与本地启动

```powershell
# 1. 安装前端依赖并构建生产包（输出至 frontend/dist）
cd frontend
npm install
npm run build

# 2. 启动 M2/M3 后端（自动挂载 frontend/dist 至 /app）与独立 Worker
python -m company_bid.platform.admin serve --host 127.0.0.1 --port 8000 --plaintext-http
python -m company_bid.platform.worker
```

访问 `http://127.0.0.1:8000/` 即可进入工作台。如需指定自定义前端目录，可设置环境变量 `COMPANY_BID_M4_WEB_DIST`。

## M4 验收实测记录

1. **前端构建与类型检查**：`npm run build`（`vue-tsc --noEmit && vite build`）零错误通过（产物 `dist/assets/index-*.js` gzip ~75 KB、`*.css` gzip ~4.2 KB）。
2. **自动化接口与 PostgreSQL 回归**：在独立原生 PostgreSQL 18.7 下运行 `pytest tests/test_m4_web.py tests/test_m2_platform.py -q`，**13 项通过、0 跳过**（覆盖 `/app` 深度链接刷新、MIME 校验、缺失资源 404、路径穿越拦截、REST 路由隔离及 M2 全部恢复与安全矩阵）。
3. **真实浏览器端到端全流程验收**（独立 PostgreSQL `company_bid_m2_test_m4_e2e` + 独立回环服务 `127.0.0.1:18741` + 独立离线 Worker，**外部真实模型与 OCR 费用 $0**）：
   - **权限与隔离**：`admin`（超管）正常维护公司档案（v0→v1）与上传/解析公共执照；`alice`（成员）侧边栏隐藏调试台、访问 `/app/debug` 被重定向、项目列表看不到 `bob` 项目、直连 `bob` 项目 URL 返回 404 隔离拦截、`/app/company` 只读；`admin` 在调试台查看 `alice` 项目显示“成员项目 · 仅只读审计”且无越权写按钮。
   - **安全上传门禁**：上传 `bad-archive.zip` 实时返回 HTTP 422 中文拦截提示；上传 `sample-tender-merged.docx` 正常入库冻结。
   - **按钮连点幂等与刷新不丢状态**：勾选“写标前核对”并快速连点“开始制作标书”仅创建 1 条运行记录；N3 暂停后与 N6 完成后分别刷新浏览器，写标前表单、复用状态、L1 经办总览与三份 Word 下载卡片完整保留。
   - **不可变双版本对比**：从 N4 派生重跑后，两版子运行均成功发布三份 Word；超管调试台 `两版本差异对比` 清晰展示三份 Word 的各自 SHA-256、体积、独立下载链接与 N0～N6 检查点输出对比，桌面端 1280×860 布局整洁，**0 个 JS 控制台报错**。

本阶段外部模型与 OCR 真实调用为 **0 次**，新增费用 **$0**，历史直连累计费用保护仍为 **$8.48311548 / $10.00**（余额 **$1.51688452**）。

## M4 全链稳定性压测

本轮对比基线为 `c960392`。25 份真实原件包括 14 份 DOCX 和 11 份 PDF。另组装一份主 PDF 加两份扫描技术规范的运行。压测使用本项目的 N0～N6、确定性模型传输，以及绑定源位置和图片哈希的离线 OCR 回包。浙江主件的两条官网原响应来自已封存运行。其余需要 OCR 的位置使用明确标明未转录的测试文本，离线通过表示节点和 Word 文件结构完整，原件文本覆盖及投标质量仍需核对。

### 通用加固与负例

| 范围 | 修改与边界 | 回归 |
| --- | --- | --- |
| DOCX 检查点 | `reading.py` 将连续、可确定性处理的原生段落和表格每 256 块保存一次。原生块定位、哈希和输出仍按原块生成。OCR 单元独立保存，旧逐块检查点在兼容运行中仍按原布局续跑。批写继续经过现有 Executor 和 PostgreSQL fencing。 | `test_reading.py` 验证逐块与批量输出一致、失败图片独立续跑及旧检查点复用。 |
| PDF 几何与 OCR | `reading.py`、`pdf_text_lines.py`、`pdf_table_geometry.py`、`ocr.py`、`reading_source_review.py` 修正旋转文字顺序、非零 CropBox 裁剪及原图坐标回映。行列顺序缺乏证据的旋转表要求整页读取。全白页面须有渲染像素证据。关键扫描页未读取、接口超时、预算和凭据失败停在 N1。 | `test_n1_boundaries.py` 覆盖旋转、裁剪、跨页续表、合并单元格、纯图、空白，以及有字和无字 OCR 回包。 |
| DOCX 媒体及编辑状态 | 嵌套表与图片按原位置和部件绑定。支持单帧 GIF 和 WebP。WMF、EMF、多帧媒体和未决修订有显式失败位置。批注、书签及页眉页脚分别验证。 | `test_n1_boundaries.py` 含破损或不支持媒体、修订、嵌套图及局部 OCR 降级等边界。 |
| 指定封面与经办清单 | `planning.py`、`format_review.py`、`document_map_usage.py`、`review_document.py`、`operator_summary.py` 在默认自动链中保留可读但漏提的指定封面，提醒经办人核对版式、填写与签章。L1 按文件汇总 N1 未确认图像和页码，附录保留逐处回查。来源读不全、损坏及诊断严格模式仍阻断。 | `test_prescribed_cover_planning.py`、`test_readable_source_degradation.py` 覆盖封面漏提与原件失败以及 N1 告警到 Word 的交付。 |
| 官网 OCR 原响应复用 | `chain.py`、`tender_deepseek_ocr.py`、`tender_ocr_replay.py`、`platform/db.py`、`platform/engine.py` 校验同项目历史真实传输、冻结原件、渲染图、购买记录、日志与原响应。成功响应按当前合同验证后复用。历史局部失败原样进入当前降级判定。启用 `COMPANY_BID_PLATFORM_STOP_ON_NEW_OCR_FAILURE=1` 后，新运行冻结首败停止合同，后续页不再发出新请求。 | `test_tender_ocr_replay.py` 覆盖零新预留的复用、跨项目拒绝、历史失败、证据篡改和新请求首败停发。 |

| DOCX N1 计时 | 块数 | 基线耗时 | 改后耗时 | 状态写入次数 |
| --- | ---: | ---: | ---: | ---: |
| 本地真实招标 | 1,295 | 132.381 秒 | 2.772 秒 | 3,894 → 27 |
| 本地合成件 | 1,144 | 34.103 秒 | 3.246 秒 | 3,447 → 24 |
| 本地合成件 | 2,518 | 247.057 秒 | 4.998 秒 | 7,569 → 39 |

独立 PostgreSQL 18.7 和 Worker 改后实测分别为 1,295 块真实件 10.747 秒、2,518 块合成件 14.801 秒，均成功到达 N1 断点。4 份长真实 DOCX 在同一解析实现下分别走逐块和批量检查点，N1 产物哈希一致。

### 逐份离线成绩单

本次以全部 25 份单件对比。基线 N1 通过 25/25、全链通过 23/25。改后 N1 和全链均为 25/25。组合件也走通了全链。成绩单覆盖的 26 次改后运行共校验 78 份 Word，均可由 python-docx 打开。

酒泉 DOCX 基线保留 N2 内存失败。改后使用默认 200 次共享调用配额的模拟首跑抵达 N2 保护上限。为覆盖后续节点，扩大了单独禁联网测试桩的模拟容量。完整诊断通过时共 308 条模拟预留，其中 60 条为 OCR，正式配额沿用平台原设置。管道防腐巡检的基线 N3 指定封面失败在改后转为待核并发布。所有离线运行的外部费用为零。

组合件另在离线读取配置中启用项目补充件 OCR。主件的两条历史响应加上两份补充件的 36 页模拟 OCR 共 38 次，三份 Word 均可打开。机器可读的逐项记录位于受控的 .local/stability-20261127/acceptance-matrix.json。

| 样本 | 基线 N1／全链 | 改后 N1／全链 | 改后 N1 秒 | 改后模拟／历史 OCR | 遗留或范围 |
| --- | --- | --- | ---: | ---: | --- |
| fujian-credit-data-quality | 通过／通过 | 通过／通过 | 0.47 | 0／0 | — |
| fujian-fair-competition-review | 通过／通过 | 通过／通过 | 0.42 | 0／0 | — |
| fuzhou-fiscal-inspection | 通过／通过 | 通过／通过 | 2.82 | 0／0 | — |
| guancheng-2025-33-native | 通过／通过 | 通过／通过 | 11.00 | 0／0 | — |
| huaibei-2026-platform-operations-main | 通过／通过 | 通过／通过 | 0.55 | 0／0 | — |
| huaibei-2026-platform-operations-qualification-annex | 通过／通过 | 通过／通过 | 0.28 | 0／0 | — |
| huaibei-2026-platform-operations-scoring-annex | 通过／通过 | 通过／通过 | 0.21 | 0／0 | — |
| longgang-hospital-records | 通过／通过 | 通过／通过 | 3.12 | 0／0 | — |
| nanshan-market-events | 通过／通过 | 通过／通过 | 1.50 | 0／0 | — |
| nantou-psychology-services | 通过／通过 | 通过／通过 | 0.40 | 0／0 | — |
| shenzhen-construction-workforce | 通过／通过 | 通过／通过 | 1.19 | 0／0 | — |
| shenzhen-veterans-web-services | 通过／通过 | 通过／通过 | 1.15 | 0／0 | — |
| xinjiang-hardware-ops | 通过／通过 | 通过／通过 | 1.91 | 3／0 | 模拟段待核原文 |
| yunnan-campus-server-room | 通过／通过 | 通过／通过 | 2.59 | 4／0 | 模拟段待核原文 |
| yunnan-education-resources | 通过／通过 | 通过／通过 | 0.85 | 0／0 | — |
| zhejiang-24p | 通过／通过 | 通过／通过 | 18.75 | 24／0 | 模拟段待核原文 |
| zhejiang-74p | 通过／通过 | 通过／通过 | 6.34 | 0／2 | 第 9 页嵌入图待核 |
| zhejiang-12p | 通过／通过 | 通过／通过 | 7.78 | 12／0 | 模拟段待核原文 |
| pipe-network-2024 | 通过／通过 | 通过／通过 | 10.50 | 2／0 | 模拟段待核原文 |
| spec-reference-electrode | 通过／通过 | 通过／通过 | 10.59 | 28／0 | 模拟段待核原文 |
| spec-potential-collector | 通过／通过 | 通过／通过 | 12.77 | 25／0 | 模拟段待核原文 |
| spec-test-pile | 通过／通过 | 通过／通过 | 5.61 | 11／0 | 模拟段待核原文 |
| jiuquan-docx | 通过／MemoryError | 通过／通过 | 17.88 | 60／0 | 模拟段待核原文。单独的模拟容量 |
| jiuquan-pdf | 通过／通过 | 通过／通过 | 23.09 | 16／0 | 模拟段待核原文 |
| pipe-coating-inspection | 通过／REQUIRED_FORMAT_UNREAD_OR_CORRUPTED | 通过／通过 | 5.62 | 9／0 | 模拟段待核原文。指定封面待核 |
| zhejiang-with-two-supplements | 通过／通过 | 通过／通过 | 8.52 | 0／2 | 默认运行冻结两份可选补充件。另测补充件 OCR |

### 禁联网回归

以下测试使用 `.local/m2-venv/Scripts/python.exe`。核心测试通过本地 `.local/phase-c3-blind/pytest_offline.py` 拦截 Python 网络连接。平台测试使用隔离的真实 PostgreSQL 18.7、回环 HTTP 和独立 Worker。

| 运行范围 | 实测结果 |
| --- | --- |
| 读取、OCR、指定封面、地图与消歧、清单及关联格式回归 | 500 项通过，零跳过 |
| `test_runtime.py`、`test_state_snapshot.py`、`test_frozen_source_reuse.py`、`test_version_scope.py` | 135 项通过，零跳过 |
| `test_ocr.py`、`test_rendering.py`、`test_l1_high_risk_rendering.py`、`test_review_document*.py` | 131 项通过，零跳过 |
| `test_m2_platform.py`、`test_m3_platform.py`、`test_m4_web.py`、`test_m3_quotas.py` | 28 项通过，零跳过。既有 Starlette TestClient 弃用提示 1 条。 |

首轮并行运行出现 Windows 提交内存不足、子进程启动失败及 PostgreSQL 短时恢复。首轮核心命令 493 通过、7 失败，首轮平台命令 17 通过、6 失败、6 错误。额外扩大到全库的测试尝试在资源不足时退出，未取得完整统计。首轮详细异常回显了本机隔离测试库连接设置，复测禁用了详细回溯。上表为缩小并发后完成的回归。逐次记录保存在 `.local/stability-20261127/`。委派的三项实施检查均使用 GPT-6.2 Sol 高推理档，范围为封面与清单、DOCX 检查点和边界复验，外部模型及 OCR 流水线调用为零。

```powershell
$python = '.local/m2-venv/Scripts/python.exe'
$offline = '.local/phase-c3-blind/pytest_offline.py'
$env:PYTHONPATH = (Resolve-Path src).Path
$pattern = 'reading|ocr\.py|tender_deepseek_ocr|tender_ocr_replay|n1_boundaries|prescribed_cover|readable_source_degradation|layered_review_document|operator_summary|format_review|format_navigation|document_map|bounded_resolver|clean_default_chain|contract_review_slots|material_recall_mainline|pending_response_body|pdf_table_geometry|native_layout'
$tests = Get-ChildItem tests -Filter 'test_*.py' | Where-Object { $_.BaseName -match $pattern } | ForEach-Object FullName
& $python $offline -q --tb=no $tests
& $python $offline -q --tb=no tests/test_runtime.py tests/test_state_snapshot.py tests/test_frozen_source_reuse.py tests/test_version_scope.py
$review = Get-ChildItem tests -Filter 'test_review_document*.py' | ForEach-Object FullName
& $python $offline -q --tb=no tests/test_ocr.py tests/test_rendering.py tests/test_l1_high_risk_rendering.py $review

$env:COMPANY_BID_M2_TEST_DSN = (Get-Content -Raw .local/m2-postgres/test-dsn.local).Trim()
Remove-Item Env:COMPANY_BID_DEEPSEEK_API_KEY, Env:DEEPSEEK_API_KEY, Env:COMPANY_BID_PLATFORM_BACKEND -ErrorAction SilentlyContinue
& $python -m pytest -q --tb=no --show-capture=no tests/test_m2_platform.py tests/test_m3_platform.py tests/test_m4_web.py tests/test_m3_quotas.py
```

### 浙江官网全链实跑

2026-11-27，以真实 API 创建独立运行 `992974f96e514040be3d2a0d3f0a3687`，由 `127.0.0.1:8000` 后的独立 Worker 执行。初始占用 `8.48611548 USD`，新 run 冻结硬上限 `1.50 USD`，合计上界 `9.98611548 USD`。

| 节点 | 状态 | 节点耗时 |
| --- | --- | ---: |
| N0 | 通过 | 1.895 秒 |
| N1 | 通过，74 页 | 53.193 秒 |
| N2 | 首败停止，`NODE_EXECUTION_FAILED` | 1.587 秒 |
| N3～N6 | 未运行 | — |

N1 同项目认证复用两条已购 OCR 原响应，新增预留 0。第 9 页保留一处局部图像待核记录。第 31 页保留两张原生表格、读出等号，未映射字形为 0。历史 run 的状态引用保持一致。

正式 Worker 在 N2 建立 `SkeletonDigest` 时，冻结原件摘要的 JSON 序列化抛出 `MemoryError`。实跑时仍有旧版基线复测并行，Windows 同期还出现页文件不足及进程启动失败。运行在建立首个持久单元和外部传输前终止，已保留冻结产物、失败栈、日志和 trace。关闭其它本轮测试任务后，从同一 N1 输出哈希和通过验证的源产物做禁联网复验，N2 以确定性传输通过，耗时 5.308 秒。首次离线复验因隔离目录缺少旧产物引用而被完整性校验拒绝，随后镜像了经哈希核对的引用。

正式发布记录为 0，本次模型和 OCR 真实传输均为 0 次，费用保护新增 `0 USD`。累计占用 `8.48611548 USD`，余额 `1.51388452 USD`，上限 `10.00 USD`。浙江离线 N6 三份 Word 均通过结构读取。渲染离线《待补清单》得到 33 页，L1 占前 5 页，第 9 页原件的图像待核提醒出现在清单第 5 页。

## 2026-11-27 浏览器闭环实测

### 零费用浏览器验收

- 使用独立 PostgreSQL `company_bid_browser_1f975a883e80`、PG 端口 60890、回环 HTTP 端口 60891、受控文件目录和独立离线 Worker。Playwright 在 Chromium 中以管理员登录，通过页面新建项目、上传原生 PDF 和补充资料，只选择其中一份补充资料。运行自动轮询至 N0～N6 全部成功，页面展示 L1，并从三张成品卡片下载 Word。
- 新建独立项目并开启写标前核对。N3 暂停后填写核对项，上传项目私有 PNG 凭证。缺字段时表单提示，提交完整信息后生成 N4 子运行。子运行复用 N0～N3，后续三节点成功并通过页面下载三份 Word。六份下载件均通过浏览器记录的 SHA-256、字节数和 python-docx 读取核验。
- 在独立项目模拟 N1 OCR 失败，页面同一运行断点续跑返回 HTTP 200，N0 仍有效。原 OCR 预约留档，续跑没有发出第二次 OCR 传输。另在 N1 调试暂停后通过页面继续，运行成功。超管页面的节点时间线、调用尝试和脱敏检查通过。
- 回归修复包括补充资料默认未选及提交清单一致性、批量上传部分失败后的列表刷新、社保证明结构化字段、已识别原件截止时间显示、N3 核对暂停时的调试操作，以及管理员可选的节点暂停。自动链默认执行全程。整轮为 17 次模拟模型传输、1 次模拟 OCR、零次外部传输。完整通过记录和截图位于 `.local/m4-browser-offline-20261127/153435-355747/`，截止时间最新构建的单独复验位于 `153805-596140/`。早期 readiness 超时、上传等待超时和重试结果断言差异的现场均在相邻子目录保留。
- 可复用页面断言位于 `frontend/tests/workbench-browser.cjs`。使用 Node 20 和 Playwright，配置 `BROWSER_BASE`、`BROWSER_ROOT`、`BROWSER_USER`、`BROWSER_PASSWORD`、`BROWSER_CANARY`，再从仓库根执行 `node frontend/tests/workbench-browser.cjs`。本机隔离 PostgreSQL、合成件和网络限制由 `.local/m4-browser-offline-20261127/run.py` 装配。

### 官网环境与恢复

历史平台账本中有 4 次已开始的 OCR 传输，每次保留 `0.00150000 USD`，与平台外既有保护占用 `8.48311548 USD` 合计为 `8.48911548 USD`。本轮在 `.local/m4-e2e/start-workbench.ps1` 中将单次传输上限设为 `1.45000000 USD`，PostgreSQL 内的共享传输限额设为 `1.51688452 USD`，启动时清除 `COMPANY_BID_PLATFORM_STOP_ON_NEW_OCR_FAILURE`。共享限额覆盖各生成任务已开始的真实传输和独立资料 OCR 预留。单次限额在传输前执行，旧运行自身冻结配置另行保存。

基线 `97a11e0` 缩短了临时文件名，运行指纹随源文件变更而变化。使用 `bb3e894` 的归档代码重建并比对旧执行器清单，验证全部指纹、冻结配置以及原 N0、N1 检查点。启动脚本提供经复核的两版完整清单。只有旧冻结清单与当前实际构建清单均逐项匹配才可续用旧产出身份，正常原件、检查点和配置校验继续执行。兼容配置和校验记录保存在 `.local/m4-e2e/`。

### 浙江原运行的 N3 断点恢复

项目 `8523ab4ff61b43b088c16fb5f2c045a8`，运行 `992974f96e514040be3d2a0d3f0a3687`。15:39 从 Web 页面点击「断点续跑」，HTTP 200。N0、N1 复用，零新增 OCR。N2 通过，40 次官网模型请求合计估算 `0.51218340 USD`。N3 在原表字段映射失败处停止，7 次请求合计估算 `0.06110010 USD`。累计为 `9.06239898 USD`，余额为 `0.93760102 USD`。

失败的映射候选把允许事实关联到允许空格，但引证的原表标签坐标与该空格的相邻关系不符。修复将此类映射保留为待填，保留原表、确定性填项和第一次失败。重新执行前在断网副本通过 PostgreSQL 传输记录与受控捕获校验相同的请求、完整响应、原校验失败和已结算费用。N3 整节点断网复验成功，原有 393 个成功单元的输出哈希逐项相同，原失败候选保留，外部调用为零。回归覆盖不允许的目标、篡改请求或响应、传输失败及有效候选重放。

重启时复核 N0～N2 的现行版本完全一致，保存包含通用映射降级修复的执行器清单。16:30 从同一页面再次点击「断点续跑」，HTTP 200，历史两次失败留在独立尝试记录。首次恢复界面截图、第二次恢复界面截图及账本均在 `.local/m4-e2e/browser-live/`，断网整节点复验证据位于 `.local/m4-e2e/n3-recovery/99e26b80e7/`。

### 2026-11-27 暂停断点

- 浙江原运行在 N4 已保存全部 99 个单元，包括两段官网正文，提交节点时触发冻结的 3600 秒执行上限。原运行保留失败状态。页面「断点续跑」返回 HTTP 200 并打开恢复子版本 `eb835082fb2f4afc8d955245134efd92`。子版本复用 N0～N3 和 99 个 N4 单元，零新增模型和 OCR，N4、N5、N6 分别耗时 4.362、3.592、31.265 秒，最终 N0～N6 全绿。断网完整复验证据在 `.local/m4-e2e/time-recovery/d45f2f823e/`。真实浏览器下载与 WPS 只读渲染在 `.local/m4-e2e/browser-live/2026-11-27T08-52-35-767Z-observe/`。
- 三份下载件经哈希、python-docx 和 WPS 验证。投标文件 82,796 字节、99 页、17 张可编辑表格。待补清单 68,127 字节、30 页，L1 占 8 页，原件第 9 页嵌入图待核提示位于清单第 8 页，页面 L1 也可见。办理与诊断附录 221,636 字节、733 页。检查的泄漏标记均未命中。原件第 31 页在 N1 保留两张原生表及 3 个等号，未映射字形为零。N2 将两表关联至商务办理和附件条款，原生表未作为指定应答表进入投标 Word。
- 副项目 `2bf7b07806964362b700b3b0442ab9c6` 仅选择主件，运行 `56c6843039624619a972c4542e64d8d0`。首次执行因历史严格模式包装错误码而拒绝认证复用。修复仅在旧运行确实冻结首败停止政策且原证据完整时支持该包装码，两种原错误码均留证。断网复验通过后，页面单步执行到 N1 并暂停，复用 `10410dfda1424590b3c6443460a2ad3d` 的第 1、9 页原响应，局部图保持待核。N1 复验耗时 3.464 秒。未勾选两份扫描补充件，未启动 N2，新增模型和 OCR 均为零。页面证据在 `.local/m4-e2e/browser-live/2026-11-27T08-58-31-753Z-secondary-step/`。
- 本轮浙江新增 56 次官网模型请求，N2、N3、N4 估算分别为 `0.51218340`、`0.20287350`、`0.01021680 USD`，合计 `0.72527370 USD`。累积保护占用 `9.21438918 / 10.00000000 USD`，余额 `0.78561082 USD`。本轮新增 OCR 为零。
- 用户要求暂停。WPS 已定位投标文件物理第 79 页的空白正文，由独立分页符段落造成。分页修复、N6 零费用重发和重验、最新前端浏览器及完整 PostgreSQL 回归、最终默认配置重启、本地提交待恢复后完成。已中止本轮尚未结束的 PostgreSQL 批量回归。工作台和 Worker 在线且空闲，仍使用副项目验证时的新任务 OCR 页数为零设置。

### 恢复后的浙江 N6 重发与验收

生成章节的分页属性移到章节标题，消除独立分页符段落占满一页的情况。普通下级标题和原件版式的分节规则保留。正式工作台于 20:45 恢复正常 OCR 配置并启动。浏览器在项目 `8523ab4ff61b43b088c16fb5f2c045a8` 的成功版本 `eb835082fb2f4afc8d955245134efd92` 选择「从指定节点重跑」，以 N6 创建子版本 `900f9b9783254b91848f86eb0077c93c`。请求返回 HTTP 201，节点全部成功，N6 耗时 26.031 秒。

子版本的 N0～N5 输出引用与父版本逐项相同。N6 记录新版渲染器指纹 `503500d4b5c29ada0047a069a8af975e34227deafe54f7d2a9617ebde9eea068`。子版本的模型、OCR 和费用额度全为零。PostgreSQL 记录的新增传输尝试为零，重发前后账本文件 SHA-256 一致。累计保护占用仍为 `9.21438918 / 10.00000000 USD`，余额为 `0.78561082 USD`。

| 浏览器下载件 | 字节数 | WPS 只读导出页数 | 验证结果 |
| --- | ---: | ---: | --- |
| 投标文件 | 82,803 | 98 | 原第 79 页的空白消除，保留 411 个非空正文段落和 17 张原生可编辑表格 |
| 待补清单 | 68,127 | 30 | L1 占 8 页，原件第 9 页的嵌入图待核在清单第 8 页 |
| 办理与诊断附录 | 221,636 | 733 | 60 张原生表格，10,230 个非空正文段落 |

三份文件均经浏览器下载、SHA-256、python-docx、WPS 只读导出和全页空白筛查。三份文件均未发现空白页，抽查正文原空白处的前后页和清单 L1，检查的泄漏标记均未命中。页面 L1 与 Word 清单均保留原件第 9 页的待核提示。第 31 页的原生表及等号继续由同一 N1 检查点保留。附录共 733 页，供按项追溯。投标文件中的待补项仍需经办人复核。

重发截图 `before-rerender.png`、`terminal.png`、`l1-page-9.png`，下载回执 `receipt.json`，WPS 及结构校验 `docx-render-check.json`，全页筛查 `pdf-layout-scan.json`，以及账本和版本复用证据均在 `.local/m4-e2e/browser-live/2026-11-27T12-45-58-506Z-rerender/`。WPS 导出通过 Windows PowerShell 的 COM 接口执行，PowerShell 7 缺少脚本使用的 `Marshal.GetActiveObject`。

恢复后重新构建前端并跑完隔离 Chromium 验收。7 项检查含模拟岗位问卷，覆盖自动出稿、写标前核对、失败续跑及调试暂停续跑。数据库冻结了 3 份预期输入快照，6 份浏览器下载文件均通过哈希和结构验证。17 次模拟模型和 1 次模拟 OCR，实际外部调用与新增费用均为零，普通日志未命中测试标记。记录在 `.local/m4-browser-offline-20261127/204136-752202/acceptance.json`。

### 最终回归和运行状态

- 外网禁止的核心和 Web 测试共 471 项通过，无跳过。首轮完全禁止套接字，470 项通过，Windows 的 Web TestClient 创建本机自连接时有 1 项失败。复跑仅放行回环，保留外网拦截，完整套件通过。两个回执分别在 `.local/m4-e2e/workbench-core-evening.log` 和 `.local/m4-e2e/workbench-core-loopback-evening.log`。
- 在独立真实 PostgreSQL、回环 HTTP 和离线 Worker 上运行平台、额度、Web 及恢复整组测试，35 项通过，无跳过。回执在 `.local/m4-e2e/workbench-platform-evening.log`。两组最终日志各有 1 条已存在的 Starlette TestClient 依赖弃用提示。
- 正式工作台 `http://127.0.0.1:8000/app` 和独立 DeepSeek Worker 在线。登录页返回 HTTP 200，正式任务与资料识别队列均为空。启动回执记录每运行上限 `1.45 USD`、共享平台账本上限 `1.51688452 USD`，采用正常 OCR 配置，`STOP_ON_NEW_OCR_FAILURE` 未设置。副项目保留 N1 成功后的调试暂停状态。

## 2026-11-28 招标附件与历史响应

从本地代码 `31c1942` 起，创建制作版本时可分别选择招标主件、招标人发布的附件及投标人补充资料。多份招标文件按所选顺序冻结，主件提供项目身份，附件作为招标来源逐页读取。如果之前将同一文件归入了项目补充资料，可按招标用途重新登记，并在新版本选择。旧运行保留当时的输入和结果。

`0575560` 增加同项目同主件的历史模型响应选择。工作台冻结所选历史快照。Worker 在 N2 提取、N3 规划或 N4 写作遇到相同请求时，核对原件、实际请求、付费记录、成功单元及 trace，再用现行校验器复验。通过后直接使用并记录来源。发现同一已付费请求的捕获或校验冲突，会留下原因并停在该节点。经办可从运行详情查看阻断位置。原任务的费用、失败和已发布文件保留。

真实隔离 PostgreSQL、回环 HTTP 和独立 Worker 的合成适配器回归通过 48 项，另行验证了从 N3 派生至 N6 的父链复用。可在独立平台测试库运行 `python -m pytest -q tests/test_platform_model_response_reuse.py`。真实资料的审核记录、逐笔调用和 WPS 成品保存在受控目录 `.local/overnight-qa/reviewer-takeover/`。上线、历史发布和局部重演按各运行回执分别核验。

### 评审索引、授权书与实物复核

`26836a4` 起，评审表中可确认对应的公司证照页使用 Word 页码域直达扫描图。评审条件、缺件、原件有效期与公司资格继续分别核对。授权书按本投标人的有据事实填写声明中的公司和法定代表人，具备实测空间时在单位章旁打印公司名称。`beef670` 将该行的实际用印和个人签署分别列为办理事项。自拟承诺可以在章首标记同一确认编号，清单和附录继续保留办理动作。

从 `d6eb602` 起，使用 Windows PowerShell 运行 `scripts/export_word_pdf.ps1` 时，收据列出所请求的应用、实际 Office 可执行程序、导出 PDF 的应用元数据和文件哈希。WPS 注册为 Word 自动化对象时，请求 Word 的验收会在打开文件前报告引擎不符。独立 Word 分页须另外取得 Word 的实测结果。

防腐巡检回归件以 `9fc2bd5` 的 N3～N5 和 `26836a4` 的 N6 取得三份 WPS 实物。对应主链的新 N3 高危复核请求发生变化，原响应无法认证该请求。复核者可依据原前置版本继续验证渲染，新版全链须从该节点取得与当前请求相符的结果。两条路径分别保留收据和检查点。

`e5278b6` 增加合同异议的递交办理项。招标原文要求有异议时随标填写商务偏离表，且该要求可定位时，经办清单列出对应的表名、原文编号和明确的漏交后果。特别条款和适用标段须分别核对。经办人决定本次是否存在异议。防腐样本的清单第 2 页指向主稿第 5 章和附录原文 096。

### 合同原文、业绩逐包复核与报价办理

`79b95b4` 将已读、能证成签约或履约用途的合同孤段按同一条款组织到附录。每项带原件位置及父条件。跨章明确要求随标签署、填写或提交合同及附件时保留投标去向。角色或阅读有冲突时保留待核。业绩办理表按实际嵌入主稿的证明组列出组内页序，分别引用资格和评分条款，区分择一、并交及组合待核。`b6648eb` 按可认证的原表字段分别说明总价、分项价的税口径和单位。原文要求两个有效期一致且写出不同起算点时，经办清单并列依据，由经办核对有效澄清。

防腐样本按正式默认配置离线复验，在 N3 第三组格式消解处需要新的响应。另建离线审阅配置，格式消解上限为两组，关闭高危等效性判定，保留独立初筛与程序来源扫描。该分支认证 24 笔 N3 和 10 笔 N4 历史响应，完成 N3～N6，无新增官网模型或 OCR。52 个原格式疑点的源块均可由 33 个合同办理项反查。52 条高危待核仍在附录。三份 WPS 审阅件为 118、13、252 页，6 组 22 页业绩图均与已核原件对应。受影响范围在冻结源码上禁网运行 pytest，813 项通过。

默认配置恢复时，从相同冻结原件及有效检查点建立新运行，对变更请求取得相应响应，保留既有失败和历史用量。审阅版可由受控目录 `.local/overnight-qa/reviewer-takeover/full-review/strict-offline-branch/b6648ebdc6f8/` 回查默认停点、配置差异、认证回执、WPS 文件哈希及测试输出。历史默认运行及发布记录保持原状态。

主审复核原 PDF 附件目录时发现，四个可见名称对应两种 Word 原始字节，分别为开标一览表和同项目采购文件。该批 N5 来源、要求及办理动作均未登记独立开标表。按原冻结范围的对照评分可保留，整份签收另待嵌入来源、平台填报及电子签章去向核验。后续扩充来源须建立新的输入版本，同时辨别独立表式和采购全文的重复载体。受控原件核对见同目录的 `chair-original-embedded-source-inventory.json`。

### 2026-11-29 招标 PDF 中独立 Word 表式的接入与办理

`55fbbb2` 原生识别可核实的 DOCX 平台填报域，原来源、位置和指令存入受控读取凭据，正文保留表格标签和原字签章说明。`68ede08` 与 `dd786f1` 支持在制作页列出已选 PDF 的内嵌附件，按原字节下载，由经办选择哪些作为招标来源参与本次制作。相同字节保留各自的父件与别名。新运行冻结所选文件、父子哈希及来源关系。`bd6df6c` 从 N1 认证信息生成 N3 办理项，经 N5 来源身份校验后，在经办清单及附录呈现字段、原位置与可见的签章文字。归属不清的字段保留位置待核。

防腐真实 74 页原件中的两份 Word 已逐字节核对。新来源组合在独立恢复中完成 N0、N1，开标表的 10 个单元有 5 个待填位置。首次结构地图请求随新范围改变，断点为 N2 的 `document-map-segment-01`。原输入范围的 42 个提取窗口可复用，原结构地图的受控请求与账本摘要冲突继续留证。原范围 N5 在新 N6 重排的三份 Word 所有内部部件与已签稿相同。扩充来源后整份质量仍待实测。

独立对照把同一份开标表原始字节嵌入原生测试 PDF，通过隔离 PostgreSQL、HTTP、离线 Worker 和 WPS 核对 N0～N6。清单首页和附录首页用同一编号列出五个字段及原件位置，投标人处保留电子签章。冻结代码的 53 个受影响测试文件禁网回归共 1,017 项通过，另有 2 项主审实物及工作台复验通过。受控回执在 `.local/overnight-qa/reviewer-takeover/full-review/embedded-chair-e2e/dd786f175437/主审复验.md`。本次无新增外部模型或 OCR 调用，正式 API 与 Worker 版本尚未切换。

### 技术方案中的拟用辅助记录

`1373ebd` 支持从拟实施方案导出可编辑的辅助空表。须能在同一技术条款及标题范围绑定原件引用、明确配套办理的正文、同行名称、字段与填报或交接动作。采用指定附件格式、跨章跨行、同名字段冲突或字段待确认时保留原指导文字。空表可见标明供实施时填写。

防腐旧审阅范围的签名 N5 重排后，WPS 第 96 个物理页保留巡检记录指导表。第 97 页既有主记录七列，新增原始测量记录六列、待复核清单五列，各有两行空白。两表的用途与字段来自拟案，投标人另需取得的设备专用手册和任务大表仍待核。主稿的全部旧正文块和 47 个图片部件保持，待补清单及附录各部件一致，WPS 主稿 119 页，126 个普通目录链接与目标页脚对应。冻结版本禁网回归 391 项通过。受控完整 Word、实页和原件查验在 `.local/overnight-qa/reviewer-takeover/full-review/technical-aux-chair/1373ebd2df5e/主审复验.md`。

### 招标原文换行与自拟技术标题

`70c6f8b` 改进 N3 的自拟技术题。原件行末切断的日期区间、词语或条款说明可回到同一条完整原文提取明确短题。固定标题、显式表栏与正文解释分别保留原有语义。存在多个动作或条件时使用可信短题或带原编号的通用题，全文继续用于写作。

主审从相邻两个版本分别用防腐旧范围的同一 N2 和既有审阅配置做禁网验证，N3 各认证 24 个历史响应。110 个章节、368 条要求、10 个写作单元的准备包只有三个自拟标题变化。N4 的 7 笔请求仍可认证，3 笔请求随标题改变。按原顺序认证 5 个写作响应后停在第一笔变更请求。受影响测试 518 项通过。完整含两张辅助空表的上版审阅稿仍保留旧标题，其三件 Word 均与同期认证 34 笔 N3/N4 的全链输出逐部件一致。增加开标表的真实组合在最终版本 N0/N1 成功，停在 N2 首个全本地图请求。受控核对见 `.local/overnight-qa/reviewer-takeover/full-review/heading-chair/70c6f8b3d659/主审复验.md`。

### 评审索引与指定表栏

`ff8520a` 按采购原件、评审行和已装配表格的来源关系定位总报价、分项报价与服务期限栏。签章和全文性评审保留逐处检查，人员安排与证明分开核验。来源不同、用途不符或候选不唯一时保留待核。该改动进入 N6 节点版本。

主审在防腐原来源范围复用冻结 N5，重排三件 Word 并用 WPS 实导。119 页主稿内，19 行评审索引有 18 个页码域，均指向相符页脚。原报价栏在物理第 18 页，分项价在第 19 页。期限栏仍有待填事项。126 个普通目录链接核对通过，47 个媒体部件保留，另两份 Word 逐部件一致。冻结禁网回归 403 项通过。原件的独立价格评分项尚待补入综合索引。主审证据见 `.local/overnight-qa/reviewer-takeover/full-review/index-chair/ff8520a003af/主审复验.md`。本次核验覆盖 WPS，Microsoft Word 独立分页待测。

### 价格评分、证据归属与来源迁移

`3d75e4f` 将采购原件明确给出的独立价格评分行纳入系统自编索引。指定索引按原件处理。按防腐旧范围冻结 N5，WPS 实导 120 页，20 行索引、19 个页码域和 126 个普通目录链接均完成核对。新增行显示标准分并跳至总报价栏，实际报价仍待经办填写，未计算投标人得分。冻结回归 415 项通过。Microsoft Word 常规入口返回 WPS，单独激活 Microsoft 应用类报 0x80080005，未取得独立分页。受控稿与页码见 `.local/overnight-qa/reviewer-takeover/full-review/index-chair/3d75e4f3a32e/主审复验.md`。

新师大初次闭卷及后续各次恢复分别留存。原恢复运行完成 N2、N3，N4 保留六个成功写作单元，在一项混入保证金办理的写作任务停止，未发布 Word。独立按采购原件抽核 37 项，六项有具体响应位置，29 项只有预警或局部落位，两项缺完整落点。采购人十一项评分聚合成一个附件要求，六组业绩资料被送入体系认证章节。两项独立资格门槛由高危审核捕获。详见受控 `new-holdout/credit-restored-20261129/主审运行复核.md`。

`2efbdfb` 在 N3 对照认证章节与原件来源约束材料装配，制止异类业绩证明落入证照章节，保留原件、逐项问题与经办处置。证书类别及条件按原要求填写。对原生表格中可独立定位的投标保证金办理，生成来源明确的经办动作，混合要求中的其他义务另存待核。冻结材料复验从错挂 22 页降至 0，写作任务从 15 个减为 14 个。离线复验认证既有六个成功写作响应及逐块输出，其他八个单元尚无历史传输。默认高危等效复核的输入随落点变动，离线诊断关闭该步的结果单独留证。

`a8308aa` 及 `1cbe3ef` 支持在已迁移的项目存储中重新认证既购模型响应与投标 OCR。逐一核对历史 N0、同项目来源注册、完整运行相对路径和当前文件。防腐新来源组合的第一个正式运行停在 N1 来源路径鉴权，零外部传输。修后用相同输入在隔离 PostgreSQL 认证原九页及其响应，七页通过，另两页保留原页面处置。受控证据见 `.local/overnight-qa/reviewer-takeover/full-review/corros-live/ocr-binding-review/复验.md`。

### 防腐开标表和学校采购的实际恢复

防腐主 PDF 加内嵌开标表，保持既有材料快照。版本 `1cbe3ef` 的独立 Worker 完成 N0 至 N2，50 个提取窗口完成，33 个模型响应认证复用，新增 13 笔模型传输、零 OCR。13 笔逐一对照同项目历史请求均为首次发出，按用量估算合计 0.1855188 美元。N3 将单独提供的非合同开标表送进 PDF 合同栏目审查，保存失败状态，发布文档为零。主审记录位于受控 `corros-live/1cbe3efb8507/independent/`。

学校样本上次恢复的地图请求留有完整发出报文摘要，普通诊断捕获按既有隐私规则脱敏。`60e3a35` 同时核对原始请求摘要和按相同规则生成的诊断副本，保留响应、来源和验证条件。版本 `1df8938` 用原件和已有公司快照新建运行，在隔离 PostgreSQL、真实 HTTP 及禁外网 Worker 中成功完成 N0～N2，认证五页既有 OCR、52 个模型响应，完成 50 个提取窗口，新增预留和外部传输均为零。N2 后按申请保存调试断点。`1df8938` 另修正泛化办理说明覆盖专项资格要求的误判。学校原先漏出的企业资质等级回到经办清单复核。主审在受控 `new-holdout/formal-planning-recovery/1df8938c0795/` 保存节点凭据及采购日期和三张证书图的逐项对照。
