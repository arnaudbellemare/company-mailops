"""Funding and opportunity radar.

A read-only daily scan of Québec, Canada, and Montréal public sources — grants,
loans, tax credits, public tenders (SEAO, CanadaBuys), business programs, and
events — matched against the company's funding profile so the operator can ask
"what can we apply for today?" and get an evidence-linked, scored answer.

Design rules, in the spirit of the rest of MailOps:

* Network access is HTTP GET only. Nothing is ever submitted, registered, or paid.
* Every opportunity keeps its source URL, fetch time, and the reasons for its
  score, so a recommendation is always traceable to a public page.
* Sources that cannot be read by a machine (JavaScript portals, bot-blocked
  sites) are still part of the catalog as *watch* (change-detected) or
  *reference* (manual check) entries, so the answer says what was not scanned.
* Scoring is deterministic and explainable; no model is required.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import html
import io
import json
import os
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .database import StateStore, now_iso


USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36 CompanyMailOpsFundingRadar/0.1"
)
MAX_BYTES = 64 * 1024 * 1024
DEFAULT_PROFILE = Path(__file__).resolve().parent / "defaults" / "funding-profile.json"

CATEGORIES = ("tender", "grant", "loan", "tax_credit", "program", "event", "news", "equity")
JURISDICTIONS = ("quebec", "canada", "montreal", "private")
KINDS = ("csv_canadabuys", "ocds_seao", "atom", "rss", "html_links", "watch", "reference")
REVIEW_STATUSES = ("new", "interested", "applied", "dismissed", "not_eligible")
HIDDEN_REVIEWS = ("dismissed", "not_eligible")

#: Words in a question that select a family of opportunity categories.
QUESTION_CATEGORY_TERMS: Dict[str, Tuple[str, ...]] = {
    "tender": ("appel d'offres", "appels d'offres", "appel d offres", "appels d offres", "tender", "tenders",
               "soumission", "soumissions", "contrat public", "contrats publics", "seao", "achats publics",
               "marches publics", "procurement", "rfp", "demande de propositions", "public offer", "public offers"),
    "grant": ("subvention", "subventions", "grant", "grants", "aide financiere", "aides financieres",
              "contribution non remboursable", "contributions", "programme d'aide", "programmes d'aide", "program",
              "programme", "programmes", "programs"),
    "loan": ("pret", "prets", "loan", "loans", "financement", "capital", "investissement", "equity",
             "capital de risque", "venture", "fonds"),
    "tax_credit": ("credit d'impot", "credits d'impot", "credit d impot", "tax credit", "tax credits", "fiscal",
                   "fiscale", "fiscaux"),
    "event": ("evenement", "evenements", "event", "events", "atelier", "ateliers", "webinaire", "webinaires",
              "formation", "formations", "workshop", "conference", "mission commerciale", "reseautage"),
    "news": ("nouvelle", "nouvelles", "news", "annonce", "annonces", "communique", "communiques"),
}
CATEGORY_FAMILIES: Dict[str, Tuple[str, ...]] = {
    "tender": ("tender",),
    "grant": ("grant", "program"),
    "loan": ("loan", "equity", "grant", "program"),
    "tax_credit": ("tax_credit", "program"),
    "event": ("event",),
    "news": ("news",),
}
BASE_SCORES = {"tender": 25.0, "grant": 30.0, "loan": 25.0, "tax_credit": 25.0, "program": 25.0,
               "event": 15.0, "news": 10.0, "equity": 20.0}
STRONG_SECTOR_TERMS = (
    "gestion immobili", "copropri", "gestion de propri", "gestion d'immeuble", "gestion d immeuble",
    "administration d'immeuble", "property manag", "condominium", "syndicat de copropri", "gestion locative",
    "gestionnaire immobilier", "building management", "facility management", "gestion des installations",
)
FUNDING_NEWS_TERMS = (
    "financement", "subvention", "subventions", "programme", "programmes", "contribution", "contributions",
    "investit", "investissement", "pret", "prets", "aide financiere", "appel de projets", "appel de propositions",
    "appel a projets", "fonds", "credit d'impot", "credits d'impot", "lance", "lancement", "pme", "entreprises",
    "entrepreneurs", "entrepreneuriat", "funding", "grant", "grants", "loan", "loans", "invests", "program",
    "call for proposals", "small business", "businesses",
)
FRENCH_MONTHS = {
    "janvier": 1, "janv": 1, "jan": 1, "fevrier": 2, "fev": 2, "feb": 2, "february": 2, "mars": 3, "mar": 3,
    "march": 3, "avril": 4, "avr": 4, "apr": 4, "april": 4, "mai": 5, "may": 5, "juin": 6, "jun": 6, "june": 6,
    "juillet": 7, "juil": 7, "jul": 7, "july": 7, "aout": 8, "aug": 8, "august": 8, "septembre": 9, "sept": 9,
    "sep": 9, "september": 9, "octobre": 10, "oct": 10, "october": 10, "novembre": 11, "nov": 11, "november": 11,
    "decembre": 12, "dec": 12, "december": 12, "january": 1,
}

#: Every public source the radar knows about. ``kind`` decides how it is read:
#: machine-readable feeds are parsed into opportunities; ``watch`` pages are
#: change-detected; ``reference`` entries are listed for a manual check because
#: the site blocks automated readers or only works with JavaScript.
SOURCE_CATALOG: List[Dict[str, Any]] = [
    {
        "id": "seao-open-data", "name": "SEAO – avis d'appel d'offres en cours (données ouvertes, OCDS)",
        "jurisdiction": "quebec", "kind": "ocds_seao", "category": "tender",
        "url": "https://www.donneesquebec.ca/recherche/api/3/action/package_show?id=systeme-electronique-dappel-doffres-seao",
        "description": "Weekly open-data export of every notice published on SEAO by Québec ministries, health and education networks, and municipalities (including Montréal).",
        "config": {"prefer_prefix": "hebdo_"},
    },
    {
        "id": "canadabuys-new-tenders", "name": "AchatsCanada / CanadaBuys – nouveaux avis d'appel d'offres",
        "jurisdiction": "canada", "kind": "csv_canadabuys", "category": "tender",
        "url": "https://canadabuys.canada.ca/opendata/pub/newTenderNotice-nouvelAvisAppelOffres.csv",
        "description": "Federal tender notices published in the last day (Government of Canada open data CSV).",
        "config": {},
    },
    {
        "id": "canadabuys-open-tenders", "name": "AchatsCanada / CanadaBuys – tous les avis ouverts",
        "jurisdiction": "canada", "kind": "csv_canadabuys", "category": "tender",
        "url": "https://canadabuys.canada.ca/opendata/pub/openTenderNotice-ouvertAvisAppelOffres.csv",
        "description": "Every open federal tender notice; large file, only Québec/Canada-wide notices that match the profile are kept.",
        "config": {},
    },
    {
        "id": "quebec-aide-financiere", "name": "Québec.ca – liste des aides financières aux entreprises",
        "jurisdiction": "quebec", "kind": "html_links", "category": "program",
        "url": "https://www.quebec.ca/entreprises-et-travailleurs-autonomes/liste-partielle-aide-financiere",
        "description": "Government of Québec directory of financial assistance programs for businesses.",
        "config": {
            "pages": [
                "https://www.quebec.ca/entreprises-et-travailleurs-autonomes/liste-partielle-aide-financiere",
                "https://www.quebec.ca/entreprises-et-travailleurs-autonomes/liste-partielle-aide-financiere?tx_solr%5Bpage%5D=2",
                "https://www.quebec.ca/entreprises-et-travailleurs-autonomes/liste-partielle-aide-financiere?tx_solr%5Bpage%5D=3",
            ],
            "link_pattern": r"/liste-partielle-aide-financiere/[a-z0-9-]+", "provider": "Gouvernement du Québec",
        },
    },
    {
        "id": "investissement-quebec-programmes", "name": "Investissement Québec – programmes gouvernementaux",
        "jurisdiction": "quebec", "kind": "html_links", "category": "program",
        "url": "https://www.investquebec.com/fr/financement/programmes-gouvernementaux",
        "description": "Loans, non-repayable contributions, and tax-credit attestations administered by Investissement Québec.",
        "config": {"link_pattern": r"/fr/financement/programmes-gouvernementaux/[a-z0-9-]+", "provider": "Investissement Québec"},
    },
    {
        "id": "investissement-quebec-evenements", "name": "Investissement Québec – événements",
        "jurisdiction": "quebec", "kind": "html_links", "category": "event",
        "url": "https://www.investquebec.com/fr/allez-plus-loin/evenements",
        "description": "Master classes, trade missions, and networking events organised by Investissement Québec.",
        "config": {"link_pattern": r"/fr/allez-plus-loin/evenements/[a-z0-9-]+", "provider": "Investissement Québec"},
    },
    {
        "id": "quebec-fil-de-presse", "name": "Québec.ca – fil de presse gouvernemental",
        "jurisdiction": "quebec", "kind": "rss", "category": "news",
        "url": "https://www.quebec.ca/fil-de-presse.rss",
        "description": "Official Québec press releases; only announcements about business funding, programs, or calls for projects are kept.",
        "config": {"include_terms": list(FUNDING_NEWS_TERMS), "provider": "Gouvernement du Québec"},
    },
    {
        "id": "gc-news-ised", "name": "Canada – nouvelles ISDE (Innovation, Sciences et Développement économique)",
        "jurisdiction": "canada", "kind": "atom", "category": "news",
        "url": "https://api.io.canada.ca/io-server/gc/news/fr/v2?dept=departmentofindustry&sort=publishedDate&orderBy=desc&pick=40&format=atom&atomtitle=ISDE",
        "description": "Federal innovation and business-support announcements (programs, funds, small-business measures).",
        "config": {"include_terms": list(FUNDING_NEWS_TERMS), "provider": "Innovation, Sciences et Développement économique Canada"},
    },
    {
        "id": "gc-news-releases", "name": "Canada – communiqués de tous les ministères",
        "jurisdiction": "canada", "kind": "atom", "category": "news",
        "url": "https://api.io.canada.ca/io-server/gc/news/fr/v2?type=newsreleases&sort=publishedDate&orderBy=desc&pick=100&format=atom&atomtitle=GC",
        "description": "All Government of Canada news releases, filtered to business funding, programs, and Québec/Montréal announcements.",
        "config": {"include_terms": list(FUNDING_NEWS_TERMS), "require_any": ["quebec", "montreal", "pme", "entreprise", "entreprises", "entrepreneur", "small business", "businesses", "programme", "program", "fonds", "fund"]},
    },
    {
        "id": "pme-mtl-financement", "name": "PME MTL – fonds et financement",
        "jurisdiction": "montreal", "kind": "html_links", "category": "loan",
        "url": "https://pmemtl.com/financement",
        "description": "Montréal's local development network: loans, grants, and funds for Montréal businesses (Fonds PME MTL, Jeunes entreprises, innovation, social economy).",
        "config": {"pages": ["https://pmemtl.com/financement", "https://pmemtl.com/financement/p2"], "link_pattern": r"pmemtl\.com/services/[a-z0-9-]+", "provider": "PME MTL"},
    },
    {
        "id": "pme-mtl-evenements", "name": "PME MTL – ateliers et événements",
        "jurisdiction": "montreal", "kind": "html_links", "category": "event",
        "url": "https://pmemtl.com/evenements",
        "description": "Workshops, information sessions, and networking for Montréal entrepreneurs.",
        "config": {"pages": ["https://pmemtl.com/evenements", "https://pmemtl.com/evenements/p2"], "link_pattern": r"pmemtl\.com/evenement/[a-z0-9-]+", "provider": "PME MTL"},
    },
    {
        "id": "montreal-entreprises", "name": "Ville de Montréal – programmes et soutien aux entreprises",
        "jurisdiction": "montreal", "kind": "html_links", "category": "program",
        "url": "https://montreal.ca/sujets/entreprises",
        "description": "City of Montréal business programs, calls for proposals, and borough support measures.",
        "config": {"link_pattern": r"montreal\.ca/programmes/[a-z0-9-]+", "provider": "Ville de Montréal"},
    },
    {
        "id": "nrc-irap", "name": "CNRC – soutien à l'innovation technologique (PARI)",
        "jurisdiction": "canada", "kind": "html_links", "category": "program",
        "url": "https://nrc.canada.ca/fr/soutien-linnovation-technologique",
        "description": "National Research Council IRAP advisory and funding streams for innovating SMEs (including AI adoption and hiring graduates).",
        "config": {"link_pattern": r"/fr/soutien-linnovation-technologique/[a-z0-9-]+", "provider": "Conseil national de recherches Canada"},
    },
    {
        "id": "ised-csbfp", "name": "Programme de financement des petites entreprises du Canada (PFPEC)",
        "jurisdiction": "canada", "kind": "watch", "category": "loan",
        "url": "https://ised-isde.canada.ca/site/programme-financement-petites-entreprises-canada/fr",
        "description": "Government-guaranteed small-business loans delivered through banks and credit unions; page is change-detected.",
        "config": {"provider": "Innovation, Sciences et Développement économique Canada"},
    },
    {
        "id": "futurpreneur", "name": "Futurpreneur Canada – prêts et mentorat (18-39 ans)",
        "jurisdiction": "canada", "kind": "watch", "category": "loan",
        "url": "https://futurpreneur.ca/fr/",
        "description": "Start-up loans and mentoring for founders aged 18 to 39; page is change-detected.",
        "config": {"provider": "Futurpreneur Canada"},
    },
    {
        "id": "canada-grants-hub", "name": "Canada.ca – subventions et financement pour entreprises",
        "jurisdiction": "canada", "kind": "reference", "category": "program",
        "url": "https://www.canada.ca/fr/services/entreprises/subventions.html",
        "description": "Federal hub page for business grants and financing. canada.ca refuses automated readers from this host (connection dropped), so it is a manual check; federal announcements arrive through the news feeds instead.",
        "config": {"provider": "Gouvernement du Canada"},
    },
    {
        "id": "dec-quebec", "name": "Développement économique Canada pour les régions du Québec (DEC) – programmes",
        "jurisdiction": "canada", "kind": "reference", "category": "program",
        "url": "https://www.canada.ca/fr/developpement-economique-regions-quebec.html",
        "description": "Federal regional development agency for Québec (CERI, tourism, community programs). canada.ca refuses automated readers from this host; DEC announcements are ingested from the Government of Canada news feed (gc-news-dec).",
        "config": {"provider": "Développement économique Canada pour les régions du Québec"},
    },
    {
        "id": "quebec-embauche-aide", "name": "Services Québec – embauche, formation et aide aux employeurs",
        "jurisdiction": "quebec", "kind": "html_links", "category": "program",
        "url": "https://www.quebec.ca/entreprises-et-travailleurs-autonomes/administrer-gerer/embauche-gestion-personnel",
        "description": "Services Québec hiring, training, HR-support, and workforce measures for employers (wage subsidies, training support, immigrant hiring).",
        "config": {"link_pattern": r"embauche-gestion-personnel/[a-z0-9/-]+", "exclude_pattern": r"licenciement|assurance-parentale|publier-offres|normes", "provider": "Services Québec"},
    },
    {
        "id": "innovation-canada-benefits-finder", "name": "Chercheur d'avantages pour les entreprises (Innovation Canada)",
        "jurisdiction": "canada", "kind": "reference", "category": "program",
        "url": "https://innovation.ised-isde.canada.ca/innovation/s/?language=fr_CA",
        "description": "Interactive federal/provincial program finder; requires a browser (JavaScript). Answer the questionnaire with the company profile.",
        "config": {},
    },
    {
        "id": "seao-portal", "name": "SEAO – portail de recherche et avis du jour",
        "jurisdiction": "quebec", "kind": "reference", "category": "tender",
        "url": "https://seao.gouv.qc.ca/",
        "description": "Live SEAO search (JavaScript application; search API requires a login). The open-data export above is the machine-readable equivalent, one week behind at most.",
        "config": {},
    },
    {
        "id": "canadabuys-portal", "name": "AchatsCanada – recherche d'opportunités",
        "jurisdiction": "canada", "kind": "reference", "category": "tender",
        "url": "https://canadabuys.canada.ca/fr/opportunites-dapprovisionnement",
        "description": "Federal tender search portal; use to read the full notice and documents of a CSV-listed opportunity.",
        "config": {},
    },
    {
        "id": "revenu-quebec-credits", "name": "Revenu Québec – crédits d'impôt auxquels une société peut avoir droit",
        "jurisdiction": "quebec", "kind": "html_links", "category": "tax_credit",
        "url": "https://www.revenuquebec.ca/fr/entreprises/impots/impot-des-societes/credits-dimpot-des-societes/credits-auxquels-une-societe-peut-avoir-droit/",
        "description": "Every provincial corporate tax credit page (training of SME workers, investment and innovation, experienced workers, design, R&D…); scored against the profile so sector-specific credits fall away.",
        "config": {"link_pattern": r"/fr/entreprises/impots/impot-des-societes/credits-dimpot-des-societes/credits-auxquels-une-societe-peut-avoir-droit/[a-z0-9-]+/?$", "provider": "Revenu Québec"},
    },
    {
        "id": "cra-business-credits", "name": "Agence du revenu du Canada – crédits d'impôt pour entreprises et RS&DE",
        "jurisdiction": "canada", "kind": "reference", "category": "tax_credit",
        "url": "https://www.canada.ca/fr/agence-revenu/services/impot/entreprises/sujets/credits-dimpot-entreprises.html",
        "description": "Federal business tax credits including SR&ED; check with the accountant at fiscal year-end.",
        "config": {},
    },
    {
        "id": "evol", "name": "Evol – financement pour entreprises à propriété diversifiée",
        "jurisdiction": "quebec", "kind": "html_links", "category": "loan",
        "url": "https://www.evol.ca/financement/",
        "description": "Loans and support for businesses majority-owned by women or diverse founders in Québec. Eligibility depends on the ownership facts in the profile.",
        "config": {"link_pattern": r"evol\.ca/financement[a-z0-9/-]*", "provider": "Evol"},
    },
    {
        "id": "bdc", "name": "BDC – prêts et programmes de financement",
        "jurisdiction": "canada", "kind": "html_links", "category": "loan",
        "url": "https://www.bdc.ca/fr/financement",
        "description": "Business Development Bank of Canada loan products and programs (small business, working capital, equipment, commercial real estate, inclusive entrepreneurship, accelerator guarantee).",
        "config": {"link_pattern": r"bdc\.ca/fr/financement/[a-z0-9-]+$", "exclude_pattern": r"/partenaires$", "provider": "BDC"},
    },
    {
        "id": "fonds-ftq", "name": "Fonds de solidarité FTQ – obtenir du financement",
        "jurisdiction": "private", "kind": "html_links", "category": "equity",
        "url": "https://www.fondsftq.com/fr-ca/entreprise/obtenir",
        "description": "Development capital: financing criteria, types of financing, project types, business transfer; regional funds (Fonds locaux de solidarité) are reached through PME MTL.",
        "config": {"pages": ["https://www.fondsftq.com/fr-ca/entreprise", "https://www.fondsftq.com/fr-ca/entreprise/obtenir"], "link_pattern": r"fondsftq\.com/fr-ca/entreprise/obtenir/[a-z0-9/-]+", "provider": "Fonds de solidarité FTQ"},
    },
    {
        "id": "desjardins-entreprises", "name": "Desjardins Entreprises – financement et programmes",
        "jurisdiction": "private", "kind": "reference", "category": "loan",
        "url": "https://www.desjardins.com/fr/entreprises.html",
        "description": "Bank financing, Créavenir (young entrepreneurs), and Desjardins Capital programs.",
        "config": {},
    },
    {
        "id": "gc-news-dec", "name": "Canada – communiqués de Développement économique Canada pour les régions du Québec",
        "jurisdiction": "canada", "kind": "atom", "category": "news",
        "url": "https://api.io.canada.ca/io-server/gc/news/fr/v2?sort=publishedDate&orderBy=desc&pick=200&format=atom&atomtitle=GC",
        "description": "DEC program launches, intakes, and investments, filtered from the all-departments feed by author (the agency's own department feed is empty).",
        "config": {"author_terms": ["developpement economique canada pour les regions du quebec", "canada economic development for quebec regions"], "provider": "Développement économique Canada pour les régions du Québec"},
    },
    {
        "id": "hydro-quebec-efficacite", "name": "Hydro-Québec – offres et programmes d'économies d'énergie pour entreprises",
        "jurisdiction": "quebec", "kind": "html_links", "category": "program",
        "url": "https://www.hydroquebec.com/affaires/economies-energie-entreprise/",
        "description": "Efficient-equipment and building programs, power management offers, bi-energy, energy management systems, technology demonstrations for commercial buildings.",
        "config": {"link_pattern": r"hydroquebec\.com/affaires/economies-energie-entreprise/[a-z0-9/-]+\.html$", "exclude_pattern": r"municipalites|membres|outil-calcul|regles-transition|scenarios-projets|agricoles", "provider": "Hydro-Québec"},
    },
    {
        "id": "energir-efficacite", "name": "Énergir – subventions en efficacité énergétique (affaires)",
        "jurisdiction": "private", "kind": "html_links", "category": "program",
        "url": "https://energir.com/fr/affaires/efficacite-energetique/programme-efficacite-energetique",
        "description": "Énergir business efficiency grants (boiler rooms, studies and implementation, recommissioning, new efficient construction, innovation) and bi-energy.",
        "config": {"pages": ["https://energir.com/fr/affaires/efficacite-energetique/programme-efficacite-energetique", "https://energir.com/fr/affaires"], "link_pattern": r"energir\.com/(fr/)?affaires/(efficacite-energetique/programme-efficacite-energetique/[a-z0-9-]+|bienergie)$", "provider": "Énergir"},
    },
    {
        "id": "rgcq-activites", "name": "RGCQ – activités, colloques et formations en copropriété",
        "jurisdiction": "private", "kind": "html_links", "category": "event",
        "url": "https://rgcq.org/activites-et-formations",
        "description": "Regroupement des gestionnaires et copropriétaires du Québec: condominium management conferences, training, and AGM practice sessions (dated).",
        "config": {"link_pattern": r"rgcq\.org/activites-et-formations/details/[a-z0-9-]+", "provider": "RGCQ"},
    },
    {
        "id": "corpiq-evenements", "name": "CORPIQ – événements, webinaires et formations",
        "jurisdiction": "private", "kind": "html_links", "category": "event",
        "url": "https://www.corpiq.com/evenements",
        "description": "Corporation des propriétaires immobiliers du Québec: landlord and property-owner webinars, conferences, and networking.",
        "config": {"link_pattern": r"corpiq\.com/evenements/[a-z0-9-]+$", "exclude_pattern": r"/evenements/(webinaire|conference|reseautage|formation)$", "provider": "CORPIQ"},
    },
    {
        "id": "ccmm-evenements", "name": "Chambre de commerce du Montréal métropolitain – formations et événements",
        "jurisdiction": "private", "kind": "html_links", "category": "event",
        "url": "https://www.ccmm.ca/fr/formation-et-evenements/",
        "description": "CCMM conferences, Réseau PME activities, and networking events in Montréal.",
        "config": {"link_pattern": r"ccmm\.ca/fr/formation-et-evenements/[a-z0-9-]+/?$", "provider": "CCMM"},
    },
    {
        "id": "achatscanada-nouvelles", "name": "AchatsCanada / Approvisionnement Canada – nouvelles et événements fournisseurs",
        "jurisdiction": "canada", "kind": "html_links", "category": "news",
        "url": "https://achatscanada.canada.ca/fr/nouvelles-et-evenements",
        "description": "Supplier notices from Public Services and Procurement Canada, including Procurement Assistance Canada programs and small-business procurement measures.",
        "config": {"link_pattern": r"achatscanada\.canada\.ca/fr/nouvelles-et-evenements/[a-z0-9-]+", "provider": "Approvisionnement Canada"},
    },
    {
        "id": "merx-open-bids", "name": "MERX – avis ouverts (aperçu public)",
        "jurisdiction": "canada", "kind": "html_links", "category": "tender",
        "url": "https://www.merx.com/public/solicitations/open?publishDate=HOURS_24",
        "description": "Public, private, and municipal buyers across Canada. Partial: the public page renders only the first rows of each list without a browser session, so this is a daily sample with closing date and province; full keyword search requires a MERX account.",
        "config": {"pages": ["https://www.merx.com/public/solicitations/open?publishDate=HOURS_24", "https://www.merx.com/public/solicitations/open"], "link_pattern": r"merx\.com/[a-z0-9-]*/?solicitations/open-bids/[A-Za-z0-9._-]+/\d+", "provider": "MERX"},
    },
    {
        "id": "boma-quebec", "name": "BOMA Québec – événements et formations",
        "jurisdiction": "private", "kind": "reference", "category": "event",
        "url": "https://boma-quebec.org/evenements-formations",
        "description": "Building Owners and Managers Association of Québec: commercial building management events. JavaScript application; the list is not visible to automated readers.",
        "config": {},
    },
    {
        "id": "biddingo", "name": "Biddingo – appels d'offres municipaux et institutionnels",
        "jurisdiction": "canada", "kind": "reference", "category": "tender",
        "url": "https://www.biddingo.com/",
        "description": "Municipal, school-board, and institutional bids across Canada; listing requires a login.",
        "config": {},
    },
    {
        "id": "bonfire", "name": "Bonfire – portails d'approvisionnement des acheteurs",
        "jurisdiction": "canada", "kind": "reference", "category": "tender",
        "url": "https://vendor.bonfirehub.com/portal/?tab=openOpportunities",
        "description": "Per-buyer procurement portals (cities, universities, health networks); JavaScript application with vendor login.",
        "config": {},
    },
    {
        "id": "ariba-discovery", "name": "SAP Ariba Discovery – sollicitations d'acheteurs privés et publics",
        "jurisdiction": "canada", "kind": "reference", "category": "tender",
        "url": "https://service.ariba.com/Discovery.aw/ad/viewRFX?id=search",
        "description": "Buyer networks used by large private owners and some federal notices; search requires an Ariba supplier account.",
        "config": {},
    },
    {
        "id": "cra-sred", "name": "Agence du revenu du Canada – RS&DE (recherche scientifique et développement expérimental)",
        "jurisdiction": "canada", "kind": "reference", "category": "tax_credit",
        "url": "https://www.canada.ca/fr/agence-revenu/services/soutien-entreprises/rs-de.html",
        "description": "Federal SR&ED investment tax credit; canada.ca is unreachable for automated readers from this host, so review with the accountant at year-end.",
        "config": {},
    },
    {
        "id": "open-canada-grants-search", "name": "Gouvernement ouvert – recherche des subventions et contributions versées",
        "jurisdiction": "canada", "kind": "reference", "category": "grant",
        "url": "https://search.open.canada.ca/grants/",
        "description": "Proactive disclosure of past federal grants; use to find precedents (who got funded for what) before applying.",
        "config": {},
    },
]


#: Known gaps the radar cannot close by itself. They are reported with every
#: answer so "nothing found" is never mistaken for "nothing exists".
BLIND_SPOTS: List[Dict[str, str]] = [
    {"area": "Personalised program finders", "why": "Innovation Canada's Business Benefits Finder only answers a questionnaire in a browser.",
     "action": "Run it quarterly with the company profile; record the results as profile keywords or obligations."},
    {"area": "Login-only tender portals", "why": "MERX keyword search, Biddingo, Bonfire, and Ariba Discovery require a supplier account; MERX shows only a public sample.",
     "action": "Register the company on MERX and Biddingo with a saved search for property management, cleaning, and building maintenance."},
    {"area": "Invitation-only and private buyers", "why": "Institutional and private owners (REITs, insurers, co-op networks) invite bidders directly and never publish on SEAO or CanadaBuys.",
     "action": "Track these through CRM inquiries and the obligations ledger; ask existing clients and boards for referrals."},
    {"area": "canada.ca program pages", "why": "canada.ca drops automated connections from this host, so DEC programs, the federal grants hub, CRA credits, and SR&ED are manual checks.",
     "action": "Federal announcements still arrive through the Government of Canada news feeds; open the hub pages in a browser monthly."},
    {"area": "Equity and public offerings", "why": "Venture, angel, and public-share financing is relationship-driven and not listed publicly; not realistic for the company today.",
     "action": "Revisit if the company plans an equity round; Fonds FTQ and Desjardins Capital criteria are tracked as references."},
    {"area": "Eligibility depends on unknown facts", "why": "Ownership, founding year, and size facts marked unknown decide Evol, Futurpreneur, PME MTL Jeunes entreprises, and diversity programs.",
     "action": "Fill the profile gaps with funding_profile_update."},
]


# --------------------------------------------------------------------------- helpers

def fold(value: str) -> str:
    """Lowercase, accent-free, whitespace-collapsed text for matching."""
    text = unicodedata.normalize("NFKD", value or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.replace("’", "'").replace("‘", "'").lower()
    return re.sub(r"\s+", " ", text).strip()


def strip_html(value: str) -> str:
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", value or "")
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def parse_datetime(value: str) -> Optional[datetime]:
    """Parse ISO-8601, RFC-822 (RSS), and plain date strings; None when unknown."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        return _utc(datetime.fromisoformat(text.replace("Z", "+00:00")))
    except ValueError:
        pass
    from email.utils import parsedate_to_datetime
    try:
        parsed = parsedate_to_datetime(text)
        if parsed:
            return _utc(parsed)
    except (TypeError, ValueError, IndexError):
        pass
    match = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if match:
        try:
            return datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)), tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


