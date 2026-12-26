"""Privacy-first export filtering primitives.

Standard library only, so the filter can run before the ingestion pipeline
copies an export, writes a stub, or calls a summarizer. Three gates are
evaluated in a fixed order:

1. denylist -> ``skip_excluded`` (always wins, even over an allowlist hit)
2. allowlist -> ``skip_not_allowlisted`` (only when an allowlist was supplied)
3. privacy guard -> ``skip_private`` (conservative, explainable classifier)
4. otherwise -> ``keep``

The module also provides credential redaction. Redaction replaces a secret
with a typed placeholder such as ``[REDACTED:api_key]`` so the surrounding
prose stays readable and the redaction is visible in review.
"""

from __future__ import annotations

import csv
import hashlib
import io
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

STATUS_KEEP = "keep"
STATUS_SKIP_EXCLUDED = "skip_excluded"
STATUS_SKIP_NOT_ALLOWLISTED = "skip_not_allowlisted"
STATUS_SKIP_PRIVATE = "skip_private"
STATUSES: tuple[str, ...] = (
    STATUS_KEEP,
    STATUS_SKIP_EXCLUDED,
    STATUS_SKIP_NOT_ALLOWLISTED,
    STATUS_SKIP_PRIVATE,
)

PRIVACY_CATEGORIES: tuple[str, ...] = (
    "credentials_accounts",
    "employer_confidential",
    "health_medical",
    "personal_finance_tax",
    "psychometric_journal",
)

#: Upper bound on the text inspected by :func:`classify_privacy`, in UTF-8 bytes.
MAX_CLASSIFY_BYTES = 24 * 1024

# --------------------------------------------------------------------------
# Identifier files
# --------------------------------------------------------------------------

_CANONICAL_PLATFORMS = {
    "anthropic": "anthropic",
    "chat-gpt": "chatgpt",
    "chatgpt": "chatgpt",
    "openai": "chatgpt",
    "claude": "claude.ai",
    "claude.ai": "claude.ai",
    "claude-ai": "claude.ai",
    "claude_ai": "claude.ai",
    "kura": "kura",
    "sbo": "sbo",
}
_PLATFORM_PREFIXES = frozenset(_CANONICAL_PLATFORMS)
_PLATFORM_ID = re.compile(
    r"^(?P<platform>[A-Za-z][A-Za-z0-9]*(?:[._-][A-Za-z0-9]+)*):(?P<rest>\S+)$"
)

_ID_HEADERS = frozenset({"id", "conversationid", "threadid"})
_LABEL_HEADERS = frozenset({"label", "decision", "verdict"})


def _canonical_platform(name: str) -> str:
    low = name.strip().casefold()
    return _CANONICAL_PLATFORMS.get(low, low)


def normalize_identifier(raw: str) -> frozenset[str]:
    """Return canonical lookup forms for one identifier.

    A bare ID yields itself (matches across platforms). A ``platform:id`` token
    with a known platform prefix yields ONLY the canonical prefixed token
    (e.g. ``claude:abc`` -> ``claude.ai:abc``), so an explicitly namespaced
    rule never bleeds onto the same bare ID on another provider.
    """
    value = raw.strip().lstrip("\ufeff").strip()
    if not value:
        return frozenset()
    match = _PLATFORM_ID.match(value)
    if match and match.group("platform").casefold() in _PLATFORM_PREFIXES:
        rest = match.group("rest").strip()
        if rest:
            return frozenset({f"{_canonical_platform(match.group('platform'))}:{rest}"})
    return frozenset({value})


def _norm_header(cell: str) -> str:
    return re.sub(r"[^a-z0-9]", "", cell.strip().casefold())


def _norm_label(cell: str) -> str:
    return re.sub(r"[\s-]+", "_", cell.strip().casefold())


def _collect_lines(lines: Iterable[str], ids: set[str]) -> None:
    for offset, raw_line in enumerate(lines):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        # Strip an inline comment only when it follows whitespace, so IDs that
        # contain ``#`` without a separator stay intact.
        line = re.split(r"\s+#", line, maxsplit=1)[0].strip()
        if not line:
            continue
        if offset == 0 and _norm_header(line) in _ID_HEADERS:
            continue
        ids.update(normalize_identifier(line))


