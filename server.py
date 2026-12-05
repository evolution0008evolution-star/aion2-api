import html as html_lib
import json
from concurrent.futures import ThreadPoolExecutor
import os
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from curl_cffi import requests as cffi_requests

from bits_store import (
    BitsConfigurationError,
    BitsVerificationError,
    list_viewer_skins,
    record_verified_purchase,
    verify_bits_receipt as verify_viewer_bits_receipt,
    verify_extension_viewer_token,
)

PORT = int(os.environ.get("PORT", 10000))

def _env_enabled(name):
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes"}

# Staging-only safety gate. Both flags must be explicitly enabled.
BITS_COMMERCE_STAGE_ENABLED = _env_enabled("BITS_COMMERCE_STAGE_ENABLED")
TWITCH_ALLOW_SANDBOX = _env_enabled("TWITCH_ALLOW_SANDBOX")
BITS_ROUTES_ENABLED = BITS_COMMERCE_STAGE_ENABLED and TWITCH_ALLOW_SANDBOX

PUSH_TOKEN = os.environ.get("PUSH_TOKEN", "")  # optional shared secret for /push
PUSH_FRESH_SECS = 600  # reuse pushed equipment for 10 minutes
SIEL_ORIGIN = "https://siel.tools"
SIEL_API_BASE = "https://siel.tools/api/players/eu"
NOTICE_LIST_URL = "https://aion2.plaync.com/en-us/board/notice/list"
UPDATE_LIST_URL = "https://aion2.plaync.com/en-us/board/update/list"

SERVER_IDS = {
    "nemon": "2309", "hithanya": "2308", "siel": "2301", "israphel": "2302",
    "nezekan": "2303", "zikel": "2304", "vaizel": "2305", "triniel": "2306",
    "kaisinel": "2307", "lumiel": "2310", "yustiel": "2311", "marchutan": "2312",
    "ariel": "2313", "azphel": "2314",
}

SLOT_NAMES = {
    "wings": "Wings", "pet": "Pet",
    "1": "Main Hand", "2": "Off Hand", "3": "Helmet", "4": "Pauldrons",
    "5": "Breastplate", "6": "Greaves", "7": "Gloves", "8": "Boots",
    "10": "Necklace", "11": "Earring L", "12": "Earring R",
    "13": "Ring L", "14": "Ring R", "15": "Bracelet L", "16": "Bracelet R",
    "17": "Belt", "19": "Cloak", "22": "Amulet", "23": "Rune L", "24": "Rune R",
    "41": "Arcana I", "42": "Arcana II", "43": "Arcana III", "44": "Arcana IV", "45": "Arcana V",
}

GRADE_MAP = {
    "common": "Common",
    "mythic": "Mythic", "ultimate": "Ultimate", "eternal": "Eternal",
    "legend": "Legendary", "unique": "Unique", "fabled": "Fabled",
    "heroic": "Heroic", "rare": "Rare", "special": "Special",
}

CHAR_STORE = {}
NEWS_CACHE = {"ts": 0.0, "data": None}


def clean_text(raw_html):
    text = re.sub(r"<[^>]+>", " ", raw_html)
    text = html_lib.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def extract_spans(block_html, cls_name):
    m = re.search(rf'<div[^>]+class="[^"]*\b{cls_name}\b[^"]*"[^>]*>(.*?)</div>', block_html, flags=re.I | re.S)
    if not m:
        return []
    inner = m.group(1)
    spans = re.findall(r"<span[^>]*>(.*?)</span>", inner, flags=re.I | re.S)
    if not spans:
        txt = clean_text(inner)
        return [txt] if txt else []
    out = []
    for sp in spans:
        txt = clean_text(sp)
        if txt:
            out.append(txt)
    return out


def parse_it_cards(gear_html):
    """Parses all <div class="it">...</div> blocks from Siel.tools /gear page."""
    cards = []
    # Split cleanly at each <div class="it"> card boundary
    chunks = re.split(r'<div\s+class="it(?:\s+[^"]*)?">', gear_html, flags=re.I)
    for chunk in chunks[1:]:
        # Bound chunk before next major section
        card_html = re.split(r'</section>|</article>|<div\s+class="(?:doll|win|gear-sec)', chunk, maxsplit=1)[0]

        name_m = re.search(r'<(span|div)\b[^>]*class="[^"]*\bit-name\b([^"]*)"[^>]*>(.*?)</\1>', card_html, flags=re.I | re.S)
        if not name_m:
            continue
        cls_attr = name_m.group(2).lower()
        name = clean_text(name_m.group(3))

        rarity = "Unique"
        for k, v in GRADE_MAP.items():
            if k in cls_attr:
                rarity = v
                break

        ench_m = re.search(r'<span[^>]+class="[^"]*\bench\b[^"]*"[^>]*>\s*\+?(\d+)', card_html, flags=re.I | re.S)
        enchant = int(ench_m.group(1)) if ench_m else None

        exceed_m = re.search(r'<span[^>]+class="[^"]*\bexceed\b[^"]*"[^>]*>(.*?)</span>', card_html, flags=re.I | re.S)
        exceed = clean_text(exceed_m.group(1)) if exceed_m else ""

        meta_m = re.search(r'<div[^>]+class="[^"]*\bit-meta\b[^"]*"[^>]*>(.*?)</div>', card_html, flags=re.I | re.S)
        meta = clean_text(meta_m.group(1)) if meta_m else ""

        icon_scope = re.sub(r'<div[^>]+class="[^"]*\b(?:it-skills|arc-skills)\b[^"]*"[^>]*>.*?</div>', '', card_html, flags=re.I | re.S)
        icon_m = re.search(r'<img[^>]+src="(https://assets\.playnccdn\.com/static-aion2-gamedata/resources/(?:Icon_|UT_)[^"]+)"', icon_scope, flags=re.I)
        icon = icon_m.group(1) if icon_m else ""

        # Main stats (it-main)
        main_stats = extract_spans(card_html, "it-main") + extract_spans(card_html, "arc-main")
        if exceed:
            main_stats.insert(0, exceed)
        if meta:
            main_stats.insert(0, meta)

        # Sub stats + Magic Stones (it-sub + it-stones -> Passives)
        passives = extract_spans(card_html, "it-sub")
        stones_m = re.search(r'<div[^>]+class="[^"]*\bit-stones\b[^"]*"[^>]*>(.*?)</div>', card_html, flags=re.I | re.S)
        if stones_m:
            for st_tag, st_inner in re.findall(r'<span([^>]*)>(.*?)</span>', stones_m.group(1), flags=re.I | re.S):
                title_m = re.search(r'title="([^"]+)"', st_tag, flags=re.I)
                stone_type = html_lib.unescape(title_m.group(1)) if title_m else "Manastone"
                stone_val = clean_text(st_inner)
                if stone_val:
                    passives.append(f"[{stone_type}] {stone_val}")

        # Skills (it-skills -> Actives)
        actives = []
        skills_m = re.search(r'<div[^>]+class="[^"]*\b(?:it-skills|arc-skills)\b[^"]*"[^>]*>(.*?)</div>', card_html, flags=re.I | re.S)
        if skills_m:
            # each skill is <span class="sk">...<span class="sk-n">Name</span><b>+2</b></span> (nested spans)
            sk_parts = re.split(r'<span(?=[^>]*\sclass="(?:[^"]*\s)?sk(?:\s[^"]*)?")', skills_m.group(1), flags=re.I)
            for part in sk_parts[1:]:
                sk_txt = clean_text("<span" + part)
                if sk_txt:
                    actives.append(sk_txt)

        cards.append({
            "name": name,
            "slot": meta.split("·")[0].strip() if "·" in meta else (meta or "Equipment"),
            "icon": icon,
            "rarity": rarity,
            "enchant": enchant,
            "stats": main_stats,
            "passives": passives,
            "actives": actives,
        })
    return cards


