# Software Architecture

## Purpose

MToolTranslator translates Japanese MTool JSON into Simplified Chinese.
The architecture separates user interaction, application lifecycle, translation
policy, and shared infrastructure so each localization step can evolve without
rewiring the whole program.

The canonical production layers are:

```text
ui -> app -> translation
      |          |
      +-> common <-+
```

Dependencies point inward. `translation` does not import `app` or `ui`, and
`common` does not import any upper layer.

## Directory Ownership

### `ui/`

Owns browser templates and static assets. It contains no translation policy,
checkpoint persistence, file parsing, or model transport.

### `app/`

Owns HTTP routes, desktop startup, request schemas, file upload/export, task
lifecycle, and the human proofreading interface.

- `app/main.py`: application composition root.
- `app/entrypoint.py`: CLI/desktop launch selection.
- `app/desktop.py`: desktop window lifecycle.
- `app/routes/`: HTTP adapters only.
- `app/services/`: application use cases and task coordination.
- `app/schemas/`: request contracts.

Routes validate HTTP concerns and delegate to services. They must not implement
translation, terminology, or checkpoint policy.

Startup reads configured API models without waiting for local network discovery.
The model catalog transport uses a bounded, host-scoped cache with concurrent
request coalescing; local discovery runs separately from configuration reads.
Settings persistence serializes writes, while `ui/static/js/settings-autosave.js`
owns edit revisions, debounce, retries and flush barriers. Secret changes require
an explicit action and never enter ordinary autosave payloads.

Actions and window closing do not ask for a second confirmation. Editor recovery
copies belong to `app/services/workspace_drafts.py`, separately from translations
and confirmed terminology. The native bridge stores atomic snapshots as edits
arrive; browser storage supports browser recovery. Restoring a draft never applies
it, and draft writes verify the authoritative original before changing output.
Native closing only requests shutdown and never evaluates frontend JavaScript.

`translation/models/protocols.py` ranks transport protocols using provider and
endpoint hints, advertised catalog capability and connection-scoped successes.
It contains no translation policy and does not issue requests. The API client
owns HTTP requests and learns protocol capability only from actual user-triggered
calls. Authentication, quota, safety and service errors are distinct from protocol
incompatibility and cannot trigger an alternate protocol.

### `translation/`

Owns the complete localization domain and is the only canonical translation
implementation.

- `translation/translate.py`: public translation entrypoint and workflow
  composition.
- `translation/context.py`: workflow request, result, and context contracts.
- `translation/runtime.py`: controllable workflow adapter for app tasks.
- `translation/settings.py`: translation defaults and `.env` loading.
- `translation/workflow/`: ordered process stages and orchestration.
- `translation/analysis/`: deterministic source-file analysis.
- `translation/classification/`: preservation and model-bound classification.
- `translation/terminology/`: glossary state, candidate policy, persistence,
  aliases, dictionary providers, and confirmed-term backfill.
- `translation/protection/`: placeholders and protected-token restoration.
- `translation/batching/`: payloads, protocol choice, routing, scheduling,
  candidate windows, result application, and batch finishing.
- `translation/models/`: provider-neutral routing plus provider transports.
- `translation/quality/`: validation, issue generation, status selection,
  constraints, refusal checks, and quality retries.
- `translation/pollution/`: glossary and output pollution detection.
- `translation/checkpoint/`: resumable state and progress persistence.
- `translation/output/`: JSON serialization, output paths, and background writer.
- `translation/review/`: post-translation proofreading handoff summaries.
- `translation/diagnostics/`: explicit adapters for benchmarks and profilers.

### `common/`

Owns infrastructure that is independent of translation policy and application
transport, such as runtime paths and general file helpers.

## Translation Entrypoint

All normal translation runs enter through:

```python
from translation.translate import TranslationRequest, translate

result = translate(TranslationRequest(file_path="game.json"))
```

`translation.translate` only composes and runs modules. Translation rules,
provider calls, JSON loops, persistence, and UI behavior do not belong there.

