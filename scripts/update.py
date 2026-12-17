"""Rebuild NiceHL eligibility from public APIs; fail closed on incomplete data."""
import collections
import datetime as dt
import json
import os
import pathlib
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import unicodedata

ROOT = pathlib.Path(__file__).resolve().parents[1]
FAN = "https://www.fantrax.com/fxea/general/"
NHL = "https://api.nhle.com/stats/rest/en/"
WEB = "https://api-web.nhle.com/v1/"
LEAGUE = "nkff39cwmqn26z64"
SEASON = 20262027
START = dt.date(2026, 9, 29)
UTC = dt.timezone.utc
CACHE = ROOT / "data" / "rosters"
CACHE.mkdir(parents=True, exist_ok=True)

def get(url, **params):
    fantrax = url.startswith(FAN)
    if fantrax:
        key = os.environ.get("FANTRAX_API_KEY", "").strip()
        if not key:
            raise RuntimeError("Missing FANTRAX_API_KEY GitHub Actions secret")
        params["apiKey"] = key
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "NiceHL eligibility tracker/1.0"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                data = json.load(resp)
            break
        except urllib.error.HTTPError as exc:
            if not fantrax:
                print(f"NHL request failed: {urllib.parse.urlsplit(url).path}: HTTP {exc.code}", flush=True)
            if fantrax or exc.code not in {429, 500, 502, 503, 504} or attempt == 2:
                raise
            retry_after = exc.headers.get("Retry-After", "")
            delay = (int(retry_after) if retry_after.isdigit() else 10 * (attempt + 1))
            # If the server requests a longer pause, preserve the last valid
            # dataset rather than repeatedly hammering its endpoint.
            if delay > 120:
                raise
            time.sleep(max(5, delay))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            if fantrax or attempt == 2:
                raise
            time.sleep(10 * (attempt + 1))
    if fantrax and isinstance(data, dict) and data.get("error"):
        raise RuntimeError("Fantrax API returned an error; check API key and league access")
    time.sleep(1)
    return data

def stamp(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))

def save(path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)

def rows(kind, expression, game=False):
    start = 0
    out = []
    sort = [{"property": "gameId", "direction": "ASC"}] if game else []
    sort.append({"property": "playerId", "direction": "ASC"})
    while True:
        response = get(NHL + kind + "/summary", isAggregate=str(not game).lower(),
                       isGame=str(game).lower(), start=start, limit=500,
                       sort=json.dumps(sort), cayenneExp=expression)
        batch = response["data"]
        total = int(response["total"])
        if game and total >= 10000:
            raise ValueError("Possible game query result cap")
        if not batch and start < total:
            raise ValueError("Incomplete NHL pagination")
        out.extend(batch)
        start += len(batch)
        if start >= total:
            if start != total:
                raise ValueError("NHL pagination count changed")
            return out

def profile_career(kind, nid):
    profile = get(WEB + f"player/{nid}/landing")
    if int(profile["playerId"]) != nid or (profile["position"] == "G") != (kind == "goalie"):
        raise ValueError(f"NHL profile identity mismatch: {kind}/{nid}")
    gp = profile["careerTotals"]["regularSeason"]["gamesPlayed"]
    if type(gp) is not int or gp < 0:
        raise ValueError(f"Invalid NHL profile career GP: {kind}/{nid}")
    featured = profile.get("featuredStats", {})
    season_gp = None
    if featured.get("season") == SEASON:
        season_gp = featured.get("regularSeason", {}).get("subSeason", {}).get("gamesPlayed")
    if season_gp is None and isinstance(profile.get("seasonTotals"), list):
        records = [r for r in profile["seasonTotals"] if r.get("season") == SEASON and r.get("gameTypeId") == 2 and r.get("leagueAbbrev") == "NHL"]
        # Multiple NHL teams in one season may have both combined and team rows.
        if len(records) <= 1:
            season_gp = records[0]["gamesPlayed"] if records else 0
    if season_gp is not None and (type(season_gp) is not int or not 0 <= season_gp <= gp):
        raise ValueError(f"Invalid NHL profile season GP: {kind}/{nid}")
    return {"playerId": nid, "gamesPlayed": gp, "seasonGP": season_gp}

