<p align="center">
  <img src="assets/readme/transoria-hero.svg" width="100%" alt="Transoria">
</p>
<p align="center"><strong>Translate foreign-language novels into complete, ready-to-read ebooks — locally, with the models you choose.</strong></p>
<p align="center">
  <a href="https://github.com/oodadoudou/Transoria/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/oodadoudou/Transoria?style=flat-square"></a>
  <a href="https://github.com/oodadoudou/Transoria/releases"><img alt="Downloads" src="https://img.shields.io/github/downloads/oodadoudou/Transoria/total?style=flat-square"></a>
  <img alt="Platforms" src="https://img.shields.io/badge/platform-macOS%20%7C%20Windows-lightgrey?style=flat-square">
</p>
<p align="center">
  <a href="README.md">English</a> |
  <a href="README.zh-CN.md">简体中文</a>
</p>

![Transoria translation run](assets/readme/screenshots/en-translation-run-v2.webp)

---

### Features

- **Structure-preserving translation** — EPUB or TXT in, the same book out: chapters, styles and layout intact, with resumable runs.
- **Consistent terminology** — extract, review and enforce a glossary so every name reads the same from the first page to the last.
- **Built-in proofreading** — check passages against the source for untranslated text, omissions and inconsistent names. Retranslate in one click or adjust a candidate in the editor when its EPUB formatting needs review.
- **Agent Assistant (beta)** — choose one model for chat and batch proofreading. Save a global prompt for all chats, even before starting the first one. Send follow-up instructions during a chat or a whole-book review. Use **Ask AI** on a suggestion, open question or past edit to discuss one passage while proofreading continues. Type `/btw` to ask about a selected suggestion. Preview a new edit before adding it to review, or explicitly send a rule for the remaining work. Ask for a focused check such as gendered pronoun use. The assistant asks for clarification when the review scope is unclear. Pair a translation with a bilingual edition or a separate original. Spot check and Deep review both start with a chapter plan. Name checks build a live cast map with excerpts. Edit and confirm entries during a review to guide subsequent requests for that book. A provider quota stop saves progress for resumption. Review recurring name and title edits individually or as a group after contextual checks. Gendered pronoun changes are assessed separately for each passage. Korean-to-Chinese reviews flag uncertain pronouns when the original and character records lack supporting evidence. The assistant checks for lost sentences when proposing and applying edits. Passages without a matching source are checked for consistency against the surrounding translation. Compact review cards distinguish source text, current translation and suggested wording, with evidence available to expand. Review counts update as you apply or reject edits. Open questions and applied edits remain accessible separately. Bulk review preserves independent sentence edits and sets conflicting suggestions aside for comparison with the current translation. Name chapter, volume or “first N chapters” scopes and the kinds of issues to keep; the assistant resolves them against the chapter list. Reviewers can read wider context when a passage needs it, and name corrections stay consistent across batches and resumed reviews, with disagreements raised as questions. Whole-book reviews can work across up to eight ranges within the model’s concurrency and RPM limits. Progress is saved before follow-ups. When a reply is incomplete, only passages without reliable coverage need another check. Reciprocal changes between the narrator and another person in one sentence can be reviewed and undone together. The plan shows the reason for each unfinished range. Whole-book review lets the provider set reply length where supported. Truncated batches split down to individual passages. A lone truncated passage gets one more attempt after the rest of its batch succeeds. Remaining gaps stay available for retry while later chapters continue. Two consecutive ranges with no progress due to truncation pause the review. Background reviews reuse matching batches completed in the same turn. Later batches see accepted edits. Choosing one of several edits to the same text retires the alternatives. Undo restores them. If an edit matches several places, the assistant can ask the model once to choose a location. Unresolved edits go to manual review. Spot checks sample 20% of each book by default. Set the rate in the template or send “Sample rate: 40%” during a run or pause. The plan retains completed checks and fills only the gap. Follow-up checks focus on spelling variants, missing names and forms of address. When a name or term needs your decision, review pauses and the choices appear just above the message input. Review resumes automatically from the checkpoint after the last term is confirmed. More than 20 HTTP 400 or 429 responses combined in one run pause review so you can check the model and resume without losing progress. Review uncertain changes to narrative perspective and wordplay individually. The 80% target concerns passages without detected issues. Deep review skips fully reviewed passages and checks remaining issues in passages previously checked only for names or titles. A new chat with the same files and request offers to open the unfinished review. Matching term changes share one decision. Unverified gender changes and deletions need individual review. Resuming a paused review skips verified passages and can reuse the last tool exchange for an unfinished single-model assessment. Multi-step checks show a live checklist. Whole-book progress and pause controls stay with the book job when a new chat turn starts. Interrupted turns show the reason and work recorded. Copy drafts, sent messages, and replies, including in reopened chats. You can redirect proofreading, glossary edits and EPUB work mid-turn. Send “Before:” and “After:” on separate lines for a single, uniquely matched replacement you can approve. Edit built-in quick prompts or add your own across chats. Updates preserve saved edits and order, appending new templates at the end. Review decisions are saved per chat. Apply changes individually, by group, or all at once, and inspect the actual edits in History before undoing them. Model-provided thinking can be expanded in the chat. The assistant uses book-specific glossaries and can propose chapter, contents, stylesheet and metadata edits, conversions, merges, and repaired or compressed copies.
  Open the request log in a chat to inspect blocked review passages and failed checks. Export a diagnostic log without book text, messages or credentials. On Windows, a busy checkpoint retries automatically. If saving still fails, keep the app open and resume once the folder is writable.
- **Bring your own model** — major providers and OpenAI-compatible endpoints, with presets, multi-route concurrency, rate limits and automatic fallback.
- **Complete EPUB toolkit** — edit content, batch-replace, compress, merge, convert, repair and update metadata.

![Transoria EPUB tools](assets/readme/screenshots/en-epub-tools-v2.webp)

### Why Transoria

- **Local-first** — your books and API keys stay on your machine; text is sent only to the model service you configure.
- **Built for long-form** — chunked, concurrent and resumable; failed requests retry only what is missing.
- **Faithful by design** — output stays aligned with the source paragraph by paragraph, instead of flattening and re-stitching text.
- **One workflow** — glossary, translation, proofreading and ebook cleanup in a single app.

### Installation

Download the latest build from [Releases](https://github.com/oodadoudou/Transoria/releases/latest).

| Platform | Download | Steps |
| -------- | -------- | ----- |
| macOS    | `Transoria.dmg` | Drag Transoria into Applications and launch it. |
| Windows  | `Transoria.zip` | Unblock the ZIP in File Properties, extract it, and run `Transoria.exe`. |

On first launch, a short setup guide helps you add a model and its API key.

### Run from source

Requires Python 3.11+ and Node.js 18+.

```bash
git clone https://github.com/oodadoudou/Transoria.git
cd Transoria
uv sync --extra gui --extra dev          # Windows: python -m pip install -e ".[gui,dev]"
cd frontend && npm install && cd ..
uv run --no-sync python app.py           # Windows: python app.py
```

### Local tool API

Start the local service with `python -m transoria.bridge.http_server --no-static`. POST a JSON object with `paths` to `/api/assistant.create_workspace`, then use `assistant.list_tools` to discover tools and their parameters. POST `session_id`, `name`, and `arguments` to `/api/assistant.call_tool` to inspect books or draft changes. Review those changes in the same workspace or use `assistant.proposals`, `assistant.resolve`, and `assistant.undo` to review, accept, and undo them.

### Community

Questions and feedback: QQ group **1104197845**.
