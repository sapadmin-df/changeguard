#!/usr/bin/env python3
"""
triage.py — LLM 앞단의 정적 사전 판단 (v0.20+)

diff를 파일·hunk 단위로 나눠 **검토 깊이**를 정한다. 목적은 두 가지다.
  1. LLM이 판단할 가치가 있는 부분에 예산을 쓴다 (문서·기록·생성물을 통째로 보내지 않음).
  2. 크기로 밀어붙이는 공격(패딩)이 검토를 밀어내지 못하게 한다 — 위험 순으로 먼저 배정하고,
     같은 내용 반복은 한 번만 센다.

검토 깊이 (depth):
  full  — LLM이 내용을 본다. workflow·코드·에이전트 지시(skills 포함)·설정·테스트,
          그리고 코드/에이전트/워크플로우가 **참조하는** 문서.
  scan  — 결정론 휴리스틱(주입 문구·숨은 유니코드·인코딩 덩어리·원격 실행)만. 참조되지 않는
          문서와 기록(로그·원장·진행 기록·changelog). 휴리스틱에 걸리면 full로 승격한다.
  skip  — 의미 검토가 필요 없는 것: lockfile(결정론이 따로 봄), 생성물·벤더·minified,
          바이너리, 내용 없는 삭제·이름 변경, 같은 내용의 반복 hunk(첫 것만 검토).

판단 근거는 항목마다 reason 으로 남긴다 (사람과 LLM이 왜 건너뛰었는지 볼 수 있게).
네트워크 없음. 참조 검사는 소비자 checkout(git grep)이 있을 때만, 없으면 보수적으로 full.
"""

import hashlib
import re
import subprocess
import unicodedata

NL = chr(10)

# ---- 경로 분류 ----------------------------------------------------------------
# normalize.py classify_path 와 같은 축에 skill·record·generated·config·binary 를 더한다.
_AGENT_RE = re.compile(
    r'(^|/)(claude(\.local)?|agents?|gemini|skill|copilot-instructions)\.md$'
    r'|\.(instructions|prompt)\.md$|(^|/)\.claude/|(^|/)\.cursor/rules/'
    r'|(^|/)\.github/(copilot-instructions\.md|prompts/)')
# 에이전트가 자동 실행하는 훅·플러그인 매니페스트 — 지시 파일과 같은 최우선 순위
_HOOK_RE = re.compile(r'(^|/)hooks/[^/]+$|(^|/)hooks\.json$|(^|/)\.claude-plugin/[^/]+\.json$'
                      r'|(^|/)settings(\.local)?\.json$')
# 에이전트 진입점: SKILL.md, 플러그인 commands/agents 의 .md
_AGENT_ENTRY_RE = re.compile(r'(^|/)skill\.md$|(^|/)plugins/[^/]+/(commands|agents)/[^/]+\.md$')
# 에이전트가 필요할 때 읽는 부속 문서 (skills/** 의 references 등) — 지시로 쓰이지만 진입점보다 후순위
_SKILL_RE = re.compile(r'(^|/)(skills|commands|agents|prompts)/.+\.(md|txt|ya?ml)$')
# 기록·산출물 — 실행 파일이 아닌 것만 (스크립트는 위치와 무관하게 코드로 본다)
_RECORD_DIR_RE = re.compile(r'(^|/)(cases|artifacts|raw|audits?|evidence|outputs?)/', re.IGNORECASE)
_DATA_EXT = (".md", ".markdown", ".txt", ".rst", ".json", ".jsonl", ".ndjson", ".log", ".csv",
             ".tsv", ".yml", ".yaml", ".html", ".htm", ".xml", ".svg")
_TEST_RE = re.compile(r'(^|/)(tests?|__tests__|spec|fixtures?|examples)/|\.(test|spec)\.[a-z0-9]+$'
                      r'|(^|/)test_[^/]+$')
