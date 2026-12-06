import html as html_lib
from html.parser import HTMLParser
import json
from concurrent.futures import ThreadPoolExecutor
import os
import re
import time
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from curl_cffi import requests as cffi_requests

import eu_character_api as eu_api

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
EU_PLAYER_TTL = 300  # shared profile cache for five minutes
EU_EQUIP_PARTIAL_TTL = 15  # pause before retrying remaining item tooltips
EU_PLAYER_META = {}  # character key -> EU identity + official equipment response
EU_EQUIP_CACHE = {}  # character key -> (timestamp, items, complete)
EU_BOARD_CACHE = {}  # (character key, board id) -> (timestamp, board)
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


class _SielNode:
    """Small HTML tree node used to parse Siel.tools' nested equipment markup."""
    def __init__(self, tag="document", attrs=None, parent=None):
        self.tag = tag
        self.attrs = dict(attrs or [])
        self.parent = parent
        self.children = []

    def walk(self):
        yield self
        for child in self.children:
            if isinstance(child, _SielNode):
                yield from child.walk()

    def text_content(self):
        parts = []
        for child in self.children:
            parts.append(child.text_content() if isinstance(child, _SielNode) else child)
        return " ".join(parts)


def _siel_classes(node):
    return set((node.attrs.get("class") or "").lower().split())


def _siel_has_class(node, class_name):
    return class_name.lower() in _siel_classes(node)


def _siel_text(node):
    return re.sub(r"\s+", " ", html_lib.unescape(node.text_content())).strip()


def _siel_find(node, class_name):
    return next((x for x in node.walk() if x is not node and _siel_has_class(x, class_name)), None)


def _siel_find_all(node, class_name):
    return [x for x in node.walk() if x is not node and _siel_has_class(x, class_name)]


def _siel_lines(node, class_name):
    block = _siel_find(node, class_name)
    if not block:
        return []
    direct_spans = [x for x in block.children if isinstance(x, _SielNode) and x.tag == "span"]
    values = [_siel_text(x) for x in direct_spans] if direct_spans else [_siel_text(block)]
    return [x for x in values if x]


def _siel_slot_id(node):
    cur = node
    while cur is not None:
        raw_id = cur.attrs.get("id", "")
        match = re.search(r"(?:^|-)slot-(\d+|wings|pet)$", raw_id, re.I)
        if match:
            return match.group(1).lower()
        match = re.fullmatch(r"slot-(\d+|wings|pet)", raw_id, re.I)
        if match:
            return match.group(1).lower()
        cur = cur.parent
    return ""


def _siel_item_icon(node):
    for candidate in node.walk():
        if candidate.tag != "img":
            continue
        src = candidate.attrs.get("src", "")
        cur = candidate.parent
        in_skills = False
        while cur is not None and cur is not node:
            if _siel_has_class(cur, "it-skills") or _siel_has_class(cur, "arc-skills"):
                in_skills = True
                break
            cur = cur.parent
        if not in_skills and src and "_SKILL_" not in src.upper():
            return html_lib.unescape(src)
    return ""


def _siel_skill_lines(node):
    """PASSIVE/ACTIVE CLASSIFIER V2 — classify skill icons using flexible metadata.

    Siel has used more than one passive-icon filename convention. Do not rely
    only on the exact substring ``_SKILL_PASSIVE_``: also inspect image alt/title,
    CSS classes, and common data attributes. Everything not positively marked
    passive retains the previous active fallback, preserving the existing API
    response shape and the current UI.
    """
    passives, actives = [], []
    for skill_block in node.walk():
        if not (_siel_has_class(skill_block, "it-skills") or _siel_has_class(skill_block, "arc-skills")):
            continue
        skills = _siel_find_all(skill_block, "sk")
        for skill in skills:
            name_node = _siel_find(skill, "sk-n")
            name = _siel_text(name_node) if name_node else ""
            ranks = [x for x in skill.walk() if x.tag == "b"]
            rank = _siel_text(ranks[-1]) if ranks else ""
            line = name or _siel_text(skill)
            if name and rank and rank not in line:
                line = f"{name} {rank}"
            if not line:
                continue

            # Siel may identify passive skills in the image filename, its
            # alt/title, or a class/data attribute on the image or .sk wrapper.
            hints = []
            for element in skill.walk():
                attrs = element.attrs or {}
                for attr_name in (
                    "src", "alt", "title", "class", "aria-label",
                    "data-type", "data-kind", "data-skill-type", "data-skill",
                    "data-icon",
                ):
                    value = attrs.get(attr_name, "")
                    if value:
                        hints.append(str(value))
            passive = any("passive" in value.casefold() for value in hints)

            target = passives if passive else actives
            if line not in target:
                target.append(line)
    return passives, actives
