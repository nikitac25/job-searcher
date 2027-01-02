#!/usr/bin/env python3
"""
Check multiple job boards for new UI/UX vacancies.
If found, analyze with Groq and add to vacancies.md.
Run via cron every 2 hours.
"""

import os
from atomic import atomic_write
import re
import html as html_lib
import sys
import json
import urllib.request
import urllib.error
import time
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
MD_FILE = os.path.join(BASE_DIR, "vacancies.md")
ANALYSES_FILE = os.path.join(BASE_DIR, "analyses.json")
LOG_FILE = os.path.join(BASE_DIR, "check.log")

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
}

# Load config — keywords and sources come from config.py
try:
    from config import TITLE_KEYWORDS, SOURCES
    from config import NEGATIVE_TITLE_KEYWORDS as _NEG_KW
    from config import POSITIVE_OVERRIDE_KEYWORDS as _POS_OVERRIDE
except ImportError:
    TITLE_KEYWORDS = ['design', 'ux', 'ui', 'product design', 'дизайн']
    SOURCES = {}
    _NEG_KW = []
    _POS_OVERRIDE = []

KEYWORDS = [k.lower() for k in TITLE_KEYWORDS]
NEGATIVES = [k.lower() for k in _NEG_KW]
POSITIVE_OVERRIDES = [k.lower() for k in _POS_OVERRIDE]


def log(msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


LOG_MAX_LINES = 5000


def rotate_log(max_lines=LOG_MAX_LINES):
    """Keep only the last max_lines lines of check.log so it doesn't grow forever."""
    try:
        with open(LOG_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) <= max_lines:
            return
        tail = lines[-max_lines:]
        # Start at a run boundary if one is near the cut, to avoid a half-cut run
        for i, ln in enumerate(tail[:300]):
            if "Starting vacancy check" in ln:
                tail = tail[max(i - 1, 0):]
                break
        tmp = LOG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(tail)
        os.replace(tmp, LOG_FILE)
    except OSError:
        pass


FETCH_FAILURES = {}  # url -> short reason, reported in the end-of-run summary


HEALTH_FILE = os.path.join(BASE_DIR, "source_health.json")
DEAD_STREAK_WARN = 3  # consecutive failed runs before a source is flagged as persistently down


BACKOFF_AFTER = 10   # after this many consecutive failed runs, stop hitting the URL every run
BACKOFF_PROBE_EVERY = 7  # ...and re-probe it only every N-th run
BACKOFF_URLS = set()  # URLs skipped in this run (filled by load_backoff)


def load_backoff():
    """Fill BACKOFF_URLS with sources that fail persistently, so we do not spam
    them (and the log) nightly. Every BACKOFF_PROBE_EVERY-th run they are probed again."""
    BACKOFF_URLS.clear()
    try:
        with open(HEALTH_FILE, "r", encoding="utf-8") as f:
            old = json.load(f)
    except (OSError, ValueError):
        return
    for u, n in old.items():
        n = int(n)
        if n >= BACKOFF_AFTER and n % BACKOFF_PROBE_EVERY != 0:
            BACKOFF_URLS.add(u)


def update_source_health(failures):
    """Track consecutive failed runs per URL in source_health.json.
    Returns {url: streak} for URLs failing DEAD_STREAK_WARN+ runs in a row.
    URLs that no longer fail are dropped, so the streak resets on recovery."""
    try:
        with open(HEALTH_FILE, "r", encoding="utf-8") as f:
            old = json.load(f)
    except (OSError, ValueError):
        old = {}
    new = {u: int(old.get(u, 0)) + 1 for u in failures}
    try:
        with atomic_write(HEALTH_FILE) as f:
            json.dump(new, f, indent=2)
    except OSError as e:
        log(f"  Could not save source health: {e}")
    return {u: n for u, n in new.items() if n >= DEAD_STREAK_WARN}


def fetch_html(url, retries=2):
    """Fetch a page. Retries transient errors (5xx, 429, timeouts, network) with backoff;
    other 4xx (e.g. 403 anti-bot block) is permanent, so it is not retried."""
    reason = ""
    if url in BACKOFF_URLS:
        log(f"  Skipping {url}: persistent failures, backoff (re-probed every {BACKOFF_PROBE_EVERY}th run)")
        FETCH_FAILURES[url] = "skipped (backoff)"
        return ""
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.read().decode('utf-8', errors='replace')
        except urllib.error.HTTPError as e:
            reason = f"HTTP {e.code}"
            if e.code < 500 and e.code != 429:
                break
        except Exception as e:
            reason = str(e)
        if attempt < retries:
            time.sleep(2 * (attempt + 1))
    log(f"  Fetch error for {url}: {reason}")
    FETCH_FAILURES[url] = reason
    return ""


def get_existing_urls():
    if not os.path.exists(MD_FILE):
        return set()
    with open(MD_FILE, "r", encoding="utf-8") as f:
        content = f.read()
    return set(re.findall(r'\((https?://[^)]+)\)', content))


def canonical_url(url):
    """Canonical form of a vacancy URL for dedup: lowercase host, no fragment,
    no tracking params (utm_*, ref, gclid, fbclid...), no trailing slash."""
    from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return url
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
         if not (k.lower().startswith("utm_") or k.lower() in ("ref", "gclid", "fbclid", "source", "src"))]
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/") or "/", urlencode(q), ""))


