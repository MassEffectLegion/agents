"""Тест бэкэнда настроек kg_settings.py (199251a8, пункт 0 ТЗ) БЕЗ pywebview.
Проверяет: маску секретов, «пустая строка = не менять», валидацию путей/URL/моделей/уровней,
сохранение только по явному save(), неизменность файла до save(), atomic write + бэкап,
сохранение неизвестных ключей, ремонт битого config.json, режимы п.7 (basic/mid/high).
Запуск: python test_settings_v2.py"""
import json, os, shutil, sqlite3, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import kg_settings as S

ok = fail = 0
def check(name, cond, extra=""):
    global ok, fail
    if cond: ok += 1; print(f"  PASS {name}")
    else: fail += 1; print(f"  FAIL {name} {extra}")

tmp = tempfile.mkdtemp(prefix="kg_set_")
wd = os.path.join(tmp, "work"); os.makedirs(wd)
cfgp = os.path.join(tmp, "config.json")

# «как в 0.4.4»: комментарии + хвостовая запятая + BOM = НЕ валидный JSON для строгого парсера
raw = ('{\n  // комментарий как в config.example.json\n  "api_url": "https://api.aihive.dfcloud.ru/v1",\n'
       '  "token": "sk-abcdef123456",\n  "chat_model": "qwen3.8-27b-df",\n'
       '  "agent": {"workdirs": ["C:\\\\old"], "tools_allowed": ["read_local_file_chunked","write_local_file","run_python_script"], "max_steps": 30,},\n'
       '  "jira": {"url": "https://jira.internal", "user": "ivan", "password": "Sup3rSecret!"},\n'
       '  "custom_vendor_key": "keep-me"\n}\n')
open(cfgp, "w", encoding="utf-8-sig").write(raw)

print("[1] чтение tolerant-конфига + маска секретов")
svc = S.SettingsService(cfgp, workdirs_root=wd,
                        available_models=["qwen3.8-27b-df", "kimi-k2", "gpt-4o"],
                        core_tools=["read_local_file_chunked", "write_local_file", "run_python_script",
                                    "sqlite_query", "rag_search", "sleep_watch"],
                        pending_tools=[{"name": "my_tool", "file": "tools/my_tool.py",
                                        "sha256": "abcdef1234567890ff", "purpose": "тест", "status": "pending"}])
v = svc.get_view()
check("конфиг с комментариями прочитан", v["api_url"].startswith("https://"), json.dumps(v)[:120])
check("токен замаскирован (не виден целиком)", v["token_mask"] != "sk-abcdef123456"
      and "sk-a" in v["token_mask"] and "…" in v["token_mask"], v["token_mask"])
check("token_set=True", v["token_set"] is True)
check("пароль интеграции замаскирован", "Sup3rSecret!" not in json.dumps(v, ensure_ascii=False), "УТЕЧКА пароля!")
check("password_set=True без значения", v["integrations"]["jira"]["password_set"] is True
      and "Sup3r" not in v["integrations"]["jira"]["password_mask"])
check("pending-инструмент показан как НЕ активированный",
      v["agent_tools_pending"][0]["status"] == "pending" and v["agent_tools_pending"][0]["sha256_16"] == "abcdef1234567890")
check("tools_hidden посчитан (были скрыты 3 из 6)", len(v["tools_hidden"]) == 3, str(v["tools_hidden"]))
check("workdirs прочитаны", v["workdirs"] == ["C:\\old"], str(v["workdirs"]))
check("dirty пусто до правок", v["dirty"] == [])

print("[2] валидация (ошибки ДО записи)")
def raises(fn, label):
    try:
        fn(); check(label, False, "исключение не выброшено")
    except S.SettingsError as e:
        check(label, True)
        return str(e)
