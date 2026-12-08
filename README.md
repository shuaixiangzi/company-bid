# 公司内部标书制作系统

项目规划始于 2026-11-10。独立项目目录为 `F:/company-bid`。M1.5 核心流水线在 `809038d` 带条件毕业，平台底座的环境、接口及验收命令见 [M2 运行底座](docs/16-m2-runtime.md)。历史正文和样本质量证据见 [整链改造与诊断验证](docs/09-full-chain-migration.md)。

目标是让固定一家公司的 2～3 名同事同时使用：提前维护公司资料，每次上传招标文件及可选补充资料，系统自动读取、整理要求、生成目录、编写正文、装配附件，最后下载可编辑 Word 和待补清单。目录与正文在线下修改。

2026-11-12 已迁移至 F 盘。后续开发和新运行以 `F:/company-bid` 为根；`E:/company-bid` 仅保留指向新目录的目录联接，以兼容已有冻结路径和 Python 启动器。原有代码、未提交修改、资料、日志及检查点均已保留，E 盘原副本已移除。迁移校验记录位于 `.local/evidence/storage-migration-20261112/`。

## 已确认的产品决定

- 固定一家公司的 2～3 人使用，不做公司主体选择、比对或核验。成员仅查看和操作本人的项目、标书及生成记录；超管可查看全部。
- 公司公共资料库共用，由超管维护；每个人上传的项目补充资料随项目隔离，不自动成为公共资料。
- 公司资料提前上传，包括资质、人员、业绩等；每次制作冻结所用资料版本。
- 中间目录自动生成和校验，不设置在线编辑、逐章审批或目录确认步骤。
- 缺公司证明、报价或其他人工信息时，仍交付明确标注缺项的 Word 和待补清单。
- 公司事实不能编造。技术方案可以依据招标要求起草拟实施方法，与已具备的能力和历史业绩明确区分。
- 每次生成对应独立版本；下载内容不因后来重跑而改变。
- 日志、trace、节点输入输出、每次外部调用和重试均可追溯。
- 支持失败断点续跑、单节点执行和退回任意前置节点重跑，保留调试前后结果。
- 招标原件优先原生读取。招标页图与选中的公司证明需要 OCR 时使用 DeepSeek 官网独立 OCR 接口，关键招标文字或表格关系未读时保留失败位置。[读取节点说明](docs/03-pipeline-nodes.md)

合同正文含可辨认的编号时，系统在提取前记录每条的原文范围。新任务优先按完整条款分窗，超长条款按子项分开。位置表和分窗验证见[要点提取说明](docs/10-extraction-design-reuse.md)。

