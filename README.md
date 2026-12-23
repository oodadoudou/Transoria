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

> [!IMPORTANT]
> All rights reserved. The source code is published for viewing only. Modification, integration, redistribution, resale and derivative works in any form are prohibited without the author's written permission. Third-party components remain under their own licenses.

---

### Features

- **Structure-preserving translation** — EPUB or TXT in, the same book out: chapters, styles and layout intact, with resumable runs.
- **Consistent terminology** — extract, review and enforce a glossary so every name reads the same from the first page to the last.
- **Built-in proofreading** — check passages against the source for untranslated text, stray foreign words, omissions and inconsistent names. Retranslate in one click or adjust a candidate in the editor when its EPUB formatting needs review.
- **Agent Assistant (beta)** checks names, titles and pronouns by chapter or across the whole book. It follows the scene across chapter breaks using the original when available or the translation alone. For uncertain references, it can search the book for introductions and counterexamples and revisit just the passage in question.<br>
  Spot checks analyze independent leads in parallel and follow up on specific passages and recurring errors in context. Recoverable requests are retried automatically. The summary highlights outstanding ranges. Open request history for individual attempts. A disputed name that affects later passages pauses the review until you answer. Local doubts remain available for review. You can discuss, accept or undo edits.
  Set the global prompt at the top of the options panel. Search by original name, translation or alias. Select a character or group to explore connections and evidence. Confirm all relationships or just the ones you select during review. The table has no fixed row limit. Select the live status above the message box to see requests and evidence for follow-up checks.
- **Bring your own model** — major providers and OpenAI-compatible endpoints, with presets, multi-route concurrency, rate limits and automatic fallback.
- **Complete EPUB toolkit** — edit content, batch-replace, compress, merge, convert, repair and update metadata.

![Transoria Agent Assistant reviewing a missing detail](assets/readme/screenshots/en-agent-v2.webp)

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
