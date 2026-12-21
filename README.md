# ChatAGY Connector (Portable Windows)

Server & jembatan MCP portable native Windows dengan **Custom Subdomain & Permanent Domain Lock**.

## Isi Folder Portable
- `ChatAGYConnector.exe`: aplikasi desktop utama (PyWebView + Microsoft Edge WebView2)
- `vendor\cloudflared.exe`: binary tunnel resmi untuk mode Cloudflare Named Tunnel
- `data\`: dibuat otomatis di sebelah `.exe` saat dijalankan pertama kali (menyimpan `config.json`, `domain.lock.json`, `server\oauth.json`, `server\passphrase`, `logs\app.log`, dan workspace default)

## Cara Pakai Singkat
1. Klik dua kali `ChatAGYConnector.exe`.
2. Di menu **Status & Domain**, pilih jalur HTTPS permanen:
   - **Tailscale Funnel** *(gratis & permanen, custom subdomain `*.ts.net`)*: isi **Custom Subdomain** (misalnya `chatagy`) lalu klik **Terapkan & Kunci**.
   - **Cloudflare Named Tunnel** *(gratis & permanen, domain sendiri)*: isi domain & token Cloudflare lalu simpan.
   - **URL HTTPS Permanen Kustom** *(reverse proxy / VPS)*.
3. Klik **Nyalakan Server MCP**. Domain otomatis dikunci di `data\domain.lock.json` sehingga tidak berubah saat aplikasi dibuka ulang.
4. Salin **MCP Server URL** dan **Passphrase**, lalu daftarkan sekali saja di klien MCP (misalnya `gemini.google.com/customize/connectors`).

## Keunggulan
- **Domain & Subdomain Lock:** mencegah URL konektor berubah diam-diam saat restart.
- **OAuth persisten jangka panjang:** Access Token 30 hari, Refresh Token 1 tahun.
- **Berjalan mandiri:** dapat berjalan berdampingan dengan `AGYatHome.exe` (default port `8792`, mutex terpisah).
- **9 MCP Tools murni:** `list_files`, `read_file`, `search`, `write_file`, `edit_file`, `run_command`, `start_background`, `stop_background`, `list_background`.

## Build Ulang
```powershell
powershell -ExecutionPolicy Bypass -File .\build.ps1
```
