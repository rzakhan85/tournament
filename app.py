import json
import math
import random
from datetime import datetime, timezone
from typing import Any

import pandas as pd
import streamlit as st
from streamlit_gsheets import GSheetsConnection


TOURNAMENT_ID = "main"
ENTRANTS_WORKSHEET = "Entrants"
STATE_WORKSHEET = "TournamentState"
AUDIT_WORKSHEET = "ResultAudit"


# ----------------------------
# Google Sheets connection
# ----------------------------

@st.cache_resource
def get_conn() -> GSheetsConnection:
    return st.connection("gsheets", type=GSheetsConnection)


def read_worksheet(worksheet: str, ttl: int = 0) -> pd.DataFrame:
    conn = get_conn()
    return conn.read(
        spreadsheet=st.secrets["GSHEET_URL"],
        worksheet=worksheet,
        ttl=ttl,
    )


def write_worksheet(worksheet: str, df: pd.DataFrame) -> None:
    conn = get_conn()
    conn.update(
        spreadsheet=st.secrets["GSHEET_URL"],
        worksheet=worksheet,
        data=df,
    )


def append_row(worksheet: str, row: dict[str, Any]) -> None:
    try:
        df = read_worksheet(worksheet, ttl=0)
    except Exception:
        df = pd.DataFrame()

    row_df = pd.DataFrame([row])
    out = pd.concat([df, row_df], ignore_index=True)
    write_worksheet(worksheet, out)


# ----------------------------
# State persistence
# ----------------------------

def load_state() -> dict[str, Any] | None:
    try:
        df = read_worksheet(STATE_WORKSHEET, ttl=0)
    except Exception:
        return None

    if df.empty or "tournament_id" not in df.columns or "state_json" not in df.columns:
        return None

    row = df[df["tournament_id"].astype(str) == TOURNAMENT_ID]
    if row.empty:
        return None

    state_json = row.iloc[0]["state_json"]
    if not isinstance(state_json, str) or not state_json.strip():
        return None

    return json.loads(state_json)


def save_state(state: dict[str, Any]) -> None:
    now = datetime.now(timezone.utc).isoformat()

    new_row = pd.DataFrame([{
        "tournament_id": TOURNAMENT_ID,
        "state_json": json.dumps(state),
        "updated_at": now,
    }])

    try:
        df = read_worksheet(STATE_WORKSHEET, ttl=0)
    except Exception:
        df = pd.DataFrame(columns=["tournament_id", "state_json", "updated_at"])

    if df.empty or "tournament_id" not in df.columns:
        write_worksheet(STATE_WORKSHEET, new_row)
        return

    mask = df["tournament_id"].astype(str) == TOURNAMENT_ID

    if mask.any():
        df.loc[mask, ["state_json", "updated_at"]] = [
            json.dumps(state),
            now,
        ]
        write_worksheet(STATE_WORKSHEET, df)
    else:
        write_worksheet(STATE_WORKSHEET, pd.concat([df, new_row], ignore_index=True))


def audit_result(match_id: str, winner_id: int, winner_name: str, submitted_by: str | None) -> None:
    append_row(
        AUDIT_WORKSHEET,
        {
            "submitted_at": datetime.now(timezone.utc).isoformat(),
            "tournament_id": TOURNAMENT_ID,
            "match_id": match_id,
            "winner_id": winner_id,
            "winner_name": winner_name,
            "submitted_by": submitted_by or "",
        },
    )


# ----------------------------
# Draw construction
# ----------------------------

def next_power_of_two(n: int) -> int:
    return 1 << (n - 1).bit_length()


def random_slot_roles() -> tuple[str, str]:
    roles = ["attacker", "defender"]
    random.shuffle(roles)
    return roles[0], roles[1]


def make_match_id(side: str, round_no: int, match_no: int) -> str:
    return f"{side.upper()}-R{round_no}-M{match_no}"


def attach_role(player: dict[str, Any] | None, role: str) -> dict[str, Any] | None:
    if player is None:
        return None
    return {
        "entrant_id": int(player["entrant_id"]),
        "name": str(player["name"]),
        "role": role,
    }