LAST_FETCH = {}  # url -> HTTP status / error name of the last request (shown in /player diagnostics)


def _get_text(url, timeout=14):
    status = "error"
    for imp in ("chrome", "safari"):  # a second browser fingerprint is tried only when the first one is refused
        try:
            r = cffi_requests.get(url, impersonate=imp, timeout=timeout,
                                  headers={"Accept-Language": "en-US,en;q=0.9"})
            status = r.status_code
            if r.status_code == 200:
                LAST_FETCH[url] = 200
                return r.text
            if r.status_code not in (403, 429, 503):
                break
        except Exception as e:
            status = type(e).__name__
            break
    if len(LAST_FETCH) > 600:
        LAST_FETCH.clear()
    LAST_FETCH[url] = status
    return None


def _grade_of(cls_str):
    low = (cls_str or "").lower()
    for g_key, g_name in GRADE_MAP.items():
        if g_key in low:
            return g_name
    return "Unique"


def parse_overview_slots(page_html):
    """Equipment icons / names / enchant levels from the Siel.tools overview 'doll'."""
    items = []
    pattern = r'<a[^>]+class="slot\s+([^"]*)"[^>]+title="([^"]*)"[^>]+href="[^"]*#(?:slot-)?(\d+|wings|pet)"[^>]*>(.*?)</a>'
    for cls_str, title_attr, slot_id, inner in re.findall(pattern, page_html, flags=re.I | re.S):
        img_m = re.search(r'<img[^>]+src="([^"]+)"', inner, flags=re.I)
        enc_m = re.search(r'<b>\s*\+?(\d+)\s*</b>', inner, flags=re.I)
        clean_title = re.sub(r"\s*\+\d+\s*$", "", html_lib.unescape(title_attr)).strip()
        items.append({
            "id": slot_id,
            "slot": SLOT_NAMES.get(slot_id, f"Slot {slot_id}"),
            "name": clean_title or SLOT_NAMES.get(slot_id, f"Item {slot_id}"),
            "icon": img_m.group(1) if img_m else "",
            "rarity": _grade_of(cls_str),
            "enchant": int(enc_m.group(1)) if enc_m else None,
            "stats": [], "passives": [], "actives": [],
        })
    return items


def merge_gear(overview_items, gear_cards):
    """Adds the detailed /gear cards (stats, stones, skills) to the overview slots."""
    if not overview_items:
        for idx, c in enumerate(gear_cards, start=1):
            c["id"] = str(idx)
        return gear_cards
    used = set()

    def pick(ov):
        cands = [i for i, gc in enumerate(gear_cards) if i not in used and gc["name"].lower() == ov["name"].lower()]
        for i in cands:
            if gear_cards[i]["enchant"] == ov["enchant"]:
                return i
        return cands[0] if cands else None

    for ov in overview_items:
        idx = pick(ov)
        if idx is None:
            continue
        used.add(idx)
        gc = gear_cards[idx]
        ov["stats"], ov["passives"], ov["actives"] = gc["stats"], gc["passives"], gc["actives"]
        if not ov["icon"] and gc["icon"]:
            ov["icon"] = gc["icon"]
        if ov["enchant"] is None:
            ov["enchant"] = gc["enchant"]
    for idx, gc in enumerate(gear_cards):
        if idx not in used:
            gc["id"] = str(100 + idx)
            overview_items.append(gc)
    return overview_items


def _section(page_html, cls):
    m = re.search(rf'<section[^>]+class="[^"]*\b{cls}\b[^"]*"[^>]*>(.*?)</section>', page_html, flags=re.I | re.S)
    return m.group(1) if m else ""


