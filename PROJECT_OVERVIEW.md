# 📚 Literature Analyzer 项目介绍

## 这是什么

一个把"一堆 PDF 论文"自动变成"结构化知识库 + 可检索文献库 + 可生成综述"的流水线工具。核心解决的问题是：科研/工程场景里读文献效率低、笔记零散、想写综述时手动翻找引用又慢又容易漏——这个项目把从"拿到 PDF"到"写出带引用的综述初稿"整条链路都自动化了。

整个系统分两大部分：**入库流水线**（把 PDF 变成结构化笔记）和 **综述生成器 litreview**（在已入库的文献上做检索增强生成）。两者共享同一个 SQLite 状态库，衔接得比较紧。

## 一、入库流水线

**处理链路**：`input_pdfs/*.pdf` → MinerU（OCR 解析，提取正文/公式/表格/图片）→ 大模型分析（摘要/关键词/结构化字段提取）→ 输出两份产物：
- Obsidian 笔记（带 frontmatter、原始摘要、配图，直接扔进 Obsidian vault 就能用双链检索）
- Excel 知识库（汇总表，方便筛选/统计）

**两种运行模式**，由 `daemon.py` 常驻进程调度：
- **实时模式**：每 10 分钟扫一次 `input_pdfs/`，来了新文件立刻处理
- **批处理模式**：攒一批走 SiliconFlow 的 Batch API，成本打 5 折；按固定间隔轮询提交/拉结果（默认每 30 分钟提交、每 120 分钟拉取，`BATCH_SCAN_INTERVAL_MINUTES`/`BATCH_FETCH_INTERVAL_MINUTES` 可调），容器重启时还会做冷启动检测补跑
- **教材定时入库**：与上面两种模式互不干扰，固定每天 `BOOK_INTAKE_TIME`（默认 03:00）跑一次，按 `BOOK_DAILY_PAGE_BUDGET`（默认 2000 页）预算逐本处理 `BOOK_INPUT_DIR` 里的教材，用不完的页数留到下一晚，详见下方"教材/书籍入库"

**生产级的细节打磨**（这些是踩过坑之后加的）：
- SHA-256 哈希去重，重复的 PDF 不会重复烧 token
- MinerU 的中间产物（正文 md、公式/表格切片、`content_list.json`）在**批处理模式下故意保留**，因为综述生成器的 `enrich` 要靠它免费解析元数据、`figures.py` 要靠它自动插图——删了就只能改花钱调大模型。代价是占盘：当前论文侧 843MB、教材侧 2.0GB。只有实时模式（`RUN_MODE=realtime`）用完即删。
- 解析出口按 `MIN_MARKDOWN_CHARS=200` 拦空结果：MinerU 返回 success 不代表抽出了字，扫描件和纯图版 PDF 常常只给个空 `full.md`，放行的话大模型只能靠标题编，编出来的还会写进 Obsidian 和 Excel
- 网络抖动/API 超时这种临时错误会自动重试，页数超限/文件损坏这种永久错误不会瞎重试
- MinerU key 支持配置多个，额度用完自动切下一个，不会因为某个 key 失效整条流水线卡死
- 运行历史全部落盘到 `data/pipeline_history.jsonl`，配 `cli.py status/history/doctor` 几个命令行看板做日常运维

## 二、综述生成器（litreview）

这是最近几轮迭代的重点，把"文献库"升级成了"能问能写"的检索增强生成系统。

**检索链路**：文献分块 → Qwen3-Embedding-8B 向量化（4096 维，中英文跨语言检索能力强）→ 向量召回 50 个候选 → Qwen3-Reranker-8B 精排取 top 24 → 大模型逐条给证据打分（≥6 分才保留，避免拉不相关的内容进正文）→ 只依据筛选出的证据写作，并强制标注引用来源。