def build_initial_state(entrants: pd.DataFrame, seed: int | None = None) -> dict[str, Any]:
    if seed is not None:
        random.seed(seed)

    entrants = entrants.copy()
    entrants = entrants.dropna(subset=["entrant_id", "name"])
    entrants["entrant_id"] = entrants["entrant_id"].astype(int)
    entrants["name"] = entrants["name"].astype(str)

    entrants_list = entrants[["entrant_id", "name"]].to_dict("records")
    random.shuffle(entrants_list)

    bracket_size = next_power_of_two(len(entrants_list))
    entrants_list += [None] * (bracket_size - len(entrants_list))

    half_size = bracket_size // 2
    left = entrants_list[:half_size]
    right = entrants_list[half_size:]

    state = {
        "tournament_id": TOURNAMENT_ID,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "bracket_size": bracket_size,
        "sides": {
            "left": build_side("left", left),
            "right": build_side("right", right),
        },
        "final": build_final(),
    }

    auto_advance_byes(state)
    return state


def build_side(side: str, entrants: list[dict[str, Any] | None]) -> list[list[dict[str, Any]]]:
    rounds = []
    n_rounds = int(math.log2(len(entrants)))

    first_round = []

    for i in range(0, len(entrants), 2):
        match_no = len(first_round) + 1
        slot_a_role, slot_b_role = random_slot_roles()

        first_round.append({
            "match_id": make_match_id(side, 1, match_no),
            "side": side,
            "round": 1,
            "match_no": match_no,
            "slot_a_source": f"Entrant slot {i + 1}",
            "slot_b_source": f"Entrant slot {i + 2}",
            "slot_a_role": slot_a_role,
            "slot_b_role": slot_b_role,
            "slot_a": attach_role(entrants[i], slot_a_role),
            "slot_b": attach_role(entrants[i + 1], slot_b_role),
            "winner_id": None,
            "winner_name": None,
        })

    rounds.append(first_round)

    for r in range(2, n_rounds + 1):
        prev_round_match_count = len(rounds[-1])
        round_matches = []

        for m in range(prev_round_match_count // 2):
            match_no = m + 1
            slot_a_role, slot_b_role = random_slot_roles()

            source_a = make_match_id(side, r - 1, 2 * m + 1)
            source_b = make_match_id(side, r - 1, 2 * m + 2)

            round_matches.append({
                "match_id": make_match_id(side, r, match_no),
                "side": side,
                "round": r,
                "match_no": match_no,
                "slot_a_source": f"Winner of {source_a}",
                "slot_b_source": f"Winner of {source_b}",
                "slot_a_role": slot_a_role,
                "slot_b_role": slot_b_role,
                "slot_a": None,
                "slot_b": None,
                "winner_id": None,
                "winner_name": None,
            })

        rounds.append(round_matches)

    return rounds


def build_final() -> dict[str, Any]:
    slot_a_role, slot_b_role = random_slot_roles()

    return {
        "match_id": "FINAL",
        "side": "final",
        "round": 999,
        "match_no": 1,
        "slot_a_source": "Winner of left side",
        "slot_b_source": "Winner of right side",
        "slot_a_role": slot_a_role,
        "slot_b_role": slot_b_role,
        "slot_a": None,
        "slot_b": None,
        "winner_id": None,
        "winner_name": None,
    }


# ----------------------------
# Bracket logic
# ----------------------------

def get_match(state: dict[str, Any], match_id: str) -> dict[str, Any] | None:
    if match_id == "FINAL":
        return state["final"]

    for side in ["left", "right"]:
        for round_matches in state["sides"][side]:
            for match in round_matches:
                if match["match_id"] == match_id:
                    return match

    return None


def get_next_match_and_slot(
    state: dict[str, Any],
    match: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    if match["side"] not in ["left", "right"]:
        return None, None

    side = match["side"]
    round_idx = match["round"] - 1
    match_idx = match["match_no"] - 1
    side_rounds = state["sides"][side]

    if round_idx + 1 < len(side_rounds):
        next_match = side_rounds[round_idx + 1][match_idx // 2]
        target_slot = "slot_a" if match_idx % 2 == 0 else "slot_b"
        return next_match, target_slot

    final_slot = "slot_a" if side == "left" else "slot_b"
    return state["final"], final_slot


def set_winner(state: dict[str, Any], match_id: str, winner_id: int) -> None:
    match = get_match(state, match_id)

    if match is None:
        raise ValueError(f"Unknown match_id: {match_id}")

    if match["slot_a"] is None or match["slot_b"] is None:
        raise ValueError("Cannot set winner for an incomplete match.")

    players = [match["slot_a"], match["slot_b"]]

    winner = next(
        (p for p in players if int(p["entrant_id"]) == int(winner_id)),
        None,
    )

    if winner is None:
        raise ValueError("Winner must be one of the match participants.")

    match["winner_id"] = int(winner["entrant_id"])
    match["winner_name"] = str(winner["name"])

    propagate_winner(state, match)


def propagate_winner(state: dict[str, Any], match: dict[str, Any]) -> None:
    next_match, target_slot = get_next_match_and_slot(state, match)

    if next_match is None or target_slot is None:
        return

    role = next_match[f"{target_slot}_role"]

    next_match[target_slot] = {
        "entrant_id": int(match["winner_id"]),
        "name": str(match["winner_name"]),
        "role": role,
    }


def auto_advance_byes(state: dict[str, Any]) -> None:
    changed = True

    while changed:
        changed = False

        for side in ["left", "right"]:
            for round_matches in state["sides"][side]:
                for match in round_matches:
                    if match["winner_id"] is not None:
                        continue

                    a = match["slot_a"]
                    b = match["slot_b"]

                    if a is not None and b is None:
                        match["winner_id"] = int(a["entrant_id"])
                        match["winner_name"] = str(a["name"])
                        propagate_winner(state, match)
                        changed = True

                    elif b is not None and a is None:
                        match["winner_id"] = int(b["entrant_id"])
                        match["winner_name"] = str(b["name"])
                        propagate_winner(state, match)
                        changed = True


# ----------------------------
# Visual rendering
# ----------------------------

def slot_html(
    player: dict[str, Any] | None,
    source: str,
    role: str,
    winner_id: int | None,
) -> str:
    role_class = role.lower()

    if player is None:
        return f"""
        <div class="player {role_class} empty">
            <span>{source}</span>
            <small>{role.title()}</small>
        </div>
        """

    winner_cls = " winner" if winner_id == int(player["entrant_id"]) else ""

    return f"""
    <div class="player {role_class}{winner_cls}">
        <span>{player["name"]}</span>
        <small>{role.title()}</small>
    </div>
    """


def match_html(match: dict[str, Any]) -> str:
    return f"""
    <div class="match">
        <div class="match-id">{match["match_id"]}</div>
        {slot_html(match["slot_a"], match["slot_a_source"], match["slot_a_role"], match["winner_id"])}
        {slot_html(match["slot_b"], match["slot_b_source"], match["slot_b_role"], match["winner_id"])}
    </div>
    """


def render_bracket(state: dict[str, Any], round_filter: str = "Full bracket") -> str:
    left_rounds = state["sides"]["left"]
    right_rounds = state["sides"]["right"]

    if round_filter.startswith("Round "):
        r = int(round_filter.replace("Round ", ""))
        left_rounds = [state["sides"]["left"][r - 1]]
        right_rounds = [state["sides"]["right"][r - 1]]
        show_final = False
    elif round_filter == "Final only":
        left_rounds = []
        right_rounds = []
        show_final = True
    else:
        show_final = True

    html = """
    <style>
    .bracket { display: flex; gap: 24px; align-items: center; overflow-x: auto; padding: 16px; font-family: sans-serif; }
    .side { display: flex; gap: 18px; align-items: center; }
    .round { display: flex; flex-direction: column; gap: 18px; min-width: 210px; }
    .round-title { text-align: center; font-weight: 800; margin-bottom: 4px; }
    .match { border: 1px solid #ddd; border-radius: 12px; padding: 8px; background: #fafafa; box-shadow: 0 1px 4px rgba(0,0,0,0.08); }
    .match-id { font-size: 11px; color: #666; margin-bottom: 6px; font-weight: 700; }
    .player { display: flex; justify-content: space-between; align-items: center; gap: 8px; padding: 7px 8px; margin: 4px 0; border-radius: 8px; font-size: 14px; }
    .player span { overflow-wrap: anywhere; }
    .player small { font-size: 10px; opacity: 0.85; white-space: nowrap; }
    .attacker { background: #ffe1e1; border-left: 5px solid #d62728; }
    .defender { background: #e2ecff; border-left: 5px solid #1f77b4; }
    .empty { color: #555; opacity: 0.78; }
    .winner { font-weight: 900; outline: 2px solid #111; }
    .final-col { min-width: 240px; }
    </style>
    <div class="bracket">
    """

    if left_rounds:
        html += "<div class='side left'>"
        for i, round_matches in enumerate(left_rounds):
            title = (
                round_filter
                if round_filter.startswith("Round ")
                else f"Left R{i + 1}"
            )
            html += f"<div class='round'><div class='round-title'>{title} — Left</div>"
            for match in round_matches:
                html += match_html(match)
            html += "</div>"
        html += "</div>"

    if show_final:
        html += "<div class='round final-col'><div class='round-title'>Final</div>"
        html += match_html(state["final"])
        html += "</div>"

    if right_rounds:
        html += "<div class='side right'>"
        for i, round_matches in enumerate(right_rounds):
            title = (
                round_filter
                if round_filter.startswith("Round ")
                else f"Right R{i + 1}"
            )
            html += f"<div class='round'><div class='round-title'>{title} — Right</div>"
            for match in round_matches:
                html += match_html(match)
            html += "</div>"
        html += "</div>"

    html += "</div>"
    return html

round_filter = st.selectbox(
    "View",
    ["Full bracket", "Final only"] +
    [f"Round {i}" for i in range(1, len(state["sides"]["left"]) + 1)],
)
# ----------------------------
# Streamlit app
# ----------------------------

st.set_page_config(page_title="Knockout Tournament", layout="wide")
st.title("Knockout Tournament")

state = load_state()

with st.sidebar:
    st.header("Setup")

    seed_text = st.text_input("Optional draw seed", value="")
    submitted_by = st.text_input("Admin name / initials", value="")

    if st.button("Create / Reset Draw"):
        entrants = read_worksheet(ENTRANTS_WORKSHEET, ttl=0)

        required = {"entrant_id", "name"}
        missing = required - set(entrants.columns)

        if missing:
            st.error(f"Entrants sheet is missing columns: {sorted(missing)}")
        else:
            seed = int(seed_text) if seed_text.strip() else None
            state = build_initial_state(entrants, seed=seed)
            save_state(state)
            st.success("Draw created.")
            st.rerun()

    if st.button("Reload from Google Sheets"):
        st.rerun()

if state is None:
    st.info("No tournament draw exists yet. Create one from the sidebar.")
    st.stop()

st.subheader("Draw")
st.html(render_bracket(state, round_filter=round_filter))

st.caption("Red = attacker. Blue = defender. TBD slots show the pre-drawn role for the winner of that source match.")

st.divider()
st.subheader("Submit Result")

all_matches = []

for side in ["left", "right"]:
    for round_matches in state["sides"][side]:
        all_matches.extend(round_matches)

all_matches.append(state["final"])

playable_matches = [
    m for m in all_matches
    if m["slot_a"] is not None
    and m["slot_b"] is not None
    and m["winner_id"] is None
]

if not playable_matches:
    if state["final"]["winner_id"]:
        st.success(f'Tournament winner: {state["final"]["winner_name"]}')
    else:
        st.info("No playable matches available yet.")
else:
    match_options = {
        f'{m["match_id"]}: {m["slot_a"]["name"]} vs {m["slot_b"]["name"]}': m
        for m in playable_matches
    }

    with st.form("submit_result"):
        selected_label = st.selectbox("Match", list(match_options.keys()))
        selected_match = match_options[selected_label]

        winner_label_to_id = {
            f'{selected_match["slot_a"]["name"]} ({selected_match["slot_a"]["role"].title()})':
                int(selected_match["slot_a"]["entrant_id"]),
            f'{selected_match["slot_b"]["name"]} ({selected_match["slot_b"]["role"].title()})':
                int(selected_match["slot_b"]["entrant_id"]),
        }

        winner_label = st.radio("Winner", list(winner_label_to_id.keys()))
        passcode = st.text_input("Passcode", type="password")

        submitted = st.form_submit_button("Publish Result")

        if submitted:
            expected = st.secrets.get("RESULT_PASSCODE", "")

            if passcode != expected:
                st.error("Invalid passcode.")
            else:
                winner_id = winner_label_to_id[winner_label]
                set_winner(state, selected_match["match_id"], winner_id)
                auto_advance_byes(state)
                save_state(state)

                match_after_update = get_match(state, selected_match["match_id"])
                audit_result(
                    match_id=selected_match["match_id"],
                    winner_id=winner_id,
                    winner_name=match_after_update["winner_name"],
                    submitted_by=submitted_by,
                )

                st.success("Result published.")
                st.rerun()
