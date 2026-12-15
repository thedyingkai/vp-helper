from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
import getpass
import math
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time

from rich.console import Console
from rich.table import Table
from rich import box

from .models import Contest, Reference, Submission, VPError
from .browser_login import browser_fields, is_ucup_team, refresh_browser_account, resolve_qoj_account
from .history_lines import enrich_history
from .parsing import UCUP_HOST, contest_url, contest_id_url
from .qoj import QOJ, QOJStartPending
from .receipts import ReceiptReader
from .scoring import medal_lines, rank_of, rank_label, prize_of, recent_submissions, revealed_problems, score_submissions, statistics, submission_history
from .storage import config_directory, desktop, file_lock, read_history, read_json, state_directory, update_history, write_json
from .tui import display, TerminalDashboard

console = Console()


def adapter(url: str, config: dict):
    platform, _, canonical = contest_url(url)
    if platform == "ucup":
        from .ucup import UCup
        return UCup(canonical, config.get("ucup", {}))
    if platform == "qoj":
        return QOJ(canonical, config.get("qoj", {}))
    from .gym import Gym
    return Gym(canonical, config.get(platform, config.get("gym", {})))


def load_account(platform: str, *, discover_qoj: bool = False) -> dict:
    path = config_directory() / "config.json"
    config = read_json(path)
    key = "gym" if platform == "cf" and "cf" not in config else platform
    account = config.setdefault(key, {})
    before = dict(account)
    diagnostics: list[str] = []
    if discover_qoj:
        if account.get("cookie_source") == "manual" and not account.get("cookie") and sys.stdin.isatty():
            account["cookie"] = getpass.getpass("QOJ login Cookie: ").strip()
        if not resolve_qoj_account(account, diagnostics):
            details = "\n".join("  - " + reason for reason in dict.fromkeys(diagnostics))
            hint = ("Update qoj.cookie in ~/.config/vp/config.json."
                    if account.get("cookie_source") == "manual" else "Sign in to QOJ in Firefox.")
            raise VPError("Could not identify the signed-in QOJ account. " + hint
                          + ("\n" + details if details else ""))
    else:
        refresh_browser_account(platform, account, diagnostics=diagnostics)
    if account != before:
        write_json(path, config)
    if not account.get("cookie") and account.get("cookie_source") != "manual":
        site = {"qoj": "QOJ", "ucup": "the Universal Cup team account"}.get(platform, "Codeforces")
        details = "\n".join("  - " + reason for reason in dict.fromkeys(diagnostics))
        message = f"Could not import a verified Firefox login for {site}."
        if details:
            message += "\n" + details
        if platform == "ucup":
            message += f"\nSign in with your team account at https://{UCUP_HOST}/login."
        raise VPError(message + "\nUse the Firefox profile where you are logged in. "
                      f"If it is outside the detected directories, set {key}.firefox_profile in {path} "
                      "to the Profile Directory shown at about:support, then run the same vp command again.")
    required = ("handle", "cookie") if platform in ("qoj", "ucup") else ("handle", "cookie", "api_key", "api_secret")
    missing = [key for key in required if not account.get(key)]
    if missing and not sys.stdin.isatty():
        raise VPError(f"Missing {platform} account fields {', '.join(missing)} in {path}")
    if missing:
        console.print(f"First use: configure the existing {platform} login session.", markup=False)
        labels = {"handle": "Account handle", "cookie": "Browser login Cookie (copy the Cookie value only)", "api_key": "Codeforces API key", "api_secret": "Codeforces API secret"}
        for key in missing:
            value = input(labels[key] + ": ").strip() if key == "handle" else getpass.getpass(labels[key] + ": ").strip()
            if not value:
                raise VPError("An account field was empty; no native VP was started.")
            account[key] = value
        write_json(path, config)
    if platform == "ucup" and not is_ucup_team(account["handle"]):
        raise VPError(f"UCup requires the issued team account. Sign in at https://{UCUP_HOST}/login.")
    return config


