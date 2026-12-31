#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "calendar.json"
BASE = "https://www.ffta.fr/competitions"

# Le filtre dep[] de la FFTA utilise un identifiant interne.
DEPARTMENT_FILTERS = {
    "11": "11",  # Aude
    "12": "12",  # Aveyron
    "13": "13",  # Bouches-du-Rhône
    "30": "31",  # Gard
    "31": "32",  # Haute-Garonne
    "32": "33",  # Gers
    "34": "35",  # Hérault
    "66": "67",  # Pyrénées-Orientales
    "84": "85",  # Vaucluse
}

# Périmètre utile au club.
# "tae" n'est utilisé que pour un concours explicitement mixte TAEN + TAEI.
ALLOWED = {"18m", "tae", "taei", "taen", "nature", "3d"}
# "fr" est un périmètre de calendrier, pas un département de résidence.
NATIONAL_SCOPE = "fr"
NATIONAL_DISCIPLINES = ALLOWED | {"campagne", "beursault", "para", "run", "autre"}

HEADERS = {
    "User-Agent": "ArchersAgathoisCalendarCollector/1.5 (+https://github.com/LoycD/archers-agathois-data)",
    "Accept-Language": "fr-FR,fr;q=0.9",
}
REQUEST_DELAY = 0.20

# Le site FFTA peut répondre ponctuellement 503/502/429.
# Réessayer les seuls GET évite un échec sur une indisponibilité passagère.
SESSION = requests.Session()
SESSION.headers.update(HEADERS)
SESSION.mount(
    "https://",
    HTTPAdapter(max_retries=Retry(
        total=3,
        backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods={"GET"},
    )),
)


