from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Sequence

from translation.protection.layout import split_message_wrapper
from translation.protection.runtime import (
    AMBIGUOUS_KEY_NAMES,
    ANGLE_FRAGMENT_RE,
    CODE_EXPRESSION_RE,
    CODE_IDENTIFIER_RE,
    KEY_NAMES,
    LINE_BREAK_RE,
    MULTILINE_TAG_PREFIX_RE,
    RESOURCE_REFERENCE_RE,
    VARIABLE_RE,
    is_runtime_angle_block,
    is_runtime_angle_fragment,
    normalize_fixed_key,
    restore_open_tag_prefixes,
    runtime_token_kind,
    transform_visible_text,
    visible_text_ranges,
)
from translation.quality.refusal import JAPANESE_KANA_RE, SMALL_TSU_RE, has_japanese


QUALITY_RULES_VERSION = "quality-rules-v22-context"
FIXED_TRANSLATIONS: dict[str, str] = {
    "continue": "继续",
    "new game": "新游戏",
    "load": "读取",
    "load game": "读取游戏",
    "save": "保存",
    "save game": "保存游戏",
    "settings": "设置",
    "options": "选项",
    "option": "选项",
    "config": "设置",
    "configuration": "设置",
    "exit": "退出",
    "quit": "退出",
    "back": "返回",
    "cancel": "取消",
    "confirm": "确认",
    "ok": "确定",
    "retry": "重试",
    "skip": "跳过",
    "auto": "自动",
    "log": "日志",
    "gallery": "鉴赏",
    "inventory": "物品栏",
    "mission": "任务",
    "quest": "任务",
    "battle": "战斗",
    "start": "开始",
    "title": "标题",
    "menu": "菜单",
    "item": "道具",
    "skill": "技能",
    "weapon": "武器",
    "armor": "防具",
    "status": "状态",
    "level": "等级",
    "hp": "体力",
    "mp": "魔力",
    "コンティニュー": "继续",
    "セーブ": "保存",
    "ロード": "读取",
    "オプション": "选项",
    "オプションズ": "选项",
    "コンフィグ": "设置",
    "ギャラリー": "鉴赏",
    "インベントリ": "物品栏",
    "ミッション": "任务",
    "クエスト": "任务",
    "バトル": "战斗",
    "読んでみる": "读读看",
    "読む": "阅读",
    "門番": "门卫",
    "兵士": "士兵",
    "観客": "观众",
    "天候等": "天气等",
    "オーク": "兽人",
    "すべて": "全部",
    "なし": "无",
    "メスガキ": "小恶女",
    "スパッツ": "运动短裤",
    "ショーツ": "内裤",
    "ニプルファック": "乳头抽插",
    "手マン": "指交",
    "ショタレイプ": "正太强奸",
    "挨拶": "问候",
}

# Do not replace these inside dialogue, names or other compounds.
_MENU_LABELS = {
    "ニューゲーム": "新游戏", "ゲーム終了": "结束游戏", "ゲームスタート": "开始游戏",
    "はじめから": "从头开始", "つづきから": "继续游戏", "タイトルへ": "返回标题",
    "タイトル画面へ": "返回标题画面", "キャンセル": "取消", "決定": "确认",
    "メニュー": "菜单", "アイテム": "道具", "スキル": "技能", "装備": "装备",
    "ステータス": "状态", "レベル": "等级", "武器": "武器", "防具": "防具",
    "攻撃力": "攻击力", "防御力": "防御力", "魔法力": "魔法力", "敏捷性": "敏捷",
    "最大HP": "最大HP", "最大MP": "最大MP", "所持金": "持有金钱",
    "攻撃": "攻击", "防御": "防御", "逃げる": "逃跑", "閉じる": "关闭",
    "戻る": "返回", "次へ": "下一页", "前へ": "上一页", "はい": "是", "いいえ": "否",
    "戦闘終了": "战斗结束", "戦闘開始": "战斗开始", "残金不足": "余额不足", "所持金不足": "金钱不足",
    "所持品": "持有物品", "経験値": "经验值", "必要経験値": "所需经验值", "戦闘不能": "无法战斗",
    "開始": "开始", "終了": "结束", "設定": "设置", "選択": "选择", "変更": "更改", "状態": "状态",
}

# Only unambiguous replies, never a substring inside a name or repeated sound.
_NEGATIVE_REPLY = re.compile(r"^[ \t「『“]*(?:いいえ|ううん)(?=[、，,。！!」』”]|$)")
_POSITIVE_TARGET = re.compile(r"^([ \t「『“]*)(?:嗯|是的|对|好啊|是|没错)(?=[、，,。！!」』”]|$)")
_DURATION_LABEL = re.compile(r"^\s*(?:残り時間|制限時間|所要時間)[：: ]*\s*[0-9０-９]+\s*分\s*$")
_TRANSLATED_MINUTES = re.compile(r"([0-9０-９])分(\s*)$")


def _fixed_translation_pattern() -> re.Pattern[str]:
    # Longest phrases win. Compile once instead of sorting and compiling the
    # whole dictionary on every candidate, retry and post-processing pass.
    # The standalone monster label has a default. The syllables inside
    # オーク材, オークション or ordinary dialogue need context instead.
    sources = sorted((key for key in FIXED_TRANSLATIONS if key != "オーク"), key=len, reverse=True)
    latin = "|".join(re.escape(src) for src in sources if src.isascii())
    japanese = "|".join(re.escape(src) for src in sources if not src.isascii())
    return re.compile(rf"(?<![A-Za-z0-9_])(?ai:{latin})(?![A-Za-z0-9_])|{japanese}")


