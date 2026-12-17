"""Format workflow run usage for public API responses."""

from decimal import ROUND_HALF_UP, Decimal


def format_public_usage_info(usage_info: dict | None) -> dict | None:
    if not usage_info:
        return None

    return {
        "llm": usage_info.get("llm") or {},
        "tts": usage_info.get("tts") or {},
        "stt": usage_info.get("stt") or {},
        "call_duration_seconds": usage_info.get("call_duration_seconds"),
    }


def format_public_cost_info(
    cost_info: dict | None,
    usage_info: dict | None,
    mode: str | None = None,
) -> dict | None:
    """Return the legacy response shape without doing local cost accounting."""
    duration = None
    if usage_info and usage_info.get("call_duration_seconds") is not None:
        duration = int(round(usage_info.get("call_duration_seconds") or 0))
    elif cost_info and cost_info.get("call_duration_seconds") is not None:
        duration = int(round(cost_info.get("call_duration_seconds") or 0))

    dograh_token_usage = 0
    if cost_info:
        if "dograh_token_usage" in cost_info:
            dograh_token_usage = cost_info.get("dograh_token_usage") or 0
        elif "total_cost_usd" in cost_info:
            # PostgreSQL's numeric round also rounds ties away from zero.
            legacy_tokens = Decimal(str(cost_info["total_cost_usd"])) * 100
            dograh_token_usage = float(
                legacy_tokens.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            )

    if duration is None and dograh_token_usage == 0 and mode != "textchat":
        return None

    result = {
        "dograh_token_usage": dograh_token_usage,
        "call_duration_seconds": duration,
    }

    # Text chat does not incur telephony/STT/TTS minute costs
    if mode == "textchat":
        result["charge_usd"] = 0.0
        result["total_cost_usd"] = 0.0
        result["rate_per_minute"] = 0.0
        result["rates"] = {"rate_per_minute": 0.0}

    # Include actual billing fields if available
    if cost_info:
        for extra_key in (
            "charge_usd",
            "total_cost_usd",
            "llm_cost_usd",
            "platform_fee_usd",
            "total_tokens",
            "prompt_tokens",
            "completion_tokens",
            "rate_per_minute",
            "rates",
            "charged_to",
            "plan_credits_deducted",
            "wallet_cost_usd",
        ):
            if cost_info.get(extra_key) is not None:
                result[extra_key] = cost_info[extra_key]

    return result