**结构化元数据**：额外建了 `paper_details`（中英文标题/DOI/作者/期刊/年份/关键词，以及区分 8 种文献类型的 `doc_type`、专利的申请号/申请日/法律状态、标准的标准号/实施日期）、`paper_assets`（图表+图题+页码）、`paper_references`（每篇论文自己引用的参考文献逐条记录）三张表。提取策略是"免费优先"——先从 MinerU 产出的 `content_list.json` 本地解析（正则抓 DOI、按 block 类型取图表和参考文献），解析不出来的字段才调用大模型补，省了不少 token。

**输出格式**：标准论文式排版，章节标题自动编号（`1 引言` → 正文各章依次编号 → 最后一章 `结论与展望`），不含摘要和关键词块，参考文献按 GB/T 7714 最新标准编号（`[n] 作者. 标题[J]. 期刊, 年份. DOI: xxx`，超过 3 位作者截断为"等"/"et al"），英文文献用国际通行格式。生成 Markdown（写进 Obsidian）的同时用 pandoc 自动导出同名 Word 文档，方便直接拿去投稿或汇报用。

**命令行用法**：`review.py index`（建向量索引）→ `enrich`（提取结构化元数据）→ `search`（检索调试）→ `outline`（先出大纲，可手改）→ `generate`（正式生成，支持指定侧重方向/目标字数/章节数）。另有几条台账类命令：`status`（索引统计）、`types`/`set-type`（文献分类）、`patents`/`standards`（专利与标准台账）、`add-book`（教材入库）。

**教材/书籍入库**：`review.py add-book [pdf/epub 或目录]` 走一条轻量通道——把教材当作**检索语料**加入(供 search 与综述引用)，但不做 LLM 全文分析、不进 Obsidian(省钱)，只进 Excel。按扩展名自动分流两条路径：PDF 常超 MinerU 单任务页数上限，会用 pypdf 自动拆分再拼回同一 doc_id；EPUB 是数字文本，直接用 pandoc 转 markdown 入库（无需 MinerU），元数据优先读 EPUB 自带的 OPF/dc 字段。输入输出目录与论文流水线平行、独立管理：不传路径时默认扫 `BOOK_INPUT_DIR`(`./input_books`)，解析结果按`书名_doc_id前8位`分子文件夹落进 `BOOK_OUTPUT_DIR`(`./book_output`)，不与论文的 `MINERU_OUTPUT_DIR` 混放。检索时各类文献默认混用(可用 `--corpus` 限定)。

**文献类型**：库里不止论文和教材——专利、国标行标、协会年报、企业财报、机构研究报告、网页资料都会混进来，而它们的参考文献著录格式各不相同。所以有一张按 GB/T 7714-2015 编的类型码表，集中在 `litreview/doctype.py` 一个文件里：论文 `[J]`、专著教材 `[M]`、专利 `[P]`、标准 `[S]`、报告 `[R]`、学位论文 `[D]`、会议论文 `[C]`、网络资源 `[EB/OL]`。这个词表是**唯一真相源**——命令行的 `--corpus`/`--type`/`--status` 选项、MCP 的参数校验、分块参数全由它派生，**加一种类型只改这一个文件加一个著录分支**，漏了分支测试会当场炸。`review.py types` 看分类总览，`review.py set-type <文献> --type report` 人工指定。

其中**只有专利和标准能自动识别**，这是有原因的：专利有 INID 码、标准有强制封面格式，都是硬格式；而协会年报、企业财报、研究报告**跟一篇长论文在版式上没有任何可靠差别**，扉页有标题有机构名有年份，再往下就是正文，硬凭关键词猜的误判率高到会污染整个库。所以这几类一律人工指定，词表里写明 `detect: False`，有人想给它们加自动识别时会先撞上一条专门盯这件事的测试。自动识别也一律要求**命中 ≥2 个标记**，绝不凭单个关键词——论文正文里写"按 GB/T 4945—2002 测定"是家常便饭。

