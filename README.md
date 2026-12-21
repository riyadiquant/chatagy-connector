<p align="center">
  <img src="assets/banner.png" alt="ChatAGY Connector: Server & Jembatan MCP Portabel Windows dengan Kunci Domain Permanen" width="100%">
</p>

<p align="center">
  <a href="https://github.com/riyadiquant/chatagy-connector/releases/latest">
    <img src="https://img.shields.io/github/v/release/riyadiquant/chatagy-connector?style=flat-square&color=0F6B66&label=release" alt="Release">
  </a>
  <img src="https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-183D3B?style=flat-square" alt="Platform">
  <img src="https://img.shields.io/badge/protocol-MCP%20%2B%20OAuth%202.1-183D3B?style=flat-square" alt="Protocol">
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/license-MIT-49BEB5?style=flat-square" alt="MIT License">
  </a>
</p>

**ChatAGY Connector** adalah aplikasi desktop portabel Windows yang menjalankan server **Model Context Protocol (MCP)** lokal dan mempublikasikannya melalui endpoint **HTTPS permanen**. Aplikasi ini berfokus pada satu hal: menjaga alamat subdomain dan domain konektor tetap terkunci di antara setiap restart, sehingga klien MCP (seperti Custom Connectors di Gemini) cukup dihubungkan sekali saja.

Tidak ada fitur chat di dalam aplikasi ini. Seluruh antarmuka difokuskan pada manajemen server MCP, penguncian domain, kredensial OAuth, koordinasi Swarm Worker berjeda, ruang kerja (workspace), dan log aktivitas.

## Masalah yang Diselesaikan

Tunnel sementara (seperti `trycloudflare.com`) menerbitkan URL acak baru setiap kali proses dijalankan ulang. Akibatnya, konektor MCP yang sudah didaftarkan di Gemini atau klien lain langsung putus dan harus ditambahkan ulang bersama otorisasi OAuth.

ChatAGY Connector menolak jalur tunnel sementara dan menyimpan alamat aktif ke berkas `data\domain.lock.json`. Saat server dijalankan kembali, alamat aktif dicocokkan dengan kunci tersebut dan aplikasi memberi peringatan bila terdeteksi perubahan.

## Arsitektur Singkat

```mermaid
flowchart LR
    Client["Klien MCP (Gemini / lainnya)"] -->|"HTTPS + OAuth 2.1"| Tunnel["Tunnel Permanen (Tailscale Funnel / Cloudflare / Proxy)"]
    Tunnel -->|"http://127.0.0.1:8792"| Server["ChatAGY Connector (MCP Server + Uvicorn)"]
    Server -->|"Terkunci ke"| Lock["data/domain.lock.json"]
    Server -->|"Akses dibatasi"| WS["Workspace Lokal (Sandbox / Full PC)"]
    Server -->|"Token tersimpan"| OAuth["data/server/oauth.json"]
```

## Fitur Utama

- **Custom Subdomain & Domain Lock:** ubah hostname perangkat Tailscale (`tailscale set --hostname=<nama>`) sesuai pola `^[a-z0-9][a-z0-9-]{1,38}[a-z0-9]$`, lalu kunci alamat HTTPS permanen di `data\domain.lock.json`.
- **Deteksi Perubahan Domain:** bila URL aktif bergeser dari domain yang terkunci, antarmuka menampilkan peringatan beserta tombol pemulihan subdomain atau pembukaan kunci secara eksplisit.
- **Tiga Jalur HTTPS Permanen:** mendukung Tailscale Funnel, Cloudflare Named Tunnel (menyertakan `vendor\cloudflared.exe` pada arsip rilis), dan URL HTTPS kustom dari reverse proxy atau VPS sendiri.
- **OAuth 2.1 Persisten:** mendukung Dynamic Client Registration dengan perlindungan passphrase, Access Token 30 hari, Refresh Token 365 hari, serta pembatasan gagal login (maksimal 10 percobaan per 15 menit).
- **Mode Akses Sandbox & Full PC:** membatasi path ke satu folder workspace dalam mode `sandbox`, atau memberikan akses seperti user Windows dengan proteksi folder sensitif pada mode `full`.
- **Berjalan Mandiri & Ringan:** port default `8792` dengan single-instance mutex (`Local\ChatAGYConnectorMutex`), minimasi ke system tray, serta dua tema antarmuka (Terang dan Gelap).
- **Swarm Worker Berjeda (Opsional):** tombol **Buka Gemini** langsung tersedia di halaman utama **Status & Domain**. Koordinator di Gemini Web membagi tugas melalui `swarm_dispatch`, lalu aplikasi mengirimkannya satu per satu ke tab worker dengan jeda yang dapat diatur (`3` sampai `180` detik, default `12` detik), auto-switch akun Google mengikuti tab Koordinator, dan opsi centang **Otomatis klik "Selalu izinkan" di Gemini** (default mati) khusus jendela Chrome ChatAGY.
- **Log Aktivitas Real-Time:** mencatat panggilan tool MCP dan permintaan HTTP di panel Aktivitas & Log maupun berkas `data\logs\app.log`.

