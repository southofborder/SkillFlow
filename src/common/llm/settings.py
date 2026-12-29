"""Resolve the public settings for one recorded request."""



CONFIG = {"model": "gpt-6.1-sol", "reasoning_effort": "max", "response_format": "json_object"}


def analysis_config(config=None):
    """Resolve the saved public configuration without consulting the environment."""
    if config is not None and (type(config) is not dict or set(config) - set(CONFIG)):
        raise ValueError("Document-guided configuration accepts only model, reasoning_effort, and response_format")
    resolved = {**CONFIG, **({} if config is None else config)}
    if (resolved["model"] != CONFIG["model"] or resolved["response_format"] != "json_object"
            or resolved["reasoning_effort"] not in ("max", "high")):
        raise ValueError("Document-guided configuration requires gpt-6.1-sol, JSON output, and max or high effort")
    return resolved
