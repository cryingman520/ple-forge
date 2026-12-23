# PLE-Forge: Verifier-First, Ledger-Backed Engineering Agent Harness

An open-source (Apache 2.0) autonomous agent harness built for **Google - Agent Harness on Physical-Engineering's Last Exam (PLE)**.

## Architecture Highlights

1. **Zero-Pollution Serve-Side Engineering Tools (`eng_tools.py`)**
   - `inspect_document`: Fast structured inspection, regex search, and deep auditing for **entire directories** (inventory with archive flags + cross-file regex search), `.pdf` (PyMuPDF), `.xlsx`/`.xlsm` (values + formulas + formula-error & header-only sheet audit), `.docx`, `.dxf` (CAD callouts, coordinates, modelspace extents & layer geometry), `.ifc` (STEP schema + `IFCPROPERTYSET` dump + `mode="audit"` checking `IFCPROJECT` 9-attribute `UnitsInContext` and `.LENGTHUNIT.`), `.zip` (CRC + wrapper-folder warning + 0-byte detection + automatic embedded `.xlsx`/`.ifc`/`.csv` audits), and `.csv`/text files — all leaving `/app` clean.
   - `calc_units`: Isolated unit-safe Python calculator pre-loaded with `numpy`, `scipy`, `sympy`, and `pint` (`ureg`, `Q_`).
2. **Compaction-Safe Engineering State Ledger & Workspace Document Coverage (`ENABLE_LEDGER`, `ENABLE_DOC_COVERAGE_AUDIT`)**
   - Tracks workspace `assets`, `constraints` (`hard` vs `soft` vs `objective`), `deliverables`, and verified `calculations` in serve-side memory/`/tmp`.
   - Performs a read-only startup document inventory separating active source docs, submittal templates, and archive/superseded revisions; tracks opened source documents and surfaces unread active documents at Pacing Checkpoint 1 and to the Independent Auditor.
