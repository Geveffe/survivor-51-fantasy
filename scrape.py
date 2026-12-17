#!/usr/bin/env python3
"""Scrape Global TV's Survivor 51 Fantasy Tribe results and build a static points table.

Each episode's points are published as an image whose alt text lists every
castaway's points ("Alexis total points: 1; An total points: 11; ...").
"""
import html
import io
import json
import re
import shutil
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

URL = "https://www.globaltv.com/survivor-51-fantasy-tribe/"
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "_site")
# The Merge Pick web app (apps-script/MergePick.gs); once picks lock it lists everyone's pick.
MERGE_API = ("https://script.google.com/macros/s/"
             "AKfycbyju2wPyiYeZuOM8PQTp2a5OfX-86JjJaFabusueIxB7riDcpCpSpAyU04LcFAianRf/exec")
MERGE_EP = 8  # a merge pick earns points from this episode on
MVP_WIN_BONUS = 30  # extra points for a player whose MVP wins the season, added to the finale


class ResultsParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_results = False
        self.episode = None
        self.episodes = {}  # episode number -> {name: points}
        self.images = {}  # episode number -> points image URL

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get("id") == "results":
            self.in_results = True
        if self.in_results and tag == "img" and self.episode is not None:
            scores = {}
            for name, pts in re.findall(r"([^;:]+?)\s+total points:\s*(-?\d+)", attrs.get("alt", "")):
                scores[name.strip()] = int(pts)
            if scores:
                self.episodes[self.episode] = scores
                self.images[self.episode] = attrs.get("src")
                self.episode = None

    def handle_data(self, data):
        if not self.in_results:
            return
        m = re.search(r"EPISODE\s+(\d+)\s+POINTS", data, re.I)
        if m:
            self.episode = int(m.group(1))


def fetch():
    req = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0 (survivor-fantasy-table)"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def fetch_merge_status():
    """The Merge Pick web app's status, or None if it can't be reached."""
    try:
        req = urllib.request.Request(MERGE_API + "?action=status", headers={"User-Agent": "Mozilla/5.0 (survivor-fantasy-table)"})
        with urllib.request.urlopen(req, timeout=30) as r:
            out = json.loads(r.read())
        if not out.get("ok"):
            raise ValueError(out.get("error"))
    except Exception as exc:
        print(f"Couldn't fetch merge picks: {exc}")
        return None
    return out


def merge_picks(status):
    """{player: castaway} once merge picks lock, None before."""
    if not status.get("locked"):
        return None
    return {p["name"]: p["pick"] for p in status["players"] if p.get("pick")}


PLACES = {"first": 1, "second": 2, "third": 3}


def ocr_episode(url, scores):
    """Read each castaway's points breakdown from the episode image.

    Returns (left, finish): who left that episode, and {castaway: final place} for any
    "Came in First/Second/Third Place" lines (the finale). Anyone without a "Survived the
    Week" line left that episode. A castaway who scored 0 has no breakdown at all, so they
    left too. In an episode where someone won fire-making, a castaway who left without being
    voted out lost the fire-making challenge. Returns None when OCR isn't available or the
    image doesn't look like one row per castaway.
    """
    names = list(scores)
    if not url or not shutil.which("tesseract"):
        return None
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (survivor-fantasy-table)"})
    with urllib.request.urlopen(req, timeout=30) as r:
        im = Image.open(io.BytesIO(r.read())).convert("L")
    w, h = im.size
    row = h / len(names)
    texts = {}
    for i, name in enumerate(names):
        # The breakdown text sits in the right-hand ~40% of each castaway's row.
        crop = im.crop((int(w * 0.58), int(i * row), w, int((i + 1) * row)))
        crop = ImageOps.invert(crop).resize((crop.width * 2, crop.height * 2))
        buf = io.BytesIO()
        crop.save(buf, "PNG")
        texts[name] = subprocess.run(["tesseract", "stdin", "stdout", "--psm", "6"], input=buf.getvalue(),
                                     capture_output=True).stdout.decode().lower()
    fire = any("fire" in t and "won" in t for t in texts.values())
    left, finish = [], {}
    for name, text in texts.items():
        if "breakdown" not in text:
            if scores[name] == 0:  # nothing earned, not even survival points
                left.append({"name": name, "how": "voted out"})
                continue
            return None
        m = re.search(r"(first|second|third)\s+place", text)
        if m:
            finish[name] = PLACES[m.group(1)]
        elif "survived" not in text:
            how = "quit" if "forfeit" in text else "voted out"
            if fire and how == "voted out" and "voted out" not in text:
                how = "lost fire-making"
            left.append({"name": name, "how": how})
    return left, finish


