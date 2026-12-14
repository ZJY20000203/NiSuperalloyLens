# NiSuperalloyLens

> 基于大模型的镍基高温合金文献管线：多源检索 → 摘要筛选 → 全文下载 → 解析与结构化抽取。

项目把文献获取拆成彼此独立、可断点续跑的阶段。检索与筛选各自维护批次和断点，下载只读取筛选导出的名单并使用自己的 SQLite 账本；每个阶段都可以单独中断、续跑和排查。

```text
src.collect   检索      → output/collects/corpus.jsonl
src.screen    摘要筛选  → output/screenings/<配置>/selected.jsonl
src.download  全文下载  → output/downloads/{pdf,xml}/
src.parse_papers → src.extract_papers   MinerU 解析与结构化抽取（目前读取历史运行目录）
```

## 目录结构

```text
src/
├── collect.py / screen.py / download.py   # python -m 入口
├── parse_papers.py / extract_papers.py    # MinerU 解析与结构化抽取（历史运行目录）
├── common/        # 论文记录模型、原子写入与文件锁、进度、配置、路径、URL 校验、脱敏
├── collection/    # 检索：布尔查询翻译、分页适配器、来源接口、批次调度、跨批次语料
├── screening/     # 筛选：CLI、调度、并发工作线程、SQLite 账本、classify/（提示词、规则预筛、LLM）
└── downloading/   # 下载：CLI、批次调度、单篇获取与校验、账本与迁移、失败报告
packages/alloy_data_extraction/   # MinerU 客户端与 V2 抽取（本地可编辑安装的子包）
tests/                            # 离线单元与集成测试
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
| `SCREEN_PROMPT_VERSION` | 筛选提示词：`ni-screen-lite` / `ni-screen-std`（默认）/ `ni-screen-full` |
| `LIT_DOWNLOAD_PROXY` | 可选，`--proxy-mode proxy` 时的下载代理 |
| `MINERU_API_KEY`、`MINERU_MODEL_VERSION` | MinerU v4 PDF 解析；模型默认 `vlm`，也支持 `pipeline` |

以下命令均在项目根目录执行。PowerShell 示例使用单引号包裹含双引号的检索式；CMD 写法见文末。

## 1. 检索：`src.collect`

只检索元数据，不调用模型、不下载全文。新批次必须提供 `--query`、`--sources` 和 `--max-results`；`--year-from`、`--year-to` 可选。只选一个来源时 `--search-workers` 默认 1，选多个来源时必须显式指定。

```powershell
# 自动分配 output/collects/YYYY-MM-DD_Cn 下的新批次目录
python -m src.collect --query '"nickel-based superalloy" AND creep' --sources scopus springer arxiv --year-from 2015 --year-to 2025 --max-results 50 --search-workers 3

