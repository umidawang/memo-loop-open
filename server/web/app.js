(() => {
  const $ = (id) => document.getElementById(id);
  const audioEl = $("audioEl");

  // 分类由用户在「设置 → 选项卡」里定，启动时从 /api/tabs 取
  const MEDIA = "媒体外放";
  const DOMAIN_META = {};
  let MAIN_DOMAINS = [];
  const WEEKDAYS_CN = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

  const state = {
    view: "daily",
    mode: "full_consume",
    retainPct: 99,
    filter: "all",
    catFilter: "all",
    domainFilter: "all",
    todoFilter: "open",
    cols: 2,
    recordings: [],
    days: [],
    dayMap: {},
    selectedDate: null,
    calYear: new Date().getFullYear(),
    calMonth: new Date().getMonth() + 1, // 1..12
    calInitialized: false,
    detailName: null,
    currentAudio: null,
    speeds: [1.0, 1.25, 1.5, 2.0],
    speedIdx: 0,
    formInitialized: false,
    wasBusy: false,
    wasAsrBusy: false,
    searchTimer: null,
    workDiary: null,
    owner: null,
    phoneRev: null,
    ownerPending: null,
    lastState: null,
  };

  // ---------- Helpers ----------
  function escHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  /** 分类小标签：底色、文字都从用户选的那个颜色推出来 */
  function catPill(cat, extra = "") {
    return `<span class="pill pill-cat" style="--c:${domainColor(cat)};${extra}">${escHtml(cat)}</span>`;
  }

  function domainColor(cat) {
    return DOMAIN_META[cat] || "#a5a198";
  }

  function fmtBytes(n) {
    if (!n || n <= 0) return "0 B";
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / 1048576).toFixed(2)} MB`;
  }

  function fmtDuration(sec) {
    if (!sec || sec <= 0) return "00:00";
    const s = Math.floor(sec);
    const m = Math.floor(s / 60);
    const r = s % 60;
    const h = Math.floor(m / 60);
    if (h > 0) return `${h}:${String(m % 60).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
    return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
  }

  function fmtDurHuman(sec) {
    if (!sec || sec < 60) return `${Math.max(1, Math.round(sec || 0))}秒`;
    const m = Math.round(sec / 60);
    return `${m}分钟`;
  }

  function fmtClock(tsSec) {
    if (!tsSec) return "--:--";
    const d = new Date(tsSec * 1000);
    const p = (v) => String(v).padStart(2, "0");
    return `${p(d.getHours())}:${p(d.getMinutes())}`;
  }

  function secToTimeInput(sec) {
    const s = Math.max(0, Math.min(86399, Math.floor(sec || 0)));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}`;
  }

  function timeInputToSec(val) {
    if (!val || !val.includes(":")) return 0;
    const [hh, mm] = val.split(":").map((x) => parseInt(x, 10) || 0);
    return hh * 3600 + mm * 60;
  }

  function formatDateHeading(dateStr) {
    if (!dateStr) return { title: "暂无记录", sub: "" };
    const [y, m, d] = dateStr.split("-").map(Number);
    const dt = new Date(y, m - 1, d);
    const now = new Date();
    const todayStr = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
    const wd = WEEKDAYS_CN[dt.getDay()];
    const prefix = dateStr === todayStr ? "今天 · " : `${y}年 · `;
    return { title: `${m}月${d}日`, sub: `${prefix}${wd}` };
  }

  function renderMarkdownSimple(md) {
    const safe = escHtml(md || "");
    const lines = safe.split("\n");
    let html = "";
    let inList = false;
    for (const raw of lines) {
      const ln = raw.trim();
      if (!ln) {
        if (inList) { html += "</ul>"; inList = false; }
        continue;
      }
      const fmt = (s) => s
        .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
        .replace(/`([^`]+)`/g, "<code>$1</code>");
      if (ln.startsWith("### ")) {
        if (inList) { html += "</ul>"; inList = false; }
        html += `<h3>${fmt(ln.slice(4))}</h3>`;
      } else if (ln.startsWith("## ")) {
        if (inList) { html += "</ul>"; inList = false; }
        html += `<h2>${fmt(ln.slice(3))}</h2>`;
      } else if (ln.startsWith("# ")) {
        if (inList) { html += "</ul>"; inList = false; }
        html += `<h2>${fmt(ln.slice(2))}</h2>`;
      } else if (ln.startsWith("- ")) {
        if (!inList) { html += "<ul>"; inList = true; }
        html += `<li>${fmt(ln.slice(2))}</li>`;
      } else if (ln.startsWith("&gt; ")) {
        if (inList) { html += "</ul>"; inList = false; }
        html += `<div class="bt-note" style="margin:4px 0;">${fmt(ln.slice(5))}</div>`;
      } else {
        if (inList) { html += "</ul>"; inList = false; }
        html += `<p style="margin:4px 0;">${fmt(ln)}</p>`;
      }
    }
    if (inList) html += "</ul>";
    return html || `<div class="bt-note">暂无内容</div>`;
  }

  function isTextOnly(it) {
    return !it || it.kind === "imported_md" || !String(it.name || "").endsWith(".wav");
  }

  function asrPillHtml(it) {
    if (isTextOnly(it)) return `<span class="pill pill-mute">外部导入</span>`;
    const st = it.transcript_status || "none";
    if (st === "done") return `<span class="pill pill-emerald">已转写</span>`;
    if (st === "running") return `<span class="pill pill-amber">转写中</span>`;
    if (st === "queued") return `<span class="pill pill-amber">排队中</span>`;
    if (st === "empty") return `<span class="pill pill-mute">静音</span>`;
    if (st === "error") return `<span class="pill pill-rose">转写失败</span>`;
    return `<span class="pill pill-mute">未转写</span>`;
  }

  async function api(url, method = "GET", body = null) {
    const opts = { method, headers: {} };
    if (body !== null) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(url, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  function showBanner(type, text) {
    const b = $("statusBanner");
    b.className = `status-banner visible ${type}`;
    $("bannerText").textContent = text;
  }

  function hideBanner() {
    $("statusBanner").className = "status-banner";
  }

  // ---------- View Switching ----------
  function switchView(view) {
    state.view = view;
    document.querySelectorAll("#primaryNav .nav-pill").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === view);
    });
    document.querySelectorAll(".view-pane").forEach((pane) => {
      pane.classList.toggle("active", pane.id === `view-${view}`);
    });
    if (view === "workdiary") loadWorkDiary();
    if (view === "todos") renderGlobalTodos();
    if (view === "settings") loadAiSettings();
  }

  document.querySelectorAll("#primaryNav .nav-pill").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });

  // ---------- Waveform Timeline ----------
  function buildTimelineHtml(it, isCurrent, progressFrac) {
    const tl = it.timeline;
    const dur = Number(it.duration_sec || 0);
    if (!tl || !Array.isArray(tl.levels) || !tl.levels.length) {
      return `<div class="rec-timeline"><div class="tl-meta"><span>暂无波形</span></div></div>`;
    }
    const n = tl.levels.length;
    const barsHtml = tl.levels.map((lvl, idx) => {
      const isVoiced = Boolean(tl.voiced && tl.voiced[idx]);
      const hPct = isVoiced ? Math.max(24, lvl) : Math.max(12, Math.min(22, Math.round(lvl * 0.4)));
      const passed = isCurrent && (idx / n) <= progressFrac;
      return `<span class="tl-bar${isVoiced ? " voiced" : ""}${passed ? " passed" : ""}" style="height:${hPct}%"></span>`;
    }).join("");
    const vPct = Number(tl.voiced_pct || 0);
    const vSec = Number(tl.voiced_sec || 0);
    const summaryText = vPct > 0 ? `有声 ${fmtDuration(vSec)} (${vPct}%)` : `静音`;
    const headLeft = isCurrent ? `${Math.max(0, Math.min(100, progressFrac * 100)).toFixed(2)}%` : "0%";
    return `
      <div class="rec-timeline">
        <div class="tl-track" data-action="seek-timeline" data-name="${escHtml(it.name)}">
          ${barsHtml}
          <div class="tl-playhead" style="left:${headLeft}; display:${isCurrent ? "block" : "none"}"></div>
          <div class="tl-hover-tip">00:00</div>
        </div>
        <div class="tl-meta">
          <span class="tl-summary ${vPct > 0 ? "has-voice" : ""}">${summaryText}</span>
          <span>${fmtDuration(dur)}</span>
        </div>
      </div>
    `;
  }

  function currentFracFor(name) {
    if (!state.currentAudio || state.currentAudio.name !== name) return 0;
    const dur = Number.isFinite(audioEl.duration) && audioEl.duration > 0
      ? audioEl.duration
      : (state.currentAudio.duration_sec || 0);
    return dur > 0 ? Math.max(0, Math.min(1, (audioEl.currentTime || 0) / dur)) : 0;
  }

  function updateRowPlayheads(frac) {
    if (!state.currentAudio) return;
    const name = state.currentAudio.name;
    document.querySelectorAll(`.tl-track[data-name="${CSS.escape(name)}"]`).forEach((track) => {
      const head = track.querySelector(".tl-playhead");
      if (head) {
        head.style.display = "block";
        head.style.left = `${Math.max(0, Math.min(100, frac * 100)).toFixed(2)}%`;
      }
      const bars = track.querySelectorAll(".tl-bar");
      const n = bars.length;
      bars.forEach((b, i) => b.classList.toggle("passed", (i / n) <= frac));
    });
    if (state.detailName === name) {
      const cur = audioEl.currentTime || 0;
      document.querySelectorAll("#detailTranscriptList .seg-row").forEach((el) => {
        const s = parseFloat(el.dataset.start || "0");
        const e = parseFloat(el.dataset.end || "0");
        el.classList.toggle("active-seg", cur >= s && cur <= e + 0.35);
      });
    }
  }

  function refreshPlayIcons() {
    const playingName = state.currentAudio && !audioEl.paused ? state.currentAudio.name : null;
    document.querySelectorAll("[data-card-name]").forEach((card) => {
      const isCur = state.currentAudio && card.dataset.cardName === state.currentAudio.name;
      const isPlay = playingName && card.dataset.cardName === playingName;
      card.classList.toggle("playing", Boolean(isPlay));
      const btn = card.querySelector("[data-action='play']");
      if (btn) btn.textContent = isPlay ? "❚❚" : "▶";
      if (!isCur) {
        const head = card.querySelector(".tl-playhead");
        if (head) head.style.display = "none";
      }
    });
  }

  function playRecording(name, seekSecOrFrac = null, isAbsoluteSec = false) {
    const item = state.recordings.find((x) => x.name === name)
      || state.days.flatMap((d) => d.recordings || []).find((x) => x.name === name);
    if (!item) return;

    const sameTrack = state.currentAudio && state.currentAudio.name === name;
    if (sameTrack && seekSecOrFrac === null) {
      if (audioEl.paused) audioEl.play();
      else audioEl.pause();
      refreshPlayIcons();
      return;
    }

    const durHint = Number(item.duration_sec || 0);
    const calcT = (d) => {
      if (seekSecOrFrac === null) return 0;
      if (isAbsoluteSec) return Math.max(0, Math.min(d || durHint, seekSecOrFrac));
      return Math.max(0, Math.min(d || durHint, seekSecOrFrac * (d || durHint)));
    };

    if (sameTrack && seekSecOrFrac !== null) {
      const d = Number.isFinite(audioEl.duration) && audioEl.duration > 0 ? audioEl.duration : durHint;
      const t = calcT(d);
      audioEl.currentTime = t;
      if (audioEl.paused) audioEl.play().catch(() => {});
      if (d > 0) updateRowPlayheads(t / d);
      refreshPlayIcons();
      return;
    }

    state.currentAudio = item;
    audioEl.src = `/audio/${encodeURIComponent(item.name)}`;
    audioEl.playbackRate = state.speeds[state.speedIdx];
    if (seekSecOrFrac !== null) {
      const applySeek = () => {
        const d = Number.isFinite(audioEl.duration) && audioEl.duration > 0 ? audioEl.duration : durHint;
        const t = calcT(d);
        audioEl.currentTime = t;
        if (d > 0) updateRowPlayheads(t / d);
      };
      if (audioEl.readyState >= 1) applySeek();
      else audioEl.addEventListener("loadedmetadata", applySeek, { once: true });
    }
    audioEl.play().catch(() => {});

    $("playerBar").classList.add("visible");
    $("playerName").textContent = item.title || item.name;
    $("playerMeta").textContent = `${fmtDuration(item.duration_sec)} · ${item.category || "未分类"}`;
    $("playerDownloadBtn").href = `/audio/${encodeURIComponent(item.name)}?dl=1`;
    refreshPlayIcons();
  }

  // ---------- Monthly Calendar with Proportional Multi-Color Circle Dots (By Duration!) ----------
  function buildProportionalDots(dayObj) {
    if (!dayObj || !dayObj.recordings || !dayObj.recordings.length) return { html: "", tip: "" };
    const weights = {};
    const catDurs = dayObj.category_durations || {};
    const hasDurMap = Object.keys(catDurs).length > 0;
    if (hasDurMap) {
      for (const [c, sec] of Object.entries(catDurs)) {
        if (MAIN_DOMAINS.includes(c) && sec > 0) {
          weights[c] = (weights[c] || 0) + Number(sec);
        }
      }
    } else {
      for (const r of dayObj.recordings) {
        const c = r.category || "未分类";
        if (MAIN_DOMAINS.includes(c)) {
          weights[c] = (weights[c] || 0) + Math.max(30, Number(r.duration_sec || 0));
        }
      }
    }
    let entries = Object.entries(weights).sort((a, b) => b[1] - a[1]);
    // 如果当天还没有分到自己的分类（例如刚同步尚未转写），显示一个暖灰/苔藓小圆点
    if (!entries.length) {
      const anyMedia = dayObj.recordings.some((r) => r.category === MEDIA);
      const col = anyMedia ? domainColor(MEDIA) : "#a5a198";
      return {
        html: `<span class="cal-dot" style="width:7px;height:7px;background:${col};"></span>`,
        tip: `${dayObj.date_str}：${dayObj.count} 条录音`,
      };
    }

    const totalSec = entries.reduce((acc, [, v]) => acc + v, 0);
    const maxV = entries[0][1];
    // 最多 4 个圆形色块，按时长占比缩放直径（最大 11px，最小 5px）
    const dotsHtml = entries.slice(0, 4).map(([cat, sec]) => {
      const ratio = sec / maxV;
      const size = Math.round(5 + ratio * 6); // 5px .. 11px
      return `<span class="cal-dot" style="width:${size}px;height:${size}px;background:${domainColor(cat)};" title="${escHtml(cat)} ${fmtDurHuman(sec)}"></span>`;
    }).join("");

    const tipParts = entries.map(([cat, sec]) => `${cat} ${fmtDurHuman(sec)}`).join(" · ");
    return {
      html: dotsHtml,
      tip: `${dayObj.date_str}（总 ${fmtDurHuman(totalSec)}）：${tipParts}`,
    };
  }

  function renderCalendar() {
    const y = state.calYear;
    const m = state.calMonth;
    $("calMonthTitle").textContent = `${y} 年 ${m} 月`;

    const firstDay = new Date(y, m - 1, 1);
    const daysInMonth = new Date(y, m, 0).getDate();
    // Monday-first offset (Mon=0 .. Sun=6)
    const startOffset = (firstDay.getDay() + 6) % 7;

    const cells = [];
    for (let i = 0; i < startOffset; i++) {
      cells.push(`<div class="cal-cell empty"></div>`);
    }
    for (let d = 1; d <= daysInMonth; d++) {
      const dStr = `${y}-${String(m).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
      const dayObj = state.dayMap[dStr];
      const isSelected = state.selectedDate === dStr;
      const hasData = Boolean(dayObj && dayObj.count > 0);
      const { html: dotsHtml, tip } = buildProportionalDots(dayObj);
      const cntHtml = hasData ? `<span class="cal-cnt">${dayObj.count}篇</span>` : `<span class="cal-cnt">&nbsp;</span>`;
      cells.push(`
        <button class="cal-cell ${hasData ? "has-data" : ""} ${isSelected ? "selected" : ""}"
                data-action="pick-day" data-date="${dStr}" title="${escHtml(tip || dStr)}" type="button">
          <span class="cal-num">${d}</span>
          <span class="cal-dots">${dotsHtml}</span>
          ${cntHtml}
        </button>
      `);
    }
    $("calGrid").innerHTML = cells.join("");
  }

  // ---------- Full-Day Colored Activity Ribbon (08:00 - 22:00) ----------
  function renderDayRibbon(recs) {
    const slots = 56; // 14 hours * 4 (15-min slots from 08:00 to 22:00)
    const slotColors = new Array(slots).fill("");
    for (const r of (recs || [])) {
      const ts = r.start_ts || r.mtime;
      if (!ts) continue;
      const dt = new Date(ts * 1000);
      const startMin = dt.getHours() * 60 + dt.getMinutes();
      const durMin = Math.max(8, Math.ceil((r.duration_sec || 60) / 60));
      const endMin = startMin + durMin;
      const col = domainColor(r.category);
      for (let i = 0; i < slots; i++) {
        const s0 = 8 * 60 + i * 15;
        const s1 = s0 + 15;
        if (endMin > s0 && startMin < s1) {
          slotColors[i] = col;
        }
      }
    }
    $("dayActivityRibbon").innerHTML = slotColors
      .map((c) => `<span class="ribbon-seg" style="${c ? `background:${c};` : ""}"></span>`)
      .join("");
  }

  // ---------- View 1: Daily Journal Render ----------
  function renderDaily() {
    renderCalendar();

    const day = state.dayMap[state.selectedDate] || state.days[0] || null;
    if (!day) {
      $("digestDateTitle").textContent = "暂无记录";
      $("digestWeekdaySub").textContent = "请先从手环拉取录音";
      $("digestCountLabel").textContent = "0 篇";
      $("digestMetaSub").textContent = "--";
      $("digestSummaryBody").textContent = "暂无本地录音记录。点击右上角「拉取手环录音」开始使用。";
      $("dayActivityRibbon").innerHTML = "";
      $("dayRecList").innerHTML = `<div class="empty-state">该日期暂无录音记录</div>`;
      return;
    }

    const head = formatDateHeading(day.date_str);
    $("digestDateTitle").textContent = head.title;
    $("digestWeekdaySub").textContent = head.sub;

    const allRecs = day.recordings || [];
    // Update domain counts on the 1st-level colored tag bar
    const counts = Object.fromEntries([...MAIN_DOMAINS, MEDIA].map((c) => [c, 0]));
    for (const r of allRecs) {
      const c = r.category || "未分类";
      if (c in counts) counts[c] += 1;
    }
    document.querySelectorAll("[data-domain-cnt]").forEach((el) => {
      const k = el.dataset.domainCnt;
      el.textContent = counts[k] ? `·${counts[k]}` : "";
    });

    const filtered = state.domainFilter === "all"
      ? allRecs
      : allRecs.filter((r) => (r.category || "未分类") === state.domainFilter);

    $("digestCountLabel").textContent = `${filtered.length} 篇${state.domainFilter !== "all" ? `（${state.domainFilter}）` : ""}`;
    $("digestMetaSub").textContent = `共 ${day.count} 段 · 已转写 ${day.transcribed_count} 段 · 总时长 ${fmtDuration(day.total_duration_sec)}`;

    const digest = day.digest;
    $("digestSummaryBody").textContent = digest && digest.summary_md
      ? digest.summary_md
      : "点击右上角「一键转写全部」即可自动生成当日分类摘要。";

    renderDayRibbon(filtered);

    const listEl = $("dayRecList");
    listEl.className = `timeline-list ${state.cols === 2 ? "cols-2" : ""}`;

    if (!filtered.length) {
      listEl.innerHTML = `<div class="empty-state">当天「${escHtml(state.domainFilter)}」下暂无记录，试试切回「全部」查看。</div>`;
      return;
    }

    // Reverse chronological within the day (matching screenshot: 18:05 at top -> 15:02 below)
    const ordered = [...filtered].reverse();
    listEl.innerHTML = ordered.map((it) => {
      const ts = it.start_ts || it.mtime;
      const startClk = fmtClock(ts);
      const endClk = ts && it.duration_sec ? fmtClock(ts + it.duration_sec) : "";
      const cat = it.category || "未分类";
      const dotCol = domainColor(cat);
      const isCur = state.currentAudio && state.currentAudio.name === it.name;
      const isPlay = isCur && !audioEl.paused;
      const frac = currentFracFor(it.name);
      const title = it.title || (it.transcript_status === "done" ? (it.transcript_text || "").slice(0, 24) : it.name);
      const summary = it.summary || (it.transcript_status === "done" ? (it.transcript_text || "").slice(0, 90) : "尚未转写，点击「一键转写全部」或进入详情转写。");

      const textOnly = isTextOnly(it);
      const footHtml = textOnly
        ? ""
        : `<div class="memo-card-foot">
              <button class="play-circle" data-action="play" data-name="${escHtml(it.name)}" type="button" title="播放/暂停">${isPlay ? "❚❚" : "▶"}</button>
              ${buildTimelineHtml(it, isCur, frac)}
            </div>`;

      return `
        <div class="tl-item">
          <div class="tl-rail">
            <span class="tl-time-start">${startClk}</span>
            ${endClk ? `<span class="tl-time-end">-${endClk}</span>` : ""}
            <span class="tl-rail-dot" style="background:${dotCol};"></span>
          </div>
          <article class="memo-card ${isPlay ? "playing" : ""}" data-card-name="${escHtml(it.name)}" data-action="open-detail" data-name="${escHtml(it.name)}">
            <div class="memo-card-top">
              <div class="memo-card-title">${escHtml(title)}</div>
              ${it.starred ? `<span title="星标">★</span>` : ""}
            </div>
            <div class="memo-card-meta">
              <span class="memo-card-time-inline"><i class="cal-dot" style="width:7px;height:7px;background:${dotCol};"></i>${startClk}${endClk ? `-${endClk}` : ""}</span>
              ${catPill(cat)}
              ${it.needs_confirm ? `<span class="pill pill-amber" title="Decision 1 置信度 ${Math.round(((it.decision && it.decision.confidence) || 0) * 100)}%，点进详情可一键确认或改分类">待确认</span>` : ""}
              ${(it.topics && it.topics.length > 1) ? `<span class="pill pill-mute">${it.topics.length} 话题</span>` : ""}
              <span>${fmtDurHuman(it.duration_sec)}</span>
              ${asrPillHtml(it)}
            </div>
            <div class="memo-card-summary">${escHtml(summary)}</div>
            ${footHtml}
          </article>
        </div>
      `;
    }).join("");
  }

  // ---------- View 2: Aggregated Todos ----------
  function renderGlobalTodos() {
    const items = [];
    for (const d of state.days) {
      for (const r of (d.recordings || [])) {
        if (r.category === MEDIA) continue;
        (r.todos || []).forEach((td, idx) => {
          const txt = typeof td === "string" ? td : td.text;
          const done = typeof td === "object" && Boolean(td.done);
          if (!txt) return;
          items.push({
            text: txt,
            done,
            date: d.date_str,
            time: fmtClock(r.start_ts || r.mtime),
            cat: r.category || "未分类",
            name: r.name,
            idx,
          });
        });
      }
    }

    const openCnt = items.filter((x) => !x.done).length;
    $("navCountTodo").textContent = `· ${openCnt}`;

    const shown = items.filter((x) => {
      if (state.todoFilter === "open") return !x.done;
      if (state.todoFilter === "done") return x.done;
      return true;
    });

    const box = $("globalTodoList");
    if (!shown.length) {
      box.innerHTML = `<div class="empty-state">${state.todoFilter === "open" ? "当前没有未完成的待办事项 🎉" : "暂无待办记录"}</div>`;
      return;
    }

    box.innerHTML = shown.map((x) => `
      <div class="todo-item ${x.done ? "done" : ""}">
        <label>
          <input type="checkbox" ${x.done ? "checked" : ""} data-action="toggle-todo" data-name="${escHtml(x.name)}" data-idx="${x.idx}" />
          <div>
            <span>${escHtml(x.text)}</span>
            <div class="bt-note" style="margin-top:2px;">
              ${catPill(x.cat, "padding:0 6px;font-size:10.5px;")}
              ${x.date} ${x.time}
            </div>
          </div>
        </label>
        <button class="btn btn-xs" data-action="open-detail" data-name="${escHtml(x.name)}" type="button">看原文</button>
      </div>
    `).join("");
  }

  // ---------- View 3: Work Diary ----------
  function renderWorkDiary() {
    const wd = state.workDiary;
    if (!wd) return;
    $("wdAutoPill").className = wd.auto_enabled ? "pill pill-emerald" : "pill pill-mute";
    $("wdAutoPill").textContent = wd.auto_enabled ? "同步后自动写入" : "手动模式";
    $("wdCyclePill").textContent = `每 ${wd.memory_period_days || 4} 天提炼 · 距下次 ${wd.days_until_next_distill || 0} 天`;
    $("navCountWork").textContent = wd.total_diary_days ? `· ${wd.total_diary_days}` : "";
    const llmLabel = wd.llm_source && wd.llm_source !== "local" ? `模型 ${wd.llm_source}` : "本地规则";
    $("wdMetaSub").textContent = `已归档 ${wd.total_diary_days || 0} 天（最新 ${wd.last_diary_date || "--"}） · 上次提炼记忆 ${wd.last_memory_date || "--"} · ${llmLabel}`;
    $("wdDiaryBody").innerHTML = renderMarkdownSimple(wd.recent_diary_md || "还没有日记");
    $("wdMemoryBody").innerHTML = renderMarkdownSimple(wd.memory_md || "还没有长期记忆");
  }

  async function loadWorkDiary() {
    try {
      state.workDiary = await api("/api/diary");
      renderWorkDiary();
    } catch (e) {
      $("wdDiaryBody").textContent = `读取日记失败：${e.message}`;
    }
  }

  // ---------- View 4: Full Library ----------
  function renderRecordings() {
    const activeAll = state.recordings.filter((x) => !x.deleted);
    $("navCountMemo").textContent = `· ${activeAll.length}`;
    $("navCountLib").textContent = `· ${activeAll.length}`;

    const list = state.recordings.filter((it) => {
      if (state.filter === "trash") return Boolean(it.deleted);
      if (it.deleted) return false;
      if (state.filter === "transcribed" && it.transcript_status !== "done") return false;
      if (state.filter === "untranscribed" && ["done", "empty"].includes(it.transcript_status)) return false;
      if (state.filter === "starred" && !it.starred) return false;
      if (state.catFilter !== "all" && (it.category || "未分类") !== state.catFilter) return false;
      return true;
    });

    const box = $("recList");
    if (!list.length) {
      box.innerHTML = `<div class="empty-state">当前筛选条件下没有录音</div>`;
      return;
    }

    box.innerHTML = list.map((it) => {
      const isCur = state.currentAudio && state.currentAudio.name === it.name;
      const isPlay = isCur && !audioEl.paused;
      const frac = currentFracFor(it.name);
      const cat = it.category || "未分类";
      const ts = it.start_ts || it.mtime;
      const textOnly = isTextOnly(it);
      return `
        <div class="rec-row ${isPlay ? "playing" : ""}" data-card-name="${escHtml(it.name)}">
          ${textOnly
            ? `<button class="play-circle" data-action="open-detail" data-name="${escHtml(it.name)}" type="button" title="查看文本纪要">文</button>`
            : `<button class="play-circle" data-action="play" data-name="${escHtml(it.name)}" type="button">${isPlay ? "❚❚" : "▶"}</button>`}
          <div style="min-width:0; cursor:pointer;" data-action="open-detail" data-name="${escHtml(it.name)}">
            <div class="rec-title">${it.starred ? "★ " : ""}${escHtml(it.title || it.name)}</div>
            <div class="rec-sub">
              ${catPill(cat)}
              ${asrPillHtml(it)}
              <span>${it.date_str} ${fmtClock(ts)}</span>
              <span>${textOnly ? fmtDurHuman(it.duration_sec) : fmtBytes(it.size_bytes)}</span>
            </div>
          </div>
          ${textOnly ? `<div class="bt-note" style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">${escHtml((it.summary || "").slice(0, 80))}</div>` : buildTimelineHtml(it, isCur, frac)}
          <div class="rec-actions">
            ${it.deleted
              ? `<button class="btn btn-xs" data-action="restore" data-name="${escHtml(it.name)}" type="button">恢复</button>
                 <button class="btn btn-xs btn-danger" data-action="hard-del" data-name="${escHtml(it.name)}" type="button">彻底删</button>`
              : `<button class="btn btn-xs" data-action="open-detail" data-name="${escHtml(it.name)}" type="button">详情</button>
                 ${!textOnly && it.transcript_status !== "done" ? `<button class="btn btn-xs" data-action="transcribe-one" data-name="${escHtml(it.name)}" type="button">转写</button>` : ""}
                 <button class="btn btn-xs" data-action="soft-del" data-name="${escHtml(it.name)}" type="button">删除</button>`
            }
          </div>
        </div>
      `;
    }).join("");
  }

  // ---------- Detail Drawer ----------
  function openDetail(name) {
    const rec = state.recordings.find((x) => x.name === name)
      || state.days.flatMap((d) => d.recordings || []).find((x) => x.name === name);
    if (!rec) return;
    state.detailName = rec.name;
    const textOnly = isTextOnly(rec);
    $("btnDetailPlay").style.display = textOnly ? "none" : "inline-flex";
    $("btnDetailTranscribe").style.display = textOnly ? "none" : "inline-flex";
    $("detailTitleInput").value = rec.title || rec.name;
    $("detailCategorySelect").value = rec.category || "未分类";
    const confBtn = $("btnConfirmCat");
    if (confBtn) {
      confBtn.style.display = rec.needs_confirm ? "inline-flex" : "none";
      const pct = Math.round(((rec.decision && rec.decision.confidence) || 0) * 100);
      confBtn.title = `Decision 1 置信度 ${pct}%，点击确认当前分类（或改左侧下拉框）将记录为校准数据`;
    }
    $("btnDetailStar").textContent = rec.starred ? "★ 已星标" : "☆ 星标";
    $("btnDetailSoftDel").textContent = rec.deleted ? "从回收站恢复" : "移入回收站";
    $("detailFileMeta").textContent = `${rec.date_str} ${fmtClock(rec.start_ts || rec.mtime)} · ${fmtDuration(rec.duration_sec)} · ${rec.name}`;
    $("detailSummaryText").textContent = rec.summary || "暂无摘要（转写后自动生成）。";

    $("detailTagsRow").innerHTML = (rec.tags || [])
      .map((t) => `<span class="pill pill-mute">#${escHtml(t)}</span>`)
      .join("");

    const topics = rec.topics || [];
    const topicsSec = $("detailTopicsSection");
    if (topicsSec) {
      topicsSec.style.display = topics.length ? "block" : "none";
      $("detailTopicsList").innerHTML = topics.map((tb) => {
        const tCat = tb.category || "未分类";
        const confTxt = tb.confidence ? `${Math.round(tb.confidence * 100)}%` : "";
        return `
          <div class="topic-row" data-action="seek-sec" data-name="${escHtml(rec.name)}" data-start="${tb.start_sec || 0}">
            <div class="topic-row-head">
              <span class="seg-time">${fmtDuration(tb.start_sec || 0)}-${fmtDuration(tb.end_sec || 0)}</span>
              ${catPill(tCat)}
              <strong>${escHtml(tb.title || tCat)}</strong>
              ${tb.needs_confirm ? `<span class="pill pill-amber">待确认 ${confTxt}</span>` : (confTxt ? `<span class="bt-note">${confTxt}</span>` : "")}
            </div>
            ${tb.summary ? `<div class="topic-row-summary">${escHtml(tb.summary)}</div>` : ""}
          </div>
        `;
      }).join("");
    }

    const todos = rec.todos || [];
    $("detailTodoSection").style.display = todos.length ? "block" : "none";
    $("detailTodoList").innerHTML = todos.map((td, idx) => {
      const txt = typeof td === "string" ? td : td.text;
      const done = typeof td === "object" && Boolean(td.done);
      return `
        <div class="todo-item ${done ? "done" : ""}">
          <label>
            <input type="checkbox" ${done ? "checked" : ""} data-action="toggle-todo" data-name="${escHtml(rec.name)}" data-idx="${idx}" />
            <span>${escHtml(txt)}</span>
          </label>
        </div>
      `;
    }).join("");

    const segs = rec.segments || [];
    if (segs.length) {
      $("detailTranscriptList").innerHTML = segs.map((s) => `
        <div class="seg-row" data-action="seek-sec" data-name="${escHtml(rec.name)}" data-start="${s.startTime}" data-end="${s.endTime}">
          <span class="seg-time">${fmtDuration(s.startTime)}</span>
          <div>${s.speaker ? `<span class="seg-speaker">${escHtml(s.speaker)}</span>` : ""}${escHtml(s.text)}</div>
        </div>
      `).join("");
    } else if (rec.transcript_text) {
      $("detailTranscriptList").innerHTML = `<div style="font-size:13px; color:var(--ink-dim); white-space:pre-wrap;">${escHtml(rec.transcript_text)}</div>`;
    } else {
      $("detailTranscriptList").innerHTML = `<div class="bt-note">尚未转写。点击上方「重新转写」重新识别。</div>`;
    }

    $("detailBackdrop").classList.add("open");
    $("detailDrawer").classList.add("open");
  }

  function closeDetail() {
    state.detailName = null;
    $("detailBackdrop").classList.remove("open");
    $("detailDrawer").classList.remove("open");
  }

  // ---------- Data Loading ----------
  async function loadRecordings() {
    try {
      const data = await api("/api/recordings?include_deleted=1");
      state.recordings = data.items || [];
      $("outDirLabel").textContent = `本地目录：${data.out_dir || "--"}（共 ${state.recordings.filter((x) => !x.deleted).length} 条有效录音）`;
      renderRecordings();
      if (state.detailName) openDetail(state.detailName);
    } catch (e) {
      showBanner("error", `加载录音库失败：${e.message}`);
    }
  }

  async function loadDaily() {
    try {
      const data = await api("/api/daily");
      state.days = data.days || [];
      state.dayMap = {};
      for (const d of state.days) state.dayMap[d.date_str] = d;
      if (!state.selectedDate || !state.dayMap[state.selectedDate]) {
        if (state.days.length) {
          state.selectedDate = state.days[0].date_str;
        }
      }
      if (!state.calInitialized && state.selectedDate) {
        const [y, m] = state.selectedDate.split("-").map(Number);
        state.calYear = y;
        state.calMonth = m;
        state.calInitialized = true;
      }
      renderDaily();
      renderGlobalTodos();
    } catch (e) {
      showBanner("error", `加载每日记录失败：${e.message}`);
    }
  }

  // ---------- Search ----------
  async function runSearch(q) {
    const clean = (q || "").trim();
    $("btnClearSearch").style.display = clean ? "inline-flex" : "none";
    if (!clean) {
      $("searchPanel").style.display = "none";
      return;
    }
    try {
      const res = await api(`/api/search?q=${encodeURIComponent(clean)}`);
      const hits = res.hits || [];
      $("searchPanel").style.display = "block";
      $("searchTitle").textContent = `搜索「${clean}」· 命中 ${hits.length} 条`;
      if (!hits.length) {
        $("searchResults").innerHTML = `<div class="bt-note">未找到匹配内容</div>`;
        return;
      }
      const re = new RegExp(clean.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "gi");
      $("searchResults").innerHTML = hits.map((h) => {
        const segsHtml = (h.matched_segments || []).slice(0, 3).map((s) => `
          <div class="search-hit-seg" data-action="seek-sec" data-name="${escHtml(h.name)}" data-start="${s.startTime}">
            <strong>${fmtDuration(s.startTime)}</strong> ${escHtml(s.text).replace(re, (m) => `<mark>${m}</mark>`)}
          </div>
        `).join("");
        return `
          <div class="search-hit" data-action="open-detail" data-name="${escHtml(h.name)}">
            <div style="display:flex; justify-content:space-between; gap:8px; align-items:center;">
              <strong>${escHtml(h.title || h.name)}</strong>
              <span class="bt-note">${h.date_str}</span>
            </div>
            ${segsHtml}
          </div>
        `;
      }).join("");
    } catch (e) {
      showBanner("error", `搜索失败：${e.message}`);
    }
  }

  // ---------- Actions ----------
  async function transcribeTargets(payload) {
    try {
      const res = await api("/api/transcribe", "POST", payload);
      const q = res.queued || [];
      showBanner("info", q.length ? `已加入转写队列（${q.length} 条），完成后自动分类。` : "所选录音均已转写或已跳过静音。");
      pollState();
    } catch (e) {
      showBanner("error", e.message);
    }
  }

  async function handleDelete(name, hard) {
    if (hard && !confirm(`确定彻底删除 ${name}（及对应 .ogg/.bin）吗？删除后无法恢复。`)) return;
    try {
      await api("/api/recordings/delete", "POST", { name, hard });
      if (state.detailName === name && hard) closeDetail();
      await loadRecordings();
      await loadDaily();
      showBanner("info", hard ? `已彻底删除 ${name}` : `已移入回收站：${name}`);
    } catch (e) {
      showBanner("error", e.message);
    }
  }

  async function handleRestore(name) {
    try {
      await api("/api/recordings/restore", "POST", { name });
      await loadRecordings();
      await loadDaily();
      showBanner("success", `已恢复 ${name}`);
    } catch (e) {
      showBanner("error", e.message);
    }
  }

  async function toggleTodo(name, idx, checked) {
    const rec = state.recordings.find((x) => x.name === name);
    if (!rec || !Array.isArray(rec.todos)) return;
    const nextTodos = rec.todos.map((td, i) => {
      const obj = typeof td === "string" ? { text: td, done: false } : { ...td };
      if (i === idx) obj.done = checked;
      return obj;
    });
    await api("/api/recordings/update", "POST", { name, todos: nextTodos });
    await loadRecordings();
    await loadDaily();
  }

  // ---------- Settings & Vokie & Voiceprint ----------
  function syncProviderUi() {
    const p = $("selLlmProvider").value;
    $("vertexFields").style.display = p === "vertex_ai" ? "block" : "none";
    $("llmApiFields").style.display = (p === "local" || p === "vertex_ai") ? "none" : "block";
    const badge = $("aiModeBadge");
    if (p === "vertex_ai") {
      badge.className = "pill pill-emerald";
      badge.textContent = `Vertex AI · ${$("inpVertexModel").value || "默认模型"}`;
    } else if (p === "local") {
      badge.className = "pill pill-amber";
      badge.textContent = "本地规则引擎";
    } else if (p === "gemini") {
      badge.className = "pill pill-emerald";
      badge.textContent = "Google Gemini";
    } else {
      badge.className = "pill pill-blue";
      badge.textContent = "OpenAI 兼容 API";
    }
  }

  function renderVokieStatus(vokie) {
    if (!vokie) return;
    const ok = Boolean(vokie.available);
    $("vokieDot").className = ok ? "dot ok" : "dot err";
    $("vokieLabel").textContent = ok ? "识别就绪" : "识别没开";
    $("vokieDetailText").textContent = vokie.message || (ok ? "可以识别" : "识别服务没开");
    $("vokieDetailPill").className = ok ? "pill pill-emerald" : "pill pill-rose";
    $("vokieDetailPill").textContent = ok ? "就绪" : "没开";
  }

  async function loadAiSettings() {
    try {
      const data = await api("/api/ai_settings");
      const s = data.settings || {};
      renderVokieStatus(data.vokie);

    // 顶部环境预检黄条（2.4GHz Wi-Fi / 蓝牙耳机 / 低电量）
    const envBox = $("envWarnBanner");
    if (envBox) {
      const warns = (data.env && Array.isArray(data.env.warnings)) ? data.env.warnings : [];
      if (warns.length) {
        envBox.style.display = "flex";
        $("envWarnText").innerHTML = warns.map((w) => `<div>${escHtml(w.text)}</div>`).join("");
      } else {
        envBox.style.display = "none";
      }
    }
      const vp = data.voiceprint || {};
      if (vp.enrolled) {
        $("vpDetailText").textContent = `已录入 ${vp.duration_sec || 0} 秒（${(vp.modes || []).length} 种模式 · 基频 ${vp.f0_median_hz || "--"} Hz）`;
        $("vpDetailPill").className = "pill pill-emerald";
        $("vpDetailPill").textContent = "已启用";
      } else {
        $("vpDetailText").textContent = "尚未录入参考音";
        $("vpDetailPill").className = "pill pill-mute";
        $("vpDetailPill").textContent = "未录入";
      }
      $("selVokieLocale").value = s.vokie_locale || "zh";
      $("chkAutoTranscribe").checked = s.auto_transcribe_after_sync !== false;
      $("chkSkipSilent").checked = s.skip_silent_transcribe !== false;
      $("chkWorkDiaryAuto").checked = s.diary_auto !== false;
      $("selWorkMemoryPeriod").value = String(s.diary_memory_period_days || 4);
      $("chkAutoSyncDiscover").checked = Boolean(s.auto_sync_on_discover);
      $("chkCleanupWav").checked = s.cleanup_wav_after_transcribe !== false;
      $("chkDecisionEnabled").checked = s.decision_model_enabled === true;
      $("selLlmProvider").value = s.llm_provider || "local";
      $("inpVertexProject").value = s.vertex_project || "";
      $("inpVertexLocation").value = s.vertex_location || "global";
      $("inpVertexModel").value = s.llm_model || "";
      $("inpBandMac").value = s.band_mac || "";
      $("inpCustomPrompt").value = s.custom_prompt || "";
      $("inpLlmBaseUrl").value = s.llm_base_url || "";
      $("inpLlmModel").value = s.llm_model || "";
      $("inpLlmApiKey").value = "";
      $("savedKeyHint").textContent = s.has_api_key ? `已保存 Key：${s.llm_api_key_masked}` : "尚未保存 Key";
      $("btnClearKey").style.display = s.has_api_key ? "inline-flex" : "none";
      const es = data.engine_status || {};
      $("vertexAdcHint").textContent = es.vertex_adc_available
        ? `本机 GCP ADC 已就绪（项目 ${es.vertex_project || "--"} · ${es.vertex_location || "global"}）`
        : "未检测到 ~/.config/gcloud/application_default_credentials.json";
      const lblCnt = data.decision_label_count || 0;
      $("decisionLabelStat").textContent = `要有 Gemini Key，拿不准的标「待确认」· 你已经改过或确认过 ${lblCnt} 条`;
      syncProviderUi();
    } catch (e) {
      showBanner("error", `加载设置失败：${e.message}`);
    }
  }

  // ---------- Bluetooth Status & Sync Polling ----------
  function setMode(m) {
    state.mode = m;
    $("optFullConsume").classList.toggle("active", m === "full_consume");
    $("optRetain99").classList.toggle("active", m === "retain_99");
    $("retainOptionsBox").style.display = m === "retain_99" ? "flex" : "none";
    $("modeBadge").textContent = m === "full_consume" ? "完整拉取推荐" : `${state.retainPct}% 保留模式`;
  }

  function renderDeviceStatus(ds) {
    if (!ds || !Object.keys(ds).length) return;
    const bat = ds.battery;
    if (typeof bat === "number") {
      $("batteryPct").textContent = `${bat}%`;
      const circ = 213.6;
      $("batteryArc").style.strokeDashoffset = String(circ * (1 - Math.max(0, Math.min(100, bat)) / 100));
    }
    $("devTitle").textContent = ds.model || "XGIMI MP001";
    $("devVer").textContent = ds.firmware || "--";
    $("devSn").textContent = ds.sn || "--";
    $("devMac").textContent = ds.mac || "--";
    $("devStartTs").textContent = ds.record_start_ts ? fmtClock(ds.record_start_ts) : "--";

    const recOn = Boolean(ds.recording_active);
    $("recStatePill").className = recOn ? "pill pill-emerald" : "pill pill-mute";
    $("recStatePill").textContent = recOn ? "离线录音中" : "未在录音";

    const blk = ds.blockers || 0;
    $("blockerPill").className = blk === 0 ? "pill pill-emerald" : "pill pill-amber";
    $("blockerPill").textContent = blk === 0 ? "无拦截" : `拦截码 ${blk}`;

    if (!state.formInitialized) {
      $("chkLongRecord").checked = Boolean(ds.long_record);
      if (ds.schedule) {
        $("chkQuietEnabled").checked = Boolean(ds.schedule.enabled);
        const slots = ds.schedule.slots || [];
        if (slots.length > 0) {
          // 手环回的字段是 s / e
          $("quietStart").value = secToTimeInput(slots[0].s ?? slots[0].start_sec);
          $("quietEnd").value = secToTimeInput(slots[0].e ?? slots[0].end_sec);
        }
      }
      state.formInitialized = true;
    }
  }

  // ---------- 手环归谁 / 手机同步 ----------
  function ago(ts) {
    const s = Math.max(0, Date.now() / 1000 - (ts || 0));
    if (s < 90) return "刚刚";
    if (s < 3600) return `${Math.round(s / 60)} 分钟前`;
    const d = new Date(ts * 1000);
    const hm = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
    return d.toDateString() === new Date().toDateString() ? `今天 ${hm}` : `${d.getMonth() + 1}月${d.getDate()}日 ${hm}`;
  }

  // 「手机刚刚…」「手机 5 分钟前…」：后面是数字才空一格
  const phoneAgo = (ts) => { const a = ago(ts); return `手机${/^\d/.test(a) ? " " : ""}${a}`; };

  function phoneStep(r) {
    if (r.status === "running") return ["pill-blue", "识别中"];
    if (r.status === "error") return ["pill-rose", "识别失败"];
    if (r.status === "done" || r.status === "empty") {
      if (!r.back) return ["pill-amber", "等手机取回"];
      return ["pill-emerald", r.status === "empty" ? "没有人声" : r.starred ? "已回手机，声音留着" : "已回手机"];
    }
    return ["pill-mute", "排队识别"];
  }

  function renderPhone(data) {
    const p = data.phone || {};
    // 刚点了切换、还没存完时，先按点的显示
    const owner = state.ownerPending || ((data.ai_settings || {}).band_owner === "mac" ? "mac" : "phone");
    state.lastState = data;
    const byPhone = owner === "phone";
    const using = Boolean(data.bt_connected || data.busy);

    if (state.owner !== owner) {
      state.owner = owner;
      document.querySelectorAll("#ownerTabs .tab-btn").forEach((b) => {
        b.classList.toggle("active", b.dataset.owner === owner);
        b.setAttribute("aria-pressed", String(b.dataset.owner === owner));
      });
      $("ownerDesc").textContent = byPhone
        ? "手环一次只能连一台设备。现在归手机：Mac 不会自动去连，录音由手机拉取，再传过来识别。"
        : "手环一次只能连一台设备。现在归 Mac：连上后会一直占着，手机要拉录音时 Mac 会让开 10 分钟。";
      $("macBandBox").open = !byPhone;
      $("macBandTitle").textContent = byPhone ? "临时用这台 Mac 连手环" : "用这台 Mac 连手环";
      $("macBandNote").textContent = byPhone ? "拉完自动放开；只看状态、改设置的话，闲置 2 分钟后放开" : "";
      $("rowAutoDiscover").style.display = byPhone ? "none" : "flex";
      $("btnQuickSyncNav").style.display = byPhone ? "none" : "inline-flex";
    }

    // 顶部胶囊：归手机且 Mac 没占着时，显示手机的情况
    if (byPhone && !using) {
      $("svcDot").className = p.seenAt ? "dot ok" : "dot";
      $("svcLabel").textContent = p.seenAt ? `${phoneAgo(p.seenAt)}同步` : "等手机连接";
    }
    $("btnTopReconnect").style.display = byPhone && !using ? "none" : "inline-flex";
    $("btSep").style.display = byPhone && !using ? "none" : "";

    $("phoneSeen").textContent = p.seenAt ? `${phoneAgo(p.seenAt)}同步过` : "手机还没连过。点右边「连接手机」，用 iPhone 扫码。";
    $("phoneRoute").style.display = p.seenAt ? "inline-flex" : "none";
    $("phoneRoute").textContent = p.route === "tunnel" ? "走域名" : "直连";

    const stat = (id, n) => { $(id).textContent = String(n || 0); $(id).classList.toggle("zero", !n); };
    stat("flowWaiting", p.waiting);
    stat("flowWorking", p.working);
    stat("flowReturn", p.toReturn);
    stat("flowToday", p.today);
    $("flowTodaySub").textContent = p.todaySec ? `今天收到 · ${fmtDurHuman(p.todaySec)}` : "今天收到";

    const rows = (p.recent || []).map((r) => {
      const [cls, txt] = phoneStep(r);
      return `<button class="phone-row" type="button" data-open-phone="${escHtml(r.name)}"${r.error ? ` title="${escHtml(r.error)}"` : ""}>
        <b>${escHtml(r.title || "还没有标题")}</b>
        <small>${ago(r.start)}录 · ${fmtDuration(r.dur)} · ${ago(r.at)}收到</small>
        <span class="pill ${cls}">${txt}</span></button>`;
    }).join("");
    const html = rows || '<div class="empty-state">还没有从手机传来的录音</div>';
    if ($("phoneList").dataset.html !== html) { $("phoneList").innerHTML = html; $("phoneList").dataset.html = html; }

    const b = p.band || {};
    $("phoneBandAt").textContent = b.at ? `${phoneAgo(b.at)}读到的，不是实时` : p.seenAt ? "手机还没报过手环状态" : "手机还没报过手环状态";
    const hm = (s) => secToTimeInput(s);
    const facts = [];
    const add = (k, v, warn) => facts.push(`<dt>${k}</dt><dd${warn ? ' class="warn"' : ""}>${escHtml(v)}</dd>`);
    if (b.at) {
      if (b.battery != null) add("手环电量", `${b.battery}%${b.charging ? "，充电中" : ""}`, b.battery <= 20 && !b.charging);
      add("离线长录音", b.longRecord ? "开着" : p.wantLong === false ? "手机上关掉了" : "关着，手机下次连上会打开", !b.longRecord && p.wantLong !== false);
      if (b.quietFrom != null) add("免打扰（不录）", `${hm(b.quietFrom)}–${hm(b.quietTo)}`);
      if (b.storageFull) add("手环存储", "满了，录不进新的", true);
      if (b.firmware) add("固件", b.firmware);
    }
    if (p.keepOnBand) add("给官方 App 留一份", "开着，每次只拉最早一段");
    if (p.pull) add("上次拉取", `${ago(p.pull.at)} · ${p.pull.text}`);
    if (p.waiting) add("手机上等着传", `${p.waiting} 段 · ${fmtDurHuman(p.waitingSec || 0)}`, true);
    if (p.app) {
      add("手机上的声音", `收藏 ${p.kept || 0} 段${p.onPhone ? `，等识别 ${p.onPhone} 段` : ""}${p.fading ? `，识别完 24 小时内会删 ${p.fading} 段` : ""}`);
      add("App 版本", p.app);
    }
    if (p.public) add("外网地址", !p.tunnelKnown ? p.public : p.tunnel ? `${p.public} 通着` : `${p.public} 没连上`, p.tunnelKnown && !p.tunnel);
    $("phoneFacts").innerHTML = facts.join("");

    // 手机带来了新录音或改动，列表跟着刷新
    if (state.phoneRev !== null && p.rev !== state.phoneRev) { loadRecordings(); loadDaily(); }
    if (p.rev !== undefined) state.phoneRev = p.rev;
  }

  function renderState(data) {
    const busy = Boolean(data.busy);
    const btConnected = Boolean(data.bt_connected);
    const phase = data.phase || "idle";

    renderVokieStatus(data.vokie);

    // 顶部环境预检黄条（2.4GHz Wi-Fi / 蓝牙耳机 / 低电量）
    const envBox = $("envWarnBanner");
    if (envBox) {
      const warns = (data.env && Array.isArray(data.env.warnings)) ? data.env.warnings : [];
      if (warns.length) {
        envBox.style.display = "flex";
        $("envWarnText").innerHTML = warns.map((w) => `<div>${escHtml(w.text)}</div>`).join("");
      } else {
        envBox.style.display = "none";
      }
    }

    const dot = $("svcDot");
    const lbl = $("svcLabel");
    const bat = data.device_status && typeof data.device_status.battery === "number" ? ` · ${data.device_status.battery}%` : "";
    if (busy) {
      dot.className = "dot busy";
      lbl.textContent = phase === "syncing" ? "蓝牙传输中" : "连接中...";
    } else if (btConnected) {
      dot.className = "dot ok";
      lbl.textContent = `手环已连${bat}`;
    } else if (phase === "error") {
      dot.className = "dot err";
      lbl.textContent = "上次连接失败";
    } else {
      dot.className = "dot";
      lbl.textContent = "设备未连接";
    }

    $("btnTopReconnect").textContent = btConnected ? "刷新" : "重连";
    renderPhone(data);
    $("btnTopDisconnect").style.display = btConnected ? "inline-flex" : "none";
    $("btnRefreshStatus").disabled = busy;
    $("btnRefreshStatus").textContent = btConnected ? "刷新状态" : "连接手环";
    $("btnDisconnectBt").style.display = btConnected ? "inline-flex" : "none";
    $("btnApplySettings").disabled = busy;
    $("btnStartSync").disabled = busy;
    $("btnAbortSync").style.display = busy && data.action === "sync" ? "inline-flex" : "none";

    if (data.device_status) renderDeviceStatus(data.device_status);

    const prog = data.progress || {};
    $("progressBox").style.display = busy && data.action === "sync" ? "block" : "none";
    if (busy && data.action === "sync") {
      const pct = Math.max(0, Math.min(100, Number(prog.percent || 0)));
      $("progPct").textContent = `${pct.toFixed(1)}%`;
      $("progFill").style.width = `${pct}%`;
      $("progBytes").textContent = fmtBytes(prog.wire_bytes || 0);
      $("progSeg").textContent = `第 ${prog.segment_index || 1} 段`;
      $("progLabel").textContent = phase === "saving" ? "正在解码保存 WAV..." : "正在从手环拉取离线录音...";
    }

    if (Array.isArray(data.logs) && data.logs.length) {
      $("logBox").textContent = data.logs.join("\n");
      $("logBox").scrollTop = $("logBox").scrollHeight;
    }

    if (state.wasBusy && !busy) {
      if (data.error) showBanner("error", data.error);
      else if (data.action === "sync") {
        showBanner("success", `拉取完成（共 ${(data.last_exported || []).length} 段）。`);
        loadRecordings();
        loadDaily();
      } else if (data.action === "settings") {
        showBanner("success", "手环设置已保存生效。");
      }
    }
    state.wasBusy = busy;

    const asr = data.asr || {};
    const asrBusy = Boolean(asr.busy);
    $("asrBanner").style.display = asrBusy ? "flex" : "none";
    if (asrBusy) {
      $("asrBannerText").textContent = asr.hold_reason
        ? `转写暂停：${asr.hold_reason}，约 ${Math.max(1, Math.ceil((asr.hold_remaining_sec || 0) / 60))} 分钟后自动再试`
        : `正在转写：${asr.current || "排队中"}`;
      $("asrPendingPill").textContent = `剩余 ${(asr.pending_count || 0) + (asr.current ? 1 : 0)} 条`;
    }
    if (state.wasAsrBusy && !asrBusy) {
      loadRecordings();
      loadDaily();
      loadWorkDiary();
    }
    state.wasAsrBusy = asrBusy;
  }

  let pollTimer = null;
  async function pollState() {
    try {
      const data = await api("/api/state");
      renderState(data);
    } catch {
      // ignore transient network error
    } finally {
      clearTimeout(pollTimer);
      pollTimer = setTimeout(pollState, state.wasBusy || state.wasAsrBusy ? 1200 : 3500);
    }
  }

  // ---------- Event Delegation ----------
  document.addEventListener("click", (ev) => {
    const el = ev.target.closest("[data-action]");
    if (!el) return;
    const act = el.dataset.action;
    const name = el.dataset.name;

    if (act === "pick-day") {
      state.selectedDate = el.dataset.date;
      renderDaily();
      return;
    }
    if (act === "play") {
      ev.stopPropagation();
      playRecording(name);
      return;
    }
    if (act === "seek-timeline") {
      ev.stopPropagation();
      const rect = el.getBoundingClientRect();
      const frac = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
      playRecording(name, frac, false);
      return;
    }
    if (act === "seek-sec") {
      ev.stopPropagation();
      playRecording(name, parseFloat(el.dataset.start || "0"), true);
      return;
    }
    if (act === "open-detail") {
      openDetail(name);
      return;
    }
    if (act === "transcribe-one") {
      ev.stopPropagation();
      transcribeTargets({ name, force: true });
      return;
    }
    if (act === "soft-del") {
      ev.stopPropagation();
      handleDelete(name, false);
      return;
    }
    if (act === "hard-del") {
      ev.stopPropagation();
      handleDelete(name, true);
      return;
    }
    if (act === "restore") {
      ev.stopPropagation();
      handleRestore(name);
      return;
    }
  });

  document.addEventListener("change", (ev) => {
    const el = ev.target.closest("[data-action='toggle-todo']");
    if (!el) return;
    toggleTodo(el.dataset.name, parseInt(el.dataset.idx, 10), el.checked);
  });

  document.addEventListener("mousemove", (ev) => {
    const track = ev.target.closest(".tl-track[data-action='seek-timeline']");
    if (!track) return;
    const tip = track.querySelector(".tl-hover-tip");
    if (!tip) return;
    const item = state.recordings.find((x) => x.name === track.dataset.name);
    if (!item) return;
    const rect = track.getBoundingClientRect();
    const frac = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
    const offsetSec = frac * Number(item.duration_sec || 0);
    tip.textContent = fmtDuration(offsetSec);
    tip.style.left = `${Math.max(10, Math.min(90, frac * 100)).toFixed(1)}%`;
  });

  // ---------- Calendar & Domain Tag & Layout Controls ----------
  $("btnCalPrev").addEventListener("click", () => {
    state.calMonth -= 1;
    if (state.calMonth < 1) { state.calMonth = 12; state.calYear -= 1; }
    renderCalendar();
  });

  $("btnCalNext").addEventListener("click", () => {
    state.calMonth += 1;
    if (state.calMonth > 12) { state.calMonth = 1; state.calYear += 1; }
    renderCalendar();
  });

  $("domainTagBar").addEventListener("click", (ev) => {
    const btn = ev.target.closest(".domain-tag");
    if (!btn) return;
    state.domainFilter = btn.dataset.domain;
    document.querySelectorAll("#domainTagBar .domain-tag").forEach((b) => b.classList.toggle("active", b === btn));
    renderDaily();
  });

  $("layoutToggle").addEventListener("click", (ev) => {
    const btn = ev.target.closest(".layout-btn");
    if (!btn) return;
    state.cols = parseInt(btn.dataset.cols, 10) || 2;
    document.querySelectorAll("#layoutToggle .layout-btn").forEach((b) => b.classList.toggle("active", b === btn));
    renderDaily();
  });

  $("todoFilterTabs").addEventListener("click", (ev) => {
    const btn = ev.target.closest(".tab-btn");
    if (!btn) return;
    state.todoFilter = btn.dataset.tfilter;
    document.querySelectorAll("#todoFilterTabs .tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
    renderGlobalTodos();
  });

  // ---------- Static Button Wiring ----------
  $("btnQuickSyncNav").addEventListener("click", () => switchView("sync"));
  $("btnDismissBanner").addEventListener("click", hideBanner);
  $("btnTranscribeAll").addEventListener("click", () => transcribeTargets({ all: true, force: false }));
  $("btnRefreshFiles").addEventListener("click", loadRecordings);
  $("btnOpenFolder").addEventListener("click", () => api("/api/open_folder", "POST", {}).catch(() => {}));

  $("btnRegenDigest").addEventListener("click", async () => {
    if (!state.selectedDate) return;
    try {
      $("btnRegenDigest").disabled = true;
      await api("/api/summarize", "POST", { date: state.selectedDate });
      showBanner("success", `已重新生成 ${state.selectedDate} 当日摘要。`);
      await loadDaily();
    } catch (e) {
      showBanner("error", e.message);
    } finally {
      $("btnRegenDigest").disabled = false;
    }
  });

  async function triggerWorkDiaryGenerate(btn) {
    const targetDate = state.selectedDate || new Date().toISOString().slice(0, 10);
    try {
      btn.disabled = true;
      const res = await api("/api/diary/generate", "POST", { date: targetDate });
      if (res.status) { state.workDiary = res.status; renderWorkDiary(); }
      showBanner(res.written ? "success" : "info", res.written
        ? `${targetDate} 的日记写好了（${res.source}）。`
        : `${targetDate}：${res.reason || "没有要写的内容"}`);
    } catch (e) {
      showBanner("error", `写日记失败：${e.message}`);
    } finally {
      btn.disabled = false;
    }
  }

  $("btnGenWorkDiary").addEventListener("click", () => triggerWorkDiaryGenerate($("btnGenWorkDiary")));
  $("btnQuickWriteWorkDiary").addEventListener("click", () => triggerWorkDiaryGenerate($("btnQuickWriteWorkDiary")));

  $("btnDistillMemory").addEventListener("click", async () => {
    try {
      $("btnDistillMemory").disabled = true;
      const res = await api("/api/diary/distill", "POST", { force: true });
      if (res.status) { state.workDiary = res.status; renderWorkDiary(); }
      showBanner(res.updated ? "success" : "info", res.updated ? `长期记忆已更新，旧版留了备份。` : (res.reason || "暂无新日记"));
    } catch (e) {
      showBanner("error", `提炼失败：${e.message}`);
    } finally {
      $("btnDistillMemory").disabled = false;
    }
  });

  $("btnOpenWorkDiary").addEventListener("click", () => api("/api/diary/open", "POST", { target: "diary" }).catch(() => {}));
  $("btnOpenWorkMemory").addEventListener("click", () => api("/api/diary/open", "POST", { target: "memory" }).catch(() => {}));

  $("globalSearchInput").addEventListener("input", (ev) => {
    clearTimeout(state.searchTimer);
    const v = ev.target.value;
    state.searchTimer = setTimeout(() => runSearch(v), 220);
  });

  const clearSearch = () => {
    $("globalSearchInput").value = "";
    $("btnClearSearch").style.display = "none";
    $("searchPanel").style.display = "none";
  };
  $("btnClearSearch").addEventListener("click", clearSearch);
  $("btnCloseSearchPanel").addEventListener("click", clearSearch);

  $("filterTabs").addEventListener("click", (ev) => {
    const btn = ev.target.closest(".tab-btn");
    if (!btn) return;
    state.filter = btn.dataset.filter;
    document.querySelectorAll("#filterTabs .tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
    renderRecordings();
  });

  $("catFilterSelect").addEventListener("change", (ev) => {
    state.catFilter = ev.target.value;
    renderRecordings();
  });

  // Detail Drawer Controls
  $("btnCloseDetail").addEventListener("click", closeDetail);
  $("detailBackdrop").addEventListener("click", closeDetail);

  $("detailTitleInput").addEventListener("change", async (ev) => {
    if (!state.detailName) return;
    await api("/api/recordings/update", "POST", { name: state.detailName, title: ev.target.value.trim() });
    await loadRecordings();
    await loadDaily();
  });

  $("detailCategorySelect").addEventListener("change", async (ev) => {
    if (!state.detailName) return;
    await api("/api/recordings/update", "POST", { name: state.detailName, category: ev.target.value });
    showBanner("success", `已更新分类为「${ev.target.value}」并记入 Decision 1 校准标注。`);
    await loadRecordings();
    await loadDaily();
  });

  if ($("btnConfirmCat")) {
    $("btnConfirmCat").addEventListener("click", async () => {
      if (!state.detailName) return;
      await api("/api/recordings/update", "POST", { name: state.detailName, confirm_category: true });
      showBanner("success", "已确认当前分类并记入校准标注。");
      await loadRecordings();
      await loadDaily();
    });
  }

  $("btnDetailStar").addEventListener("click", async () => {
    const rec = state.recordings.find((x) => x.name === state.detailName);
    if (!rec) return;
    await api("/api/recordings/update", "POST", { name: rec.name, starred: !rec.starred });
    await loadRecordings();
    await loadDaily();
  });

  $("btnDetailPlay").addEventListener("click", () => {
    if (state.detailName) playRecording(state.detailName);
  });

  $("btnDetailTranscribe").addEventListener("click", () => {
    if (state.detailName) transcribeTargets({ name: state.detailName, force: true });
  });

  $("btnDetailSummarize").addEventListener("click", async () => {
    if (!state.detailName) return;
    try {
      await api("/api/summarize", "POST", { name: state.detailName });
      showBanner("success", "已重新生成摘要与标签分类。");
      await loadRecordings();
      await loadDaily();
    } catch (e) {
      showBanner("error", e.message);
    }
  });

  $("btnDetailSoftDel").addEventListener("click", () => {
    const rec = state.recordings.find((x) => x.name === state.detailName);
    if (!rec) return;
    if (rec.deleted) handleRestore(rec.name);
    else handleDelete(rec.name, false);
  });

  $("btnDetailHardDel").addEventListener("click", () => {
    if (state.detailName) handleDelete(state.detailName, true);
  });

  $("btnCopyTranscript").addEventListener("click", async () => {
    const rec = state.recordings.find((x) => x.name === state.detailName);
    if (!rec || !rec.transcript_text) return;
    try {
      await navigator.clipboard.writeText(rec.transcript_text);
      showBanner("success", "已复制转写全文到剪贴板。");
    } catch {
      showBanner("error", "复制失败，请手动选中复制。");
    }
  });

  // Bluetooth Controls
  async function connectOrRefreshBt() {
    try {
      state.formInitialized = false;
      hideBanner();
      await api("/api/connect_status", "POST", {});
      pollState();
    } catch (e) {
      showBanner("error", e.message);
    }
  }

  async function disconnectBt() {
    try {
      await api("/api/disconnect", "POST", {});
      showBanner("info", "已主动断开手环蓝牙。");
      setTimeout(pollState, 600);
    } catch (e) {
      showBanner("error", e.message);
    }
  }

  let linkCode = "";
  $("btnPhoneLink").addEventListener("click", async () => {
    const box = $("phoneLink"), open = box.hidden;
    if (open) {
      try {
        const r = await api("/api/phone/link", "POST", {});
        linkCode = r.code;
        $("phoneLinkQr").innerHTML = r.qr || "<p>没装生成二维码的组件，用下面的连接码。</p>";
      } catch (e) { showBanner("err", e.message); return; }
    } else { linkCode = ""; $("phoneLinkQr").innerHTML = ""; }
    box.hidden = !open;
    $("btnPhoneLink").textContent = open ? "收起" : "连接手机";
    $("btnPhoneLink").setAttribute("aria-expanded", String(open));
  });
  $("btnCopyLink").addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(linkCode); $("btnCopyLink").textContent = "复制好了"; }
    catch { $("btnCopyLink").textContent = "没复制成，再点一次"; }
    setTimeout(() => { $("btnCopyLink").textContent = "复制连接码"; }, 2000);
  });

  $("ownerTabs").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("[data-owner]");
    if (!btn || btn.dataset.owner === state.owner) return;
    state.ownerPending = btn.dataset.owner;
    renderPhone(state.lastState || {});
    try {
      await api("/api/ai_settings", "POST", { band_owner: btn.dataset.owner });
    } catch (e) {
      showBanner("error", `没切换成：${e.message}`);
    } finally {
      state.ownerPending = null;
      pollState();
    }
  });
  $("phoneList").addEventListener("click", (ev) => {
    const row = ev.target.closest("[data-open-phone]");
    if (row) openDetail(row.dataset.openPhone);
  });
  $("btnRefreshStatus").addEventListener("click", connectOrRefreshBt);
  $("btnTopReconnect").addEventListener("click", connectOrRefreshBt);
  $("btnDisconnectBt").addEventListener("click", disconnectBt);
  $("btnTopDisconnect").addEventListener("click", disconnectBt);

  $("btnApplySettings").addEventListener("click", async () => {
    try {
      hideBanner();
      await api("/api/settings", "POST", {
        long_record: $("chkLongRecord").checked,
        quiet_enabled: $("chkQuietEnabled").checked,
        quiet_start_sec: timeInputToSec($("quietStart").value),
        quiet_end_sec: timeInputToSec($("quietEnd").value),
      });
      state.formInitialized = false;
      pollState();
    } catch (e) {
      showBanner("error", e.message);
    }
  });

  $("optRetain99").addEventListener("click", () => setMode("retain_99"));
  $("optFullConsume").addEventListener("click", () => setMode("full_consume"));

  document.querySelectorAll(".chip[data-pct]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.retainPct = parseInt(btn.dataset.pct, 10) || 99;
      document.querySelectorAll(".chip[data-pct]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      setMode("retain_99");
    });
  });

  $("btnStartSync").addEventListener("click", async () => {
    try {
      hideBanner();
      await api("/api/sync", "POST", {
        mode: state.mode,
        retain_pct: state.retainPct,
        loop_all: $("chkLoopAll").checked,
      });
      pollState();
    } catch (e) {
      showBanner("error", e.message);
    }
  });

  $("btnAbortSync").addEventListener("click", async () => {
    try {
      await api("/api/abort", "POST", {});
      showBanner("info", "已发送中止指令...");
    } catch (e) {
      showBanner("error", e.message);
    }
  });

  $("chkAutoSyncDiscover").addEventListener("change", async (ev) => {
    try {
      await api("/api/ai_settings", "POST", { auto_sync_on_discover: ev.target.checked });
      showBanner("success", ev.target.checked ? "已开启后台自动守候同步。" : "已关闭后台守候。");
    } catch (e) {
      showBanner("error", e.message);
    }
  });

  // Settings Controls
  $("selLlmProvider").addEventListener("change", syncProviderUi);
  $("inpVertexModel").addEventListener("change", syncProviderUi);
  $("btnCheckVokie").addEventListener("click", loadAiSettings);

  $("btnCleanupWavs").addEventListener("click", async () => {
    try {
      $("btnCleanupWavs").disabled = true;
      const res = await api("/api/storage/cleanup_wav", "POST", {});
      const mb = ((res.freed_bytes || 0) / 1048576).toFixed(1);
      showBanner("success", `已清理 ${res.removed_count || 0} 个历史已转写 WAV，释放 ${mb} MB（.bin 与 .ogg 均已保留）。`);
      await loadRecordings();
    } catch (e) {
      showBanner("error", `清理失败：${e.message}`);
    } finally {
      $("btnCleanupWavs").disabled = false;
    }
  });

  $("btnDedupRecordings").addEventListener("click", async () => {
    try {
      $("btnDedupRecordings").disabled = true;
      const res = await api("/api/recordings/dedup", "POST", {});
      showBanner("success", res.trashed_count ? `已自动将 ${res.trashed_count} 条重复短残片移入回收站。` : "未发现重复录音，时间轴很干净！");
      await loadRecordings();
      await loadDaily();
    } catch (e) {
      showBanner("error", `去重失败：${e.message}`);
    } finally {
      $("btnDedupRecordings").disabled = false;
    }
  });

  $("btnSaveAiSettings").addEventListener("click", async () => {
    try {
      const prov = $("selLlmProvider").value;
      const mdl = prov === "vertex_ai" ? $("inpVertexModel").value.trim() : $("inpLlmModel").value.trim();
      await api("/api/ai_settings", "POST", {
        band_mac: $("inpBandMac").value.trim(),
        vokie_locale: $("selVokieLocale").value,
        auto_transcribe_after_sync: $("chkAutoTranscribe").checked,
        skip_silent_transcribe: $("chkSkipSilent").checked,
        diary_auto: $("chkWorkDiaryAuto").checked,
        diary_memory_period_days: parseInt($("selWorkMemoryPeriod").value, 10) || 4,
        cleanup_wav_after_transcribe: $("chkCleanupWav").checked,
        decision_model_enabled: $("chkDecisionEnabled").checked,
        llm_provider: prov,
        vertex_project: $("inpVertexProject").value.trim(),
        vertex_location: $("inpVertexLocation").value.trim() || "global",
        llm_base_url: $("inpLlmBaseUrl").value.trim(),
        llm_model: mdl,
        llm_api_key: $("inpLlmApiKey").value.trim(),
        custom_prompt: $("inpCustomPrompt").value.trim(),
      });
      showBanner("success", "设置已保存。");
      await loadAiSettings();
      await loadWorkDiary();
    } catch (e) {
      showBanner("error", e.message);
    }
  });

  $("btnClearKey").addEventListener("click", async () => {
    await api("/api/ai_settings", "POST", { clear_api_key: true });
    showBanner("info", "已清除 API Key。");
    await loadAiSettings();
  });

  $("btnTestAi").addEventListener("click", async () => {
    try {
      $("btnTestAi").disabled = true;
      const prov = $("selLlmProvider").value;
      const mdl = prov === "vertex_ai" ? $("inpVertexModel").value.trim() : $("inpLlmModel").value.trim();
      const res = await api("/api/ai_settings/test", "POST", {
        llm_provider: prov,
        vertex_project: $("inpVertexProject").value.trim(),
        vertex_location: $("inpVertexLocation").value.trim() || "global",
        llm_base_url: $("inpLlmBaseUrl").value.trim(),
        llm_model: mdl,
        llm_api_key: $("inpLlmApiKey").value.trim(),
        decision_model_enabled: $("chkDecisionEnabled").checked,
      });
      showBanner("success", res.message || "连通测试成功！");
    } catch (e) {
      showBanner("error", e.message);
    } finally {
      $("btnTestAi").disabled = false;
    }
  });

  // Sticky Audio Player
  $("playerToggleBtn").addEventListener("click", () => {
    if (!audioEl.src) return;
    if (audioEl.paused) audioEl.play();
    else audioEl.pause();
  });

  $("playerSpeedBtn").addEventListener("click", () => {
    state.speedIdx = (state.speedIdx + 1) % state.speeds.length;
    const spd = state.speeds[state.speedIdx];
    audioEl.playbackRate = spd;
    $("playerSpeedBtn").textContent = `${spd.toFixed(spd % 1 === 0 ? 1 : 2)}x`;
  });

  $("playerSeek").addEventListener("input", () => {
    if (Number.isFinite(audioEl.duration) && audioEl.duration > 0) {
      const frac = parseFloat($("playerSeek").value) / 100;
      audioEl.currentTime = frac * audioEl.duration;
      updateRowPlayheads(frac);
    }
  });

  audioEl.addEventListener("play", () => { $("playerToggleBtn").textContent = "❚❚"; refreshPlayIcons(); });
  audioEl.addEventListener("pause", () => { $("playerToggleBtn").textContent = "▶"; refreshPlayIcons(); });
  audioEl.addEventListener("ended", () => { $("playerToggleBtn").textContent = "▶"; refreshPlayIcons(); });

  audioEl.addEventListener("timeupdate", () => {
    const cur = audioEl.currentTime || 0;
    const dur = Number.isFinite(audioEl.duration) ? audioEl.duration : (state.currentAudio?.duration_sec || 0);
    $("playerCur").textContent = fmtDuration(cur);
    $("playerDur").textContent = fmtDuration(dur);
    if (dur > 0) {
      const frac = cur / dur;
      $("playerSeek").value = String(frac * 100);
      updateRowPlayheads(frac);
    }
  });

  // ---------- 选项卡：分类和日记，都由用户自己填 ----------
  const TAB_COLORS = ["#b9d6e7", "#eb9794", "#999dcb", "#fcd5ae", "#a9cfb4", "#d9b3cf", "#e3cf86", "#9fc9c6"];
  const FIXED = [MEDIA, "静音/无内容", "未分类"];
  let tabMax = 8;

  function applyTabs(d) {
    Object.keys(DOMAIN_META).forEach((k) => delete DOMAIN_META[k]);
    d.all.forEach((c) => { DOMAIN_META[c.name] = c.color; });
    MAIN_DOMAINS = d.categories.map((c) => c.name);
    if (state.domainFilter !== "all" && !DOMAIN_META[state.domainFilter]) state.domainFilter = "all";
    if (state.catFilter !== "all" && !DOMAIN_META[state.catFilter]) state.catFilter = "all";
    const dot = (c) => `<i class="cal-legend-dot" style="background:${domainColor(c)};"></i>`;
    $("calLegend").innerHTML = MAIN_DOMAINS.map((c) => `<span class="cal-legend-item">${dot(c)}${escHtml(c)}</span>`).join("");
    $("domainTagBar").innerHTML = `<button class="domain-tag" data-domain="all" type="button">全部</button>` + [...MAIN_DOMAINS, MEDIA].map((c) =>
      `<button class="domain-tag" data-domain="${escHtml(c)}" style="--c:${domainColor(c)};" type="button"><span class="t-dot" style="background:var(--c);"></span>${escHtml(c)} <span class="nav-count" data-domain-cnt="${escHtml(c)}"></span></button>`).join("");
    document.querySelectorAll("#domainTagBar .domain-tag").forEach((b) => b.classList.toggle("active", b.dataset.domain === state.domainFilter));
    const opts = [...MAIN_DOMAINS, ...FIXED].map((c) => `<option value="${escHtml(c)}">${escHtml(c)}</option>`).join("");
    $("detailCategorySelect").innerHTML = opts;
    $("catFilterSelect").innerHTML = `<option value="all">全部标签</option>${opts}`;
    $("catFilterSelect").value = state.catFilter;
    document.querySelectorAll("[data-diary-name]").forEach((el) => { el.textContent = d.diary.name; });
    document.querySelectorAll("[data-diary-cat]").forEach((el) => { el.textContent = d.diary.category; });
    $("navDiary").style.display = d.diary.enabled ? "" : "none";
    $("btnQuickWriteWorkDiary").style.display = d.diary.enabled ? "" : "none";
  }

  function tabRow(c) {
    return `<div class="tab-row" data-was="${escHtml(c.was || "")}">
      <input type="color" class="tab-color" value="${escHtml(c.color)}" aria-label="颜色" />
      <input class="input-full tab-name" type="text" maxlength="12" value="${escHtml(c.name)}" placeholder="名字" aria-label="名字" />
      <input class="input-full tab-desc" type="text" maxlength="400" value="${escHtml(c.desc)}" placeholder="哪些事算这一类（给 AI 看）" aria-label="说明" />
      <input class="input-full tab-words" type="text" value="${escHtml((c.keywords || []).join("，"))}" placeholder="关键词，用逗号隔开（没配 AI 时靠它分类）" aria-label="关键词" />
      <button class="btn btn-xs btn-danger" data-tab-del type="button">删掉</button>
    </div>`;
  }

  /** 名字改了，两个下拉框跟着变 */
  function syncTabSelects(diaryCat, fallback) {
    const rows = [...document.querySelectorAll("#tabRows .tab-row")];
    const names = rows.map((r) => r.querySelector(".tab-name").value.trim()).filter(Boolean);
    [["selDiaryCat", diaryCat], ["selFallback", fallback]].forEach(([id, want]) => {
      const el = $(id), i = el.selectedIndex;
      el.innerHTML = names.map((n) => `<option value="${escHtml(n)}">${escHtml(n)}</option>`).join("");
      if (want !== undefined) el.value = want;
      else el.selectedIndex = Math.max(0, Math.min(i, names.length - 1));
    });
    $("btnAddTab").disabled = rows.length >= tabMax;
  }

  function fillTabsForm(d) {
    $("tabRows").innerHTML = d.categories.map((c) => tabRow({ ...c, was: c.name })).join("");
    const g = d.diary;
    $("chkDiaryOn").checked = g.enabled;
    $("diaryFields").style.display = g.enabled ? "" : "none";
    $("inpDiaryName").value = g.name;
    $("inpDiaryDir").value = g.dir;
    if (d.diary_dir) $("inpDiaryDir").placeholder = d.diary_dir;
    $("inpDiaryAbout").value = g.about;
    $("inpDiaryOutline").value = g.outline;
    $("inpDiaryGloss").value = g.glossary.map((x) => x.join("=")).join("\n");
    syncTabSelects(g.category, d.fallback);
  }

  async function loadTabs() {
    const d = await api("/api/tabs");
    tabMax = d.max || 8;
    applyTabs(d);
    fillTabsForm(d);
  }

  $("tabRows").addEventListener("input", (ev) => { if (ev.target.classList.contains("tab-name")) syncTabSelects(); });
  $("tabRows").addEventListener("click", (ev) => {
    if (!ev.target.closest("[data-tab-del]")) return;
    ev.target.closest(".tab-row").remove();
    syncTabSelects();
  });
  $("btnAddTab").addEventListener("click", () => {
    const used = [...document.querySelectorAll(".tab-color")].map((x) => x.value);
    $("tabRows").insertAdjacentHTML("beforeend", tabRow({ name: "", desc: "", color: TAB_COLORS.find((c) => !used.includes(c)) || "#c5c1b6" }));
    $("tabRows").lastElementChild.querySelector(".tab-name").focus();
    syncTabSelects();
  });
  $("chkDiaryOn").addEventListener("change", (ev) => { $("diaryFields").style.display = ev.target.checked ? "" : "none"; });
  $("btnSaveTabs").addEventListener("click", async () => {
    try {
      $("btnSaveTabs").disabled = true;
      const val = (r, k) => r.querySelector(k).value;
      const d = await api("/api/tabs", "POST", {
        categories: [...document.querySelectorAll("#tabRows .tab-row")].map((r) => ({
          was: r.dataset.was, name: val(r, ".tab-name"), color: val(r, ".tab-color"), desc: val(r, ".tab-desc"), keywords: val(r, ".tab-words"),
        })),
        fallback: $("selFallback").value,
        diary: {
          enabled: $("chkDiaryOn").checked, name: $("inpDiaryName").value, category: $("selDiaryCat").value, dir: $("inpDiaryDir").value,
          about: $("inpDiaryAbout").value, outline: $("inpDiaryOutline").value, glossary: $("inpDiaryGloss").value,
        },
      });
      applyTabs(d);
      fillTabsForm(d);
      await Promise.all([loadRecordings(), loadDaily(), loadWorkDiary()]);
      showBanner("success", "选项卡已保存，手机下次同步时跟着变。");
    } catch (e) {
      showBanner("error", e.message);
    } finally {
      $("btnSaveTabs").disabled = false;
    }
  });

  // Boot
  setMode("full_consume");
  loadTabs().catch((e) => showBanner("error", `读取选项卡失败：${e.message}`)).finally(() => {
    loadRecordings();
    loadDaily();
    loadWorkDiary();
    loadAiSettings();
    pollState();
  });
})();
