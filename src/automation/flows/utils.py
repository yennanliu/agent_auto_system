import json


def extract_usage(result) -> dict:
    # A Crew has usage_metrics; what kickoff() returns (CrewOutput) has token_usage.
    m = getattr(result, "usage_metrics", None) or getattr(result, "token_usage", None)
    if not m:
        return {}
    return {
        "prompt_tokens":     getattr(m, "prompt_tokens", 0) or 0,
        "completion_tokens": getattr(m, "completion_tokens", 0) or 0,
    }


def parse_json_obj(text: str, key: str) -> dict | None:
    """Best-effort extract a JSON object containing ``key`` from LLM text.
    Tolerates ```json fences and surrounding prose; None if nothing usable."""
    if not text:
        return None
    candidates = [text]
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        candidates.append(text[start:end + 1])
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict) and key in obj:
            return obj
    return None


def parse_verdict(text: str, truthy_words: tuple[str, ...]) -> dict | None:
    """{"relevant": bool, "reason": str} from LLM text; a string ``relevant``
    is true iff it is one of ``truthy_words``. None → caller fails open."""
    obj = parse_json_obj(text, "relevant")
    if obj is not None and isinstance(obj["relevant"], str):
        obj["relevant"] = obj["relevant"].strip().lower() in truthy_words
    return obj
