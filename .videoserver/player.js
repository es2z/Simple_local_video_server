/*
 * シームレスループ対応プレーヤー
 *
 * 仕組み（ダブルバッファ）:
 *   <video> を2枚重ね、表示中(active)の裏で もう1枚(standby) をループ開始点(0秒 or A点)に
 *   シーク済み・一時停止で待機させておく。active が終点(動画末尾 or B点)に達する直前に
 *   standby を再生開始し、動き出した瞬間に表示と音声を入れ替える。
 *   → ループの瞬間にシーク待ち・デコード待ちが発生しないので、つなぎ目が途切れない。
 *   入れ替え後、元の active は次回用に開始点へシークして待機に回る。
 *
 * standby の準備が間に合わない・再生を拒否された等の場合は、通常のシーク方式に自動で切り替える。
 */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const wrap = $('pwrap'), stage = $('stage'), ctrl = $('ctrl');
  const vids = [...stage.querySelectorAll('video')];
  const SRC = vids[0].dataset.src;

  // ===== 設定の保存（localStorage）=====
  const KEY_LOOP = 'vs.loop';                        // 1動画ループ ON/OFF（全動画共通）
  const KEY_VOL = 'vs.vol', KEY_MUTED = 'vs.muted';  // 音量（全動画共通）
  const KEY_AB = 'vs.ab:' + location.pathname;       // A-B点（動画ごと）
  const store = {
    get(k, d) { try { const v = localStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch { return d; } },
    set(k, v) { try { v == null ? localStorage.removeItem(k) : localStorage.setItem(k, JSON.stringify(v)); } catch { } },
  };

  const MIN_AB = 0.1;        // A-B区間の最短長(秒)
  const WARM_BEFORE = 2.5;   // 終点の何秒前に standby を再シークして起こしておくか
  const WARM_AFTER = 8000;   // 準備から何ms以上経っていたら再シークするか（ブラウザが待機中の動画のデコーダを休止させる対策）

  const st = {
    act: 0,                              // 表示中の video の番号
    loop: !!store.get(KEY_LOOP, false),  // 1動画ループ
    a: null, b: null,                    // A-B点（秒）。片方だけなら A〜末尾 / 先頭〜B
    abOn: false,                         // A-Bループ ON/OFF（動画ごとに保存。1動画ループとは排他）
    vol: +store.get(KEY_VOL, 1), muted: !!store.get(KEY_MUTED, false),
    ready: false, prepToken: 0, preparedAt: 0,  // standby の準備状態
    switching: false, swToken: 0,               // 入れ替え中フラグ
    latency: 0.06,   // standby の play() から動き出すまでの秒数（実測で学習）
    swapOK: true,    // false なら入れ替え方式を使わずシーク方式でループ
    dragging: false,
    stat: { flips: 0, fallbacks: 0, lastPrepMs: 0 },  // デバッグ用（コンソールで __vs.st.stat）
  };
  window.__vs = { st, vids };
  const savedAB = store.get(KEY_AB, null);
  if (savedAB) { st.a = savedAB.a ?? null; st.b = savedAB.b ?? null; st.abOn = savedAB.on ?? true; }
  if (st.abOn) st.loop = false;  // 排他

  const cur = () => vids[st.act];
  const sby = () => vids[1 - st.act];
  const dur = () => { const d = cur().duration; return isFinite(d) ? d : 0; };
  const hasAB = () => st.a != null || st.b != null;
  const loopOn = () => st.loop || st.abOn;
  const rStart = () => (st.abOn ? st.a ?? 0 : 0);
  const rEnd = () => { const d = dur(); return st.abOn && st.b != null ? (d ? Math.min(st.b, d) : st.b) : d; };

  // ===== 表示ユーティリティ =====
  function fmt(t, precise) {
    t = Math.max(0, t || 0);
    const h = Math.floor(t / 3600), m = Math.floor(t % 3600 / 60), s = t % 60;
    const ss = precise ? s.toFixed(2).padStart(5, '0') : String(Math.floor(s)).padStart(2, '0');
    return (h ? h + ':' + String(m).padStart(2, '0') : m) + ':' + ss;
  }
  let toastTimer = 0;
  function toast(msg) {
    const el = $('toast');
    el.textContent = msg;
    el.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove('show'), 1600);
  }

  // ===== standby の準備 =====
  function prepareStandby() {
    const token = ++st.prepToken;
    st.ready = false;
    if (!loopOn() || !st.swapOK) return;
    const s = sby();
    s.muted = true;
    if (!s.paused) s.pause();
    const target = rStart();
    let t0 = 0;
    const done = () => {
      if (token !== st.prepToken || s.seeking) return;
      st.ready = true;
      st.preparedAt = performance.now();
      st.stat.lastPrepMs = Math.round(st.preparedAt - t0);
    };
    const go = () => {
      if (token !== st.prepToken) return;
      t0 = performance.now();
      s.addEventListener('seeked', done, { once: true });
      s.currentTime = target;  // 同じ位置でもシークが走り、デコーダが起きる
      // 見張り: ブラウザによってはシークが詰まったまま完了しないことがあるため、遅ければ出し直す
      let retry = 0;
      const watchdog = () => {
        if (token !== st.prepToken || st.ready || ++retry > 5) return;
        s.addEventListener('seeked', done, { once: true });
        s.currentTime = target;
        setTimeout(watchdog, 500);
      };
      setTimeout(watchdog, 500);
    };
    if (s.readyState >= 1) go(); else s.addEventListener('loadedmetadata', go, { once: true });
  }

  // ===== ループ判定（毎フレーム + timeupdate で呼ぶ）=====
  function check() {
    const v = cur();
    if (!loopOn() || v.paused || v.seeking || st.switching || st.dragging) return;
    const d = dur();
    if (!d) return;
    const start = rStart(), end = rEnd();
    if (end - start < MIN_AB) return;
    const t = v.currentTime;
    const lead = st.latency * v.playbackRate + 0.008;  // 動き出しの遅れを見越して少し早めに開始
    if (t >= end - lead) {
      if (st.ready && st.swapOK) doSwitch();
      else if (t >= end - 0.03) seekLoop();  // standby が間に合わない → 通常シーク
    } else if (st.ready && (end - t) / v.playbackRate < WARM_BEFORE &&
               performance.now() - st.preparedAt > WARM_AFTER) {
      prepareStandby();  // 長く待機していた standby を起こしておく
    }
  }

  // 通常のシーク方式ループ（フォールバック）
  function seekLoop() {
    st.stat.fallbacks++;
    const v = cur();
    v.currentTime = rStart();
    if (v.paused) v.play().catch(() => { });
  }

  // standby を再生開始し、動き出したら入れ替える
  function doSwitch() {
    const a = cur(), s = sby(), token = ++st.swToken;
    st.switching = true;
    st.ready = false;
    s.playbackRate = a.playbackRate;
    s.volume = 0;          // 入れ替えるまでは無音で再生（ミュート解除は環境によって一時停止されるため音量で制御）
    s.muted = st.muted;
    const t0 = performance.now();
    // 「再生が始まった」かつ「新しいフレームが実際に画面へ出た」時点で入れ替える（黒フレーム防止）
    let started = false, framed = !s.requestVideoFrameCallback;
    const tryFlip = () => {
      if (token !== st.swToken || !started || !framed) return;
      const lat = (performance.now() - t0) / 1000;
      st.latency = Math.min(0.25, st.latency * 0.6 + lat * 0.4);
      flip();
    };
    if (!framed) s.requestVideoFrameCallback(() => { framed = true; tryFlip(); });
    let p;
    try { p = s.play(); } catch (e) { p = Promise.reject(e); }
    Promise.resolve(p).then(() => {
      if (token !== st.swToken) return;
      started = true;
      tryFlip();
      setTimeout(() => { if (!framed) { framed = true; tryFlip(); } }, 150);  // フレーム通知が来ない環境の保険
    }, err => {
      if (token !== st.swToken) return;
      st.switching = false;
      s.muted = true;
      s.pause();
      if (err && err.name === 'NotAllowedError') {
        st.swapOK = false;
        toast('この環境では簡易ループで動作します');
      }
      seekLoop();
      prepareStandby();
    });
  }

  function flip() {
    const a = cur(), s = sby();
    st.stat.flips++;
    st.act = 1 - st.act;  // 先に入れ替える（a の pause イベントを無視させるため）
    s.volume = st.vol;
    s.classList.add('active');
    a.classList.remove('active');
    a.muted = true;
    a.pause();
    st.switching = false;
    prepareStandby();     // 元の active を次回用に開始点で待機させる
  }

  function cancelSwitch() {
    if (!st.switching) return;
    st.swToken++;
    st.switching = false;
    const s = sby();
    s.muted = true;
    s.pause();
    prepareStandby();
  }

  // ===== 再生操作 =====
  function play() {
    const v = cur();
    if (v.ended && !loopOn()) v.currentTime = 0;
    v.play().catch(() => $('bigplay').hidden = false);
  }
  function togglePlay() {
    if (cur().paused) play();
    else { cancelSwitch(); cur().pause(); }
  }
  function seekTo(t) {
    cancelSwitch();
    const d = dur();
    cur().currentTime = Math.max(0, d ? Math.min(t, d - 0.01) : t);
  }
  function step(frames) {
    cancelSwitch();
    cur().pause();
    seekTo(cur().currentTime + frames / 30);
  }
  function setVolume(v) {
    st.vol = Math.max(0, Math.min(1, v));
    if (st.vol > 0) st.muted = false;
    applyVolume();
  }
  function applyVolume() {
    cur().volume = st.vol;
    cur().muted = st.muted;
    $('vol').value = st.muted ? 0 : st.vol;
    store.set(KEY_VOL, st.vol);
    store.set(KEY_MUTED, st.muted);
  }

  // ===== ループ / A-B =====
  // 1動画ループ と A-Bループ は別フラグ（排他: 片方を ON にするともう片方は OFF）
  function saveAB() { store.set(KEY_AB, hasAB() ? { a: st.a, b: st.b, on: st.abOn } : null); }
  // ループ設定/A-B点を変えた後の共通処理（startChanged: ループ開始点が変わったか）
  function abChanged(startChanged) {
    saveAB();
    store.set(KEY_LOOP, st.loop);
    if (!loopOn()) { cancelSwitch(); st.prepToken++; st.ready = false; return; }
    if (startChanged) { cancelSwitch(); prepareStandby(); }
    else if (!st.ready && !st.switching) prepareStandby();
  }
  function toggleLoop() {
    st.loop = !st.loop;
    const offAB = st.loop && st.abOn;
    if (st.loop) st.abOn = false;
    toast(`1動画ループ: ${st.loop ? 'ON' : 'OFF'}${offAB ? '（A-Bループは OFF）' : ''}`);
    abChanged(true);
  }
  function toggleAB() {
    st.abOn = !st.abOn;
    const offLoop = st.abOn && st.loop;
    if (st.abOn) st.loop = false;
    let msg = `A-Bループ: ${st.abOn ? 'ON' : 'OFF'}`;
    if (st.abOn && !hasAB()) msg += '（A/B点が未設定のため動画全体をループ）';
    else if (offLoop) msg += '（1動画ループは OFF）';
    toast(msg);
    abChanged(true);
  }
  // A/B点を設定したら A-Bループを自動で ON にする
  function enableAB() {
    const was = st.abOn;
    st.abOn = true;
    st.loop = false;
    return !was;
  }
  // A/B点を設定。fromNow=true は「現在位置で上書き」（A を B 以降に置いたら B を外して新しい区間の開始とみなす）
  // 戻り値: 設定できたか
  function setPoint(p, t, fromNow) {
    const d = dur();
    t = Math.max(0, d ? Math.min(t, d) : t);
    if (p === 'a') {
      if (st.b != null && st.b - t < MIN_AB) {
        if (!fromNow) { toast('A点は B点より前にしてください'); return false; }
        st.b = null;
        st.a = t;
        toast(`A点: ${fmt(t, 1)}（B点は解除）`);
      } else {
        st.a = t;
        toast(`A点: ${fmt(t, 1)}`);
      }
      enableAB();
      abChanged(true);
    } else {
      if (st.a != null && t - st.a < MIN_AB) { toast('B点は A点より後ろにしてください'); return false; }
      if (t < MIN_AB) { toast('B点が先頭すぎます'); return false; }
      st.b = t;
      toast(`B点: ${fmt(t, 1)}`);
      abChanged(enableAB());  // OFF→ON になった場合は開始点が変わる
    }
    return true;
  }
  const setA = () => setPoint('a', cur().currentTime, true);
  const setB = () => setPoint('b', cur().currentTime, true);
  function clearPoint(p) {
    if (st[p] == null) return;
    st[p] = null;
    const wasOn = st.abOn;
    if (!hasAB()) st.abOn = false;  // 両方なくなったら A-Bループも OFF
    toast(`${p.toUpperCase()}点を解除${wasOn && !st.abOn ? '（A-Bループ OFF）' : ''}`);
    abChanged(p === 'a' || wasOn !== st.abOn);
  }
  function clearAB() {
    if (!hasAB()) return;
    st.a = st.b = null;
    st.abOn = false;
    toast('A-B点を全解除（A-Bループ OFF）');
    abChanged(true);
  }

  // ===== 全画面 =====
  const isNativeFs = () => (document.fullscreenElement || document.webkitFullscreenElement) === wrap;
  const isFs = () => isNativeFs() || wrap.classList.contains('fs');
  function toggleFs() {
    if (isNativeFs()) { (document.exitFullscreen || document.webkitExitFullscreen).call(document); return; }
    if (wrap.classList.contains('fs')) { wrap.classList.remove('fs'); showCtrl(); return; }
    const req = wrap.requestFullscreen || wrap.webkitRequestFullscreen;
    const pseudo = () => { wrap.classList.add('fs'); showCtrl(); };  // iPhone等: 画面いっぱい表示で代用
    if (!req) return pseudo();
    Promise.resolve(req.call(wrap)).then(() => {
      const v = cur();
      if (v.videoWidth > v.videoHeight && screen.orientation && screen.orientation.lock)
        screen.orientation.lock('landscape').catch(() => { });
    }).catch(pseudo);
  }
  // 全画面中は操作バーを自動で隠す
  let idleTimer = 0;
  function showCtrl() {
    wrap.classList.remove('idle');
    clearTimeout(idleTimer);
    if (isFs() && !cur().paused && !st.dragging && $('abPanel').hidden)  // A-B編集中は隠さない
      idleTimer = setTimeout(() => wrap.classList.add('idle'), 2500);
  }

  // ===== 描画 =====
  const el = {
    play: $('btnPlay'), time: $('time'), mute: $('btnMute'), loop: $('btnLoop'), abOn: $('btnABLoop'),
    a: $('btnA'), b: $('btnB'), clrAll: $('abClearAll'),
    fill: $('seekFill'), knob: $('seekKnob'), buf: $('seekBuf'), ab: $('seekAB'), mA: $('markA'), mB: $('markB'),
  };
  const setText = (e, s) => { if (e.textContent !== s) e.textContent = s; };
  function render() {
    const v = cur(), d = dur(), t = v.currentTime;
    const pct = x => (d ? Math.max(0, Math.min(100, x / d * 100)) : 0) + '%';
    setText(el.play, v.paused ? '▶' : '⏸');
    setText(el.time, `${fmt(t)} / ${fmt(d)}`);
    setText(el.mute, st.muted || st.vol === 0 ? '🔇' : '🔊');
    el.fill.style.width = pct(t);
    el.knob.style.left = pct(t);
    let bufEnd = 0;
    for (let i = 0; i < v.buffered.length; i++)
      if (v.buffered.start(i) <= t + 0.5) bufEnd = Math.max(bufEnd, v.buffered.end(i));
    el.buf.style.width = pct(bufEnd);

    el.loop.classList.toggle('on', st.loop);
    setText(el.loop, st.loop ? '🔁 ループON' : '🔁 ループOFF');
    el.abOn.classList.toggle('on', st.abOn);
    setText(el.abOn, st.abOn ? '🔂 A-B ON' : '🔂 A-B OFF');
    el.ab.classList.toggle('off', !st.abOn);
    el.a.classList.toggle('on', st.a != null);
    el.b.classList.toggle('on', st.b != null);
    setText(el.a, st.a != null ? 'A ' + fmt(st.a, 1) : 'A');
    setText(el.b, st.b != null ? 'B ' + fmt(st.b, 1) : 'B');
    el.clrAll.disabled = !hasAB();
    syncABInputs(false);
    if (hasAB() && d) {  // A-Bループ OFF の間も区間は薄く表示しておく
      const s = st.a ?? 0, e = st.b != null ? Math.min(st.b, d) : d;
      el.ab.style.display = 'block';
      el.ab.style.left = pct(s);
      el.ab.style.width = (Math.max(0, e - s) / d * 100) + '%';
    } else el.ab.style.display = 'none';
    el.mA.style.display = st.a != null && d ? 'block' : 'none';
    el.mB.style.display = st.b != null && d ? 'block' : 'none';
    if (st.a != null) el.mA.style.left = pct(st.a);
    if (st.b != null) el.mB.style.left = pct(st.b);
  }
  function frame() {
    check();
    render();
    requestAnimationFrame(frame);
  }

  // ===== イベント =====
  vids.forEach(v => {
    const isCur = () => v === cur();
    v.addEventListener('timeupdate', () => { if (isCur()) check(); });  // バックグラウンドタブ等で rAF が止まった時の保険
    v.addEventListener('play', () => { if (isCur()) { $('bigplay').hidden = true; showCtrl(); } });
    v.addEventListener('pause', () => { if (isCur()) showCtrl(); });
    v.addEventListener('ended', () => {
      if (!isCur() || st.switching || !loopOn()) return;
      if (st.ready && st.swapOK) doSwitch(); else seekLoop();
    });
    v.addEventListener('error', () => { if (isCur()) toast('動画を読み込めませんでした'); });
  });
  vids[0].addEventListener('loadedmetadata', () => {
    const d = dur();
    if (st.b != null && st.b > d) st.b = null;  // 保存されていたB点が範囲外なら破棄
    if (st.a != null && st.a >= (st.b ?? d) - MIN_AB) st.a = null;
    if (!hasAB()) st.abOn = false;
    if (savedAB && hasAB() && st.abOn) toast('前回の A-B ループを復元しました');
    if (loopOn()) prepareStandby();
  }, { once: true });

  el.play.addEventListener('click', togglePlay);
  $('bigplay').addEventListener('click', e => { e.stopPropagation(); play(); });
  // ===== 映像のタップ操作 =====
  //   シングルタップ: 再生/一時停止（ダブルタップと区別するため DT_MS 待ってから実行）
  //   ダブルタップ  : 左30% = 10秒戻る / 右30% = 10秒進む / 中央 = 全画面切り替え
  //   左右は続けてタップすると 10秒ずつ追加でスキップ（連続スキップ）
  //   全画面で操作バーが隠れている時のシングルタップは、操作バーを出すだけ
  const DT_MS = 280, COMBO_MS = 700, SKIP_SEC = 10;
  let tapTimer = 0, lastTap = null, tapWasIdle = false, combo = null, fxTimer = 0;
  const zoneOf = x => {
    const r = stage.getBoundingClientRect(), f = (x - r.left) / r.width;
    return f < 0.3 ? 'L' : f > 0.7 ? 'R' : 'C';
  };
  function tapFx(z, n) {
    const fx = $('tapfx');
    fx.textContent = z === 'L' ? `⏪ ${n}秒` : `${n}秒 ⏩`;
    fx.className = 'tapfx show ' + (z === 'L' ? 'left' : 'right');
    clearTimeout(fxTimer);
    fxTimer = setTimeout(() => fx.className = 'tapfx', 700);
  }
  function skip(z) {
    seekTo(cur().currentTime + (z === 'L' ? -SKIP_SEC : SKIP_SEC));
    const n = (combo && combo.z === z ? combo.n : 0) + SKIP_SEC;
    combo = { z, n, t: performance.now() };
    tapFx(z, n);
  }
  // wrap の pointerdown で idle が外れる前に状態を覚えておく（stage の方が先に呼ばれる）
  stage.addEventListener('pointerdown', () => { tapWasIdle = wrap.classList.contains('idle'); });
  stage.addEventListener('click', e => {
    if (suppressClick) { suppressClick = false; return; }  // スワイプ直後のクリックは無視
    const now = performance.now(), z = zoneOf(e.clientX);
    if (combo && z === combo.z && now - combo.t < COMBO_MS) {  // 連続スキップ中
      clearTimeout(tapTimer); lastTap = null; skip(z); return;
    }
    if (lastTap && lastTap.z === z && now - lastTap.t < DT_MS) {  // ダブルタップ
      clearTimeout(tapTimer); lastTap = null;
      if (z === 'C') toggleFs(); else skip(z);
      return;
    }
    combo = null;
    const idle = tapWasIdle;
    lastTap = { t: now, z };
    clearTimeout(tapTimer);
    tapTimer = setTimeout(() => { lastTap = null; if (!idle) togglePlay(); }, DT_MS);
  });

  // ===== 横スワイプでシーク（早送り・巻き戻し）=====
  //   移動量は 映像エリアの端から端 = SWIPE_FULL_SEC 秒（動画の長さに関係なく一定）
  //   スワイプ中は一時停止して移動先の映像を表示し、指を離したら確定（再生中だったら再開）
  //   縦の動きはページスクロールに任せる（CSS の touch-action:pan-y）
  const SWIPE_FULL_SEC = 120;
  const SWIPE_SLOP = 12;  // これ以上横に動いたらスワイプとみなす(px)
  let sw = null, suppressClick = false;
  function swipeFx(delta, t, d) {
    const fx = $('swipefx');
    const sign = delta >= 0 ? '⏩ +' : '⏪ -';
    fx.querySelector('.d').textContent = sign + fmt(Math.abs(delta));
    fx.querySelector('.t').textContent = `${fmt(t)} / ${fmt(d)}`;
    fx.classList.add('show');
  }
  // プレビュー用シーク: 前のシークが終わってから次を出す（連続で出すと詰まって表示が更新されなくなるため）
  function previewSeek(s, t) {
    const v = cur();
    if (s.seeking) { s.pending = t; return; }
    s.seeking = true;
    v.addEventListener('seeked', () => {
      s.seeking = false;
      if (s.active && s.pending != null) { const p = s.pending; s.pending = null; previewSeek(s, p); }
    }, { once: true });
    if (v.fastSeek) v.fastSeek(t); else v.currentTime = t;  // fastSeek(近いキーフレーム)が使えるブラウザでは高速に
  }
  function startSwipe() {
    clearTimeout(tapTimer); lastTap = null; combo = null;  // タップ操作は取り消し
    suppressClick = true;
    cancelSwitch();
    const v = cur();
    Object.assign(sw, {
      active: true, wasPlaying: !v.paused, t0: v.currentTime, target: v.currentTime,
      w: stage.getBoundingClientRect().width || 1, seeking: false, pending: null,
    });
    v.pause();
    try { stage.setPointerCapture(sw.id); } catch { }
  }
  function moveSwipe(dx) {
    const d = dur();
    let t = sw.t0 + dx / sw.w * SWIPE_FULL_SEC;
    t = Math.max(0, d ? Math.min(t, d - 0.05) : t);
    if (Math.abs(t - sw.target) < 0.01) return;
    sw.target = t;
    previewSeek(sw, t);
    swipeFx(t - sw.t0, t, d);
  }
  function endSwipe() {
    const s = sw;
    sw = null;
    if (!s || !s.active) return;
    s.active = false;
    const v = cur();
    v.currentTime = s.target;  // 正確な位置に確定
    $('swipefx').classList.remove('show');
    if (s.wasPlaying) v.play().catch(() => { });
    showCtrl();
  }
  stage.addEventListener('pointerdown', e => {
    suppressClick = false;
    if (sw && sw.active) return;
    sw = (e.isPrimary && !e.target.closest('#bigplay')) ? { id: e.pointerId, x0: e.clientX, y0: e.clientY, active: false } : null;
  });
  stage.addEventListener('pointermove', e => {
    if (!sw || e.pointerId !== sw.id) return;
    const dx = e.clientX - sw.x0, dy = e.clientY - sw.y0;
    if (!sw.active) {
      if (Math.abs(dy) > SWIPE_SLOP && Math.abs(dy) > Math.abs(dx)) { sw = null; return; }  // 縦スクロール
      if (Math.abs(dx) < SWIPE_SLOP) return;
      startSwipe();
    }
    moveSwipe(dx);
  });
  stage.addEventListener('pointerup', e => { if (sw && e.pointerId === sw.id) endSwipe(); });
  stage.addEventListener('pointercancel', e => { if (sw && e.pointerId === sw.id) endSwipe(); });

  // ===== A-B 編集パネル =====
  const panel = $('abPanel'), abRows = {};
  // 入力欄に現在の A/B 値を反映（入力中・未確定の欄は上書きしない）
  function syncABInputs(force) {
    for (const p of ['a', 'b']) {
      const r = abRows[p];
      if (!r || (!force && (r.dirty || r.row.contains(document.activeElement)))) continue;
      const t = st[p];
      const m = t == null ? '' : String(Math.floor(t / 60));
      const s = t == null ? '' : (t % 60).toFixed(2);
      if (r.m.value !== m) r.m.value = m;
      if (r.s.value !== s) r.s.value = s;
      r.dirty = false;
    }
  }
  panel.querySelectorAll('.abrow[data-p]').forEach(row => {
    const p = row.dataset.p;
    const [m, s] = row.querySelectorAll('input');
    const r = abRows[p] = { row, m, s, dirty: false };
    const commit = () => {
      if (!r.dirty) return;
      r.dirty = false;
      const ms = m.value.trim(), ss = s.value.trim().replace(',', '.');
      if (!ms && !ss) { clearPoint(p); syncABInputs(true); return; }  // 両方空にしたら解除
      const mv = ms ? Number(ms) : 0, sv = ss ? Number(ss) : 0;
      if (!isFinite(mv) || !isFinite(sv) || mv < 0 || sv < 0) toast('数値を入力してください');
      else setPoint(p, mv * 60 + sv, false);
      syncABInputs(true);
    };
    [m, s].forEach(inp => {
      inp.addEventListener('input', () => { r.dirty = true; });
      inp.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); inp.blur(); commit(); } });
    });
    // 分→秒の欄へ移る間は確定しない。行の外へフォーカスが出たら確定
    row.addEventListener('focusout', e => { if (!row.contains(e.relatedTarget)) commit(); });
    row.querySelector('[data-act=now]').addEventListener('click', () => { setPoint(p, cur().currentTime, true); syncABInputs(true); });
    row.querySelector('[data-act=go]').addEventListener('click', () => { if (st[p] != null) seekTo(st[p]); else toast(`${p.toUpperCase()}点は未設定です`); });
    row.querySelector('[data-act=clr]').addEventListener('click', () => { clearPoint(p); syncABInputs(true); });
  });
  $('btnAB').addEventListener('click', () => {
    panel.hidden = !panel.hidden;
    $('btnAB').classList.toggle('on', !panel.hidden);
    syncABInputs(true);
    showCtrl();
  });
  el.clrAll.addEventListener('click', () => { clearAB(); syncABInputs(true); });

  $('btnPrevF').addEventListener('click', () => step(-1));
  $('btnNextF').addEventListener('click', () => step(1));
  el.mute.addEventListener('click', () => { st.muted = !st.muted; if (!st.muted && st.vol === 0) st.vol = 1; applyVolume(); });
  $('vol').addEventListener('input', e => setVolume(+e.target.value));
  el.loop.addEventListener('click', toggleLoop);
  el.abOn.addEventListener('click', toggleAB);
  el.a.addEventListener('click', () => { setA(); syncABInputs(true); });
  el.b.addEventListener('click', () => { setB(); syncABInputs(true); });
  $('rate').addEventListener('change', e => vids.forEach(v => v.playbackRate = +e.target.value));
  $('btnFs').addEventListener('click', toggleFs);
  ctrl.addEventListener('click', e => { if (e.target.closest('button')) e.target.closest('button').blur(); });
  ['pointermove', 'pointerdown', 'touchstart'].forEach(t => wrap.addEventListener(t, showCtrl, { passive: true }));
  document.addEventListener('fullscreenchange', showCtrl);
  document.addEventListener('webkitfullscreenchange', showCtrl);

  // シークバー（ドラッグ対応）
  const seek = $('seek');
  const seekFromEvent = e => {
    const r = seek.getBoundingClientRect();
    seekTo(Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)) * dur());
  };
  seek.addEventListener('pointerdown', e => { st.dragging = true; seek.setPointerCapture(e.pointerId); seekFromEvent(e); });
  seek.addEventListener('pointermove', e => { if (st.dragging) seekFromEvent(e); });
  const endDrag = () => { st.dragging = false; showCtrl(); };
  seek.addEventListener('pointerup', endDrag);
  seek.addEventListener('pointercancel', endDrag);

  // キーボード操作
  document.addEventListener('keydown', e => {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const ae = document.activeElement;
    if (ae && (ae.tagName === 'TEXTAREA' || ae.tagName === 'SELECT' || (ae.tagName === 'INPUT' && ae.type !== 'range'))) return;
    const k = e.key.length === 1 ? e.key.toLowerCase() : e.key;
    const acts = {
      ' ': togglePlay, k: togglePlay,
      ArrowLeft: () => seekTo(cur().currentTime - 5), ArrowRight: () => seekTo(cur().currentTime + 5),
      ArrowUp: () => setVolume(st.vol + 0.05), ArrowDown: () => setVolume(st.vol - 0.05),
      ',': () => step(-1), '.': () => step(1),
      l: toggleLoop, x: toggleAB, a: setA, b: setB, c: clearAB,
      m: () => el.mute.click(), f: toggleFs,
      Escape: () => { if (wrap.classList.contains('fs')) toggleFs(); },
    };
    if (acts[k]) { e.preventDefault(); acts[k](); showCtrl(); }
  });

  // iOS Safari 対策: 音声付き再生はユーザー操作中に一度 play() した video にしか許可されないため、
  // 最初のタップ/キー操作で待機側の video も一瞬だけ play→pause して許可を得ておく。
  const prime = () => {
    vids.forEach(v => {
      if (v._primed || !v.paused || (st.switching && v === sby())) return;
      v._primed = true;
      if (v === cur()) return;  // 表示中の方はユーザーの再生操作で許可される
      const p = v.play();
      if (p) p.catch(() => { });
      v.pause();
    });
  };
  document.addEventListener('pointerdown', prime, true);
  document.addEventListener('keydown', prime, true);

  // ===== 初期化 =====
  vids.forEach((v, i) => { v.volume = st.vol; v.muted = i === 0 ? st.muted : true; v.src = SRC; });
  $('vol').value = st.muted ? 0 : st.vol;
  play();
  requestAnimationFrame(frame);
})();
