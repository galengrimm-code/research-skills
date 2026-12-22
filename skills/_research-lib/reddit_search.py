"""
Reddit thread finder for /research (Pulse mode and "what do real users think").

Reddit's Responsible Builder Policy (reddithelp.com, updated 2026-12-16)
requires Reddit's approval before any automated access to Reddit data, and
reddit.com/robots.txt disallows all crawlers. So this helper never fetches
reddit.com pages, RSS feeds or the *.json endpoints. It works in two tiers:

Tier 1 (always on): find threads through Google, using the Serper and SerpAPI
        keys the skills already have (`site:reddit.com QUERY`). You get each
        thread's title, subreddit, link, date (when Google has one) and
        Google's preview text. Comments are NOT included; the report links to
        the threads so the reader can open them on Reddit.

Tier 2 (off until Reddit approves you): if REDDIT_CLIENT_ID,
        REDDIT_CLIENT_SECRET and REDDIT_USERNAME are set, read the top
        comments of the best few threads through Reddit's official Data API
        (app-only OAuth, read-only). Apply for access with Reddit's
        non-commercial Data API form:
        https://support.reddithelp.com/hc/en-us/requests/new?ticket_form_id=14868593862164
        Each person who installs these skills needs their own approval.

Keys are read from the environment, or else from
~/.claude/skills/deep-research/.env (override with RESEARCH_ENV). Key values
are never printed. Standard library only.

Usage:
    python reddit_search.py "robot mower worth it" --window month
    python reddit_search.py "QUERY" --subreddit lawncare --limit 8
    python reddit_search.py "QUERY" --comments 10 --json

    --window    hour|day|week|month|year|all   (default: all)
    --subreddit NAME                           (limit to one subreddit)
    --limit     N threads to list              (default: 10)
    --engines   serper|serpapi|both            (default: serper, adding
                SerpAPI only when Serper finds fewer than 3 threads)
    --comments  N top comments per thread, Tier 2 only (default: 8;
                0 turns Tier 2 off)
    --max-threads N threads to read comments for, Tier 2 only (default: 5)
    --json      structured output instead of Markdown
"""

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ENV_PATH = os.path.expanduser(
    os.environ.get("RESEARCH_ENV", "~/.claude/skills/deep-research/.env"))
KEYS = ("SERPER_API_KEY", "SERPAPI_KEY", "REDDIT_CLIENT_ID",
        "REDDIT_CLIENT_SECRET", "REDDIT_USERNAME", "REDDIT_USER_AGENT")
TBS = {"hour": "qdr:h", "day": "qdr:d", "week": "qdr:w",
       "month": "qdr:m", "year": "qdr:y", "all": None}
THREAD_RE = re.compile(
    r"^https?://(?:www\.|old\.|new\.|np\.)?reddit\.com/r/([A-Za-z0-9_]+)/comments/([a-z0-9]+)(?:/([^/?#]*))?",
    re.I)
TIMEOUT = 30


