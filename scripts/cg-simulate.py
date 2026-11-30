#!/usr/bin/env python3
"""
cg-simulate.py — 큰 diff에 대한 LLM 계층 동작 시뮬레이션 (오프라인, API 호출 없음)

  python3 scripts/cg-simulate.py --repo <git dir> --range A..B [--json out.json]
  python3 scripts/cg-simulate.py --repo <git dir> --diff some.diff

출력은 결론 → 판단 근거 → 드릴다운 순서다.
  결론      이 diff에서 LLM이 무엇을 얼마나 보고, 판정에 무엇이 남는가 (한 줄)
  근거      위험 순위별 커버리지, 비용·호출 수, 미분석 범위
  드릴다운  휴리스틱 신호·미배정 목록 상위, 전체는 --json (파일별 분류·깊이·사유·조각 배정)
"""

import argparse
import collections
import json
import subprocess
import sys
import time
from pathlib import Path

CHECKS = Path(__file__).resolve().parent.parent / "skills" / "pre-merge-review" / "checks"
sys.path.insert(0, str(CHECKS))
import llm_plan   # noqa: E402
import triage     # noqa: E402

V019_MAX_CHARS = 600_000
TIER = [("1 workflow·agent", ("workflow", "agent")), ("2 config", ("config",)), ("3 code", ("code",)),
        ("4 test", ("test",)), ("5 skill·산출물 스크립트", ("skill",)), ("6 doc", ("doc",)),
        ("7 record", ("record",))]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=".", help="참조 검사를 할 git 저장소")
    ap.add_argument("--range", help="A..B (repo 안에서 git diff, 참조 검사는 B 기준)")
    ap.add_argument("--diff", help="diff 파일 (참조 검사는 repo HEAD 기준)")
    ap.add_argument("--map-budget-tokens", type=int, default=llm_plan.DEFAULTS["map_budget_tokens"])
    ap.add_argument("--json", help="드릴다운 JSON 저장 경로")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    t0 = time.monotonic()
    if a.diff:
        diff, rev = Path(a.diff).read_text(encoding="utf-8", errors="replace"), None
    elif a.range:
        base, rev = a.range.split("..", 1)
        diff = subprocess.run(["git", "-C", a.repo, "diff", base, rev], capture_output=True,
                              text=True, encoding="utf-8", errors="replace", check=True).stdout
    else:
        ap.error("--range 또는 --diff")
    t1 = time.monotonic()
    tri = triage.plan(diff, repo_dir=a.repo, rev=rev)
    t2 = time.monotonic()
    pl = llm_plan.build(tri, {"map_budget_tokens": a.map_budget_tokens})
    est, cov = pl["estimate"], pl["coverage"]

    # 위험 순위별 커버리지 (full 대상 중 배정된 파일)
    tiers = []
    for name, classes in TIER:
        its = [it for it in tri["items"] if it["cls"] in classes and it["depth"] == "full"]
        if name.startswith("5"):
            its += [it for it in tri["items"] if it["depth"] == "full" and it["priority"] == 5.5]
        elif name[0] in "234":
            its = [it for it in its if it["priority"] != 5.5]
        if not its:
            continue
        done = sum(1 for it in its if it["path"] in pl["covered"])
        tiers.append((name, len(its), done, sum(it["chars"] for it in its)))
    first_gap = next((t for t in tiers if t[2] < t[1]), None)

    gap = cov["uncovered_files"] + cov["partial_files"]
    d = tri["stats"]["by_depth"]
    verdict = "수동 검사 필요 (coverage gap)" if gap else "LLM 검토 범위 완전"
    print(f"## 결론: {verdict}")
    print(f"diff {len(diff):,}자 · 파일 {tri['stats']['files']:,}개 → LLM 검토 대상 {d['full']:,}개 "
          f"({pl['full_chars']:,}자) 중 **{cov['ratio']:.0%} 분석**, 비용 상한 내 추정 **${est['usd']:.2f}** "
          f"({est['calls']}회 호출, mode={pl['mode']})")
    if first_gap:
        print(f"미분석 시작 지점: 위험 순위 `{first_gap[0]}` 부터 — 그 위 순위는 전부 분석됨")
    print(f"v0.19였다면: 앞 {min(len(diff), V019_MAX_CHARS) / max(1, len(diff)):.1%}만 보고 "
          f"advisory(llm.diff_truncated)로 끝남\n")

    print("### 근거 — 위험 순위별 커버리지")
    print("| 순위 | LLM 대상 파일 | 분석 | 크기(자) |\n|---|---:|---:|---:|")
    for name, n, done, chars in tiers:
        mark = "✓" if done == n else f"{done:,}/{n:,}"
        print(f"| {name} | {n:,} | {mark} | {chars:,} |")
    print(f"\n휴리스틱만(scan) {d['scan']:,}개 · 건너뜀(skip) {d['skip']:,}개 · 반복 hunk 제거 "
          f"{tri['stats']['dup_hunks']:,} · 참조 검사 {'수행' if tri['stats']['references_checked'] else '불가(보수적 full)'}")
    if pl["mode"] == "map_reduce":
        print(f"작업 모델 {len(pl['chunks'])}조각 × ≤{llm_plan.DEFAULTS['chunk_tokens']:,} 토큰, 병렬 "
              f"{llm_plan.DEFAULTS['workers']} → {est['waves']}회차 · 예산 {a.map_budget_tokens:,} 토큰")
    print(f"소요(로컬): diff {t1 - t0:.0f}s · 사전 분류 {t2 - t1:.0f}s")

    print("\n<details><summary>드릴다운</summary>\n")
    hr = collections.Counter(h["rule"] for h in tri["heuristics"])
    print(f"- 휴리스틱 신호 {len(tri['heuristics'])}건: " + ", ".join(f"{r} {n}" for r, n in hr.most_common()))
    for h in tri["heuristics"][:5]:
        print(f"  - `{h['path']}:{h['line']}` ({h['cls']}) {h['excerpt'][:80]!r}")
    if pl["uncovered"]:
        print(f"- 미배정 {len(pl['uncovered']):,}개 (분류: "
              + ", ".join(f"{c} {n}" for c, n in collections.Counter(
                  triage.classify(p) for p in pl["uncovered"]).most_common()) + ")")
        for p in pl["uncovered"][:5]:
            print(f"  - `{p}`")
    if a.json:
        print(f"- 전체(파일별 분류·깊이·사유·조각 배정): `{a.json}`")
    print("\n</details>")

    if a.json:
        slim = {"stats": tri["stats"], "heuristics": tri["heuristics"],
                "items": [dict({k: v for k, v in it.items() if k != "text"},
                               covered=it["path"] in pl["covered"]) for it in tri["items"]],
                "plan": {"mode": pl["mode"], "estimate": est, "coverage": cov,
                         "uncovered": pl["uncovered"], "partial": pl["partial"], "opts": pl["opts"]},
                "chunks": [{"items": c["items"], "chars": c["chars"]} for c in pl["chunks"]]}
        Path(a.json).write_text(json.dumps(slim, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
