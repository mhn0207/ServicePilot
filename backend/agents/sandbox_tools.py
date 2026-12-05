"""账单 Agent 的只读工具，以及用户直接授权的沙盒聊天命令。"""

import asyncio
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import replace

from agents.tools import lookup_error_code, make_tool
from core.chat_progress import emit_chat_stage
from core.intent_recognizer import extract_error_codes, technical_context_after_billing_only
from core.order_entities import (
    ORDER_PATTERN, extract_order_ids, normalize_order_ids, order_switch_destination, switched_order_ids,
)
from tooling.sandbox_store import DEMO_ORDER_ID, SandboxStore


REVIEW_PATTERN = r"RFD-[0-9A-F]{32}"
_REVIEW_ID = re.compile(rf"(?<![A-Za-z0-9_-]){REVIEW_PATTERN}(?![A-Za-z0-9_-])", re.I)
_ASK_STATUS = re.compile(r"查|看|问|进度|进展|状态|结果|结论|决定|理由|原因|怎么样|如何|了吗|了没|吗|么|[?？]|审批|批准|驳回|通过|拒绝")
_REVIEW_SUBJECT = re.compile(r"退款(?:核验|复核|审核|申请)|(?:核验|复核|审核)(?:单|申请|进度|结果)")
_REVIEW_PROGRESS = re.compile(r"进度|进展|状态|结果|结论|决定|理由|通过了?[吗没么]|批了?[吗没么]|(?:处理|审核)(?:完了|好)吗|怎么样了")
_REVIEW_POLICY = re.compile(r"有哪些|有哪几|分(?:为|几种)|分别|是什么意思|代表什么|含义|一般|通常|规则|流程|如何(?:查|看)|怎么(?:查|看)|在哪(?:里)?(?:查|看)")
ORDER_LOOKUP = "query_sandbox_order_ledger"
COMMANDS = {
    "沙盒查账": (ORDER_PATTERN, ORDER_LOOKUP, DEMO_ORDER_ID),
    "确认提交退款核验": (ORDER_PATTERN, "submit_sandbox_refund_review", DEMO_ORDER_ID),
    "查询退款核验单": (REVIEW_PATTERN, "get_sandbox_refund_review", "RFD-<完整核验单号>"),
}

# These topics have rules of their own, separate from a particular order's
# charges. A combined answer quotes the retrieved policy alongside the ledger.
_POLICY_TOPICS = {
    "发票": re.compile(r"发票|开票|专票|普票|抬头|税号"),
    "订阅": re.compile(r"订阅|退订|续费|续订|套餐"),
    "退款": re.compile(r"退款|退费|退钱"),
    "合同": re.compile(r"合同|协议"),
}
_POLICY_REQUEST = re.compile(
    r"规则|政策|条件|流程|材料|资料|要求|要件|时限|时效|需要|哪些|怎么|怎样|如何|能否|"
    r"是否可以|多久|能不能|可以.{0,8}吗|说明|介绍|在哪(?:里|儿)?|何处|呢[？?]?$"
)
_DIAGNOSTIC_CODE = (r"[ \t]*(?:(?:#{1,6}|[-*])\s+)?"
                    r"(?:(?:HTTP|错误码|状态码)\s*[:：#]?\s*)?[45]\d{2}(?!\d)")
# Retain sentence separators so consecutive fragments can be quoted as written.
_DIAGNOSTIC_BOUNDARY = re.compile(
    rf"(?<=[。；！？;!?])|(?<=[，,])(?={_DIAGNOSTIC_CODE})|(?<=\.)(?=[ \t]+{_DIAGNOSTIC_CODE})", re.I,
)
_DIAGNOSTIC_LABEL = re.compile(
    rf"{_DIAGNOSTIC_CODE}(?:\s*[:：-]?\s*(?:错误|异常|故障|排障|Unauthorized|Forbidden|"
    r"Not Found|Internal Server Error))?[\s。；！？;!?:：.,，]*", re.I,
)
_MARKDOWN_HEADING = re.compile(r"(#{1,6})[ \t]+")
_MARKDOWN_BREADCRUMB = re.compile(r"\A\[章节: ([^\r\n]*)\](?:\r?\n|\Z)")
_LOGIN_SYMPTOM = re.compile(r"登录|登不[上进]|\blog[ -]?in\b", re.I)
_LOGIN_GUIDANCE = re.compile(
    r"无法登录|登录(?:失败|异常|排障|故障|问题|报错|不上)|认证|鉴权|"
    r"\blog[ -]?in (?:failure|issue|troubleshooting)\b|\b(?:auth|authentication|token)\b", re.I,
)


