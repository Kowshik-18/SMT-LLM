# Step 1: Import Extraction

## Overview

| Property | Value |
|----------|-------|
| **File** | `helpers/import_extractor.py` |
| **Class** | `ImportExtractor` |
| **LLM** | No |
| **Typical time** | < 10 ms |

## Objective

Identify every third-party Python import in a snippet, filtering out stdlib modules, Python builtins, and local project names so that only genuine PyPI package imports reach Step 3.

## Method

### 1. AST Parsing (primary path)

`extract_imports(file_path)` reads the file and calls `ast.parse(source)`. It then walks the AST looking for two node types:

- **`ast.Import`** (`import X`, `import X as Y`) — adds `X` (the top-level name) to the `certain` set.
- **`ast.ImportFrom`** (`from X import Y`, `from X.Y import Z`) with `level == 0` (absolute import) — adds the top-level name to `certain` or, for Django-app patterns, to `uncertain`.

### 2. Regex Fallback

If `ast.parse()` raises `SyntaxError` (e.g., Python 2 print-statement syntax), the extractor falls back to a line-level regex:

```
^[ \t]*(?:import|from)\s+([\w]+)
```

This captures the first identifier after `import` or `from` on each line, handling both `import X` and `from X import Y` in Python 2 or syntactically broken files.

### 3. Standard Library Filtering (`_filter_stdlib`)

After extraction, each candidate import name is tested against three filters (any match → excluded):

1. **`sys.stdlib_module_names`** — authoritative set of stdlib module names, available on Python 3.10+.
2. **`PY2_STDLIB`** — hardcoded set of ~200 Python 2 stdlib module names (case-insensitive match), covering modules like `urllib2`, `Tkinter`, `ConfigParser` that no longer exist in Python 3's stdlib set.
3. **`_is_stdlib_runtime(module_name)`** — runtime check via `importlib.util.find_spec()`. Returns `True` when the module resolves to a path inside the stdlib directory (from `sysconfig.get_paths()['stdlib']`) but not inside `site-packages` or `dist-packages`. Used to catch stdlib extensions that are not in `sys.stdlib_module_names`.

Names starting with `_` are also unconditionally excluded.

### 4. Django App Module Filter

The extractor distinguishes between local Django application modules and real third-party packages. A name is classified as a **local Django app** (and excluded) when *all* of the following are true:

1. Every import of that top-level name uses the two-part form `from X.{submodule} import Y`.
2. `{submodule}` is in the set `{models, views, urls, admin, serializers, forms, tasks, signals, managers, migrations}`.

If the name also appears in any direct `import X` statement, or in any import with more than two path components (`from X.Y.Z import …`), it is always included in the output.

**Example:**

```python
from accounts.models import User   # excluded — local Django app model
from accounts.utils import helper  # included — 'utils' not in the submodule set
import accounts                    # included — direct import overrides the uncertain bucket
```

## Data Flow

```
file_path
    │
    ├── ast.parse(source)
    │       ├── ast.Import nodes      → certain set
    │       └── ast.ImportFrom nodes  → certain / uncertain (Django filter)
    │                                        │
    │                                        └─ SyntaxError?
    │                                               │
    │                                               └── regex fallback
    │
    └── _filter_stdlib(certain ∪ uncertain_not_in_certain)
            ├── sys.stdlib_module_names
            ├── PY2_STDLIB (case-insensitive)
            └── importlib.util.find_spec() → stdlib path check
                    │
                    └── sorted list of third-party import names
```

## Output

```python
['flask', 'numpy', 'requests', 'cv2', ...]
```

A sorted list of unique top-level third-party import names, ready to be passed to Step 3 (`PackageMapper`).

## Design Notes

- **AST-first guarantees precision.** Only actual, executable `import` statements are captured — commented-out imports and string literals that look like imports are ignored. This prevents pipeline contamination from "hallucinated" or commented dependencies.
- **The Django filter avoids false positives** in Django projects where `from accounts.models import User` would otherwise appear to require a PyPI package called `accounts`.
- **The regex fallback preserves recall** for Python 2 codebases and files with syntax errors that would otherwise produce zero imports.
