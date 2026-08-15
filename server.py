"""
YouThere?  -  cloud server

This is the half that lives online so people in different houses can see the
same parties. Deploy it to Render / Railway / Fly, then point the desktop
client at the URL it gives you.

Local test:  python server.py
"""

import asyncio, json, secrets, base64, time, hashlib, os
from typing import Dict, Optional, List

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
import uvicorn

# ---------------------------------------------------------------- config

PORT = int(os.environ.get("PORT", 8000))   # hosts set PORT themselves

VERSION = "0.7"

# Newest first. Add a tuple when you ship something; the app picks it up on
# its own, since everyone loads the UI from this server.
CHANGELOG = [
    ("0.7", "Voices and a race", [
        "Live voice chat - deafen finally does something",
        "Race everyone: whole party, winner takes the pot",
        "Fixed the room layout squashing chat off the screen",
    ]),
    ("0.6", "Everyone on one server", [
        "Parties are shared between everyone now, wherever they are",
        "Refresh button and a live party list",
        "This changelog",
    ]),
    ("0.5", "Games and chat", [
        "Reflex test for points",
        "Reaction duels and tic-tac-toe against another player",
        "Free chat, so shouting is a choice",
    ]),
    ("0.4", "Its own app", [
        "Runs in a real window instead of a browser",
        "Always-on-top overlay shows messages over anything",
        "Icon",
    ]),
    ("0.3", "Parties", [
        "Public and password-locked parties",
        "Join with a code",
    ]),
    ("0.2", "Voice messages", [
        "Record a message, but they have to accept it",
        "Mic and output picking, mute and deafen",
    ]),
    ("0.1", "are you there?", [
        "Points, and messages that land in the corner of the screen",
    ]),
]


def changelog_html() -> str:
    out = []
    for ver, title, items in CHANGELOG:
        lines = "".join(f"<li>{i}</li>" for i in items)
        out.append(
            f'<div class="rel"><div class="relhead">'
            f'<span class="ver">{ver}</span><span class="reltitle">{title}</span>'
            f'</div><ul>{lines}</ul></div>'
        )
    return "".join(out)

COST_POKE = 0
COST_TEXT = 10
COST_VOICE = 100
VOICE_REFUND_ON_DECLINE = 0.5
START_POINTS = 50

TEXT_MAX_LEN = 80
NAME_MAX_LEN = 20
VOICE_MAX_BYTES = 1_500_000
SEND_COOLDOWN = 3.0
MAX_PARTY_SIZE = 12
CHAT_MAX_LEN = 200

# minigame payouts
REFLEX_BEST = 30            # scales down as your reaction gets slower
REFLEX_COOLDOWN = 8.0
DUEL_PRIZE = 40
TTT_PRIZE = 60
TTT_DRAW = 20
RACE_PRIZE = 15             # per person in the party, winner takes the lot

# ---------------------------------------------------------------- state


def hash_pw(pw: str, salt: str) -> str:
    return hashlib.sha256((salt + pw).encode()).hexdigest()


class Member:
    def __init__(self, mid: str, ws: WebSocket):
        self.id = mid
        self.ws = ws
        self.name = "someone"
        self.party: Optional[str] = None
        self.token: Optional[str] = None   # links this tab to its overlay
        self.points = START_POINTS
        self.muted = False
        self.deafened = False
        self.last_send = 0.0
        self.last_reflex = 0.0
        self.reflex_at: Optional[float] = None   # when the light went green
        self.game: Optional[str] = None          # id of the game they're in

    def public(self):
        return {
            "id": self.id,
            "name": self.name,
            "points": self.points,
            "muted": self.muted,
            "deafened": self.deafened,
        }


class Party:
    def __init__(self, code: str, name: str, host: str, password: str = ""):
        self.code = code
        self.name = name
        self.host = host
        self.members: List[str] = []
        self.race: Optional[dict] = None
        self.salt = secrets.token_hex(8)
        self.pw = hash_pw(password, self.salt) if password else ""
        self.locked = bool(password)

    def check(self, password: str) -> bool:
        return not self.locked or hash_pw(password, self.salt) == self.pw

    def card(self):
        return {
            "code": self.code,
            "name": self.name,
            "locked": self.locked,
            "count": len(self.members),
            "max": MAX_PARTY_SIZE,
        }


members: Dict[str, Member] = {}
parties: Dict[str, Party] = {}
duels: Dict[str, dict] = {}      # game id -> reaction duel
boards: Dict[str, dict] = {}     # game id -> tic-tac-toe
invites: Dict[str, dict] = {}    # invite id -> pending challenge
pending_voice: Dict[str, dict] = {}
lock = asyncio.Lock()

# Overlay support. The launcher makes a pair token, opens the browser with it
# in the URL and points its own overlay window at the same token, so the two
# find each other with nobody typing anything. Overlays may attach before or
# after the browser tab connects.
mirrors: Dict[str, List[WebSocket]] = {}   # pair token -> overlay sockets


async def send_to(m: Member, payload: dict):
    data = json.dumps(payload)
    try:
        await m.ws.send_text(data)
    except Exception:
        pass
    for w in list(mirrors.get(m.token or "", [])):
        try:
            await w.send_text(data)
        except Exception:
            pass


async def broadcast(code: str, payload: dict, skip: Optional[str] = None):
    party = parties.get(code)
    if not party:
        return
    for mid in list(party.members):
        m = members.get(mid)
        if m and m.id != skip:
            await send_to(m, payload)


async def push_roster(code: str):
    party = parties.get(code)
    if not party:
        return
    roster = [members[mid].public() for mid in party.members if mid in members]
    await broadcast(code, {"type": "roster", "members": roster, "host": party.host})


async def push_lobby():
    """Refresh the party list for everyone sitting in the browser."""
    cards = [p.card() for p in parties.values()]
    payload = {"type": "parties", "parties": cards}
    for m in list(members.values()):
        if m.party is None:
            await send_to(m, payload)


async def leave_party(m: Member, announce: bool = True):
    code = m.party
    m.party = None
    if not code:
        return
    party = parties.get(code)
    if not party:
        return
    if m.id in party.members:
        party.members.remove(m.id)

    if not party.members:
        parties.pop(code, None)
    else:
        if party.host == m.id:
            party.host = party.members[0]
        if announce:
            await broadcast(code, {"type": "system", "text": f"{m.name} left"})
        await push_roster(code)
    await push_lobby()


# ---------------------------------------------------------------- games


WIN_LINES = [(0,1,2),(3,4,5),(6,7,8),(0,3,6),(1,4,7),(2,5,8),(0,4,8),(2,4,6)]


def ttt_winner(cells: List[str]) -> Optional[str]:
    for a, b, c in WIN_LINES:
        if cells[a] and cells[a] == cells[b] == cells[c]:
            return cells[a]
    return None


async def award(m: Member, amount: int, why: str):
    m.points += amount
    await send_to(m, {"type": "points", "points": m.points})
    await send_to(m, {"type": "system", "text": f"{why}  (+{amount})"})
    if m.party:
        await push_roster(m.party)


async def end_games_for(mid: str):
    """Tidy up if someone drops mid-game."""
    for store in (duels, boards):
        for gid in [g for g, v in store.items() if mid in v["players"]]:
            game = store.pop(gid)
            for pid in game["players"]:
                other = members.get(pid)
                if other:
                    other.game = None
                    if pid != mid:
                        await send_to(other, {"type": "game_over",
                                              "text": "Other player left."})
    for iid in [i for i, v in invites.items()
                if v["from"] == mid or v["to"] == mid]:
        invites.pop(iid, None)


# ---------------------------------------------------------------- app

app = FastAPI()


