"""Preserve failure identifiers while removing run-specific values from incident titles."""
from __future__ import annotations

import errno
import re
import socket
from http import HTTPStatus


# ASCII boundaries also work when a log joins an identifier to Chinese prose.
_LEFT = r"(?:(?<![A-Za-z0-9_])|(?=[\u4e00-\u9fff]))"
_RIGHT = r"(?![A-Za-z0-9_]|[.-][A-Za-z0-9])"
_STATUS = (
    r"http(?:/[0-9](?:\.[0-9])?)?(?:[ _.-]?(?:response[ _.-]?)?status|[ _.-]error"
    r"|\s+(?:returned|responded with)|\s*(?:(?:响应)?状态码?|响应码|错误(?:代?码)?|(?:请求)?返回码?))?(?:[ _.-]?code)?"
    r"|(?:response[ _.-]?)?status(?:[ _.-]?code)?|(?:响应)?状态码|响应码"
)
_CODE = (
    r"(?:(?:biz|business|app|result|return)[ _-]?)?(?:err(?:or)?[ _.-]?)?code"
    r"|reason(?:[ _-]?code)?"
    r"|(?:业务)?(?:错误|异常|失败|返回|原因)(?:代)?码|业务(?:代)?码"
)
_SQLSTATE = r"sql[ _.-]?state"
_NON_ERROR = re.compile(
    r"(?i)\b(?:status|postal|zip|verification|security|access|promo|coupon|one[- ]time|order|version)[- ]+$"
)
_PRIVATE = re.compile(
    r"(?i)(?:(?<![a-z0-9])(?:(?:req(?:uest)?|trace|user|order)[ _-]?(?:id|no|number)"
    r"|(?P<generic>req(?:uest)?|trace|user|order)|id|version"
    r"|password|api[_-]?key|secret|authorization|bearer|(?:(?:auth|access|refresh|api|id)[_-]?)?token)"
    r"""|订单(?:号|编号|ID)?|单号|编号|版本号?|密码|密钥|令牌)["'”’]?\s*(?:(?P<assigned>[:=：＝#])\s*)?["'“‘\[【（(]?$"""
)
_MEASUREMENT = re.compile(r"(?i),[0-9]{3}|\s*(?:[元秒条次%％]|毫秒|(?:ms|seconds?|rows?|bytes?)\b)")
_WRAPPERS = ('""', "''", "“”", "‘’", "[]", "【】", "()", "（）")
_DELIMITERS = "".join(_WRAPPERS)
_SEPARATOR = r"""(?:(?<=码)|(?=[\s:=：＝#为是"'“‘0-9\[【（(－-]))\s*(?:(?:[:=：＝#为是]|(?i:is)\b)\s*)?"""


def _field(name: str, label: str, value: str, separator: str = _SEPARATOR) -> str:
    # Match the *whole* quoted field. A code-shaped prefix must never expose
    # part of a longer quoted value. Include JSON keys and Python dict reprs.
    wrapped = "|".join(rf"{re.escape(a)}(?:{value}){re.escape(b)}" for a, b in _WRAPPERS)
    return (
        rf"""(?:(?P<{name}_key>["']?)(?i:{label})(?P={name}_key)|“(?i:{label})”){separator}"""
        rf"(?P<{name}>{wrapped}|(?:{value}){_RIGHT})"
    )