Application tasks use `TranslationRuntime`. It creates a controllable pipeline
for pause/resume/cancel, injects that pipeline as a workflow resource, and then
runs the same canonical workflow. There is no separate desktop translation
path.

## Workflow

The default workflow is explicit and ordered:

```text
MToolAnalysisStage
  -> PipelineBuildStage
  -> TranslationStage
  -> ReviewPreparationStage
```

### 1. Analysis

`translation/workflow/analysis.py` classifies the MTool file before execution
and resolves the dynamic glossary path. Analysis output is stored in
`TranslationWorkflowContext.analysis`.

### 2. Runtime Construction

`translation/workflow/execution.py` creates the canonical pipeline resource.
If `TranslationRuntime` already supplied a controllable pipeline, the stage
reuses it. Runtime objects are stored in `TranslationWorkflowContext.resources`.

### 3. Translation

`TranslationStage` invokes the pipeline facade. The facade preserves a stable
extension surface while delegating work to focused modules:

- `file_entry.py`: file validation, early pause/cancel checks, and run-scoped
  usage and connection ownership.
- `json_flow.py`: top-level JSON orchestration and resume handling.
- `json_batch.py`: sequential batch workflow.
- `json_parallel.py`: dispatch to the event-driven or phased API workflow.
- `parallel_event.py` and `parallel_phased.py`: explicit workflow state and
  scheduling stages for the two execution modes.
- `parallel_decisions.py`: shared primary-result acceptance and repair policy.
- `parallel_support.py` and `parallel_repair.py`: batch preparation and repair
  job construction.
- `parallel_progress.py`: shared result application, checkpoint flushing, and
  finalization that always stops the writer.
- `batch_adapter.py`: batching compatibility adapters.
- `cell.py`: one-entry translation and validation flow.
- `cell_services.py`: cell dependency assembly using an explicit typed
  `CellDependencies` object.
- `translation_adapter.py`: prompt, fallback, protection, and pollution wiring.
- `runtime_adapter.py`: control, progress, writer, usage, and checkpoint effects.

Model transports remain under `translation/models/`. Workflow and quality code
must remain provider-neutral.

Fallback prompts, chunking, and quality retry budgets belong to
`translation/quality/retry.py`; old model-module exports are compatibility
facades. The retry policy version participates in checkpoint fingerprints.
`translation/models/transport.py` owns connection reuse: each worker thread
has its own provider session, and the run closes all sessions on exit.

Each pipeline and AI review task owns a `UsageTracker`. Context propagation
binds batch workers and verifier workers to that task, so concurrent reviews
and later runs cannot change completed task statistics.

`app/services/task_coordinator.py` serializes translation admission and reserves
files for AI review and cleanup. Cleanup retains its reservation until worker
and writer termination and file deletion have finished. A worker that cannot
stop promptly produces a conflict response; its output remains intact.

The output writer waits for changes or a flush deadline without busy polling.
One flush lock serializes snapshot capture and writing, preventing an older
snapshot from overwriting a newer one. Shutdown joins the writer and surfaces
write failures to the task lifecycle.

### 4. Proofreading Handoff

`translation/workflow/review.py` builds a `ReviewSummary` after translation.
It reports translated, preserved, needs-review, review-required, pending, and
issue-bearing entries. The summary is attached to `TranslationResult` and is
exposed by application task progress.

This stage prepares a human proofreading queue; it never claims that human
review has occurred. The review UI reads translations and checkpoint issues,
supports filtering and edits, and writes approved changes through application
services.

## Terminology Management

`Glossary` is the stateful terminology aggregate. Its responsibilities are
limited to confirmed terms, candidates, conflicts, promotion, matching, and
workflow state transitions.

Focused terminology modules own the details:

- `candidate_policy.py`: extraction, name detection, type classification,
  scoring, evidence thresholds, target validation, and alias generation.
- `store.py`: versioned JSON read/write and legacy payload parsing.
- `aliases.py`: applying approved aliases to translated output.
- `backfill.py`: revalidating outputs affected by confirmed-term changes.
- `dictionary.py`: optional offline dictionary evidence.