def normalize_title(title):
    """Normalize a vacancy title for near-duplicate detection.
    Lowercases, strips punctuation, collapses whitespace.
    Example: "Senior BI Engineer (XTB) — Remote" → "senior bi engineer xtb remote"
    """
    t = title.lower().strip()
    t = re.sub(r'[^\w\s]', ' ', t)
    t = ' '.join(t.split())
    return t


def get_existing_normalized_titles():
    """Return a set of normalized titles already present in vacancies.md."""
    if not os.path.exists(MD_FILE):
        return set()
    with open(MD_FILE, "r", encoding="utf-8") as f:
        content = f.read()
    return {normalize_title(m.group(1)) for m in re.finditer(r'^\- \[(.+?)\]', content, re.MULTILINE)}


def is_relevant(title):
    """Check if vacancy title is relevant based on positive/negative keywords.

    Returns False if:
    - No positive keyword matches, OR
    - A negative keyword matches AND no positive-override keyword is present
      (e.g. 'Power BI Developer' is skipped, but 'Looker + Tableau Engineer' is kept).
    """
    t = title.lower()
    if not any(kw in t for kw in KEYWORDS):
        return False
    if NEGATIVES:
        has_neg = any(neg in t for neg in NEGATIVES)
        if has_neg:
            has_override = any(pos in t for pos in POSITIVE_OVERRIDES)
            if not has_override:
                return False
    return True


EMPTY_PAGE_MARKERS = (
    "no jobs", "no vacancies", "0 jobs", "nothing found", "no results",
    "нічого не знайдено", "вакансій не знайдено", "немає вакансій",
)


def log_listing_count(source_key, listings, page=None):
    """A page that loads but yields no listings usually means the parser broke.
    Without this line it looks exactly like "no new vacancies".
    If the page itself says the search is empty, that is a legitimate empty
    result, not a parser error, so it is logged without the "Parse error" tag.
    """
    if listings:
        return
    text = re.sub(r'<script.*?</script>|<style.*?</style>', ' ', page or "", flags=re.S | re.I)
    text = re.sub(r'<[^>]+>', ' ', text).lower()
    if page and any(m in text for m in EMPTY_PAGE_MARKERS):
        log(f"  {source_key}: search returned no vacancies (empty result, not a parse error)")
    else:
        log(f"  Parse error: {source_key}: no listings recognized on the page")


def make_title(title, company):
    """Build a vacancy title that is safe for a markdown link. The company keeps
    same-named roles from different employers apart in title deduplication.
    """
    title = html_lib.unescape(title or "").strip()
    company = html_lib.unescape(company or "").strip()
    if company:
        title = f"{title} — {company}"
    return " ".join(title.split()).replace("[", "(").replace("]", ")")


# ============================================================
# PARSERS FOR EACH JOB BOARD
# ============================================================