def billing_policy_topics(message: str) -> list[str]:
    clauses = [clause for clause in re.split(r"[，,。；;！!\n]|同时|另外|顺便", message)
               if _POLICY_REQUEST.search(clause)]
    return [name for name, pattern in _POLICY_TOPICS.items() if any(pattern.search(clause) for clause in clauses)]


def sandbox_order_targets(req) -> list[str]:
    switched = switched_order_ids(req.message)
    explicit = extract_order_ids(req.message)
    if switched is not None:
        candidates = switched
    elif explicit or "ORD-" in req.message.upper():
        candidates = explicit
    elif (req.conversation_state or {}).get("awaiting_order_id"):
        candidates = []
    else:
        candidates = normalize_order_ids(req.entities.get("order_id", []))
    return [order_id for order_id in candidates if re.fullmatch(ORDER_PATTERN, order_id)]


def requests_order_ledger(message: str) -> bool:
    if re.search(r"(?:^|同时|另外|[，,。；;\n])\s*(?:我(?:的卡)?|刚才)?(?:疑似|好像|似乎|被)重复扣款了?(?=\s*(?:$|[，,。；;！？!?]))", message):
        return True
    return bool(re.search(r"ORD-|这(?:笔|单)|该订单|当前订单", message, re.I)
                and re.search(r"流水|扣款|实扣|入账|预授权|冻结|结算|两笔[^。；\n]{0,12}状态", message))


def _passages(searches):
    for search in searches:
        for hit in search["result"].get("results") or []:
            if (isinstance(hit, dict) and not hit.get("fallback")
                    and isinstance(hit.get("content"), str) and hit["content"].strip()):
                yield hit


def _has_diagnostic_guidance(fragments: list[str]) -> bool:
    return any(re.search(r"\w", text) and not _MARKDOWN_HEADING.match(text)
               and not _DIAGNOSTIC_LABEL.fullmatch(text)
               for fragment in fragments if (text := fragment.strip()))


def _diagnostic_fragments(content: str) -> list[str]:
    fragments = []
    for line in content.splitlines(keepends=True):
        if _MARKDOWN_HEADING.match(line.lstrip()):
            fragments.append(line)
        else:
            fragments.extend(_DIAGNOSTIC_BOUNDARY.split(line))
    return fragments


def _diagnostic_blocks(fragments: list[str], initial_codes: set[str]) -> Iterator[tuple[set[str], list[str]]]:
    """Follow Markdown heading ancestry and split prose at changes in the error codes."""
    block_codes = initial_codes
    block = []
    headings: list[tuple[int, set[str]]] = []
    for fragment in fragments:
        codes = set(extract_error_codes(fragment, technical_passage=True))
        heading = _MARKDOWN_HEADING.match(fragment.strip())
        if heading:
            level = len(heading[1])
            while headings and headings[-1][0] >= level:
                headings.pop()
            codes = codes or (headings[-1][1] if headings else initial_codes)
            headings.append((level, codes))
        if (heading or codes) and codes != block_codes:
            if block:
                yield block_codes, block
            block_codes, block = codes, []
        block.append(fragment)
    if block:
        yield block_codes, block


