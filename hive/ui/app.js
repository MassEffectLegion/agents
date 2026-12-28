/* hive Client — фронтенд (pywebview js_api). Тёмная тема ~OWUI. */
"use strict";

const $ = (id) => document.getElementById(id);
const api = () => window.pywebview.api;

const state = {
  model: null,
  models: [],
  attachments: [],   // пути к картинкам
  streaming: false,
  pollTimer: null,
  lastUserText: "",
};

/* ---------------- утилиты ---------------- */

function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

/* markdown-lite: код-блоки ```, инлайн `code`, **bold**, списки - / * */
function mdLite(text) {
  const blocks = [];
  let t = String(text).replace(/```([\s\S]*?)```/g, (m, code) => {
    blocks.push(code.replace(/^\n+|\n+$/g, ""));
    return "\u0000BLOCK" + (blocks.length - 1) + "\u0000";
  });
  t = esc(t);
  t = t.replace(/`([^`]+)`/g, "<code>$1</code>");
  t = t.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  // списки
  t = t.replace(/(^|\n)((?:[-*] .*(?:\n|$))+)/g, (m, pre, list) => {
    const items = list.trim().split("\n").map((l) => "<li>" + l.replace(/^[-*] /, "") + "</li>").join("");
    return pre + "<ul>" + items + "</ul>";
  });
  t = t.replace(/\u0000BLOCK(\d+)\u0000/g, (m, i) => "<pre>" + esc(blocks[+i]) + "</pre>");
  return t;
}

function setStatus(text) { $("status-line").textContent = text || ""; }

/* ---------------- экран настроек ---------------- */

async function initSettings() {
  const s = await api().get_settings();
  $("api-url").value = s.api_url || "";
  $("api-token").value = "";
  $("api-token").placeholder = s.has_token
    ? "сохранён (" + s.token_masked + ") — оставьте пустым, чтобы не менять"
    : "sk-... (не сохраняется в лог)";
  $("config-path").textContent = "config: " + s.config_path;
  $("gen-model").value = s.gen_model || "qwen-image-2.1-turbo-df";
  state.model = s.chat_model;
}

$("toggle-token").addEventListener("click", () => {
  const el = $("api-token");
  el.type = el.type === "password" ? "text" : "password";
});

$("btn-test").addEventListener("click", async () => {
  const msg = $("settings-msg");
  msg.className = "msg";
  msg.textContent = "Проверка...";
  // сохраняем url+токен во временный клиент через save_settings (без перехода)
  await api().save_settings($("api-url").value, $("api-token").value);
  const r = await api().test_connection();
  msg.className = "msg " + (r.ok ? "ok" : "err");
  msg.textContent = r.message;
});

$("btn-save").addEventListener("click", async () => {
  const msg = $("settings-msg");
  const r = await api().save_settings($("api-url").value, $("api-token").value);
  if (r.ok) {
    $("settings-screen").classList.add("hidden");
    $("main-screen").classList.remove("hidden");
    await enterMain();
  } else {
    msg.className = "msg err";
    msg.textContent = r.message || "Ошибка сохранения";
  }
});

/* ---------------- основной экран ---------------- */

async function enterMain() {
  await refreshModels();
  setStatus("Готово. Выберите модель и напишите сообщение.");
}

async function refreshModels() {
  const list = $("model-list");
  list.innerHTML = "<li>загрузка...</li>";
  const r = await api().list_models();
  if (!r.ok) {
    list.innerHTML = '<li class="cell-err">' + esc(r.message) + "</li>";
    return;
  }
  state.models = r.models;
  list.innerHTML = "";
  r.models.forEach((m) => {
    const li = document.createElement("li");
    li.dataset.id = m.id;
    li.innerHTML = "<span>" + esc(m.id) + "</span>" +
      (m.vision ? '<span class="badge">VISION</span>' : "");
    li.addEventListener("click", () => selectModel(m.id));
    list.appendChild(li);
  });
  // выбрать текущую/первую
  const cur = state.model && r.models.find((m) => m.id === state.model);
  selectModel(cur ? state.model : (r.models[0] && r.models[0].id));
}

function selectModel(id) {
  if (!id) return;
  state.model = id;
  document.querySelectorAll("#model-list li").forEach((li) => {
    li.classList.toggle("active", li.dataset.id === id);
  });
  setStatus("Модель: " + id);
}

$("btn-refresh-models").addEventListener("click", refreshModels);
$("btn-settings").addEventListener("click", () => {
  $("main-screen").classList.add("hidden");
  $("settings-screen").classList.remove("hidden");
  initSettings();
});

/* ---------------- чат ---------------- */

function addMessage(role, html) {
  const log = $("chat-log");
  const row = document.createElement("div");
  row.className = "msg-row " + role;
  row.innerHTML = '<div class="msg-role">' +
    (role === "user" ? "Вы" : "hive") + "</div>" +
    '<div class="bubble">' + html + "</div>";
  log.appendChild(row);
  log.scrollTop = log.scrollHeight;
  const bubble = row.querySelector(".bubble");
  // v0.3.3 (81679b76): текст ответа чата тоже должен копироваться по кнопке
  if (window.kgCopy) window.kgCopy.enhance(bubble, { kind: role });
  return bubble;
}

/* v0.3.3: Ctrl+Shift+C — скопировать последний ответ (быстрый путь). */
document.addEventListener("keydown", (e) => {
  if (e.ctrlKey && e.shiftKey && (e.key === "C" || e.key === "C")) {
    const bs = document.querySelectorAll("#chat-log .msg-row.assistant .bubble");
    if (!bs.length) return;
    e.preventDefault();
    window.kgCopy && window.kgCopy.copyText(
      bs[bs.length - 1].innerText.replace(/\s+$/, ""));
  }
});

function renderAttachments() {
  const box = $("attachments");
  box.innerHTML = "";
  state.attachments.forEach((p, i) => {
    const chip = document.createElement("div");
    chip.className = "chip";
    chip.innerHTML = "🖼 " + esc(p.split(/[\\/]/).pop()) +
      ' <button data-i="' + i + '">✕</button>';
    chip.querySelector("button").addEventListener("click", () => {
      state.attachments.splice(i, 1);
      renderAttachments();
    });
    box.appendChild(chip);
  });
}

$("btn-attach").addEventListener("click", async () => {
  const r = await api().pick_image();
  if (r.ok && r.path) {
    state.attachments.push(r.path);
    renderAttachments();
  }
});

async function sendMessage() {
  if (state.streaming) return;
  const input = $("chat-input");
  const text = input.value.trim();
  if (!text && state.attachments.length === 0) return;
  if (!state.model) { setStatus("Выберите модель слева."); return; }

  state.lastUserText = text;
  const imgs = state.attachments.slice();
  state.attachments = [];
  renderAttachments();

  let userHtml = esc(text);
  imgs.forEach((p) => {
    userHtml += '<div class="hint">📎 ' + esc(p.split(/[\\/]/).pop()) + "</div>";
  });
  addMessage("user", userHtml);

  input.value = "";
  input.style.height = "auto";

  const bubble = addMessage("assistant", '<span class="typing"></span>');
  let acc = "";
  state.streaming = true;
  $("btn-send").classList.add("hidden");
  $("btn-stop").classList.remove("hidden");
  $("btn-retry").classList.add("hidden");

  const t0 = performance.now();
  await api().chat_start(state.model, text, imgs);

  const poll = async () => {
    const r = await api().chat_poll();
    for (const ev of r.events) {
      if (ev.type === "content") {
        acc += ev.text;
        bubble.innerHTML = mdLite(acc) + '<span class="typing"></span>';
        $("chat-log").scrollTop = $("chat-log").scrollHeight;
      } else if (ev.type === "reasoning") {
        // reasoning не показываем в основном пузыре (можно в лог)
      } else if (ev.type === "error") {
        bubble.innerHTML = '<span class="cell-err">Ошибка: ' + esc(ev.message) + "</span>";
      } else if (ev.type === "stopped") {
        bubble.innerHTML = mdLite(acc || "(остановлено)");
      } else if (ev.type === "final") {
        bubble.innerHTML = mdLite(acc || "(пустой ответ)");
        const dt = ((performance.now() - t0) / 1000).toFixed(2);
        const usage = ev.usage ? " | tokens: " + (ev.usage.total_tokens || "?") : "";
        setStatus("Модель: " + state.model + " | latency: " + dt + "s" + usage);
      }
    }
    if (r.running) {
      state.pollTimer = setTimeout(poll, 120);
    } else {
      finishStream();
    }
  };
  poll();
}

function finishStream() {
  state.streaming = false;
  clearTimeout(state.pollTimer);
  $("btn-send").classList.remove("hidden");
  $("btn-stop").classList.add("hidden");
  $("btn-retry").classList.remove("hidden");
}

$("btn-send").addEventListener("click", sendMessage);
$("btn-stop").addEventListener("click", async () => {
  await api().chat_stop();
  finishStream();
});
$("btn-retry").addEventListener("click", async () => {
  const r = await api().retry_last();
  if (r.ok && r.message) {
    const c = r.message.content;
    $("chat-input").value = typeof c === "string" ? c : state.lastUserText;
  }
});
$("btn-new-session").addEventListener("click", async () => {
  await api().new_session();
  $("chat-log").innerHTML = "";
  setStatus("Новая сессия.");
});

const input = $("chat-input");
input.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    sendMessage();
  }
});
input.addEventListener("input", () => {
  input.style.height = "auto";
  input.style.height = Math.min(input.scrollHeight, 160) + "px";
});

/* ---------------- транскрипция аудио (whisper, SOW 0.9.2) ---------------- */

$("btn-transcribe").addEventListener("click", async () => {
  const fi = $("tr-file");
  const box = $("tr-result");
  const files = fi && fi.files ? fi.files : [];
  if (!files.length) {
    box.innerHTML = '<span class="cell-err">выберите аудио-файл</span>';
    return;
  }
  const f = files[0];
  if (f.size > 25 * 1024 * 1024) {
    box.innerHTML = '<span class="cell-err">файл больше 25 МБ</span>';
    return;
  }
  box.innerHTML = '<span class="hint">Распознавание...</span>';
  try {
    const dataUrl = await new Promise((res, rej) => {
      const rd = new FileReader();
      rd.onload = () => res(rd.result);
      rd.onerror = () => rej(rd.error || new Error("read fail"));
      rd.readAsDataURL(f);
    });
    const r = await api().transcribe_audio(
      $("tr-model").value.trim() || "whisper-large-v3-df",
      dataUrl, f.name, f.type || "audio/wav");
    if (!r.ok) {
      box.innerHTML = '<span class="cell-err">' + esc(r.message || "ошибка") + "</span>";
      return;
    }
    box.innerHTML = "";
    const head = document.createElement("div");
    head.className = "hint";
    head.textContent = (r.language ? "язык: " + r.language + " · " : "") +
      "длительность: " + (r.duration || "?") + "с · api: " + (r.latency || "?") + "с · " +
      "сегментов: " + (r.segments ? r.segments.length : 0);
    box.appendChild(head);
    const pre = document.createElement("pre");
    pre.style.whiteSpace = "pre-wrap";
    pre.textContent = r.text || "(пусто)";
    box.appendChild(pre);
    if (r.segments && r.segments.length) {
      const det = document.createElement("details");
      const sum = document.createElement("summary");
      sum.textContent = "сегменты с тайм-кодами";
      det.appendChild(sum);
      r.segments.forEach((sg) => {
        const line = document.createElement("div");
        line.className = "hint";
        const st = (sg.start != null ? sg.start : 0).toFixed ? sg.start.toFixed(1) : sg.start;
        const en = (sg.end != null ? sg.end : 0).toFixed ? sg.end.toFixed(1) : sg.end;
        line.textContent = "[" + st + " – " + en + "] " + (sg.text || "");
        det.appendChild(line);
      });
      box.appendChild(det);
    }
    const cp = document.createElement("button");
    cp.className = "btn-secondary full";
    cp.textContent = "Копировать текст";
    cp.style.marginTop = "8px";
    cp.addEventListener("click", async () => {
      try { await navigator.clipboard.writeText(r.text || ""); setStatus("текст скопирован"); }
      catch (e) { setStatus("копирование не разрешено браузером"); }
    });
    box.appendChild(cp);
  } catch (e) {
    box.innerHTML = '<span class="cell-err">transcribe: ' + esc(String(e)) + "</span>";
  }
});

/* ---------------- генерация картинок ---------------- */

$("btn-gen").addEventListener("click", async () => {
  const prompt = $("gen-prompt").value.trim();
  if (!prompt) return;
  const box = $("gen-result");
  box.innerHTML = '<span class="hint">Генерация...</span>';
  const r = await api().generate_image(
    $("gen-model").value, prompt, $("gen-size").value, 1);
  if (!r.ok) {
    box.innerHTML = '<span class="cell-err">' + esc(r.message) + "</span>";
    return;
  }
  box.innerHTML = "";
  r.images.forEach((img) => {
    const el = document.createElement("img");
    el.src = img.data_url;
    box.appendChild(el);
    if (img.b64) {
      const btn = document.createElement("button");
      btn.className = "btn-secondary full";
      btn.textContent = "Сохранить PNG";
      btn.style.marginTop = "8px";
      btn.addEventListener("click", async () => {
        const s = await api().save_image(img.b64);
        if (s.ok && s.saved) setStatus("Сохранено: " + s.saved);
      });
      box.appendChild(btn);
    }
  });
  setStatus("Генерация завершена за " + r.latency + "s");
});

/* ---------------- модель-чекер ---------------- */

$("btn-checker").addEventListener("click", async () => {
  const models = state.models.map((m) => m.id);
  if (!models.length) { setStatus("Сначала загрузите список моделей."); return; }
  const tbody = $("checker-table").querySelector("tbody");
  tbody.innerHTML = "";
  models.forEach((m) => {
    const tr = document.createElement("tr");
    tr.dataset.model = m;
    tr.innerHTML = "<td>" + esc(m) + '</td><td class="cell-na">…</td>' +
      '<td class="cell-na">…</td><td class="cell-na">…</td>';
    tbody.appendChild(tr);
  });
  $("checker-progress").textContent = "Запуск...";
  await api().checker_start(models, $("chk-gen").checked);
  pollChecker();
});

async function pollChecker() {
  const r = await api().checker_poll();
  for (const ev of r.events) {
    if (ev.type === "progress") {
      $("checker-progress").textContent =
        "Проверка " + (ev.i + 1) + "/" + ev.total + ": " + ev.model;
    } else if (ev.type === "checker_done") {
      renderChecker(ev.results);
      $("checker-progress").textContent = "Готово.";
    } else if (ev.type === "error") {
      $("checker-progress").textContent = "Ошибка: " + ev.message;
    }
  }
  if (r.running) setTimeout(pollChecker, 300);
}

function cellHtml(c) {
  if (!c) return '<td class="cell-na">—</td>';
  if (c.ok === false) return '<td class="cell-err" title="' + esc(c.error || "") + '">ERR</td>';
  if (c.vision === false) return '<td class="cell-warn" title="' + esc(c.message || "") + '">нет</td>';
  if (c.vision === null) return '<td class="cell-warn" title="' + esc(c.message || "") + '">?</td>';
  return '<td class="cell-ok">OK</td>';
}

function renderChecker(results) {
  const tbody = $("checker-table").querySelector("tbody");
  results.forEach((r) => {
    const tr = tbody.querySelector('tr[data-model="' + CSS.escape(r.model) + '"]');
    if (!tr) return;
    const chat = r.chat
      ? (r.chat.ok ? '<td class="cell-ok">OK ' + r.chat.latency + "s</td>"
                   : '<td class="cell-err" title="' + esc(r.chat.error || "") + '">ERR</td>')
      : '<td class="cell-na">—</td>';
    const vision = cellHtml(r.vision);
    const gen = r.gen
      ? (r.gen.ok ? '<td class="cell-ok">OK</td>'
                  : '<td class="cell-err" title="' + esc(r.gen.error || "") + '">ERR</td>')
      : '<td class="cell-na">—</td>';
    tr.innerHTML = "<td>" + esc(r.model) + "</td>" + chat + vision + gen;
  });
}

/* ---------------- старт ---------------- */

window.addEventListener("pywebviewready", async () => {
  await initSettings();
});
