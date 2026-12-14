"""
Türkiye Aktif Hediye & Kampanya Kodu Takip Sistemi (PWA Mobil Uygulama + API)
---------------------------------------------------------------------------
Trendyol, Zara, Getir ve Yemeksepeti için herkese açık hediye/indirim/kampanya
kodlarını düzenli olarak toplar ve iOS/Android telefonlara "Ana Ekrana Ekle"
ile doğrudan uygulama olarak kurulabilen PWA arayüzü sunar.

Kurulum:
    pip install requests beautifulsoup4 schedule

Çalıştırma:
    python kod_takip_sistemi.py

Telefonda Uygulama Olarak Kurma:
    1. Telefon tarayıcısından http://<BILGISAYAR_IP>:8000/ adresini açın.
    2. iPhone (Safari): Paylaş > "Ana Ekrana Ekle"
       Android (Chrome): Menü (⋮) > "Uygulamayı Yükle" / "Ana ekrana ekle"
"""

import hashlib
import html
import json
import logging
import os
import re
import sqlite3
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import List, Optional
from urllib.parse import parse_qs, urlparse

import requests
import schedule
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# Yapılandırma
# ---------------------------------------------------------------------------
DB_PATH = "hediye_kodlari.db"
CHECK_INTERVAL_MINUTES = 30
API_HOST = "0.0.0.0"
API_PORT = int(os.environ.get("PORT", 8000))
REQUEST_TIMEOUT = 15

# Yeni kod bulunduğunda bildirim almak isterseniz doldurun (opsiyonel)
TELEGRAM_BOT_TOKEN = ""
TELEGRAM_CHAT_ID = ""

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("KodTakip")


# ---------------------------------------------------------------------------
# Veri Modeli
# ---------------------------------------------------------------------------
@dataclass
class PromoCode:
    company: str
    code: str
    description: str
    source_url: str
    expires_at: Optional[str] = None


# ---------------------------------------------------------------------------
# Veritabanı Katmanı (SQLite)
# ---------------------------------------------------------------------------
class CodeDatabase:
    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS promo_codes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    company TEXT NOT NULL,
                    code TEXT NOT NULL,
                    description TEXT,
                    source_url TEXT,
                    expires_at TEXT,
                    is_active INTEGER DEFAULT 1,
                    first_seen TEXT NOT NULL,
                    last_checked TEXT NOT NULL,
                    UNIQUE(company, code)
                )
                """
            )
            conn.commit()

    def upsert_code(self, item: PromoCode) -> bool:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id, is_active FROM promo_codes WHERE company = ? AND code = ?",
                (item.company.strip(), item.code.strip().upper()),
            ).fetchone()

            if existing is None:
                conn.execute(
                    """
                    INSERT INTO promo_codes
                    (company, code, description, source_url, expires_at, is_active, first_seen, last_checked)
                    VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        item.company.strip(),
                        item.code.strip().upper(),
                        item.description.strip(),
                        item.source_url,
                        item.expires_at,
                        now,
                        now,
                    ),
                )
                conn.commit()
                return True

            conn.execute(
                """
                UPDATE promo_codes
                SET description = ?, source_url = ?, expires_at = ?, is_active = 1, last_checked = ?
                WHERE id = ?
                """,
                (
                    item.description.strip(),
                    item.source_url,
                    item.expires_at,
                    now,
                    existing["id"],
                ),
            )
            conn.commit()
            return False

    def deactivate_stale_or_expired(self, max_unseen_hours: int = 48) -> int:
        now_dt = datetime.now(timezone.utc)
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        deactivated = 0

        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE promo_codes
                SET is_active = 0
                WHERE is_active = 1 AND expires_at IS NOT NULL AND expires_at < ?
                """,
                (now_str,),
            )
            deactivated += cur.rowcount

            rows = conn.execute(
                "SELECT id, last_checked FROM promo_codes WHERE is_active = 1"
            ).fetchall()
            for row in rows:
                last_dt = datetime.strptime(
                    row["last_checked"], "%Y-%m-%d %H:%M:%S"
                ).replace(tzinfo=timezone.utc)
                if (now_dt - last_dt).total_seconds() > max_unseen_hours * 3600:
                    conn.execute(
                        "UPDATE promo_codes SET is_active = 0 WHERE id = ?",
                        (row["id"],),
                    )
                    deactivated += 1
            conn.commit()
        return deactivated

    def get_active_codes(self, company_filter: Optional[str] = None) -> List[dict]:
        with self._connect() as conn:
            if company_filter:
                rows = conn.execute(
                    """
                    SELECT company, code, description, source_url, expires_at, first_seen, last_checked
                    FROM promo_codes
                    WHERE is_active = 1 AND LOWER(company) LIKE ?
                    ORDER BY last_checked DESC
                    """,
                    (f"%{company_filter.lower()}%",),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT company, code, description, source_url, expires_at, first_seen, last_checked
                    FROM promo_codes
                    WHERE is_active = 1
                    ORDER BY company ASC, last_checked DESC
                    """
                ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Sağlayıcı (Provider) Arayüzü ve Eklentiler
