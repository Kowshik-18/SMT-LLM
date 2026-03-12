# SMT-LLM Architecture

SMT-LLM is a Python dependency resolution engine that combines AST analysis, Z3 SMT solving, and selective LLM inference to determine the correct package versions required to run a Python code snippet. It builds and runs Docker containers to verify the result, iteratively refining the solution when errors occur.

---

## Design Principles

- **Determinism first.** Steps 1, A.5, 2, 3, and 5 are fully deterministic (no LLM). The LLM is used only when PyPI metadata is absent (Step 4) or when deterministic methods cannot resolve an error (Steps 6/7).
- **LLM as constraint generator, not guesser.** When called, the LLM fills in missing dependency metadata, suggests alternative package names, or natively parses complex error logs into SMT constraints. Z3 then satisfies all constraints.
- **Iterative refinement.** A Docker build/run loop (Steps 6–7) classifies failures into structured constraints and re-solves up to `max_loops` times (CLI default: 7) before triggering the post-exhaustion recovery ladder.

---

## Pipeline Overview

```
snippet.py
    │
    ├─ Step 1: Python Version         [NO LLM]   vermin.detect() API
    ├─ Stage A.5: Py2→3 Transpile     [NO LLM]   2to3 -w (local or Docker fallback)
    ├─ Step 2: Import Extraction      [NO LLM]   AST + regex + Django-app filter
    ├─ Step 3: Package Mapping        [NO LLM*]  collision table / disk cache / PyPI / variant patterns / LLM*
    ├─ Step 4: Constraint Graph       [LLM maybe] PyPI metadata + era-biased selection + LLM imputation (SOFT)
    ├─ Step 4b: Dead Package Replace  [NO LLM*]  variant patterns / LLM*
    ├─ Step 5: SMT Solve              [NO LLM]   Z3 (greedy fallback)
    └─ Steps 6+7: Docker Loop         [LLM maybe] build → run → classify → re-solve
         │
         └─ Recovery Ladder (post-exhaustion)
              Phase 2: LLM package alias re-resolution
              Phase 3: Python version sweep (deterministic)
              Phase 4: Unknown error → OtherPass
```

*LLM called only when all deterministic tiers fail.*

---

## Step 1 — Python Version Detection

**File:** `helpers/version_detector.py`
**LLM:** No

**Method:** Calls the `vermin` library API directly — `vermin.detect(source)` — which performs static AST analysis and returns `[py2_min, py3_min]` where each element is a `(major, minor)` tuple or `None`.

**Additional heuristics (applied before vermin):** If the source contains `flask.ext.`, returns `['2.7']` immediately. A `python3` shebang (`^#!.*\bpython3`) in the first 200 characters sets `_has_py3_shebang`, overriding vermin's Python 2 verdict and excluding `2.7` from the candidate list.

**Decision logic:**
- `py3_res = None, py2_res ≠ None` → `['2.7']` (Python 2 only)
- `py3_res ≠ None, py2_res = None, minor ≥ 8` → `['3.8', '3.9']`
- `py3_res ≠ None, py2_res = None, minor < 8` → `['3.6', '3.8', '3.9']`
- Both ≠ None (compatible with both), minor ≥ 8 → `['2.7', '3.8', '3.9']`
- Both ≠ None (compatible with both), minor < 8 → `['2.7', '3.6', '3.8', '3.9']`
- Exception / parse failure → `['2.7', '3.6', '3.8', '3.9']` (DEFAULT_FALLBACKS)

**Output:** Ordered list of candidate Python versions to attempt.

---

## Stage A.5 — Python 2 → 3 Transpilation

**File:** `test_executor.py` (`process_file`)
**LLM:** No

**Trigger:** Vermin returns `['2.7']` (Python 2-only syntax detected).

**Process:**
1. Back up the original `snippet.py` source in memory.
2. Attempt in-place transpilation with `2to3 -w -n` on the file.
3. If `2to3` is not available locally (e.g., Python 3.13+ removed `lib2to3`), fall back to running `2to3` inside a `python:3.9` Docker container mounted on the snippet directory.
4. Re-run `vermin.detect()` on the transpiled file.
5. If the transpiled file is now Python 3 compatible, update `python_versions` to the new candidates (e.g., `['3.6', '3.8', '3.9']`), completely bypassing the deprecated Python 2.7 Docker runtime.
6. If transpilation fails or does not yield Python 3 compatibility, revert to the original source.

