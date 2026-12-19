#!/usr/bin/env python3
"""Ask a model the questions through Claude Code and the real server, and score the answers.

    docker compose build
    python3 evals/run.py --model sonnet [--only ID] [--show]

Needs Docker and a logged-in Claude Code (CLAUDE_BIN, default "claude"); nothing else. It
uses your Claude plan or API credit. The model gets only the Garmin tools, with the
made-up data from dataset.py. Scoring is by pattern, without a second model.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from evals.questions import QUESTIONS  # noqa: E402

IMAGE = os.getenv("GARMIN_MCP_IMAGE", "garmin-mcp")
SYSTEM = "You answer questions about the user's own training data. Use the tools. Keep the answer short."
PREFIX = "mcp__garmin__"


def docker(folder: str, mode: str, *command: str) -> list[str]:
    return ["docker", "run", "--rm", "-i", "--network", "none", "-v", f"{folder}:/eval:{mode}",
            "-v", f"{ROOT}/evals:/app/evals:ro", "-e", "TZ=Europe/Amsterdam",
            "-e", "GARMIN_MCP_DB=/eval/garmin.db", "-e", "GARMIN_MCP_CONFIG=/eval/config.yaml", IMAGE, *command]


def ask(question: dict, model: str, folder: str, config: str) -> dict:
    cmd = [os.getenv("CLAUDE_BIN", "claude"), "-p", question["ask"], "--model", model, "--system-prompt", SYSTEM,
           "--mcp-config", config, "--strict-mcp-config", "--tools", "", "--allowedTools", "mcp__garmin",
           "--setting-sources", "", "--no-session-persistence", "--output-format", "stream-json", "--verbose"]
    start = time.time()
    try:
        p = subprocess.run(cmd, cwd=folder, capture_output=True, text=True, timeout=240, stdin=subprocess.DEVNULL)
        out, err = p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        out, err = "", "timeout"
    calls, answer, error, used = [], "", "", ""
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "system" and event.get("model"):
            used = event["model"]
        if event.get("type") == "assistant":
            calls += [b["name"].removeprefix(PREFIX) for b in event["message"]["content"] if b.get("type") == "tool_use"]
        if event.get("type") == "result":
            answer, error = event.get("result") or "", event.get("is_error")
    if error or not answer:
        return {"id": question["id"], "error": (answer or err or "no answer")[-300:], "model": used}
    return {"id": question["id"], "model": used, "answer": answer, "calls": calls, "secs": time.time() - start,
            **score(question, answer, calls)}


def score(question: dict, answer: str, calls: list[str]) -> dict:
    text = answer.replace("*", "").replace("\u202f", " ").replace("\u00a0", " ").replace("\u2019", "'")
    right = all(re.search(p, text, re.I) for p in question["answer"])
    if question.get("never") and re.search(question["never"], text, re.I):
        right = False
    return {"right": right, "tool_ok": not question["tools"] or bool(set(calls) & set(question["tools"]))}


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--model", default="sonnet")
    p.add_argument("--only")
    p.add_argument("--show", action="store_true", help="print every answer, not only the wrong ones")
    args = p.parse_args()
    questions = [q for q in QUESTIONS if not args.only or q["id"] == args.only]
    with tempfile.TemporaryDirectory() as folder:
        os.chmod(folder, 0o777)  # the container writes the data as its own user
        subprocess.run(docker(folder, "rw", "python", "-m", "evals.dataset", "/eval"), check=True)
        config = Path(folder) / "mcp.json"
        command, *rest = docker(folder, "ro", "python", "-m", "garmin_mcp.server", "--stdio")
        config.write_text(json.dumps({"mcpServers": {"garmin": {"command": command, "args": rest}}}))
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda q: ask(q, args.model, folder, str(config)), questions))
    print("| question | answer | tool | calls |\n|---|---|---|---|")
    for r in results:
        if "error" in r:
            print(f"| {r['id']} | not scored: {r['error']!r} | | |")
            continue
        print(f"| {r['id']} | {'ok' if r['right'] else 'WRONG'} | {'ok' if r['tool_ok'] else 'WRONG'} | {', '.join(r['calls'])} |")
    scored = [r for r in results if "error" not in r]
    good = sum(r["right"] and r["tool_ok"] for r in scored)
    print(f"\n{good} of {len(results)} right, {len(results) - len(scored)} not scored; "
          f"model {', '.join(sorted({r['model'] for r in results if r['model']})) or args.model}")
    for r in scored:
        if args.show or not (r["right"] and r["tool_ok"]):
            print(f"\n## {r['id']}\n{r['answer']}")
    return 0 if good == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
