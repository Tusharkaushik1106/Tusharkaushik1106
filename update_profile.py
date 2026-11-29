#!/usr/bin/env python3
"""Render the neofetch-style profile card: dark_mode.svg and light_mode.svg.

What it shows comes from three files next to this script:
  profile.json      the text rows (edit this to change what the card says)
  ascii.txt         the portrait (regenerate with tools/make_ascii.py)
  cache/stats.json  last known GitHub numbers, so unchanged repos are not re-read

Run it:
  ACCESS_TOKEN=<github token> python update_profile.py   # refresh stats, then render
  python update_profile.py --offline                     # render from cached stats

Standard library only, so the GitHub Action needs no install step.
"""
import datetime as dt
import hashlib
import html
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "cache" / "stats.json"

# Geometry. Every character sits on a 9.6 x 20 px grid; textLength pins each
# line to that grid so the columns stay aligned whichever monospace font the
# viewer's system ends up using.
CHAR_W = 9.6
LINE_H = 20
FONT_PX = 16
PAD_X = 15
FIRST_BASELINE = 30
INFO_COLS = 60
STAT_LEFT, STAT_RIGHT = 34, 23  # the two halves of a "a | b" stats row

THEMES = {
    "dark_mode.svg": dict(bg="#161b22", fg="#c9d1d9", key="#ffa657", value="#a5d6ff",
                          add="#3fb950", rem="#f85149", cc="#616e7f"),
    "light_mode.svg": dict(bg="#f6f8fa", fg="#24292f", key="#953800", value="#0a3069",
                           add="#1a7f37", rem="#cf222e", cc="#c2cfde"),
}


# ----------------------------------------------------------------- GitHub ---

def gql(query, variables, token, attempts=4):
    payload = json.dumps({"query": query, "variables": variables}).encode()
    req = urllib.request.Request(
        "https://api.github.com/graphql", data=payload,
        headers={"Authorization": f"bearer {token}", "User-Agent": "profile-card"})
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                body = json.load(resp)
            if body.get("errors") and not body.get("data"):
                raise RuntimeError(body["errors"][0].get("message", "GraphQL error"))
            return body["data"]
        except (urllib.error.URLError, TimeoutError, RuntimeError) as err:
            if isinstance(err, urllib.error.HTTPError) and err.code in (401, 403):
                raise
            if attempt == attempts - 1:
                raise
            time.sleep(2 * (attempt + 1))


USER_Q = """
query($login: String!) {
  user(login: $login) { id followers { totalCount } }
}"""

REPOS_Q = """
query($login: String!, $cursor: String) {
  user(login: $login) {
    repositories(first: 100, after: $cursor,
                 ownerAffiliations: [OWNER, COLLABORATOR, ORGANIZATION_MEMBER]) {
      pageInfo { hasNextPage endCursor }
      nodes {
        nameWithOwner isPrivate stargazerCount
        owner { login }
        parent { nameWithOwner }
        defaultBranchRef { target { ... on Commit { oid } } }
      }
    }
  }
}"""

HISTORY_Q = """
query($owner: String!, $name: String!, $id: ID!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { target { ... on Commit {
      history(first: 100, after: $cursor, author: {id: $id}) {
        pageInfo { hasNextPage endCursor }
        nodes { additions deletions parents { totalCount } }
      }
    } } }
  }
}"""


def my_commits(repo, author_ids, max_lines, skip_merges, token):
    """Commits, additions and deletions the given accounts authored on the default branch.

    Two optional filters on the line counts, both off unless profile.json asks:
    `skip_merges` leaves out merge commits (their diff is other people's work
    arriving) and `max_lines` leaves out any single commit touching more lines
    than that (a checked-in node_modules or dataset, not code somebody wrote).
    """
    owner, name = repo.split("/", 1)
    commits = additions = deletions = 0
    for author_id in author_ids:
        cursor = None
        while True:
            data = gql(HISTORY_Q, {"owner": owner, "name": name, "id": author_id, "cursor": cursor}, token)
            ref = (data.get("repository") or {}).get("defaultBranchRef")
            if not ref:
                break
            hist = ref["target"]["history"]
            for node in hist["nodes"]:
                commits += 1
                is_merge = skip_merges and node["parents"]["totalCount"] > 1
                too_big = max_lines and node["additions"] + node["deletions"] > max_lines
                if not is_merge and not too_big:
                    additions += node["additions"]
                    deletions += node["deletions"]
            if not hist["pageInfo"]["hasNextPage"]:
                break
            cursor = hist["pageInfo"]["endCursor"]
    return {"commits": commits, "additions": additions, "deletions": deletions}


