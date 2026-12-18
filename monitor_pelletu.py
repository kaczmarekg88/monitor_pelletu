import copy
import hashlib
import json
import os
from datetime import datetime
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types

# === KONFIGURACJA ===
PLIK_LINKOW = "pellet.txt"
PLIK_HISTORII = "historia_cen.json"
PLIK_CACHE = "cache_cen.json"
PLIK_HTML = "index.html"
STREFA_PL = ZoneInfo("Europe/Warsaw")

MAX_ROZMIAR_PLIKU = 15 * 1024 * 1024  # 15 MB limit dla PDF/obrazów
MAX_AUTO_PDF = 3  # Maksymalnie tyle PDF-ów automatycznie pobranych z jednej strony
SLOWA_KLUCZOWE_PDF = ("cennik", "pellet", "pelet", "opal", "opał", "oferta")

NTFY_TOPIC = os.getenv("NTFY_TOPIC")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

client = genai.Client(api_key=GEMINI_API_KEY)


def oblicz_hash(dane) -> str:
    """Wylicza skrót SHA-256 dla tekstu strony lub surowych bajtów pliku (PDF/obraz)."""
    if isinstance(dane, bytes):
        return hashlib.sha256(dane).hexdigest()
    return hashlib.sha256(str(dane).encode("utf-8")).hexdigest()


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


def wyciagnij_oferty_ai(url: str, dane, mime_type: str | None = None) -> list[dict] | None:
    """Używa Gemini do wyciągnięcia listy cen pelletu. Zwraca None w razie błędu API."""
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
        return None


