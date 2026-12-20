#flake8: noqanimport asyncio
import json
import logging
import urllib.request
import os
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import datetime as _dt
from sqlalchemy import text as T
import httpx
from sqlalchemy import text as _text
from telegram import Update
from telegram.ext import CommandHandler, ContextTypes

from flask_app import create_app
from models import Game, Participant, Pick, Week, db
import json, re, urllib.request

# Logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("jobs")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_API_URL = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
ADMIN_IDS = {
    int(x) for x in os.getenv("ADMIN_USER_IDS", "").replace(" ", "").split(",") if x.isdigit()
}

PT = ZoneInfo("America/Los_Angeles")

# -------- ESPN odds import (isolated helper) ---------------------------------

# Public scoreboard endpoint:
# Example: https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard?seasontype=2&year=2025&week=7
ESPN_SCOREBOARD = (
    "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
    "?seasontype=2&year={year}&week={week}"
)

def import_odds_upcoming() -> dict:
    """
    Refresh spreads for the upcoming week from The Odds API and write into
    games.favorite_team / games.spread_pts.

    - Tuesday guard in PT (overridable with ALLOW_ANYDAY)
    - Idempotent: safe to run multiple times
    - Picks a priority book; falls back to any book that has 'spreads'
    - Always stores the favorite's line as a NEGATIVE number
    """
    import os
    import datetime as dt
    from decimal import Decimal
    from zoneinfo import ZoneInfo
    import requests
    from sqlalchemy import text as T

    from flask_app import create_app
    from models import db

    # --------- Tuesday guard (PT), with ALLOW_ANYDAY override ----------
    now_pt = dt.datetime.now(ZoneInfo("America/Los_Angeles"))
    allow_anyday = os.getenv("ALLOW_ANYDAY", "").strip().lower() in {"1", "true", "yes", "on"}
    if not allow_anyday and now_pt.weekday() != 1:  # Monday=0, Tuesday=1
        msg = {"ok": False, "reason": "skipped_non_tuesday", "now_pt": now_pt.isoformat()}
        print(msg)
        return msg

    # --------- API key ----------
    API = os.environ.get("ODDS_API_KEY")
    if not API:
        msg = {"ok": False, "error": "ODDS_API_KEY not set"}
        print(msg)
        return msg

    # --------- App / DB ----------
    app = create_app()
    with app.app_context():
        # 1) Find the upcoming week (first kickoff in the future)
        wk = db.session.execute(
            T("""
              SELECT w.season_year AS season, w.week_number AS week, MIN(g.game_time) AS first_kick
                FROM weeks w
                JOIN games g ON g.week_id = w.id
               WHERE g.game_time > NOW()
            GROUP BY w.season_year, w.week_number
            ORDER BY first_kick
               LIMIT 1
            """)
        ).mappings().first()

        if not wk:
            msg = {"ok": False, "error": "no_upcoming_week"}
            print(msg)
            return msg

        SEASON, WEEK = int(wk["season"]), int(wk["week"])

        # 2) Load that week's games; build a lookup by (away, home)
        rows = db.session.execute(
            T("""
              SELECT g.id, g.away_team, g.home_team
                FROM games g
                JOIN weeks w ON w.id = g.week_id
               WHERE w.season_year=:y AND w.week_number=:w
            """),
            {"y": SEASON, "w": WEEK},
        ).mappings().all()

        if not rows:
            msg = {"ok": False, "error": "no_games_for_week", "season": SEASON, "week": WEEK}
            print(msg)
            return msg

        # Normalize for robust matching
        def norm(s: str) -> str:
            return (s or "").strip().casefold()

        game_id_by_teams = {
            (norm(r["away_team"]), norm(r["home_team"])): int(r["id"]) for r in rows
        }

        # 3) Fetch OddsAPI once (3 days back → 14 days forward)
        SPORT = "americanfootball_nfl"
        DATE_FROM = (dt.datetime.utcnow() - dt.timedelta(days=3)).strftime("%Y-%m-%dT00:00:00Z")
        DATE_TO   = (dt.datetime.utcnow() + dt.timedelta(days=14)).strftime("%Y-%m-%dT00:00:00Z")
        url = f"https://api.the-odds-api.com/v4/sports/{SPORT}/odds"

        params = dict(
            apiKey=API,
            regions="us",
            markets="spreads",
            oddsFormat="american",
            dateFormat="iso",
            commenceTimeFrom=DATE_FROM,
            commenceTimeTo=DATE_TO,
        )

        try:
            resp = requests.get(url, params=params, timeout=30)
            resp.raise_for_status()
            events = resp.json()
            if not isinstance(events, list):
                raise ValueError("Unexpected OddsAPI payload")
        except Exception as e:
            msg = {"ok": False, "error": f"odds_api_request_failed: {e}"}
            print(msg)
            return msg

        # 4) Choose spreads from a priority book, else any book that has 'spreads'
        BOOK_PRIORITY = ["DraftKings", "BetMGM", "FanDuel", "BetOnline.ag", "BetRivers", "BetUS", "Bovada"]

        def pick_outcomes(bookmakers):
            # Return outcomes list for the chosen spreads market or None
            by_title = {bm.get("title"): bm for bm in (bookmakers or []) if isinstance(bm, dict)}
            # Try priority order first
            for name in BOOK_PRIORITY:
                bm = by_title.get(name)
                if not bm:
                    continue
                for mk in bm.get("markets", []):
                    if mk.get("key") == "spreads" and mk.get("outcomes"):
                        return mk["outcomes"], name
            # Fallback: first spreads market found
            for bm in (bookmakers or []):
                for mk in bm.get("markets", []):
                    if mk.get("key") == "spreads" and mk.get("outcomes"):
                        return mk["outcomes"], bm.get("title")
            return None, None

        updated = 0
        with_spread = 0
        ids_missing = []
        books_seen = set()

        for ev in events:
            away = norm(ev.get("away_team"))
            home = norm(ev.get("home_team"))
            gid = game_id_by_teams.get((away, home))
            if not gid:
                # Not in our current week (or name mismatch) — skip silently
                continue

            outcomes, book_used = pick_outcomes(ev.get("bookmakers"))
            if not outcomes:
                ids_missing.append(gid)
                continue

            # Determine favorite from outcomes:
            # point is negative for favorite on most feeds; using min(point) is safest
            try:
                fav = min(outcomes, key=lambda o: float(o.get("point", 0)))
                fav_name = fav.get("name")
                pts_raw = fav.get("point")
                if fav_name is None or pts_raw is None:
                    ids_missing.append(gid)
                    continue

                # Store as negative favorite line (e.g., -3.5)
                pts = -abs(Decimal(str(pts_raw)))

                db.session.execute(
                    T("""UPDATE games SET favorite_team=:fav, spread_pts=:pts
                          WHERE id=:gid
                            AND NOT EXISTS (SELECT 1 FROM picks p WHERE p.game_id = games.id)"""),
                    {"fav": fav_name, "pts": pts, "gid": gid},
                )
                updated += 1
                with_spread += 1
                if book_used:
                    books_seen.add(book_used)
            except Exception:
                ids_missing.append(gid)
                continue

        db.session.commit()

        result = {
            "ok": True,
            "season_year": SEASON,
            "week": WEEK,
            "updated": updated,
            "with_spread": with_spread,
            "ids_missing_spread": ids_missing,
            "books_seen": sorted(books_seen),
        }
        print(result)
        return result


def _safe(s):
    return (s or "").strip().lower()

def _parse_odds_from_competition(comp: dict) -> tuple[str | None, float | None]:
    """
    Returns (favorite_team_display_name, spread_float) if odds are present,
    else (None, None).

    ESPN odds shape we rely on:
      comp["odds"][0]["details"]  -> e.g. "PIT -5.5" or "DET -2.5"
      comp["competitors"][i]["team"]["abbreviation"] / ["displayName"]
    """
    odds = (comp.get("odds") or [])
    if not odds:
        return (None, None)

    first = odds[0] or {}
    details = (first.get("details") or "").strip()
    if not details:
        return (None, None)

    # details format like "PIT -5.5". Split on last space to be safe.
    parts = details.rsplit(" ", 1)
    if len(parts) != 2:
        return (None, None)

    fav_abbr, spread_txt = parts[0].strip(), parts[1].strip()
    try:
        spread = float(spread_txt.replace("½", ".5"))
    except Exception:
        return (None, None)

    # map abbreviation -> displayName using the two competitors
    fav_display = None
    for c in comp.get("competitors", []):
        team = c.get("team") or {}
        if _safe(team.get("abbreviation")) == _safe(fav_abbr):
            fav_display = team.get("displayName")
            break

    return (fav_display, spread if fav_display else None)

def import_odds_from_espn(season_year: int, week: int, *, dry_run: bool = False) -> dict:
    """
    Fetch odds for (season_year, week) and update games.favorite_team/spread_pts.

    Matching rule:
      - We build a key "away @ home" using ESPN event competitors' displayName,
        and match against your games rows by lowercased away/home team strings.

    Returns a summary dict with counts.
    """
    # 1) Fetch JSON
    url = ESPN_SCOREBOARD.format(year=season_year, week=week)
    with urllib.request.urlopen(url, timeout=20) as r:
        data = json.load(r)

    events = data.get("events") or []
    if not events:
        return {"status": "no_events", "season_year": season_year, "week": week, "updated": 0, "skipped": 0}

    # 2) Build a lookup from (away, home) -> (fav, spread)
    # ESPN puts competitors in an arbitrary order; we compute who is home.
    matchup_to_odds: dict[tuple[str, str], tuple[str, float]] = {}

    for ev in events:
        comps = ((ev.get("competitions") or [{}])[0]).get("competitors") or []
        if len(comps) < 2:
            continue
        # ESPN marks home with "homeAway": "home" | "away"
        home = next((c for c in comps if _safe(c.get("homeAway")) == "home"), None)
        away = next((c for c in comps if _safe(c.get("homeAway")) == "away"), None)
        if not home or not away:
            continue

        home_name = ((home.get("team") or {}).get("displayName") or "").strip()
        away_name = ((away.get("team") or {}).get("displayName") or "").strip()
        if not home_name or not away_name:
            continue

        fav_name, spread = _parse_odds_from_competition((ev.get("competitions") or [{}])[0])
        if fav_name and spread is not None:
            matchup_to_odds[(away_name.lower(), home_name.lower())] = (fav_name, float(spread))

    # 3) Read your games for that week and apply updates
    updated = 0
    skipped = 0

    rows = db.session.execute(
        T("""
        SELECT g.id, g.away_team, g.home_team, g.favorite_team, g.spread_pts
        FROM games g
        JOIN weeks w ON w.id = g.week_id
        WHERE w.season_year = :y AND w.week_number = :w
        ORDER BY g.id
        """),
        {"y": season_year, "w": week},
    ).mappings().all()

    for g in rows:
        key = (g["away_team"].strip().lower(), g["home_team"].strip().lower())
        if key not in matchup_to_odds:
            skipped += 1
            continue

        fav_name, spread = matchup_to_odds[key]

        # Only write if something changed or was missing
        cur_fav = (g["favorite_team"] or "").strip()
        cur_spr = g["spread_pts"]
        needs = (cur_fav != fav_name) or (cur_spr is None) or (float(cur_spr) != float(spread))

        if not needs:
            skipped += 1
            continue

        if not dry_run:
            db.session.execute(
                T("UPDATE games SET favorite_team=:f, spread_pts=:s WHERE id=:id"),
                {"f": fav_name, "s": spread, "id": g["id"]},
            )
        updated += 1

    if not dry_run and updated:
        db.session.commit()

    return {
        "status": "ok",
        "season_year": season_year,
        "week": week,
        "events": len(events),
        "updated": updated,
        "skipped": skipped,
    }
# -------- end ESPN odds import ----------------------------------------------


def _pt(dt_utc) -> str:
    """
    Format a UTC (or naive-UTC) datetime/string as Pacific Time.
    Example output: 'Thu 10/16 05:15 PM PT'
    """
    if not dt_utc:
        return "TBD"

    # Accept str or datetime
    if isinstance(dt_utc, str):
        # normalize 'Z' or naive
        s = dt_utc.replace("Z", "+00:00")
        try:
            dt_utc = datetime.fromisoformat(s)
        except Exception:
            return dt_utc  # fallback: show raw

    # Treat naive as UTC
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)

    local = dt_utc.astimezone(PT)
    # If you really want “PST” vs “PDT”, keep %Z. If you want a generic “PT”, hardcode it.
    return local.strftime("%a %m/%d %I:%M %p %Z").replace("PDT", "PT").replace("PST", "PT")


# --- ESPN NFL scoreboard (read-only fetch) ---
# Regular season = seasontype=2. Preseason(1), Postseason(3).
ESPN_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"

# --- Import a week from ESPN, including spreads (idempotent) ------------------
def import_week_from_espn(season_year: int, week: int) -> dict:
    """
    Ensure (season_year, week) exists in weeks; upsert all games for that week
    from ESPN into games (home/away/time/status/scores + favorite_team/spread_pts).
    Idempotent.
    """
    from datetime import datetime, timezone
    from sqlalchemy import text as _text

    # If you added my robust fetch, great; otherwise your existing one is fine.
    # It just needs to return dicts possibly containing: favorite_team, spread_pts.
    events = fetch_espn_scoreboard(week, season_year) or []

    def _parse_start(ts: str):
        if not ts:
            return None
        s = ts.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)  # store naive UTC
            return dt
        except Exception:
            return None

    def _coerce_float_or_none(x):
        try:
            return float(x) if x is not None else None
        except Exception:
            return None

    app = create_app()
    with app.app_context():
        # 1) Ensure the (season, week) exists and get week_id
        row = db.session.execute(
            _text("""
                INSERT INTO weeks (season_year, week_number)
                VALUES (:y, :w)
                ON CONFLICT (season_year, week_number) DO NOTHING
                RETURNING id
            """),
            {"y": season_year, "w": week},
        ).first()
        if row:
            week_id = row[0]
        else:
            week_id = db.session.execute(
                _text("SELECT id FROM weeks WHERE season_year=:y AND week_number=:w"),
                {"y": season_year, "w": week},
            ).scalar()

        if not events:
            # Nothing available yet—exit cleanly
            db.session.commit()
            return {
                "season_year": season_year,
                "week": week,
                "events": 0,
                "created": 0,
                "updated": 0,
                "note": "No events returned from ESPN",
            }

        state_to_status = {"pre": "scheduled", "in": "in_progress", "post": "final"}

        created = 0
        updated = 0

        for e in events:
            away = (e.get("away_team") or "").strip()
            home = (e.get("home_team") or "").strip()
            if not away or not home:
                continue  # skip junk rows

            start_dt = _parse_start(e.get("start_time"))
            status = state_to_status.get((e.get("state") or "").lower(), "scheduled")
            home_score = e.get("home_score")
            away_score = e.get("away_score")
            favorite_team = (e.get("favorite_team") or None)
            spread_pts = _coerce_float_or_none(e.get("spread_pts"))

            # 2) Try UPDATE existing row matched by teams within the week
            res = db.session.execute(
                _text("""
                    UPDATE games
                    SET game_time     = COALESCE(:game_time, game_time),
                        status        = COALESCE(:status, status),
                        home_score    = COALESCE(:home_score, home_score),
                        away_score    = COALESCE(:away_score, away_score),
                        -- Freeze the line once anyone has picked this game.
                        -- Scoring reads games.spread_pts at grade time, so
                        -- moving it after picks are in re-bets everyone at a
                        -- line they never saw. Scores/status keep syncing.
                        favorite_team = CASE
                            WHEN EXISTS (SELECT 1 FROM picks p WHERE p.game_id = games.id)
                            THEN favorite_team
                            ELSE COALESCE(:favorite_team, favorite_team) END,
                        spread_pts    = CASE
                            WHEN EXISTS (SELECT 1 FROM picks p WHERE p.game_id = games.id)
                            THEN spread_pts
                            ELSE COALESCE(:spread_pts, spread_pts) END
                    WHERE week_id=:week_id
                      AND lower(home_team)=lower(:home)
                      AND lower(away_team)=lower(:away)
                """),
                {
                    "game_time": start_dt,
                    "status": status,
                    "home_score": home_score,
                    "away_score": away_score,
                    "favorite_team": favorite_team,
                    "spread_pts": spread_pts,
                    "week_id": week_id,
                    "home": home,
                    "away": away,
                },
            )

            if res.rowcount == 0:
                # 3) INSERT new game
                db.session.execute(
                    _text("""
                        INSERT INTO games
                            (week_id, home_team, away_team, game_time, status,
                             home_score, away_score, favorite_team, spread_pts)
                        VALUES
                            (:week_id, :home, :away, :game_time, :status,
                             :home_score, :away_score, :favorite_team, :spread_pts)
                    """),
                    {
                        "week_id": week_id,
                        "home": home,
                        "away": away,
                        "game_time": start_dt,
                        "status": status,
                        "home_score": home_score,
                        "away_score": away_score,
                        "favorite_team": favorite_team,
                        "spread_pts": spread_pts,
                    },
                )
                created += 1
            else:
                updated += 1

        db.session.commit()
        return {
            "season_year": season_year,
            "week": week,
            "events": len(events),
            "created": created,
            "updated": updated,
        }


