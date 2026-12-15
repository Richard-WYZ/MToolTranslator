"""One-pass repair for a user-selected subset of review rows."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from time import monotonic
from typing import Any, Callable, Iterable

from translation.batching import BatchTranslationError, reindex_candidates, translate_batch
from translation.classification import deterministic_translation
from translation.protection.layout import restore_message_field

LOCAL_REPAIR_MODEL = "deterministic:repair"


def local_repair(item: dict[str, Any]) -> str | None:
    """Return a high-confidence candidate. The normal validation still follows."""
    source, current = item["source"], item["current"]
    candidate = restore_message_field(source, current)
    if not candidate and (not current.strip() or current == source):
        candidate = deterministic_translation(source, glossary=item["glossary"])
    if not candidate or candidate in (source, current):
        return None
    if item["glossary"].missing_hits(source, candidate, item.get("term_hits", [])):
        return None
    return candidate


def _request(batch: list[dict], model: str, translator: Callable) -> tuple[dict[int, str], str]:
    try:
        outputs = translate_batch(
            model, batch, translator,
            options={"temperature": 0, "num_predict": 3072, "compact_json_protocol": True},
        )
        return outputs, "模型没有返回这条译文，可换一个模型重试"
    except BatchTranslationError as exc:
        return exc.partial_results, "模型返回的格式不完整，试试单条重译"
    except Exception as exc:
        # Never copy provider responses or credentials to persistent review data.
        if getattr(exc, "content_rejected", False):
            return {}, "服务商拒绝了本批内容，可选择其他模型"
        code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
        if getattr(exc, "quota_exhausted", False):
            hint = "模型额度已用完，已停止后续请求"
        elif code == 429:
            hint = "服务商正在限流，请稍后继续"
        elif code in {400, 401, 402, 403, 404}:
            hint = "请检查服务地址、密钥、余额与模型"
        else:
            hint = "请检查连接或稍后继续"
        status = f"（HTTP {code}）" if code else ""
        raise RuntimeError(f"模型请求失败{status}，{hint}") from exc


def _retry_batch(
    batch: list[dict], model: str, translator: Callable, check_cancelled: Callable,
    restore: Callable, validate: Callable,
) -> dict[int, dict]:
    check_cancelled()
    candidates = reindex_candidates(batch)
    for item in candidates:
        item["quality_retry"] = {"issues": item["issue_types"], "previous": ""}
    outputs, failure = _request(candidates, model, translator)
    results = {}
    for item in candidates:
        text = outputs.get(item["i"], "")
        message = failure
        restored, issues = "", []
        if text.strip():
            restored, issues = restore(item, text)
            issues = validate(item["source"], restored, issues, short_label=item["short_label"])
            message = "新译文与原结果相同" if restored == item["current"] else "新译文未通过检查，已保留原结果"
        good = bool(restored.strip()) and restored not in (item["current"], item["source"]) and not issues
        results[item["row"]] = {
            "decision": "revise" if good else "unable", "translation": restored if good else "",
            "issues": issues, "review_model": model, "error": "" if good else message,
        }
    return results


def retry_candidates(
    items: list[dict], *, model: str, translator: Callable, check_cancelled: Callable,
    restore: Callable, validate: Callable, make_batches: Callable[..., Iterable[list[dict]]],
    progress: Callable, save: Callable, previous: dict[int, dict],
) -> dict[int, dict]:
    """Keep completed batches across cancellation and avoid provider-wide retry storms."""
    rows = {item["row"] for item in items}
    results = {row: result for row, result in previous.items() if row in rows}
    remaining = []
    for item in items:
        check_cancelled()
        if item["row"] in results:
            continue
        candidate = local_repair(item)
        if candidate and not validate(item["source"], candidate, [], short_label=item["short_label"]):
            results[item["row"]] = {
                "decision": "revise", "translation": candidate, "issues": [],
                "review_model": LOCAL_REPAIR_MODEL,
            }
        elif model == LOCAL_REPAIR_MODEL:
            results[item["row"]] = {
                "decision": "unable", "translation": "", "issues": [],
                "review_model": LOCAL_REPAIR_MODEL, "error": "本机规则无法确定译文，请手动修改或选择模型重试",
            }
        else:
            remaining.append(item)
    progress(len(results))
    if not remaining:
        save(results, True)
        return results
    batches = iter(make_batches(remaining, max_items=16, max_chars=2400))
    workers = 1 if model.startswith("ollama:") else 4
    last_save = float("-inf")
    saved_count = len(results)
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="translation-retry") as pool:
        pending = set()
        try:
            while True:
                check_cancelled()
                while len(pending) < workers and (batch := next(batches, None)):
                    pending.add(pool.submit(
                        copy_context().run, _retry_batch, batch, model, translator,
                        check_cancelled, restore, validate,
                    ))
                if not pending:
                    break
                done = next(as_completed(pending))
                pending.remove(done)
                results.update(done.result())
                progress(len(results))
                if monotonic() - last_save >= 5 and len(results) < len(items):
                    save(results, False)
                    saved_count = len(results)
                    last_save = monotonic()
        except Exception:
            # Only requests already in flight can finish after a stop. Keep their
            # verified responses too, so continuing will not charge for them twice.
            if len(results) != saved_count:
                save(results, False)
                saved_count = len(results)
            for future in pending:
                if not future.cancel() and future.exception() is None:
                    results.update(future.result())
            if len(results) != saved_count:
                save(results, False)
            raise
    save(results, True)
    return results
