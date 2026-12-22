#!/usr/bin/env python3
"""
Automatic "comment-to-DM" growth mechanic for Visual Versatility's Instagram
account: someone comments a trigger keyword (e.g. "price", "link") under one
of our own posts, and we send them an Instagram DM automatically. Same idea
fewchat/ManyChat build whole products around; this is the lightweight,
config-driven version that fits this repo's polling + GitHub Actions setup.

Scope, deliberately: only ever acts on comments under our own recent media,
same restriction as reply_comments.py -- never comments/DMs on other
accounts' posts.

How the DM itself works, per Meta's own rules for Instagram private replies
(developers.facebook.com/docs/messenger-platform/instagram/features/private-replies):
  - A private reply is a REAL DM, not a reply on the comment thread. It is
    sent via POST /{FB_PAGE_ID}/messages with recipient={"comment_id": ...}
    -- the Page's /messages endpoint, not the IG account and not the
    comment's own /replies edge.
  - Meta allows exactly ONE private reply per comment, and only within 7
    days of the comment being posted. A second attempt on the same comment
    errors -- this script dedupes by comment ID (shared ledger with
    reply_comments.py, see below) so it never tries twice.
  - Requires the Page token to have the pages_messaging permission and the
    app to have the instagram_manage_comments permission with Advanced
    Access -- if these aren't yet granted on the Meta app, the send call
    will fail with a permissions error even though everything else here
    works. That's a one-time Meta App Review step, not something this
    script can do for you.
  - This script discovers new comments by POLLING (same GET .../comments
    pattern as reply_comments.py) rather than subscribing to Meta's
    comments webhook. Meta's docs recommend the webhook "to avoid rate
    limiting" and assume it for timing; polling is simpler and fits this
    repo's GitHub-Actions-only architecture, but is less instant. Run this
    workflow often (every 15 min) to keep the delay small and comfortably
    inside the 7-day window.

Comments handled here are added to content/replied_comments.json -- the
SAME ledger reply_comments.py reads -- so a comment that gets a DM never
also gets the normal generic public reply from that other script. Comments
that don't match any trigger are left untouched for reply_comments.py to
handle as usual.

Required environment variables:
  IG_ACCESS_TOKEN  - long-lived Instagram access token (to read comments)
  IG_USER_ID       - Instagram Business Account ID (to list media/comments)
  FB_PAGE_ID       - Facebook Page ID (the /messages endpoint used for DMs
                     is namespaced under the Page, not the IG account)
  FB_PAGE_TOKEN    - Page access token with the pages_messaging permission
"""

import json
import os
import sys
import time

import requests

GRAPH_API = "https://graph.facebook.com/v21.0"
CONTENT_DIR = os.path.join(os.path.dirname(__file__), "..", "content")
REPLIED_PATH = os.path.join(CONTENT_DIR, "replied_comments.json")
DM_SENT_PATH = os.path.join(CONTENT_DIR, "dm_sent.json")
TRIGGERS_PATH = os.path.join(CONTENT_DIR, "dm_triggers.json")
RECENT_MEDIA_COUNT = 10

IG_ACCESS_TOKEN = os.environ.get("IG_ACCESS_TOKEN")
IG_USER_ID = os.environ.get("IG_USER_ID")
FB_PAGE_ID = os.environ.get("FB_PAGE_ID")
FB_PAGE_TOKEN = os.environ.get("FB_PAGE_TOKEN")


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def load_triggers():
    config = load_json(TRIGGERS_PATH, None)
    if config is None:
        raise RuntimeError(f"missing {TRIGGERS_PATH}")
    return config


def match_rule(comment_text, rules):
    text = (comment_text or "").lower()
    for rule in rules:
        if any(k.lower() in text for k in rule.get("keywords", [])):
            return rule
    return None


def get_recent_media():
    resp = requests.get(
        f"{GRAPH_API}/{IG_USER_ID}/media",
        params={"fields": "id,caption", "limit": RECENT_MEDIA_COUNT, "access_token": IG_ACCESS_TOKEN},
    ).json()
    if "error" in resp:
        raise RuntimeError(f"could not list recent posts: {resp['error']}")
    return resp.get("data", [])


def get_comments(media_id):
    resp = requests.get(
        f"{GRAPH_API}/{media_id}/comments",
        params={"fields": "id,text,username,timestamp", "access_token": IG_ACCESS_TOKEN},
    ).json()
    if "error" in resp:
        raise RuntimeError(f"could not read comments: {resp['error']}")
    return resp.get("data", [])


