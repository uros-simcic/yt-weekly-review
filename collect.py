"""Daily collector: list new videos on the configured channels, summarize
new full episodes, and update the state ledger.

State lifecycle (state/processed.json, keyed by video id):
  queued           -> seen as a regular video, deferred by budgets; NOT
                      terminal. Once queued, a video stays eligible until
                      processed — budget pressure only ever delays it,
                      across days or weeks, never drops it.
  pending_retry    -> retryable video failure or temporary outage. A retry
                      date gates both the listing and the ledger paths.
  summarized       -> terminal; takes appended to state/summaries.json.
  failed_permanent -> terminal after max_attempts_per_video content failures.
  skipped_too_long -> terminal; duration > max_video_hours.
Only the three terminal statuses stop a video from being reprocessed.
The lookback window gates only ENTRY into the queue (it defines "new
video" so the first run doesn't inhale each channel's back catalog);
queued/pending_retry videos remain eligible after their publish date
drifts outside it, and are rebuilt from the ledger if they fall off the
channel's 15-item upload listing before their turn comes.
"""

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
from itertools import zip_longest

import captions
import gemini_client
import youtube_client as yt

# Every value we print that could contain an error message goes through
# scrub() first: urllib exceptions can carry request details, and the
# security rules require that secret values never reach logs.
SECRET_ENV_VARS = ("YT_API_KEY", "GEMINI_API_KEY", "MAIL_USERNAME", "MAIL_APP_PASSWORD", "MAIL_TO")


def scrub(text):
    for name in SECRET_ENV_VARS:
        value = os.environ.get(name)
        if value:
            text = text.replace(value, "<%s>" % name)
    return text


def gh_warning(message):
    """Print a GitHub Actions '::warning::' annotation: surfaces as a
    visible marker on the run's summary page instead of being buried in
    the log, for things worth a human's attention (not routine, expected
    outcomes like a first-attempt retry)."""
    print("::warning::%s" % message, file=sys.stderr)


def load_config(path="config.json"):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


PROCESSED_PATH = os.path.join("state", "processed.json")
SUMMARIES_PATH = os.path.join("state", "summaries.json")

# Only these stop classify() from offering the video again. pending_retry
# is deliberately absent: it must resurface as a normal candidate.
TERMINAL_STATUSES = {"summarized", "failed_permanent", "skipped_too_long"}


def load_processed(path=PROCESSED_PATH):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as exc:
        # Fail loud rather than defaulting to {}: silently treating
        # corrupted state as empty would risk re-summarizing and
        # re-emailing everything already sent. State is version-controlled,
        # so recovery is a git revert, not a code path.
        sys.exit("collect.py: %s is corrupted (%s) — restore it from a "
                 "previous git commit before running again" % (path, exc))


def save_processed(processed, path=PROCESSED_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(processed, f, indent=2, sort_keys=True)
        f.write("\n")


def load_summaries(path=SUMMARIES_PATH):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return []
    except json.JSONDecodeError as exc:
        sys.exit("collect.py: %s is corrupted (%s) — restore it from a "
                 "previous git commit before running again" % (path, exc))


def save_summaries(summaries, path=SUMMARIES_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(summaries, f, indent=2)
        f.write("\n")


def parse_utc(iso):
    """publishedAt is RFC3339 UTC, e.g. 2026-07-08T15:00:04Z."""
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))


def parse_start_date(config):
    """start_date (YYYY-MM-DD) marks the app's launch day: videos
    published before it are permanently out of scope — the app watches
    channels from that day on, it never works through back catalogs."""
    return dt.datetime.fromisoformat(config["start_date"]).replace(
        tzinfo=dt.timezone.utc)


def fmt_duration(seconds):
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return "%d:%02d:%02d" % (h, m, s)


def classify(video, channel, config, processed, cutoff):
    """Return None if the video is a summarization candidate, else the
    skip reason. Order matters only for which reason gets reported."""
    record = processed.get(video["video_id"])
    if record and record.get("status") in TERMINAL_STATUSES:
        return record["status"]
    # These two date tests apply only to videos with no ledger record:
    # anything already queued or awaiting retry stays eligible however
    # old it gets — being over budget must delay a video, never drop it.
    if record is None:
        published = parse_utc(video["published_at"])
        if published < parse_start_date(config):
            return "before start_date"
        if published < cutoff:
            return "outside lookback window"
    if video["is_live_or_upcoming"]:
        return "live/upcoming, not finished"
    if video["duration_seconds"] < channel["min_minutes"] * 60:
        return "shorter than min_minutes=%d" % channel["min_minutes"]
    if video["duration_seconds"] > config["max_video_hours"] * 3600:
        return "skipped_too_long"
    return None


