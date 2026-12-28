"""Two matched, single-attempt rounds against a free-tier request reservation.

Run in a disposable copy of the instance with a read-only token. The production
ledger already withholds the full allocation, even if this process crashes.
"""

import json
import os
from pathlib import Path
import tempfile
import time

import collect
import gemini_client as gemini

MODELS = ("gemini-3.6-flash", "gemini-3.8-flash")


def benchmark(config, samples, api_key):
    # Compare extraction alone. The regular deterministic fallback chooses
    # three takes from the long video's two spans for both models.
    config = dict(config, no_retries=True, local_merge=True, request_timeout=90,
                  request_pacing_seconds=max(60, config["request_pacing_seconds"]))
    collect.check_config_budgets(config)
    ledger = gemini.DailyBudget(config)
    costs = [gemini.estimate_request_count(seconds, config) for _, seconds in samples]
    if (costs != [1, 2] or samples[0][0] == samples[1][0]
            or any(not gemini._VIDEO_ID_RE.fullmatch(vid) for vid, _ in samples)
            or not 0 < samples[0][1] <= config["single_request_max_minutes"] * 60
            or samples[1][1] <= config["single_request_max_minutes"] * 60):
        raise ValueError("need one short and one two-span video")
    seconds = 4 * sum(s for _, s in samples)
    if (not ledger.fits(0, 0) or ledger.reserved_requests != 12
            or ledger.reserved_seconds != seconds or seconds > 8 * 3600):
        raise ValueError("missing or invalid reservation for today's quota")
    config.update(daily_request_budget=12, daily_video_hours_budget=8)
    with tempfile.TemporaryDirectory() as tmp:
        meter = gemini.DailyBudget(config, Path(tmp) / "usage.json")
        if meter.day != ledger.day:
            raise ValueError("quota day changed")
        meter.seconds_limit = seconds
        for number, models in enumerate((MODELS, MODELS[::-1]), 1):
            for vid, duration in samples:
                for model in models:
                    before = meter.requests, meter.tokens, meter.invalid_offsets
                    start = time.monotonic()
                    prior_wait = meter.waited
                    result = {"round": number, "model": model, "video": vid}
                    try:
                        takes = gemini.summarize_video(
                            vid, duration, dict(config, gemini_model=model),
                            api_key, budget=meter)
                        result.update(status="ok", takes=takes)
                    except gemini.GeminiError as exc:
                        result.update(status=str(exc))
                    elapsed = time.monotonic() - start - (meter.waited - prior_wait)
                    result.update(api_seconds=round(elapsed, 2),
                                  calls=meter.requests - before[0],
                                  known_tokens=meter.tokens - before[1],
                                  invalid_offsets=meter.invalid_offsets - before[2])
                    # One JSON line, no raw responses or workflow commands.
                    line = json.dumps(result, ensure_ascii=True)
                    print("sample " + gemini._scrub_key(line, api_key), flush=True)
                    if meter.blocked or meter.outages >= 2:
                        raise SystemExit("provider unavailable, comparison incomplete")


if __name__ == "__main__":
    if (os.environ.get("GITHUB_RUN_NUMBER"), os.environ.get("GITHUB_RUN_ATTEMPT")) != ("1", "1"):
        raise SystemExit("only the first manual run is permitted")
    rows = {r["video_id"]: r for r in collect.load_summaries() if r.get("sent")}
    pair = [(vid, rows[vid]["duration_seconds"]) for vid in os.environ["SAMPLES"].split()]
    benchmark(collect.load_config(), pair, os.environ["GEMINI_API_KEY"])
