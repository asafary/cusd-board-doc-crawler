import os, time, re, json, pathlib, unicodedata
from datetime import datetime, timedelta
from urllib.parse import unquote
import requests
from bs4 import BeautifulSoup

SITE = "ca/cusdk8"  # Cupertino USD
BASE = f"https://go.boarddocs.com/{SITE}/Board.nsf"
CONFIG_FILE = pathlib.Path("conf.json")

# be polite; BoardDocs is widely shared by districts
REQUEST_HEADERS = {
    "accept": "application/json, text/javascript, */*; q=0.01",
    "accept-language": "en-US,en;q=0.9",
    "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
    "x-requested-with": "XMLHttpRequest",
    "user-agent": "Mozilla/5.0 (compatible; BoardDocsArchiver/1.0)"
}

def load_config(org_name="CUSD"):
    """Load configuration from conf.json"""
    with open(CONFIG_FILE, 'r') as f:
        config = json.load(f)
    if org_name not in config:
        raise ValueError(f"Organization '{org_name}' not found in {CONFIG_FILE}")
    return config[org_name]

def parse_lookback_period(period_str):
    """Parse lookback period string (e.g., '6y', '3m', '2w', '30d') into timedelta"""
    match = re.match(r'^(\d+)([ymwd])$', period_str.lower())
    if not match:
        raise ValueError(f"Invalid lookback period format: '{period_str}'. Use format like '6y', '3m', '2w', or '30d'")
    
    value = int(match.group(1))
    unit = match.group(2)
    
    if unit == 'y':
        return timedelta(days=365 * value)
    elif unit == 'm':
        return timedelta(days=30 * value)
    elif unit == 'w':
        return timedelta(weeks=value)
    elif unit == 'd':
        return timedelta(days=value)
    else:
        raise ValueError(f"Unknown time unit: '{unit}'")

def slug(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).strip()
    s = re.sub(r"[^\w\s\-\.\(\)&]", "", s)
    s = re.sub(r"\s+", " ", s)
    return s

def truncate_filename(filename: str, max_length: int = 200) -> str:
    """
    Truncate a filename to a maximum length while preserving the extension.
    Keeps the start and end of the filename for readability.
    """
    if len(filename) <= max_length:
        return filename
    
    # Separate name and extension
    parts = filename.rsplit('.', 1)
    if len(parts) == 2:
        name, ext = parts
        ext = '.' + ext
    else:
        name = filename
        ext = ''
    
    # Calculate how much space we have for the name
    available_length = max_length - len(ext) - 3  # 3 for '...'
    
    if available_length <= 0:
        # Extension itself is too long, just truncate everything
        return filename[:max_length]
    
    # Keep more from the start (70%) and less from the end (30%)
    start_length = int(available_length * 0.7)
    end_length = available_length - start_length
    
    truncated = name[:start_length] + "..." + name[-end_length:] if end_length > 0 else name[:start_length] + "..."
    return truncated + ext

def get_meetings(committee_id):
    """Return list of dicts: {meetingID, date (YYYYMMDD), unid}"""
    url = f"{BASE}/BD-GetMeetingsList?open"
    data = f"current_committee_id={committee_id}"
    r = requests.post(url, headers=REQUEST_HEADERS, data=data, timeout=30)
    r.raise_for_status()
    meetings = json.loads(r.text)
    # normalize keys (BoardDocs returns 'unique' and 'numberdate')
    out = []
    for m in meetings:
        out.append({
            "meetingID": m.get("unique"),
            "date": m.get("numberdate"),  # e.g., "20251008"
            "unid": m.get("unid")
        })
    return out

