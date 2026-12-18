# NiSuperalloyLens

> 基于大模型的镍基高温合金文献管线：多源检索 → 摘要筛选 → 全文下载 → 解析与结构化抽取。

项目把文献获取拆成彼此独立、可断点续跑的阶段。检索与筛选各自维护批次和断点，下载只读取筛选导出的名单并使用自己的 SQLite 账本；每个阶段都可以单独中断、续跑和排查。

```text
src.collect   检索      → output/collects/corpus.jsonl
src.screen    摘要筛选  → output/screenings/<配置>/{relevant,gray,exclude}.jsonl
src.download  全文下载  → output/downloads/<年份>/pdf/
src.parse_papers → src.extract_papers   MinerU 解析与结构化抽取（目前读取历史运行目录）
```

## 目录结构

```text
src/
├── collect.py / screen.py / download.py   # python -m 入口
├── parse_papers.py / extract_papers.py    # MinerU 解析与结构化抽取（历史运行目录）
├── common/        # 论文记录模型、原子写入与文件锁、进度、配置、路径、URL 校验、脱敏
├── collection/    # 检索：布尔查询翻译、分页适配器、来源接口、批次调度、跨批次语料
├── screening/     # 筛选：CLI、调度、并发工作线程、SQLite 账本、classify/（提示词、LLM）
└── downloading/   # 下载：CLI、按年调度、PDF 获取与校验、SQLite 账本、人工复核清单
packages/alloy_data_extraction/   # MinerU 客户端与 V2 抽取（本地可编辑安装的子包）
tests/                            # 本地离线测试（如有，不随仓库分发）
```

## 安装与配置

- Python 3.10+
- `python -m pip install -r requirements.txt`（同时以可编辑模式安装 `packages/alloy_data_extraction`）
- 复制 [.env.example](.env.example) 为项目根目录下的 `.env`，只填本次需要的变量。已存在的环境变量优先。**不要提交真实密钥**（`.env` 已被 `.gitignore` 排除）。

| 变量 | 用途 |
|---|---|
| `ELSEVIER_API_KEY` | Scopus 检索与 Elsevier 全文 API |
| `SPRINGER_META_API_KEY` / `SPRINGER_OA_API_KEY` | Springer 检索；优先 Meta v2，只有 OA 密钥时检索范围限 OA。arXiv 无需密钥 |
| `WILEY_TDM_CLIENT_TOKEN` | 可选，Wiley TDM 全文下载；文章仍需在授权范围内 |
| `DF_API_KEY`、`DF_MODEL_ID`、`DF_BASE_URL` | OpenAI 兼容大模型，用于摘要筛选和正文抽取 |
| `SCREEN_PROMPT_VERSION` | 筛选提示词：`ni-screen-lite`（配置模板）/ `ni-screen-std`（未设置时的程序默认值）/ `ni-screen-full` |
| `MINERU_API_KEY`、`MINERU_MODEL_VERSION` | MinerU v4 PDF 解析；模型默认 `vlm`，也支持 `pipeline` |

以下命令均在项目根目录执行。PowerShell 示例使用单引号包裹含双引号的检索式。

## 1. 检索：`src.collect`

只检索文献元数据，不调用模型、不下载全文。

```powershell
# 自动分配 output/collects/YYYY-MM-DD_Cn 下的新批次目录
python -m src.collect --query '"nickel-based superalloy" AND creep' --sources scopus springer arxiv --year-from 2015 --year-to 2025 --max-results 500 --search-workers 3

# 续跑：配合 --resume 使用 --collect-dir（批次名或 output/collects 下的直接子目录）
python -m src.collect --resume --collect-dir 2026-12-06_C2

# 原批次因上限停止时，提高 --max-results 从已保存的偏移或游标继续
python -m src.collect --resume --collect-dir 2026-12-06_C2 --max-results 20000
```

