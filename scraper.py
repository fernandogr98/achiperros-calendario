"""Genera el calendario (docs/achiperros.ics), el detalle de partidos y las estadísticas de ACHIPERROS FC."""
import hashlib
import json
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import requests
from bs4 import BeautifulSoup

import google_sync
import stats

TEAM_ID = 2538202
TEAM_NAME = "ACHIPERROS FC"
BASE = "https://www.competize.com/es"
TEAM_URL = f"{BASE}/team/view/{TEAM_ID}-achiperros-fc"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130 Safari/537.36"
DURATION = timedelta(hours=1)
ALARM_BEFORE = "-PT1H"

ROOT = Path(__file__).parent
CACHE_FILE = ROOT / "competitions_cache.json"
DETAILS_FILE = ROOT / "docs" / "matches.json"
OUT_FILE = ROOT / "docs" / "achiperros.ics"
STATS_FILE = ROOT / "docs" / "stats.json"

MONTHS = {"ene": 1, "feb": 2, "mar": 3, "abr": 4, "may": 5, "jun": 6,
          "jul": 7, "ago": 8, "sep": 9, "oct": 10, "nov": 11, "dic": 12}


def season_start(today: date) -> date:
    """La temporada arranca en agosto: 26/27 = desde 1-ago-2026."""
    year = today.year if today.month >= 8 else today.year - 1
    return date(year, 8, 1)


def parse_date(text: str):
    """'30 Sep 26,  22:15' -> datetime (hora local de Madrid)."""
    m = re.match(r"(\d{1,2})\s+(\w{3})\w*\s+(\d{2,4}),?\s+(\d{1,2}):(\d{2})", text.strip())
    if not m:
        return None
    d, mon, y, hh, mm = m.groups()
    y = int(y) + (2000 if len(y) == 2 else 0)
    return datetime(y, MONTHS[mon.lower()], int(d), int(hh), int(mm))


class BlockedByCompetize(RuntimeError):
    """Competize ha respondido con su desafío anti-bots (AWS WAF)."""


def _check_blocked(r: requests.Response) -> None:
    if r.headers.get("x-amzn-waf-action") or (r.status_code == 202 and not r.content):
        raise BlockedByCompetize(f"Competize bloquea el acceso automático (HTTP {r.status_code}, "
                                 f"waf={r.headers.get('x-amzn-waf-action', '-')})")


def fetch_fixtures(session: requests.Session, team_id: int | str = TEAM_ID) -> str:
    """Página del equipo con todos sus partidos (próximos y resultados) en el HTML.

    Competize rediseñó la web (dic-2026): el endpoint AJAX `ajaxFilterMatchesTab` ya no
    existe (404). Ahora la pestaña de partidos se renderiza en el servidor, dentro de la
    propia página del equipo (secciones `data-tabs="matches"` y `data-tabs="results"`).
    """
    url = f"{BASE}/team/view/{team_id}"
    r = session.get(url, timeout=30)
    _check_blocked(r)
    r.raise_for_status()
    return r.text


def _year_for(month: int, since: date) -> int:
    """Año del partido: la temporada arranca en agosto (26/27 = ago-2026..jul-2027)."""
    return since.year if month >= since.month else since.year + 1


def _parse_short_date(text: str, since: date) -> datetime | None:
    """'Miércoles 13 Ene' / 'Mar 22 Dic' -> datetime (hora 00:00, año inferido por temporada)."""
    m = re.search(r"(\d{1,2})\s+(\w{3})", text)
    if not m:
        return None
    mon = m.group(2).lower()[:3]
    if mon not in MONTHS:
        return None
    month = MONTHS[mon]
    return datetime(_year_for(month, since), month, int(m.group(1)))


def _split_vs(text: str) -> tuple[str, str]:
    """'ACHIPERROS FC vs BETA - PUBLIX CF' -> (local, visitante)."""
    parts = re.split(r"\s+vs\s+", text.strip(), maxsplit=1)
    return (parts[0].strip(), parts[1].strip()) if len(parts) == 2 else (text.strip(), "")


def _parse_eyebrow(text: str) -> tuple[str, str]:
    """'FÚTBOL 7 LABORAL 26/27, Jornada 10, victoria' -> (competición, 'Jornada 10')."""
    comp, _, rest = text.partition(", ")
    md = ""
    mm = re.search(r"Jornada\s+\d+", rest)
    if mm:
        md = mm.group(0)
    return comp.strip(), md


