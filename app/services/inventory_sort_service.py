import re
from typing import Literal


PriceSort = Literal["price_asc", "price_desc"]


DESCENDING_PATTERNS = (
    r"\b(?:highest|high)\s+to\s+(?:lowest|low)\b",
    r"\bdescending\b",
    r"\b(?:highest|high)\s+first\b",
    r"\bmost\s+expensive\s+first\b",
    r"\bexpensive\s+to\s+cheap\b",
    r"\bcheapest\s+last\b",
    r"\b(?:price|sort)\s+desc\b",
)

ASCENDING_PATTERNS = (
    r"\b(?:lowest|low)\s+to\s+(?:highest|high)\b",
    r"\bascending\b",
    r"\b(?:lowest|low)\s+first\b",
    r"\bcheapest\s+first\b",
    r"\bcheap\s+to\s+expensive\b",
    r"\bmost\s+expensive\s+last\b",
    r"\b(?:price|sort)\s+asc\b",
)


def normalize_sort_message(message: str) -> str:
    text = message.casefold().strip()
    text = re.sub(r"[-–—_]", " ", text)
    return re.sub(r"\s+", " ", text)


def detect_price_sort(
    message: str,
) -> PriceSort | None:

    text = normalize_sort_message(message)

    # Do not interpret explicitly requested area
    # or floor sorting as price sorting.
    if re.search(
        r"\b(?:sort|order|arrange)\s+"
        r"(?:them\s+)?(?:by\s+)?"
        r"(?:area|size|floor)\b",
        text,
    ):
        return None

    descending = any(
        re.search(pattern, text)
        for pattern in DESCENDING_PATTERNS
    )

    ascending = any(
        re.search(pattern, text)
        for pattern in ASCENDING_PATTERNS
    )

    # Avoid choosing an arbitrary direction
    # if both directions are requested.
    if descending == ascending:
        return None

    return "price_desc" if descending else "price_asc"


def is_sort_only_followup(message: str) -> bool:

    if detect_price_sort(message) is None:
        return False

    text = normalize_sort_message(message)

    for pattern in (
        DESCENDING_PATTERNS + ASCENDING_PATTERNS
    ):
        text = re.sub(pattern, " ", text)

    text = re.sub(
        r"\b(?:please|can|could|would|you|"
        r"sort|sorted|order|ordered|arrange|"
        r"show|display|list|me|them|these|those|"
        r"it|the|same|results|units|now|"
        r"in|by|from|price|prices|pricing|"
        r"based|on|all|of|again|and|to)\b",
        " ",
        text,
    )

    text = re.sub(r"[^\w\s]", " ", text)

    return not text.strip()