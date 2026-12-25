"""Finds the one-time code in a verification mail.

A wrong code is worse than none: it is pushed and copied. So codes marked as old, quoted mail and
numbers with another name (an order, an account) never count, and two equally likely codes give None.
"""

import re
from bisect import bisect_left, bisect_right

# --- words that announce a code ---

_CODE_WORD = r"""(?:验证码|驗證碼|验证代码|驗證代碼|校验码|校驗碼|动态码|動態碼|动态密码|動態密碼|动态口令|確認碼|确认码|安全码|安全碼|安全代码|安全代碼
    |登录码|登入碼|登录代码|登入代碼|激活码|啟用碼|一次性(?:密码|密碼|代码|代碼|口令)|認証コード|確認コード|検証コード
    |\b(?:verification|security|confirmation|authentication|authorization|activation|log[ -]?in|sign[ -]?in|access|one[ -]?time)
      [ ](?:code(?![ ]of\b)|pin|password|passcode)\b
    |\bpasscode\b|\botp\b)"""
_KEYWORD = re.compile(
    rf"(?P<strong>{_CODE_WORD})"
    r"|(?:\b(?P<before>[a-z]+)[ -])?\bcode\b(?![ ](?:review|of|block|change|snippet|quality|owner|scan))", re.I | re.X)
_NOT_LOGIN = {
    "promo", "promotional", "promotion", "discount", "coupon", "voucher", "gift", "offer", "referral", "invite", "invitation",
    "zip", "postal", "post", "area", "country", "error", "status", "exit", "response", "qr", "bar", "source", "tracking", "product",
}
_PROMO = re.compile(r"\b(?:promo\w*|discount|coupon|voucher|checkout|sale|referral|invitation)\b|%[ ]?off\b|优惠|折扣|立减|促销|满减|邀请码|兑换码", re.I)
_LOGIN = re.compile(r"\b(?:verif\w+|authenticat\w+|confirm\w*|sign\w*[ -]?(?:in|up)|log\w*[ -]?in|security)\b|验证|驗證|登录|登入|注册|安全", re.I)

# --- what a code looks like ---

_START = r"(?<![A-Za-z0-9_.,/@\#$¥€£=&%+])(?:(?<=\bG-)|(?<![A-Za-z0-9]-))"
_END = r"(?![A-Za-z0-9_@%/]|[.,:-][A-Za-z0-9])"
_CANDIDATE = re.compile(
    rf"""{_START}(?:
        (?P<digits>\d{{3}}[ -]\d{{3}}|\d(?:[ ]\d){{3,7}}|\d{{4,8}})
        |(?P<upper>(?=[A-Z0-9-]*\d)(?=[A-Z0-9-]*[A-Z])(?:[A-Z0-9]{{3,4}}-[A-Z0-9]{{3,4}}|[A-Z0-9]{{5,8}}))
        |(?P<mixed>(?=[A-Za-z0-9-]*\d)(?=[A-Za-z0-9-]*[A-Za-z])(?:[A-Za-z0-9]{{3,5}}-[A-Za-z0-9]{{3,5}}|[A-Za-z0-9]{{4,10}}))
        |(?P<letters>[A-Z]{{3,5}}-[A-Z]{{3,5}}|[A-Za-z]{{4,8}})
    ){_END}""", re.X)
# Letters alone may be any word. These stand where a code could.
_WORDS = set("""
    about account activate apply authy below button cancel click code confirm contact continue copy copied customer dear does down
    email enter expire expired expires found from hello help here important into invalid link login mail message missing need never none
    null only open password paste pending please ready regards request required resend reset security sent share sign signin signup
    soon submit support team thank thanks that there this unknown unsubscribe used user valid verified verify view visit wait
    warning welcome will with wrong your
    amazon apple discord facebook github google icloud linkedin microsoft netflix notion paypal steam telegram twitter whatsapp youtube
""".split())

# --- how a code is attached to its word ---

_FILL = r"""[\s:：=>|*_"'“”‘’「」『』【】\[\]()（）—–-]"""
_LINK = re.compile(rf"(?:{_FILL}|\bis\b|\bare\b|\bbelow\b|\bhere\b|为|為|是|即|如下|见下|您的|你的|\byour\b)*", re.I)
_LINK_BACK = re.compile(r"""["'”’」』】\])）*_]*\s*(?:\bis\b|为|為|是|[-–—:：(（])\s*(?:\w+[ ]){0,4}\w{0,6}""", re.I)
_ASSIGNED = re.compile(r"(?:[:：=]|为|為|是)[\s*_\"'“”‘’「」【】\[\]]*$")

# --- numbers that are something else ---

_OTHER_NAME = re.compile(
    r"""(?:订单|訂單|单|單|流水|交易|发票|工单|运单|快递|编|編|账|帐|帳|账户|帐户|用户|会员|客户|卡|手机|电话|電話|热线|客服|传真|邮编|尾|群|版本|金额|余额
          |\b(?:order|invoice|ticket|case|ref(?:erence)?|transaction|receipt|booking|account|acct|user|customer|member|card|phone|tel|call|fax|zip|postcode
               |version|build|id|uid|ending(?:[ ]in)?|amount|total|balance|room|section|flight|parcel|shipment|tracking))
        [ ]?(?:号码|號碼|号|號|编号|代码|number|num|no\.?|id|\#)?[ ]?(?:is\b|为|為|是|[:：\#(（])?[ ]*$""", re.I | re.X)
