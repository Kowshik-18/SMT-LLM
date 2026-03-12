"""
SMT-LLM Batch Runner
Processes all snippet.py files in a hard-gists directory and writes
results to a CSV file matching the ReadPy output format.

CSV columns:
  id, name, result, duration, python_modules, total_modules, passed

Usage:
  python run_batch.py -d /path/to/hard-gists -o results/smt-llm-results.csv [options]

Options:
  -d / --dir       Directory containing per-gist sub-folders (required)
  -o / --output    Output CSV path  (default: results/smt-llm-results.csv)
  -b / --base      Ollama URL       (default: http://localhost:11434)
  -m / --model     Ollama model     (default: gemma2)
  -l / --loop      Max build loops  (default: 5)
  -w / --workers   Parallel workers (default: 1, sequential)
  --limit N        Process only first N snippets (testing)
  --resume PATH    Resume from an existing CSV (skip already-processed rows)
"""
import argparse
import csv
import os
import sys
import time


# ---------------------------------------------------------------------------
# Worker function (must be module-level for multiprocessing pickling)
# ---------------------------------------------------------------------------

def _process_one(args_tuple):
    """
    Process a single snippet file.  Designed to run in a subprocess.

    Args:
        args_tuple: (snippet_path, ollama_url, model, max_loops[, logging])
    """
    snippet_path = args_tuple[0]
    ollama_url   = args_tuple[1]
    model        = args_tuple[2]
    max_loops    = args_tuple[3]
    verbose      = args_tuple[4] if len(args_tuple) > 4 else False
    try:
        from test_executor import SMTLLMExecutor
        executor = SMTLLMExecutor(
            ollama_url = ollama_url,
            model      = model,
            logging    = verbose,
            max_loops  = max_loops,
        )
        return executor.process_file(snippet_path)
    except Exception as exc:
        return {
            'file':           snippet_path,
            'python_version': 'unknown',
            'python_modules': [],
            'result':         'PipelineError',
            'passed':         False,
            'duration':       0.0,
            'log_file':       None,
            'error':          str(exc),
        }


# ---------------------------------------------------------------------------
# Batch runner
# ---------------------------------------------------------------------------

def find_snippets(gists_dir: str) -> list:
    """
    Walk *gists_dir* and collect (gist_name, snippet_path) pairs,
    sorted alphabetically.
    """
    snippets = []
    try:
        for entry in sorted(os.scandir(gists_dir), key=lambda e: e.name):
            if entry.is_dir():
                p = os.path.join(entry.path, 'snippet.py')
                if os.path.exists(p):
                    snippets.append((entry.name, p))
    except Exception as e:
        print(f"Error scanning {gists_dir}: {e}")
    return snippets


def load_already_processed(csv_path: str) -> set:
    """Return the set of gist names already present in *csv_path*."""
    done = set()
    if not os.path.exists(csv_path):
        return done
    try:
        with open(csv_path, 'r', newline='') as f:
            reader = csv.DictReader(f)
            for row in reader:
                done.add(row.get('name', ''))
    except Exception:
        pass
    return done


