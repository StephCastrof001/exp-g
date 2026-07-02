#!/usr/bin/env python3
"""
harness.py — EC2 Agentic Harness v1
Reemplaza crew_hive.py CrewAI loop con Claude Code CLI como loop nativo.

Loop: queue/*.md → load profile → claude CLI → check DONE WHEN → runs.jsonl
"""

import os, sys, json, subprocess, time, pathlib, re
from datetime import datetime, timezone

# Load .env from home dir (Bedrock creds, API keys)
_env_file = pathlib.Path.home() / ".env"
if _env_file.exists():
    for _line in _env_file.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _, _v = _line.partition("=")
            if _k not in os.environ:  # don't override existing env
                os.environ[_k.strip()] = _v.strip()

QUEUE_DIR = pathlib.Path.home() / "queue"
DONE_FILE = pathlib.Path.home() / "done" / "runs.jsonl"
CLAUDE_BIN = "/home/ubuntu/.local/bin/claude"
PROFILES_DIR = pathlib.Path.home() / "profiles"

MODELS = {
    "bedrock": {
        "env": {
            "ANTHROPIC_MODEL": "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "AWS_REGION": "us-east-1",
            "CLAUDE_PROFILE": "bedrock-claude",
        },
        "cost_per_1k_tokens": 0.003,
    },
    "deepseek": {
        "env": {
            "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
            "ANTHROPIC_MODEL": "deepseek-chat",
            "CLAUDE_PROFILE": "deepseek-direct",
        },
        "cost_per_1k_tokens": 0.0003,
    },
    "ollama": {
        "env": {
            "ANTHROPIC_BASE_URL": "http://localhost:4000",
            "ANTHROPIC_API_KEY": "fake-key-ollama",
            "ANTHROPIC_MODEL": "ollama/qwen35u-tools:9b",
            "CLAUDE_PROFILE": "ollama-local",
        },
        "cost_per_1k_tokens": 0.0,
    },
    "hermes3": {
        "env": {
            "ANTHROPIC_BASE_URL": "http://localhost:4001",
            "ANTHROPIC_API_KEY": "fake-key-hermes3",
            "ANTHROPIC_MODEL": "claude-3-haiku-20240307",
            "CLAUDE_PROFILE": "hermes3-ollama",
        },
        "cost_per_1k_tokens": 0.0,
        "litellm_config": "/home/ubuntu/litellm_hermes3.yaml",
        "litellm_port": 4001,
    },
}

DEFAULT_MODEL = os.environ.get("HARNESS_MODEL", "bedrock")
MAX_ATTEMPTS = 3