@app.get("/")
async def index():
    page = CLIENT_HTML.replace("__CHANGELOG__", changelog_html())
    page = page.replace("__VERSION__", VERSION)
    return HTMLResponse(page)


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    mid = secrets.token_hex(4)
    me = Member(mid, ws)
    async with lock:
        members[mid] = me

    await send_to(me, {
        "type": "hello",
        "id": mid,
        "costs": {"poke": COST_POKE, "text": COST_TEXT, "voice": COST_VOICE},
    })
    await send_to(me, {"type": "parties", "parties": [p.card() for p in parties.values()]})

    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            kind = msg.get("type")

            # ---- pair with this tab's overlay window -------------------
            if kind == "pair":
                me.token = str(msg.get("token", ""))[:32] or None
                continue

            # ---- identity ---------------------------------------------
            if kind == "name":
                me.name = str(msg.get("name", "")).strip()[:NAME_MAX_LEN] or "someone"
                await send_to(me, {"type": "named", "name": me.name})
                if me.party:
                    await push_roster(me.party)

            # ---- party list -------------------------------------------
            elif kind == "list":
                await send_to(me, {"type": "parties",
                                   "parties": [p.card() for p in parties.values()]})

            # ---- create -----------------------------------------------
            elif kind == "create":
                if me.party:
                    await leave_party(me)
                pname = str(msg.get("name", "")).strip()[:28] or f"{me.name}'s party"
                pw = str(msg.get("password", ""))[:40]
                code = secrets.token_hex(3).upper()
                party = Party(code, pname, me.id, pw)
                party.members.append(me.id)
                parties[code] = party
                me.party = code
                me.points = START_POINTS
                await send_to(me, {"type": "joined", "party": party.card(), "you": me.public()})
                await push_roster(code)
                await push_lobby()

            # ---- join -------------------------------------------------
            elif kind == "join":
                code = str(msg.get("code", "")).strip().upper()
                party = parties.get(code)
                if not party:
                    await send_to(me, {"type": "join_error", "text": "No party with that code."})
                    continue
                if len(party.members) >= MAX_PARTY_SIZE:
                    await send_to(me, {"type": "join_error", "text": "That party is full."})
                    continue
                if not party.check(str(msg.get("password", ""))):
                    await send_to(me, {"type": "join_error", "text": "Wrong password."})
                    continue

                if me.party:
                    await leave_party(me)
                party.members.append(me.id)
                me.party = code
                me.points = START_POINTS
                await send_to(me, {"type": "joined", "party": party.card(), "you": me.public()})
                await broadcast(code, {"type": "system", "text": f"{me.name} joined"}, skip=me.id)
                await push_roster(code)
                await push_lobby()

            # ---- leave ------------------------------------------------
            elif kind == "leave":
                await end_games_for(me.id)
                await leave_party(me)
                await send_to(me, {"type": "left"})
                await send_to(me, {"type": "parties",
                                   "parties": [p.card() for p in parties.values()]})

            # ---- everything below needs a party -----------------------
            elif me.party is None:
                continue

            elif kind == "state":
                me.muted = bool(msg.get("muted", me.muted))
                me.deafened = bool(msg.get("deafened", me.deafened))
                if me.deafened:
                    me.muted = True
                await push_roster(me.party)

            # ---- earn (stand-in for minigames) ------------------------
            elif kind == "earn":
                me.points += max(0, min(100, int(msg.get("amount", 5))))
                await send_to(me, {"type": "points", "points": me.points})
                await push_roster(me.party)

            # ---- text / poke ------------------------------------------
            elif kind == "text":
                now = time.monotonic()
                if now - me.last_send < SEND_COOLDOWN:
                    await send_to(me, {"type": "error", "text": "Slow down a second."})
                    continue

                is_poke = bool(msg.get("poke"))
                if is_poke:
                    body, cost = "are you there?", COST_POKE
                else:
                    body, cost = str(msg.get("text", "")).strip()[:TEXT_MAX_LEN], COST_TEXT
                if not body:
                    continue
                if me.points < cost:
                    await send_to(me, {"type": "error", "text": "Not enough points."})
                    continue

                me.points -= cost
                me.last_send = now
                await send_to(me, {"type": "points", "points": me.points})
                await broadcast(me.party, {
                    "type": "banner", "from": me.name, "text": body, "poke": is_poke,
                })
                await push_roster(me.party)

            # ---- WebRTC signalling: the server only passes notes ---------
            elif kind == "rtc":
                peer = members.get(str(msg.get("to", "")))
                if not peer or peer.party != me.party:
                    continue
                await send_to(peer, {"type": "rtc", "from": me.id,
                                     "data": msg.get("data")})

            # ---- party race: everyone at once ---------------------------
            elif kind == "race_start":
                party = parties.get(me.party)
                if not party or len(party.members) < 2:
                    await send_to(me, {"type": "error", "text": "Need someone to race."})
                    continue
                if party.race:
                    await send_to(me, {"type": "error", "text": "Race already starting."})
                    continue

                party.race = {"at": None, "done": False,
                              "pot": RACE_PRIZE * len(party.members)}
                await broadcast(me.party, {"type": "race_wait", "who": me.name})

                async def flag(code=me.party, wait=1.6 + secrets.randbelow(3200) / 1000):
                    await asyncio.sleep(wait)
                    p = parties.get(code)
                    if not p or not p.race:
                        return
                    p.race["at"] = time.monotonic()
                    await broadcast(code, {"type": "race_go"})

                asyncio.create_task(flag())

            elif kind == "race_hit":
                party = parties.get(me.party)
                if not party or not party.race or party.race["done"]:
                    continue
                race = party.race
                if race["at"] is None:                      # went before the flag
                    await send_to(me, {"type": "system", "text": "Too early - you're out."})
                    continue

                race["done"] = True
                ms = int((time.monotonic() - race["at"]) * 1000)
                pot = race["pot"]
                party.race = None
                await award(me, pot, f"Won the race in {ms}ms")
                await broadcast(me.party, {"type": "race_over",
                                           "winner": me.name, "ms": ms, "pot": pot})

            # ---- plain chat (free, stays in the panel) -----------------
            elif kind == "chat":
                body = str(msg.get("text", "")).strip()[:CHAT_MAX_LEN]
                if not body:
                    continue
                await broadcast(me.party, {"type": "chat", "from": me.name,
                                           "id": me.id, "text": body})

            # ---- reflex: solo, click when it turns green ---------------
            elif kind == "reflex_start":
                now = time.monotonic()
                if now - me.last_reflex < REFLEX_COOLDOWN:
                    left = int(REFLEX_COOLDOWN - (now - me.last_reflex)) + 1
                    await send_to(me, {"type": "error", "text": f"Wait {left}s."})
                    continue
                me.last_reflex = now
                delay = 1.2 + secrets.randbelow(2600) / 1000
                await send_to(me, {"type": "reflex_wait"})

                async def green(member=me, wait=delay):
                    await asyncio.sleep(wait)
                    member.reflex_at = time.monotonic()
                    await send_to(member, {"type": "reflex_go"})

                asyncio.create_task(green())

            elif kind == "reflex_hit":
                if me.reflex_at is None:
                    await send_to(me, {"type": "reflex_result",
                                       "ms": None, "points": 0, "early": True})
                    continue
                ms = int((time.monotonic() - me.reflex_at) * 1000)
                me.reflex_at = None
                if ms < 90:                       # inhuman, assume a mashed key
                    await send_to(me, {"type": "reflex_result",
                                       "ms": ms, "points": 0, "early": True})
                    continue
                gained = max(3, int(REFLEX_BEST * max(0.0, 1 - (ms - 120) / 400)))
                me.points += gained
                await send_to(me, {"type": "reflex_result", "ms": ms, "points": gained})
                await send_to(me, {"type": "points", "points": me.points})
                await push_roster(me.party)

            # ---- challenge another player ------------------------------
            elif kind == "challenge":
                target = members.get(str(msg.get("to", "")))
                game = "ttt" if msg.get("game") == "ttt" else "duel"
                if not target or target.party != me.party or target.id == me.id:
                    continue
                if target.game or me.game:
                    await send_to(me, {"type": "error", "text": "Someone's mid-game."})
                    continue
                iid = secrets.token_hex(4)
                invites[iid] = {"from": me.id, "to": target.id, "game": game}
                await send_to(target, {"type": "invite", "invite": iid,
                                       "from": me.name, "game": game})
                await send_to(me, {"type": "system", "text": f"Challenged {target.name}"})

            elif kind == "invite_answer":
                inv = invites.pop(str(msg.get("invite", "")), None)
                if not inv or inv["to"] != me.id:
                    continue
                host_m = members.get(inv["from"])
                if not host_m or host_m.party != me.party:
                    continue
                if not msg.get("accept"):
                    await send_to(host_m, {"type": "system",
                                           "text": f"{me.name} passed"})
                    continue

                gid = secrets.token_hex(4)
                pair = [host_m.id, me.id]
                host_m.game = me.game = gid
                names = {host_m.id: host_m.name, me.id: me.name}

                if inv["game"] == "duel":
                    duels[gid] = {"players": pair, "at": None, "done": False}
                    for pid in pair:
                        await send_to(members[pid], {
                            "type": "duel_start", "game": gid,
                            "vs": names[pair[1] if pid == pair[0] else pair[0]]})

                    async def go(gid=gid, wait=1.4 + secrets.randbelow(2800) / 1000):
                        await asyncio.sleep(wait)
                        d = duels.get(gid)
                        if not d:
                            return
                        d["at"] = time.monotonic()
                        for pid in d["players"]:
                            if pid in members:
                                await send_to(members[pid], {"type": "duel_go", "game": gid})

                    asyncio.create_task(go())
                else:
                    boards[gid] = {"players": pair, "cells": [""] * 9,
                                   "turn": pair[0], "marks": {pair[0]: "X", pair[1]: "O"}}
                    for pid in pair:
                        await send_to(members[pid], {
                            "type": "ttt_start", "game": gid,
                            "mark": boards[gid]["marks"][pid],
                            "turn": boards[gid]["turn"] == pid,
                            "vs": names[pair[1] if pid == pair[0] else pair[0]]})

            # ---- duel: first to react ----------------------------------
            elif kind == "duel_hit":
                d = duels.get(str(msg.get("game", "")))
                if not d or me.id not in d["players"] or d["done"]:
                    continue
                other = members.get(d["players"][1] if d["players"][0] == me.id
                                    else d["players"][0])
                if d["at"] is None:                       # jumped the light
                    d["done"] = True
                    duels.pop(msg.get("game"), None)
                    me.game = None
                    await send_to(me, {"type": "game_over", "text": "Too early - you lose."})
                    if other:
                        other.game = None
                        await award(other, DUEL_PRIZE, f"{me.name} jumped the gun")
                        await send_to(other, {"type": "game_over", "text": "They went early."})
                    continue

                d["done"] = True
                duels.pop(msg.get("game"), None)
                ms = int((time.monotonic() - d["at"]) * 1000)
                me.game = None
                await award(me, DUEL_PRIZE, f"Won the duel in {ms}ms")
                await send_to(me, {"type": "game_over", "text": f"You won - {ms}ms"})
                if other:
                    other.game = None
                    await send_to(other, {"type": "game_over",
                                          "text": f"{me.name} got there first ({ms}ms)"})

            # ---- tic-tac-toe -------------------------------------------
            elif kind == "ttt_move":
                gid = str(msg.get("game", ""))
                b = boards.get(gid)
                if not b or me.id not in b["players"] or b["turn"] != me.id:
                    continue
                try:
                    cell = int(msg.get("cell", -1))
                except (TypeError, ValueError):
                    continue
                if not 0 <= cell < 9 or b["cells"][cell]:
                    continue

                b["cells"][cell] = b["marks"][me.id]
                other_id = b["players"][1] if b["players"][0] == me.id else b["players"][0]
                b["turn"] = other_id
                win = ttt_winner(b["cells"])
                full = all(b["cells"])

                for pid in b["players"]:
                    p = members.get(pid)
                    if p:
                        await send_to(p, {"type": "ttt_state", "game": gid,
                                          "cells": b["cells"], "turn": b["turn"] == pid})
                if win or full:
                    boards.pop(gid, None)
                    other = members.get(other_id)
                    for p in (me, other):
                        if p:
                            p.game = None
                    if win:
                        await award(me, TTT_PRIZE, "Won at tic-tac-toe")
                        await send_to(me, {"type": "game_over", "text": "You won."})
                        if other:
                            await send_to(other, {"type": "game_over",
                                                  "text": f"{me.name} won that one."})
                    else:
                        for p in (me, other):
                            if p:
                                await award(p, TTT_DRAW, "Draw")
                                await send_to(p, {"type": "game_over", "text": "Draw."})

            # ---- voice: offer -----------------------------------------
            elif kind == "voice_offer":
                now = time.monotonic()
                if now - me.last_send < SEND_COOLDOWN:
                    await send_to(me, {"type": "error", "text": "Slow down a second."})
                    continue

                audio = msg.get("audio", "")
                try:
                    size = len(base64.b64decode(audio, validate=True))
                except Exception:
                    await send_to(me, {"type": "error",
                                       "text": "That recording didn't come through."})
                    continue
                if size == 0 or size > VOICE_MAX_BYTES:
                    await send_to(me, {"type": "error", "text": "Keep it under 15 seconds."})
                    continue
                if me.points < COST_VOICE:
                    await send_to(me, {"type": "error", "text": "Not enough points."})
                    continue

                me.points -= COST_VOICE
                me.last_send = now
                vid = secrets.token_hex(6)
                pending_voice[vid] = {"from": me.id, "audio": audio,
                                      "cost": COST_VOICE, "party": me.party}
                await send_to(me, {"type": "points", "points": me.points})
                await broadcast(me.party, {
                    "type": "voice_prompt", "voice_id": vid, "from": me.name,
                }, skip=me.id)
                await send_to(me, {"type": "system", "text": "Waiting for someone to accept..."})
                await push_roster(me.party)

            # ---- voice: answer ----------------------------------------
            elif kind == "voice_answer":
                vid = msg.get("voice_id")
                entry = pending_voice.get(vid)
                if not entry or entry["party"] != me.party:
                    continue
                sender = members.get(entry["from"])

                if msg.get("accept"):
                    await send_to(me, {"type": "voice_play", "audio": entry["audio"]})
                    if sender:
                        await send_to(sender, {"type": "system", "text": f"{me.name} accepted"})
                elif sender:
                    refund = int(entry["cost"] * VOICE_REFUND_ON_DECLINE)
                    sender.points += refund
                    await send_to(sender, {"type": "points", "points": sender.points})
                    await send_to(sender, {"type": "system",
                                           "text": f"{me.name} declined  (+{refund} back)"})
                    await push_roster(me.party)

    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        async with lock:
            members.pop(mid, None)
        for vid in [k for k, v in pending_voice.items() if v["from"] == mid]:
            pending_voice.pop(vid, None)
        await end_games_for(mid)
        await leave_party(me)


