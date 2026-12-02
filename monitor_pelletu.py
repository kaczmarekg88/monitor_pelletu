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


def wyciagnij_oferty_ai(url: str, dane, mime_type: str | None = None) -> list[dict]:
    """Używa Gemini do wyciągnięcia listy cen pelletu z tekstu, PDF-a lub obrazu."""
    instrukcja = f"""
    Przeanalizuj poniższe źródło ze sklepu ({url}) i wyciągnij WYŁĄCZNIE oferty sprzedaży całych palet, ton lub big bagów pelletu drzewnego (cena > 0).
    IGNORUJ pojedyncze worki (np. 15 kg, 20 kg, 25 kg) oraz opał inny niż pellet (np. węgiel, ekogroszek, drewno, brykiet).
    Dla każdej oferty podaj:
    - nazwa: pełna nazwa pelletu
    - cena: cena w PLN jako liczba zmiennoprzecinkowa (bez kosztów dostawy)
    - jednostka: np. "tona", "paleta 975kg", "big bag 1000kg"
    - waga_kg: szacowana waga w kilogramach jako liczba (np. 975 dla palety 975kg, 1000 dla tony/big baga; jeśli nie podano wprost dla palety wpisz 975)
    - promocja: true jeśli oferta jest wyraźnie oznaczona jako promocja/przecena, inaczej false
    - link: bezpośredni link do produktu (jeśli brak lub źródłem jest PDF/obraz, użyj {url})

    Zwróć WYŁĄCZNIE poprawny JSON w formacie listy obiektów. Jeśli nie ma ofert, zwróć [].
    """

    if mime_type:
        contents = [
            instrukcja,
            types.Part.from_bytes(data=dane, mime_type=mime_type),
        ]
    else:
        contents = f"{instrukcja}\n\nTreść strony:\n{dane}"

    try:
        response = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=contents,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.1,
            ),
        )
        wynik = json.loads(response.text)
        return wynik if isinstance(wynik, list) else []
    except Exception as e:
        print(f"  [BŁĄD AI] {url}: {e}")
        return []


def oblicz_cene_za_tone(cena: float, waga_kg) -> float:
    """Przelicza cenę oferty na równowartość za 1000 kg (1 tonę)."""
    try:
        waga = float(waga_kg)
        if waga > 0:
            return round((cena / waga) * 1000, 2)
    except (ValueError, TypeError):
        pass
    return round(cena, 2)


def wyslij_push(tytul: str, wiadomosc: str, link: str, priorytet: str = "default"):
    """Wysyła powiadomienie push przez ntfy.sh."""
    if not NTFY_TOPIC:
        return
    headers = {
        "Title": tytul.encode("utf-8"),
        "Priority": priorytet,
        "Click": link,
    }
    try:
        requests.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=wiadomosc.encode("utf-8"),
            headers=headers,
            timeout=10,
        )
    except Exception as e:
        print(f"  [BŁĄD PUSH] {e}")