class _SielHTMLParser(HTMLParser):
    VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _SielNode()
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _SielNode(tag.lower(), attrs, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag.lower() not in self.VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1].children.append(_SielNode(tag.lower(), attrs, self.stack[-1]))

    def handle_endtag(self, tag):
        tag = tag.lower()
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        if data:
            self.stack[-1].children.append(data)


def _parse_siel_item(node):
    classes = _siel_classes(node)
    if "it" in classes:
        item_type = "equipment"
        name_classes = ("it-name",)
        fallback_slot = "Equipment"
    elif "arc" in classes:
        item_type = "arcana"
        name_classes = ("it-name", "arc-name")
        fallback_slot = "Arcana"
    elif "wing" in classes:
        item_type = "wing"
        name_classes = ("wing-name", "it-name", "name")
        fallback_slot = "Wings"
    elif "pet" in classes:
        item_type = "pet"
        name_classes = ("pet-name", "it-name", "name")
        fallback_slot = "Pet"
    else:
        return None

    name_node = None
    for cls in name_classes:
        name_node = _siel_find(node, cls)
        if name_node:
            break
    name = _siel_text(name_node) if name_node else ""
    if not name:
        title = node.attrs.get("title", "")
        name = html_lib.unescape(title).strip()
    if not name:
        return None

    slot_id = _siel_slot_id(node)
    if not slot_id:
        # Some Siel page variants put the slot id on a child rather than the card root.
        for child in node.walk():
            raw_id = child.attrs.get("id", "")
            match = re.fullmatch(r"slot-(\d+|wings|pet)", raw_id, re.I)
            if match:
                slot_id = match.group(1).lower()
                break

    rarity_classes = _siel_classes(name_node) if name_node else set()
    rarity_classes |= classes
    rarity = _grade_of(" ".join(rarity_classes)) if rarity_classes else "Unique"

    enchant = None
    for candidate in node.walk():
        if _siel_has_class(candidate, "ench"):
            match = re.search(r"\+?\s*(\d+)", _siel_text(candidate))
            if match:
                enchant = int(match.group(1))
                break

    meta_node = _siel_find(node, "it-meta")
    meta = _siel_text(meta_node) if meta_node else ""
    item_level = None
    level_match = re.search(r"(?:item\s*)?lv\.?\s*(\d+)", meta, re.I)
    if level_match:
        item_level = int(level_match.group(1))

    stats = _siel_lines(node, "it-main") + _siel_lines(node, "arc-main")
    exceed_node = _siel_find(node, "exceed")
    if exceed_node:
        exceed = _siel_text(exceed_node)
        if exceed:
            stats.insert(0, exceed)

    additional_stats = _siel_lines(node, "it-sub")
    magic_stones = []
    stones_block = _siel_find(node, "it-stones")
    if stones_block:
        stone_nodes = _siel_find_all(stones_block, "st")
        for stone in stone_nodes:
            stone_text = _siel_text(stone)
            if not stone_text:
                continue
            stone_type = html_lib.unescape(stone.attrs.get("title", "")).strip()
            magic_stones.append(f"[{stone_type}] {stone_text}" if stone_type else stone_text)
        if not stone_nodes:
            magic_stones = _siel_lines(node, "it-stones")

    passives, actives = _siel_skill_lines(node)
    appearance = "Skin" if item_type == "wing" and "skin" in classes else None
    pet_level_node = _siel_find(node, "pet-lv") if item_type == "pet" else None
    pet_level = _siel_text(pet_level_node) if pet_level_node else None

    slot = SLOT_NAMES.get(slot_id, fallback_slot)
    if meta and "·" in meta:
        slot = meta.split("·", 1)[0].strip() or slot

    item = {
        "name": name,
        "id": slot_id or None,
        "slot": slot,
        "itemType": item_type,
        "icon": _siel_item_icon(node),
        "rarity": rarity,
        "enchant": enchant,
        "meta": meta,
        "itemLevel": item_level,
        "stats": stats,
        "additionalStats": additional_stats,
        "magicStones": magic_stones,
        "passives": passives,
        "actives": actives,
    }
    if appearance:
        item["appearance"] = appearance
    if pet_level:
        item["level"] = pet_level
    return item