def fetch_stats(profile, login, token, cache):
    include_private = profile.get("include_private", False)
    max_lines = profile.get("ignore_commits_over", 0)
    skip_merges = profile.get("skip_merge_commits", False)
    user = gql(USER_Q, {"login": login}, token)["user"]
    author_ids = [user["id"]]
    for other in profile.get("other_accounts", []):
        author_ids.append(gql(USER_Q, {"login": other}, token)["user"]["id"])

    repos, cursor = [], None
    while True:
        page = gql(REPOS_Q, {"login": login, "cursor": cursor}, token)["user"]["repositories"]
        repos += [r for r in page["nodes"] if r and (include_private or not r["isPrivate"])]
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]

    # Cached per-repo numbers stay valid only while they were counted the same way.
    counted_as = {"authors": author_ids, "ignore_commits_over": max_lines, "skip_merge_commits": skip_merges}
    cached_repos = cache.get("repos", {}) if cache.get("counted_as") == counted_as else {}

    private_count = sum(r["isPrivate"] for r in repos)
    if include_private and not private_count and cache.get("stats", {}).get("private_repos"):
        # The last run saw private repos and this token sees none: carrying on
        # would quietly shrink every number on the card.
        raise RuntimeError("this token cannot see the private repos counted last time")

    names = {r["nameWithOwner"] for r in repos}
    owned = [r for r in repos if r["owner"]["login"].lower() == login.lower()]
    counted, cacheable = [], {}
    for i, repo in enumerate(repos, 1):
        ref = repo["defaultBranchRef"]
        if not ref:  # empty repository
            continue
        if repo["parent"] and repo["parent"]["nameWithOwner"] in names:
            continue  # a fork of a repo that is counted anyway: same commits twice
        # Only public repos are remembered between runs, under a hash of their
        # name. Private ones are recounted every time, so this public file
        # holds nothing about them beyond the totals the card already shows.
        key = hashlib.sha256(repo["nameWithOwner"].encode()).hexdigest()
        old = cached_repos.get(key)
        oid = ref["target"]["oid"]
        entry = old if old and old.get("oid") == oid else None
        if not entry:
            try:
                entry = my_commits(repo["nameWithOwner"], author_ids, max_lines, skip_merges, token)
                entry["oid"] = oid
                print(f"  [{i}/{len(repos)}] read {entry['commits']} commits")
            except Exception as err:  # e.g. a huge fork timing out: keep what we had
                print(f"  [{i}/{len(repos)}] skipped a repo ({type(err).__name__})")
                entry = old
        if entry:
            counted.append(entry)
            if not repo["isPrivate"]:
                cacheable[key] = entry

    totals = {k: sum(e[k] for e in counted) for k in ("commits", "additions", "deletions")}
    stats = {
        "repos": len(owned),
        "contributed": len(repos),
        "private_repos": private_count,
        "stars": sum(r["stargazerCount"] for r in owned),
        "followers": user["followers"]["totalCount"],
        **totals,
    }
    return {"stats": stats, "repos": cacheable, "counted_as": counted_as}


# ---------------------------------------------------------------- content ---

def uptime(since, today):
    years = today.year - since.year
    months = today.month - since.month
    days = today.day - since.day
    if days < 0:
        months -= 1
        prev_month_end = today.replace(day=1) - dt.timedelta(days=1)
        days += prev_month_end.day
    if months < 0:
        years -= 1
        months += 12
    plural = lambda n, word: f"{n} {word}{'' if n == 1 else 's'}"
    return f"{plural(years, 'year')}, {plural(months, 'month')}, {plural(days, 'day')}"


