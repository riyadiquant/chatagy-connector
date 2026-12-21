(() => {
  "use strict";

  let state = null;
  let pwVisible = false;
  let settingsDirty = false;
  let swarmCfgDirty = false;
  let pollTimer = null;
  let modalAction = null;

  const $ = (id) => document.getElementById(id);

  function api() {
    return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
  }

  function showToast(message, kind = "info") {
    const region = $("toast-region");
    const el = document.createElement("div");
    el.className = "toast" + (kind === "ok" ? " toast-ok" : kind === "err" ? " toast-err" : "");
    el.textContent = message;
    region.appendChild(el);
    setTimeout(() => el.remove(), 3800);
  }

  function setChip(el, text, kind) {
    if (!el) return;
    el.textContent = text;
    el.className = "state-chip chip-" + kind;
  }

  function applyTheme(theme) {
    const t = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", t);
    $("theme-label").textContent = t === "dark" ? "Tema: Gelap" : "Tema: Terang";
  }

  function switchView(viewName) {
    document.querySelectorAll(".nav-btn").forEach((btn) => {
      const active = btn.dataset.view === viewName;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".view").forEach((sec) => {
      sec.classList.toggle("active", sec.id === "view-" + viewName);
    });
  }

  function openConfirm(title, desc, confirmLabel, onConfirm) {
    $("modal-title").textContent = title;
    $("modal-desc").textContent = desc;
    $("btn-modal-confirm").textContent = confirmLabel;
    modalAction = onConfirm;
    $("confirm-modal").hidden = false;
    $("btn-modal-confirm").focus();
  }

  function closeModal() {
    $("confirm-modal").hidden = true;
    modalAction = null;
  }

  async function copyText(text, label) {
    if (!text) {
      showToast("Belum ada teks untuk disalin.", "err");
      return;
    }
    try {
      await navigator.clipboard.writeText(text);
      showToast(label + " disalin.", "ok");
    } catch {
      const tmp = document.createElement("textarea");
      tmp.value = text;
      document.body.appendChild(tmp);
      tmp.select();
      document.execCommand("copy");
      tmp.remove();
      showToast(label + " disalin.", "ok");
    }
  }

  function updateSubdomainPreview() {
    const ts = state?.tunnel?.tailscale || {};
    const lock = state?.domain_lock;
    const raw = ($("dom-subdomain").value || "").trim().toLowerCase().replace(/[^a-z0-9-]+/g, "-").replace(/^-+|-+$/g, "");
    const tailnet = (lock && lock.tailnet) || ts.tailnet || "tailnet.ts.net";
    const sub = raw || (lock && lock.subdomain) || "nama-subdomain";
    $("dom-preview-url").textContent = `https://${sub}.${tailnet}/mcp`;
  }

  function renderState(s) {
    if (!s) return;
    state = s;
    const cfg = s.config;
    const srv = s.server;
    const tun = s.tunnel;
    const ts = tun.tailscale || {};
    const lock = s.domain_lock;
    const isLocked = Boolean(lock && lock.locked_url);
    const bothUp = srv.running && tun.status === "running";

    applyTheme(cfg.theme);
    $("app-version").textContent = "Portable v" + s.version;
    $("set-data-dir").textContent = s.data_dir;

    // Main control banner
    const toggleBtn = $("btn-toggle-stack");
    if (bothUp) {
      setChip($("overall-chip"), "Online", "ok");
      $("overall-desc").textContent = `Server MCP aktif di ${s.mcp_url}`;
      toggleBtn.textContent = "Hentikan Server MCP";
      toggleBtn.className = "btn btn-danger-outline";
      toggleBtn.disabled = false;
    } else if (tun.status === "starting" || s.busy) {
      setChip($("overall-chip"), "Menyiapkan...", "warn");
      $("overall-desc").textContent = "Sedang menyalakan tunnel permanen dan server MCP lokal.";
      toggleBtn.textContent = "Menyalakan...";
      toggleBtn.disabled = true;
    } else if (tun.status === "error" || srv.last_error) {
      setChip($("overall-chip"), "Perlu Perhatian", "err");
      $("overall-desc").textContent = tun.last_error || srv.last_error;
      toggleBtn.textContent = "Coba Nyalakan Lagi";
      toggleBtn.className = "btn btn-primary";
      toggleBtn.disabled = false;
    } else {
      setChip($("overall-chip"), "Berhenti", "idle");
      $("overall-desc").textContent = "Nyalakan server MCP untuk mengaktifkan endpoint HTTPS permanen.";
      toggleBtn.textContent = "Nyalakan Server MCP";
      toggleBtn.className = "btn btn-primary";
      toggleBtn.disabled = false;
    }

    // Domain Lock chip & metadata
    if (isLocked) {
      setChip($("lock-status-chip"), "Terkunci Permanen", "ok");
      $("lock-meta-text").textContent = `Terkunci pada ${lock.locked_at}: ${lock.locked_url} (${lock.tunnel_mode}). Subdomain tidak akan berubah saat restart.`;
    } else {
      setChip($("lock-status-chip"), "Belum Terkunci", "warn");
      $("lock-meta-text").textContent = "Atur subdomain / domain di atas lalu klik 'Terapkan & Kunci' atau nyalakan layanan agar terkunci otomatis.";
    }
    $("btn-lock-domain").hidden = isLocked;
    $("btn-unlock-domain").hidden = !isLocked;

    // Mismatch alert
    const mm = tun.mismatch;
    $("mismatch-banner").hidden = !mm;
    if (mm) {
      $("mismatch-text").textContent = `Domain berubah dari ${mm.locked_url} menjadi ${mm.live_url}. Server ditahan agar koneksi OAuth yang sudah ada tidak rusak.`;
      $("btn-restore-sub").hidden = !mm.locked_subdomain;
    }
    $("btn-ts-approve").hidden = !tun.approval_url;

    // Domain mode & lock inputs
    const effMode = isLocked ? lock.tunnel_mode : cfg.tunnel_mode;
    if (document.activeElement !== $("dom-tunnel-mode")) $("dom-tunnel-mode").value = effMode;
    $("dom-tunnel-mode").disabled = isLocked;
    $("box-tailscale").hidden = effMode !== "tailscale";
    $("box-cloudflare").hidden = effMode !== "cloudflare_token";
    $("box-custom").hidden = effMode !== "custom";

    if (!ts.installed) {
      $("ts-info-text").textContent = "Tailscale belum terpasang. Klik tombol di bawah untuk memasang gratis via winget.";
      $("ts-install-row").hidden = false;
      $("btn-install-ts").disabled = Boolean(s.installing_ts);
      $("btn-install-ts").textContent = s.installing_ts ? "Memasang..." : "Pasang Tailscale Gratis";
      $("ts-subdomain-controls").hidden = true;
    } else if (!ts.logged_in) {
      $("ts-info-text").textContent = "Tailscale sudah terpasang, tetapi belum login. Buka aplikasi Tailscale di taskbar Windows lalu masuk.";
      $("ts-install-row").hidden = true;
      $("ts-subdomain-controls").hidden = true;
    } else {
      $("ts-info-text").textContent = `Tailscale aktif (${ts.tailnet}). Subdomain saat ini: ${ts.subdomain}`;
      $("ts-install-row").hidden = true;
      $("ts-subdomain-controls").hidden = false;
    }

    if (document.activeElement !== $("dom-subdomain")) {
      $("dom-subdomain").value = (isLocked && lock.subdomain) || cfg.desired_subdomain || "";
    }
    $("dom-subdomain").readOnly = isLocked;
    $("btn-apply-subdomain").hidden = isLocked;
    $("btn-apply-subdomain").disabled = Boolean(s.renaming_ts);
    $("btn-apply-subdomain").textContent = s.renaming_ts ? "Menerapkan..." : "Terapkan & Kunci";
    updateSubdomainPreview();

    if (document.activeElement !== $("dom-cf-url")) $("dom-cf-url").value = (isLocked ? lock.locked_url : cfg.custom_public_url) || "";
    if (document.activeElement !== $("dom-cf-token")) $("dom-cf-token").value = cfg.cloudflare_token || "";
    $("dom-cf-url").readOnly = isLocked;
    $("btn-save-cf").hidden = isLocked;
    $("btn-dl-cf").hidden = tun.cloudflared_available;
    $("btn-dl-cf").disabled = Boolean(s.downloading_cf);

    if (document.activeElement !== $("dom-custom-url")) $("dom-custom-url").value = (isLocked ? lock.locked_url : cfg.custom_public_url) || "";
    $("dom-custom-url").readOnly = isLocked;
    $("btn-save-custom").hidden = isLocked;

    // Credentials
    $("home-mcp-url").value = s.mcp_url || "";
    $("conn-mcp-url").value = s.mcp_url || "";
    $("home-passphrase").value = s.passphrase || "";
    $("home-passphrase").type = pwVisible ? "text" : "password";
    $("btn-toggle-pw").textContent = pwVisible ? "Tutup" : "Lihat";
    $("conn-passphrase").value = s.passphrase || "";

    const cname = (cfg.connector_name || "ChatAGY").replace(/^@+/, "");
    $("guide-conn-name").textContent = cname;
    $("guide-conn-mention").textContent = "@" + cname;

    // Status rows
    setChip($("st-server-chip"), srv.running ? "Aktif" : "Mati", srv.running ? "ok" : "idle");
    $("st-server-detail").textContent = srv.running ? srv.local_url : `Port ${cfg.port} belum berjalan`;
    $("st-ws-detail").textContent = cfg.access_mode === "full" ? "Full PC Windows (folder data dilindungi)" : cfg.workspace;
    setChip($("st-mode-chip"), cfg.access_mode === "full" ? "Full PC" : "Sandbox", cfg.access_mode === "full" ? "warn" : "ok");

    const oa = s.oauth || { clients: 0, access: 0, refresh: 0 };
    setChip($("st-oauth-chip"), oa.access > 0 ? "Terhubung" : "Menunggu", oa.access > 0 ? "ok" : "idle");
    $("st-oauth-detail").textContent = oa.access > 0
      ? `${oa.clients} klien, ${oa.access} token aktif (masa berlaku 30 hari / refresh 1 tahun)`
      : "Belum ada klien OAuth terotorisasi";

    renderTools(s.mcp_tools || []);
    renderSwarm(s.swarm || {}, s.swarm_dispatcher || {}, cfg);
    renderActivities(s.activities || []);
    renderLogs(s.logs || []);
    if (!settingsDirty) populateSettings(cfg);
  }

  function renderSwarm(sw, disp, cfg) {
    const browser = disp.browser || {};
    const st = disp.state || "idle";
    const blocked = st === "blocked";

    $("swarm-blocked-banner").hidden = !blocked;
    if (blocked) {
      $("swarm-blocked-text").textContent = disp.message || "Browser worker memerlukan login atau verifikasi manusia.";
    }

    const stateMap = {
      idle: ["Siap", "idle"],
      waiting_delay: ["Menunggu Jeda", "warn"],
      waiting_slot: ["Menunggu Slot", "warn"],
      sending: ["Mengirim...", "warn"],
      paused: ["Dijeda", "idle"],
      blocked: ["Perlu Tindakan", "err"],
      error: ["Error", "err"],
    };
    const [label, kind] = stateMap[st] || ["Siap", "idle"];
    setChip($("swarm-disp-chip"), label, kind);

    if (cfg.swarm_dispatch_mode === "auto_delay") {
      $("btn-swarm-browser").textContent = "Buka Browser CDP Terpisah";
    } else {
      $("btn-swarm-browser").textContent = "Buka Tab Gemini (Utama)";
    }

    if (browser.attached_has_gemini && browser.attached_cdp_port) {
      setChip($("swarm-browser-chip"), `Terhubung CDP (${browser.attached_cdp_port})`, "ok");
    } else if (cfg.swarm_dispatch_mode === "auto_delay" && browser.cdp_alive) {
      setChip($("swarm-browser-chip"), `CDP Aktif (${browser.browser_name || browser.cdp_port})`, "ok");
    } else if (cfg.swarm_dispatch_mode === "reuse_window" && browser.browser_found) {
      setChip($("swarm-browser-chip"), `Browser Utama (${browser.browser_name})`, "ok");
    } else if (browser.browser_found) {
      setChip($("swarm-browser-chip"), `Browser Siap (${browser.browser_name})`, "idle");
    } else {
      setChip($("swarm-browser-chip"), "Chrome/Edge Tidak Ada", "err");
    }

    if (disp.message) {
      $("swarm-disp-desc").textContent = disp.message;
    } else if (cfg.swarm_dispatch_mode === "manual") {
      $("swarm-disp-desc").textContent = "Mode manual aktif. Gunakan tombol Salin Prompt pada tiap tugas untuk dikirim ke tab Gemini Worker.";
    } else if (cfg.swarm_dispatch_mode === "auto_delay") {
      $("swarm-disp-desc").textContent = `Mode CDP terpisah: 1 tugas setiap ${cfg.swarm_delay_sec} detik (maks ${cfg.swarm_max_workers} worker). Buka tab Koordinator di jendela ini juga agar cukup 1 login.`;
    } else {
      $("swarm-disp-desc").textContent = `Mode browser utama (tanpa login ulang): 1 tab setiap ${cfg.swarm_delay_sec} detik (maks ${cfg.swarm_max_workers} worker).`;
    }

    const activeRun = sw.active_run;
    const hasActiveRun = Boolean(activeRun && !["completed", "cancelled"].includes(activeRun.status));
    $("btn-swarm-pause").hidden = Boolean(disp.paused) || blocked;
    $("btn-swarm-resume").hidden = !disp.paused || blocked;
    $("btn-swarm-skip").hidden = st !== "waiting_delay";
    $("btn-swarm-cancel").hidden = !hasActiveRun;

    if (!swarmCfgDirty) {
      $("swarm-mode").value = cfg.swarm_dispatch_mode || "reuse_window";
      $("swarm-delay-sec").value = cfg.swarm_delay_sec || 12;
      $("swarm-max-workers").value = cfg.swarm_max_workers || 3;
      $("swarm-account-hint").value = cfg.swarm_account_hint || "";
      $("swarm-auto-approve").checked = Boolean(cfg.swarm_auto_approve);
    }
    const approveCnt = Number(disp.auto_approved_count || 0);
    $("swarm-approve-chip").hidden = !cfg.swarm_auto_approve;
    if (cfg.swarm_auto_approve) {
      $("swarm-approve-chip").textContent = approveCnt > 0 ? `Auto-Izinkan Aktif (${approveCnt})` : "Auto-Izinkan Aktif";
    }
    $("swarm-approve-note").textContent = cfg.access_mode === "full"
      ? "Perhatian: Mode Akses saat ini Full PC. Untuk keamanan, disarankan ubah ke Sandbox di menu Pengaturan sebelum menyalakan klik otomatis 'Selalu izinkan'."
      : "Default mati. Jika dinyalakan, aplikasi otomatis mengklik tombol 'Selalu izinkan' pada seluruh tab Gemini (Koordinator + Worker) di dalam jendela Chrome yang dibuka tombol Buka Gemini.";
    updateSwarmAccountPreview(browser);

    if (cfg.swarm_dispatch_mode === "auto_delay") {
      $("swarm-browser-note").textContent = `Mode profil CDP terpisah memakai ${browser.profile_dir || "data\\browser-profile\\"}. Buka tab Koordinator juga di jendela Browser Worker ini supaya Koordinator dan semua Worker memakai 1 login Google yang sama.`;
    } else {
      $("swarm-browser-note").textContent = "Mode default memakai jendela browser utama yang sudah login Gemini (tanpa login Google ulang). Jika port CDP aktif terdeteksi pada jendela Koordinator, prompt langsung dikirim otomatis; jika Chrome/Edge berjalan normal tanpa CDP, tab baru dibuka di jendela utama dan prompt otomatis disalin ke clipboard (Ctrl+V lalu Enter).";
    }

    if (activeRun) {
      $("swarm-run-meta").textContent = `${activeRun.id} (${activeRun.status}, jeda ${activeRun.delay_sec}s, mode ${activeRun.dispatch_mode}): ${activeRun.goal}`;
    } else {
      $("swarm-run-meta").textContent = "Belum ada swarm run aktif.";
    }

    const taskBox = $("swarm-task-list");
    const tasks = sw.tasks || [];
    if (!tasks.length) {
      taskBox.innerHTML = `<div class="empty-state"><p>Belum ada tugas. Di Gemini Koordinator, panggil konektor dan minta ia membagi pekerjaan dengan tool swarm_dispatch.</p></div>`;
    } else {
      taskBox.innerHTML = "";
      const stChipMap = {
        queued: ["Antre", "idle"],
        dispatched: ["Terkirim", "warn"],
        claimed: ["Dikerjakan", "warn"],
        done: ["Selesai", "ok"],
        failed: ["Gagal", "err"],
        cancelled: ["Batal", "idle"],
      };
      for (const t of tasks) {
        const card = document.createElement("div");
        card.className = "swarm-task-card";
        const head = document.createElement("div");
        head.className = "swarm-task-head";
        const left = document.createElement("div");
        left.style.display = "flex";
        left.style.alignItems = "center";
        left.style.gap = "8px";
        left.style.flexWrap = "wrap";
        const idTag = document.createElement("span");
        idTag.className = "mono";
        idTag.style.fontWeight = "700";
        idTag.textContent = t.id;
        const titleEl = document.createElement("span");
        titleEl.className = "swarm-task-title";
        titleEl.textContent = t.title || t.id;
        left.appendChild(idTag);
        left.appendChild(titleEl);

        const right = document.createElement("div");
        right.className = "inline-actions";
        const [sl, sk] = stChipMap[t.status] || [t.status, "idle"];
        const chip = document.createElement("span");
        chip.className = "state-chip chip-" + sk;
        chip.textContent = sl;
        const copyBtn = document.createElement("button");
        copyBtn.type = "button";
        copyBtn.className = "btn btn-secondary btn-sm";
        copyBtn.textContent = "Salin Prompt";
        copyBtn.addEventListener("click", () => copyText(t.full_prompt || t.prompt || "", "Prompt " + t.id));
        right.appendChild(chip);
        right.appendChild(copyBtn);

        head.appendChild(left);
        head.appendChild(right);
        card.appendChild(head);

        const filesTxt = (t.files && t.files.length) ? t.files.join(", ") : "-";
        const meta = document.createElement("div");
        meta.className = "swarm-task-meta mono";
        meta.textContent = `worker=${t.worker_id || "-"} | dispatch=${t.dispatch_status || "-"} | files=${filesTxt}`;
        card.appendChild(meta);

        if (t.summary) {
          const sum = document.createElement("div");
          sum.className = "swarm-task-summary";
          sum.textContent = t.summary;
          card.appendChild(sum);
        } else if (t.dispatch_note) {
          const note = document.createElement("div");
          note.className = "swarm-task-meta";
          note.textContent = t.dispatch_note;
          card.appendChild(note);
        }
        taskBox.appendChild(card);
      }
    }

    const msgBox = $("swarm-messages");
    const msgs = sw.messages || [];
    if (!msgs.length) {
      msgBox.innerHTML = `<div class="empty-state"><p>Belum ada pesan koordinasi.</p></div>`;
    } else {
      msgBox.innerHTML = "";
      for (const m of msgs.slice(-20).reverse()) {
        const row = document.createElement("div");
        row.className = "activity-item";
        const main = document.createElement("div");
        main.className = "activity-main";
        const who = document.createElement("span");
        who.className = "activity-tool";
        who.textContent = `[${m.ts || ""}] ${m.sender || "system"}`;
        const txt = document.createElement("span");
        txt.textContent = " " + (m.body || "");
        main.appendChild(who);
        main.appendChild(txt);
        row.appendChild(main);
        msgBox.appendChild(row);
      }
    }
  }

  function updateSwarmAccountPreview(browserObj) {
    const raw = ($("swarm-account-hint").value || "").trim();
    const b = browserObj || state?.swarm_dispatcher?.browser || {};
    let out = b.target_url || "https://gemini.google.com/app";
    if (raw) {
      const slotMatch = raw.match(/^\/?(?:u\/)?(\d)\/?$/i);
      if (slotMatch) {
        out = `https://gemini.google.com/u/${slotMatch[1]}/app`;
      } else if (/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(raw)) {
        out = `https://gemini.google.com/app?authuser=${encodeURIComponent(raw)}`;
      } else if (/^https?:\/\//i.test(raw)) {
        const um = raw.match(/\/u\/(\d+)(?:\/|$)/i);
        const am = raw.match(/[?&]authuser=([^&#]+)/i);
        if (um) out = `https://gemini.google.com/u/${um[1]}/app`;
        else if (am) out = /^\d+$/.test(decodeURIComponent(am[1])) ? `https://gemini.google.com/u/${decodeURIComponent(am[1])}/app` : `https://gemini.google.com/app?authuser=${am[1]}`;
        else if (raw.toLowerCase().includes("gemini.google.com")) out = "https://gemini.google.com/u/0/app";
      }
    }
    $("swarm-account-preview").textContent = out;
  }

  function renderTools(tools) {
    $("tools-count").textContent = String(tools.length);
    const grid = $("tools-grid");
    if (grid.children.length === tools.length) return;
    grid.innerHTML = "";
    for (const t of tools) {
      const card = document.createElement("div");
      card.className = "tool-item";
      const head = document.createElement("div");
      head.className = "tool-item-head";
      const nm = document.createElement("span");
      nm.className = "mono";
      nm.style.fontWeight = "700";
      nm.textContent = t.name;
      const chip = document.createElement("span");
      chip.className = "state-chip " + (t.kind === "read" ? "chip-ok" : t.kind === "exec" ? "chip-warn" : "chip-idle");
      chip.textContent = t.kind;
      head.appendChild(nm);
      head.appendChild(chip);
      const desc = document.createElement("div");
      desc.className = "tool-item-desc";
      desc.textContent = t.desc;
      card.appendChild(head);
      card.appendChild(desc);
      grid.appendChild(card);
    }
  }

  function renderActivities(items) {
    const box = $("activity-list");
    if (!items.length) {
      box.innerHTML = `<div class="empty-state"><p>Belum ada panggilan tool MCP.</p></div>`;
      return;
    }
    box.innerHTML = "";
    for (const it of items.slice(-15).reverse()) {
      const row = document.createElement("div");
      row.className = "activity-item";
      const main = document.createElement("div");
      main.className = "activity-main";
      const tool = document.createElement("span");
      tool.className = "activity-tool";
      tool.textContent = it.tool || "tool";
      const detail = document.createElement("span");
      detail.textContent = it.phase === "start"
        ? " " + JSON.stringify(it.args || {}).slice(0, 140)
        : (it.preview ? " | " + String(it.preview).replace(/\s+/g, " ").slice(0, 140) : "");
      main.appendChild(tool);
      main.appendChild(detail);
      const chip = document.createElement("span");
      chip.className = "state-chip " + (it.phase === "start" ? "chip-warn" : it.ok ? "chip-ok" : "chip-err");
      chip.textContent = it.phase === "start" ? "Proses" : it.ok ? "OK" : "Gagal";
      row.appendChild(main);
      row.appendChild(chip);
      box.appendChild(row);
    }
  }

  function renderLogs(logs) {
    const filter = $("log-filter").value;
    const container = $("log-container");
    const filtered = filter === "all" ? logs : logs.filter((l) => l.level === filter);
    if (!filtered.length) {
      container.innerHTML = `<div class="empty-state"><p>Belum ada catatan log untuk filter ini.</p></div>`;
      return;
    }
    const wasBottom = container.scrollHeight - container.scrollTop - container.clientHeight < 60;
    container.innerHTML = "";
    for (const l of filtered) {
      const line = document.createElement("div");
      line.className = "log-line log-" + (l.level || "info");
      line.innerHTML = `<span class="log-ts"></span><span class="log-lvl"></span><span></span>`;
      line.children[0].textContent = l.ts || "";
      line.children[1].textContent = l.level || "info";
      line.children[2].textContent = l.message || "";
      container.appendChild(line);
    }
    if (wasBottom) container.scrollTop = container.scrollHeight;
  }

  function populateSettings(cfg) {
    $("set-access-mode").value = cfg.access_mode;
    $("set-workspace").value = cfg.workspace;
    $("set-port").value = cfg.port;
    $("set-connector-name").value = cfg.connector_name;
    $("set-autostart").checked = Boolean(cfg.auto_start_server);
    $("set-tray").checked = Boolean(cfg.minimize_to_tray);
  }

  async function refresh() {
    const a = api();
    if (!a) return;
    try { renderState(await a.get_state()); } catch {}
  }

  async function handleToggleStack() {
    const a = api();
    if (!a || !state) return;
    const isUp = state.server.running && state.tunnel.status === "running";
    const res = isUp ? await a.stop_stack() : await a.start_stack();
    if (res?.state) renderState(res.state);
    if (res?.ok) showToast(isUp ? "Server MCP dihentikan." : "Server MCP aktif di domain terkunci.", "ok");
    else showToast(res?.error || "Operasi gagal.", "err");
  }

  async function handlePickFolder() {
    const res = await api()?.pick_folder();
    if (res?.ok) {
      settingsDirty = false;
      renderState(res.state);
      showToast("Folder workspace diperbarui.", "ok");
    } else if (res && !res.cancelled && res.error) {
      showToast(res.error, "err");
    }
  }

  function wireEvents() {
    document.querySelectorAll(".nav-btn").forEach((btn) => btn.addEventListener("click", () => switchView(btn.dataset.view)));

    $("btn-theme").addEventListener("click", async () => {
      const next = (document.documentElement.getAttribute("data-theme") || "light") === "dark" ? "light" : "dark";
      applyTheme(next);
      await api()?.save_settings({ theme: next });
    });

    $("btn-open-data").addEventListener("click", () => api()?.open_data_folder());
    $("btn-toggle-stack").addEventListener("click", handleToggleStack);
    $("btn-home-gemini").addEventListener("click", async () => {
      const mode = state?.config?.swarm_dispatch_mode || "reuse_window";
      showToast(mode === "auto_delay" ? "Membuka jendela Gemini (CDP)..." : "Membuka tab Gemini di browser utama...", "info");
      const res = await api()?.swarm_open_browser(false);
      if (res?.state) renderState(res.state);
      if (res?.ok) showToast(mode === "auto_delay" ? "Tab Gemini siap di jendela ChatAGY." : "Tab Gemini dibuka di browser utama yang sedang kamu pakai.", "ok");
      else showToast(res?.error || "Gagal membuka Gemini.", "err");
    });
    $("btn-home-folder").addEventListener("click", handlePickFolder);
    $("btn-set-folder").addEventListener("click", handlePickFolder);

    $("btn-open-gemini-conn").addEventListener("click", () => api()?.open_external("https://gemini.google.com/customize/connectors"));
    $("btn-guide-open-gemini").addEventListener("click", () => api()?.open_external("https://gemini.google.com/customize/connectors"));
    $("btn-ts-approve").addEventListener("click", () => {
      const url = state?.tunnel?.approval_url;
      if (url) api()?.open_external(url);
    });

    $("btn-toggle-pw").addEventListener("click", () => { pwVisible = !pwVisible; if (state) renderState(state); });
    document.querySelectorAll("[data-copy-target]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const inp = $(btn.dataset.copyTarget);
        copyText(inp ? inp.value : "", btn.dataset.copyTarget.includes("url") ? "MCP URL" : "Passphrase");
      });
    });

    // Domain mode & lock actions
    $("dom-tunnel-mode").addEventListener("change", async (e) => {
      const res = await api()?.save_settings({ tunnel_mode: e.target.value });
      if (res?.state) renderState(res.state);
    });
    $("dom-subdomain").addEventListener("input", updateSubdomainPreview);

    $("btn-apply-subdomain").addEventListener("click", async () => {
      const sub = $("dom-subdomain").value.trim();
      showToast("Menerapkan subdomain Tailscale & mengunci domain...", "info");
      const res = await api()?.apply_tailscale_subdomain(sub, true);
      if (res?.state) renderState(res.state);
      if (res?.ok) showToast(`Subdomain terkunci permanen: ${res.url}`, "ok");
      else showToast(res?.error || "Gagal menerapkan subdomain.", "err");
    });

    $("btn-install-ts").addEventListener("click", async () => {
      showToast("Memasang Tailscale...", "info");
      const res = await api()?.install_tailscale();
      if (res?.state) renderState(res.state);
      if (res?.ok) showToast("Tailscale terpasang. Buka aplikasi Tailscale lalu login.", "ok");
      else showToast(res?.error || "Silakan unduh Tailscale dari browser.", "err");
    });

    $("btn-save-cf").addEventListener("click", async () => {
      const res = await api()?.save_settings({
        tunnel_mode: "cloudflare_token",
        custom_public_url: $("dom-cf-url").value.trim(),
        cloudflare_token: $("dom-cf-token").value.trim(),
      });
      if (res?.state) renderState(res.state);
      if (res?.ok) showToast("Pengaturan Cloudflare Named Tunnel disimpan.", "ok");
    });

    $("btn-dl-cf").addEventListener("click", async () => {
      showToast("Mengunduh cloudflared.exe...", "info");
      const res = await api()?.download_cloudflared();
      if (res?.state) renderState(res.state);
      if (res?.ok) showToast("cloudflared.exe siap dipakai.", "ok");
      else showToast(res?.error || "Gagal mengunduh.", "err");
    });

    $("btn-save-custom").addEventListener("click", async () => {
      const res = await api()?.save_settings({
        tunnel_mode: "custom",
        custom_public_url: $("dom-custom-url").value.trim(),
      });
      if (res?.state) renderState(res.state);
      if (res?.ok) showToast("Domain HTTPS kustom disimpan.", "ok");
    });

    $("btn-lock-domain").addEventListener("click", async () => {
      const res = await api()?.lock_current_domain();
      if (res?.state) renderState(res.state);
      if (res?.ok) showToast(`Domain dikunci permanen: ${res.lock.locked_url}`, "ok");
      else showToast(res?.error || "Gagal mengunci domain.", "err");
    });

    const askUnlock = () => {
      openConfirm(
        "Buka kunci domain permanen?",
        "Membuka kunci akan menghentikan server MCP sementara. Jika kamu mengganti domain/subdomain, konektor di Gemini harus didaftarkan ulang ke alamat baru.",
        "Buka Kunci",
        async () => {
          const res = await api()?.unlock_domain();
          if (res?.state) renderState(res.state);
          showToast("Kunci domain dibuka.", "info");
        }
      );
    };
    $("btn-unlock-domain").addEventListener("click", askUnlock);
    $("btn-mismatch-unlock").addEventListener("click", askUnlock);

    $("btn-restore-sub").addEventListener("click", async () => {
      showToast("Memulihkan subdomain terkunci...", "info");
      const res = await api()?.restore_locked_subdomain();
      if (res?.state) renderState(res.state);
      if (res?.ok) showToast(`Subdomain dipulihkan ke ${res.url}`, "ok");
      else showToast(res?.error || "Gagal memulihkan subdomain.", "err");
    });

    // Logs
    $("log-filter").addEventListener("change", () => { if (state) renderLogs(state.logs || []); });
    $("btn-clear-logs").addEventListener("click", async () => {
      const res = await api()?.clear_logs();
      if (res?.state) renderState(res.state);
    });

    // Swarm controls
    $("swarm-config-form").addEventListener("input", () => { swarmCfgDirty = true; });
    $("swarm-auto-approve").addEventListener("change", async () => {
      const enabled = $("swarm-auto-approve").checked;
      const res = await api()?.save_settings({ swarm_auto_approve: enabled });
      if (res?.ok) {
        renderState(res.state);
        showToast(
          enabled
            ? "Auto-klik 'Selalu izinkan' AKTIF (berlaku di jendela Chrome ChatAGY)."
            : "Auto-klik 'Selalu izinkan' dimatikan.",
          enabled ? "ok" : "info"
        );
      } else {
        showToast(res?.error || "Gagal menyimpan opsi auto-klik.", "err");
      }
    });
    $("swarm-account-hint").addEventListener("input", () => updateSwarmAccountPreview());
    $("swarm-config-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const res = await api()?.save_settings({
        swarm_dispatch_mode: $("swarm-mode").value,
        swarm_delay_sec: parseInt($("swarm-delay-sec").value, 10) || 12,
        swarm_max_workers: parseInt($("swarm-max-workers").value, 10) || 3,
        swarm_account_hint: $("swarm-account-hint").value.trim(),
        swarm_auto_approve: $("swarm-auto-approve").checked,
      });
      if (res?.ok) {
        swarmCfgDirty = false;
        renderState(res.state);
        showToast("Pengaturan jeda swarm tersimpan.", "ok");
      } else {
        showToast(res?.error || "Gagal menyimpan pengaturan swarm.", "err");
      }
    });

    $("btn-swarm-browser").addEventListener("click", async () => {
      const mode = $("swarm-mode").value || "reuse_window";
      showToast(mode === "auto_delay" ? "Membuka browser CDP terpisah..." : "Membuka tab Gemini di browser utama...", "info");
      const res = await api()?.swarm_open_browser();
      if (res?.state) renderState(res.state);
      if (res?.ok) {
        if (mode === "auto_delay") {
          showToast(res.already_running ? "Browser CDP sudah aktif." : "Browser CDP siap. Buka tab Koordinator & Worker di jendela ini agar cukup 1 login.", "ok");
        } else {
          showToast(res.cdp_port ? `Terhubung ke jendela Koordinator (CDP ${res.cdp_port}).` : "Tab Gemini dibuka di jendela browser utama yang sudah login.", "ok");
        }
      } else {
        showToast(res?.error || "Gagal membuka browser.", "err");
      }
    });

    $("btn-swarm-pause").addEventListener("click", async () => {
      const res = await api()?.swarm_pause();
      if (res?.state) renderState(res.state);
      showToast("Pengiriman berjeda dijeda.", "info");
    });

    const doResume = async () => {
      const res = await api()?.swarm_resume();
      if (res?.state) renderState(res.state);
      showToast("Pengiriman berjeda dilanjutkan.", "ok");
    };
    $("btn-swarm-resume").addEventListener("click", doResume);
    $("btn-swarm-blocked-resume").addEventListener("click", doResume);

    $("btn-swarm-skip").addEventListener("click", async () => {
      const res = await api()?.swarm_skip_wait();
      if (res?.state) renderState(res.state);
      showToast("Mengirim tugas berikutnya...", "info");
    });

    $("btn-swarm-cancel").addEventListener("click", () => {
      openConfirm(
        "Batalkan swarm run aktif?",
        "Semua tugas yang masih antre atau terkirim akan ditandai batal dan file lock dilepas.",
        "Batalkan Run",
        async () => {
          const res = await api()?.swarm_cancel_run("");
          if (res?.state) renderState(res.state);
          showToast("Swarm run dibatalkan.", "info");
        }
      );
    });

    $("btn-swarm-clear").addEventListener("click", async () => {
      const res = await api()?.swarm_clear_finished();
      if (res?.state) renderState(res.state);
      showToast("Riwayat swarm selesai dibersihkan.", "info");
    });

    $("btn-swarm-create").addEventListener("click", async () => {
      const goal = $("swarm-new-goal").value.trim();
      const lines = $("swarm-new-tasks").value.trim();
      if (!goal || !lines) {
        showToast("Isi tujuan utama dan minimal satu baris tugas.", "err");
        return;
      }
      const res = await api()?.swarm_create_run(goal, lines);
      if (res?.state) renderState(res.state);
      if (res?.ok) {
        $("swarm-new-goal").value = "";
        $("swarm-new-tasks").value = "";
        showToast(`Swarm ${res.run.id} diantrekan dengan jeda ${res.run.delay_sec} detik per worker.`, "ok");
      } else {
        showToast(res?.error || "Gagal membuat swarm run.", "err");
      }
    });

    // Settings
    $("settings-form").addEventListener("input", () => { settingsDirty = true; });
    $("settings-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const res = await api()?.save_settings({
        access_mode: $("set-access-mode").value,
        workspace: $("set-workspace").value.trim(),
        port: parseInt($("set-port").value, 10) || 8792,
        connector_name: $("set-connector-name").value.trim().replace(/^@+/, "") || "ChatAGY",
        auto_start_server: $("set-autostart").checked,
        minimize_to_tray: $("set-tray").checked,
      });
      if (res?.ok) {
        settingsDirty = false;
        renderState(res.state);
        showToast("Pengaturan tersimpan.", "ok");
      } else {
        showToast(res?.error || "Gagal menyimpan.", "err");
      }
    });

    $("btn-reset-pw").addEventListener("click", () => {
      openConfirm(
        "Buat passphrase baru?",
        "Passphrase lama tidak lagi berlaku untuk otorisasi konektor baru.",
        "Buat Passphrase",
        async () => {
          const res = await api()?.regenerate_passphrase();
          if (res?.state) renderState(res.state);
          showToast("Passphrase baru dibuat.", "ok");
        }
      );
    });

    $("btn-revoke-oauth").addEventListener("click", () => {
      openConfirm(
        "Cabut semua token OAuth?",
        "Seluruh klien yang terhubung (termasuk Gemini) harus otorisasi ulang pada pemakaian berikutnya.",
        "Cabut Token",
        async () => {
          const res = await api()?.revoke_all_tokens();
          if (res?.state) renderState(res.state);
          showToast("Semua token OAuth dicabut.", "ok");
        }
      );
    });

    // Modal handlers
    $("btn-modal-cancel").addEventListener("click", closeModal);
    $("confirm-modal").addEventListener("click", (e) => { if (e.target === $("confirm-modal")) closeModal(); });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !$("confirm-modal").hidden) closeModal(); });
    $("btn-modal-confirm").addEventListener("click", async () => {
      const fn = modalAction;
      closeModal();
      if (fn) await fn();
    });
  }

  function boot() {
    wireEvents();
    const startPolling = () => {
      refresh();
      if (pollTimer) clearInterval(pollTimer);
      pollTimer = setInterval(refresh, 1500);
    };
    if (api()) startPolling();
    else window.addEventListener("pywebviewready", startPolling, { once: true });
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
