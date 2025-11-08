import os, re, csv, time, pathlib, unicodedata, traceback, json, random
from datetime import datetime, timedelta
from urllib.parse import urljoin, urlparse, parse_qs, unquote

import requests
from bs4 import BeautifulSoup

import undetected_chromedriver as uc
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

# ---------------- CONFIG ----------------
CONFIG_FILE = pathlib.Path("conf.json")
BASE = "https://simbli.eboardsolutions.com/"

OUT_DIR = pathlib.Path("downloads/CUSD")
LOG_CSV = OUT_DIR / "downloads.csv"
HEADLESS = False  # Set to False to bypass bot protection (Incapsula blocks headless browsers)
SCROLL_PASSES = 15        # try more if the listing lazily loads older meetings
WAIT_SECS = 30
PAUSE = 0.8               # be polite to shared service
RETRY_DOWNLOADS = 2       # retries per file
TIMEOUT_GET = 90          # HTTP GET timeout seconds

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

# ------------- UTILITIES ----------------
def slug(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").strip()
    s = re.sub(r"[^\w\s\-\.\(\)&]", "", s)
    s = re.sub(r"\s+", " ", s)
    return s or "untitled"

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

def ensure_dir(p: pathlib.Path):
    p.mkdir(parents=True, exist_ok=True)

def init_driver():
    opts = uc.ChromeOptions()
    if HEADLESS:
        opts.add_argument("--headless=new")
    
    # Simplified options that work better with newer Chrome versions
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--window-size=1280,900")
    
    # Try to initialize the driver with better error handling
    try:
        # Let undetected_chromedriver auto-detect the Chrome version
        print("Initializing Chrome browser...")
        driver = uc.Chrome(options=opts, use_subprocess=True, driver_executable_path=None)
        driver.set_page_load_timeout(60)
        
        # Give the browser a moment to fully initialize
        time.sleep(2)
        
        # Navigate to a simple page first to "warm up" the browser
        # This prevents the crash that happens with Chrome 142 on first navigation
        print("Warming up browser...")
        driver.get("about:blank")
        time.sleep(1)
        
        # Additional stealth measures (if supported)
        try:
            driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
                "source": """
                    Object.defineProperty(navigator, 'webdriver', {
                        get: () => undefined
                    })
                """
            })
        except Exception:
            # CDP command might not work in headless mode or with some Chrome versions
            pass
        
        return driver
    except Exception as e:
        print(f"Error initializing Chrome driver: {e}")
        print("\nTrying alternative initialization method...")
        # Fallback: try without use_subprocess
        driver = uc.Chrome(options=opts)
        driver.set_page_load_timeout(60)
        time.sleep(2)
        # Warm up with simple page
        driver.get("about:blank")
        time.sleep(1)
        return driver

def find_meeting_elements_with_selenium(driver):
    """
    Find clickable meeting elements on the listing page.
    Returns list of tuples: (title, web_element)
    
    Since the page uses JavaScript onclick handlers instead of href links,
    we need to find the clickable elements directly.
    """
    from selenium.webdriver.common.by import By
    
    meetings = []
    
    # Try multiple strategies to find meeting links
    # Strategy 1: Look for links in the "Meeting Title" column
    try:
        # Find all links that might be meeting titles
        link_elements = driver.find_elements(By.CSS_SELECTOR, "a")
        
        for element in link_elements:
            try:
                # Check if element has text and is likely a meeting link
                text = element.text.strip()
                if text and len(text) > 5:  # Filter out short text
                    # Check if it looks like a meeting title
                    onclick = element.get_attribute("onclick")
                    href = element.get_attribute("href")
                    
                    # If it has onclick or looks like it might open a meeting
                    if onclick or (href and "javascript:" in href):
                        meetings.append((text, element))
            except:
                continue
                
    except Exception as e:
        print(f"  Error finding meeting elements: {e}")
    
    return meetings

