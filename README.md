# PLE-Forge: Verifier-First, Ledger-Backed Engineering Agent Harness

An open-source (Apache 2.0) autonomous agent harness built for **Google - Agent Harness on Physical-Engineering's Last Exam (PLE)**.

## Architecture Highlights

1. **Zero-Pollution Serve-Side Engineering Tools (`eng_tools.py`)**
   - `inspect_document`: Fast structured inspection, regex search, and deep auditing for **entire directories** (inventory with archive flags + cross-file regex search), `.pdf` (PyMuPDF), `.xlsx`/`.xlsm` (values + formulas + error scan), `.docx`, `.dxf` (CAD callouts, coordinates, modelspace extents & layer geometry), `.ifc` (STEP schema + lightweight `IFCPROPERTYSET` property dump), `.zip` (CRC + wrapper-folder warning + 0-byte detection + automatic embedded `.xlsx` formula audit), and `.csv`/text files — all leaving `/app` clean.
   - `calc_units`: Isolated unit-safe Python calculator pre-loaded with `numpy`, `scipy`, `sympy`, and `pint` (`ureg`, `Q_`).
2. **Compaction-Safe Engineering State Ledger (`ENABLE_LEDGER`)**
   - Tracks workspace `assets`, `constraints` (`hard` vs `soft` vs `objective`), `deliverables`, and verified `calculations` in serve-side memory/`/tmp`.
   - Automatically injected verbatim into compacted context notes and passed to final peer review.
3. **Independent Read-Only Principal Engineer Auditor (`ENABLE_VERIFIER`)**
   - Fresh-context peer review targeting PLE's `s = 0.4 p + 0.6 G O'` scoring structure: checks deliverable contracts, hard constraint zero-violation gate (`G = 1`), independent numerical spot-checks, cross-document consistency, and MCP app state updates.
   - Automatically bypassed on trivial smoke/MCP check tasks.
4. **Pareto Cost & Stability Controls (`ENABLE_CACHE_SAFE_COMPACT`, `ENABLE_FRESH_REPAIR`, `ENABLE_EFFICIENCY_GUARD`, `ENABLE_PREMATURE_STOP_GUARD`, `ENABLE_ADAPTIVE_EFFORT`)**
   - **Cache-Safe Atomic Compaction**: Anchors context tracking to real API `prompt_tokens` (ignoring thinking/signature bloat) and performs single atomic ledger-preserving compaction (4k summary cap) instead of incremental per-turn in-place trimming that invalidates prompt caches.
   - **Adaptive Fresh-Context Surgical Repair (`ENABLE_FRESH_REPAIR`)**: Launches repair in a lean ~3.5k context carrying task + Ledger + Auditor defect list for open-weight models, empty-stop recovery, or >95k contexts.
   - **Anti-Rewrite Efficiency Guard & Deliverable Pre-Flight Gate (`ENABLE_EFFICIENCY_GUARD`)**: Detects full-script heredoc sprawl to push incremental `edit_file` workflows, triggers turn 35/65 pacing checkpoints, and auto-audits `.zip`/`.xlsx` deliverables inside `finish_task` before handing off to peer review.
   - Cross-model stream hardening (null-delta guard, Harmony `role=tool` name & leak guard, non-stacking empty-stop recovery), Claude prompt-caching breakpoints, and Gemini thought-signature preservation.

## Ablation Toggles (`submission.yaml` -> `env:`)

| Variable | Default | Purpose |
|---|---|---|
| `ENABLE_ENG_TOOLS` | `"1"` | Enable `inspect_document` & `calc_units` |
| `ENABLE_LEDGER` | `"1"` | Enable structured Engineering Ledger |
| `ENABLE_VERIFIER` | `"1"` | Enable fresh-context Auditor + repair loop |
| `MAX_VERIFY_ROUNDS` | `"2"` | Max audit/repair iterations |
| `MAX_AUDITOR_TURNS` | `"14"` | Turn budget cap for fast-fail read-only Auditor |
| `ENABLE_GUARDRAILS` | `"1"` | Enable stuck-loop & consecutive failure diagnostics |
| `ENABLE_PREMATURE_STOP_GUARD` | `"1"` | Block narration-only exits & require disk-verified `finish_task` |
| `ENABLE_CACHE_SAFE_COMPACT` | `"1"` | API-anchored token tracking + atomic compaction (prevents KV cache thrashing) |
| `ENABLE_FRESH_REPAIR` | `"1"` | Adaptive fresh-context surgical repair for open-weight/long-context recovery |
| `ENABLE_EFFICIENCY_GUARD` | `"1"` | Detect full-script bash rewrite sprawl & nudge incremental `edit_file` workflow |
| `PACING_TURN_1` / `PACING_TURN_2` | `"35"` / `"65"` | Early deliverable assembly and final audit/packaging checkpoints |
| `ENABLE_ADAPTIVE_EFFORT` | `"1"` | Lower effort during initial file discovery, high during solve & audit |
| `COMPACT_AT_TOKENS` | `"140000"` | Real prompt-token threshold before atomic compaction (auto-capped for 128k models) |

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