raises(lambda: svc.set_workdirs(["относительный/путь"]), "относительный путь отклонён")
raises(lambda: svc.set_workdirs(["Z:/нет/такого"]), "несуществующий каталог отклонён")
raises(lambda: svc.set_workdirs([]), "пустой список каталогов отклонён")
raises(lambda: svc.set_token("short"), "короткий токен отклонён")
raises(lambda: svc.set_token("abc def ghi jkl"), "токен с пробелом отклонён")
raises(lambda: svc.set_api_url("ftp://x"), "не-HTTP api_url отклонён")
raises(lambda: svc.set_api_url("http://example.com/v1"), "http:// для внешнего API отклонён")
raises(lambda: svc.set_model("chat_model", "no-such-model"), "неизвестная модель отклонена")
raises(lambda: svc.set_model("bad_slot", "kimi-k2"), "неизвестный слот модели отклонён")
raises(lambda: svc.set_level_models("ultra", chat_model="kimi-k2"), "неизвестный уровень отклонён")
raises(lambda: svc.set_level_models("basic", chat_model="kimi-k2", workers=3), "basic+3 воркера отклонён")
# 0.9.6 (d7152571): матрица 2/4/4 — mid потолок 4; mid+3 ВАЛИДЕН, отклонение = mid+5
svc.set_level_models("mid", chat_model="kimi-k2", workers=3)
check("mid+3 воркера принят (0.9.6, потолок 4)", True)
svc.discard()
raises(lambda: svc.set_level_models("mid", chat_model="kimi-k2", workers=5), "mid+5 воркеров отклонён (0.9.6)")
raises(lambda: svc.set_level_models("high", workers=5), "high+5 воркеров отклонён")
raises(lambda: svc.set_level_models("mid", chat_model="kimi-k2", model_b="kimi-k2"),
       "одинаковая вторая модель отклонена")
raises(lambda: svc.set_integration("slack", url="https://x"), "неизвестная интеграция отклонена")
raises(lambda: svc.set_integration("confluence", url="не url"), "плохой URL интеграции отклонён")
raises(lambda: svc.set_tools_allowed([]), "пустой список инструментов отклонён")
raises(lambda: svc.set_tools_allowed(["write_local_file", "tool_ghost"]), "несуществующий инструмент отклонён")
raises(lambda: svc.set_limits(max_steps=0), "max_steps=0 отклонён")
raises(lambda: svc.set_limits(max_cost_rub=-5), "отрицательный бюджет отклонён")
db_bad = os.path.join(tmp, "nodir", "a.db")
raises(lambda: svc.set_sqlite_path(db_bad), "путь к БД в несуществующем каталоге отклонён")

print("[3] config.json НЕ меняется до save()")
before = open(cfgp, encoding="utf-8-sig").read()
svc.set_workdirs([wd], create_missing=True)
svc.set_token("sk-new-token-value-999")
svc.set_api_url("https://api.aihive.dfcloud.ru/v1")
svc.set_model("chat_model", "kimi-k2")
svc.set_level_models("mid", chat_model="kimi-k2", model_b="gpt-4o", workers=2, mode="parallel")
svc.set_integration("jira", url="https://jira.internal", user="ivan", password="NewSecret123!")
svc.set_integration("confluence", user="petr")   # без пароля = не менять
svc.set_tools_allowed(["read_local_file_chunked", "write_local_file", "run_python_script", "sqlite_query", "sleep_watch"])
svc.set_limits(max_steps=50, max_cost_rub=300, readonly_mode=False)
after = open(cfgp, encoding="utf-8-sig").read()
check("файл не тронут (черновик в памяти)", before == after)
check("dirty populated", len(svc.get_view()["dirty"]) >= 8, str(svc.get_view()["dirty"]))
eff = svc.effective()
check("effective() учитывает черновик", eff["token"] == "sk-new-token-value-999")
v2 = svc.get_view()
check("UI-вид: новый токен замаскирован", v2["token_mask"] != "sk-new-token-value-999" and "sk-n" in v2["token_mask"])
check("confluence user обновлён, password не трогаем", v2["integrations"]["confluence"]["user"] == "petr"
      and v2["integrations"]["confluence"]["password_set"] is False)
check("jira password обновлён по непустому вводу", v2["integrations"]["jira"]["password_set"] is True)
check("п.7: levels.mid сохранён в черновик", eff["levels"]["mid"]["workers"] == 2
      and eff["levels"]["mid"]["second_model"] == "gpt-4o" and eff["levels"]["mid"]["mode"] == "parallel")
check("tools_hidden теперь 1 (sleep_watch разрешён, rag_search скрыт)",
      v2["tools_hidden"] == ["rag_search"], str(v2["tools_hidden"]))

