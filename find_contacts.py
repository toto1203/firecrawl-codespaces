#!/usr/bin/env python3
"""Find the emails and phone numbers published on business websites.

Talks to the self-hosted Firecrawl started by setup.sh. For each site it reads
the home page, then the few internal pages most likely to carry contact
details (contact, legal notice, agency, team), and writes one CSV row per
email or phone number found.

    python3 find_contacts.py https://www.agence-exemple.fr
    python3 find_contacts.py --file sites.txt --output contacts.csv

Only the standard library is used, so it runs anywhere python3 does: inside the
Codespace, or on your own machine through the forwarded port.

Emails are labelled "generic" (contact@, agence@...) or "personal" (anything
else, usually a named person). Personal addresses are personal data under the
GDPR even when published: use --generic-only if you have no legal basis to
collect them.
"""

import argparse
import csv
import json
import re
import sys
import time
import http.client
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser

DEFAULT_API = "http://localhost:3663"
USER_AGENT = "find-contacts/1.0"

# Path fragments of the pages worth reading after the home page, best first.
CONTACT_HINTS = (
    "contact",
    "mentions-legales",
    "mentions_legales",
    "mentionslegales",
    "legal",
    "agence",
    "equipe",
    "team",
    "qui-sommes-nous",
    "a-propos",
    "about",
    "honoraires",
)

GENERIC_LOCAL_PARTS = (
    "contact", "info", "infos", "information", "agence", "agency", "accueil",
    "bonjour", "hello", "bienvenue", "location", "locations", "gestion",
    "vente", "ventes", "transaction", "transactions", "syndic", "commercial",
    "direction", "immobilier", "immo", "administration", "admin", "secretariat",
    "compta", "comptabilite", "rh", "recrutement", "service", "services",
    "sav", "support", "office", "mail", "courrier", "dpo", "rgpd", "privacy",
    "webmaster", "communication", "marketing", "presse", "team", "equipe",
)

# Placeholders and tracking addresses that are never a real contact.
JUNK_EMAIL_DOMAINS = (
    "example.com", "example.org", "example.fr", "exemple.fr", "exemple.com",
    "domain.com", "domaine.fr", "domaine.com", "email.com", "sentry.io",
    "wixpress.com", "sentry-next.wixpress.com",
)
JUNK_EMAIL_LOCALS = ("votre", "nom", "name", "email", "exemple", "example", "prenom.nom")
ASSET_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".css", ".js")

EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9][A-Za-z0-9._%+-]{0,63}@"
    r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}(?![A-Za-z0-9-])"
)
# French numbers: 01 23 45 67 89, 01.23.45.67.89, 0123456789, +33 1 23 45 67 89,
# +33 (0)1 23 45 67 89, 0033 1 23 45 67 89.
# The four pairs must share one separator, so dates and times such as
# "03.02.2024 14.30" are not read as a number.
FR_PHONE_RE = re.compile(
    r"(?<![\w+.,/\-])(?:(?:\+|00)33[ .\-]?(?:\(0\)[ .\-]?)?|0)[1-9]"
    r"([ .\-]?)\d{2}(?:\1\d{2}){3}(?![\w]|[.,]\d)"
)
# National prefixes of French overseas numbers and their own country codes.
OVERSEAS_CODES = {
    "262": "262", "263": "262", "269": "262", "692": "262", "693": "262", "639": "262",
    "590": "590", "690": "590", "691": "590",
    "594": "594", "694": "594",
    "596": "596", "696": "596", "697": "596",
}
URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)


def normalize_site(raw):
    raw = raw.strip()
    if not raw or raw.startswith("#"):
        return None
    if "://" not in raw:
        raw = "https://" + raw
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    try:
        host = parts.hostname or ""
    except ValueError:
        return None
    if not re.fullmatch(r"(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,24}", host):
        return None
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path or "/", parts.query, ""))


def host_key(url):
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def scrape(api, url, timeout):
    """Return Firecrawl's document for one page, or raise RuntimeError."""
    body = json.dumps(
        {
            "url": url,
            "formats": ["markdown", "links", "emails", "phoneNumbers"],
            # Contact details usually sit in the header or footer.
            "onlyMainContent": False,
            "timeout": timeout * 1000,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        api.rstrip("/") + "/v2/scrape",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout + 15) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:200]
        raise RuntimeError("Firecrawl answered HTTP %s: %s" % (error.code, detail))
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as error:
        raise RuntimeError("could not reach Firecrawl at %s: %s" % (api, error))
    if not isinstance(payload, dict) or not payload.get("success") or not isinstance(payload.get("data"), dict):
        detail = payload.get("error", payload) if isinstance(payload, dict) else payload
        raise RuntimeError("scrape failed: %s" % str(detail)[:200])
    document = payload["data"]
    metadata = document.get("metadata") if isinstance(document.get("metadata"), dict) else {}
    status = metadata.get("statusCode")
    if isinstance(status, int) and status >= 400:
        raise RuntimeError("the site answered HTTP %s" % status)
    return document