_DATE_RANGE = re.compile(
    r"(?:(\d{1,2})(?:er)?\s+(?:([a-z\.]+)\s+)?(?:(\d{4})\s+)?(?:au|-|–|to)\s+)?(\d{1,2})(?:er)?\s+([a-z\.]+)\.?\s*(\d{4})?"
)


def parse_french_dates(text: str, default_year: Optional[int] = None) -> Tuple[Optional[datetime], Optional[datetime]]:
    """Find "22 au 26 septembre 2026", "1er septembre 2026", or "16 sept." in text.

    Returns (start, end); end equals start for single dates. The year of an
    abbreviated date ("16 sept.") falls back to ``default_year``.
    """
    folded = fold(text)
    for match in _DATE_RANGE.finditer(folded):
        day1, month1, year1, day2, month2, year2 = match.groups()
        month2_key = month2.rstrip(".")
        if month2_key not in FRENCH_MONTHS:
            continue
        year = int(year2 or year1 or default_year or 0)
        if not year:
            continue
        try:
            end = datetime(year, FRENCH_MONTHS[month2_key], int(day2), tzinfo=timezone.utc)
        except ValueError:
            continue
        start = end
        if day1:
            month1_key = (month1 or month2).rstrip(".")
            if month1_key in FRENCH_MONTHS:
                try:
                    start = datetime(int(year1 or year), FRENCH_MONTHS[month1_key], int(day1), tzinfo=timezone.utc)
                except ValueError:
                    start = end
        return start, end
    return None, None


