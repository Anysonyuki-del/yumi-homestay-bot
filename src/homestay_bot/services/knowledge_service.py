import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from homestay_bot.domain.enums import Language

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PropertyTopic:
    """一个民宿专属主题：名称、识别别名与只用于检索的提示。

    `aliases` 同时用于专属问题分类、证据门主题识别和检索扩展，所以只收明确
    指向该设施或政策的说法；`recall_hints` 只用于检索排序，可以更宽，但不参与
    判断问题是否在问本店事实，也不能作为设施存在的证据。
    """

    name: str
    aliases: re.Pattern[str]
    recall_terms: str
    recall_hints: re.Pattern[str] | None = None
    # 英文安全回复里的称呼；中文回复直接用 name。
    english: str = "this detail about the homestay"


def _topic_pattern(pattern: str) -> re.Pattern[str]:
    """编译大小写不敏感的主题别名。"""
    return re.compile(pattern, re.IGNORECASE)


# 顺序即优先级：多主题问题的安全回复只点名第一个主题。别名会参与「是否在问
# 本店事实」的分类，一旦误判，旅游或故障问题会被换成「尚未确认」的保守回复，
# 所以含义不唯一的词（猫、狗、lift、dryer、smoke 等）只放进 recall_hints。
# ponytail: 别名是按已知主题和校准集漏检手工维护的有限清单，识别不了没有列出
# 的说法和主题。评估集中同义问法持续漏检时，再扩充别名或进入 C2 语义检索。
PROPERTY_TOPICS: tuple[PropertyTopic, ...] = (
    # 发放时间和渠道来自审核政策；具体密码值仍由订单凭证安全门处理。
    PropertyTopic(
        "门锁凭证",
        _topic_pattern(r"门锁密码|房门密码|door\s+(?:code|passcode)"),
        "门锁 房门 密码 door code",
        english="door-code delivery",
    ),
    PropertyTopic(
        "停车",
        _topic_pattern(
            # 前一字排除公交、出租、火车等，避免把问交通的问题当成问本店停车。
            r"停车|泊车|车位"
            r"|(?<![交租火巴约班动电货])车子?(?:要|能|可以|该|应该)?(?:停|放)(?:在|到)?哪"
            r"|(?<![交租火巴约班动电货])车.{0,6}停(?:在|到)?门口"
            r"|parking|car\s*park|park\s+(?:my|our|the)\s+car"
        ),
        "停车 车位 parking",
        english="parking",
    ),
    PropertyTopic(
        "早餐",
        _topic_pattern(r"早餐|早饭|breakfast"),
        "早餐 breakfast",
        english="breakfast",
        # 「早上吃什么」多半是在问武汉本地小吃，只帮检索排序，不据此判为专属问题。
        recall_hints=_topic_pattern(r"早上.{0,8}吃"),
    ),
    PropertyTopic(
        "宠物",
        _topic_pattern(
            r"宠物|(?:带|携带)(?:只|条)?(?:猫|狗)|(?:猫|狗)子?.{0,4}(?:一起住|能住|入住|能带|可以带)"
            r"|\bpets?\b|bring\s+(?:my|our|a)\s+(?:dog|cat|puppy|kitten)"
        ),
        "宠物 猫 狗 pet",
        english="pets",
        recall_hints=_topic_pattern(r"猫|狗|\bdogs?\b|\bcats?\b"),
    ),
    PropertyTopic(
        "加床",
        _topic_pattern(
            r"加床|加一张床|床.{0,8}(?:再|多)(?:加|要)?一张|extra\s+bed|rollaway|folding\s+bed"
        ),
        "加床 extra bed",
        english="extra beds",
    ),
    PropertyTopic(
        "电梯",
        # 房号或「房间」开头问几楼、爬楼，也是在问本店楼层（「401要爬几层楼啊」）。
        # 不收不带房号的「爬楼」「楼梯」：「黄鹤楼要爬几层」是旅游问题，误判成本店
        # 问题会被换成「尚未确认」的保守回复。
        _topic_pattern(
            r"电梯|elevator|"
            r"(?:(?<!\d)[1-9]\d{2}(?!\d|\s*(?:元|块))(?:号房|房)?|房间|客房)"
            r"[^，。？?！!]{0,6}(?:几楼|几层|楼层|爬楼|楼梯)"
            # 「怎么上楼」问的是本店进楼上楼（2026-09-29）；前面紧跟「楼」的
            # 「黄鹤楼怎么上楼」是旅游问题，不收。
            r"|(?<!楼)(?:怎么|如何)上楼"
        ),
        "电梯 楼梯 楼层 elevator stairs",
        english="the elevator and floors",
        recall_hints=_topic_pattern(r"\blift\b|楼梯|楼层|爬楼|几层楼|\bstairs\b"),
    ),
    PropertyTopic(
        "厨房",
        _topic_pattern(r"厨房|做饭|煮饭|烧饭|kitchen"),
        "厨房 kitchen",
        english="the kitchen",
        recall_hints=_topic_pattern(r"\bcook(?:ing)?\b"),
    ),
    PropertyTopic(
        "洗衣",
        _topic_pattern(
            r"洗衣机|洗衣|烘干机|衣服.{0,6}洗|laundry|washing\s+machine|clothes\s+dryer"
            r"|wash\s+(?:my|our|the)?\s*clothes"
        ),
        "洗衣 洗衣机 laundry washing machine",
        english="laundry",
    ),
    PropertyTopic(
        "发票",
        _topic_pattern(r"发票|invoice|fapiao"),
        "发票 invoice",
        english="invoices",
        recall_hints=_topic_pattern(r"receipt"),
    ),
    PropertyTopic(
        "接送",
        _topic_pattern(
            r"接送|接机|接站|送机|送站|有人接|pickup|pick-up|pick\s+(?:me|us)\s+up"
            r"|pick\s+up\s+service|shuttle"
        ),
        "接送 接站 pickup",
        english="pickup service",
    ),
    PropertyTopic(
        "无障碍",
        _topic_pattern(r"无障碍|轮椅|accessib|wheelchair"),
        "无障碍 accessible",
        english="accessibility",
    ),
    PropertyTopic(
        "吸烟",
        # 只在主题匹配接纳异体字，保留原文位置和其他领域的危险判定（Spec §11）。
        _topic_pattern(r"吸[烟菸]|抽[烟菸]|(?:来|抽)一?根[烟菸]|smoking|smoke\s+(?:in|inside)"),
        "吸烟 smoking",
        english="smoking",
    ),
    PropertyTopic(
        "行李寄存",
        _topic_pattern(
            r"寄存|存行李|放行李|(?:行李|箱子|行李箱).{0,6}(?:放|存|寄)|luggage|baggage"
            r"|\bbags?\b.{0,20}\b(?:leave|store|keep)\b"
            r"|\b(?:leave|store|keep)\b.{0,20}\bbags?\b"
        ),
        "行李 寄存 luggage",
        english="luggage storage",
    ),
    PropertyTopic(
        "距离",
        _topic_pattern(
            r"距离|离.{1,12}(?:多远|多久|远吗|近吗)"
            r"|how\s+far\s+is\s+(?:it|the\s+homestay|your)|distance"
        ),
        "距离 distance",
        english="the distance",
    ),
    # 2026-09-29 测试号实测：「怎么登记」「到了小区门口怎么进」认不出主题，挽江的
    # 登记和进门条目只能由模型转述，配图也发不出去。「保安要登记吗」是进门时的访客
    # 登记，归「进小区」，不算入住实名登记。
    PropertyTopic(
        "入住登记",
        _topic_pattern(
            r"(?<!保安)(?<!门卫)(?<!保安要)(?<!门卫要)(?<!保安会)(?<!门卫会)登记"
            r"|实名|网约房|(?:入住|办理).{0,6}(?:身份证|证件)|(?:身份证|证件).{0,6}入住"
            r"|\b(?:police|guest|real-?name|id)\s+registration\b"
            r"|\bhow\s+(?:do|should|can)\s+(?:i|we)\s+register\b"
        ),
        "登记 实名 身份证 registration",
        english="check-in registration",
    ),
    PropertyTopic(
        "进小区",
        _topic_pattern(
            r"小区的?(?:门口|大门|正门|入口|门禁)|进小区|(?:门卫|保安)|闸机|单元门"
            r"|\b(?:compound|community|complex|estate)\s+(?:gate|entrance)\b"
            r"|\b(?:enter|get\s+into)\s+the\s+(?:compound|community|complex|estate)\b"
            r"|\bsecurity\s+guard"
        ),
        "小区 大门 门口 保安 闸机 entrance gate",
        english="getting into the residential compound",
    ),
    # 地址（2026-09-29）：「户部巷地址在哪」是问别处，所以只收句首或前面是「你们、
    # 民宿、具体」等本店说法的「地址」。审核答案常写「导航搜「某小区」」而不写
    # 「地址」二字，也要认作讲地址。以房名开头的问法（「挽江地址在哪」）认不出，
    # 仍由模型参考知识回答。
    PropertyTopic(
        "地址",
        _topic_pattern(
            r"(?:^|你们|你家|咱们|民宿|房子|酒店|店|具体|详细)的?(?:地址|定位)"
            r"|地址[:：]|导航(?:搜索?|到|至)?[「“\"]"
            r"|(?:你们|你家|民宿|房子)(?:具体)?(?:在哪|位置在哪|在什么位置)"
            r"|\byour\s+address\b|\baddress\s+of\s+(?:the|your)\s+(?:homestay|apartment|place)\b"
        ),
        "地址 导航 address",
        english="the address",
    ),
    PropertyTopic(
        "网络",
        _topic_pattern(r"wi-?fi|无线网|上网|网速|internet"),
        "wifi 网络 internet",
        english="Wi-Fi",
    ),
    PropertyTopic(
        "入住退房时间",
        _topic_pattern(
            r"(?:几点|什么时候|何时).{0,4}(?:入住|退房)|(?:入住|退房)(?:时间|几点)"
            r"|延迟退房|晚一?点退房|退房.{0,6}晚一?点|退房.{0,4}(?:延|推迟)|办理入住"
            r"|late\s+check-?\s?out|check-?\s?(?:in|out)\s+time"
            r"|what\s+time\s+(?:is\s+|can\s+i\s+)?check-?\s?(?:in|out)"
            # 英文客人常直接说 check in，没有 time 这个词，也要认成入住问题。
            r"|\bcheck[\s-]?(?:in|out)\b"
        ),
        "入住 退房 check-in check-out",
        english="check-in and check-out times",
    ),
    # 以下主题按第三套留出集暴露的漏检补齐：问题落在清单外时证据门只能保守
    # 拒答，客人拿不到本来有答案的信息。别名仍只收明确指向本店设施或政策的
    # 说法，天气降温、手机没电、城市景点都不算。
    PropertyTopic(
        "温控",
        _topic_pattern(
            r"空调|暖气|制热|制冷|室温|房间.{0,4}温度|温度.{0,6}(?:调|设)|调(?:凉|暖)|闷热"
            r"|air\s?condition(?:ing|er)?|\bheating\b|thermostat|room\s+temperature"
        ),
        "空调 温度 air conditioning",
        english="room temperature control",
    ),
    PropertyTopic(
        "卫浴",
        _topic_pattern(
            # 「还有热水吗」在问本店供水；热水壶、热水瓶属于饮用水主题，排除掉。
            r"浴室|卫生间|洗手间|淋浴|花洒|热水器|热水(?!壶|瓶)|马桶|排风"
            r"|bathroom|shower|toilet|hot\s+water"
        ),
        "卫生间 浴室 bathroom",
        english="the bathroom",
    ),
    PropertyTopic(
        "安静时段",
        _topic_pattern(r"安静时段|静音时段|噪音.{0,6}(?:规定|时间|时段|要求)|quiet\s+hours?"),
        "安静时段 quiet hours",
        english="quiet hours",
    ),
    PropertyTopic(
        "床品",
        _topic_pattern(
            r"床单|被子|被褥|枕头|毛毯|床品|bedding|duvet|pillows?|blankets?|bed\s+sheets?"
        ),
        "床品 被子 bedding",
        english="bedding",
    ),
    PropertyTopic(
        "洗护用品",
        _topic_pattern(
            r"洗漱用品|洗护用品|洗发水|沐浴露|牙刷|牙膏|毛巾"
            r"|toiletries|shampoo|body\s?wash|towels?"
        ),
        "洗漱用品 毛巾 toiletries",
        english="toiletries",
    ),
    PropertyTopic(
        "儿童",
        _topic_pattern(
            r"儿童|小孩|孩子|婴儿床|婴儿|宝宝|child(?:ren)?|\bkids?\b|\bbaby\b|infant|\bcot\b|crib"
        ),
        "儿童 婴儿 child",
        english="children",
    ),
    PropertyTopic(
        "客房清洁",
        _topic_pattern(r"打扫|保洁|清洁服务|换洗|housekeeping|cleaning\s+service|room\s+cleaning"),
        "保洁 打扫 housekeeping",
        english="housekeeping",
    ),
    PropertyTopic(
        "用电",
        _topic_pattern(
            r"插座|电源插|用电|电压|电闸|跳闸|socket|power\s+outlet|voltage|circuit\s+breaker"
        ),
        "插座 电压 socket",
        english="power outlets",
    ),
    PropertyTopic(
        "饮用水",
        _topic_pattern(r"饮用水|直饮水|喝的水|烧水|热水壶|drinking\s+water|\bkettle\b"),
        "饮用水 热水壶 drinking water",
        english="drinking water",
    ),
    PropertyTopic(
        "代收",
        _topic_pattern(r"快递|包裹|代收|收件|parcels?|packages?|courier|deliveries"),
        "快递 包裹 parcel",
        english="parcel handling",
    ),
    PropertyTopic(
        "电视",
        _topic_pattern(r"电视|投影仪?|\btv\b|television|projector"),
        "电视 投影 tv",
        english="the television",
    ),
    PropertyTopic(
        "消防安全",
        _topic_pattern(
            r"消防|灭火器|安全出口|逃生|fire\s+(?:exit|extinguisher|safety)|emergency\s+exit"
        ),
        "消防 灭火器 fire safety",
        english="fire safety",
    ),
    PropertyTopic(
        "公共区域",
        _topic_pattern(
            r"公共区域|公区|一楼客厅|客厅|大厅|露台|天台|观景台|阳台"
            r"|lounge|common\s+area|terrace|rooftop|balcony"
        ),
        "公共区域 客厅 lounge",
        english="the shared areas",
    ),
)


