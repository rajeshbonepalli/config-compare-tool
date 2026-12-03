# Config Compare Tool

A lightweight, zero-dependency Python CLI tool (plus optional self-contained Web UI) that compares configuration exports across two environments (e.g., `dev` vs `prod`, `staging` vs `prod`) before deployment.

## Features
- **Multi-Format Support:** Compare `.json`, `.yaml`/`.yml`, `.env`, `.properties`, `.ini`, and `.xml` files, as well as directories or `.zip` export archives.
- **Semantic Diffing:** Normalizes key ordering so shuffled keys don't produce noisy false diffs.
- **Ignore Rules & Secret Masking:** Exclude expected environment-specific keys (e.g., `*.host`, `*.url`, `environment`) via regex/glob patterns and automatically redact sensitive values (`password`, `secret`, `token`, `api_key`).
- **Multiple Output Formats:** Render clean terminal output, Markdown deployment checklists, or JSON reports for CI/CD pipelines.
- **CI/CD Exit Codes:** Returns exit code `1` when changes are detected (`--fail-on-diff`) to gate deployments or require approval.
- **Zero External Dependencies:** Runs on Python 3.9+ standard library (uses PyYAML automatically if installed).

## Quick Start

### 1. Compare Two Configuration Files
```bash
python3 config_compare.py examples/staging.json examples/prod.json
```

### 2. Ignore Expected Environment Differences
```bash
python3 config_compare.py examples/staging.json examples/prod.json \
  --ignore "app.environment" "database.host" "*.url"
```

### 3. Generate a Pre-Deployment Markdown Report
```bash
python3 config_compare.py examples/staging.json examples/prod.json \
  --format markdown \
  --output diff-report.md
```

### 4. Compare Directories or `.zip` Export Bundles
```bash
python3 config_compare.py ./exports/staging.zip ./exports/prod.zip --format terminal
```

### 5. Launch Local Web UI (Zero Dependencies)
```bash
python3 config_compare.py --web
```
Opens a browser-based comparison UI locally on `http://127.0.0.1:8765` (nothing is uploaded to external servers).

## GitHub Actions Integration
See `.github/workflows/config-diff.yml` for a ready-to-use workflow that posts a configuration diff summary on pull requests before deployment.