def _diagnostic_sections(req, searches):
    updated_context = technical_context_after_billing_only(req.message)
    if updated_context == "":
        return [], True
    technical_message = req.message if updated_context is None else updated_context
    codes = extract_error_codes(technical_message)
    needs_login_guidance = not codes and _LOGIN_SYMPTOM.search(technical_message)
    requested = set(codes)
    closed_codes = set(extract_error_codes(req.message)) if updated_context and not codes else set()
    evidence = {}
    for hit in _passages(searches):
        title = hit.get("title") or "知识库"
        content = hit["content"].strip()
        section = f'排障参考《{title}》：\n{content}'
        breadcrumb = _MARKDOWN_BREADCRUMB.match(content)
        section_codes = set()
        breadcrumb_codes = set()
        if breadcrumb:
            content = content[breadcrumb.end():]
            for heading in breadcrumb[1].split(" > "):
                codes_in_heading = set(extract_error_codes(heading, technical_passage=True))
                if codes_in_heading:
                    section_codes = codes_in_heading
                    breadcrumb_codes.update(codes_in_heading)
        fragments = _diagnostic_fragments(content)
        title_codes = set(extract_error_codes(title, technical_passage=True))
        passage_codes = set(extract_error_codes(content, technical_passage=True))
        hit_codes = title_codes | passage_codes | breadcrumb_codes
        if not codes and not hit_codes & closed_codes:
            if _has_diagnostic_guidance(fragments) and (not needs_login_guidance or _LOGIN_GUIDANCE.search(section)):
                return [section], True
            continue
        eligible_codes = requested or hit_codes - closed_codes
        initial_codes = section_codes
        if not initial_codes and (len(title_codes) == 1 or not passage_codes):
            initial_codes = title_codes

        # Mixed or unrelated blocks stay out of the citation, including their
        # unlabelled continuation sentences.
        excerpts = []
        covered_codes = set()
        for block_codes, block in _diagnostic_blocks(fragments, initial_codes):
            if block_codes <= eligible_codes and block_codes - evidence.keys() and _has_diagnostic_guidance(block):
                excerpts.append("".join(block).strip().rstrip("，,"))
                covered_codes.update(block_codes)
        if excerpts:
            if hit_codes - covered_codes:
                heading = f"排障参考《{title}》：" if title_codes <= eligible_codes else "排障参考："
                section = heading + "\n" + "\n".join(excerpts)
            if not codes:
                if not needs_login_guidance or _LOGIN_GUIDANCE.search(section):
                    return [section], True
                continue
            for code in covered_codes:
                evidence.setdefault(code, section)

    if not codes:
        return ["本轮缺少可引用的排查资料。请提供故障提示、发生时间或相关操作卡名称。"], False
    sections = []
    complete = True
    for code in codes:
        section = evidence.get(code)
        if section is None:
            guidance = lookup_error_code(req, {"error_code": code})
            section = f'{code} 排障建议：' + "；".join(guidance["next_steps"]) + "。"
            if not guidance["recognized"]:
                complete = False
        if section not in sections:
            sections.append(section)
    return sections, complete


def format_ledger_answer(req, results: dict, *, supporting_searches=None) -> tuple[str, bool]:
    targets = sandbox_order_targets(req)
    sections = [] if targets else ["请提供完整的沙盒订单号，例如 ORD- 后接 8 位数字。"]
    complete = bool(targets)
    for order_id in targets:
        result = results.get(order_id, {})
        if result.get("success"):
            sections.append(format_order_ledger(result))
        else:
            complete = False
            if result.get("code") == "not_found":
                sections.append(f"未找到当前账号下订单 {order_id} 的沙盒账单，无法核实扣款。请核对订单号。")
            else:
                sections.append(f"暂时无法核实订单 {order_id} 的沙盒账单流水，请稍后再试。")
    passages = list(_passages(req.retrieval_results.values()))
    for topic in billing_policy_topics(req.message):
        pattern = _POLICY_TOPICS[topic]
        hit = next((hit for hit in passages if pattern.search(f'{hit.get("title", "")} {hit["content"]}')), None)
        if hit is None:
            sections.append(f"{topic}规则：本轮未检索到可核实的相关条款。")
            complete = False
        else:
            title = hit.get("title") or "相关条款"
            section = f'知识库《{title}》：\n{hit["content"].strip()}'
            if section not in sections:
                sections.append(section)
    if supporting_searches is not None:
        # A model's troubleshooting prose may also assert what happened to this
        # order. Use reference material or local diagnostic instructions directly.
        diagnostics, covered = _diagnostic_sections(req, supporting_searches)
        sections = diagnostics + sections
        complete = complete and covered
    return "\n\n".join(sections), complete