def send_private_reply(comment_id, message):
    """DMs the commenter. This is Meta's 'private reply' -- POST to the
    PAGE's /messages endpoint (not the comment's /replies edge), with the
    comment id identifying the recipient."""
    resp = requests.post(
        f"{GRAPH_API}/{FB_PAGE_ID}/messages",
        data={
            "recipient": json.dumps({"comment_id": comment_id}),
            "message": json.dumps({"text": message}),
            "access_token": FB_PAGE_TOKEN,
        },
    ).json()
    if "message_id" not in resp:
        raise RuntimeError(f"private reply failed: {resp}")
    return resp["message_id"]


def post_public_ack(comment_id, message):
    """Optional public 'Check your DMs!' reply -- same endpoint
    reply_comments.py uses, purely cosmetic/social-proof, not the DM itself."""
    resp = requests.post(
        f"{GRAPH_API}/{comment_id}/replies",
        data={"message": message, "access_token": IG_ACCESS_TOKEN},
    ).json()
    if "id" not in resp:
        raise RuntimeError(f"public ack reply failed: {resp}")
    return resp["id"]


def main():
    triggers = load_triggers()
    if not triggers.get("enabled", True):
        print("comment_to_dm disabled in content/dm_triggers.json -- nothing to do.")
        return

    rules = triggers.get("rules", [])
    public_ack = triggers.get("public_ack_reply", True)
    ack_text = triggers.get("default_ack_text", "Check your DMs! \U0001F4E9")

    handled_ids = set(load_json(REPLIED_PATH, []))
    dm_log = load_json(DM_SENT_PATH, [])
    failures = []

    try:
        media_items = get_recent_media()
    except Exception as e:
        print(f"::error title=Comment-to-DM failed::{str(e)[:400]}")
        print(f"FAILED: {e}", file=sys.stderr)
        sys.exit(1)

    new_dms = 0
    for media in media_items:
        try:
            comments = get_comments(media["id"])
        except Exception as e:
            print(f"[media {media['id']}] failed to fetch comments: {e}", file=sys.stderr)
            failures.append(f"media {media['id']}: {e}")
            continue

        for comment in comments:
            comment_id = comment["id"]
            if comment_id in handled_ids:
                continue

            rule = match_rule(comment.get("text"), rules)
            if rule is None:
                continue  # not a trigger keyword -- leave for reply_comments.py

            username = comment.get("username", "there")
            dm_text = rule["dm_message"].format(username=username)

            try:
                send_private_reply(comment_id, dm_text)
                print(f"[media {media['id']}] DM'd comment {comment_id} from @{username}")
                if public_ack:
                    try:
                        post_public_ack(comment_id, ack_text)
                    except Exception as e:
                        # The DM already went out; a failed public ack is not fatal.
                        print(f"[media {media['id']}] public ack failed for {comment_id}: {e}", file=sys.stderr)

                handled_ids.add(comment_id)
                dm_log.append({
                    "comment_id": comment_id,
                    "media_id": media["id"],
                    "username": username,
                    "matched_keywords": rule.get("keywords", []),
                })
                new_dms += 1
                time.sleep(1)
            except Exception as e:
                print(f"[media {media['id']}] FAILED to DM comment {comment_id}: {e}", file=sys.stderr)
                failures.append(f"comment {comment_id}: {e}")

    # Save first so DMs that DID go out are never retried, then fail the run so the workflow emails the owner.
    save_json(REPLIED_PATH, sorted(handled_ids))
    save_json(DM_SENT_PATH, dm_log)
    print(f"Done. {new_dms} new DM(s) sent.")
    if failures:
        print(f"::error title=Comment-to-DM failed::{len(failures)} problem(s); first: {failures[0][:400]}")
        sys.exit(1)


if __name__ == "__main__":
    missing = [
        name
        for name, val in [
            ("IG_ACCESS_TOKEN", IG_ACCESS_TOKEN),
            ("IG_USER_ID", IG_USER_ID),
            ("FB_PAGE_ID", FB_PAGE_ID),
            ("FB_PAGE_TOKEN", FB_PAGE_TOKEN),
        ]
        if not val
    ]
    if missing:
        print(f"Missing required environment variables: {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)

    main()
