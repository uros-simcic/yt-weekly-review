"""Public English YouTube captions and local, extractive highlights."""

from collections import Counter
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import youtube_client as yt

_ORIGIN = "https://www.youtube.com"
_LIMIT = 4_000_000


class Unavailable(Exception):
    """No usable track. Never expose a signed URL or a provider response."""


class RateLimited(Unavailable):
    """Stop caption requests for this run."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _fetch(path, deadline, body=None):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise Unavailable()
    req = urllib.request.Request(
        _ORIGIN + path, data=json.dumps(body).encode() if body else None,
        headers={"Accept-Language": "en-US", "Content-Type": "application/json"})
    with urllib.request.build_opener(_NoRedirect).open(req, timeout=min(12, remaining)) as resp:
        data = resp.read(_LIMIT + 1)
    if len(data) > _LIMIT or time.monotonic() > deadline:
        raise Unavailable()
    return data


def _track_path(track, video_id):
    # Rebuild on a fixed origin. A remote caption URL must never direct
    # a credential-bearing collector to another host or another video.
    url = urllib.parse.urlsplit(track["baseUrl"])
    query = urllib.parse.parse_qs(url.query, keep_blank_values=True, max_num_fields=100)
    if (url.scheme != "https" or url.netloc != "www.youtube.com"
            or url.path != "/api/timedtext" or url.fragment
            or query.get("v") != [video_id] or query.get("lang") != ["en"]
            or "xpe" in query.get("exp", [])):
        raise Unavailable()
    return url.path + "?" + url.query + ("" if "fmt" in query else "&fmt=json3")


def fetch_captions(video_id, duration, deadline):
    if not yt.VIDEO_ID_RE.fullmatch(video_id) or type(duration) is not int or duration <= 0:
        raise Unavailable()
    player = json.loads(_fetch("/youtubei/v1/player", deadline, {
        "context": {"client": {"clientName": "ANDROID", "clientVersion": "20.10.38",
                               "hl": "en"}}, "videoId": video_id}))
    if (player["playabilityStatus"]["status"] != "OK"
            or player["videoDetails"]["videoId"] != video_id):
        raise Unavailable()
    tracks = player["captions"]["playerCaptionsTracklistRenderer"]["captionTracks"]
    track = next((t for t in sorted(tracks, key=lambda x: x.get("kind") == "asr")
                  if t.get("languageCode") == "en"), None)
    if not track:
        raise Unavailable()
    data = _fetch(_track_path(track, video_id), deadline)
    if b"<!" in data or b"\0" in data or len(data) > _LIMIT:
        raise Unavailable()
    if data.lstrip().startswith(b"{"):
        cues = ((e["tStartMs"], "".join(s.get("utf8", "") for s in e["segs"]))
                for e in json.loads(data)["events"] if e.get("segs"))
    else:
        root = ET.fromstring(data.decode("utf-8"))
        cues = ((cue.attrib["t"], "".join(cue.itertext())) for cue in root.findall("./body/p"))
    lines = []
    for milliseconds, raw in cues:
        seconds = int(milliseconds) // 1000
        value = " ".join(raw.split())
        if value and 0 <= seconds < duration:
            lines.append((seconds, value))
    if (len(lines) < 12 or lines[-1][0] < duration * 0.75
            or any(b[0] < a[0] for a, b in zip(lines, lines[1:]))):
        raise Unavailable()
    return lines


_STOP = set("""that this will from about just some really thing things with your
when like have there what into them their which were would could actually people
they then here more going know been these those think very something because
right where want gonna make much than yeah also kind probably little other getting
doing time does only first""".split())


def _sentences(lines):
    # Keep the first cue of each sentence. A caption can span several cues.
    partial = ""
    start = 0
    for seconds, line in lines:
        for piece in re.split(r"(?<=[.!?])\s+|>>", line):
            if not piece.strip():
                continue
            if not partial:
                start = seconds
            # A very long sentence cannot qualify. Bound concatenation even
            # on unpunctuated tracks.
            if len(partial) <= 151:
                partial = (partial + " " + piece).strip()
            elif piece.endswith((".", "!", "?")):
                partial = ""
                continue
            if partial.endswith((".", "!", "?")):
                if (65 <= len(partial) <= 151 and partial.endswith(".")
                        and partial.isprintable() and not partial.endswith("...")
                        and not re.search(r"[\[\]<>@]|://|www\.|\b[\w-]+\.[a-z]{2,}\b|"
                                          r"\b(?:sponsor|promo code|subscribe|discount|coupon|"
                                          r"check out|click here|you guys|buy now)\b", partial, re.I)):
                    words = set(re.findall(r"[a-z]{4,}", partial.lower())) - _STOP
                    if len(words) >= 5:
                        yield start, partial, words
                partial = ""


def highlights(lines, duration):
    """Prefer complete statements with recurring terms across the video."""
    candidates = list(_sentences(lines))
    counts = Counter(w for _, _, words in candidates for w in words)
    selected, used = [], set()

    def score(item):
        _, sentence, terms = item
        rank = sum(min(12, counts[w]) for w in terms - used) / len(terms) ** 0.5
        if re.search(r"\d|because|instead|means|example|allows|compared", sentence):
            rank *= 1.4
        if re.match(r"^(So|But|And|Yeah|Well|Like|This|It|That|They|I)\b", sentence):
            rank *= 0.65
        if sentence[0].islower() or re.search(r"\b(um|uh|I mean|sort of|I guess|you know)\b", sentence, re.I):
            rank *= 0.35
        return rank

    for part in range(3):
        choices = [item for item in candidates if part * duration <= 3 * item[0] < (part + 1) * duration
                   and len(item[2] - used) >= 3]
        if not choices:
            raise Unavailable()
        offset, sentence, terms = max(choices, key=score)
        used.update(terms)
        selected.append({"t_seconds": offset, "text": "Caption: " + sentence})
    return selected


def summarize(video_id, duration, deadline=None):
    deadline = min(deadline if deadline is not None else float("inf"), time.monotonic() + 25)
    try:
        return highlights(fetch_captions(video_id, duration, deadline), duration)
    except Unavailable:
        raise
    except urllib.error.HTTPError as error:
        error.close()
        if error.code == 429:
            raise RateLimited() from None
    except Exception:
        # Keep malformed tracks, network failures and signed links out of logs.
        pass
    raise Unavailable("public captions unavailable")