**专利**：不需要单独入口，跟论文走同一条流水线，`enrich` 阶段按扉页的 INID 码（`(21)申请号` `(22)申请日` `(72)发明人` 这类全球通用的著录项目代码）自动认出来，认出来后发明人/申请人/申请日直接从 INID 码取，跳过 LLM 补缺。这里有个关键区分：**"状态"其实是两件事**——出版阶段（专利号末尾种别码 `A`=申请公布、`B`=发明授权、`U`=实用新型）和保护期（申请日 + 20/10/15 年）是印在 PDF 上的事实，本地现算、零成本、不落库；而驳回、撤回、欠年费失效、无效宣告这些**真正的法律状态既不在 PDF 上、又会随时间变化**，只能人工核实，落 `legal_status` + `status_checked_at` 两列（必须带核实日期，否则数据会悄悄烂掉）。没核实过就明说"未核实"，绝不拿种别码 `B` 冒充"现在仍然有效"。

**标准**：判据是"中华人民共和国国家标准"类抬头 + 标准号 + 发布/实施双日期，抽出标准号、中英文名、实施日期、发布机构。这块的坑全在解析质量上，而且靠想象一个都想不出来：MinerU 会把标准号里的斜杠破折号包进 HTML 标签（封面印的是 `GB/T 32952—2016`，解析出来是 `GB<sup>/</sup>T32952<sup>—</sup>2016`），会把整页封面渲染成造字乱码（`犌犅／犜7363—2021` 其实是 `GB/T 7363—2021`），而"代替 GB/T 1677—1981"往往印在真编号**前面**、先撞上就会把作废的旧版号当成本标准的号。所以测试里的正样本**全是从生产库原样抠出来的真实封面文本**，改正则前先去那里加一条真实样本。标准同样分"封面事实"和"人工结论"：实施日期不会变，而现行/被代替/废止会变且 PDF 里没有，只能 `review.py standards --set` 人工录入，**绝不拿实施日期冒充现行状态**——一份已废止标准的限量值被当成现行的引用，后果是实打实的。

重扫存量文献统一走 `review.py types --rescan [--apply]`（专利和标准一起扫，只跑正则、不调 LLM、默认预演）。标准的正文是逐条条款、一条一个意思，用大块反而检得更糊，所以它跟论文共用一套分块参数——顺带的好处是论文→标准的重新归类**不需要重建索引**。

**教材每日定时入库**：不用手动逐本跑 `add-book`——`daemon.py` 固定每天 `BOOK_INTAKE_TIME`（默认 03:00）扫一次 `BOOK_INPUT_DIR`，按文件名排序、PDF 累计页数不超过 `BOOK_DAILY_PAGE_BUDGET`（默认 2000）逐本入库，超预算的留到下一晚（排在最前的第一本例外，哪怕单本就超预算也会处理完，避免超大部头永远排不上）；EPUB 走 pandoc 不占用这个页数预算。成功入库后自动增量建索引（`REVIEW_AUTO_INDEX`）。想不等到凌晨立即跑一次，可执行 `python -c "import daemon; daemon.book_intake_job()"`。

## 二·五、文本资料（DOCX/MD/HTML/TXT）向量化入库

**PDF 走全流水线，其余文本资料走一条更轻的通道**（`doc_ingest.py`）。目标是把"一堆零散的 DOCX/记事/网页"也变成可检索向量，而不动 LLM 精读——避免 1 万多份全部跑大模型分析烧钱。

| 内容 | PDF | 文本资料 |
|---|---|---|
| 解析 | MinerU v4（OCR+多模态） | python-docx / BeautifulSoup / pandoc / LibreOffice |
| LLM 分析 | DeepSeek Batch（打 5 折） | **不做**（省 token） |
| 产出 | 精读笔记 + 结构化元数据 + 向量 | 纯文本笔记 + 向量 |
| 入口 | `batch_pipeline.py` | `doc_ingest.py sync` |

