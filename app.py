```python
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone

import requests
from flask import Flask, jsonify, render_template
from signalrcore.hub_connection_builder import HubConnectionBuilder
from fastf1.internals.f1account import get_token

app = Flask(__name__)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("f1-overlay")

F1_SIGNALR_URL = "wss://livetiming.formula1.com/signalrcore"
F1_NEGOTIATE_URL = "https://livetiming.formula1.com/signalrcore/negotiate"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36"
)

TOPICS = [
    "Heartbeat",
    "AudioStreams",
    "DriverList",
    "ExtrapolatedClock",
    "RaceControlMessages",
    "SessionInfo",
    "SessionStatus",
    "TeamRadio",
    "TimingAppData",
    "TimingStats",
    "TrackStatus",
    "WeatherData",
    "Position.z",
    "CarData.z",
    "ContentStreams",
    "SessionData",
    "TimingData",
    "TopThree",
    "RcmSeries",
    "LapCount",
]

TEAM_COLORS = {
    "McLaren": "#ff8000",
    "Ferrari": "#e8002d",
    "Red Bull": "#1e2a62",
    "Mercedes": "#00d2be",
    "Aston Martin": "#00665e",
    "Alpine": "#0093cc",
    "Williams": "#1868db",
    "Racing Bulls": "#6692ff",
    "Haas": "#b6babd",
    "Audi": "#bb0a30",
    "Cadillac": "#ececec",
}

DEFAULT_DRIVERS = [
    {"position": 1, "tla": "NOR", "team": "McLaren", "team_color": "#ff8000"},
    {"position": 2, "tla": "PIA", "team": "McLaren", "team_color": "#ff8000"},
    {"position": 3, "tla": "LEC", "team": "Ferrari", "team_color": "#e8002d"},
    {"position": 4, "tla": "HAM", "team": "Ferrari", "team_color": "#e8002d"},
    {"position": 5, "tla": "VER", "team": "Red Bull", "team_color": "#1e2a62"},
    {"position": 6, "tla": "HAD", "team": "Red Bull", "team_color": "#1e2a62"},
    {"position": 7, "tla": "RUS", "team": "Mercedes", "team_color": "#00d2be"},
    {"position": 8, "tla": "ANT", "team": "Mercedes", "team_color": "#00d2be"},
    {"position": 9, "tla": "ALO", "team": "Aston Martin", "team_color": "#00665e"},
    {"position": 10, "tla": "STR", "team": "Aston Martin", "team_color": "#00665e"},
    {"position": 11, "tla": "GAS", "team": "Alpine", "team_color": "#0093cc"},
    {"position": 12, "tla": "COL", "team": "Alpine", "team_color": "#0093cc"},
    {"position": 13, "tla": "ALB", "team": "Williams", "team_color": "#1868db"},
    {"position": 14, "tla": "SAI", "team": "Williams", "team_color": "#1868db"},
    {"position": 15, "tla": "LAW", "team": "Racing Bulls", "team_color": "#6692ff"},
    {"position": 16, "tla": "LIN", "team": "Racing Bulls", "team_color": "#6692ff"},
    {"position": 17, "tla": "CAM", "team": "Haas", "team_color": "#b6babd"},
    {"position": 18, "tla": "BEA", "team": "Haas", "team_color": "#b6babd"},
    {"position": 19, "tla": "HUL", "team": "Audi", "team_color": "#bb0a30"},
    {"position": 20, "tla": "BOR", "team": "Audi", "team_color": "#bb0a30"},
    {"position": 21, "tla": "PER", "team": "Cadillac", "team_color": "#ececec"},
    {"position": 22, "tla": "BOT", "team": "Cadillac", "team_color": "#ececec"},
]

state_lock = threading.RLock()
stop_event = threading.Event()
connection_thread_started = False

state = {
    "session": {
        "name": "NO SESSION",
        "status": "INACTIVE",
        "phase": "",
        "time_remaining": "",
        "current_lap": "",
        "total_laps": "",
    },
    "track": {
        "status": "GREEN",
        "label": "",
        "sector": "",
    },
    "drivers": {},
    "connected": False,
    "auth_ok": False,
    "last_update": 0,
    "last_error": "",
    "last_topics": [],
    "last_feed_shape": "",
    "subscription_snapshot_received": False,

    # État du chronomètre.
    "session_started": False,
    "session_has_started": False,
    "clock_anchor_seconds": None,
    "clock_anchor_time": None,
    "clock_frozen_seconds": None,
    "clock_source": "",

    # Diagnostic du flux ExtrapolatedClock.
    "extrapolated_clock_received": False,
    "extrapolated_clock_raw": {},
    "last_extrapolated_clock_update": 0,

    # Diagnostic des données de séance reçues depuis F1.
    "session_diagnostics": {
        "SessionInfo": None,
        "SessionData": None,
        "SessionStatus": None,
        "last_received": {},
    },
}


def unwrap_value(value):
    if isinstance(value, dict):
        return value.get("Value", value.get("value", ""))
    return value


def clean_gap(value):
    value = unwrap_value(value)

    if value is None:
        return ""

    return str(value).replace("+", "").strip()


def first_non_empty(*values):
    for value in values:
        cleaned = clean_gap(value)
        if cleaned:
            return cleaned
    return ""


def normalize_bool(value):
    value = unwrap_value(value)

    if isinstance(value, bool):
        return value

    if isinstance(value, (int, float)):
        return value != 0

    if value is None:
        return False

    return str(value).strip().lower() in (
        "true", "1", "yes", "y", "on"
    )


def status_indicates_retirement(value):
    """
    Reconnaît les codes et libellés de statut qui indiquent un abandon.

    Le flux peut transmettre un code court (A/B/D) ou un libellé
    textuel comme STOP, STOPPED ou RETIRED.
    """
    value = unwrap_value(value)

    if value is None or isinstance(value, (dict, list, tuple)):
        return False

    status = str(value).strip().upper()

    if not status:
        return False

    # Codes déjà pris en charge dans la version précédente.
    if status in ("A", "B", "D"):
        return True

    # Libellés explicites d'arrêt ou d'abandon.
    retirement_labels = {
        "STOP",
        "STOPPED",
        "RETIRED",
        "RETIRE",
        "ABANDON",
        "ABANDONED",
        "DNF",
        "DID NOT FINISH",
    }

    if status in retirement_labels:
        return True

    # Certains flux peuvent ajouter une précision après le statut.
    normalized = re.sub(r"[^A-Z]+", " ", status).strip()
    return any(
        token in normalized.split()
        for token in ("STOP", "STOPPED", "RETIRED", "ABANDON", "DNF")
    )


def parse_time_seconds(value):
    value = unwrap_value(value)

    if value is None or value == "":
        return None

    if isinstance(value, (int, float)):
        return max(0.0, float(value))

    text = str(value).strip()

    if not text:
        return None

    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return max(0.0, float(text))

    parts = text.split(":")

    try:
        numbers = [float(part) for part in parts]
    except (TypeError, ValueError):
        return None

    if len(numbers) == 2:
        minutes, seconds = numbers
        return max(0.0, minutes * 60 + seconds)

    if len(numbers) == 3:
        hours, minutes, seconds = numbers
        return max(0.0, hours * 3600 + minutes * 60 + seconds)

    return None


def calculate_gaps_to_fastest(drivers):
    """Calcule les écarts aux meilleurs tours pour les essais et qualifs."""
    timed_drivers = []

    for driver in drivers:
        best_time = driver.get("best_time", "")
        seconds = parse_time_seconds(best_time)

        if seconds is not None:
            timed_drivers.append((seconds, driver))

    if not timed_drivers:
        for driver in drivers:
            driver["gap_to_fastest"] = ""
        return

    fastest_seconds = min(seconds for seconds, _ in timed_drivers)

    for driver in drivers:
        driver_seconds = parse_time_seconds(
            driver.get("best_time", "")
        )

        if driver_seconds is None:
            driver["gap_to_fastest"] = ""
            continue

        difference = max(0.0, driver_seconds - fastest_seconds)
        driver["gap_to_fastest"] = f"{difference:.3f}"


def format_time_seconds(total_seconds):
    seconds = max(0, int(total_seconds))
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    remaining = seconds % 60

    if hours:
        return f"{hours:02d}:{minutes:02d}:{remaining:02d}"

    return f"{minutes:02d}:{remaining:02d}"


def default_session_duration(session_name, phase):
    name = str(session_name or "").upper()
    phase = str(phase or "").upper()

    if phase == "Q1" or name == "Q1":
        return 18 * 60

    if phase == "Q2" or name == "Q2":
        return 15 * 60

    if phase == "Q3" or name == "Q3":
        return 12 * 60

    if name in ("FP1", "FP2", "FP3"):
        return 60 * 60

    return None


def normalize_team(team_name, tla, team_colour=None):
    if team_colour:
        colour = str(team_colour)
        if not colour.startswith("#"):
            colour = f"#{colour}"
        return team_name or "F1", colour

    team_name = (team_name or "").strip()

    for known, colour in TEAM_COLORS.items():
        if known.lower() in team_name.lower():
            return known, colour

    return team_name or "F1", "#9aa0a6"


def apply_patch(target, patch):
    if not isinstance(patch, dict):
        return

    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            apply_patch(target[key], value)
        else:
            target[key] = value


def topic_lines(data):
    if isinstance(data, dict) and isinstance(data.get("Lines"), dict):
        return data["Lines"]
    return data


def get_stats_entry(stats):
    if isinstance(stats, list):
        entries = stats
    elif isinstance(stats, dict):
        if any(
            key in stats
            for key in (
                "TimeDiffToFastest",
                "TimeDifftoPositionAhead",
                "TimeDiffToPositionAhead",
            )
        ):
            entries = [stats]
        else:
            try:
                entries = [
                    stats[key]
                    for key in sorted(stats.keys(), key=lambda item: int(item))
                ]
            except (ValueError, TypeError):
                entries = list(stats.values())
    else:
        entries = []

    return next(
        (entry for entry in entries if isinstance(entry, dict)),
        {},
    )


def current_clock_remaining():
    anchor = state["clock_anchor_seconds"]
    anchor_time = state["clock_anchor_time"]

    if anchor is None:
        return None

    if not state["session_started"]:
        return state["clock_frozen_seconds"]

    if anchor_time is None:
        return anchor

    elapsed = max(0, time.time() - anchor_time)
    return anchor - elapsed


def set_clock_anchor(seconds, source, force=False):
    if seconds is None:
        return

    now = time.time()
    current = current_clock_remaining()

    if (
        not force
        and current is not None
        and abs(float(seconds) - current) < 1.5
    ):
        return

    state["clock_anchor_seconds"] = float(seconds)
    state["clock_anchor_time"] = now
    state["clock_frozen_seconds"] = float(seconds)
    state["clock_source"] = source


def update_driver_list(data):
    data = topic_lines(data)

    if not isinstance(data, dict):
        return

    for number, info in data.items():
        if not isinstance(info, dict):
            continue

        driver = state["drivers"].setdefault(str(number), {})

        tla = info.get("Tla") or info.get("TLA") or driver.get("tla", "")
        team_name = (
            info.get("TeamName")
            or info.get("Team")
            or driver.get("team", "")
        )

        team, colour = normalize_team(
            team_name,
            tla,
            info.get("TeamColour"),
        )

        first = info.get("FirstName", "")
        last = info.get("LastName", "")

        driver.update({
            "number": str(number),
            "tla": tla,
            "team": team,
            "team_color": colour,
            "full_name": f"{first} {last}".strip(),
        })


def update_timing_data(data):
    data = topic_lines(data)

    if not isinstance(data, dict):
        return

    for number, info in data.items():
        if not isinstance(info, dict):
            continue

        driver = state["drivers"].setdefault(str(number), {})
        apply_patch(driver, info)

        driver["best_time"] = unwrap_value(
            driver.get("BestLapTime", driver.get("best_time", ""))
        )

        driver["position"] = unwrap_value(
            driver.get("Position", driver.get("position", ""))
        )

        stats_entry = get_stats_entry(
            driver.get("Stats", info.get("Stats", {}))
        )

        # Le flux F1 peut fournir l'écart global et l'intervalle
        # sous forme de chaînes ou d'objets contenant {"Value": ...}.
        # On conserve les deux valeurs séparément.
        gap_to_leader = first_non_empty(
            driver.get("GapToLeader"),
            driver.get("gap_to_leader"),
            driver.get("TimeDiffToFastest"),
            stats_entry.get("TimeDiffToFastest"),
            driver.get("gap_to_fastest"),
        )

        interval_to_ahead = first_non_empty(
            driver.get("IntervalToPositionAhead"),
            driver.get("TimeDiffToPositionAhead"),
            driver.get("TimeDifftoPositionAhead"),
            driver.get("Interval"),
            driver.get("interval"),
            stats_entry.get("TimeDifftoPositionAhead"),
            stats_entry.get("TimeDiffToPositionAhead"),
        )

        driver["gap_to_fastest"] = gap_to_leader
        driver["interval"] = interval_to_ahead
        driver["gap"] = gap_to_leader

        # Détection d'un abandon depuis les différents signaux possibles.
        # Certains flux transmettent Retired=True, d'autres un statut
        # textuel tel que STOP / STOPPED / RETIRED.
        raw_status = driver.get(
            "Status",
            driver.get(
                "DriverStatus",
                driver.get("status", ""),
            ),
        )

        driver["status"] = unwrap_value(raw_status)

        explicit_retired = normalize_bool(
            driver.get("Retired", driver.get("retired", False))
        )

        driver["retired"] = (
            explicit_retired
            or status_indicates_retirement(raw_status)
        )

        # Le front-end détecte l'abandon par disparition du compteur
        # de tours. On vide donc lap lorsqu'un STOP/abandon est confirmé
        # en course ou en Sprint. En essais et qualifications, on conserve
        # le compteur afin de ne pas déclencher cette détection.
        driver["lap"] = unwrap_value(
            driver.get("NumberOfLaps", driver.get("lap", ""))
        )

        session_name = str(
            state.get("session", {}).get("name", "")
        ).strip().upper()

        is_race_session = session_name in ("RACE", "SPRINT")

        if driver["retired"] and is_race_session:
            driver["lap"] = ""

        in_pit = driver.get("InPit", driver.get("pit", False))
        driver["pit"] = normalize_bool(in_pit)


def parse_gap_seconds(value):
    value = clean_gap(value)

    if not value:
        return None

    if not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", value):
        return None

    try:
        return float(value)
    except ValueError:
        return None


def fill_missing_qualifying_intervals(drivers):
    ordered = sorted(
        drivers,
        key=lambda driver: driver.get("position", 999),
    )

    previous_gap = None

    for driver in ordered:
        current_gap = parse_gap_seconds(
            driver.get("gap_to_fastest", "")
        )

        if current_gap is None:
            previous_gap = None
            continue

        if driver.get("position") == 1:
            previous_gap = current_gap
            continue

        if not driver.get("interval") and previous_gap is not None:
            difference = current_gap - previous_gap

            if difference >= 0:
                driver["interval"] = f"{difference:.3f}"

        previous_gap = current_gap


def update_tyres(data):
    data = topic_lines(data)

    if not isinstance(data, dict):
        return

    for number, info in data.items():
        if not isinstance(info, dict):
            continue

        driver = state["drivers"].setdefault(str(number), {})
        stints = info.get("Stints", {})

        if isinstance(stints, dict) and stints:
            try:
                last_key = max(stints.keys(), key=lambda key: int(key))
            except (ValueError, TypeError):
                last_key = list(stints.keys())[-1]

            stint = stints.get(last_key, {})

        elif isinstance(stints, list) and stints:
            stint = stints[-1]

        else:
            stint = {}

        compound = (
            stint.get("Compound", "")
            if isinstance(stint, dict)
            else ""
        )

        if compound:
            driver["tyre"] = str(compound)[:1].upper()


def reset_session_timing():
    state["session_started"] = False
    state["session_has_started"] = False
    state["clock_anchor_seconds"] = None
    state["clock_anchor_time"] = None
    state["clock_frozen_seconds"] = None
    state["clock_source"] = ""

    state["extrapolated_clock_received"] = False
    state["extrapolated_clock_raw"] = {}
    state["last_extrapolated_clock_update"] = 0


def update_session_info(data):
    if not isinstance(data, dict):
        return

    session_name = data.get("Name") or data.get("Type") or ""

    name_map = {
        "Practice 1": "FP1",
        "Practice 2": "FP2",
        "Practice 3": "FP3",
        "Qualifying": "QUALI",
        "Qualifying 1": "Q1",
        "Qualifying 2": "Q2",
        "Qualifying 3": "Q3",
        "Sprint Qualifying": "SPRINT QUALI",
        "Sprint Shootout": "SPRINT SHOOTOUT",
        "Race": "RACE",
        "Sprint": "SPRINT",
    }

    if not session_name:
        return

    new_name = name_map.get(
        session_name,
        str(session_name).upper(),
    )

    if new_name != state["session"]["name"]:
        reset_session_timing()

        state["session"]["status"] = "INACTIVE"
        state["session"]["phase"] = ""
        state["session"]["time_remaining"] = ""
        state["session"]["current_lap"] = ""
        state["session"]["total_laps"] = ""

        timing_keys = (
            "Position", "position", "Stats", "BestLapTime", "best_time",
            "TimeDiffToFastest", "GapToLeader", "gap_to_fastest",
            "TimeDiffToPositionAhead", "TimeDifftoPositionAhead",
            "IntervalToPositionAhead", "Interval", "interval", "gap",
            "NumberOfLaps", "lap", "InPit", "pit", "KnockedOut",
            "Retired", "retired", "Status", "status", "tyre", "Stints",
        )

        for driver in state["drivers"].values():
            for key in timing_keys:
                driver.pop(key, None)

            driver.update({
                "gap_to_fastest": "",
                "interval": "",
                "gap": "",
                "lap": "",
                "pit": False,
                "tyre": "",
                "status": "",
                "retired": False,
                "KnockedOut": False,
            })

        state["track"] = {
            "status": "GREEN",
            "label": "",
            "sector": "",
        }

    state["session"]["name"] = new_name


def update_session_data(data):
    if not isinstance(data, dict):
        return

    status = data.get("Status")
    phase = data.get("Phase")
    remaining = unwrap_value(data.get("RemainingTime", ""))

    if status:
        state["session"]["status"] = str(status)

    if phase:
        old_phase = str(state["session"].get("phase", "")).upper()
        new_phase = str(phase).upper()
        state["session"]["phase"] = str(phase)

        if old_phase != new_phase and new_phase:
            phase_duration = default_session_duration(
                state["session"]["name"],
                new_phase,
            )

            if phase_duration is not None and state["session_started"]:
                set_clock_anchor(
                    phase_duration,
                    "phase_default",
                    force=True,
                )

    if remaining not in ("", None):
        state["session"]["time_remaining"] = str(remaining)
        seconds = parse_time_seconds(remaining)

        if seconds is not None and state["session_started"]:
            set_clock_anchor(seconds, "SessionData")


def update_extrapolated_clock(data):
    if isinstance(data, list):
        for item in data:
            update_extrapolated_clock(item)
        return

    if not isinstance(data, dict):
        return

    if isinstance(data.get("Value"), dict):
        data = data["Value"]

    state["extrapolated_clock_raw"] = data
    state["last_extrapolated_clock_update"] = time.time()

    extrapolating = data.get("Extrapolating")

    if isinstance(extrapolating, str):
        extrapolating = extrapolating.strip().lower() == "true"

    remaining = first_non_empty(
        data.get("Remaining"),
        data.get("RemainingTime"),
        data.get("TimeRemaining"),
    )

    seconds = parse_time_seconds(remaining)

    if seconds is not None:
        state["session"]["time_remaining"] = remaining

        if state["session_started"]:
            set_clock_anchor(
                seconds,
                "ExtrapolatedClock",
                force=False,
            )

    if extrapolating is True:
        state["extrapolated_clock_received"] = True


def update_lap_count(data):
    if not isinstance(data, dict):
        return

    current_lap = data.get("CurrentLap", "")
    total_laps = data.get("TotalLaps", "")

    if current_lap not in ("", None):
        state["session"]["current_lap"] = current_lap

    if total_laps not in ("", None):
        state["session"]["total_laps"] = total_laps


def update_track_status(data):
    if not isinstance(data, dict):
        return

    status = str(data.get("Status", "1"))
    message = str(data.get("Message", "") or "")

    mapping = {
        "1": ("GREEN", "", ""),
        "2": ("YELLOW", "YELLOW FLAG", ""),
        "4": ("YELLOW", "SAFETY CAR", ""),
        "5": ("RED", "RED FLAG", ""),
        "6": ("YELLOW", "VSC", ""),
        "7": ("YELLOW", "VSC ENDING", ""),
    }

    track_status, label, sector = mapping.get(
        status,
        ("GREEN", message.upper(), ""),
    )

    lowered = message.lower()

    if "sector 1" in lowered:
        sector = "SECTOR 1"
    elif "sector 2" in lowered:
        sector = "SECTOR 2"
    elif "sector 3" in lowered:
        sector = "SECTOR 3"

    state["track"] = {
        "status": track_status,
        "label": label,
        "sector": sector,
    }


def update_session_status(payload):
    if isinstance(payload, dict):
        status = payload.get("Status", "")
    else:
        status = payload

    if not status:
        return

    status_text = str(status).strip()
    status_upper = status_text.upper()

    was_started = state["session_started"]
    is_started = status_upper == "STARTED"

    state["session"]["status"] = status_text

    if is_started and not was_started:
        state["session_started"] = True
        state["session_has_started"] = True

        existing = parse_time_seconds(
            state["session"].get("time_remaining", "")
        )

        if existing is not None:
            set_clock_anchor(existing, "SessionData", force=True)
        else:
            fallback = default_session_duration(
                state["session"]["name"],
                state["session"].get("phase", ""),
            )

            if fallback is not None:
                set_clock_anchor(
                    fallback,
                    "default_duration",
                    force=True,
                )

    elif not is_started and was_started:
        remaining = current_clock_remaining()

        if remaining is not None:
            state["clock_frozen_seconds"] = remaining

        state["session_started"] = False


def handle_topic(topic, payload):
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return

    # On conserve les payloads bruts des topics utiles au diagnostic
    # de la séance actuelle et de la prochaine séance.
    if topic in ("SessionInfo", "SessionData", "SessionStatus"):
        state["session_diagnostics"][topic] = payload
        state["session_diagnostics"]["last_received"][topic] = time.time()

    if topic == "DriverList":
        update_driver_list(payload)

    elif topic == "TimingData":
        update_timing_data(payload)

    elif topic == "TimingAppData":
        update_tyres(payload)

    elif topic == "SessionInfo":
        update_session_info(payload)

    elif topic == "SessionData":
        update_session_data(payload)

    elif topic == "ExtrapolatedClock":
        update_extrapolated_clock(payload)

    elif topic == "SessionStatus":
        update_session_status(payload)

    elif topic == "TrackStatus":
        update_track_status(payload)

    elif topic == "LapCount":
        update_lap_count(payload)

    if topic not in state["last_topics"]:
        state["last_topics"].append(topic)

        if len(state["last_topics"]) > 30:
            state["last_topics"].pop(0)

    state["last_update"] = time.time()


def extract_feed_entries(message):
    if isinstance(message, str):
        try:
            message = json.loads(message)
        except json.JSONDecodeError:
            return []

    if isinstance(message, dict):
        arguments = message.get("A")

        if isinstance(arguments, list):
            if len(arguments) >= 2 and isinstance(arguments[0], str):
                return [arguments]

            entries = []

            for argument in arguments:
                entries.extend(extract_feed_entries(argument))

            return entries

        topic = message.get("topic") or message.get("Category")

        if isinstance(topic, str):
            payload = message.get(
                "data",
                message.get("Message"),
            )
            return [[topic, payload]]

        return []

    if isinstance(message, (list, tuple)):
        if len(message) >= 2 and isinstance(message[0], str):
            return [message]

        entries = []

        for item in message:
            entries.extend(extract_feed_entries(item))

        return entries

    return []


def handle_feed_message(message):
    with state_lock:
        state["last_feed_shape"] = type(message).__name__

        entries = extract_feed_entries(message)

        if not entries:
            logger.debug(
                "SignalR message format not recognized: %s",
                str(message)[:500],
            )
            return

        for entry in entries:
            if isinstance(entry, dict):
                topic = entry.get("topic") or entry.get("Category")
                payload = entry.get(
                    "data",
                    entry.get("Message"),
                )

            elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
                topic = entry[0]
                payload = entry[1]

            else:
                continue

            if isinstance(topic, str):
                handle_topic(topic, payload)


def handle_subscription_result(message):
    messages = message if isinstance(message, list) else [message]
    received_snapshot = False

    with state_lock:
        for item in messages:
            result = getattr(item, "result", None)

            if not isinstance(result, dict):
                continue

            for topic, payload in result.items():
                if isinstance(topic, str):
                    handle_topic(topic, payload)

            received_snapshot = True

        if received_snapshot:
            state["subscription_snapshot_received"] = True

    if received_snapshot:
        logger.info("Initial F1 subscription snapshot received")
    else:
        logger.warning(
            "Subscribe callback received no usable topic snapshot: %s",
            type(message).__name__,
        )


def session_display_mode(session_name):
    name = str(session_name or "").upper()

    if name in ("FP1", "FP2", "FP3"):
        return "practice"

    if (
        name in ("QUALI", "Q1", "Q2", "Q3")
        or "QUALIFY" in name
        or "SPRINT QUALI" in name
        or "SPRINT SHOOTOUT" in name
    ):
        return "qualifying"

    return "other"


def get_clock_data(session, track):
    name = str(session.get("name", "")).upper()
    status = str(session.get("status", "")).upper()

    is_race = name in ("RACE", "SPRINT")

    track_status = str(track.get("status", "")).upper()
    track_label = str(track.get("label", "")).upper()
    combined = f"{track_status} {track_label}"

    track_interruption = any(
        marker in combined
        for marker in (
            "YELLOW",
            "VSC",
            "SAFETY CAR",
            "RED",
            "SC DEPLOYED",
        )
    )

    if is_race:
        return {
            "mode": "race",
            "remaining_seconds": None,
            "elapsed_seconds": None,
            "source": "",
        }

    if track_interruption:
        return {
            "mode": "hidden",
            "remaining_seconds": None,
            "elapsed_seconds": None,
            "source": "",
        }

    if state["session_started"]:
        remaining = current_clock_remaining()

        if remaining is None:
            return {
                "mode": "hidden",
                "remaining_seconds": None,
                "elapsed_seconds": None,
                "source": state["clock_source"],
            }

        if remaining > 0:
            return {
                "mode": "countdown",
                "remaining_seconds": remaining,
                "elapsed_seconds": None,
                "source": state["clock_source"],
            }

        return {
            "mode": "overtime",
            "remaining_seconds": 0,
            "elapsed_seconds": abs(remaining),
            "source": state["clock_source"],
        }

    if state["session_has_started"] and status != "STARTED":
        return {
            "mode": "wallclock",
            "remaining_seconds": None,
            "elapsed_seconds": None,
            "source": "",
        }

    return {
        "mode": "hidden",
        "remaining_seconds": None,
        "elapsed_seconds": None,
        "source": "",
    }


def snapshot():
    with state_lock:
        session = dict(state["session"])
        track = dict(state["track"])
        connected = bool(state["connected"])

        clock = get_clock_data(session, track)

        if connected and state["drivers"]:
            drivers = []

            for driver in state["drivers"].values():
                if not driver.get("tla"):
                    continue

                try:
                    position = int(
                        unwrap_value(driver.get("position", 999)) or 999
                    )
                except (TypeError, ValueError):
                    position = 999

                drivers.append({
                    "position": position,
                    "tla": driver.get("tla", ""),
                    "team": driver.get("team", ""),
                    "team_color": driver.get("team_color", "#9aa0a6"),
                    "interval": driver.get("interval", ""),
                    "gap_to_fastest": driver.get(
                        "gap_to_fastest",
                        driver.get("gap", ""),
                    ),
                    "gap": "",
                    "best_time": driver.get("best_time", ""),
                    "tyre": driver.get("tyre", ""),
                    "lap": driver.get("lap", ""),
                    "pit": driver.get("pit", False),
                    "status": driver.get("status", ""),
                    "retired": bool(driver.get("retired", False)),
                    "abandoned": bool(driver.get("retired", False)),
                    "knocked_out": bool(driver.get("KnockedOut", False)),
                })

            drivers.sort(key=lambda item: item["position"])

            mode = session_display_mode(session.get("name", ""))

            if mode in ("qualifying", "practice"):
                # En essais et qualifications, l'écart affiché est calculé
                # depuis les meilleurs tours personnels de la séance.
                calculate_gaps_to_fastest(drivers)

                for driver in drivers:
                    driver["gap"] = driver["gap_to_fastest"]

            else:
                for driver in drivers:
                    driver["gap"] = (
                        driver["gap_to_fastest"]
                        or driver["interval"]
                    )

            phase = str(session.get("phase", "")).upper()

            if phase in ("Q1", "Q2"):
                cutoff = 15 if phase == "Q1" else 10

                for driver in drivers:
                    if driver["position"] > cutoff:
                        driver["eliminated"] = True

            for driver in drivers:
                driver.setdefault(
                    "eliminated",
                    driver["knocked_out"],
                )

            return {
                "session": session,
                "track": track,
                "drivers": drivers,
                "clock": clock,
                "server_time": datetime.now(
                    timezone.utc
                ).strftime("%H:%M:%S"),
                "connected": True,
            }

    fallback_drivers = [{
        "position": item["position"],
        "tla": item["tla"],
        "team": item["team"],
        "team_color": item["team_color"],
        "interval": "",
        "gap_to_fastest": "",
        "gap": "",
        "best_time": "",
        "tyre": "",
        "lap": "",
        "pit": False,
        "status": "",
        "retired": False,
        "abandoned": False,
        "knocked_out": False,
        "eliminated": False,
    } for item in DEFAULT_DRIVERS]

    return {
        "session": session,
        "track": track,
        "drivers": fallback_drivers,
        "clock": clock,
        "server_time": datetime.now(
            timezone.utc
        ).strftime("%H:%M:%S"),
        "connected": connected,
    }


def get_signalr_headers():
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Origin": "https://www.formula1.com",
    }

    response = requests.options(
        F1_NEGOTIATE_URL,
        headers=headers,
        timeout=20,
    )

    cookie = response.cookies.get("AWSALBCORS")

    if not cookie:
        raise RuntimeError(
            f"Cookie AWSALBCORS absent. "
            f"Réponse HTTP : {response.status_code}. "
            f"Cookies reçus : {list(response.cookies.keys())}"
        )

    headers["Cookie"] = f"AWSALBCORS={cookie}"
    return headers


def run_signalr_connection():
    headers = get_signalr_headers()

    def access_token_factory():
        token = get_token()

        with state_lock:
            state["auth_ok"] = True

        return token.value

    options = {
        "verify_ssl": True,
        "headers": headers,
        "access_token_factory": access_token_factory,
    }

    connected_event = threading.Event()
    closed_event = threading.Event()

    connection = (
        HubConnectionBuilder()
        .with_url(F1_SIGNALR_URL, options=options)
        .configure_logging(logging.WARNING)
        .build()
    )

    def on_open():
        logger.info("SignalR Core connection opened")

        with state_lock:
            state["connected"] = True
            state["last_error"] = ""
            state["subscription_snapshot_received"] = False

        connected_event.set()

    def on_close():
        logger.warning("SignalR Core connection closed")

        with state_lock:
            state["connected"] = False

        closed_event.set()

    connection.on_open(on_open)
    connection.on_close(on_close)
    connection.on("feed", handle_feed_message)

    connection.start()

    if not connected_event.wait(timeout=30):
        raise TimeoutError(
            "SignalR connection did not open within 30 seconds"
        )

    connection.send(
        "Subscribe",
        [TOPICS],
        on_invocation=handle_subscription_result,
    )

    while not stop_event.is_set() and not closed_event.wait(timeout=1):
        pass

    try:
        connection.stop()
    except Exception:
        logger.exception("Error while stopping SignalR connection")


def f1_connection_loop():
    while not stop_event.is_set():
        try:
            with state_lock:
                state["connected"] = False
                state["auth_ok"] = False

            logger.info("Connecting to F1 live timing...")
            run_signalr_connection()

        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            logger.exception("F1 live timing connection failed")

            with state_lock:
                state["connected"] = False
                state["last_error"] = message[:500]

        if not stop_event.is_set():
            time.sleep(10)


def start_f1_connection():
    global connection_thread_started

    with state_lock:
        if connection_thread_started:
            return

        connection_thread_started = True

    thread = threading.Thread(
        target=f1_connection_loop,
        name="f1-live-timing",
        daemon=True,
    )
    thread.start()


@app.after_request
def add_cors(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return response


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/live")
def live():
    return jsonify(snapshot())


@app.route("/api/debug")
def debug():
    with state_lock:
        last_update = state["last_update"]
        remaining = current_clock_remaining()

        driver_samples = {}

        for number, driver in list(state["drivers"].items())[:8]:
            stats_entry = get_stats_entry(driver.get("Stats", {}))

            driver_samples[number] = {
                "keys": list(driver.keys()),
                "tla": driver.get("tla", ""),
                "position": driver.get("position", ""),
                "team": driver.get("team", ""),
                "raw_time_diff_fastest": clean_gap(
                    driver.get("TimeDiffToFastest", "")
                ),
                "raw_time_diff_ahead": clean_gap(
                    driver.get("TimeDiffToPositionAhead", "")
                ),
                "gap_to_fastest": driver.get("gap_to_fastest", ""),
                "interval": driver.get("interval", ""),
                "retired": bool(driver.get("retired", False)),
                "raw_retired": driver.get("Retired", ""),
                "raw_status": driver.get("Status", ""),
                "stats_time_diff_fastest": clean_gap(
                    stats_entry.get("TimeDiffToFastest", "")
                ),
                "stats_time_diff_ahead": clean_gap(
                    stats_entry.get("TimeDifftoPositionAhead", "")
                ),
            }

        return jsonify({
            "connected": state["connected"],
            "auth_ok": state["auth_ok"],
            "drivers": len(state["drivers"]),
            "driver_samples": driver_samples,
            "last_topics": state["last_topics"],
            "last_feed_shape": state["last_feed_shape"],
            "subscription_snapshot_received": (
                state["subscription_snapshot_received"]
            ),
            "session": state["session"],
            "track": state["track"],

            # Données brutes pour analyser les informations
            # de la séance actuelle et de la prochaine séance.
            "session_diagnostics": state["session_diagnostics"],

            "clock": {
                "started": state["session_started"],
                "has_started": state["session_has_started"],
                "anchor_seconds": state["clock_anchor_seconds"],
                "remaining_seconds": remaining,
                "source": state["clock_source"],
                "extrapolated_clock_received": (
                    state["extrapolated_clock_received"]
                ),
                "extrapolated_clock_raw": (
                    state["extrapolated_clock_raw"]
                ),
                "last_extrapolated_clock_update": (
                    state["last_extrapolated_clock_update"]
                ),
                "extrapolated_clock_age_seconds": (
                    round(
                        time.time() - state["last_extrapolated_clock_update"],
                        1,
                    )
                    if state["last_extrapolated_clock_update"]
                    else None
                ),
            },
            "last_update": last_update,
            "last_message_age_seconds": (
                round(time.time() - last_update, 1)
                if last_update else None
            ),
            "last_error": state["last_error"],
            "now": time.time(),
        })


@app.route("/health")
def health():
    return jsonify({
        "ok": True,
        "connected": state["connected"],
    })


start_f1_connection()


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", 5000)),
    )
