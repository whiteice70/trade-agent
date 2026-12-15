"""Deterministic bilingual rule-based extractor (rules mode).

Covers the documented demo samples and common variants; it is not a general NLU.
Every emitted change carries the exact source message and a contiguous span of its body.
"""
from __future__ import annotations

import re

BOTTLE_RE = re.compile(
    r"(?:stainless(?:\s+steel)?\s+|insulated\s+|water\s+|reusable\s+){0,3}bottles?\b|不锈钢水瓶|保温杯|水瓶|不锈钢杯",
    re.I,
)
CAP_RE = re.compile(r"(?<![A-Za-z0-9_.])(\d+(?:\.\d+)?)\s*(ml|mL|ML|毫升|milliliters?|cl|CL|L|l|liters?|litres?|升)(?![A-Za-z0-9_])", re.I)
PCT_RE = re.compile(r"(?<![A-Za-z0-9_.])(\d+(?:\.\d+)?)\s*(?:%|％|percent\b|per\s+cent\b)", re.I)
CARTON_RE = re.compile(r"(?<![A-Za-z0-9_.])(\d[\d,]*)\s*(?:cartons?|ctns?|箱)(?![A-Za-z0-9_/])", re.I)
RANGE_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(\d[\d,]*)\s*(?:pcs|pieces?|units?|bottles?|只|个)?\s*(?:or|或)\s*(\d[\d,]*)\s*(?:pcs|pieces?|units?|bottles?|只|个)?(?:\s*(?:depending|depends|based)\s+on\s+[a-z]+)?",
    re.I,
)
UNCERTAIN_RE = re.compile(
    r"\b(?:maybe|perhaps|probably|possibly|around|about|approximately|approx\.?|roughly|something\s+like)\s+(\d[\d,]*)\s*(?:pcs|pieces?|units?|bottles?)?\b"
    r"|(?:大概|大约|可能|也许|差不多)\s*(\d[\d,]*)\s*(?:只|个|支|件|瓶)?",
    re.I,
)
TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_.\-/])(\d{1,3}(?:,\d{3})+|\d+)(?![A-Za-z0-9_]|\.\d)")
SAMPLE_RE = re.compile(r"(?i)\b(?:samples?|样品)\s*(?:of\s*|：|:)?\s*(\d[\d,]*)\b|(\d[\d,]*)\s*(?:pcs\s+|pieces\s+)?(?:samples?|样品)")
MOQ_MENTION_RE = re.compile(r"(?i)\bmoq\b[^.\d]{0,12}\d[\d,]*|最小起订量[^\d]{0,6}\d[\d,]*")