@app.websocket("/overlay")
async def overlay_endpoint(ws: WebSocket):
    """Read-only mirror for an always-on-top desktop window."""
    await ws.accept()
    token = None
    try:
        first = json.loads(await ws.receive_text())
        token = str(first.get("code", "")).strip()[:32]
        if not token:
            await ws.close()
            return

        mirrors.setdefault(token, []).append(ws)
        await ws.send_text(json.dumps({"type": "attached"}))

        while True:                     # the overlay never sends; just hold it open
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        if token and token in mirrors:
            try:
                mirrors[token].remove(ws)
            except ValueError:
                pass
            if not mirrors[token]:
                mirrors.pop(token, None)


# ---------------------------------------------------------------- client

CLIENT_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>YouThere?</title>
<style>
  :root{
    --ink:#0b0a10;
    --panel:#141220;
    --panel-2:#1c1930;
    --line:#2a2542;
    --dim:#7d7599;
    --paper:#f0ecfb;
    --shout:#ff2e88;
    --coin:#ffe066;
    --r:10px;
    --ease:cubic-bezier(.22,.61,.36,1);
  }
  *{box-sizing:border-box}
  html,body{height:100%}
  body{
    margin:0;background:var(--ink);color:var(--paper);overflow:hidden;
    font:15px/1.55 ui-monospace,"SF Mono",Menlo,Consolas,monospace;
    -webkit-font-smoothing:antialiased;
  }
  .display{font-family:"Haettenschweiler","Arial Narrow Bold",Impact,sans-serif;
    font-weight:400;letter-spacing:.01em;text-transform:uppercase}
  ::selection{background:var(--shout);color:#fff}

  /* ---------- controls ---------- */
  input,select,button{font:inherit;color:inherit}
  input,select{
    background:var(--panel-2);border:1px solid var(--line);border-radius:var(--r);
    padding:11px 13px;width:100%;
    transition:border-color .18s var(--ease),background .18s var(--ease);
  }
  input::placeholder{color:var(--dim)}
  input:hover,select:hover{border-color:#3a3358}
  input:focus,select:focus{outline:none;border-color:var(--shout);background:var(--panel)}
  button{
    background:var(--paper);color:var(--ink);border:1px solid transparent;
    border-radius:var(--r);padding:11px 17px;cursor:pointer;white-space:nowrap;
    transition:transform .12s var(--ease),background .18s var(--ease),
               color .18s var(--ease),border-color .18s var(--ease),opacity .18s;
  }
  button:hover{background:var(--shout);color:#fff}
  button:active{transform:scale(.96)}
  button.ghost{background:transparent;color:var(--paper);border-color:var(--line)}
  button.ghost:hover{background:var(--panel-2);color:var(--paper);border-color:#3a3358}
  button.on{background:var(--shout);color:#fff;border-color:var(--shout)}
  button:disabled{opacity:.35;pointer-events:none}
  button:focus-visible,input:focus-visible,select:focus-visible{
    outline:2px solid var(--shout);outline-offset:2px}
  .cost{opacity:.55;font-size:12px;margin-left:6px}

  /* ---------- screens ---------- */
  .screen{
    position:fixed;inset:0;padding:26px;
    opacity:0;visibility:hidden;transform:translateY(14px) scale(.985);
    transition:opacity .34s var(--ease),transform .34s var(--ease),visibility .34s;
  }
  .screen.on{opacity:1;visibility:visible;transform:none}
  .center{display:grid;place-content:center;justify-items:center;gap:14px;text-align:center}
  .w{width:min(420px,90vw)}

  h1.mark{font-size:clamp(60px,15vw,140px);margin:0;line-height:.82}
  h1.mark span{color:var(--shout)}
  .sub{color:var(--dim);margin:0}
  .err{color:var(--shout);min-height:20px;font-size:13px;margin:0}

  /* ---------- party browser ---------- */
  #browse{display:flex;flex-direction:column;align-items:center;gap:16px;height:100%}
  .head{display:flex;align-items:baseline;gap:12px;width:min(720px,94vw)}
  .head h2{margin:0;font-size:26px}
  .head .who{margin-left:auto;color:var(--dim);font-size:13px}
  .grid{width:min(720px,94vw);flex:1;overflow-y:auto;padding-right:4px;
    display:flex;flex-direction:column;gap:8px}
  .card{
    display:flex;align-items:center;gap:12px;padding:14px 16px;cursor:pointer;
    background:var(--panel);border:1px solid var(--line);border-radius:var(--r);
    transition:border-color .18s var(--ease),background .18s var(--ease),
               transform .18s var(--ease);
    animation:rise .3s var(--ease) both;
  }
  .card:hover{border-color:var(--shout);background:var(--panel-2);transform:translateX(3px)}
  .card .nm{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .card .meta{color:var(--dim);font-size:13px}
  .card .lockicon{color:var(--coin);font-size:11px}
  .empty{color:var(--dim);text-align:center;padding:44px 0}
  .empty b{color:var(--paper);display:block;margin-bottom:6px}
  #refresh.spin{color:var(--coin);border-color:var(--coin)}
  #listState{color:var(--dim);font-size:12px}
  @keyframes rise{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}

  .actions{display:flex;gap:8px;width:min(720px,94vw)}
  .actions>*{flex:1}

  /* ---------- changelog ---------- */
  .chip{background:transparent;border:1px solid var(--line);color:var(--dim);
    padding:4px 10px;font-size:11px;border-radius:99px;letter-spacing:.04em}
  .chip:hover{background:transparent;color:var(--coin);border-color:var(--coin)}
  #news{position:fixed;inset:0;z-index:65;display:grid;place-content:center;padding:24px;
    background:rgba(11,10,16,.75);backdrop-filter:blur(6px);
    opacity:0;visibility:hidden;transition:opacity .26s var(--ease),visibility .26s}
  #news.on{opacity:1;visibility:visible}
  .sheet.news{width:min(500px,92vw);max-height:76vh;gap:14px}
  .releases{overflow-y:auto;display:flex;flex-direction:column;gap:18px;padding-right:6px}
  .rel{animation:rise .3s var(--ease) both}
  .relhead{display:flex;align-items:baseline;gap:10px;margin-bottom:6px}
  .ver{color:var(--coin);font-size:12px;letter-spacing:.1em}
  .reltitle{color:var(--paper);font-size:15px}
  .rel ul{margin:0;padding-left:18px;color:var(--dim);font-size:13px;line-height:1.65}
  .rel:first-child .reltitle{color:var(--shout)}

  /* ---------- modal ---------- */
  #modal{position:fixed;inset:0;z-index:60;display:grid;place-content:center;padding:24px;
    background:rgba(11,10,16,.72);backdrop-filter:blur(6px);
    opacity:0;visibility:hidden;transition:opacity .26s var(--ease),visibility .26s}
  #modal.on{opacity:1;visibility:visible}
  .sheet{width:min(400px,92vw);background:var(--panel);border:1px solid var(--line);
    border-radius:14px;padding:22px;display:flex;flex-direction:column;gap:11px;
    transform:translateY(12px) scale(.97);transition:transform .3s var(--ease)}
  #modal.on .sheet{transform:none}
  .sheet h3{margin:0;font-size:22px}
  .sheet .row{display:flex;gap:8px}
  .sheet .row>*{flex:1}
  label.check{display:flex;align-items:center;gap:9px;color:var(--dim);cursor:pointer;
    font-size:13px;user-select:none}
  label.check input{width:auto;accent-color:var(--shout)}

  /* ---------- room ---------- */
  #s-room{padding:0;display:grid;grid-template-columns:270px 1fr;height:100%}
  @media(max-width:760px){#s-room{grid-template-columns:1fr;grid-template-rows:auto 1fr}}

  aside{background:var(--panel);border-right:1px solid var(--line);padding:18px;
    overflow-y:auto;display:flex;flex-direction:column;gap:6px;min-height:0}
  .eyebrow{font-size:10px;letter-spacing:.2em;color:var(--dim);margin:16px 0 8px}
  .partyname{font-size:20px;line-height:1.1;margin:0}
  .code{color:var(--dim);font-size:12px;letter-spacing:.12em}
  .who-row{display:flex;align-items:center;gap:8px;padding:7px 0;
    border-bottom:1px solid var(--line);animation:rise .26s var(--ease) both}
  .who-row .nm{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .who-row .pts{color:var(--coin);font-size:12px}
  .badge{font-size:9px;letter-spacing:.1em;color:var(--ink);background:var(--dim);
    padding:1px 5px;border-radius:3px}
  .icon{width:15px;text-align:center;font-size:12px;color:var(--shout);
    opacity:0;transition:opacity .2s var(--ease)}
  .icon.show{opacity:1}
  #meter{height:3px;background:var(--line);border-radius:2px;overflow:hidden;margin-top:8px}
  #meter i{display:block;height:100%;width:0;background:var(--coin);
    transition:width .07s linear}
  .side-actions{display:flex;gap:8px;margin-top:8px}
  .side-actions>*{flex:1}
  .spacer{flex:1;min-height:16px}
  aside select+select{margin-top:6px}

  main{position:relative;display:flex;flex-direction:column;justify-content:flex-end;
    padding:22px;gap:12px;overflow:hidden;min-height:0}

  /* ---------- the rail ---------- */
  #rail{position:absolute;top:16px;right:16px;width:min(340px,74vw);z-index:20;
    display:flex;flex-direction:column;gap:9px;pointer-events:none}
  .banner{background:var(--paper);color:var(--ink);padding:10px 13px;border-radius:var(--r);
    border-left:5px solid var(--shout);transform-origin:top right;
    box-shadow:0 12px 30px rgba(0,0,0,.45);
    animation:slam .5s cubic-bezier(.2,1.4,.35,1) both}
  .banner.poke{background:var(--shout);color:#fff;border-left-color:var(--paper)}
  .banner.out{animation:slip .45s var(--ease) forwards}
  .banner b{display:block;font-size:10px;letter-spacing:.14em;opacity:.6;text-transform:uppercase}
  .banner .msg{font-size:17px;line-height:1.25;word-break:break-word}
  @keyframes slam{
    0%{opacity:0;transform:translateX(115%) rotate(3deg)}
    65%{opacity:1;transform:translateX(-5px) rotate(-1deg)}
    100%{opacity:1;transform:none}
  }
  @keyframes slip{to{opacity:0;transform:translateX(26px) scale(.97)}}

  #log{color:var(--dim);font-size:13px;max-height:34vh;overflow-y:auto}
  #log div{padding:1px 0;animation:rise .24s var(--ease) both}

  .bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
  .bar input{flex:1;min-width:170px}
  #wallet{color:var(--coin);font-size:13px;padding:0 4px;
    transition:transform .2s var(--ease)}
  #wallet.bump{transform:scale(1.18)}

  /* ---------- accept prompt ---------- */
  #prompt{position:absolute;inset:0;z-index:40;display:grid;place-content:center;
    gap:20px;text-align:center;padding:24px;background:rgba(11,10,16,.93);
    backdrop-filter:blur(4px);
    opacity:0;visibility:hidden;transition:opacity .26s var(--ease),visibility .26s}
  #prompt.on{opacity:1;visibility:visible}
  #prompt .q{font-size:clamp(30px,6vw,56px);line-height:1;
    transform:translateY(10px);transition:transform .32s var(--ease)}
  #prompt.on .q{transform:none}
  .prow{display:flex;gap:10px;justify-content:center}

  /* ---------- race (everyone) ---------- */
$("#gRace").onclick = () => send({ type: "race_start" });

function raceWait(who) {
  stageMode = "race";
  openStage("Race", who + " started a race - wait for green");
  $("#light").className = "show wait";
  $("#light").textContent = "wait...";
}
function raceGo() {
  if (stageMode !== "race") return;
  $("#light").className = "show go";
  $("#light").textContent = "NOW";
}
function raceOver(m) {
  $("#light").className = "";
  stageMode = null;
  $("#stageMsg").textContent = m.winner + " took it in " + m.ms + "ms  (+" + m.pot + ")";
  setTimeout(() => { if (!stageMode) closeStage(); }, 2600);
}

/* ---------- live voice: mesh WebRTC ---------- */
const ICE = { iceServers: [{ urls: "stun:stun.l.google.com:19302" }] };
const peers = {};          // peer id -> { pc, audio }

function voiceState() {
  const n = Object.keys(peers).length;
  $("#voiceState").textContent =
    !mediaStream ? "voice off - no mic"
    : deafened ? "deafened"
    : n ? "voice on - " + n + " connected"
    : "voice on - waiting for others";
}

function makePeer(id, initiator) {
  if (peers[id]) return peers[id];
  const pc = new RTCPeerConnection(ICE);
  const audio = new Audio();
  audio.autoplay = true;
  peers[id] = { pc, audio };

  if (mediaStream) mediaStream.getAudioTracks().forEach(t => pc.addTrack(t, mediaStream));

  pc.onicecandidate = e => {
    if (e.candidate) send({ type: "rtc", to: id, data: { ice: e.candidate } });
  };
  pc.ontrack = e => {
    audio.srcObject = e.streams[0];
    audio.muted = deafened;
    applySink(audio);
    audio.play().catch(() => {});
    voiceState();
  };
  pc.onconnectionstatechange = () => {
    if (["failed", "closed", "disconnected"].includes(pc.connectionState)) dropPeer(id);
  };

  if (initiator) {
    pc.onnegotiationneeded = async () => {
      try {
        const offer = await pc.createOffer();
        await pc.setLocalDescription(offer);
        send({ type: "rtc", to: id, data: { sdp: pc.localDescription } });
      } catch (e) {}
    };
  }
  return peers[id];
}

async function onSignal(m) {
  const id = m.from, d = m.data || {};
  const p = makePeer(id, false);
  try {
    if (d.sdp) {
      await p.pc.setRemoteDescription(new RTCSessionDescription(d.sdp));
      if (d.sdp.type === "offer") {
        const answer = await p.pc.createAnswer();
        await p.pc.setLocalDescription(answer);
        send({ type: "rtc", to: id, data: { sdp: p.pc.localDescription } });
      }
    } else if (d.ice) {
      await p.pc.addIceCandidate(new RTCIceCandidate(d.ice));
    }
  } catch (e) {}
}

function dropPeer(id) {
  const p = peers[id];
  if (!p) return;
  try { p.pc.close(); } catch (e) {}
  try { p.audio.srcObject = null; } catch (e) {}
  delete peers[id];
  voiceState();
}

function dropAllPeers() {
  Object.keys(peers).forEach(dropPeer);
}

// whoever has the lower id makes the offer, so two people never both call
function syncPeers(list) {
  if (!mediaStream) return;
  const ids = list.map(p => p.id).filter(id => id !== me.id);
  ids.forEach(id => {
    if (!peers[id] && me.id < id) makePeer(id, true);
  });
  Object.keys(peers).forEach(id => { if (!ids.includes(id)) dropPeer(id); });
  voiceState();
}

async function applySink(el) {
  const spk = $("#spk");
  if (el.setSinkId && !spk.disabled && spk.value) {
    try { await el.setSinkId(spk.value); } catch (e) {}
  }
}

/* ---------- chat ---------- */
  #chat{flex:1;overflow-y:auto;display:flex;flex-direction:column;
    justify-content:flex-end;gap:2px;padding-right:6px}
  .line{animation:rise .24s var(--ease) both;word-break:break-word}
  .line .nm{color:var(--shout);margin-right:7px}
  .line.mine .nm{color:var(--coin)}
  .line.sys{color:var(--dim);font-size:13px}
  .hintline{color:var(--dim);font-size:11px;margin-top:7px;line-height:1.35}
  .who-row{cursor:pointer;border-radius:6px;padding-left:4px;
    transition:background .15s var(--ease)}
  .who-row:hover{background:var(--panel-2)}
  .who-row.self{cursor:default}
  .who-row.self:hover{background:transparent}

  /* ---------- games ---------- */
  #stage,#picker{position:absolute;inset:0;z-index:45;display:grid;place-content:center;
    justify-items:center;gap:20px;text-align:center;padding:24px;
    background:rgba(11,10,16,.95);backdrop-filter:blur(4px);
    opacity:0;visibility:hidden;transition:opacity .26s var(--ease),visibility .26s}
  #stage.on,#picker.on{opacity:1;visibility:visible}
  #stage .q,#picker .q{font-size:clamp(24px,5vw,44px);line-height:1.05;
    transform:translateY(10px);transition:transform .3s var(--ease)}
  #stage.on .q,#picker.on .q{transform:none}
  #light{width:min(320px,70vw);height:150px;border-radius:14px;display:none;
    place-content:center;font-size:19px;cursor:pointer;user-select:none;
    background:var(--panel-2);border:1px solid var(--line);
    transition:background .12s linear,border-color .12s linear}
  #light.show{display:grid}
  #light.wait{background:#3a1020;border-color:#5c1a33;color:#ffb4cf}
  #light.go{background:#12c96b;border-color:#12c96b;color:#04240f}
  #stageMsg{color:var(--dim);min-height:22px}
  #board{display:none;grid-template-columns:repeat(3,84px);gap:6px}
  #board.show{display:grid}
  .cell{height:84px;display:grid;place-content:center;font-size:38px;cursor:pointer;
    background:var(--panel-2);border:1px solid var(--line);border-radius:10px;
    transition:background .15s var(--ease),border-color .15s var(--ease)}
  .cell:hover{border-color:var(--shout)}
  .cell.taken{cursor:default}
  .cell.taken:hover{border-color:var(--line)}
  .cell.x{color:var(--shout)}
  .cell.o{color:var(--coin)}

  /* ---------- toast ---------- */
  #toast{position:fixed;bottom:22px;left:50%;z-index:70;background:var(--shout);color:#fff;
    padding:10px 16px;border-radius:var(--r);font-size:14px;
    transform:translate(-50%,20px);opacity:0;pointer-events:none;
    transition:opacity .25s var(--ease),transform .25s var(--ease)}
  #toast.on{opacity:1;transform:translate(-50%,0)}

  ::-webkit-scrollbar{width:8px}
  ::-webkit-scrollbar-thumb{background:var(--line);border-radius:4px}
  ::-webkit-scrollbar-track{background:transparent}

  @media(prefers-reduced-motion:reduce){
    *,*::before,*::after{animation-duration:.01ms!important;transition-duration:.01ms!important}
  }
