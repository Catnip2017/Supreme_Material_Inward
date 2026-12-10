/**
 * static/js/migo_105_split.js
 *
 * MIGO 105 line table with "Release as" (Normal / Split batch) and "Characteristics" per line.
 *
 * - Does nothing unless the server says the feature is on for this user
 *   (/api/migo_105_split/config). With the switch off, the MIGO 105 page is exactly as before.
 * - One table: this script adds two columns to the page's own line table, "Characteristics" (next to
 *   Storage Location) and "Release as". A line switched to Split opens its parts block directly under its
 *   row; a Normal line can open its characteristics the same way. Batch and Storage Location of a Normal
 *   line are still the table's own fields, exactly as before.
 * - A document with no split line and no characteristic on any line is posted by the normal 105 run
 *   (/api/run_migo_105). As soon as a line is split or has a characteristic, the Post button sends it to
 *   /api/run_migo_105_split instead. Every rule is checked again on the server.
 * - Characteristics come from the material master (the nightly ZMM07 load) and are read-only
 *   data: /api/material_master/<material>. A line with nothing selected sends no characteristics.
 * - Admin-only controls (Check only, Show data sent) appear for SuperAdmins; the server re-checks.
 * - The half-filled form is kept as a per-user draft: /api/draft/migo_105_split/<id>.
 */