def select_within_budgets(candidates, config, processed, summaries, budget):
    """Deduplicate both sources. Alternate regular work and old recoveries."""
    seen = {s["video_id"] for s in summaries}
    regular, recovery, deferred = [], [], []
    for video in sorted(candidates, key=lambda v: v["published_at"]):
        vid = video["video_id"]
        rec = processed.get(vid, {})
        if vid in seen or rec.get("status") in TERMINAL_STATUSES:
            continue
        seen.add(vid)
        if rec.get("retry_on") and dt.date.fromisoformat(rec["retry_on"]) > budget.day:
            deferred.append(video)
        elif "recovered_attempts" in rec:
            recovery.append(video)
        else:
            regular.append(video)

    # Rotate first priority even when only one large video fits in a day.
    queues = (regular, recovery) if budget.day.toordinal() % 2 else (recovery, regular)
    selected = []
    seconds = requests = 0
    for pair in zip_longest(*queues):
        for video in pair:
            if video is None:
                continue
            duration = video["duration_seconds"]
            cost = gemini_client.estimate_request_count(duration, config)
            if (len(selected) >= config["max_videos_per_run"]
                    or (not budget.blocked and not budget.fits(requests + cost, seconds + duration))):
                deferred.append(video)
                continue
            selected.append(video)
            seconds += duration
            requests += cost
    return selected, deferred, seconds / 3600, requests


def collect_channel(channel, config, processed, cutoff, api_key):
    """List + classify one channel's recent uploads.
    Returns (candidates, skips) where skips is [(video, reason), ...]."""
    channel_id = channel.get("channel_id")
    if not channel_id:
        channel_id = yt.resolve_channel_id(channel["handle"], api_key)
        if not channel_id:
            raise RuntimeError("handle %r did not resolve to a channel" % channel["handle"])
        # Not written back automatically in Phase 1 — printed so it can be
        # pasted into config.json, which saves the lookup on every run.
        print("  note: resolved handle %s -> %s (add \"channel_id\" to config.json)"
              % (channel["handle"], channel_id))

    upload_ids = yt.list_recent_upload_ids(yt.uploads_playlist_id(channel_id), api_key)
    details = yt.fetch_video_details(upload_ids, api_key)

    candidates, skips = [], []
    for video_id in upload_ids:  # preserve newest-first listing order
        video = details.get(video_id)
        if video is None:
            continue  # failed validation; already warned by youtube_client
        reason = classify(video, channel, config, processed, cutoff)
        if reason is None:
            candidates.append(video)
        else:
            skips.append((video, reason))
    return candidates, skips


def queued_from_ledger(processed, seen_ids):
    """Rebuild candidates for queued/pending_retry videos that no longer
    appear in any channel's 15-item upload listing (busy channels roll
    old entries off before a deferred video's turn can come). Without
    this sweep, falling off the listing would silently drop a video the
    never-drop rule promises to process."""
    restored = []
    for video_id, record in processed.items():
        if record.get("status") not in ("queued", "pending_retry"):
            continue
        if video_id in seen_ids:
            continue
        if not all(k in record for k in ("duration_seconds", "published_at",
                                         "channel", "title")):
            # A record written before these fields were stored; while the
            # video is still in the listing it resurfaces normally — warn
            # so the gap can't rot invisibly if it has already rolled off.
            gh_warning("%s is queued but its ledger record predates the "
                       "rebuild fields; it can only resurface via the "
                       "channel listing" % video_id)
            continue
        restored.append({
            "video_id": video_id,
            "title": record["title"],
            "published_at": record["published_at"],
            "duration_seconds": record["duration_seconds"],
            "is_live_or_upcoming": False,
        })
    return restored


def check_config_budgets(config):
    """Every allowed video must fit in a fresh day's budget."""
    if config["chunk_minutes"] <= 0 or config["single_request_max_minutes"] <= 0:
        sys.exit("collect.py: chunk and single request durations must be positive")
    worst_requests = gemini_client.estimate_request_count(
        config["max_video_hours"] * 3600, config)
    if worst_requests > config["daily_request_budget"]:
        sys.exit("collect.py: config error — a %dh video (max_video_hours) needs "
                 "%d requests but daily_request_budget is %d; raise the budget "
                 "or lower max_video_hours"
                 % (config["max_video_hours"], worst_requests,
                    config["daily_request_budget"]))
    if config["max_video_hours"] > config["daily_video_hours_budget"]:
        sys.exit("collect.py: config error — max_video_hours (%d) exceeds "
                 "daily_video_hours_budget (%d); such a video could never be "
                 "scheduled" % (config["max_video_hours"],
                                config["daily_video_hours_budget"]))
    try:
        parse_start_date(config)
    except (KeyError, ValueError):
        sys.exit("collect.py: config error — start_date must be a "
                 "YYYY-MM-DD date (the day the app starts watching)")


