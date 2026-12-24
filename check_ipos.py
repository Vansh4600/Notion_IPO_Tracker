import urllib.request
import re
import json
import sys
import os
from datetime import datetime
from html.parser import HTMLParser

NOTION_TOKEN = os.environ.get("NOTION_TOKEN")
DATABASE_ID = "39e7979f-38f6-80fa-a617-f2b6790e1499"
TODAY = datetime.now().strftime("%Y-%m-%d")

# Paragraph prefixes used by this sync so reruns replace prior content instead of appending duplicates.
SYNC_PREFIXES = ("📊", "🏷️", "📅", "⏰", "💰", "📈", "🎯", "🔗")

DATE_RE = re.compile(
    r"(\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]{3,9},?\s+\d{4}"
    r"|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})"
)


def notion_api(method, endpoint, payload=None):
    if not NOTION_TOKEN:
        raise RuntimeError("NOTION_TOKEN environment variable not set")
    url = f"https://api.notion.com/v1/{endpoint}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url, method=method, data=data,
        headers={
            "Authorization": f"Bearer {NOTION_TOKEN}",
            "Notion-Version": "2022-06-28",
            "Content-Type": "application/json"
        }
    )
    with urllib.request.urlopen(req) as response:
        raw = response.read().decode("utf-8")
        return json.loads(raw) if raw else {}


class _TableParser(HTMLParser):
    """Extract HTML tables as lists of rows (list of cell text strings)."""

    def __init__(self):
        super().__init__()
        self.tables = []
        self._table = None
        self._row = None
        self._cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            if self._table is None:
                self._table = []
        elif self._table is not None and tag == "tr":
            self._row = []
        elif self._row is not None and tag in ("td", "th"):
            self._cell = []

    def handle_endtag(self, tag):
        if self._table is None:
            return
        if tag in ("td", "th") and self._cell is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self._table.append(self._row)
            self._row = None
        elif tag == "table":
            if self._table:
                self.tables.append(self._table)
            self._table = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def extract_tables(html):
    parser = _TableParser()
    parser.feed(html)
    return parser.tables


def _normalize_header(header):
    return re.sub(r"\s+", " ", header.replace("₹", " ").strip().lower())


def map_header(header):
    """Map a table header cell to a canonical field name, or None if unsupported."""
    h = _normalize_header(header)
    if not h:
        return None
    if "company" in h or h in ("ipo name", "name"):
        return "company"
    if "gmp" in h or "grey market" in h or "gray market" in h:
        return "gmp"
    if "trend" in h:
        return "trend"
    if "list gain" in h or "gain" in h and "listing" in h:
        return "list_gain"
    if "issue price" in h or "price band" in h:
        return "price"
    if ("list price" in h or "listing price" in h or "expected listing" in h
            or "est listing" in h or "est. listing" in h):
        return "est_listing"
    if "list date" in h or "listing date" in h or h in ("dates", "date"):
        return "dates"
    if "return" in h:
        return "returns"
    if "price" in h:
        return "price"
    return None


def parse_gmp_table(html):
    """Parse the IPOWatch GMP table by header names.

    Returns a dict of company -> field dict, or None when no table with the
    expected headers is present (caller must skip GMP updates rather than
    writing data into the wrong fields).
    """
    for table in extract_tables(html):
        if not table:
            continue
        headers = table[0]
        mapped = [map_header(h) for h in headers]
        if "company" not in mapped:
            continue
        recognized = [m for m in mapped if m]
        data_fields = set(recognized) - {"company"}
        if not data_fields or not (data_fields & {"gmp", "price", "est_listing", "dates", "returns", "list_gain"}):
            continue
        # Reject ambiguous duplicate mappings (e.g. two "price" columns we cannot distinguish).
        if len(recognized) != len(set(recognized)):
            continue

        gmp_map = {}
        for row in table[1:]:
            values = {}
            for idx, field in enumerate(mapped):
                if field and idx < len(row):
                    values[field] = row[idx].strip()
            name = values.pop("company", "").strip()
            if not name:
                continue
            # Skip repeated header rows rendered inside tbody.
            if _normalize_header(name) in ("company", "ipo name", "name"):
                continue
            gmp_map[name] = values
        if gmp_map:
            return gmp_map
    return None


def get_gmp_data():
    """Scrape IPOWatch for GMP data of all IPOs.

    Returns None on fetch/parse failure so callers can distinguish a transient
    failure from a valid empty result and avoid overwriting Notion data.
    """
    url = "https://ipowatch.in/ipo-grey-market-premium-latest-ipo-gmp/"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            html = response.read().decode("utf-8")
    except Exception as e:
        print(f"  Error fetching GMP data: {e}", file=sys.stderr)
        return None

    gmp_map = parse_gmp_table(html)
    if gmp_map is None:
        print("  Error: IPOWatch table headers did not match expected layout; skipping GMP updates", file=sys.stderr)
        return None
    return gmp_map


