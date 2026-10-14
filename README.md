# Vytěžování faktur (IDP s Human-in-the-Loop)

Webová aplikace pro klientské firmy: z přijaté faktury (PDF, JPG, PNG) vytěží strukturovaná data, nechá je zkontrolovat a opravit člověkem vedle náhledu dokumentu a po schválení vygeneruje validní JSON, ISDOC nebo Pohoda XML. Jedna instance slouží více firmám; každá vidí jen své dokumenty. Lze ji provozovat i lokálně pro jednu firmu (s Ollamou). Viz [Provoz pro klienty](#provoz-pro-klienty).

## Jak to funguje

1. **Nahrání** – soubory (i víc najednou) se ověří (přípona + magic bytes, max. 20 MB), uloží do `data/<uuid>/` a zařadí do fronty; zpracovávají se postupně jedním vláknem.
2. **Extrakce textu a struktury** – [Docling](https://github.com/docling-project/docling) provede analýzu layoutu (nadpisy, bloky, tabulky) a OCR (EasyOCR, čeština + angličtina). Výstupem je Markdown se zachovanými tabulkami a navíc pozice rozpoznaných slov (`layout.json`) a náhledy stránek PDF (`page-N.webp`) pro zvýraznění hodnot v UI.
3. **Sémantické parsování** – LLM převede text na strukturu podle JSON schématu:
   - **Ollama (výchozí)** – lokální model, data neopouštějí počítač.
   - **OpenAI (volitelně)** – jen pokud je v `.env` nastaven `OPENAI_API_KEY` **a** uživatel v UI výslovně souhlasí. Odesílá se pouze rozpoznaný text, ne originální soubor.
   - **Groq (volitelně)** – stejná pravidla s `GROQ_API_KEY`; výchozí model `openai/gpt-oss-20b` (strict JSON schéma). Groq nevrací logprobs, takže jistota vychází jen ze shody hodnot s textem.
4. **Validace** – deterministické kontroly: kontrolní součet IČO, formát DIČ (a shoda s IČO), kontrolní součet čísla účtu a IBAN, splatnost ≥ vystavení, DUZP blízko data vystavení, počet × cena = řádek, rekapitulace DPH po sazbách proti položkám a celkům, ISO kód měny, povinná pole. Navíc [ověření dodavatele](#ověření-dodavatele-ares-a-registr-plátců-dph) v ARES a registru plátců DPH (volitelně) a upozornění na možnou duplicitu (stejný dodavatel a číslo faktury).
5. **Kontrola člověkem** – vlevo náhled dokumentu, vpravo editovatelný formulář a tabulka položek. Problémová pole jsou zvýrazněna a validace běží průběžně při úpravách. Viz [Zvýraznění hodnot v dokumentu](#zvýraznění-hodnot-v-dokumentu).
6. **Schválení a export** – po schválení se uloží `approved.json`; ke stažení je jako JSON, [ISDOC nebo Pohoda XML](#export-isdoc-a-pohoda), po jednom i hromadně.

Vytěžovaná pole:

- **dodavatel** – název, IČO, DIČ, adresa, číslo účtu a IBAN;
- **odběratel** – název, IČO, DIČ;
- **doklad** – číslo faktury, variabilní symbol, datum vystavení, DUZP a splatnosti;
- **částky** – základ, sazba DPH, DPH, celkem k úhradě, měna, rekapitulace DPH po sazbách;
- **řádkové položky** – název, počet, jednotková cena, sazba DPH, celkem.

Nová pole jsou ve schématu LLM až za položkami a prompt se nezměnil, takže se přesnost starších polí nezhoršila (ověřeno `scripts/benchmark_models.py`). Po modelu běží deterministické úpravy: číslo účtu se očistí od názvu banky, sazba zadaná jako zlomek se převede na procenta, základ omylem včetně DPH se opraví, řádek „Zaokrouhlení“ na konci položek se vyřadí (zaokrouhlení export dopočítá z celkové částky) a chybějící VS se doplní z čísla faktury, pokud ho dokument uvádí.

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

Lokálně přes `http://` nastavte v `.env` `COOKIE_SECURE=false` (jinak prohlížeč přihlašovací cookie nepošle). Přihlášení je povinné i lokálně – firmu a uživatele založte příkazem (vypíše odkaz pro nastavení hesla):

```bash
PYTHONPATH=. .venv/bin/python scripts/manage.py create-org --name "Naše firma s.r.o." --ico 27082440 --admin vy@firma.cz
```

Pak otevřete vypsaný odkaz, nastavte heslo a jste v aplikaci (<http://127.0.0.1:8010>). API dokumentace je po přihlášení na <http://127.0.0.1:8010/api/docs>.

Aplikace běží jako jeden proces (fronta zpracování je v paměti) – nespouštějte ji s `--workers`. Po restartu se čekající lokální úlohy zařadí znovu, cloudové jen u firem se souhlasem ze smlouvy; ostatní cloudové úlohy skončí chybou a je třeba je spustit znovu (souhlas s odesláním platil pro dané spuštění).

## Provoz pro klienty

Jedna sdílená instance na serveru, ke které se přihlašují uživatelé klientských firem.

- **Firmy a uživatelé** jsou v `data/app.db` (SQLite). Každý dokument nese `org_id` své firmy; jediný kontrolní bod (`owned_meta` v `app/main.py`) vrací pro cizí dokument 404 a test `tests/test_tenancy.py` projde všechny routy s `{doc_id}`, takže nová routa bez kontroly neprojde. Duplicity, seznam i hromadný export jsou jen v rámci firmy.
- **Přihlášení** e-mailem a heslem (Argon2), relace v HttpOnly cookie uložená v databázi (ne JWT: odhlášení, odebrání uživatele i reset hesla platí okamžitě). Bez přihlášení vrací každé `/api` volání 401 kromě přihlášení a nastavení hesla. Po 5 chybných pokusech za 15 minut je přihlášení k účtu z dané adresy dočasně blokované, po 30 chybných pokusech z jedné adresy (na jakékoli účty) celé přihlašování z ní; souběžná ověření hesla jsou omezená, aby nápor přihlášení nevyčerpal paměť serveru. Požadavky měnící data musí mít `Origin` aplikace (CSRF).
- **Bez e-mailů:** pozvánku i zapomenuté heslo řeší jednorázový odkaz (platí 7 dní; nový odkaz zneplatní předchozí; token je za `#`, takže se nedostane do logů serveru), který vytvoří správce firmy v *Nastavení → Uživatelé* (nebo provozovatel přes `manage.py`) a pošle kolegovi sám.
- **Role:** *správce* mění údaje firmy a spravuje uživatele, *uživatel* nahrává, kontroluje, schvaluje a exportuje. Kdo dokument schválil, se ukládá do `meta.json` (`approved_by`).
- **Nastavení firmy** (v aplikaci): IČO, DIČ, název a adresa odběratele (tlačítko ARES je doplní), nastavení exportu do Pohody. Nahrazuje dřívější `OWN_*` a `POHODA_*` v `.env`.
- **LLM:** na serveru bez GPU `OLLAMA_ENABLED=false` a `OPENAI_API_KEY`. Souhlas s odesláním textu do cloudu buď dá uživatel při nahrání, nebo ho provozovatel zaznamená u firmy podle smlouvy (`manage.py cloud-consent --org … on`) a aplikace se pak neptá.

### Správa (provozovatel)

```bash
M="docker compose exec app python scripts/manage.py"   # lokálně: PYTHONPATH=. .venv/bin/python scripts/manage.py
$M create-org --name "Klient s.r.o." --ico 12345679 --admin ucetni@klient.cz --cloud-consent
$M add-user --org <id> --email kolega@klient.cz [--role admin]
$M password-link --email ucetni@klient.cz      # zapomenuté heslo
$M list-orgs                                   # firmy, uživatelé, počty dokumentů
$M cloud-consent --org <id> on|off
$M delete-org --org <id>                       # firma, uživatelé i všechny dokumenty (potvrzení názvem)
$M migrate --org <id>                          # dokumenty z doby před firmami + OWN_*/POHODA_* z .env
```

### Nasazení (Docker + Caddy)

Server v EU, např. 4 vCPU / 16 GB RAM (OCR na CPU ~15 s na stránku). DNS domény musí mířit na server.

```bash
cp .env.example .env    # DOMAIN=faktury.example.cz, OPENAI_API_KEY=…, OLLAMA_ENABLED=false, REGISTRY_ENABLED=true
docker compose up -d --build
docker compose exec app python scripts/manage.py create-org --name "…" --ico … --admin …
```

- Image (`Dockerfile`) má PyTorch pro CPU a při buildu stáhne modely Doclingu a EasyOCR, za běhu je offline (`HF_HUB_OFFLINE=1`). Běží jako neprivilegovaný uživatel, jeden proces.
- Caddy (`Caddyfile`) vystaví HTTPS certifikát Let's Encrypt, přidá HSTS a omezí velikost požadavku; aplikace sama ven publikovaná není.
- Data jsou ve volume `data` (`/data`: dokumenty + `app.db`).

**Zálohy** (denně, např. cronem): konzistentní kopie databáze a pak šifrovaná záloha celého volume, třeba [restic](https://restic.net) do objektového úložiště:

```bash
docker compose exec app python scripts/manage.py backup-db /data/backup-app.db
restic -r s3:… backup /var/lib/docker/volumes/<projekt>_data/_data
```

Obnova: zastavit `app`, vrátit obsah volume, `backup-app.db` přejmenovat na `app.db`, spustit.

**Před spuštěním mimo kód:** smlouva o zpracování osobních údajů s každým klientem (faktury OSVČ obsahují osobní údaje), seznam subdodavatelů (hosting, OpenAI – ověřte podmínky API a uložení dat v EU, `OPENAI_BASE_URL`), podmínky použití (aplikace není archiv účetních dokladů, výstup je třeba zkontrolovat).

## Hromadné zpracování a kontrola

- **Seznam dokumentů** vlevo ukazuje dodavatele, číslo, částku, stav nebo pořadí ve frontě, počet chyb a upozornění, jistotu AI, příznaky z registrů, duplicity a stav exportu. Filtry (ke kontrole, ve zpracování, schválené, neexportované, chyby), hledání a „Další ke kontrole“; volitelně se po schválení otevře další dokument.
- **Navigace** jde přes adresu (`#<id>`), takže funguje Zpět/Vpřed v prohlížeči. Rozpracované úpravy se při přechodu na jiný dokument uloží.
- **Klávesové zkratky:**

  | Zkratka | Akce |
  |---|---|
  | Ctrl+Enter | schválit |
  | Ctrl+S | uložit rozpracované |
  | Alt+↓ / Alt+↑ | další / předchozí dokument (i v poli) |
  | J / K | další / předchozí dokument |
  | N | další ke kontrole |
  | / | hledat |
  | ? | nápověda |

  Enter v poli formulář neschválí.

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

## Ověření dodavatele (ARES a registr plátců DPH)

Zapíná se v `.env` (`REGISTRY_ENABLED=true`). Pak se po vytěžení, po změně IČO/DIČ v UI (s krátkou prodlevou) a při schválení dohledá:

- **ARES** – obchodní jméno, sídlo a DIČ podle IČO. Rozdílný název nebo DIČ, zánik subjektu či nenalezené IČO jsou upozornění. Tlačítko „Převzít název a adresu“ vyplní údaje z ARES.
- **Registr plátců DPH (MF ČR)** – zda je dodavatel nespolehlivý plátce a jaké účty zveřejnil. Nespolehlivý plátce zveřejněný k DUZP nebo dříve je **chyba**, protože odběratel ručí za DPH (§ 109 ZDPH). Účet, který mezi zveřejněnými není, je upozornění; nad 540 000 Kč (dvojnásobek limitu pro platbu v hotovosti) s poznámkou o ručení.

Výsledek se ukládá k dokumentu (`registry.json`) a u schválení i do exportu (`supplier_check`). Platí k okamžiku ověření. Odpovědi se drží v paměti 6 h, chyby 60 s, takže výpadek (registr DPH má každou noc odstávku 00:00–00:10) nezdržuje psaní. Ověřují se jen česká IČO/DIČ; u zahraničních dodavatelů se nic nedotazuje.

## Export ISDOC a Pohoda

Schválený dokument jde stáhnout jako JSON, **ISDOC 6.0.2** nebo **Pohoda XML**; v seznamu lze vybrat víc schválených dokumentů a stáhnout je najednou (ISDOC a JSON jako zip, Pohoda jako jeden `dataPack`).

- Údaje firmy-odběratele (`dataPack@ico`) se berou z *Nastavení firmy* v aplikaci.
- Adresa dodavatele je ze sídla v ARES, jinak z vytěžené adresy.
- DUZP chybí-li, použije se datum vystavení.
- Rekapitulace DPH je zdrojem pravdy: když položky po sazbách nesedí na rekapitulaci, exportuje se jeden řádek za každou sazbu.
- U dokumentu se zobrazí, co exportu brání (číslo, datum, celková částka, neurčitelná rekapitulace) a co je dobré vědět (neúplná adresa, nevyplněné IČO firmy…).

**ISDOC** odpovídá XSD `isdoc-invoice-6.0.2.xsd` (je v `tests/schemas/`, testy proti němu validují). Jde o nepodepsaný datový soubor pro import do účetnictví, ne o originální elektronický doklad dodavatele.

**Pohoda** (`receivedInvoice`, dataPack 2.0, ve výchozím stavu Windows-1250, UTF-8 volitelně v Nastavení firmy) se importuje přes *Soubor → Datová komunikace → XML import/export*. Sazby se mapují na úrovně Pohody podle DUZP:

| Období | základní (high) | snížená (low) | druhá snížená (third) |
|---|---|---|---|
| od 1. 1. 2024 | 21 % | 12 % | – |
| 2015–2023 | 21 % | 15 % | 10 % |
| 2013–2014 | 21 % | 15 % | – |

U zahraničního dodavatele jde vše bez DPH (členění a přenesení daňové povinnosti nastaví účetní). Schémata Stormware nejsou v repozitáři; pro validaci v testech je stáhne `scripts/fetch_pohoda_xsd.py` (pak `POHODA_XSD_DIR=… pytest`).

Mimo rozsah: dobropisy a zálohové faktury, přepočet cizí měny kurzem (doklad v EUR se exportuje v EUR s upozorněním).

## Monitoring (LangSmith, volitelné)

V `.env` nastavte `LANGSMITH_TRACING=true` a `LANGSMITH_API_KEY`. Pak:

- **Trasování vytěžení** – každý běh LLM (prompt, odpověď, latence, model) se zapíše do projektu `LANGSMITH_PROJECT` s metadaty `document_id`, `provider`, `model`.
- **Opravy člověka jako feedback** – při schválení se porovná původní výstup modelu (`llm_output.json`) se schválenou verzí a k běhu se odešle:
  - `field_accuracy` – podíl polí, která kontrolor nemusel měnit (0–1), s výčtem opravených polí,
  - `approved_without_changes` – zda šla faktura schválit beze změn,
  - `correction` – schválená data (referenční výstup pro tvorbu datasetů a evaluací).

  To umožňuje porovnávat přesnost modelů (např. `qwen2.5:3b` vs. `gpt-5.4-mini`; srovnání viz `scripts/benchmark_models.py`) na reálných fakturách. Běhy nesou v metadatech `schema_version`, protože od 1.1 se počítá s víc poli. `correction` od verze 1.1 obsahuje i názvy stran a čísla účtů.

**Ochrana dat:** LangSmith je cloudová služba. Proto se ve výchozím stavu trasují **jen OpenAI běhy** (data už do cloudu odcházejí). Lokální Ollama běhy se trasují jen s `LANGSMITH_TRACE_LOCAL=true`. `LANGSMITH_HIDE_CONTENT=true` posílá jen metriky bez obsahu faktur. Pro data v EU použijte `LANGSMITH_ENDPOINT=https://eu.api.smith.langchain.com`. UI u volby modelu zobrazí „+ LangSmith trace“, pokud se daný běh trasuje.

## Testy

```bash
.venv/bin/pytest
.venv/bin/python tests/make_sample_invoice.py   # vygeneruje ukázkovou fakturu do tests/fixtures/
```

## Formát exportu

```json
{
  "schema_version": "1.1",
  "document_id": "…uuid…",
  "source_filename": "faktura.pdf",
  "approved_at": "2025-03-05T10:12:00Z",
  "extraction": { "provider": "ollama", "model": "qwen2.5:3b" },
  "supplier_check": {
    "checked_at": "2025-03-05T10:11:58Z", "ares_found": true, "ares_name": "Ukázková Firma s.r.o.",
    "vat_payer": true, "unreliable_payer": false, "account_published": true
  },
  "invoice": {
    "supplier_name": "Ukázková Firma s.r.o.",
    "supplier_ico": "12345679",
    "supplier_dic": "CZ12345679",
    "supplier_address": "Vymyšlená 123, 110 00 Praha 1",
    "supplier_bank_account": "19-2000145399/0800",
    "supplier_iban": "CZ6508000000192000145399",
    "buyer_name": "Testovací Odběratel a.s.",
    "buyer_ico": "27082440",
    "buyer_dic": "CZ27082440",
    "invoice_number": "FV-2025-0042",
    "variable_symbol": "20250042",
    "issue_date": "2025-03-03",
    "taxable_supply_date": "2025-03-03",
    "due_date": "2025-03-17",
    "subtotal": "29000",
    "vat_rate": "21",
    "vat_amount": "6090",
    "total_amount": "35090",
    "currency": "CZK",
    "vat_breakdown": [{ "rate": "21", "base": "29000", "vat": "6090" }],
    "line_items": [
      { "name": "Licence software (roční)", "quantity": "1", "unit_price": "12000", "vat_rate": "21", "total": "12000" }
    ]
  }
}
```

`subtotal` / `vat_rate` / `vat_amount` jsou údaje ze souhrnu faktury (`vat_rate` jen při jediné sazbě). `vat_breakdown` je rekapitulace DPH po sazbách, vyplněná jen tehdy, když ji doklad má. `vat_rate` u položky je vyplněno jen tehdy, když ho uvádí přímo řádek faktury. `supplier_check` je stav registrů v okamžiku schválení (jen se zapnutým ověřením). Starší schválení mají `schema_version` 1.0 a nová pole v nich chybí. Částky jsou serializovány jako řetězce (přesná desetinná čísla, bez chyb plovoucí čárky), data ve formátu ISO 8601.

## Bezpečnost

- Lokálně server naslouchá pouze na `127.0.0.1`; na serveru jen za Caddy s HTTPS.
- Každé `/api` volání vyžaduje přihlášení a firma vidí jen své dokumenty (viz [Provoz pro klienty](#provoz-pro-klienty)). HTML stránky mají Content-Security-Policy (jen vlastní skripty).
- Lokální zpracování (Docling + Ollama) data nikam neposílá. Cloud vyžaduje klíč v `.env` a souhlas – při spuštění, nebo zaznamenaný u firmy.
- Dokumenty se ukládají do `data/` (práva `700`) pod náhodnými UUID, nikdy pod jménem od uživatele; složka není servírována staticky.
- Logy obsahují jen ID dokumentů a stavy, nikoli obsah faktur.
- Dokument lze kdykoli smazat (tlačítko „Smazat“ / `DELETE /api/documents/{id}`).
- Ověření dodavatele je ve výchozím stavu vypnuté. Zapnuté posílá do ARES a registru plátců DPH (státní služby) jen IČO a DIČ dodavatele; ty uvidí, na které subjekty se z vaší IP adresy dotazujete.

## Struktura

```
app/
  main.py           FastAPI – API endpointy a statické UI
  auth.py           přihlášení, relace, kontrola přístupu k /api, CSRF
  accounts.py       nastavení firmy a správa jejích uživatelů
  db.py             SQLite: firmy, uživatelé, relace, odkazy pro heslo
  config.py         nastavení (.env)
  schema.py         Pydantic modely (Invoice, export, schéma pro LLM), čísla účtů
  extraction.py     Docling – layout + OCR → Markdown, pozice slov, náhledy stránek
  layout.py         rozpoznané hodnoty na stránce a box, ze kterého je vyplněné každé pole
  llm.py            Ollama / OpenAI / Groq provider, úpravy výstupu modelu
  validation.py     business kontroly
  registry.py       ověření dodavatele v ARES a registru plátců DPH
  duplicates.py     možné duplicity
  summary.py        souhrn dokumentu pro seznam (v meta.json)
  jobs.py           fronta zpracování (jedno vlákno)
  accounting.py     účetní pohled pro exporty (rekapitulace, řádky, strany)
  export_isdoc.py   ISDOC 6.0.2
  export_pohoda.py  Pohoda XML (dataPack 2.0)
  exports.py        exporty jednoho i více dokumentů
  storage.py        lokální úložiště dokumentů
static/             UI (HTML/CSS/JS, bez build kroku), login.html
scripts/            manage.py (firmy a uživatelé), benchmark modelů, stažení schémat Pohody
tests/              unit a API testy, záznamy odpovědí registrů, XSD ISDOC
```
