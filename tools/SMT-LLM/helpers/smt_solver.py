"""
Step 5: SMT Solve [NO LLM]

Encodes dependencies as Z3 constraints to find satisfying package versions.
Falls back to a greedy solver if Z3 is unavailable or unsatisfiable.
"""
import re


class SMTSolver:
    """Solve package-version constraints using Z3 SMT or greedy fallback."""

    def __init__(self, logging=False):
        self.logging = logging
        self._z3_ok = self._probe_z3()

    def _probe_z3(self):
        try:
            import z3  # noqa: F401
            return True
        except ImportError:
            if self.logging:
                print("  [SMTSolver] z3-solver not installed – using greedy fallback")
            return False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def solve(self, packages, constraint_graph, python_versions):
        """
        Find a satisfying version assignment for all packages.

        Args:
            packages          : dict { import_name: package_name }
            constraint_graph  : output of ConstraintGraph.build()
            python_versions   : ordered list of candidate Python versions

        Returns:
            dict { 'python': version_str, package_name: version_str, ... }
            or None if completely unsolvable (rare; greedy always returns something)
        """
        if self._z3_ok:
            result = self._z3_solve(constraint_graph, python_versions)
        else:
            result = self._greedy_solve(constraint_graph, python_versions)

        return result

    # ------------------------------------------------------------------
    # Z3-based solver
    # ------------------------------------------------------------------

    def _z3_solve(self, graph, python_versions):
        """Try each Python version with Z3 (hard constraints, then soft relaxed)."""
        for py_ver in python_versions:
            if self.logging:
                print(f"  [SMTSolver] Trying Python {py_ver} with Z3 (hard+soft)...")
            result = self._z3_for_python(graph, py_ver, relax_soft=False)
            if result is not None:
                result['python'] = py_ver
                return result

        # Retry with soft constraints relaxed
        for py_ver in python_versions:
            if self.logging:
                print(f"  [SMTSolver] Retrying Python {py_ver} (soft constraints relaxed)...")
            result = self._z3_for_python(graph, py_ver, relax_soft=True)
            if result is not None:
                result['python'] = py_ver
                if self.logging:
                    print(f"  [SMTSolver] Solved with relaxed soft constraints (Python {py_ver})")
                return result

        if self.logging:
            print("  [SMTSolver] Z3 UNSAT – falling back to greedy solver")
        return self._greedy_solve(graph, python_versions)

    def _z3_for_python(self, graph, python_version, relax_soft=False):
        """
        Run Z3 solver for a single Python version.

        Returns a solution dict {pkg: ver} or None if UNSAT.
        """
        import z3

        solver = z3.Solver()
        solver.set("timeout", 30000)   # 30 s ceiling per attempt

        bool_vars = {}        # (pkg, ver) → z3.Bool
        pkg_var_lists = {}    # pkg → [z3.Bool, ...]

        # ── Create Boolean variables + AMO constraints ──────────────────
        for pkg, versions in graph.items():
            if not versions:
                continue
            pkg_vars = []
            for ver in versions:
                vname = self._var_name(pkg, ver)
                bv = z3.Bool(vname)
                bool_vars[(pkg, ver)] = bv
                pkg_vars.append(bv)

            if pkg_vars:
                # At least one version must be selected
                solver.add(z3.Or(*pkg_vars))
                # At most one version (pairwise)
                for i in range(len(pkg_vars)):
                    for j in range(i + 1, len(pkg_vars)):
                        solver.add(z3.Not(z3.And(pkg_vars[i], pkg_vars[j])))

            pkg_var_lists[pkg] = pkg_vars

        # ── Dependency implication constraints ───────────────────────────
        for pkg, versions in graph.items():
            for ver, info in versions.items():
                if (pkg, ver) not in bool_vars:
                    continue

                is_hard = info.get('is_hard', True)
                if relax_soft and not is_hard:
                    continue   # Skip soft when relaxing

                pkg_ver_var = bool_vars[(pkg, ver)]

                for dep_name, specifier_str, dep_is_hard in info.get('requires', []):
                    if relax_soft and not dep_is_hard:
                        continue

                    # Normalise dep name and find it in the graph
                    dep_key = self._find_key(graph, dep_name)
                    if dep_key is None:
                        continue   # Transitive dep not in our set – skip

                    # Collect version booleans that satisfy the specifier
                    dep_vars = self._satisfying_vars(
                        bool_vars, dep_key, graph[dep_key], specifier_str
                    )
                    if dep_vars:
                        solver.add(z3.Implies(pkg_ver_var, z3.Or(*dep_vars)))

        # ── Check satisfiability ─────────────────────────────────────────
        check = solver.check()
        if check == z3.sat:
            model = solver.model()
            solution = {}
            for (pkg, ver), bv in bool_vars.items():
                val = model[bv]
                if val is not None and z3.is_true(val):
                    solution[pkg] = ver
            return solution

        if self.logging:
            print(f"  [SMTSolver] UNSAT for Python {python_version}"
                  f" (relax_soft={relax_soft})")
        return None

    # ------------------------------------------------------------------
    # Greedy fallback solver
    # ------------------------------------------------------------------

    def _greedy_solve(self, graph, python_versions):
        """
        Greedy fallback: pick the second-newest available version per package.
        """
        py_ver = python_versions[0] if python_versions else '3.8'
        solution = {'python': py_ver}

        for pkg, versions in graph.items():
            if not versions:
                continue
            ver_list = self._sorted_versions(list(versions.keys()))
            if not ver_list:
                continue
            # Pick second-from-newest (index -2), or newest if only one
            idx = max(0, len(ver_list) - 2)
            solution[pkg] = ver_list[idx]

        return solution

    # ------------------------------------------------------------------
    # Private utilities
    # ------------------------------------------------------------------

    def _var_name(self, pkg, ver):
        """Create a safe Z3 Boolean variable name."""
        safe_pkg = re.sub(r'[^a-zA-Z0-9]', '_', pkg)
        safe_ver = re.sub(r'[^a-zA-Z0-9]', '_', ver)
        return f"v_{safe_pkg}_{safe_ver}"

    def _find_key(self, graph, dep_name):
        """Find a package key in the graph regardless of case / hyphen style."""
        norm = dep_name.lower().replace('-', '_').replace('.', '_')
        for k in graph:
            if k.lower().replace('-', '_').replace('.', '_') == norm:
                return k
        return None

    def _satisfying_vars(self, bool_vars, dep_key, dep_versions, specifier_str):
        """Return Z3 Bool variables for dep versions that satisfy specifier."""
        result = []
        try:
            from packaging.specifiers import SpecifierSet
            from packaging.version import Version
            spec = SpecifierSet(specifier_str)
            for dv in dep_versions:
                try:
                    if Version(dv) in spec and (dep_key, dv) in bool_vars:
                        result.append(bool_vars[(dep_key, dv)])
                except Exception:
                    continue
        except Exception:
            # packaging not available or bad specifier – allow all versions
            for dv in dep_versions:
                if (dep_key, dv) in bool_vars:
                    result.append(bool_vars[(dep_key, dv)])
        return result

    def _sorted_versions(self, versions):
        """Sort version strings newest-last."""
        try:
            from packaging.version import Version
            return sorted(versions, key=lambda v: Version(v))
        except Exception:
            return sorted(versions)
