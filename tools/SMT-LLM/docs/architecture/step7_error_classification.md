# Step 7: Error Classification & Constraint Loop

## Overview

| Property | Value |
|----------|-------|
| **Primary files** | `helpers/error_handler.py` (`ErrorHandler`), `test_executor.py` (`_docker_loop`, `_constrain_and_resolve`) |
| **LLM** | Used for system library resolution, build-dep resolution, and namespace collision fallback |
| **Loop budget** | CLI default: 7 iterations (`--loop`); `SMTLLMExecutor` class default: 5; Recovery Ladder phases: 3 (`_RECOVERY_MAX_LOOPS`) |

## Objective

Classify the Docker build or run failure into a structured error type, extract an actionable constraint, apply it to the constraint graph, re-solve with Z3, and retry — iteratively narrowing the solution space until either a valid environment is found or the loop budget is exhausted.

## Error Classification (`ErrorHandler.classify`)

Eleven error pattern groups are matched via ordered regex patterns (first match wins; some groups have multiple patterns). The classifier returns `(error_type: str, constraint: dict | None)`.

| Type | Trigger pattern | Constraint extracted |
|------|----------------|---------------------|
| `VersionNotFound` | `Could not find a version that satisfies the requirement X==Y` or `No matching distribution found for X==Y` | `{package, bad_version, available_versions}` |
| `DependencyConflict` | `X Y requires Z specifier` | `{package, specifier, dependent, dependent_version}` |
| `ModuleNotFound` | `ModuleNotFoundError: No module named 'X'` | `{module, full_module}` (internal type: `MissingModule`) |
| `ImportError` | `ImportError: cannot import name / No module named` | `{module, full_module, from_package, full_from_package}` |
| `SyntaxError` | `SyntaxError:` | `{type, message}` |
| `SystemLibError` | `ImportError: libX.so…` or `error while loading shared libraries: libX.so` | `{missing_lib}` |
| `NonZeroCode` | `returned a non-zero code: N` or `exit code: N` | `{code, package}` |
| `AttributeError` | `AttributeError: module 'X' has no attribute 'Y'` | `{message, module, is_module_level}` |
| `ContainerTimeout` | `ContainerRunTimeout:` in run output | No constraint — handled immediately as OtherPass |
| `EnvironmentErrorFallback` | Raspberry Pi libs (`libmmal.so`, `libbcm_host.so`), `OSError:`, `IOError:`, `FileNotFoundError:`, `cv2.error:`, missing GEOS/GDAL | Reclassified as `Unknown` (OS/environment limit, not a pip dependency) |
| `ExecutionError` | `TypeError/RuntimeError/ValueError/NameError/KeyError/IndexError/NotImplementedError:` | No constraint — application-level exception, not a dependency error |
| `Unknown` | No pattern matched | `None` |

`SystemLibError` is placed before `NonZeroCode` in the pattern list so that missing shared library errors are classified specifically rather than caught by the more general exit-code pattern.

## The Docker Loop (`_docker_loop`)

`_docker_loop` runs for at most `max_loops` iterations. Each iteration:

1. Calls `_sort_by_deps` to topologically order the current package-version dict.
2. Calls `docker.create_dockerfile(...)` to write a new Dockerfile.
3. Calls `docker.build_dockerfile(...)`:
   - On **build success** → proceed to the run phase.
   - On **build failure** → classify error and apply build-phase handler (see below).
4. Calls `docker.run_container_test()`:
   - On **run success** (dependency error type not detected) → return `Pass` or `OtherPass`.
   - On **run failure** → classify error and apply run-phase handler (see below).

### Build-Phase Handlers

#### VersionNotFound

Tracks consecutive `VersionNotFound` failures per package in `vnf_fail_counts`. On the **second failure** for the same package:
- If other Python versions remain in `python_versions` → force Python escalation by clearing `available_versions`, causing `_constrain_and_resolve` to rebuild the graph for the next Python version.
- If only one Python version → call `find_replacement_package` to swap the package; if a replacement is found, purge old, inject new, rebuild graph, re-solve, and reset counters.

#### Persistent failure (0 graph versions, ≥ 2 failures)

Tracks `pkg_fail_counts`. When a package has 0 real installable versions in the graph and fails ≥ 2 times:
1. If Ollama is available: call `impute_mapping_fallback(culprit, packages, file_path)` — the LLM reads the snippet and checks if the import was mapped to the wrong PyPI name.
2. If LLM returns a valid remap: purge old, inject new, rebuild graph, re-solve, continue.
3. If no remap: drop the package from `llm_eval['python_modules']` and purge from `packages`/`graph`.

#### NonZeroCode

1. **Binary variant swap** (tried once per package): `get_binary_variant(failing_pkg)` → if `{name}-binary` exists on PyPI (e.g., `psycopg2-binary`), swap the package in `packages`/`graph`, rebuild, re-solve, continue.
2. **LLM build-dep resolution** (tried once per package, after binary swap fails): `impute_build_packages(failing_pkg, build_output, base_image)` → LLM returns a list of Debian apt package names needed to compile from source (e.g., `['libgdal-dev', 'libgeos-dev']`). If new apt packages are returned, they are added to `extra_apt_pkgs` and the Dockerfile is rebuilt with an `apt install` block.

#### Unknown build error

Escalate to the next Python version: rebuild the constraint graph for the new Python, re-solve, update `llm_eval`.

### Run-Phase Handlers

#### OtherPass (not a dependency failure)

The following conditions result in an immediate `OtherPass` return (`passed=True`) without consuming another loop iteration:

