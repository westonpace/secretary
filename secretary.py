#!/usr/bin/env python3
"""
secretary.py - Summarize GitHub notifications from the last 24 hours.

Usage:
  python secretary.py                # fetch + summarize
  python secretary.py --fetch-only   # download and save data only
  python secretary.py --summarize-only  # summarize from previously saved data
  python secretary.py --hours 48     # look back further than 24h
  python secretary.py --date 2026-06-10  # summarize a specific saved date
"""

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
import yaml

SCRIPT_DIR = Path(__file__).parent
CONFIG_FILE = SCRIPT_DIR / "config.yaml"
DATA_DIR = SCRIPT_DIR / "data"

# Notification reasons that mean the user is directly involved
RELATED_REASONS = {"review_requested", "mention", "author", "comment", "assign", "team_mention"}


def load_config():
    if not CONFIG_FILE.exists():
        print(f"Error: config.yaml not found.")
        print(f"Copy config.example.yaml to config.yaml and fill in your details.")
        sys.exit(1)

    with open(CONFIG_FILE) as f:
        config = yaml.safe_load(f)

    # Environment variables override config file values
    config["github_token"] = os.environ.get("GITHUB_TOKEN") or config.get("github_token", "")
    config["openai_api_key"] = os.environ.get("OPENAI_API_KEY") or config.get("openai_api_key", "")

    if not config.get("github_token"):
        print("Error: GitHub token not configured. Set GITHUB_TOKEN env var or github_token in config.yaml.")
        sys.exit(1)
    if not config.get("openai_api_key"):
        print("Error: OpenAI API key not configured. Set OPENAI_API_KEY env var or openai_api_key in config.yaml.")
        sys.exit(1)
    if not config.get("github_username"):
        print("Error: github_username not set in config.yaml.")
        sys.exit(1)
    if not config.get("repos"):
        print("Error: no repos listed in config.yaml.")
        sys.exit(1)

    return config


def github_get(url, token, params=None):
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    resp = requests.get(url, headers=headers, params=params, timeout=30)
    resp.raise_for_status()
    return resp.json()


def fetch_all_pages(url, token, params=None):
    results = []
    page = 1
    base_params = dict(params or {})
    base_params["per_page"] = 100
    while True:
        base_params["page"] = page
        page_data = github_get(url, token, params=base_params)
        if not page_data:
            break
        results.extend(page_data)
        if len(page_data) < 100:
            break
        page += 1
    return results


def fetch_notifications(config, hours=24):
    token = config["github_token"]
    username = config["github_username"]
    allowed_repos = set(config.get("repos", []))

    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    print(f"Fetching notifications since {since} ({hours}h lookback)...")

    raw = fetch_all_pages(
        "https://api.github.com/notifications",
        token,
        params={"since": since, "all": "true"},
    )
    print(f"  {len(raw)} total notifications")

    filtered = [n for n in raw if n["repository"]["full_name"] in allowed_repos]
    print(f"  {len(filtered)} from tracked repos: {sorted(allowed_repos)}")

    enriched = []
    for n in filtered:
        item = _enrich_notification(n, token, username)
        if item:
            tag = "[RELATED]" if item["is_related"] else "[watch] "
            print(f"  {tag} {item['repo']}: {item['title'][:70]}")
            enriched.append(item)

    return enriched


def _enrich_notification(notif, token, username):
    subject = notif["subject"]
    subject_url = subject.get("url", "")
    if not subject_url:
        return None

    reason = notif["reason"]
    is_related = reason in RELATED_REASONS

    try:
        details = github_get(subject_url, token)
    except Exception as e:
        print(f"    Warning: could not fetch {subject_url}: {e}")
        details = {}

    item = {
        "repo": notif["repository"]["full_name"],
        "type": subject["type"],
        "title": subject["title"],
        "reason": reason,
        "is_related": is_related,
        "url": details.get("html_url", ""),
        "state": details.get("state", "unknown"),
        "merged": details.get("merged", False),
        "body": _truncate(details.get("body") or "", 800),
        "updated_at": notif.get("updated_at", ""),
        "author": (details.get("user") or {}).get("login", ""),
        "comment_count": details.get("comments", 0),
    }

    # For related items, pull recent comments and (for PRs) reviews
    if is_related or subject["type"] in ("PullRequest", "Issue"):
        comments_url = details.get("comments_url", "")
        if comments_url:
            try:
                all_comments = github_get(comments_url, token, params={"per_page": 100})
                # Check if the user has commented — if so, mark as related
                if any(c["user"]["login"] == username for c in all_comments):
                    item["is_related"] = True
                # Keep only the last 10 comments for the prompt
                recent = all_comments[-10:]
                item["recent_comments"] = [
                    {
                        "author": c["user"]["login"],
                        "body": _truncate(c.get("body") or "", 400),
                        "created_at": c["created_at"],
                    }
                    for c in recent
                ]
            except Exception:
                item["recent_comments"] = []

        if subject["type"] == "PullRequest":
            reviews_url = subject_url + "/reviews"
            try:
                reviews = github_get(reviews_url, token, params={"per_page": 100})
                if any(r["user"]["login"] == username for r in reviews):
                    item["is_related"] = True
                item["reviews"] = [
                    {
                        "author": r["user"]["login"],
                        "state": r["state"],
                        "body": _truncate(r.get("body") or "", 300),
                    }
                    for r in reviews
                    if r.get("state") != "COMMENTED" or r.get("body")
                ]
            except Exception:
                item["reviews"] = []

    return item