def parse_djinni(page):
    """Return (title, company, url) tuples from Djinni's JSON-LD JobPosting data.
    The visible markup buries the title deep inside the link, so it is not used.
    """
    listings = []
    for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.S):
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        for item in data if isinstance(data, list) else [data]:
            if not isinstance(item, dict) or item.get("@type") != "JobPosting":
                continue
            if item.get("title") and item.get("url"):
                company = (item.get("hiringOrganization") or {}).get("name", "")
                listings.append((item["title"], company, item["url"]))
    return listings


def check_djinni(source_key="Djinni"):
    """Djinni.co — Ukrainian tech job board."""
    source = SOURCES.get(source_key, {})
    if not source.get("enabled", True):
        return []
    source_url = source.get("url", "https://djinni.co/jobs/keyword-ui_ux/")

    log(f"Checking Djinni ({source_key})...")
    html = fetch_html(source_url)
    if not html:
        return []

    listings = parse_djinni(html)
    log_listing_count(source_key, listings, html)

    existing = get_existing_urls()
    results = [
        {"title": make_title(title, company), "url": url, "section": source_key}
        for title, company, url in listings
        if url not in existing and is_relevant(title)
    ]

    log(f"  Found {len(results)} new on Djinni ({source_key})")
    return results


def check_dou(source_key="DOU"):
    """DOU.ua — Ukrainian developer community job board."""
    source = SOURCES.get(source_key, {})
    if not source.get("enabled", True):
        return []
    source_url = source.get("url", "https://jobs.dou.ua/vacancies/?search=UI/UX+Designer")

    log(f"Checking DOU ({source_key})...")
    html = fetch_html(source_url)
    if not html:
        return []

    existing = get_existing_urls()
    results = []

    def _clean_dou_title(t):
        t = t.strip()
        t = re.sub(r'&amp;', '&', t)
        t = re.sub(r'&lt;', '<', t)
        t = re.sub(r'&gt;', '>', t)
        t = re.sub(r'&quot;', '"', t)
        t = re.sub(r'&#039;', "'", t)
        return t

    log_listing_count(source_key, re.search(r'/companies/[^/]+/vacancies/\d+/', html), html)

    # Pattern: <a href="/companies/SLUG/vacancies/ID/">TITLE</a>
    for m in re.finditer(
        r'<a[^>]*href="(https://jobs\.dou\.ua/companies/[^/]+/vacancies/\d+/)[^"]*"[^>]*>\s*([^<]+)',
        html
    ):
        url = m.group(1)
        title = _clean_dou_title(m.group(2))
        if url in existing or not is_relevant(title):
            continue
        results.append({"title": title, "url": url, "section": source_key})

    # Also try relative URLs
    for m in re.finditer(
        r'href="(/companies/([^/]+)/vacancies/(\d+)/)[^"]*"[^>]*>\s*([^<]{5,})',
        html
    ):
        url = f"https://jobs.dou.ua{m.group(1)}"
        title = _clean_dou_title(m.group(4))
        if url in existing or not is_relevant(title):
            continue
        if not any(r["url"] == url for r in results):
            results.append({"title": title, "url": url, "section": source_key})

    log(f"  Found {len(results)} new on DOU ({source_key})")
    return results


def check_workua(source_key="Work.ua"):
    """Work.ua — Ukrainian job board."""
    source = SOURCES.get(source_key, {})
    if not source.get("enabled", True):
        return []
    source_url = source.get("url", "https://www.work.ua/en/jobs-ui+ux+designer/")

    log(f"Checking Work.ua ({source_key})...")
    html = fetch_html(source_url)
    if not html:
        return []

    existing = get_existing_urls()
    results = []

    def _clean_workua_title(t):
        t = t.strip()
        t = re.sub(r'&amp;', '&', t)
        t = re.sub(r'&lt;', '<', t)
        t = re.sub(r'&gt;', '>', t)
        t = re.sub(r'&quot;', '"', t)
        t = re.sub(r'&#039;', "'", t)
        return t

    # Pattern: <a href="/en/jobs/ID/" ...>TITLE</a>
    for m in re.finditer(r'<a[^>]*href="(/en/jobs/(\d+)/)"[^>]*>\s*([^<]{10,})', html):
        path = m.group(1)
        job_url = f"https://www.work.ua{path}"
        title = _clean_workua_title(m.group(3))
        if job_url in existing or not is_relevant(title):
            continue
        results.append({"title": title, "url": job_url, "section": source_key})

    log(f"  Found {len(results)} new on Work.ua ({source_key})")
    return results


