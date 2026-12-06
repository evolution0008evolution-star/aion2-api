"""Polite, EU-only read client for the public AION 2 character endpoints.

This module deliberately searches only NCSOFT's EU region (region='eu'). It
uses the public JSON endpoints documented by community reverse-engineering,
keeps a short response cache, spaces requests per host, and honours Retry-After.
It does not log in, change game data, or disguise its client identity.
"""
from __future__ import annotations

import html as html_lib
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

EU_REGION = "eu"
SEARCH_URL = "https://api-search.plaync.com/aion2global/search/v2/character"
WEB_BASE = "https://aion2.plaync.com"
SERVER_LIST_URL = f"{WEB_BASE}/en-us/api/gameinfo/servers"
USER_AGENT = "AION-Daeva-Hub/0.0.22 (EU public character lookup)"
REQUEST_INTERVAL = 1.0
CACHE_TTL = 60.0
SEARCH_CACHE_TTL = 600.0
MAX_RETRIES = 1
MAX_CACHE = 512

class EUCharacterApiError(RuntimeError):
    def __init__(self, status: int, message: str, candidates: Optional[List[Dict[str, Any]]] = None):
        super().__init__(message)
        self.status = status
        self.candidates = candidates or []

_lock = threading.Lock()
_last_request: Dict[str, float] = {}
_cache: Dict[str, Tuple[float, Any]] = {}
_search_cache: Dict[Tuple[str, str, str], Tuple[float, Dict[str, Any]]] = {}
_roster_cache: Optional[Tuple[float, Dict[str, str]]] = None
ROSTER_CACHE_TTL = 3600.0


def _clean_text(value: Any) -> str:
    text = str(value or "")
    text = re.sub(r"<\s*br\s*/?>|</\s*(?:p|div|li|strong|em)>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html_lib.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _throttle(url: str) -> None:
    host = urllib.parse.urlsplit(url).netloc
    with _lock:
        now = time.monotonic()
        slot = max(now, _last_request.get(host, 0.0) + REQUEST_INTERVAL)
        _last_request[host] = slot
    if slot > now:
        time.sleep(slot - now)


def _get_json(url: str, params: Dict[str, Any], purpose: str) -> Any:
    clean = {k: v for k, v in params.items() if v is not None}
    full_url = url + ("?" + urllib.parse.urlencode(clean) if clean else "")
    now = time.monotonic()
    cached = _cache.get(full_url)
    if cached and now - cached[0] < CACHE_TTL:
        return cached[1]

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": f"{WEB_BASE}/en-us/characters/index",
    }
    attempt = 0
    while True:
        _throttle(full_url)
        req = urllib.request.Request(full_url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                body = response.read().decode("utf-8", "replace")
            try:
                data = json.loads(body)
            except json.JSONDecodeError as exc:
                raise EUCharacterApiError(502, f"NCSOFT returned invalid JSON for {purpose}") from exc
            if len(_cache) >= MAX_CACHE:
                _cache.clear()
            _cache[full_url] = (time.monotonic(), data)
            return data
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:200]
            if exc.code in (429, 503) and attempt < MAX_RETRIES:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    delay = min(max(float(retry_after), 1.0), 30.0) if retry_after else 2.0
                except (TypeError, ValueError):
                    delay = 2.0
                time.sleep(delay)
                attempt += 1
                continue
            message = "NCSOFT is rate-limiting character lookups; try again shortly" if exc.code == 429 else f"NCSOFT character {purpose} failed (HTTP {exc.code})"
            raise EUCharacterApiError(exc.code, message) from exc
        except urllib.error.URLError as exc:
            raise EUCharacterApiError(502, f"Could not reach NCSOFT character {purpose}: {exc.reason}") from exc