def filler(n):
    """n columns of dot leader with a space either side."""
    return " " * n if n < 3 else " " + "." * (n - 2) + " "


def key_segments(key):
    segs = []
    for i, part in enumerate(key.split(".")):
        if i:
            segs.append((".", None))
        segs.append((part, "key"))
    segs.append((":", None))
    return segs


def text_len(segs):
    return sum(len(text) for text, _ in segs)


def kv_row(key, value_segs, width=INFO_COLS, bullet=True):
    """'. Key: ........ value' padded to exactly `width` columns."""
    head = ([(". ", "cc")] if bullet else []) + key_segments(key)
    gap = width - text_len(head) - text_len(value_segs)
    if gap < 1:
        value = "".join(t for t, _ in value_segs)
        sys.exit(f"profile.json: '{key}: {value}' is {1 - gap} character(s) too long for the card")
    return head + [(filler(gap), "cc")] + value_segs


def build_rows(profile, stats, today):
    """The right-hand column as a list of rows; each row is segments or a rule."""
    since = dt.date.fromisoformat(profile["uptime_since"])
    rows = [("rule", profile["title"], True)]
    for item in profile["info"]:
        if item is None:
            rows.append([(".", "cc")])
            continue
        key, value = item
        rows.append(kv_row(key, [(value.replace("{uptime}", uptime(since, today)), "value")]))

    rows.append([])
    rows.append(("rule", "Contact", False))
    for key, value in profile["contact"]:
        rows.append(kv_row(key, [(value, "value")]))

    n = lambda x: f"{x:,}"
    rows.append([])
    rows.append(("rule", "GitHub Stats", False))
    repos_value = [(n(stats["repos"]), "value"), (" {", None), ("Contributed", "key"),
                   (": ", None), (n(stats["contributed"]), "value"), ("}", None)]
    rows.append(kv_row("Repos", repos_value, STAT_LEFT) + [(" | ", None)]
                + kv_row("Stars", [(n(stats["stars"]), "value")], STAT_RIGHT, bullet=False))
    rows.append(kv_row("Commits", [(n(stats["commits"]), "value")], STAT_LEFT) + [(" | ", None)]
                + kv_row("Followers", [(n(stats["followers"]), "value")], STAT_RIGHT, bullet=False))
    loc = [(n(stats["additions"] - stats["deletions"]), "value"), (" ( ", None),
           (n(stats["additions"]), "add"), ("++", "add"), (", ", None),
           (n(stats["deletions"]), "rem"), ("--", "rem"), (" )", None)]
    long_key = "Lines of Code on GitHub"  # drop the suffix once the numbers get wide
    fits = 2 + len(long_key) + 1 + text_len(loc) < INFO_COLS
    rows.append(kv_row(long_key if fits else "Lines of Code", loc))
    return rows


# -------------------------------------------------------------------- SVG ---

def px(v):
    return f"{v:.1f}".rstrip("0").rstrip(".")


def text_el(x, y, segs):
    count = text_len(segs)
    if not count:
        return ""
    body = "".join(
        html.escape(t, quote=False) if cls is None
        else f'<tspan class="{cls}">{html.escape(t, quote=False)}</tspan>'
        for t, cls in segs)
    fit = f' textLength="{px(count * CHAR_W)}" lengthAdjust="spacing"' if count > 1 else ""
    return f'<text x="{px(x)}" y="{px(y)}"{fit}>{body}</text>'


def rule_el(x1, x2, y):
    return f'<line class="rule" x1="{px(x1)}" y1="{px(y - 5)}" x2="{px(x2)}" y2="{px(y - 5)}"/>'


