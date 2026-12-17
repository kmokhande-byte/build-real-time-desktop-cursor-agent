"""Pruned accessibility tree (AT-SPI2 on Linux, UI Automation on Windows) with bounding boxes."""

from __future__ import annotations

import ctypes
import logging
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from .input_control import Monitor
from .native_bridge import NativeClient, NativeError

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1

# AtspiStateType values from atspi-constants.h.
ATSPI_STATE_ENABLED = 8
ATSPI_STATE_FOCUSED = 12
ATSPI_STATE_SHOWING = 25
ATSPI_COORD_TYPE_SCREEN = 0

WindowBounds = tuple[int, int, int, int]  # x, y, width, height


class AccessibilityUnavailableError(RuntimeError):
    """No accessibility provider could read the desktop tree."""


@dataclass(frozen=True, slots=True)
class RawNode:
    role: str
    name: str = ""
    bounds: WindowBounds | None = None
    enabled: bool = True
    focused: bool = False
    showing: bool | None = None
    children: tuple[RawNode, ...] = ()


@dataclass(frozen=True, slots=True)
class RawTree:
    source: str
    roots: tuple[RawNode, ...] = ()
    app: str = ""
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class TreeLimits:
    max_nodes: int = 120
    max_depth: int = 12
    max_name_chars: int = 80
    min_width: int = 1
    min_height: int = 1


class AccessibilityProvider(Protocol):
    source: str

    def read(self) -> RawTree: ...


CONTEXT_ROLES = frozenset({"window", "frame", "dialog", "alert", "file chooser", "document"})
INTERACTIVE_ROLES = frozenset(
    {
        "button",
        "push button",
        "toggle button",
        "toggle_button",
        "check box",
        "check_box",
        "radio button",
        "radio_button",
        "combo box",
        "combo_box",
        "text",
        "entry",
        "edit",
        "password text",
        "password_text",
        "text entry",
        "search box",
        "search_box",
        "link",
        "menu item",
        "menu_item",
        "check menu item",
        "radio menu item",
        "page tab",
        "tab",
        "tab item",
        "tab_item",
        "list item",
        "list_item",
        "tree item",
        "tree_item",
        "slider",
        "spin button",
        "spin_button",
        "switch",
        "toggle",
        "menu",
        "menu bar",
        "menu_bar",
        "tab list",
        "tab_list",
        "tool bar",
        "tool_bar",
        "table",
        "cell",
        "tree",
        "list",
        "scroll bar",
        "image",
    }
)
TEXT_ROLES = frozenset({"label", "heading", "paragraph", "status bar", "static", "tool tip", "tooltip"})
DROP_ROLES = frozenset(
    {
        "panel",
        "filler",
        "grouping",
        "group",
        "section",
        "unknown",
        "redundant object",
        "layered pane",
        "viewport",
        "scroll pane",
        "root pane",
        "internal frame",
        "desktop frame",
        "desktop_frame",
        "desktop",
        "separator",
        "split pane",
        "application",
    }
)

_WHITESPACE = re.compile(r"\s+")


def _normalize_role(role: str) -> str:
    return role.strip().lower().replace("-", "_")


def _clean_name(name: str, limit: int) -> str:
    cleaned = _WHITESPACE.sub(" ", name).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(limit - 3, 0)] + "..."


def _intersect(bounds: WindowBounds, monitor: Monitor) -> WindowBounds | None:
    x, y, w, h = bounds
    left = max(x, monitor.left)
    top = max(y, monitor.top)
    right = min(x + w, monitor.left + monitor.width)
    bottom = min(y + h, monitor.top + monitor.height)
    if right <= left or bottom <= top:
        return None
    return left, top, right - left, bottom - top