def pobierz_oferty_z_cache(
    url: str,
    dane,
    mime_type: str | None,
    cache: dict,
    statystyki: dict,
) -> list[dict]:
    """Sprawdza hash treści w cache. Nie zapisuje pustych wyników, żeby się na nich nie zablokować."""
    nowy_hash = oblicz_hash(dane)
    wpis = cache.get(url)

    if wpis and wpis.get("hash") == nowy_hash and wpis.get("oferty"):
        statystyki["cache_hits"] += 1
        print("  [CACHE] Brak zmian – pomijam zapytanie do Gemini")
        return copy.deepcopy(wpis["oferty"])

    statystyki["ai_calls"] += 1
    oferty = wyciagnij_oferty_ai(url, dane, mime_type)

    if oferty is None:
        if wpis and wpis.get("oferty"):
            print("  [CACHE] Używam poprzednich danych po błędzie AI")
            return copy.deepcopy(wpis["oferty"])
        return []

    print(f"  [DEBUG] Rozmiar danych: {len(dane)}, surowych ofert z AI: {len(oferty)}")

    if oferty:
        cache[url] = {
            "hash": nowy_hash,
            "zaktualizowano": datetime.now(STREFA_PL).strftime("%Y-%m-%d %H:%M"),
            "oferty": copy.deepcopy(oferty),
        }
    return oferty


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
    """Tworzy interaktywną stronę mobilną z sortowaniem tabeli i oknem statystyk."""
    teraz = datetime.now(STREFA_PL).strftime("%Y-%m-%d %H:%M")
    posortowane = sorted(oferty, key=lambda x: x["cena_za_tone"])

    dane_do_js = []
    for idx, o in enumerate(posortowane):
        domena = urlparse(o["link"]).netloc.replace("www.", "")
        jest_pdf = urlparse(o["link"]).path.lower().endswith(".pdf")
        dane_do_js.append({
            "id": idx,
            "nazwa": o.get("nazwa", "Bez nazwy"),
            "cena": float(o["cena"]),
            "cena_za_tone": float(o["cena_za_tone"]),
            "jednostka": o.get("jednostka", ""),
            "domena": domena,
            "promocja": bool(o.get("promocja")),
            "link": o["link"],
            "etykieta": "PDF" if jest_pdf else "Sklep",
            "historia": o.get("historia", []),
        })

    json_oferty = json.dumps(dane_do_js, ensure_ascii=False).replace("</", "<\\/")

    html = f"""<!DOCTYPE html>
<html lang="pl">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Ceny Pelletu</title>
    <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; margin: 12px; background: #f4f6f8; color: #222; }}
        .top {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 6px; flex-wrap: wrap; }}
        h2 {{ margin: 0; font-size: 1.35em; }}
        .actions {{ display: flex; gap: 6px; }}
        button {{ background: #2563eb; color: #fff; border: none; padding: 8px 11px; border-radius: 6px; font-size: 0.85em; font-weight: 600; cursor: pointer; }}
        button.secondary {{ background: #0f766e; }}
        button.ghost {{ background: #e2e8f0; color: #1e293b; }}
        button:disabled {{ background: #94a3b8; }}
        .meta {{ color: #666; font-size: 0.83em; margin-bottom: 10px; }}
        #status {{ font-size: 0.85em; font-weight: 600; color: #0f766e; margin-bottom: 10px; }}

        /* Okno statystyk */
        #stats-panel {{ display: none; background: #fff; border-radius: 10px; padding: 14px; margin-bottom: 14px; box-shadow: 0 2px 8px rgba(0,0,0,0.1); border: 1px solid #e2e8f0; }}
        .stats-header {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }}
        .stats-header h3 {{ margin: 0; font-size: 1.05em; color: #1e293b; }}
        .controls {{ display: grid; grid-template-columns: 1fr; gap: 8px; margin-bottom: 12px; }}
        @media (min-width: 600px) {{ .controls {{ grid-template-columns: 2fr 1fr 1fr; }} }}
        .control-group label {{ display: block; font-size: 0.75em; font-weight: 600; color: #64748b; margin-bottom: 3px; text-transform: uppercase; }}
        select {{ width: 100%; padding: 8px; border-radius: 6px; border: 1px solid #cbd5e1; background: #f8fafc; font-size: 0.9em; color: #1e293b; }}
        .kpi-row {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-bottom: 12px; }}
        .kpi {{ background: #f8fafc; padding: 8px; border-radius: 8px; text-align: center; border: 1px solid #e2e8f0; }}
        .kpi small {{ display: block; font-size: 0.72em; color: #64748b; }}
        .kpi strong {{ font-size: 0.95em; color: #0f172a; }}
        .chart-wrap {{ position: relative; height: 240px; width: 100%; }}
        .chart-hint {{ font-size: 0.78em; color: #64748b; margin-top: 8px; text-align: center; }}

        /* Tabela i sortowanie */
        table {{ width: 100%; border-collapse: collapse; background: #fff; border-radius: 10px; overflow: hidden; box-shadow: 0 1px 4px rgba(0,0,0,0.08); }}
        th, td {{ padding: 10px; border-bottom: 1px solid #eee; text-align: left; vertical-align: middle; }}
        th {{ background: #1e293b; color: #fff; font-size: 0.9em; user-select: none; }}
        th.sortable {{ cursor: pointer; }}
        th.sortable:hover {{ background: #334155; }}
        .sort-icon {{ font-size: 0.8em; margin-left: 4px; opacity: 0.85; }}
        .cena {{ white-space: nowrap; }}
        .tona {{ color: #0f766e; font-weight: 600; }}
        .promo {{ background: #fef3c7; color: #b45309; font-size: 0.75em; padding: 2px 5px; border-radius: 4px; font-weight: bold; }}
        .row-links {{ display: flex; gap: 5px; align-items: center; }}
        a.btn-shop {{ background: #16a34a; color: #fff; padding: 7px 10px; border-radius: 6px; text-decoration: none; font-size: 0.82em; font-weight: 600; display: inline-block; }}
        button.btn-chart {{ background: #e0f2fe; color: #0369a1; padding: 7px 8px; border-radius: 6px; font-size: 0.85em; }}
    </style>
</head>
<body>
    <div class="top">
        <h2>Ceny Pelletu</h2>
        <div class="actions">
            <button class="secondary" onclick="toggleStats()">📊 Statystyki</button>
            <button id="btn-refresh" onclick="odswiezCeny()">🔄 Odśwież</button>
        </div>
    </div>
    <div class="meta">Aktualizacja: {teraz} • Ofert (palety/tony): {len(posortowane)}</div>
    <div id="status"></div>

    <!-- OKNO STATYSTYK -->
    <div id="stats-panel">
        <div class="stats-header">
            <h3>📈 Historia zmian cen (zł/t)</h3>
            <button class="ghost" onclick="toggleStats()">✕ Zamknij</button>
        </div>
        <div class="controls">
            <div class="control-group">
                <label for="stat-product">Marka / produkt pelletu</label>
                <select id="stat-product" onchange="renderChart()"></select>
            </div>
            <div class="control-group">
                <label for="stat-range">Zakres dat</label>
                <select id="stat-range" onchange="renderChart()">
                    <option value="7">Ostatnie 7 dni</option>
                    <option value="30" selected>Ostatnie 30 dni</option>
                    <option value="90">Ostatnie 3 miesiące</option>
                    <option value="365">Ostatni rok</option>
                    <option value="all">Cały okres</option>
                </select>
            </div>
            <div class="control-group">
                <label for="stat-granularity">Grupowanie</label>
                <select id="stat-granularity" onchange="renderChart()">
                    <option value="day" selected>W dniach</option>
                    <option value="week">W tygodniach</option>
                    <option value="month">W miesiącach</option>
                </select>
            </div>
        </div>
        <div class="kpi-row">
            <div class="kpi"><small>Aktualna</small><strong id="kpi-now">-</strong></div>
            <div class="kpi"><small>Najniższa</small><strong id="kpi-min">-</strong></div>
            <div class="kpi"><small>Najwyższa</small><strong id="kpi-max">-</strong></div>
        </div>
        <div class="chart-wrap">
            <canvas id="priceChart"></canvas>
        </div>
        <div class="chart-hint" id="chart-hint"></div>
    </div>

    <!-- TABELA CEN -->
    <table>
        <thead>
            <tr>
                <th class="sortable" onclick="sortTable('nazwa')">Produkt <span id="sort-nazwa" class="sort-icon">⇅</span></th>
                <th class="sortable" onclick="sortTable('cena')">Cena <span id="sort-cena" class="sort-icon">▲</span></th>
                <th>Akcja</th>
            </tr>
        </thead>
        <tbody id="tabela-body"></tbody>
    </table>

    <script>
        const OFERTY = {json_oferty};
        let sortCol = "cena";
        let sortAsc = true;
        let chartInstance = null;

        function escapeHtml(str) {{
            return String(str)
                .replace(/&/g, "&amp;")
                .replace(/</g, "&lt;")
                .replace(/>/g, "&gt;")
                .replace(/"/g, "&quot;");
        }}

        function renderTable() {{
            const tbody = document.getElementById("tabela-body");
            const sorted = [...OFERTY].sort((a, b) => {{
                if (sortCol === "nazwa") {{
                    const cmp = a.nazwa.localeCompare(b.nazwa, "pl", {{ sensitivity: "base" }});
                    return sortAsc ? cmp : -cmp;
                }} else {{
                    return sortAsc ? a.cena_za_tone - b.cena_za_tone : b.cena_za_tone - a.cena_za_tone;
                }}
            }});

            document.getElementById("sort-nazwa").innerText = sortCol === "nazwa" ? (sortAsc ? "▲" : "▼") : "⇅";
            document.getElementById("sort-cena").innerText = sortCol === "cena" ? (sortAsc ? "▲" : "▼") : "⇅";

            tbody.innerHTML = sorted.map(o => {{
                const badge = o.promocja ? '<span class="promo">🔥 PROMOCJA</span>' : '';
                return `
                <tr>
                    <td>
                        <strong>${{escapeHtml(o.nazwa)}}</strong> ${{badge}}<br>
                        <small>${{escapeHtml(o.jednostka)}} • ${{escapeHtml(o.domena)}}</small>
                    </td>
                    <td class="cena">
                        <strong>${{o.cena.toFixed(2)}} zł</strong><br>
                        <small class="tona">~${{Math.round(o.cena_za_tone)}} zł/t</small>
                    </td>
                    <td>
                        <div class="row-links">
                            <button class="btn-chart" title="Wykres ceny" onclick="openStatsFor(${{o.id}})">📈</button>
                            <a class="btn-shop" href="${{escapeHtml(o.link)}}" target="_blank">${{escapeHtml(o.etykieta)}}</a>
                        </div>
                    </td>
                </tr>`;
            }}).join("");
        }}

        function sortTable(col) {{
            if (sortCol === col) {{
                sortAsc = !sortAsc;
            }} else {{
                sortCol = col;
                sortAsc = true;
            }}
            renderTable();
        }}

        function initStatsDropdown() {{
            const select = document.getElementById("stat-product");
            const byName = [...OFERTY].sort((a, b) => a.nazwa.localeCompare(b.nazwa, "pl"));
            select.innerHTML = byName.map(o =>
                `<option value="${{o.id}}">${{escapeHtml(o.nazwa)}} (${{escapeHtml(o.domena)}})</option>`
            ).join("");
        }}

        function toggleStats() {{
            const panel = document.getElementById("stats-panel");
            const isHidden = panel.style.display === "none" || panel.style.display === "";
            panel.style.display = isHidden ? "block" : "none";
            if (isHidden) renderChart();
        }}

        function openStatsFor(id) {{
            const panel = document.getElementById("stats-panel");
            panel.style.display = "block";
            document.getElementById("stat-product").value = String(id);
            renderChart();
            panel.scrollIntoView({{ behavior: "smooth" }});
        }}

        function getMondayKey(dateObj) {{
            const d = new Date(dateObj);
            const day = d.getDay();
            const diff = d.getDate() - day + (day === 0 ? -6 : 1);
            d.setDate(diff);
            const yyyy = d.getFullYear();
            const mm = String(d.getMonth() + 1).padStart(2, "0");
            const dd = String(d.getDate()).padStart(2, "0");
            return `${{yyyy}}-${{mm}}-${{dd}}`;
        }}

        function formatLabel(key, granularity) {{
            if (granularity === "month") {{
                const [y, m] = key.split("-");
                return `${{m}}.${{y}}`;
            }}
            const [y, m, d] = key.split("-");
            return granularity === "week" ? `Tydz. ${{d}}.${{m}}` : `${{d}}.${{m}}.${{y}}`;
        }}

        function renderChart() {{
            if (OFERTY.length === 0) return;
            const selectedId = Number(document.getElementById("stat-product").value);
            const rangeVal = document.getElementById("stat-range").value;
            const granularity = document.getElementById("stat-granularity").value;

            const oferta = OFERTY.find(o => o.id === selectedId) || OFERTY[0];
            let punkty = Array.isArray(oferta.historia) ? [...oferta.historia] : [];

            if (rangeVal !== "all") {{
                const days = Number(rangeVal);
                const cutoff = new Date();
                cutoff.setHours(0, 0, 0, 0);
                cutoff.setDate(cutoff.getDate() - days);
                punkty = punkty.filter(p => new Date(p.data + "T00:00:00") >= cutoff);
            }}

            const grupy = new Map();
            punkty.forEach(p => {{
                let key = p.data;
                if (granularity === "week") {{
                    key = getMondayKey(new Date(p.data + "T00:00:00"));
                }} else if (granularity === "month") {{
                    key = p.data.slice(0, 7);
                }}
                if (!grupy.has(key)) grupy.set(key, []);
                grupy.get(key).push(Number(p.cena_za_tone));
            }});

            const sortedKeys = Array.from(grupy.keys()).sort();
            const labels = sortedKeys.map(k => formatLabel(k, granularity));
            const values = sortedKeys.map(k => {{
                const arr = grupy.get(k);
                const avg = arr.reduce((s, v) => s + v, 0) / arr.length;
                return Math.round(avg);
            }});

            document.getElementById("kpi-now").innerText = `${{Math.round(oferta.cena_za_tone)}} zł/t`;
            if (values.length > 0) {{
                document.getElementById("kpi-min").innerText = `${{Math.min(...values)}} zł/t`;
                document.getElementById("kpi-max").innerText = `${{Math.max(...values)}} zł/t`;
            }} else {{
                document.getElementById("kpi-min").innerText = "-";
                document.getElementById("kpi-max").innerText = "-";
            }}

            document.getElementById("chart-hint").innerText =
                values.length <= 1
                    ? "Historia zbiera się automatycznie przy każdym odświeżeniu — kolejne punkty pojawią się w następnych dniach."
                    : `Liczba punktów na wykresie: ${{values.length}}`;

            const ctx = document.getElementById("priceChart").getContext("2d");
            if (chartInstance) chartInstance.destroy();

            chartInstance = new Chart(ctx, {{
                type: "line",
                data: {{
                    labels: labels,
                    datasets: [{{
                        label: "Cena za tonę (zł/t)",
                        data: values,
                        borderColor: "#0f766e",
                        backgroundColor: "rgba(15, 118, 110, 0.12)",
                        borderWidth: 2.5,
                        pointRadius: values.length === 1 ? 6 : 4,
                        pointBackgroundColor: "#0f766e",
                        fill: true,
                        tension: 0.2
                    }}]
                }},
                options: {{
                    responsive: true,
                    maintainAspectRatio: false,
                    plugins: {{
                        legend: {{ display: false }},
                        tooltip: {{
                            callbacks: {{
                                label: ctx => ` ${{ctx.parsed.y}} zł/t`
                            }}
                        }}
                    }},
                    scales: {{
                        y: {{
                            ticks: {{
                                callback: val => val + " zł"
                            }}
                        }}
                    }}
                }}
            }});
        }}

        async function odswiezCeny() {{
            const btn = document.getElementById("btn-refresh");
            const status = document.getElementById("status");
            let token = localStorage.getItem("gh_pellet_token");

            if (!token) {{
                token = prompt("Wklej swój GitHub Token (zapisze się tylko na tym telefonie):");
                if (!token) return;
                localStorage.setItem("gh_pellet_token", token.trim());
            }}

            btn.disabled = true;
            btn.innerText = "⏳ Uruchamiam...";
            status.innerText = "";

            try {{
                const resp = await fetch(
                    "https://api.github.com/repos/kaczmarekg88/monitor_pelletu/actions/workflows/pellet.yml/dispatches",
                    {{
                        method: "POST",
                        headers: {{
                            "Authorization": "Bearer " + token.trim(),
                            "Accept": "application/vnd.github+json"
                        }},
                        body: JSON.stringify({{ ref: "main" }})
                    }}
                );

                if (resp.status === 204) {{
                    status.innerText = "✅ Zlecono odświeżenie! Przeładuj stronę za ok. 1–2 minuty.";
                }} else if (resp.status === 401 || resp.status === 403) {{
                    localStorage.removeItem("gh_pellet_token");
                    status.innerText = "❌ Błędny token. Kliknij ponownie i wklej poprawny.";
                }} else {{
                    status.innerText = "❌ Błąd GitHuba: " + resp.status;
                }}
            }} catch (e) {{
                status.innerText = "❌ Brak połączenia.";
            }} finally {{
                btn.disabled = false;
                btn.innerText = "🔄 Odśwież";
            }}
        }}

        initStatsDropdown();
        renderTable();
    </script>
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
    """Filtruje oferty, przelicza na tonę, aktualizuje historię czasową i wysyła alerty."""
    licznik = 0
    dzis = datetime.now(STREFA_PL).strftime("%Y-%m-%d")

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

        poprzedni_wpis = historia.get(klucz, {})
        lista_pomiarow = list(poprzedni_wpis.get("historia", []))

        if not lista_pomiarow and "cena" in poprzedni_wpis:
            stara_tona = float(
                poprzedni_wpis.get("cena_za_tone")
                or oblicz_cene_za_tone(float(poprzedni_wpis["cena"]), poprzedni_wpis.get("waga_kg"))
            )
            lista_pomiarow.append({
                "data": dzis,
                "cena": float(poprzedni_wpis["cena"]),
                "cena_za_tone": stara_tona,
            })

        nowy_punkt = {
            "data": dzis,
            "cena": nowa_cena,
            "cena_za_tone": o["cena_za_tone"],
        }
        if lista_pomiarow and lista_pomiarow[-1].get("data") == dzis:
            lista_pomiarow[-1] = nowy_punkt
        else:
            lista_pomiarow.append(nowy_punkt)

        o["historia"] = lista_pomiarow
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

    if os.path.exists(PLIK_CACHE):
        with open(PLIK_CACHE, "r", encoding="utf-8") as f:
            cache = json.load(f)
    else:
        cache = {}

    with open(PLIK_LINKOW, "r", encoding="utf-8") as f:
        linki = [linia.strip() for linia in f if linia.strip() and not linia.startswith("#")]

    aktualne_oferty = []
    widziane_klucze = set()
    sprawdzone_urle = set()
    statystyki = {"ai_calls": 0, "cache_hits": 0}

    for url in linki:
        if url in sprawdzone_urle:
            continue
        sprawdzone_urle.add(url)

        print(f"Sprawdzam: {url}")
        zrodlo = pobierz_zrodlo(url)
        if zrodlo["typ"] == "brak" or not zrodlo["dane"]:
            continue

        oferty = pobierz_oferty_z_cache(url, zrodlo["dane"], zrodlo["mime_type"], cache, statystyki)
        licznik = przetworz_oferty(oferty, url, historia, aktualne_oferty, widziane_klucze)
        print(f"  -> Znaleziono poprawnych ofert: {licznik}")

        for pdf_url in zrodlo["pdf_linki"]:
            if pdf_url in sprawdzone_urle:
                continue
            sprawdzone_urle.add(pdf_url)

            print(f"  [AUTO-PDF] Sprawdzam znaleziony cennik: {pdf_url}")
            pdf_zrodlo = pobierz_zrodlo(pdf_url)
            if pdf_zrodlo["typ"] == "plik" and pdf_zrodlo["dane"]:
                pdf_oferty = pobierz_oferty_z_cache(
                    pdf_url, pdf_zrodlo["dane"], pdf_zrodlo["mime_type"], cache, statystyki
                )
                pdf_licznik = przetworz_oferty(
                    pdf_oferty, pdf_url, historia, aktualne_oferty, widziane_klucze
                )
                print(f"    -> Znaleziono poprawnych ofert w PDF: {pdf_licznik}")

    with open(PLIK_HISTORII, "w", encoding="utf-8") as f:
        json.dump(historia, f, ensure_ascii=False, indent=2)

    with open(PLIK_CACHE, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)

    generuj_html(aktualne_oferty)
    print(
        f"\nGotowe! Łącznie: {len(aktualne_oferty)} ofert "
        f"(zapytań do Gemini: {statystyki['ai_calls']}, z cache: {statystyki['cache_hits']}). "
        f"Wygenerowano {PLIK_HTML}."
    )


if __name__ == "__main__":
    main()
