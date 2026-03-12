"""
SMT-LLM Main Orchestrator

Processes one Python snippet file through the 7-step pipeline.
Outputs a YAML log and returns a dictionary with the results.
"""
import argparse
import os
import sys
import time
import yaml

from helpers.import_extractor import ImportExtractor
from helpers.version_detector import VersionDetector
from helpers.package_mapper import PackageMapper
from helpers.constraint_graph import ConstraintGraph
from helpers.smt_solver import SMTSolver
from helpers.build_dockerfile import DockerHelper
from helpers.error_handler import ErrorHandler
from helpers.ollama_helper import OllamaHelper


# ---------------------------------------------------------------------------
# Result type constants (mirrors PLLM naming for CSV compatibility)
# ---------------------------------------------------------------------------
PASS       = 'Pass'
OTHER_PASS = 'OtherPass'
FAIL_TYPES = (
    'VersionNotFound', 'DependencyConflict', 'ModuleNotFound',
    'ImportError', 'SyntaxError', 'NonZeroCode', 'AttributeError',
    'SystemLibError', 'Unknown', 'PipelineError', 'SMTFailed',
)

# Ordered list used by Phase 3 of the recovery ladder.
# Newer Pythons are tried first because they have better wheel coverage.
_FULL_PYTHON_SWEEP = ['3.9', '3.8', '3.10', '3.11', '3.6', '2.7']


# ---------------------------------------------------------------------------
# Main executor class
# ---------------------------------------------------------------------------

