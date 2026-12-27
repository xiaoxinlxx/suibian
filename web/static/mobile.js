(() => {
  const $ = (sel) => document.querySelector(sel);
  const STATE = {
    frameMs: 500,
    frameTimer: null,
    frameBusy: false,
    maps: [],
    mapTouched: false,
    modeTouched: false,
    lastRunning: false,
    toastTimer: null,
  };

  function toast(msg) {
    const el = $('#mToast');
    if (!el) return;
    el.textContent = String(msg || '');
    el.classList.remove('hide');
    clearTimeout(STATE.toastTimer);
    STATE.toastTimer = setTimeout(() => el.classList.add('hide'), 2400);
  }

  async function apiGet(url) {
    const r = await fetch(url, { credentials: 'same-origin', cache: 'no-store' });
    if (r.status === 401) {
      location.reload();
      return null;
    }
    if (!r.ok) return null;
    return r.json();
  }

  async function cmd(action, params = {}) {
    try {
      const r = await fetch('/api/command', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action, params }),
      });
      if (r.status === 401) {
        location.reload();
        return { ok: false, error: '需要重新认证' };
      }
      const data = await r.json();
      if (!data.ok && data.error) toast(data.error);
      return data;
    } catch (e) {
      toast('网络请求失败');
      return { ok: false, error: String(e) };
    }
  }

  function resolveMapId(raw) {
    const s = String(raw || '').trim();
    if (!s) return '';
    const m = s.match(/^(\d{6,9})\b/);
    if (m) return m[1];
    const hit = STATE.maps.find((it) =>
      String(it.id) === s || String(it.name || '').trim() === s
    );
    if (hit) return String(hit.id);
    const fuzzy = STATE.maps.find((it) =>
      String(it.name || '').includes(s) || String(it.street || '').includes(s)
    );
    return fuzzy ? String(fuzzy.id) : s;
  }

  function fmtMapLabel(id, name) {
    if (id && name) return `${id} ${name}`;
    return String(id || name || '');
  }

  async function pullState() {
    if (document.visibilityState === 'hidden') return;
    const st = await apiGet('/api/state');
    if (!st || !st.ok) return;

    const running = !!st.running;
    const paused = !!st.paused;
    STATE.lastRunning = running;

    const pill = $('#mRunPill');
    if (pill) {
      if (!running) {
        pill.textContent = '已停止';
        pill.className = 'pill idle';
      } else if (paused) {
        pill.textContent = '已暂停';
        pill.className = 'pill warn';
      } else {
        pill.textContent = '运行中';
        pill.className = 'pill ok';
      }
    }

    const btnStart = $('#mBtnStart');
    const btnPause = $('#mBtnPause');
    const btnStop = $('#mBtnStop');
    if (btnStart) btnStart.disabled = running;
    if (btnPause) {
      btnPause.disabled = !running;
      btnPause.textContent = paused ? '恢复' : '暂停';
    }
    if (btnStop) btnStop.disabled = !running;

    const mapTitle = st.map_name
      ? `${st.map_name} (${st.map_id || '--'})`
      : (st.map_id ? `地图 ${st.map_id}` : '未选择地图');
    $('#mMapName').textContent = mapTitle;

    const fpsTxt = st.fps != null ? Number(st.fps).toFixed(1) : '--';
    const stateTxt = st.state || (running ? '运行中' : '待机');
    $('#mSubMeta').textContent = `FPS ${fpsTxt} · ${stateTxt}`;

    const pidTxt = st.player_pid != null ? `P${st.player_pid}` : '--';
    const tgtTxt = st.target_pid != null ? ` → P${st.target_pid}` : '';
    $('#mPidBadge').textContent = `平台 ${pidTxt}${tgtTxt}`;

    // HP / MP（若遥测带值）
    const bars = st.bars || {};
    const hp = st.hp_pct != null ? st.hp_pct : bars.hp_pct;
    const mp = st.mp_pct != null ? st.mp_pct : bars.mp_pct;
    if (hp != null && Number.isFinite(Number(hp))) {
      const v = Math.max(0, Math.min(100, Number(hp) <= 1 ? Number(hp) * 100 : Number(hp)));
      $('#mHpFill').style.width = `${v.toFixed(0)}%`;
      $('#mHpVal').textContent = `${v.toFixed(0)}%`;
    }
    if (mp != null && Number.isFinite(Number(mp))) {
      const v = Math.max(0, Math.min(100, Number(mp) <= 1 ? Number(mp) * 100 : Number(mp)));
      $('#mMpFill').style.width = `${v.toFixed(0)}%`;
      $('#mMpVal').textContent = `${v.toFixed(0)}%`;
    }

    if (!STATE.modeTouched && $('#mMode') && document.activeElement !== $('#mMode')) {
      $('#mMode').value = st.grind_mode || 'patrol';
    }
    if (!STATE.mapTouched && $('#mMapInput') && document.activeElement !== $('#mMapInput')) {
      if (st.map_id) {
        $('#mMapInput').value = fmtMapLabel(st.map_id, st.map_name);
      }
    }
  }

  async function pullLogs() {
    if (document.visibilityState === 'hidden') return;
    const data = await apiGet('/api/logs?limit=45');
    if (!data || !data.ok) return;
    const tail = Array.isArray(data.tail) && data.tail.length ? data.tail : (data.lines || []);
    const box = $('#mLogs');
    if (!box) return;
    const atBottom = (box.scrollHeight - box.scrollTop - box.clientHeight) < 36;
    box.textContent = tail.length ? tail.join('\n') : '暂无日志';
    if (atBottom) box.scrollTop = box.scrollHeight;
  }

  async function pullMaps() {
    const data = await apiGet('/api/maps');
    if (data && Array.isArray(data.maps)) {
      STATE.maps = data.maps;
    } else if (data && Array.isArray(data.items)) {
      STATE.maps = data.items;
    }
  }

  async function fetchOneFrame() {
    if (STATE.frameMs <= 0 || document.visibilityState === 'hidden' || STATE.frameBusy) return;
    STATE.frameBusy = true;
    const img = $('#mFrame');
    const hint = $('#mFrameHint');
    try {
      const r = await fetch(`/api/frame?t=${Date.now()}`, {
        credentials: 'same-origin',
        cache: 'no-store',
      });
      if (r.status === 401) {
        location.reload();
        return;
      }
      if (r.status === 204) {
        hint.textContent = '小游戏接管中（已暂停画面）';
        hint.classList.remove('hide');
        return;
      }
      if (!r.ok) {
        hint.textContent = '等待首帧...';
        hint.classList.remove('hide');
        return;
      }
      const blob = await r.blob();
      const oldUrl = img.dataset.blobUrl;
      const nextUrl = URL.createObjectURL(blob);
      img.src = nextUrl;
      img.dataset.blobUrl = nextUrl;
      if (oldUrl) URL.revokeObjectURL(oldUrl);
      hint.classList.add('hide');
    } catch {
      hint.textContent = '画面重连中...';
      hint.classList.remove('hide');
    } finally {
      STATE.frameBusy = false;
    }
  }

  function scheduleFrames() {
    clearInterval(STATE.frameTimer);
    if (STATE.frameMs > 0) {
      fetchOneFrame();
      STATE.frameTimer = setInterval(fetchOneFrame, STATE.frameMs);
    } else {
      const hint = $('#mFrameHint');
      if (hint) {
        hint.textContent = '画面已手动暂停（省流）';
        hint.classList.remove('hide');
      }
    }
  }

  function renderSuggest(q) {
    const box = $('#mMapSuggest');
    if (!box) return;
    const key = String(q || '').trim().toLowerCase();
    if (!key || !STATE.maps.length) {
      box.classList.add('hide');
      return;
    }
    const hits = STATE.maps.filter((it) => {
      const id = String(it.id || '').toLowerCase();
      const nm = String(it.name || '').toLowerCase();
      const st = String(it.street || '').toLowerCase();
      return id.includes(key) || nm.includes(key) || st.includes(key);
    }).slice(0, 12);
    if (!hits.length) {
      box.classList.add('hide');
      return;
    }
    box.innerHTML = '';
    hits.forEach((it) => {
      const div = document.createElement('div');
      div.className = 'm-suggest-item';
      div.innerHTML = `<strong>${it.name || it.id}</strong><span class="m-suggest-sub">${it.id}${it.street ? ' · ' + it.street : ''}</span>`;
      div.addEventListener('click', () => {
        $('#mMapInput').value = fmtMapLabel(it.id, it.name);
        STATE.mapTouched = true;
        box.classList.add('hide');
      });
      box.appendChild(div);
    });
    box.classList.remove('hide');
  }

  // 事件绑定
  $('#mRateGroup').addEventListener('click', (ev) => {
    const btn = ev.target.closest('.seg-btn');
    if (!btn) return;
    document.querySelectorAll('#mRateGroup .seg-btn').forEach((b) => b.classList.remove('active'));
    btn.classList.add('active');
    STATE.frameMs = Number(btn.dataset.ms || 0);
    scheduleFrames();
  });

  $('#mMode').addEventListener('change', async () => {
    STATE.modeTouched = true;
    const mode = $('#mMode').value;
    const res = await cmd('update_params', { mode });
    STATE.modeTouched = false;
    if (res && res.ok) toast('运行模式已切换');
    await pullState();
  });

  $('#mMapInput').addEventListener('input', (ev) => {
    STATE.mapTouched = true;
    renderSuggest(ev.target.value);
  });
  $('#mMapInput').addEventListener('blur', () => {
    setTimeout(() => $('#mMapSuggest').classList.add('hide'), 180);
  });
  $('#mBtnClearMap').addEventListener('click', () => {
    $('#mMapInput').value = '';
    STATE.mapTouched = true;
    $('#mMapInput').focus();
  });

  $('#mBtnStart').addEventListener('click', async () => {
    const mode = $('#mMode').value;
    const mapId = resolveMapId($('#mMapInput').value);
    if (mode === 'navigate' && !mapId) {
      toast('跨图寻路请先填写目标地图');
      return;
    }
    const res = await cmd('start', {
      seconds: '0',
      map_id: mapId,
      grind_mode: mode,
      dry_run: $('#mDryRun').checked,
    });
    if (res && res.ok) {
      STATE.mapTouched = false;
      toast('已启动');
    }
    await pullState();
    await pullLogs();
  });

  $('#mBtnPause').addEventListener('click', async () => {
    const res = await cmd('toggle_pause');
    if (res && res.ok) toast(res.paused ? '已暂停' : '已恢复');
    await pullState();
  });

  $('#mBtnStop').addEventListener('click', async () => {
    const res = await cmd('stop');
    if (res && res.ok) toast('已停止');
    await pullState();
    await pullLogs();
  });

  $('#mBtnRefreshLog').addEventListener('click', pullLogs);

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') {
      pullState();
      pullLogs();
      fetchOneFrame();
    }
  });

  // 初始化
  pullMaps();
  pullState();
  pullLogs();
  scheduleFrames();
  setInterval(pullState, 1500);
  setInterval(pullLogs, 3000);
})();