def check_linkedin():
    """LinkedIn — public job search (no auth needed for basic listing)."""
    log("Checking LinkedIn...")
    html = fetch_html(
        "https://www.linkedin.com/jobs/search/?keywords=Senior+UI+UX+Designer&location=Ukraine"
    )
    if not html:
        return []

    existing = get_existing_urls()
    results = []

    # Pattern: href="https://XX.linkedin.com/jobs/view/SLUG-ID"
    for m in re.finditer(
        r'href="(https://[a-z]+\.linkedin\.com/jobs/view/([^"?]+))"',
        html
    ):
        url = m.group(1)
        slug = m.group(2)
        if url in existing:
            continue

        # Convert slug to title: "senior-ux-designer-at-company-12345" -> "Senior UX Designer at Company"
        title_parts = slug.rsplit('-', 1)[0]  # remove trailing ID
        title = title_parts.replace('-', ' ').title()
        if is_relevant(title):
            results.append({"title": title, "url": url, "section": "LinkedIn"})

    log(f"  Found {len(results)} new on LinkedIn")
    return results


def check_weworkremotely():
    """We Work Remotely — remote design jobs."""
    log("Checking WeWorkRemotely...")
    html = fetch_html("https://weworkremotely.com/categories/remote-design-jobs")
    if not html:
        return []

    existing = get_existing_urls()
    results = []

    for m in re.finditer(
        r'<a[^>]*href="(/remote-jobs/[^"]+)"[^>]*>',
        html
    ):
        path = m.group(1)
        url = f"https://weworkremotely.com{path}"
        if url in existing:
            continue

        # Get title from nearby text
        start = m.end()
        chunk = html[start:start + 300]
        title_m = re.search(r'>([^<]{8,})<', chunk)
        if title_m:
            title = title_m.group(1).strip()
            if is_relevant(title):
                results.append({"title": title, "url": url, "section": "WeWorkRemotely"})

    results = results[:10]
    log(f"  Found {len(results)} new on WeWorkRemotely")
    return results


def check_uiuxjobsboard():
    """uiuxjobsboard.com — specialized UX/UI job board."""
    log("Checking UIUXJobsBoard...")
    html = fetch_html("https://uiuxjobsboard.com/design-jobs/remote")
    if not html:
        return []

    existing = get_existing_urls()
    results = []

    for m in re.finditer(
        r'href="(/job/(\d+)-([^"]+))"',
        html
    ):
        path = m.group(1)
        slug = m.group(3)
        url = f"https://uiuxjobsboard.com{path}"
        if url in existing:
            continue

        # Derive title from URL slug: "remote-anywhere-senior-product-designer" -> "Senior Product Designer"
        parts = slug.replace('remote-', '').replace('anywhere-', '')
        # Remove country prefixes
        for prefix in ['united-states-', 'europe-', 'ireland-', 'uk-', 'canada-', 'germany-']:
            parts = parts.replace(prefix, '')
        title = parts.replace('-', ' ').title()

        if is_relevant(title):
            results.append({"title": title, "url": url, "section": "UIUXJobsBoard"})

    # Limit to 15 per source to avoid flooding
    results = results[:15]
    log(f"  Found {len(results)} new on UIUXJobsBoard")
    return results


def check_builtin():
    """Built In — remote design jobs."""
    log("Checking BuiltIn...")
    html = fetch_html("https://builtin.com/jobs/remote/design-ux/search/senior-ux-designer")
    if not html:
        return []

    existing = get_existing_urls()
    results = []

    for m in re.finditer(r'href="(/job/[^"]+)"', html):
        path = m.group(1)
        url = f"https://builtin.com{path}"
        if url in existing:
            continue

        start = m.end()
        chunk = html[start:start + 300]
        title_m = re.search(r'>([^<]{8,})<', chunk)
        if title_m:
            title = title_m.group(1).strip()
            if is_relevant(title):
                results.append({"title": title, "url": url, "section": "BuiltIn"})

    log(f"  Found {len(results)} new on BuiltIn")
    return results


