"""A fresh process must load saved endpoint metadata before any model client."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("endpoints", ["{}", '{"vendor/model:free":["openai-response","anthropic","unsupported"]}'])
def test_full_application_cold_start_with_model_endpoint_metadata(tmp_path, endpoints):
    # Other suites import model modules during collection, which masks import
    # cycles that only affect the real entry point on a second launch.
    source = Path(__file__).resolve().parents[1]
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("THIRD_PARTY_API_", "OPENCODE_GO", "OLLAMA_"))
    }
    env.update(
        LOCAL_GAME_TRANSLATOR_TEST_MODE="1",
        THIRD_PARTY_API_MODEL_ENDPOINTS=endpoints,
        PYTHONPATH=str(source),
        PYTHONIOENCODING="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", (
            "import app.main\n"
            "from translation.config import third_party_api_config\n"
            "print(third_party_api_config()['model_endpoints'])\n"
        )],
        cwd=tmp_path, env=env, text=True, encoding="utf-8", capture_output=True, timeout=45,
    )
    assert result.returncode == 0, result.stderr
    expected = {} if endpoints == "{}" else {"vendor/model:free": ["responses", "messages"]}
    assert result.stdout.strip().splitlines()[-1] == str(expected)
