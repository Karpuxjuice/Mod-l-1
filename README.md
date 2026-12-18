# Kış Kalkanı — Modül 1 (Temel Sistem, Veri & Arayüz)

Bitlis AKOM kriz yönetimi projesinin **Modül 1** katmanı; yerleşim ve yol verilerinin SQLite veritabanına aktarılmasını, API üzerinden sorgulanmasını, yol durumlarının güncellenip denetim günlüğüne (`yol_durum_gecmisi`) yazılmasını ve Leaflet harita panelini kapsar.

## Kapsam ve Bileşenler

* **Veri Dosyaları:**
  * `yerlesimler.json`: Merkezler (`merkezler`) ve köyler (`koyler`) — koordinat, ilçe, rakım, hastane ve nüfus bilgileri.
  * `yollar.json`: Yol ağı (`id`, `baslangic`, `bitis`, `uzunluk_km`, `tip`, `en_yuksek_rakim_m`, `hava_bolgesi`, `durum`).
  * `S1_kapatma_listesi.json`: Operasyonel kapatma/sıfırlama akışlarında kullanılan referans liste.
* **Veritabanı (`kis_kalkani.db`):**
  * `yerlesimler`, `yollar` ve `yol_durum_gecmisi` tabloları.
  * `init_db_and_seed()` ile tablo oluşturma ve ilk yükleme.
* **Uygulama (`app.py`):**
  * `GET /`: Koyu/açık tema destekli Leaflet operasyon paneli.
  * `GET /api/yerlesimler`: `ilce`, `sort_by` (`ad`, `rakim_m`, `nufus`, `ilce`) ve `order` (`asc`, `desc`) filtre/sıralama.
  * `GET /api/yerlesimler/{yerlesim_id}`: Yerleşim detayı, bağlı yollar ve komşu yerleşimler (`404` kontrolü).
  * `GET /api/yollar`: `durum`, `tip` ve `hava_bolgesi` filtreleri (`400` geçersiz durum kontrolü).
  * `PATCH /api/yollar/{yol_id}/durum`: Durum güncelleme ve `yol_durum_gecmisi` kaydı (`400` / `404` kontrolleri).
  * `GET /api/gecmis`: Değişiklik geçmişi listesi (isteğe bağlı `yol_id` filtresi).
  * `POST /api/operasyon/s1-sifirla`: Yol durumlarını `yollar.json` değerlerine döndürme.

## Kurulum ve Çalıştırma

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
uvicorn app:app --reload --port 8002
```

Panel adresi: `http://127.0.0.1:8002`

## Hızlı Doğrulama

```bash
python -m py_compile app.py
python -c "import json; json.load(open('yollar.json', encoding='utf-8')); json.load(open('yerlesimler.json', encoding='utf-8')); print('JSON OK')"
```

## Bilinen Sınırlar ve Notlar

* **Doğrulama bağımlılığı:** `app.py` başlangıcında `cekirdek.validation` içe aktarılır; yerel çalıştırmada `cekirdek/validation.py` dosyasının mevcut olduğundan emin olun.
* **Harita altlığı:** Canlı yol geometrisi için OSRM çağrısı başarısız olursa panel otomatik olarak düz çizgi fallback kullanır.
* **Ortam değişkeni:** `KIS_KALKANI_DB` verilmezse veritabanı proje kökünde `kis_kalkani.db` olarak açılır.