def prune_tree(tree: RawTree, *, monitor: Monitor | None = None, limits: TreeLimits | None = None) -> dict[str, Any]:
    limits = limits or TreeLimits()
    nodes: list[dict[str, Any]] = []
    truncated = bool(tree.truncated)
    window_info: dict[str, Any] = {}

    def visit(node: RawNode, depth: int, parent_id: int | None, app_name: str, root: bool = False) -> None:
        nonlocal truncated, window_info
        if len(nodes) >= limits.max_nodes:
            truncated = True
            return
        if depth > limits.max_depth:
            truncated = True
            return
        role = _normalize_role(node.role)
        name = _clean_name(node.name, limits.max_name_chars)
        bounds = node.bounds
        if bounds is not None and monitor is not None:
            bounds = _intersect(bounds, monitor)
        if bounds is not None:
            bx, by, bw, bh = bounds
            if bw < limits.min_width or bh < limits.min_height:
                bounds = None
        showing = node.showing is not False

        keep = False
        if showing and bounds is not None:
            if role in INTERACTIVE_ROLES:
                keep = True
            elif role in CONTEXT_ROLES and (name or role in {"window", "frame", "dialog", "alert", "file chooser"}):
                keep = True
            elif role in TEXT_ROLES and name:
                keep = True

        kept_id = parent_id
        if keep:
            kept_id = len(nodes) + 1
            bx, by, bw, bh = bounds  # type: ignore[misc]
            center_x = bx + bw // 2
            center_y = by + bh // 2
            entry: dict[str, Any] = {
                "id": kept_id,
                "role": role,
                "name": name,
                "bounds": {"x": bx, "y": by, "width": bw, "height": bh},
                "center": {"x": center_x, "y": center_y},
                "enabled": bool(node.enabled),
                "focused": bool(node.focused),
                "depth": depth if parent_id is None else depth,
            }
            if parent_id is not None:
                entry["parent"] = parent_id
            if monitor is not None and monitor.width > 0 and monitor.height > 0:
                norm_x = round(((center_x - monitor.left) / monitor.width) * 1000)
                norm_y = round(((center_y - monitor.top) / monitor.height) * 1000)
                entry["normalized"] = {
                    "x": max(0, min(1000, int(norm_x))),
                    "y": max(0, min(1000, int(norm_y))),
                }
            nodes.append(entry)
            if not window_info and role in {"window", "frame", "dialog", "alert", "file chooser"}:
                window_info = {
                    "title": name,
                    "app": app_name,
                    "bounds": {"x": bx, "y": by, "width": bw, "height": bh},
                }
            if len(nodes) >= limits.max_nodes:
                truncated = True

        for child in node.children:
            visit(child, depth + 1, kept_id, app_name)

    for root_node in tree.roots:
        root_role = _normalize_role(root_node.role)
        app_name = tree.app or (root_node.name if root_role == "application" else "")
        visit(root_node, 0, None, app_name, root=True)
        if len(nodes) >= limits.max_nodes:
            truncated = True
            break

    if not window_info:
        if tree.roots:
            first = tree.roots[0]
            window_info = {"title": tree.app or first.name, "app": tree.app}
        else:
            window_info = {"title": "", "app": tree.app}

    return {
        "schema_version": SCHEMA_VERSION,
        "source": tree.source,
        "window": window_info,
        "node_count": len(nodes),
        "truncated": truncated,
        "nodes": nodes,
    }


# --- Linux AT-SPI2 provider ---------------------------------------------------------------


class _AtspiRect(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
    ]