def get_mainboard_ipos():
    """Scrape Chittorgarh for upcoming + active mainboard IPOs with slugs."""
    url = "https://www.chittorgarh.com/report/ipo-in-india-list-main-board-sme/82/mainboard/"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            html = response.read().decode("utf-8")
    except Exception as e:
        print(f"  Error fetching mainboard IPOs: {e}", file=sys.stderr)
        return []

    paras = re.findall(r"<p[^>]*>(.*?)</p>", html, re.DOTALL)
    ipos = []
    for p in paras:
        if any(k in p for k in ["upcoming mainboard", "current mainboard"]):
            links = re.findall(r"href=\"https://www\.chittorgarh\.com/ipo/([^\"]+)\"[^>]*title=\"([^\"]+)\"", p)
            for slug, title in links:
                name = title.replace(" IPO", "").strip()
                slug = slug.rstrip("/")
                if name not in [i["name"] for i in ipos]:
                    ipos.append({"name": name, "slug": slug})
    return ipos


def _extract_date_after_labels(text, label_patterns):
    for pattern in label_patterns:
        for match in re.finditer(pattern, text, re.IGNORECASE):
            window = text[match.end():match.end() + 80]
            date_match = DATE_RE.search(window)
            if date_match:
                parsed = parse_date(date_match.group(1))
                if parsed:
                    return parsed
    return None


