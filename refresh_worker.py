"""EURO PICKS SportAPI worker: EuroLeague only, low-request polling.

Stores complete per-player shooting splits and DNP rows.
The v3 marker triggers a one-time full-season boxscore/DNP backfill.
Finished games are then skipped only after v3 rows exist for that game.
"""
import logging
import json
import re
import unicodedata
import os
import sys
import time
from html.parser import HTMLParser
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
from supabase import create_client

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
API_KEY = os.environ.get("SPORTAPI_KEY")
SB_URL = os.environ.get("SUPABASE_URL")
SB_SERVICE = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
if not all([API_KEY, SB_URL, SB_SERVICE]):
    raise SystemExit("Missing SPORTAPI_KEY, SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY")

API = "https://sportapi.ai/api/basketball"
HEADERS = {"X-Api-Key": API_KEY}
SOURCE = "sportapi"
INGESTION_VERSION = "v3_shooting_dnp_backfill"
sb = create_client(SB_URL, SB_SERVICE)


def get(path, params=None, attempts=2):
    """Make a request, retrying only transient connection/5xx errors."""
    for attempt in range(1, attempts + 1):
        try:
            response = requests.get(API + path, headers=HEADERS, params=params, timeout=(10, 45))
            if response.status_code == 429:
                raise RuntimeError("SportAPI rate limit (429); stopping this run")
            if response.status_code >= 500 and attempt < attempts:
                logging.warning("HTTP %s on %s; retrying once", response.status_code, path)
                time.sleep(2)
                continue
            response.raise_for_status()
            payload = response.json()
            if payload.get("success") is False:
                raise RuntimeError(payload.get("error") or "SportAPI success=false")
            return payload
        except (requests.Timeout, requests.ConnectionError):
            if attempt == attempts:
                raise
            time.sleep(2)
    raise RuntimeError(f"Request failed: {path}")


def deduplicate(rows, conflict):
    columns = [part.strip() for part in conflict.split(",")]
    unique = {}
    for row in rows or []:
        key = tuple(row.get(col) for col in columns)
        if any(value is None for value in key):
            continue
        if key not in unique:
            unique[key] = dict(row)
        else:
            unique[key].update({k: v for k, v in row.items() if v is not None})
    if len(unique) < len(rows or []):
        logging.info("Merged %d duplicate rows for %s", len(rows) - len(unique), conflict)
    return list(unique.values())


def upsert(table, rows, conflict="id"):
    rows = deduplicate(rows, conflict)
    if rows:
        sb.table(table).upsert(rows, on_conflict=conflict).execute()
        logging.info("Upserted %d rows into %s", len(rows), table)


def is_euroleague(league):
    name = str((league or {}).get("name") or (league or {}).get("slug") or "").strip().lower()
    return name in {"euroleague", "euro league", "turkish airlines euroleague"} or name.startswith("euroleague ")


def already_has_current_boxscore(game_id):
    """Skip only after this version's expanded player rows were ingested."""
    result = (sb.table("player_boxscores").select("player_id")
              .eq("game_id", f"sportapi:game:{game_id}")
              .eq("ingestion_version", INGESTION_VERSION)
              .limit(1).execute())
    return bool(result.data)


def as_number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None



# --- SofaScore secondary enrichment (SportAPI remains canonical) ---
SOFA_API = "https://www.sofascore.com/api/v1"
SOFA_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.sofascore.com/",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36",
}
SOFA_VERSION = "sofascore_v1"
SOFA_TZ = ZoneInfo("Europe/Belgrade")


def sofa_get(path, attempts=2):
    for attempt in range(1, attempts + 1):
        try:
            response = requests.get(SOFA_API + path, headers=SOFA_HEADERS, timeout=(10, 30))
            if response.status_code in (403, 429):
                raise RuntimeError(f"SofaScore HTTP {response.status_code} for {path}")
            if response.status_code >= 500 and attempt < attempts:
                time.sleep(attempt * 2)
                continue
            response.raise_for_status()
            return response.json()
        except (requests.Timeout, requests.ConnectionError):
            if attempt == attempts:
                raise
            time.sleep(attempt * 2)
    raise RuntimeError(f"SofaScore request failed: {path}")