def find_departures(episodes, images, previous, previous_finish):
    """Who left in each episode, and the final placings once the finale is in.

    Departures: OCR when possible, else what we found before, else castaways who drop
    off the next episode's list. Placings: OCR, else what we found before."""
    eps = sorted(episodes)
    out, finish = {}, {}
    for i, ep in enumerate(eps):
        try:
            found = ocr_episode(images.get(ep), episodes[ep])
        except Exception as exc:  # network or OCR trouble shouldn't break the site
            print(f"OCR failed for episode {ep}: {exc}")
            found = None
        if found is not None:
            found, placed = found
            finish.update(placed)
        if found is None and str(ep) in previous:
            found = previous[str(ep)]
        if found is None and i + 1 < len(eps):
            found = [{"name": c, "how": "voted out"} for c in episodes[ep] if c not in episodes[eps[i + 1]]]
        if found is not None:
            out[ep] = found
    return out, finish or dict(previous_finish)


def placements(d, departures, finish):
    """{castaway: (place, tied)} for everyone who has left, plus the finalists.

    Castaways who leave in the same episode share a place, except that losing fire-making
    beats being voted out that night."""
    remaining = len(d["castaways"])
    out = {}
    for ep in sorted(departures):
        left = departures[ep]
        fire = [x["name"] for x in left if x["how"] == "lost fire-making"]
        rest = [x["name"] for x in left if x["how"] != "lost fire-making"]
        place = remaining - len(left) + 1
        for group in (fire, rest):
            for name in group:
                out[name] = (place, len(group) > 1)
            place += len(group)
        remaining -= len(left)
    for name, place in finish.items():
        out[name] = (place, list(finish.values()).count(place) > 1)
    return out


def place_label(place, tied):
    return ("Joint " if tied else "") + ordinal(place)


def departure_text(left):
    """[{name: Patt, how: voted out}, {name: Rob, how: quit}] -> 'Patt voted out, Rob quit'"""
    groups = {}
    for d in left:
        groups.setdefault(d["how"], []).append(d["name"])
    return ", ".join(" & ".join(names) + " " + how for how, names in groups.items())


def rank(values):
    """Competition ranking (1, 2, 2, 4) for a {key: score} dict."""
    ordered = sorted(values.values(), reverse=True)
    return {k: ordered.index(v) + 1 for k, v in values.items()}


def mvp_bonus(d, p, c, ep):
    """MVP_WIN_BONUS if c is p's MVP and won the season in episode ep, else 0."""
    return MVP_WIN_BONUS if c == p["mvp"] == d["winner"] and ep == d["eps"][-1] else 0


def earned(d, p, c, ep):
    """Points castaway c earned player p in episode ep: a merge pick scores nothing before MERGE_EP,
    and an MVP who wins the season adds MVP_WIN_BONUS in the finale."""
    if c in p["picks"] or (d["merge"].get(p["name"]) == c and ep >= MERGE_EP):
        return (d["episodes"][ep].get(c) or 0) + mvp_bonus(d, p, c, ep)
    return 0