def _collect_csv(text: str, ids: set[str], keep_labels: frozenset[str] | None) -> None:
    rows = list(csv.reader(io.StringIO(text)))
    meaningful: list[list[str]] = []
    for row in rows:
        if not row or not any(cell.strip() for cell in row):
            continue
        if row[0].lstrip().startswith("#"):
            continue
        meaningful.append(row)
    if not meaningful:
        return
    header = meaningful[0]
    norms = [_norm_header(cell) for cell in header]
    id_index = next((i for i, name in enumerate(norms) if name in _ID_HEADERS), None)
    label_index = next((i for i, name in enumerate(norms) if name in _LABEL_HEADERS), None)
    if id_index is not None or label_index is not None:
        if id_index is None:
            id_index = 0 if label_index != 0 else 1
        data_rows = meaningful[1:]
    else:
        id_index = 0
        label_index = None
        data_rows = meaningful
    for row in data_rows:
        if id_index >= len(row):
            continue
        value = row[id_index].strip()
        if not value or value.startswith("#"):
            continue
        if label_index is not None and keep_labels is not None:
            label = row[label_index].strip() if label_index < len(row) else ""
            if _norm_label(label) not in keep_labels:
                continue
        ids.update(normalize_identifier(value))


def load_id_filter(
    path: str | os.PathLike[str],
    keep_labels: Iterable[str] | None = ("keep",),
) -> tuple[frozenset[str], str, Path]:
    """Load an allowlist or denylist from a text file or a review CSV.

    Two input shapes are accepted:

    * Newline-delimited IDs. Blank lines and ``#`` comment lines are skipped;
      a trailing `` # note`` after whitespace is also ignored. A one-column
      file whose first line is ``id``, ``conversation_id`` or ``thread_id``
      is treated as a header.
    * RFC-4180 CSV (UTF-8 or UTF-8-SIG, BOM stripped). A header row naming an
      ``id`` / ``conversation_id`` / ``thread_id`` column selects the ID
      column, and an optional ``label`` / ``decision`` / ``verdict`` column
      restricts rows to ``keep_labels`` (case-insensitive; empty or other
      labels are dropped). A headerless CSV uses the first column as IDs.

    ``keep_labels=None`` disables label filtering, which is how the denylist
    loader keeps every listed ID regardless of any label column.

    Returns ``(ids, sha256, path)`` where ``sha256`` is the digest of the
    exact bytes read, for provenance receipts.
    """
    file_path = Path(path)
    raw = file_path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError(f"Filter file must be UTF-8 encoded: {file_path}") from error

    keep_set = (
        None if keep_labels is None else frozenset(_norm_label(label) for label in keep_labels)
    )
    ids: set[str] = set()
    lines = text.splitlines()
    first_index: int | None = None
    first_line = ""
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        first_index = index
        first_line = stripped
        break
    if first_index is None:
        return frozenset(ids), digest, file_path
    if "," in first_line or '"' in first_line:
        _collect_csv(text, ids, keep_set)
    else:
        _collect_lines(lines[first_index:], ids)
    return frozenset(ids), digest, file_path


# --------------------------------------------------------------------------
# Privacy classification
# --------------------------------------------------------------------------


def _bounded_sample(title: str, texts: Iterable[object]) -> str:
    """Join title and texts up to :data:`MAX_CLASSIFY_BYTES` UTF-8 bytes."""
    chunks: list[str] = []
    used = 0

    def take(chunk: object) -> bool:
        nonlocal used
        if not isinstance(chunk, str) or not chunk:
            return True
        remaining = MAX_CLASSIFY_BYTES - used
        if remaining <= 0:
            return False
        encoded = chunk.encode("utf-8", errors="ignore")
        if len(encoded) > remaining:
            chunk = encoded[:remaining].decode("utf-8", errors="ignore")
        if not chunk:
            return False
        chunks.append(chunk)
        used += len(chunk.encode("utf-8", errors="ignore"))
        return used < MAX_CLASSIFY_BYTES

    if not take(title or ""):
        return "\n".join(chunks)
    if isinstance(texts, str):
        texts = (texts,)
    for text in texts or ():
        if not take(text):
            break
    return "\n".join(chunks)


def _rx(*patterns: str) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(pattern, re.IGNORECASE) for pattern in patterns)


