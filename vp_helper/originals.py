from __future__ import annotations

from contextlib import nullcontext
from collections import Counter
from dataclasses import replace
import hashlib
import base64
import json
import math
import os
from pathlib import Path
import re
import unicodedata
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
import requests

from .models import Contest, Medals, Reference, Submission, TeamScore, VPError
from .parsing import timestamp
from .provincial import provincial_name, provincial_parts, ranking_group
from .scoring import score_submissions, verdict
from .storage import read_json, write_json

_github_api_preferred = False


def archive_json(web, url: str):
    """Read identical archive files through either GitHub public endpoint."""
    global _github_api_preferred
    match = re.fullmatch(r"/(xcpcio/board-data|algoux/srk-collection)/([a-f0-9]{40}|main|master)/([A-Za-z0-9_./-]+\.json)", urlsplit(url).path)
    alternative = ("https://api.github.com/repos/" + match[1] + "/contents/" + match[3]
                   if urlsplit(url).hostname == "raw.githubusercontent.com" and match else None)
    choices = [False, True] if alternative else [False]
    if alternative and _github_api_preferred:
        choices.reverse()
    retry = set()
    for attempt in range(2):
        for use_api in choices:
            if attempt and use_api not in retry:
                continue
            try:
                options = {"params": {"ref": match[2]}, "headers": {"Accept": "application/vnd.github.raw+json"}} if use_api else {}
                response = web.get(alternative if use_api else url, timeout=(10, 30), **options)
                response.raise_for_status()
                data = response.json()
                if use_api and isinstance(data, dict) and data.get("encoding") == "base64" and "content" in data:
                    data = json.loads(base64.b64decode(data["content"]).decode("utf8"))
                _github_api_preferred = use_api
                return data
            except (requests.ConnectionError, requests.Timeout):
                retry.add(use_api)
            except requests.RequestException as exc:
                if exc.response is not None and exc.response.status_code in (500, 502, 503, 504):
                    retry.add(use_api)
            except ValueError:
                continue
    raise VPError("The public original archive could not be downloaded through GitHub.")


def identity(name: str) -> str:
    text = BeautifulSoup(name, "html.parser").get_text(" ", strip=True)
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def archive_path(contest: Contest) -> str | None:
    province = provincial_parts(contest.name)
    if province:
        year, _, site = province
        return f"data/provincial-contest/{year}/" + site.lower().replace(" ", "-")
    match = re.fullmatch(r"(20\d\d) (ICPC|CCPC) ([A-Za-z][A-Za-z .-]*) Reg", contest.name)
    if not match:
        return None
    year, kind, site = match.groups()
    edition = int(year) - (1975 if kind == "ICPC" else 2014)
    suffix = "th" if 11 <= edition % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(edition % 10, "th")
    slug = re.sub(r"[ .]+", "-", site.lower())
    slug = {"hong-kong": "hongkong"}.get(slug, slug)
    return f"data/{kind.lower()}/{edition}{suffix}/" + slug


def archive_paths(contest: Contest) -> list[str]:
    path = archive_path(contest)
    if path is None:
        return []
    province = provincial_parts(contest.name)
    # Some provinces hold separate ICPC and CCPC events in the same year.
    return [path + "-" + province[1].lower(), path] if province and province[1] else [path]