def extract_ipo_dates(html):
    """Extract open/close dates from a Chittorgarh IPO page."""
    # Drop HTML comments and convert tags to spaces so table/link markup does
    # not hide the label and date text.
    clean = re.sub(r"<!--.*?-->", " ", html, flags=re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", clean)
    text = re.sub(r"&nbsp;?", " ", text)
    text = re.sub(r"\s+", " ", text)

    open_date = _extract_date_after_labels(text, [
        r"IPO\s+Opens?\b",
        r"IPO\s+Open(?:ing)?\s+Date\b",
        r"Bid\s+Opens?\b",
        r"Open(?:s|ing)?\s+Date\b",
    ])
    close_date = _extract_date_after_labels(text, [
        r"IPO\s+Closes?\b",
        r"IPO\s+Clos(?:ing|e)\s+Date\b",
        r"Bid\s+Closes?\b",
        r"Close(?:s|ing)?\s+Date\b",
    ])
    return open_date, close_date


def get_ipo_dates(slug):
    """Scrape individual IPO page for open/close dates."""
    url = f"https://www.chittorgarh.com/ipo/{slug}/"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            html = response.read().decode("utf-8")
    except Exception as e:
        print(f"  Error fetching {slug}: {e}", file=sys.stderr)
        return None, None
    return extract_ipo_dates(html)


def parse_date(date_str):
    if not date_str:
        return None
    cleaned = re.sub(r"\s+", " ", str(date_str)).strip()
    cleaned = re.sub(r"(\d{1,2})(?:st|nd|rd|th)\b", r"\1", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.replace("Sept ", "Sep ")
    for fmt in [
        "%a, %b %d, %Y",
        "%a, %d %b %Y",
        "%b %d, %Y",
        "%a, %B %d, %Y",
        "%B %d, %Y",
        "%d %b %Y",
        "%d %B %Y",
        "%d %b, %Y",
        "%d %B, %Y",
        "%d-%b-%Y",
        "%d/%m/%Y",
        "%Y-%m-%d",
    ]:
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def determine_status(open_date, close_date, today=None):
    """Return IPO status, or None when dates are missing/unparseable."""
    if not open_date or not close_date:
        return None
    try:
        today_dt = datetime.strptime(today or TODAY, "%Y-%m-%d")
        open_dt = datetime.strptime(open_date, "%Y-%m-%d")
        close_dt = datetime.strptime(close_date, "%Y-%m-%d")
    except (TypeError, ValueError):
        return None
    if today_dt < open_dt:
        return "Upcoming"
    elif open_dt <= today_dt <= close_dt:
        return "Active - Apply Now"
    else:
        return "Closed"


_STOP_TOKENS = {"ipo", "ltd", "limited", "the", "india", "co", "company"}


def _normalize_name(name):
    text = str(name or "").lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    tokens = [t for t in text.split() if t not in _STOP_TOKENS]
    return " ".join(tokens)


def _tokens(name):
    return set(_normalize_name(name).split())


def match_gmp(ipo_name, gmp_map):
    """Match an IPO name against GMP rows using normalized exact/token matching.

    Returns None on no match or ambiguous matches so unrelated GMP data is
    never attached to the wrong company.
    """
    if not gmp_map:
        return None
    target_norm = _normalize_name(ipo_name)
    if not target_norm:
        return None

    normalized = [(_normalize_name(k), k, v) for k, v in gmp_map.items()]

    exact = [data for norm, _, data in normalized if norm == target_norm]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return None

    target_tokens = set(target_norm.split())
    candidates = []
    for norm, _, data in normalized:
        if not norm:
            continue
        other_tokens = set(norm.split())
        if not other_tokens:
            continue
        overlap = target_tokens & other_tokens
        if not overlap:
            continue
        union = target_tokens | other_tokens
        jaccard = len(overlap) / len(union)
        if target_tokens <= other_tokens or other_tokens <= target_tokens or jaccard >= 0.6:
            candidates.append((jaccard, norm, data))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    best_score = candidates[0][0]
    best = [c for c in candidates if c[0] == best_score]
    if len(best) > 1:
        return None
    return best[0][2]


def _property_text(props, name):
    prop = props.get(name, {}) or {}
    parts = prop.get("rich_text") or prop.get("title") or []
    return "".join(p.get("plain_text", p.get("text", {}).get("content", "")) for p in parts).strip()


def get_existing_notion_ipos():
    existing = {}
    cursor = None
    while True:
        payload = {"page_size": 100}
        if cursor:
            payload["start_cursor"] = cursor
        result = notion_api("POST", f"databases/{DATABASE_ID}/query", payload)
        for page in result.get("results", []):
            if page.get("archived"):
                continue
            props = page.get("properties", {})
            title_list = props.get("Company Name", {}).get("title", [])
            if title_list:
                title = "".join(
                    t.get("plain_text", t.get("text", {}).get("content", ""))
                    for t in title_list
                ).strip()
                base_name = title.replace(" IPO", "").strip()
                existing[base_name] = {"id": page["id"], "properties": props}
        if not result.get("has_more"):
            break
        cursor = result.get("next_cursor")
        if not cursor:
            break
    return existing


def _block_text(block):
    if block.get("type") != "paragraph":
        return ""
    rich = block.get("paragraph", {}).get("rich_text", [])
    return "".join(p.get("plain_text", p.get("text", {}).get("content", "")) for p in rich).strip()


def _list_block_children(page_id):
    blocks = []
    cursor = None
    while True:
        endpoint = f"blocks/{page_id}/children?page_size=100"
        if cursor:
            endpoint += f"&start_cursor={cursor}"
        result = notion_api("GET", endpoint)
        blocks.extend(result.get("results", []))
        if not result.get("has_more"):
            break
        cursor = result.get("next_cursor")
        if not cursor:
            break
    return blocks


def _existing_content_values(blocks):
    """Recover prior sync values from existing paragraph blocks."""
    values = {"status": None, "open_date": None, "close_date": None,
              "price": None, "gmp": None, "est_listing": None}
    for block in blocks:
        text = _block_text(block)
        if not text:
            continue
        if text.startswith("🏷️ Status:"):
            values["status"] = text.split(":", 1)[1].strip() or None
        elif text.startswith("📅 Open:") or text.startswith("📅 Open Date:"):
            body = text.split(":", 1)[1].strip()
            m_open = re.search(r"Open:\s*([^|]+)", body)
            if m_open:
                values["open_date"] = m_open.group(1).strip()
            elif text.startswith("📅 Open Date:"):
                values["open_date"] = body
            m_close = re.search(r"Close:\s*(.+)$", body)
            if m_close:
                values["close_date"] = m_close.group(1).strip()
        elif text.startswith("⏰ Last Date to Apply:"):
            values["close_date"] = text.split(":", 1)[1].strip() or None
        elif text.startswith("💰 Price Band:"):
            values["price"] = text.split(":", 1)[1].strip() or None
        elif text.startswith("📈 GMP"):
            values["gmp"] = text.split(":", 1)[1].strip() or None
        elif text.startswith("🎯 Expected Listing"):
            values["est_listing"] = text.split(":", 1)[1].strip() or None
    for key in ("open_date", "close_date"):
        if values[key] in ("TBA", "None"):
            values[key] = None
    return values


def _existing_status(props):
    tags = (props.get("Tags", {}) or {}).get("multi_select", []) or []
    for tag in tags:
        name = tag.get("name", "")
        if name and name != "Mainboard":
            return name
    return None


def _build_children(name, status, open_date, close_date, price, gmp, est_listing, slug, updated=False):
    heading = f"📊 {name} IPO"
    if updated:
        heading += f" — Updated {datetime.now().strftime('%d %b %Y %H:%M')}"
    link = f"https://www.chittorgarh.com/ipo/{slug}/" if slug else "https://www.chittorgarh.com/ipo/"
    return [
        {"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": heading}}]}},
        {"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": f"🏷️ Status: {status or 'Unknown'}"}}]}},
        {"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": f"📅 Open: {open_date or 'TBA'} | Close: {close_date or 'TBA'}"}}]}},
        {"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": f"💰 Price Band: {price or 'N/A'}"}}]}},
        {"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": f"📈 GMP (Grey Market Premium): {gmp or 'N/A'}"}}]}},
        {"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": f"🎯 Expected Listing Price: {est_listing or 'N/A'}"}}]}},
        {"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": f"🔗 {link}"}}]}},
    ]