def load_keys():
    """Environment first, then the shared .env file. Values stay in memory."""
    found = {k: os.environ.get(k, "").strip() for k in KEYS}
    try:
        with open(ENV_PATH, encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[7:].lstrip()
                name, value = line.split("=", 1)
                name = name.strip()
                if name not in found or found[name]:
                    continue
                value = value.strip()
                if value[:1] in ("'", '"'):
                    end = value.find(value[0], 1)
                    value = value[1:end] if end > 0 else value[1:]
                else:
                    value = value.split()[0] if value.split() else ""
                found[name] = value
    except OSError:
        pass
    return found


def http_json(url, data=None, headers=None, method=None):
    req = urllib.request.Request(url, data=data, headers=headers or {},
                                 method=method)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8")), resp.headers


def error_text(exc):
    """The service's own short error message, if it sent one."""
    try:
        body = json.loads(exc.read().decode("utf-8", "replace"))
        return str(body.get("message") or body.get("error") or "")[:160]
    except Exception:
        return ""


def clean_title(title, sub):
    t = (title or "").strip()
    t = re.sub(r"\s*[-|:]\s*Reddit\s*$", "", t, flags=re.I)
    t = re.sub(r"^\s*r/%s\s+on\s+Reddit:\s*" % re.escape(sub), "", t, flags=re.I)
    t = re.sub(r"\s*:\s*r/%s\s*$" % re.escape(sub), "", t, flags=re.I)
    return t.strip() or title


def to_thread(item, engine):
    m = THREAD_RE.match(item.get("link") or "")
    if not m:
        return None
    sub, post_id, slug = m.group(1), m.group(2).lower(), m.group(3) or ""
    return {
        "title": clean_title(item.get("title"), sub),
        "subreddit": sub,
        "post_id": post_id,
        "url": "https://www.reddit.com/r/%s/comments/%s/%s" % (
            sub, post_id, (slug + "/") if slug else ""),
        "snippet": (item.get("snippet") or "").strip(),
        "date": item.get("date"),
        "engine": engine,
    }


def search_serper(key, q, tbs, num):
    # Serper's free plan refuses num > 10 ("Query pattern not allowed").
    body = {"q": q, "num": min(num, 10)}
    if tbs:
        body["tbs"] = tbs
    data, _ = http_json("https://google.serper.dev/search",
                        data=json.dumps(body).encode(),
                        headers={"X-API-KEY": key,
                                 "Content-Type": "application/json"})
    return [to_thread(i, "serper") for i in data.get("organic", [])]


def search_serpapi(key, q, tbs, num):
    params = {"engine": "google", "q": q, "num": num, "api_key": key}
    if tbs:
        params["tbs"] = tbs
    data, _ = http_json("https://serpapi.com/search.json?" +
                        urllib.parse.urlencode(params))
    if data.get("error"):
        raise RuntimeError(data["error"])
    items = list(data.get("organic_results", []))
    items += data.get("discussions_and_forums", []) or []
    return [to_thread(i, "serpapi") for i in items]


def find_threads(keys, query, window, subreddit, limit, engines, notes):
    site = "site:reddit.com/r/%s" % subreddit if subreddit else "site:reddit.com"
    q = "%s %s" % (site, query)
    tbs = TBS[window]
    num = max(10, min(limit * 2, 20))
    order = {"serper": ["serper"], "serpapi": ["serpapi"],
             "both": ["serper", "serpapi"]}[engines]
    threads, used = {}, []
    for engine in order + (["serpapi"] if engines == "serper" else []):
        if engine in used:
            continue
        if engine == "serpapi" and engines == "serper" and len(threads) >= 3:
            break  # Serper found enough; save SerpAPI's smaller quota
        key = keys["SERPER_API_KEY" if engine == "serper" else "SERPAPI_KEY"]
        if not key:
            notes.append("%s key not set; skipped" % engine)
            continue
        try:
            results = (search_serper if engine == "serper" else search_serpapi)(
                key, q, tbs, num)
            used.append(engine)
        except urllib.error.HTTPError as exc:
            notes.append("%s search failed: HTTP %s %s" % (engine, exc.code, error_text(exc)))
            continue
        except (urllib.error.URLError, RuntimeError, ValueError) as exc:
            notes.append("%s search failed: %s" % (engine, exc))
            continue
        for t in results:
            if t and t["post_id"] not in threads:
                threads[t["post_id"]] = t
    return list(threads.values())[:limit], used


# ---------- Tier 2: official Reddit Data API (only with approved keys) ----------

def user_agent(keys):
    if keys["REDDIT_USER_AGENT"]:
        return keys["REDDIT_USER_AGENT"]
    plat = {"win32": "windows", "darwin": "macos"}.get(sys.platform, sys.platform)
    return "%s:research-skills-reddit:v1.0 (by /u/%s)" % (
        plat, keys["REDDIT_USERNAME"])


def reddit_token(keys, ua):
    basic = base64.b64encode(("%s:%s" % (
        keys["REDDIT_CLIENT_ID"], keys["REDDIT_CLIENT_SECRET"])).encode()).decode()
    data, _ = http_json(
        "https://www.reddit.com/api/v1/access_token",
        data=urllib.parse.urlencode({"grant_type": "client_credentials"}).encode(),
        headers={"Authorization": "Basic " + basic, "User-Agent": ua},
        method="POST")
    if "access_token" not in data:
        raise RuntimeError("no access token in Reddit's reply")
    return data["access_token"]


SKIP_BODIES = {"[deleted]", "[removed]", ""}


def read_thread(token, ua, post_id, n):
    url = ("https://oauth.reddit.com/comments/%s?sort=top&limit=%d&depth=1"
           "&raw_json=1" % (post_id, n * 2))
    data, headers = http_json(url, headers={"Authorization": "bearer " + token,
                                            "User-Agent": ua})
    post = data[0]["data"]["children"][0]["data"]
    comments = []
    for child in data[1]["data"]["children"]:
        c = child.get("data", {})
        if child.get("kind") != "t1" or c.get("stickied") \
                or c.get("author") == "AutoModerator" \
                or c.get("distinguished") == "moderator" \
                or (c.get("body") or "").strip() in SKIP_BODIES:
            continue
        # No usernames: keep only what the report needs.
        comments.append({"score": c.get("score"),
                         "created_utc": c.get("created_utc"),
                         "text": c["body"].strip()[:700]})
        if len(comments) >= n:
            break
    detail = {"score": post.get("score"),
              "num_comments": post.get("num_comments"),
              "created_utc": post.get("created_utc"),
              "post_text": (post.get("selftext") or "").strip()[:1500],
              "top_comments": comments}
    remaining = headers.get("X-Ratelimit-Remaining")
    return detail, float(remaining) if remaining else None


def add_comments(keys, threads, n, max_threads, notes):
    if n <= 0:
        return "off (--comments 0)"
    if not (keys["REDDIT_CLIENT_ID"] and keys["REDDIT_CLIENT_SECRET"]
            and (keys["REDDIT_USERNAME"] or keys["REDDIT_USER_AGENT"])):
        return "off (no Reddit API keys: search results only)"
    ua = user_agent(keys)
    try:
        token = reddit_token(keys, ua)
    except urllib.error.HTTPError as exc:
        return "error (Reddit refused the keys: HTTP %s; is the app approved?)" % exc.code
    except (urllib.error.URLError, RuntimeError, ValueError) as exc:
        return "error (%s)" % exc
    read = 0
    for t in threads[:max_threads]:
        time.sleep(1.1)  # stay well under Reddit's 100 requests a minute
        try:
            detail, remaining = read_thread(token, ua, t["post_id"], n)
        except urllib.error.HTTPError as exc:
            notes.append("Reddit API HTTP %s on %s; stopped" % (exc.code, t["post_id"]))
            break
        except (urllib.error.URLError, ValueError, KeyError, IndexError) as exc:
            notes.append("Reddit API could not read %s: %s" % (t["post_id"], exc))
            continue
        t.update(detail)
        read += 1
        if remaining is not None and remaining < 5:
            notes.append("Reddit rate limit nearly used; stopped early")
            break
    return "on (read %d thread%s)" % (read, "" if read == 1 else "s")


def fmt_date(epoch):
    return time.strftime("%Y-%m-%d", time.gmtime(epoch)) if epoch else None


def markdown(out):
    lines = ['## Reddit threads for "%s" (window: %s)' % (out["query"], out["window"]),
             "",
             "Found through Google (%s). Reddit API: %s." % (
                 ", ".join(out["engines_used"]) or "no engine", out["api"])]
    if not out["api"].startswith("on"):
        lines.append("Previews are Google's short excerpts, not the discussion; "
                     "open the links to read the threads on Reddit.")
    lines.append("")
    if not out["threads"]:
        lines.append("_No Reddit threads found._")
    for i, t in enumerate(out["threads"], 1):
        meta = ["r/" + t["subreddit"]]
        if t.get("date"):
            meta.append(t["date"])
        elif t.get("created_utc"):
            meta.append(fmt_date(t["created_utc"]))
        if t.get("score") is not None:
            meta.append("%s points, %s comments" % (t["score"], t.get("num_comments")))
        lines.append("%d. **%s** (%s)" % (i, t["title"], " · ".join(meta)))
        lines.append("   %s" % t["url"])
        if t.get("snippet"):
            lines.append("   > %s" % t["snippet"].replace("\n", " "))
        if t.get("post_text"):
            lines.append("   Post: %s" % t["post_text"][:400].replace("\n", " "))
        for c in t.get("top_comments", []):
            lines.append("   - (%s) %s" % (c["score"], c["text"][:300].replace("\n", " ")))
    if out["notes"]:
        lines += ["", "Notes: " + "; ".join(out["notes"])]
    return "\n".join(lines)


def main(argv=None):
    # Windows consoles and pipes default to cp1252, which cannot print emoji.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="Find Reddit threads via Google search.")
    p.add_argument("query")
    p.add_argument("--window", choices=list(TBS), default="all")
    p.add_argument("--subreddit")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--engines", choices=["serper", "serpapi", "both"], default="serper")
    p.add_argument("--comments", type=int, default=8)
    p.add_argument("--max-threads", type=int, default=5)
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)

    keys = load_keys()
    if not (keys["SERPER_API_KEY"] or keys["SERPAPI_KEY"]):
        print("reddit_search: set SERPER_API_KEY or SERPAPI_KEY in %s" % ENV_PATH,
              file=sys.stderr)
        return 2
    notes = []
    sub = (a.subreddit or "").removeprefix("r/") or None
    threads, used = find_threads(keys, a.query, a.window, sub,
                                 max(1, a.limit), a.engines, notes)
    api = add_comments(keys, threads, a.comments, max(0, a.max_threads), notes)
    out = {"query": a.query, "window": a.window, "subreddit": sub,
           "engines_used": used, "api": api, "threads": threads, "notes": notes}
    print(json.dumps(out, indent=2) if a.json else markdown(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
