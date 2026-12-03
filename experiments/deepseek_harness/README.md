# DeepSeek Harness 商务稿对照实验

本目录用官方 DeepSeek Harness SDK 在隔离会话中起草三份可编辑 Word。采购原件、公司事实、人工对照稿、费用账本和运行产物保存在 Git 以外的受控目录。实验与现有 N0～N6 执行器各自运行，使用同一批获准输入。

## 运行

1. 对采购原件和公共资料清单计算并核对 SHA-256。运行 `freeze_blind.py --help` 查看参数。冻结入口支持独立原生 PDF 和可选的发行 Word 附件，生成 Harness 清单、现流程 intake 与筛选回执。公司字段按事实来源逐项放行，可按来源剔除同标往期材料。
2. 使用 [SDK 启动说明](runner/README.md) 创建新的隔离会话。评审人员单独保管人工稿和评分依据。`business-task.zh.md` 是两次对照共用的商务出稿任务。
3. 本地 stdio 服务由 `server.py --manifest <已冻结清单> --output <本次产物目录>` 启动。模型可按需检索原页、查看证据原图、分段保存和预览。图片使用 MCP 图像内容，官方 OCR 按需调用并另记历史与费用。已保存段落可按修订号续写。
4. `releases/<版本>/receipt.json` 记录三件 Word 的哈希。同目录 `wps/<角色>/` 保存 WPS 刷新副本、PDF 和回执。宿主预热 WPS 使用 `preview.py <产物目录> <版本>`。校验时以最后发布的版本为准，之前的版本保留。
5. 核对 SDK 与请求账本中的输入、缓存读取、输出、调用数和耗时。按调用发生时段换算估算额，OCR 另记。已生成部分和成功的 OCR 结果可以恢复，同题首次运行结论独立保留。

## 验收

有同标人工定稿时，使用项目冻结的 16 项商务 A/B 量表，对照采购原件、人工稿和 WPS 实页。没有人工定稿时，在两条流程交稿前独立列出采购可核验要求，逐项记录满足、部分、缺失或无法核验，并单列错误认定的资格、履约与递交状态。比较时同时标明各臂收到的公共事实、来源、附件、已有 OCR、实际调用和公司仍须办理的事项。

本地检查可运行 `python -m pytest experiments/deepseek_harness/test_draft.py experiments/deepseek_harness/test_knowledge.py`。WPS 核验需要能在用户会话内实例化 KWPS 并向系统临时目录写文件的 Windows 进程。