def parse_agenda(meeting_id, committee_id):
    """Return agenda metadata + list of attachment URLs for a meeting."""
    url = f"{BASE}/PRINT-AgendaDetailed"
    data = f"id={meeting_id}&current_committee_id={committee_id}"
    r = requests.post(url, headers=REQUEST_HEADERS, data=data, timeout=60)
    r.raise_for_status()
    soup = BeautifulSoup(r.content, "html.parser")

    # meeting title/date at top of the PRINT page:
    title_el = soup.find("div", {"class": "print-meeting-name"})
    date_el  = soup.find("div", {"class": "print-meeting-date"})
    meeting_title = title_el.get_text(strip=True) if title_el else "Meeting"
    meeting_date  = date_el.get_text(strip=True) if date_el else ""

    # each attachment appears in a div.public-file with an <a href=...>
    files = []
    for div in soup.find_all("div", {"class": "public-file"}):
        a = div.find("a", href=True)
        if not a:
            continue
        href = a["href"]
        # hrefs are usually relative like: /ca/cusdk8/Board.nsf/files/XXXX/$file/FILENAME.pdf
        if href.startswith("http"):
            file_url = href
        else:
            file_url = f"https://go.boarddocs.com{href}"

        # try to infer the agenda item label and number from parent container
        item_title = "Attachment"
        item_number = None
        
        # Look for parent container with agenda item info
        container = div.find_parent("div", {"class": lambda x: x and "container" in x and "item" in x})
        if container:
            container_text = container.get_text(strip=True)
            # Extract item number from "Subject3.1 Title..." or "Subject 3.1 Title..."
            subject_match = re.search(r'Subject\s*(\d+(?:\.\d+)?)\s+(.+?)(?:Meeting|Category|$)', container_text)
            if subject_match:
                item_number = subject_match.group(1)
                item_title = subject_match.group(2).strip()
            else:
                # Fallback: just use the container text preview
                item_title = container_text[:100]

        files.append({
            "url": file_url,
            "item_title": item_title,
            "item_number": item_number,
            "link_text": a.get_text(strip=True)
        })

    return {
        "meeting_title": meeting_title,
        "meeting_date_human": meeting_date,
        "files": files
    }

def download_file(url, dest_path):
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with requests.get(url, headers={"user-agent": REQUEST_HEADERS["user-agent"]}, stream=True, timeout=120) as r:
        r.raise_for_status()
        with open(dest_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 64):
                if chunk:
                    f.write(chunk)

def main():
    # Load configuration
    config = load_config("CUSD")
    committee_id = config["boardDocsId"]
    
    # Determine date range from config
    if "lookbackStartDate" in config and config["lookbackStartDate"]:
        # Use explicit start date as the upper bound (latest date)
        upper_bound = datetime.strptime(config["lookbackStartDate"], "%Y-%m-%d").date()
        
        # Use lookback period to determine lower bound (earliest date)
        if "lookbackPeriod" in config and config["lookbackPeriod"]:
            lookback_delta = parse_lookback_period(config["lookbackPeriod"])
            lower_bound = upper_bound - lookback_delta
        else:
            # No lookback period specified, use a large default (6 years)
            lower_bound = upper_bound - timedelta(days=365 * 6)
        
        print(f"Using committee ID: {committee_id}")
        print(f"Date range: {lower_bound} to {upper_bound}")
    else:
        # Fall back to lookback period from today
        lookback_period_str = config["lookbackPeriod"]
        lookback_delta = parse_lookback_period(lookback_period_str)
        upper_bound = datetime.today().date()
        lower_bound = upper_bound - lookback_delta
        print(f"Using committee ID: {committee_id}")
        print(f"Looking back: {lookback_period_str} (from {lower_bound} to {upper_bound})")
    
    OUT_DIR = pathlib.Path("downloads/CUSD")
    meeting_rows = get_meetings(committee_id)

    for m in meeting_rows:
        # BoardDocs date is like "20251008" -> YYYYMMDD
        if not m["date"]:
            continue
        d = datetime.strptime(m["date"], "%Y%m%d").date()
        
        # Skip meetings that are too old (before lower bound)
        if d < lower_bound:
            continue
        
        # Skip meetings that are after upper bound (after lookbackStartDate)
        if d > upper_bound:
            print(f"Skipping meeting after upper bound: {d} (after {upper_bound})")
            continue

        agenda = parse_agenda(m["meetingID"], committee_id)
        y = d.strftime("%Y")
        date_label = d.strftime("%Y-%m-%d")
        meeting_folder_name = f"{date_label} - {slug(agenda['meeting_title'])}"

        for idx, fmeta in enumerate(agenda["files"], 1):
            # choose a clear filename
            base_name = fmeta["url"].split("/")[-1]
            # BoardDocs often has "$file/<filename>", keep the tail
            if "$file" in fmeta["url"]:
                base_name = fmeta["url"].split("$file/")[-1]
            # Decode URL-encoded characters (e.g., %20 -> space)
            base_name = unquote(base_name)
            
            # Add agenda item number as prefix if available
            if fmeta.get("item_number"):
                base_name = f"{fmeta['item_number']} - {base_name}"
            
            # Truncate filename to avoid "File name too long" errors
            base_name = truncate_filename(base_name, max_length=200)
            
            safe_item = slug(fmeta["item_title"])[:120]
            dest = OUT_DIR / y / meeting_folder_name / safe_item / base_name

            # skip if already downloaded
            if dest.exists():
                continue
            print("Downloading:", fmeta["url"])
            try:
                download_file(fmeta["url"], dest)
            except Exception as e:
                print("  !! failed:", e)
            time.sleep(0.5)  # be gentle

if __name__ == "__main__":
    main()