def history() -> None:
    rows = enrich_history(read_history(desktop() / "vp_history.csv"), state_directory())
    table = Table(box=box.SIMPLE, header_style="bold")
    columns = ("start_time", "contest", "solved", "penalty", "rank", "prize", "gold_line", "silver_line", "bronze_line")
    for key in columns:
        table.add_column(key.removesuffix("_line"))
    for row in sorted(rows, key=lambda r: r["start_time"], reverse=True):
        values = []
        for key in columns:
            value = row.get(key) or "—"
            if key.endswith("_line"):
                value = value.replace(" (", "\n(")
            values.append(value)
        table.add_row(*values)
    console.print(table)
    if rows:
        console.print("Medal lines: solved/penalty, then rank limit. Original official final standings; — = unavailable.", markup=False)


def configure_submit(api, contest: Contest, directory: Path) -> None:
    script = api.account.get("submit_script") or shutil.which("submit")
    selected = state_directory() / "submit"
    bundled = bool(script and Path(script).is_symlink() and Path(os.readlink(script)) == selected)
    if not script or not Path(script).is_file() or not os.access(script, os.X_OK):
        raise VPError("The existing submit script is not installed; configure its path in ~/.config/vp/config.json.")
    qoj_style = contest.platform in ("qoj", "ucup")
    if qoj_style:
        ids = [int(value) for value in contest.problems.values()]
        if not bundled and ids != list(range(ids[0], ids[0] + len(ids))):
            raise VPError("This QOJ contest has nonconsecutive problem IDs. Use the installed submit script with problem_ids support.")
        write_json(directory / "contest.json", {**api.submit_configuration(contest), **browser_fields(api.account)})
    elif bundled:
        write_json(directory / "contest.json", {"name": contest.name, "platform": "gym",
                   "contest_id": int(contest.contest_id), "handle": api.handle,
                   "cookie": api.account["cookie"],
                   "user_agent": api.web.session.headers["User-Agent"], **browser_fields(api.account)})
    else:
        # ehnryx/cf_submit reads a plain contestid beside cf.py, not JSON.
        location = Path(api.account.get("cf_submit_directory") or Path(script).resolve().parent)
        if (location / "cf.py").is_file() or (location / "cf_login.py").is_file():
            (location / "contestid").write_text(contest.contest_id, encoding="utf8")
        elif api.account.get("submit_config_format") == "contest.json":
            write_json(directory / "contest.json", {"name": contest.name, "platform": "gym",
                        "base_url": contest.url, "contest_id": int(contest.contest_id),
                        "problems": "".join(contest.problems), "cookie": api.account["cookie"],
                        "user_agent": api.web.session.headers["User-Agent"], **browser_fields(api.account)})
        else:
            raise VPError("The Gym submit script's configuration format must be connected before a native VP is started.")
    if bundled:
        tool = Path("/opt/vp-helper/current/third_party") / ("qoj" if qoj_style else "cf_submit") / "submit"
        if not tool.is_file() or not os.access(tool, os.X_OK):
            raise VPError(f"The bundled {contest.platform} submit script is missing; reinstall vp.")
        temporary = selected.with_name("submit.new")
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(tool)
        os.replace(temporary, selected)


def bind_submit_context(directory: Path, state_path: Path, state: dict) -> None:
    path = directory / "contest.json"
    if not path.is_file():
        return
    config = read_json(path)
    config.setdefault("handle", state["handle"])
    config["vp_context"] = {"state_path": str(state_path), "start_time": state["start_time"],
                            "url": state["url"], "handle": state["handle"]}
    write_json(path, config)


def tmux_exists(name: str) -> bool:
    return subprocess.run(["tmux", "has-session", "-t", name], capture_output=True).returncode == 0


def attach(name: str) -> None:
    command = ["tmux", "switch-client" if os.environ.get("TMUX") else "attach-session", "-t", name]
    subprocess.run(command, check=True)