def parse_overview(page_html):
    """Main stats, divine powers, combat power trend, profile rows and Daevanion board list."""
    out = {"stats": {}, "divine": [], "cp": [], "profile": [], "boards": []}

    sec = _section(page_html, "ov-stats")
    if sec:
        main, _, divine = sec.partition("win-sub")
        for k, v in re.findall(r'<span class="k">([^<]+)</span>\s*<b[^>]*>([^<]+)</b>', main, flags=re.I):
            v = clean_text(v)
            out["stats"][clean_text(k)] = int(v) if v.isdigit() else v
        for title, val in re.findall(r'<div class="r" title="([^"]+)">.*?<b>([^<]+)</b>\s*</div>', divine, flags=re.I | re.S):
            title = html_lib.unescape(title)
            mm = re.match(r"(.+?)\s*\[(.+?)\]", title)
            out["divine"].append({
                "name": mm.group(1) if mm else title,
                "lord": mm.group(2) if mm else "",
                "value": clean_text(val),
            })

    sec = _section(page_html, "ov-cp")
    for k, v in re.findall(r'<span class="k">([^<]+)</span>\s*<b[^>]*>([^<]+)</b>', sec, flags=re.I):
        out["cp"].append({"label": clean_text(k), "value": clean_text(v)})

    sec = _section(page_html, "ov-profile")
    for k, v in re.findall(r'<(?:div|a)\b[^>]*class="r"[^>]*>\s*<span>([^<]+)</span>\s*<b[^>]*>(.*?)</b>\s*</(?:div|a)>', sec, flags=re.I | re.S):
        out["profile"].append({"label": clean_text(k), "value": clean_text(v)})

    sec = _section(page_html, "ov-dae")
    for bid, nm, c, t in re.findall(
        r'<a\b[^>]*href="[^"]*board=(\d+)[^"]*"[^>]*>\s*<span class="n[^"]*">([^<]+)</span>\s*<span class="c[^"]*">(\d+)\s*<small>\s*/\s*(\d+)\s*</small>',
        sec, flags=re.I,
    ):
        out["boards"].append({"id": bid, "name": clean_text(nm), "unlocked": int(c), "total": int(t)})
    if not out["boards"]:
        # Siel.tools now ships the board list inside the Next.js data payload.
        flat = page_html.replace('\\"', '"')
        for m in re.finditer(r'daevanion\?board=(\d+)"', flat):
            bid = m.group(1)
            seg = flat[m.end():m.end() + 500]
            nm = re.search(r'"className":"n[^"]*","children":"([^"]+)"', seg)
            ct = re.search(r'"className":"c[^"]*","children":\[(\d+),\["\$","small",null,\{"children":\[" / ",(\d+)\]', seg)
            if nm and ct and not any(x["id"] == bid for x in out["boards"]):
                out["boards"].append({"id": bid, "name": nm.group(1), "unlocked": int(ct.group(1)), "total": int(ct.group(2))})
    return out


def _num_tail(text):
    """Splits 'Attack Bonus +3' / 'Combat Speed +1.5%' into ('Attack Bonus', 3.0, '')."""
    m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*(%?)\s*$", text)
    if not m:
        return text.strip(), None, ""
    return text[:m.start()].strip(), float(m.group(1)), m.group(2)


def _fmt_num(v, pct):
    s = f"{int(v)}" if float(v).is_integer() else f"{v:.1f}".rstrip("0").rstrip(".")
    return f"+{s}{pct}" if v >= 0 else f"{s}{pct}"