</style>
</head>
<body>

<!-- 1. name ---------------------------------------------------------- -->
<section class="screen center on" id="s-name">
  <h1 class="mark display">You<br>There<span>?</span></h1>
  <p class="sub">Earn points. Spend them interrupting everyone.</p>
  <div class="w"><input id="name" placeholder="what should we call you" maxlength="20" autocomplete="off"></div>
  <div class="w"><button id="go" style="width:100%">Continue</button></div>
  <p class="err" id="nameErr"></p>
</section>

<!-- 2. party browser ------------------------------------------------- -->
<section class="screen" id="s-browse">
  <div id="browse">
    <div class="head">
      <h2 class="display">Parties</h2>
      <button class="chip" id="whatsnew">v__VERSION__ · what's new</button>
      <span class="who" id="listState"></span>
      <span class="who" id="youAre"></span>
    </div>
    <div class="grid" id="list"></div>
    <div class="actions">
      <button id="newParty">Start a party</button>
      <button class="ghost" id="byCode">Join with a code</button>
      <button class="ghost" id="refresh" style="flex:0 0 auto">Refresh</button>
    </div>
  </div>
</section>

<!-- 3. room ---------------------------------------------------------- -->
<section class="screen" id="s-room">
  <aside>
    <div>
      <h2 class="partyname display" id="pName"></h2>
      <div class="code" id="pCode"></div>
    </div>

    <div class="eyebrow">IN THE ROOM</div>
    <div id="roster"></div>

    <div class="eyebrow">EARN POINTS</div>
    <button class="ghost" id="gReflex">Reflex test</button>
    <button class="ghost" id="gRace" style="margin-top:6px">Race everyone</button>
    <div class="hintline">Click a name above to challenge them</div>

    <div class="eyebrow">YOUR AUDIO</div>
    <div class="hintline" id="voiceState" style="margin:0 0 8px">voice off</div>
    <select id="mic" title="Microphone"></select>
    <select id="spk" title="Output"></select>
    <div id="meter"><i></i></div>
    <div class="side-actions">
      <button class="ghost" id="mute">Mute</button>
      <button class="ghost" id="deaf">Deafen</button>
    </div>

    <div class="spacer"></div>
    <button class="ghost" id="leave">Leave party</button>
  </aside>

  <main>
    <div id="rail"></div>
    <div id="chat"></div>
    <div class="bar">
      <input id="chatInput" placeholder="chat to the room" maxlength="200">
      <button id="chatSend">Chat<span class="cost">free</span></button>
    </div>
    <div class="bar">
      <button id="poke">are you there?<span class="cost">free</span></button>
      <input id="say" placeholder="put it on everyone's screen" maxlength="80">
      <button id="send">Shout<span class="cost">10</span></button>
      <button class="ghost" id="voice">Record<span class="cost">100</span></button>
      <span id="wallet"></span>
    </div>

    <div id="prompt">
      <div class="q display" id="pq"></div>
      <div class="prow">
        <button id="acc">Accept</button>
        <button class="ghost" id="dec">Decline</button>
      </div>
    </div>

    <div id="stage">
      <div class="q display" id="stageTitle"></div>
      <div id="light"></div>
      <div id="board"></div>
      <div id="stageMsg"></div>
      <button class="ghost" id="stageClose">Close</button>
    </div>

    <div id="picker">
      <div class="q display" id="pickerName"></div>
      <div class="prow">
        <button id="chDuel">Reaction duel</button>
        <button id="chTtt">Tic-tac-toe</button>
        <button class="ghost" id="chCancel">Cancel</button>
      </div>
    </div>
  </main>
