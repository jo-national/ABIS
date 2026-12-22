"""
hent_fondsprofiler.py — henter stamdata for de populære fonde fra justETF.

Skattestyrelsens fil siger kun, OM en fond står på positivlisten. Folk søger
også på tickerkode, og de vil vide, hvad fonden koster, og hvad den følger.
Det henter dette script for fondene i data/tekster.yml (populaere_fonde) og
gemmer det i data/fondsprofiler.json, som build_site.py læser.

Køres i hånden (fx en gang om måneden), ikke i den daglige kørsel:
    python pipeline/hent_fondsprofiler.py

Kun få opslag ad gangen og med pause imellem. Fejler en fond, beholdes den
tidligere hentede profil.
"""

from __future__ import annotations

import html
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parent.parent
TEKSTER = ROOT / "data" / "tekster.yml"
UD = ROOT / "data" / "fondsprofiler.json"
URL = "https://www.justetf.com/en/etf-profile.html?isin={isin}"
HEADERS = {"User-Agent": "Mozilla/5.0 (paapositivlisten.dk; manuel opdatering af fondsprofiler)",
           "Accept-Language": "en"}

# Børser i den rækkefølge, deres tickere vises: dem, danske investorer typisk
# handler på, først.
BOERS_ORDEN = ["XETRA", "London Stock Exchange", "Euronext Amsterdam", "Nasdaq Copenhagen",
               "Nasdaq Stockholm", "SIX Swiss Exchange", "Euronext Paris", "Borsa Italiana"]


def tekst(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def felt(t: str, etiket: str, mønster: str) -> str | None:
    m = re.search(re.escape(etiket) + r"\s+" + mønster, t)
    return m.group(1).strip() if m else None


def hent(isin: str) -> dict:
    r = requests.get(URL.format(isin=isin), headers=HEADERS, timeout=60)
    r.raise_for_status()
    s = r.text
    if isin not in s:
        raise ValueError("siden nævner ikke ISIN-koden")
    navn = re.search(r"<title>(.*?)\s*\|", s, re.S)
    t = tekst(re.sub(r"(?s)<script.*?</script>|<style.*?</style>", "", s))

    noteringer = []
    for række in re.findall(r'(?s)<tr data-testid="etf-trade-data-panel_row-[^"]*">(.*?)</tr>', s):
        celler = {k: tekst(v) for k, v in re.findall(
            r'(?s)data-testid="etf-trade-data-panel_row-[^"]*_(listing|trade-currency|ticker)">(.*?)</td>', række)}
        if celler.get("ticker") and celler["ticker"] != "-":
            noteringer.append({"boers": celler.get("listing", ""), "valuta": celler.get("trade-currency", ""),
                               "ticker": celler["ticker"]})
    noteringer.sort(key=lambda n: BOERS_ORDEN.index(n["boers"]) if n["boers"] in BOERS_ORDEN else 99)

    profil = {
        "navn": tekst(navn.group(1)) if navn else None,
        "indeks": felt(t, "Index", r"(.+?) Investment focus"),
        "ter": felt(t, "Total expense ratio", r"([\d.,]+%)"),
        "udbytte": felt(t, "Distribution policy", r"(Accumulating|Distributing)"),
        "replikering": felt(t, "Replication", r"(Physical|Synthetic)"),
        "hjemsted": felt(t, "Fund domicile", r"([A-Z][a-z]+(?: [A-Z][a-z]+)?) Fund Provider"),
        "valuta": felt(t, "Fund currency", r"([A-Z]{3})"),
        "startdato": felt(t, "Inception/ Listing Date", r"(\d{1,2} \w+ \d{4})"),
        "noteringer": noteringer,
        "kilde": URL.format(isin=isin),
        "hentet": datetime.now(timezone.utc).date().isoformat(),
    }
    mangler = [k for k in ("navn", "ter", "udbytte") if not profil[k]]
    if mangler:
        raise ValueError(f"kunne ikke aflæse {', '.join(mangler)}")
    return profil


def main() -> None:
    isins = yaml.safe_load(TEKSTER.read_text(encoding="utf-8")).get("populaere_fonde") or []
    gamle = json.loads(UD.read_text(encoding="utf-8")) if UD.exists() else {}
    nye, fejl = {}, []
    for i, isin in enumerate(isins):
        if i:
            time.sleep(2)
        try:
            nye[isin] = hent(isin)
            print(f"OK    {isin}  {nye[isin]['navn']}  "
                  f"{', '.join(n['ticker'] for n in nye[isin]['noteringer'][:3])}")
        except Exception as e:  # noqa: BLE001
            fejl.append(isin)
            if isin in gamle:
                nye[isin] = gamle[isin]
            print(f"FEJL  {isin}  {e}" + ("  (beholder tidligere profil)" if isin in gamle else ""))
    UD.write_text(json.dumps(nye, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nSkrev {UD} med {len(nye)} profiler. Fejl: {len(fejl)}")
    if fejl and len(fejl) == len(isins):
        sys.exit(1)


if __name__ == "__main__":
    main()
