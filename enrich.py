#!/usr/bin/env python3
"""Enrichit un CSV d'agences (separateur ;) avec les emails et telephones
publies sur leurs propres sites, via le Firecrawl local.

  python3 enrich.py agences.csv --limit 10   # essai
  python3 enrich.py agences.csv              # liste complete (reprend ou elle en etait)

Aucun email n'est devine : seules les valeurs lues sur les pages sont ecrites.
"""
import argparse
import csv
import html
import http.client
import json
import re
import time
import urllib.error
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

PATHS = ["/mentions_legales/", "/"]
SHARED_FROM = 4  # vu chez au moins 4 agences : siege, hebergeur, mediateur, groupe...
EMAIL = re.compile(r"[a-z0-9][a-z0-9._%+-]*@(?:[a-z0-9-]+\.)+[a-z]{2,}", re.I)
PHONE = re.compile(r"(?<!\d)(?<!\d\.)(?:(?:\+|00)33[\s.\-]*(?:\(0\)[\s.\-]*)?|0)[1-79](?:[\s.\-]*\d{2}){4}(?![\d])")
IGNORED = re.compile(r"\.(?:png|jpe?g|webp|gif|svg|css|js)$|@(?:domaine|example|exemple|sentry)\.|^exemple@", re.I)
HEAD_OFFICE = re.compile(r"^(?:dpo|rgpd)@|@century21france\.", re.I)
FREEMAIL = re.compile(r"@(?:gmail|orange|wanadoo|outlook|hotmail|yahoo|free|sfr|laposte|live|icloud)\.", re.I)
HOST_PHONE = "01 55 95 45 00"  # Naxos, hebergeur cite dans les mentions legales du reseau
EMAIL_IMAGE = re.compile(r'Adresse mail\s*</strong>\s*:?\s*<img[^>]*?src="([^"]+)"', re.I)
GENERIC = re.compile(r"agence|contact|info|accueil|location|gestion|syndic|vente|transaction|immo|century|c21|"
                     r"commercial|direction|secretariat|compta|service|locatif|bonjour|hello|dpo|rgpd", re.I)
NEW = ["emails_complementaires", "emails_nominatifs", "telephones_complementaires",
       "contacts_tiers", "email_en_image", "source_contact", "statut_enrichissement"]


def belongs(email, site):
    """Vrai si le domaine de l'email se rattache a l'agence, et non a un tiers."""
    name = email.split("@")[1].rsplit(".", 1)[0]
    words = [w for w in re.split(r"[^a-z0-9]+", name) if len(w) > 3]
    host = urlparse(site).netloc.lower()
    return bool(FREEMAIL.search(email) or re.search(r"century-?21|c21", name) or any(w in host for w in words))


def phone(value):
    digits = re.sub(r"\D", "", value.replace("(0)", ""))
    digits = re.sub(r"^(?:0033|33)", "0", digits)
    return " ".join(re.findall("..", digits)) if len(digits) == 10 else ""


def decode_cf(code):
    raw = bytes.fromhex(code)
    return bytes(b ^ raw[0] for b in raw[1:]).decode("utf-8", "replace")


def extract(page):
    page = html.unescape(page)
    hidden = re.findall(r'(?:email-protection#|data-cfemail=")((?:[0-9a-f]{2})+)', page)
    links = [unquote(m) for m in re.findall(r'(?:mailto|tel):([^"\'?<>]+)', page, re.I)]
    text = re.sub(r"(?s)<(script|style)\b.*?</\1>", " ", page)
    text = re.sub(r"<(?![^<>\s]+@)[^>]+>", " ", text)
    blob = "\n".join([text, *links, *map(decode_cf, hidden)])
    emails = {e.lower().rstrip(".") for e in EMAIL.findall(blob)}
    return ({e for e in emails if not IGNORED.search(e)},
            {p for p in (phone(m.group()) for m in PHONE.finditer(blob)) if p})


