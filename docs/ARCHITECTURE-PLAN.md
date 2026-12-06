# MAE Agent – Mimari Yeniden Yapılandırma Planı

Durum: **Aşama 0–6 ve port'lar tamamlandı; katman kuralları ve döngüsüzlük istisnasız sağlanıyor. Açık: Windows derleme denemesi** · Branch: `architecture-plan` · Başlangıç: `origin/main` @ `77d9994`

Bu belge, kodun davranışını değiştirmeden klasör yapısını ve bağımlılıkları düzene sokma planıdır.
Her aşama ayrı bir PR'dır, her adımdan sonra tüm testler yeşil kalır.

---

## 1. Mevcut durum (özet)

- Backend: `app/` altında düz 90 modül (~33.500 satır), sadece `routes/` ayrı.
- Döngüsel bağımlılıklar (fonksiyon içi ve `from . import x` dahil; `tests/test_architecture.py`):
  - **11'li altyapı kümesi:** `diagnostics`, `live_activity`, `copilot_adapter`, `copilot_models`,
    `model_transport`, `system_proxy`, `connection_trace`, `structured_tasks`, `work_pool`,
    `retrieval`, `processing_issues`. Kök neden: `diagnostics` → `live_activity` → `copilot_adapter`
    → `diagnostics`.
  - **9'lu pipeline kümesi:** `evidence_pipeline`, `catalogue_comparison`, `claim_pipeline`,
    `criterion_evidence`, `document_structure`, `offer_parts`, `conditions`, `comparison_resolution`,
    `positive_safety`.
  - **8'li masaüstü kümesi:** `desktop`, `desktop_runtime`, `main`, `routes.analysis`,
    `routes.connection`, `connection_test`, `job_diagnosis`, `provider_probe`.
  - `documents ↔ pdf_assets`
- 32 modülde döngüleri gizleyen fonksiyon içi import var. Alt aşamalar `evidence_pipeline` içindeki
  private yardımcıları (`_validate_packet`, `_check_pause`, `_record_coverage`, `supplier_documents`)
  geri import ediyor.
- Çok büyük modüller: `diagnostic_errors` (1793), `diagnostics` (1706), `structured_tasks` (1485),
  `evidence_pipeline` (1440).
- Ters yönlü bağımlılıklar: `copilot_adapter → prompts, store`; `diagnostic_capture → desktop_settings`;
  `job_diagnosis → desktop`.
- 11 modül `copilot_adapter`'ı doğrudan import ediyor; testler model çağrılarını
  `monkeypatch.setattr("app.engine…")` string'leriyle sahteliyor (23 dosya).
- Kök dizinde Python ve TypeScript karışık (`app/`, `src/`, `index.html`, `tsconfig.json`, `public/`).
  `config/` hem çalışma zamanı kaynaklarını hem build lock dosyalarını tutuyor.
- Testler: 104 dosya tek düz klasörde.

## 2. Alınan kararlar

| # | Karar | Gerekçe |
|---|---|---|
| K1 | **Hibrit mimari:** katmanlı yapı + gerçek sınırlarda ports & adapters (hafif hexagonal) | Tam hexagonal, LLM orkestrasyonu ve doğrudan persist edilen Pydantic modelleri yüzünden yapay soyutlama üretir |
| K2 | Python paketinin adı **`app`** olarak kalır | PyInstaller spec, `diagnostic_errors` içindeki modül kontrolleri ve testler bu ada bağlı |
| K3 | Frontend **`frontend/`** altına taşınır, feature klasörlerine bölünür | Kökteki Python/TS karışıklığını giderir |
| K4 | Önce Aşama 0–5, büyük modüllerin bölünmesi (Aşama 6) en sona | Risk sırası |
| K5 | Katman kuralları, yeni bağımlılık eklemeden **pytest içindeki bir AST testi** ile denetlenir | Proje kilitli/az bağımlılıkla derleniyor; `import-linter` gerekirse sonra eklenir |
| K6 | Tüm taşımalar `git mv` ile, her paket ayrı commit | Dosya geçmişi korunur, gözden geçirme kolaylaşır |