def content_hash(text: str) -> str:
    return hashlib.sha256(fold(text).encode("utf-8")).hexdigest()


def opportunity_id(source_id: str, external_key: str) -> str:
    return hashlib.sha256("{}|{}".format(source_id, external_key).encode("utf-8")).hexdigest()[:24]


CURL_BINARY = "/usr/bin/curl"


def curl_fetch(url: str, timeout: float = 45.0) -> Dict[str, Any]:
    """GET through the system curl; some public sites reject Python's TLS fingerprint.

    Used only as a fallback after a 403. Same contract as ``http_fetch``: GET only,
    bounded size and time, never raises.
    """
    import subprocess
    import tempfile
    if not os.path.exists(CURL_BINARY):
        return {"status": 0, "content_type": "", "body": b"", "url": url, "error": "curl is not available"}
    with tempfile.NamedTemporaryFile(prefix="mailops-fetch-", delete=False) as handle:
        target = handle.name
    try:
        completed = subprocess.run(
            [CURL_BINARY, "-sS", "-L", "--http1.1", "--compressed", "--max-time", str(int(timeout)), "--max-filesize", str(MAX_BYTES),
             "-A", USER_AGENT.split(" CompanyMailOps")[0], "-H", "Accept-Language: fr-CA,fr;q=0.9,en;q=0.8",
             "-o", target, "-w", "%{http_code}\n%{content_type}\n%{url_effective}", url],
            capture_output=True, text=True, timeout=timeout + 10,
        )
        lines = (completed.stdout or "").strip().split("\n")
        status = int(lines[0]) if lines and lines[0].isdigit() else 0
        body = Path(target).read_bytes() if status else b""
        error = "" if status == 200 else (completed.stderr.strip()[:300] or "HTTP {}".format(status))
        return {"status": status, "content_type": lines[1] if len(lines) > 1 else "", "body": body,
                "url": lines[2] if len(lines) > 2 else url, "error": error}
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        return {"status": 0, "content_type": "", "body": b"", "url": url, "error": str(exc)[:300]}
    finally:
        try:
            os.unlink(target)
        except OSError:
            pass


