/* Blue365 — MMS 화면 태그 수집기 (읽기 전용 · 브라우저에서만 동작)
 *
 * 쓰는 법
 *   1) 크롬에서 MMS에 평소처럼 로그인합니다.
 *   2) F12 → Console(콘솔) 탭 → 이 파일 내용을 모두 붙여넣고 Enter
 *      (처음이면 크롬이 ‘allow pasting’을 입력하라고 합니다 — 입력 후 다시 붙여넣기)
 *   3) 오른쪽 아래 ‘Blue365 태그 수집’ 창이 뜨면, 왼쪽 메뉴의 화면을 하나씩 눌러
 *      화면마다 5~10초씩 머무릅니다 (값이 한두 번 새로 고쳐질 때까지).
 *   4) 다 돌았으면 [CSV 저장] → MMS_screen_tags_날짜.csv 가 내려받아집니다.
 *
 * 하는 일
 *   - MMS 화면이 스스로 보내는 값 요청(getOpcTagValueInRedis 등)과 응답을 옆에서 ‘보기만’ 합니다.
 *     MMS에 새 요청을 보내거나 값을 바꾸지 않습니다.
 *   - 기록하는 것: 화면(메뉴) 이름, 태그 이름, 받은 값(최근·최소·최대), MMS가 함께 보낸 설명·단위 글자.
 *   - 기록하지 않는 것: 로그인·계정·토큰·비밀번호 (주소에 login/user/auth/token 등이 들어간 요청은 아예 보지 않음,
 *     pwd/pass/token/secret 이름의 칸은 건너뜀). 요청 머리글(Token)도 읽지 않습니다.
 *   - 모은 내용은 이 브라우저(MMS 주소)의 저장소에만 두고, 파일은 [CSV 저장]을 눌렀을 때만 만듭니다.
 *     어디로도 전송하지 않습니다.  [지우기]로 모두 지울 수 있습니다.
 */
