# Copyright 2026 PLE-Forge Contributors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Serve-side engineering inspection, unit-safe calculation, and ledger tools.

All temporary caches and state live inside the serve container's `/tmp` (never
polluting the task container's `/app` or deliverable directories).
"""

from __future__ import annotations

import asyncio
import collections
import csv
import hashlib
import io
import json
import math
import os
import posixpath
import re
import shlex
import sys
import tempfile
import zipfile
from typing import Any

import taskbridge

EXCEL_ERROR_TOKENS = ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!", "#NULL!")
MAX_CACHE_FILES = 48
MAX_OUTPUT_CHARS = 24_000


def _clip(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
  if len(text) <= limit:
    return text
  head = limit * 2 // 3
  return (
      f"{text[:head]}\n[... {len(text) - limit} characters cut ...]\n"
      f"{text[-(limit - head):]}"
  )


def _parse_page_spec(spec: str, total: int) -> list[int]:
  """Parses 1-based page specs like '1-5,8,12-14' into 0-based indices."""
  if not spec or not spec.strip():
    return list(range(min(total, 5)))
  pages: list[int] = []
  seen: set[int] = set()
  for part in spec.split(","):
    part = part.strip()
    if not part:
      continue
    if "-" in part:
      bounds = part.split("-", 1)
      try:
        start = max(1, int(bounds[0].strip()))
        end = min(total, int(bounds[1].strip()))
      except ValueError:
        continue
      for p in range(start, end + 1):
        idx = p - 1
        if idx not in seen:
          seen.add(idx)
          pages.append(idx)
    else:
      try:
        p = int(part)
      except ValueError:
        continue
      if 1 <= p <= total and (p - 1) not in seen:
        seen.add(p - 1)
        pages.append(p - 1)
  return pages[:40]


# ---------------------------------------------------------------------------
# Deterministic 2D footprint extraction & overlap audit for IFC (STEP) models.
# ---------------------------------------------------------------------------
_FLOAT_RE = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
# Detail / host elements whose footprints legitimately overlap others.
FOOTPRINT_SKIP_TYPES = frozenset({
    "IFCSITE", "IFCSPACE", "IFCSLAB", "IFCCOVERING", "IFCANNOTATION",
    "IFCOPENINGELEMENT", "IFCZONE", "IFCGRID", "IFCWALL", "IFCWALLSTANDARDCASE",
    "IFCCOLUMN", "IFCBEAM", "IFCMEMBER", "IFCDOOR", "IFCWINDOW", "IFCPLATE",
    "IFCRAILING", "IFCSTAIR", "IFCSTAIRFLIGHT", "IFCRAMP", "IFCRAMPFLIGHT",
    "IFCFOOTING", "IFCPILE", "IFCCURTAINWALL", "IFCROOF",
})
MAX_FOOTPRINTS = 600


def _step_ref(tok: str | None) -> str | None:
  m = re.fullmatch(r"#(\d+)", (tok or "").strip())
  return m.group(1) if m else None


def _step_floats(tok: str | None) -> list[float]:
  return [float(x) for x in _FLOAT_RE.findall(tok or "")]


def _step_ref_list(tok: str | None) -> list[str]:
  return re.findall(r"#(\d+)", tok or "")


def _t2_compose(parent: tuple[float, float, float], local: tuple[float, float, float]):
  """Composes 2D rigid transforms (theta, tx, ty): world = parent(local(p))."""
  pt, px, py = parent
  lt, lx, ly = local
  c, s = math.cos(pt), math.sin(pt)
  return (pt + lt, c * lx - s * ly + px, s * lx + c * ly + py)


def _t2_apply(t: tuple[float, float, float], pts: list[tuple[float, float]]):
  th, tx, ty = t
  c, s = math.cos(th), math.sin(th)
  return [(c * x - s * y + tx, s * x + c * y + ty) for x, y in pts]


def _poly_bbox(poly: list[tuple[float, float]]):
  xs = [p[0] for p in poly]
  ys = [p[1] for p in poly]
  return min(xs), min(ys), max(xs), max(ys)


def _seg_cross_strict(a, b, c, d, eps: float = 1e-9) -> bool:
  def orient(p, q, r):
    return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

  o1, o2 = orient(a, b, c), orient(a, b, d)
  o3, o4 = orient(c, d, a), orient(c, d, b)
  return o1 * o2 < -eps and o3 * o4 < -eps


def _point_in_poly(pt, poly) -> bool:
  x, y = pt
  inside = False
  n = len(poly)
  for i in range(n):
    x1, y1 = poly[i]
    x2, y2 = poly[(i + 1) % n]
    if (y1 > y) != (y2 > y):
      xin = (x2 - x1) * (y - y1) / (y2 - y1) + x1
      if x < xin:
        inside = not inside
  return inside


def _dist_to_boundary(pt, poly) -> float:
  best = float("inf")
  n = len(poly)
  for i in range(n):
    (x1, y1), (x2, y2) = poly[i], poly[(i + 1) % n]
    dx, dy = x2 - x1, y2 - y1
    seg2 = dx * dx + dy * dy
    t = 0.0 if seg2 == 0 else max(0.0, min(1.0, ((pt[0] - x1) * dx + (pt[1] - y1) * dy) / seg2))
    best = min(best, math.hypot(pt[0] - (x1 + t * dx), pt[1] - (y1 + t * dy)))
  return best


def _strictly_inside(pt, poly, eps: float = 1e-6) -> bool:
  return _point_in_poly(pt, poly) and _dist_to_boundary(pt, poly) > eps


def polygons_overlap(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> bool:
  """True when two simple polygons share interior area (edge contact is OK)."""
  ax0, ay0, ax1, ay1 = _poly_bbox(a)
  bx0, by0, bx1, by1 = _poly_bbox(b)
  if ax1 <= bx0 + 1e-9 or bx1 <= ax0 + 1e-9 or ay1 <= by0 + 1e-9 or by1 <= ay0 + 1e-9:
    return False
  na, nb = len(a), len(b)
  for i in range(na):
    for j in range(nb):
      if _seg_cross_strict(a[i], a[(i + 1) % na], b[j], b[(j + 1) % nb]):
        return True
  if any(_strictly_inside(p, b) for p in a) or any(_strictly_inside(p, a) for p in b):
    return True
  ca = (sum(p[0] for p in a) / na, sum(p[1] for p in a) / na)
  cb = (sum(p[0] for p in b) / nb, sum(p[1] for p in b) / nb)
  return _strictly_inside(ca, b) or _strictly_inside(cb, a)


def ifc_footprints(
    raw_map: dict[str, tuple[str, str]],
) -> tuple[list[tuple[str, str, list[tuple[float, float]]]], int]:
  """Extracts world-space 2D footprints of extruded products from STEP entities.

  Supports IFCEXTRUDEDAREASOLID swept rectangle / circle / arbitrary closed
  polyline profiles under IFCLOCALPLACEMENT chains (rotation about Z only).
  Returns ([(label, ifc_type, polygon)], unsupported_representation_count).
  """
  split = DocumentInspector._split_step_args  # pylint: disable=protected-access
  ident = (0.0, 0.0, 0.0)

  def point2(ref):
    item = raw_map.get(ref or "")
    if not item:
      return (0.0, 0.0)
    vals = _step_floats(item[1])
    return (vals[0], vals[1]) if len(vals) >= 2 else (0.0, 0.0)

  def axis_t(ref):
    item = raw_map.get(ref or "")
    if not item or not item[0].startswith("IFCAXIS2PLACEMENT"):
      return ident
    parts = split(item[1])
    if not parts:
      return ident
    x, y = point2(_step_ref(parts[0]))
    dir_tok = parts[2] if item[0] == "IFCAXIS2PLACEMENT3D" and len(parts) > 2 else (
        parts[1] if item[0] == "IFCAXIS2PLACEMENT2D" and len(parts) > 1 else "$"
    )
    theta = 0.0
    d_item = raw_map.get(_step_ref(dir_tok) or "")
    if d_item:
      dv = _step_floats(d_item[1])
      if len(dv) >= 2 and (abs(dv[0]) > 1e-12 or abs(dv[1]) > 1e-12):
        theta = math.atan2(dv[1], dv[0])
    return (theta, x, y)

  def placement_t(ref, depth=0):
    item = raw_map.get(ref or "")
    if not item or item[0] != "IFCLOCALPLACEMENT" or depth > 25:
      return ident
    parts = split(item[1])
    if len(parts) < 2:
      return ident
    parent = placement_t(_step_ref(parts[0]), depth + 1) if _step_ref(parts[0]) else ident
    return _t2_compose(parent, axis_t(_step_ref(parts[1])))

  def polyline_pts(ref):
    item = raw_map.get(ref or "")
    if not item or item[0] != "IFCPOLYLINE":
      return []
    return [point2(r) for r in _step_ref_list(item[1])]

  def profile_poly(ref):
    item = raw_map.get(ref or "")
    if not item:
      return None
    et, args = item
    parts = split(args)
    try:
      if et == "IFCRECTANGLEPROFILEDEF" and len(parts) >= 5:
        xd, yd = float(parts[3]) / 2.0, float(parts[4]) / 2.0
        pts = [(-xd, -yd), (xd, -yd), (xd, yd), (-xd, yd)]
        return _t2_apply(axis_t(_step_ref(parts[2])), pts)
      if et == "IFCCIRCLEPROFILEDEF" and len(parts) >= 4:
        r = float(parts[3])
        pts = [(r * math.cos(2 * math.pi * k / 24), r * math.sin(2 * math.pi * k / 24)) for k in range(24)]
        return _t2_apply(axis_t(_step_ref(parts[2])), pts)
      if et in ("IFCARBITRARYCLOSEDPROFILEDEF", "IFCARBITRARYPROFILEDEFWITHVOIDS") and len(parts) >= 3:
        pts = polyline_pts(_step_ref(parts[2]))
        if len(pts) >= 2 and pts[0] == pts[-1]:
          pts = pts[:-1]
        return pts if len(pts) >= 3 else None
    except (ValueError, IndexError):
      return None
    return None

  out: list[tuple[str, str, list[tuple[float, float]]]] = []
  unsupported = 0
  for eid, (et, args) in raw_map.items():
    if et in FOOTPRINT_SKIP_TYPES or et.startswith("IFCREL"):
      continue
    parts = split(args)
    if len(parts) < 7:
      continue
    place_ref, rep_ref = _step_ref(parts[5]), _step_ref(parts[6])
    if not place_ref or not rep_ref:
      continue
    if raw_map.get(place_ref, ("",))[0] != "IFCLOCALPLACEMENT":
      continue
    pds = raw_map.get(rep_ref)
    if not pds or pds[0] != "IFCPRODUCTDEFINITIONSHAPE":
      continue
    name_tok = parts[2].strip() if len(parts) > 2 else ""
    name = name_tok.strip("'") if name_tok.startswith("'") else ""
    label = name or f"#{eid}"
    world_t = placement_t(place_ref)
    pds_parts = split(pds[1])
    got_poly = False
    for rep_id in _step_ref_list(pds_parts[2] if len(pds_parts) > 2 else ""):
      rep = raw_map.get(rep_id)
      if not rep or rep[0] != "IFCSHAPEREPRESENTATION":
        continue
      rep_parts = split(rep[1])
      for item_id in _step_ref_list(rep_parts[3] if len(rep_parts) > 3 else ""):
        item = raw_map.get(item_id)
        if not item:
          continue
        if item[0] == "IFCEXTRUDEDAREASOLID":
          ex = split(item[1])
          poly = profile_poly(_step_ref(ex[0])) if ex else None
          if poly:
            if len(ex) > 1:
              poly = _t2_apply(axis_t(_step_ref(ex[1])), poly)
            out.append((label, et, _t2_apply(world_t, poly)))
            got_poly = True
        elif item[0] not in ("IFCPOLYLINE", "IFCGEOMETRICSET", "IFCBOUNDINGBOX"):
          unsupported += 1
    if not got_poly:
      continue
    if len(out) >= MAX_FOOTPRINTS:
      break
  return out, unsupported


def ifc_footprint_overlaps(
    footprints: list[tuple[str, str, list[tuple[float, float]]]],
    max_report: int = 12,
) -> list[str]:
  """Returns human-readable lines for each overlapping pair of footprints."""
  lines: list[str] = []
  seen: set[tuple[str, str]] = set()
  for i in range(len(footprints)):
    la, ta, pa = footprints[i]
    for j in range(i + 1, len(footprints)):
      lb, tb, pb = footprints[j]
      if la == lb or (la, lb) in seen or (lb, la) in seen:
        continue
      if polygons_overlap(pa, pb):
        seen.add((la, lb))
        ax0, ay0, ax1, ay1 = _poly_bbox(pa)
        bx0, by0, bx1, by1 = _poly_bbox(pb)
        dx = min(ax1, bx1) - max(ax0, bx0)
        dy = min(ay1, by1) - max(ay0, by0)
        lines.append(
            f"'{la}' ({ta}) overlaps '{lb}' ({tb}); bbox intersection"
            f" {dx:.2f} x {dy:.2f} model units"
        )
        if len(lines) >= max_report:
          return lines
  return lines


class EngineeringLedger:
  """Structured in-memory engineering state persisted to serve-side `/tmp`.

  Tracks discovered workspace assets, hard/soft/objective constraints,
  deliverables, verified calculations, and open questions without creating any
  files inside the task container.
  """

  def __init__(self, session_id: str = "default"):
    self.assets: dict[str, dict[str, Any]] = {}
    self.constraints: dict[str, dict[str, Any]] = {}
    self.deliverables: dict[str, dict[str, Any]] = {}
    self.calculations: dict[str, dict[str, Any]] = {}
    self.open_questions: list[str] = []
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", session_id)[:48] or "default"
    self._path = os.path.join(
        tempfile.gettempdir(), f"ple_forge_ledger_{os.getpid()}_{safe_id}.json"
    )

  def _persist(self) -> None:
    try:
      payload = {
          "assets": self.assets,
          "constraints": self.constraints,
          "deliverables": self.deliverables,
          "calculations": self.calculations,
          "open_questions": self.open_questions,
      }
      with open(self._path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    except OSError:
      pass

  def update(self, args: dict[str, Any]) -> str:
    """Applies a structured ledger mutation or returns the current snapshot."""
    action = str(args.get("action") or "get").strip().lower()
    if action == "get":
      return self.render_compact(max_chars=MAX_OUTPUT_CHARS) or "(ledger is empty)"

    if action == "upsert_asset":
      path = str(args.get("key") or args.get("path") or "").strip()
      if not path:
        return "error: upsert_asset requires 'key' (file path)"
      self.assets[path] = {
          "summary": str(args.get("summary") or args.get("value") or "")[:600],
          "key_facts": str(args.get("details") or "")[:1200],
      }
      self._persist()
      return f"recorded asset {path} (total assets: {len(self.assets)})"

    if action == "upsert_constraint":
      cid = str(args.get("key") or "").strip()
      if not cid:
        return "error: upsert_constraint requires 'key' (constraint id)"
      self.constraints[cid] = {
          "kind": str(args.get("kind") or "hard").lower(),
          "text": str(args.get("summary") or args.get("value") or "")[:600],
          "source": str(args.get("source") or "")[:200],
          "status": str(args.get("status") or "pending").lower(),
          "evidence": str(args.get("details") or "")[:600],
      }
      self._persist()
      return (
          f"recorded constraint {cid} [{self.constraints[cid]['kind']}/"
          f"{self.constraints[cid]['status']}] (total: {len(self.constraints)})"
      )

    if action == "upsert_deliverable":
      path = str(args.get("key") or args.get("path") or "").strip()
      if not path:
        return "error: upsert_deliverable requires 'key' (deliverable path)"
      self.deliverables[path] = {
          "format": str(args.get("kind") or "")[:100],
          "status": str(args.get("status") or "pending").lower(),
          "requirements": str(args.get("summary") or args.get("value") or "")[:600],
          "notes": str(args.get("details") or "")[:600],
      }
      self._persist()
      return (
          f"recorded deliverable {path} [{self.deliverables[path]['status']}]"
          f" (total: {len(self.deliverables)})"
      )

    if action == "upsert_calculation":
      name = str(args.get("key") or "").strip()
      if not name:
        return "error: upsert_calculation requires 'key' (calculation name)"
      self.calculations[name] = {
          "value": str(args.get("value") or args.get("summary") or "")[:400],
          "units": str(args.get("kind") or "")[:80],
          "source": str(args.get("source") or "")[:200],
          "status": str(args.get("status") or "verified").lower(),
          "details": str(args.get("details") or "")[:600],
      }
      self._persist()
      return (
          f"recorded calculation {name} = {self.calculations[name]['value']}"
          f" {self.calculations[name]['units']}".strip()
      )

    if action == "set_open_questions":
      raw = args.get("details") or args.get("summary") or ""
      if isinstance(raw, list):
        self.open_questions = [str(x)[:300] for x in raw if str(x).strip()][:20]
      else:
        self.open_questions = [
            line.strip("-* \t")[:300]
            for line in str(raw).splitlines()
            if line.strip()
        ][:20]
      self._persist()
      return f"updated open_questions ({len(self.open_questions)} items)"

    if action == "remove":
      section = str(args.get("kind") or "").lower()
      key = str(args.get("key") or "").strip()
      bucket = {
          "asset": self.assets,
          "constraint": self.constraints,
          "deliverable": self.deliverables,
          "calculation": self.calculations,
      }.get(section)
      if bucket is None:
        return "error: remove requires kind in {asset, constraint, deliverable, calculation}"
      removed = bucket.pop(key, None) is not None
      self._persist()
      return f"removed {section}:{key}" if removed else f"{section}:{key} not found"

    return (
        f"error: unknown action {action!r}; use get, upsert_asset,"
        " upsert_constraint, upsert_deliverable, upsert_calculation,"
        " set_open_questions, or remove"
    )

  def is_empty(self) -> bool:
    return not (
        self.assets
        or self.constraints
        or self.deliverables
        or self.calculations
        or self.open_questions
    )

  def render_compact(self, max_chars: int = 12_000) -> str:
    """Renders a concise Markdown snapshot for compaction and auditing."""
    if self.is_empty():
      return ""
    lines: list[str] = ["## Engineering Ledger Snapshot"]
    if self.deliverables:
      lines.append("### Deliverables")
      for path, item in self.deliverables.items():
        fmt = f" ({item['format']})" if item.get("format") else ""
        lines.append(
            f"- [{item['status'].upper()}] `{path}`{fmt}: {item['requirements']}"
            + (f" | Notes: {item['notes']}" if item.get("notes") else "")
        )
    if self.constraints:
      lines.append("### Constraints & Objectives")
      for cid, item in self.constraints.items():
        src = f" [src: {item['source']}]" if item.get("source") else ""
        ev = f" | Check: {item['evidence']}" if item.get("evidence") else ""
        lines.append(
            f"- `{cid}` ({item['kind'].upper()} / {item['status'].upper()}):"
            f" {item['text']}{src}{ev}"
        )
    if self.calculations:
      lines.append("### Verified Calculations")
      for name, item in self.calculations.items():
        units = f" {item['units']}" if item.get("units") else ""
        src = f" [src: {item['source']}]" if item.get("source") else ""
        det = f" ({item['details']})" if item.get("details") else ""
        lines.append(
            f"- `{name}` [{item['status']}]: {item['value']}{units}{src}{det}"
        )
    if self.assets:
      lines.append("### Indexed Files / Assets")
      for path, item in self.assets.items():
        facts = f" | {item['key_facts']}" if item.get("key_facts") else ""
        lines.append(f"- `{path}`: {item['summary']}{facts}")
    if self.open_questions:
      lines.append("### Open Questions")
      for q in self.open_questions:
        lines.append(f"- {q}")
    return _clip("\n".join(lines), max_chars)


class DocumentInspector:
  """Fetches and inspects engineering documents inside the serve container."""

  def __init__(self, session: taskbridge.Session):
    self.session = session
    self._cache: collections.OrderedDict[str, bytes] = collections.OrderedDict()

  def _resolve(self, path: str) -> str:
    return (
        path
        if path.startswith("/")
        else posixpath.join(self.session.workdir, path)
    )

  async def _fetch(self, path: str, refresh: bool = False) -> tuple[str, bytes]:
    full = self._resolve(path)
    if not refresh and full in self._cache:
      self._cache.move_to_end(full)
      return full, self._cache[full]
    data = await self.session.read_file(full)
    self._cache[full] = data
    self._cache.move_to_end(full)
    while len(self._cache) > MAX_CACHE_FILES:
      self._cache.popitem(last=False)
    return full, data

  async def inspect(
      self,
      path: str,
      mode: str = "summary",
      query: str = "",
      pages: str = "",
      sheet: str = "",
      refresh: bool = False,
  ) -> str:
    """Inspects PDF, XLSX, DOCX, DXF, IFC, ZIP, CSV, text files, or directories."""
    full = self._resolve(path)
    mode = (mode or "summary").strip().lower()
    if full.endswith("/") or (not posixpath.splitext(full)[1] and mode in ("summary", "search")):
      dir_res = await self._maybe_inspect_dir(full, mode, query)
      if dir_res is not None:
        return dir_res
    full, data = await self._fetch(path, refresh=refresh)
    ext = posixpath.splitext(full)[1].lower()
    try:
      if ext == ".pdf":
        return await asyncio.to_thread(
            self._inspect_pdf, full, data, mode, query, pages
        )
      if ext in (".xlsx", ".xlsm"):
        return await asyncio.to_thread(
            self._inspect_xlsx, full, data, mode, query, sheet
        )
      if ext == ".docx":
        return await asyncio.to_thread(
            self._inspect_docx, full, data, mode, query
        )
      if ext == ".dxf":
        return await asyncio.to_thread(
            self._inspect_dxf, full, data, mode, query
        )
      if ext == ".ifc":
        return await asyncio.to_thread(
            self._inspect_ifc, full, data, mode, query
        )
      if ext == ".zip":
        return await asyncio.to_thread(self._inspect_zip, full, data, query)
      if ext in (".csv", ".tsv"):
        return await asyncio.to_thread(
            self._inspect_csv, full, data, ext == ".tsv", mode, query
        )
      return await asyncio.to_thread(self._inspect_text, full, data, mode, query)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      return f"error: could not inspect {path} ({type(exc).__name__}: {exc})"

  async def _maybe_inspect_dir(
      self, full: str, mode: str, query: str
  ) -> str | None:
    """If `full` is a directory in the task container, summarize or search it."""
    if not hasattr(self.session, "exec"):
      return None
    chk = await self.session.exec(
        f"test -d {shlex.quote(full)} && echo IS_DIR || echo NOT_DIR", 15
    )
    if "IS_DIR" not in (chk.get("output") or ""):
      return None
    if mode == "search" and query:
      # Fast read-only multi-file search inside the task container (text/csv/xml/json/pdf/xlsx/dxf/docx)
      py_code = (
          "import os, re, sys\n"
          f"root = {json.dumps(full)}\n"
          f"pat = re.compile({json.dumps(query)}, re.I)\n"
          "hits = []\n"
          "skip_ext = {'.ply','.png','.jpg','.jpeg','.gif','.mp4','.bin','.pyc','.so','.o','.zip'}\n"
          "for dp, dirs, files in os.walk(root):\n"
          "  dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d != '__pycache__')\n"
          "  for fn in sorted(files):\n"
          "    p = os.path.join(dp, fn)\n"
          "    rel = os.path.relpath(p, root)\n"
          "    ext = os.path.splitext(fn)[1].lower()\n"
          "    if ext in skip_ext:\n"
          "      continue\n"
          "    try:\n"
          "      if os.path.getsize(p) > 25_000_000:\n"
          "        continue\n"
          "      if ext == '.pdf':\n"
          "        import fitz\n"
          "        doc = fitz.open(p)\n"
          "        for i, pg in enumerate(doc):\n"
          "          t = pg.get_text('text') or ''\n"
          "          m = pat.search(t)\n"
          "          if m:\n"
          "            sn = ' '.join(t[max(0,m.start()-90):m.end()+150].split())\n"
          "            hits.append(f'{rel} [p.{i+1}]: ...{sn}...')\n"
          "            if len(hits) >= 40: break\n"
          "        doc.close()\n"
          "      elif ext in ('.xlsx', '.xlsm'):\n"
          "        import openpyxl\n"
          "        wb = openpyxl.load_workbook(p, data_only=True, read_only=True)\n"
          "        for snm in wb.sheetnames:\n"
          "          ws = wb[snm]\n"
          "          for r_idx, row in enumerate(ws.iter_rows(values_only=True), 1):\n"
          "            line = ' | '.join('' if v is None else str(v) for v in row if v is not None)\n"
          "            if line and pat.search(line):\n"
          "              hits.append(f'{rel} [{snm}!R{r_idx}]: {line[:220]}')\n"
          "              if len(hits) >= 40: break\n"
          "          if len(hits) >= 40: break\n"
          "        wb.close()\n"
          "      elif ext == '.docx':\n"
          "        import docx\n"
          "        d = docx.Document(p)\n"
          "        for i, para in enumerate(d.paragraphs):\n"
          "          if para.text and pat.search(para.text):\n"
          "            hits.append(f'{rel} [P{i+1}]: {para.text.strip()[:220]}')\n"
          "            if len(hits) >= 40: break\n"
          "      else:\n"
          "        with open(p, 'rb') as fh:\n"
          "          raw = fh.read(2_000_000)\n"
          "        if b'\\0' in raw[:4096]:\n"
          "          continue\n"
          "        for i, ln in enumerate(raw.decode('utf-8','replace').splitlines(), 1):\n"
          "          if pat.search(ln):\n"
          "            hits.append(f'{rel} [L{i}]: {ln.strip()[:220]}')\n"
          "            if len(hits) >= 40: break\n"
          "    except Exception:\n"
          "      pass\n"
          "    if len(hits) >= 40: break\n"
          "  if len(hits) >= 40: break\n"
          "print(f'DIR SEARCH {root} | query={sys.argv[1]!r} | hits={len(hits)}')\n"
          "for h in hits: print('  -', h)\n"
      )
      res = await self.session.exec(
          f"python3 -c {shlex.quote(py_code)} {shlex.quote(query)}", 60
      )
      return _clip(res.get("output") or "(no directory search output)")

    # Directory summary mode: structured file inventory with sizes and archive flags
    inv_code = (
        "import os\n"
        f"root = {json.dumps(full)}\n"
        "rows = []\n"
        "for dp, dirs, files in os.walk(root):\n"
        "  dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d != '__pycache__')\n"
        "  for fn in sorted(files):\n"
        "    p = os.path.join(dp, fn)\n"
        "    rel = os.path.relpath(p, root)\n"
        "    try: sz = os.path.getsize(p)\n"
        "    except OSError: sz = -1\n"
        "    flag = ' [ARCHIVE/SUPERSEDED]' if any(k in rel.lower() for k in ('archive','superseded','obsolete','old_rev')) else ''\n"
        "    rows.append(f'  - {rel} ({sz:,} B){flag}')\n"
        "    if len(rows) >= 250: break\n"
        "  if len(rows) >= 250: break\n"
        "print(f'DIR: {root} | files={len(rows)}')\n"
        "print('\\n'.join(rows) or '(empty directory)')\n"
    )
    res = await self.session.exec(f"python3 -c {shlex.quote(inv_code)}", 30)
    return _clip(res.get("output") or "(empty directory)")

  def _inspect_pdf(
      self, path: str, data: bytes, mode: str, query: str, pages: str
  ) -> str:
    try:
      import fitz  # pylint: disable=g-import-not-at-top
    except ImportError:
      return "error: pymupdf (fitz) is not installed in serve container"
    doc = fitz.open(stream=data, filetype="pdf")
    try:
      total = len(doc)
      if mode == "search" and query:
        pattern = re.compile(query, re.I)
        hits: list[str] = []
        for idx in range(total):
          text = doc[idx].get_text("text") or ""
          for m in pattern.finditer(text):
            start = max(0, m.start() - 160)
            end = min(len(text), m.end() + 240)
            snippet = " ".join(text[start:end].split())
            hits.append(f"[p.{idx + 1}] ...{snippet}...")
            if len(hits) >= 40:
              break
          if len(hits) >= 40:
            break
        if not hits:
          return f"PDF {path} ({total} pages): no text match for {query!r}"
        return _clip(
            f"PDF {path} ({total} pages), {len(hits)} match(es) for {query!r}:\n"
            + "\n".join(hits)
        )

      if mode == "pages":
        indices = _parse_page_spec(pages, total)
        out = [f"PDF {path} ({total} pages total)"]
        for idx in indices:
          page = doc[idx]
          rect = page.rect
          w_in, h_in = rect.width / 72.0, rect.height / 72.0
          text = (page.get_text("text") or "").strip()
          imgs = len(page.get_images())
          out.append(
              f"\n--- Page {idx + 1}/{total} ({w_in:.1f}x{h_in:.1f} in,"
              f" images={imgs}) ---\n{text or '(no extractable text; may be scanned drawing/image)'}"
          )
        return _clip("\n".join(out))

      # summary mode
      toc = doc.get_toc(simple=True)[:30]
      sizes = collections.Counter(
          f"{p.rect.width / 72.0:.1f}x{p.rect.height / 72.0:.1f}in" for p in doc
      )
      out = [
          f"PDF: {path} | pages={total} | size={len(data)} bytes | page_sizes={dict(sizes)}"
      ]
      if toc:
        out.append("TOC:")
        for level, title, pno in toc:
          out.append(f"  {'  ' * (level - 1)}- p.{pno}: {title}")
      for idx in range(min(total, 3)):
        txt = (doc[idx].get_text("text") or "").strip()
        imgs = len(doc[idx].get_images())
        preview = txt[:1500] if txt else "(no text layer; likely raster/drawing)"
        out.append(f"\n[Page {idx + 1} preview | images={imgs}]\n{preview}")
      return _clip("\n".join(out))
    finally:
      doc.close()

  def _inspect_xlsx(
      self, path: str, data: bytes, mode: str, query: str, sheet: str
  ) -> str:
    try:
      import openpyxl  # pylint: disable=g-import-not-at-top
    except ImportError:
      return "error: openpyxl is not installed in serve container"
    wb_val = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    wb_frm = openpyxl.load_workbook(io.BytesIO(data), data_only=False)
    try:
      names = wb_val.sheetnames
      if mode == "audit":
        errors: list[str] = []
        uncached_formulas = 0
        header_only_sheets: list[str] = []
        sheet_row_counts: dict[str, int] = {}
        for sname in names:
          ws_v, ws_f = wb_val[sname], wb_frm[sname]
          non_empty_rows = 0
          for row_v, row_f in zip(ws_v.iter_rows(), ws_f.iter_rows()):
            row_has_data = False
            for cv, cf in zip(row_v, row_f):
              if cv.value is not None or cf.value is not None:
                row_has_data = True
              v_str = "" if cv.value is None else str(cv.value)
              f_str = "" if cf.value is None else str(cf.value)
              if any(tok in v_str for tok in EXCEL_ERROR_TOKENS):
                errors.append(f"{sname}!{cv.coordinate}: value={v_str} formula={f_str}")
              elif f_str.startswith("=") and cv.value is None:
                uncached_formulas += 1
            if row_has_data:
              non_empty_rows += 1
          sheet_row_counts[sname] = non_empty_rows
          if non_empty_rows <= 1:
            header_only_sheets.append(f"{sname}({non_empty_rows}r)")
        out = [
            f"XLSX Audit: {path} | sheets={names} | formula_errors={len(errors)}"
            f" | uncached_formulas={uncached_formulas}"
            f" | header_only_sheets={len(header_only_sheets)}"
        ]
        if header_only_sheets:
          is_critical_empty = (
              len(header_only_sheets) == len(names)
              or (len(header_only_sheets) >= 2 and len(header_only_sheets) * 2 >= len(names))
          )
          sev = "[CRITICAL]" if is_critical_empty else "[WARNING]"
          out.append(
              f"{sev} Empty or header-only worksheet(s) (<=1 non-empty row):"
              f" {', '.join(header_only_sheets[:20])}"
          )
        if errors:
          out.append("Formula errors (first 50):")
          out.extend(f"  - {e}" for e in errors[:50])
        elif uncached_formulas:
          out.append(
              "Note: uncached_formulas > 0 means formulas exist without saved"
              " cached values; recalculate with LibreOffice if graders read"
              " cached values."
          )
        elif not header_only_sheets:
          out.append("No Excel formula errors or empty sheets detected.")
        return _clip("\n".join(out))

      if mode == "search" and query:
        pattern = re.compile(query, re.I)
        hits: list[str] = []
        target_sheets = [sheet] if sheet and sheet in names else names
        for sname in target_sheets:
          ws_v, ws_f = wb_val[sname], wb_frm[sname]
          for row_v, row_f in zip(ws_v.iter_rows(), ws_f.iter_rows()):
            for cv, cf in zip(row_v, row_f):
              v_str = "" if cv.value is None else str(cv.value)
              f_str = "" if cf.value is None else str(cf.value)
              if pattern.search(v_str) or pattern.search(f_str):
                extra = f" (formula: {f_str})" if f_str.startswith("=") else ""
                hits.append(f"{sname}!{cv.coordinate}: {v_str}{extra}")
                if len(hits) >= 80:
                  break
            if len(hits) >= 80:
              break
        return _clip(
            f"XLSX {path}: {len(hits)} match(es) for {query!r}:\n"
            + ("\n".join(hits) or "(no matches)")
        )

      if mode == "sheet":
        sname = sheet if sheet in names else names[0]
        ws_v, ws_f = wb_val[sname], wb_frm[sname]
        max_r = min(ws_v.max_row or 0, 120)
        max_c = min(ws_v.max_column or 0, 30)
        out = [
            f"XLSX {path} | Sheet '{sname}' (rows={ws_v.max_row},"
            f" cols={ws_v.max_column}; showing up to {max_r}x{max_c})"
        ]
        for r in range(1, max_r + 1):
          cells = []
          non_empty = False
          for c in range(1, max_c + 1):
            cv = ws_v.cell(r, c).value
            cf = ws_f.cell(r, c).value
            if cv is not None or cf is not None:
              non_empty = True
            if isinstance(cf, str) and cf.startswith("="):
              cells.append(f"{cv} [{cf}]")
            else:
              cells.append("" if cv is None else str(cv))
          if non_empty:
            out.append(f"R{r}: " + " | ".join(cells).rstrip(" |"))
        return _clip("\n".join(out))

      # summary mode
      out = [f"XLSX: {path} | sheets ({len(names)}): {', '.join(names)}"]
      for sname in names[:15]:
        ws_v = wb_val[sname]
        out.append(f"\n--- Sheet '{sname}' ({ws_v.max_row}x{ws_v.max_column}) ---")
        shown = 0
        for r in range(1, min((ws_v.max_row or 0) + 1, 25)):
          vals = [
              "" if ws_v.cell(r, c).value is None else str(ws_v.cell(r, c).value)[:60]
              for c in range(1, min((ws_v.max_column or 0) + 1, 16))
          ]
          if any(vals):
            out.append(f"R{r}: " + " | ".join(vals).rstrip(" |"))
            shown += 1
            if shown >= 12:
              break
      return _clip("\n".join(out))
    finally:
      wb_val.close()
      wb_frm.close()

  def _inspect_docx(
      self, path: str, data: bytes, mode: str, query: str
  ) -> str:
    try:
      import docx  # pylint: disable=g-import-not-at-top
    except ImportError:
      return "error: python-docx is not installed in serve container"
    doc = docx.Document(io.BytesIO(data))
    paras = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    tables_md: list[str] = []
    for ti, tbl in enumerate(doc.tables):
      rows_txt = []
      for row in tbl.rows[:40]:
        rows_txt.append(" | ".join(" ".join(c.text.split()) for c in row.cells))
      tables_md.append(f"[Table {ti + 1} ({len(tbl.rows)}x{len(tbl.columns)})]\n" + "\n".join(rows_txt))

    if mode == "search" and query:
      pat = re.compile(query, re.I)
      hits = [f"P{i+1}: {p}" for i, p in enumerate(paras) if pat.search(p)][:40]
      for t in tables_md:
        if pat.search(t):
          hits.append(t[:1500])
      return _clip(
          f"DOCX {path}: {len(hits)} match(es) for {query!r}:\n"
          + ("\n".join(hits) or "(no matches)")
      )

    if mode == "full":
      out = [f"DOCX {path} | paragraphs={len(paras)} | tables={len(doc.tables)}"]
      out.extend(paras)
      out.extend(tables_md)
      return _clip("\n\n".join(out))

    headings = [
        p.text.strip()
        for p in doc.paragraphs
        if p.text.strip() and (p.style and "heading" in p.style.name.lower())
    ]
    out = [
        f"DOCX: {path} | paragraphs={len(paras)} | tables={len(doc.tables)}",
        "Headings: " + (", ".join(headings[:30]) or "(none styled)"),
        "\nFirst paragraphs:\n" + "\n".join(paras[:20]),
    ]
    if tables_md:
      out.append("\nTables preview:\n" + "\n\n".join(tables_md[:5]))
    return _clip("\n".join(out))

  @staticmethod
  def _dxf_entity_coords(e: Any) -> str:
    """Returns compact (x,y) or bounding-box coordinates for a DXF entity."""
    kind = e.dxftype()
    try:
      if kind in ("TEXT", "MTEXT", "INSERT"):
        pt = e.dxf.insert
        return f"@({pt.x:.2f},{pt.y:.2f})"
      if kind == "LINE":
        s, t = e.dxf.start, e.dxf.end
        return f"({s.x:.2f},{s.y:.2f})->({t.x:.2f},{t.y:.2f})"
      if kind == "CIRCLE":
        c = e.dxf.center
        return f"center=({c.x:.2f},{c.y:.2f}) r={e.dxf.radius:.2f}"
      if kind == "ARC":
        c = e.dxf.center
        return (
            f"center=({c.x:.2f},{c.y:.2f}) r={e.dxf.radius:.2f}"
            f" ang=[{e.dxf.start_angle:.1f},{e.dxf.end_angle:.1f}]"
        )
      if kind == "LWPOLYLINE":
        pts = list(e.get_points("xy"))
        if pts:
          xs = [p[0] for p in pts]
          ys = [p[1] for p in pts]
          closed = "closed" if e.closed else "open"
          return (
              f"n={len(pts)} {closed} bbox=({min(xs):.2f},{min(ys):.2f})"
              f"..({max(xs):.2f},{max(ys):.2f})"
          )
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    return ""

  def _inspect_dxf(
      self, path: str, data: bytes, mode: str, query: str
  ) -> str:
    try:
      import ezdxf  # pylint: disable=g-import-not-at-top
    except ImportError:
      return "error: ezdxf is not installed in serve container"
    text_stream = io.StringIO(data.decode("utf-8", "replace"))
    doc = ezdxf.read(text_stream)
    msp = doc.modelspace()
    type_counts = collections.Counter(e.dxftype() for e in msp)
    layer_counts = collections.Counter(e.dxf.layer for e in msp)
    insunits = doc.header.get("$INSUNITS", "unset")

    if mode in ("text", "search", "layer"):
      pat = re.compile(query, re.I) if query else None
      layer_match = bool(
          pat and any(pat.search(lyr) for lyr in layer_counts)
      )
      items: list[str] = []
      for e in msp:
        kind = e.dxftype()
        lyr = e.dxf.layer
        val = ""
        if kind == "TEXT":
          val = e.dxf.text
        elif kind == "MTEXT":
          val = e.plain_text()
        elif kind == "DIMENSION":
          val = e.dxf.text or str(getattr(e, "measurement", ""))
        elif kind == "INSERT":
          attribs = [f"{a.dxf.tag}={a.dxf.text}" for a in e.attribs]
          val = (
              f"BLOCK {e.dxf.name}: " + ", ".join(attribs)
              if attribs
              else f"BLOCK {e.dxf.name}"
          )
        coords = self._dxf_entity_coords(e)
        if val:
          clean = " ".join(val.split())
          if pat is None or pat.search(clean) or pat.search(lyr):
            pos = f" {coords}" if coords else ""
            items.append(f"[{lyr} | {kind}{pos}] {clean}")
        elif (mode == "layer" or layer_match) and pat and pat.search(lyr) and coords:
          items.append(f"[{lyr} | {kind}] {coords}")
        if len(items) >= 140:
          break
      return _clip(
          f"DXF {path} (ver={doc.dxfversion}, $INSUNITS={insunits}):"
          f" {len(items)} item(s):\n"
          + ("\n".join(items) or "(none)")
      )

    # Compute rough modelspace extents from key point-bearing entities
    xs: list[float] = []
    ys: list[float] = []
    for e in msp:
      k = e.dxftype()
      try:
        if k == "LINE":
          xs.extend([e.dxf.start.x, e.dxf.end.x])
          ys.extend([e.dxf.start.y, e.dxf.end.y])
        elif k == "LWPOLYLINE":
          for px, py in e.get_points("xy"):
            xs.append(px)
            ys.append(py)
        elif k in ("TEXT", "MTEXT", "INSERT"):
          xs.append(e.dxf.insert.x)
          ys.append(e.dxf.insert.y)
        elif k in ("CIRCLE", "ARC"):
          xs.append(e.dxf.center.x)
          ys.append(e.dxf.center.y)
      except Exception:  # pylint: disable=broad-exception-caught
        pass
    extents = (
        f"({min(xs):.2f}, {min(ys):.2f}) .. ({max(xs):.2f}, {max(ys):.2f})"
        if xs and ys
        else "unknown"
    )
    out = [
        f"DXF: {path} | version={doc.dxfversion} | $INSUNITS={insunits}"
        f" | entities={sum(type_counts.values())} | extents={extents}",
        f"Entity types: {dict(type_counts.most_common(20))}",
        f"Layers ({len(layer_counts)}): {dict(layer_counts.most_common(40))}",
        f"Blocks ({len(doc.blocks)}): {[b.name for b in doc.blocks if not b.name.startswith('*')][:30]}",
    ]
    return _clip("\n".join(out))

  @staticmethod
  def _parse_ifc_psets(text: str) -> tuple[dict[str, str], dict[str, dict[str, dict[str, str]]]]:
    """Lightweight STEP parser mapping element_id -> {pset_name: {prop: val}}."""
    # Join multi-line STEP entities cleanly
    raw_map: dict[str, tuple[str, str]] = {}
    for m in re.finditer(r"#(\d+)\s*=\s*(IFC[A-Z0-9_]+)\s*\(([^;]*)\)\s*;", text):
      raw_map[m.group(1)] = (m.group(2), m.group(3))

    def _first_str(arg_str: str) -> str:
      s = re.search(r"'((?:[^']|'')*)'", arg_str)
      return s.group(1).replace("''", "'") if s else ""

    def _elem_label(eid: str) -> str:
      item = raw_map.get(eid)
      if not item:
        return f"#{eid}"
      etype, args = item
      strs = re.findall(r"'((?:[^']|'')*)'", args)
      # Usually arg0=GlobalId, arg2=Name (or second quoted string)
      name = strs[1] if len(strs) >= 2 else (strs[0] if strs else "")
      return f"{etype}#{eid}({name})" if name else f"{etype}#{eid}"

    # 1. IFCPROPERTYSINGLEVALUE(#id -> (name, value))
    props: dict[str, tuple[str, str]] = {}
    for eid, (etype, args) in raw_map.items():
      if etype == "IFCPROPERTYSINGLEVALUE":
        pname = _first_str(args)
        # NominalValue is the 3rd arg, e.g. IFCLABEL('North') or IFCREAL(28.0)
        vm = re.search(r"IFC[A-Z0-9_]+\(([^)]*)\)", args)
        pval = vm.group(1).strip("' ") if vm else ""
        if pname:
          props[eid] = (pname, pval)

    # 2. IFCPROPERTYSET(#id -> (pset_name, {prop: val}))
    psets: dict[str, tuple[str, dict[str, str]]] = {}
    for eid, (etype, args) in raw_map.items():
      if etype == "IFCPROPERTYSET":
        strs = re.findall(r"'((?:[^']|'')*)'", args)
        pset_name = strs[1] if len(strs) >= 2 else (strs[0] if strs else f"Pset#{eid}")
        ref_list = re.search(r"\((#[0-9,\s#]+)\)", args)
        pdict: dict[str, str] = {}
        if ref_list:
          for pid in re.findall(r"#(\d+)", ref_list.group(1)):
            if pid in props:
              k, v = props[pid]
              pdict[k] = v
        psets[eid] = (pset_name, pdict)

    # 3. IFCRELDEFINESBYPROPERTIES -> bind elements to psets
    elem_labels: dict[str, str] = {}
    elem_psets: dict[str, dict[str, dict[str, str]]] = {}
    for _, (etype, args) in raw_map.items():
      if etype == "IFCRELDEFINESBYPROPERTIES":
        m = re.search(r"\((#[0-9,\s#]+)\)\s*,\s*#(\d+)\s*$", args)
        if not m:
          continue
        pset_id = m.group(2)
        if pset_id not in psets:
          continue
        pset_name, pdict = psets[pset_id]
        for obj_id in re.findall(r"#(\d+)", m.group(1)):
          elem_labels[obj_id] = _elem_label(obj_id)
          elem_psets.setdefault(obj_id, {})[pset_name] = pdict
    return elem_labels, elem_psets

  @staticmethod
  def _split_step_args(arg_str: str) -> list[str]:
    """Splits top-level STEP entity arguments respecting quotes and parens."""
    args: list[str] = []
    buf: list[str] = []
    depth = 0
    in_str = False
    i = 0
    n = len(arg_str)
    while i < n:
      ch = arg_str[i]
      if in_str:
        buf.append(ch)
        if ch == "'":
          if i + 1 < n and arg_str[i + 1] == "'":
            buf.append("'")
            i += 1
          else:
            in_str = False
      else:
        if ch == "'":
          in_str = True
          buf.append(ch)
        elif ch == "(":
          depth += 1
          buf.append(ch)
        elif ch == ")":
          depth = max(0, depth - 1)
          buf.append(ch)
        elif ch == "," and depth == 0:
          args.append("".join(buf).strip())
          buf = []
        else:
          buf.append(ch)
      i += 1
    if buf or args:
      args.append("".join(buf).strip())
    return args

  def _audit_ifc(self, path: str, text: str, schema_name: str, entities: collections.Counter) -> str:
    """Validates IFC STEP structure, IFCPROJECT UnitsInContext, and length units."""
    critical: list[str] = []
    warnings: list[str] = []
    if "ISO-10303-21;" not in text or "DATA;" not in text:
      critical.append("[CRITICAL] Missing STEP ISO-10303-21 header or DATA section.")
    if schema_name == "unknown":
      critical.append("[CRITICAL] Missing FILE_SCHEMA declaration (e.g. IFC4 or IFC2X3).")

    # Index entity id -> (type, args)
    raw_map: dict[str, tuple[str, str]] = {}
    for m in re.finditer(r"#(\d+)\s*=\s*(IFC[A-Z0-9_]+)\s*\(([^;]*)\)\s*;", text):
      raw_map[m.group(1)] = (m.group(2), m.group(3))

    projects = [(eid, args) for eid, (et, args) in raw_map.items() if et == "IFCPROJECT"]
    if not projects:
      critical.append("[CRITICAL] Missing IFCPROJECT entity.")
    else:
      for eid, args in projects:
        parts = self._split_step_args(args)
        if len(parts) < 9:
          critical.append(
              f"[CRITICAL] IFCPROJECT#{eid} has only {len(parts)} attributes"
              " (expected 9; missing 9th attribute UnitsInContext). Use"
              " ifcopenshell.api('unit.assign_unit') or pass all 9 attributes."
          )
        else:
          unit_ref = parts[8].strip()
          m_ref = re.fullmatch(r"#(\d+)", unit_ref)
          if not m_ref:
            critical.append(
                f"[CRITICAL] IFCPROJECT#{eid} UnitsInContext (arg 9) is"
                f" {unit_ref!r}; must reference an IFCUNITASSIGNMENT entity."
            )
          elif m_ref.group(1) not in raw_map or raw_map[m_ref.group(1)][0] != "IFCUNITASSIGNMENT":
            critical.append(
                f"[CRITICAL] IFCPROJECT#{eid} UnitsInContext {unit_ref} does not"
                " point to a valid IFCUNITASSIGNMENT."
            )

    if entities.get("IFCUNITASSIGNMENT", 0) == 0:
      critical.append("[CRITICAL] Missing IFCUNITASSIGNMENT entity (no units assigned).")

    has_length_unit = any(
        et in ("IFCSIUNIT", "IFCCONVERSIONBASEDUNIT") and ".LENGTHUNIT." in args.upper()
        for et, args in raw_map.values()
    )
    if not has_length_unit:
      critical.append(
          "[CRITICAL] Missing LENGTHUNIT definition (no IFCSIUNIT or"
          " IFCCONVERSIONBASEDUNIT with .LENGTHUNIT.)."
      )

    if not any(
        entities.get(k, 0) > 0
        for k in ("IFCSITE", "IFCBUILDING", "IFCBUILDINGSTOREY")
    ):
      warnings.append(
          "[WARNING] No spatial container (IFCSITE / IFCBUILDING /"
          " IFCBUILDINGSTOREY) found."
      )

    footprints, unsupported_reps = ifc_footprints(raw_map)
    overlap_lines = ifc_footprint_overlaps(footprints) if len(footprints) >= 2 else []
    for line in overlap_lines:
      warnings.append(
          "[WARNING] 2D footprint overlap (plan view): " + line +
          ". Buildings, roads, and equipment pads must not share interior"
          " area unless the task explicitly allows it — verify and fix."
      )

    out = [
        f"IFC Audit: {path} | schema={schema_name} | entities={sum(entities.values())}"
        f" | footprints={len(footprints)} | unsupported_reps={unsupported_reps}"
        f" | critical={len(critical)} | warnings={len(warnings)}"
    ]
    if critical or warnings:
      out.extend(f"  ! {msg}" for msg in critical + warnings)
    else:
      out.append(
          "IFC STEP structure, IFCPROJECT UnitsInContext, and LENGTHUNIT checks PASSED."
      )
    return _clip("\n".join(out))

  def _inspect_ifc(
      self, path: str, data: bytes, mode: str, query: str
  ) -> str:
    text = data.decode("utf-8", "replace")
    schema = re.search(r"FILE_SCHEMA\s*\(\s*\(\s*'([^']+)'", text)
    schema_name = schema.group(1) if schema else "unknown"
    entities = collections.Counter(
        re.findall(r"#\d+\s*=\s*(IFC[A-Z0-9_]+)\s*\(", text)
    )
    if mode == "audit":
      return self._audit_ifc(path, text, schema_name, entities)
    if mode == "psets":
      elem_labels, elem_psets = self._parse_ifc_psets(text)
      pat = re.compile(query, re.I) if query else None
      rows: list[str] = []
      for eid, pmap in sorted(
          elem_psets.items(), key=lambda kv: elem_labels.get(kv[0], kv[0])
      ):
        label = elem_labels.get(eid, f"#{eid}")
        body = "; ".join(
            f"{pn}=" + "{" + ", ".join(f"{k}:{v}" for k, v in pv.items()) + "}"
            for pn, pv in pmap.items()
        )
        line = f"{label}: {body}"
        if pat is None or pat.search(line):
          rows.append(line)
          if len(rows) >= 120:
            break
      return _clip(
          f"IFC Psets {path} ({schema_name}):"
          f" {len(rows)} element(s):\n"
          + ("\n".join(rows) or "(no property sets matched)")
      )
    if mode == "search" and query:
      pat = re.compile(query, re.I)
      hits = [line.strip() for line in text.splitlines() if pat.search(line)][:80]
      return _clip(
          f"IFC {path} ({schema_name}):"
          f" {len(hits)} match(es) for {query!r}:\n"
          + ("\n".join(hits) or "(no matches)")
      )
    spatial = [
        line.strip()[:200]
        for line in text.splitlines()
        if re.search(
            r"=\s*(IFCPROJECT|IFCSITE|IFCBUILDING|IFCBUILDINGSTOREY)\(", line
        )
    ][:30]
    pset_names = sorted({
        m.group(1)
        for m in re.finditer(
            r"IFCPROPERTYSET\s*\([^,]*,[^,]*,\s*'([^']+)'", text
        )
    })[:40]
    out = [
        f"IFC: {path} | schema={schema_name}"
        f" | size={len(data)} bytes | total_entities={sum(entities.values())}",
        f"Top entity types: {dict(entities.most_common(30))}",
        f"Property sets ({len(pset_names)}): {pset_names} (use mode='psets' to dump values)",
        "Spatial hierarchy:\n" + ("\n".join(spatial) or "(none found)"),
    ]
    return _clip("\n".join(out))

  def _inspect_zip(self, path: str, data: bytes, query: str) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
      bad = zf.testzip()
      infos = zf.infolist()
      pat = re.compile(query, re.I) if query else None
      rows: list[str] = []
      empty_files: list[str] = []
      file_entries: list[zipfile.ZipInfo] = []
      for info in infos:
        is_dir = info.filename.endswith("/")
        if not is_dir:
          file_entries.append(info)
          if info.file_size == 0:
            empty_files.append(info.filename)
        if pat and not pat.search(info.filename):
          continue
        rows.append(
            f"  - {info.filename} ({info.file_size} bytes,"
            f" compressed={info.compress_size})"
        )
      # Detect common wrapper folder hazard (e.g. every file nested under 'output/...')
      top_dirs = {
          info.filename.split("/", 1)[0]
          for info in file_entries
          if "/" in info.filename
      }
      has_root_files = any("/" not in info.filename for info in file_entries)
      warnings: list[str] = []
      if file_entries and not has_root_files and len(top_dirs) == 1:
        wrapper = next(iter(top_dirs))
        warnings.append(
            f"[WARNING] All {len(file_entries)} files are nested under wrapper"
            f" directory '{wrapper}/' (no files at archive root). If the task"
            f" expects deliverables at the zip root, repackage from inside"
            f" '{wrapper}/'."
        )
      if empty_files:
        warnings.append(
            f"[CRITICAL] Empty (0-byte) files inside zip: {', '.join(empty_files[:20])}"
        )
      # Automatically audit embedded .xlsx/.xlsm, .ifc, and .csv/.tsv files!
      embedded_notes: list[str] = []
      for info in file_entries:
        sub_ext = posixpath.splitext(info.filename)[1].lower()
        if sub_ext in (".xlsx", ".xlsm") and 0 < info.file_size <= 20_000_000:
          try:
            audit_txt = self._inspect_xlsx(
                f"{path}::{info.filename}",
                zf.read(info.filename),
                mode="audit",
                query="",
                sheet="",
            )
            first_line = audit_txt.splitlines()[0]
            embedded_notes.append(f"  * {first_line}")
            if "formula_errors=0" not in first_line:
              warnings.append(
                  f"[CRITICAL] Embedded workbook '{info.filename}' has Excel formula errors!"
              )
              embedded_notes.extend(
                  "    " + ln for ln in audit_txt.splitlines()[1:12]
              )
            if "[CRITICAL]" in audit_txt:
              warnings.append(
                  f"[CRITICAL] Embedded workbook '{info.filename}' has empty/header-only worksheets!"
              )
              embedded_notes.extend(
                  "    " + ln for ln in audit_txt.splitlines()[1:6] if "[CRITICAL]" in ln
              )
          except Exception as exc:  # pylint: disable=broad-exception-caught
            warnings.append(
                f"[CRITICAL] Could not open embedded workbook '{info.filename}': {exc}"
            )
        elif sub_ext == ".ifc" and 0 < info.file_size <= 50_000_000:
          try:
            audit_txt = self._inspect_ifc(
                f"{path}::{info.filename}",
                zf.read(info.filename),
                mode="audit",
                query="",
            )
            embedded_notes.append(f"  * {audit_txt.splitlines()[0]}")
            if "[CRITICAL]" in audit_txt:
              warnings.append(
                  f"[CRITICAL] Embedded IFC '{info.filename}' failed structural/unit audit!"
              )
              embedded_notes.extend(
                  "    " + ln for ln in audit_txt.splitlines()[1:8]
              )
          except Exception as exc:  # pylint: disable=broad-exception-caught
            warnings.append(
                f"[CRITICAL] Could not inspect embedded IFC '{info.filename}': {exc}"
            )
        elif sub_ext in (".csv", ".tsv") and 0 < info.file_size <= 10_000_000:
          try:
            audit_txt = self._inspect_csv(
                f"{path}::{info.filename}",
                zf.read(info.filename),
                sub_ext == ".tsv",
                mode="audit",
                query="",
            )
            embedded_notes.append(f"  * {audit_txt.splitlines()[0]}")
            if "[CRITICAL]" in audit_txt:
              warnings.append(
                  f"[CRITICAL] Embedded table '{info.filename}' is empty or header-only!"
              )
          except Exception as exc:  # pylint: disable=broad-exception-caught
            warnings.append(
                f"[CRITICAL] Could not inspect embedded CSV '{info.filename}': {exc}"
            )
      status = f"CORRUPT entry: {bad}" if bad else "CRC OK"
      out = [
          f"ZIP: {path} | entries={len(infos)} | files={len(file_entries)}"
          f" | empty_files={len(empty_files)} | integrity={status}"
      ]
      if warnings:
        out.append("Audit alerts:")
        out.extend(f"  ! {w}" for w in warnings)
      out.extend(rows[:200])
      if embedded_notes:
        out.append("Embedded file audits:")
        out.extend(embedded_notes)
      return _clip("\n".join(out))

  def _inspect_csv(
      self, path: str, data: bytes, tsv: bool, mode: str, query: str
  ) -> str:
    text = data.decode("utf-8", "replace")
    rows = list(csv.reader(io.StringIO(text), delimiter="\t" if tsv else ","))
    non_empty = [r for r in rows if any(cell.strip() for cell in r)]
    if mode == "audit":
      cols = len(non_empty[0]) if non_empty else 0
      out = [f"CSV Audit: {path} | non_empty_rows={len(non_empty)} | cols={cols}"]
      if len(non_empty) <= 1:
        out.append(
            f"[CRITICAL] CSV '{path}' has only {len(non_empty)} non-empty row(s)"
            " (empty or header-only; data rows are missing)."
        )
      else:
        out.append("CSV has header + data rows.")
      return _clip("\n".join(out))
    if mode == "search" and query:
      pat = re.compile(query, re.I)
      hits = [
          f"L{i+1}: {' | '.join(r)}"
          for i, r in enumerate(rows)
          if pat.search(" ".join(r))
      ][:80]
      return _clip(
          f"CSV {path} ({len(rows)} rows): {len(hits)} match(es):\n"
          + ("\n".join(hits) or "(no matches)")
      )
    preview = [f"L{i+1}: {' | '.join(r)}" for i, r in enumerate(rows[:30])]
    return _clip(
        f"CSV: {path} | rows={len(rows)} | cols={len(rows[0]) if rows else 0}\n"
        + "\n".join(preview)
    )

  def _inspect_text(
      self, path: str, data: bytes, mode: str, query: str
  ) -> str:
    if b"\0" in data[:8192]:
      h = hashlib.sha256(data).hexdigest()[:16]
      return f"Binary file {path} ({len(data)} bytes, sha256={h}); inspect via bash."
    text = data.decode("utf-8", "replace")
    lines = text.splitlines()
    if mode == "search" and query:
      pat = re.compile(query, re.I)
      hits = [f"L{i+1}: {ln}" for i, ln in enumerate(lines) if pat.search(ln)][:80]
      return _clip(
          f"Text {path} ({len(lines)} lines): {len(hits)} match(es):\n"
          + ("\n".join(hits) or "(no matches)")
      )
    return _clip(
        f"Text: {path} ({len(lines)} lines, {len(data)} bytes)\n"
        + "\n".join(f"L{i+1}: {ln}" for i, ln in enumerate(lines[:150]))
    )


CALC_PREAMBLE = """import json, math
import numpy as np
import scipy
from scipy import optimize, integrate, interpolate, linalg
import sympy as sp
import pint
ureg = pint.UnitRegistry()
Q_ = ureg.Quantity
"""


async def run_calc_units(code: str, timeout_sec: int = 20) -> str:
  """Executes a unit-safe Python engineering calculation in the serve container."""
  timeout = max(1, min(int(timeout_sec or 20), 60))
  script = CALC_PREAMBLE + "\n" + code + "\n"
  with tempfile.TemporaryDirectory(prefix="ple_calc_") as tmpdir:
    script_path = os.path.join(tmpdir, "calc.py")
    with open(script_path, "w", encoding="utf-8") as fh:
      fh.write(script)
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        script_path,
        cwd=tmpdir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
      stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
      proc.kill()
      await proc.communicate()
      return f"error: calc_units timed out after {timeout}s"
    out = stdout.decode("utf-8", "replace").strip()
    err = stderr.decode("utf-8", "replace").strip()
    parts = [f"exit code {proc.returncode}"]
    if out:
      parts.append(out)
    if err:
      parts.append(f"[stderr]\n{err}")
    return _clip("\n".join(parts))