def record_failure(record, video_id, err, config, budget):
    if isinstance(err, gemini_client.TemporaryError):
        failures = record.get("outages", 0) + 1
        delay = min(7, 2 ** min(failures - 1, 3))
        retry_on = budget.day + dt.timedelta(days=delay)
        record.update(status="pending_retry", outages=failures,
                      retry_on=retry_on.isoformat(), last_error=str(err))
        gh_warning("%s deferred until %s (%s)" % (video_id, retry_on, err))
    else:
        record["attempts"] += 1
        attempts = record["attempts"] - record.get("recovered_attempts", 0)
        record["status"] = "pending_retry"
        record.pop("retry_on", None)
        record.pop("outages", None)
        record.pop("last_error", None)
        if attempts >= config["max_attempts_per_video"]:
            record["status"] = "failed_permanent"
            record.setdefault("reported", False)
        gh_warning("%s %s after %d attempts: %s"
                   % (video_id, record["status"], attempts, scrub(str(err))))


def process_selected(selected, config, processed, summaries, gemini_key, budget):
    """All selected videos are already queued, including any unstarted tail."""
    for video in selected:
        video_id = video["video_id"]
        record = processed[video_id]
        duration = video["duration_seconds"]
        cost = gemini_client.estimate_request_count(duration, config)
        # A provider stop applies to Gemini only. Keep the rest of the
        # selected queue eligible for local processing.
        caption_only = budget.blocked or budget.outages >= 2
        if not caption_only and not budget.fits(cost, duration):
            continue
        source = "gemini"
        try:
            if caption_only:
                raise gemini_client.StopRun("Gemini paused")
            takes = gemini_client.summarize_video(
                video_id, duration, config, gemini_key, budget=budget)
        except gemini_client.GeminiError as failure:
            if time.monotonic() >= budget.deadline:
                break
            try:
                takes = captions.summarize(video_id, duration, budget.deadline)
            except captions.RateLimited:
                gh_warning("Caption requests rate limited. Remaining videos stay queued.")
                break
            except captions.Unavailable:
                if not caption_only and not isinstance(failure, gemini_client.BudgetExceeded):
                    record_failure(record, video_id, failure, config, budget)
                continue
            source = "youtube_captions"
            print("Recovered %s from public captions" % video_id)
        record.update(status="summarized", attempts=record["attempts"] + 1)
        for key in ("retry_on", "outages", "last_error"):
            record.pop(key, None)
        summaries.append({
            "video_id": video_id, "channel": record["channel"], "title": video["title"],
            "duration_seconds": duration, "published_at": video["published_at"],
            "takes": takes, "sent": False, "source": source,
        })


def run_daily(config, yt_key, gemini_key):
    """The real daily pipeline: list, classify, budget-select, summarize,
    persist state. State is saved even if a later step raises, so
    progress already made is never lost to an unrelated crash."""
    check_config_budgets(config)
    processed = load_processed()
    summaries = load_summaries()
    budget = gemini_client.DailyBudget(config)
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(days=config["lookback_days"])
    print("collect — %s UTC, lookback since %s"
          % (now.strftime("%Y-%m-%d %H:%M"), cutoff.strftime("%Y-%m-%d %H:%M")))

    all_candidates, channel_by_id = [], {}
    for channel in config["channels"]:
        try:
            candidates, skips = collect_channel(channel, config, processed, cutoff, yt_key)
        except Exception as exc:  # noqa: BLE001 — one channel's failure must not kill the run
            gh_warning("channel %r failed: %s" % (channel["name"], scrub(str(exc))))
            continue
        for video in candidates:
            channel_by_id[video["video_id"]] = channel["name"]
        all_candidates.extend(candidates)
        # skipped_too_long is terminal and must be recorded once so the
        # weekly email can mention it exactly one time (reported: false
        # until review.py flips it).
        for video, reason in skips:
            if reason == "skipped_too_long" and video["video_id"] not in processed:
                processed[video["video_id"]] = {
                    "status": "skipped_too_long", "attempts": 0,
                    "channel": channel["name"], "title": video["title"], "reported": False,
                }

    # Videos that fell off their channel's listing while waiting their
    # turn come back from the ledger and compete for the remaining budget.
    restored = queued_from_ledger(processed, {v["video_id"] for v in all_candidates})
    for video in restored:
        channel_by_id[video["video_id"]] = processed[video["video_id"]]["channel"]
    all_candidates.extend(restored)

    try:
        selected, deferred, budget_hours, budget_requests = select_within_budgets(
            all_candidates, config, processed, summaries, budget)
        print("selected %d video(s): %.1fh / %sh video-hours budget, "
              "~%d / %d requests budget, %d deferred"
              % (len(selected), budget_hours, config["daily_video_hours_budget"],
                 budget_requests, config["daily_request_budget"], len(deferred)))
        # Deferral is a promise, not a drop: give every deferred video a
        # ledger record so its eligibility survives the lookback window
        # and the listing rolling over.
        for video in selected + deferred:
            if video["video_id"] not in processed:
                processed[video["video_id"]] = {
                    "status": "queued", "attempts": 0,
                    "channel": channel_by_id[video["video_id"]],
                    "title": video["title"],
                    "duration_seconds": video["duration_seconds"],
                    "published_at": video["published_at"],
                }
        process_selected(selected, config, processed, summaries, gemini_key, budget)
    finally:
        save_processed(processed)
        save_summaries(summaries)