# ---------------------------------------------------------------------------
class BaseCodeProvider(ABC):
    name: str = "Genel Sağlayıcı"

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8",
            }
        )

    @abstractmethod
    def fetch_codes(self) -> List[PromoCode]:
        pass


class PortalPageProvider(BaseCodeProvider):
    CODE_PATTERN = re.compile(r"\b([A-ZÇĞİÖŞÜ0-9]{4,18})\b")
    CONTEXT_KEYWORDS = (
        "kod",
        "kupon",
        "hediye",
        "indirim",
        "kampanya",
        "promosyon",
        "fırsat",
        "ücretsiz kargo",
        "sipariş",
    )
    IGNORED_WORDS = {
        "TRENDYOL",
        "ZARA",
        "GETIR",
        "GETİR",
        "YEMEKSEPETI",
        "YEMEKSEPETİ",
        "HTML",
        "HTTP",
        "HTTPS",
        "SON",
        "TL",
        "KODU",
        "KOD",
        "KUPON",
        "KAMPANYA",
    }

    def __init__(
        self,
        company: str,
        url: str,
        card_selectors: List[str],
        include_campaigns_without_code: bool = True,
    ):
        super().__init__()
        self.company = company
        self.url = url
        self.card_selectors = card_selectors
        self.include_campaigns_without_code = include_campaigns_without_code
        self.name = f"{company} ({urlparse(url).netloc})"

    def fetch_codes(self) -> List[PromoCode]:
        results: List[PromoCode] = []
        seen_in_page = set()

        try:
            resp = self.session.get(self.url, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")

            cards = []
            for selector in self.card_selectors:
                found = soup.select(selector)
                if found:
                    cards.extend(found)

            for card in cards:
                text = " ".join(card.get_text(" ", strip=True).split())
                if len(text) < 12:
                    continue
                lower_text = text.lower()
                if not any(kw in lower_text for kw in self.CONTEXT_KEYWORDS):
                    continue

                extracted_codes = [
                    m
                    for m in self.CODE_PATTERN.findall(text)
                    if not m.isdigit() and m not in self.IGNORED_WORDS
                ]

                if extracted_codes:
                    for code in extracted_codes:
                        key = (self.company, code)
                        if key in seen_in_page:
                            continue
                        seen_in_page.add(key)
                        results.append(
                            PromoCode(
                                company=self.company,
                                code=code,
                                description=text[:240],
                                source_url=self.url,
                            )
                        )
                elif self.include_campaigns_without_code:
                    digest = hashlib.md5(text[:80].encode()).hexdigest()[:8].upper()
                    campaign_id = f"KAMPANYA-{digest}"
                    key = (self.company, campaign_id)
                    if key not in seen_in_page:
                        seen_in_page.add(key)
                        results.append(
                            PromoCode(
                                company=self.company,
                                code=campaign_id,
                                description=text[:240],
                                source_url=self.url,
                            )
                        )
        except Exception as exc:
            logger.warning("[%s] Tarama hatası: %s", self.name, exc)
        return results


# ---------------------------------------------------------------------------
# Bildirim Yardımcısı (Telegram)
# ---------------------------------------------------------------------------
def send_telegram_alert(item: PromoCode) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    msg = (
        f"🎁 Yeni Aktif Kod / Fırsat Bulundu!\n"
        f"Firma: {item.company}\n"
        f"Kod: {item.code}\n"
        f"Açıklama: {item.description}\n"
        f"Kaynak: {item.source_url}"
    )
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": msg},
            timeout=10,
        )
    except Exception as exc:
        logger.error("Telegram bildirimi gönderilemedi: %s", exc)