def eu_server_roster() -> Dict[str, str]:
    """Return the live official EU server-name -> server-id map (cached for 1h)."""
    global _roster_cache
    now = time.monotonic()
    if _roster_cache and now - _roster_cache[0] < ROSTER_CACHE_TTL:
        return dict(_roster_cache[1])

    data = _get_json(SERVER_LIST_URL, {"region": EU_REGION, "lang": "en-US"}, "EU server roster")
    rows = data.get("serverList", []) if isinstance(data, dict) else []
    roster: Dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = _clean_text(row.get("serverName"))
        server_id = str(row.get("serverId") or "").strip()
        if name and server_id.isdigit():
            roster[name.casefold()] = server_id
    if not roster:
        raise EUCharacterApiError(502, "NCSOFT returned an empty EU server roster")
    _roster_cache = (now, roster)
    return dict(roster)


def search_characters(name: str, server_id: Optional[str] = None) -> List[Dict[str, Any]]:
    name = str(name or "").strip()
    if not name or len(name) > 24:
        raise EUCharacterApiError(400, "Enter a valid character name (1–24 characters)")
    key = (name.casefold(), "", EU_REGION)
    cached = _search_cache.get(key)
    now = time.monotonic()
    if cached and now - cached[0] < SEARCH_CACHE_TTL:
        return [dict(x) for x in cached[1].get("hits", [])]

    # The documented search endpoint accepts keyword + region + locale. Filter
    # the returned EU hits by the current official serverId locally; do not rely
    # on an undocumented serverId query parameter.
    params = {"keyword": name, "region": EU_REGION, "localeInfo": "en-US"}
    data = _get_json(SEARCH_URL, params, "search")
    raw_hits = data.get("list", []) if isinstance(data, dict) else []
    hits: List[Dict[str, Any]] = []
    for row in raw_hits:
        if not isinstance(row, dict):
            continue
        char_id = row.get("characterId") or row.get("character_id")
        found_server_id = row.get("serverId") or row.get("server_id")
        char_name = _clean_text(row.get("name") or row.get("characterName"))
        server_name = _clean_text(row.get("serverName") or row.get("server_name"))
        if char_id and found_server_id and char_name and server_name:
            hits.append({
                "character_id": urllib.parse.unquote(str(char_id)),
                "name": char_name,
                "level": row.get("level"),
                "server_id": str(found_server_id),
                "server_name": server_name,
                "region": EU_REGION,
            })
    _search_cache[key] = (now, {"hits": hits})
    if server_id:
        hits = [x for x in hits if str(x.get("server_id")) == str(server_id)]
    return [dict(x) for x in hits]


def resolve_character(name: str, server: Optional[str] = None) -> Dict[str, str]:
    name = str(name or "").strip()
    if not name or len(name) > 24:
        raise EUCharacterApiError(400, "Enter a valid character name (1–24 characters)")

    server_id = None
    if server:
        selected = str(server).strip()
        if selected.isdigit():
            server_id = selected
            if server_id not in set(eu_server_roster().values()):
                raise EUCharacterApiError(400, "The selected server is not in the current EU roster")
        else:
            server_id = eu_server_roster().get(selected.casefold())
            if not server_id:
                raise EUCharacterApiError(400, f"'{selected}' is not a current EU server")

    hits = search_characters(name, server_id)
    exact = [x for x in hits if x["name"].casefold() == name.casefold()]
    if not exact:
        raise EUCharacterApiError(404, f"EU character '{name}' was not found" + (f" on {server}" if server else ""), hits)
    if len(exact) > 1:
        servers = ", ".join(f"{x['server_name']} ({x['server_id']})" for x in exact)
        raise EUCharacterApiError(409, f"More than one EU character named '{name}': {servers}. Select the correct server.", exact)
    found = exact[0]
    if server_id and found["server_id"] != server_id:
        raise EUCharacterApiError(404, f"'{name}' was not found on {server}", exact)
    return {"character_id": found["character_id"], "server_id": found["server_id"], "server_name": found["server_name"], "region": EU_REGION, "name": found["name"]}


def character_endpoint(endpoint: str, identity: Dict[str, str], **extra: Any) -> Dict[str, Any]:
    if identity.get("region") != EU_REGION:
        raise EUCharacterApiError(400, "This DAEVA HUB deployment supports EU characters only")
    params = {
        "region": EU_REGION,
        "lang": "en-US",
        "characterId": identity["character_id"],
        "serverId": identity["server_id"],
        **extra,
    }
    data = _get_json(f"{WEB_BASE}/api/character/{endpoint}", params, endpoint)
    if not isinstance(data, dict):
        raise EUCharacterApiError(502, f"Unexpected NCSOFT response for {endpoint}")
    return data