def board_metadata(config: dict, teams: list | dict, contest: Contest, source: str,
                   organizations: list | dict | None = None) -> dict:
    def at(value):
        if isinstance(value, str):
            return timestamp(value)
        numeric = float(value)
        return numeric / 1000 if abs(numeric) >= 100_000_000_000 else numeric

    def name(value):
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            if "name" in value:
                return name(value["name"])
            texts = value.get("texts", {})
            selected = texts.get("en") or texts.get(value.get("fallback_lang"))
            if isinstance(selected, str):
                return selected
        raise ValueError("unsupported localized name")

    def flag(team, field):
        value = team.get(field)
        if value is None:
            return None
        if type(value) not in (bool, int) or value not in (0, 1):
            raise ValueError("invalid eligibility flag")
        return bool(value)

    try:
        duration = int(at(config["end_time"]) - at(config["start_time"]))
        penalty = int(config["penalty"])
        if penalty % 60:
            raise ValueError("non-minute penalty")
        labels = [p["label"] for p in config["problems"]] if config.get("problems") else config["problem_id"]
        organizations_by_id = {}
        if organizations is not None:
            values = organizations.items() if isinstance(organizations, dict) else enumerate(organizations)
            for key, organization in values:
                ident = str(organization.get("id", key))
                if ident in organizations_by_id:
                    raise ValueError("duplicate organization identity")
                organizations_by_id[ident] = name(organization)
        projected = []
        provincial = provincial_parts(contest.name) is not None
        divisions = config.get("group", {})
        team_values = teams.values() if isinstance(teams, dict) else teams
        has_guests = (isinstance(divisions, dict) and "guest" in divisions
                      or any("guest" in team.get("group", []) for team in team_values))
        available = ["official", "guest", "all"] if has_guests else ["official", "all"]
        selected = ranking_group(contest, {"ranking_groups": available}) if provincial else None
        items = teams.items() if isinstance(teams, dict) else enumerate(teams)
        for key, team in items:
            group = set(team.get("group", [])) & {"official", "unofficial"}
            provincial_flags = set(team.get("group", [])) & {"official", "guest", "unofficial"}
            formal, starred = flag(team, "official"), flag(team, "unofficial")
            if formal is not None and formal == starred:
                raise ValueError("inconsistent eligibility flags")
            if provincial and provincial_flags:
                if len(provincial_flags) != 1:
                    raise ValueError("ambiguous provincial division")
                division = next(iter(provincial_flags))
                if division == "unofficial" and formal is True:
                    raise ValueError("inconsistent starred eligibility")
                if division != "unofficial" and starred is True:
                    raise ValueError("inconsistent starred eligibility")
                official = division != "unofficial" and selected in (division, "all")
            elif formal is not None:
                official = formal
            elif starred is not None:
                official = not starred
            elif len(group) == 1:
                official = "official" in group
            else:
                raise ValueError("missing explicit original team eligibility")
            team_name = name(team.get("name", team.get("team_name")))
            organization = (name(team["organization"]) if "organization" in team else
                            organizations_by_id[str(team["organization_id"])])
            raw_members = team.get("members", [])
            if not isinstance(raw_members, list):
                raise ValueError("unsupported team identity fields")
            members = [name(member) for member in raw_members]
            label = f"{organization} - {team_name}"
            if members:
                label += " - " + ", ".join(members)
            entry = {"id": str(team.get("team_id", team.get("id", key))), "name": label, "official": official}
            if not members:
                # Some archives omit the member list. Both encodings still
                # identify the same team by its exact organization and name.
                entry["aliases"] = [label + " - "]
            projected.append(entry)
            if provincial and provincial_flags:
                projected[-1]["group"] = division
        result = {"version": 1, "contest_name": contest.name, "duration": duration,
                "penalty_minutes": penalty // 60, "problems": labels,
                "problem_ids": {str(p.get("id", i)): p["label"] for i, p in enumerate(config["problems"])} if config.get("problems") else {str(i): label for i, label in enumerate(labels)},
                "source": source, "teams": projected,
                "medals": config.get("medal", {}).get("official") if isinstance(config.get("medal"), dict) else None}
        if not provincial:
            # The preset is distinct from both an explicit allocation and a
            # missing rule. Keep that distinction in the eligibility cache.
            result["medal_rule"] = "ccpc" if config.get("medal") == "ccpc" else None
        if any(type(team.get(field)) is int for team in team_values for field in ("official", "unofficial")):
            result["legacy_team_flags"] = True
            result["original_start"] = at(config["start_time"])
        if provincial:
            title = name(config["contest_name"])
            source_name = provincial_name(title)
            source_parts = provincial_parts(source_name) if source_name else None
            target_parts = provincial_parts(contest.name)
            if (source_parts is None or source_parts[0] != target_parts[0] or source_parts[2] != target_parts[2]
                    or target_parts[1] is not None and source_parts[1] != target_parts[1]):
                raise ValueError("provincial archive title does not match")
            group_labels = {"official": "Province", "guest": "Guest", "all": "All non-starred"}
            label = divisions.get(selected) if isinstance(divisions, dict) else None
            result.update(ranking_group=selected, ranking_groups=available,
                          ranking_group_label=label if isinstance(label, str) else group_labels[selected],
                          original_title=title)
            medal_key = "official" if selected == "all" and "guest" not in available else selected
            result["medals"] = config.get("medal", {}).get(medal_key) if isinstance(config.get("medal"), dict) else None
        return result
    except (KeyError, TypeError, ValueError):
        raise VPError("The original archive lacks supported explicit team eligibility or contest rules.") from None


