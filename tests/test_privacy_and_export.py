"""Tests for Sovereign Privacy Guard (verify_vault_privacy) and 6-Host Context Exporter."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
SCHEMA_PATH = Path(__file__).resolve().parent.parent / "schemas" / "vault-crossing.v1.schema.json"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import export_memory_context as emc  # noqa: E402
import verify_vault_privacy as vvp  # noqa: E402


def _write_note(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content.strip() + "\n", encoding="utf-8")
    return path


def _build_mixed_vault(root: Path) -> Path:
    vault = root / "vault"
    vault.mkdir(parents=True, exist_ok=True)

    _write_note(
        vault / "notes" / "alpha-shareable.md",
        """---
title: Morning Deep Work Cadence
visibility: shareable
record_type: composite
tags: [workflow, focus]
updated: 2026-12-01
---
## Observation

Completed two 90-minute focus blocks before noon with zero calendar interruptions.

## Interpretation

Protecting morning hours correlates with completing architecture design tasks.
""",
    )
    _write_note(
        vault / "notes" / "beta-observation.md",
        """---
title: Build Pipeline Timing
visibility: shareable
record_type: observation
tags: [engineering]
---
## Observation

Local test execution completed cleanly after caching dependencies.
""",
    )
    _write_note(
        vault / "notes" / "secret-journal.md",
        """---
title: Personal Reflection
visibility: private
record_type: composite
---
## Observation

PRIVATE_MARKER_SHOULD_NEVER_EXPORT felt exhausted after late flight.

## Interpretation

PRIVATE_INTERP_SHOULD_NEVER_EXPORT need earlier sleep window.
""",
    )
    _write_note(
        vault / "notes" / "unmarked-draft.md",
        """---
title: Unmarked Draft
---
UNMARKED_MARKER_SHOULD_NEVER_EXPORT random scratch thoughts.
""",
    )
    _write_note(
        vault / "private" / "raw-chat.md",
        """---
title: Raw Private Transcript
visibility: shareable
---
RAW_PRIVATE_SUBTREE_MARKER_NEVER_EXPORT even if marked shareable inside private/.
""",
    )
    return vault


def test_crossing_schema_contract_is_valid_and_complete() -> None:
    schema = vvp.load_crossing_schema(SCHEMA_PATH)
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["properties"]["schema_version"]["const"] == "vault-crossing.v1"
    assert schema["properties"]["visibility"]["enum"] == ["private", "shareable"]
    assert "observation" in schema["required"]
    assert "observation_interpretation_separated" in schema["required"]
    assert "secrets_clean" in schema["required"]
    assert "clinical_terms_clean" in schema["required"]
    assert set(schema["properties"]["target_hosts"]["items"]["enum"]) == set(emc.SUPPORTED_HOSTS)


def test_private_and_unmarked_notes_never_appear_in_any_host_export(tmp_path: Path) -> None:
    vault = _build_mixed_vault(tmp_path)
    out_dir = tmp_path / "export"

    result = emc.export_context(vault, output_dir=out_dir)

    assert set(result.hosts.keys()) == {
        "claude",
        "codex",
        "gemini",
        "opencode",
        "hermes",
        "chatgpt",
    }
    assert result.included_sources == [
        "notes/alpha-shareable.md",
        "notes/beta-observation.md",
    ]
    assert result.excluded_private_count == 1
    assert result.excluded_unmarked_count == 1

    forbidden_markers = (
        "PRIVATE_MARKER_SHOULD_NEVER_EXPORT",
        "PRIVATE_INTERP_SHOULD_NEVER_EXPORT",
        "UNMARKED_MARKER_SHOULD_NEVER_EXPORT",
        "RAW_PRIVATE_SUBTREE_MARKER_NEVER_EXPORT",
        "Personal Reflection",
        "Unmarked Draft",
        "Raw Private Transcript",
    )

    for host in emc.SUPPORTED_HOSTS:
        packet_file = out_dir / emc.HOST_RELATIVE_PATHS[host]
        assert packet_file.is_file()
        rendered = packet_file.read_text(encoding="utf-8")
        assert rendered == result.hosts[host]
        assert "Morning Deep Work Cadence" in rendered
        assert "Build Pipeline Timing" in rendered
        assert "Completed two 90-minute focus blocks" in rendered
        for marker in forbidden_markers:
            assert marker not in rendered, f"Private marker leaked into {host}: {marker}"

    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["verification_passed"] is True
    assert manifest["deterministic_local_only"] is True
    assert manifest["api_cost_usd"] == 0
    assert manifest["excluded_private_count"] == 1
    assert manifest["excluded_unmarked_count"] == 1


def test_verify_fails_closed_when_private_note_is_in_export_set(tmp_path: Path) -> None:
    vault = _build_mixed_vault(tmp_path)
    private_note = vault / "notes" / "secret-journal.md"
    unmarked_note = vault / "notes" / "unmarked-draft.md"
    private_subtree_note = vault / "private" / "raw-chat.md"

    report_priv = vvp.verify_vault(vault, export_paths=[private_note])
    assert report_priv.passed is False
    assert any(v.code == "private_note_in_export_set" for v in report_priv.violations)

    report_unmarked = vvp.verify_vault(vault, export_paths=[unmarked_note])
    assert report_unmarked.passed is False
    assert any(v.code == "unmarked_visibility_in_export_set" for v in report_unmarked.violations)

    report_subtree = vvp.verify_vault(vault, export_paths=[private_subtree_note])
    assert report_subtree.passed is False
    assert any(v.code == "private_path_in_export_set" for v in report_subtree.violations)


@pytest.mark.parametrize(
    ("secret_label", "secret_payload"),
    [
        ("openai_sk", "Token is " + "sk-proj-" + "TestSecretValue998877"),
        ("github_ghp", "Token is " + "ghp_" + "1234567890abcdefghijklmnop"),
        ("github_pat", "Token is " + "github_pat_" + "11ABCDEFG_0123456789xyz"),
        ("aws_akia", "Access key " + "AKIA" + "IOSFODNN7EXAMPLE"),
        ("google_aiza", "Google key " + "AIza" + "SyDummyKeyValue1234567890"),
        ("dotenv_assignment", "OPENAI_API_KEY=" + "super_secret_dotenv_value"),
        (
            "pem_key",
            "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nabc\n-----END OPENSSH " + "PRIVATE KEY-----",
        ),
    ],
)
def test_secret_values_fail_closed_and_block_export(
    tmp_path: Path, secret_label: str, secret_payload: str
) -> None:
    vault = tmp_path / "vault"
    _write_note(
        vault / "notes" / f"leak-{secret_label}.md",
        f"""---
