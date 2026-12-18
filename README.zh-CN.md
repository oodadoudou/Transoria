<p align="center">
  <img src="assets/readme/transoria-hero.svg" width="100%" alt="Transoria">
</p>
<p align="center"><strong>用你选择的模型，在本地把外文小说译成排版完整、即可阅读的电子书。</strong></p>
<p align="center">
  <a href="https://github.com/oodadoudou/Transoria/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/oodadoudou/Transoria?style=flat-square"></a>
  <a href="https://github.com/oodadoudou/Transoria/releases"><img alt="Downloads" src="https://img.shields.io/github/downloads/oodadoudou/Transoria/total?style=flat-square"></a>
  <img alt="Platforms" src="https://img.shields.io/badge/platform-macOS%20%7C%20Windows-lightgrey?style=flat-square">
</p>
<p align="center">
  <a href="README.md">English</a> |
  <a href="README.zh-CN.md">简体中文</a>
</p>

![Transoria 执行翻译](assets/readme/screenshots/zh-translation-run-v2.webp)

---

### 功能

- **保留原书结构的翻译**：输入 EPUB 或 TXT，输出章节、样式与排版完整的同一本书，中断后可续译。
- **一致的术语体系**：提取、审校并应用术语表，人名与专有名词全书统一。
- **内置校对** — 逐段比对原文，定位原文残留、漏译与译名不一致，支持一键重译。EPUB 样式无法自动对齐时，可将候选译文载入编辑区核对。
- **Agent 助手 (beta)**：对话和批量审校共用一个助手模型。无需创建对话即可保存全局 Prompt，新旧对话都从下一轮起使用。审校、术语表和 EPUB 编辑中可连续补充要求，助手按新指令调整计划。校对后可分两行发送「原译」和「新译」，唯一匹配时生成单处替换建议，采用后写入。点建议、存疑或修改记录旁的「再问 AI」，可在校对期间单独追问这段，也可用 `/btw` 引用选中的建议。新改法先预览，再由你加入待审。只有确认「用于后续校对」才会把规则交给当前任务。可指定只查人称性别。任务范围不清楚时，助手先询问，再开始审校。添加文件或多个文件夹，为译文配对双语版或独立原文。选择「普通校对（抽检）」或「深度校对」开始。检查人名时逐步显示关系草稿和引文。校对中也可编辑核心关系，确认后同书后续请求会使用最新设定。模型额度耗尽或单次运行累计收到超过 20 次 HTTP 400、429 错误时，校对会暂停并保留进度。检查模型配置后可从未审段落继续。反复出现的人名和称谓会逐处核对，可整组采纳或逐条处理。他和她的改动按本处指代单独判断，韩文原文或人物记录无法支持的改动会列为存疑。生成和采纳建议时都会检查是否误删整句。可按章、卷或「前几章」指定范围，并只保留指定类别的问题，助手对照章节目录确定段落。审校时可按需读取更长的前后文；同一人名的改法在各组和续查之间保持一致，出现分歧时转为存疑。整书审校在模型并发和 RPM 限制内最多同时推进同一本书的八个区间。回复不完整时先保存进度，只补查无法确认已审完的段落。同句中涉及“我”的主宾代词互换可一起采纳和撤销。计划中可查看失败原因，从剩余段落续查。服务商允许时，整书审校不设单次输出上限。回复被截断时自动拆分到单段，同批仅余一段被截断时再自动补查一次。仍未审完的段落单列，后续章节照常进行。连续两个区间因截断毫无进展时保存进度并暂停。转入后台时沿用本轮同一要求下的已审进度，后续批次使用采纳后的译文。同一处有多个改法时，选定一个后其余选项自动收起，撤销后可重新选择。普通校对默认抽检全书 20% 的段落，可在模板首行设置比例，也可在运行或暂停时直接发送「抽检比例：40%」。调整后保留已审结果，只补差额。按章分配样本，优先扩查人名异写、漏译和称谓疑点。发现人名异写或全书术语冲突时，校对暂停，确认选项显示在聊天输入框上方。最后一项术语确认后自动从断点继续。旁白视角和谐音等有疑问的修改单独审阅。80% 目标只评估未检出疑点的段落比例。继续深度校对可跳过已完整审校的段落，扩查过的段落会补查其他问题。新对话中用相同资料重复同一任务时，可打开原任务或从头开始。相同术语改法合并确认，性别称谓和删减依据不足时需单独核对。续查跳过已核实的段落，单模型可以接着上次读取的正文做判断。多步检查固定显示本轮计划和当前步骤。全书任务按区间显示进度，可从断点继续；另开一轮专项检查时，两者的状态和操作独立显示。普通对话中断时会显示原因和本轮结果。纯译文或未对齐的段落会结合前后文检查人物、动作和时间线，审阅时标明依据。一条修改能匹配多处时，助手最多请模型选一次位置。无法定位的修改列入存疑，供手动核对。存疑卡片分行显示原文、当前译文和建议译文，可展开引文。采纳或拒绝后，聊天入口同步更新待审数，全部处理后可查看已采用记录或继续处理存疑。若译文已变，批量采用会保留其他句子的修改，把冲突项单列，供译者对照现稿处理。可复制草稿、已发送的消息和历史回复。可编辑内置快捷提示词或自建模板，跨对话复用。升级保留已保存的修改和顺序，新模板追加到末尾。按对话保留审阅记录，可逐条、分组或一键采用全部待处理建议，可在记录中核对段落或术语的修改前后差异，再按次撤销。模型返回的思考内容可在对话中展开。助手按书匹配术语，可提议调整章节、目录、样式和书籍信息，也可生成格式转换、合并、压缩或修复后的副本。
  在对话的「请求记录」中可查看被拦截的校对段落和未通过校验的建议，导出的脱敏日志不含正文、对话和密钥。Windows 文件被临时占用时自动重试。若仍无法保存，请保持应用开启，解除占用后继续。