## 3. Hedef mimari

### 3.1 Katmanlar ve izin verilen import yönü

```
adapters/inbound  (api, desktop)            ← giriş noktaları
main.py           (composition root)        ← adapter'ları port'lara bağlar
application       (workflow, analysis, evaluation, chat, ports)
domain            (saf kurallar ve modeller, I/O yok)
infrastructure    (core yardımcılar + diagnostics, her katman kullanabilir)

adapters/outbound (copilot, persistence, documents, reporting) → sadece domain + infrastructure + ports'u görür
```

Kurallar:

1. `domain` hiçbir üst katmanı import edemez.
2. `application`, `adapters` klasörünü import edemez; dış dünyaya sadece `application/ports.py` üzerinden erişir.
3. `adapters/outbound`, `application` iç modüllerini (ports hariç) import edemez.
4. `infrastructure` yalnızca kendi içini ve standart/üçüncü parti kütüphaneleri import eder.
5. Yeni döngüsel bağımlılık eklenemez (mevcutlar listede, sayı sadece azalabilir).

### 3.2 Port'lar

| Port | İlk adapter | Ne zaman |
|---|---|---|
| `ModelProvider` | `adapters/outbound/copilot` | Aşama 1 (en büyük kazanç) |
| `ProjectRepository` | `adapters/outbound/persistence` (SQLite) | Aşama 2 |
| `DocumentReader` | `adapters/outbound/documents` | İhtiyaç olunca (ör. PaddleOCR) |
| `ReportWriter` | `adapters/outbound/reporting` | İhtiyaç olunca |

Diagnostics port **değildir**; paylaşılan altyapı olarak kalır.

### 3.3 Klasör yapısı

```
MAE-Angebotsvergleich/
├── app/
│   ├── main.py                     # composition root + FastAPI middleware
│   ├── domain/
│   ├── application/
│   │   ├── ports.py
│   │   ├── workflow/
│   │   ├── analysis/
│   │   │   ├── prompts/
│   │   │   ├── tasks/
│   │   │   └── pipeline/           # + common.py (ortak yardımcılar)
│   │   ├── ingestion/
│   │   ├── evaluation/
│   │   └── chat/
│   ├── adapters/
│   │   ├── inbound/
│   │   │   ├── api/
│   │   │   └── desktop/
│   │   └── outbound/
│   │       ├── copilot/
│   │       ├── persistence/
│   │       ├── documents/
│   │       └── reporting/
│   ├── infrastructure/
│   │   └── diagnostics/
│   └── support/                    # job_diagnosis, provider_probe (en üst katman)
├── frontend/
│   ├── index.html
│   ├── tsconfig.json
│   ├── public/
│   └── src/
│       ├── main.tsx, App.tsx
│       ├── api/                    # api.ts + ortak API tipleri
│       ├── features/               # matrix/ decision/ documents/ chat/ connection/ workflow/
│       ├── shared/                 # ortak bileşenler, hooks, oturum durumu
│       └── styles/
├── web/                            # build çıktısı, commit'li kalır (exe Node'suz derlenir)
├── resources/                      # standard-matrix.json, evaluation-template/
├── packaging/                      # + build-windows.ps1, desktop_entry.py, *.lock.json
├── scripts/{build,dev,eval}/
├── tests/                          # app/ yapısını yansıtır
└── docs/
```

### 3.4 Modül eşleme tablosu (Aşama 2'de uygulandı)

