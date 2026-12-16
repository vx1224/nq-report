"""무료 LLM 여러 곳을 성능 순으로 이어 쓰는 공통 호출 (ai_fund.py · ai_summary.py · update_news.py).

앞 모델이 한도 초과(429)·없음(404) 등으로 안 되면 곧바로 다음 모델로 넘어간다. 키가 없는 회사는 건너뛴다.
모두 OpenAI 호환 chat/completions 형식. 모델 이름 앞의 "회사:" 로 어디에 보낼지 정한다(앞이 없으면 Gemini).
순서를 바꾸려면 저장소 Variables 에 LLM_CHAIN="gemini-3.6-flash,groq:openai/gpt-oss-120b,..." 를 넣는다.
무료 한도·모델 이름은 회사가 수시로 바꾼다 → 404 가 나면 각 콘솔에서 이름을 확인해 LLM_CHAIN 으로 고친다.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import urllib.error

PROVIDERS = {  # 회사: (주소, 키 환경변수)
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "GEMINI_API_KEY"),
    "cerebras": ("https://api.cerebras.ai/v1/chat/completions", "CEREBRAS_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1/chat/completions", "GROQ_API_KEY"),
    "github": ("https://models.github.ai/inference/chat/completions", "GITHUB_TOKEN"),  # GitHub Models (Actions 토큰, models: read)
    "openrouter": ("https://openrouter.ai/api/v1/chat/completions", "OPENROUTER_API_KEY"),
}
# 성능 순 (2026-12 기준 판단): Gemini 3.6 Flash > gpt-oss-120b(Cerebras·Groq 같은 모델, 한도가 따로) > GPT-4.1(GitHub)
# > OpenRouter 무료 모델 > Gemini 3.5 Flash Lite(마지막 예비)
DEFAULT_CHAIN = ["gemini-3.6-flash", "cerebras:gpt-oss-120b", "groq:openai/gpt-oss-120b", "github:openai/gpt-4.1",
                 "openrouter:openai/gpt-oss-120b:free", "gemini-3.5-flash-lite"]
SKIP_CODES = {400, 401, 403, 404, 413, 429}  # 같은 모델로 다시 해도 안 됨 → 다음 모델로


def split(spec: str) -> tuple[str, str]:
    head, _, rest = spec.partition(":")
    return (head, rest) if rest and head in PROVIDERS else ("gemini", spec)


def chain() -> list[str]:
    """쓸 수 있는(키가 있는) 모델만, 순서대로."""
    raw = [m.strip() for m in os.environ.get("LLM_CHAIN", "").split(",") if m.strip()] or DEFAULT_CHAIN
    return [m for m in raw if os.environ.get(PROVIDERS[split(m)[0]][1], "").strip()]


def _post(url: str, key: str, body: dict) -> tuple[str, str]:
    """키가 명령줄에 보이지 않게 헤더는 임시 파일로 curl 에 넘긴다. (응답 본문, HTTP 코드)"""
    with tempfile.NamedTemporaryFile("w", suffix=".hdr", delete=False) as h:
        h.write(f"Authorization: Bearer {key}\nContent-Type: application/json\n")
        hdr = h.name
    try:
        p = subprocess.run(["curl", "-sS", "--max-time", "120", "-X", "POST", url, "-H", f"@{hdr}",
                            "--data-binary", "@-", "-w", "\n__HTTP__%{http_code}"],
                           input=json.dumps(body), capture_output=True, text=True, encoding="utf-8")
    finally:
        os.unlink(hdr)
    if p.returncode != 0:
        raise RuntimeError(f"curl 오류 {p.returncode}: {p.stderr.strip()[:150]}")
    raw, _, code = p.stdout.rpartition("\n__HTTP__")
    return raw, code


def call(spec: str, messages: list, temperature: float = 0.3, max_tokens: int = 3000, json_mode: bool = False) -> str:
    """응답 글. 실패하면 urllib.error.HTTPError(.code) 또는 RuntimeError."""
    provider, model = split(spec)
    url, env = PROVIDERS[provider]
    body = {"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    raw, code = _post(url, os.environ.get(env, "").strip(), body)
    if code == "400" and json_mode:  # JSON 모드를 모르는 모델이면 빼고 한 번 더 (답은 어차피 글에서 JSON 을 찾아 쓴다)
        body.pop("response_format")
        raw, code = _post(url, os.environ.get(env, "").strip(), body)
    if code != "200":
        raise urllib.error.HTTPError(url, int(code or 0), f"{spec}: {raw[:200]}", None, None)
    try:
        return json.loads(raw)["choices"][0]["message"]["content"] or ""
    except Exception:
        raise RuntimeError(f"{spec} 예상과 다른 응답: {raw[:200]!r}")


def self_check():
    assert split("gemini-3.6-flash") == ("gemini", "gemini-3.6-flash")
    assert split("openrouter:openai/gpt-oss-120b:free") == ("openrouter", "openai/gpt-oss-120b:free")
    assert split("github:openai/gpt-4.1") == ("github", "openai/gpt-4.1")
    old = dict(os.environ)
    try:
        for _, env in PROVIDERS.values():
            os.environ.pop(env, None)
        os.environ.pop("LLM_CHAIN", None)
        os.environ["GEMINI_API_KEY"], os.environ["GROQ_API_KEY"] = "a", "b"
        assert chain() == ["gemini-3.6-flash", "groq:openai/gpt-oss-120b", "gemini-3.5-flash-lite"]
    finally:
        os.environ.clear(); os.environ.update(old)


if __name__ == "__main__":
    self_check()
    print("쓸 수 있는 모델 순서:", chain() or "(키 없음)")
