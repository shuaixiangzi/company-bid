# 公司全量投标资料整理与批量入库规范

资料管理员按合同、人员、证书和报告整理套包，核对原件后由超管批量入库。源目录、回执和审核文件应放在受控位置。投标经办仍须逐标核对适用条件、证明有效期和缺页。

## 目录与命名

| 目录 | 套包与文件命名 |
| --- | --- |
| `performances/` | 每份合同一包，如 `GC023-项目简称/01-合同首页.pdf`、`02-合同范围和金额.pdf`、`03-合同签章页.pdf`、`04-发票.pdf`、`05-验收报告.pdf`。 |
| `personnel/` | 每人一包，如 `P017-姓名/01-劳动合同.pdf`、`02-职业证书.pdf`、`03-社保证明-2026-01至2026-06.pdf`。目录可用内部人员编号消除同名，文件名避免身份证号码等敏感号码。 |
| `qualifications/` | 每张证书一包，按资质名称和等级区分。保留正本、副本或变更页中能证明持证单位、范围、等级和有效期的页面。营业执照需要单独归类时，在公共资料库选择“营业执照”。 |
| `financial_audits/` | 按会计年度和报告分包，如 `2025-年度审计/01-审计报告.pdf`、`02-财务报表.pdf`、`03-财务报表附注.pdf`、`04-审计机构证照.pdf`。保留审计意见、签章及实际提供的相关页。 |

四个分类目录直属入库根目录，原件直放在各套包内。支持 PDF、PNG、JPG、JPEG。资质和财务也支持分类目录下的单文件成包。同一套包固定目录名，用两位序号控制分件顺序，角色名描述实际内容。对照原件确认页面清晰完整，再录入金额、日期或证书等级。原生页标题和单页文件名只供自动标注候选页角色。

业绩包逐份核对四联关键页。

1. **合同首页及关键条款页**。项目名称、双方主体、服务范围、金额和日期能定位到原合同。首页不足时补实际条款页。
2. **合同双方签章页**。能回连到同一合同。验收单上的签字盖章不能代替合同签章。
3. **发票**。核对开票单位、受票单位、发票内容及金额与同一合同的关系，保留所需的多张发票。
4. **验收或交工证明**。核对项目、完工范围及签署。另有中标或成交通知书时单独入包。招标要求某一证明时按原件检查该件，缺件据实登记。

## 月度社保证明更新

1. 按人员核对原件上的缴费主体、姓名和实际覆盖月份。在“公司档案中心 → 公共资料库”打开该人员的对应材料，在“社保覆盖时段”记录已核区间，在“本件角色”标注社保证明。提交当标使用前，另对照该标的时间窗口、实缴次数和主体要求。
2. 单张替换可在原资料详情选择“上传替换原件”，确认编辑区的套包、社保覆盖时段和启用状态后点击“上传为 v…”。同一资料仅最新版本供新任务使用，原版本仍可在“不可变版本历史”追溯。
3. 多页资料批量入库后会形成新的页记录。确认新页齐全、日期正确并归入原人员套包，再在公共资料库展开套包，对已被替代的旧社保页逐条点击“停用”。需保留用于覆盖其他月份的凭证继续启用，劳动合同和证件也分别保留。停用保存状态修订，旧文件、版本及历史标书已冻结引用保留。

## 批量入库与对账

在项目根目录使用已安装 `platform` 依赖的 Python 环境。由运维注入同一平台的 `COMPANY_BID_M2_DSN` 和 `COMPANY_BID_M2_ROOT`，使用处于启用状态的超管 `user_id`。[运行环境配置](16-m2-runtime.md)

```powershell
$archiveSource = 'D:\受控档案\本批原件'
$archiveReport = 'D:\受控档案\入库回执\2026-12-03-01'
$archiveAdmin = Read-Host '输入启用的超管 user_id'
python -m company_bid.platform.bulk_archive_ingest --source $archiveSource --reports $archiveReport --actor-id $archiveAdmin
$archiveExit = $LASTEXITCODE
Get-Content -LiteralPath (Join-Path $archiveReport 'archive-health.md') -Encoding utf8
$archiveHealth = Get-Content -LiteralPath (Join-Path $archiveReport 'archive-health.json') -Raw -Encoding utf8 | ConvertFrom-Json
$archiveHealth.counts
$archiveHealth.summary.by_verification_status
$archiveHealth.missing
$archiveHealth.failures
```

每批单用一个新回执目录。检查 `$archiveExit`，并用 `counts.source_files`、`scanned_groups` 对照交接清点，用 `unique_pages`、`duplicate_pages_in_source`、`created_pages`、`reused_pages` 核对新增和复用。`failures` 按 `path` 和 `code` 列出未入库文件。有文件失败时命令返回 `1`，其他可读文件可能已经入库。修复后可重跑，同一套包中相同页哈希复用。若只需更正已入库页的角色，使用资料详情更正。

用 `summary.by_verification_status` 查看 `auto_indexed` 与 `human_verified` 数量。`missing` 的 `contract_stamp`、`invoice`、`award_notice`、`social_security`、`audit_notes` 用于找待核套包，未命中或命中都要看原件。`with_recent_social_security` 是兼容字段，按含社保材料解读，缴费日期仍以人工核对为准。

已核实的套包可另存 `verified-cards.template.json`，仅修改已核条目，填写 `human_verified` 和 `review_note`。保留模板中当前有序的 `source_sha256`，使用相同入库命令加 `--verified-cards <已核卡片路径>`，并检查 `counts.reviewed_cards_changed`。套包增减或改动页面后重新导出模板并核对原件。人工核验记录说明已查哪些原件和字段，具体资格仍由经办逐标判断。