</section>

<!-- changelog --------------------------------------------------------- -->
<div id="news">
  <div class="sheet news">
    <h3 class="display">What's new</h3>
    <div class="releases">__CHANGELOG__</div>
    <button id="newsClose">Close</button>
  </div>
</div>

<!-- modal ------------------------------------------------------------ -->
<div id="modal">
  <div class="sheet">
    <h3 class="display" id="mTitle"></h3>
    <input id="mField" autocomplete="off">
    <input id="mPass" type="password" autocomplete="new-password">
    <label class="check" id="mLockWrap"><input type="checkbox" id="mLock"> Lock it with a password</label>
    <p class="err" id="mErr"></p>
    <div class="row">
      <button class="ghost" id="mCancel">Cancel</button>
      <button id="mOk">Go</button>
    </div>
  </div>
</div>

<div id="toast"></div>

<script>
const $ = s => document.querySelector(s);
const pairToken = new URLSearchParams(location.search).get("t") || "";
let ws, me = { id: null, name: "", points: 0 }, party = null;
let muted = false, deafened = false, mutedBeforeDeafen = false;
let mediaStream = null, recorder = null, chunks = [], recording = false, audioReady = false;
const queue = [];

/* ---------- helpers ---------- */
function show(id) {
  document.querySelectorAll(".screen").forEach(s => s.classList.toggle("on", s.id === id));
}
let toastTimer;
function toast(t) {
  $("#toast").textContent = t;
  $("#toast").classList.add("on");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => $("#toast").classList.remove("on"), 2600);
}
function log(t) { line(t, null, false); }