def ats_winners_for_week(week_number: int, season_year: int | None = None):
    """
    Compute Against-The-Spread winners for the given week, then count each participant's
    correct ATS picks. Push games are ignored (neither side gets credit).

    Returns: (counts_dict, winners_by_game, finals_count)
      - counts_dict: {participant_name: int}
      - winners_by_game: {game_id: "TEAM" | "PUSH" | None}
      - finals_count: number of FINAL games considered
    """
    from sqlalchemy import text as T
    app = create_app()
    with app.app_context():
        # Resolve season if not provided
        if season_year is None:
            season_year = db.session.execute(
                T("""
                    SELECT MAX(season_year)
                    FROM weeks
                    WHERE week_number = :w
                """),
                {"w": week_number},
            ).scalar()

        # Pull FINAL games with favorite/spread (may be NULL)
        games = db.session.execute(
            T("""
                SELECT g.id, w.season_year, w.week_number,
                       g.home_team, g.away_team, g.home_score, g.away_score,
                       g.status, g.favorite_team, g.spread_pts
                FROM games g
                JOIN weeks w ON w.id = g.week_id
                WHERE w.season_year = :y
                  AND w.week_number = :w
                  AND lower(coalesce(g.status,'')) = 'final'
                ORDER BY g.id
            """),
            {"y": season_year, "w": week_number},
        ).mappings().all()

        winners_by_game: dict[int, str | None] = {}
        finals_count = 0
        for g in games:
            finals_count += 1
            winners_by_game[g["id"]] = _ats_winner(
                g["home_team"], g["away_team"],
                g["home_score"], g["away_score"],
                g["favorite_team"], g["spread_pts"],
                week_number=week_number,
                season_year=season_year,  # Pass both for hybrid logic
            )

        # Count correct ATS picks (ignore PUSH/None)
        rows = db.session.execute(
            T("""
                SELECT p.participant_id,
                       (SELECT name FROM participants WHERE id = p.participant_id) AS name,
                       p.game_id, p.selected_team
                FROM picks p
                JOIN games g ON g.id = p.game_id
                JOIN weeks w ON w.id = g.week_id
                WHERE w.season_year = :y
                  AND w.week_number = :w
                  AND p.selected_team IS NOT NULL
            """),
            {"y": season_year, "w": week_number},
        ).mappings().all()

        counts: dict[str, int] = {}
        for r in rows:
            ats = winners_by_game.get(r["game_id"])
            if not ats or ats == "PUSH":
                continue  # no credit on push/unknown
            if (r["selected_team"] or "").strip().lower() == ats.strip().lower():
                counts[r["name"]] = counts.get(r["name"], 0) + 1

        return counts, winners_by_game, finals_count

def _ats_winner(home_team: str, away_team: str,
                home_score: int, away_score: int,
                favorite_team: str | None, spread_pts: float | None,
                week_number: int | None = None,
                season_year: int | None = None) -> str | None:
    """
    Returns the winner team name, or None for a push/tie.

    HYBRID LOGIC (2025 season only):
    - W2-W6: Straight-up winners (ignore spread even if present)
    - W7+: ATS (against the spread) winners

    2026+ seasons: ATS for all weeks.

    favorite_team is the team name (home or away) that is favored by spread_pts.
    spread_pts > 0 means the favorite must win by > spread to cover.
    """
    if home_score is None or away_score is None:
        return None

    # HYBRID: 2025 season W2-W6 use straight-up (ignore spread)
    # Future seasons (2026+) always use ATS
    if season_year == 2025 and week_number is not None and week_number <= 6:
        if home_score > away_score:
            return home_team
        if away_score > home_score:
            return away_team
        return None  # tie

    # All other cases: Use ATS if spread available
    if favorite_team and spread_pts is not None:
        spr = abs(float(spread_pts))  # Use abs() since DB stores negative spreads
        fav = (favorite_team or "").strip().lower()
        h = (home_team or "").strip().lower()
        a = (away_team or "").strip().lower()

        if fav == h:
            diff = (home_score - away_score) - spr   # home favorite
            if diff > 0:  # covered
                return home_team
            if diff < 0:  # underdog covers
                return away_team
            return None   # push
        elif fav == a:
            diff = (away_score - home_score) - spr   # away favorite
            if diff > 0:
                return away_team
            if diff < 0:
                return home_team
            return None

    # No spread/favorite -> straight-up
    if home_score > away_score:
        return home_team
    if away_score > home_score:
        return away_team
    return None


def _get_latest_season_year():
    from sqlalchemy import text as _text

    return db.session.execute(_text("SELECT MAX(season_year) FROM weeks")).scalar()

def _find_last_completed_week_number(season_year: int) -> int | None:
    """
    Return the highest week_number where ALL games are final (completed).
    """
    from sqlalchemy import text as _text
    row = db.session.execute(
        _text("""
            SELECT w.week_number
            FROM weeks w
            JOIN games g ON g.week_id = w.id
            WHERE w.season_year = :y
            GROUP BY w.week_number
            HAVING SUM(CASE WHEN COALESCE(g.status,'') <> 'final' THEN 1 ELSE 0 END) = 0
            ORDER BY w.week_number DESC
            LIMIT 1
        """),
        {"y": season_year},
    ).scalar()
    return int(row) if row is not None else None

def _find_upcoming_week_row(season_year: int, now_naive_utc):
    """
    Return the first week that clearly has a future kickoff time AND at least one game.
    If all game_time values are NULL for the next week, this will return None and the caller
    should fall back to last_completed + 1.
    """
    from sqlalchemy import text as _text

    rows = (
        db.session.execute(
            _text("""
                SELECT w.week_number,
                       MIN(g.game_time) AS first_kick,
                       COUNT(g.id)      AS games
                FROM weeks w
                LEFT JOIN games g ON g.week_id = w.id
                WHERE w.season_year = :y
                GROUP BY w.week_number
                ORDER BY w.week_number
            """),
            {"y": season_year},
        ).mappings().all()
    )

    # IMPORTANT: require at least 1 game AND a real (non-NULL) future kickoff
    for r in rows:
        if r["games"] and r["first_kick"] and r["first_kick"] > now_naive_utc:
            return r
    return None

def _compute_week_results(season_year: int, week: int):
    """
    Returns list of dicts: [{'participant_id':..., 'name':..., 'wins':int}, ...]
    Counts a win when pick matches ATS winner (from DB winner column) for FINAL games.
    """
    from sqlalchemy import text as _text

    rows = (
        db.session.execute(
            _text(
                """
        WITH week_games AS (
          SELECT g.id AS game_id,
                 g.winner AS winner  -- Use ATS winner stored in DB
          FROM games g
          JOIN weeks w ON w.id = g.week_id
          WHERE w.season_year=:y AND w.week_number=:w AND g.status='final'
        ),
        per_participant AS (
          SELECT p.id AS participant_id,
                 COALESCE(p.display_name, p.name, CONCAT('P', p.id::text)) AS name
          FROM participants p
        ),
        scores AS (
          SELECT pp.participant_id,
                 pp.name,
                 COUNT(*) FILTER (
                   WHERE pk.selected_team IS NOT NULL
                     AND wg.winner IS NOT NULL
                     AND lower(pk.selected_team::text) = lower(wg.winner::text)
                 ) AS wins
          FROM per_participant pp
          LEFT JOIN picks pk ON pk.participant_id = pp.participant_id
          LEFT JOIN week_games wg ON wg.game_id = pk.game_id
          GROUP BY pp.participant_id, pp.name
        )
        SELECT * FROM scores ORDER BY wins DESC, name ASC
    """
            ),
            {"y": season_year, "w": week},
        )
        .mappings()
        .all()
    )
    return [
        {
            "participant_id": r["participant_id"],
            "name": r["name"],
            "wins": int(r["wins"] or 0),
        }
        for r in rows
    ]


def _compute_season_totals(season_year: int, up_to_week_inclusive: int):
    """
    Season totals across every completed week.
    Returns [{'participant_id', 'name', 'wins'}, ...] ordered by wins desc.
    Uses ATS winner from DB winner column.

    This counted from Week 2 because the 2025 pool did not start until later
    in the season. In 2026 the pool starts at Week 1, so that floor reported
    every participant at zero until Week 2 finished.
    """
    from sqlalchemy import text as _text

    rows = (
        db.session.execute(
            _text(
                """
        WITH season_games AS (
          SELECT g.id AS game_id,
                 g.winner AS winner  -- Use ATS winner stored in DB
          FROM games g
          JOIN weeks w ON w.id = g.week_id
          WHERE w.season_year=:y AND w.week_number >= 1 AND w.week_number <= :wk AND g.status='final'
        ),
        per_participant AS (
          SELECT p.id AS participant_id,
                 COALESCE(p.display_name, p.name, CONCAT('P', p.id::text)) AS name
          FROM participants p
        ),
        scores AS (
          SELECT pp.participant_id,
                 pp.name,
                 COUNT(*) FILTER (
                   WHERE pk.selected_team IS NOT NULL
                     AND sg.winner IS  NOT NULL
                     AND lower(pk.selected_team::text) = lower(sg.winner::text)
                 ) AS wins
          FROM per_participant pp
          LEFT JOIN picks pk ON pk.participant_id = pp.participant_id
          LEFT JOIN season_games sg ON sg.game_id = pk.game_id
          GROUP BY pp.participant_id, pp.name
        )
        SELECT * FROM scores ORDER BY wins DESC, name ASC
    """
            ),
            {"y": season_year, "wk": up_to_week_inclusive},
        )
        .mappings()
        .all()
    )
    return [
        {
            "participant_id": r["participant_id"],
            "name": r["name"],
            "wins": int(r["wins"] or 0),
        }
        for r in rows
    ]


BUY_IN_CENTS = 2000  # $20 per player per week


def _money(cents: int) -> str:
    sign = "+" if cents > 0 else ("-" if cents < 0 else "")
    a = abs(cents)
    whole, rem = divmod(a, 100)
    return f"{sign}${whole}" if rem == 0 else f"{sign}${whole}.{rem:02d}"


def _format_winners_and_totals(week: int, weekly_rows, season_rows, players_in_pot=None):
    """players_in_pot: how many people paid into this week's pot.

    Defaults to the number of rows in season_rows, which is the whole pool.
    """
    # Weekly winners (could be tie)
    if not weekly_rows:
        weekly_line = f"Week {week} Winner: (no final games / no picks)"
    else:
        top = weekly_rows[0]["wins"]
        winners = [r for r in weekly_rows if r["wins"] == top]
        names = ", ".join(f"{w['name']} ({w['wins']})" for w in winners)
        weekly_line = f"🏆 Week {week} Winner(s): {names}"

        # Payout: everyone pays the buy-in, winners split the pot.
        n_players = players_in_pot or len(season_rows) or len(winners)
        if n_players:
            pot = BUY_IN_CENTS * n_players
            share, remainder = divmod(pot, len(winners))
            if len(winners) == 1:
                net = share - BUY_IN_CENTS
                weekly_line += f"\n💰 {winners[0]['name']} wins {_money(net)}"
            else:
                parts = []
                for i, w in enumerate(sorted(winners, key=lambda r: r["name"])):
                    net = share + (1 if i < remainder else 0) - BUY_IN_CENTS
                    parts.append(f"{w['name']} {_money(net)}")
                weekly_line += "\n💰 Pot split: " + ", ".join(parts)

    # Season table (compact)
    lines = ["\n📊 Season Standings (through Week " + str(week) + "):"]
    rank = 1
    for r in season_rows:
        lines.append(f"{rank}. {r['name']} — {r['wins']}")
        rank += 1
    return weekly_line + "\n" + "\n".join(lines)

def cron_send_upcoming_week() -> dict:
    # --- Tuesday guard (PT) with ALLOW_ANYDAY override; minimal inline version ---
    import os
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    from sqlalchemy import text as T
    from models import db
    from flask_app import create_app

    allow_anyday = os.getenv("ALLOW_ANYDAY", "").strip().lower() in {"1", "true", "yes", "on"}
    now_pt = datetime.now(timezone.utc).astimezone(ZoneInfo("America/Los_Angeles"))
    if not allow_anyday and now_pt.weekday() != 1:  # Monday=0, Tuesday=1
        try:
            logger.info("sendweek_upcoming: skip (not Tuesday PT). now_pt=%s", now_pt.isoformat())
        except NameError:
            pass
        return {"ok": False, "reason": "skipped_non_tuesday", "now_pt": now_pt.isoformat()}

    app = create_app()
    with app.app_context():
        now_utc_naive = datetime.utcnow()

        row = (
            db.session.execute(
                T("""
                  SELECT w.season_year, w.week_number, MIN(g.game_time) AS first_kick
                    FROM weeks w
                    JOIN games g ON g.week_id = w.id
                   WHERE g.game_time > :now
                GROUP BY w.season_year, w.week_number
                ORDER BY first_kick
                   LIMIT 1
                """),
                {"now": now_utc_naive},
            ).mappings().first()
        )
        if not row:
            return {"status": "no_upcoming"}

        season_year = int(row["season_year"])
        week_number = int(row["week_number"])

    # call outside the inner context or inside—either is fine; function opens its own context
    messages = send_week_games(week_number=week_number, season_year=season_year)
    return {"status": "sent", "season_year": season_year, "week": week_number, "messages": messages}


