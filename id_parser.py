"""Parser for player identifiers and polite Russian buyer auto-reply templates."""
from __future__ import annotations

import re
from typing import Any

ZONE_ALIASES: dict[str, str] = {
    "europe": "Europe",
    "eu": "Europe",
    "европа": "Europe",
    "еу": "Europe",
    "asia": "Asia",
    "азия": "Asia",
    "america": "America",
    "us": "America",
    "na": "America",
    "америка": "America",
    "сша": "America",
    "sea": "SEA",
    "юва": "SEA",
    "hmt": "HMT",
    "hk": "HMT",
    "tw": "HMT",
}

_FIELD_ALIASES: dict[str, str] = {
    "player_id": "player_id",
    "playerid": "player_id",
    "id игрока": "player_id",
    "игровой id": "player_id",
    "ваш id": "player_id",
    "uid игрока": "player_id",
    "игрока": "player_id",
    "uid": "player_id",
    "id": "player_id",
    "айди": "player_id",
    "ид": "player_id",
    "юид": "player_id",
    "акк": "player_id",
    "аккаунт": "player_id",
    "zone_id": "zone_id",
    "zoneid": "zone_id",
    "zone id": "zone_id",
    "server id": "zone_id",
    "id сервера": "zone_id",
    "игровой сервер": "zone_id",
    "сервера": "zone_id",
    "zone": "zone_id",
    "server_id": "zone_id",
    "serverid": "zone_id",
    "server": "zone_id",
    "srv": "zone_id",
    "зона": "zone_id",
    "сервер": "zone_id",
    "серв": "zone_id",
    "регион": "zone_id",
}

_EXPLICIT_PAIR_RE = re.compile(
    r"(?<![a-zа-яё0-9_])([a-zа-яё_][a-zа-яё_ ]{1,24}?)\s*(?:=|:)\s*([0-9a-zа-яё_-]{2,32})",
    re.IGNORECASE,
)
_EXPLICIT_SPACE_RE = re.compile(
    r"(?<![a-zа-яё0-9_])"
    r"(player_id|playerid|uid|id|айди|ид|юид|zone_id|zoneid|zone|server_id|serverid|server|srv|зона|сервер|серв|регион)"
    r"\s+([0-9a-zа-яё_-]{3,32})(?=$|[\s,;.!?])",
    re.IGNORECASE,
)
_PAREN_PAIR_RE = re.compile(
    r"(?<!\d)(\d{5,15})\s*[\(\[\{]\s*([0-9]{3,6}|[a-zA-Zа-яА-ЯёЁ]{2,12})\s*[\)\]\}]"
)
_SEP_PAIR_RE = re.compile(
    r"(?<!\d)(\d{5,15})\s*(?:[/\-_,;:\s]+)\s*([0-9]{3,6}|[a-zA-Zа-яА-ЯёЁ]{2,12})(?![0-9a-zA-Zа-яА-ЯёЁ])"
)
_REV_NUM_PAIR_RE = re.compile(
    r"(?<!\d)[\(\[\{]?\s*(\d{3,5})\s*[\)\]\}]?\s*(?:[/\-_,;:\s]+)\s*(\d{6,15})(?!\d)"
)
_REV_ALIAS_PAIR_RE = re.compile(
    r"(?<![a-zа-яё0-9])([a-zA-Zа-яА-ЯёЁ]{2,12})\s*[\(\[\{\s/,:;-]+\s*(\d{5,15})\s*[\)\]\}]?(?!\d)"
)
_STANDALONE_ZONE_NUM_RE = re.compile(r"^\s*[\(\[\{]?\s*(\d{3,5})\s*[\)\]\}]?\s*$")
_STANDALONE_ZONE_ALIAS_RE = re.compile(
    r"^\s*[\(\[\{]?\s*([a-zA-Zа-яА-ЯёЁ]{2,12})\s*[\)\]\}]?\s*$"
)
_SINGLE_ID_RE = re.compile(r"(?<!\d)(\d{5,16})(?!\d)")
_LONG_PLAYER_ID_RE = re.compile(r"(?<!\d)(\d{6,16})(?!\d)")

