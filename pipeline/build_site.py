"""
build_site.py — bygger hele det statiske website ud fra data/abis.json.

BASE_PATH: sitet ligger på jo-national.github.io/ABIS/ indtil et domæne er sat op.
Alle interne henvisninger får derfor et præfiks. Når domænet er på plads, sættes
BASE_PATH = "" og BASE_URL til domænet.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
import yaml
from pathlib import Path

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, select_autoescape

DK = ZoneInfo("Europe/Copenhagen")
MDR = ["januar", "februar", "marts", "april", "maj", "juni", "juli",
       "august", "september", "oktober", "november", "december"]


def dansk_dato(dt: datetime) -> str:
    dt = dt.astimezone(DK)
    return f"{dt.day}. {MDR[dt.month - 1]} {dt.year}"


def dansk_dato_tid_kort(dt: datetime) -> str:
    """Uden "(dansk tid)" - til det smalle statusbånd øverst."""
    dt = dt.astimezone(DK)
    return f"{dt.day}. {MDR[dt.month - 1]} {dt.year} kl. {dt:%H.%M}"


def dansk_dato_tid(dt: datetime) -> str:
    dt = dt.astimezone(DK)
    return f"{dt.day}. {MDR[dt.month - 1]} {dt.year} kl. {dt:%H.%M} (dansk tid)"

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "abis.json"
TEMPLATES = ROOT / "templates"
STATIC = ROOT / "static"
SITE = ROOT / "site"

BASE_PATH = ""
BASE_URL = "https://www.xn--ppositivlisten-lib.dk"


def bucket(navn: str, fid: str) -> str:
    first = (navn or fid)[0].lower()
    return first if first.isalpha() and first.isascii() else "0-9"


# Selskabsformen gentages i mange fondsnavne og fylder i søgeresultatets titel
# uden at hjælpe nogen med at genkende fonden. Fjernes kun i <title>.
SELSKABSFORM_PRAEFIKSER = ("investeringsforeningen ", "kapitalforeningen ")


def titelnavn(navn: str, maks: int = 35) -> str:
    """Kort fondsnavn til <title>: Google viser ca. 60-70 tegn, og ISIN og
    navnets begyndelse er det, folk genkender. Klippes ved et ordskifte."""
    for p in SELSKABSFORM_PRAEFIKSER:
        if navn.lower().startswith(p) and len(navn) > len(p):
            navn = navn[len(p):]
            break
    if len(navn) <= maks:
        return navn
    kort = navn[:maks].rsplit(" ", 1)[0].rstrip(" -–,.")
    return kort + "…"


# Ord, der indleder en andelsklasse og ikke et fondsnavn ("... - Class A Acc").
KLASSE_ORD = ("class", "klasse", "accumulating", "akkumulerende", "distributing", "udloddende", "kl", "ucits", "acc", "dist", "inc", "share", "units", "eur", "usd",
              "dkk", "gbp", "chf", "sek", "nok")
_STREG = re.compile(r"\s+[-–]\s+")


def titel_kerne(navn: str, udbyder: str = "Andre") -> str:
    """Fjerner paraplynavnet foran fonden ("Nordea 1 - Indian Equity Fund - BI - USD"
    -> "Nordea Indian Equity Fund - BI - USD"), så <title> viser den fond, folk leder
    efter. Udbyderens navn sættes foran, hvis det ellers forsvinder."""
    dele = _STREG.split(navn)
    if len(dele) < 2:
        return navn
    rest = dele[1:]
    # Korte forkortelser mellem paraply og fond ("RCGF - RobecoSAM ...") skal også væk.
    while len(rest) > 1 and len(rest[0]) <= 5 and rest[0].isupper():
        rest = rest[1:]
    foerste = rest[0].split()
    if (len(foerste) < 2 or (len(foerste[0]) <= 2 and len(foerste) < 3)
            or foerste[0].lower().strip("()") in KLASSE_ORD):
        return navn  # Første led er selve fonden, resten er andelsklassen.
    kerne = " - ".join(rest)
    if udbyder != "Andre" and udbyder.lower() not in kerne.lower():
        kerne = f"{udbyder} {kerne}"
    return kerne


def unikke_titelnavne(navne: dict[str, str], udbyder, maks: int = 40) -> dict[str, str]:
    """Kort navn til <title> for hver fond. Mange andelsklasser af samme fond fik før
    præcis samme titel bortset fra ISIN-koden ("Robeco Capital Growth Funds… (LU...)").
    Klippes navnene ens, beholdes i stedet begyndelsen og den slutning, der skiller
    netop denne andelsklasse ud ("Royal London Global… M USD Acc")."""
    kerner = {fid: titel_kerne(n, udbyder(n)) for fid, n in navne.items()}
    grupper: dict[str, list[str]] = {}
    for fid, k in kerner.items():
        grupper.setdefault(titelnavn(k, maks), []).append(fid)
    ud: dict[str, str] = {}
    for kort, fids in grupper.items():
        if len(fids) == 1:
            ud[fids[0]] = kort
            continue
        ordlister = {fid: kerner[fid].split() for fid in fids}
        for fid in fids:
            ord_ = ordlister[fid]
            andre = [o for g, o in ordlister.items() if g != fid]
            hale = next((" ".join(ord_[-k:]) for k in range(1, len(ord_))
                         if all(o[-k:] != ord_[-k:] for o in andre)), None)
            if not hale or len(hale) > 30:
                ud[fid] = kort
                continue
            hoved = titelnavn(kerner[fid], max(12, maks - len(hale) - 2)).rstrip("…")
            ud[fid] = f"{hoved}… {hale}"
    return ud


def aar_spaend(aar: list[int]) -> str:
    """[2020, 2021, 2024, 2025, 2026] -> "2020-2021, 2024-2026"."""
    dele, start = [], None
    for i, a in enumerate(sorted(aar)):
        if start is None:
            start = a
        if i + 1 == len(aar) or sorted(aar)[i + 1] != a + 1:
            dele.append(str(a) if a == start else f"{start}-{a}")
            start = None
    return ", ".join(dele)


def fonde_tal(n: int) -> str:
    """1 -> "1 fond", 138 -> "138 fonde", 1441 -> "1.441 fonde"."""
    return f"{n:,}".replace(",", ".") + (" fond" if n == 1 else " fonde")


def udbyder_slug(navn: str) -> str:
    s = navn.lower()
    for a, b in [("æ", "ae"), ("ø", "oe"), ("å", "aa"), ("ü", "u"), ("é", "e")]:
        s = s.replace(a, b)
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


LANDE = {"Ireland": "Irland", "Luxembourg": "Luxembourg", "Sweden": "Sverige", "Germany": "Tyskland",
         "France": "Frankrig", "Denmark": "Danmark", "Netherlands": "Holland", "Finland": "Finland",
         "Norway": "Norge", "Switzerland": "Schweiz", "United Kingdom": "Storbritannien"}
MAANEDER_EN = ["January", "February", "March", "April", "May", "June", "July", "August",
               "September", "October", "November", "December"]


def kortnavn(navn: str) -> str:
    """'iShares Core MSCI World UCITS ETF USD (Acc)' -> 'iShares Core MSCI World'."""
    kort = re.split(r"\s+UCITS\b", navn, maxsplit=1)[0].strip(" -")
    return kort or navn


def dansk_profil(p: dict) -> dict:
    """Fondsprofil fra justETF med danske betegnelser."""
    start = p.get("startdato") or ""
    m = re.match(r"(\d{1,2}) (\w+) (\d{4})", start)
    if m and m.group(2) in MAANEDER_EN:
        start = f"{int(m.group(1))}. {MDR[MAANEDER_EN.index(m.group(2))]} {m.group(3)}"
    # Euro-noteringen på XETRA først: det er dén, danske investorer typisk handler.
    p = {**p, "noteringer": sorted(p.get("noteringer", []),
                                   key=lambda n: (n["boers"] != "XETRA", n["valuta"] != "EUR"))}
    tickere = []
    for n in p.get("noteringer", []):
        if n["ticker"] not in tickere:
            tickere.append(n["ticker"])
    # Én række pr. børs og ticker (samme ticker i flere valutaer slås sammen).
    noteringer: dict[tuple, list] = {}
    for n in p.get("noteringer", []):
        noteringer.setdefault((n["boers"], n["ticker"]), []).append(n["valuta"])
    return {
        **p,
        "kortnavn": kortnavn(p["navn"]),
        "ter_da": (p.get("ter") or "").replace(".", ",").replace("%", " %"),
        "udbytte_da": {"Accumulating": "Akkumulerende (geninvesterer udbyttet)",
                       "Distributing": "Udloddende (udbetaler udbytte)"}.get(p.get("udbytte"), p.get("udbytte")),
        "udbytte_kort": {"Accumulating": "akkumulerende", "Distributing": "udloddende"}.get(p.get("udbytte"), ""),
        "replikering_da": {"Physical": "Fysisk", "Synthetic": "Syntetisk (swap)"}.get(
            p.get("replikering"), p.get("replikering")),
        "hjemsted_da": LANDE.get(p.get("hjemsted"), p.get("hjemsted")),
        "hjemsted_kode": {"Ireland": "Ireland (IE)", "Luxembourg": "Luxembourg (LU)"}.get(
            p.get("hjemsted"), p.get("hjemsted")),
        "startdato_da": start,
        "tickere": tickere,
        "noteringer_da": [{"boers": k[0], "ticker": k[1], "valuta": ", ".join(v)} for k, v in noteringer.items()],
    }


def dansk_liste(dele: list) -> str:
    dele = [str(d) for d in dele]
    return dele[0] if len(dele) == 1 else ", ".join(dele[:-1]) + " og " + dele[-1]


def historik_tekst(aar: list[int], aktuelt_aar: int, alle_aar: list[int], subjekt: str) -> str:
    """Én-to sætninger om fondens registreringshistorik, skrevet ud fra årene.
    Giver hver fondsside tekst, der er unik for netop den fond."""
    aar = sorted(aar)
    foerste_data = min(alle_aar)
    if not aar:
        return (f"{subjekt} har ikke stået på Skats positivliste i nogen af de indkomstår, "
                f"hjemmesiden har data for ({foerste_data}-{aktuelt_aar}).")
    if aktuelt_aar not in aar:
        tekst = f"{subjekt} var senest registreret for indkomståret {aar[-1]}"
        if len(aar) > 1:
            tekst += f" og har i alt været registreret i {len(aar)} indkomstår ({dansk_liste(aar)})"
        return tekst + "."
    # Seneste sammenhængende periode, der slutter i det aktuelle år.
    start = aktuelt_aar
    while start - 1 in aar:
        start -= 1
    tidligere = [a for a in aar if a < start]
    if start == foerste_data:
        return (f"{subjekt} har været registreret i alle {len(alle_aar)} indkomstår, "
                f"hjemmesiden har data for ({foerste_data}-{aktuelt_aar}).")
    if start == aktuelt_aar and not tidligere:
        return (f"{subjekt} er registreret for første gang for indkomståret {aktuelt_aar} "
                f"og har ikke været registreret i tidligere år, hjemmesiden har data for "
                f"(fra {foerste_data}).")
    if start == aktuelt_aar:
        tekst = f"{subjekt} er registreret igen for indkomståret {aktuelt_aar}"
    else:
        tekst = f"{subjekt} har været registreret uafbrudt siden indkomståret {start}"
    if tidligere:
        tekst += f" og var også registreret for {dansk_liste(tidligere)}"
    return tekst + "."


def aar_tekst(aar: list[int]) -> str:
    """[2022, 2023, 2024] -> "2022-2024"; huller vises: [2020, 2022, 2023] -> "2020, 2022-2023"."""
    dele, aar = [], sorted(aar)
    i = 0
    while i < len(aar):
        j = i
        while j + 1 < len(aar) and aar[j + 1] == aar[j] + 1:
            j += 1
        dele.append(str(aar[i]) if i == j else f"{aar[i]}-{aar[j]}")
        i = j + 1
    return ", ".join(dele)


# Ord i fondsnavnet, der bruges til at tælle typer på Ændringer-siden.
# Skattestyrelsens fil har ingen type-kolonne, så det er en optælling på navnet.
ETF_ORD = re.compile(r"\bETFs?\b", re.I)
EJENDOM_ORD = re.compile(r"real estate|propert|\breits?\b|ejendom", re.I)


def hjemland(hjemsted: str | None) -> str:
    """'Luxenbourg (LU)' -> 'Luxembourg'. Landekoden i parentes er pålidelig,
    landenavnet i filen er ikke altid stavet ens."""
    m = re.search(r"\(([A-Z]{2})\)", hjemsted or "")
    koder = {"IE": "Irland", "LU": "Luxembourg", "SE": "Sverige", "DE": "Tyskland",
             "FR": "Frankrig", "DK": "Danmark", "NL": "Holland", "FI": "Finland",
             "NO": "Norge", "CH": "Schweiz", "GB": "Storbritannien", "AT": "Østrig",
             "BE": "Belgien", "ES": "Spanien", "IT": "Italien", "LI": "Liechtenstein"}
    if m:
        return koder.get(m.group(1), m.group(1))
    return "Ikke oplyst"


def aendringstal(nye, fjernede, fonde, data, aktuelt_aar, udbyder) -> dict:
    """Optælling til Ændringer-siden: hvem kom til, hvem røg af, og hvordan
    listen har udviklet sig år for år. Alt tælles på Skattestyrelsens fil."""
    from collections import Counter
    forrige = aktuelt_aar - 1
    navn = lambda e, fid: e["navne"][0] if e["navne"] else fid
    u_nye = Counter(udbyder(n) for _, _, n in nye)
    u_fj = Counter(udbyder(n) for _, _, n in fjernede)
    labels = [l for l in set(u_nye) | set(u_fj) if l != "Andre"]
    labels.sort(key=lambda l: (-(u_nye[l] + u_fj[l]), l.lower()))
    pr_udbyder = [{"navn": l, "nye": u_nye[l], "udgaaet": u_fj[l],
                   "netto": u_nye[l] - u_fj[l]} for l in labels]
    andre = {"nye": u_nye["Andre"], "udgaaet": u_fj["Andre"],
             "netto": u_nye["Andre"] - u_fj["Andre"]}

    l_nye = Counter(hjemland(e.get("hjemsted")) for _, e, _ in nye)
    l_fj = Counter(hjemland(e.get("hjemsted")) for _, e, _ in fjernede)
    lande = sorted(set(l_nye) | set(l_fj), key=lambda l: (-(l_nye[l] + l_fj[l]), l))
    pr_land = [{"navn": l, "nye": l_nye[l], "udgaaet": l_fj[l]} for l in lande]

    def paa_listen(aar, regex=None):
        return sum(1 for fid, e in fonde.items() if aar in e["aar"]
                   and (regex is None or regex.search(navn(e, fid))))

    typer = []
    for etiket, rx in (("ETF i navnet", ETF_ORD),
                       ("Ejendomme i navnet", EJENDOM_ORD)):
        typer.append({"navn": etiket,
                      "nye": sum(1 for _, _, n in nye if rx.search(n)),
                      "udgaaet": sum(1 for _, _, n in fjernede if rx.search(n)),
                      "foer": paa_listen(forrige, rx), "nu": paa_listen(aktuelt_aar, rx)})

    # År for år. Kun år, hvor både året og året før har eget faneblad i den
    # aktuelle fil: ældre år findes kun i årskolonnen, og fonde, der allerede
    # var udgået dengang, står ikke nødvendigvis i filen.
    aeldste = data.get("aeldste_faneblad") or min(data["alle_aar"])
    historik = []
    for aar in range(aktuelt_aar, aeldste, -1):
        kom = sum(1 for e in fonde.values() if aar in e["aar"] and aar - 1 not in e["aar"])
        roeg = sum(1 for e in fonde.values() if aar - 1 in e["aar"] and aar not in e["aar"])
        historik.append({"aar": aar, "antal": data["antal_pr_aar"].get(str(aar), 0),
                         "nye": kom, "udgaaet": roeg, "netto": kom - roeg})

    foer = data["antal_pr_aar"].get(str(forrige), 0)
    nu = data["antal_pr_aar"].get(str(aktuelt_aar), 0)
    return {
        "nye": len(nye), "udgaaet": len(fjernede),
        "genoptaget": sum(1 for _, e, _ in nye if e.get("tidligere_aar")),
        "foer": foer, "nu": nu, "netto": nu - foer,
        "pct": round((nu - foer) / foer * 100, 1) if foer else None,
        "pr_udbyder": pr_udbyder, "andre": andre, "pr_land": pr_land,
        "typer": typer, "historik": historik,
    }


def aendrings_csv(nye, fjernede, udbyder) -> str:
    """Semikolon og BOM, så filen åbner rigtigt i dansk Excel."""
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    w.writerow(["status", "isin_eller_cvr", "navn", "udbyder_ud_fra_navn",
                "hjemland", "registrerede_indkomstaar"])
    for status, liste in (("ny", nye), ("udgaaet", fjernede)):
        for fid, e, navn in liste:
            st = "genoptaget" if status == "ny" and e.get("tidligere_aar") else status
            w.writerow([st, fid if e["type"] == "isin" else (e.get("cvr") or fid), navn,
                        "Ikke genkendt" if udbyder(navn) == "Andre" else udbyder(navn),
                hjemland(e.get("hjemsted")), aar_tekst(e["aar"])])
    return buf.getvalue()


def main() -> None:
    data = json.loads(DATA.read_text(encoding="utf-8"))
    fonde: dict = data["fonde"]
    aktuelt_aar: int = data["seneste_indkomstaar"]

    # Fondsprofiler (ticker, omkostninger, indeks) for de populære fonde,
    # hentet med hent_fondsprofiler.py. Populære fonde, som Skattestyrelsen
    # ikke har på listen (fx Vanguard), får en side med et "Nej"-svar.
    prof_fil = ROOT / "data" / "fondsprofiler.json"
    profiler = ({k: dansk_profil(v) for k, v in json.loads(prof_fil.read_text(encoding="utf-8")).items()}
                if prof_fil.exists() else {})
    for isin, p in profiler.items():
        if isin not in fonde:
            fonde[isin] = {"type": "isin", "navne": [p["navn"]], "aar": [], "lei": None, "cvr": None,
                           "hjemsted": p.get("hjemsted_kode"), "kontrolciffer_fejl": False,
                           "ikke_i_fil": True}

    def tusind(n):
        """Dansk tusindtalsseparering: 5303 -> 5.303"""
        try:
            return f"{int(n):,}".replace(",", ".")
        except (ValueError, TypeError):
            return str(n)

    env = Environment(
        loader=FileSystemLoader(TEMPLATES),
        autoescape=select_autoescape(["html"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["tusind"] = tusind
    env.filters["titelnavn"] = titelnavn

    # Redigerbare tekster (data/tekster.yml) - rettes direkte på GitHub,
    # hvorefter workflowet genbygger sitet. Se instruktionen i filen.
    tekster = yaml.safe_load((ROOT / "data" / "tekster.yml").read_text(encoding="utf-8"))

    # Udbyder-genkendelse: oversætter fondsnavne til de brands, folk søger på.
    # Kurateret og konservativ - kun mappinger vi er sikre på. Alt andet -> "Andre".
    # Rækkefølgen betyder noget: mere specifikke tokens først.
    UDBYDER_REGLER = [
        ("iShares",         ["ISHARES"]),
        ("BlackRock",       ["BLACKROCK", "BGF", "BSF"]),  # BGF/BSF = BlackRock-fondsparaplyer
        ("Xtrackers",       ["XTRACKERS"]),
        ("DWS",             ["DWS"]),
        ("JPMorgan",        ["JPMORGAN", "JPM ", "J.P. MORGAN", "J P MORGAN"]),
        ("Amundi",          ["AMUNDI", "LYXOR"]),
        ("Robeco",          ["ROBECO", "RCGF"]),  # RCGF = Robeco Capital Growth Funds
        ("Nordea",          ["NORDEA"]),
        ("Vanguard",        ["VANGUARD"]),
        ("Global X",        ["GLOBAL X", "GLOBALX"]),
        ("VanEck",          ["VANECK", "VAN ECK"]),
        ("WisdomTree",      ["WISDOMTREE", "WISDOM TREE"]),
        ("Wellington",      ["WELLINGTON"]),
        ("PGIM",            ["PGIM"]),
        ("Schroders",       ["SCHRODER"]),
        ("Legal & General", ["LEGAL & GENERAL", "LEGAL AND GENERAL", "L&G"]),
        ("M&G",             ["M&G"]),
        ("Fidelity",        ["FIDELITY"]),
        ("Fundsmith",       ["FUNDSMITH"]),
        ("T. Rowe Price",   ["T. ROWE", "T ROWE", "T.ROWE"]),
        ("Danske Invest",   ["DANSKE INVEST", "DANSKE"]),
        ("Sparinvest",      ["SPARINVEST", "SPARINDEX"]),
        ("BankInvest",      ["BANKINVEST", "BANK INVEST"]),
        ("Maj Invest",      ["MAJ INVEST", "MAJINVEST"]),
        ("Sydinvest",       ["SYDINVEST"]),
        ("SEB",             ["SEB ", "SEBINVEST"]),
        ("Handelsbanken",   ["HANDELSBANKEN"]),
        ("UBS",             ["UBS "]),
        ("Invesco",         ["INVESCO"]),
        ("HSBC",            ["HSBC"]),
        ("State Street",    ["STATE STREET", "SPDR"]),
        ("Franklin",        ["FRANKLIN"]),
        ("Columbia",        ["COLUMBIA THREADNEEDLE", "THREADNEEDLE"]),
        ("Pictet",          ["PICTET"]),
        ("Jupiter",         ["JUPITER"]),
        ("Royal London",    ["ROYAL LONDON"]),
        ("Julius Baer",     ["JULIUS BAER", "JULIUS BÄR"]),
        ("GAM",             ["MULTICOOPERATION", " GAM "]),  # Multicooperation SICAV = GAM-paraply
        ("Polar Capital",   ["POLAR CAPITAL"]),
        ("Stewart Investors", ["STEWART INVESTORS"]),
        ("Baillie Gifford", ["BAILLIE GIFFORD"]),
        ("First Trust",     ["FIRST TRUST"]),
        ("UBP",             ["UBAM", "UNION BANCAIRE"]),
        ("FSSA",            ["FSSA"]),
        ("Skagen",          ["SKAGEN"]),
        ("Storebrand",      ["STOREBRAND"]),
        ("Montanaro",       ["MONTANARO"]),
        ("Harrington Cooper", ["HARRINGTON COOPER"]),
        ("GIB AM",          ["GIB AM"]),
        ("Wealth Invest",   ["WEALTH INVEST"]),
        ("PortfolioManager", ["PORTFOLIOMANAGER"]),
        ("Falcon",          ["FALCON"]),
        ("Lån & Spar",      ["LÅN & SPAR"]),
        ("Abcedo",          ["ABCEDO"]),
        ("ValueInvest",     ["VALUEINVEST"]),
        ("K Invest",        [" K INVEST"]),
        ("Knightsbridge",   ["KNIGHTSBRIDGE"]),
        ("C WorldWide",     ["C WORLDWIDE"]),
        ("Formuepleje",     ["FORMUEPLEJE"]),
        ("Nykredit",        ["NYKREDIT"]),
        ("Jyske Invest",    ["JYSKE"]),
        ("Grünbaum",        ["GRÜNBAUM", "GRUNBAUM"]),
    ]

    def udbyder(navn: str) -> str:
        if not navn:
            return "Andre"
        n = " " + navn.upper() + " "
        for label, tokens in UDBYDER_REGLER:
            for t in tokens:
                if t in n:
                    return label
        return "Andre"

    env.filters["udbyder"] = udbyder
    env.filters["fonde_tal"] = fonde_tal
    env.filters["aar_spaend"] = aar_spaend
    # "2026-11-04" -> "4. november 2026"
    env.filters["dansk_dato"] = lambda iso: dansk_dato(datetime.fromisoformat(iso).replace(tzinfo=DK))

    # Udbydersider ("Er Amundi på Skats positivliste?"). Én side pr. udbyder i
    # UDBYDER_REGLER. Navnet, folk søger på, kan afvige fra reglens etiket.
    UDBYDER_VISNING = {
        "State Street": "SPDR (State Street)",
        "Sparinvest": "Sparindex og Sparinvest",
        "BlackRock": "BlackRock (BGF og BSF)",
        "UBP": "UBP (UBAM)",
    }
    # Afsnit på Viden-siden, der forklarer netop denne udbyders fravær.
    UDBYDER_VIDEN = {"Vanguard": "vanguard"}
    regel_tokens = dict(UDBYDER_REGLER)
    pr_udbyder: dict[str, list] = {label: [] for label, _ in UDBYDER_REGLER}
    for fid, e in fonde.items():
        u = udbyder(e["navne"][0] if e["navne"] else fid)
        if u != "Andre":
            pr_udbyder[u].append(fid)

    def navn_findes(label: str) -> bool:
        """Står udbyderens navn i NOGET registreret navn (også tidligere navne)?"""
        return any(t in " " + n.upper() + " "
                   for e in fonde.values() for n in e["navne"] for t in regel_tokens[label])

    udbydere = []
    for label, tokens in UDBYDER_REGLER:
        fids = pr_udbyder[label]
        # Ingen fonde under udbyderen, men navnet optræder et andet sted (fx som
        # tidligere navn eller under en mere specifik regel): så kan vi ikke
        # ærligt skrive "ingen fonde" - siden udelades.
        if not fids and navn_findes(label):
            continue
        udbydere.append({
            "label": label,
            "navn": UDBYDER_VISNING.get(label, label),
            "slug": udbyder_slug(label),
            "tokens": [t.strip() for t in tokens],
            "paa": sum(1 for f in fids if aktuelt_aar in fonde[f]["aar"]),
            "ialt": len(fids),
            "viden": UDBYDER_VIDEN.get(label),
        })
    udbydere.sort(key=lambda u: (-u["paa"], -u["ialt"], u["navn"].lower()))
    udbyder_af = {u["label"]: u for u in udbydere}
    kilde = data["kilde"]

    # Tidsstempler til statuslinje og metodeside.
    hentet_dt = datetime.fromisoformat(kilde["hentet_utc"])
    lc_fil = ROOT / "data" / "last_checked.json"
    if lc_fil.exists():
        lc = json.loads(lc_fil.read_text(encoding="utf-8"))
        tjekket_dt = datetime.fromisoformat(lc["checked_at_utc"])
    else:
        tjekket_dt = hentet_dt

    # Kun ÉN brugervendt "senest opdateret"-dato på hele sitet: den officielle
    # offentliggørelsesdato, som Skattestyrelsen selv angiver på siden. Filens rå
    # HTTP Last-Modified-header bruges bevidst IKKE, da den (serverens
    # upload-tidsstempel) rutinemæssigt afviger fra offentliggørelsesdatoen og
    # ville fremstå som en modstridende dato. Én kilde, samme dato overalt.
    # Skattestyrelsen har skiftet mellem at oplyse en offentliggørelsesdato og
    # en gyldighedsdato ("gældende pr. ..."). Mangler begge, ved vi kun, at
    # listen fandtes, da vi hentede den.
    if kilde.get("offentliggjort_tekst"):
        senest_opdateret = f"den {kilde['offentliggjort_tekst']}"
        liste_stempel = f"opdateret {kilde['offentliggjort_tekst']}"
        listeversion = f"listeversion offentliggjort den {kilde['offentliggjort_tekst']}"
    elif kilde.get("gaeldende_tekst"):
        senest_opdateret = f"(gældende pr. {kilde['gaeldende_tekst']})"
        liste_stempel = f"gældende pr. {kilde['gaeldende_tekst']}"
        listeversion = f"listen gældende pr. {kilde['gaeldende_tekst']}"
    else:
        senest_opdateret = f"senest den {dansk_dato(hentet_dt)}"
        liste_stempel = f"hentet {dansk_dato(hentet_dt)}"
        listeversion = f"listen hentet den {dansk_dato(hentet_dt)}"

    ctx = {
        "aktuelt_aar": aktuelt_aar,
        "sidst_tjekket": dansk_dato_tid(tjekket_dt),
        "sidst_tjekket_kort": dansk_dato_tid_kort(tjekket_dt),
        "hentet_dansk": dansk_dato_tid(hentet_dt),
        "senest_opdateret": senest_opdateret,
        "tekster": tekster,
        "liste_stempel": liste_stempel,
        "aeldste_ark": data.get("aeldste_faneblad"),
        "listeversion": listeversion,
        "alle_aar": data["alle_aar"],
        "kilde": kilde,
        "antal_pr_aar": data["antal_pr_aar"],
        "antal_fonde": len(fonde),
        "antal_uden_isin": data["antal_uden_isin"],
        # Til Om-siden: hvor mange fondssider der også viser tal fra justETF.
        "antal_profiler": len(profiler),
        "antal_profiler_ikke_i_fil": sum(1 for i in profiler if fonde[i].get("ikke_i_fil")),
        "profiler_hentet": max((p.get("hentet") or "" for p in profiler.values()), default=""),
        # Til Viden-siden: teksten om Vanguard og amerikanske ETF'er skifter
        # automatisk, hvis de en dag kommer på listen.
        "antal_vanguard": sum(1 for e in fonde.values() if aktuelt_aar in e["aar"]
                              and any(udbyder(n) == "Vanguard" for n in e["navne"])),
        "antal_us_isin": sum(1 for fid, e in fonde.items() if aktuelt_aar in e["aar"]
                             and e["type"] == "isin" and fid.startswith("US")),
        "base_url": BASE_URL,
        "base_path": BASE_PATH,
        "udbydere": udbydere,
        "forside_udbydere": [udbyder_af[l] for l in tekster.get("forside_udbydere") or []
                             if l in udbyder_af],
        # Listen for næste indkomstår udkommer typisk i december. Indtil nytår
        # gælder det indeværende års liste stadig, og det skal siderne sige.
        # Sitet bygges dagligt, så det forsvinder af sig selv 1. januar.
        "overgang_aar": (aktuelt_aar - 1
                         if datetime.now(DK).year < aktuelt_aar else None),
    }

    # Ændringer siden forrige listeversion (beregnes i parse.py).
    ae = data.get("seneste_aendring")
    if ae:
        m = re.match(r"([a-zæøå]+)-(\d{4})", ae["forrige_fil"])
        ctx["aendring"] = {
            "nyt_indkomstaar": ae["nyt_indkomstaar"],
            # Filnavnet er ikke altid "<måned>-<år>-..." - så bruges hentedatoen.
            "forrige_navn": (f"{m.group(1)} {m.group(2)}-listen" if m
                             else "listen hentet " + dansk_dato(
                                 datetime.fromisoformat(ae["forrige_dato"]).replace(tzinfo=DK))
                             if ae.get("forrige_dato") else ae["forrige_fil"]),
            "tilfoejet": sorted(
                ((f, fonde[f], fonde[f]["navne"][0] if fonde[f]["navne"] else f)
                 for f in ae["tilfoejet"] if f in fonde), key=lambda t: t[2].lower()),
            # En fjernet fond kan mangle helt i den nye fil - så har den ingen side.
            "fjernet": sorted(
                ((f, fonde.get(f), ae["fjernet_navne"].get(f, f)) for f in ae["fjernet"]),
                key=lambda t: t[2].lower()),
        }

    if SITE.exists():
        shutil.rmtree(SITE)
    SITE.mkdir(parents=True)
    shutil.copytree(STATIC, SITE / "static")

    # Sitemap-poster: (sti, prioritet). lastmod sættes samlet nedenfor til
    # den dato sitets data sidst blev bygget (hentedatoen for Skats fil).
    # Prioritet styrer, hvad Google crawler først, når budgettet er knapt:
    # forside > aktive fonde > oversigts-/videnssider > udgåede fonde.
    lastmod_iso = hentet_dt.astimezone(ZoneInfo("Europe/Copenhagen")).date().isoformat()
    urls: list[tuple[str, str]] = [("/", "1.0")]
    # Udvalg af kendte ETF'er på forsiden (redigeres i data/tekster.yml).
    # ISIN-koder, der ikke findes i data, springes stille over.
    kendte_fonde = [(i, fonde[i], fonde[i]["navne"][0] if fonde[i]["navne"] else i, profiler.get(i))
                    for i in (tekster.get("populaere_fonde") or tekster.get("forside_kendte_fonde") or [])
                    if i in fonde]
    (SITE / "index.html").write_text(
        env.get_template("index.html").render(kendte_fonde=kendte_fonde, **ctx), encoding="utf-8"
    )

    # Relaterede fonde: samme udbyder (eller samme første ord i navnet, hvis
    # udbyderen ikke genkendes), rangeret efter hvor meget af navnet de deler -
    # så andre andelsklasser af samme fond kommer først. Navne, der ligner
    # hinanden, ligger tæt i alfabetisk orden, så det er nok at se på naboerne.
    # Giver hver fondsside unikt indhold og Google flere veje ind til siderne.
    ANTAL_RELATEREDE = 6
    navn_af = {fid: (e["navne"][0] if e["navne"] else fid) for fid, e in fonde.items()}
    alfabetisk = sorted(fonde, key=lambda f: navn_af[f].lower())
    grupper: dict[str, list] = {}
    for fid in alfabetisk:
        u = udbyder(navn_af[fid])
        noegle = u if u != "Andre" else "ord:" + navn_af[fid].split()[0].lower()
        grupper.setdefault(noegle, []).append(fid)
    plads = {fid: i for i, fid in enumerate(alfabetisk)}
    plads_i_gruppe = {fid: i for g in grupper.values() for i, fid in enumerate(g)}

    def naermeste(fid: str, kandidater: list) -> list:
        i = plads_i_gruppe[fid]
        vindue = kandidater[max(0, i - 15):i] + kandidater[i + 1:i + 16]
        n = navn_af[fid].lower()
        return sorted(
            vindue,
            key=lambda f: (-len(os.path.commonprefix([n, navn_af[f].lower()])),
                           aktuelt_aar not in fonde[f]["aar"], navn_af[f].lower()),
        )[:ANTAL_RELATEREDE]

    def relaterede(fid: str) -> tuple[str, list]:
        u = udbyder(navn_af[fid])
        noegle = u if u != "Andre" else "ord:" + navn_af[fid].split()[0].lower()
        valgte = naermeste(fid, grupper[noegle])
        if u != "Andre" and valgte:
            overskrift = f"Andre fonde fra {u}"
        else:
            overskrift = "Fonde med lignende navne"
            if len(valgte) < ANTAL_RELATEREDE:
                i = plads[fid]
                for f in alfabetisk[max(0, i - 3):i] + alfabetisk[i + 1:i + 4]:
                    if f not in valgte and len(valgte) < ANTAL_RELATEREDE:
                        valgte.append(f)
        return overskrift, [(f, fonde[f], navn_af[f]) for f in valgte]

    tpl_fond = env.get_template("fond.html")
    titelnavne = unikke_titelnavne(
        {fid: navn_af[fid] for fid, e in fonde.items() if e["type"] == "isin" or e.get("cvr")},
        udbyder, maks=36)
    buckets: dict[str, list] = {}
    for fid, e in fonde.items():
        navn = navn_af[fid]
        rel_overskrift, rel = relaterede(fid)
        d = SITE / "fond" / fid
        d.mkdir(parents=True, exist_ok=True)
        d.joinpath("index.html").write_text(
            tpl_fond.render(fid=fid, fond=e, navn=navn, bogstav=bucket(navn, fid),
                            paa_listen_nu=aktuelt_aar in e["aar"],
                            historik=historik_tekst(e["aar"], aktuelt_aar, data["alle_aar"],
                                                    "Fonden" if e["type"] == "isin" else "Selskabet"),
                            relaterede_overskrift=rel_overskrift, relaterede=rel,
                            udbyder_side=udbyder_af.get(udbyder(navn)),
                            titel_navn=titelnavne.get(fid, titelnavn(navn, 46)),
                            profil=profiler.get(fid), **ctx),
            encoding="utf-8",
        )
        # Fonde der er på listen i år prioriteres over historiske/udgåede.
        prio = "0.8" if aktuelt_aar in e["aar"] else "0.4"
        urls.append((f"/fond/{fid}/", prio))
        buckets.setdefault(bucket(navn, fid), []).append((fid, e, navn))

    tpl_idx = env.get_template("fonde_indeks.html")
    (SITE / "fonde").mkdir(exist_ok=True)
    keys = sorted(buckets)
    for k in keys:
        items = sorted(buckets[k], key=lambda x: x[2].lower())
        (SITE / "fonde" / f"{k}.html").write_text(
            tpl_idx.render(bogstav=k, alle_bogstaver=keys, fonde=items, **ctx), encoding="utf-8"
        )
        urls.append((f"/fonde/{k}.html", "0.6"))

    # Udbydersider og oversigten over dem.
    tpl_udb = env.get_template("udbyder.html")
    for u in udbydere:
        fids = sorted(pr_udbyder[u["label"]], key=lambda f: navn_af[f].lower())
        d = SITE / "udbyder" / u["slug"]
        d.mkdir(parents=True, exist_ok=True)
        d.joinpath("index.html").write_text(
            tpl_udb.render(
                u=u,
                paa_listen=[(f, fonde[f], navn_af[f]) for f in fids if aktuelt_aar in fonde[f]["aar"]],
                tidligere=[(f, fonde[f], navn_af[f]) for f in fids
                           if fonde[f]["aar"] and aktuelt_aar not in fonde[f]["aar"]],
                aldrig=[(f, fonde[f], navn_af[f]) for f in fids if fonde[f].get("ikke_i_fil")],
                **ctx),
            encoding="utf-8",
        )
        urls.append((f"/udbyder/{u['slug']}/", "0.7"))
    (SITE / "udbydere.html").write_text(
        env.get_template("udbydere.html").render(**ctx), encoding="utf-8"
    )
    urls.append(("/udbydere.html", "0.7"))

    for page in ("om", "metode"):
        (SITE / f"{page}.html").write_text(
            env.get_template(f"{page}.html").render(**ctx), encoding="utf-8"
        )
        urls.append((f"/{page}.html", "0.6"))

    # Ændringsside: nye og udgåede fonde ift. forrige indkomstår.
    forrige_aar = aktuelt_aar - 1
    nye, fjernede = [], []
    for fid, e in fonde.items():
        navn = e["navne"][0] if e["navne"] else fid
        if aktuelt_aar in e["aar"] and forrige_aar not in e["aar"]:
            # Genoptaget = har været registreret i et år før det forrige.
            e2 = dict(e, tidligere_aar=any(y < forrige_aar for y in e["aar"]))
            nye.append((fid, e2, navn))
        elif forrige_aar in e["aar"] and aktuelt_aar not in e["aar"]:
            fjernede.append((fid, e, navn))
    nye.sort(key=lambda t: t[2].lower())
    fjernede.sort(key=lambda t: t[2].lower())
    tal = aendringstal(nye, fjernede, fonde, data, aktuelt_aar, udbyder)
    # Tallene som fil, så andre kan bruge og henvise til dem.
    csv_navn = f"aendringer-{aktuelt_aar}.csv"
    (SITE / csv_navn).write_text(
        aendrings_csv(nye, fjernede, udbyder), encoding="utf-8-sig")
    (SITE / "aendringer.html").write_text(
        env.get_template("aendringer.html").render(
            nye=nye, fjernede=fjernede, forrige_aar=forrige_aar, tal=tal,
            csv_navn=csv_navn, **ctx
        ),
        encoding="utf-8",
    )
    urls.append(("/aendringer.html", "0.7"))

    # "Er min fond røget af listen?": samme udgåede fonde som på Ændringer,
    # med årene fonden har været registreret i.
    (SITE / "roeget-af-listen.html").write_text(
        env.get_template("roeget_af.html").render(
            fjernede=[(fid, e, navn, aar_tekst(e["aar"])) for fid, e, navn in fjernede],
            forrige_aar=forrige_aar, **ctx),
        encoding="utf-8",
    )
    urls.append(("/roeget-af-listen.html", "0.7"))

    # Søgeindeks: [id, primærnavn, på-listen-nu, [øvrige navne]]
    indeks = [
        [fid, (e["navne"][0] if e["navne"] else fid),
         1 if aktuelt_aar in e["aar"] else 0,
         e["navne"][1:] + (profiler[fid]["tickere"] if fid in profiler else [])]
        for fid, e in fonde.items()
    ]
    (SITE / "sogeindeks.json").write_text(
        json.dumps(indeks, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )

    sm = ['<?xml version="1.0" encoding="UTF-8"?>',
          '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    sm += [
        f"<url><loc>{BASE_URL}{u}</loc>"
        f"<lastmod>{lastmod_iso}</lastmod>"
        f"<priority>{prio}</priority></url>"
        for u, prio in urls
    ]
    sm.append("</urlset>")
    (SITE / "sitemap.xml").write_text("\n".join(sm), encoding="utf-8")

    # 404-side (GitHub Pages viser automatisk /404.html ved døde links).
    # Bevidst IKKE i sitemap - den skal ikke indekseres.
    (SITE / "404.html").write_text(
        env.get_template("404.html").render(**ctx), encoding="utf-8"
    )
    # Browsere beder automatisk om /favicon.ico i roden.
    shutil.copy(STATIC / "favicon.ico", SITE / "favicon.ico")

    # Host den aktuelle kildefil, så "benytter lige nu filen X" kan være et
    # dybdelink. Vi tager den NYESTE arkiverede version af netop det filnavn,
    # sitet kører på - så linket altid matcher det viste filnavn.
    # Alle arkiverede filer udgives under deres oprindelige navn (nyeste version
    # vinder ved navnesammenfald), så links til en tidligere fil aldrig dør.
    (SITE / "kilde").mkdir(exist_ok=True)
    for raa in sorted((ROOT / "data" / "raw").glob("*.xlsx")):
        shutil.copy(raa, SITE / "kilde" / raa.name.split("_", 1)[1])
    (SITE / "CNAME").write_text("www.xn--ppositivlisten-lib.dk\n", encoding="utf-8")   
    (SITE / "robots.txt").write_text(
        f"User-agent: *\nAllow: /\nSitemap: {BASE_URL}/sitemap.xml\n", encoding="utf-8"
    )
    print(f"Byggede {len(urls)} sider ({len(fonde)} fondssider, heraf {data['antal_uden_isin']} uden ISIN).")


if __name__ == "__main__":
    main()