_CATEGORY_PATTERNS: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    (
        "health_medical",
        _rx(
            r"\b(?:diagnosed\s+with|medical\s+diagnosis|clinical\s+diagnosis)\b",
            r"\b(?:prescription|prescribed|dosage|milligrams?|mg\s+(?:daily|twice|once|per\s+day))\b",
            r"\b(?:lab\s+results?|blood\s+(?:test|work|panel|pressure|sugar)|cholesterol|a1c|hemoglobin|biopsy)\b",
            r"\b(?:mri|ct\s+scan|x-?ray|ecg|ekg|ultrasound|colonoscopy)\b",
            r"\b(?:medical\s+symptoms?|symptoms?\s+(?:of|include|started|worsened|persist)|my\s+symptoms?)\b",
            r"\b(?:my|our|the)\s+(?:doctor|physician|therapist|psychiatrist|oncologist|cardiologist|dermatologist|surgeon|gp)\b",
            r"\b(?:hospitali[sz](?:ed|ation)|surgery|post-?op|chemotherapy|radiation\s+therapy|pregnan(?:t|cy)|miscarriage|chronic\s+(?:illness|pain|condition|disease))\b",
            r"\b(?:diabetes|hypertension|asthma|migraines?|epilepsy|cancer|tumou?r|fracture|infection|pneumonia)\b",
            r"\b(?:icd-?10|icd-?9|cpt\s+code|hipaa)\b",
            r"\b(?:mental\s+health|anxiety\s+disorder|depression\s+(?:diagnosis|treatment|medication)|panic\s+attacks?|ptsd)\b",
        ),
    ),
    (
        "personal_finance_tax",
        _rx(
            r"\b(?:bank\s+account|routing\s+number|account\s+number|sort\s+code|iban|swift\s+code)\b",
            r"\b(?:tax\s+return|tax\s+filing|income\s+tax|tax\s+deduction|w-?2\b|1099\b|capital\s+gains|vat\s+return|btw\s+aangifte|belastingdienst)\b",
            r"\b(?:mortgage|refinanc(?:e|ing)|home\s+loan|credit\s+score|credit\s+report|net\s+worth|brokerage|portfolio\s+allocation|pension\s+fund|401\(?k\)?|roth\s+ira)\b",
            r"\b(?:payslip|pay\s+stub|salary\s+(?:negotiation|offer|increase)|gross\s+salary|net\s+salary|payroll\s+(?:deduction|number))\b",
            r"\b(?:credit\s+card\s+number|debit\s+card\s+number|cvv|cvc|pin\s+code)\b",
            r"\b(?:my|our)\s+(?:bank|banker|accountant|tax\s+advisor|financial\s+advisor|mortgage\s+broker)\b",
        ),
    ),
    (
        "credentials_accounts",
        _rx(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----",
            r"\bsk-(?:ant|proj|live)-[A-Za-z0-9_-]{8,}",
            r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{12,}",
            r"\bgithub_pat_[A-Za-z0-9_]{12,}",
            r"\bAIza[0-9A-Za-z_-]{16,}",
            r"\bxox[a-zA-Z]-[A-Za-z0-9.-]{8,}",
            r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}",
            r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}",
            r"\bBasic\s+(?![a-z]+\b)[A-Za-z0-9+/]{8,}={0,2}",
            r"\b(?:api[\s_-]?key|apikey|secret[\s_-]?key|client[\s_-]?secret|access[\s_-]?token|refresh[\s_-]?token|auth[\s_-]?token)\s*(?:is|[:=])\s*['\"]?[A-Za-z0-9._~+/-]{8,}",
            r"\b(?:my\s+)?password\s*(?:is|[:=])\s*['\"]?(?!stored|hashed|required|checked|validated|reset|rotated|set\b|missing|empty|wrong)\S+",
            r"\bpasswd\s*[:=]\s*\S+",
            r"\b(?:recovery\s+codes?|backup\s+codes?|2fa\s+(?:codes?|secrets?)|totp\s+secret)\b",
            r"\b(?:seed\s+phrase|mnemonic\s+(?:phrase|seed)|wallet\s+private\s+key)\b",
            r"\b(?:login\s+credentials?|my\s+(?:login\s+)?credentials?)\b",
        ),
    ),
    (
        "psychometric_journal",
        _rx(
            r"\b(?:mbti|myers-?briggs|enneagram|big\s+five\s+(?:personality|traits|test)|16personalities|attachment\s+style)\b",
            r"\b(?:iq\s+test|personality\s+test|psychometric(?:\s+assessment)?|aptitude\s+test)\b",
            r"\b(?:therapy\s+session|counselling\s+session|counseling\s+session|psychotherapy)\b",
            r"\b(?:journal\s+entr(?:y|ies)|dear\s+diary|mood\s+(?:log|tracker|diary)|gratitude\s+journal)\b",
            r"\b(?:childhood\s+trauma|emotional\s+abuse|panic\s+attack|suicidal|self-?harm|burnout\s+recovery)\b",
            r"\b(?:adhd|autis(?:m|tic)|asperger|ptsd|bipolar|depression|anxiety\s+attack)\b",
        ),
    ),
    (
        "employer_confidential",
        _rx(
            r"\bunder\s+(?:an?\s+)?nda\b|\bnon-?disclosure\s+agreement\b",
            r"\b(?:confidential\s+(?:document|memo|information|do\s+not\s+(?:share|distribute))|do\s+not\s+(?:share|distribute)\s+(?:externally|outside))\b",
            r"\b(?:attorney[- ]client\s+privileg|legal\s+privilege|work\s+product\s+doctrine)\b",
            r"\b(?:trade\s+secret|inside\s+information|material\s+non-?public|mnpi)\b",
            r"\b(?:board\s+(?:packet|minutes|deck|memo)|cap\s+table|term\s+sheet)\b",
            r"\b(?:performance\s+improvement\s+plan|termination\s+letter|severance\s+(?:package|agreement)|wrongful\s+termination)\b",
            r"\b(?:my\s+(?:employer|manager|boss|hr)\s+(?:said|told|wrote|asked)|hr\s+(?:investigation|complaint|meeting))\b",
            r"\b(?:unannounced\s+(?:layoffs?|acquisition|launch)|pre-?announcement\s+embargo|embargoed\s+(?:press\s+release|announcement))\b",
            r"\b(?:proprietary\s+and\s+confidential|company\s+confidential|internal\s+use\s+only|employer\s+confidential)\b",
        ),
    ),
)


