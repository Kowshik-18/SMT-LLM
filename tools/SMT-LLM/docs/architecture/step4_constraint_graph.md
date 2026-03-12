# Step 4: Building the Constraint Graph

## Overview

| Property | Value |
|----------|-------|
| **File** | `helpers/constraint_graph.py` |
| **Class** | `ConstraintGraph` |
| **LLM** | Only when `requires_dist` is `None` on PyPI for the top `LLM_DEP_VERSIONS = 5` newest candidates |
| **Typical time** | 2–10 s (parallel PyPI fetches); LLM adds ~3–5 s per missing metadata entry |

## Source Files

| File | Role |
|------|------|
| `helpers/constraint_graph.py` | `ConstraintGraph` class — version fetching, dependency parsing, graph building |
| `helpers/ref_files/pypi_cache.json` | Persistent cache for version lists and `requires_dist` data (PyPI + LLM-imputed) |
| `helpers/ollama_helper.py` | Provides `impute_deps()` for LLM-based dependency imputation |

## Objective

Build a versioned dependency graph for every required package: for each package, enumerate candidate versions compatible with the target Python, and for each version record its declared dependencies. This graph is the input to the Z3 SMT solver in Step 5.

## Constants

| Constant | Value | Purpose |
|----------|-------|---------|
| `MAX_VERSIONS` | 8 | Maximum candidate versions per package |
| `LLM_DEP_VERSIONS` | 5 | Top N newest versions eligible for LLM dep imputation |
| `PYPI_TIMEOUT` | 10 s | HTTP request timeout for PyPI API calls |

## Process

### Phase 1 — Version Candidate Selection (`_get_candidate_versions` + era-biased re-selection)

`ConstraintGraph.build()` uses a two-pass approach:

**Pass 1 — Collect candidates:** For each package, `_get_candidate_versions(pkg, python_version)` is called:

1. **Fetch release list:** `GET https://pypi.org/pypi/{pkg}/json` → `releases` dict (version → list of file metadata).
2. **Filter yanked releases:** Skip any release where all files are yanked.
3. **Filter invalid version strings:** Skip releases whose version string does not start with a digit.
4. **Filter by Python compatibility:**
   - For each release, examine non-yanked files that have an explicit `requires_python` specifier.
   - If any such files exist, the release is kept only if at least one `requires_python` specifier is satisfied by the target Python version (using `packaging.specifiers.SpecifierSet`).
   - If no non-yanked files have `requires_python` (old packages), the release is assumed compatible.
   - This prevents sdists without `requires_python` from making an incompatible package appear valid (e.g., `opencv-python 4.x` appearing valid for Python 2.7 via its sdist).
5. **Prefer stable over pre-releases:** If any stable release exists (i.e., `not Version(v).is_prerelease`), all pre-releases are dropped.
6. **Sort with wheel priority:** Sort candidates by `(has_wheel, upload_time)` descending.
7. **Store full candidate list** (with `upload_time`) in `_upload_time_cache` for era-biased re-selection.
8. **Initial selection:** Take top 5 + 3 sampled = `MAX_VERSIONS = 8` candidates.
9. **Cache result** in `_version_cache` (key: `f"{pkg}__{python_version}"`).

**Era estimation (`_estimate_era`):** After Pass 1 completes for all packages, `build()` estimates the snippet's authorship era:
- For each package, take the median `upload_time` of its candidates as its midpoint.
- Take the median of all per-package midpoints as the era.
- This uses data already fetched from PyPI — no extra API calls.

**Pass 2 — Era-biased re-selection (`_select_era_biased`):** For each package, re-select candidates by sorting by `|upload_time - era|` (closest first), breaking ties by wheel availability. This biases the solver toward versions that coexisted in the same time period, reducing temporal drift failures for older gists. The top 5 closest-to-era versions + 3 sampled from the rest are selected.

If era estimation fails (e.g., all packages came from disk cache without upload times), the original newest-first selection from Pass 1 is used.

### Phase 2 — Dependency Fetching (`_get_deps`)

For each candidate version, `_get_deps(pkg, ver, python_version, allow_llm)` is called:

#### Strategy A — PyPI version-specific JSON (HARD constraint)