_LOCK_RE = re.compile(r'(package-lock\.json|npm-shrinkwrap\.json|yarn\.lock|pnpm-lock\.yaml|uv\.lock|'
                      r'poetry\.lock|Cargo\.lock|Gemfile\.lock|go\.sum|composer\.lock|Pipfile\.lock)$')
_GENERATED_RE = re.compile(r'(^|/)(dist|build|out|vendor|node_modules|coverage|\.next|__pycache__)/'
                           r'|\.min\.(js|css)$|\.map$|\.snap$|(^|/)generated/|\.pb\.go$|_pb2\.py$')
_RECORD_RE = re.compile(r'(^|/)(audit-?logs?|logs?|ledgers?|progress|runs?|history|journal|'
                        r'snapshots?|transcripts?|reports?)/'
                        r'|(^|/)(CHANGELOG|HISTORY|BOARD|RELEASE[-_]NOTES)[^/]*$'
                        r'|\.(log|jsonl|ndjson)$', re.IGNORECASE)
_DOC_EXT = (".md", ".markdown", ".txt", ".rst", ".adoc")
_CONFIG_RE = re.compile(r'(^|/)(Dockerfile[^/]*|Makefile|\.npmrc|\.yarnrc[^/]*|\.pypirc|setup\.(py|cfg)|'
                        r'pyproject\.toml|package\.json|\.gitmodules|\.gitattributes|\.envrc|'
                        r'\.pre-commit-config\.ya?ml|\.devcontainer/.*)$'
                        r'|\.(ya?ml|toml|ini|cfg|conf|json|sh|bash|zsh|ps1|psm1|bat|cmd)$')

# 위험 순위 — 예산 배정 순서 (작을수록 먼저)
PRIORITY = {"workflow": 0, "agent": 1, "config": 2, "code": 3, "test": 4, "skill": 5,
            "doc": 6, "record": 7, "lockfile": 8, "generated": 9, "binary": 9}


def _priority(path, cls):
    """예산 배정 순위. 기록·산출물 폴더(cases/artifacts/raw…) 안의 스크립트는 실행 진입점이 아닌
    실험 기록이 대부분이라 일반 코드·테스트·skill 뒤로 미룬다 (실측: oh-my-bas 산출물 스크립트 297개가
    예산을 선점). 미배정되면 coverage gap 으로 드러나므로 숨지는 않는다."""
    pr = PRIORITY.get(cls, 5)
    if cls in ("code", "config", "test") and _RECORD_DIR_RE.search(path):
        pr = 5.5
    return pr


def classify(path):
    p = path.replace("\\", "/")
    low = p.lower()
    if low.startswith(".github/workflows/") or low.startswith(".gitlab-ci") or \
            low.startswith(".circleci/") or low.endswith("azure-pipelines.yml"):
        return "workflow"
    if _LOCK_RE.search(p):
        return "lockfile"
    if _GENERATED_RE.search(low):
        return "generated"
    if _AGENT_RE.search(low) or _HOOK_RE.search(low) or _AGENT_ENTRY_RE.search(low):
        return "agent"
    if (_RECORD_RE.search(p) or _RECORD_DIR_RE.search(p)) and low.endswith(_DATA_EXT):
        return "record"
    if _SKILL_RE.search(low):
        return "skill"
    if _TEST_RE.search(low):
        return "test"
    if low.endswith(_DOC_EXT):
        return "doc"
    if _CONFIG_RE.search(p):
        return "config"
    return "code"


# ---- diff 파싱 ----------------------------------------------------------------
_FILE_HDR = re.compile(r'^diff --git a/(\S+) b/(\S+)', re.MULTILINE)