3. **Independent Read-Only Principal Engineer Auditor & Grouped MCP Navigation (`ENABLE_VERIFIER`)**
   - Fresh-context peer review targeting PLE's `s = 0.4 p + 0.6 G O'` scoring structure: checks deliverable contracts, source document coverage & constraint-register filename/template grounding, hard constraint zero-violation gate (`G = 1`), independent numerical spot-checks, cross-document consistency, and read-only MCP app state (with hard blocking of mutating MCP tools during audit).
   - Groups large MCP tool suites (300+ tools) by app namespace (`email`, `slack`, `word`, `excel`, etc.) for structured discovery and communications hygiene.
   - Automatically bypassed on trivial smoke/MCP check tasks.
4. **Pareto Cost & Stability Controls (`ENABLE_CACHE_SAFE_COMPACT`, `ENABLE_FRESH_REPAIR`, `ENABLE_EFFICIENCY_GUARD`, `ENABLE_PREMATURE_STOP_GUARD`, `ENABLE_ADAPTIVE_EFFORT`)**
   - **Cache-Safe Atomic Compaction**: Anchors context tracking to real API `prompt_tokens` (ignoring thinking/signature bloat) and performs single atomic ledger-preserving compaction (4k summary cap) instead of incremental per-turn in-place trimming that invalidates prompt caches.
   - **Cache-Preserving Repair Routing (`ENABLE_FRESH_REPAIR`, `FRESH_REPAIR_TOKEN_THRESHOLD=160000`, `MAX_REPAIR_TURNS=25`)**: Keeps warm KV-cached Worker context during surgical repair for long-context Gemini/Claude models (97%+ cache hit), while launching lean fresh-context repair for 128k/open-weight models (`gpt-oss`, `llama-4`), empty-stop recovery, or overflowed contexts.
   - **Anti-Rewrite Efficiency Guard, Turn Pacing & Deliverable Pre-Flight Gate (`ENABLE_EFFICIENCY_GUARD`)**: Tracks both `bash` heredoc and full `write_file` `.py` script rewrites to enforce incremental `edit_file` workflows, triggers 3-stage pacing checkpoints (turns 30/60/90) + `MAX_WORKER_TURNS=120` cap, and auto-audits `.zip`/`.xlsx`/`.ifc`/`.csv` deliverables inside `finish_task` before handing off to peer review.
   - Cross-model stream hardening (null-delta guard, Harmony `role=tool` name & leak guard, non-stacking empty-stop recovery), Claude prompt-caching breakpoints, and Gemini thought-signature preservation.

## Ablation Toggles (`submission.yaml` -> `env:`)

| Variable | Default | Purpose |
|---|---|---|
| `ENABLE_ENG_TOOLS` | `"1"` | Enable `inspect_document` & `calc_units` |
| `ENABLE_LEDGER` | `"1"` | Enable structured Engineering Ledger |
| `ENABLE_DOC_COVERAGE_AUDIT` | `"1"` | Track active project doc coverage & feed unread docs to Pacing/Auditor |
| `ENABLE_VERIFIER` | `"1"` | Enable fresh-context Auditor + repair loop |
| `MAX_VERIFY_ROUNDS` | `"2"` | Max audit/repair iterations |
| `MAX_AUDITOR_TURNS` | `"14"` | Turn budget cap for fast-fail read-only Auditor |
| `MAX_WORKER_TURNS` / `MAX_REPAIR_TURNS` | `"120"` / `"25"` | Soft turn ceilings preventing single-task cost blowups |
| `ENABLE_GUARDRAILS` | `"1"` | Enable stuck-loop & consecutive failure diagnostics |
| `ENABLE_PREMATURE_STOP_GUARD` | `"1"` | Block narration-only exits & require disk-verified `finish_task` |
| `ENABLE_CACHE_SAFE_COMPACT` | `"1"` | API-anchored token tracking + atomic compaction (prevents KV cache thrashing) |
| `ENABLE_FRESH_REPAIR` / `FRESH_REPAIR_TOKEN_THRESHOLD` | `"1"` / `"160000"` | Cache-preserving repair on long-context models; fresh repair on 128k/empty-stop |
| `ENABLE_EFFICIENCY_GUARD` | `"1"` | Detect `bash` heredoc & `write_file` `.py` rewrite sprawl, nudge `edit_file` |
| `PACING_TURN_1` / `_2` / `_3` | `"30"` / `"60"` / `"90"` | Deliverable assembly, audit/register check, and urgent wrap-up checkpoints |
| `ENABLE_ADAPTIVE_EFFORT` | `"1"` | Lower effort during initial file discovery, high during solve & audit |
| `COMPACT_AT_TOKENS` | `"140000"` | Real prompt-token threshold before atomic compaction (auto-capped for 128k models) |
| `COMPACT_COOLDOWN_TURNS` | `"12"` | v0.6: after a fallback trim, suppress repeated compaction so the rewritten prefix can re-warm the KV cache |

## v0.6 Highlights

- **Robust compaction (no cache thrash)**: if the cached-prefix summary comes back empty, retry with a plain-text, tool-free transcript; if both fail, reclaim context in ONE shot (old `write_file` payloads + old tool results down to 65% of the threshold) and cool down for `COMPACT_COOLDOWN_TURNS` turns instead of trimming one result per turn.
- **Deterministic IFC plan-view clash audit**: `inspect_document(ifc, mode="audit")` extracts extruded-solid footprints (rectangle / circle / polyline profiles under rotated `IFCLOCALPLACEMENT` chains) and reports overlapping buildings, roads, and equipment pads — no model-written STEP parser needed.

## Quick Local Commands

Run from the `ple/` competition kit directory:

```bash
# Validate submission.yaml (no Docker required)
uv run python -m kit validate ../ple-forge

# Full container build + model + smoke + MCP check (requires Docker)
uv run python -m kit check ../ple-forge --env-file local.env

# Run public 29-task dev set and export artifacts/
uv run python eval/run.py ../ple-forge --env-file local.env

# Check artifacts before commit
uv run python -m kit artifacts ../ple-forge
```