def parse_daevanion_boards(page_html):
    """Parses every <div class="dae-grid"> board on a page.
    Returns per board: layout nodes (row, col, state, kind, title) and aggregated bonuses.
    Open nodes carry class "node open"; the start node's title is '<Board> - Start'."""
    boards = []
    parts = re.split(r'(<div[^>]+class="[^"]*\bdae-grid\b[^"]*"[^>]*>)', page_html, flags=re.I)
    for idx in range(1, len(parts) - 1, 2):
        tag, chunk = parts[idx], parts[idx + 1]
        cols_m = re.search(r"grid-template-columns:\s*repeat\((\d+)", tag, flags=re.I)
        rows_m = re.search(r"grid-template-rows:\s*repeat\((\d+)", tag, flags=re.I)
        total = unlocked = 0
        name = ""
        skills, stats, nodes = {}, {}, []
        for attrs, inner in re.findall(r"<button\b([^>]*)>(.*?)</button>", chunk, flags=re.I | re.S):
            cls_m = re.search(r'class="([^"]*)"', attrs, flags=re.I)
            tokens = cls_m.group(1).split() if cls_m else []
            if "node" not in tokens:
                continue
            title_m = re.search(r'title="([^"]*)"', attrs, flags=re.I)
            title = html_lib.unescape(title_m.group(1)) if title_m else ""
            is_open = "open" in tokens
            is_start = "start" in tokens
            if not is_start:
                total += 1
            if is_start:
                name = re.sub(r"\s*-\s*Start\s*$", "", title, flags=re.I).strip() or name
            area_m = re.search(r"grid-area:\s*(\d+)\s*/\s*(\d+)", attrs, flags=re.I)
            if not area_m:
                gr = re.search(r"grid-row(?:-start)?:\s*(\d+)", attrs, flags=re.I)
                gc = re.search(r"grid-column(?:-start)?:\s*(\d+)", attrs, flags=re.I)
                if gr and gc:
                    area_m = re.match(r"(\d+)/(\d+)", f"{gr.group(1)}/{gc.group(1)}")
            icon_m = re.search(r"board_icon_([a-z0-9_]+)\.png", inner, flags=re.I)
            icon = icon_m.group(1).lower() if icon_m else ""
            kind_m = re.match(r"([a-z0-9]+)", icon)
            kind = (kind_m.group(1) if kind_m else "common")
            if is_start:
                kind = "start"
            if area_m:
                nodes.append({
                    "r": int(area_m.group(1)), "c": int(area_m.group(2)),
                    "s": "start" if is_start else ("open" if is_open else "closed"),
                    "k": kind, "t": title, "i": icon,
                })
            if not is_open or is_start:
                continue
            unlocked += 1
            label, _, desc = title.partition(": ")
            key, val, pct = _num_tail(desc or label)
            if val is None:
                continue
            if label.lower().startswith("skill level up"):
                sk_name = key or (label.split(" - ", 1)[1].strip() if " - " in label else label)
                skills[sk_name] = skills.get(sk_name, 0) + val
            else:
                k = (key or label, pct)
                stats[k] = stats.get(k, 0) + val
        if total == 0:
            continue

        count_m = re.search(r'class="dae-count">\s*(\d+)\s+of\s+(\d+)\s+nodes open', chunk, flags=re.I)
        if count_m:
            unlocked, total = int(count_m.group(1)), int(count_m.group(2))
        effect_heads = list(re.finditer(r'<div class="win-sub">([^<]+)</div>', chunk, flags=re.I))
        for head_index, head_match in enumerate(effect_heads):
            section_start = head_match.end()
            section_end = effect_heads[head_index + 1].start() if head_index + 1 < len(effect_heads) else chunk.find("</aside>", section_start)
            if section_end < 0:
                section_end = len(chunk)
            rows_html = chunk[section_start:section_end]
            rows = [
                {"name": clean_text(n), "value": clean_text(v)}
                for n, v in re.findall(
                    r'<div class="r">\s*<span>(.*?)</span>\s*<b>(.*?)</b>\s*</div>',
                    rows_html, flags=re.I | re.S,
                )
            ]
            heading = head_match.group(1).strip().lower()
            if heading == "stat effect" and rows:
                stats = {(x["name"], ""): x["value"] for x in rows}
            elif heading == "skill effect" and rows:
                skills = {x["name"]: x["value"] for x in rows}

        cols = int(cols_m.group(1)) if cols_m else max([n["c"] for n in nodes] or [15])
        rows = int(rows_m.group(1)) if rows_m else max([n["r"] for n in nodes] or [15])
        boards.append({
            "name": name or f"Board {len(boards) + 1}",
            "unlocked": unlocked,
            "total": total,
            "cols": cols,
            "rows": rows,
            "nodes": nodes,
            "skills": [
                {"name": n, "value": v if isinstance(v, str) else f"+{int(v)}"}
                for n, v in skills.items()
            ],
            "stats": [
                {"name": k[0], "value": v if isinstance(v, str) else _fmt_num(v, k[1])}
                for k, v in stats.items()
            ],
        })
    return boards


def fetch_overview(srv_clean, name_clean):
    """ONE request: stats, divine powers, CP trend, profile, board list and equipment icons."""
    page = _get_text(f"{SIEL_ORIGIN}/eu/{srv_clean}/{name_clean}")
    if not page:
        return None
    ov = parse_overview(page)
    ov["slots"] = parse_overview_slots(page)
    return ov


def fetch_equipment_details(srv_clean, name_clean, overview=None):
    """Slow part: the /gear page with stats, stones and skills merged onto the overview slots."""
    if overview is None:
        overview = fetch_overview(srv_clean, name_clean)
    slots = [dict(x) for x in ((overview or {}).get("slots") or [])]
    gear_html = _get_text(f"{SIEL_ORIGIN}/eu/{srv_clean}/{name_clean}/gear", timeout=16)
    cards = parse_it_cards(gear_html) if gear_html else []
    return merge_gear(slots, cards)


def fetch_board(srv_clean, name_clean, board_id, name_hint="", timeout=14):
    """Slow part: one Daevanion board page with its full node layout."""
    page = _get_text(f"{SIEL_ORIGIN}/eu/{srv_clean}/{name_clean}/daevanion?board={board_id}", timeout=timeout)
    parsed = [x for x in (parse_daevanion_boards(page) if page else []) if x.get("nodes")]
    if not parsed:
        return None
    pick = next((x for x in parsed if name_hint and x["name"].lower() == name_hint.lower()), parsed[0])
    pick = dict(pick)
    pick["id"] = str(board_id)
    return pick


def scrape_siel_all(srv_clean, name_clean):
    """Everything in one go (used by the local Bridge, which has time to spare)."""
    result = {"equipment": [], "daevanion": [], "stats": {}, "divine": [], "cp": [], "profile": []}
    ov = fetch_overview(srv_clean, name_clean)
    if ov:
        for k in ("stats", "divine", "cp", "profile"):
            result[k] = ov[k]
    result["equipment"] = fetch_equipment_details(srv_clean, name_clean, ov)
    boards_meta = (ov or {}).get("boards") or []

    def load(b):
        full = fetch_board(srv_clean, name_clean, b["id"], b["name"]) or {}
        return {
            "id": b["id"], "name": b["name"], "unlocked": b["unlocked"], "total": b["total"],
            "cols": full.get("cols", 15), "rows": full.get("rows", 15),
            "nodes": full.get("nodes", []), "skills": full.get("skills", []), "stats": full.get("stats", []),
        }
    if boards_meta:
        try:
            with ThreadPoolExecutor(max_workers=6) as ex:
                result["daevanion"] = list(ex.map(load, boards_meta))
        except Exception:
            result["daevanion"] = [{"id": b["id"], "name": b["name"], "unlocked": b["unlocked"], "total": b["total"]} for b in boards_meta]
    return result


SCRAPED_KEYS = ("equipment", "daevanion", "stats", "divine", "cpTrend", "profile")