def check_remoterocketship():
    """Remote Rocketship — remote jobs aggregator."""
    log("Checking RemoteRocketship...")
    html = fetch_html("https://www.remoterocketship.com/country/ukraine/jobs/ui-ux-designer/")
    if not html:
        return []

    existing = get_existing_urls()
    results = []

    for m in re.finditer(
        r'href="(/company/[^/]+/jobs/[^"]+)"',
        html
    ):
        path = m.group(1)
        url = f"https://www.remoterocketship.com{path}"
        if url in existing:
            continue

        start = m.end()
        chunk = html[start:start + 300]
        title_m = re.search(r'>([^<]{8,})<', chunk)
        if title_m:
            title = title_m.group(1).strip()
            if is_relevant(title):
                results.append({"title": title, "url": url, "section": "RemoteRocketship"})

    results = results[:10]
    log(f"  Found {len(results)} new on RemoteRocketship")
    return results


def check_glassdoor():
    """Glassdoor — job search."""
    log("Checking Glassdoor...")
    html = fetch_html(
        "https://www.glassdoor.com/Job/ukraine-ux-ui-designer-jobs-SRCH_IL.0,7_IN244_KO8,22.htm"
    )
    if not html:
        return []

    existing = get_existing_urls()
    results = []

    for m in re.finditer(r'href="(/job-listing/[^"]+)"', html):
        path = m.group(1)
        url = f"https://www.glassdoor.com{path}"
        if url in existing:
            continue

        start = m.end()
        chunk = html[start:start + 300]
        title_m = re.search(r'>([^<]{8,})<', chunk)
        if title_m:
            title = title_m.group(1).strip()
            if is_relevant(title):
                results.append({"title": title, "url": url, "section": "Glassdoor"})

    log(f"  Found {len(results)} new on Glassdoor")
    return results


def check_nofluffjobs(source_key):
    """NoFluffJobs — European/Polish tech job board."""
    source = SOURCES.get(source_key, {})
    if not source.get("enabled", True):
        return []
    source_url = source.get("url", "")
    if not source_url:
        return []

    log(f"Checking NoFluffJobs ({source_key})...")
    html = fetch_html(source_url)
    if not html:
        return []

    existing = get_existing_urls()
    results = []

    link_pattern = source.get("link_pattern", r'/pl/job/[a-z0-9-]+')
    log_listing_count(source_key, re.search(link_pattern, html), html)
    for m in re.finditer(link_pattern, html):
        path = m.group(0)
        url = f"https://nofluffjobs.com{path}"
        if url in existing or any(r["url"] == url for r in results):
            continue

        # Derive title from URL slug: "/pl/job/bi-developer-company-city-abc123"
        slug = path.split("/")[-1]
        # Remove trailing hash-id (last segment after last hyphen if short/alphanumeric)
        slug_parts = slug.rsplit("-", 1)
        if len(slug_parts) == 2 and len(slug_parts[1]) <= 7 and slug_parts[1].isalnum():
            slug = slug_parts[0]
        title = slug.replace("-", " ").title()

        if is_relevant(title):
            results.append({"title": title, "url": url, "section": source_key})

    results = results[:15]
    log(f"  Found {len(results)} new on NoFluffJobs ({source_key})")
    return results


def parse_justjoin(page):
    """Return (title, company, url) tuples from JustJoin's embedded page data.
    Titles and URLs come from the JSON-LD ItemList, company names from the
    offer objects; both are JSON escaped inside the Next.js payload.
    """
    text = page.replace('\\"', '"')

    def decode(value):
        try:
            return json.loads(f'"{value}"')
        except json.JSONDecodeError:
            return value

    string = r'((?:[^"\\]|\\.)*)'
    companies = {
        slug: decode(company)
        for company, slug in re.findall(
            rf'"companyName":"{string}"(?:(?!"companyName").)*?"slug":"([^"]+)"', text)
    }
    # The page repeats the list, so keep one entry per URL
    names = dict(re.findall(
        rf'"@type":"ListItem","position":\d+,"url":"(https://justjoin\.it/job-offer/[^"]+)","name":"{string}"',
        text))
    return [
        (decode(name), companies.get(url.rsplit("/", 1)[-1], ""), url)
        for url, name in names.items()
    ]


