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
from dataclasses import dataclass

from .normalization import classify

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

    @classmethod
    def build(cls, project, sig):
        text = sig["title"]
        normalized, signals = classify(text)
        tokens = normalized.split()
        meaning = [m.group().lower() for m in _MEANING.finditer(normalized)]
        operations = [op.lower() for op in _OPERATION.findall(text)]
        scope = _digest([project, sig["category"], sig["agent"], sig["target"],
                         signals, meaning, _REASON.findall(normalized), operations])
        first = tokens[0] if tokens else ""
        branch = "*" if any(c.isdigit() for c in first) else _digest(first)
        return cls(scope, tokens, branch)

    @property
    def seed(self):
        # Bound index size even for long error messages or tool payloads.
        return "v2:" + _digest([self.scope, self.tokens])

    def match(self, store, project, sig):
        exact = store.query("SELECT id FROM incidents WHERE project IS ? AND signature=?",
                            (project, self.seed))
        if exact:
            return exact[0]["id"]
        # Adopt a legacy incident only if its original example also matches
        # the new key. A v1 "HTTP <n>" alone is ambiguous.
        legacy = " | ".join([sig["category"], str(sig["agent"]), str(sig["target"]),
                             legacy_title(sig["title"])])
        old = store.query("SELECT id, root_cause, category, agent, target FROM incidents "
                          "WHERE project IS ? AND signature=?", (project, legacy))
        if old and Message.build(project, dict(old[0], title=old[0]["root_cause"])) == self:
            self.remember(store, old[0]["id"])
            return old[0]["id"]
        if not 4 <= len(self.tokens) <= MAX_TOKENS:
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
                      "VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING",
                      (iid, self.scope, len(self.tokens), self.branch, json.dumps(self.tokens)))


def render(tokens):
    return " ".join("<*>" if token is None else token for token in json.loads(tokens))