print("[4] save(): атомарно, с бэкапом, сохраняет неизвестные ключи")
res = svc.save()
check("save вернул saved=True", res["saved"] is True and len(res["keys"]) >= 8, json.dumps(res)[:200])
saved_raw = open(cfgp, encoding="utf-8").read()
saved = json.loads(saved_raw)
check("валидный JSON после save", saved["token"] == "sk-new-token-value-999")
check("НЕИЗВЕСТНЫЙ ключ сохранён (custom_vendor_key)", saved.get("custom_vendor_key") == "keep-me",
      "потеря пользовательских ключей!")
check("бэкап создан", any(f.startswith("config.json.bak_") for f in os.listdir(tmp)), str(os.listdir(tmp)))
check("комментарий сохранён ТОЛЬКО внутри значений (https://), не как комментарий",
      "комментарий как в config.example" not in saved_raw and "https://" in saved_raw)
check("_meta отметка о правке", saved["_meta"]["settings_updated_keys"], str(saved.get("_meta"))[:150])
check("overrides очищены после save", svc.get_view()["dirty"] == [])
check("повторный save = нет изменений", svc.save()["saved"] is False)
check("секрет НЕ записан в открытом виде в лог-поле (только в конфиг)", saved["jira"]["password"] == "NewSecret123!")

print("[5] discard + ремонт битого конфига")
svc.set_token("sk-will-be-discarded")
svc.discard()
check("discard очищает черновик", svc.get_view()["dirty"] == [] and svc.effective()["token"] == "sk-new-token-value-999")
# inline-комментарий + хвостовая запятая (скобки закрыты!) = случай tolerant-load_json
broken = os.path.join(tmp, "broken.json")
open(broken, "w", encoding="utf-8-sig").write('{"api_url": "https://x/v1", // m\n "agent": {"workdirs": ["a",],}}\n')
svc2 = S.SettingsService(broken, workdirs_root=wd)
check("битый конфиг читается tolerant-парсером", svc2.get_view()["api_url"] == "https://x/v1",
      svc2.broken_error)
hopeless = os.path.join(tmp, "hopeless.json")
open(hopeless, "w", encoding="utf-8").write("это вообще не json{{{")
svc3 = S.SettingsService(hopeless, workdirs_root=wd)
check("мусорный конфиг: конструктор жив", svc3.broken_error != "")
try:
    svc3.repair_and_save()
    check("repair НЕ выдумывает конфиг из мусора", False, "должен был быть отказ")
except S.SettingsError as e:
    check("repair НЕ выдумывает конфиг из мусора", "не восстанавливается" in str(e), str(e)[:120])
# нечитаемый конфиг: конструктор НЕ падает (иначе UI недоступен), ошибка показана в UI,
# починкаPossible только repair_and_save() и она честно сообщает, что не смогла.
hopeless2 = os.path.join(tmp, "hopeless2.json")
open(hopeless2, "w", encoding="utf-8").write("]]]]")
svc4 = S.SettingsService(hopeless2, workdirs_root=wd)
check("нечитаемый конфиг НЕ роняет конструктор (UI открывается)", svc4.broken_error != "", svc4.broken_error[:120])
check("ошибка человекочитаемая (упомянут JSON)", "JSON" in svc4.broken_error, svc4.broken_error[:120])
check("get_view работает даже на битом конфиге", isinstance(svc4.get_view(), dict)
      and svc4.get_view()["config_broken"] != "")
try:
    svc4.repair_and_save()
    check("repair честно отказывается на мусоре", False)
except S.SettingsError as e:
    check("repair честно отказывается на мусоре", "не восстанавливается" in str(e), str(e)[:120])
# а на «не хватает скобки» - чинит
incomplete = os.path.join(tmp, "incomplete.json")
open(incomplete, "w", encoding="utf-8").write('{"api_url": "https://x/v1",\n "agent": {"workdirs": ["a",],}\n')
svc5 = S.SettingsService(incomplete, workdirs_root=wd)
check("незакрытая скобка: конструктор жив, broken_error выставлен", svc5.broken_error != "")
rr = svc5.repair_and_save()
check("незакрытая скобка починена", rr["repaired"] is True, str(rr))
check("починенный конфиг валиден и с workdirs", json.loads(open(incomplete, encoding="utf-8").read())["api_url"] == "https://x/v1")