def classify_privacy(title: object, texts: object = ()) -> frozenset[str]:
    """Return the privacy categories matched by a conversation's text.

    Only the first :data:`MAX_CLASSIFY_BYTES` UTF-8 bytes of ``title`` plus
    ``texts`` are inspected, so a multi-megabyte thread stays fast. The
    classifier is deliberately conservative: a match means "needs a human
    look", not "definitely sensitive". An empty result does not prove a
    conversation is safe; the allowlist remains the primary gate.
    """
    if isinstance(texts, str):
        text_iter: Iterable[object] = (texts,)
    elif texts is None:
        text_iter = ()
    else:
        try:
            iter(texts)  # type: ignore[call-overload]
        except TypeError:
            text_iter = ()
        else:
            text_iter = texts  # type: ignore[assignment]
    sample = _bounded_sample(title if isinstance(title, str) else "", text_iter)
    if not sample:
        return frozenset()
    hits: set[str] = set()
    for category, patterns in _CATEGORY_PATTERNS:
        if any(pattern.search(sample) for pattern in patterns):
            hits.add(category)
    return frozenset(hits)


# --------------------------------------------------------------------------
# Credential redaction
# --------------------------------------------------------------------------

_PEM_BLOCK = re.compile(
    r"-----BEGIN (?P<label>[A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?)-----"
    r"[\s\S]*?(?:-----END (?P=label)-----|$)"
)
_URL_CREDENTIALS = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://[^/\s:@]+:)(?!\[REDACTED:)([^/\s@]+)(@)")
_KV_SECRET = re.compile(
    r"(?i)\b(?P<key>api[\s_-]?key|apikey|password|passwd|pwd|secret(?:[\s_-]?key)?"
    r"|client[\s_-]?secret|access[\s_-]?token|refresh[\s_-]?token|auth[\s_-]?token|token)\b"
    r"(?P<key_quote>['\"]?)"
    r"(?P<sep>\s*[:=]\s*)"
    r"(?:"
    r'(?P<dq>")(?!\[REDACTED:|os\.environ|process\.env|getenv|\$)(?P<dqval>[^"]{4,})"'
    r"|"
    r"(?P<sq>')(?!\[REDACTED:|os\.environ|process\.env|getenv|\$)(?P<sqval>[^']{4,})'"
    r"|"
    r"(?!\[REDACTED:|os\.environ|process\.env|getenv|\$)(?P<value>[^\s'\",;]{4,})"
    r")"
)
_AUTH_PROSE_SKIP = (
    r"(?:token|auth|authentication|credentials?|header|value|scheme|flow|mode|prefix|string)\b"
)
_AUTH_HEADER_SECRET = re.compile(
    r"(?i)(\bauthorization['\"]?\s*[:=]\s*['\"]?(?:bearer|basic)\s+)"
    r"(?!\[REDACTED:)([A-Za-z0-9._~+/=-]{7,}[A-Za-z0-9_~+/=-]=*)"
)
_BEARER = re.compile(
    rf"(?i)\b(Bearer)(\s+)(?!\[REDACTED:)(?!{_AUTH_PROSE_SKIP})"
    r"(?:(?=[A-Za-z0-9._~+/=-]*[0-9_~+/=-])[A-Za-z0-9._~+/=-]{7,}[A-Za-z0-9_~+/=-]=*"
    r"|(?=[A-Za-z0-9._~+/=-]*[A-Za-z0-9]\.[A-Za-z0-9])[A-Za-z0-9._~+/=-]{7,}[A-Za-z0-9_~+/=-]=*"
    r"|(?-i:[A-Z][a-z]+[A-Z]|[a-z]+[A-Z])[A-Za-z0-9._~+/=-]{5,}[A-Za-z0-9_~+/=-]=*)"
)
_BASIC = re.compile(
    rf"(?i)\b(Basic)(\s+)(?!\[REDACTED:)(?!{_AUTH_PROSE_SKIP})"
    r"(?:(?=[A-Za-z0-9+/]*[0-9+/=])[A-Za-z0-9+/]{8,}={0,2}"
    r"|(?-i:[A-Z][a-z]+[A-Z]|[a-z]+[A-Z])[A-Za-z0-9+/]{6,}={0,2})"
)
_TOKEN_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-(?:ant|proj|live)-[A-Za-z0-9_-]{8,}"), "[REDACTED:api_key]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{12,}"), "[REDACTED:github_token]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}"), "[REDACTED:github_token]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{16,}"), "[REDACTED:api_key]"),
    (re.compile(r"\bxox[a-zA-Z]-[A-Za-z0-9.-]{8,}"), "[REDACTED:slack_token]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED:api_key]"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
        "[REDACTED:jwt]",
    ),
)


