"""Privacy helpers and sharded-export compatibility for ChatGPT conversations.

This module is a drop-in companion to ``sbo_ingestion.handlers.chatgpt`` and
``sbo_ingestion.chatgpt_artifacts``. It never writes to disk and never
mutates an input conversation: callers decide what to persist.

Two concerns live here:

* Branch selection for exports where ``mapping[node].children`` is missing or
  empty (OpenAI's newer sharded exports keep only ``id``, ``message`` and
  ``parent`` per node). Children are derived from parent pointers and sorted
  deterministically by ``(create_time, node_key)``.
* Asset-pointer and media sniffing helpers used by the privacy review step,
  plus :func:`filter_chatgpt_conversations`, which applies an
  :class:`~sbo_ingestion.export_filter.ExportPrivacyFilter` to parsed
  conversations before any stub, summary, or vault file is produced.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import math
import re
from collections.abc import Iterable, Iterator
from typing import Any

from sbo_ingestion.export_filter import (
    STATUS_SKIP_EXCLUDED,
    STATUS_SKIP_NOT_ALLOWLISTED,
    STATUS_SKIP_PRIVATE,
    ExportPrivacyFilter,
    redact_credentials_with_count,
)

# --------------------------------------------------------------------------
# Graph access and children derivation
# --------------------------------------------------------------------------

_ASSET_SCHEME = re.compile(r"^(?:sediment|file-service)://")
_ASSET_ID = re.compile(r"file[-_][A-Za-z0-9]+")
_TEXT_POINTER = re.compile(r"(?:(?:sediment|file-service)://)?file[-_][A-Za-z0-9]+")


def _extract_graph(conversation: object) -> tuple[object, str | None]:
    """Return ``(mapping, current_node)`` from a conversation in any supported shape."""
    if isinstance(conversation, dict):
        if "mapping" in conversation or "current_node" in conversation:
            current = conversation.get("current_node")
            return conversation.get("mapping", {}), current if isinstance(current, str) else None
        graph = conversation.get("source_graph")
        if graph is not None and graph is not conversation:
            return _extract_graph(graph)
        return {}, None
    graph = getattr(conversation, "source_graph", None)
    if graph is not None and graph is not conversation:
        return _extract_graph(graph)
    mapping = getattr(conversation, "mapping", None)
    if isinstance(mapping, dict):
        current = getattr(conversation, "current_node", None)
        return mapping, current if isinstance(current, str) else None
    return {}, None


def _validated_nodes(mapping: object) -> dict[str, dict[str, Any]]:
    # ValueError matches the existing chatgpt handler's parse diagnostics.
    if not isinstance(mapping, dict):
        raise ValueError("ChatGPT mapping must be an object")  # noqa: TRY004
    nodes: dict[str, dict[str, Any]] = {}
    for key, node in mapping.items():
        if not isinstance(key, str) or not isinstance(node, dict):
            raise ValueError("Invalid ChatGPT node")  # noqa: TRY004
        nodes[key] = node
    return nodes


def _node_create_time(node: dict[str, Any]) -> float | None:
    message = node.get("message")
    candidates: list[object] = []
    if isinstance(message, dict):
        candidates.append(message.get("create_time"))
    candidates.append(node.get("create_time"))
    for value in candidates:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if math.isnan(value) or math.isinf(value):
            continue
        return float(value)
    return None


def _child_sort_key(key: str, nodes: dict[str, dict[str, Any]]) -> tuple[int, float, str]:
    created = _node_create_time(nodes[key])
    if created is None:
        return (1, 0.0, key)
    return (0, created, key)


def _children_index(nodes: dict[str, dict[str, Any]]) -> dict[str, tuple[str, ...]]:
    """Derive deterministic child lists, falling back to parent pointers.

    ``mapping[node].children`` is used when it is a non-empty list naming
    nodes that exist in the mapping. Missing, empty, or wholly stale child
    lists are rebuilt from ``parent`` pointers. Every child list is sorted by
    ``(create_time, node_key)`` so exports without timestamps still order by
    node key.
    """
    derived: dict[str, list[str]] = {}
    for key, node in nodes.items():
        parent = node.get("parent")
        if isinstance(parent, str) and parent in nodes and parent != key:
            derived.setdefault(parent, []).append(key)

    index: dict[str, tuple[str, ...]] = {}
    for key, node in nodes.items():
        declared = node.get("children")
        kids: list[str] = []
        if isinstance(declared, list):
            seen: set[str] = set()
            for child in declared:
                if isinstance(child, str) and child in nodes and child != key and child not in seen:
                    seen.add(child)
                    kids.append(child)
        if not kids:
            kids = derived.get(key, [])
        if kids:
            ordered = sorted(set(kids), key=lambda child: _child_sort_key(child, nodes))
            index[key] = tuple(ordered)
        else:
            index[key] = ()
    return index


def build_children_index(conversation: object) -> dict[str, tuple[str, ...]]:
    """Return the ``parent -> children`` index for a conversation or raw mapping."""
    if (
        isinstance(conversation, dict)
        and "mapping" not in conversation
        and "source_graph" not in conversation
        and "current_node" not in conversation
        and conversation
        and all(isinstance(value, dict) for value in conversation.values())
    ):
        return _children_index(_validated_nodes(conversation))
    mapping, _ = _extract_graph(conversation)
    return _children_index(_validated_nodes(mapping))


def iter_childrenless_active_branch(
    conversation: object, *, head: str | None = None
) -> Iterator[str]:
    """Yield the active branch's node keys from root to leaf.

    Selection rules, in order:

    1. ``head`` when given and present in the mapping.
    2. ``current_node`` when it is a string present in the mapping. The path
       is reconstructed by walking ``parent`` pointers, with a visited set so
       a malformed cycle cannot loop forever.
    3. Deterministic descent: start at the earliest root (nodes whose parent
       is absent from the mapping) and, at every fork, follow the newest
       unvisited child from the derived children index. Exports with no root
       at all (pure cycles) enter at the earliest deterministic node.

    Works with raw conversation dicts (``mapping`` + ``current_node``),
    :class:`ChatGPTSource`-like objects, and parsed ``Conversation`` objects
    with a ``source_graph``.
    """
    mapping, current = _extract_graph(conversation)
    nodes = _validated_nodes(mapping)
    if not nodes:
        return
    children = _children_index(nodes)

    selected = head if isinstance(head, str) and head in nodes else None
    if selected is None and current is not None and current in nodes:
        selected = current

    if selected is not None:
        chain: list[str] = []
        seen: set[str] = set()
        cursor: str | None = selected
        while isinstance(cursor, str) and cursor in nodes and cursor not in seen:
            seen.add(cursor)
            chain.append(cursor)
            parent = nodes[cursor].get("parent")
            cursor = parent if isinstance(parent, str) else None
        yield from reversed(chain)
        return

    start: str | None = None
    if isinstance(head, str) and head in nodes:
        start = head
    if start is None:
        roots = [
            key
            for key, node in nodes.items()
            if not (
                isinstance(node.get("parent"), str)
                and node["parent"] in nodes
                and node["parent"] != key
            )
        ]
        if roots:
            start = min(roots, key=lambda key: _child_sort_key(key, nodes))
        else:
            start = min(nodes, key=lambda key: _child_sort_key(key, nodes))

    seen = set()
    cursor = start
    while isinstance(cursor, str) and cursor in nodes and cursor not in seen:
        seen.add(cursor)
        yield cursor
        next_key: str | None = None
        for child in reversed(children.get(cursor, ())):
            if child not in seen:
                next_key = child
                break
        cursor = next_key


# --------------------------------------------------------------------------
# Asset pointers and media sniffing
# --------------------------------------------------------------------------


def _non_empty_str(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    return None


def _int_or_none(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def asset_id_from_pointer(pointer: str) -> str | None:
    """Return the ``file-*`` / ``file_*`` ID named by an asset pointer."""
    stripped = _ASSET_SCHEME.sub("", pointer.strip())
    for part in stripped.split("#"):
        match = _ASSET_ID.search(part)
        if match:
            return match.group(0)
    return None


def _prompt_from_holder(holder: dict[str, Any]) -> str | None:
    for meta_key in ("metadata", "dalle"):
        meta = holder.get(meta_key)
        if isinstance(meta, dict):
            direct = _non_empty_str(meta.get("prompt"))
            if direct:
                return direct
            inner = meta.get("dalle")
            if isinstance(inner, dict):
                prompt = _non_empty_str(inner.get("prompt"))
                if prompt:
                    return prompt
    content_type = holder.get("content_type") or holder.get("type")
    if content_type in {"dalle", "image_generation_call"}:
        return _non_empty_str(holder.get("prompt"))
    return None


def _make_asset_entry(
    asset_id: str | None,
    pointer: str | None,
    holder: dict[str, Any] | None = None,
    prompt: str | None = None,
    *,
    content_type: str | None = None,
) -> dict[str, Any]:
    holder = holder or {}
    return {
        "asset_id": asset_id,
        "asset_pointer": pointer,
        "content_type": content_type or _non_empty_str(holder.get("content_type")),
        "width": _int_or_none(holder.get("width")),
        "height": _int_or_none(holder.get("height")),
        "prompt": prompt,
    }


def extract_asset_pointers(content: object) -> list[dict[str, Any]]:
    """Extract referenced asset file IDs, dimensions, and DALL-E prompts.

    ``content`` may be a message content dict, a whole message dict, a nested
    multimodal structure, a JSON string, or raw text. Every ``asset_pointer``
    string produces one entry with its ``asset_id`` (``file-*`` / ``file_*``),
    declared ``width``/``height`` when present as integers, and the DALL-E
    prompt when ``metadata.dalle.prompt`` (or a direct ``dalle`` block) is
    attached. Prompt-only ``dalle`` metadata blocks are returned with
    ``asset_id`` and ``asset_pointer`` set to ``None``. Repeated pointers are
    merged into the first entry, filling any fields that were missing there.
    """
    if isinstance(content, (bytes, bytearray)):
        content = content.decode("utf-8", errors="ignore")
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            text_entries: list[dict[str, Any]] = []
            seen_pointers: set[str] = set()
            for match in _TEXT_POINTER.finditer(content):
                pointer = match.group(0)
                if pointer in seen_pointers:
                    continue
                seen_pointers.add(pointer)
                text_entries.append(_make_asset_entry(asset_id_from_pointer(pointer), pointer))
            return text_entries

    entries: list[dict[str, Any]] = []
    by_pointer: dict[str, dict[str, Any]] = {}
    prompts_seen: set[str] = set()
    stack: list[tuple[object, str]] = [(content, "")]
    while stack:
        item, key = stack.pop()
        if isinstance(item, dict):
            pointer = _non_empty_str(item.get("asset_pointer"))
            prompt = _prompt_from_holder(item)
            if pointer:
                asset_id = asset_id_from_pointer(pointer)
                existing = by_pointer.get(pointer)
                if existing is None:
                    entry = _make_asset_entry(asset_id, pointer, item, prompt)
                    entries.append(entry)
                    by_pointer[pointer] = entry
                else:
                    if existing["asset_id"] is None:
                        existing["asset_id"] = asset_id
                    if existing["content_type"] is None:
                        existing["content_type"] = _non_empty_str(item.get("content_type"))
                    if existing["width"] is None:
                        existing["width"] = _int_or_none(item.get("width"))
                    if existing["height"] is None:
                        existing["height"] = _int_or_none(item.get("height"))
                    if existing["prompt"] is None:
                        existing["prompt"] = prompt
                if prompt:
                    prompts_seen.add(prompt)
            elif key == "dalle":
                standalone = _non_empty_str(item.get("prompt"))
                if standalone and standalone not in prompts_seen:
                    entries.append(
                        _make_asset_entry(
                            None,
                            None,
                            item,
                            standalone,
                            content_type=_non_empty_str(item.get("content_type")) or "dalle",
                        )
                    )
                    prompts_seen.add(standalone)
            for child_key, child in reversed(list(item.items())):
                if isinstance(child, (dict, list)):
                    stack.append((child, str(child_key)))
        elif isinstance(item, list):
            for element in reversed(item):
                if isinstance(element, (dict, list)):
                    stack.append((element, key))
    return entries


def sniff_media_magic(head_bytes: bytes | bytearray | memoryview) -> str:
    """Name a file extension from the first 32 bytes; unknown bytes give ``.bin``."""
    head = bytes(head_bytes[:32]) if head_bytes else b""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(head) >= 12 and head[:4] == b"RIFF":
        if head[8:12] == b"WEBP":
            return ".webp"
        if head[8:12] == b"WAVE":
            return ".wav"
    if head.startswith(b"%PDF"):
        return ".pdf"
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return ".zip"
    if head.startswith(b"ID3"):
        return ".mp3"
    if len(head) >= 2 and head[0] == 0xFF and head[1] in (0xFB, 0xF3, 0xF2, 0xFA):
        return ".mp3"
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return ".mp4"
    stripped = head[3:] if head.startswith(b"\xef\xbb\xbf") else head
    stripped = stripped.lstrip(b" \t\r\n")
    if stripped[:1] in (b"{", b"["):
        return ".json"
    return ".bin"


# --------------------------------------------------------------------------
# Conversation text access
# --------------------------------------------------------------------------


def _content_parts_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, dict):
        return ""
    parts = content.get("parts")
    pieces: list[str] = []
    if isinstance(parts, list):
        for part in parts:
            if isinstance(part, str) and part:
                pieces.append(part)
            elif isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str) and text:
                    pieces.append(text)
    if not pieces:
        text = content.get("text")
        if isinstance(text, str) and text:
            pieces.append(text)
    return "\n\n".join(pieces)


def _message_text(message: object) -> str:
    if isinstance(message, str):
        return message
    if isinstance(message, dict):
        if "content" in message:
            return _content_parts_text(message.get("content"))
        text = message.get("text")
        return text if isinstance(text, str) else ""
    text = getattr(message, "text", None)
    return text if isinstance(text, str) else ""


def _conversation_identifiers(conversation: object) -> tuple[str, ...]:
    found: list[str] = []

    def add(value: object) -> None:
        if isinstance(value, str):
            stripped = value.strip()
            if stripped and stripped not in found:
                found.append(stripped)

    if isinstance(conversation, dict):
        for key in ("id", "uuid", "conversation_id"):
            add(conversation.get(key))
        graph = conversation.get("source_graph")
        if graph is not None and graph is not conversation:
            for value in _conversation_identifiers(graph):
                add(value)
        return tuple(found)

    add(getattr(conversation, "uuid", None))
    add(getattr(conversation, "conversation_id", None))
    add(getattr(conversation, "stable_id", None))
    graph = getattr(conversation, "source_graph", None)
    if graph is not None and graph is not conversation:
        try:
            add(getattr(graph, "conversation_id", None))
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
        for value in _conversation_identifiers(graph):
            add(value)
    return tuple(found)


def _conversation_title(conversation: object) -> str:
    if isinstance(conversation, dict):
        title = conversation.get("title")
    else:
        title = getattr(conversation, "title", None)
    return title if isinstance(title, str) else ""


def _iter_conversation_texts(conversation: object) -> Iterator[str]:
    if isinstance(conversation, dict):
        mapping = conversation.get("mapping")
        if isinstance(mapping, dict):
            for node in mapping.values():
                if isinstance(node, dict):
                    text = _message_text(node.get("message"))
                    if text:
                        yield text
        messages = conversation.get("messages")
        if isinstance(messages, list):
            for message in messages:
                text = _message_text(message)
                if text:
                    yield text
        return

    messages = getattr(conversation, "messages", None)
    has_messages = isinstance(messages, (list, tuple))
    if has_messages:
        for message in messages:
            text = _message_text(message)
            if text:
                yield text
    if not has_messages:
        mapping = getattr(conversation, "mapping", None)
        if isinstance(mapping, dict):
            for node in mapping.values():
                if isinstance(node, dict):
                    text = _message_text(node.get("message"))
                    if text:
                        yield text
    graph = getattr(conversation, "source_graph", None)
    if graph is not None and graph is not conversation:
        yield from _iter_conversation_texts(graph)


# --------------------------------------------------------------------------
# Redaction applied to kept conversations
# --------------------------------------------------------------------------


def _redact_parts_in_place(content: dict[str, Any]) -> None:
    parts = content.get("parts")
    if isinstance(parts, list):
        for index, part in enumerate(parts):
            if isinstance(part, str):
                new_text, count = redact_credentials_with_count(part)
                if count:
                    parts[index] = new_text
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                new_text, count = redact_credentials_with_count(part["text"])
                if count:
                    part["text"] = new_text
    text = content.get("text")
    if isinstance(text, str):
        new_text, count = redact_credentials_with_count(text)
        if count:
            content["text"] = new_text


def _redact_dict_clone(
    conversation: dict[str, Any], redacted_title: str, title_count: int
) -> dict[str, Any]:
    clone = copy.deepcopy(conversation)
    if title_count:
        clone["title"] = redacted_title
    mapping = clone.get("mapping")
    if isinstance(mapping, dict):
        for node in mapping.values():
            if not isinstance(node, dict):
                continue
            message = node.get("message")
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if isinstance(content, str):
                new_text, count = redact_credentials_with_count(content)
                if count:
                    message["content"] = new_text
            elif isinstance(content, dict):
                _redact_parts_in_place(content)
            text_value = message.get("text")
            if isinstance(text_value, str):
                new_text, count = redact_credentials_with_count(text_value)
                if count:
                    message["text"] = new_text
    messages = clone.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if isinstance(content, str):
                new_text, count = redact_credentials_with_count(content)
                if count:
                    message["content"] = new_text
            elif isinstance(content, dict):
                _redact_parts_in_place(content)
            text_value = message.get("text")
            if isinstance(text_value, str):
                new_text, count = redact_credentials_with_count(text_value)
                if count:
                    message["text"] = new_text
    return clone


def _replace_message_text(message: object, redacted_text: str) -> object:
    if isinstance(message, dict):
        new_message = dict(message)
        if isinstance(message.get("text"), str):
            new_message["text"] = redacted_text
        return new_message
    if dataclasses.is_dataclass(message) and not isinstance(message, type):
        field_names = {field.name for field in dataclasses.fields(message)}
        if "text" in field_names:
            return dataclasses.replace(message, text=redacted_text)
    return message


def _redact_object_projection(
    conversation: object, title: str
) -> tuple[str, tuple[object, ...] | None, int]:
    redacted_title, title_count = redact_credentials_with_count(title)
    total = title_count
    messages = getattr(conversation, "messages", None)
    new_messages: list[object] = []
    changed = False
    if isinstance(messages, (list, tuple)):
        for message in messages:
            text = _message_text(message)
            redacted_text, count = redact_credentials_with_count(text)
            total += count
            if count:
                new_messages.append(_replace_message_text(message, redacted_text))
                changed = True
            else:
                new_messages.append(message)
    return redacted_title, (tuple(new_messages) if changed else None), total


def _rebuild_object_conversation(
    conversation: object,
    redacted_title: str,
    replacement_messages: tuple[object, ...] | None,
    *,
    title_changed: bool,
) -> object:
    if not dataclasses.is_dataclass(conversation) or isinstance(conversation, type):
        return conversation
    field_names = {field.name for field in dataclasses.fields(conversation)}
    changes: dict[str, object] = {}
    if title_changed and "title" in field_names:
        changes["title"] = redacted_title
    if replacement_messages is not None and "messages" in field_names:
        changes["messages"] = replacement_messages
    if not changes:
        return conversation
    try:
        return dataclasses.replace(conversation, **changes)
    except TypeError:
        return conversation


def _process_kept_conversation(conversation: object, *, dry_run: bool) -> tuple[object, int]:
    title = _conversation_title(conversation)
    if isinstance(conversation, dict):
        redacted_title, title_count = redact_credentials_with_count(title)
        total = title_count
        for text in _iter_conversation_texts(conversation):
            _, count = redact_credentials_with_count(text)
            total += count
        if dry_run or total == 0:
            return conversation, total
        return _redact_dict_clone(conversation, redacted_title, title_count), total

    redacted_title, replacement_messages, total = _redact_object_projection(conversation, title)
    if dry_run or total == 0:
        return conversation, total
    rebuilt = _rebuild_object_conversation(
        conversation,
        redacted_title,
        replacement_messages,
        title_changed=redacted_title != title,
    )
    return rebuilt, total


# --------------------------------------------------------------------------
# Conversation filtering
# --------------------------------------------------------------------------

_STAT_KEYS: tuple[str, ...] = (
    "total",
    "kept",
    "skipped_excluded",
    "skipped_not_allowlisted",
    "skipped_private",
    "redactions",
)
_STATUS_TO_STAT = {
    STATUS_SKIP_EXCLUDED: "skipped_excluded",
    STATUS_SKIP_NOT_ALLOWLISTED: "skipped_not_allowlisted",
    STATUS_SKIP_PRIVATE: "skipped_private",
}


def _empty_stats() -> dict[str, int]:
    return {key: 0 for key in _STAT_KEYS}


def iter_filtered_chatgpt_conversations(
    conversations: Iterable[object],
    privacy_filter: ExportPrivacyFilter,
    *,
    dry_run: bool = False,
    stats: dict[str, int] | None = None,
) -> Iterator[object]:
    """Stream conversations through ``privacy_filter``, yielding only kept ones.

    ``stats`` (when given) is updated in place and accumulates across calls,
    so a shard-by-shard pipeline can report totals after the final shard.
    With ``dry_run=True`` every count is computed but kept conversations are
    returned unchanged. With ``dry_run=False`` credential redaction is applied
    to the returned conversations; the inputs are never mutated.
    """
    if privacy_filter is None:
        raise ValueError(
            "privacy_filter is required; build one with ExportPrivacyFilter.from_options(...)"
        )
    counts = stats if stats is not None else _empty_stats()
    for key in _STAT_KEYS:
        counts.setdefault(key, 0)
    for conversation in conversations:
        counts["total"] += 1
        identifiers = _conversation_identifiers(conversation)
        title = _conversation_title(conversation)
        platform = getattr(conversation, "platform", None) or (
            conversation.get("platform") if isinstance(conversation, dict) else None
        ) or "chatgpt"
        verdict = privacy_filter.check(
            identifiers,
            title=title,
            texts=_iter_conversation_texts(conversation),
            platform=str(platform),
        )
        if not verdict.allowed:
            bucket = _STATUS_TO_STAT.get(verdict.status)
            if bucket is None:
                raise ValueError(f"Unknown filter status: {verdict.status}")
            counts[bucket] += 1
            continue
        kept_item, redactions = _process_kept_conversation(conversation, dry_run=dry_run)
        counts["redactions"] += redactions
        counts["kept"] += 1
        yield kept_item


def filter_chatgpt_conversations(
    conversations: Iterable[object],
    privacy_filter: ExportPrivacyFilter,
    dry_run: bool = False,
) -> tuple[list[object], dict[str, int]]:
    """Filter parsed conversations before any stub or vault write happens.

    Returns ``(kept, stats)`` where ``stats`` has exactly the keys ``total``,
    ``kept``, ``skipped_excluded``, ``skipped_not_allowlisted``,
    ``skipped_private`` and ``redactions``. Skipped conversations are never
    returned and nothing is written by this function.
    """
    counts = _empty_stats()
    kept = list(
        iter_filtered_chatgpt_conversations(
            conversations, privacy_filter, dry_run=dry_run, stats=counts
        )
    )
    return kept, counts
