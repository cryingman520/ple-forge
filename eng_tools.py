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
import os
import posixpath
import re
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
    """Inspects PDF, XLSX, DOCX, DXF, IFC, ZIP, CSV, or text files."""
    full, data = await self._fetch(path, refresh=refresh)
    ext = posixpath.splitext(full)[1].lower()
    mode = (mode or "summary").strip().lower()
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
        for sname in names:
          ws_v, ws_f = wb_val[sname], wb_frm[sname]
          for row_v, row_f in zip(ws_v.iter_rows(), ws_f.iter_rows()):
            for cv, cf in zip(row_v, row_f):
              v_str = "" if cv.value is None else str(cv.value)
              f_str = "" if cf.value is None else str(cf.value)
              if any(tok in v_str for tok in EXCEL_ERROR_TOKENS):
                errors.append(f"{sname}!{cv.coordinate}: value={v_str} formula={f_str}")
              elif f_str.startswith("=") and cv.value is None:
                uncached_formulas += 1
        out = [
            f"XLSX Audit: {path} | sheets={names} | formula_errors={len(errors)}"
            f" | uncached_formulas={uncached_formulas}"
        ]
        if errors:
          out.append("Formula errors (first 50):")
          out.extend(f"  - {e}" for e in errors[:50])
        elif uncached_formulas:
          out.append(
              "Note: uncached_formulas > 0 means formulas exist without saved"
              " cached values; recalculate with LibreOffice if graders read"
              " cached values."
          )
        else:
          out.append("No Excel formula errors detected.")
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

    if mode in ("text", "search"):
      pat = re.compile(query, re.I) if query else None
      texts: list[str] = []
      for e in msp:
        kind = e.dxftype()
        val = ""
        if kind == "TEXT":
          val = e.dxf.text
        elif kind == "MTEXT":
          val = e.plain_text()
        elif kind == "DIMENSION":
          val = e.dxf.text or str(getattr(e, "measurement", ""))
        elif kind == "INSERT":
          attribs = [f"{a.dxf.tag}={a.dxf.text}" for a in e.attribs]
          if attribs:
            val = f"BLOCK {e.dxf.name}: " + ", ".join(attribs)
        if not val:
          continue
        clean = " ".join(val.split())
        if pat is None or pat.search(clean) or pat.search(e.dxf.layer):
          texts.append(f"[{e.dxf.layer} | {kind}] {clean}")
          if len(texts) >= 120:
            break
      return _clip(
          f"DXF {path} (ver={doc.dxfversion}, $INSUNITS={insunits}):"
          f" {len(texts)} text/callout items:\n"
          + ("\n".join(texts) or "(none)")
      )

    out = [
        f"DXF: {path} | version={doc.dxfversion} | $INSUNITS={insunits}"
        f" | entities={sum(type_counts.values())}",
        f"Entity types: {dict(type_counts.most_common(20))}",
        f"Top layers: {dict(layer_counts.most_common(25))}",
        f"Blocks ({len(doc.blocks)}): {[b.name for b in doc.blocks if not b.name.startswith('*')][:30]}",
    ]
    return _clip("\n".join(out))

  def _inspect_ifc(
      self, path: str, data: bytes, mode: str, query: str
  ) -> str:
    text = data.decode("utf-8", "replace")
    schema = re.search(r"FILE_SCHEMA\s*\(\s*\(\s*'([^']+)'", text)
    entities = collections.Counter(
        re.findall(r"#\d+\s*=\s*(IFC[A-Z0-9_]+)\s*\(", text)
    )
    if mode == "search" and query:
      pat = re.compile(query, re.I)
      hits = [line.strip() for line in text.splitlines() if pat.search(line)][:80]
      return _clip(
          f"IFC {path} ({schema.group(1) if schema else 'unknown'}):"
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
    out = [
        f"IFC: {path} | schema={schema.group(1) if schema else 'unknown'}"
        f" | size={len(data)} bytes | total_entities={sum(entities.values())}",
        f"Top entity types: {dict(entities.most_common(30))}",
        "Spatial hierarchy:\n" + ("\n".join(spatial) or "(none found)"),
    ]
    return _clip("\n".join(out))

  def _inspect_zip(self, path: str, data: bytes, query: str) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
      bad = zf.testzip()
      infos = zf.infolist()
      pat = re.compile(query, re.I) if query else None
      rows = []
      for info in infos:
        if pat and not pat.search(info.filename):
          continue
        rows.append(
            f"  - {info.filename} ({info.file_size} bytes,"
            f" compressed={info.compress_size})"
        )
      status = f"CORRUPT entry: {bad}" if bad else "CRC OK"
      return _clip(
          f"ZIP: {path} | entries={len(infos)} | integrity={status}\n"
          + "\n".join(rows[:200])
      )

  def _inspect_csv(
      self, path: str, data: bytes, tsv: bool, mode: str, query: str
  ) -> str:
    text = data.decode("utf-8", "replace")
    rows = list(csv.reader(io.StringIO(text), delimiter="\t" if tsv else ","))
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