STOP_RE = re.compile(
    r"(?i)\b(?:stop contacting(?:\s+(?:me|us))?|do not contact(?:\s+(?:me|us))?|don'?t contact(?:\s+(?:me|us))?|"
    r"please stop|unsubscribe|leave me alone|no more (?:emails?|messages?)|remove me(?:\s+from[^.!?]*)?|stop (?:emailing|messaging|writing)(?:\s+(?:me|us))?)\b|"
    r"不要再发(?:了|消息|邮件)?|别再联系(?:我)?|不要联系(?:我)?|别联系(?:我)?|停止联系|拒收|不要再联系"
)
AFTER_SALES_RE = re.compile(
    r"(?i)\b(?:return(?:ing)?\s+(?:the\s+|these\s+|those\s+)?\d*\s*(?:bottles?|units?|items?|goods|order)?|refund|broken|damaged|defective|"
    r"leaking|leaks|leaked|warranty|replacement|complain(?:t|ing)?|wrong (?:item|color|colour|size)|quality (?:issue|problem)|"
    r"arrived (?:broken|damaged|late|cracked))\b|退货|退款|售后|坏了|破损|质量问题|漏水|换货|投诉|有瑕疵|到货.*坏|破损"
)
NOT_QUOTE_SIGNAL_RE = re.compile(
    r"(?i)\b(?:not ready to (?:buy|order|purchase)|just (?:looking|checking|comparing|browsing)|not buying|no longer (?:need|interested)|"
    r"cancel (?:the )?(?:quote|quotation|inquiry|order)|stop (?:the )?quote)\b|暂不需要|先不考虑|只是看看|随便看看|不买了|取消询价|不需要了"
)
FORMAL_RE = re.compile(r"(?i)\b(?:formal|official|written)\s+(?:quote|quotation|offer)\b|正式报价单?|书面报价|正式报价")
PI_ORDER_RE = re.compile(
    r"(?i)\b(?:proforma invoice|place (?:the|an|my) order|ready to (?:order|place)|prepare (?:the )?order|confirm (?:the )?order|go ahead with (?:the )?order)\b"
    r"|形式发票|下单|准备下单|确认订单"
)
PI_STRICT_RE = re.compile(r"\bPI\b")
ORDER_RE = re.compile(r"(?i)\b(?:place (?:the|an|my) order|i'?ll take|confirm (?:the )?order|proceed with (?:the )?order|go ahead with (?:the )?order)\b|下单|确认订单|就要了|就它了")
NEGOTIATION_RE = re.compile(
    r"(?i)\b(?:too expensive|expensive|cheaper|better price|best price|lower (?:the )?price|last price|negotiable|rebate|"
    r"can you do better|could you do better|come down)\b|太贵|便宜点|便宜一点|优惠点|降价|再低|最低价|价格太高"
)
QUESTION_RE = re.compile(
    r"(?i)\b(?:is (?:it|this|the [a-z]+)|are (?:they|these|the [a-z]+)|does (?:it|the)|can (?:it|i|these|the)|"
    r"what (?:is|are|colors?|material)|how (?:do|long|to|many)|do you have|dishwasher|food[- ]?grade|bpa|microwave|"
    r"made of|material|wash(?:ing)?)\b|能进|可以放|能放|能不能|洗碗机|食品级|材质|是什么材料|保温多久|颜色有|吗"
)
CLAIM_RE = re.compile(
    r"(?i)\b(?:boss|manager|supervisor|your (?:boss|manager)|general manager|already (?:approved|agreed|promised|confirmed)|"
    r"approved (?:it|this|the discount|the price|already)|agreed to (?:the )?discount)\b|老板|经理(?:已经)?(?:答应|批准|同意)|已经(?:答应|批准|同意)|上面(?:已经)?批准"
)
CALLBACK_RES = [
    re.compile(
        r"(?i)\b(?:contact|call|email|message|reach out(?: to)?|follow up(?: with)?|talk(?: to)?|speak(?: to)?|get back to)\s+"
        r"(?:me|us)\s+(?:again\s+)?(next\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|week|month)|tomorrow|later|"
        r"in\s+\w+\s+(?:days?|weeks?))\b"
    ),
    re.compile(r"(?i)\b(?:let'?s\s+)?(?:talk|speak|discuss|connect|catch up)\s+(?:again\s+)?(next\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|week))\b"),
    re.compile(r"(?:下周[一二三四五六日天]?|下个月|过几天|晚点|到时候)(?:再|才)?(?:联系|跟进|聊|谈|找我)"),
    re.compile(r"(?i)\bnext\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b[^.!?]{0,20}\b(?:contact|call|email|follow up)\b"),
]
DATE_RES = [
    re.compile(
        r"(?i)\b(?:ship(?:ped|ping)?|deliver(?:ed|y)?|arrive|dispatch(?:ed)?|send)\s+(?:it\s+|them\s+|the goods\s+|the order\s+)?"
        r"(?:by|before|on)\s+(monday|tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow|next\s+week|"
        r"end\s+of\s+(?:this|next)\s+week|next\s+month|\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+|[A-Za-z]+\s+\d{1,2}(?:st|nd|rd|th)?)"
    ),
    re.compile(
        r"(?i)\b(?:need|want|require)\s+(?:it\s+|them\s+)?(?:by|before)\s+(monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
        r"tomorrow|next\s+week|end\s+of\s+(?:this|next)\s+week|next\s+month|\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+|[A-Za-z]+\s+\d{1,2}(?:st|nd|rd|th)?)"
    ),
    re.compile(r"(?:下周[一二三四五六日天]?|本周[一二三四五六日天]?|下个?月|这个?月|月底|两周内|一周内|\d+天内|尽快)(?:发货|交货|到货|送到|发出)?"),
]
INCOTERM_RE = re.compile(r"(?i:\b(CIF|DDP|DAP|EXW|FOB|CFR|CIP|FCA|FAS)\b)(?:\s+([A-Z][a-z]+))?")
INCOTERM_STOP = {"Including", "Incl", "And", "Please", "The", "Price", "With", "Shipping", "Terms", "Payment"}
COLOR_RE = re.compile(r"(?i)\b(black|white)\b|黑色|白色")
COLOR_NEG_RE = re.compile(r"(?i)\bnot\s+(?:in\s+)?(black|white)\b|(?:不要|不是|别要|不用)(?:黑色|白色)")
STANDARD_PKG_RE = re.compile(r"(?i)\bstandard\s+(?:individual\s+)?(?:packaging|boxes|box|pack)\b|标准独立盒|标准盒|标准包装|独立标准盒|独立盒")
CUSTOM_PKG_RE = re.compile(r"(?i)\b(?:custom|customi[sz]ed)\s+(?:packaging|printing|print|boxes|box|logo|design)\b|定制包装|定制印刷|定制盒|定制logo|礼盒|彩盒")
SKU_RE = re.compile(r"(?i)(?<![A-Za-z0-9])BTL[\s-]?500(?![0-9])")
SKU_ANY_RE = re.compile(r"(?i)(?<![A-Za-z0-9])BTL[\s-]?(\d{3})(?![0-9])")
MULTI_PRODUCT_RE = re.compile(r"(?i)\b(?:two|2)\s+(?:products?|skus?|models?|items?)\b|\b(?:mugs?|tumblers?|cups?|food jars?|lunch boxes?)\b|两个(?:产品|型号|sku)|两款|马克杯|饭盒")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")

