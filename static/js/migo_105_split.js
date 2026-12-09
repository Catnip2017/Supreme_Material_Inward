/**
 * static/js/migo_105_split.js
 *
 * "Split batch" release for MIGO 105: one PO line goes into SAP as several batches, each with its
 * own quantity, storage location, batch number and batch characteristics.
 *
 * - Does nothing unless the server says the feature is on for this user
 *   (/api/migo_105_split/config). With the switch off, the MIGO 105 page is exactly as before.
 * - Lines left on "Normal" are posted exactly like before. Only when at least one line is switched
 *   to "Split" does the Post button send the document to /api/run_migo_105_split instead of
 *   /api/run_migo_105. Every rule is checked again on the server.
 * - Characteristics come from the material master (the nightly ZMM07 load) and are read-only
 *   data: /api/material_master/<material>.
 * - Admin-only controls (Check only, Show data sent) appear for SuperAdmins; the server re-checks.
 * - The half-filled split form is kept as a per-user draft: /api/draft/migo_105_split/<id>.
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

  var cfg = null;
  var items = [];                 // [{line, item_no, material, short_text, unit, qty, batch}]
  var lines = {};                 // item_no -> {mode, parts:[...]}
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
      items.forEach(function (i) { lines[i.item_no] = { mode: 'normal', parts: [], cls: { on: false, chars: {}, extra: [] } }; });
      render();
      getJson('/api/storage_locations', 1).then(function (r) {
        locations = (r && r.data) || [];
      }).catch(function () { locations = []; });
      restoreDraft();
      watchMainTable();
      wrapSubmit();
    }).catch(function () { /* feature stays off */ });
  }

  // --------------------------------------------------------------- the model
  function newPart() {
    var loc = $('storageLocation105');
    return { qty: '', location: loc ? loc.value : '', batch: '', chars: {}, extra: [] };
  }
  function anySplit() {
    return items.some(function (i) { return lines[i.item_no] && lines[i.item_no].mode === 'split'; });
  }
  // A Normal line can also get a classification (characteristics) without any split. It is sent as "chars" on
  // the normal line; the server hands the robot ONE row for the item and the robot classifies it.
  function anyClassified() {
    return items.some(function (i) { var l = lines[i.item_no]; return l && l.mode !== 'split' && l.cls && l.cls.on; });
  }
  // the split route (and this panel's rules) is used when a line is split OR classified; otherwise the normal 105 runs
  function usesPanel() { return anySplit() || anyClassified(); }
  // data-p is a part number, or "c" for the classification of a Normal line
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
  function toggleCls(no) {
    var ln = lines[no]; if (!ln || ln.mode === 'split') return;
    ln.cls.on = !ln.cls.on;
    if (ln.cls.on) loadMaster(itemByNo(no).material);
    changed(true);
  }
  function itemByNo(no) {
    for (var i = 0; i < items.length; i++) if (items[i].item_no === no) return items[i];
    return null;
  }
  function loadMaster(material) {
    if (!material || masters[material]) return;
    masters[material] = { state: 'loading' };
    getJson('/api/material_master/' + encodeURIComponent(material), 1).then(function (r) {
      masters[material] = { state: 'ok', data: (r && r.master) || { found: false, chars: [] },
                            status: (r && r.status) || {} };
      render();
    }).catch(function () {
      masters[material] = { state: 'err' };
      render();
    });
  }
  function setMode(no, mode) {
    var ln = lines[no]; if (!ln) return;
    ln.mode = mode;
    if (mode === 'split') {
      while (ln.parts.length < 2) ln.parts.push(newPart());
      loadMaster(itemByNo(no).material);
    }
    changed(true);
  }
  // A Normal line in a split document is set in the line table above, exactly like a normal MIGO 105:
  // its Batch and its Storage Location are filled in THERE. Nothing is typed twice. Only the lines
  // switched to Split are edited in the panel below (per part).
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
  function tableBatch(i) {
    var row = lineRow(i);
    var inp = row ? row.querySelector('.batch-input') : null;
    return inp ? String(inp.value || '').trim() : '';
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
        if (!sel.disabled) { sel.disabled = true; sel.setAttribute('data-msp-off', '1'); sel.title = 'Chosen per part in the split panel below'; }
      } else if (sel.getAttribute('data-msp-off')) {
        sel.disabled = false; sel.removeAttribute('data-msp-off'); sel.title = '';
      }
    });
  }
  // The read-only "→ Batch … · Location …" line under each Normal line of a split document; it follows the table above.
  function refreshNormalSummaries() {
    var els = mount.querySelectorAll('[data-nsum-no]');
    Array.prototype.forEach.call(els, function (el) {
      var it = itemByNo(el.getAttribute('data-nsum-no'));
      if (!it) return;
      var b = tableBatch(it), loc = normalLoc(it);
      el.textContent = '→ Batch: ' + (b || 'auto (SAP)') + '  ·  Location: ' + (loc || 'none chosen yet');
    });
  }

  // ------------------------------------------------------------------ render
  function injectCss() {
    if ($('mspCss')) return;
    var st = document.createElement('style');
    st.id = 'mspCss';
    st.textContent = [
      '.msp-card{margin-top:16px;border:2px solid #7c3aed;border-radius:8px;overflow:hidden;background:#fff}',
      '.msp-head{background:#f3ecff;color:#5b21b6;padding:9px 16px;font-weight:700;font-size:13px;display:flex;gap:12px;align-items:center;flex-wrap:wrap}',
      '.msp-muted{padding:12px 16px;color:#6b7280;font-size:12.5px;margin-top:16px;border:1px dashed #c4b5fd;border-radius:8px}',
      '.msp-line{padding:10px 16px;border-top:1px solid #ede9fe}',
      '.msp-line-top{display:flex;gap:10px;align-items:center;flex-wrap:wrap;font-size:12.5px}',
      '.msp-item{font-weight:700;color:#5b21b6}',
      '.msp-target{color:#374151}',
      '.msp-toggle{margin-left:auto;display:flex;gap:0}',
      '.msp-toggle button{border:1px solid #c4b5fd;background:#fff;color:#5b21b6;padding:4px 12px;font-size:12px;cursor:pointer}',
      '.msp-toggle button:first-child{border-radius:6px 0 0 6px}.msp-toggle button:last-child{border-radius:0 6px 6px 0;border-left:0}',
      '.msp-toggle button.on{background:#7c3aed;color:#fff;border-color:#7c3aed}',
      '.msp-parts{margin-top:10px}',
      '.msp-part{border:1px solid #ddd6fe;border-radius:8px;padding:10px 12px;margin-bottom:10px;background:#faf8ff}',
      '.msp-part-row{display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end}',
      '.msp-f{display:flex;flex-direction:column;font-size:11px;color:#6b7280;gap:2px}',
      '.msp-f input,.msp-f select{padding:5px 8px;font-size:12.5px;border:1.5px solid #ddd6fe;border-radius:5px;background:#fff;color:#1f2937}',
      '.msp-f input:focus,.msp-f select:focus{outline:none;border-color:#7c3aed}',
      '.msp-w-qty{width:110px}.msp-w-loc{width:130px}.msp-w-batch{width:130px}',
      '.msp-pnum{font-weight:700;color:#5b21b6;font-size:12px;align-self:center;min-width:48px}',
      '.msp-x{border:0;background:transparent;color:#b91c1c;cursor:pointer;font-size:12px;padding:4px 6px}',
      '.msp-chars{margin-top:8px;display:flex;gap:10px;flex-wrap:wrap}',
      '.msp-chars .msp-f{min-width:210px}',
      '.msp-chars .msp-f input,.msp-chars .msp-f select{max-width:260px}',
      '.msp-note{font-size:11.5px;color:#6b7280;margin-top:6px}',
      '.msp-code{display:inline-block;background:#ede9fe;color:#5b21b6;border-radius:4px;padding:0 6px;font-size:11px;font-weight:700;margin-right:4px}',
      '.msp-nline{margin-top:8px}',
      '.msp-warn{color:#92400e}',
      '.msp-sum{font-size:12px;margin:2px 0 8px;font-weight:600}',
      '.msp-sum.ok{color:#047857}.msp-sum.bad{color:#b91c1c}',
      '.msp-add{border:1px dashed #a78bfa;background:#fff;color:#5b21b6;border-radius:6px;padding:4px 10px;font-size:12px;cursor:pointer;margin-right:8px}',
      '.msp-errors{margin:10px 16px;padding:10px 14px;background:#fff5f5;border:1px solid #e17055;color:#b91c1c;border-radius:8px;font-size:12.5px}',
      '.msp-errors ul{margin:4px 0 0 18px;padding:0}',
      '.msp-admin{padding:10px 16px;border-top:1px solid #ede9fe;background:#fafafa;font-size:12.5px}',
      '.msp-admin label{font-weight:600;color:#7a1f1f}',
      '.msp-admin pre{max-height:260px;overflow:auto;background:#111827;color:#d1fae5;padding:10px;border-radius:6px;font-size:11.5px;margin:8px 0 0}',
      '.msp-dd{position:relative}',
      '.msp-dd-list{display:none;position:absolute;top:100%;left:0;z-index:60;min-width:240px;max-height:220px;overflow-y:auto;background:#fff;border:1px solid #dfe3e8;border-radius:6px;box-shadow:0 4px 14px rgba(0,0,0,.15)}',
      '.msp-dd-list.show{display:block}',
      '.msp-dd-item{padding:6px 10px;cursor:pointer;font-size:12.5px;border-bottom:1px solid #f5f5f5;color:#1f2937}',
      '.msp-dd-item:hover{background:#f3ecff}',
      '.msp-dd-item b{color:#5b21b6;margin-right:6px}'
    ].join('\n');
    document.head.appendChild(st);
  }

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
    }
    return out;
  }

  function isBatchNumberChar(c) {
    return /^PP0002$/i.test(String(c.code || '').trim()) ||
      String(c.description || '').trim().replace(/\s+/g, ' ').toLowerCase() === 'batch number';
  }

  function charsHtml(no, pi, part, m) {
    var h = '';
    var chars = (m && m.state === 'ok' && m.data && m.data.chars) || [];
    var ps = [];
    chars.forEach(function (c) {
      // PS characteristics SAP fills itself (dates, times: no value list) are read-only;
      // a PS characteristic WITH a value list is chosen by the user like any other
      if (c.is_ps && !(c.values && c.values.length)) { ps.push(c.description || c.code); return; }
      // "Batch Number" (PP0002) is filled by SAP from the part's batch: never entered here
      if (isBatchNumberChar(c)) { ps.push((c.description || c.code) + ' (from the batch above)'); return; }
      var cur = part.chars[c.code] ? part.chars[c.code].value : '';
      var label = '<span class="msp-code">' + esc(c.code) + '</span> ' + esc(c.description || '');
      var vals = c.values || [];
      if (vals.length) {
        var known = false;
        var opts = '<option value="">— not set —</option>' + vals.map(function (v) {
          var sel = String(v.value) === String(cur);
          if (sel) known = true;
          return '<option value="' + esc(v.value) + '"' + (sel ? ' selected' : '') + '>' +
            esc(v.value) + (v.text ? ' — ' + esc(v.text) : '') + '</option>';
        }).join('');
        if (cur && !known) opts += '<option value="' + esc(cur) + '" selected>' + esc(cur) + '</option>';
        h += '<label class="msp-f">' + label +
          '<select data-act="char" data-no="' + esc(no) + '" data-p="' + pi + '" data-code="' + esc(c.code) + '">' + opts + '</select></label>';
      } else {
        h += '<label class="msp-f">' + label + ' <span style="color:#9ca3af">(type the value)</span>' +
          '<input type="text" maxlength="30" value="' + esc(cur) + '" data-act="char" data-no="' + esc(no) +
          '" data-p="' + pi + '" data-code="' + esc(c.code) + '"></label>';
      }
    });
    var extra = part.extra.map(function (x, xi) {
      return '<div class="msp-chars"><label class="msp-f">Characteristic name (as SAP shows it, without the code)' +
        '<input type="text" value="' + esc(x.description) + '" data-act="xdesc" data-no="' + esc(no) + '" data-p="' + pi + '" data-x="' + xi + '"></label>' +
        '<label class="msp-f">Value<input type="text" maxlength="30" value="' + esc(x.value) + '" data-act="xval" data-no="' + esc(no) +
        '" data-p="' + pi + '" data-x="' + xi + '"></label>' +
        '<button type="button" class="msp-x" data-act="xdel" data-no="' + esc(no) + '" data-p="' + pi + '" data-x="' + xi + '">remove</button></div>';
    }).join('');
    var out = '';
    if (h) out += '<div class="msp-chars">' + h + '</div>';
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
    if (target === null) return '<div class="msp-sum">Parts total: ' + esc(fmtMilli(sum)) + ' ' + esc(it.unit) + ' (line quantity unknown)</div>';
    var rem = target - sum;
    var cls = (rem === 0 && !bad) ? 'ok' : 'bad';
    var txt = 'Parts total ' + fmtMilli(sum) + ' of ' + fmtMilli(target) + ' ' + it.unit + ' — ' +
      (rem === 0 ? 'matches' : (rem > 0 ? fmtMilli(rem) + ' still to place' : fmtMilli(-rem) + ' too much'));
    return '<div class="msp-sum ' + cls + '">' + esc(txt) + '</div>';
  }

  function partHtml(it, ln, pi, m) {
    var p = ln.parts[pi];
    var no = it.item_no;
    return '<div class="msp-part"><div class="msp-part-row">' +
      '<span class="msp-pnum">Part ' + (pi + 1) + '</span>' +
      '<label class="msp-f">Quantity<input type="text" inputmode="decimal" class="msp-w-qty" value="' + esc(p.qty) +
        '" data-act="qty" data-no="' + esc(no) + '" data-p="' + pi + '"></label>' +
      '<label class="msp-f msp-dd">Storage location<input type="text" class="msp-w-loc" autocomplete="off" value="' + esc(p.location) +
        '" data-act="loc" data-no="' + esc(no) + '" data-p="' + pi + '"><div class="msp-dd-list"></div></label>' +
      '<label class="msp-f">Batch<input type="text" class="msp-w-batch" maxlength="' + BATCH_MAX + '" value="' + esc(p.batch) +
        '" data-act="batch" data-no="' + esc(no) + '" data-p="' + pi + '"></label>' +
      (ln.parts.length > 2 ? '<button type="button" class="msp-x" data-act="del" data-no="' + esc(no) + '" data-p="' + pi + '">remove part</button>' : '') +
      '</div>' + charsHtml(no, pi, p, m) + '</div>';
  }

  function lineHtml(it) {
    var ln = lines[it.item_no];
    var split = ln.mode === 'split';
    var h = '<div class="msp-line"><div class="msp-line-top">' +
      '<span class="msp-item">Item ' + esc(it.item_no) + '</span>' +
      '<span>' + esc(it.material.replace(/^0+/, '')) + '</span>' +
      '<span class="msp-target">' + esc(it.short_text) + '</span>' +
      '<span class="msp-target">Line qty <b>' + esc(it.qty) + '</b> ' + esc(it.unit) + '</span>' +
      '<span class="msp-toggle">' +
      '<button type="button" data-act="mode" data-no="' + esc(it.item_no) + '" data-mode="normal" class="' + (split ? '' : 'on') + '">Normal</button>' +
      '<button type="button" data-act="mode" data-no="' + esc(it.item_no) + '" data-mode="split" class="' + (split ? 'on' : '') + '">Split batch</button>' +
      '</span></div>';
    if (!split && usesPanel()) {
      h += '<div class="msp-nline"><span style="color:#6b7280;font-size:12.5px">Normal line — Batch and Storage Location are set in the table above.</span> ' +
        '<b class="msp-nsum" style="font-size:12.5px" data-nsum-no="' + esc(it.item_no) + '"></b></div>';
    }
    if (!split) {
      h += '<div class="msp-cls" style="padding:6px 16px 2px"><label style="font-size:13px;cursor:pointer"><input type="checkbox" data-act="cls" data-no="' + esc(it.item_no) + '"' +
        (ln.cls.on ? ' checked' : '') + '> Add classification (characteristics) to this line</label></div>';
      if (ln.cls.on) {
        h += '<div class="msp-parts">' + masterNote(masters[it.material]) + charsHtml(it.item_no, 'c', ln.cls, masters[it.material]) + '</div>';
      }
    }
    if (split) {
      var m = masters[it.material];
      h += '<div class="msp-parts">' + sumInfo(it, ln) + masterNote(m);
      ln.parts.forEach(function (p, pi) { h += partHtml(it, ln, pi, m); });
      if (ln.parts.length < MAX_PARTS) {
        h += '<button type="button" class="msp-add" data-act="add" data-no="' + esc(it.item_no) + '">＋ Add a part</button>';
      }
      h += '</div>';
    }
    return h + '</div>';
  }

  function render() {
    syncTableLocations();
    // keep keyboard focus when a re-render happens while someone is typing
    var ae = document.activeElement, keep = null;
    if (ae && mount.contains(ae) && ae.getAttribute && ae.getAttribute('data-act')) {
      keep = { act: ae.getAttribute('data-act'), no: ae.getAttribute('data-no'), p: ae.getAttribute('data-p'),
               code: ae.getAttribute('data-code'), x: ae.getAttribute('data-x'), pos: ae.selectionStart };
    }
    var h = '<div class="msp-card"><div class="msp-head"><span>✂ Split batch release (optional)</span>' +
      '<span style="font-weight:400;color:#6b7280;font-size:12px">Leave a line on “Normal” to release it as usual, or tick “Add classification” on it.</span>' +
      '</div>';
    if (usesPanel()) {
      h += '<div class="msp-note" style="padding:6px 16px 0">Split lines are filled in below, part by part. Lines left on “Normal” keep their Batch and ' +
        'Storage Location in the table above. The Storage Location at the top of the page is only used for a Normal line left on “same as above”.</div>';
    }
    h += items.map(lineHtml).join('');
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
    mount.innerHTML = h;
    syncMainRows();
    refreshNormalSummaries();
    if (keep) {
      var sel = '[data-act="' + keep.act + '"]' + (keep.no != null ? '[data-no="' + keep.no + '"]' : '') +
        (keep.p != null ? '[data-p="' + keep.p + '"]' : '') + (keep.code != null ? '[data-code="' + keep.code + '"]' : '') +
        (keep.x != null ? '[data-x="' + keep.x + '"]' : '');
      var el = mount.querySelector(sel);
      if (el) { el.focus(); try { if (keep.pos != null) el.setSelectionRange(keep.pos, keep.pos); } catch (e) { /* select */ } }
    }
  }

  // ------------------------------------------------------------ events
  mount.addEventListener('click', function (e) {
    var t = e.target.closest ? e.target.closest('[data-act]') : null;
    if (!t || !mount.contains(t)) return;
    var act = t.getAttribute('data-act'), no = t.getAttribute('data-no');
    var ln = no ? lines[no] : null, pRaw = t.getAttribute('data-p'), p = parseInt(pRaw, 10);
    if (act === 'mode') { setMode(no, t.getAttribute('data-mode')); }
    else if (act === 'cls') { toggleCls(no); }
    else if (act === 'add' && ln && ln.parts.length < MAX_PARTS) { ln.parts.push(newPart()); changed(true); }
    else if (act === 'del' && ln && ln.parts.length > 2) { ln.parts.splice(p, 1); changed(true); }
    else if (act === 'xadd' && ln && partOf(ln, pRaw)) { partOf(ln, pRaw).extra.push({ description: '', value: '' }); changed(true); }
    else if (act === 'xdel' && ln && partOf(ln, pRaw)) { partOf(ln, pRaw).extra.splice(parseInt(t.getAttribute('data-x'), 10), 1); changed(true); }
    else if (act === 'showdata') { showData = !showData; render(); }
    else if (act === 'showbot') { showBot = !showBot; if (showBot) { loadBotPreview(); } render(); }
    else if (act === 'locpick') {
      var pick = t.getAttribute('data-code');
      var hostNo = t.getAttribute('data-no'), hostPRaw = t.getAttribute('data-p');
      if (lines[hostNo]) {
        if (lines[hostNo].parts[parseInt(hostPRaw, 10)]) { lines[hostNo].parts[parseInt(hostPRaw, 10)].location = pick; }
        changed(true);
      }
    }
  });

  mount.addEventListener('input', function (e) {
    var t = e.target, act = t.getAttribute && t.getAttribute('data-act');
    if (!act) return;
    var no = t.getAttribute('data-no'), ln = lines[no];
    if (!ln) return;
    var pRaw = t.getAttribute('data-p'), p = parseInt(pRaw, 10), part = partOf(ln, pRaw);
    if (!part) return;
    if (act === 'qty') { part.qty = t.value; refreshSum(no); }
    else if (act === 'batch') { part.batch = t.value; }
    else if (act === 'loc') { part.location = t.value.trim().toUpperCase(); showLocList(t); }
    else if (act === 'char') { setChar(no, pRaw, t); }
    else if (act === 'xdesc') { part.extra[parseInt(t.getAttribute('data-x'), 10)].description = t.value; }
    else if (act === 'xval') { part.extra[parseInt(t.getAttribute('data-x'), 10)].value = t.value; }
    scheduleSave();
    updateDataPanel();
  });
  mount.addEventListener('change', function (e) {
    var t = e.target, act = t.getAttribute && t.getAttribute('data-act');
    if (act === 'char') {
      var no = t.getAttribute('data-no');
      if (lines[no]) { setChar(no, t.getAttribute('data-p'), t); scheduleSave(); updateDataPanel(); }
    }
    if (t.id === 'mspCheckOnly') { checkOnly = !!t.checked; }
  });
  mount.addEventListener('focusin', function (e) {
    var t = e.target;
    if (t.getAttribute && t.getAttribute('data-act') === 'loc') showLocList(t);
  });
  document.addEventListener('click', function (e) {
    if (!mount.contains(e.target) || !(e.target.closest && e.target.closest('.msp-dd'))) {
      var open = mount.querySelectorAll('.msp-dd-list.show');
      for (var i = 0; i < open.length; i++) open[i].classList.remove('show');
    }
  });

  function setChar(no, p, t) {
    var part = partOf(lines[no], p), code = t.getAttribute('data-code');
    if (!part) return;
    var chars = charsOf(itemByNo(no).material);
    var def = null;
    for (var i = 0; i < chars.length; i++) if (chars[i].code === code) def = chars[i];
    var v = String(t.value || '').trim();
    if (!v) { delete part.chars[code]; return; }
    var text = '';
    if (def && def.values) {
      for (var j = 0; j < def.values.length; j++) if (String(def.values[j].value) === v) text = def.values[j].text || '';
    }
    part.chars[code] = { description: def ? def.description : '', value: v, text: text };
  }
  function charsOf(material) {
    var m = masters[material];
    return (m && m.state === 'ok' && m.data && m.data.chars) || [];
  }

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
    list.classList.add('show');
  }

  function refreshSum(no) {
    // only the totals line changes while typing a quantity: no full re-render, so the cursor stays put
    var cards = mount.querySelectorAll('.msp-line');
    for (var i = 0; i < items.length; i++) {
      if (items[i].item_no === no && cards[i]) {
        var s = cards[i].querySelector('.msp-sum');
        if (s) s.outerHTML = sumInfo(items[i], lines[no]);
      }
    }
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

  function changed(rerender) {
    errorsShown = [];
    if (showBot) loadBotPreview();
    if (rerender) render();
    scheduleSave();
  }

  // ------------------------------------------- the original line table
  function syncMainRows() {
    var rows = document.querySelectorAll('#migo105ItemsBody tr[data-line]');
    for (var r = 0; r < rows.length; r++) {
      var lineNo = parseInt(rows[r].getAttribute('data-line'), 10);
      var inp = rows[r].querySelector('.batch-input');
      if (!inp) continue;
      var isSplit = items.some(function (i) { return i.line === lineNo && lines[i.item_no] && lines[i.item_no].mode === 'split'; });
      if (isSplit) {
        if (!inp.hasAttribute('data-msp-off')) { inp.setAttribute('data-msp-off', inp.placeholder || ''); }
        inp.disabled = true; inp.placeholder = '(see split below)';
      } else if (inp.hasAttribute('data-msp-off')) {
        inp.disabled = false; inp.placeholder = inp.getAttribute('data-msp-off'); inp.removeAttribute('data-msp-off');
      }
    }
  }
  function onTableEdit() { refreshNormalSummaries(); updateDataPanel(); }
  window.miOnDraftRestored105 = onTableEdit;     // called by migo_105_draft.js after it fills the table back in
  function watchMainTable() {
    var tb = $('migo105ItemsBody');
    if (tb) {
      tb.addEventListener('input', onTableEdit);
      tb.addEventListener('change', onTableEdit);
    }
    var topEl = $('storageLocation105');
    if (topEl) { topEl.addEventListener('input', onTableEdit); topEl.addEventListener('change', onTableEdit); }
    // picking a location sets a hidden input directly (no event): follow the picker too
    if (typeof window._selectStorageLocation105 === 'function') {
      var origPick = window._selectStorageLocation105;
      window._selectStorageLocation105 = function (loc) { origPick(loc); onTableEdit(); };
    }
    if (!tb || !window.MutationObserver) return;
    new MutationObserver(function () { syncMainRows(); syncTableLocations(); refreshNormalSummaries(); }).observe(tb, { childList: true, subtree: true });
  }

  // -------------------------------------------------------- build / check
  function buildSplit() {
    var out = [];
    items.forEach(function (it) {
      var ln = lines[it.item_no];
      if (ln.mode !== 'split') {
        var nrow = { item_no: it.item_no, mode: 'normal', location: normalLoc(it) };
        if (ln.cls && ln.cls.on) { var cc = collectChars(ln.cls); if (cc.length) nrow.chars = cc; }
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
        if (!nl) errs.push(tag + ': choose a storage location for this line in the table above (or fill in the Storage Location at the top of the page).');
        else if (locations.length && !locations.some(function (l) { return String(l.code).toUpperCase() === nl.toUpperCase(); })) {
          errs.push(tag + ': ' + nl + ' is not an active storage location.');
        }
        if (ln.cls && ln.cls.on) {
          var cch = collectChars(ln.cls);
          if (!cch.some(function (c) { return String(c.value || '').trim(); })) {
            errs.push(tag + ': enter at least one characteristic value, or untick "Add classification".');
          }
          ln.cls.extra.forEach(function (x) {
            if (String(x.value || '').trim() && !String(x.description || '').trim()) errs.push(tag + ': a characteristic value has no name.');
          });
        }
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
        render();
        showToast('Please fix the split batch details first.', 'warning');
        var box = mount.querySelector('.msp-errors');
        if (box && box.scrollIntoView) box.scrollIntoView({ block: 'center', behavior: 'smooth' });
        return;
      }
      render();
      var dry = !!(cfg && cfg.is_admin && checkOnly);
      showConfirm(
        dry ? 'Check only — nothing will be posted' : 'Confirm MIGO 105 Posting (split batches)',
        dry ? 'The bot will fill MIGO 105 in SAP with your split batches and report what SAP says, without posting.'
            : 'You are about to post MIGO 105 (Release from Blocked Stock) to SAP, with the split batches shown. ' +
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
        statusEl.textContent = '✓ MIGO 105 posted with split batches! Proceed to MIRO.';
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
      else if (ln.cls && ln.cls.on) d.lines[it.item_no] = { mode: 'normal', cls: { chars: ln.cls.chars, extra: ln.cls.extra } };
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
              on: true,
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
              extra: Array.isArray(p.extra) ? p.extra : []
            };
          });
          while (lines[no].parts.length < 2) lines[no].parts.push(newPart());
          loadMaster(itemByNo(no).material);
        });
        if (usesPanel()) { lastSaved = JSON.stringify(snapshot()); render(); }
      }
    }).catch(function () { /* no draft */ }).then(function () { loadedDraft = true; });
  }
})();
