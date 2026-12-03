"""Order identifiers in chat, including the billing sandbox's fixed format."""
import re
from collections.abc import Iterable


ORDER_PATTERN = r"ORD-[0-9]{8}"
_ID_CHAR = r"[A-Za-z0-9_-]"
BARE_ORDER_PATTERN = rf"(?<!{_ID_CHAR}){ORDER_PATTERN}(?!{_ID_CHAR})"
_ORDER_MENTION = re.compile(
    rf"(?:订单号?|(?<!{_ID_CHAR})order(?:_id)?|#)\s*[:：#]?\s*(?P<labelled>{_ID_CHAR}{{4,32}})(?!{_ID_CHAR})"
    rf"|(?P<bare>{BARE_ORDER_PATTERN})",
    re.IGNORECASE,
)


def normalize_order_ids(values: Iterable[str]) -> list[str]:
    # Legacy IDs may be case-sensitive. Only the sandbox format is case-insensitive.
    return list(dict.fromkeys(
        value.upper() if re.fullmatch(ORDER_PATTERN, value, re.IGNORECASE) else value
        for value in values
    ))


def extract_order_ids(message: str) -> list[str]:
    return normalize_order_ids(match["labelled"] or match["bare"] for match in _ORDER_MENTION.finditer(message))


_ORDER_PREFIX = re.compile(r"ORD[-－]", re.I)
_NOT_NEGATED = r"(?<!不)(?<!别)(?<!不用)(?<!不必)(?<!无需)(?<!不要)"
_DIRECTED_SWITCH = re.compile(
    _NOT_NEGATED +
    r"(?:改(?:查|看|核对|为|成)|换(?:查|看|成|到|为)|切换[到至为])"
    r"(?=\s*(?:一下\s*)?(?:订单|账单|另|其他|别的|order|[A-Z0-9_-]*ORD[-－]|#|[。，！？；]|$))",
    re.I,
)
_UNSPECIFIED_LOOKUP = re.compile(r"(?:改查|换查|改核对)")
_PRIOR_ORDER_CLAUSE = re.compile(
    r"(?:(?:刚才|刚刚|上次|之前|此前|先前|原来|原先)\s*(?:我|你|我们)?\s*"
    r"(?:(?:查(?:询)?|核对|看|问|提到)(?:过)?\s*(?:的\s*)?(?:订单号?|单号)?"
    r"|(?:的\s*)?(?:订单号?|单号|那(?:一)?(?:单|笔)))\s*(?:是|为|了|[:：])"
    r"|(?:旧订单号?|旧单号?|上一(?:单|笔)|原订单号?)\s*(?:是|为|[:：]|(?=ORD[-－])))"
    r"[^，,。；;！!？?\n]*",
    re.I,
)


def _new_order_request(message: str) -> re.Match[str] | None:
    return re.search(
        _NOT_NEGATED + r"(?:"
        r"(?:改查|查(?:询)?|看|核对|换(?:查|成|到)?)\s*(?:另外|另|其他|别的)(?:一)?(?:笔|个)?(?:订单|账单|单|笔)"
        r"|(?:换(?:查|成|到)?|改查)\s*(?:一(?:笔(?:订单|账单)?|个(?:订单|账单)?|单)|订单|账单|单))",
        message,
    )


def order_switch_destination(message: str) -> str | None:
    """Return the destination text without descriptions of the prior order."""
    switch = _DIRECTED_SWITCH.search(message)
    bare_lookup = (switch is not None and _UNSPECIFIED_LOOKUP.fullmatch(switch.group())
                   and not message[switch.end():].strip(" \t\r\n。，！？；"))
    if switch is None or not (bare_lookup or _ORDER_PREFIX.search(message) or extract_order_ids(message)):
        switch = _new_order_request(message)
    if switch is None:
        return None
    # A later explanation of the old order is not a destination, even when
    # it is the only explicit ID after the switch.
    return _PRIOR_ORDER_CLAUSE.sub("", message[switch.end():])


def switched_order_ids(message: str) -> list[str] | None:
    """Return a sole destination, an unresolved switch, or None for ordinary mentions."""
    destination = order_switch_destination(message)
    if destination is None:
        return None
    orders = extract_order_ids(destination)
    if len(_ORDER_PREFIX.findall(destination)) > len(re.findall(BARE_ORDER_PATTERN, destination, re.I)):
        return []
    return orders if len(orders) == 1 else []


def legacy_shortcut_order(message: str, answer: str) -> tuple[str, str] | None:
    """Recognize only a successful historical command's fixed response format."""
    parts = message.split()
    if len(parts) != 2:
        return None
    command, identifier = parts[0], parts[1].upper()
    if command == "沙盒查账":
        if re.fullmatch(ORDER_PATTERN, identifier) and answer.startswith(f"沙盒订单 {identifier} 的流水如下\n"):
            return identifier, "query_sandbox_order_ledger"
    if command in {"确认提交退款核验", "查询退款核验单"}:
        review = re.match(rf"沙盒退款核验单 (RFD-[0-9A-F]{{32}})\n订单 ({ORDER_PATTERN})，状态为", answer)
        if review and command == "确认提交退款核验" and identifier == review[2]:
            return identifier, "submit_sandbox_refund_review"
        if review and command == "查询退款核验单" and identifier == review[1]:
            return review[2], "get_sandbox_refund_review"
    return None
