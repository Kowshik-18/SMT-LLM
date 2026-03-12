# Step 3: Import → Package Mapping

## Overview

| Property | Value |
|----------|-------|
| **File** | `helpers/package_mapper.py` |
| **Class** | `PackageMapper` |
| **LLM** | Tier 3 only (when all deterministic tiers fail) |
| **Typical time** | ~100 ms (parallel PyPI checks); Tier 3 adds ~1–2 s on first LLM hit |

## Source Files

| File | Role |
|------|------|
| `helpers/package_mapper.py` | `PackageMapper` class — all resolution logic |
| `helpers/ref_files/pypi_mapping_cache.json` | Persistent disk cache for LLM-discovered and non-trivial variant mappings |
| `helpers/ollama_helper.py` | Provides `identify_package_for_import()` (Tier 3) and `suggest_replacement_package()` (Tier B of `find_replacement_package`) |

## Objective

Translate raw import names (e.g., `cv2`, `bs4`) into the correct installable PyPI distribution names (e.g., `opencv-python`, `beautifulsoup4`) before version information is fetched in Step 4.

## Pre-filter: Skip List

Before any tier runs, names in `_skip_list` are dropped unconditionally:

```python
{'core', 'utils', 'config', 'tests', 'settings', '__future__', 'db',
 'api', 'app', 'models', 'views', 'controllers', 'base', 'constants'}
```

These are common project-internal module names that are never real PyPI packages.

## Resolution Tiers

`map_packages(imports)` applies the following tiers in order, returning as soon as a match is found for each import:

### Pre-Tier-2 — Collision Table (`_COLLISION_TABLE`)

A hardcoded dictionary of ~30 unambiguous import → package mappings checked **before any network call**. It covers two classes of problem:

1. **Import name does not exist on PyPI at all** — e.g., `cv2` (there is no `cv2` package; the correct name is `opencv-python`), `sklearn` → `scikit-learn`.
2. **Import name exists on PyPI but resolves to the wrong package** — e.g., `yaml` on PyPI is an unrelated stub; the correct package is `PyYAML`. `daemon` on PyPI is unrelated; the correct package is `python-daemon`.

Case-insensitive matching (`_COLLISION_TABLE_LOWER`) is also tried.

Example entries:

| Import | PyPI package |
|--------|-------------|
| `cv2` | `opencv-python` |
| `PIL` | `Pillow` |
| `sklearn` | `scikit-learn` |
| `yaml` | `PyYAML` |
| `bs4` | `beautifulsoup4` |
| `daemon` | `python-daemon` |
| `dns` | `dnspython` |
| `jwt` | `PyJWT` |
| `zmq` | `pyzmq` |

### Tier 1 — Disk Cache

`_llm_cache` is loaded at startup from `ref_files/pypi_mapping_cache.json`. It stores any non-trivial mapping discovered by Tier 3 or Tier 2.5 in previous runs. Both exact-case and lowercase variants are checked. A cache hit returns the result instantly with no network call.

### Tier 2 — PyPI HEAD Check (Parallel)

All imports that miss Tiers Pre-2 and 1 are queued for `_check_pypi_parallel()`, which uses a `ThreadPoolExecutor` (up to 10 workers) to issue concurrent HTTP HEAD requests to `https://pypi.org/pypi/{name}/json`. For each import, three names are tried in sequence:

1. Exact case: `imp`
2. Lowercase: `imp.lower()`
3. Capitalized: `imp.capitalize()`

If any returns HTTP 200, the matching name is the PyPI package name. Results are cached in the in-memory `_pypi_cache` `{name: bool}` dict to avoid redundant requests within a run.

### Tier 2.5 — Variant Patterns

If all three Tier 2 checks fail, nine structural name-variant patterns are tried against PyPI (still inside `_check_pypi_parallel`, before the LLM):

```
{name}-lxml       python-{name}     python-{name}2
py{name}          {name}2           {name}3
{name}-python     {name}-client     {name}-py
```

where `name = import_name.lower().replace('_', '-').replace('.', '-')`.

Examples: `readability` → `readability-lxml`, `mpd` → `python-mpd2`, `gi` → not needed (in collision table).

### Tier 3 — LLM Fallback

Called only when all five checks above (exact, lowercase, capitalized, plus all 9 variant patterns) fail. `ollama_helper.identify_package_for_import(imp)` is invoked with a targeted prompt. The LLM's answer is then **validated against PyPI** via `_pypi_exists(pkg)` — if the LLM-suggested name does not return HTTP 200, it is discarded. Only a validated name is accepted.

## Cache Write-back

After Tier 2+3 complete, any mapping where `pkg.lower() != import_name.lower()` (i.e., a non-trivial mapping) is added to `_llm_cache` and written to `pypi_mapping_cache.json`. Subsequent runs retrieve these instantly from Tier 1.

## Two Internal Caches

| Cache | Type | Scope | Persisted? |
|-------|------|-------|-----------|
| `_pypi_cache` | `{name: bool}` | HTTP HEAD results; prevents duplicate requests within one run | No |
| `_llm_cache` | `{import_name: pypi_name}` | Non-trivial import → package mappings | Yes (`pypi_mapping_cache.json`) |

## Replacement Search (`find_replacement_package`)

A separate public method used by Step 4b and the Docker loop when a package is known to be dead or renamed (0 installable versions). It is **not** part of the `map_packages()` flow.

1. **Tier A** — Try all 9 `_VARIANT_PATTERNS` against PyPI (deterministic).
2. **Tier B** — LLM fallback: `ollama_helper.suggest_replacement_package(import_name, failed_pkg_name, python_version)`.

Results (positive and negative) are cached in `_llm_cache` under a `_repl:` prefixed key.

## Binary Variant (`get_binary_variant`)

Checks whether `{name}-binary` exists on PyPI. Returns the binary variant name if found, `None` otherwise. Called by the Docker loop on `NonZeroCode` failures (e.g., `psycopg2` → `psycopg2-binary`).

## Output

```python
{
    'cv2':    'opencv-python',
    'flask':  'flask',
    'dns':    'dnspython',
    'bs4':    'beautifulsoup4',
}
```

A dict mapping each import name to its installable PyPI package name, passed to Step 4 (`ConstraintGraph.build`).

## Design Notes

- **PyPI HEAD checks (Tier 2) can produce false positives.** Because any HTTP 200 is accepted, an import like `import git` (which should map to `gitpython`) would match the unrelated `git` package on PyPI. The `_COLLISION_TABLE` (Pre-Tier-2) addresses all known cases of this type; the Docker loop's error classification handles any that slip through.
- **LLM is never called for imports that have a matching PyPI package** by any of the deterministic tiers — the LLM is strictly a last resort, and its results are always verified against PyPI before use.
- **Parallel HTTP checks** keep Tier 2 fast (~100 ms total for a typical snippet with 5–15 imports) regardless of the number of packages.