def apply_scraped(player, scraped):
    """Copies scraped Siel.tools data into the normalized player dict."""
    if not isinstance(scraped, dict):
        return
    eq = scraped.get("equipment")
    if isinstance(eq, list) and eq:
        player["equipment"] = [x for x in eq if isinstance(x, dict)]
        player["equipmentDetailed"] = _has_details(player["equipment"])
    dv = scraped.get("daevanion")
    if isinstance(dv, list) and dv:
        player["daevanion"] = [x for x in dv if isinstance(x, dict)]
    if isinstance(scraped.get("stats"), dict) and scraped["stats"] and not player.get("stats"):
        player["stats"] = scraped["stats"]
    for src, dst in (("divine", "divine"), ("cp", "cpTrend"), ("profile", "profile")):
        if isinstance(scraped.get(src), list) and scraped[src]:
            player[dst] = scraped[src]


def normalize_player(raw_data, name, server):
    if not isinstance(raw_data, dict):
        return None
    p = raw_data.get("player") if isinstance(raw_data.get("player"), dict) else raw_data
    if not isinstance(p, dict):
        return None

    cp = p.get("combatPower") or p.get("combat_power") or p.get("cp") or 0
    il = p.get("itemLevel") or p.get("item_level") or p.get("gearScore") or 0
    lv = p.get("level") or p.get("lv") or 45
    cls = p.get("className") or p.get("class") or p.get("job") or "Daeva"
    real_name = p.get("name") or name
    stats = p.get("stats") if isinstance(p.get("stats"), dict) else {}

    raw_daev = p.get("daevanion") or p.get("daevanionBoards") or p.get("boards") or []
    daev_list = []
    if isinstance(raw_daev, list):
        for item in raw_daev:
            if isinstance(item, dict):
                daev_list.append({
                    "id": str(item.get("id") or item.get("boardId") or item.get("board_id") or ""),
                    "name": item.get("name") or item.get("boardName") or "Board",
                    "unlocked": int(item.get("unlocked") or item.get("current") or 0),
                    "total": int(item.get("total") or item.get("max") or 88),
                })
    elif isinstance(raw_daev, dict):
        for k, v in raw_daev.items():
            if isinstance(v, dict):
                daev_list.append({
                    "name": str(k),
                    "unlocked": int(v.get("unlocked") or v.get("current") or 0),
                    "total": int(v.get("total") or v.get("max") or 88),
                })

    return {
        "player": {
            "name": str(real_name),
            "server": server.capitalize(),
            "level": int(lv),
            "className": str(cls),
            "combatPower": int(float(cp)),
            "itemLevel": int(float(il)),
            "stats": stats,
            "daevanion": daev_list,
            "equipment": [],
            "raw": p,
        }
    }


PLAYER_TTL = 60        # seconds a finished /player result is reused for every viewer
OVERVIEW_TTL = 300
EQUIP_TTL = 300
BOARD_TTL = 600
OVERVIEW_CACHE = {}
EQUIP_CACHE = {}
BOARD_CACHE = {}