function line(text, from, mine) {
  const d = document.createElement("div");
  d.className = "line" + (from ? (mine ? " mine" : "") : " sys");
  if (from) {
    const n = document.createElement("span");
    n.className = "nm";
    n.textContent = from;
    d.append(n);
  }
  d.append(document.createTextNode(text));
  $("#chat").append(d);
  $("#chat").scrollTop = 1e6;
  while ($("#chat").children.length > 120) $("#chat").firstChild.remove();
}

/* ---------- connection ---------- */
connect();
function connect() {
  ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws");
  ws.onmessage = e => handle(JSON.parse(e.data));
  ws.onclose = () => toast("Lost the connection to the host.");
}
const send = o => ws && ws.readyState === 1 && ws.send(JSON.stringify(o));

function handle(m) {
  switch (m.type) {
    case "hello":
      me.id = m.id;
      if (pairToken) send({ type: "pair", token: pairToken });
      break;
    case "parties": drawParties(m.parties); break;
    case "named":
      me.name = m.name;
      $("#youAre").textContent = "you are " + m.name;
      show("s-browse");
      startPolling();
      break;
    case "joined":
      party = m.party;
      me.points = m.you.points;
      $("#pName").textContent = party.name;
      $("#pCode").textContent = "CODE " + party.code + (party.locked ? "  \u00b7  LOCKED" : "");
      $("#chat").innerHTML = "";
      $("#rail").innerHTML = "";
      wallet();
      closeModal();
      stopPolling();
      show("s-room");
      setupAudio();
      break;
    case "left": party = null; show("s-browse"); startPolling(); break;
    case "join_error": modalErr(m.text); break;
    case "roster": drawRoster(m.members, m.host); break;
    case "points": me.points = m.points; wallet(true); break;
    case "banner": banner(m.from, m.text, m.poke); break;
    case "system": log(m.text); break;
    case "error": toast(m.text); break;
    case "chat": line(m.text, m.from, m.id === me.id); break;
    case "rtc": onSignal(m); break;
    case "race_wait": raceWait(m.who); break;
    case "race_go": raceGo(); break;
    case "race_over": raceOver(m); break;
    case "invite": queue.push(m); nextPrompt(); break;
    case "reflex_wait": reflexWait(); break;
    case "reflex_go": reflexGo(); break;
    case "reflex_result": reflexResult(m); break;
    case "duel_start": duelStart(m); break;
    case "duel_go": duelGo(m); break;
    case "ttt_start": tttStart(m); break;
    case "ttt_state": tttState(m); break;
    case "game_over": gameOver(m.text); break;
    case "voice_prompt": queue.push(m); nextPrompt(); break;
    case "voice_play": play(m.audio); break;
  }
}

/* ---------- 1. name ---------- */
$("#go").onclick = setName;
$("#name").addEventListener("keydown", e => e.key === "Enter" && setName());
function setName() {
  const n = $("#name").value.trim();
  if (!n) { $("#nameErr").textContent = "Pick a name first."; return; }
  $("#nameErr").textContent = "";
  send({ type: "name", name: n });
}

/* ---------- 2. party browser ---------- */
function drawParties(list) {
  const box = $("#list");
  box.innerHTML = "";
  const stamp = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  $("#listState").textContent = "checked " + stamp;

  if (!list.length) {
    box.innerHTML = "<div class='empty'><b>No parties running.</b>" +
      "Start one, or use a code if someone's party is hidden.</div>";
    lastCount = 0;
    return;
  }
  lastCount = list.length;
  list.forEach((p, i) => {
    const c = document.createElement("div");
    c.className = "card";
    c.style.animationDelay = (i * 28) + "ms";
    c.innerHTML =
      `<span class="lockicon">${p.locked ? "\u25CF" : "\u25CB"}</span>` +
      `<span class="nm"></span>` +
      `<span class="meta">${p.count}/${p.max}</span>`;
    c.querySelector(".nm").textContent = p.name;
    c.onclick = () => p.locked ? openModal("password", p) : send({ type: "join", code: p.code });
    box.append(c);
  });
}

/* ---------- modal ---------- */
let modalMode = null, modalParty = null;
function openModal(mode, p) {
  modalMode = mode;
  modalParty = p || null;
  const field = $("#mField"), pass = $("#mPass"), lockWrap = $("#mLockWrap");
  $("#mErr").textContent = "";
  pass.value = "";

  if (mode === "create") {
    $("#mTitle").textContent = "Start a party";
    field.style.display = ""; field.placeholder = "party name"; field.value = "";
    lockWrap.style.display = ""; $("#mLock").checked = false;
    pass.style.display = "none"; pass.placeholder = "password";
    $("#mOk").textContent = "Create";
  } else if (mode === "code") {
    $("#mTitle").textContent = "Join with a code";
    field.style.display = ""; field.placeholder = "party code"; field.value = "";
    lockWrap.style.display = "none";
    pass.style.display = ""; pass.placeholder = "password (if it has one)";
    $("#mOk").textContent = "Join";
  } else {
    $("#mTitle").textContent = p.name;
    field.style.display = "none";
    lockWrap.style.display = "none";
    pass.style.display = ""; pass.placeholder = "password";
    $("#mOk").textContent = "Join";
  }
  $("#modal").classList.add("on");
  setTimeout(() => (mode === "password" ? pass : field).focus(), 80);
}
const closeModal = () => $("#modal").classList.remove("on");
const modalErr = t => { $("#mErr").textContent = t; };

let pollTimer = null, lastCount = -1;

function refresh(manual) {
  if (!ws || ws.readyState !== 1) {
    $("#listState").textContent = "not connected";
    return;
  }
  send({ type: "list" });
  if (manual) {
    const b = $("#refresh");
    b.classList.add("spin");
    setTimeout(() => b.classList.remove("spin"), 450);
  }
}

function startPolling() {
  stopPolling();
  refresh(false);
  pollTimer = setInterval(() => refresh(false), 4000);
}
function stopPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = null;
}