def parse_it_cards(gear_html):
    """Parse equipment, Arcana, Wings/skins and Pets from Siel.tools /gear HTML."""
    if not gear_html:
        return []
    parser = _SielHTMLParser()
    try:
        parser.feed(gear_html)
        parser.close()
    except Exception:
        return []

    cards = []
    target_classes = {"it", "arc", "wing", "pet"}
    for node in parser.root.walk():
        classes = _siel_classes(node)
        if not (classes & target_classes):
            continue
        card = _parse_siel_item(node)
        if card:
            cards.append(card)

    # Prefer the equipped wing item over a separate cosmetic skin when both are present.
    cards.sort(key=lambda x: 1 if x.get("appearance") else 0)
    return cards

LAST_FETCH = {}  # url -> HTTP status / error name of the last request (shown in /player diagnostics)


def _get_text(url, timeout=14):
    """Fetch Siel HTML while respecting a shared 429 cooldown.

    A 429 applies to the Siel host, so do not immediately retry with another
    browser fingerprint or let concurrent requests keep hammering it.
    TLS certificate verification remains enabled by curl_cffi.
    """
    global _SIEL_RATE_LIMIT_UNTIL
    now = time.time()
    with _SIEL_RATE_LIMIT_LOCK:
        remaining = _SIEL_RATE_LIMIT_UNTIL - now
    if remaining > 0:
        LAST_FETCH[url] = f"429 cooldown ({int(remaining) + 1}s remaining)"
        return None

    status = "error"
    for impersonation in ("chrome", "safari"):
        try:
            response = cffi_requests.get(
                url,
                impersonate=impersonation,
                timeout=timeout,
                headers={"Accept-Language": "en-US,en;q=0.9"},
            )
            status = response.status_code
            if response.status_code == 200:
                LAST_FETCH[url] = 200
                return response.text

            if response.status_code == 429:
                retry_header = response.headers.get("Retry-After", "")
                try:
                    cooldown = max(1, int(float(retry_header))) if retry_header else 90
                except (TypeError, ValueError):
                    cooldown = 90
                # Never shorten a cooldown already set by another request.
                with _SIEL_RATE_LIMIT_LOCK:
                    _SIEL_RATE_LIMIT_UNTIL = max(
                        _SIEL_RATE_LIMIT_UNTIL, time.time() + cooldown
                    )
                status = f"429 cooldown ({cooldown}s)"
                break

            # A second fingerprint may be tried for access-denied/service
            # responses, but never for 429 rate limiting.
            if response.status_code not in (403, 503):
                break
        except Exception as exc:
            status = type(exc).__name__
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
            "itemType": ("arcana" if slot_id in ("41", "42", "43", "44", "45") else ("wing" if slot_id == "wings" else ("pet" if slot_id == "pet" else "equipment"))),
            "stats": [], "additionalStats": [], "magicStones": [], "passives": [], "actives": [],
            "level": None, "appearance": None, "itemLevel": None, "meta": "",
        })
    return items

