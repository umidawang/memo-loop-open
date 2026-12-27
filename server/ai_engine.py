#!/usr/bin/env python3
"""AI 模型接口：Vertex AI / Gemini / OpenAI 兼容接口，三选一，用户在设置页自己填。

- 生成类（标题、摘要、话题切分、日记）走 call_llm_text / call_llm_json；
- 可选的决策模型（gemini-decision-1）做封闭判断：属于哪一类、是不是外放、有没有待办、该不该进日记。
代码里不带任何 Key 或项目号；都没配时退回本地规则，不联网。
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional

import tabs
from config import env

ADC_PATH = os.path.expanduser("~/.config/gcloud/application_default_credentials.json")

DEFAULT_VERTEX_LOCATION = "global"
DEFAULT_VERTEX_MODEL = "gemini-3.8-flash"
DECISION_MODEL = "gemini-decision-1"

_TOKEN_LOCK = threading.Lock()
_TOKEN_CACHE: Dict[str, Any] = {"access_token": "", "expires_at": 0.0}


def load_vertex_config(settings: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    s = settings or {}
    return {
        "project": str(s.get("vertex_project") or "").strip() or env("GOOGLE_CLOUD_PROJECT"),
        "location": str(s.get("vertex_location") or "").strip() or env("GOOGLE_CLOUD_LOCATION", DEFAULT_VERTEX_LOCATION),
        "model": str(s.get("llm_model") or "").strip() or DEFAULT_VERTEX_MODEL,
    }


def llm_key(settings: Optional[Dict[str, Any]] = None) -> str:
    """设置页填的 Key 优先，其次 .env"""
    s = settings or {}
    return str(s.get("llm_api_key") or "").strip() or env({"gemini": "GEMINI_API_KEY", "openai_compat": "OPENAI_API_KEY"}.get(str(s.get("llm_provider")), "-"))


def load_gemini_api_key(settings: Optional[Dict[str, Any]] = None) -> str:
    """决策模型用的 Key：引擎选的就是 Gemini 时共用，否则看 .env"""
    s = settings or {}
    return llm_key(s) if s.get("llm_provider") == "gemini" else env("GEMINI_API_KEY")


def get_adc_access_token(force_refresh: bool = False) -> str:
    """使用 ~/.config/gcloud/application_default_credentials.json 换取 OAuth2 Access Token 并缓存。"""
    now = time.time()
    with _TOKEN_LOCK:
        if not force_refresh and _TOKEN_CACHE["access_token"] and now < (_TOKEN_CACHE["expires_at"] - 60):
            return str(_TOKEN_CACHE["access_token"])

    if not os.path.isfile(ADC_PATH):
        raise RuntimeError(f"未找到 GCP ADC 凭证文件：{ADC_PATH}，请先运行 gcloud auth application-default login")

    with open(ADC_PATH, "r", encoding="utf-8") as f:
        adc = json.load(f)

    data = urllib.parse.urlencode({
        "client_id": adc["client_id"],
        "client_secret": adc["client_secret"],
        "refresh_token": adc["refresh_token"],
        "grant_type": "refresh_token",
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    token = str(payload.get("access_token") or "")
    expires_in = int(payload.get("expires_in") or 3600)
    if not token:
        raise RuntimeError("无法从 GCP ADC 换取 access_token")

    with _TOKEN_LOCK:
        _TOKEN_CACHE["access_token"] = token
        _TOKEN_CACHE["expires_at"] = time.time() + expires_in
    return token


def _extract_json_block(raw_text: str) -> dict:
    txt = (raw_text or "").strip()
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", txt, re.S)
    if m:
        txt = m.group(1)
    start = txt.find("{")
    end = txt.rfind("}")
    if start >= 0 and end > start:
        return json.loads(txt[start : end + 1])
    return json.loads(txt)


def _vertex_generate(
    settings: Dict[str, Any],
    system_prompt: str,
    user_prompt: str,
    json_mode: bool = False,
    temperature: float = 0.2,
    timeout: int = 60,
) -> str:
    cfg = load_vertex_config(settings)
    project = cfg["project"]
    location = cfg["location"]
    model = cfg["model"]
    token = get_adc_access_token()

    if location == "global":
        host = "https://aiplatform.googleapis.com"
    else:
        host = f"https://{location}-aiplatform.googleapis.com"

    url = (
        f"{host}/v1/projects/{project}/locations/{location}"
        f"/publishers/google/models/{model}:generateContent"
    )
    gen_cfg: Dict[str, Any] = {"temperature": temperature}
    if json_mode:
        gen_cfg["responseMimeType"] = "application/json"

    body = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": gen_cfg,
    }
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "x-goog-user-project": project,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 401:
            token = get_adc_access_token(force_refresh=True)
            headers["Authorization"] = f"Bearer {token}"
            req = urllib.request.Request(
                url,
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        else:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="ignore")[:300]
            except Exception:
                pass
            raise RuntimeError(f"Vertex AI HTTP {e.code}: {err_body}") from e

    parts = payload["candidates"][0]["content"]["parts"]
    text_parts = [str(p.get("text") or "") for p in parts if not p.get("thought") and p.get("text")]
    if not text_parts:
        text_parts = [str(p.get("text") or "") for p in parts if p.get("text")]
    return "".join(text_parts).strip()


def is_llm_configured(settings: Dict[str, Any]) -> bool:
    provider = str(settings.get("llm_provider") or "local").strip()
    if provider == "vertex_ai":
        return os.path.isfile(ADC_PATH) and bool(load_vertex_config(settings)["project"])
    if provider in ("gemini", "openai_compat"):
        return bool(llm_key(settings))
    return False


def call_llm_text(
    settings: Dict[str, Any],
    system_prompt: str,
    user_prompt: str,
    timeout: int = 60,
    temperature: float = 0.15,
) -> str:
    """统一文本/Markdown生成接口，支持 vertex_ai / gemini / openai_compat。"""
    provider = str(settings.get("llm_provider") or "local").strip()
    if provider == "vertex_ai":
        return _vertex_generate(
            settings, system_prompt, user_prompt,
            json_mode=False, temperature=temperature, timeout=timeout,
        )

    api_key = llm_key(settings)
    model = str(settings.get("llm_model") or "").strip()
    base_url = str(settings.get("llm_base_url") or "").strip().rstrip("/")

    if provider == "local" or not api_key:
        raise RuntimeError("未配置可用 AI 模型")

    if provider == "gemini":
        mdl = model or "gemini-2.5-flash"
        url = (
            f"{base_url}/models/{mdl}:generateContent"
            if base_url
            else f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent"
        )
        body = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": temperature},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return str(payload["candidates"][0]["content"]["parts"][0]["text"]).strip()

    mdl = model or "gpt-4o-mini"
    endpoint = f"{base_url}/chat/completions" if base_url else "https://api.openai.com/v1/chat/completions"
    if endpoint.endswith("/chat/completions/chat/completions"):
        endpoint = base_url
    body = {
        "model": mdl,
        "temperature": temperature,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return str(payload["choices"][0]["message"]["content"]).strip()


def call_llm_json(
    settings: Dict[str, Any],
    system_prompt: str,
    user_prompt: str,
    timeout: int = 55,
) -> dict:
    """统一 JSON 结构化生成接口，支持 vertex_ai / gemini / openai_compat。"""
    provider = str(settings.get("llm_provider") or "local").strip()
    if provider == "vertex_ai":
        raw = _vertex_generate(
            settings, system_prompt, user_prompt,
            json_mode=True, temperature=0.2, timeout=timeout,
        )
        return _extract_json_block(raw)

    api_key = llm_key(settings)
    model = str(settings.get("llm_model") or "").strip()
    base_url = str(settings.get("llm_base_url") or "").strip().rstrip("/")

    if provider == "local" or not api_key:
        raise RuntimeError("未配置 AI API Key")

    if provider == "gemini":
        mdl = model or "gemini-2.5-flash"
        url = (
            f"{base_url}/models/{mdl}:generateContent"
            if base_url
            else f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent"
        )
        body = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        text = payload["candidates"][0]["content"]["parts"][0]["text"]
        return _extract_json_block(text)

    mdl = model or "gpt-4o-mini"
    endpoint = f"{base_url}/chat/completions" if base_url else "https://api.openai.com/v1/chat/completions"
    if endpoint.endswith("/chat/completions/chat/completions"):
        endpoint = base_url
    body = {
        "model": mdl,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    text = payload["choices"][0]["message"]["content"]
    return _extract_json_block(text)


# =====================================================================
# Gemini Decision 1 (v1beta/decisions)
# =====================================================================

def call_decision_model(
    input_data: Any,
    questions: Dict[str, Any],
    settings: Optional[Dict[str, Any]] = None,
    timeout: int = 25,
) -> Dict[str, Any]:
    """调用 gemini-decision-1 评估封闭式问题（零输出 token，返回校准概率）。"""
    api_key = load_gemini_api_key(settings)
    if not api_key:
        raise RuntimeError("未找到 Gemini API Key（无法调用 gemini-decision-1）")

    url = "https://generativelanguage.googleapis.com/v1beta/decisions"
    payload = {
        "model": DECISION_MODEL,
        "input": input_data,
        "questions": questions,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def decide_block(
    text: str,
    audio_hint: str = "",
    settings: Optional[Dict[str, Any]] = None,
    confidence_threshold: float = 0.72,
) -> Optional[Dict[str, Any]]:
    """使用 gemini-decision-1 对单段或单个话题块进行四维封闭决策：
    - category (用户自己的分类 + 媒体外放，带校准概率和 confidence)
    - is_media (是否手机外放短视频/音频)
    - has_todo (是否包含说话人本人明确需要后续执行的具体待办)
    - is_diary (该不该写进日记)
    """
    if settings and not settings.get("decision_model_enabled", False):
        return None
    clean = (text or "").strip()
    if not clean:
        return None

    context = (f"【声学与声纹提示】{audio_hint}\n\n" if audio_hint else "") + f"【录音转写文本】\n{clean[:8000]}"
    criteria, want = tabs.criteria(), tabs.diary()["category"]
    questions = {
        "category": {
            "type": "choice",
            "instructions": "请判断这段随身录音属于用户的哪一类？",
            "criteria": criteria,
        },
        "is_media": {
            "type": "noul",
            "instructions": "这段录音是否主要是手机/电脑外放的短视频、抖音段子、影视剧、播客或直播声音（而非用户本人的真实对话或自言自语）？",
        },
        "has_todo": {
            "type": "noul",
            "instructions": "这段话中是否包含用户本人明确需要后续去做的具体待办事项（不包括闲聊中的随口一说、别人无关的事、或外放视频内容）？",
        },
        "is_diary": {
            "type": "noul",
            "instructions": f"这段内容是否包含跟「{want}」有关的实质信息？「{want}」指的是：{criteria[want]}",
        },
    }
    try:
        res = call_decision_model(context, questions, settings=settings)
        ans = res.get("answers") or {}
        cat_ans = ans.get("category") or {}
        media_ans = ans.get("is_media") or {}
        todo_ans = ans.get("has_todo") or {}
        diary_ans = ans.get("is_diary") or {}

        category = str(cat_ans.get("choice") or tabs.fallback())
        cat_conf = float(cat_ans.get("confidence") or 0.0)
        cat_probs = {k: round(float(v), 4) for k, v in (cat_ans.get("probabilities") or {}).items()}
        is_media_p = float(media_ans.get("noul") or 0.0)
        has_todo_p = float(todo_ans.get("noul") or 0.0)
        is_diary_p = float(diary_ans.get("noul") or 0.0)

        # 若 is_media 概率极高，优先判为媒体外放
        if is_media_p >= 0.80 and category != tabs.MEDIA:
            category = tabs.MEDIA
            cat_conf = max(cat_conf, is_media_p)

        needs_confirm = cat_conf < confidence_threshold
        return {
            "model": DECISION_MODEL,
            "category": category,
            "confidence": round(cat_conf, 4),
            "probabilities": cat_probs,
            "is_media_prob": round(is_media_p, 4),
            "has_todo_prob": round(has_todo_p, 4),
            "is_diary_prob": round(is_diary_p, 4),
            "needs_confirm": needs_confirm,
        }
    except Exception:
        return None


def get_ai_engine_status(settings: Dict[str, Any]) -> Dict[str, Any]:
    vcfg = load_vertex_config(settings)
    return {
        "vertex_adc_available": os.path.isfile(ADC_PATH),
        "vertex_project": vcfg["project"],
        "vertex_location": vcfg["location"],
        "vertex_default_model": DEFAULT_VERTEX_MODEL,
        "decision_key_available": bool(load_gemini_api_key(settings)),
        "decision_model": DECISION_MODEL,
    }