class AtspiProvider:
    """Reads the AT-SPI2 tree through libatspi (ctypes; no PyGObject needed)."""

    source = "atspi"
    MAX_RAW_NODES = 400
    MAX_CHILDREN_PER_NODE = 60
    MAX_RAW_DEPTH = 12

    def __init__(self) -> None:
        self._loaded = False
        self._error: str | None = None
        self._atspi: Any = None
        self._glib: Any = None
        self._gobject: Any = None

    def _load(self) -> bool:
        if self._loaded:
            return self._error is None
        self._loaded = True
        try:
            atspi = ctypes.CDLL("libatspi.so.0")
            glib = ctypes.CDLL("libglib-2.0.so.0")
            gobject = ctypes.CDLL("libgobject-2.0.so.0")
        except OSError as exc:
            self._error = f"libatspi is not installed ({exc})"
            return False
        atspi.atspi_get_desktop.argtypes = [ctypes.c_int]
        atspi.atspi_get_desktop.restype = ctypes.c_void_p
        atspi.atspi_accessible_get_child_count.argtypes = [ctypes.c_void_p]
        atspi.atspi_accessible_get_child_count.restype = ctypes.c_int
        atspi.atspi_accessible_get_child_at_index.argtypes = [ctypes.c_void_p, ctypes.c_int]
        atspi.atspi_accessible_get_child_at_index.restype = ctypes.c_void_p
        atspi.atspi_accessible_get_name.argtypes = [ctypes.c_void_p]
        atspi.atspi_accessible_get_name.restype = ctypes.c_void_p
        atspi.atspi_accessible_get_role_name.argtypes = [ctypes.c_void_p]
        atspi.atspi_accessible_get_role_name.restype = ctypes.c_void_p
        atspi.atspi_accessible_get_component_iface.argtypes = [ctypes.c_void_p]
        atspi.atspi_accessible_get_component_iface.restype = ctypes.c_void_p
        atspi.atspi_accessible_get_state_set.argtypes = [ctypes.c_void_p]
        atspi.atspi_accessible_get_state_set.restype = ctypes.c_void_p
        atspi.atspi_component_get_extents.argtypes = [ctypes.c_void_p, ctypes.c_int]
        atspi.atspi_component_get_extents.restype = ctypes.c_void_p
        atspi.atspi_state_set_contains.argtypes = [ctypes.c_void_p, ctypes.c_int]
        atspi.atspi_state_set_contains.restype = ctypes.c_int
        glib.g_free.argtypes = [ctypes.c_void_p]
        glib.g_free.restype = None
        gobject.g_object_unref.argtypes = [ctypes.c_void_p]
        gobject.g_object_unref.restype = None
        self._atspi = atspi
        self._glib = glib
        self._gobject = gobject
        return True

    def _take_string(self, pointer: int | None) -> str:
        if not pointer:
            return ""
        try:
            value = ctypes.string_at(pointer).decode("utf-8", errors="replace")
        finally:
            self._glib.g_free(pointer)
        return value

    def _extents(self, accessible: int) -> WindowBounds | None:
        component = self._atspi.atspi_accessible_get_component_iface(accessible)
        if not component:
            return None
        rect_pointer = self._atspi.atspi_component_get_extents(component, ATSPI_COORD_TYPE_SCREEN)
        if not rect_pointer:
            return None
        try:
            rect = _AtspiRect.from_address(rect_pointer)
            bounds = (int(rect.x), int(rect.y), int(rect.width), int(rect.height))
        finally:
            self._glib.g_free(rect_pointer)
        return bounds

    def _state(self, accessible: int, state: int) -> bool:
        state_set = self._atspi.atspi_accessible_get_state_set(accessible)
        if not state_set:
            return False
        try:
            return bool(self._atspi.atspi_state_set_contains(state_set, state))
        finally:
            self._gobject.g_object_unref(state_set)

    def _read_node(self, accessible: int, depth: int, counter: list[int]) -> RawNode | None:
        if counter[0] >= self.MAX_RAW_NODES:
            return None
        counter[0] += 1
        role = self._take_string(self._atspi.atspi_accessible_get_role_name(accessible)) or "unknown"
        name = self._take_string(self._atspi.atspi_accessible_get_name(accessible))
        showing = self._state(accessible, ATSPI_STATE_SHOWING)
        enabled = self._state(accessible, ATSPI_STATE_ENABLED)
        focused = self._state(accessible, ATSPI_STATE_FOCUSED)
        bounds = self._extents(accessible)
        children: list[RawNode] = []
        if depth < self.MAX_RAW_DEPTH and counter[0] < self.MAX_RAW_NODES:
            try:
                child_count = int(self._atspi.atspi_accessible_get_child_count(accessible))
            except Exception:
                child_count = 0
            for index in range(min(child_count, self.MAX_CHILDREN_PER_NODE)):
                if counter[0] >= self.MAX_RAW_NODES:
                    break
                child = self._atspi.atspi_accessible_get_child_at_index(accessible, index)
                if not child:
                    continue
                try:
                    child_node = self._read_node(child, depth + 1, counter)
                finally:
                    self._gobject.g_object_unref(child)
                if child_node is not None:
                    children.append(child_node)
        return RawNode(
            role=role,
            name=name,
            bounds=bounds,
            enabled=enabled,
            focused=focused,
            showing=showing,
            children=tuple(children),
        )

    def read(self) -> RawTree:
        if not self._load():
            raise AccessibilityUnavailableError(self._error or "AT-SPI2 library unavailable")
        try:
            desktop = self._atspi.atspi_get_desktop(0)
        except Exception as exc:
            raise AccessibilityUnavailableError(f"AT-SPI2 bus is unavailable ({exc})") from exc
        if not desktop:
            raise AccessibilityUnavailableError(
                "AT-SPI2 desktop is unavailable (is an accessibility bus running?)"
            )
        counter = [0]
        roots: list[RawNode] = []
        try:
            app_count = int(self._atspi.atspi_accessible_get_child_count(desktop))
        except Exception:
            app_count = 0
        for app_index in range(min(app_count, 32)):
            app = self._atspi.atspi_accessible_get_child_at_index(desktop, app_index)
            if not app:
                continue
            try:
                node = self._read_node(app, 0, counter)
            finally:
                self._gobject.g_object_unref(app)
            if node is not None and (node.children or node.name):
                roots.append(node)
            if counter[0] >= self.MAX_RAW_NODES:
                break
        return RawTree(
            source=self.source,
            roots=tuple(roots),
            truncated=counter[0] >= self.MAX_RAW_NODES,
        )


