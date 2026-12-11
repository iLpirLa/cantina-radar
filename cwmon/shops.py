"""Prezzi dei negozi online di vino, usati come riferimento primario per il valore di mercato.

Lettura automatica solo dove il sito la consente:
  - Vinalium (vinalium.com): ricerca pubblica WooCommerce (/wp-json/wc/store/v1/products), con
    prezzo, annata ("Añada") e formato ("Volumen") per ogni prodotto. Il robots.txt non la vieta.
  - Enosearcher (enosearcher.it): motore di confronto prezzi italiano. Il robots.txt consente la ricerca;
    per ogni vino si prende il "prezzo medio" tra le offerte online dello stesso formato e annata. Se il
    sito risponde con la sua pagina di controllo JavaScript (accesso solo da browser), l'app si ferma e
    rispetta il blocco: in quel caso si usa il collegamento nella dashboard o "🤖 Aggiorna prezzo di mercato".
Non letti in automatico (il robots.txt vieta la ricerca ai programmi, o il sito blocca le richieste):
  - El Corte Inglés, Decantalo, Vinatis -> nella dashboard ci sono i collegamenti per cercarli a mano.

Regole di cortesia: poche ricerche per volta, pausa tra una e l'altra, archivio locale di 7 giorni,
controllo del robots.txt prima di cercare, e pausa di 12 ore se un sito rifiuta le richieste.
"""
from __future__ import annotations

import logging
import re
import threading
import time
import urllib.parse
import urllib.robotparser

import requests

from .parser import norm_text, _key_tokens
from .valuation import similarity

log = logging.getLogger(__name__)

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")
CACHE_DAYS = 7
COOLDOWN_HOURS = 12
_running = threading.Event()
_robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}


def robots_allows(url: str) -> bool:
    """Rispetta il robots.txt del sito (se non si riesce a leggerlo, per prudenza non si cerca)."""
    p = urllib.parse.urlsplit(url)
    base = f"{p.scheme}://{p.netloc}"
    if base not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            r = requests.get(base + "/robots.txt", headers={"User-Agent": UA}, timeout=15)
            if r.status_code in (401, 403):
                _robots[base] = None
            else:
                rp.parse(r.text.splitlines() if r.status_code == 200 else [])
                _robots[base] = rp
        except requests.RequestException:
            _robots[base] = None
    rp = _robots[base]
    return bool(rp and rp.can_fetch("*", url))


class Shop:
    key = ""
    label = ""

    def query(self, lot) -> str:
        return _query(lot)

    def search(self, s: requests.Session, query: str) -> list[dict]:
        raise NotImplementedError

    def refine(self, s: requests.Session, offer: dict) -> dict:
        """Eventuale lettura aggiuntiva sul prodotto scelto (di base nessuna)."""
        return offer


class Vinalium(Shop):
    key = "vinalium"
    label = "Vinalium"
    API = "https://www.vinalium.com/wp-json/wc/store/v1/products"

    def search(self, s, query):
        url = f"{self.API}?{urllib.parse.urlencode({'search': query, 'per_page': 20})}"
        if not robots_allows(url):
            raise PermissionError("robots.txt")
        r = s.get(url, timeout=25, headers={"Accept": "application/json"})
        if r.status_code in (401, 403, 429):
            raise PermissionError(f"HTTP {r.status_code}")
        r.raise_for_status()
        out = []
        for p in r.json() if isinstance(r.json(), list) else []:
            prices = p.get("prices") or {}
            try:
                unit = int(prices.get("currency_minor_unit", 2))
                price = int(prices.get("price")) / (10 ** unit)
            except (TypeError, ValueError):
                continue
            if (prices.get("currency_code") or "EUR") != "EUR" or price <= 0:
                continue
            attrs = {}
            for a in p.get("attributes") or []:
                terms = [t.get("name") for t in a.get("terms") or [] if t.get("name")]
                if terms:
                    attrs[norm_text(a.get("name") or "")] = terms
            vint = next((int(t) for t in attrs.get("anada", []) + attrs.get("cosecha", []) if str(t).isdigit()), None)
            vol = None
            for t in attrs.get("volumen", []) + attrs.get("capacidad", []):
                m = re.search(r"[\d.,]+", str(t))
                if m:
                    v = float(m.group(0).replace(",", "."))
                    vol = v / 100 if v > 10 else v  # "75" (cl) -> 0.75 L ; "1.5" (L) -> 1.5
            name = re.sub(r"<[^>]+>", "", p.get("name") or "")
            if vol is None:
                vol = (3.0 if re.search(r"jeroboam|doble magnum|double magnum|300\s?cl|\b3\s?l\b", name, re.I)
                       else 1.5 if re.search(r"magnum|150\s?cl|1[.,]5\s?l", name, re.I)
                       else 0.375 if re.search(r"37[.,]5\s?cl|375\s?ml|media botella|demi", name, re.I) else 0.75)
            out.append({"name": name, "vintage": vint, "volume_l": vol, "price": price,
                        "url": p.get("permalink") or "", "in_stock": bool(p.get("is_in_stock", True))})
        return out


