#!/usr/bin/env python3
"""
llm_plan.py — LLM 예산 계획 (v0.20+). 네트워크 없음 — 시뮬레이션·단위 테스트 대상.

triage.plan() 결과를 받아 어떻게 LLM을 쓸지 정한다.

  single      검토 대상(full)이 단일 호출 상한 이하 → 주 모델(Sonnet) 한 번 (기존과 같은 품질)
  map_reduce  그보다 크면 → 위험 순으로 조각을 만들어 작업 모델(Haiku)이 병렬로 체크리스트 수행,
              주 모델이 결과·의심 위치 원문·파일 목록만 받아 종합
  none        검토 대상이 없음 (전부 scan/skip)

예산은 **입력 크기와 무관한 상한**이다. 상한을 넘는 검토 대상은 uncovered 로 남고, 호출자는
그 사실을 판정에 드러낸다 (coverage gap — 옵션: review | advisory). 큰 diff를 밀어 넣어도
비용은 상한에서 멈추고, 위험 순위가 높은 파일(workflow·에이전트 지시·설정·코드)이 먼저 배정되므로
패딩이 검토를 밀어내지 못한다.
"""

CHARS_PER_TOKEN = 3.0          # 보수적 추정 (코드·한글 혼합 기준 과소추정 방지)

DEFAULTS = {
    "single_max_tokens": 100_000,     # 이하면 Sonnet 한 번
    "chunk_tokens": 60_000,           # 작업 조각 크기 (Haiku 장문 할증 구간 100K 미만 유지)
    "map_budget_tokens": 2_000_000,   # 작업 모델 입력 총상한 (실행당, Haiku 5.5 ≈ $0.20)
    "reduce_excerpt_tokens": 40_000,  # 종합 단계에 넣을 의심 위치 원문 상한
    "workers": 8,
}

# 1M 토큰당 USD (claude-api 스킬 캐시 2026-11-03). 추정 표시용 — 판정과 무관.
PRICES = {
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}


def tokens(chars):
    return int(chars / CHARS_PER_TOKEN) + 1


def _split_item(it, max_chars):
    """한 파일이 조각보다 크면 hunk 경계로 나눈다. hunk 하나가 더 크면 줄 경계로 이어지는 조각들로
    나눈다 (잘라 버리지 않음 — 실측: 1.4MB 새 파일이 앞부분만 분석되던 문제). 각 조각에는 파일
    헤더와 '(n/m)' 표시를 붙여 작업 모델이 연속 조각임을 안다. 줄 하나가 조각보다 길면(minified 등)
    그 줄만 잘리고 partial 로 표시된다."""
    text = it["text"]
    if len(text) <= max_chars:
        return [(text, False)]
    header, _, rest = text.partition("\n@@")
    hunks = ["@@" + h for h in rest.split("\n@@")] if rest else []
    room = max_chars - len(header) - 40
    parts, cur = [], header
    for h in hunks:
        if len(h) > room:
            if cur != header:
                parts.append((cur, False))
                cur = header
            segs, seg, cut = [], "", False
            for ln in h.split("\n"):
                if len(ln) > room:
                    ln, cut = ln[:room], True
                if seg and len(seg) + 1 + len(ln) > room:
                    segs.append(seg)
                    seg = ""
                seg = f"{seg}\n{ln}" if seg else ln
            if seg:
                segs.append(seg)
            for k, sg in enumerate(segs, 1):
                parts.append((f"{header}\n# (연속 조각 {k}/{len(segs)})\n{sg}", cut))
            continue
        if len(cur) + 1 + len(h) > max_chars:
            parts.append((cur, False))
            cur = header
        cur += "\n" + h
    if cur != header:
        parts.append((cur, False))
    return parts


def build(tri, opts=None):
    """→ {"mode", "single_text", "chunks":[{"items":[path], "text", "chars"}], "uncovered":[...],
          "partial":[...], "estimate":{...}}"""
    o = dict(DEFAULTS, **(opts or {}))
    full = [it for it in tri["items"] if it["depth"] == "full" and it["text"]]
    full_chars = sum(len(it["text"]) for it in full)
    out = {"mode": "none", "single_text": "", "chunks": [], "uncovered": [], "partial": [], "covered": set(),
           "full_files": len(full), "full_chars": full_chars, "opts": o}
    if not full:
        return _estimate(out)
    if tokens(full_chars) <= o["single_max_tokens"]:
        out["mode"] = "single"
        out["single_text"] = "\n".join(it["text"] for it in full)
        out["covered"] = {it["path"] for it in full}
        return _estimate(out)

    out["mode"] = "map_reduce"
    max_chars = int(o["chunk_tokens"] * CHARS_PER_TOKEN)
    budget_chars = int(o["map_budget_tokens"] * CHARS_PER_TOKEN)
    used = 0
    cur = {"items": [], "text": "", "chars": 0}
    for it in full:                                   # 이미 위험 순위로 정렬됨
        for text, partial in _split_item(it, max_chars):
            if used + len(text) > budget_chars:
                if it["path"] not in out["uncovered"]:
                    out["uncovered"].append(it["path"])
                continue
            if cur["chars"] + len(text) > max_chars and cur["items"]:
                out["chunks"].append(cur)
                cur = {"items": [], "text": "", "chars": 0}
            cur["items"].append(it["path"])
            out["covered"].add(it["path"])
            cur["text"] += ("\n" if cur["text"] else "") + text
            cur["chars"] += len(text)
            used += len(text)
            if partial:
                out["partial"].append(it["path"])
    if cur["items"]:
        out["chunks"].append(cur)
    return _estimate(out)


def _estimate(out, main="claude-sonnet-5-5", worker="claude-haiku-5-5"):
    o = out["opts"]
    pin, pout = PRICES.get(main, (2.0, 10.0))
    win, wout = PRICES.get(worker, (0.1, 0.5))
    prompt_overhead = 4_000
    if out["mode"] == "single":
        t_in = tokens(len(out["single_text"])) + prompt_overhead
        cost = t_in * pin / 1e6 + 6_000 * pout / 1e6
        out["estimate"] = {"main_in": t_in, "worker_in": 0, "calls": 1, "usd": round(cost, 4)}
    elif out["mode"] == "map_reduce":
        w_in = sum(tokens(c["chars"]) + prompt_overhead for c in out["chunks"])
        w_out = 3_000 * len(out["chunks"])
        r_in = o["reduce_excerpt_tokens"] + 20_000          # 원문 발췌 + 파일 목록·worker 결과
        cost = w_in * win / 1e6 + w_out * wout / 1e6 + r_in * pin / 1e6 + 8_000 * pout / 1e6
        waves = -(-len(out["chunks"]) // max(1, o["workers"]))
        out["estimate"] = {"main_in": r_in, "worker_in": w_in, "calls": len(out["chunks"]) + 1,
                           "waves": waves, "usd": round(cost, 4)}
    else:
        out["estimate"] = {"main_in": 0, "worker_in": 0, "calls": 0, "usd": 0.0}
    covered_chars = sum(c["chars"] for c in out["chunks"]) if out["mode"] == "map_reduce" \
        else (out["full_chars"] if out["mode"] == "single" else 0)
    out["coverage"] = {
        "full_chars": out["full_chars"], "analyzed_chars": covered_chars,
        "ratio": round(covered_chars / out["full_chars"], 4) if out["full_chars"] else 1.0,
        "uncovered_files": len(out["uncovered"]), "partial_files": len(set(out["partial"])),
    }
    return out