# 续跑：只能配合 --resume 使用 --collect-dir（批次名或 output/collects 下的直接子目录）
python -m src.collect --resume --collect-dir 2026-12-06_C2
# 原批次因上限停止时，提高 --max-results 从已保存的偏移或游标继续
python -m src.collect --resume --collect-dir 2026-12-06_C2 --max-results 20000
```

- **查询语法**：布尔 `AND`、`OR`、`NOT`、带引号短语和括号，不支持隐式 AND。各来源按自己的语法翻译，翻译警告写入来源状态。Scopus 整体包在 `TITLE-ABS-KEY(...)` 中；Springer 使用 API 默认范围且不能表达 `NOT`（会放宽该条件，不应视为精确排除）；arXiv 使用 `all:`。各平台索引范围并不等同。
- **年份**：随 API 请求发送（Springer 转为 `datefrom:` / `dateto:`），收到结果后再本地复核；有年份范围时，无年份和区间外的记录不进入语料。
- **上限**：`--max-results` 是每个来源的原始记录总上限，不是去重后论文数，也不是增量。续跑复用保存的查询、来源、年份和并发，唯一可改的是提高 `--max-results`；已取尽的来源不会重跑。
- **Scopus 游标**：始终使用服务器游标分页（不受 5000 条偏移上限限制）。页面写盘后才推进断点；游标被拒或停止前进时批次停止，不会自动回退或声称已取全。记录缺标题、摘要或下载路径时，按 EID 最多补查一次详情。
- **并发**：不同来源可同时检索，同一来源按页串行；每页保存后再推进该来源的断点。
- **主语料**：每个批次正常结束后自动重建 `output/collects/corpus.jsonl`：先跨批次合并重复项（包括能唯一对应 DOI 的 Scopus EID），再要求非空 `paper_id`、标题、摘要、来源，以及有效 DOI、出版商落地页或 PDF 链接中的至少一项（Scopus 记录页不算）。未达标记录写入 `not_in_corpus.jsonl`（含 `exclusion_reasons`），只用于排查。若批次已完成但汇总中断，对原批次执行 `--resume` 即可补做，不会重新请求来源。
- **终端输出**：进度写到 stderr，页面保存后显示来源页码、累计条数和耗时；结束时显示原始数、去重数、主语料总量，以及较短年份范围内的逐年条数。

## 2. 筛选：`src.screen`

从 `output/collects/corpus.jsonl` 读取去重语料，用大模型按标题、期刊、年份和摘要分为 `relevant` / `gray` / `irrelevant`。明确的非研究条目（撤稿、勘误、社论等）先由规则排除，不调用模型。

```powershell
# 新开一批：最多 100 篇需要调用模型的论文，最多 4 个并发请求
python -m src.screen --max-papers 100 --screen-workers 4
# 只筛指定论文（.txt 每行一个 ID/DOI，或含 paper_id/doi 列的 .csv）
python -m src.screen --paper-ids gold.csv --screen-workers 4
# 续跑：批次名或 stderr 输出的完整批次路径
python -m src.screen --resume --screen-dir 2026-12-06_S1
# 只刷新入选名单，不请求模型、无需 API 密钥
python -m src.screen --export-only
```

- 不带参数只显示帮助。`--timeout`（单次请求超时，默认 120 秒）和 `--max-attempts`（每篇总尝试次数，默认 3）新建和续跑均可设置。
- **配置目录**：批次位于 `output/screenings/<配置>/YYYY-MM-DD_Sn/`。配置名由模型和提示词版本组成；模型、服务地址或实际提示词变化时自动使用新配置目录，续跑旧批次需恢复其原配置。只换 API 密钥、超时、尝试次数或并发不换目录。修改提示词时建议同时更新版本号以便辨认。
- **续跑**：固定队列不变，不得传入 `--max-papers`；省略 `--screen-workers` 沿用该批上次的并发。每篇完成即提交 SQLite，已发出但未提交的请求中断后可能重做。
- **复用**：输入一致时复用已有结果（包括排除结果）；只补链接不重筛。缺摘要的论文转人工复核，不占模型名额。
- **产物**：配置目录下的 `screening.sqlite3` 是唯一的断点来源；批次目录的 `screening.jsonl` 和 `summary.json` 是逐篇结果与汇总；配置目录的 `selected.jsonl` 按最新语料重建，只保留输入匹配且标签为 `relevant`（先）或 `gray`（后）的论文，供下载读取。
- **状态**：`done` 才有标签；`manual` 表示缺摘要，`failed` 表示技术失败（可续跑）。列出某批需人工复核的论文：

```powershell
Get-Content -LiteralPath "<批次路径>/screening.jsonl" -Encoding UTF8 |
    ForEach-Object { $_ | ConvertFrom-Json } |
    Where-Object { $_.status -eq 'manual' } |
    Select-Object paper_id, title, reason