(() => {
  'use strict';
  if (window.__B365MMS) { window.__B365MMS.show(); return; }
  const KEY = 'b365-mms-collect-v1';
  const SKIP_URL = /login|logout|passw|pwd|auth|token|captcha|\/user\//i;
  const SKIP_KEY = /pwd|pass|token|secret|cookie|session/i;
  const LABEL_KEY = /^(name|label|desc|description|title|unit|units|unitname|remark|comment|tagdesc|tagname_?cn|tagname_?kr|cname|alias|displayname)$/i;

  /* ── 저장 ─────────────────────────────────────── */
  let S = { scr: '', tags: {}, scrs: {} };
  try { const o = JSON.parse(localStorage.getItem(KEY) || 'null'); if (o && o.tags) S = o; } catch (e) { /* 새로 시작 */ }
  let dirty = false;
  const save = () => { dirty = true; };
  setInterval(() => { if (!dirty) return; dirty = false; try { localStorage.setItem(KEY, JSON.stringify(S)); } catch (e) { /* 저장 공간 부족 — 메모리에는 남음 */ } }, 2000);

  /* ── 태그 판별 ─────────────────────────────────── */
  const isTag = s => typeof s === 'string' && s.length >= 6 && s.length <= 300 &&
    /^[A-Za-z][A-Za-z0-9_#]*\./.test(s) && (s.match(/\./g) || []).length >= 2 && s.includes('_') &&
    !/[\/\\:@?=,;"'<>{}]/.test(s) && !/\s/.test(s.replace(/\[[^\]]*\]/g, ''));
  const num = v => { if (typeof v === 'boolean') return v ? 1 : 0; if (typeof v === 'number') return isFinite(v) ? v : null;
    if (typeof v === 'string' && v.trim() !== '' && !isNaN(+v.replace(/,/g, ''))) return +v.replace(/,/g, ''); return null; };
  const VK = ['value', 'val', 'v', 'tagValue', 'currentValue', 'Value', 'pv', 'tagVal', 'data'];
  const now = () => { const d = new Date(), p = n => String(n).padStart(2, '0'); return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`; };

  /* ── 화면(메뉴) 이름 ───────────────────────────── */
  const firstLine = el => ((el && el.innerText) || '').split('\n').map(x => x.trim()).find(Boolean) || '';
  const inMenu = el => !!(el && el.closest && el.closest('nav,aside,[role=menu],[role=tree],[role=menubar],[class*=menu],[class*=Menu],[class*=sidebar],[class*=Sidebar],[class*=tree],[class*=Tree]'));
  document.addEventListener('click', ev => {
    const t = ev.target; if (!t || (UI.box && UI.box.contains(t)) || !inMenu(t)) return;
    const leaf = firstLine(t.closest('li,a,[role=menuitem],[role=treeitem]') || t);
    if (!leaf || leaf.length > 80) return;
    const path = []; let li = t.closest('li');
    while (li) { const p = li.parentElement && li.parentElement.closest('li'); if (p) { const f = firstLine(p); if (f && f !== leaf && f.length <= 60) path.unshift(f); } li = p; }
    setScr([...path, leaf].join(' > '));
  }, true);
  const setScr = name => { S.scr = name; S.scrs[name] = S.scrs[name] || { first: now(), n: 0 }; save(); UI.paint(); };
  const curScr = () => S.scr || ((document.title || 'MMS') + ' ' + (location.hash || location.pathname));

  /* ── 요청·응답 해석 ─────────────────────────────── */
  function bodyTags(body) {
    const out = [];
    const walk = (x, d) => { if (d > 8 || x == null) return;
      if (typeof x === 'string') { if (isTag(x)) out.push(x); else if (/^[\[{]/.test(x.trim())) { try { walk(JSON.parse(x), d + 1); } catch (e) { /* 글자 */ } } else if (x.includes(',')) x.split(',').forEach(s => isTag(s.trim()) && out.push(s.trim())); return; }
      if (Array.isArray(x)) { x.forEach(v => walk(v, d + 1)); return; }
      if (typeof x === 'object') for (const [k, v] of Object.entries(x)) { if (!SKIP_KEY.test(k)) walk(v, d + 1); } };
    try {
      if (typeof body === 'string') { try { walk(JSON.parse(body), 0); } catch (e) { new URLSearchParams(body).forEach((v, k) => { if (!SKIP_KEY.test(k)) walk(v, 0); }); } }
      else if (body instanceof URLSearchParams || (typeof FormData !== 'undefined' && body instanceof FormData)) body.forEach((v, k) => { if (!SKIP_KEY.test(k)) walk(v, 0); });
      else if (body && typeof body === 'object' && !(body instanceof Blob) && !(body instanceof ArrayBuffer)) walk(body, 0);
    } catch (e) { /* 모르는 형식 */ }
    return [...new Set(out)];
  }
  function respInfo(j, asked) {
    const vals = {}, desc = {};
    const walk = (x, d) => { if (d > 9 || x == null || typeof x !== 'object') return;
      if (Array.isArray(x)) {
        if (asked.length > 1 && x.length === asked.length && x.every(v => num(v) !== null)) x.forEach((v, i) => { if (!(asked[i] in vals)) vals[asked[i]] = num(v); });
        x.forEach(v => walk(v, d + 1)); return; }
      const ent = Object.entries(x).filter(([k]) => !SKIP_KEY.test(k));
      for (const [k, v] of ent) {                       // {태그: 값} · {태그: {value: 값}}
        if (!isTag(k)) continue;
        if (num(v) !== null) vals[k] = num(v);
        else if (v && typeof v === 'object') { const vk = VK.find(q => num(v[q]) !== null); if (vk) vals[k] = num(v[vk]);
          const ds = ent.length && Object.entries(v).filter(([q, s]) => LABEL_KEY.test(q) && typeof s === 'string' && s.trim() && s.length <= 80 && !isTag(s)).map(([q, s]) => `${q}=${s.trim()}`);
          if (ds && ds.length) desc[k] = ds.join(' · '); }
      }
      const tk = ent.find(([, v]) => isTag(v));          // {tagName: 태그, value: 값, desc: …}
      if (tk) { const t = tk[1];
        const vk = VK.find(q => q in x && num(x[q]) !== null); if (vk) vals[t] = num(x[vk]);
        const ds = ent.filter(([q, s]) => q !== tk[0] && LABEL_KEY.test(q) && typeof s === 'string' && s.trim() && s.length <= 80 && !isTag(s)).map(([q, s]) => `${q}=${s.trim()}`);
        if (ds.length) desc[t] = ds.join(' · '); }
      for (const [, v] of ent) if (v && typeof v === 'object') walk(v, d + 1); };
    walk(j, 0);
    return { vals, desc };
  }
  function onPair(url, body, text, scr) {
    if (SKIP_URL.test(url)) return;
    let j = null;
    if (text && typeof text === 'object') j = text;
    else if (typeof text === 'string' && /^[\s]*[\[{]/.test(text)) { try { j = JSON.parse(text); } catch (e) { return; } }
    const asked = bodyTags(body);
    if (!j && !asked.length) return;
    const { vals, desc } = j ? respInfo(j, asked) : { vals: {}, desc: {} };
    const all = new Set([...asked, ...Object.keys(vals), ...Object.keys(desc)]);
    if (!all.size) return;
    const t = now(), api = url.replace(/^https?:\/\/[^/]+/, '').split('?')[0];
    all.forEach(tag => {
      const r = S.tags[tag] = S.tags[tag] || { scr: {}, n: 0, v: null, lo: null, hi: null, desc: '', dom: '', api: '', first: t, last: t };
      r.scr[scr] = 1; r.last = t; r.api = r.api || api;
      const v = vals[tag]; if (v != null) { r.n++; r.v = v; r.lo = r.lo == null ? v : Math.min(r.lo, v); r.hi = r.hi == null ? v : Math.max(r.hi, v); }
      if (desc[tag] && !r.desc) r.desc = desc[tag];
    });
    S.scrs[scr] = S.scrs[scr] || { first: t, n: 0 }; S.scrs[scr].n++;
    save(); domSoon(); UI.paint();
  }

  /* ── 화면 글자 (태그가 HTML 속성에 들어 있으면 옆 글자를 함께) ── */
  let domT = 0, domAt = 0;   // 값이 계속 들어와도 3초에 한 번은 화면 글자를 읽음
  const domSoon = () => { if (domT) return; domT = setTimeout(() => { domT = 0; domAt = Date.now(); domScan(); }, Math.max(800, 3000 - (Date.now() - domAt))); };
  function domScan() {
    try {
      document.querySelectorAll('*').forEach(el => {
        if (UI.box && UI.box.contains(el)) return;
        for (const a of el.attributes || []) {
          if (!isTag(a.value) || !S.tags[a.value] || S.tags[a.value].dom) continue;
          const host = el.closest('tr,li,g,[class*=item],[class*=card],div') || el;
          const txt = (el.getAttribute('title') || host.innerText || host.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 80);
          if (txt) { S.tags[a.value].dom = txt; save(); }
        }
      });
    } catch (e) { /* 무시 */ }
  }

  /* ── 가로채기 (보기만) ─────────────────────────── */
  const XO = XMLHttpRequest.prototype.open, XS = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (m, u) { this.__b365u = String(u || ''); return XO.apply(this, arguments); };
  XMLHttpRequest.prototype.send = function (body) {
    const u = this.__b365u || '';
    if (!SKIP_URL.test(u)) { const scr = curScr();
      this.addEventListener('load', () => { try {
        const rt = this.responseType; const t = rt === '' || rt === 'text' ? this.responseText : rt === 'json' ? this.response : null;
        onPair(u, body, t, scr); } catch (e) { /* 무시 */ } }); }
    return XS.apply(this, arguments);
  };
  const F0 = window.fetch;
  if (F0) window.fetch = function (input, init) {
    const u = typeof input === 'string' ? input : (input && input.url) || '', scr = curScr(), body = init && init.body;
    const p = F0.apply(this, arguments);
    if (!SKIP_URL.test(u)) p.then(r => r.clone().text().then(t => onPair(u, body, t, scr))).catch(() => {});
    return p;
  };

  /* ── CSV ───────────────────────────────────────── */
  const csvCell = v => { const s = v == null ? '' : String(v); return /[",\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s; };
  function csv() {
    const head = ['화면(메뉴)', '태그', '최근 값', '최소', '최대', '받은 횟수', '설명(MMS)', '화면 글자', '요청 주소', '처음 본 시각', '마지막 시각', '같은 태그가 나온 화면 수'];
    const rows = [];
    Object.entries(S.tags).forEach(([tag, r]) => { const scrs = Object.keys(r.scr);
      scrs.forEach(s => rows.push([s, tag, r.v, r.lo, r.hi, r.n, r.desc, r.dom, r.api, r.first, r.last, scrs.length])); });
    rows.sort((a, b) => a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : a[1] < b[1] ? -1 : 1);
    return '﻿' + [head, ...rows].map(r => r.map(csvCell).join(',')).join('\r\n');
  }
  function download() {
    const d = new Date(), p = n => String(n).padStart(2, '0');
    const name = `MMS_screen_tags_${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}_${p(d.getHours())}${p(d.getMinutes())}.csv`;
    const a = document.createElement('a'); a.href = URL.createObjectURL(new Blob([csv()], { type: 'text/csv;charset=utf-8' })); a.download = name;
    document.body.appendChild(a); a.click(); setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1500);
  }

  /* ── 작은 창 ───────────────────────────────────── */
  const UI = { box: null };
  UI.build = () => {
    const b = document.createElement('div'); UI.box = b;
    b.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:2147483647;width:300px;background:#fff;color:#191f28;border-radius:16px;box-shadow:0 8px 28px rgba(0,0,0,.25);font:13px/1.45 system-ui,"Malgun Gothic",sans-serif;padding:14px 16px';
    b.innerHTML = `<div style="display:flex;align-items:center;gap:8px;margin-bottom:6px"><b style="font-size:14px">Blue365 태그 수집</b><span data-k="dot" style="width:8px;height:8px;border-radius:50%;background:#3182F6"></span><span style="flex:1"></span><button data-k="min" title="접기" style="border:0;background:none;font-size:16px;cursor:pointer;color:#8b95a1">–</button></div>
      <div data-k="body"><div style="color:#4e5968">지금 화면</div><input data-k="scr" style="width:100%;box-sizing:border-box;border:1px solid #e5e8eb;border-radius:8px;padding:6px 8px;margin:2px 0 8px;font:inherit" placeholder="메뉴를 누르면 자동으로 채워짐 (직접 고쳐도 됨)">
      <div data-k="stat" style="color:#4e5968;margin-bottom:10px"></div>
      <div style="display:flex;gap:6px"><button data-k="save" style="flex:1;border:0;border-radius:10px;padding:8px;background:#3182F6;color:#fff;font-weight:700;cursor:pointer">CSV 저장</button><button data-k="clr" style="border:0;border-radius:10px;padding:8px 10px;background:#f2f4f6;color:#4e5968;cursor:pointer">지우기</button></div>
      <div style="color:#8b95a1;font-size:11.5px;margin-top:8px">보기만 합니다 · 계정·토큰은 기록하지 않음 · 파일은 이 PC에만 저장</div></div>`;
    document.body.appendChild(b);
    const q = k => b.querySelector(`[data-k="${k}"]`);
    q('save').onclick = download;
    q('clr').onclick = () => { if (confirm('모은 태그를 모두 지울까요?')) { S = { scr: S.scr, tags: {}, scrs: {} }; try { localStorage.removeItem(KEY); } catch (e) { /* 무시 */ } UI.paint(); } };
    q('min').onclick = () => { const bd = q('body'); bd.hidden = !bd.hidden; q('min').textContent = bd.hidden ? '+' : '–'; };
    q('scr').onchange = () => { const v = q('scr').value.trim(); if (v) setScr(v); };
    UI.q = q;
  };
  let lastPaint = 0;
  UI.paint = () => {
    if (!UI.box) return; const t = Date.now(); if (t - lastPaint < 400) return; lastPaint = t;
    const q = UI.q, nT = Object.keys(S.tags).length, nV = Object.values(S.tags).filter(r => r.n > 0).length, nS = Object.keys(S.scrs).length;
    const here = Object.values(S.tags).filter(r => r.scr[curScr()]).length;
    if (document.activeElement !== q('scr')) q('scr').value = S.scr;
    q('stat').innerHTML = `화면 <b>${nS}</b>개 · 태그 <b>${nT}</b>개 (값 받은 태그 ${nV})<br>지금 화면 태그 <b>${here}</b>개`;
    q('dot').style.opacity = q('dot').style.opacity === '0.3' ? '1' : '0.3';
  };
  UI.show = () => { if (UI.box) UI.box.hidden = false; };
  UI.build(); UI.paint();
  window.__B365MMS = { show: UI.show, csv, data: () => S };
  console.log('%cBlue365 태그 수집 시작 — 왼쪽 메뉴의 화면을 하나씩 열어 주세요 (화면마다 5~10초)', 'color:#3182F6;font-weight:700');
})();