def _kv_replacement(match: re.Match[str]) -> str:
    quote = match.group("dq") or match.group("sq") or ""
    return (
        match.group("key")
        + match.group("key_quote")
        + match.group("sep")
        + quote
        + "[REDACTED:secret]"
        + quote
    )


def redact_credentials_with_count(text: str) -> tuple[str, int]:
    """Replace credentials in ``text`` and return ``(redacted, count)``.

    ``count`` is the number of credential occurrences replaced, not the
    number of characters changed. The function is idempotent: running it on
    its own output returns the same string and a count of ``0``.
    """
    if not isinstance(text, str) or not text:
        return text, 0
    total = 0

    for pattern in (_PEM_BLOCK,):
        text, count = pattern.subn("[REDACTED:private_key]", text)
        total += count
    text, count = _URL_CREDENTIALS.subn(r"\1[REDACTED:password]\3", text)
    total += count
    text, count = _KV_SECRET.subn(_kv_replacement, text)
    total += count
    text, count = _AUTH_HEADER_SECRET.subn(r"\1[REDACTED:token]", text)
    total += count
    text, count = _BEARER.subn(r"\1\2[REDACTED:token]", text)
    total += count
    text, count = _BASIC.subn(r"\1\2[REDACTED:token]", text)
    total += count
    for pattern, placeholder in _TOKEN_RULES:
        text, count = pattern.subn(placeholder, text)
        total += count
    return text, total


def redact_credentials(text: str) -> str:
    """Return ``text`` with private keys, tokens, JWTs and secret assignments replaced."""
    return redact_credentials_with_count(text)[0]


# --------------------------------------------------------------------------
# Filter
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class FilterVerdict:
    """Outcome of one privacy-filter decision."""

    allowed: bool
    status: str
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class FilterSource:
    """Provenance for one filter file that was loaded from disk."""

    role: str
    path: Path
    sha256: str
    count: int


def _coerce_ids(
    value: object,
    *,
    role: str,
    keep_labels: Iterable[str] | None,
    sources: list[FilterSource],
) -> frozenset[str] | None:
    if value is None:
        return None
    if isinstance(value, (str, os.PathLike)):
        path = Path(value)
        ids, digest, loaded_from = load_id_filter(path, keep_labels=keep_labels)
        sources.append(FilterSource(role=role, path=loaded_from, sha256=digest, count=len(ids)))
        return ids
    if isinstance(value, (bytes, bytearray)):
        raise TypeError("ID filters must be a path or an iterable of ID strings")
    result: set[str] = set()
    for item in value:  # type: ignore[union-attr]
        if not isinstance(item, str):
            raise TypeError("ID filter entries must be strings")
        result.update(normalize_identifier(item))
    return frozenset(result)