def log_run(record: dict):
    DONE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with DONE_FILE.open("a") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def extract_done_when(spec_text: str) -> str | None:
    m = re.search(r"#\s*DONE WHEN\s*\n`?(.+?)`?\s*\n", spec_text, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    m = re.search(r"DONE WHEN[:\s]+(.+)", spec_text, re.IGNORECASE)
    return m.group(1).strip() if m else None


def run_done_when(cmd: str, cwd: str) -> tuple[int, str]:
    try:
        r = subprocess.run(
            cmd, shell=True, capture_output=True, text=True, timeout=60, cwd=cwd
        )
        return r.returncode, (r.stdout + r.stderr).strip()
    except subprocess.TimeoutExpired:
        return -2, "TIMEOUT"
    except Exception as e:
        return -3, str(e)


def run_claude(spec_path: pathlib.Path, model_key: str, worktree: str) -> tuple[bool, str]:
    profile = MODELS.get(model_key, MODELS[DEFAULT_MODEL])
    env = os.environ.copy()

    # Clear conflicting vars first
    for k in ["ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "CLAUDE_CODE_USE_BEDROCK"]:
        env.pop(k, None)

    env.update(profile["env"])

    # Add deepseek key if available
    if model_key == "deepseek":
        ds_key = os.environ.get("DEEPSEEK_API_KEY", "")
        if ds_key:
            env["ANTHROPIC_API_KEY"] = ds_key
        else:
            return False, "DEEPSEEK_API_KEY not set in environment"

    spec_text = spec_path.read_text()
    prompt = f"""You are a coding agent. Implement the following Unit spec exactly.
Read all files mentioned, make the changes, and verify the DONE WHEN condition yourself.

{spec_text}

IMPORTANT: After implementing, run the DONE WHEN command and report the exit code and output.
"""

    cmd = [
        CLAUDE_BIN,
        "--dangerously-skip-permissions",
        "--print",
        "-p", prompt,
    ]

    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True,
            timeout=600, cwd=worktree, env=env
        )
        output = r.stdout + r.stderr
        success = r.returncode == 0
        return success, output
    except subprocess.TimeoutExpired:
        return False, "CLAUDE_TIMEOUT_600s"
    except FileNotFoundError:
        return False, f"Claude binary not found: {CLAUDE_BIN}"


def process_unit(spec_path: pathlib.Path, model_key: str = None):
    model_key = model_key or DEFAULT_MODEL
    spec_text = spec_path.read_text()
    unit_name = spec_path.stem
    done_when_cmd = extract_done_when(spec_text)

    # Extract repo from spec
    repo_match = re.search(r"REPO:\s*(\S+)", spec_text)
    repo = repo_match.group(1) if repo_match else "orquestacion_claude"
    repo_path = str(pathlib.Path.home() / repo.lstrip("~/"))

    ts = datetime.now(timezone.utc).isoformat()
    record = {
        "ts": ts,
        "unit": unit_name,
        "model_used": MODELS[model_key]["env"].get("CLAUDE_PROFILE", model_key),
        "status": "failed",
        "attempts": 0,
        "done_when_exit": -1,
        "done_when_output": "",
        "error_type": None,
        "harness_version": "1.0",
    }

    for attempt in range(1, MAX_ATTEMPTS + 1):
        record["attempts"] = attempt
        print(f"[harness] {unit_name} attempt {attempt}/{MAX_ATTEMPTS} model={model_key}")

        success, output = run_claude(spec_path, model_key, repo_path)

        if not success:
            record["error_type"] = "ClaudeError"
            print(f"[harness] Claude failed attempt {attempt}: {output[:200]}")
            continue

        # Check DONE WHEN
        if done_when_cmd:
            dw_exit, dw_out = run_done_when(done_when_cmd, repo_path)
            record["done_when_exit"] = dw_exit
            record["done_when_output"] = dw_out[:500]

            if dw_exit == 0:
                record["status"] = "verified"
                record["error_type"] = None
                print(f"[harness] VERIFIED: {unit_name}")
                log_run(record)
                if spec_path.exists():
                    spec_path.unlink()
                return True

            print(f"[harness] DONE WHEN failed (exit {dw_exit}): {dw_out[:100]}")
            record["error_type"] = "DoneWhenFail"
        else:
            # No DONE WHEN = trust Claude output
            if success:
                record["status"] = "verified"
                record["done_when_exit"] = 0
                print(f"[harness] VERIFIED (no DONE WHEN): {unit_name}")
                log_run(record)
                spec_path.unlink()
                return True

    # Circuit breaker: 3 failed attempts
    record["status"] = "failed"
    print(f"[harness] FAILED after {MAX_ATTEMPTS} attempts: {unit_name}")
    log_run(record)

    # Write escalation file
    escalation = pathlib.Path.home() / "queue" / f"ESCALADO_{unit_name}.md"
    escalation.write_text(f"# ESCALADO: {unit_name}\n\nFailed {MAX_ATTEMPTS} attempts.\n"
                          f"Last DONE WHEN exit: {record['done_when_exit']}\n"
                          f"Output: {record['done_when_output']}\n")
    return False


def find_next_unit(project: str = None) -> pathlib.Path | None:
    patterns = [f"{project}/*.md"] if project else ["*/*.md", "*.md"]
    for pattern in patterns:
        for p in sorted(QUEUE_DIR.glob(pattern)):
            if not p.name.startswith(("ESCALADO", "CHECK_PR")):
                return p
    return None


def main():
    import argparse
    parser = argparse.ArgumentParser(description="EC2 Agentic Harness")
    parser.add_argument("--model", default=DEFAULT_MODEL, choices=list(MODELS.keys()))
    parser.add_argument("--unit", help="Process specific unit file")
    parser.add_argument("--project", help="Process units from specific project subdirectory")
    parser.add_argument("--dry-run", action="store_true", help="Show config and exit")
    args = parser.parse_args()

    if args.dry_run:
        print(f"Harness config:")
        print(f"  CLAUDE_BIN: {CLAUDE_BIN}")
        print(f"  QUEUE_DIR: {QUEUE_DIR}")
        print(f"  DONE_FILE: {DONE_FILE}")
        print(f"  MODEL: {args.model}")
        print(f"  Profile: {json.dumps(MODELS[args.model]['env'], indent=4)}")
        print(f"  Claude exists: {pathlib.Path(CLAUDE_BIN).exists()}")
        print(f"  Queue units: {len(list(QUEUE_DIR.glob('**/*.md')))}")
        return

    if args.unit:
        spec = pathlib.Path(args.unit)
        if not spec.exists():
            spec = QUEUE_DIR / args.unit
        process_unit(spec, args.model)
        return

    # Process next available unit
    unit = find_next_unit(args.project)
    if not unit:
        print("[harness] Queue empty. Nothing to process.")
        return

    process_unit(unit, args.model)


if __name__ == "__main__":
    main()
