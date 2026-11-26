# 全本结构地图、有界消解与分级降级技术规格

适用范围：Phase A 与 Phase B 的核心架构改造（对应 [12 号总计划](12-generalization-and-m15-exit-plan.md)）。
设计目标：用**通用、有界、可校验的结构理解和容错降级机制**，彻底取代逐页硬编码的正则/像素/哈希补丁，同时守住“不编造公司事实、不静默隐藏读取失败”的产品底线。

---

## 1. 分级错误策略：硬停机 vs 降级带病出稿

### 1.1 总原则

遵循 [02-product-scope.md](02-product-scope.md)“缺项可下载、关键未读必停机”的产品边界，重新划分节点失败（`failed`）与带问题继续（`ok_with_issues`）的精确条件：

| 故障/异常类型 | 归类 | 系统动作 | 交付物表现 |
| --- | --- | --- | --- |
| 原件损坏、加密、格式不支持、路径非法、hash 变化 | **硬停机（`failed`）** | 停在 N0/N1，拒绝继续 | 指出具体文件和错误码 |
| 招标文件关键页 OCR 失败、缺页、大面积未映射字形、截断未读 | **硬停机（`failed`）** | 停在 N1，保留已成功页 checkpoint | 明确列出未读页码与对象 |
| 模型 HTTP 失败、输出截断（`finish!=stop`）、非法 JSON/Schema 破损、预算超限、凭据无效 | **硬停机（`failed`）** | 有界重试后仍失败则停在当前节点，保留已成功单元 checkpoint | 可从失败单元恢复，不静默丢窗 |
| 产物 hash 损坏、权限越界、试图写入无来源公司事实 | **硬停机（`failed`）** | 立即中断并拒绝发布 | 仅保留诊断记录，不发布 DOCX |
| 招标原文已读清，但响应格式区出现未归属段落/小标题/说明文字 | **降级继续（`ok_with_issues`）** | 按原文顺序归入邻近章节或新建“原文结构待核章节”，**不抛 `REQUIRED_FORMAT_UNRESOLVED`** | 正文按原样保留，清单 L1 标“格式归属待确认” |
| 要求引用的 `format_title` 未命中、多命中，或 `response_mode` 与目标格式形态不一致（如 `table` 指向纯文字函） | **降级继续（`ok_with_issues`）** | 先走 1 次有界消解（§3）；仍未唯一落位则保留原文要求并列出候选格式链接 | 清单 L1 标“对应表式待确认”，继续出 Word |
| N2 单窗中模型报出 `unresolved_block_ids`（但原页已完整读取） | **降级继续（`ok_with_issues`）** | 先检查是否已被邻窗覆盖或属于已标记的合同空栏/示意图；仍未决的转存为 `unresolved_source_review` 条目送入 N3，不中断 N2 | 保留原文定位与模型疑点，进入清单 L1/L2 待核 |
| 候选标签（`attachment_keywords` / `required_fact_labels`）因软换行或空白差异未逐字命中 | **通用归一化修复，仍不中则降级** | 先执行通用空白/折行归一化匹配（§4）；仍无法在选文定位的丢弃该衍生标签并保留原文引文与待核提示，不让整窗作废 | 原文完整保留，相关证明检索标“需人工确认关键词” |
| 合同模板中存在未填值的空括号/斜杠/待约定栏 | **降级继续（`ok_with_issues`）** | 保留完整条款原文，归入合同待约定/履约提示（L3 附录或待办），绝不阻断 N2/N3 | 不猜填、不标公司缺材料 |
| 公司材料缺失、过期、多候选歧义、公司证明单页 OCR 失败、拟派人员/报价/签章未输入 | **降级继续（`ok_with_issues`）** | 沿用现有缺项合同，插入 `【待补 M-xxx】` 并保留原因与候选 | 正常生成可编辑 Word 与分层待补清单 |

### 1.2 对现有关键阻断点的直接改造清单