def build(episodes, picks, merge=None, winner=None):
    eps = sorted(episodes)
    merge = merge or {}
    order = {c: i for i, c in enumerate(picks.get("castaway_order", []))}
    players = picks["players"]
    tribe = {p["name"]: p["picks"] + ([merge[p["name"]]] if p["name"] in merge else []) for p in players}
    picked = {c for t in tribe.values() for c in t}
    listed = {c for e in eps for c in episodes[e]}
    names = sorted(picked | listed, key=lambda c: (order.get(c, len(order)), c))
    tribe_of = {c: t for t, info in picks.get("tribes", {}).items() for c in info["members"]}

    castaways = []
    for c in names:
        pts = [episodes[e].get(c) for e in eps]
        castaways.append({
            "name": c,
            "tribe": tribe_of.get(c),
            "points": pts,
            "total": sum(x or 0 for x in pts),
            "picked_by": sum(c in t for t in tribe.values()),
        })
    cast_total = {c["name"]: c["total"] for c in castaways}
    d = {"episodes": episodes, "merge": merge, "winner": winner, "eps": eps}

    def tribe_score(p, upto):
        return sum(earned(d, p, c, e) for e in eps[:upto] for c in tribe[p["name"]])

    totals = {p["name"]: tribe_score(p, len(eps)) for p in players}
    ranks = rank(totals)
    prev = rank({p["name"]: tribe_score(p, len(eps) - 1) for p in players}) if len(eps) > 1 else ranks
    standings = []
    for p in players:
        n = p["name"]
        standings.append({
            "name": n,
            "picks": p["picks"],
            "mvp": p["mvp"],
            "merge": merge.get(n),
            "total": totals[n],
            "rank": ranks[n],
            "move": prev[n] - ranks[n],
            "last": sum(earned(d, p, c, eps[-1]) for c in tribe[n]),
        })
    standings.sort(key=lambda s: (s["rank"], s["name"]))
    d.update({"eps": eps, "castaways": castaways, "cast_total": cast_total, "players": players,
              "tribe": tribe, "standings": standings, "totals": totals, "ranks": ranks,
              "tribes": picks.get("tribes", {})})
    return d


e = html.escape


def tribe_dot(d, c):
    t = next((t for t, info in d["tribes"].items() if c in info["members"]), None)
    if not t:
        return ""
    return f'<i class="dot" style="--c:{d["tribes"][t]["color"]}" title="{e(t)}"></i>'


def move_badge(m):
    if m > 0:
        return f'<span class="move up" title="Up {m} since last episode">▲{m}</span>'
    if m < 0:
        return f'<span class="move down" title="Down {-m} since last episode">▼{-m}</span>'
    return '<span class="move same" title="No change">–</span>'


def ordinal(n):
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def weekly_report(d, departures, final=False):
    """Weekly summary: 1st, 2nd, 3rd, 15th and last place by overall points."""
    st = d["standings"]

    def at(pos):
        s = st[pos - 1]
        return " & ".join(x["name"] for x in st if x["total"] == s["total"]), s["total"]

    places = [(ordinal(k), k) for k in (1, 2, 3, 15) if k <= len(st)] + [("Last", len(st))]
    rows = [(label, *at(pos)) for label, pos in places]
    last = d["eps"][-1]
    gone = departure_text(departures.get(last, []))
    items = "".join(
        f'<li><span class="place">{label} place</span><span class="who">{e(who)}</span>'
        f'<span class="pts">{pts}<small> pts</small></span></li>'
        for label, who, pts in rows
    )
    return f'''<section class="report" aria-labelledby="report-title">
  <div class="report-head">
    <div>
      <p class="eyebrow">{"Final league standings" if final else "Weekly report"}</p>
      <h2 id="report-title">Episode {last}{f' <span>{e(gone)}</span>' if gone else ''}</h2>
    </div>
  </div>
  <ol class="report-list">{items}</ol>
</section>'''


def finale(d, departures, finish):
    """Season results once the finale is in: the Sole Survivor, runners-up, the rest of the
    final episode's castaways in finishing order, and who in the league picked the winner."""
    if 1 not in finish.values():
        return ""
    last = d["eps"][-1]
    places = placements(d, departures, finish)
    shown = list(finish) + [x["name"] for x in departures.get(last, [])]
    shown.sort(key=lambda c: (places[c][0], c))
    winner = next(c for c, pl in finish.items() if pl == 1)
    runners = [c for c, pl in finish.items() if pl == 2]

    def title(c):
        pl, tied = places[c]
        if c in finish:
            return "Sole Survivor" if pl == 1 else "Runner-up" if pl == 2 and len(runners) > 1 else place_label(pl, tied)
        how = next(x["how"] for x in departures[last] if x["name"] == c)
        return f"{place_label(pl, tied)} · {how}"

    cards = "".join(
        f'<li class="{"win" if c == winner else ""}"><span class="place">{e(title(c))}</span>'
        f'<span class="who">{tribe_dot(d, c)}{e(c)}</span>'
        f'<span class="pts">{d["cast_total"].get(c, 0)}<small> pts this season</small></span></li>'
        for c in shown
    )
    pickers = [p["name"] for p in d["players"] if winner in d["tribe"][p["name"]]]
    mvps = [p["name"] for p in d["players"] if p["mvp"] == winner]
    champ = [s for s in d["standings"] if s["rank"] == 1]
    notes = [f'League champion: <b>{e(" & ".join(s["name"] for s in champ))}</b> with {champ[0]["total"]} pts']
    if pickers:
        notes.append(f'{len(pickers)} of {len(d["players"])} players had {e(winner)}: {e(", ".join(pickers))}')
    else:
        notes.append(f"Nobody in the league picked {e(winner)}")
    if mvps:
        notes.append(f'{e(winner)} was the MVP of {e(", ".join(mvps))}: +{MVP_WIN_BONUS} pts each')
    return f'''<section class="report finale" aria-labelledby="finale-title">
  <div class="report-head">
    <div>
      <p class="eyebrow">Season finale · Episode {last}</p>
      <h2 id="finale-title">{e(winner)} is the Sole Survivor</h2>
    </div>
  </div>
  <ol class="report-list">{cards}</ol>
  <ul class="finale-notes">{"".join(f"<li>{n}</li>" for n in notes)}</ul>
</section>'''