def normalize_text(content: str) -> str:
    """统一全角半角与大小写，供主题识别和词面评分共用。"""
    return unicodedata.normalize("NFKC", content).casefold()


def detect_property_topics(text: str) -> list[PropertyTopic]:
    """按固定优先级返回文本明确提到的全部民宿专属主题。"""
    normalized = normalize_text(text)
    return [topic for topic in PROPERTY_TOPICS if topic.aliases.search(normalized)]


def _recall_topics(text: str) -> list[PropertyTopic]:
    """返回检索时需要补充同义词的主题，包含只用于排序的宽提示。"""
    normalized = normalize_text(text)
    return [
        topic
        for topic in PROPERTY_TOPICS
        if topic.aliases.search(normalized)
        or (topic.recall_hints is not None and topic.recall_hints.search(normalized))
    ]


# 只出现在客人问题里的虚词不代表主题：「你们有…吗」「Do you have…」会让所有
# 同句式的知识都显得相关，把无答案问题错配到无关条目。
_QUERY_STOP_TOKENS = frozenset(
    {
        "你们",
        "我们",
        "民宿",
        "可以",
        "请问",
        "有没",
        "没有",
        "什么",
        "怎么",
        "是否",
        "一下",
        "能不",
        "不能",
        "吗",
        "呢",
        "the",
        "is",
        "are",
        "do",
        "does",
        "you",
        "your",
        "have",
        "has",
        "can",
        "could",
        "my",
        "me",
        "we",
        "our",
        "us",
        "any",
        "there",
        "it",
        "to",
        "of",
        "at",
        "in",
        "on",
        "for",
        "and",
        "or",
        "be",
        "what",
        "where",
        "when",
        "how",
        "if",
        "homestay",
        "please",
    }
)