# ---------------------------------------------------------------------------
# Ana Motor
# ---------------------------------------------------------------------------
class CodeTrackerEngine:
    def __init__(self, db: CodeDatabase, providers: List[BaseCodeProvider]):
        self.db = db
        self.providers = providers
        self._lock = threading.Lock()

    def run_cycle(self) -> dict:
        if not self._lock.acquire(blocking=False):
            return {"durum": "zaten_calisiyor"}

        try:
            logger.info("Tarama döngüsü başlatıldı (%d kaynak)...", len(self.providers))
            new_count = 0
            total_found = 0

            for provider in self.providers:
                codes = provider.fetch_codes()
                total_found += len(codes)
                for item in codes:
                    is_new = self.db.upsert_code(item)
                    if is_new:
                        new_count += 1
                        logger.info("YENİ -> [%s] %s", item.company, item.code)
                        send_telegram_alert(item)

            deactivated = self.db.deactivate_stale_or_expired()
            active_total = len(self.db.get_active_codes())
            logger.info(
                "Döngü tamamlandı. Taranan: %d | Yeni: %d | Pasife alınan: %d | Toplam Aktif: %d",
                total_found,
                new_count,
                deactivated,
                active_total,
            )
            return {
                "durum": "tamamlandi",
                "taranan": total_found,
                "yeni": new_count,
                "toplam_aktif": active_total,
            }
        finally:
            self._lock.release()


# ---------------------------------------------------------------------------
# PWA Mobil Uygulama Arayüzü & HTTP API Sunucusu
# ---------------------------------------------------------------------------
APP_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <rect width="512" height="512" rx="112" fill="#111827"/>
  <rect x="76" y="136" width="360" height="240" rx="36" fill="#10b981"/>
  <circle cx="76" cy="256" r="28" fill="#111827"/>
  <circle cx="436" cy="256" r="28" fill="#111827"/>
  <text x="256" y="276" text-anchor="middle" font-family="sans-serif" font-weight="800" font-size="96" fill="#ffffff">%KOD</text>
</svg>"""

MANIFEST_JSON = {
    "name": "TR Aktif Kodlar",
    "short_name": "KodTakip",
    "description": "Trendyol, Zara, Getir ve Yemeksepeti aktif kampanya ve hediye kodları",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#f4f6f8",
    "theme_color": "#111827",
    "icons": [
        {
            "src": "/icon.svg",
            "sizes": "any",
            "type": "image/svg+xml",
            "purpose": "any maskable",
        }
    ],
}


def render_mobile_html(codes: List[dict], selected_company: Optional[str]) -> str:
    companies = ["Tümü", "Trendyol", "Zara", "Getir", "Yemeksepeti"]
    filter_links = []
    for comp in companies:
        href = "/" if comp == "Tümü" else f"/?firma={comp}"
        is_active = (comp == "Tümü" and not selected_company) or (
            selected_company and comp.lower() == selected_company.lower()
        )
        cls = "pill active" if is_active else "pill"
        filter_links.append(f'<a class="{cls}" href="{href}">{comp}</a>')

    cards_html = []
    for row in codes:
        comp = html.escape(row["company"])
        code = html.escape(row["code"])
        desc = html.escape(row["description"] or "")
        url = html.escape(row["source_url"] or "#")
        checked = html.escape(row["last_checked"])
        cards_html.append(
            f"""
            <div class="card" data-search="{comp.lower()} {code.lower()} {desc.lower()}">
                <div class="card-top">
                    <span class="badge">{comp}</span>
                    <span class="time">{checked} UTC</span>
                </div>
                <div class="code-row">
                    <span class="code-box">{code}</span>
                    <button class="copy-btn" onclick="copyCode(this, '{code}')">Kopyala</button>
                </div>
                <p class="desc">{desc}</p>
                <a class="src" href="{url}" target="_blank" rel="noopener">Kaynağa Git &rarr;</a>
            </div>
            """
        )

    cards_block = (
        "\n".join(cards_html)
        if cards_html
        else '<p class="empty">Şu an eşleşen aktif kod veya kampanya bulunamadı. "Şimdi Tara" butonuna basabilirsiniz.</p>'
    )

    return f"""<!DOCTYPE html>
