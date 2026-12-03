# DeepSeek Harness 商务半成品原型

本目录用官方 DeepSeek Harness 无头 SDK（`sdk-minimal`）搭配本地标准 MCP 工具，在隔离会话中起草商务半成品可编辑 Word。采购原件、公司事实、费用账本和运行产物保存在 Git 以外的受控目录。路线转向与技术规格见 [商务半成品 Agent 路线转向规格](../../docs/22-agent-semi-finished-business-pivot.md)。

## 默认模式：商务半成品（`semi-finished`，两件交付＋零费用确定性轻护栏）

1. **资料与冻结**：对采购原件和公共资料清单核对 SHA-256（`freeze_blind.py`）。`package_index.py` 将公司资料组织为面向千份业绩/几十名人员的**套包级结构化档案卡**（区分 `auto_indexed` 与 `human_verified`，显式记录页角色与已知缺口），通过 `bid_company_archive_summary`、`bid_company_search_performances`、`bid_company_search_personnel` 提供硬过滤＋混合排序检索。
2. **任务与范围**：使用 [business-semi-finished.zh.md](business-semi-finished.zh.md)（商务优先、技术正文留空、四条禁止越权红线）。本地 MCP 默认以 `server.py --manifest <清单> --output <产物目录> --mode semi-finished` 启动。
3. **零费用发布护栏**：`draft_publish` 调用 [guardrail.py](guardrail.py) 在本地 < 1 秒、\$0 成本执行确定性核验（强制可刷新 `toc` 目录域、书签页码完整、业绩汇总与详表序号 1-to-1 一致、禁止越权判资格/自评分/拍板冲突交期、已挂原件缺口同步至清单）。通过后原子发布 `投标文件.docx` 与 `待办与风险清单.docx` 及不可变回执 `releases/<版本>/receipt.json`，WPS 预览通过 `preview.py <产物目录> <版本>` 自动适配两件或三件回执。
4. **遗留模式兼容**：原三件＋重型 AI 审查门禁（`claim_review.py`）已退出默认路径，仅在显式传 `server.py --mode legacy` 且启用 `--enable-claim-review` 时保留用于历史回溯与兼容测试。

## 本地验收

运行 `python -m pytest experiments/deepseek_harness`。WPS 实页导出需在用户会话内运行支持 `KWPS.Application` 的 Windows 进程。
