from __future__ import annotations

import json

import pytest

from translation.analysis import apply_mtool_compositions, build_mtool_composition_plan
from translation.batching import prepare_model_candidate
from translation.classification import deterministic_translation, has_source_japanese
from translation.protection import (
    protect_runtime_tokens,
    protect_symbols,
    restore_protected_translation,
    restore_runtime_tokens,
    restore_symbols,
    validate_runtime_tokens,
)
from translation.protection.runtime import reconcile_line_break_placeholders
from translation.quality import (
    apply_fixed_translations,
    apply_source_conditioned_fixes,
    assess_model_output,
    has_japanese,
    status_for_output,
    translation_issues,
)
from translation.quality.retry import _chunk_source
from translation.terminology import Glossary


def _issues(source: str, target: str) -> set[str]:
    return {issue["type"] for issue in translation_issues(source, target)}


@pytest.mark.parametrize("control", [
    r"\C[1]", r"\\N[2]", r"\V[\V[3]]", r"\.", r"\!", r"\{", r"\}",
    "%1", "%s", "%1$d", "%02d", "%USER%", "{actor}", "{名前}",
    "[disableIf: !hasItem(4,1)]", "[showIf: v[12] < 7]", "[hideIf: v[2]", "[hideIf: v[2",
    r"<name:\V[7]>", "<face:{actor}>", "https://example.org/save?a=1",
])
def test_control_is_an_atomic_round_trip(control):
    source = "選択する" + control
    protected, tokens = protect_runtime_tokens(source)
    assert [token.value for token in tokens] == [control]
    assert protected == "選択する__KEEP_0__"
    assert validate_runtime_tokens(protected, tokens, protected) == []
    assert restore_runtime_tokens(protected, tokens) == source
    assert _issues(source, "选择" + control) == set()
    assert "runtime_token_preservation" in _issues(source, "选择")


def test_commands_and_urls_do_not_absorb_the_surrounding_translation():
    protected, tokens = protect_runtime_tokens("https://example.org/saveを開く[Shift]")
    assert protected == "__KEEP_0__を開く__KEEP_1__"
    assert [token.value for token in tokens] == ["https://example.org/save", "[Shift]"]
    for token in (r"\C[\V[7]]", "%1$d", "[showIf: v[2] >= 10]"):
        parts = _chunk_source("青い空。" + token + "赤い花。", 4)
        assert token in parts


def test_control_order_is_checked_after_edit_but_arguments_can_move():
    assert _issues(r"\V[1]は%2を得た", r"获得%2的是\V[1]") == set()
    assert _issues("{one}と{two}", "{two}与{one}") == set()
    for original, edited in (
        (r"\C[2]表示\C[0]", r"\C[0]显示\C[2]"),
        ("値は%dと%s", "数值为%s和%d"),
        ("{hero}から{hero}へ", "发送到{hero}"),
        ("{actor}を呼ぶ", "呼叫{hero}"),
    ):
        issues = translation_issues(original, edited)
        assert "runtime_token_preservation" in {item["type"] for item in issues}
        assert status_for_output(original, edited, issues) == "review_required"
    assert "empty_translation" in _issues(r"\C[2]表示\C[0]", r"\C[2]\C[0]")


def test_post_processing_excludes_identifiers_variables_keys_and_assets():
    controls = r"HP+10% MP-4 [Start] {Save} \SE[Load] <Menu:セーブ> data/Save.json"
    assert apply_fixed_translations(controls + " Save Game") == controls + " 保存游戏"
    assert apply_fixed_translations("セーブとロード") == "保存と读取"
    assert deterministic_translation("CG2/背景_01") == "CG2/背景_01"
    assert deterministic_translation("ファイル名 = audio/夜.ogg") == "ファイル名 = audio/夜.ogg"
    assert deterministic_translation("CG1/次へ進む") == ""
    assert deterministic_translation("装備を変える") == ""


def test_terms_only_apply_to_visible_text():
    glossary = Glossary.in_memory()
    glossary.add("アリス", "爱丽丝", "person")
    control = r"<actor:アリス>{アリス}\N[アリス]"
    assert glossary.find_hits(control) == []
    assert glossary.lookup(control) == control
    source = control + "アリスが来た"
    candidate = prepare_model_candidate(batch_i=0, idx=0, source=source, glossary=glossary)
    assert len(candidate["term_tokens"]) == 1
    assert len(candidate["term_hits"]) == 1
    restored, issues, missing = restore_protected_translation(
        glossary=glossary, original_text=source, prepared_text=candidate["prepared"],
        protected_text=candidate["protected"], translated=candidate["protected"].replace("が来た", "来了"),
        symbol_tokens=candidate["symbol_tokens"], term_tokens=candidate["term_tokens"],
        runtime_tokens=candidate["runtime_tokens"], term_hits=candidate["term_hits"],
    )
    assert restored == control + "爱丽丝来了"
    assert not issues and not missing
    assert not translation_issues(source, restored)
    glossary.add("第2章", "第二章", manual=True)
    assert glossary.lookup(r"\C[2]第2章\C[0]") == r"\C[2]第二章\C[0]"