_FIXED_RE = _fixed_translation_pattern()
ENGLISH_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_'-]*")
SUSPICIOUS_ARTIFACT_RE = re.compile(r"[{}]|[\"'][,;:.!?，。！？、]|[,;:.!?，。！？、][\"']|[\"'][)\]）】]|[(\[（【][\"']")
NUMERIC_ONLY_RE = re.compile(r"^\s*[+-]?[0-9０-９]+(?:[,.，．][0-9０-９]+)*(?:[%％])?\s*$")
CODE_LIKE_RE = re.compile(r"^\s*[A-Za-z]{1,12}[_-]?[0-9０-９]{1,8}\s*$")
TARGET_SCRIPT_RE = re.compile(
    rf"{JAPANESE_KANA_RE.pattern}|[\u3400-\u4dbf\u4e00-\u9fff]"
)
URL_FRAGMENT_RE = re.compile(
    r"(https?://|www\.|[A-Za-z0-9.-]+\.(?:com|jp|net|org|io|work|html|php|fc2|ne\.jp|co\.jp))",
    re.IGNORECASE,
)
TECHNICAL_MARKER_RE = re.compile(r"[\\/$_.#:=;{}[\]<>]")
NON_JP_PUNCT_ONLY_RE = re.compile(r"^[^A-Za-z0-9\u3040-\u30ff\u3400-\u9fff]+$")
UPPER_CODE_RE = re.compile(r"^[A-Z0-9_ .+\-()/（）【】\[\]{}:;]+$")
IDENTIFIER_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*(?:[._-][A-Za-z0-9_$]+)*$")
CAMEL_OR_ALNUM_RE = re.compile(r"[a-z][A-Z]|[A-Za-z]+[0-9]|[0-9]+[A-Za-z]")
NUMERIC_LIST_RE = re.compile(r"^[0-9０-９]+(?:\s*,\s*[0-9０-９]+)+\s*[\]\)]?$")
RESOURCE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_$+./:-]+$")
COPYRIGHT_RE = re.compile(r"^(?:\(?[cC]\)|©|copyright\b)", re.IGNORECASE)
ENCODED_BLOB_RE = re.compile(r"^[A-Za-z0-9+/=_-]{50,}$")
STYLE_COMMAND_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*(?:\s*,\s*[0-9０-９]+)+\s*$")
CSS_DECLARATION_LIST_RE = re.compile(
    r"^\s*(?:--)?[A-Za-z][A-Za-z0-9-]*\s*:[^;\r\n]+;"
    r"(?:\s*(?:--)?[A-Za-z][A-Za-z0-9-]*\s*:[^;\r\n]+;)+\s*$"
)
SOURCE_VERSION_TOKEN_RE = re.compile(r"(?<![A-Za-z])ver(?:sion)?\.?(?![A-Za-z])", re.IGNORECASE)
QUOTED_SOURCE_IDENTIFIER_RE = re.compile(r"[\"']([A-Za-z][A-Za-z0-9_.-]*)[\"']")
VERSION_MARKER_RE = re.compile(r"(?<![A-Za-z])(?:ver(?:sion)?\.?|version)\s*[0-9][0-9A-Za-z._-]*", re.IGNORECASE)
RESOURCE_FILE_RE = re.compile(
    r"^\s*[^\r\n<>]+\.(?:png|jpe?g|gif|webp|bmp|ogg|wav|mp3|m4a|json|js|css|"
    r"glsl|vert|frag|rvdata2?|rpgmvp|rpgmvo|rpgmvm)\s*$",
    re.IGNORECASE,
)
_ASSET_KEY_RE = re.compile(
    r"^(?:(?:CG\d+(?=[\\/][\w$@.+/\\-]*[\d_])|BGM|BGS|SE|ME|img|audio|pictures|backgrounds)[\\/]"
    r"[\w$@.+/\\-]+|(?:BGM|BGS|SE|ME|画像|音声|動画|ピクチャ|ボイス)?"
    r"ファイル(?:名|名称)?[ \t]*=[ \t]*[\w$@.+/\\-]+)$",
    re.IGNORECASE,
)
_HALFWIDTH_ASSET_RE = re.compile(r"^(?:\(C\))?[\uff66-\uff9fA-Za-z0-9_]+_[\uff66-\uff9fA-Za-z0-9_]+$")
ANGLE_CONFIG_FRAGMENT_RE = re.compile(r"^\s*<[^<>\r\n]{1,200}>\s*$")
GRAMMATICAL_FRAGMENT_TRANSLATIONS = {
    "ます。": "。",
}
CLOSING_DELIMITER_OBJECT_PARTICLE_RE = re.compile(
    r"^(?P<space>\s*)(?P<delimiter>[〉》」』】）〕］])を(?P<trailing>\s*)$"
)
NUMERIC_ASSIGNMENT_RE = re.compile(
    r"^\s*[^=\r\n]{1,80}\s*=\s*[-+]?[0-9\uff10-\uff19]+(?:\.[0-9\uff10-\uff19]+)?\s*$"
)
CALLABLE_STATEMENT_RE = re.compile(
    r"^\s*[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)*"
    r"\s*\([^\r\n]*\)\s*;?\s*$"
)
CODE_ASSIGNMENT_RE = re.compile(
    r"^\s*(?:(?:const|let|var)\s+)?"
    r"[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)*"
    r"\s*=\s*[^\r\n;]+;?\s*$"
)
CODE_CONTROL_FRAGMENT_RE = re.compile(
    r"^\s*(?:if|else\s+if|while|for|switch)\s*\([^\r\n]*\)\s*\{?\s*$"
)
CODE_CONCAT_FRAGMENT_RE = re.compile(
    r'^\s*\+\s*[A-Za-z_$][A-Za-z0-9_$]*\s*\+\s*["\'][^\r\n]*\)\s*;?\s*$'
)
CODE_STRING_CONDITION_FRAGMENT_RE = re.compile(
    r'^\s*["\'][^\r\n]*["\']\s*\)\s*\{\s*$'
)
CODE_COMMENT_RE = re.compile(r"^\s*(?://|/\*|\*)")
SERIALIZED_KEY_RE = re.compile(r"(?<![A-Za-z0-9_$])[A-Za-z_$][A-Za-z0-9_$]*\s*:")
INVENTORY_KANA_RE = re.compile(
    "[\u3041-\u309f\u30a1-\u30ff\u31f0-\u31ff]"
)
SMALL_OR_EXTENSION_KANA_RE = re.compile(
    "[\u3041\u3043\u3045\u3047\u3049\u3063\u3083\u3085\u3087\u308e\u3095\u3096"
    "\u30a1\u30a3\u30a5\u30a7\u30a9\u30c3\u30e3\u30e5\u30e7\u30ee\u30f5\u30f6\u31f0-\u31ff]"
)
LEADING_MEMBER_CALL_FRAGMENT_RE = re.compile(
    r"^\s*\.[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)*"
    r"\s*\([^\r\n]*(?:\)\s*;?)?\s*$"
)
COMPACT_CHARACTER_RANGE_RE = re.compile(
    r"^\[?(?:[^\-\s\[\]]-[^\-\s\[\]]){3,}\]?$"
)
HAN_RE = re.compile("[\u3400-\u4dbf\u4e00-\u9fff]")
NORMALIZED_NUMERIC_VALUE_RE = re.compile(
    r"(?:(?<!\d)[+\-])?\d+(?:,\d{3}(?!\d))*(?:\.\d+)?%?"
)
LEAKED_TERM_PLACEHOLDER_RE = re.compile(
    r"__(?:PERSON|TERM|KEEP|SYM)_\d+__",
    re.IGNORECASE,
)
LEAKED_INTERNAL_PLACEHOLDER_RE = re.compile(
    r"__(?:KEEP(?:_[A-Za-z0-9]+)*|SYM(?:_[A-Za-z0-9]+)*|"
    r"TERM(?:_[A-Za-z0-9]+)*|PERSON(?:_[A-Za-z0-9]+)*)__",
    re.IGNORECASE,
)
HONORIFIC_SUFFIX_RE = re.compile(
    r"[\u30a1-\u30fa\u30fc\u3400-\u4dbf\u4e00-\u9fff]{1,12}"
    r"(?:\u3055\u3093|\u3061\u3083\u3093|\u304f\u3093|\u69d8|\u3055\u307e|\u541b)"
    r"(?=$|[\u306f\u304c\u3092\u306b\u3068\u3082\u306e\u3078\u3001\u3002\uff1a:\u300c\u300d\s])"
)
CHINESE_HONORIFIC_MARKER_RE = re.compile(
    "\u5927\u4eba|\u9601\u4e0b|\u6bbf\u4e0b|\u965b\u4e0b|\u5148\u751f|\u5973\u58eb|\u5c0f\u59d0|\u540c\u5b66|"
    "\u524d\u8f88|\u8001\u5e08|\u4e3b\u4eba|\u5c11\u7237|\u5c0f\u59d0|\u54e5|\u59d0|\u5f1f|\u59b9|\u53d4|\u59e8|"
    "\u7237\u7237|\u5976\u5976|\u5927\u5bb6|\u672c\u5927\u7237|\u56fd\u738b|\u5973\u738b|"
    "\u5c0f[\u4e00-\u9fff]|[\u4e00-\u9fff]\u541b|[\u4e00-\u9fff]\u9171|"
    "(?:\u8fd9|\u90a3|\u4e00)\u4f4d"
)
LEXICALIZED_HONORIFIC_ENDINGS = (
    "\u8cb4\u69d8",
    "\u8d64\u3061\u3083\u3093",
    "\u540c\u69d8",
    "\u7121\u69d8",
    "\u6709\u69d8",
    "\u4e00\u69d8",
    "\u82e6\u52b4\u3055\u307e",
    "\u82e6\u52b4\u69d8",
    "\u6101\u50b7\u3055\u307e",
    "\u6101\u50b7\u69d8",
    "\u7d0b\u69d8",
    "\u6587\u69d8",
    "\u6a21\u69d8",
    "\u4ed5\u69d8",
    "\u591a\u69d8",
    "\u4e09\u8005\u4e09\u69d8",
    "\u7570\u69d8",
    "\u6298\u89d2\u541b",
    "\u51fa\u3055\u3093",
    "\u4eca\u3061\u3083\u3093",
    "\u79c1\u3061\u3083\u3093",
)
NATURAL_HONORIFIC_EQUIVALENTS = (
    (
        ("\u8cb4\u65b9\u69d8",),
        re.compile("\u60a8"),
    ),
    (
        ("\u7236\u3055\u3093",),
        re.compile("\u7238\u7238|\u8001\u7238|\u7236\u4eb2|\u8001\u7239|\u7239"),
    ),
    (
        ("\u6bcd\u3055\u3093",),
        re.compile("\u5988\u5988|\u8001\u5988|\u6bcd\u4eb2|\u5a18"),
    ),
    (
        ("\u7686\u69d8", "\u7686\u3055\u3093"),
        re.compile("\u5404\u4f4d|\u5927\u5bb6|\u8bf8\u4f4d"),
    ),
    (
        ("\u5ba2\u69d8", "\u5ba2\u3055\u3093"),
        re.compile("\u5ba2\u4eba|\u987e\u5ba2|\u8d35\u5ba2|\u5ba2\u5b98|\u60a8"),
    ),
    (
        ("\u65e6\u90a3\u69d8",),
        re.compile("\u8001\u7237|\u4e3b\u4eba|\u4e08\u592b|\u8001\u516c|\u5148\u751f|\u5927\u4eba"),
    ),
    (
        ("\u5ac1\u3055\u3093",),
        re.compile("\u59bb\u5b50|\u8001\u5a46|\u5ab3\u5987|\u59bb"),
    ),
    (
        ("\u59c9\u3061\u3083\u3093", "\u59c9\u3055\u3093"),
        re.compile("\u59d0\u59d0|\u59ca\u59ca|\u5927\u59d0|\u59d0|\u59ca"),
    ),
)