**Rationale:** Python 2.7 Docker base images use Debian Buster (EOL), causing `apt` mirror failures and missing wheels. Transpiling to Python 3 gives access to modern base images with better wheel coverage.

---

## Step 2 — Import Extraction

**File:** `helpers/import_extractor.py`
**LLM:** No

**Method:**
1. Parse with `ast.parse()` for valid Python 3.
2. Regex fallback (`^[ \t]*(?:import|from)\s+([\w]+)`) for Python 2 or broken syntax.
3. Filter stdlib using:
   - `sys.stdlib_module_names` (Python 3.10+)
   - Hardcoded Python 2 stdlib set (`PY2_STDLIB`, ~200 modules)
   - Runtime `importlib.util.find_spec()` check (`_is_stdlib_runtime`)

**Django app module filter:**
When a top-level name appears *only* via `from X.{submodule} import Y` where `submodule` is in `{models, views, urls, admin, serializers, forms, tasks, signals, managers, migrations}`, it is classified as a local Django app module and excluded. Names that also appear in any direct `import X` or multi-level `from X.Y.Z import …` are always included.

**Output:** `['flask', 'numpy', 'requests', ...]` — sorted list of third-party top-level import names.

**Alias heuristic:** Usage of conventional aliases (`np.`, `pd.`, `plt.`, `sns.`, `tf.`, etc.) is detected via regex even when the explicit import statement is absent from the snippet.

---

## Step 3 — Import → Package Mapping

**File:** `helpers/package_mapper.py`
**LLM:** Tier 3 only (when all deterministic tiers fail)

**Pre-filter:** A hardcoded `_skip_list` (`core`, `utils`, `config`, `tests`, `settings`, `db`, `api`, `app`, `models`, `views`, `controllers`, `base`, `constants`, `__future__`) is applied before any tier runs.

**Resolution tiers (in order):**

| Tier | Method | Examples |
|------|--------|---------|
| Pre-2 | `_COLLISION_TABLE` — hardcoded unambiguous mappings (checked before any network call) | `cv2→opencv-python`, `yaml→PyYAML`, `bs4→beautifulsoup4`, `daemon→python-daemon` |
| 1 | Disk cache (`pypi_mapping_cache.json`) — LLM-discovered mappings persisted from previous runs | Any previously seen mapping |
| 2 | PyPI HEAD check — exact case, lowercase, capitalized | `flask→flask`, `Flask→Flask` |
| 2.5 | Generic name-variant patterns — `_VARIANT_PATTERNS` (9 structural rules) | `readability→readability-lxml`, `mpd→python-mpd2` |
| 3 | LLM (`identify_package_for_import`) — called only when all above fail; result validated against PyPI | `haystack→django-haystack` |

**Variant patterns** (`_VARIANT_PATTERNS`): `{name}-lxml`, `python-{name}`, `python-{name}2`, `py{name}`, `{name}2`, `{name}3`, `{name}-python`, `{name}-client`, `{name}-py`

**Caching:** All non-trivial mappings (where `pkg.lower() != import_name.lower()`) are saved to `ref_files/pypi_mapping_cache.json`. Subsequent runs skip the LLM entirely.

**Replacement search** (`find_replacement_package`): Separate method used by Step 4b and the Docker loop when a package is dead or renamed. Tries variant patterns (Tier A) then LLM (`suggest_replacement_package`, Tier B). Results are cached to avoid repeat searches.

**Binary variant** (`get_binary_variant`): Checks if `{name}-binary` exists on PyPI (e.g., `psycopg2-binary`). Called by the Docker loop on `NonZeroCode` failures.

**Output:** `{ 'cv2': 'opencv-python', 'flask': 'flask', 'dns': 'dnspython', ... }`

---

## Step 4 — Constraint Graph Building

**File:** `helpers/constraint_graph.py`
**LLM:** Only when `requires_dist` is `None` on PyPI for the top `LLM_DEP_VERSIONS = 5` candidates

**Process per package:**