_UNIT = re.compile(r"[ ]?(?:分钟|分鐘|小时|小時|秒|天|日|年|月|元|块|积分|人|次|minutes?\b|mins?\b|hours?\b|seconds?\b|days?\b|points?\b|usd\b|cny\b)", re.I)
_DATE = re.compile(r"(?:19|20)\d\d(?:(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))?")

# --- codes that no longer count ---

_OLD = re.compile(
    rf"""(?:旧|舊|之前|以前|先前|此前|上次|上一[个個条條次]?|前一[个個条條次]?|原来|原先|原|过期|過期|失效|作废
          |\b(?:previous|old|older|earlier|former|prior|last|expired|outdated)\b)
        (?:\s|的|了|收到|发送|发|获取|那个|这个|一个|\b(?:your|the|one|sent|received)\b)*
        (?:{_CODE_WORD}|码|碼|\b(?:codes?|one|pin|password)\b)""", re.I | re.X)
_NEW = re.compile(r"新|当前|目前|\b(?:new|current|latest)\b", re.I)
_DEAD = re.compile(
    r"""(?:已经?|均已?|都已?)[ ]?(?:被)?(?:失效|过期|過期|作废|作廢|无效|無效|使用|停用|取消|替换)|不再(?:有效|可用|能用)|不能再用|(?<!否则)(?<!即)无效
        |\b(?:is|are|was|has|have)[ ](?:now[ ]|already[ ]|been[ ]|since[ ])*(?:expired|invalid|void|used|replaced|revoked|cancell?ed)\b
        |\bno[ ]longer[ ](?:valid|works?|active|usable)\b|[(（\[【][ ]*(?:已)?(?:失效|过期|作废|expired|old|旧)""", re.I | re.X)
# Between a code and "expired": a condition, or a word for some other code.
_ELSEWHERE = re.compile(rf"如|若|假如|后|後|前|旧|舊|其他|其它|另|\b(?:if|when|once|after|until|unless|previous|old|earlier|others?|any|all)\b|{_CODE_WORD}|\bcodes?\b", re.I | re.X)
_THIS = re.compile(r"(?:这个|這個|这条|该|該|此|\b(?:this|that)\b)[ ]?(?:验证码|驗證碼|校验码|动态码|码|(?:verification[ ]|security[ ])?code\b)", re.I)

# --- quoted mail ---

_REPLY = re.compile(r"\s*(?:re|aw|sv|回复|回覆|答复|答覆)\s*(?:\[\d+\])?\s*[:：]", re.I)
_FORWARD = re.compile(r"\s*(?:fwd?|wg|转发|轉發|轉寄)\s*[:：]", re.I)
_QUOTE_START = re.compile(
    r"""^[ \t]*(?:On[ ].{4,200}\bwrote[:：]|.{4,200}(?:写道|寫道|来信|写到)[:：]|-{2,}[ ]*(?:Original[ ]Message|原始邮件|原始郵件|原邮件)[ ]*-{2,}
        |_{10,}[ \t]*\n+[ \t]*(?:From|发件人|寄件者)[:：]|(?:From|发件人|寄件者)[:：][^\n]+\n+[ \t]*(?:Sent|Date|To|发送时间|发送日期|日期|收件人|寄件日期)[:：])""", re.M | re.X | re.I)

_WIDE = {c: c - 0xFEE0 for r in (range(0xFF10, 0xFF1A), range(0xFF21, 0xFF3B), range(0xFF41, 0xFF5B)) for c in r}


def _own_text(subject: str, body: str) -> str:
    """What this mail itself says. A forwarded mail is the message; a quoted one is history."""
    subject, body = subject[:500], body[:20000].replace("\r\n", "\n")
    if not _FORWARD.match(subject):
        if m := _QUOTE_START.search(body):
            body = body[:m.start()]
        body = re.sub(r"^[ \t]*>.*$", "", body, flags=re.M)
    if _REPLY.match(subject):
        subject = ""
    text = f"{subject}\n\n{body[:5000]}".translate(_WIDE)
    return re.sub(r"https?://\S+|[\w.+-]+@[\w-]+\.[\w.-]+", " ", text)


def _clause(text: str, start: int, floor: int) -> str:
    """What stands right before a code: its clause, or the line above if the code starts a line."""
    before = text[max(floor, start - 80):start]
    line = before.rpartition("\n")[2]
    if not line.strip(" \t*_\"'“”【[(（"):
        line = before.rstrip().rpartition("\n")[2]
    return re.split(r"[，,。；;!！?？]|\.\s", line)[-1]