(function () {
  'use strict';

  var idEl = document.getElementById('history_id_migo105');
  var historyId = idEl ? (parseInt(idEl.value, 10) || 0) : 0;
  var mount = document.getElementById('migo105SplitMount');
  var postBtn = document.getElementById('migo105Btn');
  if (!historyId || !mount || !postBtn || postBtn.disabled) return;   // posted already / blocked / no mount

  var MAX_PARTS = 10;
  var BATCH_MAX = 10;
  var PILL_MAX = 6;               // a characteristic with up to this many allowed values is shown as buttons

  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }
  function getJson(url, tries) {
    return fetch(url, { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .catch(function (e) {
        if (tries > 0) {
          return new Promise(function (res) { setTimeout(res, 800); })
            .then(function () { return getJson(url, tries - 1); });
        }
        throw e;
      });
  }
  // quantity in thousandths, or null when it is not a plain number with at most 3 decimals
  function milli(s) {
    var t = String(s == null ? '' : s).replace(/[,\s]/g, '');
    if (!/^\d+(\.\d{1,3})?$/.test(t)) return null;
    var p = t.split('.');
    return parseInt(p[0], 10) * 1000 + (p[1] ? parseInt((p[1] + '00').slice(0, 3), 10) : 0);
  }
  function fmtMilli(m) {
    var neg = m < 0; if (neg) m = -m;
    var i = Math.floor(m / 1000), f = m % 1000;
    return (neg ? '-' : '') + i + (f ? '.' + ('00' + f).slice(-3).replace(/0+$/, '') : '');
  }
  function clone(o) { return JSON.parse(JSON.stringify(o)); }

  var cfg = null;
  var items = [];                 // [{line, item_no, material, short_text, unit, qty, batch}]
  var lines = {};                 // item_no -> {mode, parts:[...], cls:{open, chars, extra}, flash}
  var masters = {};               // material -> {state:'loading'|'ok'|'err', data}
  var locations = [];             // [{code, description}]
  var checkOnly = false;
  var showData = false;
  var showBot = false;
  var botData = '';
  var loadedDraft = false;
  var saveTimer = null;
  var lastSaved = null;
  var errorsShown = [];
  var obs = null;                 // watches the table body for rows the page (re)builds

  // ------------------------------------------------------------------ start
  getJson('/api/migo_105_split/config', 1).then(function (c) {
    if (c && c.success && c.enabled) { cfg = c; init(); }
  }).catch(function () { /* feature stays off */ });

  function init() {
    injectCss();
    getJson('/api/migo_matched_pairs/' + historyId, 2).then(function (d) {
      var raw = (d && d.items) || [];
      items = raw.map(function (it, idx) {
        return {
          line: it.line || (idx + 1),
          item_no: String(it.item_no == null ? '' : it.item_no).trim(),
          material: String(it.material_code == null ? '' : it.material_code).trim(),
          short_text: it.short_text || '',
          unit: it.unit || '',
          qty: it.qty_actual == null ? '' : String(it.qty_actual),
          batch: it.batch || ''
        };
      });
      if (!items.length) return;
      if (items.some(function (i) { return !i.item_no; })) {
        mount.innerHTML = '<div class="msp-card msp-muted">Split batch release is not available for this record ' +
          '(its line items were saved before PO item numbers were kept).</div>';
        return;
      }
      items.forEach(function (i) { lines[i.item_no] = newLine(); });
      // the table's own box stops scrolling at 340 px so the blocks under the rows are never cramped
      var tb0 = $('migo105ItemsBody');
      var tbl = tb0 && tb0.closest ? tb0.closest('table') : null;
      if (tbl && tbl.parentNode && tbl.parentNode.style) tbl.parentNode.style.maxHeight = 'none';
      renderAll();
      watchMainTable();
      preloadMasters();
      getJson('/api/storage_locations', 1).then(function (r) {
        locations = (r && r.data) || [];
      }).catch(function () { locations = []; });
      restoreDraft();
      wrapSubmit();
    }).catch(function () { /* feature stays off */ });
  }

  // --------------------------------------------------------------- the model
  function newLine() { return { mode: 'normal', parts: [], cls: { open: false, chars: {}, extra: [] }, flash: '' }; }
  function newPart() {
    var loc = $('storageLocation105');
    return { qty: '', location: loc ? loc.value : '', batch: '', chars: {}, extra: [], open: false };
  }
  function anySplit() {
    return items.some(function (i) { return lines[i.item_no] && lines[i.item_no].mode === 'split'; });
  }
  // A Normal line with any characteristic selected is classified without any split. It is sent as "chars" on
  // the normal line; the server hands the robot ONE row for the item and the robot classifies it.
  function hasCls(ln) { return ln.mode !== 'split' && collectChars(ln.cls).length > 0; }
  function anyClassified() {
    return items.some(function (i) { var l = lines[i.item_no]; return l && hasCls(l); });
  }
  // the split route (and these rules) is used when a line is split OR classified; otherwise the normal 105 runs
  function usesPanel() { return anySplit() || anyClassified(); }
  // data-p is a part number, or "c" for the characteristics of a Normal line
  function partOf(ln, pAttr) {
    return String(pAttr) === 'c' ? ln.cls : ln.parts[parseInt(pAttr, 10)];
  }
  function collectChars(holder) {
    var chars = [];
    Object.keys(holder.chars).forEach(function (code) {
      var c = holder.chars[code];
      if (c && String(c.value || '').trim()) chars.push({ code: code, description: c.description, value: c.value, text: c.text || '' });
    });
    holder.extra.forEach(function (x) {
      if (String(x.value || '').trim() || String(x.description || '').trim()) {
        chars.push({ code: '', description: String(x.description || '').trim(), value: String(x.value || '').trim(), text: '' });
      }
    });
    return chars;
  }
  function itemByNo(no) {
    for (var i = 0; i < items.length; i++) if (items[i].item_no === no) return items[i];
    return null;
  }

  // ------------------------------------------------------- the material master
  var masterQueue = [];
  var masterBusy = 0;
  function loadMaster(material) {
    if (!material || masters[material]) return;
    masters[material] = { state: 'loading' };
    masterQueue.push(material);
    pumpMasters();
  }
  // at most 3 requests at a time, so a long document does not flood the server
  function pumpMasters() {
    while (masterBusy < 3 && masterQueue.length) {
      (function (material) {
        masterBusy++;
        getJson('/api/material_master/' + encodeURIComponent(material), 1).then(function (r) {
          masters[material] = { state: 'ok', data: (r && r.master) || { found: false, chars: [] },
                                status: (r && r.status) || {} };
        }).catch(function () {
          masters[material] = { state: 'err' };
        }).then(function () {
          masterBusy--;
          renderMaterial(material);
          pumpMasters();
        });
      })(masterQueue.shift());
    }
  }
  function preloadMasters() {
    items.forEach(function (i) { loadMaster(i.material); });
  }
  function charsOf(material) {
    var m = masters[material];
    return (m && m.state === 'ok' && m.data && m.data.chars) || [];
  }
  function isBatchNumberChar(c) {
    return /^PP0002$/i.test(String(c.code || '').trim()) ||
      String(c.description || '').trim().replace(/\s+/g, ' ').toLowerCase() === 'batch number';
  }
  // the characteristics a person can choose; SAP fills the others itself
  function selectable(material) {
    return charsOf(material).filter(function (c) {
      if (c.is_ps && !(c.values && c.values.length)) return false;
      return !isBatchNumberChar(c);
    });
  }
  function renderMaterial(material) {
    quiet(function () {
      items.forEach(function (it) { if (it.material === material) renderLine(it); });
    });
  }

  // -------------------------------------------------------- modes and parts
  function setMode(no, mode) {
    var ln = lines[no]; if (!ln) return;
    ln.mode = mode;
    if (mode === 'split') {
      while (ln.parts.length < 2) ln.parts.push(newPart());
      loadMaster(itemByNo(no).material);
    }
    changed(true, no);
  }
  function toggleChars(no) {
    var ln = lines[no]; if (!ln || ln.mode === 'split') return;
    ln.cls.open = !ln.cls.open;
    loadMaster(itemByNo(no).material);
    changed(true, no);
  }

  // ------------------------------------- the page's own line table: what is in it
  function lineRow(i) {
    return document.querySelector('#migo105ItemsBody tr[data-line="' + i.line + '"]');
  }
  function tableSloc(i) {
    // the location chosen for this line in the table's own Storage Location column ('' = "same as above")
    var row = lineRow(i);
    var sel = row ? row.querySelector('select.line-sloc') : null;
    return sel ? String(sel.value || '').trim().toUpperCase() : '';
  }
  function topSloc() {
    var top = $('storageLocation105');
    return top ? String(top.value || '').trim().toUpperCase() : '';
  }
  // The location a Normal line really gets: its own choice in the table, else the document location at the top.
  function normalLoc(i) { return tableSloc(i) || topSloc(); }
  // While a line is split, the table's Storage Location for THAT line is switched off (its parts have their own
  // locations below); Normal lines keep theirs. Only selects switched off here are switched on again.
  function syncTableLocations() {
    var sels = document.querySelectorAll('#migo105ItemsBody select.line-sloc');
    Array.prototype.forEach.call(sels, function (sel) {
      var tr = sel.closest ? sel.closest('tr[data-line]') : null;
      var lineNo = tr ? parseInt(tr.getAttribute('data-line'), 10) : NaN;
      var isSplit = items.some(function (i) { return i.line === lineNo && lines[i.item_no] && lines[i.item_no].mode === 'split'; });
      if (isSplit) {
        if (!sel.disabled) { sel.disabled = true; sel.setAttribute('data-msp-off', '1'); sel.title = 'Chosen per part, in the block under this line'; }
      } else if (sel.getAttribute('data-msp-off')) {
        sel.disabled = false; sel.removeAttribute('data-msp-off'); sel.title = '';
      }
    });
  }
  function syncMainRows() {
    var rows = document.querySelectorAll('#migo105ItemsBody tr[data-line]');
    for (var r = 0; r < rows.length; r++) {
      var lineNo = parseInt(rows[r].getAttribute('data-line'), 10);
      var inp = rows[r].querySelector('.batch-input');
      if (!inp) continue;
      var isSplit = items.some(function (i) { return i.line === lineNo && lines[i.item_no] && lines[i.item_no].mode === 'split'; });
      if (isSplit) {
        if (!inp.hasAttribute('data-msp-off')) { inp.setAttribute('data-msp-off', inp.placeholder || ''); }
        inp.disabled = true; inp.placeholder = '(per part, below)';
      } else if (inp.hasAttribute('data-msp-off')) {
        inp.disabled = false; inp.placeholder = inp.getAttribute('data-msp-off'); inp.removeAttribute('data-msp-off');
      }
    }
  }

  // ------------------------------------------------------------------ styles
  function injectCss() {
    if ($('mspCss')) return;
    var st = document.createElement('style');
    st.id = 'mspCss';
    st.textContent = [
      '.msp-card{margin-top:16px;border:1px solid #ddd6fe;border-radius:8px;overflow:hidden;background:#fff}',
      '.msp-head{background:#f3ecff;color:#5b21b6;padding:9px 16px;font-weight:700;font-size:13px;display:flex;gap:12px;align-items:center;flex-wrap:wrap}',
      '.msp-muted{padding:12px 16px;color:#6b7280;font-size:12.5px;margin-top:16px;border:1px dashed #c4b5fd;border-radius:8px}',
      '.matched-105-table td.msp-ctd,.matched-105-table td.msp-mtd{white-space:nowrap}',
      '.matched-105-table td.msp-ctd{min-width:130px}',
      '.msp-per{font-size:12px;color:#5b21b6;font-style:italic}',
      '.msp-cbtn{background:#fff;border:1.5px solid #c4b5fd;color:#5b21b6;border-radius:6px;padding:4px 10px;font-size:12px;cursor:pointer;min-height:30px;text-align:left;width:100%;box-sizing:border-box}',
      '.msp-cbtn:hover{background:#f3ecff}',
      '.msp-cbtn.set{background:#ede9fe;font-weight:600}',
      '.msp-cbtn.none{color:#6b7280;border-color:#e5e7eb}',
      '.msp-toggle{display:flex;gap:0}',
      '.msp-toggle button{border:1px solid #c4b5fd;background:#fff;color:#5b21b6;padding:4px 12px;font-size:12px;cursor:pointer;min-height:30px}',
      '.msp-toggle button:first-child{border-radius:6px 0 0 6px}.msp-toggle button:last-child{border-radius:0 6px 6px 0;border-left:0}',
      '.msp-toggle button.on{background:#7c3aed;color:#fff;border-color:#7c3aed}',
      'tr.msp-xtr>td{padding:0 !important;background:#fff;border-bottom:1px solid #eee;white-space:normal !important}',
      '.msp-split{margin:6px 14px 14px 46px;border:2px solid #7c3aed;border-radius:8px;background:#faf8ff;overflow:visible}',
      '.msp-split-head{background:#f3ecff;padding:9px 14px;display:flex;flex-wrap:wrap;gap:8px 14px;align-items:center;border-radius:6px 6px 0 0;font-size:12.5px;color:#374151}',
      '.msp-item{font-weight:700;color:#4c1d95;font-size:13px}',
      '.msp-cpanel{margin:6px 14px 12px 46px;border:1.5px solid #ddd6fe;border-radius:8px;background:#faf8ff;padding:10px 14px}',
      '.msp-cpanel-head{display:flex;flex-wrap:wrap;gap:4px 14px;align-items:baseline;font-size:12.5px;color:#374151;margin-bottom:6px}',
      '.msp-parts{padding:12px 14px}',
      '.msp-part{border:1px solid #ddd6fe;border-radius:8px;padding:10px 12px;margin-bottom:10px;background:#fff}',
      '.msp-part-row{display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end}',
      '.msp-f{display:flex;flex-direction:column;font-size:11px;color:#6b7280;gap:2px}',
      '.msp-f input,.msp-f select{padding:5px 8px;font-size:12.5px;border:1.5px solid #ddd6fe;border-radius:5px;background:#fff;color:#1f2937}',
      '.msp-f input:focus,.msp-f select:focus{outline:none;border-color:#7c3aed}',
      '.msp-w-qty{width:110px}.msp-w-loc{width:130px}.msp-w-batch{width:130px}',
      '.msp-pnum{font-weight:700;color:#4c1d95;font-size:12.5px;align-self:center;min-width:48px}',
      '.msp-x{border:0;background:transparent;color:#b91c1c;cursor:pointer;font-size:12px;padding:4px 6px}',
      '.msp-link{border:0;background:transparent;color:#5b21b6;cursor:pointer;font-size:12px;padding:4px 6px;text-decoration:underline}',
      '.msp-chars{margin-top:8px;display:flex;gap:10px;flex-wrap:wrap}',
      '.msp-chars .msp-f{min-width:210px}',
      '.msp-chars .msp-f input,.msp-chars .msp-f select{max-width:260px}',
      '.msp-chrow{display:flex;flex-wrap:wrap;gap:6px 12px;align-items:center;margin-top:8px}',
      '.msp-chl{width:240px;font-size:12.5px;color:#374151}',
      '.msp-pills{display:flex;flex-wrap:wrap;gap:6px}',
      '.msp-pill{background:#fff;border:1.5px solid #ddd6fe;color:#374151;border-radius:99px;padding:4px 12px;font-size:12.5px;cursor:pointer;min-height:30px}',
      '.msp-pill:hover{background:#f3ecff}',
      '.msp-pill.on{background:#7c3aed;color:#fff;border-color:#7c3aed}',
      '.msp-note{font-size:11.5px;color:#6b7280;margin-top:6px}',
      '.msp-code{display:inline-block;background:#ede9fe;color:#5b21b6;border-radius:4px;padding:0 6px;font-size:11px;font-weight:700;margin-right:4px}',
      '.msp-warn{color:#92400e}',
      '.msp-flash{font-size:12.5px;color:#14532d;font-weight:600}',
      '.msp-sum{font-size:12px;font-weight:600;padding:3px 10px;border-radius:99px;margin-left:auto;white-space:nowrap}',
      '.msp-sum.ok{background:#dcfce7;color:#14532d}.msp-sum.bad{background:#fee2e2;color:#7f1d1d}',
      '.msp-add{border:1px dashed #a78bfa;background:#fff;color:#5b21b6;border-radius:6px;padding:4px 10px;font-size:12px;cursor:pointer;margin-right:8px;min-height:30px}',
      '.msp-errors{margin:10px 16px;padding:10px 14px;background:#fff5f5;border:1px solid #e17055;color:#b91c1c;border-radius:8px;font-size:12.5px}',
      '.msp-errors ul{margin:4px 0 0 18px;padding:0}',
      '.msp-admin{padding:10px 16px;border-top:1px solid #ede9fe;background:#fafafa;font-size:12.5px}',
      '.msp-admin label{font-weight:600;color:#7a1f1f}',
      '.msp-admin pre{max-height:260px;overflow:auto;background:#111827;color:#d1fae5;padding:10px;border-radius:6px;font-size:11.5px;margin:8px 0 0}',
      '.msp-dd{position:relative}',
      '.msp-dd-list{display:none;position:absolute;top:100%;left:0;z-index:60;min-width:240px;max-height:220px;overflow-y:auto;background:#fff;border:1px solid #dfe3e8;border-radius:6px;box-shadow:0 4px 14px rgba(0,0,0,.12)}',
      '.msp-dd-list.show{display:block}',
      '.msp-dd-list.up{top:auto;bottom:100%}',
      '.msp-dd-item{padding:6px 10px;cursor:pointer;font-size:12.5px;border-bottom:1px solid #f5f5f5;color:#1f2937}',
      '.msp-dd-item:hover{background:#f3ecff}',
      '.msp-dd-item b{color:#5b21b6;margin-right:6px}'
    ].join('\n');
    document.head.appendChild(st);
  }

  // --------------------------------------------------------- html of the pieces
  function masterNote(m) {
    if (!m || m.state === 'loading') return '<div class="msp-note">Loading characteristics…</div>';
    if (m.state === 'err') return '<div class="msp-note msp-warn">Could not load the material master. You can still add characteristics by hand below.</div>';
    var out = '';
    if (m.status && m.status.loaded === false) {
      out += '<div class="msp-note msp-warn">The material master has not been loaded yet. Add characteristics by hand below.</div>';
    } else if (m.status && m.status.stale) {
      out += '<div class="msp-note msp-warn">The material master was last loaded ' +
        esc(Math.round(m.status.age_hours || 0)) + ' hours ago and may be out of date.</div>';
    }
    if (!m.data || !m.data.found) {
      out += '<div class="msp-note msp-warn">This material is not in the material master. Add characteristics by hand below if SAP asks for them.</div>';
    } else if (!(m.data.chars && m.data.chars.length)) {
      out += '<div class="msp-note">This material has no characteristics in the material master.</div>';
    }
    return out;
  }

  // one characteristic: buttons when it has a few allowed values, a list when it has many, a text box when it has none
  function charControl(no, pi, c, part) {
    var cur = part.chars[c.code] ? part.chars[c.code].value : '';
    var label = '<span class="msp-code">' + esc(c.code) + '</span>' + esc(c.description || '');
    var vals = c.values || [];
    var at = ' data-no="' + esc(no) + '" data-p="' + pi + '" data-code="' + esc(c.code) + '"';
    var known = false;
    if (vals.length && vals.length <= PILL_MAX) {
      var pills = vals.map(function (v) {
        var on = String(v.value) === String(cur);
        if (on) known = true;
        return '<button type="button" class="msp-pill' + (on ? ' on' : '') + '" data-act="pick"' + at + ' data-val="' + esc(v.value) +
          '" aria-pressed="' + (on ? 'true' : 'false') + '">' + esc(v.value) + (v.text ? ' — ' + esc(v.text) : '') + '</button>';
      }).join('');
      if (cur && !known) {
        pills += '<button type="button" class="msp-pill on" data-act="pick"' + at + ' data-val="' + esc(cur) + '" aria-pressed="true">' + esc(cur) + '</button>';
      }
      return '<div class="msp-chrow"><div class="msp-chl">' + label + '</div><div class="msp-pills">' + pills + '</div></div>';
    }
    if (vals.length) {
      var opts = '<option value="">— not set —</option>' + vals.map(function (v) {
        var sel = String(v.value) === String(cur);
        if (sel) known = true;
        return '<option value="' + esc(v.value) + '"' + (sel ? ' selected' : '') + '>' +
          esc(v.value) + (v.text ? ' — ' + esc(v.text) : '') + '</option>';
      }).join('');
      if (cur && !known) opts += '<option value="' + esc(cur) + '" selected>' + esc(cur) + '</option>';
      return '<div class="msp-chars"><label class="msp-f">' + label +
        '<select data-act="char"' + at + '>' + opts + '</select></label></div>';
    }
    return '<div class="msp-chars"><label class="msp-f">' + label + ' <span style="color:#9ca3af">(type the value)</span>' +
      '<input type="text" maxlength="30" value="' + esc(cur) + '" data-act="char"' + at + '></label></div>';
  }

  function charsHtml(no, pi, part, m, material) {
    var h = '';
    var all = (m && m.state === 'ok' && m.data && m.data.chars) || [];
    var ps = [];
    all.forEach(function (c) {
      // PS characteristics SAP fills itself (dates, times: no value list) are read-only;
      // a PS characteristic WITH a value list is chosen by the user like any other
      if (c.is_ps && !(c.values && c.values.length)) { ps.push(c.description || c.code); return; }
      // "Batch Number" (PP0002) is filled by SAP from the part's batch: never entered here
      if (isBatchNumberChar(c)) { ps.push((c.description || c.code) + ' (from the batch)'); return; }
      h += charControl(no, pi, c, part);
    });
    var extra = part.extra.map(function (x, xi) {
      return '<div class="msp-chars"><label class="msp-f">Characteristic name (as SAP shows it, without the code)' +
        '<input type="text" value="' + esc(x.description) + '" data-act="xdesc" data-no="' + esc(no) + '" data-p="' + pi + '" data-x="' + xi + '"></label>' +
        '<label class="msp-f">Value<input type="text" maxlength="30" value="' + esc(x.value) + '" data-act="xval" data-no="' + esc(no) +
        '" data-p="' + pi + '" data-x="' + xi + '"></label>' +
        '<button type="button" class="msp-x" data-act="xdel" data-no="' + esc(no) + '" data-p="' + pi + '" data-x="' + xi + '">remove</button></div>';
    }).join('');
    var out = h;
    if (ps.length) out += '<div class="msp-note">Filled by SAP, not entered here: ' + esc(ps.join(', ')) + '</div>';
    out += extra;
    out += '<div class="msp-note"><button type="button" class="msp-add" data-act="xadd" data-no="' + esc(no) + '" data-p="' + pi +
      '">＋ Characteristic not in the list</button><span class="msp-warn">only for something the material master does not have</span></div>';
    return out;
  }

  function sumInfo(it, ln) {
    var target = milli(it.qty);
    var sum = 0, bad = false;
    ln.parts.forEach(function (p) {
      var m = milli(p.qty);
      if (m === null || m <= 0) { if (String(p.qty).trim() !== '') bad = true; } else sum += m;
    });
    if (target === null) return '<span class="msp-sum bad">Parts total: ' + esc(fmtMilli(sum)) + ' ' + esc(it.unit) + ' (line quantity unknown)</span>';
    var rem = target - sum;
    var cls = (rem === 0 && !bad) ? 'ok' : 'bad';
    var txt = 'Parts total ' + fmtMilli(sum) + ' of ' + fmtMilli(target) + ' ' + it.unit + ' — ' +
      (rem === 0 ? 'matches' : (rem > 0 ? fmtMilli(rem) + ' still to place' : fmtMilli(-rem) + ' too much'));
    return '<span class="msp-sum ' + cls + '">' + esc(txt) + '</span>';
  }

  function partHtml(it, ln, pi, m) {
    var p = ln.parts[pi];
    var no = it.item_no;
    var nSet = collectChars(p).length;
    var at = ' data-no="' + esc(no) + '" data-p="' + pi + '"';
    var h = '<div class="msp-part"><div class="msp-part-row">' +
      '<span class="msp-pnum">Part ' + (pi + 1) + '</span>' +
      '<label class="msp-f">Quantity<input type="text" class="msp-w-qty" inputmode="decimal" value="' + esc(p.qty) + '" data-act="qty"' + at + '></label>' +
      '<label class="msp-f msp-dd">Storage location<input type="text" class="msp-w-loc" autocomplete="off" value="' + esc(p.location) +
        '" data-act="loc"' + at + '><div class="msp-dd-list"></div></label>' +
      '<label class="msp-f">Batch<input type="text" class="msp-w-batch" maxlength="' + BATCH_MAX + '" value="' + esc(p.batch) + '" data-act="batch"' + at + '></label>' +
      '<button type="button" class="msp-link" data-act="ptoggle"' + at + ' aria-expanded="' + (p.open ? 'true' : 'false') + '">Characteristics' +
        (nSet ? ' (' + nSet + ' set)' : '') + (p.open ? ' ▴' : ' ▾') + '</button>' +
      (ln.parts.length > 2 ? '<button type="button" class="msp-x" data-act="del"' + at + '>remove part</button>' : '') +
      '</div>';
    if (p.open) {
      h += '<div style="margin-top:8px;padding-top:8px;border-top:1px dashed #ddd6fe">' +
        '<div class="msp-note" style="margin-top:0">Batch characteristics — from the material master for ' + esc(it.material.replace(/^0+/, '')) +
        '. Anything left unset is not sent.</div>' + masterNote(m) + charsHtml(no, pi, p, m, it.material) +
        (pi > 0 ? '<div style="margin-top:8px"><button type="button" class="msp-add" data-act="copyfirst"' + at + '>Copy from part 1</button></div>' : '') +
        '</div>';
    }
    return h + '</div>';
  }

  function splitHtml(it, ln) {
    var m = masters[it.material];
    var h = '<div class="msp-split"><div class="msp-split-head">' +
      '<span class="msp-item">Item ' + esc(it.item_no) + ' split into batches</span>' +
      '<span>Line quantity <b>' + esc(it.qty) + '</b> ' + esc(it.unit) + '</span>' + sumInfo(it, ln) +
      '</div><div class="msp-parts">';
    ln.parts.forEach(function (p, pi) { h += partHtml(it, ln, pi, m); });
    if (ln.parts.length < MAX_PARTS) {
      h += '<button type="button" class="msp-add" data-act="add" data-no="' + esc(it.item_no) + '">＋ Add a part</button>';
    }
    return h + '</div></div>';
  }

  // other Normal lines of the same material that have no characteristic yet
  function applyTargets(it) {
    return items.filter(function (o) {
      var l = lines[o.item_no];
      return o.item_no !== it.item_no && o.material === it.material && l.mode !== 'split' && !collectChars(l.cls).length;
    });
  }
  function charsPanelHtml(it, ln) {
    var m = masters[it.material];
    var no = it.item_no;
    var targets = collectChars(ln.cls).length ? applyTargets(it) : [];
    return '<div class="msp-cpanel"><div class="msp-cpanel-head">' +
      '<span class="msp-item">Item ' + esc(no) + ' characteristics</span>' +
      '<span>From the material master for ' + esc(it.material.replace(/^0+/, '')) + '. Anything left unset is simply not sent.</span></div>' +
      masterNote(m) + charsHtml(no, 'c', ln.cls, m, it.material) +
      '<div style="margin-top:10px;display:flex;flex-wrap:wrap;gap:8px 14px;align-items:center">' +
      (targets.length ? '<button type="button" class="msp-add" data-act="applysame" data-no="' + esc(no) + '">Apply to ' + targets.length +
        ' other line' + (targets.length === 1 ? '' : 's') + ' with ' + esc(it.material.replace(/^0+/, '')) + '</button>' : '') +
      (ln.flash ? '<span class="msp-flash">' + esc(ln.flash) + '</span>' : '') + '</div></div>';
  }

  function modeCellHtml(it, ln) {
    var split = ln.mode === 'split';
    var at = ' data-act="mode" data-no="' + esc(it.item_no) + '"';
    return '<span class="msp-toggle">' +
      '<button type="button"' + at + ' data-mode="normal" aria-pressed="' + (split ? 'false' : 'true') + '" class="' + (split ? '' : 'on') + '">Normal</button>' +
      '<button type="button"' + at + ' data-mode="split" aria-pressed="' + (split ? 'true' : 'false') + '" class="' + (split ? 'on' : '') + '">Split</button></span>';
  }
  function charCellHtml(it, ln) {
    if (ln.mode === 'split') return '<span class="msp-per">per part, below</span>';
    if (!it.material) return '<span class="msp-per" style="color:#6b7280">none in master</span>';
    var m = masters[it.material];
    if (!m || m.state === 'loading') return '<span class="msp-per" style="color:#6b7280">loading…</span>';
    var set = collectChars(ln.cls).length;
    var n = selectable(it.material).length;
    var open = !!ln.cls.open;
    var label, cls = 'msp-cbtn';
    if (set) { label = set + ' set'; cls += ' set'; }
    else if (m.state === 'err') { label = 'unavailable'; cls += ' none'; }
    else if (!n) { label = 'none in master'; cls += ' none'; }
    else label = 'Select (' + n + ')';
    return '<button type="button" class="' + cls + '" data-act="cbtn" data-no="' + esc(it.item_no) +
      '" aria-expanded="' + (open ? 'true' : 'false') + '">' + esc(label) + (open ? ' ▴' : ' ▾') + '</button>';
  }

  // ------------------------------------------------- putting it into the table
  var COLS = 11;
  function tbodyEl() { return $('migo105ItemsBody'); }
  // run a change of the table body without the watcher reacting to our own edits
  function quiet(fn) {
    if (obs) obs.disconnect();
    try { fn(); } finally {
      var tb = tbodyEl();
      if (obs && tb) obs.observe(tb, { childList: true, subtree: true });
    }
  }
  function ensureHeader() {
    var tb = tbodyEl();
    var table = tb && tb.closest ? tb.closest('table') : null;
    var tr = table && table.tHead && table.tHead.rows[0];
    if (!tr) return;
    if (!tr.querySelector('th.msp-th')) {
      ['Characteristics', 'Release as'].forEach(function (t) {
        var th = document.createElement('th');
        th.className = 'msp-th';
        th.textContent = t;
        tr.appendChild(th);
      });
    }
    COLS = tr.children.length;
  }
  function captureFocus() {
    var ae = document.activeElement;
    var tb = tbodyEl();
    if (!ae || !tb || !tb.contains(ae) || !ae.getAttribute || !ae.getAttribute('data-act')) return null;
    return { act: ae.getAttribute('data-act'), no: ae.getAttribute('data-no'), p: ae.getAttribute('data-p'),
             code: ae.getAttribute('data-code'), x: ae.getAttribute('data-x'), val: ae.getAttribute('data-val'),
             pos: ae.selectionStart };
  }
  function restoreFocus(d) {
    if (!d) return;
    var tb = tbodyEl();
    var sel = '[data-act="' + d.act + '"]' + (d.no != null ? '[data-no="' + d.no + '"]' : '') +
      (d.p != null ? '[data-p="' + d.p + '"]' : '') + (d.code != null ? '[data-code="' + d.code + '"]' : '') +
      (d.x != null ? '[data-x="' + d.x + '"]' : '') + (d.val != null ? '[data-val="' + d.val + '"]' : '');
    var el = null;
    try { el = tb && tb.querySelector(sel); } catch (e) { el = null; }     // an odd value in the selector: skip the refocus
    if (el) { el.focus(); try { if (d.pos != null) el.setSelectionRange(d.pos, d.pos); } catch (e) { /* not a text box */ } }
  }
  // one line: its two cells, and the block under it (parts of a split line, or the characteristics of a normal line)
  function renderLine(it) {
    var row = lineRow(it);
    if (!row || !lines[it.item_no]) return;
    var ln = lines[it.item_no];
    var fd = captureFocus();
    var ctd = row.querySelector('td.msp-ctd');
    if (!ctd) { ctd = document.createElement('td'); ctd.className = 'msp-ctd'; row.appendChild(ctd); }
    var mtd = row.querySelector('td.msp-mtd');
    if (!mtd) { mtd = document.createElement('td'); mtd.className = 'msp-mtd'; row.appendChild(mtd); }
    ctd.innerHTML = charCellHtml(it, ln);
    mtd.innerHTML = modeCellHtml(it, ln);
    var xtr = row.nextElementSibling && row.nextElementSibling.classList.contains('msp-xtr') ? row.nextElementSibling : null;
    var html = ln.mode === 'split' ? splitHtml(it, ln) : (ln.cls.open ? charsPanelHtml(it, ln) : '');
    if (!html) {
      if (xtr) xtr.parentNode.removeChild(xtr);
    } else {
      if (!xtr) {
        xtr = document.createElement('tr');
        xtr.className = 'msp-xtr';
        xtr.setAttribute('data-msp-for', it.item_no);
        xtr.appendChild(document.createElement('td'));
        row.parentNode.insertBefore(xtr, row.nextSibling);
      }
      xtr.firstChild.colSpan = COLS;
      xtr.firstChild.innerHTML = html;
    }
    syncMainRows();
    syncTableLocations();
    restoreFocus(fd);
  }
  // only the characteristics cell (a value was picked or typed: nothing else changes)
  function refreshCell(no) {
    var it = itemByNo(no); if (!it) return;
    var row = lineRow(it); var ctd = row && row.querySelector('td.msp-ctd');
    if (!ctd) return;
    quiet(function () { ctd.innerHTML = charCellHtml(it, lines[no]); });
  }
  function needsDecoration() {
    return items.some(function (it) {
      var row = lineRow(it);
      return row && !row.querySelector('td.msp-ctd');
    });
  }
  function renderAll() {
    quiet(function () {
      ensureHeader();
      // rows such as "Loading line items..." span the whole table
      var tb = tbodyEl();
      if (tb) {
        var ph = tb.querySelectorAll('tr:not([data-line]):not(.msp-xtr) > td[colspan]');
        Array.prototype.forEach.call(ph, function (td) { td.colSpan = COLS; });
      }
      items.forEach(renderLine);
    });
    renderFooter();
  }
  function changed(rerender, no) {
    errorsShown = [];
    if (showBot) loadBotPreview();
    if (rerender) {
      if (no) { var it = itemByNo(no); if (it) quiet(function () { renderLine(it); }); }
      else renderAll();
      renderFooter();
    }
    scheduleSave();
    updateDataPanel();
  }

  // the part under the table: help line, "please fix" list, admin controls
  function renderFooter() {
    var h = '';
    if (usesPanel() || errorsShown.length || (cfg && cfg.is_admin)) {
      h += '<div class="msp-card">';
      if (usesPanel()) {
        h += '<div class="msp-note" style="padding:8px 16px 0;margin:0">This document goes to SAP as a split / classified release. ' +
          'Lines left on “Normal” without characteristics are released as usual, with the Batch and Storage Location from the table. ' +
          'The Storage Location at the top of the page is only used for a Normal line left on “same as above”.</div>';
      }
      if (errorsShown.length) {
        h += '<div class="msp-errors"><b>Please fix before posting:</b><ul>' +
          errorsShown.map(function (e) { return '<li>' + esc(e) + '</li>'; }).join('') + '</ul></div>';
      }
      if (cfg && cfg.is_admin) {
        h += '<div class="msp-admin"><label><input type="checkbox" id="mspCheckOnly"' + (checkOnly ? ' checked' : '') +
          '> Check only — fill SAP and report, do not post</label> &nbsp; ' +
          '<button type="button" class="msp-add" data-act="showdata">' + (showData ? 'Hide' : 'Show') + ' data sent</button>' +
          '<button type="button" class="msp-add" data-act="showbot">' + (showBot ? 'Hide' : 'Show') + ' robot rows</button>' +
          (showData ? '<pre id="mspData">' + esc(JSON.stringify(buildSplit(), null, 2)) + '</pre>' : '') +
          (showBot ? '<pre id="mspBot">' + esc(botData || 'Checking…') + '</pre>' : '') + '</div>';
      }
      h += '</div>';
    }
    mount.innerHTML = h;
  }

  // ------------------------------------------------------------ events
  // everything inside the table: the Release as buttons, the characteristics cell, the blocks under the rows
  function tableTarget(e, attr) {
    var t = e.target && e.target.closest ? e.target.closest('[data-act]') : null;
    var tb = tbodyEl();
    return (t && tb && tb.contains(t)) ? t : null;
  }
  function onTableClick(e) {
    var t = tableTarget(e); if (!t) return;
    var act = t.getAttribute('data-act'), no = t.getAttribute('data-no');
    var ln = no ? lines[no] : null, pRaw = t.getAttribute('data-p'), p = parseInt(pRaw, 10);
    if (!ln) return;
    if (act === 'mode') { setMode(no, t.getAttribute('data-mode')); }
    else if (act === 'cbtn') { toggleChars(no); }
    else if (act === 'add' && ln.parts.length < MAX_PARTS) { ln.parts.push(newPart()); changed(true, no); }
    else if (act === 'del' && ln.parts.length > 2) { ln.parts.splice(p, 1); changed(true, no); }
    else if (act === 'ptoggle' && ln.parts[p]) { ln.parts[p].open = !ln.parts[p].open; loadMaster(itemByNo(no).material); changed(true, no); }
    else if (act === 'xadd' && partOf(ln, pRaw)) { partOf(ln, pRaw).extra.push({ description: '', value: '' }); changed(true, no); }
    else if (act === 'xdel' && partOf(ln, pRaw)) { partOf(ln, pRaw).extra.splice(parseInt(t.getAttribute('data-x'), 10), 1); changed(true, no); }
    else if (act === 'pick' && partOf(ln, pRaw)) {
      var code = t.getAttribute('data-code'), val = t.getAttribute('data-val');
      var held = partOf(ln, pRaw).chars[code];
      ln.flash = '';
      setCharValue(no, pRaw, code, (held && String(held.value) === val) ? '' : val);   // the chosen button again = unset
      changed(true, no);
    }
    else if (act === 'copyfirst' && ln.parts[p] && ln.parts[0]) {
      ln.parts[p].chars = clone(ln.parts[0].chars);
      ln.parts[p].extra = clone(ln.parts[0].extra);
      changed(true, no);
    }
    else if (act === 'applysame') { applySame(no); }
    else if (act === 'locpick') {
      var pick = t.getAttribute('data-code');
      if (ln.parts[p]) { ln.parts[p].location = pick; }
      changed(true, no);
    }
  }
  function applySame(no) {
    var it = itemByNo(no), ln = lines[no];
    if (!it || !ln) return;
    var targets = applyTargets(it);
    targets.forEach(function (o) {
      lines[o.item_no].cls.chars = clone(ln.cls.chars);
      lines[o.item_no].cls.extra = clone(ln.cls.extra);
    });
    ln.flash = 'Copied to ' + targets.length + ' other line' + (targets.length === 1 ? '' : 's') + '.';
    errorsShown = [];
    quiet(function () { targets.forEach(renderLine); renderLine(it); });
    renderFooter();
    scheduleSave();
    updateDataPanel();
  }
  function onTableInput(e) {
    var t = e.target, act = t.getAttribute && t.getAttribute('data-act');
    if (!act) return;
    var no = t.getAttribute('data-no'), ln = lines[no];
    if (!ln) return;
    var pRaw = t.getAttribute('data-p'), part = partOf(ln, pRaw);
    if (!part) return;
    if (act === 'qty') { part.qty = t.value; refreshSum(no); }
    else if (act === 'batch') { part.batch = t.value; }
    else if (act === 'loc') { part.location = t.value.trim().toUpperCase(); showLocList(t); }
    else if (act === 'char') { setCharFromInput(no, pRaw, t); refreshCell(no); }
    else if (act === 'xdesc') { part.extra[parseInt(t.getAttribute('data-x'), 10)].description = t.value; refreshCell(no); }
    else if (act === 'xval') { part.extra[parseInt(t.getAttribute('data-x'), 10)].value = t.value; refreshCell(no); }
    else return;
    scheduleSave();
    updateDataPanel();
  }
  function onTableChange(e) {
    var t = e.target, act = t.getAttribute && t.getAttribute('data-act');
    if (act === 'char') {
      var no = t.getAttribute('data-no');
      if (lines[no]) { setCharFromInput(no, t.getAttribute('data-p'), t); refreshCell(no); scheduleSave(); updateDataPanel(); }
    }
  }
  function onTableFocusIn(e) {
    var t = e.target;
    if (t.getAttribute && t.getAttribute('data-act') === 'loc') showLocList(t);
  }

  // footer: admin buttons and the Check only box
  mount.addEventListener('click', function (e) {
    var t = e.target.closest ? e.target.closest('[data-act]') : null;
    if (!t || !mount.contains(t)) return;
    var act = t.getAttribute('data-act');
    if (act === 'showdata') { showData = !showData; renderFooter(); }
    else if (act === 'showbot') { showBot = !showBot; if (showBot) { loadBotPreview(); } renderFooter(); }
  });
  mount.addEventListener('change', function (e) {
    var t = e.target;
    if (t.id === 'mspCheckOnly') { checkOnly = !!t.checked; }
  });
  document.addEventListener('click', function (e) {
    if (!(e.target.closest && e.target.closest('.msp-dd'))) {
      var open = document.querySelectorAll('.msp-dd-list.show');
      for (var i = 0; i < open.length; i++) open[i].classList.remove('show');
    }
  });

  function setCharValue(no, p, code, v) {
    var part = partOf(lines[no], p);
    if (!part) return;
    var chars = charsOf(itemByNo(no).material);
    var def = null;
    for (var i = 0; i < chars.length; i++) if (chars[i].code === code) def = chars[i];
    v = String(v || '').trim();
    if (!v) { delete part.chars[code]; return; }
    var text = '';
    if (def && def.values) {
      for (var j = 0; j < def.values.length; j++) if (String(def.values[j].value) === v) text = def.values[j].text || '';
    }
    part.chars[code] = { description: def ? def.description : '', value: v, text: text };
  }
  function setCharFromInput(no, p, t) { setCharValue(no, p, t.getAttribute('data-code'), t.value); }

  function showLocList(input) {
    var list = input.parentNode.querySelector('.msp-dd-list');
    if (!list) return;
    var words = String(input.value || '').trim().toLowerCase().split(/\s+/).filter(Boolean);
    var found = locations.filter(function (l) {
      var hay = [l.code, l.description].filter(Boolean).join(' ').toLowerCase();
      return words.every(function (w) { return hay.indexOf(w) !== -1; });
    }).slice(0, 60);
    if (!locations.length) { list.classList.remove('show'); return; }
    list.innerHTML = found.length ? found.map(function (l) {
      return '<div class="msp-dd-item" data-act="locpick" data-code="' + esc(l.code) + '" data-no="' + esc(input.getAttribute('data-no')) +
        '" data-p="' + esc(input.getAttribute('data-p')) + '"><b>' + esc(l.code) + '</b>' + esc(l.description || '') + '</div>';
    }).join('') : '<div class="msp-dd-item">No matches.</div>';
    list.classList.remove('up');
    list.classList.add('show');
    // near the bottom of the table box: open upwards instead of being cut off
    var tbl = tbodyEl() && tbodyEl().closest ? tbodyEl().closest('table') : null;
    var box = tbl && tbl.parentNode;
    if (box && list.getBoundingClientRect().bottom > box.getBoundingClientRect().bottom) list.classList.add('up');
  }

  function refreshSum(no) {
    // only the totals chip changes while typing a quantity: no re-render, so the cursor stays put
    var it = itemByNo(no); if (!it) return;
    var xtr = document.querySelector('#migo105ItemsBody tr.msp-xtr[data-msp-for="' + no + '"]');
    var s = xtr && xtr.querySelector('.msp-sum');
    if (s) s.outerHTML = sumInfo(it, lines[no]);
  }
  function updateDataPanel() {
    var pre = $('mspData');
    if (pre) pre.textContent = JSON.stringify(buildSplit(), null, 2);
    if (showBot) { clearTimeout(botTimer); botTimer = setTimeout(loadBotPreview, 600); }
  }
  var botTimer = null;
  // Admin only: what the server will hand to the robot for the current form (nothing is saved or queued)
  function loadBotPreview() {
    var my = ++botSeq;
    botData = 'Checking…';
    var pre = $('mspBot'); if (pre) pre.textContent = botData;
    fetch('/api/migo_105_split/preview', {
      method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(basePayload())
    }).then(function (r) { return r.json(); }).then(function (r) {
      if (my !== botSeq) return;
      var out = {};
      if (r.bot_rows) out.robot_rows = r.bot_rows;
      if (r.errors && r.errors.length) out.errors = r.errors;
      else if (r.error) out.error = r.error;
      if (r.warnings && r.warnings.length) out.warnings = r.warnings;
      botData = JSON.stringify(out, null, 2);
      var el = $('mspBot'); if (el) el.textContent = botData;
    }).catch(function () {
      if (my !== botSeq) return;
      botData = 'Could not load the preview.';
      var el = $('mspBot'); if (el) el.textContent = botData;
    });
  }
  var botSeq = 0;

  // ------------------------------------------- the original line table
  function onTableEdit() { updateDataPanel(); }
  window.miOnDraftRestored105 = onTableEdit;     // called by migo_105_draft.js after it fills the table back in
  function watchMainTable() {
    var tb = tbodyEl();
    if (tb) {
      tb.addEventListener('input', onTableEdit);
      tb.addEventListener('change', onTableEdit);
      tb.addEventListener('click', onTableClick);
      tb.addEventListener('input', onTableInput);
      tb.addEventListener('change', onTableChange);
      tb.addEventListener('focusin', onTableFocusIn);
    }
    var topEl = $('storageLocation105');
    if (topEl) { topEl.addEventListener('input', onTableEdit); topEl.addEventListener('change', onTableEdit); }
    // picking a location sets a hidden input directly (no event): follow the picker too
    if (typeof window._selectStorageLocation105 === 'function') {
      var origPick = window._selectStorageLocation105;
      window._selectStorageLocation105 = function (loc) { origPick(loc); onTableEdit(); };
    }
    if (!tb || !window.MutationObserver) return;
    // the page builds the rows after loading them (and again on a retry): add our cells to whatever it builds
    obs = new MutationObserver(function () {
      if (needsDecoration()) { renderAll(); } else { syncMainRows(); syncTableLocations(); }
    });
    obs.observe(tb, { childList: true, subtree: true });
    if (needsDecoration()) renderAll();
  }

  // -------------------------------------------------------- build / check
  function buildSplit() {
    var out = [];
    items.forEach(function (it) {
      var ln = lines[it.item_no];
      if (ln.mode !== 'split') {
        var nrow = { item_no: it.item_no, mode: 'normal', location: normalLoc(it) };
        var cc = collectChars(ln.cls);
        if (cc.length) nrow.chars = cc;
        out.push(nrow);
        return;
      }
      out.push({
        item_no: it.item_no, mode: 'split',
        parts: ln.parts.map(function (p) {
          var chars = collectChars(p);
          return { qty: String(p.qty || '').trim(), location: String(p.location || '').trim(), batch: String(p.batch || '').trim(), chars: chars };
        })
      });
    });
    return { lines: out };
  }

  function validateSplit() {
    var errs = [];
    var used = {};
    items.forEach(function (it) {
      var ln = lines[it.item_no];
      var tag = 'Item ' + it.item_no;
      if (ln.mode !== 'split') {
        var nl = normalLoc(it);
        if (!nl) errs.push(tag + ': choose a storage location for this line in the table (or fill in the Storage Location at the top of the page).');
        else if (locations.length && !locations.some(function (l) { return String(l.code).toUpperCase() === nl.toUpperCase(); })) {
          errs.push(tag + ': ' + nl + ' is not an active storage location.');
        }
        ln.cls.extra.forEach(function (x) {
          if (String(x.value || '').trim() && !String(x.description || '').trim()) errs.push(tag + ': a characteristic value has no name.');
        });
        return;
      }
      if (ln.parts.length < 2) errs.push(tag + ': a split needs at least 2 parts.');
      var total = 0;
      ln.parts.forEach(function (p, i) {
        var lab = tag + ', part ' + (i + 1);
        var m = milli(p.qty);
        if (m === null || m <= 0) errs.push(lab + ': enter a quantity above 0 (up to 3 decimals).'); else total += m;
        if (!String(p.location || '').trim()) errs.push(lab + ': choose a storage location.');
        else if (locations.length && !locations.some(function (l) { return String(l.code).toUpperCase() === String(p.location).trim().toUpperCase(); })) {
          errs.push(lab + ': ' + p.location + ' is not an active storage location.');
        }
        var b = String(p.batch || '').trim();
        if (!b) errs.push(lab + ': enter a batch.');
        else if (b.length > BATCH_MAX) errs.push(lab + ': batch is longer than ' + BATCH_MAX + ' characters.');
        else {
          var k = it.material.replace(/^0+/, '') + '|' + b.toUpperCase();
          if (used[k]) errs.push(lab + ': batch ' + b + ' is already used in ' + used[k] + '.');
          used[k] = lab;
        }
        p.extra.forEach(function (x) {
          if (String(x.value || '').trim() && !String(x.description || '').trim()) errs.push(lab + ': a characteristic value has no name.');
        });
      });
      var target = milli(it.qty);
      if (target !== null && total !== target) {
        errs.push(tag + ': the parts add up to ' + fmtMilli(total) + ' but the line quantity is ' + fmtMilli(target) + '.');
      }
    });
    return errs;
  }

  // ------------------------------------------------------------ submit
  function wrapSubmit() {
    var orig = window.submitMigo105;
    if (typeof orig !== 'function') return;
    window.submitMigo105 = function () {
      if (!usesPanel()) return orig.apply(this, arguments);
      if (typeof POST_LOCKED_105 !== 'undefined' && POST_LOCKED_105 &&
          typeof STEP_LOCKS_ENABLED_105 !== 'undefined' && STEP_LOCKS_ENABLED_105) {
        showToast('⏸ MIGO 103 must be completed before posting MIGO 105.', 'warning');
        return;
      }
      // the document-level Storage Location is not required in split mode (see validateSplit)
      var topErr = $('err_storageLocation105'); if (topErr) topErr.classList.remove('show');
      var topSearch = $('storageLocation105Search'); if (topSearch) topSearch.classList.remove('field-error');
      errorsShown = validateSplit();
      if (errorsShown.length) {
        renderFooter();
        showToast('Please fix the details first.', 'warning');
        var box = mount.querySelector('.msp-errors');
        if (box && box.scrollIntoView) box.scrollIntoView({ block: 'center', behavior: 'smooth' });
        return;
      }
      renderFooter();
      var dry = !!(cfg && cfg.is_admin && checkOnly);
      showConfirm(
        dry ? 'Check only — nothing will be posted' : 'Confirm MIGO 105 Posting (split / classified)',
        dry ? 'The bot will fill MIGO 105 in SAP with your entries and report what SAP says, without posting.'
            : 'You are about to post MIGO 105 (Release from Blocked Stock) to SAP, with the split batches and characteristics shown. ' +
              'Make sure quantities, storage locations, batches and characteristics are correct.',
        function () { doSplitSubmit(dry); }
      );
    };
  }

  function basePayload() {
    var splitItemLines = {};
    items.forEach(function (i) { if (lines[i.item_no].mode === 'split') splitItemLines[i.line] = true; });
    var lineBatches = [];
    if (typeof window._collectBatchesByLine === 'function') {
      lineBatches = window._collectBatchesByLine().filter(function (b) { return !splitItemLines[b.line]; });
    }
    return {
      history_id: historyId,
      storageLocation: $('storageLocation105').value,
      vendorInvoiceDetail: $('vendorInvoiceDetail105').value,
      remarks105: $('remarks105').value,
      line_batches: lineBatches,
      material_doc_number_override: $('materialDocNumber105').value.trim(),
      split: buildSplit()
    };
  }

  function doSplitSubmit(dry) {
    var payload = basePayload();
    payload.check_only = dry;
    var statusEl = $('migo105Status');
    function bad(msg) {
      statusEl.style.cssText = 'display:block;background:#fff5f5;color:#e17055;border:1px solid #e17055;padding:12px 16px;border-radius:8px;margin:16px 0;font-weight:500;white-space:pre-line;';
      statusEl.textContent = '❌ ' + msg;
    }
    submitAndPoll('/api/run_migo_105_split', payload, postBtn, {
      onSuccess: function () {
        statusEl.style.cssText = 'display:block;background:#ecfdf5;color:#00b894;border:1px solid #00b894;padding:12px 16px;border-radius:8px;margin:16px 0;font-weight:500;';
        statusEl.textContent = '✓ MIGO 105 posted! Proceed to MIRO.';
        postBtn.textContent = '✓ MIGO 105 Done';
        postBtn.style.background = '#00b894';
        postBtn.disabled = true;
        sessionStorage.setItem('mi_reload_tab', 'migo105');
        setTimeout(function () { window.location.reload(); }, 400);
      },
      onFailure: bad,
      onError: bad
    });
  }

  // ------------------------------------------------------------- drafts
  function draftUrl() { return '/api/draft/migo_105_split/' + historyId; }
  function snapshot() {
    if (!usesPanel()) return null;
    var d = { v: 1, lines: {} };
    items.forEach(function (it) {
      var ln = lines[it.item_no];
      if (ln.mode === 'split') d.lines[it.item_no] = { mode: 'split', parts: ln.parts };
      else if (hasCls(ln)) d.lines[it.item_no] = { mode: 'normal', cls: { chars: ln.cls.chars, extra: ln.cls.extra } };
    });
    return d;
  }
  function scheduleSave() {
    if (!loadedDraft) return;
    clearTimeout(saveTimer);
    saveTimer = setTimeout(saveDraft, 1500);
  }
  function saveDraft() {
    var snap = snapshot();
    var json = snap ? JSON.stringify(snap) : '';
    if (json === lastSaved) return;
    if (!snap) {
      fetch(draftUrl(), { method: 'DELETE', credentials: 'same-origin' }).catch(function () { /* best effort */ });
      lastSaved = '';
      return;
    }
    fetch(draftUrl(), {
      method: 'PUT', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ data: snap })
    }).then(function (r) { return r.json(); }).then(function (r) { if (r && r.saved) lastSaved = json; })
      .catch(function () { /* best effort: a failed draft save never blocks posting */ });
  }
  function restoreDraft() {
    getJson(draftUrl(), 1).then(function (r) {
      var d = r && r.draft && r.draft.data;
      if (d && d.lines) {
        Object.keys(d.lines).forEach(function (no) {
          var src = d.lines[no];
          if (lines[no] && src && src.mode === 'normal' && src.cls && typeof src.cls === 'object') {
            lines[no].cls = {
              open: true,
              chars: (src.cls.chars && typeof src.cls.chars === 'object' && !Array.isArray(src.cls.chars)) ? src.cls.chars : {},
              extra: Array.isArray(src.cls.extra) ? src.cls.extra : []
            };
            loadMaster(itemByNo(no).material);
            return;
          }
          if (!lines[no] || !src || src.mode !== 'split' || !Array.isArray(src.parts)) return;
          lines[no].mode = 'split';
          lines[no].parts = src.parts.slice(0, MAX_PARTS).map(function (p) {
            return {
              qty: String(p.qty || ''), location: String(p.location || ''), batch: String(p.batch || ''),
              chars: (p.chars && typeof p.chars === 'object' && !Array.isArray(p.chars)) ? p.chars : {},
              extra: Array.isArray(p.extra) ? p.extra : [],
              open: false
            };
          });
          while (lines[no].parts.length < 2) lines[no].parts.push(newPart());
          loadMaster(itemByNo(no).material);
        });
        if (usesPanel()) { lastSaved = JSON.stringify(snapshot()); renderAll(); }
      }
    }).catch(function () { /* no draft */ }).then(function () { loadedDraft = true; });
  }
})();