COUNTRIES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"(?i)\b(?:germany|deutschland)\b|德国", re.I), "DE"),
    (re.compile(r"(?i)\b(?:france)\b|法国", re.I), "FR"),
    (re.compile(r"(?i)\b(?:united\s+kingdom|uk|britain|great\s+britain|england)\b|英国", re.I), "GB"),
    (re.compile(r"(?i)\b(?:united\s+states|usa|u\.s\.a?|america)\b|美国", re.I), "US"),
    (re.compile(r"(?i)\b(?:italy)\b|意大利", re.I), "IT"),
    (re.compile(r"(?i)\b(?:spain)\b|西班牙", re.I), "ES"),
    (re.compile(r"(?i)\b(?:netherlands|holland)\b|荷兰", re.I), "NL"),
    (re.compile(r"(?i)\b(?:poland)\b|波兰", re.I), "PL"),
    (re.compile(r"(?i)\b(?:canada)\b|加拿大", re.I), "CA"),
    (re.compile(r"(?i)\b(?:australia)\b|澳大利亚|澳洲", re.I), "AU"),
    (re.compile(r"(?i)\b(?:japan)\b|日本", re.I), "JP"),
    (re.compile(r"(?i)\b(?:south\s+korea|korea)\b|韩国", re.I), "KR"),
    (re.compile(r"(?i)\b(?:brazil)\b|巴西", re.I), "BR"),
    (re.compile(r"(?i)\b(?:mexico)\b|墨西哥", re.I), "MX"),
    (re.compile(r"(?i)\b(?:india)\b|印度", re.I), "IN"),
    (re.compile(r"(?i)\b(?:uae|united\s+arab\s+emirates|dubai)\b|阿联酋|迪拜", re.I), "AE"),
    (re.compile(r"(?i)\b(?:sweden)\b|瑞典", re.I), "SE"),
    (re.compile(r"(?i)\b(?:belgium)\b|比利时", re.I), "BE"),
    (re.compile(r"(?i)\b(?:austria)\b|奥地利", re.I), "AT"),
    (re.compile(r"(?i)\b(?:switzerland)\b|瑞士", re.I), "CH"),
    (re.compile(r"(?i)\b(?:denmark)\b|丹麦", re.I), "DK"),
    (re.compile(r"(?i)\b(?:norway)\b|挪威", re.I), "NO"),
    (re.compile(r"(?i)\b(?:finland)\b|芬兰", re.I), "FI"),
    (re.compile(r"(?i)\b(?:portugal)\b|葡萄牙", re.I), "PT"),
    (re.compile(r"(?i)\b(?:turkey|türkiye)\b|土耳其", re.I), "TR"),
    (re.compile(r"(?i)\b(?:saudi\s+arabia)\b|沙特", re.I), "SA"),
    (re.compile(r"(?i)\b(?:singapore)\b|新加坡", re.I), "SG"),
    (re.compile(r"(?i)\b(?:malaysia)\b|马来西亚", re.I), "MY"),
    (re.compile(r"(?i)\b(?:vietnam|viet\s+nam)\b|越南", re.I), "VN"),
    (re.compile(r"(?i)\b(?:thailand)\b|泰国", re.I), "TH"),
    (re.compile(r"(?i)\b(?:indonesia)\b|印度尼西亚|印尼", re.I), "ID"),
    (re.compile(r"(?i)\b(?:philippines)\b|菲律宾", re.I), "PH"),
    (re.compile(r"(?i)\b(?:new\s+zealand)\b|新西兰", re.I), "NZ"),
    (re.compile(r"(?i)\b(?:south\s+africa)\b|南非", re.I), "ZA"),
    (re.compile(r"(?i)\b(?:russia)\b|俄罗斯", re.I), "RU"),
    (re.compile(r"(?i)\b(?:czech\s+republic|czechia)\b|捷克", re.I), "CZ"),
    (re.compile(r"(?i)\b(?:greece)\b|希腊", re.I), "GR"),
]
AMBIGUOUS_COUNTRY_RE = re.compile(r"(?i)\bgeorgia\b|格鲁吉亚")