- **检索语法**：布尔 `AND`、`OR`、`NOT`、带引号短语和括号；各来源按各自的语法翻译。
- **新批与续跑**：新批次指定 `--query`、`--sources` 和 `--max-results`；年份范围可选。`--max-results` 是每个来源的原始记录累计上限，不是去重后的论文数。续跑复用保存的检索词、来源、年份和并发等，唯一可改的是提高 `--max-results`；已取尽的来源不会重跑。
- **并发**：不同来源可同时检索，同一来源按页串行；只选一个来源时 `--search-workers` 默认 1，选多个来源时必须显式指定。
- **终端收尾**：`Search exhausted` 表示所有来源确认取尽；`Search limited` 表示正常收尾但达到上限或无法确认取尽，终端会注明原因；`Search partial` 表示至少一个来源未完成，并显示完成来源数；`Search interrupted` 表示程序被中断（如按下 Ctrl+C）。
- **批次记录**：元数据保存在批次目录的 `metadata.jsonl`；文献类型 `doc_type` 无法从来源识别时保留为 `null`。检索参数和各来源的分页断点仍保存在同批次的 `state.jsonl`。
- **语料准入**：缺标题或摘要，或结构化 `doc_type` 归一化为 `erratum`、`retracted`、`editorial`、`correction`、`corrigendum` 的记录不入库。不从标题推断排除类型；仅缺 DOI 或类型未识别不构成排除理由。每批正常结束后跨批次合并去重，在 `output/collects/` 重建主语料 `corpus.jsonl` 和未入库清单 `not_in_corpus.jsonl`；各批次中合并后仍不达标的条目列入该批的 `substandard.jsonl`。两种排除清单均包含 `exclusion_reasons`。

## 2. 筛选：`src.screen`

用大模型和提示词按标题和摘要筛选去重语料 `corpus.jsonl`，按配置导出相关（`relevant`）、待复核（`gray`）和排除（`exclude`）三份名单。终端、结果和名单统一使用 `exclude`；旧账本中的 `irrelevant` 读取时自动视为 `exclude`。

三个版本共用 **Q0–Q4 决策树**：明确撤稿或非研究条目 → 材料范围 → 合金是否是研究对象 → 作者是否有原创实验 → 是否对合金本体做了拉伸、蠕变或持久试验。目标试验明确时才可能判为 `include`；边界材料档位最多为 `gray`，但仍可因明确没有原创实验等原因被排除。`lite` 只输出理由和档位，`std` 增加材料识别指南和结构化字段，`full` 再加边界对照；牌号示例不用于推断试样成形方式。

```powershell
# 自动分配 output/screenings/<配置>/YYYY-MM-DD_Sn 下的新批次目录
python -m src.screen --year 2025 --max-papers 500 --screen-workers 5

# 续跑：同模型和提示词版本配置下的批次名
python -m src.screen --resume --screen-dir 2026-12-06_S1 --max-papers 5000

# 只刷新三份名单，不请求模型、无需 API 密钥
python -m src.screen --export-only
```

- 不带参数只显示帮助。新批次须给出 `--screen-workers`，并指定 `--max-papers`、`--year` 之一或两者。`--timeout`（单次请求超时，默认 120 秒）和 `--max-attempts`（每篇总尝试次数，默认 3）新建和续跑均可设置。不带 `--max-papers` 时排入该年全部待筛论文。
- **配置目录**：批次位于 `output/screenings/<配置>/YYYY-MM-DD_Sn/`。配置名由模型和提示词版本组成；模型、服务地址或实际提示词变化时自动使用新配置目录，续跑旧批次需恢复其原配置。只换 API 密钥、超时、尝试次数或并发不换目录。修改提示词时建议同时更新版本号以便辨认。
- **续跑**：沿用该批保存的年份（不得传入 `--year`）和原队列，可从当前语料继续补充到原有或提高后的 `--max-papers` 累计上限。省略 `--screen-workers` 沿用该批上次的并发。每篇完成即提交 SQLite，已发出但未提交的请求中断后可能重做。
- **复用**：输入（标题与摘要渲染出的提示词）一致时复用已有结论，不再排入新批次；只补链接不重筛。
- **产物**：配置目录下的 `screening.sqlite3` 是唯一的断点来源；批次目录的 `screening.jsonl` 和 `summary.json` 是逐篇结果与汇总。配置目录的 `relevant.jsonl`、`gray.jsonl`、`exclude.jsonl` 每次按最新语料重建，只含输入匹配的结论。下载时显式传入 `relevant.jsonl`；`gray.jsonl` 供复核，`exclude.jsonl` 使用 `exclude` 标签，供抽查漏筛。
- **批次摘要**：`summary.json` 的 `batch.max_papers` 是整批上限（`null` 表示不限），`batch.queued_total` 是实际入队数。`batch.complete` 表示本批没有失败或待处理的论文；指定年份时，`year_coverage.complete` 表示截至摘要生成时、当前筛选配置下该年没有待筛论文。全语料和逐年对账只显示在终端。
- **对账**：每次结束在终端打印 `语料总数 = relevant + gray + exclude + remaining`，以及各年份的 `剩余/总数`；`remaining` 包括从未筛过、技术失败（`failed`，可续跑）和输入已变化需重筛的论文。
- **补充字段**：`std/full` 的 `facets.topics` 和 `facets.properties` 是模型概括的英文标签，分别表示本文研究的主题和作者实测的性能。两者都是列表，每项最多 4 个英文词，最多保留 5 项（代码会去重并丢弃过长的标签），没有合适标签时为 `[]`；不要求是原文短语，不参与判档，也不改变 `target_tests`。
- **耗时**：终端逐篇显示本次实际筛选用时，并在汇总处显示本次运行从准备到导出完成的总用时，不累计历史续跑。单篇耗时保留在 SQLite，不写入 `screening.jsonl`；该导出按 `label`、`facets`（如有）、`reason` 排列。