# FAQ 草稿用它标出必须由管理员核实替换的本店事实；正式知识里出现它，等于把
# 「待确认」原样发给客人。草稿生成与知识写入共用这一个常量。
ADMIN_CONFIRMATION_PLACEHOLDER = "【待管理员确认】"


def validate_knowledge_content(*texts: str | None) -> None:
    """知识写入前拒绝仍带草稿占位符的问答正文，要求管理员先核实替换。"""
    if any(ADMIN_CONFIRMATION_PLACEHOLDER in (text or "") for text in texts):
        raise ValueError(
            f"问答中仍有「{ADMIN_CONFIRMATION_PLACEHOLDER}」，请核实后替换为确认过的内容再保存"
        )


def validate_knowledge_scope(
    scope: str,
    property_id: int | None,
    valid_from: date | None,
    valid_until: date | None,
) -> None:
    """所有知识写入入口共享范围与日期约束，数据库约束作为最终防线。"""
    if scope not in {"unreviewed", "global", "property", "public"}:
        raise ValueError("请选择有效的知识适用范围")
    if (scope == "property") != (property_id is not None):
        raise ValueError("指定房间知识必须填写房源编号，其他范围不得填写")
    if property_id is not None and (isinstance(property_id, bool) or property_id <= 0):
        raise ValueError("房源编号必须是正整数")
    if valid_from and valid_until and valid_from > valid_until:
        raise ValueError("生效日期不得晚于失效日期")