# --- Windows UI Automation provider (through the native helper) ----------------------------


def _raw_from_dict(payload: Mapping[str, Any]) -> RawNode:
    bounds_raw = payload.get("bounds")
    bounds: WindowBounds | None = None
    if isinstance(bounds_raw, Mapping):
        try:
            bounds = (
                int(bounds_raw.get("x", 0)),
                int(bounds_raw.get("y", 0)),
                int(bounds_raw.get("width", 0)),
                int(bounds_raw.get("height", 0)),
            )
        except (TypeError, ValueError):
            bounds = None
    children_raw = payload.get("children")
    children: list[RawNode] = []
    if isinstance(children_raw, list):
        for child in children_raw:
            if isinstance(child, Mapping):
                children.append(_raw_from_dict(child))
    return RawNode(
        role=str(payload.get("role") or "unknown"),
        name=str(payload.get("name") or ""),
        bounds=bounds,
        enabled=bool(payload.get("enabled", True)),
        focused=bool(payload.get("focused", False)),
        showing=bool(payload.get("showing", True)),
        children=tuple(children),
    )


class WindowsUiaProvider:
    source = "uia"

    def __init__(self, client: NativeClient | None = None) -> None:
        self._client = client or NativeClient()

    def read(self) -> RawTree:
        try:
            tree = self._client.tree()
        except NativeError as exc:
            raise AccessibilityUnavailableError(str(exc)) from exc
        root_payload = tree.get("root")
        root = _raw_from_dict(root_payload) if isinstance(root_payload, Mapping) else None
        return RawTree(
            source=self.source,
            roots=(root,) if root is not None else (),
            truncated=bool(tree.get("truncated", False)),
        )


class StaticTreeProvider:
    """Provider backed by a fixed RawTree (tests, fixtures, or cached trees)."""

    def __init__(self, tree: RawTree) -> None:
        self._tree = tree
        self.source = tree.source

    def read(self) -> RawTree:
        return self._tree


class NullProvider:
    source = "none"

    def read(self) -> RawTree:
        return RawTree(source="none")


def default_provider() -> AccessibilityProvider:
    if sys.platform.startswith("linux"):
        return AtspiProvider()
    if sys.platform.startswith("win"):
        return WindowsUiaProvider()
    return NullProvider()


def read_accessibility_tree(
    monitor: Monitor | None = None,
    *,
    provider: AccessibilityProvider | None = None,
    limits: TreeLimits | None = None,
) -> dict[str, Any]:
    active = provider or default_provider()
    try:
        tree = active.read()
    except AccessibilityUnavailableError as exc:
        return {
            "schema_version": SCHEMA_VERSION,
            "source": getattr(active, "source", "none"),
            "available": False,
            "error": str(exc),
            "window": {"title": "", "app": ""},
            "node_count": 0,
            "truncated": False,
            "nodes": [],
        }
    result = prune_tree(tree, monitor=monitor, limits=limits)
    result["available"] = True
    return result
