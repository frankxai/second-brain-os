#!/usr/bin/env python3
"""Read-only privacy and vault-crossing verifier for Second Brain OS.

Enforces the SBO vault-crossing contract:
- Refuses symlinks (checked with ``is_symlink()`` and ``os.lstat()``; skipped cleanly
  during tree walks, rejected if explicitly targeted for export).
- Detects raw secrets (``sk-``, ``ghp_``, ``github_pat_``, ``AKIA``, ``AIza``,
  ``.env`` files, dotenv credential assignments, private key blocks).
- Enforces observation-vs-interpretation separation and flags clinical diagnosis
  or treatment framing inside observation records ("Model, never diagnose").
- Fails closed if any ``visibility: private`` note (or note without explicit
  ``visibility: shareable``) appears in a shareable export set.

Pure Python 3 standard library. Strictly read-only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

SKIP_DIRS = frozenset({".git", ".venv", "venv", "__pycache__", "node_modules", ".pytest_cache"})
VALID_VISIBILITIES = frozenset({"private", "shareable"})
VALID_RECORD_TYPES = frozenset({"observation", "interpretation", "composite"})
OBSERVATION_HEADINGS = frozenset({"observation", "observations"})
INTERPRETATION_HEADINGS = frozenset({"interpretation", "interpretations"})
INLINE_INTERPRETATION_RE = re.compile(r"(?im)^\s*(?:interpretation|interpretations)\s*:")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sk_token", re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{4,}")),
    ("ghp_token", re.compile(r"(?<![A-Za-z0-9_])ghp_[A-Za-z0-9]{6,}")),
    ("github_pat_token", re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{6,}")),
    ("aws_access_key", re.compile(r"(?<![A-Za-z0-9_])AKIA[0-9A-Z]{8,}")),
    ("google_api_key", re.compile(r"(?<![A-Za-z0-9_])AIza[0-9A-Za-z_-]{8,}")),
    (
        "env_credential_assignment",
        re.compile(
            r"(?im)^\s*(?:export\s+)?[A-Z][A-Z0-9_]*"
            r"(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY|ACCESS_KEY|AUTH_KEY)"
            r"\s*=\s*['\"]?[^\s'\"]{4,}"
        ),
    ),
    (
        "private_key_block",
        re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----"),
    ),
)

CLINICAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "clinical_diagnosis",
        re.compile(
            r"(?i)\b(?:"
            r"diagnosed\s+with|clinical\s+diagnosis|diagnosis\s+of|differential\s+diagnosis|"
            r"diagnostic\s+criteria|meets\s+criteria\s+for|"
            r"major\s+depressive\s+disorder|depressive\s+disorder|"
            r"generalized\s+anxiety\s+disorder|anxiety\s+disorder|bipolar\s+disorder|"
            r"panic\s+disorder|obsessive-compulsive\s+disorder|"
            r"post-traumatic\s+stress\s+disorder|borderline\s+personality\s+disorder|"
            r"eating\s+disorder|substance\s+use\s+disorder|attention-deficit|"
            r"clinical\s+depression|mental\s+disorder|mental\s+illness|"
            r"psychiatric|psychopathology|dsm-?5|dsm-?iv|icd-?1[01]|"
            r"comorbidity|prognosis|etiology|pathological|"
            r"adhd|ptsd|ocd|schizophrenia|bipolar"
            r")\b"
        ),
    ),
    (
        "clinical_treatment",
        re.compile(
            r"(?i)\b(?:"
            r"prescribed|prescription|medication|dosage|antidepressant|"
            r"ssri|snri|antipsychotic|benzodiazepine|mood\s+stabilizer|"
            r"psychotherapy|cognitive\s+behavioral\s+therapy|clinical\s+treatment|"
            r"treatment\s+plan|medical\s+advice|therapeutic\s+intervention|"
            r"psychiatrist|clinician"
            r")\b"
        ),
    ),
)


@dataclass(frozen=True)
class Violation:
    """Single privacy or contract violation discovered during scanning."""

    code: str
    path: str
    message: str
    rule: str = ""


@dataclass(frozen=True)
class ParsedNote:
    """Structured frontmatter and separated sections extracted from a markdown note."""

    frontmatter: dict[str, Any]
    body: str
    observation_text: str
    interpretation_text: str
    has_observation_section: bool
    has_interpretation_section: bool
    malformed_frontmatter: bool = False


@dataclass
class VerificationReport:
    """Aggregate read-only verification result."""

    vault_root: str
    passed: bool
    scanned_files: int = 0
    skipped_symlinks: list[str] = field(default_factory=list)
    violations: list[Violation] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "vault_root": self.vault_root,
            "passed": self.passed,
            "scanned_files": self.scanned_files,
            "skipped_symlinks": list(self.skipped_symlinks),
            "violations": [asdict(v) for v in self.violations],
        }


def is_symlink_path(path: Path) -> bool:
    """Return True if ``path`` is a symbolic link or junction via lstat/is_symlink."""
    try:
        if path.is_symlink():
            return True
        st = os.lstat(path)
        return stat.S_ISLNK(st.st_mode)
    except FileNotFoundError:
        return False
    except OSError:
        return True


def has_symlink_ancestor(path: Path, root: Path) -> bool:
    """Return True if ``path`` or any ancestor inside ``root`` is a symlink."""
    if is_symlink_path(root):
        return True
    try:
        rel = path.relative_to(root)
    except ValueError:
        return True
    current = root
    for part in rel.parts:
        current = current / part
        if is_symlink_path(current):
            return True
    return False


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if val == "":
        return ""
    if val.lower() == "true":
        return True
    if val.lower() == "false":
        return False
    if val.lower() in ("null", "~"):
        return None
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_strip_quotes(item.strip()) for item in inner.split(",") if item.strip()]
    return _strip_quotes(val)


def parse_markdown_note(text: str) -> ParsedNote:
    """Parse optional YAML-style frontmatter and split observation/interpretation sections."""
    lines = text.splitlines()
    fm: dict[str, Any] = {}
    body = text
    malformed = False

    if lines and lines[0].strip() == "---":
        closing_idx: int | None = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                closing_idx = idx
                break
        if closing_idx is None:
            malformed = True
        else:
            fm_lines = lines[1:closing_idx]
            body = "\n".join(lines[closing_idx + 1 :])
            current_list_key: str | None = None
            for raw_line in fm_lines:
                stripped = raw_line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if stripped.startswith("- ") and current_list_key is not None:
                    existing = fm.get(current_list_key)
                    if not isinstance(existing, list):
                        existing = []
                        fm[current_list_key] = existing
                    existing.append(_strip_quotes(stripped[2:].strip()))
                    continue
                if ":" not in raw_line:
                    malformed = True
                    current_list_key = None
                    continue
                key, _, val_part = raw_line.partition(":")
                key_clean = key.strip()
                if not key_clean:
                    malformed = True
                    current_list_key = None
                    continue
                if val_part.strip() == "":
                    fm[key_clean] = []
                    current_list_key = key_clean
                else:
                    fm[key_clean] = _parse_scalar(val_part)
                    current_list_key = None

    obs_chunks: list[str] = []
    interp_chunks: list[str] = []
    other_chunks: list[str] = []
    active_bucket = "other"
    has_obs = False
    has_interp = False

    for line in body.splitlines():
        heading_match = HEADING_RE.match(line)
        if heading_match:
            title_norm = heading_match.group(2).strip().lower()
            if title_norm in OBSERVATION_HEADINGS:
                active_bucket = "observation"
                has_obs = True
                continue
            if title_norm in INTERPRETATION_HEADINGS:
                active_bucket = "interpretation"
                has_interp = True
                continue
            active_bucket = "other"

        if active_bucket == "observation":
            obs_chunks.append(line)
        elif active_bucket == "interpretation":
            interp_chunks.append(line)
        else:
            other_chunks.append(line)

    record_type = str(fm.get("record_type", fm.get("type", ""))).strip().lower()
    fm_obs = str(fm.get("observation", "")).strip()
    fm_interp = str(fm.get("interpretation", "")).strip()

    if obs_chunks:
        observation_text = "\n".join(obs_chunks).strip()
    elif fm_obs:
        observation_text = fm_obs
        has_obs = True
    elif record_type == "observation":
        observation_text = "\n".join(other_chunks).strip()
    else:
        observation_text = ""

    if interp_chunks:
        interpretation_text = "\n".join(interp_chunks).strip()
    elif fm_interp:
        interpretation_text = fm_interp
        has_interp = True
    elif record_type == "interpretation":
        interpretation_text = "\n".join(other_chunks).strip()
    else:
        interpretation_text = ""

    return ParsedNote(
        frontmatter=fm,
        body=body.strip(),
        observation_text=observation_text,
        interpretation_text=interpretation_text,
        has_observation_section=has_obs,
        has_interpretation_section=has_interp,
        malformed_frontmatter=malformed,
    )


def _redact_secret(match_text: str) -> str:
    head = match_text.strip()[:6]
    return f"{head}***"


def find_secret_matches(text: str, *, filename: str = "") -> list[tuple[str, str]]:
    """Return list of ``(rule_name, redacted_snippet)`` for detected secrets."""
    hits: list[tuple[str, str]] = []
    if filename == ".env" or filename.startswith(".env."):
        hits.append(("env_file", filename))
    for rule_name, pattern in SECRET_PATTERNS:
        for match in pattern.finditer(text):
            hits.append((rule_name, _redact_secret(match.group(0))))
    return hits


def find_clinical_terms(text: str) -> list[tuple[str, str]]:
    """Return list of ``(rule_name, matched_term)`` for clinical terms in text."""
    if not text.strip():
        return []
    hits: list[tuple[str, str]] = []
    for rule_name, pattern in CLINICAL_PATTERNS:
        for match in pattern.finditer(text):
            hits.append((rule_name, match.group(0).lower()))
    return hits


def _is_env_filename(path: Path) -> bool:
    return path.name == ".env" or path.name.startswith(".env.")


def _iter_vault_files(root: Path) -> tuple[list[Path], list[str]]:
    """Walk ``root`` without following symlinks. Returns ``(regular_files, skipped_symlinks)``."""
    files: list[Path] = []
    symlinks: list[str] = []
    stack: list[Path] = [root]

    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                sorted_entries = sorted(entries, key=lambda e: e.name)
        except OSError:
            continue

        for entry in sorted_entries:
            entry_path = Path(entry.path)
            rel_str = entry_path.relative_to(root).as_posix()
            if entry.is_symlink() or is_symlink_path(entry_path):
                symlinks.append(rel_str)
                continue
            if entry.is_dir(follow_symlinks=False):
                if entry.name in SKIP_DIRS:
                    continue
                stack.append(entry_path)
            elif entry.is_file(follow_symlinks=False):
                files.append(entry_path)

    files.sort(key=lambda p: p.relative_to(root).as_posix())
    symlinks.sort()
    return files, symlinks


def _scan_note_content(
    rel_path: str,
    filename: str,
    text: str,
    *,
    is_export_candidate: bool = False,
) -> tuple[ParsedNote | None, list[Violation]]:
    """Scan one file's text for secrets, clinical terms, and separation violations."""
    violations: list[Violation] = []

    for rule_name, redacted in find_secret_matches(text, filename=filename):
        violations.append(
            Violation(
                code="secret_detected",
                path=rel_path,
                rule=rule_name,
                message=f"Raw secret or .env credential detected ({rule_name}: {redacted}).",
            )
        )

    if not filename.lower().endswith(".md"):
        return None, violations

    parsed = parse_markdown_note(text)
    if parsed.malformed_frontmatter and is_export_candidate:
        violations.append(
            Violation(
                code="malformed_frontmatter",
                path=rel_path,
                rule="frontmatter_parse",
                message="Malformed YAML frontmatter in export candidate.",
            )
        )

    visibility_raw = parsed.frontmatter.get("visibility")
    visibility = str(visibility_raw).strip().lower() if visibility_raw is not None else ""
    record_type = str(
        parsed.frontmatter.get("record_type", parsed.frontmatter.get("type", ""))
    ).strip().lower()

    # Observation-vs-interpretation separation check.
    if record_type == "observation" and parsed.has_interpretation_section:
        violations.append(
            Violation(
                code="observation_interpretation_mixed",
                path=rel_path,
                rule="observation_vs_interpretation",
                message=(
                    "Note declared record_type='observation' contains an Interpretation section; "
                    "use record_type='composite' or separate notes."
                ),
            )
        )
    if parsed.observation_text and INLINE_INTERPRETATION_RE.search(parsed.observation_text):
        violations.append(
            Violation(
                code="observation_interpretation_mixed",
                path=rel_path,
                rule="observation_vs_interpretation",
                message="Observation section mixes inline Interpretation framing.",
            )
        )

    # Check observation records (and shareable notes) for clinical diagnosis/treatment terms.
    observation_targets: list[str] = []
    if parsed.observation_text:
        observation_targets.append(parsed.observation_text)
    elif record_type == "observation":
        observation_targets.append(parsed.body)
    elif visibility == "shareable" and record_type != "interpretation":
        observation_targets.append(parsed.body)

    seen_clinical: set[tuple[str, str]] = set()
    for target_text in observation_targets:
        for rule_name, matched_term in find_clinical_terms(target_text):
            key = (rule_name, matched_term)
            if key in seen_clinical:
                continue
            seen_clinical.add(key)
            violations.append(
                Violation(
                    code="clinical_term_in_observation",
                    path=rel_path,
                    rule=rule_name,
                    message=(
                        f"Clinical diagnostic/treatment framing '{matched_term}' "
                        f"not allowed in observation records."
                    ),
                )
            )

    return parsed, violations