## 3. 下载：`src.download`

只根据筛选名单下载 PDF，不调用模型、不修改筛选结果。不带参数只显示帮助。请在具有订阅授权的校园网环境中运行；下载始终直连，不继承环境变量或系统中的代理设置。

```powershell
# 新开 2025 年批次：只有一份相关名单时自动使用，最多尝试 100 篇
python -m src.download --year 2025 --max-downloads 100
# 有多份名单时显式选择
python -m src.download --year 2025 --input path/to/relevant.jsonl --max-downloads 100
# 续跑同一年份：沿用原名单和累计上限
python -m src.download --resume --year 2025
# 把累计上限增至 500；此前已达到旧上限的批次也可以继续
python -m src.download --resume --year 2025 --max-downloads 500
# 同步人工补回的 PDF，只检查本地，不发网络请求
python -m src.download --refresh-manual --year 2025
```

- **新批与续跑**：新批次必须给出四位 `--year YYYY`。默认在 `output/screenings/` 的配置目录中查找名单：仅一份时自动使用并打印路径，多份时列出候选，要求用 `--input` 指定。`--input` 接受相对路径或绝对路径。只处理名单中该年的论文，省略 `--max-downloads` 表示不限。首跑将名单固定在 SQLite；续跑指定年份，接续该年最近的批次，不接收 `--input`，即使筛选名单已重新导出也不改变本批名单。该年最近一批没有已排队或待自动重试的论文时，可另开新批。
- **累计上限**：`--max-downloads N` 限制进入自动尝试队列的不同论文数，不是本次新增配额，也不是成功下载数。同一篇跨路径或跨运行重试不重复计入，在排队前跳过的已校验 PDF 不占新名额。续跑省略该参数则沿用原上限；显式设置只能提高有限上限，不能把不限量的批次改为限量。此前已按旧上限完成的批次也可在同一份固定名单内继续。
- **PDF 获取**：支持直达 PDF、经授权的 Elsevier PDF API 与 Wiley TDM、出版商落地页中的 `citation_pdf_url` 和 DOI 跳转。不下载 XML，不绕过出版商访问控制，不将登录页面、预览或损坏文件计为成功。
- **状态与文件**：SQLite 是唯一的断点来源；同年各批共用 `output/downloads/<年份>/pdf/`，跳过已校验的 PDF 时只在本次汇总中计数。新跑或续跑遇到旧目录 `output/downloads/pdf/` 中已有的有效 PDF，会在年度目标文件不存在时复制复用，不移动或删除原件。年度目录沿用现有按年台账；更旧的不兼容台账不自动导入。
- **并发和重试**：`--download-workers` 控制工作线程数（默认 5），`--delay` 设置每个线程相邻任务之间的间隔，`--retries` 设置单次论文尝试中每条获取路径的额外重试次数。临时错误可在续跑时自动再试；同一论文累计完成三次尝试仍未成功则转为终止失败。运行结束时若仍有待自动重试的论文，退出码为 `1`；否则为 `0`，即使还有待人工复核或因上限暂未处理的论文。

### 人工复核下载失败

`output/downloads/<年份>/failures.jsonl` 仅列出该年仍需人工下载的终止失败，不含已成功、普通可重试失败或失败历史。每行包含标题、DOI 或链接（若有）、失败原因和 `expected_filename`。人工下载后，直接用 `expected_filename` 作为完整文件名，保存到同年份的 `pdf/`；不要把带冒号和斜杠的 DOI 原样作为 Windows 文件名。

