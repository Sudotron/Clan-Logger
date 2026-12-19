from collections import deque
from bisect import bisect_right
import asyncio, os, sqlite3, time, logging, re, traceback
from datetime import datetime, timezone, timedelta, date
from html import escape
from urllib.parse import quote
from pathlib import Path
import aiohttp, coc
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
DAY = 86400
DEFAULT_LEVEL = int(os.getenv("MIN_LEVEL", "10"))
COLORS = ["🟢", "🟡", "🔴", "⛔"]
HELP = """👑 <b>Clan Miner</b>

🔎 <b>Find clans</b> shows unseen matches. /results includes earlier ones.
🔄 <b>Scan now</b> checks a fresh batch.
⏸ <b>Pause discovery</b> stops new searches while analysis continues. /resume starts discovery again.
🎯 <b>My targets</b> lets you track an ID after joining.

🟢 3,000+ days since recorded regular war
🟡 2,000–2,999 days
🔴 Regular war date unverified
Recent CWL within 5 years rejects; missing CWL is not proof of inactivity.
🔬 Leader audit checks post-cutoff progression. TH1–7 skip equipment.
No detected marker is NOT proof of 5 years without login. /minerstats shows audit progress.

Tap a clan name to open its profile. Use /menu to come back anytime."""

HOME = [
    [("🔎 Find clans", "/findclan"), ("🔄 Scan now", "/scan")],
    [("🎯 My targets", "/targets"), ("👑 Leadership", "/leadership")],
    [("📊 Stats", "/minerstats"), ("⚙️ Settings", "/setting")],
]
BACK = [("🏠 Home", "/menu")]
SETTINGS = [
    [("🏰 Clan level", "/setting level"), ("🏆 Home league", "/setting home")],
    [("🛠 BB league", "/setting builder"), ("🏡 Town Hall", "/setting th")],
    [("✏️ Edit all", "/setting all"), BACK[0]],
]
TRACK = [
    [("➕ Track ID", "/target"), ("🛑 Stop tracking", "/untarget")],
    [("👑 Leadership", "/leadership"), ("🏅 Wins", "/success")],
    BACK,
]
BROWSE = [
    [("⬅️ Previous", "/prev"), ("Next ➡️", "/next")],
    [("🔍 Inspect clan", "/inspect"), ("➕ Track ID", "/target")],
    [("🔄 Scan now", "/scan"), BACK[0]],
]
TOOLS = [
    [("🔄 Search More", "/more")],
    [("📋 Results", "/results"), ("💡 Why no matches?", "/why")],
    [("🔍 Inspect clan", "/inspect"), ("📡 Log status", "/logstatus")],
    BACK,
]
CANCEL = [[("✖ Cancel", "/cancel")]]
BUTTONS = {
    title: action
    for panel in (HOME, SETTINGS, TRACK, BROWSE, TOOLS, CANCEL)
    for row in panel
    for title, action in row
}
PAUSE_BUTTON = ("⏸ Pause discovery", "/pause")
RESUME_BUTTON = ("▶️ Resume discovery", "/resume")
BUTTONS.update((PAUSE_BUTTON, RESUME_BUTTON))
TAGS = ("/target", "/inspect", "/untarget")


