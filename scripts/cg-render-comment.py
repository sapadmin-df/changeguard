#!/usr/bin/env python3
"""
cg-render-comment.py — PR 코멘트 미리보기 (워크플로우의 github-script 를 그대로 node로 실행)

  python3 scripts/cg-render-comment.py --result review-result.json [--out comment.md]

.github/workflows/pre-merge-review.yml 의 'Update PR body + comment' 스텝 스크립트를 꺼내
가짜 github/context/core 로 실행하고, 만들어질 코멘트 본문을 출력한다. GitHub에 아무것도 쓰지 않는다.
표시 변경을 머지 전에 눈으로 확인하는 용도 (REQUIREMENTS A.5 사용성).
"""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

WF = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "pre-merge-review.yml"
STEP = "Update PR body + comment"

HARNESS = r"""
const fs = require('fs');
const out = [];
const github = { rest: {
  pulls: { get: async () => ({ data: { body: '' } }), update: async () => ({}) },
  issues: { createComment: async (a) => { out.push(a.body); return {}; } },
}};
const context = { serverUrl: 'https://github.com', repo: { owner: 'demo', repo: 'app' },
  payload: { pull_request: { head: { sha: 'abc1234def5678abc1234def5678abc1234def56' } } },
  sha: 'abc1234def5678abc1234def5678abc1234def56', runId: 1, issue: { number: 1 } };
const core = { warning: () => {}, info: () => {}, setFailed: () => {} };
(async () => {
__SCRIPT__
})().then(() => { process.stdout.write(out.join('\n\n---\n\n')); })
  .catch(e => { console.error(e); process.exit(1); });
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--result", required=True)
    ap.add_argument("--out")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    wf = yaml.safe_load(WF.read_text(encoding="utf-8"))
    script = next(st["with"]["script"] for j in wf["jobs"].values() for st in j["steps"]
                  if st.get("name") == STEP)
    res = Path(a.result).resolve().as_posix()
    script = script.replace("/tmp/review-result.json", res).replace("/tmp/telemetry-url.txt", res + ".none")
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
        fh.write(HARNESS.replace("__SCRIPT__", script))
        js = fh.name
    r = subprocess.run(["node", js], capture_output=True, text=True, encoding="utf-8")
    if r.returncode != 0:
        sys.exit(r.stderr)
    if a.out:
        Path(a.out).write_text(r.stdout, encoding="utf-8")
    print(r.stdout)


if __name__ == "__main__":
    main()