def merge_gear(overview_items, gear_cards):
    """Merge detailed item data onto overview slots without mixing item categories."""
    detail_keys = (
        "stats", "additionalStats", "magicStones", "passives", "actives",
        "meta", "itemLevel", "level", "appearance", "itemType",
    )
    if not overview_items:
        for idx, card in enumerate(gear_cards, start=1):
            if not card.get("id"):
                card["id"] = str(idx)
        return gear_cards

    used = set()

    def pick(overview_item):
        candidates = [
            i for i, card in enumerate(gear_cards)
            if i not in used
            and card.get("name", "").strip().casefold() == overview_item.get("name", "").strip().casefold()
            and (not overview_item.get("itemType") or not card.get("itemType")
                 or overview_item.get("itemType") == card.get("itemType"))
        ]
        for i in candidates:
            if gear_cards[i].get("enchant") == overview_item.get("enchant"):
                return i
        return candidates[0] if candidates else None

    for overview_item in overview_items:
        idx = pick(overview_item)
        if idx is None:
            continue
        used.add(idx)
        card = gear_cards[idx]
        for key in detail_keys:
            value = card.get(key)
            if value not in (None, "", []):
                overview_item[key] = value
        if not overview_item.get("icon") and card.get("icon"):
            overview_item["icon"] = card["icon"]
        if overview_item.get("enchant") is None and card.get("enchant") is not None:
            overview_item["enchant"] = card["enchant"]

    for idx, card in enumerate(gear_cards):
        if idx not in used:
            if not card.get("id"):
                card["id"] = str(100 + idx)
            overview_items.append(card)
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
# DAEVA SINGLE-FLIGHT + SIEL 429 GUARD
_SIEL_RATE_LIMIT_UNTIL = 0.0
_SIEL_RATE_LIMIT_LOCK = threading.Lock()
EQUIP_INFLIGHT = {}  # character/server key -> shared in-flight Event
EQUIP_INFLIGHT_LOCK = threading.Lock()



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
    detail_fields = ("stats", "additionalStats", "magicStones", "passives", "actives", "level", "appearance", "itemLevel")
    return any(any(it.get(key) not in (None, "", []) for key in detail_fields)
               for it in (equipment or []) if isinstance(it, dict))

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
    # Internal NCSOFT lookup parameters stay server-side; the Extension only needs display fields.
    pl["equipment"] = [
        {k: v for k, v in item.items() if not str(k).startswith("_")}
        for item in (pl.get("equipment") or []) if isinstance(item, dict)
    ]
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
    EU_PLAYER_META.pop(key, None)
    EU_EQUIP_CACHE.pop(key, None)
    for board_cache_key in [x for x in EU_BOARD_CACHE if x[0] == key]:
        EU_BOARD_CACHE.pop(board_cache_key, None)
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
    """Fetch any character on an official EU server; retain fresh Bridge pushes for the owner."""
    srv_clean = re.sub(r"[^a-zA-Z0-9]", "", str(server or "Nemon")).lower() or "nemon"
    name_clean = re.sub(r"[^a-zA-Z0-9_-]", "", str(name or "")).strip()
    if not name_clean:
        return None, eu_api.EUCharacterApiError(400, "Invalid player name")

    key = f"{srv_clean}:{name_clean.lower()}"
    now = time.time()
    stored = CHAR_STORE.get(key) or {}

    # The local Bridge's fresh owner profile remains the preferred source.
    if stored.get("pushed_at") and now - stored.get("pushed_at", 0) < PUSH_FRESH_SECS:
        return stored, None

    # Reuse an already-resolved official EU profile across Twitch viewers.
    if key in EU_PLAYER_META and now - stored.get("fetched_at", 0) < EU_PLAYER_TTL:
        return stored, None

    try:
        payload = eu_api.fetch_character(name_clean, str(server or "Nemon").strip())
        norm = eu_api.build_player(payload)
        if not norm or not isinstance(norm.get("player"), dict):
            raise eu_api.EUCharacterApiError(502, "NCSOFT returned an unusable character profile")

        EU_PLAYER_META[key] = {
            "identity": payload["identity"],
            "equipment_response": payload["equipment"],
            "fetched_at": now,
        }
        CHAR_STORE[key] = norm
        EU_EQUIP_CACHE.pop(key, None)
        for board_cache_key in [x for x in EU_BOARD_CACHE if x[0] == key]:
            EU_BOARD_CACHE.pop(board_cache_key, None)
        _trim_store()
        return norm, None
    except eu_api.EUCharacterApiError as exc:
        # Never silently substitute another server or another character.
        return None, exc
    except Exception as exc:
        return None, eu_api.EUCharacterApiError(
            502, f"EU character lookup failed ({type(exc).__name__})"
        )


