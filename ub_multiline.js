// ==UserScript==
// @name         UB Multiline
// @namespace    http://tampermonkey.net/
// @version      0.2
// @description  Multiline urbackup gui fields. UrBackup stores "Excluded/Included files (with wildcards)" as one string joined by ';'. This shim keeps that format but shows one pattern per line. 
// @author       Andrej Walilko
// @match        https://backups.yourdomain.com/
// @icon         https://www.google.com/s2/favicons?sz=64&domain=urbackup.com
// @grant        none
// ==/UserScript==
(function () {
  'use strict';

  var LABELS = [/excluded files/i, /included files/i, /default directories/i];
  var NAME_RE = /(exclude|include).*files|default_dirs/i;
  var SEP = ';';

  var fields = [];   // { orig, state, box }

  function toLines(v) {
    return (v || '').split(SEP).map(function (s) { return s.trim(); })
      .filter(Boolean).join('\n');
  }
  function toJoined(v) {
    return (v || '').split(/\r?\n/).map(function (s) { return s.trim(); })
      .filter(Boolean).join(SEP);
  }
  function controlsIn(n) {
    return n.querySelectorAll('textarea, input:not([type="hidden"]), select').length;
  }
  function isTarget(el) {
    if (el.tagName === 'INPUT' && (el.type || '').toLowerCase() !== 'text') return false;
    if (el.dataset && el.dataset.ubMl) return false;
    if (NAME_RE.test(el.name || '')) return true;
    var n = el.parentElement, up = 0;
    while (n && n !== document.body && up < 7) {
      if (controlsIn(n) <= 1) {
        var txt = (n.textContent || '').replace(/\s+/g, ' ').trim();
        if (txt && txt.length < 400 && LABELS.some(function (re) { return re.test(txt); }))
          return true;
      }
      n = n.parentElement; up++;
    }
    return false;
  }

  function sync(f, fireEvents) {
    var v = f.state.value;
    // 1. property (already via getter/setter, but be explicit)
    if (f.orig.value !== v) f.orig.value = v;   // triggers our setter, focused-guard ok
    // 2. attribute, for code that reads attr('value') / defaultValue
    try { f.orig.setAttribute('value', v); } catch (e) {}
    // 3. events, for change-driven models
    if (fireEvents) {
      try {
        f.orig.dispatchEvent(new Event('input',  { bubbles: true }));
        f.orig.dispatchEvent(new Event('change', { bubbles: true }));
      } catch (e) {}
    }
  }

  function enhance(orig) {
    orig.dataset.ubMl = '1';
    var state = { value: orig.value == null ? '' : String(orig.value) };

    var box = document.createElement('textarea');
    box.rows = 8;
    box.spellcheck = false;
    box.className = (orig.className ? orig.className + ' ' : '') + 'ub-ml-box';
    box.style.cssText =
      'width:100%;min-height:9em;font-family:monospace;font-size:13px;' +
      'line-height:1.5;resize:vertical;';
    box.value = toLines(state.value);

    var hint = document.createElement('div');
    hint.style.cssText = 'font-size:11px;opacity:.75;margin-top:2px;';
    hint.textContent = 'One pattern per line (saved as a single ' + SEP + '-separated list). ';
    var count = document.createElement('span');
    hint.appendChild(count);

    // Keep the original in the layout (1px, transparent) so :visible / offsetParent checks in the save routine still pass.
    orig.style.cssText =
      'position:absolute;opacity:0;width:1px;height:1px;overflow:hidden;' +
      'pointer-events:none;border:0;padding:0;margin:0;';

    orig.parentNode.insertBefore(box, orig.nextSibling);
    orig.parentNode.insertBefore(hint, box.nextSibling);

    var f = { orig: orig, state: state, box: box };
    fields.push(f);

    function refreshCount() {
      var n = state.value === '' ? 0 : state.value.split(SEP).filter(Boolean).length;
      count.textContent = n + (n === 1 ? ' entry' : ' entries');
    }

    try {
      Object.defineProperty(orig, 'value', {
        configurable: true,
        get: function () { return state.value; },
        set: function (v) {
          state.value = v == null ? '' : String(v);
          // Don't clobber what the user is typing during a panel refresh.
          if (document.activeElement !== box) {
            box.value = toLines(state.value);
            refreshCount();
          }
        }
      });
    } catch (e) {
      console.warn('[ub-multiline] value hook failed', e);
    }

    box.addEventListener('input', function () {
      state.value = toJoined(box.value);
      refreshCount();
      sync(f, true);
    });
    box.addEventListener('change', function () { sync(f, true); });
    box.addEventListener('blur', function () {
      box.value = toLines(state.value);
      sync(f, true);
    });

    // Paste ";a;b;c" into an empty box -> one per line.
    box.addEventListener('paste', function (ev) {
      var cd = ev.clipboardData || window.clipboardData;
      var t = cd ? cd.getData('text') : '';
      if (t && t.indexOf('\n') === -1 && t.indexOf(SEP) !== -1) {
        ev.preventDefault();
        var paste = toLines(t);
        if (typeof box.setRangeText === 'function') {
          box.setRangeText(paste, box.selectionStart, box.selectionEnd, 'end');
          box.dispatchEvent(new Event('input', { bubbles: true }));
        } else {
          document.execCommand('insertText', false, paste);
        }
      }
    });

    refreshCount();
    if (window.console) console.info('[ub-multiline] enhanced:', orig.name || '(no name)');
  }

  function scan() {
    var nodes = document.querySelectorAll('textarea, input[type="text"]');
    for (var i = 0; i < nodes.length; i++) {
      if (isTarget(nodes[i])) enhance(nodes[i]);
    }
  }

  function syncAll() {
    // drop entries whose original left the DOM (panel re-render)
    fields = fields.filter(function (f) { return f.orig.isConnected; });
    fields.forEach(function (f) { sync(f, false); });
  }
  window.ubMultilineSync = syncAll;

  // Capture-phase, so this runs before the page's own Save handler
  document.addEventListener('click', syncAll, true);
  document.addEventListener('submit', syncAll, true);
  document.addEventListener('keydown', function (e) {
    if ((e.ctrlKey || e.metaKey) && e.key === 's') syncAll();
  }, true);

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', scan);
  else scan();

  var pending = false;
  new MutationObserver(function () {
    if (pending) return;
    pending = true;
    setTimeout(function () { pending = false; scan(); syncAll(); }, 250);
  }).observe(document.documentElement, { childList: true, subtree: true });

  setInterval(scan, 2000);
})();