`GET https://pypi.org/pypi/{pkg}/{ver}/json` → `info.requires_dist`

If `requires_dist` is present and non-null:
- Parse each entry with `packaging.requirements.Requirement`.
- Evaluate environment markers against the target Python version (using a synthetic environment with `sys_platform=linux`, `os_name=posix`, `platform_system=Linux`). Deps whose markers evaluate to `False` are dropped.
- Result: list of `(dep_name, specifier_str, is_hard=True)` tuples tagged as **HARD** constraints.

#### Strategy B — LLM Imputation (SOFT constraint)

If `requires_dist` is `None` or the version JSON fetch fails:
- Only attempted when `allow_llm=True`. The caller passes `allow_llm=(ver in top_versions)` where `top_versions` is the set of the 5 newest candidates.
- Older versions (rank 6–8) get `allow_llm=False` — they return empty deps with no LLM call, saving ~0.7 s per version for packages with many historical releases (e.g., biopython).
- `ollama_helper.impute_deps(package, version, python_version)` is called. The LLM is prompted to return a JSON list of requirement strings.
- Result: list of `(dep_name, specifier_str, is_hard=False)` tuples tagged as **SOFT** constraints. They can be relaxed if the Z3 solve returns UNSAT.

If `allow_llm=False` or no LLM is available: return `([], True)` — no deps, treated as HARD (no LLM guess needed).

Results are cached in `_deps_cache` (key: `f"{pkg}=={ver}"`). Both HARD and SOFT entries are persisted.

### Parallelism

- **Outer pool (5 workers):** All packages are built concurrently via `ThreadPoolExecutor`.
- **Inner pool (up to 10 workers):** For each package, all candidate versions have their deps fetched concurrently.

### Disk Cache (`ref_files/pypi_cache.json`)

Loaded at startup; saved after `build()` completes. Contains:

```json
{
  "version_cache": { "flask__3.8": ["2.3.3", "2.2.5", "1.1.4", ...] },
  "deps_cache": {
    "flask==2.3.3": [[["werkzeug", ">=2.3.3", true], ...], true],
    "keras==1.2.2":  [[["theano", ">=0.8", false], ...], false]
  }
}
```

LLM-imputed SOFT entries are persisted alongside PyPI-sourced HARD entries since factual package metadata is stable across runs.

## Graph Manipulation Methods

Beyond `build()`, `ConstraintGraph` provides two methods used by the Docker loop to refine the graph after errors:

### `add_constraint(graph, package, specifier)`

Restricts a package's candidate versions to those satisfying `specifier`. Used when a `DependencyConflict` error reports that the installed version violates a transitive dependency requirement (e.g., `flask 2.0 requires werkzeug>=2.0`).

### `restrict_versions(graph, package, allowed_versions)`

Restricts a package's candidates to a specific set of version strings. Used when pip reports `VersionNotFound` and lists the actually-available versions. If the allowed set and the current graph have no overlap (e.g., graph was built for a different Python version), the graph entry is replaced with stubs for the allowed versions so the solver can proceed.

## Output

```python
{
    'flask': {
        '2.3.3': {
            'requires': [('werkzeug', '>=2.3.3', True), ('jinja2', '>=3.1.2', True)],
            'is_hard': True
        },
        '1.1.4': {
            'requires': [('werkzeug', '>=0.15', True), ('jinja2', '>=2.10.1', True)],
            'is_hard': True
        },
        ...
    },
    'keras': {
        '1.2.2': {
            'requires': [('theano', '>=0.8', False)],
            'is_hard': False   # LLM-imputed
        },
        ...
    }
}
```

## Design Notes

- **SOFT vs. HARD distinction is critical.** If an LLM-imputed dependency constraint causes Z3 to return UNSAT (no valid version combination exists), Step 5 can retry with all SOFT constraints relaxed — preventing the LLM's guess from blocking the entire solve.
- **`LLM_DEP_VERSIONS = 5` limits LLM cost.** For a package with 8 candidate versions, only the 5 newest are eligible for LLM imputation. The 3 oldest use empty deps, since they are unlikely to be selected by the SMT solver anyway.