def fetch_character(name: str, server: str) -> Dict[str, Any]:
    identity = resolve_character(name, server)
    info = character_endpoint("info", identity)
    equipment = character_endpoint("equipment", identity)
    return {"identity": identity, "info": info, "equipment": equipment}


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().casefold() in ("1", "true", "yes", "y", "open")


_SLOT_NAMES = {
    1: "Main Hand", 2: "Off Hand", 3: "Helmet", 4: "Pauldrons", 5: "Breastplate",
    6: "Greaves", 7: "Gloves", 8: "Boots", 10: "Necklace", 11: "Earring L",
    12: "Earring R", 13: "Ring L", 14: "Ring R", 15: "Bracelet L", 16: "Bracelet R",
    17: "Belt", 19: "Cloak", 22: "Amulet", 23: "Rune L", 24: "Rune R",
    41: "Arcana I", 42: "Arcana II", 43: "Arcana III", 44: "Arcana IV", 45: "Arcana V",
}


def _map_equipment_item(item: Dict[str, Any]) -> Dict[str, Any]:
    slot_pos = _as_int(item.get("slotPos"), -1)
    is_arcana = 41 <= slot_pos <= 45
    return {
        # The Extension maps paperdoll positions using `id`, so keep the slotPos here.
        "id": str(slot_pos if slot_pos >= 0 else item.get("slotPosName", "")),
        "itemId": str(item.get("id", "")),
        "slotPos": slot_pos,
        "name": _clean_text(item.get("name")),
        "icon": item.get("icon") or "",
        "slot": _SLOT_NAMES.get(slot_pos, _clean_text(item.get("slotPosName")) or "Equipment"),
        "itemType": "arcana" if is_arcana else "equipment",
        "rarity": item.get("gradeName") or item.get("grade") or "Rare",
        "enchant": _as_int(item.get("enchantLevel"), 0),
        "itemLevel": _as_int(item.get("level"), 0),
        "stats": [],
        "additionalStats": [],
        "magicStones": [],
        "passives": [],
        "actives": [],
        "_ncsoftItem": {k: item.get(k) for k in ("id", "slotPos", "enchantLevel", "exceedLevel")},
    }


def build_player(payload: Dict[str, Any]) -> Dict[str, Any]:
    identity = payload["identity"]
    info = payload.get("info") or {}
    eq_response = payload.get("equipment") or {}
    profile = info.get("profile") or {}
    stat_rows = ((info.get("stat") or {}).get("statList") or [])
    stats: Dict[str, Any] = {}
    item_level = _as_int(profile.get("itemLevel") or profile.get("gearScore"), 0)
    for row in stat_rows:
        if not isinstance(row, dict):
            continue
        label = _clean_text(row.get("name") or row.get("type"))
        if label:
            stats[label] = row.get("value", "")
        if str(row.get("type") or "").casefold() in ("itemlevel", "item_level"):
            item_level = _as_int(row.get("value"), item_level)

    dv_raw = (info.get("daevanion") or {}).get("boardList") or []
    daevanion = []
    for board in dv_raw:
        if not isinstance(board, dict):
            continue
        board_id = board.get("id") or board.get("boardId")
        if board_id is None:
            continue
        daevanion.append({
            "id": str(board_id),
            "name": _clean_text(board.get("name") or f"Board {board_id}"),
            "unlocked": _as_int(board.get("openNodeCount"), 0),
            "total": _as_int(board.get("totalNodeCount"), 0),
        })

    equipment_rows = ((eq_response.get("equipment") or {}).get("equipmentList") or [])
    equipment = [_map_equipment_item(x) for x in equipment_rows if isinstance(x, dict)]
    for group_name, group in (("petwing", eq_response.get("petwing") or {}),):
        for field, slot_name, slot_id, kind in (("pet", "Pet", "pet", "pet"), ("wing", "Wings", "wings", "wing"), ("wingSkin", "Wings Skin", "wings-skin", "wing")):
            value = group.get(field)
            if isinstance(value, dict) and (value.get("name") or value.get("icon")):
                equipment.append({
                    "id": slot_id, "itemId": str(value.get("id") or ""),
                    "name": _clean_text(value.get("name")), "icon": value.get("icon") or "",
                    "slot": slot_name, "itemType": kind, "rarity": value.get("grade") or "Rare",
                    "enchant": _as_int(value.get("enchantLevel"), 0), "level": value.get("level"),
                    "stats": [], "additionalStats": [], "magicStones": [], "passives": [], "actives": [],
                })

    skills = ((eq_response.get("skill") or {}).get("skillList") or [])
    profile_rows = []
    for label, key in (("Guild", "guildName"), ("Title", "titleName"), ("Race", "raceName"), ("Gender", "genderName")):
        value = _clean_text(profile.get(key))
        if value:
            profile_rows.append({"label": label, "value": value})

    level = _as_int(profile.get("characterLevel") or profile.get("level"), 0)
    return {
        "player": {
            "name": identity["name"],
            "server": identity["server_name"],
            "level": level,
            "className": _clean_text(profile.get("className") or "Daeva"),
            "combatPower": _as_int(profile.get("combatPower"), 0),
            "itemLevel": item_level,
            "stats": stats,
            "daevanion": daevanion,
            "equipment": equipment,
            "equipmentDetailed": False,
            "profile": profile_rows,
            "skills": [x for x in skills if isinstance(x, dict)],
            "dataSource": "NCSOFT EU character API",
        },
        "fetched_at": time.time(),
    }