def official_game_log(nid, games):
    response = get(WEB + f"player/{nid}/game-log/{SEASON}/2")
    if int(response["seasonId"]) != SEASON or int(response["gameTypeId"]) != 2:
        raise ValueError(f"Unexpected NHL game log season for {nid}")
    result = set()
    for row in response["gameLog"]:
        gid = int(row["gameId"])
        if gid in result or gid not in games or row["gameDate"] != games[gid][0]:
            raise ValueError(f"Invalid NHL game-log entry for {nid}: {gid}")
        result.add(gid)
    return result

def boxscore_appearances(games, expected, today, use_profile):
    # Finished-game cache; refresh recent games to pick up scoring corrections.
    folder = CACHE / "nhl-boxscores-v1"
    folder.mkdir(exist_ok=True)
    identities_path = folder / "identities.json"
    identities = json.loads(identities_path.read_text(encoding="utf-8")) if identities_path.exists() else {}
    seen = set()
    names = collections.defaultdict(set)
    candidates = collections.defaultdict(set)
    zero = set()
    logs = {}
    for i, gid in enumerate(sorted(expected)):
        date, _, state = games[gid]
        path = folder / f"{gid}.json"
        cacheable = state == "OFF" and dt.date.fromisoformat(date) < today - dt.timedelta(days=3)
        if cacheable and path.exists():
            box = json.loads(path.read_text(encoding="utf-8"))
        else:
            box = get(WEB + f"gamecenter/{gid}/boxscore")
        if int(box["id"]) != gid or box["gameDate"] != date or box["gameType"] != 2 or box["season"] != SEASON or box["gameState"] not in {"OFF", "FINAL"}:
            raise ValueError(f"Invalid completed NHL boxscore {gid}")
        entries = {}
        for side in ("awayTeam", "homeTeam"):
            team = box["playerByGameStats"][side]
            if len(team["forwards"]) + len(team["defense"]) < 12 or not team["goalies"]:
                raise ValueError(f"Incomplete NHL boxscore {gid}/{side}")
            positive_goalies = 0
            for group in ("forwards", "defense", "goalies"):
                kind = "goalie" if group == "goalies" else "skater"
                for row in team[group]:
                    nid = int(row["playerId"])
                    if nid in entries:
                        raise ValueError(f"Duplicate NHL boxscore player {gid}/{nid}")
                    toi = row["toi"]
                    if not re.fullmatch(r"\d+:\d{2}", toi) or int(toi.split(":")[1]) >= 60:
                        raise ValueError(f"Invalid NHL TOI {gid}/{nid}: {toi}")
                    played = any(int(x) for x in toi.split(":"))
                    entries[nid] = (kind, played)
                    candidates[nid].add(gid)
                    if played:
                        seen.add((gid, nid))
                        if kind == "goalie":
                            positive_goalies += 1
                    else:
                        zero.add((gid, nid, kind))
            if not positive_goalies:
                raise ValueError(f"No participating goalie in NHL boxscore {gid}/{side}")
        if not all(str(nid) in identities for nid in entries):
            pbp = get(WEB + f"gamecenter/{gid}/play-by-play")
            if int(pbp["id"]) != gid:
                raise ValueError(f"Wrong NHL play-by-play identity {gid}")
            for p in pbp["rosterSpots"]:
                nid = str(int(p["playerId"]))
                name = p["firstName"]["default"] + " " + p["lastName"]["default"]
                kind = "goalie" if p["positionCode"] == "G" else "skater"
                identities[nid] = [kind, name]
            save(identities_path, identities)
        for nid, (kind, _) in entries.items():
            if str(nid) not in identities or identities[str(nid)][0] != kind:
                raise ValueError(f"Missing NHL full identity {gid}/{nid}")
        if cacheable and not path.exists():
            save(path, box)
        if (i + 1) % 50 == 0:
            print(f"NHL boxscores validated: {i + 1}/{len(expected)}", flush=True)
    # A zero-TOI line may be an unused goalie, or a player credited with a game
    # for a penalty. Resolve these via the official season-specific player log.
    for gid, nid, kind in sorted(zero):
        if nid not in logs:
            try:
                logs[nid] = official_game_log(nid, games)
            except urllib.error.HTTPError as exc:
                if exc.code != 404 or use_profile(kind, nid)["seasonGP"] != 0:
                    raise
                logs[nid] = set()
        if gid in logs[nid]:
            seen.add((gid, nid))
    for gid, nid in seen:
        kind, name = identities[str(nid)]
        name_key = "".join(c for c in unicodedata.normalize("NFKD", name.casefold()) if c.isascii() and c.isalnum())
        names[(kind, name_key)].add(nid)
    print(f"NHL boxscores: {len(expected)} completed games, {len(seen)} player appearances", flush=True)
    return seen, names, candidates, logs