def render(theme, ascii_lines, rows, label):
    ascii_cols = max(len(line) for line in ascii_lines)
    info_x = math.ceil(PAD_X + ascii_cols * CHAR_W + CHAR_W)
    info_end = info_x + INFO_COLS * CHAR_W
    width = math.ceil(info_end + PAD_X + 4)
    count = max(len(ascii_lines), len(rows))
    height = FIRST_BASELINE + (count - 1) * LINE_H + 20

    out = [
        "<?xml version='1.0' encoding='UTF-8'?>",
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-size="{FONT_PX}px" xml:space="preserve" role="img" '
        f'font-family="ConsolasFallback,Consolas,Menlo,\'DejaVu Sans Mono\',\'Liberation Mono\',monospace">',
        f"<title>{html.escape(label)}</title>",
        "<style>",
        # Consolas is narrower than the other monospace fonts; 109% evens them out.
        "@font-face { font-family: 'ConsolasFallback'; src: local('Consolas'); "
        "font-display: swap; size-adjust: 109%; -webkit-size-adjust: 109%; }",
        f"text {{ fill: {theme['fg']}; white-space: pre; }}",
        f".key {{ fill: {theme['key']}; }} .value {{ fill: {theme['value']}; }} "
        f".add {{ fill: {theme['add']}; }} .rem {{ fill: {theme['rem']}; }} .cc {{ fill: {theme['cc']}; }}",
        f".rule {{ stroke: {theme['fg']}; stroke-width: 1.2; }}",
        "</style>",
        f'<rect width="{width}" height="{height}" rx="15" fill="{theme["bg"]}"/>',
    ]

    top = FIRST_BASELINE + (count - len(ascii_lines)) // 2 * LINE_H
    out.append('<g class="ascii">')
    for i, line in enumerate(ascii_lines):
        art = line.strip()
        indent = len(line) - len(line.lstrip())
        out.append(text_el(PAD_X + indent * CHAR_W, top + i * LINE_H, [(art, None)]))
    out.append("</g>")

    top = FIRST_BASELINE + (count - len(rows)) // 2 * LINE_H
    out.append("<g>")
    for i, row in enumerate(rows):
        y = top + i * LINE_H
        if isinstance(row, tuple):  # ("rule", label, is_title)
            _, text, is_title = row
            if is_title:
                x = info_x
            else:  # short lead-in dash, then the section name
                out.append(rule_el(info_x, info_x + CHAR_W * 0.9, y))
                x = info_x + 2 * CHAR_W
            out.append(text_el(x, y, [(text, None)]))
            out.append(rule_el(x + (len(text) + 1) * CHAR_W, info_end, y))
        else:
            out.append(text_el(info_x, y, row))
    out.append("</g>")
    out.append("</svg>")
    return "\n".join(line for line in out if line) + "\n"


# ------------------------------------------------------------------- main ---

def main():
    offline = "--offline" in sys.argv
    profile = json.loads((ROOT / "profile.json").read_text(encoding="utf-8"))
    ascii_lines = (ROOT / "ascii.txt").read_text(encoding="utf-8").rstrip("\n").split("\n")
    cache = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}

    token = os.environ.get("ACCESS_TOKEN") or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    login = os.environ.get("USER_NAME") or profile["login"]
    stats = cache.get("stats")
    if offline or not token:
        if not stats:
            sys.exit("No cached stats yet: set ACCESS_TOKEN (any GitHub token) and run again.")
        print("Rendering from cached stats.")
    else:
        try:
            print(f"Reading GitHub stats for {login}...")
            cache = fetch_stats(profile, login, token, cache)
            stats = cache["stats"]
            CACHE.parent.mkdir(exist_ok=True)
            CACHE.write_text(json.dumps(cache, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
        except Exception as err:
            if not stats:
                raise
            print(f"GitHub unreachable ({err}); keeping the cached stats.")

    rows = build_rows(profile, stats, dt.datetime.now(dt.timezone.utc).date())
    for filename, theme in THEMES.items():
        svg = render(theme, ascii_lines, rows, f"{profile['name']} - GitHub profile card")
        (ROOT / filename).write_text(svg, encoding="utf-8", newline="\n")
        print(f"wrote {filename}")
    print({k: stats[k] for k in sorted(stats)})


if __name__ == "__main__":
    main()