<html lang="tr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="theme-color" content="#111827">
<link rel="manifest" href="/manifest.json">
<link rel="icon" type="image/svg+xml" href="/icon.svg">
<link rel="apple-touch-icon" href="/icon.svg">
<title>TR Aktif Kodlar</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; background: #f4f6f8; color: #1f2937; -webkit-tap-highlight-color: transparent; }}
  header {{ background: #111827; color: #fff; padding: 14px 16px; position: sticky; top: 0; z-index: 10; box-shadow: 0 2px 8px rgba(0,0,0,0.15); }}
  .head-row {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; }}
  header h1 {{ margin: 0; font-size: 18px; }}
  .scan-btn {{ background: #10b981; color: #fff; border: none; border-radius: 8px; padding: 7px 12px; font-size: 13px; font-weight: 600; cursor: pointer; }}
  .scan-btn:disabled {{ opacity: 0.6; }}
  .search {{ width: 100%; padding: 9px 12px; border-radius: 10px; border: none; background: #1f2937; color: #fff; font-size: 14px; margin-bottom: 10px; outline: none; }}
  .search::placeholder {{ color: #9ca3af; }}
  .pills {{ display: flex; gap: 8px; overflow-x: auto; padding-bottom: 2px; }}
  .pill {{ color: #d1d5db; background: #374151; text-decoration: none; padding: 6px 12px; border-radius: 999px; font-size: 13px; white-space: nowrap; }}
  .pill.active {{ background: #10b981; color: #fff; font-weight: 600; }}
  main {{ max-width: 720px; margin: 14px auto; padding: 0 12px 48px; }}
  .meta {{ font-size: 13px; color: #6b7280; margin-bottom: 12px; }}
  .card {{ background: #fff; border-radius: 14px; padding: 14px; margin-bottom: 12px; box-shadow: 0 1px 3px rgba(0,0,0,0.08); }}
  .card-top {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; }}
  .badge {{ background: #eef2ff; color: #4338ca; font-weight: 700; font-size: 12px; padding: 4px 10px; border-radius: 6px; }}
  .time {{ font-size: 11px; color: #9ca3af; }}
  .code-row {{ display: flex; align-items: center; gap: 8px; margin-bottom: 8px; }}
  .code-box {{ font-family: monospace; font-size: 16px; font-weight: 700; background: #f3f4f6; border: 1px dashed #9ca3af; padding: 8px 12px; border-radius: 8px; flex: 1; overflow-x: auto; }}
  .copy-btn {{ background: #111827; color: #fff; border: none; border-radius: 8px; padding: 9px 12px; font-size: 13px; font-weight: 600; cursor: pointer; }}
  .desc {{ font-size: 14px; line-height: 1.45; margin: 0 0 8px; color: #374151; }}
  .src {{ font-size: 13px; color: #2563eb; text-decoration: none; font-weight: 500; }}
  .empty {{ text-align: center; color: #6b7280; padding: 32px 12px; }}
</style>
</head>
<body>
<header>
  <div class="head-row">
    <h1>TR Aktif Kodlar</h1>
    <button id="scanBtn" class="scan-btn" onclick="triggerScan()">Şimdi Tara</button>
  </div>
  <input id="searchInput" class="search" type="search" placeholder="Kod veya kampanya ara..." oninput="filterCards()">
  <div class="pills">{"".join(filter_links)}</div>
</header>
<main>
  <div class="meta">Toplam <strong>{len(codes)}</strong> aktif kayıt listeleniyor.</div>
  <div id="cards">{cards_block}</div>
</main>
<script>
function copyCode(btn, code) {{
  navigator.clipboard.writeText(code).then(() => {{
    const old = btn.innerText;
    btn.innerText = "Kopyalandı";
    setTimeout(() => btn.innerText = old, 1500);
  }});
}}
function filterCards() {{
  const q = document.getElementById("searchInput").value.toLowerCase();
  document.querySelectorAll(".card").forEach(c => {{
    c.style.display = c.dataset.search.includes(q) ? "" : "none";
  }});
}}
function triggerScan() {{
  const btn = document.getElementById("scanBtn");
  btn.disabled = true;
  btn.innerText = "Taranıyor...";
  fetch("/tara", {{ method: "POST" }})
    .then(() => location.reload())
    .catch(() => {{ btn.disabled = false; btn.innerText = "Şimdi Tara"; }});
}}
</script>
</body>
</html>"""


def make_api_handler(db: CodeDatabase, engine: CodeTrackerEngine):
    class APIHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            if urlparse(self.path).path == "/tara":
                result = engine.run_cycle()
                body = json.dumps(result, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self):
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            firma = params.get("firma", [None])[0]

            if parsed.path == "/":
                codes = db.get_active_codes(company_filter=firma)
                body = render_mobile_html(codes, firma).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/manifest.json":
                body = json.dumps(MANIFEST_JSON, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/manifest+json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/icon.svg":
                body = APP_ICON_SVG.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/aktif-kodlar":
                codes = db.get_active_codes(company_filter=firma)
                payload = {
                    "toplam_aktif": len(codes),
                    "guncelleme_zamani": datetime.now(timezone.utc).isoformat(),
                    "kodlar": codes,
                }
                body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"hata": "Sayfa bulunamadi."}')

        def log_message(self, format, *args):
            pass

    return APIHandler


def start_api_server(db: CodeDatabase, engine: CodeTrackerEngine) -> None:
    server = HTTPServer((API_HOST, API_PORT), make_api_handler(db, engine))
    logger.info("PWA Mobil Uygulama: http://localhost:%d/ | JSON API: http://localhost:%d/aktif-kodlar", API_PORT, API_PORT)
    server.serve_forever()


# ---------------------------------------------------------------------------
# Başlatıcı: Trendyol, Zara, Getir & Yemeksepeti Kaynakları
# ---------------------------------------------------------------------------
def build_providers() -> List[BaseCodeProvider]:
    common_selectors = [
        "article",
        ".offer",
        ".coupon",
        ".deal",
        "[class*='coupon']",
        "[class*='offer']",
        "li",
    ]

    return [
        # --- TRENDYOL ---
        PortalPageProvider(
            company="Trendyol",
            url="https://www.trendyol.com/s/mega-kuponlar",
            card_selectors=["section", "div[class*='coupon']", "li"],
            include_campaigns_without_code=True,
        ),
        PortalPageProvider(
            company="Trendyol",
            url="https://www.picodi.com/tr/trendyol",
            card_selectors=common_selectors,
            include_campaigns_without_code=True,
        ),
        PortalPageProvider(
            company="Trendyol",
            url="https://indirimkodu.donanimhaber.com/trendyol/",
            card_selectors=common_selectors,
            include_campaigns_without_code=True,
        ),
        PortalPageProvider(
            company="Trendyol",
            url="https://indirimkodu.indirim.in/trendyol-indirim-kodu",
            card_selectors=common_selectors,
            include_campaigns_without_code=True,
        ),
        # --- ZARA ---
        PortalPageProvider(
            company="Zara",
            url="https://www.picodi.com/tr/zara",
            card_selectors=common_selectors,
            include_campaigns_without_code=True,
        ),
        PortalPageProvider(
            company="Zara",
            url="https://indirimkodu.donanimhaber.com/zara/",
            card_selectors=common_selectors,
            include_campaigns_without_code=True,
        ),
        # --- GETİR ---
        PortalPageProvider(
            company="Getir",
            url="https://www.picodi.com/tr/getir",
            card_selectors=common_selectors,
            include_campaigns_without_code=True,
        ),
        PortalPageProvider(
            company="Getir",
            url="https://indirimkodu.donanimhaber.com/getir/",
            card_selectors=common_selectors,
            include_campaigns_without_code=True,
        ),
        PortalPageProvider(
            company="Getir",
            url="https://indirimkodu.indirim.in/getir-indirim-kodu",
            card_selectors=common_selectors,
            include_campaigns_without_code=True,
        ),
        PortalPageProvider(
            company="Getir",
            url="https://www.kuponburada.com/getir-indirim-kodu/",
            card_selectors=common_selectors,
            include_campaigns_without_code=True,
        ),
        # --- YEMEKSEPETİ ---
        PortalPageProvider(
            company="Yemeksepeti",
            url="https://www.picodi.com/tr/yemeksepeti",
            card_selectors=common_selectors,
            include_campaigns_without_code=True,
        ),
        PortalPageProvider(
            company="Yemeksepeti",
            url="https://indirimkodu.donanimhaber.com/yemek-sepeti/",
            card_selectors=common_selectors,
            include_campaigns_without_code=True,
        ),
        PortalPageProvider(
            company="Yemeksepeti",
            url="https://indirimkodu.indirim.in/yemeksepeti-indirim-kodu",
            card_selectors=common_selectors,
            include_campaigns_without_code=True,
        ),
    ]


def main() -> None:
    db = CodeDatabase(DB_PATH)
    providers = build_providers()
    engine = CodeTrackerEngine(db, providers)

    api_thread = threading.Thread(target=start_api_server, args=(db, engine), daemon=True)
    api_thread.start()

    engine.run_cycle()

    schedule.every(CHECK_INTERVAL_MINUTES).minutes.do(engine.run_cycle)
    logger.info(
        "Sistem aktif. Her %d dakikada bir otomatik kontrol edilecek.",
        CHECK_INTERVAL_MINUTES,
    )

    try:
        while True:
            schedule.run_pending()
            time.sleep(5)
    except KeyboardInterrupt:
        logger.info("Sistem kullanıcı tarafından durduruldu.")


if __name__ == "__main__":
    main()