def run_batch(
    gists_dir:       str,
    output_csv:      str,
    ollama_url:      str,
    model:           str,
    max_loops:       int,
    workers:         int  = 1,
    limit:           int  = None,
    resume_csv:      str  = None,
):
    """
    Main batch processing function.

    Walks *gists_dir*, optionally skips already-processed entries,
    processes each snippet, and writes results to *output_csv*.
    """
    snippets = find_snippets(gists_dir)
    if limit:
        snippets = snippets[:limit]

    # Resume support: skip already-done gists
    already_done = set()
    if resume_csv and os.path.exists(resume_csv):
        already_done = load_already_processed(resume_csv)
        output_csv = resume_csv   # Append to the same file
    elif resume_csv:
        already_done = load_already_processed(output_csv)

    pending = [(name, path) for name, path in snippets if name not in already_done]

    print(f"[run_batch] Found   : {len(snippets)} snippets")
    print(f"[run_batch] Pending : {len(pending)}  (skipping {len(already_done)} already done)")
    print(f"[run_batch] Output  : {output_csv}")
    print(f"[run_batch] Workers : {workers}")

    # Ensure output directory exists
    os.makedirs(os.path.dirname(os.path.abspath(output_csv)), exist_ok=True)

    # Open in append mode if resuming, write mode otherwise
    write_mode = 'a' if already_done else 'w'
    with open(output_csv, write_mode, newline='') as csvfile:
        writer = csv.writer(csvfile)

        # Write header only when starting fresh
        if write_mode == 'w':
            writer.writerow(['id', 'name', 'file', 'result', 'python_modules',
                             'duration', 'passed'])

        total   = len(pending)
        done    = len(already_done)

        if workers == 1:
            # ── Sequential (direct call – full stdout visible) ───────────
            for name, snippet_path in pending:
                done += 1
                print(f"\n[{done}/{done + total - 1}] {name}")
                result = _process_one(
                    (snippet_path, ollama_url, model, max_loops, True)
                )
                _write_row(writer, csvfile, done, name, result)
                print(f"  → {result['result']}  ({result['duration']}s)")
        else:
            # ── Parallel ────────────────────────────────────────────────
            # Use concurrent.futures.wait() polling loop to detect timeout
            # without blocking the main thread.
            from concurrent.futures import ProcessPoolExecutor, wait, FIRST_COMPLETED

            # Per-task hard deadline: 61 minutes (60-min internal cap + 60 s buffer).
            PER_TASK_TIMEOUT = 3660.0
            # How often (seconds) to poll for completions and print a heartbeat.
            POLL_INTERVAL    = 20.0

            args_list = [
                (path, ollama_url, model, max_loops)
                for _, path in pending
            ]
            name_map  = {path: name for name, path in pending}
            row_index = done

            pool = ProcessPoolExecutor(max_workers=workers)
            try:
                # Submit tasks and track submission time for timeout detection
                future_to_path  = {}
                future_submit_t = {}
                for args in args_list:
                    f = pool.submit(_process_one, args)
                    future_to_path[f]  = args[0]
                    future_submit_t[f] = time.time()

                remaining = set(future_to_path.keys())

                while remaining:
                    # Block until the FIRST future completes, or POLL_INTERVAL
                    # seconds elapse — whichever comes first.
                    done_set, remaining = wait(
                        remaining,
                        timeout=POLL_INTERVAL,
                        return_when=FIRST_COMPLETED,
                    )

                    # ── Completed futures ────────────────────────────────
                    for future in done_set:
                        path = future_to_path[future]
                        name = name_map[path]
                        row_index += 1
                        try:
                            result = future.result()
                        except Exception as exc:
                            result = {
                                'file':           path,
                                'python_version': 'unknown',
                                'python_modules': [],
                                'result':         'PipelineError',
                                'passed':         False,
                                'duration':       0.0,
                                'log_file':       None,
                                'error':          str(exc),
                            }
                        _write_row(writer, csvfile, row_index, name, result)
                        print(f"[{row_index}/{done + total}] {name} → "
                              f"{result['result']}  ({result['duration']}s)")

                    # ── Per-task wall-clock timeout detection ─────────────
                    # Handle stuck tasks exceeding PER_TASK_TIMEOUT
                    now = time.time()
                    stuck = [
                        f for f in remaining
                        if (now - future_submit_t[f]) > PER_TASK_TIMEOUT
                    ]
                    for future in stuck:
                        path = future_to_path[future]
                        name = name_map[path]
                        row_index += 1
                        elapsed = round(now - future_submit_t[future], 1)
                        print(f"[{row_index}/{done + total}] {name} → "
                              f"Hard timeout ({elapsed}s) — abandoning worker, moving on")
                        _write_row(writer, csvfile, row_index, name, {
                            'file':           path,
                            'python_version': 'unknown',
                            'python_modules': [],
                            'result':         'Timeout',
                            'passed':         False,
                            'duration':       elapsed,
                            'log_file':       None,
                        })
                        remaining.discard(future)
                        future.cancel()   # no-op for running; cleans queued tasks

                    # ── Heartbeat: show what is still running ─────────────
                    if remaining and not done_set:
                        now2 = time.time()
                        running_info = [
                            f"{name_map[f_]} ({round(now2 - future_submit_t[f_])}s)"
                            for f_ in list(remaining)[:4]   # show up to 4
                        ]
                        print(f"  [heartbeat] {len(remaining)} task(s) still running: "
                              f"{', '.join(running_info)}")

            finally:
                # Abandon pool daemon threads; reaped on process exit
                pool.shutdown(wait=False, cancel_futures=True)

    print(f"\n[run_batch] Complete.  Results saved to: {output_csv}")


# ---------------------------------------------------------------------------
# CSV row helper
# ---------------------------------------------------------------------------

def _write_row(writer, csvfile, idx: int, name: str, result: dict):
    """Write one CSV row and flush to disk immediately."""
    modules      = result.get('python_modules', []) or []
    modules_list = [str(m) for m in modules if m]
    modules_str  = ';'.join(modules_list)

    # 'file' column matches PLLM format: basename of the output YAML log
    log_file = result.get('log_file') or ''
    file_col = os.path.basename(log_file) if log_file else ''

    writer.writerow([
        idx,
        name,
        file_col,
        result.get('result', 'Unknown'),
        modules_str,
        result.get('duration', 0.0),
        result.get('passed', False),
    ])
    csvfile.flush()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def process_args():
    p = argparse.ArgumentParser(
        description='SMT-LLM Batch Runner – processes hard-gists and generates CSV'
    )
    p.add_argument('-d', '--dir',     required=True,
                   help="Path to hard-gists directory")
    p.add_argument('-o', '--output',  default='results/smt-llm-results.csv',
                   help="Output CSV path (default: results/smt-llm-results.csv)")
    p.add_argument('-b', '--base',    default='http://localhost:11434',
                   help="Ollama base URL")
    p.add_argument('-m', '--model',   default='gemma2',
                   help="Ollama model name (default: gemma2)")
    p.add_argument('-l', '--loop',    type=int, default=5,
                   help="Max Docker build/fix iterations per snippet (default: 5)")
    p.add_argument('-w', '--workers', type=int, default=1,
                   help="Parallel workers (default: 1)")
    p.add_argument('--limit',         type=int, default=None,
                   help="Process only first N snippets (for testing)")
    p.add_argument('--resume',        type=str, default=None,
                   help="Path to an existing CSV to resume from (skips already-done rows)")
    return p.parse_args()


def main():
    args = process_args()

    if not os.path.isdir(args.dir):
        print(f"Error: directory not found: {args.dir}")
        sys.exit(1)

    run_batch(
        gists_dir  = args.dir,
        output_csv = args.output,
        ollama_url = args.base,
        model      = args.model,
        max_loops  = args.loop,
        workers    = args.workers,
        limit      = args.limit,
        resume_csv = args.resume,
    )


if __name__ == "__main__":
    main()
