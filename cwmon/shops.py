"""Prezzi dei negozi online di vino, usati come riferimento primario per il valore di mercato.

Lettura automatica solo dove il sito la consente:
  - Vinalium (vinalium.com): ricerca pubblica WooCommerce (/wp-json/wc/store/v1/products), con
    prezzo, annata ("Añada") e formato ("Volumen") per ogni prodotto. Il robots.txt non la vieta.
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

    def search(self, s: requests.Session, query: str) -> list[dict]:
        raise NotImplementedError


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


SHOPS: list[Shop] = [Vinalium()]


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
            q = _query(lot)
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