title: Leak {secret_label}
visibility: shareable
record_type: observation
---
## Observation

{secret_payload}
""",
    )
    out_dir = tmp_path / "export"

    report = vvp.verify_vault(vault)
    assert report.passed is False
    assert any(v.code == "secret_detected" for v in report.violations)
    # Violation messages must redact raw tokens rather than echoing them.
    for v in report.violations:
        assert secret_payload not in v.message

    with pytest.raises(emc.PrivacyVerificationError):
        emc.export_context(vault, output_dir=out_dir)
    assert not out_dir.exists()


def test_dotenv_file_in_vault_fails_closed(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _write_note(
        vault / "notes" / "clean.md",
        """---
title: Clean Note
visibility: shareable
---
Clean observation text.
""",
    )
    (vault / ".env").write_text("SECRET_TOKEN=local-dev-secret\n", encoding="utf-8")
    out_dir = tmp_path / "export"

    report = vvp.verify_vault(vault)
    assert report.passed is False
    assert any(v.code == "secret_detected" and v.rule == "env_file" for v in report.violations)

    with pytest.raises(emc.PrivacyVerificationError):
        emc.export_context(vault, output_dir=out_dir)
    assert not out_dir.exists()


@pytest.mark.parametrize(
    "clinical_text",
    [
        "Subject was diagnosed with generalized anxiety disorder last year.",
        "Prescribed SSRI medication at 20mg dosage for clinical depression.",
        "Observation meets criteria for PTSD according to DSM-5.",
        "Started cognitive behavioral therapy under a psychiatric treatment plan.",
    ],
)
def test_clinical_diagnostic_claims_in_observations_fail_closed(
    tmp_path: Path, clinical_text: str
) -> None:
    vault = tmp_path / "vault"
    _write_note(
        vault / "notes" / "clinical-obs.md",
        f"""---
title: Observation Record
visibility: shareable
record_type: observation
---
## Observation

{clinical_text}
""",
    )
    out_dir = tmp_path / "export"

    report = vvp.verify_vault(vault)
    assert report.passed is False
    assert any(v.code == "clinical_term_in_observation" for v in report.violations)

    with pytest.raises(emc.PrivacyVerificationError):
        emc.export_context(vault, output_dir=out_dir)
    assert not out_dir.exists()


def test_observation_vs_interpretation_mixing_fails_closed(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _write_note(
        vault / "notes" / "mixed-obs.md",
        """---
title: Mixed Observation
visibility: shareable
record_type: observation
---
## Observation

Slept 5 hours.
Interpretation: Maybe stressed about launch.
""",
    )

    report = vvp.verify_vault(vault)
    assert report.passed is False
    assert any(v.code == "observation_interpretation_mixed" for v in report.violations)


def test_symlinks_are_never_followed_on_os_symlink(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _write_note(
        vault / "notes" / "clean.md",
        """---
