"""Preserve failure identifiers while removing run-specific values from incident titles."""
from __future__ import annotations

import re
from http import HTTPStatus


# ASCII boundaries also work when a log joins an identifier to Chinese prose.
_LEFT = r"(?:(?<![A-Za-z0-9_])|(?=[\u4e00-\u9fff]))"
_RIGHT = r"(?![A-Za-z0-9_]|[.-][A-Za-z0-9])"
_STATUS = (
    r"http(?:/[0-9](?:\.[0-9])?)?(?:[ _.-]?(?:response[ _.-]?)?status|[ _.-]error)?(?:[ _.-]?code)?"
    r"|(?:response[ _.-]?)?status(?:[ _.-]?code)?|(?:http\s*)?(?:响应)?状态码|响应码|http错误码"
)
_CODE = (
    r"(?:(?:biz|business|app|result|return)[ _-]?)?(?:err(?:or)?[ _.-]?)?code"
    r"|reason(?:[ _-]?code)?|sqlstate|errno|err(?:or)?(?=\s*[:=])"
    r"|(?:业务)?(?:错误|异常|失败|返回|原因)(?:代)?码|业务(?:代)?码"
)
_NON_ERROR = re.compile(r"(?i)\b(?:status|postal|zip|verification|security|access|promo|coupon|one[- ]time|order)[- ]+$")
_PRIVATE = re.compile(
    r"(?i)(?:\b(?:(?:request|trace|user|order)[ _-]?(?:id|no|number)?|id|password|api[_-]?key|secret"
    r"|(?:(?:auth|access|refresh|api|id)[_-]?)?token)"
    r"""|订单(?:号|编号|ID)?|单号)["']?\s*(?:[:=：#]\s*)?["']?$"""
)


def _field(name: str, label: str, value: str) -> str:
    # Match the *whole* quoted field. A code-shaped prefix must never expose
    # part of a longer quoted value. Include JSON keys and Python dict reprs.
    return (
        rf"""(?P<{name}_key>["']?)(?i:{label})(?P={name}_key)"""
        rf"""(?:(?<=码)|(?=[\s:=：#为是"'“0-9\[-]))\s*(?:(?:[:=：#为是]|(?i:is)\b)\s*)?"""
        rf"""(?P<{name}>"(?:{value})"|'(?:{value})'|“(?:{value})”|\[(?:{value})\]|(?:{value}){_RIGHT})"""
    )


_HTTP_FIELD = _field("http", _STATUS, r"[1-5][0-9]{2}")
# Without a label, require a corresponding HTTP reason phrase or exception.
_REASONS = "|".join(
    rf"{s.value}(?= (?i:{re.escape(s.phrase)})\b)" for s in HTTPStatus if s.value >= 400
)
_RESPONSE = (
    rf"(?=[1-5])(?P<response>{_REASONS}|[45][0-9]{{2}}(?= (?:Client|Server) Error\b)"
    rf"|(?<=HTTPError: )[1-5][0-9]{{2}}{_RIGHT})"
)
_HTTP_REQUEST = re.compile(
    r"(?i)\b(?:GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS)\s+(?:/|https?://)\S+\s*"
    r"(?:returned|responded with|返回)\s*$"
)
_AFTER_RETURN = r"(?i:(?<=返回 )|(?<=返回)|(?<=returned )|(?<=responded with ))"
_RETURNED = rf"(?P<returned>{_AFTER_RETURN}[45][0-9]{{2}})"
_CODE_FIELD = _field(
    "code", _CODE,
    # Numeric, symbolic, SQLSTATE and lower-case provider codes. Arbitrary
    # mixed-case strings, paths, domains and unbounded IDs aren't codes.
    r"-?[0-9]{1,8}|(?!HTTP\b)[A-Z][A-Z0-9_-]{0,46}[A-Z0-9]|[0-9]{2}[A-Z][A-Z0-9]{2}"
    r"|[a-z]{1,8}[_-]?[0-9]{1,8}|[a-z]{2,16}(?:_[a-z]{2,12}){1,3}",
)
_EXCEPTION = r"(?P<exception>[A-Z][A-Za-z0-9_]{0,95}(?:Error|Exception|Timeout))"
_BARE_CODE = r"(?P<bare>E[0-9]{3,8}|ERR(?:OR)?[_-](?!CODE\b)[A-Z0-9_][A-Z0-9_-]{0,39})"
# Unlabelled namespaced codes need both a format and a failure context.
_PREFIXED = rf"(?P<prefixed>(?:(?<=\[)(?=[A-Z_-]{{3,11}}[0-9]{{2,6}}\])|{_AFTER_RETURN})[A-Z]{{2,10}}[-_][0-9]{{2,6}})"
_FAILURE = re.compile(r"(?i)(?:\b(?:error|failed|rejected|failure|returned)|失败|拒绝|错误|返回)\s*[:：]?\s*\[?$")
_SIGNAL = re.compile(
    rf"{_LEFT}(?:{_HTTP_FIELD}|{_CODE_FIELD}|{_RESPONSE}|"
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


def _after(pattern: re.Pattern[str], match: re.Match[str]) -> bool:
    """Only inspect local context, even with many fields in one long title."""
    return bool(pattern.search(match.string, max(0, match.start() - 64), match.start()))


def _identifier(match: re.Match[str]) -> tuple[str, str] | None:
    """Return display text and a typed key. Only return validated identifier values."""
    kind = match.lastgroup
    value = match[kind].strip("\"'“”[]")
    if kind in ("bare", "exception", "response") and _after(_PRIVATE, match):
        return None
    if kind == "returned" and not _after(_HTTP_REQUEST, match):
        return None
    if kind == "prefixed" and (not _after(_FAILURE, match) or
                               re.match(r"(?:ORD|ORDER|REQ|ID|SO|PK|SK|API|TOKEN)[-_]", value)):
        return None
    if kind in ("http", "response", "returned"):
        return f"HTTP {value}", f"http:{value}"
    if kind == "exception":
        return value, f"exception:{value}"
    if kind == "code":
        if _after(_NON_ERROR, match):
            return None
        if re.search(r"[0-9]{9}", value) or re.fullmatch(_UUID, value, re.I):
            return None
        if not value.isdigit() and re.fullmatch(r"[0-9a-f]{8,}", value, re.I):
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
            if not identifiers and kind == "returned":
                parts.append("<n>")
                continue
            if not identifiers and kind == "code":
                parts.append(text[match.start():match.start("code")])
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
