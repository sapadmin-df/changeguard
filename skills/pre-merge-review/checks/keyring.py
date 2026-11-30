#!/usr/bin/env python3
"""
keyring.py — Anthropic API 키 순환 (v0.20+)

키 출처 (순서대로):
  ANTHROPIC_API_KEY            주 키 (기존과 동일)
  ANTHROPIC_API_KEYS_FALLBACK  보조 키 목록 — 줄바꿈·쉼표·공백으로 구분

한 키가 **그 키 자체의 문제**로 실패하면 다음 키로 넘어간다:
  401 authentication_error (만료·폐기), 402 billing_error, 403 permission_error,
  400 + "credit balance"(크레딧 소진), "usage limit"/"spend limit"(사용 한도),
  429 가 재시도 후에도 계속될 때(키·조직 한도).
일시 장애(5xx·529·네트워크)나 요청 자체 문제(400 형식 오류·404 모델 없음)는 다른 키로
바꿔도 같으므로 넘어가지 않는다.

기록에는 키 값이 아니라 **슬롯 번호**(0=주 키)와 사유만 남긴다. 여러 스레드(map 단계 병렬
호출)가 같은 KeyRing을 쓴다 — 죽은 키는 모두에게 즉시 제외된다.
"""

import os
import re
import threading

ROTATE_STATUS = {401, 402, 403}
ROTATE_TEXT = ("credit balance", "usage limit", "spend limit", "billing")


def load_keys(env=None):
    env = os.environ if env is None else env
    keys = []
    for k in [env.get("ANTHROPIC_API_KEY", "")] + re.split(r"[\s,]+", env.get("ANTHROPIC_API_KEYS_FALLBACK", "")):
        k = k.strip()
        if k and k not in keys:
            keys.append(k)
    return keys


def should_rotate(status, message):
    m = (message or "").lower()
    if status in ROTATE_STATUS:
        return True
    if status == 400 and any(t in m for t in ROTATE_TEXT):
        return True
    if status == 429:          # 호출자가 재시도를 소진한 뒤에만 올라온다
        return True
    return False


class NoKeysLeft(Exception):
    pass


class KeyRing:
    def __init__(self, keys):
        self._keys = list(keys)
        self._dead = set()
        self._lock = threading.Lock()
        self.rotations = []          # [{"slot": n, "status": 401, "reason": "..."}]
        self.slots_used = set()

    def __len__(self):
        return len(self._keys)

    def current(self):
        """(slot, key) — 살아 있는 첫 키."""
        with self._lock:
            for i, k in enumerate(self._keys):
                if i not in self._dead:
                    return i, k
        raise NoKeysLeft("사용 가능한 API 키 없음 (모든 키가 만료·한도·권한 실패)")

    def retire(self, slot, status, message):
        with self._lock:
            if slot in self._dead:
                return
            self._dead.add(slot)
            self.rotations.append({"slot": slot, "status": status,
                                   "reason": (message or "")[:160]})

    def call(self, fn):
        """fn(api_key) 를 호출. 키 문제로 실패하면 다음 키로 재호출.

        fn 은 실패 시 .status / str() 을 가진 예외를 던진다 (llm-adapter LLMCallError).
        """
        last = None
        while True:
            try:
                slot, key = self.current()
            except NoKeysLeft:
                if last is not None:
                    raise last
                raise
            try:
                out = fn(key)
                with self._lock:
                    self.slots_used.add(slot)
                return out
            except Exception as e:      # noqa: BLE001 — 분류 후 재던짐
                status = getattr(e, "status", None)
                if status is not None and should_rotate(status, str(e)) and len(self._keys) > 1:
                    self.retire(slot, status, str(e))
                    last = e
                    continue
                raise

    def summary(self):
        return {"keys": len(self._keys), "slots_used": sorted(self.slots_used),
                "rotations": list(self.rotations)}
