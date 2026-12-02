import json
import os
from datetime import datetime
from urllib.parse import urljoin, urlparse
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types

# === KONFIGURACJA ===
PLIK_LINKOW = "pellet.txt"
PLIK_HISTORII = "historia_cen.json"
PLIK_HTML = "index.html"

MAX_ROZMIAR_PLIKU = 15 * 1024 * 1024  # 15 MB limit dla PDF/obrazów
MAX_AUTO_PDF = 3  # Maksymalnie tyle PDF-ów automatycznie pobranych z jednej strony
SLOWA_KLUCZOWE_PDF = ("cennik", "pellet", "pelet", "opal", "opał", "oferta")

NTFY_TOPIC = os.getenv("NTFY_TOPIC")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

client = genai.Client(api_key=GEMINI_API_KEY)


def wykryj_mime_pliku(url: str, content_type: str) -> str | None:
    """Rozpoznaje, czy pobrany zasób to PDF lub obraz (po nagłówku lub rozszerzeniu)."""
    ct = (content_type or "").lower()
    sciezka = urlparse(url).path.lower()

    if "application/pdf" in ct or sciezka.endswith(".pdf"):
        return "application/pdf"
    if "image/jpeg" in ct or sciezka.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if "image/png" in ct or sciezka.endswith(".png"):
        return "image/png"
    if "image/webp" in ct or sciezka.endswith(".webp"):
        return "image/webp"
    return None


def pobierz_zrodlo(url: str) -> dict:
    """
    Pobiera stronę (HTML/API) lub plik binarny (PDF/obraz).
    Dla stron HTML dodatkowo wyszukuje linki do cenników PDF.
    """
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept-Language": "pl-PL,pl;q=0.9",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=30)
        resp.raise_for_status()

        # 1. Plik PDF lub zdjęcie cennika
        mime_type = wykryj_mime_pliku(url, resp.headers.get("Content-Type", ""))
        if mime_type:
            if len(resp.content) > MAX_ROZMIAR_PLIKU:
                print(f"  [POMINIĘTO] Plik za duży (>15 MB): {url}")
                return {"typ": "brak", "dane": None, "mime_type": None, "pdf_linki": []}
            print(f"  [PLIK] Pobrano {mime_type} ({len(resp.content) // 1024} KB)")
            return {"typ": "plik", "dane": resp.content, "mime_type": mime_type, "pdf_linki": []}

        # 2. Bezpośrednie API / JSON (np. ekologikasc.pl)
        if "api.php" in url or urlparse(url).path.lower().endswith(".json"):
            print(f"  [API] Pobrano {len(resp.text)} znaków")
            return {"typ": "tekst", "dane": resp.text[:150000], "mime_type": None, "pdf_linki": []}

        # 3. Zwykła strona HTML
        soup = BeautifulSoup(resp.text, "html.parser")

        # Automatyczne wykrywanie linków do PDF-ów z cennikiem przed czyszczeniem HTML
        pdf_linki = []
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            pelny_link = urljoin(url, href)
            if urlparse(pelny_link).path.lower().endswith(".pdf"):
                tekst_i_url = f"{a.get_text(' ', strip=True)} {pelny_link}".lower()
                if any(slowo in tekst_i_url for slowo in SLOWA_KLUCZOWE_PDF):
                    if pelny_link not in pdf_linki:
                        pdf_linki.append(pelny_link)
            if len(pdf_linki) >= MAX_AUTO_PDF:
                break

        for tag in soup(["script", "style", "noscript", "svg", "footer", "nav"]):
            tag.decompose()

        for a in soup.find_all("a", href=True):
            tekst = a.get_text(" ", strip=True)
            if tekst:
                a.replace_with(f" [{tekst}]({a['href']}) ")

        tekst_strony = "\n".join(
            linia.strip() for linia in soup.get_text("\n").splitlines() if linia.strip()
        )
        return {
            "typ": "tekst",
            "dane": tekst_strony[:50000],
            "mime_type": None,
            "pdf_linki": pdf_linki,
        }
    except Exception as e:
        print(f"  [BŁĄD POBIERANIA] {url}: {e}")
        return {"typ": "brak", "dane": None, "mime_type": None, "pdf_linki": []}


def wy