class KnowledgeRecord(Protocol):
    """定义知识服务读取的最小条目字段。"""

    id: int
    category: str
    question_zh: str
    answer_zh: str
    question_en: str
    answer_en: str
    keywords: list[str]
    scope: str
    property_id: int | None
    valid_from: date | None
    valid_until: date | None


def applicable_knowledge(
    entry: KnowledgeRecord, property_id: int | None, start: date, end: date,
) -> bool:
    """普通检索和紧急答复共用审核范围及日期交集，未知住宿不能使用专属条目。"""
    return (
        getattr(entry, "scope", "unreviewed") in {"global", "public", "property"}
        and (entry.scope != "property" or (
            property_id is not None and entry.property_id == property_id
        ))
        and (entry.valid_from is None or entry.valid_from <= end)
        and (entry.valid_until is None or entry.valid_until >= start)
    )


class ActiveKnowledgeRepository(Protocol):
    """定义只读取已启用知识的仓储接口。"""

    async def list_active(self) -> list[KnowledgeRecord]:
        """返回当前全部已启用且已审核的知识。"""


@dataclass(frozen=True)
class PropertyCard:
    """一间房的常驻资料（借鉴世界书的常驻条目），来自后台房源页的现有字段。"""

    property_id: int
    title: str
    room_type: str | None = None
    district: str | None = None
    address_hint: str | None = None
    parking_instructions: str | None = None


