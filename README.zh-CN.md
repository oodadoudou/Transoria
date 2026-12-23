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

问题反馈 QQ 群：**1104197845**

![Transoria 执行翻译](assets/readme/screenshots/zh-translation-run-v2.webp)

> [!IMPORTANT]
> 作者保留所有权利。源码仅供展示，未经作者书面许可，禁止任何形式的修改、集成、分发、转售或二次开发。第三方组件适用其各自的许可。

---

### 功能

- **保留原书结构的翻译**：输入 EPUB 或 TXT，输出章节、样式与排版完整的同一本书，中断后可续译。
- **一致的术语体系**：提取、审校并应用术语表，人名与专有名词全书统一。
- **内置校对** — 逐段比对原文，定位原文残留、疑似混入的外文、漏译与译名不一致，支持一键重译。EPUB 样式无法自动对齐时，可将候选译文载入编辑区核对。
- **Agent 助手 (beta)** 按章或整本核对人名、称谓和代词。有原文时对照原文，只有译文时结合上下文校对。助手会跟踪叙事视角，在章节交界处连读前后文。遇到身份、称谓或指代疑问时，可按具体问题从全书找出场介绍和反例。补查只复核有疑问的段落。<br>
  抽检时会检索全书用例，并行分析独立线索，按语境复核具体疑点和可能重复的错误。可恢复的请求会自动重试。结果里只汇总仍需补查的区间，重试详情可在请求记录中查看。局部疑点留在存疑列表，影响后文的关键译名会暂停等你确认。你可以追问建议的依据，逐条或批量采纳，也可以撤销修改。
  在选项顶部设置「全局 Prompt」。人物关系逐组更新，可按原名、译名或别名查找人物，点选人物或组织查看关联和证据。可在校对中确认全部或只确认所选关系，关系表不设条数上限。点击输入框上方的进度可查看请求记录和扩查依据。
- **自选模型**：兼容主流服务商与 OpenAI 兼容接口，支持预设、多线路并发、速率控制与自动兜底。
- **完整的 EPUB 工具链**：内容编辑、批量替换、压缩、合并、格式转换、修复与元数据编辑。

![Transoria Agent 助手核对漏译并给出修改建议](assets/readme/screenshots/zh-agent-v2.webp)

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


