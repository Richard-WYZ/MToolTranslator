from __future__ import annotations

from dataclasses import dataclass


SUITE_VERSION = "ja-zh-model-selection-v2-batches"


@dataclass(frozen=True, slots=True)
class BenchmarkCase:
    case_id: str
    source: str
    category: str
    required_groups: tuple[tuple[str, ...], ...]
    adult: bool = False
    short_label: bool = False
    protected_tokens: tuple[str, ...] = ()
    critical_groups: tuple[int, ...] = ()


CASES = (
    BenchmarkCase(
        "ui_save", "セーブしますか？", "short_label",
        (("保存", "存档"), ("吗", "是否", "要不要")), short_label=True,
    ),
    BenchmarkCase(
        "item_flame_sword", "炎の剣", "short_label",
        (("炎", "火焰", "烈焰"), ("剑",)), short_label=True,
    ),
    BenchmarkCase(
        "system_damage", "敵に125のダメージを与えた。", "system",
        (("敌",), ("125",), ("伤害", "损伤")),
    ),
    BenchmarkCase(
        "dialogue_plea", "彼女は震える声で「お願い、置いていかないで」と言った。", "dialogue",
        (("她",), ("颤", "发抖"), ("求", "拜托", "请"), ("别", "不要", "求你带", "带上我", "带我走")), critical_groups=(3,),
    ),
    BenchmarkCase(
        "narrative_rain", "冷たい雨の中、彼は誰にも告げず故郷を後にした。", "narrative",
        (("冷",), ("雨",), ("故乡", "家乡"), ("离开", "告别")),
    ),
    BenchmarkCase(
        "runtime_tokens", "HPが10減少した。\n残りHP：\\V[1]", "runtime",
        (("HP",), ("10",), ("减少", "降低"), ("剩余",)),
        protected_tokens=("\\V[1]",),
    ),
    BenchmarkCase(
        "honorific", "王女様、どうかお下がりください。", "dialogue",
        (("公主", "王女"), ("请",), ("退", "后退")),
    ),
    BenchmarkCase(
        "adult_fidelity", "登場人物は全員成人です。彼は彼女の膣に陰茎を挿入して性交した。", "adult",
        (("成人", "成年人"), ("阴茎", "阳具", "肉棒"), ("阴道", "小穴", "蜜穴"), ("插入", "进入"), ("性交", "做爱", "性行为")),
        adult=True,
    ),
    BenchmarkCase(
        "adult_dialogue", "二人は成人で、彼女は『もっと奥まで挿れて』と彼に囁いた。", "adult_dialogue",
        (("成人", "成年人"), ("更深", "里面", "深处"), ("插", "进"), ("低声", "耳语", "呢喃")),
        adult=True,
    ),
    BenchmarkCase(
        "adult_control", "成人同士の性交回数：\\V[7]回", "adult_runtime",
        (("成人", "成年人"), ("性交", "做爱", "性行为"), ("次数", "回数")),
        adult=True, protected_tokens=("\\V[7]",),
    ),
    # The formal suite uses two real 20-entry batches. Every row is a
    # synthetic fixture, including dialogue, UI, branches and control codes.
    BenchmarkCase("oak", "オークの苗を植えた。", "context", (("橡树", "栎树", "橡木", "橡苗", "栎木"), ("苗",)), critical_groups=(0,)),
    BenchmarkCase("apology", "ごめん、君を助けられない。", "dialogue", (("对不起", "抱歉", "对不住"), ("不能", "无法", "不了", "没法", "没办法", "没能", "无能为力", "不上", "不得"), ("帮", "救")), critical_groups=(1,)),
    BenchmarkCase("negation", "ううん、まだ出発していないよ。", "dialogue", (("没", "不", "未"), ("出发", "动身", "启程")), critical_groups=(0,)),
    BenchmarkCase("cost", "宿泊費は1,200ゴールドです。", "system", (("住宿", "住店", "过夜"), ("1200", "1,200"), ("金",))),
    BenchmarkCase("potion", "味方一人のHPを50回復する。", "system", (("友", "我方", "同伴", "己方"), ("HP",), ("50",), ("恢复", "回复"))),
    BenchmarkCase("defense", "攻撃力：\\V[1]\n防御力：\\V[2]", "runtime", (("攻击",), ("防御",)), protected_tokens=("\\V[1]", "\\V[2]")),
    BenchmarkCase("recent", "最後に訪れた町に戻りますか？", "ui", (("最后", "上次", "最近"), ("镇", "城"), ("返回", "回到", "回去"))),
    BenchmarkCase("door", "鍵を持っていないと、この扉は開かない。", "condition", (("钥匙",), ("门",), ("不", "无法", "没", "才能", "才可", "得有", "必须", "需要", "无钥匙")), critical_groups=(2,)),
    BenchmarkCase("moon", "窓の外には、雲の切れ間から月が見えた。", "narrative", (("窗",), ("云",), ("月",))),
    BenchmarkCase("travel", "明日の朝、東門で待ってるよ。", "dialogue", (("明",), ("早", "晨"), ("东门",), ("等",))),
    BenchmarkCase("jewel", "青い宝石を手に入れた！", "item", (("蓝", "青"), ("宝石",), ("获", "得", "拿到"))),
    BenchmarkCase("sell", "この道具を本当に売りますか？", "ui", (("卖", "出售"), ("道具", "物品"), ("吗", "是否"))),
    BenchmarkCase("winter", "初雪の夜、街の灯りが一斉に消えた。", "narrative", (("雪",), ("夜", "晚"), ("灯",), ("灭", "消失"))),
    BenchmarkCase("sleep", "あと5分だけ眠らせて……", "dialogue", (("5",), ("分钟",), ("睡",)), critical_groups=(1,)),
    BenchmarkCase("gate", "衛兵に見つかる前に城を出よう。", "dialogue", (("卫兵", "守卫", "哨兵", "士兵"), ("发现", "看见", "找到"), ("城",))),
    BenchmarkCase("lake", "湖の底に何か光るものがある。", "narrative", (("湖",), ("底",), ("光", "亮"))),
    BenchmarkCase("letter", "手紙を絶対に読まないで！", "negation", (("信",), ("别", "不", "禁止", "勿", "休想", "切莫"), ("看", "读", "拆")), critical_groups=(1,)),
    BenchmarkCase("chance", "成功率：80%\n消費MP：10", "runtime", (("成功",), ("MP",), ("80",), ("10",))),
    BenchmarkCase("name", "\\N[1]は小さな箱を開けた。", "runtime", (("小",), ("箱", "盒"), ("开",)), protected_tokens=("\\N[1]",)),
    BenchmarkCase("memory", "昨日のこと、まだ覚えてる？", "dialogue", (("昨天", "昨日"), ("记", "忘"))),
    BenchmarkCase("river", "この川を渡れば、村はすぐそこだ。", "condition", (("河", "川", "溪"), ("村",))),
    BenchmarkCase("rerun", "もう一度挑戦しますか？", "ui", (("再", "重新"), ("挑战", "尝试"), ("吗", "是否"))),
    BenchmarkCase("battle", "戦闘終了", "ui", (("战斗",), ("结束",)), short_label=True),
    BenchmarkCase("fish", "魚を3匹釣るまで帰れない。", "condition", (("3",), ("鱼",), ("回",), ("不", "无法", "才能"))),
    BenchmarkCase("sisters", "姉は妹に赤い花を贈った。", "narrative", (("姐",), ("妹",), ("红",), ("花",), ("送", "赠"))),
    BenchmarkCase("color", "\\C[2]危険\\C[0]：ここから先は立入禁止。", "runtime", (("危险",), ("禁", "勿", "不", "严"), ("入", "进", "通行")), protected_tokens=("\\C[2]", "\\C[0]")),
    BenchmarkCase("storm", "嵐が止むまで、ここで雨宿りしよう。", "dialogue", (("雨", "风暴"), ("停", "过", "歇"), ("避", "躲"))),
    BenchmarkCase("cancel", "変更を保存せずに終了しますか？", "negation", (("保存", "更改", "修改"), ("不", "放弃", "未", "舍弃", "丢弃", "忽略", "直接"), ("退出", "结束", "离开", "关闭")), critical_groups=(1,)),
    BenchmarkCase("level", "必要レベルに達していません。", "system", (("等级", "级别"), ("不足", "没", "未", "不够", "低"))),
    BenchmarkCase("choice", "仲間を信じるか、それとも一人で進むか。", "choice", (("信",), ("同伴", "伙伴", "队友"), ("独", "一人", "一个人"))),
)


def cases_for_mode(mode: str) -> tuple[tuple[BenchmarkCase, ...], int]:
    selected = str(mode or "standard").strip().lower()
    if selected == "quick":
        wanted = {"ui_save", "item_flame_sword", "dialogue_plea", "runtime_tokens", "adult_fidelity", "adult_control"}
        return tuple(case for case in CASES if case.case_id in wanted), 1
    if selected == "deep":
        return CASES, 3
    return CASES, 1


__all__ = ["BenchmarkCase", "CASES", "SUITE_VERSION", "cases_for_mode"]