def _truncate(text, max_len):
    if len(text) <= max_len:
        return text
    return text[:max_len] + "…"


def save_data(data, date_str):
    DATA_DIR.mkdir(exist_ok=True)
    path = DATA_DIR / f"{date_str}.json"
    with open(path, "w") as f:
        json.dump(data, f, indent=2, default=str)
    print(f"Saved {len(data)} items to {path}")
    return path


def load_data(date_str):
    path = DATA_DIR / f"{date_str}.json"
    if not path.exists():
        print(f"Error: no saved data at {path}")
        sys.exit(1)
    with open(path) as f:
        return json.load(f)


def build_prompt(data, username, date_str):
    related = [d for d in data if d["is_related"]]
    unrelated = [d for d in data if not d["is_related"]]

    lines = [
        f"GitHub notifications summary for: {username}",
        f"Date: {date_str}",
        f"Total items: {len(data)} ({len(related)} directly related, {len(unrelated)} other)",
        "",
    ]

    if related:
        lines.append("=" * 60)
        lines.append("ITEMS DIRECTLY INVOLVING YOU")
        lines.append("=" * 60)
        for item in related:
            state = "merged" if item.get("merged") else item.get("state", "")
            lines.append(f"\n[{item['type']}] [{state.upper()}] {item['repo']} — {item['title']}")
            lines.append(f"  URL: {item['url']}")
            lines.append(f"  Notification reason: {item['reason']}")
            if item.get("author"):
                lines.append(f"  Opened by: {item['author']}")
            if item.get("body"):
                lines.append(f"  Description: {item['body']}")
            if item.get("reviews"):
                lines.append("  Reviews:")
                for r in item["reviews"]:
                    lines.append(f"    {r['author']} [{r['state']}]: {r['body']}")
            if item.get("recent_comments"):
                lines.append(f"  Recent comments ({item['comment_count']} total, showing last {len(item['recent_comments'])}):")
                for c in item["recent_comments"]:
                    lines.append(f"    [{c['author']} at {c['created_at'][:10]}]: {c['body']}")

    if unrelated:
        lines.append("\n" + "=" * 60)
        lines.append("OTHER ACTIVITY (you are subscribed but not directly involved)")
        lines.append("=" * 60)
        by_repo = {}
        for item in unrelated:
            by_repo.setdefault(item["repo"], []).append(item)
        for repo, items in sorted(by_repo.items()):
            lines.append(f"\n{repo}:")
            for item in items:
                state = "merged" if item.get("merged") else item.get("state", "")
                lines.append(f"  [{item['type']}] [{state}] {item['title']} — {item['url']}")

    return "\n".join(lines)


def summarize(data, config, date_str):
    username = config["github_username"]
    api_key = config["openai_api_key"]
    model = config.get("openai_model", "gpt-4o")

    prompt_content = build_prompt(data, username, date_str)

    system_prompt = (
        f"You are a developer assistant summarizing GitHub activity for {username}.\n\n"
        "Structure your response as follows:\n\n"
        "## Action Items\n"
        "List anything that needs the user's attention (review requests, questions directed at them, "
        "PRs awaiting their merge, etc.). Be direct about what action is needed.\n\n"
        "## Your PRs & Threads\n"
        "For each PR or issue the user is directly involved in, give a 2-4 sentence summary: "
        "current state, key discussion points, and whether anything is blocking progress.\n\n"
        "## Other Activity\n"
        "Every PR and issue must appear here with at least one line — do not skip or collapse any. "
        "Group items by theme (e.g. 'Index improvements', 'Bug fixes', 'Python bindings', "
        "'Object store / I/O', 'Deps & chores') rather than by repository. "
        "Within each theme, one line per item: include the repo#number, title, and state (open/merged/closed). "
        "If an item doesn't fit a theme group, put it under 'Misc'.\n\n"
        "Be concise. Use repo#number style references (e.g. lance-format/lance#1234 or lancedb/lancedb#567). "
        "If there are no action items, say so clearly."
    )

    print(f"\nSummarizing {len(data)} items with {model}...")

    resp = requests.post(
        "https://api.openai.com/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt_content},
            ],
            "temperature": 0.2,
        },
        timeout=120,
    )
    resp.raise_for_status()

    result = resp.json()
    summary = result["choices"][0]["message"]["content"]
    usage = result.get("usage", {})

    print(f"({usage.get('prompt_tokens', '?')} prompt + {usage.get('completion_tokens', '?')} completion tokens)\n")
    print("=" * 70)
    print(summary)
    print("=" * 70)


def main():
    parser = argparse.ArgumentParser(
        description="Download and summarize GitHub notifications.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fetch-only", action="store_true", help="Download and save data, skip summarization")
    mode.add_argument("--summarize-only", action="store_true", help="Summarize previously saved data, skip fetching")
    parser.add_argument("--hours", type=int, default=None, help="Hours to look back (default: 24, or config value)")
    parser.add_argument("--date", help="Date of saved data to summarize, YYYY-MM-DD (default: today)")
    args = parser.parse_args()

    config = load_config()
    date_str = args.date or datetime.now().strftime("%Y-%m-%d")
    hours = args.hours or config.get("hours", 24)

    if args.summarize_only:
        data = load_data(date_str)
        summarize(data, config, date_str)
    elif args.fetch_only:
        data = fetch_notifications(config, hours=hours)
        save_data(data, date_str)
    else:
        data = fetch_notifications(config, hours=hours)
        save_data(data, date_str)
        summarize(data, config, date_str)


if __name__ == "__main__":
    main()
