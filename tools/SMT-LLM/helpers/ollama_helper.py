"""
LLM Helper for SMT-LLM

Provides dependency imputation, package replacement suggestions,
and error log analysis via Ollama.
"""
import json
import re
import os
import requests


class OllamaHelper:
    """Lightweight Ollama-backed LLM helper for dependency imputation."""

    def __init__(
        self,
        base_url: str = "http://localhost:11434",
        model: str = "gemma2",
        logging: bool = False,
    ):
        self.base_url = os.environ.get("OLLAMA_BASE_URL", base_url)
        self.model = model
        self.logging = logging
        self._llm = None
        self._init_llm()

    # ------------------------------------------------------------------
    # Initialisation
    # ------------------------------------------------------------------

    def _init_llm(self):
        """Try to connect to Ollama; sets self._llm = None on failure."""
        urls_to_try = [self.base_url]
        if self.base_url == "http://localhost:11434":
            urls_to_try.append("http://host.docker.internal:11434")
            
        connected_url = None
        for url in urls_to_try:
            try:
                resp = requests.get(f"{url}/api/tags", timeout=1.0)
                if resp.status_code == 200:
                    connected_url = url
                    break
            except Exception:
                continue
                
        if not connected_url:
            if self.logging:
                print(f"  [OllamaHelper] Ollama not reachable at {urls_to_try}")
            self._llm = None
            return
            
        self.base_url = connected_url
        
        try:
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                try:
                    from langchain_core._api.deprecation import LangChainDeprecationWarning
                    warnings.filterwarnings("ignore", category=LangChainDeprecationWarning)
                except ImportError:
                    pass
                from langchain_community.chat_models import ChatOllama
                self._llm = ChatOllama(
                    base_url=self.base_url,
                    model=self.model,
                    format="json",
                    temperature=0.1,        # Low temp → deterministic deps
                )
            if self.logging:
                print(f"  [OllamaHelper] Connected to {self.model} @ {self.base_url}")
        except Exception as e:
            if self.logging:
                print(f"  [OllamaHelper] Not available: {e}")
            self._llm = None

    @property
    def available(self) -> bool:
        return self._llm is not None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def identify_package_for_import(self, import_name: str) -> str:
        """
        Ask the LLM to identify the PyPI package name that provides the given import.
        Returns the string package name, or None if the LLM cannot confidently identify it.
        """
        if not self._llm:
            return None

        prompt = (
            f"You are a Python dependency expert. I have a Python codebase that includes the "
            f"following import statement or module name:\n\n"
            f"`{import_name}`\n\n"
            f"What is the exact name of the package on PyPI that must be pip installed to "
            f"provide this module? For example, if the import is 'cv2', the package is 'opencv-python'. "
            f"If the import is 'bs4', the package is 'beautifulsoup4'. "
            f"Respond ONLY with a JSON object containing a single key 'package_name' with the string value. "
            f"If it is a standard library module or you are unsure, set the value to null."
        )

        try:
            from langchain_core.messages import HumanMessage
            resp = self._llm.invoke([HumanMessage(content=prompt)])
            raw = resp.content if hasattr(resp, 'content') else str(resp)
            
            # Strip markdown formatting if the LLM wraps the JSON
            cleaned_raw = raw.strip()
            if cleaned_raw.startswith('```json'):
                cleaned_raw = cleaned_raw[7:]
            elif cleaned_raw.startswith('```'):
                cleaned_raw = cleaned_raw[3:]
            if cleaned_raw.endswith('```'):
                cleaned_raw = cleaned_raw[:-3]
            cleaned_raw = cleaned_raw.strip()
            
            data = json.loads(cleaned_raw)
            pkg = data.get('package_name')
            if pkg and isinstance(pkg, str) and pkg.strip():
                return pkg.strip()
        except Exception as e:
            if self.logging:
                print(f"  [OllamaHelper] Package mapping failed for '{import_name}': {e}")
        return None

    def suggest_replacement_package(
        self, import_name: str, failed_pkg_name: str, python_version: str = "3.8"
    ) -> str | None:
        """
        Ask the LLM for a replacement when a PyPI package has no installable versions.
        Returns the replacement PyPI package name string or None.
        """
        if not self._llm:
            return None

        prompt = (
            f"You are a Python packaging expert.\n\n"
            f"I have Python code that does:\n"
            f"  import {import_name}\n\n"
            f"I tried to install the PyPI package '{failed_pkg_name}' for Python {python_version}, "
            f"but it has NO installable versions — it is abandoned, renamed, or replaced.\n\n"
            f"What is the CURRENT, actively maintained PyPI package that provides "
            f"'import {import_name}'?\n\n"
            f"Well-known examples of this pattern:\n"
            f"  import readability  → package is 'readability-lxml'  (not 'readability')\n"
            f"  import mpd          → package is 'python-mpd2'        (not 'mpd')\n"
            f"  import bson         → package is 'pymongo'            (not 'bson')\n"
            f"  import Crypto       → package is 'pycryptodome'       (not 'pycrypto')\n\n"
            f"Respond ONLY with a JSON object:\n"
            f'  {{"replacement_package": "the-correct-pypi-name"}}\n\n'
            f"Set 'replacement_package' to null if you are genuinely unsure."
        )

        try:
            from langchain_core.messages import HumanMessage
            resp = self._llm.invoke([HumanMessage(content=prompt)])
            raw = resp.content if hasattr(resp, 'content') else str(resp)

            cleaned = raw.strip()
            if cleaned.startswith('```json'):
                cleaned = cleaned[7:]
            elif cleaned.startswith('```'):
                cleaned = cleaned[3:]
            if cleaned.endswith('```'):
                cleaned = cleaned[:-3]
            cleaned = cleaned.strip()

            data = json.loads(cleaned)
            pkg = data.get('replacement_package')
            if pkg and isinstance(pkg, str) and pkg.strip():
                pkg = pkg.strip()
                if pkg.lower() != failed_pkg_name.lower():
                    if self.logging:
                        print(f"  [OllamaHelper] Replacement for '{failed_pkg_name}': '{pkg}'")
                    return pkg
        except Exception as e:
            if self.logging:
                print(f"  [OllamaHelper] suggest_replacement failed for '{failed_pkg_name}': {e}")
        return None

    def impute_mapping_fallback(self, failing_pkg: str, root_packages: dict, snippet_path: str, python_version: str = "3.8") -> tuple:
        """
        Ask the LLM if an original import was mapped to the wrong PyPI package.
        Returns (wrong_import_name, correct_pypi_package_name) or (None, None).
        """
        if not self._llm:
            return None, None

        # Read the snippet code for context
        try:
            with open(snippet_path, 'r', encoding='utf-8') as f:
                code_snippet = f.read()
        except Exception as e:
            if self.logging:
                print(f"  [OllamaHelper] Could not read '{snippet_path}' for context: {e}")
            return None, None

        if len(code_snippet) > 4000:  # cap context size
            code_snippet = code_snippet[:4000] + "\n...[truncated]..."

        prompt = (
            f"You are a Python dependency expert. I am trying to run the Python script below on Python {python_version}.\n"
            f"I mapped the script's original imports to the following PyPI root packages:\n"
            f"{json.dumps(root_packages, indent=2)}\n\n"
            f"However, pip failed completely to build or find compatible versions for the package '{failing_pkg}' "
            f"(which is either one of those root packages or a sub-dependency of them).\n\n"
            f"Based on the code context, did I map one of the original imports "
            f"to the WRONG PyPI package name? (For example, mapping 'watson' to 'watson' "
            f"when it should be 'td-watson', or 'cv2' to 'cv2' when it should be 'opencv-python').\n\n"
            f"---\n{code_snippet}\n---\n\n"
            f"Respond ONLY with a JSON object. "
            f"If an import was mapped wrong, return exactly one key 'wrong_import' (e.g. 'watson') "
            f"and one key 'correct_pypi_package' (e.g. 'td-watson'). "
            f"If all mappings look fundamentally correct and '{failing_pkg}' is truly just missing, "
            f"or if you are unsure, set both values to null."
        )

        try:
            from langchain_core.messages import HumanMessage
            resp = self._llm.invoke([HumanMessage(content=prompt)])
            raw = resp.content if hasattr(resp, 'content') else str(resp)

            cleaned_raw = raw.strip()
            if cleaned_raw.startswith('```json'):
                cleaned_raw = cleaned_raw[7:]
            elif cleaned_raw.startswith('```'):
                cleaned_raw = cleaned_raw[3:]
            if cleaned_raw.endswith('```'):
                cleaned_raw = cleaned_raw[:-3]
            cleaned_raw = cleaned_raw.strip()

            data = json.loads(cleaned_raw)
            wrong_import = data.get('wrong_import')
            correct_pkg = data.get('correct_pypi_package')
            
            if wrong_import and correct_pkg and isinstance(correct_pkg, str):
                wrong_import = wrong_import.strip()
                correct_pkg = correct_pkg.strip()
                if correct_pkg.lower() != root_packages.get(wrong_import, '').lower():
                    return wrong_import, correct_pkg
        except Exception as e:
            if self.logging:
                print(f"  [OllamaHelper] Impute mapping fallback failed for '{failing_pkg}': {e}")
        return None, None

    def impute_deps(
        self, package: str, version: str, python_version: str
    ) -> list:
        """
        Ask the LLM for the pip dependencies of `package`==`version`.
        Returns: list of (dep_name, specifier_str, is_hard=False) tuples.
        """
        if not self._llm:
            return []

        prompt = (
            f"What are the direct pip install dependencies of the Python package "
            f"'{package}' version '{version}' when used with Python {python_version}?\n\n"
            f"Respond ONLY with a JSON object in this exact format:\n"
            f'{{"dependencies": ["requests>=2.0", "flask==1.0", "six"]}}\n\n'
            f"Rules:\n"
            f"- Only include REAL runtime dependencies (no dev/test deps)\n"
            f"- Use requirement specifiers where you know the version constraints\n"
            f"- Return an empty list if unknown\n"
            f"- Be conservative: fewer is better than wrong"
        )

        try:
            from langchain_core.messages import HumanMessage
            response = self._llm.invoke([HumanMessage(content=prompt)])
            raw = response.content if hasattr(response, 'content') else str(response)
            deps_raw = self._parse_response(raw)
            deps = self._convert_deps(deps_raw)
            if self.logging:
                print(f"  [OllamaHelper] {package}=={version} deps: {deps}")
            return deps
        except Exception as e:
            if self.logging:
                print(f"  [OllamaHelper] impute_deps error for {package}=={version}: {e}")
            return []

    def impute_build_packages(
        self, package: str, build_error: str, base_image: str
    ) -> list:
        """
        Ask the LLM which Debian apt package(s) are needed to compile `package`.
        Returns: list[str] of apt package names.
        """
        if not self._llm:
            return []

        # Truncate to the most recent / relevant part of the error
        relevant = build_error[-1500:] if len(build_error) > 1500 else build_error

        prompt = (
            f"The Docker base image is '{base_image}' (Debian-based).\n"
            f"Installing the Python package '{package}' via pip failed with a "
            f"compilation error:\n---\n{relevant}\n---\n\n"
            f"What Debian apt package(s) must be installed BEFORE pip install so "
            f"that '{package}' can compile from source?\n"
            f"Respond ONLY with JSON in this exact format:\n"
            f'  {{"apt_packages": ["libgdal-dev", "libgeos-dev"]}}\n\n'
            f"Common mapping examples:\n"
            f"- missing 'geos_c.h' → [\"libgeos-dev\"]\n"
            f"- missing 'lapack/blas', 'cblas.h', or 'scipy' fails → [\"gfortran\", \"libopenblas-dev\", \"liblapack-dev\"]\n"
            f"- missing 'pg_config' → [\"libpq-dev\"]\n"
            f"- missing 'mysql_config' → [\"default-libmysqlclient-dev\"]\n"
            f"- missing 'yaml.h' → [\"libyaml-dev\"]\n\n"
            f"Rules:\n"
            f"- Only include packages needed at compile time (headers, -dev packages)\n"
            f"- Use exact Debian package names (as used with apt install)\n"
            f"- Return an empty list if unknown\n"
            f"- Be conservative: fewer is better than wrong"
        )

        try:
            from langchain_core.messages import HumanMessage
            response = self._llm.invoke([HumanMessage(content=prompt)])
            raw = response.content if hasattr(response, 'content') else str(response)
            apt_pkgs = self._parse_apt_response(raw)
            if self.logging:
                print(f"  [OllamaHelper] build deps for '{package}': {apt_pkgs}")
            return apt_pkgs
        except Exception as e:
            if self.logging:
                print(f"  [OllamaHelper] impute_build_packages error for {package}: {e}")
            return []

    def impute_apt_packages(
        self, missing_lib: str, packages: list, base_image: str
    ) -> list:
        """
        Ask the LLM which Debian apt package(s) provide `missing_lib`.
        Returns: list[str] of apt package names.
        """
        if not self._llm:
            return []

        prompt = (
            f"The Docker base image is '{base_image}' (Debian-based).\n"
            f"A Python script using packages {packages} failed at runtime with:\n"
            f"  ImportError: {missing_lib}: cannot open shared object file:"
            f" No such file or directory\n\n"
            f"What Debian apt package(s) should be installed to provide '{missing_lib}'?\n"
            f"Respond ONLY with JSON in this exact format:\n"
            f'  {{"apt_packages": ["libgl1"]}}\n\n'
            f"Rules:\n"
            f"- Only include apt packages that provide the missing .so file\n"
            f"- Use exact Debian package names (as used with apt install)\n"
            f"- CRITICAL: If the missing library is 'Tkinter' or 'tkinter', return 'python-tk' if base_image starts with 'python:2', and 'python3-tk' if it starts with 'python:3'\n"
            f"- Return an empty list if unknown\n"
            f"- Be conservative: fewer is better than wrong"
        )

        try:
            from langchain_core.messages import HumanMessage
            response = self._llm.invoke([HumanMessage(content=prompt)])
            raw = response.content if hasattr(response, 'content') else str(response)
            apt_pkgs = self._parse_apt_response(raw)
            if self.logging:
                print(f"  [OllamaHelper] apt packages for {missing_lib}: {apt_pkgs}")
            return apt_pkgs
        except Exception as e:
            if self.logging:
                print(f"  [OllamaHelper] impute_apt_packages error for {missing_lib}: {e}")
            return []

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _parse_response(self, raw: str) -> list:
        """Extract the 'dependencies' list from the LLM JSON response."""
        # Direct JSON parse
        try:
            data = json.loads(raw)
            return data.get('dependencies', [])
        except Exception:
            pass

        # Extract embedded JSON object
        m = re.search(r'\{[^{}]*"dependencies"[^{}]*\}', raw, re.DOTALL)
        if m:
            try:
                data = json.loads(m.group())
                return data.get('dependencies', [])
            except Exception:
                pass

        # Last resort: extract quoted strings that look like requirements
        return re.findall(r'"([\w\-\.]+(?:[>=<!,\s\d\.]*)?)"', raw)

    def _parse_apt_response(self, raw: str) -> list:
        """Extract the 'apt_packages' list from the LLM JSON response."""
        # Direct JSON parse
        try:
            data = json.loads(raw)
            return [p for p in data.get('apt_packages', []) if isinstance(p, str)]
        except Exception:
            pass

        # Extract embedded JSON object
        m = re.search(r'\{[^{}]*"apt_packages"[^{}]*\}', raw, re.DOTALL)
        if m:
            try:
                data = json.loads(m.group())
                return [p for p in data.get('apt_packages', []) if isinstance(p, str)]
            except Exception:
                pass

        # Last resort: extract quoted strings that look like Debian lib package names
        return re.findall(r'"(lib[\w\-\.]+)"', raw)

    def _convert_deps(self, deps_raw: list) -> list:
        """
        Convert raw dependency strings into (name, specifier, is_hard=False) tuples.
        """
        result = []
        for dep_str in deps_raw:
            dep_str = str(dep_str).strip()
            m = re.match(r'^([\w\-\.]+)\s*([>=<!,\s\d\.]*)', dep_str)
            if m:
                dep_name  = m.group(1).lower()
                specifier = m.group(2).strip()
                result.append((dep_name, specifier, False))   # SOFT
        return result

    def analyze_error_log(self, error_output: str, python_version: str = "3.8", packages: dict = None) -> tuple:
        """
        Ask LLM to parse an unrecognized error and extract an actionable constraint.
        Returns (error_type, constraint_dict) or ('Unknown', None).
        """
        if not self._llm:
            return 'Unknown', None
            
        packages = packages or {}

        # The end of the log has the actual traceback/error. Cap to ~2000 chars.
        log_tail = error_output[-2000:] if len(error_output) > 2000 else error_output

        prompt = (
            f"You are a Python dependency resolution expert.\n"
            f"I attempted to install and run the following packages on Python {python_version}:\n"
            f"{json.dumps(packages, indent=2)}\n\n"
            f"The process failed with the following error output:\n"
            f"---\n{log_tail}\n---\n\n"
            f"Analyze this error and determine the root cause constraint that would fix it.\n"
            f"Respond ONLY with a JSON object representing the constraint. The JSON MUST contain a 'type' key from the following options:\n\n"
            f"1. 'DependencyConflict': If a package requires a specific version of a dependency (e.g. requires X>=2.0). "
            f"Fields required: 'type': 'DependencyConflict', 'package': <string name of dependency being constrained>, 'specifier': <string like '>=2.0'>.\n"
            f"2. 'SystemLibError': If the issue is a missing system library (.so file) or a missing C/C++ header or OS-level command. (EXCEPT Raspberry Pi hardware libraries like libmmal.so or libbcm_host.so, which should be Unknown).\n"
            f"Fields required: 'type': 'SystemLibError', 'missing_lib': <string of the missing system library or apt package>.\n"
            f"3. 'AttributeError': If the error is due to an incompatible API change (e.g., module 'numpy' has no attribute 'X'). "
            f"Fields required: 'type': 'AttributeError', 'module': <string base module name>, 'is_module_level': true.\n"
            f"4. 'VersionNotFound': If a specific version of a package doesn't exist for this Python version.\n"
            f"Fields required: 'type': 'VersionNotFound', 'package': <string package name>.\n"
            f"5. 'Unknown': If the error is an application-level bug, missing local file, missing font (.ttf), IOError, OSError, C++ assertion failure, headless display issue, or a missing Raspberry Pi hardware library (like libmmal.so or libbcm_host.so), or just a simple Warning without a traceback.\n"
            f"Fields required: 'type': 'Unknown'.\n\n"
            f"CRITICAL RULES:\n"
            f"- If the traceback implies a missing Raspberry Pi hardware library (like libmmal.so, libbcm_host.so, picamera.mmal), you MUST return: {{\"type\": \"Unknown\"}}.\n"
            f"- If the error is an APPLICATION LEVEL exception (e.g., ValueError, FileNotFoundError, IOError, OSError, RuntimeError, socket.gaierror, urllib2.URLError, ConnectionError, _tkinter.TclError, C++ Assertion failures, segmentation faults, application-specific library crashes) that is NOT related to a missing pip package or missing C/C++ system header/library, you MUST return: {{\"type\": \"Unknown\"}}.\n"
            f"- If the log complains about a missing resource file, font file (.ttf), or local file path (e.g., 'cannot open resource', 'No such file or directory'), you MUST return: {{\"type\": \"Unknown\"}}.\n"
            f"- If the log ONLY contains Warnings (like UserWarning, DeprecationWarning) and no actual python Exceptions/Tracebacks, you MUST return: {{\"type\": \"Unknown\"}}.\n"
            f"- Do NOT categorize script execution faults (like OpenCV assertions, bad function arguments, or invalid memory operations) as SystemLibError. SystemLibError is ONLY for explicitly missing C/C++ libraries (like libGL.so.1).\n"
            f"- If the traceback shows a 'cv2.error:' exception (OpenCV's internal C++ runtime error for bad arguments, assertion failures, or missing image files), you MUST return: {{\"type\": \"Unknown\"}}. cv2.error is an application-level fault, NOT an API version change.\n"
            f"- Do NOT categorize network connectivity failures or headless display rendering errors (like 'no display name and no $DISPLAY' or 'cannot connect to X server') as SystemLibError. These are Application Level.\n"
            f"- If you cannot determine a clear dependency/environmental constraint type, or it is genuinely unknown, return: {{\"type\": \"Unknown\"}}.\n"
            f"- Do not guess or hallucinate constraints for user code logic bugs.\n"
            f"Do not include any explanation or markdown formatting outside of the JSON block."
        )

        try:
            from langchain_core.messages import HumanMessage
            response = self._llm.invoke([HumanMessage(content=prompt)])
            raw = response.content if hasattr(response, 'content') else str(response)
            
            cleaned_raw = raw.strip()
            if cleaned_raw.startswith('```json'):
                cleaned_raw = cleaned_raw[7:]
            elif cleaned_raw.startswith('```'):
                cleaned_raw = cleaned_raw[3:]
            if cleaned_raw.endswith('```'):
                cleaned_raw = cleaned_raw[:-3]
            cleaned_raw = cleaned_raw.strip()

            data = json.loads(cleaned_raw)
            err_type = data.get('type', 'Unknown')
            
            if err_type == 'Unknown':
                return 'Unknown', None
                
            return err_type, data
            
        except Exception as e:
            if self.logging:
                print(f"  [OllamaHelper] analyze_error_log failed: {e}")
            return 'Unknown', None