def cron_announce_weekly_winners() -> dict:
    """
    Tuesday (America/Los_Angeles) 08:55 PT: announce last week's winners + season totals,
    broadcasted to all participants with telegram_chat_id. De-duped per season/week.
    """
    import os
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    import httpx
    from sqlalchemy import text as _text

    app = create_app()
    with app.app_context():
        # Tuesday guard (PT)
        now_pt = datetime.now(ZoneInfo("America/Los_Angeles"))
        if now_pt.weekday() != 1:  # Monday=0, Tuesday=1
            logger.info("cron_announce_weekly_winners: skip (not Tuesday PT) now_pt=%s", now_pt)
            return {"status": "skipped_non_tuesday", "now_pt": now_pt.isoformat()}

        # Determine "last completed" week as (upcoming_week - 1)
        now_utc_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        season = _get_latest_season_year()
        if not season:
            return {"error": "no season_year in weeks"}

        upcoming = _find_upcoming_week_row(season, now_utc_naive)
        if not upcoming:
            # If no upcoming, assume max existing week and announce that-1
            last_completed = _find_last_completed_week_number(season)
            if not last_completed:
                logger.info("cron_announce_weekly_winners: no completed week yet")
                return {"status": "noop", "reason": "no completed week"}
            week_to_announce = last_completed
        else:
            week_to_announce = int(upcoming["week_number"]) - 1

        # The old max(2, ...) floor dated from 2025, when the pool started at
        # Week 2. It made Week 1 impossible to announce and, worse, turned the
        # Tuesday before Week 1 (upcoming=1 -> 1-1=0 -> floored to 2) into a
        # broadcast of an all-zero "Week 2" that also claimed the dedupe slot
        # for the real Week 2.
        if week_to_announce < 1:
            logger.info("cron_announce_weekly_winners: nothing played yet")
            return {"status": "noop", "reason": "no prior week"}

        # Never announce a week that has not actually been played.
        final_games = db.session.execute(
            _text("""
                SELECT COUNT(*)
                FROM games g
                JOIN weeks w ON w.id = g.week_id
                WHERE w.season_year = :y
                  AND w.week_number = :w
                  AND lower(COALESCE(g.status, '')) = 'final'
            """),
            {"y": season, "w": week_to_announce},
        ).scalar() or 0
        if final_games == 0:
            logger.info(
                "cron_announce_weekly_winners: W%s has no final games; skipping",
                week_to_announce,
            )
            return {
                "status": "noop",
                "reason": "no final games",
                "season_year": season,
                "week": week_to_announce,
            }

        # Dedupe table (separate from sendweek)
        db.session.execute(
            _text(
                """
            CREATE TABLE IF NOT EXISTS week_announcements (
                season_year INTEGER NOT NULL,
                week_number INTEGER NOT NULL,
                sent_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (season_year, week_number)
            )
        """
            )
        )
        db.session.commit()

        # Try to claim this announcement first (prevents double sends)
        claimed = db.session.execute(
            _text(
                """
            INSERT INTO week_announcements (season_year, week_number)
            VALUES (:y, :w)
            ON CONFLICT (season_year, week_number) DO NOTHING
            RETURNING 1
        """
            ),
            {"y": season, "w": week_to_announce},
        ).first()
        if not claimed:
            db.session.commit()
            logger.info(
                "cron_announce_weekly_winners: already sent for %s W%s; skipping",
                season,
                week_to_announce,
            )
            return {
                "status": "skipped_duplicate",
                "season_year": season,
                "week": week_to_announce,
            }

        # Compute results
        weekly = _compute_week_results(season, week_to_announce)
        season_totals = _compute_season_totals(season, week_to_announce)
        text_msg = _format_winners_and_totals(week_to_announce, weekly, season_totals)

        # Broadcast
        participants = (
            db.session.execute(
                _text(
                    """
            SELECT id, COALESCE(display_name, name, CONCAT('P', id::text)) AS name, telegram_chat_id
            FROM participants
            WHERE telegram_chat_id IS NOT NULL
        """
                )
            )
            .mappings()
            .all()
        )

        token = os.getenv("TELEGRAM_BOT_TOKEN")
        if not token:
            logger.warning("cron_announce_weekly_winners: TELEGRAM_BOT_TOKEN not set")
            return {"error": "TELEGRAM_BOT_TOKEN not set"}

        url = f"https://api.telegram.org/bot{token}/sendMessage"
        sent = 0
        with httpx.Client(timeout=20) as client:
            for p in participants:
                try:
                    r = client.post(url, json={"chat_id": p["telegram_chat_id"], "text": text_msg})
                    r.raise_for_status()
                    sent += 1
                    logger.info("📣 Announced to %s", p["name"])
                except Exception:
                    logger.exception("Failed announcing to participant_id=%s", p["id"])

        db.session.commit()
        return {
            "status": "sent",
            "season_year": season,
            "week": week_to_announce,
            "recipients": sent,
            "weekly_top": weekly[0]["wins"] if weekly else 0,
            "participants_ranked": len(season_totals),
        }


def _resolve_import_target() -> tuple | None:
    """
    Decide which (season_year, internal_week) the upcoming-week import should target.

    ESPN's live scoreboard is the source of truth so the season rolls over on its
    own each September. This used to be pinned to MAX(season_year) in `weeks`,
    which meant a finished season never advanced: once the Super Bowl (week 23)
    went final, the import walked to week 24, asked ESPN for a postseason week
    that does not exist, got zero events, and silently did nothing forever.

    Returns None only if ESPN is unreachable AND the DB has no seasons at all.
    """
    year = None
    try:
        year, season_type, espn_week = detect_current_context()
    except Exception:
        logger.exception("detect_current_context failed; falling back to DB for season")

    if year is not None:
        if season_type == 1:
            # Preseason: the next thing we actually run a pool for is regular W1.
            return int(year), 1
        if season_type == 3:
            # Postseason maps onto our internal weeks 19..23.
            return int(year), 18 + int(espn_week)
        return int(year), int(espn_week)

    season = db.session.execute(_text("SELECT MAX(season_year) FROM weeks")).scalar()
    if not season:
        return None
    max_week = (
        db.session.execute(
            _text("SELECT COALESCE(MAX(week_number), 0) FROM weeks WHERE season_year=:y"),
            {"y": season},
        ).scalar()
        or 0
    )
    return int(season), min(int(max_week) + 1, 23)