1. **Version candidate selection** (`_get_candidate_versions`):
   - Query `https://pypi.org/pypi/{pkg}/json` for all releases.
   - Skip yanked releases and versions with non-digit version strings.
   - Filter by `requires_python` compatibility: if any non-yanked file has an explicit `requires_python`, only releases where at least one such file is compatible are kept (prevents sdists without `requires_python` from masking wheel incompatibilities for old packages like `opencv-python`).
   - Prefer stable releases over pre-releases when both exist.
   - Take at most `MAX_VERSIONS = 8` candidates: newest 5 + evenly sampled historical versions.
   - Full candidate lists with `upload_time` are stored in `_upload_time_cache` for era-biased re-selection.
   - Results cached in `_version_cache` (key: `pkg__pyver`).

   **Era-biased selection** (`build()` two-pass approach):
   - Pass 1: Fetch all candidates for all packages (populates `_upload_time_cache`).
   - Compute the snippet's estimated authorship era: for each package, take the median `upload_time` of its candidates as its midpoint; then take the median of all per-package midpoints as the era.
   - Pass 2: Re-select candidates per package by sorting by `|upload_time - era|` (closest first) instead of newest-first. This biases the solver toward versions that coexisted in the same time period, reducing temporal drift failures (VersionNotFound, NonZeroCode) for older gists.

2. **Dependency resolution per version** (`_get_deps`):
   - Query `https://pypi.org/pypi/{pkg}/{ver}/json` for `requires_dist`.
   - If `requires_dist` is present → parse into `(dep_name, specifier, is_hard=True)` tuples using `packaging.requirements.Requirement`; environment markers are evaluated against the target Python version (HARD constraint).
   - If `requires_dist` is absent:
     - If this version is in the top `LLM_DEP_VERSIONS = 5` newest → call LLM (`impute_deps`) → SOFT constraint.
     - Otherwise → return empty deps (no LLM call — saves ~0.7s per version for packages like biopython that have many old versions).
   - Results cached in `_deps_cache` (key: `pkg==ver`).

3. **Parallelism:** All packages built concurrently (outer pool, 5 workers); all versions of a package fetched concurrently (inner pool, 10 workers).

**Disk cache:** `ref_files/pypi_cache.json` stores `version_cache` and `deps_cache`. LLM-imputed entries are persisted alongside PyPI-sourced entries (factual package metadata is stable across runs).

**Output:**
```python
{
  'flask': {
    '2.3.0': {'requires': [('werkzeug', '>=2.3.3', True), ...], 'is_hard': True},
    '1.0':   {'requires': [('werkzeug', '>=0.14', True), ...],  'is_hard': True},
    ...
  }
}
```

---

## Step 4b — Dead Package Replacement

**File:** `test_executor.py` (`process_file`)
**LLM:** Only as last resort (Tier B)

After the constraint graph is built, any package with 0 candidate versions is proactively replaced before entering the Docker loop.

**Process:**
1. Collect `empty_pkgs` — packages where `graph[pkg] == {}`.
2. For each dead package, call `package_mapper.find_replacement_package(import_name, dead_pkg, python_version)`:
   - Tier A: Try `_VARIANT_PATTERNS` against PyPI.
   - Tier B: LLM fallback (`suggest_replacement_package`).
3. If a replacement is found: purge the dead package from `packages`/`graph`, update the import→package mapping, and rebuild the constraint graph for the replacement.

---

## Step 5 — SMT Solving

**File:** `helpers/smt_solver.py`
**LLM:** No

**Z3 encoding:**
- One `z3.Bool` variable per `(package, version)` pair.
- **AMO (At-Most-One):** For each package, exactly one version must be selected (`Or(*pkg_vars)` + pairwise `Not(And(a, b))`).
- **Implication constraints:** If `pkg==ver` is selected and it requires `dep specifier`, then at least one version of `dep` satisfying the specifier must also be selected.
- **Hard vs. Soft:** HARD constraints (from PyPI metadata) are always added. SOFT constraints (LLM-imputed) are skipped when `relax_soft=True`.

