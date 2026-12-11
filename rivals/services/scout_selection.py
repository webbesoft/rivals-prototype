"""Match the official editorial XI to season-specific FPL element IDs."""

from datetime import timedelta
from html import unescape
import re
import unicodedata
from xml.etree import ElementTree

import requests

SITE = "https://www.premierleague.com"
# Audited selections preceding the prospective collector, season-specific element IDs.
ARCHIVE = {
    ("2026/27", 12): (
        4771382,
        [57, 115, 112, 334, 426, 68, 15, 124, 379, 166, 346],
        426,
    ),
    ("2026/27", 13): (
        4777710,
        [467, 4, 356, 112, 480, 366, 68, 453, 411, 379, 170],
        379,
    ),
    ("2026/27", 14): (
        4782656,
        [385, 4, 115, 566, 366, 68, 453, 70, 411, 346, 582],
        346,
    ),
    ("2026/27", 15): (
        4790184,
        [496, 4, 115, 474, 426, 480, 366, 453, 183, 411, 223],
        411,
    ),
}


def archived(season, week):
    item = ARCHIVE.get((season, week))
    if item:
        article, ids, captain = item
        return {
            "ids": ids,
            "captain": captain,
            "source": f"{SITE}/en/news/{article}/scout-selection-best-fantasy-team-for-gameweek-{week}",
        }


def plain(html):
    return " ".join(unescape(re.sub("<[^>]*>", " ", html)).split())


def words(value):
    value = (
        unicodedata.normalize("NFKD", value.casefold())
        .encode("ascii", "ignore")
        .decode()
    )
    return re.findall("[a-z]+", value)


def parse_article(html, players, teams):
    headings = [
        plain(s) for s in re.findall(r"<h[345][^>]*>(.*?)</h[345]>", html, re.S | re.I)
    ]
    names = {}
    clubs = {t["id"]: words(t["name"]) for t in teams}
    aliases = {
        "nottingham forest": "nott m forest",
        "tottenham hotspur": "spurs",
        "manchester united": "man utd",
        "manchester city": "man city",
        "afc bournemouth": "bournemouth",
    }
    for heading in headings:
        match = re.fullmatch(r"(.+?)\s*\((.+?)\)\s*£[\d.]+m", heading)
        if not match:
            continue
        name, club = match.groups()
        club_words = words(aliases.get(club.lower(), club))
        ids = []
        exact = []
        target = words(name)
        for p in players:
            team = clubs.get(p["team"], [])
            if not team or not (
                set(club_words) <= set(team) or set(team) <= set(club_words)
            ):
                continue
            tokens = words(
                p["first_name"] + " " + p["second_name"] + " " + p["web_name"]
            )
            if target in (
                words(p["web_name"]),
                words(p["first_name"] + " " + p["second_name"]),
            ):
                exact.append(p["id"])
            if set(target) <= set(tokens):
                ids.append(p["id"])
        ids = exact or ids
        if len(ids) != 1:
            return None
        names[name] = ids[0]
    if len(set(names.values())) != 11:
        return None
    paragraphs = [plain(s) for s in re.findall(r"<p[^>]*>(.*?)</p>", html, re.S | re.I)]
    captains = set()
    for sentence in paragraphs:
        for name, p in names.items():
            surname = name.split()[-1]
            if re.search(
                r"\b"
                + re.escape(surname)
                + r"(?:\s*\(£[\d.]+m\))?\s+(?:(?:(?:is|has been)\s+)?"
                r"(?:named|picked|selected|chosen)\s+(?:as\s+)?(?:the\s+)?captain"
                r"|(?:(?:is|has been)\s+)?handed\s+the\s+armband|retains\s+the\s+armband|continues\s+as\s+captain)\b",
                sentence,
                re.I,
            ):
                captains.add(p)
    if len(captains) != 1:
        return None
    return {"ids": list(names.values()), "captain": captains.pop()}


def discover(season, week, deadline, players, teams):
    known = archived(season, week)
    if known:
        return known
    response = requests.get(f"{SITE}/en/sitemap/news-1.xml", timeout=8)
    response.raise_for_status()
    for url in ElementTree.fromstring(response.content).findall("{*}url"):
        link = url.findtext("{*}loc") or ""
        changed = url.findtext("{*}lastmod") or ""
        if not re.fullmatch(
            re.escape(SITE)
            + rf"/en/news/\d+/scout-selection-best-fantasy-team-for-gameweek-{week}",
            link,
        ):
            continue
        if (
            not (deadline - timedelta(days=10)).date().isoformat()
            <= changed[:10]
            <= deadline.date().isoformat()
        ):
            continue
        response = requests.get(link, timeout=8)
        response.raise_for_status()
        selection = parse_article(response.content.decode("utf-8"), players, teams)
        if selection:
            return {**selection, "source": link}
    return None


def compare(pick, target, actual):
    ids = pick["ids"]
    return {
        "matches": len(set(ids) & set(target)),
        "matched": sorted(set(ids) & set(target)),
        "points": sum(actual[p] for p in ids) + actual[pick["captain"]],
    }