def summarize_one(video_id, config):
    """Phase 2 acceptance test: summarize exactly one video and print the
    takes with code-built timestamp links. Only the daily budget changes."""
    yt_key = os.environ.get("YT_API_KEY")
    gemini_key = os.environ.get("GEMINI_API_KEY")
    if not yt_key or not gemini_key:
        sys.exit("collect.py: --summarize-one needs YT_API_KEY and GEMINI_API_KEY")
    if not yt.VIDEO_ID_RE.match(video_id):
        sys.exit("collect.py: %r is not a valid video id" % video_id)

    check_config_budgets(config)
    video = yt.fetch_video_details([video_id], yt_key).get(video_id)
    if video is None:
        sys.exit("collect.py: video %s not found or failed validation" % video_id)
    print("test video: %s  (%s)" % (video["title"], fmt_duration(video["duration_seconds"])))

    takes = gemini_client.summarize_video(
        video_id, video["duration_seconds"], config, gemini_key, debug=True)
    print("\ntakes:")
    for take in takes:
        # Links are constructed here, by code, from the validated id and an
        # integer — never from model output.
        print("  [%s] %s" % (fmt_duration(take["t_seconds"]), take["text"]))
        print("        https://www.youtube.com/watch?v=%s&t=%d"
              % (video_id, take["t_seconds"]))


