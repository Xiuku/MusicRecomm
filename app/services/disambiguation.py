import asyncio
import datetime
import math
import re
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.security import escape_sql_like
from app.models.base import AsyncSessionLocal
from app.models.history import UserHistory
from app.models.track import Album, Artist, Track

# Canonical #Hashtag catalog mapping user-friendly Chinese/English #tags to DB (field, exact_value)
STYLE_TAG_CATALOG: List[Dict[str, str]] = [
    # 5 Major Genre Tags
    {"tag": "#Vocaloid", "subtitle": "ボカロP 原創 · 官方 Miku 與個人合作曲", "category": "主曲風", "field": "genre", "value": "Vocaloid", "artist_role": "P主"},
    {"tag": "#J-Pop", "subtitle": "日語流行音樂", "category": "主曲風", "field": "genre", "value": "J-Pop", "artist_role": "歌手"},
    {"tag": "#K-Pop", "subtitle": "韓國流行音樂", "category": "主曲風", "field": "genre", "value": "K-Pop", "artist_role": "歌手"},
    {"tag": "#歐美流行", "subtitle": "Western Pop", "category": "主曲風", "field": "genre", "value": "Western Pop", "artist_role": "歌手"},
    {"tag": "#中文老歌", "subtitle": "70–00年代經典金曲", "category": "主曲風", "field": "genre", "value": "Chinese Classic", "artist_role": "歌手"},
    # Detailed Style / Subgenre Tags
    {"tag": "#ボカロ電音流行", "subtitle": "Vocaloid Electro / Pop", "category": "細分風格", "field": "subgenre", "value": "Vocaloid Electro / Pop", "artist_role": "P主"},
    {"tag": "#ボカロ搖滾", "subtitle": "Vocaloid Rock / Band", "category": "細分風格", "field": "subgenre", "value": "Vocaloid Rock / Band", "artist_role": "P主"},
    {"tag": "#ボカロ殿堂經典", "subtitle": "Vocaloid Hall of Legend", "category": "細分風格", "field": "subgenre", "value": "Vocaloid Hall of Legend", "artist_role": "P主"},
    {"tag": "#日系主流流行", "subtitle": "J-Pop Mainstream", "category": "細分風格", "field": "subgenre", "value": "J-Pop Mainstream", "artist_role": "歌手"},
    {"tag": "#日系動漫歌曲", "subtitle": "Anime J-Pop", "category": "細分風格", "field": "subgenre", "value": "Anime J-Pop", "artist_role": "歌手"},
    {"tag": "#日系搖滾樂團", "subtitle": "J-Rock / Band Pop", "category": "細分風格", "field": "subgenre", "value": "J-Rock / Band Pop", "artist_role": "歌手"},
    {"tag": "#韓系偶像舞曲", "subtitle": "K-Pop Idol / Dance", "category": "細分風格", "field": "subgenre", "value": "K-Pop Idol / Dance", "artist_role": "歌手"},
    {"tag": "#韓劇OST與抒情", "subtitle": "K-Ballad / Band / OST", "category": "細分風格", "field": "subgenre", "value": "K-Ballad / Band / OST", "artist_role": "歌手"},
    {"tag": "#韓系R&B與嘻哈", "subtitle": "K-R&B / Hip-Hop", "category": "細分風格", "field": "subgenre", "value": "K-R&B / Hip-Hop", "artist_role": "歌手"},
    {"tag": "#粵語黃金經典", "subtitle": "Cantopop Golden Era", "category": "細分風格", "field": "subgenre", "value": "Cantopop Golden Era", "artist_role": "歌手"},
    {"tag": "#華語經典老歌", "subtitle": "Mandopop Classic", "category": "細分風格", "field": "subgenre", "value": "Mandopop Classic", "artist_role": "歌手"},
    {"tag": "#台語與民歌經典", "subtitle": "Taiwanese / Folk Classic", "category": "細分風格", "field": "subgenre", "value": "Taiwanese / Folk Classic", "artist_role": "歌手"},
    {"tag": "#歐美主流流行", "subtitle": "Mainstream Western Pop", "category": "細分風格", "field": "subgenre", "value": "Mainstream Western Pop", "artist_role": "歌手"},
    {"tag": "#歐美舞曲合成器", "subtitle": "Dance / Synth Pop", "category": "細分風格", "field": "subgenre", "value": "Dance / Synth Pop", "artist_role": "歌手"},
    {"tag": "#歐美流行搖滾", "subtitle": "Alt / Pop Rock", "category": "細分風格", "field": "subgenre", "value": "Alt / Pop Rock", "artist_role": "歌手"},
]

STYLE_CATALOG_BY_VALUE: Dict[Tuple[str, str], Dict[str, str]] = {
    (entry["field"], entry["value"]): entry for entry in STYLE_TAG_CATALOG
}

# Cross-style similar subgenre affinity graph (相似曲風關聯圖)
SIMILAR_SUBGENRE_MAP: Dict[str, List[str]] = {
    "Vocaloid Electro / Pop": ["Vocaloid Hall of Legend", "Vocaloid Rock / Band", "Anime J-Pop"],
    "Vocaloid Rock / Band": ["Vocaloid Electro / Pop", "J-Rock / Band Pop", "Vocaloid Hall of Legend"],
    "Vocaloid Hall of Legend": ["Vocaloid Electro / Pop", "Vocaloid Rock / Band", "Anime J-Pop"],
    "J-Pop Mainstream": ["Anime J-Pop", "J-Rock / Band Pop"],
    "Anime J-Pop": ["J-Pop Mainstream", "Vocaloid Electro / Pop", "J-Rock / Band Pop"],
    "J-Rock / Band Pop": ["J-Pop Mainstream", "Anime J-Pop", "Vocaloid Rock / Band", "Alt / Pop Rock"],
    "K-Pop Idol / Dance": ["K-R&B / Hip-Hop", "K-Ballad / Band / OST", "Dance / Synth Pop"],
    "K-Ballad / Band / OST": ["K-Pop Idol / Dance", "K-R&B / Hip-Hop", "Mandopop Classic"],
    "K-R&B / Hip-Hop": ["K-Pop Idol / Dance", "K-Ballad / Band / OST", "Mainstream Western Pop"],
    "Cantopop Golden Era": ["Mandopop Classic", "Taiwanese / Folk Classic"],
    "Mandopop Classic": ["Cantopop Golden Era", "Taiwanese / Folk Classic"],
    "Taiwanese / Folk Classic": ["Mandopop Classic", "Cantopop Golden Era"],
    "Mainstream Western Pop": ["Dance / Synth Pop", "Alt / Pop Rock"],
    "Dance / Synth Pop": ["Mainstream Western Pop", "K-Pop Idol / Dance", "Alt / Pop Rock"],
    "Alt / Pop Rock": ["Mainstream Western Pop", "Dance / Synth Pop", "J-Rock / Band Pop"],
}

GENRE_DEFAULT_SUBGENRES_MAP: Dict[str, List[str]] = {
    "Vocaloid": ["Vocaloid Electro / Pop", "Vocaloid Hall of Legend", "Vocaloid Rock / Band"],
    "J-Pop": ["J-Pop Mainstream", "Anime J-Pop", "J-Rock / Band Pop"],
    "K-Pop": ["K-Pop Idol / Dance", "K-Ballad / Band / OST", "K-R&B / Hip-Hop"],
    "Chinese Classic": ["Mandopop Classic", "Cantopop Golden Era", "Taiwanese / Folk Classic"],
    "Western Pop": ["Mainstream Western Pop", "Dance / Synth Pop", "Alt / Pop Rock"],
}

TAG_LOOKUP_MAP: Dict[str, Tuple[str, str]] = {}
for _entry in STYLE_TAG_CATALOG:
    _clean_tag = _entry["tag"].lstrip("#").strip().lower()
    _clean_val = _entry["value"].strip().lower()
    _clean_sub = _entry["subtitle"].strip().lower()
    TAG_LOOKUP_MAP[_clean_tag] = (_entry["field"], _entry["value"])
    TAG_LOOKUP_MAP[_clean_val] = (_entry["field"], _entry["value"])
    TAG_LOOKUP_MAP[_clean_sub] = (_entry["field"], _entry["value"])

# Additional convenient shorthand hashtag aliases
TAG_LOOKUP_MAP.update(
    {
        "vocaloid": ("genre", "Vocaloid"),
        "ボカロ": ("genre", "Vocaloid"),
        "ボカロp": ("genre", "Vocaloid"),
        "p主": ("genre", "Vocaloid"),
        "miku": ("genre", "Vocaloid"),
        "初音": ("genre", "Vocaloid"),
        "初音ミク": ("genre", "Vocaloid"),
        "初音未来": ("genre", "Vocaloid"),
        "jpop": ("genre", "J-Pop"),
        "日文": ("genre", "J-Pop"),
        "日語": ("genre", "J-Pop"),
        "kpop": ("genre", "K-Pop"),
        "韓文": ("genre", "K-Pop"),
        "韓語": ("genre", "K-Pop"),
        "western": ("genre", "Western Pop"),
        "歐美": ("genre", "Western Pop"),
        "老歌": ("genre", "Chinese Classic"),
        "華語": ("subgenre", "Mandopop Classic"),
        "粵語": ("subgenre", "Cantopop Golden Era"),
        "台語": ("subgenre", "Taiwanese / Folk Classic"),
        "anime": ("subgenre", "Anime J-Pop"),
        "動漫": ("subgenre", "Anime J-Pop"),
        "jrock": ("subgenre", "J-Rock / Band Pop"),
        "cantopop": ("subgenre", "Cantopop Golden Era"),
        "mandopop": ("subgenre", "Mandopop Classic"),
    }
)

