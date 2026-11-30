"""
MiniMax H3 Official Prompt Rewriter for EasyColab.

Reads the locally installed official `h3-prompt-writing` skill guide
(~/.gemini/config/skills/h3-prompt-writing/references/base-en.txt) and rewrites
plain user descriptions into the official MiniMax H3 structured prompt format
using either EasyColab's connected cloud Qwen3.8-27B OpenAI-compatible gateway
or a user-configured OpenAI-compatible API endpoint.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from windows_app.models import tr


class H3RewriteConfigError(RuntimeError):
    """Raised when no LLM backend is available for H3 prompt rewriting."""


_FALLBACK_H3_GUIDE = """# MiniMax H3 Prompt Structure
Output ONLY the final MiniMax H3 prompt using these exact section names and order:
- For I2VA, first line: For the target video, at 0.00 seconds into the target video, <Picture 1> (from [Shot 1]) is fully referenced.
- For FL2VA, first line: How the reference pictures align with the target video — Picture 1 (from Shot 1) aligns with the 0.00-second mark of the target video; Picture 2 (from Shot N) aligns with the S.SS-second mark of the target video.
- For L2VA, first line: How the reference pictures align with the target video — <Picture 1> (from [Shot N]) aligns with the S.SS-second mark of the target video.
- For T2VA, omit the alignment line and start directly with integrated_multimodal_description.

integrated_multimodal_description: [Shot 1] <style, composition, subjects, scene, actions, camera motion, dialogue with (S1) and <d>[Language] ...</d>>

overall_soundscape: <1-4 English sentences summarizing ambient, physical action, and non-verbal sounds; or N/A if complete silence>

