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