def parse_matches(html: str) -> list[dict]:
    """Partidos de un equipo desde la página nueva de Competize (server-side rendering).

    Lee dos secciones: `data-tabs="matches"` (partidos por jugar, con hora e instalación)
    y `data-tabs="results"` (resultados, con marcador pero sin hora).
    """
    soup = BeautifulSoup(html, "html.parser")
    since = season_start(date.today())
    matches: list[dict] = []
    seen: set[str] = set()

    def _add(mid, url, start, home, away, score, matchday, group, venue, postponed):
        if not mid or mid in seen or start is None or not home:
            return
        seen.add(mid)
        matches.append({
            "id": mid, "url": url, "start": start, "matchday": matchday, "group": group,
            "home": home, "away": away, "score": score, "venue": venue, "postponed": postponed,
        })

    # --- Partidos por jugar (próximos) ---
    sec = soup.select_one('section[data-tabs="matches"]')
    for card in (sec.select(".team-page__match") if sec else []):
        link = card.select_one(".team-page__versus a")
        if not link:
            continue
        mm = re.search(r"matches/view/(\d+)", link.get("href", ""))
        mid = mm.group(1) if mm else ""
        if mid in seen:
            continue
        day_el = card.select_one(".team-page__day")
        start = _parse_short_date(day_el.get_text(" ", strip=True) if day_el else "", since)
        where = card.select_one(".team-page__where")
        time_s, venue = "", ""
        if where:
            t = where.select_one("strong")
            time_s = t.get_text(strip=True) if t else ""
            ps = where.select("p")
            if len(ps) >= 2:
                venue = ps[1].get_text(" ", strip=True)
        if start and time_s:
            hm = time_s.split(":")
            if len(hm) == 2:
                try:
                    start = start.replace(hour=int(hm[0]), minute=int(hm[1]))
                except ValueError:
                    pass
        eyebrow = card.select_one(".team-page__eyebrow")
        comp, matchday = _parse_eyebrow(eyebrow.get_text(" ", strip=True) if eyebrow else "")
        home, away = _split_vs(link.get_text(" ", strip=True))
        _add(mid, link["href"], start, home, away, None, matchday, "", venue, False)

    # --- Resultados (pasados) ---
    sec = soup.select_one('section[data-tabs="results"]')
    for li in (sec.select("li") if sec else []):
        link = li.select_one("a")
        date_el = li.select_one(".team-page__date")
        if not link or not date_el:
            continue
        mm = re.search(r"matches/view/(\d+)", link.get("href", ""))
        mid = mm.group(1) if mm else ""
        if mid in seen:
            continue
        start = _parse_short_date(date_el.get_text(" ", strip=True), since)
        score = None
        score_el = li.select_one(".team-page__score")
        if score_el:
            sm = re.fullmatch(r"\s*(\d+)\s*[-–—:]\s*(\d+)\s*", score_el.get_text(" ", strip=True))
            if sm:
                score = [sm.group(1), sm.group(2)]
        outcome = li.select_one(".team-page__outcome")
        small = li.select_one("small")
        small_txt = small.get_text(" ", strip=True) if small else ""
        outcome_txt = outcome.get_text(" ", strip=True) if outcome else ""
        postponed = any(w in (small_txt + " " + outcome_txt).lower()
                        for w in ("pospuesto", "aplazado", "suspendido"))
        comp, matchday = _parse_eyebrow(small_txt)
        home, away = _split_vs(link.get_text(" ", strip=True))
        _add(mid, link["href"], start, home, away, score, matchday, "", "", postponed)

    return matches


