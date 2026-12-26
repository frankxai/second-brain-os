"""Tests for privacy-first filtering and children-less ChatGPT export support.

Every identifier, token and conversation below is synthetic. Token material is
assembled at runtime so no credential-shaped literal appears in this file.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from sbo_ingestion.export_filter import (
    MAX_CLASSIFY_BYTES,
    STATUS_KEEP,
    STATUS_SKIP_EXCLUDED,
    STATUS_SKIP_NOT_ALLOWLISTED,
    STATUS_SKIP_PRIVATE,
    ExportPrivacyFilter,
    FilterVerdict,
    classify_privacy,
    load_id_filter,
    normalize_identifier,
    redact_credentials,
    redact_credentials_with_count,
)
from sbo_ingestion.handlers.chatgpt_privacy import (
    build_children_index,
    extract_asset_pointers,
    filter_chatgpt_conversations,
    iter_childrenless_active_branch,
    iter_filtered_chatgpt_conversations,
    sniff_media_magic,
)

# --------------------------------------------------------------------------
# Synthetic fixtures (built at runtime; not real credentials)
# --------------------------------------------------------------------------

FAKE_SK_ANT = "sk-" + "ant-" + "SyntheticTestValue123456"
FAKE_SK_PROJ = "sk-" + "proj-" + "SyntheticTestValue123456"
FAKE_SK_LIVE = "sk-" + "live-" + "SyntheticTestValue123456"
FAKE_GHP = "ghp" + "_" + "SyntheticTestValue1234567890"
FAKE_GH_PAT = "github" + "_pat_" + "SyntheticTestValue1234567890"
FAKE_AIZA = "AI" + "za" + "Sy" + "SyntheticTestValue1234567890"
FAKE_XOX = "xox" + "b-" + "SyntheticTestValue123456"
FAKE_JWT = "ey" + "JhbGciOiJIUzI1NiJ9." + "ey" + "JzdWIiOiJ0ZXN0In0." + "SflKxwRJSM" + "eKKF2QT4"
FAKE_BEARER = "AbCdEf1234567890"
FAKE_BASIC = "dXNlcjpwYXNz"
FAKE_PEM_LABEL = "RSA " + "PRIVATE KEY"


def _pem(terminated: bool = True) -> str:
    begin = "-----BEGIN " + FAKE_PEM_LABEL + "-----"
    body = "\nMIIBOgIBAAJBAKj34GkxFhD90vcNsyntheticline\n"
    if not terminated:
        return begin + body
    return begin + body + "-----END " + FAKE_PEM_LABEL + "-----"


def _raw_conversation(conversation_id: str, title: str, text: str) -> dict[str, Any]:
    return {
        "id": conversation_id,
        "title": title,
        "create_time": 1700000000,
        "update_time": 1700000001,
        "current_node": "node-1",
        "mapping": {
            "node-0": {"id": "node-0", "parent": None, "children": ["node-1"], "message": None},
            "node-1": {
                "id": "node-1",
                "parent": "node-0",
                "children": [],
                "message": {
                    "id": "msg-1",
                    "author": {"role": "user"},
                    "create_time": 1700000000,
                    "content": {"content_type": "text", "parts": [text]},
                },
            },
        },
    }


def _node(
    parent: str | None, created: float | None = None, text: str = "synthetic"
) -> dict[str, Any]:
    node: dict[str, Any] = {"parent": parent}
    if created is not None:
        node["message"] = {
            "id": f"msg-{parent or 'root'}-{created}",
            "author": {"role": "user"},
            "create_time": created,
            "content": {"content_type": "text", "parts": [text]},
        }
    return node


def _branch_mapping(*, empty_children: bool = False, declared: bool = False) -> dict[str, Any]:
    mapping: dict[str, Any] = {
        "r": _node(None, 100.0, "root"),
        "a": _node("r", 110.0, "branch a"),
        "b": _node("r", 120.0, "branch b"),
        "a1": _node("a", 111.0, "a child"),
        "b1": _node("b", 121.0, "b child"),
    }
    if empty_children:
        for node in mapping.values():
            node["children"] = []
    if declared:
        mapping["r"]["children"] = ["a"]
        mapping["a"]["children"] = ["a1"]
    return mapping


@dataclasses.dataclass(frozen=True)
class FakeMessage:
    uuid: str
    sender: str
    text: str
    created_at: str = ""


@dataclasses.dataclass(frozen=True)
class FakeConversation:
    uuid: str
    title: str
    messages: tuple[FakeMessage, ...]
    platform: str = "chatgpt"
    source_graph: object | None = None


@dataclasses.dataclass
class FakeGraph:
    conversation_id: str
    mapping: dict[str, Any] = dataclasses.field(default_factory=dict)
    current_node: str | None = None
    stable_id: str = ""


# --------------------------------------------------------------------------
# ID filter files
# --------------------------------------------------------------------------


def test_load_id_filter_csv_with_bom_and_label_column(tmp_path: Path) -> None:
    raw = (
        "\ufeffconversation_id,label,notes\r\n"
        "id-1,keep,first\r\n"
        "id-2,drop,second\r\n"
        'id-3,KEEP,"third, quoted"\r\n'
        "id-4,,empty label\r\n"
    ).encode("utf-8")
    path = tmp_path / "review.csv"
    path.write_bytes(raw)

    ids, digest, returned = load_id_filter(path)

    assert ids == frozenset({"id-1", "id-3"})
    assert digest == hashlib.sha256(raw).hexdigest()
    assert returned == path


def test_load_id_filter_accepts_decision_and_verdict_headers(tmp_path: Path) -> None:
    verdict_csv = tmp_path / "verdict.csv"
    verdict_csv.write_text("thread_id,verdict\nt-1,keep\nt-2,reject\n", encoding="utf-8")
    assert load_id_filter(verdict_csv)[0] == frozenset({"t-1"})

    decision_csv = tmp_path / "decision.csv"
    decision_csv.write_text("decision,id\nkeep,a-1\ndrop,a-2\nkeep,a-3\n", encoding="utf-8")
    assert load_id_filter(decision_csv)[0] == frozenset({"a-1", "a-3"})


def test_load_id_filter_custom_and_disabled_keep_labels(tmp_path: Path) -> None:
    path = tmp_path / "review.csv"
    path.write_text("id,decision\nx-1,approve\nx-2,keep\nx-3,drop\n", encoding="utf-8")

    assert load_id_filter(path, keep_labels=("keep", "approve"))[0] == frozenset({"x-1", "x-2"})
    assert load_id_filter(path, keep_labels=None)[0] == frozenset({"x-1", "x-2", "x-3"})


def test_load_id_filter_bare_ids_comments_and_platform_prefixes(tmp_path: Path) -> None:
    raw = (
        "\ufeff# synthetic allowlist\n\nchatgpt:conv-a\nconv-b  # trailing note\nconv-c\n"
    ).encode("utf-8")
    path = tmp_path / "allow.txt"
    path.write_bytes(raw)

    ids, digest, _ = load_id_filter(path)

    assert ids == frozenset({"chatgpt:conv-a", "conv-b", "conv-c"})
    assert digest == hashlib.sha256(raw).hexdigest()


def test_load_id_filter_csv_prefix_and_headerless(tmp_path: Path) -> None:
    csv_path = tmp_path / "prefixed.csv"
    csv_path.write_text(
        "id,label\nchatgpt:11111111-1111-4111-8111-111111111111,keep\n", encoding="utf-8"
    )
    ids = load_id_filter(csv_path)[0]
    assert "11111111-1111-4111-8111-111111111111" not in ids
    assert "chatgpt:11111111-1111-4111-8111-111111111111" in ids

    headerless = tmp_path / "headerless.csv"
    headerless.write_text("h-1,extra\nh-2,more\n", encoding="utf-8")
    assert load_id_filter(headerless)[0] == frozenset({"h-1", "h-2"})

    one_column = tmp_path / "one_column.csv"
    one_column.write_text("id\nabc\ndef\n", encoding="utf-8")
    assert load_id_filter(one_column)[0] == frozenset({"abc", "def"})


def test_load_id_filter_empty_and_comment_only(tmp_path: Path) -> None:
    empty = tmp_path / "empty.txt"
    empty.write_bytes(b"")
    assert load_id_filter(empty)[0] == frozenset()

    comments = tmp_path / "comments.txt"
    comments.write_text("# nothing here\n\n# still nothing\n", encoding="utf-8")
    assert load_id_filter(comments)[0] == frozenset()


def test_normalize_identifier_handles_prefixes() -> None:
    assert normalize_identifier("chatgpt:abc") == frozenset({"chatgpt:abc"})
    assert normalize_identifier("abc") == frozenset({"abc"})
    assert normalize_identifier("urn:uuid:1234") == frozenset({"urn:uuid:1234"})
    assert normalize_identifier("   ") == frozenset()


# --------------------------------------------------------------------------
# Filter gates and fail-closed behaviour
# --------------------------------------------------------------------------


def test_require_filter_fails_closed_without_an_effective_filter() -> None:
    with pytest.raises(ValueError):
        ExportPrivacyFilter.from_options(require_filter=True)
    with pytest.raises(ValueError):
        ExportPrivacyFilter.from_options(exclude_ids=frozenset(), require_filter=True)
    with pytest.raises(ValueError):
        ExportPrivacyFilter.from_options(allow_ids=None, exclude_ids=[], require_filter=True)


def test_require_filter_accepts_denylist_or_explicit_empty_allowlist() -> None:
    deny = ExportPrivacyFilter.from_options(exclude_ids={"deadbeef"}, require_filter=True)
    assert deny.check("deadbeef") == FilterVerdict(False, STATUS_SKIP_EXCLUDED, ("denylist",))

    empty_allow = ExportPrivacyFilter.from_options(allow_ids=frozenset(), require_filter=True)
    verdict = empty_allow.check("anything")
    assert verdict == FilterVerdict(False, STATUS_SKIP_NOT_ALLOWLISTED, ("not-allowlisted",))


def test_denylist_overrides_allowlist_and_gate_order() -> None:
    flt = ExportPrivacyFilter.from_options(
        allow_ids={"shared", "a", "priv"},
        exclude_ids={"shared", "b"},
        private_guard=True,
    )

    assert flt.active
    assert flt.check("shared") == FilterVerdict(False, STATUS_SKIP_EXCLUDED, ("denylist",))
    assert flt.check("b").status == STATUS_SKIP_EXCLUDED
    assert flt.check("unlisted").status == STATUS_SKIP_NOT_ALLOWLISTED
    assert flt.check("a") == FilterVerdict(True, STATUS_KEEP, ())

    private_verdict = flt.check("priv", title="Tax return question", texts=["benign text"])
    assert private_verdict.allowed is False
    assert private_verdict.status == STATUS_SKIP_PRIVATE
    assert private_verdict.reasons == ("personal_finance_tax",)

    # Allowlist alone does not hide private content from the guard.
    assert flt.check("priv", texts=["my doctor changed my prescription dosage"]).status == (
        STATUS_SKIP_PRIVATE
    )


def test_check_accepts_identifier_tuple_and_platform_prefix() -> None:
    flt = ExportPrivacyFilter.from_options(allow_ids={"raw-42"})
    verdict = flt.check(("stable-xyz", "raw-42"))
    assert verdict.allowed is True

    prefixed = ExportPrivacyFilter.from_options(allow_ids={"chatgpt:conv-7"})
    assert prefixed.check("conv-7").allowed is True
    assert prefixed.check("chatgpt:conv-7").allowed is True


def test_from_options_loads_files_and_records_provenance(tmp_path: Path) -> None:
    allow_path = tmp_path / "allow.csv"
    allow_path.write_text("id,label\na-1,keep\na-2,drop\n", encoding="utf-8")
    exclude_path = tmp_path / "exclude.csv"
    exclude_path.write_text("id,label\nex-1,drop\nex-2,keep\n", encoding="utf-8")

    flt = ExportPrivacyFilter.from_options(allow_ids=allow_path, exclude_ids=exclude_path)

    assert flt.allow_ids == frozenset({"a-1"})
    # Labels never narrow a denylist: every listed ID is denied.
    assert flt.exclude_ids == frozenset({"ex-1", "ex-2"})
    assert [(s.role, s.path, s.count) for s in flt.sources] == [
        ("allow", allow_path, 1),
        ("exclude", exclude_path, 2),
    ]
    assert flt.sources[0].sha256 == hashlib.sha256(allow_path.read_bytes()).hexdigest()

    empty = ExportPrivacyFilter.from_options()
    assert empty.active is False


# --------------------------------------------------------------------------
# Privacy classification
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "category"),
    [
        (
            "My doctor changed my prescription dosage after the blood test results.",
            "health_medical",
        ),
        (
            "I need to file my tax return and my mortgage broker wants my IBAN.",
            "personal_finance_tax",
        ),
        ("Rotate the key; here is the token " + FAKE_SK_ANT, "credentials_accounts"),
        ("Journal entry: my therapy session covered my MBTI type.", "psychometric_journal"),
        ("This memo is under NDA and the board packet is confidential.", "employer_confidential"),
    ],
)
def test_classify_privacy_true_positives(text: str, category: str) -> None:
    assert category in classify_privacy("", [text])


@pytest.mark.parametrize(
    "text",
    [
        "Refactor the asyncio parser and add pytest coverage for the timeout path.",
        "Implement a health check endpoint in FastAPI with a database connection pool.",
        "Create a password reset flow with email verification and token expiry in Next.js.",
        "Optimize this SQL query with a compound index and explain the query plan.",
        "The journal editor supports markdown tables and footnotes.",
        "Update the README and changelog for the 2.1.0 release.",
    ],
)
def test_classify_privacy_does_not_overblock_engineering_text(text: str) -> None:
    assert classify_privacy("", [text]) == frozenset()


def test_classify_privacy_samples_bounded_prefix_only() -> None:
    filler = "alpha beta gamma delta " * 1500
    assert len(filler.encode("utf-8")) > MAX_CLASSIFY_BYTES

    # Sensitive content after the 24 KB sample window is not inspected.
    assert classify_privacy("", [filler, "my doctor changed my prescription dosage"]) == frozenset()

    # The same generator yields within the budget and is flagged.
    assert "health_medical" in classify_privacy(
        "", iter(["my doctor changed my prescription dosage", filler])
    )

    # Title text always counts toward the bounded sample.
    assert "personal_finance_tax" in classify_privacy("Tax return question", [filler])


def test_classify_privacy_can_report_multiple_categories() -> None:
    hits = classify_privacy(
        "Tax and health",
        ["My bank account and tax return details.", "My doctor changed my prescription."],
    )
    assert {"personal_finance_tax", "health_medical"} <= hits


# --------------------------------------------------------------------------
# Credential redaction
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("key " + FAKE_SK_ANT + " end", "key [REDACTED:api_key] end"),
        ("key " + FAKE_SK_PROJ + " end", "key [REDACTED:api_key] end"),
        ("key " + FAKE_SK_LIVE + " end", "key [REDACTED:api_key] end"),
        ("key " + FAKE_GHP + " end", "key [REDACTED:github_token] end"),
        ("key " + FAKE_GH_PAT + " end", "key [REDACTED:github_token] end"),
        ("key " + FAKE_AIZA + " end", "key [REDACTED:api_key] end"),
        ("key " + FAKE_XOX + " end", "key [REDACTED:slack_token] end"),
        ("token " + FAKE_JWT + " end", "token [REDACTED:jwt] end"),
        (
            "Authorization: Bearer " + FAKE_BEARER,
            "Authorization: Bearer [REDACTED:token]",
        ),
        ("Authorization: Basic " + FAKE_BASIC, "Authorization: Basic [REDACTED:token]"),
        (
            "postgres://appuser:syntheticpass@db.example.test:5432/app",
            "postgres://appuser:[REDACTED:password]@db.example.test:5432/app",
        ),
        ("api_key=synthetic_value_123", "api_key=[REDACTED:secret]"),
        ('password: "correct-horse-battery"', 'password: "[REDACTED:secret]"'),
        ("secret=TopSecretValue99", "secret=[REDACTED:secret]"),
        ('{"api_key": "synthetic_value_123"}', '{"api_key": "[REDACTED:secret]"}'),
    ],
)
def test_redact_credentials_patterns_and_idempotency(text: str, expected: str) -> None:
    redacted, count = redact_credentials_with_count(text)
    assert redacted == expected
    assert count == 1
    assert redact_credentials(redacted) == redacted
    assert redact_credentials_with_count(redacted) == (redacted, 0)


def test_redact_credentials_private_key_blocks() -> None:
    terminated = "before\n" + _pem() + "\nafter"
    assert redact_credentials(terminated) == "before\n[REDACTED:private_key]\nafter"

    unterminated = "prefix " + _pem(terminated=False)
    assert redact_credentials(unterminated) == "prefix [REDACTED:private_key]\n"


def test_redact_credentials_leaves_ordinary_engineering_text_alone() -> None:
    benign = (
        "The password reset flow uses token expiry of 15 minutes. "
        "A basic understanding of HTTP headers helps. "
        'api_key = os.environ["SERVICE_API_KEY"]'
    )
    redacted, count = redact_credentials_with_count(benign)
    assert redacted == benign
    assert count == 0


# --------------------------------------------------------------------------
# Children-less branch derivation
# --------------------------------------------------------------------------


def test_children_less_branch_is_derived_and_sorted() -> None:
    conversation = {"mapping": _branch_mapping(), "current_node": None}

    index = build_children_index(conversation)
    assert index["r"] == ("a", "b")
    assert index["a"] == ("a1",)
    assert index["b"] == ("b1",)
    assert index["b1"] == ()

    branch = list(iter_childrenless_active_branch(conversation))
    assert branch == ["r", "b", "b1"]


def test_empty_children_lists_fall_back_to_parent_pointers() -> None:
    conversation = {"mapping": _branch_mapping(empty_children=True)}
    assert build_children_index(conversation)["r"] == ("a", "b")
    assert list(iter_childrenless_active_branch(conversation)) == ["r", "b", "b1"]


def test_declared_children_win_and_current_node_walk() -> None:
    mapping = _branch_mapping(declared=True)
    assert list(iter_childrenless_active_branch({"mapping": mapping})) == ["r", "a", "a1"]

    mapping = _branch_mapping(declared=True)
    mapping["b1"]["children"] = []
    conversation = {"mapping": mapping, "current_node": "b1"}
    assert list(iter_childrenless_active_branch(conversation)) == ["r", "b", "b1"]


def test_missing_or_invalid_current_node_falls_back_to_descent() -> None:
    mapping = _branch_mapping()
    assert list(iter_childrenless_active_branch({"mapping": mapping})) == ["r", "b", "b1"]
    assert list(iter_childrenless_active_branch({"mapping": mapping, "current_node": "ghost"})) == [
        "r",
        "b",
        "b1",
    ]


def test_children_order_breaks_ties_by_node_key() -> None:
    mapping = {
        "r": _node(None),
        "zeta": _node("r"),
        "alpha": _node("r"),
    }
    conversation = {"mapping": mapping, "current_node": None}
    assert build_children_index(conversation)["r"] == ("alpha", "zeta")
    assert list(iter_childrenless_active_branch(conversation)) == ["r", "zeta"]


def test_cycles_terminate_without_duplicates() -> None:
    cyclic_parents = {"x": _node("y"), "y": _node("x")}

    with_current = {"mapping": cyclic_parents, "current_node": "x"}
    branch = list(iter_childrenless_active_branch(with_current))
    assert branch == ["y", "x"]
    assert len(branch) == len(set(branch))

    without_current = {"mapping": cyclic_parents, "current_node": None}
    fallback = list(iter_childrenless_active_branch(without_current))
    assert set(fallback) == {"x", "y"}
    assert len(fallback) == len(set(fallback))

    declared_cycle = {
        "mapping": {
            "r": {**_node(None), "children": ["a"]},
            "a": {**_node("r"), "children": ["r", "b"]},
            "b": {**_node("a"), "children": []},
        },
        "current_node": None,
    }
    declared_branch = list(iter_childrenless_active_branch(declared_cycle))
    assert declared_branch == ["r", "a", "b"]


def test_iter_childrenless_active_branch_accepts_graph_and_conversation_objects() -> None:
    mapping = _branch_mapping()
    graph = FakeGraph(conversation_id="conv-1", mapping=mapping, current_node="a")
    assert list(iter_childrenless_active_branch(graph)) == ["r", "a"]

    conversation = FakeConversation(uuid="stable-1", title="t", messages=(), source_graph=graph)
    assert list(iter_childrenless_active_branch(conversation)) == ["r", "a"]


def test_iter_childrenless_active_branch_validates_mapping_and_handles_empty() -> None:
    with pytest.raises(ValueError):
        list(iter_childrenless_active_branch({"mapping": [], "current_node": None}))
    with pytest.raises(ValueError):
        list(iter_childrenless_active_branch({"mapping": {"bad": "not-a-node"}}))
    assert list(iter_childrenless_active_branch({"mapping": {}, "current_node": None})) == []


# --------------------------------------------------------------------------
# Asset pointers and media sniffing
# --------------------------------------------------------------------------


def test_extract_asset_pointers_from_image_content() -> None:
    content = {
        "content_type": "image_asset_pointer",
        "asset_pointer": "sediment://file-SyntheticAsset001",
        "width": 1024,
        "height": 1536,
        "metadata": {
            "dalle": {
                "prompt": "a synthetic lighthouse at dawn",
                "seed": 7,
                "gen_id": "gen-synthetic-1",
            }
        },
    }
    entries = extract_asset_pointers(content)
    assert entries == [
        {
            "asset_id": "file-SyntheticAsset001",
            "asset_pointer": "sediment://file-SyntheticAsset001",
            "content_type": "image_asset_pointer",
            "width": 1024,
            "height": 1536,
            "prompt": "a synthetic lighthouse at dawn",
        }
    ]


def test_extract_asset_pointers_nested_multimodal_and_standalone_dalle() -> None:
    message = {
        "author": {"role": "assistant"},
        "content": {
            "content_type": "multimodal_text",
            "parts": [
                {
                    "content_type": "image_asset_pointer",
                    "asset_pointer": "file-service://file_SyntheticAsset002",
                    "width": True,
                    "height": "1024",
                },
                "synthetic caption text",
            ],
        },
        "metadata": {"dalle": {"prompt": "synthetic prompt only", "gen_id": "gen-2"}},
    }
    entries = extract_asset_pointers(message)
    assert len(entries) == 2
    assert entries[0]["asset_id"] == "file_SyntheticAsset002"
    assert entries[0]["asset_pointer"] == "file-service://file_SyntheticAsset002"
    assert entries[0]["width"] is None
    assert entries[0]["height"] is None
    assert entries[1]["asset_id"] is None
    assert entries[1]["asset_pointer"] is None
    assert entries[1]["prompt"] == "synthetic prompt only"
    assert entries[1]["content_type"] == "dalle"


def test_extract_asset_pointers_dedupes_and_accepts_json_string() -> None:
    payload = {
        "content_type": "image_asset_pointer",
        "asset_pointer": "sediment://file-Dup001",
    }
    again = {
        "content_type": "image_asset_pointer",
        "asset_pointer": "sediment://file-Dup001",
        "width": 512,
        "height": 512,
    }
    entries = extract_asset_pointers(json.dumps([payload, again]))
    assert len(entries) == 1
    assert entries[0]["width"] == 512
    assert entries[0]["height"] == 512

    raw_text = "See sediment://file-TextOnly001 and file_TextOnly002 for crops."
    text_entries = extract_asset_pointers(raw_text)
    assert [entry["asset_id"] for entry in text_entries] == [
        "file-TextOnly001",
        "file_TextOnly002",
    ]
    assert extract_asset_pointers(None) == []


@pytest.mark.parametrize(
    ("head", "expected"),
    [
        (b"\x89PNG\r\n\x1a\n" + b"\x00" * 8, ".png"),
        (b"\xff\xd8\xff\xe0" + b"\x00" * 8, ".jpg"),
        (b"GIF89a" + b"\x00" * 8, ".gif"),
        (b"GIF87a" + b"\x00" * 8, ".gif"),
        (b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 8, ".webp"),
        (b"RIFF\x00\x00\x00\x00WAVE" + b"\x00" * 8, ".wav"),
        (b"%PDF-1.7\n" + b"0" * 8, ".pdf"),
        (b"ID3\x04" + b"\x00" * 8, ".mp3"),
        (b"\xff\xfb\x90\x00" + b"\x00" * 8, ".mp3"),
        (b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 8, ".mp4"),
        (b"PK\x03\x04" + b"\x00" * 8, ".zip"),
        (b'  {"synthetic": true}', ".json"),
        (b"\xef\xbb\xbf\n[1, 2, 3]", ".json"),
        (b"", ".bin"),
        (b"\x00\x01\x02\x03", ".bin"),
        (b"RIF", ".bin"),
        (b"\x00\x00\x00\x0cfty", ".bin"),
        (b"plain text" + b" " * 40, ".bin"),
    ],
)
def test_sniff_media_magic(head: bytes, expected: str) -> None:
    assert sniff_media_magic(head) == expected


# --------------------------------------------------------------------------
# filter_chatgpt_conversations
# --------------------------------------------------------------------------

_EXPECTED_STATS_KEYS = [
    "total",
    "kept",
    "skipped_excluded",
    "skipped_not_allowlisted",
    "skipped_private",
    "redactions",
]


_FAKE_URL_CREDENTIAL = "postgres://appuser:" + "syntheticpass" + "@db.example.test:5432/app"


def _filter_fixture() -> tuple[list[dict[str, Any]], ExportPrivacyFilter]:
    allow = {"c-keep", "c-excluded", "c-private", "c-secret", "chatgpt:c-prefixed"}
    flt = ExportPrivacyFilter.from_options(
        allow_ids=allow, exclude_ids={"c-excluded"}, private_guard=True
    )
    conversations = [
        _raw_conversation(
            "c-keep",
            "Parser refactor",
            "Refactor the asyncio parser and add pytest coverage for the timeout path.",
        ),
        _raw_conversation("c-excluded", "Draft", "Excluded by the denylist."),
        _raw_conversation("c-unlisted", "Unlisted", "Not on the allowlist."),
        _raw_conversation(
            "c-private",
            "Doctor notes",
            "My doctor changed my prescription dosage after the blood test results came back.",
        ),
        _raw_conversation(
            "c-secret", "Database", f"Run migrations against {_FAKE_URL_CREDENTIAL} safely."
        ),
        _raw_conversation("c-prefixed", "Indexing", "Use a compound index for this query."),
    ]
    return conversations, flt


def test_filter_chatgpt_conversations_counts_and_exact_stats() -> None:
    conversations, flt = _filter_fixture()

    kept, stats = filter_chatgpt_conversations(conversations, flt)

    assert list(stats) == _EXPECTED_STATS_KEYS
    assert stats == {
        "total": 6,
        "kept": 3,
        "skipped_excluded": 1,
        "skipped_not_allowlisted": 1,
        "skipped_private": 1,
        "redactions": 1,
    }
    assert [item["id"] for item in kept] == ["c-keep", "c-secret", "c-prefixed"]


def test_filter_chatgpt_conversations_applies_redaction_without_mutating_inputs() -> None:
    conversations, flt = _filter_fixture()
    secret_convo = conversations[4]
    original_text = secret_convo["mapping"]["node-1"]["message"]["content"]["parts"][0]

    kept, stats = filter_chatgpt_conversations(conversations, flt, dry_run=False)

    redacted_convo = kept[1]
    assert redacted_convo is not secret_convo
    redacted_text = redacted_convo["mapping"]["node-1"]["message"]["content"]["parts"][0]
    expected_text = (
        "Run migrations against postgres://appuser:[REDACTED:password]"
        "@db.example.test:5432/app safely."
    )
    assert redacted_text == expected_text
    assert "syntheticpass" not in json.dumps(redacted_convo)
    assert stats["redactions"] == 1
    # The caller's parsed input stays untouched.
    assert secret_convo["mapping"]["node-1"]["message"]["content"]["parts"][0] == original_text


def test_filter_chatgpt_conversations_dry_run_counts_without_mutating() -> None:
    conversations, flt = _filter_fixture()
    secret_convo = conversations[4]

    kept, stats = filter_chatgpt_conversations(conversations, flt, dry_run=True)

    assert stats == {
        "total": 6,
        "kept": 3,
        "skipped_excluded": 1,
        "skipped_not_allowlisted": 1,
        "skipped_private": 1,
        "redactions": 1,
    }
    assert kept[1] is secret_convo
    assert "syntheticpass" in kept[1]["mapping"]["node-1"]["message"]["content"]["parts"][0]


def test_filter_chatgpt_conversations_without_allowlist_still_applies_denylist_and_guard() -> None:
    flt = ExportPrivacyFilter.from_options(exclude_ids={"c-excluded"}, private_guard=True)
    conversations = [
        _raw_conversation("c-excluded", "Draft", "Excluded."),
        _raw_conversation("c-benign", "Parser", "Add pytest coverage for the parser."),
        _raw_conversation("c-private", "Tax", "My tax return includes my IBAN."),
    ]

    kept, stats = filter_chatgpt_conversations(conversations, flt)

    assert [item["id"] for item in kept] == ["c-benign"]
    assert stats == {
        "total": 3,
        "kept": 1,
        "skipped_excluded": 1,
        "skipped_not_allowlisted": 0,
        "skipped_private": 1,
        "redactions": 0,
    }


def test_filter_chatgpt_conversations_requires_a_filter() -> None:
    with pytest.raises(ValueError):
        filter_chatgpt_conversations([], None)  # type: ignore[arg-type]


def test_filter_handles_dataclass_conversations_and_source_graph_identity() -> None:
    secret_text = f"Connect with {_FAKE_URL_CREDENTIAL} for the replica."
    title = f"Migrate {_FAKE_URL_CREDENTIAL}"
    graph = FakeGraph(
        conversation_id="raw-42",
        mapping={
            "n1": {
                "parent": None,
                "message": {
                    "author": {"role": "user"},
                    "content": {"content_type": "text", "parts": ["benign branch"]},
                },
            }
        },
        current_node="n1",
    )
    conversation = FakeConversation(
        uuid="stable-xyz",
        title=title,
        messages=(FakeMessage(uuid="m1", sender="human", text=secret_text),),
        source_graph=graph,
    )
    flt = ExportPrivacyFilter.from_options(allow_ids={"raw-42"}, private_guard=True)

    kept, stats = filter_chatgpt_conversations([conversation], flt, dry_run=False)

    assert stats == {
        "total": 1,
        "kept": 1,
        "skipped_excluded": 0,
        "skipped_not_allowlisted": 0,
        "skipped_private": 0,
        "redactions": 2,
    }
    redacted_url = "postgres://appuser:[REDACTED:password]@db.example.test:5432/app"
    assert len(kept) == 1
    assert isinstance(kept[0], FakeConversation)
    assert kept[0].uuid == "stable-xyz"
    assert kept[0].title == f"Migrate {redacted_url}"
    assert kept[0].messages[0].text == f"Connect with {redacted_url} for the replica."
    # Input dataclasses are frozen and unchanged.
    assert conversation.title == title
    assert conversation.messages[0].text == secret_text


def test_private_content_in_unselected_source_graph_branch_is_still_skipped() -> None:
    graph = FakeGraph(
        conversation_id="raw-99",
        mapping={
            "n1": {
                "parent": "n0",
                "message": {
                    "author": {"role": "user"},
                    "content": {"content_type": "text", "parts": ["benign question"]},
                },
            },
            "n2": {
                "parent": "n0",
                "message": {
                    "author": {"role": "user"},
                    "content": {
                        "content_type": "text",
                        "parts": ["my doctor changed my prescription dosage"],
                    },
                },
            },
        },
        current_node="n1",
    )
    conversation = FakeConversation(
        uuid="stable-99",
        title="Mixed",
        messages=(FakeMessage(uuid="m1", sender="human", text="benign question"),),
        source_graph=graph,
    )
    flt = ExportPrivacyFilter.from_options(allow_ids={"raw-99"}, private_guard=True)

    kept, stats = filter_chatgpt_conversations([conversation], flt)

    assert kept == []
    assert stats["skipped_private"] == 1


def test_streaming_iterator_accumulates_stats_across_shards() -> None:
    flt = ExportPrivacyFilter.from_options(exclude_ids={"c-excluded"}, private_guard=True)
    stats: dict[str, int] = {}
    shard_one = [
        _raw_conversation("c-ok", "One", "Add pytest coverage."),
        _raw_conversation("c-excluded", "Two", "Excluded."),
    ]
    shard_two = [
        _raw_conversation("c-ok-2", "Three", "Refactor the parser."),
        _raw_conversation("c-private", "Four", "My tax return includes my IBAN."),
    ]

    kept_one = list(iter_filtered_chatgpt_conversations(shard_one, flt, dry_run=True, stats=stats))
    kept_two = list(iter_filtered_chatgpt_conversations(shard_two, flt, dry_run=True, stats=stats))

    assert [item["id"] for item in kept_one + kept_two] == ["c-ok", "c-ok-2"]
    assert stats == {
        "total": 4,
        "kept": 2,
        "skipped_excluded": 1,
        "skipped_not_allowlisted": 0,
        "skipped_private": 1,
        "redactions": 0,
    }


def test_ingest_privacy_preview_writes_zero_files_and_cli_fails_closed(tmp_path: Path) -> None:
    from click.testing import CliRunner

    from sbo_ingestion.ingest import cli, ingest

    brain_root = tmp_path / "brain"
    private_root = tmp_path / "private"
    brain_root.mkdir()
    private_root.mkdir()

    export_file = tmp_path / "conversations.json"
    export_file.write_text(
        json.dumps(
            [
                _raw_conversation("conv-keep", "Keep me", "Outline the migration plan."),
                _raw_conversation("conv-skip", "Skip me", "Unrelated note."),
                _raw_conversation("conv-priv", "Medical note", "my doctor adjusted my dosage"),
            ]
        ),
        encoding="utf-8",
    )

    flt = ExportPrivacyFilter.from_options(
        allow_ids={"conv-keep", "conv-priv"},
        private_guard=True,
        require_filter=True,
    )
    results = ingest(
        export_file,
        brain_root=brain_root,
        private_root=private_root,
        dry_run=True,
        format="chatgpt",
        privacy_filter=flt,
    )
    assert results == []
    assert list(brain_root.rglob("*")) == []
    assert list(private_root.rglob("*")) == []

    runner = CliRunner()
    fail_res = runner.invoke(
        cli,
        [
            "--brain-root",
            str(brain_root),
            "--private-root",
            str(private_root),
            "--require-privacy-filter",
            str(export_file),
        ],
    )
    assert fail_res.exit_code == 1
    assert "no privacy filter" in fail_res.output.lower()
    assert list(brain_root.rglob("*")) == []
    assert list(private_root.rglob("*")) == []


def test_platform_prefix_propagates_from_conversation_object() -> None:
    @dataclasses.dataclass(frozen=True)
    class ClaudeLike:
        uuid: str
        title: str
        messages: tuple[FakeMessage, ...]
        platform: str = "claude.ai"

    convo = ClaudeLike(
        uuid="thread-42",
        title="Design review",
        messages=(FakeMessage(uuid="m1", sender="human", text="Review the schema."),),
    )
    flt = ExportPrivacyFilter.from_options(allow_ids={"claude.ai:thread-42"})
    kept, stats = filter_chatgpt_conversations([convo], flt)
    assert len(kept) == 1
    assert stats["kept"] == 1


def test_direct_constructor_enforces_require_filter() -> None:
    with pytest.raises(ValueError, match="require_filter=True"):
        ExportPrivacyFilter(require_filter=True)


def test_empty_denylist_with_dry_run_still_previews_with_zero_writes(tmp_path: Path) -> None:
    from sbo_ingestion.ingest import ingest

    brain_root = tmp_path / "brain"
    private_root = tmp_path / "private"
    brain_root.mkdir()
    private_root.mkdir()
    empty_deny = tmp_path / "empty-deny.txt"
    empty_deny.write_text("# comment only\n\n", encoding="utf-8")
    export_file = tmp_path / "conversations.json"
    export_file.write_text(
        json.dumps([_raw_conversation("c1", "Title", "Hello world.")]),
        encoding="utf-8",
    )

    flt = ExportPrivacyFilter.from_options(exclude_ids=empty_deny)
    assert flt.active is False
    assert flt.configured is True
    assert (
        ingest(
            export_file,
            brain_root=brain_root,
            private_root=private_root,
            dry_run=True,
            format="chatgpt",
            privacy_filter=flt,
        )
        == []
    )
    assert list(brain_root.rglob("*")) == []
    assert list(private_root.rglob("*")) == []


def test_filtered_import_skips_companion_memories_json(tmp_path: Path) -> None:
    from sbo_ingestion.ingest import ingest

    brain_root = tmp_path / "brain"
    private_root = tmp_path / "private"
    brain_root.mkdir()
    private_root.mkdir()
    export_file = tmp_path / "conversations.json"
    export_file.write_text(
        json.dumps([_raw_conversation("c-deny", "Denied", "Should skip.")]),
        encoding="utf-8",
    )
    (tmp_path / "memories.json").write_text(
        json.dumps({"conversations_memory": "Sensitive companion memory"}),
        encoding="utf-8",
    )

    flt = ExportPrivacyFilter.from_options(exclude_ids={"c-deny"}, require_filter=True)
    ingest(
        export_file,
        brain_root=brain_root,
        private_root=private_root,
        mode="agent",
        format="chatgpt",
        privacy_filter=flt,
    )
    assert not list(brain_root.rglob("*_memory-export.md"))


def test_production_chatgpt_parser_handles_childrenless_export(tmp_path: Path) -> None:
    from sbo_ingestion.handlers.chatgpt import parse_export

    export_file = tmp_path / "conversations.json"
    export_file.write_text(
        json.dumps(
            [
                {
                    "id": "cl-1",
                    "title": "Children-less Dec 2026 thread",
                    "create_time": 1766000000,
                    "update_time": 1766000100,
                    "current_node": "n2",
                    "mapping": {
                        "n0": {"id": "n0", "message": None, "parent": None},
                        "n1": {
                            "id": "n1",
                            "parent": "n0",
                            "message": {
                                "id": "m1",
                                "author": {"role": "user"},
                                "create_time": 1766000001,
                                "content": {"content_type": "text", "parts": ["Prompt one"]},
                            },
                        },
                        "n2": {
                            "id": "n2",
                            "parent": "n1",
                            "message": {
                                "id": "m2",
                                "author": {"role": "assistant"},
                                "create_time": 1766000002,
                                "content": {"content_type": "text", "parts": ["Reply two"]},
                            },
                        },
                    },
                }
            ]
        ),
        encoding="utf-8",
    )
    convo = next(parse_export(export_file))
    assert convo.source_graph is not None
    assert convo.source_graph.diagnostics == ()
    assert [m.text for m in convo.messages] == ["Prompt one", "Reply two"]


def test_redaction_covers_quoted_spaces_and_lowercase_auth() -> None:
    text = (
        'password="correct horse battery staple" and '
        "Authorization: Bearer abcdefghijklmnop and "
        "Authorization: Basic dXNlcjpwYXNzMTIz"
    )
    redacted, count = redact_credentials_with_count(text)
    assert count == 3
    assert "correct horse" not in redacted
    assert "abcdefghijklmnop" not in redacted
    assert "dXNlcjpwYXNzMTIz" not in redacted
    # Idempotence check
    redacted2, count2 = redact_credentials_with_count(redacted)
    assert redacted2 == redacted
    assert count2 == 0


def test_platform_prefixed_rule_does_not_bleed_across_providers() -> None:
    flt = ExportPrivacyFilter.from_options(exclude_ids={"claude.ai:shared-id"})
    assert flt.check("shared-id", platform="claude.ai").status == STATUS_SKIP_EXCLUDED
    assert flt.check("shared-id", platform="claude").status == STATUS_SKIP_EXCLUDED
    assert flt.check("shared-id", platform="chatgpt").status == STATUS_KEEP


def test_empty_denylist_live_import_skips_companion_memories(tmp_path: Path) -> None:
    from sbo_ingestion.ingest import ingest

    brain_root = tmp_path / "brain"
    private_root = tmp_path / "private"
    brain_root.mkdir()
    private_root.mkdir()
    empty_deny = tmp_path / "empty-deny.txt"
    empty_deny.write_text("# comment only\n", encoding="utf-8")
    export_file = tmp_path / "conversations.json"
    export_file.write_text(
        json.dumps([_raw_conversation("c-1", "Title", "Hello.")]),
        encoding="utf-8",
    )
    (tmp_path / "memories.json").write_text(
        json.dumps({"conversations_memory": "Private memory"}),
        encoding="utf-8",
    )
    flt = ExportPrivacyFilter.from_options(exclude_ids=empty_deny)
    assert flt.active is False
    assert flt.configured is True
    ingest(
        export_file,
        brain_root=brain_root,
        private_root=private_root,
        mode="agent",
        format="chatgpt",
        privacy_filter=flt,
    )
    assert not list(brain_root.rglob("*_memory-export.md"))


def test_redaction_handles_apostrophe_json_auth_and_bearer_prose() -> None:
    sample = (
        'password="don\'t share this secret" '
        '{"Authorization": "Bearer lowercasejsontoken"} '
        "Check the bearer documentation."
    )
    redacted, count = redact_credentials_with_count(sample)
    assert count == 2
    assert "don't share" not in redacted
    assert "lowercasejsontoken" not in redacted
    assert "Check the bearer documentation." in redacted
    redacted2, count2 = redact_credentials_with_count(redacted)
    assert redacted2 == redacted
    assert count2 == 0