@runtime_checkable
class PropertyCardRepository(Protocol):
    """可选：按房间读取房源卡片的仓储。没实现时检索不附卡片。"""

    async def get_property_card(self, property_id: int) -> PropertyCard | None:
        """返回房源卡片；房间不存在时返回空。"""


@runtime_checkable
class PropertyRoomRepository(Protocol):
    """可选：列出启用房源的房号资料，供本轮房号身份快照解析。没实现时房号对不上任何房源。"""

    async def list_room_profiles(self) -> list[tuple[int, str | None, str]]:
        """返回启用房源的（编号, room_number, 标题）。"""


class _TurnKnowledgeRepository:
    """只供本轮顺序检索共享的原始条目和房卡，不缓存任何问题的筛选结果。"""

    def __init__(self, repository: ActiveKnowledgeRepository) -> None:
        """每轮独立持有，不能挂到跨请求复用的助手或原服务上。"""
        self._repository = repository
        self._entries: list[KnowledgeRecord] | None = None
        self._cards: dict[int, PropertyCard | None] = {}

    async def list_active(self) -> list[KnowledgeRecord]:
        """空列表也是本轮有效的读取结果，后续每个问题仍单独做范围与触发词过滤。"""
        if self._entries is None:
            self._entries = await self._repository.list_active()
        return self._entries

    async def get_property_card(self, property_id: int) -> PropertyCard | None:
        """每个明确房间只取一次原始卡片，包含没有卡片的情况。"""
        if not isinstance(self._repository, PropertyCardRepository):
            return None
        if property_id not in self._cards:
            self._cards[property_id] = await self._repository.get_property_card(property_id)
        return self._cards[property_id]


# 房源卡片以负的房源编号作为来源编号，与知识条目编号区分，便于审计时认出是卡片。
PROPERTY_CARD_CATEGORY = "房源资料"


def property_card_snippet(card: PropertyCard, language: Language) -> "KnowledgeSnippet | None":
    """把房源卡片写成一条本房间审核资料；除房名外没有任何内容时不生成。

    卡片只放「住这间就该知道」的地址、楼层、停车等信息，由员工在后台房源页填写；
    Wi-Fi 与门锁密码不在这些字段里，也不应填进来。
    """
    english = language is Language.EN
    fields = (
        ("Room type" if english else "房型", card.room_type),
        ("Area" if english else "区域", card.district),
        ("Address and floor" if english else "地址与楼层", card.address_hint),
        ("Parking" if english else "停车", card.parking_instructions),
    )
    lines = [f"{label}：{value.strip()}" for label, value in fields if value and value.strip()]
    if not lines:
        return None
    title = f"Room: {card.title}" if english else f"房源：{card.title}"
    return KnowledgeSnippet(
        source_id=-card.property_id,
        category=PROPERTY_CARD_CATEGORY,
        question=(f"Basic information about {card.title}" if english
                  else f"{card.title}的基本信息（地址、楼层、停车）"),
        answer="\n".join([title, *lines]),
        scope="property",
        property_id=card.property_id,
    )


