"""
Step 3: Import → Package Name Mapping [LLM last resort only]

Method: 5-tier resolution (first match wins):
  1. Micro-collision table (hardcoded)
  2. Disk cache
  3. PyPI HEAD check (exact case, lower, cap)
  4. Variant patterns
  5. LLM fallback
"""
from __future__ import annotations

import json
import os
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .ollama_helper import OllamaHelper


class PackageMapper:
    """Map Python import names to their installable PyPI package names."""

    # Hardcoded unambiguous mappings checked before any network call.
    _COLLISION_TABLE = {
        # Computer Vision / Image Processing
        'cv2':          'opencv-python',        # OpenCV Python bindings
        'PIL':          'Pillow',               # Python Imaging Library fork
        'skimage':      'scikit-image',         # Image processing algorithms

        # Machine Learning
        'sklearn':      'scikit-learn',         # ML library (sklearn not on PyPI)
        'skfuzzy':      'scikit-fuzzy',         # Fuzzy logic toolkit

        # Data / Serialization
        'yaml':         'PyYAML',               # yaml on PyPI is an unrelated package
        'bs4':          'beautifulsoup4',        # HTML/XML parser
        'docx':         'python-docx',          # MS Word .docx files
        'pptx':         'python-pptx',          # MS PowerPoint .pptx files

        # Cryptography / Security
        'Crypto':       'pycryptodome',         # Replaces deprecated PyCrypto
        'OpenSSL':      'pyopenssl',            # OpenSSL bindings
        'nacl':         'PyNaCl',               # libsodium/NaCl bindings
        'jwt':          'PyJWT',                # jwt on PyPI is an unrelated package
        'jose':         'python-jose',          # jose on PyPI is unrelated; python-jose provides 'from jose import ...'

        # Networking / Protocols
        'dns':          'dnspython',            # dns on PyPI is an unrelated package
        'serial':       'pyserial',             # Serial port communication
        'usb':          'pyusb',                # USB access
        'zmq':          'pyzmq',                # ZeroMQ messaging
        'grpc':         'grpcio',               # gRPC framework
        'ldap':         'python-ldap',          # LDAP client
        'dbus':         'dbus-python',          # D-Bus IPC bindings
        'nmap':         'python-nmap',          # Nmap port scanner interface
        'ntlm':         'python-ntlm3',         # NTLM authentication

        # Database Drivers
        'MySQLdb':      'mysqlclient',          # MySQL C-extension client
        'memcache':     'python-memcached',     # Memcached client

        # System / OS Integration
        'daemon':       'python-daemon',        # daemon on PyPI is an unrelated package
        'magic':        'python-magic',         # libmagic file-type detection
        'gi':           'PyGObject',            # GLib/GTK GObject introspection
        'wx':           'wxPython',             # wxWidgets GUI toolkit

        # Utilities
        'dateutil':     'python-dateutil',      # dateutil not on PyPI directly
        'dotenv':       'python-dotenv',        # dotenv on PyPI is an unrelated package
        'git':          'gitpython',            # git on PyPI is an unrelated package
        'attr':         'attrs',                # attr on PyPI is an unrelated package

        # Messaging / Protocols
        'xmpp':         'xmpppy',              # py{name} variant finds pyxmpp (wrong); xmpppy provides import xmpp
        'telegram':     'python-telegram-bot',  # Telegram Bot API

        # Build / Code Analysis
        'antlr4':       'antlr4-python3-runtime',  # ANTLR4 Python runtime
    }

    # Lowercase shadow table for case-insensitive matching at zero extra cost.
    _COLLISION_TABLE_LOWER = {k.lower(): v for k, v in _COLLISION_TABLE.items()}

    # Generic name-variant patterns (e.g. {name}-lxml).
    _VARIANT_PATTERNS = [
        # Suffix patterns first (less likely to collide).
        '{name}-lxml',
        '{name}-web',
        '{name}-core',
        '{name}-lib',
        '{name}-api',
        '{name}-client',
        '{name}-python',
        '{name}-py',
        '{name}2',
        '{name}3',
        # Prefix patterns last — can match unrelated packages.
        'python-{name}',
        'python-{name}2',
        'py{name}',
    ]

    def __init__(self, ollama_helper: OllamaHelper | None = None, logging: bool = False):
        self.ollama_helper = ollama_helper
        self.logging = logging

        self._pypi_cache = {}   # { name_str : bool }
        self._llm_cache  = {}   # persisted import→package mappings

        self._cache_file = os.path.join(
            os.path.dirname(__file__), 'ref_files', 'pypi_mapping_cache.json'
        )
        self._load_disk_cache()

        # Built-in or local imports to ignore immediately
        self._skip_list = {
            'core', 'utils', 'config', 'tests', 'settings', '__future__', 'db',
            'api', 'app', 'models', 'views', 'controllers', 'base', 'constants'
        }

    # ------------------------------------------------------------------
    # Cache management
    # ------------------------------------------------------------------

    def _load_disk_cache(self):
        try:
            if not os.path.exists(self._cache_file):
                return
            with open(self._cache_file) as f:
                data = json.load(f)
            self._llm_cache.update(data)
            if self.logging:
                print(f"  [PackageMapper] Disk cache loaded: {len(self._llm_cache)} mapped imports")
        except Exception as e:
            if self.logging:
                print(f"  [PackageMapper] Could not load disk cache: {e}")

    def _save_disk_cache(self):
        try:
            os.makedirs(os.path.dirname(self._cache_file), exist_ok=True)
            temp_file = f"{self._cache_file}.{os.getpid()}.tmp"
            with open(temp_file, 'w') as f:
                json.dump(self._llm_cache, f, indent=4)
            os.replace(temp_file, self._cache_file)
        except Exception as e:
            if self.logging:
                print(f"  [PackageMapper] Could not save disk cache: {e}")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def map_packages(self, imports):
        """
        Map a list of import names to installable PyPI package names.

        Returns:
            dict { import_name: package_name }
        """
        result = {}
        tier2_candidates = []

        for imp in imports:
            if not imp or not imp.strip():
                continue
            imp = imp.strip()

            if imp in self._skip_list:
                continue

            # Tier 0: Micro-collision table.
            if imp in self._COLLISION_TABLE:
                result[imp] = self._COLLISION_TABLE[imp]
                continue
            if imp.lower() in self._COLLISION_TABLE_LOWER:
                result[imp] = self._COLLISION_TABLE_LOWER[imp.lower()]
                continue

            # Tier 1: Check LLM local cache.
            if imp in self._llm_cache:
                result[imp] = self._llm_cache[imp]
                continue
            if imp.lower() in self._llm_cache:
                result[imp] = self._llm_cache[imp.lower()]
                continue

            # Queue for Tier 2 + 3 (PyPI / LLM fallback checks)
            tier2_candidates.append(imp)

        # Tier 2 + 3: parallel LLM and PyPI fallback checks.
        if tier2_candidates:
            pypi_results = self._check_pypi_parallel(tier2_candidates)
            new_llm_cache_items = False
            for imp, pkg in pypi_results.items():
                if pkg:
                    result[imp] = pkg
                    if imp not in self._llm_cache and pkg.lower() != imp.lower():
                        self._llm_cache[imp] = pkg
                        new_llm_cache_items = True
                elif self.logging:
                    print(f"  [PackageMapper] '{imp}' not found on PyPI/LLM – skipping")

            if new_llm_cache_items:
                self._save_disk_cache()

        return result

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _check_pypi_parallel(self, imports):
        """Run PyPI HEAD checks in parallel (Tier 2 + 3)."""
        results = {}

        def check_one(imp):
            # Tier 2: exact case, lowercase, capitalized PyPI tests.
            if self._pypi_exists(imp):
                return imp, imp
            lower = imp.lower()
            if lower != imp and self._pypi_exists(lower):
                return imp, lower
            cap = imp.capitalize()
            if cap != imp and self._pypi_exists(cap):
                return imp, cap

            # Tier 2.5: Generic name-variant patterns (deterministic, no LLM).
            base = imp.lower().replace('_', '-').replace('.', '-')
            for pattern in self._VARIANT_PATTERNS:
                candidate = pattern.format(name=base)
                if candidate.lower() == base:
                    continue
                if self._pypi_exists(candidate):
                    if self.logging:
                        print(f"  [PackageMapper] Variant '{imp}' → '{candidate}'")
                    return imp, candidate

            # Tier 3: LLM fallback.
            if self.ollama_helper is not None:
                pkg = self.ollama_helper.identify_package_for_import(imp)
                if pkg and self._pypi_exists(pkg):
                    if self.logging:
                        print(f"  [PackageMapper] LLM mapped '{imp}' -> '{pkg}'")
                    return imp, pkg

            # Not found anywhere → local or unknown module
            return imp, None

        max_workers = min(10, max(1, len(imports)))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(check_one, imp): imp for imp in imports}
            for future in as_completed(futures):
                try:
                    imp, pkg = future.result()
                    results[imp] = pkg
                except Exception:
                    imp = futures[future]
                    results[imp] = None

        return results

    def find_replacement_package(
        self,
        import_name: str,
        failed_pkg_name: str,
        python_version: str = '3.8',
    ) -> str | None:
        """
        Find replacement for dead/renamed PyPI package.
        Uses variant patterns then LLM fallback, persisting results.
        """
        base      = failed_pkg_name.lower().replace('_', '-')
        cache_key = f'_repl:{base}'  # prefix avoids collision with normal entries
        if cache_key in self._llm_cache:
            cached = self._llm_cache[cache_key]
            if self.logging:
                print(f"  [PackageMapper] Replacement cache hit: '{failed_pkg_name}' → '{cached}'")
            return cached or None   # None stored as '' means "no replacement"

        # ── Tier A: deterministic variant search ────────────────────────
        result = None
        for pattern in self._VARIANT_PATTERNS:
            candidate = pattern.format(name=base)
            if candidate.lower() == base:
                continue
            if self._pypi_exists(candidate):
                if self.logging:
                    print(f"  [PackageMapper] Variant found: "
                          f"'{failed_pkg_name}' → '{candidate}' (pattern '{pattern}')")
                result = candidate
                break

        # ── Tier B: LLM fallback ────────────────────────────────────────
        if result is None and self.ollama_helper:
            replacement = self.ollama_helper.suggest_replacement_package(
                import_name, failed_pkg_name, python_version,
            )
            if replacement and self._pypi_exists(replacement):
                if self.logging:
                    print(f"  [PackageMapper] LLM replacement: "
                          f"'{failed_pkg_name}' → '{replacement}'")
                result = replacement

        # Persist outcome.
        self._llm_cache[cache_key] = result or ''
        self._save_disk_cache()
        return result

    def get_binary_variant(self, name):
        """Return '{name}-binary' if it exists on PyPI, else None."""
        candidate = f"{name}-binary"
        if self._pypi_exists(candidate):
            return candidate
        return None

    def _pypi_exists(self, name):
        """Check PyPI for a package name (cached HTTP HEAD request)."""
        if name in self._pypi_cache:
            return self._pypi_cache[name]
        try:
            resp = requests.head(
                f"https://pypi.org/pypi/{name}/json",
                timeout=5,
                allow_redirects=True,
            )
            exists = (resp.status_code == 200)
        except Exception:
            exists = False
        self._pypi_cache[name] = exists
        return exists
