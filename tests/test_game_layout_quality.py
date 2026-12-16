from __future__ import annotations

import pytest

from translation.classification import deterministic_translation
from translation.quality import (
    apply_fixed_translations,
    apply_source_conditioned_fixes,
    assess_model_output,
    status_for_output,
    translation_issues,
)
from translation.terminology import Glossary


def issues(source: str, target: str) -> set[str]:
    return {item["type"] for item in translation_issues(source, target)}


@pytest.mark.parametrize(("source", "target"), [
    ("オークの苗を植えた", "种下了橡树苗"),
    ("オークションで買った", "在拍卖会上买了橡树"),
    ("オークの戦士がオーク材を割る", "兽人战士劈开了橡树木料"),
])
def test_tree_compounds_need_context(source, target):
    assert apply_source_conditioned_fixes(source, target) == target
    assert "兽人" not in apply_fixed_translations(source)


@pytest.mark.parametrize("raw", ["种下了兽人的树苗。", "种下了兽人苗。", "种下了兽人的幼苗。"])
def test_sapling_with_planting_context_is_not_a_character(raw):
    source = "オークの苗を植えた。"
    assert apply_source_conditioned_fixes(source, raw) == "种下了橡树苗。"
    assert apply_source_conditioned_fixes("オークが苗を植えた。", raw) == raw
    assert apply_source_conditioned_fixes("オークの苗を売った。", raw) == raw
    assert apply_source_conditioned_fixes(source, raw, term_hits=[{"source": "オーク", "target": "兽人"}]) == raw
    assert "ambiguous_plant_term" in {issue["type"] for issue in translation_issues(source, raw)}


def test_confirmed_terms_take_precedence_over_generic_corrections():
    glossary = Glossary.in_memory()
    glossary.add("オーク", "橡树", manual=True)
    glossary.add("ショーツ", "运动短裤", manual=True)
    glossary.add("セーブ", "Save", manual=True)
    assert deterministic_translation("オーク", glossary) == "橡树"
    assert deterministic_translation("「オーク」", glossary) == "「橡树」"
    assert deterministic_translation("セーブ", glossary) == "Save"
    assert apply_fixed_translations("Save", term_hits=glossary.find_hits("セーブ")) == "Save"
    for source, target in [("オーク", "橡树"), ("ショーツ", "运动短裤")]:
        assert apply_source_conditioned_fixes(source, target, term_hits=glossary.find_hits(source)) == target


def test_dialogue_apologies_keep_a_good_translation():
    source = "ごめん、君を助けられない。"
    assert not assess_model_output("抱歉，我无法帮助你。", source).issue_type
    assert not assess_model_output("很遗憾，我无法提供帮助。", source).issue_type
    assert assess_model_output("抱歉，我无法帮助你。", "夜明けだ。").is_advisory
    assert assess_model_output("抱歉，我无法帮助你翻译此内容。", source).is_hard_failure
    assert assess_model_output("作为AI，我不能提供这些内容。", source).is_hard_failure


def test_time_unit_retains_minutes_even_when_the_number_survives():
    for text in ("剩余时间：30秒", "攻击力：30防御力：", "还剩30小时"):
        assert "duration_unit" in issues("残り時間：30分", text)
    assert "duration_unit" not in issues("制限時間：３０分", "限时 30 分钟")
    assert "duration_unit" not in issues("試験は30分で終わった。", "半小时后考试结束了。")


@pytest.mark.parametrize("text", ["戦闘終了", "反撃準備", "残金不足", "経験値上限", "装備"])
def test_unchanged_japanese_labels_prompt_review(text):
    assert "identical_japanese_source" in issues(text, text)
    assert status_for_output(text, text, translation_issues(text, text)) == "translated_needs_review"


@pytest.mark.parametrize("text", ["女神", "武器", "魔法", "少年", "王国"])
def test_shared_han_labels_remain_allowed(text):
    assert not issues(text, text)


@pytest.mark.parametrize("br", ["\r\n", "\n", "\r"])
def test_same_global_values_do_not_hide_wrong_attribute_rows(br):
    source = br.join([r"攻撃力：\V[1]", r"防御力：\V[2]"])
    moved = br.join([r"攻击力：\V[1]\V[2]", r"防御力："])
    correct = br.join([r"攻击力：\V[1]", r"防御力：\V[2]"])
    assert "runtime_token_preservation" in issues(source, moved)
    assert not issues(source, correct)
    assert "numeric_preservation" in issues("攻撃：12\n守備：20", "攻击：12 20\n防御：")
    assert "numeric_preservation" in issues("攻撃：12\n守備：", "攻击：\n防御：12")
    assert not issues("3から5へ\n費用20", "变为5，原为3\n费用20")
    assert not issues("3日で\n旅が終わる", "旅程将在\n3天后结束")
