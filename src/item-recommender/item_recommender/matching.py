"""Conservative title relevance independent of onboarding and budget."""

import re

from .catalog_domain import query_key


_WORDS = re.compile(r"[a-z0-9가-힣]+")
# Short nouns are ambiguous inside unrelated words (책상, 칼슘, 동물).
# Require a word boundary or a known product compound for these nouns.
_COMPOUNDS = {
    "책": {"그림책", "동화책", "소설책", "만화책"},
    "칼": {"식칼", "주방칼", "주방용칼", "요리칼", "조리용칼", "빵칼", "과일칼"},
    "볼": {"믹싱볼", "반죽볼", "스텐볼", "계량볼", "조리볼"},
    "팬": {"프라이팬", "궁중팬", "오븐팬", "베이킹팬", "그릴팬"},
    "체": {"가루체", "밀가루체", "거름체", "고운체"},
    "김": {"조미김", "구운김", "김밥김", "김밥용김", "돌김", "재래김"},
    "무": {"제주무", "월동무", "조선무"},
    "물": {"먹는물"},
}
_GIFT_AFTER = re.compile(
    r"^(?:[0-9]+(?:개|종|세트|p))?(?:세트)?"
    r"(?:무료제공|(?:무료|추가)?(?:증정|사은품(?!증정)|덤으로제공))"
)
_GIFT_BEFORE = re.compile(r"(?:사은품|증정품|증정)$")
_PARTS = {
    "도마": ("오일", "걸이", "정리대", "꽂이"),
    "프라이팬": ("뚜껑", "손잡이", "정리대", "기름막이"),
    "계량스푼": ("걸이", "정리대"),
}


def _normalize(value: str) -> str:
    text = " ".join(_WORDS.findall(query_key(value)))
    # Apply spelling variants only during comparison. Catalog keys stay stable.
    text = re.sub(r"(?:프|후)라이 ?팬", "프라이팬", text)
    return text.replace("계량 스푼", "계량스푼")


def _mentions_product(term: str, title: str, material: str) -> bool:
    if len(term) == 1 and "가" <= term <= "힣":
        forms = "|".join((term, *sorted(_COMPOUNDS.get(term, ()))))
        pattern = rf"(?<![가-힣])(?:{forms})(?:세트)?(?![가-힣])"
    elif term == "도마":
        # Allow 원목도마 and 도마세트, but not 도마뱀 or 도마걸이.
        parts = "|".join(_PARTS[term])
        pattern = rf"도마(?:세트|대형|중형|소형)?(?:(?![가-힣])|(?={parts}))"
    else:
        title = title.replace(" ", "")
        pattern = re.escape(term)

    # Check each occurrence so a giveaway cannot qualify a different item.
    # "도마 + 사은품 증정" still sells the board, "도마 증정" gives it away.
    for match in re.finditer(pattern, title):
        before = title[: match.start()].replace(" ", "")
        after = title[match.end() :].replace(" ", "")
        if _GIFT_BEFORE.search(before) or _GIFT_AFTER.match(after):
            continue
        if after.startswith("전용") and "전용" not in material:
            continue
        if any(after.startswith(part) and part not in material for part in _PARTS.get(term, ())):
            continue
        return True
    return False


def material_matches(material_name: str, title: str) -> bool:
    """Check the product being sold before using price to order eligible offers."""
    tokens = _normalize(material_name).split()
    normalized_title = _normalize(title)
    compact_title = normalized_title.replace(" ", "")
    compact_material = "".join(tokens)
    if not tokens or not all(
        _mentions_product(token, normalized_title, compact_material) for token in tokens
    ):
        return False
    # Search often returns an accessory for the requested item. Reject obvious
    # accessory titles unless that accessory itself is the DB material. This
    # intentionally sacrifices some bundles; it is not a compatibility model.
    accessories = (
        "가방",
        "보관함",
        "케이스",
        "커버",
        "거치대",
        "홀더",
        "파우치",
        "스트랩",
        "보호필름",
        "피크",
        "악보",
        "받침대",
        "세척액",
        "교체용",
        "리필용",
        "case",
        "cover",
        "holder",
        "strap",
    )
    return not any(word in compact_title and word not in compact_material for word in accessories)
