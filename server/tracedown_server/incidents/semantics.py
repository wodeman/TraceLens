"""Conservative, offline bilingual evidence for failures of a single named tool.

A reason must have an object or phase. Keep explicit identifiers unless they
are synonyms of that exact reason. Never infer a cause from the tool name.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Fault:
    label: str
    identifiers: tuple[str, ...]


# A row requires *all* its expressions. Keep the object and the failure separate
# so word order, punctuation and language may differ between the two.
def _rule(label, *expressions):
    return label, tuple(re.compile(expr, re.I) for expr in expressions)


_TIMEOUT = r"timed? ?out|超时"
_LIMIT = r"too (?:many|large|big)|exceed|over limit|limit exceeded|过大|超限|超过|超出|限制"
_DENIED = r"permission denied|access denied|insufficient privilege|not authorized|无权|未获授权|权限不足|没有权限|缺少.{0,32}权限|拒绝访问"
_EXISTS = r"already exists?|duplicate|已存在|仍存在|重复"
_MISSING = r"not found|missing|does not exist|no such|不存在|找不到|未找到|缺失"
_RULES = (
    _rule("connect timeout", _TIMEOUT, r"connect(?:ion)? ?timed? ?out|establish.{0,20}connection|tcp handshake|建连|建立.{0,8}连接|连接超时"),
    _rule("read timeout", _TIMEOUT, r"read ?timed? ?out|reading response|first byte|no response|response headers|读取超时|读超时|首字节|无响应|等待响应|未收到响应"),
    _rule("write timeout", _TIMEOUT, r"write ?timeout|sending request|写入超时|发送超时"),
    _rule("pool timeout", _TIMEOUT, r"pool ?timeout|acquir.{0,24}connection|连接池|获取连接"),
    _rule("connection refused", r"connection refused|connect refused|拒绝连接|连接被拒"),
    _rule("connection reset", r"connection reset|连接.{0,4}重置"),
    _rule("dns failure", r"\bdns\b|域名|host ?name|主机", r"nxdomain|not found|resolution failed|cannot resolve|无法解析|解析失败|不存在"),
    _rule("link expired", r"\b(?:url|link)\b|链接|下载地址", r"expired|expiry|过期|失效|已过有效期"),
    _rule("certificate expired", r"\bcert(?:ificate)?\b|证书", r"expired|过期"),
    _rule("certificate untrusted", r"\bcert(?:ificate)?\b|证书", r"unknown ca|self signed|untrusted|unknown authority|不受信任|自签名|未知颁发"),
    _rule("token expired", r"\b(?:token|jwt)\b|令牌|凭证", r"expired|过期"),
    _rule("token invalid", r"\b(?:token|jwt)\b|令牌", r"invalid|malformed|无效|格式错误"),
    _rule("signature mismatch", r"signature|签名|验签", r"invalid|mismatch|does not match|验签失败|签名验证失败|不匹配|不一致|无效"),
    _rule("rate limit", r"too many requests|rate limit|throttl|requests per (?:second|minute)|限流|请求.{0,8}频繁|请求速率"),
    _rule("quota exhausted", r"\bquota\b|配额|额度", r"exhausted|exceeded|用尽|耗尽|超出|不足"),
    _rule("disk capacity", r"\bdisk\b|磁盘|存储空间|device", r"full|no space|out of space|flood stage|watermark|空间不足|已满|水位|用尽"),
    _rule("storage quota", r"disk quota|storage quota|磁盘配额|存储配额", r"exceeded|over |exhausted|已用完|耗尽|不足|超出"),
    _rule("schema exists", r"\bschema\b|数据库模式", _EXISTS),
    _rule("schema permission", r"\bschema\b|数据库模式", _DENIED),
    _rule("alias missing", r"\balias\b|别名", _MISSING),
    _rule("file missing", r"\bfile\b|文件", _MISSING),
    _rule("file exists", r"\bfile\b|文件", _EXISTS),
    _rule("file permission", r"\bfile\b|文件", _DENIED),
    _rule("directory missing", r"\b(?:directory|folder)\b|目录|文件夹", _MISSING),
    _rule("directory read only", r"\b(?:directory|folder)\b|目录|文件夹", r"read only|reading only|只读|仅可读"),
    _rule("bucket missing", r"\bbucket\b|存储桶", _MISSING),
    _rule("table missing", r"\btable\b|数据表", _MISSING),
    _rule("column missing", r"\bcolumn\b|字段|数据列", _MISSING),
    _rule("object missing", r"\bobject\b|对象", _MISSING),
    _rule("insufficient funds", r"insufficient (?:funds|balance)|余额不足|资金不足"),
    _rule("insufficient inventory", r"out of stock|insufficient (?:stock|inventory)|库存不足|缺货"),
    _rule("unique constraint", r"duplicate key|unique (?:constraint|violation)|唯一(?:键|约束|索引).{0,8}(?:冲突|违反|重复)|违反.{0,8}唯一约束|主键重复"),
    _rule("foreign key constraint", r"foreign key|外键|key .{1,80}not present in table", r"violation|violates|fails|not present in table|违反|冲突|失败"),
    _rule("not null constraint", r"not null (?:constraint|violation)|cannot be null|非空约束|字段.{1,24}不能为空"),
    _rule("deadlock", r"\bdeadlock\b|死锁"),
    _rule("lock timeout", _TIMEOUT, r"lock wait|waiting for (?:\w+ ){0,2}lock|锁等待|等待.{0,6}锁"),
    _rule("before time window", r"window (?:opens|not yet open)|before.{0,15}window|早于.{0,12}(?:时间|开始)|(?:时段|窗口).{0,8}(?:未开始|未开启)"),
    _rule("after time window", r"window (?:already |has )?closed|after.{0,15}window|晚于.{0,12}(?:时间|结束)|(?:时段|窗口).{0,8}(?:已结束|已关闭)"),
    _rule("payload size limit", _LIMIT, r"payload|file size|[kmgt]i?b\b|\bbytes\b|文件大小|体积|字节数"),
    _rule("pixel limit", _LIMIT, r"pixels?|resolution|像素|分辨率"),
)

# An identifier with the same meaning may appear in only one translation.
# Keep broader HTTP statuses and unrelated application codes in the key.
_EQUIVALENT = {
    "connect timeout": "exception:ConnectTimeout",
    "read timeout": "exception:ReadTimeout",
    "write timeout": "exception:WriteTimeout",
    "pool timeout": "exception:PoolTimeout",
    "connection refused": "code:ECONNREFUSED",
    "connection reset": "code:ECONNRESET",
    "disk capacity": "code:ENOSPC",
    "storage quota": "code:EDQUOT",
    "payload size limit": "code:PAYLOAD_TOO_LARGE",
    "pixel limit": "code:TOO_MANY_PIXELS",
    "schema exists": "code:42P06",
    "unique constraint": "code:23505",
    "foreign key constraint": "code:23503",
    "not null constraint": "code:23502",
    "deadlock": "code:40P01",
}
_BY_ID = {value: key for key, value in _EQUIVALENT.items()}
_BY_ID.update({
    "exception:UnknownHostException": "dns failure",
    "exception:FileNotFoundError": "file missing",
    "exception:FileNotFoundException": "file missing",
    "exception:FileExistsError": "file exists",
    "exception:ConnectionRefusedError": "connection refused",
    "exception:ConnectionResetError": "connection reset",
    "exception:ConnectTimeoutException": "connect timeout",
    "exception:ReadTimeoutException": "read timeout",
    "code:ENOTFOUND": "dns failure",
})
# Qualifiers which change the cause must not disappear in a short label.
_CONTRADICTION = re.compile(
    r"\b(?:never|not (?!(?:known|found|authorized|yet open|complete|create|exist|match|present in table|null)\b)|"
    r"above|below|increase|decrease|debit|credit|allow|deny)\b|"
    r"高于|低于|并非|没有过期|未过期|未超时|未超过|未超限|没有超时", re.I,
)
_OPERATION = re.compile(
    r"(?<![./\w-])(?:read|write|create|update|delete|open|closed|enabled|disabled)\b|读操作|写操作|启用|停用", re.I,
)
_GENERIC = {"code:INTERNAL_ERROR", "code:BAD_REQUEST", "code:UNKNOWN_ERROR", "code:SERVER_ERROR",
            "code:VALIDATION_ERROR", "code:INVALID_ARGUMENT", "code:INVALID_INPUT"}
_SPECIFIC = re.compile(
    r"code:(?:E[0-9]{3,8}|[0-9]{4,6}|[0-9]{2}[A-Z][A-Z0-9]{2}|[A-Z]{2,10}[-_]?[0-9]{2,6}|"
    r"[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+|ECONNABORTED|EACCES|ETIMEDOUT|ENOENT|EPIPE|EEXIST|EPERM|EROFS)"
)

_CONSTRAINT_NAME = re.compile(r"(?i)(?<![a-z0-9_])[a-z][a-z0-9_]{1,57}_(?:fkey|key|pkey)(?![a-z0-9_])")
_QUOTED_CONSTRAINT = re.compile(
    r"""(?i)(?:\bconstraint\b|唯一约束|外键约束)\s*["'\x60]([a-z_][a-z0-9_]{0,62})["'\x60]"""
)