def _fetch_player_siel(name, server):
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



def _get_equipment_eu(name, server, key, meta):
    """Fetch EU item tooltips sequentially, with per-character single-flight and partial caching."""
    now = time.time()
    cached = EU_EQUIP_CACHE.get(key)
    if cached:
        age = now - cached[0]
        ttl = EQUIP_TTL if cached[2] else EU_EQUIP_PARTIAL_TTL
        if age < ttl:
            return cached[1], None

    with EQUIP_INFLIGHT_LOCK:
        event = EQUIP_INFLIGHT.get(key)
        is_owner = event is None
        if is_owner:
            event = threading.Event()
            EQUIP_INFLIGHT[key] = event

    if not is_owner:
        event.wait(timeout=60)
        current = (CHAR_STORE.get(key) or {}).get("player") or {}
        equipment = current.get("equipment")
        if equipment is not None:
            return equipment, None
        return None, "Equipment refresh is already in progress; try again shortly"

    try:
        stored_entry = CHAR_STORE.get(key) or {}
        stored_player = stored_entry.get("player") or {}
        base_items = stored_player.get("equipment") or []
        items, complete, details_count, detail_error = eu_api.fetch_equipment_details(
            meta["identity"], base_items, meta["equipment_response"]
        )
        stored_player["equipment"] = items
        stored_player["equipmentDetailed"] = bool(complete)
        timestamp = time.time()
        EU_EQUIP_CACHE[key] = (timestamp, items, bool(complete))
        if len(EU_EQUIP_CACHE) > 300:
            oldest = sorted(EU_EQUIP_CACHE, key=lambda x: EU_EQUIP_CACHE[x][0])[:75]
            for cache_key in oldest:
                EU_EQUIP_CACHE.pop(cache_key, None)
        print(
            f"[EU EQUIPMENT] {stored_player.get('name', name)} / {stored_player.get('server', server)}: "
            f"{details_count} tooltips fetched; complete={bool(complete)}"
        )
        return items, None
    except eu_api.EUCharacterApiError as exc:
        current = (CHAR_STORE.get(key) or {}).get("player") or {}
        if current.get("equipment") is not None:
            current["equipmentDetailed"] = False
            return current["equipment"], None
        return None, exc
    except Exception as exc:
        return None, eu_api.EUCharacterApiError(
            502, f"EU equipment details failed ({type(exc).__name__})"
        )
    finally:
        with EQUIP_INFLIGHT_LOCK:
            if EQUIP_INFLIGHT.get(key) is event:
                EQUIP_INFLIGHT.pop(key, None)
            event.set()


def get_equipment(name, server):
    """Use official EU item-detail APIs for dynamic profiles; keep the old Bridge path intact."""
    srv_clean = re.sub(r"[^a-zA-Z0-9]", "", str(server or "Nemon")).lower() or "nemon"
    name_clean = re.sub(r"[^a-zA-Z0-9_-]", "", str(name or "")).strip()
    key = f"{srv_clean}:{name_clean.lower()}"
    meta = EU_PLAYER_META.get(key)
    if meta:
        return _get_equipment_eu(name_clean, server, key, meta)
    return _get_equipment_siel(name, server)