def extract_date_from_meeting_page(soup: BeautifulSoup):
    # common locations for the meeting date
    for sel in [
        "#lblMeetingDate", ".meetingDate", ".page-header", "h1", "h2", "h3"
    ]:
        for el in soup.select(sel):
            text = el.get_text(" ", strip=True)
            # Try formats like "Thursday, October 10, 2024" or "10/10/2024"
            m = re.search(r"([A-Za-z]+,\s+)?[A-Za-z]+\s+\d{1,2},\s+\d{4}", text)
            if not m:
                m = re.search(r"\b\d{1,2}/\d{1,2}/\d{4}\b", text)
            if m:
                t = m.group(0)
                for fmt in ("%A, %B %d, %Y", "%B %d, %Y", "%m/%d/%Y"):
                    try:
                        return datetime.strptime(t, fmt).date()
                    except Exception:
                        pass
    return None

def find_packet_link(soup: BeautifulSoup):
    """
    Some pages expose a single 'packet' or 'print packet' link including all attachments.
    """
    for a in soup.find_all("a", href=True):
        href = a["href"]
        text = a.get_text(" ", strip=True).lower()
        if ("packet" in text or "print" in text) and "packet" in href.lower():
            return urljoin(BASE, href)
        # sometimes it's "Print Packet" but an onclick or a dedicated handler; also look for Attachment.aspx with special params
    return None

def find_agenda_item_elements(driver):
    """
    Find clickable agenda item elements on the meeting page.
    Returns list of tuples: (item_title, web_element, item_number)
    """
    from selenium.webdriver.common.by import By
    
    agenda_items = []
    
    try:
        # Find all links that might be agenda items
        link_elements = driver.find_elements(By.CSS_SELECTOR, "a")
        
        for element in link_elements:
            try:
                text = element.text.strip()
                if not text or len(text) < 3:
                    continue
                
                # Check if it has onclick or looks like an agenda item
                onclick = element.get_attribute("onclick")
                href = element.get_attribute("href")
                
                # Skip if it's clearly not an agenda item
                if "Attachment" in text or len(text) > 100:
                    continue
                
                # Look for agenda item numbers like "3.1", "4.2"
                item_match = re.match(r'^(\d+\.\d+)', text)
                if item_match:
                    item_number = item_match.group(1)
                    agenda_items.append((text, element, item_number))
                elif onclick or (href and "javascript:" in href):
                    # Might be an agenda item with number elsewhere
                    agenda_items.append((text, element, None))
            except:
                continue
                
    except Exception as e:
        print(f"  Error finding agenda items: {e}")
    
    return agenda_items

def find_attachments_with_selenium(driver):
    """
    Find attachment links on the current page using Selenium.
    Looks for Angular-rendered supporting documents.
    Returns list of dicts with url, item_number, and link_text
    """
    from selenium.webdriver.common.by import By
    
    attachments = []
    seen_urls = set()
    
    try:
        # Strategy 1: Look for "supportingDocText" class (Angular-rendered attachments)
        supporting_doc_links = driver.find_elements(By.CSS_SELECTOR, "a.supportingDocText")
        print(f"    Found {len(supporting_doc_links)} supportingDocText links")
        
        for element in supporting_doc_links:
            try:
                href = element.get_attribute("href")
                text = element.text.strip()
                title = element.get_attribute("title")
                
                if href and "Attachment.aspx" in href:
                    if href in seen_urls:
                        continue
                    seen_urls.add(href)
                    
                    # Try to find agenda item number in surrounding text
                    item_number = None
                    try:
                        # Look for item number in parent elements or nearby text
                        parent = element.find_element(By.XPATH, "../..")
                        parent_text = parent.text
                        match = re.search(r'\b(\d+\.\d+)\b', parent_text)
                        if match:
                            item_number = match.group(1)
                    except:
                        pass
                    
                    attachments.append({
                        "url": href,
                        "item_number": item_number,
                        "link_text": title or text
                    })
            except:
                continue
        
        # Strategy 2: Fallback - look for any link with Attachment.aspx
        if len(attachments) == 0:
            all_links = driver.find_elements(By.CSS_SELECTOR, "a[href*='Attachment.aspx']")
            print(f"    Fallback: Found {len(all_links)} Attachment.aspx links")
            
            for element in all_links:
                try:
                    href = element.get_attribute("href")
                    text = element.text.strip()
                    
                    if href and href not in seen_urls:
                        seen_urls.add(href)
                        attachments.append({
                            "url": href,
                            "item_number": None,
                            "link_text": text
                        })
                except:
                    continue
                
    except Exception as e:
        print(f"  Error finding attachments: {e}")
    
    return attachments