def podium(d):
    last = d["eps"][-1]
    cards = []
    for s in d["standings"][:3]:
        chips = "".join(
            f'<li class="{"mvp" if c == s["mvp"] else ""}">{tribe_dot(d, c)}{e(c)}</li>'
            for c in sorted(s["picks"], key=lambda c: -d["cast_total"].get(c, 0))
        )
        if s["merge"]:
            chips += f'<li class="merge" title="Merge pick, scoring from Ep {MERGE_EP}">{tribe_dot(d, s["merge"])}{e(s["merge"])}</li>'

        cards.append(f'''<article class="podium-card place-{s["rank"]}">
  <div class="medal">{s["rank"]}</div>
  <h3>{e(s["name"])}</h3>
  <div class="score"><b>{s["total"]}</b><span>pts</span></div>
  <p class="sub">+{s["last"]} in Ep {last} {move_badge(s["move"])}</p>
  <ul class="chips">{chips}</ul>
</article>''')
    return "\n".join(cards)


def leaderboard(d):
    """Full standings, split into two columns that each carry a header."""
    rest = d["standings"]
    half = (len(rest) + 1) // 2
    head = (
        '<div class="board-head" aria-hidden="true"><span>#</span><span>Player</span><span>Move</span>'
        f'<span>Ep {d["eps"][-1]}</span><span>Total</span></div>'
    )
    cols = []
    for chunk in (rest[:half], rest[half:]):
        if not chunk:
            continue
        rows = []
        for s in chunk:
            title = "Tribe: " + ", ".join(s["picks"]) + f' · MVP: {s["mvp"]}'
            if s["merge"]:
                title += f' · Merge pick: {s["merge"]}'
            rows.append(
                f'<li title="{e(title)}"><span class="rk{" top" if s["rank"] <= 3 else ""}">{s["rank"]}</span><span class="nm">{e(s["name"])}</span>'
                f'{move_badge(s["move"])}<span class="ep">+{s["last"]}</span><span class="tot">{s["total"]}</span></li>'
            )
        cols.append(f'<div>{head}<ol class="board">{"".join(rows)}</ol></div>')
    return "\n".join(cols)


