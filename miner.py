"""Private Telegram obstacle journal. Python 3.10+."""

import datetime as dt
import io
import json
import os
import re
import sqlite3
import time
import urllib.request
import secrets
from pathlib import Path
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent
STEP = 28800
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
KINDS = ["Normal", "Seasonal", "Gem Box", "Unclassified"]
LAY = ["Compact", "Scattered"]


def parse(raw):
    d = json.loads(raw)
    if not isinstance(d, dict) or not re.fullmatch(
        r"#[A-Z0-9]{3,20}", str(d.get("tag", ""))
    ):
        raise ValueError("Missing or invalid player tag.")
    stamp = d.get("timestamp")
    if type(stamp) != int or stamp <= 0 or not isinstance(d.get("obstacles"), list):
        raise ValueError("Need timestamp and Home Village obstacles.")
    ids = {}
    for row in d["obstacles"]:
        if not isinstance(row, dict):
            raise ValueError("Invalid obstacle.")
        key, n = row.get("data"), row.get("cnt", 1)
        if (
            type(key) != int
            or not 8000000 <= key < 9000000
            or type(n) != int
            or not 1 <= n <= 10000
        ):
            raise ValueError("Invalid obstacle ID or count.")
        ids[str(key)] = ids.get(str(key), 0) + n
    if sum(ids.values()) > 10000:
        raise ValueError("Unreasonable total.")
    return d["tag"], stamp, ids


def connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS labels(id TEXT PRIMARY KEY,name TEXT);
    CREATE TABLE IF NOT EXISTS village(tag TEXT PRIMARY KEY, counts TEXT, layout INTEGER,
      due INTEGER, stamp INTEGER, rev INTEGER);
    CREATE TABLE IF NOT EXISTS log(tag TEXT,t INTEGER,layout INTEGER,action TEXT,
      kind INTEGER,gems INTEGER,qty INTEGER);
    CREATE INDEX IF NOT EXISTS history ON log(tag,t);
    CREATE TABLE IF NOT EXISTS exports(tag TEXT,stamp INTEGER,ids TEXT,PRIMARY KEY(tag,stamp));
    CREATE TABLE IF NOT EXISTS pending(tag TEXT PRIMARY KEY,stamp INTEGER,ids TEXT,rev INTEGER);
    CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY,v TEXT);
    """)
    return db


def account(db, tag):
    return db.execute("SELECT * FROM village WHERE tag=?", (tag,)).fetchone()


def record(db, a, t, action, k=-1, g=0, q=1):
    db.execute(
        "INSERT INTO log VALUES(?,?,?,?,?,?,?)",
        (a["tag"], t, a["layout"], action, k, g, q),
    )


def stage(db, raw):
    tag, stamp, ids = parse(raw)
    a = account(db, tag)
    if a and stamp <= a["stamp"]:
        raise ValueError("Duplicate or older export. Send a newer snapshot.")
    rev = a["rev"] if a else 0
    db.execute(
        "REPLACE INTO pending VALUES(?,?,?,?)", (tag, stamp, json.dumps(ids), rev)
    )
    return tag, stamp, sum(ids.values())


def classify(ids):
    names = json.loads((ROOT / "obstacle_names.json").read_text(encoding="utf8"))
    counts = [0, 0, 0, 0]
    for key, n in ids.items():
        name = names.get(key)
        if name == "Gem Box":
            idx = 2
        elif name in ("Tree", "Stone", "Bush", "Trunk", "Mushroom"):
            idx = 0
        elif name and name not in (
            "Tombstone",
            "Goblin Camp Fire",
            "Loot Cart",
            "Deployable area marker",
            "Water",
            "Foothill",
        ):
            idx = 1
        else:
            idx = 3
        counts[idx] += n
    return counts


def sync(db, tag, stamp, t):
    p = db.execute(
        "SELECT * FROM pending WHERE tag=? AND stamp=?", (tag, stamp)
    ).fetchone()
    a = account(db, tag)
    if not p or p["rev"] != (a["rev"] if a else 0):
        raise ValueError("Preview expired. Upload again.")
    ids = json.loads(p["ids"])
    n = sum(ids.values())
    counts = classify(ids)
    if a:
        old = json.loads(a["counts"])
        prev = json.loads(
            db.execute(
                "SELECT ids FROM exports WHERE tag=? AND stamp=?", (tag, a["stamp"])
            ).fetchone()[0]
        )
        edited = db.execute(
            "SELECT 1 FROM log WHERE tag=? AND action IN ('spawn','remove') AND rowid>(SELECT max(rowid) FROM log WHERE tag=? AND action='sync')",
            (tag, tag),
        ).fetchone()
        if not edited and n == sum(old) and prev == ids:
            counts = old
        elif (
            prev.keys() <= ids.keys()
            and all(ids[k] >= v for k, v in prev.items())
            and sum(old) == sum(prev.values())
            and not edited
        ):
            counts = old
            added = classify({k: v - prev.get(k, 0) for k, v in ids.items()})
            counts = [x + y for x, y in zip(old, added)]
        db.execute(
            "UPDATE village SET counts=?,stamp=?,rev=rev+1 WHERE tag=?",
            (json.dumps(counts), stamp, tag),
        )
    else:
        db.execute(
            "INSERT INTO village VALUES(?,?,0,?,?,COALESCE((SELECT CAST(v AS INTEGER) FROM settings WHERE k='next_revision'),1))",
            (tag, json.dumps(counts), t + STEP, stamp),
        )
    db.execute("INSERT INTO exports VALUES(?,?,?)", (tag, stamp, p["ids"]))
    db.execute("DELETE FROM pending WHERE tag=?", (tag,))
    record(db, account(db, tag), t, "sync", q=n)


def change(db, a, t, op, k=-1, g=0):
    c = json.loads(a["counts"])
    layout = a["layout"]
    due = a["due"]
    if op in ("spawn", "remove"):
        if k not in range(4) or not 0 <= g <= 10000:
            raise ValueError("Invalid category or gems.")
        c[k] += 1 if op == "spawn" else -1
        if c[k] < 0:
            raise ValueError("None left in that category.")
    elif op == "layout":
        layout = 1 - layout
    elif op == "toggle":
        due = 0 if due else t + STEP
    elif op != "zero":
        raise ValueError("Unknown action.")
    db.execute(
        "UPDATE village SET counts=?,layout=?,due=?,rev=rev+1 WHERE tag=?",
        (json.dumps(c), layout, due, a["tag"]),
    )
    record(db, a, t, op, k, g)


def tick(db, a, t):
    if not a["due"] or t < a["due"]:
        return 0
    due = a["due"]
    slots = (t - due) // STEP + 1
    last = due + (slots - 1) * STEP
    # A check answers the most recent open reminder only.
    prev = db.execute(
        "SELECT max(rowid) FROM log WHERE tag=? AND action='ping'", (a["tag"],)
    ).fetchone()[0]
    if (
        prev is not None
        and not db.execute(
            "SELECT 1 FROM log WHERE tag=? AND rowid>? AND action IN ('zero','spawn','toggle')",
            (a["tag"], prev),
        ).fetchone()
    ):
        record(db, a, due, "miss")
    for i in range(slots - 1):
        record(db, a, due + i * STEP, "miss")
    record(db, a, t, "ping")
    db.execute("UPDATE village SET due=? WHERE tag=?", (last + STEP, a["tag"]))
    return slots


def stats(db, tag, t):
    today = dt.datetime.fromtimestamp(t, IST).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    periods = [
        ("Today", today),
        ("Week", today - dt.timedelta(days=today.weekday())),
        ("Month", today.replace(day=1)),
        ("Total", None),
    ]
    lines = [tag + "  •  IST", "Period | N/S/B | removed | gems | zero | missed"]
    for label, start in periods:
        r = db.execute(
            """SELECT coalesce(sum(action='spawn' AND kind=0),0),
        coalesce(sum(action='spawn' AND kind=1),0),coalesce(sum(action='spawn' AND kind=2),0),
        coalesce(sum(action='remove'),0),coalesce(sum(gems),0),coalesce(sum(action='zero'),0),
        coalesce(sum(action='miss'),0) FROM log WHERE tag=? AND t>=? AND t<=?""",
            (tag, int(start.timestamp()) if start else 0, t),
        ).fetchone()
        lines.append(label + " | %d/%d/%d | %d | %d | %d | %d" % tuple(r))
    return "\n".join(lines)


def chart(db, a, t):
    rows = db.execute(
        "SELECT * FROM log WHERE tag=? ORDER BY t,rowid", (a["tag"],)
    ).fetchall()
    hours = [0.0, 0.0]
    spawns = [0, 0]
    gems = [0, 0]
    misses = [0, 0]
    days = [0] * 14
    now = dt.datetime.fromtimestamp(t, IST).date()
    for i, r in enumerate(rows):
        j = r["layout"]
        if r["action"] == "layout":
            j = 1 - j
        end = rows[i + 1]["t"] if i + 1 < len(rows) else t
        hours[j] += (end - r["t"]) / 3600
        gems[j] += r["gems"]
        misses[j] += r["action"] == "miss"
        age = (now - dt.datetime.fromtimestamp(r["t"], IST).date()).days
        if r["action"] == "spawn":
            spawns[j] += 1
            if 0 <= age < 14:
                days[13 - age] += 1
    im = Image.new("RGB", (1000, 690), "#101a2a")
    d = ImageDraw.Draw(im)

    def label(x, y, s, size=22, color="#edfaf9"):
        try:
            f = ImageFont.truetype("DejaVuSans.ttf", size)
        except OSError:
            f = ImageFont.load_default(size=size)
        d.text((x, y), s, font=f, fill=color)

    colors = ["#53dcc0", "#fabb67"]
    label(42, 32, "Obstacle Miner   /   " + a["tag"], 34)
    label(42, 92, "Observed spawns per 24 hours   |   All tracked time", 24)
    rates = [24 * s / h if h else 0 for s, h in zip(spawns, hours)]
    for j, y in enumerate([150, 245]):
        label(42, y, LAY[j], 24, colors[j])
        label(230, y, "%.2f" % rates[j] if hours[j] else "N/A")
        d.rectangle((350, y, 935, y + 21), "#273951")
        if rates[j]:
            d.rectangle((350, y, 350 + 585 * rates[j] / max(rates), y + 21), colors[j])
        label(
            42,
            y + 35,
            "%.1f hours     %d spawns     %d gems     %d missed"
            % (hours[j], spawns[j], gems[j], misses[j]),
            20,
        )
    label(42, 350, "Daily spawns   /   Last 14 days (IST)", 25)
    for i, n in enumerate(days):
        x = 48 + i * 65
        y = 570 - 130 * n / max(1, max(days))
        if n:
            d.rectangle((x, y, x + 40, 570), colors[0])
        label(x + 8, y - 29, str(n), 18)
        label(x - 3, 582, (now - dt.timedelta(days=13 - i)).strftime("%d/%m"), 16)
    label(
        42,
        639,
        "Only logged spawns count. Gaps and pauses can lower observed rates.",
        20,
        "#a4bad2",
    )
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


def button(title, data):
    return {"text": title, "callback_data": data}


def menu(a):
    tag = a["tag"]
    c = json.loads(a["counts"])
    when = (
        dt.datetime.fromtimestamp(a["due"], IST).strftime("%d %b · %I:%M %p IST")
        if a["due"]
        else "Paused"
    )
    text = (
        f"🌿  OBSTACLE MINER   ·   {tag}\n"
        f"{LAY[a['layout']]} layout   •   Home Village\n\n"
        f"🎒  {sum(c)} obstacles tracked\n"
        f"🌳  {c[0]} normal     🎁  {c[1]} special     💎  {c[2]} boxes\n"
    )
    if c[3]:
        text += f"🏷  {c[3]} unclassified\n"
    text += f"\n🕒  Next check   ·   {when}\n\nOpen Clash and check your village.\nWhat changed since your last visit?"

    def b(name, op):
        return button(name, f"{tag} {a['rev']} {op}")

    keys = [
        [b("🌱 Something new appeared", "new")],
        [b("✅ Nothing new appeared", "zero")],
    ]
    if sum(c):
        keys.append([b("⛏ I removed an obstacle", "pick")])
    keys += [
        [b("🖼 Inventory photo", "photo"), b("📊 My results", "results")],
        [b("⚙ Settings", "settings"), b("🏘 Villages", "accounts")],
    ]
    keys.append([b("📖 How it works", "help")])
    return text, keys


def inventory(db, a):
    ids = json.loads(
        db.execute(
            "SELECT ids FROM exports WHERE tag=? AND stamp=?", (a["tag"], a["stamp"])
        ).fetchone()[0]
    )
    names = json.loads((ROOT / "obstacle_names.json").read_text(encoding="utf8"))
    names.update(db.execute("SELECT id,name FROM labels"))
    items = sorted(ids.items())
    h = 320 + 152 * ((len(items) + 2) // 3)
    if h > 8400:
        raise ValueError("Too many different IDs for one Telegram image.")
    im = Image.new("RGB", (1080, h), "#0c1723")
    d = ImageDraw.Draw(im)

    def label(x, y, s, size=26, color="#f4f7fc", bold=False):
        try:
            f = ImageFont.truetype(
                "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf", size
            )
        except OSError:
            f = ImageFont.load_default(size=size)
        while 208 <= y < h - 112 and d.textlength(s, font=f) > 296 and size > 12:
            size -= 1
            f = (
                f.font_variant(size=size)
                if hasattr(f, "font_variant")
                else ImageFont.load_default(size=size)
            )
        d.text((x, y), s, font=f, fill=color)

    mint = "#65e4b9"
    label(44, 34, "HOME VILLAGE     /     EXPORT", 23, mint, True)
    label(42, 75, a["tag"], 46, bold=True)
    date = dt.datetime.fromtimestamp(a["stamp"], IST).strftime("%d %b %Y   %H:%M IST")
    label(44, 146, date, 24, "#a3bbcf")
    label(700, 64, str(sum(ids.values())) + " obstacles", 39, mint, True)
    label(700, 130, str(len(ids)) + " distinct IDs", 25)
    for i, (key, n) in enumerate(items):
        x = 40 + 338 * (i % 3)
        y = 208 + 152 * (i // 3)
        d.rounded_rectangle((x, y, x + 324, y + 137), 19, "#1b3041")
        path = ROOT / "icons" / (key + ".png")
        if not path.is_file():
            path = ROOT / "artwork" / (key + ".webp")
        if path.is_file():
            with Image.open(path) as src:
                icon = src.convert("RGBA")
                icon.thumbnail((80, 80))
                im.paste(
                    icon, (x + 52 - icon.width // 2, y + 46 - icon.height // 2), icon
                )
        else:
            d.rounded_rectangle((x + 16, y + 16, x + 77, y + 75), 15, "#28495a")
            label(x + 22, y + 29, key[-3:], 24, mint, True)
        label(x + 93, y + 29, key, 25, bold=True)
        label(x + 248, y + 29, "x" + str(n), 25, "#ffc575" if n > 1 else mint, True)
        label(x + 18, y + 91, names.get(key, "Unidentified"), 22, "#c3d7e8")
    label(44, h - 92, "Snapshot only   /   Manual changes appear on the dashboard.", 24)
    label(44, h - 51, "Unofficial fan content. Not endorsed by Supercell.", 21, mint)
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


def results(db, tag, t):
    lines = ["📊 " + tag + "  ·  IST"]
    for row in stats(db, tag, t).splitlines()[2:]:
        period, counts, removed, gems, zero, miss = row.split(" | ")
        n, s, b = counts.split("/")
        lines.append(
            f"{period}  •  💎 {gems} gems\nNew: {n} normal, {s} seasonal, {b} boxes\nRemoved {removed} · No spawn {zero} · Missed {miss}"
        )
    return "\n\n".join(lines)


def api(method, **params):
    image = params.pop("photo", None)
    if image:
        boundary = secrets.token_hex(20)
        body = (
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{OWNER}\r\n'
                f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="report.png"\r\n'
                "Content-Type: image/png\r\n\r\n"
            ).encode()
            + image
            + f"\r\n--{boundary}--\r\n".encode()
        )
        mime = "multipart/form-data; boundary=" + boundary
    else:
        body = json.dumps(params).encode()
        mime = "application/json"
    req = urllib.request.Request(BASE + method, body, {"Content-Type": mime})
    with urllib.request.urlopen(req, timeout=35) as resp:
        result = json.load(resp)
    if not result.get("ok"):
        raise OSError("Telegram error")
    return result["result"]


def send(text, keys=None):
    params = dict(chat_id=OWNER, text=text)
    if keys:
        params["reply_markup"] = {"inline_keyboard": keys}
    api("sendMessage", **params)


HELP = """📖  OBSTACLE MINER   /   Quick guide