N2 也会从原生资格章节和人员评分表列出逐项核对清单，保留岗位、共同备注、适用前提和原文位置，再与模型实际返回的要求和材料提示比较。酒泉样本的核对结果见[资格与人员评分复验](docs/10-extraction-design-reuse.md#资格与人员评分的原文复验)。

## 公司档案智能助手

公司档案中心和对话式档案助手分别位于 `/app/company` 与 `/app/company/assistant`。成员与超管共享公司已启用资料，各自保有对话、上传原件、草案及导出件。侧栏顶部按钮可收起导航，浏览器会记住宽度。

档案助手每批可免费预检合计最多 500 页。已上传的标书可在原对话中要求重新预检；扫描页先显示 OCR 报价，确认后开始识别。

档案助手沿用平台 PostgreSQL 与受控文件根目录，启动前运行现有数据库迁移至 `018_archive_multi_vectors.sql`。检索默认离线 `local`（`bge-small-zh-v1.5`），设置 `COMPANY_BID_EMBEDDING_PROVIDER=hybrid` 与 `COMPANY_BID_DASHSCOPE_KEY_FILE` 可启用阿里云百炼 `text-embedding-v4@512` 多粒度 MaxSim + `qwen3-rerank` 精排（超时自动降级本地），本机预览器 `.\.local\start-local-try.ps1` 在 `deepseek` 模式下检测到密钥文件会自动启用 `hybrid`；说明见[档案检索说明](docs/23-company-archive-organization-guide.md#离线混合检索)。超管可通过 `GET /company/archive/health`、`POST /company/archive/outbox/drain`、`POST /company/archive/integrity-audit`（或 `python -m company_bid.platform.admin` 对应子命令）查看百炼独立账本、补偿延迟向量队列及巡检原件完整性。设置 `COMPANY_BID_PLATFORM_BACKEND=offline` 可离线使用确定性驱动。官网模式使用 `deepseek`、钉版 Harness 及既有 `COMPANY_BID_SEMI_FINISHED_NODE`、`COMPANY_BID_SEMI_FINISHED_DSH_CLI`、`COMPANY_BID_SEMI_FINISHED_KEY_FILE` 配置。用 `COMPANY_BID_ASSISTANT_MAX_USD` 设置模型与 OCR 的共享美元上限。识别和入库分两次确认。重启后从历史对话续聊，受控会话和账本随平台存储保留。

## 阅读顺序

| 文档 | 内容 |
|---|---|
| [现有项目审视](docs/01-existing-system-review.md) | 已核实能力、实际缺口、保留与放弃的设计 |
| [产品与交付边界](docs/02-product-scope.md) | 使用流程、缺项规则、界面和文档交付 |
| [流水线与节点合同](docs/03-pipeline-nodes.md) | 各节点输入、输出、校验、失败与局部重试 |
| [架构与数据](docs/04-architecture.md) | 单机部署、队列、并发、版本、事务与备份 |
| [日志与调试恢复](docs/05-observability-and-debugging.md) | trace、受控输入输出、单步、续跑、退回重跑 |
| [实施与验收计划](docs/06-delivery-plan.md) | 从真实文档原型到三人并行的实施顺序和门槛 |
| [旧设计复用与原格式核对](docs/08-legacy-design-reuse.md) | 旧实现的实际接线、可借鉴合同与不能照搬的部分 |
| [要点提取专项复核](docs/10-extraction-design-reuse.md) | 新旧读取、分窗、引用、查漏、校准、并发与恢复的逐项比较 |
| [资料匹配与来源核对](docs/11-material-matching.md) | 近义词、候选检索、证明条件、装配入口和逐条恢复的范围 |
| [通用主链改造与 M1.5 收口总计划](docs/12-generalization-and-m15-exit-plan.md) | 停止逐页打补丁、转向通用结构理解、分级降级与零补丁盲测收口 |
| [全本结构地图、有界消解与降级规格](docs/13-document-map-and-degradation-spec.md) | Document Map、有界歧义消解、软换行归一化与硬停/降级边界 |
| [高危防漏审计与经办人三级清单规格](docs/14-recall-audit-and-checklist-spec.md) | 高危废标区二通道防漏、三级待补清单瘦身与陌生标书盲测协议 |
| [M2～M5 平台化交付路线图](docs/15-platform-delivery-m2-m5.md) | M1.5 冻结后的数据库/Worker、资料库、最小网页与三人部署验收 |
| [M2 运行底座](docs/16-m2-runtime.md) | 独立 PostgreSQL 迁移、FastAPI、Worker、测试矩阵与启动 |
| [M3 公司资料库与自动全链](docs/17-m3-library-and-automatic-pipeline.md) | 资料入库、流式上传、运行快照、可选写标前核对及接口验收 |
| [M4 最小可用 Web 界面与超管调试台](docs/18-m4-web-ui.md) | 四个 Vue 页面、同源 `/app` 托管、双版本对比与浏览器端到端验收 |
| [业绩条件核对与原表销项](docs/20-business-proof-and-saved-word-reconciliation.md) | 业绩逐条件判断、保存后原表回读销项与偏离表集中决定 |
| [商务半成品 Agent 路线转向规格](docs/22-agent-semi-finished-business-pivot.md) | 冻结旧规则管线与重审查门禁，转向商务半成品 Agent、千份套包级档案检索与零费用确定性轻护栏 |

## 核心流程

```mermaid
flowchart LR
  A[上传招标文件] --> B[解析与必要的 OCR]
  B --> C[提取要求和格式规则]
  C --> D[匹配公司资料并自动编排目录]
  D --> E[编写章节与填表]
  E --> F[核对内容并装配附件]
  F --> G[生成 Word 和待补清单]
  G --> H[下载后线下修改]
  M[预维护公司资料] --> D
```

调试与正式运行使用同一套节点和执行器。调试分支只改变执行范围和冻结配置，不引入第二条生成链路。

新自动任务提供《投标文件》《待补清单》和《办理与诊断附录》。清单首页列经办必办事项、高危漏项和待核表式，正文待补明细与标书的 `M-` 编号对应。合同履约提示、手续与来源诊断可在独立附录按编号回查。

## 从本地核对写标前的项目信息

自动链的 `company-bid --root <受控运行目录> --config <配置> create --input <清单> --review-before-writing` 会先读招标并匹配材料。如果需要本次安排负责人、核对社保或选择签署身份，会在写正文前返回一份可读简表和一份可复制填写的 JSON。省略该选项可照常自动制作。使用同一个运行目录继续操作。

- `company-bid --root <受控运行目录> project-questions <run_id>` 从已成功的 N3 生成当前项目的简表和 JSON，仅在受控目录保存。
- 简表列出本标有明确来源的实缴期限、最低次数和登记页读取情况。经办人录入的缴费信息保留待核说明。只有已从招标原件定位的正式截止时点可用于计算缴费窗口。
- 招标原件分别规定资格与评分岗位时，简表可分别询问资格项目经理、评分项目负责人、技术负责人和现场人员。同一人兼任也须按各自条款核对。按每题列出的字段在 `people` 中分人填写，缴费月份用 `YYYY-MM`，可先只填已知项目。退休返聘及其证明只出现在有对应原文的岗位。人员补录和证明编号均保留待核状态。
- 复制 JSON，在副本中填 `reviewed_by` 和本次能够确定的 `answers`。可用键和选项由 `questions` 给出。人员、用工主体、代理人姓名使用字符串，签署身份取 `legal_representative` 或 `agent`。截止时点包含 `submitted_before`（北京时间 ISO 8601）和 `source_ref`（冻结招标来源）。缴费记录包含 `person_name`、`employer`、`paid_on`（年-月-日）与 `source_ref`。已存在的来源需对应本项，传入新凭证时使用 `supplied_payment_proof` 并在下一条命令加 `--payment-proof <PNG或JPEG>`。可留出暂未确定的项目。
- `company-bid --root <受控运行目录> apply-project-answers <run_id> --input <填写后的副本>` 从冻结计划创建子版本并生成 Word。也可加 `--queue-only` 暂存子版本。本阶段补录后写作仅接通离线预备正文或已认证的完整回放。新增或变更正式招标要求的公告、澄清需作为招标输入重新读取。
- 本次跳过全部补录时，使用 `company-bid --root <受控运行目录> resume <run_id>`。补录前后均保留公司缺项和办理事项，真实签字、盖章在线下办理。

## 实施起点

先做一个包含真实技术章节、表格、证明附件和明确缺项的纵向原型，证明内容能用、Word 能改，并从第一步具备节点记录和恢复能力。通过后再扩展样本、界面和并发。

本目录独立于旧项目的运行路径、数据库和工作区。M2 的 PostgreSQL、API 与 Worker 支持恢复、取消和权限隔离；M3 接入公司资料库与真实 N0～N6 自动执行（默认离线适配器）；M4 已完成同源 `/app` 托管的四个 Vue 页面与超管调试工作台并通过真实浏览器端到端验收。单机 Docker Compose 部署、三人并行容量与备份恢复演练在 M5 执行。