def _trim(cache, limit=300):
    if len(cache) > limit:
        for k in sorted(cache, key=lambda x: cache[x][0])[: limit // 2]:
            cache.pop(k, None)


def _trim_store(limit=400):
    if len(CHAR_STORE) > limit:
        age = lambda k: max(CHAR_STORE[k].get("pushed_at", 0), CHAR_STORE[k].get("fetched_at", 0))
        for k in sorted(CHAR_STORE, key=age)[: limit // 4]:
            CHAR_STORE.pop(k, None)


def _has_details(equipment):
    return any((it.get("stats") or it.get("passives") or it.get("actives")) for it in (equipment or []) if isinstance(it, dict))


def apply_overview(player, ov):
    """Fast-path data from the single overview request."""
    if not ov:
        return
    if ov.get("stats") and not player.get("stats"):
        player["stats"] = ov["stats"]
    if ov.get("divine"):
        player["divine"] = ov["divine"]
    if ov.get("cp"):
        player["cpTrend"] = ov["cp"]
    if ov.get("profile"):
        player["profile"] = ov["profile"]
    if ov.get("boards"):
        player["daevanion"] = [dict(b) for b in ov["boards"]]
    if ov.get("slots"):
        player["equipment"] = [dict(x) for x in ov["slots"]]
        player["equipmentDetailed"] = False


def public_player(norm):
    """Response copy: Daevanion boards without their large node lists (loaded on demand)."""
    out = dict(norm)
    pl = dict(norm["player"])
    boards = []
    for b in pl.get("daevanion") or []:
        nb = {k: v for k, v in b.items() if k not in ("nodes", "skills", "stats", "cols", "rows")}
        nb["hasGrid"] = bool(b.get("nodes"))
        boards.append(nb)
    pl["daevanion"] = boards
    out["player"] = pl
    return out


def store_push(payload):
    """Stores data pushed by the local Bridge (residential IP, full detail)."""
    if not isinstance(payload, dict):
        return False, "Invalid payload"
    name = re.sub(r"[^a-zA-Z0-9_-]", "", str(payload.get("name", ""))).strip()
    srv = re.sub(r"[^a-zA-Z0-9]", "", str(payload.get("server", "nemon"))).lower() or "nemon"
    if not name:
        return False, "Missing name"
    norm = normalize_player(payload.get("data"), name, srv)
    if not norm:
        return False, "Unrecognised player data"
    key = f"{srv}:{name.lower()}"
    prev_pl = (CHAR_STORE.get(key) or {}).get("player") or {}
    scraped = payload.get("scraped")
    if not isinstance(scraped, dict):  # older Bridge versions
        scraped = {"equipment": payload.get("equipment"), "daevanion": payload.get("daevanion")}
    apply_scraped(norm["player"], scraped)
    for k in SCRAPED_KEYS:  # keep previous values for anything this push did not contain
        if not norm["player"].get(k) and prev_pl.get(k):
            norm["player"][k] = prev_pl[k]
    norm["player"]["equipmentDetailed"] = _has_details(norm["player"].get("equipment"))
    norm["pushed_at"] = time.time()
    CHAR_STORE[key] = norm
    _trim_store()
    p = norm["player"]
    return True, f"stored {len(p.get('equipment') or [])} items, {len(p.get('daevanion') or [])} boards, {len(p.get('stats') or {})} stats"


def _fetch_player_api(srv_clean, name_clean, srv_id):
    for url in (f"{SIEL_API_BASE}/{srv_id}/{name_clean}", f"{SIEL_API_BASE}/{srv_clean}/{name_clean}"):
        try:
            resp = cffi_requests.get(
                url,
                impersonate="chrome",
                headers={"Accept": "application/json, text/plain, */*", "Referer": f"{SIEL_ORIGIN}/eu/{srv_clean}/{name_clean}"},
                timeout=12,
            )
            if resp.status_code == 200:
                norm = normalize_player(resp.json(), name_clean, srv_clean)
                if norm and (norm["player"]["combatPower"] > 0 or norm["player"]["itemLevel"] > 0):
                    return norm, None
            elif resp.status_code == 404:
                return None, f"Player '{name_clean}' not found on {srv_clean.capitalize()}"
        except Exception:
            continue
    return None, None


def get_overview_cached(srv_clean, name_clean, max_age=OVERVIEW_TTL):
    key = f"{srv_clean}:{name_clean.lower()}"
    hit = OVERVIEW_CACHE.get(key)
    if hit and time.time() - hit[0] < max_age:
        return hit[1]
    ov = fetch_overview(srv_clean, name_clean)
    if ov:
        OVERVIEW_CACHE[key] = (time.time(), ov)
        _trim(OVERVIEW_CACHE)
    return ov


BOARD_IDS = ["31", "32", "33", "34", "35", "36"]


def fetch_boards_fallback(srv_clean, name_clean):
    """Used only when the overview page gave no board list: loads the six board pages directly."""
    def load(bid):
        try:
            return fetch_board(srv_clean, name_clean, bid, timeout=8)
        except Exception:
            return None
    ids = BOARD_IDS
    page = _get_text(f"{SIEL_ORIGIN}/eu/{srv_clean}/{name_clean}")
    found = [b["id"] for b in (parse_overview(page)["boards"] if page else [])]
    if found:
        ids = found
    with ThreadPoolExecutor(max_workers=6) as ex:
        return [b for b in ex.map(load, ids) if b]


def fetch_player(name, server):
    """FAST path: the player API and the Siel.tools overview page are requested in parallel.
    Item details and Daevanion layouts are loaded later, only when the viewer asks for them."""
    srv_clean = re.sub(r"[^a-zA-Z0-9]", "", server).lower() or "nemon"
    name_clean = re.sub(r"[^a-zA-Z0-9_-]", "", name).strip()
    if not name_clean:
        return None, "Invalid player name"
    key = f"{srv_clean}:{name_clean.lower()}"
    srv_id = SERVER_IDS.get(srv_clean, srv_clean if srv_clean.isdigit() else "2309")
    now = time.time()

    stored = CHAR_STORE.get(key)
    if stored and (now - stored.get("pushed_at", 0) < PUSH_FRESH_SECS or now - stored.get("fetched_at", 0) < PLAYER_TTL):
        spl = stored.get("player") or {}
        if not spl.get("daevanion"):
            full = fetch_boards_fallback(srv_clean, name_clean)
            if full:
                for b in full:
                    BOARD_CACHE[(key, b["id"])] = (now, b)
                _trim(BOARD_CACHE)
                spl["daevanion"] = [{k: b[k] for k in ("id", "name", "unlocked", "total")} for b in full]
        return stored, None

    with ThreadPoolExecutor(max_workers=1) as ex:
        ov_future = ex.submit(fetch_overview, srv_clean, name_clean)
        norm, err = _fetch_player_api(srv_clean, name_clean, srv_id)
        try:
            ov = ov_future.result(timeout=20)
        except Exception:
            ov = None

    if norm is None:
        if stored:
            return stored, None
        return None, err or f"Siel.tools rate-limited or '{name_clean}' unavailable on {srv_clean.capitalize()}"

    pl = norm["player"]
    ov_url = f"{SIEL_ORIGIN}/eu/{srv_clean}/{name_clean}"
    if ov:
        OVERVIEW_CACHE[key] = (now, ov)
        _trim(OVERVIEW_CACHE)
        apply_overview(pl, ov)
    if not pl.get("daevanion") or any(not b.get("id") for b in pl.get("daevanion", []) if isinstance(b, dict)):
        full = fetch_boards_fallback(srv_clean, name_clean)
        if full:
            for b in full:
                BOARD_CACHE[(key, b["id"])] = (now, b)
            _trim(BOARD_CACHE)
            pl["daevanion"] = [{k: b[k] for k in ("id", "name", "unlocked", "total")} for b in full]
    pl["scrape"] = {"overview": LAST_FETCH.get(ov_url, "unknown") if not ov else 200}
    if stored:
        old = stored.get("player") or {}
        for k in SCRAPED_KEYS:
            if not pl.get(k) and old.get(k):
                pl[k] = old[k]
        if stored.get("pushed_at"):
            norm["pushed_at"] = stored["pushed_at"]
    norm["fetched_at"] = now if (pl.get("daevanion") and pl.get("stats")) else 0
    CHAR_STORE[key] = norm
    _trim_store()
    return norm, None


def get_equipment(name, server):
    """SLOW path (only when the viewer opens the equipment panel)."""
    srv_clean = re.sub(r"[^a-zA-Z0-9]", "", server).lower() or "nemon"
    name_clean = re.sub(r"[^a-zA-Z0-9_-]", "", name).strip()
    if not name_clean:
        return None, "Invalid player name"
    key = f"{srv_clean}:{name_clean.lower()}"
    now = time.time()
    stored = CHAR_STORE.get(key) or {}
    spl = stored.get("player") or {}
    if spl.get("equipmentDetailed") and spl.get("equipment") and now - stored.get("pushed_at", 0) < PUSH_FRESH_SECS:
        return spl["equipment"], None
    hit = EQUIP_CACHE.get(key)
    if hit and now - hit[0] < EQUIP_TTL:
        return hit[1], None
    eq = fetch_equipment_details(srv_clean, name_clean, get_overview_cached(srv_clean, name_clean))
    if eq:
        if _has_details(eq):
            EQUIP_CACHE[key] = (now, eq)
            _trim(EQUIP_CACHE)
            if stored:
                spl["equipment"] = eq
                spl["equipmentDetailed"] = True
        return eq, None
    if spl.get("equipment"):
        return spl["equipment"], None
    return None, "Equipment unavailable right now"


def get_board(name, server, board_id):
    """SLOW path (only when the viewer opens a Daevanion board)."""
    srv_clean = re.sub(r"[^a-zA-Z0-9]", "", server).lower() or "nemon"
    name_clean = re.sub(r"[^a-zA-Z0-9_-]", "", name).strip()
    bid = re.sub(r"\D", "", str(board_id))
    if not name_clean or not bid:
        return None, "Invalid request"
    key = f"{srv_clean}:{name_clean.lower()}"
    now = time.time()
    stored = CHAR_STORE.get(key) or {}
    meta = next((b for b in ((stored.get("player") or {}).get("daevanion") or []) if str(b.get("id")) == bid), None)
    if meta and meta.get("nodes") and now - stored.get("pushed_at", 0) < PUSH_FRESH_SECS:
        return meta, None
    hit = BOARD_CACHE.get((key, bid))
    if hit and now - hit[0] < BOARD_TTL:
        return hit[1], None
    board = fetch_board(srv_clean, name_clean, bid, (meta or {}).get("name", ""))
    if board:
        if meta:
            if meta.get("name") and not str(meta["name"]).startswith("#"):
                board["name"] = meta["name"]
            board["unlocked"], board["total"] = meta.get("unlocked", board["unlocked"]), meta.get("total", board["total"])
        BOARD_CACHE[(key, bid)] = (now, board)
        _trim(BOARD_CACHE)
        return board, None
    if meta and meta.get("nodes"):
        return meta, None
    return None, "Board layout unavailable right now"


def debug_siel(name, server):
    """Diagnostics: shows what Siel.tools actually returns to this server."""
    srv_clean = re.sub(r"[^a-zA-Z0-9]", "", server).lower() or "nemon"
    name_clean = re.sub(r"[^a-zA-Z0-9_-]", "", name).strip()
    srv_id = SERVER_IDS.get(srv_clean, "2309")
    report = {"server": srv_clean, "name": name_clean, "checks": []}

    targets = [
        ("overview_html", f"{SIEL_ORIGIN}/eu/{srv_clean}/{name_clean}"),
        ("gear_html", f"{SIEL_ORIGIN}/eu/{srv_clean}/{name_clean}/gear"),
        ("daevanion_html", f"{SIEL_ORIGIN}/eu/{srv_clean}/{name_clean}/daevanion?board=31"),
        ("api_player", f"{SIEL_API_BASE}/{srv_id}/{name_clean}"),
        ("api_gear", f"{SIEL_API_BASE}/{srv_id}/{name_clean}/gear"),
        ("api_equipment", f"{SIEL_API_BASE}/{srv_id}/{name_clean}/equipment"),
        ("api_items", f"{SIEL_API_BASE}/{srv_id}/{name_clean}/items"),
    ]
    for label, url in targets:
        entry = {"label": label, "url": url}
        try:
            r = cffi_requests.get(url, impersonate="chrome", timeout=15,
                                  headers={"Referer": f"{SIEL_ORIGIN}/eu/{srv_clean}/{name_clean}"})
            body = r.text or ""
            entry["status"] = r.status_code
            entry["length"] = len(body)
            entry["content_type"] = r.headers.get("content-type", "")
            if label.endswith("_html"):
                entry["slot_links"] = len(re.findall(r'class="slot\s', body, flags=re.I))
                entry["it_cards"] = len(re.findall(r'class="it[\s"]', body, flags=re.I))
                entry["dae_grids"] = len(re.findall(r'dae-grid', body))
                entry["has_ov_stats"] = "ov-stats" in body
                entry["gauge_boards"] = len(re.findall(r'daevanion\?board=\d+', body))
                entry["it_name_spans"] = len(re.findall(r'it-name', body, flags=re.I))
                entry["has_script_root"] = bool(re.search(r'id="(root|app|__next|__nuxt)"', body, flags=re.I))
                entry["snippet"] = clean_text(body[:600]) if r.status_code != 200 else body[:800]
            else:
                entry["snippet"] = body[:500]
                try:
                    js = r.json()
                    entry["json_top_keys"] = list(js.keys())[:30] if isinstance(js, dict) else f"list[{len(js)}]"
                    pl = js.get("player") if isinstance(js, dict) else None
                    if isinstance(pl, dict):
                        entry["player_keys"] = list(pl.keys())[:40]
                except Exception:
                    pass
        except Exception as e:
            entry["error"] = f"{type(e).__name__}: {e}"
        report["checks"].append(entry)
    return report


def scrape_board(url, board_type):
    found = []
    try:
        resp = cffi_requests.get(url, impersonate="chrome", headers={"Accept-Language": "en-US,en;q=0.9"}, timeout=15)
        pattern = rf'<a[^>]+href="(/en-us/board/{board_type}/view\?articleId=[^"]+)"[^>]*>(.*?)</a>'
        for href, raw_title in re.findall(pattern, resp.text, flags=re.I | re.S):
            title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw_title)).strip()
            if len(title) > 4:
                found.append({"title": title, "url": f"https://aion2.plaync.com{href}", "source": "NCSOFT Official"})
            if len(found) >= 5:
                break
    except Exception:
        pass
    return found