def record_fields(raw):
    # Inspect only field names, never actual data values or credentials.
    entries = raw.values() if isinstance(raw, dict) else raw if isinstance(raw, list) else []
    fields = set()
    for entry in entries:
        if isinstance(entry, dict):
            fields.update(entry)
    return sorted(fields)[:80]

def inspect_fantrax_player_info():
    # The documented player info call is an ADP feed; check its actual schema
    # and the league's player directory before considering it a career source.
    try:
        full = get(FAN + "getLeagueInfo", leagueId=LEAGUE, excludePlayerInfo="false")
        raw = full.get("playerInfo", {})
        print(f"Fantrax league playerInfo record fields: {record_fields(raw)}", flush=True)
    except Exception as exc:
        print(f"Fantrax league playerInfo inspection unavailable: {type(exc).__name__}", flush=True)
    try:
        adp = get(FAN + "getAdp", sport="NHL", start=0, limit=5)
        raw = adp.get("players", adp.get("data", adp)) if isinstance(adp, dict) else adp
        print(f"Fantrax ADP record fields: {record_fields(raw)}", flush=True)
    except Exception as exc:
        print(f"Fantrax ADP inspection unavailable: {type(exc).__name__}", flush=True)

def roster(data, number, teams):
    if int(data["period"]) != number or set(data["rosters"]) != teams:
        raise ValueError(f"Incomplete roster period {number}")
    result = {}
    for tid, team in data["rosters"].items():
        for p in team["rosterItems"]:
            if p["id"] in result or p["status"] not in {"ACTIVE","RESERVE","INJURED_RESERVE","MINORS"}:
                raise ValueError(f"Invalid roster record in period {number}")
            result[p["id"]] = (tid, team["teamName"], p)
    if not result:
        raise ValueError("Empty roster")
    return result