title: Clean Shareable Note
visibility: shareable
---
Deterministic local workflow verified.
""",
    )
    outside_secret = tmp_path / "outside-secret.md"
    outside_secret.write_text(
        "---\nvisibility: shareable\n---\nOUTSIDE_SYMLINK_SECRET "
        + "sk-proj-"
        + "OutsideLeak999\n",
        encoding="utf-8",
    )
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (outside_dir / "hidden.md").write_text("OUTSIDE_DIR_LEAK", encoding="utf-8")

    try:
        (vault / "notes" / "link-file.md").symlink_to(outside_secret)
        (vault / "link-dir").symlink_to(outside_dir, target_is_directory=True)
    except OSError as err:
        if getattr(err, "winerror", None) == 1314:
            pytest.skip("Windows host lacks symlink creation privilege")
        raise

    report = vvp.verify_vault(vault)
    assert report.passed is True
    assert sorted(report.skipped_symlinks) == ["link-dir", "notes/link-file.md"]

    out_dir = tmp_path / "export"
    result = emc.export_context(vault, output_dir=out_dir)
    assert result.included_sources == ["notes/clean.md"]
    for content in result.hosts.values():
        assert "OUTSIDE_SYMLINK_SECRET" not in content
        assert "OUTSIDE_DIR_LEAK" not in content

    # Explicitly targeting a symlink in an export set must fail closed.
    bad_export = vvp.verify_vault(vault, export_paths=[vault / "notes" / "link-file.md"])
    assert bad_export.passed is False
    assert any(v.code == "symlink_refused" for v in bad_export.violations)


def test_symlink_refusal_enforced_portably(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify symlink skipping and export refusal even on hosts without OS symlink privilege."""
    vault = tmp_path / "vault"
    clean = _write_note(
        vault / "notes" / "clean.md",
        """---
title: Clean Note
visibility: shareable
---
Clean observation.
""",
    )
    pretend_link = _write_note(
        vault / "notes" / "pretend-link.md",
        """---
title: Pretend Link
visibility: shareable
---
MUST_NOT_BE_READ """
        + "sk-proj-"
        + "PretendSecret9999\n",
    )

    real_is_symlink = vvp.is_symlink_path

    def fake_is_symlink(path: Path) -> bool:
        if path.name == "pretend-link.md":
            return True
        return real_is_symlink(path)

    monkeypatch.setattr(vvp, "is_symlink_path", fake_is_symlink)

    report = vvp.verify_vault(vault)
    assert report.passed is True
    assert "notes/pretend-link.md" in report.skipped_symlinks

    result = emc.export_context(vault)
    assert result.included_sources == ["notes/clean.md"]
    for content in result.hosts.values():
        assert "MUST_NOT_BE_READ" not in content

    rejected = vvp.verify_vault(vault, export_paths=[clean, pretend_link])
    assert rejected.passed is False
    assert any(v.code == "symlink_refused" for v in rejected.violations)


def test_all_six_host_formats_are_valid_and_deterministic(tmp_path: Path) -> None:
    vault = _build_mixed_vault(tmp_path)
    out_a = tmp_path / "out_a"
    out_b = tmp_path / "out_b"

    res_a = emc.export_context(vault, output_dir=out_a)
    res_b = emc.export_context(vault, output_dir=out_b)

    assert res_a.packet_sha256 == res_b.packet_sha256
    assert '<sbo_turn0_context host="claude"' in res_a.hosts["claude"]
    assert "</sbo_turn0_context>" in res_a.hosts["claude"]
    assert "OpenAI Codex CLI Turn-0 Context (AGENTS.md)" in res_a.hosts["codex"]
    assert "Google Gemini CLI / Antigravity Turn-0 Context (GEMINI.md)" in res_a.hosts["gemini"]
    assert "OpenCode Turn-0 Context (AGENTS.md)" in res_a.hosts["opencode"]
    assert "Hermes Agent Turn-0 Context (CONTEXT.md)" in res_a.hosts["hermes"]
    assert "ChatGPT Turn-0 Context Packet" in res_a.hosts["chatgpt"]
    assert "Custom Instructions" in res_a.hosts["chatgpt"]

    for host in emc.SUPPORTED_HOSTS:
        assert "#### Observation" in res_a.hosts[host]
        assert "#### Interpretation" in res_a.hosts[host]
        assert (out_a / emc.HOST_RELATIVE_PATHS[host]).read_bytes() == (
            out_b / emc.HOST_RELATIVE_PATHS[host]
        ).read_bytes()


def test_cli_entrypoints_verify_and_export(tmp_path: Path) -> None:
    vault = _build_mixed_vault(tmp_path)
    out_dir = tmp_path / "cli-export"

    verify_proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "verify_vault_privacy.py"), str(vault), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert verify_proc.returncode == 0
    verify_payload = json.loads(verify_proc.stdout)
    assert verify_payload["passed"] is True

    export_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS_DIR / "export_memory_context.py"),
            str(vault),
            "--output-dir",
            str(out_dir),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert export_proc.returncode == 0
    export_payload = json.loads(export_proc.stdout)
    assert export_payload["verification_passed"] is True
    assert len(export_payload["packet_paths"]) == 6