| Hedef | Modüller |
|---|---|
| `infrastructure/` | `paths`, `release`, `budgeting`, `work_pool`, `response_validation`, `validation_feedback`, `quote_match` |
| `infrastructure/diagnostics/` | `diagnostics`, `diagnostic_errors`, `diagnostic_runtime`, `diagnostic_storage`, `diagnostic_summary`, `diagnostic_transport`, `diagnostic_capture` |
| `domain/` | `models`, `evidence_models`, `matrix_models`, `matrix_validation`, `decision`, `scoring_defaults`, `requirement_order`, `assessment_validation`, `model_policy`, `processing_issues`, `project_view` |
| `application/workflow/` | `engine`, `project_changes`, `demo` |
| `application/analysis/` | `retrieval`, `processing_issues` |
| `application/analysis/prompts/` | `prompt_registry`, `prompts` (eski, K-açık-1) |
| `application/analysis/tasks/` | `structured_tasks`, `comparison_sessions`, `live_activity` |
| `application/analysis/pipeline/` | `evidence_pipeline`, `claim_pipeline`, `catalogue_comparison`, `criterion_evidence`, `criterion_mapping`, `comparison_resolution`, `conditions`, `positive_safety`, `requirement_deduplication`, `document_structure`, `offer_parts`, `pipeline_stages`, *yeni* `common` |
| `application/ingestion/` | `preprocessing`, `vision_reader` |
| `application/evaluation/` | `scoring`, `scoring_payload` |
| `application/chat/` | `chat`, `chat_context`, `chat_changes` |
| `adapters/inbound/api/` | `routes/*`, `desktop_bridge`, `project_view` |
| `adapters/inbound/desktop/` | `desktop`, `desktop_runtime`, `desktop_browser`, `desktop_settings`, `desktop_ui`, `desktop_diagnostics`, `frontend_assets` |
| `adapters/outbound/copilot/` | `copilot_adapter`, `copilot_models`, `model_transport`, `system_proxy`, `connection_test`, `connection_trace` |
| `adapters/outbound/persistence/` | `store`, `chat_store`, `matrix_standard`, `portable_run` |
| `adapters/outbound/documents/` | `documents`, `word_reader`, `pdf_assets`, `extractor_adapter`, `matrix_import` |
| `adapters/outbound/reporting/` | `exports`, `matrix_export`, `evaluation_export`, `report_contract` |
| `support/` | `job_diagnosis`, `provider_probe` |

## 4. Değişmezler (her aşamada kontrol edilir)

1. **Veri klasörü yeri değişmez.** `paths.resource_root()` şu an `parents[1]` kullanıyor; dosya taşınınca
   yeniden hesaplanmalı. Aynı mantık `diagnostic_runtime` ve `frontend_assets` içinde de tekrar ediyor →
   tek yerde toplanacak.
2. **Prompt metinleri ve sürüm sabitleri birebir aynı kalır** (`PROMPT_VERSION = "mea-v2"`,
   `SYSTEM_POLICY_VERSION`, `PROMPTS`). Hash'leri önbellekteki işleri bağlar.
3. `diagnostic_errors` içinde sabit modül adları var, taşımayla birlikte güncellenmeli:
   - `_validation_schema`: `app.evidence_models`, `app.scoring`, `app.vision_reader`
   - **`_TRUSTED_MODULES` (gizlilik izin listesi):** buradaki modüllerin hata mesajları ve stack
     frame'leri (dosya/fonksiyon adı) teşhis çıktısında görünür, diğerleri `external`/`redacted`
     olur. Listedeki bir modül taşınır ya da bir sınıf/fonksiyon listedeki modülden dışarı
     çıkarılırsa teşhis çıktısı değişir. Aşama 2'de her taşımada bu liste birebir güncellenir.
4. Eski isim uyumluluğu korunur: `MEA_DATA_DIR`, eski `MEA-Agent` profil klasörü.
5. PyInstaller spec (`packaging/MAE-Agent.spec`): `web`, `public`, `config` yolları ve `app._release`.
6. Frontend build: `scripts/build_frontend.py` `src/main.tsx` yolunu ve lock dosyalarını kullanıyor;
   `web/` manifest hash'leri yeniden üretilmeli.
7. Davranış değişmez: aşama sonunda test sayısı ve sonuçları başlangıçla aynı.
8. String içine gömülü kod da güncellenir (ör. `subprocess` ile çalıştırılan test programları:
   `from app import diagnostics`).
9. `scripts/build_frontend.py` değişirse arayüz paketi yeniden derlenmeli; aksi halde
   `frontend_assets` "yeniden derle" hatası verir.

## 5. Aşamalar

