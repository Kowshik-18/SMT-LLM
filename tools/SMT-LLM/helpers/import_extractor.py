"""
Step 1: Import Extraction [NO LLM]

Method: Python AST parser + regex fallback
  - Parse with ast.parse() for valid Python 3
  - Regex scan for Python 2 / broken syntax
  - Filter standard library via sys.stdlib_module_names (Py3) + hardcoded Py2 set

Output: [dns, boto, flask, raven, ...]
Time:   < 10ms
"""
import ast
import re
import sys
import sysconfig
import importlib.util


class ImportExtractor:
    """Extract non-stdlib, third-party import names from a Python file."""

    # Hardcoded Python 2 stdlib set (superset – better to over-filter than import garbage)
    PY2_STDLIB = {
        '__builtin__', '__future__', 'abc', 'aifc', 'anydbm', 'argparse',
        'array', 'ast', 'asynchat', 'asyncio', 'asyncore', 'atexit',
        'audioop', 'base64', 'BaseHTTPServer', 'bdb', 'binascii', 'binhex',
        'bisect', 'builtins', 'bz2', 'calendar', 'cgi', 'cgitb', 'chunk',
        'cmath', 'cmd', 'code', 'codecs', 'codeop', 'collections',
        'colorsys', 'commands', 'compileall', 'ConfigParser', 'contextlib',
        'Cookie', 'cookielib', 'copy', 'copyreg', 'cPickle', 'cProfile',
        'cStringIO', 'csv', 'ctypes', 'curses', 'dataclasses', 'datetime',
        'dbm', 'decimal', 'difflib', 'dis', 'distutils', 'doctest',
        'dummy_thread', 'dummy_threading', 'email', 'encodings', 'enum',
        'errno', 'exceptions', 'fcntl', 'filecmp', 'fileinput', 'fnmatch',
        'fractions', 'ftplib', 'functools', 'gc', 'getopt', 'getpass',
        'gettext', 'glob', 'grp', 'gzip', 'hashlib', 'heapq', 'hmac',
        'hotshot', 'html', 'htmlentitydefs', 'HTMLParser', 'http', 'httplib',
        'imaplib', 'imghdr', 'imp', 'importlib', 'inspect', 'io',
        'itertools', 'json', 'keyword', 'lib2to3', 'linecache', 'locale',
        'logging', 'mailbox', 'marshal', 'math', 'mimetypes', 'mmap',
        'modulefinder', 'multiprocessing', 'netrc', 'nis', 'nntplib',
        'numbers', 'operator', 'optparse', 'os', 'ossaudiodev', 'parser',
        'pathlib', 'pdb', 'pickle', 'pickletools', 'pipes', 'pkgutil',
        'platform', 'plistlib', 'poplib', 'posix', 'pprint', 'profile',
        'pstats', 'pty', 'pwd', 'py_compile', 'pyclbr', 'pydoc',
        'Queue', 'queue', 'quopri', 'random', 're', 'readline',
        'rlcompleter', 'robotparser', 'runpy', 'sched', 'secrets',
        'select', 'selectors', 'shelve', 'shlex', 'shutil', 'signal',
        'SimpleHTTPServer', 'site', 'smtpd', 'smtplib', 'sndhdr',
        'socket', 'socketserver', 'SocketServer', 'sqlite3', 'sre',
        'ssl', 'stat', 'string', 'StringIO', 'stringprep', 'struct',
        'subprocess', 'sunau', 'symbol', 'symtable', 'sys', 'sysconfig',
        'syslog', 'tabnanny', 'tarfile', 'telnetlib', 'tempfile',
        'termios', 'test', 'textwrap', 'thread', 'threading', 'time',
        'timeit', 'Tkinter', 'tkinter', 'token', 'tokenize', 'trace',
        'traceback', 'types', 'typing', 'unicodedata', 'unittest',
        'urllib', 'urllib2', 'urlparse', 'UserDict', 'UserList',
        'UserString', 'uu', 'uuid', 'warnings', 'wave', 'weakref',
        'webbrowser', 'wsgiref', 'xdrlib', 'xml', 'xmlrpclib',
        'zipfile', 'zipimport', 'zlib', 'concurrent', 'contextlib',
        'contextvars', 'copy', 'copyreg', 'dataclasses', 'faulthandler',
        'fractions', 'graphlib', 'ipaddress', 'lzma', 'multiprocessing',
        'pathlib', 'pprint', 'secrets', 'selectors', 'statistics',
        'tracemalloc', 'typing', 'xmlrpc', 'zipapp', 'zoneinfo',
    }

    def __init__(self, logging=False):
        self.logging = logging
        # Python 3.10+ provides sys.stdlib_module_names
        self._py3_stdlib = getattr(sys, 'stdlib_module_names', set())

    # Well-known conventional aliases used in Python code WITHOUT an explicit import.
    # Maps alias prefix → top-level PyPI/import name.
    # Only high-confidence, unambiguous aliases are included to avoid false positives.
    _COMMON_ALIASES = {
        'np':  'numpy',         # import numpy as np
        'pd':  'pandas',        # import pandas as pd
        'plt': 'matplotlib',    # import matplotlib.pyplot as plt
        'sns': 'seaborn',       # import seaborn as sns
        'tf':  'tensorflow',    # import tensorflow as tf
        'nx':  'networkx',      # import networkx as nx
        'sp':  'scipy',         # import scipy as sp
        'sm':  'statsmodels',   # import statsmodels.api as sm
    }

    # Django project-local app sub-modules.
    _DJANGO_APP_SUBMODULES = frozenset({
        'models', 'views', 'urls', 'admin', 'serializers',
        'forms', 'tasks', 'signals', 'managers', 'migrations',
    })

    def extract_imports(self, file_path):
        """
        Extract all non-stdlib import names from a Python file.
        Returns a sorted list of unique import top-level names.
        """
        imports = set()
        source = ''   # initialised here so _alias_heuristic can always access it

        try:
            with open(file_path, 'r', encoding='utf-8', errors='replace') as f:
                source = f.read()

            # Primary: AST-based extraction.
            try:
                tree = ast.parse(source)
                # "certain": direct/non-submodule imports; "uncertain": only via from X.{django_submodule}.
                certain   = set()
                uncertain = set()

                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            top = alias.name.split('.')[0]
                            certain.add(top)
                    elif isinstance(node, ast.ImportFrom):
                        # level > 0 means relative import (local package), skip
                        if node.module and node.level == 0:
                            parts = node.module.split('.')
                            top   = parts[0]
                            # Handle obsolete `flask.ext` namespace.
                            if (len(parts) >= 3
                                    and parts[0] == 'flask'
                                    and parts[1] == 'ext'):
                                certain.add(f'flask-{parts[2]}')
                                certain.add('flask')  # base package still needed
                            elif (len(parts) == 2
                                    and parts[1] in self._DJANGO_APP_SUBMODULES):
                                if top not in certain:
                                    uncertain.add(top)
                            else:
                                certain.add(top)
                                uncertain.discard(top)

                imports.update(certain)
                if self.logging and (uncertain - certain):
                    print(f"  [ImportExtractor] Skipping likely-local app modules: "
                          f"{uncertain - certain}")

            except SyntaxError:
                # Fallback: regex for Python 2 / broken syntax
                if self.logging:
                    print("  [ImportExtractor] AST failed – using regex fallback")
                imports.update(self._regex_extract(source))

        except Exception as e:
            if self.logging:
                print(f"  [ImportExtractor] Error reading {file_path}: {e}")
            try:
                with open(file_path, 'r', encoding='utf-8', errors='replace') as f:
                    imports.update(self._regex_extract(f.read()))
            except Exception:
                pass

        # Alias heuristic: infer packages from common alias usage (e.g., np.).
        if source:
            imports.update(self._alias_heuristic(source, imports))

        return sorted(self._filter_stdlib(imports))

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _regex_extract(self, source):
        """Regex fallback: catches 'import X' and 'from X import Y' lines."""
        found = set()
        pattern = re.compile(r'^[ \t]*(?:import|from)\s+([\w]+)', re.MULTILINE)
        for m in pattern.finditer(source):
            found.add(m.group(1))
        return found

    def _filter_stdlib(self, imports):
        """Remove known standard-library module names."""
        result = set()
        py2_lower = {m.lower() for m in self.PY2_STDLIB}

        for module in imports:
            if not module or not module.strip():
                continue
            module = module.strip()

            if module.startswith('_'):
                continue
            if module in self._py3_stdlib:
                continue
            if module.lower() in py2_lower:
                continue
            if self._is_stdlib_runtime(module):
                continue

            result.add(module)

        return result

    def _is_stdlib_runtime(self, module_name):
        """Runtime stdlib check via importlib (Python 3 only)."""
        try:
            if module_name in sys.builtin_module_names:
                return True
            spec = importlib.util.find_spec(module_name)
            if spec is None or spec.origin is None:
                return False
            origin = spec.origin
            # site-packages / dist-packages are third-party, not stdlib
            if 'site-packages' in origin or 'dist-packages' in origin:
                return False
            std_lib_path = sysconfig.get_paths()['stdlib']
            return origin.startswith(std_lib_path)
        except Exception:
            return False

    def _alias_heuristic(self, source: str, already_found: set) -> set:
        """Detect usage of well-known alias prefixes (np., pd., plt., etc.)."""
        inferred = set()
        already_lower = {m.lower() for m in already_found}

        for alias, module in self._COMMON_ALIASES.items():
            if module.lower() in already_lower:
                continue
            # \b prevents matching longer prefixes (e.g. 'snp.' or 'pdx.')
            if re.search(rf'\b{re.escape(alias)}\.', source):
                inferred.add(module)
                if self.logging:
                    print(f"  [ImportExtractor] Alias heuristic: '{alias}.' usage → inferred '{module}'")

        return inferred