_HTTP_FIELD = _field("http", _STATUS, r"[1-5][0-9]{2}")
# Without a label, require a corresponding HTTP reason phrase or exception.
_REASONS = "|".join(
    rf"{s.value}(?= (?i:{re.escape(s.phrase)})\b)" for s in HTTPStatus if s.value >= 400
)
_RESPONSE = (
    rf"(?=[1-5])(?P<response>{_REASONS}|[45][0-9]{{2}}(?= (?:Client|Server) Error\b)"
    rf"|(?:(?<=HTTPError[:：] )|(?<=HTTPError[:：]))[1-5][0-9]{{2}}{_RIGHT})"
)
_HTTP_REQUEST = re.compile(
    r"(?i)\b(?:GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS)\s+\S*/\S*\s*"
    r"(?:returned|responded with|返回)\s*$"
)
_AFTER_RETURN = r"(?i:(?<=返回 )|(?<=返回)|(?<=returned )|(?<=responded with ))"
_RETURNED = rf"(?P<returned>{_AFTER_RETURN}[45][0-9]{{2}})"
# SQLSTATE is five alphanumerics. Require a digit to exclude prose like "ERROR".
_SQLSTATE_FIELD = _field("sqlstate", _SQLSTATE, r"(?=[A-Za-z]{0,4}[0-9])[A-Za-z0-9]{5}")
_NUMERIC_CODE = r"[-－]?[0-9]{1,8}"
_CODE_VALUE = (
    _NUMERIC_CODE + r"|(?!HTTP\b)[A-Z][A-Z0-9_-]{0,46}[A-Z0-9]|[0-9]{2}[A-Z][A-Z0-9]{2}"
    r"|[a-z]{1,8}[_-]?[0-9]{1,8}|[a-z]{2,16}(?:_[a-z]{2,12}){1,3}"
)
_CODE_FIELD = _field("code", _CODE, _CODE_VALUE)
# A log prefix like "ERROR: POST" is weaker than an explicit code field.
# Leave a following field name (e.g. STATUS_CODE=...) for the next match.
_ERROR_FIELD = _field(
    "error", r"err(?:or)?|错误", rf"(?=[A-Za-z]{{0,46}}[0-9_－-])(?:{_CODE_VALUE})",
    rf"\s*[:=：＝]\s*(?!(?i:{_STATUS}|{_CODE}|{_SQLSTATE})(?![A-Za-z_]))",
) + r"(?!\s*[:=：＝])"
_EXCEPTION = r"(?P<exception>[A-Z][A-Za-z0-9_]{0,95}(?:Error|Exception|Timeout))"
# Use standard symbols (including aliases), not a guess based on an initial E.
_ERRNO_NAMES = {name for name in vars(errno) if name.startswith("E")} | {
    name for name in vars(socket) if name.startswith("EAI_")
} | {"ENOTFOUND"}  # Also common in DNS errors from Node.js.
_ERRNO_FIELD = _field("errno", "errno", _NUMERIC_CODE + r"|[Ee][A-Za-z0-9_]{2,24}")
_BARE_CODE = (
    rf"(?P<bare>{'|'.join(sorted(_ERRNO_NAMES))}|E[0-9]{{3,8}}"
    rf"|ERR(?:OR)?[_-](?!CODE{_RIGHT})[A-Z0-9_][A-Z0-9_-]{{0,39}})"
)
# Recognize codes in protocol positions, not arbitrary IDs inside a sentence.
_PREFIXED = (
    rf"(?P<prefixed>(?:{_AFTER_RETURN}|(?<=[\[【(（])(?=[A-Z_-]{{3,11}}[0-9]{{2,6}}[\]】)）])"
    r"|^(?=[A-Z_-]{3,11}[0-9]{2,5}(?:[\s:：]|$)))[A-Z]{2,10}[-_][0-9]{2,6})"
)
_REFERENCE = re.compile(
    r"(?i)(?:\b(?:order|invoice|tracking|shipment|reference|ticket|request|job|user|account|id)|"
    r"单号|订单|流水号|编号|工单|用户|账号)\s*(?:id|no)?\s*[:：=#]?\s*[\[【(（]?$"
)
# Preserve the complete enhanced SMTP reply. The first three digits alone
# are too broad to separate e.g. different permanent delivery failures.
_SMTP = r"(?P<smtp>[45][0-9]{2}\s+[45]\.[0-7]\.[0-9]{1,3})(?![\d.])"
_STATUS_PARENS = r"(?P<status_parens>(?<=[（(])[45][0-9]{2}(?=[）)]))"
_REJECTED = re.compile(r"(?i)(?:rejected|forbidden|unauthorized|denied|拒绝|未授权|禁止)\s*[（(]$")
_CONSTRAINT = r"(?P<constraint>(?<=[\[【(（])2350[235](?=[\]】)）])|2350[235](?=\s+(?:on\s+)?\w+_(?:fkey|pkey|key)\b))"
_DATABASE = re.compile(
    r"(?i)\b(?:insert|update|table|column|sql|constraint|key|null)\b|_(?:fkey|pkey|key)\b|"
    r"写入|落库|入库|非空|为空|数据库|主键|外键|约束"
)
_SIGNAL = re.compile(
    rf"{_LEFT}(?:{_HTTP_FIELD}|{_SQLSTATE_FIELD}|{_ERRNO_FIELD}|{_CODE_FIELD}|{_ERROR_FIELD}|{_SMTP}|{_RESPONSE}|"
    rf"{_STATUS_PARENS}|{_CONSTRAINT}|"
    rf"(?:{_EXCEPTION}|{_BARE_CODE}|{_RETURNED}|{_PREFIXED}){_RIGHT})"
)

# Alternatives inside the quoted strings are disjoint, including escaped quotes.
_STRING = r""""(?:[^"\\]|\\.)*"|(?<![A-Za-z])'(?:[^'\\]|\\.)*'|“[^“”]*”|‘[^‘’]*’"""
_QUOTED = rf"(?<!\\)(?P<quoted>{_STRING})"
_ORDER = (
    r"(?P<order>(?i:order(?:[ _-]?(?:id|no|number))?|订单(?:号|编号|ID)?|单号)\s*(?:[:=：#]\s*)?)"
    r"(?P<reference>(?=[A-Za-z_-]{0,32}[0-9])[A-Za-z0-9_-]{1,128})(?![A-Za-z0-9_-])"
)
_UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
_TIME = (
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:?[0-9]{2})?"
)
_TOKEN = re.compile(
    rf"{_SIGNAL.pattern}|{_QUOTED}|{_LEFT}(?:{_ORDER}|"
    rf"(?P<id>(?i:{_UUID}|[0-9a-f]{{8,}}|[a-z]{{2,8}}-\d{{6,8}}-\d{{3,}}|(?:ord|req)[-_][a-z0-9]+|ord[0-9]+))|"
    rf"(?P<number>{_TIME}|\d+(?:\.\d+)?))(?![A-Za-z0-9_])"
)