**`doc_ingest.py sync` 流程**：递归扫描源目录（只读）→ SHA-256 内容去重（同内容不同路径只嵌入一次）→ 按格式提取正文 → 写 Obsidian 笔记（`原始文档/<分类>/`）→ 分块 → 嵌入。全部文本资料进入同一个 `review_chunks` 向量表，与 PDF 检索**共用一套向量空间**（都是 Qwen3-Embedding-8B），所以一个 `search_literature` 就能同时召回 PDF 精读笔记和 DOCX 原文片段。

**三层提取兜底**（踩坑后加的）：`python-docx` 解不开宏文档/损坏容器 → 退 `pandoc`；pandoc 也打不开 → 退 LibreOffice `soffice --headless`。这一套把可救的文件几乎全救回（生产库 753 失败 → 39 个，剩余 39 个是源文件本身 0 字节/字节不足/非 OOXML，任何工具都解不开）。

**断点续跑与稳定性**（本轮为跑 1 万+ 大库专门打磨）：
- manifest（`source_import_manifest.json`）**只加载一次**，循环内改内存 dict，按**嵌入批次**统一写盘——之前逐文件 write 一次，1.4 万文件 = 上万次全量 JSON 序列化 + 原子替换，在 Windows 上高频撞文件锁（`PermissionError`/`FileNotFoundError`）
- Windows 写盘用 `os.replace(tmp→final)` 会被占用句柄拒绝：改写为**先 unlink 目标 + 5 次重试递增退避 + 兜底直写**
- 新增文件由 daemon 每 30 分钟增量同步（`doc_sync_job`），全量进程运行时自动跳过避免 manifest 并发写

## 三、MCP Server：在对话里直接用

`mcp_server.py` 把整个文献库检索和综述撰写能力包装成标准 MCP 协议 server，Claude Code / Claude Desktop / Cherry Studio 这些客户端配置一下就能在对话里直接调用，不用自己敲命令行。开放了 7 个工具：查库状态、语义检索（可按任一文献类型限定语料）、查单篇文献元数据（专利号、标准号也能查）、查专利/标准台账（`doc_status`）、生成大纲、后台起一篇综述（因为耗时 7-30 分钟，用的是"秒回 job_id + 轮询"的异步模式）、查生成进度。检索结果会带类型标签，调用方模型看到 `[标准 GB 38400-2019]` 才知道这段限量值出自强制性文件而非某篇论文的实验结论，两者的可引用分量完全不同。

走 stdio 协议，所以除了本机直连，也能让别的设备通过 SSH 接进来共用同一个库（经一条反向隧道落到跑着文献库的那台机器上）。7 个工具对论文库全是**只读**的，唯一的写入是把生成的综述 md/docx 落盘。专利法律状态和标准现行状态尤其刻意只读——那是要对外负责的结论，不能让模型自己判断完就写进生产库，只能走 CLI 人工录入。

## 技术栈小结

Python 3.10+ / MinerU v4（PDF 多模态解析，强制 `vlm` 引擎）/ SiliconFlow 平台上的 DeepSeek-V3.1-Terminus（论文分析与综述写作，Batch API 打 5 折）+ Qwen3-Embedding-8B（4096 维向量化）+ Qwen3-Reranker-8B（精排）/ SQLite（状态、结构化元数据与向量，单文件）/ Jinja2（笔记与综述模板渲染）/ pandoc（Word 导出、EPUB 转换）/ FastMCP（MCP server）/ Docker + docker-compose（部署）。

> 模型选型上有个硬约束：整个 SiliconFlow 账户里只有 DeepSeek V3 / V3.1-Terminus / R1 支持 Batch 推理，其余型号提交时直接报 `20088 not support batch inference`。而 V3 已于 2026-07-24 后全量返回 429、R1 是推理模型不适合结构化抽取——**Terminus 是目前唯一跑得通的选择**，换模型前务必先确认 Batch 支持。