def _honorific_rendering_needs_review(original: str, translated: str) -> bool:
    matches = [
        match.group(0)
        for match in HONORIFIC_SUFFIX_RE.finditer(original)
    ]
    if not matches or CHINESE_HONORIFIC_MARKER_RE.search(translated):
        return False

    for token in matches:
        if token.endswith(LEXICALIZED_HONORIFIC_ENDINGS):
            continue
        naturally_rendered = any(
            token.endswith(source_endings) and target_re.search(translated)
            for source_endings, target_re in NATURAL_HONORIFIC_EQUIVALENTS
        )
        if not naturally_rendered:
            return True
    return False


def exact_fixed_translation(text: str) -> str:
    if not text:
        return ""
    leading = re.match(r"^\s*", text).group(0)
    trailing = re.search(r"\s*$", text).group(0)
    core = text.strip()
    punct_prefix = re.match(r"^[\[\(（【「『]*", core).group(0)
    punct_suffix = re.search(r"[\]\)）】」』?!！？。]*$", core).group(0)
    inner = core[len(punct_prefix): len(core) - len(punct_suffix) if punct_suffix else len(core)]
    translated = FIXED_TRANSLATIONS.get(normalize_fixed_key(inner))
    if not translated:
        return ""
    return f"{leading}{punct_prefix}{translated}{punct_suffix}{trailing}"