def test_normalization_skips_game_controls():
    tag = "<name:いやイヤ2回目>"
    candidate = prepare_model_candidate(batch_i=0, idx=0, source=tag + "いやイヤ2回目")
    assert candidate["model_source"] == tag + "いや第2次"
    assert candidate["runtime_tokens"][0].value == tag
    assert apply_source_conditioned_fixes("<name:オーク>と木", "<name:オーク>和橡树") == "<name:オーク>和橡树"


def test_kana_checks_match_source_syntax_before_removing_small_tsu_or_indent():
    for source in ('　表示テキスト = "赤い花"', "<name:キット>赤い花", "{キット}赤い花"):
        target = source.replace("赤い花", "红花")
        assert not assess_model_output(target, original=source).is_hard_failure
        assert not translation_issues(source, target)
        assert "empty_translation" in _issues(source, target.replace("红花", ""))
    assert "line_break_preservation" in _issues("\\C[1]\n\\C[0]", r"\C[1]\C[0]")


def test_glossary_tokens_do_not_consume_literal_source_markers():
    glossary = Glossary.in_memory()
    glossary.add("アリス", "爱丽丝", "person")
    source = "__PERSON_0__アリス__TERM_1__アリス"
    protected, tokens = glossary.protect_terms(source)
    assert [token[0] for token in tokens] == ["__PERSON_2__", "__PERSON_3__"]
    assert glossary.restore_terms(protected, tokens) == source.replace("アリス", "爱丽丝")


def test_in_memory_glossary_can_finish_without_a_save_path(tmp_path):
    glossary = Glossary.in_memory()
    glossary.add("赤い花", "红花", manual=True)
    glossary.save()
    target = tmp_path / "explicit.json"
    glossary.export_json(str(target))
    assert json.loads(target.read_text(encoding="utf-8"))["terms"] == {"赤い花": "红花"}


def test_number_signs_and_percentages_keep_meaning_and_allow_width_changes():
    assert "numeric_preservation" not in _issues("最大HP＋１０％", "最大HP+10%")
    assert "numeric_preservation" not in _issues("費用1,200～2,500", "费用1200到2500")
    assert "numeric_preservation" not in _issues("時間10-20", "时间10至20")
    for target in ("HP-10%", "HP+10", "HP+20%", "HP+10%+10%"):
        assert "numeric_preservation" in _issues("HP＋１０％", target)
    assert "empty_translation" in _issues("消費は10", "10")
    assert "numeric_preservation" in _issues("成功率10%\n費用20", "成功率20\n费用10%")
    assert "numeric_preservation" not in _issues("3から5へ\n費用20", "变为5，原为3\n费用20")
    assert "runtime_token_preservation" in _issues("人数%1\n費用%2", "人数%2\n费用%1")


def test_halfwidth_kana_is_text_except_decoration_or_technical_keys():
    assert has_source_japanese("ﾃｽﾄ")
    assert deterministic_translation("ﾃｽﾄ") == ""
    assert deterministic_translation("ｱｲﾃﾑ") == "道具"
    assert deterministic_translation("ｾｰﾌﾞ") == "保存"
    assert deterministic_translation("SD_ｷｬﾗ") == "SD_ｷｬﾗ"
    assert not has_japanese("ーー･ｰﾞ")
    assert "untranslated_japanese" in _issues("これはﾃｽﾄ", "这是ﾃｽﾄ")
    assert "model_refusal" not in _issues("ﾃｽﾄ", "ﾃｽﾄ")
    assert assess_model_output("这是ﾃｽﾄ").is_hard_failure
    assert not translation_issues("これはﾃｽﾄ", "这是测试")


def test_recover_partial_line_breaks_only_with_matching_anchors():
    source = "一\r\n二\n三"
    protected, tokens = protect_runtime_tokens(source)
    repaired = reconcile_line_break_placeholders("甲\n乙__KEEP_1__丙", tokens, protected)
    assert restore_runtime_tokens(repaired, tokens) == "甲\r\n乙\n丙"
    ambiguous = "甲\n乙__KEEP_0__丙"
    assert reconcile_line_break_placeholders(ambiguous, tokens, protected) == ambiguous


def test_symbol_repair_keeps_internal_pairs_and_marks_ambiguous_drops():
    source = "「今日は『休み』です」"
    protected, tokens = protect_symbols(source)
    for result in ("今天__SYM_1__休息__SYM_2__", "「今天『休息』」"):
        assert restore_symbols(source, protected, result, tokens) == ("「今天『休息』」", [])
    text, warnings = restore_symbols(source, protected, "今天休息", tokens)
    assert text == "「今天休息」"
    assert [w["type"] for w in warnings] == ["symbol_preservation"]
    assert "marker_lost" in _issues(source, text)
    literal = "「__SYM_0__」"
    protected, tokens = protect_symbols(literal)
    assert restore_symbols(literal, protected, protected, tokens) == (literal, [])