non_diegetic_music: <1-3 English sentences describing instrumentation, tempo, rhythm, and dynamics; or N/A>
"""


def find_h3_skill_dir() -> Optional[Path]:
    """Locate the installed official h3-prompt-writing skill directory."""
    candidates: List[Path] = []
    env_dir = os.environ.get("EASYCOLAB_H3_SKILL_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    home = Path.home()
    candidates.extend(
        [
            home / ".gemini" / "config" / "skills" / "h3-prompt-writing",
            home / ".claude" / "skills" / "h3-prompt-writing",
        ]
    )
    for path in candidates:
        if (path / "references" / "base-en.txt").is_file() or (path / "SKILL.md").is_file():
            return path
    return None


def load_h3_guide() -> str:
    """Read the official H3 prompt writing guide from local skill files."""
    skill_dir = find_h3_skill_dir()
    if skill_dir is not None:
        base_guide = skill_dir / "references" / "base-en.txt"
        if base_guide.is_file():
            text = base_guide.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                return text
        skill_md = skill_dir / "SKILL.md"
        if skill_md.is_file():
            text = skill_md.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                return text
    return _FALLBACK_H3_GUIDE


def detect_h3_mode(task_mode_id: str, has_first_frame: bool, has_last_frame: bool) -> str:
    """Determine MiniMax H3 prompt mode (T2VA / I2VA / FL2VA / L2VA)."""
    mode = (task_mode_id or "").strip().lower()
    if mode in {"fl2va", "i2v", "i2va", "l2va"}:
        if has_first_frame and has_last_frame:
            return "FL2VA"
        if has_first_frame:
            return "I2VA"
        if has_last_frame:
            return "L2VA"
    return "T2VA"


def is_already_h3_formatted(text: str) -> bool:
    """Check whether a prompt already follows the official H3 three-field format."""
    low = (text or "").lower()
    return (
        "integrated_multimodal_description:" in low
        and "overall_soundscape:" in low
        and "non_diegetic_music:" in low
    )


def _normalize_chat_completions_url(raw_url: str) -> str:
    url = raw_url.strip().rstrip("/")
    if not url:
        return "https://api.openai.com/v1/chat/completions"
    if url.endswith("/chat/completions"):
        return url
    if url.endswith("/v1"):
        return f"{url}/chat/completions"
    return f"{url}/v1/chat/completions"


def resolve_rewrite_endpoint(
    *,
    is_connected: bool,
    normalized_base_url: str,
    is_qwen_loaded: bool,
    loaded_model_ids: List[str],
    api_key_enabled: bool,
    api_access_key: str,
    settings: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str, str, str]:
    """
    Resolve the LLM endpoint for H3 prompt rewriting.

    Priority:
      1. Connected EasyColab cloud Qwen3.8-27B OpenAI-compatible gateway.
      2. OpenAI-compatible API configured via env vars or settings.json:
         EASYCOLAB_REWRITE_API_URL / EASYCOLAB_REWRITE_API_KEY / EASYCOLAB_REWRITE_MODEL
         (or OPENAI_BASE_URL / OPENAI_API_KEY / OPENAI_MODEL).

    Returns:
      (chat_completions_url, api_key, model_name, source_label)
    """
    if is_connected and normalized_base_url and is_qwen_loaded:
        if "qwen38_27b_gguf" in loaded_model_ids and "qwen38_27b" not in loaded_model_ids:
            model_name = "unsloth/Qwen3.8-27B-GGUF"
        else:
            model_name = "Qwen/Qwen3.8-27B"
        key = api_access_key if api_key_enabled else "sk-no-key-required"
        return (
            f"{normalized_base_url.rstrip('/')}/v1/chat/completions",
            key,
            model_name,
            f"Colab {model_name}",
        )

    cfg = settings or {}
    custom_url = (
        os.environ.get("EASYCOLAB_REWRITE_API_URL")
        or str(cfg.get("h3RewriteApiUrl") or "")
        or os.environ.get("OPENAI_BASE_URL")
        or ""
    ).strip()
    custom_key = (
        os.environ.get("EASYCOLAB_REWRITE_API_KEY")
        or str(cfg.get("h3RewriteApiKey") or "")
        or os.environ.get("OPENAI_API_KEY")
        or ""
    ).strip()
    custom_model = (
        os.environ.get("EASYCOLAB_REWRITE_MODEL")
        or str(cfg.get("h3RewriteModel") or "")
        or os.environ.get("OPENAI_MODEL")
        or "gpt-4o-mini"
    ).strip()

    if custom_key or custom_url:
        endpoint = _normalize_chat_completions_url(custom_url or "https://api.openai.com/v1")
        return (
            endpoint,
            custom_key or "sk-no-key-required",
            custom_model,
            f"API ({custom_model})",
        )

    raise H3RewriteConfigError(
        tr(
            "未检测到可用的改写 LLM：请先连接 Colab 并加载 Qwen3.8-27B 到显存，"
            "或在环境变量中配置 EASYCOLAB_REWRITE_API_URL / EASYCOLAB_REWRITE_API_KEY / EASYCOLAB_REWRITE_MODEL（或 OPENAI_API_KEY）。",
            "No LLM backend available for H3 prompt rewriting: connect to Colab and load Qwen3.8-27B into VRAM, "
            "or set EASYCOLAB_REWRITE_API_URL / EASYCOLAB_REWRITE_API_KEY / EASYCOLAB_REWRITE_MODEL (or OPENAI_API_KEY).",
        )
    )


def clean_llm_h3_output(raw_text: str) -> str:
    """Strip reasoning tags and markdown code fences from LLM output."""
    text = (raw_text or "").strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*\n?", "", text)
        text = re.sub(r"\n?```\s*$", "", text)
    return text.strip()


def build_h3_rewrite_messages(
    *,
    visual_prompt: str,
    soundscape_prompt: str,
    music_prompt: str,
    mode: str,
    duration_sec: float,
    guide_text: Optional[str] = None,
) -> List[Dict[str, str]]:
    """Build system & user messages for OpenAI-compatible chat completions."""
    guide = guide_text if guide_text is not None else load_h3_guide()
    system_prompt = (
        "You are an expert MiniMax H3 video prompt writer.\n"
        "Rewrite the user's request strictly following the official MiniMax H3 Prompt Writing Guide below.\n"
        "Rules:\n"
        "1. Output ONLY the final formatted H3 prompt text — no explanations, no commentary, no markdown code fences.\n"
        "2. Preserve exact official field names and order: integrated_multimodal_description, overall_soundscape, non_diegetic_music.\n"
        "3. For I2VA / FL2VA / L2VA, include the exact required first-line alignment instruction followed by one blank line.\n"
        "4. Write descriptions in vivid, concrete English (preserve any verbatim non-English dialogue inside <d>[Language] ...</d> and on-screen text in double quotes).\n\n"
        "=== OFFICIAL MINIMAX H3 PROMPT WRITING GUIDE ===\n"
        f"{guide}"
    )

    user_parts = [
        f"Target Mode: {mode}",
        f"Target Duration: {duration_sec:.2f} seconds",
        f"Visual / Scene Intent:\n{visual_prompt.strip()}",
    ]
    if soundscape_prompt.strip():
        user_parts.append(f"Soundscape / Dialogue Intent:\n{soundscape_prompt.strip()}")
    if music_prompt.strip():
        user_parts.append(f"Background Music Intent:\n{music_prompt.strip()}")
    user_parts.append("Rewrite this into the exact official MiniMax H3 prompt format now.")

    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]


def rewrite_h3_prompt(
    *,
    visual_prompt: str,
    soundscape_prompt: str = "",
    music_prompt: str = "",
    task_mode_id: str = "t2va",
    has_first_frame: bool = False,
    has_last_frame: bool = False,
    duration_sec: float = 5.0,
    is_connected: bool = False,
    normalized_base_url: str = "",
    is_qwen_loaded: bool = False,
    loaded_model_ids: Optional[List[str]] = None,
    api_key_enabled: bool = True,
    api_access_key: str = "",
    settings: Optional[Dict[str, Any]] = None,
    timeout: int = 90,
) -> Tuple[str, str]:
    """
    Synchronously rewrite a user prompt into official MiniMax H3 format.

    Returns:
      (rewritten_prompt, backend_source_label)
    """
    raw_visual = (visual_prompt or "").strip()
    if not raw_visual:
        raise ValueError(
            tr(
                "请先在视觉提示词框中输入内容，再进行 H3 规范改写。",
                "Please enter a visual prompt before rewriting to H3 format.",
            )
        )

    endpoint, api_key, model_name, source_label = resolve_rewrite_endpoint(
        is_connected=is_connected,
        normalized_base_url=normalized_base_url,
        is_qwen_loaded=is_qwen_loaded,
        loaded_model_ids=loaded_model_ids or [],
        api_key_enabled=api_key_enabled,
        api_access_key=api_access_key,
        settings=settings,
    )

    mode = detect_h3_mode(task_mode_id, has_first_frame, has_last_frame)
    messages = build_h3_rewrite_messages(
        visual_prompt=raw_visual,
        soundscape_prompt=soundscape_prompt,
        music_prompt=music_prompt,
        mode=mode,
        duration_sec=duration_sec,
    )

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    payload = {
        "model": model_name,
        "messages": messages,
        "temperature": 0.4,
        "max_tokens": 1600,
        "stream": False,
    }

    resp = requests.post(endpoint, headers=headers, json=payload, timeout=timeout)
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:240]}")

    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(tr("LLM 未返回有效候选结果。", "LLM returned no choices."))
    msg = choices[0].get("message") or {}
    content = str(msg.get("content") or "")
    cleaned = clean_llm_h3_output(content)
    if not cleaned:
        raise RuntimeError(tr("LLM 返回了空提示词。", "LLM returned an empty rewritten prompt."))
    return cleaned, source_label