# Bidirectional Producer (P主) <-> Solo / Band / Unit / Romanized alias groups
PRODUCER_ALIAS_GROUPS: List[List[str]] = [
    ["ryo", "ryo (supercell)", "supercell", "egoist"],
    ["kz", "kz (livetune)", "livetune", "livetune+"],
    ["ハチ", "hachi", "米津玄師", "kenshi yonezu"],
    ["ayase", "yoasobi"],
    ["n-buna", "ナブナ", "ヨルシカ", "yorushika"],
    ["バルーン", "balloon", "須田景凪", "keina suda"],
    ["wowaka", "ヲワカ", "ヒトリエ", "hitorie"],
    ["有機酸", "ewe", "神山羊", "yoh kamiyama"],
    ["ツミキ", "tsumiki", "nomelon nolemon", "aooo"],
    ["40mp", "イナメトオル"],
    ["honeyworks", "ハニワ", "chico with honeyworks", "lip×lip"],
    ["まふまふ", "mafumafu", "after the rain"],
    ["そらる", "soraru", "after the rain"],
    ["じん", "自然の敵p", "jin"],
    ["kemu", "堀江晶太", "penguin research"],
    ["キタニタツヤ", "tatsuya kitani", "こんにちは谷田さん", "gemn"],
    ["eve", "いぶ"],
    ["syudou", "しゅどう"],
    ["giga", "ギガ", "giga & teddyloid", "teddyloid"],
    ["reol", "れをる"],
    ["deco*27", "deco27", "デコニーナ"],
    ["ピノキオピー", "pinocchiop"],
    ["みきとp", "mikitop"],
    ["かいりきベア", "kairiki bear"],
    ["kanaria", "カナリア"],
    ["すりぃ", "surii"],
    ["煮ル果実", "nilfruits"],
    ["てにをは", "teniwoha"],
    ["稲葉曇", "inabakumori"],
    ["いよわ", "iyowa"],
    ["orangestar", "蜜柑星p"],
    ["ナユタン星人", "nayutaliean"],
    ["八王子p", "hachiojip"],
    ["cosmo@暴走p", "cosmo"],
    ["aqu3ra", "アクエラ"],
    ["yuigot"],
    ["chinozo", "ちのぞー"],
    ["原口沙輔", "sasuke haraguchi"],
    ["くじら", "whale don't sleep"],
    ["なとり", "natori"],
    ["まらしぃ", "marasy"],
    ["mitchie m"],
    ["傘村トータ", "kasamura tota"],
    ["栗山夕璃", "蜂屋ななし", "van de shop"],
    ["和田たけあき", "くらげp"],
    ["れるりり", "rerulili"],
    ["oster project"],
    ["sasakure.uk", "ササクレuk"],
    ["黒うさp", "whiteroom"],
    ["蝶々p", "一之瀬ユウ"],
    ["みゆはん", "mewhan"],
    ["柊マグネタイト", "hiiragi magnetite"],
    ["柊キライ", "hiiragi kirai"],
    ["miku", "初音ミク", "初音未来", "hatsune miku"],
    ["ika", "ika_mo", "鶴田加茂"],
    ["伊野奏", "inosoo"],
    ["東京真中", "tokyo manaka"],
]

# General J-Pop / Anime / Band bilingual artist aliases (for search & cross-platform artist verification
# without marking them as Vocaloid P主s)
ARTIST_BILINGUAL_ALIAS_GROUPS: List[List[str]] = [
    ["tuki.", "tuki"],
    ["kessoku band", "結束バンド"],
    ["星街すいせい", "hoshimachi suisei"],
    ["藤井風", "fujii kaze"],
    ["official髭男dism", "official hige dandism", "ヒゲダン"],
    ["宇多田ヒカル", "hikaru utada"],
    ["椎名林檎", "sheena ringo"],
    ["大原ゆい子", "yuiko ohara"],
    ["mrs. green apple", "ミセスグリーンアップル"],
    ["king gnu", "キングヌー"],
    ["vaundy", "バウンディ"],
    ["ado", "アド"],
    ["아일릿", "illit"],
    ["검정치마", "the black skirts"],
]

# Cross-language Anime / Game / Collaboration theme synonym groups
THEME_SYNONYM_GROUPS: List[List[str]] = [
    ["寶可夢", "神奇寶貝", "ポケモン", "ポケットモンスター", "ポケミク", "project voltage", "pokemon"],
    ["超時空輝夜姬", "輝夜姬", "超輝夜姬", "超かぐや姫", "かぐや姫", "cosmic princess kaguya", "cpk!", "かぐや様は告らせたい", "かぐや様"],
    ["崩壞星穹鐵道", "星穹鐵道", "崩壊：スターレイル", "崩壊スターレイル", "スターレイル", "honkai: star rail", "honkai star rail"],
    ["回憶", "メモリ", "memory"],
    ["世界計畫", "プロセカ", "プロジェクトセカイ", "project sekai"],
    ["鏈鋸人", "チェンソーマン", "chainsaw man"],
    ["咒術迴戰", "呪術廻戦", "jujutsu kaisen"],
    ["我推的孩子", "推しの子", "oshi no ko"],
    ["葬送的芙莉蓮", "葬送のフリーレン", "frieren"],
    ["魔法使之夜", "魔法使いの夜", "witch on the holy night"],
    ["罪惡王冠", "ギルティクラウン", "guilty crown"],
    ["化物語", "物語シリーズ", "monogatari"],
]

SEARCH_EXPANSION_MAP: Dict[str, List[str]] = {}
for _grp in PRODUCER_ALIAS_GROUPS + ARTIST_BILINGUAL_ALIAS_GROUPS + THEME_SYNONYM_GROUPS:
    _norm_grp = [x.strip().lower() for x in _grp if x.strip()]
    for _term in _norm_grp:
        existing = SEARCH_EXPANSION_MAP.setdefault(_term, [])
        for _peer in _norm_grp:
            if _peer not in existing:
                existing.append(_peer)

QUERY_CONNECTOR_RE = re.compile(
    r"(?:\s+|[、，,／/|｜&＆×✕【】「」『』（）()：:♪]+|(?<=[\w\u3040-\u9fff])(?:與|和|跟|及)(?=[\w\u3040-\u9fff]))"
)
QUERY_IGNORE_STOPWORDS = {"feat", "feat.", "ft", "ft.", "が", "の", "を", "に"}
QUERY_DESCRIPTIVE_SUFFIX_RE = re.compile(
    r"(動漫合作曲|遊戲合作曲|合作歌曲|合作曲|動漫主題曲|主題曲|片頭曲|片尾曲|插入曲|劇中歌|個人作曲|個人曲|提供曲|的歌曲|的歌)$"
)
SHORT_ASCII_TOKEN_RE = re.compile(r"^[a-z0-9*+-]{1,4}$", re.IGNORECASE)


def tokenize_and_expand_query(cleaned_query: str) -> List[List[str]]:
    """
    Split a free-text query (e.g. 'Kz與寶可夢合作曲', 'Ryo 超時空輝夜姬', '回憶 / 東京真中 feat. 初音未来')
    into normalized token groups, where each token group is expanded with P主 aliases
    and JP/ZH/EN collaboration synonyms.
    """
    raw = (cleaned_query or "").strip()
    if not raw:
        return []

    raw_low = raw.lower()
    if raw_low in SEARCH_EXPANSION_MAP:
        return [SEARCH_EXPANSION_MAP[raw_low]]

    parts = [p.strip() for p in QUERY_CONNECTOR_RE.split(raw) if p and p.strip()]
    tokens: List[str] = []
    for p in parts:
        if p.lower() in QUERY_IGNORE_STOPWORDS:
            continue
        stripped = QUERY_DESCRIPTIVE_SUFFIX_RE.sub("", p).strip()
        if stripped and stripped.lower() not in QUERY_IGNORE_STOPWORDS:
            tokens.append(stripped)
        elif len(parts) == 1:
            tokens.append(p)

    expanded_groups: List[List[str]] = []
    for tok in tokens:
        t_low = tok.lower()
        variants: List[str] = [t_low]
        if t_low in SEARCH_EXPANSION_MAP:
            for v in SEARCH_EXPANSION_MAP[t_low]:
                if v not in variants:
                    variants.append(v)
        expanded_groups.append(variants)
    return expanded_groups


def parse_hashtags_and_text(raw_query: str) -> Tuple[List[str], str]:
    """
    Extract `#tag` tokens (supporting spaces inside known tags or single-token `#tags`)
    and return `(tag_tokens, remaining_free_text)`.
    """
    if not raw_query or "#" not in raw_query:
        return [], (raw_query or "").strip()

    # Check longest known multi-word tags first (e.g. `#Western Pop`, `#Cantopop Golden Era`)
    working = raw_query
    extracted_tags: List[str] = []
    known_sorted = sorted(TAG_LOOKUP_MAP.keys(), key=len, reverse=True)
    for k in known_sorted:
        if " " in k:
            pattern = re.compile(r"#" + re.escape(k) + r"(?=\s|$|#)", re.IGNORECASE)
            if pattern.search(working):
                extracted_tags.append(k)
                working = pattern.sub(" ", working)

    # Extract standard single-token `#tags`
    for match in re.finditer(r"#([^\s#]+)", working):
        extracted_tags.append(match.group(1).strip())
    remaining = re.sub(r"#[^\s#]+", " ", working)
    remaining = re.sub(r"\s+", " ", remaining).strip()
    return extracted_tags, remaining