def exact_japanese_menu_translation(text: str) -> str:
    if not text:
        return ""
    stripped = text.strip()
    label = unicodedata.normalize("NFKC", stripped) if re.search(r"[\uff66-\uff9d]", stripped) else stripped
    direct = _MENU_LABELS.get(label) or FIXED_TRANSLATIONS.get(label)
    if direct:
        return text.replace(stripped, direct, 1)
    use_suffix = "を使う"
    if stripped.endswith(use_suffix) and len(stripped) > len(use_suffix):
        item = stripped[: -len(use_suffix)]
        translated_item = FIXED_TRANSLATIONS.get(item)
        if translated_item:
            return text.replace(stripped, "使用" + translated_item, 1)
    read_suffix = "を読む"
    if stripped.endswith(read_suffix) and len(stripped) > len(read_suffix):
        item = stripped[: -len(read_suffix)]
        translated_item = FIXED_TRANSLATIONS.get(item)
        if translated_item:
            return text.replace(stripped, "阅读" + translated_item, 1)
    return ""


def exact_nonlinguistic_translation(text: str) -> str:
    if not text:
        return ""
    if is_runtime_angle_block(text):
        return text
    wrapper = split_message_wrapper(text)
    if wrapper and "=" in wrapper[0] and not TARGET_SCRIPT_RE.search(wrapper[1]):
        return text
    if (
        NUMERIC_ONLY_RE.fullmatch(text)
        or CODE_LIKE_RE.fullmatch(text)
        or VARIABLE_RE.fullmatch(text.strip())
        or _is_nonlexical_vocalization(text)
        or _looks_like_character_inventory(text)
    ):
        return text
    if (
        RESOURCE_FILE_RE.fullmatch(text)
        or _ASSET_KEY_RE.fullmatch(text.strip())
        or _HALFWIDTH_ASSET_RE.fullmatch(text.strip())
        or CSS_DECLARATION_LIST_RE.fullmatch(text)
        or _looks_like_angle_config_fragment(text)
        or NUMERIC_ASSIGNMENT_RE.fullmatch(text)
        or _looks_like_source_code_or_serialized_fragment(text)
    ):
        return text
    if _looks_like_non_japanese_resource(text):
        return text
    return ""


def _looks_like_character_inventory(text: str) -> bool:
    """Preserve dense character-set samples that enumerate glyphs rather than words."""
    stripped = str(text or "").strip()
    if len(stripped) < 24 or re.search(r"[\sA-Za-z0-9０-９\u3400-\u9fff]", stripped):
        return False
    kana = [char for char in stripped if INVENTORY_KANA_RE.fullmatch(char)]
    if len(kana) < 20 or len(set(kana)) / len(kana) < 0.8:
        return False
    if sum(bool(SMALL_OR_EXTENSION_KANA_RE.fullmatch(char)) for char in kana) / len(kana) < 0.6:
        return False
    return all(
        INVENTORY_KANA_RE.fullmatch(char)
        or unicodedata.category(char)[:1] in {"P", "S"}
        or unicodedata.category(char) in {"Lm", "Mn"}
        for char in stripped
    )


def exact_grammatical_fragment_translation(text: str) -> str:
    """Translate standalone Japanese grammar tails that carry only sentence closure."""
    value = str(text or "")
    stripped = value.strip()
    translated = GRAMMATICAL_FRAGMENT_TRANSLATIONS.get(stripped, "")
    if translated:
        return value.replace(stripped, translated, 1)
    closing_particle = CLOSING_DELIMITER_OBJECT_PARTICLE_RE.fullmatch(value)
    if closing_particle:
        return (
            closing_particle.group("space")
            + closing_particle.group("delimiter")
            + closing_particle.group("trailing")
        )
    return ""


def _looks_like_angle_config_fragment(text: str) -> bool:
    match = ANGLE_CONFIG_FRAGMENT_RE.fullmatch(text or "")
    if not match:
        return False
    return is_runtime_angle_fragment(str(text).strip())


