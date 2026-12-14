"""Conversation content metrics, snapshot validation, and canonical hashing.

Pure helpers independent of live Cursor/Grok Build application state so they can
be unit-tested directly against synthetic snapshots and temporary SQLite DBs.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from . import db

SUPPORTED_SNAPSHOT_VERSIONS = (1, 2, 3)


@dataclass(frozen=True)
class ConversationContentSummary:
    """Verified content metrics for a conversation snapshot or local DB record.

    Note: ``bubble_count`` counts individual ``bubbleId`` entries, which do not
    necessarily map 1:1 to user-visible chat turns/messages. ``header_count``
    counts entries in ``composerData.fullConversationHeadersOnly``.
    ``conversation_map_count`` counts entries in legacy ``conversationMap``.
    ``agentBlobs`` and ``checkpoints`` are intentionally excluded.
    """

    bubble_count: int = 0
    header_count: int = 0
    conversation_map_count: int = 0
    has_name: bool = False

    @property
    def has_conversation_content(self) -> bool:
        return (
            self.bubble_count > 0
            or self.header_count > 0
            or self.conversation_map_count > 0
        )

    @property
    def primary_count(self) -> int:
        if self.bubble_count > 0:
            return self.bubble_count
        if self.header_count > 0:
            return self.header_count
        return self.conversation_map_count

    @property
    def primary_metric(self) -> str:
        if self.bubble_count > 0:
            return "bubbles"
        if self.header_count > 0:
            return "headers"
        if self.conversation_map_count > 0:
            return "messages"
        return "bubbles"


def _safe_header_list(composer_data: Any) -> list[Any]:
    if not isinstance(composer_data, dict):
        return []
    headers = composer_data.get("fullConversationHeadersOnly")
    if isinstance(headers, list):
        return headers
    return []


def _safe_conversation_map(composer_data: Any) -> dict[str, Any]:
    if not isinstance(composer_data, dict):
        return {}
    cmap = composer_data.get("conversationMap")
    if isinstance(cmap, dict):
        return cmap
    return {}


def _has_nonempty_name(composer_data: Any) -> bool:
    if not isinstance(composer_data, dict):
        return False
    name = composer_data.get("name")
    return isinstance(name, str) and bool(name.strip())


def extract_header_ids(composer_data: Any) -> set[str]:
    """Safely extract non-empty bubbleId strings from fullConversationHeadersOnly."""
    ids: set[str] = set()
    for item in _safe_header_list(composer_data):
        if isinstance(item, dict):
            bid = item.get("bubbleId")
            if isinstance(bid, str) and bid:
                ids.add(bid)
    return ids


def extract_bubble_ids_from_snapshot(snapshot: Any) -> set[str]:
    """Safely extract non-empty bubble ID keys from snapshot['bubbleEntries']."""
    if not isinstance(snapshot, dict):
        return set()
    bubbles = snapshot.get("bubbleEntries")
    if not isinstance(bubbles, dict):
        return set()
    return {k for k in bubbles.keys() if isinstance(k, str) and k}


def summarize_snapshot_content(snapshot: Any) -> ConversationContentSummary:
    """Derive content metrics from an in-memory snapshot dict."""
    if not isinstance(snapshot, dict):
        return ConversationContentSummary()

    cd = snapshot.get("composerData")
    bubbles = snapshot.get("bubbleEntries")
    bubble_count = (
        sum(1 for k, v in bubbles.items() if isinstance(k, str) and k and v is not None)
        if isinstance(bubbles, dict)
        else 0
    )
    header_count = len(_safe_header_list(cd))
    cmap_count = len(_safe_conversation_map(cd))

    return ConversationContentSummary(
        bubble_count=bubble_count,
        header_count=header_count,
        conversation_map_count=cmap_count,
        has_name=_has_nonempty_name(cd),
    )


def summarize_local_content(
    cdb: "db.CursorDB",
    composer_id: str,
    composer_data: Optional[dict] = None,
) -> ConversationContentSummary:
    """Derive content metrics from a local global DB for a single composer ID.

    Queries only keys matching the exact ``bubbleId:{composer_id}:`` prefix.
    """
    if not composer_id or not isinstance(composer_id, str):
        return ConversationContentSummary()

    if composer_data is None:
        composer_data = cdb.get_json(f"composerData:{composer_id}")

    bubble_keys = cdb.list_keys(f"bubbleId:{composer_id}:")
    bubble_count = len(bubble_keys)
    header_count = len(_safe_header_list(composer_data))
    cmap_count = len(_safe_conversation_map(composer_data))

    return ConversationContentSummary(
        bubble_count=bubble_count,
        header_count=header_count,
        conversation_map_count=cmap_count,
        has_name=_has_nonempty_name(composer_data),
    )


def build_snapshot_metadata(
    snapshot: dict,
    shard_count: Optional[int] = None,
) -> dict[str, Any]:
    """Build a backward-compatible .meta.json sidecar dict from a snapshot.

    Retains ``messageCount`` for older clients (populated with the primary
    content count: bubble count when bubbles exist, otherwise header or legacy
    conversationMap count) and adds explicit ``bubbleCount``, ``headerCount``,
    and ``hasConversationContent`` fields.
    """
    cd = snapshot.get("composerData")
    cd_dict = cd if isinstance(cd, dict) else {}
    summary = summarize_snapshot_content(snapshot)

    return {
        "composerId": snapshot.get("composerId"),
        "name": cd_dict.get("name"),
        "messageCount": summary.primary_count,
        "bubbleCount": summary.bubble_count,
        "headerCount": summary.header_count,
        "hasConversationContent": summary.has_conversation_content,
        "exportedAt": snapshot.get("exportedAt"),
        "sourceMachine": snapshot.get("sourceMachine"),
        "sourceHost": snapshot.get("sourceHost"),
        "sourceProjectPath": snapshot.get("sourceProjectPath"),
        "projectIdentifier": snapshot.get("projectIdentifier"),
        "version": snapshot.get("version"),
        "shardCount": shard_count if shard_count else None,
    }


def metadata_primary_count(meta: Any) -> int:
    """Return the best available content count from an old or new sidecar dict."""
    if not isinstance(meta, dict):
        return 0
    bubble_count = meta.get("bubbleCount")
    if isinstance(bubble_count, int) and not isinstance(bubble_count, bool) and bubble_count > 0:
        return bubble_count
    header_count = meta.get("headerCount")
    if isinstance(header_count, int) and not isinstance(header_count, bool) and header_count > 0:
        return header_count
    msg_count = meta.get("messageCount")
    if isinstance(msg_count, int) and not isinstance(msg_count, bool) and msg_count > 0:
        return msg_count
    return 0


def metadata_metric_label(meta: Any) -> str:
    """Return an accurate short label ('bubbles', 'headers', or 'msgs') for sidecar counts."""
    if not isinstance(meta, dict):
        return "bubbles"
    bubble_count = meta.get("bubbleCount")
    if isinstance(bubble_count, int) and not isinstance(bubble_count, bool) and bubble_count > 0:
        return "bubbles"
    header_count = meta.get("headerCount")
    if isinstance(header_count, int) and not isinstance(header_count, bool) and header_count > 0:
        return "headers"
    if "bubbleCount" in meta:
        return "bubbles"
    return "msgs"


def canonical_json_hash(obj: Any) -> str:
    """Return a deterministic SHA-256 hex digest of a JSON-serializable object."""
    serialized = json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def decode_agent_blobs(agent_blobs: Any) -> tuple[Optional[dict[str, bytes]], Optional[str]]:
    """Validate and base64-decode agentBlobs before any database write.

    Returns ``(decoded_dict, None)`` on success, or ``(None, error_message)`` on failure.
    """
    if agent_blobs is None:
        return {}, None
    if not isinstance(agent_blobs, dict):
        return None, "Field 'agentBlobs' must be a JSON object"

    decoded: dict[str, bytes] = {}
    for bid, b64val in agent_blobs.items():
        if not isinstance(bid, str) or not bid:
            return None, "Invalid blob ID key in 'agentBlobs'"
        if not isinstance(b64val, str):
            return None, f"Agent blob '{bid}' value must be a base64 string"
        try:
            decoded[bid] = base64.b64decode(b64val, validate=True)
        except (binascii.Error, ValueError) as exc:
            return None, f"Invalid base64 in agent blob '{bid}': {exc}"
    return decoded, None


def validate_snapshot(snapshot: Any) -> tuple[bool, Optional[str]]:
    """Validate untrusted snapshot structure and types before any DB writes.

    Explicitly distinguishes missing/None optional collections from malformed
    non-dict/non-list values.
    """
    if not isinstance(snapshot, dict):
        return False, "Snapshot root must be a JSON object"

    version = snapshot.get("version")
    if version not in SUPPORTED_SNAPSHOT_VERSIONS:
        return False, f"Unsupported snapshot version: {version!r}"

    composer_id = snapshot.get("composerId")
    if not isinstance(composer_id, str) or not composer_id.strip():
        return False, "Missing or invalid 'composerId' (must be a non-empty string)"

    composer_data = snapshot.get("composerData")
    if not isinstance(composer_data, dict):
        return False, "Missing or invalid 'composerData' (must be a JSON object)"

    headers = composer_data.get("fullConversationHeadersOnly")
    if headers is not None and not isinstance(headers, list):
        return False, "Field 'composerData.fullConversationHeadersOnly' must be a list"

    cmap = composer_data.get("conversationMap")
    if cmap is not None and not isinstance(cmap, dict):
        return False, "Field 'composerData.conversationMap' must be a JSON object"

    # Optional dict sections (missing or null -> treated as empty; wrong type -> rejected)
    for field_name in ("contentBlobs", "messageContexts", "bubbleEntries", "checkpoints"):
        val = snapshot.get(field_name)
        if val is not None and not isinstance(val, dict):
            return False, f"Field '{field_name}' must be a JSON object or null"

    # Validate individual key/value shapes for structured sections
    bubbles = snapshot.get("bubbleEntries")
    if isinstance(bubbles, dict):
        for bid, bval in bubbles.items():
            if not isinstance(bid, str) or not bid:
                return False, "Field 'bubbleEntries' contains an invalid bubble ID key"
            if not isinstance(bval, dict):
                return False, f"Bubble entry '{bid}' must be a JSON object"

    checkpoints = snapshot.get("checkpoints")
    if isinstance(checkpoints, dict):
        for cp_id, cp_val in checkpoints.items():
            if not isinstance(cp_id, str) or not cp_id:
                return False, "Field 'checkpoints' contains an invalid checkpoint ID key"
            if not isinstance(cp_val, dict):
                return False, f"Checkpoint '{cp_id}' must be a JSON object"

    content_blobs = snapshot.get("contentBlobs")
    if isinstance(content_blobs, dict):
        for h, v in content_blobs.items():
            if not isinstance(h, str) or not h:
                return False, "Field 'contentBlobs' contains an invalid hash key"
            if not isinstance(v, (str, bytes)):
                return False, f"Content blob '{h}' must be a string or bytes"

    message_contexts = snapshot.get("messageContexts")
    if isinstance(message_contexts, dict):
        for k in message_contexts.keys():
            if not isinstance(k, str) or not k:
                return False, "Field 'messageContexts' contains an invalid key"

    _, blob_err = decode_agent_blobs(snapshot.get("agentBlobs"))
    if blob_err is not None:
        return False, blob_err

    transcript = snapshot.get("transcript")
    if transcript is not None and not isinstance(transcript, str):
        return False, "Field 'transcript' must be a string or null"

    return True, None