def clean_email(value):
    email = urllib.parse.unquote(value).strip().strip(".,;:<>()[]\"'").lower()
    if email.startswith("mailto:"):
        email = email[7:]
    email = email.split("?", 1)[0]
    if not EMAIL_RE.fullmatch(email):
        return None
    local, domain = email.rsplit("@", 1)
    if email.endswith(ASSET_SUFFIXES) or domain in JUNK_EMAIL_DOMAINS or local in JUNK_EMAIL_LOCALS:
        return None
    # Hashed tracking identifiers such as 9f8a7b...@sentry.example.
    if len(local) >= 24 and re.fullmatch(r"[0-9a-f]+", local):
        return None
    return email


def email_kind(email):
    """"generic" only when every word of the local part is a known generic one.

    agence.lyon@ or commercial.dupont@ cannot be told apart from a named
    person, so they are "personal": --generic-only must not let names through.
    """
    local = email.split("@", 1)[0]
    words = [word for word in re.split(r"[._+\-\d]+", local) if word]
    return "generic" if words and all(word in GENERIC_LOCAL_PARTS for word in words) else "personal"


def clean_phone(value):
    """Normalise to +33XXXXXXXXX for French numbers, +digits otherwise."""
    text = urllib.parse.unquote(value).strip()
    if text.lower().startswith("tel:"):
        text = text[4:]
    text = text.replace("(0)", "")
    digits = re.sub(r"\D", "", text)
    if text.lstrip().startswith("+"):
        number = "+" + digits
    elif digits.startswith("00"):
        number = "+" + digits[2:]
    elif len(digits) == 10 and digits.startswith("0"):
        number = "+" + OVERSEAS_CODES.get(digits[1:4], "33") + digits[1:]
    else:
        return None
    if number.startswith("+330") and len(number) == 13:
        number = "+33" + number[4:]  # "+33 01 23 45 67 89"
    if number.startswith("+33"):
        return number if re.fullmatch(r"\+33[1-9]\d{8}", number) else None
    return number if re.fullmatch(r"\+[1-9]\d{7,14}", number) else None


def extract(document):
    """Return (emails, phones) found in one scraped page, deduplicated."""
    markdown = document.get("markdown")
    markdown = markdown if isinstance(markdown, str) else ""
    # Non-breaking and thin spaces between digit pairs, then runs of spaces.
    markdown = re.sub(r"[\u00a0\u2009\u202f\t ]+", " ", markdown)
    markdown = markdown.replace("\\_", "_").replace("\\.", ".").replace("\\-", "-")
    links = [link for link in (document.get("links") or []) if isinstance(link, str)]

    emails, phones = [], []

    def add(bucket, value):
        if value and value not in bucket:
            bucket.append(value)

    for value in document.get("emails") or []:
        add(emails, clean_email(str(value)))
    for link in links:
        if link.lower().startswith("mailto:"):
            add(emails, clean_email(link))
        elif link.lower().startswith("tel:"):
            add(phones, clean_phone(link))
    for match in EMAIL_RE.findall(markdown):
        add(emails, clean_email(match))

    for value in document.get("phoneNumbers") or []:
        add(phones, clean_phone(str(value)))
    for link in re.findall(r"tel:[+\d().\-%]+", markdown, re.IGNORECASE):
        add(phones, clean_phone(link))
    # Drop URLs first: listing references and tracking ids look like numbers.
    for match in FR_PHONE_RE.finditer(URL_RE.sub(" ", markdown)):
        add(phones, clean_phone(match.group(0)))
    return emails, phones


def pick_contact_pages(home_url, links, limit):
    """Internal links most likely to hold contact details, best first."""
    site = host_key(home_url)

    def page_key(url):
        # Same page whatever the scheme, "www.", letter case, query or anchor.
        return urllib.parse.urlsplit(url).path.lower().rstrip("/")

    scored, seen = [], {page_key(home_url)}
    for link in links:
        if not isinstance(link, str) or not link.lower().startswith(("http://", "https://")):
            continue
        link = urllib.parse.urldefrag(link)[0]
        if host_key(link) != site or page_key(link) in seen:
            continue
        path = urllib.parse.urlsplit(link).path.lower()
        if path.endswith((".pdf", ".jpg", ".jpeg", ".png", ".zip", ".doc", ".docx")):
            continue
        segments = [segment for segment in path.split("/") if segment]
        # Deep paths and numeric ids are listings ("/annonces/vente-contact-123").
        if len(segments) > 2 or re.search(r"\d{3,}", path):
            continue
        for rank, hint in enumerate(CONTACT_HINTS):
            if hint in segments[-1]:
                seen.add(page_key(link))
                # Prefer the best hint, then the shortest (least specific) path.
                scored.append((rank, len(path), link))
                break
    return [link for _, _, link in sorted(scored)[:limit]]