def validate_export_candidate(
    file_path: Path,
    vault_root: Path,
    *,
    parsed: ParsedNote | None = None,
) -> list[Violation]:
    """Fail-closed validation for a path included in a shareable export set."""
    violations: list[Violation] = []

    if is_symlink_path(file_path) or has_symlink_ancestor(file_path, vault_root):
        return [
            Violation(
                code="symlink_refused",
                path=str(file_path),
                rule="no_symlinks",
                message="Refusing symlink or symlinked ancestor in export set.",
            )
        ]

    try:
        resolved_root = vault_root.resolve(strict=True)
        resolved_file = file_path.resolve(strict=True)
        rel_path = resolved_file.relative_to(resolved_root).as_posix()
    except (OSError, ValueError):
        return [
            Violation(
                code="outside_vault_root",
                path=str(file_path),
                rule="path_boundary",
                message="Export candidate resolves outside vault root or does not exist.",
            )
        ]

    if "private" in Path(rel_path).parts:
        violations.append(
            Violation(
                code="private_path_in_export_set",
                path=rel_path,
                rule="private_boundary",
                message="Files inside a private/ subtree cannot appear in a shareable export set.",
            )
        )

    if _is_env_filename(resolved_file):
        violations.append(
            Violation(
                code="secret_detected",
                path=rel_path,
                rule="env_file",
                message="Refusing .env file in export set.",
            )
        )
        return violations

    if not resolved_file.name.lower().endswith(".md"):
        violations.append(
            Violation(
                code="invalid_export_file_type",
                path=rel_path,
                rule="markdown_only",
                message="Export set may only contain markdown (.md) notes.",
            )
        )
        return violations

    if parsed is None:
        text = resolved_file.read_text(encoding="utf-8", errors="replace")
        parsed, content_violations = _scan_note_content(
            rel_path, resolved_file.name, text, is_export_candidate=True
        )
        violations.extend(content_violations)

    if parsed is not None:
        vis_raw = parsed.frontmatter.get("visibility")
        vis = str(vis_raw).strip().lower() if vis_raw is not None else ""
        if vis == "private":
            violations.append(
                Violation(
                    code="private_note_in_export_set",
                    path=rel_path,
                    rule="visibility_gate",
                    message=(
                        "Note with visibility: private cannot appear in a shareable export set."
                    ),
                )
            )
        elif vis != "shareable":
            violations.append(
                Violation(
                    code="unmarked_visibility_in_export_set",
                    path=rel_path,
                    rule="visibility_gate",
                    message=(
                        "Note lacks explicit visibility: shareable "
                        f"(got {vis_raw!r}); failing closed."
                    ),
                )
            )

    return violations


