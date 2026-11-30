import base64
import json
import os
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

import jwt
import requests
from bs4 import BeautifulSoup

PORT = int(os.environ.get("PORT", "10000"))
CACHE_TTL = int(os.environ.get("CACHE_TTL", "180"))
SIEL_BASE = "https://siel.tools"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

SKU_TO_SKIN = {
    "skin_divine": "divine",
    "skin_abyss": "abyss",
    "skin_frost": "frost",
    "skin_dragon": "dragon",
}

CACHE = {}
VERIFIED_TX_IDS = set()

SLOT_NAMES = {
    "1": "Main Hand",
    "2": "Off Hand",
    "3": "Head",
    "4": "Shoulder",
    "5": "Chest",
    "6": "Legs",
    "7": "Gloves",
    "8": "Boots",
    "10": "Necklace",
    "11": "Earring L",
    "12": "Earring R",
    "13": "Ring L",
    "14": "Ring R",
    "15": "Bracelet L",
    "16": "Bracelet R",
    "17": "Belt",
    "19": "Cloak",
    "22": "Amulet",
    "23": "Rune 1",
    "24": "Rune 2",
    "41": "Arcana 1",
    "42": "Arcana 2",
    "43": "Arcana 3",
    "44": "Arcana 4",
    "45": "Arcana 5",
}


def cache_get(key):
    entry = CACHE.get(key)
    if entry and (time.time() - entry["ts"]) < CACHE_TTL:
        return entry["data"]
    return None


def cache_set(key, data):
    CACHE[key] = {"ts": time.time(), "data": data}


def decode_twitch_secret():
    raw_secret = os.environ.get("TWITCH_EXT_SECRET", "").strip()
    if not raw_secret:
        return None
    try:
        padded = raw_secret + "=" * (-len(raw_secret) % 4)
        return base64.b64decode(padded)
    except Exception:
        return raw_secret.encode("utf-8")


def verify_bits_receipt(receipt, fallback_sku=""):
    secret = decode_twitch_secret()
    if not secret:
        return False, "Server missing TWITCH_EXT_SECRET", None

    allow_sandbox = os.environ.get("TWITCH_ALLOW_SANDBOX", "").strip().lower() in ("1", "true", "yes")

    try:
        claims = jwt.decode(
            receipt,
            secret,
            algorithms=["HS256"],
            options={"verify_aud": False},
        )
    except jwt.ExpiredSignatureError:
        return False, "Transaction receipt expired", None
    except jwt.InvalidTokenError as exc:
        return False, f"Invalid transaction receipt: {exc}", None

    data = claims.get("data") if isinstance(claims.get("data"), dict) else claims
    tx_id = str(data.get("transactionId") or data.get("transaction_id") or "").strip()
    product = data.get("product") if isinstance(data.get("product"), dict) else {}
    sku = str(product.get("sku") or data.get("sku") or fallback_sku or "").strip()
    domain = str(product.get("domain") or data.get("domain") or "").strip().lower()

    if not allow_sandbox and domain == "twitch.ext.product.domain.sandbox":
        return False, "Sandbox transactions are disabled on this server", None

    if sku not in SKU_TO_SKIN:
        return False, f"Unknown product SKU: {sku or 'none'}", None

    if tx_id:
        if tx_id in VERIFIED_TX_IDS:
            return True, "Already verified", {
                "skin": SKU_TO_SKIN[sku],
                "sku": sku,
                "transactionId": tx_id,
            }
        VERIFIED_TX_IDS.add(tx_id)

    return True, "Verified", {
        "skin": SKU_TO_SKIN[sku],
        "sku": sku,
        "transactionId": tx_id,
    }


def fetch_siel_html(url):
    resp = requests.get(url, headers=HEADERS, timeout=15)
    return resp.status_code, resp.text


