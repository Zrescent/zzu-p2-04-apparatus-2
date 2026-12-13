#!/usr/bin/env python3
"""Deterministic renderer for source-grounded apparatus and route diagrams.

Scientific content is supplied in a normalized JSON specification. This script
validates that content, calculates topology, writes editable SVG, exports real
PNG/PDF when CairoSVG is available, and preserves the case output contract.
"""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
import traceback
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

VERSION = "1.0.0"
ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
FLOW_STYLE = {
    "material": {"color": "#2563eb", "dash": "", "label": "物料流 Material"},
    "signal": {"color": "#d97706", "dash": "9 6", "label": "信号流 Signal"},
    "sequence": {"color": "#4b5563", "dash": "2 6", "label": "先后关系 Sequence"},
}
REQUIRED_LAYERS = [
    "layer-background",
    "layer-sequence",
    "layer-material-flow",
    "layer-signal-flow",
    "layer-components",
    "layer-annotations",
    "layer-legend",
]
GENERATED_ROOT_FILES = [
    "apparatus_route.svg", "apparatus_route.png", "apparatus_route.pdf",
    "normalized_spec.json", "correspondence.csv", "topology.json",
    "source_inventory.json", "validation.json", "change_log.json",
    "export_checks.json", "result.json",
]
GENERATED_ORIGINAL_FILES = [
    "apparatus_route.svg", "apparatus_route.png", "apparatus_route.pdf", "normalized_spec.json",
]


def clear_previous_generated_files(output: Path) -> None:
    """Prevent failed reruns from registering stale artifacts; never clear unrelated files."""
    for name in GENERATED_ROOT_FILES:
        (output / name).unlink(missing_ok=True)
    for name in GENERATED_ORIGINAL_FILES:
        (output / "original" / name).unlink(missing_ok=True)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8-sig") as handle:
        return json.load(handle)


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def issue(code: str, message: str, object_ids: Iterable[str] = ()) -> dict[str, Any]:
    return {"code": code, "message": message, "object_ids": list(object_ids)}


def build_inventory(materials: Path, case_path: Path, task_path: Path) -> dict[str, Any]:
    root = materials.resolve()
    records: list[dict[str, Any]] = []
    files: list[Path] = []
    if root.is_dir():
        files.extend(p for p in root.rglob("*") if p.is_file() and not p.is_symlink())
    elif root.is_file() and not root.is_symlink():
        files.append(root)
    for extra in (case_path, task_path):
        if extra.is_file() and extra not in files and not extra.is_symlink():
            files.append(extra)
    for path in sorted(set(files), key=lambda p: str(p).lower()):
        resolved = path.resolve()
        try:
            relative = resolved.relative_to(root if root.is_dir() else root.parent).as_posix()
        except ValueError:
            relative = resolved.as_posix()
        record: dict[str, Any] = {
            "path": relative,
            "absolute_path": str(resolved),
            "bytes": resolved.stat().st_size,
            "sha256": sha256_file(resolved),
            "suffix": resolved.suffix.lower(),
            "status": "inventoried",
        }
        if resolved.suffix.lower() in {".json", ".md", ".txt", ".csv", ".yaml", ".yml", ".svg", ".html"}:
            try:
                resolved.read_text(encoding="utf-8-sig")
                record["text_read"] = True
            except UnicodeError:
                record["text_read"] = False
                record["status"] = "non_utf8_text"
        else:
            record["text_read"] = False
            record["status"] = "binary_or_external_parser_required"
        records.append(record)
    return {
        "materials_root": str(root),
        "generated_at": utc_now(),
        "file_count": len(records),
        "files": records,
        "note": "Inventory establishes file identity; scientific extraction remains source-grounded in the normalized specification.",
    }


def validate_source(
    source: Any, object_id: str, source_paths: set[str], errors: list[dict[str, Any]]
) -> None:
    if not isinstance(source, dict):
        errors.append(issue("missing_source", "Source must be an object.", [object_id]))
        return
    path = source.get("path")
    locator = source.get("locator")
    if not isinstance(path, str) or not path.strip():
        errors.append(issue("missing_source_path", "Source path is required.", [object_id]))
    elif path not in source_paths and Path(path).as_posix() not in source_paths:
        errors.append(
            issue(
                "source_not_inventoried",
                f"Source path is not present in the actual input inventory: {path}",
                [object_id],
            )
        )
    if not isinstance(locator, str) or not locator.strip():
        errors.append(issue("missing_source_locator", "Source locator is required.", [object_id]))


