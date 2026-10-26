from __future__ import annotations

from lxml import etree

from visionagent.core.models import Rect, UiNode, UiTree

_BOUNDS_RE = None

# Class-name suffixes uiautomator/Android widgets commonly use, mapped to a
# friendly role. Checked by substring so compat/vendor variants
# (AppCompatButton, MaterialButton, SwitchCompat, ...) still match.
_ROLE_BY_CLASS_FRAGMENT: list[tuple[str, str]] = [
    ("FloatingActionButton", "button"),
    ("ImageButton", "image-button"),
    ("Button", "button"),
    ("SwitchCompat", "switch"),
    ("Switch", "switch"),
    ("CheckBox", "checkbox"),
    ("RadioButton", "radio"),
    ("AutoCompleteTextView", "text-field"),
    ("EditText", "text-field"),
    ("TextView", "text"),
    ("ImageView", "image"),
    ("RecyclerView", "list"),
    ("ListView", "list"),
    ("GridView", "list"),
    ("ViewPager", "list"),
    ("HorizontalScrollView", "list"),
    ("ScrollView", "list"),
    ("Spinner", "select"),
    ("SeekBar", "slider"),
    ("TabItem", "tab"),
    ("Tab", "tab"),
    ("Chip", "chip"),
    ("CardView", "card"),
    ("Toolbar", "toolbar"),
]

# Classes worth keeping through compaction even with no clickable/scrollable/
# checkable flag and no text/content-desc -- custom widgets on
# Compose/Flutter/canvas surfaces routinely leave these flags unset.
_PRESUMED_INTERACTIVE_FRAGMENTS = (
    "Button",
    "ImageView",
    "Switch",
    "CheckBox",
    "RadioButton",
    "Chip",
    "Tab",
    "Spinner",
    "SeekBar",
)

# Pure-layout class suffixes -- a resource-id alone doesn't make these
# significant, since almost every layout container carries one for
# findViewById. Custom widget classes (which may also end in "View") are not
# excluded, since that's exactly the flagless-custom-widget case worth
# surfacing.
_LAYOUT_FRAGMENTS = ("Layout", "ViewGroup", "Group", "Container")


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


def _role_for(cls: str, *, clickable: bool, checkable: bool, scrollable: bool, editable: bool) -> str:
    for fragment, role in _ROLE_BY_CLASS_FRAGMENT:
        if fragment in cls:
            return role
    if editable:
        return "text-field"
    if checkable:
        return "checkbox"
    if scrollable:
        return "list"
    if clickable:
        return "button"
    return "view"


def _is_significant(el: etree._Element) -> bool:
    """Interactive nodes, or nodes carrying a label, survive compaction.
    Pure layout wrappers (no text/desc/id and non-interactive) are dropped."""
    if _to_bool(el.get("clickable")) or _to_bool(el.get("scrollable")):
        return True
    if _to_bool(el.get("checkable")) or _to_bool(el.get("long-clickable")):
        return True
    cls = el.get("class", "") or ""
    if "EditText" in cls:
        return True
    if any(fragment in cls for fragment in _PRESUMED_INTERACTIVE_FRAGMENTS):
        return True
    if el.get("text") or el.get("content-desc"):
        return True
    return bool(el.get("resource-id")) and not any(fragment in cls for fragment in _LAYOUT_FRAGMENTS)


def _descendant_bounds_union(el: etree._Element) -> Rect | None:
    """Union of every descendant node's raw bounds, regardless of
    significance. uiautomator reports true rendered rects, so a row clipped
    mid-item at a container's edge -- the signature of a partially-scrolled
    list -- shows up as a descendant bound that overflows the container."""
    union: Rect | None = None
    for child in el.iter("node"):
        if child is el:
            continue
        raw = child.get("bounds")
        if not raw:
            continue
        rect = _parse_bounds(raw)
        if rect.left >= rect.right or rect.top >= rect.bottom:
            continue  # degenerate (hidden/zero-size) bounds
        if union is None:
            union = rect
        else:
            union = Rect(
                left=min(union.left, rect.left),
                top=min(union.top, rect.top),
                right=max(union.right, rect.right),
                bottom=max(union.bottom, rect.bottom),
            )
    return union


def parse_hierarchy(xml: str) -> UiTree:
    """Parses a raw `uiautomator dump` XML string into a compacted UiTree.

    Layout-only wrappers are collapsed out; a surviving node's `depth` counts only
    *surviving* ancestors, so rendered indentation stays compact and meaningful
    instead of reflecting the much deeper raw XML nesting.
    """
    root = etree.fromstring(xml.encode("utf-8"))
    nodes: list[UiNode] = []
    next_id = 1

    def walk(el: etree._Element, depth: int, parent_id: int | None) -> None:
        nonlocal next_id
        child_depth = depth
        child_parent_id = parent_id
        if el.tag == "node" and _is_significant(el):
            cls = el.get("class", "") or "android.view.View"
            bounds = _parse_bounds(el.get("bounds", ""))
            clickable = _to_bool(el.get("clickable"))
            scrollable = _to_bool(el.get("scrollable"))
            checkable = _to_bool(el.get("checkable"))
            editable = "EditText" in cls

            content_above = content_below = content_left = content_right = False
            if scrollable:
                union = _descendant_bounds_union(el)
                if union is not None:
                    content_above = union.top < bounds.top
                    content_below = union.bottom > bounds.bottom
                    content_left = union.left < bounds.left
                    content_right = union.right > bounds.right

            this_id = next_id
            nodes.append(
                UiNode(
                    element_id=this_id,
                    class_name=cls,
                    text=el.get("text", "") or "",
                    content_desc=el.get("content-desc", "") or "",
                    resource_id=el.get("resource-id", "") or "",
                    bounds=bounds,
                    clickable=clickable,
                    scrollable=scrollable,
                    checkable=checkable,
                    checked=_to_bool(el.get("checked")),
                    editable=editable,
                    enabled=_to_bool(el.get("enabled")) if el.get("enabled") is not None else True,
                    depth=depth,
                    role=_role_for(cls, clickable=clickable, checkable=checkable, scrollable=scrollable, editable=editable),
                    parent_id=parent_id,
                    package=el.get("package", "") or "",
                    long_clickable=_to_bool(el.get("long-clickable")),
                    focusable=_to_bool(el.get("focusable")),
                    selected=_to_bool(el.get("selected")),
                    content_above=content_above,
                    content_below=content_below,
                    content_left=content_left,
                    content_right=content_right,
                )
            )
            next_id += 1
            child_depth = depth + 1
            child_parent_id = this_id
        for child in el:
            walk(child, child_depth, child_parent_id)

    walk(root, 0, None)
    return UiTree(nodes=nodes)