## Perbandingan Jalur Domain Permanen

| Jalur | Biaya | Format Alamat | Kebutuhan |
| --- | --- | --- | --- |
| **Tailscale Funnel** | Gratis | `https://<subdomain>.<tailnet>.ts.net` | Aplikasi Tailscale dan persetujuan Funnel satu kali melalui browser |
| **Cloudflare Named Tunnel** | Gratis (butuh domain) | `https://mcp.domainanda.com` | Domain di Cloudflare Zero Trust dan Tunnel Token |
| **URL HTTPS Kustom** | Sesuai VPS/proxy | `https://mcp.domainanda.com` | Reverse proxy yang meneruskan trafik ke `http://127.0.0.1:<port>` |

## Panduan Cepat

### 1. Unduh dan Jalankan
1. Unduh `ChatAGY-Connector-Windows-Portable.zip` dari halaman [Releases](https://github.com/riyadiquant/chatagy-connector/releases/latest).
2. Ekstrak seluruh isi arsip ke folder pilihan Anda.
3. Jalankan `ChatAGY-Connector\ChatAGYConnector.exe`. Aplikasi membutuhkan Microsoft Edge WebView2 Runtime (umumnya sudah terpasang di Windows 10/11).

### 2. Atur dan Kunci Domain Permanen
1. Buka tab **Status & Domain**.
2. Pilih **Jalur Domain HTTPS Permanen**:
   - **Tailscale Funnel:** isi **Custom Subdomain Tailscale** (kosong secara default, isi sesuai pilihan Anda), lalu klik **Terapkan & Kunci**. Bila Tailscale meminta persetujuan Funnel pertama kali, klik tombol **Setujui Funnel di Browser**.
   - **Cloudflare Named Tunnel:** arahkan Public Hostname tunnel Cloudflare Zero Trust ke `http://127.0.0.1:8792` (sesuaikan jika port diubah di **Pengaturan**), tempel domain dan token tunnel, lalu klik **Simpan Domain Cloudflare**.
   - **URL HTTPS Permanen Kustom:** masukkan URL publik reverse proxy atau VPS, lalu klik **Simpan Domain**.
3. Klik **Nyalakan Server MCP**. Domain aktif otomatis tersimpan dan terkunci di `data\domain.lock.json`.

### 3. Hubungkan Klien MCP (Contoh: Gemini)
1. Buka tab **Hubungkan Klien**, lalu salin **MCP Server URL** dan **Passphrase**.
2. Kunjungi `gemini.google.com/customize/connectors` dan pilih **Create custom app (+)**.
3. Tempel **MCP Server URL** permanen, lanjutkan persetujuan Google, lalu masukkan **Passphrase** pada halaman **Otorisasi ChatAGY Connector**.
4. Beri nama konektor (misalnya `chatagy`), lalu panggil dari chat dengan `@chatagy`.

## Swarm Worker (Pengiriman Berjeda)

Swarm Worker memungkinkan satu jendela chat Gemini Web bertindak sebagai **koordinator**, sementara tugas dibagi ke beberapa tab worker Gemini Web secara **berurutan dengan jeda** (tidak dikirim serentak).

1. Buka tab **Swarm Worker** dan atur **Mode Pengiriman**:
   - **`reuse_window` (default):** memakai **jendela browser utama yang sudah login Gemini** (tanpa login Google ulang). Jika browser Koordinator sudah berjalan dengan port CDP aktif, tab worker dibuka di jendela yang sama dan prompt dikirim otomatis; jika berjalan normal tanpa CDP, tab baru dibuka di browser utama dan prompt langsung disalin ke clipboard (tinggal `Ctrl+V` lalu `Enter`).
   - **`auto_delay`:** memakai profil Chrome/Edge CDP terpisah (`data\browser-profile\`, dilindungi dari akses MCP) untuk auto-kirim penuh. Buka tab Koordinator juga di jendela ini agar cukup 1 login Google.
   - **`manual`:** hanya mengantrekan tugas di `data\swarm\board.json` tanpa membuka browser.
2. Atur **Akun Google / URL Tab Koordinator** jika Anda login banyak akun Google di browser yang sama:
   - Kosongkan untuk deteksi otomatis melalui CDP (aplikasi membaca slot `/u/<N>/` dan email aktif dari tab Koordinator lalu memverifikasinya di tab worker baru).
   - Atau tempel URL tab Gemini Koordinator (misalnya `https://gemini.google.com/u/1/app`), ketik angka slot (`0`, `1`, `2`), atau email Google Anda agar setiap tab worker baru selalu dibuka dengan akun yang sama.
3. Atur **Jeda Antar Worker** (default `12` detik, rentang `3` sampai `180` detik) dan **Maksimal Worker Aktif** (default `3`).
4. Opsional: centang **Otomatis klik "Selalu izinkan" di Gemini** (default mati) di tab **Swarm Worker** agar aplikasi otomatis mengklik dialog izin tool `@chatagy` pada semua tab Gemini (Koordinator + Worker) di dalam jendela Chrome yang dibuka tombol **Buka Gemini** di halaman utama. Disarankan tetap memakai Mode Akses `sandbox`.
5. Dari jendela Koordinator, panggil konektor dan minta ia membagi pekerjaan dengan `swarm_dispatch`. Aplikasi memproses tugas satu per satu sambil menampilkan hitung mundur jeda, dan berhenti otomatis bila menemukan halaman login, akun tidak cocok, atau verifikasi manusia/CAPTCHA.
4. Jika selector UI Gemini berubah, setiap kartu tugas menyediakan tombol **Salin Prompt** agar tetap bisa dijalankan secara manual tanpa mengganggu server MCP.

## Daftar MCP Tools (14 Tool)

Semua keluaran tool dibatasi maksimal 30.000 karakter per respons untuk menjaga kestabilan konteks klien.

| Tool | Kategori | Parameter Utama | Fungsi |
| --- | --- | --- | --- |
| `list_files` | Read | `path="."`, `depth=3` | Menampilkan daftar file dan folder pada workspace |
| `read_file` | Read | `path`, `offset=1`, `limit=2000` | Membaca isi file teks dengan nomor baris mulai dari 1 |
| `search` | Read | `pattern`, `path="."`, `file_glob="*"`, `max_results=200` | Mencari isi file dengan ekspresi reguler Python |
| `write_file` | Write | `path`, `content` | Membuat atau menimpa file teks beserta folder induknya |
| `edit_file` | Write | `path`, `old_string`, `new_string`, `replace_all=False` | Mengganti potongan teks yang cocok persis di dalam file |
| `run_command` | Exec | `command`, `timeout_seconds=120`, `cwd="."` | Menjalankan perintah Windows PowerShell dengan cleanup proses turunan |
| `start_background` | Exec | `name`, `command`, `cwd="."` | Menjalankan proses latar belakang (dev server, watcher) |
| `stop_background` | Write | `name` | Menghentikan proses latar belakang yang dikelola aplikasi |
| `list_background` | Read | tidak ada | Menampilkan status proses latar belakang aktif |
| `swarm_dispatch` | Write | `goal`, `tasks_json`, `delay_seconds=0` | Membuat swarm run dan mengantrekan tugas berjeda satu per satu |
| `swarm_claim` | Write | `task_id=""`, `worker_id="worker"`, `run_id=""` | Mengambil tugas bebas beserta penguncian file target |
| `swarm_complete` | Write | `task_id`, `summary`, `worker_id="worker"`, `ok=True` | Menandai tugas selesai/gagal, melepas *file lock*, dan mencatat ringkasan |
| `swarm_post` | Write | `message`, `sender="coordinator"`, `run_id=""` | Mengirim pesan koordinasi ke papan pesan swarm |
| `swarm_status` | Read | `run_id=""` | Membaca status swarm, antrean tugas, hitung mundur jeda, dan pesan terbaru |

## Struktur Folder Portable

```text
ChatAGY-Connector/
├── ChatAGYConnector.exe       # Aplikasi utama (PyWebView + Edge WebView2)
├── README.md
├── _internal/                 # Runtime Python dan dependensi hasil build
├── vendor/
│   └── cloudflared.exe        # Binary resmi Cloudflare Tunnel (hanya di paket rilis)
└── data/                      # Dibuat otomatis saat aplikasi dijalankan pertama kali
    ├── browser-profile/       # Profil login browser worker Swarm (terpisah & terlindungi)
    ├── config.json            # Pengaturan aplikasi, port, mode akses, jeda swarm
    ├── domain.lock.json       # Kunci domain & subdomain permanen
    ├── logs/
    │   └── app.log            # Log HTTP dan panggilan tool
    ├── server/
    │   ├── oauth.json         # Klien terdaftar dan token OAuth 2.1
    │   └── passphrase         # Passphrase otorisasi lokal
    ├── swarm/
    │   └── board.json         # Papan pesan, antrean tugas, dan file lock Swarm
    └── workspace/             # Folder sandbox default
```

Folder `data/` tidak disertakan di repositori maupun arsip rilis. Jika Anda memindahkan aplikasi ke komputer lain, salin folder `data/` secara terpisah bila ingin membawa konfigurasi dan token yang sama.

## Keamanan

- Jangan bagikan isi folder `data\`, terutama `data\server\oauth.json`, `data\server\passphrase`, dan `data\config.json` (dapat berisi token Cloudflare Tunnel).
- Gunakan mode `sandbox` secara default dan pilih folder workspace khusus proyek.
- Pada mode `full`, server tetap memblokir akses ke lokasi sensitif seperti `data/`, `browser-profile/`, kunci SSH, dan berkas kredensial.
- Tombol **Ganti Passphrase** dan **Cabut Semua Token OAuth** tersedia di tab **Pengaturan** jika Anda perlu memutus seluruh klien yang terhubung.

## Build dari Source

### Prasyarat
- Windows 10/11 (64-bit)
- Python 3.11 (disarankan dalam virtual environment `.venv`)
- Microsoft Edge WebView2 Runtime

### Langkah Build
```powershell
git clone https://github.com/riyadiquant/chatagy-connector.git
cd chatagy-connector

py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# Opsional: jalankan pengujian unit
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

# Opsional: buat ulang ikon dan banner dari assets/icon_source.jpg
.\.venv\Scripts\python.exe generate_icon.py

# Bangun bundle portabel ke dist\ChatAGY-Connector\
powershell -ExecutionPolicy Bypass -File .\build.ps1
```

Skrip `build.ps1` secara otomatis mempertahankan folder `data/` yang sudah ada di dalam `dist\ChatAGY-Connector\` saat rebuild.

## Identitas Visual

Ikon utama dibangun dari `assets/icon_source.jpg` dan diproses oleh `generate_icon.py` menjadi:
- `vendor/app.ico` (multi-ukuran: 16, 24, 32, 48, 64, 128, dan 256 px)
- `vendor/app_icon.png` (512 px)
- `app/ui/app_icon.png` (128 px untuk antarmuka aplikasi)
- `assets/banner.png` (1280 x 320 px untuk header repositori)

## Lisensi

Proyek ini dirilis dengan [Lisensi MIT](LICENSE). Hak cipta (c) 2026 Riyadiquant Software.
