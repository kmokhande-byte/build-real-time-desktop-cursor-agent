from __future__ import annotations

import ctypes

import pytest

from cursor_agent.accessibility import (
    AccessibilityUnavailableError,
    AtspiProvider,
    RawNode,
    RawTree,
    StaticTreeProvider,
    TreeLimits,
    WindowsUiaProvider,
    prune_tree,
    read_accessibility_tree,
)
from cursor_agent.input_control import Monitor


def _monitor() -> Monitor:
    return Monitor(index=1, left=0, top=0, width=1000, height=500, primary=True)


def _fixture_tree() -> RawTree:
    return RawTree(
        source="fixture",
        roots=(
            RawNode(
                role="application",
                name="editor",
                bounds=(0, 0, 1000, 500),
                children=(
                    RawNode(
                        role="frame",
                        name="Notes - Editor",
                        bounds=(0, 0, 1000, 500),
                        showing=True,
                        children=(
                            RawNode(
                                role="panel",
                                bounds=(0, 40, 1000, 460),
                                showing=True,
                                children=(
                                    RawNode(
                                        role="button",
                                        name="  Save   file ",
                                        bounds=(10, 50, 80, 30),
                                        enabled=True,
                                        focused=False,
                                        showing=True,
                                    ),
                                    RawNode(
                                        role="entry",
                                        name="Document text",
                                        bounds=(100, 50, 400, 30),
                                        focused=True,
                                        showing=True,
                                    ),
                                    RawNode(
                                        role="button",
                                        name="Hidden",
                                        bounds=(10, 100, 80, 30),
                                        showing=False,
                                    ),
                                    RawNode(
                                        role="button",
                                        name="Offscreen",
                                        bounds=(2000, 50, 80, 30),
                                        showing=True,
                                    ),
                                    RawNode(
                                        role="button",
                                        name="Zero size",
                                        bounds=(10, 10, 0, 0),
                                        showing=True,
                                    ),
                                    RawNode(
                                        role="label",
                                        name="   ",
                                        bounds=(10, 200, 100, 20),
                                        showing=True,
                                    ),
                                    RawNode(
                                        role="label",
                                        name="Status: " + "x" * 200,
                                        bounds=(10, 220, 100, 20),
                                        showing=True,
                                    ),
                                    RawNode(
                                        role="link",
                                        name="Help",
                                        bounds=(-50, 10, 200, 40),
                                        showing=True,
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )


def test_prune_tree_keeps_visible_interactive_nodes_with_boxes() -> None:
    result = prune_tree(_fixture_tree(), monitor=_monitor())
    assert result["schema_version"] == 1
    assert result["source"] == "fixture"
    assert result["truncated"] is False
    assert result["window"] == {
        "title": "Notes - Editor",
        "app": "editor",
        "bounds": {"x": 0, "y": 0, "width": 1000, "height": 500},
    }
    roles = [node["role"] for node in result["nodes"]]
    assert roles == ["frame", "button", "entry", "label", "link"]
    assert result["node_count"] == 5

    frame, button, entry, label, link = result["nodes"]
    assert frame["name"] == "Notes - Editor"
    assert frame["id"] == 1
    assert button["id"] == 2 and button["parent"] == 1
    assert button["name"] == "Save file"
    assert button["bounds"] == {"x": 10, "y": 50, "width": 80, "height": 30}
    assert button["center"] == {"x": 50, "y": 65}
    assert button["normalized"] == {"x": 50, "y": 130}
    assert entry["focused"] is True and entry["enabled"] is True
    # Link bounds are clamped to the monitor: x=-50..150 becomes 0..150.
    assert link["bounds"] == {"x": 0, "y": 10, "width": 150, "height": 40}
    # Long label names are truncated to the configured limit.
    assert len(label["name"]) <= 80
    assert label["name"].endswith("...")
    assert all("bounds" in node and "center" in node and "normalized" in node for node in result["nodes"])


def test_prune_tree_drops_hidden_zero_size_off_monitor_and_unnamed_labels() -> None:
    result = prune_tree(_fixture_tree(), monitor=_monitor())
    names = [node["name"] for node in result["nodes"]]
    assert "Hidden" not in names
    assert "Offscreen" not in names
    assert "Zero size" not in names
    assert len(names) == 5


def test_prune_tree_respects_node_and_depth_limits() -> None:
    limited = prune_tree(_fixture_tree(), monitor=_monitor(), limits=TreeLimits(max_nodes=2))
    assert limited["node_count"] == 2
    assert limited["truncated"] is True

    shallow = prune_tree(_fixture_tree(), monitor=_monitor(), limits=TreeLimits(max_depth=1))
    roles = [node["role"] for node in shallow["nodes"]]
    assert "frame" in roles
    assert "button" not in roles
    assert shallow["truncated"] is True


def test_read_accessibility_tree_with_static_provider() -> None:
    result = read_accessibility_tree(_monitor(), provider=StaticTreeProvider(_fixture_tree()))
    assert result["available"] is True
    assert result["source"] == "fixture"
    assert result["node_count"] == 5


def test_read_accessibility_tree_unavailable_provider() -> None:
    class BrokenProvider:
        source = "atspi"

        def read(self) -> RawTree:
            raise AccessibilityUnavailableError("no bus")

    result = read_accessibility_tree(_monitor(), provider=BrokenProvider())
    assert result["available"] is False
    assert result["error"] == "no bus"
    assert result["source"] == "atspi"
    assert result["nodes"] == []
    assert result["node_count"] == 0


def test_atspi_provider_reports_missing_library(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = AtspiProvider()

    def fail_cdll(name: str, *args: object, **kwargs: object) -> object:
        raise OSError(f"missing {name}")

    monkeypatch.setattr(ctypes, "CDLL", fail_cdll)
    with pytest.raises(AccessibilityUnavailableError) as excinfo:
        provider.read()
    assert "libatspi" in str(excinfo.value)


def test_windows_uia_provider_converts_native_tree() -> None:
    class FakeNative:
        def tree(self) -> dict[str, object]:
            return {
                "truncated": False,
                "root": {
                    "role": "window",
                    "name": "Calculator",
                    "bounds": {"x": 0, "y": 0, "width": 400, "height": 500},
                    "enabled": True,
                    "focused": True,
                    "children": [
                        {
                            "role": "button",
                            "name": "Seven",
                            "bounds": {"x": 10, "y": 100, "width": 80, "height": 60},
                            "enabled": True,
                            "focused": False,
                        }
                    ],
                },
            }

    provider = WindowsUiaProvider(FakeNative())  # type: ignore[arg-type]
    tree = provider.read()
    assert tree.source == "uia"
    assert len(tree.roots) == 1
    pruned = prune_tree(tree, monitor=Monitor(1, 0, 0, 400, 500, primary=True))
    assert [node["role"] for node in pruned["nodes"]] == ["window", "button"]
    assert pruned["nodes"][1]["name"] == "Seven"
    assert pruned["nodes"][1]["normalized"] == {"x": 125, "y": 260}