def fetch_official_news():
    now = time.time()
    if NEWS_CACHE["data"] and now - NEWS_CACHE["ts"] < 900:
        return NEWS_CACHE["data"]
    items = scrape_board(UPDATE_LIST_URL, "update") + scrape_board(NOTICE_LIST_URL, "notice")
    if not items:
        items = [{"title": "AION 2 Official Patch Notes & Updates", "url": UPDATE_LIST_URL, "source": "NCSOFT Official"}]
    NEWS_CACHE["ts"] = now
    NEWS_CACHE["data"] = items
    return items


class HubHandler(BaseHTTPRequestHandler):
    def _send_json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Push-Token, X-Extension-JWT")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Push-Token, X-Extension-JWT")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path not in ("/push", "/verify-bits"):
            return self._send_json(404, {"error": "Not found"})
        if parsed.path == "/verify-bits" and not BITS_ROUTES_ENABLED:
            return self._send_json(503, {"ok": False, "error": "Bits staging routes are disabled"})

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > 2_000_000:
            return self._send_json(400, {"error": "Bad body size"})
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return self._send_json(400, {"error": "Invalid JSON"})

        if parsed.path == "/verify-bits":
            if not isinstance(payload, dict):
                return self._send_json(400, {"ok": False, "error": "Invalid request body"})

            extension_jwt = self.headers.get("X-Extension-JWT", "").strip()
            if not extension_jwt:
                return self._send_json(401, {"ok": False, "error": "Missing Twitch Extension authorization"})

            try:
                viewer = verify_extension_viewer_token(extension_jwt)
            except BitsVerificationError:
                return self._send_json(401, {"ok": False, "error": "Invalid or expired Twitch Extension authorization"})
            except BitsConfigurationError:
                return self._send_json(503, {"ok": False, "error": "Bits verification is not configured"})

            try:
                verified = verify_viewer_bits_receipt(
                    payload.get("transactionReceipt"),
                    payload.get("transactionID"),
                    viewer,
                    payload.get("domainID"),
                )
            except BitsVerificationError as exc:
                return self._send_json(400, {"ok": False, "error": str(exc)})
            except BitsConfigurationError:
                return self._send_json(503, {"ok": False, "error": "Bits verification is not configured"})
            except Exception:
                return self._send_json(502, {"ok": False, "error": "Twitch transaction verification is temporarily unavailable"})

            try:
                result = record_verified_purchase(verified)
            except BitsVerificationError as exc:
                return self._send_json(409, {"ok": False, "error": str(exc)})
            except Exception:
                return self._send_json(503, {"ok": False, "error": "Theme ownership storage is temporarily unavailable"})

            return self._send_json(200, result)

        if PUSH_TOKEN and self.headers.get("X-Push-Token", "") != PUSH_TOKEN:
            return self._send_json(403, {"error": "Forbidden"})
        ok, msg = store_push(payload)
        return self._send_json(200 if ok else 400, {"ok": ok, "message": msg})

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)

        if parsed.path == "/viewer/themes":
            if not BITS_ROUTES_ENABLED:
                return self._send_json(503, {"ok": False, "error": "Bits staging routes are disabled"})
            extension_jwt = self.headers.get("X-Extension-JWT", "").strip()
            if not extension_jwt:
                return self._send_json(401, {"ok": False, "error": "Missing Twitch Extension authorization"})
            try:
                viewer = verify_extension_viewer_token(extension_jwt)
            except BitsVerificationError:
                return self._send_json(401, {"ok": False, "error": "Invalid or expired Twitch Extension authorization"})
            except BitsConfigurationError:
                return self._send_json(503, {"ok": False, "error": "Theme ownership is not configured"})

            try:
                skins = list_viewer_skins(viewer["twitch_user_id"])
            except Exception:
                return self._send_json(503, {"ok": False, "error": "Theme ownership storage is temporarily unavailable"})
            return self._send_json(200, {"ok": True, "skins": skins})

        if parsed.path in ("/", "/health"):
            return self._send_json(200, {"status": "AION DAEVA HUB Backend Running", "version": "0.0.21-staging", "cached": len(CHAR_STORE), "bits_staging_enabled": BITS_ROUTES_ENABLED})

        if parsed.path == "/player":
            name = (qs.get("name") or [""])[0]
            server = (qs.get("server") or ["Nemon"])[0]
            data, err = fetch_player(name, server)
            if data:
                return self._send_json(200, public_player(data))
            return self._send_json(404, {"error": err or "Player not found"})

        if parsed.path == "/equipment":
            name = (qs.get("name") or [""])[0]
            server = (qs.get("server") or ["Nemon"])[0]
            eq, err = get_equipment(name, server)
            if eq is not None:
                return self._send_json(200, {"equipment": eq, "detailed": _has_details(eq)})
            return self._send_json(404, {"error": err or "Equipment unavailable"})

        if parsed.path == "/daevanion":
            name = (qs.get("name") or [""])[0]
            server = (qs.get("server") or ["Nemon"])[0]
            board_id = (qs.get("board") or [""])[0]
            board, err = get_board(name, server, board_id)
            if board:
                return self._send_json(200, {"board": board})
            return self._send_json(404, {"error": err or "Board unavailable"})

        if parsed.path == "/debug":
            name = (qs.get("name") or ["Teiza"])[0]
            server = (qs.get("server") or ["Nemon"])[0]
            return self._send_json(200, debug_siel(name, server))

        if parsed.path == "/news":
            return self._send_json(200, {"items": fetch_official_news()})

        return self._send_json(404, {"error": "Not found"})

    def log_message(self, format, *args):
        return


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), HubHandler)
    print(f"AION DAEVA HUB Backend v0.0.21-staging listening on port {PORT}")
    print(f"Bits staging routes enabled: {BITS_ROUTES_ENABLED}")
    server.serve_forever()