# Exact specification noise patterns (-40 penalty) + extended multi-language derivative / cover / instrumental patterns
SPEC_NOISE_PATTERNS = ["cover", "remix", "playlist", "reaction", "karaoke"]
EXTENDED_NOISE_PATTERNS = [
    "sped up",
    "slowed",
    "reverb",
    "8d audio",
    "nightcore",
    "8-bit",
    "ai cover",
    "instrumental",
    "off vocal",
    "music box",
    "piano ver",
    "piano version",
    "orchestra cover",
    "lofi",
    "lo-fi",
    "bootleg",
    "tribute",
    "歌ってみた",
    "弾いてみた",
    "翻唱",
    "二創",
    "二次創作",
    "鋼琴編曲",
    "鋼琴版",
    "演奏版",
    "純音樂",
    "伴奏",
    "饒舌版",
    "惡搞",
    "鬼畜",
    "同人",
    "オルゴール",
    "カラオケ",
    "オフボーカル",
]
ALL_NOISE_PATTERNS = SPEC_NOISE_PATTERNS + [
    kw for kw in EXTENDED_NOISE_PATTERNS if kw not in SPEC_NOISE_PATTERNS
]

# Multi-language Derivative / Utaite / Doujin / Cover-Channel / Instrumental Detection
DERIVATIVE_TITLE_OR_TAG_RE = re.compile(
    r"(?:"
    r"歌ってみた|弾いてみた|叩いてみた|踊ってみた|翻唱|二創|二次創作|同人|改編版|饒舌版|惡搞|鬼畜|空耳|合唱版|"
    r"歌唱カバー|[\(\[（【]\s*カバー\s*[\)\]）】]|"
    r"\bcovered\s+by\b|(?<![a-z])cover(?![a-z])|\btribute\s+to\b|\bin\s+the\s+style\s+of\b|\bparody\b|"
    r"(?<![a-z])(?:instrumental|off\s*vocal|karaoke|sped\s*up|slowed|nightcore|8d\s*audio|8-?bit|chiptune|reaction)(?![a-z])|"
    r"カラオケ|オフボーカル|伴奏|純音樂|演奏版|鋼琴編曲|鋼琴版|吉他版|管弦樂版|八音盒|音樂盒|オルゴール|"
    r"[\(\[（【][^)\]）】]*(?:piano|guitar|orchestra|violin|cello|lofi|lo-fi|music\s*box|arrange|アレンジ)[^)\]）】]*[\)\]）】]|"
    r"[\(\[（【]\s*から\s*[\"“”'『「]|"
    r"[\(\[（【]\s*(?:動畫|アニメ)\s*[《「『]"
    r")",
    re.IGNORECASE,
)

ANIME_GAME_COVER_LICENSE_FROM_RE = re.compile(
    r"[\(\[（【-]\s*from\s+[\"“”'『「]([^\"“”'』」]+)[\"“”'』」]",
    re.IGNORECASE,
)

ANIME_GAME_IP_KEYWORDS_RE = re.compile(
    r"(?:jobless\s*reincarnation|mushoku\s*tensei|bocchi\s*the\s*rock|jujutsu\s*kaisen|"
    r"demon\s*slayer|kimetsu\s*no\s*yaiba|attack\s*on\s*titan|shingeki\s*no\s*kyojin|"
    r"chainsaw\s*man|oshi\s*no\s*ko|frieren|one\s*piece|naruto|bleach|spy\s*x\s*family|"
    r"blue\s*lock|my\s*hero\s*academia|tokyo\s*ghoul|sword\s*art\s*online|evangelion|"
    r"your\s*name|suzume|genshin|honkai|star\s*rail|blue\s*archive|cyberpunk|"
    r"無職転生|無職轉生|孤獨搖滾|ぼっち・ざ・ろっく|呪術廻戦|鬼滅の刃|進撃の巨人|チェンソーマン|推しの子|フリーレン)",
    re.IGNORECASE,
)

KNOWN_DERIVATIVE_ARTIST_OR_LABEL_RE = re.compile(
    r"(?:"
    r"halcyon\s*music|vmak\s*music|richmond\s*tang|yash\s*garg|one\s*project|lmr\s*covers|"
    r"popdan|蛋黃|雙笙|双笙|fonzi\s*m|animenz|pan\s*piano|ru'?s\s*piano|slsmusic|"
    r"miura\s*jam|pellek|amalee|leeandlie|samuel\s*kim|kijugo|r3\s*music\s*box|lofi\s*geek|"
    r"rifti\s*beats|peaceful\s*piano|relaxing\s*piano|piano\s*solo|pianorama|bgm\s*background\s*music|"
    r"sleep\s*music|カラオケ歌っちゃ王|kobasolo|コバソロ|オルゴール|music\s*box|karaoke|\bcovers?\b|tribute|歌い手|翻唱"
    r")",
    re.IGNORECASE,
)

EXACT_ANIME_IP_BOOTLEG_TITLE_RE = re.compile(
    r"^(?:"
    r"bocchi\s*the\s*rock!?|ぼっち・ざ・ろっく[！!]?|"
    r"mushoku\s*tensei|jobless\s*reincarnation|無職転生|無職轉生|"
    r"jujutsu\s*kaisen|呪術廻戦|demon\s*slayer|鬼滅の刃|"
    r"chainsaw\s*man|チェンソーマン|oshi\s*no\s*ko|推しの子|"
    r"attack\s*on\s*titan|進撃の巨人|frieren|葬送のフリーレン"
    r")(?:\s*[\(\[（【]\s*(?:feat\.?|ft\.?)[^)\]）】]+[\)\]）】])?$",
    re.IGNORECASE,
)

RECOGNIZED_RECORD_LABEL_RE = re.compile(
    r"(?:"
    r"toho|aniplex|sony|sacra\s*music|kioon|epic\s*records|sme\b|universal\s*music|virgin\s*music|"
    r"emi\b|polydor|warner|atlantic|parlophone|pony\s*canyon|lantis|bandai\s*namco|sunrise\s*music|"
    r"avex|cutting\s*edge|rhythm\s*zone|king\s*record|evil\s*line|starchild|victor|jvckenwood|"
    r"flying\s*dog|flyingdog|kadokawa|media\s*factory|toy'?s\s*factory|vap\b|nbcuniversal|"
    r"bushiroad|columbia|nippon\s*columbia|teichiku|crown|for\s*life|amuse|a-sketch|hip\s*land|"
    r"space\s*shower|b-zone|being|zetima|up-front|johnny|starto|ldh\b|bmsg\b|lastrum|uk\.project|"
    r"p-vine|rambling|tokuma|yoshimoto|stardust|horipro|solid|trio|ultra-vybe|fujipacific|"
    r"hybe|bighit|ador\b|source\s*music|pledis|koz\b|belift\s*lab|sm\s*entertainment|jyp\b|"
    r"yg\s*entertainment|yg\s*plus|theblacklabel|kakao|stone\s*music|genie\s*music|dreamus|"
    r"starship|cube\b|fantagio|rbw\b|kq\b|wakeone|edam|p\s*nation|aomg|brand\s*new\s*music|antenna|"
    r"滾石|rock\s*records|華研|him\s*international|相信音樂|b'?in\s*music|杰威爾|jvr\b|"
    r"福茂|linfair|豐華|forward\s*music|英皇|eeg\b|寰亞|media\s*asia|金牌大風|gold\s*typhoon|"
    r"寶麗金|polygram|新藝寶|cinepoly|華納|環球|索尼|新力|百代|種子音樂|亞神|何樂|"
    r"月面着陸計画|株式会社|合同会社|有限会社|音楽出版|レコード|エンタテインメント|エンターテインメント|ミュージック|"
    r"under\s*license\s*to|licensed\s*by|distributed\s*by|"
    r"crypton|karl|inc\.|co\.,?\s*ltd\.?|limited|records\b|entertainment\b|music\s*labels?\b|publishing\b|corp\.?"
    r")",
    re.IGNORECASE,
)

DIY_DISTRIBUTOR_OR_MEME_LABEL_RE = re.compile(
    r"(?:distrokid|soundrop|tunecore|routenote|cd\s*baby|amuse\.io|landr|symphonic|ditto\s*music|"
    r"lmr\s*covers|\bcovers\b|敲破蛋壳|讯飞音乐|万象凡音)",
    re.IGNORECASE,
)


def channel_matches_artist(channel_name: str, artist_name: str) -> bool:
    """
    Check whether a YouTube / streaming channel name belongs to the canonical artist
    (e.g. `tuki.(15)` or `tuki.(17)` or `tuki. - Topic` for `TUKI.`; `YOASOBI` / `Ayase / YOASOBI`
    for `YOASOBI`; `結束バンド` for `kessoku band`), supporting remade/new official MVs on artist channels.
    """
    ch_raw = (channel_name or "").strip()
    art_raw = (artist_name or "").strip()
    if not ch_raw or not art_raw:
        return False
    if ch_raw.startswith("℗") or ch_raw.startswith("©"):
        return False

    # Strip common YouTube official channel suffixes like `(15)`, `- Topic`, `Official YouTube Channel`, `Ch.`
    ch_clean = re.sub(r"[\(\[（【]\s*\d{1,3}\s*[\)\]）】]", "", ch_raw)
    ch_clean = re.sub(
        r"(?:\s*-\s*topic|\s*official\s*(?:youtube\s*)?(?:channel|music)?|\s*youtube\s*channel|\s*ch\.?|\s*vevo)$",
        "",
        ch_clean,
        flags=re.IGNORECASE,
    ).strip()

    def _compact(s: str) -> str:
        return re.sub(r"[\W_]+", "", s.lower())

    norm_ch = _compact(ch_clean)
    if len(norm_ch) < 2:
        return False

    candidate_aliases = {art_raw.lower(), art_raw.rstrip(".").lower()}
    for key in list(candidate_aliases):
        for expanded in SEARCH_EXPANSION_MAP.get(key, []):
            candidate_aliases.add(expanded)

    for alias in candidate_aliases:
        norm_al = _compact(alias)
        if len(norm_al) < 2:
            continue
        if norm_ch == norm_al:
            return True
        if len(norm_al) >= 4 and (norm_al in norm_ch or norm_ch in norm_al):
            return True
    return False