def _num_it(t: str) -> float | None:
    """'2.499,95' -> 2499.95 ; '890' -> 890.0"""
    t = (t or "").strip().replace("€", "").replace(" ", "")
    if not re.fullmatch(r"[\d.,]+", t or "x"):
        return None
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", t):
        t = t.replace(".", "")
    try:
        return float(t)
    except ValueError:
        return None


def enosearcher_volume(text: str) -> float | None:
    """Formato da testi come 'magnum 1,5 litri', '0,75 litri', 'Formato 0,75 Lt standard'."""
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:litri|litro|lt\b|l\b)", text or "", re.I)
    if m:
        return round(float(m.group(1).replace(",", ".")), 3)
    t = (text or "").lower()
    if "jeroboam" in t or "jèroboam" in t or "doppio magnum" in t:
        return 3.0
    if "magnum" in t:
        return 1.5
    if "mezza bottiglia" in t:
        return 0.375
    return None


def _is_js_gate(html: str) -> bool:
    return ("product-card-fm" not in html and "product-prices-fm" not in html
            and bool(re.search(r"enable javascript|aggiornamento rapido", html, re.I)))


def parse_enosearcher_search(html: str, base: str = "https://www.enosearcher.it") -> list[dict]:
    """Risultati di ricerca: una scheda per vino/annata/formato, con prezzo più basso e numero di offerte."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for c in soup.select(".product-card-fm"):
        a = c.select_one("h3 a[href]")
        if not a:
            continue
        title = re.sub(r"^\s*Prezzi di\s+", "", a.get("title") or a.get_text(" "), flags=re.I).strip()
        vol = enosearcher_volume(title) or 0.75
        vm = re.search(r"\b(19[4-9]\d|20[0-4]\d)\b", title)
        price = None
        for prop in ("lowPrice", "price"):
            e = c.select_one(f'[itemprop="{prop}"]')
            if e:
                price = _num_it(e.get("content") or e.get_text()) if not re.fullmatch(r"[\d.]+", (e.get("content") or "")) \
                    else float(e.get("content"))
                if price:
                    break
        if not price or price <= 0:
            continue  # "Non disponibile"
        cnt = c.select_one('[itemprop="offerCount"]')
        name = re.sub(r"\b(19[4-9]\d|20[0-4]\d)\b.*$", "", title).strip() or title
        out.append({"name": name, "vintage": int(vm.group(1)) if vm else None, "volume_l": vol, "price": price,
                    "url": urllib.parse.urljoin(base, a["href"]), "in_stock": True,
                    "offers": int((cnt.get("content") or cnt.get_text() or "0").strip() or 0) if cnt else 1})
    return out


def parse_enosearcher_product(html: str) -> dict:
    """Pagina prodotto: prezzo medio e più basso tra le offerte del formato del prodotto."""
    from bs4 import BeautifulSoup
    text = BeautifulSoup(html, "html.parser").get_text(" ")
    text = re.sub(r"\s+", " ", text)
    res = {}
    m = re.search(r"prezzo medio (?:è|e') (?:di )?(?:€\s*)?([\d.,]+)\s*€?", text, re.I)
    if m:
        res["avg"] = _num_it(m.group(1))
    m = re.search(r"il prezzo attuale di .{1,200}? è (?:€\s*)?([\d.,]+)\s*€", text, re.I)
    if m:
        res["low"] = _num_it(m.group(1))
    m = re.search(r"Tra tutte le (\d+) offerte", text, re.I)
    if m:
        res["n"] = int(m.group(1))
    m = re.search(r"Formato\s+([\d.,]+\s*Lt)", text, re.I)
    if m:
        res["volume_l"] = enosearcher_volume(m.group(1))
    return res


class Enosearcher(Shop):
    key = "enosearcher"
    label = "Enosearcher"
    BASE = "https://www.enosearcher.it"

    def query(self, lot) -> str:
        q = _query(lot)
        return f"{q} {lot['vintage']}" if q and lot["vintage"] else q

    def _get(self, s, url):
        if not robots_allows(url):
            raise PermissionError("robots.txt")
        r = s.get(url, timeout=25, headers={"Accept": "text/html", "Accept-Language": "it-IT,it;q=0.9"})
        if r.status_code in (401, 403, 429, 503):
            raise PermissionError(f"HTTP {r.status_code}")
        r.raise_for_status()
        if _is_js_gate(r.text):
            raise PermissionError("pagina di controllo JavaScript: accesso consentito solo dal browser")
        return r.text

    def search(self, s, query):
        url = f"{self.BASE}/catalogue/search/?{urllib.parse.urlencode({'search': query})}"
        return parse_enosearcher_search(self._get(s, url), self.BASE)

    def refine(self, s, offer):
        """Prezzo medio delle offerte dello stesso formato (più rappresentativo del solo prezzo più basso)."""
        try:
            info = parse_enosearcher_product(self._get(s, offer["url"]))
        except (requests.RequestException, PermissionError):
            return offer
        if info.get("volume_l") and abs(info["volume_l"] - offer["volume_l"]) > 0.02:
            return offer
        avg = info.get("avg")
        if avg and (offer["price"] * 0.8) <= avg <= offer["price"] * 4:
            return dict(offer, price=avg, name=f"{offer['name']} (prezzo medio su {info.get('n') or offer.get('offers')} offerte)")
        return offer


SHOPS: list[Shop] = [Vinalium(), Enosearcher()]


def best_offer(lot, offers: list[dict], min_sim: float = 80) -> dict | None:
    """Prodotto del negozio che corrisponde al lotto: stesso vino (nome simile), stessa annata e stesso formato."""
    from .valuation import lot_size, same_size
    name = lot["wine_name"] or ""
    size = lot_size(lot)
    best, best_s = None, 0.0
    for o in offers:
        if not same_size(o["volume_l"], size):
            continue  # formato diverso (es. bottiglia da 0,75 L per un lotto di magnum)
        if lot["vintage"] and o["vintage"] and o["vintage"] != lot["vintage"]:
            continue
        if lot["vintage"] and not o["vintage"]:
            continue  # annata non indicata dal negozio: non confrontabile
        s = similarity(name, " ".join(_key_tokens(o["name"], drop_classification=True)))
        if s >= min_sim and s > best_s:
            best, best_s = o, s
    return best


def _query(lot) -> str:
    bits = [lot["producer"] or "", lot["cuvee"] or ""]
    if not lot["cuvee"]:
        bits.append(" ".join((lot["appellation"] or "").split()[:2]))
    q = " ".join(b for b in bits if b)
    # i negozi cercano meglio senza "Château", "Domaine"…
    toks = [t for t in norm_text(q).split() if t not in ("chateau", "domaine", "tenuta", "bodegas", "weingut", "maison")]
    q = " ".join(toks[:5])
    from .valuation import lot_size
    size = lot_size(lot)
    if abs(size - 1.5) < 0.02:
        q += " magnum"
    return q


def enrich(cfg: dict, db, limit: int | None = None) -> int:
    conf = cfg.get("negozi", {})
    if not conf.get("attivo", True):
        return 0
    limit = limit or int(conf.get("ricerche", 12))
    pause = max(3.0, float(conf.get("pausa", 3.0)))
    now = int(time.time())
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "es-ES,es;q=0.9"})
    rows = db.conn.execute(
        "SELECT * FROM lots WHERE final=0 AND mixed=0 AND COALESCE(producer,'')!='' AND wine_key!='' "
        "AND COALESCE(category_id,443) NOT IN (437,965) AND end_time BETWEEN ? AND ? ORDER BY end_time",
        (now, now + 48 * 3600)).fetchall()
    done = 0
    for shop in SHOPS:
        blocked = db.get(f"negozio_bloccato_{shop.key}") or 0
        if blocked and now - blocked < COOLDOWN_HOURS * 3600:
            continue
        searched: set = set()
        n = 0
        for lot in rows:
            if n >= limit:
                break
            q = shop.query(lot)
            from .valuation import lot_size
            size = round(lot_size(lot), 3)
            k = (lot["wine_key"], lot["vintage"], size)
            if not q or k in searched:
                continue
            searched.add(k)
            cached = db.conn.execute(
                "SELECT fetched_at FROM shop_prices WHERE shop=? AND wine_key=? AND vintage IS ? "
                "AND ROUND(COALESCE(volume_l, 0.75), 3)=?",
                (shop.key, lot["wine_key"], lot["vintage"], size)).fetchone()
            if cached and now - cached[0] < CACHE_DAYS * 86400:
                continue
            try:
                offers = shop.search(s, q)
            except PermissionError as e:
                log.warning("%s non consente la ricerca automatica (%s): pausa di %sh", shop.label, e, COOLDOWN_HOURS)
                db.set(f"negozio_bloccato_{shop.key}", now)
                break
            except (requests.RequestException, ValueError) as e:
                log.warning("%s non raggiungibile: %s", shop.label, e)
                break
            o = best_offer(lot, offers)
            if o:
                time.sleep(pause)
                o = shop.refine(s, o)
            db.conn.execute(
                "INSERT OR REPLACE INTO shop_prices(shop, wine_key, vintage, wine_name, query, name, price, volume_l, "
                "url, in_stock, fetched_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (shop.key, lot["wine_key"], lot["vintage"], lot["wine_name"] or "", q,
                 o["name"] if o else None, o["price"] if o else None, o["volume_l"] if o else size,
                 o["url"] if o else None, int(o["in_stock"]) if o else None, now))
            db.commit()
            n += 1
            done += 1
            time.sleep(pause)
    return done


def enrich_in_background(cfg: dict) -> bool:
    if _running.is_set():
        return False

    def work():
        from .db import DB
        from .monitor import score_all
        from .dashboard import build
        _running.set()
        try:
            db = DB(cfg["db_path"])
            try:
                if enrich(cfg, db):
                    score_all(cfg, db)
                    build(cfg, db)
            finally:
                db.conn.close()
        except Exception:  # noqa: BLE001
            log.exception("Ricerca prezzi nei negozi fallita")
        finally:
            _running.clear()

    threading.Thread(target=work, daemon=True).start()
    return True