```

- **与人工金标准对比**（只读，不调用模型）：`python -m src.screening.compare --gold gold.csv`，格式见 [gold.py](src/screening/gold.py)。

## 3. 下载：`src.download`

只读取筛选名单，不调用模型、不修改筛选结果。不带参数只显示帮助。

```powershell
# 按当前 DF_MODEL_ID / DF_BASE_URL / 提示词匹配筛选配置，新建一批：最多尝试 100 篇
python -m src.download --max-downloads 100
# 中断后，按顺序续跑所有配置的未关闭批次
python -m src.download --resume
# 排查权限等原因后，在新批次中显式重试符合条件的终止项
python -m src.download --max-downloads 100 --retry-terminal
# 调整并发、间隔和网络模式
python -m src.download --max-downloads 100 --download-workers 3 --delay 2 --proxy-mode proxy
```

- **固定批次**：发起请求前先把最多 `N` 篇待尝试论文的队列提交到 SQLite。同一配置仍有未关闭批次时不能新建；同一篇尝试多个来源只占一个名额，跳过、复用和从磁盘恢复不占名额，`N` 也不是成功下载数。名单未更新时可先运行 `python -m src.screen --export-only`。
- **续跑**：`--resume` 与 `--max-downloads` 互斥，不新建批次，也不以新论文填补队列。已从名单移除的未处理论文记为 `withdrawn`。续跑只继续可重试的工作，不重试已终止的失败；下载路径变化或访问条件改善时，用新批次（可加 `--retry-terminal`）重新考虑。
- **获取顺序**：每篇取一份可用全文，优先 PDF 链接，其次 Elsevier 全文 API（PDF，再 XML）与 Wiley TDM，最后落地页（含 `citation_pdf_url`）和 DOI 跳转。首页预览、非全文 XML 和损坏文件不算成功；受权限限制的项记录原因，不规避出版社访问控制。凭据不随跨源重定向转发；Wiley TDM 请求进程内共享至少 5 秒间隔。
- **共享全文**：所有配置共用 `output/downloads/` 下的 `pdf/`、`xml/`、`download_state.sqlite3`、`failures/` 和 `state/`。已校验格式和 SHA-256 的文件跨配置复用，不因链接或网络模式变化而重下；有效全文已落盘但未入账时可恢复，不做字节级续传。旧的按配置分目录的下载会一次性导入共享目录，源文件保留。
- **并发与网络**：`--download-workers` 默认 10，只控制下载；`--delay` 是每个工作线程相邻任务的间隔。`--proxy-mode direct`（默认）不继承任何环境或系统代理；`proxy` 依次取 `--proxy-url`、`LIT_DOWNLOAD_PROXY`、`HTTPS_PROXY`/`HTTP_PROXY`，缺失时报错而不静默直连。代理凭据请放在 `.env`，不要写进命令历史。
- **结果字段**：`acq_status` 为 `acquired`、`access_denied`、`not_found` 或 `manual_review`。
- **退出码**：仍有可重试失败时为 `1`，批次保持未关闭；批次关闭或无可续跑批次时为 `0`（关闭不代表每篇都取得了全文）。

### 人工复核下载失败

当前失败报告位于 `output/downloads/failures/paper_*.json`。人工只编辑其中的顶层 `status` 和 `review_note`：

- 改为 `"excluded"`：不再计入有效下载目标或待复核数（筛选名单本身不变）。
- 改回 `"needs_review"` 或 `"retryable"`：撤销排除。不会自动重开已关闭批次；仍为终止失败时需开新批重试。

论文成功下载后，报告移到 `failures/history/`。每次运行下载（包括无批次可续跑时）都会刷新 `output/downloads/state/status.json` 中的复核统计；每批的 JSON 汇总追加到 `state/summary.jsonl`，仅供查看。

## 4. 解析与抽取（历史运行目录）

这两个入口目前只读取**历史运行目录**（含 `state.jsonl`、`download_status.jsonl` 和 `pdfs/`），尚未接入上面的共享下载目录。显式运行解析时才会把校验通过的 PDF 上传到 MinerU；解析成功后可另行运行抽取，向抽取模型发送正文选段。请仅处理获准上传到这些服务的论文。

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
| `output/collects/not_in_corpus.jsonl`、`<批次>/not_in_corpus.jsonl` | 未入库排查清单（含 `exclusion_reasons`），与主语料互不重叠 |
| `output/screenings/<配置>/screening.sqlite3` | 筛选断点与可复用结果 |
| `output/screenings/<配置>/<批次>/screening.jsonl`、`summary.json` | 逐篇筛选结果与批次汇总 |
| `output/screenings/<配置>/selected.jsonl` | 累计入选名单，下载的唯一输入 |
| `output/downloads/download_state.sqlite3` | 共享下载账本：固定批次队列与每篇全文的状态、路径、格式和哈希 |
| `output/downloads/pdf/`、`xml/` | 各配置共享的已校验全文 |
| `output/downloads/failures/` | 当前失败报告及成功后的历史 |
| `output/downloads/state/` | `summary.jsonl`（批次汇总）、`status.json`（复核统计）、`migration.json`（旧目录导入记录） |
| 历史运行：`parse_batches.jsonl`、`parse_status.jsonl`、`parsed/<paper_key>/` | MinerU 批次断点（不含签名链接或密钥）、逐篇结果、正文 Markdown 与自校验清单 |
| 历史运行：`extraction_status.jsonl`、`extracted/<paper_key>.json` | 逐篇抽取状态与 V2 结果：论文、力学、蠕变、工艺 |

- **检索按来源和页恢复**：先保存本页，再推进游标；同页重取不会产生重复 `paper_id`。
- **筛选按论文恢复**：每篇结论立即提交；修改提示词后新筛选使用新配置，原批次只能在原配置下续跑。
- **下载按论文恢复**：已校验文件不重复请求；网络错误和限流可重试。
- 目录中的 `.run.lock` 是进程互斥锁，运行时不要删除。所有终端进度写到 stderr，不向 stdout 打印 JSON（解析与抽取除外，它们结束时打印一行 JSON 汇总）。

## Windows CMD 写法

提示符形如 `C:\Users\...>` 时，用双引号并转义内层引号：

```cmd
python -m src.collect --query "\"nickel-based superalloy\" AND creep" --sources arxiv --max-results 5
```

## 开发与测试

```powershell
python -B -m unittest discover -s tests -v
```

测试全部离线运行（网络请求均已替换）。解析/抽取测试需要已安装 `packages/alloy_data_extraction`，否则自动跳过。

## 许可

本项目以 [MIT](LICENSE) 许可发布；`packages/alloy_data_extraction` 保留其自带的 [Apache-2.0](packages/alloy_data_extraction/LICENSE) 许可。