def _is_old(text: str, start: int, end: int, floor: int, ceiling: int) -> bool:
    clause = _clause(text, start, floor)
    old = None
    for old in _OLD.finditer(clause):
        pass
    if old and not _NEW.search(clause[old.end():]):
        return True
    after = re.split(r"[。；;!！]|\.\s|\n\s*\n", text[end:min(ceiling, end + 60)])[0]
    dead = _DEAD.search(after)
    if not dead or after[dead.end():].lstrip()[:1] in ("?", "？", "吗"):
        return False
    return not _ELSEWHERE.search(_THIS.sub("", after[:dead.start()]))


def _is_other(text: str, start: int, end: int) -> bool:
    line = text[max(0, start - 60):start].rpartition("\n")[2]
    return bool(re.search(r"\w\*+$", line) or _OTHER_NAME.search(line) or _UNIT.match(text, end))


def _rank(text: str, word: re.Match, c: re.Match, alone: bool, promo: bool, login: bool) -> tuple | None:
    """How well the word vouches for the candidate; lower is better."""
    after = c.start() >= word.end()
    between = text[word.end():c.start()] if after else text[c.end():word.start()]
    reach = (120 if word["strong"] else 50) if after else 80
    if (after and c.start() < word.end()) or (not after and c.end() > word.start()) or len(between) > reach:
        return None
    kind = c.lastgroup
    attached = bool((_LINK if after else _LINK_BACK).fullmatch(between))
    alone = alone and after
    if kind != "digits" and not word["strong"] and promo:
        return None
    if kind == "digits" and _DATE.fullmatch(c[0]) and not attached:
        return None
    if kind == "mixed" and not (attached or alone):
        return None
    if kind == "letters":
        if not (word["strong"] or login) or any(p.lower() in _WORDS for p in c[0].split("-")):
            return None
        intro = text[max(0, c.start() - 200):c.start()].rstrip()  # the line above announces it
        announced = alone and (intro.endswith((":", "：")) or attached or re.search(r"(?:below|following|以下|如下)[^\n]*$", intro, re.I))
        if not (attached and after) and not announced:
            return None
        if re.match(r" [A-Z]{2,}\b", text[c.end():c.end() + 12]):
            return None  # a sentence in capitals
        if c[0].islower() or c[0].istitle():
            # Looks like a word: only as the value of "code:" with nothing following it.
            if not _ASSIGNED.search(between) or not re.match(r"[ \t]*(?:$|[\n，。,.;；!！)）」』】\]\"'”’（(]|[\u4e00-\u9fff])", text[c.end():c.end() + 8]):
                return None
    tier = 0 if attached else 1 if alone else 2
    return (tier + (1.5 if kind == "letters" else 0), not word["strong"], len(between) + (0 if after else 20))


def find_code(subject: str, body: str) -> str | None:
    text = _own_text(subject, body)
    found = list(_CANDIDATE.finditer(text))
    words = [w for w in _KEYWORD.finditer(text) if (w["before"] or "").lower() not in _NOT_LOGIN] if found else []
    if not words:
        return None
    promo, login = bool(_PROMO.search(text)), bool(_LOGIN.search(text))
    codes = [c for c in found if c.lastgroup != "letters"]  # other words are no borders between codes
    code_starts, code_ends, word_starts = [c.start() for c in codes], [c.end() for c in codes], [w.start() for w in words]
    best: dict[str, tuple] = {}
    old = set()
    for c in found:
        near = words[bisect_left(word_starts, c.start() - 160):bisect_right(word_starts, c.end() + 80)]
        if not near:
            continue
        i, j = bisect_right(code_ends, c.start()), bisect_left(code_starts, c.end())
        floor, ceiling = code_ends[i - 1] if i else 0, code_starts[j] if j < len(codes) else len(text)
        value = re.sub(r"[ -]", "", c[0]) if c.lastgroup == "digits" else c[0]
        alone = _alone(text, c)
        ranks = [r for w in near if (r := _rank(text, w, c, alone, promo, login))]
        if not ranks or _is_other(text, c.start(), c.end()):
            continue
        if _is_old(text, c.start(), c.end(), floor, ceiling):
            old.add(value)
            continue
        is_new = bool(_NEW.search(_clause(text, c.start(), floor)))
        rank = (min(ranks)[0], not is_new, *min(ranks)[1:])
        best[value] = min(rank, best.get(value, rank))
    order = sorted((rank, value) for value, rank in best.items() if value not in old)
    if not order:
        return None
    # Another code just as firmly attached to such a word, or offered next to it: which one is meant is a guess.
    if len(order) > 1 and (order[1][0][:3] == order[0][0][:3] and order[0][0][0] < 2 or _offered_together(text, order[0][1], order[1][1])):
        return None
    return order[0][1]


def _alone(text: str, c: re.Match) -> bool:
    left = text[max(0, c.start() - 40):c.start()].rpartition("\n")[2]
    right = text[c.end():c.end() + 40].partition("\n")[0]
    return not re.sub(r"[\s*_|>\"'“”【】\[\]]", "", left + right)


def _offered_together(text: str, a: str, b: str) -> bool:
    a, b = re.escape(a), re.escape(b)
    joint = r"\s*(?:/|、|,|，|or|and|或者?|和|及)\s*"
    return bool(re.search(rf"\b(?:{a}{joint}{b}|{b}{joint}{a})\b", text, re.I))