## 现状

入库流水线和综述生成器都已跑通。**论文侧**：PDF 精读笔记持续导出中（当前 daemon 驱动，117 篇已导出 + 在途 Batch）；**文本资料侧**（本机心理学资料库）：**14,770 个文本文件已全部入库向量化，去重后 5,822 篇唯一文档、39,802 块向量**，与 PDF 共用同一向量空间、一个 MCP 检索同时覆盖两侧。生产库在 `F:\literature-workflow-data\batch_tracking.db`，输出知识库在 `F:\个人知识库`。

MCP 三客户端（Hermes / Codex / Cherry Studio）均配置完成并**端点级验证通过**（握手 + 7 工具列出 + `search_literature` 实测命中），实测检索「阿斯伯格 认知 创伤 人格」返回相关度 0.980/0.969/0.964 三个片段。入口源目录 `E:\obsidian知识库-资料版\02_原始资料` 保持只读，新增文件由 daemon 每 30 分钟自动增量入库。

**测试套件 164 个用例全绿**（`pytest -q`）。

## 四、代码审核与稳定性加固（2026-08-07）

2026-08-07 对全部约 1.1 万行 Python 做了全量审核（亲自深审核心文件 + 并行子代理全覆盖 + pyflakes 静态分析），并修复高优先级问题。审核确认：**SQL 全部参数化无注入、API 密钥均从环境读取无硬编码无泄漏、`_job_file` 路径注入防护有效、PowerShell 子进程命令为静态字面量无注入面**。

### 已修复的问题（按严重度）

| 级别 | 文件 | 修复 |
|---|---|---|
| 🔴 P0 | `batch_pipeline.py` | 移除**全局 monkeypatch `shutil.move`**（曾污染所有 import 它的模块、源不存在静默吞错）。改为显式 `_safe_move()` 辅助函数仅在本文件跨设备移动点使用；`pipeline.py` 的归档回退逻辑因此恢复生效 |
| 🔴 P0 | `llm_router.py` | 修复 `@retry` 死代码：JSON 解析失败不再静默返回 `{"error":...}`，改抛可重试的 `_ParseRetryError` 让 `@retry` 退避重试；网络/API 错误本就上抛给 retry。重试耗尽由 caller 兜底，不再静默落脏数据 |
| 🟠 P1 | `recover_mineru.py` | 硬编码 `./data` mock 库路径 → 改用 `get_settings()` 真实 `DB_PATH`/`MINERU_OUTPUT_DIR`/`PROCESSED_PDF_DIR`（支持环境变量覆盖），不再连错 mock 库 |
| 🟠 P1 | `pipeline.py` | 归档失败回退死代码——随 P0-1 移除 monkeypatch 一并解决（`shutil.move` 恢复原生抛异常语义） |
| 🟠 P1 | `batch_pipeline.py` | `init_db` 加 `PRAGMA busy_timeout=30000` + `WAL`，消除多进程并发写 `database is locked` |

修复后 `pytest -q`：**164 全绿，无回归**。

### 2026-08-07 二次加固：P2/P3 批量修复