**Solve strategy:**
1. Try each Python version in order with hard + soft constraints (`relax_soft=False`).
2. Retry all Python versions with soft constraints relaxed (`relax_soft=True`) if step 1 returns UNSAT for all versions.
3. Fall back to greedy solver (second-from-newest version per package using `packaging.version.Version` sort) if Z3 is UNSAT for all combinations or if z3-solver is not installed.

**Z3 timeout:** 30 seconds per solve attempt.

**Output:** `{ 'python': '3.8', 'flask': '2.3.0', 'werkzeug': '2.3.7', ... }`

---

## Steps 6+7 — Docker Build Loop

**Files:** `helpers/build_dockerfile.py` (`DockerHelper`), `helpers/error_handler.py` (`ErrorHandler`), `test_executor.py` (`_docker_loop`, `_constrain_and_resolve`)
**LLM:** For system library resolution and namespace collision fallback

### Dockerfile Generation (`build_dockerfile.py`)

Modules are sorted by `_sort_by_deps` (Kahn's topological sort in `test_executor.py`) before Dockerfile generation, so build-time dependencies like numpy are always installed before packages that depend on them.

The Dockerfile is generated as:
```dockerfile
# syntax=docker/dockerfile:1
# Auto-generated by SMT-LLM
FROM --platform=linux/amd64 python:{version}
WORKDIR /app
RUN {apt_prefix}apt-get update && apt-get install -y --no-install-recommends ... && rm -rf /var/lib/apt/lists/*
RUN --mount=type=cache,target=/root/.cache/pip pip install --upgrade pip
RUN --mount=type=cache,target=/root/.cache/pip pip install --trusted-host pypi.python.org --default-timeout=100 "{module}=={ver}"
COPY snippet.py /app
CMD ["python", "/app/snippet.py"]
```

- The `apt install` block is emitted when `extra_apt_pkgs` is non-empty. This set is **proactively pre-populated** before the first build by scanning the solved packages against `_KNOWN_BUILD_DEPS` (a curated table of ~46 packages and their Debian build dependencies). Additional apt packages may be added reactively by the LLM during the Docker loop for system library or build-dep resolution.
- BuildKit cache mount (`--mount=type=cache`) shares the pip wheel cache across all builds on the Docker daemon, so packages downloaded once are served from cache on all subsequent iterations.
- For Python ≤ 3.7 (Debian Buster EOL images), `apt sources.list` is patched to use `archive.debian.org` before `apt-get update` to prevent 404s on retired repos.
- **Base image pull:** `docker image inspect python:{version}` is run first; only if the image is absent locally is `docker pull --platform linux/amd64 python:{version}` issued — avoiding a registry round-trip on every retry iteration.

**Timeouts:** Build: 450 s (`BUILD_TIMEOUT`), Run: 60 s (`RUN_TIMEOUT`).

### Error Classification (`error_handler.py`)

A two-tier classification system runs on every Docker failure to extract a mathematical constraint for the SMT graph:

**Tier 1 (Fast Path):**
Eleven error pattern groups classified via ordered regex patterns (first match wins):

| Type | Trigger | Constraint extracted |
|------|---------|---------------------|
| `VersionNotFound` | `Could not find a version that satisfies…` or `No matching distribution found for…` | `{package, bad_version, available_versions}` |
| `DependencyConflict` | `X ver requires Y specifier` | `{package, specifier, dependent, dependent_version}` |
| `ModuleNotFound` | `ModuleNotFoundError: No module named…` | `{module, full_module}` |
| `ImportError` | `ImportError: cannot import name / No module named` | `{module, full_module, from_package, full_from_package}` |
| `SyntaxError` | `SyntaxError:` | `{type}` |
| `SystemLibError` | `ImportError: libX.so…` or `error while loading shared libraries` | `{missing_lib}` |
| `NonZeroCode` | `returned a non-zero code: N` or `exit code: N` | `{code, package}` |
| `AttributeError` | `AttributeError: module 'X' has no attribute 'Y'` | `{message, module, is_module_level}` |
| `ContainerTimeout` | `ContainerRunTimeout:` | No constraint — immediate OtherPass |
| `EnvironmentErrorFallback` | Raspberry Pi libs, `OSError:`, `IOError:`, `cv2.error:`, GEOS/GDAL missing | Reclassified as `Unknown` (environment limit) |
| `ExecutionError` | `TypeError/RuntimeError/ValueError/NameError/KeyError/IndexError/NotImplementedError:` | No constraint — application-level exception |
| `Unknown` | No match | Passed to Tier 2 |

**Tier 2 (LLM Fallback):**
If Tier 1 fails to match the error (`Unknown`), the `ErrorHandler` calls `ollama_helper.analyze_error_log`. The LLM receives the tail of the error log and the current package payload, and is prompted to natively identify the root cause and output a structured JSON constraint matching one of the known types (e.g., `DependencyConflict`, `SystemLibError`).

### Build-Phase Error Handlers (`_docker_loop`, build phase)

**VersionNotFound (same package, ≥ 2 times):**
- If other Python versions are available → force Python escalation (clear `available_versions` to trigger rebuild).
- If only one Python version → try `find_replacement_package` to swap the dead package.

**Persistent failure (package has 0 graph versions, fails ≥ 2 times):**
- Try LLM namespace collision fallback (`impute_mapping_fallback`) — checks if the import was mapped to the wrong PyPI name by reading the snippet source for context.
- If LLM suggests a different package: purge old, inject new, rebuild graph, re-solve.
- If no fallback: drop the package.

**NonZeroCode:**
- Binary variant swap: try `{name}-binary` once per package (e.g., `psycopg2 → psycopg2-binary`). Swaps the package in `packages`/`graph` and re-solves.
- LLM build-dep resolution: ask `impute_build_packages` for Debian apt packages needed to compile from source (e.g., `libgdal-dev`). Tried once per package; if new apt packages are found, the Dockerfile is rebuilt with them.

**Unknown build error:** Escalate to the next Python version, rebuild the constraint graph for the new Python, and re-solve.

### Run-Phase Error Handlers (`_docker_loop`, run phase)

**OtherPass cases (dependency install succeeded, snippet cannot run standalone):**
- `DJANGO_SETTINGS_MODULE` in output — Django app context required.
- `attempted relative import` or `'__main__' is not a package` — relative import run as a top-level script.
- `SystemLibError` — missing `.so` file; LLM resolves it to `apt` packages via `impute_apt_packages` and retries with updated Dockerfile; if no resolution → OtherPass.
- Container run timeout (exceeds 60 s) — event loop or blocking I/O; returns `OtherPass`.
- No dependency error and output is empty → `Pass`; non-empty, unrecognised output → `OtherPass`.

**Module-level AttributeError:** Routes into the constraint loop (ban current version, re-solve). After ≥ 2 failures for the same module → drop package (false-positive same-name match).

**Identity mismatch detection:** When `ImportError: No module named {mod}` fires ≥ 2 times for a package installed with the same name (e.g., PyPI `readability` installs OK but `import readability` always fails):
1. Try `find_replacement_package` (variant patterns, Tier A).
2. Try LLM (`impute_mapping_fallback`, Tier B).
3. Validate: probe the replacement package on PyPI — if 0 versions, skip remap.
4. If valid replacement found: purge old, inject new, re-solve.
5. If no replacement: drop the package.

**Namespace sub-package resolution** (`_try_namespace_subpackage`): For dotted `ImportError` paths (e.g., `google.cloud.monitoring`), generates hyphenated PyPI candidates (`google-cloud-monitoring`, `google-cloud`) and injects the first one found on PyPI.

**DependencyConflict:** Add specifier constraint via `add_constraint` + ban the dependent's current version (forces solver off the conflicting pair).

**MissingModule / ImportError (new package):** Map the missing module to a PyPI package via `package_mapper.map_packages`. If the module is stdlib, ban the current version of the `from Y` package instead (API incompatibility). For dotted submodule paths, ban all current-major versions at once to force a major-version downgrade.

**SyntaxError / NonZeroCode (no candidates left):** Escalate to next Python version and rebuild constraint graph.

### `_constrain_and_resolve`

After every failed build or run, `_constrain_and_resolve` applies the structured constraint to the graph and calls the SMT solver (with greedy fallback). Packages not in the new solution are preserved from the previous state.

---

## Recovery Ladder (Post-Exhaustion)

Fires from `process_file` when `_docker_loop` exhausts all `max_loops` iterations without success.

### Phase 2 — Package Alias Re-resolution (LLM)

Condition: `last_error ∈ {VersionNotFound, ImportError, ModuleNotFound}` and Ollama is available.

For each package in `packages`, ask `impute_mapping_fallback` if it was mapped to the wrong PyPI name (snippet source is read for context). For each successful remap, rebuild the graph, re-solve, and run a fresh `_docker_loop`. A snapshot of `packages` before Phase 2 is taken so Phase 3 is not affected by packages dropped inside Phase 2's inner loop.

### Phase 3 — Python Version Sweep (Deterministic)

Tries Python versions not yet attempted, ordered by `_sweep_order` heuristic:

| Condition | Order |
|-----------|-------|
| Only Python 2 tried | `3.8, 3.9, 3.10, 3.11, 3.6` |
| `SyntaxError` + Python 2 not tried | `2.7, 3.9, 3.10, 3.11, 3.8, 3.6` |
| `SyntaxError` + Python 2 already tried | `3.9, 3.10, 3.11, 3.8, 3.6` |
| `VersionNotFound` or `NonZeroCode` | `3.10, 3.11, 3.9, 3.8, 3.6, 2.7` |
| Default | `3.9, 3.8, 3.10, 3.11, 3.6, 2.7` |

For each untried Python version: rebuild the constraint graph, re-solve, run a fresh `_docker_loop`.

### Phase 4 — Unknown Error → OtherPass

If `last_error == 'Unknown'`, the error was unclassified — dependencies installed correctly, the snippet just produced unrecognised output. Return `OtherPass` (passed=True).

---

## Result Types

| Result | Passed | Meaning |
|--------|--------|---------|
| `Pass` | True | Snippet ran and produced no output (clean exit) |
| `OtherPass` | True | Dependencies installed; snippet cannot run standalone (Django context, relative import, system lib, timeout, unrecognised output, etc.) |
| `VersionNotFound` | False | pip could not find a compatible version for a package |
| `DependencyConflict` | False | Cross-package version conflict unresolvable within budget |
| `ImportError` | False | Import fails at runtime; no valid remap found |
| `ModuleNotFound` | False | Module missing at runtime; no valid package found |
| `SyntaxError` | False | Syntax incompatible with all tried Python versions |
| `NonZeroCode` | False | pip compilation failure for all tried versions |
| `AttributeError` | False | Module-level attribute missing across all versions |
| `SystemLibError` | False | Missing `.so` not resolvable to an apt package |
| `Unknown` | False | Unclassified failure (only if recovery ladder also fails) |
| `PipelineError` | False | Internal exception in the pipeline |

---

## Key Files

| File | Role |
|------|------|
| `test_executor.py` | Main orchestrator — runs the full 7-step pipeline for one snippet; owns `_docker_loop`, `_recovery_ladder`, `_constrain_and_resolve`, `_sort_by_deps` |
| `run_batch.py` | Batch runner — walks a hard-gists directory, writes CSV results |
| `helpers/import_extractor.py` | Step 1: AST + regex import extraction with Django-app filter |
| `helpers/version_detector.py` | Step 2: vermin-based Python version detection (native API) |
| `helpers/package_mapper.py` | Step 3: 5-tier import → PyPI package mapping (collision table / disk cache / PyPI / variants / LLM) |
| `helpers/constraint_graph.py` | Step 4: PyPI version + dependency graph builder with parallel fetching |
| `helpers/smt_solver.py` | Step 5: Z3 SMT solver with soft-constraint relaxation and greedy fallback |
| `helpers/build_dockerfile.py` | Step 6: Dockerfile generation (`DockerHelper`) + Docker build/run via subprocess |
| `helpers/error_handler.py` | Step 7: Two-tier error classification (Tier 1 regex + Tier 2 LLM fallback) |
| `helpers/ollama_helper.py` | LLM interface: `impute_deps`, `identify_package_for_import`, `suggest_replacement_package`, `impute_mapping_fallback`, `impute_build_packages`, `impute_apt_packages`, `analyze_error_log` |
| `helpers/ref_files/pypi_cache.json` | Persistent version + dep cache (PyPI + LLM-imputed) |
| `helpers/ref_files/pypi_mapping_cache.json` | Persistent import → package name cache |