def launch(state_path: Path, state: dict) -> None:
    name = state["tmux_session"]
    directory = state["directory"]
    monitor = shlex.join([sys.executable, "-m", "vp_helper.cli", "_monitor", str(state_path)])
    # A percentage split (-p) cannot be resolved on a session that has no client
    # yet: tmux aborts with "size missing".  Give the session the real terminal
    # geometry and split by an absolute number of lines instead.
    try:
        columns, rows = os.get_terminal_size()
    except OSError:
        columns, rows = 80, 24
    shell_rows = max(4, rows * 3 // 10)
    subprocess.run(["tmux", "new-session", "-d", "-s", name,
                    "-x", str(columns), "-y", str(rows), "-c", directory, monitor], check=True)
    try:
        subprocess.run(["tmux", "set-option", "-t", name, "remain-on-exit", "on"], check=True)
        subprocess.run(["tmux", "set-option", "-t", name, "mouse", "on"], check=True)
        shell = os.environ.get("SHELL", "/bin/bash")
        subprocess.run(["tmux", "split-window", "-v", "-l", str(shell_rows), "-t", name,
                        "-c", directory, "exec " + shlex.quote(shell)], check=True)
        subprocess.run(["tmux", "select-pane", "-t", name + ":0.1"], check=True)
    except subprocess.CalledProcessError:
        # Preserve the monitor/session if only the shell pane failed to start.
        raise VPError(f"VP monitoring started in tmux session {name}; the shell pane failed to start.") from None
    attach(name)


def wait_for_qoj_start(api: QOJ, contest: Contest) -> float:
    console.print(f"Checking QOJ for {api.handle}'s VP. If Start is still shown, click it at {api.url}", markup=False)
    console.print("Waiting up to 3 minutes. Ctrl+C stops the local check.", markup=False)
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        started = api.resume_pending_start(contest)
        if started is not None:
            return started
        time.sleep(3)
    raise VPError(f"QOJ has not confirmed {api.handle}'s start. Check {api.url}/registrants.")


def prepare_start(url: str) -> tuple[Path, dict]:
    if sys.platform != "linux":
        raise VPError("vp is supported on Ubuntu only.")
    if not sys.stdin.isatty():
        raise VPError("Run vp in an interactive Ubuntu terminal.")
    if shutil.which("tmux") is None:
        raise VPError("tmux is missing; run the installer.")
    platform, _, canonical = contest_url(url)
    official = platform == "ucup"
    state_root = state_directory()
    state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    pointer = state_root / ("current-ucup.json" if official else "current.json")
    with file_lock(state_root / "start.lock"):
        api = None
        current = read_json(pointer)
        if current:
            old = read_json(Path(current["state_path"]))
            running = (old.get("status") not in ("complete", "stopped") and time.time() < old.get("start_time", 0)
                       + old.get("contest", {}).get("rules", {}).get("duration", 0))
            # A reboot removes tmux sessions, but an ongoing VP can still be
            # resumed from its saved state; start() recreates the missing session.
            saved_url = old.get("url")
            if saved_url and old.get("contest", {}).get("platform") == "qoj":
                saved_url = contest_url(saved_url, for_vp=True)[2]
            if saved_url == canonical and old.get("status") != "stopped" and (running or tmux_exists(old.get("tmux_session", ""))):
                # A resumed session still needs a usable local submission file;
                # refreshing it never starts or resets the native participation.
                config = load_account(platform, discover_qoj=True) if platform == "qoj" else load_account(platform)
                api = adapter(canonical, config)
                if api.handle == old.get("handle"):
                    directory = Path(old["directory"])
                    directory.mkdir(parents=True, exist_ok=True)
                    configure_submit(api, Contest.from_dict(old["contest"]), directory)
                    bind_submit_context(directory, Path(current["state_path"]), old)
                    return Path(current["state_path"]), old
                if running or platform != "qoj":
                    raise VPError(f"This session belongs to {old.get('handle')}. The signed-in account is {api.handle}.")
            if running:
                name = "An official UCup session" if official else "A native VP"
                raise VPError(f"{name} is already running at {old.get('url')}. Open that contest's URL to resume it.")
        if api is None:
            config = load_account(platform, discover_qoj=True) if platform == "qoj" else load_account(platform)
            api = adapter(canonical, config)
        if platform == "qoj":
            console.print(f"QOJ account: {api.handle}", markup=False)
        console.print("Reading contest information…", markup=False)
        contest = api.prepare()
        root = desktop()
        root.mkdir(parents=True, exist_ok=True)
        contest.directory_name = " ".join(contest.directory_name.split())
        directory = root / contest.directory_name
        directory.mkdir(exist_ok=True)
        configure_submit(api, contest, directory)
        for name, pdf in contest.pdfs.items():
            console.print("Downloading " + name, markup=False)
            api.web.pdf(pdf, directory / name)
        message = "Using the registered UCup contest window…" if official else "Starting and verifying native virtual participation…"
        console.print(message, markup=False)
        try:
            started = api.start(contest)
        except QOJStartPending:
            started = wait_for_qoj_start(api, contest)
        prefix = "ucup" if official else "vp-" + platform
        name = f"{prefix}-{contest.contest_id}-{int(started)}"
        path = state_root / (name + ".json")
        saved = read_json(path)
        state = {"contest": contest.to_dict(), "url": canonical, "start_time": started,
                 "handle": api.handle,
                 "directory": str(directory), "tmux_session": name, "status": "running",
                 "submissions": saved.get("submissions", []), "recent": saved.get("recent", [])}
        if not official:
            state["history_path"] = str(root / "vp_history.csv")
        write_json(path, state)
        bind_submit_context(directory, path, state)
        write_json(pointer, {"state_path": str(path)})
        console.print("Prepared " + str(directory), markup=False)
        return path, state


def start(url: str) -> None:
    # Release the cross-shell preparation lock before entering an attached TUI.
    path, state = prepare_start(url)
    bind_submit_context(Path(state["directory"]), path, state)
    if tmux_exists(state["tmux_session"]):
        pane = state["tmux_session"] + ":0.0"
        dead = subprocess.run(["tmux", "display-message", "-p", "-t", pane, "#{pane_dead}"],
                              check=True, capture_output=True, text=True).stdout.strip()
        if dead == "1":
            command = shlex.join([sys.executable, "-m", "vp_helper.cli", "_monitor", str(path)])
            subprocess.run(["tmux", "respawn-pane", "-t", pane, "-c", state["directory"], command], check=True)
        subprocess.run(["tmux", "set-option", "-t", state["tmux_session"], "mouse", "on"], check=True)
        attach(state["tmux_session"])
    else:
        launch(path, state)


def poll(api, contest: Contest, elapsed: float, refresh_reference: bool = False):
    """Keep slow requests outside the terminal's input and redraw loop."""
    try:
        result = api.reference(contest, elapsed) if refresh_reference else api.submissions(contest)
        message = getattr(api, "submission_message", "") if not refresh_reference else ""
        return result, message if isinstance(message, str) else ""
    except VPError as exc:
        return None, str(exc)


def monitor(path: Path) -> None:
    # An existing tmux server may pass the dimensions of an earlier shell.
    # ncurses treats these as overrides even after the pane is resized.
    os.environ.pop("LINES", None)
    os.environ.pop("COLUMNS", None)
    # tmux's default "screen" terminfo only exposes eight colors. Its terminal
    # supports the 256-color palette needed for orange and purple practice rows.
    if os.environ.get("TMUX") and os.environ.get("TERM") in ("screen", "tmux"):
        os.environ["TERM"] = "screen-256color"
    with file_lock(path.with_suffix(".monitor.lock"), nonblocking=True):
        state = read_json(path)
        contest = Contest.from_dict(state["contest"])
        official = contest.platform == "ucup"
        if not official and contest.extra.get("ucup") and contest.extra.get("ranking_group_label") == "All teams":
            contest.extra.pop("ranking_group_label")
        config = read_json(config_directory() / "config.json")
        judge_url = contest_url(contest.url, for_vp=contest.platform == "qoj")[2]
        api = adapter(judge_url, config)
        if state.get("handle") and api.handle != state["handle"]:
            raise VPError("The configured account changed; restore this VP's account before resuming it.")
        api.start_time = state["start_time"]
        reference_api = adapter(judge_url, config)
        reference_api.start_time = state["start_time"]
        submissions = {x["id"]: Submission(**x) for x in state.get("submissions", [])}
        final_score_key = (score_submissions(list(submissions.values()), list(contest.problems),
                                           contest.rules, contest.rules.duration).rank_key
                           if state.get("status") == "complete" else None)
        if hasattr(api, "seed_submissions"):
            api.seed_submissions(list(submissions.values()))
        receipts = ReceiptReader(path, state)
        reference = Reference()
        last_poll = 0.0
        next_poll = next_reference = 0.0
        backoff = 5.0
        submission_error = reference_error = ""
        have_polled = False
        future = reference_future = None
        next_render = 0.0
        with ThreadPoolExecutor(max_workers=2) as network, TerminalDashboard() as view:
            while view.input():
                elapsed = time.time() - state["start_time"]
                now = time.monotonic()
                fresh_submissions = False
                for receipt in receipts.read():
                    if receipt.id not in submissions:
                        submissions[receipt.id] = receipt
                        fresh_submissions = True
                        next_poll = 0.0
                if future is not None and future.done():
                    incoming, error = future.result()
                    future = None
                    if incoming is not None:
                        fresh_submissions = True
                        have_polled = True
                        for submission in incoming:
                            submissions[submission.id] = submission
                        last_poll = now
                    submission_error = error
                    pending = any(s.verdict == "PENDING" for s in submissions.values())
                    backoff = min(60.0, max(5.0, backoff * 2)) if error and incoming is None else 2.0 if pending else 5.0
                    next_poll = now + backoff
                if reference_future is not None and reference_future.done():
                    refreshed, reference_error = reference_future.result()
                    reference_future = None
                    if refreshed is not None:
                        reference = refreshed
                    next_reference = now + 30
                if future is None and now >= next_poll:
                    future = network.submit(poll, api, contest, elapsed)
                if reference_future is None and now >= next_reference:
                    reference_future = network.submit(poll, reference_api, contest, elapsed, True)
                current_reference = (reference.replay.at(contest, elapsed, released=reference.released)
                                     if reference.replay is not None else reference)
                frozen = contest.rules.frozen(elapsed, current_reference.released)
                # Rebuild from canonical submissions, including when resuming old
                # state or offline. Discovery order is not submission chronology.
                recent = recent_submissions(list(submissions.values()), list(contest.problems), contest.rules, elapsed)
                records = submission_history(list(submissions.values()), list(contest.problems), contest.rules, elapsed)
                private = score_submissions(list(submissions.values()), list(contest.problems), contest.rules,
                                            elapsed, name=api.handle)
                public_elapsed = (math.nextafter(float(contest.rules.freeze_at), -math.inf)
                                  if contest.rules.problem_reveal_count and frozen else elapsed)
                public = score_submissions(list(submissions.values()), list(contest.problems), contest.rules,
                                           public_elapsed, public=True, released=current_reference.released, name=api.handle)
                all_final = all(s.verdict not in ("PENDING", "UNAVAILABLE") for s in submissions.values() if 0 <= s.time < contest.rules.duration)
                finalized = (elapsed >= contest.rules.duration and not frozen and current_reference.complete
                             and (not official or current_reference.released)
                             and api.submissions_complete and have_polled and all_final)
                ranking_rows = current_reference.rows
                if official:
                    ranked_self = next((row for row in ranking_rows if row.id == api.handle), None)
                    rank_hidden = False  # The server's public row already honors its freeze.
                    stats_rows = ranking_rows
                    stats_ready = current_reference.statistics_complete
                else:
                    ranked_self = private
                    rank_hidden = frozen
                    stats_rows = ranking_rows + [public]
                    stats_ready = current_reference.statistics_complete and public.results_complete
                rank_ready = current_reference.complete and ranked_self is not None and ranked_self.results_complete and not rank_hidden
                rank = str(rank_of(ranked_self, ranking_rows)) if rank_ready else "?" if rank_hidden else "—"
                shown_rank = rank_label(ranked_self, ranking_rows) if rank_ready else rank
                if official and current_reference.complete:
                    shown_rank += f" / {len(ranking_rows)}"
                prize = prize_of(private, current_reference.rows, contest.medals) if finalized and not official else ""
                stats = statistics(stats_rows, list(contest.problems)) if stats_ready else None
                shown_message = submission_error or reference_error or current_reference.message
                if finalized and current_reference.replay is not None and not submission_error and not reference_error:
                    shown_message = "Finished"
                elif not have_polled and not shown_message:
                    shown_message = "Connecting…"
                if finalized and not shown_message:
                    shown_message = "Finished"
                elif frozen and not shown_message:
                    shown_message = "Scoreboard frozen"
                if last_poll and now - last_poll > 15:
                    shown_message = "Results stale · " + shown_message
                if now >= next_render:
                    dashboard = display(contest, elapsed, private, shown_rank, prize, stats, records, shown_message)
                    dashboard.revealed = revealed_problems(contest, elapsed, current_reference)
                    view.update(dashboard)
                    next_render = now + 0.25
                if fresh_submissions:
                    preserve_final = (state.get("status") == "complete" and all_final
                                      and private.rank_key == final_score_key)
                    if finalized:
                        final_score_key = private.rank_key
                        state["medal_lines"] = medal_lines(current_reference.rows, contest.medals)
                    state.update(contest=contest.to_dict(), submissions=[asdict(x) for x in submissions.values()],
                                 recent=recent, submission_history=records, last_sync_time=time.time(),
                                 status="complete" if finalized or preserve_final else "running")
                    write_json(path, state)
                    row = {"start_time": datetime.fromtimestamp(state["start_time"], timezone.utc).isoformat(),
                           "contest": contest.name, "url": contest.url, "solved": private.solved,
                           "penalty": private.penalty if private.results_complete else "", "rank": rank if finalized else "", "prize": prize}
                    if state.get("history_path") and (finalized or not preserve_final):
                        update_history(Path(state["history_path"]), row)
                time.sleep(0.1)


def main(*, ucup_only: bool = False) -> None:
    args = sys.argv[1:]
    command = "ucup" if ucup_only else "vp"
    try:
        if ucup_only:
            if args in ([], ["-h"], ["--help"]):
                console.print("Usage: ucup ID\n       ucup https://contest.ucup.ac/contest/ID", markup=False)
                return
            if len(args) != 1:
                raise VPError("Use ucup ID or the contest.ucup.ac contest URL.")
            value = args[0]
            url = value if "://" in value else contest_id_url("ucup", value)
            if contest_url(url)[0] != "ucup":
                raise VPError("Use the official contest.ucup.ac contest URL.")
            start(url)
        elif args == ["history"]:
            history()
        elif len(args) == 2 and args[0] == "_monitor":
            monitor(Path(args[1]))
        elif len(args) == 2 and args[0] in ("cf", "qoj", "gym"):
            start(contest_id_url(*args))
        elif len(args) == 2 and args[0] == "ucup":
            raise VPError("Use ucup ID for official UCup participation. Use vp qoj ID for a QOJ VP.")
        elif len(args) == 1 and args[0] not in ("-h", "--help"):
            start(contest_url(args[0], for_vp=True)[2])
        elif args in ([], ["-h"], ["--help"]):
            console.print("Usage: vp cf ID\n       vp qoj ID\n       vp gym ID\n       vp CONTEST_URL\n       vp history\nOfficial Universal Cup: ucup ID", markup=False)
        else:
            raise VPError("Use vp cf ID, vp qoj ID, vp gym ID, vp history or ucup ID.")
    except (VPError, OSError, subprocess.CalledProcessError) as exc:
        console.print(command + ": " + str(exc), style="red", markup=False)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        raise SystemExit(130) from None


def ucup_main() -> None:
    main(ucup_only=True)


if __name__ == "__main__":
    main()