def _gmp_fields(gmp):
    """Extract only non-empty GMP fields from a matched GMP row."""
    if not gmp:
        return {}
    fields = {}
    gmp_val = (gmp.get("gmp") or "").strip()
    trend = (gmp.get("trend") or "").strip()
    if gmp_val or trend:
        fields["gmp"] = f"{gmp_val} {trend}".strip()
    if (gmp.get("price") or "").strip():
        fields["price"] = gmp["price"].strip()
    est = (gmp.get("est_listing") or "").strip()
    if est:
        fields["est_listing"] = est
    return fields


def add_ipo_to_notion(ipo):
    name = ipo["name"]
    status = ipo.get("status")
    open_date = ipo.get("open_date")
    close_date = ipo.get("close_date")
    gmp_fields = _gmp_fields(ipo.get("gmp_data"))
    gmp_str = gmp_fields.get("gmp", "N/A")
    price_str = gmp_fields.get("price", "N/A")
    est_listing_str = gmp_fields.get("est_listing", "N/A")
    slug = ipo.get("slug", "")

    tags = [{"name": "Mainboard"}]
    if status:
        tags.append({"name": status})

    properties = {
        "Company Name": {"title": [{"text": {"content": f"{name} IPO"}}]},
        "Tags": {"multi_select": tags},
        "GMP": {"rich_text": [{"text": {"content": gmp_str}}]},
        "Expected Listing": {"rich_text": [{"text": {"content": est_listing_str}}]}
    }
    if close_date:
        properties["Last Date"] = {"date": {"start": close_date}}

    children = _build_children(
        name, status, open_date, close_date, price_str, gmp_str, est_listing_str, slug
    )

    try:
        return notion_api("POST", "pages", {"parent": {"database_id": DATABASE_ID}, "properties": properties, "children": children})
    except Exception as e:
        print(f"  Error adding {name}: {e}", file=sys.stderr)
        try:
            return notion_api("POST", "pages", {"parent": {"database_id": DATABASE_ID}, "properties": properties})
        except Exception as e2:
            print(f"  Retry also failed: {e2}", file=sys.stderr)
            return None


def update_ipo_in_notion(page_id, ipo, existing=None):
    """Update an existing Notion page, preserving fields not freshly fetched.

    Returns True only when the page update succeeded.
    """
    name = ipo["name"]
    props = (existing or {}).get("properties", {}) or {}

    try:
        blocks = _list_block_children(page_id)
    except Exception as e:
        print(f"  Error reading content for {name}: {e}", file=sys.stderr)
        blocks = []
    old_content = _existing_content_values(blocks)

    new_status = ipo.get("status")
    old_status = _existing_status(props) or old_content.get("status")
    status = new_status or old_status

    new_open = ipo.get("open_date")
    new_close = ipo.get("close_date")
    old_close_prop = ((props.get("Last Date", {}) or {}).get("date") or {}).get("start")
    open_date = new_open or old_content.get("open_date")
    close_date = new_close or old_close_prop or old_content.get("close_date")

    gmp_fields = _gmp_fields(ipo.get("gmp_data"))
    old_gmp = _property_text(props, "GMP") or old_content.get("gmp")
    old_est = _property_text(props, "Expected Listing") or old_content.get("est_listing")
    old_price = old_content.get("price")

    gmp_str = gmp_fields.get("gmp", old_gmp)
    est_listing_str = gmp_fields.get("est_listing", old_est)
    price_str = gmp_fields.get("price", old_price)

    tags = [{"name": "Mainboard"}]
    if status:
        tags.append({"name": status})

    properties = {}
    if new_status is not None or old_status is not None:
        properties["Tags"] = {"multi_select": tags}
    if "gmp" in gmp_fields:
        properties["GMP"] = {"rich_text": [{"text": {"content": gmp_str}}]}
    if "est_listing" in gmp_fields:
        properties["Expected Listing"] = {"rich_text": [{"text": {"content": est_listing_str}}]}
    if close_date:
        properties["Last Date"] = {"date": {"start": close_date}}

    if properties:
        try:
            notion_api("PATCH", f"pages/{page_id}", {"properties": properties})
        except Exception as e:
            print(f"  Error updating {name}: {e}", file=sys.stderr)
            return False

    children = _build_children(
        name, status, open_date, close_date, price_str, gmp_str, est_listing_str,
        ipo.get("slug", ""), updated=True
    )
    try:
        # Replace prior sync blocks instead of appending duplicates.
        old_blocks = [b for b in blocks if _block_text(b).startswith(SYNC_PREFIXES)]
        for block in old_blocks:
            notion_api("DELETE", f"blocks/{block['id']}")
        notion_api("PATCH", f"blocks/{page_id}/children", {"children": children})
    except Exception as e:
        print(f"  Error updating content for {name}: {e}", file=sys.stderr)
    return True