def classify_track_authenticity(
    *,
    title: str,
    artist_name: str = "",
    album_title: str = "",
    version_tag: str = "",
    channel_name: str = "",
    copyright_text: str = "",
    publisher_hint: str = "",
    is_known_vocaloid_producer: bool = False,
) -> Dict[str, Any]:
    """
    Authoritative Official vs. Derivative / Cover / Utaite / Instrumental Classifier:
    Returns:
      - `is_official_release` (bool): False for covers, utaite/doujin singers, piano/orchestra/music-box
        arrangements, instrumentals, karaoke, meme parodies, and third-party `(From "...")` cover licenses.
      - `is_verified_label` (bool): True when backed by a recognized record label, a dedicated non-DIY
        artist imprint (e.g. `℗ 月面着陸計画`), a verified official / artist-owned channel (including
        official remade/acoustic MVs on `tuki.(15)` / `THE FIRST TAKE`), or an established Vocaloid P主.
      - `derivative_category` (Optional[str]): `"instrumental"` | `"cover_or_derivative"` | None
      - `suggested_version_tag` (str): Accurate Traditional Chinese / canonical version label.
    """
    t_str = (title or "").strip()
    art_str = (artist_name or "").strip()
    alb_str = (album_title or "").strip()
    ver_str = (version_tag or "").strip()
    ch_str = (channel_name or "").strip()
    copy_str = (copyright_text or "").strip()
    pub_str = (publisher_hint or "").strip()
    if not copy_str and (ch_str.startswith("℗") or ch_str.startswith("©")):
        copy_str = ch_str

    # 1. Explicit Instrumental / Karaoke / Backing Track check
    if re.search(
        r"(?:(?<![a-z])(?:instrumental|off\s*vocal|karaoke)(?![a-z])|カラオケ|オフボーカル|伴奏|純音樂)",
        f"{t_str} {ver_str}",
        re.IGNORECASE,
    ):
        return {
            "is_official_release": False,
            "is_verified_label": False,
            "derivative_category": "instrumental",
            "suggested_version_tag": "伴奏 / Instrumental",
        }

    # 2. Explicit Derivative / Cover / Piano-Orchestra-MusicBox / Parody in Title, Version, Artist, or Copyright
    has_bootleg_in_title = bool(re.search(r"\bbootleg\b", t_str, re.IGNORECASE))
    has_derivative_title = bool(DERIVATIVE_TITLE_OR_TAG_RE.search(f"{t_str} {ver_str}"))
    has_derivative_album = bool(
        re.search(
            r"(?:クラシカルアレンジ|plays\s+Vocaloid\s+Instrumental|オルゴール|Music\s*Box\s*Cover|"
            r"歌ってみた|翻唱|二創|鋼琴編曲|animesong\s*cover|[\(\[（【]\s*から\s*[\"“”'])",
            alb_str,
            re.IGNORECASE,
        )
    )
    has_derivative_artist_or_copy = bool(
        KNOWN_DERIVATIVE_ARTIST_OR_LABEL_RE.search(art_str)
        or KNOWN_DERIVATIVE_ARTIST_OR_LABEL_RE.search(copy_str)
        or KNOWN_DERIVATIVE_ARTIST_OR_LABEL_RE.search(ch_str)
    )

    # 3. Check `℗` Copyright self-published status vs recognized record labels & dedicated artist imprints
    cleaned_copy_owner = re.sub(r"^[℗©(P)(C)\s0-9\-/.,]+", "", copy_str, flags=re.IGNORECASE).strip()
    norm_copy_owner = re.sub(r"[\W_]+", "", cleaned_copy_owner.lower())
    norm_artist = re.sub(r"[\W_]+", "", art_str.lower())

    is_diy_label = bool(DIY_DISTRIBUTOR_OR_MEME_LABEL_RE.search(copy_str))
    is_self_copyrighted = bool(
        norm_copy_owner
        and norm_artist
        and (
            norm_copy_owner == norm_artist
            or (len(norm_artist) >= 4 and norm_copy_owner in norm_artist)
            or (len(norm_copy_owner) >= 4 and norm_artist in norm_copy_owner)
        )
    )
    has_corporate_label = bool(
        copy_str
        and RECOGNIZED_RECORD_LABEL_RE.search(copy_str)
        and not is_diy_label
        and not has_derivative_artist_or_copy
    )
    # Dedicated non-DIY record/project imprint distinct from the artist's raw personal handle
    # (e.g. `℗ 2025 月面着陸計画` for `tuki.`, `℗ SOLID/TRIO`, `℗ BELIFT LAB`)
    has_dedicated_imprint = bool(
        norm_copy_owner
        and len(norm_copy_owner) >= 2
        and not is_self_copyrighted
        and not is_diy_label
        and not has_derivative_artist_or_copy
    )

    # 4. Third-party `(From "<Anime/Game>")` cover-licensing & pure Anime-IP-title bootleg check
    m_from = ANIME_GAME_COVER_LICENSE_FROM_RE.search(f"{t_str} {alb_str}")
    is_licensed_cover_from = False
    if m_from:
        from_work = m_from.group(1)
        if is_self_copyrighted or is_diy_label:
            is_licensed_cover_from = True
        elif ANIME_GAME_IP_KEYWORDS_RE.search(from_work) and not has_corporate_label:
            is_licensed_cover_from = True

    is_anime_ip_title_bootleg = bool(
        EXACT_ANIME_IP_BOOTLEG_TITLE_RE.match(t_str) and not has_corporate_label
    )

    if (
        has_bootleg_in_title
        or has_derivative_title
        or has_derivative_album
        or has_derivative_artist_or_copy
        or is_licensed_cover_from
        or is_anime_ip_title_bootleg
        or (is_diy_label and not is_known_vocaloid_producer)
    ):
        return {
            "is_official_release": False,
            "is_verified_label": False,
            "derivative_category": "cover_or_derivative",
            "suggested_version_tag": "二創 / 翻唱音源",
        }

    # 5. Determine verified official channel / label / artist-owned MV channel status
    ch_low = f"{ch_str} {pub_str}".lower()
    is_artist_own_channel = channel_matches_artist(ch_str, art_str) or (
        "the first take" in ch_low and bool(norm_artist)
    )
    has_verified_channel_signal = (
        has_corporate_label
        or has_dedicated_imprint
        or is_known_vocaloid_producer
        or is_artist_own_channel
        or (
            not copy_str
            and not is_self_copyrighted
            and (" - topic" in ch_low or "official" in ch_low or "vevo" in ch_low)
        )
    )
    if (
        is_self_copyrighted
        and not is_known_vocaloid_producer
        and not has_corporate_label
        and not is_artist_own_channel
    ):
        has_verified_channel_signal = False

    return {
        "is_official_release": True,
        "is_verified_label": has_verified_channel_signal,
        "derivative_category": None,
        "suggested_version_tag": ver_str or "Official Studio Master",
    }


def calculate_heuristic_trust_score(
    title: str,
    channel_name: str = "",
    is_verified_or_topic: bool = False,
    view_count: int = 0,
    query: str = "",
) -> Dict[str, Any]:
    """
    Core Specification Heuristic Trust Scoring:
    - Bonus for verified official artist channel / Topic channel: +50
    - Bonus for high view/stream counts: +20 * log10(views)
    - Penalty if title contains noise patterns ['cover', 'remix', 'playlist', 'reaction', 'karaoke'] (and bootleg modifiers): -40
    """
    score = 0.0
    channel_lower = (channel_name or "").lower()
    is_topic_or_verified = (
        is_verified_or_topic
        or " - topic" in channel_lower
        or "official" in channel_lower
        or "vevo" in channel_lower
    )

    verified_bonus = 50.0 if is_topic_or_verified else 0.0
    score += verified_bonus

    safe_views = max(1, int(view_count or 1))
    view_bonus = 20.0 * math.log10(safe_views)
    score += view_bonus

    title_lower = (title or "").lower()
    query_lower = (query or "").lower()
    matched_noise: List[str] = []
    penalty = 0.0

    for pattern in ALL_NOISE_PATTERNS:
        if pattern in title_lower and pattern not in query_lower:
            matched_noise.append(pattern)

    if matched_noise:
        # Apply -40 per specification for noise pattern match
        penalty = 40.0 * len(matched_noise)
        score -= penalty

    return {
        "raw_heuristic_score": round(score, 2),
        "verified_channel_bonus": verified_bonus,
        "view_count_bonus": round(view_bonus, 2),
        "noise_penalty": penalty,
        "penalties_applied": matched_noise,
        "is_topic_or_verified": is_topic_or_verified,
    }


