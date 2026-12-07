#!/usr/bin/env python3
"""Buyer-intent leads helper. Python 3 standard library only.

Subcommands:
  queries  --service S [--location L] [--days N] [--also "a,b"] [--max 40] [--today YYYY-MM-DD]
           Print the search queries as JSON, best-yield first (title form, first-person phrases, operators).
  extract  --in posts.jsonl [--out leads.jsonl] [--days 30] [--location India] [--today D] [--suppress F]
           Add contacts written in the post text (emails, phones in E.164, wa.me, websites), date and
           location flags, drop Facebook group URLs and suppressed people, then dedupe.
  enrich   --in leads.jsonl --cap N [--dry-run] [--confirm-credits N] [--out enriched.jsonl]
           Apollo people/match with the user's own key (env APOLLO_API_KEY). --dry-run prints the exact
           requests and the credit count and makes no network call and never reads the key.
           Hard cap: HARD_CAP leads a run, cannot be raised.
  export   --in leads.jsonl --csv out.csv --md summary.md [--min-score 60] [--all] [--suppress F]
           Buyers at or above the score, inside the window and the location, as CSV and a short summary.

The buyer / seller / job-seeker classification is done by the agent (see SKILL.md), not here.
"""
import argparse
import csv
import datetime as _dt
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

APOLLO_MATCH_URL = "https://api.apollo.io/api/v1/people/match"
HARD_CAP = 50            # leads per enrich run; --cap is clamped to this and it cannot be raised
PHONE_CREDITS = 8        # Apollo: +8 credits for each mobile number returned
OWN_KEY_FLAG = "BIL_APOLLO_KEY_IS_MINE"
SUPPRESS_FILE = "do-not-contact.txt"
ANYWHERE = ("", "any", "anywhere", "global", "worldwide")

# ---------------------------------------------------------------- queries

# First-person buyer phrases. {t} is the service term. A role ("web developer", "agency") and an activity
# ("web development") take different wording. Ordered by what returned posts in the 8 Dec 2026 run.
FIRST_PERSON_ROLE = [
    ("looking_for", "looking for a {t}"),
    ("looking_for", "looking for a freelance {t}"),
    ("need", "need a {t} for"),
    ("recommend", "can anyone recommend a {t}"),
    ("need", "hire a freelance {t}"),
]
FIRST_PERSON_ACTIVITY = [
    ("required", "{t} required"),
    ("looking_for", "looking for {t} services"),
    ("looking_for", "looking for someone for {t}"),
    ("need", "need help with {t}"),
    ("need", "hire a freelancer for {t}"),
]
ROLE_RE = re.compile(r"(?:er|or|ist|agency|agencies|company|studio|freelancer|expert|consultant)s?$", re.I)
# Phrases that only make sense on their own (no service term), e.g. a website buyer.
GENERIC_FIRST_PERSON = [
    ("need", "need a website for my"),
    ("need", "want to get a website made"),
]
# Hinglish returned 0 posts from web search on 8 Dec 2026; kept for X search only.
HINGLISH_X = [
    ("hinglish", "{t} chahiye"),
    ("hinglish", "website banwani hai"),
    ("hinglish", "app banwana hai"),
]
# Operator form (Google-style engines that honour site:, after:, -). Least yield with Claude Code's WebSearch.
OPERATOR_INTENTS = [
    ("required", ['"required"', '"requirement"']),
    ("looking_for", ['"looking for"', '"searching for"']),
    ("need", ['"need a"', '"need an"', '"we need"', '"need someone to"']),
    ("recommend", ['"anyone recommend"', '"any recommendations"']),
]
NEGATIVES = '-"we are hiring" -"apply now" -CTC -"years of experience" -"our services" -"we offer" -"DM for"'

PLATFORMS = [
    ("linkedin", "site:linkedin.com/posts"),
    ("linkedin", "site:linkedin.com/feed/update"),
    ("x", "(site:x.com OR site:twitter.com) inurl:status"),
    ("facebook", "site:facebook.com (inurl:posts OR inurl:permalink) -inurl:groups"),
]
# For search tools that ignore site:/after: operators but take a domain filter.
PLATFORM_DOMAINS_FILTER = {"linkedin": ["linkedin.com"], "x": ["x.com", "twitter.com"], "facebook": ["facebook.com"]}
# Page-title trick: post pages are titled "<name> on LinkedIn: ..." and "<name> on X: ...".
TITLE_PREFIX = {"linkedin": '"on LinkedIn"', "x": 'on X', "facebook": None}


def _today(s=None):
    if s:
        return _dt.datetime.strptime(s, "%Y-%m-%d").date()
    return _dt.date.today()


def _has_loc(loc):
    return (loc or "").strip().lower() not in ANYWHERE


