# SMT-LLM: Dependency Resolution Pipeline

## Pre-installation

### 1. Docker
Docker Desktop (or Docker Engine) must be installed and running.

### 2. Ollama (LLM backend)
SMT-LLM uses Ollama for LLM-assisted steps (package mapping, error handling).

```bash
# Install Ollama: https://ollama.com/download
# Pull the default model
ollama pull gemma2
```

### 3. Build the SMT-LLM container
From the `tools/SMT-LLM/` directory:

```bash
./build.sh
```

This builds the `smt-llm:latest` Docker image with all Python dependencies pre-installed:
- `z3-solver` (SMT constraint solving)
- `packaging` (version specifier parsing)
- `ollama` (LLM client)
- `pyyaml`, `requests`, `docker`, `pypi-json`, `vermin`, etc.

### 4. (Alternative) Docker Compose
```bash
docker compose up -d
```
This starts both the `smt-llm` container and an `ollama` service on the same network.

---

## Running a Single Gist

### Option A: Directly inside the container

```bash
docker run -it --rm \
  -v /var/run/docker.sock:/var/run/docker.sock:rw \
  -v $(pwd)/../../hard-gists:/gists:rw \
  smt-llm:latest bash
```

Then inside the container:

```bash
python test_executor.py -f /gists/<gist_id>/snippet.py -m gemma2 -l 5 -v
```

### Option B: One-shot command

```bash
docker run -it --rm \
  -v /var/run/docker.sock:/var/run/docker.sock:rw \
  -v $(pwd)/../../hard-gists:/gists:rw \
  smt-llm:latest bash -c \
  "python test_executor.py -f /gists/<gist_id>/snippet.py -m gemma2 -l 5"
```

### Single gist CLI options

| Flag | Description | Default |
|------|-------------|---------|
| `-f` / `--file` | Path to the snippet `.py` file (required) | — |
| `-b` / `--base` | Ollama base URL | `http://localhost:11434` |
| `-m` / `--model` | Ollama model name | `gemma2` |
| `-l` / `--loop` | Max Docker build-fix iterations | `7` |
| `-v` / `--verbose` | Enable verbose logging | off |

---

## Running All Gists (Batch)

```bash
docker run -it --rm \
  -v /var/run/docker.sock:/var/run/docker.sock:rw \
  -v $(pwd)/../../hard-gists:/gists:rw \
  -v $(pwd)/results:/app/results:rw \
  smt-llm:latest bash -c \
  "python run_batch.py -d /gists -o results/smt-llm-results.csv"
```

### Batch CLI options

| Flag | Description | Default |
|------|-------------|---------|
| `-d` / `--dir` | Path to the hard-gists directory (required) | — |
| `-o` / `--output` | Output CSV path | `results/smt-llm-results.csv` |
| `-b` / `--base` | Ollama base URL | `http://localhost:11434` |
| `-m` / `--model` | Ollama model name | `gemma2` |
| `-l` / `--loop` | Max Docker build-fix iterations per snippet | `5` |
| `-w` / `--workers` | Parallel workers (1 = sequential) | `1` |
| `--limit N` | Process only first N snippets (for testing) | all |
| `--resume PATH` | Resume from an existing CSV (skips already-done rows) | — |

---

## Where Results Are Saved

### Batch results
- **CSV**: `tools/SMT-LLM/results/smt-llm-results.csv`
  - Columns: `id`, `name`, `file`, `result`, `python_modules`, `duration`, `passed`

### Per-gist output
Each gist run produces a YAML log file in the gist's own directory:
- **Path**: `hard-gists/<gist_id>/output_data_<python_version>.yml`
- **Contents**: result status, duration, resolved Python version, module list, and error details (if any)

### Per-gist Dockerfile
A temporary Dockerfile is generated in the gist directory during the build step:
- **Path**: `hard-gists/<gist_id>/Dockerfile-smt-<python_version>`

---

## Pipeline Steps (per snippet)

1. **Python Version Detection** — Infers candidate Python versions from syntax features
2. **Import Extraction** — Extracts third-party import names from the snippet
3. **Package Mapping** — Maps import names to PyPI package names (LLM-assisted for ambiguous cases)
4. **Constraint Graph** — Queries PyPI for version metadata and builds a dependency graph
5. **SMT Solve** — Encodes constraints as Z3 Boolean satisfiability; falls back to greedy solver if UNSAT
6. **Docker Build** — Generates a Dockerfile, installs resolved packages, copies the snippet
7. **Error Recovery** — If the build or run fails, uses LLM to diagnose and retry (up to `-l` iterations)