class DisambiguationService:
    """
    Audio Stream Disambiguation Engine with Crowd Wisdom Trust Metrics.
    - Simultaneous async querying across Spotify & YouTube Music search endpoints/catalog.
    - Applies specification heuristic trust scoring (+50 verified/Topic channel, +20*log10(views), -40 noise patterns)
      alongside Bayesian Wilson Lower Bound confidence interval for normalized UI display.
    """

    @staticmethod
    def wilson_lower_bound(upvotes: int, downvotes: int, z: float = 1.96) -> float:
        """Compute 95% confidence Wilson score lower bound."""
        n = upvotes + downvotes
        if n <= 0:
            return 0.5
        p_hat = upvotes / n
        z2 = z * z
        numerator = (
            p_hat
            + z2 / (2 * n)
            - z * math.sqrt((p_hat * (1 - p_hat) + z2 / (4 * n)) / n)
        )
        denominator = 1 + z2 / n
        return max(0.0, min(1.0, numerator / denominator))

    @classmethod
    def compute_disambiguation_metrics(
        cls,
        track: Track,
        query: str = "",
        expected_duration_sec: int = 210,
    ) -> Dict[str, Any]:
        """
        Calculate both the Specification Heuristic Trust Score (+50 / +20*log10(views) / -40)
        and normalized [0.05..0.99] composite trust score for the UI badge.
        """
        loaded_artist = track.__dict__.get("artist")
        loaded_album = track.__dict__.get("album")
        pubs = track.platform_publishers or {}
        itunes_pub_name = str((pubs.get("itunes") or {}).get("publisher_name") or "")
        spotify_pub_name = str((pubs.get("spotify") or {}).get("publisher_name") or "")
        auth_check = classify_track_authenticity(
            title=track.title or "",
            artist_name=loaded_artist.name if loaded_artist else "",
            album_title=loaded_album.title if loaded_album else "",
            version_tag=track.version_tag or "",
            channel_name=track.channel_name or "",
            copyright_text=str(pubs.get("copyright") or ""),
            publisher_hint=f"{itunes_pub_name} {spotify_pub_name}".strip(),
            is_known_vocaloid_producer=bool(
                track.genre == "Vocaloid" or pubs.get("producer_credit")
            ),
        )
        effective_official = bool(track.is_official_release and auth_check["is_official_release"])
        effective_verified = bool(
            effective_official and auth_check["is_verified_label"]
        )

        heuristic = calculate_heuristic_trust_score(
            title=f"{track.title} {track.version_tag}",
            channel_name=track.channel_name or "" if effective_verified else "",
            is_verified_or_topic=effective_verified,
            view_count=track.view_count or (track.crowd_upvotes * 5000),
            query=query,
        )
        if not auth_check["is_official_release"] and heuristic["noise_penalty"] == 0:
            # Apply -40 derivative penalty even for non-keyword cover channels (e.g. LMR Covers / self-published anime cover)
            heuristic["noise_penalty"] = 40.0
            heuristic["raw_heuristic_score"] = round(heuristic["raw_heuristic_score"] - 40.0, 2)
            heuristic["penalties_applied"] = [*heuristic["penalties_applied"], "derivative_or_cover"]

        wilson = cls.wilson_lower_bound(track.crowd_upvotes, track.crowd_downvotes)
        completion = max(0.0, min(1.0, track.completion_rate))
        duration_diff = abs(track.duration_seconds - expected_duration_sec)
        duration_fidelity = max(0.0, 1.0 - (duration_diff / 180.0))

        # Normalize heuristic score (typical official master with 5M views is ~50 + 134 = 184)
        normalized_heuristic = max(0.0, min(1.0, heuristic["raw_heuristic_score"] / 195.0))
        composite_score = round(
            max(
                0.05,
                min(
                    0.99,
                    0.55 * normalized_heuristic + 0.30 * wilson + 0.15 * completion,
                ),
            ),
            4,
        )

        if not effective_official:
            badge = "Derivative / Cover Stream"
        elif effective_verified and (
            heuristic["raw_heuristic_score"] >= 130 or heuristic["noise_penalty"] == 0
        ):
            badge = "Canonical Studio Master"
        elif heuristic["raw_heuristic_score"] >= 80 and heuristic["noise_penalty"] == 0:
            badge = "Crowd Verified Variant"
        elif heuristic["raw_heuristic_score"] >= 95:
            badge = "Crowd Verified Variant"
        else:
            badge = "Low-Trust / Unverified Stream"

        return {
            "crowd_trust_score": heuristic["raw_heuristic_score"],
            "composite_trust_score": composite_score,
            "verified_channel_bonus": heuristic["verified_channel_bonus"],
            "view_count_bonus": heuristic["view_count_bonus"],
            "noise_penalty": heuristic["noise_penalty"],
            "wilson_lower_bound": round(wilson, 4),
            "completion_rate": round(completion, 4),
            "duration_fidelity": round(duration_fidelity, 4),
            "is_official_release": effective_official,
            "channel_verified": effective_verified,
            "view_count": track.view_count,
            "crowd_upvotes": track.crowd_upvotes,
            "crowd_downvotes": track.crowd_downvotes,
            "penalties_applied": heuristic["penalties_applied"],
            "trust_badge": badge,
        }

    @staticmethod
    def _build_single_variant_clause(variant: str):
        v = variant.strip()[:120]
        like_pat = f"%{escape_sql_like(v)}%"
        producer_blob_col = Track.platform_publishers["producer_credit"]["search_blob"].astext
        producer_key_col = Track.platform_publishers["producer_credit"]["producer_key"].astext

        if SHORT_ASCII_TOKEN_RE.match(v):
            # Word-bounded regex so short P主 names like 'ryo' or 'kz' never match unrelated 'Ryoko Hirosue'
            escaped = re.escape(v)
            boundary_rx = f"(^|[^a-z0-9]){escaped}($|[^a-z0-9])"
            return or_(
                Artist.name.op("~*")(boundary_rx),
                Track.title.op("~*")(boundary_rx),
                Album.title.op("~*")(boundary_rx),
                Track.version_tag.op("~*")(boundary_rx),
                func.lower(func.coalesce(producer_key_col, "")) == v.lower(),
                func.coalesce(producer_blob_col, "").op("~*")(boundary_rx),
            )

        return or_(
            Track.title.ilike(like_pat, escape="\\"),
            Artist.name.ilike(like_pat, escape="\\"),
            Album.title.ilike(like_pat, escape="\\"),
            Track.genre.ilike(like_pat, escape="\\"),
            Track.subgenre.ilike(like_pat, escape="\\"),
            Track.version_tag.ilike(like_pat, escape="\\"),
            Track.channel_name.ilike(like_pat, escape="\\"),
            func.coalesce(producer_blob_col, "").ilike(like_pat, escape="\\"),
        )

    @classmethod
    def _apply_tag_and_text_filters(
        cls,
        stmt,
        tag_tokens: List[str],
        cleaned_query: str,
        artist_id: Optional[uuid.UUID] = None,
        include_producer_works: bool = False,
    ):
        # Detect whether `#Vocaloid` (or Vocaloid P主 tag) is active with a P主 filter/search:
        # Per user spec: inside `#Vocaloid`, searching/selecting a P主 automatically encompasses
        # that P主's personal-name & collaboration J-Pop works (e.g. #Vocaloid -> Ryo -> 超時空輝夜姬).
        has_vocaloid_genre_tag = any(
            TAG_LOOKUP_MAP.get(rt.strip().lower()) == ("genre", "Vocaloid")
            for rt in tag_tokens
        )
        vocaloid_with_producer_scope = has_vocaloid_genre_tag and (
            artist_id is not None or bool(cleaned_query) or include_producer_works
        )

        if artist_id is not None:
            if include_producer_works or has_vocaloid_genre_tag:
                aid_str = str(artist_id)
                stmt = stmt.where(
                    or_(
                        Track.artist_id == artist_id,
                        Track.platform_publishers["producer_credit"]["producer_artist_id"].astext == aid_str,
                        Track.platform_publishers["secondary_producer_ids"].contains([aid_str]),
                    )
                )
            else:
                stmt = stmt.where(Track.artist_id == artist_id)

        for raw_tag in tag_tokens:
            mapped = TAG_LOOKUP_MAP.get(raw_tag.strip().lower())
            if mapped:
                field_name, exact_val = mapped
                if field_name == "genre":
                    if exact_val == "Vocaloid" and vocaloid_with_producer_scope:
                        stmt = stmt.where(
                            or_(
                                Track.genre == "Vocaloid",
                                and_(
                                    Track.genre == "J-Pop",
                                    or_(
                                        Track.platform_publishers.has_key("producer_credit"),
                                        Track.artist_id == artist_id if artist_id is not None else False,
                                    ),
                                ),
                            )
                        )
                    else:
                        stmt = stmt.where(Track.genre == exact_val)
                else:
                    stmt = stmt.where(Track.subgenre == exact_val)
            else:
                stmt = stmt.where(cls._build_single_variant_clause(raw_tag.strip()))

        if cleaned_query and artist_id is None:
            token_groups = tokenize_and_expand_query(cleaned_query)
            for variants in token_groups:
                stmt = stmt.where(or_(*(cls._build_single_variant_clause(v) for v in variants)))
        return stmt

    @staticmethod
    def _apply_sql_sort_order(stmt, sort_by: str):
        if sort_by == "newest":
            return stmt.order_by(
                Track.release_year.desc().nulls_last(),
                Track.crowd_trust_score.desc(),
                Track.view_count.desc(),
            )
        if sort_by == "oldest":
            return stmt.order_by(
                Track.release_year.asc().nulls_last(),
                Track.crowd_trust_score.desc(),
                Track.view_count.desc(),
            )
        return stmt.order_by(Track.crowd_trust_score.desc(), Track.view_count.desc())

    @classmethod
    async def _query_spotify_candidates(
        cls,
        tag_tokens: List[str],
        cleaned_query: str,
        limit: int,
        artist_id: Optional[uuid.UUID] = None,
        include_producer_works: bool = False,
        sort_by: str = "popular",
    ) -> List[Track]:
        async with AsyncSessionLocal() as session:
            stmt = (
                select(Track)
                .join(Artist, Track.artist_id == Artist.id)
                .join(Album, Track.album_id == Album.id)
                .options(selectinload(Track.artist), selectinload(Track.album))
                .where(Track.spotify_id.is_not(None))
            )
            stmt = cls._apply_tag_and_text_filters(
                stmt, tag_tokens, cleaned_query, artist_id, include_producer_works
            )
            stmt = cls._apply_sql_sort_order(stmt, sort_by).limit(limit)
            res = await session.execute(stmt)
            return list(res.scalars().all())

    @classmethod
    async def _query_youtube_music_candidates(
        cls,
        tag_tokens: List[str],
        cleaned_query: str,
        limit: int,
        artist_id: Optional[uuid.UUID] = None,
        include_producer_works: bool = False,
        sort_by: str = "popular",
    ) -> List[Track]:
        async with AsyncSessionLocal() as session:
            stmt = (
                select(Track)
                .join(Artist, Track.artist_id == Artist.id)
                .join(Album, Track.album_id == Album.id)
                .options(selectinload(Track.artist), selectinload(Track.album))
                .where(
                    or_(
                        Track.youtube_video_id.is_not(None),
                        Track.platform_links_cache.is_not(None),
                    )
                )
            )
            stmt = cls._apply_tag_and_text_filters(
                stmt, tag_tokens, cleaned_query, artist_id, include_producer_works
            )
            stmt = cls._apply_sql_sort_order(stmt, sort_by).limit(limit)
            res = await session.execute(stmt)
            return list(res.scalars().all())

    @classmethod
    async def _query_affinity_candidates(
        cls,
        preferred_subgenres: List[str],
        preferred_genres: List[str],
        limit: int,
        sort_by: str = "popular",
    ) -> List[Track]:
        """
        Fetch official tracks matching the user's liked/searched/browsed subgenres & similar genres
        so even smaller genre catalogs (e.g. K-Pop, Chinese Classic, Western Pop) are guaranteed
        to surface at the top of the personalized main page.
        """
        if not preferred_subgenres and not preferred_genres:
            return []

        async with AsyncSessionLocal() as session:
            conds = []
            if preferred_subgenres:
                conds.append(Track.subgenre.in_(preferred_subgenres))
            if preferred_genres:
                conds.append(Track.genre.in_(preferred_genres))

            stmt = (
                select(Track)
                .join(Artist, Track.artist_id == Artist.id)
                .join(Album, Track.album_id == Album.id)
                .options(selectinload(Track.artist), selectinload(Track.album))
                .where(
                    Track.is_official_release.is_(True),
                    or_(*conds),
                )
            )
            stmt = cls._apply_sql_sort_order(stmt, sort_by).limit(limit)
            res = await session.execute(stmt)
            return list(res.scalars().all())

    @classmethod
    async def record_user_search_signal(
        cls,
        db: AsyncSession,
        user_id: uuid.UUID,
        top_track_id: uuid.UUID,
        raw_query: str,
    ) -> None:
        """
        Record or refresh a compact `action='search'` entry in `UserHistory` so recent user searches
        immediately contribute to main-page similar-genre recommendations and track prioritization.
        """
        note_str = f"q:{raw_query.strip()[:80]}"
        recent_res = await db.execute(
            select(UserHistory)
            .where(
                UserHistory.user_id == user_id,
                UserHistory.action == "search",
            )
            .order_by(UserHistory.timestamp.desc())
            .limit(10)
        )
        recent_rows = list(recent_res.scalars().all())
        for row in recent_rows:
            if row.note == note_str or row.track_id == top_track_id:
                row.track_id = top_track_id
                row.note = note_str
                row.timestamp = datetime.datetime.now(datetime.timezone.utc)
                await db.commit()
                return

        db.add(
            UserHistory(
                user_id=user_id,
                track_id=top_track_id,
                action="search",
                hierarchy_tier="search",
                dwell_seconds=0.0,
                note=note_str,
            )
        )
        await db.commit()

    @classmethod
    async def compute_user_genre_affinity(
        cls,
        db: AsyncSession,
        user_id: Optional[uuid.UUID],
    ) -> Dict[str, Any]:
        """
        Build a personalized style & similar-genre profile from 3 user signals:
          1. Liked / Playlist-saved songs (`vote:upvote`, `add_playlist`) -> highest weight
          2. Recent searches (`action == 'search'`, including searched `#標籤`) -> high weight
          3. Recent browsing & 15s previews (`view_card`, `preview`, `dwell`) -> medium weight
        Propagates affinity across `SIMILAR_SUBGENRE_MAP` to surface similar-genre options & tracks.
        """
        empty_profile: Dict[str, Any] = {
            "has_signals": False,
            "subgenre_weights": {},
            "genre_weights": {},
            "artist_weights": {},
            "direct_subgenres": set(),
            "downvoted_track_ids": set(),
            "recommended_genres": [],
        }
        if not user_id:
            return empty_profile

        stmt = (
            select(UserHistory, Track)
            .join(Track, UserHistory.track_id == Track.id)
            .where(UserHistory.user_id == user_id)
            .order_by(UserHistory.timestamp.desc())
            .limit(100)
        )
        rows = (await db.execute(stmt)).all()
        if not rows:
            return empty_profile

        subgenre_weights: Dict[str, float] = {}
        genre_weights: Dict[str, float] = {}
        artist_weights: Dict[str, float] = {}
        direct_subgenres: Set[str] = set()
        downvoted_track_ids: Set[str] = set()
        seen_votes: Set[str] = set()

        for idx, (hist, track) in enumerate(rows):
            tid_str = str(track.id)
            decay = max(0.35, 1.0 - idx * 0.012)
            action = (hist.action or "").lower()
            note = hist.note or ""
            sg = track.subgenre or ""
            g = track.genre or ""
            aid_str = str(track.artist_id)

            if note in ("vote:upvote", "vote:downvote"):
                if tid_str in seen_votes:
                    continue
                seen_votes.add(tid_str)
                if note == "vote:downvote":
                    downvoted_track_ids.add(tid_str)
                    artist_weights[aid_str] = artist_weights.get(aid_str, 0.0) - 2.0
                    continue
                base_w = 5.5 * decay
            elif action == "add_playlist":
                base_w = 5.0 * decay
            elif action == "search":
                base_w = 4.0 * decay
                if note.startswith("q:"):
                    q_tags, _ = parse_hashtags_and_text(note[2:])
                    for qt in q_tags:
                        mapped = TAG_LOOKUP_MAP.get(qt.strip().lower())
                        if mapped:
                            m_field, m_val = mapped
                            if m_field == "subgenre":
                                subgenre_weights[m_val] = subgenre_weights.get(m_val, 0.0) + 3.5 * decay
                                direct_subgenres.add(m_val)
                            elif m_field == "genre":
                                genre_weights[m_val] = genre_weights.get(m_val, 0.0) + 3.0 * decay
                                for child_sg in GENRE_DEFAULT_SUBGENRES_MAP.get(m_val, []):
                                    subgenre_weights[child_sg] = (
                                        subgenre_weights.get(child_sg, 0.0) + 1.8 * decay
                                    )
            elif action == "preview":
                base_w = 3.0 * decay
            elif action in ("view_card", "dwell"):
                base_w = 2.2 * decay
            else:
                continue

            if sg:
                subgenre_weights[sg] = subgenre_weights.get(sg, 0.0) + base_w
                direct_subgenres.add(sg)
                for sim_idx, sim_sg in enumerate(SIMILAR_SUBGENRE_MAP.get(sg, [])):
                    sim_factor = 0.48 if sim_idx == 0 else 0.34
                    subgenre_weights[sim_sg] = (
                        subgenre_weights.get(sim_sg, 0.0) + base_w * sim_factor
                    )
            if g:
                genre_weights[g] = genre_weights.get(g, 0.0) + base_w * 0.55
            artist_weights[aid_str] = artist_weights.get(aid_str, 0.0) + base_w * 0.65

        positive_subgenres = [
            (sg_key, score)
            for sg_key, score in sorted(subgenre_weights.items(), key=lambda kv: kv[1], reverse=True)
            if score > 0.5
        ]
        if not positive_subgenres:
            return empty_profile

        # Build up to 6 recommended similar-genre `#標籤` options for the main page
        recommended_genres: List[Dict[str, Any]] = []
        seen_tags: Set[str] = set()

        for sg_val, sg_score in positive_subgenres:
            cat_entry = STYLE_CATALOG_BY_VALUE.get(("subgenre", sg_val))
            if not cat_entry or cat_entry["tag"] in seen_tags:
                continue
            seen_tags.add(cat_entry["tag"])
            is_direct = sg_val in direct_subgenres
            recommended_genres.append(
                {
                    "tag": cat_entry["tag"],
                    "subtitle": cat_entry["subtitle"],
                    "category": cat_entry["category"],
                    "field": cat_entry["field"],
                    "value": cat_entry["value"],
                    "reason": "近期喜愛與探索" if is_direct else "相似曲風推薦",
                    "affinity_score": round(sg_score, 2),
                }
            )
            if len(recommended_genres) >= 6:
                break

        return {
            "has_signals": True,
            "subgenre_weights": subgenre_weights,
            "genre_weights": genre_weights,
            "artist_weights": artist_weights,
            "direct_subgenres": direct_subgenres,
            "downvoted_track_ids": downvoted_track_ids,
            "recommended_genres": recommended_genres,
        }

    @classmethod
    async def disambiguate_search(
        cls,
        db: AsyncSession,
        query: str,
        include_unverified: bool = True,
        limit: int = 80,
        artist_id: Optional[uuid.UUID] = None,
        include_producer_works: bool = False,
        sort_by: str = "popular",
        user_id: Optional[uuid.UUID] = None,
    ) -> Dict[str, Any]:
        """
        Query Spotify and YouTube Music search endpoints simultaneously via `asyncio.gather`,
        supporting `#hashtag` style filtering + P主 alias & composer/tie-in resolution + free-text queries,
        and return canonical track records ordered by `popular` (熱門), `newest` (最新), or `oldest` (最早).
        When on the default main page (`query == ''` and `artist_id is None`), prioritizes tracks from
        the user's liked/searched/browsed genres and similar subgenres at the top of the feed.
        """
        normalized_sort = sort_by if sort_by in ("popular", "newest", "oldest") else "popular"
        tag_tokens, free_text = parse_hashtags_and_text(query)
        cleaned = free_text.strip()
        base_token = re.sub(
            r"\b(official|audio|video|live|sped up|slowed|cover|remix|playlist|reaction|karaoke)\b",
            "",
            cleaned,
            flags=re.IGNORECASE,
        ).strip()
        effective_query = (base_token or cleaned) if cleaned else ""

        is_homepage_default = not tag_tokens and not effective_query and artist_id is None
        affinity = await cls.compute_user_genre_affinity(db=db, user_id=user_id)
        has_personal_affinity = is_homepage_default and bool(affinity.get("has_signals"))

        top_aff_subgenres: List[str] = []
        top_aff_genres: List[str] = []
        if has_personal_affinity:
            top_aff_subgenres = [
                sg
                for sg, _ in sorted(
                    affinity["subgenre_weights"].items(), key=lambda kv: kv[1], reverse=True
                )[:6]
            ]
            top_aff_genres = [
                g
                for g, _ in sorted(
                    affinity["genre_weights"].items(), key=lambda kv: kv[1], reverse=True
                )[:3]
            ]

        # Query Spotify, YouTube Music, and (on personalized homepage) Affinity candidate pools in parallel
        query_tasks = [
            cls._query_spotify_candidates(
                tag_tokens, effective_query, limit * 2, artist_id, include_producer_works, normalized_sort
            ),
            cls._query_youtube_music_candidates(
                tag_tokens, effective_query, limit * 2, artist_id, include_producer_works, normalized_sort
            ),
        ]
        if has_personal_affinity:
            query_tasks.append(
                cls._query_affinity_candidates(
                    top_aff_subgenres, top_aff_genres, limit * 2, normalized_sort
                )
            )

        pool_results = await asyncio.gather(*query_tasks)
        downvoted_ids: Set[str] = affinity.get("downvoted_track_ids", set())

        # Merge unique tracks by UUID
        merged_by_id: Dict[uuid.UUID, Track] = {}
        for pool in pool_results:
            for t in pool:
                if not include_unverified and not t.is_official_release:
                    continue
                if is_homepage_default and str(t.id) in downvoted_ids:
                    continue
                merged_by_id[t.id] = t

        tracks = list(merged_by_id.values())
        official_durations = [t.duration_seconds for t in tracks if t.is_official_release]
        reference_duration = (
            int(sum(official_durations) / len(official_durations))
            if official_durations
            else 210
        )

        max_sg_w = max(affinity["subgenre_weights"].values(), default=1.0) or 1.0
        max_g_w = max(affinity["genre_weights"].values(), default=1.0) or 1.0
        max_art_w = max(affinity["artist_weights"].values(), default=1.0) or 1.0

        ranked_items: List[Dict[str, Any]] = []
        for t in tracks:
            metrics = cls.compute_disambiguation_metrics(
                track=t,
                query=cleaned,
                expected_duration_sec=reference_duration,
            )
            if not include_unverified and not metrics["is_official_release"]:
                continue
            sg_norm = (
                affinity["subgenre_weights"].get(t.subgenre, 0.0) / max_sg_w
                if has_personal_affinity
                else 0.0
            )
            g_norm = (
                affinity["genre_weights"].get(t.genre, 0.0) / max_g_w
                if has_personal_affinity
                else 0.0
            )
            art_raw = (
                affinity["artist_weights"].get(str(t.artist_id), 0.0)
                if has_personal_affinity
                else 0.0
            )
            art_norm = max(-0.5, min(1.0, art_raw / max_art_w)) if art_raw else 0.0
            affinity_boost = round(sg_norm * 95.0 + g_norm * 25.0 + art_norm * 18.0, 3)

            ranked_items.append(
                {
                    "track_id": str(t.id),
                    "artist_id": str(t.artist_id),
                    "title": t.title,
                    "artist_name": t.artist.name if t.artist else "Unknown Artist",
                    "album_title": t.album.title if t.album else "Unknown Album",
                    "release_year": t.release_year,
                    "genre": t.genre,
                    "subgenre": t.subgenre,
                    "version_tag": t.version_tag,
                    "channel_name": t.channel_name,
                    "view_count": t.view_count,
                    "duration_seconds": t.duration_seconds,
                    "chorus_start_sec": t.chorus_start_sec,
                    "isrc": t.isrc,
                    "cover_url": t.cover_url or (t.album.cover_url if t.album else None),
                    "spotify_id": t.spotify_id,
                    "youtube_video_id": t.youtube_video_id,
                    "crowd_trust_score": metrics["crowd_trust_score"],
                    "personal_affinity_boost": affinity_boost,
                    "is_recommended_for_user": bool(has_personal_affinity and sg_norm >= 0.22),
                    "trust_metrics": metrics,
                }
            )

        if normalized_sort == "newest":
            ranked_items.sort(
                key=lambda item: (
                    item.get("release_year") or 0,
                    item.get("personal_affinity_boost", 0.0) if has_personal_affinity else 0.0,
                    item["trust_metrics"]["crowd_trust_score"],
                    item.get("view_count") or 0,
                ),
                reverse=True,
            )
        elif normalized_sort == "oldest":
            ranked_items.sort(
                key=lambda item: (
                    item.get("release_year") if item.get("release_year") is not None else 9999,
                    -(item.get("personal_affinity_boost", 0.0) if has_personal_affinity else 0.0),
                    -item["trust_metrics"]["crowd_trust_score"],
                    -(item.get("view_count") or 0),
                )
            )
        elif has_personal_affinity:
            # Main page personalized ranking: similar-genre & liked-style affinity first, with artist diversity
            prelim = sorted(
                ranked_items,
                key=lambda item: (
                    item.get("personal_affinity_boost", 0.0)
                    + item["trust_metrics"]["crowd_trust_score"] * 0.42,
                    item.get("view_count") or 0,
                ),
                reverse=True,
            )
            artist_seen_counts: Dict[str, int] = {}
            for item in prelim:
                aid = item.get("artist_id") or item["artist_name"]
                seen_n = artist_seen_counts.get(aid, 0)
                artist_seen_counts[aid] = seen_n + 1
                # Gentle diversity penalty after 2 songs from the exact same artist on the main page
                diversity_penalty = max(0, seen_n - 1) * 28.0
                item["_home_rank_score"] = (
                    item.get("personal_affinity_boost", 0.0)
                    + item["trust_metrics"]["crowd_trust_score"] * 0.42
                    - diversity_penalty
                )
            ranked_items = sorted(
                prelim,
                key=lambda item: (
                    item.get("_home_rank_score", 0.0),
                    item["trust_metrics"]["crowd_trust_score"],
                    item.get("view_count") or 0,
                ),
                reverse=True,
            )
            for item in ranked_items:
                item.pop("_home_rank_score", None)
        else:
            ranked_items.sort(
                key=lambda item: (
                    item["trust_metrics"]["crowd_trust_score"],
                    item.get("view_count") or 0,
                ),
                reverse=True,
            )
        sliced = ranked_items[:limit]

        return {
            "query": query,
            "sort_by": normalized_sort,
            "personalized": has_personal_affinity,
            "recommended_genres": affinity.get("recommended_genres", []),
            "total_candidates": len(sliced),
            "canonical_stream": sliced[0] if sliced else None,
            "alternative_streams": sliced[1:] if len(sliced) > 1 else [],
            "all_ranked": sliced,
        }

    @classmethod
    async def record_crowd_vote(
        cls,
        db: AsyncSession,
        track_id: uuid.UUID,
        vote_type: str,  # "upvote" | "downvote" | "cancel" | "complete_15s"
        previous_vote: Optional[str] = None,  # "upvote" | "downvote" | None
    ) -> Dict[str, Any]:
        """
        Update crowd trust counters in real time when listeners validate, flag, or unvote a stream.
        Supports:
        - Mutually exclusive upvote/downvote selection per user.
        - Canceling (`vote_type == 'cancel'`) an existing upvote or downvote back to neutral (None),
          cleanly rolling back the user's previous counter delta!
        - Repeating the exact same vote_type is idempotent.
        """
        result = await db.execute(
            select(Track)
            .options(selectinload(Track.artist), selectinload(Track.album))
            .where(Track.id == track_id)
        )
        track = result.scalar_one_or_none()
        if not track:
            raise ValueError(f"Track {track_id} not found")

        resulting_user_vote: Optional[str] = previous_vote

        if vote_type == "cancel":
            if previous_vote == "upvote":
                track.crowd_upvotes = max(0, track.crowd_upvotes - 1)
                track.view_count = max(1, track.view_count - 25_000)
            elif previous_vote == "downvote":
                track.crowd_downvotes = max(0, track.crowd_downvotes - 1)
            resulting_user_vote = None

        elif vote_type in ("upvote", "downvote"):
            if previous_vote == vote_type:
                metrics = cls.compute_disambiguation_metrics(track)
                return {
                    "track_id": str(track.id),
                    "title": track.title,
                    "version_tag": track.version_tag,
                    "user_vote": vote_type,
                    "updated_trust_metrics": metrics,
                }

            # Roll back opposite vote if user is switching sides
            if previous_vote == "upvote":
                track.crowd_upvotes = max(0, track.crowd_upvotes - 1)
                track.view_count = max(1, track.view_count - 25_000)
            elif previous_vote == "downvote":
                track.crowd_downvotes = max(0, track.crowd_downvotes - 1)

            if vote_type == "upvote":
                track.crowd_upvotes += 1
                track.view_count += 25_000
            else:
                track.crowd_downvotes += 1
            resulting_user_vote = vote_type

        elif vote_type == "complete_15s":
            track.crowd_upvotes += 1
            track.view_count += 10_000
            track.completion_rate = min(0.99, round(track.completion_rate * 0.95 + 0.05, 4))

        metrics = cls.compute_disambiguation_metrics(track)
        track.crowd_trust_score = metrics["crowd_trust_score"]
        await db.commit()
        await db.refresh(track)

        return {
            "track_id": str(track.id),
            "title": track.title,
            "version_tag": track.version_tag,
            "user_vote": resulting_user_vote,
            "updated_trust_metrics": metrics,
        }

    @classmethod
    async def list_style_tags(cls, db: AsyncSession) -> List[Dict[str, Any]]:
        """
        Return all available `#標籤` style options from PostgreSQL with live track counts and artist counts.
        """
        genre_rows = (
            await db.execute(
                select(
                    Track.genre,
                    func.count(Track.id),
                    func.count(func.distinct(Track.artist_id)),
                )
                .where(Track.is_official_release.is_(True))
                .group_by(Track.genre)
            )
        ).all()
        genre_stats = {g: (int(tc), int(ac)) for g, tc, ac in genre_rows}

        sub_rows = (
            await db.execute(
                select(
                    Track.subgenre,
                    func.count(Track.id),
                    func.count(func.distinct(Track.artist_id)),
                )
                .where(Track.is_official_release.is_(True))
                .group_by(Track.subgenre)
            )
        ).all()
        sub_stats = {sg: (int(tc), int(ac)) for sg, tc, ac in sub_rows}

        tags_out: List[Dict[str, Any]] = []
        for item in STYLE_TAG_CATALOG:
            if item["field"] == "genre":
                tc, ac = genre_stats.get(item["value"], (0, 0))
            else:
                tc, ac = sub_stats.get(item["value"], (0, 0))
            if tc <= 0:
                continue
            tags_out.append(
                {
                    "tag": item["tag"],
                    "subtitle": item["subtitle"],
                    "category": item["category"],
                    "field": item["field"],
                    "value": item["value"],
                    "artist_role": item.get("artist_role", "歌手"),
                    "track_count": tc,
                    "artist_count": ac,
                }
            )
        return tags_out

    @classmethod
    async def list_artists_by_style_tag(
        cls,
        db: AsyncSession,
        tag_query: str,
        limit: int = 2000,
    ) -> Dict[str, Any]:
        """
        Given a `#標籤` style (e.g. `#Vocaloid`, `#J-Pop`, `#K-Pop`, `#粵語黃金經典`),
        return the artists / P主s in that style paired with the cover URL and title of each creator's
        **most-viewed (`view_count` highest) album** in PostgreSQL!
        For `#Vocaloid`, each P主's work count & top album cover also integrates their personal-name
        and collaboration J-Pop tracks (`producer_credit`) so `#Vocaloid -> P主` seamlessly covers all works.
        """
        raw_clean = tag_query.lstrip("#").strip()
        mapped = TAG_LOOKUP_MAP.get(raw_clean.lower())
        display_tag = f"#{raw_clean}"
        subtitle = raw_clean
        artist_role = "P主" if "vocaloid" in raw_clean.lower() or "ボカロ" in raw_clean.lower() else "歌手"

        for item in STYLE_TAG_CATALOG:
            if (
                item["tag"].lstrip("#").lower() == raw_clean.lower()
                or item["value"].lower() == raw_clean.lower()
            ):
                display_tag = item["tag"]
                subtitle = item["subtitle"]
                artist_role = item.get("artist_role", artist_role)
                break

        is_vocaloid_main = mapped == ("genre", "Vocaloid")
        if mapped:
            field_name, exact_val = mapped
            style_cond = Track.genre == exact_val if field_name == "genre" else Track.subgenre == exact_val
        else:
            pat = f"%{escape_sql_like(raw_clean[:80])}%"
            style_cond = or_(
                Track.genre.ilike(pat, escape="\\"),
                Track.subgenre.ilike(pat, escape="\\"),
            )

        if is_vocaloid_main:
            voca_stmt = (
                select(
                    func.cast(Artist.id, Track.dedup_fingerprint.type).label("creator_id"),
                    Artist.name.label("creator_name"),
                    Album.id,
                    Album.title,
                    Album.cover_url,
                    func.max(Track.cover_url).label("fallback_track_cover"),
                    func.sum(Track.view_count).label("album_views"),
                    func.count(Track.id).label("album_track_count"),
                )
                .join(Artist, Track.artist_id == Artist.id)
                .join(Album, Track.album_id == Album.id)
                .where(Track.genre == "Vocaloid", Track.is_official_release.is_(True))
                .group_by(Artist.id, Artist.name, Album.id, Album.title, Album.cover_url)
            )
            prod_id_col = Track.platform_publishers["producer_credit"]["producer_artist_id"].astext
            prod_name_col = Track.platform_publishers["producer_credit"]["producer_name"].astext
            collab_stmt = (
                select(
                    prod_id_col.label("creator_id"),
                    prod_name_col.label("creator_name"),
                    Album.id,
                    Album.title,
                    Album.cover_url,
                    func.max(Track.cover_url).label("fallback_track_cover"),
                    func.sum(Track.view_count).label("album_views"),
                    func.count(Track.id).label("album_track_count"),
                )
                .join(Artist, Track.artist_id == Artist.id)
                .join(Album, Track.album_id == Album.id)
                .where(
                    Track.genre == "J-Pop",
                    Track.is_official_release.is_(True),
                    Track.platform_publishers.has_key("producer_credit"),
                    prod_id_col.is_not(None),
                    prod_name_col.is_not(None),
                )
                .group_by(prod_id_col, prod_name_col, Album.id, Album.title, Album.cover_url)
            )
            voca_rows, collab_rows = (await db.execute(voca_stmt)).all(), (await db.execute(collab_stmt)).all()
            rows = list(voca_rows) + list(collab_rows)
        else:
            stmt = (
                select(
                    Artist.id,
                    Artist.name,
                    Album.id,
                    Album.title,
                    Album.cover_url,
                    func.max(Track.cover_url).label("fallback_track_cover"),
                    func.sum(Track.view_count).label("album_views"),
                    func.count(Track.id).label("album_track_count"),
                )
                .join(Artist, Track.artist_id == Artist.id)
                .join(Album, Track.album_id == Album.id)
                .where(style_cond, Track.is_official_release.is_(True))
                .group_by(Artist.id, Artist.name, Album.id, Album.title, Album.cover_url)
            )
            rows = (await db.execute(stmt)).all()

        artists_agg: Dict[str, Dict[str, Any]] = {}
        for art_id, art_name, alb_id, alb_title, alb_cover, fb_cover, alb_views, alb_tracks in rows:
            views_int = int(alb_views or 0)
            tracks_int = int(alb_tracks or 0)
            resolved_cover = alb_cover or fb_cover
            key_str = str(art_id)

            entry = artists_agg.get(key_str)
            if not entry:
                artists_agg[key_str] = {
                    "artist_id": key_str,
                    "artist_name": art_name,
                    "top_album_id": str(alb_id),
                    "top_album_title": alb_title,
                    "top_album_cover_url": resolved_cover,
                    "top_album_views": views_int,
                    "total_views": views_int,
                    "track_count": tracks_int,
                }
            else:
                entry["total_views"] += views_int
                entry["track_count"] += tracks_int
                if views_int > entry["top_album_views"]:
                    entry["top_album_views"] = views_int
                    entry["top_album_id"] = str(alb_id)
                    entry["top_album_title"] = alb_title
                    entry["top_album_cover_url"] = resolved_cover

        sorted_artists = sorted(
            artists_agg.values(),
            key=lambda x: (x["total_views"], x["track_count"]),
            reverse=True,
        )[:limit]

        return {
            "tag": display_tag,
            "subtitle": subtitle,
            "artist_role": artist_role,
            "total_artists": len(artists_agg),
            "artists": sorted_artists,
        }
