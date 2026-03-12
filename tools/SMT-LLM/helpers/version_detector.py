"""
Step 2: Python Version Detection [NO LLM]

Method: AST analysis via vermin.
Returns candidate Python versions (e.g., ['2.7', '3.6']).
"""
import re

import vermin

class VersionDetector:
    """Detect candidate Python versions using AST analysis via vermin."""

    def __init__(self):
        self.DEFAULT_FALLBACKS = ['2.7', '3.6', '3.8', '3.9']

    def detect(self, file_path: str) -> list:
        """
        Analyse a Python file natively using vermin and return a ranked list
        of candidate Python versions to try.

        Returns:
            list[str] – e.g. ['2.7'], ['3.6', '3.8', '3.9'], etc.
        """
        try:
            with open(file_path, 'r', encoding='utf-8', errors='replace') as f:
                source = f.read()

            # Heuristic: flask.ext.* imports imply Python 2.
            if re.search(r'\bflask\.ext\.', source):
                return ['2.7']

            # Heuristic: explicit python3 shebang skips Python 2 entirely.
            _has_py3_shebang = bool(re.match(r'^#!.*\bpython3', source[:200]))

            # Vermin returns [py2, py3].
            results = vermin.detect(source)
            if not results or len(results) != 2:
                if _has_py3_shebang:
                    return ['3.6', '3.8', '3.9']
                return self.DEFAULT_FALLBACKS

            py2_res, py3_res = results

            if py3_res is None and py2_res is not None:
                # Vermin thinks Python 2 only, but shebang says python3.
                if _has_py3_shebang:
                    return ['3.6', '3.8', '3.9']
                return ['2.7']

            if py3_res is not None:
                major = 3
                minor = 0
                if isinstance(py3_res, tuple) and len(py3_res) == 2:
                    major, minor = py3_res

                # Python 3-only (vermin) or python3 shebang.
                if py2_res is None or _has_py3_shebang:
                    if major == 3 and minor >= 8:
                        return ['3.8', '3.9']
                    return ['3.6', '3.8', '3.9']

                if major == 3 and minor >= 8:
                    return ['2.7', '3.8', '3.9']
                elif major == 3 and minor >= 6:
                    return ['2.7', '3.6', '3.8', '3.9']
                else:
                    # py3 min < 3.6 + py2 compatible — likely old/ambiguous code; try 2.7 first
                    return ['2.7', '3.6', '3.8', '3.9']

        except Exception as e:
            print(f"[VersionDetector] Error running vermin API: {e}")
        except BaseException as e:
            # Vermin's InvalidVersionException does not subclass Exception
            if "vermin" in str(type(e)):
                print(f"[VersionDetector] Vermin internal error: {e}")
            else:
                raise e

        return self.DEFAULT_FALLBACKS