def parse_player_overview(name, server):
    url = f"{SIEL_BASE}/eu/character/{quote(server)}/{quote(name)}"
    status, html = fetch_siel_html(url)
    if status != 200:
        return None, status

    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text("
", strip=True)

    level = 60
    class_name = "Daeva"
    m_lv = re.search(r"Lv\.?\s*(\d+)\s+([A-Za-z]+)", text)
    if m_lv:
        level = int(m_lv.group(1))
        class_name = m_lv.group(2)

    cp = 0
    m_cp = re.search(r"Combat Power\s*([\d,]+)", text, re.I)
    if m_cp:
        cp = int(m_cp.group(1).replace(",", ""))

    ilvl = 0
    m_il = re.search(r"Item Level\s*([\d,]+)", text, re.I)
    if m_il:
        ilvl = int(m_il.group(1).replace(",", ""))

    stats = {}
    for stat_label in [
        "Attack", "Magic Boost", "Accuracy", "Crit Hit", "Crit Spell",
        "Precision", "Dexterity", "Strength", "Agility", "Intelligence", "Knowledge", "Will",
        "HP", "MP", "Physical Def", "Magic Resist", "Evasion", "Parry", "Block",
    ]:
        m_st = re.search(rf"{re.escape(stat_label)}\s*([\d,+.%]+)", text)
        if m_st:
            stats[stat_label] = m_st.group(1)

    equipment = []
    seen_slots = set()
    for img in soup.select("img"):
        src = img.get("src") or ""
        alt = (img.get("alt") or "").strip()
        if not src or ("icon" not in src.lower() and "item" not in src.lower()):
            continue
        parent = img.find_parent(["a", "div", "button", "li"])
        slot_id = ""
        enchant = None
        rarity = "Rare"
        if parent:
            slot_id = str(parent.get("data-slot") or parent.get("data-slot-id") or "")
            ptxt = parent.get_text(" ", strip=True)
            m_en = re.search(r"\+(\d+)", ptxt)
            if m_en:
                enchant = int(m_en.group(1))
            cls_str = " ".join(parent.get("class") or []).lower()
            for r_name in ["mythic", "ultimate", "eternal", "legendary", "fabled", "unique", "epic", "heroic", "rare"]:
                if r_name in cls_str:
                    rarity = r_name.capitalize()
                    break
        key = slot_id or f"idx_{len(equipment)}"
        if key in seen_slots:
            continue
        seen_slots.add(key)
        equipment.append({
            "id": slot_id or str(len(equipment) + 1),
            "name": alt or SLOT_NAMES.get(slot_id, f"Item {len(equipment) + 1}"),
            "icon": src,
            "slot": SLOT_NAMES.get(slot_id, "Equipment"),
            "rarity": rarity,
            "enchant": enchant,
        })

    daevanion = []
    for idx, bname in enumerate(["Nezekan", "Zikel", "Vaizel", "Triniel", "Kaisinel", "Marchutan"], start=1):
        m_d = re.search(rf"{bname}\s*(\d+)\s*/\s*(\d+)", text, re.I)
        if m_d:
            daevanion.append({
                "id": str(idx),
                "name": bname,
                "unlocked": int(m_d.group(1)),
                "total": int(m_d.group(2)),
            })

    return {
        "name": name,
        "server": server,
        "level": level,
        "className": class_name,
        "combatPower": cp,
        "itemLevel": ilvl,
        "stats": stats,
        "equipment": equipment,
        "equipmentDetailed": False,
        "daevanion": daevanion,
        "scrape": {"overview": status},
    }, status


class HubHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def send_json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/":
            self.send_json(200, {
                "status": "AION DAEVA HUB Backend Running",
                "version": "0.0.20",
                "cached": len(CACHE),
            })
            return

        if path == "/player":
            name = (qs.get("name") or [""])[0].strip()
            server = (qs.get("server") or ["Nemon"])[0].strip() or "Nemon"
            if not name:
                self.send_json(400, {"error": "Missing player name"})
                return
            ckey = f"player:{server.lower()}:{name.lower()}"
            cached = cache_get(ckey)
            if cached:
                self.send_json(200, {"player": cached, "cached": True})
                return
            try:
                player, status = parse_player_overview(name, server)
            except Exception as exc:
                self.send_json(502, {"error": f"Upstream error: {exc}"})
                return
            if not player:
                self.send_json(404, {"error": f"Player not found (HTTP {status})"})
                return
            cache_set(ckey, player)
            self.send_json(200, {"player": player, "cached": False})
            return

        if path == "/equipment":
            name = (qs.get("name") or [""])[0].strip()
            server = (qs.get("server") or ["Nemon"])[0].strip() or "Nemon"
            ckey = f"player:{server.lower()}:{name.lower()}"
            cached = cache_get(ckey)
            if cached:
                self.send_json(200, {"equipment": cached.get("equipment", []), "detailed": True})
                return
            try:
                player, _ = parse_player_overview(name, server)
                self.send_json(200, {"equipment": (player or {}).get("equipment", []), "detailed": False})
            except Exception as exc:
                self.send_json(502, {"error": str(exc)})
            return

        if path == "/daevanion":
            board_id = (qs.get("board") or ["1"])[0].strip()
            self.send_json(200, {
                "board": {
                    "id": board_id,
                    "rows": 15,
                    "cols": 15,
                    "nodes": [],
                    "stats": [],
                    "skills": [],
                }
            })
            return

        if path == "/news":
            self.send_json(200, {
                "items": [
                    {
                        "source": "Siel.tools EU",
                        "title": "AION 2 EU Character Armory & Daevanion Tracker Live",
                        "url": "https://siel.tools/eu",
                    }
                ]
            })
            return

        self.send_json(404, {"error": "Not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/verify-bits":
            self.send_json(404, {"error": "Not found"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception:
            self.send_json(400, {"ok": False, "error": "Invalid JSON body"})
            return

        receipt = str(payload.get("transactionReceipt") or "").strip()
        fallback_sku = str(payload.get("sku") or "").strip()
        if not receipt:
            self.send_json(400, {"ok": False, "error": "Missing transactionReceipt"})
            return

        ok, msg, info = verify_bits_receipt(receipt, fallback_sku)
        if not ok:
            self.send_json(401, {"ok": False, "error": msg})
            return

        self.send_json(200, {
            "ok": True,
            "skin": info["skin"],
            "sku": info["sku"],
            "transactionId": info["transactionId"],
        })


if __name__ == "__main__":
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), HubHandler)
    print(f"AION Daeva Hub backend listening on port {PORT}")
    httpd.serve_forever()
