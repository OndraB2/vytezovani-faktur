# Vytěžování faktur (lokální IDP s Human-in-the-Loop)

Prototyp lokální aplikace, která z přijaté faktury (PDF, JPG, PNG) vytěží strukturovaná data, nechá je zkontrolovat a opravit člověkem vedle náhledu dokumentu a po schválení vygeneruje validní JSON.

## Jak to funguje

1. **Nahrání** – soubor se ověří (přípona + magic bytes, max. 20 MB) a uloží do `data/<uuid>/`.
2. **Extrakce textu a struktury** – [Docling](https://github.com/docling-project/docling) provede analýzu layoutu (nadpisy, bloky, tabulky) a OCR (EasyOCR, čeština + angličtina). Výstupem je Markdown se zachovanými tabulkami a navíc pozice rozpoznaných slov (`layout.json`) a náhledy stránek PDF (`page-N.webp`) pro zvýraznění hodnot v UI.
3. **Sémantické parsování** – LLM převede text na strukturu podle JSON schématu:
   - **Ollama (výchozí)** – lokální model, data neopouštějí počítač.
   - **OpenAI (volitelně)** – jen pokud je v `.env` nastaven `OPENAI_API_KEY` **a** uživatel v UI výslovně souhlasí. Odesílá se pouze rozpoznaný text, ne originální soubor.
   - **Groq (volitelně)** – stejná pravidla s `GROQ_API_KEY`; výchozí model `openai/gpt-oss-20b` (strict JSON schéma). Groq nevrací logprobs, takže jistota vychází jen ze shody hodnot s textem.
4. **Validace** – deterministické kontroly: kontrolní součet IČO, formát DIČ (a shoda s IČO), splatnost ≥ vystavení, počet × cena = řádek, součet řádků vs. celková částka, ISO kód měny, povinná pole.
5. **Kontrola člověkem** – vlevo náhled dokumentu, vpravo editovatelný formulář a tabulka položek. Problémová pole jsou zvýrazněna a validace běží průběžně při úpravách. Viz [Zvýraznění hodnot v dokumentu](#zvýraznění-hodnot-v-dokumentu).
6. **Schválení a export** – po schválení se uloží `approved.json` a je ke stažení.

Vytěžovaná pole: IČO a DIČ dodavatele, číslo faktury, datum vystavení a splatnosti, celková částka a měna, řádkové položky (název, počet, jednotková cena, celkem).

## Instalace

Požadavky: Python 3.10+, [Ollama](https://ollama.com) se staženým modelem.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env          # případně upravit model / doplnit OpenAI klíč
ollama pull qwen2.5:3b        # výchozí model; přesnější je např. qwen2.5:7b nebo llama3.1
```

Při prvním zpracování dokumentu Docling stáhne modely pro layout a OCR (~stovky MB). Poté aplikace funguje zcela offline; stahování lze zakázat nastavením `HF_HUB_OFFLINE=1`.

## Spuštění

```bash
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8010
```

Otevřete <http://127.0.0.1:8010>. API dokumentace: <http://127.0.0.1:8010/api/docs>.

## Jistota AI

U každého vytěženého pole UI zobrazuje, nakolik si je systém hodnotou jistý (zelená ≥ 90 %, žlutá ≥ 60 %, červená níže). Skóre kombinuje dva nezávislé signály:

- **Jistota modelu** – pravděpodobnosti tokenů (logprobs), které LLM pro hodnotu vygeneroval; rozhoduje nejslabší token (jedna nejistá číslice = nejisté celé IČO). Funguje pro Ollamu i OpenAI.
- **Ověření v dokumentu** – zda se hodnota (po normalizaci formátů čísel, dat, měny) skutečně vyskytuje v rozpoznaném textu. Pokud ne, skóre se sníží ×0,65 – odhalí to halucinace i chyby OCR.

Nahoře je průměrná jistota, počet hodnot k ověření a kvalita rozpoznání z Doclingu. Barva souhrnu odpovídá nejméně jistému poli. Po ruční úpravě se u pole místo skóre zobrazí „upraveno“. Prázdné hodnoty skóre nemají (chybějící údaje hlásí validace). Pokud je zapnutý LangSmith, ukládá se `confidence_overall` do metadat běhu – s feedbackem z oprav lze ověřit, jak dobře jistota předpovídá chyby.

## Zvýraznění hodnot v dokumentu

Náhled ukazuje stránky s rozpoznanými hodnotami (data, částky, kódy, měny) jako boxy. Hodnoty, ze kterých jsou vyplněná pole, jsou zvýrazněné výrazně (tooltip ukáže pole), ostatní jen jemně.

- **Klik do pole** – zůstanou vidět jen hodnoty, které se do pole hodí, a šipka ukáže box, ze kterého hodnota pochází. Pole bez šipky obsahuje hodnotu, která v dokumentu není.
- **Klik na jiný box** – pole převezme jeho hodnotu (datum → ISO, „35 090,00“ → 35090, „Kč“ → CZK).
- **Klik na zvýrazněný box** bez vybraného pole – přejde na pole, které z něj bylo vyplněno. Esc výběr zruší.

LLM pracuje s Markdownem, takže zdroj hodnoty se dohledává zpětně (`app/layout.py`): hodnota pole se porovná s hodnotami na stránce (stejná normalizace jako ověření v dokumentu). Když se vyskytuje víckrát, rozhodnou popisky vedle ní („Datum vystavení“ vs. „DUZP“, „Číslo faktury“ vs. „Variabilní symbol“) a u položek řádek tabulky. Dokumenty zpracované před zavedením zvýraznění ukazují původní náhled; po „Znovu vytěžit“ proběhne OCR znovu a zvýraznění se doplní.

## Monitoring (LangSmith, volitelné)

V `.env` nastavte `LANGSMITH_TRACING=true` a `LANGSMITH_API_KEY`. Pak:

- **Trasování vytěžení** – každý běh LLM (prompt, odpověď, latence, model) se zapíše do projektu `LANGSMITH_PROJECT` s metadaty `document_id`, `provider`, `model`.
- **Opravy člověka jako feedback** – při schválení se porovná původní výstup modelu (`llm_output.json`) se schválenou verzí a k běhu se odešle:
  - `field_accuracy` – podíl polí, která kontrolor nemusel měnit (0–1), s výčtem opravených polí,
  - `approved_without_changes` – zda šla faktura schválit beze změn,
  - `correction` – schválená data (referenční výstup pro tvorbu datasetů a evaluací).

  To umožňuje porovnávat přesnost modelů (např. `qwen2.5:3b` vs. `gpt-5.4-mini`; srovnání viz `scripts/benchmark_models.py`) na reálných fakturách.

**Ochrana dat:** LangSmith je cloudová služba. Proto se ve výchozím stavu trasují **jen OpenAI běhy** (data už do cloudu odcházejí). Lokální Ollama běhy se trasují jen s `LANGSMITH_TRACE_LOCAL=true`. `LANGSMITH_HIDE_CONTENT=true` posílá jen metriky bez obsahu faktur. Pro data v EU použijte `LANGSMITH_ENDPOINT=https://eu.api.smith.langchain.com`. UI u volby modelu zobrazí „+ LangSmith trace“, pokud se daný běh trasuje.

## Testy

```bash
.venv/bin/pytest
.venv/bin/python tests/make_sample_invoice.py   # vygeneruje ukázkovou fakturu do tests/fixtures/
```

## Formát exportu

```json
{
  "schema_version": "1.0",
  "document_id": "…uuid…",
  "source_filename": "faktura.pdf",
  "approved_at": "2025-03-05T10:12:00Z",
  "extraction": { "provider": "ollama", "model": "qwen2.5:3b" },
  "invoice": {
    "supplier_ico": "12345679",
    "supplier_dic": "CZ12345679",
    "invoice_number": "FV-2025-0042",
    "issue_date": "2025-03-03",
    "due_date": "2025-03-17",
    "total_amount": "35090",
    "currency": "CZK",
    "subtotal": "29000",
    "vat_rate": "21",
    "vat_amount": "6090",
    "line_items": [
      { "name": "Licence software (roční)", "quantity": "1", "unit_price": "12000", "vat_rate": "21", "total": "12000" }
    ]
  }
}
```

`subtotal` / `vat_rate` / `vat_amount` jsou údaje ze souhrnu faktury (`vat_rate` jen při jediné sazbě). `vat_rate` u položky je vyplněno jen tehdy, když ho uvádí přímo řádek faktury. Částky jsou serializovány jako řetězce (přesná desetinná čísla, bez chyb plovoucí čárky), data ve formátu ISO 8601.

## Bezpečnost

- Server naslouchá pouze na `127.0.0.1`.
- Výchozí zpracování je plně lokální (Docling + Ollama). Cloud vyžaduje klíč v `.env` i souhlas při každém spuštění.
- Dokumenty se ukládají do `data/` (práva `700`) pod náhodnými UUID, nikdy pod jménem od uživatele; složka není servírována staticky.
- Logy obsahují jen ID dokumentů a stavy, nikoli obsah faktur.
- Dokument lze kdykoli smazat (tlačítko „Smazat“ / `DELETE /api/documents/{id}`).

## Struktura

```
app/
  main.py        FastAPI – API endpointy a statické UI
  config.py      nastavení (.env)
  schema.py      Pydantic modely (Invoice, export, schéma pro LLM)
  extraction.py  Docling – layout + OCR → Markdown, pozice slov, náhledy stránek
  layout.py      rozpoznané hodnoty na stránce a box, ze kterého je vyplněné každé pole
  llm.py         Ollama / OpenAI / Groq provider
  validation.py  business kontroly
  storage.py     lokální úložiště dokumentů
static/          UI (HTML/CSS/JS, bez build kroku)
tests/           unit testy a generátor ukázkové faktury
```