| Condition | Detection |
|-----------|-----------|
| Django app context required | `'DJANGO_SETTINGS_MODULE'` in run output |
| Relative import run as top-level script | `'attempted relative import'` in output, or `ModuleNotFound` with `module == '__main__'`, or `"'__main__' is not a package"` in output |
| Container run timeout | `'ContainerRunTimeout'` suffix appended by `run_container_test` |
| SystemLibError — LLM resolved | LLM returns apt packages → add to `extra_apt_pkgs`, retry |
| SystemLibError — LLM could not resolve | No apt packages returned → `OtherPass` |

#### DependencyConflict

- `constraint_graph.add_constraint(graph, pkg, specifier)` narrows the allowed versions for the conflicting package.
- The current version of the `dependent` is also banned from the graph to force the solver off the conflicting pair.

#### MissingModule / ImportError (new package to install)

1. Check if `module` is stdlib (`_filter_stdlib`). If yes → API incompatibility, not a missing package.
2. If not stdlib: `package_mapper.map_packages([module])` → add the new package to `packages` and `graph`.
3. If the new package has 0 versions → ask LLM for a namespace collision fallback.
4. If `module` is stdlib (from a `from Y import module` error) → ban the current version of package `Y` (API removed in newer version).
5. If the error is for a dotted sub-module path (`from X.Y.Z import ...`): try `_try_namespace_subpackage` first (converts `google.cloud.monitoring` → PyPI candidates `google-cloud-monitoring`, `google-cloud`). If no namespace package found → ban all current-major versions of the parent package to force a major-version downgrade.

#### AttributeError (module-level)

`is_module_level=True` (matched by `module 'X' has no attribute 'Y'`) routes the error into the constraint loop:
- Ban the current version of the module's package and re-solve.
- Track in `attr_fail_counts`. After ≥ 2 failures for the same module → drop package (false-positive same-name match, e.g., a local `config` module that shadows a PyPI package).

#### Identity mismatch detection (ImportError, ≥ 2 failures)

Triggered when `No module named {mod}` fires ≥ 2 times for a package installed under the same name (e.g., PyPI `readability` installs successfully but `import readability` always fails, because the correct package is `readability-lxml`).

1. Tier 1 (deterministic): `find_replacement_package(mod, installed_pkg)` — try variant patterns.
2. Tier 2 (LLM): `impute_mapping_fallback(mod, packages, file_path)`.
3. Validate replacement: probe PyPI — if 0 installable versions, skip remap.
4. If valid: purge old, inject new, rebuild graph, re-solve.
5. If none: drop the package.

#### SyntaxError

Remove current Python version from `python_versions`, rebuild constraint graph for the next version, re-solve.

#### NonZeroCode (run phase)

Ban the failing version of the package. If no candidate versions remain → escalate Python version, rebuild graph.

### `_constrain_and_resolve`

Called after every build or run failure (for error types not handled by the special-case paths above). Applies the structured constraint to the graph (`add_constraint`, `restrict_versions`, or direct graph surgery), then calls `smt_solver.solve()` with greedy fallback. Packages in the previous solution not in the new solution are preserved from the old state.

## The Recovery Ladder (Post-Exhaustion)

If `_docker_loop` exhausts all `max_loops` iterations without returning `passed=True`, `_recovery_ladder` runs three phases:

### Phase 2 — Package Alias Re-resolution (LLM)

Condition: `last_error ∈ {VersionNotFound, ImportError, ModuleNotFound}` and Ollama is available.

For each package in `packages`, call `impute_mapping_fallback(pkg_name, packages, file_path)`. For any successful remap: rebuild graph, re-solve, run a fresh `_docker_loop`. A `packages_snapshot` taken before Phase 2 ensures Phase 3 is not contaminated by packages dropped inside Phase 2's inner loop.

### Phase 3 — Python Version Sweep (Deterministic)

Tries untried Python versions in an order determined by `_sweep_order(last_error, tried_pythons)`:

| Condition | Sweep order |
|-----------|------------|
| Only Python 2 was tried | `3.8, 3.9, 3.10, 3.11, 3.6` |
| `SyntaxError` + Python 2 not tried | `2.7, 3.9, 3.10, 3.11, 3.8, 3.6` |
| `SyntaxError` + Python 2 already tried | `3.9, 3.10, 3.11, 3.8, 3.6` |
| `VersionNotFound` or `NonZeroCode` | `3.10, 3.11, 3.9, 3.8, 3.6, 2.7` |
| Default | `3.9, 3.8, 3.10, 3.11, 3.6, 2.7` |

For each untried Python version: restore `packages` from the pre-Phase-2 snapshot, rebuild graph, re-solve, run a fresh `_docker_loop`.

### Phase 4 — Unknown Error → OtherPass

If `last_error == 'Unknown'` after all phases: return `OtherPass` (`passed=True`). An unclassified error means the error output was unrecognised, which implies dependency installation succeeded and the snippet produced unexpected but non-error output.

## Result Types

| Result | Passed | Set when |
|--------|--------|---------|
| `Pass` | True | Build + run succeeded; container output is empty |
| `OtherPass` | True | Dependencies installed correctly; snippet cannot run standalone (Django, relative import, system lib, timeout, unrecognised output) |
| `VersionNotFound` | False | pip cannot find a compatible version; loop budget exhausted |
| `DependencyConflict` | False | Cross-package conflict unresolvable within budget |
| `ImportError` | False | Runtime import failure; no valid remap found |
| `ModuleNotFound` | False | Module missing at runtime; no valid package found |
| `SyntaxError` | False | Incompatible with all tried Python versions |
| `NonZeroCode` | False | pip compilation failure for all tried versions |
| `AttributeError` | False | Module-level attribute missing across all versions |
| `SystemLibError` | False | Missing `.so` not resolvable to apt package |
| `Unknown` | False | Unclassified failure after all recovery phases |
| `PipelineError` | False | Internal exception in the orchestrator |