print("[6] sqlite_path: принимает только читаемую базу")
good_db = os.path.join(tmp, "agent.db")
con = sqlite3.connect(good_db); con.execute("CREATE TABLE t(x)"); con.commit(); con.close()
check("валидный sqlite принят", svc.set_sqlite_path(good_db)["sqlite_path"].endswith("agent.db"))
fake = os.path.join(tmp, "fake.db")
open(fake, "w").write("не база данных")
try:
    svc.set_sqlite_path(fake); check("поддельная .db отклонена", False)
except S.SettingsError as e:
    check("поддельная .db отклонена", "sqlite" in str(e), str(e)[:120])

print("[7] apply_payload: единая точка входа + атомарность")
cfg7 = os.path.join(tmp, "cfg7.json")
open(cfg7, "w", encoding="utf-8").write(json.dumps({"api_url": "https://api.aihive.dfcloud.ru/v1",
    "token": "sk-initial-token-1", "agent": {"workdirs": [wd], "tools_allowed": ["read_local_file_chunked"]}}))
s7 = S.SettingsService(cfg7, workdirs_root=wd, available_models=["kimi-k2", "gpt-4o"],
                       core_tools=["read_local_file_chunked", "write_local_file", "sqlite_query"])
r = s7.apply_payload({"token": "sk-another-good-token",
                      "level": {"name": "mid", "chat_model": "kimi-k2", "second_model": "gpt-4o",
                                "workers": 2, "mode": "parallel"},
                      "integration": {"name": "itcrm", "url": "https://itcrm.internal", "user": "u1",
                                      "password": "p@ss"},
                      "limits": {"max_steps": 40}})
check("apply_payload применил 4 раздела", len(r["changed"]) == 4, str(r))
check("в черновике ровно эти ключи", len(s7.get_view()["dirty"]) == 4, str(s7.get_view()["dirty"]))
check("файл не тронут до save", json.load(open(cfg7, encoding="utf-8"))["token"] == "sk-initial-token-1")
# атомарность: одна плохая секция = откат ВСЕХ
before_dirty = sorted(s7.get_view()["dirty"])
try:
    s7.apply_payload({"token": "sk-third-token", "limits": {"max_steps": 99999}})
    check("плохая секция отклонена", False)
except S.SettingsError as e:
    check("плохая секция отклонена", "max_steps" in str(e), str(e)[:100])
check("ОТКАТ: черновик не изменился (нет полу-применённых настроек)",
      sorted(s7.get_view()["dirty"]) == before_dirty, str(s7.get_view()["dirty"]))
check("токен не просочился в overrides", "sk-third-token" not in json.dumps(s7.overrides))
try:
    s7.apply_payload({}); check("пустой payload отклонён", False)
except S.SettingsError:
    check("пустой payload отклонён", True)
try:
    s7.apply_payload({"ничего_не_знаю": 1}); check("нераспознанный раздел отклонён", False)
except S.SettingsError as e:
    check("нераспознанный раздел отклонён", "распознан" in str(e), str(e)[:100])
# тот же токен, что уже в config.json = НЕ ошибка и НЕ новая правка черновика
# (в черновике до этого законно лежат 4 ключа из предыдущего apply_payload - сравниваем с НИМ)
dirty_before = sorted(s7.get_view()["dirty"])
r = s7.apply_payload({"token": "sk-initial-token-1"})
check("тот же токен = skipped, а не ошибка", r["changed"] == [] and r["skipped"] == ["token"]
      and r["recognized"] == ["token"], str(r))
check("черновик не вырос (лишняя правка не появилась)",
      sorted(s7.get_view()["dirty"]) == dirty_before, str(s7.get_view()["dirty"]))
check("config.json по-прежнему не тронут", json.load(open(cfg7, encoding="utf-8"))["token"] == "sk-initial-token-1")

shutil.rmtree(tmp, ignore_errors=True)
print(f"\nRESULT: PASS={ok} FAIL={fail}")
sys.exit(1 if fail else 0)