def check_justjoin(source_key):
    """JustJoin.it — Polish/European tech job board."""
    source = SOURCES.get(source_key, {})
    if not source.get("enabled", True):
        return []
    source_url = source.get("url", "")
    if not source_url:
        return []

    log(f"Checking JustJoin ({source_key})...")
    html = fetch_html(source_url)
    if not html:
        return []

    listings = parse_justjoin(html)
    log_listing_count(source_key, listings, html)

    existing = get_existing_urls()
    results = [
        {"title": make_title(title, company), "url": url, "section": source_key}
        for title, company, url in listings
        if url not in existing and is_relevant(title)
    ]

    results = results[:15]
    log(f"  Found {len(results)} new on JustJoin ({source_key})")
    return results


# ============================================================
# ANALYSIS & MD FILE MANAGEMENT
# ============================================================

def add_vacancy_to_md(section_name, title, url):
    """Add a new vacancy line to the appropriate section in vacancies.md."""
    with open(MD_FILE, "r", encoding="utf-8") as f:
        content = f.read()

    # Deduplication guard: skip if URL already exists anywhere in the file
    if url in content:
        log(f"    Skipping duplicate URL: {url}")
        return

    # Title-based deduplication: skip if a vacancy with the same normalized title already exists
    norm_new = normalize_title(title)
    for m in re.finditer(r'^\- \[(.+?)\]', content, re.MULTILINE):
        if normalize_title(m.group(1)) == norm_new:
            log(f"    Skipping near-duplicate title: {title}")
            return

    lines = content.split("\n")
    lines = [l + "\n" for l in lines]
    if lines:
        lines[-1] = lines[-1].rstrip("\n") + ("\n" if content.endswith("\n") else "")

    today = datetime.now().strftime("%d.%m")
    new_line = f"- [{title}]({url}) *({today})*\n"

    # Find the section
    in_section = False
    insert_idx = None
    for i, line in enumerate(lines):
        if line.strip() == f"## {section_name}":
            in_section = True
            continue
        if in_section:
            if line.startswith("## ") or line.startswith("---"):
                insert_idx = i
                break
            if line.startswith("- ["):
                insert_idx = i + 1

    if insert_idx:
        lines.insert(insert_idx, new_line)
        # Keep a blank line between the last vacancy and the next "## " header
        nxt = lines[insert_idx + 1] if insert_idx + 1 < len(lines) else ""
        if nxt.startswith("## ") or nxt.startswith("---"):
            lines.insert(insert_idx + 1, "\n")
    else:
        # Section doesn't exist — create it before "---" separator or at end
        separator_idx = None
        for i, line in enumerate(lines):
            if line.strip() == "---" and i > 5:
                separator_idx = i
                break

        new_section = f"\n## {section_name}\n\n{new_line}\n"
        if separator_idx:
            lines.insert(separator_idx, new_section)
        else:
            lines.append(new_section)

    with atomic_write(MD_FILE) as f:
        f.writelines(lines)

    update_date()


def update_date():
    with open(MD_FILE, "r", encoding="utf-8") as f:
        content = f.read()
    today = datetime.now().strftime("%Y-%m-%d")
    content = re.sub(r"Оновлено: \d{4}-\d{2}-\d{2}", f"Оновлено: {today}", content)
    with atomic_write(MD_FILE) as f:
        f.write(content)


def analyze_vacancy(title, url):
    """Analyze vacancy with Groq API."""
    try:
        import analyze_new
        if not analyze_new.GROQ_KEY:
            return None
        profile_path = os.path.join(BASE_DIR, "profile.md")
        with open(profile_path, "r", encoding="utf-8") as f:
            profile = f.read()
        page_text = analyze_new.fetch_page(url)
        result = analyze_new.analyze_with_groq(title, url, page_text, profile)
        if not result:
            log(f"    Analysis error: {analyze_new.LAST_ERROR}")
        return result
    except Exception as e:
        log(f"  Analysis error: {e}")
        return None


