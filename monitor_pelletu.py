import json
import os
from datetime import datetime
from urllib.parse import urlparse
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types

# === KONFIGURACJA ===
PLIK_LINKOW = "pellet.txt"
PLIK_HISTORII = "historia_cen.json"
PLIK_HTML = "index.html"

NTFY_TOPIC = os.getenv("NTFY_TOPIC")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

client = genai.Client(api_key=GEMINI_API_KEY)


def pobierz_tresc_strony(url: str) -> str:
    """Pobiera treść strony bezpośrednio (API/JSON lub HTML oczyszczony przez BeautifulSoup)."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept-Language": "pl-PL,pl;q=0.9",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=25)
        resp.raise_for_status()

        if "api.php" in url or url.endswith(".json"):
            print(f"  [DEBUG] Pobrano {len(resp.text)} znaków z API")
            return resp.text[:150000]

        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg", "footer", "nav"]):
            tag.decompose()

        # Zachowujemy linki w formacie [tekst](url), żeby AI znało adresy produktów
        for a in soup.find_all("a", href=True):
            tekst = a.get_text(" ", strip=True)
            if tekst:
                a.replace_with(f" [{tekst}]({a['href']}) ")

        tekst_strony = "\n".join(
            linia.strip() for linia in soup.get_text("\n").splitlines() if linia.strip()
        )
        return tekst_strony[:50000]
    except Exception as e:
        print(f"  [BŁĄD POBIERANIA] {url}: {e}")
        return ""

def wyciagnij_oferty_ai(url: str, tresc: str) -> list[dict]:
    """Używa Gemini do wyciągnięcia ustrukturyzowanej listy cen pelletu."""
    prompt = f"""
    prompt = f"""
    Przeanalizuj poniższą treść strony sklepu ({url}) i wyciągnij WYŁĄCZNIE oferty sprzedaży całych palet, ton lub big bagów pelletu drzewnego (cena > 0).
    IGNROUJ pojedyncze worki (np. 15 kg, 20 kg, 25 kg).
    Dla każdej oferty podaj:
    - nazwa: pełna nazwa pelletu
    - cena: cena w PLN jako liczba zmiennoprzecinkowa (bez kosztów dostawy)
    - jednostka: np. "tona", "paleta 975kg", "worek 15kg"
    - waga_kg: szacowana waga w kilogramach jako liczba (np. 15 dla worka 15kg, 975 dla palety 975kg, 1000 dla tony/big baga; jeśli nie podano wprost dla palety wpisz 975, dla worka 15)
    - promocja: true jeśli oferta jest wyraźnie oznaczona jako promocja/przecena, inaczej false
    - link: bezpośredni link do produktu (jeśli brak, użyj {url})

    Zwróć WYŁĄCZNIE poprawny JSON w formacie listy obiektów. Jeśli nie ma ofert, zwróć [].

    Treść strony:
    {tresc}
    """
    try:
        response = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.1,
            ),
        )
        return json.loads(response.text)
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
    # Awaryjnie: jeśli cena < 100 zł, zakładamy worek 15 kg; w przeciwnym razie tonę
    return round((cena / 15) * 1000, 2) if cena < 100 else round(cena, 2)


def wyslij_push(tytul: str, wiadomosc: str, link: str, priorytet: str = "default"):
    """Wysyła powiadomienie push przez ntfy.sh."""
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
            <td><a href="{o['link']}" target="_blank">Sklep</a></td>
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

def main():
    if os.path.exists(PLIK_HISTORII):
        with open(PLIK_HISTORII, "r", encoding="utf-8") as f:
            historia = json.load(f)
    else:
        historia = {}

    with open(PLIK_LINKOW, "r", encoding="utf-8") as f:
        linki = [linia.strip() for linia in f if linia.strip() and not linia.startswith("#")]

    aktualne_oferty = []

    for url in linki:
        print(f"Sprawdzam: {url}")
        tresc = pobierz_tresc_strony(url)
        if not tresc:
            continue

        oferty = wyciagnij_oferty_ai(url, tresc)
        licznik = 0

        for o in oferty:
            if o.get("cena") is None:
                continue
            try:
                nowa_cena = float(str(o["cena"]).replace(",", ".").replace(" ", "").strip())
            except (ValueError, TypeError):
                continue

            # Pomijamy ceny zerowe i ujemne
            if nowa_cena <= 0:

            # Pomijamy ceny zerowe, pojedyncze worki (poniżej 500 kg) i nierealnie niskie ceny (< 400 zł)
         try:
             waga = float(o.get("waga_kg") or 0)
         except (ValueError, TypeError):
             waga = 0

         if nowa_cena < 400 or (0 < waga < 500):
             continue

            o["cena"] = nowa_cena
            o["cena_za_tone"] = oblicz_cene_za_tone(nowa_cena, o.get("waga_kg"))
            link_oferty = o.get("link") or url
            if "ekologikasc.pl/api.php" in link_oferty:
                link_oferty = "https://ekologikasc.pl/#opal"
            o["link"] = link_oferty

            # Unikalny klucz oparty o link + nazwę (nie nadpisuje ofert z OLX o tej samej nazwie)
            klucz = f"{link_oferty} | {o.get('nazwa', 'Bez nazwy')}"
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

        print(f"  -> Znaleziono poprawnych ofert: {licznik}")

    with open(PLIK_HISTORII, "w", encoding="utf-8") as f:
        json.dump(historia, f, ensure_ascii=False, indent=2)

    generuj_html(aktualne_oferty)
    print(f"\nGotowe! Łącznie: {len(aktualne_oferty)} ofert. Wygenerowano {PLIK_HTML}.")


if __name__ == "__main__":
    main()