def generuj_html(oferty: list[dict]):
    """Tworzy czytelną stronę mobilną z przyciskiem odświeżania."""
    teraz = datetime.now().strftime("%Y-%m-%d %H:%M")
    wiersze = ""

    for o in sorted(oferty, key=lambda x: x["cena_za_tone"]):
        domena = urlparse(o["link"]).netloc.replace("www.", "")
        badge = '<span class="promo">🔥 PROMOCJA</span>' if o.get("promocja") else ""
        etykieta_przycisku = "PDF" if urlparse(o["link"]).path.lower().endswith(".pdf") else "Sklep"
        wiersze += f"""
        <tr>
            <td>
                <strong>{o['nazwa']}</strong> {badge}<br>
                <small>{o.get('jednostka', '')} • {domena}</small>
            </td>
            <td class="cena">
                <strong>{o['cena']:.2f} zł</strong><br>
                <small class="tona">~{o['cena_za_tone']:.0f} zł/t</small>
            </td>
            <td><a href="{o['link']}" target="_blank">{etykieta_przycisku}</a></td>
        </tr>
        """

    skrypt_js = """
    <script>
        async function odswiezCeny() {
            const btn = document.getElementById("btn-refresh");
            const status = document.getElementById("status");
            let token = localStorage.getItem("gh_pellet_token");

            if (!token) {
                token = prompt("Wklej swój GitHub Token (zapisze się tylko na tym telefonie):");
                if (!token) return;
                localStorage.setItem("gh_pellet_token", token.trim());
            }

            btn.disabled = true;
            btn.innerText = "⏳ Uruchamiam...";
            status.innerText = "";

            try {
                const resp = await fetch(
                    "https://api.github.com/repos/kaczmarekg88/monitor_pelletu/actions/workflows/pellet.yml/dispatches",
                    {
                        method: "POST",
                        headers: {
                            "Authorization": "Bearer " + token.trim(),
                            "Accept": "application/vnd.github+json"
                        },
                        body: JSON.stringify({ ref: "main" })
                    }
                );

                if (resp.status === 204) {
                    status.innerText = "✅ Zlecono odświeżenie! Przeładuj stronę za ok. 1–2 minuty.";
                } else if (resp.status === 401 || resp.status === 403) {
                    localStorage.removeItem("gh_pellet_token");
                    status.innerText = "❌ Błędny token. Kliknij ponownie i wklej poprawny.";
                } else {
                    status.innerText = "❌ Błąd GitHuba: " + resp.status;
                }
            } catch (e) {
                status.innerText = "❌ Brak połączenia.";
            } finally {
                btn.disabled = false;
                btn.innerText = "🔄 Odśwież ceny";
            }
        }
    </script>
    """

    html = f"""<!DOCTYPE html>
<html lang="pl">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Ceny Pelletu</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; margin: 12px; background: #f4f6f8; color: #222; }}
        .top {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; }}
        h2 {{ margin: 0; }}
        button {{ background: #2563eb; color: #fff; border: none; padding: 8px 12px; border-radius: 6px; font-size: 0.9em; font-weight: 600; cursor: pointer; }}
        button:disabled {{ background: #94a3b8; }}
        .meta {{ color: #666; font-size: 0.85em; margin-bottom: 10px; }}
        #status {{ font-size: 0.85em; font-weight: 600; color: #0f766e; margin-bottom: 10px; }}
        table {{ width: 100%; border-collapse: collapse; background: #fff; border-radius: 10px; overflow: hidden; box-shadow: 0 1px 4px rgba(0,0,0,0.08); }}
        th, td {{ padding: 10px; border-bottom: 1px solid #eee; text-align: left; vertical-align: middle; }}
        th {{ background: #1e293b; color: #fff; font-size: 0.9em; }}
        .cena {{ white-space: nowrap; }}
        .tona {{ color: #0f766e; font-weight: 600; }}
        .promo {{ background: #fef3c7; color: #b45309; font-size: 0.75em; padding: 2px 5px; border-radius: 4px; font-weight: bold; }}
        a {{ background: #16a34a; color: #fff; padding: 7px 11px; border-radius: 6px; text-decoration: none; font-size: 0.85em; font-weight: 600; display: inline-block; }}
    </style>
</head>
<body>
    <div class="top">
        <h2>Ceny Pelletu</h2>
        <button id="btn-refresh" onclick="odswiezCeny()">🔄 Odśwież ceny</button>
    </div>
    <div class="meta">Aktualizacja: {teraz} • Ofert (palety/tony): {len(oferty)}</div>
    <div id="status"></div>
    <table>
        <tr><th>Produkt</th><th>Cena</th><th>Link</th></tr>
        {wiersze}
    </table>
    {skrypt_js}
</body>
</html>"""
    with open(PLIK_HTML, "w", encoding="utf-8") as f:
        f.write(html)