1. **`planning.py` 中的 `REQUIRED_FORMAT_UNRESOLVED`（[planning.py:1615](../src/company_bid/planning.py#L1615) 及 [2093-2097](../src/company_bid/planning.py#L2093-L2097)）**：
   - 将 `format_errors` 拆分为两个集合：
     - `fatal_format_errors`：仅限真正导致原文不可读或篡改的错误（如 `format_anchor_is_page_footer` 且无有效替代、底层 N1 页面处于 `unread`/`failed`、或 `source_sha256` 校验破坏）。仅当 `fatal_format_errors` 非空时抛 `PlanningError("REQUIRED_FORMAT_UNREAD_OR_CORRUPTED")`。
     - `degraded_format_findings`：包含 `unassigned_format_block`、`unextracted_format_heading`、`ambiguous_grounded_format_title`、`required_response_format_unresolved`、`window_format_unresolved`（原页已读但模型格式状态不确定）。
   - 处理流程：`degraded_format_findings` 先交给 **Document Map**（§2）消化，剩余项交给 **Bounded Resolver**（§3）做最多 1 次有界消解；消解后仍未解决的，生成 `FormatReviewDisposition` 落位（保留原文段落/表格结构 + 生成明确待核 Issue），允许 N3 继续进入材料匹配与 N4～N6。
2. **`extraction.py` 中的窗口硬拒绝**：
   - `LIVE_REQUIRED_BLOCK_UNRESOLVED`：仅当目标块在 N1 中本身未读/损坏时硬失败；若 N1 已完整读取且属于邻窗交接、空栏或语义不确定，记录到窗口输出 `deferred_unresolved_blocks`，允许 N2 继续推进后续窗口，在 N2 合并阶段统一做跨窗闭合与 Document Map 对照，最后仍未归属的作为显式待核项进入 N3。
   - `EXTRACTION_LABEL_NOT_GROUNDED`：先走通用软换行/空白归一化匹配（§4）；仅当归一化后仍无法在所引原文定位时，移除该未落地关键词并在窗口级记录 `ungrounded_label_warnings`（保留原模型候选供审计），不再因为一个派生关键词的换行差异作废整个窗口。
   - `CITATION_SPAN_NOT_CONTIGUOUS`：允许一条要求同时携带 `parent_context_block_ids`（如共同前提/组标题）与 `body_block_ids`（具体条款正文），程序分别验证两段在原文中的连续性与前后顺序，取代“只能单段连续”导致的频繁拒收。

---

## 2. 通用全本结构地图（Document Map Pass）

### 2.1 定位与价值

在 N1 完成后、N2 分窗提取与 N3 格式规划之前，增加一个轻量级通用子步骤 **N2.0 `build_document_map`**（作为 N2 内的首个持久单元 `document-map`，复用现有 `Executor`、预算账本、capture 和 trace，不新增独立节点编排状态机）。

核心思想：**先看全本骨架、再分窗细读、最后统一按地图落位**。所有节点（N2 分窗、N2 提取上下文、N3 格式归属、高危防漏审计）共享同一份冻结的 `DocumentMapV1`。

### 2.2 确定性骨架输入压缩（控制成本与上下文）

程序从冻结的 N1 `ParsedDocument` 确定性构造 `SkeletonDigest`（无需人工配置，兼容 PDF 与 DOCX）：
- 对每一页 / 逻辑段提取紧凑行列表：
  - 保留所有短行（≤ 80 字，覆盖目录、标题、表题、签章栏、自拟标注）；
  - 对长段落仅保留前 50 字摘要 + 字符数；
  - 表格保留表号/位置、行列数、首行表头摘要（≤ 120 字）；
  - 图片保留图片位置、尺寸和紧邻上下各 1 行文字（便于模型一眼识别“查询操作示意图”与“证书/附图”）；
  - 过滤已判定的页脚页码行，但保留 `block_id` 与物理页码 `page`。
- **规模控制**：100 页标书压缩后的 `SkeletonDigest` 约 4,000～9,000 字符（约 2k～5k tokens），**1 次 LLM 调用即可通览全本**；若超过单次预算阈值（例如 > 300 页超大型招标），按“目录/前附表 + 每 80 页一段（带前段末尾标题栈）”分 2～3 次调用后确定性拼接。

### 2.3 `DocumentMapV1` 输出 Schema（严格模型）

模型只选择冻结的 `block_id` 与页码，不复写长正文：

```json
{
  "schema_version": "document-map-v1",
  "document_zones": [
    {
      "zone_id": "Z-01",
      "zone_role": "cover | toc | notice_or_bidder_info | qualification | evaluation_scoring | response_format_section | contract_terms | contract_annex | technical_spec | other",
      "title": "原文大章标题（可选，须能从 start_block_id 定位）",
      "start_block_id": "b-...",
      "end_block_id": "b-...",
      "is_high_risk_audit_scope": true
    }
  ],
  "toc_entries": [
    {
      "toc_block_id": "b-...",
      "target_block_id": "b-... | null"
    }
  ],
  "format_sections": [
    {
      "section_key": "FS-01",
      "title_block_id": "b-...",
      "start_block_id": "b-...",
      "end_block_id": "b-...",
      "format_role": "prescribed_form_table | prescribed_letter | self_authored_commitment | evidence_paste_area | self_drafted_technical | instruction_or_composition | illustration_example",
      "parent_section_key": "FS-... | null",
      "allows_free_technical_writing": false,
      "requires_manual_signing_or_seal": true,
      "notes": "简短说明（不作为事实依据）"
    }
  ],
  "table_note_bindings": [
    {
      "table_block_id": "b-...",
      "note_block_ids": ["b-..."],
      "binding_type": "trailing_note | caption | shared_role_note"
    }
  ],
  "illustration_blocks": [
    {
      "block_id": "b-...",
      "role": "query_example_screenshot | diagram | decorative",
      "related_requirement_block_ids": ["b-..."]
    }
  ]
}
```

### 2.4 通用程序校验与降级规则（零硬编码标书词句）

程序拿到候选 `DocumentMapV1` 后，仅执行**通用结构守卫**：
1. **来源存在与顺序合法**：所有引用的 `block_id` 必须存在于冻结 N1；每个区间的 `ordinal(start) <= ordinal(end)`；同级 `document_zones` 和同级 `format_sections` 不得发生非法交叉重叠（父子嵌套通过 `parent_section_key` 显式表达）。
2. **禁止覆盖未读块**：若区间内包含 N1 标为关键未读/OCR 失败的块，标记该区间 `reading_incomplete=true`，不得宣称已读全。
3. **自动区间覆盖核算**：对 `zone_role == "response_format_section"` 内的所有非页脚块，逐块登记所属 `format_section`；若仍有少量块未被 `format_sections` 覆盖：
   - 紧邻同一页且无新标题时，按邻近规则试挂并标 `inferred_adjacent`；
   - 其余未覆盖块自动归入 `unmapped_format_blocks`（标 `needs_human_confirm`），**不崩溃停机**。
4. **消费方式**：
   - **N2 分窗**：优先尊重 `document_zones` 和 `format_sections` 边界，尽量不把同一张固定表、同一封函件、同一个编号合同条款切到两窗。
   - **N2 提取上下文**：向每个提取窗口附带该窗所属 `zone_role`、相邻 `format_section` 标题列表以及已知 `illustration_blocks` 标记，从源头避免把目录/示意图误当正式格式。
   - **N3 格式规划**：直接消费 `format_sections` 的 7 种角色——
     - `prescribed_form_table` / `prescribed_letter` → 走原格式保真与受控填槽；
     - `self_authored_commitment` → 保留原文承诺条款与签章位，标待公司核实签章，**并继续允许前文按标题引用它**（修复酒泉第 3/4/8 页的 4 条断链）；
     - `evidence_paste_area`（如酒泉 6.1～6.3、8.企业业绩、9.审计报告、12.信誉截图）→ 建对应章节与证明粘贴/附证落点，接入材料匹配，不再报 `unassigned_format_block`；
     - `self_drafted_technical`（如酒泉 10.技术部分及 10.1～10.6）→ 建技术章节骨架并承接技术写作任务，不再报 `unextracted_format_heading`；
     - `instruction_or_composition`（如第 5 页目录、第 18～19 页编写说明）→ 归类为编制规则与核对清单，不强求原表模板；
     - `illustration_example`（如第 41～42 页查询示例图）→ 仅作办理步骤指引，绝不将其示例公司名/结果当事实或误报格式未读。

---

## 3. 有界歧义消解器（Bounded Resolver）

### 3.1 定位与硬约束

**明确禁止引入多轮自主工具调用的通用 Agent**（遵守 [04-architecture.md](04-architecture.md#L22)）。有界消解器只是 N3 内部的一个受控批处理单元（`n3-bounded-resolver-*`）：

- **仅在存在残余疑点时触发**（无疑点时 0 次调用）：
  1. 要求的 `format_title` 在 `format_sections` 中未命中或多命中（歧义）；
  2. 要求的 `response_mode` 与所关联格式的形态不匹配（如 `table` 关联到了无表的文字函，而紧邻下一节是明细表）；
  3. 仍未归属的 `unmapped_format_blocks`（超过页内简单延续规则）；
  4. N2 合并后残留的 `deferred_unresolved_blocks`（需确认是否已被邻窗完整覆盖或属于合同模板空栏）。
- **固定上下文包**：每批最多合并 8～12 个同文档疑点，输入严格限定为：
  - 疑点条目的原文与定位；
  - 疑点所在位置前后各 2 页的冻结 N1 块摘要；
  - 全本 `DocumentMap.format_sections` 标题与角色清单（必要时附邻窗已提取要求摘要）。
- **严格次数上限**：每个疑点**最多参与 1 次模型调用**，零自动重试修复循环，全 run 消解总调用数默认上限 ≤ 6 次（冻结在配置中，并计入统一预算账本）。

### 3.2 输出契约与程序复核

每个疑点返回一条严格结构化处置建议：
- `action` ∈ `{ "bind_format_sections", "attach_to_neighbor_section", "mark_covered_by_existing_requirement", "mark_contract_template_blank", "mark_instruction_or_illustration", "unresolved_needs_human" }`
- `target_ids`：目标 `section_key` / `requirement_id` 列表
- `evidence_block_ids`：支撑该判断的原文 `block_id`（必须来自本次上下文包）
- `confidence` ∈ `{ "high", "medium", "low" }`
- `rationale`：≤ 120 字简明原因

**程序复核规则**：
- 所有 `target_ids` 和 `evidence_block_ids` 必须在冻结产物中真实存在且满足类型兼容（例如 `bind_format_sections` 指向的 `section_key` 必须存在于 `DocumentMap`；若目标包含表格，允许将 `table` 要求绑定到该表节或联立的函+表节）。
- 若 `action == "unresolved_needs_human"`、或 `confidence == "low"`、或程序复核未通过：**不重呼模型、不崩溃停机**，直接将该疑点降级为显式待核项（保留原文 + 候选链接 + 原因），写入清单 L1“需人工确认项”。

---

## 4. 通用软换行归一化与历史补丁隔离

### 4.1 通用软换行/空白归一化（替代单格/单页折行补丁）

在 [extraction.py](../src/company_bid/extraction.py) 中新增统一的通用定位辅助函数（`match_grounded_span_normalized`）：
- 同时维护原文 `raw_text` 与去软换行/规范空白视图 `compact_text` 之间的字符索引映射数组 `compact_to_raw[]`；
- 仅忽略**同一块内或同一原生单元格内**的 `\r\n` / `\n` 与全角/半角连续空白差异，保留所有汉字、字母、数字、标点与符号的逐字一致；
- 匹配成功后，必须回映出 `raw_text` 中的确切起止区间 `[raw_start, raw_end)`，并记录 `match_basis = "exact" | "normalized_whitespace_wrap"`；
- **硬保护**：禁止跨单元格拼接、禁止跨不同表行拼接、禁止忽略数字/单位/否定词差异；同一选文内多处命中时保留首尾或显式记录多命中，不跨选文乱找。

### 4.2 历史专项补丁隔离方案

1. 现有二十余个历史酒泉/样本 1 专属源码证明和失败重放模块（`extraction_failed_scoring_replay.py`、`response_cover_sources.py`、`contract_annex_intro.py`、`contract_annex_list.py` 等）**不在 Phase A 贸然删除**（避免破坏已有历史运行证据的可复核性），但须在代码架构上彻底划清边界：
   - 新增明确的配置校验与路由分离：当 `config["run_purpose"] != "legacy_diagnostic_replay"` 时，主链**不加载、不校验、不执行** [pipeline.py:108-167](../src/company_bid/pipeline.py#L108-L167) 那 14 层历史回放链和所有依赖单文件 `sha256` 的 `*_source_resolution` 分支。
   - 新增专项守护测试 `tests/test_clean_default_chain_isolation.py`：用零专项配置运行合成与真实冻结输入，通过 import/调用断言确认未进入任何历史补丁分支。
2. 待 Phase C 盲测全部通过且旧历史对比使命结束后，可将历史回放模块整体迁入只读归档子包或按需清理。

---

## 5. 可观测性、复用与测试要求

- **同一执行器**：`document-map`、`n3-bounded-resolver-*` 均通过 `NodeContext.run_unit` 持久化检查点，计入统一费用保护账本和 OTel span；普通日志和 trace 仅记录 `unit_id`、计数、状态、hash、耗时与错误码，不泄露正文或 prompt。
- **必配负例测试**：
  1. `DocumentMap` 返回越界 `block_id` / 重叠区间 / 覆盖未读 OCR 页 → 程序拒绝对应区间并正确降级或停机；
  2. 格式区出现未知新标题、自拟承诺前文回指、前附表多表名冲突、函表分离 → N3 零崩溃并产出可追溯落位或待核项；
  3. 有界消解器返回非法目标 ID、超时、或超过调用上限 → 正确计账并降级为待核项（若属预算/传输故障则按硬停机处理）；
  4. 招标关键页 N1 读取失败或 OCR 缺失 → 依然严格硬停，不被降级策略误放行；
  5. 通用软换行归一化不得跨单元格、跨行或放过数字/单位差异。
