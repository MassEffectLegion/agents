/* copy.js — v0.3.3 (81679b76): копирование текста из окна клиента.
 *
 * Замечание человека 14.12: «в меню где агент отвечает поле недоступно для
 * копирования, нужно чтобы я мог копировать мысли/действия, HR и т.д., чтобы
 * повторно использовать текст агента, не перебирая его руками».
 *
 * Лечится в трёх слоях:
 *   1) окно pywebview создано с text_select=True — без него выделение текста
 *      ВЫКЛЮЧЕНО на уровне окна (ни мышь, ни Ctrl+C не работают);
 *   2) CSS user-select:text для блоков ответа (страховка);
 *   3) кнопки ниже: копировать блок / всю ленту / сохранить ленту в файл —
 *      чтобы текст вообще не приходилось выделять мышкой.
 *
 * Буфер обмена: navigator.clipboard требует безопасного контекста, а pywebview
 * грузит страницу с file://, поэтому основной путь — execCommand("copy") на
 * временной textarea (работает в WebView2), clipboard API — запасной.
 */
"use strict";
(function () {
  function ensureStyle() {
    if (document.getElementById("kg-copy-style")) return;
    var st = document.createElement("style");
    st.id = "kg-copy-style";
    st.textContent =
      ".kg-cp{position:absolute;top:2px;right:2px;padding:0 6px;font-size:11px;" +
      "line-height:16px;border:1px solid #3a3a44;border-radius:3px;background:#26262b;" +
      "color:#9a9aa6;cursor:pointer;opacity:0;z-index:3}" +
      ".kg-cp:hover{opacity:1;color:#e6e6ea;border-color:#4f8cff}" +
      ".kg-cp.kg-done{color:#4caf50;opacity:1}" +
      "[data-kg-copyable]{position:relative}" +
      "[data-kg-copyable]:hover .kg-cp{opacity:1}";
    document.head.appendChild(st);
  }

  function flash(btn, okFlag) {
    if (!btn) return;
    var old = btn.getAttribute("data-label") || btn.textContent;
    btn.setAttribute("data-label", old);
    btn.textContent = okFlag ? "✓" : "Ctrl+C";
    btn.classList.add("kg-done");
    setTimeout(function () {
      btn.textContent = old;
      btn.classList.remove("kg-done");
    }, 1400);
  }

  function copyRaw(text) {
    var ta = document.createElement("textarea");
    ta.value = String(text == null ? "" : text);
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    ta.style.top = "0";
    document.body.appendChild(ta);
    var ok = false, val = ta.value;
    try {
      ta.focus();
      ta.setSelectionRange(0, val.length);
      ok = document.execCommand("copy");
    } catch (e) {
      ok = false;
    }
    document.body.removeChild(ta);
    if (ok) return Promise.resolve(true);
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(val).then(
        function () { return true; }, function () { return false; });
    }
    return Promise.resolve(false);
  }

  function selectText(el) {
    try {
      var r = document.createRange();
      r.selectNodeContents(el);
      var s = window.getSelection();
      s.removeAllRanges();
      s.addRange(r);
      return true;
    } catch (e) {
      return false;
    }
  }

  function textOf(el, getText) {
    if (typeof getText === "function") {
      try { return String(getText(el) == null ? "" : getText(el)); }
      catch (e) { /* fallthrough */ }
    }
    if (typeof getText === "string" && el[getText]) {
      return String(el[getText] || "");
    }
    //innerText сохраняет переносы строк (важно для pre-wrap-блоков)
    return String(el.innerText || el.textContent || "");
  }

  var API = {
    copyText: function (text, btn) {
      return copyRaw(text).then(function (ok) {
        flash(btn, ok);
        window.__kgLastCopy = String(text == null ? "" : text);
        return ok;
      });
    },
    /* Кнопка «Копировать» на элементе. opts: {kind, getText(el), sourceEl} */
    enhance: function (el, opts) {
      if (!el || el.dataset.kgHasBtn === "1") return el;
      ensureStyle();
      opts = opts || {};
      el.setAttribute("data-kg-copyable", opts.kind || "text");
      el.dataset.kgHasBtn = "1";
      var b = document.createElement("button");
      b.type = "button";
      b.className = "kg-cp";
      b.textContent = "⧉";
      b.title = "Скопировать этот блок";
      b.addEventListener("click", function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        var src = opts.sourceEl || el;
        API.copyText(textOf(src, opts.getText), b);
      });
      el.appendChild(b);
      return el;
    },
    copyAll: function (container, opts) {
      opts = opts || {};
      var items = Array.prototype.slice.call(
        container.querySelectorAll(opts.selector || "[data-kg-copyable]"));
      var parts = items.map(function (el, i) {
        var head = el.getAttribute("data-kg-label") ||
          (el.className || "").split(/\s+/).filter(Boolean).join(".");
        return "[" + (i + 1) + "] " + head + "\n" + textOf(el, opts.getText);
      });
      return API.copyText(parts.join("\n\n"), opts.btn);
    },
    plain: function (el, getText) { return textOf(el, getText); },
    selectText: selectText,
    lastCopy: function () { return window.__kgLastCopy || ""; },
  };

  window.kgCopy = API;
})();