def _passes_triggers(
    entry: object, normalized_trigger: str, normalized_exclude: str | None = None
) -> bool:
    """按条目的附加条件词与排除词判断本轮能否命中（借鉴世界书的次要关键词、排除词）。

    排除词出现任一就不命中，比如「停车」条目配「黄鹤楼」，客人问黄鹤楼停车时不用
    本店停车答案；附加条件词非空时问题里至少出现其一才命中。都为空时不限制。

    两类条件可以按不同文本判断（修复 Spec §2.1(1)，D-G2、D-G4）：正向条件只看本项客人
    原话摘录，别的子问题不能替它补出条件词；排除条件看本轮完整原文，任何位置出现排除词
    都保守否决。`normalized_exclude` 缺省时与正向条件用同一段文本，旧调用行为不变。
    """
    exclude_text = normalized_trigger if normalized_exclude is None else normalized_exclude
    excluded = [
        normalize_text(str(word)) for word in (getattr(entry, "trigger_exclude", None) or [])
    ]
    if any(word and word in exclude_text for word in excluded):
        return False
    required = [normalize_text(str(word)) for word in (getattr(entry, "trigger_any", None) or [])]
    required = [word for word in required if word]
    return not required or any(word in normalized_trigger for word in required)


class SemanticRankerPort(Protocol):
    """按语义相似度给启用知识排序的可选组件。"""

    async def rank(
        self,
        language: Language,
        query: str,
        entries: list[KnowledgeRecord],
    ) -> list[int]:
        """返回按相似度从高到低排列的知识编号。"""


# 倒数排名融合的平滑常数：常用取值，使两路的前几名都能明显加分，又不让单路
# 第一名压过两路都靠前的条目。关键词分数与向量相似度量纲不同，只融合名次。
RRF_K = 60


@dataclass(frozen=True)
class KnowledgeSnippet:
    """表示交给模型的一条最小化知识。"""

    source_id: int
    category: str
    question: str
    answer: str
    scope: str = "unreviewed"
    property_id: int | None = None
    valid_from: date | None = None
    valid_until: date | None = None
    # 条目是否配置了附加条件词（trigger_any）：带条件的条目只对满足条件的那项客人原话适用，
    # 不能跨项复用（修复 Spec 2026-10-08 fix2 G2；1.70.0 门禁后的跨项复用规则用到）。
    conditional: bool = False


@dataclass(frozen=True)
class KnowledgeRetrieval:
    """一次检索交给模型的证据，以及未入选的原因统计。

    「因预算跳过」表示有相关知识但完整问答放不进字符预算，不能当作知识库里
    没有这条知识；「没有匹配」才是词面上找不到。
    """

    snippets: list[KnowledgeSnippet]
    budget_skipped: int
    matched: int