def format_order_ledger(ledger: dict) -> str:
    order_id = ledger["order_id"]
    entries = "\n".join(
        f'{entry["entry_id"]}：{entry["amount_cents"] / 100:.2f} 元，'
        + ("已入账" if entry["status"] == "settled" else "预授权冻结（未入账）")
        for entry in ledger["entries"]
    )
    return (f'沙盒订单 {order_id} 的流水如下\n{entries}\n\n'
            f'如需提交人工核验，请发送「确认提交退款核验 {order_id}」。')


def format_refund_review(review: dict) -> str:
    status = {"pending_manual_review": "待人工核验", "approved": "核验通过", "rejected": "核验未通过"}
    text = f'沙盒退款核验单 {review["review_id"]}\n订单 {review["order_id"]}，状态为{status[review["status"]]}。'
    if review["status"] == "pending_manual_review":
        text += "审核人员会在复核工作台提交决定。"
    else:
        text += f'\n人工决定时间：{review["decided_at"]}\n审核理由：{review["reason"]}'
    return text + "\n核验单只记录人工结论，不会执行退款。"


def asks_review_status(message: str) -> bool:
    return bool(_REVIEW_ID.fullmatch(message.strip()) or
                (re.search(r"RFD-", message, re.I) and _ASK_STATUS.search(message)) or
                (_REVIEW_SUBJECT.search(message) and _REVIEW_PROGRESS.search(message)
                 and not _REVIEW_POLICY.search(message)))


def is_review_followup(message: str) -> bool:
    return bool(re.fullmatch(
        r"(?:请问|帮我看看)?(?:那|它|这单|现在|目前|刚才那单)*"
        r"(?:有结果了[吗没]|进度(?:呢|如何|怎么样)了?|(?:审核|审批)(?:完了|通过了)[吗没]|结果(?:呢|如何))"
        r"[呀啊呢？?。！!]*", message.strip(),
    ))


def review_reference(message: str, history: list[dict]) -> str:
    matches = _REVIEW_ID.findall(message)
    if len(matches) < len(re.findall(r"RFD-", message, re.I)):
        return ""
    ids = {item.upper() for item in matches}
    if len(ids) == 1:
        return ids.pop()
    # Never substitute an older case when the user supplied a malformed or
    # ambiguous reference, or explicitly mentioned a different order.
    if ids or re.search(r"RFD-|ORD-", message, re.I):
        return ""
    for item in reversed(history):
        if item["role"] == "user" and (extract_order_ids(item["content"]) or re.search(r"RFD-", item["content"], re.I)):
            break
        if item["role"] == "assistant":
            match = re.match(rf"沙盒退款核验单 ({REVIEW_PATTERN})(?:\n|$)", item["content"])
            if match:
                return match[1]
    return ""


def review_lookup_target(message: str, current_orders: list[str], history: list[dict],
                         *, awaiting_order: bool = False) -> tuple[str, str | None]:
    """Resolve an explicit ID first, then the active order, then a legacy receipt."""
    switched = switched_order_ids(message)
    explicit_orders = extract_order_ids(message) if switched is None else switched
    if switched is not None or explicit_orders or re.search(r"ORD-", message, re.I):
        if (len(explicit_orders) != 1 or not re.fullmatch(ORDER_PATTERN, explicit_orders[0], re.I)
                or (switched is None and len(re.findall(r"ORD-", message, re.I)) != 1)):
            return "", None
        reference = message if switched is None else order_switch_destination(message)
        if reference and re.search(r"RFD-", reference, re.I):
            review_id = review_reference(reference, [])
            return (review_id, explicit_orders[0]) if review_id else ("", None)
        return "", explicit_orders[0]
    if re.search(r"RFD-", message, re.I):
        return review_reference(message, []), None
    if awaiting_order or re.search(r"另(?:一|外)|换(?:一笔|个|单)", message):
        return "", None
    if current_orders:
        if len(current_orders) == 1 and re.fullmatch(ORDER_PATTERN, current_orders[0], re.I):
            return "", current_orders[0].upper()
        return "", None
    return review_reference(message, history), None


