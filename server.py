def parse_it_cards(gear_html):
    """Parses all <div class="it">...</div> blocks from Siel.tools /gear page."""
    cards = []
    # Split cleanly at each <div class="it"> card boundary
    chunks = re.split(r'<div\s+class="it(?:\s+[^"]*)?"\s*>', gear_html, flags=re.I)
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
        
        # Main stats (it-main or arc-main)
        main_stats = extract_spans(card_html, "it-main") + extract_spans(card_html, "arc-main")
        if exceed:
            main_stats.insert(0, exceed)
        if meta:
            main_stats.insert(0, meta)
            
        # Sub stats + Magic Stones (it-sub + arc-sub + arcana-sub + it-stones -> Passives)
        passives = extract_spans(card_html, "it-sub") + extract_spans(card_html, "arc-sub") + extract_spans(card_html, "arcana-sub")
        
        # FALLBACK για Arcana: Αν δεν βρέθηκε τίποτα, ψάξε οποιοδήποτε div έχει 'sub', 'stat', 'option' ή 'effect'
        if not passives:
            alt_passives = []
            for cls in ["sub", "stat", "option", "effect"]:
                alt_passives.extend(extract_spans(card_html, cls))
            # Deduplicate while preserving order
            seen = set()
            unique_passives = []
            for p in alt_passives:
                if p not in seen:
                    seen.add(p)
                    unique_passives.append(p)
            passives = unique_passives

        stones_m = re.search(r'<div[^>]+class="[^"]*\bit-stones\b[^"]*"[^>]*>(.*?)</div>', card_html, flags=re.I | re.S)
        if stones_m:
            for st_tag, st_inner in re.findall(r'<span([^>]*)>(.*?)</span>', stones_m.group(1), flags=re.I | re.S):
                title_m = re.search(r'title="([^"]+)"', st_tag, flags=re.I)
                stone_type = html_lib.unescape(title_m.group(1)) if title_m else "Manastone"
                stone_val = clean_text(st_inner)
                if stone_val:
                    passives.append(f"[{stone_type}] {stone_val}")
                    
        # Skills (it-skills or arc-skills -> Actives)
        actives = []
        skills_m = re.search(r'<div[^>]+class="[^"]*\b(?:it-skills|arc-skills)\b[^"]*"[^>]*>(.*?)</div>', card_html, flags=re.I | re.S)
        if skills_m:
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