def main():
    if not NOTION_TOKEN:
        print("Error: NOTION_TOKEN environment variable not set", file=sys.stderr)
        sys.exit(1)
    print(f"🔍 IPO Checker running at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"   Today: {TODAY}")
    print("-" * 60)

    # Step 1: Get GMP data
    print("📈 Fetching GMP data from IPOWatch...")
    gmp_map = get_gmp_data()
    if gmp_map is None:
        print("   ⚠️ GMP fetch/parse failed; preserving existing Notion GMP data")
    else:
        print(f"   Found GMP for {len(gmp_map)} IPOs")

    # Step 2: Get mainboard IPOs
    print("📋 Fetching mainboard IPOs from Chittorgarh...")
    ipos = get_mainboard_ipos()
    if not ipos:
        print("❌ No IPOs parsed.")
        return
    print(f"   Found {len(ipos)} mainboard IPOs")

    # Step 3: Enrich with dates + GMP
    print("\n🔄 Enriching with dates & GMP...")
    for ipo in ipos:
        open_date, close_date = get_ipo_dates(ipo["slug"])
        ipo["open_date"] = open_date
        ipo["close_date"] = close_date
        ipo["status"] = determine_status(open_date, close_date) if (open_date and close_date) else None
        ipo["gmp_data"] = match_gmp(ipo["name"], gmp_map) if gmp_map is not None else None

        gmp_str = ipo["gmp_data"].get("gmp", "N/A") if ipo["gmp_data"] else "N/A"
        trend = ipo["gmp_data"].get("trend", "") if ipo["gmp_data"] else ""
        print(f"   {ipo['name']}: Close={close_date} | GMP={gmp_str} {trend} | {ipo['status'] or 'Unknown'}")

    # Step 4: Sync to Notion
    print(f"\n📝 Syncing to Notion...")
    existing = get_existing_notion_ipos()
    print(f"   {len(existing)} existing entries")
    print("-" * 60)

    new_added = updated = failed = 0
    for ipo in ipos:
        if ipo["name"] in existing:
            entry = existing[ipo["name"]]
            if update_ipo_in_notion(entry["id"], ipo, existing=entry):
                print(f"🔄 Updated: {ipo['name']}")
                updated += 1
            else:
                print(f"❌ Failed to update: {ipo['name']}", file=sys.stderr)
                failed += 1
        else:
            page = add_ipo_to_notion(ipo)
            if page:
                print(f"✅ NEW: {ipo['name']} IPO")
                new_added += 1
            else:
                print(f"❌ Failed to add: {ipo['name']} IPO", file=sys.stderr)
                failed += 1

    print("-" * 60)
    print(f"📊 Summary: {new_added} new, {updated} updated, {failed} failed")

    active = [i for i in ipos if i.get("status") and "Active" in i["status"]]
    if active:
        print(f"\n🟢 APPLY NOW:")
        for i in active:
            g = i.get("gmp_data", {}) or {}
            print(f"   → {i['name']} IPO | Last Date: {i['close_date']} | GMP: {g.get('gmp','N/A')} | Est Listing: {g.get('est_listing','N/A')}")

    upcoming = [i for i in ipos if i.get("status") == "Upcoming"]
    if upcoming:
        print(f"\n🔜 UPCOMING:")
        for i in upcoming:
            g = i.get("gmp_data", {}) or {}
            print(f"   → {i['name']} IPO | Opens: {i['open_date']} | GMP: {g.get('gmp','N/A')} | Est Listing: {g.get('est_listing','N/A')}")


if __name__ == "__main__":
    main()