| 级别 | 文件 | 修复 |
|---|---|---|
| 🟠 P2 | `batch_pipeline.py` | Batch 临时 jsonl 由固定文件名 `deepseek_batch.jsonl` → `tempfile.NamedTemporaryFile` 唯一路径，消除并发进程写同一文件的冲突 |
| 🟠 P2 | `litreview/bookintake.py` | `PdfReader` 改为 `with open(...) as _pf` 受控句柄，避免 Windows 源 PDF 句柄占用导致归档 move 失败（`split_pdf_if_needed` + `_pdf_page_count`） |
| 🟠 P2 | `litreview/local_embedder.py` | 零向量不再静默放行：检测到全零向量（模型退化）打 `[WARN]` + 可选回调，由调用方决定，防污染检索 |
| 🟠 P2 | `mcp_server.py` | `_jobs` 上限 `_MAX_JOBS=50`（`_load_jobs` 只加载最近 50 个 + `start_review` 淘汰最老已完成任务）；`job_id` 加微秒后缀 `_%f` 防同秒多次 `start_review` 覆盖 |
| 🟠 P2 | `litreview/enrich.py` | `_resolve_paper_dir` 规范化 + `os.path.commonpath` 约束解析结果必须在数据根目录内，杜绝 `../` 越界逃逸 |
| 🟡 P3 | `batch_pipeline.py` | `_mark_batch_failed` 加 `provider` 参数，日志正确记录 deepseek/siliconflow/gemini 来源；清除 `__main__` 重复 `import sys` |
| 🟡 P3 | `llm_router.py` | `detect_language` 吞异常时记录 `[WARN]`（回退 'en' 前留痕） |
| 🟡 P3 | `recover_mineru.py` | 清掉硬编码移入函数后剩余的未使用 import（json/shutil）、冗余 `BASE_DIR` |

### 2026-08-09：MinerU API 全量 PDF 处理 + 持续入库

- **PDF 处理**：用 MinerU v4 API（已有 key）替代本地 magic-pdf。>200 页自动拆分（180 页/块 → 合并），≤200 页直接上传。~2 分钟/PDF。
- **进度**（截至 08-09）：完成 1,275/3,155 PDF（40%），186K 页，8,320 万汉字。预计 2-3 天完成全量。
- **向量入库**：文本文件 1,149 已全部嵌入 `books_tracking.db`（+ `batch_tracking.db` 论文库）。PDF 待 API 完成后 `book_ingest.py` 自动读取 MinerU 输出入向量。
- **新增脚本**：
  - `mineru_service_api.py`：API 常驻服务（拆分+合并）
  - `mineru_queue.py`：SQLite 持久化队列（扫描/统计/重试）
  - `mineru_service.py`：本地 magic-pdf 常驻服务（CPU 模式，已验证可用）
  - `mineru_service_gpu.py`：GPU 启动器（独立 CUDA 12.8 venv at `obsidian知识库-书籍版3/tools/mineru-cuda`，torch 2.11.0+cu128，因 sm_120 内核兼容问题暂不可用）
- **MCP 双库检索**：`mcp_server.py` 支持论文库+书籍库，`search_literature` 自动合并查询。
- **164 测试全绿**。本地备份 `F:\文献工作流备份_20260808_books`。