def test_message_field_preserves_only_the_syntax():
    source = '表示テキスト = "赤い花。"'
    target = '表示テキスト = "红花。"'
    protected, tokens = protect_runtime_tokens(source)
    assert protected == "__KEEP_0__赤い花。__KEEP_1__"
    assert restore_runtime_tokens(protected.replace("赤い花", "红花"), tokens) == target
    assert not translation_issues(source, target)
    assert not assess_model_output(target, original=source).is_hard_failure
    assert "runtime_token_preservation" in _issues(source, '显示文本 = "红花。"')
    assert "untranslated_japanese" in _issues(source, source)
    assert "empty_translation" in _issues(source, '表示テキスト = ""')
    assert deterministic_translation('表示テキスト = ""') == '表示テキスト = ""'


def test_message_wrappers_skip_ambiguous_chains_and_do_not_supply_scene_context():
    keys = ["赤い花", '"赤い花', "赤い花'", '表示テキスト = "赤い花"', "テキスト = 青い空", "青い空", " 青い空 "]
    plan = build_mtool_composition_plan([(key, "") for key in keys])
    assert set(plan.entries) == {1, 2, 3}
    assert plan.repair_parent_for_child(0) is None
    assert plan.contexts_for_child(0) == []
    keys.extend(['"赤い花\n白い雲', "白い雲"])
    nested = build_mtool_composition_plan([(key, "") for key in keys])
    assert 1 not in nested.entries
    assert nested.repair_parent_for_child(1) == nested.entries[7]
    assert all(k not in nested.entries for entry in nested.entries.values() for k in entry.dependency_indexes)


def test_composed_parent_keeps_dependency_severity():
    items = [("赤い花", "赤い花"), ("白い雲", "白云"), ("赤い花\n白い雲", ""), ('"赤い花', "")]
    records = []
    apply_mtool_compositions(
        build_mtool_composition_plan(items),
        translated_items=items,
        checkpoint_entries={(0, 0): {"status": "review_required"}, (1, 0): {"status": "translated"}},
        file_path="sample.json", progress_records=records, processed_targets=2, total_targets=4,
        progress_callback=None,
        save_record=lambda _path, target, **record: target.append(record),
        mark_dirty=lambda: None, emit_progress=lambda *args, **kwargs: None, progress_status=lambda value: value,
    )
    assert {record["row"]: record["status"] for record in records} == {2: "review_required", 3: "review_required"}
    assert all(record["issues"][0]["dependency_rows"] == [0] for record in records)


def test_message_copies_translate_once_and_refresh_from_the_edited_body(tmp_path, monkeypatch):
    import config
    from translation import checkpoint
    from translation.workflow import pipeline

    monkeypatch.setattr(checkpoint, "CHECKPOINT_DIR", str(tmp_path / ".checkpoints"))
    monkeypatch.setitem(config.DEFAULT_CONFIG, "model_provider", "api")
    config.DEFAULT_CONFIG["batch_translation"].update({
        "api_parallel_enabled": True, "api_concurrency": 2, "api_max_retries": 0,
        "api_model_routing_enabled": False, "protocol": "json", "compact_json_protocol": True,
        "mtool_composition_enabled": True, "mtool_neighbor_context_enabled": False,
        "name_preflight_enabled": False,
    })
    path = tmp_path / "sample.json"
    keys = ['表示テキスト = "赤い花"', "赤い花", '"赤い花', "赤い花'", "テキスト = 　赤い花 "]
    path.write_text(json.dumps(dict.fromkeys(keys, "")), encoding="utf-8")
    calls = []

    def fake_translate(_model, text, *args, **kwargs):
        calls.append(json.loads(text))
        return '[[0,"红花"]]'

    monkeypatch.setattr(pipeline, "translate_once", fake_translate)

    def run():
        translator = pipeline.TranslationPipeline(
            model="api:test", glossary=Glossary(file_path=str(tmp_path / "terms.json")),
        )
        translator.translate_file(str(path))
        return json.loads((tmp_path / "sample.translated.json").read_text(encoding="utf-8"))

    assert run() == {key: key.replace("赤い花", "红花") for key in keys}
    assert calls == [[[0, "赤い花"]]]
    checkpoint.save_progress(
        str(path), 1, 0, keys[1], "红色的花", status="translated", issues=[],
        manual_review={"action": "accept", "source": keys[1], "translation": "红色的花"},
    )
    assert run() == {key: key.replace("赤い花", "红色的花") for key in keys}
    assert len(calls) == 1
def test_negative_reply_and_time_label_preserve_meaning():
    assert deterministic_translation("はい") == "是"
    assert deterministic_translation("いいえ") == "否"
    assert apply_source_conditioned_fixes("ううん、気にしないで。", "嗯，别在意。") == "不，别在意。"
    assert apply_source_conditioned_fixes("うん、気にしないで。", "嗯，别在意。") == "嗯，别在意。"
    assert apply_source_conditioned_fixes("ううん？", "嗯？") == "嗯？"
    assert apply_source_conditioned_fixes("残り時間：12分", "剩余时间：12分") == "剩余时间：12分钟"
    assert apply_source_conditioned_fixes("得点：12分", "得分：12分") == "得分：12分"
    assert "reply_polarity" in {v["type"] for v in translation_issues("いいえ。", "是的。")}