def _after(pattern: re.Pattern[str], match: re.Match[str]) -> re.Match[str] | None:
    """Only inspect local context, even with many fields in one long title."""
    return pattern.search(match.string, max(0, match.start() - 64), match.start())


def _identifier(match: re.Match[str]) -> tuple[str, str] | None:
    """Return display text and a typed key. Only return validated identifier values."""
    kind = match.lastgroup
    value = match[kind].strip(_DELIMITERS).replace("－", "-")
    private = _after(_PRIVATE, match)
    # "request: E1234" can be a reference. "request: HTTP 403" has a clear label.
    if private and (kind in ("bare", "exception", "response", "smtp", "prefixed", "constraint") or
                    (private["assigned"] and not private["generic"])):
        return None
    numeric = value.lstrip("-").isdigit()
    if numeric and _MEASUREMENT.match(match.string, match.end()):
        return None
    if kind == "errno" and not numeric and value.upper() not in _ERRNO_NAMES:
        return None
    if kind == "returned" and not _after(_HTTP_REQUEST, match):
        return None
    if kind == "smtp":
        reply, status = value.split()
        if reply[0] != status[0]:
            return None
        return f"SMTP {reply} {status}", f"smtp:{reply} {status}"
    if kind == "prefixed" and (_after(_REFERENCE, match) or
                               re.match(r"(?:ORD|ORDER|REQ|ID|SO|PK|SK|API|TOKEN|REF|USER|TRACE|UUID|INVNO)[-_]", value)):
        return None
    if kind == "status_parens" and not _after(_REJECTED, match):
        return None
    if kind == "constraint":
        context = match.string[max(0, match.start() - 64):match.end() + 64]
        if _after(_REFERENCE, match) or not _DATABASE.search(context):
            return None
    if kind in ("http", "response", "returned", "status_parens"):
        return f"HTTP {value}", f"http:{value}"
    if kind == "exception":
        return value, f"exception:{value}"
    if kind in ("code", "error", "bare"):
        if _after(_NON_ERROR, match):
            return None
        if re.fullmatch(r"(?i)v[0-9]+", value) or re.match(
            r"(?i)(?:ord(?:er)?|req(?:uest)?|trace)[_-].*[0-9]", value
        ):
            return None
        if re.search(r"[0-9]{9}", value) or re.fullmatch(_UUID, value, re.I):
            return None
        if kind != "bare" and not numeric and re.fullmatch(r"[0-9a-f]{8,}", value, re.I):
            return None
        if re.match(r"(?i)(?:sk|pk|secret|token|password|api_key|bearer)[_-]", value):
            return None
    value = value.upper()
    return f"code={value}", f"code:{value}"


def classify(text: str) -> tuple[str, tuple[str, ...]]:
    """Produce the masked title and typed grouping keys in one pass."""
    parts = []
    keys = set()
    end = 0
    for match in _TOKEN.finditer(text):
        parts.append(text[end:match.start()])
        end = match.end()
        kind = match.lastgroup
        if kind == "id":
            parts.append("<id>")
        elif kind == "number":
            parts.append("<n>")
        elif kind == "reference":
            ref = match["reference"]
            parts.append(match["order"] + ("<n>" if ref.isdigit() and len(ref) < 8 else "<id>"))
        elif kind == "quoted" and _after(_PRIVATE, match):
            parts.append("<v>")
        else:
            # A quoted message may itself contain a failure. Never reinsert the
            # original message or the non-identifier portions of a quoted value.
            if kind == "quoted":
                inner = re.sub(r"""\\(["'])""", r"\1", match[0][1:-1])
                signals = _SIGNAL.finditer(inner)
            else:
                signals = (match,)
            identifiers = [item for m in signals if (item := _identifier(m))]
            if not identifiers and kind in ("returned", "status_parens", "constraint"):
                parts.append("<n>")
                continue
            if not identifiers and kind in ("code", "error"):
                parts.append(text[match.start():match.start(kind)])
            parts.append(" ".join(display for display, _ in identifiers) or "<v>")
            keys.update(key for _, key in identifiers)
    parts.append(text[end:])
    return "".join(parts).strip(), tuple(sorted(keys))


def normalize(text: str) -> str:
    """Mask variable values, preserving HTTP statuses, exceptions and error codes."""
    return classify(text)[0]


def semantic_key(text: str) -> tuple[str, ...]:
    """Extract a sorted, duplicate-free partition key from the original title."""
    return classify(text)[1]