class SMTLLMExecutor:
    """
    Ties together all 7 pipeline steps for a single snippet.py file.
    """

    # Platform-specific or built-in modules impossible to install via Linux pip.
    _PLATFORM_SPECIFIC_MODULES = frozenset({
        # Sublime Text plugin API (not distributed via pip)
        'sublime', 'sublime_plugin', 'sublime_api',
        # macOS-only framework bindings (no Linux wheels)
        'Foundation', 'AppKit', 'Cocoa', 'objc', 'objc_util',
        'CoreFoundation', 'CoreGraphics', 'CoreData', 'Quartz',
        # Blender game engine / internal modules (only available inside Blender)
        'bge', 'bgl', 'blf', 'bmesh', 'aud',
        # Java/Jython namespace roots (Android SDK, J2EE — never PyPI packages)
        'com', 'javax',
        # Windows-only stdlib / platform modules (not available on Linux)
        'winreg', '_winreg',          # Windows registry (stdlib on Windows only)
        'msvcrt', 'msilib', 'winsound',  # Windows C runtime / MSI / audio
        'nt', '_nt_support',           # Windows OS internals
        # Windows-only third-party packages (pywin32 family)
        'win32api', 'win32con', 'win32gui', 'win32com',
        'win32process', 'win32security', 'win32service',
        'win32net', 'win32print', 'win32clipboard',
        'pywintypes', 'pythoncom', 'comtypes',
        'winerror', 'winnt',
    })

    # Packages with massive wheels (>200 MB); limit retries to save time.
    _LARGE_PACKAGES = frozenset({
        # Deep-learning frameworks
        'tensorflow', 'tensorflow-gpu', 'tensorflow-cpu', 'tensorflow-macos',
        'tf-nightly', 'tf-nightly-gpu',
        'torch', 'torchvision', 'torchaudio',
        'keras', 'keras-nightly',
        'jax', 'jaxlib', 'flax',
        'mxnet', 'paddlepaddle', 'paddlepaddle-gpu', 'oneflow',
        # GPU / CUDA helpers
        'cupy', 'cupy-cuda102', 'cupy-cuda110', 'cupy-cuda111', 'cupy-cuda112',
        # Large CV packages
        'opencv-python', 'opencv-python-headless', 'opencv-contrib-python',
    })

    # Common system tools that should be routed to apt-get.
    _KNOWN_SYSTEM_TOOLS = frozenset({
        'git', 'make', 'cmake', 'gcc', 'g++', 'wget', 'curl',
        'unzip', 'tar', 'pkg-config', 'rustc', 'cargo'
    })

    # Python toolchain packages managed by base image.
    _PYTHON_TOOLCHAIN = frozenset({
        'setuptools', 'pip', 'wheel', 'distribute', 'pkg_resources', 'setuptools_scm',
    })

    # Curated apt build-dependency lists.
    # Sources for additional entries:
    #   https://github.com/docker-library/python/issues/558  (scipy/scikit-learn on slim)
    #   https://github.com/docker-library/python/issues/678  (C-extension builds on Alpine/slim)
    #   https://github.com/jfloff/alpine-python              (Alpine build deps)
    #   https://github.com/confluentinc/confluent-kafka-python/blob/master/examples/docker/Dockerfile.alpine
    #   https://github.com/pygobject/pycairo/issues/384       (pycairo on Ubuntu)
    #   https://github.com/python-pillow/pillow-depends       (Pillow dependency sources)
    #   https://github.com/pypa/manylinux                     (manylinux wheel auditing)
    _KNOWN_BUILD_DEPS = {
        'scipy':           ['gfortran', 'libopenblas-dev', 'liblapack-dev'],
        'numpy':           ['gfortran', 'libopenblas-dev'],
        'pillow':          ['libjpeg-dev', 'zlib1g-dev', 'libpng-dev'],
        'lxml':            ['libxml2-dev', 'libxslt-dev'],
        'psycopg2':        ['libpq-dev'],
        'psycopg2-binary': [],
        'mysqlclient':     ['default-libmysqlclient-dev'],
        'fiona':           ['libgdal-dev', 'libgeos-dev'],
        'shapely':         ['libgeos-dev'],
        'pygdal':          ['libgdal-dev'],
        'pycurl':          ['libcurl4-openssl-dev'],
        'biopython':       [],
        # --- new entries below ---
        'scikit_learn':    ['gfortran', 'libopenblas-dev', 'liblapack-dev'],
        'sklearn':         ['gfortran', 'libopenblas-dev', 'liblapack-dev'],
        'pil':             ['libjpeg-dev', 'zlib1g-dev', 'libpng-dev'],
        'cryptography':    ['libssl-dev', 'libffi-dev'],
        'pynacl':          ['libsodium-dev'],
        'bcrypt':          ['libffi-dev'],
        'cffi':            ['libffi-dev'],
        'greenlet':        ['libffi-dev'],
        'xmlsec':          ['libxml2-dev', 'libxmlsec1-dev', 'pkg-config'],
        'pymssql':         ['freetds-dev'],
        'h5py':            ['libhdf5-dev', 'pkg-config'],
        'tables':          ['libhdf5-dev', 'pkg-config'],
        'netcdf4':         ['libhdf5-dev', 'libnetcdf-dev'],
        'cartopy':         ['libgeos-dev', 'libproj-dev'],
        'pyproj':          ['libproj-dev'],
        'geopandas':       ['libgdal-dev', 'libgeos-dev', 'libproj-dev'],
        'rasterio':        ['libgdal-dev'],
        'gdal':            ['libgdal-dev'],
        'opencv_python':   ['libgl1', 'libglib2.0-0'],
        'cv2':             ['libgl1', 'libglib2.0-0'],
        'pygame':          ['libsdl2-dev', 'libsdl2-mixer-dev', 'libsdl2-image-dev'],
        'pycairo':         ['libcairo2-dev', 'pkg-config'],
        'cairocffi':       ['libcairo2-dev', 'pkg-config'],
        'pygraphviz':      ['graphviz', 'libgraphviz-dev'],
        'confluent_kafka': ['librdkafka-dev'],
        'python_snappy':   ['libsnappy-dev'],
        'lz4':             ['liblz4-dev'],
        'zstd':            ['libzstd-dev'],
        'pyaudio':         ['portaudio19-dev'],
        'uwsgi':           ['libpcre3-dev'],
        'kerberos':        ['libkrb5-dev'],
        'sasl':            ['libsasl2-dev'],
        'ldap':            ['libldap2-dev', 'libsasl2-dev'],
        'python_ldap':     ['libldap2-dev', 'libsasl2-dev'],
    }

    # Max iterations for recovery-ladder inner loops.
    _RECOVERY_MAX_LOOPS = 3

    def __init__(
        self,
        ollama_url: str = "http://localhost:11434",
        model: str = "gemma2",
        logging: bool = True,
        max_loops: int = 5,
    ):
        self.logging  = logging
        self.max_loops = max_loops

        # ── Step helpers ───────────────────────────────────────────────
        self.import_extractor = ImportExtractor(logging=logging)
        self.version_detector = VersionDetector()
        self.smt_solver       = SMTSolver(logging=logging)

        # LLM: used for Step 4 requires_dist imputation and
        # Step 6/7 system library (apt package) resolution.
        # Gracefully degrades to pure-SMT if Ollama is unavailable.
        self._ollama = None
        try:
            helper = OllamaHelper(base_url=ollama_url, model=model, logging=logging)
            if helper.available:
                self._ollama = helper
                if logging:
                    print(f"[SMT-LLM] LLM available: {model} @ {ollama_url}")
        except Exception:
            pass

        if self._ollama is None and logging:
            print("[SMT-LLM] LLM unavailable – running in pure-SMT mode")

        self.error_handler    = ErrorHandler(ollama_helper=self._ollama, logging=logging)

        self.constraint_graph_builder = ConstraintGraph(
            ollama_helper=self._ollama, logging=logging
        )
        self.package_mapper = PackageMapper(
            ollama_helper=self._ollama, logging=logging
        )

    # ------------------------------------------------------------------
    # Primary entry-point
    # ------------------------------------------------------------------

    def process_file(self, file_path: str) -> dict:
        """
        Run the full 7-step pipeline on *file_path*.

        Returns:
            dict with keys:
              file, python_version, python_modules (list),
              result (str), passed (bool), duration (float),
              log_file (str), error (str | None)
        """
        start = time.time()
        result = {
            'file':           file_path,
            'python_version': None,
            'python_modules': [],
            'result':         'Unknown',
            'passed':         False,
            'duration':       0.0,
            'log_file':       None,
            'error':          None,
        }

        self._start_time = start
        self._banner(f"Processing: {file_path}")
        self.global_banned_versions = {}


        try:
            # ── Step 1: Python version detection ────────────────────────
            self._log("[Step 1] Detecting Python version…")
            python_versions = self.version_detector.detect(file_path)
            self._log(f"  Candidate versions: {python_versions}")

            # ── Stage A.5: Python 2 → 3 Transpilation ───────────────────
            if python_versions == ['2.7']:
                self._log("  [Stage A.5] Python 2-only syntax detected. Attempting 2to3 transpilation…")
                import subprocess
                # Backup original source
                with open(file_path, 'r', encoding='utf-8', errors='replace') as _f:
                    _orig_src = _f.read()
                try:
                    # Try local 2to3 first.
                    try:
                        subprocess.run(["2to3", "-w", "-n", file_path], check=True, capture_output=True)
                    except FileNotFoundError:
                        # Fallback to python:3.9-slim docker image
                        _dn = os.path.dirname(os.path.abspath(file_path))
                        _bn = os.path.basename(file_path)
                        _cmd = [
                            'docker', 'run', '--rm',
                            '-v', f"{_dn}:/app",
                            '-w', '/app',
                            'python:3.9',
                            '2to3', '-w', '-n', _bn
                        ]
                        subprocess.run(_cmd, check=True, capture_output=True)
                    
                    new_versions = self.version_detector.detect(file_path)
                    if any(v.startswith('3.') for v in new_versions):
                        self._log(f"  [Stage A.5] Transpilation successful. New candidate versions: {new_versions}")
                        python_versions = new_versions
                    else:
                        self._log("  [Stage A.5] Transpilation did not yield Python 3 compatibility. Reverting.")
                        with open(file_path, 'w', encoding='utf-8') as _f:
                            _f.write(_orig_src)
                except Exception as _e:
                    self._log(f"  [Stage A.5] 2to3 failed: {_e}. Reverting to original.")
                    with open(file_path, 'w', encoding='utf-8') as _f:
                        _f.write(_orig_src)

            # ── Step 2: Import extraction ───────────────────────────────
            self._log("[Step 2] Extracting imports…")
            imports = self.import_extractor.extract_imports(file_path)
            self._log(f"  Imports found: {imports}")

            # ── Step 3: Import → package mapping ────────────────────────
            self._log("[Step 3] Mapping imports to packages…")
            packages = self.package_mapper.map_packages(imports)
            self._log(f"  Package map: {packages}")

            result['python_modules'] = list(set(packages.values()))

            # Snapshot original imports to filter final module list.
            _original_packages = dict(packages)

            # ── Fast path: platform-specific imports (no pip on Linux) ───
            platform_hits = [
                imp for imp in packages
                if imp.split('.')[0] in self._PLATFORM_SPECIFIC_MODULES
            ]
            if platform_hits:
                self._log(f"  Platform-specific imports detected: {platform_hits} → OtherPass")
                # Exclude platform-specific imports from the module list.
                real_modules = [
                    v for k, v in packages.items()
                    if k.split('.')[0] not in self._PLATFORM_SPECIFIC_MODULES
                    and v is not None
                ]
                result['passed']         = True
                result['result']         = OTHER_PASS
                result['python_version'] = python_versions[0]
                result['python_modules'] = real_modules
                result['duration']       = round(time.time() - start, 2)
                self._write_yaml(file_path, result)
                return result

            # ── Fast path: no third-party packages ──────────────────────
            if not packages:
                self._log("  No third-party packages – snippet may be stdlib-only. Proceeding to Docker execution.")

            # ── Step 4: Build constraint graph ───────────────────────────
            self._log("[Step 4] Building constraint graph…")
            graph = self.constraint_graph_builder.build(packages, python_versions[0])
            self._apply_global_bans(graph)
            self._log(f"  Graph keys: {list(graph.keys())}")

            # Proactively replace abandoned/renamed packages.
            empty_pkgs = [pkg for pkg, pkg_graph in graph.items() if not pkg_graph]
            if empty_pkgs:
                self._log(f"  [Step 4b] Packages with 0 versions: {empty_pkgs} — searching for replacements")
                for dead_pkg in empty_pkgs:
                    imp_name = next(
                        (k for k, v in packages.items() if v == dead_pkg), None
                    )
                    if not imp_name:
                        continue
                    replacement = self.package_mapper.find_replacement_package(
                        imp_name, dead_pkg, python_versions[0],
                    )
                    if replacement and replacement.lower() != dead_pkg.lower():
                        self._log(f"  [Step 4b] '{dead_pkg}' → '{replacement}'")
                        packages[imp_name] = replacement
                        del graph[dead_pkg]
                        try:
                            new_graph = self.constraint_graph_builder.build(
                                {imp_name: replacement}, python_versions[0],
                            )
                            self._apply_global_bans(new_graph)
                            graph.update(new_graph)
                        except Exception as _e:
                            self._log(f"  [Step 4b] Graph rebuild failed for '{replacement}': {_e}")
                    else:
                        self._log(f"  [Step 4b] No replacement found for '{dead_pkg}' — keeping")

            # ── Step 5: SMT solve ─────────────────────────────────────────
            self._log("[Step 5] SMT solving…")
            solution = self.smt_solver.solve(packages, graph, python_versions)
            if not solution:
                self._log("  SMT returned no solution – using greedy fallback")
                solution = self._greedy(graph, python_versions)
            self._log(f"  SMT solution: {solution}")

            python_version = solution.get('python', python_versions[0])
            pkg_versions   = {k: v for k, v in solution.items() if k != 'python'}
            result['python_version'] = python_version

            # Save Python candidates snapshot before loop mutations.
            initial_python_candidates = set(python_versions)

            self._log("[Step 6] Docker build & test loop…")
            passed, res_type, final_modules, final_python, last_loop_error = self._docker_loop(
                file_path, python_version, pkg_versions,
                graph, packages, list(python_versions),  # mutable copy
            )

            # ── Recovery ladder (Phases 2-4) ─────────────────────────────
            if not passed:
                self._log("[Recovery] Phase 1 exhausted — starting recovery ladder")
                passed, res_type, final_modules, final_python = self._recovery_ladder(
                    file_path, packages, graph,
                    initial_python_candidates,  # ALL versions tried in Phase 1 (not mutated list)
                    last_loop_error, final_modules, final_python,
                )

            result['passed']         = passed
            result['result']         = res_type
            # Build the final module list from original imports only.
            # Use the current (possibly remapped) package name when still
            # present in ``packages``.  If the import key was removed due to
            # identity mismatch (wrong PyPI package, e.g. 'protobuf' →
            # 'python-protobuf'), exclude it.  If it was removed for other
            # reasons (build failure, version not found) but the result is
            # OtherPass, include it — the package is a real dependency that
            # just couldn't install in our Docker environment.
            _id_drops = getattr(self, '_identity_mismatch_drops', set())
            _final_pkgs = set()
            for _imp_key, _orig_pkg in _original_packages.items():
                if _imp_key in packages:
                    _cur_pkg = packages[_imp_key]
                    if _cur_pkg:
                        _final_pkgs.add(_cur_pkg)
                elif passed and _orig_pkg and _imp_key.lower() not in _id_drops:
                    # Real package dropped due to installability (e.g. boto on
                    # Py3) — still a genuine dependency, include it.
                    _final_pkgs.add(_orig_pkg)
            result['python_modules'] = list(_final_pkgs)
            result['python_version'] = final_python  # actual Python used in Docker

        except Exception as exc:
            import traceback
            self._log(f"[Pipeline error] {exc}")
            if self.logging:
                traceback.print_exc()
            result['result'] = 'PipelineError'
            result['error']  = str(exc)

        result['duration'] = round(time.time() - start, 2)
        self._write_yaml(file_path, result)
        return result

    # ------------------------------------------------------------------
    # Steps 6 + 7 combined: Docker build loop
    # ------------------------------------------------------------------

    def _docker_loop(
        self,
        file_path:      str,
        python_version: str,
        pkg_versions:   dict,
        graph:          dict,
        packages:       dict,
        python_versions: list,
        max_loops:      int | None = None,
    ):
        """
        Iteratively build + run Docker containers.
        On failure: classify error → add constraint → re-solve → retry.

        max_loops : override for self.max_loops.  Recovery-ladder callers
                    (Phase 2 / Phase 3) pass self._RECOVERY_MAX_LOOPS (3) so
                    each fresh-start Python version gets 3 attempts instead of
                    the full 5-7, cutting the worst-case Phase-3 build count
                    from 5×7=35 down to 5×3=15.

        Returns:
            (passed: bool, result_type: str, final_modules: dict)
        """
        docker = DockerHelper(logging=self.logging)

        # Resolve the effective loop limit: caller can pass a lower cap for
        # recovery phases; primary Phase 1 uses self.max_loops (default 5).
        _loop_limit = max_loops if max_loops is not None else self.max_loops

        llm_eval = {
            'python_version': python_version,
            'python_modules': dict(pkg_versions),
        }
        last_error = 'Unknown'
        # Pre-install known build deps to avoid a wasted first-build failure.
        extra_apt_pkgs   = set()
        for _pkg_name in pkg_versions:
            _kbd_key = _pkg_name.lower().replace('-', '_')
            if _kbd_key in self._KNOWN_BUILD_DEPS:
                extra_apt_pkgs.update(self._KNOWN_BUILD_DEPS[_kbd_key])
        bad_apt_pkgs     = set()   # apt packages that caused BUILD failures (skip re-adding)
        build_deps_tried = set()   # packages already queried for build deps
        binary_tried     = set()   # packages already attempted as {name}-binary swap
        PERSISTENT_FAIL_THRESHOLD = 2
        pkg_fail_counts       = {}  # culprit_lower → consecutive failure count
        vnf_fail_counts       = {}  # culprit_lower → VersionNotFound count (forces Python escalation after 2)
        attr_fail_counts      = {}  # module_lower  → module-level AttributeError count
        import_id_fail_counts = {}  # module_lower  → "installs OK but import fails" count (identity mismatch)
        nzc_fail_counts       = {}  # pkg_lower     → NonZeroCode build failure count (persistent build errors)
        purged_packages       = set()  # packages dropped during this run (for runtime ImportError check)
        identity_mismatch_drops = set()  # import keys dropped due to identity mismatch (wrong PyPI package)
        self._identity_mismatch_drops = identity_mismatch_drops  # expose to run() for module-list filtering
        py_ver_drops          = {}    # {import_lower: (pkg_name, import_original)} — dropped for Python-version
                                      # reasons (NonZeroCode/VNF on old Python); restored on version escalation
        from_api_fail_counts  = {}  # 'from_pkg:module' → count of 'from X import Y' failures
                                    # where X is already installed (API removed, not missing pkg)

        # Snapshot of a successful Python 3 build when the snippet has Python 2-only
        # syntax.  If the subsequent switch to Python 2.7 fails (old pip/wheel
        # incompatibility), we can still return OtherPass — deps ARE installable
        # (proven on Python 3), the snippet just needs Python 2 to run.
        _py3_deps_ok: dict | None = None

        # F1 guard: prevent identically-configured identical builds.
        seen_states: set = set()

        current_py_attempts = 0
        last_python = llm_eval['python_version']
        loop_counter = 0

        while True:
            loop_counter += 1
            if hasattr(self, '_start_time') and (time.time() - self._start_time) > 3600.0:
                self._log("  [Timeout] 60-minute global limit reached. Bailing out.")
                return False, 'Timeout', llm_eval['python_modules'], llm_eval['python_version'], 'Timeout'

            if llm_eval['python_version'] != last_python:
                current_py_attempts = 0
                last_python = llm_eval['python_version']

            current_py_attempts += 1
            if current_py_attempts > _loop_limit:
                current_py = llm_eval['python_version']
                remaining = [v for v in python_versions if v != current_py]
                if remaining:
                    python_versions.clear()
                    python_versions.extend(remaining)
                    new_py = python_versions[0]
                    self._log(f"  [Limit] Too many attempts ({_loop_limit}) on Python {current_py} "
                              f"— escalating to Python {new_py}")
                    self._restore_py_ver_drops(py_ver_drops, packages, purged_packages)
                    try:
                        new_graph = self.constraint_graph_builder.build(packages, new_py)
                        self._apply_global_bans(new_graph)
                        graph.clear()
                        graph.update(new_graph)
                        sol = self.smt_solver.solve(packages, new_graph, python_versions)
                        if not sol:
                            sol = self._greedy(new_graph, python_versions)
                        if sol:
                            llm_eval['python_version'] = sol.pop('python', new_py)
                            llm_eval['python_modules'].update(sol)
                        else:
                            llm_eval['python_version'] = new_py
                    except Exception as _e:
                        self._log(f"  [Limit] Graph rebuild failed: {_e}")
                        llm_eval['python_version'] = new_py
                    
                    last_python = llm_eval['python_version']
                    current_py_attempts = 1
                else:
                    self._log(f"  [Limit] Exhausted all loops and candidate Python versions. Breaking loop.")
                    break

            self._log(f"\n  [Build attempt {current_py_attempts}/{_loop_limit} (total {loop_counter})]"
                      f"  Python={llm_eval['python_version']}"
                      f"  Modules={llm_eval['python_modules']}")

            # ── F1: Identical-state deduplication ───────────────────────
            # Include bad_apt_pkgs to avoid SystemLibError infinite loops.
            _state_key = (
                llm_eval['python_version'],
                tuple(sorted(llm_eval['python_modules'].items())),
                tuple(sorted(extra_apt_pkgs)),
                tuple(sorted(bad_apt_pkgs)),
            )
            if _state_key in seen_states:
                self._log(
                    f"  [Loop guard] Identical (python={llm_eval['python_version']}, "
                    f"packages, apt) state already attempted — breaking to avoid spin"
                )
                break
            seen_states.add(_state_key)

            # ── Build phase ─────────────────────────────────────────────
            sorted_modules = self._sort_by_deps(llm_eval['python_modules'], graph)
            docker.create_dockerfile(
                {'python_version': llm_eval['python_version'],
                 'python_modules': sorted_modules},
                file_path,
                extra_apt_pkgs=extra_apt_pkgs,
            )
            build_ok, build_out = docker.build_dockerfile(file_path)

            if not build_ok:
                self._log("  Build FAILED")
                error_type, constraint = self.error_handler.classify(
                    build_out,
                    python_version=llm_eval['python_version'],
                    packages=llm_eval['python_modules']
                )
                last_error = error_type
                self._log(f"  → {error_type}")

                culprit = self._constraint_culprit(constraint)

                if error_type == 'VersionNotFound' and culprit:
                    vnf_fail_counts[culprit] = vnf_fail_counts.get(culprit, 0) + 1

                    # Track failures at the root package level for transitive deps.
                    import re as _re
                    _docker_pkg_m = _re.search(
                        r'>>>\s+RUN\s+.*?pip install[^\n]*?"([\w\-\.]+)==',
                        build_out, _re.IGNORECASE,
                    )
                    _docker_root_pkg = _docker_pkg_m.group(1).lower() if _docker_pkg_m else None
                    if _docker_root_pkg and _docker_root_pkg != culprit.lower():
                        nzc_fail_counts[_docker_root_pkg] = nzc_fail_counts.get(_docker_root_pkg, 0) + 1
                        if nzc_fail_counts[_docker_root_pkg] >= PERSISTENT_FAIL_THRESHOLD:
                            self._log(
                                f"  [{_docker_root_pkg}] VersionNotFound x{nzc_fail_counts[_docker_root_pkg]}"
                                f" via transitive dep '{culprit}' — root package uninstallable — dropping"
                            )
                            self._drop_by_name(_docker_root_pkg, llm_eval)
                            _deleted_import_keys = self._purge_from_pipeline(_docker_root_pkg, packages, graph)
                            purged_packages.add(_docker_root_pkg)
                            for _dik in _deleted_import_keys:
                                purged_packages.add(_dik.lower())
                                py_ver_drops[_dik.lower()] = (_docker_root_pkg, _dik)
                            nzc_fail_counts.pop(_docker_root_pkg, None)
                            vnf_fail_counts.pop(culprit, None)
                            continue  # restart loop — QSTK purged, build with remaining pkgs

                    if vnf_fail_counts[culprit] >= 2 and constraint and len(python_versions) > 1:
                        constraint = dict(constraint)
                        constraint['available_versions'] = []
                        self._log(f"  [{culprit}] VersionNotFound x{vnf_fail_counts[culprit]}"
                                  f" – forcing Python escalation")
                    elif vnf_fail_counts.get(culprit, 0) >= 2:
                        # No Python version to escalate — try package replacement before more iterations.
                        imp_name = next(
                            (k for k, v in packages.items() if v.lower() == culprit), None
                        )
                        if imp_name:
                            replacement = self.package_mapper.find_replacement_package(
                                imp_name, culprit, llm_eval['python_version'],
                            )
                            if replacement and replacement.lower() != culprit.lower():
                                self._log(
                                    f"  [{culprit}] VersionNotFound x{vnf_fail_counts[culprit]}"
                                    f" – no Python to escalate; replacing with '{replacement}'"
                                )
                                self._purge_from_pipeline(culprit, packages, graph)
                                packages[imp_name] = replacement
                                try:
                                    new_graph = self.constraint_graph_builder.build(
                                        {imp_name: replacement}, llm_eval['python_version'],
                                    )
                                    self._apply_global_bans(new_graph)
                                    graph.update(new_graph)
                                except Exception as _e:
                                    self._log(f"  [VNF Replacement] Graph rebuild failed: {_e}")
                                try:
                                    solution = self.smt_solver.solve(
                                        packages, graph, python_versions,
                                    )
                                    if not solution:
                                        solution = self._greedy(graph, python_versions)
                                    if solution:
                                        llm_eval['python_version'] = solution.pop(
                                            'python', llm_eval['python_version'],
                                        )
                                        llm_eval['python_modules'] = solution
                                except Exception as _e:
                                    self._log(f"  [VNF Replacement] Re-solve failed: {_e}")
                                pkg_fail_counts.clear()
                                vnf_fail_counts.clear()
                                build_deps_tried.clear()
                                continue

                    # Pip reports no versions despite graph entries (e.g. broken sdist).
                    # Drop package so remaining deps can build.
                    _avail = (constraint or {}).get('available_versions', [])
                    _real_avail = [v for v in _avail if v and v.lower() not in ('none', 'n/a', '')]
                    if not _real_avail and vnf_fail_counts.get(culprit, 0) >= PERSISTENT_FAIL_THRESHOLD:
                        self._log(
                            f"  [{culprit}] VersionNotFound with no pip-installable versions "
                            f"(graph has metadata but pip reports 'from versions: none') — "
                            f"dropping package so remaining deps can build successfully"
                        )
                        self._drop_by_name(culprit, llm_eval)
                        _del_keys_vnf0 = self._purge_from_pipeline(culprit, packages, graph)
                        purged_packages.add(culprit)
                        for _dik in _del_keys_vnf0:
                            purged_packages.add(_dik.lower())
                            py_ver_drops[_dik.lower()] = (culprit, _dik)
                        vnf_fail_counts.pop(culprit, None)
                        pkg_fail_counts.pop(culprit, None)
                        continue

                if (culprit and self._is_unresolvable(error_type, constraint)
                        and not self._graph_has_real_versions(graph, culprit)):
                    pkg_fail_counts[culprit] = pkg_fail_counts.get(culprit, 0) + 1
                    # F2: Large packages fail fast (threshold=1) on unresolvable errors.
                    _build_fail_threshold = (
                        1 if culprit in self._LARGE_PACKAGES
                        else PERSISTENT_FAIL_THRESHOLD
                    )
                    if pkg_fail_counts[culprit] >= _build_fail_threshold:
                        # LLM fallback: check if a different PyPI package name provides this import.
                        import_name, new_pkg_name = None, None
                        if self._ollama:
                            self._log(f"  [{culprit}] persistently failed. Asking LLM for namespace collision fallback...")
                            import_name, new_pkg_name = self._ollama.impute_mapping_fallback(culprit, packages, file_path, python_version=llm_eval['python_version'])

                        if import_name and new_pkg_name and import_name in packages:
                            bad_root_pkg = packages[import_name]
                            self._log(f"  [Namespace Collision Resolved] LLM suggests '{import_name}' should map to '{new_pkg_name}' instead of '{bad_root_pkg}'")
                            self._purge_from_pipeline(bad_root_pkg, packages, graph)
                            packages[import_name] = new_pkg_name
                            try:
                                new_graph = self.constraint_graph_builder.build(
                                    {import_name: new_pkg_name}, llm_eval['python_version']
                                )
                                self._apply_global_bans(new_graph)
                                graph.update(new_graph)
                            except Exception as _e:
                                self._log(f"  [Namespace Collision] Graph rebuild failed for '{new_pkg_name}': {_e}")
                            try:
                                solution = self.smt_solver.solve(packages, graph, python_versions)
                                if not solution:
                                    solution = self._greedy(graph, python_versions)
                                if solution:
                                    llm_eval['python_version'] = solution.pop('python', llm_eval['python_version'])
                                    llm_eval['python_modules'] = solution
                            except Exception as _e:
                                self._log(f"  [Namespace Collision] Re-solve failed: {_e}")
                                llm_eval['python_modules'][import_name] = new_pkg_name
                            pkg_fail_counts.clear()
                            vnf_fail_counts.clear()
                            build_deps_tried.clear()
                            continue

                        self._log(f"  '{culprit}' has failed {pkg_fail_counts[culprit]}x "
                                  f"with no installable versions (no LLM fallback found). "
                                  f"Dropping as likely local/fake module.")
                        self._drop_by_name(culprit, llm_eval)
                        # Purge from packages + graph so SMT can't re-add it
                        self._purge_from_pipeline(culprit, packages, graph)
                        continue

                if error_type == 'NonZeroCode':
                    failing_pkg = (constraint or {}).get('package', '')

                    # If apt-get step fails entirely, mark extra pkgs as bad and remove.
                    if not failing_pkg and extra_apt_pkgs:
                        self._log(
                            f"  [NonZeroCode] apt-get step failed with extra pkgs "
                            f"{extra_apt_pkgs} — marking as bad, removing"
                        )
                        bad_apt_pkgs.update(extra_apt_pkgs)
                        extra_apt_pkgs.clear()
                        build_deps_tried.clear()
                        continue

                    if failing_pkg and failing_pkg not in binary_tried:
                        binary_pkg = self.package_mapper.get_binary_variant(failing_pkg)
                        if binary_pkg:
                            binary_tried.add(failing_pkg)
                            self._log(
                                f"  [NonZeroCode] '{failing_pkg}' failed to build – "
                                f"binary variant '{binary_pkg}' found on PyPI, swapping"
                            )
                            import_name = next(
                                (k for k, v in packages.items()
                                 if v.lower() == failing_pkg.lower()),
                                None,
                            )
                            if import_name:
                                self._purge_from_pipeline(failing_pkg, packages, graph)
                                packages[import_name] = binary_pkg
                                try:
                                    new_graph = self.constraint_graph_builder.build(
                                        {import_name: binary_pkg},
                                        llm_eval['python_version'],
                                    )
                                    self._apply_global_bans(new_graph)
                                    graph.update(new_graph)
                                except Exception as _e:
                                    self._log(f"  [BinaryVariant] Graph rebuild failed: {_e}")
                                try:
                                    solution = self.smt_solver.solve(
                                        packages, graph, python_versions
                                    )
                                    if not solution:
                                        solution = self._greedy(graph, python_versions)
                                    if solution:
                                        llm_eval['python_version'] = solution.pop(
                                            'python', llm_eval['python_version']
                                        )
                                        llm_eval['python_modules'] = solution
                                except Exception as _e:
                                    self._log(f"  [BinaryVariant] Re-solve failed: {_e}")
                                pkg_fail_counts.clear()
                                vnf_fail_counts.clear()
                                build_deps_tried.clear()
                                continue

                    # Check curated apt build-dependencies first.
                    if failing_pkg and failing_pkg not in build_deps_tried:
                        _fp_lower_kbd = failing_pkg.lower().replace('-', '_')
                        if _fp_lower_kbd in self._KNOWN_BUILD_DEPS:
                            build_deps_tried.add(failing_pkg)
                            _known_apt = (
                                set(self._KNOWN_BUILD_DEPS[_fp_lower_kbd]) - extra_apt_pkgs
                            )
                            if _known_apt:
                                extra_apt_pkgs.update(_known_apt)
                                self._log(
                                    f"  [NonZeroCode] Known build deps for "
                                    f"'{failing_pkg}': {_known_apt} – retrying"
                                )
                                continue  # retry with updated Dockerfile
                            # Empty known-deps list → no apt fix; fall through to drop.

                    # LLM build-dep resolution (libgdal-dev, etc.), tried once per package.
                    if (failing_pkg
                            and failing_pkg not in build_deps_tried
                            and self._ollama):
                        build_deps_tried.add(failing_pkg)
                        apt_pkgs = self._ollama.impute_build_packages(
                            failing_pkg,
                            build_out,
                            f"python:{llm_eval['python_version']}",
                        )
                        new_pkgs = set(apt_pkgs) - extra_apt_pkgs
                        # Safety: never route Python toolchain packages through apt-get.
                        new_pkgs -= {p for p in new_pkgs
                                     if p.lower() in {t.lower() for t in self._PYTHON_TOOLCHAIN}}
                        if new_pkgs:
                            extra_apt_pkgs.update(new_pkgs)
                            self._log(
                                f"  [NonZeroCode] LLM suggests build deps for "
                                f"'{failing_pkg}': {new_pkgs} – retrying"
                            )
                            continue  # retry with updated Dockerfile

                    # Persistent NonZeroCode drop: Drop uninstallable package.
                    if failing_pkg:
                        _fp_lower = failing_pkg.lower()
                        nzc_fail_counts[_fp_lower] = nzc_fail_counts.get(_fp_lower, 0) + 1
                        # KNOWN_BUILD_DEPS packages with an empty apt-dep list have no apt fix;
                        # drop after 1 failure to save loop budget.
                        _fp_lower_norm = _fp_lower.replace('-', '_')
                        _nzc_threshold = (
                            1 if _fp_lower_norm in self._KNOWN_BUILD_DEPS
                               and not self._KNOWN_BUILD_DEPS[_fp_lower_norm]
                            else PERSISTENT_FAIL_THRESHOLD
                        )
                        if nzc_fail_counts[_fp_lower] >= _nzc_threshold:
                            self._log(
                                f"  [{failing_pkg}] NonZeroCode x{nzc_fail_counts[_fp_lower]}: "
                                f"persistent build failure across versions — "
                                f"package is uninstallable (broken sdist/setuptools) — dropping"
                            )
                            self._drop_by_name(_fp_lower, llm_eval)
                            _deleted_import_keys = self._purge_from_pipeline(_fp_lower, packages, graph)
                            purged_packages.add(_fp_lower)
                            for _dik in _deleted_import_keys:
                                purged_packages.add(_dik.lower())
                                py_ver_drops[_dik.lower()] = (_fp_lower, _dik)
                            nzc_fail_counts.pop(_fp_lower, None)
                            pkg_fail_counts.pop(_fp_lower, None)
                            continue

                if error_type == 'SystemLibError':
                    missing_lib = (constraint or {}).get('missing_lib', '')
                    if missing_lib:
                        # Tier 2 LLM natively identified an apt package needed for compilation.
                        # Exclude packages already known to break the BUILD.
                        suggested = set(missing_lib.split())
                        new_pkgs  = suggested - extra_apt_pkgs - bad_apt_pkgs
                        if new_pkgs:
                            extra_apt_pkgs.update(new_pkgs)
                            self._log(
                                f"  [SystemLibError] Tier-2 LLM suggests build deps: {new_pkgs} – retrying"
                            )
                            continue
                        # All suggested packages are already in extra_apt_pkgs but BUILD failed
                        # — they don't exist in Debian repos.  Revert them and retry once
                        # without those bad apt packages.
                        bad = suggested & extra_apt_pkgs
                        if bad:
                            bad_apt_pkgs.update(bad)
                            extra_apt_pkgs -= bad
                            self._log(
                                f"  [SystemLibError] {bad} caused BUILD failure "
                                f"(not in Debian repos) – reverting apt changes, retrying without them"
                            )
                            continue
                        # Pip deps were OK; environment limit exhausted → OtherPass.
                        if suggested and suggested <= bad_apt_pkgs:
                            self._log(
                                f"  [SystemLibError] All suggested apt pkgs {suggested} "
                                f"exhausted – environment limit → OtherPass"
                            )
                            docker.delete_container()
                            docker.delete_image()
                            return True, OTHER_PASS, llm_eval['python_modules'], llm_eval['python_version'], last_error

                # SyntaxError: Package source incompatible with Python version.
                # Track failures to allow LLM remapping if import maps to wrong PyPI package.
                if error_type == 'SyntaxError' and culprit:
                    nzc_fail_counts[culprit] = nzc_fail_counts.get(culprit, 0) + 1
                    if nzc_fail_counts[culprit] >= PERSISTENT_FAIL_THRESHOLD:
                        # Tier 1: deterministic variant search (e.g. graphite → graphite-web)
                        imp_name = next(
                            (k for k, v in packages.items()
                             if v.lower() == culprit), None
                        )
                        new_pkg_name = None
                        if imp_name:
                            new_pkg_name = self.package_mapper.find_replacement_package(
                                imp_name, culprit, llm_eval['python_version'],
                            )
                        # Tier 2: LLM fallback
                        if not new_pkg_name and self._ollama:
                            self._log(f"  [{culprit}] SyntaxError x{nzc_fail_counts[culprit]}: "
                                      f"persistent build failure — asking LLM for correct package name")
                            _llm_imp, _llm_pkg = self._ollama.impute_mapping_fallback(
                                culprit, packages, file_path,
                                python_version=llm_eval['python_version'],
                            )
                            if _llm_imp and _llm_pkg:
                                imp_name, new_pkg_name = _llm_imp, _llm_pkg
                        if new_pkg_name and new_pkg_name.lower() != culprit.lower():
                            self._log(f"  [SyntaxError Remap] '{culprit}' → '{new_pkg_name}'")
                            self._purge_from_pipeline(culprit, packages, graph)
                            packages[imp_name] = new_pkg_name
                            try:
                                new_graph = self.constraint_graph_builder.build(
                                    {imp_name: new_pkg_name}, llm_eval['python_version'],
                                )
                                self._apply_global_bans(new_graph)
                                graph.update(new_graph)
                                solution = self.smt_solver.solve(packages, graph, python_versions)
                                if not solution:
                                    solution = self._greedy(graph, python_versions)
                                if solution:
                                    llm_eval['python_version'] = solution.pop('python', llm_eval['python_version'])
                                    llm_eval['python_modules'] = solution
                            except Exception as _e:
                                self._log(f"  [SyntaxError Remap] Re-solve failed: {_e}")
                            nzc_fail_counts.clear()
                            pkg_fail_counts.clear()
                            continue
                        else:
                            self._log(f"  [{culprit}] SyntaxError x{nzc_fail_counts[culprit]}: "
                                      f"no replacement found — dropping package")
                            self._drop_by_name(culprit, llm_eval)
                            self._purge_from_pipeline(culprit, packages, graph)
                            purged_packages.add(culprit)
                            nzc_fail_counts.pop(culprit, None)
                            continue

                updated = self._constrain_and_resolve(
                    constraint, graph, packages, python_versions,
                    llm_eval['python_modules'], error_type,
                    current_python=llm_eval['python_version'],
                    file_path=file_path,
                )
                if updated:
                    new_py = updated.pop('python', llm_eval['python_version'])
                    if new_py != llm_eval['python_version']:
                        vnf_fail_counts.clear()
                        nzc_fail_counts.clear()   # reset counts on Python bump
                        build_deps_tried.clear()  
                        # Restore packages dropped for Python-version-specific reasons.
                        if py_ver_drops:
                            self._restore_py_ver_drops(py_ver_drops, packages, purged_packages)
                            try:
                                new_graph = self.constraint_graph_builder.build(packages, new_py)
                                self._apply_global_bans(new_graph)
                                graph.clear()
                                graph.update(new_graph)
                                sol = self.smt_solver.solve(packages, new_graph, python_versions)
                                if not sol:
                                    sol = self._greedy(new_graph, python_versions)
                                if sol:
                                    sol.pop('python', None)
                                    updated.update(sol)
                            except Exception as _e:
                                self._log(f"  [Python Escalation] Restore+rebuild failed: {_e}")
                    llm_eval['python_version'] = new_py
                    llm_eval['python_modules'].update(updated)
                else:
                    if error_type == 'Unknown':
                        # Unrecognized pip error: escalate Python to avoid infinite loop.
                        current_py = llm_eval['python_version']
                        remaining  = [v for v in python_versions if v != current_py]
                        if remaining:
                            python_versions.clear()
                            python_versions.extend(remaining)
                            new_py = python_versions[0]
                            self._log(f"  [Unknown build error] escalating Python "
                                      f"{current_py} → {new_py}")
                            self._restore_py_ver_drops(py_ver_drops, packages, purged_packages)
                            try:
                                new_graph = self.constraint_graph_builder.build(
                                    packages, new_py,
                                )
                                self._apply_global_bans(new_graph)
                                graph.clear()
                                graph.update(new_graph)
                                sol = self.smt_solver.solve(
                                    packages, new_graph, python_versions,
                                )
                                if not sol:
                                    sol = self._greedy(new_graph, python_versions)
                                if sol:
                                    llm_eval['python_version'] = sol.pop('python', new_py)
                                    llm_eval['python_modules'].update(sol)
                            except Exception as _e:
                                self._log(f"  [Unknown] Graph rebuild failed: {_e}")
                        else:
                            # All Python versions exhausted with Unknown error.
                            self._log(
                                f"  [Unknown build error] all Python versions exhausted "
                                f"— breaking loop to avoid identical-config spin"
                            )
                            break
                    else:
                        # Blind fallback: drop the offending package
                        self._drop_pkg(constraint, llm_eval)
                continue

            # ── Run phase ───────────────────────────────────────────────
            self._log("  Build OK – running container…")
            run_out, exit_code = docker.run_container_test()
            self._log(f"  Run output (first 400 chars): {run_out[:400]}")

            # Exit code 0: script ran fully. Bypass regex & Tier-2 LLM.
            if exit_code == 0:
                docker.delete_container()
                docker.delete_image()
                result_type = PASS if not run_out.strip() else OTHER_PASS
                return True, result_type, llm_eval['python_modules'], llm_eval['python_version'], last_error

            error_type, constraint = self.error_handler.classify(
                run_out,
                python_version=llm_eval['python_version'],
                packages=llm_eval['python_modules']
            )

            # Dependency errors warranting a re-solve loop.
            # ExecutionError implies application logic failure, treated as OtherPass.
            DEPENDENCY_ERRORS = {
                'VersionNotFound', 'DependencyConflict',
                'ModuleNotFound', 'ImportError', 'SyntaxError',
            }

            # Django app context required — not a dependency failure.
            if 'DJANGO_SETTINGS_MODULE' in run_out:
                docker.delete_container()
                docker.delete_image()
                return True, OTHER_PASS, llm_eval['python_modules'], llm_eval['python_version'], last_error

            # Relative import structural issue (not a dependency gap).
            is_relative_import_error = (
                (error_type == 'ImportError' and 'attempted relative import' in run_out)
                or (error_type == 'ModuleNotFound'
                    and (constraint or {}).get('module', '') == '__main__')
                or ("'__main__' is not a package" in run_out)
            )
            if is_relative_import_error:
                docker.delete_container()
                docker.delete_image()
                return True, OTHER_PASS, llm_eval['python_modules'], llm_eval['python_version'], last_error

            # Python 2-only syntax patterns at RUNTIME limit environments.
            _PY2_SYNTAX_MARKERS = (
                'multiple exception types must be parenthesized',  # except X, e:
                'Missing parentheses in call to',                  # Python 2 print statement (Python < 3.12)
            )
            # Python 3.12+ `print "foo"` syntax errors.
            import re as _re_py2
            _is_py2_print_stmt = (
                error_type == 'SyntaxError'
                and 'SyntaxError: invalid syntax' in run_out
                and 'Missing parentheses' not in run_out
                and bool(_re_py2.search(r'^\s+print\s+[\'"\w]', run_out, _re_py2.MULTILINE))
            )
            # Scan source directly for Python 2 constructs when run_out check fails.
            _is_py2_source = False
            if (error_type == 'SyntaxError'
                    and 'SyntaxError: invalid syntax' in run_out
                    and not _is_py2_print_stmt
                    and not any(m in run_out for m in _PY2_SYNTAX_MARKERS)
                    and file_path):
                try:
                    with open(file_path) as _f2:
                        _src2 = _f2.read()
                    _is_py2_source = bool(
                        # print statement (single-line or start of multi-line)
                        _re_py2.search(r'^[ \t]*print\s+[\'"\w(]', _src2, _re_py2.MULTILINE)
                        # print-to-file redirect (Python 2 only)
                        or _re_py2.search(r'^[ \t]*print\s*>>', _src2, _re_py2.MULTILINE)
                        # raw_input (removed in Python 3)
                        or 'raw_input(' in _src2
                        # exec statement (Python 2 only; Python 3 requires parens)
                        or _re_py2.search(r'^[ \t]*exec\s+[\'"\w]', _src2, _re_py2.MULTILINE)
                    )
                except Exception:
                    pass
            if error_type == 'SyntaxError' and (
                any(m in run_out for m in _PY2_SYNTAX_MARKERS) or _is_py2_print_stmt
                or _is_py2_source
            ):
                if llm_eval['python_version'] == '2.7':
                    # Already on Python 2.7: Needs real environment → OtherPass.
                    _live_mods = {v for v in packages.values() if v}
                    if _live_mods:
                        self._log(
                            "  [SyntaxError] Python 2-only syntax on Python 2.7 "
                            "— packages installed correctly → OtherPass"
                        )
                        docker.delete_container()
                        docker.delete_image()
                        return True, OTHER_PASS, llm_eval['python_modules'], llm_eval['python_version'], last_error
                else:
                    # Incompatible with Python 3: switch to 2.7 and retry.
                    _py3_deps_ok = {
                        'modules': dict(llm_eval['python_modules']),
                    }
                    self._log(
                        f"  [SyntaxError] Python 2-only syntax on Python "
                        f"{llm_eval['python_version']} — forcing switch to Python 2.7"
                    )
                    docker.delete_container()
                    docker.delete_image()
                    if '2.7' not in python_versions:
                        python_versions.insert(0, '2.7')
                    else:
                        # Move 2.7 to front so it's tried next
                        python_versions.remove('2.7')
                        python_versions.insert(0, '2.7')
                    llm_eval['python_version'] = '2.7'
                    try:
                        new_graph = self.constraint_graph_builder.build(packages, '2.7')
                        self._apply_global_bans(new_graph)
                        graph.clear()
                        graph.update(new_graph)
                    except Exception as _e:
                        self._log(f"  Graph rebuild for 2.7 failed: {_e}")
                    continue

            # Platform-specific module: not pip-installable on Linux.
            # Covers both ModuleNotFoundError (Python 3) and ImportError (Python 2).
            if error_type in ('ModuleNotFound', 'ImportError'):
                raw_mod = (constraint or {}).get('module') or ''
                mod_name = raw_mod.split('.')[0] if raw_mod else ''

                # Runtime ImportError for an intentionally dropped package → OtherPass.
                if mod_name.lower() in purged_packages:
                    if llm_eval['python_modules']:
                        self._log(
                            f"  [{error_type}] '{mod_name}' was intentionally dropped as "
                            f"uninstallable — runtime error is expected → OtherPass"
                        )
                        docker.delete_container()
                        docker.delete_image()
                        return True, OTHER_PASS, llm_eval['python_modules'], llm_eval['python_version'], last_error
                    # All packages dropped (zombie-dep cascade) — no valid install found.
                    self._log(
                        f"  [{error_type}] '{mod_name}' was dropped but no packages "
                        f"remain installed — zombie-dep cascade, not a valid OtherPass → False"
                    )
                    break

                if mod_name in self._PLATFORM_SPECIFIC_MODULES:
                    self._log(
                        f"  [{error_type}] '{mod_name}' is platform-specific "
                        f"(not pip-installable on Linux) → OtherPass"
                    )
                    docker.delete_container()
                    docker.delete_image()
                    return True, OTHER_PASS, llm_eval['python_modules'], llm_eval['python_version'], last_error

                # Python 2-only stdlib module missing in Python 3 → OtherPass.
                _is_py2_stdlib = not self.import_extractor._filter_stdlib({mod_name})
                _is_py3_stdlib = (
                    mod_name in (self.import_extractor._py3_stdlib or set())
                    or self.import_extractor._is_stdlib_runtime(mod_name)
                )
                if (_is_py2_stdlib and not _is_py3_stdlib
                        and llm_eval['python_modules']):
                    self._log(
                        f"  [{error_type}] '{mod_name}' is Python 2-only stdlib — "
                        f"runtime failure expected in Python 3 / EOL python:2.7 "
                        f"environment → OtherPass (reporting Python 2.7)"
                    )
                    docker.delete_container()
                    docker.delete_image()
                    # Report Python 2.7 for Python 2-specific stdlib code.
                    return True, OTHER_PASS, llm_eval['python_modules'], '2.7', last_error

            # Runtime environment failures (no DB, network, hardware) → OtherPass.
            _RUNTIME_ENV_MARKERS = (
                'could not connect to server',     # psycopg2: no postgres
                'Connection refused',              # generic TCP connection refused
                'FATAL:  role',                    # psycopg2: bad DB user
                'FATAL:  database',                # psycopg2: bad DB name
                'OperationalError',                # DB operational errors (no service)
                'redis.exceptions.ConnectionError',
                'pymongo.errors.ConnectionFailure',
                'mysql.connector.errors.DatabaseError',
                # Camera / display hardware not available in Docker
                "can't open camera by index",      # cv2: no camera device
                'Camera index out of range',        # cv2/obsensor: no camera
                'VIDEOIO',                          # OpenCV V4L2 camera errors
                'window.cpp',                       # cv2.imshow: no display
                'The function is not implemented',  # cv2.imshow: no GUI support
                'Cannot open display',              # X11 display not available
                'cannot connect to X server',       # no X11 in Docker
                'Gtk-WARNING',                      # GTK display errors
                # Tkinter / Tcl display errors (no $DISPLAY in headless Docker)
                'no display name and no $DISPLAY environment variable',
                "couldn't connect to display",      # Tkinter alt display error
                # PySpark/Java not available in headless Docker containers.
                'Java gateway process exited before sending its port number!',  # pyspark: JVM not found
                'JAVA_HOME is not set',             # Java home not configured
                'Cannot run program "java"',        # Java not in PATH
                'libjvm.so',                        # JVM shared library missing (SystemLibError case)
                # Raspberry Pi GPIO hardware not available on x86 Docker.
                'libWiringPi',                      # WiringPi ARM GPIO library
                'libbcm2835',                       # BCM2835 Raspberry Pi SoC library
                '/dev/gpiomem',                     # RPi GPIO device not present on x86
                '/dev/mem',                         # raw memory device (RPi GPIO)
                'can only be run on a Raspberry Pi',  # RPi guard message ('This module/library can only...')
                # CUDA / GPU not available in standard Docker images
                'CUDA error:',                          # torch/cupy: CUDA runtime error
                'no kernel image is available',         # CUDA: no GPU binary for this arch
                'libcuda.so',                           # CUDA shared library missing
                'libcudart.so',                         # CUDA runtime library missing
                'CUDA_ERROR_NO_DEVICE',                 # no GPU device found
                'AssertionError: Torch not compiled with CUDA enabled',
                'RuntimeError: CUDA is not available', # torch.cuda.is_available() == False
                'Failed to initialize NVML',            # pynvml / GPU monitoring libs
                # Serial / Bluetooth hardware not present in Docker
                '/dev/ttyUSB',                          # USB-serial adapter not present
                '/dev/ttyS',                            # hardware serial port not present
                '/dev/rfcomm',                          # Bluetooth serial not present
                'serial.serialutil.SerialException',    # pyserial: port not found
                'could not open port',                  # pyserial: device not available
                'bluetooth.btcommon.BluetoothError',    # pybluez: BT hardware missing
                'No such file or directory: \'/dev/',   # generic /dev/ device missing
                # Audio hardware not available in headless Docker
                'ALSA lib',                             # ALSA audio system errors
                'No such file or directory: \'/dev/snd',  # audio device missing
                'OSError: [Errno 5] Input/output error',   # audio I/O error
                'sounddevice.PortAudioError',           # PortAudio: no audio device
                'soundfile.LibsndfileError',            # libsndfile: no audio hardware
            )
            if any(m in run_out for m in _RUNTIME_ENV_MARKERS):
                self._log("  [OtherPass] Runtime environment failure detected → OtherPass")
                docker.delete_container()
                docker.delete_image()
                return True, OTHER_PASS, llm_eval['python_modules'], llm_eval['python_version'], last_error

            # NotImplementedError = environmental limitation in Docker → OtherPass.
            if (error_type == 'ExecutionError'
                    and (constraint or {}).get('exception') == 'NotImplementedError'
                    and llm_eval['python_modules']):
                self._log("  [ExecutionError] NotImplementedError → OtherPass")
                docker.delete_container()
                docker.delete_image()
                return True, OTHER_PASS, llm_eval['python_modules'], llm_eval['python_version'], last_error

            # NumPy ABI warning + hardware package = won't work in Docker → OtherPass.
            _NUMPY_ABI_MARKER = 'A module that was compiled using NumPy 1.x cannot be run'
            _HW_ONLY_PACKAGES  = {
                'rpio', 'rpi.gpio', 'rpigpio', 'pigpio',  # Raspberry Pi GPIO
                'gpiozero', 'wiringpi',                    # RPi wrapper libs
            }
            if _NUMPY_ABI_MARKER in run_out:
                _installed_pkgs = {v.lower() for v in llm_eval['python_modules'].values()
                                   if isinstance(v, str)}
                _installed_pkgs |= {k.lower() for k in llm_eval['python_modules']}
                if _installed_pkgs & _HW_ONLY_PACKAGES:
                    self._log("  [OtherPass] NumPy ABI issue + hardware-only package → OtherPass")
                    docker.delete_container()
                    docker.delete_image()
                    return True, OTHER_PASS, llm_eval['python_modules'], llm_eval['python_version'], last_error

            # API removed from package (e.g. Python 2-only API) → OtherPass.
            if error_type == 'ImportError':
                _raw_mod = (constraint or {}).get('module') or ''
                _from_p  = (constraint or {}).get('from_package') or ''
                if _raw_mod and _from_p:
                    _fa_key = f'{_from_p}:{_raw_mod}'
                    from_api_fail_counts[_fa_key] = from_api_fail_counts.get(_fa_key, 0) + 1

                    # Check if the from-package still has candidate versions in the graph.
                    _fp_graph_key = next(
                        (k for k in graph if k.lower() == _from_p.lower()), None
                    )
                    _fp_has_versions = bool(_fp_graph_key and graph.get(_fp_graph_key))

                    # Determine if snippet is Python 2-only.
                    _is_py2_snippet = (
                        llm_eval['python_version'] == '2.7'
                        or len(python_versions) <= 1
                    )

                    if (from_api_fail_counts[_fa_key] >= PERSISTENT_FAIL_THRESHOLD
                            and not _fp_has_versions):
                        # No remaining versions for from-package → OtherPass.
                        _report_py = '2.7' if _is_py2_snippet else llm_eval['python_version']
                        self._log(f"  [ImportError] 'from {_from_p} import {_raw_mod}' removed from package API → OtherPass")
                        docker.delete_container()
                        docker.delete_image()
                        return True, OTHER_PASS, llm_eval['python_modules'], _report_py, last_error

            if error_type == 'SystemLibError':

                last_error = error_type
                missing_lib = (constraint or {}).get('missing_lib', '')
                if missing_lib:
                    # Heuristic: verify if missing system library is a pip package.
                    _looks_like_syslib = (
                        missing_lib.startswith('lib')
                        or '-dev' in missing_lib
                        or '.so' in missing_lib
                        or missing_lib.lower() in self._KNOWN_SYSTEM_TOOLS
                    )
                    # Python toolchain packages never go through apt.
                    if missing_lib.lower() in {t.lower() for t in self._PYTHON_TOOLCHAIN}:
                        bad_apt_pkgs.add(missing_lib)
                        extra_apt_pkgs.discard(missing_lib)
                        self._log(
                            f"  [SystemLibError] '{missing_lib}' is a Python toolchain "
                            f"package — discarding from apt and retrying"
                        )
                        continue
                    if not _looks_like_syslib and missing_lib not in extra_apt_pkgs and missing_lib not in bad_apt_pkgs:
                        _py_graph = self.constraint_graph_builder.build(
                            {missing_lib: missing_lib},
                            llm_eval['python_version'],
                        )
                        self._apply_global_bans(_py_graph)
                        if _py_graph and any(_py_graph.values()):
                            packages[missing_lib] = missing_lib
                            # Sync llm_eval to update F1 state-key and avoid spin.
                            llm_eval['python_modules'][missing_lib] = missing_lib
                            graph.update(_py_graph)
                            self._log(
                                f"  [SystemLibError] '{missing_lib}' resolved as pip package "
                                f"(not a system library) – adding to pip deps"
                            )
                            continue

                    if self._ollama:
                        apt_pkgs = self._ollama.impute_apt_packages(
                            missing_lib,
                            list(llm_eval['python_modules'].keys()),
                            f"python:{llm_eval['python_version']}",
                        )
                        # Exclude packages already tried AND packages known to break BUILD.
                        new_apt = set(apt_pkgs) - extra_apt_pkgs - bad_apt_pkgs
                        # Verify apt suggestions aren't just pip packages.
                        def _looks_debian(p: str) -> bool:
                            pl = p.lower()
                            return (pl.startswith('lib') or '-dev' in pl
                                    or pl.startswith('python-') or pl.startswith('python3-')
                                    or '.so' in pl
                                    or pl in self._KNOWN_SYSTEM_TOOLS)
                        _real_apt = set()
                        for _ap in new_apt:
                            if _looks_debian(_ap):
                                _real_apt.add(_ap)   # looks like a Debian pkg → keep
                            else:
                                # Ambiguous name: check if it's a pip package first.
                                try:
                                    _ap_graph = self.constraint_graph_builder.build(
                                        {_ap: _ap}, llm_eval['python_version']
                                    )
                                    self._apply_global_bans(_ap_graph)
                                    if _ap_graph and any(_ap_graph.values()):
                                        # Has PyPI entries with actual versions → pip package, not apt.
                                        self._log(
                                            f"  [SystemLibError] LLM suggested '{_ap}' as "
                                            f"apt but it is a pip package — skipping"
                                        )
                                    else:
                                        _real_apt.add(_ap)
                                except Exception:
                                    _real_apt.add(_ap)  # on error, trust the suggestion
                        new_apt = _real_apt
                        if new_apt:
                            extra_apt_pkgs.update(new_apt)
                            self._log(f"  [SystemLibError] LLM resolved '{missing_lib}' → apt: {new_apt}")
                            continue
                self._log(f"  [SystemLibError] Cannot auto-resolve '{missing_lib}' – OtherPass")
                docker.delete_container()
                docker.delete_image()
                return True, OTHER_PASS, llm_eval['python_modules'], llm_eval['python_version'], last_error

            # Route module-level AttributeError into constraint loop.
            if error_type == 'AttributeError':
                if (constraint or {}).get('is_module_level'):
                    DEPENDENCY_ERRORS.add('AttributeError')

            if error_type not in DEPENDENCY_ERRORS:
                docker.delete_container()
                docker.delete_image()
                result_type = PASS if not run_out.strip() else OTHER_PASS
                return True, result_type, llm_eval['python_modules'], llm_eval['python_version'], last_error

            last_error = error_type
            self._log(f"  Run error: {error_type}")

            if error_type == 'AttributeError' and (constraint or {}).get('is_module_level'):
                attr_module = (constraint.get('module') or '').lower()
                if attr_module:
                    attr_fail_counts[attr_module] = attr_fail_counts.get(attr_module, 0) + 1
                    if attr_fail_counts[attr_module] >= PERSISTENT_FAIL_THRESHOLD:
                        is_top_level = any(v.lower() == attr_module for v in packages.values()) or any(k.lower() == attr_module for k in packages.keys())
                        if not is_top_level:
                            self._log(f"  [AttributeError] '{attr_module}' dropped: false-positive same-name match.")
                            self._drop_by_name(attr_module, llm_eval)
                            self._purge_from_pipeline(attr_module, packages, graph)
                            continue
                        else:
                            self._log(
                                f"  [AttributeError] '{attr_module}' failed {attr_fail_counts[attr_module]}x, "
                                f"but it is a top-level package. Refusing to drop it."
                            )
                            attr_fail_counts.pop(attr_module, None)
                            # Guard: break early if no Python versions remain.
                            _remaining_py_ae = [v for v in python_versions
                                                if v != llm_eval['python_version']]
                            if not _remaining_py_ae:
                                self._log(
                                    f"  [AttributeError] No remaining Python versions to try "
                                    f"for '{attr_module}' — breaking loop early"
                                )
                                break

            # Identity mismatch: pip installs but import fails → check variant or LLM.
            if error_type == 'ImportError' and constraint:
                imp_module = (constraint.get('module') or '').lower()
                if imp_module:
                    exact_top_level = (
                        (f'No module named {imp_module}' in run_out
                         and f'No module named {imp_module}.' not in run_out)
                        or (f"No module named '{imp_module}'" in run_out
                            and f"No module named '{imp_module}." not in run_out)
                    )
                    installed_as = next(
                        (v for k, v in packages.items() if k.lower() == imp_module),
                        None,
                    )
                    if exact_top_level and installed_as and installed_as.lower() == imp_module:
                        import_id_fail_counts[imp_module] = (
                            import_id_fail_counts.get(imp_module, 0) + 1
                        )
                        if import_id_fail_counts[imp_module] >= 2:
                            self._log(f"  [{installed_as}] identity mismatch (wrong PyPI pkg) — Asking LLM.")
                            import_name, new_pkg_name = None, None
                            # Tier 1: deterministic variant patterns (no LLM).
                            det_repl = self.package_mapper.find_replacement_package(
                                imp_module, installed_as, llm_eval['python_version'],
                            )
                            if det_repl and det_repl.lower() != installed_as.lower():
                                import_name = imp_module
                                new_pkg_name = det_repl
                                self._log(
                                    f"  [Identity Mismatch] Variant search: "
                                    f"'{imp_module}' → '{det_repl}'"
                                )
                            # Tier 2: LLM fallback when variant patterns miss.
                            if not new_pkg_name and self._ollama:
                                import_name, new_pkg_name = (
                                    self._ollama.impute_mapping_fallback(
                                        imp_module, packages, file_path,
                                        python_version=llm_eval['python_version'],
                                    )
                                )
                            if (import_name and new_pkg_name
                                    and new_pkg_name.lower() != installed_as.lower()):
                                # Validate new package has installable versions.
                                try:
                                    probe_graph = self.constraint_graph_builder.build(
                                        {import_name: new_pkg_name},
                                        llm_eval['python_version'],
                                    )
                                except Exception as _e:
                                    self._log(f"  [Identity Mismatch] Graph probe failed: {_e}")
                                    probe_graph = {}
                                has_versions = (
                                    probe_graph
                                    and self._graph_has_real_versions(probe_graph, new_pkg_name)
                                )
                                if not has_versions:
                                    self._log(
                                        f"  [Identity Mismatch] '{new_pkg_name}' also has "
                                        f"0 installable versions for Python "
                                        f"{llm_eval['python_version']} – skipping remap"
                                    )
                                    # Fall through to drop below
                                else:
                                    self._log(
                                        f"  [Identity Mismatch Resolved] "
                                        f"'{import_name}' → '{new_pkg_name}' "
                                        f"(was '{installed_as}')"
                                    )
                                    self._purge_from_pipeline(installed_as, packages, graph)
                                    packages[import_name] = new_pkg_name
                                    graph.update(probe_graph)
                                    try:
                                        solution = self.smt_solver.solve(
                                            packages, graph, python_versions,
                                        )
                                        if not solution:
                                            solution = self._greedy(graph, python_versions)
                                        if solution:
                                            llm_eval['python_version'] = solution.pop(
                                                'python', llm_eval['python_version'],
                                            )
                                            llm_eval['python_modules'] = solution
                                        else:
                                            # Pick first available version when solver fails.
                                            first_ver = next(
                                                (v for vers in probe_graph.values()
                                                 for v in (vers or {}).values()
                                                 if v),
                                                None,
                                            )
                                            if first_ver and isinstance(first_ver, list):
                                                first_ver = first_ver[0]
                                            llm_eval['python_modules'][import_name] = (
                                                str(first_ver) if first_ver else ''
                                            )
                                    except Exception as _e:
                                        self._log(f"  [Identity Mismatch] Re-solve failed: {_e}")
                                    import_id_fail_counts.pop(imp_module, None)
                                    continue
                            # No better mapping found (or new pkg also has 0 versions) → drop
                            self._log(
                                f"  [{installed_as}] identity mismatch confirmed but "
                                f"no valid remapping found. Dropping package."
                            )
                            self._drop_by_name(imp_module, llm_eval)
                            self._purge_from_pipeline(installed_as, packages, graph)
                            purged_packages.add(installed_as.lower())
                            purged_packages.add(imp_module.lower())
                            identity_mismatch_drops.add(imp_module.lower())
                            continue

            # Persistent-failure heuristic (run phase).
            culprit = self._constraint_culprit(constraint)
            if (culprit and self._is_unresolvable(error_type, constraint)
                    and not self._graph_has_real_versions(graph, culprit)):
                pkg_fail_counts[culprit] = pkg_fail_counts.get(culprit, 0) + 1
                # Fail fast for large packages.
                _run_fail_threshold = (
                    1 if culprit in self._LARGE_PACKAGES
                    else PERSISTENT_FAIL_THRESHOLD
                )
                if pkg_fail_counts[culprit] >= _run_fail_threshold:
                    # LLM fallback: check if a different PyPI package name provides this import.
                    new_pkg_name = None
                    if self._ollama:
                        self._log(f"  [{culprit}] persistently failed. Asking LLM for namespace collision fallback...")
                        new_pkg_name = self._ollama.impute_mapping_fallback(culprit, file_path, python_version=llm_eval['python_version'])

                    if new_pkg_name and new_pkg_name.lower() != culprit.lower():
                        self._log(f"  [Namespace Collision Resolved] LLM suggests '{culprit}' should actually be '{new_pkg_name}'")
                        import_name = next((k for k, v in packages.items() if v.lower() == culprit.lower()), culprit)
                        self._purge_from_pipeline(culprit, packages, graph)
                        packages[import_name] = new_pkg_name
                        try:
                            new_graph = self.constraint_graph_builder.build(
                                {import_name: new_pkg_name}, llm_eval['python_version']
                            )
                            graph.update(new_graph)
                        except Exception as _e:
                            self._log(f"  [Namespace Collision] Graph rebuild failed for '{new_pkg_name}': {_e}")
                        llm_eval['python_modules'][import_name] = new_pkg_name
                        pkg_fail_counts.pop(culprit, None)
                        continue

                    # Guard against dropping well-known top-level packages (avoids infinite loops).
                    is_top_level = any(v.lower() == culprit.lower() for v in packages.values()) or any(k.lower() == culprit.lower() for k in packages.keys())
                    self._log(f"  [DEBUG] culprit='{culprit}', packages.values()={list(packages.values())}, is_top_level={is_top_level}")
                    if not is_top_level:
                        self._log(f"  '{culprit}' has failed {pkg_fail_counts[culprit]}x "
                                  f"with no installable versions (no LLM fallback found). "
                                  f"Dropping as likely local/fake module.")
                        self._drop_by_name(culprit, llm_eval)
                        # Purge from packages + graph so SMT can't re-add it
                        self._purge_from_pipeline(culprit, packages, graph)
                        continue
                    else:
                        # F4: Exhausted Python versions; break early.
                        _remaining_py = [
                            v for v in python_versions
                            if v != llm_eval['python_version']
                        ]
                        if not _remaining_py:
                            self._log(
                                f"  [{culprit}] persistent failures, top-level package, "
                                f"no more Python versions to try — breaking loop early"
                            )
                            break
                        self._log(f"  [{culprit}] persistent failures, but it is a top-level package. "
                                  f"Refusing to drop it to avoid ModuleNotFound loops.")
                        pkg_fail_counts.pop(culprit, None)  # Reset so it can keep trying versions

            updated = self._constrain_and_resolve(
                constraint, graph, packages, python_versions,
                llm_eval['python_modules'], error_type,
                current_python=llm_eval['python_version'],
                file_path=file_path,
            )
            if updated:
                llm_eval['python_version'] = updated.pop('python',
                                                          llm_eval['python_version'])
                llm_eval['python_modules'].update(updated)
            else:
                self._drop_pkg(constraint, llm_eval)

        # Exhausted loops
        docker.delete_container()
        docker.delete_image()

        # If Py3 deps installed but script needs Py2 syntax → OtherPass
        # Guard: At least one package must remain to prove installability.
        _live_pkgs = {v for v in packages.values() if v}
        if _py3_deps_ok and _live_pkgs:
            self._log(
                "  [OtherPass] Deps installed on Python 3 but snippet requires "
                "Python 2 syntax — deps are satisfiable → OtherPass"
            )
            return True, OTHER_PASS, _py3_deps_ok['modules'], '2.7', last_error

        return False, last_error, llm_eval['python_modules'], llm_eval['python_version'], last_error

    # ------------------------------------------------------------------
    # Recovery ladder  (Phases 2-4, fires after Phase 1 loop exhausts)
    # ------------------------------------------------------------------

    def _recovery_ladder(
        self,
        file_path:     str,
        packages:      dict,
        graph:         dict,
        tried_pythons: set,
        last_error:    str,
        final_modules: dict,
        final_python:  str,
    ) -> tuple:
        """
        Post-exhaustion recovery:
          Phase 2: LLM package alias re-resolution
          Phase 3: Deterministic Python version sweep
          Phase 4: Unknown last error → OtherPass
        """
        # Snapshot packages for clean Phase 3 start.
        packages_snapshot = dict(packages)

        # ── Phase 2: Package re-resolution (LLM, targeted) ──────────────
        if (last_error in ('VersionNotFound', 'ImportError', 'ModuleNotFound',
                          'SyntaxError', 'NonZeroCode')
                and self._ollama):
            self._log("  [Recovery Phase 2] Re-resolving package aliases via LLM")
            remapped = False
            for imp_name, pkg_name in list(packages.items()):
                new_imp, new_pkg = self._ollama.impute_mapping_fallback(
                    pkg_name, packages, file_path,
                    python_version=final_python,
                )
                if (new_imp and new_pkg
                        and new_pkg.lower() != pkg_name.lower()):
                    self._log(f"  [Phase 2] Remapping '{imp_name}' "
                              f"'{pkg_name}' → '{new_pkg}'")
                    self._purge_from_pipeline(pkg_name, packages, graph)
                    packages[new_imp] = new_pkg
                    # Sync snapshot for Phase 3.
                    try:
                        ng = self.constraint_graph_builder.build(
                            {new_imp: new_pkg}, final_python,
                        )
                        self._apply_global_bans(ng)
                        graph.update(ng)
                        remapped = True
                    except Exception as _e:
                        self._log(f"  [Phase 2] Graph rebuild failed: {_e}")

            if remapped:
                py_list  = [final_python] + [v for v in _FULL_PYTHON_SWEEP
                                              if v != final_python]
                solution = self.smt_solver.solve(packages, graph, py_list)
                if not solution:
                    solution = self._greedy(graph, py_list)
                if solution:
                    py  = solution.pop('python', final_python)
                    passed, res, mods, fp, _ = self._docker_loop(
                        file_path, py, solution, graph, packages, [py],
                        max_loops=self._RECOVERY_MAX_LOOPS,
                    )
                    if passed:
                        return passed, res, mods, fp
                    if res == 'Timeout':
                        return False, res, mods, fp

        # ── Phase 3: Python version sweep (smart heuristic) ─────────────
        # Restore packages for Phase 3 sweep.
        packages.update(packages_snapshot)

        # Remember if Phase 1 ended with an unclassified error.
        _phase1_unknown = (last_error == 'Unknown')

        sweep = self._sweep_order(last_error, tried_pythons)
        for py in sweep:
            if py in tried_pythons:
                continue
            tried_pythons.add(py)
            self._log(f"  [Recovery Phase 3] Trying Python {py}")
            try:
                new_graph = self.constraint_graph_builder.build(packages, py)
                self._apply_global_bans(new_graph)
            except Exception as _e:
                self._log(f"  [Phase 3] Graph build failed for Python {py}: {_e}")
                continue
            if not new_graph and packages:
                continue   # no versions at all for this Python — skip
            solution = self.smt_solver.solve(packages, new_graph, [py])
            if not solution:
                solution = self._greedy(new_graph, [py])
            if not solution:
                continue
            py_sol = solution.pop('python', py)
            passed, res, mods, fp, _ = self._docker_loop(
                file_path, py_sol, solution, new_graph, packages, [py_sol],
                max_loops=self._RECOVERY_MAX_LOOPS,
            )
            if passed:
                return passed, res, mods, fp
            if res == 'Timeout':
                return False, res, mods, fp
            # Update last_error on definitive failure to prevent OtherPass.
            if res and res != 'Unknown':
                last_error = res

        # Return OtherPass if unclassified error persists or from Phase 1.
        if last_error == 'Unknown' or _phase1_unknown:
            self._log("  [Recovery Phase 4] Unclassified/OS-level error → OtherPass")
            return True, OTHER_PASS, final_modules, final_python

        return False, last_error, final_modules, final_python

    def _sweep_order(self, last_error: str, tried_pythons: set) -> list:
        """Smart Python version ordering for Phase 3 recovery."""
        tried_2 = any(v.startswith('2.') for v in tried_pythons)
        tried_3 = any(v.startswith('3.') for v in tried_pythons)

        if tried_2 and not tried_3:
            # Only Python 2 was tried — jump to modern Python 3 immediately
            return ['3.8', '3.9', '3.10', '3.11', '3.6']

        if last_error == 'SyntaxError':
            # Syntax is version-sensitive in both directions
            if not tried_2:
                return ['2.7', '3.9', '3.10', '3.11', '3.8', '3.6']
            return ['3.9', '3.10', '3.11', '3.8', '3.6']

        # For VersionNotFound / NonZeroCode → newer Python has better wheels
        if last_error in ('VersionNotFound', 'NonZeroCode'):
            return ['3.10', '3.11', '3.9', '3.8', '3.6', '2.7']

        # Default: newest-first
        return list(_FULL_PYTHON_SWEEP)

    # ------------------------------------------------------------------
    # Step 7: constraint application + re-solve
    # ------------------------------------------------------------------

    def _constrain_and_resolve(
        self,
        constraint:      dict | None,
        graph:           dict,
        packages:        dict,
        python_versions: list,
        current_modules: dict,
        error_type:      str,
        current_python:  str = '',
        file_path:       str = '',
    ) -> dict | None:
        """Apply constraint, re-solve, and return updated solution."""
        if not constraint:
            return None

        ctype = constraint.get('type', '')

        if ctype == 'VersionNotFound':
            pkg       = (constraint.get('package') or '').lower()
            available = constraint.get('available_versions', [])
            # Filter pip's "from versions: none" pseudo-entries.
            real_available = [v for v in available
                              if v and v.lower() not in ('none', 'n/a', '')]

            # Restrict versions for top-level graph packages; ignore transitive deps.
            pkg_norm     = pkg.replace('-', '_')
            pkg_in_graph = any(
                k.lower().replace('-', '_') == pkg_norm for k in graph
            )

            if pkg and real_available and pkg_in_graph:
                graph = self.constraint_graph_builder.restrict_versions(
                    graph, pkg, real_available
                )
                # Re-apply global bans to clear newly created stubs.
                self._apply_global_bans(graph)
            elif pkg and (not real_available or not pkg_in_graph) and python_versions:
                # Escalate Python if constraint cannot be tightened.
                current_py = current_python or (python_versions[0] if python_versions else '3.8')
                remaining  = [v for v in python_versions if v != current_py]
                if remaining:
                    python_versions.clear()
                    python_versions.extend(remaining)
                    new_py = python_versions[0]
                    reason = (
                        'transitive dep not in constraint graph'
                        if not pkg_in_graph
                        else 'no compatible wheel'
                    )
                    self._log(f"  [{pkg}] {reason} for Python "
                              f"{current_py} – escalating to Python {new_py}, "
                              f"rebuilding constraint graph")
                    try:
                        new_graph = self.constraint_graph_builder.build(packages, new_py)
                        graph.clear()
                        graph.update(new_graph)
                    except Exception as _e:
                        self._log(f"  Graph rebuild failed for Python {new_py}: {_e}")

        elif ctype == 'DependencyConflict':
            pkg       = (constraint.get('package') or '').lower()
            specifier = constraint.get('specifier', '')
            if pkg and specifier:
                graph = self.constraint_graph_builder.add_constraint(
                    graph, pkg, specifier
                )
            # Ban dependent's current version to force solver off the conflict.
            dependent = (constraint.get('dependent') or '').lower()
            dep_ver   = (constraint.get('dependent_version') or '').strip()
            if dependent and dep_ver:
                norm = lambda s: s.lower().replace('-', '_')
                dep_key = next(
                    (k for k in graph if norm(k) == norm(dependent)), None
                )
                if dep_key and dep_ver in graph[dep_key]:
                    del graph[dep_key][dep_ver]
                    self._log(f"  [{dependent}] DependencyConflict: banning "
                              f"version {dep_ver} (requires {pkg}{specifier}), "
                              f"forcing solver to pick a compatible version pair")

        elif ctype in ('MissingModule', 'ImportError'):
            module = constraint.get('module', '')
            # from_package: top-level package name from "cannot import name X from Y.Z".
            from_pkg = (constraint.get('from_package') or '').lower()

            if module:
                # Handle stdlib modules as API incompatibilities, not PyPI packages.
                non_stdlib = self.import_extractor._filter_stdlib({module})

                if non_stdlib:
                    # If `from_pkg` is installed, treat as API removal and downgrade.
                    _from_pkg_installed = from_pkg and (
                        any(k.lower() == from_pkg for k in graph)
                        or any(v.lower() == from_pkg for v in packages.values())
                        or any(k.lower() == from_pkg for k in packages)
                    )
                    if from_pkg and _from_pkg_installed:
                        new_map = {}  # don't try to pip-install 'implements'; downgrade 'zope.interface'
                        self._log(
                            f"  [ImportError] 'from {from_pkg} import {module}' – "
                            f"'{from_pkg}' is already installed; "
                            f"treating as API removal in {from_pkg}, will downgrade"
                        )
                    else:
                        new_map = self.package_mapper.map_packages([module])
                else:
                    new_map = {}  # stdlib module – not a missing PyPI package
                    # Stdlib module missing → Escalate Python version.
                    if not from_pkg:
                        current_py = current_python or (python_versions[0] if python_versions else '3.8')
                        remaining  = [v for v in python_versions if v != current_py]
                        if remaining:
                            python_versions.clear()
                            python_versions.extend(remaining)
                            new_py = python_versions[0]
                            self._log(
                                f"  [stdlib missing] '{module}' is a stdlib module not "
                                f"available on Python {current_py} — escalating to "
                                f"Python {new_py}, rebuilding constraint graph"
                            )
                            try:
                                new_graph = self.constraint_graph_builder.build(packages, new_py)
                                graph.clear()
                                graph.update(new_graph)
                            except Exception as _e:
                                self._log(f"  Graph rebuild failed for Python {new_py}: {_e}")
                        else:
                            self._log(
                                f"  [stdlib missing] '{module}' not available — "
                                f"no more Python versions to try"
                            )

                # Stdlib API removal → Escalate Python version.
                if from_pkg and not self.import_extractor._filter_stdlib({from_pkg}):
                    new_map = {}

                if new_map:
                    for imp_name, pkg_name in new_map.items():
                        pkg_key = next((k for k in graph if k.lower() == pkg_name.lower()), None)

                        if pkg_key is None and pkg_name not in packages.values():
                            packages[imp_name] = pkg_name
                            new_graph = self.constraint_graph_builder.build(
                                {imp_name: pkg_name}, python_versions[0] if python_versions else '3.8'
                            )

                            # New package has 0 versions — try deterministic variant search, then LLM.
                            if not new_graph:
                                curr_py = python_versions[0] if python_versions else '3.8'
                                self._log(f"  [{pkg_name}] has 0 versions for Python {curr_py}.")

                                # Tier 1: deterministic variant search
                                fallback_pkg = self.package_mapper.find_replacement_package(
                                    imp_name, pkg_name, curr_py,
                                )
                                fallback_imp = imp_name if fallback_pkg else None

                                # Tier 2: LLM fallback
                                if not fallback_pkg and self._ollama and file_path:
                                    self._log(f"  [{pkg_name}] Asking LLM for namespace collision fallback...")
                                    fallback_imp, fallback_pkg = self._ollama.impute_mapping_fallback(
                                        pkg_name, packages, file_path, python_version=curr_py,
                                    )

                                if fallback_imp and fallback_pkg and fallback_pkg.lower() != pkg_name.lower():
                                    self._log(f"  [Namespace Collision Resolved] '{pkg_name}' → '{fallback_pkg}'")
                                    packages[fallback_imp] = fallback_pkg
                                    new_graph = self.constraint_graph_builder.build(
                                        {fallback_imp: fallback_pkg}, curr_py
                                    )

                            graph.update(new_graph)
                        else:
                            target_key = pkg_key if pkg_key else pkg_name
                            cur_ver = self._get_cur_ver(current_modules, target_key)

                            if not cur_ver and (target_key not in graph or not graph[target_key]):
                                # Package silently dropped by solver with 0 versions.
                                curr_py = python_versions[0] if python_versions else '3.8'
                                self._log(f"  [{target_key}] was silently dropped with 0 versions.")

                                # Tier 1: deterministic variant search
                                fallback_pkg = self.package_mapper.find_replacement_package(
                                    imp_name, target_key, curr_py,
                                )
                                fallback_imp = imp_name if fallback_pkg else None

                                # Tier 2: LLM fallback
                                if not fallback_pkg and self._ollama and file_path:
                                    self._log(f"  [{target_key}] Asking LLM for namespace collision fallback...")
                                    fallback_imp, fallback_pkg = self._ollama.impute_mapping_fallback(
                                        target_key, packages, file_path, python_version=curr_py,
                                    )

                                if fallback_imp and fallback_pkg and fallback_pkg.lower() != target_key.lower():
                                    self._log(f"  [Namespace Collision Resolved] '{target_key}' → '{fallback_pkg}'")
                                    old_imp = next((k for k, v in packages.items() if v == target_key), fallback_imp)
                                    if old_imp in packages:
                                        del packages[old_imp]
                                    if target_key in graph:
                                        del graph[target_key]
                                    packages[fallback_imp] = fallback_pkg
                                    new_graph = self.constraint_graph_builder.build(
                                        {fallback_imp: fallback_pkg}, curr_py
                                    )
                                    self._apply_global_bans(new_graph)
                                    graph.update(new_graph)
                            elif cur_ver and target_key in graph and cur_ver in graph[target_key]:
                                full_module = constraint.get('full_module', module)
                                if '.' in full_module:
                                    # Check for PyPI namespace sub-package.
                                    ns_resolved = self._try_namespace_subpackage(
                                        full_module, packages, graph, python_versions,
                                    )
                                    if ns_resolved:
                                        pass  # new package injected; re-solve will pick it up
                                    else:
                                        # Submodule removed: ban current major versions.
                                        try:
                                            from packaging.version import Version
                                            cur_major = Version(cur_ver).major
                                            same_major = [
                                                v for v in list(graph[target_key].keys())
                                                if Version(v).major == cur_major
                                            ]
                                            for v in same_major:
                                                self._ban_version(graph, target_key, v)
                                            self._log(
                                                f"  [{target_key}] submodule '{full_module}' missing – "
                                                f"banning all {target_key} {cur_major}.x "
                                                f"({len(same_major)} versions), descending to prior major"
                                            )
                                            # Rebuild graph to fetch prior-major versions.
                                            if not graph[target_key]:
                                                cur_py = python_versions[0] if python_versions else (current_python or '3.9')
                                                rebuilt = self.constraint_graph_builder.build(
                                                    {imp_name: target_key}, cur_py,
                                                )
                                                self._apply_global_bans(rebuilt)
                                                prior_versions = {
                                                    v: deps
                                                    for v, deps in rebuilt.get(target_key, {}).items()
                                                    if Version(v).major < cur_major
                                                }
                                                if prior_versions:
                                                    graph[target_key].update(prior_versions)
                                                    self._log(
                                                        f"  [{target_key}] rebuilt graph for prior majors: "
                                                        f"{sorted(prior_versions.keys(), reverse=True)[:3]}"
                                                    )
                                        except Exception:
                                            self._ban_version(graph, target_key, cur_ver)
                                            self._log(
                                                f"  [{target_key}] ImportError on internal module '{module}' "
                                                f"– banning {target_key}=={cur_ver} forcing version downgrade"
                                            )
                                else:
                                    self._ban_version(graph, target_key, cur_ver)
                                    self._log(
                                        f"  [{target_key}] ImportError on internal module '{module}' "
                                        f"– banning {target_key}=={cur_ver} forcing version downgrade"
                                    )
                elif from_pkg:
                    # 'from Y' is stdlib or non-PyPI — ban the current version of package Y (API incompatibility).
                    pkg_key = next((k for k in graph if k.lower() == from_pkg), None)
                    if pkg_key is None:
                        mapped = packages.get(from_pkg) or next(
                            (v for k, v in packages.items() if k.lower() == from_pkg), None
                        )
                        if mapped:
                            pkg_key = next((k for k in graph if k.lower() == mapped.lower()), None)

                    if pkg_key:
                        cur_ver = self._get_cur_ver(current_modules, pkg_key)
                        if cur_ver and cur_ver in graph.get(pkg_key, {}):
                            full_from_pkg = constraint.get('full_from_package', '')
                            if '.' in full_from_pkg:
                                # Submodule removed: ban current major versions.
                                try:
                                    from packaging.version import Version
                                    cur_major = Version(cur_ver).major
                                    same_major = [
                                        v for v in list(graph[pkg_key].keys())
                                        if Version(v).major == cur_major
                                    ]
                                    for v in same_major:
                                        self._ban_version(graph, pkg_key, v)
                                    self._log(
                                        f"  [{from_pkg}] submodule '{full_from_pkg}' missing – "
                                        f"banning all {pkg_key} {cur_major}.x "
                                        f"({len(same_major)} versions), descending to prior major"
                                    )
                                    # Rebuild with prior-major versions if the graph is now empty.
                                    if not graph[pkg_key]:
                                        cur_py = python_versions[0] if python_versions else (current_python or '3.9')
                                        rebuilt = self.constraint_graph_builder.build(
                                            {from_pkg: pkg_key}, cur_py,
                                        )
                                        self._apply_global_bans(rebuilt)
                                        prior_versions = {
                                            v: deps
                                            for v, deps in rebuilt.get(pkg_key, {}).items()
                                            if Version(v).major < cur_major
                                        }
                                        if prior_versions:
                                            graph[pkg_key].update(prior_versions)
                                            self._log(
                                                f"  [{pkg_key}] rebuilt graph for prior majors: "
                                                f"{sorted(prior_versions.keys(), reverse=True)[:3]}"
                                            )
                                except Exception:
                                    self._ban_version(graph, pkg_key, cur_ver)
                                    self._log(f"  [{from_pkg}] API error: cannot import '{module}' "
                                              f"from '{full_from_pkg}' – "
                                              f"banning {pkg_key}=={cur_ver} (version incompatibility)")
                            else:
                                self._ban_version(graph, pkg_key, cur_ver)
                                self._log(f"  [{from_pkg}] API error: cannot import '{module}' – "
                                          f"banning {pkg_key}=={cur_ver} (version incompatibility)")
                    elif not self.import_extractor._filter_stdlib({from_pkg}):
                        # from_pkg is a stdlib module not in the constraint graph.
                        # Stdlib API change → Escalate Python version.
                        current_py = current_python or (python_versions[0] if python_versions else '3.8')
                        remaining  = [v for v in python_versions if v != current_py]
                        if remaining:
                            python_versions.clear()
                            python_versions.extend(remaining)
                            new_py = python_versions[0]
                            self._log(
                                f"  [stdlib API] cannot import '{module}' from stdlib "
                                f"'{from_pkg}' — escalating Python {current_py} → {new_py}, "
                                f"rebuilding constraint graph"
                            )
                            try:
                                new_graph = self.constraint_graph_builder.build(packages, new_py)
                                graph.clear()
                                graph.update(new_graph)
                            except Exception as _e:
                                self._log(f"  Graph rebuild failed for Python {new_py}: {_e}")
                        else:
                            self._log(
                                f"  [stdlib API] '{module}' not importable from stdlib "
                                f"'{from_pkg}' — no more Python versions to try"
                            )

        elif ctype == 'AttributeError':
            # Ban wrong version or drop false-positive same-name match.
            attr_module = (constraint.get('module') or '').lower()
            if attr_module:
                pkg_key = next(
                    (k for k in graph if k.lower() == attr_module), None
                )
                if pkg_key is None:
                    mapped = packages.get(attr_module) or next(
                        (v for k, v in packages.items()
                         if k.lower() == attr_module), None
                    )
                    if mapped:
                        pkg_key = next(
                            (k for k in graph if k.lower() == mapped.lower()),
                            None,
                        )
                if pkg_key:
                    cur_ver = self._get_cur_ver(current_modules, pkg_key)
                    if cur_ver and cur_ver in graph.get(pkg_key, {}):
                        # Attribute removed: ban current major version.
                        try:
                            from packaging.version import Version
                            cur_major = Version(cur_ver).major
                            same_major = [
                                v for v in list(graph[pkg_key].keys())
                                if Version(v).major == cur_major
                            ]
                            for v in same_major:
                                self._ban_version(graph, pkg_key, v)
                            self._log(
                                f"  [{pkg_key}] AttributeError – banning all "
                                f"{pkg_key} {cur_major}.x ({len(same_major)} versions), "
                                f"descending to prior major"
                            )
                            # Rebuild graph to fetch prior-major releases if empty.
                            if not graph[pkg_key]:
                                cur_py = python_versions[0] if python_versions else (current_python or '3.9')
                                rebuilt = self.constraint_graph_builder.build(
                                    {attr_module: pkg_key}, cur_py,
                                )
                                self._apply_global_bans(rebuilt)
                                prior_versions = {
                                    v: deps
                                    for v, deps in rebuilt.get(pkg_key, {}).items()
                                    if Version(v).major < cur_major
                                }
                                if prior_versions:
                                    graph[pkg_key].update(prior_versions)
                                    self._log(
                                        f"  [{pkg_key}] rebuilt graph for prior majors: "
                                        f"{sorted(prior_versions.keys(), reverse=True)[:3]}"
                                    )
                        except Exception:
                            self._ban_version(graph, pkg_key, cur_ver)
                            self._log(
                                f"  [{pkg_key}] AttributeError – banning "
                                f"{pkg_key}=={cur_ver}, trying different version"
                            )

        elif ctype in ('SyntaxError', 'ExecutionError'):
            # Ban failing version to prevent spin.
            pkg = (constraint.get('package') or '').lower()
            pkg_key = None
            if pkg:
                pkg_key = next(
                    (k for k in graph if k.lower() == pkg.lower()), None
                )
                if pkg_key:
                    cur_ver = self._get_cur_ver(current_modules, pkg_key)
                    if cur_ver and cur_ver in graph.get(pkg_key, {}):
                        # Use _ban_version (not bare del) so the ban persists
                        # across graph rebuilds — prevents Phase 3 from
                        # re-selecting the same incompatible version.
                        self._ban_version(graph, pkg_key, cur_ver)
                        self._log(f"  [{pkg}] SyntaxError during build – "
                                  f"banning {pkg_key}=={cur_ver}, "
                                  f"forcing version downgrade")

            # Escalate Python if no candidate versions remain.
            pkg_has_candidates = bool(
                pkg_key and graph.get(pkg_key)
            )
            if not pkg_has_candidates and pkg:
                # Try variant search before escalating Python.
                imp_name = next(
                    (k for k, v in packages.items() if v.lower() == pkg), None
                )
                if imp_name:
                    curr_py = current_python or (python_versions[0] if python_versions else '3.8')
                    replacement = self.package_mapper.find_replacement_package(
                        imp_name, pkg, curr_py,
                    )
                    if replacement and replacement.lower() != pkg.lower():
                        self._log(f"  [SyntaxError Remap] '{pkg}' → '{replacement}'")
                        self._purge_from_pipeline(pkg, packages, graph)
                        packages[imp_name] = replacement
                        try:
                            new_graph = self.constraint_graph_builder.build(
                                {imp_name: replacement}, curr_py,
                            )
                            self._apply_global_bans(new_graph)
                            graph.update(new_graph)
                        except Exception as _e:
                            self._log(f"  [SyntaxError Remap] Graph rebuild failed: {_e}")
                        pkg_has_candidates = True

            if not pkg_has_candidates:
                current_py = current_python or (python_versions[0] if python_versions else '3.8')
                remaining  = [v for v in python_versions if v != current_py]
                if remaining:
                    python_versions.clear()
                    python_versions.extend(remaining)
                    new_py = python_versions[0]
                    self._log(f"  SyntaxError: escalating Python "
                              f"{current_py} → {new_py}, rebuilding constraint graph")
                    try:
                        new_graph = self.constraint_graph_builder.build(packages, new_py)
                        self._apply_global_bans(new_graph)
                        graph.clear()
                        graph.update(new_graph)
                    except Exception as _e:
                        self._log(f"  Graph rebuild failed for Python {new_py}: {_e}")

        elif ctype == 'NonZeroCode':
            # Ban failing version; escalate Python only if resolved.
            pkg = (constraint.get('package') or '').lower()
            pkg_key = None
            if pkg:
                pkg_key = next(
                    (k for k in graph if k.lower() == pkg.lower()), None
                )
                if pkg_key:
                    cur_ver = self._get_cur_ver(current_modules, pkg_key)
                    if cur_ver and cur_ver in graph[pkg_key]:
                        del graph[pkg_key][cur_ver]
                        self._log(f"  [{pkg}] build error (NonZeroCode) – "
                                  f"banning {pkg_key}=={cur_ver}, "
                                  f"forcing downgrade")

            pkg_has_candidates = bool(
                pkg_key and graph.get(pkg_key)
            )
            if not pkg_has_candidates:
                current_py = current_python or (python_versions[0] if python_versions else '3.8')
                remaining  = [v for v in python_versions if v != current_py]
                if remaining:
                    python_versions.clear()
                    python_versions.extend(remaining)
                    new_py = python_versions[0]
                    self._log(f"  NonZeroCode: no more candidates for '{pkg}' on Python "
                              f"{current_py} – escalating to Python {new_py}, "
                              f"rebuilding constraint graph")
                    try:
                        new_graph = self.constraint_graph_builder.build(packages, new_py)
                        graph.clear()
                        graph.update(new_graph)
                    except Exception as _e:
                        self._log(f"  Graph rebuild failed for Python {new_py}: {_e}")

        # Re-solve with updated graph
        try:
            solution = self.smt_solver.solve(packages, graph, python_versions)
            if not solution:
                solution = self._greedy(graph, python_versions)
            # Re-inject versions for unconstrained packages from previous solution.
            for k, v in current_modules.items():
                if k not in solution:
                    graph_key = next(
                        (gk for gk in graph if gk.lower() == k.lower()), None
                    )
                    # Re-inject unconstrained packages when safe.
                    if graph_key is None or v in graph.get(graph_key, {}):
                        solution[k] = v
            return solution
        except Exception as e:
            self._log(f"  Re-solve failed: {e}")
            return None

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _greedy(self, graph: dict, python_versions: list) -> dict:
        """Greedy fallback: pick second-from-newest version per package."""
        py_ver   = python_versions[0] if python_versions else '3.8'
        solution = {'python': py_ver}
        for pkg, versions in graph.items():
            if not versions:
                continue
            ver_list = list(versions.keys())
            try:
                from packaging.version import Version
                ver_list.sort(key=lambda v: Version(v))
            except Exception:
                ver_list.sort()
            idx = max(0, len(ver_list) - 2)
            solution[pkg] = ver_list[idx]
        return solution

    def _drop_pkg(self, constraint: dict | None, llm_eval: dict):
        """Remove a problematic package from the current module set."""
        if not constraint:
            return
        pkg = (constraint.get('package') or '').lower()
        if pkg:
            self._drop_by_name(pkg, llm_eval)

    def _apply_global_bans(self, graph: dict):
        """
        Remove globally banned versions from rebuilt graph.
        """
        for pkg, banned_set in self.global_banned_versions.items():
            pkg_lower = pkg.lower()
            key = next((k for k in graph if k.lower() == pkg_lower), None)
            if key and graph[key]:
                for b_ver in banned_set:
                    if b_ver in graph[key]:
                        del graph[key][b_ver]

    def _ban_version(self, graph: dict, pkg_key: str, ver: str):
        """Delete a version from the local graph and globally ban it for future rebuilds."""
        if pkg_key in graph and ver in graph[pkg_key]:
            del graph[pkg_key][ver]
        
        self.global_banned_versions.setdefault(pkg_key, set()).add(ver)

    def _is_unresolvable(self, error_type: str, constraint: dict | None) -> bool:
        """Returns True if pip reports no installable versions (local/fake module)."""
        if error_type == 'VersionNotFound':
            available = (constraint or {}).get('available_versions', [])
            real_versions = [v for v in available
                             if v and v.lower() not in ('none', 'n/a', '')]
            return len(real_versions) == 0
        return False

    def _graph_has_real_versions(self, graph: dict, culprit: str) -> bool:
        """Returns True if graph has at least one valid PyPI version."""
        culprit_lower = culprit.lower()
        key = next((k for k in graph if k.lower() == culprit_lower), None)
        if key is None or not graph[key]:
            return False
        return any(ver[:1].isdigit() for ver in graph[key])

    def _constraint_culprit(self, constraint: dict | None) -> str:
        """Extract package or module name from constraint."""
        if not constraint:
            return ''
        return (constraint.get('package') or constraint.get('module') or '').lower()

    def _get_cur_ver(self, current_modules: dict, key: str) -> str | None:
        """Case-insensitive version lookup from current_modules."""
        if not key:
            return None
        v = current_modules.get(key)
        if v is not None:
            return v
        key_lower = key.lower()
        return next(
            (v for k, v in current_modules.items() if k.lower() == key_lower),
            None,
        )

    def _try_namespace_subpackage(
        self,
        full_module: str,
        packages: dict,
        graph: dict,
        python_versions: list,
    ) -> bool:
        """Check if dotted import is a PyPI namespace package (e.g. google-cloud-monitoring)."""
        parts = full_module.split('.')
        if len(parts) < 2:
            return False

        candidates = []
        for i in range(len(parts), 1, -1):
            candidates.append('-'.join(parts[:i]))

        for candidate in candidates:
            if candidate.lower() in {v.lower() for v in packages.values()}:
                continue
            if self.package_mapper._pypi_exists(candidate):
                self._log(f"  [Namespace] '{full_module}' → found PyPI package '{candidate}'")
                packages[full_module] = candidate
                curr_py = python_versions[0] if python_versions else '3.8'
                new_graph = self.constraint_graph_builder.build(
                    {full_module: candidate}, curr_py
                )
                graph.update(new_graph)
                return True

        return False

    def _drop_by_name(self, name: str, llm_eval: dict):
        """
        Case-insensitive removal of a package from llm_eval['python_modules'].
        """
        name_lower = name.lower()
        to_remove = [k for k in llm_eval['python_modules']
                     if k.lower() == name_lower]
        for k in to_remove:
            self._log(f"  Dropping package: {k}")
            del llm_eval['python_modules'][k]

    def _purge_from_pipeline(self, name: str, packages: dict, graph: dict):
        """Remove a package from the pipeline so SMT cannot re-add it.
        Returns the deleted import keys.
        """
        name_lower = name.lower()
        deleted_keys = [k for k in packages
                        if packages[k].lower() == name_lower or k.lower() == name_lower]
        for k in deleted_keys:
            del packages[k]
        for k in [k for k in graph if k.lower() == name_lower]:
            del graph[k]
        return deleted_keys

    def _restore_py_ver_drops(self, py_ver_drops: dict, packages: dict, purged_packages: set):
        """Restore packages dropped due to Python context to retry on new version."""
        if not py_ver_drops:
            return
        for imp_lower, (pkg_name, imp_original) in list(py_ver_drops.items()):
            if imp_original not in packages:
                packages[imp_original] = pkg_name
                purged_packages.discard(imp_lower)
                purged_packages.discard(pkg_name.lower())
                self._log(
                    f"  [Python Escalation] Restoring '{imp_original}' → '{pkg_name}' "
                    f"for retry on new Python version"
                )
        py_ver_drops.clear()

    def _sort_by_deps(self, modules: dict, graph: dict) -> dict:
        """
        Topological sort (Kahn's) for build-time dependencies.
        """
        from collections import deque

        norm = lambda s: s.lower().replace('-', '_')

        mod_norm = {norm(k): k for k in modules}

        # Node degrees and outgoing edges.
        in_degree  = {norm(k): 0 for k in modules}
        dependents = {norm(k): set() for k in modules}

        for pkg, ver in modules.items():
            pkg_n = norm(pkg)
            graph_key = next(
                (k for k in graph if norm(k) == pkg_n), None
            )
            if graph_key is None:
                continue
            ver_data = graph.get(graph_key, {}).get(ver, {})
            for dep, _spec, _hard in ver_data.get('requires', []):
                dep_n = norm(dep)
                if dep_n in mod_norm and dep_n != pkg_n:
                    if pkg_n not in dependents[dep_n]:
                        dependents[dep_n].add(pkg_n)
                        in_degree[pkg_n] += 1

        queue = deque(k for k in in_degree if in_degree[k] == 0)
        sorted_norms = []
        while queue:
            n = queue.popleft()
            sorted_norms.append(n)
            for m in sorted(dependents[n]):   # sorted for determinism
                in_degree[m] -= 1
                if in_degree[m] == 0:
                    queue.append(m)

        # Append any cycle remnants in original order
        sorted_norms.extend(k for k in in_degree if in_degree[k] > 0)

        result = {}
        for n in sorted_norms:
            orig = mod_norm.get(n)
            if orig is not None:
                result[orig] = modules[orig]
        return result

    def _write_yaml(self, file_path: str, result: dict):
        """Write a YAML log file alongside the snippet."""
        try:
            project_dir = os.path.dirname(os.path.abspath(file_path))
            py_ver      = result.get('python_version', 'unknown') or 'unknown'
            log_file    = os.path.join(project_dir, f"output_data_{py_ver}.yml")

            log_data = {
                'python_version': py_ver,
                'python_modules': result.get('python_modules', []),
                'result':         result.get('result', 'Unknown'),
                'passed':         result.get('passed', False),
                'duration':       result.get('duration', 0.0),
                'error':          result.get('error'),
            }
            with open(log_file, 'w') as f:
                yaml.dump(log_data, f, default_flow_style=False)

            result['log_file'] = log_file
        except Exception as e:
            self._log(f"  Could not write YAML log: {e}")

    def _banner(self, msg: str):
        if self.logging:
            print(f"\n{'='*60}\n{msg}\n{'='*60}")

    def _log(self, msg: str):
        if self.logging:
            print(msg)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _str2bool(v):
    if isinstance(v, bool):
        return v
    if v.lower() in ('yes', 'true', 't', 'y', '1'):
        return True
    if v.lower() in ('no', 'false', 'f', 'n', '0'):
        return False
    raise argparse.ArgumentTypeError(f'Boolean value expected, got "{v}".')