class KnowledgeService:
    """把已审核知识转换为指定语言的模型上下文。"""

    def __init__(
        self,
        repository: ActiveKnowledgeRepository,
        semantic: SemanticRankerPort | None = None,
    ) -> None:
        """注入只读知识仓储；语义检索组件可选，缺省时只用关键词。"""
        self._repository = repository
        self._semantic = semantic

    def with_semantic(self, semantic: SemanticRankerPort | None) -> "KnowledgeService":
        """返回共用同一仓储、附加语义检索的新服务；原服务不变。"""
        return KnowledgeService(self._repository, semantic)

    def for_turn(self) -> "KnowledgeService":
        """为本轮整句和分项检索建立独立的读取范围，保留逐问语义排序。"""
        return KnowledgeService(_TurnKnowledgeRepository(self._repository), self._semantic)

    async def _semantic_ranking(
        self,
        language: Language,
        query: str,
        entries: list[KnowledgeRecord],
    ) -> list[int]:
        """取语义排序；任何失败都退回空列表，只记异常类型，不记问题正文。"""
        if self._semantic is None or not entries:
            return []
        try:
            return await self._semantic.rank(language, query, entries)
        except Exception as error:
            logger.warning(
                "语义检索不可用，本次只用关键词：error_type=%s",
                type(error).__name__,
            )
            return []

    @staticmethod
    def _tokens(content: str) -> set[str]:
        """提取英文词元和中文二元组，供确定性相关度评分使用。"""
        normalized = normalize_text(content)
        tokens = set(re.findall(r"[a-z0-9]{2,}", normalized))
        for segment in re.findall(r"[\u4e00-\u9fff]+", normalized):
            if len(segment) == 1:
                tokens.add(segment)
            else:
                tokens.update(segment[index : index + 2] for index in range(len(segment) - 1))
        return tokens

    @classmethod
    def _score(cls, query_tokens: set[str], entry: KnowledgeRecord, language: Language) -> int:
        """按问题、关键词、分类和答案的证据强度计算相关度。"""
        question = entry.question_en if language is Language.EN else entry.question_zh
        answer = entry.answer_en if language is Language.EN else entry.answer_zh
        alternate_question = entry.question_zh if language is Language.EN else entry.question_en
        alternate_answer = entry.answer_zh if language is Language.EN else entry.answer_en
        keyword_text = " ".join(str(item) for item in entry.keywords)
        return (
            len(query_tokens & cls._tokens(question)) * 6
            + len(query_tokens & cls._tokens(alternate_question)) * 4
            + len(query_tokens & cls._tokens(keyword_text)) * 5
            + len(query_tokens & cls._tokens(entry.category)) * 4
            + len(query_tokens & cls._tokens(answer))
            + len(query_tokens & cls._tokens(alternate_answer))
        )

    @classmethod
    def _query_tokens(cls, query: str) -> set[str]:
        """提取问题词元：去掉虚词，并补上识别到的主题的规范说法。

        只补规范说法（如「停车」「parking」），不把主题当作答案存在的证据；
        原始问题保持不变。
        """
        tokens = cls._tokens(query) - _QUERY_STOP_TOKENS
        for topic in _recall_topics(query):
            tokens |= cls._tokens(topic.recall_terms)
        return tokens

    async def retrieve(
        self,
        language: Language,
        query: str,
        *,
        limit: int = 8,
        char_budget: int = 12_000,
        property_id: int | None = None,
        target_date: date | None = None,
        target_end_date: date | None = None,
        reserved_property_slots: int = 0,
        trigger_text: str | None = None,
        exclude_text: str | None = None,
    ) -> list[KnowledgeSnippet]:
        """按当前问题返回相关且受字符预算约束的审核知识。

        `trigger_text`、`exclude_text` 分别是判断附加条件词、排除词的依据，缺省都等于
        `query`（见 `retrieve_detailed`）。
        """
        retrieval = await self.retrieve_detailed(
            language,
            query,
            limit=limit,
            char_budget=char_budget,
            property_id=property_id,
            target_date=target_date,
            target_end_date=target_end_date,
            reserved_property_slots=reserved_property_slots,
            trigger_text=trigger_text,
            exclude_text=exclude_text,
        )
        return retrieval.snippets

    async def retrieve_detailed(
        self,
        language: Language,
        query: str,
        *,
        limit: int = 8,
        char_budget: int = 12_000,
        property_id: int | None = None,
        target_date: date | None = None,
        target_end_date: date | None = None,
        reserved_property_slots: int = 0,
        trigger_text: str | None = None,
        exclude_text: str | None = None,
    ) -> KnowledgeRetrieval:
        """按相关度选取完整问答单元，放不进预算的整条跳过并计数。

        `trigger_text` 是判断附加条件词的依据（逐项检索传该项客人原话摘录），`exclude_text`
        是判断排除词的依据（逐项检索传本轮完整原文）；缺省都等于 `query`，旧调用不变。

        一条审核问答是最小证据单元：截断会切掉答案尾部的收费、时间、否定或
        适用条件，把「需收费」截成「可以」，比不给证据更危险。因此只整条放入，
        剩余预算不够就跳过换下一条；同分时按编号排序只为结果可复现。

        `reserved_property_slots` 为目标房间的专属条目（scope=property）单独保留的名额
        （Spec D8）：相关的房间专属条目先于通用条目入选，不靠整体放大 limit。
        """
        card_snippet = await self._property_card_snippet(property_id, language)
        if card_snippet is not None:
            # 房源卡片是常驻条目：确定了房间就排在首位，占用同一份字数预算。
            char_budget -= (
                len(card_snippet.category) + len(card_snippet.question) + len(card_snippet.answer)
            )
            limit -= 1
        start = target_date or datetime.now(ZoneInfo("Asia/Shanghai")).date()
        end = target_end_date or start
        if end < start:
            raise ValueError("知识查询结束日期不得早于开始日期")
        # 在任何评分前过滤；区间查询保留相交政策及边界，由回复分段说明适用日期。
        # 未审核或旧格式记录一律不能为事实背书。
        entries = [
            entry
            for entry in await self._repository.list_active()
            if applicable_knowledge(entry, property_id, start, end)
        ]
        # Spec F5：附加条件词与排除词由员工在后台配置，改了不用发版。
        normalized_trigger = normalize_text(query if trigger_text is None else trigger_text)
        normalized_exclude = normalize_text(query if exclude_text is None else exclude_text)
        entries = [
            entry
            for entry in entries
            if _passes_triggers(entry, normalized_trigger, normalized_exclude)
        ]
        query_tokens = self._query_tokens(query)
        keyword_ranked = [
            entry
            for score, entry in sorted(
                ((self._score(query_tokens, entry, language), entry) for entry in entries),
                key=lambda item: (item[0], item[1].id),
                reverse=True,
            )
            if score > 0
        ]
        semantic_ids = await self._semantic_ranking(language, query, entries)
        ranked = self._fuse(keyword_ranked, semantic_ids, entries)
        if property_id is not None and reserved_property_slots > 0:
            reserved = [entry for entry in ranked if entry.scope == "property"][
                :reserved_property_slots
            ]
            # 专属条目移到最前，占用同一份预算；其余仍按相关度排序。
            ranked = [*reserved, *(entry for entry in ranked if entry not in reserved)]
            limit += len(reserved)
        snippets: list[KnowledgeSnippet] = []
        used_chars = 0
        budget_skipped = 0
        matched = 0
        for entry in ranked:
            if len(snippets) >= max(0, limit):
                break
            matched += 1
            question = entry.question_en if language is Language.EN else entry.question_zh
            answer = entry.answer_en if language is Language.EN else entry.answer_zh
            item_chars = len(entry.category) + len(question) + len(answer)
            if used_chars + item_chars > max(0, char_budget):
                budget_skipped += 1
                continue
            snippets.append(
                KnowledgeSnippet(
                    source_id=entry.id,
                    category=entry.category,
                    question=question,
                    answer=answer,
                    scope=entry.scope,
                    property_id=entry.property_id,
                    valid_from=entry.valid_from,
                    valid_until=entry.valid_until,
                    conditional=bool(getattr(entry, "trigger_any", None)),
                )
            )
            used_chars += item_chars
        if budget_skipped:
            # 只记数量：相关知识因预算未能交给模型，不等于知识库缺这条知识。
            logger.info(
                "审核知识因字符预算未入选：budget_skipped=%s selected=%s",
                budget_skipped,
                len(snippets),
            )
        return KnowledgeRetrieval(
            snippets=[card_snippet, *snippets] if card_snippet is not None else snippets,
            budget_skipped=budget_skipped,
            matched=matched,
        )

    async def room_profiles(self) -> list[tuple[int, str | None, str]] | None:
        """启用房源的（编号, room_number, 标题）；仓储不支持或读取失败时返回空值并记录告警。

        空值与「成功读到空表」不同：点名的房号按无法核对处理，静态问题保守回未确认、不转交，
        也不对客人断言房间不存在（实施审查 IRI-R4）。
        """
        if not isinstance(self._repository, PropertyRoomRepository):
            return None
        try:
            return await self._repository.list_room_profiles()
        except Exception as error:
            logger.warning(
                "房号资料读取失败，本轮房号无法核对：error_type=%s", type(error).__name__
            )
            return None

    async def _property_card_snippet(
        self, property_id: int | None, language: Language
    ) -> KnowledgeSnippet | None:
        """确定了房间且仓储支持时读取房源卡片；读取失败不影响知识检索。"""
        if property_id is None or not isinstance(self._repository, PropertyCardRepository):
            return None
        try:
            card = await self._repository.get_property_card(property_id)
        except Exception as error:
            logger.warning("房源卡片读取失败，本轮不附卡片：error_type=%s", type(error).__name__)
            return None
        return property_card_snippet(card, language) if card is not None else None

    @staticmethod
    def _fuse(
        keyword_ranked: list[KnowledgeRecord],
        semantic_ids: list[int],
        entries: list[KnowledgeRecord],
    ) -> list[KnowledgeRecord]:
        """按倒数排名融合关键词与语义两路结果；没有语义结果时保持关键词顺序。

        只有关键词命中或语义相似度达到下限的条目才参与；同分时关键词名次在前，
        再按编号，保证结果可复现。
        """
        if not semantic_ids:
            return keyword_ranked
        by_id = {entry.id: entry for entry in entries}
        keyword_rank = {entry.id: index for index, entry in enumerate(keyword_ranked)}
        semantic_rank = {
            entry_id: index for index, entry_id in enumerate(semantic_ids) if entry_id in by_id
        }
        candidates = set(keyword_rank) | set(semantic_rank)

        def fused_score(entry_id: int) -> float:
            """两路名次各自贡献 1/(k+名次)，只出现在一路的只拿该路的分。"""
            score = 0.0
            if entry_id in keyword_rank:
                score += 1 / (RRF_K + keyword_rank[entry_id] + 1)
            if entry_id in semantic_rank:
                score += 1 / (RRF_K + semantic_rank[entry_id] + 1)
            return score

        ordered = sorted(
            candidates,
            key=lambda entry_id: (
                -fused_score(entry_id),
                keyword_rank.get(entry_id, len(keyword_rank)),
                entry_id,
            ),
        )
        return [by_id[entry_id] for entry_id in ordered]