const VERSION = "__VERSION__";
$("#whatsnew").onclick = () => $("#news").classList.add("on");
$("#newsClose").onclick = () => $("#news").classList.remove("on");

$("#refresh").onclick = () => refresh(true);
$("#newParty").onclick = () => openModal("create");
$("#byCode").onclick = () => openModal("code");
$("#mCancel").onclick = closeModal;
$("#mLock").onchange = e => {
  $("#mPass").style.display = e.target.checked ? "" : "none";
  if (e.target.checked) $("#mPass").focus();
};
$("#mOk").onclick = submitModal;
[$("#mField"), $("#mPass")].forEach(el =>
  el.addEventListener("keydown", e => e.key === "Enter" && submitModal()));
addEventListener("keydown", e => {
  if (e.key === "Escape") { closeModal(); $("#news").classList.remove("on"); }
});

function submitModal() {
  if (modalMode === "create") {
    const locked = $("#mLock").checked;
    if (locked && !$("#mPass").value) return modalErr("Set a password or untick the box.");
    send({ type: "create", name: $("#mField").value.trim(),
           password: locked ? $("#mPass").value : "" });
  } else if (modalMode === "code") {
    const code = $("#mField").value.trim();
    if (!code) return modalErr("Enter the code.");
    send({ type: "join", code, password: $("#mPass").value });
  } else {
    send({ type: "join", code: modalParty.code, password: $("#mPass").value });
  }
}

/* ---------- 3. room ---------- */
$("#leave").onclick = () => {
  dropAllPeers();
  if (mediaStream) { mediaStream.getTracks().forEach(t => t.stop()); mediaStream = null; }
  audioReady = false;
  send({ type: "leave" });
};

function drawRoster(list, host) {
  syncPeers(list);
  const box = $("#roster");
  box.innerHTML = "";
  list.forEach((p, i) => {
    const row = document.createElement("div");
    row.className = "who-row";
    row.style.animationDelay = (i * 22) + "ms";
    row.innerHTML =
      `<span class="icon ${p.deafened ? "show" : ""}">\u2298</span>` +
      `<span class="icon ${p.muted ? "show" : ""}">\u2715</span>` +
      `<span class="nm"></span>` +
      (p.id === host ? `<span class="badge">HOST</span>` : "") +
      `<span class="pts">${p.points}</span>`;
    row.querySelector(".nm").textContent = p.name + (p.id === me.id ? " (you)" : "");
    if (p.id === me.id) row.classList.add("self");
    else row.onclick = () => openPicker(p);
    box.append(row);
  });
}

function wallet(bump) {
  const w = $("#wallet");
  w.textContent = me.points + " pts";
  if (bump) { w.classList.add("bump"); setTimeout(() => w.classList.remove("bump"), 210); }
}

function banner(from, text, poke) {
  const el = document.createElement("div");
  el.className = "banner" + (poke ? " poke" : "");
  el.innerHTML = "<b></b><div class='msg'></div>";
  el.querySelector("b").textContent = from;
  el.querySelector(".msg").textContent = text;
  $("#rail").prepend(el);
  while ($("#rail").children.length > 3) retire($("#rail").lastChild);
  setTimeout(() => retire(el), 7800);
}
function retire(el) {
  if (!el || el.classList.contains("out")) return;
  el.classList.add("out");
  setTimeout(() => el.remove(), 460);
}

$("#poke").onclick = () => send({ type: "text", poke: true });
$("#send").onclick = say;
$("#say").addEventListener("keydown", e => e.key === "Enter" && say());
function say() {
  const t = $("#say").value.trim();
  if (!t) return;
  send({ type: "text", text: t });
  $("#say").value = "";
}