def _get_equipment_siel(name, server):
    """Load equipment once per character/server for concurrent viewers."""
    srv_clean = re.sub(r"[^a-zA-Z0-9]", "", str(server or "")).lower() or "nemon"
    name_clean = re.sub(r"[^a-zA-Z0-9_-]", "", str(name or "")).strip()
    if not name_clean:
        return None, "Invalid player name"

    key = f"{srv_clean}:{name_clean.lower()}"

    def cached_equipment(allow_stale=False):
        current = time.time()
        stored_entry = CHAR_STORE.get(key) or {}
        stored_player = stored_entry.get("player") or {}
        pushed_equipment = stored_player.get("equipment")
        pushed_at = stored_entry.get("pushed_at", 0)
        if (pushed_equipment and stored_player.get("equipmentDetailed")
                and current - pushed_at < PUSH_FRESH_SECS):
            return pushed_equipment

        cached = EQUIP_CACHE.get(key)
        if cached and (allow_stale or current - cached[0] < EQUIP_TTL):
            return cached[1]

        # Overview-only slots are a fallback, not a successful detail cache:
        # the initial /equipment request must still try to load the /gear page.
        if allow_stale and pushed_equipment:
            return pushed_equipment
        return None

    # Fast paths are checked before registering an in-flight request.
    ready = cached_equipment(allow_stale=False)
    if ready:
        return ready, None

    with EQUIP_INFLIGHT_LOCK:
        event = EQUIP_INFLIGHT.get(key)
        is_owner = event is None
        if is_owner:
            event = threading.Event()
            EQUIP_INFLIGHT[key] = event

    if not is_owner:
        # Other viewers share the same upstream request instead of issuing
        # duplicate Siel requests for the same character.
        event.wait(timeout=45)
        ready = cached_equipment(allow_stale=True)
        if ready:
            return ready, None
        return None, "Equipment refresh is already in progress; try again shortly"

    try:
        stored_entry = CHAR_STORE.get(key) or {}
        stored_player = stored_entry.get("player") or {}
        previous_cache = EQUIP_CACHE.get(key)

        # Reuse an overview already loaded by /player, but do not make a second
        # Siel HTML request just to build equipment. The /gear page carries its
        # own slot IDs, so the parser can build the equipment list by itself.
        overview_entry = OVERVIEW_CACHE.get(key)
        overview_cached = bool(
            overview_entry and time.time() - overview_entry[0] < OVERVIEW_TTL
        )
        overview = overview_entry[1] if overview_cached else {}
        equipment = fetch_equipment_details(srv_clean, name_clean, overview)

        if equipment and _has_details(equipment):
            fetched_at = time.time()
            EQUIP_CACHE[key] = (fetched_at, equipment)
            _trim(EQUIP_CACHE)
            if stored_entry and stored_player:
                stored_player["equipment"] = equipment
                stored_player["equipmentDetailed"] = True
            return equipment, None

        # Keep valid overview icons even when /gear was rate-limited or returned
        # markup without detail fields. Do not mark overview-only data detailed.
        if equipment:
            if stored_player and not stored_player.get("equipment"):
                stored_player["equipment"] = equipment
            if previous_cache and previous_cache[1]:
                return previous_cache[1], None
            return equipment, None

        fallback = cached_equipment(allow_stale=True)
        if fallback:
            return fallback, None
        # Include safe upstream HTTP/status diagnostics in the response. This
        # reads the statuses from the current request; it makes no extra calls.
        gear_url = f"{SIEL_ORIGIN}/eu/{srv_clean}/{name_clean}/gear"
        overview_status = "cache-hit" if overview_cached else "skipped (gear-only fetch)"
        gear_status = LAST_FETCH.get(gear_url, "not-recorded")
        return None, (
            "Equipment unavailable right now "
            f"(overview={overview_status}; gear={gear_status})"
        )
    finally:
        with EQUIP_INFLIGHT_LOCK:
            if EQUIP_INFLIGHT.get(key) is event:
                EQUIP_INFLIGHT.pop(key, None)
            event.set()

def _get_board_siel(name, server, board_id):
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