def backfill_analyses(limit=5):
    """Score vacancies that are in vacancies.md but have no analysis yet
    (e.g. added while the Groq API was failing). A few per run, newest first.
    """
    from analyze_new import GROQ_KEY, get_all_vacancy_urls

    if not GROQ_KEY or not os.path.exists(MD_FILE):
        return

    def load():
        if not os.path.exists(ANALYSES_FILE):
            return {}
        with open(ANALYSES_FILE, "r", encoding="utf-8") as f:
            return json.load(f)

    known = load()
    missing = [v for v in get_all_vacancy_urls() if v["url"] not in known]
    if not missing:
        return

    log(f"Backfill: {len(missing)} vacancies without analysis")
    for v in missing[::-1][:limit]:
        result = analyze_vacancy(v["title"], v["url"])
        if not result:
            break  # API is likely down or out of quota: retry next run
        # Reload before saving: the web app may have changed the file meanwhile
        analyses = load()
        analyses[v["url"]] = result
        with atomic_write(ANALYSES_FILE) as f:
            json.dump(analyses, f, ensure_ascii=False, indent=2)
        log(f"  Backfilled {v['title']}: {result.get('score', '?')}/10")
        time.sleep(6)


# ============================================================
# CLOSED VACANCY DETECTION
# ============================================================

def is_closed_page(url, page):
    """True only on an explicit closure marker of this particular vacancy.
    Translation bundles contain phrases like "Offer expired" on open pages too,
    so plain text search is not used.
    """
    if "jobs.dou.ua" in url:
        return re.search(r'class="l-vacancy[^"]*__inactive', page) is not None
    if "nofluffjobs.com" in url:
        slug = re.escape(url.split("?")[0].rstrip("/").rsplit("/", 1)[-1])
        return re.search(
            rf'posting(?:\\u002F|/){slug}(?:\?[^"]*)?":\{{"status":"EXPIRED"', page) is not None
    # Other boards: schema.org JobPosting expiry date in the past
    m = re.search(r'\\?"validThrough\\?"\s*:\s*\\?"(\d{4}-\d{2}-\d{2})', page)
    return bool(m) and m.group(1) < datetime.now().strftime("%Y-%m-%d")


def probe_closed(url):
    """Return True (closed), False (open) or None (could not tell)."""
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=15) as resp:
            page = resp.read().decode('utf-8', errors='replace')
    except urllib.error.HTTPError as e:
        return True if e.code in (404, 410) else None
    except Exception:
        return None
    return is_closed_page(url, page)


def check_closed_vacancies(limit=8):
    """Re-check a few listed vacancies per run, least recently checked first,
    each at most once a day. Closed ones get status "inactive".
    """
    def load():
        if not os.path.exists(ANALYSES_FILE):
            return {}
        with open(ANALYSES_FILE, "r", encoding="utf-8") as f:
            return json.load(f)

    if not os.path.exists(MD_FILE):
        return
    with open(MD_FILE, "r", encoding="utf-8") as f:
        listed = re.findall(r'^- \[(?!All vacancies\])(.+?)\]\((.+?)\)', f.read(), re.MULTILINE)

    known = load()
    today = datetime.now().strftime("%Y-%m-%d")
    due = [
        (title, url) for title, url in listed
        if url in known and known[url].get("status") != "inactive"
        and known[url].get("checked_at", "") < today
    ]
    due.sort(key=lambda v: known[v[1]].get("checked_at", ""))

    for title, url in due[:limit]:
        closed = probe_closed(url)
        # Reload before saving: the web app may have changed the file meanwhile
        analyses = load()
        if url not in analyses:
            continue
        # Stamp unknown results too, so blocked pages do not occupy every batch
        analyses[url]["checked_at"] = today
        if closed:
            analyses[url]["status"] = "inactive"
            log(f"  Vacancy closed: {title}")
        with atomic_write(ANALYSES_FILE) as f:
            json.dump(analyses, f, ensure_ascii=False, indent=2)
        time.sleep(2)


