"""
Step 7: Error → New Constraint → Re-solve [LLM fallback for Unknown errors]

Classifies pip/Docker errors using regex patterns, falling back to LLM.
Extracts constraints to feed back into the SMT solver.
"""
import re


class ErrorHandler:
    """Classify pip/Docker errors and extract actionable constraints."""

    # ----------------------------------------------------------------
    # Pattern definitions  (ordered – first match wins)
    # ----------------------------------------------------------------
    _PATTERNS = [
        # pip: could not find a version
        ('VersionNotFound', re.compile(
            r'Could not find a version that satisfies the requirement\s+'
            r'([\w\-\.]+)\s*(?:~=|==|>=|<=|!=|>|<)\s*([\d\.\w]+)'
            r'(?:\s*\(from versions:\s*([^\)]+)\))?',
            re.IGNORECASE,
        )),
        # pip: no matching distribution
        ('VersionNotFound', re.compile(
            r'No matching distribution found for\s+([\w\-\.]+)\s*(?:~=|==|>=|<=|!=|>|<)\s*([\d\.\w]+)',
            re.IGNORECASE,
        )),
        # pip: dependency conflict
        ('DependencyConflict', re.compile(
            r'([\w\-\.]+)\s+([\d\.\w]+)\s+(?:requires?|depends on)\s+'
            r'([\w\-\.]+)\s*([>=<!~,\d\.]+)',
            re.IGNORECASE,
        )),
        # ModuleNotFoundError (runtime)
        ('ModuleNotFound', re.compile(
            r"ModuleNotFoundError:\s+No module named\s+'([\w\.]+)'",
            re.IGNORECASE,
        )),
        # Container timed out.
        ('ContainerTimeout', re.compile(
            r'ContainerRunTimeout:',
            re.IGNORECASE,
        )),
        # Missing external binaries or system I/O bounds.
        ('EnvironmentErrorFallback', re.compile(
            r'(?:libmmal\.so|libbcm_host\.so|picamera\.mmal|^OSError:|^IOError:|^FileNotFoundError:|cv2\.error:|Could not find the (?:GEOS|GDAL) library)',
            re.IGNORECASE | re.MULTILINE,
        )),
        ('SystemLibError', re.compile(
            r'(?:'
            r'ImportError:\s*(lib[\w\.\-]+\.so[\d\.]*)\s*:'
            r'|error while loading shared libraries:\s*(lib[\w\.\-]+\.so[\d\.]*)'
            r'|E:\s*Unable to locate package\s+([A-Za-z0-9\-_\.]+)'
            r')',
            re.IGNORECASE,
        )),
        # ImportError (runtime).
        ('ImportError', re.compile(
            r'ImportError:\s*(?:(?:cannot import name|No module named)\s+'
            r'[\'"]?([\w\.]+)[\'"]?'
            r'(?:\s+from\s+[\'"]?([\w\.]+)[\'"]?)?|(.+))',
            re.IGNORECASE,
        )),
        # SyntaxError (pip install of a package that doesn't support this Python)
        ('SyntaxError', re.compile(
            r'SyntaxError:',
            re.IGNORECASE,
        )),
        # Non-zero exit code from pip (build errors, compilation failures, etc.)
        ('NonZeroCode', re.compile(
            r"(?:returned a non-zero code|exit code):\s*(\d+)",
        )),
        # AttributeError (runtime – wrong API version)
        ('AttributeError', re.compile(
            r"AttributeError:\s*(.+)",
            re.IGNORECASE,
        )),
        # Fatal runtime exceptions usually indicating Python version mismatch.
        ('ExecutionError', re.compile(
            r"(TypeError|RuntimeError|ValueError|NameError|KeyError|IndexError|NotImplementedError):\s*(.+)",
            re.IGNORECASE,
        )),
    ]

    def __init__(self, ollama_helper=None, logging=False):
        self.ollama_helper = ollama_helper
        self.logging = logging

    # ----------------------------------------------------------------
    # Public API
    # ----------------------------------------------------------------

    def classify(self, error_output, python_version=None, packages=None):
        """
        Classify the error and extract an actionable constraint.

        Args:
            error_output : str – Docker build or container run output
            python_version : str – Current Python version
            packages : dict – Current package mapping

        Returns:
            (error_type: str, constraint: dict | None)
        """
        if not error_output or not error_output.strip():
            return 'None', None

        for error_type, pattern in self._PATTERNS:
            m = pattern.search(error_output)
            if m:
                constraint = self._extract_constraint(error_type, m, error_output)
                if error_type == 'ContainerTimeout':
                    if self.logging:
                        print(f"  [ErrorHandler] Container timed out (long-running snippet) -> OtherPass path")
                    return 'ContainerTimeout', None

                if error_type == 'EnvironmentErrorFallback' or constraint.get('type') == 'EnvironmentErrorFallback':
                    if self.logging:
                        print(f"  [ErrorHandler] Regex caught Unresolvable Environment/OS fault -> Unknown")
                    return 'Unknown', None

                if constraint.get('type') == 'Unknown':
                    error_type = 'Unknown'
                    break
                
                if self.logging:
                    print(f"  [ErrorHandler] Classified as: {error_type}")
                return error_type, constraint

        # ── Tier 2: LLM Fallback for Unknown errors ─────────────────
        if self.ollama_helper and python_version and packages:
            if self.logging:
                print("  [ErrorHandler] Regex missed. Asking LLM for constraints...")
            err_type, constraint = self.ollama_helper.analyze_error_log(
                error_output,
                python_version=python_version,
                packages=packages
            )
            if err_type and err_type != 'Unknown':
                if self.logging:
                    print(f"  [ErrorHandler] LLM Classified as: {err_type}")
                return err_type, constraint

        return 'Unknown', None

    # ----------------------------------------------------------------
    # Private: constraint extraction
    # ----------------------------------------------------------------

    def _extract_constraint(self, error_type, match, full_output):
        """Turn a regex match into a structured constraint dict."""

        if error_type == 'VersionNotFound':
            pkg     = match.group(1) if match.lastindex >= 1 else ''
            bad_ver = match.group(2) if match.lastindex >= 2 else ''
            avail   = match.group(3) if match.lastindex >= 3 else ''

            available_versions = []
            if avail:
                available_versions = [v.strip() for v in avail.split(',') if v.strip()]
            if not available_versions:
                # Try to scrape from full output
                m2 = re.search(r'from versions:\s*([^\)]+)\)', full_output)
                if m2:
                    available_versions = [v.strip() for v in m2.group(1).split(',') if v.strip()]

            return {
                'type': 'VersionNotFound',
                'package': pkg.lower().split('==')[0],
                'bad_version': bad_ver,
                'available_versions': available_versions,
            }

        elif error_type == 'DependencyConflict':
            # Groups: 1=dependent_pkg, 2=dependent_ver, 3=dep_pkg, 4=specifier
            dependent     = match.group(1) if match.lastindex >= 1 else ''
            dependent_ver = match.group(2) if match.lastindex >= 2 else ''
            dep_pkg       = match.group(3) if match.lastindex >= 3 else ''
            specifier     = match.group(4) if match.lastindex >= 4 else ''
            specifier     = specifier.strip().rstrip(',')  # guard against trailing comma from regex greed

            # Fallback: look for "requires X>=Y" anywhere in the output
            if not dep_pkg:
                m2 = re.search(
                    r'requires?\s+([\w\-\.]+)\s*([>=<!,\d\.]+)',
                    full_output, re.IGNORECASE,
                )
                if m2:
                    dep_pkg   = m2.group(1).strip()
                    specifier = m2.group(2).strip()

            return {
                'type': 'DependencyConflict',
                'package':           dep_pkg.lower() if dep_pkg else None,
                'specifier':         specifier,
                'dependent':         dependent.lower() if dependent else None,
                'dependent_version': dependent_ver.strip() if dependent_ver else None,
            }

        elif error_type == 'ModuleNotFound':
            module = match.group(1) if match.lastindex >= 1 else ''
            full_module = module                # preserve full dotted path
            module = module.split('.')[0]       # top-level only
            return {
                'type': 'MissingModule',
                'module': module,
                'full_module': full_module,     # e.g. 'django.core.urlresolvers'
            }

        elif error_type == 'ImportError':
            raw_module = match.group(1) if match.lastindex >= 1 and match.group(1) else ''
            if not raw_module and match.lastindex >= 3 and match.group(3):
                # Captured by the generic fallback group
                raw_module = match.group(3)

            full_module = raw_module        # preserve dotted path before truncation
            module = raw_module.split('.')[0] if raw_module else ''
            # Group 2 = the 'from Y.Z' source, e.g. 'django.utils' from
            # "cannot import name 'importlib' from 'django.utils'"
            from_pkg_raw = match.group(2) if match.lastindex >= 2 and match.group(2) else ''
            from_pkg = from_pkg_raw.split('.')[0] if from_pkg_raw else ''
            return {
                'type': 'ImportError',
                'module': module,
                'full_module': full_module,         # e.g. 'django.contrib.postgres.forms.jsonb'
                'from_package': from_pkg,
                'full_from_package': from_pkg_raw,  # e.g. 'django.contrib.postgres.forms.jsonb'
            }

        elif error_type == 'SyntaxError':
            # Priority 1: BUILD-phase — extract from Docker '>>> RUN pip install PKG==VER'
            pkg_m = re.search(
                r'>>>\s+RUN\s+.*?pip install[^\n]*?"([\w\-\.]+)==',
                full_output, re.IGNORECASE,
            )
            # Priority 2: RUNTIME — extract from site-packages path in traceback
            # e.g. File "/usr/local/lib/python3.11/site-packages/graphite/__init__.py"
            if not pkg_m:
                pkg_m = re.search(
                    r'site-packages/([A-Za-z0-9_][A-Za-z0-9_\-]*)/',
                    full_output,
                )
            pkg = pkg_m.group(1).lower() if pkg_m else None
            return {
                'type': 'SyntaxError',
                'message': 'Possible wrong Python version',
                'package': pkg,
            }

        elif error_type == 'ExecutionError':
            exc_type = match.group(1) if match.lastindex >= 1 else 'Exception'
            exc_msg = match.group(2) if match.lastindex >= 2 else ''
            return {
                'type': 'ExecutionError',
                'exception': exc_type,
                'message': exc_msg,
            }

        elif error_type == 'SystemLibError':
            # Group 1 = lib from ImportError pattern, group 2 = lib from ld.so pattern
            # Group 3 = pkg from apt-get locate failure
            missing_lib = ''
            if match.lastindex and match.lastindex >= 1 and match.group(1):
                missing_lib = match.group(1).strip()
            elif match.lastindex and match.lastindex >= 2 and match.group(2):
                missing_lib = match.group(2).strip()
            elif match.lastindex and match.lastindex >= 3 and match.group(3):
                missing_lib = match.group(3).strip()
            return {
                'type': 'SystemLibError',
                'missing_lib': missing_lib,
            }

        elif error_type == 'NonZeroCode':
            code = match.group(1) if match.lastindex >= 1 else '1'
            # Priority 1: Docker '>>> RUN pip install PKG==VER' marker line
            # This pinpoints the exact failing RUN step, avoiding false matches
            # from earlier (passing) RUN lines in the same multi-stage Dockerfile.
            pkg_m = re.search(r'>>>\s+RUN\s+.*?pip install[^\n]*?"([\w\-\.]+)==', full_output, re.IGNORECASE)
            # Priority 2: single-line 'process ... did not complete' (no DOTALL)
            if not pkg_m:
                pkg_m = re.search(r'pip install[^\n]*?"([\w\-\.]+)==[^\n]*?did not complete', full_output, re.IGNORECASE)
            # Priority 3: broad DOTALL fallback (may match wrong pkg in multi-RUN output)
            if not pkg_m:
                pkg_m = re.search(
                    r'pip install.*?([\w\-\.]+)==([\d\.\w]+).*?(?:returned a non-zero|did not complete successfully)',
                    full_output, re.IGNORECASE | re.DOTALL,
                )
            pkg = pkg_m.group(1).lower() if pkg_m else None

            if not pkg:
                return {'type': 'Unknown'}

            return {
                'type': 'NonZeroCode',
                'code': code,
                'package': pkg,
            }

        elif error_type == 'AttributeError':
            message = match.group(1).strip() if match.lastindex >= 1 else ''
            module_attr = re.match(
                r"module\s+'([\w\.]+)'\s+has no attribute\s+'(\w+)'",
                message,
            )
            module = module_attr.group(1).split('.')[0] if module_attr else ''
            return {
                'type': 'AttributeError',
                'message': message,
                'module': module,
                'is_module_level': bool(module_attr),
            }

        return {'type': error_type}