def parse_competition_matches(html: str) -> list[dict]:
    """Partidos de una COMPETICIÓN (fragmento `matchesContent` del endpoint de la liga).

    Esta vista NO cambió con el rediseño de dic-2026: sigue usando `.matches-round` /
    `.match-round`, con fechas `parse_date` (día + año + hora) e `.info-group` (fase).
    La usa `league.py` para la agenda del vigilante y el fichero de equipos.
    """
    soup = BeautifulSoup(html, "html.parser")
    matches = []
    seen: set[str] = set()
    for rnd in soup.select(".matches-round"):
        title = rnd.select_one(".matches-round-title")
        round_day = title.get_text(strip=True) if title else ""
        for card in rnd.select(".match-round"):
            link = card.select_one("a.link-encapsulated")
            date_el = card.select_one(".info-date")
            if not link or not date_el:
                continue
            m = re.search(r"/(\d+)$", link["href"])
            if not m:
                continue
            mid = m.group(1)
            if mid in seen:
                continue
            seen.add(mid)
            start = parse_date(date_el.get_text())
            if not start:
                continue
            names = [n.get_text(strip=True) for n in card.select(".match-round-team-name span")]
            if len(names) < 2:
                continue
            score = [s.get_text(strip=True) for s in card.select(".match-round-scoreboard span")]
            score = [s for s in score if s]
            status_el = card.select_one(".match-round-score")
            status = status_el.get_text(strip=True) if status_el else ""
            postponed = any(w in status.lower() for w in ("pospuesto", "aplazado", "suspendido"))
            md_el = card.select_one(".match-round-matchday")
            matchday = md_el.get_text(strip=True) if md_el else round_day
            group = card.select_one(".info-group")
            venue = card.select_one(".match-round-venue")
            matches.append({
                "id": mid,
                "url": link["href"],
                "start": start,
                "matchday": matchday,
                "group": group.get_text(strip=True) if group else "",
                "home": names[0],
                "away": names[1],
                "score": score if len(score) == 2 else None,
                "venue": venue.get_text(strip=True) if venue else "",
                "postponed": postponed,
            })
    return matches


def _players(side) -> list[dict]:
    """Jugadores de un equipo con sus estadísticas ({'Gol': 2, 'Tarjeta Amarilla': 1, ...})."""
    players = []
    for td in side.select("td.match-player-name, td.match-player-name-right") if side else []:
        label = td.a.get_text(" ", strip=True).replace("\xa0", " ").strip()
        num, _, name = label.partition(". ")
        stats, count = {}, 1
        div = td.find("div")
        for node in div.children if div else []:
            if getattr(node, "name", None) == "img" and node.get("alt"):
                stats[node["alt"]] = stats.get(node["alt"], 0) + count
                count = 1
            elif isinstance(node, str) and (c := re.search(r"(\d+)\s*x", node)):
                count = int(c.group(1))
        players.append({"num": num if name else "", "name": name or label, "stats": stats})
    return players


def match_details(session: requests.Session, match: dict) -> dict:
    """Árbitro, alineaciones con goles/tarjetas/MVP y crónica de un partido jugado."""
    view = session.get(match["url"], timeout=30).text
    ref = re.search(r"rbitro Principal</div>([^<]*)<", view)
    token = next((c.value for c in session.cookies if "csrf" in c.name), "")
    r = session.post(f"{BASE}/matches/loadMatchFacts/{match['id']}",
                     data={"csrf_token_competize_production": token},
                     headers={"X-Requested-With": "XMLHttpRequest", "Referer": match["url"]}, timeout=30)
    r.raise_for_status()
    facts = r.json()
    lineup = BeautifulSoup(facts.get("lineupPage", ""), "html.parser")
    report = BeautifulSoup(facts.get("reportPage", ""), "html.parser").get_text("\n", strip=True)
    return {
        "referee": " ".join(ref.group(1).split()) if ref else "",
        "home": _players(lineup.select_one(".table-stats-players-home")),
        "away": _players(lineup.select_one(".table-stats-players-away")),
        "report": report,
        "fetched": date.today().isoformat(),
    }


def _score_from_detail(session: requests.Session, match: dict) -> list | None:
    """Marcador real de un partido marcado 'Pospuesto' en la lista pero con resultado en su detalle.

    Competize a veces tiene un conflicto de datos (resultado + estado 'pospuesto' a la vez):
    la lista muestra 'Pospuesto' en lugar del marcador, pero la página de detalle sí lo tiene.
    Devuelve ['goles_local', 'goles_visitante'] o None si no hay marcador.
    """
    view = session.get(match["url"], headers={"Referer": TEAM_URL}, timeout=30).text
    soup = BeautifulSoup(view, "html.parser")
    for span in soup.select(".match-scoreboard"):
        txt = span.get_text(" ", strip=True)
        m = re.fullmatch(r"(\d+)\s*[-–—:]\s*(\d+)", txt)
        if m:
            return [m.group(1), m.group(2)]
    # fallback: dos spans numéricos (local y visitante)
    nums = [s.get_text(strip=True) for s in soup.select(".match-scoreboard")
            if s.get_text(strip=True).isdigit()]
    return [nums[0], nums[1]] if len(nums) >= 2 else None


def esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace(";", r"\;").replace(",", r"\,").replace("\n", r"\n")


def fold(line: str) -> str:
    """Pliega líneas a 75 octetos (RFC 5545)."""
    out, cur = [], ""
    for ch in line:
        if len((cur + ch).encode()) > 74:
            out.append(cur)
            cur = " " + ch
        else:
            cur += ch
    out.append(cur)
    return "\r\n".join(out)


VTIMEZONE = """BEGIN:VTIMEZONE
TZID:Europe/Madrid
BEGIN:DAYLIGHT
TZOFFSETFROM:+0100
TZOFFSETTO:+0200
TZNAME:CEST
DTSTART:19700329T020000
RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU
END:DAYLIGHT
BEGIN:STANDARD
TZOFFSETFROM:+0200
TZOFFSETTO:+0100
TZNAME:CET
DTSTART:19701025T030000
RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU
END:STANDARD
END:VTIMEZONE""".splitlines()


def to_event(m: dict) -> dict:
    """Datos comunes del evento para el .ics y para Google Calendar."""
    if m["score"]:
        summary = f"⚽ {m['home']} {m['score'][0]}-{m['score'][1]} {m['away']}"
    else:
        summary = f"⚽ {m['home']} vs {m['away']}"
    desc = "\n".join(filter(None, [
        m["competition"], " - ".join(filter(None, [m["matchday"], m["group"]])), m["url"]]))
    return {"id": m["id"], "summary": summary, "description": desc, "location": m["venue"],
            "url": m["url"], "start": m["start"], "end": m["start"] + DURATION}


def build_ics(events: list[dict]) -> str:
    fmt = "%Y%m%dT%H%M%S"
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//achiperros-calendario//ES",
             "CALSCALE:GREGORIAN", "METHOD:PUBLISH", "X-WR-CALNAME:Achiperros FC",
             "X-WR-TIMEZONE:Europe/Madrid", "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
             "X-PUBLISHED-TTL:PT1H", *VTIMEZONE]
    for e in sorted(events, key=lambda x: x["start"]):
        summary, desc = e["summary"], e["description"]
        # DTSTAMP estable (hash del contenido) para que el fichero solo cambie si cambia algo real
        stamp = datetime(2026, 1, 1) + timedelta(
            seconds=int(hashlib.sha1((summary + desc + e["start"].isoformat()).encode()).hexdigest()[:6], 16))
        lines += [
            "BEGIN:VEVENT",
            f"UID:competize-match-{e['id']}@achiperros",
            f"DTSTAMP:{stamp.strftime(fmt)}Z",
            f"DTSTART;TZID=Europe/Madrid:{e['start'].strftime(fmt)}",
            f"DTEND;TZID=Europe/Madrid:{e['end'].strftime(fmt)}",
            f"SUMMARY:{esc(summary)}",
            f"LOCATION:{esc(e['location'])}",
            f"DESCRIPTION:{esc(desc)}",
            f"URL:{e['url']}",
            "BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{esc(summary)}",
            f"TRIGGER:{ALARM_BEFORE}", "END:VALARM",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold(l) for l in lines) + "\r\n"


