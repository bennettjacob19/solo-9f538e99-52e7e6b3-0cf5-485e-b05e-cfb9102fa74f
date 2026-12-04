/* 崩溃转储归档台前端：
 *  - 先报总长度 + SHA-256（Web Crypto，不可用时用内置 Sha256 兜底）
 *  - 分段并行发送，每任务独立状态机：发送 / 暂停门 / 重试 / 断开
 *  - 轮询额度与归档；下载后由值班员显式“确认取走”释放空间
 */
(function () {
  "use strict";

  const SERVICES = window.__SERVICES__ || [];
  const serviceBySlug = new Map(SERVICES.map((s) => [s.slug, s]));
  const SPARSE = window.__SPARSE__ || { maxBytes: 64 * 1024 * 1024, chunkBytes: 64 * 1024,
    maxHuman: "64.00 MiB", chunkHuman: "64.00 KiB" };

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  // ------------------------------------------------------------- utilities
  function humanBytes(num) {
    if (num === null || num === undefined || Number.isNaN(num)) return "–";
    let value = Number(num);
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let i = 0;
    while (value >= 1024 && i < units.length - 1) { value /= 1024; i++; }
    return i === 0 ? `${value} B` : `${value.toFixed(value >= 100 ? 0 : 2)} ${units[i]}`;
  }

  function shortSha(sha) {
    return sha ? `${sha.slice(0, 12)}…${sha.slice(-8)}` : "–";
  }

  function fmtTime(ts) {
    if (!ts) return "–";
    const d = new Date(ts * 1000);
    const p = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }

  function escapeHtml(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

  let toastSeq = 0;
  function toast(message, type = "info", ttl = 4200) {
    const stack = $("#toast-stack");
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.dataset.id = ++toastSeq;
    el.textContent = message;
    stack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity .25s";
      setTimeout(() => el.remove(), 300);
    }, ttl);
  }

  async function api(path, options = {}) {
    const opts = { method: options.method || "GET", headers: {} };
    if (options.body !== undefined) {
      if (options.raw) {
        opts.body = options.body;
        opts.headers["Content-Type"] = options.contentType || "application/octet-stream";
      } else {
        opts.body = JSON.stringify(options.body);
        opts.headers["Content-Type"] = "application/json";
      }
    }
    if (options.headers) Object.assign(opts.headers, options.headers);
    let resp;
    try {
      resp = await fetch(path, opts);
    } catch (networkErr) {
      throw { network: true, message: `网络请求失败：${networkErr.message}` };
    }
    let data = null;
    const text = await resp.text();
    if (text) {
      try { data = JSON.parse(text); } catch { data = { raw: text }; }
    }
    return { ok: resp.ok, status: resp.status, data, headers: resp.headers };
  }

  async function sha256OfBlob(blob) {
    if (window.isSecureContext && window.crypto && crypto.subtle) {
      const digest = await crypto.subtle.digest("SHA-256", await blob.arrayBuffer());
      return Array.from(new Uint8Array(digest))
        .map((b) => b.toString(16).padStart(2, "0"))
        .join("");
    }
    if (window.Sha256 && window.Sha256.sha256Hex) {
      return window.Sha256.sha256Hex(new Uint8Array(await blob.arrayBuffer()));
    }
    throw new Error("当前浏览器既不支持 Web Crypto，也未加载内置 SHA-256");
  }

  // 浏览器内构造确定性的“样例转储”字节
  function makeSampleBlob(service, build, size, nonce) {
    const buf = new Uint8Array(size);
    const words = new Uint32Array(buf.buffer);
    // mulberry32
    let seed = (Date.now() ^ (nonce * 0x9e3779b9) ^ (size * 2654435761)) >>> 0;
    for (let i = 0; i < words.length; i++) {
      seed |= 0; seed = (seed + 0x6D2B79F5) | 0;
      let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      words[i] = (t ^ (t >>> 14)) >>> 0;
    }
    const header =
      "===== CRASH DUMP ARCHIVE · BROWSER SAMPLE =====\n" +
      `service      : ${service}\n` +
      `build        : ${build}\n` +
      `nonce        : ${nonce}\n` +
      `generated_at : ${new Date().toISOString()}\n` +
      "signal       : SIGSEGV (11)\n" +
      "--- stack ---\n" +
      "  #00 libc.so.6!memcpy+0x120\n" +
      `  #01 ${service}!handle_request+0x8f\n` +
      `  #02 ${service}!worker_loop+0x1c4\n` +
      "--- deterministic fill follows ---\n";
    const headerBytes = new TextEncoder().encode(header);
    buf.set(headerBytes.subarray(0, Math.min(headerBytes.length, size)), 0);
    return new Blob([buf], { type: "application/octet-stream" });
  }

  // 稀疏样例：只在前几段写可读头部与少量数据，其余（含末段）保持全零，
  // 用来演练“大半零值 + 末尾空洞 + 逻辑大小超额度”的场景。
  function makeSparseSampleBlob(service, build, size, nonce) {
    const buf = new Uint8Array(size);
    const header =
      "===== CRASH DUMP ARCHIVE · SPARSE SAMPLE =====\n" +
      `service      : ${service}\n` +
      `build        : ${build}\n` +
      `nonce        : ${nonce}\n` +
      `generated_at : ${new Date().toISOString()}\n` +
      "signal       : SIGSEGV (11)\n" +
      "note         : most of the logical range is zero-filled (sparse)\n" +
      "--- non-zero payload follows in the first few segments ---\n";
    const headerBytes = new TextEncoder().encode(header);
    buf.set(headerBytes.subarray(0, Math.min(headerBytes.length, size)), 0);
    // 在第 1 段（64KiB 偏移之后）再注入一段确定性非零数据，保证至少 2 个数据段
    const firstDataChunk = SPARSE.chunkBytes;
    if (size > firstDataChunk) {
      const len = Math.min(4096, size - firstDataChunk);
      const data = new Uint8Array(len);
      let seed = (nonce ^ size) >>> 0;
      for (let i = 0; i < len; i++) {
        seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
        data[i] = (seed >>> 24) & 0xff || 1;
      }
      buf.set(data, firstDataChunk);
    }
    return new Blob([buf], { type: "application/octet-stream" });
  }

  // ------------------------------------------------------------- quota/archive
  async function refreshQuota() {
    const r = await api("/api/quota");
    if (!r.ok) return;
    const q = r.data;
    $("#q-limit").textContent = q.limit_human;
    $("#q-limit-bytes").textContent = `${q.limit_bytes.toLocaleString()} bytes`;
    $("#q-stored").textContent = q.stored_human;
    $("#q-stored-bytes").textContent = `${q.stored_bytes.toLocaleString()} bytes`;
    $("#q-reserved").textContent = q.reserved_human;
    $("#q-reserved-bytes").textContent = `${q.reserved_bytes.toLocaleString()} bytes`;
    $("#q-available").textContent = q.available_human;
    $("#q-available-bytes").textContent = `${q.available_bytes.toLocaleString()} bytes`;
    $("#legend-stored").textContent = q.stored_human;
    $("#legend-reserved").textContent = q.reserved_human;
    $("#legend-free").textContent = q.available_human;
    if ($("#q-stored-logical")) {
      $("#q-stored-logical").textContent = `${q.stored_logical_bytes.toLocaleString()} bytes 逻辑`;
    }
    const lp = q.limit_bytes > 0 ? (q.stored_bytes + q.reserved_bytes) / q.limit_bytes * 100 : 0;
    const sp = q.limit_bytes > 0 ? q.stored_bytes / q.limit_bytes * 100 : 0;
    const rp = q.limit_bytes > 0 ? q.reserved_bytes / q.limit_bytes * 100 : 0;
    $("#bar-stored").style.width = `${Math.min(100, sp)}%`;
    $("#bar-reserved").style.width = `${Math.min(100, rp)}%`;
    const bar = $("#quota-bar");
    bar.title = `已用 ${q.used_bytes.toLocaleString()} / ${q.limit_bytes.toLocaleString()} bytes（${lp.toFixed(1)}%）`;
    const availEl = $("#q-available");
    availEl.style.color = q.available_bytes < q.limit_bytes * 0.05 ? "var(--danger)" : "";
  }

  function actionButton(action, cid, label, cls, extra = "") {
    return `<button type="button" class="btn btn-sm ${cls}" data-action="${action}" data-cid="${cid}" ${extra}>${label}</button>`;
  }

  function renderArchive(data) {
    const host = $("#archive-groups");
    if (!data.groups || data.groups.length === 0) {
      host.innerHTML = `<div class="empty-hint">还没有任何归档组。使用上方表单上传，或在容器启动时查看自动播种的两个内置服务样例。</div>`;
      return;
    }
    host.innerHTML = data.groups.map((g) => {
      const c = g.canonical;
      const cStateBadge = c
        ? (c.state === "picked"
            ? `<span class="badge badge-muted">首份已取走 · 空间已释放</span>`
            : `<span class="badge badge-ok">★ 首份核验通过 · 已归档</span>`)
        : `<span class="badge badge-warn">组记录异常</span>`;
      const canonicalRow = c ? `
        <div class="record-row">
          <div class="record-icon canonical">${c.state === "picked" ? "📦" : "🗄️"}</div>
          <div class="record-main">
            <div class="record-title">
              <span>${escapeHtml(c.size_human)} 转储</span>
              ${c.sparse ? `<span class="badge badge-sparse">稀疏 · 占用 ${escapeHtml(c.charged_human)}</span>` : ""}
              <span class="badge ${c.state === "picked" ? "badge-muted" : "badge-ok"}">${c.state === "picked" ? "已取走" : "可交付"}</span>
              <span class="mono" title="${escapeHtml(c.sha256)}">SHA-256 ${escapeHtml(shortSha(c.sha256))}</span>
            </div>
            <div class="record-meta">
              <span>编号 <span class="mono">${escapeHtml(c.id.slice(0, 12))}</span></span>
              <span>核验归档于 ${fmtTime(c.archived_at || c.created_at)}</span>
              ${c.reporter ? `<span>上报人：${escapeHtml(c.reporter)}</span>` : ""}
              ${c.state === "picked" ? `<span class="picked-note">已于 ${fmtTime(c.picked_at)} 确认取走，载荷已删除并释放 ${escapeHtml(c.charged_human)}</span>` : ""}
            </div>
          </div>
          <div class="record-actions">
            ${c.state === "archived"
              ? `<a class="btn btn-sm btn-primary" href="${c.download_url}" download>⬇ 下载转储</a>
                 <button type="button" class="btn btn-sm btn-success" data-action="pickup" data-did="${c.id}" data-size="${c.charged_bytes}">✓ 确认取走并释放空间</button>`
              : `<span class="picked-note">该首份已交付取走</span>`}
          </div>
        </div>` : "";
      const dupRows = (g.duplicates || []).map((d) => `
        <div class="record-row">
          <div class="record-icon duplicate">⧉</div>
          <div class="record-main">
            <div class="record-title">
              <span>${escapeHtml(d.size_human)} 转储</span>
              <span class="badge badge-accent">重复 · 同组其余件</span>
              <span class="mono" title="${escapeHtml(d.sha256)}">SHA-256 ${escapeHtml(shortSha(d.sha256))}</span>
            </div>
            <div class="record-meta">
              <span>编号 <span class="mono">${escapeHtml(d.id.slice(0, 12))}</span></span>
              <span>核验于 ${fmtTime(d.created_at)}</span>
              ${d.reporter ? `<span>上报人：${escapeHtml(d.reporter)}</span>` : ""}
              <span class="muted">载荷核验后即弃，不占档案额度</span>
            </div>
          </div>
          <div class="record-actions">
            <span class="badge badge-muted">不交付</span>
          </div>
        </div>`).join("");
      return `
      <article class="group-card" id="${escapeHtml(g.anchor)}">
        <div class="group-head">
          <div class="group-name">
            <span class="service-chip">${escapeHtml(g.service_label)}</span>
            <code>${escapeHtml(g.service)}</code>
            <span style="color:var(--ink-faint)">/</span>
            <span class="group-build">${escapeHtml(g.build)}</span>
          </div>
          <div class="group-badges">
            ${cStateBadge}
            <span class="badge badge-info">本组 ${g.record_count} 件上报</span>
          </div>
        </div>
        ${canonicalRow}
        ${g.duplicates.length ? `<div class="dup-title">同组重复件（核验通过但首份已存在，仅登记展示）</div>${dupRows}` : ""}
      </article>`;
    }).join("");
  }

  async function refreshArchive() {
    const r = await api("/api/archive");
    if (r.ok) renderArchive(r.data);
  }

  async function refreshAll() {
    await Promise.allSettled([refreshQuota(), refreshArchive()]);
  }

  // ------------------------------------------------------------- upload cards
  const cards = new Map(); // cid -> controller
  let cardSeq = 0;

  class UploadCard {
    constructor(spec) {
      this.cid = `c${++cardSeq}-${Date.now().toString(36)}`;
      this.spec = spec; // {service, build, blob, fileName, chunkSize, delayMs, reporter, kind}
      this.uid = null;
      this.chunkSize = spec.chunkSize;
      this.chunkCount = 0;
      this.nextSeq = 0;
      this.bytesSent = 0;
      this.coveredBytes = 0;
      this.holeBytes = 0;
      this.holeCount = 0;
      this.holeSeqs = new Set();
      this.batchZeroSeqs = null;
      this.paused = false;
      this.aborted = false;
      this.busy = false;
      this.stage = "hashing"; // hashing | init | sending | completing | archived | duplicate | verify_failed | quota | error | aborted
      this.message = "正在计算 SHA-256…";
      this.errorDetail = null;
      this.result = null;
      this._gateResolve = null;
      this.el = document.createElement("div");
      this.el.className = "ucard";
      this.el.dataset.cid = this.cid;
      $("#upload-cards").prepend(this.el);
      cards.set(this.cid, this);
      $("#upload-empty")?.remove();
      updateUploadCount();
      this.render();
    }

    get totalBytes() { return this.spec.blob.size; }
    get isSparse() { return !!this.spec.sparse; }

    waitGate() {
      if (!this.paused) return Promise.resolve();
      return new Promise((resolve) => { this._gateResolve = resolve; });
    }
    releaseGate() {
      if (this._gateResolve) { const r = this._gateResolve; this._gateResolve = null; r(); }
    }

    // 读取第 seq 段并判定是否为全零段（稀疏模式下用空洞标记替代）
    async readSegment(seq) {
      const start = seq * this.chunkSize;
      const end = Math.min(start + this.chunkSize, this.totalBytes);
      if (!this.isSparse) {
        return { blob: this.spec.blob.slice(start, end), zero: false };
      }
      const buf = await this.spec.blob.slice(start, end).arrayBuffer();
      const u8 = new Uint8Array(buf);
      let zero = true;
      for (let i = 0; i < u8.length; i++) {
        if (u8[i] !== 0) { zero = false; break; }
      }
      return { blob: zero ? null : new Blob([buf]), zero, bytes: u8.length };
    }

    async start() {
      try {
        const sha = await sha256OfBlob(this.spec.blob);
        this.sha = sha;
        this.stage = "init";
        this.message = `已计算 SHA-256：${shortSha(sha)}，正在向服务器报备${this.isSparse ? "逻辑长度（稀疏）" : "总长度"}…`;
        this.render();

        const body = {
          service: this.spec.service,
          build: this.spec.build,
          size: this.totalBytes,
          sha256: sha,
          reporter: this.spec.reporter || null,
          note: this.spec.kind === "pair" ? "同组交错双发演练" : "网页上报",
        };
        if (this.isSparse) {
          body.sparse = true;
          if (this.spec.holeMode === "batch") {
            this.message = "正在扫描全零段并批量申报空洞…";
            this.render();
            const zeroSeqs = [];
            for (let seq = 0; seq < Math.ceil(this.totalBytes / this.chunkSize); seq++) {
              const seg = await this.readSegment(seq);
              if (seg.zero) zeroSeqs.push(seq);
            }
            body.hole_seqs = zeroSeqs;
            this.batchZeroSeqs = zeroSeqs;
          }
        } else {
          body.chunk_size = this.spec.chunkSize;
        }

        const init = await api("/api/uploads", { method: "POST", body });
        if (!init.ok) {
          this.handleRejection(init, "开传");
          return;
        }
        this.uid = init.data.upload_id;
        this.chunkSize = init.data.chunk_size;
        this.chunkCount = init.data.chunk_count;
        this.nextSeq = init.data.next_seq || 0;
        this.bytesSent = init.data.received_bytes || 0;
        this.coveredBytes = init.data.covered_bytes || 0;
        this.holeBytes = init.data.hole_bytes || 0;
        this.holeCount = init.data.hole_seq_count || 0;
        this.stage = "sending";
        this.holeSeqs = new Set(init.data.hole_seqs || []);
        this.message = this.isSparse
          ? `会话已建立（${this.chunkCount} 段 × ${humanBytes(this.chunkSize)}，${this.holeSeqs.size} 个空洞），开始分段发送`
          : `会话已建立（${this.chunkCount} 段），开始分段发送`;
        this.render();
        await this.sendLoop();
      } catch (err) {
        this.stage = "error";
        this.message = err.message || String(err);
        this.render();
        toast(`任务 ${this.spec.service}/${this.spec.build} 启动失败`, "error");
      }
    }

    handleRejection(resp, phase) {
      const d = resp.data || {};
      if (resp.status === 413 && d.error === "quota_exceeded") {
        this.stage = "quota";
        const q = d.quota || {};
        this.errorDetail = {
          phase,
          text: `${phase}被额度退回：${d.message || "容量不足"}`,
          quota: q,
          details: d.details || null,
        };
        this.message = this.errorDetail.text;
        toast(`额度不足：${this.spec.service}/${this.spec.build} ${phase}被退回`, "error", 6000);
        refreshQuota();
      } else {
        this.stage = "error";
        this.errorDetail = { phase, text: `${phase}失败（HTTP ${resp.status}）：${d.message || ""}` };
        this.message = this.errorDetail.text;
        toast(this.errorDetail.text, "error");
      }
      this.render();
      refreshAll();
    }

    async sendLoop() {
      while (this.nextSeq < this.chunkCount) {
        if (this.aborted) return;
        await this.waitGate();
        if (this.aborted) return;

        const seq = this.nextSeq;
        // 稀疏模式：批量申报时服务端已记空洞，跳过该段发送
        if (this.isSparse && this.holeSeqs.has(seq)) {
          this.nextSeq = seq + 1;
          this.render();
          continue;
        }

        const seg = await this.readSegment(seq);
        if (seg.zero) {
          this.busy = true;
          this.message = `第 ${seq + 1}/${this.chunkCount} 段全零 → 只传空洞标记…`;
          this.render();
          let hr;
          try {
            hr = await api(`/api/uploads/${this.uid}/holes/${seq}`, { method: "POST" });
          } catch (err) {
            this.busy = false;
            this.stage = "error";
            this.errorDetail = { phase: "hole", text: err.message || "空洞申报网络异常" };
            this.message = this.errorDetail.text;
            this.render();
            return;
          }
          this.busy = false;
          if (!hr.ok) { this.handleRejection(hr, "申报空洞"); return; }
          this.holeSeqs.add(seq);
          this.applyStatus(hr.data, seq, { data: 0 });
          if (this.spec.delayMs > 0) await sleep(this.spec.delayMs);
          continue;
        }

        const chunk = seg.blob || this.spec.blob.slice(seq * this.chunkSize,
          Math.min((seq + 1) * this.chunkSize, this.totalBytes));
        this.busy = true;
        this.message = `发送第 ${seq + 1}/${this.chunkCount} 段（${humanBytes(chunk.size)}）…`;
        this.render();

        let resp;
        try {
          resp = await api(`/api/uploads/${this.uid}/chunks/${seq}`, {
            method: "POST",
            body: chunk,
            raw: true,
          });
        } catch (err) {
          this.busy = false;
          this.stage = "error";
          this.errorDetail = { phase: "network", text: err.message || "分段发送网络异常" };
          this.message = this.errorDetail.text;
          this.render();
          return;
        }
        this.busy = false;

        if (!resp.ok) {
          this.handleRejection(resp, "接收分段");
          return;
        }

        // 以服务端账本为准推进（幂等重传也安全）
        this.applyStatus(resp.data, seq, { data: chunk.size });

        if (this.spec.delayMs > 0) await sleep(this.spec.delayMs);
      }
      await this.complete();
    }

    applyStatus(st, seq, local) {
      this.nextSeq = st.next_seq != null ? st.next_seq : seq + 1;
      this.bytesSent = st.received_bytes != null
        ? st.received_bytes : this.bytesSent + (local.data || 0);
      this.coveredBytes = st.covered_bytes != null ? st.covered_bytes : this.coveredBytes;
      this.holeBytes = st.hole_bytes != null ? st.hole_bytes : this.holeBytes;
      this.holeCount = st.hole_seq_count != null ? st.hole_seq_count : this.holeCount;
      this.render();
    }
    async complete() {
      this.stage = "completing";
      this.message = "全部分段到齐，服务端拼装并核验逻辑长度与 SHA-256（空洞按零值）…";
      this.render();
      const resp = await api(`/api/uploads/${this.uid}/complete`, { method: "POST" });
      if (!resp.ok) {
        if (resp.status === 422) {
          this.stage = "verify_failed";
          const det = resp.data?.details || {};
          this.errorDetail = {
            phase: "verify",
            text: `核验未通过：期望 ${det.expected_sha256?.slice(0, 16) || ""}… 实际 ${det.actual_sha256?.slice(0, 16) || ""}…`,
          };
          this.message = this.errorDetail.text;
          toast("转储核验失败，暂存已释放", "error", 6000);
        } else {
          this.stage = "error";
          this.errorDetail = { phase: "complete", text: `完成核验失败（HTTP ${resp.status}）：${resp.data?.message || ""}` };
          this.message = this.errorDetail.text;
        }
        this.render();
        refreshAll();
        return;
      }
      this.result = resp.data;
      this.stage = resp.data.result; // archived | duplicate
      this.coveredBytes = this.totalBytes;
      this.message =
        resp.data.result === "archived"
          ? `核验通过：成为该服务/构建的首份转储，已${this.isSparse ? "以稀疏空洞形式" : ""}入档`
          : "核验通过：同组已有首份，本件登记为重复（载荷已释放）";
      this.render();
      toast(
        resp.data.result === "archived"
          ? `✅ ${this.spec.service}/${this.spec.build} 首份转储已归档`
          : `⧉ ${this.spec.service}/${this.spec.build} 判定为同组重复`,
        resp.data.result === "archived" ? "success" : "warn",
        5000,
      );
      refreshAll();
    }

    async pause() {
      if (!this.uid || this.aborted) return;
      this.paused = true;
      this.stage = "paused";
      this.message = "已暂停：已收分段保留在暂存区并继续占用额度，可随时继续或断开";
      this.render();
      const r = await api(`/api/uploads/${this.uid}/pause`, { method: "POST" });
      if (!r.ok) toast(`暂停失败：${r.data?.message || r.status}`, "error");
    }

    async resume() {
      if (!this.uid || this.aborted) return;
      this.paused = false;
      this.stage = "sending";
      this.message = "继续发送…";
      this.releaseGate();
      this.render();
      const r = await api(`/api/uploads/${this.uid}/resume`, { method: "POST" });
      if (!r.ok) { toast(`继续失败：${r.data?.message || r.status}`, "error"); return; }
      // 若发送循环因错误停在半路，resume 也承担“重试”职责
      if (this.stage === "error" || this.stage === "quota") {
        this.errorDetail = null;
        this.stage = "sending";
        this.sendLoop();
      }
    }

    async retry() {
      if (!this.uid) { this.start(); return; }
      this.errorDetail = null;
      this.stage = "sending";
      // 先与服务端对齐进度
      const r = await api(`/api/uploads/${this.uid}`);
      if (r.ok) {
        this.nextSeq = r.data.next_seq;
        this.bytesSent = r.data.received_bytes;
        this.coveredBytes = r.data.covered_bytes != null ? r.data.covered_bytes : this.coveredBytes;
        this.holeBytes = r.data.hole_bytes != null ? r.data.hole_bytes : 0;
        this.holeCount = r.data.hole_seq_count != null ? r.data.hole_seq_count : 0;
        this.holeSeqs = new Set(r.data.hole_seqs || []);
        if (r.data.status === "aborted") { this.stage = "aborted"; this.render(); return; }
      }
      this.paused = false;
      this.releaseGate();
      this.render();
      this.sendLoop();
    }

    async disconnect() {
      this.aborted = true;
      this.paused = false;
      this.releaseGate();
      if (this.uid) {
        const r = await api(`/api/uploads/${this.uid}/abort`, { method: "POST", body: { reason: "web_disconnect" } });
        if (r.ok) {
          this.message = "已断开：会话终止，未入档的暂存空间已归还额度";
          toast(`已断开 ${this.spec.service}/${this.spec.build}，暂存空间已归还`, "warn");
        } else {
          this.message = `断开请求失败：${r.data?.message || r.status}`;
        }
      } else {
        this.message = "已取消（会话尚未建立）";
      }
      this.stage = "aborted";
      this.render();
      refreshAll();
    }

    dismiss() {
      this.el.remove();
      cards.delete(this.cid);
      updateUploadCount();
    }

    render() {
      // 逻辑进度按“已覆盖逻辑字节 / 逻辑总长”；稀疏件另示实际正文上传字节
      const covered = this.coveredBytes != null ? this.coveredBytes : this.bytesSent;
      const pct = this.totalBytes ? Math.min(100, (covered / this.totalBytes) * 100) : 0;
      const stageClass =
        this.stage === "archived" ? "is-done-archived"
        : this.stage === "duplicate" ? "is-done-duplicate"
        : this.stage === "quota" || this.stage === "error" || this.stage === "verify_failed" ? "is-error"
        : this.stage === "aborted" ? "is-aborted"
        : this.paused ? "is-paused" : "";
      this.el.className = `ucard ${stageClass}`;

      const statusBadge = this.statusBadgeHtml();
      const tags = [`<span class="badge badge-muted">${escapeHtml(this.spec.kind === "pair" ? "同组双发" : this.spec.kind === "file" ? "本地文件" : this.spec.kind === "sparse-sample" ? "稀疏样例" : "浏览器样例")}</span>`];
      if (this.isSparse) tags.push(`<span class="badge badge-sparse">稀疏 · 空洞 ${this.holeCount || 0} 段 / ${humanBytes(this.holeBytes || 0)}</span>`);
      if (this.sha) tags.push(`<span class="badge badge-ghost" style="background:#eef2f9;color:#51607a;border-color:#e3e8f2">SHA ${escapeHtml(shortSha(this.sha))}</span>`);
      tags.push(statusBadge);

      let actions = "";
      const cidAttr = `data-cid="${this.cid}"`;
      if (["hashing", "init", "sending", "completing", "paused"].includes(this.stage) && !this.aborted) {
        if (this.paused || this.stage === "paused") {
          actions += actionButton("resume", this.cid, "▶ 继续", "btn-primary btn-sm");
        } else {
          actions += actionButton("pause", this.cid, "⏸ 暂停", "btn-ghost btn-sm", this.busy ? "" : "");
        }
        actions += actionButton("disconnect", this.cid, "■ 断开（归还空间）", "btn-danger btn-sm");
      } else if (this.stage === "quota" || this.stage === "error") {
        actions += actionButton("retry", this.cid, "↻ 重试发送", "btn-primary btn-sm");
        actions += actionButton("disconnect", this.cid, "■ 断开并释放", "btn-danger btn-sm");
      } else if (this.stage === "verify_failed") {
        actions += actionButton("dismiss", this.cid, "移除卡片", "btn-ghost btn-sm");
      } else if (this.stage === "archived") {
        const did = this.result?.dump?.id || this.uid;
        actions += `<a class="btn btn-sm btn-primary" href="/api/dumps/${did}/download" download>⬇ 下载首份</a>`;
        actions += `<a class="btn btn-sm btn-ghost" href="#${this.groupAnchor()}">查看归档组</a>`;
        actions += actionButton("dismiss", this.cid, "收起", "btn-ghost btn-sm");
      } else if (this.stage === "duplicate") {
        actions += `<a class="btn btn-sm btn-ghost" href="#${this.groupAnchor()}">查看重复登记</a>`;
        actions += actionButton("dismiss", this.cid, "收起", "btn-ghost btn-sm");
      } else if (this.stage === "aborted") {
        actions += actionButton("dismiss", this.cid, "移除卡片", "btn-ghost btn-sm");
      }

      let alertHtml = "";
      if (this.errorDetail) {
        const q = this.errorDetail.quota;
        let extra = "";
        if (q) {
          extra = ` 当前额度：实存 ${humanBytes(q.stored_bytes)} / 预留 ${humanBytes(q.reserved_bytes)} / 可用 ${humanBytes(q.available_bytes)}（上限 ${humanBytes(q.limit_bytes)}）。`;
        }
        alertHtml = `<div class="ucard-alert alert-danger">${escapeHtml(this.errorDetail.text)}${escapeHtml(extra)}</div>`;
      } else if (this.stage === "quota") {
        alertHtml = `<div class="ucard-alert alert-danger">${escapeHtml(this.message)}</div>`;
      } else if (this.stage === "archived") {
        alertHtml = `<div class="ucard-alert alert-ok">✅ ${escapeHtml(this.message)}</div>`;
      } else if (this.stage === "duplicate") {
        alertHtml = `<div class="ucard-alert alert-warn">⧉ ${escapeHtml(this.message)}</div>`;
      } else if (this.stage === "aborted") {
        alertHtml = `<div class="ucard-alert alert-warn">${escapeHtml(this.message)}</div>`;
      } else if (this.paused) {
        alertHtml = `<div class="ucard-alert alert-warn">⏸ ${escapeHtml(this.message)}</div>`;
      }

      this.el.innerHTML = `
        <div class="ucard-head">
          <div>
            <div class="ucard-title"><span class="svc">${escapeHtml(serviceBySlug.get(this.spec.service)?.label || this.spec.service)}</span>
              <code>${escapeHtml(this.spec.service)}</code> / <strong>${escapeHtml(this.spec.build)}</strong></div>
            <div class="ucard-meta">${escapeHtml(this.spec.fileName || "sample-blob")} · ${humanBytes(this.totalBytes)} · 分段 ${this.chunkCount || "?"} 段 × ${humanBytes(this.chunkSize)}</div>
          </div>
          <div class="ucard-tags">${tags.join("")}</div>
        </div>
        <div class="progress"><i style="width:${pct.toFixed(1)}%"></i></div>
        <div class="ucard-foot">
          <span class="ucard-pct">${pct.toFixed(1)}% · 逻辑已覆盖 ${humanBytes(covered)} / ${humanBytes(this.totalBytes)}
            ${this.isSparse ? `· 实际正文已传 ${humanBytes(this.bytesSent || 0)}（节省 ${humanBytes(Math.max(0, (this.holeBytes || 0)))} 空洞）` : `· 已发 ${humanBytes(this.bytesSent)} / ${humanBytes(this.totalBytes)}`}
            ${this.chunkCount ? `· 第 ${Math.min(this.nextSeq + (this.stage === "sending" && this.busy ? 1 : 0), this.chunkCount)} / ${this.chunkCount} 段` : ""}
          </span>
          <div class="ucard-actions">${actions}</div>
        </div>
        ${alertHtml}
        ${this.stage === "hashing" || this.stage === "init" || this.stage === "completing" || (this.stage === "sending" && this.busy)
          ? `<div class="ucard-alert alert-info"><span class="spinner"></span> ${escapeHtml(this.message)}</div>`
          : !this.errorDetail && this.stage !== "archived" && this.stage !== "duplicate" && this.stage !== "aborted" && !this.paused
            ? `<div class="ucard-alert alert-info">${escapeHtml(this.message)}</div>` : ""}
      `;
    }

    groupAnchor() {
      return `group-${this.spec.service}-${this.spec.build}`;
    }

    statusBadgeHtml() {
      const map = {
        hashing: ["badge-info", "计算哈希"],
        init: ["badge-info", "报备中"],
        sending: ["badge-info", "传输中"],
        paused: ["badge-warn", "已暂停"],
        completing: ["badge-info", "核验中"],
        archived: ["badge-ok", "★ 已归档首份"],
        duplicate: ["badge-accent", "重复件"],
        verify_failed: ["badge-danger", "核验失败"],
        quota: ["badge-danger", "额度退回"],
        error: ["badge-danger", "出错"],
        aborted: ["badge-muted", "已断开"],
      };
      const [cls, text] = map[this.stage] || ["badge-muted", this.stage];
      return `<span class="badge ${cls}">${text}</span>`;
    }
  }

  function updateUploadCount() {
    const n = cards.size;
    $("#upload-count").textContent = `${n} 个任务`;
  }

  // 事件委托：卡片按钮
  $("#upload-cards").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("button[data-action]");
    if (!btn) return;
    const card = cards.get(btn.dataset.cid);
    if (!card) return;
    const action = btn.dataset.action;
    btn.disabled = true;
    try {
      if (action === "pause") await card.pause();
      else if (action === "resume") await card.resume();
      else if (action === "retry") await card.retry();
      else if (action === "disconnect") await card.disconnect();
      else if (action === "dismiss") card.dismiss();
    } finally {
      btn.disabled = false;
    }
  });

  // 归档区事件委托：确认取走
  $("#archive-groups").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("button[data-action='pickup']");
    if (!btn) return;
    const did = btn.dataset.did;
    const size = Number(btn.dataset.size || 0);
    if (!window.confirm(`确认值班员已下载并取走该转储？\n确认后将删除档案载荷，释放 ${humanBytes(size)} 实存额度，记录保留备查。`)) return;
    btn.disabled = true;
    const r = await api(`/api/dumps/${did}/pickup`, { method: "POST" });
    if (r.ok) {
      toast(`已确认取走，删除载荷并释放 ${humanBytes(size)} 档案空间`, "success");
      await refreshAll();
    } else {
      toast(`确认取走失败：${r.data?.message || r.status}`, "error", 6000);
      btn.disabled = false;
    }
  });

  // ------------------------------------------------------------- form wiring
  const serviceInput = $("#service");
  const buildInput = $("#build");
  const buildDatalist = $("#build-options");
  const serviceHint = $("#service-hint");

  function syncBuildOptions() {
    const svc = serviceBySlug.get(serviceInput.value.trim());
    buildDatalist.innerHTML = (svc?.suggested_builds || []).map((b) => `<option value="${escapeHtml(b)}"></option>`).join("");
    if (svc) serviceHint.textContent = `${svc.label}：${svc.description}`;
  }
  serviceInput.addEventListener("change", syncBuildOptions);
  serviceInput.addEventListener("input", syncBuildOptions);
  syncBuildOptions();

  $("#btn-unique-build").addEventListener("click", () => {
    const d = new Date();
    const p = (n) => String(n).padStart(2, "0");
    buildInput.value = `drill-${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}-${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}`;
  });

  const sourceMode = $("#source-mode");
  const fileField = $("#file-field");
  const sampleField = $("#sample-field");
  const sparseToggle = $("#sparse-mode");
  const sparseHoleMode = $("#sparse-hole-mode");
  sourceMode.addEventListener("change", () => {
    const mode = sourceMode.value;
    fileField.hidden = mode !== "file";
    sampleField.hidden = mode === "file";
    if (mode === "sparse-sample") sparseToggle.checked = true;
    syncChunkControls();
  });
  sparseToggle.addEventListener("change", syncChunkControls);

  // 稀疏模式下分段固定 64KiB（末段按实长），普通分段选择器不可用
  function syncChunkControls() {
    const sparse = sparseToggle.checked;
    sparseHoleMode.disabled = !sparse;
    const chunkSel = $("#chunk-size");
    chunkSel.disabled = sparse;
    if (sparse) chunkSel.value = String(SPARSE.chunkBytes);
  }

  function readFormSpec(kind) {
    const service = serviceInput.value.trim();
    const build = buildInput.value.trim();
    if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(service)) {
      toast("服务标识非法：仅限字母数字与 . _ -，且以字母/数字开头", "error");
      return null;
    }
    if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(build)) {
      toast("构建号非法：仅限字母数字与 . _ -，且以字母/数字开头", "error");
      return null;
    }
    return {
      service, build,
      chunkSize: Number($("#chunk-size").value),
      delayMs: Number($("#chunk-delay").value),
      reporter: $("#reporter").value.trim() || null,
      kind,
    };
  }

  async function specFromForm(kind) {
    const base = readFormSpec(kind);
    if (!base) return null;
    const sparse = sparseToggle.checked;
    if (sparse && sourceMode.value === "file") {      const file = $("#file-input").files[0];
      if (!file) { toast("请先选择转储文件", "warn"); return null; }
      if (file.size > SPARSE.maxBytes) {
        toast(`稀疏上报逻辑大小 ${humanBytes(file.size)} 超过上限 ${SPARSE.maxHuman}`, "error");
        return null;
      }
      return { ...base, sparse: true, holeMode: sparseHoleMode.value || "stream",
        chunkSize: SPARSE.chunkBytes, blob: file, fileName: file.name };
    }
    if (sourceMode.value === "file") {
      const file = $("#file-input").files[0];
      if (!file) { toast("请先选择转储文件，或把来源切回“生成内置样例”", "warn"); return null; }
      return { ...base, blob: file, fileName: file.name };
    }
    const size = Number($("#sample-size").value);
    const nonce = Math.floor(Math.random() * 1e9);
    if (sparse) {
      if (size > SPARSE.maxBytes) {
        toast(`稀疏上报逻辑大小 ${humanBytes(size)} 超过上限 ${SPARSE.maxHuman}`, "error");
        return null;
      }
      const blob = makeSparseSampleBlob(base.service, base.build, size, nonce);
      return { ...base, sparse: true, holeMode: sparseHoleMode.value || "stream",
        chunkSize: SPARSE.chunkBytes, blob,
        fileName: `sparse-${base.service}-${base.build}-${size}B.bin` };
    }
    const blob = makeSampleBlob(base.service, base.build, size, nonce);
    return { ...base, blob, fileName: `sample-${base.service}-${base.build}-${size}B.bin` };
  }

  $("#upload-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const spec = await specFromForm("single");
    if (!spec) return;
    const card = new UploadCard(spec);
    card.start();
  });

  $("#btn-pair").addEventListener("click", async () => {
    const base = readFormSpec("pair");
    if (!base) return;
    // 交错双发：同服务、同构建、等长但内容不同的两份样例，使用小分段 + 短延迟
    const size = Number($("#sample-size").value);
    const sparse = sparseToggle.checked;
    const mk = sparse ? makeSparseSampleBlob : makeSampleBlob;
    const blobA = mk(base.service, base.build, size, 0xA11A);
    const blobB = mk(base.service, base.build, size, 0xB22B);
    const common = sparse
      ? { kind: "pair", sparse: true, holeMode: "stream", chunkSize: SPARSE.chunkBytes, delayMs: 40 }
      : { kind: "pair", chunkSize: 65536, delayMs: 40 };
    const specA = { ...base, ...common, blob: blobA, fileName: `pair-A-${size}B.bin` };
    const specB = { ...base, ...common, blob: blobB, fileName: `pair-B-${size}B.bin` };
    const cardA = new UploadCard(specA);
    const cardB = new UploadCard(specB);
    cardA.start();
    cardB.start();
    toast("已并行发起同组两份上报：它们会竞争同一 (服务, 构建) 的首份名额", "info", 5000);
  });

  // ------------------------------------------------------------- refresh loops
  $("#btn-refresh").addEventListener("click", refreshAll);
  $("#btn-refresh-2").addEventListener("click", refreshAll);

  setInterval(() => {
    if ($("#auto-refresh").checked) refreshAll();
  }, 3000);

  // 心跳：页面开着时每 15s 为所有未结束会话续命（关页/断网后由服务端 reaper 回收）
  setInterval(() => {
    for (const card of cards.values()) {
      if (card.uid && !["archived", "duplicate", "failed", "aborted", "verify_failed"].includes(card.stage)) {
        api(`/api/uploads/${card.uid}/heartbeat`, { method: "POST" }).catch(() => {});
      }
    }
  }, 15000);

  // 健康徽标
  async function refreshHealth() {
    const r = await api("/healthz");
    const badge = $("#health-badge");
    if (r.ok) {
      badge.className = "badge badge-ok";
      badge.textContent = `● 服务正常 · 上限 ${r.data.quota.limit_human}`;
    } else {
      badge.className = "badge badge-danger";
      badge.textContent = "● 服务异常";
    }
  }

  // 启动
  refreshHealth();
  refreshAll();
  setInterval(refreshHealth, 10000);
})();
