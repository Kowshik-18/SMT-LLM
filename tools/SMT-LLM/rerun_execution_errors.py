"""
rerun_execution_errors.py
Re-runs SMT-LLM for every row in the results CSV whose result is
"ExecutionError" and updates those rows (file, result, python_modules,
duration, passed) in-place.  Progress is saved after each gist so a
partial run can be safely interrupted.

Usage:
  python rerun_execution_errors.py \\
      -c results/smt-llm-results.csv \\
      -d /path/to/hard-gists \\
      [-b http://localhost:11434] [-m gemma2] [-l 5] [-w 1]

Options:
  -c / --csv      Path to the existing smt-llm-results.csv  (required)
  -d / --dir      Path to the hard-gists directory           (required)
  -b / --base     Ollama base URL  (default: http://localhost:11434)
  -m / --model    Ollama model     (default: gemma2)
  -l / --loop     Max build/fix loops per snippet  (default: 5)
  -w / --workers  Parallel worker processes        (default: 1)
"""
import argparse
import csv
import os
import sys
import time

# ---------------------------------------------------------------------------
# Make run_batch (and therefore test_executor) importable
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from run_batch import _process_one   # noqa: E402  (import after path tweak)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _load_csv(csv_path: str):
    """Return (fieldnames, rows) where rows is a list of dicts."""
    with open(csv_path, 'r', newline='', encoding='utf-8') as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)
    return fieldnames, rows