def get_board(name, server, board_id):
    """Load a Daevanion board from NCSOFT for any dynamically searched EU character."""
    srv_clean = re.sub(r"[^a-zA-Z0-9]", "", str(server or "Nemon")).lower() or "nemon"
    name_clean = re.sub(r"[^a-zA-Z0-9_-]", "", str(name or "")).strip()
    bid = re.sub(r"\D", "", str(board_id))
    if not name_clean or not bid:
        return None, eu_api.EUCharacterApiError(400, "Invalid Daevanion request")
    key = f"{srv_clean}:{name_clean.lower()}"
    player_meta = EU_PLAYER_META.get(key)
    if not player_meta:
        return _get_board_siel(name, server, board_id)

    now = time.time()
    cache_key = (key, bid)
    cached = EU_BOARD_CACHE.get(cache_key)
    if cached and now - cached[0] < BOARD_TTL:
        return cached[1], None
    summary = next(
        (
            item for item in ((CHAR_STORE.get(key) or {}).get("player") or {}).get("daevanion", [])
            if str(item.get("id")) == bid
        ),
        None,
    )
    try:
        raw = eu_api.fetch_board(player_meta["identity"], bid)
        board = eu_api.map_board(raw, summary)
        EU_BOARD_CACHE[cache_key] = (now, board)
        if len(EU_BOARD_CACHE) > 300:
            oldest = sorted(EU_BOARD_CACHE, key=lambda x: EU_BOARD_CACHE[x][0])[:75]
            for old_key in oldest:
                EU_BOARD_CACHE.pop(old_key, None)
        return board, None
    except eu_api.EUCharacterApiError as exc:
        return None, exc
    except Exception as exc:
        return None, eu_api.EUCharacterApiError(
            502, f"EU Daevanion lookup failed ({type(exc).__name__})"
        )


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
    def _send_json(self, code, payload, extra_headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Push-Token, X-Extension-JWT")
        self.send_header("Access-Control-Expose-Headers", "Retry-After")
        for header_name, header_value in (extra_headers or {}).items():
            self.send_header(str(header_name), str(header_value))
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
            return self._send_json(200, {"status": "AION DAEVA HUB Backend Running", "version": "0.0.22-staging", "cached": len(CHAR_STORE), "bits_staging_enabled": BITS_ROUTES_ENABLED})

        if parsed.path == "/player":
            name = (qs.get("name") or [""])[0]
            server = (qs.get("server") or ["Nemon"])[0]
            data, err = fetch_player(name, server)
            if data:
                return self._send_json(200, public_player(data))
            status = getattr(err, "status", 404)
            return self._send_json(status, {"error": str(err) if err else "Player not found"})

        if parsed.path == "/equipment":
            name = (qs.get("name") or [""])[0]
            server = (qs.get("server") or ["Nemon"])[0]
            eq, err = get_equipment(name, server)
            if eq is not None:
                srv_key = re.sub(r"[^a-zA-Z0-9]", "", str(server or "Nemon")).lower() or "nemon"
                name_key = re.sub(r"[^a-zA-Z0-9_-]", "", str(name or "")).strip().lower()
                key = f"{srv_key}:{name_key}"
                eu_player = (CHAR_STORE.get(key) or {}).get("player") or {}
                detailed = bool(eu_player.get("equipmentDetailed")) if key in EU_PLAYER_META else _has_details(eq)
                return self._send_json(200, {"equipment": eq, "detailed": detailed})
            error_message = err or "Equipment unavailable"
            if "429 cooldown" in error_message.lower():
                retry_after = max(1, int(_SIEL_RATE_LIMIT_UNTIL - time.time() + 0.999))
                return self._send_json(
                    429,
                    {"error": error_message, "retryAfter": retry_after},
                    {"Retry-After": retry_after},
                )
            return self._send_json(getattr(err, "status", 404), {"error": str(err) if err else error_message})

        if parsed.path == "/daevanion":
            name = (qs.get("name") or [""])[0]
            server = (qs.get("server") or ["Nemon"])[0]
            board_id = (qs.get("board") or [""])[0]
            board, err = get_board(name, server, board_id)
            if board:
                return self._send_json(200, {"board": board})
            return self._send_json(getattr(err, "status", 404), {"error": str(err) if err else "Board unavailable"})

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
    print(f"AION DAEVA HUB Backend v0.0.22-staging listening on port {PORT}")
    print(f"Bits staging routes enabled: {BITS_ROUTES_ENABLED}")
    server.serve_forever()
