from __future__ import annotations

from lxml import etree

from visionagent.core.models import Rect, UiNode, UiTree

_BOUNDS_RE = None


def _parse_bounds(raw: str) -> Rect:
    # uiautomator bounds look like "[left,top][right,bottom]"
    import re

    global _BOUNDS_RE
    if _BOUNDS_RE is None:
        _BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
    match = _BOUNDS_RE.match(raw)
    if not match:
        return Rect(left=0, top=0, right=0, bottom=0)
    left, top, right, bottom = (int(g) for g in match.groups())
    return Rect(left=left, top=top, right=right, bottom=bottom)


def _to_bool(raw: str | None) -> bool:
    return raw == "true"


def _is_significant(el: etree._Element) -> bool:
    """Interactive nodes, or nodes carrying a label, survive compaction.
    Pure layout wrappers (no text/desc/id and non-interactive) are dropped."""
    if _to_bool(el.get("clickable")) or _to_bool(el.get("scrollable")):
        return True
    if _to_bool(el.get("checkable")):
        return True
    cls = el.get("class", "")
    if "EditText" in cls:
        return True
    return bool(el.get("text") or el.get("content-desc"))


def parse_hierarchy(xml: str) -> UiTree:
    """Parses a raw `uiautomator dump` XML string into a compacted UiTree.

    Layout-only wrappers are collapsed out; a surviving node's `depth` counts only
    *surviving* ancestors, so rendered indentation stays compact and meaningful
    instead of reflecting the much deeper raw XML nesting.
    """
    root = etree.fromstring(xml.encode("utf-8"))
    nodes: list[UiNode] = []
    next_id = 1

    def walk(el: etree._Element, depth: int) -> None:
        nonlocal next_id
        child_depth = depth
        if el.tag == "node" and _is_significant(el):
            cls = el.get("class", "") or "android.view.View"
            nodes.append(
                UiNode(
                    element_id=next_id,
                    class_name=cls,
                    text=el.get("text", "") or "",
                    content_desc=el.get("content-desc", "") or "",
                    resource_id=el.get("resource-id", "") or "",
                    bounds=_parse_bounds(el.get("bounds", "")),
                    clickable=_to_bool(el.get("clickable")),
                    scrollable=_to_bool(el.get("scrollable")),
                    checkable=_to_bool(el.get("checkable")),
                    checked=_to_bool(el.get("checked")),
                    editable="EditText" in cls,
                    enabled=_to_bool(el.get("enabled")) if el.get("enabled") is not None else True,
                    depth=depth,
                )
            )
            next_id += 1
            child_depth = depth + 1
        for child in el:
            walk(child, child_depth)

    walk(root, 0)
    return UiTree(nodes=nodes)