_ONLINE_QUESTION_RE = re.compile(
    r"\b("
    r"тут[а]?|онлайн|в\s+сети|на\s+месте|здес[ь]?|свобод(?:ен|на|ны)|в\s+наличии|"
    r"работаеш[ь]?|работаете|работает|актуальн[оа]|жив(?:ой)?|"
    r"выдаш[ь]?|выда[её]те|кинеш[ь]?|отправиш[ь]?|пополниш[ь]?|"
    r"сделаеш[ь]?(?:\s+(?:сейчас|щас|сецчпс))?|"
    r"можеш[ь]?\s+(?:сейчас|щас|выдать)|"
    r"(?:можно|могу)\s+(?:сейчас|щас|купить|приобрести|заказать)|"
    r"есть\s+кто|не\s+спиш[ь]?"
    r")\b",
    re.IGNORECASE,
)
_ONLINE_STOP_RE = re.compile(
    r"("
    r"не\s*работа(?:ет|ит)|не\s*заход|не\s*вход|не\s*пуска|не\s*подход|"
    r"замен|возврат|верни|манибек|порол|парол|ошибк|забан|в\s*бане|"
    r"гвард|guard|просит\s*код|код\s*просит|скидк|торг|"
    r"уже\s+(?:купил\w*|оплатил\w*)|(?:я\s+)?оплатил\w*(?:\s+заказ)?|"
    r"жду\s+(?:выдач\w*|товар|ключ|ссылк\w*|активац\w*)"
    r")",
    re.IGNORECASE,
)
_PREORDER_SPAM_RE = re.compile(
    r"(https?://|t\.me/|накруч|скупа|скупк|пиар|реклам|взаимн|подписк\w*\s+на\s+канал)",
    re.IGNORECASE,
)
_SELLER_MESSAGE_RE = re.compile(
    r"("
    r"спасибо\s+за\s+(?:покупк\w*|заказ\w*)|"
    r"благодар\w*\s+за\s+(?:покупк\w*|заказ\w*)|"
    r"(?<!на\s)ваш\w*\s+(?:заказ|товар|ключ|ссылк\w*|аккаунт|инвайт|подписк\w*)|"
    r"по\s+вашему\s+заказу|"
    r"ссылк\w*\s+(?:для\s+активации|приглашени\w*)|"
    r"ключ\s+активации|"
    r"данные\s+(?:от|для\s+входа)|"
    r"(?:подтверди(?:те)?|закрой(?:те)?)\s+(?:выполнение\s+)?(?:заказ\w*|получени\w*|сделк\w*)|"
    r"раздел\s+[«\"]?покупки|"
    r"выдача\s+кода\s+происходит\s+автоматически|"
    r"остав(?:ь|ьте)\s+отзыв|"
    r"не\s+забудь(?:те)?\s+(?:подтвердить|оставить\s+отзыв)|"
    r"(?:сейчас|скоро)\s+выдам|"
    r"выдам\s+в\s+течени|"
    r"приступаю\s+к\s+выполнени|"
    r"ожидайте\s+(?:выдачи|активации)|"
    r"заказ\s+(?:выполнен|готов|выдан)|"
    r"(?:пришлите|отправьте|скиньте|напишите)\s+(?:ваш|свой|почту|логин|ник|данные)"
    r")",
    re.IGNORECASE,
)
_PREORDER_ID_ONLY_RE = re.compile(
    r"^\s*(?:(?:мой\s+)?(?:player\s*)?(?:u?id|айди|ид|zone\s*id|сервер)\s*[:=\-]?\s*)?[\d\s()\[\]{}/_-]{4,32}\s*$",
    re.IGNORECASE,
)
_ACK_ONLY_RE = re.compile(
    r"^\s*(?:"
    r"ок|окей|ok|okay|понял|поняла|понятно|ясно|ясненько|"
    r"спс|спасибо(?:\s+большое)?|благодарю|хорошо|ладно|добро|"
    r"угу|ага|да|нет|круто|супер|отлично|топ|норм|принял|"
    r"\+rep|отзыв\s+остав\w*"
    r")[\s!.,)?]*$",
    re.IGNORECASE,
)
_CYRILLIC_CHAR_RE = re.compile(r"[а-я]")
_LATIN_TO_CYRILLIC_LOOKALIKES = str.maketrans(
    {
        "a": "а",
        "c": "с",
        "e": "е",
        "k": "к",
        "m": "м",
        "o": "о",
        "p": "р",
        "t": "т",
        "x": "х",
        "y": "у",
    }
)
_WORD_TOKEN_RE = re.compile(r"[0-9a-zа-я+]+", re.IGNORECASE)

_ONLINE_EXACT_SLANG = frozenset(
    {
        "ку",
        "кю",
        "qq",
        "q",
        "hi",
        "yo",
        "йо",
        "йоу",
        "ау",
        "эй",
        "прив",
        "пр",
        "прыв",
        "даров",
        "дарова",
        "здаров",
        "здарова",
        "дороу",
        "дароу",
        "дратути",
        "салам",
        "ассалам",
        "хай",
        "хей",
        "хелло",
        "тут",
        "тута",
        "туть",
        "ща",
        "щас",
        "щяс",
        "онл",
        "алло",
        "але",
        "жив",
        "tyt",
        "tut",
        "priv",
        "ky",
    }
)
_ONLINE_FUZZY_WORDS = frozenset(
    {
        "привет",
        "приветик",
        "приветствую",
        "здравствуй",
        "здравствуйте",
        "здрасте",
        "здрасьте",
        "здорово",
        "добрый",
        "онлайн",
        "онлаин",
        "онлине",
        "месте",
        "здесь",
        "здеся",
        "свободен",
        "свободна",
        "свободны",
        "наличии",
        "работаешь",
        "работаете",
        "работает",
        "актуально",
        "актуален",
        "актуальна",
        "выдашь",
        "выдаете",
        "кинешь",
        "отправишь",
        "скинешь",
        "пополнишь",
        "сделаешь",
        "можешь",
        "можно",
        "приобрести",
        "купить",
        "заказать",
        "сейчас",
        "сечас",
        "сичас",
        "сецчпс",
        "живой",
        "спишь",
        "ответь",
        "ответишь",
        "privet",
        "onlain",
        "online",
    }
)
_STOP_FUZZY_WORDS = frozenset(
    {
        "замена",
        "замену",
        "заменить",
        "возврат",
        "верни",
        "верните",
        "манибек",
        "пароль",
        "пороль",
        "ошибка",
        "ошибку",
        "забанен",
        "забанили",
        "скидка",
        "скидку",
        "торг",
        "невалид",
        "инвалид",
    }
)
_NEGATED_WORK_WORDS = frozenset(
    {
        "работает",
        "работат",
        "рабочий",
        "пашет",
        "заходит",
        "входит",
        "пускает",
        "подходит",
        "запускается",
    }
)
_ACK_EXACT_WORDS = frozenset(
    {
        "ок",
        "оки",
        "оке",
        "океи",
        "окей",
        "ok",
        "okay",
        "пон",
        "спс",
        "сяб",
        "сяп",
        "угу",
        "ага",
        "да",
        "нет",
        "не",
        "топ",
        "норм",
        "ясн",
        "+rep",
    }
)
_ACK_FUZZY_WORDS = frozenset(
    {
        "окей",
        "okay",
        "понял",
        "поняла",
        "понятно",
        "ясно",
        "ясненько",
        "ладно",
        "добро",
        "круто",
        "супер",
        "спасибо",
        "благодарю",
        "хорошо",
        "отлично",
        "принял",
        "нормик",
        "пойдет",
    }
)
_ACK_MODIFIERS = frozenset({"большое", "огромное", "тебе", "вам", "все", "всего"})