def _looks_like_source_code_or_serialized_fragment(text: str) -> bool:
    """Preserve high-confidence executable or serialized records as opaque source."""
    stripped = str(text or "").strip()
    if not stripped:
        return False
    if "\n" in stripped or "\r" in stripped:
        code_lines = 0
        for line in stripped.splitlines():
            candidate = line.strip()
            if not candidate or CODE_COMMENT_RE.match(candidate):
                continue
            if (
                CALLABLE_STATEMENT_RE.fullmatch(candidate)
                or CODE_ASSIGNMENT_RE.fullmatch(candidate)
                or CODE_CONTROL_FRAGMENT_RE.fullmatch(candidate)
                or re.search(r"\bfunction\s*\([^\r\n)]*\)\s*\{\s*$", candidate)
            ):
                code_lines += 1
        return code_lines >= 2
    if (
        CALLABLE_STATEMENT_RE.fullmatch(stripped)
        or LEADING_MEMBER_CALL_FRAGMENT_RE.fullmatch(stripped)
        or COMPACT_CHARACTER_RANGE_RE.fullmatch(stripped)
        or CODE_ASSIGNMENT_RE.fullmatch(stripped)
        or CODE_CONTROL_FRAGMENT_RE.fullmatch(stripped)
        or CODE_CONCAT_FRAGMENT_RE.fullmatch(stripped)
        or CODE_STRING_CONDITION_FRAGMENT_RE.fullmatch(stripped)
        or CODE_COMMENT_RE.match(stripped)
    ):
        return True
    if "{" in stripped or "}" in stripped:
        return len(SERIALIZED_KEY_RE.findall(stripped)) >= 2
    return False


def _is_nonlexical_vocalization(text: str) -> bool:
    """Recognize punctuation/symbol runs whose only kana are sound markers."""
    meaningful = False
    for char in str(text or ""):
        if char.isspace():
            continue
        meaningful = True
        if char in {"\u3063", "\u30c3", "\u30fc", "\uff6f", "\uff70"}:
            continue
        if unicodedata.category(char)[:1] in {"P", "S"}:
            continue
        return False
    return meaningful


def normalize_small_tsu_residue(text: str) -> str:
    """Remove Japanese small tsu from localized text, but keep symbol-only sounds."""
    value = str(text or "")
    if not SMALL_TSU_RE.search(value) or _is_nonlexical_vocalization(value):
        return value
    return transform_visible_text(value, lambda part: SMALL_TSU_RE.sub("", part))


def _respect_terms(before: str, after: str, term_hits: Sequence[dict[str, str]]) -> str:
    """An optional wording fix must never remove a confirmed glossary target."""
    if before != after and term_hits:
        for hit in term_hits:
            target = hit.get("target")
            if target and after.count(target) < before.count(target):
                return before
    return after


def apply_fixed_translations(text: str, *, term_hits: Sequence[dict[str, str]] = ()) -> str:
    if not text or not _FIXED_RE.search(text):
        return text

    def localize(visible: str) -> str:
        return _FIXED_RE.sub(lambda match: FIXED_TRANSLATIONS[match[0].lower()], visible)

    return _respect_terms(text, transform_visible_text(text, localize), term_hits)


def apply_source_conditioned_fixes(
    source: str, translated: str, *, term_hits: Sequence[dict[str, str]] = (),
) -> str:
    if not translated:
        return translated
    result = normalize_small_tsu_residue(translated)
    if not source:
        return result
    if _NEGATIVE_REPLY.match(source):
        result = _POSITIVE_TARGET.sub(r"\1不", result, count=1)
    if _DURATION_LABEL.fullmatch(source):
        result = _TRANSLATED_MINUTES.sub(r"\1分钟\2", result)
    if "<" in source:
        result = restore_open_tag_prefixes(source, result)
    if TECHNICAL_MARKER_RE.search(source):
        visible_source = "\0".join(source[a:b] for a, b in visible_text_ranges(source))
        result = transform_visible_text(result, lambda part: _fix_visible_terms(visible_source, part))
    else:
        result = _fix_visible_terms(source, result)
    return _respect_terms(translated, result, term_hits)


_OAK_PLANTING = re.compile(r"オーク(?:の)?(?:苗木?|若木)(?:を|は|が|に).{0,6}(?:植|育|栽培|成長)")
_MISREAD_SEEDLING = re.compile(r"兽人(?:的)?(?:树苗|苗木|幼苗|幼树|苗)")


def _fix_visible_terms(source: str, result: str) -> str:
    for label in ("すべて", "なし"):
        source_label = f"<{label}>"
        if source_label in source:
            result = result.replace(source_label, f"<{FIXED_TRANSLATIONS[label]}>")
    if "メスガキ" in source:
        result = result.replace("女童", "小恶女")
        result = result.replace("幼女", "小恶女")
    if source.strip() == "オーク" and result.strip() == "橡树":
        result = result.replace("橡树", "兽人", 1)
    elif ("オーク" in source and source.count("オーク") == 1 and result.count("兽人") == 1
          and _OAK_PLANTING.search(source)):
        # Both the noun and the action must indicate a seedling. Never
        # rewrite a character planting a tree, or a glossary override.
        result = _MISREAD_SEEDLING.sub("橡树苗", result, count=1)
    if "ショーツ" in source:
        result = result.replace("短裤", "内裤")
    if "スパッツ" in source:
        result = result.replace("紧身裤", "运动短裤")
    if "手マン" in source:
        result = result.replace("手按摩", "指交")
        result = result.replace("手操", "指交")
    if "ショタレイプ" in source:
        result = result.replace("幼女性侵", "正太强奸")
        result = result.replace("小恶女性侵", "正太强奸")
    return result


def english_residue(text: str, original: str = "") -> list[str]:
    if not text or not ENGLISH_WORD_RE.search(text):
        return []
    if exact_nonlinguistic_translation(text):
        return []
    residue: list[str] = []
    spans_to_ignore = [m.span() for m in VARIABLE_RE.finditer(text)]
    allowed_source_tokens = _preservable_source_tokens(original)

    def ignored_span(start: int, end: int) -> bool:
        return any(start >= s and end <= e for s, e in spans_to_ignore)

    for match in ENGLISH_WORD_RE.finditer(text):
        start, end = match.span()
        word = match.group(0)
        if ignored_span(start, end):
            continue
        if word.startswith("__") and word.endswith("__"):
            continue
        if word in allowed_source_tokens:
            continue
        if len(word) == 1:
            continue
        if (
            re.fullmatch(r"[wW]{2,}", word)
            and re.search(r"(?:[wW]|\uff57){2,}", original)
        ):
            continue
        if _is_key_context(text, start, end, word):
            continue
        residue.append(word)
    return residue