def tribe_grid(d, ep, label):
    """Spreadsheet-style grid: rows = castaways, columns = fantasy players. ep None = whole season.

    Black = not on that player's tribe, yellow = MVP, orange = merge pick, red = castaway not listed.
    """
    players = d["players"]
    eps = d["eps"] if ep is None else [ep]

    def value(p, c):
        if ep is not None and d["episodes"][ep].get(c) is None:
            return None
        return sum(earned(d, p, c, x) for x in eps)

    totals = {p["name"]: sum(value(p, c) or 0 for c in d["tribe"][p["name"]]) for p in players}
    ranks = rank(totals)
    head = "".join(f'<th class="pl" scope="col"><span>{e(p["name"])}</span></th>' for p in players)
    # Rows hidden by "Hide eliminated": out as of this episode (season view hides nobody)
    listed = d["episodes"][ep] if ep is not None else {}
    body = []
    for c in d["castaways"]:
        cells = []
        for p in players:
            if c["name"] not in d["tribe"][p["name"]]:
                cells.append("<td class=off></td>")
                continue
            v = value(p, c["name"])
            cls = "gone" if v is None else "on"
            if c["name"] == p["mvp"]:
                cls += " mvp"
            is_merge = c["name"] not in p["picks"]
            if is_merge:
                cls += " merge"
            title = f'{p["name"]} · {c["name"]}' + (" (MVP)" if c["name"] == p["mvp"] else "")
            title += f" (merge pick, scores from Ep {MERGE_EP})" if is_merge else ""
            title += " · out" if v is None else f" · {v} pts"
            if v is not None and any(mvp_bonus(d, p, c["name"], x) for x in eps):
                title += f" (incl. +{MVP_WIN_BONUS} MVP won the season)"
            cells.append(f'<td class="{cls}" title="{e(title)}">{"" if v is None else v}</td>')
        out = ' class="out"' if ep is not None and listed.get(c["name"]) is None else ""
        body.append(f'<tr{out}><th class="cn" scope="row">{tribe_dot(d, c["name"])}{e(c["name"])}</th>{"".join(cells)}</tr>')
    tot = "".join(f"<td>{totals[p['name']]}</td>" for p in players)
    rk = "".join(f"<td>{ranks[p['name']]}</td>" for p in players)
    return (
        f'<table class="grid" aria-label="{e(label)} points by player">'
        f'<thead><tr><th class="cn corner" scope="col">Castaway</th>{head}</tr></thead>'
        f'<tbody>{"".join(body)}</tbody>'
        f'<tfoot><tr class="t-total"><th class="cn" scope="row">Total</th>{tot}</tr>'
        f'<tr class="t-rank"><th class="cn" scope="row">Rank</th>{rk}</tr></tfoot></table>'
    )


def castaway_table(d, departures, finish):
    eps = d["eps"]
    places = placements(d, departures, finish)
    out_in = {x["name"]: (ep, x["how"]) for ep, left in departures.items() for x in left}
    head = "".join(f'<th class="num" data-sort="num" scope="col">Ep {n}</th>' for n in eps)
    rows = sorted(d["castaways"], key=lambda c: (-c["total"], c["name"]))
    most = max(c["picked_by"] for c in rows) or 1
    body = []
    for c in rows:
        cells = "".join(
            f'<td class="num">{x}</td>' if x is not None else '<td class="gone" title="Not listed"></td>'
            for x in c["points"]
        )
        bar = f'<span class="bar"><i style="width:{100 * c["picked_by"] / most:.0f}%"></i></span>'
        tag = ""
        if finish.get(c["name"]) == 1:
            tag = ' <span class="out-tag win" title="Won the season">Sole Survivor</span>'
        elif c["name"] in finish:
            pl, tied = places[c["name"]]
            tag = f' <span class="out-tag final" title="Finished {place_label(pl, tied).lower()}">Finalist · {ordinal(pl)}</span>'
        elif c["name"] in out_in:
            ep, how = out_in[c["name"]]
            pl, tied = places[c["name"]]
            tag = (f' <span class="out-tag" title="{e(how.capitalize())} in episode {ep}; finished {place_label(pl, tied).lower()}">'
                   f'Out · Ep {ep}</span>')
        body.append(
            f'<tr><th class="cn" scope="row">{tribe_dot(d, c["name"])}{e(c["name"])}{tag}</th>{cells}'
            f'<td class="num tot">{c["total"]}</td><td class="num pick">{bar}<span class="n">{c["picked_by"]}</span></td></tr>'
        )
    return (
        '<table id="castaways-table" class="sortable"><thead><tr><th data-sort="text" scope="col">Castaway</th>'
        f'{head}<th class="num" data-sort="num" scope="col">Total</th>'
        '<th class="num" data-sort="num" scope="col">Picked by</th></tr></thead>'
        f'<tbody>{"".join(body)}</tbody></table>'
    )