def validate_spec(spec: Any, source_paths: set[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    if not isinstance(spec, dict):
        return [issue("invalid_spec", "Normalized specification must be a JSON object.")], warnings
    if spec.get("schema_version") != "1.0":
        errors.append(issue("unsupported_schema", "schema_version must be '1.0'."))
    if not isinstance(spec.get("title"), str) or not spec.get("title", "").strip():
        errors.append(issue("missing_title", "A non-empty title is required."))
    canvas = spec.get("canvas", {})
    if not isinstance(canvas, dict):
        errors.append(issue("invalid_canvas", "canvas must be an object."))
    else:
        for field, minimum, maximum in (("width", 800, 5000), ("height", 600, 4000)):
            value = canvas.get(field, 1400 if field == "width" else 900)
            if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
                errors.append(issue("invalid_canvas_dimension", f"Canvas {field} must be an integer from {minimum} to {maximum}."))
    components = spec.get("components")
    connections = spec.get("connections")
    steps = spec.get("steps")
    if not isinstance(components, list) or not components:
        errors.append(issue("missing_components", "At least one component is required."))
        components = components if isinstance(components, list) else []
    if not isinstance(connections, list):
        errors.append(issue("invalid_connections", "connections must be an array."))
        connections = []
    if not isinstance(steps, list):
        errors.append(issue("invalid_steps", "steps must be an array."))
        steps = []

    seen_ids: dict[str, str] = {}
    component_map: dict[str, dict[str, Any]] = {}
    port_map: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    numbers: dict[str, str] = {}

    def register_id(value: Any, kind: str) -> str | None:
        if not isinstance(value, str) or not ID_RE.fullmatch(value):
            errors.append(issue("invalid_id", f"Invalid {kind} ID: {value!r}."))
            return None
        if value in seen_ids:
            errors.append(
                issue(
                    "duplicate_id",
                    f"ID {value} is shared by {seen_ids[value]} and {kind}; IDs must be globally unique.",
                    [value],
                )
            )
        else:
            seen_ids[value] = kind
        return value

    for index, component in enumerate(components):
        fallback = f"component[{index}]"
        if not isinstance(component, dict):
            errors.append(issue("invalid_component", "Component must be an object.", [fallback]))
            continue
        cid = register_id(component.get("id"), "component") or fallback
        component_map[cid] = component
        for field in ("label", "number"):
            if not isinstance(component.get(field), str) or not component.get(field, "").strip():
                errors.append(issue(f"missing_{field}", f"Component {cid} needs {field}.", [cid]))
        number = component.get("number")
        if isinstance(number, str) and number:
            if number in numbers:
                errors.append(
                    issue("duplicate_number", f"Component number {number} is duplicated.", [numbers[number], cid])
                )
            else:
                numbers[number] = cid
        quantity = component.get("quantity")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
            errors.append(issue("invalid_quantity", f"Component {cid} quantity must be a positive integer.", [cid]))
        for field in ("x", "y", "width", "height"):
            if field in component and (isinstance(component[field], bool) or not isinstance(component[field], (int, float))):
                errors.append(issue("invalid_geometry_type", f"Component {cid} {field} must be numeric.", [cid]))
        validate_source(component.get("source"), cid, source_paths, errors)
        ports = component.get("ports")
        if not isinstance(ports, list):
            errors.append(issue("invalid_ports", f"Component {cid} ports must be an array.", [cid]))
            ports = []
        for pindex, port in enumerate(ports):
            pfallback = f"{cid}.port[{pindex}]"
            if not isinstance(port, dict):
                errors.append(issue("invalid_port", "Port must be an object.", [pfallback]))
                continue
            pid = register_id(port.get("id"), "port") or pfallback
            port_map[pid] = (cid, port)
            if not isinstance(port.get("label"), str) or not port.get("label", "").strip():
                errors.append(issue("missing_port_label", f"Port {pid} needs a label.", [pid]))
            if port.get("direction") not in {"in", "out", "inout", "unknown"}:
                errors.append(issue("invalid_port_direction", f"Port {pid} has invalid direction.", [pid]))
            if port.get("side") not in {"left", "right", "top", "bottom"}:
                errors.append(issue("invalid_port_side", f"Port {pid} has invalid side.", [pid]))
            offset = port.get("offset")
            if isinstance(offset, bool) or not isinstance(offset, (int, float)) or not 0.1 <= offset <= 0.9:
                errors.append(issue("invalid_port_offset", f"Port {pid} offset must be between 0.1 and 0.9.", [pid]))
            validate_source(port.get("source"), pid, source_paths, errors)

    connection_map: dict[str, dict[str, Any]] = {}
    used_ports: dict[str, list[str]] = defaultdict(list)
    endpoint_signatures: dict[tuple[str, ...], list[tuple[str, str]]] = defaultdict(list)
    for index, connection in enumerate(connections):
        fallback = f"connection[{index}]"
        if not isinstance(connection, dict):
            errors.append(issue("invalid_connection", "Connection must be an object.", [fallback]))
            continue
        nid = register_id(connection.get("id"), "connection") or fallback
        connection_map[nid] = connection
        flow_type = connection.get("type")
        if flow_type not in FLOW_STYLE:
            errors.append(issue("invalid_flow_type", f"Connection {nid} has invalid type.", [nid]))
        direction = connection.get("direction")
        if direction not in {"forward", "reverse", "bidirectional", "undirected"}:
            errors.append(issue("invalid_direction", f"Connection {nid} has invalid direction.", [nid]))
        validate_source(connection.get("source"), nid, source_paths, errors)
        endpoint_ports: list[str] = []
        for endpoint_name in ("from", "to"):
            endpoint = connection.get(endpoint_name)
            eid = f"{nid}.{endpoint_name}"
            if not isinstance(endpoint, dict):
                errors.append(issue("invalid_endpoint", f"Endpoint {eid} must be an object.", [nid]))
                continue
            cid = endpoint.get("component")
            if cid not in component_map:
                errors.append(issue("unknown_component", f"Endpoint {eid} references unknown component {cid!r}.", [nid]))
            pid = endpoint.get("port")
            if flow_type in {"material", "signal"} and not pid:
                errors.append(issue("missing_endpoint_port", f"{flow_type} connection {nid} requires explicit ports.", [nid]))
            if pid:
                if pid not in port_map:
                    errors.append(issue("unknown_port", f"Endpoint {eid} references unknown port {pid!r}.", [nid]))
                elif cid != port_map[pid][0]:
                    errors.append(issue("port_component_mismatch", f"Port {pid} does not belong to component {cid!r}.", [nid, pid]))
                else:
                    used_ports[pid].append(nid)
                    endpoint_ports.append(pid)
        if len(endpoint_ports) == 2:
            first, second = endpoint_ports
            key = tuple(sorted(endpoint_ports))
            if direction in {"bidirectional", "undirected"}:
                canonical_direction = str(direction)
            else:
                upstream, downstream = (first, second) if direction == "forward" else (second, first)
                canonical_direction = f"{upstream}->{downstream}"
            endpoint_signatures[key].append((nid, canonical_direction))
        if connection.get("from") == connection.get("to"):
            warnings.append(issue("self_connection", f"Connection {nid} is a self-loop; verify that it is intentional.", [nid]))

    for endpoints in endpoint_signatures.values():
        directions = {direction for _, direction in endpoints}
        if len(endpoints) > 1 and len(directions) > 1:
            warnings.append(
                issue(
                    "direction_conflict",
                    "The same two ports have inconsistent declared directions; sources require review.",
                    [nid for nid, _ in endpoints],
                )
            )

    for pid, (cid, port) in port_map.items():
        if pid not in used_ports:
            warnings.append(issue("dangling_port", f"Port {pid} on {cid} is not connected; it was left disconnected.", [pid, cid]))
    for nid, connection in connection_map.items():
        if connection.get("type") not in {"material", "signal"}:
            continue
        direction = connection.get("direction")
        for endpoint_name, expected in (("from", "out"), ("to", "in")):
            endpoint = connection.get(endpoint_name, {})
            pid = endpoint.get("port") if isinstance(endpoint, dict) else None
            if pid not in port_map:
                continue
            actual = port_map[pid][1].get("direction")
            effective = expected
            if direction == "reverse":
                effective = "in" if expected == "out" else "out"
            if direction in {"forward", "reverse"} and actual not in {effective, "inout", "unknown"}:
                warnings.append(
                    issue(
                        "port_direction_mismatch",
                        f"Connection {nid} direction is inconsistent with declared {pid} port direction {actual!r}.",
                        [nid, pid],
                    )
                )
        if direction == "bidirectional":
            for endpoint_name in ("from", "to"):
                endpoint = connection.get(endpoint_name, {})
                pid = endpoint.get("port") if isinstance(endpoint, dict) else None
                if pid in port_map and port_map[pid][1].get("direction") not in {"inout", "unknown"}:
                    warnings.append(issue("bidirectional_port_mismatch", f"Bidirectional connection {nid} uses single-direction port {pid}; confirm the source or revise the port declaration.", [nid, pid]))
        if direction == "undirected":
            warnings.append(issue("undirected_connection", f"Connection {nid} has no evidenced direction; no arrow was added.", [nid]))

    step_orders: dict[int, str] = {}
    referenced_components: set[str] = set()
    referenced_connections: set[str] = set()
    for index, step in enumerate(steps):
        fallback = f"step[{index}]"
        if not isinstance(step, dict):
            errors.append(issue("invalid_step", "Step must be an object.", [fallback]))
            continue
        sid = register_id(step.get("id"), "step") or fallback
        order = step.get("order")
        if isinstance(order, bool) or not isinstance(order, int) or order < 1:
            errors.append(issue("invalid_step_order", f"Step {sid} order must be a positive integer.", [sid]))
        elif order in step_orders:
            errors.append(issue("duplicate_step_order", f"Step order {order} is duplicated.", [step_orders[order], sid]))
        else:
            step_orders[order] = sid
        if not isinstance(step.get("label"), str) or not step.get("label", "").strip():
            errors.append(issue("missing_step_label", f"Step {sid} needs a label.", [sid]))
        validate_source(step.get("source"), sid, source_paths, errors)
        for field, mapping, refs in (
            ("component_ids", component_map, referenced_components),
            ("connection_ids", connection_map, referenced_connections),
        ):
            values = step.get(field)
            if not isinstance(values, list):
                errors.append(issue("invalid_step_references", f"Step {sid} {field} must be an array.", [sid]))
                continue
            if not all(isinstance(value, str) for value in values):
                errors.append(issue("invalid_step_reference_type", f"Step {sid} {field} must contain only string IDs.", [sid]))
                continue
            if len(values) != len(set(values)):
                errors.append(issue("duplicate_step_reference", f"Step {sid} repeats an ID in {field}.", [sid]))
            for ref in values:
                if ref not in mapping:
                    errors.append(issue("unknown_step_reference", f"Step {sid} references unknown {field[:-4]} {ref!r}.", [sid]))
                else:
                    refs.add(ref)
        step_components = {value for value in step.get("component_ids", []) if isinstance(value, str)}
        for nid in step.get("connection_ids", []) if isinstance(step.get("connection_ids"), list) else []:
            if nid in connection_map and all(isinstance(connection_map[nid].get(name), dict) for name in ("from", "to")):
                endpoint_components = {connection_map[nid]["from"].get("component"), connection_map[nid]["to"].get("component")}
                if not endpoint_components.issubset(step_components):
                    errors.append(issue("step_component_coverage", f"Step {sid} references {nid} but omits one or both endpoint components.", [sid, nid]))
    if step_orders and sorted(step_orders) != list(range(1, len(step_orders) + 1)):
        warnings.append(issue("nonconsecutive_step_order", "Step order is not consecutive from 1; confirm the given numbering.", list(step_orders.values())))
    for cid in component_map:
        if cid not in referenced_components:
            warnings.append(issue("component_without_step", f"Component {cid} is not referenced by any step.", [cid]))
    if steps:
        for nid in connection_map:
            if nid not in referenced_connections:
                warnings.append(issue("connection_without_step", f"Connection {nid} is not referenced by any step.", [nid]))
    return errors, warnings


def assign_layout(input_spec: dict[str, Any]) -> dict[str, Any]:
    spec = copy.deepcopy(input_spec)
    canvas = spec.setdefault("canvas", {})
    width = int(canvas.get("width", 1400))
    height = int(canvas.get("height", 900))
    components = spec["components"]
    columns = max(1, min(5, (width - 120) // 230))
    for index, component in enumerate(components):
        component.setdefault("x", 70 + (index % columns) * 230)
        component.setdefault("y", 150 + (index // columns) * 190)
        component.setdefault("width", 180)
        component.setdefault("height", 112)
    rows = math.ceil(len(components) / columns)
    step_rows = math.ceil(len(spec.get("steps", [])) / 2)
    required_height = 150 + rows * 190 + max(120, step_rows * 42 + 90)
    height = max(height, required_height)
    canvas["width"] = width
    canvas["height"] = height
    return spec


def validate_layout(spec: dict[str, Any]) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    width = spec["canvas"]["width"]
    height = spec["canvas"]["height"]
    boxes: list[tuple[str, float, float, float, float]] = []
    for component in spec["components"]:
        cid = component["id"]
        x, y = component["x"], component["y"]
        w, h = component["width"], component["height"]
        if min(x, y, w, h) < 0 or w < 100 or h < 70:
            errors.append(issue("invalid_geometry", f"Component {cid} has invalid drawing geometry.", [cid]))
        if x + w > width or y + h > height - 100:
            errors.append(issue("component_out_of_canvas", f"Component {cid} exceeds the drawable canvas.", [cid]))
        max_chars = max(10, int((w - 28) / 8.2))
        label_lines = wrap_text(f'{component["number"]} · {component["label"]}', max_chars)
        available_lines = max(1, int((h - 55) / 19))
        if len(label_lines) > available_lines:
            errors.append(issue("component_label_overflow", f"Component {cid} label needs {len(label_lines)} lines but only {available_lines} fit; enlarge the box instead of truncating content.", [cid]))
        boxes.append((cid, x, y, w, h))
    for i, (aid, ax, ay, aw, ah) in enumerate(boxes):
        for bid, bx, by, bw, bh in boxes[i + 1 :]:
            overlap_w = min(ax + aw, bx + bw) - max(ax, bx)
            overlap_h = min(ay + ah, by + bh) - max(ay, by)
            if overlap_w > 0 and overlap_h > 0:
                errors.append(issue("component_overlap", f"Components {aid} and {bid} overlap.", [aid, bid]))
    step_column_width = (width - 140) / 2
    step_max_chars = max(20, int((step_column_width - 25) / 7.3))
    for step in spec.get("steps", []):
        lines_needed = len(wrap_text(f'{step["order"]}. [{step["id"]}] {step["label"]}', step_max_chars))
        if lines_needed > 2:
            errors.append(issue("step_label_overflow", f"Step {step['id']} needs {lines_needed} lines; use a wider canvas or a concise source-faithful label rather than truncating it.", [step["id"]]))
    return errors


def xml_escape(value: Any) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def fmt(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def point(x: float, y: float) -> tuple[float, float]:
    return (float(x), float(y))


def port_position(component: dict[str, Any], port: dict[str, Any]) -> tuple[tuple[float, float], tuple[float, float]]:
    x, y, w, h = component["x"], component["y"], component["width"], component["height"]
    side, offset = port["side"], port["offset"]
    if side == "left":
        return point(x, y + h * offset), (-1, 0)
    if side == "right":
        return point(x + w, y + h * offset), (1, 0)
    if side == "top":
        return point(x + w * offset, y), (0, -1)
    return point(x + w * offset, y + h), (0, 1)


def boundary_position(component: dict[str, Any], target: tuple[float, float]) -> tuple[tuple[float, float], tuple[float, float]]:
    cx, cy = component["x"] + component["width"] / 2, component["y"] + component["height"] / 2
    dx, dy = target[0] - cx, target[1] - cy
    if abs(dx) >= abs(dy):
        if dx >= 0:
            return point(component["x"] + component["width"], cy), (1, 0)
        return point(component["x"], cy), (-1, 0)
    if dy >= 0:
        return point(cx, component["y"] + component["height"]), (0, 1)
    return point(cx, component["y"]), (0, -1)


def dedupe_points(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    result: list[tuple[float, float]] = []
    for p in points:
        if not result or abs(p[0] - result[-1][0]) > 0.01 or abs(p[1] - result[-1][1]) > 0.01:
            result.append(p)
    return result


def calculate_routes(spec: dict[str, Any]) -> dict[str, list[tuple[float, float]]]:
    components = {c["id"]: c for c in spec["components"]}
    ports = {p["id"]: (c, p) for c in spec["components"] for p in c["ports"]}
    groups: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for connection in spec["connections"]:
        a, b = connection["from"]["component"], connection["to"]["component"]
        groups[(connection["type"], *sorted((a, b)))].append(connection["id"])
    group_index = {nid: (index, len(ids)) for ids in groups.values() for index, nid in enumerate(ids)}
    routes: dict[str, list[tuple[float, float]]] = {}
    for connection in spec["connections"]:
        from_component = components[connection["from"]["component"]]
        to_component = components[connection["to"]["component"]]
        from_pid, to_pid = connection["from"].get("port"), connection["to"].get("port")
        if from_pid:
            start, start_normal = port_position(from_component, ports[from_pid][1])
        else:
            target_center = (to_component["x"] + to_component["width"] / 2, to_component["y"] + to_component["height"] / 2)
            start, start_normal = boundary_position(from_component, target_center)
        if to_pid:
            end, end_normal = port_position(to_component, ports[to_pid][1])
        else:
            target_center = (from_component["x"] + from_component["width"] / 2, from_component["y"] + from_component["height"] / 2)
            end, end_normal = boundary_position(to_component, target_center)
        waypoints = [point(p["x"], p["y"]) for p in connection.get("waypoints", [])]
        if waypoints:
            route = [start, *waypoints, end]
        else:
            stub = 30
            s = point(start[0] + start_normal[0] * stub, start[1] + start_normal[1] * stub)
            e = point(end[0] + end_normal[0] * stub, end[1] + end_normal[1] * stub)
            index, count = group_index[connection["id"]]
            shift = (index - (count - 1) / 2) * 22
            if start_normal[0] and end_normal[0]:
                midx = (s[0] + e[0]) / 2 + shift
                route = [start, s, point(midx, s[1]), point(midx, e[1]), e, end]
            elif start_normal[1] and end_normal[1]:
                midy = (s[1] + e[1]) / 2 + shift
                route = [start, s, point(s[0], midy), point(e[0], midy), e, end]
            elif start_normal[0]:
                route = [start, s, point(e[0], s[1]), e, end]
            else:
                route = [start, s, point(s[0], e[1]), e, end]
        routes[connection["id"]] = dedupe_points(route)
    return routes


def cross(a: tuple[float, float], b: tuple[float, float]) -> float:
    return a[0] * b[1] - a[1] * b[0]


def subtract(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
    return (a[0] - b[0], a[1] - b[1])


def segment_contact(
    a: tuple[float, float], b: tuple[float, float], c: tuple[float, float], d: tuple[float, float]
) -> tuple[tuple[float, float], str] | None:
    """Return X crossing, T/endpoint touch, or positive-length collinear overlap."""
    r, s = subtract(b, a), subtract(d, c)
    denominator = cross(r, s)
    cma = subtract(c, a)
    epsilon = 1e-6
    if abs(denominator) < epsilon:
        if abs(cross(cma, r)) > epsilon:
            return None
        axis = 0 if abs(r[0]) >= abs(r[1]) else 1
        if abs(r[axis]) < epsilon:
            return None
        t0, t1 = cma[axis] / r[axis], subtract(d, a)[axis] / r[axis]
        low, high = max(0.0, min(t0, t1)), min(1.0, max(t0, t1))
        if high - low > epsilon:
            middle = (low + high) / 2
            return point(a[0] + middle * r[0], a[1] + middle * r[1]), "collinear_overlap"
        if abs(high - low) <= epsilon and low >= -epsilon and high <= 1 + epsilon:
            return point(a[0] + low * r[0], a[1] + low * r[1]), "endpoint_touch"
        return None
    t = cross(cma, s) / denominator
    u = cross(cma, r) / denominator
    if -epsilon <= t <= 1 + epsilon and -epsilon <= u <= 1 + epsilon:
        kind = "crossing" if epsilon < t < 1 - epsilon and epsilon < u < 1 - epsilon else "endpoint_touch"
        return point(a[0] + t * r[0], a[1] + t * r[1]), kind
    return None


def point_in_rect(p: tuple[float, float], component: dict[str, Any]) -> bool:
    return component["x"] - 1e-6 <= p[0] <= component["x"] + component["width"] + 1e-6 and component["y"] - 1e-6 <= p[1] <= component["y"] + component["height"] + 1e-6


def segment_hits_component(a: tuple[float, float], b: tuple[float, float], component: dict[str, Any]) -> bool:
    if point_in_rect(a, component) or point_in_rect(b, component):
        return True
    x, y, w, h = component["x"], component["y"], component["width"], component["height"]
    corners = [point(x, y), point(x + w, y), point(x + w, y + h), point(x, y + h)]
    return any(segment_contact(a, b, corners[index], corners[(index + 1) % 4]) for index in range(4))


def connected_components(nodes: set[str], adjacency: dict[str, set[str]]) -> list[set[str]]:
    remaining = set(nodes)
    result = []
    while remaining:
        seed = remaining.pop()
        group = {seed}
        stack = [seed]
        while stack:
            current = stack.pop()
            for neighbor in adjacency[current]:
                if neighbor in remaining:
                    remaining.remove(neighbor)
                    group.add(neighbor)
                    stack.append(neighbor)
        result.append(group)
    return result


def find_parallel_path_groups(group: set[str], adjacency: dict[str, set[str]]) -> tuple[list[dict[str, Any]], bool]:
    """Find alternative paths whose internal nodes are non-branching, with bounded search."""
    if len(group) < 3 or len(group) > 30:
        return [], len(group) > 30
    groups: list[dict[str, Any]] = []
    truncated = False
    nodes = sorted(group)
    for source_index, source in enumerate(nodes):
        for target in nodes[source_index + 1 :]:
            paths: list[list[str]] = []
            visited_steps = 0

            def dfs(path: list[str]) -> None:
                nonlocal visited_steps, truncated
                visited_steps += 1
                if len(paths) >= 8 or visited_steps > 5000:
                    if visited_steps > 5000:
                        truncated = True
                    return
                current = path[-1]
                if current == target:
                    if all(len(adjacency[node]) == 2 for node in path[1:-1]):
                        paths.append(path.copy())
                    return
                for neighbor in sorted(adjacency[current]):
                    if neighbor not in path:
                        dfs([*path, neighbor])

            dfs([source])
            if len(paths) >= 2:
                groups.append({"endpoint_component_ids": [source, target], "paths": paths, "path_count_reported": len(paths)})
    return groups, truncated


def tarjan_cycles(nodes: set[str], adjacency: dict[str, set[str]]) -> list[list[str]]:
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    cycles: list[list[str]] = []

    def strongconnect(node: str) -> None:
        nonlocal index
        indices[node] = lowlink[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for neighbor in adjacency[node]:
            if neighbor not in indices:
                strongconnect(neighbor)
                lowlink[node] = min(lowlink[node], lowlink[neighbor])
            elif neighbor in on_stack:
                lowlink[node] = min(lowlink[node], indices[neighbor])
        if lowlink[node] == indices[node]:
            group = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                group.append(member)
                if member == node:
                    break
            if len(group) > 1 or node in adjacency[node]:
                cycles.append(sorted(group))

    for node in sorted(nodes):
        if node not in indices:
            strongconnect(node)
    return cycles


def analyze_topology(spec: dict[str, Any], routes: dict[str, list[tuple[float, float]]]) -> dict[str, Any]:
    component_map = {c["id"]: c for c in spec["components"]}
    components = set(component_map)
    connection_map = {c["id"]: c for c in spec["connections"]}
    result: dict[str, Any] = {
        "flow_types": {},
        "crossings_without_connection": [],
        "explicit_junctions": [],
        "unrelated_component_intersections": [],
        "step_order": [
            {"id": s["id"], "order": s["order"], "label": s["label"]}
            for s in sorted(spec["steps"], key=lambda item: item["order"])
        ],
        "crossing_rule": "A line crossing has no junction unless a separately sourced component/port represents that junction.",
    }
    for flow_type in FLOW_STYLE:
        edges = [c for c in spec["connections"] if c["type"] == flow_type]
        if not edges:
            continue
        undirected: dict[str, set[str]] = {node: set() for node in components}
        directed: dict[str, set[str]] = {node: set() for node in components}
        pair_groups: dict[tuple[str, str], list[str]] = defaultdict(list)
        nodes_with_edges: set[str] = set()
        for edge in edges:
            a, b = edge["from"]["component"], edge["to"]["component"]
            nodes_with_edges.update((a, b))
            undirected[a].add(b)
            undirected[b].add(a)
            pair_groups[tuple(sorted((a, b)))].append(edge["id"])
            direction = edge["direction"]
            if direction in {"forward", "bidirectional"}:
                directed[a].add(b)
            if direction in {"reverse", "bidirectional"}:
                directed[b].add(a)
        serial_chains = []
        parallel_paths = []
        parallel_search_truncated = False
        for group in connected_components(nodes_with_edges, undirected):
            found_paths, truncated = find_parallel_path_groups(group, undirected)
            parallel_paths.extend(found_paths)
            parallel_search_truncated = parallel_search_truncated or truncated
            edge_count = sum(1 for edge in edges if edge["from"]["component"] in group and edge["to"]["component"] in group)
            if len(group) >= 2 and all(len(undirected[n]) <= 2 for n in group) and edge_count == len(group) - 1:
                endpoints = sorted(node for node in group if len(undirected[node]) == 1)
                start = endpoints[0] if endpoints else sorted(group)[0]
                ordered = [start]
                previous = None
                current = start
                while True:
                    following = sorted(undirected[current] - {previous})
                    if not following:
                        break
                    next_node = following[0]
                    if next_node in ordered:
                        break
                    ordered.append(next_node)
                    previous, current = current, next_node
                serial_chains.append({"component_ids": ordered, "basis": "Connected acyclic chain ordered by adjacency; every internal node has degree two."})
        parallel = [
            {"component_pair": list(pair), "connection_ids": ids}
            for pair, ids in sorted(pair_groups.items())
            if len(ids) > 1
        ]
        branches = [
            {"component_id": node, "degree": len(undirected[node])}
            for node in sorted(nodes_with_edges)
            if len(undirected[node]) > 2
        ]
        result["flow_types"][flow_type] = {
            "serial_chains": serial_chains,
            "parallel_connection_groups": parallel,
            "parallel_path_groups": parallel_paths,
            "parallel_path_search_truncated": parallel_search_truncated,
            "branch_nodes": branches,
            "cyclic_strongly_connected_components": tarjan_cycles(nodes_with_edges, directed),
            "self_loop_connection_ids": [edge["id"] for edge in edges if edge["from"]["component"] == edge["to"]["component"]],
            "cycle_semantics": "Each reported strongly connected component proves at least one directed cycle; it is not an enumeration of individual cycles. Bidirectional edges may create a two-node component and require interpretation against the source.",
            "note": "parallel_connection_groups contains multiple direct connections between one component pair. parallel_path_groups contains bounded, non-branching alternative paths; truncated searches require manual review.",
        }
    items = list(routes.items())
    for i, (aid, apoints) in enumerate(items):
        for bid, bpoints in items[i + 1 :]:
            intersections: list[tuple[tuple[float, float], str]] = []
            for a1, a2 in zip(apoints, apoints[1:]):
                for b1, b2 in zip(bpoints, bpoints[1:]):
                    contact = segment_contact(a1, a2, b1, b2)
                    if contact and not any(math.dist(contact[0], old[0]) < 0.1 and contact[1] == old[1] for old in intersections):
                        intersections.append(contact)
            aconn, bconn = connection_map[aid], connection_map[bid]
            shared_ports = {aconn["from"].get("port"), aconn["to"].get("port")} & {bconn["from"].get("port"), bconn["to"].get("port")}
            shared_ports.discard(None)
            for hit, contact_type in intersections:
                record = {"connection_ids": [aid, bid], "x": round(hit[0], 2), "y": round(hit[1], 2), "contact_type": contact_type}
                explicit = False
                for pid in shared_ports:
                    endpoints = []
                    for conn, points in ((aconn, apoints), (bconn, bpoints)):
                        if conn["from"].get("port") == pid:
                            endpoints.append(points[0])
                        if conn["to"].get("port") == pid:
                            endpoints.append(points[-1])
                    if any(math.dist(hit, endpoint) < 0.1 for endpoint in endpoints):
                        explicit = True
                if explicit:
                    result["explicit_junctions"].append({**record, "junction": True, "port_ids": sorted(shared_ports)})
                else:
                    result["crossings_without_connection"].append({**record, "junction": False})
    for nid, points in items:
        own = {connection_map[nid]["from"]["component"], connection_map[nid]["to"]["component"]}
        for cid, component in component_map.items():
            if cid in own or not all(key in component for key in ("x", "y", "width", "height")):
                continue
            if any(segment_hits_component(a, b, component) for a, b in zip(points, points[1:])):
                result["unrelated_component_intersections"].append({"connection_id": nid, "component_id": cid, "implied_connection": False})
    return result


def wrap_text(text: str, max_chars: int) -> list[str]:
    text = str(text).strip()
    if len(text) <= max_chars:
        return [text]
    lines: list[str] = []
    current = ""
    tokens = text.split(" ") if " " in text else list(text)
    joiner = " " if " " in text else ""
    for token in tokens:
        candidate = token if not current else current + joiner + token
        if len(candidate) <= max_chars:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = token
    if current:
        lines.append(current)
    return lines


def text_element(x: float, y: float, text: str, size: int = 14, anchor: str = "start", extra: str = "") -> str:
    return f'<text x="{fmt(x)}" y="{fmt(y)}" font-size="{size}" text-anchor="{anchor}" {extra}>{xml_escape(text)}</text>'


def path_data(points: list[tuple[float, float]]) -> str:
    return "M " + " L ".join(f"{fmt(x)} {fmt(y)}" for x, y in points)


def label_position(points: list[tuple[float, float]]) -> tuple[float, float, float]:
    segments = [(math.dist(a, b), a, b) for a, b in zip(points, points[1:])]
    length, a, b = max(segments, key=lambda item: item[0])
    return (a[0] + b[0]) / 2, (a[1] + b[1]) / 2 - 22, length


def render_svg(spec: dict[str, Any], routes: dict[str, list[tuple[float, float]]], spec_hash: str) -> str:
    width, height = spec["canvas"]["width"], spec["canvas"]["height"]
    components = {c["id"]: c for c in spec["components"]}
    lines: list[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-labelledby="diagram-title diagram-desc" data-spec-sha256="{spec_hash}">',
        '<title id="diagram-title">' + xml_escape(spec["title"]) + "</title>",
        '<desc id="diagram-desc">Source-grounded apparatus diagram. Layout is not a physical scale. Crossing lines have no junction unless explicitly modeled.</desc>',
        "<defs>",
    ]
    for flow_type, style in FLOW_STYLE.items():
        lines.append(
            f'<marker id="arrow-{flow_type}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="{style["color"]}"/></marker>'
        )
    lines.extend(["</defs>", '<g id="layer-background" data-layer="background">'])
    lines.append(f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff"/>')
    lines.append(text_element(55, 52, spec["title"], 26, extra='font-weight="700" fill="#111827"'))
    lines.append(text_element(55, 80, "Schematic only · not to scale · object IDs link to correspondence.csv", 13, extra='fill="#4b5563"'))
    lines.append("</g>")

    for flow_type, layer in (("sequence", "layer-sequence"), ("material", "layer-material-flow"), ("signal", "layer-signal-flow")):
        lines.append(f'<g id="{layer}" data-layer="{flow_type}" fill="none" stroke-linecap="round" stroke-linejoin="round">')
        for connection in (c for c in spec["connections"] if c["type"] == flow_type):
            nid = connection["id"]
            style = FLOW_STYLE[flow_type]
            direction = connection["direction"]
            markers = ""
            if direction in {"forward", "bidirectional"}:
                markers += f' marker-end="url(#arrow-{flow_type})"'
            if direction in {"reverse", "bidirectional"}:
                markers += f' marker-start="url(#arrow-{flow_type})"'
            dash = f' stroke-dasharray="{style["dash"]}"' if style["dash"] else ""
            d = path_data(routes[nid])
            source = connection["source"]
            lines.append(f'<g id="connection-{nid}" data-object-id="{nid}" data-source-path="{xml_escape(source["path"])}" data-source-locator="{xml_escape(source["locator"])}">')
            lines.append(f'<path d="{d}" stroke="#ffffff" stroke-width="7"{dash}/>')
            lines.append(f'<path d="{d}" stroke="{style["color"]}" stroke-width="2.6"{dash}{markers}/>')
            full_label = f'{nid} · {connection.get("label", "")}'.rstrip(" ·")
            lines.append(f'<title>{xml_escape(full_label)}</title>')
            lx, ly, segment_length = label_position(routes[nid])
            # Short gaps show the stable ID only; the full label remains in the table and SVG metadata.
            label = full_label if len(full_label) * 7.2 + 12 <= segment_length - 8 else nid
            if connection["from"].get("port") and connection["to"].get("port"):
                from_c = components[connection["from"]["component"]]
                to_c = components[connection["to"]["component"]]
                from_p = next(p for p in from_c["ports"] if p["id"] == connection["from"]["port"])
                to_p = next(p for p in to_c["ports"] if p["id"] == connection["to"]["port"])
                if from_p["side"] == "bottom" and to_p["side"] == "bottom":
                    ly += 42
            label_width = min(max(60, len(label) * 7.2 + 12), max(60, segment_length - 8))
            lines.append(f'<rect x="{fmt(lx-label_width/2)}" y="{fmt(ly-13)}" width="{fmt(label_width)}" height="20" rx="3" fill="#ffffff" fill-opacity="0.94" stroke="none"/>')
            lines.append(text_element(lx, ly + 2, label, 12, "middle", f'fill="{style["color"]}" stroke="none"'))
            lines.append("</g>")
        lines.append("</g>")

    lines.append('<g id="layer-components" data-layer="components" font-family="Microsoft YaHei, SimHei, Noto Sans CJK SC, Arial, sans-serif">')
    for component in spec["components"]:
        cid = component["id"]
        x, y, w, h = component["x"], component["y"], component["width"], component["height"]
        source = component["source"]
        lines.append(f'<g id="component-{cid}" data-object-id="{cid}" data-source-path="{xml_escape(source["path"])}" data-source-locator="{xml_escape(source["locator"])}">')
        lines.append(f'<rect x="{fmt(x)}" y="{fmt(y)}" width="{fmt(w)}" height="{fmt(h)}" rx="10" fill="#f8fafc" stroke="#1f2937" stroke-width="1.8"/>')
        lines.append(f'<rect x="{fmt(x)}" y="{fmt(y)}" width="8" height="{fmt(h)}" rx="4" fill="#0f766e"/>')
        number_label = f'{component["number"]} · {component["label"]}'
        wrapped = wrap_text(number_label, max(10, int((w - 28) / 8.2)))
        start_y = y + 27 if len(wrapped) == 1 else y + 21
        for line_index, value in enumerate(wrapped):
            lines.append(text_element(x + w / 2, start_y + line_index * 19, value, 15, "middle", 'font-weight="700" fill="#111827"'))
        lines.append(text_element(x + w / 2, y + h - 15, f'Qty: {component["quantity"]}' + (f' · {component.get("kind", "")}' if component.get("kind") else ""), 12, "middle", 'fill="#4b5563"'))
        for port in component["ports"]:
            (px, py), normal = port_position(component, port)
            lines.append(f'<g id="port-{port["id"]}" data-object-id="{port["id"]}">')
            lines.append(f'<circle cx="{fmt(px)}" cy="{fmt(py)}" r="4.2" fill="#ffffff" stroke="#111827" stroke-width="1.5"/>')
            label = f'{port["id"]} {port["label"]}'
            if port["side"] == "left":
                tx, ty, anchor = px + 9, py - 7, "start"
            elif port["side"] == "right":
                tx, ty, anchor = px - 9, py + 17, "end"
            elif port["side"] == "top":
                tx, ty, anchor = px + 6, py - 9, "start"
            else:
                tx, ty, anchor = px + 6, py + 17, "start"
            lines.append(text_element(tx, ty, label, 11, anchor, 'fill="#374151"'))
            lines.append("</g>")
        lines.append("</g>")
    lines.append("</g>")

    lines.append('<g id="layer-annotations" data-layer="annotations" font-family="Microsoft YaHei, SimHei, Noto Sans CJK SC, Arial, sans-serif">')
    steps = sorted(spec["steps"], key=lambda item: item["order"])
    step_top = height - max(110, math.ceil(len(steps) / 2) * 42 + 62)
    lines.append(f'<rect x="45" y="{fmt(step_top-28)}" width="{width-90}" height="{fmt(height-step_top-18+28)}" rx="8" fill="#f8fafc" stroke="#d1d5db"/>')
    lines.append(text_element(60, step_top - 5, "技术路线 / Technical route (given order)", 15, extra='font-weight="700" fill="#111827"'))
    if not steps:
        lines.append(text_element(60, step_top + 25, "No steps supplied; none inferred.", 13, extra='fill="#6b7280"'))
    column_width = (width - 140) / 2
    for index, step in enumerate(steps):
        column = index // math.ceil(len(steps) / 2) if steps else 0
        row = index % math.ceil(len(steps) / 2) if steps else 0
        sx = 62 + column * column_width
        sy = step_top + 25 + row * 42
        max_chars = max(20, int((column_width - 25) / 7.3))
        step_lines = wrap_text(f'{step["order"]}. [{step["id"]}] {step["label"]}', max_chars)
        source = step["source"]
        lines.append(f'<g id="step-{step["id"]}" data-object-id="{step["id"]}" data-source-path="{xml_escape(source["path"])}" data-source-locator="{xml_escape(source["locator"])}">')
        lines.append(f'<title>{xml_escape(step["label"])}</title>')
        for line_index, value in enumerate(step_lines):
            lines.append(text_element(sx, sy + line_index * 16, value, 13, extra='fill="#1f2937"'))
        lines.append("</g>")
    lines.append("</g>")

    lines.append('<g id="layer-legend" data-layer="legend" font-family="Microsoft YaHei, SimHei, Noto Sans CJK SC, Arial, sans-serif">')
    legend_x = width - 510
    for index, (flow_type, style) in enumerate(FLOW_STYLE.items()):
        lx = legend_x + index * 165
        dash = f' stroke-dasharray="{style["dash"]}"' if style["dash"] else ""
        lines.append(f'<path d="M {lx} 105 L {lx+42} 105" stroke="{style["color"]}" stroke-width="2.6"{dash} marker-end="url(#arrow-{flow_type})"/>')
        lines.append(text_element(lx + 48, 109, style["label"], 11, extra='fill="#374151"'))
    lines.append('<path d="M 55 110 L 75 100 M 55 100 L 75 110" stroke="#6b7280" stroke-width="1.8"/>')
    lines.append(text_element(82, 109, "交叉无连接 / Crossing: no junction", 11, extra='fill="#374151"'))
    lines.append("</g></svg>")
    return "\n".join(lines) + "\n"


def write_correspondence(path: Path, spec: dict[str, Any]) -> None:
    fields = ["object_type", "object_id", "number_or_order", "label", "quantity", "component_id", "ports_or_endpoints", "flow_type", "direction", "related_ids", "source_path", "source_locator"]
    rows: list[dict[str, Any]] = []
    for component in spec["components"]:
        rows.append({
            "object_type": "component", "object_id": component["id"], "number_or_order": component["number"],
            "label": component["label"], "quantity": component["quantity"], "component_id": component["id"],
            "ports_or_endpoints": ";".join(p["id"] for p in component["ports"]), "flow_type": "", "direction": "",
            "related_ids": ";".join(s["id"] for s in spec["steps"] if component["id"] in s["component_ids"]),
            "source_path": component["source"]["path"], "source_locator": component["source"]["locator"],
        })
        for port in component["ports"]:
            related = [c["id"] for c in spec["connections"] if port["id"] in {c["from"].get("port"), c["to"].get("port")}]
            rows.append({
                "object_type": "port", "object_id": port["id"], "number_or_order": "", "label": port["label"],
                "quantity": "", "component_id": component["id"], "ports_or_endpoints": f'{port["side"]}:{port["offset"]}',
                "flow_type": "", "direction": port["direction"], "related_ids": ";".join(related),
                "source_path": port["source"]["path"], "source_locator": port["source"]["locator"],
            })
    for connection in spec["connections"]:
        endpoints = f'{connection["from"]["component"]}.{connection["from"].get("port", "-")}>{connection["to"]["component"]}.{connection["to"].get("port", "-")}'
        rows.append({
            "object_type": "connection", "object_id": connection["id"], "number_or_order": "", "label": connection.get("label", ""),
            "quantity": "", "component_id": "", "ports_or_endpoints": endpoints, "flow_type": connection["type"],
            "direction": connection["direction"], "related_ids": ";".join(s["id"] for s in spec["steps"] if connection["id"] in s["connection_ids"]),
            "source_path": connection["source"]["path"], "source_locator": connection["source"]["locator"],
        })
    for step in sorted(spec["steps"], key=lambda item: item["order"]):
        rows.append({
            "object_type": "step", "object_id": step["id"], "number_or_order": step["order"], "label": step["label"],
            "quantity": "", "component_id": ";".join(step["component_ids"]), "ports_or_endpoints": "",
            "flow_type": "sequence", "direction": "ordered", "related_ids": ";".join(step["connection_ids"]),
            "source_path": step["source"]["path"], "source_locator": step["source"]["locator"],
        })
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def diff_values(before: Any, after: Any, prefix: str = "") -> list[dict[str, Any]]:
    if type(before) is not type(after):
        return [{"path": prefix or "/", "before": before, "after": after}]
    if isinstance(before, dict):
        changes = []
        for key in sorted(set(before) | set(after)):
            path = f"{prefix}.{key}" if prefix else key
            if key not in before:
                changes.append({"path": path, "before": None, "after": after[key]})
            elif key not in after:
                changes.append({"path": path, "before": before[key], "after": None})
            else:
                changes.extend(diff_values(before[key], after[key], path))
        return changes
    if isinstance(before, list):
        changes = []
        before_by_id = {item.get("id"): item for item in before if isinstance(item, dict) and isinstance(item.get("id"), str)}
        after_by_id = {item.get("id"): item for item in after if isinstance(item, dict) and isinstance(item.get("id"), str)}
        if len(before_by_id) == len(before) and len(after_by_id) == len(after) and (before or after):
            for object_id in sorted(set(before_by_id) | set(after_by_id)):
                path = f"{prefix}[id={object_id}]"
                if object_id not in before_by_id:
                    changes.append({"path": path, "before": None, "after": after_by_id[object_id]})
                elif object_id not in after_by_id:
                    changes.append({"path": path, "before": before_by_id[object_id], "after": None})
                else:
                    changes.extend(diff_values(before_by_id[object_id], after_by_id[object_id], path))
            return changes
        for index in range(max(len(before), len(after))):
            path = f"{prefix}[{index}]"
            if index >= len(before):
                changes.append({"path": path, "before": None, "after": after[index]})
            elif index >= len(after):
                changes.append({"path": path, "before": before[index], "after": None})
            else:
                changes.extend(diff_values(before[index], after[index], path))
        return changes
    return [] if before == after else [{"path": prefix or "/", "before": before, "after": after}]


def check_svg(svg_path: Path, spec: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {"status": "passed", "errors": []}
    try:
        tree = ET.parse(svg_path)
        root = tree.getroot()
        ns = {"s": "http://www.w3.org/2000/svg"}
        groups = {node.get("id") for node in root.findall(".//s:g", ns)}
        missing_layers = [layer for layer in REQUIRED_LAYERS if layer not in groups]
        if missing_layers:
            result["errors"].append({"missing_layers": missing_layers})
        objects = {node.get("data-object-id") for node in root.findall(".//s:g", ns)}
        expected = {c["id"] for c in spec["components"]} | {p["id"] for c in spec["components"] for p in c["ports"]} | {c["id"] for c in spec["connections"]} | {s["id"] for s in spec["steps"]}
        missing_objects = sorted(expected - objects)
        if missing_objects:
            result["errors"].append({"missing_objects": missing_objects})
        image_nodes = root.findall(".//s:image", ns)
        if image_nodes:
            result["errors"].append({"raster_image_nodes": len(image_nodes)})
        texts = root.findall(".//s:text", ns)
        font_sizes = [float(node.get("font-size", "0")) for node in texts]
        result.update({
            "layer_ids": sorted(layer for layer in groups if layer and layer.startswith("layer-")),
            "editable_text_elements": len(texts),
            "raster_image_nodes": len(image_nodes),
            "minimum_explicit_font_size_px": min(font_sizes) if font_sizes else None,
            "small_size_proxy": "passed" if font_sizes and min(font_sizes) >= 11 else "review_required",
            "visual_readability": "manual_review_still_required",
        })
    except Exception as exc:
        result["errors"].append({"svg_parse": str(exc)})
    if result["errors"]:
        result["status"] = "failed"
    return result


def export_and_check(svg_path: Path, output_dir: Path, basename: str, spec: dict[str, Any], work: Path) -> dict[str, Any]:
    report: dict[str, Any] = {"svg": check_svg(svg_path, spec), "png": {}, "pdf": {}}
    try:
        import cairosvg  # type: ignore
    except Exception as exc:
        message = f"CairoSVG unavailable: {exc}"
        report["png"] = {"status": "unavailable", "error": message}
        report["pdf"] = {"status": "unavailable", "error": message}
        return report
    width, height = spec["canvas"]["width"], spec["canvas"]["height"]
    png_path = output_dir / f"{basename}.png"
    pdf_path = output_dir / f"{basename}.pdf"
    try:
        cairosvg.svg2png(url=str(svg_path), write_to=str(png_path), output_width=width * 2, output_height=height * 2)
        png_check: dict[str, Any] = {"status": "passed", "bytes": png_path.stat().st_size, "scale": 2}
        with png_path.open("rb") as handle:
            signature = handle.read(24)
        if signature[:8] != b"\x89PNG\r\n\x1a\n":
            raise ValueError("PNG signature is invalid")
        png_check["pixel_size"] = [int.from_bytes(signature[16:20], "big"), int.from_bytes(signature[20:24], "big")]
        if png_check["pixel_size"] != [width * 2, height * 2]:
            raise ValueError("PNG dimensions do not match requested 2x export")
        try:
            from PIL import Image  # type: ignore
            with Image.open(png_path) as image:
                image.load()
                png_check["pil_format"] = image.format
                extrema = image.convert("RGB").getextrema()
                png_check["nonblank_pixels"] = any(low != high for low, high in extrema)
                if not png_check["nonblank_pixels"]:
                    raise ValueError("PNG appears blank")
        except ImportError:
            png_check["pixel_reopen"] = "Pillow unavailable; PNG signature and dimensions checked only"
        report["png"] = png_check
    except Exception as exc:
        report["png"] = {"status": "failed", "error": str(exc)}
    try:
        cairosvg.svg2pdf(url=str(svg_path), write_to=str(pdf_path))
        data = pdf_path.read_bytes()
        if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-2048:]:
            raise ValueError("PDF header or EOF marker is invalid")
        page_count: int | None = None
        pdfinfo = shutil.which("pdfinfo")
        if pdfinfo:
            info_process = subprocess.run([pdfinfo, str(pdf_path)], capture_output=True, text=True, timeout=30)
            match = re.search(r"^Pages:\s*(\d+)\s*$", info_process.stdout, re.MULTILINE)
            if info_process.returncode == 0 and match:
                page_count = int(match.group(1))
        if page_count is None:
            # Cairo may compress page objects, making a raw /Page token scan unreliable.
            raw_count = len(re.findall(rb"/Type\s*/Page\b", data))
            page_count = raw_count if raw_count else None
        report["pdf"] = {"status": "passed", "bytes": len(data), "page_count": page_count, "header": data[:8].decode("ascii", errors="replace")}
        if page_count is None:
            report["pdf"]["page_count_method"] = "not_checked_pdfinfo_unavailable_and_objects_compressed"
        else:
            report["pdf"]["page_count_method"] = "pdfinfo" if pdfinfo else "uncompressed_pdf_token_scan"
        if page_count is not None and page_count != 1:
            report["pdf"]["status"] = "review_required"
            report["pdf"]["warning"] = f"Expected one page; page inspection found {page_count}."
        pdftotext = shutil.which("pdftotext")
        if pdftotext:
            text_path = work / f"{output_dir.name}_{basename}_pdf_text.txt"
            process = subprocess.run([pdftotext, str(pdf_path), str(text_path)], capture_output=True, text=True, timeout=30)
            extracted = text_path.read_text(encoding="utf-8", errors="replace") if text_path.exists() else ""
            report["pdf"]["text_extraction"] = "passed" if process.returncode == 0 and spec["title"][:12] in extracted else "review_required"
            report["pdf"]["extracted_characters"] = len(extracted.strip())
        else:
            report["pdf"]["text_extraction"] = "not_checked_pdftotext_unavailable"
    except Exception as exc:
        report["pdf"] = {"status": "failed", "error": str(exc)}
    return report


def all_sources(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """Tolerate malformed specs so validation failures still produce result.json."""
    records: list[dict[str, Any]] = []
    if not isinstance(spec, dict):
        return records

    def add(obj: Any, fallback: str) -> None:
        if not isinstance(obj, dict):
            return
        source = obj.get("source")
        if isinstance(source, dict):
            records.append({"object_id": obj.get("id", fallback), **source})

    components = spec.get("components", [])
    for index, component in enumerate(components if isinstance(components, list) else []):
        add(component, f"component[{index}]")
        ports = component.get("ports", []) if isinstance(component, dict) else []
        for pindex, port in enumerate(ports if isinstance(ports, list) else []):
            add(port, f"component[{index}].port[{pindex}]")
    for field in ("connections", "steps"):
        values = spec.get(field, [])
        for index, obj in enumerate(values if isinstance(values, list) else []):
            add(obj, f"{field}[{index}]")
    return records


def file_entry(path: Path, output: Path, role: str) -> dict[str, Any]:
    return {
        "role": role,
        "path": str(path.resolve()),
        "relative_path": path.relative_to(output).as_posix(),
        "bytes": path.stat().st_size,
        "sha256": sha256_file(path),
    }


def make_change_log(original: dict[str, Any], final: dict[str, Any], has_separate_original: bool) -> dict[str, Any]:
    changes = diff_values(original, final)
    return {
        "artifact_version": VERSION,
        "original_version_sha256": sha256_bytes(canonical_json(original)),
        "final_version_sha256": sha256_bytes(canonical_json(final)),
        "separate_original_supplied": has_separate_original,
        "original_kind": "Reconstruction from the original normalized specification, not a byte-level copy of a source image. When source artwork exists, preserve it separately under original/source_input/.",
        "changes": changes,
        "change_count": len(changes),
        "unchanged_content": "Objects and fields absent from changes were not modified.",
        "rollback": "Use original/normalized_spec.json as --spec and rerun with the same case and materials.",
        "reason": "Differences between the supplied original and final normalized specifications; no unrecorded scientific edits are applied by the renderer.",
    }


def check_output_contract(contract: Any, output: Path, exports: dict[str, Any]) -> dict[str, Any]:
    """Check recognized requirements without discarding or rewriting any contract field."""
    check: dict[str, Any] = {"status": "passed", "missing_required_files": [], "unavailable_formats": [], "unrecognized_fields_note": "Unrecognized fields are preserved verbatim and require task-level review."}
    if not isinstance(contract, dict):
        check["status"] = "review_required"
        check["note"] = "output_contract is preserved but is not an object; only generic artifact checks were applied."
        return check
    check["unparsed_fields"] = sorted(set(contract) - {"required_files", "formats"})
    required = contract.get("required_files", [])
    if isinstance(required, list):
        for name in required:
            if not isinstance(name, str):
                check["status"] = "review_required"
                check.setdefault("invalid_entries", []).append({"required_files": name})
            elif not (output / name).is_file() and name != "result.json":
                check["missing_required_files"].append(name)
    formats = contract.get("formats", [])
    if isinstance(formats, list):
        for fmt in formats:
            if not isinstance(fmt, str):
                check["status"] = "review_required"
                check.setdefault("invalid_entries", []).append({"formats": fmt})
                continue
            key = fmt.lower().lstrip(".")
            if key not in {"svg", "png", "pdf"}:
                check["status"] = "review_required"
                check.setdefault("unknown_formats", []).append(fmt)
            elif exports.get(key, {}).get("status") != "passed":
                check["unavailable_formats"].append(key)
    if check["missing_required_files"] or check["unavailable_formats"]:
        check["status"] = "failed"
    return check


def result_document(case: dict[str, Any], status: str, spec: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "case_id": case.get("case_id"),
        "output_contract": case.get("output_contract"),
        "skill": "apparatus_and_technical_route",
        "artifact_version": VERSION,
        "generated_at": utc_now(),
        "status": status,
        "primary_result": None,
        "files": [],
        "sources": all_sources(spec) if spec else [],
        "limitations": list(spec.get("limitations", [])) if spec and isinstance(spec.get("limitations", []), list) else [],
        "uncertainties": [],
        "changes": {"change_count": 0, "record": "change_log.json"},
        "human_confirmation": [],
        "contract_compliance": {"status": "not_run"},
        "errors": [],
    }


def finish_result(result: dict[str, Any], output: Path) -> None:
    roles = {
        "apparatus_route.svg": "primary_svg",
        "apparatus_route.png": "primary_png",
        "apparatus_route.pdf": "primary_pdf",
        "normalized_spec.json": "normalized_spec",
        "correspondence.csv": "correspondence_table",
        "topology.json": "topology",
        "source_inventory.json": "source_inventory",
        "validation.json": "validation",
        "change_log.json": "change_log",
        "export_checks.json": "export_checks",
    }
    files = []
    for name, role in roles.items():
        path = output / name
        if path.is_file():
            files.append(file_entry(path, output, role))
    original_dir = output / "original"
    if original_dir.is_dir():
        for path in sorted(original_dir.rglob("*")):
            if path.is_file():
                role = "source_original_byte_copy" if "source_input" in path.parts else "original_reconstructed_artifact"
                files.append(file_entry(path, output, role))
    result["files"] = files
    primary = output / "apparatus_route.svg"
    result["primary_result"] = str(primary.resolve()) if primary.is_file() else None
    write_json(output / "result.json", result)


def run(args: argparse.Namespace) -> int:
    case_path = Path(args.case).resolve()
    task_path = Path(args.task).resolve()
    materials = Path(args.materials).resolve()
    spec_path = Path(args.spec).resolve()
    work = Path(args.work).resolve()
    output = Path(args.output).resolve()
    work.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    clear_previous_generated_files(output)
    case: dict[str, Any] = {}
    result = result_document(case, "failed")
    try:
        case = read_json(case_path)
        if not isinstance(case, dict):
            raise ValueError("case.json must contain a JSON object")
        result = result_document(case, "failed")
        if not case.get("case_id"):
            raise ValueError("case.json is missing case_id")
        if "output_contract" not in case:
            raise ValueError("case.json is missing output_contract")
        if not task_path.is_file():
            raise FileNotFoundError(f"Task file not found: {task_path}")
        task_text = task_path.read_text(encoding="utf-8-sig")
        (work / "task_snapshot.md").write_text(task_text, encoding="utf-8")
        inventory = build_inventory(materials, case_path, task_path)
        write_json(work / "source_inventory.json", inventory)
        write_json(output / "source_inventory.json", inventory)
        source_paths = {record["path"] for record in inventory["files"]}
        source_paths.update(Path(record["path"]).as_posix() for record in inventory["files"])
        original_spec = read_json(Path(args.original_spec).resolve()) if args.original_spec else read_json(spec_path)
        final_spec = read_json(spec_path)
        if not isinstance(final_spec, dict) or not isinstance(original_spec, dict):
            raise ValueError("Original and final specifications must be JSON objects")
        result = result_document(case, "failed", final_spec)
        errors, warnings = validate_spec(final_spec, source_paths)
        original_errors, original_warnings = validate_spec(original_spec, source_paths)
        laid_out = assign_layout(final_spec) if not errors else copy.deepcopy(final_spec)
        laid_out_original = assign_layout(original_spec) if not original_errors else copy.deepcopy(original_spec)
        if not errors:
            errors.extend(validate_layout(laid_out))
        validation = {
            "status": "failed" if errors else ("warnings" if warnings else "passed"),
            "errors": errors,
            "warnings": warnings,
            "original_errors": original_errors,
            "original_warnings": original_warnings,
            "checked_at": utc_now(),
            "source_verification_scope": "Automated checks confirm inventoried source paths and non-empty locators. The agent or human reviewer must verify that each locator and extracted statement actually supports the object; script validation alone is not scientific provenance validation.",
            "rules": [
                "Stable globally unique IDs and component numbers",
                "Explicit port ownership and endpoint existence",
                "Source path and locator for every scientific object",
                "Dangling ports and direction mismatches remain visible",
                "No automatic connection, direction, quantity, or parameter inference",
            ],
        }
        write_json(output / "validation.json", validation)
        result["errors"] = errors
        result["uncertainties"] = warnings
        if errors:
            result["status"] = "failed"
            result["limitations"].append("Final rendering stopped because structural validation failed; no missing scientific content was inferred.")
            finish_result(result, output)
            return 2
        if original_errors:
            result["status"] = "failed"
            result["errors"] = original_errors
            result["limitations"].append("The supplied original specification is invalid; final files were not exported to preserve a reliable revision chain.")
            finish_result(result, output)
            return 2

        write_json(output / "normalized_spec.json", laid_out)
        original_dir = output / "original"
        original_dir.mkdir(parents=True, exist_ok=True)
        write_json(original_dir / "normalized_spec.json", laid_out_original)
        routes = calculate_routes(laid_out)
        original_routes = calculate_routes(laid_out_original)
        topology = analyze_topology(laid_out, routes)
        for flow_name, flow_data in topology["flow_types"].items():
            if flow_data.get("parallel_path_search_truncated"):
                warnings.append(issue("parallel_search_truncated", f"Parallel-path enumeration for {flow_name} was bounded; review the topology manually.", []))
        for record in topology["unrelated_component_intersections"]:
            warnings.append(issue("route_through_unrelated_component", f"Connection {record['connection_id']} crosses unrelated component {record['component_id']}; reroute with drawing-only waypoints and review.", [record["connection_id"], record["component_id"]]))
        for record in topology["crossings_without_connection"]:
            if record["contact_type"] != "crossing":
                warnings.append(issue("ambiguous_line_contact", f"Connections {record['connection_ids']} have {record['contact_type']} without an explicit junction; reroute or model the junction from evidence.", record["connection_ids"]))
        validation["warnings"] = warnings
        validation["status"] = "warnings" if warnings else "passed"
        write_json(output / "validation.json", validation)
        result["uncertainties"] = warnings
        write_json(output / "topology.json", topology)
        write_correspondence(output / "correspondence.csv", laid_out)
        change_log = make_change_log(laid_out_original, laid_out, bool(args.original_spec))
        write_json(output / "change_log.json", change_log)
        result["changes"] = {"change_count": change_log["change_count"], "record": "change_log.json"}
        spec_hash = sha256_bytes(canonical_json(laid_out))
        original_hash = sha256_bytes(canonical_json(laid_out_original))
        svg_text = render_svg(laid_out, routes, spec_hash)
        original_svg_text = render_svg(laid_out_original, original_routes, original_hash)
        svg_path = output / "apparatus_route.svg"
        original_svg_path = original_dir / "apparatus_route.svg"
        svg_path.write_text(svg_text, encoding="utf-8")
        original_svg_path.write_text(original_svg_text, encoding="utf-8")
        exports = export_and_check(svg_path, output, "apparatus_route", laid_out, work)
        original_exports = export_and_check(original_svg_path, original_dir, "apparatus_route", laid_out_original, work)
        export_report = {
            "final": exports,
            "original": original_exports,
            "checked_at": utc_now(),
            "method": "SVG XML/layer/object checks; CairoSVG raster/vector export; PNG signature, dimensions and pixel reopen; PDF structure and optional text extraction.",
        }
        write_json(output / "export_checks.json", export_report)
        result["contract_compliance"] = check_output_contract(case.get("output_contract"), output, exports)
        if result["contract_compliance"].get("unparsed_fields"):
            result["human_confirmation"].append("Task-level review is required for preserved but non-generic output_contract fields: " + ", ".join(result["contract_compliance"]["unparsed_fields"]))
        failed_exports = [
            f"{version}.{fmt}"
            for version, report in (("final", exports), ("original", original_exports))
            for fmt in ("svg", "png", "pdf")
            if report.get(fmt, {}).get("status") == "failed"
        ]
        unavailable_exports = [
            f"{version}.{fmt}"
            for version, report in (("final", exports), ("original", original_exports))
            for fmt in ("png", "pdf")
            if report.get(fmt, {}).get("status") == "unavailable"
        ]
        review_exports = [
            f"{version}.{fmt}"
            for version, report in (("final", exports), ("original", original_exports))
            for fmt in ("png", "pdf")
            if report.get(fmt, {}).get("status") == "review_required"
        ]
        if failed_exports:
            result["status"] = "partial"
            result["errors"] = [issue("export_failed", f"Export failed: {name}") for name in failed_exports]
        elif unavailable_exports:
            result["status"] = "partial"
            result["limitations"].append(f"Unavailable exports: {', '.join(unavailable_exports)}. Install requirements.txt dependencies and rerun.")
        elif warnings or review_exports or original_warnings:
            result["status"] = "completed_with_warnings"
        else:
            result["status"] = "completed"
        if result["contract_compliance"]["status"] == "failed":
            result["status"] = "partial" if svg_path.is_file() else "failed"
            result["errors"].append(issue("output_contract_unmet", "One or more recognized required files or formats were not delivered.", []))
        elif result["contract_compliance"]["status"] == "review_required" and result["status"] == "completed":
            result["status"] = "completed_with_warnings"
        if review_exports:
            result["human_confirmation"].append(f"Review PDF/PNG structural warnings: {', '.join(review_exports)}")
        if warnings:
            result["human_confirmation"].append("Resolve or explicitly accept every warning in validation.json against the cited materials.")
        for version, report in (("final", exports), ("original", original_exports)):
            if report.get("pdf", {}).get("text_extraction") == "review_required":
                result["human_confirmation"].append(f"Check {version} PDF selectable text and font substitution.")
        result["human_confirmation"].append("Verify every source locator and normalized scientific statement against the actual material; path existence is not semantic provenance validation.")
        result["human_confirmation"].append("Perform visual review for label collisions, line crossings and small-size readability; automated checks are necessary but not sufficient.")
        result["sources"] = all_sources(laid_out)
        finish_result(result, output)
        return 0 if result["status"] in {"completed", "completed_with_warnings"} else 1
    except Exception as exc:
        result["status"] = "failed"
        result["errors"] = [issue("execution_failed", str(exc))]
        result["limitations"].append("Execution stopped at the reported step; inspect work files and rerun after correction.")
        try:
            (work / "execution_traceback.txt").write_text(traceback.format_exc(), encoding="utf-8")
        except Exception:
            pass
        finish_result(result, output)
        return 2


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", default="/input/case.json")
    parser.add_argument("--task", default="/input/task.md")
    parser.add_argument("--materials", default="/input")
    parser.add_argument("--spec", default="/app/work/apparatus_spec.json")
    parser.add_argument("--original-spec")
    parser.add_argument("--work", default="/app/work")
    parser.add_argument("--output", default="/app/output")
    args = parser.parse_args()
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
