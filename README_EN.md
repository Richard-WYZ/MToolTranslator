# MToolTranslator

English | [简体中文](README.md)

[![CI](https://github.com/Richard-WYZ/MToolTranslator/actions/workflows/ci.yml/badge.svg)](https://github.com/Richard-WYZ/MToolTranslator/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

MToolTranslator is an experimental Japanese game-localization tool built around
the [MTool](https://mtool.app/) workflow. In a flat `ManualTransFile.json`,
the keys are the original Japanese text. The values can be blank, copies of
the keys, or existing translations. Translate a new file into Simplified
Chinese or inspect and repair an existing translation.

> [!WARNING]
> The current version supports **Japanese to Simplified Chinese only**. It is
> experimental and does not guarantee translation quality, speed, model
> availability, or compatibility with every MTool file. Back up the game and
> original translation files before use.

[Download for Windows x64](https://github.com/Richard-WYZ/MToolTranslator/releases/latest) · [Usage](#usage) · [Model setup and upgrades](docs/model-connections.md#quick-setup)

![Translation workspace with a drop area for MTool JSON, a model selector and optional usage limits](docs/screenshots/translation.png)

<details>
<summary>See screenshots of translation review, game updates and project history</summary>

These screenshots use a fictional project called *Summer Letters*. The interface is in Simplified Chinese.

**Review translations** — Select a line, compare the Japanese and Chinese text side by side and check matching glossary terms.

![Bilingual editor with status filters, search and matching glossary terms](docs/screenshots/review.png)

**Translate a game update** — Compare the new file with a previous version, reuse existing translations and optionally translate the remaining lines.

![Version comparison showing reusable translations, new lines and likely changes](docs/screenshots/incremental.png)

**Return to an earlier version** — Expand a project to open an older translation or jump to the lines that failed.

![Project history grouped by game with progress and outstanding reviews for each version](docs/screenshots/history.png)

</details>

## Relationship with MTool

This is not an official MTool project and is not affiliated with, endorsed by,
or authorized by the MTool author or team.

MTool provides several translation engines, and some advanced engines or
features require a higher supporter level. Supporting the MTool author can
raise that level and unlock more translation options, which may provide better
quality or faster results than this project. Please support the original author
if you can.

If the original MTool author does not want this project to be published, I
will make this repository private.

Only translate content that you own or are authorized to process, and follow
the licenses and laws applicable to the game, model, API provider, and your
location.

## AI vibe-coding disclosure

All code, UI, tests, and documentation in this project were generated through
AI coding agents in a vibe-coding workflow. The repository maintainer supplied
the goals, authorized tests, selected approaches, and accepted results. The
project has not received a complete professional code review, security audit,
or production-grade validation. Read and verify the code before relying on it.

Before contributing, read the [contribution guide](CONTRIBUTING.md). Routine
development takes place on `dev`; `master` is reserved for stable releases.

## Usage

For the current source version on Windows, install the dependencies and
double-click [启动翻译.cmd](启动翻译.cmd). Use `--check` to verify that a
compatible Python environment is available before launching the desktop UI.

### Portable Windows build

1. Download the Windows x64 ZIP from [Releases](https://github.com/Richard-WYZ/MToolTranslator/releases).
2. Extract it to a writable directory and open `MToolTranslator.exe`.
3. Drop `ManualTransFile.json` on the translation page. If it contains
   translations, **检查已有译文** checks a copy locally without a model.
   **重新翻译全文** starts over from the Japanese keys.
4. For a new translation, use Quick setup in Settings, choose a model and start.
5. Review the text and export a copy for MTool. Desktop mode also offers an
   explicit option to back up and overwrite the original.

To upgrade, close the app and replace the EXE in place to keep your configuration and project history.

### Quick setup

Choose a local service, browser authorization, or manual API setup.
Enter a model ID to skip discovery. See [Model connections and upgrades](docs/model-connections.md#quick-setup).

### Review and export

- Imported and inherited projects without a translation model process glossary
  edits locally. Standalone aliases can be updated immediately. Sentences
  remain available for manual review and existing manual edits are preserved.
- Open the red failure count in the navigation bar or project history. Search
  the source, translation, or reason, including full-width and half-width
  variants. Use the row number to jump directly to an entry.
- Edits autosave as drafts. Press `Ctrl+Enter` to confirm and advance,
  `Alt+Left/Right` to navigate, and `Ctrl+F` to search.
- Retry a row, a selection, or the failures in the current search. **仅本机修复**
  applies conservative local fixes. With a model selected, only remaining
  items go to the model. Drafts, manual confirmations and explicitly preserved
  entries stay intact. Resume a stopped retry or undo applied changes.
  Undo skips later manual edits.
- Optional AI review can use a second verifier and several rounds. Choose
  quick retry for a single pass through unresolved translations.
- Both resume buttons use the saved model and preserve usable rows. Change
  models to fill gaps, or choose a full machine retranslation. A previous
  version remains in history and manual edits keep priority.
- Selections spanning search results show how many are outside the current
  view. Undoing batch confirmation skips subsequent edits. Draft conflicts
  can be set aside while you review other rows.
- AI review shows where the data goes, including contextual rows, and
  asks before expanding the project's delivery scope. The optional spot
  check samples up to 12 completed translations. Suggestions can be
  copied into drafts for manual review.

### Game updates and usage limits

Import the new MTool JSON and choose a matching project. Compare the counts,
then inherit locally or inherit and translate outstanding rows. Reordering
keys is safe. Only identical sources with usable translations qualify for
automatic reuse. Changed text may have an earlier translation as a reference.
Disagreements with translations provided by the new file remain drafts.
Confirmed terms are carried over. Each version stays separately accessible.

Set optional request, token and spending limits in **用量上限**. Each new
translation, retry, AI review and benchmark has a separate allowance. The
request cap is enforced at dispatch. Estimated token usage includes
reservations for concurrent requests. Prices are per million input and
output tokens and apply uniformly across models. Check the provider's bill
for actual charges.

### Recovery

Exit the desktop app before replacing its executable. Keep the portable
configuration, model records, `.checkpoints` and `tmp_uploads` in place.
If the output and checkpoint disagree, use the comparison in project
history before exporting. Select the checkpoint or keep file differences
as drafts. The other version is retained separately. Verified redundant
temporary copies can be removed independently of any project.

Filter project history by **需要恢复**. Browse saved output, resume translation
or continue an interrupted retry. Unfinished requests can be billed again.
Restore missing output from a complete checkpoint, or reselect the original
JSON when its saved fingerprint matches. An intact translation can be
downloaded even when its checkpoint is damaged. The editor lets you compare
recovered drafts with the latest on-disk translation.

Removal moves the project to **最近删除**. Restore it later or explicitly
confirm permanent deletion of the managed working files. If deletion was
interrupted, only surviving files can be restored.

### Run from source

Windows and Python 3.10+ are required. CI currently uses Python 3.12.

```powershell
python -m pip install -r requirements.txt
python main.py
```

Open `http://127.0.0.1:8000`, or launch desktop mode:

```powershell
python main.py --desktop
```

Tests and packaging:

```powershell
python -m pip install -r requirements-dev.txt
tools\run_tests.ps1 -q
tools\build.ps1
```

Development builds are written to isolated
`build/dist/MToolTranslator-dev-<timestamp>-windows-x64/` directories. A release
build must run from a clean `master` matching `origin/master`:

```powershell
tools\build.ps1 -Version (Get-Content -Raw VERSION).Trim()
```

Release output is written to
`build/dist/MToolTranslator-v<VERSION>-windows-x64/` and initially contains only
`MToolTranslator.exe`. Existing output directories and their runtime files are
never overwritten or cleaned automatically.

## How it works

```text
MTool exports ManualTransFile.json
               |
               v
  classify and preserve code/resources
               |
               v
 protect control codes, variables, tags, terms
               |
               v
 batch by text category and request budget
               |
               v
 validate structure, detect pollution, retry
               |
               v
 checkpoints/review + MTool-compatible JSON
```

Output keeps the source keys and order. The single-model API profile can
reuse lines from an unambiguous, jointly translated paragraph. Lines that
fail individual checks return to the normal translation queue.

## Architecture

```text
ui/           browser UI, progress, settings, and review
app/          FastAPI routes, desktop lifecycle, application services
translation/  classification, glossary, protection, batching, models, quality
common/       paths and provider-neutral infrastructure
tests/        required unit tests and generic CSV fixtures
tools/        testing, packaging, auditing, and profiling tools
```

The dependency direction is `ui -> app -> translation`; `common` provides
shared infrastructure. Model clients handle transport only, while
classification, terminology, and quality policy stay provider-neutral. See
[Software Architecture](docs/software-architecture.md) for details.

## Models and configuration

For a quick start, choose a lightweight model under **联网 · 单模型**.
This profile initially allows up to four concurrent requests and targets
20 items and 1,600 characters per batch. Concurrency adapts to responses.
Checkpoint reuse, validated line reuse and retries affect actual usage.

Use Settings to add or switch provider profiles. Each profile keeps its own
endpoint, API key, model list, and default model. The app saves settings
automatically and asks you to confirm when replacing or clearing a key.

Connection settings and credentials are stored in `.env`. For the portable
build, keep this file next to `MToolTranslator.exe`. When running from source,
keep it in the project root. You can reuse an existing `.env` or start from
`.env.example`. Keep your configured `.env` private.

## References and acknowledgements

- [MTool](https://mtool.app/) provides the game-text export, import, and runtime loading workflow.
- [GalTransl](https://github.com/GalTransl/GalTransl) informed the batch translation and terminology workflows.

Their licenses and terms apply independently.
