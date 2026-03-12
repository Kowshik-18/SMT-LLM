"""
Step 4: Build Constraint Graph [LLM MAYBE]

Queries PyPI for package metadata. Uses LLM imputation as a fallback
if PyPI `requires_dist` is missing.
"""
import json
import os
import re
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed


class ConstraintGraph:
    """Build a package-version dependency constraint graph using PyPI metadata."""

    # Maximum candidate versions to consider per package (keeps SMT tractable)
    MAX_VERSIONS = 8
    PYPI_TIMEOUT = 10

    
    LLM_DEP_VERSIONS = 5

    def __init__(self, ollama_helper=None, logging=False):
        self.ollama_helper = ollama_helper
        self.logging = logging
        self._version_cache = {}   # pkg__pyver → [ver_str, ...]
        self._deps_cache = {}      # "pkg==ver" → (deps_list, is_hard)
        self._upload_time_cache = {}  # pkg__pyver → [(upload_time_str, ver_str, has_wheel)]

        # Persistent disk cache – survives across runs, speeds up batch processing
        self._cache_file = os.path.join(
            os.path.dirname(__file__), 'ref_files', 'pypi_cache.json'
        )
        self._load_disk_cache()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def build(self, packages, python_version):
        """
        Build a constraint graph for the given package set.

        Two-pass approach:
          Pass 1: Fetch all candidates per package (newest-first, as before).
          Pass 2: Estimate the snippet era from median upload times, then
                  re-select candidates biased toward that era.

        Args:
            packages    : dict { import_name: package_name }
            python_version: detected Python version string, e.g. '2.7', '3.6'

        Returns:
            dict {
              package_name: {
                version_str: {
                  'requires': [(dep_pkg, specifier_str, is_hard), ...],
                  'is_hard' : bool   # True = metadata from PyPI, False = LLM soft
                }
              }
            }
        """
        graph = {}
        pkg_names = list({v for v in packages.values() if v})

        if self.logging:
            print(f"  [ConstraintGraph] Building graph for: {pkg_names}")

        # -- Pass 1: collect all candidates (populates _upload_time_cache) --
        def collect_one(pkg):
            return pkg, self._get_candidate_versions(pkg, python_version)

        all_candidates = {}
        max_workers = min(5, max(1, len(pkg_names)))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(collect_one, pkg): pkg for pkg in pkg_names}
            for future in as_completed(futures):
                pkg = futures[future]
                try:
                    pkg, versions = future.result()
                    all_candidates[pkg] = versions
                except Exception as e:
                    if self.logging:
                        print(f"  [ConstraintGraph] Failed for {pkg}: {e}")
                    all_candidates[pkg] = []

        # -- Compute era from median of per-package midpoint upload times --
        era = self._estimate_era(pkg_names, python_version)
        if era and self.logging:
            print(f"  [ConstraintGraph] Estimated snippet era: {era[:10]}")

        # -- Pass 2: re-select candidates biased toward era, then fetch deps --
        def build_one(pkg):
            if era:
                versions = self._select_era_biased(pkg, python_version, era)
            else:
                versions = all_candidates.get(pkg, [])
            pkg_graph = {}

            top_versions = set(versions[:self.LLM_DEP_VERSIONS])

            def fetch_ver(ver):
                return ver, self._get_deps(
                    pkg, ver, python_version, allow_llm=(ver in top_versions)
                )

            inner_workers = min(10, max(1, len(versions)))
            with ThreadPoolExecutor(max_workers=inner_workers) as pool:
                dep_futures = {pool.submit(fetch_ver, v): v for v in versions}
                for fut in as_completed(dep_futures):
                    try:
                        ver, (deps, is_hard) = fut.result()
                        pkg_graph[ver] = {'requires': deps, 'is_hard': is_hard}
                    except Exception:
                        ver = dep_futures[fut]
                        pkg_graph[ver] = {'requires': [], 'is_hard': True}

            return pkg, pkg_graph

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(build_one, pkg): pkg for pkg in pkg_names}
            for future in as_completed(futures):
                pkg = futures[future]
                try:
                    pkg, pkg_graph = future.result()
                    graph[pkg] = pkg_graph
                    if self.logging:
                        print(f"  [ConstraintGraph] {pkg}: {len(pkg_graph)} candidate versions")
                except Exception as e:
                    if self.logging:
                        print(f"  [ConstraintGraph] Failed for {pkg}: {e}")
                    graph[pkg] = {}

        self._save_disk_cache()
        return graph

    def add_constraint(self, graph, package, specifier):
        """
        Restrict a package's allowed versions by an additional specifier.
        Used in Step 7 when Docker build returns a DependencyConflict error.
        """
        pkg = self._find_pkg_key(graph, package)
        if pkg is None:
            return graph
        try:
            from packaging.specifiers import SpecifierSet
            from packaging.version import Version
            spec = SpecifierSet(specifier)
            filtered = {
                ver: info for ver, info in graph[pkg].items()
                if self._version_in_spec(ver, spec)
            }
            if filtered:
                graph[pkg] = filtered
            elif self.logging:
                print(f"  [ConstraintGraph] add_constraint({package}{specifier}): "
                      f"no versions left after filtering – keeping all")
        except Exception as e:
            if self.logging:
                print(f"  [ConstraintGraph] add_constraint error: {e}")
        return graph

    def restrict_versions(self, graph, package, allowed_versions):
        """
        Restrict a package's candidate versions to allowed_versions.
        If no overlap exists, rebuilds stubs from pip versions.
        """
        pkg = self._find_pkg_key(graph, package)
        if pkg is None:
            return graph
        allowed_set = set(allowed_versions)
        filtered = {ver: info for ver, info in graph[pkg].items()
                    if ver in allowed_set}
        if filtered:
            graph[pkg] = filtered
        else:
            # Rebuild graph stubs with pip-reported versions.
            try:
                from packaging.version import Version
                sorted_allowed = sorted(allowed_set, key=lambda v: Version(v))
            except Exception:
                sorted_allowed = sorted(allowed_set)
            selected = sorted_allowed[-self.MAX_VERSIONS:]
            graph[pkg] = {ver: {'requires': [], 'is_hard': True} for ver in selected}
            if self.logging:
                print(f"  [ConstraintGraph] restrict_versions: no overlap for {package},"
                      f" rebuilt with {len(selected)} pip-reported versions")
        return graph

    # ------------------------------------------------------------------
    # Private: disk cache helpers
    # ------------------------------------------------------------------

    def _load_disk_cache(self):
        """Load persisted PyPI metadata from disk. Silently ignores missing/corrupt files."""
        try:
            if not os.path.exists(self._cache_file):
                return
            with open(self._cache_file) as f:
                data = json.load(f)
            self._version_cache.update(data.get('version_cache', {}))
            for key, val in data.get('deps_cache', {}).items():
                deps_list, is_hard = val
                self._deps_cache[key] = (deps_list, is_hard)
            if self.logging:
                nv = len(data.get('version_cache', {}))
                nd = len(data.get('deps_cache', {}))
                print(f"  [ConstraintGraph] Disk cache loaded: "
                      f"{nv} version entries, {nd} dep entries")
        except Exception as e:
            if self.logging:
                print(f"  [ConstraintGraph] Could not load disk cache: {e}")

    def _save_disk_cache(self):
        """Persist in-memory caches to disk (both hard and soft dep entries)."""
        try:
            os.makedirs(os.path.dirname(self._cache_file), exist_ok=True)
            data = {
                'version_cache': dict(self._version_cache),
                'deps_cache': {k: list(v) for k, v in self._deps_cache.items()},
            }
            temp_file = f"{self._cache_file}.{os.getpid()}.tmp"
            with open(temp_file, 'w') as f:
                json.dump(data, f)
            os.replace(temp_file, self._cache_file)
        except Exception as e:
            if self.logging:
                print(f"  [ConstraintGraph] Could not save disk cache: {e}")

    # ------------------------------------------------------------------
    # Private: version candidate selection
    # ------------------------------------------------------------------

    def _python_version_matches(self, requires_python, python_version):
        """
        Return True if python_version satisfies the requires_python specifier.
        Returns True (assume compatible) when requires_python is absent or unparseable.
        """
        if not requires_python:
            return True
        try:
            from packaging.specifiers import SpecifierSet
            from packaging.version import Version
            return Version(python_version) in SpecifierSet(requires_python)
        except Exception:
            return True

    def _get_candidate_versions(self, package, python_version):
        """
        Query PyPI, filter by Python compatibility, return at most MAX_VERSIONS
        candidates sorted newest-first.
        """
        cache_key = f"{package}__{python_version}"
        if cache_key in self._version_cache:
            return self._version_cache[cache_key]

        try:
            resp = requests.get(
                f"https://pypi.org/pypi/{package}/json",
                timeout=self.PYPI_TIMEOUT,
            )
            if resp.status_code != 200:
                self._version_cache[cache_key] = []
                return []
            data = resp.json()
        except Exception as e:
            if self.logging:
                print(f"  [ConstraintGraph] PyPI query failed for {package}: {e}")
            self._version_cache[cache_key] = []
            return []

        releases = data.get('releases', {})

        candidates = []   # (upload_time_str, ver_str, has_wheel)

        for ver_str, files in releases.items():
            if not files:
                continue
            # Skip fully yanked releases
            if all(f.get('yanked', False) for f in files):
                continue
            # Basic sanity check on version string
            if not re.match(r'^\d', ver_str):
                continue

            # Prefer explicit `requires_python` otherwise assume compatibility.
            non_yanked = [f for f in files if not f.get('yanked', False)]
            if non_yanked:
                explicit = [f for f in non_yanked if f.get('requires_python')]
                if explicit:
                    compatible = any(
                        self._python_version_matches(
                            f['requires_python'], python_version
                        )
                        for f in explicit
                    )
                else:
                    compatible = True  # old package, assume compat
                if not compatible:
                    continue   # skip this release — incompatible with target Python

            # Pick upload_time from the first non-yanked file
            upload_time = None
            for f in files:
                if not f.get('yanked', False) and f.get('upload_time'):
                    upload_time = f['upload_time']
                    break
            if upload_time is None:
                upload_time = '1970-01-01T00:00:00'

            # Check if wheel available for target Python.
            has_wheel = any(
                f.get('packagetype') == 'bdist_wheel'
                and self._wheel_compatible(f.get('filename', ''), python_version)
                for f in non_yanked
            )
            candidates.append((upload_time, ver_str, has_wheel))

        # Prefer stable releases over pre-releases when both exist.
        try:
            from packaging.version import Version
            stable = [(t, v, w) for t, v, w in candidates
                      if not Version(v).is_prerelease]
            if stable:
                candidates = stable
        except Exception:
            pass  # packaging not available – keep all candidates

        # Sort: wheel-available first, then by upload time (newest first).
        candidates.sort(key=lambda x: (1 if x[2] else 0, x[0]), reverse=True)

        # Store full candidate list for era-biased re-selection in build().
        self._upload_time_cache[cache_key] = list(candidates)

        selected = self._pick_top_candidates(candidates)

        if self.logging:
            print(f"  [ConstraintGraph] {package} (py{python_version}): "
                  f"{len(selected)} compatible candidates")

        self._version_cache[cache_key] = selected
        return selected

    # ------------------------------------------------------------------
    # Private: dependency resolution per version
    # ------------------------------------------------------------------

    def _get_deps(self, package, version, python_version, allow_llm=True):
        """
        Get requires_dist for a specific package version.
        Set allow_llm=False for older candidate versions to skip LLM fallbacks.
        """
        cache_key = f"{package}=={version}"
        if cache_key in self._deps_cache:
            return self._deps_cache[cache_key]

        # --- Try PyPI version-specific JSON (HARD constraint) ---
        try:
            resp = requests.get(
                f"https://pypi.org/pypi/{package}/{version}/json",
                timeout=self.PYPI_TIMEOUT,
            )
            if resp.status_code == 200:
                info = resp.json().get('info', {})
                requires_dist = info.get('requires_dist')
                if requires_dist:
                    deps = self._parse_requires_dist(requires_dist, python_version)
                    result = (deps, True)
                    self._deps_cache[cache_key] = result
                    return result
        except Exception:
            pass

        # --- LLM imputation fallback (SOFT constraint) ---
        if allow_llm and self.ollama_helper is not None:
            try:
                deps = self.ollama_helper.impute_deps(package, version, python_version)
                result = (deps, False)   # SOFT – can be relaxed if UNSAT
                self._deps_cache[cache_key] = result
                if self.logging:
                    print(f"  [ConstraintGraph] LLM imputed {package}=={version}: {deps}")
                return result
            except Exception as e:
                if self.logging:
                    print(f"  [ConstraintGraph] LLM imputation failed {package}=={version}: {e}")

        result = ([], True)  # no metadata — treat as no deps
        self._deps_cache[cache_key] = result
        return result

    def _parse_requires_dist(self, requires_dist, python_version):
        """Parse requires_dist and evaluate environment markers."""
        deps = []
        env = {
            'python_version': python_version or '3.8',
            'python_full_version': (python_version or '3.8') + '.0',
            'sys_platform': 'linux',
            'os_name': 'posix',
            'platform_system': 'Linux',
        }

        for req_str in requires_dist:
            try:
                from packaging.requirements import Requirement
                req = Requirement(req_str)

                # Evaluate marker (drop dep if it doesn't apply)
                if req.marker:
                    try:
                        if not req.marker.evaluate(env):
                            continue
                    except Exception:
                        pass   # keep on evaluation error

                dep_name = req.name.lower()
                specifier = str(req.specifier)
                deps.append((dep_name, specifier, True))

            except ImportError:
                # packaging not installed — regex fallback
                m = re.match(r'^([\w\-\.]+)\s*([>=<!,\s\d\.\*]*)', req_str)
                if m:
                    dep_name = m.group(1).lower()
                    specifier = m.group(2).strip()
                    deps.append((dep_name, specifier, True))
            except Exception:
                continue

        return deps

    # ------------------------------------------------------------------
    # Private: utilities
    # ------------------------------------------------------------------

    def _pick_top_candidates(self, candidates):
        """Select up to MAX_VERSIONS from a sorted candidate list (newest-first)."""
        if len(candidates) <= self.MAX_VERSIONS:
            return [ver for _, ver, _ in candidates]
        selected = []
        for _, ver, _ in candidates[:5]:
            if ver not in selected:
                selected.append(ver)
        remaining = self.MAX_VERSIONS - 5
        pool = candidates[5:]
        if pool:
            step = len(pool) / float(remaining)
            for i in range(remaining):
                idx = int(i * step)
                ver = pool[idx][1]
                if ver not in selected:
                    selected.append(ver)
        return selected

    def _estimate_era(self, pkg_names, python_version):
        """
        Estimate the snippet authorship era from per-package midpoint upload times.
        Returns an ISO timestamp string or None if insufficient data.
        """
        from datetime import datetime
        midpoints = []
        for pkg in pkg_names:
            cache_key = f"{pkg}__{python_version}"
            cands = self._upload_time_cache.get(cache_key, [])
            if not cands:
                continue
            # Parse upload times, take the median as midpoint for this package.
            times = []
            for ut, _, _ in cands:
                try:
                    times.append(datetime.fromisoformat(ut.replace('Z', '+00:00').rstrip('+')))
                except Exception:
                    continue
            if not times:
                continue
            times.sort()
            midpoints.append(times[len(times) // 2])
        if not midpoints:
            return None
        midpoints.sort()
        era = midpoints[len(midpoints) // 2]
        return era.isoformat()

    def _select_era_biased(self, package, python_version, era_iso):
        """
        Re-select candidates for a package, biased toward the estimated era.
        Picks the 5 closest-to-era versions + 3 sampled from the rest.
        """
        from datetime import datetime
        cache_key = f"{package}__{python_version}"
        candidates = self._upload_time_cache.get(cache_key, [])
        if not candidates:
            return self._version_cache.get(cache_key, [])

        try:
            era_dt = datetime.fromisoformat(era_iso.replace('Z', '+00:00').rstrip('+'))
        except Exception:
            return self._version_cache.get(cache_key, [])

        # Score each candidate by temporal distance to era.
        scored = []
        for ut, ver, has_wheel in candidates:
            try:
                dt = datetime.fromisoformat(ut.replace('Z', '+00:00').rstrip('+'))
                dist = abs((dt - era_dt).total_seconds())
            except Exception:
                dist = float('inf')
            scored.append((dist, has_wheel, ut, ver))

        # Sort by distance (closest first), break ties by wheel-available.
        scored.sort(key=lambda x: (x[0], 0 if x[1] else 1))

        if len(scored) <= self.MAX_VERSIONS:
            selected = [ver for _, _, _, ver in scored]
        else:
            selected = []
            for _, _, _, ver in scored[:5]:
                if ver not in selected:
                    selected.append(ver)
            pool = scored[5:]
            remaining = self.MAX_VERSIONS - len(selected)
            if pool and remaining > 0:
                step = len(pool) / float(remaining)
                for i in range(remaining):
                    idx = int(i * step)
                    ver = pool[idx][3]
                    if ver not in selected:
                        selected.append(ver)

        # Update the version cache so downstream uses era-biased selection.
        self._version_cache[cache_key] = selected

        if self.logging:
            print(f"  [ConstraintGraph] {package} era-biased: {selected}")

        return selected

    def _find_pkg_key(self, graph, package):
        """Find a package key in the graph (case/hyphen-insensitive)."""
        norm = package.lower().replace('-', '_')
        for k in graph:
            if k.lower().replace('-', '_') == norm:
                return k
        return None

    def _version_in_spec(self, ver_str, spec):
        """Return True if ver_str satisfies the SpecifierSet."""
        try:
            from packaging.version import Version
            return Version(ver_str) in spec
        except Exception:
            return True   # don't filter on parse error

    def _wheel_compatible(self, filename, python_version):
        """Return True if the wheel filename matches python_version."""
        if not filename.endswith('.whl'):
            return False
        try:
            stem  = filename[:-4]       # strip .whl
            parts = stem.split('-')
            if len(parts) < 5:
                return False
            pytag_field = parts[-3]     # e.g. "cp27", "py2.py3", "cp38"
            major = python_version[0]   # "2" or "3"
            for tag in pytag_field.split('.'):
                if tag == f'py{major}':
                    return True         # py2 or py3 universal tag
                if (tag.startswith('cp') and len(tag) >= 3
                        and tag[2] == major):
                    return True         # cpXY — CPython X.Y
            return False
        except Exception:
            return False