def skill_index(equipment_response: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    rows = ((equipment_response.get("skill") or {}).get("skillList") or [])
    out: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        if isinstance(row, dict):
            skill_id = row.get("id") or row.get("skillId")
            if skill_id is not None:
                out[str(skill_id)] = row
    return out


def _line(item: Dict[str, Any]) -> str:
    name = _clean_text(item.get("name") or item.get("title") or item.get("stat") or item.get("skillName") or item.get("id") or item.get("skillId"))
    value = _clean_text(item.get("value") or item.get("description") or item.get("text") or item.get("level") or item.get("skillLevel"))
    if name and value:
        return f"{name}: {value}"
    return name or value


def _dict_rows(value: Any) -> List[Dict[str, Any]]:
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [x for x in value if isinstance(x, dict)]
    return []


def map_item_detail(item: Dict[str, Any], detail: Dict[str, Any], skill_index: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Convert one NCSOFT item tooltip into the Extension's detail shape."""
    if isinstance(detail.get("itemDetail"), dict):
        detail = detail["itemDetail"]
    result = dict(item)
    result["stats"] = _dict_rows(detail.get("mainStats"))
    result["additionalStats"] = _dict_rows(detail.get("subStats"))
    result["magicStones"] = _dict_rows(detail.get("magicStoneStat")) + _dict_rows(detail.get("godStoneStat"))
    sub_skills = [x for x in (detail.get("subSkills") or []) if isinstance(x, dict)]
    skills_by_id = skill_index or {}
    passives, actives = [], []
    for skill in sub_skills:
        meta = skills_by_id.get(str(skill.get("id") or skill.get("skillId") or ""), {})
        category = str(meta.get("category") or "").casefold()
        label = _line(skill)
        if not label:
            continue
        if "passive" in category:
            passives.append(label)
        elif "active" in category or category == "dp" or category.startswith("dp_"):
            actives.append(label)
    # When character skill metadata is unavailable, use only unambiguous Arcana pools.
    card_name = str(item.get("name") or "").casefold()
    if sub_skills and not passives and not actives:
        if any(x in card_name for x in ("parchment", "compass")):
            actives = [_line(x) for x in sub_skills if _line(x)]
        elif any(x in card_name for x in ("bell", "mirror")):
            passives = [_line(x) for x in sub_skills if _line(x)]
    result["passives"] = passives
    result["actives"] = actives
    result["meta"] = _clean_text(detail.get("soulBindRate"))
    result["_euDetailFetched"] = True
    return result


def fetch_item_detail(identity: Dict[str, str], item: Dict[str, Any]) -> Dict[str, Any]:
    raw = item.get("_ncsoftItem") or {}
    needed = ("id", "slotPos", "enchantLevel", "exceedLevel")
    params: Dict[str, int] = {}
    for key in needed:
        value = raw.get(key)
        if isinstance(value, bool) or not str(value if value is not None else "").isdigit():
            raise EUCharacterApiError(400, f"Missing item detail field: {key}")
        params[key] = int(value)
    return character_endpoint("equipment/item", identity, **params)


def _effect_rows(rows: Any) -> List[Dict[str, str]]:
    output = []
    for row in rows or []:
        if isinstance(row, dict):
            name = _clean_text(row.get("name") or row.get("title") or row.get("statName") or row.get("skillName") or row.get("desc"))
            value = _clean_text(row.get("value") or row.get("description") or row.get("effect") or row.get("level"))
        else:
            name, value = _clean_text(row), ""
        if name or value:
            output.append({"name": name or value, "value": value})
    return output


def map_board(raw: Dict[str, Any], summary: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    nodes = []
    for node in raw.get("nodeList") or []:
        if not isinstance(node, dict):
            continue
        raw_type = str(node.get("type") or "None").casefold()
        if raw_type in ("", "none", "null"):
            continue
        kind = "start" if raw_type == "start" else ("skill" if "skill" in raw_type else "stat")
        opened = _as_bool(node.get("open"))
        name = _clean_text(node.get("name"))
        effects = node.get("effectList") or []
        descriptions = [_line(x) if isinstance(x, dict) else _clean_text(x) for x in effects]
        descriptions = [x for x in descriptions if x]
        label = name
        if descriptions:
            label = f"{name}: {'; '.join(descriptions)}" if name else "; ".join(descriptions)
        nodes.append({
            "r": _as_int(node.get("row"), 0),
            "c": _as_int(node.get("col"), 0),
            "k": kind,
            "s": "start" if kind == "start" else ("open" if opened else "closed"),
            "t": label,
        })
    board_id = (summary or {}).get("id") or raw.get("boardId")
    return {
        "id": str(board_id or ""),
        "name": _clean_text((summary or {}).get("name") or raw.get("name") or f"Board {board_id or ''}"),
        "nodes": nodes,
        "stats": _effect_rows(raw.get("openStatEffectList")),
        "skills": _effect_rows(raw.get("openSkillEffectList")),
        "rows": 15,
        "cols": 15,
    }


def fetch_board(identity: Dict[str, str], board_id: str) -> Dict[str, Any]:
    return character_endpoint("daevanion/detail", identity, boardId=_as_int(board_id, 0))


def clear_caches() -> None:
    global _roster_cache
    with _lock:
        _last_request.clear()
        _cache.clear()
        _search_cache.clear()
        _roster_cache = None


def fetch_equipment_details(identity: Dict[str, str], base_items: List[Dict[str, Any]], equipment_response: Dict[str, Any]):
    """Fetch equipped item tooltips sequentially; stop politely on 429/503.

    Returns (items, complete, details_count, error_message). Items with an
    unavailable tooltip remain present with their original icon and slot data.
    """
    index = skill_index(equipment_response)
    output: List[Dict[str, Any]] = []
    details_count = 0
    complete = True
    error_message = ""
    for position, original in enumerate(base_items):
        item = dict(original)
        if item.get("_euDetailFetched") or not item.get("_ncsoftItem"):
            output.append(item)
            continue
        try:
            detail = fetch_item_detail(identity, item)
            item = map_item_detail(item, detail, index)
            details_count += 1
        except EUCharacterApiError as exc:
            if exc.status in (429, 503):
                complete = False
                error_message = str(exc)
                output.append(item)
                # Do not keep requesting after the upstream asks us to slow down.
                output.extend(dict(x) for x in base_items[position + 1:])
                break
            # A missing detail is not a reason to drop a valid equipped item.
        except Exception as exc:
            complete = False
            error_message = f"Item detail unavailable: {type(exc).__name__}"
            output.append(item)
            output.extend(dict(x) for x in base_items[position + 1:])
            break
        output.append(item)
    return output, complete, details_count, error_message