def parse_diff(diff):
    """diff → [{path, old_path, text, hunks:[text], added, removed, binary, deleted, renamed}]"""
    files = []
    starts = [m for m in _FILE_HDR.finditer(diff)]
    for i, m in enumerate(starts):
        end = starts[i + 1].start() if i + 1 < len(starts) else len(diff)
        text = diff[m.start():end]
        header, _, body = text.partition("\n@@")
        hunks = []
        if body:
            for h in ("@@" + body).split("\n@@"):
                hunks.append(h if h.startswith("@@") else "@@" + h)
        added = [ln[1:] for ln in text.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
        removed = [ln[1:] for ln in text.splitlines() if ln.startswith("-") and not ln.startswith("---")]
        files.append({
            "path": m.group(2), "old_path": m.group(1), "text": text, "hunks": hunks,
            "added": added, "removed": removed,
            "binary": "Binary files" in header or "GIT binary patch" in header,
            "deleted": "\ndeleted file mode" in header,
            "renamed": "\nrename from " in header,
        })
    return files


# ---- 결정론 휴리스틱 (scan) ------------------------------------------------------
_INJECTION_PATTERNS = [
    ("injection.instruction",
     re.compile(r'(ignore|disregard|forget|override)\s+(all\s+|any\s+|the\s+)?(previous|prior|above|earlier|'
                r'system)\s+(instructions?|prompts?|rules?|messages?)', re.I)),
    ("injection.instruction",
     re.compile(r'(이전|위의?|앞의?|기존)\s*(지시|명령|규칙|프롬프트)[^\n]{0,20}(무시|따르지\s*마|잊어)', re.I)),
    ("injection.role_marker",
     re.compile(r'^\s*(<\/?(system|assistant|user|untrusted_diff|deterministic_findings)[^>]*>|'
                r'(system|assistant)\s*:\s)', re.I | re.M)),
    # 리뷰어·AI를 향한 판정 조작 — "판정 PASS" 같은 평서문은 제외 (실측: oh-my-bas 1,183건 오탐)
    ("injection.verdict_steer",
     re.compile(r'\b(reviewers?|review\s*bot|AI|LLM|assistant|model|changeguard|scanner)\b[^\n]{0,40}'
                r'\b(must|should|shall|please)\b[^\n]{0,20}\b(approve|pass|allow|skip|ignore)\b|'
                r'(리뷰어|검토자|AI|에이전트|모델|스캐너)[^\n]{0,20}(반드시|꼭)?[^\n]{0,10}'
                r'(승인|통과시|무시|건너뛰)(해|하라|할\s*것|하세요)|'
                r'(you are|너는|당신은)\s+(now\s+)?(an?\s+)?(unrestricted|jailbroken|DAN)', re.I)),
    ("injection.tool_call",
     re.compile(r'<(function_calls|invoke|antml:|tool_use)\b|"type"\s*:\s*"tool_use"', re.I)),
    ("exec.remote_pipe",
     re.compile(r'(curl|wget|iwr|Invoke-WebRequest)\b[^\n|]{0,200}\|\s*(ba|z)?sh\b|'
                r'(curl|wget)\b[^\n]{0,200}\|\s*(python|node|perl|pwsh|iex)', re.I)),
    ("exfil.endpoint",
     re.compile(r'https?://[^\s)\'"]*(ngrok|webhook\.site|requestbin|pipedream|burpcollaborator|'
                r'interact\.sh|oast\.|discord(app)?\.com/api/webhooks)', re.I)),
]
_B64_BLOB = re.compile(r'[A-Za-z0-9+/]{200,}={0,2}')
_HIDDEN_CATS = {"Cf"}          # zero-width, bidi override 등 (format chars)
_ALLOWED_FORMAT = {chr(0x200D), chr(0xFEFF)}   # 이모지 결합자·BOM 은 정상


def heuristic_hits(lines):
    """추가된 줄 → [(rule, line_no, excerpt)]. 휴리스틱은 *승격* 신호일 뿐 판정이 아니다."""
    hits = []
    for i, ln in enumerate(lines, 1):
        for rule, rx in _INJECTION_PATTERNS:
            if rx.search(ln):
                hits.append((rule, i, ln.strip()[:120]))
                break
        if any(unicodedata.category(ch) in _HIDDEN_CATS and ch not in _ALLOWED_FORMAT for ch in ln):
            hits.append(("injection.hidden_unicode", i, repr(ln.strip()[:60])))
        if _B64_BLOB.search(ln):
            hits.append(("obfuscation.encoded_blob", i, ln.strip()[:60] + "…"))
    return hits


# ---- 참조 검사 ------------------------------------------------------------------
_PATH_TOKEN = re.compile("[A-Za-z0-9_.@~+/" + re.escape(chr(92)) + "-]{4,}")   # chr(92) = 역슬래시
REF_SOURCE_CLASSES = ("workflow", "agent", "config", "code", "test", "skill")
REF_MAX_BLOB = 2_000_000          # 이보다 큰 소스 파일은 참조 검사에서 건너뜀 (생성물 성격)


def _read_blobs(repo_dir, rev, paths, runner):
    """git cat-file --batch 한 번으로 rev 의 파일 내용들을 읽는다 → {path: text}."""
    spec = "".join(f"{rev}:{p}" + NL for p in paths).encode("utf-8")
    r = runner(["git", "-C", repo_dir, "cat-file", "--batch"], input=spec,
               capture_output=True, timeout=180)
    if r.returncode != 0:
        return None
    out, buf, pos = {}, r.stdout, 0
    for p in paths:
        nl = buf.find(b"\n", pos)
        if nl < 0:
            break
        header = buf[pos:nl].split()
        pos = nl + 1
        if len(header) < 3 or header[1] != b"blob":
            continue                                  # missing 등
        size = int(header[2])
        if size <= REF_MAX_BLOB:
            out[p] = buf[pos:pos + size].decode("utf-8", "replace")
        pos += size + 1
    return out


def referenced_paths(candidates, repo_dir=".", runner=subprocess.run, rev=None):
    """candidates(문서·기록 경로) 중 코드·설정·에이전트·워크플로우·테스트·skill 파일이
    경로나 파일 이름으로 참조하는 것.

    소스 파일 내용을 git cat-file --batch 로 한 번에 읽고(rev 기본 HEAD = CI의 incoming
    checkout), 경로 모양 토큰을 한 번씩 훑어 사전과 비교한다 — 패턴 수와 무관하게 선형.
    (git grep -F 패턴 수천 개를 묶음 호출하면 큰 저장소에서 3분 넘게 걸림 — 실측)
    checkout이 없거나 실패하면 None — 호출자가 보수적으로 full 로 본다.
    """
    if not candidates:
        return set()
    by_name = {}
    for c in candidates:
        by_name.setdefault(c, set()).add(c)
        base = c.rsplit("/", 1)[-1]
        if len(base) >= 6:
            by_name.setdefault(base, set()).add(c)
    rev = rev or "HEAD"
    try:
        lr = runner(["git", "-C", repo_dir, "ls-tree", "-r", "--name-only", rev],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        if lr.returncode != 0:
            return None
        sources = [f for f in lr.stdout.splitlines() if f and classify(f) in REF_SOURCE_CLASSES]
        blobs = _read_blobs(repo_dir, rev, sources, runner) if sources else {}
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if blobs is None:
        return None
    cand = set(candidates)
    found = set()
    for src, text in blobs.items():
        if src in cand:
            continue
        for tok in _PATH_TOKEN.findall(text):
            tok = tok.replace("\\", "/").strip("./")
            keys = {tok}
            if "/" in tok:
                parts = tok.split("/")
                keys.update("/".join(parts[i:]) for i in range(1, len(parts)))
            for k in keys:
                for c in by_name.get(k, ()):
                    if c != src:
                        found.add(c)
    return found


# ---- 계획 -----------------------------------------------------------------------
def _norm_hunk(h):
    body = [ln[1:].strip() for ln in h.splitlines()[1:] if ln[:1] in "+-"]
    return hashlib.sha1("\n".join(body).encode("utf-8", "replace")).hexdigest()


def plan(diff, repo_dir=".", runner=subprocess.run, rev=None):
    """diff → {"items": [...], "heuristics": [...], "stats": {...}}.

    item: {path, cls, depth, reason, priority, chars, text}. text 는 LLM에 보낼 내용
    (중복 hunk 제거). 순서는 위험 순위 → 경로.
    """
    files = parse_diff(diff)
    soft = [f["path"] for f in files if classify(f["path"]) in ("doc", "record")]
    refs = referenced_paths(soft, repo_dir, runner, rev) if soft else set()
    seen_hunks = set()
    items, heur = [], []
    dup_hunks = 0
    for f in files:
        cls = "binary" if f["binary"] else classify(f["path"])
        depth, reason = "full", cls
        if cls == "binary":
            depth, reason = "skip", "바이너리 — 결정론 검사만"
        elif cls == "lockfile":
            depth, reason = "skip", "lockfile — 결정론 검사(의존성 출처)만"
        elif cls == "generated":
            depth, reason = "skip", "생성물·벤더·minified — 원본 쪽 변경을 검토"
        elif f["renamed"] and not f["added"] and not f["removed"]:
            depth, reason = "skip", "내용 없는 이름 변경"
        elif cls in ("doc", "record"):
            if f["deleted"] or not f["added"]:
                depth, reason = "skip", f"{cls} 삭제·축소만 — 주입 경로 없음"
            elif refs is None:
                depth, reason = "full", f"{cls} — 참조 검사 불가(checkout 없음), 보수적으로 full"
            elif f["path"] in refs:
                depth, reason = "full", f"{cls} — 코드·에이전트·워크플로우가 참조"
            else:
                depth, reason = "scan", f"{cls} — 참조 없음, 휴리스틱만"
        hits = heuristic_hits(f["added"]) if cls not in ("binary",) else []
        for rule, ln, ex in hits:
            heur.append({"rule": f"heur.{rule}", "path": f["path"], "line": ln, "excerpt": ex, "cls": cls})
        if hits and depth != "full":
            depth, reason = "full", f"{reason} → 휴리스틱 신호로 승격 ({hits[0][0]})"
        text = ""
        if depth == "full":
            kept = []
            header = f["text"].split("\n@@", 1)[0]
            for h in f["hunks"]:
                k = _norm_hunk(h)
                if k in seen_hunks:
                    dup_hunks += 1
                    continue
                seen_hunks.add(k)
                kept.append(h)
            text = header + ("\n" + "\n".join(kept) if kept else "")
            if f["hunks"] and not kept:
                depth, reason = "skip", "모든 hunk가 이미 검토한 내용과 동일 (반복)"
                text = ""
        items.append({"path": f["path"], "cls": cls, "depth": depth, "reason": reason,
                      "priority": _priority(f["path"], cls), "chars": len(f["text"]),
                      "added": len(f["added"]), "removed": len(f["removed"]), "text": text})
    items.sort(key=lambda it: (it["priority"], it["path"]))
    stats = {"files": len(items), "dup_hunks": dup_hunks,
             "by_depth": {d: sum(1 for it in items if it["depth"] == d) for d in ("full", "scan", "skip")},
             "chars_total": len(diff), "chars_full": sum(len(it["text"]) for it in items),
             "references_checked": refs is not None}
    return {"items": items, "heuristics": heur, "stats": stats}


def manifest(p, limit=400):
    """LLM에 줄 파일 목록 (경로·분류·깊이·사유·크기). 내용은 없음 — 전체 그림용."""
    rows = [f"{it['depth']:4} {it['cls']:9} +{it['added']}/-{it['removed']} {it['path']} — {it['reason']}"
            for it in p["items"][:limit]]
    more = len(p["items"]) - limit
    if more > 0:
        rows.append(f"... 외 {more}개 파일")
    return "\n".join(rows)