def main():
    rotate_log()
    log("=" * 50)
    log("Starting vacancy check across all sources")
    log("=" * 50)
    FETCH_FAILURES.clear()
    load_backoff()

    # Run all checkers — dispatch every SOURCES entry by URL domain
    all_new = []
    dispatched = set()

    for source_key in SOURCES:
        if source_key in dispatched:
            continue
        src_url = SOURCES[source_key].get("url", "").lower()
        try:
            if "djinni" in src_url:
                results = check_djinni(source_key)
                all_new.extend(results)
                dispatched.add(source_key)
                time.sleep(2)
            elif "jobs.dou.ua" in src_url:
                results = check_dou(source_key)
                all_new.extend(results)
                dispatched.add(source_key)
                time.sleep(2)
            elif "work.ua" in src_url:
                results = check_workua(source_key)
                all_new.extend(results)
                dispatched.add(source_key)
                time.sleep(2)
            elif "nofluffjobs" in src_url or source_key.lower().startswith("nofluffjobs"):
                results = check_nofluffjobs(source_key)
                all_new.extend(results)
                dispatched.add(source_key)
                time.sleep(2)
            elif "justjoin" in src_url or source_key.lower().startswith("justjoin"):
                results = check_justjoin(source_key)
                all_new.extend(results)
                dispatched.add(source_key)
                time.sleep(2)
        except Exception as e:
            log(f"  ERROR in checker for {source_key}: {e}")

    if FETCH_FAILURES:
        log(f"  WARNING: {len(FETCH_FAILURES)} source page(s) could not be fetched:")
        for u, r in FETCH_FAILURES.items():
            log(f"    - {u} ({r})")
    dead = update_source_health(FETCH_FAILURES)
    for u, n in dead.items():
        log(f"  PERSISTENT: {u} has failed {n} runs in a row — consider disabling it in config.py")

    # Deduplicate by URL and normalized title (within this run AND against existing MD file)
    existing_norm_titles = get_existing_normalized_titles()
    # Low scorers never reach vacancies.md: remember them by their stored analysis
    # so they are not sent to Groq again on every run
    seen_urls = set()
    if os.path.exists(ANALYSES_FILE):
        with open(ANALYSES_FILE, "r", encoding="utf-8") as f:
            seen_urls = {canonical_url(url) for url, a in json.load(f).items()
                         if isinstance(a.get("score"), int) and a["score"] <= 2}
    seen_urls |= {canonical_url(u) for u in get_existing_urls()}
    seen_titles = set()
    skipped_logged = set()
    unique = []
    for v in all_new:
        norm_key = normalize_title(v["title"])
        cu = canonical_url(v["url"])
        if cu not in seen_urls and norm_key not in seen_titles and norm_key not in existing_norm_titles:
            seen_urls.add(cu)
            seen_titles.add(norm_key)
            unique.append(v)
        elif norm_key in existing_norm_titles and norm_key not in skipped_logged:
            skipped_logged.add(norm_key)
            log(f"  Skipping (title already in MD): {v['title']}")
    all_new = unique

    if not all_new:
        log(f"No new vacancies found.")
        backfill_analyses()
        check_closed_vacancies()
        return

    # Limit per run to avoid rate limits (Groq free: ~30 RPM)
    MAX_PER_RUN = 25
    if len(all_new) > MAX_PER_RUN:
        log(f"\nTotal: {len(all_new)} new, processing first {MAX_PER_RUN} (rest next run).\n")
        all_new = all_new[:MAX_PER_RUN]
    else:
        log(f"\nTotal: {len(all_new)} new vacancies to process.\n")

    # Load analyses
    analyses = {}
    if os.path.exists(ANALYSES_FILE):
        with open(ANALYSES_FILE, "r", encoding="utf-8") as f:
            analyses = json.load(f)

    added = 0
    for v in all_new:
        log(f"  [{v['section']}] {v['title']}")

        # Analyze before adding
        result = analyze_vacancy(v["title"], v["url"])
        if result:
            analyses[v["url"]] = result
            score = result.get('score', '?')
            log(f"    Score: {score}/10")

            # Skip very low scores (1-2) — don't clutter the list
            if isinstance(score, int) and score <= 2:
                log(f"    Skipping (score too low)")
                continue

        # Add to MD file
        add_vacancy_to_md(v["section"], v["title"], v["url"])
        added += 1

        # Rate limit for Groq free tier (30 RPM)
        time.sleep(6)

    # Save analyses
    with atomic_write(ANALYSES_FILE) as f:
        json.dump(analyses, f, ensure_ascii=False, indent=2)

    log(f"\nDone. Added {added} vacancies (skipped {len(all_new) - added} low-score).")
    backfill_analyses()
    check_closed_vacancies()
    log("=" * 50)


if __name__ == "__main__":
    main()