def http_download(url: str, dest: pathlib.Path, cookies=None):
    ensure_dir(dest.parent)
    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
    
    # Create a session with cookies from Selenium if provided
    session = requests.Session()
    if cookies:
        for cookie in cookies:
            session.cookies.set(cookie['name'], cookie['value'], domain=cookie.get('domain'))
    
    for attempt in range(1, RETRY_DOWNLOADS+1):
        try:
            with session.get(url, stream=True, timeout=TIMEOUT_GET, headers=headers) as r:
                r.raise_for_status()
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(1024 * 64):
                        if chunk:
                            f.write(chunk)
            return True
        except Exception as e:
            if attempt >= RETRY_DOWNLOADS:
                print(f"   !! FAILED after {attempt} attempts: {url} ({e})")
                return False
            time.sleep(1.5 * attempt)  # simple backoff
    return False

def append_log(row):
    first = not LOG_CSV.exists()
    ensure_dir(LOG_CSV.parent)
    with open(LOG_CSV, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if first:
            w.writerow(["date", "meeting_title", "meeting_url", "file_url", "saved_path"])
        w.writerow(row)

# ---------------- MAIN ------------------
def main():
    # Load configuration
    config = load_config("CUSD")
    site_id = config["gamutId"]
    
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
        
        print(f"Using Gamut site ID: {site_id}")
        print(f"Date range: {lower_bound} to {upper_bound}")
    else:
        # Fall back to lookback period from today
        lookback_period_str = config["lookbackPeriod"]
        lookback_delta = parse_lookback_period(lookback_period_str)
        upper_bound = datetime.today().date()
        lower_bound = upper_bound - lookback_delta
        print(f"Using Gamut site ID: {site_id}")
        print(f"Looking back: {lookback_period_str} (from {lower_bound} to {upper_bound})")
    
    LISTING_URL = f"{BASE}SB_Meetings/SB_MeetingListing.aspx?S={site_id}"
    ensure_dir(OUT_DIR)

    driver = init_driver()
    try:
        # Verify driver is working
        print(f"\nVerifying browser is ready...")
        try:
            _ = driver.window_handles
            print(f"✓ Browser initialized successfully")
        except Exception as e:
            print(f"✗ Browser initialization failed: {e}")
            print(f"\nTip: Try updating undetected-chromedriver: pip install --upgrade undetected-chromedriver")
            raise
        
        # Load listing; try to reveal older entries by scrolling.
        print(f"\nLoading meeting listing page...")
        print(f"URL: {LISTING_URL}")
        
        # Retry navigation with exponential backoff (Chrome 142 compatibility)
        max_retries = 3
        for attempt in range(1, max_retries + 1):
            try:
                driver.get(LISTING_URL)
                WebDriverWait(driver, WAIT_SECS).until(EC.presence_of_element_located((By.TAG_NAME, "body")))
                print(f"✓ Page loaded successfully")
                break
            except Exception as nav_error:
                if attempt < max_retries:
                    print(f"⚠️  Navigation attempt {attempt} failed: {nav_error}")
                    print(f"   Retrying in {attempt * 2} seconds...")
                    time.sleep(attempt * 2)
                    # Re-warm the browser
                    try:
                        driver.get("about:blank")
                        time.sleep(1)
                    except:
                        pass
                else:
                    print(f"✗ All navigation attempts failed")
                    raise
        
        # Wait for page to fully load
        print("Waiting for page to fully load (5 seconds)...")
        time.sleep(5)
        
        # Find clickable meeting elements (JavaScript-based links)
        print("Looking for meeting elements...")
        meeting_elements = find_meeting_elements_with_selenium(driver)
        
        if len(meeting_elements) == 0:
            print("\n⚠️  No meeting elements found.")
            print("   The browser window will stay open for 10 seconds - please check what's displayed...")
            time.sleep(10)
        else:
            print(f"  ✓ Found {len(meeting_elements)} meeting(s)")
            
            # Scroll to potentially load more
            print("\nScrolling to reveal older meetings...")
            for i in range(SCROLL_PASSES):
                driver.find_element(By.TAG_NAME, "body").send_keys(Keys.END)
                time.sleep(0.8)
            
            # Re-find after scrolling to get fresh element references
            meeting_elements = find_meeting_elements_with_selenium(driver)
            print(f"Total meetings after scrolling: {len(meeting_elements)}")

        # Process each meeting by clicking on it
        # Important: Re-find elements each iteration to avoid stale references
        for idx in range(len(meeting_elements)):
            try:
                # Re-find meeting elements to avoid stale reference errors
                current_meetings = find_meeting_elements_with_selenium(driver)
                if idx >= len(current_meetings):
                    print(f"\n⚠️  Meeting {idx+1} no longer available, skipping...")
                    continue
                
                title_guess, meeting_element = current_meetings[idx]
                
                print(f"\n{'='*60}")
                print(f"Meeting {idx+1}/{len(meeting_elements)}: {title_guess}")
                print('='*60)
                
                # Random delay before clicking to appear more human
                time.sleep(random.uniform(1.0, 2.0))
                
                # Click the meeting element to open it
                print("  Clicking meeting link...")
                try:
                    meeting_element.click()
                except Exception as click_err:
                    print(f"  Failed to click element: {click_err}")
                    # Try JavaScript click as fallback
                    try:
                        driver.execute_script("arguments[0].click();", meeting_element)
                    except:
                        print(f"  JavaScript click also failed, skipping meeting")
                        continue
                
                # Wait for page to load
                WebDriverWait(driver, WAIT_SECS).until(EC.presence_of_element_located((By.TAG_NAME, "body")))
                
                # Wait longer for Angular to render content with random timing
                print("  Waiting for Angular content to load...")
                angular_wait = random.uniform(4.0, 6.0)
                time.sleep(angular_wait)
                
                # Get current URL for logging
                meeting_url = driver.current_url
                print(f"  Loaded: {meeting_url}")
                
                html = driver.page_source
                soup = BeautifulSoup(html, "html.parser")

                # Title and date
                page_title = soup.title.get_text(strip=True) if soup.title else title_guess or "Meeting"
                mt_title = slug(page_title)
                mt_date = extract_date_from_meeting_page(soup)
                
                # Check if meeting is too old (before lower bound)
                if mt_date and mt_date < lower_bound:
                    print(f"  ⏭  Meeting date ({mt_date}) is before lower bound ({lower_bound})")
                    print(f"\n⏹  Stopping - meetings are in reverse chronological order, remaining meetings will also be old")
                    driver.back()
                    time.sleep(1)
                    break
                
                # Check if meeting is after upper bound (after lookbackStartDate) - skip but continue
                if mt_date and mt_date > upper_bound:
                    print(f"  ⏭  Meeting date ({mt_date}) is after upper bound ({upper_bound}) - skipping")
                    driver.back()
                    time.sleep(1)
                    continue

                date_label = mt_date.strftime("%Y-%m-%d") if mt_date else "undated"
                year = mt_date.strftime("%Y") if mt_date else "unknown"
                
                base_folder = OUT_DIR / year / f"{date_label} - {mt_title}"
                
                print(f"  Date: {date_label}")
                print(f"  Title: {mt_title}")
                print(f"  Folder: {base_folder.relative_to(OUT_DIR)}")

                ensure_dir(base_folder)

                # 1) Packet (if available)
                packet_url = find_packet_link(soup)
                if packet_url:
                    tail = os.path.basename(urlparse(packet_url).path) or "packet.pdf"
                    # Decode URL-encoded characters (e.g., %20 -> space)
                    tail = unquote(tail)
                    if not any(tail.lower().endswith(ext) for ext in [".pdf", ".doc", ".docx", ".zip"]):
                        tail += ".pdf"
                    packet_dest = base_folder / tail
                    if not packet_dest.exists():
                        print(f"Packet: {packet_url}")
                        if http_download(packet_url, packet_dest):
                            append_log([date_label, mt_title, meeting_url, packet_url, str(packet_dest)])
                            time.sleep(PAUSE)

                # 2) Find and click agenda item buttons to reveal attachments
                print(f"\nLooking for agenda item buttons...")
                
                # Find all agenda item buttons with class "node-title"
                agenda_buttons = driver.find_elements(By.CSS_SELECTOR, "button.node-title")
                print(f"  Found {len(agenda_buttons)} agenda item button(s)")
                
                all_attachments = []
                
                # Click each button to expand and find attachments
                for btn_idx in range(len(agenda_buttons)):
                    try:
                        # Re-find buttons to avoid stale references
                        current_buttons = driver.find_elements(By.CSS_SELECTOR, "button.node-title")
                        if btn_idx >= len(current_buttons):
                            continue
                        
                        button = current_buttons[btn_idx]
                        button_text = button.text.strip()
                        
                        # Use the button text as the agenda item title
                        item_title = button_text if button_text else None
                        
                        print(f"\n    Button {btn_idx+1}/{len(agenda_buttons)}: {button_text[:80]}")
                        
                        # Random delay before clicking to appear more human
                        time.sleep(random.uniform(0.5, 1.5))
                        
                        # Click to expand
                        try:
                            button.click()
                        except:
                            driver.execute_script("arguments[0].click();", button)
                        
                        # Random wait (2-3 seconds) for content to expand
                        wait_time = random.uniform(2.0, 3.0)
                        time.sleep(wait_time)
                        
                        # Look for attachments
                        item_attachments = find_attachments_with_selenium(driver)
                        if item_attachments:
                            print(f"      Found {len(item_attachments)} attachment(s)")
                            # Add the item_title to each attachment
                            for att in item_attachments:
                                att["item_title"] = item_title
                            all_attachments.extend(item_attachments)
                        
                    except Exception as e:
                        print(f"      Error with button: {e}")
                        continue
                
                print(f"\n  Total attachments found: {len(all_attachments)}")
                
                # Download all attachments
                # Get cookies from Selenium to pass to requests for authenticated downloads
                cookies = driver.get_cookies()
                
                att_folder = base_folder
                for att in all_attachments:
                    aurl = att["url"]
                    item_title = att.get("item_title")
                    link_text = att.get("link_text", "")
                    
                    # build a reasonable filename
                    q = parse_qs(urlparse(aurl).query)
                    aid = q.get("AID", ["attachment"])[0]
                    
                    # Use link text as the base filename (it's usually the document title)
                    if link_text:
                        tail = slug(link_text)
                        # Remove any existing extension
                        if tail.endswith('.pdf') or tail.endswith('.doc') or tail.endswith('.docx'):
                            pass  # Keep it
                        else:
                            tail = tail + ".pdf"  # Add .pdf extension
                    else:
                        # Fallback to AID-based name
                        tail = f"{aid}.pdf"
                    
                    # Decode URL-encoded characters (e.g., %20 -> space)
                    tail = unquote(tail)
                    
                    # Add agenda item title as prefix if available
                    if item_title:
                        # Slugify the title for use in filename
                        safe_title = slug(item_title)
                        tail = f"{safe_title} - {tail}"
                    
                    # Truncate filename to avoid "File name too long" errors
                    tail = truncate_filename(tail, max_length=200)
                    
                    dest = att_folder / tail
                    if dest.exists():
                        continue
                    print(f"Downloading: {aurl}")
                    if item_title:
                        print(f"  Item: {item_title[:80]}")
                        print(f"  Doc: {link_text[:60]}")
                    ok = http_download(aurl, dest, cookies=cookies)
                    if ok:
                        append_log([date_label, mt_title, meeting_url, aurl, str(dest)])
                        # Random pause between downloads to appear more human
                        time.sleep(random.uniform(0.8, 2.0))

                # Go back to listing page for next meeting
                print("\n  Returning to listing page...")
                driver.back()
                # Random wait to appear more human
                time.sleep(random.uniform(2.0, 3.5))
                
            except Exception as e:
                print(f"!! Meeting failed: {e}")
                traceback.print_exc()
                # Try to go back to listing
                try:
                    driver.get(LISTING_URL)
                    time.sleep(2)
                except:
                    pass
                continue

    finally:
        driver.quit()

if __name__ == "__main__":
    main()