def _save_csv(csv_path: str, fieldnames: list, rows: list):
    """Overwrite *csv_path* with the current rows list."""
    with open(csv_path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
        f.flush()


def _apply_result(row: dict, result: dict):
    """Patch the mutable *row* dict with fresh SMT-LLM output."""
    modules     = result.get('python_modules', []) or []
    modules_str = ';'.join(str(m) for m in modules if m)
    log_file    = result.get('log_file') or ''
    file_col    = os.path.basename(log_file) if log_file else ''

    row['file']           = file_col
    row['result']         = result.get('result', 'Unknown')
    row['python_modules'] = modules_str
    row['duration']       = result.get('duration', 0.0)
    row['passed']         = result.get('passed', False)


# ---------------------------------------------------------------------------
# Core logic
# ---------------------------------------------------------------------------

def rerun_execution_errors(
    csv_path:  str,
    gists_dir: str,
    ollama_url: str,
    model:     str,
    max_loops: int,
    workers:   int = 1,
):
    fieldnames, rows = _load_csv(csv_path)

    # Collect (list-index, row) pairs for all ExecutionError entries
    targets = [
        (i, row) for i, row in enumerate(rows)
        if row.get('result', '').strip() == 'ModuleNotFound'
    ]

    if not targets:
        print("No 'ModuleNotFound' rows found — nothing to do.")
        return

    total = len(targets)
    print(f"Found {total} 'ModuleNotFound' row(s) to re-process.")
    print(f"CSV   : {csv_path}")
    print(f"Gists : {gists_dir}")
    print(f"Workers: {workers}")

    if workers == 1:
        # ── Sequential ──────────────────────────────────────────────────────
        for count, (idx, row) in enumerate(targets, 1):
            name         = row.get('name', '')
            snippet_path = os.path.join(gists_dir, name, 'snippet.py')

            if not os.path.exists(snippet_path):
                print(f"\n[{count}/{total}] {name} → snippet.py not found, skipping")
                continue

            print(f"\n[{count}/{total}] {name}")
            result = _process_one((snippet_path, ollama_url, model, max_loops, True))
            _apply_result(row, result)
            print(f"  → {row['result']}  ({row['duration']}s)  passed={row['passed']}")

            # Save after every gist so a crash loses at most one result
            _save_csv(csv_path, fieldnames, rows)

    else:
        # ── Parallel ─────────────────────────────────────────────────────────
        from concurrent.futures import ProcessPoolExecutor, wait, FIRST_COMPLETED

        PER_TASK_TIMEOUT = 3660.0   # 61 min hard cap
        POLL_INTERVAL    = 20.0

        # Build work list, skipping missing snippets up-front
        work = []
        for idx, row in targets:
            name         = row.get('name', '')
            snippet_path = os.path.join(gists_dir, name, 'snippet.py')
            if not os.path.exists(snippet_path):
                print(f"  {name} → snippet.py not found, skipping")
            else:
                work.append((idx, row, snippet_path))

        args_list  = [(sp, ollama_url, model, max_loops) for _, _, sp in work]
        index_map  = {sp: (i, row) for (i, row, sp) in work}   # path → (list-idx, row)
        done_count = 0

        pool = ProcessPoolExecutor(max_workers=workers)
        try:
            future_to_path  = {}
            future_submit_t = {}
            for args in args_list:
                f = pool.submit(_process_one, args)
                future_to_path[f]  = args[0]
                future_submit_t[f] = time.time()

            remaining = set(future_to_path.keys())

            while remaining:
                done_set, remaining = wait(
                    remaining,
                    timeout=POLL_INTERVAL,
                    return_when=FIRST_COMPLETED,
                )

                for future in done_set:
                    path       = future_to_path[future]
                    idx, row   = index_map[path]
                    done_count += 1
                    try:
                        result = future.result()
                    except Exception as exc:
                        result = {
                            'result': 'PipelineError',
                            'passed': False,
                            'duration': 0.0,
                            'python_modules': [],
                            'log_file': None,
                            'error': str(exc),
                        }
                    _apply_result(row, result)
                    print(f"[{done_count}/{total}] {row['name']} → "
                          f"{row['result']}  ({row['duration']}s)  passed={row['passed']}")
                    # Persist after each completed future
                    _save_csv(csv_path, fieldnames, rows)

                # Hard wall-clock timeout for stuck workers
                now   = time.time()
                stuck = [f for f in remaining
                         if (now - future_submit_t[f]) > PER_TASK_TIMEOUT]
                for future in stuck:
                    path       = future_to_path[future]
                    idx, row   = index_map[path]
                    done_count += 1
                    elapsed    = round(now - future_submit_t[future], 1)
                    print(f"[{done_count}/{total}] {row['name']} → "
                          f"Hard timeout ({elapsed}s) — abandoning worker")
                    result = {
                        'result': 'Timeout', 'passed': False,
                        'duration': elapsed, 'python_modules': [],
                        'log_file': None,
                    }
                    _apply_result(row, result)
                    _save_csv(csv_path, fieldnames, rows)
                    remaining.discard(future)
                    future.cancel()

                if remaining and not done_set:
                    now2 = time.time()
                    info = [
                        f"{index_map[f][1].get('name', '?')} ({round(now2 - future_submit_t[f])}s)"
                        for f in list(remaining)[:4]
                    ]
                    print(f"  [heartbeat] {len(remaining)} task(s) still running: "
                          f"{', '.join(info)}")

        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    print(f"\nDone.  Updated CSV saved to: {csv_path}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    p = argparse.ArgumentParser(
        description='Re-run SMT-LLM for ExecutionError rows and update the CSV in-place'
    )
    p.add_argument('-c', '--csv',     required=True,
                   help='Path to smt-llm-results.csv')
    p.add_argument('-d', '--dir',     required=True,
                   help='Path to the hard-gists directory')
    p.add_argument('-b', '--base',    default='http://localhost:11434',
                   help='Ollama base URL  (default: http://localhost:11434)')
    p.add_argument('-m', '--model',   default='gemma2',
                   help='Ollama model name  (default: gemma2)')
    p.add_argument('-l', '--loop',    type=int, default=5,
                   help='Max Docker build/fix iterations per snippet  (default: 5)')
    p.add_argument('-w', '--workers', type=int, default=1,
                   help='Parallel worker processes  (default: 1, sequential)')
    args = p.parse_args()

    if not os.path.isfile(args.csv):
        print(f"Error: CSV not found: {args.csv}")
        sys.exit(1)
    if not os.path.isdir(args.dir):
        print(f"Error: hard-gists directory not found: {args.dir}")
        sys.exit(1)

    rerun_execution_errors(
        csv_path  = args.csv,
        gists_dir = args.dir,
        ollama_url = args.base,
        model     = args.model,
        max_loops = args.loop,
        workers   = args.workers,
    )


if __name__ == '__main__':
    main()