def main():
    now = dt.datetime.now(UTC)
    info = get(FAN + "getLeagueInfo", leagueId=LEAGUE, excludePlayerInfo="true")
    current = get(FAN + "getTeamRosters", leagueId=LEAGUE)
    teams = set(current["rosters"])
    if len(teams) != 16:
        raise ValueError("Expected 16 teams")
    number = int(current["period"])
    live = roster(current, number, teams)
    periods = sorted([(int(p["number"]), stamp(p["startDate"]), stamp(p["endDate"])) for p in info["rosterPeriods"]])
    if [p[0] for p in periods] != list(range(1,len(periods)+1)):
        raise ValueError("Missing roster period definitions")
    historical = {}
    for n, begin, end in periods:
        if n > number:
            break
        path = CACHE / f"{n:03}.json"
        # Refresh recent periods to accommodate lineup corrections.
        if path.exists() and n < number - 3:
            raw = json.loads(path.read_text(encoding="utf-8"))
        else:
            raw = get(FAN + "getTeamRosters", leagueId=LEAGUE, period=n)
        historical[n] = roster(raw,n,teams)
        save(path,raw)
    mappings_path = ROOT / "data" / "player-mappings.json"
    mappings = json.loads(mappings_path.read_text(encoding="utf-8"))
    use_profiles = False
    inspected_fantrax = False
    profile_cache = {}
    def use_profile(kind, nid):
        key = (kind, nid)
        if key not in profile_cache:
            profile_cache[key] = profile_career(kind, nid)
        return profile_cache[key]
    def switch_to_profiles(exc):
        nonlocal use_profiles, inspected_fantrax
        if exc.code not in {400, 404, 410}:
            raise exc
        if not use_profiles:
            print(f"NHL statistics summary returned HTTP {exc.code}; switching to validated NHL player profiles", flush=True)
        use_profiles = True
        if not inspected_fantrax:
            inspected_fantrax = True
            inspect_fantrax_player_info()
    def single_career(kind, nid):
        if not use_profiles:
            try:
                return rows(kind, f"gameTypeId=2 and playerId={nid}")
            except urllib.error.HTTPError as exc:
                switch_to_profiles(exc)
        return [use_profile(kind, nid)]
    # Refresh the public player directory, including free agents. Resolve all
    # previously unseen IDs from current AND historical rosters before auditing GP.
    def normalized(name):
        return "".join(c for c in unicodedata.normalize("NFKD", name.casefold()) if c.isascii() and c.isalnum())
    directory_status = "Verified"
    try:
        directory_raw = get(FAN + "getPlayerIds", sport="NHL")
        directory = directory_raw.get("players", directory_raw) if isinstance(directory_raw,dict) else directory_raw
        # The endpoint returns records with explicit fantraxId fields. Object keys
        # may be unrelated IDs or array indices; never assume those are Fantrax IDs.
        entries = directory.values() if isinstance(directory,dict) else directory
        if isinstance(directory,(dict,list)):
            indexed = {}
            for entry in entries:
                if not isinstance(entry,dict):
                    continue
                fid = entry.get("fantraxId") or entry.get("id") or entry.get("playerId")
                if fid is None:
                    continue
                fid = str(fid).strip().lower()
                if fid in indexed and indexed[fid].get("name") != entry.get("name"):
                    raise ValueError(f"Conflicting Fantrax directory identity: {fid}")
                indexed[fid] = entry
            if indexed:
                directory = indexed
        if not isinstance(directory,dict) or len(directory)<100:
            raise ValueError("Unexpected or incomplete Fantrax player directory")
        # Verify the wire format against established mappings before trusting it.
        def directory_name(entry):
            if isinstance(entry,str):
                name = entry
            elif isinstance(entry,dict):
                name = entry.get("name") or entry.get("fullName") or entry.get("playerName") or ""
            else:
                return ""
            # Fantrax uses "Surname, Given names"; NHL uses given names first.
            if "," in name:
                surname, given = name.split(",",1)
                name = given.strip() + " " + surname.strip()
            return name.strip()
        assert normalized(directory_name({"name":"Hintz, Roope"})) == normalized("Roope Hintz")
        assert normalized(directory_name({"name":"OReilly, Ryan"})) == normalized("Ryan O'Reilly")
        assert normalized(directory_name({"name":"van Riemsdyk, James"})) == normalized("James van Riemsdyk")
        checks = [fid for fid,m in mappings.items() if m.get("nhlId") is not None]
        verified = sum(normalized(directory_name(directory.get(fid)))==normalized(mappings[fid]["name"]) for fid in checks)
        overlap = [fid for fid in checks if fid in directory]
        print(f"Directory ID overlap: {len(overlap)}/{len(checks)}; total entries: {len(directory)}",flush=True)
        if verified < len(checks)*0.80:
            sample = next(iter(directory.values()))
            raise ValueError(f"Fantrax directory format/coverage failed: {verified}/{len(checks)} names; sample keys: {list(sample) if isinstance(sample,dict) else type(sample).__name__}")
        print(f"Fantrax player directory: {len(directory)} entries; {verified}/{len(checks)} known names verified",flush=True)
        print(f"Fantrax player directory record fields: {record_fields(directory)}", flush=True)
        print(f"Fantrax live roster record fields: {sorted(set().union(*(p.keys() for _,_,p in live.values())))}", flush=True)
        roster_union = {}
        for entries in historical.values():
            roster_union.update(entries)
        roster_union.update(live)
        for fid,(_,_,p) in roster_union.items():
            if mappings.get(fid,{}).get("nhlId") is not None or mappings.get(fid,{}).get("zeroGameProspect"):
                continue
            entry = directory.get(fid)
            name = directory_name(entry)
            if not name:
                print(f"Missing directory name: {fid}",flush=True)
                continue
            team = entry.get("team") or entry.get("teamShortName") or entry.get("teamAbbrev") or "" if isinstance(entry,dict) else ""
            if not isinstance(team,str):
                team = ""
            goalie = p["position"]=="G"
            m = mappings.setdefault(fid,{"name":name,"nhl":team,"nhlId":None,"goalie":goalie})
            m.update(name=name,nhl=team or m.get("nhl",""),goalie=goalie)
            try:
                results = get("https://search.d3.nhle.com/api/v1/search/player",culture="en-us",limit=100,q=name)
                if not isinstance(results,list):
                    raise ValueError("Unexpected NHL player search response")
                candidates = {int(x["playerId"]):x for x in results if normalized(x.get("name",""))==normalized(name) and x.get("positionCode") and (x["positionCode"]=="G")==goalie}
                if len(candidates)>1 and team:
                    candidates = {nid:x for nid,x in candidates.items() if x.get("teamAbbrev")==team}
                if len(candidates)!=1:
                    print(f"Identity review: {name} ({fid}), {len(candidates)} exact candidates",flush=True)
                    continue
                nid, candidate = next(iter(candidates.items()))
                if any(other.get("nhlId")==nid for key,other in mappings.items() if key!=fid):
                    print(f"Identity collision: {name} ({fid})",flush=True)
                    continue
                kind = "goalie" if goalie else "skater"
                records = single_career(kind,nid)
                totals = {int(x["gamesPlayed"]) for x in records if int(x["playerId"])==nid}
                if len(totals)==1 and next(iter(totals))>0:
                    m.update(nhlId=nid,nhl=candidate.get("teamAbbrev") or m["nhl"])
                    print(f"Auto-mapped {name} ({fid} -> {nid})",flush=True)
                elif not records or totals == {0}:
                    # An empty statistics response alone is not proof of zero NHL GP.
                    if use_profile(kind,nid)["gamesPlayed"]==0:
                        m["zeroGameProspect"]=True
                        print(f"Verified zero-game prospect: {name} ({fid})",flush=True)
                    else:
                        print(f"No explicit zero career GP for {name}; review retained",flush=True)
                else:
                    print(f"Conflicting career records for {name}; review retained",flush=True)
            except Exception as exc:
                print(f"WARNING: Identity lookup failed for {name} ({fid}): {exc}",flush=True)
    except Exception as exc:
        directory_status = "Unavailable; existing mappings retained"
        print(f"WARNING: Automatic player identification skipped: {exc}",flush=True)
    # Load the schedule first so either participation source is checked against
    # the same complete set of final regular-season games.
    games = {}
    appearances = set()
    season_names = collections.defaultdict(set)
    today = now.date()
    cursor = START
    while cursor <= today:
        schedule = get(WEB + "schedule/" + str(cursor))
        for day in schedule["gameWeek"]:
            for game in day["games"]:
                if game["gameType"] == 2:
                    games[int(game["id"])] = (day["date"],stamp(game["startTimeUTC"]),game["gameState"])
        cursor += dt.timedelta(days=7)
    expected = {gid for gid,(date,when,state) in games.items() if START <= dt.date.fromisoformat(date) <= today and state in {"OFF","FINAL"}}
    boxscore_mode = False
    try:
        cursor = START
        while cursor <= today:
            end = min(cursor + dt.timedelta(days=6),today)
            for kind in ("skater","goalie"):
                expr = f"seasonId={SEASON} and gameTypeId=2 and gameDate>='{cursor}' and gameDate<='{end}'"
                for row in rows(kind,expr,True):
                    if not str(cursor) <= str(row["gameDate"])[:10] <= str(end):
                        raise ValueError("Date filter not respected")
                    key = (int(row["gameId"]),int(row["playerId"]))
                    if key in appearances:
                        raise ValueError("Duplicate player-game")
                    if int(row.get("gamesPlayed",0)) > 0:
                        appearances.add(key)
                        name = row.get("skaterFullName") or row.get("goalieFullName")
                        if name:
                            season_names[(kind, normalized(name))].add(key[1])
            cursor += dt.timedelta(days=7)
    except urllib.error.HTTPError as exc:
        switch_to_profiles(exc)
        print("NHL game statistics unavailable; rebuilding from official completed-game boxscores", flush=True)
        boxscore_mode = True
        appearances, season_names, box_candidates, game_logs = boxscore_appearances(games, expected, today, use_profile)
    game_period = {}
    for gid,pid in appearances:
        if gid not in games:
            raise ValueError("Missing NHL game timestamp")
        date, when, state = games[gid]
        if state not in {"OFF","FINAL"}:
            continue
        if gid not in game_period:
            matched = [n for n,a,b in periods if a <= when <= b]
            if len(matched) != 1 or matched[0] not in historical:
                raise ValueError(f"Game {gid} has no available roster period")
            game_period[gid] = matched[0]
    expected = {gid for gid,(date,when,state) in games.items() if START <= dt.date.fromisoformat(date) <= today and state in {"OFF","FINAL"}}
    if expected != set(game_period):
        raise ValueError("Completed NHL schedule and game participation coverage differ")
    by_game = collections.defaultdict(set)
    for gid,pid in appearances:
        if gid in game_period:
            by_game[gid].add(pid)
    season_gp = collections.Counter(pid for gid,pid in appearances if gid in game_period)
    # Separate skater and goalie identities; only mapped players affect this league.
    # Identical repeated career totals are harmless, conflicting totals are not.
    wanted = {(("goalie" if m["goalie"] else "skater"), int(m["nhlId"]))
              for m in mappings.values() if m.get("nhlId") is not None}
    careers = {}
    for kind in ("skater","goalie"):
        ids = sorted(pid for k,pid in wanted if k == kind)
        for offset in range(0,len(ids),50):
            group = ids[offset:offset+50]
            expression = "gameTypeId=2 and playerId in (" + ",".join(map(str,group)) + ")"
            if use_profiles:
                batch = [use_profile(kind, pid) for pid in group]
            else:
                try:
                    batch = rows(kind,expression)
                except urllib.error.HTTPError as exc:
                    switch_to_profiles(exc)
                    batch = [use_profile(kind, pid) for pid in group]
            for p in batch:
                key = (kind,int(p["playerId"]))
                if key not in wanted or key[1] not in group:
                    raise ValueError(f"NHL career filter not respected: {key}")
                if key in careers:
                    if int(careers[key]["gamesPlayed"]) != int(p["gamesPlayed"]):
                        raise ValueError(f"Conflicting NHL career GP for {key}: {careers[key]['gamesPlayed']} vs {p['gamesPlayed']}")
                    print(f"Identical duplicate career GP ignored: {key}",flush=True)
                careers[key] = p
        print(f"Career totals retrieved for {kind}: {sum(k == kind for k,_ in careers)}",flush=True)
    if set(careers) != wanted:
        raise ValueError(f"Missing mapped career totals: {sorted(wanted-set(careers))}")
    # A zero-game prospect is a user-confirmed baseline, not an inferred failed match.
    # Detect first NHL appearances using the season feed and retrieve full career GP.
    # Ambiguous matches are flagged instead of assuming zero.
    for fid,m in mappings.items():
        if not m.get("zeroGameProspect") or m.get("nhlId") is not None:
            continue
        kind = "goalie" if m["goalie"] else "skater"
        candidates = season_names.get((kind,normalized(m["name"])),set())
        if len(candidates) > 1:
            m["zeroGameProspect"] = False
            continue
        if len(candidates) == 1:
            nid = next(iter(candidates))
            if any(other.get("nhlId")==nid for other in mappings.values()):
                m["zeroGameProspect"] = False
                continue
            found = single_career(kind,nid)
            totals = {int(p["gamesPlayed"]) for p in found if int(p["playerId"])==nid}
            if len(totals)!=1:
                raise ValueError(f"Cannot validate career totals for newly appearing prospect {fid}")
            careers[(kind,nid)] = {"gamesPlayed":totals.pop()}
            m["nhlId"] = nid
            m["zeroGameProspect"] = False
            print(f"New NHL identity mapped: {m['name']} ({nid})",flush=True)
    if boxscore_mode:
        # Compare every mapped player's reconstructed season appearances with
        # the official profile. Resolve discrepancies against the game log;
        # never publish an unsupported assumption about GP.
        for (kind, nid), career in careers.items():
            summary = use_profile(kind, nid)
            actual = {gid for gid in expected if nid in by_game[gid]}
            if summary["seasonGP"] is None or len(actual) != summary["seasonGP"] or nid in game_logs:
                logged = game_logs.get(nid)
                if logged is None:
                    logged = official_game_log(nid, games)
                official = logged & expected
                if not official.issubset(box_candidates.get(nid, set())):
                    raise ValueError(f"Official NHL game log has missing boxscore entries for {nid}")
                if summary["seasonGP"] is not None and len(logged) != summary["seasonGP"]:
                    raise ValueError(f"NHL profile and game log disagree for {nid}")
                for gid in actual - official:
                    by_game[gid].remove(nid)
                for gid in official - actual:
                    by_game[gid].add(nid)
                season_gp[nid] = len(official)
        print("NHL boxscore season counts cross-checked against official player profiles/logs", flush=True)
    audits = collections.defaultdict(list)
    for gid, n in game_period.items():
        for fid,(tid,team,p) in historical[n].items():
            if p["status"] == "ACTIVE" and mappings.get(fid,{}).get("nhlId") in by_game[gid]:
                audits[fid].append([games[gid][0],str(gid),tid])
    states = {"ACTIVE":"Active","RESERVE":"Bench","INJURED_RESERVE":"Injured Reserve","MINORS":"Minors"}
    output = []
    for fid,(tid,team,p) in live.items():
        m = mappings.get(fid,{})
        nid = m.get("nhlId")
        career = careers.get(("goalie" if m.get("goalie") else "skater",nid))
        if nid is not None and career is None:
            raise ValueError(f"Missing known career identity {fid}")
        audit = sorted(audits[fid])
        zero = bool(m.get("zeroGameProspect")) and nid is None
        output.append(dict(name=m.get("name",f"Unmapped player {fid}"),id=fid,team=team,teamId=tid,
                           nhl=m.get("nhl",""),position=p["position"],goalie=p["position"]=="G",
                           status=states[p["status"]],career=int(career["gamesPlayed"]) if career else (0 if zero else None),
                           preSeasonGP=max(0,int(career["gamesPlayed"])-season_gp[nid]) if career else (0 if zero else None),
                           gp=len(audit) if career else (0 if zero else None),current=sum(a[2]==tid for a in audit) if career else (0 if zero else None),
                           match="Mapped" if career else ("No NHL GP (confirmed prospect)" if zero else "Identity review"),nhlId=nid,audit=audit))
    # Do not publish a regression in the independently validated historical audit.
    path = ROOT / "data.js"
    old, _ = json.JSONDecoder().raw_decode(path.read_text(encoding="utf-8").split("window.DATA=",1)[1])
    old_by_id = {p["id"]:p for p in old}
    for p in output:
        previous = old_by_id.get(p["id"])
        if previous and previous["nhlId"] and previous["gp"] is not None:
            old_audit = {tuple(a) for a in previous["audit"]}
            new_audit = {tuple(a) for a in p["audit"]}
            if not old_audit.issubset(new_audit) or p["gp"] is None or p["gp"] < previous["gp"] or p["career"] < previous["career"]:
                raise ValueError(f"GP regression for {p['name']}; manual investigation required")
    meta = dict(updated=now.isoformat(),period=number,matched=sum(p["nhlId"] is not None for p in output),
                unresolved=sum(p["career"] is None for p in output),zeroGameProspects=sum(p["nhlId"] is None and p["career"]==0 for p in output),finalGames=len(game_period),directoryStatus=directory_status,careerSource="NHL player profiles" if use_profiles else "NHL statistics summary",participationSource="NHL boxscores and game logs" if boxscore_mode else "NHL statistics summary")
    save(mappings_path,mappings)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("window.DATA="+json.dumps(output,ensure_ascii=False,separators=(",",":"))+";\nwindow.DATA_STATUS="+json.dumps(meta)+";\n",encoding="utf-8")
    tmp.replace(path)
    print(json.dumps(meta))

if __name__ == "__main__":
    main()