🕒  Every 8 hours
I remind you to look. I can’t see the game or detect a spawn. Each village has its own clock.

🌱  Found something?
Tap Something new appeared once per new item. Choose Normal, Seasonal or Gem Box. If nothing appeared, tap Nothing new appeared once.

⛏  Clearing an obstacle?
Log the spawn first if it’s new. Then tap I removed an obstacle and choose the actual gems, even zero.

📸  Refresh the photo
Send a fresh .json or .txt export when counts drift or you want a new photo. No file is needed for regular checks. Imports replace totals without awarding gems.

📊  My results
Compare layouts and view missed checks. Use Settings to pause reminders or remove a village and its history."""

COMMANDS = """⌨  COMMANDS   /   Quick reference

/start  ·  Show commands and open the dashboard
/miner  ·  Check your village
/accounts  ·  Switch villages
/help  ·  Read the guide

Examples below • Replace #TAG with your player tag.

⛏  /remove #TAG normal 4
Remove one and record 4 gems. Use normal, seasonal, box or unknown.

✏  /label 8000128 Snake Sculpture
Rename a photo item across all accounts. Use up to 18 characters."""

CLOCK = """⏰  REMINDERS   /   IST

Your first check is due 8 hours after setup or Resume. A 7 am start gives 3 pm, 11 pm, then 7 am.