Candidate states are `candidate`, `confirmed`, `official`, `needs_review`, and
`rejected`. Only confirmed and official terms may be enforced. Common nouns and
unsupported contextual phrases must not be auto-confirmed.

## Quality Contract

Each eligible entry ends in one of four canonical statuses:

- `translated`
- `preserved`
- `translated_needs_review`
- `review_required`

Quality validation occurs before a model output is accepted. Checkpoints retain
issues and review reasons, so proofreading is driven by explicit state rather
than by comparing source and target values.

The final MTool output preserves source keys, order, and JSON shape. Only values
may change. Protected tokens, identifiers, numbers, and required line breaks
are validated before acceptance.

## Project versions and recovery

The source key and original ordering remain authoritative for identity.
Within a project, the durable checkpoint owns finished values and manual
edits. The output JSON is a materialized copy. A row marked
`pending_retranslation` may carry the last usable value while awaiting
work. Exclude these rows from completion and review counts. During a live
run, recheck manual ownership when applying a response and flushing its
journal. Validate the output against durable values before export.

The preview and worker use the same row plan in
`translation/workflow/resume.py`. The saved profile restores its scheduling
separately from the semantic model configuration. A service interruption
preserves settled requests and leaves unsent work pending. The request
budget in `translation/usage/budget.py` reserves capacity for concurrent
inference and settles receipts per request.

`app/services/versions.py` protects the old version before whole-project
retranslation. Content conflicts require an explicit choice and preserve
the other version. `app/services/incremental.py` creates a new project
from a new upload, matching exact raw keys to an explicitly selected
predecessor. Candidate suggestions never authorize reuse. Keep changed
row references separate from automatic output. Project histories share
a family ID while their files, checkpoints and recycle-bin operations
remain independent.

## Configuration

`translation/settings.py` owns mutable defaults and `.env` loading.
`translation/config.py` exposes focused accessors used by domain modules.
Provider credentials remain local and must not be committed.

Packaged builds look for `.env` beside the executable before checking the
working directory and project root.

## Compatibility Surface

The following paths exist only for older tests and callers:

- root `main.py`, `desktop.py`, and `config.py`
- `translator/`
- `parser/`
- `app/legacy_main.py`
- `translation/workflow/legacy_pipeline.py`

Compatibility modules alias or re-export canonical objects. They must not own
business logic, be imported by canonical layers, or be listed as production
implementations in the build configuration.

New code uses `app`, `translation`, and `common` imports exclusively.

## Build Contract

`build.spec` packages UI assets and canonical `app`/`translation` modules.
It does not package `translator`, `parser`, or root `config.py` as production
implementations. PyInstaller hidden imports are reserved for genuinely dynamic
canonical imports.

## Engineering Gates

`tests/test_translation_quality_architecture.py` enforces:

- canonical layers do not import `translator`, `parser`, or root `config`;
- workflow stages run in the required order;
- app runtime executes the canonical workflow;
- legacy modules remain thin compatibility facades;
- translation policy lives in focused domain modules;
- terminology delegates candidate policy and storage;
- checkpoint, input/output, model, and runtime adapters share canonical state;
- build configuration references canonical packages.

Every policy or workflow change needs focused regression coverage. Before a
refactor is considered complete, run:

```powershell
tools\run_tests.ps1 -q
```

Each test run gets an isolated working directory under `test_work/pytest/`,
including glossary, checkpoints, cache, and temporary files. Default dotenv
loading and external network access are disabled for tests.
Windows packaging must
run through `tools/build.ps1`, which keeps all intermediates and distributions
under `build/`.

## Extension Rules

To add a localization process step:

1. Add a focused module under `translation/workflow/`.
2. Give the stage an explicit context input/output contract.
3. Register it in `translation.translate.build_workflow()`.
4. Add ordering and behavior tests.
5. Keep transport, UI, and persistence details behind their owning modules.

To add a provider, implement transport under `translation/models/` and expose it
through the model router. Do not branch on providers in workflow, glossary,
classification, pollution, or quality modules.

To add UI behavior, update `ui/` and an `app/routes` or `app/services` adapter.
Do not call pipeline private methods from the UI or route layer.