def cron_import_upcoming_week() -> dict:
    """
    On Tuesday (America/Los_Angeles), import the NEXT upcoming week (first_kick > now)
    from ESPN into the DB so the 9am sender has data. Safe to run daily (Tue-guarded).
    Honours ALLOW_ANYDAY to enable mid-week testing.
    """
    import os
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    from sqlalchemy import text as _text

    app = create_app()
    with app.app_context():
        # Tuesday guard (PT) with ALLOW_ANYDAY override (matches sendweek_upcoming behavior)
        now_pt = datetime.now(ZoneInfo("America/Los_Angeles"))
        allow_anyday = os.getenv("ALLOW_ANYDAY", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        if not allow_anyday and now_pt.weekday() != 1:  # Monday=0, Tuesday=1
            logger.info(
                "cron_import_upcoming_week: skipping (not Tuesday PT). now_pt=%s",
                now_pt,
            )
            return {"status": "skipped_non_tuesday", "now_pt": now_pt.isoformat()}

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        target = _resolve_import_target()
        if not target:
            return {"error": "could not resolve season/week"}
        season, espn_week = target

        # Find the next week with kickoff in the future
        rows = (
            db.session.execute(
                _text(
                    """
            SELECT w.week_number, MIN(g.game_time) AS first_kick, COUNT(g.id) AS games
            FROM weeks w
            LEFT JOIN games g ON g.week_id = w.id
            WHERE w.season_year = :y
            GROUP BY w.week_number
            ORDER BY w.week_number
        """
                ),
                {"y": season},
            )
            .mappings()
            .all()
        )

        upcoming = next((r for r in rows if r["first_kick"] and r["first_kick"] > now), None)
        # No week has a future kickoff (or the row exists with 0 games) -> trust
        # ESPN's current context rather than walking max_week + 1 off the end.
        if not upcoming:
            target_week = espn_week
            # ESPN does not roll its scoreboard to the next week until partway
            # through Tuesday. On 2026-09-15 at 08:30 PT it still reported week
            # 1, so this re-imported a week that was already complete and the
            # 09:30 sender found no upcoming games. Never target a week whose
            # games have all gone final.
            last_done = _find_last_completed_week_number(season)
            if last_done is not None and target_week <= last_done:
                target_week = last_done + 1
                logger.info(
                    "cron_import_upcoming_week: ESPN still on W%s but W%s is "
                    "complete; advancing to W%s",
                    espn_week, last_done, target_week,
                )
            if target_week > 23:
                return {"status": "season_complete", "season_year": season}
        else:
            target_week = int(upcoming["week_number"])

        # Import (idempotent)
        result = import_week_from_espn(season, target_week)

        # Recount games for logging
        count_after = db.session.execute(
            _text(
                """
            SELECT COUNT(*) FROM games g
            JOIN weeks w ON w.id = g.week_id
            WHERE w.season_year=:y AND w.week_number=:w
        """
            ),
            {"y": season, "w": target_week},
        ).scalar()

        logger.info(
            "cron_import_upcoming_week: imported Week %s %s, games now=%s",
            target_week,
            season,
            count_after,
        )
        return {
            "status": "imported",
            "season_year": season,
            "week": target_week,
            "games": count_after,
            **result,
        }


def detect_current_context(timeout: float = 15.0):
    """
    Hit ESPN's no-parameter scoreboard and return (year, season_type_int, week_number).
    season_type_int: 1=pre, 2=reg, 3=post
    """
    # No custom User-Agent -- ESPN 403s "nfl-picks-bot/1.0" (see fetch_espn_scoreboard).
    with httpx.Client(timeout=timeout) as client:
        j = client.get(ESPN_SCOREBOARD_URL).json()
    year = int(j["season"]["year"])
    st = j["season"]["type"]
    if isinstance(st, str):
        st = {"pre": 1, "reg": 2, "post": 3}.get(st.lower(), 2)
    week = int(j["week"]["number"])
    return year, int(st), week

# --- ESPN scoreboard: fetch + (optional) spread parsing ----------------------
def _get_espn_seasontype_and_week(week: int) -> tuple:
    """
    Determine ESPN seasontype and week number based on our internal week number.
    - Weeks 1-18: Regular season (seasontype=2)
    - Weeks 19+: Playoffs (seasontype=3), ESPN week = week - 18

    Returns: (seasontype, espn_week)
    """
    if week <= 18:
        return (2, week)  # Regular season
    else:
        return (3, week - 18)  # Playoffs: Wild Card=1, Divisional=2, Conf=3, Pro Bowl=4, Super Bowl=5


def fetch_espn_scoreboard(week: int, season_year: int):
    """
    Returns a list of dicts for the given NFL week from ESPN:
      {
        "home_team": "...",
        "away_team": "...",
        "start_time": "2025-10-19T13:30Z" (ISO if present),
        "state": "pre" | "in" | "post",
        "home_score": 31,
        "away_score": 28,
        "favorite_team": "Jacksonville Jaguars" | None,
        "spread_pts": 3.5 | None,
      }

    Handles both regular season (weeks 1-18) and playoffs (weeks 19+).
    """
    # Determine ESPN seasontype and week from our internal week number
    seasontype, espn_week = _get_espn_seasontype_and_week(week)

    # Send NO custom User-Agent. ESPN's WAF allowlists stock client UAs
    # (Python-urllib/*, python-httpx/*, curl/*) and 403s custom ones -- the old
    # "Mozilla/5.0 (nfl-picks bot)" was being rejected outright, which is what
    # pushed this loop onto the HTML fallback URL below.
    def _get(url: str):
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
        ctype = (r.headers.get("Content-Type") or "").lower()
        if "json" not in ctype:
            raise RuntimeError(
                f"expected JSON, got Content-Type={ctype!r} "
                f"(HTTP {r.status}, {len(raw)} bytes): {raw[:120]!r}"
            )
        return json.loads(raw)

    # Both are JSON endpoints. The old third entry pointed at www.espn.com,
    # an HTML page that could never parse -- it only ever served to overwrite
    # last_err and hide why the real API calls failed.
    urls = [
        f"https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard?seasontype={seasontype}&year={season_year}&week={espn_week}",
        f"https://site.api.espn.com/apis/v2/sports/football/nfl/scoreboard?seasontype={seasontype}&year={season_year}&week={espn_week}",
    ]

    errors = []
    data = None
    for url in urls:
        try:
            data = _get(url)
            break
        except Exception as e:
            body = ""
            if hasattr(e, "read"):
                try:
                    body = f" body={e.read()[:200]!r}"
                except Exception:
                    pass
            errors.append(f"{url} -> {type(e).__name__}: {e}{body}")

    if data is None:
        detail = " | ".join(errors) if errors else "no attempts made"
        raise RuntimeError(f"ESPN fetch failed for week {week} {season_year}: {detail}")

    events = data.get("events", []) or []
    out = []

    for ev in events:
        comp = (ev.get("competitions") or [{}])[0]

        # Teams & names
        cteams = comp.get("competitors") or []
        if len(cteams) != 2:
            continue
        # ESPN flags home/away on competitors
        home_c = next((t for t in cteams if str(t.get("homeAway")) == "home"), cteams[0])
        away_c = next((t for t in cteams if str(t.get("homeAway")) == "away"), cteams[1])

        def _team_fullname(c):
            t = c.get("team") or {}
            # displayName is usually "Jacksonville Jaguars"
            return (t.get("displayName")
                    or t.get("name")
                    or t.get("location") or "").strip()

        home_team = _team_fullname(home_c)
        away_team = _team_fullname(away_c)

        # Scores (if any)
        def _score(c):
            s = c.get("score")
            try:
                return int(s) if s is not None and s != "" else None
            except Exception:
                return None

        home_score = _score(home_c)
        away_score = _score(away_c)

        # Game state
        status = (ev.get("status") or {}).get("type") or {}
        state = (status.get("state") or "").lower()  # 'pre','in','post'

        # Start time
        start_time = None
        if ev.get("date"):
            # already ISO with Z; keep raw string for your importer to parse
            start_time = ev["date"]

        # Odds / spread / favorite
        favorite_team = None
        spread_pts = None
        odds_list = comp.get("odds") or []
        if odds_list:
            o = odds_list[0]  # usually first is current line
            # Some payloads include structured fields:
            fav_name = o.get("favorite")
            spr_val = o.get("spread")
            details = o.get("details")  # e.g., "PIT -5.5"

            if spr_val is not None:
                try:
                    spread_pts = float(spr_val)
                except Exception:
                    spread_pts = None

            # Preferred: ESPN states the favorite outright as a boolean.
            if (o.get("homeTeamOdds") or {}).get("favorite"):
                favorite_team = home_team
            elif (o.get("awayTeamOdds") or {}).get("favorite"):
                favorite_team = away_team

            # Exact abbreviation -> full name map from THIS event's competitors.
            # Substring matching was wrong for any abbreviation that is not a
            # literal substring of the name ("lar" is not in "los angeles rams",
            # likewise LAC/KC/TB/GB/NE/SF/NYG/NYJ/LV/NO), which silently left
            # favorite_team NULL and dropped those games back to straight-up
            # scoring in _ats_winner.
            abbr_map = {}
            for _c in (home_c, away_c):
                _a = ((_c.get("team") or {}).get("abbreviation") or "").strip().lower()
                if _a:
                    abbr_map[_a] = _team_fullname(_c)

            if favorite_team is None and fav_name:
                fav_low = str(fav_name).strip().lower()
                favorite_team = abbr_map.get(fav_low)
                if favorite_team is None:
                    favorite_team = next(
                        (t for t in (home_team, away_team) if fav_low == t.lower()),
                        None,
                    )

            # Fallback: parse details like "PIT -5.5" / "LAR -3.5"
            if (favorite_team is None or spread_pts is None) and details:
                m = re.search(r"([A-Za-z]{2,4})\s*([+-]?\d+(?:\.\d+)?)", details)
                if m:
                    abbr = m.group(1).lower()
                    if spread_pts is None:
                        try:
                            spread_pts = float(m.group(2))
                        except Exception:
                            pass
                    if favorite_team is None:
                        favorite_team = abbr_map.get(abbr)

            # "EVEN"/pick'em lines carry no favorite; leave both NULL so
            # _ats_winner falls back to straight-up rather than inventing a side.
            if favorite_team is None:
                spread_pts = None

        out.append({
            "home_team": home_team,
            "away_team": away_team,
            "home_score": home_score,
            "away_score": away_score,
            "start_time": start_time,
            "state": state,  # 'pre'|'in'|'post'
            "favorite_team": favorite_team,
            "spread_pts": spread_pts,
        })

    return out

def sync_week_scores_from_espn(week: int, season_year: int) -> dict:
    """
    Pull ESPN events for (season_year, week), match to DB games by team names,
    update scores/status (and winner if present), and return a summary.
    Adds `linkable` = # of DB games that had a matching ESPN event.
    Keeps `matched` semantics as "rows changed this run" for backward-compatibility.
    """
    from sqlalchemy import text as _text

    # Fetch ESPN events
    events = fetch_espn_scoreboard(week, season_year)

    # Build a case-insensitive lookup: (away, home) -> event
    es_map = {}
    for e in events:
        a = (e.get("away_team") or "").strip().lower()
        h = (e.get("home_team") or "").strip().lower()
        es_map[(a, h)] = e
    es_keys_remaining = set(es_map.keys())

    # Do we have a 'winner' column? (Postgres information_schema)
    try:
        has_winner_col = (
            db.session.execute(
                _text(
                    """
                SELECT 1
                FROM information_schema.columns
                WHERE table_name = 'games' AND column_name = 'winner'
                LIMIT 1
            """
                )
            ).scalar()
            is not None
        )
    except Exception:
        has_winner_col = False

    # Pull DB games for the target week
    if has_winner_col:
        rows = (
            db.session.execute(
                _text(
                    """
                SELECT g.id, g.away_team, g.home_team,
                       g.status, g.home_score, g.away_score, g.winner,
                       g.favorite_team, g.spread_pts
                FROM games g
                JOIN weeks wk ON wk.id = g.week_id
                WHERE wk.season_year = :y AND wk.week_number = :w
                ORDER BY g.game_time
            """
                ),
                {"y": season_year, "w": week},
            )
            .mappings()
            .all()
        )
    else:
        rows = (
            db.session.execute(
                _text(
                    """
                SELECT g.id, g.away_team, g.home_team,
                       g.status, g.home_score, g.away_score,
                       g.favorite_team, g.spread_pts
                FROM games g
                JOIN weeks wk ON wk.id = g.week_id
                WHERE wk.season_year = :y AND wk.week_number = :w
                ORDER BY g.game_time
            """
                ),
                {"y": season_year, "w": week},
            )
            .mappings()
            .all()
        )

    linkable = 0  # how many DB games had a corresponding ESPN event
    change_lines = []  # one readable line per game actually updated
    changed = 0  # how many DB rows we actually modified this run
    updated_scores = 0
    updated_status = 0
    updated_winner = 0

    missing_in_espn = []  # DB games we couldn't find on ESPN
    matched_keys = set()

    # Map ESPN state -> our DB status
    state_to_status = {"pre": "scheduled", "in": "in_progress", "post": "final"}

    for r in rows:
        db_id = r["id"]
        db_away = (r["away_team"] or "").strip()
        db_home = (r["home_team"] or "").strip()
        key = (db_away.lower(), db_home.lower())

        ev = es_map.get(key)
        if not ev:
            missing_in_espn.append(f"{db_away} @ {db_home}")
            continue

        # Found a linkable pair
        linkable += 1
        matched_keys.add(key)
        if key in es_keys_remaining:
            es_keys_remaining.remove(key)

        # ESPN values
        es_state = (ev.get("state") or "").lower()
        es_status = state_to_status.get(es_state)  # None if unknown
        es_home_score = ev.get("home_score")
        es_away_score = ev.get("away_score")

        # Current DB values
        cur_status = r["status"]
        cur_home_score = r["home_score"]
        cur_away_score = r["away_score"]
        cur_winner = r.get("winner") if has_winner_col else None

        # Determine winner using hybrid logic (2025 W2-W6 straight-up, otherwise ATS)
        new_winner = None
        if isinstance(es_home_score, int) and isinstance(es_away_score, int):
            # Use hybrid logic - get favorite/spread from DB row
            db_favorite = r.get("favorite_team")
            db_spread = r.get("spread_pts")
            new_winner = _ats_winner(
                db_home, db_away,
                es_home_score, es_away_score,
                db_favorite, db_spread,
                week_number=week,
                season_year=season_year,  # Pass both for hybrid logic
            )

        # Build updates
        sets = []
        params = {"id": db_id}

        # Status
        if es_status and es_status != cur_status:
            sets.append("status = :status")
            params["status"] = es_status
            updated_status += 1

        # Scores
        if es_home_score is not None and es_home_score != cur_home_score:
            sets.append("home_score = :home_score")
            params["home_score"] = es_home_score
        if es_away_score is not None and es_away_score != cur_away_score:
            sets.append("away_score = :away_score")
            params["away_score"] = es_away_score
        if ("home_score" in params) or ("away_score" in params):
            updated_scores += 1

        # Winner (ATS) - only once the game is final. Computing it from a live
        # score stored a provisional result that could still flip, and it
        # surfaced in the sync reply as "in progress, ATS <team>".
        eff_status = es_status or cur_status
        if has_winner_col and eff_status == "final" and cur_winner != new_winner:
            sets.append("winner = :winner")
            params["winner"] = new_winner  # None means push
            updated_winner += 1

        if sets:
            sql = f"UPDATE games SET {', '.join(sets)} WHERE id = :id"
            db.session.execute(_text(sql), params)
            changed += 1

            STATUS_LABEL = {
                "final": "final",
                "in_progress": "in progress",
                "scheduled": "scheduled",
            }
            a_txt = es_away_score if es_away_score is not None else "-"
            h_txt = es_home_score if es_home_score is not None else "-"
            note = []
            if "status" in params:
                note.append(STATUS_LABEL.get(es_status, str(es_status)))
            # Report the result on every final game, not only when the winner
            # column happened to change on this run.
            if eff_status == "final":
                db_favorite = r.get("favorite_team")
                db_spread = r.get("spread_pts")
                if db_favorite and db_spread is not None:
                    note.append(f"ATS: {new_winner}" if new_winner else "ATS: push")
                else:
                    # No line stored, so _ats_winner fell back to straight-up.
                    # Say so rather than labelling it ATS.
                    note.append(
                        f"NO SPREAD, straight-up: {new_winner}"
                        if new_winner
                        else "NO SPREAD, tie"
                    )
            line = f"{db_away} {a_txt} @ {db_home} {h_txt}"
            if note:
                line += " - " + ", ".join(note)
            change_lines.append(line)

    # Commit once at the end for performance
    if changed:
        db.session.commit()

    # ESPN events that didn't find a DB counterpart
    unmatched_espn = []
    for a, h in es_keys_remaining:
        # Pretty format using original-cased names if available
        e = es_map[(a, h)]
        unmatched_espn.append(f"{e.get('away_team','?')} @ {e.get('home_team','?')}")

    # How the week stands after syncing, for a plain-language reply.
    status_counts = {"final": 0, "in_progress": 0, "scheduled": 0}
    for st, cnt in db.session.execute(
        _text(
            """
            SELECT COALESCE(g.status, 'scheduled') AS st, COUNT(*)
            FROM games g
            JOIN weeks w ON w.id = g.week_id
            WHERE w.season_year = :y AND w.week_number = :w
            GROUP BY 1
            """
        ),
        {"y": season_year, "w": week},
    ).all():
        status_counts[st] = status_counts.get(st, 0) + int(cnt)

    return {
        "season_year": season_year,
        "week": week,
        "total_games": len(rows),
        "linkable": linkable,  # how many DB games were matchable by names
        "changed": changed,  # rows actually changed this run
        "matched": changed,  # deprecated alias; "matched" reads as the opposite
        "change_lines": change_lines,
        "status_counts": status_counts,
        "updated_scores": updated_scores,
        "updated_winner": updated_winner if has_winner_col else 0,
        "updated_status": updated_status,
        "missing_in_espn": missing_in_espn,
        "unmatched_espn": unmatched_espn,
    }


def cron_syncscores() -> dict:
    """
    Pick the latest week that is actually active (in-progress or completed)
    using BOTH DB signals and ESPN state, then sync from ESPN.
    """
    from sqlalchemy import text as _text

    app = create_app()
    with app.app_context():
        # 1) ESPN current context
        espn_year = espn_type = espn_week = None
        try:
            espn_year, espn_type, espn_week = detect_current_context()
            logger.info(f"ESPN context -> year={espn_year} type={espn_type} week={espn_week}")
        except Exception:
            logger.exception("detect_current_context failed")

        # 2) Season selection (prefer ESPN's if present in DB)
        season = None
        if espn_year is not None:
            has_espn_season = db.session.execute(
                _text("SELECT 1 FROM weeks WHERE season_year=:y LIMIT 1"),
                {"y": espn_year},
            ).scalar()
            if has_espn_season is not None:
                season = espn_year
        if season is None:
            season = db.session.execute(_text("SELECT MAX(season_year) FROM weeks")).scalar()
        if not season:
            logger.warning("cron_syncscores: no season_year in weeks")
            return {"error": "no season_year in weeks"}

        # 3) Weeks list (DESC)
        weeks_rows = db.session.execute(
            _text("SELECT week_number FROM weeks WHERE season_year=:y ORDER BY week_number DESC"),
            {"y": season},
        ).all()
        weeks = [r[0] for r in weeks_rows]
        if not weeks:
            logger.warning("cron_syncscores: no weeks found for season %s", season)
            return {"error": f"no weeks found for season {season}"}

        now = datetime.now(timezone.utc).replace(tzinfo=None)

        # Prefer ESPN's week if present in DB
        chosen = espn_week if (espn_week is not None and espn_week in weeks) else None

        # 4) Only scan if we don't already have ESPN's week;
        #    and never allow a FUTURE week (> espn_week) to override
        if chosen is None:
            scan_weeks = weeks
            if espn_week is not None:
                scan_weeks = [w for w in weeks if w <= espn_week]
        else:
            scan_weeks = []

        for w in scan_weeks:
            # DB signals
            stats = (
                db.session.execute(
                    _text(
                        """
                    SELECT
                      SUM(
                        CASE
                          WHEN g.status IN ('final','in_progress')
                               OR (g.home_score IS NOT NULL AND g.away_score IS NOT NULL)
                          THEN 1 ELSE 0
                        END
                      ) AS progressed,
                      MIN(g.game_time) AS first_kick
                    FROM games g
                    JOIN weeks wk ON wk.id = g.week_id
                    WHERE wk.season_year=:y AND wk.week_number=:w
                    """
                    ),
                    {"y": season, "w": w},
                )
                .mappings()
                .first()
            )

            db_active = False
            if stats:
                progressed = int(stats["progressed"] or 0)
                first_kick = stats["first_kick"]
                db_active = (progressed > 0) or (first_kick is not None and first_kick <= now)

            # ESPN signals
            espn_active = False
            try:
                evs = fetch_espn_scoreboard(w, season)
                espn_active = any(
                    (e.get("state") in ("in", "post"))
                    or (e.get("home_score") is not None and e.get("away_score") is not None)
                    for e in evs
                )
            except Exception:
                logger.exception("cron_syncscores: ESPN probe failed for week %s", w)

            if db_active or espn_active:
                chosen = w
                break

        # Fallback
        if chosen is None:
            chosen = weeks[0]

        # 5) IMPORTANT: run sync **inside** app context
        summary = sync_week_scores_from_espn(chosen, season)
        logger.info("cron_syncscores summary: %s", summary)
        return summary


def _now_utc_naive():
    """UTC 'now' as naive datetime to match 'timestamp without time zone' columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _pt(dt_utc):
    """Format a UTC datetime in a friendly way (US/Eastern as example)."""
    if not dt_utc:
        return ""
    try:
        eastern = dt_utc.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("US/Eastern"))
        return eastern.strftime("%a %b %-d @ %-I:%M %p ET")
    except Exception:
        return str(dt_utc)


async def start(update: "Update", context: "ContextTypes.DEFAULT_TYPE"):
    user = update.effective_user
    chat_id = str(update.effective_chat.id)
    username = (user.username or "").strip()
    full_name = (getattr(user, "full_name", None) or "").strip()
    first_name = (user.first_name or "").strip()
    logger.info(
        f"📩 /start from {username or full_name or first_name or 'unknown'} (chat_id={chat_id})"
    )

    app = create_app()
    with app.app_context():
        # Already linked?
        existing = Participant.query.filter_by(telegram_chat_id=chat_id).first()
        if existing:
            msg = f"👋 You're already registered as {existing.name}."
            await update.message.reply_text(msg)
            return

        # Try to link to existing participant by name candidates
        linked = None
        candidates = [n for n in {username, full_name, first_name} if n]
        for c in candidates:
            p = Participant.query.filter_by(name=c).first()
            if p:
                p.telegram_chat_id = chat_id
                db.session.commit()
                linked = p
                logger.info(f"🔗 Linked participant '{p.name}' to chat_id {chat_id}")
                break

        if not linked:
            # Create new participant record with a unique name based on Telegram profile
            base = full_name or username or first_name or f"user_{chat_id}"
            name = base
            suffix = 1
            while Participant.query.filter_by(name=name).first():
                suffix += 1
                name = f"{base} ({suffix})"
            p = Participant(name=name, telegram_chat_id=chat_id)
            db.session.add(p)
            db.session.commit()
            linked = p
            logger.info(f"🆕 Created participant '{name}' for chat_id {chat_id}")

    await update.message.reply_text(f"✅ Registered as {linked.name}. You're ready to make picks!")


async def handle_pick(update: "Update", context: "ContextTypes.DEFAULT_TYPE"):
    query = update.callback_query
    if not query:
        return
    await query.answer()

    try:
        _, game_id_str, team = query.data.split(":", 2)
        game_id = int(game_id_str)
    except Exception:
        await query.edit_message_text("⚠️ Invalid selection payload.")
        return

    chat_id = str(update.effective_chat.id)

    app = create_app()
    with app.app_context():
        participant = Participant.query.filter_by(telegram_chat_id=chat_id).first()
        if not participant:
            await query.edit_message_text("⚠️ Not linked yet. Send /start first.")
            return

        game = Game.query.get(game_id)
        if game is None:
            await query.edit_message_text("⚠️ That game no longer exists.")
            return

        pick = Pick.query.filter_by(participant_id=participant.id, game_id=game_id).first()

        # Lock at kickoff. Inline keyboards stay live in the chat forever, so
        # without this anyone could scroll back and tap a different team during
        # a game, or after it finished knowing the result.
        now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        if (
            game.game_time is not None
            and game.game_time <= now_naive
            and (participant.id, game_id) not in _pick_lock_exemptions()
        ):
            held = pick.selected_team if pick else None
            standing = f"Your pick stays: {held}" if held else "You had no pick for this game."
            await query.edit_message_text(
                f"⏰ Too late — {game.away_team} @ {game.home_team} has already started.\n"
                f"{standing}"
            )
            return

        if not pick:
            pick = Pick(participant_id=participant.id, game_id=game_id, selected_team=team)
            db.session.add(pick)
        else:
            pick.selected_team = team
        db.session.commit()

        from sqlalchemy import text as _text

        line = db.session.execute(
            _text("SELECT favorite_team, spread_pts FROM games WHERE id = :id"),
            {"id": game_id},
        ).mappings().first()
        spread = _picked_spread_label(team, line["favorite_team"], line["spread_pts"])

    # Telegram shows an edited message with the time it was first sent, which
    # is when the game card went out, not when the pick was made.
    picked = f"{team} {spread}" if spread else team
    await query.edit_message_text(f"✅ You picked {picked}\n🕒 {_pt(now_naive)}")


def _pick_lock_exemptions() -> set[tuple[int, int]]:
    """Admin override for the kickoff lock, from PICK_LOCK_EXEMPT.

    Format: comma-separated participant_id:game_id pairs, e.g. "2:1328,2:1329".
    Use it when a player never received a game card. Remove the config var to
    restore the lock.
    """
    pairs = set()
    for item in os.getenv("PICK_LOCK_EXEMPT", "").split(","):
        pid, sep, gid = item.strip().partition(":")
        if sep and pid.isdigit() and gid.isdigit():
            pairs.add((int(pid), int(gid)))
    return pairs


def _picked_spread_label(team: str, favorite_team: str | None, spread_pts) -> str:
    """The line from the picked team's side, e.g. '-3.5', '+3.5', 'PK'; '' if none."""
    if not favorite_team or spread_pts is None:
        return ""
    s = abs(float(spread_pts))
    if s == 0:
        return "PK"
    is_fav = team.strip().lower() == favorite_team.strip().lower()
    return f"{'-' if is_fav else '+'}{s:g}"


async def deletepicks_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m = update.effective_message
    chat_id = str(update.effective_chat.id)
    args = context.args

    # Usage guard
    if len(args) < 2:
        return await m.reply_text(
            'Usage: /deletepicks "<participant name>" <week_number>\n'
            'Example: /deletepicks "Kevin" 2'
        )

    # Parse: last arg = week, everything before = name (allow spaces/quotes)
    try:
        week = int(args[-1])
    except ValueError:
        return await m.reply_text('Week must be an integer. Example: /deletepicks "Kevin" 2')

    name = " ".join(args[:-1]).strip().strip('"').strip("'")
    if not name:
        return await m.reply_text('Provide a participant name. Example: /deletepicks "Kevin" 2')

    # Work inside app context
    from sqlalchemy import text as _text

    from flask_app import create_app
    from models import db as _db

    app = create_app()
    with app.app_context():
        # Simple admin check: only allow Tony's Telegram to run this
        is_admin = (
            _db.session.execute(
                _text(
                    """
            SELECT 1
            FROM participants
            WHERE lower(name)='tony' AND telegram_chat_id = :c
        """
                ),
                {"c": chat_id},
            ).scalar()
            is not None
        )
        if not is_admin:
            return await m.reply_text("Sorry, this command is restricted.")

        # Find participant by name (case-insensitive)
        pid = _db.session.execute(
            _text("SELECT id FROM participants WHERE lower(name)=lower(:n)"),
            {"n": name},
        ).scalar()
        if not pid:
            return await m.reply_text(f'No participant named "{name}" found.')

        # Resolve season for the requested week (latest season containing that week)
        season = _db.session.execute(
            _text(
                """
            SELECT season_year
            FROM weeks
            WHERE week_number = :w
            ORDER BY season_year DESC
            LIMIT 1
        """
            ),
            {"w": week},
        ).scalar()
        if not season:
            return await m.reply_text(f"Week {week} not found in table weeks.")

        # Count existing picks first (for report)
        existing = _db.session.execute(
            _text(
                """
            SELECT COUNT(*)
            FROM picks p
            JOIN games g ON g.id = p.game_id
            JOIN weeks w ON w.id = g.week_id
            WHERE p.participant_id = :pid
              AND w.week_number   = :w
              AND w.season_year   = :y
        """
            ),
            {"pid": pid, "w": week, "y": season},
        ).scalar()

        # Delete picks and report how many were removed
        res = _db.session.execute(
            _text(
                """
            DELETE FROM picks p
            USING games g, weeks w
            WHERE p.game_id = g.id
              AND g.week_id = w.id
              AND p.participant_id = :pid
              AND w.week_number    = :w
              AND w.season_year    = :y
            RETURNING p.id
        """
            ),
            {"pid": pid, "w": week, "y": season},
        )
        deleted = len(res.fetchall())
        _db.session.commit()

    await m.reply_text(
        f'🧹 Deleted {deleted} pick(s) for "{name}" in Week {week} ({season}). '
        f"Previously existed: {existing}."
    )


async def syncscores_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Usage:
      /syncscores <week_number> [season_year]
    Pull ESPN for that week/season and write scores/status/winner into DB.
    Idempotent; safe to run repeatedly.
    """
    m = update.effective_message
    chat_id = str(update.effective_chat.id)
    args = context.args or []
    if not args:
        return await m.reply_text("Usage: /syncscores <week_number> [season_year]")

    # Parse week
    try:
        week = int(args[0])
    except ValueError:
        return await m.reply_text("Week must be an integer, e.g. /syncscores 2")

    # Optional season
    season_year = None
    if len(args) >= 2:
        try:
            season_year = int(args[1])
        except ValueError:
            return await m.reply_text("Season year must be an integer, e.g. 2025")

    from flask_app import create_app

    app = create_app()
    with app.app_context():
        # Admin guard: only Tony's chat ID can invoke
        is_admin = (
            db.session.execute(
                _text(
                    """
            SELECT 1 FROM participants WHERE lower(name)='tony' AND telegram_chat_id=:c
        """
                ),
                {"c": chat_id},
            ).scalar()
            is not None
        )
        if not is_admin:
            return await m.reply_text("Sorry, this command is restricted.")

        # Resolve season if not passed
        if season_year is None:
            season_year = db.session.execute(
                _text(
                    """
                SELECT season_year FROM weeks
                WHERE week_number=:w
                ORDER BY season_year DESC LIMIT 1
            """
                ),
                {"w": week},
            ).scalar()
            if not season_year:
                return await m.reply_text(f"Week {week} not found in weeks.")

        summary = sync_week_scores_from_espn(week, season_year)

    # Plain-language summary. The old version labelled summary['matched'] as
    # "No change", but that key counts rows that DID change, so it reported the
    # exact opposite of what happened.
    sc = summary.get("status_counts") or {}
    total = summary["total_games"]
    linkable = summary.get("linkable", 0)
    changed = summary.get("changed", summary.get("matched", 0))

    lines = [f"🔄 Week {summary['week']} ({summary['season_year']}) synced from ESPN", ""]

    match_note = (
        f"{total} games, all matched on ESPN"
        if linkable == total
        else f"{total} games, {linkable} matched on ESPN"
    )
    lines.append(match_note)
    lines.append(
        f"Final {sc.get('final', 0)}  |  "
        f"In progress {sc.get('in_progress', 0)}  |  "
        f"Not started {sc.get('scheduled', 0)}"
    )
    lines.append("")

    if changed == 0:
        lines.append("Nothing changed. The database already matched ESPN.")
    else:
        lines.append(f"Updated {changed} game(s):")
        for line in (summary.get("change_lines") or [])[:12]:
            lines.append(f"• {line}")
        extra = len(summary.get("change_lines") or []) - 12
        if extra > 0:
            lines.append(f"• …and {extra} more")
    if summary["missing_in_espn"]:
        samp = ", ".join(summary["missing_in_espn"][:3])
        lines.append(
            f"Missing in ESPN ({len(summary['missing_in_espn'])}): {samp}{' …' if len(summary['missing_in_espn'])>3 else ''}"
        )
    if summary["unmatched_espn"]:
        samp = ", ".join(summary["unmatched_espn"][:3])
        lines.append(
            f"Extra on ESPN ({len(summary['unmatched_espn'])}): {samp}{' …' if len(summary['unmatched_espn'])>3 else ''}"
        )

    await m.reply_text("\n".join(lines))


async def whoisleft_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m = update.effective_message
    chat_id = str(update.effective_chat.id)

    # Parse args
    if not context.args:
        return await m.reply_text("Usage: /whoisleft <week_number>   (e.g., /whoisleft 2)")
    try:
        week = int(context.args[0])
    except ValueError:
        return await m.reply_text("Week must be an integer, e.g. /whoisleft 2")

    # DB work
    from flask_app import create_app
    from models import db as _db

    app = create_app()
    with app.app_context():
        # Admin guard: only Tony’s Telegram
        is_admin = (
            _db.session.execute(
                _text(
                    """
            SELECT 1 FROM participants WHERE lower(name)='tony' AND telegram_chat_id=:c
        """
                ),
                {"c": chat_id},
            ).scalar()
            is not None
        )
        if not is_admin:
            return await m.reply_text("Sorry, this command is restricted.")

        # Resolve season for that week (latest available)
        season = _db.session.execute(
            _text(
                """
            SELECT season_year FROM weeks WHERE week_number=:w ORDER BY season_year DESC LIMIT 1
        """
            ),
            {"w": week},
        ).scalar()
        if not season:
            return await m.reply_text(f"Week {week} not found in table weeks.")

        # Total games in that week
        total_games = _db.session.execute(
            _text(
                """
            SELECT COUNT(*) FROM games g JOIN weeks w ON w.id=g.week_id
            WHERE w.season_year=:y AND w.week_number=:w
        """
            ),
            {"y": season, "w": week},
        ).scalar()

        # Per-user picked count
        rows = (
            _db.session.execute(
                _text(
                    """
            WITH wg AS (
              SELECT g.id
              FROM games g JOIN weeks w ON w.id=g.week_id
              WHERE w.season_year=:y AND w.week_number=:w
            )
            SELECT u.id, u.name, u.telegram_chat_id,
                   COALESCE(COUNT(p.selected_team),0) AS picked
            FROM participants u
            LEFT JOIN picks p
              ON p.participant_id=u.id AND p.game_id IN (SELECT id FROM wg) AND p.selected_team IS NOT NULL
            GROUP BY u.id, u.name, u.telegram_chat_id
            ORDER BY u.id
        """
                ),
                {"y": season, "w": week},
            )
            .mappings()
            .all()
        )

    # Build summary
    lines = [f"Week {week} ({season}) — total games: {total_games}"]
    for r in rows:
        remaining = (total_games or 0) - int(r["picked"] or 0)
        lines.append(
            f"• {r['name']}: picked {int(r['picked'] or 0)}/{total_games} — remaining {remaining}"
        )
    await m.reply_text("\n".join(lines))


# /remindweek <week> [participant name...]
# If no name is supplied, nudges everyone with remaining picks.
# Only sends games with g.game_time > now (future), and where no pick exists.


async def remindweek_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m = update.effective_message
    chat_id = str(update.effective_chat.id)

    if not context.args:
        return await m.reply_text(
            "Usage: /remindweek <week_number> [participant name]\n"
            "Examples:\n"
            "  /remindweek 2\n"
            "  /remindweek 2 Kevin\n"
            '  /remindweek 2 "Wil Eddie Cano"'
        )

    try:
        week = int(context.args[0])
    except ValueError:
        return await m.reply_text("Week must be an integer, e.g. /remindweek 2")

    name = (
        " ".join(context.args[1:]).strip().strip('"').strip("'") if len(context.args) > 1 else None
    )

    from flask_app import create_app
    from models import db as _db

    app = create_app()
    now_cutoff = _now_utc_naive()

    with app.app_context():
        # Admin guard
        is_admin = (
            _db.session.execute(
                _text(
                    """
            SELECT 1 FROM participants WHERE lower(name)='tony' AND telegram_chat_id=:c
        """
                ),
                {"c": chat_id},
            ).scalar()
            is not None
        )
        if not is_admin:
            return await m.reply_text("Sorry, this command is restricted.")

        # Resolve season
        season = _db.session.execute(
            _text(
                """
            SELECT season_year FROM weeks WHERE week_number=:w ORDER BY season_year DESC LIMIT 1
        """
            ),
            {"w": week},
        ).scalar()
        if not season:
            return await m.reply_text(f"Week {week} not found in table weeks.")

        # Decide target participants
        if name:
            targets = (
                _db.session.execute(
                    _text(
                        """
                SELECT id, name, telegram_chat_id
                FROM participants
                WHERE lower(name)=lower(:n)
            """
                    ),
                    {"n": name},
                )
                .mappings()
                .all()
            )
            if not targets:
                return await m.reply_text(f'No participant named "{name}" found.')
        else:
            # Everyone with remaining unpicked games
            targets = (
                _db.session.execute(
                    _text(
                        """
              WITH wg AS (
                SELECT g.id
                FROM games g JOIN weeks w ON w.id=g.week_id
                WHERE w.season_year=:y AND w.week_number=:w
              )
              SELECT u.id, u.name, u.telegram_chat_id,
                     ((SELECT COUNT(*) FROM wg)
                      - COALESCE(COUNT(p.selected_team),0)) AS remaining
              FROM participants u
              LEFT JOIN picks p
                ON p.participant_id=u.id AND p.game_id IN (SELECT id FROM wg) AND p.selected_team IS NOT NULL
              GROUP BY u.id, u.name, u.telegram_chat_id
              HAVING ((SELECT COUNT(*) FROM wg) - COALESCE(COUNT(p.selected_team),0)) > 0
              ORDER BY u.id
            """
                    ),
                    {"y": season, "w": week},
                )
                .mappings()
                .all()
            )

        sent_total = 0
        for u in targets:
            if not u["telegram_chat_id"]:
                continue  # cannot DM

            # Unpicked, future games only
            rows = (
                _db.session.execute(
                    _text(
                        """
                SELECT g.id AS game_id, g.away_team, g.home_team, g.game_time,
                       g.favorite_team AS favorite_team, g.spread_pts AS spread_pts
                FROM games g
                JOIN weeks w ON w.id=g.week_id
                LEFT JOIN picks p ON p.game_id=g.id AND p.participant_id=:pid
                WHERE w.season_year=:y AND w.week_number=:w
                  AND (p.id IS NULL OR p.selected_team IS NULL)
                  AND (g.game_time IS NULL OR g.game_time > :now)  -- future only
                ORDER BY g.game_time NULLS LAST, g.id
            """
                    ),
                    {"pid": u["id"], "y": season, "w": week, "now": now_cutoff},
                )
                .mappings()
                .all()
            )

            if not rows:
                # Optionally let them know they’re all set / or only past games remain
                _send_message(
                    u["telegram_chat_id"],
                    f"✅ {u['name']}: you’re all set for Week {week} ({season}).",
                )
                continue

            # Send one message per game with two buttons
            # Send one message per game with two buttons
            for r in rows:
                kb = {
                    "inline_keyboard": [
                        [
                            {
                                "text": r["away_team"],
                                "callback_data": f"pick:{r['game_id']}:{r['away_team']}",
                            }
                        ],
                        [
                            {
                                "text": r["home_team"],
                                "callback_data": f"pick:{r['game_id']}:{r['home_team']}",
                            }
                        ],
                    ]
                }
                # ✅ FIXED: Include time and spread like sendweek does
                text = (
                    f"{r['away_team']} @ {r['home_team']}\n"
                    f"{_pt(r['game_time'])}\n"
                    f"{_spread_label(r)}"
                )
                _send_message(
                    u["telegram_chat_id"],
                    text,  # <-- Now includes all 3 lines
                    reply_markup=kb,
                )
                sent_total += 1

    await m.reply_text(f"📨 Reminders sent: {sent_total} game messages.")


async def getscores_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Usage:
      /getscores <week_number> [all]

    Shows each participant's wins/losses for the specified week based on
    games that have a recorded winner (i.e., completed so far).
    If 'all' is provided, also DM the same scoreboard to every participant.
    """
    m = update.effective_message
    chat_id = str(update.effective_chat.id)
    args = context.args or []

    if not args:
        return await m.reply_text("Usage: /getscores <week_number> [all]")

    # Parse week
    try:
        week = int(args[0])
    except ValueError:
        return await m.reply_text("Week must be an integer, e.g. /getscores 2")

    broadcast = len(args) > 1 and args[1].lower() == "all"

    from flask_app import create_app
    from models import db as _db

    app = create_app()
    with app.app_context():
        # Admin guard (only Tony's Telegram chat may invoke)
        is_admin = (
            _db.session.execute(
                _text(
                    """
            SELECT 1 FROM participants WHERE lower(name)='tony' AND telegram_chat_id=:c
        """
                ),
                {"c": chat_id},
            ).scalar()
            is not None
        )
        if not is_admin:
            return await m.reply_text("Sorry, this command is restricted.")

        # Resolve season for this week (latest)
        season = _db.session.execute(
            _text(
                """
            SELECT season_year FROM weeks
            WHERE week_number=:w
            ORDER BY season_year DESC
            LIMIT 1
        """
            ),
            {"w": week},
        ).scalar()
        if not season:
            return await m.reply_text(f"Week {week} not found in table weeks.")

            # Completed games in this week (status = final)
        total_completed = (
            _db.session.execute(
                _text(
                    """
            SELECT COUNT(*)
            FROM games g
            JOIN weeks w ON w.id = g.week_id
            WHERE w.season_year=:y
              AND w.week_number=:w
              AND g.status = 'final'
        """
                ),
                {"y": season, "w": week},
            ).scalar()
            or 0
        )

        if total_completed == 0:
            return await m.reply_text(f"No games completed yet for Week {week} ({season}).")

        # Per-participant wins/losses for completed games
        rows = (
            _db.session.execute(
                _text(
                    """
            WITH wg AS (
              SELECT
                g.id,
                g.winner AS winner  -- ATS winner stored in DB (NULL = push)
              FROM games g
              JOIN weeks w ON w.id = g.week_id
              WHERE w.season_year=:y
                AND w.week_number=:w
                AND g.status = 'final'
            )
            SELECT u.id,
                   u.name,
                   u.telegram_chat_id,
                   COALESCE(SUM(CASE WHEN p.selected_team = wg.winner THEN 1 ELSE 0 END), 0) AS wins,
                   COALESCE(SUM(CASE WHEN p.selected_team IS NOT NULL AND p.selected_team <> wg.winner THEN 1 ELSE 0 END), 0) AS losses
            FROM participants u
            LEFT JOIN picks p ON p.participant_id = u.id
            LEFT JOIN wg ON wg.id = p.game_id
            GROUP BY u.id, u.name, u.telegram_chat_id
            ORDER BY wins DESC, u.name
        """
                ),
                {"y": season, "w": week},
            )
            .mappings()
            .all()
        )

        title = f"📈 Scoreboard — Week {week} ({season})  [completed games: {total_completed}]"
        body_lines = [title, ""]
        for r in rows:
            body_lines.append(f"• {r['name']}: {int(r['wins'])}-{int(r['losses'])}")
        body = "\n".join(body_lines)

        # Reply in invoking chat
        await m.reply_text(body)

        # Optional broadcast
        if broadcast:
            sent = 0
            for r in rows:
                if r["telegram_chat_id"]:
                    try:
                        _send_message(r["telegram_chat_id"], body)
                        sent += 1
                    except Exception:
                        logger.exception("Failed sending /getscores to %s", r["name"])
            await m.reply_text(f"✅ Sent scoreboard to {sent} participant(s).")

async def seepicks_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Usage:
      /seepicks <week_number> all [day] [locked] [preview]
      /seepicks <week_number> <participant_name> [day] [locked] [preview]

    - If 'all', compiles a grid of everyone's picks for that week and broadcasts
      the grid to each participant (DM) and replies in the invoking chat.
    - If a participant name is provided, shows only that person's picks for the week
      (replies in chat and DM to that participant if linked).
    - Optional [day]: Filter games by day of week (Monday, Tuesday, Wednesday, Thursday, Friday, Saturday, Sunday)
    - Optional [locked]: Only games whose kickoff has already passed, so sharing
      picks never reveals a game that is still open
    - Optional [preview]: Reply to the caller only; send nothing to participants.
      Modifiers combine in any order, e.g. "all locked preview".
    """
    m = update.effective_message
    chat_id = str(update.effective_chat.id)
    args = context.args or []

    # Validate args
    if len(args) < 2:
        return await m.reply_text(
            "Usage: /seepicks <week_number> <participant|all> [day|locked]\n"
            "Examples:\n"
            "  /seepicks 13 all\n"
            "  /seepicks 13 all locked\n"
            "  /seepicks 13 all locked preview\n"
            "  /seepicks 13 all Thursday\n"
            "  /seepicks 13 Kevin Sunday"
        )

    # Parse week
    try:
        week = int(args[0])
    except ValueError:
        return await m.reply_text("Week must be an integer, e.g. /seepicks 3 all")

    # Parse target (participant name or "all") and optional day filter
    # Day names map
    DAY_MAP = {
        "monday": 0, "mon": 0,
        "tuesday": 1, "tue": 1, "tues": 1,
        "wednesday": 2, "wed": 2,
        "thursday": 3, "thu": 3, "thur": 3, "thurs": 3,
        "friday": 4, "fri": 4,
        "saturday": 5, "sat": 5,
        "sunday": 6, "sun": 6,
    }

    day_filter = None
    target_weekday = None
    locked_only = False
    preview_only = False

    # Consume trailing modifier keywords in any order, leaving at least one
    # token for the target. Recognized: a day name, "locked", "preview".
    #
    #   locked  -> only games whose kickoff has passed. A day filter alone
    #              still exposes later games on the same day: Sunday runs
    #              10:00, 13:25 and 17:20 PT slots, so sharing "Sunday" in
    #              the morning reveals games nobody has played yet.
    #   preview -> reply to the caller only, send nothing to anyone else.
    tokens = list(args[1:])
    while len(tokens) >= 2:
        last = tokens[-1].lower()
        if last in DAY_MAP and day_filter is None:
            day_filter = tokens[-1]  # Keep original case for display
            target_weekday = DAY_MAP[last]
        elif last == "locked" and not locked_only:
            locked_only = True
        elif last == "preview" and not preview_only:
            preview_only = True
        else:
            break
        tokens = tokens[:-1]

    target = " ".join(tokens).strip().strip('"').strip("'")

    is_all = target.lower() == "all"

    from flask_app import create_app
    from models import db as _db

    app = create_app()
    with app.app_context():
        # Admin guard (only Tony's Telegram can run this)
        is_admin = (
            _db.session.execute(
                _text(
                    """
            SELECT 1 FROM participants WHERE lower(name)='tony' AND telegram_chat_id=:c
        """
                ),
                {"c": chat_id},
            ).scalar()
            is not None
        )
        if not is_admin:
            return await m.reply_text("Sorry, this command is restricted.")

        # Latest season that has this week
        season = _db.session.execute(
            _text(
                """
            SELECT season_year FROM weeks WHERE week_number=:w ORDER BY season_year DESC LIMIT 1
        """
            ),
            {"w": week},
        ).scalar()
        if not season:
            return await m.reply_text(f"Week {week} not found in table weeks.")

        # Games in the week
        games = (
            _db.session.execute(
                _text(
                    """
            SELECT g.id, g.away_team, g.home_team,
                   g.favorite_team AS favorite_team,
                   g.spread_pts AS spread_pts,
                   g.game_time
            FROM games g
            JOIN weeks w ON w.id = g.week_id
            WHERE w.season_year=:y AND w.week_number=:w
            ORDER BY g.game_time NULLS LAST, g.id
        """
                ),
                {"y": season, "w": week},
            )
            .mappings()
            .all()
        )
        if not games:
            return await m.reply_text(f"No games found for Week {week} ({season}).")

        # Restrict to games that have already started, if requested
        if locked_only:
            now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
            games = [g for g in games if g["game_time"] and g["game_time"] <= now_naive]
            if not games:
                return await m.reply_text(
                    f"No games have kicked off yet in Week {week} ({season})."
                )

        # Filter games by day of week if day_filter is specified
        if day_filter and target_weekday is not None:
            filtered_games = []
            for g in games:
                if g["game_time"]:
                    # Convert naive UTC to Pacific Time to check weekday
                    game_dt = g["game_time"].replace(tzinfo=timezone.utc).astimezone(PT)
                    if game_dt.weekday() == target_weekday:
                        filtered_games.append(g)
            games = filtered_games

            if not games:
                return await m.reply_text(
                    f"No games found on {day_filter.title()} in Week {week} ({season})."
                )

        # Participants scope
        if is_all:
            participants = (
                _db.session.execute(
                    _text(
                        """
                SELECT id, name, telegram_chat_id
                FROM participants
                ORDER BY name
            """
                    )
                )
                .mappings()
                .all()
            )
        else:
            row = (
                _db.session.execute(
                    _text(
                        """
                SELECT id, name, telegram_chat_id
                FROM participants
                WHERE lower(name)=lower(:name)
                LIMIT 1
            """
                    ),
                    {"name": target},
                )
                .mappings()
                .first()
            )
            if not row:
                return await m.reply_text(f'Participant "{target}" not found.')
            participants = [row]

        if not participants:
            return await m.reply_text("No participants found.")

        # Picks map (participant_id, game_id) -> selected_team
        picks = (
            _db.session.execute(
                _text(
                    """
            SELECT p.participant_id, p.game_id, p.selected_team
            FROM picks p
            WHERE p.game_id IN (
                SELECT g.id
                FROM games g JOIN weeks w ON w.id=g.week_id
                WHERE w.season_year=:y AND w.week_number=:w
            )
        """
                ),
                {"y": season, "w": week},
            )
            .mappings()
            .all()
        )

        pick_map = {}
        for r in picks:
            if r["selected_team"]:
                pick_map[(r["participant_id"], r["game_id"])] = r["selected_team"]

        # Build output (Option A: vertical format with spreads)
        if day_filter and locked_only:
            header = f"📊 Week {week} - {day_filter.title()} Games, Started Only ({season})"
        elif day_filter:
            header = f"📊 Week {week} - {day_filter.title()} Games Only ({season})"
        elif locked_only:
            header = f"📊 Week {week} - Started Games Only ({season})"
        else:
            header = f"📊 Week {week} Picks ({season})"
        lines_out = [header, ""]
        for g in games:
            # Game matchup
            lines_out.append(f"{g['away_team']} @ {g['home_team']}")
            # Spread info
            lines_out.append(_spread_label(g))
            # Each participant's pick on separate line with bullet
            for p in participants:
                team = pick_map.get((p["id"], g["id"]), "—")
                lines_out.append(f"• {p['name']}: {team}")
            # Blank line between games
            lines_out.append("")
        body = "\n".join(lines_out)

        # Preview: show the caller the exact grid without sending it to anyone.
        if preview_only:
            await m.reply_text(f"👁 PREVIEW - not sent to anyone\n\n{body}")
            return

        # Send to DMs only (avoid duplicate messages)
        if is_all:
            sent = 0
            for p in participants:
                if p["telegram_chat_id"]:
                    try:
                        _send_message(p["telegram_chat_id"], body)
                        sent += 1
                    except Exception:
                        logger.exception("Failed sending /seepicks to %s", p["name"])
            await m.reply_text(f"✅ Sent picks to {sent} participant(s) via DM.")
        else:
            # Name mode: DM that person if linked
            p = participants[0]
            if p["telegram_chat_id"]:
                try:
                    _send_message(p["telegram_chat_id"], body)
                    await m.reply_text(f"✅ Sent picks to {p['name']} via DM.")
                except Exception:
                    logger.exception("Failed sending /seepicks to %s", p["name"])
                    await m.reply_text(f"❌ Failed to send to {p['name']}.")
            else:
                await m.reply_text(f"❌ {p['name']} doesn't have Telegram linked.")


def run_telegram_listener():
    """Run polling listener so /start and button taps are processed."""
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN not set")

    from telegram import Update
    from telegram.ext import (  # local import to avoid import-time failures
        Application,
        CallbackQueryHandler,
        CommandHandler,
        ContextTypes,
    )

    application = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CallbackQueryHandler(handle_pick))
    application.add_handler(CommandHandler("sendweek", sendweek_command))
    application.add_handler(CommandHandler("syncscores", syncscores_command))
    application.add_handler(CommandHandler("getscores", getscores_command))
    application.add_handler(CommandHandler("deletepicks", deletepicks_command))
    application.add_handler(CommandHandler("whoisleft", whoisleft_command))
    application.add_handler(CommandHandler("seepicks", seepicks_command))
    application.add_handler(CommandHandler("remindweek", remindweek_command))
    application.run_polling()

def _send_message(
    chat_id: str,
    text: str,
    reply_markup: dict | str | None = None,
    parse_mode: str | None = None,
):
    """
    Low-level helper to send a message via Telegram HTTP API (sync call).
    """
    import json
    import os
    import httpx
    import inspect

    # --- DEBUG: who called and what text is being sent ---
    try:
        fr = inspect.stack()[1]
        print(f"DEBUG_CALLER: {fr.filename}:{fr.lineno}")
        print("DEBUG_SEND:", text.replace("\n", " | "))
    except Exception:
        pass
    # -----------------------------------------------------

    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN not set")

    base_url = globals().get("TELEGRAM_API_URL") or f"https://api.telegram.org/bot{token}"
    url = f"{base_url}/sendMessage"

    data: dict[str, object] = {"chat_id": chat_id, "text": text}
    if parse_mode:
        data["parse_mode"] = parse_mode
        data["disable_web_page_preview"] = True

    if reply_markup is not None:
        data["reply_markup"] = reply_markup if isinstance(reply_markup, str) else json.dumps(reply_markup)

    # Telegram rate-limits bursts (HTTP 429 with retry_after). Without a retry,
    # one rejected card aborted the whole weekly send for everyone after it.
    import time

    last_err = "unknown error"
    for attempt in range(4):
        try:
            with httpx.Client(timeout=20) as client:
                resp = client.post(url, data=data)
        except httpx.TransportError as e:
            last_err = f"{type(e).__name__}: {e}"
            time.sleep(2**attempt)
            continue
        if resp.status_code == 429:
            try:
                wait = int(resp.json().get("parameters", {}).get("retry_after", 1))
            except Exception:
                wait = 1
            last_err = f"429 rate limited (retry_after={wait}s)"
            time.sleep(min(wait, 60) + 0.5)
            continue
        if resp.status_code >= 500:
            last_err = f"HTTP {resp.status_code}"
            time.sleep(2**attempt)
            continue
        if resp.status_code >= 400:
            try:
                desc = resp.json().get("description", "")
            except Exception:
                desc = resp.text[:200]
            raise RuntimeError(f"HTTP {resp.status_code}: {desc}")
        return (resp.json().get("result") or {}).get("message_id")
    raise RuntimeError(f"gave up after 4 attempts: {last_err}")


def _spread_label(game) -> str:
    """
    Pretty label for point spread.
    Accepts ORM object or mapping/dict with keys: favorite_team, spread_pts
    Examples: 'fav: Jaguars -3.5', 'TBD'
    """
    # pull fields from ORM or dict
    if isinstance(game, dict):
        fav = game.get("favorite_team")
        spr = game.get("spread_pts")
    else:
        fav = getattr(game, "favorite_team", None)
        spr = getattr(game, "spread_pts", None)

    if not fav or spr is None:
        return "TBD"

    # coerce to float (Decimal/str safe)
    try:
        s = float(spr)
    except Exception:
        return "TBD"

    # always display as favorite giving points (negative)
    if s == 0:
        shown = "PK"              # or use "±0" if you prefer
    else:
        shown = f"-{abs(s):g}"

    return f"fav: {fav} {shown}"


def _pt(dt_like, tzname: str = "America/Los_Angeles") -> str:
    """
    Pretty-print a kickoff time in Pacific time.
    Accepts a datetime (naive UTC or tz-aware) or an ISO-like string.
    Returns e.g. "Thu 10/16 05:15 PM PT".
    """
    if not dt_like:
        return "TBD"

    # Normalize to datetime
    d = None
    if isinstance(dt_like, str):
        s = dt_like.strip().replace("Z", "+00:00")
        for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                d = _dt.datetime.strptime(s, fmt)
                break
            except Exception:
                continue
        if d is None:
            try:
                d = _dt.datetime.fromisoformat(s)
            except Exception:
                return str(dt_like)
    else:
        d = dt_like

    # Assume DB datetimes are UTC if naive
    if d.tzinfo is None:
        d = d.replace(tzinfo=ZoneInfo("UTC"))

    local = d.astimezone(ZoneInfo(tzname))
    # Use PT as a stable label (DST becomes PDT/PST automatically, label stays PT)
    return local.strftime("%a %m/%d %I:%M %p PT")

def _send_game_cards(
    week_number: int, season_year: int, participant_ids: list[int] | None = None
) -> list[dict]:
    """
    Send each linked participant a card for every game they haven't picked.
    A failed card is recorded and skipped; the rest of the send continues.
    Every card is logged to reminders (kind='game_card') with its status.

    Returns one dict per participant: {name, games, sent, failed: [matchup, ...]}.
    """
    from sqlalchemy import text as T
    from models import db
    from flask_app import create_app

    results: list[dict] = []
    app = create_app()
    with app.app_context():
        week_id = db.session.execute(
            T("SELECT id FROM weeks WHERE season_year = :y AND week_number = :w"),
            {"y": season_year, "w": week_number},
        ).scalar()
        if week_id is None:
            return results

        people = db.session.execute(
            T("""
                SELECT id, name, telegram_chat_id
                  FROM participants
                 WHERE telegram_chat_id IS NOT NULL
                   AND (CAST(:ids AS integer[]) IS NULL OR id = ANY(CAST(:ids AS integer[])))
              ORDER BY id
            """),
            {"ids": participant_ids},
        ).mappings().all()

        for u in people:
            games = db.session.execute(
                T("""
                    SELECT g.id, g.away_team, g.home_team, g.game_time,
                           g.favorite_team AS favorite_team,
                           g.spread_pts    AS spread_pts
                      FROM games g
                 LEFT JOIN picks p
                        ON p.game_id = g.id
                       AND p.participant_id = :pid
                     WHERE g.week_id = :wid
                       AND (p.id IS NULL OR p.selected_team IS NULL)
                  ORDER BY g.game_time NULLS LAST, g.id
                """),
                {"pid": u["id"], "wid": week_id},
            ).mappings().all()

            res = {"name": u["name"], "games": len(games), "sent": 0, "failed": []}
            for g in games:
                matchup = f"{g['away_team']} @ {g['home_team']}"
                text = f"{matchup}\n{_pt(g['game_time'])}\n{_spread_label(g)}"
                kb = {
                    "inline_keyboard": [
                        [{"text": g["away_team"], "callback_data": f"pick:{g['id']}:{g['away_team']}"}],
                        [{"text": g["home_team"], "callback_data": f"pick:{g['id']}:{g['home_team']}"}],
                    ]
                }
                status, message_id, details = "sent", None, f"game_id={g['id']}"
                try:
                    message_id = _send_message(str(u["telegram_chat_id"]), text, reply_markup=kb)
                    res["sent"] += 1
                except Exception as e:
                    status = "failed"
                    details += f" error={e}"[:500]
                    res["failed"].append(matchup)
                    logger.warning("game card failed: %s game %s: %s", u["name"], g["id"], e)

                db.session.execute(
                    T("""
                        INSERT INTO reminders
                            (week_id, participant_id, kind, channel, message_sid, status, details, sent_at)
                        VALUES
                            (:wid, :pid, 'game_card', 'telegram', :sid, :status, :details, :at)
                    """),
                    {
                        "wid": week_id,
                        "pid": u["id"],
                        "sid": str(message_id) if message_id else None,
                        "status": status,
                        "details": details,
                        "at": datetime.now(timezone.utc).replace(tzinfo=None),
                    },
                )
                db.session.commit()
            results.append(res)
    return results


def _format_card_report(week_number: int, season_year: int, results: list[dict]) -> str:
    sent = sum(r["sent"] for r in results)
    failed = sum(len(r["failed"]) for r in results)
    lines = [f"📬 Week {week_number} ({season_year}) cards: {sent} sent, {failed} failed"]
    for r in results:
        icon = "⚠️" if r["failed"] else "✅"
        lines.append(f"{icon} {r['name']}: {r['sent']}/{r['games']}")
        lines.extend(f"    ✗ {m}" for m in r["failed"])
    if not results:
        lines.append("No linked participants, or the week doesn't exist.")
    if failed:
        lines.append(f"Resend with /sendweek {week_number} <name>.")
    return "\n".join(lines)


def _notify_admins_sync(text: str) -> None:
    for admin_id in ADMIN_IDS:
        try:
            _send_message(str(admin_id), text)
        except Exception as e:
            logger.warning("could not send report to admin %s: %s", admin_id, e)


def send_week_games(week_number: int, season_year: int, notify_admins: bool = True) -> int:
    """
    Broadcast UNPICKED games for a week to all participants with telegram_chat_id,
    then send the admins a per-participant delivery report.
    Returns number of cards delivered.
    """
    results = _send_game_cards(week_number, season_year)
    if notify_admins:
        _notify_admins_sync(_format_card_report(week_number, season_year, results))
    return sum(r["sent"] for r in results)


async def sendweek_command(update, context):
    """
    Usage:
      /sendweek <week>            -> send to ALL (broadcast)
      /sendweek <week> dry        -> DRY-RUN (counts only)
      /sendweek <week> me         -> send ONLY to the caller (admin)
      /sendweek <week> <name...>  -> send ONLY to that participant by name
    """
    import asyncio
    user = update.effective_user
    if ADMIN_IDS and (not user or user.id not in ADMIN_IDS):
        if update.message:
            await update.message.reply_text("Sorry, admin only.")
        return

    args = context.args or []
    if not args or not args[0].isdigit():
        if update.message:
            await update.message.reply_text(
                "Usage: /sendweek <week_number> [dry|me|<participant name>]"
            )
        return

    week_number = int(args[0])
    target = "all" if len(args) == 1 else " ".join(args[1:]).strip()

    def _find_existing_week_info():
        row = (
            db.session.execute(
                T("""
                   SELECT w.id AS week_id, w.season_year
                     FROM weeks w
                    WHERE w.week_number = :w
                 ORDER BY w.season_year DESC
                    LIMIT 1
                """),
                {"w": week_number},
            ).mappings().first()
        )
        return dict(row) if row else None

    # targeted (dry/me/name)
    if target.lower() in ("dry", "me") or target.lower() not in ("all",):
        app = create_app()
        with app.app_context():
            wkinfo = _find_existing_week_info()
            if not wkinfo:
                if update.message:
                    await update.message.reply_text(
                        f"Week {week_number} not found yet. (Dry/me/name modes do not auto-create.)"
                    )
                return
            season_year = int(wkinfo["season_year"])

            if target.lower() == "dry":
                people = (
                    db.session.execute(
                        T("SELECT id, name, telegram_chat_id FROM participants WHERE telegram_chat_id IS NOT NULL")
                    ).mappings().all()
                )
                total_msgs = 0
                for u in people:
                    cnt = db.session.execute(
                        T("""
                           SELECT COUNT(*)
                             FROM games g
                             JOIN weeks w ON w.id = g.week_id
                        LEFT JOIN picks p
                               ON p.game_id = g.id
                              AND p.participant_id = :pid
                            WHERE w.season_year = :y
                              AND w.week_number = :w
                              AND (p.id IS NULL OR p.selected_team IS NULL)
                        """),
                        {"pid": u["id"], "y": season_year, "w": week_number},
                    ).scalar()
                    total_msgs += int(cnt or 0)
                await update.message.reply_text(
                    f"DRY RUN: would send {total_msgs} button message(s) to {len(people)} participant(s) "
                    f"for Week {week_number} ({season_year})."
                )
                return

            if target.lower() == "me":
                me_chat = str(update.effective_chat.id)
                person = (
                    db.session.execute(
                        T("SELECT id, telegram_chat_id FROM participants WHERE telegram_chat_id = :c"),
                        {"c": me_chat},
                    ).mappings().first()
                )
                if not person:
                    await update.message.reply_text("You're not linked yet. Send /start first.")
                    return
                results = await asyncio.to_thread(
                    _send_game_cards, week_number, season_year, [person["id"]]
                )
                await update.message.reply_text(
                    _format_card_report(week_number, season_year, results)
                )
                return

            # by name
            name = target
            person = (
                db.session.execute(
                    T("SELECT id, name, telegram_chat_id FROM participants WHERE LOWER(name)=LOWER(:n)"),
                    {"n": name},
                ).mappings().first()
            )
            if not person:
                await update.message.reply_text(f"Participant '{name}' not found.")
                return
            if not person["telegram_chat_id"]:
                await update.message.reply_text(
                    f"Participant '{name}' has no Telegram chat linked. Ask them to /start."
                )
                return
            results = await asyncio.to_thread(
                _send_game_cards, week_number, season_year, [person["id"]]
            )
            await update.message.reply_text(_format_card_report(week_number, season_year, results))
            return

    # broadcast to all
    def _do_broadcast():
        app = create_app()
        with app.app_context():
            yr = db.session.execute(
                T("""
                   SELECT season_year FROM weeks
                    WHERE week_number=:w
                 ORDER BY season_year DESC
                    LIMIT 1
                """),
                {"w": week_number},
            ).scalar()
        if yr is None:
            return f"Week {week_number} not found."
        return _format_card_report(week_number, int(yr), _send_game_cards(week_number, int(yr)))

    if update.message:
        await update.message.reply_text(f"Sending Week {week_number} to all registered participants…")
    report = await asyncio.to_thread(_do_broadcast)
    if update.message:
        await update.message.reply_text(report)


# =========================================================================
# PROP BETS
# =========================================================================

async def handle_prop_pick(update: "Update", context: "ContextTypes.DEFAULT_TYPE"):
    """
    Callback handler for prop bet picks.
    Callback data format: prop:PROP_ID:OPTION
    """
    from models import PropBet, PropPick

    query = update.callback_query
    if not query:
        return
    await query.answer()

    try:
        _, prop_id_str, selected_option = query.data.split(":", 2)
        prop_id = int(prop_id_str)
    except Exception:
        await query.edit_message_text("⚠️ Invalid prop selection payload.")
        return

    chat_id = str(update.effective_chat.id)

    app = create_app()
    with app.app_context():
        participant = Participant.query.filter_by(telegram_chat_id=chat_id).first()
        if not participant:
            await query.edit_message_text("⚠️ Not linked yet. Send /start first.")
            return

        prop_bet = PropBet.query.get(prop_id)
        if not prop_bet:
            await query.edit_message_text("⚠️ Prop bet not found.")
            return

        # Upsert the pick
        pick = PropPick.query.filter_by(
            participant_id=participant.id, prop_bet_id=prop_id
        ).first()
        if not pick:
            pick = PropPick(
                participant_id=participant.id,
                prop_bet_id=prop_id,
                selected_option=selected_option,
            )
            db.session.add(pick)
        else:
            pick.selected_option = selected_option
        db.session.commit()

        # Update message to show selection
        label = prop_bet.game_label or ""
        await query.edit_message_text(
            f"✅ {label}: {prop_bet.description}\nYou picked: {selected_option}"
        )


def send_props(week_number: int, season_year: int | None = None) -> dict:
    """
    Send all unsent props for the given week to all participants.
    Marks props as sent=True after sending.
    Returns summary dict.
    """
    from models import PropBet, PropPick

    app = create_app()
    with app.app_context():
        # Resolve season if not provided
        if season_year is None:
            season_year = db.session.execute(
                T("SELECT MAX(season_year) FROM weeks")
            ).scalar()

        # Get week_id
        week_id = db.session.execute(
            T("SELECT id FROM weeks WHERE season_year=:y AND week_number=:w"),
            {"y": season_year, "w": week_number},
        ).scalar()

        if not week_id:
            return {"ok": False, "error": "week_not_found", "week": week_number}

        # Get unsent props
        props = PropBet.query.filter_by(week_id=week_id, sent=False).order_by(
            PropBet.game_label, PropBet.id
        ).all()

        if not props:
            return {"ok": True, "sent_props": 0, "sent_messages": 0, "note": "no_unsent_props"}

        # Get all participants with telegram chat
        participants = db.session.execute(
            T("SELECT id, name, telegram_chat_id FROM participants WHERE telegram_chat_id IS NOT NULL")
        ).mappings().all()

        sent_messages = 0
        for prop in props:
            # Build message and keyboard
            label = prop.game_label or ""
            text = f"🎯 {label} Prop Bet\n{prop.description}"
            kb = {
                "inline_keyboard": [
                    [{"text": prop.option_a, "callback_data": f"prop:{prop.id}:{prop.option_a}"}],
                    [{"text": prop.option_b, "callback_data": f"prop:{prop.id}:{prop.option_b}"}],
                ]
            }

            for p in participants:
                # Check if already picked
                already_picked = PropPick.query.filter_by(
                    participant_id=p["id"], prop_bet_id=prop.id
                ).first()
                if already_picked:
                    continue  # Skip if already picked

                try:
                    _send_message(str(p["telegram_chat_id"]), text, reply_markup=kb)
                    sent_messages += 1
                except Exception as e:
                    logger.warning(f"Failed to send prop {prop.id} to {p['name']}: {e}")

            # Mark as sent
            prop.sent = True

        db.session.commit()

        return {
            "ok": True,
            "week": week_number,
            "season_year": season_year,
            "sent_props": len(props),
            "sent_messages": sent_messages,
        }


def import_props_from_csv(week_number: int, csv_data: str, season_year: int | None = None) -> dict:
    """
    Import prop bets from CSV data.
    CSV format: game_label,description,option_a,option_b
    Example: AFC,Total points over/under 45.5,OVER,UNDER
    """
    from models import PropBet

    app = create_app()
    with app.app_context():
        # Resolve season if not provided
        if season_year is None:
            season_year = db.session.execute(
                T("SELECT MAX(season_year) FROM weeks")
            ).scalar()

        # Get or create week_id
        week_id = db.session.execute(
            T("SELECT id FROM weeks WHERE season_year=:y AND week_number=:w"),
            {"y": season_year, "w": week_number},
        ).scalar()

        if not week_id:
            return {"ok": False, "error": "week_not_found", "week": week_number}

        created = 0
        errors = []

        for line in csv_data.strip().split("\n"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue

            parts = [p.strip() for p in line.split(",", 3)]
            if len(parts) < 4:
                errors.append(f"Invalid line (need 4 fields): {line}")
                continue

            game_label, description, option_a, option_b = parts

            prop = PropBet(
                week_id=week_id,
                game_label=game_label.upper() if game_label else None,
                description=description,
                option_a=option_a.upper(),
                option_b=option_b.upper(),
                sent=False,
            )
            db.session.add(prop)
            created += 1

        db.session.commit()

        return {
            "ok": True,
            "week": week_number,
            "season_year": season_year,
            "created": created,
            "errors": errors,
        }


def grade_prop(prop_id: int, result: str) -> dict:
    """
    Grade a single prop bet by setting its result.
    """
    from models import PropBet

    app = create_app()
    with app.app_context():
        prop = PropBet.query.get(prop_id)
        if not prop:
            return {"ok": False, "error": "prop_not_found", "prop_id": prop_id}

        result_upper = result.upper()
        if result_upper not in [prop.option_a.upper(), prop.option_b.upper()]:
            return {
                "ok": False,
                "error": "invalid_result",
                "valid_options": [prop.option_a, prop.option_b],
            }

        prop.result = result_upper
        db.session.commit()

        return {"ok": True, "prop_id": prop_id, "result": result_upper}


def prop_scores(week_number: int, season_year: int | None = None) -> dict:
    """
    Calculate prop bet scores for all participants.
    """
    from models import PropBet, PropPick

    app = create_app()
    with app.app_context():
        # Resolve season if not provided
        if season_year is None:
            season_year = db.session.execute(
                T("SELECT MAX(season_year) FROM weeks")
            ).scalar()

        # Get week_id
        week_id = db.session.execute(
            T("SELECT id FROM weeks WHERE season_year=:y AND week_number=:w"),
            {"y": season_year, "w": week_number},
        ).scalar()

        if not week_id:
            return {"ok": False, "error": "week_not_found", "week": week_number}

        # Get all graded props for the week
        graded_props = {
            p.id: p.result.upper()
            for p in PropBet.query.filter_by(week_id=week_id).all()
            if p.result
        }

        if not graded_props:
            return {"ok": True, "scores": {}, "note": "no_graded_props"}

        # Get all picks and count correct ones
        picks = (
            db.session.execute(
                T("""
                    SELECT pp.participant_id, p.name, pp.prop_bet_id, pp.selected_option
                    FROM prop_picks pp
                    JOIN participants p ON p.id = pp.participant_id
                    JOIN prop_bets pb ON pb.id = pp.prop_bet_id
                    WHERE pb.week_id = :wid
                """),
                {"wid": week_id},
            )
            .mappings()
            .all()
        )

        scores = {}
        for pick in picks:
            result = graded_props.get(pick["prop_bet_id"])
            if result and pick["selected_option"].upper() == result:
                name = pick["name"]
                scores[name] = scores.get(name, 0) + 1

        # Sort by score descending
        sorted_scores = dict(sorted(scores.items(), key=lambda x: -x[1]))

        return {
            "ok": True,
            "week": week_number,
            "season_year": season_year,
            "total_graded_props": len(graded_props),
            "scores": sorted_scores,
        }


def clear_props(week_number: int, season_year: int | None = None) -> dict:
    """
    Delete all props (and their picks) for a week.
    """
    from models import PropBet

    app = create_app()
    with app.app_context():
        # Resolve season if not provided
        if season_year is None:
            season_year = db.session.execute(
                T("SELECT MAX(season_year) FROM weeks")
            ).scalar()

        # Get week_id
        week_id = db.session.execute(
            T("SELECT id FROM weeks WHERE season_year=:y AND week_number=:w"),
            {"y": season_year, "w": week_number},
        ).scalar()

        if not week_id:
            return {"ok": False, "error": "week_not_found", "week": week_number}

        # Delete props (cascade will delete picks)
        count = PropBet.query.filter_by(week_id=week_id).delete()
        db.session.commit()

        return {
            "ok": True,
            "week": week_number,
            "season_year": season_year,
            "deleted": count,
        }


def list_props(week_number: int, season_year: int | None = None) -> dict:
    """
    List all props for a week with their current status.
    """
    from models import PropBet

    app = create_app()
    with app.app_context():
        # Resolve season if not provided
        if season_year is None:
            season_year = db.session.execute(
                T("SELECT MAX(season_year) FROM weeks")
            ).scalar()

        # Get week_id
        week_id = db.session.execute(
            T("SELECT id FROM weeks WHERE season_year=:y AND week_number=:w"),
            {"y": season_year, "w": week_number},
        ).scalar()

        if not week_id:
            return {"ok": False, "error": "week_not_found", "week": week_number}

        props = PropBet.query.filter_by(week_id=week_id).order_by(
            PropBet.game_label, PropBet.id
        ).all()

        prop_list = []
        for p in props:
            prop_list.append({
                "id": p.id,
                "game_label": p.game_label,
                "description": p.description,
                "option_a": p.option_a,
                "option_b": p.option_b,
                "result": p.result,
                "sent": p.sent,
            })

        return {
            "ok": True,
            "week": week_number,
            "season_year": season_year,
            "props": prop_list,
        }


if __name__ == "__main__":
    import json
    import sys

    cmd = sys.argv[1] if len(sys.argv) >= 2 else None

    # Skip SCHEDULED jobs during the offseason. Manual one-offs (import-week,
    # sendweek, announce-winners-now) must still run -- bootstrapping a new
    # season is precisely the thing you do while OFFSEASON is still set.
    SCHEDULED_CMDS = {
        "cron",
        "sendweek_upcoming",
        "import-week-upcoming",
        "import-odds-upcoming",
        "announce-winners",
    }
    if cmd in SCHEDULED_CMDS and os.getenv("OFFSEASON", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        print(json.dumps({"status": "skipped", "reason": "offseason", "cmd": cmd}))
        sys.exit(0)

    if cmd == "cron":
        # Sync the CURRENT week (auto-detected) from ESPN to DB
        print(json.dumps(cron_syncscores()))

    elif cmd == "sendweek_upcoming":
        # Auto-detect the next week (first kickoff > now) and broadcast picks
        print(json.dumps(cron_send_upcoming_week()))

    elif cmd == "sendweek":
        # Manual broadcast: python jobs.py sendweek <week> [season_year]
        if len(sys.argv) < 3:
            raise SystemExit("Usage: python jobs.py sendweek <week> [season_year]")
        week = int(sys.argv[2])

        app = create_app()
        with app.app_context():
            if len(sys.argv) >= 4:
                season_year = int(sys.argv[3])
            else:
                from sqlalchemy import text as _text

                from models import db

                season_year = db.session.execute(
                    _text(
                        """
                        SELECT season_year
                        FROM weeks
                        WHERE week_number = :w
                        ORDER BY season_year DESC
                        LIMIT 1
                    """
                    ),
                    {"w": week},
                ).scalar()
                if not season_year:
                    raise SystemExit(f"Week {week} not found in any season.")

            # Send the week to all participants with telegram_chat_id
            send_week_games(week, season_year)

        print(json.dumps({"season_year": season_year, "week": week, "status": "sent"}))

    elif cmd == "import-week":
        # Import a specific week's games from ESPN into the DB:
        #   python jobs.py import-week <season_year> <week>
        if len(sys.argv) < 4:
            raise SystemExit("Usage: python jobs.py import-week <season_year> <week>")
        season_year = int(sys.argv[2])
        week = int(sys.argv[3])
        print(json.dumps(import_week_from_espn(season_year, week)))

    elif cmd == "import-week-upcoming":
        # Import the upcoming week (Tue-guarded) so the 9am sender has data:
        #   python jobs.py import-week-upcoming
        print(json.dumps(cron_import_upcoming_week()))

    elif cmd == "import-odds-upcoming":
        # Refresh spreads for the upcoming week from The Odds API:
        #   python jobs.py import-odds-upcoming
        import_odds_upcoming()   # <-- call the function you added above
        print(json.dumps({"status": "odds_imported"}))

    elif cmd == "announce-winners":
        # Tuesday-guarded: announce last week's winners + season totals
        print(json.dumps(cron_announce_weekly_winners()))

    elif cmd == "announce-winners-now":
        # FORCE an immediate announcement (bypasses Tuesday guard) — will SEND
        import os
        from datetime import datetime, timezone

        import httpx
        from sqlalchemy import text as _text

        from flask_app import create_app
        from models import db

        app = create_app()
        with app.app_context():
            season = _get_latest_season_year()
            if not season:
                raise SystemExit("No season_year found.")

            now_utc_naive = datetime.now(timezone.utc).replace(tzinfo=None)
            upcoming = _find_upcoming_week_row(season, now_utc_naive)
            if upcoming:
                week_to_announce = int(upcoming["week_number"]) - 1
            else:
                last_week = (
                    db.session.execute(
                        _text(
                            "SELECT COALESCE(MAX(week_number),0) FROM weeks WHERE season_year=:y"
                        ),
                        {"y": season},
                    ).scalar()
                    or 0
                )
                week_to_announce = last_week
            if week_to_announce < 1:
                raise SystemExit("No completed week to announce yet.")

            # Ensure dedupe table, then try to claim this week
            db.session.execute(
                _text(
                    """
                CREATE TABLE IF NOT EXISTS week_announcements (
                    season_year INTEGER NOT NULL,
                    week_number INTEGER NOT NULL,
                    sent_at TIMESTAMPTZ DEFAULT NOW(),
                    PRIMARY KEY (season_year, week_number)
                )
            """
                )
            )
            claimed = db.session.execute(
                _text(
                    """
                INSERT INTO week_announcements (season_year, week_number)
                VALUES (:y, :w)
                ON CONFLICT (season_year, week_number) DO NOTHING
                RETURNING 1
            """
                ),
                {"y": season, "w": week_to_announce},
            ).first()
            if not claimed:
                db.session.commit()
                print(
                    json.dumps(
                        {
                            "status": "skipped_duplicate",
                            "season_year": season,
                            "week": week_to_announce,
                        }
                    )
                )
                raise SystemExit(0)

            weekly = _compute_week_results(season, week_to_announce)
            season_totals = _compute_season_totals(season, week_to_announce)
            msg = _format_winners_and_totals(week_to_announce, weekly, season_totals)

            token = os.getenv("TELEGRAM_BOT_TOKEN")
            if not token:
                raise SystemExit("TELEGRAM_BOT_TOKEN not set.")
            url = f"https://api.telegram.org/bot{token}/sendMessage"

            participants = (
                db.session.execute(
                    _text(
                        """
                SELECT id, COALESCE(display_name, name, CONCAT('P', id::text)) AS name, telegram_chat_id
                FROM participants
                WHERE telegram_chat_id IS NOT NULL
            """
                    )
                )
                .mappings()
                .all()
            )

            sent = 0
            with httpx.Client(timeout=20) as client:
                for p in participants:
                    r = client.post(url, json={"chat_id": p["telegram_chat_id"], "text": msg})
                    r.raise_for_status()
                    sent += 1

            db.session.commit()
            print(
                json.dumps(
                    {
                        "status": "sent",
                        "season_year": season,
                        "week": week_to_announce,
                        "recipients": sent,
                        "weekly_top": (weekly[0]["wins"] if weekly else 0),
                        "participants_ranked": len(season_totals),
                    }
                )
            )

    else:
        raise SystemExit(
            "Usage:\n"
            "  python jobs.py cron\n"
            "  python jobs.py sendweek_upcoming\n"
            "  python jobs.py sendweek <week> [season_year]\n"
            "  python jobs.py import-week <season_year> <week>\n"
            "  python jobs.py import-week-upcoming\n"
            "  python jobs.py import-odds-upcoming\n"
            "  python jobs.py announce-winners\n"
            "  python jobs.py announce-winners-now\n"
        )