_TOPIC_GEMINI_FUZZY = frozenset(
    {"gemini", "джемини", "гемини", "гемни", "гугл", "аутентификатор", "аунтификатор", "резервный", "резервные", "authenticator"}
)
_TOPIC_SERVICES_FUZZY = frozenset(
    {"телеграм", "телеграмм", "дискорд", "майнкрафт", "плагин", "плагины", "роблокс", "скрипт", "скрипты", "превью", "обложка", "аватарка", "дизайн", "оформление"}
)
_TOPIC_WARRANTY_FUZZY = frozenset(
    {"гарантия", "гарантии", "гарантию", "безопасно", "безопасность", "обман", "развод", "официально", "официальное", "проходит"}
)
_TOPIC_TIMING_FUZZY = frozenset(
    {"долго", "ждать", "быстро", "времени", "время", "выдачи", "скоро"}
)
_TOPIC_TOPUP_EXACT = frozenset({"id", "uid", "ид", "uc", "юси", "уц", "млбб", "wos", "idv", "hok", "wor", "pubg", "mlbb"})
_TOPIC_TOPUP_FUZZY = frozenset(
    {"айди", "аиди", "сервер", "сервера", "регион", "алмазы", "алмазов", "пополнение", "пополнить", "донат", "пабг", "пубг", "фрост", "голд", "токены", "токенов", "wuwa", "tarisland"}
)
_TOPIC_GEMINI_RE = re.compile(
    r"(gemini|джемини|google\s*(?:ai|one)|ai\s*pro|2fa|two[- ]?factor|authenticator|аутентификатор|резервн\w*\s*код\w*|family\s*link)",
    re.IGNORECASE,
)
_TOPIC_SERVICES_RE = re.compile(
    r"(телеграм\w*\s*бот|telegram\s*бот|tg\s*бот|дискорд|discord|майнкрафт|minecraft|плагин\w*|роблокс|roblox|lua|скрипт\w*|превью|обложк\w*|аватар\w*|дизайн|оформлени\w*\s*(?:стим|steam|профил)|под\s+ключ|бот\s+на\s+python)",
    re.IGNORECASE,
)
_TOPIC_WARRANTY_RE = re.compile(
    r"(гарант\w*|безопасн\w*|не\s*обман|обман|скам|развод|не\s*забан|бан\s+не|как\s+проход\w*|каким\s+способ\w*|официал\w*|нужен\s+ли\s+парол|вход\s+в\s+аккаунт|без\s+входа)",
    re.IGNORECASE,
)
_TOPIC_TIMING_RE = re.compile(
    r"(долго|сколько\s+ждать|как\s+быстро|скольк\w*\s+по\s+времен|за\s+сколько|время\s+выдач|быстро\s+выда|долго\s+ли)",
    re.IGNORECASE,
)
_TOPIC_TOPUP_ID_RE = re.compile(
    r"\b(id|uid|айди|ид|zone|сервер|регион|mlbb|млбб|pubg|пабг|uc|юси|алмаз\w*|diamonds?|frost\s*stars?|морозн\w*|blood\s*strike|gold|tokens?|echoes|lunite|wuwa|tarisland|wos|idv|hok|wor|пополн\w*|донат\w*)\b",
    re.IGNORECASE,
)


def _normalize_zone(token: str) -> str:
    cleaned = token.strip()
    return ZONE_ALIASES.get(cleaned.lower(), cleaned)


def _is_valid_zone_token(token: str) -> bool:
    t = token.strip()
    if t.isdigit():
        return 3 <= len(t) <= 6
    return t.lower() in ZONE_ALIASES