def load_metadata(contest: Contest, *, web=None) -> dict:
    cached = contest.extra.get("original_eligibility") or read_json(cache_path("eligibility", contest.url))
    paths = archive_paths(contest)
    if cached and (not provincial_parts(contest.name) or cached.get("ranking_group") == ranking_group(contest, cached)):
        # Older caches discarded string presets. Recover just the public rule
        # without replacing the verified roster or making it depend on a refetch.
        if ("medal_rule" not in cached and cached.get("medals") is None
                and paths and paths[0].startswith("data/ccpc/")
                and cached.get("source") == "https://raw.githubusercontent.com/xcpcio/board-data/main/" + paths[0]):
            try:
                with (nullcontext(web) if web is not None else requests.Session()) as public:
                    config = archive_json(public, cached["source"] + "/config.json")
                rules = board_metadata(config, [], contest, cached["source"])
                if all(rules[k] == cached.get(k) for k in ("contest_name", "duration", "penalty_minutes", "problems", "problem_ids")):
                    cached = {**cached, "medal_rule": rules["medal_rule"], "medals": rules["medals"]}
            except (requests.RequestException, VPError, ValueError, TypeError, AttributeError):
                pass
        return cached
    if not paths:
        raise VPError("Original team eligibility is unavailable; starred teams cannot be verified.")
    original_error = None
    for path in paths:
        source = "https://raw.githubusercontent.com/xcpcio/board-data/main/" + path
        try:
            # Public archive reads use a separate session, without the OJ's credentials.
            with (nullcontext(web) if web is not None else requests.Session()) as public:
                files = [archive_json(public, source + "/" + filename) for filename in ("config.json", "team.json")]
                teams = list(files[1].values()) if isinstance(files[1], dict) else files[1]
                organizations = None
                if any("organization" not in team and "organization_id" in team for team in teams):
                    if files[0].get("organizations", {}).get("url") != "organizations.json":
                        raise VPError("The original archive's organization reference is unsupported.")
                    organizations = archive_json(public, source + "/organizations.json")
            return board_metadata(*files, contest, source, organizations)
        except (requests.RequestException, ValueError, VPError) as exc:
            original_error = exc
    from . import srk
    source = srk.source_url(contest)
    if source:
        try:
            with (nullcontext(web) if web is not None else requests.Session()) as public:
                data = archive_json(public, source)
            result = srk.metadata(data, contest, source)
            write_json(cache_path("srk", source), {"source": source, "ranklist": data})
            return result
        except (requests.RequestException, ValueError, VPError):
            raise VPError("Original eligibility could not be verified from XCPCIO or the SRK archive.") from None
    if isinstance(original_error, VPError):
        raise original_error
    raise VPError("Original team eligibility could not be read from XCPCIO; the official rank remains unavailable.") from None


def eligibility_lookup(teams: list[dict]) -> dict:
    lookup, ids = {}, set()
    for team in teams:
        if team["id"] in ids:
            raise VPError("The original archive has ambiguous team identities or eligibility.")
        ids.add(team["id"])
        for name in [team["name"], *team.get("aliases", [])]:
            key = identity(name)
            if key in lookup and lookup[key]["id"] != team["id"]:
                raise VPError("The original archive has ambiguous team identities or eligibility.")
            lookup[key] = team
    return lookup


