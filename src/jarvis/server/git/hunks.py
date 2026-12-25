"""Apply one reviewed diff group to the index, without touching the worktree."""
from __future__ import annotations

import difflib
import json
import re
from itertools import islice

from ..projects import workspace


# The browser counts LF-delimited rows. Python's str.splitlines also splits
# these characters, so a group number would no longer describe a safe edit.
_AMBIGUOUS = re.compile(r"\r(?!\n)|[\v\f\x1c-\x1e\x85\u2028\u2029]")


def hunk_count(pair, patch):
    """Count selectable groups only when the *entire* rendered patch matches."""
    if (not isinstance(pair, (tuple, list)) or len(pair) != 4
            or not isinstance(patch, str) or len(patch) > workspace._MAX_FILE_PATCH
            or "\n@@ " not in patch):
        return 0
    mode, old, other_mode, new = pair
    if mode not in ("100644", "100755") or mode != other_mode:
        return 0
    try:
        for body in (old, new):
            if (not isinstance(body, bytes) or len(body) > workspace._MAX_TEXT
                    or _AMBIGUOUS.search(body.decode("utf-8"))):
                return 0
        # Recover only the label needed to reproduce the preview. Never use
        # a path or any file data in the patch to construct the new blob.
        header = patch.split("\n", 2)[1]
        if not header.startswith("--- "):
            return 0
        label = header[4:]
        if label.startswith('"'):
            label = json.loads(label)
        if not label.startswith("a/") or not label[2:]:
            return 0
        preview = dict(path=label[2:], status="M", additions=0, deletions=0)
        workspace._patch(preview, old, new, mode, mode, workspace._MAX_FILE_PATCH)
    except (UnicodeError, ValueError):
        return 0
    if preview.get("truncated") or preview.get("patch") != patch:
        return 0
    return patch.count("\n@@ ")


def select_hunk(pair, patch, index, reverse=False):
    """Stage a group onto the old blob, or undo it on the new blob."""
    if (type(reverse) is not bool or type(index) is not int
            or not 0 <= index < hunk_count(pair, patch)):
        raise ValueError("无法应用该差异块，请刷新改动后重试")
    mode, old, _, new = pair
    # Match in the original direction even when undoing a change. With
    # repeated lines, reversing SequenceMatcher can choose different anchors.
    a, b = (body.decode("utf-8").replace("\r\n", "\n").splitlines(keepends=True)
            for body in (old, new))
    groups = difflib.SequenceMatcher(None, a, b).get_grouped_opcodes(3)
    group = next(islice(groups, index, None), None)
    if not group:
        raise ValueError("差异块与预览不一致")
    source, replacement = (new, old) if reverse else (old, new)
    source = source.splitlines(keepends=True)
    replacement = replacement.splitlines(keepends=True)
    result, cursor = [], 0
    for tag, i, end_i, j, end_j in group:
        if tag == "equal":
            continue  # Keep original context bytes, including line endings.
        if reverse:
            i, end_i, j, end_j = j, end_j, i, end_i
        result.extend(source[cursor:i])
        result.extend(replacement[j:end_j])
        cursor = end_i
    result.extend(source[cursor:])
    blob = b"".join(result)
    if len(blob) > workspace._MAX_TEXT or workspace._KEY.search(blob):
        raise ValueError("暂存结果无法完整预览，请改为整文件操作")
    return mode, blob