def import_reviewed(path, output):
    """Build a new pair of state files offline. Never overwrite live state."""
    with open(path, encoding="utf-8") as f:
        rows = json.load(f)
    if not isinstance(rows, list) or not rows:
        raise ValueError("expected a nonempty array of reviewed summaries")
    # Missing history here could silently erase previously sent summaries.
    if not all(os.path.isfile(p) for p in (PROCESSED_PATH, SUMMARIES_PATH)):
        raise ValueError("both original state files are required")
    processed = load_processed()
    summaries = load_summaries()
    seen = {s["video_id"] for s in summaries}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"video_id", "takes"}:
            raise ValueError("expected only video_id and takes")
        vid = row["video_id"]
        if not isinstance(vid, str) or not yt.VIDEO_ID_RE.fullmatch(vid) or vid in seen:
            raise ValueError("invalid or duplicate video")
        record = processed.get(vid, {})
        if record.get("status") not in ("queued", "pending_retry"):
            raise ValueError("video is not waiting for a summary")
        duration = record.get("duration_seconds")
        takes = row["takes"]
        if (type(duration) is not int or duration <= 0
                or not isinstance(takes, list) or len(takes) != 3):
            raise ValueError("expected a duration and three takes")
        last = -1
        texts = set()
        for take in takes:
            if not isinstance(take, dict) or set(take) != {"t_seconds", "text"}:
                raise ValueError("invalid take fields")
            t, text = take["t_seconds"], take["text"]
            if type(t) is not int or not last < t < duration:
                raise ValueError("timestamps must increase within the video")
            if (not isinstance(text, str) or not 1 <= len(text) <= 160
                    or text.strip() != text or not text.isprintable()
                    or re.search(r"://|www\.|[\w-]+\.[a-z]{2,}\b|@", text, re.I)
                    or text.casefold() in texts):
                raise ValueError("expected distinct plain text without links")
            last = t
            texts.add(text.casefold())
        summaries.append({
            "video_id": vid, "channel": record["channel"], "title": record["title"],
            "duration_seconds": duration, "published_at": record["published_at"],
            "takes": takes, "sent": False, "source": "reviewed_captions",
        })
        record["status"] = "summarized"
        for key in ("retry_on", "outages", "last_error"):
            record.pop(key, None)
        seen.add(vid)
    os.mkdir(output)
    save_summaries(summaries, os.path.join(output, "summaries.json"))
    save_processed(processed, os.path.join(output, "processed.json"))
    print("prepared %d unsent caption summaries" % len(rows))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="list and filter only; no Gemini calls, no state writes")
    mode.add_argument("--summarize-one", metavar="VIDEO_ID",
                      help="summarize one video and print its takes (Phase 2 test)")
    mode.add_argument("--import-reviewed", nargs=2, metavar=("JSON", "NEW_DIR"),
                      help="prepare reviewed caption summaries offline in a new directory")
    args = parser.parse_args()

    if args.import_reviewed:
        import_reviewed(*args.import_reviewed)
        return

    if args.summarize_one:
        try:
            summarize_one(args.summarize_one, load_config())
        except gemini_client.GeminiError as exc:
            sys.exit("collect.py: summarization failed: %s" % scrub(str(exc)))
        return

    yt_key = os.environ.get("YT_API_KEY")
    if not yt_key:
        sys.exit("collect.py: YT_API_KEY environment variable is not set")

    if not args.dry_run:
        gemini_key = os.environ.get("GEMINI_API_KEY")
        if not gemini_key:
            sys.exit("collect.py: GEMINI_API_KEY environment variable is not set")
        run_daily(load_config(), yt_key, gemini_key)
        return

    config = load_config()
    check_config_budgets(config)  # surface a misconfig in dry runs too
    processed = load_processed()
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(days=config["lookback_days"])
    print("dry run — %s UTC, lookback since %s"
          % (now.strftime("%Y-%m-%d %H:%M"), cutoff.strftime("%Y-%m-%d %H:%M")))

    all_candidates = []
    per_channel = []  # (channel, candidates, skips) in config order
    for channel in config["channels"]:
        # One channel failing (bad handle, API hiccup, malformed payload)
        # must never kill the whole run.
        try:
            candidates, skips = collect_channel(channel, config, processed, cutoff, yt_key)
        except Exception as exc:  # noqa: BLE001 — deliberate catch-all at the channel boundary
            gh_warning("channel %r failed: %s" % (channel["name"], scrub(str(exc))))
            per_channel.append((channel, [], []))
            continue
        per_channel.append((channel, candidates, skips))
        all_candidates.extend(candidates)

    restored = queued_from_ledger(processed, {v["video_id"] for v in all_candidates})
    all_candidates.extend(restored)

    selected, deferred, budget_hours, budget_requests = select_within_budgets(
        all_candidates, config, processed, load_summaries(), gemini_client.DailyBudget(config))
    selected_ids = {v["video_id"] for v in selected}

    for channel, candidates, skips in per_channel:
        print("\n%s" % channel["name"])
        if not candidates and not skips:
            print("  (no uploads in listing window)")
        for video in candidates:
            verdict = ("WOULD SUMMARIZE" if video["video_id"] in selected_ids
                       else "deferred (budget, cooldown or duplicate)")
            print("  [%s]  %s  %s  %s  %s" % (verdict, video["video_id"],
                                              video["published_at"],
                                              fmt_duration(video["duration_seconds"]),
                                              video["title"]))
        for video, reason in skips:
            print("  [skip: %s]  %s  %s  %s  %s" % (reason, video["video_id"],
                                                    video["published_at"],
                                                    fmt_duration(video["duration_seconds"]),
                                                    video["title"]))

    if restored:
        print("\ncarried over from the queue (no longer in channel listings):")
        for video in restored:
            verdict = ("WOULD SUMMARIZE" if video["video_id"] in selected_ids
                       else "deferred to next run (budget)")
            print("  [%s]  %s  %s  %s  %s" % (verdict, video["video_id"],
                                              video["published_at"],
                                              fmt_duration(video["duration_seconds"]),
                                              video["title"]))

    print("\ntotals: %d candidate(s), %d selected (%.1fh of %sh video-hours, "
          "~%d of %d requests budget), %d deferred"
          % (len(all_candidates), len(selected), budget_hours,
             config["daily_video_hours_budget"], budget_requests,
             config["daily_request_budget"], len(deferred)))


if __name__ == "__main__":
    main()
