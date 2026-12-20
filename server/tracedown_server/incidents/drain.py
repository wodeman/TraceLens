"""Online Drain grouping. A composite index stores the fixed-depth tree shared by workers.

Each leaf is scoped to a project and its evidence, token count and leading
token. Only the matching leaf is scored. Keep the incident's identity stable
when a template learns a new parameter. The project transaction protects the
search, template update and incident membership change as one operation.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

from .normalization import classify
from .semantics import constraint_names, identify

SCHEMA = """
CREATE TABLE IF NOT EXISTS incident_templates (
    incident_id INTEGER PRIMARY KEY,
    scope       TEXT NOT NULL,
    token_count INTEGER NOT NULL,
    branch      TEXT NOT NULL,
    tokens      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS incident_template_leaf
    ON incident_templates(scope, token_count, branch, incident_id);
"""

# Exact matching still works for oversized or very short messages.
MAX_TOKENS = 128
MAX_CANDIDATES = 128
MIN_SIMILARITY = 0.70
# Never turn an action, outcome or negation into a free parameter just
# because two error messages have a long common prefix.
_MEANING = re.compile(
    r"\b(?:not|no|never|missing|invalid|expired|denied|forbidden|unauthorized|"
    r"rejected|accepted|failed|succeeded|refused|timeout|cancelled|canceled|"
    r"read|write|create|update|delete|insert|remove|enable|disable|allow|deny|"
    r"above|below|over|under|high|low|higher|lower|before|after|greater|less|"
    r"opens?|opening|closed?|closing|starts?|ends?|"
    r"increase|decrease|exceeded|insufficient|positive|negative)\b|"
    r"高于|低于|大于|小于|超过|不足|早于|晚于|允许|拒绝|禁止|启用|停用",
    re.IGNORECASE,
)
_REASON = re.compile(r"\b(?i:reason|cause|result)[\s:=]+([A-Z][A-Z0-9_]{1,47})\b")
# Quoted arguments normally disappear. Keep the order of a small, closed
# vocabulary of expected/actual operations without retaining arbitrary values.
_OPERATION = re.compile(
    r"""(?:\b(?:expected|actual|received|got|posted|observed)\b|预期|实际)\s*[:=：]?\s*"""
    r"""["'“](read|write|credit|debit|allow|deny|open|closed|inbound|outbound|"""
    r"""true|false|enabled|disabled|increase|decrease|借|贷|允许|拒绝|开启|关闭)["'”]""",
    re.IGNORECASE,
)

# Only collapse wording when a named tool supplies a specific fault identifier.
# A generic HTTP status or exception alone cannot identify a root cause.
_HTTP_HINTS = {
    "http:401": ("expired token", re.compile(r"token|令牌", re.I), re.compile(r"\bexpired\b|已过期", re.I)),
    "http:403": ("insufficient scope", re.compile(
        r"\b(?:insufficient[_ ]scope|missing (?:scope|permission))\b|缺少.{0,32}权限|未获授权", re.I)),
    "http:429": ("rate limit", re.compile(
        r"\b(?:too many requests|rate[- ]limit(?:ed)?|throttled|retry-after)\b|请求(?:限额|次数)|限流", re.I)),
}
_CONFLICT = re.compile(
    r"\b(?:not|never|above|below|increase|decrease|enabled|disabled|allow|deny|credit|debit)\b|"
    r"(?<![.\w])(?:read|write|create|delete|open|closed)\b|"
    r"高于|低于|大于|小于|早于|晚于|允许|启用|停用|未过期|没有过期", re.I,
)


def _tool_template(signals, normalized):
    """Prefer one unambiguous machine identifier over incidental message wording."""
    if len(signals) != 1 or _CONFLICT.search(normalized):
        return None
    key = signals[0]
    if re.fullmatch(r"code:[A-Z]{2,10}[-_][0-9]{2,6}", key):
        return "code=" + key[5:]
    if re.fullmatch(r"exception:(?:[A-Z][a-zA-Z]*(?:Decode|Encode)Error|(?:Read|Write|Connect|Pool)Timeout)", key):
        return key.split(":", 1)[1]
    if key in _HTTP_HINTS:
        reason, *checks = _HTTP_HINTS[key]
        if all(check.search(normalized) for check in checks):
            return f"HTTP {key[5:]} {reason}"
    return None


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def legacy_title(text: str) -> str:
    """Reconstruct a v1 lookup key only. Never group new messages on this key."""
    text = re.sub(r"'[^']*'|\"[^\"]*\"", "<v>", text)
    text = re.sub(r"\b[0-9a-f]{8,}\b", "<id>", text)
    return re.sub(r"\b\d+(?:\.\d+)?\b", "<n>", text).strip()


def _score(template, tokens):
    # Wildcards earn no similarity credit. Store them as JSON null so a
    # literal "<*>" from an application cannot itself act as a wildcard.
    if template == tokens:
        return 1.0
    matches = sum(a == b for a, b in zip(template, tokens))
    if matches < 3:
        return 0.0
    return matches / len(tokens)


@dataclass(frozen=True)
class Message:
    scope: str
    tokens: list[str]
    branch: str
    # Only used to adopt an existing v2 row. Different translations may
    # have different old signatures while describing the same failure.
    previous_seed: str | None = field(default=None, compare=False)

    @classmethod
    def build(cls, project, sig):
        text = sig["title"]
        normalized, signals = classify(text)
        reasons = _REASON.findall(normalized)
        operations = [op.lower() for op in _OPERATION.findall(text)]
        boundary = [project, sig["category"], sig["agent"], sig["target"]]
        fault = None
        if sig["category"] == "tool_failure" and sig["target"] and sig["agent"]:
            # A successful transport can still carry a business error.
            faults = tuple(s for s in signals if not s.startswith("http:2"))
            template = _tool_template(faults, normalized)
            if not template or template.endswith("Timeout") or template.startswith("code="):
                fault = identify(normalized, faults)
                if fault is None:
                    # Conflicting evidence must not collapse to a bare code.
                    template = None
                elif fault.label == template:
                    # The existing exact key already covers this case.
                    fault = None
            if template:
                normalized, signals = template, faults
        tokens = normalized.split()
        meaning = [m.group().lower() for m in _MEANING.finditer(normalized)]
        scope = _digest([*boundary, signals, meaning, reasons, operations])
        first = tokens[0] if tokens else ""
        branch = "*" if any(c.isdigit() for c in first) else _digest(first)
        literal = cls(scope, tokens, branch)
        if not fault:
            return literal
        # A concept is an exact key. Never let wildcard generalization merge
        # neighboring concepts such as two phases of a network timeout.
        evidence = ["semantic", *boundary, fault.label, fault.identifiers, reasons, operations]
        if fault.label in ("unique constraint", "foreign key constraint"):
            # A SQLSTATE identifies a violation type, not the violated constraint.
            names = constraint_names(text, normalized)
            if names:
                evidence.append(names)
        scope = _digest(evidence)
        return cls(scope, fault.label.split(), "semantic", literal.seed)

    @property
    def seed(self):
        # Bound index size even for long error messages or tool payloads.
        return "v2:" + _digest([self.scope, self.tokens])

    def match(self, store, project, sig):
        if self.previous_seed:
            # Use the template index so even adopted incidents retain their public signature.
            exact = store.query("SELECT incident_id AS id FROM incident_templates "
                                "WHERE scope=? AND token_count=? AND branch=? ORDER BY incident_id LIMIT 1",
                                (self.scope, len(self.tokens), self.branch))
        else:
            exact = store.query("SELECT id FROM incidents WHERE project IS ? AND signature=?",
                                (project, self.seed))
        if exact:
            return exact[0]["id"]
        # Adopt a legacy incident only if its original example also matches
        # the new key. A v1 "HTTP <n>" alone is ambiguous.
        legacy = " | ".join([sig["category"], str(sig["agent"]), str(sig["target"]),
                             legacy_title(sig["title"])])
        old = store.query("SELECT id, root_cause, category, agent, target FROM incidents "
                          "WHERE project IS ? AND signature IN (?,?) ORDER BY id",
                          (project, legacy, self.previous_seed or legacy))
        for row in old:
            if Message.build(project, dict(row, title=row["root_cause"])) == self:
                self.remember(store, row["id"])
                return row["id"]
        if self.previous_seed or not 4 <= len(self.tokens) <= MAX_TOKENS:
            return None
        rows = store.query(
            "SELECT incident_id, tokens FROM incident_templates "
            "WHERE scope=? AND token_count=? AND branch=? ORDER BY incident_id DESC LIMIT ?",
            (self.scope, len(self.tokens), self.branch, MAX_CANDIDATES))
        best, score = None, 0.0
        for row in rows:
            template = json.loads(row["tokens"])
            similarity = _score(template, self.tokens)
            if similarity >= MIN_SIMILARITY and similarity > score:
                best, score = (row["incident_id"], template), similarity
        if best is None:
            return None
        iid, template = best
        merged = [a if a == b else None for a, b in zip(template, self.tokens)]
        if merged != template:
            store.execute("UPDATE incident_templates SET tokens=? WHERE incident_id=?",
                          (json.dumps(merged), iid))
        return iid

    def remember(self, store, iid):
        store.execute("INSERT INTO incident_templates(incident_id, scope, token_count, branch, tokens) "
                      "VALUES (?,?,?,?,?) ON CONFLICT(incident_id) DO UPDATE SET "
                      "scope=excluded.scope, token_count=excluded.token_count, "
                      "branch=excluded.branch, tokens=excluded.tokens WHERE excluded.branch='semantic'",
                      (iid, self.scope, len(self.tokens), self.branch, json.dumps(self.tokens)))


def render(tokens):
    return " ".join("<*>" if token is None else token for token in json.loads(tokens))