def norm(v: str) -> str:
    v = unicodedata.normalize("NFKD", v or "")
    v = "".join(c for c in v if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", v).strip()


def get(url: str, timeout: int = 30):
    r = SESSION.get(url, timeout=timeout, allow_redirects=True)
    r.raise_for_status()
    return r


def iso_date(fr: str, year: int | None = None):
    months = {
        "janvier": 1, "fevrier": 2, "mars": 3, "avril": 4,
        "mai": 5, "juin": 6, "juillet": 7, "aout": 8,
        "septembre": 9, "octobre": 10, "novembre": 11, "decembre": 12,
    }
    s = norm(fr).lower()
    m = re.search(r"(\d{1,2})\s+([a-z]+)(?:\s+(20\d{2}))?", s)
    if not m or m.group(2) not in months:
        return None
    y = int(m.group(3)) if m.group(3) else year
    if not y:
        return None
    return date(y, months[m.group(2)], int(m.group(1))).isoformat()


def parse_date_label(label: str):
    s = norm(label)
    m = re.search(
        r"Du\s+(\d{1,2})(?:\s+([A-Za-zÀ-ÿ]+))?\s+au\s+(\d{1,2})\s+([A-Za-zÀ-ÿ]+)\s+(20\d{2})",
        s,
        re.I,
    )
    if m:
        y = int(m.group(5))
        start_month = m.group(2) or m.group(4)
        return (
            iso_date(f"{m.group(1)} {start_month} {y}"),
            iso_date(f"{m.group(3)} {m.group(4)} {y}"),
        )

    m = re.search(
        r"(?:Le|Du)\s+(\d{1,2}\s+[A-Za-zÀ-ÿ]+\s+20\d{2})",
        s,
        re.I,
    )
    if not m:
        return None, None
    d = iso_date(m.group(1))
    return d, d


def classify_card(discipline_label: str, title: str, card_text: str) -> str:
    """
    Classification stricte.

    Important : un simple mot "TAE" dans le titre ne suffit plus.
    Un concours extérieur n'est conservé que si TAEN et/ou TAEI est explicitement indiqué.
    """
    label = norm(discipline_label).lower()
    full = norm(f"{discipline_label} {title} {card_text}").lower()

    if "para" in full:
        return "autre"

    if "18m" in label or "18 m" in label or "tir a 18m" in label or "tir en salle" in label:
        return "18m"

    if "3d" in label or "tir 3d" in label:
        return "3d"

    if "nature" in label:
        return "nature"

    is_exterior = (
        "exterieur" in label
        or "tir a l'arc exterieur" in label
        or re.search(r"\btae\b", label) is not None
    )
    if not is_exterior:
        return "autre"

    has_i = bool(re.search(r"\bTAE\s*I\b|\bTAEI\b|TAE\s*INTERNATIONAL", full, re.I))
    has_n = bool(re.search(r"\bTAE\s*N\b|\bTAEN\b|TAE\s*NATIONAL", full, re.I))

    if has_i and has_n:
        return "tae"
    if has_i:
        return "taei"
    if has_n:
        return "taen"

    return "autre"


def is_france_championship(title: str) -> bool:
    """Uniquement les championnats de France, pas les tournois, sélectifs ou Coupes."""
    text = re.sub(r"[^a-z0-9]+", " ", norm(title).lower()).strip()
    match = re.search(r"\b(?:championnats?|champ|chpt|chpts|chp)\s+(?:de\s+)?france\b|^cdf\b", text)
    if not match:
        return False
    return not bool(re.search(r"\b(?:selectif|selective|qualificatif|qualificative|qualification|qualifications)\b", text[:match.start()]))


def classify_national(discipline_label: str, title: str, card_text: str) -> str:
    """Les disciplines locales restent inchangées ; les France sont tous conservés."""
    label = norm(discipline_label).lower()
    full = norm(f"{discipline_label} {title}").lower()
    if re.search(r"\bpara(?:[ -]|tir)", full):
        return "para"
    if "run archery" in full:
        return "run"
    if "beursault" in full:
        return "beursault"
    if "campagne" in full:
        return "campagne"
    discipline = classify_card(discipline_label, title, card_text)
    if discipline in ALLOWED:
        return discipline
    # Certains France TAE ne précisent pas la variante dans la carte du calendrier.
    if "exterieur" in full or re.search(r"\btae\b", full):
        return "tae"
    if "18m" in full or "18 m" in full or "tir en salle" in full:
        return "18m"
    if re.search(r"\b3d\b", full):
        return "3d"
    if "nature" in full:
        return "nature"
    return "autre"


def national_city(raw_title: str) -> str:
    # Séparer d'abord le vrai « à » de lieu (avant de supprimer les accents).
    parts = re.split(r"\s+à\s+", raw_title, flags=re.I)
    if len(parts) == 1:
        parts = re.split(r"\s+a\s+", raw_title, flags=re.I)
    if len(parts) == 1:
        return ""
    city = norm(parts[-1])
    if re.fullmatch(r"(?:a\s+)?(?:venir|definir|determiner|confirmer)|nc|non renseigne", city.lower()):
        return ""
    return city


def stable_id(detail_url, title, start_date):
    q = parse_qs(urlparse(detail_url).query)
    for key in ("id", "competition", "concours"):
        if q.get(key):
            return str(q[key][0])
    m = re.search(r"/epreuve/(\d+)", detail_url)
    if m:
        return m.group(1)
    return hashlib.sha256(
        f"{detail_url}|{title}|{start_date}".encode()
    ).hexdigest()[:20]


def page_url(start, end, ffta_dep_id, page):
    # inter=1 est le filtre FFTA « compétitions nationales et internationales ».
    # Aucune restriction géographique pour ce passage ; filtrage des titres ensuite.
    params = [] if ffta_dep_id is None else [("dep[]", ffta_dep_id)]
    params += [
        ("discipline", "All"),
        ("inter", "1" if ffta_dep_id is None else "All"),
        ("search", ""),
        ("univers", "All"),
        ("start", start.isoformat()),
        ("end", end.isoformat()),
        ("sort_by", "start"),
        ("sort_order", "ASC"),
        ("page", str(page)),
    ]
    return BASE + "?" + urlencode(params)


def mandate_links_from_node(node) -> list[str]:
    """Retourne uniquement les liens explicitement libellés Mandat."""
    links = []
    for a in node.find_all("a", href=True):
        label = " ".join([
            norm(a.get_text(" ", strip=True)),
            norm(a.get("aria-label", "")),
            norm(a.get("title", "")),
        ]).lower()
        if re.search(r"\bmandat\b", label, re.I):
            url = urljoin(BASE, a["href"])
            if url not in links:
                links.append(url)
    return links


def valid_mandate_url(url: str, timeout: int = 20) -> bool:
    """Vérifie qu'un lien de mandat répond réellement avant de le publier."""
    if not url:
        return False
    try:
        r = requests.get(
            url,
            headers=HEADERS,
            timeout=timeout,
            allow_redirects=True,
            stream=True,
        )
        try:
            if r.status_code != 200:
                return False
            content_type = (r.headers.get("Content-Type") or "").lower()
            final_path = urlparse(r.url).path.lower()
            return "pdf" in content_type or final_path.endswith(".pdf")
        finally:
            r.close()
    except requests.RequestException:
        return False


def mandate_from_detail(detail_url: str) -> str:
    """
    Fallback : ouvre uniquement la fiche de CETTE épreuve et cherche un lien
    explicitement nommé Mandat. Aucun autre document n'est accepté.
    """
    try:
        soup = BeautifulSoup(get(detail_url).text, "html.parser")
    except requests.RequestException:
        return ""

    for url in mandate_links_from_node(soup):
        if valid_mandate_url(url):
            return url
    return ""


def resolve_mandate(card, detail_url: str) -> str:
    """
    1. Teste tous les boutons Mandat présents dans la carte calendrier.
    2. Ignore les liens cassés/périmés.
    3. Si aucun n'est valide, cherche le Mandat dans la fiche Détail de la
       même épreuve.
    """
    card_links = mandate_links_from_node(card)

    for url in card_links:
        if valid_mandate_url(url):
            return url
        print(f"  [mandat] lien invalide ignoré : {url}")

    fallback = mandate_from_detail(detail_url)
    if fallback:
        print(f"  [mandat] lien récupéré depuis la fiche détail : {fallback}")
    return fallback


def nearest_card(detail_link):
    node = detail_link
    for _ in range(10):
        node = node.parent
        if node is None:
            break
        txt = norm(node.get_text(" ", strip=True))
        h2 = node.find("h2")
        if (
            h2
            and re.search(r"(?:Le|Du)\s+\d", txt, re.I)
            and len(node.find_all("h2")) == 1
        ):
            return node
    return None


def extract_cards(html, department_code, national_only=False):
    soup = BeautifulSoup(html, "html.parser")
    rows = []

    for detail_link in soup.find_all("a", href=True):
        label = norm(detail_link.get_text(" ", strip=True)).lower()
        if label not in ("detail", "détail"):
            continue

        card = nearest_card(detail_link)
        if card is None:
            continue

        h2 = card.find("h2")
        if h2 is None:
            continue

        raw_title = h2.get_text(" ", strip=True)
        title = norm(raw_title)
        national = is_france_championship(title)
        if national_only and not national:
            continue
        detail = urljoin(BASE, detail_link["href"])
        text = norm(card.get_text(" ", strip=True))
        start_date, end_date = parse_date_label(text)
        if not title or not start_date:
            continue

        strings = [norm(x) for x in card.stripped_strings if norm(x)]
        discipline_label = next(
            (
                x for x in strings
                if norm(x).lower().startswith("tir ")
                or "arc exterieur" in norm(x).lower()
                or (national and norm(x).lower().startswith(("para-tir", "para tir", "run archery")))
            ),
            "",
        )

        discipline = (
            classify_national(discipline_label, title, text) if national
            else classify_card(discipline_label, title, text)
        )
        if discipline not in (NATIONAL_DISCIPLINES if national else ALLOWED):
            continue

        mandate = resolve_mandate(card, detail)

        city = ""
        m = re.search(r"\s+à\s+(.+)$", title, re.I)
        if m:
            city = norm(m.group(1))
        if national:
            city = national_city(raw_title)

        club = ""
        for x in strings:
            if (
                x.upper() == x
                and len(x) > 4
                and x not in {
                    title.upper(), "MANDAT", "DETAIL", "DÉTAIL",
                    "MAIL", "SITE", "RESULTATS", "RÉSULTATS"
                }
                and not re.match(r"^(LE|DU)\s+\d", x)
            ):
                club = x

        status = ""
        low = norm(text).lower()
        if "annulee" in low:
            status = "cancelled"
        elif "reportee" in low:
            status = "postponed"

        rows.append({
            "ffta_id": stable_id(detail, title, start_date),
            "title": title,
            "discipline": discipline,
            "discipline_label": discipline_label,
            "start_date": start_date,
            "end_date": end_date,
            "city": city,
            "club": club,
            "department": NATIONAL_SCOPE if national else department_code,
            **({"department_name": "Championnats de France", "national_championship": True} if national else {}),
            "detail_url": detail,
            "mandate_url": mandate,
            "source_url": detail,
            "status": status,
        })

    return list({r["ffta_id"]: r for r in rows}.values())


def collect(start, end):
    all_rows = {}

    for department_code, ffta_dep_id in DEPARTMENT_FILTERS.items():
        print(
            f"\n=== Département {department_code} "
            f"(filtre FFTA {ffta_dep_id}) ==="
        )
        empty = 0

        for page in range(100):
            url = page_url(start, end, ffta_dep_id, page)
            print(f"[calendrier] page {page}")
            html = get(url).text
            # La pagination doit être contrôlée sur TOUTES les fiches FFTA,
            # et non sur les seules disciplines conservées. Une page sans
            # compétition éligible peut être suivie de concours Nature ou 3D.
            all_cards_on_page = sum(
                1
                for a in BeautifulSoup(html, "html.parser").find_all("a", href=True)
                if norm(a.get_text(" ", strip=True)).lower() in ("detail", "détail")
            )
            rows = extract_cards(html, department_code)
            print(
                f"  -> {len(rows)} compétition(s) retenue(s) "
                f"sur {all_cards_on_page} fiche(s) FFTA"
            )

            if all_cards_on_page == 0:
                empty += 1
                if empty >= 2:
                    break
            else:
                empty = 0

            for row in rows:
                all_rows[row["ffta_id"]] = row

            time.sleep(REQUEST_DELAY)

    # Un seul parcours national, en complément des neuf parcours locaux.
    # Le filtre FFTA inclut aussi l'international ; les titres sont donc filtrés
    # AVANT les appels réseau de recherche/validation du mandat.
    print("\n=== Championnats de France (toutes régions) ===")
    empty = 0
    national_cards = 0
    national_ids = set()
    seen_pages = set()
    for page in range(100):
        url = page_url(start, end, None, page)
        print(f"[national] page {page}")
        html = get(url).text
        links = tuple(
            a["href"] for a in BeautifulSoup(html, "html.parser").find_all("a", href=True)
            if norm(a.get_text(" ", strip=True)).lower() in ("detail", "détail")
        )
        national_cards += len(links)
        if links and links in seen_pages:
            # Pagination répétée : ne pas valider les mêmes mandats en boucle.
            break
        if links:
            seen_pages.add(links)
            empty = 0
        else:
            empty += 1
            if empty >= 2:
                break
        national_rows = extract_cards(html, NATIONAL_SCOPE, national_only=True)
        for row in national_rows:
            national_ids.add(row["ffta_id"])
            previous = all_rows.get(row["ffta_id"])
            if previous and not row["mandate_url"] and previous["mandate_url"]:
                row["mandate_url"] = previous["mandate_url"]
            all_rows[row["ffta_id"]] = row
        print(f"  -> {len(national_rows)} France sur {len(links)} fiches FFTA")
        time.sleep(REQUEST_DELAY)
    if not national_ids:
        # Une page vide/inaccessible ne doit pas faire disparaître les anciens
        # France au prochain remplacement du cache WordPress.
        if OUT.exists():
            previous = json.loads(OUT.read_text(encoding="utf-8"))
            if any(is_france_championship(r.get("title", "")) and (r.get("end_date") or r.get("start_date", "")) >= start.isoformat()
                   for r in previous.get("competitions", [])):
                raise RuntimeError("Le calendrier national est vide : conservation du fichier précédent.")
        print(f"  [national] Aucun championnat de France reconnu sur {national_cards} fiches FFTA.")
    print(f"  [national] {len(national_ids)} championnats de France distincts")

    rows = sorted(
        all_rows.values(),
        key=lambda r: (
            r["start_date"] or "",
            r["department"],
            r["city"],
            r["title"],
        ),
    )

    print(f"\n=== Compétitions retenues : {len(rows)} ===")
    for i, row in enumerate(rows, 1):
        print(
            f"[{i}/{len(rows)}] dep {row['department']} | "
            f"{row['discipline']} | {row['start_date']} | "
            f"{row['title']} -> "
            f"{'MANDAT' if row['mandate_url'] else 'sans mandat'}"
        )

    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days-ahead", type=int, default=365)
    ap.add_argument("--days-back", type=int, default=30)
    args = ap.parse_args()

    today = date.today()
    start = today - timedelta(days=max(0, args.days_back))
    end = today + timedelta(days=max(1, args.days_ahead))

    rows = collect(start, end)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    OUT.write_text(
        json.dumps({
            "version": 6,
            "updated_at": now,
            "source": "FFTA competitions calendar",
            "departments": list(DEPARTMENT_FILTERS.keys()),
            "national_championships": True,
            "disciplines": sorted(NATIONAL_DISCIPLINES),
            "range": {
                "start": start.isoformat(),
                "end": end.isoformat(),
            },
            "competitions": rows,
        }, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    mandates = sum(1 for r in rows if r["mandate_url"])
    by = {
        d: sum(1 for r in rows if r["discipline"] == d)
        for d in sorted(NATIONAL_DISCIPLINES)
    }

    print(
        "\nBilan disciplines : "
        + " | ".join(f"{k}: {v}" for k, v in by.items())
    )
    print(
        f"Terminé : {len(rows)} compétition(s), "
        f"{mandates} mandat(s) disponible(s)."
    )


if __name__ == "__main__":
    main()