def load_crossing_schema(schema_path: Path | None = None) -> dict[str, Any]:
    """Load the formal vault-crossing JSON schema contract."""
    target = schema_path or (
        Path(__file__).resolve().parent.parent / "schemas" / "vault-crossing.v1.schema.json"
    )
    return json.loads(target.read_text(encoding="utf-8"))


def verify_vault(
    vault_root: Path,
    *,
    export_paths: Sequence[Path] | None = None,
) -> VerificationReport:
    """Scan ``vault_root`` read-only and optionally validate an explicit ``export_paths`` set."""
    if is_symlink_path(vault_root):
        return VerificationReport(
            vault_root=str(vault_root),
            passed=False,
            skipped_symlinks=[str(vault_root)],
            violations=[
                Violation(
                    code="symlink_refused",
                    path=str(vault_root),
                    rule="no_symlinks",
                    message="Vault root itself is a symbolic link; refusing.",
                )
            ],
        )
    if not vault_root.is_dir():
        return VerificationReport(
            vault_root=str(vault_root),
            passed=False,
            violations=[
                Violation(
                    code="missing_vault_root",
                    path=str(vault_root),
                    rule="vault_exists",
                    message="Vault root directory does not exist.",
                )
            ],
        )

    files, skipped_symlinks = _iter_vault_files(vault_root)
    violations: list[Violation] = []
    parsed_by_rel: dict[str, ParsedNote] = {}
    resolved_root = vault_root.resolve()

    export_rel_set: set[str] = set()
    if export_paths:
        for candidate in export_paths:
            if not is_symlink_path(candidate) and not has_symlink_ancestor(candidate, vault_root):
                try:
                    export_rel_set.add(candidate.resolve().relative_to(resolved_root).as_posix())
                except (OSError, ValueError):
                    pass

    for file_path in files:
        rel_path = file_path.relative_to(vault_root).as_posix()
        if _is_env_filename(file_path):
            violations.append(
                Violation(
                    code="secret_detected",
                    path=rel_path,
                    rule="env_file",
                    message=f"Dotenv credential file '{file_path.name}' forbidden in vault.",
                )
            )
            continue

        try:
            text = file_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            violations.append(
                Violation(
                    code="unreadable_file",
                    path=rel_path,
                    rule="read_access",
                    message=f"Unable to read file safely: {exc}",
                )
            )
            continue

        parsed, file_violations = _scan_note_content(
            rel_path,
            file_path.name,
            text,
            is_export_candidate=(rel_path in export_rel_set),
        )
        violations.extend(file_violations)
        if parsed is not None:
            parsed_by_rel[rel_path] = parsed

    if export_paths:
        for candidate in export_paths:
            cached_parsed: ParsedNote | None = None
            if not is_symlink_path(candidate) and not has_symlink_ancestor(candidate, vault_root):
                try:
                    rel = candidate.resolve().relative_to(resolved_root).as_posix()
                    cached_parsed = parsed_by_rel.get(rel)
                except (OSError, ValueError):
                    cached_parsed = None
            violations.extend(
                validate_export_candidate(candidate, vault_root, parsed=cached_parsed)
            )

    return VerificationReport(
        vault_root=str(vault_root),
        passed=len(violations) == 0,
        scanned_files=len(files),
        skipped_symlinks=skipped_symlinks,
        violations=violations,
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only SBO vault privacy and crossing contract verifier."
    )
    parser.add_argument("vault_root", type=Path, help="Path to the vault directory to scan.")
    parser.add_argument(
        "--export-file",
        action="append",
        default=[],
        type=Path,
        dest="export_files",
        help="Optional candidate file included in a shareable export set (repeatable).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="emit_json",
        help="Emit machine-readable JSON output.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if not args.vault_root.exists() and not is_symlink_path(args.vault_root):
        if args.emit_json:
            print(json.dumps({"passed": False, "error": f"Vault not found: {args.vault_root}"}))
        else:
            print(f"[error] Vault root not found: {args.vault_root}", file=sys.stderr)
        return 2

    export_paths = args.export_files if args.export_files else None
    report = verify_vault(args.vault_root, export_paths=export_paths)

    if args.emit_json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(f"SBO Vault Privacy Verify: {'PASS' if report.passed else 'FAIL'}")
        print(f"  Root: {report.vault_root}")
        print(f"  Scanned files: {report.scanned_files}")
        print(f"  Skipped symlinks: {len(report.skipped_symlinks)}")
        for sym in report.skipped_symlinks:
            print(f"    [SYMLINK SKIPPED] {sym}")
        for viol in report.violations:
            print(f"  [FAIL:{viol.code}] {viol.path}: {viol.message}")

    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
