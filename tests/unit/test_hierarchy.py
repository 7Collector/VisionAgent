from __future__ import annotations

from pathlib import Path

from visionagent.drivers.android.hierarchy import parse_hierarchy

FIXTURE = (Path(__file__).parent.parent / "fixtures" / "window_dump.xml").read_text()


def test_compaction_drops_pure_layout_wrappers_and_keeps_significant_nodes() -> None:
    tree = parse_hierarchy(FIXTURE)
    class_names = [n.class_name for n in tree.nodes]

    assert "android.widget.FrameLayout" not in class_names
    assert "android.widget.LinearLayout" not in class_names
    assert len(tree.nodes) == 6


def test_labeled_but_non_interactive_node_survives() -> None:
    tree = parse_hierarchy(FIXTURE)
    title = next(n for n in tree.nodes if n.text == "Welcome back")
    assert title.class_name == "android.widget.TextView"
    assert not title.clickable


def test_edit_text_marked_editable() -> None:
    tree = parse_hierarchy(FIXTURE)
    email = next(n for n in tree.nodes if n.resource_id == "com.example.app:id/email_field")
    assert email.editable
    assert email.class_name == "android.widget.EditText"


def test_button_marked_clickable_with_text() -> None:
    tree = parse_hierarchy(FIXTURE)
    button = next(n for n in tree.nodes if n.text == "Sign in")
    assert button.clickable
    assert button.bounds.left == 40
    assert button.bounds.top == 600
    assert button.bounds.right == 1040
    assert button.bounds.bottom == 700
    assert button.bounds.center == (540, 650)


def test_checkbox_marked_checkable() -> None:
    tree = parse_hierarchy(FIXTURE)
    checkbox = next(n for n in tree.nodes if n.resource_id == "com.example.app:id/remember_me")
    assert checkbox.checkable
    assert checkbox.clickable


def test_scrollable_list_marked() -> None:
    tree = parse_hierarchy(FIXTURE)
    listview = next(n for n in tree.nodes if n.resource_id == "com.example.app:id/list")
    assert listview.scrollable
    assert not listview.clickable


def test_element_ids_are_stable_document_order_and_unique() -> None:
    tree = parse_hierarchy(FIXTURE)
    ids = [n.element_id for n in tree.nodes]
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)


def test_find_by_element_id() -> None:
    tree = parse_hierarchy(FIXTURE)
    first = tree.nodes[0]
    assert tree.find(first.element_id) is first
    assert tree.find(-1) is None


def test_render_includes_flags_and_labels() -> None:
    tree = parse_hierarchy(FIXTURE)
    rendered = tree.render()
    assert "Sign in" in rendered
    assert "(C)" in rendered  # clickable flag on the button
    assert "(S)" in rendered  # scrollable flag on the list


def test_digest_is_stable_for_identical_trees_and_changes_on_edit() -> None:
    tree_a = parse_hierarchy(FIXTURE)
    tree_b = parse_hierarchy(FIXTURE)
    assert tree_a.digest() == tree_b.digest()

    mutated = FIXTURE.replace("Welcome back", "Welcome back!")
    tree_c = parse_hierarchy(mutated)
    assert tree_c.digest() != tree_a.digest()
