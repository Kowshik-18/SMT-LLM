# Step 5: SMT Solving (Z3 Theorem Prover)

## Overview

| Property | Value |
|----------|-------|
| **File** | `helpers/smt_solver.py` |
| **Class** | `SMTSolver` |
| **LLM** | No |
| **Typical time** | < 1 s |

## Objective

Given the constraint graph built in Step 4, find a satisfying assignment of one version per package (and one Python version) such that all declared dependency specifiers are simultaneously satisfied. Return the minimal consistent version set to use in Step 6.

## Encoding

### Boolean Variables

One `z3.Bool` variable is created per `(package, version)` pair in the constraint graph. Variable names are sanitised to `v_{pkg}_{ver}` (non-alphanumeric characters replaced with `_`).

### Constraints Added to the Z3 Solver

**1. At-Least-One (ALO):** For each package, at least one version must be selected:
```
Or(flask_2_3_3, flask_2_2_5, flask_1_1_4, ...)
```

**2. At-Most-One (AMO):** For each package, no two versions may be selected simultaneously (pairwise exclusion):
```
Not(And(flask_2_3_3, flask_2_2_5))
Not(And(flask_2_3_3, flask_1_1_4))
...
```

**3. Implication constraints (dependency edges):** If a particular version of a package is selected, and that version declares a dependency on another package with a version specifier, then at least one version of the dependency that satisfies the specifier must also be selected:
```
flask_2_3_3 → Or(werkzeug_2_3_3, werkzeug_2_3_7, ...)
```
Only transitive dependencies that are already in the graph (i.e., packages that were identified in Step 3) are included. Dependencies on packages not in the graph are ignored.

**4. HARD vs. SOFT filtering:** When `relax_soft=True`, all dependency edges originating from a version entry with `is_hard=False` are skipped entirely. This allows the solver to find a solution by ignoring LLM-imputed constraints that may be incorrect.

## Solve Strategy

`_z3_solve(graph, python_versions)` runs the following sequence:

1. **Hard + soft pass:** For each Python version in `python_versions` (in order), call `_z3_for_python(graph, py_ver, relax_soft=False)`. If the solver returns `sat`, extract the model and return immediately.

2. **Soft-relaxed pass:** If no Python version was satisfiable with all constraints, retry each Python version with `relax_soft=True`. If the solver returns `sat` on any version, return that solution (and log that soft constraints were relaxed).

3. **Greedy fallback:** If Z3 returns `unsat` for all (python_version, relax_soft) combinations, or if `z3-solver` is not installed, fall back to `_greedy_solve`.

**Z3 timeout:** Each `solver.check()` call is given a 30-second timeout (`solver.set("timeout", 30000)`). A timeout is treated as UNSAT for that attempt.

## Greedy Fallback (`_greedy_solve`)

Used when Z3 is unavailable or when all Z3 attempts return UNSAT:

- Python version: first element of `python_versions`.
- Per package: sort candidate versions using `packaging.version.Version` (newest-last), then pick the **second-from-newest** version (index -2, or the only version if there is just one).

The second-from-newest heuristic avoids very recent releases that may lack old-style dependency metadata, which can cause unexpected runtime failures even when install succeeds.

## Model Extraction

When `solver.check()` returns `z3.sat`, the model is read as:
```python
for (pkg, ver), bv in bool_vars.items():
    val = model[bv]
    if val is not None and z3.is_true(val):
        solution[pkg] = ver
```

The `'python'` key is added to the solution dict by the caller with the Python version that was satisfiable.

## Output

```python
{
    'python':   '3.8',
    'flask':    '2.3.3',
    'werkzeug': '2.3.7',
    'jinja2':   '3.1.2',
}
```

A dict mapping `'python'` and each package name to its selected version string. Passed to the Docker loop in Step 6.

## Design Notes

- **UNSAT handling relaxes all SOFT constraints at once.** The solver does not compute an unsat core or selectively drop individual LLM constraints. It simply disables all SOFT-tagged dependency edges uniformly in the retry pass. This is simpler and fast enough given the small graph sizes (typically < 20 packages × 8 versions = < 160 boolean variables).
- **Z3 is fast for this scale.** At < 160 boolean variables and < 1000 clauses, Z3 solves in milliseconds. The 30-second timeout is a safety ceiling for pathological inputs, not a practical concern.
- **Greedy fallback always returns a result.** Unlike Z3 (which can return UNSAT), the greedy solver always picks some version per package. This means the Docker loop will always have something to try, even if the greedy choice is wrong — errors are handled iteratively in Steps 6+7.
- **z3-solver is optional.** If `import z3` fails at startup (`_probe_z3`), the class silently degrades to the greedy solver for every call. The pipeline continues to function; it just starts from a less-informed initial version assignment.
