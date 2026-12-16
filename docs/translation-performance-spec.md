# MTool translation performance and quality

## What to measure

Measure from a fresh working copy. Count the ordered source keys, initial
model candidates, actual model requests, retries, tokens, wall time,
unresolved failures and manual edits preserved. Record the provider,
model, prompt version and batch settings. Run a second pass on the same
checkpoint to verify reuse. Provider latency and token prices vary.

The earlier 61,977-entry benchmark targeted a run under 30 minutes, with
five minutes as a stretch goal. Keep that fixture for historical comparisons.
Validate a representative sample before projecting any full-file runtime.

## Default single-model API path

1. Preserve resources and commands. Resolve fixed labels, terminology and
   unambiguous duplicates locally. Keep original keys, order and layout.
2. Translate sentences split at a Japanese particle or inflection together.
   If a paragraph has a unique consecutive run of matching standalone keys,
   defer eligible plain lines. Only reuse a line after checking the whole
   output, individual text, layout and length. Queue the rest independently.
3. Start with up to four concurrent requests. Aim for 20 items and 1,600
   characters per batch, accounting for shared context and allowing a single
   longer item. The concurrency controller responds to provider feedback.
   Group small compatible requests without mixing model routes.
4. Use compact JSON with explicit item IDs. Recover unambiguous complete
   entries from truncated responses. Requeue missing IDs and coalesce
   repairable failures. Authentication, quota and transport failures have
   separate handling. Never assume a missing line maps to the next ID.
5. Recheck the serialized result. A linked issue on a generated paragraph
   is handled at the source line. A paragraph with its own issue stays in
   the queue. Preserve manual drafts and confirmations across retries and
   checkpoint recovery.

Custom, multi-model and local profiles can use different settings. The
preflight count includes candidate lines whose reuse still depends on model
output. Confirmed terms, checkpoints and repair requests affect actual usage.

## Version 1.0 model comparison

Use the quick mode for six independent probes. Standard mode sends the
same 40 synthetic game strings to each selected model, in two protected
batches of 20. API connections can run two batches concurrently. Ollama
processes them sequentially. Deep mode repeats this three times. Retry
missing or invalid rows once within the budget. A truncated reply with
19 valid IDs out of 20 should cost one more input row.

Report accepted strings per minute, first-pass acceptance, critical
failures, retries, truncations and tokens per 10,000 source characters.
The gate requires quality of at least 70, success of at least 95%,
acceptance of at least 90% and no unresolved critical failures. If every
candidate misses a gate, offer no automatic recommendation. Within the
efficiency pool, compare token consumption when usage is complete and
speeds are within 5% of the fastest candidate. Currency estimates use
the user-supplied prices. A model group can route to different upstream
models with different prices.

## Incremental translation checks

The 1.0 desktop validation used three local, previously translated MTool
exports. Each update started with blank values, one modified source and one
added source. Audit and compare offline, inherit, preview the remaining
run, then reload the exported working copy. Check the original files are
byte-identical. Independent runs with the same rules gave identical
ordered output.

| Original keys | Updated keys | Reused | Local | First-pass candidates |
| ---: | ---: | ---: | ---: | ---: |
| 16,443 | 16,444 | 16,432 | 1 | 11 |
| 20,227 | 20,228 | 20,176 | 3 | 49 |
| 25,157 | 25,158 | 22,830 | 2,265 | 63 |

Prior failures and unchanged Japanese may still require work. The last
column is a local preview. The original game text stayed offline. A
separate synthetic test with 30,000 keys and 27,000 completed rows
dispatched precisely 3,000 source rows to the mock model. The next
preview needed zero. Neither check predicts first-time translation cost.

## Offline comparison

The same 22 MTool exports were read locally with the original and updated
rules. Counts below exclude empty keys. Classification used no preloaded
glossary. The original files stayed unchanged.

| Stage | Entries |
| --- | ---: |
| All original keys, including blanks | 650,625 |
| Previous candidates after rules and composition | 470,813 |
| Updated candidates after rules and composition | 455,213 |
| Additional standalone lines initially deferred | 23,027 |
| Estimated first-pass entries after deferral | 432,186 |

Rules and composition removed 15,600 requests for individual text entries
(3.31% of the previous candidate count). With conditional line deferral,
38,627 fewer entries enter the first pass (8.20%). A failed alignment can
add lines back. These counts measure entries, while one network request
typically contains many entries. Most of the savings came from a few files.

A separate offline test imported a copy of an existing 25,157-entry
translation in 1.34 seconds. Of its 2,324 failures, 1,941 involved recognized
translated display-field names. Local repair took 2.25 seconds, leaving 383
failures. Undo restored all 1,941 entries in 1.35 seconds. Every key, value
and position matched the initial working copy. This field pattern is
game-specific.

## Model sample

A synthetic set contained 12 two-line passages and their 24 individual lines.
The final `group/light` sample used the single-model API profile with name
preflight and network retries disabled for measurement. A single request
carried 14 entries, and 22 lines were reused. The run took 11.38 seconds
and reported 3,705 tokens. All 36 results passed automated checks. The
unchanged second run used no additional requests. The model alias and
provider can change. This is a small sample. Assess style, omitted subjects,
timing, numbers and speaker relationships by reading the result in context.

## Repeatable checks

Use a temporary working copy and synthetic inputs. The following focused
tests use local stubs and cover partial responses, line reuse, manual edits,
offline import, scoped retries and undo.

```powershell
python -B -m pytest -q tests/test_throughput_improvements.py tests/test_game_text_quality.py tests/test_existing_retry.py
```

For a local dry run, use `tools/benchmark_manual_trans_file.py` with the
desired file and no inference sample. For a live comparison, keep the same
source entries, controlled provider, output limit and concurrency. Check
refusals, missing IDs, kana residue, control codes, variable order, numeric
signs, percentage and time units, glossary matches, and expansion of short
labels. Record total tokens and actual provider charges separately.
