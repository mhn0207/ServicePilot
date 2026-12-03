"""会话中的业务字段；只继承已提取的信息，不把字段齐全视为身份核验。"""
import re
from core.amount_entities import amount_mentions, amount_key
from core.order_entities import normalize_order_ids


def merge_state(previous, entities, intent_group, message, request_id):
    previous = previous if isinstance(previous, dict) else {}
    domain = {"billing": "commerce", "query": "commerce"}.get(intent_group, intent_group)
    neutral = domain in {"greeting", "feedback", "other", "complaint", "request", "escalation"}
    old = previous.get("entities", {})
    sources = previous.get("sources", {})
    old = old if isinstance(old, dict) else {}
    sources = sources if isinstance(sources, dict) else {}
    if isinstance(old.get("order_id"), list):
        old = {**old, "order_id": normalize_order_ids(old["order_id"])}
    changed_order = bool(entities.get("order_id") and old.get("order_id") and entities["order_id"] != old["order_id"])
    new_task = bool(re.search(r"(?:换个|新的|另一个)(?:问题|订单)|另一笔订单", message))
    if neutral:
        domain = ("commerce" if entities.get("order_id") else "general") if new_task else previous.get("domain", "commerce" if entities.get("order_id") else "general")
    keep = not changed_order and not new_task and (neutral or domain == previous.get("domain"))
    merged = {key: list(value) for key, value in old.items() if isinstance(value, list)} if keep else {}
    origins = dict(sources) if keep else {}
    for key, value in entities.items():
        if value:
            merged[key] = list(value)
            origins[key] = request_id
        else:
            merged.setdefault(key, [])
    _, rejected = amount_mentions(message)
    if rejected:
        merged['amount'] = [value for value in merged.get('amount', []) if amount_key(value) not in rejected]
        if not merged['amount']:
            origins.pop('amount', None)
    state = {"domain": domain, "entities": merged, "sources": origins}
    if previous.get("awaiting_order_id") and not entities.get("order_id"):
        state["awaiting_order_id"] = True
    return state
