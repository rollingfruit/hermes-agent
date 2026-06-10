"""Small LLM client used by GM Agent disclosure review."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home


def _env_paths() -> list[Path]:
    paths: list[Path] = [get_hermes_home() / ".env", Path.cwd() / ".env"]
    try:
        repo_root = Path(__file__).resolve().parents[3]
        paths.append(repo_root / ".env")
    except IndexError:
        pass

    unique: list[Path] = []
    seen: set[Path] = set()
    for path in paths:
        resolved = path.resolve()
        if resolved not in seen:
            unique.append(path)
            seen.add(resolved)
    return unique


def load_env_value(*keys: str) -> str:
    """Load the first configured value from process env or Hermes/repo .env files.

    The deployment currently has both canonical keys such as OPENROUTER_API_KEY
    and legacy root .env keys such as apikey/openai-baseurl. Keep this reader
    tolerant so GM review can share the same secret file as the rest of Hermes.
    """
    normalized_keys = [key.strip() for key in keys if key and key.strip()]
    for key in normalized_keys:
        value = os.getenv(key, "").strip()
        if value:
            return value
    lower_keys = {key.lower() for key in normalized_keys}

    for env_path in _env_paths():
        if not env_path.exists():
            continue
        value = _load_env_file_value(env_path, lower_keys)
        if value:
            return value
    return ""


def _canonical_provider(value: str) -> str:
    normalized = (value or "").strip().lower().replace("_", "-")
    return {
        "azure": "azure-openai",
        "modelarts-maas": "modelarts",
    }.get(normalized, normalized)


def _llm_provider() -> str:
    return _canonical_provider(
        load_env_value("GM_LLM_PROVIDER", "HERMES_LLM_PROVIDER", "LLM_PROVIDER", "HERMES_INFERENCE_PROVIDER")
        or "openrouter"
    )


def _provider_api_key(provider: str) -> str:
    if provider == "azure-openai":
        return load_env_value("GM_LLM_API_KEY", "HERMES_LLM_API_KEY", "LLM_API_KEY", "AZURE_OPENAI_API_KEY")
    if provider == "modelarts":
        return load_env_value("GM_LLM_API_KEY", "HERMES_LLM_API_KEY", "LLM_API_KEY", "MODELARTS_API_KEY", "OPENAI_API_KEY", "apikey")
    return load_env_value(
        "GM_LLM_API_KEY",
        "GM_OPENROUTER_API_KEY",
        "HERMES_LLM_API_KEY",
        "LLM_API_KEY",
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "apikey",
    )


def _provider_base_url(provider: str) -> str:
    if provider == "azure-openai":
        return (
            load_env_value("GM_LLM_BASE_URL", "HERMES_LLM_BASE_URL", "LLM_BASE_URL", "AZURE_OPENAI_ENDPOINT")
            or "https://taden-mfzdue3u-swedencentral.cognitiveservices.azure.com/"
        ).rstrip("/")
    if provider == "modelarts":
        return (
            load_env_value("GM_LLM_BASE_URL", "HERMES_LLM_BASE_URL", "LLM_BASE_URL", "MODELARTS_BASE_URL", "OPENAI_BASE_URL", "openai-baseurl")
            or "https://api.modelarts-maas.com/v2"
        ).rstrip("/")
    return (
        load_env_value(
            "GM_LLM_BASE_URL",
            "GM_OPENROUTER_BASE_URL",
            "HERMES_LLM_BASE_URL",
            "LLM_BASE_URL",
            "OPENROUTER_BASE_URL",
            "OPENAI_BASE_URL",
            "openai-baseurl",
        )
        or "https://openrouter.ai/api/v1"
    ).rstrip("/")


def _load_env_file_value(env_path: Path, lower_keys: set[str]) -> str:
    try:
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip().lower() in lower_keys:
                return v.strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


async def classify_with_openrouter(
    *,
    model: str,
    prompt: str,
    timeout_seconds: float = 12.0,
) -> dict[str, Any]:
    """Return a normalized JSON classification from an OpenAI-compatible model."""
    provider = _llm_provider()
    api_key = _provider_api_key(provider)
    if not api_key:
        raise RuntimeError(f"{provider} API key is not configured")
    base_url = _provider_base_url(provider)

    import aiohttp

    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a disclosure-governance classifier. "
                    "Return compact JSON only: "
                    "{\"decision\":\"allow|ask_owner|deny\","
                    "\"risk\":0.0,\"reason\":\"...\",\"labels\":[\"...\"]}."
                ),
            },
            {"role": "user", "content": prompt},
        ],
    }
    if provider == "azure-openai":
        payload["max_completion_tokens"] = 300
    else:
        payload["temperature"] = 0
        payload["max_tokens"] = 300
    headers = {"Content-Type": "application/json"}
    if provider == "azure-openai":
        headers["api-key"] = api_key
        api_version = load_env_value("GM_AZURE_OPENAI_API_VERSION", "HERMES_LLM_AZURE_API_VERSION", "AZURE_OPENAI_API_VERSION") or "2024-12-01-preview"
        url = (
            f"{base_url}/openai/deployments/{model}/chat/completions"
            f"?api-version={api_version}"
        )
    else:
        headers.update({
            "Authorization": f"Bearer {api_key}",
            "HTTP-Referer": "https://mattermost.local/hermes-gm",
            "X-Title": "Hermes GM Agent",
        })
        url = f"{base_url}/chat/completions"
    async with aiohttp.ClientSession() as session:
        async with session.post(
            url,
            headers=headers,
            json=payload,
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
        ) as resp:
            body = await resp.text()
            if resp.status >= 400:
                raise RuntimeError(f"{provider} HTTP {resp.status}: {body[:200]}")
    data = json.loads(body)
    content = data["choices"][0]["message"]["content"]
    start = content.find("{")
    end = content.rfind("}")
    if start >= 0 and end >= start:
        content = content[start : end + 1]
    parsed = json.loads(content)
    decision = str(parsed.get("decision") or "ask_owner").strip()
    if decision not in ("allow", "ask_owner", "deny"):
        decision = "ask_owner"
    try:
        risk = float(parsed.get("risk") or 0)
    except (TypeError, ValueError):
        risk = 0.5
    labels = parsed.get("labels") if isinstance(parsed.get("labels"), list) else []
    return {
        "decision": decision,
        "risk": max(0.0, min(1.0, risk)),
        "reason": str(parsed.get("reason") or "").strip(),
        "labels": [str(label) for label in labels[:8]],
    }
