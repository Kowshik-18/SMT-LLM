# Step 2: Python Version Detection

## Overview

| Property | Value |
|----------|-------|
| **File** | `helpers/version_detector.py` |
| **Class** | `VersionDetector` |
| **LLM** | No |
| **Typical time** | ~200 ms |

## Objective

Analyze the snippet statically to determine which Python major/minor version(s) it requires, producing an ordered candidate list that the rest of the pipeline (Steps 4–6) will iterate through.

## Method

### vermin Native API

`detect(file_path)` reads the source file and calls the `vermin` library API directly:

```python
results = vermin.detect(source)   # returns [py2_min, py3_min]
```

`vermin.detect()` performs static AST analysis of the source string and returns a two-element list `[py2_res, py3_res]`, where each element is either:
- A `(major, minor)` tuple — the minimum Python version that supports all syntax and API features used in the code, or
- `None` — if the code is incompatible with that major version.

`vermin` has an extensive internal database of CPython AST node types mapped to the PEP or Python release that introduced them (e.g., `JoinedStr` → f-strings → Python 3.6, `NamedExpr` → walrus operator → Python 3.8, `Print` node → Python 2 only).

### Decision Logic

The `(py2_res, py3_res)` tuple is mapped to a candidate version list as follows:

| py2_res | py3_res | Result |
|---------|---------|--------|
| not None | `None` | `['2.7']` — Python 2 only |
| `None` | `(3, minor)` where minor ≥ 8 | `['3.8', '3.9']` |
| `None` | `(3, minor)` where minor < 8 | `['3.6', '3.8', '3.9']` |
| not None | `(3, minor)` where minor ≥ 8 | `['2.7', '3.8', '3.9']` |
| not None | `(3, minor)` where minor < 8 | `['2.7', '3.6', '3.8', '3.9']` |
| Any exception or malformed result | — | `['2.7', '3.6', '3.8', '3.9']` (DEFAULT_FALLBACKS) |

The returned list is ordered from most likely to least likely. The first element is used as the initial Python version for Steps 4–5. If that fails in the Docker loop, subsequent versions in the list are tried.

#
## Additional Heuristics

Applied before calling `vermin.detect()`:

- **`flask.ext.*` detection:** If the source contains `flask.ext.`, the method returns `['2.7']` immediately. The `flask.ext` namespace was removed in Flask 1.0 (2018); any code using it was written for the Python 2 / early-Flask era.
- **Python 3 shebang:** If the first 200 characters of the file match `^#!.*\bpython3`, `_has_py3_shebang` is set to `True`. This overrides vermin's Python 2 verdict and removes Python 2.7 from the candidate list.

## Fallback

If `vermin.detect()` raises any exception (file unreadable, vermin internal error, result length ≠ 2), `DEFAULT_FALLBACKS = ['2.7', '3.6', '3.8', '3.9']` is returned — a safe broad sweep that will succeed for the vast majority of snippets via the Docker loop's iteration mechanism.

## Data Flow

```
file_path
    │
    └── open + read source
            │
            └── vermin.detect(source)  → [py2_res, py3_res]
                    │
                    ├── py3_res is None, py2_res is not None → ['2.7']
                    ├── py3_res is not None, py2_res is None
                    │       ├── minor ≥ 8 → ['3.8', '3.9']
                    │       └── minor < 8 → ['3.6', '3.8', '3.9']
                    ├── both not None
                    │       ├── minor ≥ 8 → ['3.8', '3.9', '2.7']
                    │       └── minor < 8 → ['3.6', '3.8', '3.9', '2.7']
                    └── exception / bad result → ['2.7', '3.6', '3.8', '3.9']
```

## Output

```python
['3.8', '3.9']          # Python 3.8+ required, Python 2 incompatible
['2.7']                  # Python 2 only
['2.7', '3.6', '3.8', '3.9']  # ambiguous or fallback
```

An ordered list of candidate Python version strings. The first element is used immediately; remaining elements serve as escalation targets when the first fails.

## Stage A.5 — Python 2 → 3 Transpilation

When version detection returns `['2.7']` (Python 2-only), the orchestrator (`test_executor.py`) applies an automatic transpilation step before proceeding to import extraction:

1. Back up the original `snippet.py` source in memory.
2. Run `2to3 -w -n` on the file to transpile Python 2 syntax to Python 3.
3. If `2to3` is not available locally (Python 3.13+ removed `lib2to3`), fall back to running it inside a `python:3.9` Docker container.
4. Re-run `vermin.detect()` on the transpiled file.
5. If the result now includes Python 3 candidates, update `python_versions` (e.g., `['3.6', '3.8', '3.9']`).
6. If transpilation fails or does not yield Python 3 compatibility, revert to the original source.

This avoids the deprecated Python 2.7 Docker base images (Debian Buster EOL), which suffer from broken apt mirrors and missing wheels.

## Design Notes

- **Native API, not subprocess.** The implementation calls `vermin.detect(source)` directly rather than spawning a subprocess. This avoids process-creation overhead, eliminates shell quoting issues, and makes error propagation straightforward via Python exceptions.
- **Static analysis is authoritative.** `vermin` examines the AST structure, not heuristic keyword matching. A print-statement (`Print` AST node) is unambiguously Python 2; an f-string (`JoinedStr` AST node) is unambiguously Python 3.6+. Regex-based scoring approaches misfire on comments and string literals.
- **The candidate list enables graceful recovery.** Returning multiple versions rather than a single verdict means the Docker loop can escalate to the next candidate when a syntax error proves the initial guess wrong, without needing to re-run version detection.