def constraint_names(text: str, normalized: str) -> tuple[str, ...]:
    """Only use schema identifiers in the scope digest, never record offending values."""
    names = set(_CONSTRAINT_NAME.findall(normalized))
    names.update(_QUOTED_CONSTRAINT.findall(text[:2048]))
    return tuple(sorted(names))


def identify(normalized: str, signals: tuple[str, ...]) -> Fault | None:
    """Resolve only unambiguous causes. Leave other messages to Drain."""
    if len(normalized) > 2048:
        return None
    if len(signals) == 1 and signals[0].startswith("smtp:"):
        return Fault("SMTP " + signals[0][5:], signals)
    if len(signals) > 1:
        # A transport status can wrap one business error. Both must agree.
        if len(signals) == 2 and signals[0].startswith("code:") and signals[1].startswith("http:"):
            cause = identify(normalized, signals[:1])
            if cause:
                return Fault(f"HTTP {signals[1][5:]} {cause.label}", signals)
        return None
    text = normalized.replace("_", " ").replace("-", " ")
    if _CONTRADICTION.search(text):
        return None
    key = signals[0] if signals else ""
    reasons = {label for label, checks in _RULES if all(p.search(text) for p in checks)}
    if key in _BY_ID:
        reasons.add(_BY_ID[key])
    if key == "exception:SocketTimeoutException":
        if re.search(r"\bread\b|读取|读超时", text, re.I):
            reasons.add("read timeout")
        if re.search(r"\bconnect\b|建连|连接超时", text, re.I):
            reasons.add("connect timeout")
    if "storage quota" in reasons:
        reasons.discard("quota exhausted")
    if "directory missing" in reasons:
        reasons.discard("file missing")
    if key == "http:403" and not reasons and re.search(
            r"permissions? (?:deny|denied)|lacks? (?:read |write )?access|access denied|无权|未获.{0,20}权限|权限不足",
            text, re.I):
        reasons.add("insufficient permission")
    if len(reasons) > 1:
        # An ambiguous message can repeat exactly. Do not let Drain turn
        # a differing cause into a wildcard in an otherwise similar title.
        return Fault(normalized, signals)
    if not reasons:
        # Generic codes often describe only the wrapper, e.g. INTERNAL_ERROR.
        if _SPECIFIC.fullmatch(key) and not _OPERATION.search(normalized) and key not in _GENERIC:
            return Fault("code=" + key[5:], signals)
        return None

    label = reasons.pop()
    if (key, label) in {("code:28", "disk capacity"), ("code:122", "storage quota")}:
        # A numeric errno alone is platform-specific. Require matching prose.
        key = ""
    if label.endswith((" permission", " missing")):
        # Reading a file and overwriting it may need different privileges.
        actions = {m.group().lower() for m in _OPERATION.finditer(normalized)}
        if label == "schema permission":
            actions.discard("create")
        if label == "alias missing" and "write alias" in text.lower():
            actions.discard("write")
        if actions:
            return None
    if key == "code:42501" and label == "schema permission":
        # Insufficient privilege alone doesn't say which resource was denied.
        key = ""
    # Do not invent an observed exception or error code for natural language.
    if key == _EQUIVALENT.get(label) or (key.startswith("exception:") and _BY_ID.get(key) == label):
        key = ""
    ids = (key,) if key else ()
    if key.startswith("http:"):
        return Fault(f"HTTP {key[5:]} {label}", ids)
    if key.startswith("code:"):
        return Fault(f"code={key[5:]} {label}", ids)
    return Fault(f"{key[10:]} {label}" if key else label, ids)