def _parse_explicit_fields(text: str, required_fields: list[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    req_lower = {f.lower(): f for f in required_fields}

    for line in text.splitlines():
        for regex in (_EXPLICIT_PAIR_RE, _EXPLICIT_SPACE_RE):
            for match in regex.finditer(line):
                raw_key = " ".join(match.group(1).strip().lower().split())
                raw_val = match.group(2).strip()
                canonical = req_lower.get(raw_key) or _FIELD_ALIASES.get(raw_key)
                if not canonical and " " in raw_key:
                    last_word = raw_key.split()[-1]
                    canonical = req_lower.get(last_word) or _FIELD_ALIASES.get(last_word)
                if not canonical or canonical not in required_fields:
                    continue
                if canonical == "zone_id":
                    if _is_valid_zone_token(raw_val) or raw_key in req_lower:
                        found.setdefault(canonical, _normalize_zone(raw_val))
                elif canonical == "player_id":
                    if len(raw_val) >= 5:
                        found.setdefault(canonical, raw_val)
                else:
                    found.setdefault(canonical, raw_val)
    return found


def parse_requirements(text: str, required_fields: list[str]) -> dict[str, str] | None:
    if not required_fields:
        return {}
    cleaned = (text or "").strip()
    if not cleaned:
        return None

    explicit = _parse_explicit_fields(cleaned, required_fields)
    if all(field in explicit for field in required_fields):
        return {field: explicit[field] for field in required_fields}

    if required_fields == ["player_id", "zone_id"]:
        for regex in (_PAREN_PAIR_RE, _SEP_PAIR_RE):
            for match in regex.finditer(cleaned):
                pid, raw_zone = match.group(1).strip(), match.group(2).strip()
                if _is_valid_zone_token(raw_zone):
                    return {"player_id": pid, "zone_id": _normalize_zone(raw_zone)}

        for match in _REV_NUM_PAIR_RE.finditer(cleaned):
            raw_zone, pid = match.group(1).strip(), match.group(2).strip()
            if _is_valid_zone_token(raw_zone):
                return {"player_id": pid, "zone_id": raw_zone}

        for match in _REV_ALIAS_PAIR_RE.finditer(cleaned):
            raw_zone, pid = match.group(1).strip(), match.group(2).strip()
            if raw_zone.lower() in ZONE_ALIASES:
                return {"player_id": pid, "zone_id": _normalize_zone(raw_zone)}

        return None

    if required_fields == ["player_id"]:
        if "player_id" in explicit:
            return {"player_id": explicit["player_id"]}
        match = _SINGLE_ID_RE.search(cleaned)
        if match:
            return {"player_id": match.group(1)}
        return None

    return None


def parse_partial_field(text: str, required_fields: list[str]) -> dict[str, str]:
    """Extract a single partial field when buyer splits player_id and zone_id across messages."""
    if required_fields != ["player_id", "zone_id"]:
        return {}
    cleaned = (text or "").strip()
    if not cleaned:
        return {}

    explicit = _parse_explicit_fields(cleaned, required_fields)
    if explicit:
        return explicit

    m_num_zone = _STANDALONE_ZONE_NUM_RE.fullmatch(cleaned)
    if m_num_zone:
        return {"zone_id": m_num_zone.group(1)}

    m_alias_zone = _STANDALONE_ZONE_ALIAS_RE.fullmatch(cleaned)
    if m_alias_zone and m_alias_zone.group(1).lower() in ZONE_ALIASES:
        return {"zone_id": _normalize_zone(m_alias_zone.group(1))}

    m_pid = _LONG_PLAYER_ID_RE.search(cleaned)
    if m_pid:
        return {"player_id": m_pid.group(1)}

    return {}


def has_partial_player_id_only(text: str, required_fields: list[str]) -> bool:
    """True when game requires player_id + zone_id, but buyer only sent player_id."""
    if required_fields != ["player_id", "zone_id"]:
        return False
    cleaned = (text or "").strip()
    if not cleaned or parse_requirements(cleaned, required_fields) is not None:
        return False
    return _SINGLE_ID_RE.search(cleaned) is not None


def _collapse_repeats(word: str) -> str:
    if not word:
        return ""
    out = [word[0]]
    for ch in word[1:]:
        if ch != out[-1]:
            out.append(ch)
    return "".join(out)


def _normalize_mixed_token(token: str) -> str:
    if _CYRILLIC_CHAR_RE.search(token):
        return token.translate(_LATIN_TO_CYRILLIC_LOOKALIKES)
    return token


def _normalize_chat_text(text: str) -> str:
    raw = " ".join((text or "").strip().lower().replace("ё", "е").split())
    if not raw:
        return ""
    parts: list[str] = []
    for tok in raw.split():
        parts.append(_normalize_mixed_token(tok))
    return " ".join(parts)


def _extract_word_tokens(text: str) -> list[str]:
    norm = _normalize_chat_text(text)
    if not norm:
        return []
    return [tok for tok in _WORD_TOKEN_RE.findall(norm) if not tok.isdigit()]


def _damerau_levenshtein(a: str, b: str, max_dist: int = 2) -> int:
    la, lb = len(a), len(b)
    if abs(la - lb) > max_dist:
        return max_dist + 1
    if a == b:
        return 0
    dp = [[0] * (lb + 1) for _ in range(la + 1)]
    for i in range(la + 1):
        dp[i][0] = i
    for j in range(lb + 1):
        dp[0][j] = j
    for i in range(1, la + 1):
        row_min = max_dist + 1
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            val = min(
                dp[i - 1][j] + 1,
                dp[i][j - 1] + 1,
                dp[i - 1][j - 1] + cost,
            )
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                val = min(val, dp[i - 2][j - 2] + 1)
            dp[i][j] = val
            row_min = min(row_min, val)
        if row_min > max_dist:
            return max_dist + 1
    return dp[la][lb]


def fuzzy_token_match(
    token: str,
    *,
    exact_words: frozenset[str] = frozenset(),
    fuzzy_words: frozenset[str] | set[str] | tuple[str, ...] = (),
) -> bool:
    """Match a single normalized token against exact slang/short words or typo-tolerant vocabulary."""
    t = _normalize_mixed_token(token.lower().replace("ё", "е"))
    tc = _collapse_repeats(t)
    if not t or t.isdigit():
        return False
    if t in exact_words or tc in exact_words or t in fuzzy_words or tc in fuzzy_words:
        return True

    for cand in (t, tc):
        if len(cand) < 4:
            continue
        for target in fuzzy_words:
            if len(target) < 4:
                continue
            max_d = 1 if (len(cand) <= 5 or len(target) <= 5) else 2
            if cand[0] != target[0] and sorted(cand[:2]) != sorted(target[:2]):
                max_d = min(max_d, 1)
            if abs(len(cand) - len(target)) > max_d:
                continue
            dist = _damerau_levenshtein(cand, target, max_d)
            if dist > max_d:
                continue
            min_ratio = 0.72 if dist >= 2 else 0.66
            if (1.0 - dist / max(len(cand), len(target))) < min_ratio:
                continue
            if len(cand) <= 4 and len(target) <= 4:
                if cand[0] == target[0] or sorted(cand) == sorted(target):
                    return True
            else:
                return True
    return False


def _tokens_match_vocab(
    tokens: list[str],
    *,
    exact_words: frozenset[str] = frozenset(),
    fuzzy_words: frozenset[str] | set[str] | tuple[str, ...] = (),
) -> bool:
    return any(
        fuzzy_token_match(tok, exact_words=exact_words, fuzzy_words=fuzzy_words)
        for tok in tokens
    )


def _has_stop_words(cleaned: str, tokens: list[str]) -> bool:
    if _ONLINE_STOP_RE.search(cleaned):
        return True
    if _tokens_match_vocab(tokens, fuzzy_words=_STOP_FUZZY_WORDS):
        return True
    for idx, tok in enumerate(tokens):
        if tok.startswith("не") and len(tok) >= 6:
            if fuzzy_token_match(tok[2:], fuzzy_words=_NEGATED_WORK_WORDS):
                return True
        if idx < len(tokens) - 1 and tok in ("не", "ни"):
            if fuzzy_token_match(tokens[idx + 1], fuzzy_words=_NEGATED_WORK_WORDS):
                return True
    return False


def _is_ack_only(cleaned: str, tokens: list[str]) -> bool:
    if _ACK_ONLY_RE.match(cleaned):
        return True
    if not tokens or len(tokens) > 4:
        return False
    has_ack = False
    for tok in tokens:
        if fuzzy_token_match(tok, exact_words=_ACK_EXACT_WORDS, fuzzy_words=_ACK_FUZZY_WORDS):
            has_ack = True
        elif fuzzy_token_match(tok, fuzzy_words=_ACK_MODIFIERS):
            continue
        else:
            return False
    return has_ack


def is_online_check_message(text: str) -> bool:
    """True when a prospective buyer sends a short 'are you online?' check or slang greeting."""
    cleaned = _normalize_chat_text(text)
    if not cleaned or len(cleaned) > 120:
        return False
    tokens = _extract_word_tokens(cleaned)
    if not tokens or len(tokens) > 7:
        return False
    if (
        _has_stop_words(cleaned, tokens)
        or _PREORDER_SPAM_RE.search(cleaned)
        or _SELLER_MESSAGE_RE.search(cleaned)
        or _is_ack_only(cleaned, tokens)
    ):
        return False
    if _ONLINE_QUESTION_RE.search(cleaned) is not None:
        return True
    return _tokens_match_vocab(
        tokens,
        exact_words=_ONLINE_EXACT_SLANG,
        fuzzy_words=_ONLINE_FUZZY_WORDS,
    )


def is_pre_order_message(text: str) -> bool:
    """True for non-spam pre-order buyer inquiries before any purchase exists."""
    return not is_pre_order_blocked(text)


def is_pre_order_blocked(text: str) -> bool:
    """True when message contains spam, stop-words (refund/error/discount), or is an ID/ack."""
    cleaned = _normalize_chat_text(text)
    if not cleaned or len(cleaned) > 300:
        return True
    tokens = _extract_word_tokens(cleaned)
    if (
        _has_stop_words(cleaned, tokens)
        or _PREORDER_SPAM_RE.search(cleaned)
        or _SELLER_MESSAGE_RE.search(cleaned)
    ):
        return True
    if _PREORDER_ID_ONLY_RE.match(cleaned) or _is_ack_only(cleaned, tokens):
        return True
    return False


def classify_pre_order_topic(text: str) -> str:
    """Classify a pre-order inquiry into a topic key for targeted auto-replies."""
    cleaned = _normalize_chat_text(text)
    tokens = _extract_word_tokens(cleaned)
    if _TOPIC_GEMINI_RE.search(cleaned) or _tokens_match_vocab(tokens, fuzzy_words=_TOPIC_GEMINI_FUZZY):
        return "gemini_3m"
    if _TOPIC_SERVICES_RE.search(cleaned) or _tokens_match_vocab(tokens, fuzzy_words=_TOPIC_SERVICES_FUZZY):
        return "services"
    if _TOPIC_WARRANTY_RE.search(cleaned) or _tokens_match_vocab(tokens, fuzzy_words=_TOPIC_WARRANTY_FUZZY):
        return "warranty"
    if _TOPIC_TIMING_RE.search(cleaned) or _tokens_match_vocab(tokens, fuzzy_words=_TOPIC_TIMING_FUZZY):
        return "timing"
    if _TOPIC_TOPUP_ID_RE.search(cleaned) or _tokens_match_vocab(
        tokens, exact_words=_TOPIC_TOPUP_EXACT, fuzzy_words=_TOPIC_TOPUP_FUZZY
    ):
        return "topup_id"
    return "online_general"


def format_pre_order_reply(
    topic: str,
    *,
    mode: str = "normal",
    custom_greeting: str = "",
    away_text: str = "",
) -> str:
    """Build a polite, topic-aware pre-order reply without exposing supplier internals."""
    if str(mode or "normal").strip().lower() == "away":
        custom_away = (away_text or "").strip()
        if custom_away:
            return custom_away
        return (
            "Здравствуйте! Сейчас я временно отошёл, но скоро буду на месте и сразу выполню заказ. "
            "Можете оформить покупку и заранее оставить нужные данные в чате — бот всё сохранит в очередь."
        )

    if topic == "gemini_3m":
        return (
            "Здравствуйте! Да, я на месте. Подписка Gemini Pro (3 мес.) оформляется на ваш Google-аккаунт "
            "(нужны Gmail, пароль и ключ 2FA или 2 разных 8-значных резервных кода; аккаунт должен быть без Family Link "
            "и без активной/бывшей подписки Google One).\n"
            "Оформляйте заказ — бот сразу запросит данные и поставит активацию в очередь."
        )
    if topic == "services":
        return (
            "Здравствуйте! Да, я на месте. Оформляйте заказ и сразу опишите здесь вашу задачу / ТЗ "
            "(платформа, нужный функционал или примеры) — посмотрим детали и приступим к работе."
        )
    if topic == "warranty":
        return (
            "Здравствуйте! Пополнение официальное, без входа в ваш игровой аккаунт (только по Player ID / UID) — "
            "это полностью безопасно. После оплаты данные проверяются перед отправкой, вся история заказа фиксируется в чате."
        )
    if topic == "timing":
        return (
            "Здравствуйте! Да, я на месте. Заказы выполняю быстро — обычно пополнение занимает 1–5 минут "
            "после оплаты и получения нужных данных. Можете оформлять заказ!"
        )
    if topic == "topup_id":
        return (
            "Здравствуйте! Да, я на месте — оформляйте заказ и сразу присылайте ваш Player ID "
            "(и сервер/Zone ID, если он нужен в игре), выполню за 1–5 минут."
        )

    custom = (custom_greeting or "").strip()
    if custom:
        return custom
    return format_online_greeting()


def should_auto_reply_pre_order(text: str, *, has_order_history: bool = False) -> bool:
    """Decide whether to send the polite 'I am here, go ahead and order' auto-reply."""
    if is_online_check_message(text):
        return True
    if not has_order_history and is_pre_order_message(text):
        return True
    return False


def format_requirements(reqs: dict[str, str]) -> str:
    if not reqs:
        return "не указаны"
    if "player_id" in reqs and "zone_id" in reqs and len(reqs) == 2:
        return f"{reqs['player_id']} ({reqs['zone_id']})"
    return ", ".join(f"{k}={v}" for k, v in reqs.items())


def format_ask_message(product: dict[str, Any] | None) -> str:
    if not product:
        return (
            "Здравствуйте! Спасибо за заказ. Напишите, пожалуйста, данные для пополнения "
            "(Player ID и сервер/Zone ID, если он нужен в вашей игре) — сразу приступлю к выполнению."
        )
    fields = list(product.get("required_fields") or [])
    game = str(product.get("game") or product.get("name") or "игры")
    if fields == ["player_id", "zone_id"]:
        if "wuthering" in game.lower():
            return (
                f"Здравствуйте! Спасибо за заказ ({game}). Пришлите, пожалуйста, ваш UID и сервер "
                "(например: 901234567 Europe)."
            )
        return (
            f"Здравствуйте! Спасибо за заказ ({game}). Пришлите, пожалуйста, ваш Player ID и Zone ID "
            "(число в скобках рядом с ID, например: 123456789 1234)."
        )
    if fields == ["player_id"]:
        return (
            f"Здравствуйте! Спасибо за заказ ({game}). Пришлите, пожалуйста, ваш Player ID "
            "(только цифры, например: 123456789)."
        )
    if not fields:
        return "Здравствуйте! Спасибо за заказ. Заказ принят в работу, скоро отправлю результат."
    fields_str = ", ".join(fields)
    return f"Здравствуйте! Спасибо за заказ ({game}). Укажите, пожалуйста: {fields_str}."


def format_received_id_message(reqs: dict[str, str], player_name: str | None = None) -> str:
    req_str = format_requirements(reqs)
    if player_name:
        return (
            f"Спасибо, данные получены! Найден аккаунт: {player_name} ({req_str}). "
            "Проверьте, пожалуйста, ник — если ошиблись в ID, сразу напишите правильный. "
            "Если всё верно — ожидайте, пополнение займёт 1–5 минут."
        )
    return (
        f"Спасибо, данные получены ({req_str})! "
        "Заказ передан на выполнение — обычно это занимает 1–5 минут, ожидайте."
    )


def format_missing_zone_message(product: dict[str, Any] | None) -> str:
    game = str((product or {}).get("game") or "")
    if "wuthering" in game.lower():
        return (
            "Вижу ваш UID, но не хватает сервера. Напишите, пожалуйста, сервер "
            "(например: Europe или Asia) либо UID вместе с сервером."
        )
    return (
        "Вижу ваш Player ID, но для пополнения также нужен Zone ID (число в скобках рядом с ID). "
        "Пришлите его (например: 1234)."
    )


def format_missing_player_id_message(zone_id: str, product: dict[str, Any] | None) -> str:
    game = str((product or {}).get("game") or "")
    if "wuthering" in game.lower():
        return (
            f"Вижу ваш сервер ({zone_id}), теперь пришлите, пожалуйста, ваш UID "
            "(цифры из профиля, например: 901234567)."
        )
    return (
        f"Вижу ваш Zone ID ({zone_id}), теперь пришлите, пожалуйста, основной Player ID "
        "(длинное число без скобок, например: 123456789)."
    )


def format_invalid_player_message(reqs: dict[str, str]) -> str:
    req_str = format_requirements(reqs)
    return (
        f"Не удалось найти игровой аккаунт по данным {req_str}. "
        "Проверьте, пожалуйста, правильность Player ID и сервера/Zone ID и отправьте их ещё раз."
    )


def format_completed_buyer_message(vouchers: Any = None) -> str:
    if vouchers:
        v_text = ", ".join(str(x) for x in vouchers) if isinstance(vouchers, list) else str(vouchers)
        return (
            f"Готово! Ваш код / ваучер:\n{v_text}\n\n"
            "Проверьте активацию и, пожалуйста, нажмите кнопку «Подтвердить выполнение заказа» "
            "на странице заказа. Буду рад вашему отзыву!"
        )
    return (
        "Готово! Пополнение успешно выполнено — проверьте, пожалуйста, начисление в игре.\n"
        "Не забудьте нажать кнопку «Подтвердить выполнение заказа» на странице заказа. "
        "Спасибо за покупку, буду рад отзыву!"
    )


def format_online_greeting() -> str:
    return (
        "Здравствуйте! Да, я на месте — можете оформлять заказ. "
        "После оплаты бот сразу подскажет, какие данные понадобятся (или напишите, какой лот вас интересует)."
    )


_G3M_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_G3M_PASS_LABEL_RE = re.compile(
    r"(?:^|\s)(?:парол[ья]|password|pass|пасс|pwd)\s*(?:=|:|-|\s)\s*(\S+)",
    re.IGNORECASE,
)
_G3M_SECRET_LABEL_RE = re.compile(
    r"(?:^|\s)(?:2fa|totp|authenticator|secret(?:_key)?|секрет|ключ(?:\s*2fa)?)\s*(?:=|:|-|\s)\s*([A-Za-z2-7=\s]{12,72})",
    re.IGNORECASE,
)
_G3M_BACKUP_8_RE = re.compile(r"(?<!\d)(\d{8})(?!\d)")
_G3M_BASE32_TOKEN_RE = re.compile(r"^[A-Za-z2-7=]{16,64}$")
_G3M_CONFIRM_WORDS = {
    "да",
    "верно",
    "точно",
    "подтверждаю",
    "подтвердить",
    "подтверждено",
    "ок",
    "окей",
    "ok",
    "okay",
    "yes",
    "y",
    "+",
    "++",
    "го",
    "начинай",
    "запускай",
    "все верно",
    "всё верно",
    "все точно",
    "всё точно",
    "да все верно",
    "да всё верно",
    "да точно",
}


def is_g3m_confirmation_message(text: str) -> bool:
    raw = (text or "").strip().lower().replace("ё", "е")
    if not raw or "?" in raw:
        return False
    cleaned = " ".join(re.sub(r"[!.,]+", " ", raw).split())
    if not cleaned or len(cleaned) > 45:
        return False
    if re.search(r"\b(не|нет|ошиб|исправ|подожд|стой|отмен)\b", cleaned):
        return False
    if cleaned in _G3M_CONFIRM_WORDS:
        return True
    words = cleaned.split()
    if len(words) <= 5 and (
        words[0] in ("да", "ок", "окей", "ok", "yes", "ага", "угу", "верно", "точно")
        or any(w.startswith("подтвержд") for w in words)
    ):
        return True
    return False


def is_g3m_credentials_complete(reqs: dict[str, Any] | None) -> bool:
    r = dict(reqs or {})
    if not str(r.get("email") or "").strip() or not str(r.get("password") or "").strip():
        return False
    method = str(r.get("verification_method") or "").strip()
    if method == "authenticator":
        return bool(str(r.get("secret_key") or "").strip())
    if method == "backup_code":
        b1 = str(r.get("backup_code_1") or "").strip()
        b2 = str(r.get("backup_code_2") or "").strip()
        return len(b1) == 8 and b1.isdigit() and len(b2) == 8 and b2.isdigit() and b1 != b2
    return False


def _looks_like_base32_secret(token: str) -> bool:
    compact = re.sub(r"[\s-]+", "", token).upper()
    if not _G3M_BASE32_TOKEN_RE.fullmatch(compact):
        return False
    has_alpha = any("A" <= ch <= "Z" for ch in compact)
    has_digit = any("2" <= ch <= "7" for ch in compact)
    return has_alpha and (has_digit or len(compact) >= 24)


_G3M_PASS_STOP_WORDS = {
    "что", "это", "нужен", "нужна", "нужно", "какой", "какая", "какие",
    "где", "как", "почему", "зачем", "нету", "нет", "позже", "потом",
    "скину", "дам", "секунду", "минуту", "ожидайте", "ждать", "да", "не",
    "ок", "окей", "what", "why", "where", "how", "need", "later", "none",
}


def _is_g3m_stop_password(cand: str) -> bool:
    clean = str(cand or "").strip()
    if not clean:
        return True
    stripped = clean.rstrip("?!.,;:").strip()
    if not stripped or stripped.lower() in _G3M_PASS_STOP_WORDS:
        return True
    # Reject obvious question words ending in '?' when no digits/symbols of a real password
    if clean.endswith("?") and len(stripped) <= 12 and stripped.isalpha():
        return True
    return False


def parse_g3m_credentials(
    text: str,
    existing: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Extract Gmail, password, and 2FA Authenticator secret or 2 backup codes."""
    raw = (text or "").strip()
    if not raw:
        return {}

    found: dict[str, str] = {}
    used_lines: set[int] = set()
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]

    email_match = _G3M_EMAIL_RE.search(raw)
    if email_match:
        found["email"] = email_match.group(1).strip()

    pass_match = _G3M_PASS_LABEL_RE.search(raw)
    if pass_match:
        cand_pass = pass_match.group(1).strip()
        if not _is_g3m_stop_password(cand_pass):
            found["password"] = cand_pass.rstrip("?!.,;:") if cand_pass.endswith(("?", ",", ";")) else cand_pass
    elif email_match:
        # Handle "email:password" on a single line
        for idx, ln in enumerate(lines):
            if email_match.group(1) in ln and ":" in ln:
                after_email = ln.split(email_match.group(1), 1)[1].lstrip()
                if after_email.startswith(":"):
                    cand = after_email[1:].strip().split()[0] if after_email[1:].strip() else ""
                    if cand and "@" not in cand and not _looks_like_base32_secret(cand) and not _is_g3m_stop_password(cand):
                        found["password"] = cand
                        used_lines.add(idx)
                        break

    # 8-digit backup codes (handle "1234 5678" only if strictly 8 digits without space, or exact 8-digit tokens)
    backup_codes: list[str] = []
    for m in _G3M_BACKUP_8_RE.finditer(raw):
        code = m.group(1)
        if code not in backup_codes:
            backup_codes.append(code)
    if len(backup_codes) >= 2:
        found["verification_method"] = "backup_code"
        found["backup_code_1"] = backup_codes[0]
        found["backup_code_2"] = backup_codes[1]
    elif len(backup_codes) == 1 and existing and str(existing.get("backup_code_1") or "").strip():
        first = str(existing["backup_code_1"]).strip()
        if backup_codes[0] != first:
            found["verification_method"] = "backup_code"
            found["backup_code_1"] = first
            found["backup_code_2"] = backup_codes[0]
    elif len(backup_codes) == 1 and not existing.get("backup_code_1") if existing else False:
        found["backup_code_1"] = backup_codes[0]

    # Authenticator Base32 secret
    if "verification_method" not in found:
        sec_m = _G3M_SECRET_LABEL_RE.search(raw)
        if sec_m:
            compact = re.sub(r"[\s-]+", "", sec_m.group(1)).upper()
            if _G3M_BASE32_TOKEN_RE.fullmatch(compact):
                found["verification_method"] = "authenticator"
                found["secret_key"] = compact
        if "verification_method" not in found:
            for idx, ln in enumerate(lines):
                if _looks_like_base32_secret(ln):
                    found["verification_method"] = "authenticator"
                    found["secret_key"] = re.sub(r"[\s-]+", "", ln).upper()
                    used_lines.add(idx)
                    break
            if "verification_method" not in found:
                for token in re.split(r"[\s,;]+", raw):
                    if _looks_like_base32_secret(token):
                        found["verification_method"] = "authenticator"
                        found["secret_key"] = re.sub(r"[\s-]+", "", token).upper()
                        break

    # Positional password fallback when buyer sends email + password + 2FA on separate lines
    if "password" not in found and len(lines) >= 2 and email_match:
        for idx, ln in enumerate(lines):
            if idx in used_lines:
                continue
            if email_match.group(1) in ln:
                continue
            if _looks_like_base32_secret(ln):
                continue
            if _G3M_BACKUP_8_RE.fullmatch(ln) or len(_G3M_BACKUP_8_RE.findall(ln)) >= 2:
                continue
            cleaned_ln = re.sub(r"^(?:парол[ья]|password|pass|пасс|pwd)\s*[:=\-]?\s*", "", ln, flags=re.IGNORECASE).strip()
            if cleaned_ln and " " not in cleaned_ln and len(cleaned_ln) >= 4 and not _is_g3m_stop_password(cleaned_ln):
                found["password"] = cleaned_ln
                break
    elif (
        "password" not in found
        and existing
        and str(existing.get("email") or "").strip()
        and not str(existing.get("password") or "").strip()
        and len(lines) == 1
        and " " not in lines[0]
        and 4 <= len(lines[0]) <= 64
        and "@" not in lines[0]
        and "?" not in lines[0]
        and not _is_g3m_stop_password(lines[0])
        and not is_g3m_confirmation_message(lines[0])
        and not _looks_like_base32_secret(lines[0])
        and not _G3M_BACKUP_8_RE.fullmatch(lines[0])
    ):
        found["password"] = lines[0]

    return found


def _mask_secret(val: str) -> str:
    s = str(val or "").strip()
    if len(s) <= 4:
        return "*" * len(s)
    return s[:2] + "*" * max(2, len(s) - 4) + s[-2:]


def format_g3m_ask_message() -> str:
    return (
        "Здравствуйте! Спасибо за заказ Gemini Pro 3 месяца (Google AI Pro).\n\n"
        "Пожалуйста, отправьте данные вашего аккаунта Google:\n"
        "1. Почта Google (например: example@gmail.com)\n"
        "2. Пароль от аккаунта\n"
        "3. Способ проверки (один из двух):\n"
        "   • Ключ Authenticator (2FA) — 32-символьный ключ\n"
        "   • ИЛИ два разных 8-значных резервных кода\n\n"
        "⚠️ Важно перед отправкой:\n"
        "• Точно проверьте пароль и ключ 2FA / резервные коды (каждый резервный код используется только 1 раз).\n"
        "• На аккаунте не должно быть активной/прошлой подписки Pro/Ultra, семейной группы и открытого платёжного профиля."
    )


def format_g3m_missing_message(reqs: dict[str, Any]) -> str:
    r = dict(reqs or {})
    missing: list[str] = []
    if not str(r.get("email") or "").strip():
        missing.append("почту Gmail")
    if not str(r.get("password") or "").strip():
        missing.append("пароль от аккаунта")
    method = str(r.get("verification_method") or "").strip()
    if not method:
        if str(r.get("backup_code_1") or "").strip():
            missing.append("второй 8-значный резервный код (нужно два разных)")
        else:
            missing.append("ключ Authenticator (2FA) ИЛИ два разных 8-значных резервных кода")
    elif method == "authenticator" and not str(r.get("secret_key") or "").strip():
        missing.append("ключ Authenticator (2FA)")
    elif method == "backup_code" and (
        not str(r.get("backup_code_1") or "").strip()
        or not str(r.get("backup_code_2") or "").strip()
    ):
        missing.append("два разных 8-значных резервных кода")
    if not missing:
        return format_g3m_confirm_message(r)
    return (
        "Данные частично получены! Пожалуйста, дошлите ещё: "
        + ", ".join(missing)
        + "."
    )


def format_g3m_confirm_message(reqs: dict[str, Any]) -> str:
    r = dict(reqs or {})
    email = str(r.get("email") or "—")
    pwd = _mask_secret(str(r.get("password") or ""))
    method = str(r.get("verification_method") or "")
    if method == "authenticator":
        auth_line = f"Authenticator (2FA): {_mask_secret(str(r.get('secret_key') or ''))}"
    else:
        b1 = _mask_secret(str(r.get("backup_code_1") or ""))
        b2 = _mask_secret(str(r.get("backup_code_2") or ""))
        auth_line = f"Два 8-значных резервных кода: {b1}, {b2}"
    return (
        "Проверьте, пожалуйста, данные перед запуском активации:\n"
        f"• Аккаунт Google: {email}\n"
        f"• Пароль: {pwd}\n"
        f"• Проверка: {auth_line}\n\n"
        "⚠️ Точно ли указаны пароль и ключ 2FA / резервные коды? "
        "(Каждый резервный код можно использовать только один раз.)\n\n"
        "Если всё верно — напишите «Да» или «Подтверждаю».\n"
        "Если есть ошибка — просто отправьте исправленные данные."
    )


def format_g3m_queue_message(
    queue_position: int | None,
    queue_total: int | None,
    *,
    status: str = "pending",
    is_update: bool = False,
) -> str:
    if status == "running":
        return (
            "⚡ Ваш аккаунт уже взят в работу на активацию Gemini Pro 3 месяца! "
            "Обычно завершается за 1–2 минуты — ожидайте."
        )
    if queue_position is not None and queue_total:
        if is_update:
            return f"⏳ Обновление очереди активации: ваша позиция №{queue_position} из {queue_total}."
        return (
            f"✅ Заказ поставлен в очередь на активацию Gemini Pro 3 месяца!\n"
            f"📊 Ваша позиция в очереди: №{queue_position} из {queue_total}.\n"
            "Обычно занимает 1–5 минут — я буду сообщать о движении очереди и сразу напишу по готовности."
        )
    if queue_total:
        if is_update:
            return f"⏳ В очереди на активацию сейчас {queue_total} задач(и) — ваш заказ обрабатывается."
        return (
            f"✅ Заказ поставлен в очередь на активацию Gemini Pro 3 месяца (всего в очереди: {queue_total}).\n"
            "Ожидайте, я сразу сообщу по готовности!"
        )
    return (
        "✅ Заказ поставлен в очередь на активацию Gemini Pro 3 месяца! "
        "Обычно занимает 1–5 минут — сообщу сразу по завершении."
    )


def format_g3m_completed_message() -> str:
    return (
        "🎉 Готово! Подписка Gemini Pro на 3 месяца (Google AI Pro) успешно активирована!\n\n"
        "⚠️ Важно: после успешного обновления Gemini Pro НЕ закрывайте платёжный профиль.\n\n"
        "Проверьте подписку в аккаунте и, пожалуйста, нажмите кнопку «Подтвердить выполнение заказа» "
        "на странице заказа. Спасибо за покупку, буду рад отзыву!"
    )