def suspicious_artifacts(text: str) -> list[str]:
    if not text:
        return []
    artifacts: list[str] = []
    for match in SUSPICIOUS_ARTIFACT_RE.finditer(text):
        artifacts.append(match.group(0))
    return artifacts


# Shared Han labels (女神, 武器) are common. Flag only known untranslated
# menu strings and distinctive non-simplified glyphs as advisory findings.
_JAPANESE_GAME_GLYPHS = re.compile(r"[戦闘撃経験値続薬読売図録発専気強帰対敵開閉終選択変損残備買実獲習覚転覧復動設態済詳]")


def is_valid_identical_han_translation(text: str) -> bool:
    """Allow unchanged Han-only text that is already usable as Chinese."""
    normalized = unicodedata.normalize("NFKC", str(text or "")).strip()
    return bool(
        normalized
        and HAN_RE.search(normalized)
        and not JAPANESE_KANA_RE.search(normalized)
        and not _JAPANESE_GAME_GLYPHS.search(normalized)
        and _MENU_LABELS.get(normalized, normalized) == normalized
        and FIXED_TRANSLATIONS.get(normalized, normalized) == normalized
    )


def _normalized_numeric_values(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", str(text or "")).replace("−", "-")
    return [
        match.group(0).replace(",", "")
        for match in NORMALIZED_NUMERIC_VALUE_RE.finditer(normalized)
    ]


def _swapped_line_values(source: str, target: str, values: Callable[[str], list[str]]) -> bool:
    """Match values to their display row, allowing reordering within a row."""
    if "\n" not in source and "\r" not in source:
        return False
    lines = LINE_BREAK_RE.split(source)
    before = [tuple(sorted(values(line))) for line in lines]
    if sum(bool(row) for row in before) < 2 and sum(":" in line or "：" in line for line in lines) < 2:
        return False
    return before != [tuple(sorted(values(line))) for line in LINE_BREAK_RE.split(target)]


def _ordered_controls(controls: list[str]) -> list[str]:
    return [token for token in controls if runtime_token_kind(token) != "movable_reference"]


def translation_issues(original: str, translated: str, short_label: bool = False) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    original = original or ""
    translated = translated or ""
    if original == translated and "<" in original and is_runtime_angle_block(original):
        return []
    wrapper = split_message_wrapper(original)
    if wrapper:
        prefix, body, suffix = wrapper
        if translated.startswith(prefix) and translated.endswith(suffix):
            original = body
            translated = translated[len(prefix):len(translated) - len(suffix)]
            if not original and not translated:
                return []
        else:
            issues.append({
                "type": "runtime_token_preservation" if "=" in prefix else "marker_lost",
                "message": "The message field or its original edge quotes changed.",
            })

    # This comparison also runs on the final JSON after edits and composition,
    # where the model's temporary __KEEP_* placeholders no longer exist.
    if LINE_BREAK_RE.findall(original) != LINE_BREAK_RE.findall(translated):
        issues.append({
            "type": "line_break_preservation",
            "message": "Line break count or encoding differs from the source.",
        })
    source_controls = VARIABLE_RE.findall(original)
    target_controls = VARIABLE_RE.findall(translated)
    controls_changed = source_controls != target_controls and (
        Counter(source_controls) != Counter(target_controls)
        or _ordered_controls(source_controls) != _ordered_controls(target_controls)
    )
    if controls_changed or (source_controls and _swapped_line_values(original, translated, VARIABLE_RE.findall)):
        issues.append({
            "type": "runtime_token_preservation",
            "message": "A control code, variable or URL changed, disappeared or moved between rows.",
        })
    if source_controls or target_controls:
        # Neither placeholder braces nor the Japanese text in a control
        # parameter form part of the visible message.
        original = VARIABLE_RE.sub(" ", original)
        translated = VARIABLE_RE.sub(" ", translated)
        if not original.strip() and not translated.strip():
            return issues

    source_runtime_tags = [
        match.group(0)
        for match in ANGLE_FRAGMENT_RE.finditer(original)
        if is_runtime_angle_fragment(match.group(0))
    ]
    target_runtime_tags = [
        match.group(0)
        for match in ANGLE_FRAGMENT_RE.finditer(translated)
        if is_runtime_angle_fragment(match.group(0))
    ]
    if source_runtime_tags != target_runtime_tags:
        issues.append({
            "type": "runtime_token_preservation",
            "message": "Runtime angle tags differ from the source.",
        })
    elif source_runtime_tags:
        # Retained commands alone are not a translation of the visible line.
        def remove_tag(match: re.Match[str]) -> str:
            return " " if match[0] in source_runtime_tags else match[0]

        original = ANGLE_FRAGMENT_RE.sub(remove_tag, original)
        translated = ANGLE_FRAGMENT_RE.sub(remove_tag, translated)
        if not original.strip() and not translated.strip():
            return issues
    if MULTILINE_TAG_PREFIX_RE.findall(original) != MULTILINE_TAG_PREFIX_RE.findall(translated):
        issues.append({
            "type": "runtime_token_preservation",
            "message": "A multiline runtime tag prefix differs from the source.",
        })
    if not translated.strip():
        issues.append({"type": "empty_translation", "message": "Translated text is empty."})
        return issues

    if _NEGATIVE_REPLY.match(original) and _POSITIVE_TARGET.match(translated):
        issues.append({"type": "reply_polarity", "message": "日文以否定回答开头，译文却以肯定回答开头。"})
    if ("オーク" in original and "兽人" in translated and original.count("オーク") == 1
            and _OAK_PLANTING.search(original) and _MISREAD_SEEDLING.search(translated)):
        issues.append({"type": "ambiguous_plant_term", "message": "句子涉及种植树苗，请核对这里的「オーク」指橡树还是兽人。"})

    if translated.count("\ufffd") > original.count("\ufffd"):
        issues.append({
            "type": "replacement_character_corruption",
            "message": "Translated text contains Unicode replacement characters absent from the source.",
        })

    compact_target = re.sub(r"[\s，,。.!！?？、；;：:]", "", translated)
    compact_source = re.sub(r"[\s，,。.!！?？、；;：:]", "", original)
    if (
        len(compact_target) >= 10
        and len(compact_target) <= 500
        and re.search(r"([\u3400-\u9fff]{5,})\1", compact_target)
        and not re.search(r"([\u3040-\u30ff\u3400-\u9fff]{4,})\1", compact_source)
    ):
        issues.append({
            "type": "duplicated_clause",
            "message": "A Chinese clause is repeated without a matching repetition in the Japanese source.",
        })
    if (
        re.fullmatch(r"[\u3040-\u30ffー]{1,4}", original.strip())
        and len(compact_target) >= 4
        and re.search(r"([\u3400-\u9fff])[、，,…]+\1", translated)
        and not re.search(r"([\u3040-\u30ffー]{1,2})\1", original.strip())
    ):
        issues.append({
            "type": "short_fragment_repetition",
            "message": "A very short kana fragment became a repeated-character phrase; verify that context was not invented.",
        })

    if (
        translated == original
        and TARGET_SCRIPT_RE.search(original)
        and not is_valid_identical_han_translation(original)
        and not exact_nonlinguistic_translation(original)
        and translated != exact_grammatical_fragment_translation(original)
    ):
        issues.append({
            "type": "identical_japanese_source",
            "message": "Model output is identical to eligible Japanese source text.",
        })

    if (
        TARGET_SCRIPT_RE.search(original)
        and not re.search(r"[A-Za-z0-9\u3400-\u9fff]", translated)
        and not JAPANESE_KANA_RE.search(translated)
        and not exact_nonlinguistic_translation(original)
        and translated != exact_grammatical_fragment_translation(original)
    ):
        issues.append({
            "type": "model_refusal",
            "message": "Translation contains no lexical content for a linguistic source.",
        })

    if has_japanese(translated, original=original) and not exact_nonlinguistic_translation(translated):
        issues.append({
            "type": "untranslated_japanese",
            "message": "Japanese kana remain in the translated text.",
        })

    for opening, closing in (("「", "」"), ("『", "』"), ("【", "】")):
        source_match = re.search(re.escape(opening) + r".+?" + re.escape(closing), original)
        if source_match and opening + closing in translated:
            issues.append({
                "type": "symbol_preservation",
                "message": "A non-empty protected symbol pair from the source became empty in the translation.",
            })
            break

    leaked_term_placeholders = (
        Counter(LEAKED_TERM_PLACEHOLDER_RE.findall(translated))
        - Counter(LEAKED_TERM_PLACEHOLDER_RE.findall(original))
    )
    if leaked_term_placeholders:
        issues.append({
            "type": "term_placeholder_leak",
            "message": "Internal terminology placeholders remain in the translated text: "
            + ", ".join(sorted(leaked_term_placeholders)[:5]),
        })

    source_internal_placeholders = Counter(LEAKED_INTERNAL_PLACEHOLDER_RE.findall(original))
    leaked_internal_placeholders = [
        marker
        for marker, count in Counter(LEAKED_INTERNAL_PLACEHOLDER_RE.findall(translated)).items()
        if count > source_internal_placeholders[marker]
        and marker not in leaked_term_placeholders
    ]
    if leaked_internal_placeholders:
        issues.append({
            "type": "internal_placeholder_leak",
            "message": "Internal protection placeholders remain in the translated text: "
            + ", ".join(sorted(set(leaked_internal_placeholders))[:5]),
        })

    source_resources = Counter(RESOURCE_REFERENCE_RE.findall(original))
    target_resources = Counter(RESOURCE_REFERENCE_RE.findall(translated))
    if source_resources != target_resources:
        issues.append({
            "type": "resource_identifier_preservation",
            "message": "Resource or file references differ from the source.",
        })

    if _honorific_rendering_needs_review(original, translated):
        issues.append({
            "type": "honorific_rendering_review",
            "message": "A Japanese honorific appears to have lost its respect, intimacy, or hierarchy in Chinese.",
        })

    source_numbers = _normalized_numeric_values(original)
    target_numbers = _normalized_numeric_values(translated)
    if (
        source_numbers and NUMERIC_ONLY_RE.fullmatch(translated)
        and len(TARGET_SCRIPT_RE.findall(original)) >= 2
        and not exact_nonlinguistic_translation(original)
    ):
        issues.append({
            "type": "empty_translation",
            "message": "Only a number was returned for a label or message with visible text.",
        })
    if Counter(source_numbers) != Counter(target_numbers) or (
        source_numbers and _swapped_line_values(original, translated, _normalized_numeric_values)
    ):
        issues.append({
            "type": "numeric_preservation",
            "message": "Check the values, signs, percentages and placement of numbers across lines.",
        })

    if _DURATION_LABEL.fullmatch(original) and not re.search(r"[0-9０-９]\s*(?:分(?:钟|鐘)?(?!数|值|率)|min(?:utes?)?\b)", translated, re.I):
        issues.append({"type": "duration_unit", "message": "原文以分钟计时，请核对译文的时间单位。"})
    residue = english_residue(translated, original=original)
    if residue:
        issues.append({
            "type": "english_residue",
            "message": "English words remain in the translated text: " + ", ".join(sorted(set(residue))[:8]),
        })

    artifacts = suspicious_artifacts(translated)
    if artifacts:
        issues.append({
            "type": "suspicious_artifact",
            "message": "Suspicious punctuation or model artifacts remain in the translated text: " + ", ".join(artifacts[:8]),
        })

    if original and len(translated) > max(80, len(original) * 4):
        issues.append({
            "type": "length_expansion",
            "message": "Translated text is much longer than the source text.",
        })

    if short_label and len(translated) > max(24, len(original) * 3):
        issues.append({
            "type": "short_label_expansion",
            "message": "Short label was translated into an unusually long phrase.",
        })

    source_lines = [line.strip() for line in original.splitlines() if line.strip()]
    target_lines = [line.strip() for line in translated.splitlines() if line.strip()]
    repeated_target_lines = {
        line
        for line, count in Counter(target_lines).items()
        if count > 1 and len(line) >= 8
    }
    if (
        len(source_lines) == len(target_lines)
        and repeated_target_lines
        and not any(count > 1 for count in Counter(source_lines).values())
    ):
        issues.append({
            "type": "context_contamination",
            "message": "Distinct source lines collapsed into a duplicated translated line.",
        })

    if VERSION_MARKER_RE.search(original) and not VERSION_MARKER_RE.search(translated):
        issues.append({
            "type": "version_marker_lost",
            "message": "Source version marker is missing from the translated text.",
        })

    marker_pairs = (
        (("「",), ("」",), "corner_bracket"),
        (("『",), ("』",), "double_corner_bracket"),
        (("【",), ("】",), "lenticular_bracket"),
        (("(", "（"), (")", "）"), "paren"),
    )
    for left_options, right_options, name in marker_pairs:
        pairs = min(sum(original.count(mark) for mark in options) for options in (left_options, right_options))
        if pairs and any(
            sum(translated.count(mark) for mark in options) < pairs
            for options in (left_options, right_options)
        ):
            issues.append({
                "type": "marker_lost",
                "message": f"Source {name} marker is missing from the translated text.",
            })
            break

    return issues


def _looks_like_non_japanese_resource(text: str) -> bool:
    stripped = text.strip()
    if not stripped or TARGET_SCRIPT_RE.search(stripped):
        return False
    if URL_FRAGMENT_RE.search(stripped):
        return True
    if "http" in stripped.lower():
        return True
    if NON_JP_PUNCT_ONLY_RE.fullmatch(stripped) or NUMERIC_LIST_RE.fullmatch(stripped):
        return True
    if STYLE_COMMAND_RE.fullmatch(stripped):
        return True
    if _looks_like_encoded_blob(stripped):
        return True
    if UPPER_CODE_RE.fullmatch(stripped):
        return True
    if TECHNICAL_MARKER_RE.search(stripped):
        return True
    if _looks_like_resource_command(stripped):
        return True
    if IDENTIFIER_RE.fullmatch(stripped):
        return len(stripped) <= 6 or "_" in stripped or "-" in stripped or CAMEL_OR_ALNUM_RE.search(stripped) is not None
    return False


def _looks_like_encoded_blob(stripped: str) -> bool:
    if len(stripped) < 50 or not ENCODED_BLOB_RE.fullmatch(stripped):
        return False
    has_alpha = re.search(r"[A-Za-z]", stripped) is not None
    has_digit = re.search(r"[0-9]", stripped) is not None
    return has_alpha and has_digit


def _looks_like_resource_command(stripped: str) -> bool:
    if COPYRIGHT_RE.search(stripped):
        return True
    tokens = stripped.split()
    if not (2 <= len(tokens) <= 12):
        return False
    if not all(RESOURCE_TOKEN_RE.fullmatch(token.strip("()[]{},")) for token in tokens):
        return False

    def codeish(token: str) -> bool:
        cleaned = token.strip("()[]{},")
        if not cleaned:
            return False
        return (
            "_" in cleaned
            or "-" in cleaned
            or cleaned.isupper()
            or CAMEL_OR_ALNUM_RE.search(cleaned) is not None
        )

    first_codeish = codeish(tokens[0])
    codeish_count = sum(1 for token in tokens if codeish(token) or re.fullmatch(r"[0-9０-９]+", token))
    return first_codeish or codeish_count >= 2


def _is_key_context(text: str, start: int, end: int, word: str) -> bool:
    normalized = normalize_fixed_key(word)
    if normalized not in KEY_NAMES and normalized not in AMBIGUOUS_KEY_NAMES:
        return False
    window = text[max(0, start - 8): min(len(text), end + 8)]
    if re.search(r"[\[\(<][A-Za-z0-9+ _-]{1,20}[\]\)>]", window):
        return True
    return bool(re.search(r"(按|键|按键|按钮|button|key|press)", window, re.IGNORECASE))


def _preservable_source_tokens(original: str) -> set[str]:
    if not original:
        return set()
    # Full-width Latin labels such as ``ＳＰ`` are the same source-backed
    # identifier as their normalized output form ``SP``.
    original = unicodedata.normalize("NFKC", original)
    tokens: set[str] = set()
    for match in SOURCE_VERSION_TOKEN_RE.finditer(original):
        tokens.update(ENGLISH_WORD_RE.findall(match.group(0)))
    for match in CODE_EXPRESSION_RE.finditer(original):
        tokens.update(ENGLISH_WORD_RE.findall(match.group(0)))
    for match in CODE_IDENTIFIER_RE.finditer(original):
        tokens.add(match.group(0))
    for match in QUOTED_SOURCE_IDENTIFIER_RE.finditer(original):
        tokens.add(match.group(1))
    for token in ENGLISH_WORD_RE.findall(original):
        if (
            any(character.isdigit() for character in token)
            or "_" in token
            or "-" in token
            or token.isupper()
            or normalize_fixed_key(token) not in FIXED_TRANSLATIONS
        ):
            tokens.add(token)
    return tokens


__all__ = [
    "FIXED_TRANSLATIONS",
    "apply_fixed_translations",
    "apply_source_conditioned_fixes",
    "english_residue",
    "exact_fixed_translation",
    "exact_grammatical_fragment_translation",
    "exact_japanese_menu_translation",
    "exact_nonlinguistic_translation",
    "normalize_small_tsu_residue",
    "suspicious_artifacts",
    "translation_issues",
]