运行 `python -m src.download --refresh-manual --year 2025` 只检查该年本地补档，不需要筛选输入或发起网络请求。文件名和 PDF 内容校验通过后，台账标记成功并刷新失败清单；坏文件或错名文件不会被认领。全部补齐时，仍保留空清单。普通 `--resume` 也会认领有效 PDF，但可能继续自动下载；已转人工的终止失败不会因续跑或同年另开新批而自动重试。

## 4. 解析与抽取（历史运行目录）

这两个入口目前只读取**历史运行目录**（含 `state.jsonl`、`metadata.jsonl`、`screening.jsonl`、`download_status.jsonl` 和 `pdfs/`），尚未接入上面的按年下载目录。显式运行解析时才会把校验通过的 PDF 上传到 MinerU；解析成功后可另行运行抽取，向抽取模型发送正文选段。请仅处理获准上传到这些服务的论文。

```powershell
python -m src.parse_papers output/runs/Q1_creep           # 中断后加 --resume
python -m src.extract_papers output/runs/Q1_creep         # 中断后加 --resume
# 已明确失败的 MinerU 任务，排查修复后显式重试
python -m src.parse_papers output/runs/Q1_creep --resume --retry-failed
```

**没有解析回退**：XML 不参与解析；MinerU 失败不会改用本地工具或摘要。已知批次续跑只查询，不重新上传。一次轮询默认最多等待 900 秒，可用 `--poll-timeout` 缩短。提交响应丢失时标记 `submit_unknown`，不会自动再开一批，需先到服务端核实。抽取失败可独立续跑，不重新提交 PDF。

## 数据文件与恢复规则

| 产物 | 职责 |
|---|---|
| `output/collects/<批次>/metadata.jsonl` | 批次内去重记录，唯一键 `paper_id` |
| `output/collects/<批次>/state.jsonl` | 检索参数、各来源分页断点与覆盖状态（`search_coverage`） |
| `output/collects/corpus.jsonl` | 跨批次去重并通过准入条件的主语料，筛选的唯一输入 |
| `output/collects/not_in_corpus.jsonl` | 跨批次合并后未入库的记录（含 `exclusion_reasons`），与主语料互不重叠 |
| `output/collects/<批次>/substandard.jsonl` | 该批次中合并后仍不满足语料准入条件的记录（含 `exclusion_reasons`） |
| `output/screenings/<配置>/screening.sqlite3` | 筛选断点与可复用结果 |
| `output/screenings/<配置>/<批次>/screening.jsonl`、`summary.json` | 逐篇筛选结果与批次汇总 |
| `output/screenings/<配置>/relevant.jsonl`、`gray.jsonl`、`exclude.jsonl` | 相关、待复核、排除三份累计名单 |
| `output/downloads/download_state.sqlite3` | 共享下载账本：每年的固定名单、累计上限及逐篇 PDF 状态 |
| `output/downloads/<年份>/pdf/` | 同年各批次共用的已校验 PDF |
| `output/downloads/<年份>/failures.jsonl` | 该年当前需要人工补下载的终止失败清单，不用于续跑 |
| 历史运行：`parse_batches.jsonl`、`parse_status.jsonl`、`parsed/<paper_key>/` | MinerU 批次断点（不含签名链接或密钥）、逐篇结果、正文 Markdown 与自校验清单 |
| 历史运行：`extraction_status.jsonl`、`extracted/<paper_key>.json` | 逐篇抽取状态与 V2 结果：论文、力学、蠕变、工艺 |

- **检索按来源和页恢复**：先保存本页，再推进游标；同页重取不会产生重复 `paper_id`。
- **筛选按论文恢复**：每篇结论立即提交；修改提示词后新筛选使用新配置，原批次只能在原配置下续跑。
- **下载按论文恢复**：已校验文件不重复请求；网络错误和限流可重试。
- 目录中的 `.run.lock` 是进程互斥锁，运行时不要删除。所有终端进度写到 stderr，不向 stdout 打印 JSON（解析与抽取除外，它们结束时打印一行 JSON 汇总）。

## 许可

本项目以 [MIT](LICENSE) 许可发布；`packages/alloy_data_extraction` 保留其自带的 [Apache-2.0](packages/alloy_data_extraction/LICENSE) 许可。