def process_args():
    p = argparse.ArgumentParser(
        description='SMT-LLM: Dependency Resolution using SMT + LLM'
    )
    p.add_argument('-f', '--file',    required=True,
                   help="Full path to the Python snippet to evaluate")
    p.add_argument('-b', '--base',    default='http://localhost:11434',
                   help="Ollama base URL (default: http://localhost:11434)")
    p.add_argument('-m', '--model',   default='gemma2',
                   help="Ollama model name (default: gemma2)")
    p.add_argument('-l', '--loop',    type=int, default=7,
                   help="Max Docker build-fix iterations (default: 7)")
    p.add_argument('-v', '--verbose', action='store_true',
                   help="Verbose logging")
    return p.parse_args()


def main():
    args = process_args()

    if not os.path.exists(args.file):
        print(f"Error: file not found: {args.file}")
        sys.exit(1)

    executor = SMTLLMExecutor(
        ollama_url = args.base,
        model      = args.model,
        logging    = True,
        max_loops  = args.loop,
    )

    result = executor.process_file(args.file)

    print(f"\n{'='*60}")
    print(f"Result   : {result['result']}")
    print(f"Passed   : {result['passed']}")
    print(f"Python   : {result['python_version']}")
    print(f"Modules  : {result['python_modules']}")
    print(f"Duration : {result['duration']}s")
    if result.get('log_file'):
        print(f"Log file : {result['log_file']}")
    print(f"{'='*60}")


if __name__ == "__main__":
    main()
    print("Done")