def _identifier_candidates(identifier: object, *, platform: str = "chatgpt") -> set[str]:
    if isinstance(identifier, str):
        raw_values: list[object] = [identifier]
    else:
        try:
            raw_values = list(identifier or ())  # type: ignore[arg-type]
        except TypeError:
            raw_values = [identifier]
    candidates: set[str] = set()
    for value in raw_values:
        if isinstance(value, str):
            candidates.update(normalize_identifier(value))
    if platform:
        prefix = _canonical_platform(platform)
        candidates.update(f"{prefix}:{value}" for value in list(candidates) if ":" not in value)
    return candidates


@dataclass(frozen=True)
class ExportPrivacyFilter:
    """Three-stage privacy filter for conversation exports.

    ``allow_ids=None`` means no allowlist was supplied (every ID passes gate
    2). An empty allowlist means nothing passes. ``exclude_ids`` is always
    checked first, so an ID present in both lists is skipped as excluded.
    """

    allow_ids: frozenset[str] | None = None
    exclude_ids: frozenset[str] = frozenset()
    private_guard: bool = False
    require_filter: bool = False
    sources: tuple[FilterSource, ...] = ()
    configured: bool = False

    def __post_init__(self) -> None:
        if self.allow_ids is not None and not isinstance(self.allow_ids, frozenset):
            object.__setattr__(self, "allow_ids", frozenset(self.allow_ids))
        if self.exclude_ids is None:
            object.__setattr__(self, "exclude_ids", frozenset())
        elif not isinstance(self.exclude_ids, frozenset):
            object.__setattr__(self, "exclude_ids", frozenset(self.exclude_ids))
        if self.require_filter and self.allow_ids is None and not self.exclude_ids:
            raise ValueError(
                "require_filter=True but no privacy filter was supplied; "
                "pass an allowlist or a non-empty denylist"
            )
        if not self.configured and (
            self.allow_ids is not None
            or bool(self.exclude_ids)
            or self.private_guard
            or self.require_filter
        ):
            object.__setattr__(self, "configured", True)

    @property
    def active(self) -> bool:
        """True when at least one gate can skip or redact a conversation."""
        return self.allow_ids is not None or bool(self.exclude_ids) or self.private_guard

    @classmethod
    def from_options(
        cls,
        allow_ids: object = None,
        exclude_ids: object = None,
        private_guard: bool = False,
        require_filter: bool = False,
        *,
        keep_labels: Iterable[str] = ("keep",),
    ) -> ExportPrivacyFilter:
        """Build a filter from CLI-style options.

        ``allow_ids`` and ``exclude_ids`` each accept ``None``, a path to an
        ID file or review CSV (``str`` or ``Path``), or an iterable of ID
        strings. Allowlist files honour ``keep_labels`` when they contain a
        label/decision/verdict column; denylist files keep every listed ID.
        With ``require_filter=True`` an absent allowlist and an empty or
        absent denylist raise :class:`ValueError` (fail closed).
        """
        sources: list[FilterSource] = []
        allow_set = _coerce_ids(allow_ids, role="allow", keep_labels=keep_labels, sources=sources)
        exclude_set = _coerce_ids(exclude_ids, role="exclude", keep_labels=None, sources=sources)
        configured = (
            allow_ids is not None
            or exclude_ids is not None
            or bool(private_guard)
            or bool(require_filter)
        )
        return cls(
            allow_ids=allow_set,
            exclude_ids=exclude_set if exclude_set is not None else frozenset(),
            private_guard=bool(private_guard),
            require_filter=bool(require_filter),
            sources=tuple(sources),
            configured=configured,
        )

    def check(
        self,
        identifier: object,
        *,
        title: str = "",
        texts: object = (),
        platform: str = "chatgpt",
    ) -> FilterVerdict:
        """Evaluate the gates for one conversation and explain the decision."""
        candidates = _identifier_candidates(identifier, platform=platform)
        if any(candidate in self.exclude_ids for candidate in candidates):
            return FilterVerdict(False, STATUS_SKIP_EXCLUDED, ("denylist",))
        if self.allow_ids is not None and not any(
            candidate in self.allow_ids for candidate in candidates
        ):
            return FilterVerdict(False, STATUS_SKIP_NOT_ALLOWLISTED, ("not-allowlisted",))
        if self.private_guard:
            categories = classify_privacy(title or "", texts)
            if categories:
                return FilterVerdict(False, STATUS_SKIP_PRIVATE, tuple(sorted(categories)))
        return FilterVerdict(True, STATUS_KEEP, ())