### Aşama 0 – Hazırlık
- [x] Plan belgesi (bu dosya)
- [x] Commit edilmemiş iş kendi branch'ine alındı: `analysis-profile` (`main` üzerinde 2 commit:
      textless Word öğeleri + analiz profili script'i)
- [x] Referans durum (macOS, `.venv`, 2026-12-06): **1404 geçti, 9 kaldı, 8 atlandı**;
      `ruff check` ve `ruff format --check` temiz. 9 hata ortamdan kaynaklı, kodla ilgisiz:
      - `.venv` içinde `github-copilot-sdk` **1.0.35** kurulu, `uv.lock` **1.0.13** kilitliyor
        (`test_diagnostic_cancellation` ×3, `test_model_transport` ×4, `test_diagnostics` ×1)
      - `test_connection_trace::test_px_is_recognised…` Windows yolu bekliyor, macOS'ta kalıyor
      - Bu makinede `uv` yok; `uv sync --frozen --group dev` ile ortam kilide çekilince tekrar ölçülecek
- [x] Mimari testi (`tests/test_architecture.py`): mevcut 4 döngü izin listesinde; yeni döngü
      ve listede değişen döngü testi kırar (liste sadece küçülebilir)

### Aşama 1 – Döngüleri yerinde kır (dosya taşımadan)
- [x] 9'lu pipeline döngüsü kırıldı: `evidence_pipeline` ortak yardımcıları iki yeni modüle taşındı
      (Aşama 2'de `pipeline/` altına):
      - `pipeline_common.py`: `supplier_documents`, `check_pause`, `requirement_facts`,
        `record_coverage`, `validate_packet` (hiçbir aşamayı import etmez)
      - `source_extraction.py`: `bundle_source_task`, `extract_bundle`, `as_bundles`,
        `note_partial_failures`, alıntı doğrulama/düzeltme
      - `offer_projection` → `offer_parts.py`
      - Taşınan 19 tanımın AST'si orijinaliyle aynı (sadece isimler değişti)
- [x] Kanıt doğrulama (`verified_evidence`, `validate_assessment`) `prompts.py`'den yeni
      `assessment_validation.py`'ye taşındı
- [x] Hiç çağrılmayan `CopilotEvaluator` ve `parse_assessment` silindi; `copilot_adapter` artık
      `prompts` import etmiyor
- [x] `ModelProvider` portu (Aşama 2'den sonra yapıldı):
      - MAE'nin kendi bütçe/zaman aşımı kuralları (`positive`, `session_options`, `task_timeout`,
        `output_budget`, `resolve_budgets`) → `app/domain/model_policy.py`
      - `app/application/ports.py`: `ModelProvider` protokolü, mevcut oturum biçimi için
        `ModelClient`/`ModelSession` tipleri, `use_model_provider()`/`model_provider()`
      - `app/adapters/outbound/copilot/provider.py`: `CopilotModelProvider`; adapter modüllerini
        metot içinde yükler, böylece bağlamak `store.DATA_DIR`'ı erken sabitlemez
      - `app/bootstrap.py`: `wire()`; `app.main`, `desktop.main()`, `conftest` ve
        `scripts/evaluate_mapping.py` çağırıyor. Bir test, giriş noktalarının bağladığını denetliyor
      - Uygulama katmanı artık hiçbir Copilot modülünü import etmiyor. Oturum çağrıları
        (`create_session` → `send_and_wait`) ve teşhis işlem adları aynen kaldı
- [x] `DocumentReader` portu:
      - Saklanan Word blok meta verisini okuyan saf fonksiyonlar (`format_fields`, `word_blocks`,
        `word_blocks_for_span`, `WORD_IMPORT_VERSION`) → `app/domain/word_blocks.py`; sürüm değişmedi
      - PDF yakalamanın tamlık/uyarı kuralları → `app/domain/pdf_extraction.py`
      - `DocumentReader` (orijinal Word'ü yeniden okuma, Word resimleri, PDF sayfası çizme, extractor,
        `data_root`) → `app/adapters/outbound/documents/reader.py` (`FileDocumentReader`, tembel yükleme)
- [x] `ProjectRepository` gereksiz çıktı: uygulamanın `store`'dan aldığı tek şey `DATA_DIR` yoluydu
      (artık `DocumentReader.data_root()`); store nesnesi zaten dışarıdan veriliyor
      (`Engine(store)`, `StructuredTaskRunner(project, client, store)`)
- [ ] Bilerek bırakılan: adapter'lar kendi içinde `store.DATA_DIR`'ı import anında okumaya devam ediyor
      (`copilot_adapter`, `pdf_assets`, `extractor_adapter`, `connection_trace`). Exe'deki profil sırası
      buna dayanıyor; değiştirmek ayrı bir karar
- [x] 8'li masaüstü döngüsü kırıldı:
      - Yeni `probe_deadline.py`: `STARTUP_SECONDS`, `CLEANUP_SECONDS`, `ProbeFailure`, `deadline`;
        API yolundaki `connection_test` artık destek aracı `provider_probe`'a bağlı değil
      - `prepare` ve `drop_foreign_github_environment` → `desktop_runtime.py`; destek araçları
        artık `desktop`'u geri import etmiyor
- [x] `diagnostic_capture` → `desktop_settings` bağımlılığı kaldırıldı: DPAPI şifrelemesi (`protect`)
      → yeni `dpapi.py`; teşhis katmanı artık masaüstü katmanına bağlı değil
- [x] 11'li altyapı döngüsü kırıldı:
      - `diagnostics` artık `live_activity`'yi import etmiyor; `live_activity` kendini
        `diagnostics.set_live_view(active, observe)` ile kaydediyor (dependency inversion)
      - Paylaşılan TLS bağlamı `model_transport._tls_context` → `system_proxy.tls_context`
      - Kalan: `live_activity ↔ structured_tasks` (hata sınıfları). Sınıfları taşımak
        `_TRUSTED_MODULES` yüzünden teşhis çıktısını değiştirir; Aşama 6'da `structured_tasks`
        bölünürken çözülecek
- [x] `documents ↔ pdf_assets` döngüsü kırıldı: `MAX_FILE_BYTES` ve `clean_name` →
      yeni `document_files.py`. `documents → pdf_assets` fonksiyon içi import'u bilerek kaldı
      (`store.DATA_DIR` profil hazırlanmadan okunmamalı)
- [ ] Mimari testindeki izin listesi küçülür

### Aşama 2 – Backend'i alt paketlere taşı
- [x] Hazırlık: depo kökü artık modülün paket derinliğinden bulunuyor (`paths`, `diagnostic_runtime`,
      `frontend_assets`); `app/` içinde tüm import'lar mutlak (`app.…`)
- [x] Sırayla taşındı (her biri ayrı commit, `git mv` ile): `infrastructure` → `domain` →
      `adapters/outbound` → `application` → `adapters/inbound` → `support`. `app/` kökünde sadece
      `main.py` kaldı; `app/_release.py` (Windows build'in yazdığı) yerinde kalıyor
- [x] İmport'lar, test patch string'leri, string içine gömülü kod, `_TRUSTED_MODULES`,
      `_validation_schema`, teşhis kaynak etiketleri, `desktop_entry.py` ve README komutları güncellendi
- [x] Frontend paketi yeniden derlendi: `scripts/build_frontend.py` paket kaynak özetine dahil ve
      içindeki bir import satırı değişti. JavaScript, lisans yorumundaki kendi dosya adı dışında birebir aynı
- [x] Kontroller: 53 API route'u aynı; sunucu açılıyor, `/api/health` ve arayüz çalışıyor; testler
      başlangıçla aynı (9 ortam kaynaklı hata dışında hepsi geçiyor)
- [x] Mimari testi genişledi:
      - katman kuralları (bölüm 3.1); bugünkü 23 ihlal bilinen listede, liste sadece küçülebilir
      - `app`, `tests`, `scripts` ve `desktop_entry.py`'deki her `app` import'u (fonksiyon içi dahil) çözülmeli
      - koddaki string'lerde geçen her `app.…` modül adı (ör. `_TRUSTED_MODULES`) gerçekten var olmalı

Katman ihlalleri: başta 23 → `ModelProvider` portundan sonra 11 → yanlış yerleşimlerden sonra 8 →
`DocumentReader` portundan sonra **0**. Mimari testi artık istisna listesi tutmuyor; her ihlal testi kırar.
- Düzeltilen 3 yanlış yerleşim:
  - `fingerprint` (kararlı JSON hash'i) `retrieval`'dan `app/infrastructure/fingerprint.py`'ye; hash aynı
  - `processing_issues` ve `project_view` → `app/domain` (ikisi de sadece domain'e bağlı; böylece hem API
    hem Excel export'u aynı okuma görünümünü kullanabiliyor)
  - `connection_test` → `app/support` (`provider_probe` gibi sentetik bir teşhis aracı)

### Aşama 3 – Testleri yeni yapıya göre düzenle
- [x] `tests/` alt klasörleri `app/` yapısını yansıtıyor (`domain`, `infrastructure/diagnostics`,
      `application/{workflow,analysis/{pipeline,tasks},ingestion,evaluation,chat}`,
      `adapters/{inbound/{api,desktop},outbound/{copilot,persistence,documents,reporting}}`, `support`);
      script testleri `tooling/` altında. `test_architecture.py` ve `conftest.py` kökte, `fixtures/` yerinde
- [x] `tests` artık bir Python paketi: testler arası import'lar mutlak (`from tests.application… import`),
      aynı adlı dosyalar çakışmaz; depo kökü `tests.ROOT`
- [x] `test_imports.py` → `test_document_import.py`
- [x] Toplanan 1425 testin listesi taşımadan öncekiyle birebir aynı

### Aşama 4 – Frontend
- [x] `src/`, `public/`, `index.html`, `tsconfig.json` → `frontend/` (4a)
      - `build_frontend`, `check_frontend`, `test_frontend`, `frontend_assets`, `build_windows`, spec
        ve `.gitattributes` yeni yolları kullanıyor; tarayıcı testleri artık alt klasörleri de buluyor
      - Çalışma zamanı (`/favicon.svg`, pencere ikonu) artık `web/`'den okuyor: dosyalar `public/` ile
        birebir aynıydı. Exe paketi `public/`'i artık taşımıyor; çalışma zamanı frontend kaynağına bağlı değil
      - `web/` yeniden derlendi: JavaScript kendi dosya adı dışında birebir aynı, CSS değişmedi
      - TypeScript 121 dosya, 55 tarayıcı testi, Python testleri: başlangıçla aynı
- [x] Feature klasörleri (4b): `api/` (istemci + ortak tipler), `shared/` (oturum durumu, model
      seçenekleri, gereksinim sırası) + `shared/components`, `shared/hooks`, `features/{workflow,matrix,
      decision,documents,chat,connection}`. Testler ilgili kodun yanında. Kökte sadece `main.tsx`
      (build girişi), `App.tsx`, stiller, test harness ve `App` testi kaldı
      - Aynı klasöre düşen `liveActivity.ts` ve `LiveActivity.tsx` büyük/küçük harf duyarsız dosya
        sistemlerinde (macOS, Windows) çakışıyordu: mantık modülü `liveActivityFeed.ts` oldu
      - `matrixLogic.test.mjs` de taşındı (`.mjs` uzantılı tek test)
- [x] `web/` yeniden derlendi: JavaScript ve CSS öncekiyle birebir aynı (sadece dosya adı değişti).
      TypeScript 121 dosya, 55 tarayıcı testi ve Python testleri başlangıçla aynı

### Aşama 5 – Kök dizin temizliği
- [x] `config/` ayrıldı (44 dosya içerik değişmeden): `standard-matrix.json` ve `evaluation-template/`
      → `resources/` (exe de artık `resources/` altında taşıyor); frontend lock'ları → `frontend/build.lock.json`,
      `frontend/check.lock.json`; Windows lock'u → `packaging/windows-build.lock.json`.
      *Plandan sapma:* frontend lock'ları `packaging/` yerine hizmet ettikleri kodun yanına kondu
- [x] `desktop_entry.py` → `packaging/` (sadece PyInstaller kullanıyor)
- [ ] *Bilerek yapılmadı:* `build-windows.ps1` kökte kaldı. README'nin Windows kullanıcılarına
      gösterdiği giriş noktası; taşımak `$PSScriptRoot` mantığını değiştirmeyi gerektiriyor ve bu
      makinede PowerShell yok, test edilemezdi
- [ ] *Bilerek yapılmadı:* `scripts/` gruplanmadı. 9 dosya, adları işlevini söylüyor; iç içe klasörler
      README/CI komutlarını uzatır ve `build_frontend.py` paket özetinde olduğu için paketi yeniden derletir
- [x] `README.md` "Aufbau" yeniden yazıldı; kalıcı mimari belgesi `docs/ARCHITECTURE.md` (Almanca, README gibi)
- [x] Sürüm tek yerde: `app/infrastructure/release.APP_VERSION`; test `pyproject.toml` ile karşılaştırıyor
      (exe `pyproject.toml` taşımadığı için çalışma anında oradan okunamıyor)

### Aşama 6 – Büyük modülleri böl
Kural: güvenilen bir modülden (`_TRUSTED_MODULES`) kod alan her yeni modül listeye eklendi; taşınan her
tanımın AST'si orijinaliyle karşılaştırıldı (hepsi aynı).

- [x] `structured_tasks` 1488 → 1034 satır
      - `tasks/task_failures.py`: görev hata sınıfları ve sağlayıcı hata sınıflandırması. **Son import
        döngüsü (`live_activity ↔ structured_tasks`) böylece kalktı**; mimari testi artık hiçbir döngüye izin vermiyor
      - `tasks/task_prompts.py`: `TaskBudget`, prompt/şema, `job_key`, `TASK_VERSION`
      - Kalan ~800 satır `StructuredTaskRunner` sınıfı; bir sınıfı bölmek taşıma değil yeniden tasarım olur
- [x] `evidence_pipeline` 1145 → 407 satır (sadece koordinatör)
      - `pipeline/reference_pass.py`, `pipeline/comparison_pass.py`
      - Modüller arası çağrılan altı yardımcı public oldu; hiç çağrılmayan `_offer_pass` silindi
- [x] `diagnostic_errors` 1800 → 1509 satır: `diagnostics/validation_details.py` (yanıt doğrulama
      ayrıntıları, kendi içinde kapalı bir blok)
- [ ] *Bilerek yapılmadı:* `diagnostics.py` (1734). `RunDiagnostics` ve `Operation` modül seviyesindeki
      paylaşılan durumu (context variable'lar, `_active_paths`, `_issues`) okuyup yazıyor; bölmek durumu
      taşımayı ya da modüller arası paylaşmayı gerektirir, bu gizlilik açısından kritik katmanda yeniden
      tasarım demek. Ayrılabilecek tek parça (ağ anlık görüntüsü, 66 satır) testlerin yamaladığı yeri değiştirir
- [ ] *Bilerek yapılmadı:* `diagnostic_errors`'ın kalanı: veri tabloları ve temizleme fonksiyonları ~20 özel
      adla birbirine bağlı; ayırmak bunları modüller arası public yapmayı gerektirir
- İki test bir politika değişikliğini `structured_tasks`'ı yamalayarak taklit ediyordu; değer artık
  `task_prompts`'ta okunduğu için orayı yamalıyorlar. Bir test `split_bundle`'ı artık `comparison_pass`'ta yamalıyor

## 6. Açık sorular

- **K-açık-1:** `prompts.py` artık sadece eski projeler için prompt görünümünü (`SYSTEM_PROMPT`,
  `build_prompt`, `routes/analysis` içinde `version: "mea-v1"`) tutuyor. Evidence pipeline'dan önceki
  projeler hâlâ destekleniyor mu? Desteklenmiyorsa bu modül de kaldırılabilir. Ekiple teyit edilecek.
- **K-açık-2:** Bu belgenin ve kalıcı mimari belgesinin dili (README Almanca).