def przetworz_oferty(
    oferty: list[dict],
    bazowy_url: str,
    historia: dict,
    aktualne_oferty: list[dict],
    widziane_klucze: set[str],
) -> int:
    """Filtruje oferty, przelicza na tonę, aktualizuje historię i wysyła alerty."""
    licznik = 0

    for o in oferty:
        if o.get("cena") is None:
            continue
        try:
            nowa_cena = float(str(o["cena"]).replace(",", ".").replace(" ", "").strip())
        except (ValueError, TypeError):
            continue

        try:
            waga = float(o.get("waga_kg") or 0)
        except (ValueError, TypeError):
            waga = 0

        # Pomijamy ceny zerowe, pojedyncze worki (< 500 kg) i nierealnie niskie ceny (< 400 zł)
        if nowa_cena < 400 or (0 < waga < 500):
            continue

        o["cena"] = nowa_cena
        o["cena_za_tone"] = oblicz_cene_za_tone(nowa_cena, o.get("waga_kg"))

        link_oferty = (o.get("link") or bazowy_url).strip()
        if not link_oferty.startswith(("http://", "https://")):
            link_oferty = urljoin(bazowy_url, link_oferty)
        if "ekologikasc.pl/api.php" in link_oferty:
            link_oferty = "https://ekologikasc.pl/#opal"
        o["link"] = link_oferty

        klucz = f"{link_oferty} | {o.get('nazwa', 'Bez nazwy')}"
        if klucz in widziane_klucze:
            continue
        widziane_klucze.add(klucz)

        aktualne_oferty.append(o)
        licznik += 1

        if klucz in historia:
            stara_cena = float(historia[klucz]["cena"])
            roznica = nowa_cena - stara_cena

            if roznica > 0:
                wyslij_push(
                    tytul="📈 WZROST CENY PELLETU",
                    wiadomosc=f"{o['nazwa']}: {stara_cena:.2f} zł -> {nowa_cena:.2f} zł (+{roznica:.2f} zł)",
                    link=link_oferty,
                    priorytet="high",
                )
            elif roznica < 0:
                wyslij_push(
                    tytul="📉 SPADEK CENY PELLETU",
                    wiadomosc=f"{o['nazwa']}: {stara_cena:.2f} zł -> {nowa_cena:.2f} zł ({roznica:.2f} zł)",
                    link=link_oferty,
                    priorytet="default",
                )
        elif o.get("promocja"):
            wyslij_push(
                tytul="🔥 NOWA PROMOCJA NA PELLET",
                wiadomosc=f"{o['nazwa']} za {nowa_cena:.2f} zł (~{o['cena_za_tone']:.0f} zł/t)",
                link=link_oferty,
                priorytet="default",
            )

        historia[klucz] = o

    return licznik


def main():
    if os.path.exists(PLIK_HISTORII):
        with open(PLIK_HISTORII, "r", encoding="utf-8") as f:
            historia = json.load(f)
    else:
        historia = {}

    with open(PLIK_LINKOW, "r", encoding="utf-8") as f:
        linki = [linia.strip() for linia in f if linia.strip() and not linia.startswith("#")]

    aktualne_oferty = []
    widziane_klucze = set()
    sprawdzone_urle = set()

    for url in linki:
        if url in sprawdzone_urle:
            continue
        sprawdzone_urle.add(url)

        print(f"Sprawdzam: {url}")
        zrodlo = pobierz_zrodlo(url)
        if zrodlo["typ"] == "brak" or not zrodlo["dane"]:
            continue

        oferty = wyciagnij_oferty_ai(url, zrodlo["dane"], zrodlo["mime_type"])
        licznik = przetworz_oferty(oferty, url, historia, aktualne_oferty, widziane_klucze)
        print(f"  -> Znaleziono poprawnych ofert: {licznik}")

        # Automatyczne sprawdzenie wykrytych cenników PDF na stronie
        for pdf_url in zrodlo["pdf_linki"]:
            if pdf_url in sprawdzone_urle:
                continue
            sprawdzone_urle.add(pdf_url)

            print(f"  [AUTO-PDF] Sprawdzam znaleziony cennik: {pdf_url}")
            pdf_zrodlo = pobierz_zrodlo(pdf_url)
            if pdf_zrodlo["typ"] == "plik" and pdf_zrodlo["dane"]:
                pdf_oferty = wyciagnij_oferty_ai(pdf_url, pdf_zrodlo["dane"], pdf_zrodlo["mime_type"])
                pdf_licznik = przetworz_oferty(
                    pdf_oferty, pdf_url, historia, aktualne_oferty, widziane_klucze
                )
                print(f"    -> Znaleziono poprawnych ofert w PDF: {pdf_licznik}")

    with open(PLIK_HISTORII, "w", encoding="utf-8") as f:
        json.dump(historia, f, ensure_ascii=False, indent=2)

    generuj_html(aktualne_oferty)
    print(f"\nGotowe! Łącznie: {len(aktualne_oferty)} ofert. Wygenerowano {PLIK_HTML}.")


if __name__ == "__main__":
    main()