def main():
    session = requests.Session()
    session.headers["User-Agent"] = UA
    # Cookies anti-bot (AWS WAF) de Competize: si un proceso externo las deja
    # en un fichero JSON, se inyectan para saltarse el desafío anti-bots.
    _cookie_env = os.environ.get("COMPETIZE_COOKIES_FILE")
    if _cookie_env and Path(_cookie_env).exists():
        session.cookies.update(json.loads(Path(_cookie_env).read_text(encoding="utf-8")))
    # Resultados de partidos "pospuestos" que sí tienen marcador (Competize no los cuenta)
    postponed = {}
    _pr_env = os.environ.get("POSTPONED_RESULTS_FILE")
    if _pr_env and Path(_pr_env).exists():
        try:
            postponed = json.loads(Path(_pr_env).read_text(encoding="utf-8"))
        except Exception:
            postponed = {}
    since = season_start(date.today())

    all_matches = [m for m in parse_matches(fetch_fixtures(session)) if TEAM_NAME in (m["home"], m["away"])]
    matches = [m for m in all_matches if m["start"].date() >= since]

    if not matches:
        # Fail-safe: si no se extraen partidos de la temporada actual (p. ej. cambio
        # de HTML o bloqueo), NO sobrescribir el calendario ni borrar eventos de Google.
        print("AVISO: 0 partidos en la temporada actual. Se mantiene el calendario anterior.")
        return

    cache = json.loads(CACHE_FILE.read_text(encoding="utf-8")) if CACHE_FILE.exists() else {}
    for m in matches:
        entry = cache.get(m["id"])
        if not isinstance(entry, dict) or "url" not in entry or "time" not in entry:
            cache[m["id"]] = stats.competition_info(session, m["url"])
        info = cache[m["id"]]
        m["competition"], m["competition_url"], m["competition_id"] = info["name"], info["url"], info["id"]
        # La lista de resultados no trae hora; se rellena desde el detalle del partido.
        if info.get("time") and m["start"] and m["start"].hour == 0 and m["start"].minute == 0:
            try:
                hh, mm = info["time"].split(":")
                m["start"] = m["start"].replace(hour=int(hh), minute=int(mm))
            except ValueError:
                pass
    CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")

    # Partidos "pospuestos" en la lista pero con resultado real en el detalle
    # (conflicto de datos de Competize: resultado + estado "pospuesto" a la vez).
    now = datetime.now()
    for m in matches:
        if not m.get("postponed") or m["score"] or m["start"] >= now:
            continue
        try:
            sc = _score_from_detail(session, m)
            if sc:
                m["score"] = sc
        except Exception as exc:
            print(f"Aviso: sin marcador de detalle para {m['id']}: {exc}")

    # Detalle de partidos jugados (goles, tarjetas...). Se refresca durante 4 días tras el partido,
    # porque el organizador a veces mete las estadísticas con retraso.
    details = json.loads(DETAILS_FILE.read_text(encoding="utf-8")) if DETAILS_FILE.exists() else {}
    recent = date.today() - timedelta(days=4)
    for m in matches:
        if m["score"] and (m["id"] not in details or m["start"].date() >= recent):
            try:
                details[m["id"]] = match_details(session, m)
            except Exception as exc:  # un fallo aquí no debe tumbar el calendario
                print(f"Aviso: sin detalle para {m['id']}: {exc}")
    details = {k: v for k, v in details.items() if k in {m["id"] for m in matches}}
    DETAILS_FILE.write_text(json.dumps(details, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")

    OUT_FILE.parent.mkdir(exist_ok=True)
    events = [to_event(m) for m in matches]
    OUT_FILE.write_bytes(build_ics(events).encode("utf-8"))
    for m in sorted(matches, key=lambda x: x["start"]):
        print(m["start"].strftime("%a %d/%m %H:%M"), "|", m["competition"], "|", m["matchday"],
              "|", m["home"], "vs", m["away"], "|", m["score"] or "")
    print(f"{len(matches)} partidos desde {since} -> {OUT_FILE}")

    # Clasificaciones, rankings, sanciones, estadísticas y ficha del rival (no debe tumbar el calendario)
    try:
        data = stats.build(session, TEAM_NAME, TEAM_ID, matches, all_matches, details,
                           fetch_fixtures, parse_matches, since, postponed)
        STATS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"Estadísticas: {len(data['competitions'])} competiciones, {len(data['players'])} jugadores, "
              f"rival: {(data['next_rival'] or {}).get('name', '-')}")
    except Exception as exc:
        print(f"Aviso: sin estadísticas: {exc}")

    google_sync.sync(events, datetime.combine(since, datetime.min.time()))


if __name__ == "__main__":
    try:
        main()
    except BlockedByCompetize as exc:
        # No es un fallo nuestro: se conserva la última versión publicada y el job no sale en rojo.
        print(f"AVISO: {exc}. Se mantiene la última versión del calendario y de la web.")