### 2026-08-08：自动备份到 G盘(T3)
- **目标**：项目两个输出目录增量备份到 `G:\文献工作流_备份\`（G盘卷标 T3，1.9T）。
  - `F:\个人知识库` → `G:\文献工作流_备份\个人知识库`（375M：笔记/综述/附件/原始文档）
  - `F:\literature-workflow-data`（关键数据）→ `G:\文献工作流_备份\literature-data`（2.6G：batch_tracking.db 数据库+manifest+history+word_exports+processed_pdfs+reviews_jobs；**跳过** mineru_output 中间产物）
- **三层机制**：
  1. 开机自启 `AutoBackup_literature.cmd`（启动文件夹，每次开机增量同步）
  2. Hermes cron `3554e3d5e568` 每日 03:00 自动备份
  3. 手动 `python auto_backup.py`（随时）
- **脚本**：`auto_backup.py`（robocopy 增量 + shutil 文件复制），`daily_backup_literature.py`（cron wrapper），日志 `backup.log`。
- **注意**：`batch_tracking.db` 用 `shutil.copy2` 全量复制（1.1G），其余增量；daemon 运行期间复制 SQLite 可能有 WAL/一致性小节，但 backup API 更佳（可优化）。

### 2026-08-07 三次修复：综述参考文献"未知文献"问题
- **症状**：综述文末参考文献大量显示为 `作者不详. 未知文献[J]`（实测 0920 版 34 条里 22 条）。
- **根因**：`litreview/store.py` 的 `get_paper_meta()` **无参数**（综述大纲/生成全量取元数据）时不同步 `source_docs` 表（DOCX/MD/HTML 文本资料的元数据），导致综述正文检索引用到这些 DOCX 时，`format_reference` 拿不到 title → 渲染成"未知文献"。
- **修复**：`get_paper_meta()` 无参时也全量并入 `source_docs`（5822 行很小，无压力），并入时用 `try/finally` 关闭连接（否则 Windows 临时库文件被锁、测试清理报 PermissionError）。已从 papers 拿到的强标题不被源文档名覆盖。
- **验证**：重渲染 34 条参考文献 **0 条**仍为"未知文献"，全部拿到真实标题（如「你是20年被驯化成奴隶20260217」）；这 22 篇 DOCX 类型正确标为 `[R]`（report）而非错误的 `[J]`。`pytest -q` **164 全绿**。

### 已知未修复（低危，留待后续）
- `cli.py` / `litreview/stages.py` / `litreview/store.py` 顶层有少量未使用 import（pyflakes 报告，无害，不影响运行）
- `batch_pipeline.py` Batch 结果逐行解析硬编码结构（紧耦合，功能正常）


类型重扫已于 2026-08-04 对生产库执行完毕（迁移前热备份 `batch_tracking.db.bak.20260804-145343`），把 15 篇此前被当成论文的国标/行标归位。⚠️ 立项时按初版正则估的是 8 篇，实际 15 篇——差的 7 篇全被 MinerU 的 `<sup>` 标签和造字乱码挡住了，正则校准后才现形。同日还删掉了一份重复文献：`cffb6ff4`（原生解析）与 `aa1548c8`（OCR 版）是同一份 GB 38400-2019，源文件哈希不同所以入库查重没拦住；删的是 OCR 版——两版限量值一致，但 OCR 版把限值渲染成 LaTeX 的 `$\leqslant 10$ mg/kg`，会实打实拉低「≤10 mg/kg」这类查询的命中率，且丢了一张图。删除前数据库和 Excel 都留了备份。剩下的 14 篇标准和 2 篇专利的状态目前都是"未核实"，待人工查证后用 `standards --set` / `patents --set` 录入。部署也已去宿主机化——同一份 compose 靠一个 `.env` 就能在开发机、云服务器、别人的电脑上跑，并已在阿里云实机验证过一轮。

还欠着的：

1. **一次真实主题的端到端 `generate` 验收**——始终没用真实文献（而非造的假数据）完整跑过，GB 引用和排版在真实数据上的表现仍是未知数。这是最老的一笔欠账。
2. **Web UI**——目前全靠 CLI 和 MCP，"别人上传文件夹、填自己的 API Key 就能用"这个目标卡在这一步。
3. **打包分发与 LICENSE 选型**——分发之前必须定下来。
4. **元数据补缺还在多花钱**：178 篇里 176 篇调了大模型补 `DOI/作者/期刊/年份`，但其中 77 篇本来就抓到了 DOI——这些字段直接查 CrossRef 免费 API 就是权威值，比让模型猜准得多。
5. **Obsidian 笔记模板没跟上 8 类类型**：`obsidian_template.md` 是按期刊论文写死的，tag 恒为 `#paper`、抬头恒为「期刊/会议」，所以库里 15 篇标准和专利的笔记都顶着 `#paper` 标签、期刊栏写"未提取"。根因是笔记在导出阶段就渲染了，而类型要等 `enrich` 才判定——得把类型判定提前，或者在认出类型后回头改写笔记的 frontmatter。参考文献著录那条链路是对的，不受影响。
6. **没有删除文献的命令**：删一篇得手写脚本按顺序清 6 张表 + 证据缓存 + 三处文件 + Excel，漏一处留孤儿。该做成 `review.py rm`。