def build_sandbox_tools(store: SandboxStore):
    async def query_order(req, args):
        if not req.authenticated:
            return {"success": False, "error": "沙盒查询需要已验证的账号"}
        order_id = args["order_id"].strip().upper()
        if not re.fullmatch(ORDER_PATTERN, order_id):
            return {"success": False, "error": "请输入完整的沙盒订单号"}
        if order_id not in sandbox_order_targets(req):
            return {"success": False, "error": "订单号与本轮目标不符，请核对用户指定的订单号"}
        try:
            ledger = await asyncio.to_thread(store.order_ledger, req.user_id, order_id)
        except sqlite3.Error:
            return {"success": False, "source": "sandbox", "order_id": order_id,
                    "code": "unavailable", "error": "沙盒账单暂时无法读取"}
        if ledger is None:
            return {"success": False, "source": "sandbox", "order_id": order_id,
                    "code": "not_found", "error": "未找到当前账号的沙盒订单"}
        return {"success": True, "source": "sandbox", **ledger,
                "status_labels": {"settled": "已入账", "authorization_hold": "预授权冻结"},
                "review_command": f"确认提交退款核验 {order_id}"}

    return {
        ORDER_LOOKUP: replace(make_tool(
            ORDER_LOOKUP,
            "查询沙盒订单的流水、入账状态或疑似重复扣款。若用户提供 ORD-20261024 这类 ORD- 加 8 位数字的订单号，"
            "先用本工具查当前已验证账号下的合成账单，再解释入账和预授权的区别。"
            "如用户需要人工核验，引导用户发送结果中的 review_command。查询本身不创建核验单。",
            {"order_id": {"type": "string", "minLength": 12, "maxLength": 12,
                          "description": "ORD- 加 8 位数字，示例 ORD-20261024；原样使用用户提供的完整编号"}},
            query_order,
            required=["order_id"],
        ), allowed_agents=("billing",)),
    }


async def run_sandbox_command(store: SandboxStore, user_id: str, command: str, argument: str,
                              *, review_order: str | None = None) -> tuple[str, str | None, str | None]:
    pattern, tool_name, example = COMMANDS[command]
    identifier = argument.upper()
    if not review_order and not re.fullmatch(pattern, identifier):
        return f"请输入完整编号，例如「{command} {example}」。", None, None

    emit_chat_stage("tool_call", tool=tool_name, agent="billing")
    if command == "沙盒查账":
        ledger = await asyncio.to_thread(store.order_ledger, user_id, identifier)
        if ledger is None:
            return "未找到当前账号的沙盒订单。", tool_name, identifier
        return format_order_ledger(ledger), tool_name, identifier

    if command == "确认提交退款核验":
        review = await asyncio.to_thread(store.submit_refund_review, user_id, identifier)
        if review is None:
            return "未找到当前账号的沙盒订单。", tool_name, identifier
    elif review_order and not identifier:
        review = await asyncio.to_thread(store.refund_review_for_order, user_id, review_order)
        if review is None:
            return f"未找到当前账号下订单 {review_order} 的退款核验单。", tool_name, review_order
    else:
        review = await asyncio.to_thread(store.refund_review, user_id, identifier)
        if review is None or (review_order and review["order_id"] != review_order):
            return "未找到当前账号的沙盒退款核验单。", tool_name, None

    return format_refund_review(review), tool_name, review["order_id"]