class Robots:
    """Per-site robots.txt check. A site whose robots.txt cannot be read is allowed."""

    def __init__(self, enabled):
        self.enabled = enabled
        self.cache = {}

    def allowed(self, url):
        if not self.enabled:
            return True
        parts = urllib.parse.urlsplit(url)
        origin = "%s://%s" % (parts.scheme, parts.netloc)
        if origin not in self.cache:
            parser = urllib.robotparser.RobotFileParser()
            try:
                request = urllib.request.Request(origin + "/robots.txt", headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(request, timeout=10) as response:
                    parser.parse(response.read().decode("utf-8-sig", "replace").splitlines())
            except (urllib.error.URLError, OSError, ValueError):
                parser = None
            self.cache[origin] = parser
        parser = self.cache[origin]
        return True if parser is None else parser.can_fetch(USER_AGENT, url)


def process_site(site, args, robots, log):
    """Return (CSV rows, number of pages read) for one site."""
    rows, seen, pages_read = [], set(), 0

    def read(url):
        nonlocal pages_read
        if not robots.allowed(url):
            log("  skipped (robots.txt disallows it): %s" % url)
            return None
        try:
            document = scrape(args.api, url, args.timeout)
        except RuntimeError as error:
            log("  failed: %s (%s)" % (url, error))
            return None
        pages_read += 1
        emails, phones = extract(document)
        for email in emails:
            kind = email_kind(email)
            if args.generic_only and kind != "generic":
                continue
            if ("email", email) not in seen:
                seen.add(("email", email))
                rows.append([site, "email", email, kind, url])
        for phone in phones:
            if ("phone", phone) not in seen:
                seen.add(("phone", phone))
                rows.append([site, "phone", phone, "", url])
        return document

    log("%s" % site)
    home = read(site)
    if home is not None and args.max_pages > 1:
        # Follow a redirect to another domain (old domain, "www." variant).
        metadata = home.get("metadata") if isinstance(home.get("metadata"), dict) else {}
        landed = metadata.get("url") if isinstance(metadata.get("url"), str) else site
        links = home.get("links") if isinstance(home.get("links"), list) else []
        for url in pick_contact_pages(landed, links, args.max_pages - 1):
            time.sleep(args.delay)
            read(url)
    log("  %d email(s), %d phone number(s)" % (
        sum(1 for row in rows if row[1] == "email"),
        sum(1 for row in rows if row[1] == "phone"),
    ))
    return rows, pages_read


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Find emails and phone numbers on business websites with a self-hosted Firecrawl."
    )
    parser.add_argument("sites", nargs="*", help="site URLs, e.g. https://www.agence-exemple.fr")
    parser.add_argument("--file", help="text file with one site URL per line (# starts a comment)")
    parser.add_argument("--api", default=DEFAULT_API, help="Firecrawl base URL (default: %(default)s)")
    parser.add_argument("--output", help="CSV file to write (default: print to the terminal)")
    parser.add_argument("--max-pages", type=int, default=4, help="pages read per site, home page included (default: %(default)s)")
    parser.add_argument("--delay", type=float, default=2.0, help="seconds between two pages (default: %(default)s)")
    parser.add_argument("--timeout", type=int, default=60, help="seconds allowed per page (default: %(default)s)")
    parser.add_argument("--generic-only", action="store_true", help="keep only generic emails (contact@, agence@...), drop named people")
    parser.add_argument("--ignore-robots", action="store_true", help="read pages even when the site's robots.txt disallows them")
    args = parser.parse_args(argv)

    raw_sites = list(args.sites)
    if args.file:
        # utf-8-sig: files saved by Windows Notepad start with a byte-order mark.
        with open(args.file, encoding="utf-8-sig") as handle:
            raw_sites.extend(line.split(" #", 1)[0] for line in handle.read().splitlines())
    sites = []
    for raw in raw_sites:
        site = normalize_site(raw)
        if site is None:
            if raw.strip() and not raw.strip().startswith("#"):
                print("Ignored, not a site URL: %s" % raw.strip(), file=sys.stderr)
        elif site not in sites:
            sites.append(site)
    if not sites:
        parser.error("give at least one site URL, or --file")
    if args.max_pages < 1:
        parser.error("--max-pages must be at least 1")
    if args.delay < 0 or args.timeout < 1:
        parser.error("--delay cannot be negative and --timeout must be at least 1")

    def log(message):
        print(message, file=sys.stderr, flush=True)

    robots = Robots(not args.ignore_robots)
    out = open(args.output, "w", newline="", encoding="utf-8") if args.output else sys.stdout
    total = pages = 0
    try:
        writer = csv.writer(out)
        writer.writerow(["site", "type", "value", "kind", "source_url"])
        for index, site in enumerate(sites):
            if index:
                time.sleep(args.delay)
            rows, pages_read = process_site(site, args, robots, log)
            writer.writerows(rows)
            out.flush()
            total += len(rows)
            pages += pages_read
    finally:
        if args.output:
            out.close()
    log("Done: %d contact(s) from %d site(s)%s." % (
        total, len(sites), " written to " + args.output if args.output else ""
    ))
    if not pages:
        log("No page could be read. Is Firecrawl running at %s?" % args.api)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