def keyboard(panel):
    # Show a single relevant toggle on discovery and browsing panels.
    if panel == HOME or panel == TOOLS or any(
        action in ("/scan", "/more", "/findclan", "/results")
        for row in panel for _, action in row
    ):
        paused = discovery_paused()
        panel = [
            [item for item in row if not paused or item[1] not in ("/scan", "/more")]
            for row in panel
        ]
        panel = [row for row in panel if row]
        panel.append([RESUME_BUTTON if paused else PAUSE_BUTTON])
    return {
        "keyboard": [[{"text": title} for title, _ in row] for row in panel],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def dashboard():
    active = db.execute(
        "SELECT count(*) FROM targets WHERE status='active'"
    ).fetchone()[0]
    if not configured():
        return "👑 <b>Welcome to Clan Miner</b>\n\nTap ⚙️ <b>Settings</b> to set up your four search filters once. Then tap 🔎 <b>Find clans</b>.\n" + discovery_status()
    return (
        f"👑 <b>Clan Miner</b>\n\n🏰 Level {minimum()}+   ·   🏡 TH{state('th')}\n"
        f"🏆 League {label('home',state('home'))}   ·   🛠 {label('builder',state('builder'))}\n"
        f"🎯 Tracking {active} IDs\n{discovery_status()}\n\nChoose an action below. /help explains the colors."
    )


def panel_for(text, reply):
    if state("step") or state("tag_prompt"):
        return CANCEL
    action = BUTTONS.get(text.strip(), text.strip()).split()[0].lower().split("@")[0]
    if action in ("/findclan", "/results", "/next", "/prev", "/more") and configured():
        if (
            "Page " in reply
            and "No saved matches" not in reply
            and "End of results" not in reply
        ):
            arrows = [
                item
                for item in BROWSE[0]
                if (item[1] == "/prev" and state("page") > 1)
                or (item[1] == "/next" and "/next" in reply)
            ]
            if "/next" not in reply:
                arrows.append(("🔄 Search More", "/more"))
            return [arrows] + BROWSE[1:2] + [[("📋 Results", "/results"), BACK[0]]]
        return TOOLS
    if action in ("/targets", "/success", "/leadership", "/target", "/untarget"):
        return TRACK
    if action in ("/scan", "/minerstats", "/why"):
        return TOOLS
    return HOME


def database(path):
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TEMP TABLE browse(tag TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS logqueue(id INTEGER PRIMARY KEY AUTOINCREMENT,dest INTEGER,line TEXT);
    CREATE TABLE IF NOT EXISTS clans(tag TEXT PRIMARY KEY,name TEXT,level INTEGER,
      grade INTEGER,reason TEXT,checked INTEGER DEFAULT 0,shown INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS state(k TEXT PRIMARY KEY,v INTEGER);
    CREATE TABLE IF NOT EXISTS held_discovery(tag TEXT PRIMARY KEY,priority INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS targets(player TEXT PRIMARY KEY,name TEXT,clan TEXT,
      title TEXT,start INTEGER,report INTEGER,checked INTEGER,role TEXT,leader TEXT,status TEXT);
    CREATE TABLE IF NOT EXISTS wins(player TEXT,clan TEXT,title TEXT,days INTEGER,
      PRIMARY KEY(player,clan));
    """)
    cols = {r[1] for r in db.execute("PRAGMA table_info(clans)")}
    for name in ("home", "builder", "th", "fetched", "bb_required", "home_trophies"):
        if name not in cols:
            default = " DEFAULT 0" if name == "fetched" else ""
            db.execute(f"ALTER TABLE clans ADD COLUMN {name} INTEGER{default}")
    if "retry_at" not in cols:
        db.execute("ALTER TABLE clans ADD COLUMN retry_at INTEGER DEFAULT 0")
    if "retry_count" not in cols:
        db.execute("ALTER TABLE clans ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
    if "priority" not in cols:
        db.execute("ALTER TABLE clans ADD COLUMN priority INTEGER DEFAULT 0")
    db.execute("CREATE INDEX IF NOT EXISTS queue_order ON clans(checked)")
    db.execute("CREATE INDEX IF NOT EXISTS queue_priority ON clans(priority,checked)")
    if "home" not in cols:
        db.execute("UPDATE clans SET fetched=0 WHERE grade<3")
        db.execute("DELETE FROM state WHERE k IN ('step','single')")
    db.execute("UPDATE clans SET checked=0 WHERE grade<3 AND fetched=0")
    if not db.execute("SELECT 1 FROM state WHERE k='builder_thresholds_v1'").fetchone():
        db.execute(
            "UPDATE clans SET checked=0,fetched=0 WHERE grade<3 AND builder IS NULL"
        )
        db.execute("INSERT INTO state VALUES('builder_thresholds_v1',1)")
    if "bb_required" not in cols:
        db.execute(
            "UPDATE clans SET checked=0,fetched=0 WHERE grade<3 AND builder IS NULL"
        )
    if "home_trophies" not in cols:
        db.execute("UPDATE clans SET checked=0 WHERE grade<3 AND home IS NULL")
    if "war_days" not in cols:
        db.execute("ALTER TABLE clans ADD COLUMN war_days INTEGER")
    # NULL means a saved candidate still needs the new leader audit. Never
    # reset clan classification, discovery cursor, shown flags or tracked IDs.
    for name, kind in (("leader_tag", "TEXT"), ("leader_status", "TEXT"),
                       ("leader_detail", "TEXT")):
        if name not in cols:
            db.execute(f"ALTER TABLE clans ADD COLUMN {name} {kind}")
    db.execute("""CREATE INDEX IF NOT EXISTS leader_audit_pending
        ON clans(grade,checked) WHERE grade<3 AND leader_status IS NULL""")
    migrate_cwl_rule(db)
    return db


WAR_REASON = re.compile(
    r"TH\d+ · War (\d+)d · CWL (unknown|\d{4}-\d{2}-\d{2})(?: · Manual verification required)?"
)


def migrate_cwl_rule(conn):
    """One-time migration using saved evidence, not fabricated CWL dates."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not conn.execute("SELECT 1 FROM state WHERE k='cwl_optional_v2'").fetchone():
            for row in conn.execute(
                "SELECT rowid,grade,reason FROM clans WHERE reason LIKE 'TH% · War %'"
            ).fetchall():
                m = WAR_REASON.fullmatch(row["reason"] or "")
                if not m:
                    continue
                days = int(m[1])
                if row["grade"] == 2 and m[2] == "unknown" and days >= 2000:
                    reason = row["reason"].split(" · Manual verification required")[0]
                    reason += " · CWL history unverified"
                    conn.execute(
                        "UPDATE clans SET grade=?,reason=?,war_days=?,shown=0 WHERE rowid=?",
                        (int(days < 3000), reason, days, row["rowid"]),
                    )
                else:
                    conn.execute("UPDATE clans SET war_days=? WHERE rowid=?", (days, row["rowid"]))
            conn.execute("INSERT INTO state VALUES('cwl_optional_v2',1)")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def link(tag, name):
    return f'<a href="https://link.clashofclans.com/en?action=OpenClanProfile&amp;tag={quote(tag)}">{escape(name)}</a>'


def classify(war, cwl, now):
    cutoff = now.replace(
        year=now.year - 5, day=28 if (now.month, now.day) == (2, 29) else now.day
    )
    days = (now - war).days if war else None
    detail = f"War {str(days)+'d' if war else 'unknown'} · CWL {cwl.date() if cwl else 'unknown'}"
    if (war and days < 2000) or (cwl and cwl > cutoff):
        return 3, detail
    if not war:
        return 2, detail + " · Manual verification required"
    if not cwl:
        detail += " · CWL history unverified"
    return int(days < 3000), detail


BUILDER = (
    ["None"]
    + [
        f"{name} {tier}"
        for name in "Wood Clay Stone Copper Brass Iron Steel Titanium Platinum Emerald Ruby".split()
        for tier in (
            "V IV III II I"
            if name in ("Wood", "Clay", "Stone", "Copper")
            else "III II I"
        ).split()
    ]
    + ["Diamond"]
)


def rank(value, builder=False, manual=False):
    if isinstance(value, dict):
        value = value.get("name")
    text = " ".join(str(value).split()).casefold() if value is not None else ""
    text = " ".join(text.replace("league", " ").replace(".", "").split())
    if text in ("none", "unranked", "no", "not ranked", "0"):
        return 0
    if builder:
        for i, label in enumerate(BUILDER):
            if label.casefold() == text:
                return i
        if manual and text.isdigit() and len(text) <= 2 and int(text) < len(BUILDER):
            return int(text)
    else:
        if text in ("legend iii", "legend ii", "legend i"):
            return {"legend iii": 34, "legend ii": 35, "legend i": 36}[text]
        match = re.fullmatch(r"(?:[a-z -]+ )?([0-9]{1,2})", text)
        if match and 1 <= int(match[1]) <= 36:
            return int(match[1])
    return None


def label(key, n):
    if n is None:
        return "Verify in-game"
    if key == "builder":
        return BUILDER[n] if 0 <= n < len(BUILDER) else "Verify in-game"
    if key == "home" and n in (34, 35, 36):
        return {34: "Legend III", 35: "Legend II", 36: "Legend I"}[n]
    if key == "home" and n == 0:
        return "Unranked"
    return str(n)


FLOORS = [*range(0, 2000, 100), *range(2000, 6201, 200)]


def entry_ranks(raw):
    tier = raw.get("requiredLeagueTier")
    home = rank(tier)
    if home is None and isinstance(tier, dict):
        home = rank(tier.get("tier"))
        if home is None and str(tier.get("id")) == "105000031":
            home = 31  # Verified against LEGENDS, not inferred from trophy count.
    if home is None:
        home = rank(raw.get("requiredLeague"))
    builder = rank(raw.get("requiredBuilderBaseLeague"), True)
    trophies = raw.get("requiredBuilderBaseTrophies")
    if builder is None and type(trophies) is int:
        if trophies >= 0:
            builder = bisect_right(FLOORS, trophies) if trophies else 0
    return home, builder


def grade_profile(c):
    issues = []
    if c.type != "open":
        issues.append(f"type {c.type or 'unknown'}")
    if c.member_count != 1:
        issues.append(f"{c.member_count}/50 members")
    if not c.level or c.level < minimum():
        issues.append(f"below Lv{minimum()}")
    if issues:
        return "Rejected · " + ", ".join(issues)
    if len(c.members) != 1 or c.members[0].role != coc.Role.leader:
        return "Sole leader unconfirmed"
    th = c.members[0].town_hall
    if not th:
        return "Leader TH unknown"
    if th >= 15:
        return f"Leader TH{th} exceeds TH14"


# Dated, manually acquired progression only. A release is a lower bound on
# activity, never an actual last-login timestamp. Sources in DEPLOYMENT.txt.
CAPITAL_DATE = date(2022, 5, 2)
TH15_DATE = date(2022, 10, 10)
ACHIEVEMENT_DATE = date(2022, 12, 12)
BUILDER_DATE = date(2023, 5, 15)
EQUIPMENT_DATE = date(2023, 12, 12)
BLACKSMITH_UNLOCKS = {
    **dict.fromkeys(("Earthquake Boots", "Giant Arrow", "Vampstache",
                    "Rage Gem", "Healer Puppet", "Healing Tome"), EQUIPMENT_DATE),
    **dict.fromkeys(("Hog Rider Puppet", "Hog Rider Doll", "Haste Vial"),
                    date(2024, 2, 27)),
    "Metal Pants": date(2025, 2, 10),
}
LEGACY_PAIRS = (
    ("Barbarian Puppet", "Rage Vial"),
    ("Archer Puppet", "Invisibility Vial"),
    ("Eternal Tome", "Life Gem"),
    ("Seeking Shield", "Royal Gem"),
)
LEGACY_EQUIPMENT = frozenset(name for pair in LEGACY_PAIRS for name in pair)


def leader_audit(raw, expected_tag, th, now):
    """Return (status, description); only dated positive evidence rejects."""
    if not isinstance(raw, dict) or raw.get("tag") != expected_tag or raw.get("townHallLevel") != th:
        return "review", "Leader profile missing or inconsistent; verify in-game"
    cutoff = now.date().replace(year=now.year-5, day=28 if (now.month, now.day)==(2,29) else now.day)
    evidence = []
    gaps = []
    warnings = []

    def marker(when, detail):
        if when > cutoff:
            evidence.append((when, detail))

    def positive(value):
        return type(value) is int and value > 0

    def items(field):
        data = raw.get(field)
        if not isinstance(data, list):
            gaps.append(field)
            return []
        valid = []
        for item in data:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                valid.append(item)
            else:
                gaps.append(field)
        return valid

    if positive(raw.get("clanCapitalContributions")):
        marker(CAPITAL_DATE, "Capital gold contributed")
    for a in items("achievements"):
        if type(a.get("value")) is not int and type(a.get("stars")) is not int:
            gaps.append("achievements")
        if not positive(a.get("value")) and not positive(a.get("stars")):
            continue
        name = a["name"]
        if name in ("Most Valuable Clanmate", "Aggressive Capitalism"):
            marker(CAPITAL_DATE, name)
        elif name in ("Counterspell", "Monolith Masher", "Ungrateful Child"):
            marker(ACHIEVEMENT_DATE, name)

    if type(raw.get("builderHallLevel")) is int and raw["builderHallLevel"] >= 10:
        marker(BUILDER_DATE, f"Builder Hall {raw['builderHallLevel']}")
    hero_levels = {}
    for h in items("heroes"):
        level = h.get("level")
        if type(level) is not int:
            gaps.append("heroes")
        if not positive(level):
            continue
        hero_levels[h["name"]] = level
        if h["name"] == "Battle Copter" and level >= 15:
            marker(BUILDER_DATE, f"Battle Copter Lv{level}")
        elif h["name"] == "Battle Machine" and level > 30:
            marker(BUILDER_DATE, f"Battle Machine Lv{level}")
        # Minion Prince and migrated Hero Hall are NOT proof of activity.

    for troop in items("troops"):
        if type(troop.get("level")) is not int:
            gaps.append("troops")
        if not positive(troop.get("level")):
            continue
        if troop["name"] == "Electrofire Wizard":
            marker(BUILDER_DATE, "Electrofire Wizard")
        elif troop["name"] == "Electro Titan":
            marker(TH15_DATE, "Electro Titan")
        elif troop.get("village") in ("builderBase", "builder") and troop["level"] > 18:
            marker(BUILDER_DATE, f"Builder troop above Lv18")

    for spell in items("spells"):
        if type(spell.get("level")) is not int:
            gaps.append("spells")
        if spell["name"] == "Recall Spell" and positive(spell.get("level")):
            marker(TH15_DATE, "Recall Spell")
        elif spell["name"] == "Overgrowth Spell" and positive(spell.get("level")):
            marker(date(2024, 2, 27), "Overgrowth Spell")

    if th >= 8:
        equipment = {}
        for e in items("heroEquipment"):
            name, level = e["name"], e.get("level")
            if type(level) is not int or level < 0:
                gaps.append("heroEquipment")
                continue
            if level == 0:
                continue  # Explicitly locked, not progression evidence.
            equipment[name] = level
            if name in BLACKSMITH_UNLOCKS:
                marker(BLACKSMITH_UNLOCKS[name], f"{name} Lv{level} (Blacksmith unlock)")
            # Exact conversion table is unverified. Do not reject legacy
            # equipment based on an invented hero-to-equipment formula.
            elif name in LEGACY_EQUIPMENT and level > 15:
                warnings.append("legacy equipment above reported migration ceiling")
        for a, b in LEGACY_PAIRS:
            if a in equipment and b in equipment and equipment[a] != equipment[b]:
                warnings.append("legacy equipment pair has unequal levels")
        # The observed TH9 example (King 30 / Queen 27) is a reference
        # point, not a universal migration table. Larger levels at those
        # exact hero levels are a review signal, not grounds for rejection.
        for hero, reference, pair, ceiling in (
            ("Barbarian King", 30, LEGACY_PAIRS[0], 3),
            ("Archer Queen", 27, LEGACY_PAIRS[1], 2),
        ):
            if th == 9 and hero_levels.get(hero) == reference and any(
                equipment.get(name, 0) > ceiling for name in pair
            ):
                warnings.append(f"{hero} gear above observed TH9 reference")
        # Unknown/epic equipment may be granted by later reward systems. Do
        # not treat its mere presence as a verified manually unlocked item.
        if any(n not in LEGACY_EQUIPMENT and n not in BLACKSMITH_UNLOCKS
               and n not in ("Dark Orb", "Henchmen Puppet") for n in equipment):
            warnings.append("other equipment present")
        equipment_note = "Blacksmith audit" if equipment else "Equipment missing or empty"
        if not equipment:
            gaps.append("heroEquipment")
    else:
        equipment_note = "TH1–7: equipment skipped"
        if th <= 3:
            warnings.append("very low TH; insufficient historical progression indicators")

    if evidence:
        when, detail = max(evidence, key=lambda item: item[0])
        return "recent", f"{detail} · available since {when.isoformat()}"
    if warnings or gaps:
        details = list(dict.fromkeys(warnings))
        if gaps:
            details.append("incomplete " + ", ".join(sorted(set(gaps))))
        return "review", equipment_note + " · " + "; ".join(details)
    return "clear", equipment_note + " · no post-cutoff progression detected"


async def inspect_leader(member, clan_tag):
    try:
        player = await api.get_player(member.tag, load_game_data=False)
    except coc.NotFound:
        # A missing player isn't the same as a missing clan, nor proof of age.
        return "review", "Leader player unavailable; verify in-game"
    raw = getattr(player, "_raw_data", None)
    if isinstance(raw, dict):
        clan = raw.get("clan")
        if isinstance(clan, dict) and clan.get("tag") not in (None, clan_tag):
            return "review", "Leader changed clans during inspection; recheck"
    return leader_audit(raw, member.tag, member.town_hall, datetime.now(timezone.utc))


def leader_line(r):
    status = r["leader_status"]
    if status is None and r["grade"] is not None and r["grade"] < 3:
        return "🔬 Leader audit pending"
    if status in ("clear", "review", "recent"):
        title = {"clear": "No recent marker", "review": "Leader unverified",
                 "recent": "Post-cutoff progression"}[status]
        return "🔬 " + title + " · " + escape(r["leader_detail"] or "")
    return ""


def leader_stats(counts=None):
    if counts is None:
        counts = dict(db.execute(
            "SELECT leader_status,count(*) FROM clans WHERE grade<3 OR leader_status='recent' GROUP BY leader_status"
        ))
    pending = counts.get(None, 0)
    return "\n".join([
        "🔬 <b>Leader audit</b>",
        f"🟢 No recent marker · <b>{counts.get('clear',0):,}</b>",
        f"🟡 Unverified · <b>{counts.get('review',0):,}</b>",
        f"⏳ Pending · <b>{pending:,}</b>",
        "<i>Last login remains unknown.</i>",
    ])


def stats_page():
    # One snapshot across both dimensions. Recent leaders are already
    # included in rejected clans, never add them to the shortlist.
    grades, leaders = {}, {}
    for grade, status, n in db.execute(
        "SELECT grade,leader_status,count(*) FROM clans GROUP BY grade,leader_status"
    ):
        grades[grade] = grades.get(grade, 0) + n
        if grade in (0, 1, 2) or (grade == 3 and status == "recent"):
            leaders[status] = leaders.get(status, 0) + n
    total = sum(grades.values())
    queued = grades.get(None, 0)
    shortlisted = sum(grades.get(g, 0) for g in range(3))
    last = state("scan")
    stamp = datetime.fromtimestamp(last, IST).strftime("%d %b · %H:%M IST") if last else "None yet"
    lines = [
        "📊 <b>Discovery stats</b>",
        f"<b>{total:,}</b> clans · <b>{shortlisted:,}</b> shortlisted",
        "<i>Before your joining filters</i>",
        "",
        "🏰 <b>Shortlist by last war</b>",
        f"🟢 3,000+ days · <b>{grades.get(0,0):,}</b>",
        f"🟡 2,000–2,999 days · <b>{grades.get(1,0):,}</b>",
        f"🔴 Manual review · <b>{grades.get(2,0):,}</b>",
        "", leader_stats(leaders) if shortlisted else "🔬 <b>Leader audit</b> · No candidates",
        "",
        f"⛔ <b>Rejected · {grades.get(3,0):,}</b>",
        f"↳ Recent progression {leaders.get('recent',0):,}",
        "",
        "⏸ <b>Discovery paused</b>" if discovery_paused() else "▶️ <b>Discovery active</b>",
    ]
    if queued:
        pct = min(99.9, 100 * (total - queued) / total)
        lines.append(f"{pct:.1f}% classified · {queued:,} queued")
        lines.append(queue_estimate(queued).replace(" for current queue", ""))
    else:
        lines.append("100% classified · Queue empty" if total else "Queue empty")
    deferred = db.execute("SELECT count(*) FROM clans WHERE retry_at>?", (int(time.time()),)).fetchone()[0]
    if deferred:
        lines.append(f"Deferred checks · {deferred:,}")
    if discovery_paused():
        held = db.execute("SELECT count(*) FROM held_discovery").fetchone()[0]
        lines.append(f"Held for resume · {held:,}")
        if queued or leaders.get(None):
            lines.append("Analysis remains enabled")
    lines.append(f"Last scan · {stamp}")
    return "\n".join(lines)


def summary(r):
    limits = " · ".join(
        f"{title} {label(k,r[k])}"
        for k, title in [("home", "League"), ("builder", "BB"), ("th", "TH")]
    )
    if r["home"] is None and r["home_trophies"]:
        limits += f" · Legacy Home value {r['home_trophies']} trophies"
    if r["bb_required"] and r["bb_required"] not in FLOORS:
        limits += f" · BB min {r['bb_required']} trophies"
    audit = leader_line(r)
    return f"{COLORS[r['grade']]} {link(r['tag'],r['name'])} · <b>Lv{r['level']}</b>  <code>{r['tag']}</code>\n{r['reason']}\n" + (audit + "\n" if audit else "") + f"🔑 {limits}"


def queue(tags):
    db.executemany(
        "INSERT OR IGNORE INTO clans(tag) VALUES(?)", [(t,) for t in tags if t]
    )


class MinerClan(coc.Clan):
    """Allow sparse API payloads in coc.py 4.0 without changing clan entry limits."""

    def _from_data(self, data):
        cleaned = data.copy()
        cleaned["memberList"] = [
            {**member, "builderBaseTrophies": member.get("builderBaseTrophies") or 0}
            for member in (data.get("memberList") or [])
        ]
        capital = data.get("clanCapital")
        if capital and not capital.get("districts"):
            cleaned["clanCapital"] = {**capital, "districts": []}
        super()._from_data(cleaned)


def key_issue(tag, stage, exc):
    key = str(exc.args[0]) if exc.args else ""
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,48}", key):
        key = "unknown"
    message = f"{tag} · {stage} missing field {key}"
    logging.warning("%s", message)
    event("⚠️ " + message)


class MinerWarLogEntry(coc.ClanWarLogEntry):
    """Ignore only unsupported battle modifiers; they do not affect war age/type."""

    def _from_data(self, data):
        modifier = data.get("battleModifier")
        if modifier is not None and modifier not in ("none", "hardMode"):
            data = {**data, "battleModifier": None}
        super()._from_data(data)


def analysis_error(tag, exc, status):
    # Never forward raw exception strings or full tracebacks to Telegram.
    frames = traceback.extract_tb(exc.__traceback__)
    location = " > ".join(
        f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
        for frame in frames[-4:]
    ) or "unknown location"
    detail = type(exc).__name__
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        message = str(exc)
        for key in ("BOT_TOKEN", "COC_EMAIL", "COC_PASSWORD"):
            secret = os.getenv(key)
            if secret:
                message = message.replace(secret, "[hidden]")
        detail += ": " + " ".join(message.split())[:240]
    logging.warning("Analysis %s · %s · %s · %s", status, tag, detail, location)
    event(f"⚠️ Analysis {status} · {tag} · {type(exc).__name__} · {location}")


def defer_profile(tag, exc):
    # 3 attempts in the short retry cycle, then one recheck per day.
    row = db.execute("SELECT retry_count FROM clans WHERE tag=?", (tag,)).fetchone()
    attempts = min(3, (row[0] if row else 0) + 1)
    delay = {1: 300, 2: 900, 3: DAY}[attempts]
    db.execute(
        "UPDATE clans SET retry_count=?,retry_at=? WHERE tag=?",
        (attempts, int(time.time()) + delay, tag),
    )
    if isinstance(exc, KeyError):
        key_issue(tag, "profile", exc)
    analysis_error(tag, exc, "deferred 24h" if attempts == 3 else f"retry {attempts}/3 in {delay//60}m")


def war_end_time(entry):
    # coc.py 4.0.0 accepts only .000Z. Accept valid fractional UTC seconds too.
    raw = entry.end_time.raw_time
    return datetime.strptime(raw, "%Y%m%dT%H%M%S.%fZ").replace(tzinfo=timezone.utc)


async def inspect_clan(tag):
    c = await api.get_clan(tag, cls=MinerClan)
    reason = grade_profile(c)
    grade = 3
    war_days = None
    leader_tag = None
    leader_status = "skipped"
    leader_detail = None
    if not reason:
        grade, reason = 2, "Private war log · Manual verification required"
        if c.public_war_log:
            try:
                logs = list(await api.get_war_log(tag, cls=MinerWarLogEntry))
                discover_tags(
                    w.opponent.tag for w in logs if w.opponent and not w.is_league_entry
                )

                if any(not w.end_time for w in logs):
                    raise ValueError("War log entry has no endTime")

                def latest(league):
                    return max(
                        (
                            war_end_time(w)
                            for w in logs
                            if w.end_time and w.is_league_entry == league
                        ),
                        default=None,
                    )

                now = datetime.now(timezone.utc)
                last_war, last_cwl = latest(False), latest(True)
                grade, reason = classify(last_war, last_cwl, now)
                war_days = (now - last_war).days if last_war else None
            except KeyError as exc:
                key_issue(tag, "war log", exc)
                grade, reason = 2, "Incomplete war log · Manual verification required"
            except coc.PrivateWarLog:
                pass
        reason = f"TH{c.members[0].town_hall} · " + reason
        if grade < 3:
            member = c.members[0]
            leader_tag = member.tag
            leader_status, leader_detail = await inspect_leader(member, c.tag)
            if leader_status == "recent":
                grade = 3
                reason += " · Leader progressed within 5-year window"
    raw = getattr(c, "_raw_data", None) or {}
    home, builder = entry_ranks(raw)
    if not isinstance(c.name, str) or type(c.level) is not int:
        raise ValueError("Invalid clan name or level")
    for field, value in (
        ("requiredTownhallLevel", c.required_townhall),
        ("requiredBuilderBaseTrophies", raw.get("requiredBuilderBaseTrophies")),
        ("requiredTrophies", raw.get("requiredTrophies")),
    ):
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError(f"Invalid clan field: {field}")
    # Write the profile and classification together; never mark a partial result complete.
    db.execute(
        """INSERT INTO clans(tag,name,level,grade,reason,checked,war_days,
        home,builder,th,bb_required,home_trophies,fetched,retry_at,retry_count,priority,
        leader_tag,leader_status,leader_detail)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1,0,0,0,?,?,?)
        ON CONFLICT(tag) DO UPDATE SET name=excluded.name,level=excluded.level,
        grade=excluded.grade,reason=excluded.reason,checked=excluded.checked,war_days=excluded.war_days,
        home=excluded.home,builder=excluded.builder,th=excluded.th,
        bb_required=excluded.bb_required,home_trophies=excluded.home_trophies,
        fetched=1,retry_at=0,retry_count=0,priority=0,
        leader_tag=excluded.leader_tag,leader_status=excluded.leader_status,
        leader_detail=excluded.leader_detail""",
        (tag, c.name, c.level, grade, reason, int(time.time()), war_days,
         home, builder, c.required_townhall, raw.get("requiredBuilderBaseTrophies"),
         raw.get("requiredTrophies"), leader_tag, leader_status, leader_detail),
    )
    detail = f" · Leader: {leader_status} · {leader_detail}" if leader_detail else ""
    event(f"{COLORS[grade]} {tag} · Lv{c.level} · {reason}{detail}")
    return summary(db.execute("SELECT * FROM clans WHERE tag=?", (tag,)).fetchone())


def state(key):
    return (db.execute("SELECT v FROM state WHERE k=?", (key,)).fetchone() or [0])[0]


def save(key, value):
    db.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (key, value))


def discovery_paused():
    return bool(state("discovery_paused"))


def discovery_status():
    if discovery_paused():
        held = db.execute("SELECT count(*) FROM held_discovery").fetchone()[0]
        return f"⏸ Discovery paused · analysis active · {held:,} held for resume"
    return "▶️ Discovery active · analysis active"


def discover_tags(tags, priority=0):
    """Keep passively encountered tags separate from the active queue while paused."""
    tags = [(tag, priority) for tag in tags if tag]
    if discovery_paused():
        db.executemany(
            """INSERT INTO held_discovery(tag,priority)
            SELECT ?,? WHERE NOT EXISTS (SELECT 1 FROM clans WHERE tag=?)
            ON CONFLICT(tag) DO UPDATE SET priority=max(priority,excluded.priority)""",
            [(tag, priority, tag) for tag, priority in tags],
        )
        return 0
    before = db.total_changes
    queue(tag for tag, _ in tags)
    added = db.total_changes - before
    if priority:
        db.executemany(
            "UPDATE clans SET priority=1 WHERE tag=? AND grade IS NULL", [(tag,) for tag, _ in tags]
        )
    return added


def pause_discovery():
    if not discovery_paused():
        save("discovery_paused", 1)
        event("⏸ Discovery paused by owner · analysis and leadership tracking continue")
    return ("⏸ <b>Discovery paused</b>\nNew searches stopped; an in-flight search may finish. "
            "Existing queued clans will still be analysed. War opponents found during analysis are held for resume.\n"
            "Use /resume to start discovery again.\n" + progress())


def resume_discovery():
    if not discovery_paused():
        return "▶️ Discovery already active.\n" + progress()
    # Release held tags and update the pause flag together, including across restarts.
    db.execute("BEGIN IMMEDIATE")
    try:
        before = db.total_changes
        db.execute("INSERT OR IGNORE INTO clans(tag) SELECT tag FROM held_discovery")
        added = db.total_changes - before
        db.execute("""UPDATE clans SET priority=1 WHERE grade IS NULL AND tag IN
                      (SELECT tag FROM held_discovery WHERE priority=1)""")
        db.execute("DELETE FROM held_discovery")
        save("discovery_paused", 0)
        save("discovery_resume_due", 1)
        db.commit()
    except Exception:
        db.rollback()
        raise
    event(f"▶️ Discovery resumed by owner · {added} held tags queued")
    return (f"▶️ <b>Discovery resumed</b>\n{added:,} held tags added to analysis. "
            "New searches resume on the next background cycle (usually within 5 minutes), or tap Scan now.\n" + progress())


def minimum():
    return state("min_level") or DEFAULT_LEVEL


def change_level(args, limits=None):
    if len(args) != 1 or not re.fullmatch(r"[1-9][0-9]?", args[0]):
        return "Choose a whole level from 1 to 99, e.g. /settings 12."
    value = int(args[0])
    # V1 combined type, size and level in one rejection reason. Recheck those profiles.
    db.execute("BEGIN")
    try:
        save("min_level", value)
        save("page", 1)
        if limits is not None:
            for key, v in zip(("home", "builder", "th"), limits):
                save(key, v)
        db.execute(
            """UPDATE clans SET checked=0, reason='Pending recheck'
            WHERE grade=3 AND level>=? AND (reason LIKE 'Requires open,%' OR reason LIKE '%below Lv%')""",
            (value,),
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return f"✅ Minimum clan level saved · {value}+\n/results shows matching saved results. /scan searches now."


IST = timezone(timedelta(hours=5, minutes=30))


def event(message):
    """Queue only deliberately selected operational fields, never raw tracebacks."""
    try:
        group = state("log_group")
        if not group:
            return
        for key in ("BOT_TOKEN", "COC_EMAIL", "COC_PASSWORD"):
            secret = os.getenv(key)
            if secret:
                message = message.replace(secret, "[hidden]")
        line = (
            datetime.now(IST).strftime("%d %b %H:%M:%S")
            + "  "
            + " ".join(message.split())[:400]
        )
        db.execute("INSERT INTO logqueue(dest,line) VALUES(?,?)", (group, line))
        db.execute(
            "DELETE FROM logqueue WHERE id <= (SELECT id FROM logqueue ORDER BY id DESC LIMIT 1 OFFSET 1000)"
        )
    except sqlite3.Error:
        logging.warning("Cannot queue group log")


async def flush_logs():
    group = state("log_group")
    if not group:
        return
    lines = ["👑 Clan Miner · IST"]
    last = None
    for row in db.execute(
        "SELECT id,line FROM logqueue WHERE dest=? ORDER BY id LIMIT 40", (group,)
    ):
        if len("\n".join(lines)) + len(row["line"]) > 3300:
            break
        lines.append(row["line"])
        last = row["id"]
    if last is not None:
        await telegram(
            "sendMessage",
            chat_id=group,
            text="\n".join(lines),
            disable_notification=True,
            link_preview_options={"is_disabled": True},
        )
        db.execute("DELETE FROM logqueue WHERE dest=? AND id<=?", (group, last))


async def log_worker():
    delay = 4
    while True:
        await asyncio.sleep(delay)
        try:
            await flush_logs()
            delay = 4
        except Exception as exc:
            logging.warning("Group log retry: %s", type(exc).__name__)
            delay = min(300, max(15, delay * 2, getattr(exc, "retry_after", 0)))


async def group_message(m, username):
    chat = m.get("chat", {})
    if (
        chat.get("type") not in ("group", "supergroup")
        or m.get("from", {}).get("id") != owner
        or m.get("sender_chat")
    ):
        return
    text = m.get("text", "").strip().lower()
    if text not in ("/setlog", "/setlog@" + username.lower()):
        return
    dest = chat["id"]
    if state("log_group") not in (0, dest):
        await send(
            "A different group is linked. Send /stoplogs privately before switching."
        )
        return
    try:
        await telegram(
            "sendMessage",
            chat_id=dest,
            text="👑 Clan Miner logs enabled · IST. Scans, clan checks and errors will appear here. Controls stay private.",
        )
    except Exception:
        await send(
            "Could not post logs. Check the bot’s permission to send messages in that group."
        )
        return
    save("log_group", dest)
    event("🟢 Connected · background discovery and leadership monitoring enabled")
    await send(
        "Group logs connected. /logstatus checks the queue. /stoplogs disconnects."
    )


def report_bad_request(stage, params, exc):
    event(f"⚠️ {stage} HTTP 400 · {params}")
    detail = " ".join(str(x) for x in (exc.reason, exc.message) if x)
    for key in ("BOT_TOKEN", "COC_EMAIL", "COC_PASSWORD"):
        secret = os.getenv(key)
        if secret:
            detail = detail.replace(secret, "[hidden]")
    logging.warning(
        "%s HTTP 400 %s | %s",
        stage,
        params,
        " ".join(detail.split())[:240] or "No API detail",
    )


# Curated clan-name searches: English themes, country names and founding years.
# Interleave categories to diversify consecutive searches; retain the original first 12.
SEARCH_KEYWORDS = tuple("""
    warriors kings empire india royal legends dragons indonesia brasil knights
    clash dark war king dragon elite shadow friends fire nepal
    2012 battle queen phoenix champions shadows friendship flame pakistan 2013
    fighters queens demons champion skull family flames vietnam 2014 army
    crown demon masters skulls brotherhood ice philippines 2015 soldiers kingdom
    titans master death alliance frost thailand 2016 combat dynasty titan
    united ghosts allies snow malaysia attack throne legendary unity ghost
    clan winter singapore defense emperor angels victory darkness clans summer
    bangladesh guard empress angel victorious night clashers autumn australia guards
    prince wolves supreme nightmare clashing spring canada legion princes wolf
    power phantom gamers wind england regiment princess lions powerful spectre
    gaming earth scotland battalion knight lion mighty eclipse avengers water
    ireland squadron royalty tigers strong storm spartans island germany squad
    noble tiger immortal thunder hunters islands france command nobles eagles
    immortals lightning hunter desert italy generals sovereign eagle invincible chaos
    team forest spain captains monarch sharks conquerors doom teamwork mountain
    portugal troops lords shark conqueror inferno crew mountains mexico assault
    lord bears conquer abyss pack ocean fortress duke bear unstoppable
    reapers heroes oceans bastion baron ravens glory reaper hero wild
    militia realm raven undefeated venom iron palace griffin fury
    steel
""".split())

async def search_batch(query):
    base = dict(min_clan_level=minimum(), limit=100, **query)
    for options in (dict(base, max_members=1), dict(base, max_members=2), base):
        try:
            return await api.search_clans(cls=MinerClan, **options)
        except coc.InvalidArgument as exc:
            report_bad_request("search_clans", options, exc)
    # Use the same authenticated client with only explicit API parameters.
    params = dict(
        name=query.get(
            "name",
            SEARCH_KEYWORDS[(state("cursor") // 3) % len(SEARCH_KEYWORDS)],
        ),
        maxMembers=1,
        limit=100,
    )
    try:
        data = await api.http.search_clans(**params)
        return [MinerClan(data=item, client=api) for item in data.get("items", [])]
    except coc.InvalidArgument as exc:
        report_bad_request("GET /clans", params, exc)
        return None


async def scan(rounds=1, foreground=True):
    if discovery_paused():
        return "⏸ Discovery paused. Use /resume to search again.\n" + progress()
    if lock.locked():
        return "Scan already running."
    async with lock:
        if discovery_paused():
            return "⏸ Discovery paused. Use /resume to search again.\n" + progress()
        save("discovery_resume_due", 0)
        event(f"🔎 Scan started · Lv{minimum()}+ · open 1/50 · up to {rounds} searches")
        i = state("cursor")
        if not locations:
            try:
                locations.extend(
                    x.id for x in await api.search_locations() if x.is_country
                )
            except coc.InvalidArgument as exc:
                report_bad_request("search_locations", {}, exc)
        tried = set()
        tags = set()
        returned = failures = 0
        for _ in range(rounds):
            if discovery_paused():
                break
            filters = [
                {},
                dict(name=SEARCH_KEYWORDS[(i // 3) % len(SEARCH_KEYWORDS)]),
                dict(
                    war_frequency=[
                        "always",
                        "never",
                        "unknown",
                        "lessThanOncePerWeek",
                        "moreThanOncePerWeek",
                        "oncePerWeek",
                    ][(i // 3) % 6]
                ),
            ]
            query = filters[i % 3]
            if locations and i % 3 != 1 and i != 0:
                query["location_id"] = locations[
                    (i // 3 + (i % 3 == 2) * len(locations) // 2) % len(locations)
                ]
            key = tuple(sorted(query.items()))
            if key in tried:
                i += 1
                continue
            tried.add(key)
            result = await search_batch(query)
            save("cursor", i + 1)
            i += 1
            if result is None:
                failures += 1
                break
            event(f"🔍 {query or 'Worldwide'} · {len(result)} rows")
            returned += len(result)
            tags.update(
                c.tag
                for c in result
                if c.type == "open" and c.member_count == 1 and c.level >= minimum()
            )
            if tags:
                known = db.execute(
                    "SELECT count(*) FROM clans WHERE tag IN ("
                    + ",".join("?" for _ in tags)
                    + ")",
                    tuple(tags),
                ).fetchone()[0]
                if len(tags) - known >= 25:
                    break
        save("cursor", i)
        paused = discovery_paused()
        known = sum(
            db.execute("SELECT 1 FROM clans WHERE tag=?", (tag,)).fetchone() is not None
            for tag in tags
        ) if paused else 0
        added = discover_tags(sorted(tags), priority=1)
        held = len(tags) - known if paused else 0
        held_note = f" · {held} held for resume" if paused else ""
        event(
            f"📊 Scan finished · {returned} rows · {len(tags)} solo · {added} new · {failures} failed queries{held_note}"
        )
        if tried and (not failures or len(tried) > 1):
            save("scan", int(time.time()))
        warning = " · API rejected query (400)" if failures else ""
        title = "⏸ <b>Scan paused</b>" if paused else "🔎 <b>Scan complete</b>"
        report = f"{title}{warning}\n{len(tried)} searches · {added} new tags · {len(tags)-added-held} known{held_note}"
        if foreground:
            count, skipped = await process_batch(8 if rounds > 1 else 25)
            report += f"\n✅ {count} profiles checked · {skipped} deferred"
        return report + "\n" + progress()


recent = deque(maxlen=300)
processor_lock = asyncio.Lock()


def queue_estimate(remaining):
    now = time.monotonic()
    while recent and recent[0] < now - 600:
        recent.popleft()
    estimate = "Measuring speed…"
    if remaining == 0:
        estimate = "No unclassified tags"
    elif len(recent) >= 5 and now - recent[0] >= 4:
        rate = (len(recent) - 1) / (now - recent[0])
        minutes = max(1, round(remaining / rate / 60))
        estimate = (
            f"~{rate*60:.1f}/min · ~{minutes//60}h {minutes%60}m for current queue"
        )
    return estimate


def progress():
    total, done = db.execute("SELECT count(*),count(grade) FROM clans").fetchone()
    remaining = total - done
    estimate = queue_estimate(remaining)
    percent = done * 100 / total if total else 0
    deferred = db.execute(
        "SELECT count(*) FROM clans WHERE retry_at>?", (int(time.time()),)
    ).fetchone()[0]
    retry_info = f" · {deferred:,} deferred" if deferred else ""
    pending = db.execute("SELECT count(*) FROM clans WHERE grade<3 AND leader_status IS NULL").fetchone()[0]
    audit = f"\n🔬 {pending:,} saved candidates awaiting leader audit" if pending else ""
    return f"📊 {done:,}/{total:,} classified ({percent:.1f}%) · {remaining:,} queued{retry_info}\n⏱ {estimate}\n{discovery_status()}{audit}"


async def process_batch(limit=25):
    async with processor_lock:
        now = int(time.time())
        due = (
            "retry_at<=? AND (checked=0 OR checked<? OR (grade IS NULL AND checked<?))"
        )
        args = (now, now - 30 * DAY, now - 1800)
        # Reserve at least one fifth for the oldest tags, even under heavy discovery.
        direct = db.execute(
            f"SELECT tag,grade FROM clans WHERE priority=1 AND {due} ORDER BY checked,rowid LIMIT ?",
            (*args, limit * 4 // 5),
        ).fetchall()
        other = db.execute(
            f"SELECT tag,grade FROM clans WHERE {due} ORDER BY checked,rowid LIMIT ?",
            (*args, limit),
        ).fetchall()
        # Backfill only saved candidates, including private/unknown war logs.
        # Keep discovery pause intact and never requeue old rejections for this
        # upgrade; ordinary 30-day refresh continues unchanged.
        audit = db.execute(
            """SELECT tag,grade FROM clans WHERE grade<3 AND leader_status IS NULL
            AND retry_at<=? ORDER BY grade,checked,rowid LIMIT ?""", (now, limit)
        ).fetchall()
        batch = []
        keys = set()
        for r in audit + direct + other:
            if r[0] not in keys:
                keys.add(r[0])
                batch.append(r)
            if len(batch) == limit:
                break
        count = skipped = 0
        for row in batch:
            tag = row[0]
            try:
                await inspect_clan(tag)
            except coc.NotFound:
                db.execute(
                    "UPDATE clans SET grade=3,checked=?,war_days=NULL,reason='No longer found',leader_status='skipped',leader_detail=NULL,leader_tag=NULL WHERE tag=?",
                    (int(time.time()), tag),
                )
                event(f"⛔ {tag} no longer found")
            except (sqlite3.Error, aiohttp.ClientError, OSError, coc.HTTPException) as exc:
                # Invalid arguments affect a single tag; outages/auth/rate limits
                # and database failures should pause the worker instead of burning the queue.
                if isinstance(exc, coc.InvalidArgument):
                    defer_profile(tag, exc)
                    skipped += 1
                    continue
                analysis_error(tag, exc, "worker backoff")
                raise
            except Exception as exc:
                defer_profile(tag, exc)
                skipped += 1
                if not lock.locked():
                    await asyncio.sleep(0.2)
                continue
            db.execute("UPDATE clans SET priority=0,retry_at=0,retry_count=0 WHERE tag=?", (tag,))
            if row[1] is None:
                recent.append(time.monotonic())
            count += 1
            if not lock.locked():
                await asyncio.sleep(0.2)
        return count, skipped


async def queue_worker():
    backoff = 10
    while True:
        try:
            count, skipped = await process_batch(10)
            backoff = 10
            await asyncio.sleep(1 if count or skipped else 10)
        except Exception as exc:
            delay = max(backoff, getattr(exc, "retry_after", 0) or 0)
            await asyncio.sleep(delay)
            backoff = min(300, backoff * 2)


QUESTIONS = [
    "Minimum clan level? Send a number like 10.",
    "Your joining ID’s Home Village league? Send 31 for Electro 31 or a name like Legend III. Send 0 for unranked.",
    "Your joining ID’s Builder Base league? Type Clay V, Wood I or 0 for none.",
    "Your ID’s Home Village Town Hall level? This is separate from Builder Hall.",
]


def configured():
    return (
        db.execute(
            "SELECT count(*) FROM state WHERE k IN ('home','builder','th')"
        ).fetchone()[0]
        == 3
        and state("th") > 0
    )


def current_filters():
    return f"Minimum clan level · {minimum()}+" + (
        f"\nHome league · {label('home',state('home'))}\nBB league · {label('builder',state('builder'))}\nTown Hall · {state('th')}"
        if state("th") and configured()
        else "\nJoining ID limits not set yet."
    )


async def settings_menu(args):
    if not args:
        if not configured():
            save("step", 1)
            return prompt()
        await telegram(
            "sendMessage",
            chat_id=owner,
            text="⚙️ Search settings\n\n"
            + current_filters()
            + "\n\nTap one field to change it. Your other values stay saved.",
            reply_markup=keyboard(SETTINGS),
        )
        return None
    fields = ["level", "home", "builder", "th"]
    field = args[0].lower()
    if field == "all" and len(args) == 1:
        save("step", 1)
        return prompt()
    if field not in fields:
        return change_level(args)
    if len(args) > 2:
        return "Use /setting to choose a field."
    if field == "level" and len(args) == 2:
        return change_level(args[1:])
    if not configured():
        return "Set up all four values first with /setting."
    save("step", fields.index(field) + 1)
    save("single", 1)
    return await answer(args[1]) if len(args) == 2 else prompt()


def prompt():
    step = state("step")
    if state("single"):
        return QUESTIONS[step - 1] + "\n/cancel to keep your saved value"
    return f"🔎 {step}/4 · {QUESTIONS[step-1]}\n/cancel to stop"


async def answer(text):
    step = state("step")
    if step in (2, 3):
        value = rank(text, step == 3, True)
        if value is None:
            return "Unrecognized league. " + prompt()
        text = str(value)
    if not re.fullmatch(r"[0-9]{1,5}", text) or not (
        int(step in (1, 4)) <= int(text) <= (99999 if step == 2 else 99)
    ):
        return "Invalid number. " + prompt()
    if state("single"):
        if step == 1:
            change_level([str(int(text))])
        else:
            save(("level", "home", "builder", "th")[step - 1], int(text))
        save("single", 0)
        save("step", 0)
        save("page", 1)
        return "✅ Saved\n" + current_filters() + "\n/findclan"
    save("draft" + str(step), int(text))
    if step < 4:
        save("step", step + 1)
        return prompt()
    change_level(
        [str(state("draft1"))], [state("draft2"), state("draft3"), state("draft4")]
    )
    save("step", 0)
    return "✅ Saved\n" + current_filters() + "\n/findclan"


def why():
    def total(condition, *values):
        return db.execute(
            "SELECT COUNT(*) FROM clans WHERE " + condition, values
        ).fetchone()[0]

    base = "grade<3 AND level>=? AND tag NOT IN (SELECT clan FROM targets)"
    n = total(base, minimum())
    lines = [
        f"Saved candidates at Lv{minimum()}+ · {n}",
        f"Rejected overall · {total('grade=3')} · Pending checks · {total('checked=0')}",
    ]
    if not configured():
        return "\n".join(lines + ["/setting sets your joining ID."])
    filters = [("home", "Home league"), ("builder", "BB league"), ("th", "Town Hall")]
    for key, title in filters:
        blocked = total(base + f" AND {key}>?", minimum(), state(key))
        if blocked:
            lines.append(f"{title} too low for {blocked} (counts can overlap)")
    pending = total(base + " AND fetched=0", minimum())
    if pending:
        lines.append(f"Awaiting entry details · {pending}")
    for r in db.execute(
        "SELECT * FROM clans WHERE "
        + base
        + " AND (home>? OR builder>? OR th>?) ORDER BY level DESC LIMIT 3",
        (minimum(), state("home"), state("builder"), state("th")),
    ):
        reasons = [
            f"{title} needs {label(key,r[key])}, you entered {label(key,state(key))}"
            for key, title in filters
            if r[key] is not None and r[key] > state(key)
        ]
        lines.append(link(r["tag"], r["name"]) + " — " + ", ".join(reasons))
    return "\n".join(lines)


class Results(str):
    def __new__(cls, text, rows):
        obj = str.__new__(cls, text)
        obj.tags = tuple(r["tag"] for r in rows)
        return obj


def delivered(reply):
    db.executemany(
        "UPDATE clans SET shown=1 WHERE tag=?",
        [(t,) for t in getattr(reply, "tags", ())],
    )


def matching(unseen=False, grade=-1):
    th = state("th")
    return db.execute(
        """SELECT * FROM clans WHERE grade<3 AND level>=? AND (?=-1 OR grade=?)
      AND (?=0 OR (fetched=1 AND (home IS NULL OR home<=?) AND (builder IS NULL OR builder<=?) AND (th IS NULL OR th<=?)))
      AND tag NOT IN (SELECT clan FROM targets) AND (?=0 OR shown=0)
      ORDER BY grade, CASE leader_status WHEN 'clear' THEN 0 WHEN 'review' THEN 1 ELSE 2 END, (war_days IS NULL), (checked-war_days*86400), (home IS NULL OR builder IS NULL OR th IS NULL), level DESC,tag""",
        (minimum(), grade, grade, th, state("home"), state("builder"), th, unseen),
    ).fetchall()


def find(args, unseen=False, resume=False):
    mode = args[0].lower() if args else "all"
    grade = {"green": 0, "yellow": 1, "red": 2, "all": -1}[mode]
    page = max(1, int(args[1])) if len(args) > 1 else 1
    if resume and db.execute("SELECT count(*) FROM browse").fetchone()[0]:
        unseen = bool(state("fresh"))
        # Keep page order fixed as the analyzer inserts new matches.
        available = {r["tag"]: r for r in matching()}
        rows = [
            available[t]
            for (t,) in db.execute("SELECT tag FROM browse ORDER BY rowid")
            if t in available
        ]
    else:
        rows = matching(unseen, grade)
        db.execute("DELETE FROM browse")
        db.executemany("INSERT INTO browse VALUES(?)", [(r["tag"],) for r in rows])
        save("fresh", int(unseen))
    pages = max(1, (len(rows) + 7) // 8)
    page = min(pages, page)
    save("page", page)
    header = f"👑 {'New' if unseen else 'All'} · {len(rows)} matches · Page {page}/{pages}\nLv{minimum()}+ · League {label('home',state('home'))} · BB {label('builder',state('builder'))} · TH{state('th')}"
    if not rows:
        if unseen and matching():
            return (
                "✅ You’ve seen all current matches. /results shows them again.\n"
                + progress()
            )
        return "No saved matches for this ID.\n" + why() + "\n" + progress()
    chunk = rows[8 * (page - 1) : 8 * page]
    footer = "/next for more" if page < pages else (
        "End of list · /resume enables new searches" if discovery_paused()
        else "End of list · /more searches again"
    )
    return Results(
        header + "\n\n" + "\n\n".join(map(summary, chunk)) + "\n\n" + footer, chunk
    )


async def run_search(force=False):
    report = ""
    if discovery_paused():
        report = "⏸ Discovery paused · saved matches only. /resume enables new searches.\n\n"
    elif force or (
        not matching()
        and not db.execute("SELECT 1 FROM clans WHERE grade IS NULL LIMIT 1").fetchone()
    ):
        if not lock.locked():
            await send("🔎 Looking for more clans…")
            report = await scan(6) + "\n\n"
        else:
            report = "🔄 Discovery already running.\n"
    reply = find([], unseen=True)
    if report and isinstance(reply, Results):
        combined = Results(report + reply, [])
        combined.tags = reply.tags
        return combined
    return report + reply if report else reply


def leader(c):
    return next((m.tag for m in c.members if m.role == coc.Role.leader), None)


async def target(tag):
    if db.execute("SELECT 1 FROM targets WHERE player=?", (tag,)).fetchone():
        return "Already registered. Use /untarget first to reset."
    p = await api.get_player(tag)
    if not p.clan:
        return "Join a clan first."
    c = await api.get_clan(p.clan.tag, cls=MinerClan)
    m = next((m for m in c.members if m.tag == tag), None)
    if not m or not m.role or m.role == coc.Role.leader:
        return "Membership unconfirmed or already leader."
    now = int(time.time())
    db.execute(
        "INSERT INTO targets VALUES(?,?,?,?,?,?,?,?,?,?)",
        (tag, p.name, c.tag, c.name, now, 0, now, m.role.name, leader(c), "active"),
    )
    return f"🎯 {escape(p.name)} · {link(c.tag,c.name)} · tracking started. First report in 10 days."


async def check(manual=False):
    if monitor.locked():
        return "A leadership check is running."
    async with monitor:
        now = int(time.time())
        cache = {}
        for r in db.execute("SELECT * FROM targets WHERE status='active'").fetchall():
            tag, clan = r["player"], r["clan"]
            if not manual and r["checked"] + DAY > now:
                continue
            try:
                if clan not in cache:
                    cache[clan] = await api.get_clan(clan, cls=MinerClan)
                c = cache[clan]
                if len(c.members) != c.member_count or not leader(c):
                    raise ValueError("Incomplete roster")
                m = next((x for x in c.members if x.tag == tag), None)
                days = (now - r["start"]) // DAY
                role = m.role.name if m else "absent"
                status = "active"
                report = int(days // 10)
                msg = f"{escape(r['name'])} {tag} · {link(clan,c.name)}\nDay {days} · {role}"
                if not m:
                    status = "paused"
                    msg += " · Tracking paused. Account left the roster."
                elif role == "leader":
                    status = "won"
                    msg = "🎉 Congratulations! The clan is yours! 👑\n" + msg
                elif r["leader"] != leader(c):
                    msg += " · Clan leader changed"
                elif not manual and report <= r["report"] and role == r["role"]:
                    msg = None
                event(
                    f"👑 {clan} · day {days} · {role} · {status}"
                    + (" · leader changed" if r["leader"] != leader(c) else "")
                )
                if msg:
                    await send(msg)
                    event(f"📨 Private status sent · {clan}")
                if status == "won":
                    db.execute(
                        "INSERT OR REPLACE INTO wins VALUES(?,?,?,?)",
                        (tag, clan, c.name, days),
                    )
                db.execute(
                    "UPDATE targets SET checked=?,report=?,role=?,leader=?,status=? WHERE player=?",
                    (
                        r["checked"] if manual else now,
                        report,
                        role,
                        leader(c),
                        status,
                        tag,
                    ),
                )
            except Exception as e:
                event("⚠️ Check failed · " + type(e).__name__)
                logging.warning("Check failed: %s", type(e).__name__)
                if manual:
                    await send(f"{tag} · Check failed. Saved status unchanged.")
        return "Check complete. /targets"


async def telegram(method, **data):
    async with session.post(
        url + method, json=data, timeout=aiohttp.ClientTimeout(total=45)
    ) as response:
        payload = await response.json()
        if not payload.get("ok"):
            failure = RuntimeError("Telegram request failed")
            failure.retry_after = payload.get("parameters", {}).get("retry_after", 0)
            raise failure
        return payload["result"]


async def send(message, panel=None):
    await telegram(
        "sendMessage",
        chat_id=owner,
        text=message,
        parse_mode="HTML",
        **({"reply_markup": keyboard(panel)} if panel else {}),
        link_preview_options={"is_disabled": True},
    )


async def entry_info(value):
    tag = "#" + value.lstrip("#").upper().replace("O", "0")
    if not re.fullmatch("#[0289PYLQGRJCUV]{3,15}", tag):
        return "Invalid tag."
    clan = await api.get_clan(tag, cls=MinerClan)
    raw = getattr(clan, "_raw_data", None) or {}
    home, builder = entry_ranks(raw)
    th = clan.required_townhall
    trophies = raw.get("requiredBuilderBaseTrophies")
    league = raw.get("requiredLeagueTier") or {}
    title = league.get("name") if isinstance(league, dict) else None
    db.execute(
        "UPDATE clans SET home=?,builder=?,th=?,bb_required=?,home_trophies=? WHERE tag=?",
        (home, builder, th, trophies, raw.get("requiredTrophies"), tag),
    )
    rows = [
        link(tag, clan.name) + " · Entry requirements",
        "Home · " + escape(str(title or label("home", home))),
        "Builder Base · "
        + label("builder", builder)
        + (f" ({trophies} trophies)" if type(trophies) is int else ""),
        "Town Hall · " + label("th", th),
    ]
    if home is None:
        rows.append("Home tier unconfirmed · verify in-game")
        if raw.get("requiredTrophies"):
            rows.append(
                "Legacy Home trophies · " + escape(str(raw["requiredTrophies"]))
            )
    if configured():
        blocked = [
            name
            for name, key, value in [
                ("Home league", "home", home),
                ("Builder Base", "builder", builder),
                ("Town Hall", "th", th),
            ]
            if value is not None and value > state(key)
        ]
        rows.append(
            "Below minimum · " + ", ".join(blocked)
            if blocked
            else (
                "Verify exact trophies or missing requirements in-game"
                if None in (home, builder, th)
                or (
                    type(trophies) is int
                    and trophies not in FLOORS
                    and state("builder") == builder
                )
                else "Saved ID meets these three minimums"
            )
        )
    return "\n".join(rows)


async def deliver_reply(text, reply):
    await send(reply, panel=panel_for(text, reply))
    delivered(reply)


async def command(text):
    text = BUTTONS.get(text.strip(), text.strip())
    if not text:
        return dashboard()
    pending = state("tag_prompt")
    if pending and not text.startswith("/"):
        if not re.fullmatch(r"#?[0289PYLQGRJCUVO]{3,15}", text.upper()):
            return (
                "That tag looks incomplete. Copy the tag from the game or tap Cancel."
            )
        text = TAGS[pending - 1] + " " + text
    cmd, *args = text.split()
    cmd = cmd.lower().split("@")[0]
    if cmd.startswith("/"):
        save("step", 0)
        save("single", 0)
        save("tag_prompt", 0)
    if cmd in ("/start", "/menu"):
        return dashboard()
    if cmd == "/pause":
        return pause_discovery()
    if cmd == "/resume":
        return resume_discovery()
    if cmd in TAGS and not args:
        save("tag_prompt", TAGS.index(cmd) + 1)
        return {
            "/target": "➕ <b>Track an ID</b>\nJoin the clan in-game first. Then send your player tag.",
            "/inspect": "🔍 <b>Inspect clan</b>\nSend the clan tag, including #.",
            "/untarget": "🛑 <b>Stop tracking</b>\nSend the player tag to remove it from tracking. Your wins stay saved.",
        }[cmd]
    if cmd in ("/setting", "/settings", "/level"):
        return await settings_menu(args)
    if cmd in ["/target", "/inspect", "/untarget"]:
        tag = "#" + args[0].upper().lstrip("#").replace("O", "0")
        if not re.fullmatch("#[0289PYLQGRJCUV]{3,15}", tag):
            return "Invalid tag."
        if cmd == "/target":
            return await target(tag)
        if cmd == "/inspect":
            try:
                async with processor_lock:
                    return await inspect_clan(tag)
            except (KeyError, ValueError, TypeError) as exc:
                analysis_error(tag, exc, "manual inspection failed")
                return "Incomplete or invalid profile. See the analysis log for details."
        removed = db.execute("DELETE FROM targets WHERE player=?", (tag,)).rowcount
        return "Stopped tracking." if removed else "Unknown player."
    if cmd == "/stoplogs":
        save("log_group", 0)
        db.execute("DELETE FROM logqueue")
        return "Group logging disabled. Pending logs cleared."
    if cmd == "/logstatus":
        if not state("log_group"):
            return "No group linked. Send /setlog in your chosen group."
        pending = db.execute("SELECT COUNT(*) FROM logqueue").fetchone()[0]
        return f"Log group {state('log_group')} · {pending} pending"
    if cmd == "/setlog":
        return "Send /setlog in the group where logs should appear."
    if cmd == "/scan":
        if discovery_paused():
            return "⏸ Discovery paused. Use /resume to search again.\n" + progress()
        if not lock.locked():
            await send(
                "🔎 Checking clans… I’ll send the totals when the scan finishes."
            )
        return await scan(6)
    if cmd == "/entry":
        tags = [arg for arg in args if arg.lower().split("@")[0] != "/entry"]
        if not 1 <= len(tags) <= 8:
            return "Send /entry followed by 1–8 clan tags."
        replies = []
        for value in tags:
            try:
                replies.append(await entry_info(value))
            except Exception as exc:
                event("⚠️ Entry check failed · " + type(exc).__name__)
                replies.append(escape(value[:20]) + " · Check failed. Try again later.")
        return "\n\n".join(replies)
    if cmd == "/why":
        return why()
    if cmd == "/cancel":
        save("step", 0)
        return "✅ Cancelled. Nothing changed."
    if cmd in ("/findclan", "/more"):
        if not configured():
            return "Set your filters once with /setting, then use /findclan."
        return await run_search(cmd == "/more")
    if state("step") and not cmd.startswith("/"):
        return await answer(text.strip())
    if cmd in ("/results", "/next", "/prev"):
        if not configured():
            return "Use /setting to choose your joining ID limits first."
        page = (
            max(1, state("page") + (1 if cmd == "/next" else -1))
            if cmd != "/results"
            else 1
        )
        save("page", page)
        return find(["all", str(page)], resume=cmd != "/results")
    if cmd == "/leadership":
        if not db.execute("SELECT 1 FROM targets WHERE status='active'").fetchone():
            return "🎯 No active IDs. Tap Track ID after joining a clan."
        return await check(True)
    if cmd in ["/targets", "/success"]:
        if cmd == "/targets":
            lines = [
                f"🎯 <b>{escape(r['name'])}</b> <code>{r['player']}</code>\n{link(r['clan'],r['title'])} · {r['role'].replace('_',' ').title()} · {r['status']}"
                for r in db.execute("SELECT * FROM targets")
            ]
        else:
            lines = [
                f"👑 {r['player']} · {link(r['clan'],r['title'])} · {r['days']} days"
                for r in db.execute("SELECT * FROM wins")
            ]
        if not lines:
            return (
                "🎯 No tracked IDs yet. Tap Track ID to add one."
                if cmd == "/targets"
                else "🏅 No leadership wins recorded yet."
            )
        title = (
            "🎯 <b>My targets</b>" if cmd == "/targets" else "🏅 <b>Leadership wins</b>"
        )
        for i in range(0, len(lines), 10):
            await send(title + "\n\n" + "\n\n".join(lines[i : i + 10]), panel=TRACK)
        return None
    if cmd == "/minerstats":
        return stats_page()
    return HELP


async def worker():
    while True:
        try:
            await check()
            if not discovery_paused() and (
                state("discovery_resume_due") or state("scan") + 1800 <= time.time()
            ):
                await scan(6, foreground=False)
        except Exception as e:
            event("⚠️ Worker retry · " + type(e).__name__)
            logging.warning("Worker retry: %s", type(e).__name__)
        await asyncio.sleep(300)


async def final_logs():
    try:
        await asyncio.wait_for(flush_logs(), timeout=3)
    except Exception:
        logging.warning("Pending group logs saved for next start")


async def main():
    global api, db, session, url, owner, lock, monitor, locations
    for key in ["BOT_TOKEN", "OWNER_ID", "COC_EMAIL", "COC_PASSWORD"]:
        if not os.getenv(key):
            raise SystemExit("Missing " + key)
    owner = int(os.environ["OWNER_ID"])
    url = "https://api.telegram.org/bot" + os.environ["BOT_TOKEN"] + "/"
    db = database(ROOT / "clanminer.sqlite")
    locations, lock, monitor = [], asyncio.Lock(), asyncio.Lock()
    api = coc.Client(
        raw_attribute=True,
        key_names="ClanMiner",
        key_count=1,
        throttle_limit=2,
        lookup_cache=False,
    )
    try:
        async with aiohttp.ClientSession() as session:
            identity = await telegram("getMe")
            username = identity["username"]
            try:
                await api.login(os.environ["COC_EMAIL"], os.environ["COC_PASSWORD"])
            except Exception as e:
                event("🔴 Developer login failed · " + type(e).__name__)
                await final_logs()
                raise SystemExit(
                    "Developer login failed. Check developer credentials, connection and key quota. "
                    + type(e).__name__
                ) from None
            event("🟢 Clan Miner online")
            logs = asyncio.create_task(log_worker())
            task = asyncio.create_task(worker())
            analyzer = asyncio.create_task(queue_worker())
            try:
                print("Clan Miner online", flush=True)
                while True:
                    try:
                        updates = await telegram(
                            "getUpdates",
                            timeout=25,
                            offset=state("offset"),
                            allowed_updates=["message"],
                        )
                        for u in updates:
                            save("offset", u["update_id"] + 1)
                            m = u.get("message", {})
                            if m.get("chat", {}).get("type") in ("group", "supergroup"):
                                await group_message(m, username)
                                continue
                            if (
                                m.get("from", {}).get("id") != owner
                                or m.get("chat", {}).get("id") != owner
                                or not m.get("text", "").strip()
                            ):
                                continue
                            try:
                                reply = await command(m["text"])
                            except (IndexError, KeyError, ValueError):
                                reply = HELP
                            except Exception as e:
                                event("⚠️ Command failed · " + type(e).__name__)
                                reply = (
                                    "Request failed ("
                                    + type(e).__name__
                                    + "). Try again later."
                                )
                            if reply:
                                await deliver_reply(m["text"], reply)
                    except Exception as e:
                        event("⚠️ Polling retry · " + type(e).__name__)
                        logging.warning("Polling retry: %s", type(e).__name__)
                        await asyncio.sleep(10)
            finally:
                analyzer.cancel()
                task.cancel()
                logs.cancel()
                await asyncio.gather(task, logs, analyzer, return_exceptions=True)
                event("🛑 Clan Miner stopping")
                await final_logs()
    finally:
        try:
            if getattr(api, "http", None) is not None:
                await api.close()
        finally:
            db.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Clan Miner stopped.", flush=True)
    except Exception as error:
        raise SystemExit("Startup failed: " + type(error).__name__) from None