def scrape(api, url):
    body = json.dumps({"url": url, "formats": ["html"], "onlyMainContent": False, "timeout": 45000}).encode()
    error = ""
    for attempt in range(2):
        try:
            request = urllib.request.Request(f"{api}/v1/scrape", body, {"Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=90) as response:
                answer = json.load(response)
            if not answer.get("success"):
                raise ValueError(answer.get("error") or "echec Firecrawl")
            data = answer["data"]
            status = (data.get("metadata") or {}).get("statusCode") or 200
            if status >= 400:
                return None, f"HTTP {status}"
            return data.get("html") or "", ""
        except urllib.error.HTTPError as exc:
            error = f"Firecrawl {exc.code}"
        except (OSError, http.client.HTTPException, ValueError, KeyError) as exc:
            error = str(exc)
        time.sleep(3 * (attempt + 1))
    return None, error[:150]


def visit(api, site):
    """Lit les mentions legales et l'accueil du site."""
    found, errors = {"emails": {}, "phones": {}, "images": [], "pages": 0, "retry": False}, []
    for path in PATHS:
        url = site.rstrip("/") + path
        page, error = scrape(api, url)
        time.sleep(1)
        if page is None:
            errors.append(f"{path} {error}")
            found["retry"] = found["retry"] or error not in ("HTTP 404", "HTTP 410")
            continue
        found["pages"] += 1
        emails, phones = extract(page)
        for source in EMAIL_IMAGE.findall(page):
            link = urljoin(url, html.unescape(source))
            if link not in found["images"]:
                found["images"].append(link)
        for value in emails:
            found["emails"].setdefault(value, url)
        for value in phones:
            found["phones"].setdefault(value, url)
    found["error"] = " ; ".join(errors)
    return found


def enrich(row, result, shared):
    out = dict(row, **dict.fromkeys(NEW, ""))
    if not result:
        out["statut_enrichissement"] = "non traite" if row["site_web"] else "pas de site web"
        return out
    known = phone(row["telephone"])
    shared = shared | {HOST_PHONE}
    out["email_en_image"] = ", ".join(result["images"])
    shared = shared | {e for e in result["emails"] if not belongs(e, row["site_web"])}
    emails = sorted(e for e in result["emails"] if e not in shared)
    phones = sorted(p for p in result["phones"] if p not in shared and p != known)
    generic = [e for e in emails if GENERIC.search(e.split("@")[0]) or not re.match(r"[a-z-]+[._][a-z-]+@", e)]
    if not out["email"] and generic:
        out["email"] = generic[0]
    out["emails_complementaires"] = ", ".join(e for e in generic if e != out["email"])
    out["emails_nominatifs"] = ", ".join(e for e in emails if e not in generic)
    out["telephones_complementaires"] = ", ".join(phones)
    out["contacts_tiers"] = ", ".join(sorted(
        v for v in [*result["emails"], *result["phones"]] if v in shared and v != known))
    sources = {**result["emails"], **result["phones"]}
    out["source_contact"] = ", ".join(sorted({sources[v] for v in emails + phones}))
    if result["images"] and not emails:
        out["statut_enrichissement"] = "email publie en image"
    elif emails or phones:
        out["statut_enrichissement"] = "contact trouve"
    elif result["pages"] and result["retry"]:
        out["statut_enrichissement"] = "lecture partielle, a relancer : " + result["error"]
    elif result["pages"]:
        out["statut_enrichissement"] = "aucun contact propre publie"
    else:
        out["statut_enrichissement"] = "erreur : " + result["error"]
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("csv", type=Path)
    parser.add_argument("--limit", type=int, help="nombre de lignes a traiter")
    parser.add_argument("--api", default="http://localhost:3663")
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()

    with args.csv.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle, delimiter=";"))
    if not rows or not {"site_web", "telephone", "email"} <= rows[0].keys():
        parser.error("CSV vide ou colonnes site_web, telephone, email absentes (separateur attendu : ;)")

    cache_path = args.csv.with_suffix(".cache.json")
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    sites = dict.fromkeys(r["site_web"] for r in rows[:args.limit] if r["site_web"])
    todo = [s for s in sites if cache.get(s, {"retry": True})["retry"]]
    print(f"{len(sites)} sites, {len(todo)} a lire", flush=True)

    with ThreadPoolExecutor(args.workers) as pool:
        jobs = {pool.submit(visit, args.api, site): site for site in todo}
        for number, job in enumerate(as_completed(jobs), 1):
            site, result = jobs[job], job.result()
            old = cache.get(site)
            if old:  # une relance ratee n'efface pas ce qui a deja ete lu
                for kind in ("emails", "phones"):
                    result[kind] = {**old[kind], **result[kind]}
                result["images"] = result["images"] or old["images"]
                result["pages"] = max(old["pages"], result["pages"])
            cache[site] = result
            temporary = cache_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(cache, ensure_ascii=False))
            temporary.replace(cache_path)
            print(f"[{number}/{len(todo)}] {site} : {len(result['emails'])} email(s), "
                  f"{len(result['phones'])} tel. {result['error']}", flush=True)

    seen = defaultdict(set)
    for site, result in cache.items():
        for value in [*result["emails"], *result["phones"]]:
            seen[value].add(site)
    shared = {value for value, where in seen.items() if len(where) >= SHARED_FROM or HEAD_OFFICE.search(value)}

    output = args.csv.with_name(args.csv.stem + "-enrichi.csv")
    done = [enrich(r, cache.get(r["site_web"]), shared) for r in rows]
    with output.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, [*rows[0], *(c for c in NEW if c not in rows[0])], delimiter=";")
        writer.writeheader()
        writer.writerows(done)

    treated = [r for r in done if r["statut_enrichissement"] not in ("non traite", "pas de site web")]
    print(f"\nLignes traitees : {len(treated)}")
    print("Avec email :", sum(bool(r["email"] or r["emails_nominatifs"]) for r in treated))
    print("Avec email publie en image :", sum(bool(r["email_en_image"]) for r in treated))
    print("Avec telephone complementaire :", sum(bool(r["telephones_complementaires"]) for r in treated))
    print("En erreur :", sum(r["statut_enrichissement"].startswith("erreur") for r in treated))
    print("Fichier :", output)


if __name__ == "__main__":
    main()