/* ---------- audio devices ---------- */
async function setupAudio() {
  if (audioReady) return;
  try {
    mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (e) {
    toast("No mic access \u2014 text only.");
    $("#voice").disabled = true;
    $("#mic").disabled = $("#spk").disabled = true;
    return;
  }
  audioReady = true;
  mediaStream.getAudioTracks().forEach(t => t.enabled = !muted);
  voiceState();
  await listDevices();
  navigator.mediaDevices.ondevicechange = listDevices;
  meter();
  $("#mic").onchange = swapMic;
}

async function listDevices() {
  const devs = await navigator.mediaDevices.enumerateDevices();
  fill($("#mic"), devs.filter(d => d.kind === "audioinput"), "Microphone");
  const outs = devs.filter(d => d.kind === "audiooutput");
  const spk = $("#spk");
  if (!("setSinkId" in HTMLMediaElement.prototype) || !outs.length) {
    spk.innerHTML = "<option>System default output</option>";
    spk.disabled = true;
  } else {
    fill(spk, outs, "Output");
    spk.onchange = () => Object.values(peers).forEach(p => applySink(p.audio));
  }
}

function fill(sel, devs, label) {
  const keep = sel.value;
  sel.innerHTML = "";
  devs.forEach((d, i) => {
    const o = document.createElement("option");
    o.value = d.deviceId;
    o.textContent = d.label || `${label} ${i + 1}`;
    sel.append(o);
  });
  if (keep) sel.value = keep;
}

async function swapMic() {
  mediaStream.getTracks().forEach(t => t.stop());
  mediaStream = await navigator.mediaDevices.getUserMedia({
    audio: { deviceId: { exact: $("#mic").value } }
  });
  const track = mediaStream.getAudioTracks()[0];
  track.enabled = !muted;
  // hand the new track to everyone already connected, no reconnect needed
  Object.values(peers).forEach(p => {
    const sender = p.pc.getSenders().find(s => s.track && s.track.kind === "audio");
    if (sender) sender.replaceTrack(track).catch(() => {});
  });
  meter();
}

let meterCtx, meterRunning = false;
function meter() {
  if (!meterCtx) meterCtx = new AudioContext();
  const an = meterCtx.createAnalyser();
  an.fftSize = 512;
  meterCtx.createMediaStreamSource(mediaStream).connect(an);
  const buf = new Uint8Array(an.frequencyBinCount);
  const bar = $("#meter i");
  if (meterRunning) return;
  meterRunning = true;
  (function tick() {
    if (!mediaStream) { bar.style.width = "0%"; meterRunning = false; return; }
    an.getByteTimeDomainData(buf);
    let peak = 0;
    for (const v of buf) peak = Math.max(peak, Math.abs(v - 128));
    bar.style.width = (muted ? 0 : Math.min(100, peak * 1.7)) + "%";
    requestAnimationFrame(tick);
  })();
}

/* ---------- mute / deafen ---------- */
$("#mute").onclick = () => setState(!muted, deafened);
$("#deaf").onclick = () => deafened
  ? setState(mutedBeforeDeafen, false)
  : (mutedBeforeDeafen = muted, setState(true, true));

function setState(m, d) {
  deafened = d;
  muted = d ? true : m;
  if (mediaStream) mediaStream.getAudioTracks().forEach(t => t.enabled = !muted);
  Object.values(peers).forEach(p => { p.audio.muted = deafened; });
  voiceState();
  $("#mute").classList.toggle("on", muted);
  $("#deaf").classList.toggle("on", deafened);
  $("#mute").textContent = muted ? "Muted" : "Mute";
  $("#deaf").textContent = deafened ? "Deafened" : "Deafen";
  send({ type: "state", muted, deafened });
}

/* ---------- recording ---------- */
$("#voice").onclick = () => {
  if (!mediaStream) return toast("No mic.");
  if (recording) return stopRec();
  chunks = [];
  recorder = new MediaRecorder(mediaStream);
  recorder.ondataavailable = e => chunks.push(e.data);
  recorder.onstop = sendRec;
  recorder.start();
  recording = true;
  $("#voice").textContent = "Stop";
  $("#voice").classList.add("on");
  setTimeout(() => recording && stopRec(), 15000);
};
function stopRec() {
  recording = false;
  recorder.stop();
  $("#voice").innerHTML = "Record<span class='cost'>100</span>";
  $("#voice").classList.remove("on");
}
async function sendRec() {
  const blob = new Blob(chunks, { type: "audio/webm" });
  const b64 = await new Promise(r => {
    const fr = new FileReader();
    fr.onload = () => r(fr.result.split(",")[1]);
    fr.readAsDataURL(blob);
  });
  send({ type: "voice_offer", audio: b64 });
}

/* ---------- accept / decline ---------- */
function nextPrompt() {
  if ($("#prompt").classList.contains("on") || !queue.length) return;
  const m = queue[0];
  $("#pq").textContent = m.type === "invite"
    ? m.from + " wants a " + (m.game === "ttt" ? "game of tic-tac-toe." : "reaction duel.")
    : m.from + " recorded something.";
  $("#prompt").classList.add("on");
}
$("#acc").onclick = () => answer(true);
$("#dec").onclick = () => answer(false);
function answer(ok) {
  const m = queue.shift();
  if (m.type === "invite") send({ type: "invite_answer", invite: m.invite, accept: ok });
  else send({ type: "voice_answer", voice_id: m.voice_id, accept: ok });
  $("#prompt").classList.remove("on");
  setTimeout(nextPrompt, 340);
}
async function play(b64) {
  const a = new Audio("data:audio/webm;base64," + b64);
  const spk = $("#spk");
  if (a.setSinkId && !spk.disabled && spk.value) {
    try { await a.setSinkId(spk.value); } catch (e) {}
  }
  a.play();
}

/* ---------- race (everyone) ---------- */
$("#gRace").onclick = () => send({ type: "race_start" });

function raceWait(who) {
  stageMode = "race";
  openStage("Race", who + " started a race - wait for green");
  $("#light").className = "show wait";
  $("#light").textContent = "wait...";
}
function raceGo() {
  if (stageMode !== "race") return;
  $("#light").className = "show go";
  $("#light").textContent = "NOW";
}
function raceOver(m) {
  $("#light").className = "";
  stageMode = null;
  $("#stageMsg").textContent = m.winner + " took it in " + m.ms + "ms  (+" + m.pot + ")";
  setTimeout(() => { if (!stageMode) closeStage(); }, 2600);
}

/* ---------- live voice: mesh WebRTC ---------- */
const ICE = { iceServers: [{ urls: "stun:stun.l.google.com:19302" }] };
const peers = {};          // peer id -> { pc, audio }

function voiceState() {
  const n = Object.keys(peers).length;
  $("#voiceState").textContent =
    !mediaStream ? "voice off - no mic"
    : deafened ? "deafened"
    : n ? "voice on - " + n + " connected"
    : "voice on - waiting for others";
}

function makePeer(id, initiator) {
  if (peers[id]) return peers[id];
  const pc = new RTCPeerConnection(ICE);
  const audio = new Audio();
  audio.autoplay = true;
  peers[id] = { pc, audio };

  if (mediaStream) mediaStream.getAudioTracks().forEach(t => pc.addTrack(t, mediaStream));

  pc.onicecandidate = e => {
    if (e.candidate) send({ type: "rtc", to: id, data: { ice: e.candidate } });
  };
  pc.ontrack = e => {
    audio.srcObject = e.streams[0];
    audio.muted = deafened;
    applySink(audio);
    audio.play().catch(() => {});
    voiceState();
  };
  pc.onconnectionstatechange = () => {
    if (["failed", "closed", "disconnected"].includes(pc.connectionState)) dropPeer(id);
  };

  if (initiator) {
    pc.onnegotiationneeded = async () => {
      try {
        const offer = await pc.createOffer();
        await pc.setLocalDescription(offer);
        send({ type: "rtc", to: id, data: { sdp: pc.localDescription } });
      } catch (e) {}
    };
  }
  return peers[id];
}

async function onSignal(m) {
  const id = m.from, d = m.data || {};
  const p = makePeer(id, false);
  try {
    if (d.sdp) {
      await p.pc.setRemoteDescription(new RTCSessionDescription(d.sdp));
      if (d.sdp.type === "offer") {
        const answer = await p.pc.createAnswer();
        await p.pc.setLocalDescription(answer);
        send({ type: "rtc", to: id, data: { sdp: p.pc.localDescription } });
      }
    } else if (d.ice) {
      await p.pc.addIceCandidate(new RTCIceCandidate(d.ice));
    }
  } catch (e) {}
}

function dropPeer(id) {
  const p = peers[id];
  if (!p) return;
  try { p.pc.close(); } catch (e) {}
  try { p.audio.srcObject = null; } catch (e) {}
  delete peers[id];
  voiceState();
}

function dropAllPeers() {
  Object.keys(peers).forEach(dropPeer);
}

// whoever has the lower id makes the offer, so two people never both call
function syncPeers(list) {
  if (!mediaStream) return;
  const ids = list.map(p => p.id).filter(id => id !== me.id);
  ids.forEach(id => {
    if (!peers[id] && me.id < id) makePeer(id, true);
  });
  Object.keys(peers).forEach(id => { if (!ids.includes(id)) dropPeer(id); });
  voiceState();
}

async function applySink(el) {
  const spk = $("#spk");
  if (el.setSinkId && !spk.disabled && spk.value) {
    try { await el.setSinkId(spk.value); } catch (e) {}
  }
}

/* ---------- chat ---------- */
$("#chatSend").onclick = sendChat;
$("#chatInput").addEventListener("keydown", e => e.key === "Enter" && sendChat());
function sendChat() {
  const t = $("#chatInput").value.trim();
  if (!t) return;
  send({ type: "chat", text: t });
  $("#chatInput").value = "";
}

/* ---------- challenge picker ---------- */
let pickTarget = null;
function openPicker(p) {
  pickTarget = p;
  $("#pickerName").textContent = "Challenge " + p.name;
  $("#picker").classList.add("on");
}
const closePicker = () => $("#picker").classList.remove("on");
$("#chCancel").onclick = closePicker;
$("#chDuel").onclick = () => { send({ type: "challenge", to: pickTarget.id, game: "duel" }); closePicker(); };
$("#chTtt").onclick  = () => { send({ type: "challenge", to: pickTarget.id, game: "ttt" }); closePicker(); };

/* ---------- game stage ---------- */
let stageMode = null, duelId = null, tttId = null, myMark = "";
function openStage(title, msg) {
  $("#stageTitle").textContent = title;
  $("#stageMsg").textContent = msg || "";
  $("#light").className = "";
  $("#board").className = "";
  $("#stage").classList.add("on");
}
function closeStage() {
  $("#stage").classList.remove("on");
  stageMode = duelId = tttId = null;
}
$("#stageClose").onclick = closeStage;
function gameOver(text) {
  $("#stageMsg").textContent = text;
  $("#light").className = "";
  stageMode = duelId = tttId = null;
  setTimeout(() => { if (!stageMode) closeStage(); }, 2600);
}

/* ---------- reflex (solo) ---------- */
$("#gReflex").onclick = () => send({ type: "reflex_start" });
function reflexWait() {
  stageMode = "reflex";
  openStage("Reflex", "wait for green");
  $("#light").className = "show wait";
  $("#light").textContent = "wait...";
}
function reflexGo() {
  $("#light").className = "show go";
  $("#light").textContent = "NOW";
}
function reflexResult(m) {
  $("#light").className = "";
  stageMode = null;
  $("#stageMsg").textContent = m.early
    ? "Too early. Nothing for you."
    : m.ms + "ms  ->  +" + m.points + " points";
  setTimeout(() => { if (!stageMode) closeStage(); }, 2200);
}

/* ---------- duel (2 player) ---------- */
function duelStart(m) {
  stageMode = "duel";
  duelId = m.game;
  openStage("Duel vs " + m.vs, "first to click when it turns green");
  $("#light").className = "show wait";
  $("#light").textContent = "wait...";
}
function duelGo(m) {
  $("#light").className = "show go";
  $("#light").textContent = "NOW";
}

/* ---------- tic-tac-toe (2 player) ---------- */
function tttStart(m) {
  stageMode = "ttt";
  tttId = m.game;
  myMark = m.mark;
  openStage("You are " + m.mark + " vs " + m.vs, m.turn ? "your move" : "their move");
  drawBoard(["", "", "", "", "", "", "", "", ""], m.turn);
}
function tttState(m) {
  drawBoard(m.cells, m.turn);
  if (stageMode === "ttt") $("#stageMsg").textContent = m.turn ? "your move" : "their move";
}
function drawBoard(cells, myTurn) {
  const b = $("#board");
  b.className = "show";
  b.innerHTML = "";
  cells.forEach((v, i) => {
    const c = document.createElement("div");
    c.className = "cell" + (v ? " taken " + v.toLowerCase() : "");
    c.textContent = v;
    if (!v && myTurn) c.onclick = () => send({ type: "ttt_move", game: tttId, cell: i });
    b.append(c);
  });
}

/* ---------- one key for whichever light is live ---------- */
function hitLight() {
  if (stageMode === "reflex") send({ type: "reflex_hit" });
  else if (stageMode === "duel") send({ type: "duel_hit", game: duelId });
}
$("#light").onclick = hitLight;
addEventListener("keydown", e => {
  if (e.code === "Space" && stageMode && document.activeElement.tagName !== "INPUT") {
    e.preventDefault();
    hitLight();
  }
  if (e.key === "Escape") { closePicker(); }
});
</script>
</body>
</html>
"""

# ---------------------------------------------------------------- run

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning")
