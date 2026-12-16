import time
from typing import Any

import requests

from translation.config import ollama_host, system_prompts, think_setting
import translation.usage as token_usage
from translation.models.transport import (
    ModelConfigurationError, OperationCancelled, check_cancelled, connection_scope, is_cancellable,
    request as transport_request,
)
from translation.models.catalog_cache import CatalogCache


_MODEL_CATALOG = CatalogCache()
MODEL_DISCOVERY_TIMEOUT = (0.5, 1.5)


def _host():
    return ollama_host().rstrip("/")


def model_catalog_snapshot():
    """Read the last discovery state without contacting Ollama."""
    return _MODEL_CATALOG.snapshot(_host())


def list_models(*, refresh=False):
    """Discover local models with bounded latency and shared short-lived caching."""
    host = _host()
    if refresh and is_cancellable():
        # An aborted foreground refresh must not poison the shared startup catalog.
        return _discover_models(host)
    return _MODEL_CATALOG.get(host, lambda: _discover_models(host), refresh=refresh)


def discover_models(host: str, timeout: int = 6) -> list[dict[str, Any]]:
    """Inspect a proposed Ollama server without switching hosts or updating the runtime cache."""
    return _fetch_models(host, timeout=(min(3, timeout), timeout))


def _discover_models(host=None):
    return _fetch_models(host or _host(), timeout=MODEL_DISCOVERY_TIMEOUT)


def _fetch_models(host: str, *, timeout: tuple[float, float]) -> list[dict[str, Any]]:
    url = f"{host.strip().rstrip('/')}/api/tags"
    try:
        resp = transport_request("ollama", "get", url, timeout=timeout, allow_redirects=False)
        if 300 <= getattr(resp, "status_code", 200) < 400:
            raise RuntimeError("Ollama 服务返回重定向，请填写最终地址")
        resp.raise_for_status()
        data = resp.json()
        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, list):
            raise ValueError("没有收到 Ollama 模型列表，请检查服务地址")
        filtered = []
        seen = set()
        for item in models:
            if not isinstance(item, dict):
                continue
            name = item.get("name") or item.get("model")
            name = name.strip() if isinstance(name, str) else ""
            if not name or name in seen or "embed" in name.lower():
                continue
            seen.add(name)
            filtered.append({**item, "name": name})
        return filtered
    except requests.exceptions.ConnectionError as e:
        raise ConnectionError(f"无法连接到 Ollama 服务 ({host}): {e}")
    except requests.exceptions.Timeout:
        raise TimeoutError(f"获取模型列表超时 ({host})")
    except Exception as e:
        raise RuntimeError(f"获取模型列表失败: {e}")


def _build_prompt(text, terminology=None):
    if not text or not text.strip():
        return ""

    prompt = text
    if terminology:
        term_lines = []
        if isinstance(terminology, dict):
            for src, tgt in terminology.items():
                term_lines.append(f"{src} -> {tgt}")
        elif isinstance(terminology, list):
            for item in terminology:
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    term_lines.append(f"{item[0]} -> {item[1]}")
                elif isinstance(item, str):
                    term_lines.append(item)
        elif isinstance(terminology, str):
            term_lines.append(terminology)
        if term_lines:
            term_block = "\n".join(term_lines)
            prompt = f"术语表:\n{term_block}\n\n请翻译以下文本:\n{text}"
    return prompt


def translate_once(model, text, system_prompt="", terminology=None, timeout=60, options=None, think=None, response_format=None):
    """发送一次翻译请求到 Ollama，不切换模型，不做策略重试。"""
    prompt = _build_prompt(text, terminology)
    if not prompt:
        return ""

    host = _host()
    url = f"{host}/api/generate"
    payload = {
        "model": model,
        "prompt": prompt,
        "system": system_prompt,
        "stream": False,
    }
    if think is None:
        think = think_setting()
    if think is not None:
        payload["think"] = think
    if response_format is not None:
        payload["format"] = response_format
    if options:
        # The JSON envelope is local to our batch encoder, not an Ollama option.
        payload["options"] = {k: v for k, v in options.items() if k != "compact_json_protocol"}

    try:
        with token_usage.inference("ollama", model, payload, check_cancelled) as receipt:
            resp = transport_request("ollama", "post", url, json=payload, timeout=(10, timeout), allow_redirects=False)
            resp.raise_for_status()
            data = resp.json()
            receipt({
                "prompt_tokens": data.get("prompt_eval_count"),
                "completion_tokens": data.get("eval_count"),
            })
        result = data.get("response", "").strip()
        if not result:
            raise ValueError("Ollama 返回空响应")
        return result
    except (token_usage.BudgetExceeded, OperationCancelled):
        raise
    except requests.exceptions.ConnectionError as e:
        raise ConnectionError(f"无法连接到 Ollama ({host}): {e}")
    except requests.exceptions.Timeout as e:
        raise TimeoutError(f"请求超时 (模型={model}): {e}")
    except requests.exceptions.HTTPError as e:
        status = getattr(e.response, "status_code", None)
        if status == 404:
            raise ModelConfigurationError(f"模型不存在: {model}") from e
        raise RuntimeError(f"HTTP 错误 (模型={model}): {e}") from e
    except Exception as e:
        raise RuntimeError(f"翻译失败 (模型={model}): {e}")


def translate(model, text, system_prompt="", terminology=None, timeout=60, options=None, think=None, response_format=None):
    """发送翻译请求到 Ollama，兼容保留同模型传输重试。"""
    if not text or not text.strip():
        return ""

    last_error = None

    for attempt in range(3):
        try:
            return translate_once(model, text, system_prompt=system_prompt, terminology=terminology, timeout=timeout, options=options, think=think, response_format=response_format)
        except (ModelConfigurationError, token_usage.BudgetExceeded, OperationCancelled):
            raise
        except requests.exceptions.ConnectionError as e:
            last_error = ConnectionError(f"无法连接到 Ollama ({_host()}): {e}")
        except requests.exceptions.Timeout as e:
            last_error = TimeoutError(
                f"请求超时 (模型={model}, 尝试={attempt + 1}/3): {e}"
            )
        except requests.exceptions.HTTPError as e:
            status = getattr(e.response, "status_code", None)
            if status == 404:
                last_error = RuntimeError(f"模型不存在: {model}")
                break
            last_error = RuntimeError(f"HTTP 错误 (模型={model}): {e}")
        except Exception as e:
            last_error = RuntimeError(f"翻译失败 (模型={model}): {e}")

        # Keep the legacy same-model transport retry for direct callers.
        if attempt < 2:
            time.sleep(2 ** attempt)

    raise last_error if last_error else RuntimeError("翻译失败，所有模型和重试均已耗尽")


def get_system_prompts():
    """返回预定义的提示模板字典"""
    return system_prompts()


__all__ = ["connection_scope", "discover_models", "get_system_prompts", "list_models", "translate", "translate_once"]