Logging a check or opening /start leaves that schedule unchanged. Tap a spawn category or Nothing new appeared before the next reminder. Otherwise the check is marked missed.

After downtime you get one catch-up reminder. Missed checks never count as zero spawns. The log records when you reported the item. Its exact spawn time is unknown."""


def guide_buttons(a):
    def link(title, op):
        return button(title, f"{a['tag']} {a['rev']} {op}")

    return [
        [link("⏰ Reminder timing", "clock"), link("⌨ Commands", "commands")],
        [link("🏘 My villages", "accounts")],
    ]


def handle(db, u, t):
    cb = u.get("callback_query", {})
    m = cb.get("message") or u.get("message", {})
    chat = m.get("chat", {})
    if (
        chat.get("type") != "private"
        or chat.get("id") != OWNER
        or (cb or m).get("from", {}).get("id") != OWNER
    ):
        return
    if cb:
        try:
            api("answerCallbackQuery", callback_query_id=cb["id"])
        except OSError:
            pass
    note = ""
    doc = m.get("document")
    if doc:
        if doc.get("file_size", 0) > 1000000 or not doc.get(
            "file_name", ""
        ).lower().endswith((".json", ".txt")):
            raise ValueError("Send a .json or .txt export up to 1 MB.")
        path = api("getFile", file_id=doc["file_id"])["file_path"]
        with urllib.request.urlopen(
            "https://api.telegram.org/file/bot" + TOKEN + "/" + path, timeout=25
        ) as f:
            raw = f.read(1000001)
        if len(raw) > 1000000:
            raise ValueError("File too large.")
        tag, stamp, n = stage(db, raw)
        a = account(db, tag)
        before = sum(json.loads(a["counts"])) if a else "new"
        send(
            f"{tag}  •  {before} → {n} Home Village obstacles. Confirm only if current. Check categories after syncing. Ignore to cancel.",
            [[button("Confirm inventory", f"{tag} {stamp} sync")]],
        )
        return
    if cb:
        tag, rev, op, *args = cb["data"].split()
        a = account(db, tag)

        def b(title, action):
            return button(title, f"{tag} {rev} {action}")

        def page(body, rows):
            keys = rows + [[b("‹ Back to village", "open")]]
            if op != "photo" and "message_id" in m:
                try:
                    return api(
                        "editMessageText",
                        chat_id=OWNER,
                        message_id=m["message_id"],
                        text=body,
                        reply_markup={"inline_keyboard": keys},
                    )
                except OSError:
                    pass
            return send(body, keys)

        if op == "sync":
            sync(db, tag, int(rev), t)
            note = "✅ Inventory updated. No gems or spawns added."
        elif op == "accounts":
            return accounts(db)
        elif op == "help":
            return page(HELP, guide_buttons(a))
        elif op in ("clock", "commands"):
            return page(
                CLOCK if op == "clock" else COMMANDS, [[b("📖 Quick guide", "help")]]
            )
        elif not a:
            raise ValueError("Account unavailable.")
        elif op == "open":
            pass
        elif int(rev) != a["rev"]:
            note = "This button expired. Use the updated panel below."
        elif op == "untrack":
            return page(
                f"Remove {tag} from Obstacle Miner?\n\nThis permanently deletes this village’s saved inventory, exports, reminders and observation history from this bot. Your game and other villages stay untouched.\n\nTo keep your history, go back and pause reminders instead.",
                [[b("🗑 Delete tracking history", "erase")], [b("Cancel", "open")]],
            )
        elif op == "erase":
            db.execute(
                "REPLACE INTO settings VALUES('next_revision',max(?,COALESCE((SELECT CAST(v AS INTEGER) FROM settings WHERE k='next_revision'),1)))",
                (a["rev"] + 1,),
            )
            for table in ("log", "pending", "exports", "village"):
                db.execute(f"DELETE FROM {table} WHERE tag=?", (tag,))
            return send(
                f"✅ Removed {tag}. Reminders stopped and tracking history deleted.\n\nUse /accounts or send a village export to start tracking again."
            )
        elif op == "new":
            return page(
                tag
                + "  •  What appeared?\nChoose one to add it. Repeat for each new obstacle.",
                [
                    [b(title, "spawn " + str(i))]
                    for i, title in enumerate(
                        [
                            "🌳 Normal · tree, bush, mushroom",
                            "🎁 Seasonal · event obstacle",
                            "💎 Gem Box",
                        ]
                    )
                ],
            )
        elif op == "results":
            return page(results(db, tag, t), [[b("📈 Compare base layouts", "chart")]])
        elif op == "settings":
            return page(
                tag
                + "  •  Settings\nChange the layout when you move your buildings. Reminders repeat every 8 hours.",
                [
                    [b("Switch to " + LAY[1 - a["layout"]], "layout")],
                    [
                        b(
                            "Pause reminders" if a["due"] else "Resume reminders",
                            "toggle",
                        )
                    ],
                    [b("How to use the bot", "help")],
                    [b("🗑 Remove village", "untrack")],
                ],
            )
        elif op == "photo":
            api("sendPhoto", photo=inventory(db, a))
            return page(
                "Latest export for "
                + tag
                + ". Upload a fresh .txt or .json for a new photo. Labels are shared across villages. Example format: /label ID Name",
                [],
            )
        elif op == "stats":
            return send(stats(db, tag, t))
        elif op == "chart":
            api("sendPhoto", photo=chart(db, a, t))
            return send(*menu(a))
        elif op == "pick":
            return page(
                tag
                + " • Which obstacle did you remove?\nChoose its category, then enter your reward.",
                [
                    [button(name, f"{tag} {rev} gems {k}")]
                    for k, name in enumerate(KINDS)
                    if json.loads(a["counts"])[k]
                ],
            )
        elif op == "gems":
            k = int(args[0])
            values = [0, 1, 2, 3, 4, 5, 6, 10, 25]
            keys = [button(str(g), f"{tag} {rev} remove {k} {g}") for g in values]
            return page(
                tag
                + " • "
                + KINDS[k]
                + " • Actual gems earned? For other values see /help.",
                [keys[i : i + 3] for i in (0, 3, 6)],
            )
        else:
            change(db, a, t, op, *map(int, args))
            if op == "spawn":
                note = "✅ Added 1 " + KINDS[int(args[0])] + "."
            elif op == "remove":
                note = (
                    "✅ Removed 1 "
                    + KINDS[int(args[0])]
                    + ". Earned "
                    + args[1]
                    + " gems."
                )
            elif op == "zero":
                when = dt.datetime.fromtimestamp(a["due"], IST).strftime(
                    "%d %b at %I:%M %p IST"
                )
                next_check = (
                    f"⏰ Check again on {when}. I’ll remind you then."
                    if a["due"]
                    else "⏸ Reminders are paused. Resume them in Settings."
                )
                return send(
                    f"✅ {tag} · Nothing new. Check saved!\n\n{next_check}",
                    [[b("🏡 Back to village", "open")]],
                )
            elif op == "layout":
                note = "✅ Now tracking " + LAY[1 - a["layout"]] + "."
            elif op == "toggle":
                note = "✅ Reminders paused." if a["due"] else "✅ Reminders resumed."
    else:
        parts = m.get("text", "").split()
        if not parts:
            return
        cmd = parts[0].lower()
        if cmd == "/help":
            a = db.execute("SELECT * FROM village ORDER BY tag LIMIT 1").fetchone()
            if a is None:
                return send(HELP + "\n\nSend a village export to start tracking.")
            return send(
                HELP,
                guide_buttons(a)
                + [
                    [
                        button(
                            "🏡 Dashboard",
                            (
                                a["tag"] + " 0 open"
                                if db.execute(
                                    "SELECT count(*) FROM village"
                                ).fetchone()[0]
                                == 1
                                else a["tag"] + " 0 accounts"
                            ),
                        )
                    ]
                ],
            )
        if cmd == "/start":
            send("🌿  OBSTACLE MINER\n\n" + COMMANDS)
        if cmd in ("/start", "/accounts", "/miner"):
            rows = db.execute("SELECT * FROM village").fetchall()
            if len(rows) == 1 and cmd != "/accounts":
                return send(*menu(rows[0]))
            return accounts(db)
        if cmd == "/label":
            name = " ".join(parts[2:])
            if not name or len(name) > 18 or not re.fullmatch("8[0-9]{6}", parts[1]):
                raise ValueError("Use /label ID Name (up to 18 characters).")
            db.execute("REPLACE INTO labels VALUES(?,?)", (parts[1], name))
            return send("Saved " + name + ". Open /miner → Inventory photo to see it.")
        if len(parts) != 4 or cmd != "/remove":
            return send(HELP)
        tag = parts[1].upper()
        a = account(db, tag)
        if not a:
            raise ValueError("Unknown tag. Try /accounts.")
        change(
            db,
            a,
            t,
            "remove",
            ["normal", "seasonal", "box", "unknown"].index(parts[2].lower()),
            int(parts[3]),
        )
    body, keys = menu(account(db, tag))
    if note:
        body = note + "\n\n" + body
    if cb and "message_id" in m:
        try:
            return api(
                "editMessageText",
                chat_id=OWNER,
                message_id=m["message_id"],
                text=body,
                reply_markup={"inline_keyboard": keys},
            )
        except OSError:
            pass
    send(body, keys)


def accounts(db):
    rows = db.execute("SELECT * FROM village ORDER BY tag").fetchall()
    if not rows:
        return send(
            "🏘 No villages tracked. Send a .json or .txt village export to add one."
        )
    send(
        "🏘  OBSTACLE MINER   /   My villages\n\nChoose a village to log a check. To add another, send its .json or .txt export.\n\n📖 /help   ·   Learn how reminders work",
        [
            [
                button(
                    a["tag"] + " • " + str(sum(json.loads(a["counts"]))),
                    a["tag"] + " 0 open",
                )
            ]
            for a in rows
        ],
    )


def init(db, t):
    if db.execute("SELECT 1 FROM settings WHERE k='initialized'").fetchone():
        return
    db.execute("INSERT INTO settings VALUES('initialized',1)")
    if (ROOT / "baseline.json").is_file() and not db.execute("SELECT 1 FROM village").fetchone():
        tag, stamp, _ = stage(db, (ROOT / "baseline.json").read_bytes())
        sync(db, tag, stamp, t)


def run():
    global OWNER, TOKEN, BASE
    load_dotenv(ROOT / ".env", interpolate=False)
    TOKEN = os.getenv("BOT_TOKEN", "").strip()
    owner = os.getenv("OWNER_ID", "").strip()
    if not TOKEN or not owner.isdecimal() or int(owner) <= 0:
        raise SystemExit(
            "Fill in BOT_TOKEN and numeric OWNER_ID in .env beside miner.py, then restart."
        )
    OWNER = int(owner)
    BASE = "https://api.telegram.org/bot" + TOKEN + "/"
    db = connect(ROOT / "miner.sqlite3")
    with db:
        init(db, int(time.time()))
    print("Miner polling. Open the bot and send /start.", flush=True)
    while True:
        try:
            row = db.execute("SELECT v FROM settings WHERE k='offset'").fetchone()
            updates = api(
                "getUpdates",
                offset=int(row[0]) if row else 0,
                timeout=12,
                allowed_updates=["message", "callback_query"],
            )
            for u in updates:
                with db:
                    db.execute("SAVEPOINT input")
                    try:
                        handle(db, u, int(time.time()))
                    except (ValueError, RecursionError, OverflowError) as e:
                        db.execute("ROLLBACK TO input")
                        send(
                            str(e)[:170]
                            if type(e) == ValueError
                            else "Invalid export or input. Try /help."
                        )
                    db.execute(
                        "REPLACE INTO settings VALUES('offset',?)",
                        (str(u["update_id"] + 1),),
                    )
        except Exception as e:
            print("Polling retry:", type(e).__name__, flush=True)
            time.sleep(5)
        now = int(time.time())
        for a in db.execute(
            "SELECT * FROM village WHERE due>0 AND due<=?", (now,)
        ).fetchall():
            try:
                with db:
                    slots = tick(db, a, now)
                    text, keys = menu(account(db, a["tag"]))
                    send(
                        "🔔  8-hour check · Open Clash to look for new obstacles."
                        + (f" {slots-1} earlier intervals missed." if slots > 1 else "")
                        + "\n"
                        + text,
                        keys,
                    )
            except Exception as e:
                print("Reminder retry:", type(e).__name__, flush=True)


if __name__ == "__main__":
    try:
        run()
    except KeyboardInterrupt:
        print("\nObstacle Miner stopped.")