def http_fetch(url: str, timeout: float = 45.0) -> Dict[str, Any]:
    """GET one URL. Never raises; a failure is reported in ``error``.

    A 403 from a public page usually means the site's bot filter dislikes Python's
    TLS fingerprint rather than the request itself; retry once through curl.
    """
    result = _urllib_fetch(url, timeout)
    if result["status"] == 403:
        retry = curl_fetch(url, timeout)
        if retry["status"] == 200:
            retry["via"] = "curl"
            return retry
    return result


def _urllib_fetch(url: str, timeout: float = 45.0) -> Dict[str, Any]:
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml,application/json,text/csv,*/*;q=0.8",
        "Accept-Language": "fr-CA,fr;q=0.9,en-CA;q=0.8,en;q=0.7",
        "Accept-Encoding": "gzip",
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                return {"status": 0, "content_type": "", "body": b"", "url": url, "error": "response larger than {} bytes".format(MAX_BYTES)}
            if (response.headers.get("Content-Encoding") or "").lower() == "gzip":
                body = gzip.decompress(body)
            return {"status": int(response.status), "content_type": response.headers.get("Content-Type") or "",
                    "body": body, "url": response.geturl(), "error": ""}
    except urllib.error.HTTPError as exc:
        return {"status": int(exc.code), "content_type": "", "body": b"", "url": url, "error": "HTTP {}".format(exc.code)}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"status": 0, "content_type": "", "body": b"", "url": url, "error": str(exc)[:300]}


def decode_body(body: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return body.decode(encoding)
        except UnicodeDecodeError:
            continue
    return body.decode("utf-8", errors="replace")


class _LinkCollector(HTMLParser):
    """Collect anchors with their visible text and any heading text inside them."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: List[Dict[str, str]] = []
        self._current: Optional[Dict[str, Any]] = None
        self._heading_depth = 0
        self._skip_depth = 0
        self.page_text: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag in ("script", "style", "noscript"):
            self._skip_depth += 1
            return
        if tag == "a":
            href = dict(attrs).get("href") or ""
            self._current = {"href": href, "text": [], "headings": [], "start": len(self.page_text)}
        elif self._current is not None and tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._heading_depth = int(tag[1])
            self._current["headings"].append([self._heading_depth, []])

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript"):
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if tag == "a" and self._current is not None:
            headings = [(level, re.sub(r"\s+", " ", " ".join(parts)).strip()) for level, parts in self._current["headings"]]
            headings = [item for item in headings if item[1]]
            # The most specific heading names the item (an h4 title under an h3
            # section label such as "Financement"); ties go to the longer text.
            heading = max(headings, key=lambda item: (item[0], len(item[1])))[1] if headings else ""
            start = self._current["start"]
            context = re.sub(r"\s+", " ", " ".join(self.page_text[max(0, start - 60):start])).strip()[-400:]
            self.links.append({
                "href": self._current["href"],
                "text": re.sub(r"\s+", " ", " ".join(self._current["text"])).strip(),
                "heading": heading, "context": context,
            })
            self._current = None
            self._heading_depth = 0
        elif self._current is not None and tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._heading_depth = 0

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        self.page_text.append(data)
        if self._current is not None:
            self._current["text"].append(data)
            if self._heading_depth and self._current["headings"]:
                self._current["headings"][-1][1].append(data)


def collect_links(markup: str) -> Tuple[List[Dict[str, str]], str]:
    parser = _LinkCollector()
    try:
        parser.feed(markup)
        parser.close()
    except Exception:  # html.parser is forgiving, but never let a page break the scan
        pass
    return parser.links, re.sub(r"\s+", " ", " ".join(parser.page_text)).strip()


# --------------------------------------------------------------------------- records

def _opportunity(
    source: Dict[str, Any], external_id: str, title: str, url: str, category: str = "", summary: str = "",
    provider: str = "", published_at: str = "", deadline_at: str = "", starts_at: str = "", amount_text: str = "",
    region: str = "", language: str = "fr", tags: Optional[List[str]] = None, raw: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "source_id": source["id"], "external_id": external_id or url, "category": category or source["category"],
        "jurisdiction": source["jurisdiction"], "title": re.sub(r"\s+", " ", title or "").strip()[:300],
        "summary": re.sub(r"\s+", " ", summary or "").strip()[:1200],
        "provider": (provider or source.get("config", {}).get("provider") or "")[:200], "url": url,
        "published_at": published_at or "", "deadline_at": deadline_at or "", "starts_at": starts_at or "",
        "amount_text": amount_text or "", "region": (region or "")[:200], "language": language,
        "tags": sorted(set(tags or [])), "raw": raw or {},
    }


def _csv_values(value: str) -> List[str]:
    return [item.strip().lstrip("*").strip() for item in (value or "").split("\n") if item.strip()]


def parse_canadabuys_csv(text: str, source: Dict[str, Any], now: datetime) -> List[Dict[str, Any]]:
    reader = csv.DictReader(io.StringIO(text))
    results: List[Dict[str, Any]] = []
    for row in reader:
        status = fold(row.get("tenderStatus-appelOffresStatut-fra") or row.get("tenderStatus-appelOffresStatut-eng") or "")
        if status and status not in ("ouvert", "open"):
            continue
        closing = parse_datetime(row.get("tenderClosingDate-appelOffresDateCloture") or "")
        if closing and closing < now - timedelta(days=1):
            continue
        reference = (row.get("referenceNumber-numeroReference") or "").strip()
        title = (row.get("title-titre-fra") or row.get("title-titre-eng") or "").strip()
        if not title:
            continue
        supplied_url = (row.get("noticeURL-URLavis-fra") or row.get("noticeURL-URLavis-eng") or "").strip()
        url = supplied_url
        if not url and reference:
            url = "https://canadabuys.canada.ca/fr/opportunites-dapprovisionnement/avis-dappel-doffres/{}".format(reference)
        regions = _csv_values(row.get("regionsOfDelivery-regionsLivraison-fra") or "") + _csv_values(row.get("regionsOfOpportunity-regionAppelOffres-fra") or "")
        unspsc = _csv_values(row.get("unspsc") or "")
        gsin = _csv_values(row.get("gsin-nibs") or "")
        description = strip_html(row.get("tenderDescription-descriptionAppelOffres-fra") or row.get("tenderDescription-descriptionAppelOffres-eng") or "")
        pieces = [row.get("noticeType-avisType-fra") or "", row.get("procurementMethod-methodeApprovisionnement-fra") or "",
                  row.get("unspscDescription-fra") or row.get("unspscDescription-eng") or "", description]
        results.append(_opportunity(
            source, reference or url, title, url, category="tender",
            summary=" · ".join(piece for piece in pieces if piece).strip(" ·"),
            provider=(row.get("contractingEntityName-nomEntitContractante-fra") or row.get("contractingEntityName-nomEntitContractante-eng") or "").strip(),
            published_at=(parse_datetime(row.get("publicationDate-datePublication") or "") or now).isoformat(),
            deadline_at=closing.isoformat() if closing else "",
            region=", ".join(dict.fromkeys(regions)),
            tags=["unspsc:{}".format(code) for code in unspsc] + ["gsin:{}".format(code) for code in gsin]
                 + ["category:{}".format(code) for code in _csv_values(row.get("procurementCategory-categorieApprovisionnement") or "")],
            raw={"solicitation": row.get("solicitationNumber-numeroSollicitation") or "", "amendment": row.get("amendmentNumber-numeroModification") or "",
                 "notice_url_supplied": bool(supplied_url)},
        ))
    return results


def parse_seao_ocds(payload: Dict[str, Any], source: Dict[str, Any], now: datetime) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    for release in payload.get("releases") or []:
        tender = release.get("tender") or {}
        tags = release.get("tag") or []
        if tender.get("status") != "active" or not any(tag in ("tender", "tenderUpdate") for tag in tags):
            continue
        if tender.get("procurementMethod") not in ("open", "selective"):
            continue
        period = tender.get("tenderPeriod") or {}
        deadline = parse_datetime(period.get("endDate") or "")
        if deadline and deadline < now - timedelta(days=1):
            continue
        buyer = (release.get("buyer") or {}).get("name") or (tender.get("procuringEntity") or {}).get("name") or ""
        region = ""
        for party in release.get("parties") or []:
            if "buyer" in (party.get("roles") or []):
                address = party.get("address") or {}
                region = ", ".join(value for value in (address.get("locality"), address.get("region")) if value)
                break
        items = tender.get("items") or []
        descriptions = [item.get("description") or "" for item in items if item.get("description")]
        codes = []
        for item in items:
            classification = item.get("classification") or {}
            if classification.get("id"):
                codes.append("unspsc:{}".format(classification["id"]))
        documents = tender.get("documents") or []
        url = (documents[0].get("url") if documents and isinstance(documents[0], dict) else "") or "https://seao.gouv.qc.ca/"
        title = tender.get("title") or ""
        if not title:
            continue
        summary_parts = [tender.get("procurementMethodDetails") or "", tender.get("mainProcurementCategory") or ""]
        summary_parts.extend(tender.get("additionalProcurementCategories") or [])
        summary_parts.extend(descriptions[:6])
        results.append(_opportunity(
            source, release.get("ocid") or tender.get("id") or url, title, url, category="tender",
            summary=" · ".join(part for part in summary_parts if part), provider=buyer,
            published_at=(parse_datetime(period.get("startDate") or release.get("date") or "") or now).isoformat(),
            deadline_at=deadline.isoformat() if deadline else "", region=region or "QC",
            tags=codes + ["method:{}".format(tender.get("procurementMethod") or "")],
            raw={"tender_id": tender.get("id") or "", "ocid": release.get("ocid") or "", "release_date": release.get("date") or ""},
        ))
    return results


def _atom_text(element: ET.Element, name: str) -> str:
    for child in element:
        if child.tag.split("}")[-1] == name:
            return (child.text or "").strip()
    return ""


def parse_feed(text: str, source: Dict[str, Any], now: datetime) -> List[Dict[str, Any]]:
    """RSS 2.0 and Atom, filtered by the source's include/exclude terms."""
    try:
        root = ET.fromstring(text.encode("utf-8") if isinstance(text, str) else text)
    except ET.ParseError:
        return []
    config = source.get("config") or {}
    include = [fold(term) for term in config.get("include_terms") or []]
    require_any = [fold(term) for term in config.get("require_any") or []]
    exclude = [fold(term) for term in config.get("exclude_terms") or []]
    author_terms = [fold(term) for term in config.get("author_terms") or []]
    entries: List[Dict[str, str]] = []
    for element in root.iter():
        tag = element.tag.split("}")[-1]
        if tag == "item":
            entries.append({
                "title": (element.findtext("title") or "").strip(), "link": (element.findtext("link") or "").strip(),
                "summary": strip_html(element.findtext("description") or ""),
                "published": (element.findtext("pubDate") or element.findtext("{http://purl.org/dc/elements/1.1/}date") or "").strip(),
                "id": (element.findtext("guid") or "").strip(), "author": (element.findtext("author") or "").strip(),
                "categories": ", ".join((cat.text or "").strip() for cat in element.findall("category")),
            })
        elif tag == "entry":
            link = ""
            for child in element:
                if child.tag.split("}")[-1] == "link":
                    link = child.get("href") or ""
                    break
            author = ""
            for child in element:
                if child.tag.split("}")[-1] == "author":
                    author = _atom_text(child, "name")
            entries.append({
                "title": _atom_text(element, "title"), "link": link, "summary": strip_html(_atom_text(element, "summary") or _atom_text(element, "content")),
                "published": _atom_text(element, "updated") or _atom_text(element, "published"), "id": _atom_text(element, "id"),
                "author": author,
                "categories": ", ".join((child.get("term") or "") for child in element if child.tag.split("}")[-1] == "category"),
            })
    results: List[Dict[str, Any]] = []
    for entry in entries:
        if not entry["title"] or not entry["link"]:
            continue
        haystack = fold("{} {}".format(entry["title"], entry["summary"]))
        if author_terms and not any(term in fold(entry["author"]) for term in author_terms):
            continue
        if include and not any(term in haystack for term in include):
            continue
        if require_any and not any(term in haystack for term in require_any):
            continue
        if exclude and any(term in haystack for term in exclude):
            continue
        published = parse_datetime(entry["published"])
        hits = [term for term in include if term in haystack][:8]
        results.append(_opportunity(
            source, entry["id"] or entry["link"], entry["title"], entry["link"], category=source["category"],
            summary=entry["summary"][:900], provider=entry["author"] or config.get("provider") or "",
            published_at=(published or now).isoformat(), tags=["term:{}".format(term) for term in hits]
                 + (["feed-category:{}".format(entry["categories"])] if entry["categories"] else []),
        ))
    return results


_UPDATED = re.compile(r"mis(?:e)? a jour le (\d{1,2}(?:er)? [a-z\.]+ \d{4})")
_SLUG_DATE = re.compile(r"-(\d{4}-\d{2}-\d{2})/?$")
_CLOSING = re.compile(r"(?:closing|cloture|fermeture|date limite)\s*:?\s*(\d{4})[/-](\d{2})[/-](\d{2})")
_PROVINCE = re.compile(r",\s*(QC|ON|AB|BC|MB|SK|NS|NB|NL|PE|YT|NT|NU),\s*CAN\b")
PROVINCE_NAMES = {"QC": "Québec", "ON": "Ontario", "AB": "Alberta", "BC": "Colombie-Britannique", "MB": "Manitoba", "SK": "Saskatchewan",
                  "NS": "Nouvelle-Écosse", "NB": "Nouveau-Brunswick", "NL": "Terre-Neuve", "PE": "Île-du-Prince-Édouard", "YT": "Yukon",
                  "NT": "Territoires du Nord-Ouest", "NU": "Nunavut"}


def parse_html_links(markup: str, source: Dict[str, Any], page_url: str, now: datetime) -> List[Dict[str, Any]]:
    config = source.get("config") or {}
    pattern = re.compile(config.get("link_pattern") or r".", re.I)
    exclude = re.compile(config["exclude_pattern"], re.I) if config.get("exclude_pattern") else None
    links, _ = collect_links(markup)
    results: List[Dict[str, Any]] = []
    seen = set()
    for link in links:
        href = link["href"].strip()
        if not href or href.startswith(("#", "mailto:", "javascript:", "tel:")):
            continue
        url = urllib.parse.urljoin(page_url, href).split("#")[0]
        if not pattern.search(url) or (exclude and exclude.search(url)) or url in seen:
            continue
        if url.rstrip("/") == page_url.rstrip("/"):
            continue
        title = link["heading"] or link["text"]
        text = link["text"]
        if not title or len(title) < 4:
            continue
        summary = text
        if link["heading"] and text.startswith(link["heading"]):
            summary = text[len(link["heading"]):].strip()
        elif link["heading"] and link["heading"] in text:
            summary = text.replace(link["heading"], " ").strip()
        folded = fold(text)
        published = ""
        updated = _UPDATED.search(folded)
        if updated:
            start, _ = parse_french_dates(updated.group(1), now.year)
            if start:
                published = start.isoformat()
        starts_at = deadline_at = region = ""
        closing = _CLOSING.search(folded)
        if closing:
            try:
                deadline_at = datetime(int(closing.group(1)), int(closing.group(2)), int(closing.group(3)), 23, 59, tzinfo=timezone(timedelta(hours=-4))).isoformat()
            except ValueError:
                deadline_at = ""
            if deadline_at and parse_datetime(deadline_at) < now - timedelta(days=1):
                continue
        province = _PROVINCE.search(text)
        if province:
            region = PROVINCE_NAMES.get(province.group(1), province.group(1))
        if source["category"] == "event":
            slug_date = _SLUG_DATE.search(url)
            start = end = None
            if slug_date:
                # RGCQ-style slugs end with the event date; it beats any date in the text.
                start = end = parse_datetime(slug_date.group(1))
            else:
                start, end = parse_french_dates(folded.replace(updated.group(0), " ") if updated else folded, now.year)
            if not start:
                # PME MTL-style tiles keep the date beside the link, not inside it.
                start, end = parse_french_dates(fold(link.get("context") or ""), now.year)
            if start:
                end = end or start
                if end < now - timedelta(days=60) and not slug_date and not re.search(r"\b20\d{2}\b", folded):
                    # "16 sept." with no year: a date months in the past means next year.
                    start = start.replace(year=start.year + 1)
                    end = end.replace(year=end.year + 1)
                starts_at = start.isoformat()
                deadline_at = end.isoformat()
                if end < now - timedelta(days=1):
                    continue
        tags: List[str] = []
        for label in ("prets", "pret", "contributions financieres non remboursables", "subvention", "credit d'impot",
                      "attestation", "mission commerciale", "atelier", "webinaire", "reseautage", "appel de projets"):
            if label in folded:
                tags.append("term:{}".format(label))
        seen.add(url)
        results.append(_opportunity(
            source, url, title, url, category=source["category"], summary=summary[:600],
            published_at=published, deadline_at=deadline_at, starts_at=starts_at, tags=tags, region=region,
        ))
    return results


# --------------------------------------------------------------------------- scoring

def score_opportunity(item: Dict[str, Any], profile: Dict[str, Any], now: datetime, question_terms: Optional[List[str]] = None) -> Tuple[float, List[str], str]:
    """Deterministic 0–100 relevance for the company profile, with reasons.

    Returns (score, reasons, status) where status is ``open`` or ``expired``.
    """
    category = item.get("category") or "program"
    text = fold("{} {} {}".format(item.get("title") or "", item.get("summary") or "", " ".join(item.get("tags") or [])))
    region = fold(item.get("region") or "")
    reasons: List[str] = []
    score = BASE_SCORES.get(category, 20.0)
    reasons.append("base {} for {}".format(int(score), category))

    sector_terms = [fold(term) for term in profile.get("sector_keywords") or []]
    strong_hits = [term for term in STRONG_SECTOR_TERMS if fold(term) in text]
    sector_hits = [term for term in sector_terms if term in text and term not in strong_hits]
    if strong_hits:
        score += 20 + min(10, 5 * (len(strong_hits) - 1))
        reasons.append("core sector match: {}".format(", ".join(strong_hits[:3])))
    if sector_hits:
        score += min(30, 15 + 5 * (len(sector_hits) - 1))
        reasons.append("sector terms: {}".format(", ".join(sector_hits[:4])))

    interest_terms = [fold(term) for term in profile.get("interests") or []]
    interest_hits = [term for term in interest_terms if len(term) > 2 and re.search(r"(?<![a-z0-9]){}(?![a-z0-9])".format(re.escape(term)), text)]
    if interest_hits and category != "tender":
        score += min(24, 6 * len(interest_hits))
        reasons.append("profile interests: {}".format(", ".join(interest_hits[:5])))

    prefixes = [str(prefix) for prefix in profile.get("unspsc_prefixes") or []]
    codes = [tag.split(":", 1)[1] for tag in item.get("tags") or [] if tag.startswith("unspsc:")]
    if any(code.startswith(prefix) for code in codes for prefix in prefixes):
        score += 12
        reasons.append("UNSPSC family matches the company's services")

    region_terms = [fold(term) for term in profile.get("region_keywords") or []]
    out_terms = [fold(term) for term in profile.get("out_of_region_keywords") or []]
    quebec_terms = ("quebec", "montreal", "qc", "laval", "longueuil", "gatineau", "sherbrooke", "trois-rivieres", "levis", "monteregie", "laurentides", "lanaudiere", "outaouais", "estrie", "mauricie", "saguenay", "capitale-nationale")
    explicit_quebec = any(term in region for term in quebec_terms) if region else False
    in_region = any(term in region for term in region_terms) if region else False
    out_hits = [term for term in out_terms if re.search(r"(?<![a-z]){}(?![a-z])".format(re.escape(term)), "{} {}".format(region, fold(item.get("title") or "")))]
    if region and in_region:
        score += 10
        reasons.append("delivery region includes Québec/Canada-wide")
    if out_hits and not explicit_quebec:
        score -= 25 if category == "tender" else 10
        reasons.append("appears limited to another province or city: {}".format(", ".join(out_hits[:2])))

    exclude_terms = [fold(term) for term in profile.get("exclude_keywords") or []]
    if category == "tender":
        exclude_terms += [fold(term) for term in profile.get("tender_exclude_keywords") or []]
    excluded = [term for term in exclude_terms if re.search(r"(?<![a-z]){}".format(re.escape(term)), text)]
    if excluded:
        score -= 30
        reasons.append("outside the company's sector: {}".format(", ".join(excluded[:3])))

    status = "open"
    deadline = parse_datetime(item.get("deadline_at") or "")
    if deadline:
        days_left = (deadline - now).total_seconds() / 86400.0
        if days_left < -0.5:
            status = "expired"
            reasons.append("deadline passed {}".format(deadline.date().isoformat()))
        elif days_left < float(profile.get("deadline_min_days") or 2):
            score -= 15
            reasons.append("deadline too close to prepare ({:.0f} day(s))".format(max(days_left, 0)))
        elif days_left <= 14:
            score += 5
            reasons.append("deadline within two weeks")
    published = parse_datetime(item.get("published_at") or "")
    if published and (now - published) <= timedelta(days=14):
        score += 5
        reasons.append("published in the last two weeks")

    if question_terms:
        hits = [term for term in question_terms if term in text]
        if hits:
            score += min(24, 8 * len(hits))
            reasons.append("matches your question: {}".format(", ".join(hits[:4])))

    if status == "expired":
        score = 0.0
    score = max(0.0, min(100.0, score))
    return round(score, 1), reasons, status


def infer_question_categories(question: str) -> List[str]:
    folded = fold(question)
    families: List[str] = []
    for key, terms in QUESTION_CATEGORY_TERMS.items():
        if any(term in folded for term in terms):
            families.append(key)
    result: List[str] = []
    for family in families:
        for category in CATEGORY_FAMILIES[family]:
            if category not in result:
                result.append(category)
    return result


_STOPWORDS = set("""le la les de des du un une et ou a au aux en pour par sur avec sans que qui quoi dont est sont
 the of for and or to in on with what which is are can we our my me i you latest new available apply company
 entreprise entreprises business businesses funding financement aide quel quelle quels quelles peut peux on nous
 notre nos possible possibles today aujourd'hui aujourd hui this cette ce ces there any all tout tous toute toutes
 offer offers offre offres show me list liste voir dernier derniere derniers dernieres recent recents""".split())


def question_terms(question: str) -> List[str]:
    words = re.findall(r"[a-z0-9][a-z0-9'\-]{2,}", fold(question))
    return sorted({word for word in words if word not in _STOPWORDS})


# --------------------------------------------------------------------------- service

class FundingRadar:
    """Daily radar over public funding, tender, program, and event sources."""

    def __init__(
        self, state: StateStore, company_id: str = "gestion-velora",
        fetcher: Optional[Callable[[str, float], Dict[str, Any]]] = None, timeout: float = 45.0,
        catalog: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        self.state = state
        self.company_id = company_id
        self.fetch = fetcher or http_fetch
        self.timeout = timeout
        self.catalog = catalog if catalog is not None else SOURCE_CATALOG
        self._seed()

    # -- registry -----------------------------------------------------------------

    def _seed(self) -> None:
        timestamp = now_iso()
        with self.state.connect(immediate=True) as connection:
            for source in self.catalog:
                if source["kind"] not in KINDS or source["category"] not in CATEGORIES or source["jurisdiction"] not in JURISDICTIONS:
                    raise ValueError("Invalid funding source definition: {}".format(source.get("id")))
                connection.execute(
                    """INSERT INTO funding_sources(company_id,source_id,name,jurisdiction,kind,category,url,description,
                    enabled,config_json,updated_at) VALUES(?,?,?,?,?,?,?,?,1,?,?)
                    ON CONFLICT(company_id,source_id) DO UPDATE SET name=excluded.name,jurisdiction=excluded.jurisdiction,
                    kind=excluded.kind,category=excluded.category,url=excluded.url,description=excluded.description,
                    config_json=excluded.config_json,updated_at=excluded.updated_at""",
                    (self.company_id, source["id"], source["name"], source["jurisdiction"], source["kind"], source["category"],
                     source["url"], source.get("description") or "", json.dumps(source.get("config") or {}, ensure_ascii=False), timestamp),
                )
            defaults = DEFAULT_PROFILE.read_text(encoding="utf-8")
            row = connection.execute(
                "SELECT profile_json,updated_by FROM funding_profiles WHERE company_id=?", (self.company_id,)
            ).fetchone()
            refreshed = False
            if not row:
                connection.execute(
                    "INSERT INTO funding_profiles(company_id,profile_json,updated_by,updated_at) VALUES(?,?,?,?)",
                    (self.company_id, defaults, "defaults", timestamp),
                )
            elif row["updated_by"] == "defaults" and row["profile_json"] != defaults:
                # Nobody has edited this tenant's profile, so shipped tuning of the
                # keyword lists and thresholds should reach it on deploy. The first
                # operator edit freezes the profile and ends this behaviour.
                connection.execute(
                    "UPDATE funding_profiles SET profile_json=?,updated_at=? WHERE company_id=?",
                    (defaults, timestamp, self.company_id),
                )
                refreshed = True
        if refreshed:
            self.rescore()

    def profile(self) -> Dict[str, Any]:
        rows = self.state.rows("SELECT profile_json,updated_by,updated_at FROM funding_profiles WHERE company_id=?", (self.company_id,))
        profile = json.loads(rows[0]["profile_json"]) if rows else json.loads(DEFAULT_PROFILE.read_text(encoding="utf-8"))
        profile["_updated_by"] = rows[0]["updated_by"] if rows else "defaults"
        profile["_updated_at"] = rows[0]["updated_at"] if rows else ""
        return profile

    def update_profile(self, changes: Dict[str, Any], by: str) -> Dict[str, Any]:
        if not isinstance(changes, dict) or not changes:
            raise ValueError("Profile changes must be a non-empty object")
        if not by.strip():
            raise ValueError("An operator name is required to change the funding profile")
        before = self.profile()
        current = {key: value for key, value in before.items() if not key.startswith("_")}
        for key, value in changes.items():
            if key.startswith("_"):
                continue
            if isinstance(value, dict) and isinstance(current.get(key), dict):
                current[key] = {**current[key], **value}
            else:
                current[key] = value
        timestamp = now_iso()
        with self.state.connect(immediate=True) as connection:
            connection.execute(
                """INSERT INTO funding_profiles(company_id,profile_json,updated_by,updated_at) VALUES(?,?,?,?)
                ON CONFLICT(company_id) DO UPDATE SET profile_json=excluded.profile_json,updated_by=excluded.updated_by,updated_at=excluded.updated_at""",
                (self.company_id, json.dumps(current, ensure_ascii=False, indent=2), by, timestamp),
            )
        self.state.record_audit("funding.profile.update", "funding_profile", self.company_id,
                                {"changed_keys": sorted(changes)}, {"updated_by": by}, actor=by, company_id=self.company_id)
        self.rescore()
        return self.profile()

    def profile_gaps(self, profile: Optional[Dict[str, Any]] = None) -> List[str]:
        profile = profile or self.profile()
        gaps: List[str] = []
        for key, value in (profile.get("ownership") or {}).items():
            if value == "unknown" or value is None:
                gaps.append("ownership.{}".format(key))
        if not profile.get("founded_year"):
            gaps.append("founded_year")
        size = profile.get("size") or {}
        if not size.get("employees"):
            gaps.append("size.employees")
        if not size.get("revenue_band"):
            gaps.append("size.revenue_band")
        return gaps

    def sources(self) -> List[Dict[str, Any]]:
        rows = self.state.rows(
            "SELECT * FROM funding_sources WHERE company_id=? ORDER BY jurisdiction,category,name", (self.company_id,)
        )
        for row in rows:
            row["config"] = json.loads(row.pop("config_json") or "{}")
            row["enabled"] = bool(row["enabled"])
            row["automatic"] = row["kind"] not in ("watch", "reference")
        return rows

    def set_source_enabled(self, source_id: str, enabled: bool, by: str) -> Dict[str, Any]:
        rows = self.state.rows("SELECT enabled FROM funding_sources WHERE company_id=? AND source_id=?", (self.company_id, source_id))
        if not rows:
            raise ValueError("Unknown funding source: {}".format(source_id))
        with self.state.connect(immediate=True) as connection:
            connection.execute("UPDATE funding_sources SET enabled=?,updated_at=? WHERE company_id=? AND source_id=?",
                               (int(enabled), now_iso(), self.company_id, source_id))
        self.state.record_audit("funding.source.toggle", "funding_source", source_id, {"enabled": bool(rows[0]["enabled"])},
                                {"enabled": enabled}, actor=by or "operator", company_id=self.company_id)
        return [row for row in self.sources() if row["source_id"] == source_id][0]

    # -- scanning -----------------------------------------------------------------

    def scan(self, source_ids: Optional[List[str]] = None, now: Optional[datetime] = None) -> Dict[str, Any]:
        current = now or datetime.now(timezone.utc)
        profile = self.profile()
        wanted = set(source_ids or [])
        report: List[Dict[str, Any]] = []
        new_total = updated_total = 0
        for source in self.sources():
            if wanted and source["source_id"] not in wanted:
                continue
            if source["kind"] == "reference" or (not source["enabled"] and not wanted):
                continue
            started = current.isoformat()
            definition = {"id": source["source_id"], "name": source["name"], "jurisdiction": source["jurisdiction"],
                          "kind": source["kind"], "category": source["category"], "url": source["url"], "config": source["config"]}
            try:
                items, meta = self._scan_source(definition, source, current)
                new, updated, dead_links = self._store(items, definition, profile, current) if items else (0, 0, [])
                status = "ok" if not meta.get("error") else "error"
            except Exception as exc:  # a broken source must never stop the others
                items, meta, new, updated, dead_links, status = [], {"error": str(exc)[:300], "http_status": 0, "changed": False, "hash": ""}, 0, 0, [], "error"
            self._record_source_run(source, started, status, meta, len(items), new, updated, current)
            new_total += new
            updated_total += updated
            report.append({"id": source["source_id"], "name": source["name"], "kind": source["kind"], "status": status,
                           "http_status": meta.get("http_status", 0), "items": len(items), "new": new, "updated": updated,
                           "changed": bool(meta.get("changed")), "error": meta.get("error") or "", "dead_links": dead_links})
        expired = self._expire(current)
        rescored = self.rescore(current)
        return {"ran_at": current.isoformat(), "company_id": self.company_id, "sources": report, "new_opportunities": new_total,
                "updated_opportunities": updated_total, "expired": expired, "rescored": rescored, "network_writes": False,
                "errors": [item["id"] for item in report if item["status"] != "ok"]}

    def _get(self, url: str) -> Dict[str, Any]:
        result = self.fetch(url, self.timeout)
        if not isinstance(result, dict):
            raise ValueError("Fetcher returned an invalid result")
        return result

    def _scan_source(self, source: Dict[str, Any], row: Dict[str, Any], now: datetime) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        kind = source["kind"]
        meta: Dict[str, Any] = {"http_status": 0, "error": "", "changed": False, "hash": ""}
        if kind == "csv_canadabuys":
            response = self._get(source["url"])
            meta["http_status"] = response["status"]
            if response["error"] or response["status"] != 200:
                meta["error"] = response["error"] or "HTTP {}".format(response["status"])
                return [], meta
            return parse_canadabuys_csv(decode_body(response["body"]), source, now), meta
        if kind == "ocds_seao":
            response = self._get(source["url"])
            meta["http_status"] = response["status"]
            if response["error"] or response["status"] != 200:
                meta["error"] = response["error"] or "HTTP {}".format(response["status"])
                return [], meta
            payload = json.loads(decode_body(response["body"]))
            resources = ((payload.get("result") or {}).get("resources")) if isinstance(payload, dict) and "result" in payload else None
            if resources is not None:
                prefix = (source.get("config") or {}).get("prefer_prefix") or "hebdo_"
                candidates = [item for item in resources if str(item.get("format") or "").upper() == "JSON" and str(item.get("name") or "").startswith(prefix)]
                if not candidates:
                    meta["error"] = "no {} JSON resource in the SEAO dataset".format(prefix)
                    return [], meta
                latest = max(candidates, key=lambda item: (str(item.get("last_modified") or ""), str(item.get("name") or "")))
                meta["resource"] = latest.get("name") or ""
                data = self._get(latest["url"])
                meta["http_status"] = data["status"]
                if data["error"] or data["status"] != 200:
                    meta["error"] = data["error"] or "HTTP {}".format(data["status"])
                    return [], meta
                payload = json.loads(decode_body(data["body"]))
            return parse_seao_ocds(payload, source, now), meta
        if kind in ("atom", "rss"):
            response = self._get(source["url"])
            meta["http_status"] = response["status"]
            if response["error"] or response["status"] != 200:
                meta["error"] = response["error"] or "HTTP {}".format(response["status"])
                return [], meta
            return parse_feed(decode_body(response["body"]), source, now), meta
        if kind == "html_links":
            pages = (source.get("config") or {}).get("pages") or [source["url"]]
            items: List[Dict[str, Any]] = []
            errors: List[str] = []
            for page in pages:
                response = self._get(page)
                meta["http_status"] = response["status"]
                if response["error"] or response["status"] != 200:
                    errors.append("{}: {}".format(page, response["error"] or "HTTP {}".format(response["status"])))
                    continue
                items.extend(parse_html_links(decode_body(response["body"]), source, response.get("url") or page, now))
            if errors and len(errors) == len(pages):
                meta["error"] = "; ".join(errors)[:300]
            elif errors:
                meta["warning"] = "; ".join(errors)[:300]
            deduped: Dict[str, Dict[str, Any]] = {}
            for item in items:
                deduped.setdefault(item["url"], item)
            return list(deduped.values()), meta
        if kind == "watch":
            response = self._get(source["url"])
            meta["http_status"] = response["status"]
            if response["error"] or response["status"] != 200:
                meta["error"] = response["error"] or "HTTP {}".format(response["status"])
                return [], meta
            _, text = collect_links(decode_body(response["body"]))
            digest = content_hash(text)
            meta["hash"] = digest
            meta["changed"] = bool(row.get("last_content_hash")) and row["last_content_hash"] != digest
            return [], meta
        raise ValueError("Unsupported funding source kind: {}".format(kind))

    def _record_source_run(self, source: Dict[str, Any], started: str, status: str, meta: Dict[str, Any], count: int, new: int, updated: int, now: datetime) -> None:
        completed = now.isoformat()
        failure_count = 0 if status == "ok" else int(source.get("failure_count") or 0) + 1
        with self.state.connect(immediate=True) as connection:
            connection.execute(
                """INSERT INTO funding_scan_runs(company_id,source_id,started_at,completed_at,status,http_status,item_count,new_count,updated_count,detail)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (self.company_id, source["source_id"], started, completed, status, int(meta.get("http_status") or 0), count, new, updated,
                 json.dumps({key: value for key, value in meta.items() if key != "hash"}, ensure_ascii=False)[:1000]),
            )
            if status == "ok":
                changed_at = now.isoformat() if meta.get("changed") else source.get("last_changed_at")
                connection.execute(
                    """UPDATE funding_sources SET last_fetched_at=?,last_status=?,last_error='',last_item_count=?,
                    last_content_hash=COALESCE(NULLIF(?, ''),last_content_hash),last_changed_at=?,failure_count=0,updated_at=?
                    WHERE company_id=? AND source_id=?""",
                    (completed, status, count, meta.get("hash") or "", changed_at or "", completed, self.company_id, source["source_id"]),
                )
            else:
                connection.execute(
                    "UPDATE funding_sources SET last_status=?,last_error=?,failure_count=?,updated_at=? WHERE company_id=? AND source_id=?",
                    (status, (meta.get("error") or "")[:300], failure_count, completed, self.company_id, source["source_id"]),
                )

    def _store(self, items: List[Dict[str, Any]], source: Dict[str, Any], profile: Dict[str, Any], now: datetime) -> Tuple[int, int, List[Dict[str, str]]]:
        thresholds = profile.get("store_min_score") or {}
        new = updated = 0
        dead_links: List[Dict[str, str]] = []
        timestamp = now.isoformat()
        with self.state.connect(immediate=True) as connection:
            for item in items:
                score, reasons, status = score_opportunity(item, profile, now)
                if status == "expired":
                    continue
                if score < float(thresholds.get(item["category"], 0) or 0):
                    continue
                if item["category"] == "tender" and not any(reason.startswith(("core sector", "sector terms", "UNSPSC")) for reason in reasons):
                    # Region and recency alone describe thousands of notices a week;
                    # only a service or code match makes a tender worth an operator's eye.
                    continue
                identifier = opportunity_id(source["id"], item["external_id"])
                if (source["id"] in ("canadabuys-new-tenders", "canadabuys-open-tenders")
                        and item.get("url", "").startswith("https://canadabuys.canada.ca/")):
                    link = self._get(item["url"])
                    if int(link.get("status") or 0) in (404, 410):
                        connection.execute(
                            "UPDATE funding_opportunities SET status='unavailable',updated_at=? WHERE company_id=? AND opportunity_id=?",
                            (timestamp, self.company_id, identifier),
                        )
                        dead_links.append({"opportunity_id": identifier, "title": item["title"], "url": item["url"],
                                           "error": link.get("error") or "HTTP {}".format(link.get("status"))})
                        continue
                existing = connection.execute(
                    "SELECT opportunity_id FROM funding_opportunities WHERE company_id=? AND opportunity_id=?",
                    (self.company_id, identifier),
                ).fetchone()
                connection.execute(
                    """INSERT INTO funding_opportunities(company_id,opportunity_id,source_id,external_id,category,jurisdiction,title,summary,
                    provider,url,published_at,deadline_at,starts_at,amount_text,region,language,tags_json,raw_json,match_score,match_reasons_json,
                    status,review_status,first_seen_at,last_seen_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open','new',?,?,?)
                    ON CONFLICT(company_id,opportunity_id) DO UPDATE SET title=excluded.title,summary=excluded.summary,provider=excluded.provider,
                    url=excluded.url,published_at=CASE WHEN excluded.published_at!='' THEN excluded.published_at ELSE funding_opportunities.published_at END,
                    deadline_at=excluded.deadline_at,starts_at=excluded.starts_at,amount_text=excluded.amount_text,region=excluded.region,
                    tags_json=excluded.tags_json,raw_json=excluded.raw_json,match_score=excluded.match_score,match_reasons_json=excluded.match_reasons_json,
                    status='open',last_seen_at=excluded.last_seen_at,updated_at=excluded.updated_at""",
                    (self.company_id, identifier, source["id"], item["external_id"], item["category"], item["jurisdiction"], item["title"],
                     item["summary"], item["provider"], item["url"], item["published_at"], item["deadline_at"], item["starts_at"], item["amount_text"],
                     item["region"], item["language"], json.dumps(item["tags"], ensure_ascii=False), json.dumps(item["raw"], ensure_ascii=False, default=str),
                     score, json.dumps(reasons, ensure_ascii=False), timestamp, timestamp, timestamp),
                )
                if existing:
                    updated += 1
                else:
                    new += 1
        return new, updated, dead_links

    def rescore(self, now: Optional[datetime] = None) -> int:
        """Recompute every open score from the current profile and scoring rules.

        Runs after each scan and each profile change, so a keyword or threshold
        edit reaches items the next scan would not touch (closed feeds, old rows).
        """
        current = now or datetime.now(timezone.utc)
        profile = self.profile()
        rows = self.state.rows(
            "SELECT * FROM funding_opportunities WHERE company_id=? AND status='open'", (self.company_id,)
        )
        count = 0
        with self.state.connect(immediate=True) as connection:
            for row in rows:
                item = self._row(row)
                score, reasons, status = score_opportunity(item, profile, current)
                connection.execute(
                    """UPDATE funding_opportunities SET match_score=?,match_reasons_json=?,status=?,updated_at=?
                    WHERE company_id=? AND opportunity_id=?""",
                    (score, json.dumps(reasons, ensure_ascii=False), status, current.isoformat(), self.company_id, row["opportunity_id"]),
                )
                count += 1
        return count

    def _expire(self, now: datetime) -> int:
        cutoff = (now - timedelta(days=1)).isoformat()
        with self.state.connect(immediate=True) as connection:
            cursor = connection.execute(
                """UPDATE funding_opportunities SET status='expired',updated_at=? WHERE company_id=? AND status='open'
                AND deadline_at!='' AND deadline_at<?""", (now.isoformat(), self.company_id, cutoff),
            )
            return int(cursor.rowcount or 0)

    # -- reading ------------------------------------------------------------------

    def _row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        row["tags"] = json.loads(row.pop("tags_json") or "[]")
        row["raw"] = json.loads(row.pop("raw_json") or "{}")
        row["match_reasons"] = json.loads(row.pop("match_reasons_json") or "[]")
        return row

    def opportunity(self, identifier: str) -> Optional[Dict[str, Any]]:
        rows = self.state.rows("SELECT * FROM funding_opportunities WHERE company_id=? AND opportunity_id=?", (self.company_id, identifier))
        return self._row(rows[0]) if rows else None

    def opportunities(
        self, categories: Optional[Iterable[str]] = None, jurisdiction: str = "", include_reviewed: bool = False,
        include_expired: bool = False, limit: int = 500,
    ) -> List[Dict[str, Any]]:
        clauses = ["company_id=?"]
        parameters: List[Any] = [self.company_id]
        chosen = [category for category in (categories or []) if category in CATEGORIES]
        if chosen:
            clauses.append("category IN ({})".format(",".join("?" for _ in chosen)))
            parameters.extend(chosen)
        if jurisdiction:
            clauses.append("jurisdiction=?")
            parameters.append(jurisdiction)
        if not include_reviewed:
            clauses.append("review_status NOT IN ('dismissed','not_eligible')")
        if not include_expired:
            clauses.append("status='open'")
        parameters.append(max(1, min(int(limit), 2000)))
        rows = self.state.rows(
            "SELECT * FROM funding_opportunities WHERE {} ORDER BY match_score DESC,first_seen_at DESC LIMIT ?".format(" AND ".join(clauses)),
            parameters,
        )
        return [self._row(row) for row in rows]

    def ask(
        self, question: str = "", category: str = "", jurisdiction: str = "", limit: int = 25, min_score: float = 0.0,
        include_reviewed: bool = False, now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Answer "what can we apply for?" from the stored radar, re-scored for the question."""
        current = now or datetime.now(timezone.utc)
        profile = self.profile()
        categories = [category] if category in CATEGORIES else infer_question_categories(question)
        terms = question_terms(question)
        results: List[Dict[str, Any]] = []
        for item in self.opportunities(categories or None, jurisdiction, include_reviewed, limit=2000):
            score, reasons, status = score_opportunity(item, profile, current, terms)
            if status != "open" or score < float(min_score):
                continue
            deadline = parse_datetime(item.get("deadline_at") or "")
            item["question_score"] = score
            item["question_reasons"] = reasons
            item["days_to_deadline"] = round((deadline - current).total_seconds() / 86400.0, 1) if deadline else None
            item["next_steps"] = self._next_steps(item)
            results.append(item)
        results.sort(key=lambda item: (-item["question_score"], item.get("deadline_at") or "9999", item["title"]))
        sources = self.sources()
        stale_cutoff = (current - timedelta(hours=48)).isoformat()
        stale = [source for source in sources if source["automatic"] and source["enabled"]
                 and (not source.get("last_fetched_at") or str(source["last_fetched_at"]) < stale_cutoff or source.get("last_status") != "ok")]
        counts: Dict[str, int] = {}
        highlights: Dict[str, List[Dict[str, Any]]] = {}
        for item in results:
            counts[item["category"]] = counts.get(item["category"], 0) + 1
            bucket = highlights.setdefault(item["category"], [])
            if len(bucket) < 5:
                bucket.append(item)
        return {
            "as_of": current.isoformat(), "company_id": self.company_id, "question": question,
            "categories": categories or list(CATEGORIES), "question_terms": terms,
            "profile_summary": {"legal_name": profile.get("legal_name"), "sector": profile.get("sector"),
                                "region": profile.get("region"), "size": profile.get("size"), "stage": profile.get("stage")},
            "profile_gaps": self.profile_gaps(profile),
            "results": results[: max(1, int(limit))], "total_matching": len(results), "counts_by_category": counts,
            "highlights_by_category": highlights if not categories else {},
            "freshness": [{"id": source["source_id"], "name": source["name"], "kind": source["kind"], "enabled": source["enabled"],
                           "last_fetched_at": source.get("last_fetched_at") or "", "last_status": source.get("last_status") or "never",
                           "last_error": source.get("last_error") or "", "items": source.get("last_item_count") or 0}
                          for source in sources if source["automatic"]],
            "stale_sources": [source["source_id"] for source in stale],
            "manual_sources": [{"id": source["source_id"], "name": source["name"], "url": source["url"], "kind": source["kind"],
                                "category": source["category"], "description": source.get("description") or "",
                                "last_changed_at": source.get("last_changed_at") or ""}
                               for source in sources if not source["automatic"]],
            "coverage": self.coverage(sources),
            "blind_spots": BLIND_SPOTS,
            "boundaries": "Read-only radar. No application, registration, payment, or message was sent. Verify eligibility on the source page before applying.",
        }

    def coverage(self, sources: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """Per category: how many sources feed it automatically, watch it, or are manual."""
        sources = sources if sources is not None else self.sources()
        result: Dict[str, Dict[str, Any]] = {category: {"automatic": 0, "watch": 0, "reference": 0, "producing": 0, "open_items": 0} for category in CATEGORIES}
        for source in sources:
            bucket = result[source["category"]]
            if source["kind"] == "reference":
                bucket["reference"] += 1
            elif source["kind"] == "watch":
                bucket["watch"] += 1
            else:
                bucket["automatic"] += 1
                if source.get("last_status") == "ok" and int(source.get("last_item_count") or 0) > 0:
                    bucket["producing"] += 1
        for row in self.state.rows(
            "SELECT category,COUNT(*) AS value FROM funding_opportunities WHERE company_id=? AND status='open' GROUP BY category", (self.company_id,),
        ):
            if row["category"] in result:
                result[row["category"]]["open_items"] = int(row["value"])
        for category, bucket in result.items():
            bucket["level"] = ("strong" if bucket["producing"] >= 2 and bucket["open_items"] >= 10 else
                               "moderate" if bucket["producing"] >= 1 and bucket["open_items"] >= 1 else
                               "manual_only" if bucket["reference"] and not bucket["automatic"] else "weak")
        return result

    @staticmethod
    def _next_steps(item: Dict[str, Any]) -> List[str]:
        steps = ["Open the source page and confirm eligibility, deadline, and required documents."]
        if item["category"] == "tender":
            steps.append("Check the notice documents (scope, bid bond, insurance, NEQ/RENA compliance) and decide go/no-go with the president.")
        elif item["category"] in ("grant", "loan", "equity", "program"):
            steps.append("Prepare the standard package: NEQ, financial statements, project description, budget, and quotes.")
        elif item["category"] == "tax_credit":
            steps.append("Send the program page to the accountant to confirm the fiscal-year claim.")
        elif item["category"] == "event":
            steps.append("Decide who attends; register only after human approval.")
        elif item["category"] == "news":
            steps.append("Locate the program page behind the announcement and add it to the radar profile keywords if relevant.")
        steps.append("Record the decision with funding-review (interested / applied / dismissed / not_eligible).")
        return steps

    def review(self, identifier: str, status: str, note: str = "", by: str = "") -> Dict[str, Any]:
        if status not in REVIEW_STATUSES:
            raise ValueError("Unsupported review status: {}".format(status))
        if not (by or "").strip():
            raise ValueError("An operator name is required to review an opportunity")
        current = self.opportunity(identifier)
        if not current:
            raise ValueError("Unknown opportunity: {}".format(identifier))
        timestamp = now_iso()
        with self.state.connect(immediate=True) as connection:
            connection.execute(
                """UPDATE funding_opportunities SET review_status=?,review_note=?,reviewed_by=?,reviewed_at=?,updated_at=?
                WHERE company_id=? AND opportunity_id=?""",
                (status, (note or "")[:1000], by, timestamp, timestamp, self.company_id, identifier),
            )
        self.state.record_audit("funding.opportunity.review", "funding_opportunity", identifier,
                                {"review_status": current["review_status"]}, {"review_status": status, "note": note}, actor=by, company_id=self.company_id)
        return self.opportunity(identifier) or {}

    # -- autopilot ----------------------------------------------------------------

    def radar_alerts(self, now: Optional[datetime] = None, window_days: int = 3) -> Iterable[Dict[str, Any]]:
        """Review-only alerts: strong new matches, changed watch pages, unreachable sources."""
        current = now or datetime.now(timezone.utc)
        profile = self.profile()
        threshold = float(profile.get("alert_min_score") or 55)
        since = (current - timedelta(days=window_days)).isoformat()
        rows = self.state.rows(
            """SELECT * FROM funding_opportunities WHERE company_id=? AND status='open' AND review_status='new'
            AND first_seen_at>=? AND match_score>=? ORDER BY match_score DESC LIMIT 40""",
            (self.company_id, since, threshold),
        )
        for row in rows:
            reasons = json.loads(row.get("match_reasons_json") or "[]")
            if row["category"] == "tender" and not any(reason.startswith(("core sector", "sector terms")) for reason in reasons):
                # A UNSPSC family alone covers roofing, culverts and web design;
                # only a named service match earns an interruption.
                continue
            deadline = parse_datetime(row.get("deadline_at") or "")
            urgent = bool(deadline) and (deadline - current) <= timedelta(days=10)
            yield {
                "case_key": "", "dedupe_key": "opportunity:{}".format(row["opportunity_id"]),
                "severity": "high" if urgent else "medium",
                "title": "Funding radar: {}".format(row["title"][:120]),
                "detail": "{} · {} · {}{} · score {} · {} · Review before applying; nothing has been submitted.".format(
                    row["category"], row["jurisdiction"], row["provider"] or "provider unknown",
                    " · deadline {}".format(deadline.date().isoformat()) if deadline else "", row["match_score"], row["url"]),
            }
        for source in self.sources():
            if source.get("last_changed_at") and str(source["last_changed_at"]) >= since:
                yield {
                    "case_key": "", "dedupe_key": "watch:{}:{}".format(source["source_id"], source.get("last_content_hash") or "")[:200],
                    "severity": "medium", "title": "Funding source changed: {}".format(source["name"][:100]),
                    "detail": "The watched page {} changed on {}. Open it to see whether a program, deadline, or intake changed.".format(
                        source["url"], str(source["last_changed_at"])[:10]),
                }
            if source["automatic"] and source["enabled"] and int(source.get("failure_count") or 0) >= 3:
                yield {
                    "case_key": "", "dedupe_key": "failure:{}:{}".format(source["source_id"], current.date().isoformat()),
                    "severity": "info", "title": "Funding source unreachable: {}".format(source["name"][:100]),
                    "detail": "{} consecutive failed scans ({}). The radar is blind to this source until it recovers.".format(
                        source.get("failure_count"), source.get("last_error") or "unknown error"),
                }

    # -- dashboard ----------------------------------------------------------------

    def workspace(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        current = now or datetime.now(timezone.utc)
        profile = self.profile()
        items = self.opportunities(include_reviewed=True, limit=800)
        for item in items:
            deadline = parse_datetime(item.get("deadline_at") or "")
            item["days_to_deadline"] = round((deadline - current).total_seconds() / 86400.0, 1) if deadline else None
        sources = self.sources()
        last_scan = self.state.rows(
            "SELECT MAX(completed_at) AS value FROM funding_scan_runs WHERE company_id=?", (self.company_id,)
        )[0]["value"]
        counts = {"all": len(items), "new": sum(1 for item in items if item["review_status"] == "new"),
                  "interested": sum(1 for item in items if item["review_status"] == "interested"),
                  "applied": sum(1 for item in items if item["review_status"] == "applied"),
                  "closing_soon": sum(1 for item in items if item["days_to_deadline"] is not None and 0 <= item["days_to_deadline"] <= 14)}
        return {"company_id": self.company_id, "as_of": current.isoformat(), "last_scan_at": last_scan or "",
                "coverage": self.coverage(sources), "blind_spots": BLIND_SPOTS,
                "profile": {key: value for key, value in profile.items() if not key.startswith("_")},
                "profile_gaps": self.profile_gaps(profile), "counts": counts, "opportunities": items, "sources": sources,
                "categories": list(CATEGORIES), "review_statuses": list(REVIEW_STATUSES)}


def format_answer_text(answer: Dict[str, Any]) -> str:
    """Plain-text rendering of ``FundingRadar.ask`` for terminals and chat."""
    lines = ["Funding radar — {} — as of {}".format(answer["company_id"], answer["as_of"][:16].replace("T", " "))]
    if answer.get("question"):
        lines.append("Question: {}".format(answer["question"]))
    lines.append("Categories: {} · {} matching, showing {}".format(", ".join(answer["categories"]), answer["total_matching"], len(answer["results"])))
    lines.append("")
    if not answer["results"]:
        lines.append("No open opportunity matches. Run funding-scan, widen the question, or lower --min-score.")
    for index, item in enumerate(answer["results"], 1):
        deadline = item.get("deadline_at") or ""
        lines.append("{:>2}. [{:>5}] {} — {}".format(index, item["question_score"], item["category"].upper(), item["title"]))
        lines.append("    {} · {}{}{}".format(item.get("provider") or "provider unknown", item["jurisdiction"],
                                               " · deadline {}".format(deadline[:10]) if deadline else "",
                                               " ({} d)".format(int(item["days_to_deadline"])) if item.get("days_to_deadline") is not None else ""))
        lines.append("    why: {}".format("; ".join(item["question_reasons"][:4])))
        lines.append("    {}".format(item["url"]))
        if item.get("review_status") and item["review_status"] != "new":
            lines.append("    review: {} {}".format(item["review_status"], item.get("review_note") or ""))
    highlights = answer.get("highlights_by_category") or {}
    if highlights:
        lines.append("")
        lines.append("Best per category:")
        for category in CATEGORIES:
            for item in highlights.get(category, [])[:3]:
                deadline = (item.get("deadline_at") or "")[:10]
                lines.append("  {:<10} [{:>5}] {}{}".format(category, item["question_score"], item["title"][:90],
                                                          " · deadline {}".format(deadline) if deadline else ""))
    lines.append("")
    if answer.get("stale_sources"):
        lines.append("Stale or failing sources (not scanned in 48h): {}".format(", ".join(answer["stale_sources"])))
    if answer.get("profile_gaps"):
        lines.append("Profile facts still unknown (affects eligibility): {}".format(", ".join(answer["profile_gaps"])))
    coverage = answer.get("coverage") or {}
    if coverage:
        lines.append("Coverage: " + " · ".join("{} {} ({} feeding, {} open)".format(category, value["level"], value["producing"], value["open_items"]) for category, value in coverage.items()))
    manual = answer.get("manual_sources") or []
    if manual:
        lines.append("Manual checks (not machine-readable): " + "; ".join("{} <{}>".format(item["name"], item["url"]) for item in manual[:14]))
    for spot in answer.get("blind_spots") or []:
        lines.append("Blind spot · {}: {} → {}".format(spot["area"], spot["why"], spot["action"]))
    lines.append(answer.get("boundaries") or "")
    return "\n".join(line for line in lines if line is not None)