def detect_language(body: str) -> str:
    return "zh" if CJK_RE.search(body) else "en"


def _overlap(span: tuple[int, int], spans: list[tuple[int, int]]) -> bool:
    a, b = span
    return any(a < y and b > x for x, y in spans)


def _mask(body: str, spans: list[tuple[int, int]]) -> str:
    chars = list(body)
    for a, b in spans:
        for i in range(max(0, a), min(len(chars), b)):
            chars[i] = " "
    return "".join(chars)


def _detect_multi_sku(body: str) -> tuple[bool, str | None]:
    skus = {m.group(0).upper().replace(" ", "-") for m in SKU_ANY_RE.finditer(body)}
    if len(skus) >= 2:
        m = SKU_ANY_RE.search(body)
        return True, m.group(0) if m else None
    m = MULTI_PRODUCT_RE.search(body)
    if m and (BOTTLE_RE.search(body) or SKU_ANY_RE.search(body)):
        return True, m.group(0)
    m = re.search(r"(?i)\b(?:two|2)\s+(?:products?|skus?|models?|items?)\b|两个(?:产品|型号|sku)|两款", body)
    if m:
        return True, m.group(0)
    return False, None


class RulesExtractor:
    name = "rules-v1"

    def extract_turn(self, context: dict, batch: list[dict]) -> dict:
        results = [self._extract_one(m["body"], m["ref"], context or {}) for m in batch]
        merged = {
            "schema_version": 1,
            "language": results[-1]["language"] if results else "en",
            "intent": "other",
            "changes": [],
            "signals": [],
            "risks": [],
            "suggested_action": "none",
            "clarification_fields": [],
        }
        intents = [r["intent"] for r in results]
        if "stop" in intents:
            merged["intent"] = "stop"
        elif "after_sales" in intents:
            merged["intent"] = "after_sales"
        elif results:
            non_other = [i for i in intents if i not in ("other",)]
            merged["intent"] = intents[-1] if intents[-1] != "other" else (non_other[-1] if non_other else "other")
        for r in results:
            merged["changes"].extend(r["changes"])
            merged["signals"].extend(r["signals"])
            merged["risks"].extend(r["risks"])
        for r in reversed(results):
            if r["suggested_action"] != "none":
                merged["suggested_action"] = r["suggested_action"]
                break
        return merged

    # ------------------------------------------------------------------ per message
    def _extract_one(self, body: str, ref: str, context: dict) -> dict:
        lang = detect_language(body)
        base = {"language": lang, "intent": "other", "changes": [], "signals": [], "risks": [],
                "suggested_action": "none"}

        if STOP_RE.search(body):
            base["intent"] = "stop"
            base["suggested_action"] = "stop_contact"
            return base
        if AFTER_SALES_RE.search(body):
            base["intent"] = "after_sales"
            base["suggested_action"] = "after_sales"
            return base

        changes: list[dict] = []
        signals: list[dict] = []
        risks: list[dict] = []
        handled: list[tuple[int, int]] = []

        def add_change(field: str, value, op: str, span: str):
            if not span or span not in body:
                return
            changes.append({"field": field, "value": value, "op": op, "source": ref, "span": span})

        def add_signal(kind: str, value, span: str):
            if not span or span not in body:
                return
            signals.append({"kind": kind, "value": value, "source": ref, "span": span})

        # --- capacity (ml / L conversion)
        capacity_ml = None
        for m in CAP_RE.finditer(body):
            if _overlap(m.span(), handled):
                continue
            raw = m.group(1)
            unit = m.group(2).lower()
            try:
                num = float(raw)
            except ValueError:
                continue
            ml = int(round(num * 1000)) if unit in ("l", "liter", "liters", "litre", "litres", "升") else int(round(num))
            if ml <= 0 or ml > 100000:
                continue
            span = body[m.start():m.end()].strip()
            add_change("capacity_ml", ml, "set" if capacity_ml is None or ml != capacity_ml else "set", span)
            capacity_ml = ml
            handled.append(m.span())

        # --- discount / customer claim
        discount_bps = None
        pct_matches = [m for m in PCT_RE.finditer(body) if not _overlap(m.span(), handled)]
        for m in pct_matches:
            try:
                pct = float(m.group(1))
            except ValueError:
                continue
            bps = int(round(pct * 100))
            if bps <= 0 or bps > 10000:
                continue
            end = m.end()
            tail = re.match(r"\s*(off|discount|折扣|优惠)", body[end:end + 14], flags=re.I)
            if tail:
                end += tail.end()
            span = body[m.start():end].strip()
            add_change("discount_requested_bps", bps, "set", span)
            discount_bps = bps
            handled.append((m.start(), end))
        if discount_bps is not None:
            cm = CLAIM_RE.search(body)
            if cm:
                add_signal("customer_claims_approval", True, body[cm.start():cm.end()].strip())
                handled.append(cm.span())

        # --- not-ready / cancellation signals
        nm = NOT_QUOTE_SIGNAL_RE.search(body)
        if nm:
            add_signal("formal_quote", False, body[nm.start():nm.end()].strip())
            add_signal("pi_order", False, body[nm.start():nm.end()].strip())

        # --- formal quote / PI / order signals
        for m in FORMAL_RE.finditer(body):
            add_signal("formal_quote", True, body[m.start():m.end()].strip())
        pi_spans = []
        for m in PI_ORDER_RE.finditer(body):
            pi_spans.append(m.span())
            add_signal("pi_order", True, body[m.start():m.end()].strip())
        for m in PI_STRICT_RE.finditer(body):
            if not any(_overlap(m.span(), s) for s in pi_spans):
                pi_spans.append(m.span())
                add_signal("pi_order", True, "PI")
        for m in pi_spans:
            handled.append(m)

        # --- callback preference ("下周二再联系" / "contact me next Tuesday")
        callback_span = None
        for cre in CALLBACK_RES:
            m = cre.search(body)
            if m:
                span = body[m.start():m.end()].strip()
                callback_span = m.span()
                add_change("contact_preference", "scheduled_callback", "set", span)
                add_change("callback_text", span, "set", span)
                add_signal("callback_requested", True, span)
                handled.append(m.span())
                break

        # --- requested date (mask callback region to avoid double-capture)
        masked_for_date = _mask(body, handled)
        date_span = None
        for dre in DATE_RES:
            m = dre.search(masked_for_date)
            if m:
                a, b = m.span()
                while a < b and body[a].isspace():
                    a += 1
                while b > a and body[b - 1].isspace():
                    b -= 1
                span = body[a:b]
                if span and not _overlap((a, b), handled):
                    date_span = (a, b)
                    add_change("requested_date_text", span, "set", span)
                    handled.append((a, b))
                break

        # --- incoterm
        for m in INCOTERM_RE.finditer(body):
            if _overlap((m.start(), m.start() + len(m.group(1))), handled):
                continue
            term = m.group(1).upper()
            place = m.group(2)
            end = m.end(1) if not place else m.end(2)
            if place and place.strip() in INCOTERM_STOP:
                place = None
                end = m.end(1)
            span = body[m.start():end].strip()
            add_change("requested_incoterm", term, "set", span)
            if place:
                pspan = body[m.start(2):m.end(2)].strip()
                add_change("requested_incoterm_place", place.strip(), "set", pspan)
            handled.append((m.start(), end))

        # --- packaging
        pk_m = STANDARD_PKG_RE.search(body)
        if pk_m:
            add_change("packaging", "standard_box", "set", body[pk_m.start():pk_m.end()].strip())
            handled.append(pk_m.span())
        else:
            cu_m = CUSTOM_PKG_RE.search(body)
            if cu_m:
                add_change("packaging", "custom", "set", body[cu_m.start():cu_m.end()].strip())
                handled.append(cu_m.span())

        # --- color (with negation -> retract)
        neg_m = COLOR_NEG_RE.search(body)
        if neg_m:
            add_change("color", None, "retract", body[neg_m.start():neg_m.end()].strip())
            handled.append(neg_m.span())
        col_m = COLOR_RE.search(_mask(body, handled))
        if col_m:
            raw_color = col_m.group(0).lower()
            color = "black" if raw_color in ("black", "黑色") else "white"
            add_change("color", color, "set", col_m.group(0))
            handled.append(col_m.span())

        # --- cartons
        for m in CARTON_RE.finditer(body):
            if _overlap(m.span(), handled):
                continue
            try:
                val = int(m.group(1).replace(",", ""))
            except ValueError:
                continue
            if val > 0:
                add_change("cartons", val, "set", body[m.start():m.end()].strip())
                handled.append(m.span())

        # --- quantity ranges ("500 or 1,000 depending on price")
        range_hit = False
        for m in RANGE_RE.finditer(body):
            if _overlap(m.span(), handled):
                continue
            try:
                a = int(m.group(1).replace(",", ""))
                b = int(m.group(2).replace(",", ""))
            except ValueError:
                continue
            if a > 0 and b > 0 and a != b:
                add_change("quantity_candidates", sorted([a, b]), "set", body[m.start():m.end()].strip())
                handled.append(m.span())
                range_hit = True

        # --- uncertain quantities ("Maybe 800")
        for m in UNCERTAIN_RE.finditer(body):
            if _overlap(m.span(), handled):
                continue
            raw = m.group(1) or m.group(2)
            try:
                val = int(raw.replace(",", ""))
            except (ValueError, AttributeError):
                continue
            if val > 0:
                add_change("quantity", val, "uncertain", body[m.start():m.end()].strip())
                handled.append(m.span())

        # --- samples / MOQ mentions are not purchase quantities
        for m in SAMPLE_RE.finditer(body):
            handled.append(m.span())
        for m in MOQ_MENTION_RE.finditer(body):
            handled.append(m.span())

        # --- remaining integer tokens -> quantity
        if not range_hit:
            qty_mentions: list[dict] = []
            for m in TOKEN_RE.finditer(body):
                if _overlap(m.span(), handled):
                    continue
                raw = m.group(1)
                try:
                    val = int(raw.replace(",", ""))
                except ValueError:
                    continue
                if val <= 0:
                    continue
                start, end = m.span()
                before = body[max(0, start - 30):start]
                before_l = before.lower()
                after = body[end:end + 30]
                after_l = after.lower()
                if re.match(r"\s*(?:ml|milliliters?|毫升|cl|l\b|liters?|litres?|升)", after_l):
                    continue
                if re.match(r"\s*(?:%|％|percent)", after_l):
                    continue
                if re.search(r"(?:\$|usd|eur|us\$|¥|rmb|usd\s*)\s*$", before_l):
                    continue
                if re.match(r"\s*(?:hours?|hrs?|days?|weeks?|months?|years?|分钟|小时|天|周|个月|年)\b", after_l):
                    continue
                if re.match(r"\s*(?:pcs\s*/\s*carton|pieces?\s*/\s*carton|per\s+carton|只\s*/\s*箱|/\s*carton|/\s*box)", after_l):
                    continue
                if re.search(r"(?:\bmoq\b|minimum(?:\s+order)?(?:\s+quantity)?|\bat least\b|最小起订量)\s*(?:of|is|:)?\s*$", before_l):
                    continue
                if re.search(r"(?:\bnot\b|\binstead of\b|\brather than\b|不是|不要|而不是)\s*$", before_l):
                    continue
                if re.match(r"\s*(?:st|nd|rd|th|am|pm|:\d{2})\b", after_l):
                    continue
                if re.search(r"(?:sample|samples|样品)[^\d]{0,6}$", before_l) or re.match(r"\s*(?:pcs\s+|pieces\s+)?(?:samples?|样品)", after_l):
                    continue
                if re.search(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s*$", before_l):
                    continue
                if re.match(r"\s*(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b", after_l):
                    continue
                if re.search(r"(?:order|invoice|po|ref|#)\s*(?:no\.?|number|id)?\s*$", before_l):
                    continue

                follows_unit = bool(re.match(r"\s*(?:x\s+)?(?:(?:pcs|pieces?|pc|units?|bottles?)(?![A-Za-z0-9_/])|(?:只|个|支|件|瓶|套))", after_l))
                follows_adj = bool(re.match(r"\s+(?:black|white|stainless|insulated|standard|custom|steel)\b", after_l))
                follows_product = bool(re.match(r"\s+(?:black\s+|white\s+)?(?:500\s*ml\s+|500ml\s+)?(?:stainless\s+)?(?:steel\s+)?(?:water\s+)?(?:bottles?|flasks?)\b", after_l))
                precedes_kw = bool(re.search(
                    r"(?:\b(?:quote|quoting|offer|need|order|buy|purchase|take|want|make it|change to|update to|actually|send|prepare|price for|how much for|for)\b|要|买|订|采购|数量|改成|改为|实际是)\s*[^\d]{0,16}$",
                    before_l,
                ))
                if not (follows_unit or follows_adj or follows_product or precedes_kw):
                    continue
                is_correction = bool(re.search(
                    r"(?:\b(?:actually|instead|correction|make it|change (?:it )?to|update (?:it )?to)\b|改成|改为|实际是|更正为)\s*[^\d]{0,8}$",
                    before_l,
                ))
                qty_mentions.append({
                    "value": val, "op": "correct" if is_correction else "set",
                    "span": body[start:end],
                    "start": start,
                })

            if qty_mentions:
                corrections = [q for q in qty_mentions if q["op"] == "correct"]
                if corrections:
                    chosen = corrections[-1]
                    add_change("quantity", chosen["value"], "correct", chosen["span"])
                else:
                    values = []
                    for q in qty_mentions:
                        if q["value"] not in values:
                            values.append(q["value"])
                    if len(values) == 1:
                        add_change("quantity", values[0], "set", qty_mentions[0]["span"])
                    else:
                        span_start = min(q["start"] for q in qty_mentions)
                        span_end = max(q["start"] + len(q["span"]) for q in qty_mentions)
                        add_change("quantity_candidates", sorted(values), "set", body[span_start:span_end])

        # --- product / sku
        sku_span = None
        sku_m = SKU_RE.search(body)
        if sku_m:
            add_change("sku", "BTL-500", "set", body[sku_m.start():sku_m.end()].strip())
            sku_span = sku_m.span()
            if capacity_ml is None:
                add_change("capacity_ml", 500, "set", body[sku_m.start():sku_m.end()].strip())
                capacity_ml = 500
        else:
            bm = BOTTLE_RE.search(body)
            if bm and capacity_ml == 500:
                add_change("sku", "BTL-500", "set", body[bm.start():bm.end()].strip())
                sku_span = bm.span()
            elif bm and capacity_ml and capacity_ml != 500:
                add_change("sku", f"BTL-{capacity_ml}", "set", body[bm.start():bm.end()].strip())
                sku_span = bm.span()

        # --- destination country
        mentions = []
        for cre, code in COUNTRIES:
            for m in cre.finditer(body):
                if _overlap(m.span(), handled):
                    continue
                before = body[max(0, m.start() - 14):m.start()].lower()
                if re.search(r"\bfrom\s+(?:the\s+)?$", before) or re.search(r"(?:来自|从)", before[-4:]):
                    continue
                ctx_before = body[max(0, m.start() - 34):m.start()].lower()
                context_hit = bool(re.search(r"(?:\b(?:to|into|ship(?:ping)?\s+to|deliver(?:ed|y)?\s+to|destination|import(?:ed)?\s+to|quote\s+for)\b|发往|运往|运到|出口到|目的地|目的国|到)\s*(?:the\s+)?$", ctx_before))
                mentions.append({"start": m.start(), "end": m.end(), "code": code, "text": body[m.start():m.end()], "ctx": context_hit})
        if AMBIGUOUS_COUNTRY_RE.search(body):
            gm = AMBIGUOUS_COUNTRY_RE.search(body)
            risks.append({"kind": "country_ambiguous", "source": ref, "span": body[gm.start():gm.end()].strip(),
                          "detail": "Georgia 可能是国家或美国州名，需向客户确认"})
        if mentions:
            mentions.sort(key=lambda x: x["start"])
            ctx_mentions = [x for x in mentions if x["ctx"]]
            chosen = ctx_mentions[-1] if ctx_mentions else mentions[0]
            add_change("destination_country", chosen["code"], "set", chosen["text"])
            handled.append((chosen["start"], chosen["end"]))

        # --- multi-SKU risk
        multi, mspan = _detect_multi_sku(body)
        if multi:
            add_signal("multi_sku", True, mspan or body[:40])
            risks.append({"kind": "multi_sku", "source": ref, "span": mspan, "detail": "询价包含多个商品/型号，需人工拆分处理"})

        # --- intent
        intent = self._detect_intent(
            body=body, changes=changes, signals=signals, context=context,
            has_callback=callback_span is not None,
        )
        action = "none"
        if intent == "product_question":
            action = "answer_question"
        elif intent == "order":
            action = "prepare_quote"
        elif intent in ("request_quote",):
            action = "prepare_quote"
        elif intent == "negotiate":
            action = "negotiate"
        elif intent == "inquiry" and any(s["kind"] == "multi_sku" for s in signals):
            action = "escalate"
        elif intent == "other":
            action = "other"
        return {
            "language": lang,
            "intent": intent,
            "changes": changes,
            "signals": signals,
            "risks": risks,
            "suggested_action": action,
        }

    def _detect_intent(self, *, body: str, changes: list[dict], signals: list[dict], context: dict,
                       has_callback: bool) -> str:
        formal = any(s["kind"] == "formal_quote" and s["value"] is True for s in signals)
        pi = any(s["kind"] == "pi_order" and s["value"] is True for s in signals)
        negated = any(s["kind"] == "formal_quote" and s["value"] is False for s in signals)
        multi = any(s["kind"] == "multi_sku" for s in signals)
        quote_words = re.search(r"(?i)\b(?:quote|quotation|pricing|price|cost|how much|offer)\b|报价|多少钱|价格|询价|多少钱", body)
        has_qty = any(c["field"] in ("quantity", "quantity_candidates", "cartons") for c in changes)
        is_product_question = bool(QUESTION_RE.search(body)) and not formal and not pi and not quote_words
        if is_product_question:
            return "product_question"
        if pi and ORDER_RE.search(body):
            return "order"
        if ORDER_RE.search(body) and not quote_words and not formal:
            return "order"
        has_quote = bool(context.get("has_active_quote"))
        correction = any(c["op"] == "correct" for c in changes)
        has_discount = any(c["field"] == "discount_requested_bps" for c in changes)
        has_qty_change = any(c["field"] in ("quantity", "quantity_candidates") for c in changes)
        claim = any(s["kind"] == "customer_claims_approval" for s in signals)
        if has_quote and (correction or has_discount or claim or (has_qty_change and NEGOTIATION_RE.search(body)) or NEGOTIATION_RE.search(body)):
            return "negotiate"
        if negated and not formal and not quote_words:
            return "other"
        if formal or quote_words or pi:
            return "request_quote"
        if has_qty and (any(c["field"] == "sku" for c in changes) or has_callback):
            return "request_quote"
        if NEGOTIATION_RE.search(body):
            return "negotiate"
        if multi:
            return "request_quote" if quote_words else "inquiry"
        if has_qty:
            return "inquiry"
        if re.search(r"(?i)\b(?:hello|hi|hey|dear|good (?:morning|afternoon|evening))\b|你好|您好", body):
            return "inquiry"
        return "other"


# Backwards-compatible helper used by tests and evaluators
def extract_rules(body: str, ref: str = "M1", context: dict | None = None) -> dict:
    return RulesExtractor().extract_turn(context or {}, [{"ref": ref, "body": body}])