def build_queries(service, location="India", days=30, also=None, today=None, max_queries=40):
    """Return a list of dicts, best-yield first: query, plain, domains, platform, form, intent, term, after.

    form = title | first_person | hinglish_x | operator. `query` is for engines that honour operators;
    `plain` + `domains` is for tools that ignore them (Claude Code's WebSearch)."""
    service = (service or "").strip()
    if not service:
        raise ValueError("service is required")
    days = int(days)
    after = (_today(today) - _dt.timedelta(days=days)).isoformat()
    terms = [service] + [a.strip() for a in (also or []) if a and a.strip()]
    loc = (location or "").strip()
    out, seen = [], set()

    def add(form, platform, intent, term, plain, query):
        key = (plain.lower(), tuple(PLATFORM_DOMAINS_FILTER[platform]))
        if key in seen:
            return
        seen.add(key)
        out.append({"query": query, "plain": plain, "domains": PLATFORM_DOMAINS_FILTER[platform],
                    "platform": platform, "form": form, "intent": intent, "term": term,
                    "after": after, "recency_days": days})

    phrases = []
    for term in terms:
        for intent, tpl in (FIRST_PERSON_ROLE if ROLE_RE.search(term) else FIRST_PERSON_ACTIVITY):
            phrases.append((intent, term, tpl.format(t=term)))
    for intent, ph in GENERIC_FIRST_PERSON:
        phrases.append((intent, service, ph))

    # 1. title form: LinkedIn and X post pages carry "on LinkedIn" / "on X" in the title.
    for intent, term, ph in phrases:
        for platform in ("linkedin", "x"):
            plain = '%s "%s"' % (TITLE_PREFIX[platform], ph)
            add("title", platform, intent, term, plain, plain + " after:%s" % after)
    # 2. first-person phrase with a domain filter (Facebook has no title trick).
    for intent, term, ph in phrases:
        for platform in ("linkedin", "x", "facebook"):
            plain = '"%s"' % ph
            site = dict(PLATFORMS)[platform] if platform != "linkedin" else "site:linkedin.com/posts"
            add("first_person", platform, intent, term, plain, "%s %s after:%s" % (site, plain, after))
    # 3. Hinglish, X only.
    for term in terms:
        for intent, tpl in HINGLISH_X:
            plain = '"%s"' % tpl.format(t=term)
            add("hinglish_x", "x", intent, term, plain,
                "%s %s after:%s" % (dict(PLATFORMS)["x"], plain, after))
    # 4. operator form, with seller and job negatives.
    for term in terms:
        for platform, site in PLATFORMS:
            for intent, ors in OPERATOR_INTENTS:
                parts = [site, '"%s"' % term, "(" + " OR ".join(ors) + ")"]
                if _has_loc(loc):
                    parts.append('"%s"' % loc)
                parts += [NEGATIVES, "after:%s" % after]
                plain = '"%s" %s' % (term, ors[0]) + (" " + loc if _has_loc(loc) else "")
                add("operator", platform, intent, term, plain, " ".join(parts))
    if max_queries and 0 < max_queries < len(out):
        # every form gets slots: about 2/3 of the main share for the title form, the rest first-person,
        # then a few Hinglish-on-X and operator rows at the end; unused slots go to the next rows in order
        by = {f: [q for q in out if q["form"] == f] for f in ("title", "first_person", "hinglish_x", "operator")}
        reserve = (by["hinglish_x"][:3] + by["operator"][:3])[:max(0, max_queries // 4)]
        room = max_queries - len(reserve)
        take = by["title"][:(room * 2 + 2) // 3]
        take += by["first_person"][:room - len(take)]
        rest = [q for q in out if q not in take and q not in reserve]
        take += rest[:room - len(take)]
        main = [q for q in out if q in take]  # back in yield order
        out = main + [q for q in reserve if q not in main]
    for i, q in enumerate(out, 1):
        q["rank"] = i
    return out


# ---------------------------------------------------------------- extraction

PLATFORM_DOMAINS = (
    "linkedin.com", "lnkd.in", "x.com", "twitter.com", "t.co", "facebook.com", "fb.com", "fb.me",
    "instagram.com", "wa.me", "whatsapp.com", "youtube.com", "youtu.be", "google.com", "bit.ly",
    "threads.net", "threads.com",
)
IMAGE_TLDS = ("png", "jpg", "jpeg", "gif", "webp", "svg", "bmp", "ico", "heic")
DOMAIN_TLDS = r"(?:com|in|co|io|net|org|ai|biz|info|me|us|uk|app|dev|tech|store|online|site)"

URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"')\]]+", re.I)
WA_RE = re.compile(r"(?:wa\.me/|api\.whatsapp\.com/send/?\?phone=|whatsapp\.com/send/?\?phone=)\+?(\d{8,15})", re.I)
EMAIL_RE = re.compile(r"(?<![\w.+-])([a-z0-9][a-z0-9._%+-]*@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,24})(?![\w-])", re.I)
PHONE_CAND_RE = re.compile(r"(?<![\w+])(\+?\(?\d[\d\s().-]{6,40}\d)(?![\w])", re.ASCII)
CURRENCY_BEFORE_RE = re.compile(r"(₹|\brs\.?|\binr\b|\$|\busd\b)\s*$", re.I)
MONEY_BEFORE_RE = re.compile(r"(₹|\brs\.?|\binr\b|budget|\$|\busd\b|price|cost|salary|\bctc\b|range|between)[^\d]{0,6}$",
                             re.I)
MONEY_AFTER_RE = re.compile(r"\s*(/-|k\b|lakh|lac|cr\b|crore|inr\b|rs\b|rupees|usd\b|\$)", re.I)
NOT_PHONE_BEFORE_RE = re.compile(r"\b(?:ref|reference|order|invoice|inv|id|txn|transaction|utr|ticket|pnr|awb|gstin?)"
                                 r"\b(?:\s*(?:no|number|num|#|:|\.|-))*\s*$", re.I)
IN_MOBILE_RE = re.compile(r"(?<!\d)(?:\+?91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}(?!\d)", re.ASCII)


def _ascii_digits(text):
    """Hindi (Devanagari), Arabic-Indic and other Unicode digits to ASCII 0-9."""
    table = {}
    for c in set(text):
        if c.isdigit() and not c.isascii():
            try:
                table[ord(c)] = str(unicodedata.digit(c))
            except (TypeError, ValueError):
                pass
    return text.translate(table) if table else text


def _deobfuscate(text):
    t = re.sub(r"\s*[\[(\{]\s*at\s*[\])\}]\s*", "@", text, flags=re.I)
    t = re.sub(r"\s*[\[(\{]\s*(?:dot|\.)\s*[\])\}]\s*", ".", t, flags=re.I)
    # bare "name at gmail dot com", "name at the rate gmail dot com": only when the tail ends in a known TLD
    def _bare(m):
        if not re.search(r"\bdot\b", m.group(2), re.I):
            return m.group(0)  # bare "at" needs a spelled "dot": "I am at Delhi. In ..." is not an email
        labels = re.split(r"\s*(?:\bdot\b|\.)\s*", m.group(2), flags=re.I)
        if len(labels) < 2 or not re.fullmatch(DOMAIN_TLDS, labels[-1], re.I):
            return m.group(0)
        return m.group(1) + "@" + ".".join(labels)
    t = re.sub(r"\b([a-z0-9][a-z0-9._%+-]*)\s+(?:at\s+the\s+rate(?:\s+of)?|at)\s+"
               r"([a-z0-9-]+(?:\s*(?:\bdot\b|\.)\s*[a-z0-9-]+)+)\b", _bare, t, flags=re.I)
    # "name @ gmail . com", "name@gmail dot com"
    t = re.sub(r"([a-z0-9._%+-])\s+@\s*([a-z0-9-])", r"\1@\2", t, flags=re.I)
    t = re.sub(r"([a-z0-9._%+-])@\s+([a-z0-9-])", r"\1@\2", t, flags=re.I)
    # after "@", a spelled "dot" or a dot with spaces on both sides: "@gmail dot com", "@gmail . com".
    # A plain ". " is a sentence end ("ravi@acme.com. In case ..."), never joined.
    sep = r"(?:\s*\bdot\b\s*|\s+\.\s+)"
    t = re.sub(r"(@[a-z0-9-]+(?:\.[a-z0-9-]+)*)" + sep + r"(" + DOMAIN_TLDS + r"\b|[a-z0-9-]+" + sep + DOMAIN_TLDS
               + r"\b)",
               lambda m: m.group(1) + "." + re.sub(sep, ".", m.group(2), flags=re.I), t, flags=re.I)
    return t


def _email_ok(e):
    tld = e.rsplit(".", 1)[-1].lower()
    if tld in IMAGE_TLDS:
        return False
    dom = e.split("@", 1)[1]
    if re.match(r"^\d+x\b", dom, re.I):  # logo@2x.png
        return False
    return True


def normalize_phone(raw, default_cc="91"):
    """Return an E.164 string or None. India is the default country."""
    s = _ascii_digits(raw.strip())
    plus = s.startswith("+") or s.startswith("(+")
    d = re.sub(r"[^0-9]", "", s)
    if s.startswith("00") and not plus:
        d, plus = d[2:], True
    if plus:
        if d.startswith("91"):
            nat = d[2:]
            if len(nat) == 10 and nat[0] in "6789":
                return "+" + d
            if len(nat) == 11 and nat[0] == "0" and nat[1] in "6789":
                return "+91" + nat[1:]
            if len(nat) == 10 and nat[0] in "2345" and nat not in ("1234567890",):  # landline with STD code
                return "+" + d
            return None
        if 8 <= len(d) <= 15 and d[0] != "0":
            return "+" + d
        return None
    if len(d) == 10 and d[0] in "6789":
        return "+" + default_cc + d
    if len(d) == 11 and d[0] == "0":
        if d[1] in "6789":
            return "+" + default_cc + d[1:]
        if d[1] in "12345":  # 0 + STD code + number (landline)
            return "+" + default_cc + d[1:]
        return None
    if len(d) == 12 and d.startswith("91") and d[2] in "6789":
        return "+" + d
    return None


def _is_in_mobile(p):
    return bool(p) and p.startswith("+91") and len(p) == 13 and p[3] in "6789"


def _clean_url(u):
    return u.rstrip(".,;:!?)]}'\"")


def _host(u):
    if not re.match(r"https?://", u, re.I):
        u = "http://" + u
    try:
        h = urllib.parse.urlsplit(u).hostname or ""
    except ValueError:
        return ""
    return h.lower()


def _is_platform(host):
    host = host[4:] if host.startswith("www.") else host
    return any(host == d or host.endswith("." + d) for d in PLATFORM_DOMAINS)


def extract_contacts(text):
    """Return dict emails, phones, whatsapp, websites found in the text."""
    text = _ascii_digits(text or "")
    emails, phones, whatsapp, websites = [], [], [], []

    def add(lst, v):
        if v and v not in lst:
            lst.append(v)

    for m in WA_RE.finditer(text):
        p = normalize_phone("+" + m.group(1)) if len(m.group(1)) > 10 else normalize_phone(m.group(1))
        add(whatsapp, p)
        add(phones, p)
    for m in URL_RE.finditer(text):
        u = _clean_url(m.group(0))
        h = _host(u)
        if h and not _is_platform(h):
            add(websites, u if re.match(r"https?://", u, re.I) else "https://" + u)
    no_urls = URL_RE.sub(" ", text)
    clear = _deobfuscate(no_urls)
    for m in EMAIL_RE.finditer(clear):
        e = m.group(1).lower().rstrip(".")
        if _email_ok(e):
            add(emails, e)
    no_mail = EMAIL_RE.sub(" ", clear)
    for m in PHONE_CAND_RE.finditer(no_mail):
        cand = m.group(1)
        before = no_mail[max(0, m.start() - 18):m.start()]
        if NOT_PHONE_BEFORE_RE.search(no_mail[max(0, m.start() - 20):m.start()]):
            continue  # "Ref no 7012345678", "order id ..."
        rng = re.match(r"^(\d{3,})\s*-\s*(\d{3,})$", cand)
        if rng and rng.group(1).endswith("000") and rng.group(2).endswith("000"):
            continue  # "60000-90000": a range of round amounts
        p = normalize_phone(cand)
        if _is_in_mobile(p):
            # a valid Indian mobile: only a currency sign right before it makes it money
            if CURRENCY_BEFORE_RE.search(before) or MONEY_AFTER_RE.match(no_mail[m.end():m.end() + 8]):
                continue
            add(phones, p)
            continue
        if MONEY_BEFORE_RE.search(before) or MONEY_AFTER_RE.match(no_mail[m.end():m.end() + 8]):
            continue  # a budget or price, not a phone
        if p:
            add(phones, p)
            continue
        for m2 in IN_MOBILE_RE.finditer(cand):  # two numbers run together, or noise around one
            add(phones, normalize_phone(m2.group(0)))
    if re.search(r"whats\s*app|\bwa\b", text, re.I):
        # "WhatsApp 98765 43210": a mobile next to the word is a WhatsApp number too
        for m in re.finditer(r"(?:whats\s*app|\bwa\b)[^\d+]{0,15}(\+?[\d][\d\s-]{8,16}\d)", no_mail, re.I):
            p = normalize_phone(m.group(1))
            add(whatsapp, p)
            add(phones, p)
    return {"emails": emails, "phones": [p for p in phones if p],
            "whatsapp": [w for w in whatsapp if w], "websites": websites}


FB_KEEP_PARAMS = ("story_fbid", "id", "fbid")
FB_QUERY_PATHS = ("/permalink.php", "/story.php", "/photo.php", "/photo")


def _strip_host(host):
    host = (host or "").lower()
    for pre in ("www.", "m.", "mobile.", "mbasic.", "touch."):
        if host.startswith(pre):
            host = host[len(pre):]
    # LinkedIn country subdomains: in., uk., cy., ca., ... all mean linkedin.com
    host = re.sub(r"^[a-z]{2}\.(linkedin\.com)$", r"\1", host)
    if host == "twitter.com":
        host = "x.com"
    return host


def normalize_url(u):
    """Canonical form for dedupe: https, no www/m./country subdomain, no query or fragment, no trailing slash.
    Facebook permalink/story/photo URLs keep story_fbid, id and fbid: they are the post's identity."""
    if not u:
        return ""
    u = u.strip()
    if not re.match(r"https?://", u, re.I):
        u = "https://" + u
    try:
        p = urllib.parse.urlsplit(u)
    except ValueError:
        return u.lower()
    host = _strip_host(p.hostname)
    path = re.sub(r"/+$", "", p.path or "")
    if host in ("facebook.com", "fb.com") and path.lower() in FB_QUERY_PATHS:
        q = urllib.parse.parse_qs(p.query)
        kept = [(k, q[k][0]) for k in FB_KEEP_PARAMS if q.get(k)]
        if kept:
            return "https://" + host + path + "?" + urllib.parse.urlencode(kept)
    return "https://" + host + path


def is_facebook_group(u):
    return bool(u) and bool(re.search(r"facebook\.com/groups/", u, re.I))


LIST_FIELDS = ("emails", "phones", "whatsapp", "websites", "post_urls", "sources")
LI_ACTIVITY_RE = re.compile(r"(?:activity[-:]|urn:li:(?:activity|share|ugcPost):)(\d{18,20})", re.I)
X_STATUS_RE = re.compile(r"/status(?:es)?/(\d{15,20})", re.I)


def _keys(lead):
    ks = []
    for f in ("post_url", "profile_url"):
        if lead.get(f):
            ks.append(f + ":" + normalize_url(lead[f]))
    for u in [lead.get("post_url")] + list(lead.get("post_urls") or []):
        if not u:
            continue
        m = LI_ACTIVITY_RE.search(u)
        if m:
            ks.append("li:" + m.group(1))
        m = X_STATUS_RE.search(u)
        if m and re.search(r"(x|twitter)\.com", u, re.I):
            ks.append("x:" + m.group(1))
    for e in lead.get("emails") or []:
        ks.append("email:" + e.lower())
    for p in lead.get("phones") or []:
        ks.append("phone:" + p)
    return ks


def _score(lead):
    try:
        return int(lead.get("score") or 0)
    except (TypeError, ValueError):
        return 0


def _merge(a, b):
    out = dict(a)
    for k, v in b.items():
        if k in LIST_FIELDS:
            cur = list(out.get(k) or [])
            for x in v or []:
                if x not in cur:
                    cur.append(x)
            out[k] = cur
        elif k == "score":
            out[k] = max(_score(out), _score(b))
        elif out.get(k) in (None, "", []):
            out[k] = v
    return out


def dedupe(leads):
    """Merge leads that share a post URL, profile URL, post id, email or phone, but only within the same
    intent: a seller post never merges into a buyer row. The best-scoring row leads; every link is kept."""
    parent = list(range(len(leads)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    owner = {}
    for i, lead in enumerate(leads):
        intent = (lead.get("intent") or "").lower()
        for k in _keys(lead):
            k = intent + "|" + k
            if k in owner:
                ra, rb = find(owner[k]), find(i)
                if ra != rb:
                    parent[max(ra, rb)] = min(ra, rb)
            else:
                owner[k] = i
    groups, order = {}, []
    for i in range(len(leads)):
        r = find(i)
        if r not in groups:
            groups[r] = []
            order.append(r)
        groups[r].append(leads[i])
    out = []
    for r in order:
        members = sorted(groups[r], key=lambda x: -_score(x))  # stable: ties keep input order
        merged = dict(members[0])
        for lead in members[1:]:
            merged = _merge(merged, lead)
        out.append(merged)
    return out


def date_from_url(url):
    """LinkedIn activity ids and X status ids carry their creation time. Returns YYYY-MM-DD or ''."""
    if not url:
        return ""
    m = LI_ACTIVITY_RE.search(url)
    if m:
        ms = int(m.group(1)) >> 22
    else:
        m = X_STATUS_RE.search(url)
        if not m:
            return ""
        ms = (int(m.group(1)) >> 22) + 1288834974657
    try:
        d = _dt.datetime.fromtimestamp(ms / 1000.0, _dt.timezone.utc).date()
    except (ValueError, OverflowError, OSError):
        return ""
    return d.isoformat() if 2006 <= d.year <= 2100 else ""


INDIA_WORDS = (
    "india", "bharat", "mumbai", "bombay", "delhi", "new delhi", "ncr", "noida", "gurgaon", "gurugram",
    "bangalore", "bengaluru", "hyderabad", "chennai", "kolkata", "calcutta", "pune", "ahmedabad", "surat",
    "jaipur", "lucknow", "kanpur", "nagpur", "indore", "bhopal", "patna", "chandigarh", "kochi", "cochin",
    "coimbatore", "vadodara", "baroda", "ludhiana", "agra", "nashik", "thane", "navi mumbai", "visakhapatnam",
    "vizag", "bhubaneswar", "guwahati", "dehradun", "ranchi", "raipur", "mysore", "mysuru", "madurai",
    "varanasi", "amritsar", "goa", "kerala", "maharashtra", "gujarat", "rajasthan", "karnataka", "tamil nadu",
    "telangana", "andhra", "uttar pradesh", "bihar", "punjab", "haryana", "west bengal", "odisha", "assam",
    "madhya pradesh", "jharkhand", "chhattisgarh", "uttarakhand", "himachal",
)


def location_match(lead, location):
    """True / False / None (unknown). India also counts an Indian city or state, or an Indian number."""
    if not _has_loc(location):
        return True
    want = location.strip().lower()
    got = " ".join(str(lead.get(f) or "") for f in ("location", "headline", "company")).lower()
    if want in ("india", "in", "bharat"):
        if any(re.search(r"\b" + re.escape(w) + r"\b", got) for w in INDIA_WORDS):
            return True
        if (lead.get("location") or "").strip():
            return False  # a stated non-India location wins over a phone defaulted to +91
        if any(str(p).startswith("+91") for p in (lead.get("phones") or [])):
            return True
        return None
    if want in got:
        return True
    return False if (lead.get("location") or "").strip() else None


def in_window(post_date, days, today=None):
    """True / False / None (no date)."""
    if not post_date:
        return None
    try:
        d = _dt.datetime.strptime(str(post_date)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None
    return d >= _today(today) - _dt.timedelta(days=int(days))


def _profile_from_slug(lead):
    """A LinkedIn /posts/<slug>_... URL's slug is not reliably the poster's profile. True when the
    profile URL looks built from it rather than read from the page."""
    if (lead.get("profile_url_source") or "").lower() == "page":
        return False
    pm = re.search(r"linkedin\.com/posts/([^/_?#]+)_", lead.get("post_url") or "", re.I)
    im = re.search(r"linkedin\.com/in/([^/?#]+)", lead.get("profile_url") or "", re.I)
    return bool(pm and im and pm.group(1).lower() == im.group(1).lower())


def extract_lead(post, days=None, location=None, today=None):
    lead = dict(post)
    if not lead.get("post_date"):
        d = date_from_url(lead.get("post_url"))
        if d:
            lead["post_date"] = d
            lead["post_date_source"] = "url id"
    # Post body (or snippet) only: never comments or replies (sellers pitch there with their numbers).
    text = " ".join(str(post.get(f) or "") for f in ("text", "snippet", "headline"))
    c = extract_contacts(text)
    for k, v in c.items():
        cur = list(lead.get(k) or [])
        for x in v:
            if x not in cur:
                cur.append(x)
        lead[k] = cur
    urls = list(lead.get("post_urls") or [])
    if lead.get("post_url") and lead["post_url"] not in urls:
        urls.append(lead["post_url"])
    lead["post_urls"] = urls
    if not lead.get("platform") and lead.get("post_url"):
        h = _host(lead["post_url"])
        lead["platform"] = ("linkedin" if "linkedin" in h else "x" if h.endswith(("x.com", "twitter.com"))
                            else "facebook" if "facebook" in h or h.endswith("fb.com") else h)
    if lead.get("profile_url") and _profile_from_slug(lead):
        lead["profile_url_source"] = "slug"
    if days is not None:
        lead["in_window"] = in_window(lead.get("post_date"), days, today)
    if location is not None:
        lead["location_match"] = location_match(lead, location)
    return lead


# ---------------------------------------------------------------- suppression (do-not-contact)

def read_suppress(path):
    """One email, phone or profile/post URL per line; # comments. Missing file = empty set."""
    s = set()
    if not path or not os.path.exists(path):
        return s
    with open(path, encoding="utf-8") as f:
        for line in f:
            v = line.split("#", 1)[0].strip()
            if not v:
                continue
            if "@" in v and "/" not in v:
                s.add("email:" + v.lower())
            elif re.match(r"^[+\d][\d\s().-]{6,}$", v):
                p = normalize_phone(v)
                if p:
                    s.add("phone:" + p)
            else:
                s.add("url:" + normalize_url(v))
    return s


def suppressed(lead, sup):
    if not sup:
        return False
    for e in lead.get("emails") or []:
        if "email:" + e.lower() in sup:
            return True
    for e in [lead.get("apollo_email")]:
        if e and "email:" + e.lower() in sup:
            return True
    for p in lead.get("phones") or []:
        if "phone:" + p in sup:
            return True
    for u in [lead.get("profile_url"), lead.get("post_url")] + list(lead.get("post_urls") or []):
        if u and "url:" + normalize_url(u) in sup:
            return True
    return False


def default_suppress_path(inp):
    return os.path.join(os.path.dirname(os.path.abspath(inp)), SUPPRESS_FILE)


def extract_all(posts, days=None, location=None, today=None, sup=None, err=None):
    err = err or sys.stderr
    leads, groups, blocked = [], 0, 0
    for p in posts:
        if is_facebook_group(p.get("post_url")):
            groups += 1
            continue
        lead = extract_lead(p, days, location, today)
        if suppressed(lead, sup):
            blocked += 1
            continue
        leads.append(lead)
    if groups:
        err.write("dropped %d Facebook group URL(s): groups are never read\n" % groups)
    if blocked:
        err.write("dropped %d row(s) on the do-not-contact list\n" % blocked)
    return dedupe(leads)


# ---------------------------------------------------------------- io

def read_jsonl(path):
    rows = []
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError as e:
                sys.stderr.write("skip line %d: %s\n" % (n, e))
    return rows


def write_jsonl(rows, path=None):
    data = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    if path:
        with open(path, "w", encoding="utf-8") as f:
            f.write(data)
    else:
        sys.stdout.write(data)


# ---------------------------------------------------------------- enrichment

def _split_name(name):
    parts = (name or "").strip().split()
    if len(parts) < 2:
        return None, None
    return parts[0], " ".join(parts[1:])


def _is_linkedin_profile(u):
    return bool(u) and "linkedin.com/in/" in u.lower()


def webhook_status(want_phone, env=None):
    """('on', host) when phone reveal can run; ('off', reason) otherwise. The URL itself is never printed."""
    if not want_phone:
        return "off", "not asked"
    env = os.environ if env is None else env
    hook = env.get("APOLLO_WEBHOOK_URL", "")
    if not hook:
        return "off", "APOLLO_WEBHOOK_URL is not set"
    if not hook.lower().startswith("https://"):
        return "off", "APOLLO_WEBHOOK_URL is not https"
    return "on", _host(hook)


def plan_enrichment(leads, cap, personal_emails=False, want_phone=False, min_score=60, sup=None):
    """Decide which leads go to Apollo and the params for each. Pure: no key, no network.
    Only buyers at or above min_score, inside the window and not on the do-not-contact list."""
    cap = min(max(0, int(cap)), HARD_CAP)
    planned, skipped = [], []
    ranked = sorted(enumerate(leads), key=lambda t: -_score(t[1]))
    for idx, lead in ranked:
        if (lead.get("intent") or "").lower() != "buyer":
            skipped.append((idx, "not a buyer"))
            continue
        if _score(lead) < min_score:
            skipped.append((idx, "below min score"))
            continue
        if lead.get("in_window") is False:
            skipped.append((idx, "outside the date window"))
            continue
        if lead.get("location_match") is False:
            skipped.append((idx, "location does not match"))
            continue
        if suppressed(lead, sup):
            skipped.append((idx, "on the do-not-contact list"))
            continue
        has_email = bool(lead.get("emails"))
        has_phone = bool(lead.get("phones"))
        if has_email and has_phone:
            skipped.append((idx, "post already has email and phone"))
            continue
        if has_email and not want_phone:
            skipped.append((idx, "post already has email"))
            continue
        params = {}
        if _is_linkedin_profile(lead.get("profile_url")) and lead.get("profile_url_source") != "slug":
            params["linkedin_url"] = normalize_url(lead["profile_url"])
        else:
            first, last = _split_name(lead.get("name"))
            org = (lead.get("company") or "").strip()
            if not (first and last and org):
                skipped.append((idx, "no LinkedIn profile URL read from the page and no full name + company"))
                continue
            params.update({"first_name": first, "last_name": last, "organization_name": org})
        params["reveal_personal_emails"] = bool(personal_emails)
        if want_phone:
            params["reveal_phone_number"] = True
            params["webhook_url"] = "$APOLLO_WEBHOOK_URL"
        if len(planned) >= cap:
            skipped.append((idx, "over the credit cap"))
            continue
        planned.append((idx, params))
    return planned, skipped


def _apply_match(lead, person):
    lead = dict(lead)
    if not person:
        lead["apollo"] = "no match"
        return lead
    lead["apollo"] = "matched"
    lead["apollo_email"] = person.get("email") or ""
    lead["apollo_email_status"] = person.get("email_status") or ""
    lead["apollo_title"] = person.get("title") or ""
    lead["apollo_linkedin"] = person.get("linkedin_url") or ""
    org = person.get("organization") or {}
    lead["apollo_org"] = org.get("name") or ""
    lead["apollo_org_website"] = org.get("website_url") or ""
    pp = org.get("primary_phone") or {}
    lead["apollo_org_phone"] = (pp.get("sanitized_number") or pp.get("number") or org.get("phone") or "")
    if not lead.get("company") and lead["apollo_org"]:
        lead["company"] = lead["apollo_org"]
    return lead


def _query_url(params, hook=None):
    p = dict(params)
    if "webhook_url" in p:
        p["webhook_url"] = hook if hook is not None else p["webhook_url"]
    q = urllib.parse.urlencode([(k, str(v).lower() if isinstance(v, bool) else v) for k, v in p.items()])
    return APOLLO_MATCH_URL + "?" + q


def run_enrich(leads, cap, dry_run=True, confirm_credits=None, personal_emails=False, want_phone=False,
               out=None, err=None, opener=None, pause=1.0, min_score=60, sup=None, env=None):
    out = out or sys.stdout
    err = err or sys.stderr
    env = os.environ if env is None else env
    asked_cap = cap
    cap = min(max(0, int(cap)), HARD_CAP)
    phone_state, phone_info = webhook_status(want_phone, env)
    phone_on = phone_state == "on"
    planned, skipped = plan_enrichment(leads, cap, personal_emails, phone_on, min_score, sup)
    n = len(planned)
    per = 1 + (PHONE_CREDITS if phone_on else 0)
    credits_max = n * per
    notes = []
    if asked_cap != cap:
        notes.append("cap clamped from %s to %d (hard cap %d, cannot be raised)" % (asked_cap, cap, HARD_CAP))
    if want_phone and not phone_on:
        notes.append("phone reveal off: %s (needs your own https webhook)" % phone_info)
    cost = ("Apollo cost: up to %d credit(s) from YOUR Apollo account for %d lead(s): 1 per match%s. "
            "Personal emails: %s. Phone reveal: %s. Cap: %d (hard cap %d). Skipped: %d. "
            "Uses the key in YOUR environment; never someone else's key."
            % (credits_max, n, " + %d per mobile found" % PHONE_CREDITS if phone_on else "",
               "on" if personal_emails else "off",
               ("on, webhook host %s" % phone_info) if phone_on else "off", cap, HARD_CAP, len(skipped)))
    if notes:
        cost += " Note: " + "; ".join(notes) + "."
    if dry_run:
        plan = {
            "dry_run": True,
            "credits_planned": credits_max,
            "leads_planned": n,
            "cap": cap,
            "hard_cap": HARD_CAP,
            "cost_line": cost,
            "requests": [{"lead_index": i, "method": "POST", "url": _query_url(p), "params": p,
                          "headers": {"x-api-key": "$APOLLO_API_KEY", "Cache-Control": "no-cache"}}
                         for i, p in planned],
            "skipped": [{"lead_index": i, "reason": r} for i, r in skipped],
        }
        out.write(json.dumps(plan, indent=2, ensure_ascii=False) + "\n")
        return None, plan
    # real mode
    if n > HARD_CAP:
        err.write("Refusing: %d leads is over the hard cap %d.\n" % (n, HARD_CAP))
        return None, {"error": "hard cap"}
    if confirm_credits is None or int(confirm_credits) != credits_max:
        err.write(cost + "\nRefusing: pass --confirm-credits %d after the user says yes to %d credit(s).\n"
                  % (credits_max, credits_max))
        return None, {"error": "confirm", "credits_planned": credits_max}
    if n == 0:
        err.write("Nothing to enrich.\n")
        return list(leads), {"credits_used": 0}
    if env.get(OWN_KEY_FLAG, "") != "1":
        err.write("Refusing: set %s=1 in your own shell to confirm APOLLO_API_KEY is your own key, "
                  "not someone else's key.\n" % OWN_KEY_FLAG)
        return None, {"error": "own key"}
    key = env.get("APOLLO_API_KEY", "")
    if not key:
        err.write("APOLLO_API_KEY is not set. Set your own Apollo key in your environment; never paste it in chat.\n")
        return None, {"error": "no key"}
    hook = env.get("APOLLO_WEBHOOK_URL", "") if phone_on else None
    opener = opener or urllib.request.urlopen
    result = list(leads)
    used = 0
    for i, params in planned:
        req = urllib.request.Request(_query_url(params, hook), data=b"", method="POST",
                                     headers={"Cache-Control": "no-cache", "Accept": "application/json",
                                              "x-api-key": key})
        try:
            with opener(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8") or "{}")
            used += 1
            result[i] = _apply_match(result[i], data.get("person"))
        except urllib.error.HTTPError as e:
            err.write("Apollo HTTP %s on lead %d.\n" % (e.code, i))
            if e.code in (401, 403, 429):
                err.write("Stopping: key refused or rate limited.\n")
                break
            result[i] = dict(result[i], apollo="error %s" % e.code)
        except (urllib.error.URLError, ValueError, OSError) as e:
            err.write("Apollo call failed on lead %d: %s\n" % (i, e.__class__.__name__))
            result[i] = dict(result[i], apollo="error")
        time.sleep(pause)
    err.write("Apollo calls made: %d of %d planned (up to %d credits).\n" % (used, n, used * per))
    return result, {"calls": used, "credits_used_max": used * per}


# ---------------------------------------------------------------- export

CSV_COLS = ["score", "platform", "name", "headline", "company", "profile_url", "post_url", "post_date", "in_window",
            "location", "location_match", "need", "budget", "emails", "phones", "whatsapp", "websites",
            "apollo_email", "apollo_email_status", "apollo_title", "apollo_org_phone", "evidence", "fetch", "reason",
            "post_urls", "found_on"]
SAFE_LIST_RE = re.compile(r"^\+?\d[\d ;+]*$")


def _cell(v):
    if isinstance(v, list):
        v = "; ".join(str(x) for x in v)
    if isinstance(v, bool):
        v = "yes" if v else "no"
    v = "" if v is None else str(v)
    if v[:1] in ("\t", "\r"):
        v = "'" + v
    v = v.replace("\r", " ").replace("\n", " ")
    if v[:1] in ("=", "@") or (v[:1] in ("+", "-") and not SAFE_LIST_RE.match(v)):
        v = "'" + v
    return v


def _is_buyer(lead):
    return (lead.get("intent") or "").lower() == "buyer"


def _is_profile_hint(lead):
    return (lead.get("evidence") or "").lower() in ("profile_snippet", "profile")


def select_buyers(leads, min_score=60, include_all=False, sup=None):
    rows = []
    for lead in leads:
        if suppressed(lead, sup):
            continue
        if not include_all:
            if not _is_buyer(lead) or _is_profile_hint(lead):
                continue
            if _score(lead) < min_score:
                continue
            if lead.get("in_window") is False or lead.get("location_match") is False:
                continue
        rows.append(lead)
    rows.sort(key=lambda r: -_score(r))
    return rows


def fetch_state(lead):
    """opened | blocked | snippet, from the free-text `fetch` field, else from `evidence`."""
    f = (lead.get("fetch") or "").strip().lower()
    if f:
        if f.startswith("ok") or f in ("opened", "read", "page"):
            return "opened"
        if f.startswith("http") or "blocked" in f or "title only" in f or "404" in f or "402" in f:
            return "blocked"
        return "snippet"
    ev = (lead.get("evidence") or "").lower()
    return "opened" if ev in ("read", "page", "opened") else "snippet"


def _count(items):
    d = {}
    for k in items:
        d[k] = d.get(k, 0) + 1
    return d


def _fmt(d):
    return ", ".join("%s %d" % (k, v) for k, v in sorted(d.items())) or "none"


def export(leads, csv_path, md_path, min_score=60, include_all=False, today=None, sup=None):
    rows = select_buyers(leads, min_score, include_all, sup)
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(CSV_COLS)
        for r in rows:
            w.writerow([_cell(r.get(c)) for c in CSV_COLS])
    exported_ids = set(id(r) for r in rows)
    with_email = sum(1 for r in rows if r.get("emails") or r.get("apollo_email"))
    with_phone = sum(1 for r in rows if r.get("phones"))
    intents = _count((lead.get("intent") or "unclassified").lower() for lead in leads)
    fetches = _count(fetch_state(lead) for lead in leads)
    platforms = sorted({(lead.get("platform") or "other") for lead in leads})
    plat_lines = []
    for p in platforms:
        mine = [lead for lead in leads if (lead.get("platform") or "other") == p]
        buyers = [lead for lead in mine if _is_buyer(lead)]
        plat_lines.append("  - %s: %d read, %d buyers, %d buyers in window, %d exported" % (
            p, len(mine), len(buyers), sum(1 for b in buyers if b.get("in_window") is not False),
            sum(1 for lead in mine if id(lead) in exported_ids)))
    lines = ["# Buyer-intent leads, %s" % _today(today).isoformat(), "",
             "- Rows: %d (opened %d, snippet only %d, blocked %d)." % (
                 len(leads), fetches.get("opened", 0), fetches.get("snippet", 0), fetches.get("blocked", 0)),
             "- Leads exported%s: %d." % ("" if include_all else " (buyers, score >= %d, in window, location ok)"
                                          % min_score, len(rows)),
             "- By intent: " + _fmt(intents),
             "- Out of window: %d. Date unknown: %d. Location mismatch: %d." % (
                 sum(1 for r in leads if r.get("in_window") is False),
                 sum(1 for r in leads if r.get("in_window") is None and "in_window" in r),
                 sum(1 for r in leads if r.get("location_match") is False)),
             "- With an email: %d. With a phone: %d." % (with_email, with_phone),
             "- By platform:"] + plat_lines + ["",
             "## Top 10", "",
             "| # | Score | Platform | Who | Needs | Contact | Post |", "|---|---|---|---|---|---|---|"]
    for n, r in enumerate(rows[:10], 1):
        who = (r.get("name") or "?") + (" (%s)" % r["company"] if r.get("company") else "")
        contact = ", ".join((r.get("emails") or [])[:1] + (r.get("phones") or [])[:1]) or (
            r.get("apollo_email") or "reply on the post")
        need = (r.get("need") or "").replace("|", "/")[:90]
        lines.append("| %d | %s | %s | %s | %s | %s | %s |" % (
            n, r.get("score", ""), r.get("platform", ""), who.replace("|", "/"), need, contact,
            r.get("post_url", "")))
    if not rows:
        lines.append("| - | - | - | none | - | - | - |")
    if not include_all:
        maybe = []
        for r in leads:
            if suppressed(r, sup) or r.get("in_window") is False or r.get("location_match") is False:
                continue
            intent = (r.get("intent") or "").lower()
            if intent == "buyer" and _is_profile_hint(r):
                maybe.append((r, "profile snippet: open the profile's public activity by hand"))
            elif intent == "buyer" and 40 <= _score(r) < min_score:
                maybe.append((r, "score %d" % _score(r)))
            elif intent == "subcontract" and _score(r) >= 40:
                maybe.append((r, "for a client (subcontract)"))
        if maybe:
            maybe.sort(key=lambda t: -_score(t[0]))
            lines += ["", "## Check by hand (in window, not exported)", ""]
            for r, why in maybe[:10]:
                lines.append("- %s, %s, %s: %s %s" % (_score(r), r.get("platform", ""), why,
                                                       (r.get("need") or "").replace("\n", " ")[:90],
                                                       r.get("post_url") or r.get("profile_url") or ""))
    lines += ["", "Use each contact only for one relevant reply to that person's own request. Keep the post link. "
              "Apollo-sourced contacts: one reply about this post, say where you found them, delete within 30 days "
              "if there is no reply. Add anyone who says no to %s. No bulk or automated WhatsApp to these numbers."
              % SUPPRESS_FILE, ""]
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return rows


# ---------------------------------------------------------------- cli

def _sup_for(a):
    path = a.suppress or default_suppress_path(a.inp)
    return read_suppress(path)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="bil.py", description="Buyer-intent leads helper")
    sub = ap.add_subparsers(dest="cmd")

    q = sub.add_parser("queries")
    q.add_argument("--service", required=True)
    q.add_argument("--location", default="India")
    q.add_argument("--days", type=int, default=30)
    q.add_argument("--also", default="", help="comma separated synonyms, e.g. 'website developer,web developer'")
    q.add_argument("--max", type=int, default=40, help="most queries to print (0 = all)")
    q.add_argument("--today", default=None)

    e = sub.add_parser("extract")
    e.add_argument("--in", dest="inp", required=True)
    e.add_argument("--out", default=None)
    e.add_argument("--days", type=int, default=30)
    e.add_argument("--location", default="India")
    e.add_argument("--today", default=None)
    e.add_argument("--suppress", default=None, help="do-not-contact file (default: %s next to --in)" % SUPPRESS_FILE)

    n = sub.add_parser("enrich")
    n.add_argument("--in", dest="inp", required=True)
    n.add_argument("--cap", type=int, default=25, help="leads per run; clamped to %d" % HARD_CAP)
    n.add_argument("--dry-run", action="store_true")
    n.add_argument("--confirm-credits", type=int, default=None)
    n.add_argument("--personal-emails", action="store_true")
    n.add_argument("--phone", action="store_true", help="mobile reveal (needs your own https APOLLO_WEBHOOK_URL)")
    n.add_argument("--min-score", type=int, default=60)
    n.add_argument("--out", default=None)
    n.add_argument("--suppress", default=None)

    x = sub.add_parser("export")
    x.add_argument("--in", dest="inp", required=True)
    x.add_argument("--csv", required=True)
    x.add_argument("--md", required=True)
    x.add_argument("--min-score", type=int, default=60)
    x.add_argument("--all", action="store_true")
    x.add_argument("--today", default=None)
    x.add_argument("--suppress", default=None)

    a = ap.parse_args(argv)
    if a.cmd == "queries":
        also = [s for s in a.also.split(",") if s.strip()]
        print(json.dumps(build_queries(a.service, a.location, a.days, also, a.today, a.max), indent=2,
                         ensure_ascii=False))
        return 0
    if a.cmd == "extract":
        leads = extract_all(read_jsonl(a.inp), a.days, a.location, a.today, _sup_for(a))
        write_jsonl(leads, a.out)
        sys.stderr.write("leads after dedupe: %d\n" % len(leads))
        return 0
    if a.cmd == "enrich":
        leads = read_jsonl(a.inp)
        result, info = run_enrich(leads, a.cap, dry_run=a.dry_run, confirm_credits=a.confirm_credits,
                                  personal_emails=a.personal_emails, want_phone=a.phone,
                                  min_score=a.min_score, sup=_sup_for(a))
        if a.dry_run:
            return 0
        if result is None:
            return 2
        write_jsonl(result, a.out)
        return 0
    if a.cmd == "export":
        rows = export(read_jsonl(a.inp), a.csv, a.md, a.min_score, a.all, a.today, _sup_for(a))
        sys.stderr.write("exported %d lead(s)\n" % len(rows))
        return 0
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