- **自选模型**：兼容主流服务商与 OpenAI 兼容接口，支持预设、多线路并发、速率控制与自动兜底。
- **完整的 EPUB 工具链**：内容编辑、批量替换、压缩、合并、格式转换、修复与元数据编辑。

![Transoria EPUB 工具](assets/readme/screenshots/zh-epub-tools-v2.webp)

### 为什么选择 Transoria

- **本地优先**：书稿与 API Key 仅保存在本机，文本只发送至你配置的模型服务。
- **为长篇而生**：分块并发、断点续译，失败请求只补译缺失部分。
- **忠于原文**：译文与原文逐段对齐，而不是把正文拆散再拼接。
- **一体化工作流**：术语、翻译、校对与电子书整理，在同一个应用中完成。

### 安装

从 [Releases](https://github.com/oodadoudou/Transoria/releases/latest) 下载最新版本。

| 平台 | 下载文件 | 步骤 |
| ---- | -------- | ---- |
| macOS   | `Transoria.dmg` | 将 Transoria 拖入「应用程序」后启动。 |
| Windows | `Transoria.zip` | 在文件属性中解除锁定，解压后运行 `Transoria.exe`。 |

首次启动时，设置向导会引导你添加模型和 API Key。

### 从源码运行

需要 Python 3.11+ 与 Node.js 18+。

```bash
git clone https://github.com/oodadoudou/Transoria.git
cd Transoria
uv sync --extra gui --extra dev          # Windows: python -m pip install -e ".[gui,dev]"
cd frontend && npm install && cd ..
uv run --no-sync python app.py           # Windows: python app.py
```

### 本地工具 API

启动本地服务 `python -m transoria.bridge.http_server --no-static`。向 `/api/assistant.create_workspace` 提交包含 `paths` 的 JSON 获取会话，再用 `assistant.list_tools` 查看工具与参数。向 `/api/assistant.call_tool` 提交 `session_id`、`name` 和 `arguments` 即可查询或生成建议。建议可在同一工作区审阅，也可通过 `assistant.proposals` 查看、`assistant.resolve` 采用、`assistant.undo` 撤销。

### 社区

问题反馈 QQ 群：**1104197845**