def lookup_team(lookup: dict, name: str) -> dict | None:
    team = lookup.get(identity(name))
    if team is None and name.startswith("*"):
        starred = lookup.get(identity(name[1:].strip()))
        if starred is not None and not starred["official"]:
            return starred
    return team


def _ccpc_medals(count: int, source: str) -> Medals:
    # Round the cumulative 10%, 30% and 60% boundaries up, not each tier.
    gold, silver, bronze = ((count * n + 9) // 10 for n in (1, 3, 6))
    return Medals(gold, silver - gold, bronze - silver, source + "/config.json")


def classify(rows: list[TeamScore], contest: Contest, metadata: dict | None = None) -> None:
    metadata = metadata or contest.extra.get("original_eligibility")
    if metadata is None:
        raise VPError("Original team eligibility is unavailable; imported ghost status alone does not identify starred teams.")
    if (metadata.get("version") != 1 or metadata.get("contest_name") != contest.name
            or metadata.get("duration") != contest.rules.duration
            or metadata.get("penalty_minutes") != contest.rules.penalty_minutes
            or metadata.get("problems") != list(contest.problems)):
        raise VPError("The original eligibility archive does not match this contest's rules and problems.")
    if provincial_parts(contest.name) and metadata.get("ranking_group") != ranking_group(contest, metadata):
        raise VPError("The cached provincial standings use a different ranking group.")
    teams = metadata.get("teams", [])
    lookup = eligibility_lookup(teams)
    if not teams or not all(isinstance(t.get("official"), bool) for t in teams):
        raise VPError("The original archive has missing or ambiguous team identities or eligibility.")

    def import_group(ident: str) -> str | None:
        # QOJ keeps independently imported contest datasets in separate reserved
        # ID namespaces. Select one only through exact original-team identities.
        match = re.fullmatch(r"\$DEFAULT_DAT_PREFIX_(?:(\d+)_)?\d+", ident)
        return (match[1] or "1") if match else None

    groups = {import_group(row.id) for row in rows
              if (team := lookup_team(lookup, row.name)) and team["official"]}
    if None not in groups and len(groups) > 1:
        raise VPError("The original teams appear in multiple imported contest datasets.")
    original_group = next(iter(groups)) if len(groups) == 1 and None not in groups else None
    seen = set()
    resolved = []
    empty_duplicates = Counter(identity(name) for name in metadata.get("ignored_empty_team_names", []))
    for row in rows:
        team = lookup_team(lookup, row.name)
        if team is None:
            group = import_group(row.id)
            if original_group is not None and group is not None and group != original_group:
                continue
            if not row.eligible:  # QOJ's explicit unofficial import can be excluded directly.
                resolved.append((row, False, row.name))
                continue
            raise VPError("An imported original team could not be matched to its official eligibility record.")
        name_key = identity(team["name"])
        if empty_duplicates[name_key] and not any(c.tries or c.pending or c.solved for c in row.cells.values()):
            empty_duplicates[name_key] -= 1
            continue
        if team["id"] in seen or not row.eligible and team["official"]:
            raise VPError("The original scoreboard has duplicate or inconsistent team eligibility records.")
        seen.add(team["id"])
        resolved.append((row, team["official"], team["name"]))
    if not all(t["id"] in seen for t in teams if t["official"]):
        raise VPError("The original scoreboard is missing a formally participating team.")
    for row, eligible, name in resolved:
        row.eligible = eligible
        row.name = name
    rows[:] = [row for row, _, _ in resolved]
    contest.extra["original_eligibility"] = metadata
    if metadata.get("ranking_group_label"):
        contest.extra["ranking_group_label"] = metadata["ranking_group_label"]
    write_json(cache_path("eligibility", contest.url), metadata)
    medals = metadata.get("medals")
    if isinstance(medals, dict) and all(isinstance(medals.get(k), int) and medals[k] >= 0 for k in ("gold", "silver", "bronze")):
        source = metadata["source"] if metadata.get("source_format") == "srk" else metadata["source"] + "/config.json"
        contest.medals = Medals(medals["gold"], medals["silver"], medals["bronze"], source)
    elif metadata.get("medal_rule") == "ccpc" and contest.medals is None:
        # Final-only imports may not have a replay. Count participating official
        # teams, including teams with only unsuccessful attempts.
        count = sum(row.eligible and any(c.tries or c.solved for c in row.cells.values()) for row in rows)
        if count:
            contest.medals = _ccpc_medals(count, metadata["source"])


def cache_path(kind: str, source: str) -> Path:
    root = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "vp" / "originals"
    return root / (kind + "-" + hashlib.sha256(source.encode()).hexdigest()[:24] + ".json")


def archive_submissions(runs: list, metadata: dict, contest: Contest) -> list[Submission]:
    """Read current millisecond runs or the legacy anonymous event list in seconds."""
    if not isinstance(runs, list):
        raise VPError("The original archive did not provide a submission event list.")
    teams = {str(t["id"]) for t in metadata["teams"]}
    problems = metadata.get("problem_ids") or {str(i): label for i, label in enumerate(metadata["problems"])}
    result = []
    seen = set()
    # Some millisecond exports also omit IDs. Row order distinguishes even
    # identical attempts without conflating the format with the old seconds feed.
    anonymous = bool(runs) and all(
        isinstance(r, dict) and "id" not in r and "submission_id" not in r for r in runs)
    legacy = anonymous and metadata.get("legacy_team_flags") and all(
        r.get("status") in ("ACCEPTED", "REJECTED") for r in runs)
    minute_precision = legacy and all(type(r.get("timestamp")) is int and r["timestamp"] % 60 == 0 for r in runs)
    try:
        for index, run in enumerate(runs, 1):
            team = str(run["team_id"])
            # Some exports include organizer/judge-account submissions. The
            # original roster defines participants; full scoreboard validation
            # still requires every participant's scoring events to agree.
            if team not in teams:
                continue
            sid = str(index if anonymous else run.get("submission_id", run.get("id", "")))
            problem = problems[str(run["problem_id"])]
            at = float(run["timestamp"]) if legacy else float(run["timestamp"]) / 1000
            if anonymous and not legacy and at == contest.rules.duration:
                # The closing instant is outside the scoring window. The full
                # replay must still reproduce the published final standings.
                continue
            if minute_precision:
                # The published minute has no seconds. Release it at the end of
                # that minute unless an exact original timestamp is verified.
                at = min(at + 59.999, contest.rules.duration - 0.001) if 0 <= at < contest.rules.duration else at
            if (not sid or (team, sid) in seen or problem not in contest.problems
                    or not math.isfinite(at) or not 0 <= at < contest.rules.duration):
                raise ValueError("invalid event identity or time")
            status = "WRONG-ANSWER" if legacy and run["status"] == "REJECTED" else verdict(run["status"])
            if status in ("PENDING", "TOO-LATE"):
                raise ValueError("the original events are not final")
            seen.add((team, sid))
            result.append(Submission(sid, team, problem, at, status))
    except (KeyError, TypeError, ValueError, VPError):
        raise VPError("The original submission events contain unsupported identities, timestamps or verdicts.") from None
    return result


def load_archive_submissions(contest: Contest, metadata: dict, *, web=None) -> list[Submission]:
    source = metadata["source"] if metadata.get("source_format") == "srk" else metadata["source"] + "/run.json"
    path = cache_path("runs", source)
    cached = read_json(path)
    if cached and cached.get("source") == source:
        runs = cached.get("runs")
    elif metadata.get("source_format") == "srk":
        from . import srk
        cached_srk = read_json(cache_path("srk", source))
        data = cached_srk.get("ranklist") if cached_srk.get("source") == source else None
        if data is None:
            with (nullcontext(web) if web is not None else requests.Session()) as public:
                data = archive_json(public, source)
        return srk.submissions(data, metadata, contest)
    else:
        try:
            # These requests intentionally carry no judge session or API key.
            with (nullcontext(web) if web is not None else requests.Session()) as web:
                runs = archive_json(web, source)
        except (requests.RequestException, ValueError, VPError):
            raise VPError("Original submission events unavailable; only the final scoreboard can be shown.") from None
    return archive_submissions(runs, metadata, contest)


def cache_archive_submissions(metadata: dict, submissions: list[Submission]) -> None:
    problems = metadata.get("problem_ids") or {str(i): label for i, label in enumerate(metadata["problems"])}
    ids = {label: pid for pid, label in problems.items()}
    source = metadata["source"] if metadata.get("source_format") == "srk" else metadata["source"] + "/run.json"
    write_json(cache_path("runs", source), {"source": source, "runs": [
        {"id": s.id, "team_id": s.team, "problem_id": ids[s.problem],
         "timestamp": s.time * 1000, "status": s.verdict} for s in submissions]})


def _original_run_times(web, contest: Contest, events: list[Submission]) -> list[Submission]:
    # Last publisher snapshot before origin-data was removed in board-data#44.
    archive = "c0bc71b07839670c61dfbfb7e7758f205dea1aa1"
    path = archive_path(contest)
    if not path:
        return events
    url = f"https://raw.githubusercontent.com/xcpcio/board-data/{archive}/origin-{path}/raw/runs.js"
    try:
        response = web.get(url, timeout=(5, 12))
        response.raise_for_status()
        literal = re.fullmatch(r"\s*var\s+runs\s*=\s*\[(.*)\]\s*;\s*", response.text, re.S)
        if literal is None:
            return events
        rows = json.loads("[" + literal[1].rstrip().removesuffix(",") + "]")
        exact = []
        for event, (team, problem, millis, result) in zip(events, rows, strict=True):
            at = millis / 1000
            if (not 0 <= at < contest.rules.duration or not math.isfinite(at)
                    or (str(team), problem, int(at // 60), {"AC": "CORRECT", "NO": "WRONG-ANSWER"}[result])
                    != (event.team, event.problem, int(event.time // 60), event.verdict)):
                return events
            exact.append(replace(event, time=at))
        return exact
    except (requests.RequestException, KeyError, TypeError, ValueError, OverflowError):
        return events


def legacy_regional_replay(web, contest: Contest, metadata: dict):
    from . import srk
    source = srk.source_url(contest)
    if not source:
        raise VPError("The original region has no supported published final standings.")
    path = cache_path("srk", source)
    cached = read_json(path)
    data = cached.get("ranklist") if cached.get("source") == source else None
    if data is None:
        data = archive_json(web, source)
    final = srk.xcpcio_final_rows(data, metadata, contest)
    events = load_archive_submissions(contest, metadata, web=web)
    if events and all(round(e.time * 1000) % 60000 == 59999 for e in events):
        events = _original_run_times(web, contest, events)
    replay = OriginalReplay(contest, metadata["teams"], events, final)
    classify(final, contest, metadata)
    cache_archive_submissions(metadata, events)
    if not cached:
        write_json(path, {"source": source, "ranklist": data})
    return replay


class OriginalReplay:
    """An event timeline accepted only when every final scoring cell agrees."""

    def __init__(self, contest: Contest, teams: list[dict], submissions: list[Submission], expected: list[TeamScore]):
        self._initialize(contest, teams, submissions)
        final = self._rows(contest, contest.rules.duration, released=True)
        lookup = {identity(row.name): row for row in final}
        if len(lookup) != len(final) or len(final) != len(expected):
            raise VPError("The original timeline and scoreboard have different teams.")
        for row in expected:
            actual = lookup.get(identity(row.name))
            if (actual is None or actual.eligible != row.eligible or actual.rank_key != row.rank_key
                    or any(actual.cells[p] != row.cells[p] for p in self.problems)):
                raise VPError("Original submission events do not reproduce the judge's final scoreboard; live ranking is unavailable.")

    @classmethod
    def from_provincial_archive(cls, contest: Contest, metadata: dict, submissions: list[Submission]):
        """Use the original publisher when QOJ has no imported original teams."""
        title = provincial_name(metadata.get("original_title", ""))
        source_parts = provincial_parts(title) if title else None
        target = provincial_parts(contest.name)
        sources = {"https://raw.githubusercontent.com/xcpcio/board-data/main/" + path for path in archive_paths(contest)}
        if (not target or not source_parts or source_parts[0] != target[0] or source_parts[2] != target[2]
                or target[1] is not None and source_parts[1] != target[1]
                or metadata.get("source") not in sources or metadata.get("version") != 1
                or metadata.get("contest_name") != contest.name or metadata.get("duration") != contest.rules.duration
                or metadata.get("penalty_minutes") != contest.rules.penalty_minutes
                or metadata.get("problems") != list(contest.problems)
                or metadata.get("ranking_group") != ranking_group(contest, metadata)):
            raise VPError("The original provincial archive identity, source, rules or ranking group does not match.")
        teams = metadata.get("teams", [])
        eligibility_lookup(teams)
        if not teams or not all(type(team.get("official")) is bool for team in teams):
            raise VPError("The original provincial archive lacks explicit team eligibility.")
        replay = cls.__new__(cls)
        replay._initialize(contest, teams, submissions)
        replay.source_message = "Original XCPCIO submissions replayed at VP time"
        return replay

    def _initialize(self, contest: Contest, teams: list[dict], submissions: list[Submission]):
        self.problems = list(contest.problems)
        self.duration = contest.rules.duration
        self.teams = teams
        self.events = {str(t["id"]): [] for t in teams}
        if len(self.events) != len(teams) or "me" in self.events:
            raise VPError("The original timeline has duplicate team identities.")
        seen = set()
        for event in submissions:
            key = event.team, event.id
            if (event.team not in self.events or event.problem not in self.problems or key in seen
                    or not math.isfinite(event.time) or not 0 <= event.time < contest.rules.duration
                    or event.verdict in ("PENDING", "TOO-LATE")):
                raise VPError("The original timeline has unsupported or incomplete submission events.")
            seen.add(key)
            self.events[event.team].append(event)
        self._cache_key = None
        self._cache = None

    def _rows(self, contest: Contest, elapsed: float, *, released: bool) -> list[TeamScore]:
        result = []
        for team in self.teams:
            row = score_submissions(self.events[str(team["id"])], self.problems,
                                    replace(contest.rules, duration=self.duration), elapsed,
                                    public=True, released=released, team_id=str(team["id"]), name=team["name"])
            row.eligible = team["official"]
            result.append(row)
        return result

    def at(self, contest: Contest, elapsed: float, *, released: bool = False) -> Reference:
        # Once the native VP has ended and its standings are released, compare
        # with the complete original, including any onsite extension.
        at = self.duration if released and elapsed >= contest.rules.duration else min(elapsed, contest.rules.duration)
        frozen = contest.rules.frozen(elapsed, released)
        if contest.rules.problem_reveal_count and frozen:
            # Reveal every label at the freeze, but never reveal later attempts.
            at = math.nextafter(float(contest.rules.freeze_at), -math.inf)
        key = (at if contest.rules.problem_reveal_count and frozen else int(at)), frozen, released
        if key != self._cache_key:
            if at == self.duration and not frozen:
                metadata = contest.extra.get("original_eligibility", {})
                if (metadata.get("medal_rule") == "ccpc" and not metadata.get("medals")
                        and (contest.medals is None or contest.medals.source == metadata["source"] + "/config.json")):
                    # The validated timeline also includes compile-only teams,
                    # whose submissions do not appear in scored cells.
                    count = sum(t["official"] and bool(self.events[str(t["id"])]) for t in self.teams)
                    if count:
                        contest.medals = _ccpc_medals(count, metadata["source"])
            self._cache = Reference(self._rows(contest, key[0], released=released),
                                    complete=True, statistics_complete=True, released=released,
                                    message="Scoreboard frozen" if key[1] else getattr(self, "source_message", "Original submissions replayed at VP time"), replay=self)
            self._cache_key = key
        return self._cache
