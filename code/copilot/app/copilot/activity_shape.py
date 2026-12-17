"""Bounded schema-only diagnostics for the JSON received before SDK processing."""

from itertools import islice

_CONTENT_TYPES = {
    "application/vnd.microsoft.teams.file.download.info",
    "application/vnd.microsoft.teams.card.file.info",
    "application/vnd.microsoft.card.adaptive",
    "application/pdf",
    "application/octet-stream",
    "image/jpeg",
    "image/png",
    "text/html",
    "text/plain",
}
_ENTITY_TYPES = {
    "clientInfo",
    "mention",
    "copilotInfo",
    "file",
    "fileReference",
    "attachment",
    "citation",
}
_FILE_KEYS = set(
    "file files fileId fileType fileName fileInfo fileReference fileReferences "
    "fileUrl fileMetadata fileAttachment fileAttachments documentId "
    "attachment attachmentId contentUrl downloadUrl driveId driveItem driveItemId "
    "itemId uniqueId sharepointIds sharePointIds @microsoft.graph.downloadUrl".split()
)
_PROPERTIES = _FILE_KEYS.union(
    "type @type @context id name text textFormat timestamp localTimestamp locale "
    "serviceUrl channelId from recipient conversation replyToId attachments entities "
    "channelData value content contentType tenant tenantId team channel meeting "
    "source clientInfo clientActivityId platform country timezone mentioned "
    "context message metadata properties reference references citation additionalType "
    "attachmentLayout deliveryMode inputHint localTimezone".split()
)
_SECTIONS = {"attachments", "entities", "channelData"}
_MAX_ITEMS = 32
_MAX_NODES = 256
_MAX_DEPTH = 6


def _types(items: list[object], field: str, allowed: set[str]) -> tuple[str, int]:
    known: set[str] = set()
    unknown = 0
    for item in islice(items, _MAX_ITEMS):
        value = item.get(field) if isinstance(item, dict) else None
        if isinstance(value, str) and len(value) <= 80 and value in allowed:
            known.add(value)
        else:
            unknown += 1
    return ",".join(sorted(known)), unknown


def _properties(value: object, *, root: bool = False) -> tuple[str, int, str, bool]:
    keys: set[str] = set()
    file_keys: set[str] = set()
    unknown = 0
    remaining = _MAX_NODES
    truncated = False

    def visit(node: object, depth: int) -> None:
        nonlocal remaining, truncated, unknown
        if not isinstance(node, (dict, list)) or not node:
            return
        if depth >= _MAX_DEPTH:
            truncated = True
            return
        children = node.items() if isinstance(node, dict) else enumerate(node)
        for key, child in children:
            if not remaining:
                truncated = True
                break
            remaining -= 1
            if isinstance(key, str):
                if not root or depth == 0:
                    if key in _PROPERTIES:
                        keys.add(key)
                    else:
                        unknown += 1
                if key in _FILE_KEYS:
                    file_keys.add(key)
                # These sections have independent budgets and attribution.
                if root and depth == 0 and key in _SECTIONS:
                    continue
            visit(child, depth + 1)

    visit(value, 0)
    return ",".join(sorted(keys)), unknown, ",".join(sorted(file_keys)), truncated


def activity_shape(payload: dict[str, object]) -> dict[str, str | int | bool]:
    """Report exact array lengths and sampled schema names, never arbitrary JSON."""
    result: dict[str, str | int | bool] = {
        "channel_is_object": isinstance(payload.get("channelData"), dict)
    }
    truncated = False
    for prefix, field, kind, allowed in (
        ("attachment", "attachments", "contentType", _CONTENT_TYPES),
        ("entity", "entities", "type", _ENTITY_TYPES),
    ):
        items = payload.get(field)
        if isinstance(items, list):
            result[f"{prefix}_count"] = len(items)
            truncated |= len(items) > _MAX_ITEMS
        else:
            result[f"{prefix}_count"] = -1 if field in payload else 0
            items = []
        types, unknown = _types(items, kind, allowed)
        result[f"{prefix}_types"] = types
        result[f"{prefix}_unknown_types"] = unknown

    for prefix, section in (
        ("activity", payload),
        ("attachment", payload.get("attachments")),
        ("entity", payload.get("entities")),
        ("channel", payload.get("channelData")),
    ):
        keys, unknown, file_keys, limited = _properties(
            section, root=prefix == "activity"
        )
        result[f"{prefix}_keys"] = keys
        result[f"{prefix}_unknown_keys"] = unknown
        result[f"{prefix}_file_keys"] = file_keys
        truncated |= limited
    result["shape_truncated"] = truncated
    return result