def render(d, departures, finish, updated):
    eps = d["eps"]
    last = eps[-1]
    views = [("overall", "Season", None)] + [(f"ep{n}", f"Ep {n}", n) for n in eps]
    buttons = "".join(
        f'<button type="button" data-view="{k}" aria-pressed="{str(i == 0).lower()}">{label}</button>'
        for i, (k, label, _) in enumerate(views)
    )
    grids = "".join(
        f'<div class="view" data-view="{k}"{"" if i == 0 else " hidden"}>{tribe_grid(d, ep, label)}</div>'
        for i, (k, label, ep) in enumerate(views)
    )
    legend_tribes = "".join(
        f'<span><i class="dot" style="--c:{info["color"]}"></i>{e(t)}</span>' for t, info in d["tribes"].items()
    )
    hot = max(d["castaways"], key=lambda c: c["total"])
    best_ep = max(d["standings"], key=lambda s: s["last"])
    climber = max(d["standings"], key=lambda s: s["move"])
    winner = next((c for c, pl in finish.items() if pl == 1), None)
    fill = {
        "PODIUM": podium(d),
        "LEADERBOARD": leaderboard(d),
        "VIEW_BUTTONS": buttons,
        "GRIDS": grids,
        "CASTAWAYS": castaway_table(d, departures, finish),
        "REPORT": finale(d, departures, finish) + weekly_report(d, departures, final=winner is not None),
        "LEGEND_TRIBES": legend_tribes,
        "LEGEND_MERGE": (f'<span><i class="sw" style="background:var(--cell-merge)"></i>Merge pick (scores from Ep {MERGE_EP})</span>'
                         if d["merge"] else ""),
        "MERGE_EP": str(MERGE_EP),
        "LAST_EP": str(last),
        "CLIMBER": e(climber["name"]) if climber["move"] > 0 else "No movement",
        "CLIMB": f"▲{climber['move']}" if climber["move"] > 0 else "",
        "LEFT_LABEL": "Sole Survivor" if winner else "Castaways left",
        "REMAINING": e(winner) if winner else str(len(d["castaways"]) - sum(len(v) for v in departures.values())),
        "N_CAST": "" if winner else f"of {len(d['castaways'])}",
        "HOT": e(hot["name"]),
        "HOT_PTS": str(hot["total"]),
        "BEST_EP": e(best_ep["name"]),
        "BEST_EP_PTS": str(best_ep["last"]),
        "UPDATED": e(updated),
        "SOURCE": e(URL + "#results"),
    }
    out = (Path(__file__).parent / "template.html").read_text()
    for k, v in fill.items():
        out = out.replace("{{" + k + "}}", v)
    return out


def main():
    p = ResultsParser()
    p.feed(fetch())
    if not p.episodes:
        sys.exit("No episode results found - page layout may have changed.")
    here = Path(__file__).parent
    for ep, fixes in json.loads((here / "corrections.json").read_text()).items():
        if ep.isdigit() and int(ep) in p.episodes:
            for name, pts in fixes.items():
                if p.episodes[int(ep)].get(name) == pts:
                    print(f"Correction for {name} ep {ep} now matches the source; it can be removed.")
                p.episodes[int(ep)][name] = pts
    picks = json.loads((here / "picks.json").read_text())
    try:
        previous = json.loads((OUT / "data.json").read_text())
    except (OSError, ValueError):
        previous = {}
    # merge_status is also a snapshot merge.html shows while it waits for the live status.
    # If the web app can't be reached, keep what we had.
    merge_status = fetch_merge_status()
    merge = merge_picks(merge_status) if merge_status else previous.get("merge")
    merge_status = merge_status or previous.get("merge_status")
    departures, finish = find_departures(p.episodes, p.images, previous.get("departures", {}),
                                         previous.get("finish", {}))
    d = build(p.episodes, picks, merge, next((c for c, pl in finish.items() if pl == 1), None))
    now = datetime.now(timezone.utc)
    updated = now.astimezone(ZoneInfo("America/Toronto")).strftime("%b %-d, %Y · %-I:%M %p %Z")
    OUT.mkdir(parents=True, exist_ok=True)
    shutil.copytree(here / "static", OUT, dirs_exist_ok=True)
    (OUT / "index.html").write_text(render(d, departures, finish, updated))
    (OUT / "data.json").write_text(json.dumps(
        {"updated": now.strftime("%Y-%m-%d %H:%M UTC"), "source": URL,
         "episodes": {str(k): p.episodes[k] for k in d["eps"]},
         "departures": {str(k): v for k, v in departures.items()},
         **({"finish": finish} if finish else {}),
         **({"merge": merge} if merge is not None else {}),
         **({"merge_status": merge_status} if merge_status else {})}, indent=2))
    print(f"Episodes {d['eps']}; {len(d['castaways'])} castaways, {len(d['players'])} players -> {OUT}/index.html")


if __name__ == "__main__":
    main()