def sofa_norm(value):
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = "".join(c for c in value if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", value.lower())


def sofa_num(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    match = re.search(r"-?\d+(?:\.\d+)?", str(value))
    return float(match.group()) if match else None


def sofa_stat(stats, *keys):
    for key in keys:
        if stats.get(key) is not None:
            return sofa_num(stats[key])
    return None


def sofa_line_row(game_id, player_id, team_id, line, dnp_reason=None):
    stats = line.get("statistics") or {}
    p2m, p2a = sofa_stat(stats, "twoPointsMade"), sofa_stat(stats, "twoPointsAttempted")
    p3m, p3a = sofa_stat(stats, "threePointsMade", "threePointersMade"), sofa_stat(stats, "threePointsAttempted", "threePointersAttempted")
    fgm = p2m + p3m if p2m is not None and p3m is not None else sofa_stat(stats, "fieldGoalsMade", "fgm")
    fga = p2a + p3a if p2a is not None and p3a is not None else sofa_stat(stats, "fieldGoalsAttempted", "fga")
    raw_minutes = stats.get("minutesPlayed") or stats.get("minutes")
    minutes = sofa_num(raw_minutes)
    if isinstance(raw_minutes, str) and ":" in raw_minutes:
        try:
            mm, ss = raw_minutes.split(":", 1)
            minutes = int(mm) + int(ss) / 60
        except ValueError:
            pass
    player = line.get("player") or {}
    return {
        "game_id": game_id, "player_id": player_id, "team_id": team_id,
        "minutes": minutes,
        "pts": sofa_stat(stats, "points", "pts"),
        "reb": sofa_stat(stats, "rebounds", "totalRebounds", "reb"),
        "ast": sofa_stat(stats, "assists", "ast"),
        "threes_made": p3m, "stl": sofa_stat(stats, "steals", "stl"),
        "blk": sofa_stat(stats, "blocks", "blk"), "tov": sofa_stat(stats, "turnovers", "tov"),
        "pir": sofa_stat(stats, "efficiency", "PIR", "pir"),
        "fgm": fgm, "fga": fga, "tpm": p3m, "tpa": p3a,
        "ftm": sofa_stat(stats, "freeThrowsMade", "ftm"),
        "fta": sofa_stat(stats, "freeThrowsAttempted", "fta"),
        "oreb": sofa_stat(stats, "offensiveRebounds", "oreb"),
        "dreb": sofa_stat(stats, "defensiveRebounds", "dreb"),
        "pf": sofa_stat(stats, "personalFouls", "fouls", "pf"),
        "plus_minus": sofa_stat(stats, "plusMinus", "plus_minus"),
        "starter": not bool(line.get("substitute", False)),
        "position": player.get("position") or line.get("position"),
        "jersey": line.get("shirtNumber") or line.get("jerseyNumber"),
        "dnp_reason": dnp_reason, "ingestion_version": SOFA_VERSION, "source": "sofascore",
    }


def run_sofascore_enrichment():
    """Best-effort SofaScore enrichment; never blocks successful SportAPI ingestion."""
    today = datetime.now(SOFA_TZ).date()
    dates = [(today + timedelta(days=i)).isoformat() for i in range(-7, 3)]
    start = datetime.combine(today - timedelta(days=8), datetime.min.time(), SOFA_TZ).astimezone(timezone.utc)
    end = datetime.combine(today + timedelta(days=3), datetime.max.time(), SOFA_TZ).astimezone(timezone.utc)

    games = (sb.table("games").select("id,start_time,home_team_id,away_team_id")
             .gte("start_time", start.isoformat()).lte("start_time", end.isoformat()).limit(1000).execute().data or [])
    team_ids = list({tid for game in games for tid in (game.get("home_team_id"), game.get("away_team_id")) if tid})
    teams = sb.table("teams").select("id,name").in_("id", team_ids).limit(1000).execute().data or [] if team_ids else []
    team_names = {t["id"]: sofa_norm(t.get("name")) for t in teams}
    game_map = {}
    for game in games:
        home, away = team_names.get(game.get("home_team_id")), team_names.get(game.get("away_team_id"))
        if not home or not away or not game.get("start_time"):
            continue
        try:
            dt = datetime.fromisoformat(str(game["start_time"]).replace("Z", "+00:00"))
            local_day = dt.astimezone(SOFA_TZ).date().isoformat()
        except (TypeError, ValueError):
            continue
        game_map[(local_day, home, away)] = game
        game_map[(local_day, away, home)] = game

    player_map = {}
    offset = 0
    while True:
        page = sb.table("players").select("id,full_name").range(offset, offset + 999).execute().data or []
        for player in page:
            key = sofa_norm(player.get("full_name"))
            if key:
                player_map.setdefault(key, player["id"])
        if len(page) < 1000:
            break
        offset += 1000

    events = {}
    failed_days = []
    for day in dates:
        # A blocked/unavailable date must not discard events already collected
        # or prevent later dates from being checked. SofaScore is secondary;
        # SportAPI remains the canonical source for the refresh.
        try:
            payload = sofa_get(f"/sport/basketball/scheduled-events/{day}")
        except Exception as exc:
            failed_days.append(day)
            logging.warning("SofaScore scheduled events unavailable for %s; continuing: %s", day, exc)
            continue
        for event in payload.get("events", []) or []:
            tournament = event.get("tournament") or {}
            unique = tournament.get("uniqueTournament") or {}
            labels = [sofa_norm(tournament.get("name")), sofa_norm(unique.get("name")),
                      sofa_norm(tournament.get("slug")), sofa_norm(unique.get("slug"))]
            if event.get("id") and any("euroleague" in label for label in labels):
                events[str(event["id"])] = event
    if failed_days:
        logging.warning("SofaScore scheduled-events failures: %d/%d dates (%s)",
                        len(failed_days), len(dates), ", ".join(failed_days))

    rows, matched, unmatched = [], 0, 0
    for event_id, event in events.items():
        status = (event.get("status") or {}).get("type", "")
        if status not in ("finished", "after_overtime", "ended"):
            continue
        timestamp = event.get("startTimestamp")
        home = sofa_norm((event.get("homeTeam") or {}).get("name"))
        away = sofa_norm((event.get("awayTeam") or {}).get("name"))
        if not timestamp or not home or not away:
            continue
        start_dt = datetime.fromtimestamp(int(timestamp), timezone.utc)
        day = start_dt.astimezone(SOFA_TZ).date().isoformat()
        game = game_map.get((day, home, away)) or game_map.get((day, away, home))
        if not game:
            unmatched += 1
            logging.info("SofaScore event %s not matched to SportAPI game; skipped", event_id)
            continue
        try:
            payload = sofa_get(f"/event/{event_id}/lineups")
        except Exception as exc:
            logging.warning("SofaScore lineups unavailable for event %s: %s", event_id, exc)
            continue
        sides = payload.get("event") or payload
        for side, team_field in (("home", "home_team_id"), ("away", "away_team_id")):
            side_data = sides.get(side) or {}
            team_id = game.get(team_field)
            for line in side_data.get("players", []) or []:
                player = line.get("player") or {}
                player_id = player_map.get(sofa_norm(player.get("name")))
                if player_id:
                    rows.append(sofa_line_row(game["id"], player_id, team_id, line))
            # Only explicit missingPlayers entries count as DNP; omitted players do not.
            for missing in side_data.get("missingPlayers", []) or []:
                player = missing.get("player") or missing
                player_id = player_map.get(sofa_norm(player.get("name")))
                if player_id:
                    reason = missing.get("reason") or missing.get("type") or "SofaScore missing player"
                    rows.append(sofa_line_row(game["id"], player_id, team_id,
                                              {"player": player, "statistics": {}}, str(reason)))
        matched += 1
        time.sleep(0.4)

    unique = {(r["game_id"], r["player_id"], r["source"]): r for r in rows}
    if unique:
        sb.table("player_boxscores").upsert(list(unique.values()), on_conflict="game_id,player_id,source").execute()
    logging.info("SofaScore enrichment: %d rows, %d matched games, %d unmatched events", len(unique), matched, unmatched)



# --- BasketNews injury report archive (best-effort, source snapshots) ---
BASKETNEWS_REPORT_URL = "https://basketnews.com/news-212393-euroleague-injury-report-updated.html"
BASKETNEWS_PAGE_URL = "https://basketnews.com/leagues/25-euroleague/injured.html"

class _BNTableParser(HTMLParser):
    """Keep visible cell text plus image/link labels used for team logos."""
    def __init__(self):
        super().__init__()
        self.rows, self.row, self.cell = [], None, None
        self.in_cell = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []
            self.in_cell = True
        elif self.in_cell and self.cell is not None:
            # BasketNews often identifies a team only in its logo's alt/title.
            for key in ("alt", "title", "aria-label", "data-team"):
                value = attrs.get(key)
                if value and str(value).strip():
                    self.cell.append(" ".join(str(value).split()))

    def handle_data(self, data):
        if self.in_cell and self.cell is not None:
            value = " ".join(str(data).split())
            if value:
                self.cell.append(value)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.in_cell:
            self.row.append(" ".join(self.cell or []))
            self.cell, self.in_cell = None, False
        elif tag == "tr" and self.row is not None:
            if self.row:
                self.rows.append(self.row)
            self.row = None


def basketnews_norm(value):
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = "".join(c for c in value if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", value.lower())


def parse_basketnews_historical_rounds(line):
    """Return every explicitly mentioned historical DNP/out round.

    Handles hyphen, en/em dash, the word 'and', and optional whitespace.
    It deliberately does not infer absences from the current report status.
    """
    text = str(line or "")
    rounds = set()
    patterns = (
        # DNP in Rounds 1-14 / DNP Rounds 1–14 / DNP in Round 14
        r"\bDNP\b\s*(?:in\s+)?Rounds?\s*(\d{1,2})"
        r"(?:\s*(?:-|–|—|to|and)\s*(\d{1,2}))?",
        # did not play / missed Rounds 1-14
        r"\b(?:did\s+not\s+play|missed)\b\s*(?:in\s+)?Rounds?\s*(\d{1,2})"
        r"(?:\s*(?:-|–|—|to|and)\s*(\d{1,2}))?",
        # ruled out for Round(s) 1-14
        r"\b(?:ruled\s+)?out\s+for\s+Rounds?\s*(\d{1,2})"
        r"(?:\s*(?:-|–|—|to|and)\s*(\d{1,2}))?",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, text, re.IGNORECASE):
            first = int(match.group(1))
            last = int(match.group(2) or first)
            if 1 <= first <= last <= 40:
                rounds.update(range(first, last + 1))
    return sorted(rounds)


def run_basketnews_availability_archive():
    """Archive explicit OUT / injury report rows; never infer from a missing boxscore row."""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; EURO-PICKS/1.0)",
               "Accept": "text/html,application/xhtml+xml", "Referer": "https://basketnews.com/"}
    page = None
    used_url = None
    for url in (BASKETNEWS_REPORT_URL, BASKETNEWS_PAGE_URL):
        try:
            response = requests.get(url, headers=headers, timeout=(10, 30))
            if response.status_code in (403, 429):
                logging.warning("BasketNews blocked request (%s) for %s", response.status_code, url)
                continue
            response.raise_for_status()
            if len(response.text) > 5000:
                page, used_url = response.text, url
                break
        except Exception as exc:
            logging.warning("BasketNews report unavailable at %s: %s", url, exc)
    if not page:
        logging.warning("BasketNews availability archive skipped; no source page could be fetched")
        return

    parser = _BNTableParser()
    parser.feed(page)
    rows = parser.rows
    # Current report tables normally expose player, status, round and comments.
    # Team headings are retained as context for following rows.
    teams = sb.table("teams").select("id,name").limit(1000).execute().data or []
    players = sb.table("players").select("id,full_name").limit(5000).execute().data or []
    team_lookup = {basketnews_norm(t.get("name")): t for t in teams}
    player_lookup = {basketnews_norm(p.get("full_name")): p for p in players}
    team_names = sorted([(name, row) for name, row in team_lookup.items() if name], key=lambda x: len(x[0]), reverse=True)
    player_names = sorted([(name, row) for name, row in player_lookup.items() if name], key=lambda x: len(x[0]), reverse=True)

    # Flatten table cells and extract only rows with an explicit player and status.
    # Team association is determined from the surrounding table/header text.
    text_rows = [" ".join(r) for r in rows if r]
    full_text = "\n".join(text_rows)
    current_round = None
    round_match = re.search(r"Round\s+(\d+)", full_text, re.I)
    if round_match: current_round = int(round_match.group(1))
    if not current_round:
        logging.warning("BasketNews page had no readable round number; no availability rows stored")
        return

    team_context = None
    out_rows = []
    for cells in rows:
        line = " ".join(cells)
        if not line:
            continue
        normalized_line = basketnews_norm(line)
        player = next((p for name, p in player_names if name and name in normalized_line), None)

        # Prefer a team explicitly present in this very row (including logo alt
        # text). Only update the carried context from a team-only/header row;
        # never let a stale team label silently override a player's row.
        row_team = next((team for name, team in team_names if name and name in normalized_line), None)
        if row_team is not None:
            if player is None:
                team_context = row_team
            else:
                team_context = row_team
        team_for_player = row_team or team_context
        if player is None or team_for_player is None:
            continue
        low = line.lower()
        status = None
        if re.search(r"\bout\b", low): status = "out"
        elif re.search(r"\binjured\b|injury|surgery|strain|tear|fracture|sprain|illness", low): status = "injured"
        elif re.search(r"suspend", low): status = "suspended"
        elif re.search(r"not included in official euroleague roster|deregistered", low): status = "not_in_roster"
        elif re.search(r"doubtful|uncertain|questionable|game.time", low): status = "uncertain"
        if not status: continue

        # BasketNews' current-round status often includes historical availability
        # in the comments, e.g. "DNP in Rounds 13-14". Archive those exact past
        # rounds as confirmed non-appearances too; do not mark the current round
        # absent merely because the status is uncertain.
        historical_rounds = parse_basketnews_historical_rounds(line)
        if historical_rounds:
            logging.info(
                "BasketNews historical DNP parsed: player=%s team=%s rounds=%s",
                player.get("full_name"), team_for_player.get("name"), historical_rounds,
            )
        reported_rounds = historical_rounds if historical_rounds else [current_round]
        archived_status = "out" if historical_rounds else status
        for report_round in reported_rounds:
            out_rows.append({
                "competition": "EuroLeague", "player_id": player["id"], "team_id": team_for_player["id"],
                "round_number": report_round, "status": archived_status, "reason": line[:1000],
                "source": "basketnews", "source_url": used_url,
                "reported_at": datetime.now(timezone.utc).isoformat(),
            })
    if out_rows:
        sb.table("player_availability").upsert(
            out_rows, on_conflict="competition,player_id,team_id,round_number,source"
        ).execute()
    archived_rounds = sorted({r["round_number"] for r in out_rows})
    archived_statuses = {}
    for row in out_rows:
        archived_statuses[row["status"]] = archived_statuses.get(row["status"], 0) + 1
    logging.info(
        "BasketNews availability archive: parsed %d table rows; stored %d rows; "
        "report Round %s; archived rounds %s; statuses %s",
        len(rows), len(out_rows), current_round, archived_rounds, archived_statuses
    )


# --- Official EuroLeague boxscore fallback (public league API) ---
EUROLEAGUE_API = "https://api-live.euroleague.net/v2"
EUROLEAGUE_HEADERS = {"Accept": "application/json", "User-Agent": "Mozilla/5.0 EURO-PICKS/1.0"}
EUROLEAGUE_VERSION = "euroleague_official_v1"


def euroleague_get(path, params=None):
    response = requests.get(EUROLEAGUE_API + path, params=params,
                            headers=EUROLEAGUE_HEADERS, timeout=(10, 40))
    response.raise_for_status()
    return response.json()


def euro_norm(value):
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = "".join(c for c in value if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", value.lower())


def euro_num(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        value = value.strip()
        if not value or value in ("-", "--"):
            return None
        if ":" in value:
            try:
                mm, ss = value.split(":", 1)
                return int(mm) + int(ss) / 60
            except (ValueError, TypeError):
                return None
        match = re.search(r"-?\d+(?:\.\d+)?", value)
        return float(match.group()) if match else None
    return None


def euro_pick(source, *names):
    """Read a stat field from either a flat or nested official boxscore row."""
    if not isinstance(source, dict):
        return None
    normalized = {re.sub(r"[^a-z0-9]", "", str(k).lower()): v for k, v in source.items()}
    for name in names:
        key = re.sub(r"[^a-z0-9]", "", name.lower())
        if key in normalized:
            return euro_num(normalized[key])
    return None


def euro_official_player_row(game_id, player_id, team_id, raw):
    person = raw.get("person") or raw.get("player") or raw.get("personInfo") or {}
    stats = raw.get("statistics") or raw.get("stats") or raw
    minutes = euro_pick(stats, "timePlayed", "minutes", "min", "playTime")
    p2m = euro_pick(stats, "twoPointersMade", "twoPointFieldGoalsMade", "fieldGoalsMade2", "twoPM")
    p2a = euro_pick(stats, "twoPointersAttempted", "twoPointFieldGoalsAttempted", "fieldGoalsAttempted2", "twoPA")
    p3m = euro_pick(stats, "threePointersMade", "threePointFieldGoalsMade", "fieldGoalsMade3", "threePM")
    p3a = euro_pick(stats, "threePointersAttempted", "threePointFieldGoalsAttempted", "fieldGoalsAttempted3", "threePA")
    fgm = euro_pick(stats, "fieldGoalsMade", "fgm")
    fga = euro_pick(stats, "fieldGoalsAttempted", "fga")
    if fgm is None and p2m is not None and p3m is not None:
        fgm = p2m + p3m
    if fga is None and p2a is not None and p3a is not None:
        fga = p2a + p3a
    return {
        "game_id": game_id, "player_id": player_id, "team_id": team_id,
        "minutes": minutes,
        "pts": euro_pick(stats, "points", "pts"),
        "reb": euro_pick(stats, "totalRebounds", "rebounds", "reb"),
        "ast": euro_pick(stats, "assists", "ast"),
        "threes_made": p3m, "stl": euro_pick(stats, "steals", "stl"),
        "blk": euro_pick(stats, "blocks", "blk"), "tov": euro_pick(stats, "turnovers", "tov"),
        "pir": euro_pick(stats, "valuation", "pir", "efficiency"),
        "fgm": fgm, "fga": fga, "tpm": p3m, "tpa": p3a,
        "ftm": euro_pick(stats, "freeThrowsMade", "freeThrowMade", "ftm"),
        "fta": euro_pick(stats, "freeThrowsAttempted", "freeThrowAttempted", "fta"),
        "oreb": euro_pick(stats, "offensiveRebounds", "reboundsOffensive", "oreb"),
        "dreb": euro_pick(stats, "defensiveRebounds", "reboundsDefensive", "dreb"),
        "pf": euro_pick(stats, "foulsCommitted", "personalFouls", "fouls", "pf"),
        "plus_minus": euro_pick(stats, "plusMinus", "plus_minus"),
        "starter": raw.get("starter"), "position": person.get("position"),
        "jersey": person.get("jersey") or person.get("dorsal"),
        "dnp_reason": None, "ingestion_version": EUROLEAGUE_VERSION,
        # Keep the canonical source key so the app can read these rows without
        # needing a frontend migration. Official data overwrites missing API stats.
        "source": SOURCE,
    }


def run_official_euroleague_boxscores(local_now):
    """Fill missing/empty player boxscores from EuroLeague's own public API."""
    season_code = f"E{local_now.year}"
    try:
        payload = euroleague_get(f"/competitions/E/seasons/{season_code}/games")
    except Exception as exc:
        logging.exception("Official EuroLeague games feed unavailable (%s): %s", season_code, exc)
        return
    official_games = payload.get("data", []) if isinstance(payload, dict) else payload
    if not isinstance(official_games, list):
        logging.warning("Official EuroLeague games feed had unexpected shape: %s", type(official_games).__name__)
        return

    db_games = (sb.table("games").select("id,start_time,home_team_id,away_team_id,status")
                .gte("start_time", (local_now - timedelta(days=12)).astimezone(timezone.utc).isoformat())
                .lte("start_time", (local_now + timedelta(days=2)).astimezone(timezone.utc).isoformat())
                .limit(500).execute().data or [])
    team_ids = list({x for g in db_games for x in (g.get("home_team_id"), g.get("away_team_id")) if x})
    teams = sb.table("teams").select("id,name").in_("id", team_ids).limit(1000).execute().data or [] if team_ids else []
    team_names = {x["id"]: euro_norm(x.get("name")) for x in teams}
    player_records = sb.table("players").select("id,full_name").limit(10000).execute().data or []
    player_by_name = {}
    for player in player_records:
        key = euro_norm(player.get("full_name"))
        if key:
            player_by_name.setdefault(key, player["id"])

    def team_code(game, side):
        obj = game.get(side) or game.get("local" if side == "home" else "road") or {}
        return euro_norm(obj.get("name") or obj.get("clubName") or obj.get("code") or obj.get("clubCode"))

    def game_day(game):
        raw_date = game.get("date") or game.get("dateTime") or game.get("utcDate") or game.get("startDate")
        if not raw_date:
            return None
        try:
            dt = datetime.fromisoformat(str(raw_date).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(ZoneInfo("Europe/Belgrade")).date()
        except ValueError:
            return None

    fetched = written = unmatched = 0
    box_rows, new_players = [], []
    for official in official_games:
        code = official.get("gameCode") or official.get("gamecode") or official.get("code")
        if code is None:
            continue
        day = game_day(official)
        home_name, away_name = team_code(official, "home"), team_code(official, "away")
        if not day or not home_name or not away_name:
            continue
        candidates = []
        for db_game in db_games:
            try:
                dt = datetime.fromisoformat(str(db_game["start_time"]).replace("Z", "+00:00"))
                db_day = dt.astimezone(ZoneInfo("Europe/Belgrade")).date()
            except (KeyError, ValueError, TypeError):
                continue
            if db_day != day:
                continue
            dh, da = team_names.get(db_game.get("home_team_id"), ""), team_names.get(db_game.get("away_team_id"), "")
            if (home_name in dh or dh in home_name) and (away_name in da or da in away_name):
                candidates.append((2, db_game))
            elif (home_name in da or da in home_name) and (away_name in dh or dh in away_name):
                candidates.append((1, db_game))
        if not candidates:
            unmatched += 1
            continue
        db_game = sorted(candidates, key=lambda x: x[0], reverse=True)[0][1]
        game_id = db_game["id"]
        try:
            stats_payload = euroleague_get(f"/competitions/E/seasons/{season_code}/games/{code}/stats")
        except Exception as exc:
            logging.warning("Official EuroLeague boxscore unavailable for gameCode=%s: %s", code, exc)
            continue
        sides = stats_payload if isinstance(stats_payload, dict) else {}
        game_rows = []
        for side_key, db_team_key in (("local", "home_team_id"), ("road", "away_team_id")):
            side = sides.get(side_key) or {}
            team_id = db_game.get(db_team_key)
            for raw in side.get("players", []) or []:
                person = raw.get("person") or raw.get("player") or raw.get("personInfo") or {}
                name = person.get("name") or raw.get("name") or raw.get("playerName")
                if not name:
                    continue
                player_id = player_by_name.get(euro_norm(name))
                if not player_id:
                    source_id = person.get("code") or person.get("id") or euro_norm(name)
                    player_id = f"euroleague:player:{source_id}"
                    player_by_name[euro_norm(name)] = player_id
                    new_players.append({"id": player_id, "full_name": name,
                                        "source": "euroleague_official", "source_player_id": str(source_id)})
                game_rows.append(euro_official_player_row(game_id, player_id, team_id, raw))
        if game_rows:
            box_rows.extend(game_rows)
            fetched += 1
            logging.info("Official EuroLeague boxscore gameCode=%s -> %s: %d player rows", code, game_id, len(game_rows))
        else:
            logging.warning("Official EuroLeague boxscore gameCode=%s returned no player rows", code)
        time.sleep(0.25)

    if new_players:
        upsert("players", new_players)
    if box_rows:
        upsert("player_boxscores", box_rows, "game_id,player_id,source")
        written = len(deduplicate(box_rows, "game_id,player_id,source"))
    logging.info("Official EuroLeague fallback: %d games fetched, %d player rows upserted, %d games unmatched", fetched, written, unmatched)

def main():
    # GitHub cron is UTC. The workflow has 22:00 and 23:00 UTC triggers;
    # select the trigger matching Belgrade's current UTC offset. This remains
    # correct if GitHub starts the job late (e.g. at 02:02 local time).
    # Manual workflow_dispatch runs are always allowed.
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    local_now = datetime.now(ZoneInfo("Europe/Belgrade"))
    if event_name == "schedule":
        scheduled_cron = None
        event_path = os.environ.get("GITHUB_EVENT_PATH")
        if event_path and os.path.exists(event_path):
            try:
                with open(event_path, "r", encoding="utf-8") as event_file:
                    scheduled_cron = json.load(event_file).get("schedule")
            except (OSError, ValueError, AttributeError):
                logging.warning("Could not read GitHub schedule metadata; applying safe time guard")
        expected_cron_hour = "23" if local_now.utcoffset() == timedelta(hours=1) else "22"
        is_correct_dst_trigger = scheduled_cron in (None, f"0 {expected_cron_hour} * * *")
        if not is_correct_dst_trigger:
            logging.info(
                "Skipping non-midnight DST trigger %r; Belgrade time is %s (UTC offset %s)",
                scheduled_cron, local_now.isoformat(), local_now.utcoffset(),
            )
            return
        logging.info(
            "Accepted daily scheduled refresh (trigger %r); Belgrade time is %s",
            scheduled_cron, local_now.isoformat(),
        )
    elif event_name == "workflow_dispatch":
        logging.info("Manual refresh requested; bypassing automatic schedule guard")

    leagues = get("/leagues").get("data", []) or []
    euro_leagues = [league for league in leagues if is_euroleague(league)]
    euro_ids = {str(league.get("id")) for league in euro_leagues if league.get("id") is not None}
    if not euro_ids:
        logging.warning("SportAPI did not return a recognisable EuroLeague competition; no games ingested")
        logging.info("Available competition names: %s", [x.get("name") for x in leagues])
        return
    logging.info("EuroLeague competitions selected: %s", [x.get("name") for x in euro_leagues])

    today = local_now.date()
    # Scheduled games use a short rolling window. Finished games are read for
    # the whole current season so the v3 marker can repair historical gaps once.
    wanted_dates = {
        (today + timedelta(days=offset)).isoformat()
        for offset in range(-7, 3)
    }
    games_by_id = {}

    # Use the league's own schedule/results endpoint instead of the global
    # date endpoint, which returned an empty data array for every requested day.
    # The league endpoint supports separate finished and scheduled lists.
    for league in euro_leagues:
        slug = league.get("slug") or "euroleague"
        season = league.get("current_season")
        for status in ("finished", "scheduled"):
            params = {"status": status, "limit": 200}
            if season:
                params["season"] = str(season)
            payload = get(f"/leagues/{slug}/games", params)
            data = payload.get("data", []) or []
            logging.info("EuroLeague %s endpoint (%s): API returned %d games", status, season, len(data))
            for game in data:
                if game.get("id") is None:
                    continue
                start_value = game.get("start") or game.get("date")
                if start_value:
                    try:
                        start_dt = datetime.fromisoformat(str(start_value).replace("Z", "+00:00"))
                        if start_dt.tzinfo is None:
                            start_dt = start_dt.replace(tzinfo=ZoneInfo("UTC"))
                        local_day = start_dt.astimezone(ZoneInfo("Europe/Belgrade")).date().isoformat()
                        if status == "scheduled" and local_day not in wanted_dates:
                            continue
                    except (TypeError, ValueError):
                        logging.warning("Could not parse game date %r for game %s", start_value, game.get("id"))
                        continue
                games_by_id[str(game["id"])] = game

    season_by_league = {str(x.get("id")): x.get("current_season") for x in euro_leagues}
    competition_rows, season_rows, team_rows, game_rows = [], [], [], []
    for league in euro_leagues:
        lid = str(league["id"])
        cid = f"sportapi:competition:{lid}"
        competition_rows.append({
            "id": cid, "name": league.get("name") or league.get("slug"),
            "country": league.get("country"), "gender": league.get("gender"),
            "level": league.get("type"), "source": SOURCE,
            "source_competition_id": lid, "active": True,
        })
        season = league.get("current_season")
        if season:
            season_rows.append({
                "id": f"sportapi:season:{lid}:{season}", "competition_id": cid,
                "season_name": str(season), "source": SOURCE,
            })

    finished = []
    for game in games_by_id.values():
        league = game.get("league") or {}
        lid = str(league.get("id"))
        season = game.get("season") or season_by_league.get(lid)
        season_id = f"sportapi:season:{lid}:{season}" if season else None
        home, away = game.get("home") or {}, game.get("away") or {}
        for team in (home, away):
            if team.get("id") is not None:
                team_rows.append({
                    "id": f"sportapi:team:{team['id']}",
                    "name": team.get("name") or str(team["id"]),
                    "country": None, "source": SOURCE, "source_team_id": str(team["id"]),
                })
        game_rows.append({
            "id": f"sportapi:game:{game['id']}", "competition_season_id": season_id,
            "start_time": game.get("start"),
            "home_team_id": f"sportapi:team:{home['id']}" if home.get("id") is not None else None,
            "away_team_id": f"sportapi:team:{away['id']}" if away.get("id") is not None else None,
            "home_score": home.get("score"), "away_score": away.get("score"),
            "status": game.get("status"), "source": SOURCE,
        })
        game_status = str(game.get("status", "")).strip().upper().replace(" ", "_")
        finished_statuses = {"FT", "AOT", "FINISHED", "AFTER_OVERTIME", "ENDED", "COMPLETED"}
        if game_status in finished_statuses:
            # Do not rely on has_boxscore: that flag can lag behind the final
            # result. Try the player endpoint and log an empty response for retry.
            finished.append(game)

    upsert("competitions", competition_rows)
    upsert("competition_seasons", season_rows)
    upsert("teams", team_rows)
    upsert("games", game_rows)
    logging.info("EuroLeague: %d games found across four dates; %d finished games advertise box scores", len(game_rows), len(finished))

    player_rows, box_rows = [], []
    fetched_games = skipped_games = dnp_count = 0
    for game in finished:
        # Always retry recent finished games. Providers can publish final scores
        # before player boxscores, and a partial earlier response must not
        # permanently suppress a later complete fetch. Older v3 games are skipped.
        start_value = game.get("start") or game.get("date")
        is_recent_game = True
        if start_value:
            try:
                start_dt = datetime.fromisoformat(str(start_value).replace("Z", "+00:00"))
                if start_dt.tzinfo is None:
                    start_dt = start_dt.replace(tzinfo=ZoneInfo("UTC"))
                game_day = start_dt.astimezone(ZoneInfo("Europe/Belgrade")).date()
                is_recent_game = (local_now.date() - game_day).days <= 10
            except (TypeError, ValueError):
                logging.warning("Could not parse finished game date %r for game %s; retrying boxscore", start_value, game.get("id"))
        if not is_recent_game and already_has_current_boxscore(game["id"]):
            skipped_games += 1
            continue

        payload = get(f"/games/{game['id']}/players")
        sides = payload.get("data") or {}
        game_rows_for_box = []
        game_dnp = 0

        for side in ("home", "away"):
            team_id = (game.get(side) or {}).get("id")
            for line in sides.get(side, []) or []:
                player = line.get("player") or {}
                pid = player.get("id")
                if pid is None:
                    logging.warning("Skipping player row without player ID in game %s", game["id"])
                    continue

                player_key = f"sportapi:player:{pid}"
                player_rows.append({
                    "id": player_key,
                    "full_name": player.get("name") or player.get("slug") or str(pid),
                    "source": SOURCE, "source_player_id": str(pid),
                })

                dnp_reason = line.get("dnp")
                is_dnp = bool(dnp_reason)
                if is_dnp:
                    game_dnp += 1

                game_rows_for_box.append({
                    "game_id": f"sportapi:game:{game['id']}",
                    "player_id": player_key,
                    "team_id": f"sportapi:team:{team_id}" if team_id is not None else None,
                    "minutes": as_number(line.get("minutes")),
                    "pts": as_number(line.get("pts")),
                    "reb": as_number(line.get("reb")),
                    "ast": as_number(line.get("ast")),
                    "threes_made": as_number(line.get("tpm")),
                    "stl": as_number(line.get("stl")),
                    "blk": as_number(line.get("blk")),
                    "tov": as_number(line.get("tov")),
                    "pir": None,
                    "fgm": as_number(line.get("fgm")),
                    "fga": as_number(line.get("fga")),
                    "tpm": as_number(line.get("tpm")),
                    "tpa": as_number(line.get("tpa")),
                    "ftm": as_number(line.get("ftm")),
                    "fta": as_number(line.get("fta")),
                    "oreb": as_number(line.get("oreb")),
                    "dreb": as_number(line.get("dreb")),
                    "pf": as_number(line.get("pf")),
                    "plus_minus": as_number(line.get("plus_minus")),
                    "starter": line.get("starter"),
                    "position": player.get("position"),
                    "jersey": player.get("jersey"),
                    "dnp_reason": str(dnp_reason) if is_dnp else None,
                    "ingestion_version": INGESTION_VERSION,
                    "source": SOURCE,
                })

        if game_rows_for_box:
            box_rows.extend(game_rows_for_box)
            fetched_games += 1
            dnp_count += game_dnp
            logging.info("Game %s: %d player rows, %d DNP", game["id"], len(game_rows_for_box), game_dnp)
        else:
            logging.warning("No player rows returned for game %s; it may be retried tomorrow", game["id"])

    upsert("players", player_rows)
    upsert("player_boxscores", box_rows, "game_id,player_id,source")
    logging.info("Fetched expanded boxscores for %d games; skipped %d already %s games", fetched_games, skipped_games, INGESTION_VERSION)
    logging.info("Upserted %d player rows; DNP rows: %d", len(deduplicate(player_rows, "id")), dnp_count)

    try:
        run_official_euroleague_boxscores(local_now)
    except Exception as exc:
        logging.exception("Official EuroLeague boxscore fallback failed; continuing: %s", exc)

    try:
        run_sofascore_enrichment()
    except Exception as exc:
        # SofaScore is secondary: a block or schema/API change must not undo SportAPI data.
        logging.exception("SofaScore enrichment failed; SportAPI refresh remains successful: %s", exc)

    try:
        run_basketnews_availability_archive()
    except Exception as exc:
        logging.exception("BasketNews availability archive failed; core refresh remains successful: %s", exc)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        logging.exception("Ingestion failed: %s", exc)
        sys.exit(1)
